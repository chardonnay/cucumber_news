"""HTTP transport for public news sources and user-supplied article URLs."""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import time
from functools import partial
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener,
)


class PublicRedirectLimit(URLError):
    """A public request exceeded its redirect budget."""


class NonPublicAddressError(OSError):
    """A destination did not resolve exclusively to public addresses."""


def _is_public_address(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address.is_site_local or address.sixtofour or address.teredo:
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


def _connect_public(address, timeout, source_address=None):
    host, port = address
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers or any(not _is_public_address(row[4][0]) for row in answers):
        raise NonPublicAddressError("Remote destination must resolve only to public IP addresses.")

    # Dial the validated sockaddr directly. Keep the HTTP connection's hostname
    # for Host, SNI and certificate validation, without another DNS lookup.
    last_error = None
    for family, kind, protocol, _, sockaddr in answers:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as exc:
            sock.close()
            last_error = exc
        else:
            return sock
    raise last_error


def _connection(connection_type, host, **kwargs):
    conn = connection_type(host, **kwargs)
    conn._create_connection = _connect_public
    return conn


class _PublicHTTPHandler(HTTPHandler):
    def http_open(self, request):
        return self.do_open(partial(_connection, http.client.HTTPConnection), request)


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(partial(_connection, http.client.HTTPSConnection), request)


class _ManualRedirects(HTTPRedirectHandler):
    def http_error_302(self, request, response, code, message, headers):
        return None  # Surface the response to open_public_url for validation.

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = build_opener(ProxyHandler({}), _PublicHTTPHandler(), _PublicHTTPSHandler(), _ManualRedirects())
_PORTS = {"http": 80, "https": 443}
_REDIRECTS = {301, 302, 303, 307, 308}


def open_public_url(
    request: Request, *, timeout: float, allowed_url=None, max_redirects: int = 10,
    deadline: float | None = None,
):
    """Open a GET or HEAD, applying the same destination rules to every hop."""
    method = request.get_method()
    if method not in {"GET", "HEAD"} or request.data is not None:
        raise ValueError("Public fetches require a GET or HEAD without a body.")

    for hop in range(max_redirects + 1):
        url = request.full_url
        try:
            parts = urlsplit(url)
            valid = (
                not re.search(r"[\x00-\x20\x7f]", url)
                and parts.scheme in _PORTS
                and re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?", parts.netloc)
                and parts.hostname
                and parts.port in (None, _PORTS[parts.scheme])
                and (allowed_url is None or allowed_url(url))
            )
        except ValueError:
            valid = False
        if not valid:
            raise URLError("Remote URL is outside the allowed destination policy.")

        hop_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Public request deadline exceeded.")
            hop_timeout = min(timeout, remaining)

        try:
            return _OPENER.open(request, timeout=hop_timeout)
        except HTTPError as error:
            location = error.headers.get("Location") or error.headers.get("URI")
            if error.code not in _REDIRECTS or not location:
                raise
            with error:
                if hop == max_redirects:
                    raise PublicRedirectLimit("Too many redirects.") from None
                try:
                    next_url = urljoin(url, location.replace(" ", "%20"))
                    request = Request(next_url, headers=request.headers, method=method)
                except ValueError as exc:
                    raise URLError("Invalid redirect URL.") from exc
