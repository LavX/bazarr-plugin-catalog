"""Manifest, settings, preview and download-event tests for plugins/ad_removal."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import signal
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "ad_removal"


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_SDK = _has_module("bazarr_plugin_sdk.post_processor.v1") and _has_module("bazarr_plugin_sdk.contributions")

DIALOGUE = "".join(
    f"{n}\n00:{n:02d}:00,000 --> 00:{n:02d}:02,000\nLine {n}.\n\n" for n in range(1, 30)
)
ADVERT = "30\n00:40:00,000 --> 00:40:02,000\nDownloaded from www.OpenSubtitles.org\n"
CLEAN = DIALOGUE[:-1]


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


class _FakeCtx:
    """The host side of ``host.subtitles.v1`` for one stored file."""

    def __init__(self, raw: bytes = b"", fmt: str = "srt") -> None:
        self.raw, self.fmt = raw, fmt
        self.calls: list[dict[str, Any]] = []

    def raise_if_cancelled(self) -> None:
        return None

    async def host_call(self, name: str, params: dict[str, Any], *, timeout=None, cancellable=True):
        assert name == "host.subtitles.v1", name
        self.calls.append(dict(params))
        if params["op"] == "read":
            return {
                "content_b64": _b64(self.raw), "format": self.fmt, "language": "hu", "hi": True, "forced": False,
                "file_version": "read-version",
            }
        return {"file_version": "new-version"}

    @property
    def writes(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["op"] == "write"]


def _load_plugin():
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    spec = importlib.util.spec_from_file_location("ad_removal_under_test", PLUGIN_DIR / "ad_removal.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _event(**payload: Any) -> dict[str, Any]:
    return {
        "type": "subtitle_downloaded",
        "events": ["subtitle_downloaded"],
        "payload": {
            "target": {"media_type": "movie", "id": 7},
            "subtitle": {"language": "hu", "hi": True, "forced": False},
            "file_version": "event-version",
            **payload,
        },
    }


class AdRemovalManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))

    def test_identity_and_what_it_may_do(self):
        manifest = self.manifest
        self.assertEqual(manifest["id"], "ad_removal")
        self.assertEqual(manifest["kind"], "post_processor")
        self.assertEqual(manifest["min_host_version"], "2.8.3")
        self.assertEqual(manifest["permissions"], [])
        self.assertEqual(manifest["endpoints"], [])
        self.assertEqual(manifest["requires"], ["host.subtitles.v1"])
        self.assertEqual(manifest["dependencies"], {"requirements": []})
        self.assertEqual(set(manifest["files"]), {"ad_engine.py", "ad_removal.py"})

    def test_both_settings_forms_agree(self):
        page = {f["key"]: f for s in self.manifest["settings_page"]["sections"] for f in s["fields"]}
        plain = {f["key"]: f for f in self.manifest["settings"]["fields"]}
        self.assertEqual({k: f["default"] for k, f in page.items()}, {k: f["default"] for k, f in plain.items()})
        self.assertEqual(
            {k: f["default"] for k, f in page.items()},
            {"auto_run_on_download": True, "remove_credits": False, "own_patterns": "", "exceptions": ""},
        )


@unittest.skipUnless(HAVE_SDK, "requires bazarr-plugin-sdk 0.3.0")
class AdRemovalPluginTests(unittest.TestCase):
    def setUp(self):
        self.plugin = _load_plugin().AdRemovalPlugin()

    def process(self, raw: bytes, fmt: str = "srt", config: dict[str, Any] | None = None, **request: Any):
        body = {"content_b64": _b64(raw), "format": fmt, "language": "hu", "config": config or {}, **request}
        return asyncio.run(self.plugin.process(body, _FakeCtx()))

    def handle(self, ctx: _FakeCtx, event: dict[str, Any] | None = None, **config: Any):
        return asyncio.run(self.plugin.on_event(event or _event(), config, {}, ctx))

    def test_it_runs_before_other_plugins_unless_switched_off(self):
        from bazarr_plugin_sdk.contributions import validate_contributions

        def normalize(raw):
            return validate_contributions("ad_removal", raw)

        for config in ({}, {"auto_run_on_download": True}):
            events = normalize(self.plugin.contributions(config))["events"]
            self.assertEqual(
                events,
                [{"event": "subtitle_downloaded", "priority": 40}, {"event": "subtitle_upgraded", "priority": 40}],
            )
        self.assertFalse(normalize(self.plugin.contributions({"auto_run_on_download": False}))["events"])

    def test_the_menu_action_offers_a_preview(self):
        action = self.plugin.contributions({})["subtitle_actions"][0]
        self.assertEqual((action["label"], action["op"]), ("Remove ads", "process"))
        self.assertTrue(action["supports_preview"])
        self.assertTrue(action["requires_existing_subtitle"])

    def test_a_preview_lists_what_would_go(self):
        result = self.process((DIALOGUE + ADVERT).encode(), dry_run=True)
        self.assertEqual(base64.b64decode(result["content_b64"]).decode(), CLEAN)
        self.assertEqual(result["content"], CLEAN)
        self.assertEqual(result["summary"], "Removed adverts from 1 of 30 cues.")
        self.assertEqual(result["warnings"], [])
        self.assertEqual(len(result["diff"]), 1)
        entry = result["diff"][0]
        self.assertEqual(entry["index"], 30)
        self.assertEqual(entry["before"], "Downloaded from www.OpenSubtitles.org")
        self.assertEqual(entry["after"], "")
        self.assertEqual(entry["action"], "drop")

    def test_a_clean_file_comes_back_unchanged(self):
        raw = b"\xef\xbb\xbf" + CLEAN.encode()
        result = self.process(raw)
        self.assertEqual(base64.b64decode(result["content_b64"]), raw)
        self.assertEqual(result["summary"], "No adverts found.")

    def test_another_plugin_saving_a_download_follows_the_download_setting(self):
        from bazarr_plugin_sdk.errors import PluginError

        with_ad, off = (DIALOGUE + ADVERT).encode(), {"auto_run_on_download": False}
        self.assertTrue(self.process(with_ad, automatic=True)["diff"])
        self.assertTrue(self.process(with_ad, config=off)["diff"])
        with self.assertRaises(PluginError):
            self.process(with_ad, config=off, automatic=True)

    def test_a_stored_file_without_adverts_is_not_saved_again(self):
        # The host saves, and backs up, whatever content comes back for a stored file. Backups are limited in
        # number, so a library run over clean files would push the useful ones out.
        stored = {"subtitle_ref": {"language": "hu"}, "dry_run": False}
        result = self.process(CLEAN.encode(), **stored)
        self.assertNotIn("content", result)
        self.assertNotIn("content_b64", result)
        self.assertEqual(result["summary"], "No adverts found.")
        self.assertIn("content_b64", self.process((DIALOGUE + ADVERT).encode(), **stored))

    def test_reaching_the_limit_is_explained(self):
        many = "".join(
            f"{n}\n00:{n:02d}:00,000 --> 00:{n:02d}:02,000\nwww.OpenSubtitles.org\n\n" for n in range(1, 12)
        )
        raw = (many + DIALOGUE.replace("00:", "01:", 1)).encode()
        result = self.process(raw)
        self.assertEqual(base64.b64decode(result["content_b64"]), raw)
        self.assertIn("Nothing was changed", result["summary"])
        self.assertEqual(result["warnings"], [result["summary"]])

    def test_a_file_that_is_not_utf8_keeps_its_other_bytes(self):
        body = CLEAN.replace("Line 3.", "Árvíztűrő tükörfúrógép…").encode("cp1250")
        result = self.process(body + b"\n" + ADVERT.encode("cp1250"))
        self.assertEqual(base64.b64decode(result["content_b64"]), body)
        self.assertNotIn("content", result)

    def test_utf16_stays_utf16(self):
        raw = (DIALOGUE + ADVERT).encode("utf-16")
        self.assertEqual(base64.b64decode(self.process(raw)["content_b64"]).decode("utf-16"), CLEAN)

    def test_a_download_with_an_advert_is_written_with_a_backup(self):
        ctx = _FakeCtx((DIALOGUE + ADVERT).encode())
        self.assertTrue(self.handle(ctx)["changed"])
        read, write = ctx.calls
        self.assertEqual(read["subtitle_ref"]["file_version"], "event-version")
        self.assertEqual(base64.b64decode(write["content_b64"]).decode(), CLEAN)
        self.assertEqual(write["expected_file_version"], "read-version")
        self.assertEqual((write["language"], write["hi"], write["forced"]), ("hu", True, False))
        self.assertIs(write["create_backup"], True)
        self.assertEqual(write["history_note"], "Removed adverts from 1 of 30 cues.")

    def test_a_clean_download_is_not_written(self):
        ctx = _FakeCtx(CLEAN.encode())
        self.assertFalse(self.handle(ctx)["changed"])
        self.assertEqual(ctx.writes, [])

    def test_nothing_is_read_when_it_should_not_run(self):
        for event, config in (
            (_event(), {"auto_run_on_download": False}),
            (_event(target={}), {}),
            ({"type": "media_imported", "payload": {}}, {}),
        ):
            ctx = _FakeCtx(ADVERT.encode())
            self.assertFalse(self.handle(ctx, event, **config)["handled"])
            self.assertEqual(ctx.calls, [])

    def test_the_settings_reach_the_engine(self):
        credit = "30\n00:29:30,000 --> 00:29:32,000\nSubtitles by Anna\n"
        raw = (DIALOGUE + credit).encode()
        self.assertEqual(self.process(raw)["diff"], [])
        self.assertEqual(len(self.process(raw, config={"remove_credits": True})["diff"]), 1)
        self.assertEqual(len(self.process(raw, config={"own_patterns": "foo bar\nby anna\n"})["diff"]), 1)
        both = {"remove_credits": True, "exceptions": "anna"}
        self.assertEqual(self.process(raw, config=both)["diff"], [])

    def test_a_bad_pattern_is_refused_when_saving(self):
        verdict = self.plugin.validate({"own_patterns": "/(oops/"})
        self.assertFalse(verdict["valid"])
        self.assertIn("/(oops/", verdict["errors"][0])
        self.assertTrue(self.plugin.validate({})["valid"])

    @unittest.skipUnless(hasattr(signal, "setitimer"), "needs a timer signal")
    def test_a_pattern_that_never_finishes_is_stopped(self):
        raw = (DIALOGUE + f"30\n00:40:00,000 --> 00:40:02,000\n{'a' * 40}!\n").encode()
        from bazarr_plugin_sdk.errors import PluginError

        before, started = signal.getsignal(signal.SIGALRM), time.monotonic()
        with mock.patch.dict(type(self.plugin).process.__globals__, MAX_SECONDS=0.2):
            with self.assertRaises(PluginError) as refused:
                self.process(raw, config={"own_patterns": "/(a+)+$/"})
        self.assertIn("take too long", str(refused.exception))
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(signal.getsignal(signal.SIGALRM), before)

    def test_an_unknown_format_is_refused(self):
        from bazarr_plugin_sdk.errors import PluginError

        with self.assertRaises(PluginError):
            self.process(b"x", fmt="sub")


if __name__ == "__main__":
    unittest.main()
