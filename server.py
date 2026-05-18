"""
BOSS QA Report — standalone FastAPI app.
Runs on port 3031 (independent of automation_realtime on 3030).
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from starlette.middleware.base import BaseHTTPMiddleware

from config import load_config
from qa_report import register

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")

STATIC_DIR = Path(__file__).parent / "app" / "static"


def create_app():
    config = load_config()

    app = FastAPI(
        title="BOSS QA Report",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    class _SecurityHeaders(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            return response

    app.add_middleware(_SecurityHeaders)

    # Register QA report API routes
    register(app, config)

    # Serve static files
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/api/health")
    async def health():
        return {"ok": True, "service": "boss-qa-report"}

    return app, config


if __name__ == "__main__":
    import uvicorn
    app, config = create_app()
    uvicorn.run(app, host=config.host, port=config.port)
