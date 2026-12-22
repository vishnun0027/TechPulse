"""Retention: delete data older than the configured number of days."""

from typing import Any

from loguru import logger

from techpulse import db
from techpulse.pipeline import StageContext


def run(ctx: StageContext) -> dict[str, Any]:
    days = ctx.cfg.retention.retention_days
    with db.conn() as c:
        articles = c.execute(
            "DELETE FROM techpulse.articles WHERE created_at < now() - make_interval(days => %s)", (days,)
        ).rowcount
        runs = c.execute(
            "DELETE FROM techpulse.job_runs WHERE status NOT IN ('queued', 'running') "
            "AND queued_at < now() - make_interval(days => %s)", (days,)
        ).rowcount
        calls = c.execute(
            "DELETE FROM techpulse.llm_calls WHERE created_at < now() - make_interval(days => %s)", (days,)
        ).rowcount
    stats = {"days": days, "articles": articles, "job_runs": runs, "llm_calls": calls}
    ctx.stats["purge"] = stats
    logger.info(f"Purged data older than {days} days: {stats}")
    return stats
