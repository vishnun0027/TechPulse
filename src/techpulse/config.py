"""Bootstrap configuration read from the environment.

Only values needed before the database can be read, or values that protect the
database contents, live here. Everything else is a runtime setting stored in the
database (see techpulse.settings).
"""

import os
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def env_file() -> str:
    """Path of the optional .env file; TECHPULSE_ENV_FILE overrides it (tests use this)."""
    return os.environ.get("TECHPULSE_ENV_FILE", ".env")


class Bootstrap(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", populate_by_name=True)

    database_url: str = Field("", alias="DATABASE_URL")
    # SECRET_KEY encrypts stored secrets and signs sessions. ENCRYPTION_KEY is the
    # name used by the previous version and is accepted as a fallback.
    secret_key: str = Field("", alias="SECRET_KEY")
    encryption_key: str = Field("", alias="ENCRYPTION_KEY")
    # Digest links were signed with JWT_SECRET (or ENCRYPTION_KEY) before. Keeping
    # the same signing key keeps links already posted in Slack and Discord valid.
    jwt_secret: str = Field("", alias="JWT_SECRET")
    admin_password: str = Field("", alias="ADMIN_PASSWORD")
    api_token: str = Field("", alias="API_TOKEN")
    legacy_database_url: str = Field("", alias="LEGACY_DATABASE_URL")
    log_level: str = Field("INFO", alias="LOG_LEVEL")
    log_format: str = Field("text", alias="LOG_FORMAT")
    debug: bool = Field(False, alias="DEBUG")
    db_pool_size: int = Field(8, alias="DB_POOL_SIZE")
    worker_heartbeat_file: str = Field("/tmp/techpulse-worker.heartbeat", alias="WORKER_HEARTBEAT_FILE")

    @property
    def effective_secret_key(self) -> str:
        return self.secret_key or self.encryption_key

    @property
    def link_signing_key(self) -> str:
        return self.jwt_secret or self.effective_secret_key


@lru_cache(maxsize=1)
def get_bootstrap() -> Bootstrap:
    return Bootstrap(_env_file=env_file())


def reset_bootstrap_cache() -> None:
    """Re-read the environment. Used by tests."""
    get_bootstrap.cache_clear()
