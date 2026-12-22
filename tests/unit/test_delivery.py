"""Delivery invariants carried over from the previous version: every message fits,
every article is included, and only accepted articles count as delivered."""

from types import SimpleNamespace as NS

import httpx
import pytest

from techpulse.pipeline import deliver
from techpulse.pipeline.compose import Digest

DISCORD = "https://discord.test/webhook-secret"
SLACK = "https://slack.test/webhook-secret"


def article(n: int, text: int = 900, url: int = 0, score: float = 4.0) -> dict:
    return {"id": f"id-{n}", "title": f"Title {n}", "summary": "s" * text, "why_it_matters": "w" * text,
            "url": f"https://example.com/{n}" + "/x" * url, "score": score}


def cfg(slack="", discord="", base="https://pulse.example.com"):
    return NS(general=NS(public_base_url=base, display_name="Vee"),
              delivery=NS(slack_webhook_url=slack, discord_webhook_url=discord),
              pipeline=NS(breaking_threshold=8.0))


def send(handler, articles, **channels):
    digest = Digest(sections={"AI": articles}, intro="Intro", articles=articles)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return deliver.send(client, digest, cfg(**channels), sleep=lambda _s: None)


def ok(request):
    return httpx.Response(204)


@pytest.mark.parametrize("text", [0, 100, 900, 5000])
@pytest.mark.parametrize("url", [0, 70, 400, 3000])
def test_every_message_fits_and_every_article_is_included(text, url):
    articles = [article(n, text, url) for n in range(12)]
    links = deliver.Links("https://pulse.example.com")
    chunks = deliver.discord_payload_chunks({"AI": articles}, links, "i" * 5000, "Vee", 0)
    assert all(0 < len(payload["content"]) <= deliver.DISCORD_LIMIT for payload, _ in chunks)
    assert [i for _, ids in chunks for i in ids] == [a["id"] for a in articles]
    for payload, ids in chunks:
        assert payload["content"].count("Title ") == len(ids)


def test_accepted_articles_are_returned():
    articles = [article(n) for n in range(5)]
    ids, errors = send(ok, articles, discord=DISCORD)
    assert ids == [a["id"] for a in articles] and errors == []


def test_only_the_rejected_message_stays_undelivered():
    articles = [article(n, text=900) for n in range(6)]
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400 if len(calls) == 2 else 204)

    ids, errors = send(handler, articles, discord=DISCORD)
    assert errors and "Discord message 2/" in errors[0]
    assert 0 < len(ids) < len(articles)


def test_dead_webhook_marks_nothing_and_stops():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(404)

    ids, errors = send(handler, [article(n) for n in range(6)], discord=DISCORD)
    assert ids == [] and len(calls) == 1 and "HTTP 404" in errors[0]
    assert "webhook-secret" not in errors[0]


def test_connection_error_marks_nothing():
    def handler(request):
        raise httpx.ConnectError("boom")

    ids, errors = send(handler, [article(1)], slack=SLACK)
    assert ids == [] and errors == ["Slack: ConnectError"]


def test_rate_limit_is_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "1"}) if len(calls) == 1 else httpx.Response(204)

    ids, errors = send(handler, [article(1)], slack=SLACK)
    assert ids == ["id-1"] and errors == [] and len(calls) == 2


def test_slack_success_counts_when_discord_fails():
    def handler(request):
        return httpx.Response(200 if request.url.host == "slack.test" else 500)

    ids, errors = send(handler, [article(n, text=10) for n in range(3)], slack=SLACK, discord=DISCORD)
    assert ids == ["id-0", "id-1", "id-2"] and len(errors) == 1


def test_articles_cut_from_slack_stay_undelivered():
    articles = [article(n, text=10) for n in range(60)]
    ids, errors = send(ok, articles, slack=SLACK)
    assert errors == [] and 0 < len(ids) < 60
    assert ids == [a["id"] for a in articles[: len(ids)]]


def test_slack_payload_respects_block_limit():
    links = deliver.Links("https://pulse.example.com")
    payload = deliver.slack_payload({"AI": [article(n, 10) for n in range(80)]}, links, "Intro", "Vee", 3)
    assert len(payload["blocks"]) <= 50
    assert "3 waiting" in payload["blocks"][-1]["elements"][0]["text"]


def test_links_are_signed_and_plain_without_public_url():
    a = article(1)
    tracked = deliver.Links("https://pulse.example.com")
    assert tracked.click(a).startswith("https://pulse.example.com/articles/id-1/click?redirect=https%3A%2F%2F")
    assert "token=" in tracked.action(a, "saved")
    plain = deliver.Links("")
    assert not plain.tracked and plain.click(a) == a["url"]
    chunks = deliver.discord_payload_chunks({"AI": [a]}, plain, None, "Vee", 0)
    assert "Like" not in chunks[0][0]["content"]


def test_breaking_articles_are_marked():
    links = deliver.Links("")
    text = deliver.discord_payload_chunks({"AI": [article(1, 10, score=9.0)]}, links, None, "Vee", 0, 8.0)[0][0]
    assert "BREAKING: Title 1" in text["content"]
