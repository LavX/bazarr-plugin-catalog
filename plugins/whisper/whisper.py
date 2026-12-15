"""WhisperAI & Parakeet transcriber plugin for the Bazarr+ Plugin Hub.

Runs local speech-to-text out of the box via whisper.cpp (pywhispercpp, 99
languages) or NVIDIA Parakeet TDT 0.6B v3 (sherpa-onnx, 25 European languages,
5x to 18x real-time on CPU), with automatic model and Silero VAD management in
Bazarr+'s persistent plugin data folder. Also supports external Whisper ASR /
Subgen and OpenAI-compatible Audio API servers for GPU or remote hosting.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from bazarr_plugin_sdk.errors import (
    AUTH_REQUIRED,
    CANCELLED,
    DEPENDENCY_UNAVAILABLE,
    INTERNAL,
    INVALID_CONFIG,
    PluginError,
)
from bazarr_plugin_sdk.transcriber.v1 import KIND_API, TranscriberPlugin

PLUGIN_ID = "whisper"
PLUGIN_VERSION = "2.5.0"
USER_AGENT = f"BazarrPluginHub/WhisperAI/{PLUGIN_VERSION}"
PCM_MIME_TYPE = "application/octet-stream"
DETECT_SAMPLE_SECONDS = 30

_PROGRESS_TOTAL = 1000
_PROGRESS_DETECT_START = 10
_PROGRESS_EXTRACT_START = 30
_PROGRESS_EXTRACT_END = 180
_PROGRESS_VAD_START = 180
_PROGRESS_VAD_END = 280
_PROGRESS_TRANSCRIBE_START = 220
_PROGRESS_REMOTE_START = 240
_PROGRESS_TRANSCRIBE_END = 950
_PROGRESS_POSTPROCESS = 960
_REMOTE_PROGRESS_INTERVAL = 1.0

_FFMPEG_DURATION_RE = re.compile(
    r"Duration:\s*(\d{1,3}):(\d{2}):(\d{2}(?:\.\d+)?)"
)
_FFMPEG_TIME_RE = re.compile(r"time=(\d{1,3}):(\d{2}):(\d{2}(?:\.\d+)?)")

API_MODE_LOCAL = "local"
API_MODE_LOCAL_PARAKEET = "local_parakeet"
API_MODE_MANAGED_GPU = "managed_gpu"
API_MODE_WHISPER_ASR = "whisper_asr"
API_MODE_OPENAI = "openai_compatible"
VALID_API_MODES = frozenset(
    {
        API_MODE_LOCAL,
        API_MODE_LOCAL_PARAKEET,
        API_MODE_MANAGED_GPU,
        API_MODE_WHISPER_ASR,
        API_MODE_OPENAI,
    }
)
DEFAULT_LOCAL_WHISPER_MODEL = "large-v3-turbo-q5_0"
DEFAULT_LOCAL_PARAKEET_MODEL = "parakeet-tdt-0.6b-v3-int8"
DEFAULT_GPU_CUDA_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"
DEFAULT_GPU_VULKAN_MODEL = "handy-computer/whisper-large-v3-turbo-gguf"
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_SRT_TIMECODE_RE = re.compile(
    r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}"
)

SILERO_VAD_MODEL_ID = "silero-vad"
SILERO_VAD_FILENAME = "ggml-silero-v5.1.2.bin"
SILERO_VAD_URL = (
    "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin"
)
SILERO_VAD_SHA256 = (
    "29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf"
)

SILERO_VAD_ONNX_MODEL_ID = "silero-vad-onnx"
SILERO_VAD_ONNX_FILENAME = "silero_vad.onnx"
SILERO_VAD_ONNX_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
)
SILERO_VAD_ONNX_SHA256 = (
    "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"
)

PARAKEET_V3_LANGUAGES: frozenset[str] = frozenset(
    {
        "bg",
        "hr",
        "cs",
        "da",
        "nl",
        "en",
        "et",
        "fi",
        "fr",
        "de",
        "el",
        "hu",
        "it",
        "lv",
        "lt",
        "mt",
        "pl",
        "pt",
        "ro",
        "sk",
        "sl",
        "es",
        "sv",
        "ru",
        "uk",
    }
)

PARAKEET_MODEL_REVISION = "47ae16ffe8296c615b38407145d645adf5f9e8c0"
PARAKEET_MODEL_BASE_URL = (
    "https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
    f"/resolve/{PARAKEET_MODEL_REVISION}"
)

PARAKEET_MODELS: dict[str, dict[str, Any]] = {
    DEFAULT_LOCAL_PARAKEET_MODEL: {
        "value": DEFAULT_LOCAL_PARAKEET_MODEL,
        "approx_size": "~670 MB",
        "note": "Fastest CPU (25 European languages, native word timestamps)",
        "recommended": True,
        "files": (
            (
                "encoder.int8.onnx",
                f"{PARAKEET_MODEL_BASE_URL}/encoder.int8.onnx",
                "269c3819b33395c9a85b68afa6378d76cb52ccb2f38cb9e657285c23e0a1ebe8",
            ),
            (
                "decoder.int8.onnx",
                f"{PARAKEET_MODEL_BASE_URL}/decoder.int8.onnx",
                "0222a86147299d4dee90edf95b6d13827edb42ad8b7c9cf0b2582f030937c0b5",
            ),
            (
                "joiner.int8.onnx",
                f"{PARAKEET_MODEL_BASE_URL}/joiner.int8.onnx",
                "cbd02f3696e9944970111fb439d9c3fd365a80374565f13f2b9c7007d253fc98",
            ),
            (
                "tokens.txt",
                f"{PARAKEET_MODEL_BASE_URL}/tokens.txt",
                "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
            ),
        ),
    }
}

CUSTOM_MODEL_PREFIX = "custom/"
CUSTOM_MODEL_MAX_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB safety cap
MAX_DOWNLOAD_REDIRECTS = 5
WHISPER_CPP_MODEL_BASE_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
VALID_GGML_EXTENSIONS: frozenset[str] = frozenset({".bin", ".gguf"})
# Magic 4-byte headers used by whisper.cpp / ggml models (little-endian and big-endian GGML/GGMF/GGJT, plus GGUF).
VALID_GGML_MAGICS: frozenset[bytes] = frozenset(
    {
        b"lmgg",
        b"fmgg",
        b"tjgg",
        b"ggml",
        b"ggmf",
        b"ggjt",
        b"GGUF",
    }
)
_CUSTOM_MODEL_PATH_ERROR = (
    "Custom model path must reference a valid readable GGML/GGUF (.bin or .gguf) model file."
)

AUDIO_FORMAT_SPECS: dict[str, tuple[str, str, list[str]]] = {
    "flac": ("audio.flac", "audio/flac", ["-f", "flac", "-acodec", "flac"]),
    "wav": ("audio.wav", "audio/wav", ["-f", "wav", "-acodec", "pcm_s16le"]),
    "mp3": ("audio.mp3", "audio/mpeg", ["-f", "mp3", "-acodec", "libmp3lame", "-b:a", "64k"]),
    "ogg": ("audio.ogg", "audio/ogg", ["-f", "ogg", "-acodec", "libopus", "-b:a", "48k"]),
}

# Curated modern GGML whisper.cpp models (avoiding obsolete unquantized 2022 defaults).
LOCAL_GGML_MODELS: tuple[dict[str, Any], ...] = (
    {
        "value": "large-v3-turbo-q5_0",
        "approx_size": "~574 MB",
        "note": "Recommended default: fast, near large-v3 accuracy (99 languages, transcribe only)",
        "recommended": True,
        "sha256": "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
    },
    {
        "value": "large-v3-turbo-q8_0",
        "approx_size": "~874 MB",
        "note": "Near-lossless quantized Turbo (99 languages, transcribe only)",
        "sha256": "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1",
    },
    {
        "value": "large-v3-q5_0",
        "approx_size": "~1.1 GB",
        "note": "Maximum Whisper accuracy + supports audio-to-English translation",
        "sha256": "d75795ecff3f83b5faa89d1900604ad8c780abd5739fae406de19f23ecd98ad1",
    },
    {
        "value": "medium-q5_0",
        "approx_size": "~539 MB",
        "note": "Compact option with audio-to-English translation",
        "sha256": "19fea4b380c3a618ec4723c3eef2eb785ffba0d0538cf43f8f235e7b3b34220f",
    },
    {
        "value": "small-q5_1",
        "approx_size": "~190 MB",
        "note": "Low-RAM / weak CPU fallback",
        "sha256": "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb",
    },
)

LOCAL_GGML_MODEL_SHA256: dict[str, str] = {
    item["value"]: item["sha256"] for item in LOCAL_GGML_MODELS if item.get("sha256")
}

LOCAL_MODEL_NAMES: frozenset[str] = frozenset(
    {item["value"] for item in LOCAL_GGML_MODELS}
    | {
        "tiny",
        "tiny-q5_1",
        "tiny-q8_0",
        "tiny.en",
        "tiny.en-q5_1",
        "tiny.en-q8_0",
        "base",
        "base-q5_1",
        "base-q8_0",
        "base.en",
        "base.en-q5_1",
        "base.en-q8_0",
        "small",
        "small-q8_0",
        "small.en",
        "small.en-q5_1",
        "small.en-q8_0",
        "medium",
        "medium-q8_0",
        "medium.en",
        "medium.en-q5_0",
        "medium.en-q8_0",
        "large-v1",
        "large-v2",
        "large-v2-q5_0",
        "large-v2-q8_0",
        "large-v3",
        "large-v3-turbo",
    }
)

CURATED_GPU_CUDA_MODELS: tuple[dict[str, str], ...] = (
    {
        "value": DEFAULT_GPU_CUDA_MODEL,
        "label": "Faster-Whisper Large-v3-Turbo (CUDA, recommended, 99 languages)",
    },
    {
        "value": "Systran/faster-whisper-large-v3",
        "label": "Faster-Whisper Large-v3 (CUDA, highest accuracy & translate)",
    },
    {
        "value": "Systran/faster-whisper-medium",
        "label": "Faster-Whisper Medium (CUDA, lower VRAM)",
    },
    {
        "value": "Systran/faster-whisper-small",
        "label": "Faster-Whisper Small (CUDA, minimal VRAM)",
    },
)

CURATED_GPU_VULKAN_MODELS: tuple[dict[str, str], ...] = (
    {
        "value": DEFAULT_GPU_VULKAN_MODEL,
        "label": "Whisper Large-v3-Turbo GGUF (Vulkan, recommended, 99 languages)",
    },
    {
        "value": "handy-computer/parakeet-tdt-0.6b-v3",
        "label": "Parakeet TDT 0.6B v3 (Vulkan, fastest, 25 European languages)",
    },
    {
        "value": "handy-computer/whisper-large-v3-gguf",
        "label": "Whisper Large-v3 GGUF (Vulkan, highest accuracy & translate)",
    },
)

CURATED_REMOTE_MODELS: tuple[dict[str, str], ...] = (
    {"value": "whisper-1", "label": "whisper-1 (OpenAI default)"},
    {"value": "whisper-large-v3-turbo", "label": "whisper-large-v3-turbo"},
    {"value": "whisper-large-v3", "label": "whisper-large-v3"},
    {"value": "Systran/faster-whisper-large-v3", "label": "Systran/faster-whisper-large-v3"},
    {"value": "Systran/faster-whisper-medium", "label": "Systran/faster-whisper-medium"},
    {"value": "Systran/faster-whisper-small", "label": "Systran/faster-whisper-small"},
    {"value": "Systran/faster-whisper-base", "label": "Systran/faster-whisper-base"},
    {"value": "Systran/faster-whisper-tiny", "label": "Systran/faster-whisper-tiny"},
    {"value": "large-v3-turbo", "label": "large-v3-turbo"},
    {"value": "large-v3", "label": "large-v3"},
    {"value": "medium", "label": "medium"},
    {"value": "small", "label": "small"},
    {"value": "base", "label": "base"},
    {"value": "tiny", "label": "tiny"},
)

# Languages OpenAI Whisper supports (from MIT-licensed openai/whisper tokenizer).
WHISPER_LANGUAGES: dict[str, str] = {
    "en": "english",
    "zh": "chinese",
    "de": "german",
    "es": "spanish",
    "ru": "russian",
    "ko": "korean",
    "fr": "french",
    "ja": "japanese",
    "pt": "portuguese",
    "tr": "turkish",
    "pl": "polish",
    "ca": "catalan",
    "nl": "dutch",
    "ar": "arabic",
    "sv": "swedish",
    "it": "italian",
    "id": "indonesian",
    "hi": "hindi",
    "fi": "finnish",
    "vi": "vietnamese",
    "he": "hebrew",
    "uk": "ukrainian",
    "el": "greek",
    "ms": "malay",
    "cs": "czech",
    "ro": "romanian",
    "da": "danish",
    "hu": "hungarian",
    "ta": "tamil",
    "no": "norwegian",
    "th": "thai",
    "ur": "urdu",
    "hr": "croatian",
    "bg": "bulgarian",
    "lt": "lithuanian",
    "la": "latin",
    "mi": "maori",
    "ml": "malayalam",
    "cy": "welsh",
    "sk": "slovak",
    "te": "telugu",
    "fa": "persian",
    "lv": "latvian",
    "bn": "bengali",
    "sr": "serbian",
    "az": "azerbaijani",
    "sl": "slovenian",
    "kn": "kannada",
    "et": "estonian",
    "mk": "macedonian",
    "br": "breton",
    "eu": "basque",
    "is": "icelandic",
    "hy": "armenian",
    "ne": "nepali",
    "mn": "mongolian",
    "bs": "bosnian",
    "kk": "kazakh",
    "sq": "albanian",
    "sw": "swahili",
    "gl": "galician",
    "mr": "marathi",
    "pa": "punjabi",
    "si": "sinhala",
    "km": "khmer",
    "sn": "shona",
    "yo": "yoruba",
    "so": "somali",
    "af": "afrikaans",
    "oc": "occitan",
    "ka": "georgian",
    "be": "belarusian",
    "tg": "tajik",
    "sd": "sindhi",
    "gu": "gujarati",
    "am": "amharic",
    "yi": "yiddish",
    "lo": "lao",
    "uz": "uzbek",
    "fo": "faroese",
    "ht": "haitian creole",
    "ps": "pashto",
    "tk": "turkmen",
    "nn": "nynorsk",
    "mt": "maltese",
    "sa": "sanskrit",
    "lb": "luxembourgish",
    "my": "myanmar",
    "bo": "tibetan",
    "tl": "tagalog",
    "mg": "malagasy",
    "as": "assamese",
    "tt": "tatar",
    "haw": "hawaiian",
    "ln": "lingala",
    "ha": "hausa",
    "ba": "bashkir",
    "jw": "javanese",
    "su": "sundanese",
}

WHISPER_ALPHA3: dict[str, str] = {
    "en": "eng",
    "zh": "zho",
    "de": "deu",
    "es": "spa",
    "ru": "rus",
    "ko": "kor",
    "fr": "fra",
    "ja": "jpn",
    "pt": "por",
    "tr": "tur",
    "pl": "pol",
    "ca": "cat",
    "nl": "nld",
    "ar": "ara",
    "sv": "swe",
    "it": "ita",
    "id": "ind",
    "hi": "hin",
    "fi": "fin",
    "vi": "vie",
    "he": "heb",
    "uk": "ukr",
    "el": "ell",
    "ms": "msa",
    "cs": "ces",
    "ro": "ron",
    "da": "dan",
    "hu": "hun",
    "ta": "tam",
    "no": "nor",
    "th": "tha",
    "ur": "urd",
    "hr": "hrv",
    "bg": "bul",
    "lt": "lit",
    "la": "lat",
    "mi": "mri",
    "ml": "mal",
    "cy": "cym",
    "sk": "slk",
    "te": "tel",
    "fa": "fas",
    "lv": "lav",
    "bn": "ben",
    "sr": "srp",
    "az": "aze",
    "sl": "slv",
    "kn": "kan",
    "et": "est",
    "mk": "mkd",
    "br": "bre",
    "eu": "eus",
    "is": "isl",
    "hy": "hye",
    "ne": "nep",
    "mn": "mon",
    "bs": "bos",
    "kk": "kaz",
    "sq": "sqi",
    "sw": "swa",
    "gl": "glg",
    "mr": "mar",
    "pa": "pan",
    "si": "sin",
    "km": "khm",
    "sn": "sna",
    "yo": "yor",
    "so": "som",
    "af": "afr",
    "oc": "oci",
    "ka": "kat",
    "be": "bel",
    "tg": "tgk",
    "sd": "snd",
    "gu": "guj",
    "am": "amh",
    "yi": "yid",
    "lo": "lao",
    "uz": "uzb",
    "fo": "fao",
    "ht": "hat",
    "ps": "pus",
    "tk": "tuk",
    "nn": "nno",
    "mt": "mlt",
    "sa": "san",
    "lb": "ltz",
    "my": "mya",
    "bo": "bod",
    "tl": "tgl",
    "mg": "mlg",
    "as": "asm",
    "tt": "tat",
    "haw": "haw",
    "ln": "lin",
    "ha": "hau",
    "ba": "bak",
    "jv": "jav",
    "jw": "jav",
    "nb": "nob",
    "su": "sun",
}

ALPHA2_TO_ALPHA3 = dict(WHISPER_ALPHA3)
ALPHA3_TO_ALPHA2 = {alpha3: alpha2 for alpha2, alpha3 in WHISPER_ALPHA3.items()}
LANGUAGE_NAMES = {
    WHISPER_ALPHA3[alpha2]: name.title() for alpha2, name in WHISPER_LANGUAGES.items()
}
LANGUAGE_NAMES.setdefault("nob", "Norwegian Bokmal")
ALIASES = {
    "fre": "fra",
    "ger": "deu",
    "dut": "nld",
    "cze": "ces",
    "rum": "ron",
    "gre": "ell",
    "chi": "zho",
    "may": "msa",
    "per": "fas",
    "alb": "sqi",
    "baq": "eus",
    "wel": "cym",
    "ice": "isl",
    "geo": "kat",
    "mac": "mkd",
    "bur": "mya",
    "tib": "bod",
}


def normalize_language(value: Any) -> str | None:
    raw = str(value or "").strip().lower().replace("_", "-")
    if not raw:
        return None
    primary = raw.split("-", 1)[0]
    if len(primary) == 2:
        return ALPHA2_TO_ALPHA3.get(primary)
    return ALIASES.get(primary, primary if primary in ALPHA3_TO_ALPHA2 else None)


def alpha3_to_alpha2(value: Any) -> str | None:
    normalized = normalize_language(value)
    return ALPHA3_TO_ALPHA2.get(normalized) if normalized else None


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


def _as_optional_float(value: Any, minimum: float, maximum: float) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise PluginError(
            INVALID_CONFIG,
            "temperature must be a number",
            field_errors={"temperature": "Must be a number between 0 and 1."},
        ) from exc
    if parsed < minimum or parsed > maximum:
        raise PluginError(
            INVALID_CONFIG,
            "temperature must be between 0.0 and 1.0",
            field_errors={"temperature": "Must be between 0.0 and 1.0."},
        )
    return parsed


def _friendly_connection_error(endpoint: str, exc: Exception) -> str:
    reason = getattr(exc, "reason", exc)
    text = str(reason)
    if "Connection refused" in text or getattr(reason, "errno", None) == 111:
        return (
            f"Connection refused at {endpoint}. Verify your external Whisper server "
            "is running and reachable, or switch to Built-in Local Whisper."
        )
    if "timed out" in text.lower() or isinstance(exc, TimeoutError):
        return f"Connection to {endpoint} timed out."
    if "Name or service not known" in text or "nodename nor servname" in text:
        return f"Could not resolve hostname in {endpoint}."
    return f"Could not reach {endpoint}: {text}"


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    config = dict(raw or {})
    api_mode = str(config.get("api_mode") or API_MODE_LOCAL).strip().lower()
    if api_mode not in VALID_API_MODES:
        raise PluginError(
            INVALID_CONFIG,
            f"Unsupported Whisper mode: {api_mode}",
            field_errors={
                "api_mode": (
                    "Must be local, local_parakeet, managed_gpu, "
                    "whisper_asr, or openai_compatible."
                )
            },
        )
    endpoint = str(config.get("endpoint") or "").strip().rstrip("/")
    gpu_service_id = str(config.get("gpu_service_id") or "").strip()
    is_local_mode = api_mode in (API_MODE_LOCAL, API_MODE_LOCAL_PARAKEET)
    is_managed_gpu = api_mode == API_MODE_MANAGED_GPU
    if not is_local_mode:
        if not endpoint and not is_managed_gpu:
            raise PluginError(
                INVALID_CONFIG,
                "Whisper endpoint URL is required for external server modes.",
                field_errors={"endpoint": "Enter the external Whisper server URL."},
            )
        if endpoint:
            parsed = urllib.parse.urlsplit(endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise PluginError(
                    INVALID_CONFIG,
                    "Whisper endpoint must be a valid http:// or https:// URL.",
                    field_errors={"endpoint": "Must start with http:// or https://."},
                )
    ffmpeg_path = str(config.get("ffmpeg_path") or "ffmpeg").strip() or "ffmpeg"
    audio_format = str(config.get("audio_format") or "flac").strip().lower()
    if audio_format not in AUDIO_FORMAT_SPECS:
        audio_format = "flac"
    if api_mode == API_MODE_LOCAL:
        default_model = DEFAULT_LOCAL_WHISPER_MODEL
    elif api_mode == API_MODE_LOCAL_PARAKEET:
        default_model = DEFAULT_LOCAL_PARAKEET_MODEL
    elif is_managed_gpu:
        default_model = (
            DEFAULT_GPU_VULKAN_MODEL
            if gpu_service_id == "whisper_gpu_vulkan"
            else DEFAULT_GPU_CUDA_MODEL
        )
    else:
        default_model = ""
    model = str(config.get("model") or default_model).strip()
    custom_model_path = str(config.get("custom_model_path") or "").strip()
    if api_mode == API_MODE_LOCAL and not custom_model_path:
        if not (model in LOCAL_MODEL_NAMES or _is_valid_custom_model_id(model)):
            raise PluginError(
                INVALID_CONFIG,
                f"Unsupported local Whisper model: {model}",
                field_errors={
                    "model": "Select a built-in whisper.cpp model, a downloaded custom GGML model, or set Custom Model Path."
                },
            )
    if api_mode == API_MODE_LOCAL_PARAKEET and model not in PARAKEET_MODELS:
        model = DEFAULT_LOCAL_PARAKEET_MODEL
    initial_prompt = str(config.get("initial_prompt") or "").strip()
    temperature = _as_optional_float(config.get("temperature"), 0.0, 1.0)
    return {
        "api_mode": api_mode,
        "gpu_service_id": gpu_service_id,
        "endpoint": endpoint,
        "model": model,
        "custom_model_path": custom_model_path,
        "threads": _as_int(config.get("threads"), 0, 0, 64),
        "beam_size": _as_int(config.get("beam_size"), 5, 1, 10),
        "audio_format": audio_format,
        "vad_filter": _as_bool(config.get("vad_filter"), True),
        "word_timestamps": _as_bool(config.get("word_timestamps"), False),
        "temperature": temperature,
        "initial_prompt": initial_prompt,
        "ffmpeg_path": ffmpeg_path,
        "response_timeout_seconds": _as_int(
            config.get("response_timeout_seconds"), 30, 1, 3600
        ),
        "transcription_timeout_seconds": _as_int(
            config.get("transcription_timeout_seconds"), 3600, 1, 86400
        ),
        "pass_video_name": _as_bool(config.get("pass_video_name"), False),
    }


def _models_dir() -> Path:
    base = os.environ.get("BAZARR_PLUGIN_DATA_DIR") or os.environ.get("HOME") or "/tmp"
    path = Path(base) / "models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_custom_stem(name: str) -> str:
    cleaned = "".join(
        ch if (ch.isalnum() or ch in "._-") else "-" for ch in str(name or "").strip()
    )
    for ext in (".bin", ".gguf"):
        if cleaned.lower().endswith(ext):
            cleaned = cleaned[: -len(ext)]
            break
    while ".." in cleaned:
        cleaned = cleaned.replace("..", ".")
    cleaned = cleaned.strip(".-")
    if (
        not cleaned
        or len(cleaned) > 120
        or not _is_valid_custom_model_id(f"{CUSTOM_MODEL_PREFIX}{cleaned}")
    ):
        raise PluginError(
            INVALID_CONFIG,
            "Custom model name must contain letters, digits, dots, underscores, or hyphens.",
        )
    return cleaned


def _is_valid_custom_model_id(model_id: str) -> bool:
    if not model_id.startswith(CUSTOM_MODEL_PREFIX):
        return False
    stem = model_id[len(CUSTOM_MODEL_PREFIX) :]
    if not stem or "/" in stem or "\\" in stem or ".." in stem:
        return False
    return all(ch.isalnum() or ch in "._-" for ch in stem)


def _has_symlink_under(path: Path, base_dir: Path) -> bool:
    if path.is_symlink():
        return True
    base_resolved = base_dir.resolve(strict=False)
    cur = path.parent
    while True:
        if cur == base_dir or cur == base_resolved:
            break
        if cur.is_symlink():
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _ensure_managed_path_safe(path: Path, base_dir: Path, label: str = "model") -> Path:
    if _has_symlink_under(path, base_dir):
        raise PluginError(
            INVALID_CONFIG,
            f"Symlink paths are not allowed for {label} files.",
        )
    base_resolved = base_dir.resolve(strict=False)
    resolved = path.resolve(strict=False)
    if not resolved.is_relative_to(base_resolved):
        raise PluginError(
            INVALID_CONFIG,
            f"Managed {label} path must stay inside the models directory.",
        )
    return path


def _is_safe_managed_file(path: Path, base_dir: Path) -> bool:
    if _has_symlink_under(path, base_dir):
        return False
    base_resolved = base_dir.resolve(strict=False)
    if not path.resolve(strict=False).is_relative_to(base_resolved):
        return False
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _has_valid_ggml_magic(path: Path) -> bool:
    try:
        with open(path, "rb") as handle:
            header = handle.read(4)
    except OSError:
        return False
    return len(header) == 4 and header in VALID_GGML_MAGICS


def _validate_custom_model_file(path_str: str) -> Path:
    target = Path(path_str)
    if target.suffix.lower() not in VALID_GGML_EXTENSIONS or target.is_symlink():
        raise PluginError(
            INVALID_CONFIG,
            _CUSTOM_MODEL_PATH_ERROR,
            field_errors={"custom_model_path": _CUSTOM_MODEL_PATH_ERROR},
        )
    try:
        if not target.is_file():
            raise PluginError(
                INVALID_CONFIG,
                _CUSTOM_MODEL_PATH_ERROR,
                field_errors={"custom_model_path": _CUSTOM_MODEL_PATH_ERROR},
            )
        size = target.stat().st_size
    except PluginError:
        raise
    except OSError as exc:
        raise PluginError(
            INVALID_CONFIG,
            _CUSTOM_MODEL_PATH_ERROR,
            field_errors={"custom_model_path": _CUSTOM_MODEL_PATH_ERROR},
        ) from exc
    if size <= 0 or size > CUSTOM_MODEL_MAX_BYTES or not _has_valid_ggml_magic(target):
        raise PluginError(
            INVALID_CONFIG,
            _CUSTOM_MODEL_PATH_ERROR,
            field_errors={"custom_model_path": _CUSTOM_MODEL_PATH_ERROR},
        )
    return target


def _local_model_path(models_dir: Path, model_name: str) -> Path:
    if model_name.startswith(CUSTOM_MODEL_PREFIX):
        if not _is_valid_custom_model_id(model_name):
            raise PluginError(
                INVALID_CONFIG,
                f"Invalid custom Whisper model id: {model_name}",
                field_errors={"model": "Invalid custom model identifier."},
            )
        stem = model_name[len(CUSTOM_MODEL_PREFIX) :]
        return _ensure_managed_path_safe(
            models_dir / "custom" / f"{stem}.bin", models_dir, "custom model"
        )
    if model_name not in LOCAL_MODEL_NAMES:
        raise PluginError(
            INVALID_CONFIG,
            f"Unsupported local Whisper model: {model_name}",
            field_errors={"model": "Select a valid GGML Whisper model."},
        )
    return _ensure_managed_path_safe(
        models_dir / f"ggml-{model_name}.bin", models_dir, "Whisper model"
    )


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_download_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PluginError(
            INVALID_CONFIG,
            "Model download URL must be a valid https:// URL.",
        )
    host = parsed.hostname
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise PluginError(
            INVALID_CONFIG,
            "Model download URL has an invalid port.",
        ) from exc
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise PluginError(
                INVALID_CONFIG,
                f"Model download URL resolves to a disallowed address: {host}",
            )
        return parsed
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE,
            f"Could not resolve hostname in {url}: {exc}",
        ) from exc
    if not infos:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE,
            f"Could not resolve hostname in {url}.",
        )
    for info in infos:
        sockaddr = info[4]
        raw_ip = sockaddr[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise PluginError(
                INVALID_CONFIG,
                f"Model download URL resolved to an invalid IP address: {host}",
            ) from exc
        if _is_disallowed_ip(ip):
            raise PluginError(
                INVALID_CONFIG,
                f"Model download URL resolves to a disallowed address: {host}",
            )
    return parsed


class _SafeHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirects = MAX_DOWNLOAD_REDIRECTS

    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("location") or headers.get("uri")
        if location:
            target_url = urllib.parse.urljoin(req.full_url, location)
            _validate_download_url(target_url)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hops = int(getattr(req, "_bazarr_redirect_hops", 0))
        if hops >= self.max_redirects:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"Too many redirects (more than {self.max_redirects}) while downloading model.",
            )
        target_url = urllib.parse.urljoin(req.full_url, newurl)
        _validate_download_url(target_url)
        new_req = super().redirect_request(req, fp, code, msg, headers, target_url)
        if new_req is not None:
            new_req._bazarr_redirect_hops = hops + 1  # type: ignore[attr-defined]
        return new_req


def _download_file_verified(
    url: str,
    destination: Path,
    *,
    expected_sha256: str | None = None,
    timeout: int = 300,
    ctx: Any = None,
    validate_ggml_magic: bool = False,
    progress_label: str | None = None,
) -> int:
    _validate_download_url(url)
    if destination.is_symlink():
        raise PluginError(
            INVALID_CONFIG,
            f"Refusing to write model to symlink path: {destination.name}",
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    part_path = destination.with_suffix(destination.suffix + f".{uuid.uuid4().hex[:8]}.part")
    hasher = hashlib.sha256()
    header = bytearray()
    written = 0
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT},
        method="GET",
    )
    opener = urllib.request.build_opener(_SafeHttpsRedirectHandler())
    try:
        with opener.open(request, timeout=timeout) as response, open(
            part_path, "wb"
        ) as handle:
            status = getattr(response, "status", None)
            if status is None and hasattr(response, "getcode"):
                status = response.getcode()
            if status is not None and int(status) != 200:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"Model download returned unexpected HTTP status {status}.",
                )
            raw_len = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
            declared_bytes: int | None = None
            if raw_len is not None:
                try:
                    declared_bytes = int(str(raw_len).strip())
                except ValueError:
                    declared_bytes = None
                if declared_bytes is not None and declared_bytes > CUSTOM_MODEL_MAX_BYTES:
                    raise PluginError(
                        INVALID_CONFIG,
                        "Downloaded model exceeds the 8 GiB safety limit.",
                    )
            magic_checked = False
            last_reported_pct = -1
            while True:
                _check_cancelled(ctx)
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                if validate_ggml_magic and not magic_checked:
                    need = 4 - len(header)
                    header.extend(chunk[:need])
                    if len(header) >= 4:
                        magic_checked = True
                        if bytes(header[:4]) not in VALID_GGML_MAGICS:
                            raise PluginError(
                                DEPENDENCY_UNAVAILABLE,
                                f"Downloaded file {destination.name} is not a valid GGML/GGUF model.",
                            )
                written += len(chunk)
                if written > CUSTOM_MODEL_MAX_BYTES:
                    raise PluginError(
                        INVALID_CONFIG,
                        "Downloaded model exceeds the 8 GiB safety limit.",
                    )
                handle.write(chunk)
                if expected_sha256:
                    hasher.update(chunk)
                if progress_label and declared_bytes and declared_bytes > 0:
                    pct = min(99, round((written * 100.0) / declared_bytes))
                    if pct != last_reported_pct:
                        last_reported_pct = pct
                        _report_progress(
                            ctx,
                            min(written, declared_bytes),
                            declared_bytes,
                            f"{progress_label} ({pct}%)",
                        )
        if written == 0:
            raise PluginError(DEPENDENCY_UNAVAILABLE, "Downloaded model file was empty.")
        if validate_ggml_magic and (len(header) < 4 or bytes(header[:4]) not in VALID_GGML_MAGICS):
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"Downloaded file {destination.name} is not a valid GGML/GGUF model.",
            )
        if expected_sha256 and hasher.hexdigest().lower() != expected_sha256.lower():
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"SHA-256 checksum mismatch for downloaded file {destination.name}.",
            )
        os.replace(part_path, destination)
        return written
    except PluginError:
        part_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part_path.unlink(missing_ok=True)
        raise PluginError(
            DEPENDENCY_UNAVAILABLE,
            f"Failed to download model from {url}: {exc}",
        ) from exc


def _effective_threads(configured: int) -> int:
    if configured and configured > 0:
        return configured
    return max(1, min(os.cpu_count() or 4, 8))


def _format_srt_timestamp(centiseconds: int) -> str:
    msec = max(0, int(centiseconds) * 10)
    hr = msec // 3_600_000
    msec -= hr * 3_600_000
    minute = msec // 60_000
    msec -= minute * 60_000
    sec = msec // 1000
    msec -= sec * 1000
    return f"{hr:02d}:{minute:02d}:{sec:02d},{msec:03d}"


def _format_srt_seconds(seconds: float) -> str:
    msec = max(0, int(round(float(seconds) * 1000.0)))
    hr = msec // 3_600_000
    msec -= hr * 3_600_000
    minute = msec // 60_000
    msec -= minute * 60_000
    sec = msec // 1000
    msec -= sec * 1000
    return f"{hr:02d}:{minute:02d}:{sec:02d},{msec:03d}"


def _wrap_subtitle_text(text: str, max_line: int = 42) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_line:
        return clean
    words = clean.split(" ")
    if len(words) < 2:
        return clean
    mid = len(clean) // 2
    best_idx = 1
    best_dist = len(clean)
    acc = 0
    for idx in range(1, len(words)):
        acc += len(words[idx - 1]) + (1 if idx > 1 else 0)
        dist = abs(acc - mid)
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return " ".join(words[:best_idx]) + "\n" + " ".join(words[best_idx:])


def _parakeet_tokens_to_cues(
    tokens: list[str],
    timestamps: list[float],
    durations: list[float],
    *,
    offset_sec: float,
    fallback_text: str,
    fallback_duration: float,
) -> list[tuple[float, float, str]]:
    """Group NeMo SentencePiece token timestamps into crisp SRT cues."""
    if not tokens or not timestamps or len(tokens) != len(timestamps):
        clean = " ".join(str(fallback_text or "").split())
        if not clean:
            return []
        return [
            (
                max(0.0, offset_sec),
                max(offset_sec + 0.4, offset_sec + max(fallback_duration, 0.4)),
                clean,
            )
        ]

    # Step 1: merge subword tokens into whole words with (start, end, word).
    words: list[tuple[float, float, str]] = []
    for idx, raw_tok in enumerate(tokens):
        tok = str(raw_tok or "")
        if not tok:
            continue
        t_start = max(0.0, offset_sec + float(timestamps[idx]))
        if durations and idx < len(durations) and float(durations[idx]) > 0:
            dur = float(durations[idx])
        elif idx + 1 < len(timestamps):
            gap = max(0.0, float(timestamps[idx + 1]) - float(timestamps[idx]))
            dur = min(gap, 0.35) if gap > 0 else 0.08
        else:
            dur = 0.25
        t_end = max(t_start + 0.05, t_start + dur)
        starts_word = tok.startswith("\u2581") or tok.startswith(" ")
        piece = tok.lstrip("\u2581 ")
        if not piece:
            continue
        if starts_word or not words:
            words.append((t_start, t_end, piece))
        else:
            prev_start, _prev_end, prev_word = words[-1]
            words[-1] = (prev_start, max(t_end, prev_start + 0.05), prev_word + piece)

    if not words:
        clean = " ".join(str(fallback_text or "").split())
        if not clean:
            return []
        return [(max(0.0, offset_sec), offset_sec + max(fallback_duration, 0.5), clean)]

    # Step 2: group words into natural subtitle cues (<= 84 chars, <= 6.5s).
    cues: list[tuple[float, float, str]] = []
    cur_start, cur_end, cur_words = words[0][0], words[0][1], [words[0][2]]
    cur_len = len(words[0][2])

    for w_start, w_end, word in words[1:]:
        pause = w_start - cur_end
        last_word = cur_words[-1]
        sentence_end = last_word.endswith((".", "?", "!", "\u2026"))
        duration = cur_end - cur_start
        should_split = (
            pause >= 0.7
            or (sentence_end and (duration >= 1.2 or cur_len >= 32))
            or (cur_len + 1 + len(word) > 84)
            or (w_end - cur_start > 6.5)
        )
        if should_split:
            cue_end = max(cur_end, cur_start + 0.35)
            if w_start >= cur_start:
                cue_end = min(cue_end, w_start)
            cues.append((cur_start, max(cur_start, cue_end), " ".join(cur_words)))
            cur_start, cur_end, cur_words, cur_len = w_start, w_end, [word], len(word)
        else:
            cur_words.append(word)
            cur_end = max(cur_end, w_end)
            cur_len += 1 + len(word)

    if cur_words:
        cues.append((cur_start, max(cur_end, cur_start + 0.35), " ".join(cur_words)))
    return cues


def _cues_to_srt(cues: list[tuple[float, float, str]]) -> bytes:
    prepared: list[tuple[float, float, str]] = []
    for start_sec, end_sec, text in cues:
        wrapped = _wrap_subtitle_text(text)
        if not wrapped:
            continue
        prepared.append((max(0.0, float(start_sec)), max(0.0, float(end_sec)), wrapped))
    lines: list[str] = []
    for index, (start_sec, end_sec, wrapped) in enumerate(prepared, start=1):
        clamped_end = max(end_sec, start_sec + 0.3)
        if index < len(prepared):
            next_start = prepared[index][0]
            if next_start >= start_sec:
                clamped_end = min(clamped_end, next_start)
        start = _format_srt_seconds(start_sec)
        end = _format_srt_seconds(max(start_sec, clamped_end))
        lines.append(f"{index}\n{start} --> {end}\n{wrapped}\n")
    return "\n".join(lines).encode("utf-8")


def _segments_to_srt(segments: list[Any]) -> bytes:
    lines: list[str] = []
    index = 1
    for seg in segments:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        start = _format_srt_timestamp(getattr(seg, "t0", 0))
        end = _format_srt_timestamp(getattr(seg, "t1", 0))
        lines.append(f"{index}\n{start} --> {end}\n{text}\n")
        index += 1
    return "\n".join(lines).encode("utf-8")


def _verbose_json_to_srt(payload: bytes) -> bytes:
    """Convert an OpenAI/Groq ``verbose_json`` transcription response into SRT."""
    try:
        parsed = json.loads(payload.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise PluginError(
            INTERNAL, f"Whisper endpoint returned invalid verbose_json: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise PluginError(INTERNAL, "Whisper endpoint returned unexpected JSON payload")
    segments = parsed.get("segments")
    if isinstance(segments, list) and segments:
        cues: list[tuple[float, float, str]] = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            try:
                start_sec = float(seg.get("start", 0.0))
                end_sec = float(seg.get("end", start_sec))
            except (TypeError, ValueError):
                continue
            cues.append((start_sec, end_sec, text))
        if cues:
            return _cues_to_srt(cues)
    text = str(parsed.get("text") or "").strip()
    if not text:
        return b""
    try:
        duration = float(parsed.get("duration") or 2.0)
    except (TypeError, ValueError):
        duration = 2.0
    return _cues_to_srt([(0.0, max(0.5, duration), text)])


def _openai_v1_base(endpoint: str) -> str:
    clean = endpoint.rstrip("/")
    if clean.endswith("/v1"):
        return clean
    return f"{clean}/v1"


def _multipart_body(
    fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = "----BazarrWhisperPlugin" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in (fields or {}).items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    for name, file_info in (files or {}).items():
        filename, content, content_type = file_info
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type or PCM_MIME_TYPE}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(content or b"")
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _TrackingHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, lock: threading.Lock, holder: dict[str, Any]) -> None:
        super().__init__()
        self._lock = lock
        self._holder = holder

    def http_open(self, req: urllib.request.Request):
        def _factory(*args: Any, **kwargs: Any) -> http.client.HTTPConnection:
            conn = http.client.HTTPConnection(*args, **kwargs)
            with self._lock:
                self._holder["conn"] = conn
            return conn

        return self.do_open(_factory, req)


class _TrackingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, lock: threading.Lock, holder: dict[str, Any]) -> None:
        super().__init__()
        self._lock = lock
        self._holder = holder

    def https_open(self, req: urllib.request.Request):
        def _factory(*args: Any, **kwargs: Any) -> http.client.HTTPSConnection:
            conn = http.client.HTTPSConnection(*args, **kwargs)
            with self._lock:
                self._holder["conn"] = conn
            return conn

        return self.do_open(_factory, req)


def _response_socket(resp: Any) -> Any:
    raw = getattr(getattr(resp, "fp", None), "raw", None)
    return getattr(raw, "_sock", None)


def _abort_http_holder(conn_lock: threading.Lock, holder: dict[str, Any]) -> None:
    """Force-abort any in-flight HTTP connect/send/read without blocking on BufferedReader."""
    with conn_lock:
        conn = holder.get("conn")
        resp = holder.get("resp")
    sockets: list[Any] = []
    seen: set[int] = set()
    for sock in (
        getattr(conn, "sock", None),
        _response_socket(getattr(conn, "_HTTPConnection__response", None)),
        _response_socket(resp),
    ):
        if sock is not None and id(sock) not in seen:
            seen.add(id(sock))
            sockets.append(sock)
    for sock in sockets:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
    for target in (conn, resp):
        if target is not None:
            try:
                target.close()
            except Exception:
                pass


def _read_bounded_response(resp: Any, max_bytes: int = _MAX_RESPONSE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise PluginError(
                INTERNAL,
                f"Whisper server response exceeded {max_bytes // (1024 * 1024)} MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _reject_unsupported_translate_model(task: str, model: str) -> None:
    if task != "translate":
        return
    if "parakeet" in (model or "").lower():
        raise PluginError(
            INVALID_CONFIG,
            "Parakeet models support same-language transcription only and cannot translate "
            "audio directly to English. Select a Whisper model (such as Whisper Large-v3-Turbo "
            "or Large-v3) for direct translation, or transcribe in the source language and "
            "translate with AI Subtitle Translator.",
        )


def _validate_srt_response(content: bytes) -> None:
    text = (content or b"").decode("utf-8", errors="replace").strip()
    if not text:
        return
    if _SRT_TIMECODE_RE.search(text):
        return
    preview = text[:160].replace("\n", " ")
    raise PluginError(
        DEPENDENCY_UNAVAILABLE,
        f"Whisper server returned non-SRT output: {preview}",
    )


class WhisperHttpClient:
    def __init__(self, base_url: str, api_key: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": USER_AGENT}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _open_request(
        self,
        request: urllib.request.Request,
        *,
        timeout: int,
        ctx: Any = None,
    ) -> tuple[int, bytes, str]:
        host = (urllib.parse.urlsplit(request.full_url).hostname or "").lower()
        is_loopback = host in {"127.0.0.1", "localhost", "::1"}
        if ctx is None:
            opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if is_loopback
                else urllib.request.build_opener()
            )
            with opener.open(request, timeout=timeout) as response:  # noqa: S310
                return (
                    int(response.status),
                    _read_bounded_response(response),
                    response.headers.get("Content-Type", ""),
                )

        conn_lock = threading.Lock()
        holder: dict[str, Any] = {}
        done = threading.Event()
        cancelled_flag = threading.Event()
        result_box: dict[str, Any] = {}
        handlers: list[Any] = [
            _TrackingHTTPHandler(conn_lock, holder),
            _TrackingHTTPSHandler(conn_lock, holder),
        ]
        if is_loopback:
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)

        def _run() -> None:
            try:
                resp = opener.open(request, timeout=timeout)
                with conn_lock:
                    holder["resp"] = resp
                try:
                    result_box["value"] = (
                        int(resp.status),
                        _read_bounded_response(resp),
                        resp.headers.get("Content-Type", ""),
                    )
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            except BaseException as exc:
                result_box["error"] = exc
            finally:
                done.set()

        worker = threading.Thread(
            target=_run, name="whisper-http-request", daemon=True
        )
        worker.start()
        while not done.wait(timeout=0.25):
            if _ctx_is_cancelled(ctx):
                cancelled_flag.set()
                _abort_http_holder(conn_lock, holder)
                break
        done.wait(timeout=2.0)
        if cancelled_flag.is_set() or _ctx_is_cancelled(ctx):
            raise PluginError(CANCELLED, "WhisperAI request cancelled.")
        if "error" in result_box:
            raise result_box["error"]
        return result_box["value"]

    def get(
        self, url: str, timeout: int, *, ctx: Any = None
    ) -> tuple[int, bytes, str]:
        request = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            return self._open_request(request, timeout=timeout, ctx=ctx)
        except urllib.error.HTTPError as exc:
            body = exc.read() if hasattr(exc, "read") else b""
            return (
                int(exc.code),
                body,
                exc.headers.get("Content-Type", "") if exc.headers else "",
            )

    def post_empty(
        self, url: str, *, timeout: int, ctx: Any = None
    ) -> tuple[int, bytes, str]:
        request = urllib.request.Request(
            url, data=b"", headers=self._headers(), method="POST"
        )
        try:
            return self._open_request(request, timeout=timeout, ctx=ctx)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace").strip()
                if raw:
                    detail = raw[:400]
            except Exception:
                detail = ""
            raise PluginError(
                DEPENDENCY_UNAVAILABLE if exc.code >= 500 or exc.code == 404 else INTERNAL,
                f"Whisper server returned HTTP {exc.code}"
                + (f": {detail}" if detail else "."),
            ) from exc
        except PluginError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                _friendly_connection_error(self.base_url, exc),
            ) from exc

    def post_multipart(
        self,
        url: str,
        *,
        query: dict[str, str] | None = None,
        fields: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]],
        timeout: int,
        ctx: Any = None,
    ) -> tuple[bytes, str]:
        full_url = url
        if query:
            encoded = urllib.parse.urlencode(query)
            if encoded:
                full_url = f"{full_url}?{encoded}"
        body, content_type = _multipart_body(fields or {}, files)
        request = urllib.request.Request(
            full_url,
            data=body,
            headers=self._headers({"Content-Type": content_type}),
            method="POST",
        )
        try:
            _status, payload, resp_ct = self._open_request(
                request, timeout=timeout, ctx=ctx
            )
            return payload, resp_ct
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace").strip()
                if raw:
                    detail = raw[:400]
            except Exception:
                detail = ""
            if exc.code in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED,
                    f"Whisper server rejected credentials (HTTP {exc.code}).",
                ) from exc
            raise PluginError(
                DEPENDENCY_UNAVAILABLE if exc.code >= 500 else INTERNAL,
                f"Whisper server returned HTTP {exc.code}"
                + (f": {detail}" if detail else "."),
            ) from exc
        except PluginError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                _friendly_connection_error(self.base_url, exc),
            ) from exc


def _ffprobe_path(ffmpeg_path: str) -> str:
    directory, filename = os.path.split(str(ffmpeg_path))
    executable = "ffprobe.exe" if filename.lower().endswith(".exe") else "ffprobe"
    return os.path.join(directory, executable) if directory else executable


def _audio_stream_index(
    path: str,
    ffmpeg_path: str,
    audio_stream_language: str,
    timeout_seconds: int,
    *,
    ctx: Any = None,
) -> int:
    _check_cancelled(ctx)
    ffprobe_bin = _ffprobe_path(ffmpeg_path)
    command = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index:stream_tags=language",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=int(timeout_seconds),
        )
    except FileNotFoundError as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, f"ffprobe binary not found at {ffprobe_bin!r}."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, "ffprobe timed out while inspecting audio streams."
        ) from exc
    except OSError as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, f"Failed to execute ffprobe at {ffprobe_bin!r}: {exc}"
        ) from exc
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise PluginError(
            INTERNAL, message or "ffprobe failed to inspect audio streams."
        )
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginError(INTERNAL, "ffprobe returned invalid JSON.") from exc
    requested = normalize_language(audio_stream_language)
    for stream in payload.get("streams") or []:
        tags = stream.get("tags") if isinstance(stream, dict) else {}
        if normalize_language((tags or {}).get("language")) == requested:
            return int(stream["index"])
    raise PluginError(
        INTERNAL,
        f"No {LANGUAGE_NAMES.get(requested or '', requested or 'matching')} audio stream found.",
    )


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _format_clock(seconds: float) -> str:
    total = max(0, round(float(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _parse_ffmpeg_hms(match: re.Match[str]) -> float:
    return (
        int(match.group(1)) * 3600.0
        + int(match.group(2)) * 60.0
        + float(match.group(3))
    )


def _read_pipe_chunk(pipe: Any, size: int) -> bytes:
    read1 = getattr(pipe, "read1", None)
    if callable(read1):
        return read1(size)
    return pipe.read(size)


def _emit_extract_progress(
    ctx: Any,
    elapsed_sec: float,
    duration_sec: float | None,
    meta: dict[str, float | None],
) -> None:
    if duration_sec is not None and duration_sec > 0:
        meta["duration_sec"] = duration_sec
    effective_duration = meta.get("duration_sec")
    span = _PROGRESS_EXTRACT_END - _PROGRESS_EXTRACT_START
    if effective_duration and effective_duration > 0:
        ratio = max(0.0, min(1.0, elapsed_sec / effective_duration))
        pct = round(ratio * 100)
        done = _PROGRESS_EXTRACT_START + round(ratio * span)
        _report_progress(
            ctx,
            done,
            _PROGRESS_TOTAL,
            f"Extracting audio with ffmpeg ({pct}%)",
        )
    elif elapsed_sec > 0:
        ratio = elapsed_sec / (elapsed_sec + 300.0)
        done = _PROGRESS_EXTRACT_START + round(ratio * max(1, span - 10))
        _report_progress(
            ctx,
            done,
            _PROGRESS_TOTAL,
            f"Extracting audio with ffmpeg ({_format_clock(elapsed_sec)})",
        )


def _safe_extract_callback(
    callback: Any, elapsed_sec: float, duration_sec: float | None
) -> None:
    with contextlib.suppress(Exception):
        callback(elapsed_sec, duration_sec)


def extract_audio(
    path: str,
    ffmpeg_path: str,
    *,
    audio_stream_language: str | None = None,
    timeout_seconds: int = 120,
    max_duration_seconds: int | None = None,
    output_format: str = "pcm",
    ctx: Any = None,
    on_progress: Any = None,
) -> bytes:
    _check_cancelled(ctx)
    command = [str(ffmpeg_path), "-nostdin", "-i", str(path)]
    if audio_stream_language:
        stream_index = _audio_stream_index(
            path, ffmpeg_path, audio_stream_language, timeout_seconds, ctx=ctx
        )
        command.extend(["-map", f"0:{stream_index}"])
    command.append("-vn")
    if output_format == "pcm":
        command.extend(
            ["-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000"]
        )
    else:
        _, _, codec_args = AUDIO_FORMAT_SPECS.get(
            output_format, AUDIO_FORMAT_SPECS["flac"]
        )
        command.extend(["-ac", "1", "-ar", "16000", *codec_args])
    if max_duration_seconds:
        command.extend(["-t", str(int(max_duration_seconds))])
    command.append("-")
    _check_cancelled(ctx)
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, f"ffmpeg binary not found at {ffmpeg_path!r}."
        ) from exc
    except OSError as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, f"Failed to execute ffmpeg at {ffmpeg_path!r}: {exc}"
        ) from exc

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    progress_lock = threading.Lock()
    progress_state: dict[str, float | None] = {
        "duration_sec": None,
        "last_elapsed": -1.0,
        "last_ts": 0.0,
    }

    def _maybe_report(elapsed_sec: float, duration_sec: float | None) -> None:
        if on_progress is None:
            return
        now = time.monotonic()
        with progress_lock:
            if duration_sec is not None and duration_sec > 0:
                if max_duration_seconds:
                    duration_sec = min(duration_sec, float(max_duration_seconds))
                progress_state["duration_sec"] = duration_sec
            known_dur = progress_state["duration_sec"]
            last_elapsed = float(progress_state["last_elapsed"] or -1.0)
            last_ts = float(progress_state["last_ts"] or 0.0)
            if elapsed_sec <= last_elapsed:
                return
            if now - last_ts < 0.15 and (known_dur is None or elapsed_sec < known_dur):
                return
            progress_state["last_elapsed"] = elapsed_sec
            progress_state["last_ts"] = now
        _safe_extract_callback(on_progress, elapsed_sec, known_dur)

    def _drain_stdout(pipe: Any) -> None:
        total = 0
        try:
            with contextlib.suppress(OSError, ValueError):
                while True:
                    chunk = pipe.read(65536)
                    if not chunk:
                        break
                    stdout_chunks.append(chunk)
                    total += len(chunk)
                    if output_format == "pcm" and on_progress is not None:
                        _maybe_report(total / 32000.0, None)
        finally:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()

    def _drain_stderr(pipe: Any) -> None:
        total = 0
        max_bytes = 1024 * 1024
        tail = ""
        try:
            with contextlib.suppress(OSError, ValueError):
                while True:
                    chunk = _read_pipe_chunk(pipe, 4096)
                    if not chunk:
                        break
                    if total < max_bytes:
                        stderr_chunks.append(chunk[: max_bytes - total])
                    total += len(chunk)
                    if on_progress is not None:
                        tail = (tail + chunk.decode("utf-8", errors="replace"))[-4096:]
                        dur_val: float | None = None
                        if progress_state["duration_sec"] is None:
                            dur_match = _FFMPEG_DURATION_RE.search(tail)
                            if dur_match is not None:
                                dur_val = _parse_ffmpeg_hms(dur_match)
                        last_time_match = None
                        for match in _FFMPEG_TIME_RE.finditer(tail):
                            last_time_match = match
                        if last_time_match is not None:
                            _maybe_report(_parse_ffmpeg_hms(last_time_match), dur_val)
                        elif dur_val is not None:
                            with progress_lock:
                                if max_duration_seconds:
                                    dur_val = min(dur_val, float(max_duration_seconds))
                                progress_state["duration_sec"] = dur_val
                        tail = tail[-256:]
        finally:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()

    t_out = threading.Thread(target=_drain_stdout, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    try:
        while proc.poll() is None:
            if ctx is not None and getattr(ctx, "is_cancelled", False):
                _terminate_process(proc)
                raise PluginError(CANCELLED, "Whisper transcription was cancelled.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process(proc)
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE, "ffmpeg timed out while extracting audio."
                )
            try:
                proc.wait(timeout=min(0.2, remaining))
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        if proc.poll() is None:
            _terminate_process(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    _check_cancelled(ctx)
    if proc.returncode != 0:
        message = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        raise PluginError(INTERNAL, message or "ffmpeg failed to extract audio.")
    output = b"".join(stdout_chunks)
    stdout_chunks.clear()
    if on_progress is not None:
        final_dur = progress_state["duration_sec"]
        if final_dur is None and output_format == "pcm" and output:
            final_dur = len(output) / 32000.0
        if final_dur and final_dur > 0:
            _safe_extract_callback(on_progress, final_dur, final_dur)
    return output


def probe_ffmpeg_version(ffmpeg_path: str, timeout: int = 10) -> str | None:
    try:
        result = subprocess.run(
            [str(ffmpeg_path), "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    first_line = result.stdout.decode("utf-8", errors="replace").splitlines()
    return first_line[0].strip() if first_line else "ffmpeg"


def plan_transcription(
    audio_languages: list[str],
    target_language: str,
    detected_language: str | None = None,
) -> dict[str, Any] | None:
    requested = normalize_language(target_language)
    if requested not in ALPHA3_TO_ALPHA2:
        return None
    normalized_audio: list[tuple[str, str]] = []
    for raw in audio_languages or []:
        norm = normalize_language(raw)
        if norm:
            normalized_audio.append((str(raw), norm))
    if not normalized_audio and detected_language:
        norm_det = normalize_language(detected_language)
        if norm_det:
            normalized_audio.append((norm_det, norm_det))
    if not normalized_audio:
        return {
            "task": "transcribe",
            "input_language": requested,
            "output_language": requested,
            "audio_stream_language": None,
        }
    for original, normalized in normalized_audio:
        if normalized == requested:
            return {
                "task": "transcribe",
                "input_language": normalized,
                "output_language": requested,
                "audio_stream_language": original if len(normalized_audio) > 1 else None,
            }
    source = normalized_audio[0]
    if requested == "eng":
        return {
            "task": "translate",
            "input_language": source[1],
            "output_language": "eng",
            "audio_stream_language": source[0] if len(normalized_audio) > 1 else None,
        }
    return {
        "task": "transcribe",
        "input_language": source[1],
        "output_language": source[1],
        "audio_stream_language": source[0] if len(normalized_audio) > 1 else None,
    }


def _ctx_is_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_cancelled = getattr(ctx, "is_cancelled", None)
    if is_cancelled is not None:
        return bool(is_cancelled() if callable(is_cancelled) else is_cancelled)
    cancelled = getattr(ctx, "cancelled", False)
    is_set = getattr(cancelled, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(cancelled)


def _check_cancelled(ctx: Any) -> None:
    if _ctx_is_cancelled(ctx):
        raise PluginError(CANCELLED, "Whisper transcription was cancelled.")


def _report_progress(ctx: Any, done: int, total: int, message: str) -> None:
    if ctx is not None and hasattr(ctx, "progress"):
        try:
            ctx.progress(done, total, message=message)
        except TypeError:
            ctx.progress(done, total)


def _report_heartbeat(ctx: Any) -> None:
    if ctx is not None and hasattr(ctx, "heartbeat"):
        with contextlib.suppress(Exception):
            ctx.heartbeat()


class _RemoteProgressTicker:
    """Emit bounded elapsed progress updates while waiting on a remote/GPU HTTP request."""

    def __init__(
        self,
        ctx: Any,
        *,
        label: str,
        start_done: int = _PROGRESS_REMOTE_START,
        end_done: int = 900,
        duration_sec: float | None = None,
        expected_rtf: float = 10.0,
        interval: float | None = None,
    ) -> None:
        self._ctx = ctx
        self._label = label
        self._start_done = start_done
        self._end_done = end_done
        self._duration_sec = (
            float(duration_sec) if (duration_sec and duration_sec > 0) else None
        )
        self._expected_rtf = max(1.0, float(expected_rtf))
        self._interval = max(
            0.01,
            float(_REMOTE_PROGRESS_INTERVAL if interval is None else interval),
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _expected_seconds(self) -> float:
        if self._duration_sec is not None:
            return max(5.0, self._duration_sec / self._expected_rtf)
        return 45.0

    def _tick_loop(self) -> None:
        started = time.monotonic()
        expected = self._expected_seconds()
        span = max(1, self._end_done - self._start_done)
        while not self._stop.wait(timeout=self._interval):
            if _ctx_is_cancelled(self._ctx):
                return
            elapsed = max(1, round(time.monotonic() - started))
            ratio = min(0.95, elapsed / (elapsed + expected))
            done = self._start_done + round(ratio * span)
            pct = round(ratio * 100)
            if self._duration_sec is not None:
                msg = (
                    f"{self._label} ({pct}%, {elapsed}s elapsed, "
                    f"{_format_clock(self._duration_sec)} audio)"
                )
            else:
                msg = f"{self._label} ({elapsed}s elapsed)"
            _report_progress(self._ctx, done, _PROGRESS_TOTAL, msg)

    def __enter__(self):
        if self._ctx is not None and hasattr(self._ctx, "progress"):
            self._thread = threading.Thread(
                target=self._tick_loop,
                name="whisper-remote-progress",
                daemon=True,
            )
            self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _extract_models_from_openai_payload(payload: Any) -> list[dict[str, str]]:
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    discovered: list[str] = []
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            model_id = entry["id"].strip()
            if model_id and model_id not in discovered:
                discovered.append(model_id)
    whisper_first = sorted(
        discovered,
        key=lambda m: (
            0 if ("whisper" in m.lower() or "asr" in m.lower()) else 1,
            m.lower(),
        ),
    )
    return [{"value": m, "label": m} for m in whisper_first]


class LocalWhisperEngine:
    """In-worker whisper.cpp engine backed by pywhispercpp."""

    def __init__(self, models_dir: Path | None = None):
        self.models_dir = models_dir or _models_dir()
        self._cached_model_key: tuple[str, int, int, int] | None = None
        self._cached_model: Any = None

    def _clear_model_cache(self) -> None:
        self._cached_model_key = None
        self._cached_model = None

    def available_info(self) -> dict[str, Any]:
        try:
            import pywhispercpp  # noqa: F401
            from pywhispercpp import model as pw_model
        except ImportError as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                "Built-in whisper.cpp engine (pywhispercpp) is not installed in this plugin environment.",
            ) from exc
        return {
            "engine": "whisper.cpp (pywhispercpp)",
            "version": getattr(pw_model, "__version__", "1.5.1"),
            "cpu_count": os.cpu_count() or 1,
        }

    def model_path(self, model_name: str, custom_model_path: str = "") -> Path:
        if custom_model_path:
            return Path(custom_model_path)
        return _local_model_path(self.models_dir, model_name)

    def vad_model_path(self) -> Path:
        return _ensure_managed_path_safe(
            self.models_dir / "vad" / SILERO_VAD_FILENAME,
            self.models_dir,
            "Silero VAD model",
        )

    def vad_downloaded(self) -> bool:
        try:
            path = self.vad_model_path()
        except PluginError:
            return False
        return _is_safe_managed_file(path, self.models_dir)

    def ensure_vad_model(self, ctx: Any = None) -> Path:
        path = self.vad_model_path()
        if _is_safe_managed_file(path, self.models_dir) and _has_valid_ggml_magic(path):
            return path
        _report_progress(ctx, 1, 2, "Downloading Silero VAD model")
        _download_file_verified(
            SILERO_VAD_URL,
            path,
            expected_sha256=SILERO_VAD_SHA256,
            timeout=120,
            ctx=ctx,
            validate_ggml_magic=True,
            progress_label="Downloading Silero VAD model",
        )
        _report_progress(ctx, 2, 2, "Silero VAD model ready")
        return path

    def list_models(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        custom_dir = self.models_dir / "custom"
        if custom_dir.is_dir() and not custom_dir.is_symlink():
            for file_path in sorted(custom_dir.glob("*.bin")):
                if not _is_safe_managed_file(file_path, self.models_dir):
                    continue
                stem = file_path.stem
                model_id = f"{CUSTOM_MODEL_PREFIX}{stem}"
                if not _is_valid_custom_model_id(model_id):
                    continue
                size_bytes = file_path.stat().st_size
                size_mb = max(1, round(size_bytes / (1024 * 1024)))
                results.append(
                    {
                        "value": model_id,
                        "label": f"{stem} (~{size_mb} MB) - Custom GGML model (Downloaded)",
                        "approx_size": f"{size_mb} MB",
                        "note": "Custom GGML model",
                        "recommended": False,
                        "downloaded": True,
                        "custom": True,
                        "size_bytes": size_bytes,
                    }
                )
        curated_names = {entry["value"] for entry in LOCAL_GGML_MODELS}
        for entry in LOCAL_GGML_MODELS:
            name = entry["value"]
            try:
                path = self.model_path(name)
                downloaded = _is_safe_managed_file(path, self.models_dir)
            except PluginError:
                downloaded = False
                path = None
            size_bytes = path.stat().st_size if (downloaded and path is not None) else None
            suffix = " (Downloaded)" if downloaded else ""
            label = f"{name} ({entry['approx_size']}) - {entry['note']}{suffix}"
            results.append(
                {
                    "value": name,
                    "label": label,
                    "approx_size": entry["approx_size"],
                    "note": entry["note"],
                    "recommended": bool(entry.get("recommended", False)),
                    "downloaded": downloaded,
                    "custom": False,
                    "size_bytes": size_bytes,
                }
            )
        # Preserve visibility of any previously downloaded legacy GGML models on disk.
        for legacy_name in sorted(LOCAL_MODEL_NAMES - curated_names):
            try:
                path = self.model_path(legacy_name)
                downloaded = _is_safe_managed_file(path, self.models_dir)
            except PluginError:
                downloaded = False
                path = None
            if downloaded and path is not None:
                size_bytes = path.stat().st_size
                size_mb = max(1, round(size_bytes / (1024 * 1024)))
                results.append(
                    {
                        "value": legacy_name,
                        "label": f"{legacy_name} (~{size_mb} MB) - Downloaded legacy GGML model",
                        "approx_size": f"{size_mb} MB",
                        "note": "Downloaded legacy GGML model",
                        "recommended": False,
                        "downloaded": True,
                        "custom": False,
                        "size_bytes": size_bytes,
                    }
                )
        return results

    def download_model(
        self, model_name: str, *, custom_name: str | None = None, ctx: Any = None
    ) -> dict[str, Any]:
        cleaned = str(model_name or "").strip()
        if cleaned == SILERO_VAD_MODEL_ID:
            target = self.ensure_vad_model(ctx=ctx)
            size_bytes = target.stat().st_size if _is_safe_managed_file(target, self.models_dir) else 0
            return {
                "model": SILERO_VAD_MODEL_ID,
                "path": str(target),
                "size_bytes": size_bytes,
                "downloaded": size_bytes > 0,
            }
        if cleaned.startswith("https://"):
            url_path = urllib.parse.unquote(urllib.parse.urlsplit(cleaned).path)
            fallback_name = Path(url_path).name or "custom-whisper"
            stem = _safe_custom_stem(custom_name or fallback_name)
            model_id = f"{CUSTOM_MODEL_PREFIX}{stem}"
            target = _ensure_managed_path_safe(
                self.models_dir / "custom" / f"{stem}.bin",
                self.models_dir,
                "custom model",
            )
            _report_progress(ctx, 1, 2, f"Downloading custom GGML model {stem}")
            size_bytes = _download_file_verified(
                cleaned,
                target,
                expected_sha256=None,
                timeout=1800,
                ctx=ctx,
                validate_ggml_magic=True,
                progress_label=f"Downloading custom GGML model {stem}",
            )
            self._clear_model_cache()
            _report_progress(ctx, 2, 2, f"Custom model {stem} ready")
            return {
                "model": model_id,
                "path": str(target),
                "size_bytes": size_bytes,
                "downloaded": size_bytes > 0,
            }

        target = self.model_path(cleaned)
        _check_cancelled(ctx)
        if not (_is_safe_managed_file(target, self.models_dir) and _has_valid_ggml_magic(target)):
            self.models_dir.mkdir(parents=True, exist_ok=True)
            url = f"{WHISPER_CPP_MODEL_BASE_URL}/ggml-{cleaned}.bin"
            expected_sha = LOCAL_GGML_MODEL_SHA256.get(cleaned)
            _report_progress(ctx, 1, 2, f"Downloading Whisper model {cleaned}")
            _download_file_verified(
                url,
                target,
                expected_sha256=expected_sha,
                timeout=1800,
                ctx=ctx,
                validate_ggml_magic=True,
                progress_label=f"Downloading Whisper model {cleaned}",
            )
            self._clear_model_cache()
        size_bytes = target.stat().st_size if _is_safe_managed_file(target, self.models_dir) else 0
        _report_progress(ctx, 2, 2, f"Model {cleaned} ready")
        return {
            "model": cleaned,
            "path": str(target),
            "size_bytes": size_bytes,
            "downloaded": size_bytes > 0,
        }

    def delete_model(self, model_name: str) -> dict[str, Any]:
        cleaned = str(model_name or "").strip()
        if cleaned == SILERO_VAD_MODEL_ID:
            target = self.vad_model_path()
        else:
            target = self.model_path(cleaned)
        _ensure_managed_path_safe(target, self.models_dir)
        existed = target.is_file() and not target.is_symlink()
        if existed:
            target.unlink()
            self._clear_model_cache()
        return {"model": cleaned, "deleted": existed}

    def _load_model(
        self,
        model_name: str,
        threads: int,
        *,
        beam_size: int = 5,
        custom_model_path: str = "",
        ctx: Any = None,
    ):
        if custom_model_path:
            target = _validate_custom_model_file(custom_model_path)
            model_arg = str(target)
        elif model_name.startswith(CUSTOM_MODEL_PREFIX):
            target = self.model_path(model_name)
            if not _is_safe_managed_file(target, self.models_dir):
                raise PluginError(
                    INVALID_CONFIG,
                    f"Custom GGML model '{model_name}' is not downloaded.",
                )
            if target.suffix.lower() not in VALID_GGML_EXTENSIONS or not _has_valid_ggml_magic(target):
                raise PluginError(
                    INVALID_CONFIG,
                    f"Custom GGML model '{model_name}' is not a valid GGML/GGUF file.",
                )
            model_arg = str(target)
        else:
            target = self.model_path(model_name)
            if not (_is_safe_managed_file(target, self.models_dir) and _has_valid_ggml_magic(target)):
                self.download_model(model_name, ctx=ctx)
            _ensure_managed_path_safe(target, self.models_dir, "Whisper model")
            if not _has_valid_ggml_magic(target):
                raise PluginError(
                    INVALID_CONFIG,
                    f"Whisper model '{model_name}' is not a valid GGML/GGUF file.",
                )
            model_arg = str(target)

        sampling_strategy = 1 if int(beam_size) > 1 else 0
        stat = target.stat()
        cache_key = (model_arg, sampling_strategy, stat.st_mtime_ns, stat.st_size)
        if self._cached_model is not None and self._cached_model_key == cache_key:
            return self._cached_model

        try:
            from pywhispercpp.model import Model
        except ImportError as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                "pywhispercpp is not installed in this plugin environment.",
            ) from exc
        model_kwargs: dict[str, Any] = {
            "models_dir": str(self.models_dir),
            "params_sampling_strategy": sampling_strategy,
            "redirect_whispercpp_logs_to": None,
            "n_threads": threads,
            "print_progress": False,
        }
        if sampling_strategy == 1:
            model_kwargs["beam_search"] = {
                "beam_size": int(beam_size),
                "patience": -1.0,
            }
        model = Model(model_arg, **model_kwargs)
        self._cached_model_key = cache_key
        self._cached_model = model
        return model

    def detect_language(
        self,
        pcm_bytes: bytes,
        *,
        model_name: str,
        custom_model_path: str = "",
        threads: int,
        beam_size: int = 5,
        ctx: Any = None,
    ) -> str | None:
        import numpy as np

        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        del pcm_bytes
        if audio.size == 0:
            return None
        audio /= 32768.0
        model = self._load_model(
            model_name,
            threads,
            beam_size=beam_size,
            custom_model_path=custom_model_path,
            ctx=ctx,
        )
        (detected, _prob), _ = model.auto_detect_language(audio, n_threads=threads)
        return normalize_language(detected)

    def transcribe(
        self,
        pcm_bytes: bytes,
        *,
        model_name: str,
        custom_model_path: str = "",
        language_alpha2: str | None,
        translate: bool,
        threads: int,
        beam_size: int = 5,
        initial_prompt: str,
        temperature: float | None,
        word_timestamps: bool,
        vad_filter: bool = False,
        ctx: Any = None,
    ) -> bytes:
        import numpy as np

        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        del pcm_bytes
        if audio.size == 0:
            return b""
        audio /= 32768.0
        total_seconds = max(0.0, audio.size / 16000.0)
        vad_path: Path | None = None
        if vad_filter:
            vad_path = self.ensure_vad_model(ctx=ctx)
            _report_progress(
                ctx,
                _PROGRESS_VAD_START + 20,
                _PROGRESS_TOTAL,
                "Running Silero VAD speech segmentation",
            )
        model = self._load_model(
            model_name,
            threads,
            beam_size=beam_size,
            custom_model_path=custom_model_path,
            ctx=ctx,
        )
        seg_state: dict[str, Any] = {"count": 0, "last_hb": time.monotonic()}

        def _on_new_segment(segment: Any) -> None:
            with contextlib.suppress(Exception):
                seg_state["count"] += 1
                seg_state["last_hb"] = time.monotonic()
                seg_end_sec = max(0.0, float(getattr(segment, "t1", 0) or 0) / 100.0)
                if total_seconds > 0:
                    ratio = max(0.0, min(1.0, seg_end_sec / total_seconds))
                    pct = round(ratio * 100)
                    done = _PROGRESS_TRANSCRIBE_START + round(
                        ratio * (_PROGRESS_TRANSCRIBE_END - _PROGRESS_TRANSCRIBE_START)
                    )
                    msg = (
                        f"Transcribing segment {seg_state['count']} "
                        f"({_format_clock(seg_end_sec)} / {_format_clock(total_seconds)}, {pct}%)"
                    )
                else:
                    done = _PROGRESS_TRANSCRIBE_START
                    msg = f"Transcribing segment {seg_state['count']}"
                _report_progress(ctx, done, _PROGRESS_TOTAL, msg)

        def _abort_callback() -> bool:
            if _ctx_is_cancelled(ctx):
                return True
            now = time.monotonic()
            if now - seg_state["last_hb"] >= 10.0:
                seg_state["last_hb"] = now
                _report_heartbeat(ctx)
            return False

        kwargs: dict[str, Any] = {
            "n_threads": threads,
            "translate": bool(translate),
            "print_progress": False,
            "token_timestamps": bool(word_timestamps),
            "vad": vad_path is not None,
            "new_segment_callback": _on_new_segment,
            "abort_callback": _abort_callback,
        }
        if int(beam_size) > 1:
            kwargs["beam_search"] = {
                "beam_size": int(beam_size),
                "patience": -1.0,
            }
        if language_alpha2:
            kwargs["language"] = language_alpha2
        else:
            kwargs["language"] = ""
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt
        else:
            kwargs["initial_prompt"] = None
        if temperature is not None:
            kwargs["temperature"] = float(temperature)
        if vad_path is not None:
            kwargs["vad_model_path"] = str(vad_path)
        segments = model.transcribe(audio, **kwargs)
        _check_cancelled(ctx)
        _report_progress(
            ctx, _PROGRESS_POSTPROCESS, _PROGRESS_TOTAL, "Formatting SRT subtitles"
        )
        return _segments_to_srt(segments)


class LocalParakeetEngine:
    """In-worker NVIDIA Parakeet TDT 0.6B v3 engine backed by sherpa-onnx."""

    def __init__(self, models_dir: Path | None = None):
        self.models_dir = models_dir or _models_dir()

    def available_info(self) -> dict[str, Any]:
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                "Built-in Parakeet engine (sherpa-onnx) is not installed in this plugin environment.",
            ) from exc
        return {
            "engine": "NVIDIA Parakeet TDT v3 (sherpa-onnx)",
            "version": str(getattr(sherpa_onnx, "__version__", "2.0.4")),
            "cpu_count": os.cpu_count() or 1,
        }

    def model_dir(self, model_name: str = DEFAULT_LOCAL_PARAKEET_MODEL) -> Path:
        if model_name not in PARAKEET_MODELS:
            raise PluginError(
                INVALID_CONFIG,
                f"Unsupported Parakeet model: {model_name}",
            )
        return _ensure_managed_path_safe(
            self.models_dir / "parakeet" / model_name,
            self.models_dir,
            "Parakeet model",
        )

    def vad_model_path(self) -> Path:
        return _ensure_managed_path_safe(
            self.models_dir / "vad" / SILERO_VAD_ONNX_FILENAME,
            self.models_dir,
            "Silero VAD ONNX model",
        )

    def vad_downloaded(self) -> bool:
        try:
            path = self.vad_model_path()
        except PluginError:
            return False
        return _is_safe_managed_file(path, self.models_dir)

    def model_downloaded(self, model_name: str = DEFAULT_LOCAL_PARAKEET_MODEL) -> tuple[bool, int]:
        spec = PARAKEET_MODELS.get(model_name)
        if not spec:
            return (False, 0)
        try:
            folder = self.model_dir(model_name)
        except PluginError:
            return (False, 0)
        total = 0
        for filename, _url, _sha in spec["files"]:
            fp = folder / filename
            if not _is_safe_managed_file(fp, self.models_dir):
                return (False, 0)
            total += fp.stat().st_size
        return (True, total)

    def ensure_vad_model(self, ctx: Any = None) -> Path:
        path = self.vad_model_path()
        if _is_safe_managed_file(path, self.models_dir):
            return path
        _report_progress(ctx, 1, 2, "Downloading Silero VAD ONNX model")
        _download_file_verified(
            SILERO_VAD_ONNX_URL,
            path,
            expected_sha256=SILERO_VAD_ONNX_SHA256,
            timeout=120,
            ctx=ctx,
            progress_label="Downloading Silero VAD ONNX model",
        )
        _report_progress(ctx, 2, 2, "Silero VAD ONNX model ready")
        return path

    def list_models(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for name, spec in PARAKEET_MODELS.items():
            downloaded, size_bytes = self.model_downloaded(name)
            suffix = " (Downloaded)" if downloaded else ""
            results.append(
                {
                    "value": name,
                    "label": f"{name} ({spec['approx_size']}) - {spec['note']}{suffix}",
                    "approx_size": spec["approx_size"],
                    "note": spec["note"],
                    "recommended": bool(spec.get("recommended", False)),
                    "downloaded": downloaded,
                    "custom": False,
                    "size_bytes": size_bytes if downloaded else None,
                }
            )
        return results

    def download_model(
        self, model_name: str = DEFAULT_LOCAL_PARAKEET_MODEL, *, ctx: Any = None
    ) -> dict[str, Any]:
        cleaned = str(model_name or DEFAULT_LOCAL_PARAKEET_MODEL).strip()
        if cleaned == SILERO_VAD_ONNX_MODEL_ID:
            target = self.ensure_vad_model(ctx=ctx)
            size_bytes = target.stat().st_size if _is_safe_managed_file(target, self.models_dir) else 0
            return {
                "model": SILERO_VAD_ONNX_MODEL_ID,
                "path": str(target),
                "size_bytes": size_bytes,
                "downloaded": size_bytes > 0,
            }
        spec = PARAKEET_MODELS.get(cleaned)
        if not spec:
            raise PluginError(INVALID_CONFIG, f"Unsupported Parakeet model: {cleaned}")
        folder = self.model_dir(cleaned)
        folder.mkdir(parents=True, exist_ok=True)
        files = spec["files"]
        total_steps = len(files)
        total_bytes = 0
        for idx, (filename, url, expected_sha) in enumerate(files, start=1):
            _check_cancelled(ctx)
            dest = _ensure_managed_path_safe(
                folder / filename, self.models_dir, "Parakeet model file"
            )
            if _is_safe_managed_file(dest, self.models_dir):
                total_bytes += dest.stat().st_size
                continue
            _report_progress(
                ctx, idx, total_steps, f"Downloading Parakeet file {filename} ({idx}/{total_steps})"
            )
            total_bytes += _download_file_verified(
                url,
                dest,
                expected_sha256=expected_sha,
                timeout=1800,
                ctx=ctx,
                progress_label=f"Downloading Parakeet file {filename} ({idx}/{total_steps})",
            )
        return {
            "model": cleaned,
            "path": str(folder),
            "size_bytes": total_bytes,
            "downloaded": total_bytes > 0,
        }

    def delete_model(self, model_name: str) -> dict[str, Any]:
        cleaned = str(model_name or "").strip()
        if cleaned == SILERO_VAD_ONNX_MODEL_ID:
            target = self.vad_model_path()
            _ensure_managed_path_safe(target, self.models_dir, "Silero VAD ONNX model")
            existed = target.is_file() and not target.is_symlink()
            if existed:
                target.unlink()
            return {"model": cleaned, "deleted": existed}
        folder = self.model_dir(cleaned)
        _ensure_managed_path_safe(folder, self.models_dir, "Parakeet model")
        existed = folder.is_dir() and not folder.is_symlink()
        if existed:
            shutil.rmtree(folder, ignore_errors=True)
        return {"model": cleaned, "deleted": existed}

    def _create_recognizer(
        self, model_name: str, threads: int, *, ctx: Any = None
    ):
        downloaded, _ = self.model_downloaded(model_name)
        if not downloaded:
            self.download_model(model_name, ctx=ctx)
        folder = self.model_dir(model_name)
        for filename in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
            _ensure_managed_path_safe(folder / filename, self.models_dir, "Parakeet model file")
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                "sherpa-onnx is not installed in this plugin environment.",
            ) from exc
        return sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(folder / "encoder.int8.onnx"),
            decoder=str(folder / "decoder.int8.onnx"),
            joiner=str(folder / "joiner.int8.onnx"),
            tokens=str(folder / "tokens.txt"),
            num_threads=threads,
            provider="cpu",
            debug=False,
            decoding_method="greedy_search",
            model_type="nemo_transducer",
        )

    def _segment_audio(
        self, audio: Any, *, sample_rate: int, vad_filter: bool, ctx: Any = None
    ):
        if not vad_filter:
            chunk_samples = sample_rate * 20
            for offset in range(0, len(audio), chunk_samples):
                _check_cancelled(ctx)
                if offset < len(audio):
                    yield (offset / sample_rate, audio[offset : offset + chunk_samples])
            return

        vad_path = self.ensure_vad_model(ctx=ctx)
        import numpy as np
        import sherpa_onnx

        _report_progress(
            ctx,
            _PROGRESS_VAD_START,
            _PROGRESS_TOTAL,
            "Running Silero VAD speech segmentation",
        )

        vad_config = sherpa_onnx.VadModelConfig()
        vad_config.silero_vad.model = str(vad_path)
        vad_config.silero_vad.threshold = 0.5
        vad_config.silero_vad.min_silence_duration = 0.35
        vad_config.silero_vad.min_speech_duration = 0.25
        vad_config.silero_vad.max_speech_duration = 15.0
        vad_config.silero_vad.window_size = 512
        vad_config.sample_rate = sample_rate
        vad = sherpa_onnx.VoiceActivityDetector(vad_config, buffer_size_in_seconds=60)

        window_size = 512
        offset = 0
        total = len(audio)
        window_count = 0
        last_vad_pct = -1
        vad_span = _PROGRESS_VAD_END - _PROGRESS_VAD_START - 5
        while offset < total:
            if window_count % 32 == 0:
                _check_cancelled(ctx)
            chunk = audio[offset : offset + window_size]
            if len(chunk) < window_size:
                break
            vad.accept_waveform(chunk)
            offset += window_size
            window_count += 1
            if total > 0 and window_count % 128 == 0:
                vad_ratio = min(1.0, offset / float(total))
                vad_pct = round(vad_ratio * 100)
                if vad_pct != last_vad_pct:
                    last_vad_pct = vad_pct
                    done = _PROGRESS_VAD_START + round(vad_ratio * vad_span)
                    _report_progress(
                        ctx,
                        done,
                        _PROGRESS_TOTAL,
                        f"Running Silero VAD speech segmentation ({vad_pct}%)",
                    )
            while not vad.empty():
                _check_cancelled(ctx)
                seg = vad.front
                start_sec = seg.start / sample_rate
                seg_samples = np.asarray(seg.samples, dtype=np.float32)
                vad.pop()
                yield (start_sec, seg_samples)
        _check_cancelled(ctx)
        vad.flush()
        while not vad.empty():
            _check_cancelled(ctx)
            seg = vad.front
            start_sec = seg.start / sample_rate
            seg_samples = np.asarray(seg.samples, dtype=np.float32)
            vad.pop()
            yield (start_sec, seg_samples)

    def transcribe(
        self,
        pcm_bytes: bytes,
        *,
        model_name: str = DEFAULT_LOCAL_PARAKEET_MODEL,
        threads: int,
        vad_filter: bool = True,
        ctx: Any = None,
    ) -> bytes:
        import numpy as np

        sample_rate = 16000
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        del pcm_bytes
        if audio.size == 0:
            return b""
        audio /= 32768.0
        recognizer = self._create_recognizer(model_name, threads, ctx=ctx)

        segments: list[Any] = list(
            self._segment_audio(
                audio, sample_rate=sample_rate, vad_filter=vad_filter, ctx=ctx
            )
        )
        del audio
        total_segments = len(segments)
        if vad_filter:
            _report_progress(
                ctx,
                _PROGRESS_VAD_END,
                _PROGRESS_TOTAL,
                f"Silero VAD detected {total_segments} speech segments",
            )
        if total_segments == 0:
            return b""

        transcribe_start = (
            _PROGRESS_VAD_END if vad_filter else _PROGRESS_TRANSCRIBE_START
        )
        transcribe_span = _PROGRESS_TRANSCRIBE_END - transcribe_start
        _report_progress(
            ctx,
            transcribe_start,
            _PROGRESS_TOTAL,
            f"Transcribing segment 0/{total_segments} (0%)",
        )

        all_cues: list[tuple[float, float, str]] = []
        for idx in range(total_segments):
            _check_cancelled(ctx)
            start_sec, seg_samples = segments[idx]
            segments[idx] = None
            stream = recognizer.create_stream()
            stream.accept_waveform(sample_rate, seg_samples)
            recognizer.decode_stream(stream)
            res = stream.result
            seg_duration = len(seg_samples) / float(sample_rate)
            del seg_samples
            cues = _parakeet_tokens_to_cues(
                list(getattr(res, "tokens", []) or []),
                list(getattr(res, "timestamps", []) or []),
                list(getattr(res, "durations", []) or []),
                offset_sec=start_sec,
                fallback_text=str(getattr(res, "text", "") or ""),
                fallback_duration=seg_duration,
            )
            all_cues.extend(cues)
            seg_num = idx + 1
            seg_ratio = seg_num / float(total_segments)
            seg_pct = round(seg_ratio * 100)
            done = transcribe_start + round(seg_ratio * transcribe_span)
            _report_progress(
                ctx,
                done,
                _PROGRESS_TOTAL,
                f"Transcribing segment {seg_num}/{total_segments} ({seg_pct}%)",
            )
        if not all_cues:
            return b""
        _report_progress(
            ctx, _PROGRESS_POSTPROCESS, _PROGRESS_TOTAL, "Formatting SRT subtitles"
        )
        return _cues_to_srt(all_cues)


class WhisperPlugin(TranscriberPlugin):
    """Bazarr+ Plugin Hub transcriber plugin for local Whisper/Parakeet & remote servers."""

    kind_apis = (KIND_API,)
    max_in_flight = 1

    def __init__(
        self,
        audio_runner=None,
        http_client_factory=None,
        ffmpeg_prober=None,
        path_exists=None,
        local_engine=None,
        parakeet_engine=None,
    ):
        self.audio_runner = audio_runner or extract_audio
        self.http_client_factory = http_client_factory or WhisperHttpClient
        self.ffmpeg_prober = ffmpeg_prober or probe_ffmpeg_version
        self.path_exists = path_exists or os.path.isfile
        self._local_engine = local_engine
        self._parakeet_engine = parakeet_engine

    def _local(self) -> LocalWhisperEngine:
        if self._local_engine is None:
            self._local_engine = LocalWhisperEngine()
        return self._local_engine

    def _parakeet(self) -> LocalParakeetEngine:
        if self._parakeet_engine is None:
            self._parakeet_engine = LocalParakeetEngine()
        return self._parakeet_engine

    def describe(self) -> dict[str, Any]:
        return {
            "id": PLUGIN_ID,
            "name": "WhisperAI",
            "api_modes": [
                API_MODE_LOCAL,
                API_MODE_LOCAL_PARAKEET,
                API_MODE_MANAGED_GPU,
                API_MODE_WHISPER_ASR,
                API_MODE_OPENAI,
            ],
            "default_mode": API_MODE_LOCAL,
            "languages": sorted(ALPHA3_TO_ALPHA2),
            "parakeet_languages": sorted(PARAKEET_V3_LANGUAGES),
            "supports_local_engine": True,
            "supports_managed_gpu": True,
            "supports_model_discovery": True,
            "supports_model_download": True,
            "supports_language_detection": True,
        }

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        return normalize_config(config)

    def _client(
        self, config: dict[str, Any], secrets: dict[str, Any] | None
    ) -> WhisperHttpClient:
        api_key = str((secrets or {}).get("api_key") or "").strip() or None
        return self.http_client_factory(config["endpoint"], api_key=api_key)

    def download_model(
        self,
        model: str,
        config: dict[str, Any],
        ctx: Any = None,
    ) -> dict[str, Any]:
        cleaned = str(model or "").strip()
        api_mode = (
            str(config.get("api_mode") or "").strip().lower()
            if isinstance(config, dict)
            else ""
        )
        custom_name = (
            str(config.get("custom_model_name") or "").strip() or None
            if isinstance(config, dict)
            else None
        )
        if cleaned in PARAKEET_MODELS or cleaned == SILERO_VAD_ONNX_MODEL_ID:
            return self._parakeet().download_model(cleaned, ctx=ctx)
        if (
            cleaned == SILERO_VAD_MODEL_ID
            or cleaned in LOCAL_MODEL_NAMES
            or cleaned.startswith(CUSTOM_MODEL_PREFIX)
            or cleaned.startswith("https://")
        ):
            return self._local().download_model(
                cleaned, custom_name=custom_name, ctx=ctx
            )
        if api_mode == API_MODE_LOCAL_PARAKEET:
            return self._parakeet().download_model(
                cleaned or DEFAULT_LOCAL_PARAKEET_MODEL, ctx=ctx
            )
        return self._local().download_model(
            cleaned, custom_name=custom_name, ctx=ctx
        )

    def delete_model(
        self,
        model: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        cleaned = str(model or "").strip()
        api_mode = (
            str(config.get("api_mode") or "").strip().lower()
            if isinstance(config, dict)
            else ""
        )
        if cleaned in PARAKEET_MODELS or cleaned == SILERO_VAD_ONNX_MODEL_ID:
            return self._parakeet().delete_model(cleaned)
        if (
            cleaned == SILERO_VAD_MODEL_ID
            or cleaned in LOCAL_MODEL_NAMES
            or cleaned.startswith(CUSTOM_MODEL_PREFIX)
        ):
            return self._local().delete_model(cleaned)
        if api_mode == API_MODE_LOCAL_PARAKEET:
            return self._parakeet().delete_model(cleaned)
        return self._local().delete_model(cleaned)

    def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: Any = None,
    ) -> list[dict[str, Any]]:
        if field != "model":
            return []
        api_mode = str((config or {}).get("api_mode") or API_MODE_LOCAL).strip().lower()
        if api_mode == API_MODE_LOCAL:
            return self._local().list_models()
        if api_mode == API_MODE_LOCAL_PARAKEET:
            return self._parakeet().list_models()

        discovered: list[dict[str, str]] = []
        endpoint = str((config or {}).get("endpoint") or "").strip().rstrip("/")
        gpu_service_id = str((config or {}).get("gpu_service_id") or "").strip()
        timeout = _as_int((config or {}).get("response_timeout_seconds"), 15, 1, 120)
        if endpoint and urllib.parse.urlsplit(endpoint).scheme in {"http", "https"}:
            client = self._client({"endpoint": endpoint}, secrets)
            models_url = f"{_openai_v1_base(endpoint)}/models"
            try:
                status, body, _ = client.get(models_url, timeout=timeout, ctx=ctx)
                if status == 200 and body:
                    discovered = _extract_models_from_openai_payload(
                        json.loads(body.decode("utf-8", errors="replace"))
                    )
            except PluginError:
                raise
            except Exception:
                discovered = []
            if not discovered and api_mode != API_MODE_MANAGED_GPU:
                try:
                    status, body, _ = client.get(
                        f"{endpoint}/openapi.json", timeout=timeout, ctx=ctx
                    )
                    if status == 200 and body:
                        spec = json.loads(body.decode("utf-8", errors="replace"))
                        asr_post = ((spec.get("paths") or {}).get("/asr") or {}).get(
                            "post"
                        ) or {}
                        for param in asr_post.get("parameters") or []:
                            if isinstance(param, dict) and param.get("name") == "model":
                                enum_vals = (param.get("schema") or {}).get("enum") or []
                                for item in enum_vals:
                                    if isinstance(item, str) and item.strip():
                                        discovered.append(
                                            {"value": item.strip(), "label": item.strip()}
                                        )
                except PluginError:
                    raise
                except Exception:
                    pass

        if api_mode == API_MODE_MANAGED_GPU:
            presets = (
                CURATED_GPU_VULKAN_MODELS
                if gpu_service_id == "whisper_gpu_vulkan"
                else CURATED_GPU_CUDA_MODELS
            )
        else:
            presets = CURATED_REMOTE_MODELS
        # One option per mode carries recommended=True so a settings form can swap it in when the
        # previous mode's model is not offered here. Whisper ASR servers pick their own default.
        if api_mode == API_MODE_MANAGED_GPU:
            recommended = presets[0]["value"]
        elif api_mode == API_MODE_OPENAI:
            recommended = "whisper-1"
        else:
            recommended = ""

        seen = {item["value"] for item in discovered}
        combined: list[dict[str, Any]] = [dict(item) for item in discovered]
        for preset in presets:
            if preset["value"] not in seen:
                combined.append(dict(preset))
                seen.add(preset["value"])
        for item in combined:
            item["recommended"] = bool(recommended) and item["value"] == recommended
        return combined

    def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: Any = None,
    ) -> dict[str, Any]:
        cfg = normalize_config(config)
        ffmpeg_version = self.ffmpeg_prober(cfg["ffmpeg_path"])
        started = time.monotonic()

        if cfg["api_mode"] == API_MODE_LOCAL:
            engine = self._local()
            info = engine.available_info()
            model_name = cfg["model"] or DEFAULT_LOCAL_WHISPER_MODEL
            custom_path = cfg["custom_model_path"]
            if not ffmpeg_version:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"Built-in Whisper engine is installed, but ffmpeg was not found at {cfg['ffmpeg_path']!r}.",
                )
            if custom_path:
                model_file = _validate_custom_model_file(custom_path)
                downloaded = True
                size_bytes = model_file.stat().st_size
            else:
                model_file = engine.model_path(model_name)
                downloaded = _is_safe_managed_file(model_file, engine.models_dir)
                size_bytes = model_file.stat().st_size if downloaded else None
            vad_ready = engine.vad_downloaded()
            latency_ms = int((time.monotonic() - started) * 1000)
            threads = _effective_threads(cfg["threads"])
            label_name = custom_path or model_name
            vad_note = ""
            if cfg["vad_filter"]:
                vad_note = (
                    " Silero VAD ready."
                    if vad_ready
                    else " Silero VAD (~885 KB) will download automatically on first run."
                )
            msg = (
                f"Built-in Whisper ready with model '{label_name}' "
                f"({max(1, size_bytes // (1024 * 1024))} MB on disk, {threads} CPU threads).{vad_note}"
                if downloaded and size_bytes
                else f"Built-in Whisper ready ({threads} CPU threads). Model '{label_name}' will download automatically on first use or when you click Download Model.{vad_note}"
            )
            return {
                "ok": True,
                "api_mode": API_MODE_LOCAL,
                "server": info["engine"],
                "version": str(info["version"]),
                "latency_ms": latency_ms,
                "ffmpeg_available": True,
                "ffmpeg_version": ffmpeg_version,
                "model_downloaded": downloaded,
                "model_size_bytes": size_bytes,
                "vad_downloaded": vad_ready,
                "cpu_count": info["cpu_count"],
                "message": msg,
            }

        if cfg["api_mode"] == API_MODE_LOCAL_PARAKEET:
            engine = self._parakeet()
            info = engine.available_info()
            model_name = cfg["model"] or DEFAULT_LOCAL_PARAKEET_MODEL
            downloaded, size_bytes = engine.model_downloaded(model_name)
            vad_ready = engine.vad_downloaded()
            latency_ms = int((time.monotonic() - started) * 1000)
            threads = _effective_threads(cfg["threads"])
            if not ffmpeg_version:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"Built-in Parakeet engine is installed, but ffmpeg was not found at {cfg['ffmpeg_path']!r}.",
                )
            vad_note = ""
            if cfg["vad_filter"]:
                vad_note = (
                    " Silero VAD ONNX ready."
                    if vad_ready
                    else " Silero VAD ONNX (~644 KB) will download automatically on first run."
                )
            msg = (
                f"Built-in Parakeet TDT v3 ready with model '{model_name}' "
                f"({max(1, size_bytes // (1024 * 1024))} MB on disk, {threads} CPU threads, 25 European languages).{vad_note}"
                if downloaded and size_bytes
                else f"Built-in Parakeet TDT v3 ready ({threads} CPU threads, 25 European languages). Model '{model_name}' (~670 MB) will download automatically on first use or when you click Download Model.{vad_note}"
            )
            return {
                "ok": True,
                "api_mode": API_MODE_LOCAL_PARAKEET,
                "server": info["engine"],
                "version": str(info["version"]),
                "latency_ms": latency_ms,
                "ffmpeg_available": True,
                "ffmpeg_version": ffmpeg_version,
                "model_downloaded": downloaded,
                "model_size_bytes": size_bytes if downloaded else None,
                "vad_downloaded": vad_ready,
                "cpu_count": info["cpu_count"],
                "message": msg,
            }

        client = self._client(cfg, secrets)
        timeout = cfg["response_timeout_seconds"]

        if cfg["api_mode"] == API_MODE_MANAGED_GPU:
            if not cfg["endpoint"]:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    "No managed GPU container endpoint was supplied by Bazarr+.",
                )
            service_id = cfg["gpu_service_id"] or "whisper_gpu"
            v1 = _openai_v1_base(cfg["endpoint"])
            health_ok = False
            models: list[dict[str, str]] = []
            try:
                h_status, _, _ = client.get(
                    f"{cfg['endpoint']}/health", timeout=timeout, ctx=ctx
                )
                health_ok = h_status == 200
            except PluginError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                health_ok = False
            try:
                status, body, _ = client.get(
                    f"{v1}/models", timeout=timeout, ctx=ctx
                )
            except PluginError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if not health_ok:
                    raise PluginError(
                        DEPENDENCY_UNAVAILABLE,
                        _friendly_connection_error(cfg["endpoint"], exc),
                    ) from exc
                status, body = 0, b""
            latency_ms = int((time.monotonic() - started) * 1000)
            if status in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED,
                    f"Managed GPU container rejected request (HTTP {status}).",
                )
            if status == 200 and body:
                try:
                    models = _extract_models_from_openai_payload(
                        json.loads(body.decode("utf-8", errors="replace"))
                    )
                except Exception:
                    models = []
            elif not health_ok:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"Managed GPU container responded with HTTP {status} on {v1}/models.",
                )
            model_names = [m["value"] for m in models]
            selected = cfg["model"]
            ffmpeg_ok = bool(ffmpeg_version)
            base_msg = (
                f"Connected to Managed GPU Container ({service_id}) ({len(models)} models available)."
                if models
                else f"Connected to Managed GPU Container ({service_id})."
            )
            if not ffmpeg_ok:
                base_msg = (
                    f"{base_msg} However, ffmpeg was not found at {cfg['ffmpeg_path']!r}."
                )
            return {
                "ok": ffmpeg_ok,
                "api_mode": API_MODE_MANAGED_GPU,
                "server": f"Managed GPU Container ({service_id})",
                "version": f"{len(models)} models listed" if models else "Ready",
                "latency_ms": latency_ms,
                "ffmpeg_available": ffmpeg_ok,
                "ffmpeg_version": ffmpeg_version,
                "models_count": len(models),
                "model_matched": bool(selected and selected in model_names),
                "message": base_msg,
            }

        if cfg["api_mode"] == API_MODE_OPENAI:
            v1 = _openai_v1_base(cfg["endpoint"])
            try:
                status, body, _ = client.get(f"{v1}/models", timeout=timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    _friendly_connection_error(cfg["endpoint"], exc),
                ) from exc
            latency_ms = int((time.monotonic() - started) * 1000)
            if status in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED,
                    f"Authentication failed (HTTP {status}). Check your API key.",
                )
            if status != 200:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"Server responded with HTTP {status} on {v1}/models.",
                )
            models = []
            try:
                models = _extract_models_from_openai_payload(
                    json.loads(body.decode("utf-8", errors="replace"))
                )
            except Exception:
                models = []
            model_names = [m["value"] for m in models]
            selected = cfg["model"]
            ffmpeg_ok = bool(ffmpeg_version)
            base_msg = (
                f"Connected to OpenAI-compatible server ({len(models)} models available)."
                if models
                else "Connected to OpenAI-compatible server."
            )
            if not ffmpeg_ok:
                base_msg = (
                    f"{base_msg} However, ffmpeg was not found at {cfg['ffmpeg_path']!r}."
                )
            return {
                "ok": ffmpeg_ok,
                "api_mode": API_MODE_OPENAI,
                "server": "OpenAI-compatible Audio API",
                "version": f"{len(models)} models listed" if models else "Connected",
                "latency_ms": latency_ms,
                "ffmpeg_available": ffmpeg_ok,
                "ffmpeg_version": ffmpeg_version,
                "models_count": len(models),
                "model_matched": bool(selected and selected in model_names),
                "message": base_msg,
            }

        # External Whisper ASR Webservice / Subgen probe sequence
        capabilities: list[str] = []
        version = ""
        server = "Whisper ASR Webservice"
        connected = False
        last_status = 0
        try:
            status, body, _ = client.get(f"{cfg['endpoint']}/status", timeout=timeout)
            last_status = status
            if status in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED,
                    f"Authentication failed (HTTP {status}). Check your API key.",
                )
            if status == 200:
                connected = True
                text = body.decode("utf-8", errors="replace").strip()
                if text:
                    server = "Subgen / Whisper ASR"
                    version = text[:120]
        except PluginError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                _friendly_connection_error(cfg["endpoint"], exc),
            ) from exc

        try:
            status, body, _ = client.get(
                f"{cfg['endpoint']}/openapi.json", timeout=timeout
            )
            if status in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED,
                    f"Authentication failed (HTTP {status}). Check your API key.",
                )
            if status == 200 and body:
                connected = True
                try:
                    spec = json.loads(body.decode("utf-8", errors="replace"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    spec = {}
                info = spec.get("info") if isinstance(spec, dict) else {}
                if isinstance(info, dict):
                    if info.get("title"):
                        server = str(info["title"])
                    if info.get("version") and not version:
                        version = str(info["version"])
                asr_post = ((spec.get("paths") or {}).get("/asr") or {}).get(
                    "post"
                ) or {}
                param_names = {
                    p.get("name")
                    for p in (asr_post.get("parameters") or [])
                    if isinstance(p, dict) and isinstance(p.get("name"), str)
                }
                for cap in (
                    "vad_filter",
                    "word_timestamps",
                    "initial_prompt",
                    "model",
                    "video_file",
                ):
                    if cap in param_names:
                        capabilities.append(cap)
            elif not connected:
                last_status = status
        except PluginError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                _friendly_connection_error(cfg["endpoint"], exc),
            ) from exc

        if not connected:
            try:
                status, _, _ = client.get(f"{cfg['endpoint']}/docs", timeout=timeout)
                if status in (401, 403):
                    raise PluginError(
                        AUTH_REQUIRED,
                        f"Authentication failed (HTTP {status}). Check your API key.",
                    )
                if status == 200:
                    connected = True
                else:
                    last_status = status
            except PluginError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    _friendly_connection_error(cfg["endpoint"], exc),
                ) from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if not connected:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"Whisper ASR server did not respond on /status, /openapi.json, or /docs (HTTP {last_status}).",
            )

        ffmpeg_ok = bool(ffmpeg_version)
        msg = f"Connected to {server}" + (f" ({version})" if version else ".")
        if not ffmpeg_ok:
            msg = f"{msg} However, ffmpeg was not found at {cfg['ffmpeg_path']!r}."
        return {
            "ok": ffmpeg_ok,
            "api_mode": API_MODE_WHISPER_ASR,
            "server": server,
            "version": version or "Connected",
            "latency_ms": latency_ms,
            "ffmpeg_available": ffmpeg_ok,
            "ffmpeg_version": ffmpeg_version,
            "capabilities": capabilities,
            "message": msg,
        }

    def detect_language(
        self,
        request: dict[str, Any],
        ctx: Any = None,
    ) -> dict[str, Any]:
        _check_cancelled(ctx)
        cfg = normalize_config(request.get("config"))
        secrets = request.get("secrets") or {}
        path = str(request.get("video_path") or "").strip()
        if not path or not self.path_exists(path):
            raise PluginError(INVALID_CONFIG, f"Video file not found: {path}")
        if cfg["api_mode"] in (
            API_MODE_OPENAI,
            API_MODE_MANAGED_GPU,
            API_MODE_LOCAL_PARAKEET,
        ):
            return {"language": None, "supported": False}

        audio = self.audio_runner(
            path,
            cfg["ffmpeg_path"],
            audio_stream_language=None,
            timeout_seconds=cfg["response_timeout_seconds"],
            max_duration_seconds=DETECT_SAMPLE_SECONDS,
            output_format="pcm",
            ctx=ctx,
        )
        _check_cancelled(ctx)
        if cfg["api_mode"] == API_MODE_LOCAL:
            audio_buf = [audio]
            del audio
            detected = self._local().detect_language(
                audio_buf.pop(),
                model_name=cfg["model"] or DEFAULT_LOCAL_WHISPER_MODEL,
                custom_model_path=cfg["custom_model_path"],
                threads=_effective_threads(cfg["threads"]),
                beam_size=cfg["beam_size"],
                ctx=ctx,
            )
            return {"language": detected, "supported": True}

        query = {"encode": "false"}
        if cfg["pass_video_name"]:
            query["video_file"] = path
        body, _ = self._client(cfg, secrets).post_multipart(
            f"{cfg['endpoint']}/detect-language",
            query=query,
            files={"audio_file": ("audio.raw", audio, PCM_MIME_TYPE)},
            timeout=cfg["response_timeout_seconds"],
        )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PluginError(
                INTERNAL, "Whisper language detection returned invalid JSON."
            ) from exc
        detected = normalize_language(payload.get("language_code"))
        return {"language": detected, "supported": True}

    def transcribe(
        self,
        request: dict[str, Any],
        ctx: Any,
    ) -> dict[str, Any]:
        _check_cancelled(ctx)
        cfg = normalize_config(request.get("config"))
        secrets = request.get("secrets") or {}
        path = str(request.get("video_path") or "").strip()
        if not path or not self.path_exists(path):
            raise PluginError(INVALID_CONFIG, f"Video file not found: {path}")

        target_language = str(request.get("language") or "").strip()
        if not target_language:
            raise PluginError(INVALID_CONFIG, "Target language is required.")
        audio_languages = list(request.get("audio_languages") or [])

        detected = None
        if not audio_languages and cfg["api_mode"] in (
            API_MODE_LOCAL,
            API_MODE_WHISPER_ASR,
        ):
            _report_progress(
                ctx,
                _PROGRESS_DETECT_START,
                _PROGRESS_TOTAL,
                "Detecting spoken audio language",
            )
            try:
                det_result = self.detect_language(
                    {"video_path": path, "config": cfg, "secrets": secrets}, ctx=ctx
                )
                detected = det_result.get("language")
            except PluginError as exc:
                if exc.code == CANCELLED:
                    raise
                detected = None

        plan = plan_transcription(
            audio_languages, target_language, detected_language=detected
        )
        if plan is None:
            raise PluginError(
                INVALID_CONFIG, f"Unsupported Whisper language: {target_language}"
            )

        requested_task = str(request.get("task") or "").strip().lower()
        if requested_task in {"transcribe", "translate"}:
            plan["task"] = requested_task
            if requested_task == "translate":
                plan["output_language"] = "eng"
            else:
                plan["output_language"] = plan["input_language"]

        _check_cancelled(ctx)
        _report_progress(
            ctx,
            _PROGRESS_EXTRACT_START,
            _PROGRESS_TOTAL,
            "Extracting audio with ffmpeg",
        )
        extract_meta: dict[str, float | None] = {"duration_sec": None}

        def _on_extract_progress(
            elapsed_sec: float, duration_sec: float | None
        ) -> None:
            _emit_extract_progress(ctx, elapsed_sec, duration_sec, extract_meta)

        if cfg["api_mode"] == API_MODE_LOCAL:
            selected_model = cfg["model"] or DEFAULT_LOCAL_WHISPER_MODEL
            if (
                plan["task"] == "translate"
                and not cfg["custom_model_path"]
                and selected_model.startswith("large-v3-turbo")
            ):
                raise PluginError(
                    INVALID_CONFIG,
                    "Whisper large-v3-turbo does not support direct audio-to-English translation. "
                    "Select large-v3-q5_0 or medium-q5_0 for translation, or transcribe in the source "
                    "language and translate with AI Subtitle Translator.",
                )
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format="pcm",
                ctx=ctx,
                on_progress=_on_extract_progress,
            )
            _check_cancelled(ctx)
            _report_progress(
                ctx,
                _PROGRESS_EXTRACT_END,
                _PROGRESS_TOTAL,
                "Audio extraction complete",
            )
            if not cfg["vad_filter"]:
                _report_progress(
                    ctx,
                    _PROGRESS_TRANSCRIBE_START,
                    _PROGRESS_TOTAL,
                    f"Transcribing locally with Whisper ({cfg['custom_model_path'] or selected_model})",
                )
            audio_buf = [audio]
            del audio
            body = self._local().transcribe(
                audio_buf.pop(),
                model_name=selected_model,
                custom_model_path=cfg["custom_model_path"],
                language_alpha2=alpha3_to_alpha2(plan["input_language"]),
                translate=plan["task"] == "translate",
                threads=_effective_threads(cfg["threads"]),
                beam_size=cfg["beam_size"],
                initial_prompt=cfg["initial_prompt"],
                temperature=cfg["temperature"],
                word_timestamps=cfg["word_timestamps"],
                vad_filter=cfg["vad_filter"],
                ctx=ctx,
            )
        elif cfg["api_mode"] == API_MODE_LOCAL_PARAKEET:
            if plan["task"] == "translate":
                raise PluginError(
                    INVALID_CONFIG,
                    "Parakeet TDT v3 supports same-language transcription only. Switch to Whisper "
                    "large-v3-q5_0 for direct audio-to-English translation, or transcribe in the "
                    "source language and translate with AI Subtitle Translator.",
                )
            for lang_key in ("input_language", "output_language"):
                lang_val = plan.get(lang_key)
                lang_alpha2 = alpha3_to_alpha2(lang_val)
                if lang_alpha2 and lang_alpha2 not in PARAKEET_V3_LANGUAGES:
                    raise PluginError(
                        INVALID_CONFIG,
                        f"Language '{lang_val}' is outside Parakeet TDT v3's 25 European "
                        "languages. Switch Engine Mode to Built-in Local Whisper (99 languages) for this track.",
                    )
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format="pcm",
                ctx=ctx,
                on_progress=_on_extract_progress,
            )
            _check_cancelled(ctx)
            _report_progress(
                ctx,
                _PROGRESS_EXTRACT_END,
                _PROGRESS_TOTAL,
                "Audio extraction complete",
            )
            selected_model = cfg["model"] or DEFAULT_LOCAL_PARAKEET_MODEL
            if not cfg["vad_filter"]:
                _report_progress(
                    ctx,
                    _PROGRESS_TRANSCRIBE_START,
                    _PROGRESS_TOTAL,
                    f"Transcribing locally with Parakeet TDT v3 ({selected_model})",
                )
            audio_buf = [audio]
            del audio
            body = self._parakeet().transcribe(
                audio_buf.pop(),
                model_name=selected_model,
                threads=_effective_threads(cfg["threads"]),
                vad_filter=cfg["vad_filter"],
                ctx=ctx,
            )
        elif cfg["api_mode"] in (API_MODE_OPENAI, API_MODE_MANAGED_GPU):
            is_managed_gpu = cfg["api_mode"] == API_MODE_MANAGED_GPU
            if is_managed_gpu and not cfg["endpoint"]:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    "No managed GPU container endpoint was supplied by Bazarr+.",
                )
            default_remote_model = (
                (
                    DEFAULT_GPU_VULKAN_MODEL
                    if cfg["gpu_service_id"] == "whisper_gpu_vulkan"
                    else DEFAULT_GPU_CUDA_MODEL
                )
                if is_managed_gpu
                else "whisper-1"
            )
            selected_model = cfg["model"] or default_remote_model
            _reject_unsupported_translate_model(plan["task"], selected_model)
            audio_format = cfg["audio_format"]
            filename, mime_type, _ = AUDIO_FORMAT_SPECS[audio_format]
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format=audio_format,
                ctx=ctx,
                on_progress=_on_extract_progress,
            )
            _check_cancelled(ctx)
            _report_progress(
                ctx,
                _PROGRESS_EXTRACT_END,
                _PROGRESS_TOTAL,
                "Audio extraction complete",
            )
            v1 = _openai_v1_base(cfg["endpoint"])
            route = (
                "/audio/translations"
                if plan["task"] == "translate"
                else "/audio/transcriptions"
            )
            endpoint_host = (urllib.parse.urlsplit(cfg["endpoint"]).hostname or "").lower()
            is_groq = not is_managed_gpu and endpoint_host == "api.groq.com"
            send_vad = bool(cfg["vad_filter"]) and (
                is_managed_gpu or endpoint_host not in {"api.openai.com", "api.groq.com"}
            )
            fields: dict[str, str] = {
                "model": selected_model,
                "response_format": "verbose_json" if is_groq else "srt",
            }
            if plan["task"] == "transcribe":
                lang_code = alpha3_to_alpha2(plan["input_language"])
                if lang_code:
                    fields["language"] = lang_code
            if is_managed_gpu or endpoint_host not in {"api.openai.com", "api.groq.com"}:
                fields["vad_filter"] = "true" if cfg["vad_filter"] else "false"
            if cfg["initial_prompt"]:
                fields["prompt"] = cfg["initial_prompt"]
            if cfg["temperature"] is not None:
                fields["temperature"] = str(cfg["temperature"])
            if send_vad:
                prep_target = "GPU" if is_managed_gpu else "Whisper endpoint"
                _report_progress(
                    ctx,
                    210,
                    _PROGRESS_TOTAL,
                    f"Preparing {prep_target} transcription with Silero VAD ({selected_model})",
                )
            if is_managed_gpu:
                stage_label = (
                    f"Transcribing on GPU ({selected_model}, Silero VAD)"
                    if send_vad
                    else f"Transcribing on GPU ({selected_model})"
                )
            else:
                stage_label = (
                    f"Transcribing on Whisper endpoint ({selected_model}, Silero VAD)"
                    if send_vad
                    else f"Transcribing on Whisper endpoint ({selected_model})"
                )
            _report_progress(
                ctx, _PROGRESS_REMOTE_START, _PROGRESS_TOTAL, stage_label
            )
            expected_rtf = 15.0 if is_managed_gpu else 8.0
            client = self._client(cfg, secrets)
            try:
                with _RemoteProgressTicker(
                    ctx,
                    label=stage_label,
                    start_done=_PROGRESS_REMOTE_START,
                    end_done=900,
                    duration_sec=extract_meta["duration_sec"],
                    expected_rtf=expected_rtf,
                ):
                    body, _ = client.post_multipart(
                        f"{v1}{route}",
                        fields=fields,
                        files={"file": (filename, audio, mime_type)},
                        timeout=cfg["transcription_timeout_seconds"],
                        ctx=ctx,
                    )
            except PluginError as exc:
                msg_lower = str(exc).lower()
                if (
                    is_managed_gpu
                    and "http 404" in msg_lower
                    and (
                        "not installed locally" in msg_lower
                        or "post /v1/models" in msg_lower
                    )
                ):
                    _check_cancelled(ctx)
                    _report_progress(
                        ctx,
                        210,
                        _PROGRESS_TOTAL,
                        f"Downloading GPU model ({selected_model})",
                    )
                    install_url = (
                        f"{v1}/models/{urllib.parse.quote(selected_model, safe='/')}"
                    )
                    client.post_empty(
                        install_url,
                        timeout=cfg["transcription_timeout_seconds"],
                        ctx=ctx,
                    )
                    _check_cancelled(ctx)
                    _report_progress(
                        ctx, _PROGRESS_REMOTE_START, _PROGRESS_TOTAL, stage_label
                    )
                    with _RemoteProgressTicker(
                        ctx,
                        label=stage_label,
                        start_done=_PROGRESS_REMOTE_START,
                        end_done=900,
                        duration_sec=extract_meta["duration_sec"],
                        expected_rtf=expected_rtf,
                    ):
                        body, _ = client.post_multipart(
                            f"{v1}{route}",
                            fields=fields,
                            files={"file": (filename, audio, mime_type)},
                            timeout=cfg["transcription_timeout_seconds"],
                            ctx=ctx,
                        )
                else:
                    raise
            _report_progress(
                ctx, _PROGRESS_POSTPROCESS, _PROGRESS_TOTAL, "Formatting SRT subtitles"
            )
            if is_groq:
                body = _verbose_json_to_srt(body)
            _validate_srt_response(body)
        else:
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format="pcm",
                ctx=ctx,
                on_progress=_on_extract_progress,
            )
            _check_cancelled(ctx)
            if extract_meta["duration_sec"] is None and audio:
                extract_meta["duration_sec"] = len(audio) / 32000.0
            _report_progress(
                ctx,
                _PROGRESS_EXTRACT_END,
                _PROGRESS_TOTAL,
                "Audio extraction complete",
            )
            if cfg["vad_filter"]:
                _report_progress(
                    ctx,
                    210,
                    _PROGRESS_TOTAL,
                    "Preparing Whisper ASR transcription with Silero VAD",
                )
            stage_label = (
                "Transcribing on Whisper ASR server (Silero VAD)"
                if cfg["vad_filter"]
                else "Transcribing on Whisper ASR server"
            )
            _report_progress(
                ctx, _PROGRESS_REMOTE_START, _PROGRESS_TOTAL, stage_label
            )
            query: dict[str, str] = {
                "task": plan["task"],
                "language": alpha3_to_alpha2(plan["input_language"]) or "en",
                "output": "srt",
                "encode": "false",
                "vad_filter": "true" if cfg["vad_filter"] else "false",
            }
            if cfg["model"]:
                query["model"] = cfg["model"]
            if cfg["word_timestamps"]:
                query["word_timestamps"] = "true"
            if cfg["initial_prompt"]:
                query["initial_prompt"] = cfg["initial_prompt"]
            if cfg["pass_video_name"]:
                query["video_file"] = path
            with _RemoteProgressTicker(
                ctx,
                label=stage_label,
                start_done=_PROGRESS_REMOTE_START,
                end_done=900,
                duration_sec=extract_meta["duration_sec"],
                expected_rtf=8.0,
            ):
                body, _ = self._client(cfg, secrets).post_multipart(
                    f"{cfg['endpoint']}/asr",
                    query=query,
                    files={"audio_file": ("audio.raw", audio, PCM_MIME_TYPE)},
                    timeout=cfg["transcription_timeout_seconds"],
                    ctx=ctx,
                )
            _report_progress(
                ctx, _PROGRESS_POSTPROCESS, _PROGRESS_TOTAL, "Formatting SRT subtitles"
            )

        _check_cancelled(ctx)
        _report_progress(
            ctx, _PROGRESS_TOTAL, _PROGRESS_TOTAL, "Transcription complete"
        )
        content = body or b""
        return {
            "content_b64": base64.b64encode(content).decode("ascii") if content else "",
            "content_sha256": hashlib.sha256(content).hexdigest() if content else "",
            "format": "srt",
            "encoding": "utf-8" if content else None,
            "empty": not bool(content.strip()),
            "task": plan["task"],
            "input_language": plan["input_language"],
            "output_language": plan["output_language"],
            "model": cfg["model"] or None,
        }
