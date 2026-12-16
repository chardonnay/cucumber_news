"""Regression tests for the dev server's outbound destination policy."""

from email.message import Message
from io import BytesIO
import json
import socket
import unittest
from unittest.mock import Mock, patch, sentinel
from urllib.error import HTTPError, URLError
from urllib.request import Request
from urllib.parse import urlencode
from urllib.response import addinfourl

from scripts import dev_server, public_http


def dns_answer(address, family=socket.AF_INET, port=443):
    sockaddr = (address, port) if family == socket.AF_INET else (address, port, 0, 0)
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr


def response_error(url, status, location=None):
    headers = Message()
    if location is not None:
        headers["Location"] = location
    return HTTPError(url, status, "Test response", headers, BytesIO())


class PublicHTTPTests(unittest.TestCase):
    def test_prohibited_url_forms_are_rejected_before_transport(self):
        urls = (
            "ftp://publisher.example/article",
            "https://user@publisher.example/article",
            "https://publisher.example:8443/article",
        )
        with patch.object(public_http._OPENER, "open") as transport:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(URLError):
                    public_http.open_public_url(Request(url), timeout=1)
            transport.assert_not_called()

    def test_private_or_mixed_dns_answers_are_rejected_before_connecting(self):
        for address, family in (
            ("127.0.0.1", socket.AF_INET),
            ("169.254.0.1", socket.AF_INET),
            ("ff02::1", socket.AF_INET6),
            ("::ffff:127.0.0.1", socket.AF_INET6),
        ):
            answers = [dns_answer("93.184.216.34"), dns_answer(address, family)]
            with (
                self.subTest(address=address),
                patch.object(public_http.socket, "getaddrinfo", return_value=answers),
                patch.object(public_http.socket, "socket") as dial,
            ):
                with self.assertRaises(OSError):
                    public_http._connect_public(("publisher.example", 443), 1)
                dial.assert_not_called()

    def test_public_connection_dials_only_the_validated_sockaddr(self):
        peer = dns_answer("93.184.216.34", port=80)
        with (
            patch.object(public_http.socket, "getaddrinfo", return_value=[peer]) as resolve,
            patch.object(public_http.socket, "socket") as dial,
        ):
            sock = dial.return_value
            sock.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            url = "http://www.heise.de/test-fixture"
            self.assertEqual(dev_server.check_remote_article_url(url), {"drop": False, "status": 200})
            resolve.assert_called_once_with(
                "www.heise.de", 80, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            )
            dial.return_value.connect.assert_called_once_with(peer[4])
            self.assertIn(b"Host: www.heise.de\r\n", sock.sendall.call_args.args[0])

    def test_public_relative_redirect_preserves_head_method(self):
        start = "https://publisher.example/news"
        redirect = response_error(start, 302, "/article")
        with patch.object(public_http._OPENER, "open", side_effect=[redirect, sentinel.response]) as transport:
            response = public_http.open_public_url(Request(start, method="HEAD"), timeout=1)
        self.assertIs(response, sentinel.response)
        next_request = transport.call_args.args[0]
        self.assertEqual(next_request.full_url, "https://publisher.example/article")
        self.assertEqual(next_request.get_method(), "HEAD")
        self.assertTrue(redirect.fp.closed)

    def test_feed_and_image_policies_apply_before_redirect_fetch(self):
        cases = (
            (dev_server._heise_fetch_feed_xml, "https://www.heise.de/test-fixture.xml"),
            (dev_server._verge_fetch_feed_xml, "https://www.theverge.com/rss/test-fixture.xml"),
            (dev_server._fetch_article_image_bytes, "https://www.heise.de/test-fixture.png"),
        )
        for fetch, start in cases:
            redirect = response_error(start, 302, "https://other.example/test-fixture")
            with (
                self.subTest(fetch=fetch.__name__),
                patch.object(public_http._OPENER, "open", side_effect=redirect) as transport,
                self.assertRaises(URLError),
            ):
                fetch(start)
            transport.assert_called_once()

    def test_probe_still_drops_gone_public_articles(self):
        url = "https://www.heise.de/test-fixture"
        with patch.object(public_http._OPENER, "open", side_effect=response_error(url, 410)):
            self.assertEqual(dev_server.check_remote_article_url(url), {"drop": True, "status": 410})

    def test_article_probe_keeps_unregistered_links_without_fetching(self):
        with patch.object(public_http._OPENER, "open") as transport:
            result = dev_server.check_remote_article_url("https://other.example/article")
        self.assertEqual(result, {"drop": False, "status": 0, "error": "article_host_not_registered"})
        transport.assert_not_called()

    def test_article_probe_fallback_cannot_redirect_to_another_publisher(self):
        url = "https://www.heise.de/test-fixture"
        redirect = response_error(url, 302, "https://www.bbc.com/test-fixture")
        with patch.object(public_http._OPENER, "open", side_effect=[response_error(url, 405), redirect]) as transport:
            result = dev_server.check_remote_article_url(url)
        self.assertEqual(result, {"drop": False, "status": 0, "error": "fetch_failed"})
        self.assertEqual(
            [(call.args[0].get_method(), call.args[0].full_url) for call in transport.call_args_list],
            [("HEAD", url), ("GET", url)],
        )

    def test_article_probe_uses_configured_origins_for_head_and_range_get(self):
        url = "https://www.bbc.co.uk/news/test-fixture?q=one%2Ftwo"
        alternate = "https://www.bbc.com/news/test-fixture?q=one%2Ftwo"
        reply = addinfourl(BytesIO(b"x"), Message(), alternate, 206)
        with patch.object(public_http._OPENER, "open", side_effect=[
            response_error(url, 405), response_error(url, 302, alternate), reply,
        ]) as transport:
            result = dev_server.check_remote_article_url(url.replace(".co.uk/", ".co.uk:443/"))
        self.assertEqual(result, {"drop": False, "status": 206})
        requests = [call.args[0] for call in transport.call_args_list]
        self.assertEqual(
            [(req.get_method(), req.full_url) for req in requests],
            [("HEAD", url), ("GET", url), ("GET", alternate)],
        )
        self.assertEqual(requests[-1].get_header("Range"), "bytes=0-0")

    def test_article_probe_rejects_unlisted_subdomains_and_invalid_authorities(self):
        with patch.object(public_http._OPENER, "open") as transport:
            for url in (
                "https://unregistered.heise.de/test-fixture",
                "https://user@www.heise.de/test-fixture",
                "https://www.heise.de:8443/test-fixture",
            ):
                with self.subTest(url=url):
                    self.assertFalse(dev_server.check_remote_article_url(url)["drop"])
            transport.assert_not_called()

    def test_feed_requests_keep_fixed_origins_and_category_paths(self):
        cases = (
            (dev_server._heise_fetch_feed_xml, "_heise_feed_cache_by_url", "https://www.heise.de/ct/feed.xml"),
            (dev_server._verge_fetch_feed_xml, "_verge_feed_cache_by_url",
             "https://www.theverge.com/rss/tech/index.xml"),
        )
        for fetch, cache, url in cases:
            with (
                self.subTest(url=url),
                patch.object(dev_server, cache, {}),
                patch.object(public_http._OPENER, "open", return_value=BytesIO(b"<feed/>")) as transport,
            ):
                self.assertEqual(fetch(url), "<feed/>")
                self.assertEqual(transport.call_args.args[0].full_url, url)
                self.assertEqual(fetch(url), "<feed/>")
                transport.assert_called_once()

    def test_image_requests_keep_configured_cdn_and_query(self):
        url = "https://heise.cloudimg.io/test-fixture.png?width=160&ref=one%2Ftwo"
        headers = Message()
        headers["Content-Type"] = "image/png"
        reply = addinfourl(BytesIO(b"image fixture"), headers, url, 200)
        with patch.object(public_http._OPENER, "open", return_value=reply) as transport:
            supplied = url.replace(".io/", ".io:443/")
            self.assertEqual(dev_server._fetch_article_image_bytes(supplied), ("image/png", b"image fixture"))
            self.assertEqual(transport.call_args.args[0].full_url, url)

    def test_image_rejects_unlisted_subdomain_before_fetch(self):
        with patch.object(public_http._OPENER, "open") as transport:
            with self.assertRaises(ValueError):
                dev_server._fetch_article_image_bytes("https://unregistered.heise.de/test-fixture.png")
            transport.assert_not_called()

    def test_comments_use_canonical_publisher_origins_and_keep_path_and_query(self):
        cases = (
            ("https://heise.de:443/test-fixture?q=one%2Ftwo", "https://www.heise.de/test-fixture?q=one%2Ftwo"),
            ("https://telepolis.de/forum/test-fixture/", "https://www.telepolis.de/forum/test-fixture/"),
        )
        for supplied, canonical in cases:
            headers = Message()
            headers["Content-Type"] = "text/html; charset=utf-8"
            reply = addinfourl(BytesIO(b"test response"), headers, canonical, 200)
            with (
                self.subTest(supplied=supplied),
                patch.object(public_http._OPENER, "open", return_value=reply) as transport,
            ):
                self.assertEqual(dev_server._http_get_text(supplied), (200, "test response"))
                self.assertEqual(transport.call_args.args[0].full_url, canonical)

    def test_comments_reject_noncanonical_authorities_before_fetch(self):
        with patch.object(public_http._OPENER, "open") as transport:
            for supplied in (
                "https://other.example/test-fixture",
                "https://unregistered.heise.de/test-fixture",
                "https://user@heise.de/test-fixture",
                "https://www.telepolis.de:8443/test-fixture",
            ):
                with self.subTest(supplied=supplied), self.assertRaises(URLError):
                    dev_server._http_get_text(supplied)
            transport.assert_not_called()

    def test_comments_reject_redirect_outside_publisher_domains(self):
        url = "https://www.heise.de/test-fixture"
        redirect = response_error(url, 302, "https://other.example/test-fixture")
        with patch.object(public_http._OPENER, "open", side_effect=redirect) as transport:
            with self.assertRaises(URLError):
                dev_server._http_get_text(url)
            transport.assert_called_once()

    def test_configured_local_lm_target_still_uses_its_own_connection(self):
        conn = dev_server.connect_upstream(dev_server.DEFAULT_LM)
        self.assertEqual((conn.host, conn.port), ("127.0.0.1", 1234))


class SourceFeedRouteTests(unittest.TestCase):
    @staticmethod
    def fetch_feed(**query):
        handler = object.__new__(dev_server.make_handler(dev_server.DEFAULT_LM))
        handler.path = "/api/source-feed?" + urlencode(query, doseq=True)
        handler.wfile = BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.do_GET()
        return handler.send_response.call_args.args[0], handler.wfile.getvalue()

    def test_catalog_feed_can_use_its_official_external_host(self):
        source = dev_server.NEWS_SOURCES["bbc_news"]
        xml = b"<rss><channel><item><title>Test article</title></item></channel></rss>"
        with (
            patch.object(dev_server, "_source_feed_cache_by_key", {}),
            patch.object(public_http._OPENER, "open", return_value=BytesIO(xml)) as transport,
        ):
            status, body = self.fetch_feed(
                id=source["id"], engine=source["feedStrategy"], site_url=source["siteUrl"],
                feed_url=source["feedUrl"],
            )
        self.assertEqual((status, body), (200, xml))
        self.assertEqual(transport.call_args.args[0].full_url, source["feedUrl"])

    def test_direct_rss_rejects_unregistered_sources_and_url_overrides(self):
        with patch.object(public_http._OPENER, "open") as transport:
            for query in (
                {"id": "unknown"},
                {"id": "bbc_news", "feed_url": "https://feeds.bbci.co.uk/test-fixture.xml"},
            ):
                with self.subTest(query=query):
                    status, body = self.fetch_feed(engine="direct_rss", **query)
                    self.assertEqual(status, 400)
                    self.assertFalse(json.loads(body)["ok"])
            transport.assert_not_called()

    def test_catalog_feed_rejects_redirect_to_unconfigured_host(self):
        source = dev_server.NEWS_SOURCES["bbc_news"]
        redirect = response_error(source["feedUrl"], 302, "https://other.example/feed")
        with (
            patch.object(dev_server, "_source_feed_cache_by_key", {}),
            patch.object(public_http._OPENER, "open", side_effect=redirect) as transport,
        ):
            status, _ = self.fetch_feed(id=source["id"], engine=source["feedStrategy"])
        self.assertEqual(status, 502)
        transport.assert_called_once()

    def test_html_sections_only_fetch_registered_sections(self):
        source = {
            "id": "test_source", "feedStrategy": "html_sections", "displayName": "Test publisher",
            "siteUrl": "https://publisher.example",
            "sectionUrls": ["https://publisher.example/news/"],
        }
        page = b'<a href="/story/2026/01/01/test-article/">Test article</a>'
        with (
            patch.dict(dev_server.NEWS_SOURCES, {source["id"]: source}),
            patch.object(dev_server, "_source_feed_cache_by_key", {}),
            patch.object(public_http._OPENER, "open", return_value=BytesIO(page)) as transport,
        ):
            query = {"id": source["id"], "engine": source["feedStrategy"]}
            status, _ = self.fetch_feed(**query, section_url="https://publisher.example/other/")
            self.assertEqual(status, 400)
            transport.assert_not_called()
            status, body = self.fetch_feed(**query, section_url=source["sectionUrls"])
        self.assertEqual(status, 200)
        self.assertIn(b"Test article", body)
        self.assertEqual(transport.call_args.args[0].full_url, source["sectionUrls"][0])
