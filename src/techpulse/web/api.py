"""JSON API for the configuration UI. Every route needs a session or the API token."""

from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import urlparse

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel, Field

from techpulse import __version__, ask, db, feeds, integrations, jobs, security
from techpulse import settings as settings_mod
from techpulse.config import get_bootstrap
from techpulse.llm import LLMError
from techpulse.settings.store import SettingsError, merged_group
from techpulse.web.auth import (
    SESSION_COOKIE,
    client_ip,
    is_https,
    login_limiter,
    require_auth,
)

router = APIRouter(prefix="/api")
protected = APIRouter(prefix="/api", dependencies=[Depends(require_auth)])

SIGNALS = ("clicked", "saved", "dismissed", "more_like_this", "less_like_this")
STATUSES = ("queued", "ready", "delivered", "rejected", "failed")
WORKER_STALE_SECONDS = 90


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _row(row: dict | None) -> dict | None:
    return {k: _iso(v) for k, v in row.items()} if row else None


# ── Auth ──────────────────────────────────────────────────────────────────────


class LoginBody(BaseModel):
    password: str = Field(max_length=500)


@router.get("/auth/state")
def auth_state(request: Request) -> dict:
    return {
        "authenticated": security.valid_session(request.cookies.get(SESSION_COOKIE)),
        "password_configured": bool(get_bootstrap().admin_password),
        "version": __version__,
    }


@router.post("/auth/login")
def login(body: LoginBody, request: Request, response: Response) -> dict:
    if not get_bootstrap().admin_password:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "ADMIN_PASSWORD is not set on the server, so sign-in is disabled.")
    if not login_limiter.hit(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Try again in 15 minutes.")
    if not security.check_password(body.password):
        logger.warning(f"Failed sign-in from {client_ip(request)}")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong password.")
    response.set_cookie(
        SESSION_COOKIE, security.issue_session(), max_age=security.SESSION_TTL_SECONDS,
        httponly=True, samesite="strict", secure=is_https(request), path="/",
    )
    return {"authenticated": True}


@router.post("/auth/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"authenticated": False}


# ── Status ────────────────────────────────────────────────────────────────────


def _jobs_overview(cfg: Any) -> list[dict]:
    upcoming = jobs.upcoming(cfg)
    last = {r["job"]: r for r in db.fetch_all(
        """SELECT DISTINCT ON (job) id, job, trigger, status, queued_at, started_at, finished_at, error
             FROM techpulse.job_runs WHERE status NOT IN ('queued', 'running')
            ORDER BY job, id DESC""")}
    active = {r["job"]: r for r in db.fetch_all(
        "SELECT id, job, status, started_at FROM techpulse.job_runs WHERE status IN ('queued', 'running') "
        "ORDER BY id")}
    out = []
    for job in jobs.JOBS.values():
        out.append({
            "name": job.name,
            "label": job.label,
            "description": job.description,
            "scheduled": bool(job.schedule),
            "next_run": _iso(upcoming.get(job.name)),
            "blocked_reason": job.requirement(cfg),
            "last_run": _row(last.get(job.name)),
            "active_run": _row(active.get(job.name)),
        })
    return out


@protected.get("/status")
def get_status() -> dict:
    cfg = settings_mod.load()
    counts = {s: 0 for s in STATUSES}
    for r in db.fetch_all("SELECT status, count(*) AS n FROM techpulse.articles GROUP BY status"):
        counts[r["status"]] = r["n"]
    feed_counts = db.fetch_one(
        "SELECT count(*) FILTER (WHERE is_active) AS active, count(*) AS total, "
        "count(*) FILTER (WHERE is_active AND consecutive_failures >= 3) AS failing FROM techpulse.feeds")
    recent = db.fetch_one(
        "SELECT count(*) FILTER (WHERE delivered_at > now() - interval '7 days') AS delivered_7d, "
        "count(*) FILTER (WHERE created_at > now() - interval '24 hours') AS collected_24h FROM techpulse.articles")
    llm = db.fetch_one(
        "SELECT count(*) AS calls, count(*) FILTER (WHERE NOT ok) AS failures, "
        "coalesce(sum(prompt_tokens + completion_tokens), 0) AS tokens "
        "FROM techpulse.llm_calls WHERE created_at > now() - interval '24 hours'")
    worker = db.fetch_one(
        "SELECT value, extract(epoch FROM now() - updated_at) AS age FROM techpulse.runtime_state "
        "WHERE key = 'worker'")
    worker_info = {"seen": False, "ok": False, "age_seconds": None, "current_job": None}
    if worker:
        age = float(worker["age"])
        worker_info = {"seen": True, "ok": age < WORKER_STALE_SECONDS, "age_seconds": round(age),
                       "current_job": (worker["value"] or {}).get("current_job")}
    issues = settings_mod.config_issues(cfg, active_feeds=feed_counts["active"])
    if not worker_info["ok"]:
        issues.insert(0, {"level": "error", "area": "worker",
                          "message": "The worker is not running, so nothing is collected or sent."})
    return {
        "version": __version__,
        "now": datetime.now(timezone.utc).isoformat(),
        "database": db.health(),
        "worker": worker_info,
        "ai_configured": settings_mod.store.llm_ready(cfg),
        "delivery_channels": [n for n, v in (("Slack", cfg.delivery.slack_webhook_url),
                                             ("Discord", cfg.delivery.discord_webhook_url)) if v],
        "issues": issues,
        "articles": {**counts, **recent},
        "feeds": feed_counts,
        "llm_24h": llm,
        "jobs": _jobs_overview(cfg),
    }


# ── Settings ──────────────────────────────────────────────────────────────────


class SettingsBody(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


def _group_or_404(key: str) -> None:
    if key not in settings_mod.GROUP_MAP:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown settings group.")


@protected.get("/settings")
def get_settings() -> dict:
    return {"groups": settings_mod.describe()}


@protected.put("/settings/{group}")
def put_settings(group: str, body: SettingsBody) -> Any:
    _group_or_404(group)
    try:
        settings_mod.save_group(group, body.values)
    except SettingsError as e:
        return JSONResponse(status_code=422, content={"detail": "Some values are invalid.", "errors": e.errors})
    except security.SecretKeyMissing:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "SECRET_KEY is not set on the server.")
    ask.clear_cache()
    return {"group": next(g for g in settings_mod.describe() if g["key"] == group)}


@protected.post("/settings/{group}/test")
def test_settings(group: str, body: SettingsBody) -> Any:
    _group_or_404(group)
    target = settings_mod.GROUP_MAP[group].test
    if not target:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This group has nothing to test.")
    try:
        values = merged_group(settings_mod.load(), group, body.values)
    except SettingsError as e:
        return JSONResponse(status_code=422, content={"detail": "Some values are invalid.", "errors": e.errors})
    return integrations.run_test(target, values)


# ── Feeds ─────────────────────────────────────────────────────────────────────


class FeedCreate(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    name: str = Field("", max_length=200)
    validate_feed: bool = Field(True, alias="validate")


class FeedUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    is_active: bool | None = None


class FeedImport(BaseModel):
    text: str = Field(max_length=200_000)


class FeedTest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


def _check_url(url: str) -> str:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(422, "Enter a full http:// or https:// feed URL.")
    return url


@protected.get("/feeds")
def list_feeds() -> dict:
    return {"feeds": [_row(r) for r in feeds.overview()]}


@protected.post("/feeds", status_code=201)
def add_feed(body: FeedCreate) -> dict:
    url = _check_url(body.url)
    name = body.name.strip()
    if body.validate_feed:
        result = integrations.test_feed(url)
        if not result["ok"]:
            raise HTTPException(422, result["message"])
        name = name or (result.get("title") or "")[:200]
    name = name or (urlparse(url).hostname or url).removeprefix("www.")
    try:
        row = db.fetch_one("INSERT INTO techpulse.feeds (name, url) VALUES (%s, %s) RETURNING id, name, url",
                           (name[:200], url))
    except psycopg.errors.UniqueViolation:
        raise HTTPException(status.HTTP_409_CONFLICT, "This feed is already in your list.")
    return {"feed": row}


@protected.post("/feeds/test")
def test_feed(body: FeedTest) -> dict:
    return integrations.test_feed(_check_url(body.url))


@protected.post("/feeds/import")
def import_feeds(body: FeedImport) -> dict:
    added, existing, invalid = 0, 0, []
    for line in body.text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, url = "", line
        if "|" in line:
            name, url = (p.strip() for p in line.split("|", 1))
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            invalid.append(line[:200])
            continue
        name = (name or parsed.hostname.removeprefix("www."))[:200]
        row = db.fetch_one("INSERT INTO techpulse.feeds (name, url) VALUES (%s, %s) ON CONFLICT (url) DO NOTHING "
                           "RETURNING id", (name, url))
        if row:
            added += 1
        else:
            existing += 1
    return {"added": added, "existing": existing, "invalid": invalid}


@protected.patch("/feeds/{feed_id}")
def update_feed(feed_id: int, body: FeedUpdate) -> dict:
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "Nothing to change.")
    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise HTTPException(422, "Name cannot be empty.")
    sets = ", ".join(f"{k} = %({k})s" for k in changes)
    row = db.fetch_one(f"UPDATE techpulse.feeds SET {sets} WHERE id = %(id)s RETURNING id, name, url, is_active",
                       {**changes, "id": feed_id})
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found.")
    return {"feed": row}


@protected.delete("/feeds/{feed_id}")
def delete_feed(feed_id: int) -> dict:
    if not db.execute("DELETE FROM techpulse.feeds WHERE id = %s", (feed_id,)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Feed not found.")
    return {"deleted": True}


# ── Jobs ──────────────────────────────────────────────────────────────────────


@protected.get("/jobs")
def list_jobs() -> dict:
    return {"jobs": _jobs_overview(settings_mod.load())}


@protected.post("/jobs/{job}/run", status_code=202)
def run_job(job: str) -> dict:
    if job not in jobs.JOBS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown job.")
    run_id, created = jobs.enqueue(job)
    return {"run_id": run_id, "created": created,
            "message": "Queued; the worker starts it within a few seconds." if created
            else "This job is already queued or running."}


@protected.get("/runs")
def list_runs(job: str | None = None, limit: int = Query(50, ge=1, le=200)) -> dict:
    rows = db.fetch_all(
        """SELECT id, job, trigger, status, queued_at, started_at, finished_at, stats, error
             FROM techpulse.job_runs WHERE %(job)s::text IS NULL OR job = %(job)s
            ORDER BY id DESC LIMIT %(limit)s""",
        {"job": job, "limit": limit},
    )
    return {"runs": [_row(r) for r in rows]}


@protected.get("/runs/{run_id}")
def get_run(run_id: int) -> dict:
    row = db.fetch_one("SELECT * FROM techpulse.job_runs WHERE id = %s", (run_id,))
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found.")
    return {"run": _row(row)}


# ── Articles ──────────────────────────────────────────────────────────────────


class FeedbackBody(BaseModel):
    signal: Literal["clicked", "saved", "dismissed", "more_like_this", "less_like_this"]


class AskBody(BaseModel):
    question: str = Field(min_length=3, max_length=500)


_ARTICLE_COLUMNS = """a.id::text AS id, a.title, a.url, a.source, a.status, a.reject_reason, a.last_error,
    a.attempts, a.score, a.llm_score, a.novelty_score, a.source_quality, a.summary, a.why_it_matters, a.topics,
    a.published_at, a.created_at, a.processed_at, a.delivered_at,
    (SELECT array_agg(DISTINCT signal) FROM techpulse.feedback f WHERE f.article_id = a.id) AS signals"""


@protected.get("/articles")
def list_articles(
    status_filter: str | None = Query(None, alias="status"),
    q: str | None = Query(None, max_length=200),
    min_score: float | None = Query(None, ge=0, le=10),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict:
    if status_filter and status_filter not in STATUSES:
        raise HTTPException(422, "Unknown status.")
    params = {"status": status_filter, "q": f"%{q.strip()}%" if q and q.strip() else None,
              "min": min_score, "limit": limit, "offset": offset}
    where = """(%(status)s::text IS NULL OR a.status = %(status)s)
           AND (%(q)s::text IS NULL OR a.title ILIKE %(q)s OR a.source ILIKE %(q)s)
           AND (%(min)s::real IS NULL OR a.score >= %(min)s)"""
    rows = db.fetch_all(
        f"SELECT {_ARTICLE_COLUMNS} FROM techpulse.articles a WHERE {where} "
        "ORDER BY a.created_at DESC, a.id LIMIT %(limit)s OFFSET %(offset)s", params)
    total = db.fetch_one(f"SELECT count(*) AS n FROM techpulse.articles a WHERE {where}", params)["n"]
    return {"articles": [_row(r) for r in rows], "total": total}


def _article_exists(article_id: str) -> None:
    try:
        row = db.fetch_one("SELECT 1 AS ok FROM techpulse.articles WHERE id = %s::uuid", (article_id,))
    except psycopg.errors.InvalidTextRepresentation:
        row = None
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found.")


@protected.post("/articles/{article_id}/feedback")
def article_feedback(article_id: str, body: FeedbackBody) -> dict:
    _article_exists(article_id)
    db.execute("INSERT INTO techpulse.feedback (article_id, signal) VALUES (%s::uuid, %s)", (article_id, body.signal))
    return {"recorded": body.signal}


@protected.post("/articles/{article_id}/requeue")
def requeue_article(article_id: str) -> dict:
    _article_exists(article_id)
    count = db.execute(
        """UPDATE techpulse.articles SET status = 'queued', attempts = 0, last_error = NULL, reject_reason = NULL
            WHERE id = %s::uuid AND status IN ('rejected', 'failed')""", (article_id,))
    if not count:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Only rejected or failed articles can be analysed again.")
    return {"requeued": True}


@protected.post("/ask")
def ask_archive(body: AskBody) -> dict:
    cfg = settings_mod.load()
    if not settings_mod.store.llm_ready(cfg):
        raise HTTPException(status.HTTP_409_CONFLICT, "Set up an AI provider first.")
    try:
        return ask.answer(cfg, body.question)
    except LLMError as e:
        logger.warning(f"Ask failed: {e}")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The AI provider did not answer. Try again later.")
