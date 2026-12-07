from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cli import pipeline
from services.delivery import main as delivery

DISCORD = "https://discord.test/webhook-secret"
SLACK = "https://slack.test/webhook-secret"


@pytest.fixture(autouse=True)
def isolated():
    """No database, Redis or waiting."""
    with (
        patch.object(delivery, "dlp_scan_and_scrub", lambda text, *_: SimpleNamespace(scrubbed_text=text)),
        patch.object(delivery, "_get_summarizer_lag", return_value=0),
        patch.object(delivery, "update_source_delivery"),
        patch.object(delivery, "log_telemetry"),
        patch.object(delivery.time, "sleep"),
        patch.object(delivery.settings, "encryption_key", "test-key"),
    ):
        yield


def article(n: int, text: int = 900, url: int = 0) -> dict:
    return {
        "id": n,
        "title": f"Title {n}",
        "summary": "s" * text,
        "why_it_matters": "w" * text,
        "source_url": f"https://example.com/{n}" + "/x" * url,
        "score": 4.0,
    }


def send(handler, articles: list, **webhooks) -> tuple[list, list]:
    """Returns (URLs marked as delivered, errors)."""
    digest = {"sections": {"AI": articles}, "intro": "Intro"}
    with (
        patch.object(delivery, "mark_as_delivered") as mark,
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
    ):
        _, errors = delivery._deliver_to_user_webhooks(client, "u1", webhooks, digest, digest)
    return (mark.call_args.args[0] if mark.called else []), errors


@pytest.mark.parametrize("text", [0, 100, 900, 5000])
@pytest.mark.parametrize("url", [0, 70, 400, 3000])
def test_every_message_fits_and_every_article_is_included(text, url):
    articles = [article(n, text, url) for n in range(12)]
    chunks = delivery.discord_payload_chunks({"AI": articles}, "u1", intro="i" * 5000)
    assert all(0 < len(payload["content"]) <= delivery.DISCORD_LIMIT for payload, _ in chunks)
    assert [u for _, urls in chunks for u in urls] == [a["source_url"] for a in articles]
    for payload, urls in chunks:
        assert payload["content"].count("Title ") == len(urls)


def test_accepted_articles_are_marked():
    articles = [article(n) for n in range(3)]
    marked, errors = send(lambda r: httpx.Response(204), articles, discord_webhook_url=DISCORD)
    assert marked == [a["source_url"] for a in articles]
    assert errors == []


def test_only_the_rejected_article_stays_undelivered():
    articles = [article(n) for n in range(3)]
    marked, errors = send(
        lambda r: httpx.Response(400 if b"Title 1" in r.content else 204), articles, discord_webhook_url=DISCORD
    )
    assert marked == [articles[0]["source_url"], articles[2]["source_url"]]
    assert len(errors) == 1


def test_dead_webhook_marks_nothing_and_stops():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(404)

    marked, errors = send(handler, [article(n) for n in range(3)], discord_webhook_url=DISCORD)
    assert marked == []
    assert len(calls) == 1
    assert "webhook-secret" not in str(errors)


def test_connection_error_marks_nothing():
    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    marked, errors = send(handler, [article(1)], discord_webhook_url=DISCORD)
    assert marked == []
    assert errors and "webhook-secret" not in str(errors)


def test_rate_limit_is_retried():
    responses = iter([httpx.Response(429, headers={"Retry-After": "1"})])
    marked, errors = send(
        lambda r: next(responses, httpx.Response(204)), [article(1)], discord_webhook_url=DISCORD
    )
    assert marked == [article(1)["source_url"]]
    assert errors == []


def test_slack_success_counts_when_discord_fails():
    marked, errors = send(
        lambda r: httpx.Response(200 if "slack" in r.url.host else 500),
        [article(1)],
        slack_webhook_url=SLACK,
        discord_webhook_url=DISCORD,
    )
    assert marked == [article(1)["source_url"]]
    assert len(errors) == 1


def test_articles_cut_from_slack_stay_undelivered():
    articles = [article(n) for n in range(60)]
    marked, _ = send(lambda r: httpx.Response(200), articles, slack_webhook_url=SLACK)
    assert 0 < len(marked) < 50
    assert marked == [a["source_url"] for a in articles[: len(marked)]]


@pytest.mark.parametrize("first", [delivery.DeliveryError("HTTP 404"), {"empty": True, "error": "LLM down"}])
async def test_one_failed_user_does_not_block_the_next_but_fails_the_job(first):
    ok = {"empty": False}
    compose_error = isinstance(first, dict)
    with (
        patch("shared.db.get_tenant_profiles", return_value=[{"user_id": "a"}, {"user_id": "b"}]),
        patch.object(pipeline.summarizer_main, "get_llm"),
        patch.object(pipeline, "compose_digest", side_effect=[first if compose_error else ok, ok]),
        patch.object(pipeline, "deliver", side_effect=[None] if compose_error else [first, None]) as deliver,
        pytest.raises(pipeline.PipelineError),
    ):
        await pipeline._run_delivery_stage(MagicMock())
    assert deliver.call_count == (1 if compose_error else 2)
