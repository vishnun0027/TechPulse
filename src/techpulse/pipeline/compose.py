"""Digest composition: choose articles, group them by theme, write an introduction."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from techpulse import db

SECTION_THEMES: dict[str, list[str]] = {
    "Generative AI": ["llm", "gpt", "claude", "gemini", "llama", "transformer", "fine-tuning"],
    "Developer Tools": ["api", "sdk", "framework", "library", "release", "open source", "github", "yaml",
                        "spec", "decoder", "compiler", "tool", "cli", "dev"],
    "Industry": ["funding", "acquisition", "startup", "ipo", "layoffs", "valuation"],
    "Security": ["vulnerability", "breach", "cve", "exploit", "patch", "malware"],
    "Regulation": ["regulation", "policy", "gdpr", "ban", "law", "government", "compliance"],
    "Research": ["paper", "arxiv", "benchmark", "study", "dataset", "model", "research", "science",
                 "physics", "breakthrough"],
    "Quiet Signals": [],
}
CANDIDATE_LIMIT = 200
INTRO_STORIES = 8


@dataclass
class Digest:
    sections: dict[str, list[dict]]
    intro: str | None
    articles: list[dict] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.articles


def assign_theme(article: dict) -> str:
    text = f"{article.get('title', '')} {article.get('summary', '')}".lower()
    for theme, keywords in SECTION_THEMES.items():
        if keywords and any(k in text for k in keywords):
            return theme
    return "Quiet Signals"


def group_by_theme(articles: list[dict]) -> dict[str, list[dict]]:
    sections: dict[str, list[dict]] = {theme: [] for theme in SECTION_THEMES}
    for a in articles:
        sections[assign_theme(a)].append(a)
    return {k: v for k, v in sections.items() if v}


def with_seniority_boost(articles: list[dict], now: datetime | None = None) -> list[dict]:
    """Adds one point per day waiting, so good articles never starve behind newer ones."""
    now = now or datetime.now(timezone.utc)
    for a in articles:
        age_days = (now - a["processed_at"]).total_seconds() / 86400 if a.get("processed_at") else 0.0
        a["virtual_score"] = float(a["score"] or 0) + max(0.0, age_days)
    return sorted(articles, key=lambda a: a["virtual_score"], reverse=True)


def cap_per_source(articles: list[dict], per_source: int) -> list[dict]:
    """Keeps the best per_source articles of each source, in the given order."""
    taken: dict[str, int] = {}
    out = []
    for a in articles:
        source = (a.get("source") or "").lower()
        if taken.get(source, 0) < per_source:
            taken[source] = taken.get(source, 0) + 1
            out.append(a)
    return out


def select_articles(threshold: float, limit: int, per_source: int | None = None) -> list[dict]:
    rows = db.fetch_all(
        """SELECT id, url, title, summary, why_it_matters, score, source, topics, processed_at
             FROM techpulse.articles
            WHERE status = 'ready' AND score >= %s
            ORDER BY score DESC
            LIMIT %s""",
        (threshold, CANDIDATE_LIMIT),
    )
    ranked = with_seniority_boost(rows)
    return (cap_per_source(ranked, per_source) if per_source else ranked)[:limit]


def write_intro(llm: Any, articles: list[dict]) -> str | None:
    """Two-sentence introduction. A failure here must not hold back the digest."""
    titles = "\n".join(f"- {a['title']}" for a in articles[:INTRO_STORIES])
    try:
        return llm.chat(
            [{"role": "user", "content": "Write a 2-sentence tech briefing introduction for these stories. "
                                         "Be direct, no fluff, plain text only. Start with the most important "
                                         f"theme.\nStories:\n{titles}"}],
            role="summary",
            temperature=0.3,
            purpose="digest_intro",
            max_tokens=400,
        )[:1000]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Digest introduction failed, sending without it: {e}")
        return None


def compose(cfg: Any, llm: Any) -> Digest:
    articles = select_articles(cfg.pipeline.delivery_threshold, cfg.delivery.digest_size, cfg.delivery.max_per_source)
    if not articles:
        return Digest(sections={}, intro=None, articles=[])
    intro = write_intro(llm, articles) if llm is not None and llm.configured else None
    return Digest(sections=group_by_theme(articles), intro=intro, articles=articles)
