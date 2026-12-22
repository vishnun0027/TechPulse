from datetime import timezone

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
