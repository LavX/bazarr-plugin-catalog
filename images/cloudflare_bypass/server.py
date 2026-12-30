"""Serve the /v1 adapter with the browser pool of CloudflareBypassForScraping."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Callable

import uvicorn
from cf_bypasser.browser import pool as upstream_pool
from cf_bypasser.browser import relay as upstream_relay
from cf_bypasser.browser.context import BrowserContextSession
from cf_bypasser.core.challenge import click_turnstile
from cf_bypasser.core.turnstile import inject_and_solve_turnstile
from cf_bypasser.utils.constants import APP_VERSION
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from adapter import Adapter
from egress import is_public, open_public, url_is_public

LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()
PORT = int(os.environ.get("PORT", "8191"))

# CF_HEADLESS is off in the Dockerfile. Headless mode calls itself HeadlessChrome, and overriding that user agent
# empties navigator.userAgentData.brands. Cloudflare refuses both (Turnstile error 600010). A normal browser on
# Chromium's headless display needs no X server and keeps its own identity, but its window has no size by default.
WINDOW_ARGS = ("--ozone-platform=headless", "--window-size=1280,900")


class Session(BrowserContextSession):
    def all_cookies(self) -> list[dict[str, Any]]:
        return self.browser._run_cdp("Storage.getCookies", browserContextId=self.context_id)["cookies"]


class PublicBrowserPool(upstream_pool.BrowserPool):
    """Browsers that make every connection through a local relay, which only connects to allowed addresses.

    Upstream has the relay for its proxy support and no setting for either part, so both are replaced here.
    """

    def __init__(self, size: int = upstream_pool.BROWSER_COUNT, allowed: Callable[[str], bool] = is_public) -> None:
        super().__init__(size=size)
        self._relay = upstream_relay.ProxyRelay("direct")
        self._browser_args = upstream_pool.browser_args

        async def connect(_upstream: str, host: str, port: int):
            return await open_public(host, port, allowed)

        upstream_relay.open_upstream = connect
        upstream_pool.browser_args = self._relayed_args

    def _relayed_args(self, locale: str) -> list[str]:
        # Without the bypass entry the browser would still go straight to localhost and link-local addresses.
        return [
            *self._browser_args(locale),
            f"--proxy-server={self._relay.url}",
            "--proxy-bypass-list=<-loopback>",
            *WINDOW_ARGS,
        ]

    async def start(self) -> None:
        await self._relay.start()
        await super().start()

    async def stop(self) -> None:
        await super().stop()
        await self._relay.stop()


def create_app() -> FastAPI:
    pool = PublicBrowserPool()
    adapter = Adapter(
        pool,
        session_factory=Session,
        click=click_turnstile,
        solve_turnstile=inject_and_solve_turnstile,
        url_allowed=url_is_public,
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
