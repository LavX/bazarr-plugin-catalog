"""Ad Removal: takes adverts out of subtitles after a download, from Subtitle Tools, or in a batch."""

from __future__ import annotations

import base64

from collections.abc import Callable, Mapping
from typing import Any

from ad_engine import MAX_SECONDS, Result, Rules, clean, time_limit
from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import DECLINED, PluginError
from bazarr_plugin_sdk.post_processor.v1 import PostProcessorPlugin

HOST_SUBTITLES = "host.subtitles.v1"
FORMATS = ("srt", "ass", "ssa", "vtt")
MAX_SUBTITLE_BYTES = 16 * 1024 * 1024
HOST_CALL_SECONDS = 60.0
# Below the default of 100, so other plugins see the subtitle without its adverts.
EVENT_PRIORITY = 40
EVENTS = ("subtitle_downloaded", "subtitle_upgraded")
NOTHING_FOUND = "No adverts found."
TOO_SLOW = "Your own patterns take too long to match. Simplify the expressions between slashes. Nothing was changed."

_UTF8_BOM = b"\xef\xbb\xbf"
_UTF16_BOMS = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}


def _runs_on_download(config: Mapping[str, Any]) -> bool:
    return config.get("auto_run_on_download", True) is not False


def _rules(config: Mapping[str, Any]) -> Rules:
    return Rules(
        remove_credits=config.get("remove_credits") is True,
        patterns=str(config.get("own_patterns") or "").splitlines(),
        exceptions=str(config.get("exceptions") or "").splitlines(),
    )


def _content(payload: Mapping[str, Any]) -> bytes:
    if isinstance(payload.get("content_b64"), str):
        try:
            raw = base64.b64decode(payload["content_b64"], validate=True)
        except ValueError as exc:
            raise PluginError(DECLINED, "content_b64 must be valid base64.", reason="invalid_input") from exc
    elif isinstance(payload.get("content"), str):
        raw = payload["content"].encode("utf-8")
    else:
        raise PluginError(DECLINED, "content_b64 or content is required.", reason="invalid_input")
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise PluginError(DECLINED, "Subtitle content exceeds 16 MiB.", reason="invalid_input")
    return raw


def _decode(raw: bytes) -> tuple[str, bool, Callable[[str], bytes]]:
    """The text, whether it is UTF-8, and the way back to bytes."""
    encoding = _UTF16_BOMS.get(raw[:2])
    if encoding is not None:
        try:
            text = raw[2:].decode(encoding)
        except UnicodeDecodeError as exc:
            raise PluginError(DECLINED, "The subtitle is not valid UTF-16.", reason="invalid_encoding") from exc
        return text, False, lambda changed: raw[:2] + changed.encode(encoding)
    bom = _UTF8_BOM if raw.startswith(_UTF8_BOM) else b""
    try:
        return raw[len(bom):].decode("utf-8"), True, lambda changed: bom + changed.encode("utf-8")
    except UnicodeDecodeError:
        # An older single-byte encoding. Which one does not matter: Latin-1 gives every byte a character and back,
        # and the names of the sites are plain ASCII.
        return raw.decode("latin-1"), False, lambda changed: changed.encode("latin-1")


def _summary(result: Result) -> str:
    if result.stopped:
        return result.stopped
    if not result.changes:
        return NOTHING_FOUND
    return f"Removed adverts from {len(result.changes)} of {result.total_cues} cues."


class AdRemovalPlugin(PostProcessorPlugin):
    """Removes adverts without a network connection or access to the video."""

    def describe(self) -> dict[str, Any]:
        return {"id": "ad_removal", "formats": list(FORMATS), "supports_preview": True, "dry_run": True}

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors = []
        try:
            _rules(cfg)
        except ValueError as exc:
            errors.append(str(exc))
        return {"valid": not errors, "errors": errors, "contributions": self.contributions(dict(cfg))}

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        offered: dict[str, Any] = {
            "subtitle_actions": [
                {
                    "id": "remove_ads",
                    "label": "Remove ads",
                    "description": "Remove adverts for subtitle sites and betting sites. A backup is kept.",
                    "op": "process",
                    "supports_preview": True,
                    "requires_existing_subtitle": True,
                    "formats": list(FORMATS),
                    "group": "Plugin Tools",
                }
            ]
        }
        if _runs_on_download(cfg):
            offered["events"] = [{"event": event, "priority": EVENT_PRIORITY} for event in EVENTS]
        return offered

    async def test(
        self, config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext | None = None
    ) -> dict[str, Any]:
        verdict = self.validate(config)
        if not verdict["valid"]:
            return {"ok": False, "message": verdict["errors"][0]}
        return {"ok": True, "message": "Your patterns and exceptions are valid."}

    async def process(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        ctx.raise_if_cancelled()
        fmt = str(request.get("format") or "srt").strip().lstrip(".").lower()
        if fmt not in FORMATS:
            raise PluginError(DECLINED, f"Unsupported subtitle format: {fmt}", reason="invalid_input")
        raw = _content(request)
        config = request.get("config")
        if request.get("automatic") is True and not _runs_on_download(config if isinstance(config, Mapping) else {}):
            # Another plugin is saving a download, and the user does not want downloads changed.
            raise PluginError(DECLINED, "Removing adverts from new downloads is switched off.", reason="disabled")
        text, is_utf8, encode = _decode(raw)
        try:
            rules = _rules(config if isinstance(config, Mapping) else {})
        except ValueError as exc:
            raise PluginError(DECLINED, str(exc), reason="invalid_input") from exc
        try:
            with time_limit(MAX_SECONDS):
                result = clean(text, fmt, rules)
        except TimeoutError as exc:
            raise PluginError(DECLINED, TOO_SLOW, reason="invalid_input") from exc
        reply: dict[str, Any] = {
            "format": fmt,
            "summary": _summary(result),
            "warnings": [result.stopped] if result.stopped else [],
            "stats": {
                "total_cues": result.total_cues,
                "dropped_cues": sum(1 for change in result.changes if change.after is None),
                "modified_cues": sum(1 for change in result.changes if change.after is not None),
            },
            "diff": [
                {
                    "index": change.index,
                    "start_ms": change.start_ms,
                    "end_ms": change.end_ms,
                    "before": change.before,
                    "after": change.after or "",
                    "action": "drop" if change.after is None else "replace",
                    "reason": change.reason,
                }
                for change in result.changes
            ],
        }
        if not result.changes and request.get("subtitle_ref"):
            # The host is working on a stored file and would save, and back up, whatever content it gets.
            return reply
        reply["content_b64"] = base64.b64encode(encode(result.text)).decode("ascii")
        if is_utf8:
            reply["content"] = result.text
        return reply

    async def on_event(
        self,
        event: dict[str, Any],
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        if ctx is None or not _runs_on_download(config):
            return {"handled": False, "reason": "disabled"}
        if not set(EVENTS) & {event.get("type"), *(event.get("events") or ())}:
            return {"handled": False, "reason": "ignored_event"}
        payload = event.get("payload") or {}
        target = payload.get("target") or {}
        subtitle = payload.get("subtitle") or {}
        if not target.get("media_type") or not target.get("id") or not subtitle.get("language"):
            return {"handled": False, "reason": "incomplete_payload"}

        reference = {
            "language": subtitle["language"],
            "hi": bool(subtitle.get("hi")),
            "forced": bool(subtitle.get("forced")),
        }
        if payload.get("file_version") is not None:
            reference["file_version"] = payload["file_version"]
        stored = await ctx.host_call(
            HOST_SUBTITLES, {"op": "read", "target": dict(target), "subtitle_ref": reference}, timeout=HOST_CALL_SECONDS
        )
        if str(stored.get("format") or "srt").lower() not in FORMATS:
            return {"handled": False, "reason": "unsupported_format"}
        reply = await self.process({**stored, "config": config, "subtitle_ref": reference}, ctx)
        if not reply["diff"]:
            return {"handled": True, "changed": False, "summary": reply["summary"]}
        await ctx.host_call(
            HOST_SUBTITLES,
            {
                "op": "write",
                "target": dict(target),
                "content_b64": reply["content_b64"],
                "format": reply["format"],
                "language": stored.get("language") or reference["language"],
                "hi": bool(stored.get("hi", reference["hi"])),
                "forced": bool(stored.get("forced", reference["forced"])),
                "expected_file_version": stored.get("file_version") or payload.get("file_version"),
                "create_backup": True,
                "history_note": reply["summary"],
            },
            timeout=HOST_CALL_SECONDS,
        )
        return {"handled": True, "changed": True, "summary": reply["summary"], "stats": reply["stats"]}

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
        message = f"Unknown action: {action}"
        return {"ok": False, "error": message, "message": message}
