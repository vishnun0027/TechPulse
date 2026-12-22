"""One-shot import from the multi-user Supabase schema (public.*) of TechPulse 1.x.

Reads one user's feeds, topics, display name, webhooks, articles with embeddings,
and feedback. The source database is only read. Safe to run more than once.
"""

import re
from typing import Any

import psycopg
from loguru import logger
from psycopg.types.json import Jsonb

from techpulse import db, feeds
from techpulse.settings import store

BATCH = 200


class ImportErrorWithHint(RuntimeError):
    pass


IPV6_HINT = (
    "The old database host resolved to an IPv6 address, and Docker networks usually have no IPv6. "
    "Use the Supabase Session pooler instead: in the Supabase dashboard open Connect, copy the "
    "Session pooler string (host aws-0-<region>.pooler.supabase.com, port 5432, user postgres.<project-ref>), "
    "fill in your database password, set it as LEGACY_DATABASE_URL in .env, run `docker compose up -d`, then "
    "`docker compose exec app pulse import-legacy`."
)


_SERVER_ADDRESS = re.compile(r'connection to server at "([^"]+)"')


def connection_hint(error: Exception) -> str:
    """A message for a failed connection to the old database. libpq messages name the host and
    port but never the password."""
    text = str(error)
    detail = " ".join(text.split())[:300]
    unreachable = "Network is unreachable" in text or "Cannot assign requested address" in text
    address = _SERVER_ADDRESS.search(text)
    if unreachable and address and ":" in address.group(1):
        return f"Could not reach the old database over IPv6 ({detail}). {IPV6_HINT}"
    if unreachable:
        return (f"Could not reach the old database ({detail}). "
                "Check the host in LEGACY_DATABASE_URL and the server's network.")
    if "password authentication failed" in text:
        return "The old database rejected the password. Copy the connection string again from the Supabase dashboard."
    return f"Could not connect to the old database: {detail}"


def _connect_source(source_url: str) -> psycopg.Connection:
    try:
        return db.connect(source_url, connect_timeout=15)
    except psycopg.OperationalError as e:
        raise ImportErrorWithHint(connection_hint(e)) from None


def _pick_user(src: Any, user_id: str | None) -> str:
    if user_id:
        return user_id
    rows = src.execute("SELECT user_id::text AS id, email FROM public.tenant_profiles ORDER BY created_at").fetchall()
    if len(rows) == 1:
        return rows[0]["id"]
    listing = ", ".join(f"{r['id']} ({r['email']})" for r in rows) or "none"
    raise ImportErrorWithHint(f"Choose a user with --user-id. Profiles found: {listing}")


def _webhook(src: Any, value: str | None, key: str) -> str:
    if not value:
        return ""
    if not value.startswith("Encrypted:"):
        return value
    if not key:
        raise ImportErrorWithHint("Webhooks are encrypted; pass the old ENCRYPTION_KEY with --encryption-key")
    row = src.execute(
        "SELECT pgp_sym_decrypt(decode(substring(%s from 11), 'base64'), %s) AS v", (value, key)
    ).fetchone()
    return row["v"] or ""


def run(source_url: str, user_id: str | None = None, encryption_key: str = "") -> dict[str, int]:
    counts = {"feeds": 0, "articles": 0, "feedback": 0}
    with _connect_source(source_url) as src:
        uid = _pick_user(src, user_id)
        logger.info(f"Importing data of user {uid}")
        profile = src.execute(
            "SELECT full_name, slack_webhook_url, discord_webhook_url FROM public.tenant_profiles WHERE user_id = %s",
            (uid,),
        ).fetchone() or {}
        topics = src.execute(
            "SELECT value FROM public.app_config WHERE key = 'topics' AND user_id = %s", (uid,)
        ).fetchone()
        sources = src.execute(
            "SELECT id, name, url, is_active FROM public.rss_sources WHERE user_id = %s ORDER BY id", (uid,)
        ).fetchall()
        slack = _webhook(src, profile.get("slack_webhook_url"), encryption_key)
        discord = _webhook(src, profile.get("discord_webhook_url"), encryption_key)

        feed_ids: dict[int, int] = {}
        with db.conn() as c:
            for s in sources:
                row = c.execute(
                    "INSERT INTO techpulse.feeds (name, url, is_active) VALUES (%s, %s, %s) "
                    "ON CONFLICT (url) DO UPDATE SET url = EXCLUDED.url RETURNING id, (xmax = 0) AS inserted",
                    ((s["name"] or s["url"])[:200], s["url"], bool(s["is_active"])),
                ).fetchone()
                feed_ids[s["id"]] = row["id"]
                counts["feeds"] += int(row["inserted"])

        if topics and isinstance(topics["value"], dict):
            store.save_group("interests", {k: topics["value"].get(k, []) or [] for k in ("allowed", "blocked", "priority")})
        general = {"display_name": (profile.get("full_name") or "")[:50]} if profile.get("full_name") else {}
        if general:
            store.save_group("general", general)
        delivery = {k: v for k, v in (("slack_webhook_url", slack), ("discord_webhook_url", discord)) if v}
        if delivery:
            store.save_group("delivery", delivery)

        cur = src.cursor(name="legacy_articles")
        cur.itersize = BATCH
        cur.execute(
            """SELECT id::text AS id, source_id, source_url, title, content, summary, why_it_matters, topics, score,
                      novelty_score, source_quality, embedding::text AS embedding, source, is_delivered,
                      published_at, created_at
                 FROM public.articles WHERE user_id = %s AND summary IS NOT NULL ORDER BY created_at""",
            (uid,),
        )
        imported_ids: list[str] = []
        batch: list[dict] = []
        for row in cur:
            batch.append(row)
            if len(batch) >= BATCH:
                imported_ids += _insert_articles(batch, feed_ids)
                batch = []
        if batch:
            imported_ids += _insert_articles(batch, feed_ids)
        cur.close()
        counts["articles"] = len(imported_ids)

        known = {r["id"] for r in db.fetch_all("SELECT id::text AS id FROM techpulse.articles")}
        feedback = src.execute(
            "SELECT article_id::text AS article_id, signal, created_at FROM public.user_feedback "
            "WHERE user_id = %s ORDER BY created_at", (uid,)
        ).fetchall()
        with db.conn() as c:
            existing = {(r["article_id"], r["signal"], r["created_at"]) for r in c.execute(
                "SELECT article_id::text AS article_id, signal, created_at FROM techpulse.feedback").fetchall()}
            for f in feedback:
                key = (f["article_id"], f["signal"], f["created_at"])
                if f["article_id"] in known and key not in existing:
                    c.execute("INSERT INTO techpulse.feedback (article_id, signal, created_at) VALUES (%s, %s, %s)",
                              key)
                    counts["feedback"] += 1
    db.execute(
        "INSERT INTO techpulse.runtime_state (key, value, updated_at) VALUES ('legacy_import', %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (Jsonb({"user_id": uid, **counts}),),
    )
    logger.info(f"Legacy import finished: {counts}")
    return counts


def last_import() -> dict | None:
    """The result of the last successful import, or None if there was none."""
    row = db.fetch_one("SELECT value, updated_at FROM techpulse.runtime_state WHERE key = 'legacy_import'")
    return {**row["value"], "at": row["updated_at"]} if row else None


def _insert_articles(rows: list[dict], feed_ids: dict[int, int]) -> list[str]:
    inserted = []
    with db.conn() as c:
        for r in rows:
            out = c.execute(
                """INSERT INTO techpulse.articles
                       (id, feed_id, url, url_key, title, title_key, source, content, status, score, llm_score,
                        novelty_score, source_quality, embedding, summary, why_it_matters, topics, published_at,
                        created_at, processed_at, delivered_at)
                   VALUES (%(id)s, %(feed_id)s, %(url)s, %(url_key)s, %(title)s, %(title_key)s, %(source)s,
                           %(content)s, %(status)s, %(score)s, NULL, %(novelty)s, %(quality)s, %(embedding)s::vector,
                           %(summary)s, %(why)s, %(topics)s, %(published_at)s, %(created_at)s, %(created_at)s,
                           CASE WHEN %(status)s = 'delivered' THEN %(created_at)s END)
                   ON CONFLICT DO NOTHING RETURNING id::text AS id""",
                {
                    "id": r["id"],
                    "feed_id": feed_ids.get(r["source_id"]),
                    "url": r["source_url"],
                    "url_key": feeds.normalize_url(r["source_url"]),
                    "title": r["title"],
                    "title_key": feeds.title_key(r["title"] or ""),
                    "source": (r["source"] or "")[:100] or None,
                    "content": (r["content"] or "")[:6000] or None,
                    "status": "delivered" if r["is_delivered"] else "ready",
                    "score": r["score"],
                    "novelty": r["novelty_score"],
                    "quality": r["source_quality"],
                    "embedding": r["embedding"],
                    "summary": r["summary"],
                    "why": r["why_it_matters"],
                    "topics": list(r["topics"] or []),
                    "published_at": r["published_at"],
                    "created_at": r["created_at"],
                },
            ).fetchone()
            if out:
                inserted.append(out["id"])
    return inserted
