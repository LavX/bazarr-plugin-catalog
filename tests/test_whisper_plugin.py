"""Unit and manifest tests for plugins/whisper (WhisperAI transcriber plugin)."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import unittest
from pathlib import Path

from sdk import cli

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "whisper"
BAZARR_SDK_DIR = Path("/home/lavx/bazarr/.worktrees/v281-m6-python315/bazarr/provider_hub/sdk_dist")


def _load_whisper_module():
    if BAZARR_SDK_DIR.is_dir() and str(BAZARR_SDK_DIR) not in sys.path:
        sys.path.insert(0, str(BAZARR_SDK_DIR))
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
            def get(self, url, timeout):
                outer.calls.append(("GET", url, timeout, api_key))
                for prefix, answer in outer.responses.items():
                    if url.endswith(prefix) or url == prefix:
                        return answer
                return (404, b"", "text/plain")

            def post_multipart(self, url, *, query=None, fields=None, files=None, timeout=30):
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
        self.assertTrue({"api_mode", "endpoint", "api_key", "model", "vad_filter", "initial_prompt"} <= field_keys)
        api_key_field = next(f for f in manifest["settings"]["fields"] if f["key"] == "api_key")
        self.assertTrue(api_key_field.get("secret"))

    def test_gpu_service_manifests_and_hashes_are_valid(self):
        for plugin_id, expected_cap in (
            ("whisper_gpu_cuda", "whisper_gpu_cuda.v1"),
            ("whisper_gpu_vulkan", "whisper_gpu_vulkan.v1"),
        ):
            pdir = ROOT / "plugins" / plugin_id
            manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
            cli.validate_plugin_envelope(f"plugins/{plugin_id}/plugin.json", manifest)
            self.assertEqual(manifest["id"], plugin_id)
            self.assertEqual(manifest["kind"], "service")
            self.assertEqual(manifest["kind_api"], "bazarr.service.v1")
            self.assertEqual(manifest["runtime"]["artifact"], "oci")
            self.assertEqual(manifest["runtime"]["process"], "daemon")
            self.assertIn("whisper_gpu.v1", manifest["provides"])
            self.assertIn(expected_cap, manifest["provides"])
            self.assertEqual(manifest["bundle_sha256"], cli.bundle_sha256(manifest, pdir))


@unittest.skipUnless(BAZARR_SDK_DIR.is_dir(), "bazarr_plugin_sdk checkout not present")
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
            (models_dir / "ggml-base.bin").write_bytes(b"\x00" * (2 * 1024 * 1024))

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
            custom_local_bin.write_bytes(b"GGML" + b"\x00" * 1024)

            engine = self.mod.LocalWhisperEngine(models_dir=models_dir)

            def fake_download(url, dest, *, expected_sha256=None, **_kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"GGML" + b"\x01" * 2048)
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
                    custom_model_path=str(custom_local_bin),
                    ctx=None,
                )
                self.assertTrue(transcribe_calls[0]["vad"])
                self.assertEqual(transcribe_calls[0]["vad_model_path"], str(engine.vad_model_path()))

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
        self.assertEqual(files, ["file"])
        self.assertEqual(api_key, "sk-live")


if __name__ == "__main__":
    unittest.main()
