"""Enrich stage: turn queued articles into scored, summarised articles or rejections."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from loguru import logger

import httpx

from techpulse import db, embeddings, feeds
from techpulse.pipeline import StageContext, StageError, research
from techpulse.pipeline import scoring as sc

MAX_ATTEMPTS = 3
MIN_TITLE_WORDS = 4  # a title-only article needs at least this much to be worth scoring
NOVELTY_DECAY_PER_DAY = 0.15
NOVELTY_MATCHES = 5
POSITIVE = ("clicked", "saved", "more_like_this")
NEGATIVE = ("dismissed", "less_like_this")


class EnrichmentError(StageError):
    pass


@dataclass
class BatchSignals:
    """Signals computed once per batch instead of once per article."""

    quality: dict[int, float]
    liked: list[float] | None
    disliked: list[float] | None


def load_batch_signals() -> BatchSignals:
    rows = db.fetch_all(
        """SELECT a.feed_id,
                  count(DISTINCT a.id) FILTER (WHERE a.status = 'delivered') AS delivered,
                  count(DISTINCT f.article_id) FILTER (WHERE f.signal = ANY(%s)) AS positive
             FROM techpulse.articles a
             LEFT JOIN techpulse.feedback f ON f.article_id = a.id
            WHERE a.feed_id IS NOT NULL
            GROUP BY a.feed_id""",
        (list(POSITIVE),),
    )
    quality = {r["feed_id"]: sc.source_quality(r["delivered"], r["positive"]) for r in rows}
    centroids = db.fetch_one(
        """SELECT
             (SELECT avg(embedding)::text FROM techpulse.articles WHERE embedding IS NOT NULL AND id IN
                 (SELECT article_id FROM techpulse.feedback WHERE signal = ANY(%s))) AS liked,
             (SELECT avg(embedding)::text FROM techpulse.articles WHERE embedding IS NOT NULL AND id IN
                 (SELECT article_id FROM techpulse.feedback WHERE signal = ANY(%s))) AS disliked""",
        (list(POSITIVE), list(NEGATIVE)),
    )
    return BatchSignals(quality, db.parse_vector(centroids["liked"]), db.parse_vector(centroids["disliked"]))


def nearest_similarity(article_id: str, q: str) -> float:
    row = db.fetch_one(
        """SELECT 1 - (embedding <=> %(q)s::vector) AS sim FROM techpulse.articles
            WHERE embedding IS NOT NULL AND id <> %(id)s
            ORDER BY embedding <=> %(q)s::vector LIMIT 1""",
        {"q": q, "id": article_id},
    )
    return float(row["sim"]) if row and row["sim"] is not None else 0.0


def novelty(q: str) -> float:
    """1 minus the average recency-weighted similarity of the closest earlier articles."""
    rows = db.fetch_all(
        """SELECT (1 - (embedding <=> %(q)s::vector))
                  * exp(-%(decay)s * EXTRACT(EPOCH FROM (now() - COALESCE(published_at, created_at))) / 86400)
                  AS weighted
             FROM techpulse.articles
            WHERE status IN ('ready', 'delivered') AND embedding IS NOT NULL
            ORDER BY weighted DESC
            LIMIT %(n)s""",
        {"q": q, "decay": NOVELTY_DECAY_PER_DAY, "n": NOVELTY_MATCHES},
    )
    scores = [float(r["weighted"]) for r in rows if r["weighted"] is not None]
    if not scores:
        return 1.0
    return round(max(0.0, 1.0 - sum(scores) / len(scores)), 4)


def _reject(article_id: str, reason: str, score: float | None = None, q: str | None = None,
            extra: dict[str, Any] | None = None) -> str:
    extra = extra or {}
    db.execute(
        """UPDATE techpulse.articles
              SET status = 'rejected', reject_reason = %(reason)s, score = %(score)s,
                  embedding = COALESCE(%(q)s::vector, embedding), processed_at = now(),
                  novelty_score = %(novelty)s, source_quality = %(quality)s, llm_score = %(llm)s
            WHERE id = %(id)s""",
        {"reason": reason, "score": score, "q": q, "id": article_id, "novelty": extra.get("novelty"),
         "quality": extra.get("quality"), "llm": extra.get("llm")},
    )
    return "rejected"


def fill_thin_content(article_id: str, url: str | None, content: str, min_chars: int,
                      page_client: httpx.Client | None) -> str:
    """Feeds that publish only a title or a teaser get the article page's text instead."""
    if len(content) >= min_chars or page_client is None or not url:
        return content
    page = feeds.fetch_article_text(page_client, url)
    if len(page) <= len(content):
        return content
    db.execute("UPDATE techpulse.articles SET content = %s WHERE id = %s", (page, article_id))
    return page


def process(ctx: StageContext, signals: BatchSignals, row: dict, page_client: httpx.Client | None = None) -> str:
    """Returns ready, rejected, error or skipped. Never raises."""
    if ctx.stopping():
        return "skipped"
    cfg = ctx.cfg
    p = cfg.pipeline
    article_id, title = str(row["id"]), row["title"]
    try:
        content = fill_thin_content(article_id, row.get("url"), row.get("content") or "", p.min_content_chars,
                                    page_client)
        title_only = len(content) < p.min_content_chars
        if title_only and len(title.split()) < MIN_TITLE_WORDS:
            return _reject(article_id, f"too short ({len(content)} characters, page unreadable)")
        text_lower = f"{title} {content}".lower()
        if sc.is_blocked(text_lower, cfg.interests):
            return _reject(article_id, "blocked keyword")

        q = db.vector_literal(embeddings.embed(content or title))
        similarity = nearest_similarity(article_id, q)
        if similarity >= p.near_duplicate_threshold:
            return _reject(article_id, f"duplicate (similarity {similarity:.2f})", q=q)

        nov = novelty(q)
        quality = signals.quality.get(row.get("feed_id"), 0.5)
        vector = db.parse_vector(q)
        interest = sc.cosine(vector, signals.liked) - sc.cosine(vector, signals.disliked)
        tracked_hit = sc.contains_any(text_lower, cfg.interests.allowed)
        priority_hit = sc.contains_any(text_lower, cfg.interests.priority)
        # The best score the article could reach if the AI gave it full marks, a full topic match and a
        # priority topic. Only articles that cannot pass even then skip the AI call.
        best_case = sc.compute_final_score(sc.RankSignals(
            base_relevance=10.0, novelty_score=nov, source_quality=quality,
            topic_match=1.0, priority_boost=1.0, semantic_interest_score=interest,
        ))
        signals_extra = {"novelty": nov, "quality": quality}
        if best_case < p.delivery_threshold:
            return _reject(article_id, "low heuristic score", best_case, q, signals_extra)

        analysis = research.analyze(ctx.get_llm(), cfg, title, content, q, title_only=title_only)
        topics_lower = {t.lower() for t in analysis.topics}
        topic_priority = bool(topics_lower & {t.lower() for t in cfg.interests.priority})
        topic_tracked = bool(topics_lower & {t.lower() for t in cfg.interests.allowed})
        final = sc.compute_final_score(sc.RankSignals(
            base_relevance=analysis.score, novelty_score=nov, source_quality=quality,
            topic_match=sc.topic_match(analysis.topics, cfg.interests.allowed),
            priority_boost=1.0 if topic_priority or priority_hit else 0.0,
            semantic_interest_score=interest,
            # As with keywords, a tracked or priority topic outweighs a blocked one.
            is_blocked=bool(topics_lower & {t.lower() for t in cfg.interests.blocked})
            and not (topic_tracked or topic_priority or tracked_hit or priority_hit),
        ))
        signals_extra["llm"] = analysis.score
        if final < p.delivery_threshold:
            return _reject(article_id, "low score after analysis", final, q, signals_extra)

        db.execute(
            """UPDATE techpulse.articles
                  SET status = 'ready', score = %(score)s, llm_score = %(llm)s, novelty_score = %(novelty)s,
                      source_quality = %(quality)s, embedding = %(q)s::vector, summary = %(summary)s,
                      why_it_matters = %(why)s, topics = %(topics)s, processed_at = now(),
                      reject_reason = NULL, last_error = NULL
                WHERE id = %(id)s""",
            {"score": final, "llm": analysis.score, "novelty": nov, "quality": quality, "q": q,
             "summary": analysis.summary, "why": analysis.why_it_matters, "topics": analysis.topics,
             "id": article_id},
        )
        logger.info(f"Ready [{final:.1f}] {title[:70]}")
        return "ready"
    except Exception as e:  # noqa: BLE001 - one article must not stop the batch
        error = f"{type(e).__name__}: {e}"[:500]
        logger.warning(f"Enrichment failed for '{title[:60]}': {error}")
        try:
            db.execute(
                """UPDATE techpulse.articles
                      SET attempts = attempts + 1, last_error = %(error)s,
                          status = CASE WHEN attempts + 1 >= %(max)s THEN 'failed' ELSE status END
                    WHERE id = %(id)s""",
                {"error": error, "max": MAX_ATTEMPTS, "id": article_id},
            )
        except Exception as db_error:  # noqa: BLE001
            logger.error(f"Could not record the failure: {type(db_error).__name__}")
        return "error"


def run(ctx: StageContext) -> dict[str, Any]:
    if not ctx.get_llm().configured:
        raise EnrichmentError("No AI provider is configured; articles stay queued")
    rows = db.fetch_all(
        """SELECT id, feed_id, url, title, content FROM techpulse.articles
            WHERE status = 'queued' ORDER BY created_at, id LIMIT %s""",
        (ctx.cfg.pipeline.batch_size,),
    )
    stats: dict[str, Any] = {"batch": len(rows), "ready": 0, "rejected": 0, "error": 0, "skipped": 0}
    ctx.stats["enrich"] = stats
    if not rows:
        logger.info("Nothing queued for enrichment")
        return stats
    embeddings.set_hf_token(ctx.cfg.export.hf_token)
    embeddings.get_model()  # load once before the threads start
    signals = load_batch_signals()
    logger.info(f"Enriching {len(rows)} articles with {ctx.cfg.pipeline.max_concurrency} parallel calls")
    with feeds.new_page_client() as page_client, \
            ThreadPoolExecutor(max_workers=ctx.cfg.pipeline.max_concurrency) as pool:
        outcomes = list(pool.map(lambda r: process(ctx, signals, r, page_client), rows))
    for outcome in outcomes:
        stats[outcome] += 1
    logger.info(f"Enrichment finished: {stats}")
    # Single failures are normal; mostly failures means the AI provider or the database is down.
    if stats["error"] >= 3 and stats["error"] > stats["ready"]:
        raise EnrichmentError(f"{stats['error']} articles failed, {stats['ready']} succeeded")
    return stats
