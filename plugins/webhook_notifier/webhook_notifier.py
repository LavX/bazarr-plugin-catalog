"""Webhook Notifier: delivers Bazarr+ subtitle notifications to HTTP webhooks, Discord, or ntfy."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from email.header import Header
from typing import Any

from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.notifier.v1 import NotifierPlugin

FORMATS = ("json", "discord", "ntfy")
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _validate_webhook_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise PluginError(INVALID_CONFIG, "Webhook URL is required.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise PluginError(INVALID_CONFIG, "Webhook URL must use http:// or https:// with a valid host.")
    return cleaned


def _build_body(payload_format: str, title: str, message: str, request: Mapping[str, Any]) -> tuple[bytes, str]:
    if payload_format == "discord":
        body = {
            "embeds": [
                {
                    "title": title[:256],
                    "description": message[:4000],
                    "color": 15844367,
                }
            ]
        }
        return json.dumps(body).encode("utf-8"), "application/json"
    if payload_format == "ntfy":
        return message.encode("utf-8"), "text/plain; charset=utf-8"
    body = {
        "event": request.get("event") or "notification",
        "title": title,
        "message": message,
        "media": request.get("media") if isinstance(request.get("media"), Mapping) else {},
        "links": request.get("links") if isinstance(request.get("links"), list) else [],
    }
    return json.dumps(body).encode("utf-8"), "application/json"


def _encode_header_value(value: str) -> str:
    sanitized = " ".join(value.replace("\r", " ").replace("\n", " ").split())[:200]
    try:
        sanitized.encode("ascii")
        return sanitized
    except UnicodeEncodeError:
        return Header(sanitized, "utf-8", maxlinelen=1000).encode()


def _post_webhook(url: str, body: bytes, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            ok = 200 <= resp.status < 300
            return {"ok": ok, "status_code": resp.status}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status_code": exc.code, "message": f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        return {"ok": False, "message": f"Webhook delivery failed: {exc}"}


class WebhookNotifierPlugin(NotifierPlugin):
    """Generic HTTP JSON, Discord embed, and ntfy notification channel plugin."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "webhook_notifier",
            "payload_formats": list(FORMATS),
            "supports_test": True,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors: list[str] = []
        fmt = str(cfg.get("payload_format") or "json").strip().lower()
        if fmt not in FORMATS:
            errors.append(f"payload_format must be one of {', '.join(FORMATS)}.")
        raw_url = str(cfg.get("webhook_url") or "").strip()
        if raw_url:
            try:
                _validate_webhook_url(raw_url)
            except PluginError as exc:
                errors.append(str(exc))
        return {"valid": not errors, "errors": errors, "contributions": {}}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return await self.send(
            {
                "event": "test",
                "title": "Bazarr+ Webhook Notifier Test",
                "message": "Test notification from Bazarr+ Webhook Notifier plugin.",
                "config": config,
                "secrets": secrets,
            },
            ctx,  # type: ignore[arg-type]
        )

    async def send(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        cfg = request.get("config") if isinstance(request.get("config"), Mapping) else {}
        secrets = request.get("secrets") if isinstance(request.get("secrets"), Mapping) else {}
        url_candidate = str(secrets.get("webhook_url") or cfg.get("webhook_url") or "").strip()
        url = _validate_webhook_url(url_candidate)
        fmt = str(cfg.get("payload_format") or "json").strip().lower()
        if fmt not in FORMATS:
            fmt = "json"
        title = str(request.get("title") or "Bazarr+ Notification")
        message = str(request.get("message") or "")
        body, content_type = _build_body(fmt, title, message, request)

        headers = {"Content-Type": content_type, "User-Agent": "BazarrPlus-WebhookNotifier/1.0"}
        if fmt == "ntfy":
            headers["Title"] = _encode_header_value(title)
        auth_token = str(secrets.get("auth_token") or "").strip()
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        return await asyncio.to_thread(_post_webhook, url, body, headers, 15.0)

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if action == "test":
            return await self.test(config, secrets, ctx)
        return {"ok": False, "message": f"Unknown action: {action}"}
