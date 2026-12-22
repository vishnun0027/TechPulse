"""Connection tests behind the UI's "Test connection" buttons.

Every test uses the given (possibly unsaved) values and returns
{"ok": bool, "message": str, "details": [str, ...]}; none of them raise.
"""

import time
from types import SimpleNamespace
from typing import Any

import httpx

from techpulse import feeds
from techpulse.llm import LLMClient, LLMError, Provider
from techpulse.pipeline import deliver

TEST_TIMEOUT = 20.0


def _result(ok: bool, message: str, details: list[str] | None = None) -> dict[str, Any]:
    return {"ok": ok, "message": message, "details": details or []}


def test_llm(slot: str, values: SimpleNamespace) -> dict[str, Any]:
    if not values.base_url:
        return _result(False, "Enter the API base URL.")
    if not values.api_key:
        return _result(False, "Enter an API key.")
    provider = Provider(slot=slot.removeprefix("llm_"), base_url=values.base_url.rstrip("/"),
                        api_key=values.api_key,
                        models={"summary": values.summary_model, "research": values.research_model,
                                "fast": values.fast_model})
    client = LLMClient(None, providers=[provider], sleep=lambda _s: None)
    details, ok = [], True
    for model in dict.fromkeys([values.summary_model, values.research_model, values.fast_model]):
        if not model:
            continue
        single = Provider(provider.slot, provider.base_url, provider.api_key,
                          {"summary": model, "research": model, "fast": model})
        client.providers = [single]
        started = time.monotonic()
        try:
            client.chat([{"role": "user", "content": "Reply with the single word OK."}], role="fast",
                        temperature=0, purpose="test", max_tokens=200)
            details.append(f"{model}: answered in {time.monotonic() - started:.1f}s")
        except LLMError as e:
            ok = False
            details.append(f"{model}: {str(e).split(': ', 1)[-1][:200]}")
    return _result(ok, "All models answered." if ok else "At least one model did not answer.", details)


def _post_test(url: str, payload: dict) -> str | None:
    with httpx.Client(timeout=TEST_TIMEOUT) as client:
        error, _ = deliver.post(client, url, payload)
    return error


def test_delivery(values: SimpleNamespace) -> dict[str, Any]:
    text = "TechPulse test message: this channel will receive your digests."
    details, ok, tried = [], True, False
    if values.slack_webhook_url:
        tried = True
        error = _post_test(values.slack_webhook_url, {"text": text})
        ok = ok and not error
        details.append(f"Slack: {error or 'message sent'}")
    if values.discord_webhook_url:
        tried = True
        error = _post_test(values.discord_webhook_url, {"content": text})
        ok = ok and not error
        details.append(f"Discord: {error or 'message sent'}")
    if not tried:
        return _result(False, "Enter a Slack or Discord webhook first.")
    return _result(ok, "Test message delivered." if ok else "A channel refused the test message.", details)


def test_research(values: SimpleNamespace) -> dict[str, Any]:
    if not values.tavily_api_key:
        return _result(False, "Enter a Tavily API key.")
    try:
        with httpx.Client(timeout=TEST_TIMEOUT) as client:
            response = client.post(
                "https://api.tavily.com/search",
                json={"api_key": values.tavily_api_key, "query": "Python release", "max_results": 1},
                headers={"Authorization": f"Bearer {values.tavily_api_key}"},
            )
    except httpx.HTTPError as e:
        return _result(False, f"Could not reach Tavily: {type(e).__name__}")
    if response.is_success:
        return _result(True, "Tavily search works.")
    return _result(False, f"Tavily answered HTTP {response.status_code}.")


def test_monitoring(values: SimpleNamespace) -> dict[str, Any]:
    if not values.healthchecks_ping_key:
        return _result(False, "Enter a ping key.")
    base = (values.healthchecks_url or "https://hc-ping.com").rstrip("/")
    try:
        with httpx.Client(timeout=TEST_TIMEOUT, follow_redirects=True) as client:
            response = client.get(base)
    except httpx.HTTPError as e:
        return _result(False, f"Could not reach {base}: {type(e).__name__}")
    return _result(response.status_code < 500,
                   "The ping server is reachable. Healthchecks cannot verify a ping key without sending a "
                   "real ping, so check the first scheduled run on your Healthchecks dashboard.")


def test_export(values: SimpleNamespace) -> dict[str, Any]:
    if not values.hf_token:
        return _result(False, "Enter a Hugging Face token.")
    try:
        from huggingface_hub import HfApi

        info = HfApi(token=values.hf_token).whoami()
    except Exception as e:  # noqa: BLE001
        return _result(False, f"Token rejected: {type(e).__name__}")
    name = info.get("name", "")
    orgs = {o.get("name") for o in info.get("orgs", []) if isinstance(o, dict)}
    details = [f"Signed in as {name}."]
    if values.hf_repo_id:
        owner = values.hf_repo_id.split("/", 1)[0]
        if owner != name and owner not in orgs:
            return _result(False, f"The token belongs to {name}, who cannot write to {owner}/.", details)
        details.append(f"Can write to {values.hf_repo_id}.")
    else:
        details.append("Set a dataset repository to enable the export.")
    return _result(True, "Hugging Face token works.", details)


def test_feed(url: str) -> dict[str, Any]:
    with feeds.new_client() as client:
        result = feeds.fetch(client, url)
    if result.status != "ok":
        return _result(False, f"Could not read the feed: {result.error or result.status}")
    parsed = feeds.parse(result.text, limit=50)
    if not parsed.entries:
        return _result(False, "The URL answered, but it has no feed entries. Is it an RSS or Atom feed?")
    newest = parsed.entries[0].title
    return {**_result(True, f"Found {len(parsed.entries)} entries.", [f"Newest: {newest}"]),
            "title": parsed.title}


def run_test(target: str, values: SimpleNamespace) -> dict[str, Any]:
    try:
        if target in ("llm_primary", "llm_fallback"):
            return test_llm(target, values)
        if target == "delivery":
            return test_delivery(values)
        if target == "research":
            return test_research(values)
        if target == "monitoring":
            return test_monitoring(values)
        if target == "export":
            return test_export(values)
    except Exception as e:  # noqa: BLE001 - tests report, never raise
        return _result(False, f"Test failed: {type(e).__name__}")
    return _result(False, f"No test for {target}.")
