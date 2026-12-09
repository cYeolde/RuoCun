"""桌面预览版搜索与抓取的公开工具契约。网络和模型均可离线提供固定响应。"""

import asyncio
import re
import socket

import httpx
import pytest

from ruocun.tools.fetch_url import fetchUrlTool
from ruocun.tools.types import ToolContext
from ruocun.tools.web_search import webSearchTool


def test_public_fetch_connects_to_a_checked_address_and_preserves_https_identity(tmp_path, monkeypatch):
    calls = []

    async def serve(request):
        calls.append((request.url.host, request.headers["host"], request.extensions.get("sni_hostname")))
        return httpx.Response(200, text="synthetic public documentation")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
    ])
    args = {"url": "https://docs.example.org/guide", "prompt": "read"}
    result = asyncio.run(fetchUrlTool.handler(args, ToolContext(str(tmp_path))))
    assert "synthetic public documentation" in result
    assert calls == [("93.184.216.34", "docs.example.org", "docs.example.org")]


def test_search_reports_provider_verification_instead_of_an_empty_result(tmp_path):
    async def verification_page(url, **kwargs):
        return httpx.Response(202, text='<form id="challenge-form" action="/anomaly.js">请验证</form>')

    ctx = ToolContext(str(tmp_path), fetchImpl=verification_page)
    result = asyncio.run(webSearchTool.handler({"query": "artificial intelligence"}, ctx))
    assert result.startswith("Error:") and "验证" in result and "202" in result


@pytest.mark.parametrize(("html", "expected"), [
    ("<a href='https://example.org/a' class='lead result__a'><b>A</b> &amp; B</a>"
     "<div class='result__snippet'>A <em>short</em> summary</div>",
     "1. A & B\n   https://example.org/a\n   A short summary"),
    ("<div class='no-results__message'>No results found</div>", "(无搜索结果)"),
    ("<main>Temporarily unavailable</main>", "格式未识别"),
])
def test_search_distinguishes_links_empty_results_and_unknown_pages(tmp_path, html, expected):
    async def serve(url, **kwargs):
        return httpx.Response(200, text=html)

    result = asyncio.run(webSearchTool.handler({"query": "paper"}, ToolContext(str(tmp_path), fetchImpl=serve)))
    assert expected in result


def test_fetch_repeated_verification_does_not_consume_extraction(tmp_path):
    async def challenge(url, **kwargs):
        return httpx.Response(200, headers={"cf-mitigated": "challenge"}, text="Checking access")

    sent = []

    async def extractor(text, prompt):
        sent.append(text)
        return "no news"

    ctx = ToolContext(str(tmp_path), fetchImpl=challenge, extractFromPage=extractor)
    args = {"url": "https://verify.example.org/stories", "prompt": "新闻"}
    for _ in range(2):
        result = asyncio.run(fetchUrlTool.handler(args, ctx))
        assert result.startswith("Error:") and "验证" in result
    assert sent == []


def test_fetch_passes_all_article_links_resolved_against_final_url_to_extraction(tmp_path):
    articles = [f"<a href='../article/{i}'><b>报道 {i}</b></a>" for i in range(1, 41)]
    body = "<script>privateScript()</script><main>" + "".join(articles) + "</main>"

    async def page(url, **kwargs):
        return httpx.Response(200, text=body, request=httpx.Request("GET", "https://publisher.example.com/news/ai/"))

    async def return_evidence(text, prompt):
        return text

    ctx = ToolContext(str(tmp_path), fetchImpl=page, extractFromPage=return_evidence)
    result = asyncio.run(fetchUrlTool.handler({"url": "https://old.example.org/feed-page", "prompt": "文章链接"}, ctx))
    actual = set(re.findall(r"https://publisher\.example\.com/news/article/\d+", result))
    assert actual == {f"https://publisher.example.com/news/article/{index}" for index in range(1, 41)}
    assert "报道 40" in result
    assert "privateScript" not in result


@pytest.mark.parametrize(("kind", "xml"), [
    ("RSS", "<rss version='2.0'><channel><item><title>A &amp; B</title>"
     "<link>https://paper.example.org/news/alpha</link><pubDate>Wed, 02 Dec 2026 01:00:00 GMT</pubDate>"
     "</item></channel></rss>"),
    ("Atom", "<feed xmlns='http://www.w3.org/2005/Atom' xml:base='https://paper.example.org/news/'>"
     "<entry><title>A &amp; B</title><link rel='self' href='internal.xml'/><link href='alpha'/>"
     "<updated>2026-12-02T01:00:00Z</updated></entry></feed>"),
])
def test_fetch_reads_publisher_feed_titles_links_and_dates(tmp_path, kind, xml):
    url = f"https://feeds.example.org/{kind}"

    async def feed(address, **kwargs):
        return httpx.Response(200, content=xml.encode(), headers={"content-type": "application/xml"})

    result = asyncio.run(fetchUrlTool.handler({"url": url}, ToolContext(str(tmp_path), fetchImpl=feed)))
    assert kind in result and "1 篇文章" in result and url in result and "HTTP 200" in result
    assert "A & B" in result and "https://paper.example.org/news/alpha" in result and "2026" in result
    assert "internal.xml" not in result


def test_terminal_shows_feed_article_count_and_keeps_source_in_details(tmp_path):
    from ruocun.tui.app.app import App
    from ruocun.tui.app.turn_details import TurnDetailsPanel
    from ruocun.tui.capabilities import Capabilities

    url = "https://publisher.example.org/latest.xml"

    async def feed(address, **kwargs):
        body = "<rss><channel><item><title>要闻</title><link>https://paper.example.org/one</link></item></channel></rss>"
        return httpx.Response(200, text=body)

    content = asyncio.run(fetchUrlTool.handler({"url": url}, ToolContext(str(tmp_path), fetchImpl=feed)))
    rows = []
    app = App(rows.append, caps=Capabilities("none", True, 110))
    app.toolResult({"id": "one", "function": {"name": "WebFetch", "arguments": "{}"}},
                   {"role": "tool", "tool_call_id": "one", "content": content})
    assert "RSS · 1 篇文章" in rows[-1] and " 字" not in rows[-1]
    details = TurnDetailsPanel(app).render(110, 40)
    assert url in details and "HTTP 200" in details and "要闻" in details


@pytest.mark.parametrize(("code", "headers", "page", "reason"), [
    (403, {}, "", "403"),
    (202, {}, '<form id="challenge-form"></form>', "验证"),
    (429, {"retry-after": "120"}, "", "120"),
    (429, {"retry-after": "Wed, 01 Jan 2031 00:00:00 GMT"}, "", "429"),
])
def test_restricted_source_does_not_receive_repeated_requests_while_other_sources_work(tmp_path, code, headers, page, reason):
    first = f"https://limited-{code}.example.org"
    calls = []

    async def respond(url, **kwargs):
        calls.append(url)
        if url.startswith(first):
            return httpx.Response(code, headers=headers, text=page)
        return httpx.Response(200, text="其他来源的报道")

    async def visit():
        ctx = ToolContext(str(tmp_path), fetchImpl=respond)
        denied = await asyncio.gather(*(fetchUrlTool.handler({"url": first + path}, ctx) for path in ("/one", "/two")))
        other = await fetchUrlTool.handler({"url": f"https://available-{code}.example.org/latest"}, ctx)
        assert all(r.startswith("Error:") and reason in r for r in denied)
        assert sum(u.startswith(first) for u in calls) == 1
        assert "其他来源的报道" in other

    asyncio.run(visit())


def test_blocked_news_search_uses_matching_publisher_stories_and_names_the_source(tmp_path):
    from ruocun.tui.app.app import App
    from ruocun.tui.capabilities import Capabilities

    requests = []
    tech_feed = "https://techcrunch.com/category/artificial-intelligence/feed/"

    async def source(url, **kwargs):
        requests.append(url)
        if url == tech_feed:
            xml = ("<rss><channel><item><title>Robotics trial</title><link>https://techcrunch.com/trial</link></item>"
                   "<item><title>Chip maker expands</title><link>https://techcrunch.com/chips</link></item></channel></rss>")
            return httpx.Response(200, text=xml)
        return httpx.Response(202, text='<form id="challenge-form"></form>')

    ctx = ToolContext(str(tmp_path), fetchImpl=source)
    result = asyncio.run(webSearchTool.handler({"query": "robotics AI news", "max_results": 1}, ctx))
    assert "https://techcrunch.com/trial" in result and "https://techcrunch.com/chips" not in result
    assert "TechCrunch" in result and tech_feed in result and "验证" in result and "202" in result
    assert len(requests) == 2 and not result.startswith("Error:")
    output = []
    app = App(output.append, caps=Capabilities("none", True, 100))
    app.toolResult({"id": "s", "function": {"name": "WebSearch", "arguments": "{}"}},
                   {"role": "tool", "tool_call_id": "s", "content": result})
    assert "TechCrunch" in output[-1] and "DuckDuckGo" in output[-1] and "验证" in output[-1]


def test_rate_limited_verification_still_requires_a_new_turn_after_retry_time(tmp_path):
    calls = []

    async def response(url, **kwargs):
        calls.append(url)
        return httpx.Response(429, headers={"retry-after": "0", "x-vercel-mitigated": "challenge"})

    ctx = ToolContext(str(tmp_path), fetchImpl=response)
    for path in ("/first", "/second"):
        result = asyncio.run(fetchUrlTool.handler({"url": "https://mixed.example.org" + path}, ctx))
        assert "429" in result and "验证" in result
    assert len(calls) == 1


def test_restricted_redirect_does_not_block_other_stories_on_the_linking_site(tmp_path):
    routed = []
    source = "https://news-index.example.org"

    async def redirect(url, **kwargs):
        routed.append(url)
        if url.endswith("/restricted"):
            return httpx.Response(403, request=httpx.Request("GET", "https://locked.example.org/article"))
        return httpx.Response(200, text="可访问的现场报道", request=httpx.Request("GET", "https://other.example.org/open"))

    ctx = ToolContext(str(tmp_path), fetchImpl=redirect)
    for path in ("/restricted", "/restricted", "/open"):
        result = asyncio.run(fetchUrlTool.handler({"url": source + path}, ctx))
    assert "可访问的现场报道" in result and routed == [source + "/restricted", source + "/open"]


def test_fetch_recognizes_the_google_access_challenge_without_mistaking_a_contact_form_for_it(tmp_path):
    calls = []

    async def source(url, **kwargs):
        html = ("<form id='captcha-form' action='index'><div class='g-recaptcha'></div></form>" if "/sorry/" in url
                else "<main>联系编辑</main><form action='/contact'><div class='g-recaptcha'></div></form>")
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))

    async def extract(text, prompt):
        calls.append(text)
        return "联系编辑"

    ctx = ToolContext(str(tmp_path), fetchImpl=source, extractFromPage=extract)
    challenge = asyncio.run(fetchUrlTool.handler({"url": "https://www.google.com/sorry/index", "prompt": "新闻"}, ctx))
    contact = asyncio.run(fetchUrlTool.handler({"url": "https://paper.example.org/contact", "prompt": "联系谁"}, ctx))
    assert challenge.startswith("Error:") and "验证" in challenge
    assert len(calls) == 1 and "联系编辑" in contact


def test_long_source_address_does_not_consume_the_requested_content_budget(tmp_path):
    url = "https://budget.example.org/index?section=" + "x" * 160

    async def page(address, **kwargs):
        return httpx.Response(200, text="<main>很短的答案</main>")

    ctx = ToolContext(str(tmp_path), fetchImpl=page)
    result = asyncio.run(fetchUrlTool.handler({"url": url, "max_chars": 100}, ctx))
    assert "很短的答案" in result and url in result and "HTTP 200" in result


def test_feed_budget_only_returns_complete_articles_and_counts_visible_entries(tmp_path):
    url = "https://budget.example.org/news.xml"
    items = "".join(f"<item><title>报道 {i}</title><link>https://paper.example.org/articles/{i:03d}</link>"
                    "<pubDate>Wed, 02 Dec 2026 01:00:00 GMT</pubDate></item>" for i in range(12))

    async def provide(address, **kwargs):
        return httpx.Response(200, text="<rss><channel>" + items + "</channel></rss>")

    result = asyncio.run(fetchUrlTool.handler({"url": url, "max_chars": 100}, ToolContext(str(tmp_path), fetchImpl=provide)))
    assert "1/12 篇文章" in result and "/articles/000" in result and "报道 1" not in result


def test_fetch_uses_the_first_valid_document_base_for_article_links(tmp_path):
    async def provide(url, **kwargs):
        return httpx.Response(200, text="<head><base target='_blank'><base href='https://media.example.org/news/'>"
                              "<base href='https://wrong.example.org/'></head><a href='story'>来源</a>")

    ctx = ToolContext(str(tmp_path), fetchImpl=provide)
    result = asyncio.run(fetchUrlTool.handler({"url": "https://original.example.org/view"}, ctx))
    assert "https://media.example.org/news/story" in result and "wrong.example.org" not in result


def test_search_reports_failed_and_successful_publisher_sources_together(tmp_path):
    from ruocun.tools.fetch_cache import clearFetchCache

    clearFetchCache()

    requests = []

    async def news(url, **kwargs):
        requests.append(url)
        if "duckduckgo.com" in url:
            return httpx.Response(202, text='<form id="challenge-form"></form>')
        if "techcrunch.com" in url:
            return httpx.Response(403)
        return httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'><entry><title>AI update</title>"
                              "<link href='https://www.theverge.com/story'/></entry></feed>")

    result = asyncio.run(webSearchTool.handler({"query": "AI news"}, ToolContext(str(tmp_path), fetchImpl=news)))
    assert "TechCrunch" in result and "403" in result and "The Verge" in result and "202" in result
    assert "https://www.theverge.com/story" in result and len(requests) == 3
    clearFetchCache()

def test_narrow_terminal_keeps_the_web_outcome_visible_with_a_long_query():
    import json

    from ruocun.tui.app.app import App
    from ruocun.tui.app.turn_details import TurnDetailsPanel
    from ruocun.tui.capabilities import Capabilities

    rows = []
    app = App(rows.append, caps=Capabilities("none", True, 78))
    query = "artificial intelligence news " * 5
    content = "订阅源补充 · TechCrunch · 5 篇文章 · DuckDuckGo 要求人机验证\nhttps://techcrunch.com/feed/ (HTTP 200)"
    app.toolResult({"id": "s", "function": {"name": "WebSearch", "arguments": json.dumps({"query": query})}},
                   {"role": "tool", "tool_call_id": "s", "content": content})
    assert all(word in rows[-1] for word in ("TechCrunch", "5 篇文章", "DuckDuckGo", "要求人机验证"))
    assert "artificial intelligence news" in TurnDetailsPanel(app).render(78, 30)
