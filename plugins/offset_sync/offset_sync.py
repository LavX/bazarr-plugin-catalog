"""Offset & FPS Sync: pure-Python subtitle timing shift and framerate stretch engine."""

from __future__ import annotations

import base64
import binascii
import math
import re
from collections.abc import Mapping
from typing import Any

from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.sync_engine.v1 import SyncEnginePlugin

FORMATS = ("srt", "vtt")
_SRT_TS_RE = re.compile(
    r"(?P<sh>\d{2}):(?P<sm>\d{2}):(?P<ss>\d{2}),(?P<sms>\d{3})"
    r"\s*-->\s*"
    r"(?P<eh>\d{2}):(?P<em>\d{2}):(?P<es>\d{2}),(?P<ems>\d{3})"
)
_VTT_TS_RE = re.compile(
    r"(?:(?P<sh>\d{2}):)?(?P<sm>\d{2}):(?P<ss>\d{2})\.(?P<sms>\d{3})"
    r"\s*-->\s*"
    r"(?:(?P<eh>\d{2}):)?(?P<em>\d{2}):(?P<es>\d{2})\.(?P<ems>\d{3})"
)


def _to_ms(h: str | None, m: str, s: str, ms: str) -> int:
    return ((int(h or 0) * 3600) + (int(m) * 60) + int(s)) * 1000 + int(ms)


def _format_ms(total_ms: int, sep: str) -> str:
    clamped = max(0, int(round(total_ms)))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{sep}{millis:03d}"


def shift_subtitle_text(
    text: str,
    *,
    fmt: str = "srt",
    offset_ms: float = 0.0,
    fps_ratio: float = 1.0,
) -> tuple[str, int]:
    """Apply ``t' = t * fps_ratio + offset_ms`` to every cue timestamp."""
    normalized_fmt = fmt.lower().lstrip(".")
    pattern = _VTT_TS_RE if normalized_fmt == "vtt" else _SRT_TS_RE
    sep = "." if normalized_fmt == "vtt" else ","
    cue_count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal cue_count
        cue_count += 1
        start = _to_ms(match["sh"], match["sm"], match["ss"], match["sms"])
        end = _to_ms(match["eh"], match["em"], match["es"], match["ems"])
        new_start = max(0, int(round(start * fps_ratio + offset_ms)))
        new_end = max(new_start + 1, int(round(end * fps_ratio + offset_ms)))
        return f"{_format_ms(new_start, sep)} --> {_format_ms(new_end, sep)}"

    return pattern.sub(_replace, text), cue_count


def _parse_fps(value: Any, fallback: float) -> float:
    if value in (None, ""):
        return fallback
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise PluginError(INVALID_CONFIG, f"Invalid framerate value: {value!r}") from exc
    if not math.isfinite(parsed) or parsed <= 0 or parsed > 240:
        raise PluginError(INVALID_CONFIG, f"Framerate out of range: {parsed}")
    return parsed


def _parse_offset_ms(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise PluginError(INVALID_CONFIG, f"Invalid offset_ms value: {value!r}") from exc
    if not math.isfinite(parsed) or abs(parsed) > 3_600_000:
        raise PluginError(INVALID_CONFIG, "offset_ms must be a finite number within +/- 3600000 ms.")
    return parsed


class OffsetSyncPlugin(SyncEnginePlugin):
    """Deterministic subtitle offset and framerate alignment sync engine."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "offset_sync",
            "formats": list(FORMATS),
            "modes": ["offset", "fps_stretch"],
            "supports_dry_run": True,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors: list[str] = []
        for key in ("default_offset_ms",):
            raw = cfg.get(key, 0)
            try:
                _parse_offset_ms(raw)
            except PluginError as exc:
                errors.append(str(exc))
        for key in ("source_fps", "target_fps"):
            raw = cfg.get(key)
            if raw not in (None, ""):
                try:
                    _parse_fps(raw, 23.976)
                except PluginError as exc:
                    errors.append(str(exc))
        return {"valid": not errors, "errors": errors, "contributions": {}}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        checked = self.validate(config, ctx)
        if not checked["valid"]:
            return {"ok": False, "message": "; ".join(checked["errors"])}
        return {"ok": True, "message": "Offset & FPS Sync engine is ready."}

    async def sync(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        cfg = request.get("config") if isinstance(request.get("config"), Mapping) else {}
        fmt = str(request.get("format") or "srt").lower().lstrip(".")
        if fmt not in FORMATS:
            raise PluginError(INVALID_CONFIG, f"Unsupported subtitle format: {fmt}")

        if isinstance(request.get("content_b64"), str):
            try:
                raw_text = base64.b64decode(request["content_b64"], validate=True).decode("utf-8", errors="replace")
            except (ValueError, binascii.Error) as exc:
                raise PluginError(INVALID_CONFIG, f"content_b64 must be valid base64: {exc}") from exc
        else:
            raw_text = str(request.get("content") or "")

        offset_ms = _parse_offset_ms(request.get("offset_ms", cfg.get("default_offset_ms", 0.0)))
        source_fps = _parse_fps(request.get("source_fps", cfg.get("source_fps")), 23.976)
        target_fps = _parse_fps(request.get("target_fps", cfg.get("target_fps")), source_fps)
        fps_ratio = source_fps / target_fps if target_fps else 1.0

        aligned, cue_count = shift_subtitle_text(
            raw_text,
            fmt=fmt,
            offset_ms=offset_ms,
            fps_ratio=fps_ratio,
        )
        return {
            "content": aligned,
            "format": fmt,
            "offset_ms": offset_ms,
            "fps_ratio": round(fps_ratio, 6),
            "cues_adjusted": cue_count,
            "warnings": [] if cue_count else ["No timestamped cues matched the declared format."],
        }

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
