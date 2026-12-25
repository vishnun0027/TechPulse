"""Collect stage: fetch active feeds and queue new articles."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from loguru import logger

from techpulse import db, feeds
from techpulse.pipeline import StageContext, StageError
from techpulse.pipeline.scoring import is_blocked as blocked_by

FETCH_WORKERS = 6
CONTENT_LIMIT = 6000
TITLE_WINDOW_DAYS = 7  # same title within this window counts as the same story

_INSERT = """
INSERT INTO techpulse.articles
    (feed_id, url, url_key, title, title_key, source, content, published_at, status, reject_reason)
SELECT %(feed_id)s, %(url)s, %(url_key)s, %(title)s, %(title_key)s, %(source)s, %(content)s,
       %(published_at)s, %(status)s, %(reject_reason)s
WHERE NOT EXISTS (SELECT 1 FROM techpulse.articles
                  WHERE title_key = %(title_key)s AND %(title_key)s <> ''
                    AND created_at > now() - make_interval(days => %(window)s))
ON CONFLICT (url_key) DO NOTHING
RETURNING status
"""


class CollectionError(StageError):
    pass


def _update_feed(feed_id: int, result: feeds.FetchResult, status: str, error: str | None) -> None:
    db.execute(
        """UPDATE techpulse.feeds SET last_fetched_at = now(), last_status = %s, last_error = %s,
               etag = COALESCE(%s, etag), last_modified = COALESCE(%s, last_modified),
               consecutive_failures = CASE WHEN %s IN ('error', 'empty') THEN consecutive_failures + 1 ELSE 0 END
           WHERE id = %s""",
        (status, error, result.etag, result.last_modified, status, feed_id),
    )


def store_entries(feed: dict, parsed: feeds.ParsedFeed, cutoff: datetime, interests: Any) -> dict[str, int]:
    counts = {"queued": 0, "blocked": 0, "known": 0, "old": 0}
    for entry in parsed.entries:
        if entry.published_at and entry.published_at < cutoff:
            counts["old"] += 1
            continue
        content = feeds.clean_html(entry.content)[:CONTENT_LIMIT]
        is_blocked = blocked_by((entry.title + " " + content[:300]).lower(), interests)
        key = feeds.title_key(entry.title)
        params = {
            "feed_id": feed["id"],
            "url": entry.url,
            "url_key": feeds.normalize_url(entry.url),
            "title": entry.title,
            "title_key": key,
            "window": TITLE_WINDOW_DAYS,
            "source": feed["name"][:100],
            "content": content,
            "published_at": entry.published_at,
            "status": "rejected" if is_blocked else "queued",
            "reject_reason": "blocked keyword" if is_blocked else None,
        }
        with db.conn() as c:
            # Feeds are fetched in parallel; the lock stops two feeds inserting the same title at once.
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            row = c.execute(_INSERT, params).fetchone()
        if row is None:
            counts["known"] += 1
        elif is_blocked:
            counts["blocked"] += 1
        else:
            counts["queued"] += 1
    return counts


def collect_feed(ctx: StageContext, client: httpx.Client, throttle: feeds.DomainThrottle,
                 feed: dict, cutoff: datetime) -> dict[str, Any]:
    if ctx.stopping():
        return {"status": "stopped"}
    throttle.wait(feed["url"])
    result = feeds.fetch(client, feed["url"], feed.get("etag"), feed.get("last_modified"))
    if result.status == "error":
        _update_feed(feed["id"], result, "error", result.error)
        logger.warning(f"[{feed['name']}] fetch failed: {result.error}")
        return {"status": "error"}
    if result.status == "not_modified":
        _update_feed(feed["id"], result, "not_modified", None)
        return {"status": "not_modified"}
    parsed = feeds.parse(result.text, limit=ctx.cfg.pipeline.max_items_per_feed)
    if not parsed.entries:
        _update_feed(feed["id"], result, "empty", "No entries found; is this an RSS or Atom feed?")
        logger.warning(f"[{feed['name']}] no entries")
        return {"status": "empty"}
    counts = store_entries(feed, parsed, cutoff, ctx.cfg.interests)
    _update_feed(feed["id"], result, "ok", None)
    logger.info(f"[{feed['name']}] {counts['queued']} new, {counts['known']} known, "
                f"{counts['blocked']} blocked, {counts['old']} old")
    return {"status": "ok", **counts}


def run(ctx: StageContext) -> dict[str, Any]:
    active = db.fetch_all(
        "SELECT id, name, url, etag, last_modified FROM techpulse.feeds WHERE is_active ORDER BY id"
    )
    if not active:
        raise CollectionError("No active feeds")
    cutoff = datetime.now(timezone.utc) - timedelta(days=ctx.cfg.pipeline.freshness_days)
    throttle = feeds.DomainThrottle()
    with feeds.new_client() as client, ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(active))) as pool:
        results = list(pool.map(lambda f: collect_feed(ctx, client, throttle, f, cutoff), active))

    stats: dict[str, Any] = {"feeds": len(active)}
    for key in ("queued", "known", "blocked", "old"):
        stats[key] = sum(r.get(key, 0) for r in results)
    for status in ("ok", "not_modified", "empty", "error"):
        stats[f"feeds_{status}"] = sum(1 for r in results if r["status"] == status)
    ctx.stats["collect"] = stats
    logger.info(f"Collection finished: {stats}")
    reachable = stats["feeds_ok"] + stats["feeds_not_modified"]
    if not reachable and not ctx.stopping():
        raise CollectionError(f"None of {len(active)} feeds could be read")
    return stats
