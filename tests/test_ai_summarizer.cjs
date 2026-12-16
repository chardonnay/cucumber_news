const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { runInNewContext } = require('node:vm');

const source = readFileSync(join(__dirname, '../js/ai-summarizer.js'), 'utf8');
const url = 'https://www.bild.de/artikel/waschbaer-florida';
const title = 'Vorfall in einer Kita in Florida';
const mixedSummary = 'Der Vorfall zeigt die Gefahren des自由enkontakts und mögliche failures in der Aufsicht.';
const germanSummary = 'Der Vorfall zeigt die Gefahren des freien Kontakts und mögliche Fehler in der Aufsicht.';

test('only Bing hosts are treated as Bing search pages', () => {
    const window = {};
    runInNewContext(source, { window, URL });
    const { isPlausibleArticleUrl } = window.AISummarizer;
    assert.equal(isPlausibleArticleUrl('https://bing.com/search?q=news'), false);
    assert.equal(isPlausibleArticleUrl('https://www.bing.com./search?q=news'), false);
    assert.equal(isPlausibleArticleUrl('https://bing.com/news/article'), true);
    assert.equal(isPlausibleArticleUrl('https://readingbing.com/search/index'), true);
});

function lmMessage(content) {
    return Response.json({ output: [
        { type: 'reasoning', content: '内部推理' },
        { type: 'message', content }
    ] });
}

function setup(responses, { language = 'de-DE', cachedSummary, reasoning = false } = {}) {
    const window = {};
    const requests = [];
    const saved = [];
    const settings = { heise_summary_lang_mode: 'browser' };
    runInNewContext(source, {
        window, URL, AbortController, setTimeout, clearTimeout, performance,
        console: { warn() {}, error() {} },
        navigator: { language },
        localStorage: { getItem: key => settings[key] ?? null },
        NewsStorage: class {
            db = {};

            async getSummaryWithMeta() {
                return cachedSummary ? { summary: cachedSummary, cachedAt: new Date().toISOString() } : null;
            }

            async saveSummary(key, summary) {
                saved.push(summary);
            }
        },
        async fetch(_url, options) {
            const response = responses[requests.length];
            requests.push(JSON.parse(options.body));
            assert.ok(response, 'Unexpected LM Studio request');
            return response;
        }
    });
    const summarizer = new window.AISummarizer();
    summarizer.resolveLmRestModelInfo = async () => ({ id: 'qwen4-35b-a3b-splash', modelEntry: null });
    summarizer.getLmReasoningConfigForModel = () => ({ enabled: reasoning, level: 'low' });
    summarizer.fetchAlternativeLinksFromBingNewsSearch = async () => [];
    return { summarizer, requests, saved };
}

test('a mixed German summary is regenerated from the article and only the corrected text is saved', async () => {
    const { summarizer, requests, saved } = setup([lmMessage(mixedSummary), lmMessage(germanSummary)], {
        cachedSummary: mixedSummary
    });

    assert.equal(await summarizer.getCachedSummaryForDisplay(url), null);
    const result = await summarizer.generateSummary(url, title);
    assert.equal(result.summary, germanSummary);
    assert.deepEqual(saved, [germanSummary]);
    assert.equal(requests.length, 2);
    assert.match(requests[0].system_prompt, /lateinischer Schrift/);
    assert.ok(requests[1].input.startsWith(requests[0].input));
    assert.match(requests[1].input, /chinesische Schriftzeichen/);
    assert.doesNotMatch(requests[1].input, /\p{Script=Han}/u);
});

test('a second mixed German summary returns a retryable error and is never saved', async () => {
    const { summarizer, requests, saved } = setup([lmMessage(mixedSummary), lmMessage(mixedSummary)]);
    const result = await summarizer.generateSummary(url, title);
    assert.match(result.summary, /^Zusammenfassung nicht möglich:.*Neu erstellen/);
    assert.doesNotMatch(result.summary, /\p{Script=Han}/u);
    assert.equal(requests.length, 2);
    assert.deepEqual(saved, []);
});

test('Han characters in internal reasoning do not trigger a retry for a clean German message', async () => {
    const { summarizer, requests } = setup([lmMessage(germanSummary)]);
    assert.equal((await summarizer.generateSummary(url, title)).summary, germanSummary);
    assert.equal(requests.length, 1);
});

for (const [language, mixed, corrected] of [
    ['fr-FR', 'Les autorités ont ouvert une调查.', 'Les autorités ont ouvert une enquête.'],
    ['ru-RU', 'Власти начали调查.', 'Власти начали расследование.'],
    ['ja-JP', '当地有关部门正在调查此事。', '地元当局はこの事件を調査しています。']
]) {
    test(`a ${language} summary with unexpected Han characters is retried in the requested language`, async () => {
        const { summarizer, requests, saved } = setup([lmMessage(mixed), lmMessage(corrected)], {
            language, cachedSummary: mixed
        });

        assert.equal(await summarizer.getCachedSummaryForDisplay(url), null);
        assert.equal((await summarizer.generateSummary(url, title)).summary, corrected);
        assert.equal(requests.length, 2);
        assert.deepEqual(saved, [corrected]);
    });
}

for (const [language, summary] of [
    ['zh-CN', '当地有关部门正在调查此事。'],
    ['yue-HK', '當地有關部門正在調查件事。'],
    ['ja-JP', '地元当局はこの事件を調査しています。']
]) {
    test(`valid ${language} summaries can contain Han characters`, async () => {
        const { summarizer, requests } = setup([lmMessage(summary)], { language, cachedSummary: summary });

        assert.equal((await summarizer.getCachedSummaryForDisplay(url)).summary, summary);
        assert.equal((await summarizer._summarizeLmRestV1(url, title)).summary, summary);
        assert.equal(requests.length, 1);
    });
}

test('the language retry does not restore a reasoning setting rejected by LM Studio', async () => {
    const rejected = Response.json({ error: { message: 'Unsupported reasoning level' } }, { status: 400 });
    const { summarizer, requests } = setup([rejected, lmMessage(mixedSummary), lmMessage(germanSummary)], {
        reasoning: true
    });
    assert.equal((await summarizer.generateSummary(url, title)).summary, germanSummary);
    assert.deepEqual(requests.map(body => body.reasoning), ['low', undefined, undefined]);
});
