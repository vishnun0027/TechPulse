import json

import httpx
import pytest

from techpulse import llm


def provider(slot="primary", host="a.example"):
    return llm.Provider(slot, f"https://{host}/v1", "key", {"summary": "s", "research": "r", "fast": "f"})


def reply(content, status=200, headers=None):
    body = {"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
    return httpx.Response(status, json=body, headers=headers or {})


def client_for(handler, providers):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return llm.LLMClient(None, providers=providers, client=http, record=False, sleep=lambda _s: None)


def test_success_strips_reasoning_and_sends_model():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        seen["auth"] = request.headers["authorization"]
        return reply("<think>hmm</think> Answer")

    out = client_for(handler, [provider()]).chat([{"role": "user", "content": "q"}], role="fast")
    assert out == "Answer"
    assert seen["model"] == "f" and seen["auth"] == "Bearer key"


def test_rate_limit_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return reply("ok") if len(calls) == 3 else httpx.Response(429, headers={"retry-after": "1"})

    assert client_for(handler, [provider()]).chat([{"role": "user", "content": "q"}]) == "ok"
    assert len(calls) == 3


def test_falls_back_to_the_next_provider():
    def handler(request):
        if request.url.host == "a.example":
            return httpx.Response(401, json={"error": "bad key"})
        return reply("from fallback")

    out = client_for(handler, [provider(), provider("fallback", "b.example")]).chat([{"role": "user", "content": "q"}])
    assert out == "from fallback"


def test_all_providers_failing_raises():
    def handler(request):
        return httpx.Response(503)

    with pytest.raises(llm.LLMError) as e:
        client_for(handler, [provider(), provider("fallback", "b.example")]).chat([{"role": "user", "content": "q"}])
    assert "a.example" in str(e.value) and "b.example" in str(e.value)


def test_no_provider():
    c = llm.LLMClient(None, providers=[])
    assert not c.configured
    with pytest.raises(llm.LLMError):
        c.chat([{"role": "user", "content": "q"}])


def test_long_retry_after_gives_up_on_that_provider():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "600"})

    with pytest.raises(llm.LLMError):
        client_for(handler, [provider()]).chat([{"role": "user", "content": "q"}])
    assert len(calls) == 1


def test_chat_json_asks_again_after_invalid_json():
    replies = iter(["not json", '```json\n{"score": 5}\n```'])

    def handler(request):
        return reply(next(replies))

    assert client_for(handler, [provider()]).chat_json([{"role": "user", "content": "q"}]) == {"score": 5}


def test_extract_json():
    assert llm.extract_json('<think>{"x": 0}</think>Sure: {"a": {"b": 1}} done') == {"a": {"b": 1}}
    with pytest.raises(ValueError):
        llm.extract_json("no json here")


def test_providers_from_settings():
    from types import SimpleNamespace as NS

    def group(key, enabled=True):
        return NS(enabled=enabled, base_url="https://x/v1/", api_key=key, summary_model="s", research_model="r",
                  fast_model="f")

    cfg = NS(llm_primary=group(""), llm_fallback=group("k"))
    ps = llm.providers_from(cfg)
    assert [p.slot for p in ps] == ["fallback"] and ps[0].base_url == "https://x/v1"
    cfg = NS(llm_primary=group("k1"), llm_fallback=group("k2", enabled=False))
    assert [p.slot for p in llm.providers_from(cfg)] == ["primary"]
