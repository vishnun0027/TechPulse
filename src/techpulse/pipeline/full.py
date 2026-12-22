"""The full pipeline: collect, enrich, deliver. Later stages run even if an earlier one failed."""

from typing import Any

from loguru import logger

from techpulse.pipeline import StageContext, StageError, collect, deliver, enrich

STAGES = (("collect", collect.run), ("enrich", enrich.run), ("deliver", deliver.run))


def run(ctx: StageContext) -> dict[str, Any]:
    errors = []
    for name, stage in STAGES:
        if ctx.stopping():
            break
        try:
            stage(ctx)
        except StageError as e:
            logger.error(f"{name} failed: {e}")
            errors.append(f"{name}: {e}")
        except Exception as e:  # noqa: BLE001 - keep going so ready articles still get delivered
            logger.exception(f"{name} crashed")
            errors.append(f"{name}: {type(e).__name__}: {e}")
    if errors:
        raise StageError("; ".join(errors))
    return ctx.stats
