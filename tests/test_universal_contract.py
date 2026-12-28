"""The Universal Plugin Contract v1 blocks: service_spec on oci daemon services and settings_page on any plugin."""

import copy
import json
import unittest
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
WHERE = "plugin.json"


def manifest(plugin_id):
    return json.loads((ROOT / "plugins" / plugin_id / "plugin.json").read_text(encoding="utf-8"))


# The container settings each managed service ran with before it declared them: the host's legacy
# flaresolverr_spec, ai_harness_spec, whisper_gpu_cuda_spec and whisper_gpu_vulkan_spec helpers. A manifest
# that drifts from these changes what an upgraded install runs.
LEGACY_PARITY = {
    "flaresolverr": {
        "port": 8191,
        "health_path": "/health",
        "gpu_profile": "none",
        "route_profile": "flaresolverr",
        "env": {"LOG_LEVEL": "warning", "LOG_HTML": "false", "CAPTCHA_SOLVER": "none"},
        "read_only_rootfs": False,
        "tmpfs": {"/tmp": "256m"},
        "memory_mb": 1536,
        "pids_limit": 512,
        "shm_mb": 256,
        "startup_timeout_seconds": 120,
        "pull_deadline_seconds": 900,
        "pull_idle_timeout_seconds": 120,
        "health_start_period_seconds": 20,
        "idle_timeout_seconds": 600,
    },
    "ai_harness": {
        "port": 8195,
        "health_path": "/health",
        "gpu_profile": "none",
        "route_profile": "ai_harness",
        "env": {"HARNESS_PORT": "8195", "DISABLE_AUTOUPDATER": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1"},
        "read_only_rootfs": True,
        "tmpfs": {"/tmp": "512m"},
        "memory_mb": 1536,
        "pids_limit": 256,
        "shm_mb": 64,
        "startup_timeout_seconds": 300,
        "pull_deadline_seconds": 900,
        "pull_idle_timeout_seconds": 120,
        "health_start_period_seconds": 20,
        "idle_timeout_seconds": 600,
    },
    "whisper_gpu_cuda": {
        "port": 8000,
        "health_path": "/health",
        "gpu_profile": "cuda",
        "route_profile": "openai_audio",
        "env": {"UVICORN_HOST": "0.0.0.0", "UVICORN_PORT": "8000", "WHISPER__INFERENCE_DEVICE": "cuda"},
        "cache_volume": "/home/ubuntu/.cache/huggingface",
        "read_only_rootfs": False,
        "tmpfs": {"/tmp": "1024m"},
        "memory_mb": 8192,
        "pids_limit": 512,
        "shm_mb": 512,
        "startup_timeout_seconds": 3600,
        "pull_deadline_seconds": 3600,
        "pull_idle_timeout_seconds": 300,
        "health_start_period_seconds": 30,
        "idle_timeout_seconds": 600,
    },
    "whisper_gpu_vulkan": {
        "port": 8000,
        "health_path": "/health",
        "gpu_profile": "vulkan",
        "route_profile": "openai_audio",
        "env": {"UVICORN_HOST": "0.0.0.0", "UVICORN_PORT": "8000", "TRANSCRIBE_BACKEND": "vulkan"},
        "cache_volume": "/home/ubuntu/.cache/huggingface",
        "read_only_rootfs": False,
        "tmpfs": {"/tmp": "1024m"},
        "memory_mb": 6144,
        "pids_limit": 512,
        "shm_mb": 256,
        "startup_timeout_seconds": 3600,
        "pull_deadline_seconds": 3600,
        "pull_idle_timeout_seconds": 300,
        "health_start_period_seconds": 30,
        "idle_timeout_seconds": 600,
    },
}


def synthetic_service():
    """A made-up third-party GPU service: nothing in the catalog or the host names it."""
    return {
        "schema_version": 2,
        "id": "acme_gpu_runner",
        "kind": "service",
        "kind_api": "bazarr.service.v1",
        "name": "Acme GPU Runner",
        "version": "1.0.0",
        "runtime": {
            "artifact": "oci",
            "process": "daemon",
            "image": "ghcr.io/acme/runner",
            "index_digest": "sha256:" + "a" * 64,
        },
        "permissions": ["docker", "network"],
        "platforms": ["linux-x86_64"],
        "provides": ["acme_gpu.v1"],
        "requires": [],
        "endpoints": [],
        "service_spec": {
            "port": 9000,
            "health_path": "/healthz",
            "gpu_profile": "cuda",
            "route_profile": "openai_audio",
            "env": {"ACME_MODE": "fast"},
            "cache_volume": "/models/acme",
            "memory_mb": 4096,
            "cpus": 2.5,
        },
    }


def synthetic_transcriber():
    """A made-up third-party transcriber with its own settings page."""
    return {
        "schema_version": 2,
        "id": "acme_transcriber",
        "kind": "transcriber",
        "kind_api": "bazarr.transcriber.v1",
        "name": "Acme Transcriber",
        "version": "0.1.0",
        "runtime": {"artifact": "python", "process": "worker"},
        "permissions": ["binaries", "data_dir", "media_read", "network"],
        "platforms": ["any"],
        "provides": ["acme.transcriber.v1"],
        "requires": [],
        "endpoints": [],
        "settings_page": {
            "title": "Acme",
            "test_action": {"label": "Test", "op": "test"},
            "origin_field": "server",
            "sections": [
                {
                    "id": "main",
                    "title": "Main",
                    "fields": [
                        {
                            "key": "mode",
                            "type": "choice",
                            "label": "Mode",
                            "default": "remote",
                            "options": [{"value": "remote", "label": "Remote"}, {"value": "local", "label": "Local"}],
                        },
                        {
                            "key": "server",
                            "type": "text",
                            "label": "Server",
                            "url": True,
                            "default": "",
                            "visible_when": {"mode": "remote"},
                        },
                        {
                            "key": "token",
                            "type": "secret",
                            "label": "Token",
                            "origin_bound_secret": True,
                            "visible_when": {"mode": ["remote"]},
                        },
                        {
                            "key": "model",
                            "type": "model_picker",
                            "label": "Model",
                            "options_op": "options",
                            "download_action": "fetch",
                        },
                        {
                            "key": "ffmpeg",
                            "type": "text",
                            "label": "ffmpeg",
                            "default": "ffmpeg",
                            "grant": "executable",
                            "executable_names": ["ffmpeg"],
                        },
                    ],
                }
            ],
            "actions": [{"id": "fetch", "op": "download_model", "label": "Fetch", "network": True, "heavy": True}],
            "local_assets": [
                {
                    "when": {"mode": "local"},
                    "model_field": "model",
                    "file_template": "acme-{model}.bin",
                    "download_action": "fetch",
                }
            ],
        },
    }


class ServiceSpecTests(unittest.TestCase):
    def test_every_managed_service_keeps_its_legacy_container_settings(self):
        for plugin_id, expected in LEGACY_PARITY.items():
            with self.subTest(plugin_id):
                spec = manifest(plugin_id)["service_spec"]
                gpu_help = spec.pop("gpu_help", None)
                self.assertEqual(spec, expected)
                self.assertNotIn("cpus", spec)
                self.assertEqual(gpu_help is not None, expected["gpu_profile"] != "none")

    def test_a_third_party_gpu_service_needs_no_catalog_code(self):
        cli.validate_plugin_envelope(WHERE, synthetic_service())

    def test_an_oci_daemon_without_a_service_spec_is_refused(self):
        item = synthetic_service()
        del item["service_spec"]
        with self.assertRaisesRegex(cli.CatalogError, "must declare service_spec"):
            cli.validate_plugin_envelope(WHERE, item)

    def test_service_spec_refusals(self):
        cases = {
            "unknown key": ({"devices": ["/dev/sda"]}, "unknown key: devices"),
            "missing route profile": ({"route_profile": None}, "must declare route_profile"),
            "privileged port": ({"port": 80}, "port must be an integer from 1024"),
            "boolean port": ({"port": True}, "port must be an integer"),
            "health traversal": ({"health_path": "/a/../b"}, "health_path"),
            "health query": ({"health_path": "/health?x=1"}, "health_path"),
            "relative health": ({"health_path": "health"}, "health_path"),
            "unknown gpu profile": ({"gpu_profile": "rocm"}, "gpu_profile must be one of"),
            "unknown route profile": ({"route_profile": "anything"}, "route_profile must be one of"),
            "denied env key": ({"env": {"LD_PRELOAD": "/x.so"}}, "must not set LD_PRELOAD"),
            "denied env prefix": ({"env": {"NVIDIA_VISIBLE_DEVICES": "all"}}, "must not set NVIDIA_VISIBLE_DEVICES"),
            "lower-case env key": ({"env": {"path": "/bin"}}, "upper-case variable name"),
            "env newline": ({"env": {"ACME": "a\nb"}}, "on one line"),
            "too many env entries": ({"env": {f"K{i:02d}": "v" for i in range(33)}}, "at most 32 entries"),
            "cache outside roots": ({"cache_volume": "/etc/acme"}, "cache_volume must be an absolute container path"),
            "cache traversal": ({"cache_volume": "/models/../etc"}, "cache_volume"),
            "bare home cache": ({"cache_volume": "/home"}, "cache_volume"),
            "tmpfs outside roots": ({"tmpfs": {"/etc": "64m"}}, "tmpfs path '/etc'"),
            "tmpfs too large": ({"tmpfs": {"/tmp": "4096m"}}, "at most 2048m"),
            "tmpfs bad size": ({"tmpfs": {"/tmp": "1g"}}, "size must look like 256m"),
            "memory over the cap": ({"memory_mb": 32768}, "memory_mb must be an integer from 128 to 16384"),
            "startup too long": ({"startup_timeout_seconds": 7200}, "startup_timeout_seconds"),
            "shm too small": ({"shm_mb": 16}, "shm_mb"),
            "cpus out of range": ({"cpus": 64}, "cpus must be a number"),
            "read only not a bool": ({"read_only_rootfs": "yes"}, "read_only_rootfs must be true or false"),
            "gpu help on cpu": (
                {"gpu_profile": "none", "gpu_help": "Install drivers"},
                "only applies to a GPU profile",
            ),
        }
        for label, (changes, pattern) in cases.items():
            with self.subTest(label):
                item = synthetic_service()
                for key, value in changes.items():
                    if value is None:
                        item["service_spec"].pop(key)
                    else:
                        item["service_spec"][key] = value
                with self.assertRaisesRegex(cli.CatalogError, pattern):
                    cli.validate_plugin_envelope(WHERE, item)

    def test_flaresolverr_log_level_stays_warning(self):
        item = manifest("flaresolverr")
        item["service_spec"]["env"]["LOG_LEVEL"] = "info"
        with self.assertRaisesRegex(cli.CatalogError, "LOG_LEVEL must stay warning"):
            cli.validate_plugin_envelope(WHERE, item)

    def test_a_service_spec_only_belongs_on_an_oci_daemon_service(self):
        item = synthetic_transcriber()
        item["service_spec"] = synthetic_service()["service_spec"]
        with self.assertRaisesRegex(cli.CatalogError, "only valid on a service plugin"):
            cli.validate_plugin_envelope(WHERE, item)


class CloudflareBypassTests(unittest.TestCase):
    def test_it_stands_in_for_flaresolverr(self):
        ours, theirs = manifest("cloudflare_bypass"), manifest("flaresolverr")
        self.assertEqual(ours["provides"], theirs["provides"])
        self.assertEqual(ours["service_spec"]["route_profile"], theirs["service_spec"]["route_profile"])
        # The host takes the first live service in id order, so this is what makes it the preferred one.
        self.assertLess(ours["id"], theirs["id"])

    def test_it_only_claims_the_platforms_its_image_is_built_for(self):
        self.assertEqual(manifest("cloudflare_bypass")["platforms"], ["linux-x86_64", "linux-aarch64"])

    def test_the_root_filesystem_stays_read_only(self):
        spec = manifest("cloudflare_bypass")["service_spec"]
        self.assertTrue(spec["read_only_rootfs"])
        self.assertIn("/tmp", spec["tmpfs"])


class SettingsPageTests(unittest.TestCase):
    def test_whisper_declares_every_engine_mode(self):
        page = manifest("whisper")["settings_page"]
        fields = {item["key"]: item for section in page["sections"] for item in section["fields"]}
        modes = [option["value"] for option in fields["api_mode"]["options"]]
        self.assertEqual(modes, ["local", "local_parakeet", "managed_gpu", "whisper_asr", "openai_compatible"])
        self.assertEqual(page["title"], "WhisperAI")
        self.assertEqual(page["service_capability"], "whisper_gpu.v1")
        self.assertEqual(page["service_mode_value"], "managed_gpu")
        self.assertEqual(page["origin_field"], "endpoint")
        self.assertEqual(fields["ffmpeg_path"]["grant"], "executable")
        self.assertEqual(fields["ffmpeg_path"]["executable_names"], ["ffmpeg", "ffmpeg.exe"])
        self.assertEqual(fields["custom_model_path"]["grant"], "read_file")
        self.assertTrue(fields["api_key"]["origin_bound_secret"])
        self.assertEqual(fields["gpu_service_id"]["type"], "service_picker")
        actions = {action["id"] for action in page["actions"]}
        self.assertLessEqual({"download_model", "delete_model"}, actions)
        assets = page["local_assets"]
        self.assertEqual(
            [asset.get("asset_id") or asset.get("file_template") or asset.get("dir_template") for asset in assets],
            ["ggml-{model}.bin", "silero-vad", "parakeet/{model}", "silero-vad-onnx"],
        )

    def test_whisper_page_matches_its_stored_settings(self):
        item = manifest("whisper")
        page_keys = {field["key"] for section in item["settings_page"]["sections"] for field in section["fields"]}
        self.assertEqual(page_keys, {field["key"] for field in item["settings"]["fields"]})

    def test_a_third_party_transcriber_page_needs_no_catalog_code(self):
        cli.validate_plugin_envelope(WHERE, synthetic_transcriber())

    def test_settings_page_refusals(self):
        def field(page, key):
            return next(item for item in page["sections"][0]["fields"] if item["key"] == key)

        def set_in(fn):
            def change(page):
                fn(page)

            return change

        cases = {
            "unknown top key": (set_in(lambda p: p.update(theme="dark")), "unknown key: theme"),
            "missing title": (set_in(lambda p: p.pop("title")), "title must be non-empty"),
            "bad slug": (set_in(lambda p: p.update(slug="Acme Page")), "slug must use lowercase"),
            "unknown field type": (set_in(lambda p: field(p, "server").update(type="html")), "unsupported type"),
            "unknown field key": (set_in(lambda p: field(p, "server").update(onclick="x")), "unknown key: onclick"),
            "choice without options": (
                set_in(lambda p: field(p, "mode").pop("options")),
                "options must be a non-empty list",
            ),
            "default outside options": (
                set_in(lambda p: field(p, "mode").update(default="cloud")),
                "not one of its options",
            ),
            "secret with a default": (
                set_in(lambda p: field(p, "token").update(default="abc")),
                "cannot carry a default",
            ),
            "origin secret on text": (
                set_in(lambda p: field(p, "server").update(origin_bound_secret=True)),
                "origin_bound_secret needs a secret",
            ),
            "origin secret without origin field": (set_in(lambda p: p.pop("origin_field")), "needs origin_field"),
            "visible_when unknown field": (
                set_in(lambda p: field(p, "server").update(visible_when={"ghost": "x"})),
                "undeclared field 'ghost'",
            ),
            "visible_when unknown option": (
                set_in(lambda p: field(p, "server").update(visible_when={"mode": "cloud"})),
                "unknown options",
            ),
            "executable without names": (
                set_in(lambda p: field(p, "ffmpeg").pop("executable_names")),
                "executable_names must be a non-empty list",
            ),
            "executable name with a path": (
                set_in(lambda p: field(p, "ffmpeg").update(executable_names=["/usr/bin/ffmpeg"])),
                "distinct file names",
            ),
            "executable default outside names": (
                set_in(lambda p: field(p, "ffmpeg").update(default="/bin/sh")),
                "one of executable_names",
            ),
            "grant on a toggle": (
                set_in(lambda p: field(p, "mode").update(grant="read_file")),
                "grant must be executable or read_file",
            ),
            "undeclared download action": (
                set_in(lambda p: field(p, "model").update(download_action="ghost")),
                "must name a declared action",
            ),
            "reserved action id": (
                set_in(lambda p: p["actions"][0].update(id="prepare_service")),
                "reserved for the host",
            ),
            "action op outside the kind": (set_in(lambda p: p["actions"][0].update(op="shell")), "not a method"),
            "test op outside the kind": (set_in(lambda p: p["test_action"].update(op="exec")), "test_action op"),
            "action without network flag": (set_in(lambda p: p["actions"][0].pop("network")), "must state network"),
            "action in an unknown section": (
                set_in(lambda p: p["actions"][0].update(section="ghost")),
                "declared section",
            ),
            "bad input pattern": (
                set_in(lambda p: p["actions"][0].update(inputs=[{"key": "url", "label": "URL", "pattern": "("}])),
                "not a valid regular expression",
            ),
            "asset path traversal": (
                set_in(
                    lambda p: p["local_assets"].append(
                        {
                            "when": {"mode": "local"},
                            "asset_id": "vad",
                            "relative_path": "../../etc/passwd",
                            "download_action": "fetch",
                        }
                    )
                ),
                "relative POSIX path",
            ),
            "asset absolute path": (
                set_in(
                    lambda p: p["local_assets"].append(
                        {
                            "when": {"mode": "local"},
                            "asset_id": "vad",
                            "relative_path": "/etc/passwd",
                            "download_action": "fetch",
                        }
                    )
                ),
                "relative POSIX path",
            ),
            "asset template without model": (
                set_in(lambda p: p["local_assets"][0].update(file_template="fixed.bin")),
                "{model} placeholder",
            ),
            "asset template with another placeholder": (
                set_in(lambda p: p["local_assets"][0].update(file_template="{model}-{user}.bin")),
                "{model} placeholder",
            ),
            "asset with two shapes": (
                set_in(lambda p: p["local_assets"][0].update(asset_id="x", relative_path="x.bin")),
                "exactly one of",
            ),
            "asset when on an unknown field": (
                set_in(lambda p: p["local_assets"][0].update(when={"ghost": 1})),
                "compare a declared field",
            ),
            "service capability alone": (
                set_in(lambda p: p.update(service_capability="acme_gpu.v1")),
                "must be declared together",
            ),
            "service picker without capability": (
                set_in(
                    lambda p: p["sections"][0]["fields"].append(
                        {"key": "gpu", "type": "service_picker", "label": "GPU"}
                    )
                ),
                "service_picker field needs service_capability",
            ),
            "field declared twice": (
                set_in(
                    lambda p: p["sections"].append(
                        {"id": "more", "title": "More", "fields": [{"key": "mode", "type": "text", "label": "Again"}]}
                    )
                ),
                "declared twice",
            ),
        }
        for label, (change, pattern) in cases.items():
            with self.subTest(label):
                item = synthetic_transcriber()
                change(item["settings_page"])
                with self.assertRaisesRegex(cli.CatalogError, pattern):
                    cli.validate_plugin_envelope(WHERE, item)

    def test_action_inputs_cannot_override_settings_fields(self):
        for name in ("ffmpeg", "server", "config"):
            for where in ("params", "inputs"):
                with self.subTest(name=name, where=where):
                    item = synthetic_transcriber()
                    action = item["settings_page"]["actions"][0]
                    if where == "params":
                        action["params"] = {name: "/bin/sh"}
                    else:
                        action["inputs"] = [{"key": name, "label": "Value"}]
                    with self.assertRaisesRegex(cli.CatalogError, "would override a settings field"):
                        cli.validate_plugin_envelope(WHERE, item)
        item = synthetic_transcriber()
        item["settings_page"]["actions"][0]["inputs"] = [
            {"key": "model", "label": "URL"},
            {"key": "alias", "label": "A"},
        ]
        cli.validate_plugin_envelope(WHERE, item)

    def test_local_assets_need_the_data_dir_permission(self):
        item = synthetic_transcriber()
        item["permissions"].remove("data_dir")
        with self.assertRaisesRegex(cli.CatalogError, "needs the data_dir permission"):
            cli.validate_plugin_envelope(WHERE, item)

    def test_a_page_and_its_stored_settings_cannot_drift(self):
        item = manifest("whisper")
        item["settings"]["fields"] = [field for field in item["settings"]["fields"] if field["key"] != "beam_size"]
        with self.assertRaisesRegex(cli.CatalogError, "settings does not declare: beam_size"):
            cli.validate_plugin_envelope(WHERE, item)
        item = manifest("whisper")
        page = copy.deepcopy(item["settings_page"])
        page["sections"][-1]["fields"] = [f for f in page["sections"][-1]["fields"] if f["key"] != "pass_video_name"]
        item["settings_page"] = page
        with self.assertRaisesRegex(cli.CatalogError, "does not show: pass_video_name"):
            cli.validate_plugin_envelope(WHERE, item)


class SignedFeedTests(unittest.TestCase):
    def test_the_signed_feed_carries_both_blocks_unchanged(self):
        body = cli.build_signed_feed(ROOT, "beta")
        served = {entry["manifest"]["id"]: entry["manifest"] for entry in body["plugins"]}
        self.assertEqual(served["whisper"]["settings_page"], manifest("whisper")["settings_page"])
        for plugin_id in LEGACY_PARITY:
            with self.subTest(plugin_id):
                self.assertEqual(served[plugin_id]["service_spec"], manifest(plugin_id)["service_spec"])


if __name__ == "__main__":
    unittest.main()
