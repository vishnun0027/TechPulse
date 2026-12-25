"""Declarative settings schema.

Every runtime setting is declared once here with its type, default, bounds and
help text. The API serves this schema, the UI renders forms from it, and the
store validates saves against it.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

FIELD_TYPES = {"text", "int", "float", "bool", "url", "cron", "timezone", "list"}


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    type: str
    default: Any = None
    help: str = ""
    env: tuple[str, ...] = ()
    secret: bool = False
    min: float | None = None
    max: float | None = None
    placeholder: str = ""
    max_length: int = 500
    pattern: str | None = None
    pattern_hint: str = ""

    def __post_init__(self) -> None:
        assert self.type in FIELD_TYPES, self.type


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    description: str
    fields: tuple[Field, ...]
    test: str | None = None
    page: str = "settings"
    field_map: dict[str, Field] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        self.field_map.update({f.key: f for f in self.fields})


def _llm_group(key: str, label: str, description: str, base_url: str, key_env: str,
               models: tuple[str, str, str], model_envs: tuple[tuple[str, ...], ...]) -> Group:
    return Group(
        key=key,
        label=label,
        description=description,
        test=key,
        fields=(
            Field("enabled", "Use this provider", "bool", True),
            Field(
                "base_url", "API base URL", "url", base_url,
                help="Any OpenAI-compatible endpoint, for example https://api.groq.com/openai/v1, "
                     "https://integrate.api.nvidia.com/v1, https://api.openai.com/v1 or "
                     "http://host.docker.internal:11434/v1 for a local Ollama.",
            ),
            Field("api_key", "API key", "text", "", env=(key_env,), secret=True,
                  help="For keyless local servers such as Ollama, enter any placeholder value."),
            Field("summary_model", "Digest model", "text", models[0], env=model_envs[0],
                  help="Writes the digest introduction."),
            Field("research_model", "Analysis model", "text", models[1], env=model_envs[1],
                  help="Summarises and scores each article and answers questions."),
            Field("fast_model", "Fact-check model", "text", models[2], env=model_envs[2],
                  help="Checks summaries against the source text. A small, fast model is enough."),
        ),
    )


GROUPS: tuple[Group, ...] = (
    Group(
        "general", "General", "How digests address you and where their links point.",
        fields=(
            Field("display_name", "Your name", "text", "Tech Explorer", env=("DISPLAY_NAME",),
                  max_length=50, help="Used in the digest greeting."),
            Field("public_base_url", "Public URL of this app", "url", "",
                  env=("PUBLIC_BASE_URL", "API_BASE_URL"),
                  placeholder="https://pulse.example.com",
                  help="Digest links go through this address to record clicks and feedback. "
                       "Leave empty to link straight to articles without feedback buttons."),
        ),
    ),
    _llm_group(
        "llm_primary", "AI provider (primary)", "Tried first for every AI call.",
        "https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY",
        ("nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3.5-super-vl-120b-a12b",
         "nvidia/nemotron-3.5-bolt-e4b"),
        (("NVIDIA_MODEL",), ("NVIDIA_MODEL",), ("NVIDIA_FAST_MODEL",)),
    ),
    _llm_group(
        "llm_fallback", "AI provider (fallback)", "Used when the primary provider is not set up or keeps failing.",
        "https://api.groq.com/openai/v1", "GROQ_API_KEY",
        ("openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"),
        (("GROQ_MODEL",), ("GROQ_RESEARCH_MODEL",), ("GROQ_FAST_MODEL",)),
    ),
    Group(
        "delivery", "Delivery", "Where digests are sent. Set at least one channel.",
        test="delivery",
        fields=(
            Field("slack_webhook_url", "Slack incoming webhook", "url", "", env=("SLACK_WEBHOOK_URL",),
                  secret=True, placeholder="https://hooks.slack.com/services/...",
                  help="Anyone with this URL can post to the channel, so it is stored encrypted."),
            Field("discord_webhook_url", "Discord webhook", "url", "", env=("DISCORD_WEBHOOK_URL",),
                  secret=True, placeholder="https://discord.com/api/webhooks/..."),
            Field("digest_size", "Articles per digest", "int", 12, env=("TOP_N_ARTICLES",), min=1, max=40),
            Field("max_per_source", "Max articles per source", "int", 3, min=1, max=40,
                  help="Keeps one busy feed from filling the digest. Extra articles wait for a later digest."),
        ),
    ),
    Group(
        "pipeline", "Pipeline", "Collection limits and the scores that decide what you see.",
        fields=(
            Field("freshness_days", "Ignore articles older than (days)", "int", 14,
                  env=("COLLECTION_INTERVAL_DAYS",), min=1, max=90),
            Field("max_items_per_feed", "Newest items read per feed", "int", 15, min=1, max=100),
            Field("batch_size", "Articles analysed per pipeline run", "int", 50, min=1, max=500,
                  help="Each one can cost up to two AI calls."),
            Field("max_concurrency", "Parallel AI calls", "int", 3, env=("MAX_CONCURRENCY",), min=1, max=16,
                  help="Raise only if your provider's rate limit allows it."),
            Field("min_content_chars", "Minimum article text (characters)", "int", 200, min=0, max=5000,
                  help="Shorter feed entries are read from the article page; if that fails, "
                       "they are scored from the title alone."),
            Field("delivery_threshold", "Delivery threshold (0 to 10)", "float", 3.5,
                  env=("DELIVERY_THRESHOLD",), min=0, max=10,
                  help="Articles scoring below this are rejected. Check rejected articles before changing it."),
            Field("breaking_threshold", "Breaking-news threshold (0 to 10)", "float", 8.0,
                  env=("BREAKING_THRESHOLD",), min=0, max=10,
                  help="Articles at or above this are marked BREAKING in the digest."),
            Field("near_duplicate_threshold", "Duplicate similarity (0.5 to 1)", "float", 0.92,
                  env=("NEAR_DUPLICATE_THRESHOLD",), min=0.5, max=1.0,
                  help="Articles at least this similar to an earlier one are dropped as duplicates."),
        ),
    ),
    Group(
        "research", "Research", "Extra context and checks for each article.",
        test="research",
        fields=(
            Field("fact_check", "Fact-check summaries", "bool", True,
                  help="One extra AI call per article; flags claims missing from the source."),
            Field("web_search", "Add web search context", "bool", False, env=("ENABLE_WEB_SEARCH",),
                  help="Uses Tavily to add background from the web."),
            Field("tavily_api_key", "Tavily API key", "text", "", env=("TAVILY_API_KEY",), secret=True),
        ),
    ),
    Group(
        "schedule", "Schedule", "When jobs run, as cron expressions (minute hour day month weekday).",
        fields=(
            Field("timezone", "Time zone", "timezone", "UTC", env=("TECHPULSE_TIMEZONE",),
                  help="IANA name such as Europe/Berlin or Asia/Kolkata."),
            Field("collect_enabled", "Collect feeds", "bool", True),
            Field("collect_cron", "Collect schedule", "cron", "0 */3 * * *",
                  help="Fetches new articles into the queue."),
            Field("pipeline_enabled", "Run pipeline", "bool", True),
            Field("pipeline_cron", "Pipeline schedule", "cron", "0 */6 * * *",
                  help="Collects, analyses and sends a digest."),
            Field("export_enabled", "Export to Hugging Face", "bool", True,
                  help="Runs only when the export settings are complete."),
            Field("export_cron", "Export schedule", "cron", "0 0 * * 0"),
            Field("purge_enabled", "Delete old data", "bool", True),
            Field("purge_cron", "Clean-up schedule", "cron", "0 1 * * 0"),
        ),
    ),
    Group(
        "retention", "Retention", "How long articles and job history are kept.",
        fields=(
            Field("retention_days", "Keep data for (days)", "int", 90, min=7, max=3650,
                  help="Older articles, feedback, job runs and AI call logs are deleted by the clean-up job."),
        ),
    ),
    Group(
        "monitoring", "Monitoring", "Report scheduled job results to Healthchecks.io.",
        test="monitoring",
        fields=(
            Field("healthchecks_ping_key", "Healthchecks ping key", "text", "", env=("HC_PING_KEY",),
                  secret=True,
                  help="Jobs report to the checks techpulse-collect, techpulse-pipeline, "
                       "techpulse-hf-export and techpulse-purge."),
            Field("healthchecks_url", "Healthchecks ping URL", "url", "https://hc-ping.com",
                  env=("HC_PING_URL",)),
        ),
    ),
    Group(
        "export", "Export", "Weekly archive of analysed articles as a Hugging Face dataset.",
        test="export",
        fields=(
            Field("hf_token", "Hugging Face token", "text", "", env=("HF_TOKEN",), secret=True,
                  help="Needs write access to the dataset. Also used to download the embedding model."),
            Field("hf_repo_id", "Dataset repository", "text", "", env=("HF_REPO_ID",),
                  placeholder="username/techpulse-archive",
                  pattern=r"^[\w.-]+/[\w.-]+$", pattern_hint="Use the form owner/name."),
            Field("hf_private", "Private dataset", "bool", True),
        ),
    ),
    Group(
        "interests", "Interests", "Topics that steer scoring and filtering.",
        page="interests",
        fields=(
            Field("allowed", "Tracked topics", "list", [],
                  help="The AI scores articles by relevance to these. Also used for topic matching."),
            Field("blocked", "Blocked keywords", "list", [],
                  help="Articles containing any of these in the title or text are dropped before analysis."),
            Field("priority", "Priority topics", "list", [],
                  help="Matching articles get a score boost."),
        ),
    ),
)

GROUP_MAP: dict[str, Group] = {g.key: g for g in GROUPS}

_URL_SCHEMES = {"http", "https"}


def validate(f: Field, value: Any) -> Any:
    """Returns the normalised value or raises ValueError with a user-facing message."""
    t = f.type
    if t == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError("Must be on or off.")
    if t in ("int", "float"):
        if isinstance(value, bool):
            raise ValueError("Must be a number.")
        try:
            num = int(value) if t == "int" else float(value)
        except (TypeError, ValueError):
            raise ValueError("Must be a whole number." if t == "int" else "Must be a number.") from None
        if t == "int" and isinstance(value, float) and not value.is_integer():
            raise ValueError("Must be a whole number.")
        if f.min is not None and num < f.min:
            raise ValueError(f"Must be at least {f.min:g}.")
        if f.max is not None and num > f.max:
            raise ValueError(f"Must be at most {f.max:g}.")
        return num
    if t == "list":
        if isinstance(value, str):
            value = value.split(",")
        if not isinstance(value, list):
            raise ValueError("Must be a list of words or phrases.")
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Every entry must be text.")
            item = item.strip().strip("\"'").strip()
            if not item:
                continue
            if len(item) > 100:
                raise ValueError("Entries must be at most 100 characters.")
            if item.lower() not in seen:
                seen.add(item.lower())
                out.append(item)
        if len(out) > 200:
            raise ValueError("At most 200 entries.")
        return out
    if not isinstance(value, str):
        raise ValueError("Must be text.")
    value = value.strip()
    if len(value) > f.max_length:
        raise ValueError(f"Must be at most {f.max_length} characters.")
    if value == "":
        return ""
    if t == "url":
        parsed = urlparse(value)
        if parsed.scheme not in _URL_SCHEMES or not parsed.netloc:
            raise ValueError("Must be a full http:// or https:// URL.")
        return value.rstrip("/") if f.key in ("public_base_url", "base_url", "healthchecks_url") else value
    if t == "cron":
        if not croniter.is_valid(value) or len(value.split()) != 5:
            raise ValueError("Must be a 5-field cron expression, for example 0 */6 * * *.")
        return value
    if t == "timezone":
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown time zone. Use an IANA name such as Europe/London.") from None
        return value
    if f.pattern and not re.match(f.pattern, value):
        raise ValueError(f.pattern_hint or "Invalid format.")
    return value


def parse_env(f: Field, raw: str) -> Any:
    """Converts an environment string to the field's type, or raises ValueError."""
    if f.type == "bool":
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError("not a boolean")
    if f.type == "list":
        return validate(f, raw.split(","))
    return validate(f, raw)
