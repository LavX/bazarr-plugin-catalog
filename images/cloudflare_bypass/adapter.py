"""FlareSolverr's /v1 API on top of the browser pool of CloudflareBypassForScraping.

Subtitle providers already speak FlareSolverr's /v1: ``request.get`` and ``request.post`` with a ``maxTimeout``,
answered with the page, its cookies and the browser's user agent. This module answers the same calls with the
Brave pool, so a provider needs no change to use it.

``turnstile.solve`` is our own addition for a site that asks for a Turnstile token in one of its API calls. It
takes the ``sitekey`` and ``action`` of the site's widget and answers with ``solution.turnstile_token``.

Nothing here imports the browser packages. ``server.py`` passes them in, and the tests pass in stand-ins.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

logger = logging.getLogger("cloudflare_bypass")

DEFAULT_TIMEOUT_SECONDS = 60.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 170.0  # Bazarr+ gives up on a managed solver after 180 seconds
NAVIGATION_TIMEOUT_SECONDS = 30.0
NAVIGATION_SHARE = 0.6  # of the time left, so a page that never finishes loading can still be returned
POLL_SECONDS = 0.25
CLICK_COOLDOWN_SECONDS = 3.0
SETTLE_READS = 2
SETTLE_MAX_SECONDS = 5.0

CHALLENGED = "challenged"
BLOCKED = "blocked"
WAITING = "waiting"  # nothing of the site is shown yet
PARTIAL = "partial"  # empty or still loading, good enough once it stays that way
CLEAR = "clear"

# Only the interstitial itself defines this. "cloudflare" and "/cdn-cgi/challenge-platform/" also appear on
# ordinary pages of a site that sits behind Cloudflare.
CHALLENGE_MARKER = "_cf_chl_opt"
CHALLENGE_TITLE = "just a moment"
FORM_MARKER = "data-bazarr-form"

# Cloudflare ties these to the browser that earned them, so a copy from another client only gets in the way.
CLOUDFLARE_COOKIE_PREFIXES = ("cf_", "__cf")

USER_AGENT_JS = "return navigator.userAgent"
PAGE_JS = (
    "return JSON.stringify([document.readyState, document.title || '',"
    " (performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0])"
)
# The characters Cloudflare uses in both. Nothing else may reach the page that shows the widget.
WIDGET_VALUE = re.compile(r"[A-Za-z0-9_-]{1,100}")

# A field named "submit" hides form.submit(), so the method is taken from the prototype.
SUBMIT_JS = "HTMLFormElement.prototype.submit.call(document.forms[0])"


class SolveError(Exception):
    """A request that cannot be answered. The message goes back to the caller."""


@dataclass(frozen=True)
class SolveRequest:
    url: str
    timeout: float
    cookies: dict[str, str]
    form: list[tuple[str, str]] | None
    only_cookies: bool
    sitekey: str | None = None
    action: str | None = None


def timeout_seconds(payload: dict[str, Any]) -> float:
    value = payload.get("maxTimeout")
    if value is None:
        return DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SolveError("maxTimeout must be a number of milliseconds")
    return min(max(value / 1000, MIN_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS)


def _request_cookies(payload: dict[str, Any]) -> dict[str, str]:
    given = payload.get("cookies")
    if given is None:
        return {}
    if not isinstance(given, list) or not all(isinstance(item, dict) for item in given):
        raise SolveError("cookies must be a list of objects with a name and a value")
    return {
        str(item["name"]): str(item["value"])
        for item in given
        if item.get("name")
        and item.get("value") is not None
        and not str(item["name"]).startswith(CLOUDFLARE_COOKIE_PREFIXES)
    }


def _request_form(payload: dict[str, Any]) -> list[tuple[str, str]]:
    body = payload.get("postData")
    try:
        fields = parse_qsl(body, keep_blank_values=True, strict_parsing=True) if isinstance(body, str) else []
    except ValueError:
        fields = []
    if not fields:
        raise SolveError("postData must be a urlencoded form")
    return fields


def _widget_value(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not WIDGET_VALUE.fullmatch(value):
        raise SolveError(f"{name} must be the one of the site's Turnstile widget")
    return value


def parse_request(payload: dict[str, Any]) -> SolveRequest:
    command = payload.get("cmd")
    if isinstance(command, str) and command.startswith("sessions."):
        raise SolveError("sessions are not supported: every request gets a clean browser context")
    if command not in ("request.get", "request.post", "turnstile.solve"):
        raise SolveError("cmd must be request.get, request.post or turnstile.solve")
    url = payload.get("url")
    if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise SolveError("url must be an http or https address")
    if payload.get("proxy"):
        # Going on without it would send the request from an address the caller meant to hide.
        raise SolveError("proxy is not supported")
    turnstile = command == "turnstile.solve"
    return SolveRequest(
        url=url,
        timeout=timeout_seconds(payload),
        cookies=_request_cookies(payload),
        form=_request_form(payload) if command == "request.post" else None,
        only_cookies=bool(payload.get("returnOnlyCookies")),
        sitekey=_widget_value(payload, "sitekey") if turnstile else None,
        action=_widget_value(payload, "action") if turnstile and payload.get("action") is not None else None,
    )


def form_page(url: str, fields: list[tuple[str, str]]) -> str:
    inputs = "".join(
        f'<input type="hidden" name="{html.escape(name)}" value="{html.escape(value)}">' for name, value in fields
    )
    return (
        f'<!DOCTYPE html><html {FORM_MARKER}><head><meta charset="utf-8"></head><body>'
        f'<form method="POST" accept-charset="utf-8" action="{html.escape(url)}">{inputs}</form></body></html>'
    )


def site_cookies(cookies: list[dict[str, Any]], host: str) -> list[dict[str, Any]]:
    """The cookies a request to ``host`` would send, with the names Selenium and so FlareSolverr use."""
    found = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or host)
        bare = domain.lstrip(".").lower()
        if host != bare and not host.endswith("." + bare):
            continue
        item = {key: cookie[key] for key in ("name", "value", "path", "httpOnly", "secure", "sameSite") if key in cookie}
        item["domain"] = domain
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            item["expiry"] = int(expires)
        found.append(item)
    return found


def page_state(ready: str, title: str, page: str) -> str:
    if FORM_MARKER in page[:200]:
        return WAITING  # our own form, until the site answers it
    lowered = title.strip().lower()
    if lowered.startswith(CHALLENGE_TITLE) or CHALLENGE_MARKER in page:
        return CHALLENGED
    if "cloudflare" in lowered and lowered.startswith(("attention required", "access denied")):
        return BLOCKED
    empty = not page or (not title and page.lower().endswith("<body></body></html>"))
    return PARTIAL if empty or ready != "complete" else CLEAR


class Adapter:
    def __init__(
        self,
        pool: Any,
        *,
        session_factory: Callable[[Any], Any],
        click: Callable[[Any], bool],
        solve_turnstile: Callable[..., Any],
        url_allowed: Callable[[str], bool],
        version: str,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pool = pool
        self.version = version
        self.grace = 5.0
        self._session_factory = session_factory
        self._click = click
        self._solve_turnstile = solve_turnstile
        self._url_allowed = url_allowed
        self._clock = clock
        self._sleep = sleep

    def index(self) -> dict[str, Any]:
        # Bazarr+ recognises a solver by the word FlareSolverr in this message.
        return {"msg": "CloudflareBypass is ready! It answers the FlareSolverr /v1 API.", "version": self.version}

    async def handle(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """Answer one /v1 call with an HTTP status and a JSON body. Failures are 500, as FlareSolverr's are."""
        started = int(time.time() * 1000)
        status, answer = 200, {}
        try:
            if not isinstance(payload, dict):
                raise SolveError("the request must be a JSON object")
            if payload.get("cmd") == "sessions.list":
                answer = {"message": "", "sessions": []}
            else:
                challenged, solution = await self._solve(parse_request(payload))
                message = "Challenge solved!" if challenged else "Challenge not detected!"
                answer = {"message": message, "solution": solution}
        except SolveError as error:
            status, answer = 500, {"message": f"Error: {error}"}
            logger.warning("Request failed: %s", error)
        except Exception as error:
            # The text of a browser error can quote the page or a cookie, so only its type is told.
            status, answer = 500, {"message": f"Error: the browser failed ({type(error).__name__})"}
            logger.error("The browser failed (%s)", type(error).__name__)
            logger.debug("Details", exc_info=True)
        return status, {
            "status": "ok" if status == 200 else "error",
            **answer,
            "startTimestamp": started,
            "endTimestamp": int(time.time() * 1000),
            "version": self.version,
        }

    async def _solve(self, request: SolveRequest) -> tuple[bool, dict[str, Any]]:
        deadline = self._clock() + request.timeout

        async def run() -> tuple[bool, dict[str, Any]]:
            if not await self.pool.run(self._url_allowed, request.url):
                raise SolveError("the address does not resolve, or is a private one")
            async with self.pool.lease() as slot:
                try:
                    return await self.pool.run(self._job, slot.browser, request, deadline)
                except asyncio.CancelledError:
                    # The worker thread may still be driving this browser, so it is never handed out again.
                    slot.poisoned = True
                    raise

        try:
            # The job keeps to the deadline itself. This limit is for a queue that is too long or a stuck browser.
            return await asyncio.wait_for(run(), request.timeout + self.grace)
        except asyncio.TimeoutError:
            raise SolveError(self._timeout_message(request)) from None

    @staticmethod
    def _timeout_message(request: SolveRequest) -> str:
        return f"Error solving the challenge. Timeout after {request.timeout} seconds."

    def _job(self, browser: Any, request: SolveRequest, deadline: float) -> tuple[bool, dict[str, Any]]:
        """Runs on a pool thread: one throwaway browser context, one page."""
        if self._clock() >= deadline:
            raise SolveError(self._timeout_message(request))
        with self._session_factory(browser) as session:
            tab = session.tab
            if request.sitekey is not None:
                return True, self._turnstile_solution(session, request, deadline)
            if request.cookies:
                session.set_cookies(request.cookies, request.url)
            if request.form is not None:
                self._open_form(tab, request)
                tab.run_js(SUBMIT_JS)
            elif not self._open(tab, request.url, deadline) and not str(tab.url or "").startswith("http"):
                raise SolveError("the page could not be opened")
            challenged, status, page = self._wait_for_page(tab, request, deadline)
            url = str(tab.url or "")
            if not url.startswith("http"):
                raise SolveError("the page could not be opened")
            if url != request.url and not self._url_allowed(url):
                # The relay has already refused the connection. This tells the caller why there is no page.
                raise SolveError("the site sent the browser to a private address")
            solution = {
                "url": url,
                "status": status,
                "cookies": site_cookies(session.all_cookies(), (urlsplit(url).hostname or "").lower()),
                "userAgent": session.user_agent(),
            }
            if not request.only_cookies:
                solution |= {"headers": {}, "response": page}
            return challenged, solution

    def _turnstile_solution(self, session: Any, request: SolveRequest, deadline: float) -> dict[str, Any]:
        # The widget is shown on a page of our own at the site's address, so the site itself is not contacted.
        result = self._solve_turnstile(
            session.tab,
            url=request.url,
            sitekey=request.sitekey,
            action=request.action,
            timeout=deadline - self._clock(),
            log=logger.debug,
        )
        if not result.success or not result.token:
            raise SolveError(f"Turnstile was not solved ({str(result.error)[:100]})")
        return {"url": request.url, "turnstile_token": result.token, "userAgent": session.user_agent()}

    def _open(self, tab: Any, url: str, deadline: float) -> bool:
        left = (deadline - self._clock()) * NAVIGATION_SHARE
        return bool(tab.get(url, retry=0, timeout=min(max(left, 1.0), NAVIGATION_TIMEOUT_SECONDS)))

    def _open_form(self, tab: Any, request: SolveRequest) -> None:
        """Show a page with the form at the target address without asking the site for it.

        Submitting from the site's own origin sends the right Origin header and the cookies a cross-site form
        would leave out.
        """
        page = base64.b64encode(form_page(request.url, request.form or []).encode("utf-8")).decode("ascii")

        def serve(**event: Any) -> None:
            tab.driver.run(
                "Fetch.fulfillRequest",
                requestId=event["requestId"],
                responseCode=200,
                responseHeaders=[{"name": "Content-Type", "value": "text/html; charset=utf-8"}],
                body=page,
            )

        tab.driver.set_callback("Fetch.requestPaused", serve, immediate=True)
        try:
            tab.run_cdp("Fetch.enable", patterns=[{"requestStage": "Request", "resourceType": "Document"}])
            tab.get(request.url, retry=0, timeout=5)
        finally:
            tab.driver.set_callback("Fetch.requestPaused", None, immediate=True)
            tab.run_cdp("Fetch.disable")

    def _wait_for_page(self, tab: Any, request: SolveRequest, deadline: float) -> tuple[bool, int, str]:
        challenged = False
        next_click = 0.0
        last_size, same_reads, clear_since = -1, 0, None
        while self._clock() < deadline:
            state, status, page = self._read(tab)
            now = self._clock()
            if state == BLOCKED:
                raise SolveError("Cloudflare has blocked this request. The site may not accept this IP address.")
            if state in (CLEAR, PARTIAL):
                clear_since = now if clear_since is None else clear_since
                same_reads = same_reads + 1 if state == CLEAR and len(page) == last_size else 0
                last_size = len(page)
                if same_reads >= SETTLE_READS or now - clear_since >= SETTLE_MAX_SECONDS:
                    return challenged, status, page
            else:
                last_size, same_reads, clear_since = -1, 0, None
            if state == CHALLENGED:
                challenged = True
                if now >= next_click and self._click(tab):
                    next_click = now + CLICK_COOLDOWN_SECONDS
            self._sleep(POLL_SECONDS)
        raise SolveError(self._timeout_message(request))

    @staticmethod
    def _read(tab: Any) -> tuple[str, int, str]:
        try:
            ready, title, status = json.loads(tab.run_js(PAGE_JS))
            page = tab.html or ""
        except Exception as error:
            # The page is being replaced, which is what happens right after a challenge is solved.
            logger.debug("Page not readable yet (%s)", type(error).__name__)
            return WAITING, 0, ""
        return page_state(ready, title, page), int(status) or 200, page
