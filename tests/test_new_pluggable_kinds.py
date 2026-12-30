"""Tests and SDK conformance checks for offset_sync, vlm_ocr, webhook_notifier, and nfo_folder_source."""

from __future__ import annotations

import base64
import http.server
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for plugin_name in ("offset_sync", "vlm_ocr", "webhook_notifier", "nfo_folder_source"):
    plugin_dir = str(ROOT / "plugins" / plugin_name)
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)

from bazarr_plugin_sdk.testing import (  # noqa: E402
    LoopbackHost,
    run_media_source_conformance,
    run_notifier_conformance,
    run_ocr_engine_conformance,
    run_sync_engine_conformance,
)
from nfo_folder_source import NfoFolderSourcePlugin  # noqa: E402
from offset_sync import OffsetSyncPlugin, shift_subtitle_text  # noqa: E402
from vlm_ocr import VlmOcrPlugin, _build_srt  # noqa: E402
from webhook_notifier import WebhookNotifierPlugin  # noqa: E402


class _MockHttpServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        self.received: list[tuple[str, str, dict, bytes]] = []
        super().__init__(("127.0.0.1", 0), _MockHandler)
        self.port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def close_server(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)


class _MockHandler(http.server.BaseHTTPRequestHandler):
    def _write_json(self, status: int, data: dict) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self.server.received.append(("GET", self.path, dict(self.headers), b""))  # type: ignore[attr-defined]
        if self.path.endswith("/models"):
            self._write_json(200, {"data": [{"id": "qwen2.5vl"}]})
        else:
            self._write_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        self.server.received.append(("POST", self.path, dict(self.headers), body))  # type: ignore[attr-defined]
        if self.path.endswith("/chat/completions"):
            self._write_json(200, {"choices": [{"message": {"content": "Recognized subtitle line"}}]})
        elif self.path.startswith("/hook"):
            self._write_json(200, {"ok": True})
        else:
            self._write_json(404, {"error": "not_found"})

    def log_message(self, format: str, *args: object) -> None:
        return


class TestOffsetSyncPlugin(unittest.TestCase):
    def test_shift_and_fps_stretch(self) -> None:
        sample = "1\n00:00:01,000 --> 00:00:03,000\nHello\n"
        shifted, count = shift_subtitle_text(sample, fmt="srt", offset_ms=500, fps_ratio=1.0)
        self.assertEqual(count, 1)
        self.assertIn("00:00:01,500 --> 00:00:03,500", shifted)

        vtt_short = "WEBVTT\n\n00:01.000 --> 00:03.000\nShort VTT cue\n"
        vtt_shifted, vtt_count = shift_subtitle_text(vtt_short, fmt="vtt", offset_ms=500, fps_ratio=1.0)
        self.assertEqual(vtt_count, 1)
        self.assertIn("00:00:01.500 --> 00:00:03.500", vtt_shifted)

        with LoopbackHost(OffsetSyncPlugin, kind="sync_engine") as host:
            host.wait_ready(5.0)
            fps_sample = "1\n00:01:40,000 --> 00:01:42,000\nAt 100s\n"
            resp = host.request(
                "sync",
                {"request": {"content": fps_sample, "format": "srt", "source_fps": 24, "target_fps": 25}},
                wait=5.0,
            )
            self.assertTrue(resp.ok)
            self.assertEqual(resp.value["fps_ratio"], 0.96)
            self.assertIn("00:01:36,000 --> 00:01:37,920", resp.value["content"])

    def test_rejects_nan_and_invalid_base64(self) -> None:
        with LoopbackHost(OffsetSyncPlugin, kind="sync_engine") as host:
            host.wait_ready(5.0)
            bad_b64 = host.request("sync", {"request": {"content_b64": "!!!not-base64!!!", "format": "srt"}}, wait=5.0)
            self.assertFalse(bad_b64.ok)
            self.assertEqual(bad_b64.code, "invalid_config")
            bad_offset = host.request("sync", {"request": {"content": "", "offset_ms": "nan"}}, wait=5.0)
            self.assertFalse(bad_offset.ok)
            self.assertEqual(bad_offset.code, "invalid_config")
            bad_fps = host.request("sync", {"request": {"content": "", "source_fps": "nan"}}, wait=5.0)
            self.assertFalse(bad_fps.ok)
            self.assertEqual(bad_fps.code, "invalid_config")

    def test_conformance_and_loopback(self) -> None:
        sample = "1\n00:00:01,000 --> 00:00:02,000\nLine one\n"
        run_sync_engine_conformance(
            OffsetSyncPlugin,
            samples={
                "test": {"args": {"config": {"default_offset_ms": 0}}},
                "sync": {"args": {"request": {"content": sample, "format": "srt", "offset_ms": 250}}},
            },
        )
        with LoopbackHost(OffsetSyncPlugin, kind="sync_engine") as host:
            host.wait_ready(5.0)
            resp = host.request(
                "sync",
                {"request": {"content": sample, "format": "srt", "offset_ms": 250, "config": {}}},
                wait=5.0,
            )
            self.assertTrue(resp.ok)
            self.assertEqual(resp.value["cues_adjusted"], 1)
            self.assertIn("00:00:01,250 --> 00:00:02,250", resp.value["content"])


class TestVlmOcrPlugin(unittest.TestCase):
    def test_build_srt_skips_empty_cues_without_number_gaps(self) -> None:
        srt = _build_srt(
            [
                {"start_ms": 0, "end_ms": 1000, "text": "   "},
                {"start_ms": 1000, "end_ms": 2000, "text": "First"},
                {"start_ms": 2000, "end_ms": 3000, "text": ""},
                {"start_ms": 3000, "end_ms": 4000, "text": "Second"},
            ]
        )
        self.assertTrue(srt.startswith("1\n00:00:01,000 --> 00:00:02,000\nFirst\n"))
        self.assertIn("\n2\n00:00:03,000 --> 00:00:04,000\nSecond\n", srt)

    def test_conformance_and_recognition(self) -> None:
        srv = _MockHttpServer()
        try:
            endpoint = f"http://127.0.0.1:{srv.port}/v1"
            fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
            run_ocr_engine_conformance(
                VlmOcrPlugin,
                samples={
                    "test": {
                        "args": {"config": {"endpoint_url": endpoint, "model": "qwen2.5vl"}},
                        "secrets": {"api_key": "ocr-secret-token"},
                    },
                    "recognize": {
                        "args": {
                            "request": {
                                "config": {"endpoint_url": endpoint, "model": "qwen2.5vl"},
                                "language": "en",
                                "frames": [
                                    {"start_ms": 1000, "end_ms": 3000, "image_b64": fake_png, "mime_type": "image/png"}
                                ],
                            }
                        },
                        "secrets": {"api_key": "ocr-secret-token"},
                    },
                },
            )
            with LoopbackHost(VlmOcrPlugin, kind="ocr_engine") as host:
                host.wait_ready(5.0)
                resp = host.request(
                    "recognize",
                    {
                        "request": {
                            "config": {"endpoint_url": endpoint, "model": "qwen2.5vl"},
                            "language": "en",
                            "frames": [{"start_ms": 1000, "end_ms": 3000, "image_b64": fake_png}],
                        }
                    },
                    secrets={"api_key": "ocr-secret-token"},
                    wait=5.0,
                )
                self.assertTrue(resp.ok)
                self.assertIn("Recognized subtitle line", resp.value["content"])
        finally:
            srv.close_server()


class TestWebhookNotifierPlugin(unittest.TestCase):
    def test_conformance_and_delivery(self) -> None:
        srv = _MockHttpServer()
        try:
            hook_url = f"http://127.0.0.1:{srv.port}/hook"
            run_notifier_conformance(
                WebhookNotifierPlugin,
                samples={
                    "test": {
                        "args": {"config": {"payload_format": "discord"}},
                        "secrets": {"webhook_url": hook_url, "auth_token": "hook-secret-token"},
                    },
                    "send": {
                        "args": {
                            "request": {
                                "title": "Subtitle Downloaded",
                                "message": "English downloaded",
                                "config": {"payload_format": "json"},
                            }
                        },
                        "secrets": {"webhook_url": hook_url, "auth_token": "hook-secret-token"},
                    },
                },
            )
            post_calls = [item for item in srv.received if item[0] == "POST" and item[1] == "/hook"]
            self.assertGreaterEqual(len(post_calls), 2)
            self.assertEqual(post_calls[0][2].get("Authorization"), "Bearer hook-secret-token")

            with LoopbackHost(WebhookNotifierPlugin, kind="notifier") as host:
                host.wait_ready(5.0)
                ntfy_resp = host.request(
                    "send",
                    {
                        "request": {
                            "title": "字幕ダウンロード完了",
                            "message": "Japanese subtitle ready",
                            "config": {"payload_format": "ntfy"},
                        }
                    },
                    secrets={"webhook_url": hook_url},
                    wait=5.0,
                )
                self.assertTrue(ntfy_resp.ok)
                self.assertTrue(ntfy_resp.value["ok"])
                last_headers = srv.received[-1][2]
                self.assertTrue(last_headers.get("Title", "").startswith("=?utf-8?"))
        finally:
            srv.close_server()


class TestNfoFolderSourcePlugin(unittest.TestCase):
    def test_conformance_and_nfo_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            movie = root / "Example Film (2025).mkv"
            movie.write_bytes(b"")
            (root / "Example Film (2025).nfo").write_text(
                "<movie><title>Example Film</title><year>2025</year><imdbid>tt1234567</imdbid></movie>",
                encoding="utf-8",
            )
            outside = Path(tempfile.mkdtemp())
            try:
                escape = outside / "secret.mkv"
                escape.write_bytes(b"")
                (root / "escape.mkv").symlink_to(escape)

                run_media_source_conformance(
                    NfoFolderSourcePlugin,
                    samples={
                        "test": {"args": {"config": {"roots": str(root)}}},
                        "list_items": {"args": {"request": {"config": {"roots": str(root)}}}},
                    },
                )
                with LoopbackHost(NfoFolderSourcePlugin, kind="media_source") as host:
                    host.wait_ready(5.0)
                    resp = host.request(
                        "list_items",
                        {"request": {"config": {"roots": str(root)}}},
                        wait=5.0,
                    )
                    self.assertTrue(resp.ok)
                    items = resp.value["items"]
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["title"], "Example Film")
                    self.assertEqual(items[0]["imdb_id"], "tt1234567")
                    self.assertEqual(items[0]["media_type"], "movie")
            finally:
                for p in outside.iterdir():
                    p.unlink()
                outside.rmdir()
