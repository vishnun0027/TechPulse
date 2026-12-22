"""FastAPI application: JSON API, public link endpoints, and the static UI."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware

from techpulse import __version__, db
from techpulse import settings as settings_mod
from techpulse.config import get_bootstrap
from techpulse.logging import setup_logging
from techpulse.web import api, public

STATIC_DIR = Path(__file__).parent / "static"

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    setup_logging()
    cfg = get_bootstrap()
    if not cfg.admin_password:
        logger.warning("ADMIN_PASSWORD is not set; the web UI cannot be used")
    if not cfg.effective_secret_key:
        logger.warning("SECRET_KEY is not set; secrets cannot be saved and digest links are not signed")
    db.migrate()
    for issue in settings_mod.config_issues(settings_mod.load()):
        if issue["level"] == "error":
            logger.warning(f"Config: {issue['message']}")
    logger.info(f"TechPulse {__version__} web app ready")
    yield
    db.close_pool()


def create_app(run_lifespan: bool = True) -> FastAPI:
    debug = get_bootstrap().debug
    app = FastAPI(
        title="TechPulse",
        version=__version__,
        lifespan=lifespan if run_lifespan else None,
        docs_url="/api/docs" if debug else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if debug else None,
    )
    app.add_middleware(SecurityHeaders)
    app.include_router(public.router)
    app.include_router(api.router)
    app.include_router(api.protected)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.exception_handler(db.DatabaseNotConfigured)
    def no_database(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "DATABASE_URL is not set."})

    return app


app = create_app()
