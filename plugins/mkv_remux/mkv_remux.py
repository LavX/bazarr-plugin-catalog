"""MKV Remux post-processor plugin (bazarr.post_processor.v1).

Safely embeds sidecar subtitles into their parent MKV container using mkvmerge
(preferred) or ffmpeg with free-space checks, hidden same-directory temp
staging, post-mux stream verification, atomic replacement, and optional sidecar
removal. Addresses LavX/bazarr#853 strictly inside the plugin boundary.
"""

from __future__ import annotations

import base64
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.errors import (
    CANCELLED,
    CONFLICT,
    DECLINED,
    DEPENDENCY_UNAVAILABLE,
    INVALID_CONFIG,
    NOT_FOUND,
    TIMEOUT,
    PluginError,
)
from bazarr_plugin_sdk.post_processor.v1 import PostProcessorPlugin

if "__file__" in globals():
    _BUNDLE_DIR = str(Path(__file__).resolve().parent)
    if _BUNDLE_DIR not in sys.path:
        sys.path.insert(0, _BUNDLE_DIR)

from mkv_engine import (  # noqa: E402
    DEFAULT_MARGIN_MB,
    DEFAULT_MARGIN_PCT,
    DEFAULT_TIMEOUT_SECONDS,
    DUPLICATE_POLICIES,
    ENGINE_CHOICES,
    SUPPORTED_SUBTITLE_FORMATS,
    EngineUnavailableError,
    InsufficientSpaceError,
    RemuxCancelledError,
    RemuxError,
    RemuxOutcome,
    RemuxTimeoutError,
    detect_engines,
    format_bytes,
    probe_tool_version,
    remux_subtitle_into_mkv,
)
from mkv_probe import parse_language_tag

MEDIA_TYPES = frozenset({"episode", "movie", "sports", "source"})
MAX_SUBTITLE_BYTES = 16 * 1024 * 1024
ALLOWED_SIDECAR_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi", ".txt"})

_SAFE_PARAM_OVERRIDES = frozenset({
    "engine_preference",
    "duplicate_policy",
    "mark_as_default",
    "track_title",
    "remove_sidecar",
    "timeout_seconds",
    "min_free_margin_mb",
    "free_margin_percent",
    "return_content",
})

_WHITESPACE_RE = re.compile(r"\s+")


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return bool(value)


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _as_float(value: Any, default: float, low: float, high: float) -> float:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(low, min(high, parsed))


def _split_csv(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip().lower() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip().lower() for item in value if str(item).strip()]
    return []


def _norm_lang_filter(value: Any) -> str:
    iso, _, _ = parse_language_tag(value)
    return "" if iso == "und" else iso


def _parse_lang_and_flags(
    req: Mapping[str, Any],
    sub_ref: Mapping[str, Any] | None,
    subtitle_path: str | None,
) -> tuple[str, bool, bool]:
    raw_lang = str(
        req.get("language")
        or (sub_ref.get("language") if sub_ref else None)
        or ""
    ).strip()

    tag_hi = False
    tag_forced = False
    if ":" in raw_lang:
        parts = [p.strip().lower() for p in raw_lang.split(":")]
        raw_lang = parts[0]
        tag_hi = "hi" in parts[1:] or "sdh" in parts[1:]
        tag_forced = "forced" in parts[1:]

    if "hi" in req:
        hi = _as_bool(req.get("hi"), False)
    elif sub_ref and "hi" in sub_ref:
        hi = _as_bool(sub_ref.get("hi"), False)
    else:
        hi = tag_hi

    if "forced" in req:
        forced = _as_bool(req.get("forced"), False)
    elif sub_ref and "forced" in sub_ref:
        forced = _as_bool(sub_ref.get("forced"), False)
    else:
        forced = tag_forced

    # Fallback inference from sidecar filename tokens (e.g. movie.en.hi.forced.srt).
    if subtitle_path:
        stem_tokens = [tok.lower() for tok in Path(subtitle_path).stem.split(".")]
        if len(stem_tokens) >= 2:
            tail = stem_tokens[-3:]
            if not hi and any(t in ("hi", "sdh", "cc") for t in tail):
                hi = True
            if not forced and "forced" in tail:
                forced = True
            if not raw_lang:
                for tok in reversed(tail):
                    if tok in ("hi", "sdh", "cc", "forced"):
                        continue
                    iso, _, _ = parse_language_tag(tok)
                    if iso != "und":
                        raw_lang = tok
                        break

    return raw_lang or "und", hi, forced


def _decode_inline_subtitle(req: Mapping[str, Any]) -> bytes | None:
    if isinstance(req.get("content_b64"), str):
        try:
            raw = base64.b64decode(req["content_b64"], validate=True)
        except (ValueError, TypeError) as exc:
            raise PluginError(DECLINED, "content_b64 must be valid base64.", reason="invalid_input") from exc
        if len(raw) > MAX_SUBTITLE_BYTES:
            raise PluginError(DECLINED, "Subtitle content exceeds 16 MiB.", reason="invalid_input")
        return raw
    if isinstance(req.get("content"), str):
        raw = req["content"].encode("utf-8")
        if len(raw) > MAX_SUBTITLE_BYTES:
            raise PluginError(DECLINED, "Subtitle content exceeds 16 MiB.", reason="invalid_input")
        return raw
    return None


def _render_track_title(template: str, *, language: str, forced: bool, hi: bool) -> str:
    raw = str(template or "").strip()
    if not raw:
        return ""
    iso, bcp, _ = parse_language_tag(language)
    rendered = (
        raw.replace("{lang_iso}", iso)
        .replace("{lang}", bcp)
        .replace("{forced}", "Forced" if forced else "")
        .replace("{hi}", "SDH" if hi else "")
    )
    rendered = _WHITESPACE_RE.sub(" ", rendered).strip(" -()")
    return rendered[:128]


def _bounded_timeout(ctx: PluginContext | None, requested: float) -> float:
    remaining = getattr(ctx, "remaining_deadline", None) if ctx is not None else None
    if remaining is None:
        return requested
    rem = float(remaining)
    if not math.isfinite(rem) or rem <= 0.0:
        raise PluginError(TIMEOUT, "Operation deadline expired before remux.", reason="timeout")
    return min(requested, rem)


def _is_safe_same_dir_sidecar(subtitle_path: Path, video_path: Path) -> bool:
    """Return True only when ``subtitle_path`` is a distinct regular subtitle file beside ``video_path``."""
    try:
        if subtitle_path.is_symlink() or not subtitle_path.is_file():
            return False
        if subtitle_path.suffix.lower() not in ALLOWED_SIDECAR_EXTENSIONS:
            return False
        sub_real = os.path.realpath(subtitle_path)
        vid_real = os.path.realpath(video_path)
        if sub_real == vid_real:
            return False
        return os.path.dirname(sub_real) == os.path.dirname(vid_real)
    except OSError:
        return False


def _map_remux_error(exc: RemuxError) -> PluginError:
    if isinstance(exc, RemuxCancelledError):
        return PluginError(CANCELLED, str(exc), reason="cancelled")
    if isinstance(exc, RemuxTimeoutError):
        return PluginError(TIMEOUT, str(exc), reason="timeout")
    if isinstance(exc, EngineUnavailableError):
        return PluginError(DEPENDENCY_UNAVAILABLE, str(exc), reason="dependency_unavailable")
    if isinstance(exc, InsufficientSpaceError):
        return PluginError(DECLINED, str(exc), reason="insufficient_disk_space")
    if exc.reason == "not_found":
        return PluginError(NOT_FOUND, str(exc), reason="not_found")
    if exc.reason == "conflict":
        return PluginError(CONFLICT, str(exc), reason="conflict")
    if exc.reason == "invalid_config":
        return PluginError(INVALID_CONFIG, str(exc), reason="invalid_config")
    return PluginError(DECLINED, str(exc), reason=exc.reason)


class MkvRemuxPlugin(PostProcessorPlugin):
    """Post-processor plugin that safely remuxes sidecar subtitles into MKV files."""

    max_in_flight = 1

    def describe(self) -> dict[str, Any]:
        return {
            "id": "mkv_remux",
            "formats": list(SUPPORTED_SUBTITLE_FORMATS),
            "containers": ["mkv"],
            "engines": sorted(ENGINE_CHOICES),
            "duplicate_policies": sorted(DUPLICATE_POLICIES),
            "supports_preview": True,
            "dry_run": True,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors: list[str] = []

        engine = str(cfg.get("engine_preference") or "auto").strip().lower()
        if engine not in ENGINE_CHOICES:
            errors.append(f"engine_preference must be one of: {', '.join(sorted(ENGINE_CHOICES))}.")

        policy = str(cfg.get("duplicate_policy") or "skip").strip().lower()
        if policy not in DUPLICATE_POLICIES:
            errors.append(f"duplicate_policy must be one of: {', '.join(sorted(DUPLICATE_POLICIES))}.")

        timeout = cfg.get("timeout_seconds")
        if timeout is not None and not isinstance(timeout, bool):
            try:
                t_val = int(timeout)
                if t_val < 30 or t_val > 7200:
                    errors.append("timeout_seconds must be between 30 and 7200.")
            except (TypeError, ValueError):
                errors.append("timeout_seconds must be an integer.")
        elif isinstance(timeout, bool):
            errors.append("timeout_seconds must be an integer.")

        margin_mb = cfg.get("min_free_margin_mb")
        if margin_mb is not None and not isinstance(margin_mb, bool):
            try:
                m_val = int(margin_mb)
                if m_val < 16 or m_val > 4096:
                    errors.append("min_free_margin_mb must be between 16 and 4096.")
            except (TypeError, ValueError):
                errors.append("min_free_margin_mb must be an integer.")
        elif isinstance(margin_mb, bool):
            errors.append("min_free_margin_mb must be an integer.")

        margin_pct = cfg.get("free_margin_percent")
        if margin_pct is not None and not isinstance(margin_pct, bool):
            try:
                p_val = float(margin_pct)
                if not math.isfinite(p_val) or p_val < 0.0 or p_val > 50.0:
                    errors.append("free_margin_percent must be between 0 and 50.")
            except (TypeError, ValueError):
                errors.append("free_margin_percent must be a number.")
        elif isinstance(margin_pct, bool):
            errors.append("free_margin_percent must be a number.")

        track_title = cfg.get("track_title")
        if track_title is not None and (not isinstance(track_title, str) or len(track_title) > 128):
            errors.append("track_title must be a string of at most 128 characters.")

        min_score = _as_int(cfg.get("auto_run_min_score"), 0, 0, 100)
        max_score = _as_int(cfg.get("auto_run_max_score"), 100, 0, 100)
        if min_score > max_score:
            errors.append("auto_run_min_score must not exceed auto_run_max_score.")

        for mtype in _split_csv(cfg.get("auto_run_media_types")):
            norm = "episode" if mtype == "series" else mtype
            if norm not in MEDIA_TYPES:
                errors.append(f"auto_run_media_types contains unsupported value '{mtype}'.")

        return {
            "valid": not errors,
            "errors": errors,
            "contributions": self.contributions(dict(cfg), ctx),
        }

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        out: dict[str, Any] = {
            "subtitle_actions": [
                {
                    "id": "remux_mkv",
                    "label": "Remux into MKV",
                    "description": "Embed this subtitle track into its parent MKV container with atomic swap verification.",
                    "op": "process",
                    "supports_preview": True,
                    "requires_existing_subtitle": True,
                    "formats": list(SUPPORTED_SUBTITLE_FORMATS),
                    "group": "Plugin Tools",
                }
            ]
        }
        if _as_bool(cfg.get("auto_run_on_download"), False):
            # Priority 80 runs after content post-processors such as AI Repair (priority 50).
            out["events"] = [
                {"event": "subtitle_downloaded", "priority": 80},
                {"event": "subtitle_upgraded", "priority": 80},
            ]
        return out

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        pref = str(cfg.get("engine_preference") or "auto").strip().lower()
        mkv_cfg = str(cfg.get("mkvmerge_path") or "mkvmerge").strip()
        ff_cfg = str(cfg.get("ffmpeg_path") or "ffmpeg").strip()

        avail = detect_engines(
            engine_preference=pref,
            mkvmerge_path=mkv_cfg,
            ffmpeg_path=ff_cfg,
        )
        mkv_ver = probe_tool_version(avail.mkvmerge_bin, "--version") if avail.mkvmerge_bin else None
        ff_ver = probe_tool_version(avail.ffmpeg_bin, "-version") if avail.ffmpeg_bin else None
        fp_ver = probe_tool_version(avail.ffprobe_bin, "-version") if avail.ffprobe_bin else None

        details = {
            "engine_preference": pref,
            "selected_engine": avail.selected_engine,
            "mkvmerge": {"path": avail.mkvmerge_bin, "version": mkv_ver},
            "ffmpeg": {"path": avail.ffmpeg_bin, "version": ff_ver},
            "ffprobe": {"path": avail.ffprobe_bin, "version": fp_ver},
        }
        if not avail.selected_engine:
            if pref == "mkvmerge":
                msg = f"mkvmerge not found or not executable ({mkv_cfg}). Install mkvtoolnix or switch engine preference to auto or ffmpeg."
            elif pref == "ffmpeg":
                msg = f"ffmpeg and ffprobe are required for ffmpeg mode ({ff_cfg})."
            else:
                msg = "Neither mkvmerge nor ffmpeg/ffprobe was found. Install mkvtoolnix or ffmpeg to remux MKV files."
            return {"ok": False, "message": msg, "details": details}

        selected_ver = mkv_ver if avail.selected_engine == "mkvmerge" else ff_ver
        return {
            "ok": True,
            "message": f"MKV remux ready using {avail.selected_engine} ({selected_ver or 'detected'}).",
            "details": details,
        }

    async def _remove_sidecar_after_remux(
        self,
        *,
        ctx: PluginContext | None,
        target: Mapping[str, Any] | None,
        subtitle_ref: Mapping[str, Any] | None,
        subtitle_path: Path | None,
        video_path: Path,
        warnings: list[str],
    ) -> bool:
        """Delete the sidecar subtitle after verified MKV swap, preferring host.subtitles.v1."""
        if ctx is not None and isinstance(target, Mapping) and target.get("media_type") and target.get("id") and subtitle_ref:
            try:
                res = await ctx.host_call(
                    "host.subtitles.v1",
                    {
                        "op": "delete",
                        "target": dict(target),
                        "subtitle_ref": dict(subtitle_ref),
                        "reindex": False,
                    },
                    timeout=_bounded_timeout(ctx, 30.0),
                    cancellable=True,
                )
                if isinstance(res, Mapping) and res.get("deleted", True):
                    return True
            except PluginError as exc:
                if exc.code == CANCELLED:
                    raise
                if exc.code not in ("unsupported", "not_found"):
                    warnings.append(f"Host sidecar removal failed ({exc.message}); leaving sidecar in place.")
                    return False
                if exc.code == "not_found":
                    return False
            except Exception as exc:
                warnings.append(f"Host sidecar removal failed ({exc}); leaving sidecar in place.")
                return False

        if subtitle_path is not None and _is_safe_same_dir_sidecar(subtitle_path, video_path):
            try:
                subtitle_path.unlink()
                return True
            except OSError as exc:
                warnings.append(f"Could not remove sidecar subtitle {subtitle_path.name}: {exc}")
                return False
        return False

    async def _reindex_target(
        self,
        *,
        ctx: PluginContext | None,
        target: Mapping[str, Any] | None,
        warnings: list[str],
    ) -> bool:
        if ctx is None or not isinstance(target, Mapping) or not target.get("media_type") or not target.get("id"):
            return False
        try:
            await ctx.host_call(
                "host.subtitles.v1",
                {"op": "reindex", "target": dict(target)},
                timeout=_bounded_timeout(ctx, 60.0),
                cancellable=True,
            )
            return True
        except PluginError as exc:
            if exc.code == CANCELLED:
                raise
            if exc.code != "unsupported":
                warnings.append(f"Post-remux reindex reported an error: {exc.message}")
            return False
        except Exception as exc:
            warnings.append(f"Post-remux reindex failed: {exc}")
            return False

    async def process(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        if ctx is not None:
            ctx.raise_if_cancelled()

        req = request if isinstance(request, Mapping) else {}
        raw_cfg = req.get("config") if isinstance(req.get("config"), Mapping) else {}
        raw_params = req.get("params") if isinstance(req.get("params"), Mapping) else {}
        effective = dict(raw_cfg)
        for key, value in raw_params.items():
            if key in _SAFE_PARAM_OVERRIDES:
                effective[key] = value

        mode = str(req.get("mode") or "").strip().lower()
        dry_run = _as_bool(req.get("dry_run"), False)
        engine_pref = str(effective.get("engine_preference") or "auto").strip().lower()
        if engine_pref not in ENGINE_CHOICES:
            raise PluginError(INVALID_CONFIG, f"Unsupported engine_preference: {engine_pref}")
        duplicate_policy = str(effective.get("duplicate_policy") or "skip").strip().lower()
        if duplicate_policy not in DUPLICATE_POLICIES:
            raise PluginError(INVALID_CONFIG, f"Unsupported duplicate_policy: {duplicate_policy}")

        mkvmerge_path = str(effective.get("mkvmerge_path") or "mkvmerge").strip()
        ffmpeg_path = str(effective.get("ffmpeg_path") or "ffmpeg").strip()
        mark_as_default = _as_bool(effective.get("mark_as_default"), False)
        remove_sidecar = _as_bool(effective.get("remove_sidecar"), False)
        timeout_seconds = float(_as_int(effective.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS, 30, 7200))
        timeout_seconds = _bounded_timeout(ctx, timeout_seconds)
        margin_mb = _as_int(effective.get("min_free_margin_mb"), DEFAULT_MARGIN_MB, 16, 4096)
        margin_pct = _as_float(effective.get("free_margin_percent"), DEFAULT_MARGIN_PCT, 0.0, 50.0)

        target_obj = req.get("target") if isinstance(req.get("target"), Mapping) else None
        sub_ref_raw = req.get("subtitle_ref") if isinstance(req.get("subtitle_ref"), Mapping) else None
        raw_video_path = str(req.get("video_path") or "").strip()
        raw_subtitle_path = str(req.get("subtitle_path") or "").strip()

        fmt = str(req.get("format") or "").strip().lstrip(".").lower()
        if not fmt and raw_subtitle_path:
            fmt = Path(raw_subtitle_path).suffix.lstrip(".").lower()
        fmt = fmt or "srt"
        if fmt not in SUPPORTED_SUBTITLE_FORMATS:
            raise PluginError(DECLINED, f"Unsupported subtitle format for MKV remux: {fmt}", reason="invalid_input")

        language, hi, forced = _parse_lang_and_flags(req, sub_ref_raw, raw_subtitle_path or None)
        track_title = _render_track_title(
            str(effective.get("track_title") or ""),
            language=language,
            forced=forced,
            hi=hi,
        )

        inline_bytes = _decode_inline_subtitle(req)
        # In manual/event mode omit content_b64 so host run_queued_plugin_job does not rewrite/recreate the sidecar.
        # In workflow pipeline mode (no mode="manual"/"event") pass content_b64 through so downstream steps succeed.
        if "return_content" in effective:
            include_content = _as_bool(effective.get("return_content"), False)
        else:
            include_content = (mode not in ("manual", "event")) and (inline_bytes is not None)

        def _passthrough() -> dict[str, Any]:
            if include_content and inline_bytes is not None:
                return {
                    "content_b64": base64.b64encode(inline_bytes).decode("ascii"),
                    "format": fmt,
                }
            return {}

        if not raw_video_path:
            if dry_run:
                avail = detect_engines(
                    engine_preference=engine_pref,
                    mkvmerge_path=mkvmerge_path,
                    ffmpeg_path=ffmpeg_path,
                )
                iso, bcp, _ = parse_language_tag(language)
                summary = (
                    f"Preview: ready to remux {iso} ({fmt}) subtitle "
                    f"(engine={avail.selected_engine or 'unavailable'}, duplicate_policy={duplicate_policy}, "
                    f"remove_sidecar={remove_sidecar}, forced={forced}, hi={hi}, default={mark_as_default}). "
                    "Target video path is resolved when the action runs."
                )
                return {
                    **_passthrough(),
                    "status": "dry_run",
                    "dry_run": True,
                    "engine": avail.selected_engine,
                    "summary": summary,
                    "warnings": [] if avail.selected_engine else ["No remux engine (mkvmerge or ffmpeg/ffprobe) detected."],
                    "stats": {
                        "language_iso": iso,
                        "language_bcp47": bcp,
                        "forced": forced,
                        "hearing_impaired": hi,
                        "default_track": mark_as_default,
                        "track_title": track_title,
                        "duplicate_policy": duplicate_policy,
                        "remove_sidecar": remove_sidecar,
                    },
                }
            raise PluginError(
                DECLINED,
                "video_path is required to remux a subtitle into an MKV container. "
                "Ensure Bazarr+ is running a host version that supports the media_write permission.",
                reason="missing_video_path",
            )

        video_path = Path(raw_video_path)
        on_disk_sub = Path(raw_subtitle_path) if raw_subtitle_path else None
        # Prefer staged inline bytes when invoked in a workflow pipeline (so synced/repaired bytes
        # are muxed even if the sidecar on disk has not been written yet).
        use_inline_stage = inline_bytes is not None and (
            on_disk_sub is None or not on_disk_sub.is_file() or mode not in ("manual", "event")
        )

        cancel_check = (lambda: bool(getattr(ctx, "is_cancelled", False))) if ctx is not None else None
        temp_base = str(ctx.temp_dir) if (ctx is not None and getattr(ctx, "temp_dir", None)) else None

        if use_inline_stage:
            assert inline_bytes is not None
            with tempfile.TemporaryDirectory(prefix="mkv_remux_sub_", dir=temp_base) as sub_stage:
                staged_sub = Path(sub_stage) / f"subtitle.{fmt}"
                staged_sub.write_bytes(inline_bytes)
                outcome = self._execute_remux(
                    video_path=video_path,
                    subtitle_path=staged_sub,
                    subtitle_format=fmt,
                    language=language,
                    forced=forced,
                    hearing_impaired=hi,
                    default_track=mark_as_default,
                    track_title=track_title,
                    duplicate_policy=duplicate_policy,
                    engine_preference=engine_pref,
                    mkvmerge_path=mkvmerge_path,
                    ffmpeg_path=ffmpeg_path,
                    timeout_seconds=timeout_seconds,
                    margin_mb=margin_mb,
                    margin_pct=margin_pct,
                    dry_run=dry_run,
                    cancel_check=cancel_check,
                )
        else:
            if on_disk_sub is None or not on_disk_sub.is_file():
                raise PluginError(
                    NOT_FOUND,
                    "No sidecar subtitle file or inline subtitle payload was provided.",
                    reason="not_found",
                )
            outcome = self._execute_remux(
                video_path=video_path,
                subtitle_path=on_disk_sub,
                subtitle_format=fmt,
                language=language,
                forced=forced,
                hearing_impaired=hi,
                default_track=mark_as_default,
                track_title=track_title,
                duplicate_policy=duplicate_policy,
                engine_preference=engine_pref,
                mkvmerge_path=mkvmerge_path,
                ffmpeg_path=ffmpeg_path,
                timeout_seconds=timeout_seconds,
                margin_mb=margin_mb,
                margin_pct=margin_pct,
                dry_run=dry_run,
                cancel_check=cancel_check,
            )

        warnings = list(outcome.warnings)
        sidecar_removed = False
        reindexed = False

        if not dry_run and outcome.status in ("remuxed", "replaced"):
            if remove_sidecar:
                del_ref = dict(sub_ref_raw) if sub_ref_raw else {
                    "language": language,
                    "hi": hi,
                    "forced": forced,
                }
                sidecar_removed = await self._remove_sidecar_after_remux(
                    ctx=ctx,
                    target=target_obj,
                    subtitle_ref=del_ref,
                    subtitle_path=on_disk_sub,
                    video_path=video_path,
                    warnings=warnings,
                )
            reindexed = await self._reindex_target(ctx=ctx, target=target_obj, warnings=warnings)

        summary = outcome.summary
        if sidecar_removed:
            summary = f"{summary} Removed sidecar subtitle."

        return {
            **_passthrough(),
            "status": outcome.status,
            "skipped": outcome.status == "skipped",
            "reason": outcome.action if outcome.status == "skipped" else None,
            "action": outcome.action,
            "engine": outcome.engine,
            "dry_run": dry_run,
            "sidecar_removed": sidecar_removed,
            "reindexed": reindexed,
            "summary": summary,
            "warnings": warnings,
            "stats": {
                "engine": outcome.engine,
                "action": outcome.action,
                "original_subtitle_count": outcome.original_subtitle_count,
                "final_subtitle_count": outcome.final_subtitle_count,
                "replaced_track_ids": list(outcome.replaced_track_ids),
                "language_iso": outcome.language_iso,
                "language_bcp47": outcome.language_bcp47,
                "forced": outcome.forced,
                "hearing_impaired": outcome.hearing_impaired,
                "default_track": outcome.default_track,
                "track_title": outcome.track_title,
                "free_bytes": outcome.free_bytes,
                "required_bytes": outcome.required_bytes,
                "free_human": format_bytes(outcome.free_bytes) if outcome.free_bytes else "",
                "required_human": format_bytes(outcome.required_bytes) if outcome.required_bytes else "",
                "mode_preserved": outcome.mode_preserved,
                "sidecar_removed": sidecar_removed,
                "reindexed": reindexed,
            },
        }

    def _execute_remux(self, **kwargs: Any) -> RemuxOutcome:
        try:
            return remux_subtitle_into_mkv(**kwargs)
        except RemuxError as exc:
            raise _map_remux_error(exc) from exc

    async def on_event(
        self,
        event: dict[str, Any],
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        if not _as_bool(cfg.get("auto_run_on_download"), False):
            return {"handled": False, "reason": "disabled"}
        if ctx is None:
            return {"handled": False, "reason": "no_context"}

        ev = event if isinstance(event, Mapping) else {}
        ev_type = str(ev.get("type") or "")
        ev_list = ev.get("events") if isinstance(ev.get("events"), list) else ([ev_type] if ev_type else [])
        if not ({"subtitle_downloaded", "subtitle_upgraded"} & set(ev_list)):
            return {"handled": False, "reason": "ignored_event"}

        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        target = payload.get("target") if isinstance(payload.get("target"), Mapping) else {}
        sub = payload.get("subtitle") if isinstance(payload.get("subtitle"), Mapping) else {}
        traits = payload.get("provider_traits") if isinstance(payload.get("provider_traits"), Mapping) else {}

        if _as_bool(cfg.get("auto_run_skip_generated"), False) and (
            traits.get("generated_subtitle") or traits.get("skip_auto_translate")
        ):
            return {"handled": False, "reason": "generated_subtitle"}
        if _as_bool(cfg.get("auto_run_skip_manual"), False) and payload.get("is_manual"):
            return {"handled": False, "reason": "manual_download"}
        if _as_bool(cfg.get("auto_run_skip_upgrade"), False) and (
            payload.get("is_upgrade") or "subtitle_upgraded" in ev_list
        ):
            return {"handled": False, "reason": "upgrade"}

        sub_lang = str(sub.get("language") or "").strip()
        allowed_langs = {_norm_lang_filter(code) for code in _split_csv(cfg.get("auto_run_languages"))}
        allowed_langs.discard("")
        if allowed_langs and _norm_lang_filter(sub_lang) not in allowed_langs:
            return {"handled": False, "reason": "language_filtered"}

        media_type = str(target.get("media_type") or "").strip().lower()
        if media_type == "series":
            media_type = "episode"
        allowed_media = {
            "episode" if m == "series" else m for m in _split_csv(cfg.get("auto_run_media_types"))
        }
        if allowed_media and media_type not in allowed_media:
            return {"handled": False, "reason": "media_type_filtered"}

        score = payload.get("percent_score")
        if score is not None and not isinstance(score, bool):
            try:
                score_val = float(score)
            except (TypeError, ValueError):
                score_val = None
            if score_val is not None:
                min_score = _as_int(cfg.get("auto_run_min_score"), 0, 0, 100)
                max_score = _as_int(cfg.get("auto_run_max_score"), 100, 0, 100)
                if score_val < min_score or score_val > max_score:
                    return {"handled": False, "reason": "score_filtered"}

        video_path = str(payload.get("video_path") or "").strip()
        subtitle_path = str(payload.get("subtitle_path") or "").strip()
        if not video_path:
            return {"handled": False, "reason": "missing_video_path"}

        sub_ref: dict[str, Any] = {
            "language": sub_lang,
            "hi": _as_bool(sub.get("hi"), False),
            "forced": _as_bool(sub.get("forced"), False),
        }
        if payload.get("file_version") is not None:
            sub_ref["file_version"] = payload["file_version"]

        process_req: dict[str, Any] = {
            "mode": "event",
            "video_path": video_path,
            "subtitle_path": subtitle_path,
            "target": dict(target),
            "subtitle_ref": sub_ref,
            "language": sub_lang,
            "hi": sub_ref["hi"],
            "forced": sub_ref["forced"],
            "config": dict(cfg),
            "dry_run": False,
        }
        if not subtitle_path and target.get("media_type") and target.get("id") and sub_lang:
            read_res = await ctx.host_call(
                "host.subtitles.v1",
                {"op": "read", "target": dict(target), "subtitle_ref": sub_ref},
                timeout=_bounded_timeout(ctx, 60.0),
                cancellable=True,
            )
            if isinstance(read_res, Mapping):
                if isinstance(read_res.get("content_b64"), str):
                    process_req["content_b64"] = read_res["content_b64"]
                elif isinstance(read_res.get("content"), str):
                    process_req["content"] = read_res["content"]
                if read_res.get("format"):
                    process_req["format"] = read_res["format"]

        result = await self.process(process_req, ctx)
        return {
            "handled": True,
            "changed": result.get("status") in ("remuxed", "replaced"),
            "status": result.get("status"),
            "summary": result.get("summary"),
            "stats": result.get("stats"),
            "warnings": result.get("warnings", []),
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
        if action == "test_tools":
            return await self.test(config, secrets, ctx)
        return {
            "ok": False,
            "error": f"Unknown action: {action}",
            "message": f"Unknown action: {action}",
        }
