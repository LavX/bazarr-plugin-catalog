"""Tests for new plugin kinds (post_processor, workflow, extension) and settings_page rules in sdk/cli.py."""

from __future__ import annotations

import copy
import importlib.util
import json
import re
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


HAVE_SDK_V2 = (
    _has_module("bazarr_plugin_sdk.workflow.v1")
    and _has_module("bazarr_plugin_sdk.contributions")
    and _has_module("bazarr_plugin_sdk.spillover")
)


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
            ("post_processor", ["host.subtitles.v1"], ["binaries", "media_read", "media_write"]),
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

    def test_dynamic_choice_without_static_options(self):
        manifest = _base_manifest("post_processor", "sample_dyn")
        manifest["settings_version"] = 1
        manifest["settings"] = {
            "fields": [
                {"key": "conn", "type": "options", "label": "Connection", "default": ""},
                {"key": "model", "type": "options", "label": "Model", "default": ""},
                {"key": "extra", "type": "text", "label": "Extra", "default": ""},
            ]
        }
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
                            "options_op": "options",
                            "options_autoload": True,
                            "max_length": 64,
                        },
                        {
                            "key": "model",
                            "type": "choice",
                            "label": "Model",
                            "default": "",
                            "options_op": "options",
                            "free_text": True,
                            "options_depends_on": ["conn"],
                            "max_length": 128,
                        },
                        {
                            "key": "extra",
                            "type": "text",
                            "label": "Extra",
                            "default": "",
                            "visible_when": {"conn": "1"},
                        },
                    ],
                }
            ],
        }
        cli.validate_plugin_envelope(WHERE, manifest)

        # Without options_op, static options remain required.
        missing_opts = copy.deepcopy(manifest)
        del missing_opts["settings_page"]["sections"][0]["fields"][0]["options_op"]
        del missing_opts["settings_page"]["sections"][0]["fields"][0]["max_length"]
        with self.assertRaisesRegex(cli.CatalogError, "non-empty list on a choice field"):
            cli.validate_plugin_envelope(WHERE, missing_opts)

        # Static choice rejects max_length without options_op or free_text.
        static_max_len = copy.deepcopy(manifest)
        del static_max_len["settings_page"]["sections"][0]["fields"][0]["options_op"]
        static_max_len["settings_page"]["sections"][0]["fields"][0]["options"] = [{"value": "1", "label": "One"}]
        static_max_len["settings_page"]["sections"][0]["fields"][0]["default"] = "1"
        with self.assertRaisesRegex(cli.CatalogError, "max_length"):
            cli.validate_plugin_envelope(WHERE, static_max_len)

        # Default on dynamic choice must be a string within max_length.
        bad_default_type = copy.deepcopy(manifest)
        bad_default_type["settings_page"]["sections"][0]["fields"][0]["default"] = 42
        with self.assertRaisesRegex(cli.CatalogError, "does not match the choice type"):
            cli.validate_plugin_envelope(WHERE, bad_default_type)

        too_long = copy.deepcopy(manifest)
        too_long["settings_page"]["sections"][0]["fields"][0]["default"] = "x" * 65
        with self.assertRaisesRegex(cli.CatalogError, "exceeds max_length"):
            cli.validate_plugin_envelope(WHERE, too_long)

    def test_object_list_validation(self):
        manifest = _base_manifest("extension", "sample_ol")
        manifest["settings_version"] = 1
        manifest["settings"] = {
            "fields": [
                {"key": "rules", "type": "list", "label": "Rules", "default": []},
                {"key": "flag", "type": "toggle", "label": "Flag", "default": False},
                {"key": "mode", "type": "text", "label": "Mode", "default": "a"},
                {"key": "origin", "type": "text", "label": "Origin", "default": ""},
            ]
        }
        manifest["settings_page"] = {
            "title": "Sample",
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": [
                        {
                            "key": "rules",
                            "type": "object_list",
                            "label": "Rules",
                            "min_items": 0,
                            "max_items": 5,
                            "item_label_field": "name",
                            "add_label": "Add Rule",
                            "default": [{"name": "First", "enabled": True, "kind": "a", "limit": 3}],
                            "fields": [
                                {"key": "name", "type": "text", "label": "Name", "default": ""},
                                {"key": "enabled", "type": "toggle", "label": "Enabled", "default": True},
                                {
                                    "key": "kind",
                                    "type": "choice",
                                    "label": "Kind",
                                    "default": "a",
                                    "options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}],
                                },
                                {
                                    "key": "limit",
                                    "type": "integer",
                                    "label": "Limit",
                                    "min": 1,
                                    "max": 10,
                                    "default": 5,
                                    "visible_when": {"enabled": True},
                                },
                            ],
                        },
                        {"key": "flag", "type": "toggle", "label": "Flag", "default": False},
                        {"key": "mode", "type": "text", "label": "Mode", "default": "a"},
                        {"key": "origin", "type": "text", "label": "Origin", "default": ""},
                    ],
                }
            ],
        }
        cli.validate_plugin_envelope(WHERE, manifest)

        def mutate_rules(fn):
            bad = copy.deepcopy(manifest)
            fn(bad, bad["settings_page"]["sections"][0]["fields"][0])
            return bad

        cases = [
            ("empty fields", mutate_rules(lambda _m, f: f.__setitem__("fields", [])), "1 to 24"),
            (
                "nested object_list",
                mutate_rules(lambda _m, f: f["fields"].append({"key": "sub", "type": "object_list", "label": "Sub", "fields": [{"key": "x", "type": "text", "label": "X"}]})),
                "not allowed inside an object_list",
            ),
            (
                "secret subfield",
                mutate_rules(lambda _m, f: f["fields"].append({"key": "tok", "type": "secret", "label": "Tok"})),
                "not allowed inside an object_list",
            ),
            (
                "grant subfield",
                mutate_rules(lambda _m, f: f["fields"].append({"key": "bin", "type": "text", "label": "Bin", "grant": "executable", "executable_names": ["x"]})),
                "grants are not allowed inside object_list",
            ),
            (
                "options_op subfield",
                mutate_rules(lambda _m, f: f["fields"].append({"key": "dyn", "type": "choice", "label": "Dyn", "options_op": "options"})),
                "dynamic options are not allowed inside object_list",
            ),
            (
                "options_op on object_list",
                mutate_rules(lambda _m, f: f.__setitem__("options_op", "options")),
                "picker field",
            ),
            (
                "download_action on object_list",
                mutate_rules(lambda _m, f: f.__setitem__("download_action", "fetch")),
                "model_picker field",
            ),
            (
                "min_items above max_items",
                mutate_rules(lambda _m, f: f.update({"min_items": 6, "max_items": 5})),
                "min_items must not exceed max_items",
            ),
            (
                "max_items over 200",
                mutate_rules(lambda _m, f: f.__setitem__("max_items", 201)),
                "1 to 200",
            ),
            (
                "bad item_label_field",
                mutate_rules(lambda _m, f: f.__setitem__("item_label_field", "nope")),
                "declared sub-field",
            ),
            (
                "self visible_when in subfield",
                mutate_rules(lambda _m, f: f["fields"][0].__setitem__("visible_when", {"name": "x"})),
                "cannot reference itself",
            ),
            (
                "default violates min_items",
                mutate_rules(lambda _m, f: f.update({"min_items": 2, "default": [{"name": "only_one"}]})),
                "between 2 and 5",
            ),
            (
                "object_list key on text field",
                mutate_rules(lambda m, _f: m["settings_page"]["sections"][0]["fields"][2].__setitem__("add_label", "Add")),
                "needs an object_list field",
            ),
            (
                "visible_when references object_list",
                mutate_rules(lambda m, _f: m["settings_page"]["sections"][0]["fields"][1].__setitem__("visible_when", {"rules": "x"})),
                "cannot reference object_list",
            ),
            (
                "service_mode_field references object_list",
                mutate_rules(lambda m, _f: m["settings_page"].update({"service_capability": "svc.v1", "service_mode_field": "rules", "service_mode_value": "a"})),
                "declared choice field",
            ),
        ]
        for label, bad_manifest, pattern in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(cli.CatalogError, pattern):
                    cli.validate_plugin_envelope(WHERE, bad_manifest)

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

    def test_fallback_kind_api_tables_include_sdk_0_2_0_methods(self):
        for api in ("bazarr.extension.v1", "bazarr.post_processor.v1", "bazarr.workflow.v1"):
            self.assertIn("migrate", cli._FALLBACK_KIND_API_METHODS[api])
            self.assertEqual(
                cli._FALLBACK_KIND_API_METHOD_PARAMS[api]["migrate"],
                frozenset({"from_version", "settings"}),
            )
            self.assertIn("on_task", cli._FALLBACK_KIND_API_METHODS[api])
            self.assertIn("on_webhook", cli._FALLBACK_KIND_API_METHODS[api])
            self.assertIn("migrate", cli.KIND_API_METHODS[api])

    @unittest.skipUnless(HAVE_SDK_V2, "requires bazarr-plugin-sdk 0.2.0")
    def test_kind_api_tables_match_sdk_0_2_0_specs(self):
        from bazarr_plugin_sdk import kinds as sdk_kinds

        for kind_api in sdk_kinds.known_kind_apis():
            spec = sdk_kinds.get_kind(kind_api)
            assert spec is not None
            with self.subTest(kind_api=spec.kind_api):
                self.assertEqual(cli.KIND_API_METHODS[spec.kind_api], frozenset(spec.methods))
                self.assertEqual(cli._FALLBACK_KIND_API_METHODS[spec.kind_api], frozenset(spec.methods))
                expected_params = {
                    name: frozenset(p for p in method.params if p != "config")
                    for name, method in spec.methods.items()
                    if any(p != "config" for p in method.params)
                }
                self.assertEqual(cli.KIND_API_METHOD_PARAMS[spec.kind_api], expected_params)
                self.assertEqual(cli._FALLBACK_KIND_API_METHOD_PARAMS[spec.kind_api], expected_params)

    def test_ai_translator_exports_backend_capability(self):
        manifest = json.loads((ROOT / "plugins/ai_translator/plugin.json").read_text(encoding="utf-8"))
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)", manifest["version"])
        self.assertIsNotNone(match, f"unexpected version format: {manifest['version']!r}")
        assert match is not None
        version_tuple = tuple(int(part) for part in match.groups())
        self.assertGreaterEqual(version_tuple, (2, 5, 0))
        self.assertIn("ai_translator.backend.v1", manifest.get("provides", []))
        pin = next(
            r for r in manifest["dependencies"]["requirements"] if r["name"] == "lavx-ai-subtitle-translator"
        )
        self.assertEqual(pin["version"], manifest["version"])
        self.assertTrue(pin["hashes"])
        for digest in pin["hashes"]:
            self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$")

    def test_settings_page_parity_review_fixes(self):
        # settings_page-only manifest may declare positive-int settings_version.
        cli._validate_plugin_settings("p", {"settings_version": 2, "settings_page": {"title": "P", "sections": []}})
        with self.assertRaises(cli.CatalogError):
            cli._validate_plugin_settings("p", {"settings_version": 2})
        # Empty options list allowed when options_op is set; empty add_label allowed; NUL rejected.
        cli.validate_settings_page(
            "p",
            {
                "kind_api": "bazarr.extension.v1",
                "settings_page": {
                    "title": "P",
                    "sections": [
                        {
                            "id": "s",
                            "title": "S",
                            "fields": [
                                {"key": "c", "type": "choice", "label": "C", "options_op": "options", "options": []},
                                {
                                    "key": "items",
                                    "type": "object_list",
                                    "label": "Items",
                                    "add_label": "",
                                    "fields": [{"key": "a", "type": "text", "label": "A"}],
                                },
                            ],
                        }
                    ],
                },
            },
        )
        with self.assertRaises(cli.CatalogError):
            cli.validate_settings_page(
                "p",
                {
                    "kind_api": "bazarr.extension.v1",
                    "settings_page": {
                        "title": "P",
                        "sections": [
                            {
                                "id": "s",
                                "title": "S",
                                "fields": [{"key": "t", "type": "text", "label": "T", "default": "a\x00b"}],
                            }
                        ],
                    },
                },
            )
        with self.assertRaises(cli.CatalogError):
            cli.validate_settings_page(
                "p",
                {
                    "kind_api": "bazarr.extension.v1",
                    "settings_page": {
                        "title": "P",
                        "service_capability": "x.y.v1",
                        "service_mode_field": ["bad"],
                        "service_mode_value": "a",
                        "sections": [
                            {"id": "s", "title": "S", "fields": [{"key": "t", "type": "text", "label": "T"}]}
                        ],
                    },
                },
            )

    def test_optional_author_and_link_metadata_validation(self):
        manifest = _base_manifest("extension", "sample_meta")
        manifest.update(
            {
                "author": "LavX",
                "docs_url": "https://lavx.github.io/bazarr/guides/ai-translation.html",
                "repository": "https://github.com/LavX/bazarr-plugin-catalog",
                "homepage": "https://lavx.github.io/bazarr/",
            }
        )
        cli.validate_plugin_envelope(WHERE, manifest)

        for field, bad_value in (
            ("author", ""),
            ("author", "   "),
            ("author", "a" * 121),
            ("author", "LavX\x00Bad"),
            ("author", "\nLavX"),
            ("author", "LavX\u00a0Team"),
            ("author", 123),
            ("docs_url", "javascript:alert(1)"),
            ("docs_url", "ftp://example.com/docs"),
            ("docs_url", "https://user:pass@example.com/docs"),
            ("docs_url", "https://@example.com/docs"),
            ("docs_url", "https://example.com/has space"),
            ("docs_url", "https://example.com/has\u00a0nbsp"),
            ("docs_url", "https://example.com/docs\n"),
            ("docs_url", " https://example.com/docs"),
            ("docs_url", "https://[::1"),
            ("docs_url", "https://example.com:99999/docs"),
            ("docs_url", "https://example.com:abc/docs"),
            ("repository", "not-a-url"),
            ("homepage", "https://"),
            ("homepage", "https://example.com/" + "x" * 2048),
        ):
            with self.subTest(field=field, bad_value=bad_value):
                bad = copy.deepcopy(manifest)
                bad[field] = bad_value
                with self.assertRaises(cli.CatalogError):
                    cli.validate_plugin_envelope(WHERE, bad)


if __name__ == "__main__":
    unittest.main()
