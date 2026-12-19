"""Tests for SDK 0.3 catalog CLI compatibility: plugin.json hashing, manifest fields, and subtitle_provider."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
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


def _base_manifest(kind: str = "extension", plugin_id: str = "sample_ext") -> dict:
    return {
        "schema_version": 2,
        "id": plugin_id,
        "kind": kind,
        "kind_api": f"bazarr.{kind}.v1",
        "name": "Sample Plugin",
        "version": "0.1.0",
        "min_host_version": "2.8.3",
        "runtime": {"artifact": "python", "process": "worker"},
        "permissions": [],
        "platforms": ["any"],
        "python_tags": ["py3"],
        "provides": [],
        "requires": [],
        "endpoints": [],
    }


def _write_schema1_provider(provider_dir: Path, provider_id: str = "sample_prov") -> str:
    provider_dir.mkdir(parents=True, exist_ok=True)
    code = b"class SampleProvider:\n    pass\n"
    (provider_dir / "provider.py").write_bytes(code)
    manifest = {
        "schema_version": 1,
        "provider_id": provider_id,
        "name": "Sample Provider",
        "version": "0.1.0",
        "entry_module": "provider",
        "entry_class": "SampleProvider",
        "api_version": cli.API_VERSION,
        "config_schema": {"type": "object", "properties": {}},
        "secret_fields": [],
        "supported_media": ["movie"],
        "languages": ["eng"],
        "files": {"provider.py": hashlib.sha256(code).hexdigest()},
        "bundle_sha256": "",
        "source": {
            "type": "github",
            "repo": "LavX/bazarr-plugin-catalog",
            "ref": "main",
            "commit": "0" * 40,
            "path": f"providers/{provider_id}",
        },
        "dependencies": {"requirements": []},
    }
    manifest["bundle_sha256"] = cli.bundle_sha256(manifest, provider_dir)
    (provider_dir / "provider.json").write_text(cli.dump_json(manifest), encoding="utf-8")
    return manifest["bundle_sha256"]


class CommandHashTests(unittest.TestCase):
    def test_command_hash_handles_workflow_plugin_json(self):
        workflow_dir = ROOT / "plugins" / "workflow"
        manifest_path = workflow_dir / "plugin.json"
        before_text = manifest_path.read_text(encoding="utf-8")
        expected = json.loads(before_text)["bundle_sha256"]

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = cli.command_hash(argparse.Namespace(provider_dir=str(workflow_dir)))
        self.assertEqual(rc, 0)
        self.assertEqual(stdout.getvalue().strip(), expected)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), before_text)

        proc = subprocess.run(
            [sys.executable, "-B", "-m", "sdk.cli", "hash", "plugins/workflow"],
            cwd=str(ROOT),
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.stdout.strip(), expected)

    def test_command_hash_handles_provider_json_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prov_dir = root / "providers" / "sample_prov"
            expected = _write_schema1_provider(prov_dir)

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = cli.command_hash(argparse.Namespace(provider_dir=str(prov_dir)))
            self.assertEqual(rc, 0)
            self.assertEqual(stdout.getvalue().strip(), expected)

            empty_dir = root / "empty"
            empty_dir.mkdir()
            with self.assertRaisesRegex(cli.CatalogError, "missing plugin.json or provider.json"):
                cli.command_hash(argparse.Namespace(provider_dir=str(empty_dir)))

            both_dir = root / "both"
            both_dir.mkdir()
            (both_dir / "plugin.json").write_text("{}", encoding="utf-8")
            (both_dir / "provider.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(cli.CatalogError, "contains both plugin.json and provider.json"):
                cli.command_hash(argparse.Namespace(provider_dir=str(both_dir)))


class SchemaV03ManifestTests(unittest.TestCase):
    def test_optional_schema_and_min_sdk_version(self):
        manifest = _base_manifest()
        manifest["$schema"] = "https://raw.githubusercontent.com/LavX/bazarr-plugin-sdk/main/schemas/plugin.schema.json"
        manifest["min_sdk_version"] = "0.3.0"
        cli.validate_plugin_envelope(WHERE, manifest)

        for bad_schema in ("", "   ", 42, ["x"]):
            with self.subTest(bad_schema=bad_schema):
                bad = dict(manifest, **{"$schema": bad_schema})
                with self.assertRaisesRegex(cli.CatalogError, r"\$schema must be a non-empty string"):
                    cli.validate_plugin_envelope(WHERE, bad)

        for dirty_schema in ("https://example.org/a\nb", "https://example.org/" + "a" * 2040):
            with self.subTest(dirty_schema=len(dirty_schema)):
                bad = dict(manifest, **{"$schema": dirty_schema})
                with self.assertRaisesRegex(cli.CatalogError, r"\$schema must be a clean string"):
                    cli.validate_plugin_envelope(WHERE, bad)

        for bad_sdk in ("0.3", "abc", "", 3, "v1.0"):
            with self.subTest(bad_sdk=bad_sdk):
                bad = dict(manifest, min_sdk_version=bad_sdk)
                with self.assertRaisesRegex(cli.CatalogError, "min_sdk_version must be a semantic version"):
                    cli.validate_plugin_envelope(WHERE, bad)

        self.assertIn("min_sdk_version", cli.SCHEMA_2_ONLY_FIELDS)

    def test_host_events_capability_allowed_in_requires_only(self):
        manifest = _base_manifest()
        manifest["requires"] = ["host.events.v1"]
        cli.validate_plugin_envelope(WHERE, manifest)

        bad = _base_manifest()
        bad["provides"] = ["host.events.v1"]
        with self.assertRaisesRegex(cli.CatalogError, "cannot provide a host capability"):
            cli.validate_plugin_envelope(WHERE, bad)

    def test_optional_requires_option_slot_and_requires_provides(self):
        manifest = _base_manifest(kind="subtitle_provider", plugin_id="slot_consumer")
        manifest["requires_option_slot"] = "fallback_workflow"
        manifest["requires_provides"] = ["workflow.v1"]
        cli.validate_plugin_envelope(WHERE, manifest)

        self.assertNotIn("requires_option_slot", cli.SCHEMA_2_ONLY_FIELDS)
        self.assertNotIn("requires_provides", cli.SCHEMA_2_ONLY_FIELDS)

        for reserved in ("constructor", "__proto__", "prototype"):
            with self.subTest(reserved=reserved):
                with self.assertRaisesRegex(cli.CatalogError, "reserved name"):
                    cli.validate_plugin_envelope(WHERE, dict(manifest, requires_option_slot=reserved))

        for bad_slot in ("", "   ", 123, " fallback_workflow ", "BadSlot", "1abc"):
            with self.subTest(bad_slot=bad_slot):
                with self.assertRaises(cli.CatalogError):
                    cli.validate_plugin_envelope(WHERE, dict(manifest, requires_option_slot=bad_slot))

        for bad_provides in ("workflow.v1", [123], [""], ["   "], ["workflow.v1", "workflow.v1"]):
            with self.subTest(bad_provides=bad_provides):
                with self.assertRaises(cli.CatalogError):
                    cli.validate_plugin_envelope(WHERE, dict(manifest, requires_provides=bad_provides))

        for bad_cap in ("not-a-cap", "workflow", "workflow.v0", "WORKFLOW.v1", " workflow.v1 "):
            with self.subTest(bad_cap=bad_cap):
                with self.assertRaisesRegex(cli.CatalogError, "must look like name.v1"):
                    cli.validate_plugin_envelope(WHERE, dict(manifest, requires_provides=[bad_cap]))

        with self.assertRaisesRegex(cli.CatalogError, "must be a plugin capability, not a host capability"):
            cli.validate_plugin_envelope(WHERE, dict(manifest, requires_provides=["host.plugins.v1"]))

    def test_ui_media_panel_types_match_mounted_canonical_set(self):
        self.assertEqual(
            cli.PLUGIN_UI_MEDIA_TYPES,
            frozenset({"movie", "series", "episode", "source", "sports", "sports_event"}),
        )
        manifest = _base_manifest()
        manifest["ui"] = {
            "entry": "ui/index.html",
            "media_panel": {
                "label": "Panel",
                "icon": "custom_legacy-icon1",
                "media_types": ["movie", "series", "episode", "source", "sports", "sports_event"],
            },
        }
        cli.validate_plugin_envelope(WHERE, manifest)
        for unmounted in ("season", "source_group"):
            with self.subTest(media_type=unmounted):
                bad = _base_manifest()
                bad["ui"] = {
                    "entry": "ui/index.html",
                    "media_panel": {"label": "Panel", "media_types": [unmounted]},
                }
                with self.assertRaisesRegex(cli.CatalogError, "unsupported types"):
                    cli.validate_plugin_envelope(WHERE, bad)

        missing_entry = _base_manifest()
        missing_entry["ui"] = {
            "media_panel": {"label": "Panel", "media_types": ["episode"]},
        }
        with self.assertRaisesRegex(cli.CatalogError, r"ui\.entry is required when ui\.media_panel is declared"):
            cli.validate_plugin_envelope(WHERE, missing_entry)

        trailing_newline_icon = _base_manifest()
        trailing_newline_icon["ui"] = {
            "entry": "ui/index.html",
            "media_panel": {"label": "Panel", "icon": "puzzle\n", "media_types": ["movie"]},
        }
        with self.assertRaisesRegex(cli.CatalogError, "lowercase icon identifier"):
            cli.validate_plugin_envelope(WHERE, trailing_newline_icon)

    def test_ui_entry_optionality_and_settings_panel(self):
        for ui_block in (
            {"entry": "ui/index.html"},
            {"settings_panel": {"entry": "ui/settings.html", "label": "Settings", "full_bleed": True}},
            {"entry": "ui/index.html", "settings_panel": {"label": "Settings"}},
        ):
            with self.subTest(valid_ui=ui_block):
                manifest = _base_manifest()
                manifest["ui"] = ui_block
                cli.validate_plugin_envelope(WHERE, manifest)

        with self.assertRaisesRegex(cli.CatalogError, "must declare entry or at least one UI slot"):
            cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={}))

        with self.assertRaisesRegex(cli.CatalogError, r"ui\.settings_panel\.entry is required when ui\.entry is omitted"):
            cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"settings_panel": {"label": "Settings"}}))

        with self.assertRaisesRegex(cli.CatalogError, r"ui\.entry must be a non-empty relative path"):
            cli.validate_plugin_envelope(
                WHERE,
                dict(_base_manifest(), ui={"entry": None, "pages": [{"id": "main", "label": "Main", "entry": "ui/p.html"}]}),
            )

        with self.assertRaisesRegex(cli.CatalogError, r"ui names an unknown key: sidebar"):
            cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"entry": "ui/index.html", "sidebar": []}))

    def test_ui_pages_and_widgets_validation(self):
        expected_icons = frozenset({
            "puzzle", "plug", "wrench", "sliders", "bolt", "clock", "list", "table",
            "chart", "activity", "file", "folder", "search", "globe", "film", "tv",
        })
        self.assertEqual(cli.PLUGIN_UI_ICON_ALLOWLIST, expected_icons)
        self.assertEqual(cli.PLUGIN_UI_KEYS, frozenset({"entry", "media_panel", "settings_panel", "pages", "widgets"}))
        self.assertEqual(cli.PLUGIN_UI_PAGE_KEYS, frozenset({"id", "label", "entry", "icon", "full_bleed"}))
        self.assertEqual(cli.PLUGIN_UI_WIDGET_KEYS, frozenset({"id", "label", "entry", "size", "height"}))
        self.assertEqual(cli.PLUGIN_UI_WIDGET_SIZES, frozenset({"half", "full"}))
        self.assertEqual((cli.PLUGIN_UI_MAX_PAGES, cli.PLUGIN_UI_MAX_WIDGETS), (2, 2))
        self.assertEqual((cli.PLUGIN_UI_WIDGET_HEIGHT_MIN, cli.PLUGIN_UI_WIDGET_HEIGHT_MAX), (160, 480))
        self.assertEqual(cli.PLUGIN_UI_SLOT_LABEL_MAX, 48)

        # Valid with top-level ui.entry (items inherit entry) and shared id between pages and widgets.
        with_entry = _base_manifest()
        with_entry["ui"] = {
            "entry": "ui/index.html",
            "pages": [
                {"id": "overview", "label": "O", "icon": "puzzle", "full_bleed": False},
                {"id": "logs_2-a", "label": "L" * 48, "icon": "tv", "full_bleed": True},
            ],
            "widgets": [
                {"id": "overview", "label": "Summary", "size": "half", "height": 160},
                {"id": "queue", "label": "Queue", "size": "full", "height": 480},
            ],
        }
        cli.validate_plugin_envelope(WHERE, with_entry)

        # Valid without top-level ui.entry when every page and widget supplies entry.
        without_entry = _base_manifest()
        without_entry["ui"] = {
            "pages": [{"id": "main", "label": "Main", "entry": "ui/main.html"}],
            "widgets": [{"id": "stats", "label": "Stats", "entry": "ui/stats.html"}],
        }
        cli.validate_plugin_envelope(WHERE, without_entry)

        # Every allowlisted icon is accepted on pages.
        for icon in sorted(expected_icons):
            with self.subTest(icon=icon):
                m = _base_manifest()
                m["ui"] = {"pages": [{"id": "p", "label": "P", "entry": "ui/p.html", "icon": icon}]}
                cli.validate_plugin_envelope(WHERE, m)

        # Missing item entry without top-level ui.entry fails for both pages and widgets.
        for slot_kind in ("pages", "widgets"):
            with self.subTest(missing_entry_kind=slot_kind):
                m = _base_manifest()
                m["ui"] = {slot_kind: [{"id": "main", "label": "Main"}]}
                with self.assertRaisesRegex(
                    cli.CatalogError,
                    rf"ui\.{slot_kind}\[0\]\.entry is required when ui\.entry is omitted",
                ):
                    cli.validate_plugin_envelope(WHERE, m)

        # Caps, empty lists, non-list, non-dict, duplicates, reserved ids, bad ids, labels, entries, unknown keys.
        for slot_kind in ("pages", "widgets"):
            for bad_list, pattern in (
                ({}, rf"ui\.{slot_kind} must be a list"),
                ("main", rf"ui\.{slot_kind} must be a list"),
                ([], rf"ui\.{slot_kind} must list between 1 and 2 items"),
                (
                    [{"id": f"s{i}", "label": f"S{i}", "entry": f"ui/s{i}.html"} for i in range(3)],
                    rf"ui\.{slot_kind} must list between 1 and 2 items",
                ),
                (["not-an-object"], rf"ui\.{slot_kind}\[0\] must be an object"),
                (
                    [
                        {"id": "dup", "label": "One", "entry": "ui/1.html"},
                        {"id": "dup", "label": "Two", "entry": "ui/2.html"},
                    ],
                    rf"ui\.{slot_kind} declares duplicate id 'dup'",
                ),
            ):
                with self.subTest(slot_kind=slot_kind, pattern=pattern):
                    with self.assertRaisesRegex(cli.CatalogError, pattern):
                        cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: bad_list}))

            for reserved in ("constructor", "__proto__", "prototype"):
                with self.subTest(slot_kind=slot_kind, reserved=reserved):
                    item = {"id": reserved, "label": "Bad", "entry": "ui/a.html"}
                    with self.assertRaisesRegex(cli.CatalogError, "reserved name"):
                        cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: [item]}))

            for bad_id in ("", "1abc", "Bad", "has space", "a.b", "a" * 33, "ok\n", 42, None):
                with self.subTest(slot_kind=slot_kind, bad_id=bad_id):
                    item = {"id": bad_id, "label": "Bad", "entry": "ui/a.html"}
                    with self.assertRaises(cli.CatalogError):
                        cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: [item]}))

            for bad_label in ("", "   ", "a" * 49, "bad\x00label", 123, None):
                with self.subTest(slot_kind=slot_kind, bad_label=bad_label):
                    item = {"id": "ok", "label": bad_label, "entry": "ui/a.html"}
                    with self.assertRaises(cli.CatalogError):
                        cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: [item]}))

            for bad_entry in (
                "",
                "   ",
                "index.html",
                "ui/app.js",
                "ui/.html",
                "ui/../a.html",
                "/ui/a.html",
                "ui\\a.html",
                " ui/a.html ",
                "ui/a.html\x00",
                None,
            ):
                with self.subTest(slot_kind=slot_kind, bad_entry=bad_entry):
                    item = {"id": "ok", "label": "Ok", "entry": bad_entry}
                    with self.assertRaises(cli.CatalogError):
                        cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: [item]}))

            with self.subTest(slot_kind=slot_kind, unknown_key=True):
                item = {"id": "ok", "label": "Ok", "entry": "ui/a.html", "extra": True}
                with self.assertRaisesRegex(cli.CatalogError, "unknown key: extra"):
                    cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={slot_kind: [item]}))

        # Page-specific icon and full_bleed errors.
        for bad_icon in ("custom_icon", "PUZZLE", "", 123, None):
            with self.subTest(bad_icon=bad_icon):
                item = {"id": "ok", "label": "Ok", "entry": "ui/a.html", "icon": bad_icon}
                with self.assertRaisesRegex(cli.CatalogError, "allowed icon identifier"):
                    cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"pages": [item]}))

        for bad_bleed in ("true", 1, 0, None):
            with self.subTest(bad_bleed=bad_bleed):
                item = {"id": "ok", "label": "Ok", "entry": "ui/a.html", "full_bleed": bad_bleed}
                with self.assertRaisesRegex(cli.CatalogError, "full_bleed must be true or false"):
                    cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"pages": [item]}))

        with self.assertRaisesRegex(cli.CatalogError, "unknown key: size"):
            cli.validate_plugin_envelope(
                WHERE,
                dict(_base_manifest(), ui={"pages": [{"id": "ok", "label": "Ok", "entry": "ui/a.html", "size": "half"}]}),
            )

        # Widget-specific size and height errors.
        for bad_size in ("sm", "md", "lg", "FULL", "", 123, None):
            with self.subTest(bad_size=bad_size):
                item = {"id": "ok", "label": "Ok", "entry": "ui/a.html", "size": bad_size}
                with self.assertRaisesRegex(cli.CatalogError, "size must be 'half' or 'full'"):
                    cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"widgets": [item]}))

        for bad_height in (159, 481, 0, -10, 240.0, "240", True, False, None):
            with self.subTest(bad_height=bad_height):
                item = {"id": "ok", "label": "Ok", "entry": "ui/a.html", "height": bad_height}
                with self.assertRaisesRegex(cli.CatalogError, "height must be an integer between 160 and 480"):
                    cli.validate_plugin_envelope(WHERE, dict(_base_manifest(), ui={"widgets": [item]}))

        with self.assertRaisesRegex(cli.CatalogError, "unknown key: icon"):
            cli.validate_plugin_envelope(
                WHERE,
                dict(_base_manifest(), ui={"widgets": [{"id": "ok", "label": "Ok", "entry": "ui/a.html", "icon": "puzzle"}]}),
            )

    def test_ui_slot_entries_must_be_in_declared_files(self):
        def _build_with_ui(ui_block: dict, extra_files: dict[str, bytes]) -> list[dict]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                plugin_id = "ui_slot_ext"
                plugin_dir = root / "plugins" / plugin_id
                plugin_dir.mkdir(parents=True)
                all_files = {"ext.py": b"class Ext:\n    pass\n", **extra_files}
                files_map = {}
                for rel, data in all_files.items():
                    target = plugin_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    files_map[rel] = hashlib.sha256(data).hexdigest()
                manifest = _base_manifest(kind="extension", plugin_id=plugin_id)
                manifest["entry_module"] = "ext"
                manifest["entry_class"] = "Ext"
                manifest["ui"] = ui_block
                manifest["files"] = files_map
                manifest["bundle_sha256"] = cli.bundle_sha256(manifest, plugin_dir)
                manifest["source"] = {
                    "type": "github",
                    "repo": "LavX/bazarr-plugin-catalog",
                    "ref": "main",
                    "commit": "0" * 40,
                    "path": f"plugins/{plugin_id}",
                }
                manifest["dependencies"] = {"requirements": []}
                (plugin_dir / "plugin.json").write_text(cli.dump_json(manifest), encoding="utf-8")
                return cli.build_plugins(root)

        html = b"<!doctype html><html></html>\n"
        built = _build_with_ui(
            {
                "pages": [{"id": "main", "label": "Main", "entry": "ui/page.html"}],
                "widgets": [{"id": "card", "label": "Card", "entry": "ui/sub/widget.html"}],
            },
            {"ui/page.html": html, "ui/sub/widget.html": html},
        )
        self.assertEqual([item["id"] for item in built], ["ui_slot_ext"])

        inherited = _build_with_ui(
            {
                "entry": "ui/index.html",
                "pages": [{"id": "main", "label": "Main"}],
                "widgets": [{"id": "card", "label": "Card"}],
            },
            {"ui/index.html": html},
        )
        self.assertEqual([item["id"] for item in inherited], ["ui_slot_ext"])

        with self.assertRaisesRegex(cli.CatalogError, r"ui\.pages\[0\]\.entry must resolve to a declared file: ui/missing\.html"):
            _build_with_ui(
                {"pages": [{"id": "main", "label": "Main", "entry": "ui/missing.html"}]},
                {},
            )

        with self.assertRaisesRegex(cli.CatalogError, r"ui\.widgets\[0\]\.entry must resolve to a declared file: ui/missing\.html"):
            _build_with_ui(
                {"widgets": [{"id": "card", "label": "Card", "entry": "ui/missing.html"}]},
                {},
            )

        with self.assertRaisesRegex(cli.CatalogError, r"ui\.entry must resolve to a declared file: ui/missing\.html"):
            _build_with_ui(
                {"entry": "ui/missing.html", "pages": [{"id": "main", "label": "Main"}]},
                {},
            )

    def test_schema_2_subtitle_provider_accepted_in_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_id = "sample_sub_provider"
            plugin_dir = root / "plugins" / plugin_id
            plugin_dir.mkdir(parents=True)
            code = b"class SampleSub:\n    pass\n"
            (plugin_dir / "sample_sub.py").write_bytes(code)
            manifest = _base_manifest(kind="subtitle_provider", plugin_id=plugin_id)
            manifest["entry_module"] = "sample_sub"
            manifest["entry_class"] = "SampleSub"
            manifest["min_sdk_version"] = "0.3.0"
            manifest["files"] = {"sample_sub.py": hashlib.sha256(code).hexdigest()}
            manifest["bundle_sha256"] = cli.bundle_sha256(manifest, plugin_dir)
            manifest["source"] = {
                "type": "github",
                "repo": "LavX/bazarr-plugin-catalog",
                "ref": "main",
                "commit": "0" * 40,
                "path": f"plugins/{plugin_id}",
            }
            manifest["dependencies"] = {"requirements": []}
            manifest_path = plugin_dir / "plugin.json"
            manifest_path.write_text(cli.dump_json(manifest), encoding="utf-8")

            built = cli.build_plugins(root)
            self.assertEqual([item["id"] for item in built], [plugin_id])

            with self.assertRaisesRegex(cli.CatalogError, f"duplicate plugin or provider id: {plugin_id}"):
                cli.build_plugins(root, taken_ids={plugin_id})

            # Legacy config_schema on schema-2 subtitle_provider is also validated when present.
            with_cfg = dict(manifest)
            with_cfg["config_schema"] = {
                "type": "object",
                "properties": {"api_key": {"type": "string"}},
            }
            with_cfg["secret_fields"] = ["api_key"]
            cli.validate_plugin_envelope(WHERE, with_cfg)

            bad_cfg = dict(manifest, config_schema={"type": "array"})
            with self.assertRaisesRegex(cli.CatalogError, "config_schema.type must be object"):
                cli.validate_plugin_envelope(WHERE, bad_cfg)

            empty_secrets = dict(manifest, secret_fields=[])
            cli.validate_plugin_envelope(WHERE, empty_secrets)

            orphan_secrets = dict(manifest, secret_fields=["api_key"])
            with self.assertRaisesRegex(cli.CatalogError, "secret_fields requires a matching config_schema declaration"):
                cli.validate_plugin_envelope(WHERE, orphan_secrets)

            for bad_secrets in ("api_key", [123], None):
                with self.subTest(bad_secrets=bad_secrets):
                    with self.assertRaisesRegex(cli.CatalogError, "secret_fields must be a string list"):
                        cli.validate_plugin_envelope(WHERE, dict(manifest, secret_fields=bad_secrets))

            bad_api = dict(manifest, kind_api="bazarr.translator.v1")
            with self.assertRaisesRegex(cli.CatalogError, "does not belong to kind subtitle_provider"):
                cli.validate_plugin_envelope(WHERE, bad_api)

            bad_media = dict(manifest, supported_media=["podcast"])
            with self.assertRaisesRegex(cli.CatalogError, "supported_media is invalid"):
                cli.validate_plugin_envelope(WHERE, bad_media)

            bad_langs = dict(manifest, languages=[123])
            with self.assertRaisesRegex(cli.CatalogError, "languages must be a string list"):
                cli.validate_plugin_envelope(WHERE, bad_langs)

            self.assertIn("bazarr.subtitle_provider.v1", cli.KIND_API_METHODS)
            self.assertTrue({"search", "download"}.issubset(cli.KIND_API_METHODS["bazarr.subtitle_provider.v1"]))

    @unittest.skipUnless(_has_module("bazarr_plugin_sdk.manifest_schema"), "requires bazarr-plugin-sdk manifest_schema")
    def test_bundle_sha256_matches_sdk_manifest_schema(self):
        manifest_schema = importlib.import_module("bazarr_plugin_sdk.manifest_schema")
        plugin_dirs = cli.discover_plugin_dirs(ROOT)
        self.assertTrue(any(path.name == "workflow" for path in plugin_dirs))
        for plugin_dir in plugin_dirs:
            with self.subTest(plugin=plugin_dir.name):
                manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
                expected = cli.bundle_sha256(manifest, plugin_dir)
                self.assertEqual(manifest_schema.bundle_sha256(manifest, plugin_dir), expected)
                files_map, computed_bundle = manifest_schema.compute_manifest_hashes(manifest, plugin_dir)
                self.assertEqual(files_map, manifest["files"])
                self.assertEqual(computed_bundle, expected)

    def test_ui_entry_rejects_non_canonical_and_url_chars_and_null_blocks(self):
        for bad_entry in (
            "ui/a//b.html",
            "ui/a/./b.html",
            "ui/a#b.html",
            "ui/a?b.html",
            "ui/a%20b.html",
            "ui/a/b.HTML",
            "ui/.html",
        ):
            with self.assertRaises(cli.CatalogError):
                cli.validate_plugin_ui("demo", {"ui": {"pages": [{"id": "h", "label": "H", "entry": bad_entry}]}})
        for bad_ui in (
            {"entry": "ui/index.html", "media_panel": None},
            {"entry": "ui/index.html", "pages": None},
            {"entry": "ui/index.html", "pages": [{"id": "h", "label": "H\nI"}]},
            {"entry": "ui/index.html", "pages": [{"id": "h", "label": "H\x00I"}]},
            {"entry": "ui/index.html", "pages": [{"id": "h", "label": " " + "a" * 48}]},
            {"entry": "ui/..html"},
            {"entry": "ui/.html"},
            {"entry": "ui/...html"},
            None,
        ):
            with self.assertRaises(cli.CatalogError):
                cli.validate_plugin_ui("demo", {"ui": bad_ui})


if __name__ == "__main__":
    unittest.main()
