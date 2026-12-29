"""Safe MKV remuxing engine supporting mkvmerge and ffmpeg with atomic swap verification."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

if "__file__" in globals():
    _BUNDLE_DIR = str(Path(__file__).resolve().parent)
    if _BUNDLE_DIR not in sys.path:
        sys.path.insert(0, _BUNDLE_DIR)

from mkv_probe import (  # noqa: E402
    ContainerProbe,
    StreamInfo,
    VerificationError,
    find_matching_subtitle_tracks,
    parse_ffprobe_probe,
    parse_language_tag,
    parse_mkvmerge_probe,
    verify_remuxed_container,
)

MKV_EXTENSIONS = frozenset({".mkv"})
SUPPORTED_SUBTITLE_FORMATS = ("srt", "ass", "ssa", "vtt")
DUPLICATE_POLICIES = frozenset({"skip", "replace", "append"})
ENGINE_CHOICES = frozenset({"auto", "mkvmerge", "ffmpeg"})

DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_MARGIN_MB = 64
DEFAULT_MARGIN_PCT = 5.0

_FFMPEG_SUB_CODECS: dict[str, str] = {
    "srt": "subrip",
    "ass": "ass",
    "ssa": "ass",
    "vtt": "webvtt",
}

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")


class RemuxError(RuntimeError):
    """Base error for remuxing failures."""

    def __init__(self, message: str, *, reason: str = "remux_failed") -> None:
        super().__init__(message)
        self.reason = reason


class InsufficientSpaceError(RemuxError):
    """Raised when the target directory does not have enough free disk space."""

    def __init__(self, message: str, *, free_bytes: int, required_bytes: int) -> None:
        super().__init__(message, reason="insufficient_disk_space")
        self.free_bytes = free_bytes
        self.required_bytes = required_bytes


class EngineUnavailableError(RemuxError):
    """Raised when neither mkvmerge nor ffmpeg/ffprobe is available."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="dependency_unavailable")


class RemuxTimeoutError(RemuxError):
    """Raised when a remux or probe subprocess exceeds its timeout."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="timeout")


class RemuxCancelledError(RemuxError):
    """Raised when a remux operation is cancelled by the caller."""

    def __init__(self, message: str = "MKV remux operation was cancelled.") -> None:
        super().__init__(message, reason="cancelled")


@dataclass(frozen=True)
class EngineAvailability:
    mkvmerge_bin: str | None
    ffmpeg_bin: str | None
    ffprobe_bin: str | None
    selected_engine: str | None
    probe_engine: str | None


@dataclass(frozen=True)
class DiskSpaceCheck:
    free_bytes: int
    required_bytes: int
    video_bytes: int
    subtitle_bytes: int
    margin_bytes: int
    sufficient: bool


@dataclass(frozen=True)
class RemuxOutcome:
    status: str  # "remuxed", "replaced", "skipped", "dry_run"
    engine: str | None
    action: str  # "append", "replace", "skip_duplicate", "skip_non_mkv", "dry_run"
    video_path: str
    subtitle_path: str | None
    original_subtitle_count: int = 0
    final_subtitle_count: int = 0
    replaced_track_ids: tuple[int, ...] = ()
    language_iso: str = "und"
    language_bcp47: str = "und"
    forced: bool = False
    hearing_impaired: bool = False
    default_track: bool = False
    track_title: str = ""
    free_bytes: int = 0
    required_bytes: int = 0
    mode_preserved: bool | None = None
    warnings: list[str] = field(default_factory=list)
    summary: str = ""


def is_mkv_file(path: Path) -> bool:
    return path.suffix.lower() in MKV_EXTENSIONS


def resolve_binary(configured: str | None, fallback_names: Sequence[str]) -> str | None:
    """Resolve an executable from an explicit path or PATH lookup."""
    cand = str(configured or "").strip()
    if cand:
        if os.path.sep in cand or (os.altsep and os.altsep in cand):
            p = Path(cand)
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
            return None
        found = shutil.which(cand)
        if found:
            return found
        return None
    for name in fallback_names:
        found = shutil.which(name)
        if found:
            return found
    return None


def resolve_ffprobe_for_ffmpeg(ffmpeg_bin: str | None, configured_ffprobe: str | None = None) -> str | None:
    """Resolve ffprobe from explicit config, sibling of ffmpeg, or PATH."""
    if configured_ffprobe:
        return resolve_binary(configured_ffprobe, ())
    if ffmpeg_bin:
        ff_path = Path(ffmpeg_bin)
        for sibling_name in ("ffprobe", "ffprobe.exe"):
            sib = ff_path.with_name(sibling_name)
            if sib.is_file() and os.access(sib, os.X_OK):
                return str(sib)
    return resolve_binary(None, ("ffprobe", "ffprobe.exe"))


def detect_engines(
    *,
    engine_preference: str = "auto",
    mkvmerge_path: str | None = None,
    ffmpeg_path: str | None = None,
) -> EngineAvailability:
    pref = str(engine_preference or "auto").strip().lower()
    mkv_bin = resolve_binary(mkvmerge_path, ("mkvmerge", "mkvmerge.exe"))
    ff_bin = resolve_binary(ffmpeg_path, ("ffmpeg", "ffmpeg.exe"))
    fp_bin = resolve_ffprobe_for_ffmpeg(ff_bin)

    selected: str | None = None
    probe_eng: str | None = None
    if pref == "mkvmerge":
        if mkv_bin:
            selected = "mkvmerge"
            probe_eng = "mkvmerge"
    elif pref == "ffmpeg":
        if ff_bin and fp_bin:
            selected = "ffmpeg"
            probe_eng = "ffprobe"
    else:
        if mkv_bin:
            selected = "mkvmerge"
            probe_eng = "mkvmerge"
        elif ff_bin and fp_bin:
            selected = "ffmpeg"
            probe_eng = "ffprobe"

    return EngineAvailability(
        mkvmerge_bin=mkv_bin,
        ffmpeg_bin=ff_bin,
        ffprobe_bin=fp_bin,
        selected_engine=selected,
        probe_engine=probe_eng,
    )


def run_subprocess_cancellable(
    argv: Sequence[str],
    *,
    timeout: float,
    cancel_check: Callable[[], bool] | None = None,
    poll_interval: float = 0.2,
) -> tuple[int, str, str]:
    """Execute ``argv`` without a shell, honoring timeout and cooperative cancellation."""
    if cancel_check and cancel_check():
        raise RemuxCancelledError()

    deadline = time.monotonic() + max(1.0, float(timeout))
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise RemuxError(f"Failed to launch {argv[0]}: {exc}", reason="exec_failed") from exc

    try:
        while True:
            if cancel_check and cancel_check():
                _terminate_process(proc)
                raise RemuxCancelledError()
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                _terminate_process(proc)
                raise RemuxTimeoutError(f"Command {Path(argv[0]).name} timed out after {int(timeout)}s.")
            try:
                out_bytes, err_bytes = proc.communicate(timeout=min(poll_interval, remaining))
                return (
                    int(proc.returncode or 0),
                    out_bytes.decode("utf-8", errors="replace"),
                    err_bytes.decode("utf-8", errors="replace"),
                )
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            _terminate_process(proc)
        raise


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.communicate(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=3.0)
        except Exception:
            pass
    except Exception:
        pass


def probe_tool_version(binary: str, version_arg: str = "--version", timeout: float = 10.0) -> str | None:
    try:
        rc, out, err = run_subprocess_cancellable([binary, version_arg], timeout=timeout)
    except RemuxError:
        return None
    if rc != 0:
        return None
    first_line = (out or err).strip().splitlines()
    return first_line[0].strip() if first_line else "available"


def probe_container(
    path: Path,
    *,
    probe_engine: str,
    mkvmerge_bin: str | None = None,
    ffprobe_bin: str | None = None,
    timeout: float = 60.0,
    cancel_check: Callable[[], bool] | None = None,
) -> ContainerProbe:
    """Inspect ``path`` using ``mkvmerge -J`` or ``ffprobe``."""
    try:
        size_bytes = path.stat().st_size
    except OSError as exc:
        raise RemuxError(f"Cannot stat media file {path.name}: {exc}", reason="io_error") from exc

    if probe_engine == "mkvmerge":
        if not mkvmerge_bin:
            raise EngineUnavailableError("mkvmerge binary is not available for probing.")
        rc, stdout, stderr = run_subprocess_cancellable(
            [mkvmerge_bin, "-J", str(path)],
            timeout=timeout,
            cancel_check=cancel_check,
        )
        if rc not in (0, 1):
            detail = (stderr or stdout).strip()[:400]
            raise RemuxError(f"mkvmerge probe failed (exit {rc}): {detail}", reason="probe_failed")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RemuxError(f"mkvmerge returned invalid JSON: {exc}", reason="probe_failed") from exc
        if not isinstance(payload, Mapping):
            raise RemuxError("mkvmerge probe returned a non-object JSON payload.", reason="probe_failed")
        return parse_mkvmerge_probe(payload, size_bytes)

    if probe_engine == "ffprobe":
        if not ffprobe_bin:
            raise EngineUnavailableError("ffprobe binary is not available for probing.")
        rc, stdout, stderr = run_subprocess_cancellable(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            timeout=timeout,
            cancel_check=cancel_check,
        )
        if rc != 0:
            detail = (stderr or stdout).strip()[:400]
            raise RemuxError(f"ffprobe failed (exit {rc}): {detail}", reason="probe_failed")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RemuxError(f"ffprobe returned invalid JSON: {exc}", reason="probe_failed") from exc
        if not isinstance(payload, Mapping):
            raise RemuxError("ffprobe returned a non-object JSON payload.", reason="probe_failed")
        return parse_ffprobe_probe(payload, size_bytes)

    raise EngineUnavailableError(f"Unsupported probe engine: {probe_engine}")


def required_free_bytes(
    video_bytes: int,
    subtitle_bytes: int,
    *,
    margin_mb: int = DEFAULT_MARGIN_MB,
    margin_pct: float = DEFAULT_MARGIN_PCT,
) -> tuple[int, int]:
    """Return ``(total_required_bytes, margin_bytes)``."""
    v_size = max(0, int(video_bytes))
    s_size = max(0, int(subtitle_bytes))
    min_margin = max(0, int(margin_mb)) * 1024 * 1024
    pct_margin = int(v_size * max(0.0, float(margin_pct)) / 100.0)
    margin = max(min_margin, pct_margin)
    return v_size + s_size + margin, margin


def check_disk_space(
    target_dir: Path,
    video_bytes: int,
    subtitle_bytes: int,
    *,
    margin_mb: int = DEFAULT_MARGIN_MB,
    margin_pct: float = DEFAULT_MARGIN_PCT,
    disk_usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> DiskSpaceCheck:
    """Verify ``target_dir`` has enough free space for a full staged MKV copy plus margin."""
    try:
        usage = disk_usage_fn(target_dir)
        free_bytes = int(usage.free)
    except OSError as exc:
        raise RemuxError(f"Unable to check free disk space for {target_dir}: {exc}", reason="io_error") from exc
    req_bytes, margin = required_free_bytes(
        video_bytes,
        subtitle_bytes,
        margin_mb=margin_mb,
        margin_pct=margin_pct,
    )
    return DiskSpaceCheck(
        free_bytes=free_bytes,
        required_bytes=req_bytes,
        video_bytes=max(0, int(video_bytes)),
        subtitle_bytes=max(0, int(subtitle_bytes)),
        margin_bytes=margin,
        sufficient=(free_bytes >= req_bytes),
    )


def format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TiB"


def build_temp_mkv_path(video_path: Path) -> Path:
    """Build a hidden staging filename inside ``video_path.parent`` under NAME_MAX."""
    raw_stem = video_path.stem or "video"
    safe_stem = _SAFE_STEM_RE.sub("_", raw_stem).strip(".") or "video"
    suffix = f".bazarr-remux-{uuid.uuid4().hex[:12]}.mkv"
    # Keep total UTF-8 byte length <= 240 bytes (NAME_MAX is 255 on Linux/macOS).
    max_stem_bytes = max(8, 240 - len(suffix.encode("utf-8")) - 1)
    encoded = safe_stem.encode("utf-8")
    if len(encoded) > max_stem_bytes:
        safe_stem = encoded[:max_stem_bytes].decode("utf-8", errors="ignore").rstrip(".") or "video"
    return video_path.parent / f".{safe_stem}{suffix}"


def preserve_mode_best_effort(orig_stat: os.stat_result, dst_path: Path) -> bool:
    """Copy permission bits from ``orig_stat`` onto ``dst_path``, tolerating restricted mounts."""
    try:
        os.chmod(dst_path, stat.S_IMODE(orig_stat.st_mode))
        return True
    except OSError:
        return False


def _fsync_file_best_effort(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _fsync_dir_best_effort(directory: Path) -> None:
    o_dir = getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, os.O_RDONLY | o_dir)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_replace_mkv(tmp_path: Path, video_path: Path, orig_stat: os.stat_result) -> bool:
    """Preserve mode best-effort, fsync staged file, and atomically replace ``video_path``."""
    mode_preserved = preserve_mode_best_effort(orig_stat, tmp_path)
    _fsync_file_best_effort(tmp_path)
    os.replace(tmp_path, video_path)
    _fsync_dir_best_effort(video_path.parent)
    return mode_preserved


def _unlink_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def build_mkvmerge_command(
    *,
    mkvmerge_bin: str,
    video_path: Path,
    subtitle_path: Path,
    output_path: Path,
    language_tag: str,
    forced: bool,
    hearing_impaired: bool,
    default_track: bool,
    track_title: str = "",
    replace_tracks: Sequence[StreamInfo] = (),
    total_existing_sub_tracks: int = 0,
    include_hi_flag: bool = True,
) -> list[str]:
    """Construct the ``mkvmerge`` command line."""
    cmd: list[str] = [mkvmerge_bin, "-o", str(output_path)]
    if replace_tracks:
        if total_existing_sub_tracks > 0 and len(replace_tracks) >= total_existing_sub_tracks:
            cmd.append("--no-subtitles")
        else:
            ids = ",".join(
                str(t.track_id if t.track_id is not None else t.index) for t in replace_tracks
            )
            cmd.extend(["--subtitle-tracks", f"!{ids}"])
    cmd.append(str(video_path))

    cmd.extend(["--language", f"0:{language_tag}"])
    cmd.extend(["--default-track", f"0:{'yes' if default_track else 'no'}"])
    cmd.extend(["--forced-track", f"0:{'yes' if forced else 'no'}"])
    if include_hi_flag:
        cmd.extend(["--hearing-impaired-flag", f"0:{'yes' if hearing_impaired else 'no'}"])
    cleaned_title = track_title.strip()
    if cleaned_title:
        cmd.extend(["--track-name", f"0:{cleaned_title}"])
    cmd.append(str(subtitle_path))
    return cmd


def build_ffmpeg_command(
    *,
    ffmpeg_bin: str,
    video_path: Path,
    subtitle_path: Path,
    subtitle_format: str,
    output_path: Path,
    language_iso: str,
    forced: bool,
    hearing_impaired: bool,
    default_track: bool,
    track_title: str = "",
    replace_tracks: Sequence[StreamInfo] = (),
    total_existing_sub_tracks: int = 0,
) -> list[str]:
    """Construct the ``ffmpeg`` Matroska remux command line without re-encoding video/audio."""
    fmt = subtitle_format.strip().lstrip(".").lower()
    sub_codec = _FFMPEG_SUB_CODECS.get(fmt, "subrip")
    kept_existing_subs = max(0, total_existing_sub_tracks - len(replace_tracks))
    new_sub_idx = kept_existing_subs

    cmd: list[str] = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-i",
        str(subtitle_path),
        "-map",
        "0",
    ]
    for track in replace_tracks:
        cmd.extend(["-map", f"-0:s:{track.relative_index}"])
    cmd.extend([
        "-map",
        "1:0",
        "-c",
        "copy",
        f"-c:s:{new_sub_idx}",
        sub_codec,
        f"-metadata:s:s:{new_sub_idx}",
        f"language={language_iso}",
    ])
    cleaned_title = track_title.strip()
    if cleaned_title:
        cmd.extend([f"-metadata:s:s:{new_sub_idx}", f"title={cleaned_title}"])

    disp_parts: list[str] = []
    if default_track:
        disp_parts.append("default")
    if forced:
        disp_parts.append("forced")
    if hearing_impaired:
        disp_parts.append("hearing_impaired")
    disposition_val = "+".join(disp_parts) if disp_parts else "0"
    cmd.extend([f"-disposition:s:{new_sub_idx}", disposition_val])
    cmd.extend(["-f", "matroska", str(output_path)])
    return cmd


def remux_subtitle_into_mkv(
    *,
    video_path: Path,
    subtitle_path: Path,
    subtitle_format: str,
    language: str,
    forced: bool = False,
    hearing_impaired: bool = False,
    default_track: bool = False,
    track_title: str = "",
    duplicate_policy: str = "skip",
    engine_preference: str = "auto",
    mkvmerge_path: str | None = None,
    ffmpeg_path: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    margin_mb: int = DEFAULT_MARGIN_MB,
    margin_pct: float = DEFAULT_MARGIN_PCT,
    dry_run: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    disk_usage_fn: Callable[[Any], Any] = shutil.disk_usage,
    post_stage_hook: Callable[[Path], None] | None = None,
) -> RemuxOutcome:
    """Safely remux ``subtitle_path`` into ``video_path`` with full staging and verification.

    Non-MKV containers are skipped cleanly without modifying disk state.
    Any failure, timeout, verification mismatch, or cancellation removes the
    hidden temp MKV and leaves ``video_path`` untouched.
    """
    policy = str(duplicate_policy or "skip").strip().lower()
    if policy not in DUPLICATE_POLICIES:
        raise RemuxError(f"Unsupported duplicate policy: {policy}", reason="invalid_config")

    iso_lang, bcp_lang, _ = parse_language_tag(language)
    if not video_path.exists():
        raise RemuxError(f"Video file does not exist: {video_path.name}", reason="not_found")
    if video_path.is_symlink():
        raise RemuxError(
            f"Refusing to remux symlinked video path: {video_path.name}",
            reason="invalid_input",
        )
    if not video_path.is_file():
        raise RemuxError(f"Video path is not a regular file: {video_path.name}", reason="invalid_input")

    if not is_mkv_file(video_path):
        return RemuxOutcome(
            status="skipped",
            engine=None,
            action="skip_non_mkv",
            video_path=str(video_path),
            subtitle_path=str(subtitle_path),
            language_iso=iso_lang,
            language_bcp47=bcp_lang,
            forced=forced,
            hearing_impaired=hearing_impaired,
            default_track=default_track,
            track_title=track_title,
            summary=f"Skipped non-MKV container ({video_path.suffix or 'unknown'}): {video_path.name}.",
        )

    if not subtitle_path.is_file():
        raise RemuxError(f"Subtitle file does not exist: {subtitle_path.name}", reason="not_found")

    avail = detect_engines(
        engine_preference=engine_preference,
        mkvmerge_path=mkvmerge_path,
        ffmpeg_path=ffmpeg_path,
    )
    if not avail.selected_engine or not avail.probe_engine:
        if engine_preference == "mkvmerge":
            raise EngineUnavailableError("mkvmerge was selected but is not installed or not executable.")
        if engine_preference == "ffmpeg":
            raise EngineUnavailableError("ffmpeg and ffprobe were selected but are not installed or not executable.")
        raise EngineUnavailableError(
            "Neither mkvmerge nor ffmpeg/ffprobe is available. Install mkvtoolnix or ffmpeg to remux MKV files."
        )

    orig_stat = video_path.stat()
    sub_size = subtitle_path.stat().st_size
    if sub_size <= 0:
        raise RemuxError("Subtitle file is empty (0 bytes).", reason="invalid_input")

    probe_timeout = min(60.0, max(10.0, float(timeout_seconds)))
    orig_probe = probe_container(
        video_path,
        probe_engine=avail.probe_engine,
        mkvmerge_bin=avail.mkvmerge_bin,
        ffprobe_bin=avail.ffprobe_bin,
        timeout=probe_timeout,
        cancel_check=cancel_check,
    )
    if not orig_probe.is_matroska:
        return RemuxOutcome(
            status="skipped",
            engine=avail.selected_engine,
            action="skip_non_mkv",
            video_path=str(video_path),
            subtitle_path=str(subtitle_path),
            language_iso=iso_lang,
            language_bcp47=bcp_lang,
            forced=forced,
            hearing_impaired=hearing_impaired,
            default_track=default_track,
            track_title=track_title,
            summary=(
                f"Skipped {video_path.name}: file extension is .mkv but container format is "
                f"{orig_probe.container_format}."
            ),
        )

    matching = find_matching_subtitle_tracks(
        orig_probe,
        language=language,
        forced=forced,
        hearing_impaired=hearing_impaired,
    )
    orig_sub_count = len(orig_probe.subtitle_streams)

    if matching and policy == "skip":
        return RemuxOutcome(
            status="skipped",
            engine=avail.selected_engine,
            action="skip_duplicate",
            video_path=str(video_path),
            subtitle_path=str(subtitle_path),
            original_subtitle_count=orig_sub_count,
            final_subtitle_count=orig_sub_count,
            language_iso=iso_lang,
            language_bcp47=bcp_lang,
            forced=forced,
            hearing_impaired=hearing_impaired,
            default_track=default_track,
            track_title=track_title,
            summary=(
                f"Skipped {video_path.name}: matching embedded {iso_lang} subtitle track already exists "
                f"(duplicate_policy=skip)."
            ),
        )

    replace_tracks: list[StreamInfo] = list(matching) if (matching and policy == "replace") else []
    expected_sub_count = orig_sub_count - len(replace_tracks) + 1
    action_label = "replace" if replace_tracks else "append"

    space = check_disk_space(
        video_path.parent,
        orig_stat.st_size,
        sub_size,
        margin_mb=margin_mb,
        margin_pct=margin_pct,
        disk_usage_fn=disk_usage_fn,
    )
    if not space.sufficient:
        raise InsufficientSpaceError(
            f"Insufficient free disk space in {video_path.parent}: "
            f"{format_bytes(space.free_bytes)} free, {format_bytes(space.required_bytes)} required "
            f"(video {format_bytes(space.video_bytes)} + subtitle {format_bytes(space.subtitle_bytes)} "
            f"+ safety margin {format_bytes(space.margin_bytes)}).",
            free_bytes=space.free_bytes,
            required_bytes=space.required_bytes,
        )

    if dry_run:
        return RemuxOutcome(
            status="dry_run",
            engine=avail.selected_engine,
            action=action_label,
            video_path=str(video_path),
            subtitle_path=str(subtitle_path),
            original_subtitle_count=orig_sub_count,
            final_subtitle_count=expected_sub_count,
            replaced_track_ids=tuple(
                t.track_id if t.track_id is not None else t.index for t in replace_tracks
            ),
            language_iso=iso_lang,
            language_bcp47=bcp_lang,
            forced=forced,
            hearing_impaired=hearing_impaired,
            default_track=default_track,
            track_title=track_title,
            free_bytes=space.free_bytes,
            required_bytes=space.required_bytes,
            summary=(
                f"Dry run ({avail.selected_engine}): would {action_label} {iso_lang} subtitle into "
                f"{video_path.name} ({orig_sub_count} -> {expected_sub_count} subtitle tracks, "
                f"{format_bytes(space.free_bytes)} free / {format_bytes(space.required_bytes)} required)."
            ),
        )

    tmp_mkv = build_temp_mkv_path(video_path)
    warnings: list[str] = []
    swapped = False
    check_hi_flag = True

    try:
        if avail.selected_engine == "mkvmerge":
            assert avail.mkvmerge_bin is not None
            cmd = build_mkvmerge_command(
                mkvmerge_bin=avail.mkvmerge_bin,
                video_path=video_path,
                subtitle_path=subtitle_path,
                output_path=tmp_mkv,
                language_tag=bcp_lang if bcp_lang != "und" else iso_lang,
                forced=forced,
                hearing_impaired=hearing_impaired,
                default_track=default_track,
                track_title=track_title,
                replace_tracks=replace_tracks,
                total_existing_sub_tracks=orig_sub_count,
                include_hi_flag=True,
            )
            rc, stdout, stderr = run_subprocess_cancellable(
                cmd,
                timeout=timeout_seconds,
                cancel_check=cancel_check,
            )
            combined_err = f"{stderr}\n{stdout}".lower()
            if rc >= 2 and "hearing-impaired-flag" in combined_err:
                # Older mkvmerge (< v60) does not recognize --hearing-impaired-flag; retry without it.
                _unlink_quietly(tmp_mkv)
                check_hi_flag = False
                warnings.append(
                    "Installed mkvmerge version does not support --hearing-impaired-flag; remuxed without HI header flag."
                )
                cmd = build_mkvmerge_command(
                    mkvmerge_bin=avail.mkvmerge_bin,
                    video_path=video_path,
                    subtitle_path=subtitle_path,
                    output_path=tmp_mkv,
                    language_tag=bcp_lang if bcp_lang != "und" else iso_lang,
                    forced=forced,
                    hearing_impaired=hearing_impaired,
                    default_track=default_track,
                    track_title=track_title,
                    replace_tracks=replace_tracks,
                    total_existing_sub_tracks=orig_sub_count,
                    include_hi_flag=False,
                )
                rc, stdout, stderr = run_subprocess_cancellable(
                    cmd,
                    timeout=timeout_seconds,
                    cancel_check=cancel_check,
                )
            if rc == 1:
                warn_text = (stderr or stdout).strip()[:300]
                warnings.append(f"mkvmerge completed with warnings: {warn_text}")
            elif rc != 0:
                detail = (stderr or stdout).strip()[:400]
                raise RemuxError(f"mkvmerge failed (exit {rc}): {detail}", reason="remux_failed")
        else:
            assert avail.ffmpeg_bin is not None
            cmd = build_ffmpeg_command(
                ffmpeg_bin=avail.ffmpeg_bin,
                video_path=video_path,
                subtitle_path=subtitle_path,
                subtitle_format=subtitle_format,
                output_path=tmp_mkv,
                language_iso=iso_lang,
                forced=forced,
                hearing_impaired=hearing_impaired,
                default_track=default_track,
                track_title=track_title,
                replace_tracks=replace_tracks,
                total_existing_sub_tracks=orig_sub_count,
            )
            rc, stdout, stderr = run_subprocess_cancellable(
                cmd,
                timeout=timeout_seconds,
                cancel_check=cancel_check,
            )
            combined_ff_err = f"{stderr}\n{stdout}".lower()
            if rc != 0 and hearing_impaired and "hearing_impaired" in combined_ff_err:
                _unlink_quietly(tmp_mkv)
                check_hi_flag = False
                warnings.append(
                    "Installed ffmpeg version does not support the hearing_impaired disposition flag; remuxed without it."
                )
                cmd = build_ffmpeg_command(
                    ffmpeg_bin=avail.ffmpeg_bin,
                    video_path=video_path,
                    subtitle_path=subtitle_path,
                    subtitle_format=subtitle_format,
                    output_path=tmp_mkv,
                    language_iso=iso_lang,
                    forced=forced,
                    hearing_impaired=False,
                    default_track=default_track,
                    track_title=track_title,
                    replace_tracks=replace_tracks,
                    total_existing_sub_tracks=orig_sub_count,
                )
                rc, stdout, stderr = run_subprocess_cancellable(
                    cmd,
                    timeout=timeout_seconds,
                    cancel_check=cancel_check,
                )
            if rc != 0:
                detail = (stderr or stdout).strip()[:400]
                raise RemuxError(f"ffmpeg remux failed (exit {rc}): {detail}", reason="remux_failed")

        if cancel_check and cancel_check():
            raise RemuxCancelledError()

        if post_stage_hook is not None:
            post_stage_hook(tmp_mkv)

        if not tmp_mkv.is_file():
            raise VerificationError("Remux command succeeded but staged MKV file was not created.")

        staged_probe = probe_container(
            tmp_mkv,
            probe_engine=avail.probe_engine,
            mkvmerge_bin=avail.mkvmerge_bin,
            ffprobe_bin=avail.ffprobe_bin,
            timeout=probe_timeout,
            cancel_check=cancel_check,
        )
        verify_warnings = verify_remuxed_container(
            orig_probe,
            staged_probe,
            expected_sub_count=expected_sub_count,
            expected_language=language,
            expected_forced=forced,
            expected_hi=hearing_impaired,
            check_hi_flag=check_hi_flag,
        )
        warnings.extend(verify_warnings)

        if cancel_check and cancel_check():
            raise RemuxCancelledError()

        try:
            current_stat = os.lstat(video_path)
        except OSError as exc:
            raise RemuxError(
                f"Original video file disappeared before atomic swap: {exc}",
                reason="conflict",
            ) from exc
        if (
            stat.S_ISLNK(current_stat.st_mode)
            or current_stat.st_dev != orig_stat.st_dev
            or current_stat.st_ino != orig_stat.st_ino
            or current_stat.st_size != orig_stat.st_size
            or current_stat.st_mtime_ns != orig_stat.st_mtime_ns
        ):
            raise RemuxError(
                "Original video file changed while remuxing; aborting swap to avoid clobbering newer media.",
                reason="conflict",
            )

        mode_preserved = atomic_replace_mkv(tmp_mkv, video_path, orig_stat)
        swapped = True
    except VerificationError as exc:
        raise RemuxError(f"Remux verification failed: {exc}", reason="verification_failed") from exc
    finally:
        if not swapped:
            _unlink_quietly(tmp_mkv)

    status = "replaced" if replace_tracks else "remuxed"
    verb = f"Replaced {len(replace_tracks)} matching {iso_lang} track(s) in" if replace_tracks else f"Embedded {iso_lang} subtitle into"
    return RemuxOutcome(
        status=status,
        engine=avail.selected_engine,
        action=action_label,
        video_path=str(video_path),
        subtitle_path=str(subtitle_path),
        original_subtitle_count=orig_sub_count,
        final_subtitle_count=expected_sub_count,
        replaced_track_ids=tuple(
            t.track_id if t.track_id is not None else t.index for t in replace_tracks
        ),
        language_iso=iso_lang,
        language_bcp47=bcp_lang,
        forced=forced,
        hearing_impaired=hearing_impaired,
        default_track=default_track,
        track_title=track_title,
        free_bytes=space.free_bytes,
        required_bytes=space.required_bytes,
        mode_preserved=mode_preserved,
        warnings=warnings,
        summary=(
            f"{verb} {video_path.name} via {avail.selected_engine} "
            f"({orig_sub_count} -> {expected_sub_count} subtitle tracks)."
        ),
    )
