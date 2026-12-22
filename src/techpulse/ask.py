"""Cited answers over the analysed article archive."""

import threading
from typing import Any

from cachetools import TTLCache

from techpulse import db, embeddings
from techpulse.llm import LLMClient

MIN_SIMILARITY = 0.35
SOURCES = 5

PROMPT = """You are TechPulse, an analyst answering questions from the reader's own curated article archive.
Answer only from the numbered articles provided. If they do not answer the question, say so plainly.
Cite sources inline as [1], [2] matching the article numbers. Keep the answer under 250 words.
Use short paragraphs or simple "- " bullet lines; no other formatting."""

_cache: TTLCache = TTLCache(maxsize=64, ttl=3600)
_cache_lock = threading.Lock()


def retrieve(question: str, limit: int = SOURCES) -> list[dict[str, Any]]:
    q = db.vector_literal(embeddings.embed(question))
    rows = db.fetch_all(
        """SELECT id::text AS id, title, url, summary, why_it_matters, published_at,
                  1 - (embedding <=> %(q)s::vector) AS similarity
             FROM techpulse.articles
            WHERE status IN ('ready', 'delivered') AND embedding IS NOT NULL
              AND 1 - (embedding <=> %(q)s::vector) > %(min)s
            ORDER BY embedding <=> %(q)s::vector
            LIMIT %(n)s""",
        {"q": q, "min": MIN_SIMILARITY, "n": limit},
    )
    for r in rows:
        r["similarity"] = round(float(r["similarity"]), 3)
        r["published_at"] = r["published_at"].isoformat() if r["published_at"] else None
    return rows


def answer(cfg: Any, question: str, llm: LLMClient | None = None) -> dict[str, Any]:
    question = question.strip()
    key = " ".join(question.lower().split())
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    embeddings.set_hf_token(cfg.export.hf_token)
    sources = retrieve(question)
    if not sources:
        result = {"question": question, "answer": "No saved articles match this question.", "sources": []}
    else:
        context = "\n\n".join(
            f"[{i}] {s['title']} ({(s['published_at'] or 'unknown date')[:10]})\n"
            f"Summary: {s['summary']}\nWhy it matters: {s['why_it_matters']}"
            for i, s in enumerate(sources, 1)
        )
        llm = llm or LLMClient(cfg)
        text = llm.chat(
            [{"role": "system", "content": PROMPT},
             {"role": "user", "content": f"ARTICLES:\n{context}\n\nQUESTION: {question}"}],
            role="research", temperature=0.2, purpose="ask",
        )
        result = {"question": question, "answer": text, "sources": sources}
    with _cache_lock:
        _cache[key] = result
    return result


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
