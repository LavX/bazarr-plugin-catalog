"""Unit and manifest tests for plugins/whisper (WhisperAI transcriber plugin)."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "whisper"


def _sdk_errors_available() -> bool:
    try:
        return importlib.util.find_spec("bazarr_plugin_sdk.errors") is not None
    except ModuleNotFoundError:
        return False


def _ensure_transcriber_sdk() -> None:
    """Install a minimal transcriber.v1 shim when an older bazarr-plugin-sdk is installed."""
    try:
        if importlib.util.find_spec("bazarr_plugin_sdk.transcriber.v1") is not None:
            return
    except ModuleNotFoundError:
        pass
    if "bazarr_plugin_sdk.transcriber.v1" in sys.modules:
        return
    import bazarr_plugin_sdk.errors as sdk_errors

    for name, value in (
        ("CANCELLED", "cancelled"),
        ("DEPENDENCY_UNAVAILABLE", "dependency_unavailable"),
        ("INVALID_CONFIG", "invalid_config"),
        ("PLUGIN_ERROR", "plugin_error"),
        ("TEMPORARY_FAILURE", "temporary_failure"),
        ("TIMEOUT", "timeout"),
    ):
        if not hasattr(sdk_errors, name):
            setattr(sdk_errors, name, value)

    transcriber_pkg = types.ModuleType("bazarr_plugin_sdk.transcriber")
    transcriber_pkg.__path__ = []
    v1_mod = types.ModuleType("bazarr_plugin_sdk.transcriber.v1")
    v1_mod.KIND_API = "bazarr.transcriber.v1"

    class TranscriberPlugin:
        kind_api = "bazarr.transcriber.v1"

        def describe(self):
            raise NotImplementedError

        def validate(self, config):
            return dict(config)

    v1_mod.TranscriberPlugin = TranscriberPlugin
    sys.modules["bazarr_plugin_sdk.transcriber"] = transcriber_pkg
    sys.modules["bazarr_plugin_sdk.transcriber.v1"] = v1_mod


@contextmanager
def _patch_sys_modules(overrides: dict[str, object]):
    sentinel = object()
    saved = {name: sys.modules.get(name, sentinel) for name in overrides}
    sys.modules.update(overrides)
    try:
        yield
    finally:
        for name, prev in saved.items():
            if prev is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


def _load_whisper_module():
    _ensure_transcriber_sdk()
    spec = importlib.util.spec_from_file_location("whisper_plugin_test", PLUGIN_DIR / "whisper.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeHttpClient:
    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []
        self.api_keys = []

    def factory(self, base_url, api_key=None):
        self.api_keys.append(api_key)
        outer = self

        class _Client:
            def get(self, url, timeout, *, ctx=None):
                del ctx
                outer.calls.append(("GET", url, timeout, api_key))
                for prefix, answer in outer.responses.items():
                    if url.endswith(prefix) or url == prefix:
                        return answer
                return (404, b"", "text/plain")

            def post_empty(self, url, *, timeout=30, ctx=None):
                del ctx
                outer.calls.append(("POST_EMPTY", url, timeout, api_key))
                for prefix, answer in outer.responses.items():
                    if url.endswith(prefix) or url == prefix:
                        return answer
                return (200, b"{}", "application/json")

            def post_multipart(
                self, url, *, query=None, fields=None, files=None, timeout=30, ctx=None
            ):
                del ctx
                outer.calls.append(("POST", url, query or {}, fields or {}, sorted((files or {}).keys()), timeout, api_key))
                for prefix, answer in outer.responses.items():
                    if url.endswith(prefix) or url == prefix:
                        return answer
                return (b"1\n00:00:01,000 --> 00:00:02,000\nHello world\n", "text/plain")

        return _Client()


class WhisperManifestTests(unittest.TestCase):
    def test_manifest_and_bundle_hashes_are_valid(self):
        manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        cli.validate_plugin_envelope("plugins/whisper/plugin.json", manifest)
        self.assertEqual(manifest["id"], "whisper")
        self.assertEqual(manifest["kind"], "transcriber")
        self.assertEqual(manifest["kind_api"], "bazarr.transcriber.v1")
        self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, PLUGIN_DIR))
        field_keys = {f["key"] for f in manifest["settings"]["fields"]}
        self.assertTrue(
            {"api_mode", "gpu_service_id", "endpoint", "api_key", "model", "vad_filter", "initial_prompt"}
            <= field_keys
        )
        api_key_field = next(f for f in manifest["settings"]["fields"] if f["key"] == "api_key")
        self.assertTrue(api_key_field.get("secret"))

    def test_gpu_service_manifests_and_hashes_are_valid(self):
        for plugin_id, expected_cap in (
            ("whisper_gpu_cuda", "whisper_gpu_cuda.v1"),
            ("whisper_gpu_vulkan", "whisper_gpu_vulkan.v1"),
        ):
            pdir = ROOT / "plugins" / plugin_id
            manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
            readme = (pdir / "README.md").read_text(encoding="utf-8")
            cli.validate_plugin_envelope(f"plugins/{plugin_id}/plugin.json", manifest)
            self.assertEqual(manifest["id"], plugin_id)
            self.assertEqual(manifest["kind"], "service")
            self.assertEqual(manifest["kind_api"], "bazarr.service.v1")
            self.assertEqual(manifest["runtime"]["artifact"], "oci")
            self.assertEqual(manifest["runtime"]["process"], "daemon")
            self.assertIn("whisper_gpu.v1", manifest["provides"])
            self.assertIn(expected_cap, manifest["provides"])
            self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, pdir))
            if plugin_id == "whisper_gpu_cuda":
                self.assertIn("Faster-Whisper", manifest["description"])
                self.assertNotIn("Parakeet", manifest["description"])
                self.assertNotIn("Parakeet", readme)
                self.assertIn("deepdml/faster-whisper-large-v3-turbo-ct2", readme)
                self.assertIn("Systran/faster-whisper-large-v3", readme)
                self.assertIn("8.6 GB", readme)
            else:
                self.assertIn("transcribe.cpp", manifest["description"])
                self.assertIn("handy-computer/whisper-large-v3-turbo-gguf", readme)
                self.assertIn("handy-computer/parakeet-tdt-0.6b-v3-gguf", readme)
                self.assertIn("14.5 GB", readme)

    def test_sdk_known_multiwheel_packages_include_whisper_native_deps(self):
        for pkg in ("numpy", "pywhispercpp", "sherpa-onnx", "sherpa-onnx-core"):
            self.assertIn(pkg, cli.KNOWN_MULTIWHEEL_PACKAGES)


@unittest.skipUnless(_sdk_errors_available(), "bazarr_plugin_sdk not installed")
class WhisperPluginBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_whisper_module()

    def test_describe_and_validate(self):
        plugin = self.mod.WhisperPlugin()
        info = plugin.describe()
        self.assertEqual(info["id"], "whisper")
        self.assertEqual(info["default_mode"], "local")
        self.assertIn("local", info["api_modes"])
        self.assertIn("local_parakeet", info["api_modes"])
        self.assertIn("whisper_asr", info["api_modes"])
        self.assertIn("openai_compatible", info["api_modes"])
        self.assertIn("eng", info["languages"])
        self.assertIn("hun", info["languages"])
        self.assertIn("hu", info["parakeet_languages"])

        local_cfg = plugin.validate({})
        self.assertEqual(local_cfg["api_mode"], "local")
        self.assertEqual(local_cfg["model"], "large-v3-turbo-q5_0")
        self.assertTrue(local_cfg["vad_filter"])

        parakeet_cfg = plugin.validate({"api_mode": "local_parakeet"})
        self.assertEqual(parakeet_cfg["api_mode"], "local_parakeet")
        self.assertEqual(parakeet_cfg["model"], "parakeet-tdt-0.6b-v3-int8")
        self.assertTrue(parakeet_cfg["vad_filter"])

        cfg = plugin.validate(
            {
                "api_mode": "whisper_asr",
                "endpoint": "http://127.0.0.1:9000/",
                "vad_filter": True,
            }
        )
        self.assertEqual(cfg["endpoint"], "http://127.0.0.1:9000")
        self.assertTrue(cfg["vad_filter"])

    def test_local_engine_models_test_and_transcribe(self):
        import tempfile
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            (models_dir / "ggml-base.bin").write_bytes(b"lmgg" + b"\x00" * (2 * 1024 * 1024 - 4))

            class FakeLocal(self.mod.LocalWhisperEngine):
                def available_info(self):
                    return {"engine": "whisper.cpp (pywhispercpp)", "version": "1.5.1", "cpu_count": 8}

                def transcribe(self, pcm_bytes, **kwargs):
                    self.last_kwargs = kwargs
                    segs = [SimpleNamespace(t0=100, t1=350, text="Hello from local whisper")]
                    return self.mod._segments_to_srt(segs) if hasattr(self, "mod") else b"1\n00:00:01,000 --> 00:00:03,500\nHello from local whisper\n"

            fake_local = FakeLocal(models_dir=models_dir)
            plugin = self.mod.WhisperPlugin(
                audio_runner=lambda *_a, **_kw: b"\x00\x01" * 160,
                ffmpeg_prober=lambda _p: "ffmpeg version 7.1",
                path_exists=lambda _p: True,
                local_engine=fake_local,
            )
            models = plugin.options("model", {"api_mode": "local"}, {})
            base_entry = next(m for m in models if m["value"] == "base")
            self.assertTrue(base_entry["downloaded"])
            self.assertEqual(base_entry["size_bytes"], 2 * 1024 * 1024)

            probe = plugin.test({"api_mode": "local", "model": "base"}, {})
            self.assertTrue(probe["ok"])
            self.assertTrue(probe["model_downloaded"])

            out = plugin.transcribe(
                {
                    "video_path": "/media/local.mkv",
                    "language": "eng",
                    "audio_languages": ["eng"],
                    "config": {"api_mode": "local", "model": "base", "threads": 4},
                    "secrets": {},
                },
                ctx=None,
            )
            self.assertFalse(out["empty"])
            self.assertIn(b"Hello from local whisper", base64.b64decode(out["content_b64"]))
            self.assertEqual(fake_local.last_kwargs["model_name"], "base")
            self.assertEqual(fake_local.last_kwargs["threads"], 4)

            deleted = plugin.delete_model("base", {})
            self.assertTrue(deleted["deleted"])
            self.assertFalse((models_dir / "ggml-base.bin").exists())

    def test_local_silero_vad_and_custom_ggml_models(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            custom_local_bin = Path(tmp) / "my-distil-v3.bin"
            custom_local_bin.write_bytes(b"lmgg" + b"\x00" * 1024)

            engine = self.mod.LocalWhisperEngine(models_dir=models_dir)

            def fake_download(url, dest, *, expected_sha256=None, **_kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"lmgg" + b"\x01" * 2048)
                return dest.stat().st_size

            with mock.patch.object(self.mod, "_download_file_verified", side_effect=fake_download) as dl_mock:
                # 1. Pre-download and delete Silero VAD
                vad_res = engine.download_model(self.mod.SILERO_VAD_MODEL_ID)
                self.assertEqual(vad_res["model"], "silero-vad")
                self.assertTrue(vad_res["downloaded"])
                self.assertTrue(engine.vad_downloaded())
                self.assertEqual(dl_mock.call_args.kwargs["expected_sha256"], self.mod.SILERO_VAD_SHA256)

                # 2. Download a custom GGML model over HTTPS
                custom_res = engine.download_model(
                    "https://huggingface.co/distil-whisper/distil-large-v3-ggml/resolve/main/ggml-distil-large-v3.bin",
                    custom_name="distil-large-v3",
                )
                self.assertEqual(custom_res["model"], "custom/distil-large-v3")
                self.assertTrue(custom_res["path"].endswith("custom/distil-large-v3.bin"))
                self.assertTrue(custom_res["downloaded"])

                # Reject insecure HTTP URLs and path-traversal model IDs
                with self.assertRaises(Exception):
                    engine.download_model("http://example.com/ggml-bad.bin")
                with self.assertRaises(Exception):
                    engine.delete_model("custom/../escape")

                # Custom model appears in local model listing
                listed = engine.list_models()
                custom_opt = next(m for m in listed if m["value"] == "custom/distil-large-v3")
                self.assertTrue(custom_opt["downloaded"])
                self.assertTrue(custom_opt["custom"])

                # 3. Verify LocalWhisperEngine.transcribe forwards vad + vad_model_path to Model.transcribe
                transcribe_calls = []

                class _FakeModel:
                    def transcribe(self, audio, **kwargs):
                        transcribe_calls.append(kwargs)
                        return [SimpleNamespace(t0=0, t1=150, text="Clean speech")]

                with mock.patch.object(engine, "_load_model", return_value=_FakeModel()) as load_mock:
                    srt = engine.transcribe(
                        b"\x00\x01" * 160,
                        model_name="custom/distil-large-v3",
                        custom_model_path=str(custom_local_bin),
                        language_alpha2="en",
                        translate=False,
                        threads=4,
                        initial_prompt="",
                        temperature=None,
                        word_timestamps=False,
                        vad_filter=True,
                    )
                self.assertIn(b"Clean speech", srt)
                load_mock.assert_called_once_with(
                    "custom/distil-large-v3",
                    4,
                    beam_size=5,
                    custom_model_path=str(custom_local_bin),
                    ctx=None,
                )
                self.assertTrue(transcribe_calls[0]["vad"])
                self.assertEqual(transcribe_calls[0]["vad_model_path"], str(engine.vad_model_path()))
                self.assertFalse(transcribe_calls[0]["print_progress"])
                self.assertEqual(transcribe_calls[0]["beam_search"], {"beam_size": 5, "patience": -1.0})

                # 4. Plugin test() reports vad_downloaded and checks custom_model_path
                with mock.patch.object(
                    engine,
                    "available_info",
                    return_value={"engine": "whisper.cpp (pywhispercpp)", "version": "1.5.1", "cpu_count": 8},
                ):
                    plugin = self.mod.WhisperPlugin(
                        ffmpeg_prober=lambda _p: "ffmpeg version 7.1",
                        local_engine=engine,
                    )
                    ok_probe = plugin.test(
                        {
                            "api_mode": "local",
                            "model": "custom/distil-large-v3",
                            "custom_model_path": str(custom_local_bin),
                            "vad_filter": True,
                        },
                        {},
                    )
                    self.assertTrue(ok_probe["ok"])
                    self.assertTrue(ok_probe["vad_downloaded"])
                    self.assertTrue(ok_probe["model_downloaded"])

                    with self.assertRaises(self.mod.PluginError):
                        plugin.test(
                            {
                                "api_mode": "local",
                                "custom_model_path": str(Path(tmp) / "does-not-exist.bin"),
                            },
                            {},
                        )

                # 5. Delete custom model and Silero VAD
                self.assertTrue(engine.delete_model("custom/distil-large-v3")["deleted"])
                self.assertFalse(any(m["value"] == "custom/distil-large-v3" for m in engine.list_models()))
                self.assertTrue(engine.delete_model(self.mod.SILERO_VAD_MODEL_ID)["deleted"])
                self.assertFalse(engine.vad_downloaded())

                # 6. large-v3-turbo rejects direct audio-to-English translate task clearly
                turbo_plugin = self.mod.WhisperPlugin(
                    audio_runner=lambda *_a, **_kw: b"\x00\x01" * 160,
                    path_exists=lambda _p: True,
                    local_engine=engine,
                )
                with self.assertRaises(self.mod.PluginError) as ctx_err:
                    turbo_plugin.transcribe(
                        {
                            "video_path": "/media/foreign.mkv",
                            "language": "eng",
                            "audio_languages": ["jpn"],
                            "config": {"api_mode": "local", "model": "large-v3-turbo-q5_0"},
                            "secrets": {},
                        },
                        ctx=None,
                    )
                self.assertEqual(ctx_err.exception.code, self.mod.INVALID_CONFIG)

    def test_local_parakeet_engine_and_srt_cues(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        # Verify SentencePiece token-timestamp cue grouping and SRT formatting
        cues = self.mod._parakeet_tokens_to_cues(
            ["\u2581Hello", "\u2581world.", "\u2581How", "\u2581are", "\u2581you?"],
            [0.10, 0.55, 1.80, 2.05, 2.30],
            [0.35, 0.40, 0.20, 0.20, 0.30],
            offset_sec=10.0,
            fallback_text="Hello world. How are you?",
            fallback_duration=3.0,
        )
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0][2], "Hello world.")
        self.assertAlmostEqual(cues[0][0], 10.10, places=2)
        self.assertEqual(cues[1][2], "How are you?")
        self.assertAlmostEqual(cues[1][0], 11.80, places=2)
        srt_bytes = self.mod._cues_to_srt(cues)
        self.assertIn(b"00:00:10,100 --> 00:00:10,950", srt_bytes)
        self.assertIn(b"Hello world.", srt_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            parakeet = self.mod.LocalParakeetEngine(models_dir=models_dir)

            downloaded_shas = []

            def fake_download(url, dest, *, expected_sha256=None, **_kwargs):
                downloaded_shas.append((dest.name, expected_sha256))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"ONNX" + b"\x00" * 1024)
                return dest.stat().st_size

            with mock.patch.object(self.mod, "_download_file_verified", side_effect=fake_download):
                res = parakeet.download_model("parakeet-tdt-0.6b-v3-int8")
                self.assertTrue(res["downloaded"])
                self.assertEqual(len(downloaded_shas), 4)
                self.assertTrue(all(sha for _, sha in downloaded_shas))

                vad_res = parakeet.download_model("silero-vad-onnx")
                self.assertTrue(vad_res["downloaded"])
                self.assertTrue(parakeet.vad_downloaded())
                self.assertEqual(downloaded_shas[-1][1], self.mod.SILERO_VAD_ONNX_SHA256)

                listed = parakeet.list_models()
                self.assertEqual(listed[0]["value"], "parakeet-tdt-0.6b-v3-int8")
                self.assertTrue(listed[0]["downloaded"])

                class _FakeStream:
                    def __init__(self):
                        self.result = SimpleNamespace(
                            text="Szia vilag!",
                            tokens=["\u2581Szia", "\u2581vilag!"],
                            timestamps=[0.1, 0.5],
                            durations=[0.3, 0.4],
                        )

                    def accept_waveform(self, _sr, _samples):
                        pass

                class _FakeRecognizer:
                    def create_stream(self):
                        return _FakeStream()

                    def decode_stream(self, _stream):
                        pass

                with (
                    mock.patch.object(
                        parakeet,
                        "available_info",
                        return_value={"engine": "NVIDIA Parakeet TDT v3 (sherpa-onnx)", "version": "2.0.4", "cpu_count": 8},
                    ),
                    mock.patch.object(parakeet, "_create_recognizer", return_value=_FakeRecognizer()),
                    mock.patch.object(parakeet, "_segment_audio", return_value=[(2.0, [0.0] * 16000)]),
                ):
                    plugin = self.mod.WhisperPlugin(
                        audio_runner=lambda *_a, **_kw: b"\x00\x01" * 1600,
                        ffmpeg_prober=lambda _p: "ffmpeg version 7.1",
                        path_exists=lambda _p: True,
                        parakeet_engine=parakeet,
                    )
                    probe = plugin.test({"api_mode": "local_parakeet"}, {})
                    self.assertTrue(probe["ok"])
                    self.assertTrue(probe["model_downloaded"])
                    self.assertTrue(probe["vad_downloaded"])

                    out = plugin.transcribe(
                        {
                            "video_path": "/media/film.mkv",
                            "language": "hun",
                            "audio_languages": ["hun"],
                            "config": {"api_mode": "local_parakeet", "threads": 4},
                            "secrets": {},
                        },
                        ctx=None,
                    )
                    self.assertFalse(out["empty"])
                    decoded_srt = base64.b64decode(out["content_b64"])
                    self.assertIn(b"Szia vilag!", decoded_srt)
                    self.assertIn(b"00:00:02,100", decoded_srt)

                    # Reject unsupported non-European language
                    with self.assertRaises(self.mod.PluginError):
                        plugin.transcribe(
                            {
                                "video_path": "/media/anime.mkv",
                                "language": "jpn",
                                "audio_languages": ["jpn"],
                                "config": {"api_mode": "local_parakeet"},
                                "secrets": {},
                            },
                            ctx=None,
                        )

                    # Reject translate task
                    with self.assertRaises(self.mod.PluginError):
                        plugin.transcribe(
                            {
                                "video_path": "/media/film.mkv",
                                "language": "eng",
                                "audio_languages": ["hun"],
                                "config": {"api_mode": "local_parakeet"},
                                "secrets": {},
                            },
                            ctx=None,
                        )

                self.assertTrue(parakeet.delete_model("parakeet-tdt-0.6b-v3-int8")["deleted"])
                self.assertFalse(parakeet.model_downloaded("parakeet-tdt-0.6b-v3-int8")[0])
                self.assertTrue(parakeet.delete_model("silero-vad-onnx")["deleted"])
                self.assertFalse(parakeet.vad_downloaded())

    def test_options_discovers_live_models_and_prioritizes_whisper(self):
        fake = _FakeHttpClient(
            {
                "/v1/models": (
                    200,
                    json.dumps(
                        {
                            "data": [
                                {"id": "gpt-4o-mini"},
                                {"id": "Systran/faster-whisper-large-v3"},
                                {"id": "whisper-large-v3-turbo"},
                            ]
                        }
                    ).encode("utf-8"),
                    "application/json",
                )
            }
        )
        plugin = self.mod.WhisperPlugin(http_client_factory=fake.factory)
        models = plugin.options(
            "model",
            {"endpoint": "http://speaches:8000", "api_mode": "openai_compatible"},
            {"api_key": "sk-test"},
        )
        values = [m["value"] for m in models]
        self.assertEqual(values[0], "Systran/faster-whisper-large-v3")
        self.assertEqual(values[1], "whisper-large-v3-turbo")
        self.assertIn("gpt-4o-mini", values)
        self.assertIn("whisper-1", values)
        self.assertEqual(fake.api_keys[-1], "sk-test")
        recommended = [m["value"] for m in models if m.get("recommended")]
        self.assertEqual(recommended, ["whisper-1"])

    def test_options_flag_one_recommended_model_per_remote_mode(self):
        plugin = self.mod.WhisperPlugin(http_client_factory=_FakeHttpClient({}).factory)

        def recommended(config):
            return [m["value"] for m in plugin.options("model", config, {}) if m.get("recommended")]

        self.assertEqual(recommended({"api_mode": "managed_gpu", "gpu_service_id": ""}), [self.mod.DEFAULT_GPU_CUDA_MODEL])
        self.assertEqual(
            recommended({"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_vulkan"}),
            [self.mod.DEFAULT_GPU_VULKAN_MODEL],
        )
        self.assertEqual(recommended({"api_mode": "openai_compatible"}), ["whisper-1"])
        self.assertEqual(recommended({"api_mode": "whisper_asr"}), [])

    def test_connection_test_whisper_asr_reads_openapi_capabilities(self):
        openapi = {
            "info": {"title": "Whisper ASR Webservice", "version": "1.8.0"},
            "paths": {
                "/asr": {
                    "post": {
                        "parameters": [
                            {"name": "vad_filter"},
                            {"name": "word_timestamps"},
                            {"name": "initial_prompt"},
                        ]
                    }
                }
            },
        }
        fake = _FakeHttpClient(
            {
                "/status": (404, b"", "text/plain"),
                "/openapi.json": (200, json.dumps(openapi).encode("utf-8"), "application/json"),
            }
        )
        plugin = self.mod.WhisperPlugin(
            http_client_factory=fake.factory,
            ffmpeg_prober=lambda _p: "ffmpeg version 7.1",
        )
        res = plugin.test({"endpoint": "http://127.0.0.1:9000", "api_mode": "whisper_asr"}, {})
        self.assertTrue(res["ok"])
        self.assertEqual(res["server"], "Whisper ASR Webservice")
        self.assertEqual(res["version"], "1.8.0")
        self.assertTrue(res["ffmpeg_available"])
        self.assertEqual(res["capabilities"], ["vad_filter", "word_timestamps", "initial_prompt"])

    def test_transcribe_whisper_asr_passes_vad_prompt_model_and_video_file(self):
        fake = _FakeHttpClient()
        audio_calls = []

        def fake_audio(path, ffmpeg_path, **kwargs):
            audio_calls.append((path, ffmpeg_path, kwargs))
            return b"\x00\x01" * 160

        plugin = self.mod.WhisperPlugin(
            audio_runner=fake_audio,
            http_client_factory=fake.factory,
            path_exists=lambda _p: True,
        )
        result = plugin.transcribe(
            {
                "video_path": "/media/movie.mkv",
                "language": "hun",
                "audio_languages": ["hun"],
                "config": {
                    "api_mode": "whisper_asr",
                    "endpoint": "http://whisper:9000",
                    "model": "large-v3",
                    "vad_filter": True,
                    "word_timestamps": True,
                    "initial_prompt": "Character names: Kovács",
                    "pass_video_name": True,
                },
                "secrets": {"api_key": "secret-token"},
            },
            ctx=None,
        )
        self.assertFalse(result["empty"])
        self.assertIn(b"Hello world", base64.b64decode(result["content_b64"]))
        self.assertEqual(audio_calls[0][2]["output_format"], "pcm")
        method, url, query, _fields, files, _timeout, api_key = fake.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://whisper:9000/asr")
        self.assertEqual(query["language"], "hu")
        self.assertEqual(query["task"], "transcribe")
        self.assertEqual(query["vad_filter"], "true")
        self.assertEqual(query["word_timestamps"], "true")
        self.assertEqual(query["initial_prompt"], "Character names: Kovács")
        self.assertEqual(query["model"], "large-v3")
        self.assertEqual(query["video_file"], "/media/movie.mkv")
        self.assertEqual(files, ["audio_file"])
        self.assertEqual(api_key, "secret-token")

    def test_transcribe_openai_compatible_uses_v1_audio_transcriptions_and_flac(self):
        fake = _FakeHttpClient()
        audio_calls = []

        def fake_audio(path, ffmpeg_path, **kwargs):
            audio_calls.append((path, ffmpeg_path, kwargs))
            return b"fLaC\x00\x00"

        plugin = self.mod.WhisperPlugin(
            audio_runner=fake_audio,
            http_client_factory=fake.factory,
            path_exists=lambda _p: True,
        )
        result = plugin.transcribe(
            {
                "video_path": "/media/ep01.mkv",
                "language": "eng",
                "audio_languages": ["jpn"],
                "config": {
                    "api_mode": "openai_compatible",
                    "endpoint": "http://speaches:8000/v1",
                    "model": "Systran/faster-whisper-large-v3",
                    "audio_format": "flac",
                    "temperature": 0.2,
                    "initial_prompt": "Anime glossary",
                },
                "secrets": {"api_key": "sk-live"},
            },
            ctx=None,
        )
        self.assertFalse(result["empty"])
        self.assertEqual(result["task"], "translate")
        self.assertEqual(audio_calls[0][2]["output_format"], "flac")
        method, url, _query, fields, files, _timeout, api_key = fake.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "http://speaches:8000/v1/audio/translations")
        self.assertEqual(fields["model"], "Systran/faster-whisper-large-v3")
        self.assertEqual(fields["response_format"], "srt")
        self.assertEqual(fields["prompt"], "Anime glossary")
        self.assertEqual(fields["temperature"], "0.2")
        self.assertEqual(fields["vad_filter"], "true")
        self.assertEqual(files, ["file"])
        self.assertEqual(api_key, "sk-live")

    def test_parakeet_vad_front_property_and_streaming_cancellation(self):
        import tempfile
        from types import ModuleType, SimpleNamespace
        from unittest import mock

        class _SpeechSegment:
            def __init__(self, start: int, samples: list[float]):
                self.start = start
                self.samples = samples

        class _FakeVad:
            def __init__(self, _cfg, buffer_size_in_seconds=60):
                self._queue = []
                self._calls = 0

            def accept_waveform(self, chunk):
                self._calls += 1
                if self._calls == 2:
                    self._queue.append(_SpeechSegment(512, [0.1] * 512))

            def flush(self):
                self._queue.append(_SpeechSegment(1536, [0.2] * 512))

            def empty(self):
                return not self._queue

            @property
            def front(self):
                # Deliberately a non-callable property matching sherpa-onnx==2.0.4.
                return self._queue[0]

            def pop(self):
                self._queue.pop(0)

        fake_sherpa = ModuleType("sherpa_onnx")
        fake_sherpa.VadModelConfig = lambda: SimpleNamespace(
            silero_vad=SimpleNamespace(), sample_rate=16000
        )
        fake_sherpa.VoiceActivityDetector = _FakeVad

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            vad_file = models_dir / "vad" / self.mod.SILERO_VAD_ONNX_FILENAME
            vad_file.parent.mkdir(parents=True, exist_ok=True)
            vad_file.write_bytes(b"ONNX" + b"\x00" * 64)
            parakeet = self.mod.LocalParakeetEngine(models_dir=models_dir)

            with _patch_sys_modules({"sherpa_onnx": fake_sherpa}):
                gen = parakeet._segment_audio(
                    [0.0] * (512 * 3), sample_rate=16000, vad_filter=True, ctx=None
                )
                # Generator streams segments lazily instead of buffering all segments.
                first = next(gen)
                self.assertAlmostEqual(first[0], 512 / 16000.0)
                second = next(gen)
                self.assertAlmostEqual(second[0], 1536 / 16000.0)
                with self.assertRaises(StopIteration):
                    next(gen)

                # Cancellation inside the VAD loop raises CANCELLED immediately.
                cancelled_ctx = SimpleNamespace(is_cancelled=True)
                with self.assertRaises(self.mod.PluginError) as ctx_err:
                    list(
                        parakeet._segment_audio(
                            [0.0] * (512 * 3),
                            sample_rate=16000,
                            vad_filter=True,
                            ctx=cancelled_ctx,
                        )
                    )
                self.assertEqual(ctx_err.exception.code, self.mod.CANCELLED)

    def test_download_ssrf_redirects_content_length_and_ggml_magic(self):
        import hashlib
        import io
        import tempfile
        from unittest import mock

        # Reject insecure scheme and private/loopback/link-local literal IPs
        for bad_url in (
            "http://huggingface.co/model.bin",
            "https://127.0.0.1/model.bin",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.5/model.bin",
            "https://[::1]/model.bin",
            "https://user:pass@huggingface.co/model.bin",
        ):
            with self.assertRaises(self.mod.PluginError):
                self.mod._validate_download_url(bad_url)

        # Reject hostname resolving to private/loopback IP
        with mock.patch.object(
            self.mod.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("127.0.0.1", 443))],
        ):
            with self.assertRaises(self.mod.PluginError):
                self.mod._validate_download_url("https://internal.example/model.bin")

        # Redirect handler blocks HTTP downgrade, loopback redirect, and >5 hops
        handler = self.mod._SafeHttpsRedirectHandler()
        req = self.mod.urllib.request.Request("https://huggingface.co/start.bin")
        with self.assertRaises(self.mod.PluginError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "http://huggingface.co/downgrade.bin"
            )
        with self.assertRaises(self.mod.PluginError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "https://127.0.0.1/internal.bin"
            )
        req._bazarr_redirect_hops = self.mod.MAX_DOWNLOAD_REDIRECTS
        with mock.patch.object(
            self.mod.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            with self.assertRaises(self.mod.PluginError):
                handler.redirect_request(
                    req, None, 302, "Found", {}, "https://huggingface.co/hop6.bin"
                )

        class _FakeResp(io.BytesIO):
            def __init__(self, data: bytes, headers: dict[str, str], status: int = 200):
                super().__init__(data)
                self.headers = headers
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        class _FakeOpener:
            def __init__(self, resp):
                self._resp = resp

            def open(self, _req, timeout=300):
                return self._resp

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "ggml-test.bin"
            with mock.patch.object(
                self.mod.socket,
                "getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ):
                # Reject oversized Content-Length upfront
                oversized = _FakeResp(
                    b"lmgg\x00\x00",
                    {"Content-Length": str(self.mod.CUSTOM_MODEL_MAX_BYTES + 1)},
                )
                with mock.patch.object(
                    self.mod.urllib.request, "build_opener", return_value=_FakeOpener(oversized)
                ):
                    with self.assertRaises(self.mod.PluginError) as err:
                        self.mod._download_file_verified(
                            "https://huggingface.co/big.bin", dest, validate_ggml_magic=True
                        )
                    self.assertEqual(err.exception.code, self.mod.INVALID_CONFIG)
                    self.assertFalse(dest.exists())

                # Reject non-GGML body (e.g. HTML error page)
                html_resp = _FakeResp(b"<html>502 Bad Gateway</html>", {"Content-Length": "28"})
                with mock.patch.object(
                    self.mod.urllib.request, "build_opener", return_value=_FakeOpener(html_resp)
                ):
                    with self.assertRaises(self.mod.PluginError):
                        self.mod._download_file_verified(
                            "https://huggingface.co/bad.bin", dest, validate_ggml_magic=True
                        )
                    self.assertFalse(dest.exists())

                # Accept valid GGML magic + matching SHA-256
                payload = b"lmgg" + b"\x02" * 64
                good_sha = hashlib.sha256(payload).hexdigest()
                good_resp = _FakeResp(payload, {"Content-Length": str(len(payload))})
                with mock.patch.object(
                    self.mod.urllib.request, "build_opener", return_value=_FakeOpener(good_resp)
                ):
                    written = self.mod._download_file_verified(
                        "https://huggingface.co/good.bin",
                        dest,
                        expected_sha256=good_sha,
                        validate_ggml_magic=True,
                    )
                    self.assertEqual(written, len(payload))
                    self.assertEqual(dest.read_bytes(), payload)

    def test_custom_model_path_and_symlink_hardening(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models_dir = root / "models"
            models_dir.mkdir()
            valid_bin = root / "valid.bin"
            valid_bin.write_bytes(b"lmgg" + b"\x00" * 32)
            valid_gguf = root / "valid.gguf"
            valid_gguf.write_bytes(b"GGUF" + b"\x00" * 32)
            fake_bin = root / "not-ggml.bin"
            fake_bin.write_bytes(b"HTML" + b"\x00" * 32)
            secret_txt = root / "secret.txt"
            secret_txt.write_text("top-secret", encoding="utf-8")
            symlink_bin = root / "link.bin"
            symlink_bin.symlink_to(valid_bin)

            # Valid .bin and .gguf pass
            self.assertEqual(self.mod._validate_custom_model_file(str(valid_bin)), valid_bin)
            self.assertEqual(self.mod._validate_custom_model_file(str(valid_gguf)), valid_gguf)

            # Missing file, secret .txt, non-GGML .bin, and symlink all produce the exact same uniform error
            errors = []
            for bad in (root / "missing.bin", secret_txt, fake_bin, symlink_bin):
                with self.assertRaises(self.mod.PluginError) as ctx_err:
                    self.mod._validate_custom_model_file(str(bad))
                errors.append(str(ctx_err.exception))
            self.assertEqual(len(set(errors)), 1)

            # Managed paths reject symlinks in LocalWhisperEngine and LocalParakeetEngine
            outside = root / "outside.bin"
            outside.write_bytes(b"lmgg" + b"\x00" * 32)
            managed_link = models_dir / "ggml-base.bin"
            managed_link.symlink_to(outside)
            engine = self.mod.LocalWhisperEngine(models_dir=models_dir)
            with self.assertRaises(self.mod.PluginError):
                engine.delete_model("base")
            self.assertTrue(outside.exists())
            self.assertFalse(any(m["value"] == "base" for m in engine.list_models()))

            # test() does not leak file existence/size for non-GGML paths
            with mock.patch.object(
                engine,
                "available_info",
                return_value={"engine": "whisper.cpp (pywhispercpp)", "version": "1.5.1", "cpu_count": 4},
            ):
                plugin = self.mod.WhisperPlugin(
                    ffmpeg_prober=lambda _p: "ffmpeg version 7.1",
                    local_engine=engine,
                )
                with self.assertRaises(self.mod.PluginError) as err_existing:
                    plugin.test({"api_mode": "local", "custom_model_path": str(secret_txt)}, {})
                with self.assertRaises(self.mod.PluginError) as err_missing:
                    plugin.test({"api_mode": "local", "custom_model_path": str(root / "nope.txt")}, {})
                self.assertEqual(str(err_existing.exception), str(err_missing.exception))

    def test_beam_size_wiring_print_progress_and_engine_reuse(self):
        import tempfile
        from types import ModuleType, SimpleNamespace
        from unittest import mock

        model_inits = []
        transcribe_calls = []

        class _SpyModel:
            def __init__(self, model_arg, **kwargs):
                model_inits.append((model_arg, kwargs))

            def auto_detect_language(self, _audio, n_threads=1):
                return (("en", 0.99), None)

            def transcribe(self, _audio, **kwargs):
                transcribe_calls.append(kwargs)
                return [SimpleNamespace(t0=0, t1=100, text="Beam test")]

        fake_pw = ModuleType("pywhispercpp")
        fake_pw_model = ModuleType("pywhispercpp.model")
        fake_pw_model.Model = _SpyModel
        fake_pw.model = fake_pw_model

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            (models_dir / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"lmgg" + b"\x00" * 128)

            with _patch_sys_modules(
                {"pywhispercpp": fake_pw, "pywhispercpp.model": fake_pw_model},
            ):
                engine = self.mod.LocalWhisperEngine(models_dir=models_dir)
                plugin = self.mod.WhisperPlugin(
                    audio_runner=lambda *_a, **_kw: b"\x00\x01" * 160,
                    path_exists=lambda _p: True,
                    local_engine=engine,
                )
                # Empty audio_languages triggers detect_language() + transcribe()
                out = plugin.transcribe(
                    {
                        "video_path": "/media/clip.mkv",
                        "language": "eng",
                        "audio_languages": [],
                        "config": {
                            "api_mode": "local",
                            "model": "large-v3-turbo-q5_0",
                            "beam_size": 5,
                            "vad_filter": False,
                        },
                        "secrets": {},
                    },
                    ctx=None,
                )
                self.assertFalse(out["empty"])
                # Model loaded only ONCE across detect_language + transcribe
                self.assertEqual(len(model_inits), 1)
                self.assertEqual(model_inits[0][1]["params_sampling_strategy"], 1)
                self.assertEqual(
                    model_inits[0][1]["beam_search"], {"beam_size": 5, "patience": -1.0}
                )
                self.assertFalse(model_inits[0][1]["print_progress"])
                self.assertFalse(transcribe_calls[0]["print_progress"])
                self.assertEqual(
                    transcribe_calls[0]["beam_search"], {"beam_size": 5, "patience": -1.0}
                )

                # beam_size=1 selects greedy decoding (params_sampling_strategy=0)
                engine.transcribe(
                    b"\x00\x01" * 160,
                    model_name="large-v3-turbo-q5_0",
                    language_alpha2="en",
                    translate=False,
                    threads=2,
                    beam_size=1,
                    initial_prompt="",
                    temperature=None,
                    word_timestamps=False,
                    vad_filter=False,
                )
                self.assertEqual(len(model_inits), 2)
                self.assertEqual(model_inits[1][1]["params_sampling_strategy"], 0)
                self.assertNotIn("beam_search", model_inits[1][1])

                # WhisperPlugin lazily caches its default LocalWhisperEngine instance
                default_plugin = self.mod.WhisperPlugin()
                self.assertIs(default_plugin._local(), default_plugin._local())

    def test_builtin_ggml_downloads_use_verified_pinned_sha256(self):
        import tempfile
        from unittest import mock

        for entry in self.mod.LOCAL_GGML_MODELS:
            sha = entry.get("sha256", "")
            self.assertEqual(len(sha), 64)
            self.assertTrue(all(ch in "0123456789abcdef" for ch in sha))

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            engine = self.mod.LocalWhisperEngine(models_dir=models_dir)
            recorded = []

            def fake_dl(url, dest, *, expected_sha256=None, validate_ggml_magic=False, **_kw):
                recorded.append((url, dest, expected_sha256, validate_ggml_magic))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"lmgg" + b"\x00" * 64)
                return dest.stat().st_size

            with mock.patch.object(self.mod, "_download_file_verified", side_effect=fake_dl):
                res = engine.download_model("large-v3-turbo-q5_0")
            self.assertTrue(res["downloaded"])
            self.assertEqual(len(recorded), 1)
            url, _dest, sha, check_magic = recorded[0]
            self.assertEqual(
                url,
                "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin",
            )
            self.assertEqual(sha, self.mod.LOCAL_GGML_MODEL_SHA256["large-v3-turbo-q5_0"])
            self.assertTrue(check_magic)

    def test_extract_audio_cancellation_and_ffprobe_error_wrapping(self):
        import subprocess
        from types import SimpleNamespace
        from unittest import mock

        # _audio_stream_index wraps FileNotFoundError, TimeoutExpired, and OSError
        for exc in (
            FileNotFoundError("no ffprobe"),
            subprocess.TimeoutExpired(["ffprobe"], 5),
            OSError("exec failed"),
        ):
            with mock.patch.object(self.mod.subprocess, "run", side_effect=exc):
                with self.assertRaises(self.mod.PluginError) as ctx_err:
                    self.mod._audio_stream_index("/media/a.mkv", "ffmpeg", "eng", 5)
                self.assertEqual(ctx_err.exception.code, self.mod.DEPENDENCY_UNAVAILABLE)

        # extract_audio cancels a running subprocess when ctx.is_cancelled flips True
        class _FlippingCtx:
            def __init__(self):
                self._checks = 0

            @property
            def is_cancelled(self):
                self._checks += 1
                return self._checks >= 3

        with mock.patch.object(
            self.mod.subprocess,
            "Popen",
            return_value=subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ),
        ) as popen_mock:
            with self.assertRaises(self.mod.PluginError) as cancel_err:
                self.mod.extract_audio(
                    "/media/long.mkv",
                    "ffmpeg",
                    timeout_seconds=10,
                    ctx=_FlippingCtx(),
                )
            self.assertEqual(cancel_err.exception.code, self.mod.CANCELLED)
            self.assertIsNotNone(popen_mock.return_value.poll())

    def test_medium_and_low_edge_cases(self):
        import tempfile
        from unittest import mock

        # _safe_custom_stem collapses embedded '..' and list_models filters invalid stems
        stem = self.mod._safe_custom_stem("v1..2")
        self.assertEqual(stem, "v1.2")
        self.assertTrue(self.mod._is_valid_custom_model_id(f"custom/{stem}"))
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            custom_dir = models_dir / "custom"
            custom_dir.mkdir(parents=True)
            (custom_dir / "v1..bad.bin").write_bytes(b"lmgg" + b"\x00" * 64)
            (custom_dir / "good-model.bin").write_bytes(b"lmgg" + b"\x00" * 64)
            listed = self.mod.LocalWhisperEngine(models_dir=models_dir).list_models()
            listed_ids = {m["value"] for m in listed}
            self.assertIn("custom/good-model", listed_ids)
            self.assertNotIn("custom/v1..bad", listed_ids)

        # _wrap_subtitle_text single >42-char word has no trailing newline
        long_word = "supercalifragilisticexpialidocious1234567890"
        self.assertEqual(self.mod._wrap_subtitle_text(long_word), long_word)

        # Parakeet fallback token duration is capped so pauses split, and cues never overlap
        cues = self.mod._parakeet_tokens_to_cues(
            ["\u2581Hello", "\u2581later"],
            [0.10, 2.00],
            [],
            offset_sec=0.0,
            fallback_text="Hello later",
            fallback_duration=3.0,
        )
        self.assertEqual(len(cues), 2)
        self.assertLessEqual(cues[0][1], cues[1][0])

        srt_no_overlap = self.mod._cues_to_srt([(0.0, 0.05, "Hi"), (0.15, 0.50, "There")]).decode("utf-8")
        self.assertIn("00:00:00,000 --> 00:00:00,150", srt_no_overlap)

        # plan_transcription does not mislabel source-language transcription as target_language
        plan = self.mod.plan_transcription(["jpn"], "hun")
        self.assertEqual(plan["task"], "transcribe")
        self.assertEqual(plan["input_language"], "jpn")
        self.assertEqual(plan["output_language"], "jpn")

        # ISO 639-1 'jv' and 'nb' mappings
        self.assertEqual(self.mod.WHISPER_ALPHA3["jv"], "jav")
        self.assertEqual(self.mod.WHISPER_ALPHA3["nb"], "nob")
        self.assertEqual(self.mod.normalize_language("jv"), "jav")
        self.assertEqual(self.mod.normalize_language("nb"), "nob")

        # Parakeet rejects non-European input_language even if target_language is European
        parakeet_plugin = self.mod.WhisperPlugin(
            audio_runner=lambda *_a, **_kw: b"\x00\x01" * 160,
            path_exists=lambda _p: True,
        )
        with self.assertRaises(self.mod.PluginError) as pk_err:
            parakeet_plugin.transcribe(
                {
                    "video_path": "/media/anime.mkv",
                    "language": "hun",
                    "audio_languages": ["jpn"],
                    "config": {"api_mode": "local_parakeet"},
                    "secrets": {},
                },
                ctx=None,
            )
        self.assertEqual(pk_err.exception.code, self.mod.INVALID_CONFIG)

        # download_model / delete_model dispatch by model ID family before api_mode
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            (models_dir / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"lmgg" + b"\x00" * 64)
            local_eng = self.mod.LocalWhisperEngine(models_dir=models_dir)
            pk_eng = self.mod.LocalParakeetEngine(models_dir=models_dir)
            plugin = self.mod.WhisperPlugin(local_engine=local_eng, parakeet_engine=pk_eng)
            res = plugin.delete_model("large-v3-turbo-q5_0", {"api_mode": "local_parakeet"})
            self.assertTrue(res["deleted"])
            self.assertFalse((models_dir / "ggml-large-v3-turbo-q5_0.bin").exists())

        # vad_filter defaults True across external modes and whisper_asr sends explicit vad_filter=false
        ext_cfg = self.mod.normalize_config(
            {"api_mode": "whisper_asr", "endpoint": "http://whisper:9000"}
        )
        self.assertTrue(ext_cfg["vad_filter"])
        fake_asr = _FakeHttpClient()
        asr_plugin = self.mod.WhisperPlugin(
            audio_runner=lambda *_a, **_kw: b"\x00\x01" * 160,
            http_client_factory=fake_asr.factory,
            path_exists=lambda _p: True,
        )
        asr_plugin.transcribe(
            {
                "video_path": "/media/movie.mkv",
                "language": "eng",
                "audio_languages": ["eng"],
                "config": {
                    "api_mode": "whisper_asr",
                    "endpoint": "http://whisper:9000",
                    "vad_filter": False,
                },
                "secrets": {},
            },
            ctx=None,
        )
        self.assertEqual(fake_asr.calls[-1][2]["vad_filter"], "false")

        # whisper_asr test(): 401 -> AUTH_REQUIRED, all-404 -> DEPENDENCY_UNAVAILABLE, no double-timeout, missing ffmpeg -> ok=False
        fake_401 = _FakeHttpClient({"/status": (401, b"Unauthorized", "text/plain")})
        with self.assertRaises(self.mod.PluginError) as err_401:
            self.mod.WhisperPlugin(
                http_client_factory=fake_401.factory,
                ffmpeg_prober=lambda _p: "ffmpeg 7.1",
            ).test({"api_mode": "whisper_asr", "endpoint": "http://whisper:9000"}, {})
        self.assertEqual(err_401.exception.code, self.mod.AUTH_REQUIRED)

        fake_404 = _FakeHttpClient(
            {
                "/status": (404, b"", "text/plain"),
                "/openapi.json": (404, b"", "text/plain"),
                "/docs": (404, b"", "text/plain"),
            }
        )
        with self.assertRaises(self.mod.PluginError) as err_404:
            self.mod.WhisperPlugin(
                http_client_factory=fake_404.factory,
                ffmpeg_prober=lambda _p: "ffmpeg 7.1",
            ).test({"api_mode": "whisper_asr", "endpoint": "http://whisper:9000"}, {})
        self.assertEqual(err_404.exception.code, self.mod.DEPENDENCY_UNAVAILABLE)

        # /openapi.json timeout does NOT proceed to /docs (no double timeout)
        timeout_urls = []

        def timeout_factory(_base_url, api_key=None):
            class _TimeoutClient:
                def get(self, url, timeout):
                    timeout_urls.append(url)
                    if url.endswith("/status"):
                        return (404, b"", "text/plain")
                    raise TimeoutError("timed out")

            return _TimeoutClient()

        with self.assertRaises(self.mod.PluginError) as err_to:
            self.mod.WhisperPlugin(
                http_client_factory=timeout_factory,
                ffmpeg_prober=lambda _p: "ffmpeg 7.1",
            ).test({"api_mode": "whisper_asr", "endpoint": "http://whisper:9000"}, {})
        self.assertEqual(err_to.exception.code, self.mod.DEPENDENCY_UNAVAILABLE)
        self.assertEqual(len(timeout_urls), 2)

        # Missing ffmpeg reports ok: False in external modes
        fake_ok_asr = _FakeHttpClient({"/status": (200, b"ready", "text/plain")})
        res_no_ffmpeg = self.mod.WhisperPlugin(
            http_client_factory=fake_ok_asr.factory,
            ffmpeg_prober=lambda _p: None,
        ).test({"api_mode": "whisper_asr", "endpoint": "http://whisper:9000"}, {})
        self.assertFalse(res_no_ffmpeg["ok"])
        self.assertFalse(res_no_ffmpeg["ffmpeg_available"])

        fake_ok_oai = _FakeHttpClient(
            {"/v1/models": (200, json.dumps({"data": []}).encode("utf-8"), "application/json")}
        )
        res_oai_no_ffmpeg = self.mod.WhisperPlugin(
            http_client_factory=fake_ok_oai.factory,
            ffmpeg_prober=lambda _p: None,
        ).test({"api_mode": "openai_compatible", "endpoint": "http://speaches:8000"}, {})
        self.assertFalse(res_oai_no_ffmpeg["ok"])
        self.assertFalse(res_oai_no_ffmpeg["ffmpeg_available"])

    def test_explicit_task_override_recomputes_output_language(self):
        import tempfile

        fake = _FakeHttpClient(
            {
                "/asr": (
                    b"1\n00:00:00,000 --> 00:00:01,000\nBonjour\n",
                    "text/plain",
                )
            }
        )
        plugin = self.mod.WhisperPlugin(
            http_client_factory=fake.factory,
            audio_runner=lambda *a, **kw: b"audio-bytes",
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "film.mkv"
            video.write_bytes(b"fake-video")
            # Request English subtitles from French audio, but explicitly override task=transcribe:
            # output_language must reflect the transcribed French audio, not 'eng'.
            res_transcribe = plugin.transcribe(
                {
                    "video_path": str(video),
                    "language": "eng",
                    "audio_languages": ["fra"],
                    "task": "transcribe",
                    "config": {
                        "api_mode": "whisper_asr",
                        "endpoint": "http://whisper:9000",
                    },
                    "secrets": {},
                },
                ctx=None,
            )
            self.assertEqual(res_transcribe["task"], "transcribe")
            self.assertEqual(res_transcribe["output_language"], "fra")

            # Reverse: request French from French audio, override task=translate -> output is 'eng'.
            res_translate = plugin.transcribe(
                {
                    "video_path": str(video),
                    "language": "fra",
                    "audio_languages": ["fra"],
                    "task": "translate",
                    "config": {
                        "api_mode": "whisper_asr",
                        "endpoint": "http://whisper:9000",
                    },
                    "secrets": {},
                },
                ctx=None,
            )
            self.assertEqual(res_translate["task"], "translate")
            self.assertEqual(res_translate["output_language"], "eng")

    def test_groq_requests_verbose_json_and_converts_segments_to_srt(self):
        import tempfile

        groq_payload = json.dumps(
            {
                "task": "transcribe",
                "language": "english",
                "duration": 4.2,
                "text": "Hello world. Second line.",
                "segments": [
                    {"id": 0, "start": 0.25, "end": 1.75, "text": " Hello world."},
                    {"id": 1, "start": 2.0, "end": 3.5, "text": " Second line."},
                ],
            }
        ).encode("utf-8")
        fake = _FakeHttpClient(
            {"/audio/transcriptions": (groq_payload, "application/json")}
        )
        plugin = self.mod.WhisperPlugin(
            http_client_factory=fake.factory,
            audio_runner=lambda *a, **kw: b"audio-bytes",
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "film.mkv"
            video.write_bytes(b"fake-video")
            res = plugin.transcribe(
                {
                    "video_path": str(video),
                    "language": "eng",
                    "audio_languages": ["eng"],
                    "config": {
                        "api_mode": "openai_compatible",
                        "endpoint": "https://api.groq.com/openai/v1",
                        "model": "whisper-large-v3-turbo",
                    },
                    "secrets": {"api_key": "gsk_test"},
                },
                ctx=None,
            )
            self.assertFalse(res["empty"])
            self.assertEqual(res["format"], "srt")
            srt = base64.b64decode(res["content_b64"]).decode("utf-8")
            self.assertIn("00:00:00,250 --> 00:00:01,750", srt)
            self.assertIn("Hello world.", srt)
            self.assertIn("00:00:02,000 --> 00:00:03,500", srt)
            self.assertIn("Second line.", srt)
            post_calls = [c for c in fake.calls if c[0] == "POST"]
            self.assertEqual(len(post_calls), 1)
            fields = post_calls[0][3]
            self.assertEqual(fields["response_format"], "verbose_json")
            self.assertNotIn("vad_filter", fields)

    def test_gpu_service_manifests_extend_whisper_plugin(self):
        for plugin_id in ("whisper_gpu_cuda", "whisper_gpu_vulkan"):
            manifest = json.loads(
                (PLUGIN_DIR.parent / plugin_id / "plugin.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                manifest.get("extends"),
                {"id": "whisper", "capability": "whisper.transcriber.v1"},
            )

    def test_managed_gpu_normalize_allows_empty_endpoint_and_defaults_model(self):
        cfg_cuda = self.mod.normalize_config(
            {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_cuda"}
        )
        self.assertEqual(cfg_cuda["api_mode"], "managed_gpu")
        self.assertEqual(cfg_cuda["endpoint"], "")
        self.assertEqual(cfg_cuda["model"], self.mod.DEFAULT_GPU_CUDA_MODEL)

        cfg_vulkan = self.mod.normalize_config(
            {"api_mode": "managed_gpu", "gpu_service_id": "whisper_gpu_vulkan"}
        )
        self.assertEqual(cfg_vulkan["model"], self.mod.DEFAULT_GPU_VULKAN_MODEL)

    def test_managed_gpu_test_and_options_use_leased_endpoint(self):
        models_body = json.dumps(
            {
                "data": [
                    {"id": "deepdml/faster-whisper-large-v3-turbo-ct2"},
                    {"id": "custom/gpu-model"},
                ]
            }
        ).encode("utf-8")
        fake = _FakeHttpClient(
            {
                "/health": (200, b"OK", "text/plain"),
                "/v1/models": (200, models_body, "application/json"),
            }
        )
        plugin = self.mod.WhisperPlugin(
            http_client_factory=fake.factory,
            ffmpeg_prober=lambda _p: "ffmpeg 7.1",
        )
        res = plugin.test(
            {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_cuda",
                "endpoint": "http://127.0.0.1:41234/lease-tok",
            },
            {},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["api_mode"], "managed_gpu")
        self.assertEqual(res["server"], "Managed GPU Container (whisper_gpu_cuda)")
        self.assertEqual(res["models_count"], 2)

        opts = plugin.options(
            "model",
            {
                "api_mode": "managed_gpu",
                "gpu_service_id": "whisper_gpu_vulkan",
                "endpoint": "http://127.0.0.1:41234/lease-tok",
            },
            {},
        )
        values = [o["value"] for o in opts]
        self.assertIn("custom/gpu-model", values)
        self.assertIn(self.mod.DEFAULT_GPU_VULKAN_MODEL, values)

    def test_managed_gpu_transcribe_rejects_parakeet_translate_and_non_srt(self):
        import tempfile

        fake_bad = _FakeHttpClient(
            {"/audio/transcriptions": (b"<html><body>502 Bad Gateway</body></html>", "text/html")}
        )
        plugin = self.mod.WhisperPlugin(
            http_client_factory=fake_bad.factory,
            audio_runner=lambda *a, **kw: b"audio-bytes",
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mkv"
            video.write_bytes(b"fake")
            with self.assertRaises(self.mod.PluginError) as ctx_err:
                plugin.transcribe(
                    {
                        "video_path": str(video),
                        "language": "eng",
                        "audio_languages": ["jpn"],
                        "task": "translate",
                        "config": {
                            "api_mode": "managed_gpu",
                            "gpu_service_id": "whisper_gpu_vulkan",
                            "endpoint": "http://127.0.0.1:41234/tok",
                            "model": "handy-computer/parakeet-tdt-0.6b-v3",
                        },
                        "secrets": {},
                    },
                    ctx=None,
                )
            self.assertEqual(ctx_err.exception.code, self.mod.INVALID_CONFIG)

            with self.assertRaises(self.mod.PluginError) as srt_err:
                plugin.transcribe(
                    {
                        "video_path": str(video),
                        "language": "eng",
                        "audio_languages": ["eng"],
                        "config": {
                            "api_mode": "managed_gpu",
                            "gpu_service_id": "whisper_gpu_cuda",
                            "endpoint": "http://127.0.0.1:41234/tok",
                        },
                        "secrets": {},
                    },
                    ctx=None,
                )
            self.assertEqual(srt_err.exception.code, self.mod.DEPENDENCY_UNAVAILABLE)

    def test_managed_gpu_auto_downloads_missing_model_on_404_and_retries(self):
        import tempfile

        state = {"attempts": 0}
        calls = []

        class _RetryClient:
            def post_empty(self, url, *, timeout=30, ctx=None):
                del timeout, ctx
                calls.append(("POST_EMPTY", url))
                return (200, b"{}", "application/json")

            def post_multipart(
                self, url, *, query=None, fields=None, files=None, timeout=30, ctx=None
            ):
                del query, fields, files, timeout, ctx
                state["attempts"] += 1
                calls.append(("POST", url))
                if state["attempts"] == 1:
                    raise self.mod_err(
                        self.mod_internal,
                        "Whisper server returned HTTP 404: Model not installed locally. Run POST /v1/models/...",
                    )
                return (b"1\n00:00:00,000 --> 00:00:01,500\nReady\n", "text/plain")

        _RetryClient.mod_err = self.mod.PluginError
        _RetryClient.mod_internal = self.mod.INTERNAL
        plugin = self.mod.WhisperPlugin(
            http_client_factory=lambda _base, api_key=None: _RetryClient(),
            audio_runner=lambda *a, **kw: b"audio-bytes",
        )
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mkv"
            video.write_bytes(b"fake")
            res = plugin.transcribe(
                {
                    "video_path": str(video),
                    "language": "eng",
                    "audio_languages": ["eng"],
                    "config": {
                        "api_mode": "managed_gpu",
                        "gpu_service_id": "whisper_gpu_cuda",
                        "endpoint": "http://127.0.0.1:41234/tok",
                        "model": "Systran/faster-whisper-large-v3",
                    },
                    "secrets": {},
                },
                ctx=None,
            )
            self.assertFalse(res["empty"])
            self.assertEqual(state["attempts"], 2)
            self.assertEqual(
                calls[1],
                (
                    "POST_EMPTY",
                    "http://127.0.0.1:41234/tok/v1/models/Systran/faster-whisper-large-v3",
                ),
            )

    def test_http_client_cancels_stalled_response_body_promptly(self):
        import socket
        import threading
        import time

        ready = threading.Event()
        release = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def _serve():
            ready.set()
            conn, _ = srv.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5000\r\n\r\n1\n"
                )
                release.wait(timeout=5.0)
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        ready.wait(timeout=2.0)

        class _Ctx:
            cancelled = False

        ctx = _Ctx()
        threading.Timer(0.15, lambda: setattr(ctx, "cancelled", True)).start()
        client = self.mod.WhisperHttpClient(f"http://127.0.0.1:{port}")
        started = time.monotonic()
        try:
            with self.assertRaises(self.mod.PluginError) as err:
                client.get(f"http://127.0.0.1:{port}/v1/models", timeout=5, ctx=ctx)
            self.assertEqual(err.exception.code, self.mod.CANCELLED)
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_http_client_does_not_treat_sdk_asyncio_event_cancelled_as_truthy(self):
        import asyncio
        import socket
        import threading

        ready = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def _serve():
            ready.set()
            conn, _ = srv.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n\r\n{\"data\":[]}"
                )
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        ready.wait(timeout=2.0)

        class _SdkLikeCtx:
            def __init__(self):
                self.cancelled = asyncio.Event()
                self.is_cancelled = False

        ctx = _SdkLikeCtx()
        client = self.mod.WhisperHttpClient(f"http://127.0.0.1:{port}")
        try:
            status, body, _ = client.get(
                f"http://127.0.0.1:{port}/v1/models", timeout=5, ctx=ctx
            )
            self.assertEqual(status, 200)
            self.assertEqual(body, b'{"data":[]}')
        finally:
            t.join(timeout=2.0)

    def test_parakeet_files_pin_immutable_revision_and_valid_sha256(self):
        import re

        rev = self.mod.PARAKEET_MODEL_REVISION
        self.assertRegex(rev, r"^[0-9a-f]{40}$")
        spec = self.mod.PARAKEET_MODELS[self.mod.DEFAULT_LOCAL_PARAKEET_MODEL]
        by_name = {fname: (url, digest) for fname, url, digest in spec["files"]}
        self.assertEqual(
            set(by_name),
            {"encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"},
        )
        for fname, (url, digest) in by_name.items():
            self.assertNotIn("/resolve/main/", url)
            self.assertIn(f"/resolve/{rev}/{fname}", url)
            self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{64}", digest))
        self.assertEqual(
            by_name["encoder.int8.onnx"][1],
            "269c3819b33395c9a85b68afa6378d76cb52ccb2f38cb9e657285c23e0a1ebe8",
        )

    def test_extract_audio_streams_ffmpeg_stderr_progress(self):
        import io
        from unittest import mock

        stderr_lines = (
            b"Input #0, matroska, from '/media/ep.mkv':\n"
            b"  Duration: 00:01:40.00, start: 0.000000, bitrate: 1500 kb/s\n"
            b"size= 640kB time=00:00:25.00 bitrate= 256.0kbits/s\r"
            b"size= 1280kB time=00:00:50.00 bitrate= 256.0kbits/s\r"
            b"size= 2560kB time=00:01:40.00 bitrate= 256.0kbits/s\r"
        )

        class _ChunkPipe:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def read1(self, _size=-1):
                return self._chunks.pop(0) if self._chunks else b""

            def read(self, _size=-1):
                return self.read1()

            def close(self):
                pass

        class _FakeProc:
            returncode = 0

            def __init__(self):
                self.stdout = io.BytesIO(b"\x00\x01" * 1600)
                self.stderr = _ChunkPipe(
                    [
                        stderr_lines[:110],
                        stderr_lines[110:170],
                        stderr_lines[170:],
                    ]
                )

            def poll(self):
                return 0

            def wait(self, timeout=None):
                del timeout
                return 0

        seen = []
        with mock.patch("subprocess.Popen", return_value=_FakeProc()):
            data = self.mod.extract_audio(
                "/media/ep.mkv",
                "ffmpeg",
                output_format="flac",
                on_progress=lambda elapsed, dur: seen.append((elapsed, dur)),
            )
        self.assertGreater(len(data), 0)
        self.assertTrue(seen)
        self.assertTrue(any(dur == 100.0 for _, dur in seen))
        self.assertEqual(seen[-1], (100.0, 100.0))

    def test_local_whisper_streams_vad_and_segment_timestamp_progress(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        class _RecordingCtx:
            is_cancelled = False

            def __init__(self):
                self.events = []
                self.heartbeats = 0

            def progress(self, done, total, message=""):
                self.events.append((done, total, message))

            def heartbeat(self):
                self.heartbeats += 1

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            models_dir.mkdir()
            (models_dir / "ggml-large-v3-turbo-q5_0.bin").write_bytes(b"lmgg" + b"\x00" * 128)
            vad_dir = models_dir / "vad"
            vad_dir.mkdir()
            (vad_dir / self.mod.SILERO_VAD_FILENAME).write_bytes(b"lmgg" + b"\x00" * 128)

            engine = self.mod.LocalWhisperEngine(models_dir=models_dir)

            class _FakeModel:
                def transcribe(self, _audio, **kwargs):
                    cb = kwargs.get("new_segment_callback")
                    self.assert_cb = cb
                    segs = [
                        SimpleNamespace(t0=0, t1=250, text="First line"),
                        SimpleNamespace(t0=250, t1=750, text="Second line"),
                        SimpleNamespace(t0=750, t1=1000, text="Third line"),
                    ]
                    if cb:
                        for seg in segs:
                            cb(seg)
                    return segs

            def _fake_audio(_path, _ffmpeg, *, on_progress=None, **_kw):
                if on_progress:
                    on_progress(5.0, 10.0)
                    on_progress(10.0, 10.0)
                return b"\x00\x01" * (16000 * 10)  # 10s of 16kHz s16le PCM

            ctx = _RecordingCtx()
            with mock.patch.object(engine, "_load_model", return_value=_FakeModel()):
                plugin = self.mod.WhisperPlugin(
                    audio_runner=_fake_audio,
                    path_exists=lambda _p: True,
                    local_engine=engine,
                )
                out = plugin.transcribe(
                    {
                        "video_path": "/media/clip.mkv",
                        "language": "eng",
                        "audio_languages": ["eng"],
                        "config": {"api_mode": "local", "vad_filter": True},
                        "secrets": {},
                    },
                    ctx=ctx,
                )

            self.assertFalse(out["empty"])
            messages = [msg for _, _, msg in ctx.events]
            self.assertTrue(any("Extracting audio with ffmpeg (50%)" in m for m in messages))
            self.assertTrue(any("Running Silero VAD speech segmentation" in m for m in messages))
            self.assertTrue(any("Transcribing segment 1 (" in m and "25%" in m for m in messages))
            self.assertTrue(any("Transcribing segment 2 (" in m and "75%" in m for m in messages))
            self.assertTrue(any("Transcribing segment 3 (" in m and "100%" in m for m in messages))
            self.assertTrue(any("Formatting SRT subtitles" in m for m in messages))
            self.assertEqual(ctx.events[-1][0], ctx.events[-1][1])
            self.assertEqual(ctx.events[-1][2], "Transcription complete")
            dones = [done for done, _, _ in ctx.events]
            self.assertEqual(dones, sorted(dones))

    def test_local_parakeet_streams_vad_and_chunk_segment_progress(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        class _RecordingCtx:
            is_cancelled = False

            def __init__(self):
                self.events = []

            def progress(self, done, total, message=""):
                self.events.append((done, total, message))

        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            vad_dir = models_dir / "vad"
            vad_dir.mkdir(parents=True)
            (vad_dir / self.mod.SILERO_VAD_ONNX_FILENAME).write_bytes(b"onnx-vad")

            parakeet = self.mod.LocalParakeetEngine(models_dir=models_dir)

            class _FakeStream:
                def __init__(self, idx):
                    self.result = SimpleNamespace(
                        text=f"Line {idx}",
                        tokens=[f"\u2581Line{idx}"],
                        timestamps=[0.1],
                        durations=[0.4],
                    )

                def accept_waveform(self, _sr, _samples):
                    pass

            class _FakeRecognizer:
                def __init__(self):
                    self.counter = 0

                def create_stream(self):
                    self.counter += 1
                    return _FakeStream(self.counter)

                def decode_stream(self, _stream):
                    pass

            class _FakeVad:
                def __init__(self, _cfg, buffer_size_in_seconds=60):
                    del buffer_size_in_seconds
                    self._emitted = []
                    self._count = 0

                def accept_waveform(self, _chunk):
                    self._count += 1
                    if self._count in (64, 128):
                        self._emitted.append(
                            SimpleNamespace(start=self._count * 512, samples=[0.0] * 1600)
                        )

                def flush(self):
                    self._emitted.append(SimpleNamespace(start=200 * 512, samples=[0.0] * 1600))

                def empty(self):
                    return not self._emitted

                @property
                def front(self):
                    return self._emitted[0]

                def pop(self):
                    self._emitted.pop(0)

            fake_sherpa = types.SimpleNamespace(
                VadModelConfig=lambda: SimpleNamespace(
                    silero_vad=SimpleNamespace(), sample_rate=16000
                ),
                VoiceActivityDetector=_FakeVad,
            )

            ctx = _RecordingCtx()
            with (
                _patch_sys_modules({"sherpa_onnx": fake_sherpa}),
                mock.patch.object(parakeet, "_create_recognizer", return_value=_FakeRecognizer()),
            ):
                plugin = self.mod.WhisperPlugin(
                    audio_runner=lambda *_a, on_progress=None, **_kw: (
                        on_progress(5.0, 5.0) if on_progress else None,
                        b"\x00\x01" * (512 * 260),
                    )[1],
                    path_exists=lambda _p: True,
                    parakeet_engine=parakeet,
                )
                out = plugin.transcribe(
                    {
                        "video_path": "/media/film.mkv",
                        "language": "eng",
                        "audio_languages": ["eng"],
                        "config": {"api_mode": "local_parakeet", "vad_filter": True},
                        "secrets": {},
                    },
                    ctx=ctx,
                )

            self.assertFalse(out["empty"])
            messages = [msg for _, _, msg in ctx.events]
            self.assertTrue(any("Running Silero VAD speech segmentation" in m for m in messages))
            self.assertTrue(any("Silero VAD detected 3 speech segments" in m for m in messages))
            self.assertTrue(any("Transcribing segment 1/3 (33%)" in m for m in messages))
            self.assertTrue(any("Transcribing segment 2/3 (67%)" in m for m in messages))
            self.assertTrue(any("Transcribing segment 3/3 (100%)" in m for m in messages))
            self.assertTrue(any("Formatting SRT subtitles" in m for m in messages))
            self.assertEqual(ctx.events[-1][2], "Transcription complete")
            dones = [done for done, _, _ in ctx.events]
            self.assertEqual(dones, sorted(dones))

    def test_managed_gpu_and_external_endpoints_stream_live_stage_and_elapsed_progress(self):
        import time
        from unittest import mock

        class _RecordingCtx:
            is_cancelled = False

            def __init__(self):
                self.events = []

            def progress(self, done, total, message=""):
                self.events.append((done, total, message))

        class _SlowClient:
            def __init__(self):
                self.seen_ctx = []

            def post_multipart(
                self, _url, *, query=None, fields=None, files=None, timeout=30, ctx=None
            ):
                del query, fields, files, timeout
                self.seen_ctx.append(ctx)
                time.sleep(0.06)
                return (b"1\n00:00:00,000 --> 00:00:02,000\nGPU hello\n", "text/plain")

        for mode, cfg in (
            (
                "managed_gpu",
                {
                    "api_mode": "managed_gpu",
                    "gpu_service_id": "whisper_gpu_cuda",
                    "endpoint": "http://127.0.0.1:41234/tok",
                    "model": "deepdml/faster-whisper-large-v3-turbo-ct2",
                    "vad_filter": True,
                },
            ),
            (
                "whisper_asr",
                {
                    "api_mode": "whisper_asr",
                    "endpoint": "http://whisper:9000",
                    "vad_filter": True,
                },
            ),
            (
                "openai_compatible",
                {
                    "api_mode": "openai_compatible",
                    "endpoint": "http://speaches:8000",
                    "model": "whisper-large-v3-turbo",
                    "vad_filter": True,
                },
            ),
        ):
            with self.subTest(api_mode=mode):
                client = _SlowClient()
                ctx = _RecordingCtx()

                def _fake_audio(_path, _ffmpeg, *, on_progress=None, **_kw):
                    if on_progress:
                        on_progress(60.0, 120.0)
                        on_progress(120.0, 120.0)
                    return b"fLaC\x00\x00"

                with mock.patch.object(self.mod, "_REMOTE_PROGRESS_INTERVAL", 0.015):
                    plugin = self.mod.WhisperPlugin(
                        audio_runner=_fake_audio,
                        http_client_factory=lambda _base, api_key=None, _c=client: _c,
                        path_exists=lambda _p: True,
                    )
                    out = plugin.transcribe(
                        {
                            "video_path": "/media/movie.mkv",
                            "language": "eng",
                            "audio_languages": ["eng"],
                            "config": cfg,
                            "secrets": {},
                        },
                        ctx=ctx,
                    )
                self.assertFalse(out["empty"])
                self.assertEqual(client.seen_ctx, [ctx])
                messages = [msg for _, _, msg in ctx.events]
                self.assertTrue(any("Extracting audio with ffmpeg (50%)" in m for m in messages))
                self.assertTrue(any("Silero VAD" in m for m in messages))
                self.assertTrue(any("elapsed" in m for m in messages))
                self.assertTrue(any("Formatting SRT subtitles" in m for m in messages))
                self.assertEqual(ctx.events[-1][2], "Transcription complete")
                dones = [done for done, _, _ in ctx.events]
                self.assertEqual(dones, sorted(dones))

    def test_user_agent_uses_bazarr_plugin_hub_only(self):
        self.assertTrue(self.mod.USER_AGENT.startswith("BazarrPluginHub/WhisperAI/"))
        client = self.mod.WhisperHttpClient("http://127.0.0.1:9000")
        ua = client._headers()["User-Agent"]
        self.assertEqual(ua, self.mod.USER_AGENT)
        self.assertNotIn("Bazarr/", ua)
        self.assertNotIn("Sub-Zero", ua)
        self.assertNotIn("Subliminal", ua)

    def test_download_file_verified_throttles_duplicate_percentage_frames(self):
        import tempfile
        from unittest import mock

        class _RecordingCtx:
            is_cancelled = False

            def __init__(self):
                self.events = []

            def progress(self, done, total, message=""):
                self.events.append((done, total, message))

        # 20 chunks of 100 bytes out of 10000 declared bytes -> every chunk is 1%
        # Plus 10 tiny chunks of 10 bytes inside the same integer percent
        chunks = [b"lmgg" + b"a" * 6] + [b"b" * 10] * 9 + [b"c" * 5000] + [b"d" * 4900] + [b""]

        class _FakeResponse:
            status = 200
            headers = {"Content-Length": "10000"}

            def __init__(self):
                self._chunks = list(chunks)

            def read(self, _size=-1):
                return self._chunks.pop(0) if self._chunks else b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class _FakeOpener:
            def open(self, _req, timeout=300):
                del timeout
                return _FakeResponse()

        ctx = _RecordingCtx()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "ggml-demo.bin"
            with (
                mock.patch.object(self.mod, "_validate_download_url", return_value=None),
                mock.patch("urllib.request.build_opener", return_value=_FakeOpener()),
            ):
                written = self.mod._download_file_verified(
                    "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-demo.bin",
                    dest,
                    ctx=ctx,
                    validate_ggml_magic=True,
                    progress_label="Downloading Whisper model demo",
                )
        self.assertEqual(written, 10000)
        # 12 non-empty chunks produced only 4 distinct integer percentages (0%, 1%, 51%, 99%)
        self.assertEqual(len(ctx.events), 4)
        self.assertEqual(
            [msg for _, _, msg in ctx.events],
            [
                "Downloading Whisper model demo (0%)",
                "Downloading Whisper model demo (1%)",
                "Downloading Whisper model demo (51%)",
                "Downloading Whisper model demo (99%)",
            ],
        )


if __name__ == "__main__":
    unittest.main()
