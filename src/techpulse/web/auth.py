"""Admin authentication: session cookie from the admin password, or a bearer API token."""

import threading
import time
from collections import deque
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

from techpulse import security

SESSION_COOKIE = "techpulse_session"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
BODY_METHODS = {"POST", "PUT", "PATCH"}


class RateLimiter:
    """Sliding-window limit per key, in memory. One app process is enough for one user."""

    def __init__(self, limit: int, window_seconds: float):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> bool:
        """Records a hit; returns False when the key is over the limit."""
        now = now or time.monotonic()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v}
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = RateLimiter(limit=10, window_seconds=15 * 60)
link_limiter = RateLimiter(limit=30, window_seconds=60)


def client_ip(request: Request) -> str:
    # Behind Cloudflare Tunnel every request arrives from localhost; the real client
    # address is in CF-Connecting-IP. The app port is bound to 127.0.0.1, so only the
    # tunnel can set this header.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def is_https(request: Request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "") == "https"
            or '"scheme":"https"' in request.headers.get("cf-visitor", "").replace(" ", ""))


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True  # non-browser clients; SameSite=Strict already blocks cross-site cookies
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlparse(origin).netloc == host


def require_auth(request: Request) -> str:
    """Dependency for every /api route except login. Returns how the caller authenticated."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token:
        if security.check_api_token(token.strip()):
            return "token"
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API token.")
    if security.valid_session(request.cookies.get(SESSION_COOKIE)):
        if request.method in UNSAFE_METHODS:
            if not _same_origin(request):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-origin request refused.")
            # Cross-site HTML forms cannot send JSON, so requiring it blocks form-based CSRF.
            content_type = request.headers.get("content-type", "").split(";")[0].strip()
            if request.method in BODY_METHODS and content_type != "application/json":
                raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Send JSON.")
        return "session"
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required.")
