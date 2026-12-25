from datetime import timezone

import httpx
import pytest

from techpulse import feeds

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>Example Feed</title>
<item><title>First &amp; best</title><link>https://example.com/1?utm_source=x</link>
<description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description>
<pubDate>Mon, 21 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>No date</title><link>https://example.com/2</link><description>Body</description></item>
<item><title>Bad link</title><link>javascript:alert(1)</link></item>
</channel></rss>"""

ATOM = """<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>Atom</title>
<entry><title>Entry</title><link href="https://example.org/e"/><id>urn:1</id>
<updated>2026-12-20T08:00:00Z</updated><content type="html">&lt;p&gt;Text&lt;/p&gt;</content></entry></feed>"""


def test_normalize_url_drops_tracking_and_fragment():
    assert feeds.normalize_url("HTTPS://Example.com/a?b=2&utm_source=x&a=1#frag") == "https://example.com/a?a=1&b=2"
    assert feeds.normalize_url("") == ""


def test_title_key():
    assert feeds.title_key("Hello, World! 2026") == "helloworld2026"


def test_parse_rss():
    parsed = feeds.parse(RSS)
    assert parsed.title == "Example Feed"
    assert [e.title for e in parsed.entries] == ["First & best", "No date"]
    assert parsed.entries[0].published_at.tzinfo == timezone.utc
    assert parsed.entries[0].published_at.hour == 10
    assert parsed.entries[1].published_at is None


def test_parse_atom_uses_content():
    parsed = feeds.parse(ATOM)
    assert parsed.entries[0].url == "https://example.org/e"
    assert "Text" in parsed.entries[0].content


def test_parse_limit():
    assert len(feeds.parse(RSS, limit=1).entries) == 1


def test_clean_html():
    assert feeds.clean_html("<p>Hello <b>world</b><script>x()</script></p>") == "Hello world"
    assert feeds.clean_html("") == ""


def test_domain_throttle_spaces_requests_per_host():
    waits = []
    throttle = feeds.DomainThrottle(gap=2.0, sleep=waits.append)
    throttle.wait("https://a.example/1")
    throttle.wait("https://b.example/1")
    throttle.wait("https://a.example/2")
    assert len(waits) == 1 and 1.5 < waits[0] <= 2.0


def test_fetch_conditional_and_errors():
    import httpx

    def handler(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        if request.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, text=RSS, headers={"etag": '"v1"'})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        first = feeds.fetch(client, "https://example.com/feed")
        assert first.status == "ok" and first.etag == '"v1"'
        assert feeds.fetch(client, "https://example.com/feed", etag='"v1"').status == "not_modified"
        missing = feeds.fetch(client, "https://example.com/missing")
        assert missing.status == "error" and missing.error == "HTTP 404"


ARTICLE_HTML = """<html><head><title>T</title><script>var x = 1;</script></head><body>
<nav>Home | Blog | About us and a long menu line that should not be included</nav>
<article><h1>Gemini 4 helps scientists</h1>
<p>Researchers used the model to plan experiments across three labs and cut the design time in half.</p>
<p>The team released the evaluation harness and the prompts so others can reproduce the results, along with the raw lab notes from every run.</p>
</article><footer>Copyright notice that is long enough to count as a paragraph if it were one</footer>
</body></html>"""


def test_extract_article_text_prefers_article_paragraphs():
    text = feeds.extract_article_text(ARTICLE_HTML)
    assert text.startswith("Researchers used the model")
    assert "evaluation harness" in text
    assert "menu" not in text and "Copyright" not in text and "var x" not in text


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin", "http://localhost:8089/", "http://10.0.0.5/", "http://169.254.169.254/latest",
    "http://[::1]/", "ftp://example.com/file", "javascript:alert(1)", "https:///nohost",
])
def test_is_public_url_rejects_private_and_odd_urls(url):
    assert not feeds.is_public_url(url)


def test_is_public_url_accepts_public_addresses(monkeypatch):
    monkeypatch.setattr(feeds.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("142.250.1.1", 443))])
    assert feeds.is_public_url("https://blog.example/post")
    monkeypatch.setattr(feeds.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("142.250.1.1", 443)), (2, 1, 6, "", ("10.0.0.1", 443))])
    assert not feeds.is_public_url("https://blog.example/post")


def _page_client(routes):
    def handler(request):
        status, headers, body = routes.get(str(request.url), (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body)
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_fetch_article_text_follows_checked_redirects(monkeypatch):
    checked = []
    monkeypatch.setattr(feeds, "is_public_url", lambda u: checked.append(u) or "internal" not in u)
    html = {"content-type": "text/html; charset=utf-8"}
    client = _page_client({
        "https://a.example/p": (301, {"location": "/q"}, b""),
        "https://a.example/q": (200, html, ARTICLE_HTML.encode()),
        "https://a.example/to-internal": (302, {"location": "http://internal.example/secret"}, b""),
        "https://a.example/pdf": (200, {"content-type": "application/pdf"}, b"%PDF"),
        "https://a.example/huge": (200, html, b"<p>" + b"x" * (feeds.MAX_PAGE_BYTES + 10) + b"</p>"),
    })
    assert "evaluation harness" in feeds.fetch_article_text(client, "https://a.example/p")
    assert checked[:2] == ["https://a.example/p", "https://a.example/q"]
    assert feeds.fetch_article_text(client, "https://a.example/to-internal") == ""
    assert feeds.fetch_article_text(client, "https://a.example/pdf") == ""
    assert feeds.fetch_article_text(client, "https://a.example/huge") == ""
    assert feeds.fetch_article_text(client, "https://a.example/missing") == ""
