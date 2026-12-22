"""Unit tests for optional context_memory.v1 integration in plugins/ai_repair."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "ai_repair"


def _load_ai_repair():
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    spec = importlib.util.spec_from_file_location("ai_repair_plugin_under_test", PLUGIN_DIR / "ai_repair.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _AsyncFakeCtx:
    def __init__(self, *, cm_installed: bool, cm_pack: dict | None = None):
        self.cm_installed = cm_installed
        self.cm_pack = cm_pack
        self.calls: list[tuple[str, dict]] = []
        self.seen_system_prompts: list[str] = []

    def raise_if_cancelled(self) -> None:
        return None

    def remaining_seconds(self) -> float:
        return 60.0

    async def host_call(self, capability: str, payload=None, *, timeout=None, cancellable=True):
        del timeout, cancellable
        p = dict(payload or {})
        self.calls.append((capability, p))
        if capability == "host.plugins.v1":
            if p.get("op") == "list":
                if self.cm_installed and p.get("provides") == "context_memory.v1":
                    return {"plugins": [{"id": "context_memory", "kind": "extension", "provides": ["context_memory.v1"]}]}
                return {"plugins": []}
            if p.get("op") == "call" and p.get("plugin_id") == "context_memory":
                return {
                    "ok": True,
                    "title_key": "sports:event:1:1",
                    "context_pack": self.cm_pack or {},
                }
        if capability == "host.ai_transform.v1" and p.get("op") == "transform_lines":
            self.seen_system_prompts.append(str(p.get("system_prompt") or ""))
            lines = list(p.get("lines") or [])
            return {"lines": [line.replace("First happen", "Verstappen") for line in lines], "model": "test-model"}
        return {}


class AiRepairContextMemoryTests(unittest.TestCase):
    def test_manifest_keeps_zero_permissions_and_optional_host_plugins(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        cli.validate_plugin_envelope("plugins/ai_repair/plugin.json", manifest)
        self.assertEqual(manifest["permissions"], [])
        self.assertIn("host.plugins.v1", manifest["requires"])
        self.assertNotIn("context_memory", manifest["requires"])
        self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, PLUGIN_DIR))

    def test_stage_a_fallback_when_context_memory_not_installed(self):
        try:
            import pysubs2  # noqa: F401
        except ImportError:
            self.skipTest("pysubs2 not installed in host test python")
        mod = _load_ai_repair()
        plugin = mod.AiRepairPlugin()
        ctx = _AsyncFakeCtx(cm_installed=False)
        srt = "1\n00:00:01,000 --> 00:00:03,000\nMax First happen takes the lead.\n"
        res = asyncio.run(
            plugin.process(
                {
                    "content": srt,
                    "format": "srt",
                    "language": "en",
                    "media": {"media_type": "sports_event", "id": 1},
                    "config": {"profile": "asr_cleanup", "use_context_memory": True},
                },
                ctx,
            )
        )
        self.assertFalse(res["context_memory_used"])
        self.assertEqual(res["context_memory_entries"], 0)
        self.assertNotIn("CONTEXT_MEMORY_REFERENCE", ctx.seen_system_prompts[0])

    def test_stage_b_skips_context_memory_when_disabled_and_stage_c_injects_when_enabled(self):
        try:
            import pysubs2  # noqa: F401
        except ImportError:
            self.skipTest("pysubs2 not installed in host test python")
        mod = _load_ai_repair()
        plugin = mod.AiRepairPlugin()
        pack = {
            "characters": [
                {"name": "Max Verstappen", "type": "athlete", "role": "Red Bull Racing driver"},
                {"name": "Sainte Dévote", "type": "venue", "role": "Turn 1"},
            ],
            "glossary": [{"source": "undercut", "target": "undercut", "dnt": True, "note": "pit strategy"}],
            "notes": ["Monaco Grand Prix at Circuit de Monaco."],
        }
        srt = "1\n00:00:01,000 --> 00:00:03,000\nMax First happen enters Saint Devote.\n"

        # Stage B: use_context_memory=False -> skips host.plugins.v1 query completely
        ctx_b = _AsyncFakeCtx(cm_installed=True, cm_pack=pack)
        res_b = asyncio.run(
            plugin.process(
                {
                    "content": srt,
                    "format": "srt",
                    "language": "en",
                    "media": {"media_type": "sports_event", "id": 1},
                    "config": {"profile": "asr_cleanup", "use_context_memory": True},
                    "params": {"use_context_memory": False},
                },
                ctx_b,
            )
        )
        self.assertFalse(res_b["context_memory_used"])
        self.assertFalse(any(cap == "host.plugins.v1" for cap, _ in ctx_b.calls))
        self.assertNotIn("CONTEXT_MEMORY_REFERENCE", ctx_b.seen_system_prompts[0])

        # Stage C: use_context_memory=True -> queries context_memory.v1 and injects verified terms
        ctx_c = _AsyncFakeCtx(cm_installed=True, cm_pack=pack)
        res_c = asyncio.run(
            plugin.process(
                {
                    "content": srt,
                    "format": "srt",
                    "language": "en",
                    "media": {"media_type": "sports_event", "id": 1},
                    "config": {"profile": "asr_cleanup"},
                    "params": {"use_context_memory": True},
                },
                ctx_c,
            )
        )
        self.assertTrue(res_c["context_memory_used"])
        self.assertEqual(res_c["context_memory_entries"], 4)
        self.assertEqual(res_c["context_memory_title_key"], "sports:event:1:1")
        self.assertIn("Max Verstappen", ctx_c.seen_system_prompts[0])
        self.assertIn("Sainte Dévote", ctx_c.seen_system_prompts[0])
        self.assertIn("undercut", ctx_c.seen_system_prompts[0])

    def test_ai_repair_forwards_target_and_cues_to_context_memory(self):
        try:
            import pysubs2  # noqa: F401
        except ImportError:
            self.skipTest("pysubs2 not installed in host test python")
        mod = _load_ai_repair()
        ctx = _AsyncFakeCtx(cm_installed=True, cm_pack={"characters": [{"name": "Edward Elric"}]})
        tgt = {"media_type": "source", "id": 1}
        pack, tk = asyncio.run(
            mod._query_optional_context_memory(
                ctx,
                media={"media_type": "source"},
                target=tgt,
                language="en",
                cues=["Edward Elric arrived at Ishval."],
                token_budget=550,
            )
        )
        self.assertIsNotNone(pack)
        self.assertEqual(tk, "sports:event:1:1")
        cm_calls = [p for cap, p in ctx.calls if cap == "host.plugins.v1" and p.get("op") == "call"]
        self.assertEqual(len(cm_calls), 1)
        cm_req = cm_calls[0]["request"]
        self.assertEqual(cm_req["target"], tgt)
        self.assertEqual(cm_req["cues"], ["Edward Elric arrived at Ishval."])

    def test_workflow_post_processor_step_forwards_target(self):
        src = (ROOT / "plugins" / "workflow" / "workflow_lib" / "executor.py").read_text(encoding="utf-8")
        # Verify the post_processor execution branch forwards target_dict alongside media_info
        start = src.rindex('if kind == "post_processor":')
        end = src.index('if kind == "translator":', start)
        block = src[start:end]
        self.assertIn('"target": target_dict,', block)
        self.assertIn('"media": media_info,', block)

    def test_whisper_omits_initial_prompt_when_blank(self):
        src = (ROOT / "plugins" / "whisper" / "whisper.py").read_text(encoding="utf-8")
        self.assertNotIn('kwargs["initial_prompt"] = None', src)
        self.assertIn('if initial_prompt:\n            kwargs["initial_prompt"] = initial_prompt', src)

    def test_ai_repair_samples_late_episode_cues_evenly_up_to_500(self):
        src = (ROOT / "plugins" / "ai_repair" / "ai_repair.py").read_text(encoding="utf-8")
        self.assertIn("int(i * (len(non_empty_cues) - 1) / 499)", src)
        self.assertIn('"source_lang": language,', src)
        # Verify proportional indexing covers first, middle, and final cues for n=950 and n=1499.
        for n in (950, 1499):
            cues = [f"Cue {i}" for i in range(n)]
            sampled = [cues[int(i * (len(cues) - 1) / 499)] for i in range(500)]
            self.assertEqual(len(sampled), 500)
            self.assertEqual(sampled[0], "Cue 0")
            mid_num = int(sampled[250].split()[1])
            self.assertLessEqual(abs(mid_num - (n // 2)), 3)
            self.assertEqual(sampled[-1], f"Cue {n - 1}")

    def test_ai_repair_concise_reasoning_rule_and_chunk_size_default_25(self):
        src = (ROOT / "plugins" / "ai_repair" / "ai_repair.py").read_text(encoding="utf-8")
        self.assertIn(
            "Keep internal reasoning brief and direct; do not deliberate cue-by-cue. "
            "Apply minimal, high-confidence edits and emit the required output immediately.",
            src,
        )
        self.assertIn('_as_int(effective.get("chunk_size"), 25, 10, 200)', src)
        manifest = json.loads((ROOT / "plugins" / "ai_repair" / "plugin.json").read_text(encoding="utf-8"))
        # Verify both top-level settings schema and settings_page chunk_size defaults are 25.
        top_fields = manifest.get("settings", {}).get("fields", [])
        top_chunk = [f for f in top_fields if isinstance(f, dict) and f.get("key") == "chunk_size"]
        self.assertEqual(len(top_chunk), 1)
        self.assertEqual(top_chunk[0]["default"], 25)
        page_chunks = [
            f
            for sec in manifest.get("settings_page", {}).get("sections", [])
            for f in sec.get("fields", [])
            if f.get("key") == "chunk_size"
        ]
        self.assertEqual(len(page_chunks), 1)
        self.assertEqual(page_chunks[0]["default"], 25)

    def test_ai_repair_anti_overcorrection_guardrail_and_bounded_partial_fallback(self):
        src = (ROOT / "plugins" / "ai_repair" / "ai_repair.py").read_text(encoding="utf-8")
        # 1. Anti-overcorrection guardrail in _format_context_memory_section
        self.assertIn(
            "Only replace a name when it is a clear phonetic misspelling or ASR/OCR garble of that exact listed name.",
            src,
        )
        self.assertIn(
            "Never replace a genuinely different name, disguise, or alias with a listed name.",
            src,
        )
        # 2. Bounded <= 10% partial-slice fallback across all 3 real formats
        self.assertIn("_PARTIAL_ALL_FAILED_RE", src)
        self.assertIn("_PARTIAL_BATCHES_FAILED_RE", src)
        self.assertIn("_PARTIAL_BATCHES_ATTEMPTED_RE", src)
        self.assertIn("_PARTIAL_CUES_MISSING_RE", src)
        self.assertIn("_evaluate_partial_error_fallback", src)

        # Exercise the exact helper logic across all 3 formats & edge cases (including without pysubs2).
        import ast as _ast
        import re as _re

        tree = _ast.parse(src)
        ns: dict[str, object] = {"re": _re, "Any": object}
        wanted = {
            "_PARTIAL_ALL_FAILED_RE",
            "_PARTIAL_BATCHES_FAILED_RE",
            "_PARTIAL_BATCHES_ATTEMPTED_RE",
            "_PARTIAL_CUES_MISSING_RE",
            "_evaluate_partial_error_fallback",
        }
        for node in tree.body:
            if isinstance(node, _ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, _ast.Name)]
                if any(n in wanted for n in names):
                    exec(compile(_ast.Module(body=[node], type_ignores=[]), "ai_repair.py", "exec"), ns)
            elif isinstance(node, _ast.FunctionDef) and node.name in wanted:
                exec(compile(_ast.Module(body=[node], type_ignores=[]), "ai_repair.py", "exec"), ns)
        eval_fn = ns["_evaluate_partial_error_fallback"]

        # Format A: X of Y batches failed (including "All endpoints timed out" inside reason!)
        ok, warn = eval_fn("1 of 54 batches failed: All endpoints timed out for batch 12", ["Repaired", ""], 2)
        self.assertTrue(ok)
        self.assertIn("1 of 54", warn)
        self.assertFalse(eval_fn("2 of 10 batches failed", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("1 of 4 batches failed", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("All 10 batches failed", ["Repaired", ""], 2)[0])
        # Format B: attempted; failed; not attempted
        self.assertTrue(eval_fn("50 of 54 batches attempted; 1 failed; 4 not attempted.", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("45 of 54 batches attempted; 2 failed; 9 not attempted.", ["Repaired", ""], 2)[0])
        # Format C: core Bazarr Dispatcher cue-level partial_error
        self.assertTrue(eval_fn("No translated text was returned for 5 of 1332 cues.", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("No translated text was returned for 150 of 1332 cues.", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("No translated text was returned for 1 of 40 cues.", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("Unexpected upstream error", ["Repaired", ""], 2)[0])
        self.assertFalse(eval_fn("1 of 10 batches failed", ["", "   "], 2)[0])

    def test_format_context_memory_section_preserves_same_language_correction_arrow(self):
        src = (ROOT / "plugins" / "ai_repair" / "ai_repair.py").read_text(encoding="utf-8")
        import ast as _ast
        from collections.abc import Mapping as _Mapping

        tree = _ast.parse(src)
        ns: dict[str, object] = {"Mapping": _Mapping, "Any": object}
        for node in tree.body:
            if isinstance(node, _ast.FunctionDef) and node.name == "_format_context_memory_section":
                exec(compile(_ast.Module(body=[node], type_ignores=[]), "ai_repair.py", "exec"), ns)
                break
        fmt_fn = ns["_format_context_memory_section"]

        section, count = fmt_fn(
            {
                "characters": [{"name": "Takeshi Kovacs", "type": "person"}],
                "glossary": [
                    {"source": "Kovech", "target": "Kovacs", "dnt": False, "note": "Canonical correction"},
                    {"source": "Meth", "target": "Meth", "dnt": True, "note": "Canonical spelling"},
                    {"source": "sleeve", "target": "", "dnt": False, "note": ""},
                ],
                "notes": [],
            }
        )
        self.assertEqual(count, 4)
        self.assertIn("- Kovech -> Kovacs (Canonical correction)", section)
        self.assertIn("- Meth (Canonical spelling)", section)
        self.assertNotIn("Meth -> Meth", section)
        self.assertIn("- sleeve", section)

    def test_ai_repair_throughput_advisory_and_manifest_hints(self):
        src = (ROOT / "plugins" / "ai_repair" / "ai_repair.py").read_text(encoding="utf-8")
        import ast as _ast

        tree = _ast.parse(src)
        ns: dict[str, object] = {}
        wanted = {"SLOW_BATCH_ADVISORY_SECONDS", "SLOW_BATCH_MIN_BATCHES", "_build_throughput_advisory"}
        for node in tree.body:
            if isinstance(node, _ast.Assign):
                names = [t.id for t in node.targets if isinstance(t, _ast.Name)]
                if any(n in wanted for n in names):
                    exec(compile(_ast.Module(body=[node], type_ignores=[]), "ai_repair.py", "exec"), ns)
            elif isinstance(node, _ast.FunctionDef) and node.name in wanted:
                exec(compile(_ast.Module(body=[node], type_ignores=[]), "ai_repair.py", "exec"), ns)
        adv_fn = ns["_build_throughput_advisory"]

        # Partial fallback triggers concise actionable advisory
        adv_partial = adv_fn(elapsed_seconds=12.0, batch_count=2, had_partial_fallback=True)
        self.assertIsNotNone(adv_partial)
        self.assertIn("non-reasoning", adv_partial)

        # Slow multi-batch throughput (>= 15s/batch across >= 3 batches) triggers advisory
        adv_slow = adv_fn(elapsed_seconds=60.0, batch_count=3, had_partial_fallback=False)
        self.assertIsNotNone(adv_slow)
        self.assertIn("20.0s/batch", adv_slow)
        self.assertIn("non-reasoning", adv_slow)

        # Normal fast runs or tiny 1-2 batch runs emit no advisory
        self.assertIsNone(adv_fn(elapsed_seconds=15.0, batch_count=5, had_partial_fallback=False))
        self.assertIsNone(adv_fn(elapsed_seconds=40.0, batch_count=2, had_partial_fallback=False))

        # Manifest hints mention non-reasoning models without hardcoding model slugs
        manifest = json.loads((ROOT / "plugins" / "ai_repair" / "plugin.json").read_text(encoding="utf-8"))
        fields_by_key = {f["key"]: f for f in manifest["settings"]["fields"]}
        self.assertIn("non-reasoning", fields_by_key["chunk_size"]["description"])
        self.assertIn("non-reasoning", fields_by_key["connection_id"]["description"])


if __name__ == "__main__":
    unittest.main()
