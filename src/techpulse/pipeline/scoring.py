"""Ranking formula. Weights are deliberately not user settings."""

import functools
import math
import re
from dataclasses import dataclass
from typing import Any

WEIGHTS = {
    "base_relevance": 0.30,
    "novelty_score": 0.20,
    "source_quality": 0.15,
    "topic_match": 0.15,
    "priority_boost": 0.05,
    "semantic_interest_score": 0.15,
}
HEURISTIC_BASE_RELEVANCE = 4.0  # stands in for the LLM score before the LLM is asked


@dataclass
class RankSignals:
    base_relevance: float  # 0 to 10, from the LLM
    novelty_score: float  # 0 to 1
    source_quality: float  # 0 to 1
    topic_match: float  # 0 to 1
    priority_boost: float  # 0 or 1
    semantic_interest_score: float = 0.0  # -1 to 1
    is_blocked: bool = False


def compute_final_score(s: RankSignals, weights: dict[str, float] = WEIGHTS) -> float:
    if s.is_blocked:
        return 0.0
    score = (
        s.base_relevance * weights["base_relevance"]
        + s.novelty_score * weights["novelty_score"] * 10.0
        + s.source_quality * weights["source_quality"] * 10.0
        + s.topic_match * weights["topic_match"] * 10.0
        + s.priority_boost * weights["priority_boost"] * 10.0
        + s.semantic_interest_score * weights["semantic_interest_score"] * 10.0
    )
    return round(max(0.0, min(score, 10.0)), 4)


def topic_match(article_topics: list[str], tracked: list[str]) -> float:
    """Jaccard overlap of AI-extracted topics and tracked topics; neutral 0.5 without data."""
    if not article_topics or not tracked:
        return 0.5
    a = {t.lower() for t in article_topics}
    b = {t.lower() for t in tracked}
    return round(len(a & b) / len(a | b), 4)


@functools.lru_cache(maxsize=512)
def _word_pattern(word: str) -> re.Pattern[str]:
    # Whole words or phrases, with an optional plural: "LLM" matches "LLMs" but "AI" no longer matches "said".
    return re.compile(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?:s|es)?(?![a-z0-9])")


def contains_any(text_lower: str, words: list[str]) -> bool:
    return any(_word_pattern(w.strip()).search(text_lower) for w in words if w and w.strip())


def is_blocked(text_lower: str, interests: Any) -> bool:
    """A blocked keyword rejects an article unless it also matches a tracked or priority topic,
    so "crypto" blocks coin news but not a security story about crypto theft when Security is tracked."""
    if not contains_any(text_lower, interests.blocked):
        return False
    return not contains_any(text_lower, [*interests.allowed, *interests.priority])


def cosine(u: list[float] | None, v: list[float] | None) -> float:
    if not u or not v or len(u) != len(v):
        return 0.0
    dot = sum(x * y for x, y in zip(u, v))
    nu = math.sqrt(sum(x * x for x in u))
    nv = math.sqrt(sum(x * x for x in v))
    return dot / (nu * nv) if nu and nv else 0.0


def source_quality(delivered: int, positive: int) -> float:
    """Smoothed share of delivered articles that got positive feedback; 0.5 without data."""
    return round(max(0.1, min(1.0, (positive + 1) / (delivered + 2))), 4)
