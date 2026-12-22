"""The `pulse` commands used for scripting and operations, against a real database."""

import pytest
from typer.testing import CliRunner

from techpulse import db
from techpulse.cli import app

pytestmark = pytest.mark.usefixtures("clean_db")

runner = CliRunner()


def pulse(*args: str):
    return runner.invoke(app, list(args), env={"COLUMNS": "200"})


def test_feeds_add_list_import_remove(tmp_path):
    result = pulse("feeds", "add", "https://blog.example.com/rss", "--name", "Blog", "--no-check")
    assert result.exit_code == 0, result.output
    assert "Added" in result.output
    assert "Already" in pulse("feeds", "add", "https://blog.example.com/rss", "--no-check").output

    listing = pulse("feeds", "list").output
    assert "Blog" in listing and "https://blog.example.com/rss" in listing
    assert "0.50" in listing  # neutral quality before any feedback

    f = tmp_path / "feeds.txt"
    f.write_text("Other | https://other.example.com/feed\nnot a url\nhttps://blog.example.com/rss\n")
    out = pulse("feeds", "import", str(f)).output
    assert "Added 1, already present 1, invalid 1" in out

    feed_id = db.fetch_one("SELECT id FROM techpulse.feeds WHERE name = 'Blog'")["id"]
    assert pulse("feeds", "remove", str(feed_id)).exit_code == 0
    assert pulse("feeds", "remove", "https://other.example.com/feed").exit_code == 0
    assert db.fetch_one("SELECT count(*) AS n FROM techpulse.feeds")["n"] == 0


def test_topics_set_and_show():
    assert pulse("topics", "set").exit_code == 2
    result = pulse("topics", "set", "--tracked", "Python, Rust", "--blocked", "crypto")
    assert result.exit_code == 0, result.output
    out = pulse("topics", "show").output
    assert "Python, Rust" in out and "crypto" in out
    # Lists left out stay unchanged
    pulse("topics", "set", "--priority", "CVE")
    out = pulse("topics", "show").output
    assert "Python, Rust" in out and "CVE" in out


def test_run_records_cli_trigger_and_reports_busy():
    assert pulse("run", "nonsense").exit_code == 2

    result = pulse("run", "purge")
    assert result.exit_code == 0, result.output
    row = db.fetch_one("SELECT job, trigger, status FROM techpulse.job_runs ORDER BY id DESC LIMIT 1")
    assert dict(row) == {"job": "purge", "trigger": "cli", "status": "succeeded"}

    with db.job_lock() as got:
        assert got
        assert pulse("run", "purge").exit_code == 75


def test_reset_requires_confirm_and_keeps_feeds():
    pulse("feeds", "add", "https://blog.example.com/rss", "--no-check")
    db.execute("INSERT INTO techpulse.articles (url, url_key, title, title_key, status) "
               "VALUES ('https://a.example/1', 'https://a.example/1', 'A', 'a', 'queued')")
    assert pulse("reset").exit_code == 1
    assert db.fetch_one("SELECT count(*) AS n FROM techpulse.articles")["n"] == 1

    assert pulse("reset", "--confirm").exit_code == 0
    assert db.fetch_one("SELECT count(*) AS n FROM techpulse.articles")["n"] == 0
    assert db.fetch_one("SELECT count(*) AS n FROM techpulse.feeds")["n"] == 1


def test_status_and_digest_run():
    assert pulse("status").exit_code == 0
    assert pulse("digest").exit_code == 0
