"""Export analysed articles to a Hugging Face dataset as one parquet file."""

import os
import tempfile
from typing import Any

from loguru import logger

from techpulse import db
from techpulse.pipeline import StageContext, StageError
from techpulse.settings.store import export_ready

PATH_IN_REPO = "data/archive.parquet"


class ExportError(StageError):
    pass


def fetch_rows() -> list[dict[str, Any]]:
    rows = db.fetch_all(
        """SELECT title, summary, why_it_matters, topics, score, source, url AS source_url,
                  published_at, created_at
             FROM techpulse.articles
            WHERE status IN ('ready', 'delivered')
            ORDER BY created_at"""
    )
    for r in rows:
        r["score"] = float(r["score"]) if r["score"] is not None else None
        r["topics"] = list(r["topics"] or [])
        for key in ("published_at", "created_at"):
            r[key] = r[key].isoformat() if r[key] else None
    return rows


def write_parquet(rows: list[dict[str, Any]], path: str) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    pq.write_table(pa.Table.from_pylist(rows), path)


def run(ctx: StageContext) -> dict[str, Any]:
    cfg = ctx.cfg.export
    if not export_ready(ctx.cfg):
        raise ExportError("Export needs a Hugging Face token and a dataset repository")
    rows = fetch_rows()
    stats = {"articles": len(rows), "repo": cfg.hf_repo_id}
    ctx.stats["export"] = stats
    if not rows:
        logger.info("No analysed articles to export")
        return stats
    from huggingface_hub import HfApi

    api = HfApi(token=cfg.hf_token)
    fd, path = tempfile.mkstemp(suffix=".parquet", prefix="techpulse-")
    os.close(fd)
    try:
        write_parquet(rows, path)
        api.create_repo(repo_id=cfg.hf_repo_id, repo_type="dataset", private=cfg.hf_private, exist_ok=True)
        api.upload_file(path_or_fileobj=path, path_in_repo=PATH_IN_REPO, repo_id=cfg.hf_repo_id,
                        repo_type="dataset", commit_message=f"TechPulse export: {len(rows)} articles")
    except Exception as e:  # noqa: BLE001
        raise ExportError(f"Upload failed: {type(e).__name__}: {str(e)[:200]}") from e
    finally:
        os.remove(path)
    logger.info(f"Exported {len(rows)} articles to {cfg.hf_repo_id}")
    return stats
