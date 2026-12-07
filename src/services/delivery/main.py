import time
import httpx
import urllib.parse
import hmac
import hashlib
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Any, Optional, Tuple
from collections import defaultdict
from loguru import logger
from shared.config import settings
from shared.db import (
    supabase,
    mark_as_delivered,
    log_telemetry,
    get_tenant_profiles,
    update_source_delivery,
)
from shared.redis_client import redis, STREAM_RAW
from shared.dlp import dlp_scan_and_scrub

# Discord rejects messages over 2000 characters; the margin leaves room for the user's name
DISCORD_LIMIT = 1900
MAX_INTRO = 1000
MAX_POST_ATTEMPTS = 5
MAX_RATE_LIMIT_WAIT = 30.0


class DeliveryError(Exception):
    """A webhook did not accept a message. Raised after all users have been handled."""


# Theme Configuration is now handled dynamically by the AI in the Summarizer stage.


def group_by_themes(articles: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """
    Groups a list of articles by their calculated themes.

    Args:
        articles: List of article dictionaries.

    Returns:
        Dict[str, List[Dict[str, Any]]]: Grouped articles (max 4 per theme).
    """
    grouped = {}
    for a in articles:
        # The AI now puts the primary theme/category as the FIRST topic in the list
        topics = a.get("topics", [])
        theme = topics[0] if topics else "General Tech"

        if theme not in grouped:
            grouped[theme] = []

        if len(grouped[theme]) < 10:
            grouped[theme].append(a)
    return grouped


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…" if limit > 0 else ""


# ── Payload Builders ──────────────────────────────────────────────────────────


def _get_summarizer_lag() -> int:
    """Helper to fetch consumer group lag for summarizer-group."""
    try:
        info = redis.execute(command=["XINFO", "GROUPS", STREAM_RAW])
        if info:
            group_data = next((g for g in info if "summarizer-group" in str(g)), None)
            if group_data:
                lag_idx = group_data.index("lag")
                return group_data[lag_idx + 1]
    except Exception:
        pass
    return 0


def _build_slack_article_blocks(grouped_articles: Dict[str, List[Dict[str, Any]]], user_id: str) -> list[dict]:
    """Helper to build Slack Block Kit list of articles partitioned by themes with action links."""
    blocks = []
    for theme, articles in grouped_articles.items():
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{theme}*"}}
        )
        for a in articles:
            # Output-side DLP: Scrub any accidentally leaked PII before sending to Slack
            s_title = dlp_scan_and_scrub(a.get("title", "") or "", "slack_title", user_id).scrubbed_text[:120]
            s_summary = dlp_scan_and_scrub(a.get("summary", "") or "", "slack_summary", user_id).scrubbed_text[:250]
            s_insight = dlp_scan_and_scrub(a.get("why_it_matters", "") or "", "slack_insight", user_id).scrubbed_text[:150]
            s_url = a.get("source_url", "#")
            s_score = a.get("score", 0)
            a_id = a.get("id", "")

            # Redirect link tracking
            encoded_url = urllib.parse.quote(s_url)
            secret = settings.jwt_secret or settings.encryption_key
            click_msg = f"click:{a_id}:{user_id}:{s_url}".encode("utf-8")
            click_token = hmac.new(secret.encode("utf-8"), click_msg, hashlib.sha256).hexdigest()
            click_url = f"{settings.api_base_url}/articles/{a_id}/click?user_id={user_id}&redirect={encoded_url}&token={click_token}"

            # Feedback action links
            def make_action_url(sig: str) -> str:
                msg = f"action:{a_id}:{user_id}:{sig}".encode("utf-8")
                tok = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
                return f"{settings.api_base_url}/articles/{a_id}/action?user_id={user_id}&signal={sig}&token={tok}"

            like_url = make_action_url("more_like_this")
            dislike_url = make_action_url("less_like_this")
            save_url = make_action_url("saved")

            actions_mrkdwn = f"[ <{like_url}|👍 Like> | <{dislike_url}|👎 Dislike> | <{save_url}|📌 Save> ]"
            narrative = f"_{s_summary}_\n> {actions_mrkdwn}"
            if s_insight:
                narrative += f"\n> *Insight:* {s_insight}"

            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"• <{click_url}|{s_title}>\n  {narrative}",
                    },
                    "accessory": {
                        "type": "button",
                        "text": {"type": "plain_text", "text": f"{s_score}"},
                        "url": click_url,
                    },
                }
            )
        blocks.append({"type": "divider"})
    return blocks


def slack_payload(
    grouped_articles: Dict[str, List[Dict[str, Any]]], user_id: str, intro: Optional[str] = None
) -> Dict[str, Any]:
    """Generates a Slack Block Kit payload for the digest."""
    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "TechPulse Smart Digest"},
        }
    ]

    if intro:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": f"_{intro}_"}}
        )

    blocks.append({"type": "divider"})
    total_count = sum(len(v) for v in grouped_articles.values())

    # Build article blocks but respect Slack's 50-block limit
    article_blocks = _build_slack_article_blocks(grouped_articles, user_id)

    # We need to leave room for the footer (1 block) and header/divider (3 blocks)
    # Total limit: 50. Headers/Intro/Divider = 3-4 blocks. Footer = 1 block.
    # Safe limit for article blocks = 45.
    if len(blocks) + len(article_blocks) > 49:
        logger.warning(f"Slack payload exceeds block limit ({len(blocks) + len(article_blocks)}). Truncating.")
        article_blocks = article_blocks[:49 - len(blocks)]
        # Remove trailing divider if any
        if article_blocks and article_blocks[-1]["type"] == "divider":
            article_blocks.pop()

    blocks.extend(article_blocks)

    # Add System Health context footer
    lag = _get_summarizer_lag()
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"*System Health* - {total_count} delivered | {lag} items in processing queue",
                }
            ],
        }
    )

    return {"blocks": blocks}


def _discord_entry(
    number: int, title: str, score: Any, summary: str, insight: str, url: str, click_url: str, actions: str
) -> str:
    """Formats one article, shortened so that it always fits in a single Discord message."""
    insight_label = "\n> **Insight:** " if insight else ""
    title = _shorten(title, 200)

    def build(summary: str, insight: str) -> str:
        return f"{head}\n> {summary}{insight_label}{insight}{tail}\n\n"

    # Very long article URLs: drop the tracking and feedback links, then the link itself
    for head, tail in (
        (f"**{number}. [{title}](<{click_url}>)** (Score: {score})", f"\n> Actions: {actions}"),
        (f"**{number}. [{title}](<{url}>)** (Score: {score})", ""),
        (f"**{number}. {title}** (Score: {score})", ""),
    ):
        room = DISCORD_LIMIT - len(build("", ""))
        if room >= 200:
            break

    # Each text gets half of the room, plus whatever the other one leaves unused
    short_summary = _shorten(summary, max(room // 2, room - len(insight)))
    return build(short_summary, _shorten(insight, room - len(short_summary)))


def discord_payload_chunks(
    grouped_articles: Dict[str, List[Dict[str, Any]]], user_id: str, intro: Optional[str] = None
) -> List[Tuple[Dict[str, Any], List[str]]]:
    """
    Generates Discord Markdown payloads, split into chunks to stay under character limits.
    Each payload comes with the source URLs of the articles it contains.
    """
    chunks = []
    urls: List[str] = []
    current = "# TechPulse Smart Digest\n\n"
    if intro:
        current += f"*{_shorten(intro, MAX_INTRO)}*\n\n---\n"
    total_count = sum(len(v) for v in grouped_articles.values())

    for theme, articles in grouped_articles.items():
        theme_header = f"## {_shorten(theme, 100)}\n"
        if len(current) + len(theme_header) > DISCORD_LIMIT:
            chunks.append(({"content": current}, urls))
            current, urls = theme_header, []
        else:
            current += theme_header

        for i, a in enumerate(articles, 1):
            # Output-side DLP: Scrub any accidentally leaked PII before sending to Discord
            scrubbed_title = dlp_scan_and_scrub(a.get("title", "") or "", "discord_title", user_id).scrubbed_text
            scrubbed_summary = dlp_scan_and_scrub(a.get("summary", "") or "", "discord_summary", user_id).scrubbed_text
            scrubbed_insight = dlp_scan_and_scrub(a.get("why_it_matters", "") or "", "discord_insight", user_id).scrubbed_text

            a_id = a.get("id", "")
            orig_url = a.get("source_url", "#")
            encoded_url = urllib.parse.quote(orig_url)
            secret = settings.jwt_secret or settings.encryption_key
            click_msg = f"click:{a_id}:{user_id}:{orig_url}".encode("utf-8")
            click_token = hmac.new(secret.encode("utf-8"), click_msg, hashlib.sha256).hexdigest()
            click_url = f"{settings.api_base_url}/articles/{a_id}/click?user_id={user_id}&redirect={encoded_url}&token={click_token}"

            def make_action_url(sig: str) -> str:
                msg = f"action:{a_id}:{user_id}:{sig}".encode("utf-8")
                tok = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
                return f"{settings.api_base_url}/articles/{a_id}/action?user_id={user_id}&signal={sig}&token={tok}"

            like_url = make_action_url("more_like_this")
            dislike_url = make_action_url("less_like_this")
            save_url = make_action_url("saved")

            actions = f"[👍 Like]({like_url}) | [👎 Dislike]({dislike_url}) | [📌 Save]({save_url})"

            entry = _discord_entry(
                i, scrubbed_title, a["score"], scrubbed_summary, scrubbed_insight, orig_url, click_url, actions
            )
            if len(current) + len(entry) > DISCORD_LIMIT:
                chunks.append(({"content": current}, urls))
                current, urls = entry, []
            else:
                current += entry
            urls.append(orig_url)

    if current:
        chunks.append(({"content": current}, urls))

    # Add Stats Footer to the last chunk
    lag = _get_summarizer_lag()
    footer = f"\n---\n**System Health**: {total_count} articles | {lag} items in processing queue"

    last_payload = chunks[-1][0]
    if len(last_payload["content"]) + len(footer) <= DISCORD_LIMIT:
        last_payload["content"] += footer
    else:
        chunks.append(({"content": footer}, []))

    return chunks


def _get_delivery_data(target_user_id: Optional[str] = None, digest: Optional[Dict[str, Any]] = None) -> dict:
    """Prepares the mapped articles by user for the delivery run."""
    if digest:
        return {digest["user_id"]: digest}

    all_articles = (
        supabase.table("articles")
        .select(
            "id, user_id, title, summary, why_it_matters, source_url, source, score, topics"
        )
        .gte(
            "created_at",
            (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(),
        )
        .eq("is_delivered", False)
        .gte("score", 3.0)
        .execute()
    ).data or []

    if target_user_id:
        all_articles = [a for a in all_articles if a["user_id"] == target_user_id]

    articles_by_user = defaultdict(list)
    for a in all_articles:
        uid = a.get("user_id")
        if uid:
            articles_by_user[uid].append(a)
    return articles_by_user


def _post(client: httpx.Client, url: str, payload: dict) -> Tuple[Optional[str], bool]:
    """
    Posts to a webhook, waiting and retrying when rate limited.
    Returns (error, whether the next message is worth trying). The error never
    contains the webhook URL, because anyone who has that URL can post to the channel.
    """
    for attempt in range(1, MAX_POST_ATTEMPTS + 1):
        try:
            response = client.post(url, json=payload, timeout=10)
        except Exception as e:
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
        time.sleep(max(wait, 0.5))
    # 400 means this message was refused; anything else also affects the next one
    return f"HTTP {response.status_code}", response.status_code == 400


def _deliver_to_user_webhooks(
    client: httpx.Client, user_id: str, profile: dict, content: Any, digest: Optional[dict]
) -> Tuple[int, List[str]]:
    """
    Sends one user's articles to Slack and Discord. Articles that no channel
    accepted stay undelivered, so the next run sends them again.
    Returns the number of delivered articles and the errors.
    """
    user_name = (profile.get("full_name") or "Tech Explorer")[:50]

    if digest:
        grouped = digest["sections"]
        intro = digest.get("intro")
    else:
        grouped = group_by_themes(content)
        intro = None

    all_urls = [a["source_url"] for theme_list in grouped.values() for a in theme_list]
    logger.info(f"Delivering {len(all_urls)} articles to {user_name} ({user_id})...")

    slack_url = profile.get("slack_webhook_url")
    discord_url = profile.get("discord_webhook_url")

    if not slack_url and not discord_url:
        logger.info(f"User {user_id} has no webhooks configured.")
        return 0, []

    accepted: set[str] = set()
    errors: List[str] = []

    if slack_url:
        payload = slack_payload(grouped, user_id, intro=_shorten(intro, MAX_INTRO) if intro else None)
        payload["blocks"][0]["text"]["text"] = f"Hi {user_name}, here is your TechPulse Digest"
        error, _ = _post(client, slack_url, payload)
        if error:
            errors.append(f"Slack: {error}")
        else:
            # Only article blocks have a button; the last articles may have been cut off
            sent = sum("accessory" in block for block in payload["blocks"])
            accepted.update(all_urls[:sent])
            logger.success(f"Slack (User {user_id})")

    if discord_url:
        chunks = discord_payload_chunks(grouped, user_id, intro=intro)
        first = chunks[0][0]
        first["content"] = first["content"].replace("Smart Digest", f"Digest for {user_name}", 1)
        for i, (payload, urls) in enumerate(chunks, 1):
            error, keep_going = _post(client, discord_url, payload)
            if error:
                errors.append(f"Discord message {i}/{len(chunks)}: {error}")
                if not keep_going:
                    break
            else:
                accepted.update(urls)
                logger.success(f"Discord chunk {i}/{len(chunks)} (User {user_id})")

    for error in errors:
        logger.error(f"Delivery failed for {user_id}: {error}")

    delivered_urls = [u for u in all_urls if u in accepted]
    if delivered_urls:
        mark_as_delivered(delivered_urls, user_id)
        update_source_delivery(delivered_urls, user_id)
    return len(delivered_urls), errors


def deliver(
    target_user_id: Optional[str] = None, digest: Optional[Dict[str, Any]] = None
) -> None:
    """
    Main delivery entry point.

    If digest is provided, it uses the pre-built narrative structure.
    Otherwise, it fetches pending articles and groups them automatically.
    """
    articles_by_user = _get_delivery_data(target_user_id, digest)
    if not articles_by_user:
        logger.warning("No articles ready to send")
        return

    # Load decrypted profiles if encryption key is configured
    if settings.encryption_key:
        from shared.db import get_decrypted_tenant_profiles
        profiles_list = get_decrypted_tenant_profiles(settings.encryption_key)
    else:
        profiles_list = get_tenant_profiles()
    tenant_profiles = {p["user_id"]: p for p in profiles_list}
    total_delivered_count = 0
    errors: List[str] = []

    with httpx.Client(timeout=15.0) as client:
        for user_id, content in articles_by_user.items():
            profile = tenant_profiles.get(user_id)
            if not profile:
                logger.warning(f"User {user_id} has articles but no profile, skipping.")
                continue

            delivered_count, user_errors = _deliver_to_user_webhooks(client, user_id, profile, content, digest)
            total_delivered_count += delivered_count
            errors.extend(user_errors)

    log_telemetry(
        "delivery",
        {"count": total_delivered_count, "users_reached": len(articles_by_user)},
    )
    if errors:
        raise DeliveryError("; ".join(errors))


if __name__ == "__main__":
    deliver()
