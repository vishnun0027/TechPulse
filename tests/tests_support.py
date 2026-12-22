"""Helpers shared by integration tests."""

from urllib.parse import urlparse, urlunparse

from conftest import TEST_DATABASE_URL

from techpulse import db


def legacy_url() -> str:
    """A second database on the test server, created on demand, for the legacy schema."""
    parsed = urlparse(TEST_DATABASE_URL)
    admin = urlunparse(parsed._replace(path="/postgres"))
    with db.connect(admin, autocommit=True) as c:
        exists = c.execute("SELECT 1 FROM pg_database WHERE datname = 'techpulse_legacy_test'").fetchone()
        if not exists:
            c.execute("CREATE DATABASE techpulse_legacy_test")
    return urlunparse(parsed._replace(path="/techpulse_legacy_test"))
