"""Unit, manifest, safety, and real ffmpeg E2E tests for plugins/mkv_remux (LavX/bazarr#853)."""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "mkv_remux"


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_SDK_V2 = _has_module("bazarr_plugin_sdk.post_processor.v1")
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import mkv_engine  # noqa: E402
import mkv_probe  # noqa: E402


SAMPLE_SRT = (
    "1\n"
    "00:00:00,100 --> 00:00:00,800\n"
    "Hello from Bazarr MKV Remux.\n"
)

SAMPLE_SRT_V2 = (
    "1\n"
    "00:00:00,100 --> 00:00:00,900\n"
    "Updated English SDH subtitle line.\n"
)

SAMPLE_ASS = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1280\n"
    "PlayResY: 720\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
    "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
    "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:00.10,0:00:00.80,Default,,0,0,0,,Szia vilag!\n"
)

SAMPLE_VTT = (
    "WEBVTT\n\n"
    "00:00:00.100 --> 00:00:00.850\n"
    "Hola mundo\n"
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_tiny_media(path: Path, *, fmt: str = "matroska") -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono:d=1",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            "-t",
            "1",
            "-f",
            fmt,
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _ffprobe_json(path: Path) -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        text=True,
    )
    return json.loads(out)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _load_plugin_module():
    if not HAVE_SDK_V2:
        raise unittest.SkipTest("requires bazarr-plugin-sdk post_processor.v1")
    spec = importlib.util.spec_from_file_location("mkv_remux_test_mod", PLUGIN_DIR / "mkv_remux.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeCtx:
    def __init__(
        self,
        *,
        temp_dir: Path | None = None,
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        remaining_deadline: float | None = None,
    ) -> None:
        self.temp_dir = temp_dir
        self.data_dir = None
        self.artifacts_dir = None
        self.is_cancelled = False
        self.remaining_deadline = remaining_deadline
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict[str, Any], float | None, bool]] = []

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            from bazarr_plugin_sdk.errors import CANCELLED, PluginError

            raise PluginError(CANCELLED, "cancelled")

    async def host_call(
        self,
        name: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        cancellable: bool = True,
    ) -> dict[str, Any]:
        if cancellable:
            self.raise_if_cancelled()
        self.calls.append((name, dict(params), timeout, cancellable))
        handler = self.handlers.get(name)
        if handler is None:
            from bazarr_plugin_sdk.errors import PluginError

            raise PluginError("unsupported", f"unexpected host_call: {name}")
        return handler(dict(params))


class MkvRemuxManifestTests(unittest.TestCase):
    def test_manifest_fields_and_settings_parity(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["id"], "mkv_remux")
        self.assertEqual(manifest["version"], "0.1.1")
        self.assertEqual(manifest["kind"], "post_processor")
        self.assertEqual(manifest["kind_api"], "bazarr.post_processor.v1")
        self.assertEqual(manifest["min_host_version"], "2.8.3")
        self.assertEqual(manifest["permissions"], ["binaries", "media_read", "media_write"])
        self.assertEqual(manifest["provides"], ["subtitle.mkv_remux.v1"])
        self.assertEqual(manifest["requires"], ["host.subtitles.v1"])
        self.assertEqual(manifest["platforms"], ["any"])
        self.assertEqual(manifest["python_tags"], ["py3"])
        self.assertEqual(manifest["runtime"], {"artifact": "python", "process": "worker"})
        self.assertEqual(manifest["dependencies"]["requirements"], [])

        cli.validate_plugin_envelope("plugins/mkv_remux/plugin.json", manifest)

        page_fields = {f["key"]: f for s in manifest["settings_page"]["sections"] for f in s["fields"]}
        settings_fields = {f["key"]: f for f in manifest["settings"]["fields"]}
        self.assertEqual(set(page_fields), set(settings_fields))
        self.assertEqual(page_fields["mkvmerge_path"]["grant"], "executable")
        self.assertEqual(page_fields["mkvmerge_path"]["executable_names"], ["mkvmerge", "mkvmerge.exe"])
        self.assertEqual(page_fields["ffmpeg_path"]["grant"], "executable")
        self.assertEqual(page_fields["ffmpeg_path"]["executable_names"], ["ffmpeg", "ffmpeg.exe"])
        self.assertEqual(page_fields["ffmpeg_path"]["companion_names"], ["ffprobe", "ffprobe.exe"])
        self.assertFalse(page_fields["remove_sidecar"]["default"])


class MkvProbeUnitTests(unittest.TestCase):
    def test_language_normalization_and_matching(self):
        self.assertEqual(mkv_probe.parse_language_tag("en"), ("eng", "en", ""))
        self.assertEqual(mkv_probe.parse_language_tag("fre"), ("fra", "fr", ""))
        self.assertEqual(mkv_probe.parse_language_tag("ger"), ("deu", "de", ""))
        self.assertEqual(mkv_probe.parse_language_tag("pb"), ("por", "pt-BR", "br"))
        self.assertEqual(mkv_probe.parse_language_tag("zt"), ("zho", "zh-Hant", "hant"))
        self.assertEqual(mkv_probe.parse_language_tag("ea"), ("spa", "es-419", "419"))
        self.assertEqual(mkv_probe.parse_language_tag("en:hi"), ("eng", "en", ""))

        self.assertTrue(mkv_probe.languages_match("eng", "en", "en"))
        self.assertTrue(mkv_probe.languages_match("fre", "", "fra"))
        self.assertTrue(mkv_probe.languages_match("por", "pt-BR", "pb"))
        self.assertFalse(mkv_probe.languages_match("por", "pt-PT", "pt-BR"))
        self.assertTrue(mkv_probe.languages_match("spa", "es-419", "ea"))
        self.assertTrue(mkv_probe.languages_match("spa", "es-MX", "ea"))
        self.assertFalse(mkv_probe.languages_match("eng", "", "hun"))
        self.assertFalse(mkv_probe.languages_match("und", "", "und"))

    def test_parse_mkvmerge_probe_and_duplicate_matching(self):
        payload = {
            "container": {"recognized": True, "type": "Matroska"},
            "tracks": [
                {"id": 0, "type": "video", "codec": "MPEG-4p10/AVC/H.264", "properties": {"codec_id": "V_MPEG4/ISO/AVC"}},
                {"id": 1, "type": "audio", "codec": "AAC", "properties": {"codec_id": "A_AAC", "language": "eng"}},
                {
                    "id": 2,
                    "type": "subtitles",
                    "codec": "SubRip/SRT",
                    "properties": {
                        "codec_id": "S_TEXT/UTF8",
                        "language": "eng",
                        "language_ietf": "en",
                        "forced_track": False,
                        "flag_hearing_impaired": True,
                        "default_track": False,
                        "track_name": "English SDH",
                    },
                },
                {
                    "id": 3,
                    "type": "subtitles",
                    "codec": "SubRip/SRT",
                    "properties": {
                        "codec_id": "S_TEXT/UTF8",
                        "language": "eng",
                        "forced_track": True,
                        "flag_hearing_impaired": False,
                    },
                },
            ],
        }
        probe = mkv_probe.parse_mkvmerge_probe(payload, 102400)
        self.assertTrue(probe.is_matroska)
        self.assertEqual(len(probe.video_streams), 1)
        self.assertEqual(len(probe.audio_streams), 1)
        self.assertEqual(len(probe.subtitle_streams), 2)

        hi_matches = mkv_probe.find_matching_subtitle_tracks(probe, language="en", forced=False, hearing_impaired=True)
        self.assertEqual([t.track_id for t in hi_matches], [2])

        forced_matches = mkv_probe.find_matching_subtitle_tracks(probe, language="eng", forced=True, hearing_impaired=False)
        self.assertEqual([t.track_id for t in forced_matches], [3])

        plain_matches = mkv_probe.find_matching_subtitle_tracks(probe, language="en", forced=False, hearing_impaired=False)
        self.assertEqual(plain_matches, [])

    def test_verify_remuxed_container_rejects_corruption(self):
        orig = mkv_probe.ContainerProbe(
            engine="ffprobe",
            container_format="matroska,webm",
            is_matroska=True,
            size_bytes=50000,
            streams=(
                mkv_probe.StreamInfo(0, 0, 0, "video", "h264"),
                mkv_probe.StreamInfo(1, 1, 0, "audio", "aac", language="eng"),
            ),
        )
        good_staged = mkv_probe.ContainerProbe(
            engine="ffprobe",
            container_format="matroska,webm",
            is_matroska=True,
            size_bytes=51000,
            streams=(
                mkv_probe.StreamInfo(0, 0, 0, "video", "h264"),
                mkv_probe.StreamInfo(1, 1, 0, "audio", "aac", language="eng"),
                mkv_probe.StreamInfo(2, 2, 0, "subtitle", "subrip", language="hun", forced=False, hearing_impaired=False),
            ),
        )
        self.assertEqual(
            mkv_probe.verify_remuxed_container(
                orig,
                good_staged,
                expected_sub_count=1,
                expected_language="hu",
                expected_forced=False,
                expected_hi=False,
            ),
            [],
        )

        # 0-byte file
        empty = mkv_probe.ContainerProbe("ffprobe", "matroska", True, 0, good_staged.streams)
        with self.assertRaisesRegex(mkv_probe.VerificationError, "empty"):
            mkv_probe.verify_remuxed_container(
                orig, empty, expected_sub_count=1, expected_language="hu", expected_forced=False, expected_hi=False
            )

        # Dropped audio stream
        no_audio = mkv_probe.ContainerProbe(
            "ffprobe",
            "matroska",
            True,
            50000,
            (
                mkv_probe.StreamInfo(0, 0, 0, "video", "h264"),
                mkv_probe.StreamInfo(1, 1, 0, "subtitle", "subrip", language="hun"),
            ),
        )
        with self.assertRaisesRegex(mkv_probe.VerificationError, "Audio stream count mismatch"):
            mkv_probe.verify_remuxed_container(
                orig, no_audio, expected_sub_count=1, expected_language="hu", expected_forced=False, expected_hi=False
            )

        # Wrong subtitle count
        with self.assertRaisesRegex(mkv_probe.VerificationError, "Subtitle track count mismatch"):
            mkv_probe.verify_remuxed_container(
                orig, good_staged, expected_sub_count=2, expected_language="hu", expected_forced=False, expected_hi=False
            )

        # Wrong language
        with self.assertRaisesRegex(mkv_probe.VerificationError, "language"):
            mkv_probe.verify_remuxed_container(
                orig, good_staged, expected_sub_count=1, expected_language="de", expected_forced=False, expected_hi=False
            )


class MkvEngineUnitTests(unittest.TestCase):
    def test_disk_space_margin_and_temp_name_bounds(self):
        # Floor of 64 MiB applies to small videos.
        req_small, margin_small = mkv_engine.required_free_bytes(10 * 1024 * 1024, 4096, margin_mb=64, margin_pct=5.0)
        self.assertEqual(margin_small, 64 * 1024 * 1024)
        self.assertEqual(req_small, 10 * 1024 * 1024 + 4096 + 64 * 1024 * 1024)

        # 5% margin applies to large 4K MKVs (e.g. 20 GiB -> 1 GiB margin > 64 MiB).
        twenty_gib = 20 * 1024 * 1024 * 1024
        req_large, margin_large = mkv_engine.required_free_bytes(twenty_gib, 8192, margin_mb=64, margin_pct=5.0)
        self.assertEqual(margin_large, int(twenty_gib * 0.05))
        self.assertEqual(req_large, twenty_gib + 8192 + margin_large)

        # Very long MKV filename stays hidden, in same dir, and under NAME_MAX (255).
        long_mkv = Path("/tmp") / ("a" * 240 + ".mkv")
        tmp = mkv_engine.build_temp_mkv_path(long_mkv)
        self.assertEqual(tmp.parent, long_mkv.parent)
        self.assertTrue(tmp.name.startswith("."))
        self.assertTrue(tmp.name.endswith(".mkv"))
        self.assertLessEqual(len(tmp.name.encode("utf-8")), 240)

    def test_preserve_mode_tolerates_eperm_and_enotsup(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "orig.mkv"
            dst = Path(td) / "tmp.mkv"
            src.write_bytes(b"1234")
            dst.write_bytes(b"5678")
            os.chmod(src, 0o640)
            st = src.stat()
            self.assertTrue(mkv_engine.preserve_mode_best_effort(st, dst))
            self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o640)

            for err_no in (errno.EPERM, errno.ENOTSUP, errno.EACCES):
                with mock.patch("os.chmod", side_effect=OSError(err_no, "not supported")):
                    self.assertFalse(mkv_engine.preserve_mode_best_effort(st, dst))

    def test_build_mkvmerge_and_ffmpeg_commands(self):
        sub_eng = mkv_probe.StreamInfo(2, 2, 0, "subtitle", "subrip", language="eng")
        sub_hun = mkv_probe.StreamInfo(3, 3, 1, "subtitle", "subrip", language="hun")

        cmd_replace_one = mkv_engine.build_mkvmerge_command(
            mkvmerge_bin="/usr/bin/mkvmerge",
            video_path=Path("/media/movie.mkv"),
            subtitle_path=Path("/media/movie.en.srt"),
            output_path=Path("/media/.movie.bazarr-remux-1.mkv"),
            language_tag="en",
            forced=True,
            hearing_impaired=True,
            default_track=False,
            track_title="English Forced SDH",
            replace_tracks=[sub_eng],
            total_existing_sub_tracks=2,
        )
        self.assertIn("--subtitle-tracks", cmd_replace_one)
        self.assertIn("!2", cmd_replace_one)
        self.assertIn("--default-track", cmd_replace_one)
        self.assertIn("0:no", cmd_replace_one)
        self.assertIn("--forced-track", cmd_replace_one)
        self.assertIn("0:yes", cmd_replace_one)
        self.assertIn("--hearing-impaired-flag", cmd_replace_one)
        self.assertIn("--track-name", cmd_replace_one)
        self.assertIn("0:English Forced SDH", cmd_replace_one)

        cmd_replace_all = mkv_engine.build_mkvmerge_command(
            mkvmerge_bin="/usr/bin/mkvmerge",
            video_path=Path("/media/movie.mkv"),
            subtitle_path=Path("/media/movie.en.srt"),
            output_path=Path("/media/.movie.bazarr-remux-2.mkv"),
            language_tag="en",
            forced=False,
            hearing_impaired=False,
            default_track=True,
            replace_tracks=[sub_eng, sub_hun],
            total_existing_sub_tracks=2,
        )
        self.assertIn("--no-subtitles", cmd_replace_all)
        self.assertNotIn("--subtitle-tracks", cmd_replace_all)

        ff_cmd = mkv_engine.build_ffmpeg_command(
            ffmpeg_bin="/usr/bin/ffmpeg",
            video_path=Path("/media/movie.mkv"),
            subtitle_path=Path("/media/movie.hu.ass"),
            subtitle_format="ass",
            output_path=Path("/media/.movie.bazarr-remux-3.mkv"),
            language_iso="hun",
            forced=False,
            hearing_impaired=False,
            default_track=True,
            track_title="Magyar",
            replace_tracks=[sub_eng],
            total_existing_sub_tracks=2,
        )
        self.assertIn("-map", ff_cmd)
        self.assertIn("-0:s:0", ff_cmd)
        self.assertIn("-c:s:1", ff_cmd)
        self.assertIn("ass", ff_cmd)
        self.assertIn("language=hun", ff_cmd)
        self.assertIn("title=Magyar", ff_cmd)
        self.assertIn("-disposition:s:1", ff_cmd)
        self.assertIn("default", ff_cmd)

    def test_fake_mkvmerge_exit_codes_and_hi_fallback(self):
        """Exercise the full mkvmerge execution path via a local executable Python shim."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shim = root / "mkvmerge"
            shim.write_text(
                textwrap.dedent(
                    f"""\
                    #!{sys.executable}
                    import json, os, sys
                    args = sys.argv[1:]
                    if "--version" in args:
                        print("mkvmerge v86.0 ('Winter') 64-bit")
                        sys.exit(0)
                    if "-J" in args:
                        target = args[-1]
                        data = open(target, "rb").read()
                        if b"WITH_SUB" in data:
                            tracks = [
                                {{"id": 0, "type": "video", "codec": "AVC", "properties": {{"codec_id": "V_MPEG4/ISO/AVC"}}}},
                                {{"id": 1, "type": "audio", "codec": "AAC", "properties": {{"codec_id": "A_AAC", "language": "eng"}}}},
                                {{"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "properties": {{
                                    "codec_id": "S_TEXT/UTF8", "language": "hun", "language_ietf": "hu",
                                    "forced_track": False, "flag_hearing_impaired": (b"HI_ON" in data),
                                    "default_track": False
                                }}}},
                            ]
                        else:
                            tracks = [
                                {{"id": 0, "type": "video", "codec": "AVC", "properties": {{"codec_id": "V_MPEG4/ISO/AVC"}}}},
                                {{"id": 1, "type": "audio", "codec": "AAC", "properties": {{"codec_id": "A_AAC", "language": "eng"}}}},
                            ]
                        print(json.dumps({{"container": {{"recognized": True, "type": "Matroska"}}, "tracks": tracks}}))
                        sys.exit(0)
                    mode = os.environ.get("FAKE_MKV_MODE", "ok")
                    if mode == "no_hi_flag" and "--hearing-impaired-flag" in args:
                        sys.stderr.write("Error: Unknown option '--hearing-impaired-flag'\\n")
                        sys.exit(2)
                    if mode == "fail":
                        out_idx = args.index("-o") + 1
                        open(args[out_idx], "wb").write(b"partial-corrupt")
                        sys.stderr.write("Error: simulated mux failure\\n")
                        sys.exit(2)
                    out_idx = args.index("-o") + 1
                    hi_marker = b"HI_ON" if "--hearing-impaired-flag" in args and "0:yes" in args else b"HI_OFF"
                    open(args[out_idx], "wb").write(b"MKV_DATA_WITH_SUB_" + hi_marker)
                    if mode == "warn":
                        sys.stdout.write("Warning: minor SRT line ending normalized\\n")
                        sys.exit(1)
                    sys.exit(0)
                    """
                ),
                encoding="utf-8",
            )
            os.chmod(shim, 0o755)

            mkv = root / "episode.mkv"
            srt = root / "episode.hu.srt"
            mkv.write_bytes(b"ORIGINAL_MKV_BYTES")
            srt.write_text(SAMPLE_SRT, encoding="utf-8")

            # 1) Exit code 1 (warning) succeeds and records warning.
            with mock.patch.dict(os.environ, {"FAKE_MKV_MODE": "warn"}):
                out = mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="hu",
                    engine_preference="mkvmerge",
                    mkvmerge_path=str(shim),
                    margin_mb=1,
                )
            self.assertEqual(out.status, "remuxed")
            self.assertEqual(out.engine, "mkvmerge")
            self.assertTrue(any("warnings" in w.lower() for w in out.warnings))
            self.assertEqual(list(root.glob(".*.mkv")), [])

            # 2) Legacy mkvmerge rejecting --hearing-impaired-flag retries cleanly without it.
            mkv.write_bytes(b"ORIGINAL_MKV_BYTES_2")
            with mock.patch.dict(os.environ, {"FAKE_MKV_MODE": "no_hi_flag"}):
                out2 = mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="hu",
                    hearing_impaired=True,
                    engine_preference="mkvmerge",
                    mkvmerge_path=str(shim),
                    margin_mb=1,
                )
            self.assertEqual(out2.status, "remuxed")
            self.assertTrue(any("hearing-impaired-flag" in w for w in out2.warnings))

            # 3) Exit code 2 failure removes temp file and leaves original untouched.
            mkv.write_bytes(b"UNTOUCHED_ORIGINAL")
            before_sha = _sha256(mkv)
            with mock.patch.dict(os.environ, {"FAKE_MKV_MODE": "fail"}):
                with self.assertRaises(mkv_engine.RemuxError):
                    mkv_engine.remux_subtitle_into_mkv(
                        video_path=mkv,
                        subtitle_path=srt,
                        subtitle_format="srt",
                        language="hu",
                        engine_preference="mkvmerge",
                        mkvmerge_path=str(shim),
                        margin_mb=1,
                    )
            self.assertEqual(_sha256(mkv), before_sha)
            self.assertEqual(list(root.glob(".*.mkv")), [])


@unittest.skipUnless(HAVE_FFMPEG, "requires ffmpeg and ffprobe installed")
class RealFfmpegRemuxSafetyAndE2ETests(unittest.TestCase):
    def test_real_mkv_remux_srt_ass_vtt_and_duplicate_policies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mkv = root / "Show.S01E01.mkv"
            srt_en = root / "Show.S01E01.en.hi.srt"
            srt_en_v2 = root / "Show.S01E01.en.hi.v2.srt"
            ass_hu = root / "Show.S01E01.hu.ass"
            vtt_es = root / "Show.S01E01.es.forced.vtt"

            _create_tiny_media(mkv, fmt="matroska")
            srt_en.write_text(SAMPLE_SRT, encoding="utf-8")
            srt_en_v2.write_text(SAMPLE_SRT_V2, encoding="utf-8")
            ass_hu.write_text(SAMPLE_ASS, encoding="utf-8")
            vtt_es.write_text(SAMPLE_VTT, encoding="utf-8")

            # 1) Embed English HI SRT with custom title, not default.
            out1 = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=srt_en,
                subtitle_format="srt",
                language="en",
                forced=False,
                hearing_impaired=True,
                default_track=False,
                track_title="English SDH",
                duplicate_policy="skip",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out1.status, "remuxed")
            self.assertEqual(out1.original_subtitle_count, 0)
            self.assertEqual(out1.final_subtitle_count, 1)
            self.assertEqual(list(root.glob(".*.mkv")), [])

            probe1 = _ffprobe_json(mkv)
            subs1 = [s for s in probe1["streams"] if s["codec_type"] == "subtitle"]
            self.assertEqual(len(subs1), 1)
            self.assertEqual(subs1[0]["codec_name"], "subrip")
            self.assertEqual(subs1[0]["tags"]["language"], "eng")
            self.assertEqual(subs1[0]["tags"]["title"], "English SDH")
            self.assertEqual(subs1[0]["disposition"]["hearing_impaired"], 1)
            self.assertEqual(subs1[0]["disposition"]["forced"], 0)
            self.assertEqual(subs1[0]["disposition"]["default"], 0)

            # 2) Embed Hungarian ASS marked default.
            out2 = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=ass_hu,
                subtitle_format="ass",
                language="hu",
                forced=False,
                hearing_impaired=False,
                default_track=True,
                track_title="Magyar",
                duplicate_policy="skip",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out2.status, "remuxed")
            self.assertEqual(out2.final_subtitle_count, 2)

            # 3) Embed Spanish Forced WebVTT.
            out3 = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=vtt_es,
                subtitle_format="vtt",
                language="es",
                forced=True,
                hearing_impaired=False,
                default_track=False,
                track_title="Espanol Forced",
                duplicate_policy="skip",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out3.status, "remuxed")
            self.assertEqual(out3.final_subtitle_count, 3)

            # 4) Duplicate policy "skip": leaves MKV byte-for-byte untouched.
            sha_before_skip = _sha256(mkv)
            out_skip = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=srt_en_v2,
                subtitle_format="srt",
                language="eng",
                forced=False,
                hearing_impaired=True,
                duplicate_policy="skip",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out_skip.status, "skipped")
            self.assertEqual(out_skip.action, "skip_duplicate")
            self.assertEqual(_sha256(mkv), sha_before_skip)

            # 5) Duplicate policy "replace": replaces ONLY English HI track, keeps Hungarian + Spanish.
            out_replace = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=srt_en_v2,
                subtitle_format="srt",
                language="en",
                forced=False,
                hearing_impaired=True,
                default_track=False,
                track_title="English SDH v2",
                duplicate_policy="replace",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out_replace.status, "replaced")
            self.assertEqual(out_replace.original_subtitle_count, 3)
            self.assertEqual(out_replace.final_subtitle_count, 3)
            self.assertEqual(len(out_replace.replaced_track_ids), 1)

            probe_rep = _ffprobe_json(mkv)
            v_streams = [s for s in probe_rep["streams"] if s["codec_type"] == "video"]
            a_streams = [s for s in probe_rep["streams"] if s["codec_type"] == "audio"]
            s_streams = [s for s in probe_rep["streams"] if s["codec_type"] == "subtitle"]
            self.assertEqual(len(v_streams), 1)
            self.assertEqual(len(a_streams), 1)
            self.assertEqual(len(s_streams), 3)
            langs = [s["tags"]["language"] for s in s_streams]
            self.assertEqual(sorted(langs), ["eng", "hun", "spa"])
            eng_sub = next(s for s in s_streams if s["tags"]["language"] == "eng")
            self.assertEqual(eng_sub["tags"]["title"], "English SDH v2")
            self.assertEqual(eng_sub["disposition"]["hearing_impaired"], 1)

            # 6) Duplicate policy "append": adds second English HI track -> 4 subtitle tracks total.
            out_append = mkv_engine.remux_subtitle_into_mkv(
                video_path=mkv,
                subtitle_path=srt_en,
                subtitle_format="srt",
                language="en",
                forced=False,
                hearing_impaired=True,
                duplicate_policy="append",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out_append.status, "remuxed")
            self.assertEqual(out_append.final_subtitle_count, 4)
            self.assertEqual(list(root.glob(".*.mkv")), [])

    def test_non_mkv_skipped_cleanly_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mp4 = root / "Movie.2026.mp4"
            srt = root / "Movie.2026.en.srt"
            _create_tiny_media(mp4, fmt="mp4")
            srt.write_text(SAMPLE_SRT, encoding="utf-8")
            before_sha = _sha256(mp4)

            out = mkv_engine.remux_subtitle_into_mkv(
                video_path=mp4,
                subtitle_path=srt,
                subtitle_format="srt",
                language="en",
                engine_preference="ffmpeg",
                margin_mb=1,
            )
            self.assertEqual(out.status, "skipped")
            self.assertEqual(out.action, "skip_non_mkv")
            self.assertEqual(_sha256(mp4), before_sha)
            self.assertTrue(srt.is_file())

    def test_safety_guards_disk_space_verification_cancel_conflict_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mkv = root / "Safe.mkv"
            srt = root / "Safe.en.srt"
            _create_tiny_media(mkv, fmt="matroska")
            srt.write_text(SAMPLE_SRT, encoding="utf-8")
            orig_sha = _sha256(mkv)

            # 1) Insufficient disk space refuses before staging.
            fake_usage = lambda _p: types.SimpleNamespace(total=1000, used=999, free=1024)  # noqa: E731
            with self.assertRaises(mkv_engine.InsufficientSpaceError):
                mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="en",
                    engine_preference="ffmpeg",
                    margin_mb=64,
                    disk_usage_fn=fake_usage,
                )
            self.assertEqual(_sha256(mkv), orig_sha)
            self.assertEqual(list(root.glob(".*.mkv")), [])

            # 2) Corrupted staged temp file fails verification and leaves original MKV untouched.
            def corrupt_staged(tmp_path: Path) -> None:
                tmp_path.write_bytes(b"NOT_A_VALID_MKV")

            with self.assertRaisesRegex(mkv_engine.RemuxError, "probe failed|verification"):
                mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="en",
                    engine_preference="ffmpeg",
                    margin_mb=1,
                    post_stage_hook=corrupt_staged,
                )
            self.assertEqual(_sha256(mkv), orig_sha)
            self.assertEqual(list(root.glob(".*.mkv")), [])

            # 3) Concurrent modification of original MKV aborts swap and removes temp MKV.
            def mutate_original(_tmp_path: Path) -> None:
                # Bump mtime to simulate concurrent overwrite.
                st = mkv.stat()
                os.utime(mkv, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

            with self.assertRaisesRegex(mkv_engine.RemuxError, "changed while remuxing"):
                mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="en",
                    engine_preference="ffmpeg",
                    margin_mb=1,
                    post_stage_hook=mutate_original,
                )
            self.assertEqual(_sha256(mkv), orig_sha)
            self.assertEqual(list(root.glob(".*.mkv")), [])

            # 4) Cancellation before/during remux leaves original untouched.
            with self.assertRaises(mkv_engine.RemuxCancelledError):
                mkv_engine.remux_subtitle_into_mkv(
                    video_path=mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="en",
                    engine_preference="ffmpeg",
                    margin_mb=1,
                    cancel_check=lambda: True,
                )
            self.assertEqual(_sha256(mkv), orig_sha)
            self.assertEqual(list(root.glob(".*.mkv")), [])

            # 5) Symlinked video path is refused.
            link_mkv = root / "Linked.mkv"
            os.symlink(mkv, link_mkv)
            with self.assertRaisesRegex(mkv_engine.RemuxError, "symlinked"):
                mkv_engine.remux_subtitle_into_mkv(
                    video_path=link_mkv,
                    subtitle_path=srt,
                    subtitle_format="srt",
                    language="en",
                    engine_preference="ffmpeg",
                    margin_mb=1,
                )


@unittest.skipUnless(HAVE_SDK_V2, "requires bazarr-plugin-sdk post_processor.v1")
class MkvRemuxPluginContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_plugin_module()
        cls.plugin = cls.mod.MkvRemuxPlugin()

    def test_describe_validate_contributions_and_test_op(self):
        desc = self.plugin.describe()
        self.assertEqual(desc["id"], "mkv_remux")
        self.assertTrue(desc["supports_preview"])
        self.assertIn("mkv", desc["containers"])

        off = self.plugin.contributions({"auto_run_on_download": False})
        self.assertNotIn("events", off)
        self.assertEqual(off["subtitle_actions"][0]["id"], "remux_mkv")
        self.assertEqual(off["subtitle_actions"][0]["op"], "process")

        on = self.plugin.contributions({"auto_run_on_download": True})
        self.assertEqual(
            on["events"],
            [{"event": "subtitle_downloaded", "priority": 80}, {"event": "subtitle_upgraded", "priority": 80}],
        )

        ok = self.plugin.validate({"engine_preference": "auto", "duplicate_policy": "replace", "timeout_seconds": 300})
        self.assertTrue(ok["valid"])

        bad = self.plugin.validate({
            "engine_preference": "bogus",
            "duplicate_policy": "overwrite_all",
            "timeout_seconds": 5,
            "min_free_margin_mb": 4,
            "free_margin_percent": 99,
            "auto_run_min_score": 80,
            "auto_run_max_score": 20,
            "auto_run_media_types": "podcast",
        })
        self.assertFalse(bad["valid"])
        self.assertGreaterEqual(len(bad["errors"]), 7)

        if HAVE_FFMPEG:
            res = asyncio.run(self.plugin.test({"engine_preference": "ffmpeg", "ffmpeg_path": "ffmpeg"}, {}))
            self.assertTrue(res["ok"])
            self.assertEqual(res["details"]["selected_engine"], "ffmpeg")

        act_unknown = asyncio.run(self.plugin.run_action("nope", {}, {}))
        self.assertFalse(act_unknown["ok"])

    @unittest.skipUnless(HAVE_FFMPEG, "requires ffmpeg and ffprobe installed")
    def test_plugin_process_manual_workflow_sidecar_removal_and_events(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mkv = root / "Episode.S01E02.mkv"
            srt = root / "Episode.S01E02.en.srt"
            _create_tiny_media(mkv, fmt="matroska")
            srt.write_text(SAMPLE_SRT, encoding="utf-8")

            host_ops_seen: list[dict[str, Any]] = []

            def sub_handler(params: dict[str, Any]) -> dict[str, Any]:
                host_ops_seen.append(dict(params))
                if params.get("op") == "delete":
                    srt.unlink()
                    return {"deleted": True, "language": "en", "hi": False, "forced": False, "format": "srt"}
                if params.get("op") == "reindex":
                    return {"ok": True, "reindexed": True}
                return {"ok": True}

            ctx = _FakeCtx(temp_dir=root, handlers={"host.subtitles.v1": sub_handler})

            # 1) Preview without video_path returns dry_run plan cleanly.
            preview = asyncio.run(
                self.plugin.process(
                    {
                        "content_b64": _b64(SAMPLE_SRT),
                        "format": "srt",
                        "language": "en",
                        "dry_run": True,
                        "config": {"engine_preference": "ffmpeg"},
                    },
                    ctx,
                )
            )
            self.assertEqual(preview["status"], "dry_run")
            self.assertTrue(preview["dry_run"])

            # 2) Manual mode with remove_sidecar=False keeps sidecar and omits content_b64.
            res_keep = asyncio.run(
                self.plugin.process(
                    {
                        "mode": "manual",
                        "video_path": str(mkv),
                        "subtitle_path": str(srt),
                        "content_b64": _b64(SAMPLE_SRT),
                        "format": "srt",
                        "language": "en",
                        "target": {"media_type": "episode", "id": 42, "arr_instance_id": 1},
                        "subtitle_ref": {"language": "en", "hi": False, "forced": False},
                        "config": {
                            "engine_preference": "ffmpeg",
                            "duplicate_policy": "skip",
                            "remove_sidecar": False,
                            "track_title": "{lang} {hi} {forced}",
                            "min_free_margin_mb": 16,
                        },
                    },
                    ctx,
                )
            )
            self.assertEqual(res_keep["status"], "remuxed")
            self.assertFalse(res_keep["sidecar_removed"])
            self.assertTrue(res_keep["reindexed"])
            self.assertNotIn("content_b64", res_keep)
            self.assertTrue(srt.is_file())
            self.assertEqual([c["op"] for c in host_ops_seen], ["reindex"])

            # 3) Manual mode with remove_sidecar=True + replace deletes sidecar via host.subtitles.v1 and reindexes.
            host_ops_seen.clear()
            res_del = asyncio.run(
                self.plugin.process(
                    {
                        "mode": "manual",
                        "video_path": str(mkv),
                        "subtitle_path": str(srt),
                        "content_b64": _b64(SAMPLE_SRT_V2),
                        "format": "srt",
                        "language": "en",
                        "target": {"media_type": "episode", "id": 42, "arr_instance_id": 1},
                        "subtitle_ref": {"language": "en", "hi": False, "forced": False},
                        "config": {
                            "engine_preference": "ffmpeg",
                            "duplicate_policy": "replace",
                            "remove_sidecar": True,
                            "min_free_margin_mb": 16,
                        },
                    },
                    ctx,
                )
            )
            self.assertEqual(res_del["status"], "replaced")
            self.assertTrue(res_del["sidecar_removed"])
            self.assertTrue(res_del["reindexed"])
            self.assertNotIn("content_b64", res_del)
            self.assertFalse(srt.is_file())
            self.assertEqual([c["op"] for c in host_ops_seen], ["delete", "reindex"])
            self.assertIs(host_ops_seen[0]["reindex"], False)

            # 4) Workflow pipeline mode (no mode="manual") muxes inline bytes AND returns content_b64 passthrough.
            host_ops_seen.clear()
            res_wf = asyncio.run(
                self.plugin.process(
                    {
                        "video_path": str(mkv),
                        "content_b64": _b64(SAMPLE_ASS),
                        "format": "ass",
                        "language": "hu",
                        "target": {"media_type": "episode", "id": 42, "arr_instance_id": 1},
                        "config": {
                            "engine_preference": "ffmpeg",
                            "duplicate_policy": "append",
                            "min_free_margin_mb": 16,
                        },
                    },
                    ctx,
                )
            )
            self.assertEqual(res_wf["status"], "remuxed")
            self.assertEqual(res_wf["content_b64"], _b64(SAMPLE_ASS))
            self.assertEqual(res_wf["format"], "ass")
            probe_wf = _ffprobe_json(mkv)
            sub_langs = [s["tags"]["language"] for s in probe_wf["streams"] if s["codec_type"] == "subtitle"]
            self.assertEqual(sorted(sub_langs), ["eng", "hun"])

            # 5) on_event filtering and real remux execution.
            vtt = root / "Episode.S01E02.es.vtt"
            vtt.write_text(SAMPLE_VTT, encoding="utf-8")
            ev_cfg = {
                "auto_run_on_download": True,
                "auto_run_languages": "es, hu",
                "auto_run_media_types": "episode",
                "auto_run_min_score": 50,
                "auto_run_max_score": 100,
                "engine_preference": "ffmpeg",
                "duplicate_policy": "skip",
                "min_free_margin_mb": 16,
            }
            # Filtered out by language
            ev_filtered = asyncio.run(
                self.plugin.on_event(
                    {
                        "type": "subtitle_downloaded",
                        "payload": {
                            "target": {"media_type": "episode", "id": 42},
                            "subtitle": {"language": "de", "hi": False, "forced": False},
                            "percent_score": 90,
                            "video_path": str(mkv),
                            "subtitle_path": str(vtt),
                        },
                    },
                    ev_cfg,
                    {},
                    ctx,
                )
            )
            self.assertFalse(ev_filtered["handled"])
            self.assertEqual(ev_filtered["reason"], "language_filtered")

            # Matching event remuxes Spanish VTT into the MKV!
            ev_ok = asyncio.run(
                self.plugin.on_event(
                    {
                        "type": "subtitle_downloaded",
                        "payload": {
                            "target": {"media_type": "episode", "id": 42},
                            "subtitle": {"language": "es", "hi": False, "forced": True},
                            "percent_score": 95,
                            "video_path": str(mkv),
                            "subtitle_path": str(vtt),
                        },
                    },
                    ev_cfg,
                    {},
                    ctx,
                )
            )
            self.assertTrue(ev_ok["handled"])
            self.assertTrue(ev_ok["changed"])
            self.assertEqual(ev_ok["status"], "remuxed")
            probe_ev = _ffprobe_json(mkv)
            sub_langs_ev = [s["tags"]["language"] for s in probe_ev["streams"] if s["codec_type"] == "subtitle"]
            self.assertEqual(sorted(sub_langs_ev), ["eng", "hun", "spa"])

    def test_sdk_conformance(self):
        from bazarr_plugin_sdk.testing import run_post_processor_conformance

        passed = run_post_processor_conformance(
            self.mod.MkvRemuxPlugin,
            samples={
                "validate": {"args": {"config": {}}},
                "contributions": {"args": {"config": {"auto_run_on_download": True}}},
                "options": {"args": {"field": "engine_preference", "config": {}}},
                "test": {"args": {"config": {"engine_preference": "auto"}}},
                "process": {
                    "args": {
                        "request": {
                            "content_b64": _b64(SAMPLE_SRT),
                            "format": "srt",
                            "language": "en",
                            "dry_run": True,
                            "config": {"engine_preference": "auto"},
                        }
                    }
                },
                "on_event": {"args": {"event": {"type": "subtitle_downloaded", "payload": {}}, "config": {}}},
                "run_action": {"args": {"action": "unknown", "config": {}}},
            },
        )
        self.assertTrue(passed)


if __name__ == "__main__":
    unittest.main()
