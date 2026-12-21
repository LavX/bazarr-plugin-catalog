"""Tests for scripts/auto_bump.py dispatch handling and manifest normalization."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import auto_bump  # noqa: E402
from sdk import cli  # noqa: E402


class AutoBumpTests(unittest.TestCase):
    def make_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shutil.copytree(ROOT / "plugins", root / "plugins", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(ROOT / "catalog.json", root / "catalog.json")
        return root

    def test_bump_ai_harness_updates_digest_and_increments_patch(self):
        root = self.make_root()
        new_digest = "sha256:" + "1" * 64
        major, minor, patch = json.loads(
            (root / "plugins/ai_harness/plugin.json").read_text(encoding="utf-8")
        )["version"].split(".")
        expected = f"{major}.{minor}.{int(patch) + 1}"
        result = auto_bump.apply_event(
            root,
            "service-image-release",
            {
                "service": "bazarr-ai-harness",
                "image": "ghcr.io/lavx/bazarr-ai-harness",
                "digest": new_digest,
                "tag": "development",
            },
        )
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], expected)
        manifest = json.loads((root / "plugins/ai_harness/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["runtime"]["index_digest"], new_digest)
        self.assertEqual(manifest["version"], expected)
        self.assertIn("service_spec", manifest)
        cli.validate_catalog(root)

    def test_bump_ai_harness_same_digest_is_noop(self):
        root = self.make_root()
        current = json.loads((root / "plugins/ai_harness/plugin.json").read_text(encoding="utf-8"))["runtime"]["index_digest"]
        result = auto_bump.apply_event(
            root,
            "service-image-release",
            {
                "service": "bazarr-ai-harness",
                "image": "ghcr.io/lavx/bazarr-ai-harness",
                "digest": current,
                "tag": "development",
            },
        )
        self.assertFalse(result["changed"])

    def test_bump_ai_harness_refuses_bad_digest_or_image(self):
        root = self.make_root()
        with self.assertRaises(auto_bump.BumpError):
            auto_bump.apply_event(root, "service-image-release", {"image": "ghcr.io/other/img", "digest": "sha256:" + "a" * 64})
        with self.assertRaises(auto_bump.BumpError):
            auto_bump.apply_event(root, "service-image-release", {"image": "ghcr.io/lavx/bazarr-ai-harness", "digest": "bad"})

    def test_bump_ai_translator_updates_version_hashes_and_settings(self):
        root = self.make_root()
        new_whl_sha = "2" * 64

        def fake_pypi(name, version):
            if name == "lavx-ai-subtitle-translator" and version == "2.4.0":
                return {
                    "urls": [
                        {"filename": "lavx_ai_subtitle_translator-2.4.0-py3-none-any.whl", "digests": {"sha256": new_whl_sha}},
                    ]
                }
            return {"urls": [{"filename": f"{name.replace('-', '_')}-{version}-py3-none-any.whl", "digests": {"sha256": "3" * 64}}]}

        def fake_settings():
            return {
                "settings_version": 1,
                "endpoints": ["openrouter.ai"],
                "engine": [{"key": "request_timeout", "type": "integer", "default": 120}],
                "backend_types": {
                    "openrouter": {
                        "name": "OpenRouter",
                        "connection": [
                            {"key": "model", "type": "live_choice", "default": "google/gemini-2.5-flash-lite"},
                            {"key": "routing", "type": "choice", "choices": [{"value": "smartfast", "label": "smartfast"}]},
                            {
                                "key": "smart_fast",
                                "type": "choice",
                                "show_when": {"field": "routing", "equals": "smartfast"},
                                "choices": [{"value": "balanced", "label": "Balanced"}],
                            },
                            {"key": "provider_order", "type": "orderable_list"},
                        ],
                    }
                },
            }

        result = auto_bump.apply_event(
            root,
            "plugin-release",
            {"plugin": "ai_translator", "version": "2.4.0", "tag": "v2.4.0", "sha": "c" * 40},
            pypi_fetcher=fake_pypi,
            settings_fetcher=fake_settings,
        )
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], "2.4.0")
        manifest = json.loads((root / "plugins/ai_translator/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "2.4.0")
        pin = next(r for r in manifest["dependencies"]["requirements"] if r["name"] == "lavx-ai-subtitle-translator")
        self.assertEqual(pin["version"], "2.4.0")
        self.assertEqual(pin["hashes"], [f"sha256:{new_whl_sha}"])
        fields = {f["key"]: f for f in manifest["settings"]["backend_types"]["openrouter"]["fields"]}
        self.assertEqual(fields["model"]["type"], "options")
        self.assertEqual(fields["smart_fast"]["show_if"], {"equals": "smartfast", "key": "routing"})
        self.assertEqual(fields["provider_order"]["type"], "list")
        self.assertEqual(fields["provider_order"]["forbidden_if"], {"equals": "smartfast", "key": "routing"})
        cli.validate_catalog(root)


if __name__ == "__main__":
    unittest.main()
