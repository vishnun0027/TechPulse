from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli import pipeline
from services.collector import main as collector


async def run(results: list, collect_error: Exception | None = None) -> AsyncMock:
    """Runs the full pipeline with the given per-article results. Returns the delivery mock."""
    deliver = AsyncMock()
    with (
        patch.object(pipeline, "ensure_group_exists"),
        patch.object(pipeline, "collect", side_effect=collect_error),
        patch.object(pipeline, "read_from_group", return_value=[{}] * len(results)),
        patch.object(pipeline, "build_research_agent"),
        patch.object(pipeline, "process_article_v2", AsyncMock(side_effect=results)),
        patch.object(pipeline, "_run_delivery_stage", deliver),
    ):
        try:
            await pipeline.run_all_async(MagicMock())
        finally:
            deliver.assert_awaited_once()  # delivery runs even if an earlier stage failed
    return deliver


@pytest.mark.parametrize("results", [[], [True, False], [False] * 5, [None, None], [None] * 3 + [True] * 3])
async def test_normal_runs_succeed(results):
    await run(results)


async def test_mostly_failed_articles_fail_the_job():
    with pytest.raises(pipeline.PipelineError, match="4 articles failed"):
        await run([None] * 4 + [False] * 10 + [True])


async def test_failed_collection_fails_the_job():
    with pytest.raises(pipeline.PipelineError, match="no feeds"):
        await run([True], collector.CollectionError("no feeds"))


async def test_collector_fails_when_no_source_delivers():
    with (
        patch.object(collector, "get_rss_sources", return_value=[{}, {}]),
        patch.object(collector, "_collect_source", AsyncMock(return_value=(0, 0))),
        patch.object(collector, "log_telemetry"),
        pytest.raises(collector.CollectionError),
    ):
        await collector.collect_async()
