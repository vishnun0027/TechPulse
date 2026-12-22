"""Import from a simulated TechPulse 1.x (Supabase) schema in a separate database."""

import pytest

from techpulse import db, legacy_import, settings
from tests_support import legacy_url

pytestmark = pytest.mark.usefixtures("clean_db")

UID = "ab05c507-fd62-44c4-80de-c1b2ae4f0bf2"
OTHER = "11111111-1111-1111-1111-111111111111"
VEC = "[" + ",".join(["0.1"] * 768) + "]"


@pytest.fixture
def legacy():
    url = legacy_url()
    with db.connect(url, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS public.user_feedback, public.articles, public.rss_sources, "
                  "public.app_config, public.tenant_profiles CASCADE")
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute("""CREATE TABLE public.tenant_profiles (user_id uuid primary key, full_name text, email text,
                     slack_webhook_url text, discord_webhook_url text, created_at timestamptz default now())""")
        c.execute("CREATE TABLE public.app_config (key text, user_id uuid, value jsonb)")
        c.execute("""CREATE TABLE public.rss_sources (id bigint primary key, user_id uuid, name text, url text,
                     is_active boolean)""")
        c.execute("""CREATE TABLE public.articles (id uuid primary key, user_id uuid, source_id bigint,
                     source_url text, title text, content text, summary text, why_it_matters text, topics text[],
                     score float, novelty_score float, source_quality float, embedding vector(768), source text,
                     is_delivered boolean, published_at timestamptz, created_at timestamptz default now())""")
        c.execute("""CREATE TABLE public.user_feedback (id serial, user_id uuid, article_id uuid, signal text,
                     created_at timestamptz default now())""")
        c.execute("INSERT INTO public.tenant_profiles (user_id, full_name, email, discord_webhook_url) VALUES "
                  "(%s, 'Vee', 'v@example.com', 'https://webhooks.example/discord/1/abc'), "
                  "(%s, 'Other', 'o@example.com', NULL)", (UID, OTHER))
        c.execute("INSERT INTO public.app_config VALUES ('topics', %s, %s)",
                  (UID, '{"allowed": ["AI", "\\"Rust\\""], "blocked": ["crypto"], "priority": []}'))
        c.execute("INSERT INTO public.rss_sources VALUES (7, %s, 'Blog', 'https://blog.example/feed', true), "
                  "(8, %s, 'Theirs', 'https://other.example/feed', true)", (UID, OTHER))
        c.execute("""INSERT INTO public.articles (id, user_id, source_id, source_url, title, summary, why_it_matters,
                     topics, score, embedding, source, is_delivered) VALUES
                     ('aaaaaaaa-0000-0000-0000-000000000001', %(u)s, 7, 'https://blog.example/1', 'One', 'S', 'W',
                      '{AI}', 6.5, %(v)s, 'Blog', true),
                     ('aaaaaaaa-0000-0000-0000-000000000002', %(u)s, 7, 'https://blog.example/2', 'Two', 'S', 'W',
                      '{}', 5.0, %(v)s, 'Blog', false),
                     ('aaaaaaaa-0000-0000-0000-000000000003', %(u)s, 7, 'https://blog.example/3', 'Unsummarised',
                      NULL, NULL, '{}', 0, NULL, 'Blog', false),
                     ('aaaaaaaa-0000-0000-0000-000000000004', %(o)s, 8, 'https://other.example/1', 'Theirs', 'S', 'W',
                      '{}', 5.0, NULL, 'Theirs', true)""", {"u": UID, "o": OTHER, "v": VEC})
        c.execute("INSERT INTO public.user_feedback (user_id, article_id, signal) VALUES "
                  "(%s, 'aaaaaaaa-0000-0000-0000-000000000001', 'clicked')", (UID,))
    return url


def test_import_requires_a_user_when_there_are_several(legacy):
    with pytest.raises(legacy_import.ImportErrorWithHint, match="--user-id"):
        legacy_import.run(legacy)


def test_import_copies_one_users_data_and_is_idempotent(legacy):
    counts = legacy_import.run(legacy, UID)
    assert counts == {"feeds": 1, "articles": 2, "feedback": 1}
    cfg = settings.load()
    assert cfg.interests.allowed == ["AI", "Rust"] and cfg.interests.blocked == ["crypto"]
    assert cfg.general.display_name == "Vee"
    assert cfg.delivery.discord_webhook_url == "https://webhooks.example/discord/1/abc"
    rows = {r["title"]: r for r in db.fetch_all("SELECT * FROM techpulse.articles")}
    assert set(rows) == {"One", "Two"}
    assert rows["One"]["status"] == "delivered" and rows["Two"]["status"] == "ready"
    assert str(rows["One"]["id"]) == "aaaaaaaa-0000-0000-0000-000000000001"  # old digest links keep working
    assert rows["One"]["embedding"] is not None and rows["One"]["feed_id"] is not None
    stored = db.fetch_one("SELECT value FROM techpulse.settings WHERE key = 'delivery'")["value"]
    assert "abc" not in str(stored)  # encrypted at rest
    assert legacy_import.run(legacy, UID) == {"feeds": 0, "articles": 0, "feedback": 0}


def test_successful_import_is_recorded_for_deploy_once(legacy):
    from typer.testing import CliRunner

    from techpulse.cli import app

    with pytest.raises(legacy_import.ImportErrorWithHint):
        legacy_import.run(legacy)
    assert legacy_import.last_import() is None  # a failed import is not recorded

    runner = CliRunner()
    result = runner.invoke(app, ["import-legacy", "--once", "--from", legacy, "--user-id", UID])
    assert result.exit_code == 0, result.output
    assert "Imported 1 feeds, 2 articles" in result.output
    assert legacy_import.last_import()["articles"] == 2

    again = runner.invoke(app, ["import-legacy", "--once", "--from", legacy, "--user-id", UID])
    assert again.exit_code == 0 and "Already imported" in again.output
