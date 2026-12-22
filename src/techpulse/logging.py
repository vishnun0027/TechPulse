"""Logging setup: human-readable text by default, JSON lines with LOG_FORMAT=json."""

import logging
import sys

from loguru import logger

from techpulse.config import get_bootstrap

_configured = False


class _InterceptHandler(logging.Handler):
    """Routes standard-library logging (uvicorn, httpx) into loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(depth=6, exception=record.exc_info).log(level, record.getMessage())


def setup_logging(level: str | None = None) -> None:
    global _configured
    if _configured:
        return
    cfg = get_bootstrap()
    level = (level or cfg.log_level or "INFO").upper()
    logger.remove()
    if cfg.log_format.lower() == "json":
        logger.add(sys.stderr, level=level, serialize=True, backtrace=False, diagnose=False)
    else:
        logger.add(
            sys.stderr,
            level=level,
            format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <7}</level> | {message}",
            backtrace=False,
            diagnose=False,
        )
    logging.basicConfig(handlers=[_InterceptHandler()], level=0, force=True)
    # httpx logs every request URL at INFO; webhook URLs are secrets.
    for noisy in ("httpx", "httpcore", "urllib3", "huggingface_hub", "sentence_transformers"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True
