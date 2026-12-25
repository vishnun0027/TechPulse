"""Shared test setup.

The real .env is never read: it can hold production credentials. Integration
tests run against TEST_DATABASE_URL (a disposable Postgres with pgvector) and are
skipped when it is not set.
"""

import hashlib
import math
import os
import re

import pytest

LEGACY_ENV = (
    "GROQ_API_KEY", "GROQ_MODEL", "GROQ_RESEARCH_MODEL", "GROQ_FAST_MODEL", "NVIDIA_API_KEY", "NVIDIA_MODEL",
    "NVIDIA_FAST_MODEL", "API_BASE_URL", "PUBLIC_BASE_URL", "TOP_N_ARTICLES", "COLLECTION_INTERVAL_DAYS",
    "HF_TOKEN", "HF_REPO_ID", "HC_PING_KEY", "HC_PING_URL", "TAVILY_API_KEY", "ENABLE_WEB_SEARCH",
    "SLACK_WEBHOOK_URL", "DISCORD_WEBHOOK_URL", "ENCRYPTION_KEY", "JWT_SECRET", "LEGACY_DATABASE_URL",
    "DELIVERY_THRESHOLD", "BREAKING_THRESHOLD", "NEAR_DUPLICATE_THRESHOLD", "MAX_CONCURRENCY", "DISPLAY_NAME",
)
for _name in LEGACY_ENV:
    os.environ.pop(_name, None)
os.environ["TECHPULSE_ENV_FILE"] = os.path.join(os.path.dirname(__file__), "does-not-exist.env")
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL or "postgresql://nobody@127.0.0.1:1/none"
os.environ["SECRET_KEY"] = "test-secret-key"
os.environ["ADMIN_PASSWORD"] = "correct horse battery staple"
os.environ["API_TOKEN"] = "test-api-token"
os.environ["WORKER_HEARTBEAT_FILE"] = os.path.join(os.path.dirname(__file__), ".heartbeat-test")

from techpulse.config import reset_bootstrap_cache  # noqa: E402

reset_bootstrap_cache()

TABLES = ("feedback", "articles", "feeds", "settings", "job_runs", "llm_calls", "runtime_state")


def fake_embed(text: str) -> list[float]:
    """Deterministic bag-of-words vector: texts sharing words point the same way."""
    vec = [0.0] * 768
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        h = int(hashlib.md5(word.encode()).hexdigest(), 16)
        vec[h % 768] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec] if any(vec) else [1.0] + [0.0] * 767


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    from techpulse import embeddings

    monkeypatch.setattr(embeddings, "embed", fake_embed)
    monkeypatch.setattr(embeddings, "get_model", lambda: None)


@pytest.fixture(scope="session")
def database():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    from techpulse import db

    with db.connect(TEST_DATABASE_URL, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS techpulse CASCADE")
    db.close_pool()
    db.migrate()
    yield db
    db.close_pool()


@pytest.fixture
def clean_db(database):
    with database.conn() as c:
        c.execute("TRUNCATE " + ", ".join(f"techpulse.{t}" for t in TABLES) + " RESTART IDENTITY CASCADE")
    from techpulse import ask
    from techpulse.web import auth

    ask.clear_cache()
    auth.login_limiter.reset()
    auth.link_limiter.reset()
    return database


class FakeLLM:
    """Stands in for LLMClient. `analysis` maps a title substring to a reply dict."""

    configured = True

    def __init__(self, analysis=None, default=None, fail_titles=(), intro="Intro text."):
        self.analysis = analysis or {}
        self.default = default or {"score": 7.0, "summary": "A summary.", "why_it_matters": "It matters.",
                                   "topics": ["Python"]}
        self.fail_titles = fail_titles
        self.intro = intro
        self.calls = []
        self.prompts = []

    def chat(self, messages, role="research", temperature=0.2, purpose="chat", max_tokens=None):
        self.calls.append(purpose)
        if self.intro is None:
            from techpulse.llm import LLMError

            raise LLMError("down")
        return self.intro

    def chat_json(self, messages, role="research", temperature=0.2, purpose="chat"):
        self.calls.append(purpose)
        if purpose == "fact_check":
            return {"unsupported": False}
        text = messages[-1]["content"]
        self.prompts.append(text)
        for title in self.fail_titles:
            if title in text:
                from techpulse.llm import LLMError

                raise LLMError("provider down")
        for key, reply in self.analysis.items():
            if key in text:
                return reply
        return self.default


@pytest.fixture
def fake_llm():
    return FakeLLM
