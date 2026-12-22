"""Jobs: registry, run recording, the scheduler loop, and Healthchecks reporting.

Runs are rows in job_runs. The UI queues a run by inserting a row; the worker
claims queued rows and starts scheduled runs. A Postgres advisory lock keeps
one job running at a time across the worker and the CLI.
"""

import signal
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from croniter import croniter
from loguru import logger
from psycopg.types.json import Jsonb

from techpulse import __version__, db
from techpulse import settings as settings_mod
from techpulse.config import get_bootstrap
from techpulse.pipeline import StageContext, StageError, collect, deliver, enrich, export, full, purge
from techpulse.settings.store import export_ready, llm_ready

POLL_SECONDS = 5.0
HEARTBEAT_SECONDS = 15.0
STALE_CLI_RUN_HOURS = 6


@dataclass(frozen=True)
class JobDef:
    name: str
    label: str
    description: str
    run: Callable[[StageContext], Any]
    schedule: str | None = None
    healthcheck: str | None = None
    requirement: Callable[[Any], str | None] = lambda cfg: None


def _needs_llm(cfg: Any) -> str | None:
    return None if llm_ready(cfg) else "No AI provider is configured"


def _needs_export(cfg: Any) -> str | None:
    return None if export_ready(cfg) else "Export needs a Hugging Face token and a dataset repository"


JOBS: dict[str, JobDef] = {j.name: j for j in (
    JobDef("pipeline", "Full pipeline", "Collect, analyse and send a digest.", full.run,
           schedule="pipeline", healthcheck="techpulse-pipeline"),
    JobDef("collect", "Collect feeds", "Fetch new articles into the queue.", collect.run,
           schedule="collect", healthcheck="techpulse-collect"),
    JobDef("enrich", "Analyse queue", "Score and summarise queued articles.", enrich.run,
           requirement=_needs_llm),
    JobDef("deliver", "Send digest", "Send ready articles to Slack and Discord.", deliver.run),
    JobDef("export", "Export dataset", "Upload analysed articles to Hugging Face.", export.run,
           schedule="export", healthcheck="techpulse-hf-export", requirement=_needs_export),
    JobDef("purge", "Clean up", "Delete data older than the retention period.", purge.run,
           schedule="purge", healthcheck="techpulse-purge"),
)}


class JobBusy(RuntimeError):
    pass


# ── Run records ───────────────────────────────────────────────────────────────


def create_run(job: str, trigger: str, status: str = "running") -> int:
    row = db.fetch_one(
        "INSERT INTO techpulse.job_runs (job, trigger, status, started_at) "
        "VALUES (%s, %s, %s, CASE WHEN %s = 'running' THEN now() END) RETURNING id",
        (job, trigger, status, status),
    )
    return int(row["id"])


def enqueue(job: str) -> tuple[int, bool]:
    """Queues a manual run. Returns (run id, created); an existing queued or running
    run of the same job is returned instead of queuing a duplicate."""
    if job not in JOBS:
        raise KeyError(job)
    with db.conn() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (db.JOB_LOCK_ID + 1,))
        existing = c.execute(
            "SELECT id FROM techpulse.job_runs WHERE job = %s AND status IN ('queued', 'running') "
            "ORDER BY id LIMIT 1", (job,)
        ).fetchone()
        if existing:
            return int(existing["id"]), False
        row = c.execute(
            "INSERT INTO techpulse.job_runs (job, trigger, status) VALUES (%s, 'manual', 'queued') RETURNING id",
            (job,),
        ).fetchone()
    return int(row["id"]), True


def claim_queued() -> dict | None:
    return db.fetch_one(
        """UPDATE techpulse.job_runs SET status = 'running', started_at = now()
            WHERE id = (SELECT id FROM techpulse.job_runs WHERE status = 'queued'
                        ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING id, job, trigger"""
    )


def finish_run(run_id: int, status: str, stats: dict, error: str | None) -> None:
    db.execute(
        "UPDATE techpulse.job_runs SET status = %s, finished_at = now(), stats = %s, error = %s WHERE id = %s",
        (status, Jsonb(_jsonable(stats)), (error or "")[:2000] or None, run_id),
    )


def recover_interrupted() -> int:
    """Marks runs that a crashed process left behind."""
    return db.execute(
        """UPDATE techpulse.job_runs
              SET status = 'interrupted', finished_at = now(),
                  error = COALESCE(error, 'The process stopped before the run finished')
            WHERE status = 'running'
              AND (trigger <> 'cli' OR started_at < now() - make_interval(hours => %s))""",
        (STALE_CLI_RUN_HOURS,),
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ── Execution ─────────────────────────────────────────────────────────────────


def ping_healthchecks(cfg: Any, slug: str, exit_status: int) -> None:
    key = cfg.monitoring.healthchecks_ping_key
    if not key:
        return
    base = (cfg.monitoring.healthchecks_url or "https://hc-ping.com").rstrip("/")
    for attempt in range(1, 4):
        try:
            urllib.request.urlopen(f"{base}/{key}/{slug}/{exit_status}", timeout=10).close()
            return
        except Exception as e:  # noqa: BLE001 - the URL contains the key; log the type only
            logger.warning(f"Healthchecks ping for {slug} failed: {type(e).__name__}")
            if attempt < 3:
                time.sleep(5)


def execute(job: str, trigger: str, run_id: int | None = None, stop: threading.Event | None = None,
            wait_for_lock: bool = True, cfg: Any = None) -> dict[str, Any]:
    """Runs a job and records the outcome. Returns the finished run as a dict."""
    jobdef = JOBS[job]
    cfg = cfg or settings_mod.load()
    stop = stop or threading.Event()
    with db.job_lock(blocking=wait_for_lock) as acquired:
        if not acquired:
            if run_id is not None:
                finish_run(run_id, "skipped", {}, "Another job was running")
            raise JobBusy("Another job is running")
        if run_id is None:
            run_id = create_run(job, trigger)
        else:
            db.execute("UPDATE techpulse.job_runs SET status = 'running', started_at = now() WHERE id = %s",
                       (run_id,))
        reason = jobdef.requirement(cfg)
        if reason:
            finish_run(run_id, "skipped", {}, reason)
            logger.warning(f"Job {job} skipped: {reason}")
            return {"id": run_id, "job": job, "status": "skipped", "error": reason, "stats": {}}

        ctx = StageContext(cfg=cfg, stop=stop)
        logger.info(f"Job {job} started (run {run_id}, {trigger})")
        started = time.monotonic()
        status, error = "succeeded", None
        try:
            jobdef.run(ctx)
        except StageError as e:
            status, error = "failed", str(e)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Job {job} crashed")
            status, error = "failed", f"{type(e).__name__}: {e}"
        if stop.is_set() and status == "succeeded":
            status, error = "interrupted", "Stopped before the job finished"
        ctx.stats["duration_seconds"] = round(time.monotonic() - started, 1)
        finish_run(run_id, status, ctx.stats, error)
    log = logger.info if status == "succeeded" else logger.error
    log(f"Job {job} {status} in {ctx.stats['duration_seconds']}s" + (f": {error}" if error else ""))
    if trigger == "schedule" and jobdef.healthcheck and status != "interrupted":
        ping_healthchecks(cfg, jobdef.healthcheck, 0 if status == "succeeded" else 1)
    return {"id": run_id, "job": job, "status": status, "error": error, "stats": ctx.stats}


# ── Schedules ─────────────────────────────────────────────────────────────────


def schedule_of(cfg: Any, job: JobDef) -> tuple[bool, str, str]:
    s = cfg.schedule
    return bool(getattr(s, f"{job.schedule}_enabled")), getattr(s, f"{job.schedule}_cron"), s.timezone


def next_time(cron: str, tz: str, after: datetime) -> datetime:
    base = after.astimezone(ZoneInfo(tz))
    return croniter(cron, base).get_next(datetime).astimezone(timezone.utc)


def upcoming(cfg: Any, now: datetime | None = None) -> dict[str, datetime | None]:
    now = now or datetime.now(timezone.utc)
    out: dict[str, datetime | None] = {}
    for job in JOBS.values():
        if not job.schedule:
            continue
        enabled, cron, tz = schedule_of(cfg, job)
        out[job.name] = next_time(cron, tz, now) if enabled and not job.requirement(cfg) else None
    return out


class Scheduler:
    """Tracks the next due time per scheduled job and notices schedule edits."""

    def __init__(self) -> None:
        self._plan: dict[str, tuple[tuple, datetime]] = {}

    def due(self, cfg: Any, now: datetime) -> str | None:
        due_job = None
        for job in JOBS.values():
            if not job.schedule:
                continue
            enabled, cron, tz = schedule_of(cfg, job)
            key = (enabled, cron, tz)
            if not enabled:
                self._plan.pop(job.name, None)
                continue
            planned = self._plan.get(job.name)
            if planned is None or planned[0] != key:
                self._plan[job.name] = (key, next_time(cron, tz, now))
                continue
            if planned[1] <= now and due_job is None:
                due_job = job.name
        return due_job

    def done(self, job: str, cfg: Any, now: datetime) -> None:
        """Plans the next run after the current time; missed slots are skipped, not caught up."""
        enabled, cron, tz = schedule_of(cfg, JOBS[job])
        self._plan[job] = ((enabled, cron, tz), next_time(cron, tz, now))


# ── Worker ────────────────────────────────────────────────────────────────────


def write_heartbeat(current: str | None = None) -> None:
    Path(get_bootstrap().worker_heartbeat_file).write_text(str(time.time()))
    try:
        db.execute(
            "INSERT INTO techpulse.runtime_state (key, value, updated_at) VALUES ('worker', %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (Jsonb({"version": __version__, "current_job": current}),),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Heartbeat not written: {type(e).__name__}")


def heartbeat_age(path: str | None = None) -> float | None:
    p = Path(path or get_bootstrap().worker_heartbeat_file)
    try:
        return time.time() - float(p.read_text().strip())
    except (OSError, ValueError):
        return None


class Worker:
    def __init__(self, poll: float = POLL_SECONDS):
        self.poll = poll
        self.stop = threading.Event()
        self.current: str | None = None
        self.scheduler = Scheduler()

    def _heartbeat_loop(self) -> None:
        while not self.stop.wait(HEARTBEAT_SECONDS):
            write_heartbeat(self.current)

    def install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: Any) -> None:
            logger.info(f"Signal {signum} received; stopping after the current step")
            self.stop.set()

        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    def tick(self) -> dict | None:
        """One scheduler step: a queued manual run first, else a due scheduled run."""
        cfg = settings_mod.load()
        claimed = claim_queued()
        if claimed:
            return self._run(claimed["job"], "manual", cfg, claimed["id"])
        now = datetime.now(timezone.utc)
        job = self.scheduler.due(cfg, now)
        if job:
            if JOBS[job].requirement(cfg):
                self.scheduler.done(job, cfg, now)
                return None
            result = self._run(job, "schedule", cfg)
            self.scheduler.done(job, settings_mod.load(), datetime.now(timezone.utc))
            return result
        return None

    def _run(self, job: str, trigger: str, cfg: Any, run_id: int | None = None) -> dict:
        self.current = job
        write_heartbeat(job)
        try:
            return execute(job, trigger, run_id=run_id, stop=self.stop, wait_for_lock=True, cfg=cfg)
        finally:
            self.current = None
            write_heartbeat(None)

    def run_forever(self) -> None:
        recovered = recover_interrupted()
        if recovered:
            logger.warning(f"Marked {recovered} unfinished run(s) as interrupted")
        cfg = settings_mod.load()
        for issue in settings_mod.config_issues(cfg):
            logger.log("WARNING" if issue["level"] != "info" else "INFO", f"Config: {issue['message']}")
        write_heartbeat(None)
        threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True).start()
        logger.info(f"Worker {__version__} started")
        while not self.stop.is_set():
            try:
                ran = self.tick()
            except Exception as e:  # noqa: BLE001 - keep the loop alive through database blips
                logger.exception(f"Scheduler step failed: {type(e).__name__}")
                ran = None
            if ran is None:
                self.stop.wait(self.poll)
        logger.info("Worker stopped")
