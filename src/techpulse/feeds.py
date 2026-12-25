"""Feed fetching and parsing, URL and title normalisation."""

import calendar
import ipaddress
import random
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import feedparser
import httpx

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
]
FETCH_TIMEOUT = httpx.Timeout(20.0)
MAX_FEED_BYTES = 10 * 1024 * 1024
DOMAIN_GAP_SECONDS = 2.0
PAGE_TIMEOUT = httpx.Timeout(10.0)
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_PAGE_REDIRECTS = 3
PAGE_TEXT_LIMIT = 6000

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "referrer",
    "gclid", "fbclid", "mc_cid", "mc_eid", "ncid", "ref_src", "ref_url", "_hsenc", "_hsmi", "mkt_tok",
}
_TAG_RE = re.compile(r"<[^>]+>")


def normalize_url(url: str) -> str:
    """Drops tracking parameters and fragments so the same article has one key."""
    if not url:
        return ""
    p = urlparse(url.strip())
    query = sorted((k, v) for k, v in parse_qsl(p.query) if k.lower() not in TRACKING_PARAMS)
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path, p.params, urlencode(query), ""))


def title_key(title: str) -> str:
    return "".join(ch for ch in title.lower() if ch.isalnum())[:100]


def clean_html(html: str) -> str:
    if not html:
        return ""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style"]):
            tag.extract()
        text = soup.get_text(separator=" ")
    except Exception:  # noqa: BLE001 - fall back to a regex on malformed markup
        text = _TAG_RE.sub(" ", html)
    return " ".join(text.split())


class DomainThrottle:
    """Keeps at least DOMAIN_GAP_SECONDS between requests to the same host."""

    def __init__(self, gap: float = DOMAIN_GAP_SECONDS, sleep=time.sleep):
        self.gap = gap
        self.sleep = sleep
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, url: str) -> None:
        host = urlparse(url).netloc
        if not host:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(host, 0.0))
            self._next[host] = start + self.gap
        if start > now:
            self.sleep(start - now)


@dataclass
class FetchResult:
    status: str  # ok | not_modified | error
    text: str = ""
    etag: str | None = None
    last_modified: str | None = None
    error: str | None = None


def _headers(etag: str | None, last_modified: str | None) -> dict[str, str]:
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
        "Accept-Language": "en-US,en;q=0.5",
        "Accept-Encoding": "gzip, deflate, br, zstd",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return headers


def _read(response: httpx.Response) -> FetchResult:
    if response.status_code == 304:
        return FetchResult("not_modified")
    if not response.is_success:
        return FetchResult("error", error=f"HTTP {response.status_code}")
    if len(response.content) > MAX_FEED_BYTES:
        return FetchResult("error", error="Feed is larger than 10 MB")
    return FetchResult(
        "ok",
        text=response.text,
        etag=response.headers.get("etag"),
        last_modified=response.headers.get("last-modified"),
    )


def fetch(client: httpx.Client, url: str, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
    """Fetches a feed with conditional headers. Servers that reject HTTP/2 or have
    broken TLS chains get one retry over HTTP/1.1 without certificate checks, as
    before; feed content is public and only parsed, never executed."""
    headers = _headers(etag, last_modified)
    try:
        return _read(client.get(url, headers=headers))
    except (httpx.ProtocolError, httpx.ConnectError) as first:
        try:
            with httpx.Client(http2=False, verify=False, timeout=FETCH_TIMEOUT, follow_redirects=True) as fallback:
                return _read(fallback.get(url, headers=headers))
        except httpx.HTTPError as e:
            return FetchResult("error", error=f"{type(first).__name__}, then {type(e).__name__}")
    except httpx.HTTPError as e:
        return FetchResult("error", error=type(e).__name__)


# ── Article pages (for feeds that publish only titles) ────────────────────────


def is_public_url(url: str) -> bool:
    """True when the URL is http(s) and every address its host resolves to is public.
    Article links come from third-party feeds, so they must not reach the database,
    the Docker network or cloud metadata endpoints."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(ipaddress.ip_address(a.split("%", 1)[0]).is_global for a in addresses)


def extract_article_text(html: str) -> str:
    """Main text of an article page: <article>, else <main>, else the body, without navigation."""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg"]):
            tag.extract()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paragraphs = [" ".join(p.get_text(" ").split()) for p in root.find_all("p")]
        text = " ".join(t for t in paragraphs if len(t) > 40)
        if len(text) < 200:
            text = " ".join(root.get_text(" ").split())
    except Exception:  # noqa: BLE001 - fall back to a regex on malformed markup
        text = " ".join(_TAG_RE.sub(" ", html).split())
    return text[:PAGE_TEXT_LIMIT]


def new_page_client() -> httpx.Client:
    # Redirects are followed by fetch_article_text so that every hop is checked.
    return httpx.Client(http2=True, timeout=PAGE_TIMEOUT, follow_redirects=False)


def fetch_article_text(client: httpx.Client, url: str) -> str:
    """Text of the article at url, or "" when it cannot be read. Never raises."""
    headers = {"User-Agent": random.choice(USER_AGENTS), "Accept": "text/html,application/xhtml+xml;q=0.9",
               "Accept-Language": "en-US,en;q=0.5"}
    try:
        for _ in range(MAX_PAGE_REDIRECTS + 1):
            if not is_public_url(url):
                return ""
            with client.stream("GET", url, headers=headers) as response:
                if response.is_redirect and response.headers.get("location"):
                    url = urljoin(url, response.headers["location"])
                    continue
                if not response.is_success or "html" not in response.headers.get("content-type", ""):
                    return ""
                body = b""
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > MAX_PAGE_BYTES:
                        return ""
                encoding = response.encoding or "utf-8"
            return extract_article_text(body.decode(encoding, errors="replace"))
    except (httpx.HTTPError, LookupError):
        return ""
    return ""


@dataclass
class Entry:
    url: str
    title: str
    content: str
    published_at: datetime | None


@dataclass
class ParsedFeed:
    title: str
    entries: list[Entry] = field(default_factory=list)
    bozo: bool = False


def parse(text: str, limit: int = 15) -> ParsedFeed:
    feed = feedparser.parse(text)
    entries = []
    for e in feed.entries[:limit]:
        url = (e.get("link") or e.get("id") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        content = e.get("summary", "") or ""
        if not content and e.get("content"):
            content = e["content"][0].get("value", "")
        stamp: Any = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc) if stamp else None
        entries.append(Entry(url=url, title=(e.get("title") or "").strip()[:300] or url,
                             content=content[:20000], published_at=published))
    return ParsedFeed(title=(feed.feed.get("title") or "").strip(), entries=entries, bozo=bool(feed.bozo))


def new_client() -> httpx.Client:
    return httpx.Client(http2=True, timeout=FETCH_TIMEOUT, follow_redirects=True)


# ── Feed overview (UI and CLI) ────────────────────────────────────────────────


def overview() -> list[dict]:
    """Every feed with its fetch status, article counts per status and quality score."""
    from techpulse import db
    from techpulse.pipeline.scoring import source_quality

    rows = db.fetch_all(
        """SELECT f.id, f.name, f.url, f.is_active, f.last_fetched_at, f.last_status, f.last_error,
                  f.consecutive_failures, f.created_at,
                  count(a.id) FILTER (WHERE a.status = 'queued') AS queued,
                  count(a.id) FILTER (WHERE a.status = 'ready') AS ready,
                  count(a.id) FILTER (WHERE a.status = 'delivered') AS delivered,
                  count(a.id) FILTER (WHERE a.status = 'rejected') AS rejected,
                  count(a.id) AS total
             FROM techpulse.feeds f LEFT JOIN techpulse.articles a ON a.feed_id = f.id
            GROUP BY f.id ORDER BY lower(f.name)""")
    positive = {r["feed_id"]: r["n"] for r in db.fetch_all(
        """SELECT a.feed_id, count(DISTINCT fb.article_id) AS n FROM techpulse.feedback fb
             JOIN techpulse.articles a ON a.id = fb.article_id
            WHERE fb.signal IN ('clicked', 'saved', 'more_like_this') GROUP BY a.feed_id""")}
    for r in rows:
        r["quality"] = source_quality(r["delivered"], positive.get(r["id"], 0))
    return rows
