"""Chat completions against any OpenAI-compatible API, with retries and fallback.

NVIDIA, Groq, OpenAI, OpenRouter and Ollama all accept the same request, so one
small client replaces LangChain, LangGraph and the provider SDKs.
"""

import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from loguru import logger

from techpulse import db

ROLES = ("summary", "research", "fast")
RETRY_STATUSES = {408, 409, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
MAX_RETRY_WAIT = 30.0
TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)

_client: httpx.Client | None = None
_client_lock = threading.Lock()


class LLMError(RuntimeError):
    """Every configured provider failed, or none is configured."""


class _Retryable(Exception):
    def __init__(self, message: str, wait: float | None = None):
        super().__init__(message)
        self.wait = wait


class _Fatal(Exception):
    pass


@dataclass(frozen=True)
class Provider:
    slot: str
    base_url: str
    api_key: str
    models: dict[str, str]

    @property
    def label(self) -> str:
        return f"{self.slot}:{urlparse(self.base_url).hostname or self.base_url}"


def providers_from(cfg: Any) -> list[Provider]:
    out = []
    for slot in ("llm_primary", "llm_fallback"):
        p = getattr(cfg, slot)
        if p.enabled and p.base_url and p.api_key:
            out.append(Provider(
                slot=slot.removeprefix("llm_"),
                base_url=p.base_url.rstrip("/"),
                api_key=p.api_key,
                models={"summary": p.summary_model, "research": p.research_model, "fast": p.fast_model},
            ))
    return out


def http_client() -> httpx.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = httpx.Client(timeout=TIMEOUT)
    return _client


def strip_thinking(text: str) -> str:
    """Removes <think> blocks that reasoning models emit before the answer."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    # An unterminated block means the whole reply was reasoning.
    if "<think>" in text:
        text = text.split("<think>", 1)[0]
    return text.strip()


def extract_json(text: str) -> dict[str, Any]:
    """Parses the first JSON object in a reply, tolerating code fences and preamble."""
    text = strip_thinking(text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("No JSON object in the reply")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("Reply JSON is not an object")
    return value


def _record(provider: Provider, model: str, purpose: str, usage: dict, latency_ms: int,
            ok: bool, error: str | None) -> None:
    try:
        db.execute(
            "INSERT INTO techpulse.llm_calls (provider, model, purpose, prompt_tokens, completion_tokens,"
            " latency_ms, ok, error) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (provider.label, model, purpose, int(usage.get("prompt_tokens") or 0),
             int(usage.get("completion_tokens") or 0), latency_ms, ok, (error or "")[:500] or None),
        )
    except Exception as e:  # noqa: BLE001 - usage logging must never break a call
        logger.debug(f"Could not record LLM call: {type(e).__name__}")


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return None


class LLMClient:
    def __init__(self, cfg: Any, providers: list[Provider] | None = None,
                 client: httpx.Client | None = None, record: bool = True, sleep=time.sleep):
        self.providers = providers if providers is not None else providers_from(cfg)
        self.client = client or http_client()
        self.record = record
        self.sleep = sleep

    @property
    def configured(self) -> bool:
        return bool(self.providers)

    def _call_once(self, provider: Provider, model: str, messages: list[dict], temperature: float,
                   max_tokens: int | None, purpose: str) -> str:
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
        if max_tokens:
            body["max_tokens"] = max_tokens
        started = time.monotonic()
        usage: dict = {}
        error: str | None = None
        try:
            try:
                response = self.client.post(
                    f"{provider.base_url}/chat/completions",
                    json=body,
                    headers={"Authorization": f"Bearer {provider.api_key}"},
                )
            except httpx.TimeoutException as e:
                error = f"timeout ({type(e).__name__})"
                raise _Retryable(error) from e
            except httpx.TransportError as e:
                error = f"connection error ({type(e).__name__})"
                raise _Retryable(error) from e
            if response.status_code in RETRY_STATUSES:
                error = f"HTTP {response.status_code}"
                raise _Retryable(error, _retry_after(response))
            if not response.is_success:
                error = f"HTTP {response.status_code}: {response.text[:200]}"
                raise _Fatal(error)
            try:
                data = response.json()
                usage = data.get("usage") or {}
                content = data["choices"][0]["message"].get("content") or ""
            except (ValueError, KeyError, IndexError, TypeError) as e:
                error = "malformed response"
                raise _Retryable(error) from e
            content = strip_thinking(content)
            if not content:
                error = "empty response"
                raise _Retryable(error)
            return content
        finally:
            if self.record:
                _record(provider, model, purpose, usage, int((time.monotonic() - started) * 1000),
                        error is None, error)

    def _call_provider(self, provider: Provider, model: str, messages: list[dict], temperature: float,
                       max_tokens: int | None, purpose: str) -> str:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return self._call_once(provider, model, messages, temperature, max_tokens, purpose)
            except _Retryable as e:
                if attempt == MAX_ATTEMPTS:
                    raise _Fatal(str(e)) from e
                wait = e.wait if e.wait is not None else 2.0 ** attempt
                if wait > MAX_RETRY_WAIT:
                    raise _Fatal(f"{e} (asked to wait {wait:.0f}s)") from e
                logger.warning(f"LLM {provider.label} {e}; retry {attempt}/{MAX_ATTEMPTS - 1} in {wait:.0f}s")
                self.sleep(wait)
        raise AssertionError("unreachable")

    def chat(self, messages: list[dict], role: str = "research", temperature: float = 0.2,
             purpose: str = "chat", max_tokens: int | None = None) -> str:
        if role not in ROLES:
            raise ValueError(f"Unknown model role {role}")
        if not self.providers:
            raise LLMError("No AI provider is configured")
        errors = []
        for provider in self.providers:
            model = provider.models.get(role) or provider.models["research"]
            try:
                return self._call_provider(provider, model, messages, temperature, max_tokens, purpose)
            except _Fatal as e:
                errors.append(f"{provider.label} ({model}): {e}")
                logger.warning(f"LLM {provider.label} failed for {purpose}: {e}")
        raise LLMError("; ".join(errors))

    def chat_json(self, messages: list[dict], role: str = "research", temperature: float = 0.2,
                  purpose: str = "chat") -> dict[str, Any]:
        """chat() and parse a JSON object, asking once more if the reply is not JSON."""
        last: Exception | None = None
        for _ in range(2):
            reply = self.chat(messages, role=role, temperature=temperature, purpose=purpose)
            try:
                return extract_json(reply)
            except (ValueError, json.JSONDecodeError) as e:
                last = e
                logger.warning(f"LLM reply for {purpose} was not valid JSON; asking again")
        raise LLMError(f"Reply was not valid JSON: {last}")
