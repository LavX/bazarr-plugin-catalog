"""Unit, manifest, SQLite concurrency, and conformance tests for plugins/workflow."""

from __future__ import annotations

import asyncio
import base64
import copy
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "workflow"


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_SDK_V2 = (
    _has_module("bazarr_plugin_sdk.workflow.v1")
    and _has_module("bazarr_plugin_sdk.contributions")
    and _has_module("bazarr_plugin_sdk.spillover")
)


def _load_workflow_modules():
    if not HAVE_SDK_V2:
        raise unittest.SkipTest("requires bazarr-plugin-sdk 0.2.0")
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    import workflow
    from workflow_lib import executor, presets, schema, state
    return workflow, schema, presets, state, executor


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _cfg(workflows: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"workflows_json": json.dumps(workflows), **extra}


class _FakeCtx:
    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        temp_dir: Path | None = None,
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        remaining_deadline: Callable[[], float | None] | float | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.temp_dir = temp_dir
        self.artifacts_dir = None
        self.is_cancelled = False
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.timeouts_seen: list[float | None] = []
        self.progress_events: list[tuple[int, int, str]] = []
        self._rem_deadline = remaining_deadline

    @property
    def remaining_deadline(self) -> float | None:
        if callable(self._rem_deadline):
            return self._rem_deadline()
        return self._rem_deadline

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            from bazarr_plugin_sdk.errors import CANCELLED, PluginError

            raise PluginError(CANCELLED, "cancelled")

    def progress(self, done: int, total: int, message: str = "") -> None:
        self.progress_events.append((done, total, message))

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
        self.calls.append((name, copy.deepcopy(params)))
        self.timeouts_seen.append(timeout)
        handler = self.handlers.get(name)
        if handler is None:
            raise AssertionError(f"unexpected host_call: {name} {params}")
        return handler(copy.deepcopy(params))


def _simple_workflow(wf_id: str = "wf_one", **overrides: Any) -> dict[str, Any]:
    wf: dict[str, Any] = {
        "id": wf_id,
        "name": f"Workflow {wf_id}",
        "enabled": True,
        "modes": ["manual", "provider"],
        "allow_upgrades": False,
        "match": {
            "media_types": ["episode", "movie"],
            "target_languages": ["*"],
            "hi": "any",
            "forced": "any",
            "requires_existing_subtitle": False,
        },
        "steps": [
            {"id": "transcribe", "label": "Transcribe", "kind": "transcriber", "target": {"plugin_id": "auto"}},
        ],
    }
    wf.update(overrides)
    return wf


class WorkflowManifestTests(unittest.TestCase):
    def test_manifest_fields_and_parity(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["id"], "workflow")
        self.assertEqual(manifest["version"], "0.1.3")
        self.assertEqual(manifest["kind"], "workflow")
        self.assertEqual(manifest["kind_api"], "bazarr.workflow.v1")
        self.assertEqual(manifest["min_host_version"], "2.8.3")
        self.assertEqual(
            manifest["requires"],
            ["host.media.v1", "host.subtitles.v1", "host.plugins.v1", "host.jobs.v1"],
        )
        self.assertEqual(manifest["provides"], ["workflow.v1"])
        self.assertEqual(manifest["permissions"], ["data_dir"])
        self.assertEqual(manifest["dependencies"], {"requirements": []})
        self.assertIn("workflow.py", manifest["files"])
        self.assertIn("workflow_lib/schema.py", manifest["files"])

        fields = {f["key"]: f for s in manifest["settings_page"]["sections"] for f in s["fields"]}
        self.assertEqual(fields["webhook_secret"]["type"], "secret")
        self.assertTrue(fields["webhook_secret"]["host_only"])
        self.assertNotIn("default", fields["webhook_secret"])

        settings_keys = {f["key"] for f in manifest["settings"]["fields"]}
        self.assertEqual(set(fields), settings_keys)

        actions = {a["id"]: a for a in manifest["settings_page"]["actions"]}
        self.assertEqual(actions["add_preset"]["op"], "run_action")
        self.assertEqual(actions["add_preset"]["result_field"], "workflows_json")
        self.assertEqual(actions["add_preset"]["params"], {"action": "add_preset"})
        self.assertEqual(actions["validate_all"]["params"], {"action": "validate_all"})
        self.assertEqual(actions["dry_run_plan"]["params"], {"action": "dry_run_plan"})


@unittest.skipUnless(HAVE_SDK_V2, "requires bazarr-plugin-sdk 0.2.0")
class WorkflowPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf_mod, cls.schema, cls.presets, cls.state, cls.executor = _load_workflow_modules()
        cls.plugin = cls.wf_mod.WorkflowPlugin()

    def test_presets_all_validate_and_contribute(self):
        all_presets = [self.presets.get_preset(pid) for pid in self.presets.PRESET_IDS]
        self.assertEqual(len(all_presets), 4)
        res = self.plugin.validate(_cfg(all_presets))
        self.assertTrue(res["valid"], res["errors"])
        c = res["contributions"]
        self.assertEqual(
            {a["id"] for a in c["subtitle_actions"]},
            {"sync_repair", "repair_translate", "transcribe_repair_translate", "search_repair"},
        )
        sub_req_map = {a["id"]: a["requires_existing_subtitle"] for a in c["subtitle_actions"]}
        self.assertEqual(
            sub_req_map,
            {
                "sync_repair": True,
                "repair_translate": True,
                "transcribe_repair_translate": False,
                "search_repair": False,
            },
        )
        self.assertEqual({a["id"] for a in c["media_actions"]}, {"transcribe_repair_translate", "search_repair"})
        self.assertIsInstance(c["selectable_options"], dict)
        self.assertEqual(
            c["option_slots"]["fallback_workflow"]["label"],
            "Pinned fallback workflow",
        )
        self.assertEqual(
            {o["id"] for o in c["selectable_options"]["fallback_workflow"]},
            {"transcribe_repair_translate", "search_repair"},
        )

    def test_schema_bounds_and_dag_validation(self):
        # MAX_WORKFLOWS
        too_many = [_simple_workflow(f"wf_{i:02d}") for i in range(33)]
        self.assertFalse(self.plugin.validate(_cfg(too_many))["valid"])

        # MAX_STEPS
        too_deep = _simple_workflow(steps=[
            {"id": f"s_{i:02d}", "kind": "builtin_tool", "target": {"tool": "sync"}} for i in range(13)
        ])
        self.assertFalse(self.plugin.validate(_cfg([too_deep]))["valid"])

        # MAX_TRIGGERS
        too_trig = _simple_workflow(triggers=[{"type": "event", "event": "media_imported"} for _ in range(9)])
        self.assertFalse(self.plugin.validate(_cfg([too_trig]))["valid"])

        # Cycle in depends_on
        cycle = _simple_workflow(steps=[
            {"id": "step_a", "kind": "builtin_tool", "target": {"tool": "sync"}, "depends_on": ["step_b"]},
            {"id": "step_b", "kind": "builtin_tool", "target": {"tool": "sync"}, "depends_on": ["step_a"]},
        ])
        res = self.plugin.validate(_cfg([cycle]))
        self.assertFalse(res["valid"])
        self.assertTrue(any("cycle" in e for e in res["errors"]))

        # Cycle via fallback
        fb_cycle = _simple_workflow(steps=[
            {"id": "step_a", "kind": "provider_search", "target": {}, "on_error": "fallback", "fallback_step_id": "step_b"},
            {"id": "step_b", "kind": "provider_search", "target": {}, "on_error": "fallback", "fallback_step_id": "step_a"},
        ])
        self.assertFalse(self.plugin.validate(_cfg([fb_cycle]))["valid"])

        # Self-reference and unknown ref
        self_dep = _simple_workflow(steps=[
            {"id": "step_a", "kind": "builtin_tool", "target": {"tool": "sync"}, "depends_on": ["step_a"]},
        ])
        self.assertFalse(self.plugin.validate(_cfg([self_dep]))["valid"])
        self_fb = _simple_workflow(steps=[
            {"id": "step_a", "kind": "provider_search", "target": {}, "on_error": "fallback", "fallback_step_id": "step_a"},
        ])
        self.assertFalse(self.plugin.validate(_cfg([self_fb]))["valid"])

        # Nested workflow step rejected
        nested = _simple_workflow(steps=[{"id": "step_a", "kind": "workflow", "target": {}}])
        self.assertFalse(self.plugin.validate(_cfg([nested]))["valid"])
        nested_pid = _simple_workflow(steps=[{"id": "step_a", "kind": "post_processor", "target": {"plugin_id": "workflow"}}])
        self.assertFalse(self.plugin.validate(_cfg([nested_pid]))["valid"])

    def test_cron_and_task_trigger_validation(self):
        for expr in (
            "0 * * * *",
            "*/15 * * * *",
            "0,30 2 * * *",
            "55 23 * * mon",
            "5 0 * * wed",
            "55,5 1,3 * * *",
            "0 0 * * mon-sun",
            "0 0 * * fri-sun",
            "0 0 * * 0-6",
            "55,5 23,0 * * fri,sun",
            "55,5 23,0 * * 4,6",
        ):
            with self.subTest(valid_cron=expr):
                self.schema.validate_cron_expression(expr)

        for expr in (
            "*/10 * * * *",
            "0,14 * * * *",
            "55,5 * * * *",
            "55,5 1,2 * * *",
            "55,5 23,0 * * *",
            "0 0 31 2 *",
            "0 * * *",
            "0 0 * * 7",
            "0 0 * * 5-7",
            "0 0 * * sun-mon",
            "0 0 * * mon-5",
            "0 0 * * mon/2",
            "55,5 23,0 * * sat-sun",
            "55,5 23,0 * * 5,6",
            "*/60 * * * *",
        ):
            with self.subTest(invalid_cron=expr):
                with self.assertRaises(ValueError):
                    self.schema.validate_cron_expression(expr)

        # missing_subtitles scope rejected when requires_existing_subtitle=True
        bad_scope = _simple_workflow(
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            task={"enabled": True, "schedule": {"type": "interval", "minutes": 30}, "scope": "missing_subtitles"},
        )
        self.assertFalse(self.plugin.validate(_cfg([bad_scope]))["valid"])

        # Interval < 15m rejected
        bad_interval = _simple_workflow(
            task={"enabled": True, "schedule": {"type": "interval", "minutes": 5}, "scope": "missing_subtitles"},
        )
        self.assertFalse(self.plugin.validate(_cfg([bad_interval]))["valid"])

        # subtitle_downloaded trigger requires requires_existing_subtitle=True
        bad_ev = _simple_workflow(triggers=[{"type": "event", "event": "subtitle_downloaded"}])
        self.assertFalse(self.plugin.validate(_cfg([bad_ev]))["valid"])

        # Duplicate webhook id across workflows rejected
        w1 = _simple_workflow("wf_a", triggers=[{"type": "webhook", "id": "shared", "enabled": True}])
        w2 = _simple_workflow("wf_b", triggers=[{"type": "webhook", "id": "shared", "enabled": True}])
        self.assertFalse(self.plugin.validate(_cfg([w1, w2]))["valid"])

        # Invalid secret_field for require_signature rejected
        bad_sig = _simple_workflow("wf_s", triggers=[{"type": "webhook", "enabled": True, "require_signature": True, "secret_field": "other"}])
        self.assertFalse(self.plugin.validate(_cfg([bad_sig]))["valid"])

        # 32-webhook emitted cap (including disabled webhook triggers on enabled workflows)
        wfs_32 = [
            _simple_workflow(
                f"wf_h{i}",
                triggers=[{"type": "webhook", "id": f"h_{i}_{j}", "enabled": (j == 0)} for j in range(8)],
            )
            for i in range(4)
        ]
        self.assertTrue(self.plugin.validate(_cfg(wfs_32))["valid"])
        wfs_33 = copy.deepcopy(wfs_32) + [_simple_workflow("wf_extra", triggers=[{"type": "webhook", "id": "h_extra", "enabled": False}])]
        res_33 = self.plugin.validate(_cfg(wfs_33))
        self.assertFalse(res_33["valid"])
        self.assertTrue(any("32" in e for e in res_33["errors"]))
        # A 33rd webhook on a disabled workflow is not emitted
        wfs_32_plus_off = copy.deepcopy(wfs_32) + [
            _simple_workflow("wf_off", enabled=False, triggers=[{"type": "webhook", "id": "h_off", "enabled": True}])
        ]
        self.assertTrue(self.plugin.validate(_cfg(wfs_32_plus_off))["valid"])

        # Fallback step depends_on cannot reference later or unrelated primary steps
        bad_fb_later = _simple_workflow(
            steps=[
                {"id": "search", "kind": "provider_search", "target": {}, "on_error": "fallback", "fallback_step_id": "fb"},
                {"id": "repair", "kind": "builtin_tool", "target": {"tool": "sync"}},
                {"id": "fb", "kind": "transcriber", "target": {}, "depends_on": ["repair"]},
            ]
        )
        self.assertFalse(self.plugin.validate(_cfg([bad_fb_later]))["valid"])

        bad_fb_parallel = _simple_workflow(
            steps=[
                {"id": "s1", "kind": "provider_search", "target": {}, "depends_on": [], "on_error": "fallback", "fallback_step_id": "fb"},
                {"id": "s2", "kind": "builtin_tool", "target": {"tool": "sync"}, "depends_on": []},
                {"id": "fb", "kind": "transcriber", "target": {}, "depends_on": ["s2"]},
            ]
        )
        self.assertFalse(self.plugin.validate(_cfg([bad_fb_parallel]))["valid"])

        good_fb_ancestor = _simple_workflow(
            steps=[
                {"id": "prep", "kind": "builtin_tool", "target": {"tool": "extract"}},
                {"id": "search", "kind": "provider_search", "target": {}, "on_error": "fallback", "fallback_step_id": "fb"},
                {"id": "fb", "kind": "transcriber", "target": {}, "depends_on": ["prep"]},
            ]
        )
        self.assertTrue(self.plugin.validate(_cfg([good_fb_ancestor]))["valid"])

        # Events are deduplicated in contributions
        w_ev = _simple_workflow(
            "wf_ev",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            triggers=[
                {"type": "event", "event": "subtitle_downloaded"},
                {"type": "event", "event": "subtitle_downloaded"},
                {"type": "event", "event": "subtitle_upgraded"},
            ],
        )
        res = self.plugin.validate(_cfg([w_ev]))
        self.assertTrue(res["valid"], res["errors"])
        self.assertEqual([e["event"] for e in res["contributions"]["events"]], ["subtitle_downloaded", "subtitle_upgraded"])

    def test_state_db_atomic_idempotency_stale_reclaim_conflict_and_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.state.StateStore(tmp)
            conn = store._connect()
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            cols = [row[1] for row in conn.execute("PRAGMA table_info(workflow_runs)").fetchall()]
            conn.close()
            self.assertEqual(mode.lower(), "truncate")
            self.assertEqual(busy, 5000)
            self.assertFalse((store.data_dir / "state.db-wal").exists())
            self.assertEqual(cols, ["workflow_id", "scope_key", "source_version", "status", "job_id", "updated_at"])

            # Fresh claim -> duplicate -> conflict
            self.assertEqual(store.claim_webhook_idempotency("wf", "k1", "digA", now=100.0), ("claimed", None))
            outcome, row = store.claim_webhook_idempotency("wf", "k1", "digA", now=200.0)
            self.assertEqual(outcome, "duplicate")
            self.assertEqual(row["status"], "claiming")
            outcome_c, _ = store.claim_webhook_idempotency("wf", "k1", "digB", now=200.0)
            self.assertEqual(outcome_c, "conflict")

            # Stale claiming (> 300s) with DIFFERENT digest MUST return conflict (checked first!)
            outcome_sc, _ = store.claim_webhook_idempotency("wf", "k1", "digB", now=500.0)
            self.assertEqual(outcome_sc, "conflict")

            # Stale claiming (> 300s) with SAME digest is atomically reclaimed
            self.assertEqual(store.claim_webhook_idempotency("wf", "k1", "digA", now=500.0), ("claimed", None))

            # Concurrent race on stale claim: exactly one wins
            results: list[str] = []
            lock = threading.Lock()
            barrier = threading.Barrier(8)

            def worker():
                barrier.wait()
                res, _ = store.claim_webhook_idempotency("wf", "k1", "digA", now=1000.0)
                with lock:
                    results.append(res)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(results.count("claimed"), 1)
            self.assertEqual(results.count("duplicate"), 7)

            # should_skip_run & prune_old
            store.record_run("wf", "task:movie:1:none:en", "v1", "ok", now=100.0)
            self.assertTrue(store.should_skip_run("wf", "task:movie:1:none:en", "v1"))
            self.assertFalse(store.should_skip_run("wf", "task:movie:1:none:en", "v2"))
            deleted = store.prune_old(days=90, now=100.0 + 91 * 86400)
            self.assertGreaterEqual(deleted, 2)

    def test_executor_gates_on_error_fallback_and_spillover(self):
        from bazarr_plugin_sdk.errors import QUOTA_EXHAUSTED, PluginError

        # Token substitution does not eval shell
        tokens = {"$target_lang": "hun", "$source_lang": "en", "$audio_lang": "en", "$hi": True, "$forced": False}
        out = self.executor.substitute_tokens({"lang": "$target_lang", "hi": "$hi", "raw": "$(id)"}, tokens)
        self.assertEqual(out, {"lang": "hun", "hi": True, "raw": "$(id)"})

        # when gates: en vs eng normalized as equal
        st = {"source_lang": "en", "target_lang": "eng", "score": 70.0, "format": "srt", "target_missing": True, "prev_step_status": "ok"}
        self.assertFalse(self.executor.evaluate_when({"source_lang_ne_target": True}, st))
        self.assertTrue(self.executor.evaluate_when({"source_lang_in": ["eng"], "score_lt": 80, "score_gte": 70, "target_missing": True, "prev_step_status": ["ok"], "format_in": ["srt"]}, st))

        # search_repair: search returns not found -> fallback to transcribe -> post_processor repair
        preset = self.presets.get_preset("search_repair")
        srt_t = "1\n00:00:01,000 --> 00:00:02,000\ntranscribed\n"
        srt_r = "1\n00:00:01,000 --> 00:00:02,000\nRepaired!\n"

        def sub_handler(p):
            if p["op"] == "search":
                return {"found": False}
            if p["op"] == "transcribe":
                return {"content_b64": _b64(srt_t), "format": "srt", "language": "en"}
            raise AssertionError(p)

        def plug_handler(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "ai_repair", "kind": "post_processor", "provides": ["subtitle.repair.v1"]}]}
            if p["op"] == "call":
                self.assertEqual(p["plugin_id"], "ai_repair")
                self.assertEqual(p["target_op"], "process")
                return {"content_b64": _b64(srt_r), "format": "srt"}
            raise AssertionError(p)

        ctx = _FakeCtx(handlers={"host.subtitles.v1": sub_handler, "host.plugins.v1": plug_handler})
        res = asyncio.run(
            self.plugin.run(
                {
                    "config": _cfg([preset]),
                    "workflow_id": "search_repair",
                    "target": {"media_type": "movie", "id": 10},
                    "target_language": "en",
                    "write": False,
                },
                ctx,
            )
        )
        self.assertEqual(base64.b64decode(res["srt_b64"]).decode("utf-8"), srt_r)
        self.assertEqual(res["content_b64"], res["srt_b64"])
        self.assertEqual(res["workflow_id"], "search_repair")
        self.assertEqual([s["id"] for s in res["step_trace"]], ["search", "transcribe", "repair"])
        self.assertEqual(res["step_trace"][0]["status"], "failed")
        self.assertEqual(res["step_trace"][0]["fallback_to"], "transcribe")
        self.assertTrue(any(msg.startswith("Step 1/2:") for _, _, msg in ctx.progress_events))
        self.assertTrue(any(msg.startswith("Step 2/2:") for _, _, msg in ctx.progress_events))

        # on_error="skip" passes prior content unchanged, and write=True writes once
        trt = self.presets.get_preset("transcribe_repair_translate")

        def plug_fail(p):
            if p["op"] == "catalog":
                return {"plugins": []}
            raise AssertionError(p)

        def sub_trt(p):
            if p["op"] == "transcribe":
                return {"content_b64": _b64(srt_t), "format": "srt", "language": "en"}
            if p["op"] == "translate":
                return {"content_b64": _b64("translated"), "format": "srt", "language": "hun"}
            if p["op"] == "write":
                return {"file_version": "9:9:9:9:9"}
            raise AssertionError(p)

        ctx2 = _FakeCtx(handlers={"host.subtitles.v1": sub_trt, "host.plugins.v1": plug_fail})
        res2 = asyncio.run(
            self.plugin.run(
                {"config": _cfg([trt]), "workflow_id": "transcribe_repair_translate", "target": {"media_type": "movie", "id": 10}, "target_language": "hun", "write": True},
                ctx2,
            )
        )
        self.assertEqual(res2["file_version"], "9:9:9:9:9")
        self.assertEqual([s["status"] for s in res2["step_trace"]], ["ok", "skipped", "ok"])
        self.assertEqual(sum(1 for n, p in ctx2.calls if n == "host.subtitles.v1" and p["op"] == "write"), 1)

        # budget_exceeded is NOT swallowed by on_error="skip"
        def plug_budget(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "ai_repair", "kind": "post_processor", "provides": ["subtitle.repair.v1"]}]}
            raise PluginError("internal", "cap", reason="budget_exceeded")

        ctx3 = _FakeCtx(handlers={"host.subtitles.v1": sub_trt, "host.plugins.v1": plug_budget})
        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": _cfg([trt]), "workflow_id": "transcribe_repair_translate", "target": {"media_type": "movie", "id": 10}, "target_language": "hun", "write": True},
                    ctx3,
                )
            )
        from bazarr_plugin_sdk.errors import BUDGET_EXCEEDED

        self.assertEqual(cm.exception.code, BUDGET_EXCEEDED)

        # Automatic spillover > 512 KiB via SDK PluginContext._call
        from bazarr_plugin_sdk.context import ENV_TEMP_DIR, PluginContext

        big_text = "A" * (600 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            saw_content_file = False

            class _FakeOp:
                op = "run"
                deadline_ms = None
                cancelled = threading.Event()

                def progress(self, **_kw):
                    pass

                def call(self, name: str, params: dict[str, Any], *, timeout=None, cancellable=True):
                    nonlocal saw_content_file
                    if name == "host.subtitles.v1" and params["op"] == "transcribe":
                        fname = "tr_out.json"
                        (tdir / fname).write_text(json.dumps({"content_b64": _b64(big_text)}), encoding="utf-8")
                        return {"content_file": fname, "format": "srt", "language": "en"}
                    if name == "host.subtitles.v1" and params["op"] == "write":
                        saw_content_file = "content_file" in params and "content_b64" not in params
                        return {"file_version": "1"}
                    raise AssertionError((name, params))

            wf_big = _simple_workflow("wf_big")
            with mock.patch.dict(os.environ, {ENV_TEMP_DIR: str(tdir)}):
                ctx_big = PluginContext(_FakeOp(), kind_api="bazarr.workflow.v1", heartbeat_interval=15.0)
                asyncio.run(
                    self.plugin.run(
                        {"config": _cfg([wf_big]), "workflow_id": "wf_big", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": True},
                        ctx_big,
                    )
                )
            self.assertTrue(saw_content_file)

    def test_match_upgrade_and_pin_semantics(self):
        w1 = _simple_workflow("wf_a", allow_upgrades=False)
        w2 = _simple_workflow("wf_b", allow_upgrades=True)
        w3 = _simple_workflow("wf_manual", modes=["manual"])
        ctx = _FakeCtx()
        cfg = _cfg([w1, w2, w3])

        base = {"config": cfg, "target": {"media_type": "movie", "id": 1}, "languages": [{"alpha3": "hun", "hi": False, "forced": False}]}
        r = asyncio.run(self.plugin.match(base, ctx))
        self.assertEqual([c["workflow_id"] for c in r["candidates"]], ["wf_a", "wf_b"])
        self.assertEqual(ctx.calls, [])

        # Upgrade filters out allow_upgrades=False
        r_up = asyncio.run(self.plugin.match({**base, "search_context": {"is_upgrade": True}}, ctx))
        self.assertEqual([c["workflow_id"] for c in r_up["candidates"]], ["wf_b"])

        # Provider config allow_upgrades=False blocks all upgrades
        r_up_no = asyncio.run(self.plugin.match({**base, "search_context": {"is_upgrade": True}, "provider_config": {"allow_upgrades": False}}, ctx))
        self.assertEqual(r_up_no["candidates"], [])

        # Pinned workflow narrows strictly via profile_options.fallback_workflow and fails closed
        r_pin = asyncio.run(
            self.plugin.match(
                {**base, "search_context": {"profile_options": {"fallback_workflow": "workflow:wf_a"}}},
                ctx,
            )
        )
        self.assertEqual([c["workflow_id"] for c in r_pin["candidates"]], ["wf_a"])
        r_pin_other = asyncio.run(
            self.plugin.match(
                {**base, "search_context": {"profile_options": {"fallback_workflow": "other:wf_a"}}},
                ctx,
            )
        )
        self.assertEqual(r_pin_other["candidates"], [])
        r_pin_missing = asyncio.run(
            self.plugin.match(
                {**base, "search_context": {"profile_options": {"fallback_workflow": "nope"}}},
                ctx,
            )
        )
        self.assertEqual(r_pin_missing["candidates"], [])

        # workflow_ids allowlist intersects with pin and strips leading workflow: prefix
        pin_ctx = {"profile_options": {"fallback_workflow": "wf_a"}}
        r_allow = asyncio.run(self.plugin.match({**base, "workflow_ids": "wf_b", "search_context": pin_ctx}, ctx))
        self.assertEqual(r_allow["candidates"], [])
        self.assertNotIn("pinned_workflow_id", r_allow)
        self.assertEqual(r_allow["is_upgrade"], False)
        self.assertEqual(r_allow["search_context"], pin_ctx)

        r_prefixed = asyncio.run(
            self.plugin.match({**base, "workflow_ids": ["workflow:wf_b"], "search_context": {"is_upgrade": True, "profile_id": 4}}, ctx)
        )
        self.assertEqual([c["workflow_id"] for c in r_prefixed["candidates"]], ["wf_b"])
        self.assertTrue(r_prefixed["is_upgrade"])
        self.assertNotIn("pinned_workflow_id", r_prefixed)
        self.assertEqual(r_prefixed["search_context"], {"is_upgrade": True, "profile_id": 4})

        # Early-return match echoes search_context too
        empty_ctx = {"is_upgrade": True, "profile_options": {"fallback_workflow": "workflow:wf_a"}}
        r_empty = asyncio.run(self.plugin.match({"config": _cfg([]), "search_context": empty_ctx}, ctx))
        self.assertEqual(r_empty["candidates"], [])
        self.assertTrue(r_empty["is_upgrade"])
        self.assertEqual(r_empty["search_context"], empty_ctx)

    def test_on_task_sweep_only_unprocessed_cap_and_budget_halt(self):
        from bazarr_plugin_sdk.errors import PluginError

        wf = _simple_workflow(
            "nightly",
            task={"enabled": True, "schedule": {"type": "interval", "hours": 6}, "scope": "missing_subtitles", "max_items_per_run": 2, "only_unprocessed": True, "continue_on_error": True},
        )
        items = [
            {"target": {"media_type": "movie", "id": 1}, "has_file": True, "source_version": "v1", "missing_subtitles": ["en"], "subtitles": [], "audio_languages": ["en"]},
            {"target": {"media_type": "movie", "id": 2}, "has_file": True, "source_version": "v1", "missing_subtitles": ["en"], "subtitles": [], "audio_languages": ["en"]},
            {"target": {"media_type": "movie", "id": 3}, "has_file": True, "source_version": "v1", "missing_subtitles": ["en"], "subtitles": [], "audio_languages": ["en"]},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ctx = _FakeCtx(
                data_dir=tdir,
                handlers={
                    "host.media.v1": lambda p: {"items": items[p["offset"] : p["offset"] + p["limit"]]},
                    "host.subtitles.v1": lambda p: {"content_b64": _b64("hi"), "format": "srt", "language": "en"} if p["op"] == "transcribe" else {"file_version": "1"},
                },
            )
            r1 = asyncio.run(self.plugin.on_task("nightly", _cfg([wf]), ctx))
            self.assertEqual(r1["processed"], 2)

            # Second run skips first 2 and processes item 3
            r2 = asyncio.run(self.plugin.on_task("nightly", _cfg([wf]), ctx))
            self.assertEqual(r2["skipped"], 2)
            self.assertEqual(r2["processed"], 1)

            # budget_exceeded halts immediately
            items[0]["source_version"] = "v2"
            items[1]["source_version"] = "v2"
            def fail_budget(p):
                if p["op"] == "transcribe":
                    raise PluginError("internal", "cap", reason="budget_exceeded")
                raise AssertionError(p)
            ctx_b = _FakeCtx(
                data_dir=tdir,
                handlers={
                    "host.media.v1": lambda p: {"items": items[p["offset"] : p["offset"] + p["limit"]]},
                    "host.subtitles.v1": fail_budget,
                },
            )
            rb = asyncio.run(self.plugin.on_task("nightly", _cfg([wf]), ctx_b))
            self.assertEqual(rb["halted"], "budget_exceeded")
            self.assertEqual(sum(1 for n, p in ctx_b.calls if n == "host.subtitles.v1" and p["op"] == "transcribe"), 1)

    def test_on_event_anti_loop_dedupe_cooldown_burst_and_attempted_transcriber(self):
        wf_dl = _simple_workflow(
            "on_dl",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            triggers=[
                {"type": "event", "event": "subtitle_downloaded", "cooldown_seconds": 60, "max_items_per_burst": 1},
                {"type": "event", "event": "subtitle_upgraded", "cooldown_seconds": 60, "max_items_per_burst": 1},
            ],
            steps=[{"id": "sync", "kind": "builtin_tool", "target": {"tool": "sync"}}],
        )
        wf_miss = _simple_workflow(
            "on_miss",
            triggers=[{"type": "event", "event": "subtitle_missing"}],
        )

        with tempfile.TemporaryDirectory() as tmp:
            def sub_h(p):
                if p["op"] == "read":
                    return {"content_b64": _b64("hi"), "format": "srt", "language": "en", "file_version": "v1"}
                if p["op"] in ("run_tool", "transcribe"):
                    return {"content_b64": _b64("hi2"), "format": "srt", "language": "en"}
                if p["op"] == "write":
                    return {"file_version": "v2"}
                raise AssertionError(p)

            ctx = _FakeCtx(data_dir=Path(tmp), handlers={"host.subtitles.v1": sub_h})
            cfg = _cfg([wf_dl, wf_miss])

            # host_workflow anti-loop exclusion
            ev_loop = {
                "type": "subtitle_downloaded",
                "events": ["subtitle_downloaded"],
                "payload": {
                    "target": {"media_type": "movie", "id": 1},
                    "subtitle": {"language": "en", "hi": False, "forced": False},
                    "provider_traits": {"host_workflow": True, "generated_subtitle": False, "skip_auto_translate": False},
                },
            }
            self.assertFalse(asyncio.run(self.plugin.on_event(ev_loop, cfg, ctx))["handled"])

            # Both subtitle_downloaded and subtitle_upgraded -> workflow runs ONCE
            ev_both = {
                "type": "subtitle_upgraded",
                "events": ["subtitle_downloaded", "subtitle_upgraded"],
                "payload": {
                    "target": {"media_type": "movie", "id": 1},
                    "subtitle": {"language": "en", "hi": False, "forced": False},
                    "provider_traits": {"host_workflow": False, "generated_subtitle": False, "skip_auto_translate": False},
                    "file_version": "v1",
                },
            }
            r1 = asyncio.run(self.plugin.on_event(ev_both, cfg, ctx))
            self.assertEqual(r1["ran"], 1)

            # Same item within cooldown -> skipped
            r2 = asyncio.run(self.plugin.on_event(ev_both, cfg, ctx))
            self.assertEqual(r2["ran"], 0)

            # Different item exceeds max_items_per_burst=1 -> skipped
            ev_other = copy.deepcopy(ev_both)
            ev_other["payload"]["target"]["id"] = 2
            r3 = asyncio.run(self.plugin.on_event(ev_other, cfg, ctx))
            self.assertEqual(r3["ran"], 0)

            # subtitle_missing with attempted_transcriber_languages skips transcriber workflow
            ev_miss = {
                "type": "subtitle_missing",
                "payload": {
                    "target": {"media_type": "movie", "id": 9},
                    "language": "en",
                    "attempted_transcriber_languages": ["eng"],
                },
            }
            self.assertEqual(asyncio.run(self.plugin.on_event(ev_miss, cfg, ctx))["ran"], 0)

            # Different language runs
            ev_miss2 = copy.deepcopy(ev_miss)
            ev_miss2["payload"]["language"] = "hun"
            self.assertEqual(asyncio.run(self.plugin.on_event(ev_miss2, cfg, ctx))["ran"], 1)

    def test_on_webhook_validation_and_idempotency(self):
        wf = _simple_workflow(
            "hooked",
            triggers=[{
                "type": "webhook",
                "id": "hooked",
                "enabled": True,
                "allow_batch": False,
                "max_targets": 2,
                "allow_param_overrides": False,
            }],
        )
        wf_batch = _simple_workflow(
            "batch_hook",
            triggers=[{
                "type": "webhook",
                "id": "batch_hook",
                "enabled": True,
                "allow_batch": True,
                "max_targets": 2,
                "allow_param_overrides": True,
            }],
        )
        wf_off = _simple_workflow("off_hook", triggers=[{"type": "webhook", "id": "off_hook", "enabled": False}])
        cfg = _cfg([wf, wf_batch, wf_off])
        next_job = {"id": 100}

        def media_h(p):
            if p["op"] == "resolve_instance":
                return {"arr_instance_id": 1}
            if p["op"] == "get_item":
                if p["target"]["id"] == 404:
                    from bazarr_plugin_sdk.errors import DECLINED, PluginError
                    raise PluginError(DECLINED, "not found", reason="not_found")
                return {"item": {"target": p["target"]}}
            raise AssertionError(p)

        def jobs_h(p):
            self.assertEqual(p["op"], "enqueue")
            self.assertEqual(p["target_op"], "run")
            next_job["id"] += 1
            return {"job_id": next_job["id"], "session": "s1"}

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _FakeCtx(data_dir=Path(tmp), handlers={"host.media.v1": media_h, "host.jobs.v1": jobs_h})

            self.assertEqual(asyncio.run(self.plugin.on_webhook({"hook_id": "nope", "body": {}}, cfg, ctx))["status"], 404)
            self.assertEqual(asyncio.run(self.plugin.on_webhook({"hook_id": "off_hook", "body": {}}, cfg, ctx))["status"], 403)
            self.assertEqual(asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "ids": [1]}}, cfg, ctx))["status"], 400)
            self.assertEqual(asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "id": 1, "params": {"a": 1}}}, cfg, ctx))["status"], 400)
            self.assertEqual(asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "id": 404}}, cfg, ctx))["status"], 404)

            # 202 newly accepted
            r1 = asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "id": 1, "idempotency_key": "abc"}, "body_sha256": "d1"}, cfg, ctx))
            self.assertEqual(r1["status"], 202)
            self.assertEqual(r1["body"]["job_id"], 101)

            # 200 duplicate replay with same digest
            r2 = asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "id": 1, "idempotency_key": "abc"}, "body_sha256": "d1"}, cfg, ctx))
            self.assertEqual(r2["status"], 200)
            self.assertTrue(r2["body"]["duplicate"])
            self.assertEqual(r2["body"]["job_id"], 101)

            # 409 conflict with different digest
            r3 = asyncio.run(self.plugin.on_webhook({"hook_id": "hooked", "body": {"media_type": "movie", "id": 1, "idempotency_key": "abc"}, "body_sha256": "d2"}, cfg, ctx))
            self.assertEqual(r3["status"], 409)

            # Batch hook allowed with params override, capped at max_targets=2
            rb_over = asyncio.run(self.plugin.on_webhook({"hook_id": "batch_hook", "body": {"media_type": "movie", "ids": [1, 2, 3]}}, cfg, ctx))
            self.assertEqual(rb_over["status"], 400)
            rb_ok = asyncio.run(self.plugin.on_webhook({"hook_id": "batch_hook", "body": {"media_type": "movie", "ids": [1, 2], "params": {"transcribe": {"task": "translate"}}}}, cfg, ctx))
            self.assertEqual(rb_ok["status"], 202)
            self.assertEqual(len(rb_ok["body"]["jobs"]), 2)

    def test_run_actions_and_test(self):
        ctx = _FakeCtx(handlers={"host.plugins.v1": lambda _p: {"plugins": [], "builtin_tools": ["sync"]}})
        add1 = asyncio.run(self.plugin.run_action("add_preset", {"workflows_json": "[]", "preset_to_add": "sync_repair"}, ctx))
        self.assertTrue(add1["ok"])
        add2 = asyncio.run(self.plugin.run_action("add_preset", {"workflows_json": add1["value"], "preset_to_add": "sync_repair"}, ctx))
        self.assertTrue(add2["ok"])
        parsed = json.loads(add2["value"])
        self.assertEqual([w["id"] for w in parsed], ["sync_repair", "sync_repair_2"])

        val = asyncio.run(self.plugin.run_action("validate_all", {"workflows_json": add2["value"]}, ctx))
        self.assertTrue(val["ok"])

        plan = asyncio.run(self.plugin.run_action("dry_run_plan", {"workflows_json": add1["value"]}, ctx))
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["plans"][0]["primary_order"], ["sync", "repair"])
        self.assertFalse(plan["plans"][0]["steps"][1]["available"])

        t = asyncio.run(self.plugin.test({"workflows_json": add1["value"]}, ctx))
        self.assertTrue(t["ok"])
        self.assertTrue(t["warnings"])

        unk = asyncio.run(self.plugin.run_action("mystery", {}, ctx))
        self.assertFalse(unk["ok"])

    def test_review_fixes_versions_cross_lang_transcribe_targets_and_deadline(self):
        from bazarr_plugin_sdk.errors import PluginError

        # Presets do not ship language="auto"
        for pid in ("transcribe_repair_translate", "search_repair"):
            preset = self.presets.get_preset(pid)
            for step in preset["steps"]:
                if step["kind"] == "transcriber":
                    self.assertNotEqual(step.get("params", {}).get("language"), "auto")

        # Transcribe maps "auto" to target_language or languages[0], and rejects unresolved "auto"
        wf_tr = _simple_workflow(
            "wf_tr",
            steps=[{"id": "tr_step", "kind": "transcriber", "target": {"plugin_id": "auto"}, "params": {"language": "auto"}}],
        )
        ctx_tr = _FakeCtx(handlers={"host.subtitles.v1": lambda p: {"content_b64": _b64("hi"), "format": "srt", "language": "en"}})
        asyncio.run(self.plugin.run({"config": _cfg([wf_tr]), "workflow_id": "wf_tr", "target": {"media_type": "movie", "id": 1}, "target_language": "hu", "write": False}, ctx_tr))
        self.assertEqual(ctx_tr.calls[0][1]["target_language"], "hu")
        self.assertNotIn("language", ctx_tr.calls[0][1]["params"])

        ctx_tr2 = _FakeCtx(handlers={"host.subtitles.v1": lambda p: {"content_b64": _b64("hi"), "format": "srt", "language": "de"}})
        asyncio.run(self.plugin.run({"config": _cfg([wf_tr]), "workflow_id": "wf_tr", "target": {"media_type": "movie", "id": 1}, "target_language": "auto", "languages": [{"alpha3": "deu"}], "write": False}, ctx_tr2))
        self.assertEqual(ctx_tr2.calls[0][1]["target_language"], "deu")

        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.run({"config": _cfg([wf_tr]), "workflow_id": "wf_tr", "target": {"media_type": "movie", "id": 1}, "target_language": "auto", "write": False}, _FakeCtx()))
        self.assertEqual(cm.exception.reason, "invalid_input")

        # Unsupported transcriber plugin_id fails closed
        wf_bad_tr = _simple_workflow("wf_bad_tr", steps=[{"id": "tr_bad", "kind": "transcriber", "target": {"plugin_id": "other_stt"}}])
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.run({"config": _cfg([wf_bad_tr]), "workflow_id": "wf_bad_tr", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False}, _FakeCtx()))
        self.assertEqual(cm.exception.reason, "unsupported_target")

        # provider_search forwards explicit providers, omits ["all"]; translator forwards connection_id / engine_id
        wf_sel = _simple_workflow(
            "wf_sel",
            steps=[
                {"id": "s_all", "kind": "provider_search", "target": {"providers": ["all"]}},
                {"id": "s_one", "kind": "provider_search", "target": {"providers": ["podnapisi", "opensubtitlescom"]}},
                {"id": "tr1", "kind": "translator", "target": {"connection_id": 7}, "params": {"target_language": "hu"}},
                {"id": "tr2", "kind": "translator", "target": {"engine_id": "9"}, "params": {"target_language": "de"}},
            ],
        )
        def sel_h(p):
            if p["op"] == "search":
                return {"found": True, "content_b64": _b64("hi"), "format": "srt"}
            if p["op"] == "translate":
                return {"content_b64": _b64("szia"), "format": "srt"}
            raise AssertionError(p)
        ctx_sel = _FakeCtx(handlers={"host.subtitles.v1": sel_h})
        asyncio.run(self.plugin.run({"config": _cfg([wf_sel]), "workflow_id": "wf_sel", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False}, ctx_sel))
        self.assertNotIn("providers", ctx_sel.calls[0][1])
        self.assertEqual(ctx_sel.calls[1][1]["providers"], ["podnapisi", "opensubtitlescom"])
        self.assertEqual(ctx_sel.calls[2][1]["connection_id"], 7)
        self.assertEqual(ctx_sel.calls[3][1]["connection_id"], 9)

        # Cross-language write omits expected_file_version; same-language write includes it
        wf_xlang = _simple_workflow(
            "wf_xlang",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            steps=[{"id": "tr", "kind": "translator", "target": {}, "params": {"target_language": "hu"}}],
        )
        def xlang_h(p):
            if p["op"] == "read":
                return {"content_b64": _b64("hello"), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": "v1"}
            if p["op"] == "translate":
                return {"content_b64": _b64("szia"), "format": "srt"}
            if p["op"] == "write":
                return {"file_version": "v9"}
            raise AssertionError(p)
        ctx_xl = _FakeCtx(handlers={"host.subtitles.v1": xlang_h})
        asyncio.run(
            self.plugin.run(
                {"config": _cfg([wf_xlang]), "workflow_id": "wf_xlang", "target": {"media_type": "movie", "id": 1}, "subtitle_ref": {"language": "en", "hi": False, "forced": False}, "target_language": "hu", "write": True, "content_b64": None},
                ctx_xl,
            )
        )
        self.assertNotIn("expected_file_version", ctx_xl.calls[2][1])

        wf_same = _simple_workflow(
            "wf_same",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            steps=[{"id": "sync", "kind": "builtin_tool", "target": {"tool": "sync"}}],
        )
        ctx_sm = _FakeCtx(
            handlers={
                "host.subtitles.v1": lambda p: (
                    {"content_b64": _b64("hello"), "format": "srt", "language": "eng", "hi": False, "forced": False, "file_version": "v1"}
                    if p["op"] == "read"
                    else ({"content_b64": _b64("hello2"), "format": "srt"} if p["op"] == "run_tool" else {"file_version": "v2"})
                )
            }
        )
        asyncio.run(self.plugin.run({"config": _cfg([wf_same]), "workflow_id": "wf_same", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": True}, ctx_sm))
        self.assertEqual(ctx_sm.calls[2][1]["expected_file_version"], "v1")

        # on_task existing_subtitles persists post-write file_version v2 so v2 is skipped next sweep
        wf_sweep = _simple_workflow(
            "sweep_ex",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            task={"enabled": True, "schedule": {"type": "interval", "hours": 1}, "scope": "existing_subtitles", "max_items_per_run": 10, "only_unprocessed": True},
            steps=[{"id": "sync", "kind": "builtin_tool", "target": {"tool": "sync"}}],
        )
        sweep_sub = {"language": "en", "hi": False, "forced": False, "embedded": False, "file_version": "v1"}
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ctx_sw = _FakeCtx(
                data_dir=tdir,
                handlers={
                    "host.media.v1": lambda _p: {"items": [{"target": {"media_type": "movie", "id": 5}, "has_file": True, "source_version": "m1", "subtitles": [sweep_sub], "missing_subtitles": []}]},
                    "host.subtitles.v1": lambda p: (
                        {"content_b64": _b64("a"), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": sweep_sub["file_version"]}
                        if p["op"] == "read"
                        else ({"content_b64": _b64("b"), "format": "srt"} if p["op"] == "run_tool" else {"file_version": "v2" if sweep_sub["file_version"] == "v1" else "v4"})
                    ),
                },
            )
            r1 = asyncio.run(self.plugin.on_task("sweep_ex", _cfg([wf_sweep]), ctx_sw))
            self.assertEqual(r1["processed"], 1)
            sweep_sub["file_version"] = "v2"
            r2 = asyncio.run(self.plugin.on_task("sweep_ex", _cfg([wf_sweep]), ctx_sw))
            self.assertEqual((r2["processed"], r2["skipped"]), (0, 1))
            sweep_sub["file_version"] = "v3"
            r3 = asyncio.run(self.plugin.on_task("sweep_ex", _cfg([wf_sweep]), ctx_sw))
            self.assertEqual(r3["processed"], 1)

        # on_event deduplicates via state.db post-write file_version even with cooldown=0, skip_upgrade checks ev_list, and media_imported uses existing subtitles
        wf_ev = _simple_workflow(
            "ev_dedupe",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
            triggers=[
                {"type": "event", "event": "subtitle_downloaded", "cooldown_seconds": 0, "filters": {"skip_upgrade": True}},
                {"type": "event", "event": "media_imported", "cooldown_seconds": 0},
            ],
            steps=[{"id": "sync", "kind": "builtin_tool", "target": {"tool": "sync"}}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            store = self.state.StateStore(tdir)
            # Seed a 100-day-old row to verify prune_if_due triggers from on_event
            store.record_run("old_wf", "old:key", "v0", "ok", now=1.0)
            ctx_ev = _FakeCtx(
                data_dir=tdir,
                handlers={
                    "host.media.v1": lambda _p: {
                        "item": {
                            "target": {"media_type": "movie", "id": 8},
                            "source_version": "m1",
                            "missing_subtitles": ["fr"],
                            "subtitles": [{"language": "en", "hi": False, "forced": False, "embedded": False, "file_version": "e1"}],
                        }
                    },
                    "host.subtitles.v1": lambda p: (
                        {"content_b64": _b64("a"), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": p["subtitle_ref"].get("file_version", "v1")}
                        if p["op"] == "read"
                        else ({"content_b64": _b64("b"), "format": "srt"} if p["op"] == "run_tool" else {"file_version": "v2"})
                    ),
                },
            )
            ev1 = {
                "type": "subtitle_downloaded",
                "events": ["subtitle_downloaded"],
                "payload": {"target": {"media_type": "movie", "id": 7}, "subtitle": {"language": "en"}, "provider_traits": {"generated_subtitle": False}, "file_version": "v1"},
            }
            self.assertEqual(asyncio.run(self.plugin.on_event(ev1, _cfg([wf_ev]), ctx_ev))["ran"], 1)
            # Old row was pruned
            self.assertFalse(store.should_skip_run("old_wf", "old:key", "v0"))
            # Event carrying post-write v2 is skipped even with cooldown=0
            ev2 = copy.deepcopy(ev1)
            ev2["payload"]["file_version"] = "v2"
            self.assertEqual(asyncio.run(self.plugin.on_event(ev2, _cfg([wf_ev]), ctx_ev))["ran"], 0)
            # Event with v3 runs
            ev3 = copy.deepcopy(ev1)
            ev3["payload"]["file_version"] = "v3"
            self.assertEqual(asyncio.run(self.plugin.on_event(ev3, _cfg([wf_ev]), ctx_ev))["ran"], 1)
            # skip_upgrade honors subtitle_upgraded in ev_list
            ev_up = copy.deepcopy(ev1)
            ev_up["events"] = ["subtitle_downloaded", "subtitle_upgraded"]
            ev_up["payload"]["file_version"] = "v4"
            self.assertEqual(asyncio.run(self.plugin.on_event(ev_up, _cfg([wf_ev]), ctx_ev))["ran"], 0)
            # media_imported with requires_existing_subtitle=True processes existing 'en', not missing 'fr'
            ev_imp = {"type": "media_imported", "events": ["media_imported"], "payload": {"target": {"media_type": "movie", "id": 8}}}
            r_imp = asyncio.run(self.plugin.on_event(ev_imp, _cfg([wf_ev]), ctx_ev))
            self.assertEqual(r_imp["ran"], 1)
            read_langs = [p["subtitle_ref"]["language"] for n, p in ctx_ev.calls if n == "host.subtitles.v1" and p["op"] == "read" and p["target"]["id"] == 8]
            self.assertEqual(read_langs, ["en"])

        # Exhausted deadline raises structured TIMEOUT PluginError without calling host_call
        from bazarr_plugin_sdk.errors import TIMEOUT

        ctx_dead = _FakeCtx(remaining_deadline=0.0)
        wf_skip = _simple_workflow("wf_skip", steps=[{"id": "search_step", "kind": "provider_search", "target": {}, "on_error": "skip"}])
        with self.assertRaises(PluginError) as cm:
            asyncio.run(self.plugin.run({"config": _cfg([wf_skip]), "workflow_id": "wf_skip", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False}, ctx_dead))
        self.assertEqual(cm.exception.code, TIMEOUT)
        self.assertEqual(cm.exception.reason, "timeout")
        self.assertEqual(ctx_dead.calls, [])

        # Cumulative max_duration_seconds across steps rejects step 2 when deadline expires between steps
        now_box = [1000.0]
        from unittest import mock as _mock
        wf_cum = _simple_workflow(
            "wf_cum",
            max_duration_seconds=5,
            steps=[
                {"id": "step_one", "kind": "provider_search", "target": {}},
                {"id": "step_two", "kind": "builtin_tool", "target": {"tool": "sync"}},
            ],
        )
        def slow_step(p):
            now_box[0] += 6.0
            return {"found": True, "content_b64": _b64("hi"), "format": "srt"}
        ctx_cum = _FakeCtx(handlers={"host.subtitles.v1": slow_step})
        with _mock.patch.object(self.executor.time, "monotonic", side_effect=lambda: now_box[0]):
            with self.assertRaises(PluginError) as cm:
                asyncio.run(self.plugin.run({"config": _cfg([wf_cum]), "workflow_id": "wf_cum", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False}, ctx_cum))
        self.assertEqual(cm.exception.code, TIMEOUT)
        self.assertEqual(cm.exception.reason, "timeout")
        self.assertEqual(len(ctx_cum.calls), 1)
        self.assertGreater(ctx_cum.timeouts_seen[0], 0.0)
        self.assertLessEqual(ctx_cum.timeouts_seen[0], 5.0)

        # on_webhook triggers prune_if_due even without idempotency_key, and rate-limits subsequent prunes
        wf_hk = _simple_workflow("wf_hk", triggers=[{"type": "webhook", "id": "wf_hk", "enabled": True}])
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            st = self.state.StateStore(tdir)
            st.record_run("old_hk", "k1", "v0", "ok", now=1.0)
            ctx_hk = _FakeCtx(
                data_dir=tdir,
                handlers={
                    "host.media.v1": lambda p: {"arr_instance_id": 1} if p["op"] == "resolve_instance" else {"item": {"target": {"media_type": "movie", "id": 1, "arr_instance_id": 1}}},
                    "host.jobs.v1": lambda _p: {"job_id": 77, "session": "s77"},
                },
            )
            rh = asyncio.run(self.plugin.on_webhook({"hook_id": "wf_hk", "body": {"media_type": "movie", "id": 1}}, _cfg([wf_hk]), ctx_hk))
            self.assertEqual(rh["status"], 202)
            self.assertFalse(st.should_skip_run("old_hk", "k1", "v0"))
            # Adding another old row immediately is not pruned until interval passes
            st.record_run("old_hk2", "k2", "v0", "ok", now=1.0)
            self.assertEqual(st.prune_if_due(interval_seconds=3600.0), 0)
            self.assertTrue(st.should_skip_run("old_hk2", "k2", "v0"))

        # Spillover hardening is delegated to bazarr_plugin_sdk.spillover
        from bazarr_plugin_sdk import spillover

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 13 MiB raw -> ~17.3 MiB base64 > 16 MiB spillover limit
            with self.assertRaises(spillover.SpilloverError):
                spillover.pack_fields(tdir, self.executor._encode_subtitle(b"a" * (13 * 1024 * 1024)))
            real = tdir / "real.json"
            real.write_text('{"content":"ok"}', encoding="utf-8")
            os.symlink(real, tdir / "link.json")
            with self.assertRaises(spillover.SpilloverError):
                spillover.unpack_fields(tdir, {"content_file": "link.json"})
            (tdir / "nan.json").write_text('{"content":"ok","x":NaN}', encoding="utf-8")
            with self.assertRaises(spillover.SpilloverError):
                spillover.unpack_fields(tdir, {"content_file": "nan.json"})

        # Cron validation reuses bazarr_plugin_sdk.contributions.validate_cron_expression
        from bazarr_plugin_sdk import contributions as sdk_contributions

        self.assertIs(self.schema.validate_cron_expression, sdk_contributions.validate_cron_expression)

    def test_delta_review_match_subtitle_slot_translator_engine_and_run_guards(self):
        from bazarr_plugin_sdk.errors import PluginError

        # 1. match() checks subtitles (language, hi, forced, non-embedded) before has_existing_subtitle
        wf_ex = _simple_workflow(
            "wf_ex",
            match={"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": True},
        )
        ctx = _FakeCtx()
        cfg_ex = _cfg([wf_ex])
        base = {"config": cfg_ex, "target": {"media_type": "movie", "id": 1}}

        # Host sets has_existing_subtitle=True because an unrelated 'en' non-HI subtitle exists,
        # but requested 'fr' or 'en' HI must NOT match when subtitles list is provided.
        r_wrong_lang = asyncio.run(
            self.plugin.match(
                {
                    **base,
                    "has_existing_subtitle": True,
                    "subtitles": [{"language": "en", "hi": False, "forced": False, "embedded": False}],
                    "languages": [{"alpha3": "fra", "hi": False, "forced": False}],
                },
                ctx,
            )
        )
        self.assertEqual(r_wrong_lang["candidates"], [])

        r_wrong_hi = asyncio.run(
            self.plugin.match(
                {
                    **base,
                    "has_existing_subtitle": True,
                    "subtitles": [{"language": "en", "hi": False, "forced": False, "embedded": False}],
                    "languages": [{"alpha3": "eng", "hi": True, "forced": False}],
                },
                ctx,
            )
        )
        self.assertEqual(r_wrong_hi["candidates"], [])

        r_wrong_forced = asyncio.run(
            self.plugin.match(
                {
                    **base,
                    "has_existing_subtitle": True,
                    "subtitles": [{"language": "en", "hi": False, "forced": False, "embedded": False}],
                    "languages": [{"alpha3": "eng", "hi": False, "forced": True}],
                },
                ctx,
            )
        )
        self.assertEqual(r_wrong_forced["candidates"], [])

        r_embedded = asyncio.run(
            self.plugin.match(
                {
                    **base,
                    "has_existing_subtitle": True,
                    "subtitles": [{"language": "eng", "hi": False, "forced": False, "embedded": True}],
                    "languages": [{"alpha3": "eng", "hi": False, "forced": False}],
                },
                ctx,
            )
        )
        self.assertEqual(r_embedded["candidates"], [])

        r_exact = asyncio.run(
            self.plugin.match(
                {
                    **base,
                    "has_existing_subtitle": False,
                    "subtitles": [{"language": "eng", "hi": True, "forced": False, "embedded": False}],
                    "languages": [{"alpha3": "en", "hi": True, "forced": False}],
                },
                ctx,
            )
        )
        self.assertEqual(len(r_exact["candidates"]), 1)

        # Falls back to explicit has_existing_subtitle when subtitles is None
        r_fallback = asyncio.run(
            self.plugin.match(
                {**base, "has_existing_subtitle": True, "languages": [{"alpha3": "eng", "hi": False, "forced": False}]},
                ctx,
            )
        )
        self.assertEqual(len(r_fallback["candidates"]), 1)

        # 2. translator step rejects non-default/auto target.engine values
        wf_eng = _simple_workflow(
            "wf_eng",
            steps=[{"id": "tr_step", "kind": "translator", "target": {"engine": "deepl"}, "params": {"target_language": "hu"}}],
        )
        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {
                        "config": _cfg([wf_eng]),
                        "workflow_id": "wf_eng",
                        "target": {"media_type": "movie", "id": 1},
                        "target_language": "hu",
                        "content_b64": _b64("hello"),
                        "write": False,
                    },
                    ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "unsupported_target")

        # 3. run() enforces is_upgrade (workflow & provider_config) and provider_config.workflow_ids allowlist
        wf_no_up = _simple_workflow("wf_no_up", allow_upgrades=False)
        wf_yes_up = _simple_workflow("wf_yes_up", allow_upgrades=True)
        cfg_up = _cfg([wf_no_up, wf_yes_up])
        ok_ctx = _FakeCtx(handlers={"host.subtitles.v1": lambda _p: {"content_b64": _b64("hi"), "format": "srt", "language": "en"}})

        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": cfg_up, "workflow_id": "wf_no_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "search_context": {"is_upgrade": True}, "write": False},
                    ok_ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "denied")

        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": cfg_up, "workflow_id": "wf_yes_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "search_context": {"is_upgrade": True}, "provider_config": {"allow_upgrades": False}, "write": False},
                    ok_ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "denied")

        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": cfg_up, "workflow_id": "wf_yes_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "provider_config": {"workflow_ids": ["workflow:wf_no_up"]}, "write": False},
                    ok_ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "denied")
        self.assertEqual(ok_ctx.calls, [])

        res_ok = asyncio.run(
            self.plugin.run(
                {"config": cfg_up, "action_id": "wf_yes_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "search_context": {"is_upgrade": True, "profile_options": {"fallback_workflow": "workflow:wf_yes_up"}}, "provider_config": {"allow_upgrades": True, "workflow_ids": ["workflow:wf_yes_up"]}},
                ok_ctx,
            )
        )
        self.assertTrue(res_ok["ok"])
        self.assertIn("content_b64", res_ok)
        self.assertFalse(any(n == "host.subtitles.v1" and p.get("op") == "write" for n, p in ok_ctx.calls))

        # run() rejects mismatched profile_options.fallback_workflow pin and explicit write=True in provider mode
        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": cfg_up, "action_id": "wf_yes_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "search_context": {"profile_options": {"fallback_workflow": "wf_no_up"}}},
                    ok_ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "denied")

        with self.assertRaises(PluginError) as cm:
            asyncio.run(
                self.plugin.run(
                    {"config": cfg_up, "action_id": "wf_yes_up", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "search_context": {}, "write": True},
                    ok_ctx,
                )
            )
        self.assertEqual(cm.exception.reason, "denied")

        # execute_workflow defaults write to False in provider/search mode even if called directly
        direct_ctx = _FakeCtx(handlers={"host.subtitles.v1": lambda _p: {"content_b64": _b64("hi"), "format": "srt", "language": "en"}})
        direct_res = asyncio.run(
            self.wf_mod.execute_workflow(
                wf_yes_up,
                {"target": {"media_type": "movie", "id": 1}, "target_language": "en", "mode": "provider"},
                direct_ctx,
            )
        )
        self.assertTrue(direct_res["ok"])
        self.assertFalse(any(n == "host.subtitles.v1" and p.get("op") == "write" for n, p in direct_ctx.calls))

    @unittest.skipUnless(HAVE_SDK_V2, "requires bazarr-plugin-sdk 0.2.0")
    def test_sdk_conformance(self):
        from bazarr_plugin_sdk.testing import run_workflow_conformance

        wf = _simple_workflow("wf_ok")
        cfg = _cfg([wf])
        passed = run_workflow_conformance(
            self.wf_mod.WorkflowPlugin,
            samples={
                "validate": {"args": {"config": cfg}},
                "contributions": {"args": {"config": cfg}},
                "options": {"args": {"field": "preset_to_add", "config": cfg}},
                "test": {"args": {"config": cfg}},
                "match": {"args": {"request": {"config": cfg, "target": {"media_type": "movie", "id": 1}, "languages": [{"alpha3": "eng"}]}}},
                "run": {"args": {"request": {"config": cfg, "workflow_id": "wf_ok", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False}}},
                "on_task": {"args": {"task_id": "none", "config": cfg}},
                "on_event": {"args": {"event": {"type": "media_imported", "payload": {}}, "config": cfg}},
                "on_webhook": {"args": {"request": {"hook_id": "none", "body": {}}, "config": cfg}},
                "run_action": {"args": {"action": "validate_all", "config": cfg}},
            },
            host_calls={
                "host.plugins.v1": lambda _p: {"plugins": [], "builtin_tools": ["sync"]},
                "host.subtitles.v1": lambda _p: {"content_b64": _b64("hi"), "format": "srt", "language": "en"},
            },
            entry="workflow:WorkflowPlugin",
            paths=(str(PLUGIN_DIR),),
        )
        self.assertIn("process", passed)

    def test_run_upgrade_refusal_uses_declined_and_step_preserves_not_found(self):
        import asyncio
        import threading
        from bazarr_plugin_sdk import PluginContext
        from bazarr_plugin_sdk.errors import DECLINED, NOT_FOUND, PluginError

        class _Op:
            op = "run"
            deadline_ms = None

            def __init__(self, handler):
                self._h = handler
                self.cancelled = threading.Event()

            def call(self, name, params, **_kw):
                return self._h(name, params)

            def progress(self, *_a, **_kw):
                pass

        cfg = {
            "workflows_json": json.dumps(
                [
                    {
                        "id": "wf_nf",
                        "name": "NF",
                        "enabled": True,
                        "modes": ["manual", "provider"],
                        "allow_upgrades": False,
                        "match": {"media_types": ["movie"], "target_languages": ["*"], "requires_existing_subtitle": False},
                        "steps": [{"id": "s1", "kind": "provider_search", "target": {"providers": ["all"]}, "on_error": "fail"}],
                    }
                ]
            )
        }
        plugin = self.wf_mod.WorkflowPlugin()
        ctx = PluginContext(_Op(lambda _n, _p: {"candidates": []}), kind_api="bazarr.workflow.v1", heartbeat_interval=15)
        with self.assertRaises(PluginError) as up_exc:
            asyncio.run(
                plugin.run(
                    {"config": cfg, "workflow_id": "wf_nf", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "is_upgrade": True},
                    ctx,
                )
            )
        self.assertEqual(up_exc.exception.code, DECLINED)
        self.assertEqual(up_exc.exception.reason, "denied")

        with self.assertRaises(PluginError) as nf_exc:
            asyncio.run(
                plugin.run(
                    {"config": cfg, "workflow_id": "wf_nf", "target": {"media_type": "movie", "id": 1}, "target_language": "en", "write": False},
                    ctx,
                )
            )
        self.assertEqual(nf_exc.exception.code, NOT_FOUND)

    def test_layout_validation_and_unavailable_catalog_fallback(self):
        import asyncio
        import threading
        from bazarr_plugin_sdk import PluginContext
        from bazarr_plugin_sdk.errors import PluginError

        plugin = self.wf_mod.WorkflowPlugin()
        base_wf = {
            "id": "wf_layout",
            "name": "Layout Test",
            "steps": [{"id": "s1", "kind": "builtin_tool", "target": {"tool": "mods"}, "params": {"mods": ["common"]}}],
            "layout": {
                "nodes": {"entry": {"x": 60, "y": 120}, "s1": {"x": 364.25, "y": 120}},
                "viewport": {"x": -10, "y": 20, "zoom": 0.9},
            },
        }
        wfs, errs = self.wf_mod.parse_workflows({"workflows_json": json.dumps([base_wf])})
        self.assertEqual(errs, [])
        self.assertEqual(wfs[0]["layout"]["nodes"]["s1"], {"x": 364.2, "y": 120.0})
        self.assertEqual(wfs[0]["layout"]["viewport"]["zoom"], 0.9)

        bad_wf = dict(base_wf, layout={"nodes": {"BAD KEY": {"x": 1, "y": 2}}, "viewport": {"x": 0, "y": 0, "zoom": 9}})
        _, bad_errs = self.wf_mod.parse_workflows({"workflows_json": json.dumps([bad_wf])})
        self.assertGreaterEqual(len(bad_errs), 2)

        def _deny(_name, _payload):
            raise PluginError("internal", "no host call with that name")

        class _Op:
            op = "test"
            deadline_ms = None

            def __init__(self, handler):
                self._h = handler
                self.cancelled = threading.Event()

            def call(self, name, params, **_kw):
                return self._h(name, params)

            def progress(self, *_a, **_kw):
                pass

        ctx = PluginContext(_Op(_deny), kind_api="bazarr.workflow.v1", heartbeat_interval=15)
        cfg = {"workflows_json": json.dumps([base_wf])}
        test_res = asyncio.run(plugin.test(cfg, ctx))
        self.assertTrue(test_res["ok"])
        self.assertFalse(test_res["catalog_checked"])
        self.assertTrue(test_res["warnings"])

        plan_res = asyncio.run(plugin.run_action("dry_run_plan", cfg, ctx))
        self.assertTrue(plan_res["ok"])
        self.assertFalse(plan_res["catalog_checked"])
        self.assertEqual(plan_res["plans"][0]["primary_order"], ["s1"])

    def test_missing_subtitle_contributions_and_optional_context_memory_translator(self):
        import asyncio
        import base64
        import threading
        from bazarr_plugin_sdk import PluginContext
        from bazarr_plugin_sdk.errors import CANCELLED, PluginError

        # 1. build_contributions emits requires_existing_subtitle=False manual workflows into BOTH media_actions & subtitle_actions
        wf_missing = {
            "id": "transcribe_repair_translate",
            "name": "Transcribe, Repair, and Translate",
            "description": "Full pipeline",
            "enabled": True,
            "modes": ["manual"],
            "match": {
                "media_types": ["episode", "movie", "sports", "source"],
                "target_languages": ["*"],
                "hi": "any",
                "forced": "any",
                "requires_existing_subtitle": False,
            },
            "steps": [
                {
                    "id": "translate",
                    "label": "Translate subtitle",
                    "kind": "translator",
                    "target": {"engine": "default"},
                    "params": {"target_language": "$target_lang", "use_context_memory": True},
                    "on_error": "fail",
                }
            ],
        }
        wfs, errs = self.wf_mod.parse_workflows({"workflows_json": json.dumps([wf_missing])})
        self.assertEqual(errs, [])
        contrib = self.wf_mod.build_contributions(wfs)
        m_acts = [a for a in contrib["media_actions"] if a["id"] == "transcribe_repair_translate"]
        s_acts = [a for a in contrib["subtitle_actions"] if a["id"] == "transcribe_repair_translate"]
        self.assertEqual(len(m_acts), 1)
        self.assertEqual(len(s_acts), 1)
        self.assertIsNot(m_acts[0], s_acts[0])
        self.assertFalse(s_acts[0]["requires_existing_subtitle"])
        self.assertEqual(s_acts[0]["group"], "Workflows")

        # 2. Executor translator step: uses context_memory.v1 when installed, falls back when absent, propagates CANCELLED
        srt_in = b"1\n00:00:01,000 --> 00:00:02,000\nHello sleeve.\n"
        srt_cm_out = b"1\n00:00:01,000 --> 00:00:02,000\nSzia burok.\n"
        srt_fb_out = b"1\n00:00:01,000 --> 00:00:02,000\nSzia ujj.\n"

        base_req = {
            "config": _cfg([wf_missing]),
            "workflow_id": "transcribe_repair_translate",
            "target": {"media_type": "episode", "id": 3},
            "target_language": "hu",
            "source_language": "auto",
            "content_b64": base64.b64encode(srt_in).decode("ascii"),
            "format": "srt",
            "write": False,
        }

        # 2a. context_memory installed -> calls host.plugins.v1 call(context_memory, target_op="run")
        seen_cm: list[dict] = []

        def _plug_cm(payload):
            if payload.get("op") == "list":
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if payload.get("op") == "call" and payload.get("plugin_id") == "context_memory":
                seen_cm.append(payload)
                return {"ok": True, "content_b64": base64.b64encode(srt_cm_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.plugins.v1 call {payload}")

        ctx_cm = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_cm,
            }
        )
        res_cm = asyncio.run(self.plugin.run(base_req, ctx_cm))
        self.assertEqual(len(seen_cm), 1)
        self.assertEqual(seen_cm[0]["target_op"], "run")
        self.assertEqual(seen_cm[0]["request"]["op"], "translate_with_context")
        self.assertEqual(seen_cm[0]["request"]["source_lang"], "")
        self.assertEqual(seen_cm[0]["request"]["target_lang"], "hu")
        self.assertEqual(base64.b64decode(res_cm["content_b64"]), srt_cm_out)

        # 2b. context_memory NOT installed -> falls back cleanly to host.subtitles.v1 translate
        seen_fb: list[dict] = []

        def _sub_fb(payload):
            if payload.get("op") == "translate":
                seen_fb.append(payload)
                return {"content_b64": base64.b64encode(srt_fb_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.subtitles.v1 call {payload}")

        ctx_fb = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": lambda p: {"plugins": []} if p.get("op") == "list" else (_ for _ in ()).throw(AssertionError(p)),
                "host.subtitles.v1": _sub_fb,
            }
        )
        res_fb = asyncio.run(self.plugin.run(base_req, ctx_fb))
        self.assertEqual(len(seen_fb), 1)
        self.assertEqual(base64.b64decode(res_fb["content_b64"]), srt_fb_out)

        # 2c. CANCELLED from context_memory must NEVER be swallowed into fallback
        def _plug_cancel(payload):
            if payload.get("op") == "list":
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if payload.get("op") == "call":
                raise PluginError(CANCELLED, "user cancelled")
            raise AssertionError(f"Should not fall back on CANCELLED: {payload}")

        ctx_cancel = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_cancel,
            }
        )
        with self.assertRaises(PluginError) as c_exc:
            asyncio.run(self.plugin.run(base_req, ctx_cancel))
        self.assertEqual(c_exc.exception.code, CANCELLED)

        # 2d. Older context_memory provider that omits content_b64/content -> falls back cleanly to standard translate
        seen_legacy_fb: list[dict] = []

        def _plug_legacy_cm(payload):
            if payload.get("op") == "list":
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if payload.get("op") == "call":
                return {"ok": True, "translated_cues": ["old-contract-only"]}
            raise AssertionError(f"Unexpected host.plugins.v1 call {payload}")

        def _sub_legacy_fb(payload):
            if payload.get("op") == "translate":
                seen_legacy_fb.append(payload)
                return {"content_b64": base64.b64encode(srt_fb_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.subtitles.v1 call {payload}")

        ctx_legacy_cm = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_legacy_cm,
                "host.subtitles.v1": _sub_legacy_fb,
            }
        )
        res_legacy = asyncio.run(self.plugin.run(base_req, ctx_legacy_cm))
        self.assertEqual(len(seen_legacy_fb), 1)
        self.assertEqual(base64.b64decode(res_legacy["content_b64"]), srt_fb_out)

    def test_context_enrich_step_validation_availability_and_execution(self):
        # 1. Schema validation & default capability target
        wf = {
            "id": "enrich_transcribe_translate",
            "name": "Enrich, Transcribe, and Translate",
            "enabled": True,
            "modes": ["manual"],
            "match": {
                "media_types": ["episode", "movie", "sports", "source"],
                "target_languages": ["*"],
                "requires_existing_subtitle": False,
            },
            "steps": [
                {
                    "id": "enrich",
                    "label": "Enrich Context Memory",
                    "kind": "context_enrich",
                    "target": {},
                    "params": {"min_active_entries": 3, "sources": ["wikidata", "tmdb"]},
                    "on_error": "skip",
                },
                {
                    "id": "transcribe",
                    "label": "Transcribe audio",
                    "kind": "transcriber",
                    "target": {"plugin_id": "auto"},
                    "params": {},
                    "on_error": "fail",
                },
                {
                    "id": "translate",
                    "label": "Translate subtitle",
                    "kind": "translator",
                    "target": {"engine": "default"},
                    "params": {"target_language": "$target_lang", "use_context_memory": True},
                    "on_error": "fail",
                },
            ],
        }
        val = self.plugin.validate(_cfg([wf]))
        self.assertTrue(val["valid"], val)

        # 2. Availability helper reports active vs absent context_memory.v1 cleanly
        step_norm = self.schema.validate_workflows_list([wf])[0][0]["steps"][0]
        self.assertEqual(step_norm["target"]["capability"], "context_memory.v1")
        ok_avail, msg_avail = self.executor.resolve_step_availability(
            step_norm,
            {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]},
        )
        self.assertTrue(ok_avail)
        self.assertEqual(msg_avail, "context_memory:context_memory")
        ok_miss, _ = self.executor.resolve_step_availability(step_norm, {"plugins": []})
        self.assertFalse(ok_miss)

        # 3. Full execution: context_enrich invokes auto_enrich, preserves subtitle state for transcribe -> translate
        seen_ops: list[tuple[str, dict]] = []
        srt_in = b"1\n00:00:01,000 --> 00:00:03,000\nHello Kovacs.\n"
        srt_out = b"1\n00:00:01,000 --> 00:00:03,000\nSzia Kovacs.\n"

        def _plug_ok(payload):
            op = payload.get("op")
            if op == "list" and payload.get("provides") == "context_memory.v1":
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if op == "catalog":
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if op == "call":
                req_inner = payload.get("request") or {}
                seen_ops.append((str(req_inner.get("op")), req_inner))
                if req_inner.get("op") == "auto_enrich":
                    return {"ok": True, "skipped": False, "added": {"entities": 5}}
                if req_inner.get("op") == "translate_with_context":
                    return {"ok": True, "content_b64": base64.b64encode(srt_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.plugins.v1 call: {payload}")

        def _sub_ok(payload):
            if payload.get("op") == "transcribe":
                return {"content_b64": base64.b64encode(srt_in).decode("ascii"), "format": "srt", "language": "en"}
            raise AssertionError(f"Unexpected host.subtitles.v1 call: {payload}")

        run_req = {
            "config": _cfg([wf]),
            "workflow_id": "enrich_transcribe_translate",
            "target": {"media_type": "episode", "id": 3},
            "target_language": "hu",
            "write": False,
        }
        ctx_ok = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_ok,
                "host.subtitles.v1": _sub_ok,
            }
        )
        res_ok = asyncio.run(self.plugin.run(run_req, ctx_ok))
        self.assertEqual([op for op, _ in seen_ops], ["auto_enrich", "translate_with_context"])
        self.assertEqual(seen_ops[0][1]["min_active_entries"], 3)
        self.assertEqual(seen_ops[0][1]["sources"], ["wikidata", "tmdb"])
        self.assertEqual([s["status"] for s in res_ok["step_trace"]], ["ok", "ok", "ok"])
        self.assertEqual(base64.b64decode(res_ok["content_b64"]), srt_out)

        # 4. Missing context_memory plugin with on_error='skip' skips cleanly and completes transcribe -> standard translate
        def _plug_none(payload):
            if payload.get("op") in ("list", "catalog"):
                return {"plugins": []}
            raise AssertionError(f"Unexpected host.plugins.v1 call: {payload}")

        def _sub_fb(payload):
            if payload.get("op") == "transcribe":
                return {"content_b64": base64.b64encode(srt_in).decode("ascii"), "format": "srt", "language": "en"}
            if payload.get("op") == "translate":
                return {"content_b64": base64.b64encode(srt_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.subtitles.v1 call: {payload}")

        ctx_skip = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_none,
                "host.subtitles.v1": _sub_fb,
            }
        )
        res_skip = asyncio.run(self.plugin.run(run_req, ctx_skip))
        self.assertEqual([s["status"] for s in res_skip["step_trace"]], ["skipped", "ok", "ok"])
        self.assertEqual(base64.b64decode(res_skip["content_b64"]), srt_out)

        # 5. auto_enrich returning {"ok": False} honors on_error ("skip" -> skipped, "fail" -> raises PluginError)
        def _plug_enrich_fail(payload):
            op = payload.get("op")
            if op in ("list", "catalog"):
                return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
            if op == "call":
                req_inner = payload.get("request") or {}
                if req_inner.get("op") == "auto_enrich":
                    return {"ok": False, "error": "upstream_timeout", "skipped": False}
                if req_inner.get("op") == "translate_with_context":
                    return {"ok": True, "content_b64": base64.b64encode(srt_out).decode("ascii"), "format": "srt"}
            raise AssertionError(f"Unexpected host.plugins.v1 call: {payload}")

        ctx_fail_skip = _FakeCtx(
            handlers={
                "host.media.v1": lambda _p: {"media": {"media_type": "episode", "id": 3, "title": "Altered Carbon"}, "subtitles": []},
                "host.plugins.v1": _plug_enrich_fail,
                "host.subtitles.v1": _sub_ok,
            }
        )
        res_fail_skip = asyncio.run(self.plugin.run(run_req, ctx_fail_skip))
        self.assertEqual([s["status"] for s in res_fail_skip["step_trace"]], ["skipped", "ok", "ok"])

        from bazarr_plugin_sdk.errors import PluginError

        wf_fail = copy.deepcopy(wf)
        wf_fail["steps"][0]["on_error"] = "fail"
        with self.assertRaises(PluginError) as ef_exc:
            asyncio.run(self.plugin.run({**run_req, "config": _cfg([wf_fail])}, ctx_fail_skip))
        self.assertEqual(ef_exc.exception.reason, "enrich_failed")

    def test_on_task_missing_subtitles_stable_pagination_when_completed_items_vanish(self):
        from bazarr_plugin_sdk.errors import PluginError

        # 1. Exact Codex scenario: max_items_per_run=2, only_unprocessed=True -> page_size=4.
        #    Items 1..3 do not match target language 'fr'; items 4 and 5 match 'fr'; item 6 does not.
        #    When item 4 completes and vanishes from the host's live missing_only list,
        #    item 5 MUST NOT be skipped!
        wf = _simple_workflow(
            "nightly_fr",
            match={"media_types": ["movie"], "target_languages": ["fr"]},
            task={
                "enabled": True,
                "schedule": {"type": "interval", "hours": 6},
                "scope": "missing_subtitles",
                "max_items_per_run": 2,
                "only_unprocessed": True,
                "continue_on_error": True,
            },
        )
        def _missing_item(mid: int, langs: list[str]) -> dict:
            return {
                "target": {"media_type": "movie", "id": mid},
                "has_file": True,
                "source_version": "v1",
                "missing_subtitles": list(langs),
                "subtitles": [],
                "audio_languages": ["en"],
            }

        live_items = [
            _missing_item(1, ["en"]),
            _missing_item(2, ["en"]),
            _missing_item(3, ["en"]),
            _missing_item(4, ["fr"]),
            _missing_item(5, ["fr"]),
            _missing_item(6, ["en"]),
        ]
        written_ids: list[int] = []

        def fake_media(p):
            self.assertEqual(p["op"], "list_items")
            self.assertTrue(p["missing_only"])
            missing_now = [it for it in live_items if it["missing_subtitles"]]
            return {"items": missing_now[p["offset"] : p["offset"] + p["limit"]]}

        def fake_sub(p):
            if p["op"] == "transcribe":
                return {"content_b64": _b64("bonjour"), "format": "srt", "language": p.get("language") or "fr"}
            if p["op"] == "write":
                mid = int(p["target"]["id"])
                written_ids.append(mid)
                lang = str(p.get("language") or "")
                for it in live_items:
                    if it["target"]["id"] == mid and lang in it["missing_subtitles"]:
                        it["missing_subtitles"] = [x for x in it["missing_subtitles"] if x != lang]
                return {"file_version": "v2"}
            raise AssertionError(p)

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _FakeCtx(
                data_dir=Path(tmp),
                handlers={"host.media.v1": fake_media, "host.subtitles.v1": fake_sub},
            )
            res = asyncio.run(self.plugin.on_task("nightly_fr", _cfg([wf]), ctx))
            self.assertEqual(res, {"ok": True, "processed": 2, "skipped": 0, "failed": 0})
            self.assertEqual(written_ids, [4, 5])

        # 2. Failure on one item with continue_on_error=True while another completes and shrinks
        #    missing_only results: next round must find shifted item 7 without re-running failed item 4.
        live_items_2 = [
            _missing_item(1, ["en"]),
            _missing_item(2, ["en"]),
            _missing_item(3, ["en"]),
            _missing_item(4, ["fr"]),
            _missing_item(5, ["fr"]),
            _missing_item(6, ["en"]),
            _missing_item(7, ["fr"]),
        ]
        attempted_ids_2: list[int] = []
        written_ids_2: list[int] = []

        def fake_media_2(p):
            missing_now = [it for it in live_items_2 if it["missing_subtitles"]]
            return {"items": missing_now[p["offset"] : p["offset"] + p["limit"]]}

        def fake_sub_2(p):
            mid = int(p["target"]["id"])
            if p["op"] == "transcribe":
                attempted_ids_2.append(mid)
                if mid == 4:
                    raise PluginError("internal", "transient error on 4")
                return {"content_b64": _b64("bonjour"), "format": "srt", "language": "fr"}
            if p["op"] == "write":
                written_ids_2.append(mid)
                for it in live_items_2:
                    if it["target"]["id"] == mid:
                        it["missing_subtitles"] = []
                return {"file_version": "v2"}
            raise AssertionError(p)

        with tempfile.TemporaryDirectory() as tmp:
            ctx2 = _FakeCtx(
                data_dir=Path(tmp),
                handlers={"host.media.v1": fake_media_2, "host.subtitles.v1": fake_sub_2},
            )
            res2 = asyncio.run(self.plugin.on_task("nightly_fr", _cfg([wf]), ctx2))
            self.assertEqual(res2, {"ok": False, "processed": 2, "skipped": 0, "failed": 1})
            self.assertEqual(written_ids_2, [5, 7])
            self.assertEqual(attempted_ids_2, [4, 5, 7])

    def test_language_variants_stay_distinct_and_bazarr_codes_match_their_tags(self):
        norm = self.schema.normalize_lang
        for same in (
            ("pt-BR", "pt_br", "pob", "pb", "pb:hi"),
            ("zh-TW", "zh-Hant", "zh-Hant-HK", "zht", "zt"),
            ("es-MX", "es-419", "spl", "ea"),
            ("pt", "pt-PT", "por"),
            ("zh", "zh-CN", "zh-Hans", "zho", "chi"),
            ("en", "en-US", "en_GB", "eng"),
        ):
            with self.subTest(same=same):
                self.assertEqual(len({norm(code) for code in same}), 1, {code: norm(code) for code in same})
        for a, b in (("pt", "pt-BR"), ("zh-CN", "zh-TW"), ("es", "es-MX")):
            with self.subTest(a=a, b=b):
                self.assertNotEqual(norm(a), norm(b))
                when = {"source_lang_ne_target": True}
                self.assertTrue(self.executor.evaluate_when(when, {"source_lang": a, "target_lang": b}))
                self.assertFalse(self.schema.lang_matches_list(a, [b]))
        self.assertFalse(
            self.executor.evaluate_when({"source_lang_ne_target": True}, {"source_lang": "pt-BR", "target_lang": "pb"})
        )
        self.assertTrue(self.schema.lang_matches_list("zt", ["zh-TW"]))

    def test_provider_match_filters_on_the_requested_country(self):
        cfg = _cfg([_simple_workflow("brazil", match={
            "media_types": ["movie"], "target_languages": ["pt-BR"], "hi": "any", "forced": "any",
            "requires_existing_subtitle": False,
        })])
        request = {
            "config": cfg,
            "target": {"media_type": "movie", "id": 1},
            "languages": [
                {"alpha3": "por", "hi": False, "forced": False},
                {"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False},
            ],
        }
        found = asyncio.run(self.plugin.match(request, _FakeCtx()))["candidates"]
        self.assertEqual(
            [c["language"] for c in found],
            [{"alpha3": "por", "country_alpha2": "BR", "hi": False, "forced": False}],
        )

    def _run_variant_request(self, heard: str, **request: Any):
        """Run transcribe then translate-if-different for one provider request."""
        srt = "1\n00:00:01,000 --> 00:00:02,000\nx\n"

        def subs_h(p):
            if p["op"] == "transcribe":
                return {"content_b64": _b64(srt), "format": "srt", "language": heard}
            return {"content_b64": _b64(srt), "format": "srt", "language": p["target_language"]}

        wf = _simple_workflow("variant", steps=[
            {"id": "transcribe", "label": "T", "kind": "transcriber", "target": {"plugin_id": "auto"}},
            {
                "id": "translate", "label": "L", "kind": "translator", "target": {"engine": "default"},
                "params": {"target_language": "$target_lang"}, "when": {"source_lang_ne_target": True},
            },
        ])
        ctx = _FakeCtx(handlers={"host.subtitles.v1": subs_h})
        parsed, errors = self.schema.parse_workflows(_cfg([wf]))
        self.assertEqual(errors, [])
        out = asyncio.run(self.executor.execute_workflow(
            parsed[0], {"target": {"media_type": "movie", "id": 1}, "mode": "provider", **request}, ctx,
        ))
        return out, [(p["op"], p["target_language"]) for _, p in ctx.calls]

    def test_provider_run_keeps_the_requested_variant(self):
        # The transcriber and the host search know no variant codes, so they get the plain language.
        # Speech does not tell Brazilian from European Portuguese, so that transcript needs no translation.
        out, ops = self._run_variant_request("por", target_language="por", country_alpha2="BR")
        self.assertEqual(ops, [("transcribe", "pt")])
        self.assertEqual(out["language"], "pb")

        # Chinese is transcribed in Simplified script, so Traditional still has to be translated.
        out, ops = self._run_variant_request("zho", target_language="zho", country_alpha2="TW")
        self.assertEqual(ops, [("transcribe", "zh"), ("translate", "zt")])
        self.assertEqual(out["language"], "zt")

        # A request without a variant is passed on as it came.
        out, ops = self._run_variant_request("eng", target_language="hun")
        self.assertEqual(ops, [("transcribe", "hun"), ("translate", "hun")])

    def test_provider_search_step_asks_for_the_plain_language(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nx\n"
        wf = _simple_workflow("search", steps=[
            {"id": "find", "label": "F", "kind": "provider_search", "target": {"providers": ["all"]}},
        ])
        ctx = _FakeCtx(handlers={"host.subtitles.v1": lambda p: {"found": True, "content_b64": _b64(srt), "format": "srt"}})
        parsed, _ = self.schema.parse_workflows(_cfg([wf]))
        out = asyncio.run(self.executor.execute_workflow(
            parsed[0],
            {"target": {"media_type": "movie", "id": 1}, "mode": "provider", "target_language": "por", "country_alpha2": "BR"},
            ctx,
        ))
        self.assertEqual(ctx.calls[0][1]["target_language"], "pt")
        self.assertEqual(out["language"], "pt")

    def test_post_processor_step_forwards_hi_and_forced(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nx\n"
        seen: list[dict[str, Any]] = []

        def plugins_h(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "mkv_remux", "kind": "post_processor", "provides": []}]}
            seen.append(p["request"])
            return {"content_b64": _b64(srt), "format": "srt"}

        wf = _simple_workflow("remux", steps=[
            {"id": "remux", "label": "R", "kind": "post_processor", "target": {"plugin_id": "mkv_remux"}},
        ])
        parsed, errors = self.schema.parse_workflows(_cfg([wf]))
        self.assertEqual(errors, [])
        for hi, forced in ((True, False), (False, True), (False, False)):
            with self.subTest(hi=hi, forced=forced):
                seen.clear()
                ctx = _FakeCtx(handlers={"host.plugins.v1": plugins_h})
                asyncio.run(self.executor.execute_workflow(parsed[0], {
                    "target": {"media_type": "movie", "id": 1}, "content_b64": _b64(srt), "format": "srt",
                    "target_language": "en", "hi": hi, "forced": forced, "write": False,
                }, ctx))
                self.assertIs(seen[0]["hi"], hi)
                self.assertIs(seen[0]["forced"], forced)

    def _batch_hook(self, tmp: str, fail_on: dict[str, int | None], error: type[BaseException] | None = None):
        """A batch webhook whose job queue refuses the target id in ``fail_on['id']``."""
        from bazarr_plugin_sdk.errors import RATE_LIMITED, PluginError

        cfg = _cfg([_simple_workflow("batch_hook", triggers=[{
            "type": "webhook", "id": "batch_hook", "enabled": True, "allow_batch": True, "max_targets": 5,
        }])])
        queued: list[int] = []

        def media_h(p):
            return {"arr_instance_id": 1} if p["op"] == "resolve_instance" else {"item": {"target": p["target"]}}

        def jobs_h(p):
            tid = p["request"]["target"]["id"]
            if tid == fail_on["id"]:
                raise error("worker died") if error else PluginError(RATE_LIMITED, "queue is full")
            queued.append(tid)
            return {"job_id": 100 + tid, "session": "s"}

        ctx = _FakeCtx(data_dir=Path(tmp), handlers={"host.media.v1": media_h, "host.jobs.v1": jobs_h})

        def post(ids, digest="d1"):
            return asyncio.run(self.plugin.on_webhook({
                "hook_id": "batch_hook", "body_sha256": digest,
                "body": {"media_type": "movie", "ids": ids, "idempotency_key": "k"},
            }, cfg, ctx))

        return post, queued

    def test_on_webhook_retry_queues_only_the_targets_left_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            fail_on: dict[str, int | None] = {"id": 2}
            post, queued = self._batch_hook(tmp, fail_on)

            self.assertEqual(post([1, 2, 3])["status"], 429)
            self.assertEqual(queued, [1])
            # Still refused: nothing is queued twice, and the key stays bound to its payload.
            self.assertEqual(post([1, 2, 3])["status"], 429)
            self.assertEqual(queued, [1])
            self.assertEqual(post([1, 2], digest="d2")["status"], 409)

            fail_on["id"] = None
            done = post([1, 2, 3])
            self.assertEqual(done["status"], 202)
            self.assertEqual(queued, [1, 2, 3])
            self.assertEqual([j["job_id"] for j in done["body"]["jobs"]], [101, 102, 103])

            again = post([1, 2, 3])
            self.assertEqual(again["status"], 200)
            self.assertTrue(again["body"]["duplicate"])
            self.assertEqual([j["job_id"] for j in again["body"]["jobs"]], [101, 102, 103])
            self.assertEqual(queued, [1, 2, 3])

    def test_on_webhook_resumes_after_the_worker_dies_mid_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            fail_on: dict[str, int | None] = {"id": 2}
            post, queued = self._batch_hook(tmp, fail_on, error=RuntimeError)
            with self.assertRaises(RuntimeError):
                post([1, 2])

            # While the claim is fresh, a second request reports it as in progress, not as finished.
            busy = post([1, 2])
            self.assertEqual(busy["status"], 200)
            self.assertEqual(busy["body"]["status"], "claiming")
            self.assertNotIn("jobs", busy["body"])

            conn = sqlite3.connect(str(Path(tmp) / "state.db"))
            conn.execute("UPDATE workflow_runs SET updated_at = updated_at - 1000")
            conn.commit()
            conn.close()
            fail_on["id"] = None
            self.assertEqual(post([1, 2])["status"], 202)
            self.assertEqual(queued, [1, 2])

    def test_terminal_remux_sidecar_removed_suppresses_final_write(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nhello\n"
        writes: list[dict[str, Any]] = []

        def make_subs_handler():
            def subs_h(p):
                if p["op"] == "read":
                    return {"content_b64": _b64(srt), "format": "srt", "language": "en", "hi": False, "forced": False, "file_version": "v1"}
                if p["op"] == "write":
                    writes.append(dict(p))
                    return {"file_version": "v2"}
                if p["op"] == "translate":
                    return {"content_b64": _b64(srt), "format": "srt"}
                return {}
            return subs_h

        # 1. Terminal mkv_remux with sidecar_removed=True (and passthrough bytes) suppresses final sidecar write.
        def plugins_removed_passthrough(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "mkv_remux", "kind": "post_processor", "provides": ["subtitle.mkv_remux.v1"]}]}
            return {"content_b64": _b64(srt), "format": "srt", "status": "remuxed", "sidecar_removed": True}

        wf_remux = _simple_workflow(
            "remux_remove",
            match={"requires_existing_subtitle": True},
            steps=[{
                "id": "remux",
                "label": "Remux",
                "kind": "post_processor",
                "target": {"plugin_id": "mkv_remux"},
                "params": {"remove_sidecar": True},
            }],
        )
        parsed, errors = self.schema.parse_workflows(_cfg([wf_remux]))
        self.assertEqual(errors, [])

        writes.clear()
        ctx = _FakeCtx(handlers={"host.plugins.v1": plugins_removed_passthrough, "host.subtitles.v1": make_subs_handler()})
        out = asyncio.run(self.executor.execute_workflow(parsed[0], {
            "target": {"media_type": "movie", "id": 10},
            "target_language": "en",
            "write": True,
        }, ctx))
        self.assertTrue(out["ok"])
        self.assertFalse(out["written"])
        self.assertTrue(out["sidecar_removed"])
        self.assertEqual(writes, [])
        self.assertTrue(out["step_trace"][0].get("sidecar_removed"))

        # 2. Terminal mkv_remux returning sidecar_removed=True without passthrough bytes also succeeds cleanly.
        def plugins_removed_no_content(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "mkv_remux", "kind": "post_processor", "provides": ["subtitle.mkv_remux.v1"]}]}
            return {"format": "srt", "status": "remuxed", "sidecar_removed": True}

        writes.clear()
        ctx_nc = _FakeCtx(handlers={"host.plugins.v1": plugins_removed_no_content, "host.subtitles.v1": make_subs_handler()})
        out_nc = asyncio.run(self.executor.execute_workflow(parsed[0], {
            "target": {"media_type": "movie", "id": 10},
            "target_language": "en",
            "write": True,
        }, ctx_nc))
        self.assertTrue(out_nc["ok"])
        self.assertFalse(out_nc["written"])
        self.assertTrue(out_nc["sidecar_removed"])
        self.assertEqual(writes, [])

        # 3. Trailing skipped step preserves sidecar_removed and still suppresses write.
        wf_trailing_skip = _simple_workflow(
            "remux_then_skipped",
            match={"requires_existing_subtitle": True},
            steps=[
                {"id": "remux", "label": "Remux", "kind": "post_processor", "target": {"plugin_id": "mkv_remux"}},
                {
                    "id": "tr_skip",
                    "label": "Translate",
                    "kind": "translator",
                    "depends_on": ["remux"],
                    "when": {"source_lang_ne_target": True},
                },
            ],
        )
        parsed_skip, errors = self.schema.parse_workflows(_cfg([wf_trailing_skip]))
        self.assertEqual(errors, [])
        writes.clear()
        ctx_skip = _FakeCtx(handlers={"host.plugins.v1": plugins_removed_passthrough, "host.subtitles.v1": make_subs_handler()})
        out_skip = asyncio.run(self.executor.execute_workflow(parsed_skip[0], {
            "target": {"media_type": "movie", "id": 10},
            "target_language": "en",
            "write": True,
        }, ctx_skip))
        self.assertTrue(out_skip["ok"])
        self.assertFalse(out_skip["written"])
        self.assertTrue(out_skip["sidecar_removed"])
        self.assertEqual(writes, [])

        # 4. Non-terminal remux followed by an active translator writes the newly translated target subtitle.
        writes.clear()
        ctx_tr = _FakeCtx(handlers={"host.plugins.v1": plugins_removed_passthrough, "host.subtitles.v1": make_subs_handler()})
        out_tr = asyncio.run(self.executor.execute_workflow(parsed_skip[0], {
            "target": {"media_type": "movie", "id": 10},
            "target_language": "hu",
            "write": True,
        }, ctx_tr))
        self.assertTrue(out_tr["ok"])
        self.assertTrue(out_tr["written"])
        self.assertNotIn("sidecar_removed", out_tr)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["language"], "hu")

        # 5. Terminal remux with sidecar_removed=False still performs the final sidecar write.
        def plugins_kept(p):
            if p["op"] == "catalog":
                return {"plugins": [{"id": "mkv_remux", "kind": "post_processor", "provides": ["subtitle.mkv_remux.v1"]}]}
            return {"content_b64": _b64(srt), "format": "srt", "status": "remuxed", "sidecar_removed": False}

        writes.clear()
        ctx_kept = _FakeCtx(handlers={"host.plugins.v1": plugins_kept, "host.subtitles.v1": make_subs_handler()})
        out_kept = asyncio.run(self.executor.execute_workflow(parsed[0], {
            "target": {"media_type": "movie", "id": 10},
            "target_language": "en",
            "write": True,
        }, ctx_kept))
        self.assertTrue(out_kept["ok"])
        self.assertTrue(out_kept["written"])
        self.assertEqual(len(writes), 1)


if __name__ == "__main__":
    unittest.main()
