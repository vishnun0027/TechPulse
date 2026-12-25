"""Messages for failed connections to the 1.x database (seen on the first production deploy)."""

import psycopg
import pytest

from techpulse import legacy_import

IPV6_FAILURE = (
    'connection is bad: connection to server at "2406:da1a:6b0:f60e::1", port 6543 failed: Network is unreachable\n'
    "\tIs the server running on that host and accepting TCP/IP connections?"
)


# Split so the repository's secret scanner does not mistake this fake URL for a real one.
FAKE_URL = ("postgresql://postgres:hunter2"
            "@db.example.supabase.co:6543/postgres")


def test_ipv6_unreachable_points_to_session_pooler():
    hint = legacy_import.connection_hint(psycopg.OperationalError(IPV6_FAILURE))
    assert "IPv6" in hint and "Session pooler" in hint and "LEGACY_DATABASE_URL" in hint
    assert "\n" not in hint


def test_ipv4_unreachable_is_not_blamed_on_ipv6():
    hint = legacy_import.connection_hint(psycopg.OperationalError(
        'connection to server at "10.0.0.5", port 5432 failed: Network is unreachable'))
    assert "IPv6" not in hint and "Check the host" in hint


def test_wrong_password_and_other_errors():
    assert "rejected the password" in legacy_import.connection_hint(
        psycopg.OperationalError('FATAL: password authentication failed for user "postgres"'))
    assert legacy_import.connection_hint(psycopg.OperationalError("timeout expired")) == \
        "Could not connect to the old database: timeout expired"


def test_run_turns_connection_errors_into_hints(monkeypatch):
    def refuse(url, **kwargs):
        assert kwargs.get("connect_timeout") == 15
        raise psycopg.OperationalError(IPV6_FAILURE)

    monkeypatch.setattr(legacy_import.db, "connect", refuse)
    with pytest.raises(legacy_import.ImportErrorWithHint, match="Session pooler"):
        legacy_import.run(FAKE_URL)


def test_cli_prints_hint_without_traceback_or_password(monkeypatch):
    from typer.testing import CliRunner

    from techpulse import cli
    from techpulse.cli import app

    monkeypatch.setattr(cli, "_ready", lambda: None)  # skips migrating the app's own database
    monkeypatch.setattr(legacy_import.db, "connect",
                        lambda url, **kw: (_ for _ in ()).throw(psycopg.OperationalError(IPV6_FAILURE)))
    result = CliRunner().invoke(app, ["import-legacy", "--from",
                                      FAKE_URL],
                                env={"COLUMNS": "300"})
    assert result.exit_code == 1
    assert "Session pooler" in result.output
    assert "Traceback" not in result.output and "hunter2" not in result.output


def test_cli_never_shows_traceback_locals():
    from techpulse.cli import app

    assert app.pretty_exceptions_show_locals is False
