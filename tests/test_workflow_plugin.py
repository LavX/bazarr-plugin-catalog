"""Unit, manifest, SQLite concurrency, and conformance tests for plugins/workflow."""

from __future__ import annotations

import asyncio
import base64
import copy
import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "workflow"
def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_SDK_V2 = _has_module("bazarr_plugin_sdk.workflow.v1")


def _ensure_workflow_sdk() -> None:
    """Install a minimal SDK 0.2.0 shim only when the host environment lacks it."""
    if HAVE_SDK_V2:
        return
    if "bazarr_plugin_sdk" not in sys.modules:
        if _has_module("bazarr_plugin_sdk"):
            import bazarr_plugin_sdk  # noqa: F401
        else:
            pkg = types.ModuleType("bazarr_plugin_sdk")
            pkg.__path__ = []
            sys.modules["bazarr_plugin_sdk"] = pkg
    if not hasattr(sys.modules["bazarr_plugin_sdk"], "PluginContext"):
        class PluginContext:
            pass
        sys.modules["bazarr_plugin_sdk"].PluginContext = PluginContext
    if "bazarr_plugin_sdk.fs" not in sys.modules:
        if _has_module("bazarr_plugin_sdk.fs"):
            import bazarr_plugin_sdk.fs  # noqa: F401
        else:
            fs_mod = types.ModuleType("bazarr_plugin_sdk.fs")
            def write_file(path, data, encoding="utf-8"):
                p = Path(path)
                p.write_bytes(data.encode(encoding) if isinstance(data, str) else data)
                return p
            fs_mod.write_file = write_file
            sys.modules["bazarr_plugin_sdk.fs"] = fs_mod
            sys.modules["bazarr_plugin_sdk"].fs = fs_mod
    if "bazarr_plugin_sdk.errors" not in sys.modules:
        if _has_module("bazarr_plugin_sdk.errors"):
            import bazarr_plugin_sdk.errors  # noqa: F401
        else:
            err_mod = types.ModuleType("bazarr_plugin_sdk.errors")
            class PluginError(Exception):
                def __init__(self, code, message="", *, reason=None, **_kw):
                    super().__init__(f"{code}: {message}")
                    self.code = code
                    self.message = message
                    self.reason = reason
            err_mod.PluginError = PluginError
            sys.modules["bazarr_plugin_sdk.errors"] = err_mod
    err_mod = sys.modules["bazarr_plugin_sdk.errors"]
    for name, value in (
        ("CANCELLED", "cancelled"),
        ("DECLINED", "declined"),
        ("QUOTA_EXHAUSTED", "quota_exhausted"),
    ):
        if not hasattr(err_mod, name):
            setattr(err_mod, name, value)
    if "bazarr_plugin_sdk.workflow.v1" not in sys.modules:
        wf_pkg = types.ModuleType("bazarr_plugin_sdk.workflow")
        wf_pkg.__path__ = []
        v1 = types.ModuleType("bazarr_plugin_sdk.workflow.v1")
        v1.KIND_API = "bazarr.workflow.v1"
        class WorkflowPlugin:
            kind_apis = ("bazarr.workflow.v1",)
            max_in_flight = 4
        v1.WorkflowPlugin = WorkflowPlugin
        sys.modules["bazarr_plugin_sdk.workflow"] = wf_pkg
        sys.modules["bazarr_plugin_sdk.workflow.v1"] = v1


def _load_workflow_modules():
    _ensure_workflow_sdk()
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
    ) -> None:
        self.data_dir = data_dir
        self.temp_dir = temp_dir
        self.artifacts_dir = None
        self.is_cancelled = False
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.progress_events: list[tuple[int, int, str]] = []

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
        self.assertEqual(manifest["version"], "0.1.0")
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
        self.assertEqual({a["id"] for a in c["subtitle_actions"]}, {"sync_repair", "repair_translate"})
        self.assertEqual({a["id"] for a in c["media_actions"]}, {"transcribe_repair_translate", "search_repair"})
        self.assertIsInstance(c["selectable_options"], dict)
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
        for expr in ("0 * * * *", "*/15 * * * *", "0,30 2 * * *", "55 23 * * mon", "5 0 * * wed", "55,5 1,3 * * *"):
            with self.subTest(valid_cron=expr):
                self.schema.validate_cron_expression(expr)

        for expr in ("*/10 * * * *", "0,14 * * * *", "55,5 * * * *", "55,5 1,2 * * *", "55,5 23,0 * * *", "0 0 31 2 *", "0 * * *"):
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
        self.assertEqual(cm.exception.code, QUOTA_EXHAUSTED)

        # Spillover > 512 KiB
        big_text = "A" * (600 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            saw_content_file = False

            def sub_big(p):
                nonlocal saw_content_file
                if p["op"] == "transcribe":
                    fname = "tr_out.json"
                    (tdir / fname).write_text(json.dumps({"content_b64": _b64(big_text)}), encoding="utf-8")
                    return {"content_file": fname, "format": "srt", "language": "en"}
                if p["op"] == "write":
                    saw_content_file = "content_file" in p
                    return {"file_version": "1"}
                raise AssertionError(p)

            ctx_big = _FakeCtx(temp_dir=tdir, handlers={"host.subtitles.v1": sub_big})
            wf_big = _simple_workflow("wf_big")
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

        # Pinned workflow narrows strictly and fails closed
        r_pin = asyncio.run(self.plugin.match({**base, "search_context": {"pinned_workflow_id": "workflow:wf_a"}}, ctx))
        self.assertEqual([c["workflow_id"] for c in r_pin["candidates"]], ["wf_a"])
        r_pin_other = asyncio.run(self.plugin.match({**base, "search_context": {"pinned_workflow_id": "other:wf_a"}}, ctx))
        self.assertEqual(r_pin_other["candidates"], [])
        r_pin_missing = asyncio.run(self.plugin.match({**base, "search_context": {"pinned_workflow_id": "nope"}}, ctx))
        self.assertEqual(r_pin_missing["candidates"], [])

        # workflow_ids allowlist intersects with pin
        r_allow = asyncio.run(self.plugin.match({**base, "workflow_ids": "wf_b", "search_context": {"pinned_workflow_id": "wf_a"}}, ctx))
        self.assertEqual(r_allow["candidates"], [])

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


if __name__ == "__main__":
    unittest.main()
