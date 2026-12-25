"""Collect, enrich and deliver against a real Postgres with pgvector."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from techpulse import feeds, settings
from techpulse.pipeline import StageContext, StageError, collect, deliver, enrich, full

pytestmark = pytest.mark.usefixtures("clean_db")

LONG = " ".join(["detailed technical explanation of the change"] * 12)


def distinct(tag: str) -> str:
    """Long text whose words are unique to the tag, so fake embeddings are far apart."""
    return " ".join(f"{tag}{i}" for i in range(60))


def rss(items):
    now = datetime.now(timezone.utc)
    body = "".join(
        f"<item><title>{t}</title><link>{u}</link><description>{d}</description>"
        f"<pubDate>{(now - timedelta(days=age)).strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate></item>"
        for t, u, d, age in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>{body}</channel></rss>'


@pytest.fixture
def feed_server(monkeypatch):
    state = {"feeds": {}, "requests": []}

    def handler(request):
        state["requests"].append(request)
        url = str(request.url)
        if url not in state["feeds"]:
            return httpx.Response(404)
        text, etag = state["feeds"][url]
        if etag and request.headers.get("if-none-match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, text=text, headers={"etag": etag} if etag else {})

    monkeypatch.setattr(feeds, "new_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(feeds.DomainThrottle, "wait", lambda self, url: None)
    return state


@pytest.fixture(autouse=True)
def article_pages(monkeypatch):
    """Article pages enrich may fetch for thin feed entries; never the network."""
    pages: dict[str, str] = {}
    monkeypatch.setattr(feeds, "fetch_article_text", lambda client, url: pages.get(url, ""))
    return pages


def add_feed(db, name, url):
    return db.fetch_one("INSERT INTO techpulse.feeds (name, url) VALUES (%s, %s) RETURNING id", (name, url))["id"]


def ctx(llm=None, **groups):
    for key, values in groups.items():
        settings.save_group(key, values)
    return StageContext(cfg=settings.load(), llm=llm)


def articles(db):
    return {r["title"]: r for r in db.fetch_all("SELECT * FROM techpulse.articles")}


def test_collect_queues_new_articles_and_remembers_them(clean_db, feed_server):
    add_feed(clean_db, "Blog", "https://blog.example/feed")
    feed_server["feeds"]["https://blog.example/feed"] = (rss([
        ("Rust 2.0 released", "https://blog.example/rust?utm_source=rss", LONG, 1),
        ("Crypto coin pumps", "https://blog.example/coin", LONG, 1),
        ("Ancient news", "https://blog.example/old", LONG, 40),
    ]), '"v1"')
    stats = collect.run(ctx(interests={"blocked": ["crypto"]}))
    assert stats["queued"] == 1 and stats["blocked"] == 1 and stats["old"] == 1
    rows = articles(clean_db)
    assert rows["Rust 2.0 released"]["status"] == "queued"
    assert rows["Rust 2.0 released"]["url_key"] == "https://blog.example/rust"
    assert rows["Crypto coin pumps"]["status"] == "rejected"
    assert rows["Crypto coin pumps"]["reject_reason"] == "blocked keyword"

    # Second run: the server answers 304, nothing new is stored.
    stats = collect.run(ctx())
    assert stats["feeds_not_modified"] == 1 and stats["queued"] == 0
    feed = clean_db.fetch_one("SELECT * FROM techpulse.feeds")
    assert feed["last_status"] == "not_modified" and feed["etag"] == '"v1"'


def test_same_story_from_another_feed_is_known(clean_db, feed_server):
    add_feed(clean_db, "A", "https://a.example/feed")
    add_feed(clean_db, "B", "https://b.example/feed")
    feed_server["feeds"]["https://a.example/feed"] = (rss([("Big Launch!", "https://a.example/x", LONG, 1)]), None)
    feed_server["feeds"]["https://b.example/feed"] = (rss([("Big launch", "https://b.example/y", LONG, 1)]), None)
    stats = collect.run(ctx())
    assert stats["queued"] == 1 and stats["known"] == 1


def test_collect_fails_only_when_no_feed_can_be_read(clean_db, feed_server):
    add_feed(clean_db, "Gone", "https://gone.example/feed")
    with pytest.raises(collect.CollectionError):
        collect.run(ctx())
    feed = clean_db.fetch_one("SELECT * FROM techpulse.feeds")
    assert feed["last_status"] == "error" and feed["consecutive_failures"] == 1
    clean_db.execute("DELETE FROM techpulse.feeds")
    with pytest.raises(collect.CollectionError, match="No active feeds"):
        collect.run(ctx())


def queue(db, title, content=LONG, feed_id=None, created=None):
    db.execute(
        "INSERT INTO techpulse.articles (feed_id, url, url_key, title, title_key, source, content, created_at) "
        "VALUES (%s, %s, %s, %s, %s, 'Src', %s, coalesce(%s, now()))",
        (feed_id, f"https://x.example/{feeds.title_key(title)}", f"https://x.example/{feeds.title_key(title)}",
         title, feeds.title_key(title), content, created))


def test_enrich_uses_the_llm_score(clean_db, fake_llm):
    queue(clean_db, "Great Python release", "python " + distinct("py"))
    queue(clean_db, "Dull marketing post", distinct("mk"))
    llm = fake_llm(analysis={
        "Great Python": {"score": 9.5, "summary": "S", "why_it_matters": "W", "topics": ["Python"]},
        "Dull marketing": {"score": 0.5, "summary": "S", "why_it_matters": "W", "topics": ["Marketing"]},
    })
    stats = enrich.run(ctx(llm, interests={"allowed": ["Python"]}))
    assert stats["ready"] == 1 and stats["rejected"] == 1
    rows = articles(clean_db)
    good, bad = rows["Great Python release"], rows["Dull marketing post"]
    assert good["status"] == "ready" and good["llm_score"] == 9.5 and good["topics"] == ["Python"]
    assert good["embedding"] is not None and good["summary"] == "S"
    assert bad["status"] == "rejected" and bad["reject_reason"] == "low score after analysis"
    assert bad["llm_score"] == 0.5 and bad["score"] < good["score"]
    assert bad["content"]  # kept, so the article can be analysed again


def test_enrich_rejects_short_blocked_and_duplicate_articles(clean_db, fake_llm):
    queue(clean_db, "Tiny", "too short")
    queue(clean_db, "Has banned word", "sponsored " + LONG)
    queue(clean_db, "Original story", LONG)
    stats = enrich.run(ctx(fake_llm(), interests={"blocked": ["sponsored"]}))
    assert stats["ready"] == 1
    queue(clean_db, "Same story again", LONG)
    enrich.run(ctx(fake_llm()))
    rows = articles(clean_db)
    assert rows["Tiny"]["reject_reason"].startswith("too short")
    assert rows["Has banned word"]["reject_reason"] == "blocked keyword"
    assert rows["Same story again"]["reject_reason"].startswith("duplicate")


def test_high_threshold_still_asks_the_ai_and_hopeless_articles_skip_it(clean_db, fake_llm, monkeypatch):
    monkeypatch.setattr(enrich, "novelty", lambda q: 0.3)  # typical once there is history; empty DBs give 1.0
    queue(clean_db, "Strong LLM paper", "llm " + distinct("strong"))
    queue(clean_db, "Weak LLM post", "llm " + distinct("weak"))
    llm = fake_llm(analysis={
        "Strong LLM": {"score": 10.0, "summary": "S", "why_it_matters": "W", "topics": ["LLM"]},
        "Weak LLM": {"score": 1.0, "summary": "S", "why_it_matters": "W", "topics": ["Marketing"]},
    })
    # A typical article's signals put it well under 5 before the AI is asked; it must still be asked.
    stats = enrich.run(ctx(llm, interests={"allowed": ["LLM"], "priority": ["LLM"]},
                           pipeline={"delivery_threshold": 5.0}))
    rows = articles(clean_db)
    assert rows["Strong LLM paper"]["status"] == "ready" and rows["Strong LLM paper"]["score"] >= 5.0
    assert rows["Weak LLM post"]["reject_reason"] == "low score after analysis"
    assert stats["ready"] == 1 and llm.calls.count("analysis") == 2

    queue(clean_db, "Anything at all", distinct("any"))
    llm = fake_llm()
    enrich.run(ctx(llm, pipeline={"delivery_threshold": 10.0}))
    assert articles(clean_db)["Anything at all"]["reject_reason"] == "low heuristic score"
    assert "analysis" not in llm.calls


def test_thin_entries_use_the_article_page_or_the_title(clean_db, fake_llm, article_pages):
    queue(clean_db, "Gemini 4 is helping scientists plan experiments", "")
    queue(clean_db, "Lyria 4 turns music generation into co-production", "")
    article_pages["https://x.example/gemini4ishelpingscientistsplanexperiments"] = distinct("gem")
    llm = fake_llm()
    stats = enrich.run(ctx(llm))
    assert stats["ready"] == 2
    rows = articles(clean_db)
    assert rows["Gemini 4 is helping scientists plan experiments"]["content"] == distinct("gem")
    assert rows["Lyria 4 turns music generation into co-production"]["content"] == ""
    prompts = [m for m in llm.prompts if "Lyria 4" in m]
    assert prompts and "Not available" in prompts[0]
    assert not [m for m in llm.prompts if "Gemini 4" in m and "Not available" in m]


def test_tracked_topic_rescues_a_blocked_keyword(clean_db, fake_llm):
    queue(clean_db, "Security researchers trace crypto theft", "security crypto " + distinct("sec"))
    queue(clean_db, "Crypto coin pumps again", "crypto " + distinct("coin"))
    queue(clean_db, "Rust compiler release", "rust " + distinct("rs"))
    llm = fake_llm(analysis={"Rust compiler": {"score": 9.0, "summary": "S", "why_it_matters": "W",
                                               "topics": ["Rust", "Crypto"]}})
    enrich.run(ctx(llm, interests={"allowed": ["Security", "Rust"], "blocked": ["crypto"]}))
    rows = articles(clean_db)
    assert rows["Security researchers trace crypto theft"]["status"] == "ready"
    assert rows["Crypto coin pumps again"]["reject_reason"] == "blocked keyword"
    # An LLM topic on the blocked list no longer zeroes a story that matches a tracked topic.
    assert rows["Rust compiler release"]["status"] == "ready"


def test_digest_takes_at_most_max_per_source(clean_db, fake_llm):
    from techpulse.pipeline import compose
    for i in range(5):
        queue(clean_db, f"Busy feed story {i}", distinct(f"busy{i}z"))
    queue(clean_db, "Quiet feed story", distinct("quiet"))
    clean_db.execute("UPDATE techpulse.articles SET source = 'Quiet' WHERE title = 'Quiet feed story'")
    enrich.run(ctx(fake_llm()))
    picked = compose.compose(ctx(delivery={"max_per_source": 2}).cfg, None).articles
    assert sorted(a["source"] for a in picked) == ["Quiet", "Src", "Src"]


def test_failing_articles_retry_then_fail_without_blocking_others(clean_db, fake_llm):
    queue(clean_db, "Broken one", distinct("alpha"))
    queue(clean_db, "Fine one", distinct("beta"))
    llm = fake_llm(fail_titles=["Broken one"])
    for _ in range(3):
        enrich.run(ctx(llm))
    rows = articles(clean_db)
    assert rows["Fine one"]["status"] == "ready"
    assert rows["Broken one"]["status"] == "failed" and rows["Broken one"]["attempts"] == 3
    assert "provider down" in rows["Broken one"]["last_error"]


def test_mostly_failing_batch_fails_the_stage(clean_db, fake_llm):
    for i in range(4):
        queue(clean_db, f"Story {i}", distinct(f"s{i}x"))
    llm = fake_llm(fail_titles=["Story"])
    with pytest.raises(enrich.EnrichmentError):
        enrich.run(ctx(llm))


def test_enrich_without_ai_provider_leaves_queue_alone(clean_db):
    queue(clean_db, "Waiting", LONG)
    with pytest.raises(enrich.EnrichmentError):
        enrich.run(StageContext(cfg=settings.load()))
    assert articles(clean_db)["Waiting"]["status"] == "queued"


def test_feedback_shapes_source_quality(clean_db):
    fid = add_feed(clean_db, "Good", "https://good.example/feed")
    for i in range(4):
        clean_db.execute(
            "INSERT INTO techpulse.articles (feed_id, url, url_key, title, title_key, status) "
            "VALUES (%s, %s, %s, %s, %s, 'delivered')", (fid, f"u{i}", f"u{i}", f"t{i}", f"t{i}"))
    ids = [r["id"] for r in clean_db.fetch_all("SELECT id FROM techpulse.articles")]
    for article_id in ids[:3]:
        clean_db.execute("INSERT INTO techpulse.feedback (article_id, signal) VALUES (%s, 'clicked')", (article_id,))
    signals = enrich.load_batch_signals()
    assert signals.quality[fid] == pytest.approx((3 + 1) / (4 + 2), abs=1e-3)


def test_deliver_marks_only_accepted_articles(clean_db, fake_llm, monkeypatch):
    queue(clean_db, "Ready A", distinct("ra"))
    queue(clean_db, "Ready B", distinct("rb"))
    enrich.run(ctx(fake_llm()))
    sent = []
    monkeypatch.setattr(deliver, "new_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(204))))
    stats = deliver.run(ctx(fake_llm(), delivery={"discord_webhook_url": "https://discord.test/hook"}))
    assert stats["delivered"] == 2 and sent
    assert {r["status"] for r in articles(clean_db).values()} == {"delivered"}
    assert deliver.run(ctx(fake_llm()))["selected"] == 0


def test_deliver_without_channels_keeps_articles_ready(clean_db, fake_llm):
    queue(clean_db, "Ready A", LONG)
    enrich.run(ctx(fake_llm()))
    stats = deliver.run(ctx(fake_llm()))
    assert stats["note"] == "no delivery channel configured"
    assert articles(clean_db)["Ready A"]["status"] == "ready"


def test_full_pipeline_runs_later_stages_after_a_failure(clean_db, fake_llm, feed_server, monkeypatch):
    queue(clean_db, "Ready A", LONG)
    add_feed(clean_db, "Gone", "https://gone.example/feed")
    monkeypatch.setattr(deliver, "new_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(204))))
    c = ctx(fake_llm(), delivery={"slack_webhook_url": "https://slack.test/hook"})
    with pytest.raises(StageError, match="collect"):
        full.run(c)
    assert c.stats["enrich"]["ready"] == 1 and c.stats["deliver"]["delivered"] == 1
