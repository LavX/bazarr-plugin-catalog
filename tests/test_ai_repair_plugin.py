"""Unit, manifest, and conformance tests for plugins/ai_repair."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "ai_repair"

def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_PYSUBS2 = _has_module("pysubs2")
HAVE_SDK_V2 = (
    _has_module("bazarr_plugin_sdk.post_processor.v1")
    and _has_module("bazarr_plugin_sdk.contributions")
    and _has_module("bazarr_plugin_sdk.spillover")
)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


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
            raise AssertionError(f"unexpected host_call: {name}")
        return handler(dict(params))


def _load_module():
    if not HAVE_SDK_V2:
        raise unittest.SkipTest("requires bazarr-plugin-sdk 0.2.0")
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    spec = importlib.util.spec_from_file_location("ai_repair_test_mod", PLUGIN_DIR / "ai_repair.py")
    assert spec and spec.loader
    mod = types.ModuleType("ai_repair_test_mod")
    spec.loader.exec_module(mod)
    return mod


class AiRepairManifestTests(unittest.TestCase):
    def test_manifest_fields_and_parity(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["id"], "ai_repair")
        self.assertEqual(manifest["version"], "0.1.1")
        self.assertEqual(manifest["kind"], "post_processor")
        self.assertEqual(manifest["kind_api"], "bazarr.post_processor.v1")
        self.assertEqual(manifest["min_host_version"], "2.8.3")
        self.assertNotIn("extends", manifest)
        self.assertEqual(
            manifest["requires"],
            ["host.ai_transform.v1", "host.plugins.v1", "host.subtitles.v1"],
        )
        self.assertEqual(manifest["provides"], ["subtitle.repair.v1"])
        self.assertEqual(manifest["permissions"], [])
        self.assertEqual(manifest["platforms"], ["any"])
        self.assertEqual(manifest["python_tags"], ["py3"])
        self.assertEqual(manifest["runtime"], {"artifact": "python", "process": "worker"})
        reqs = manifest["dependencies"]["requirements"]
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["name"], "pysubs2")
        self.assertEqual(reqs[0]["version"], "1.9.1")
        self.assertEqual(
            reqs[0]["hashes"],
            ["sha256:4210ebedc54e8272e741fc5888a1721f74056bbd91b7aac7cc90b6559cd055b4"],
        )

        page_fields = {f["key"]: f for s in manifest["settings_page"]["sections"] for f in s["fields"]}
        settings_fields = {f["key"]: f for f in manifest["settings"]["fields"]}
        self.assertEqual(set(page_fields), set(settings_fields))
        for dyn_key in ("connection_id", "model_override"):
            self.assertEqual(page_fields[dyn_key]["type"], "choice")
            self.assertEqual(page_fields[dyn_key]["options_op"], "options")
            self.assertNotIn("options", page_fields[dyn_key])
            self.assertEqual(settings_fields[dyn_key]["type"], "options")


@unittest.skipUnless(HAVE_PYSUBS2 and HAVE_SDK_V2, "requires pysubs2 and bazarr-plugin-sdk 0.2.0")
class AiRepairBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()
        cls.plugin = cls.mod.AiRepairPlugin()

    def test_describe_validate_and_contributions(self):
        desc = self.plugin.describe()
        self.assertTrue(desc["supports_preview"])
        self.assertEqual(desc["formats"], ["srt", "ass", "ssa", "vtt"])

        off = self.plugin.contributions({"auto_run_on_download": False})
        self.assertNotIn("events", off)
        self.assertEqual(off["subtitle_actions"][0]["id"], "repair")
        self.assertTrue(off["subtitle_actions"][0]["supports_preview"])

        on = self.plugin.contributions({"auto_run_on_download": True})
        self.assertEqual(
            on["events"],
            [{"event": "subtitle_downloaded", "priority": 50}, {"event": "subtitle_upgraded", "priority": 50}],
        )

        ok = self.plugin.validate({"profile": "asr_cleanup", "auto_run_min_score": 20, "auto_run_max_score": 80})
        self.assertTrue(ok["valid"])
        bad = self.plugin.validate({"connection_id": "abc", "auto_run_min_score": 90, "auto_run_max_score": 10, "auto_run_media_types": "bogus"})
        self.assertFalse(bad["valid"])
        self.assertGreaterEqual(len(bad["errors"]), 3)

    def test_options_and_test_delegate_without_spending_tokens(self):
        def handler(params: dict[str, Any]) -> dict[str, Any]:
            if params["op"] == "list_connections":
                return {
                    "connections": [
                        {"id": "1", "label": "OpenRouter", "enabled": True},
                        {"id": "2", "label": "Disabled", "enabled": False},
                    ]
                }
            if params["op"] == "list_models":
                return {"models": [{"value": "openai/example-model", "label": "Example Model"}]}
            raise AssertionError(params["op"])

        ctx = _FakeCtx(handlers={"host.ai_transform.v1": handler})
        conns = asyncio.run(self.plugin.options("connection_id", {}, {}, ctx))
        self.assertEqual([c["value"] for c in conns], ["", "1", "2"])
        self.assertEqual(asyncio.run(self.plugin.options("model_override", {}, {}, ctx)), [])
        models = asyncio.run(self.plugin.options("model_override", {"connection_id": "1"}, {}, ctx))
        self.assertEqual(models, [{"value": "openai/example-model", "label": "Example Model"}])
        self.assertEqual(asyncio.run(self.plugin.options("unknown", {}, {}, ctx)), [])

        self.assertTrue(asyncio.run(self.plugin.test({}, {}, ctx))["ok"])
        self.assertTrue(asyncio.run(self.plugin.test({"connection_id": "1"}, {}, ctx))["ok"])
        self.assertFalse(asyncio.run(self.plugin.test({"connection_id": "2"}, {}, ctx))["ok"])
        self.assertFalse(asyncio.run(self.plugin.test({"connection_id": "99"}, {}, ctx))["ok"])

        empty_ctx = _FakeCtx(handlers={"host.ai_transform.v1": lambda _p: {"connections": []}})
        self.assertFalse(asyncio.run(self.plugin.test({}, {}, empty_ctx))["ok"])

    def test_tag_shielding_srt_html_and_ass_preservation(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:03,000\n"
            '<i>hello</i> <b>world</b> <u>u</u> <s>s</s> <font color="#ff0000">red</font>\n'
            "second line\n"
        )
        seen_lines: list[str] = []

        def handler(params: dict[str, Any]) -> dict[str, Any]:
            seen_lines.extend(params["lines"])
            return {"lines": [line.replace("hello", "Hello").replace("world", "world!") for line in params["lines"]], "model": "m1"}

        ctx = _FakeCtx(handlers={"host.ai_transform.v1": handler})
        res = asyncio.run(self.plugin.process({"content_b64": _b64(srt), "format": "srt", "language": "en", "dry_run": True}, ctx))
        self.assertEqual(len(ctx.calls), 1)
        self.assertIn("[[T0]]hello[[T1]]", seen_lines[0])
        self.assertIn("<i>Hello</i>", res["content"])
        self.assertIn("<b>world!</b>", res["content"])
        self.assertIn('<font color="#ff0000">red</font>', res["content"])
        self.assertEqual(len(res["diff"]), 1)
        self.assertEqual(res["diff"][0]["action"], "replace")
        self.assertEqual(res["stats"]["modified_cues"], 1)

        ass = (
            "[Script Info]\nTitle: KeepMe\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname\nStyle: Default,Arial\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,do not touch\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8\\i1}hello{\\i0}\n\n"
            "[Fonts]\nfontname: test.ttf\nABCD\n"
        )
        seen_lines.clear()
        ctx_ass = _FakeCtx(handlers={"host.ai_transform.v1": handler})
        res_ass = asyncio.run(self.plugin.process({"content_b64": _b64(ass), "format": "ass", "language": "en"}, ctx_ass))
        self.assertEqual(seen_lines, ["[[T0]]hello[[T1]]"])
        self.assertIn("do not touch", res_ass["content"])
        self.assertIn("{\\an8\\i1}Hello{\\i0}", res_ass["content"])
        self.assertIn("[Fonts]", res_ass["content"])

    def test_vtt_and_ssa_round_trip(self):
        vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<i>hi there</i>\n"
        ctx = _FakeCtx(handlers={"host.ai_transform.v1": lambda p: {"lines": [l.replace("hi", "Hi") for l in p["lines"]]}})
        res = asyncio.run(self.plugin.process({"content": vtt, "format": "vtt", "language": "en"}, ctx))
        self.assertIn("<i>Hi there</i>", res["content"])

    def test_repeat_loop_prepass(self):
        flagged = self.mod.detect_repeat_loops(["Hello.", "hello!", "HELLO", "Other", "Other"])
        self.assertEqual(flagged, {0, 1, 2})

        six_x = " ".join(["thank you"] * 6)
        five_x = " ".join(["thank you"] * 5)
        self.assertEqual(self.mod.detect_repeat_loops([six_x, five_x]), {0})

    def test_spillover_over_512_kib(self):
        from bazarr_plugin_sdk.context import ENV_TEMP_DIR, PluginContext

        big_line = "Hello world. " * 20  # 260 chars
        cues = []
        for i in range(1, 2400):
            s = i * 2
            cues.append(f"{i}\n00:{s // 60:02d}:{s % 60:02d},000 --> 00:{(s + 1) // 60:02d}:{(s + 1) % 60:02d},000\n{big_line}\n")
        srt = "\n".join(cues)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            wire_calls: list[tuple[str, dict[str, Any]]] = []

            class _FakeOp:
                op = "process"
                deadline_ms = None
                cancelled = threading.Event()

                def call(self, name: str, params: dict[str, Any], *, timeout=None, cancellable=True):
                    wire_calls.append((name, dict(params)))
                    self.assert_name = name
                    fname = params.get("payload_file")
                    assert isinstance(fname, str) and fname.endswith(".json")
                    assert "lines" not in params
                    data = json.loads((tdir / fname).read_text(encoding="utf-8"))
                    out = [line.replace("world", "bazarr", 1) for line in data["lines"]]
                    (tdir / "transform_out.json").write_text(json.dumps({"lines": out}), encoding="utf-8")
                    return {"result_file": "transform_out.json", "model": "big"}

            with mock.patch.dict(os.environ, {ENV_TEMP_DIR: str(tdir)}):
                ctx = PluginContext(_FakeOp(), kind_api="bazarr.post_processor.v1", heartbeat_interval=15.0)
                res = asyncio.run(self.plugin.process({"content_b64": _b64(srt), "format": "srt", "language": "en"}, ctx))
            self.assertEqual(len(wire_calls), 1)
            self.assertEqual(wire_calls[0][0], "host.ai_transform.v1")
            self.assertEqual(res["stats"]["modified_cues"], 2399)
            self.assertIn("Hello bazarr.", res["content"])

    def test_drop_sentinels_and_drop_cap(self):
        from bazarr_plugin_sdk.errors import PluginError

        cues = [f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\nLine {i}\n" for i in range(1, 21)]
        srt = "\n".join(cues)

        def drop_one(params: dict[str, Any]) -> dict[str, Any]:
            lines = list(params["lines"])
            lines[2] = "[[DROP:hallucination]]"
            return {"lines": lines}

        def drop_two(params: dict[str, Any]) -> dict[str, Any]:
            lines = list(params["lines"])
            lines[2] = "[[DROP:hallucination]]"
            lines[5] = "[[DROP:repeat_loop]]"
            return {"lines": lines}

        # Disabled by default -> rejected
        ctx = _FakeCtx(handlers={"host.ai_transform.v1": drop_one})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.process({"content": srt, "format": "srt"}, ctx))
        self.assertEqual(cm.exception.reason, "validation_failed")

        # allow_hallucination_drop=True without strip_hallucinations -> rejected and not prompted
        seen_prompts: list[str] = []

        def drop_one_record(params: dict[str, Any]) -> dict[str, Any]:
            seen_prompts.append(params["system_prompt"])
            return drop_one(params)

        ctx_no_pass = _FakeCtx(handlers={"host.ai_transform.v1": drop_one_record})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.process(
                    {
                        "content": srt,
                        "format": "srt",
                        "config": {"profile": "asr_cleanup", "allow_hallucination_drop": True, "max_cue_drop_pct": 5},
                    },
                    ctx_no_pass,
                )
            )
        self.assertEqual(cm.exception.reason, "validation_failed")
        self.assertIn("Never drop a cue", seen_prompts[0])

        # Enabled with strip_hallucinations active, 1/20 = 5% <= 5% -> allowed
        drop_cfg = {"profile": "whisper_hallucination", "allow_hallucination_drop": True, "max_cue_drop_pct": 5}
        res = asyncio.run(self.plugin.process({"content": srt, "format": "srt", "config": drop_cfg}, ctx))
        self.assertEqual(res["stats"]["dropped_cues"], 1)
        self.assertNotIn("Line 3", res["content"])
        self.assertEqual(res["diff"][0]["action"], "drop")
        self.assertEqual(res["diff"][0]["reason"], "hallucination")

        # 2/20 = 10% > 5% -> rejected
        ctx2 = _FakeCtx(handlers={"host.ai_transform.v1": drop_two})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.process({"content": srt, "format": "srt", "config": drop_cfg}, ctx2))
        self.assertEqual(cm.exception.reason, "validation_failed")

    def test_integrity_gate_rejections(self):
        from bazarr_plugin_sdk.errors import BUDGET_EXCEEDED, TIMEOUT, PluginError

        srt_tag = "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello world</i>\n"
        srt_en = "1\n00:00:01,000 --> 00:00:02,000\nHello wonderful world of testing\n"
        cases = [
            ("missing placeholder", srt_tag, "en", {}, ["Hello world"]),
            ("invented html", srt_tag, "en", {}, ["[[T0]]<script>x</script>[[T1]]"]),
            ("invented ass", srt_tag, "en", {}, ["[[T0]]{\\b1}Hello[[T1]]"]),
            ("empty output", srt_en, "en", {}, ["   "]),
            ("control char", srt_en, "en", {}, ["Hello\x07world"]),
            ("bidi char", srt_en, "en", {}, ["Hello\u202eworld"]),
            ("length cap", srt_en, "en", {"max_length_ratio": 2.0}, ["x" * 201]),
            ("script drift", srt_en, "en", {}, ["Привет замечательный мир тестирования"]),
            ("malformed sentinel", srt_en, "en", {"allow_hallucination_drop": True}, ["[[DROP:unknown]]"]),
        ]
        for label, srt, lang, cfg, reply_lines in cases:
            with self.subTest(label=label):
                ctx = _FakeCtx(handlers={"host.ai_transform.v1": lambda _p, rl=reply_lines: {"lines": rl}})
                with self.assertRaises(PluginError) as cm:
                    asyncio.run(self.plugin.process({"content": srt, "format": "srt", "language": lang, "config": cfg}, ctx))
                self.assertEqual(cm.exception.reason, "validation_failed")

        # Auto language skips script drift
        ctx_auto = _FakeCtx(handlers={"host.ai_transform.v1": lambda _p: {"lines": ["Привет замечательный мир тестирования"]}})
        asyncio.run(self.plugin.process({"content": srt_en, "format": "srt", "language": "auto"}, ctx_auto))

        # budget_exceeded maps to BUDGET_EXCEEDED
        def fail_budget(_p):
            raise PluginError("internal", "cap reached", reason="budget_exceeded")

        ctx_b = _FakeCtx(handlers={"host.ai_transform.v1": fail_budget})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.process({"content": srt_en, "format": "srt"}, ctx_b))
        self.assertEqual(cm.exception.code, BUDGET_EXCEEDED)
        self.assertEqual(cm.exception.reason, "budget_exceeded")

        # Expired remaining_deadline raises TIMEOUT before calling host_call
        ctx_dead = _FakeCtx(remaining_deadline=0.0)
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.process({"content": srt_en, "format": "srt"}, ctx_dead))
        self.assertEqual(cm.exception.code, TIMEOUT)
        self.assertEqual(ctx_dead.calls, [])

    def test_timing_cps_bounded_and_locked_by_default(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:01,300\nThis is a fast line of text.\n\n"
            "2\n00:00:01,200 --> 00:00:02,000\nOverlapping cue.\n\n"
            "3\n00:00:10,000 --> 00:00:18,000\nToo long cue.\n"
        )
        # Custom profile with only timing enabled skips LLM call completely
        ctx = _FakeCtx()
        res = asyncio.run(
            self.plugin.process(
                {
                    "content": srt,
                    "format": "srt",
                    "config": {
                        "profile": "custom",
                        "fix_punctuation_casing": False,
                        "fix_timing_cps": True,
                        "preserve_timestamps": False,
                        "target_max_cps": 20,
                        "max_timing_shift_ms": 500,
                    },
                },
                ctx,
            )
        )
        self.assertEqual(ctx.calls, [])
        import pysubs2

        parsed = pysubs2.SSAFile.from_string(res["content"], format_="srt")
        orig = pysubs2.SSAFile.from_string(srt, format_="srt")
        for o, n in zip(orig.events, parsed.events):
            self.assertLess(n.start, n.end)
            self.assertLessEqual(abs(n.start - o.start), 500)
            self.assertLessEqual(abs(n.end - o.end), 500)
        for prev, nxt in zip(parsed.events, parsed.events[1:]):
            self.assertLessEqual(prev.end, nxt.start)
        self.assertGreaterEqual(parsed.events[0].end - parsed.events[0].start, 700)
        self.assertLess(parsed.events[2].end - parsed.events[2].start, 8000)

        # Locked when fix_timing_cps is False
        ctx2 = _FakeCtx(handlers={"host.ai_transform.v1": lambda p: {"lines": p["lines"]}})
        res2 = asyncio.run(self.plugin.process({"content": srt, "format": "srt", "config": {"profile": "asr_cleanup"}}, ctx2))
        self.assertEqual(res2["content"], srt)
        self.assertEqual(res2["stats"]["retimed_cues"], 0)

        # preserve_timestamps=True (default) overrides formatting_timing preset and warns
        res3 = asyncio.run(
            self.plugin.process(
                {"content": srt, "format": "srt", "config": {"profile": "formatting_timing", "preserve_timestamps": True}},
                ctx2,
            )
        )
        self.assertEqual(res3["stats"]["retimed_cues"], 0)
        self.assertTrue(any("preserve_timestamps" in w for w in res3["warnings"]))

    def test_review_fixes_encoding_output_mode_ass_tags_and_spillover(self):
        import base64 as _base64
        from bazarr_plugin_sdk.errors import PluginError

        # Invalid UTF-8 bytes rejected strictly without silent replacement
        ctx = _FakeCtx()
        bad_b64 = _base64.b64encode(b"\xff\xfenot utf8").decode("ascii")
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.process({"content_b64": bad_b64, "format": "srt"}, ctx))
        self.assertEqual(cm.exception.reason, "invalid_encoding")

        # keep_original_and_save_copy emits output_mode + output_suffix on process and on_event
        srt = "1\n00:00:01,000 --> 00:00:02,000\nhello world\n"
        ctx_copy = _FakeCtx(handlers={"host.ai_transform.v1": lambda p: {"lines": [l.capitalize() for l in p["lines"]]}})
        res_copy = asyncio.run(
            self.plugin.process(
                {"content": srt, "format": "srt", "config": {"default_output_mode": "keep_original_and_save_copy"}},
                ctx_copy,
            )
        )
        self.assertEqual(res_copy.get("output_mode"), "keep_original_and_save_copy")
        self.assertEqual(res_copy.get("output_suffix"), "repaired")

        res_empty = asyncio.run(
            self.plugin.process(
                {"content": "", "format": "srt", "config": {"default_output_mode": "keep_original_and_save_copy"}},
                ctx,
            )
        )
        self.assertEqual(res_empty.get("output_mode"), "keep_original_and_save_copy")
        self.assertEqual(res_empty.get("output_suffix"), "repaired")

        ctx_ev = _FakeCtx(
            handlers={
                "host.subtitles.v1": lambda p: (
                    {"content_b64": _b64(srt), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": "v1"}
                    if p["op"] == "read"
                    else {"file_version": "v2"}
                ),
                "host.ai_transform.v1": lambda p: {"lines": [l.capitalize() for l in p["lines"]]},
            }
        )
        ev = {
            "type": "subtitle_downloaded",
            "events": ["subtitle_downloaded"],
            "payload": {
                "target": {"media_type": "movie", "id": 7},
                "subtitle": {"language": "en", "hi": False, "forced": False},
                "provider_traits": {"generated_subtitle": False, "skip_auto_translate": False},
                "file_version": "v1",
            },
        }
        ev_res = asyncio.run(
            self.plugin.on_event(
                ev,
                {"auto_run_on_download": True, "default_output_mode": "keep_original_and_save_copy"},
                {},
                ctx_ev,
            )
        )
        self.assertTrue(ev_res["changed"])
        write_payload = ctx_ev.calls[-1][1]
        self.assertEqual(write_payload.get("output_mode"), "keep_original_and_save_copy")
        self.assertEqual(write_payload.get("output_suffix"), "repaired")

        # auto_run_skip_upgrade checks ev_list even when type is subtitle_downloaded and is_upgrade is False
        ctx_up = _FakeCtx()
        ev_up = {**ev, "events": ["subtitle_downloaded", "subtitle_upgraded"]}
        up_res = asyncio.run(
            self.plugin.on_event(ev_up, {"auto_run_on_download": True, "auto_run_skip_upgrade": True}, {}, ctx_up)
        )
        self.assertFalse(up_res["handled"])
        self.assertEqual(up_res["reason"], "upgrade")

        # preserve_formatting_tags=False still rejects invented ASS override blocks
        ctx_ass = _FakeCtx(handlers={"host.ai_transform.v1": lambda _p: {"lines": ["{\\b1}hello world"]}})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.process(
                    {"content": srt, "format": "srt", "config": {"preserve_formatting_tags": False}},
                    ctx_ass,
                )
            )
        self.assertEqual(cm.exception.reason, "validation_failed")

        # Non-ASCII digit connection_id rejected
        self.assertFalse(self.plugin.validate({"connection_id": "١٢٣"})["valid"])

        # Non-positive / non-finite timeout rejected
        ctx_t = _FakeCtx(handlers={"host.ai_transform.v1": lambda p: {"lines": p["lines"]}})
        for bad_timeout in (0, -5, float("nan"), float("inf"), True):
            with self.subTest(bad_timeout=bad_timeout):
                with self.assertRaises(PluginError) as cm:
                    asyncio.run(self.plugin.process({"content": srt, "format": "srt", "timeout": bad_timeout}, ctx_t))
                self.assertEqual(cm.exception.reason, "invalid_input")
        self.assertEqual(ctx_t.calls, [])

        # Case-insensitive ASS extra section with trailing whitespace preserved
        ass_lc = (
            "[Script Info]\nTitle: KeepMe\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname\nStyle: Default,Arial\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,hello\n\n"
            "[graphics]   \nfilename: pic.png\nABCD\n"
        )
        res_lc = asyncio.run(self.plugin.process({"content": ass_lc, "format": "ass"}, ctx_copy))
        self.assertIn("[graphics]", res_lc["content"].lower())

        # Spillover hardening is delegated to bazarr_plugin_sdk.spillover
        from bazarr_plugin_sdk import spillover

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            real = tdir / "real.json"
            real.write_text('{"content":"ok"}', encoding="utf-8")
            link = tdir / "link.json"
            os.symlink(real, link)
            with self.assertRaises(spillover.SpilloverError):
                spillover.read_json(tdir, "link.json", field="content_file")
            nan_file = tdir / "nan.json"
            nan_file.write_text('{"x": NaN}', encoding="utf-8")
            with self.assertRaises(spillover.SpilloverError):
                spillover.read_json(tdir, "nan.json", field="content_file")

    def test_on_event_filtering_and_write_round_trip(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nhello world\n"
        base_event = {
            "type": "subtitle_downloaded",
            "events": ["subtitle_downloaded"],
            "payload": {
                "target": {"media_type": "movie", "id": 7, "arr_instance_id": 1},
                "subtitle": {"language": "eng", "hi": False, "forced": False},
                "provider": "opensubtitles",
                "provider_traits": {"generated_subtitle": False, "skip_auto_translate": False, "host_workflow": False},
                "percent_score": 85.0,
                "is_upgrade": False,
                "is_manual": False,
                "file_version": "1:2:3:4:5",
            },
        }
        base_cfg = {
            "auto_run_on_download": True,
            "auto_run_languages": "en, hu",
            "auto_run_media_types": "movie",
            "auto_run_min_score": 50,
            "auto_run_max_score": 95,
            "auto_run_skip_generated": True,
            "auto_run_skip_manual": True,
            "auto_run_skip_upgrade": True,
            "create_backup": True,
        }

        def make_ctx(edited: bool = True):
            def sub_handler(p):
                if p["op"] == "read":
                    return {"content_b64": _b64(srt), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": "1:2:3:4:5"}
                if p["op"] == "write":
                    return {"file_version": "1:2:3:4:6"}
                raise AssertionError(p)

            def ai_handler(p):
                return {"lines": [l.replace("hello", "Hello") if edited else l for l in p["lines"]]}

            return _FakeCtx(handlers={"host.subtitles.v1": sub_handler, "host.ai_transform.v1": ai_handler})

        # Disabled
        r = asyncio.run(self.plugin.on_event(base_event, {**base_cfg, "auto_run_on_download": False}, {}, make_ctx()))
        self.assertFalse(r["handled"])

        # Filter checks
        skip_cases = [
            ("generated", {"provider_traits": {"generated_subtitle": True}}),
            ("skip_auto_translate", {"provider_traits": {"skip_auto_translate": True}}),
            ("manual", {"is_manual": True}),
            ("upgrade", {"is_upgrade": True}),
            ("language", {"subtitle": {"language": "fra", "hi": False, "forced": False}}),
            ("media_type", {"target": {"media_type": "episode", "id": 7}}),
            ("score_low", {"percent_score": 20.0}),
            ("score_high", {"percent_score": 99.0}),
        ]
        for label, patch in skip_cases:
            with self.subTest(label=label):
                ev = {"type": "subtitle_downloaded", "events": ["subtitle_downloaded"], "payload": {**base_event["payload"], **patch}}
                ctx = make_ctx()
                out = asyncio.run(self.plugin.on_event(ev, base_cfg, {}, ctx))
                self.assertFalse(out["handled"])
                self.assertEqual(ctx.calls, [])

        # A variant in the filter means Bazarr's own code for it, and not the plain language
        for wanted, language, handled in (("pt-BR", "pb", True), ("pt-BR", "pt", False), ("pt", "pb", False)):
            with self.subTest(wanted=wanted, language=language):
                ev = {**base_event, "payload": {**base_event["payload"], "subtitle": {"language": language}}}
                out = asyncio.run(self.plugin.on_event(ev, {**base_cfg, "auto_run_languages": wanted}, {}, make_ctx()))
                self.assertEqual(out["handled"], handled)

        # Unchanged skips write
        ctx_same = make_ctx(edited=False)
        out_same = asyncio.run(self.plugin.on_event(base_event, base_cfg, {}, ctx_same))
        self.assertTrue(out_same["handled"])
        self.assertFalse(out_same["changed"])
        # "list" looks for an installed Context Memory plugin.
        self.assertEqual([c[1]["op"] for c in ctx_same.calls], ["read", "list", "transform_lines"])

        # Changed reads, transforms, writes with expected_file_version and create_backup
        ctx_ok = make_ctx(edited=True)
        out_ok = asyncio.run(self.plugin.on_event(base_event, base_cfg, {}, ctx_ok))
        self.assertTrue(out_ok["handled"])
        self.assertTrue(out_ok["changed"])
        self.assertEqual([c[1]["op"] for c in ctx_ok.calls], ["read", "list", "transform_lines", "write"])
        write_call = ctx_ok.calls[-1][1]
        self.assertEqual(write_call["expected_file_version"], "1:2:3:4:5")
        self.assertTrue(write_call["create_backup"])

        # Unknown run_action
        act = asyncio.run(self.plugin.run_action("nope", {}, {}, ctx_ok))
        self.assertFalse(act["ok"])
        self.assertIn("Unknown action", act["error"])

    def test_sdk_conformance(self):
        from bazarr_plugin_sdk.testing import run_post_processor_conformance

        srt = "1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        passed = run_post_processor_conformance(
            self.mod.AiRepairPlugin,
            samples={
                "validate": {"args": {"config": {}}},
                "contributions": {"args": {"config": {"auto_run_on_download": True}}},
                "options": {"args": {"field": "connection_id", "config": {}}},
                "test": {"args": {"config": {}}},
                "process": {"args": {"request": {"content_b64": _b64(srt), "format": "srt", "language": "en"}}},
                "on_event": {"args": {"event": {"type": "subtitle_downloaded", "payload": {}}, "config": {}}},
                "run_action": {"args": {"action": "unknown", "config": {}}},
            },
            host_calls={
                "host.ai_transform.v1": lambda p: (
                    {"connections": [{"id": "1", "label": "OR", "enabled": True}]}
                    if p["op"] == "list_connections"
                    else {"lines": [l.capitalize() for l in p["lines"]]}
                ),
            },
            entry="ai_repair:AiRepairPlugin",
            paths=(str(PLUGIN_DIR),),
        )
        self.assertIn("process", passed)


if __name__ == "__main__":
    unittest.main()
