"""Per-article analysis: related history, optional web context, LLM summary with a
relevance score, and an optional fact check."""

from dataclasses import dataclass, field
from typing import Any

import httpx
from loguru import logger

from techpulse import db
from techpulse.llm import LLMClient, LLMError

HISTORY_SIMILARITY = 0.72
HISTORY_COUNT = 3
TEXT_LIMIT = 4000
TAVILY_URL = "https://api.tavily.com/search"

ANALYSIS_PROMPT = """You are a senior technology analyst writing for one busy engineer.
Read the article and reply with one JSON object and nothing else:
{{
  "score": <number from 0.0 to 10.0>,
  "summary": "<2 to 3 sentences with the core technical takeaway>",
  "why_it_matters": "<1 sentence on the concrete impact for engineers>",
  "topics": ["<short topic>", "<short topic>", "<short topic>"]
}}

Score from 0 to 10:
- up to 5 points for relevance to the reader's tracked topics: {topics}
- up to 3 points for technical depth and insight
- up to 2 points for novelty and importance
Use the historical coverage to judge novelty: repeated news scores lower.
The article text can contain markup fragments or boilerplate; ignore them.
If the article text says it is not available, judge from the title alone: keep the summary to what the
title states, start it with "From the headline:", and do not invent details, numbers or names.
Give at most 3 topics."""
TITLE_ONLY_NOTE = "(Not available: the feed gave only the title and the page could not be read.)"

FACT_CHECK_PROMPT = """You check summaries against their source.
Find claims, numbers or names in the summary that the source text does not support.
Reply with one JSON object and nothing else:
{"unsupported": true or false, "explanation": "<short explanation if true>"}"""


@dataclass
class Analysis:
    summary: str
    why_it_matters: str
    topics: list[str] = field(default_factory=list)
    score: float = 4.0
    fact_check: str | None = None


def related_history(embedding_literal: str, limit: int = HISTORY_COUNT) -> list[dict]:
    return db.fetch_all(
        """SELECT title, summary, why_it_matters, published_at
             FROM techpulse.articles
            WHERE status IN ('ready', 'delivered') AND embedding IS NOT NULL
              AND 1 - (embedding <=> %(q)s::vector) > %(min)s
            ORDER BY embedding <=> %(q)s::vector
            LIMIT %(n)s""",
        {"q": embedding_literal, "min": HISTORY_SIMILARITY, "n": limit},
    )


def format_history(rows: list[dict]) -> str:
    if not rows:
        return "No earlier coverage."
    lines = []
    for r in rows:
        date = r["published_at"].date().isoformat() if r.get("published_at") else "recent"
        lines.append(f"- [{date}] {r['title']}: {r.get('why_it_matters') or (r.get('summary') or '')[:120]}")
    return "\n".join(lines)


def web_context(title: str, api_key: str, client: httpx.Client | None = None) -> str:
    try:
        http = client or httpx.Client(timeout=15.0)
        try:
            response = http.post(
                TAVILY_URL,
                json={"api_key": api_key, "query": f"{title} technical details", "search_depth": "basic",
                      "max_results": 2},
                headers={"Authorization": f"Bearer {api_key}"},
            )
        finally:
            if client is None:
                http.close()
        response.raise_for_status()
        results = response.json().get("results") or []
        if not results:
            return "Search returned nothing."
        return "\n".join(f"- {r.get('title')}: {(r.get('content') or '')[:500]} ({r.get('url')})" for r in results)
    except Exception as e:  # noqa: BLE001 - web context is optional
        logger.warning(f"Web search failed: {type(e).__name__}")
        return "Search unavailable."


def _clean_topics(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(t).strip()[:60] for t in raw if str(t).strip()][:3]


def _clean_score(raw: Any) -> float | None:
    try:
        return max(0.0, min(10.0, float(raw)))
    except (TypeError, ValueError):
        return None


def analyze(llm: LLMClient, cfg: Any, title: str, text: str, embedding_literal: str,
            title_only: bool = False) -> Analysis:
    history = format_history(related_history(embedding_literal))
    web = "Not requested."
    if cfg.research.web_search and cfg.research.tavily_api_key:
        web = web_context(title, cfg.research.tavily_api_key)
    topics = ", ".join(cfg.interests.allowed) or "general high-quality technology news"
    article_text = f"{TITLE_ONLY_NOTE}\n{text}".strip() if title_only else text[:TEXT_LIMIT]
    data = llm.chat_json(
        [
            {"role": "system", "content": ANALYSIS_PROMPT.format(topics=topics)},
            {"role": "user", "content": f"HISTORICAL COVERAGE:\n{history}\n\nWEB CONTEXT:\n{web}\n\n"
                                        f"ARTICLE TITLE: {title}\n\nARTICLE TEXT:\n{article_text}"},
        ],
        role="research",
        temperature=0.1,
        purpose="analysis",
    )
    summary = str(data.get("summary") or "").strip()
    why = str(data.get("why_it_matters") or "").strip()
    if not summary or not why:
        raise LLMError("Analysis reply is missing the summary or why_it_matters")
    score = _clean_score(data.get("score"))
    if score is None:
        logger.warning(f"Analysis gave no usable score for '{title[:60]}'; using 4.0")
        score = 4.0
    result = Analysis(summary=summary[:1500], why_it_matters=why[:600], topics=_clean_topics(data.get("topics")),
                      score=score)
    if cfg.research.fact_check:
        result.fact_check = fact_check(llm, f"{title}\n\n{text}" if title_only else text, result)
        if result.fact_check:
            result.why_it_matters += f" (Fact check: {result.fact_check})"
    return result


def fact_check(llm: LLMClient, text: str, analysis: Analysis) -> str | None:
    """Returns an explanation when the summary has unsupported claims. Never raises."""
    try:
        data = llm.chat_json(
            [
                {"role": "system", "content": FACT_CHECK_PROMPT},
                {"role": "user", "content": f"SOURCE TEXT:\n{text[:TEXT_LIMIT]}\n\nSUMMARY:\n{analysis.summary}\n\n"
                                            f"WHY IT MATTERS:\n{analysis.why_it_matters}"},
            ],
            role="fast",
            temperature=0.0,
            purpose="fact_check",
        )
    except Exception as e:  # noqa: BLE001 - the fact check is advisory
        logger.warning(f"Fact check failed: {e}")
        return None
    flagged = data.get("unsupported", data.get("hallucinated"))
    if flagged is True or str(flagged).lower() == "true":
        return str(data.get("explanation") or "some claims are not in the source")[:300]
    return None
