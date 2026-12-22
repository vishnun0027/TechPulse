"""Delivery stage: send the digest to Slack and Discord.

Only articles that a channel accepted are marked delivered; everything else
stays ready and goes out with the next digest.
"""

import time
import urllib.parse
from typing import Any

import httpx
from loguru import logger

from techpulse import db, security
from techpulse.pipeline import StageContext, StageError
from techpulse.pipeline.compose import Digest, compose

DISCORD_LIMIT = 1900  # Discord rejects messages over 2000 characters
MAX_INTRO = 1000
SLACK_MAX_BLOCKS = 49
MAX_POST_ATTEMPTS = 5
MAX_RATE_LIMIT_WAIT = 30.0
SIGNALS = {"more_like_this": "Like", "less_like_this": "Dislike", "saved": "Save"}


class DeliveryError(StageError):
    """A channel did not accept a message."""


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…" if limit > 0 else ""


class Links:
    """Builds tracked links when a public URL is configured, plain links otherwise."""

    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        try:
            security.sign("probe")
        except security.SecretKeyMissing:
            self.base = ""

    @property
    def tracked(self) -> bool:
        return bool(self.base)

    def click(self, a: dict) -> str:
        url = a["url"]
        if not self.tracked:
            return url
        token = security.sign(security.click_message(str(a["id"]), url))
        return f"{self.base}/articles/{a['id']}/click?redirect={urllib.parse.quote(url, safe='')}&token={token}"

    def action(self, a: dict, signal: str) -> str:
        token = security.sign(security.action_message(str(a["id"]), signal))
        return f"{self.base}/articles/{a['id']}/action?signal={signal}&token={token}"


def _title(a: dict, breaking: float) -> str:
    prefix = "BREAKING: " if (a.get("score") or 0) >= breaking else ""
    return prefix + (a.get("title") or "")


def _score(a: dict) -> str:
    return f"{float(a.get('score') or 0):.1f}"


def slack_payload(sections: dict[str, list[dict]], links: Links, intro: str | None, name: str,
                  queue_depth: int, breaking: float = 11.0) -> dict[str, Any]:
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text",
                                                       "text": shorten(f"Hi {name}, here is your TechPulse digest", 150)}}]
    if intro:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"_{shorten(intro, MAX_INTRO)}_"}})
    blocks.append({"type": "divider"})
    article_blocks: list[dict] = []
    for theme, articles in sections.items():
        article_blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{shorten(theme, 100)}*"}})
        for a in articles:
            click = links.click(a)
            text = f"• <{click}|{shorten(_title(a, breaking), 120)}>\n  _{shorten(a.get('summary') or '', 250)}_"
            if links.tracked:
                actions = " | ".join(f"<{links.action(a, s)}|{label}>" for s, label in SIGNALS.items())
                text += f"\n> [ {actions} ]"
            insight = shorten(a.get("why_it_matters") or "", 150)
            if insight:
                text += f"\n> *Insight:* {insight}"
            article_blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": shorten(text, 3000)},
                "accessory": {"type": "button", "text": {"type": "plain_text", "text": _score(a)}, "url": click},
            })
        article_blocks.append({"type": "divider"})
    room = SLACK_MAX_BLOCKS - len(blocks)
    if len(article_blocks) > room:
        logger.warning(f"Slack digest has {len(blocks) + len(article_blocks)} blocks; truncating")
        article_blocks = article_blocks[:room]
    if article_blocks and article_blocks[-1]["type"] == "divider":
        article_blocks.pop()
    blocks.extend(article_blocks)
    count = sum("accessory" in b for b in article_blocks)
    blocks.append({"type": "context", "elements": [{
        "type": "mrkdwn", "text": f"*System health*: {count} delivered | {queue_depth} waiting for analysis"}]})
    return {"blocks": blocks}


def _discord_entry(number: int, a: dict, links: Links, breaking: float) -> str:
    """One article, shortened so it always fits in a single Discord message."""
    summary = a.get("summary") or ""
    insight = a.get("why_it_matters") or ""
    insight_label = "\n> **Insight:** " if insight else ""
    title = shorten(_title(a, breaking), 200)
    score = _score(a)
    actions = ""
    if links.tracked:
        actions = " | ".join(f"[{label}](<{links.action(a, s)}>)" for s, label in SIGNALS.items())

    def build(head: str, tail: str, s: str, i: str) -> str:
        return f"{head}\n> {s}{insight_label}{i}{tail}\n\n"

    # Very long article URLs: drop the tracking and feedback links, then the link itself.
    options = [
        (f"**{number}. [{title}](<{links.click(a)}>)** (Score: {score})", f"\n> {actions}" if actions else ""),
        (f"**{number}. [{title}](<{a['url']}>)** (Score: {score})", ""),
        (f"**{number}. {title}** (Score: {score})", ""),
    ]
    for head, tail in options:
        room = DISCORD_LIMIT - len(build(head, tail, "", ""))
        if room >= 200:
            break
    short_summary = shorten(summary, max(room // 2, room - len(insight)))
    return build(head, tail, short_summary, shorten(insight, room - len(short_summary)))


def discord_payload_chunks(sections: dict[str, list[dict]], links: Links, intro: str | None, name: str,
                           queue_depth: int, breaking: float = 11.0) -> list[tuple[dict, list[str]]]:
    """Discord messages under the size limit, each with the IDs of the articles it contains."""
    chunks: list[tuple[dict, list[str]]] = []
    ids: list[str] = []
    current = f"# TechPulse digest for {shorten(name, 50)}\n\n"
    if intro:
        current += f"*{shorten(intro, MAX_INTRO)}*\n\n---\n"
    total = sum(len(v) for v in sections.values())
    for theme, articles in sections.items():
        header = f"## {shorten(theme, 100)}\n"
        if len(current) + len(header) > DISCORD_LIMIT:
            chunks.append(({"content": current}, ids))
            current, ids = header, []
        else:
            current += header
        for i, a in enumerate(articles, 1):
            entry = _discord_entry(i, a, links, breaking)
            if len(current) + len(entry) > DISCORD_LIMIT:
                chunks.append(({"content": current}, ids))
                current, ids = entry, []
            else:
                current += entry
            ids.append(str(a["id"]))
    if current:
        chunks.append(({"content": current}, ids))
    footer = f"\n---\n**System health**: {total} articles | {queue_depth} waiting for analysis"
    last = chunks[-1][0]
    if len(last["content"]) + len(footer) <= DISCORD_LIMIT:
        last["content"] += footer
    else:
        chunks.append(({"content": footer}, []))
    return chunks


def post(client: httpx.Client, url: str, payload: dict, sleep=time.sleep) -> tuple[str | None, bool]:
    """Posts to a webhook, waiting and retrying when rate limited.

    Returns (error, whether the next message is worth trying). The error never
    contains the webhook URL, because anyone who has it can post to the channel.
    """
    response = None
    for attempt in range(1, MAX_POST_ATTEMPTS + 1):
        try:
            response = client.post(url, json=payload, timeout=10)
        except Exception as e:  # noqa: BLE001
            return type(e).__name__, False
        if response.is_success:
            return None, True
        if response.status_code != 429 or attempt == MAX_POST_ATTEMPTS:
            break
        try:
            wait = float(response.headers.get("Retry-After", 2))
        except ValueError:
            wait = 2.0
        if wait > MAX_RATE_LIMIT_WAIT:
            break
        sleep(max(wait, 0.5))
    # 400 means this message was refused; anything else affects the next one too.
    return f"HTTP {response.status_code}", response.status_code == 400


def send(client: httpx.Client, digest: Digest, cfg: Any, queue_depth: int = 0,
         sleep=time.sleep) -> tuple[list[str], list[str]]:
    """Sends the digest to every configured channel. Returns (accepted article IDs, errors)."""
    links = Links(cfg.general.public_base_url)
    name = (cfg.general.display_name or "Tech Explorer")[:50]
    breaking = cfg.pipeline.breaking_threshold
    order = [str(a["id"]) for articles in digest.sections.values() for a in articles]
    accepted: set[str] = set()
    errors: list[str] = []

    if cfg.delivery.slack_webhook_url:
        payload = slack_payload(digest.sections, links, digest.intro, name, queue_depth, breaking)
        error, _ = post(client, cfg.delivery.slack_webhook_url, payload, sleep)
        if error:
            errors.append(f"Slack: {error}")
        else:
            # Only article blocks have a button; the last articles may have been cut off.
            sent = sum("accessory" in b for b in payload["blocks"])
            accepted.update(order[:sent])
            logger.info(f"Slack accepted {sent} articles")

    if cfg.delivery.discord_webhook_url:
        chunks = discord_payload_chunks(digest.sections, links, digest.intro, name, queue_depth, breaking)
        for i, (payload, ids) in enumerate(chunks, 1):
            error, keep_going = post(client, cfg.delivery.discord_webhook_url, payload, sleep)
            if error:
                errors.append(f"Discord message {i}/{len(chunks)}: {error}")
                if not keep_going:
                    break
            else:
                accepted.update(ids)
        logger.info(f"Discord accepted {len([i for i in order if i in accepted])} articles")

    for error in errors:
        logger.error(f"Delivery failed: {error}")
    return [i for i in order if i in accepted], errors


def mark_delivered(ids: list[str]) -> int:
    if not ids:
        return 0
    return db.execute(
        "UPDATE techpulse.articles SET status = 'delivered', delivered_at = now() "
        "WHERE id = ANY(%s::uuid[]) AND status = 'ready'",
        (ids,),
    )


def new_client() -> httpx.Client:
    return httpx.Client(timeout=15.0)


def queue_depth() -> int:
    row = db.fetch_one("SELECT count(*) AS n FROM techpulse.articles WHERE status = 'queued'")
    return int(row["n"]) if row else 0


def run(ctx: StageContext) -> dict[str, Any]:
    cfg = ctx.cfg
    stats: dict[str, Any] = {"selected": 0, "delivered": 0}
    ctx.stats["deliver"] = stats
    if not (cfg.delivery.slack_webhook_url or cfg.delivery.discord_webhook_url):
        stats["note"] = "no delivery channel configured"
        logger.warning("No Slack or Discord webhook configured; nothing sent")
        return stats
    llm = ctx.get_llm()
    digest = compose(cfg, llm)
    stats["selected"] = len(digest.articles)
    if digest.empty:
        logger.info("No articles above the delivery threshold")
        return stats
    with new_client() as client:
        ids, errors = send(client, digest, cfg, queue_depth())
    stats["delivered"] = mark_delivered(ids)
    if errors:
        stats["errors"] = errors
        raise DeliveryError("; ".join(errors))
    return stats
