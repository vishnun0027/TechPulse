"""Endpoints reachable without signing in: health and the signed digest links."""

import html
import urllib.parse

import psycopg
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from loguru import logger

from techpulse import __version__, db, security
from techpulse.web.auth import client_ip, link_limiter

router = APIRouter()

ACTION_LABELS = {"more_like_this": "Liked", "less_like_this": "Disliked", "saved": "Saved", "dismissed": "Dismissed"}
BLOCKED_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254", "metadata.google.internal"}


@router.get("/health")
def health() -> JSONResponse:
    state = db.health()
    body = {"status": "healthy" if state["ok"] else "unhealthy", "version": __version__, "database": state}
    return JSONResponse(status_code=200 if state["ok"] else 503, content=body)


def _page(title: str, message: str, badge: str = "", code: int = 200) -> HTMLResponse:
    badge_html = f'<div class="badge">{html.escape(badge)}</div>' if badge else ""
    return HTMLResponse(status_code=code, content=f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} - TechPulse</title><link rel="stylesheet" href="/static/app.css"></head>
<body class="notice-page"><main class="notice"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>
{badge_html}</main></body></html>""")


def _limit(request: Request) -> None:
    if not link_limiter.hit(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Try again in a minute.")


def _record(article_id: str, signal: str) -> bool:
    try:
        db.execute(
            "INSERT INTO techpulse.feedback (article_id, signal) "
            "SELECT id, %s FROM techpulse.articles WHERE id = %s::uuid", (signal, article_id))
        return True
    except (psycopg.Error, ValueError) as e:
        logger.warning(f"Feedback not recorded for {article_id}: {type(e).__name__}")
        return False


def _safe_redirect(target: str) -> str:
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid redirect URL scheme.")
    host = (parsed.hostname or "").lower()
    if not host or host in BLOCKED_HOSTS or host.endswith(".internal") or host.endswith(".local"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Redirect to internal hosts is not allowed.")
    return target


@router.get("/articles/{article_id}/click")
def click(request: Request, article_id: str, redirect: str = Query(max_length=4000),
          token: str = Query(max_length=128), user_id: str | None = Query(None, max_length=64)) -> RedirectResponse:
    """Records a click, then redirects to the article. Links from the multi-user
    version carry a user_id that is part of the signed message."""
    _limit(request)
    # The query string is decoded once by the framework, which yields the URL that was signed.
    if not security.verify(security.click_message(article_id, redirect, user_id), token):
        logger.warning(f"Invalid click token for article {article_id}")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid link.")
    target = _safe_redirect(redirect)
    _record(article_id, "clicked")
    return RedirectResponse(url=target, status_code=302)


@router.get("/articles/{article_id}/action", response_class=HTMLResponse)
def action(request: Request, article_id: str, signal: str = Query(max_length=32), token: str = Query(max_length=128),
           user_id: str | None = Query(None, max_length=64)) -> HTMLResponse:
    _limit(request)
    if signal not in ACTION_LABELS:
        return _page("Unknown action", "This feedback link is not valid.", code=400)
    if not security.verify(security.action_message(article_id, signal, user_id), token):
        logger.warning(f"Invalid action token for article {article_id}")
        return _page("Link not valid", "This feedback link is invalid or was changed.", code=403)
    if not _record(article_id, signal):
        return _page("Not saved", "Your feedback could not be saved. Please try again later.", code=500)
    return _page("Feedback recorded", "Future digests will take this into account.", ACTION_LABELS[signal])
