"""Serve the /v1 adapter with the browser pool of CloudflareBypassForScraping."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from cf_bypasser.browser.context import BrowserContextSession
from cf_bypasser.browser.pool import BrowserPool
from cf_bypasser.core.challenge import click_turnstile
from cf_bypasser.utils.constants import APP_VERSION
from cf_bypasser.utils.security import is_safe_url
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from adapter import Adapter

LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()
PORT = int(os.environ.get("PORT", "8191"))


class Session(BrowserContextSession):
    def all_cookies(self) -> list[dict[str, Any]]:
        return self.browser._run_cdp("Storage.getCookies", browserContextId=self.context_id)["cookies"]


def create_app(pool: BrowserPool | None = None, url_allowed=is_safe_url) -> FastAPI:
    pool = pool or BrowserPool()
    adapter = Adapter(
        pool,
        session_factory=Session,
        click=click_turnstile,
        url_allowed=url_allowed,
        version=APP_VERSION,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await pool.start()
        yield
        await pool.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    async def index() -> dict[str, Any]:
        return adapter.index()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1")
    async def v1(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        status, answer = await adapter.handle(payload)
        return JSONResponse(answer, status_code=status)

    return app


if __name__ == "__main__":
    logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host="0.0.0.0", port=PORT, log_level=LOG_LEVEL.lower())
