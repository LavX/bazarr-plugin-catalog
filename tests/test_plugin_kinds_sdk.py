"""Tests for new plugin kinds (post_processor, workflow, extension) and settings_page rules in sdk/cli.py."""

from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
WHERE = "plugin.json"
def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


HAVE_SDK_V2 = _has_module("bazarr_plugin_sdk.workflow.v1")


def _base_manifest(kind: str, plugin_id: str) -> dict:
    return {
        "schema_version": 2,
        "id": plugin_id,
        "kind": kind,
        "kind_api": f"bazarr.{kind}.v1",
        "name": f"Sample {kind}",
        "version": "0.1.0",
        "min_host_version": "2.8.3",
        "runtime": {"artifact": "python", "process": "worker"},
        "permissions": [],
        "platforms": ["any"],
        "python_tags": ["py3"],
        "provides": [f"{plugin_id}.v1"],
        "requires": [],
        "endpoints": [],
    }


class SdkKindAndFieldTests(unittest.TestCase):
    def test_accepts_post_processor_workflow_and_extension_kinds(self):
        for kind, reqs, perms in (
            ("post_processor", ["host.ai_transform.v1", "host.subtitles.v1"], []),
            ("workflow", ["host.media.v1", "host.subtitles.v1", "host.plugins.v1", "host.jobs.v1"], ["data_dir"]),
            ("extension", ["host.media.v1", "host.jobs.v1"], ["data_dir"]),
        ):
            with self.subTest(kind=kind):
                manifest = _base_manifest(kind, f"sample_{kind}")
                manifest["requires"] = reqs
                manifest["permissions"] = perms
                cli.validate_plugin_envelope(WHERE, manifest)

    def test_host_only_requires_boolean_and_secret_field(self):
        manifest = _base_manifest("workflow", "sample_workflow")
        manifest["settings_page"] = {
            "title": "Sample",
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": [{"key": "hook_key", "type": "secret", "label": "Hook Key", "host_only": True}],
                }
            ],
        }
        cli.validate_plugin_envelope(WHERE, manifest)

        bad_type = copy.deepcopy(manifest)
        bad_type["settings_page"]["sections"][0]["fields"][0]["type"] = "text"
        with self.assertRaisesRegex(cli.CatalogError, "host_only needs a secret field"):
            cli.validate_plugin_envelope(WHERE, bad_type)

        bad_bool = copy.deepcopy(manifest)
        bad_bool["settings_page"]["sections"][0]["fields"][0]["host_only"] = "yes"
        with self.assertRaisesRegex(cli.CatalogError, "host_only must be true or false"):
            cli.validate_plugin_envelope(WHERE, bad_bool)

    def test_choice_allows_free_text_options_autoload_and_options_depends_on(self):
        manifest = _base_manifest("post_processor", "sample_pp")
        manifest["settings_page"] = {
            "title": "Sample",
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": [
                        {
                            "key": "conn",
                            "type": "choice",
                            "label": "Connection",
                            "default": "",
                            "options": [{"value": "", "label": "Default"}],
                            "options_op": "options",
                            "options_autoload": True,
                        },
                        {
                            "key": "model",
                            "type": "choice",
                            "label": "Model",
                            "default": "",
                            "options": [{"value": "", "label": "Default"}],
                            "options_op": "options",
                            "free_text": True,
                            "options_depends_on": ["conn"],
                        },
                        {"key": "secret_val", "type": "secret", "label": "Secret"},
                    ],
                }
            ],
        }
        cli.validate_plugin_envelope(WHERE, manifest)

        unknown_dep = copy.deepcopy(manifest)
        unknown_dep["settings_page"]["sections"][0]["fields"][1]["options_depends_on"] = ["missing"]
        with self.assertRaisesRegex(cli.CatalogError, "options_depends_on names undeclared field"):
            cli.validate_plugin_envelope(WHERE, unknown_dep)

        secret_dep = copy.deepcopy(manifest)
        secret_dep["settings_page"]["sections"][0]["fields"][1]["options_depends_on"] = ["secret_val"]
        with self.assertRaisesRegex(cli.CatalogError, "options_depends_on names undeclared field"):
            cli.validate_plugin_envelope(WHERE, secret_dep)

        dup_dep = copy.deepcopy(manifest)
        dup_dep["settings_page"]["sections"][0]["fields"][1]["options_depends_on"] = ["conn", "conn"]
        with self.assertRaisesRegex(cli.CatalogError, "distinct field keys"):
            cli.validate_plugin_envelope(WHERE, dup_dep)

        on_text = copy.deepcopy(manifest)
        on_text["settings_page"]["sections"][0]["fields"].append(
            {"key": "note", "type": "text", "label": "Note", "options_depends_on": ["conn"]}
        )
        with self.assertRaisesRegex(cli.CatalogError, "options_depends_on needs a picker field"):
            cli.validate_plugin_envelope(WHERE, on_text)

        self_dep = copy.deepcopy(manifest)
        self_dep["settings_page"]["sections"][0]["fields"][1]["options_depends_on"] = ["model"]
        with self.assertRaisesRegex(cli.CatalogError, "cannot reference itself"):
            cli.validate_plugin_envelope(WHERE, self_dep)

        trailing_nl = copy.deepcopy(manifest)
        trailing_nl["settings_page"]["sections"][0]["fields"][1]["options_depends_on"] = ["conn\n"]
        with self.assertRaisesRegex(cli.CatalogError, "distinct field keys"):
            cli.validate_plugin_envelope(WHERE, trailing_nl)
        self.assertIsNone(cli._SETTING_KEY_RE.match("conn\n"))

    def test_run_action_with_result_field_and_method_param_parity(self):
        manifest = _base_manifest("workflow", "sample_workflow")
        manifest["settings_page"] = {
            "title": "Sample",
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": [{"key": "workflows_json", "type": "textarea", "label": "JSON", "default": "[]"}],
                }
            ],
            "actions": [
                {
                    "id": "add",
                    "op": "run_action",
                    "label": "Add",
                    "network": False,
                    "heavy": False,
                    "params": {"action": "add_preset"},
                    "result_field": "workflows_json",
                }
            ],
        }
        cli.validate_plugin_envelope(WHERE, manifest)

        bad_op = copy.deepcopy(manifest)
        bad_op["settings_page"]["actions"][0]["op"] = "process"
        with self.assertRaisesRegex(cli.CatalogError, "not a method"):
            cli.validate_plugin_envelope(WHERE, bad_op)

        bad_result = copy.deepcopy(manifest)
        bad_result["settings_page"]["actions"][0]["result_field"] = "missing"
        with self.assertRaisesRegex(cli.CatalogError, "result_field must name a declared field"):
            cli.validate_plugin_envelope(WHERE, bad_result)

    @unittest.skipUnless(HAVE_SDK_V2, "requires bazarr-plugin-sdk 0.2.0")
    def test_kind_api_tables_match_sdk_0_2_0_specs(self):
        from bazarr_plugin_sdk.extension.v1 import SPEC as ext_spec
        from bazarr_plugin_sdk.post_processor.v1 import SPEC as pp_spec
        from bazarr_plugin_sdk.workflow.v1 import SPEC as wf_spec

        for spec in (ext_spec, pp_spec, wf_spec):
            with self.subTest(kind_api=spec.kind_api):
                self.assertEqual(cli.KIND_API_METHODS[spec.kind_api], frozenset(spec.methods))
                expected_params = {
                    name: frozenset(p for p in method.params if p != "config")
                    for name, method in spec.methods.items()
                    if any(p != "config" for p in method.params)
                }
                self.assertEqual(cli.KIND_API_METHOD_PARAMS[spec.kind_api], expected_params)

    def test_ai_translator_exports_backend_capability_at_2_5_0(self):
        manifest = json.loads((ROOT / "plugins/ai_translator/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "2.5.0")
        self.assertIn("ai_translator.backend.v1", manifest.get("provides", []))
        pin = next(
            r for r in manifest["dependencies"]["requirements"] if r["name"] == "lavx-ai-subtitle-translator"
        )
        self.assertEqual(pin["version"], "2.5.0")
        self.assertEqual(
            pin["hashes"],
            ["sha256:0b6fe0f4616be9280a2a8df89fa8afd2f996e6ed736421457d89168ac6f4b50b"],
        )


if __name__ == "__main__":
    unittest.main()
