"""WhisperAI transcriber plugin for the Bazarr+ Plugin Hub."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
PCM_MIME_TYPE = "application/octet-stream"
DETECT_SAMPLE_SECONDS = 30

API_MODE_WHISPER_ASR = "whisper_asr"
API_MODE_OPENAI = "openai_compatible"
VALID_API_MODES = frozenset({API_MODE_WHISPER_ASR, API_MODE_OPENAI})

AUDIO_FORMAT_SPECS: dict[str, tuple[str, str, list[str]]] = {
    "flac": ("audio.flac", "audio/flac", ["-f", "flac", "-acodec", "flac"]),
    "wav": ("audio.wav", "audio/wav", ["-f", "wav", "-acodec", "pcm_s16le"]),
    "mp3": ("audio.mp3", "audio/mpeg", ["-f", "mp3", "-acodec", "libmp3lame", "-b:a", "64k"]),
    "ogg": ("audio.ogg", "audio/ogg", ["-f", "ogg", "-acodec", "libopus", "-b:a", "48k"]),
}

CURATED_MODELS: tuple[dict[str, str], ...] = (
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
    "jw": "jav",
    "su": "sun",
}

ALPHA2_TO_ALPHA3 = dict(WHISPER_ALPHA3)
ALPHA3_TO_ALPHA2 = {alpha3: alpha2 for alpha2, alpha3 in WHISPER_ALPHA3.items()}
LANGUAGE_NAMES = {
    WHISPER_ALPHA3[alpha2]: name.title() for alpha2, name in WHISPER_LANGUAGES.items()
}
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
        raise PluginError(INVALID_CONFIG, "temperature must be a number", field_errors={"temperature": "Must be a number between 0 and 1."}) from exc
    if parsed < minimum or parsed > maximum:
        raise PluginError(
            INVALID_CONFIG,
            "temperature must be between 0.0 and 1.0",
            field_errors={"temperature": "Must be between 0.0 and 1.0."},
        )
    return parsed


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    config = dict(raw or {})
    api_mode = str(config.get("api_mode") or API_MODE_WHISPER_ASR).strip().lower()
    if api_mode not in VALID_API_MODES:
        raise PluginError(
            INVALID_CONFIG,
            f"Unsupported Whisper API mode: {api_mode}",
            field_errors={"api_mode": "Must be whisper_asr or openai_compatible."},
        )
    endpoint = str(config.get("endpoint") or "").strip().rstrip("/")
    if not endpoint:
        raise PluginError(
            INVALID_CONFIG,
            "Whisper endpoint URL is required.",
            field_errors={"endpoint": "Enter the Whisper server URL."},
        )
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
    model = str(config.get("model") or "").strip()
    initial_prompt = str(config.get("initial_prompt") or "").strip()
    temperature = _as_optional_float(config.get("temperature"), 0.0, 1.0)
    return {
        "api_mode": api_mode,
        "endpoint": endpoint,
        "model": model,
        "audio_format": audio_format,
        "vad_filter": _as_bool(config.get("vad_filter"), False),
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


class WhisperHttpClient:
    def __init__(self, base_url: str, api_key: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"User-Agent": "BazarrPluginHub/WhisperAI/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def get(self, url: str, timeout: int) -> tuple[int, bytes, str]:
        request = urllib.request.Request(
            url, headers=self._headers(), method="GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return (
                    int(response.status),
                    response.read(),
                    response.headers.get("Content-Type", ""),
                )
        except urllib.error.HTTPError as exc:
            body = exc.read() if hasattr(exc, "read") else b""
            return (int(exc.code), body, exc.headers.get("Content-Type", "") if exc.headers else "")

    def post_multipart(
        self,
        url: str,
        *,
        query: dict[str, str] | None = None,
        fields: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]],
        timeout: int,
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
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return response.read(), response.headers.get("Content-Type", "")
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
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"Could not reach Whisper server: {exc}",
            ) from exc


def _ffprobe_path(ffmpeg_path: str) -> str:
    directory, filename = os.path.split(str(ffmpeg_path))
    executable = "ffprobe.exe" if filename.lower().endswith(".exe") else "ffprobe"
    return os.path.join(directory, executable) if directory else executable


def _audio_stream_index(
    path: str, ffmpeg_path: str, audio_stream_language: str, timeout_seconds: int
) -> int:
    command = [
        _ffprobe_path(ffmpeg_path),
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
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=int(timeout_seconds),
    )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise PluginError(INTERNAL, message or "ffprobe failed to inspect audio streams.")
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
        INTERNAL, f"No {LANGUAGE_NAMES.get(requested or '', requested or 'matching')} audio stream found."
    )


def extract_audio(
    path: str,
    ffmpeg_path: str,
    *,
    audio_stream_language: str | None = None,
    timeout_seconds: int = 120,
    max_duration_seconds: int | None = None,
    output_format: str = "pcm",
) -> bytes:
    command = [str(ffmpeg_path), "-nostdin", "-i", str(path)]
    if audio_stream_language:
        stream_index = _audio_stream_index(
            path, ffmpeg_path, audio_stream_language, timeout_seconds
        )
        command.extend(["-map", f"0:{stream_index}"])
    command.append("-vn")
    if output_format == "pcm":
        command.extend(["-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000"])
    else:
        _, _, codec_args = AUDIO_FORMAT_SPECS.get(
            output_format, AUDIO_FORMAT_SPECS["flac"]
        )
        command.extend(["-ac", "1", "-ar", "16000", *codec_args])
    if max_duration_seconds:
        command.extend(["-t", str(int(max_duration_seconds))])
    command.append("-")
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
            DEPENDENCY_UNAVAILABLE, f"ffmpeg binary not found at {ffmpeg_path!r}."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PluginError(
            DEPENDENCY_UNAVAILABLE, "ffmpeg timed out while extracting audio."
        ) from exc
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise PluginError(INTERNAL, message or "ffmpeg failed to extract audio.")
    return result.stdout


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
    audio_languages: list[str], target_language: str, detected_language: str | None = None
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
        "output_language": requested,
        "audio_stream_language": source[0] if len(normalized_audio) > 1 else None,
    }


def _check_cancelled(ctx: Any) -> None:
    if ctx is not None and getattr(ctx, "is_cancelled", False):
        raise PluginError(CANCELLED, "Whisper transcription was cancelled.")


def _report_progress(ctx: Any, done: int, total: int, message: str) -> None:
    if ctx is not None and hasattr(ctx, "progress"):
        try:
            ctx.progress(done, total, message=message)
        except TypeError:
            ctx.progress(done, total)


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
    # Prioritize whisper/asr models first while keeping all server models available.
    whisper_first = sorted(
        discovered,
        key=lambda m: (0 if ("whisper" in m.lower() or "asr" in m.lower()) else 1, m.lower()),
    )
    return [{"value": m, "label": m} for m in whisper_first]


class WhisperPlugin(TranscriberPlugin):
    """Bazarr+ Plugin Hub transcriber plugin for Whisper web services."""

    kind_apis = (KIND_API,)
    max_in_flight = 1

    def __init__(
        self,
        audio_runner=None,
        http_client_factory=None,
        ffmpeg_prober=None,
        path_exists=None,
    ):
        self.audio_runner = audio_runner or extract_audio
        self.http_client_factory = http_client_factory or WhisperHttpClient
        self.ffmpeg_prober = ffmpeg_prober or probe_ffmpeg_version
        self.path_exists = path_exists or os.path.isfile

    def describe(self) -> dict[str, Any]:
        return {
            "id": PLUGIN_ID,
            "name": "WhisperAI",
            "api_modes": [API_MODE_WHISPER_ASR, API_MODE_OPENAI],
            "languages": sorted(ALPHA3_TO_ALPHA2),
            "supports_model_discovery": True,
            "supports_language_detection": True,
        }

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        return normalize_config(config)

    def _client(self, config: dict[str, Any], secrets: dict[str, Any] | None) -> WhisperHttpClient:
        api_key = str((secrets or {}).get("api_key") or "").strip() or None
        return self.http_client_factory(config["endpoint"], api_key=api_key)

    def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: Any = None,
    ) -> list[dict[str, Any]]:
        del ctx
        if field != "model":
            return []
        discovered: list[dict[str, str]] = []
        endpoint = str((config or {}).get("endpoint") or "").strip().rstrip("/")
        timeout = _as_int((config or {}).get("response_timeout_seconds"), 15, 1, 120)
        if endpoint and urllib.parse.urlsplit(endpoint).scheme in {"http", "https"}:
            client = self._client({"endpoint": endpoint}, secrets)
            models_url = f"{_openai_v1_base(endpoint)}/models"
            try:
                status, body, _ = client.get(models_url, timeout=timeout)
                if status == 200 and body:
                    discovered = _extract_models_from_openai_payload(
                        json.loads(body.decode("utf-8", errors="replace"))
                    )
            except Exception:
                discovered = []
            if not discovered:
                try:
                    status, body, _ = client.get(f"{endpoint}/openapi.json", timeout=timeout)
                    if status == 200 and body:
                        spec = json.loads(body.decode("utf-8", errors="replace"))
                        asr_post = ((spec.get("paths") or {}).get("/asr") or {}).get("post") or {}
                        for param in asr_post.get("parameters") or []:
                            if isinstance(param, dict) and param.get("name") == "model":
                                enum_vals = (param.get("schema") or {}).get("enum") or []
                                for item in enum_vals:
                                    if isinstance(item, str) and item.strip():
                                        discovered.append({"value": item.strip(), "label": item.strip()})
                except Exception:
                    pass

        seen = {item["value"] for item in discovered}
        combined = list(discovered)
        for preset in CURATED_MODELS:
            if preset["value"] not in seen:
                combined.append(dict(preset))
                seen.add(preset["value"])
        return combined

    def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: Any = None,
    ) -> dict[str, Any]:
        del ctx
        cfg = normalize_config(config)
        client = self._client(cfg, secrets)
        timeout = cfg["response_timeout_seconds"]
        ffmpeg_version = self.ffmpeg_prober(cfg["ffmpeg_path"])
        started = time.monotonic()

        if cfg["api_mode"] == API_MODE_OPENAI:
            v1 = _openai_v1_base(cfg["endpoint"])
            try:
                status, body, _ = client.get(f"{v1}/models", timeout=timeout)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE, f"Could not connect to {cfg['endpoint']}: {exc}"
                ) from exc
            latency_ms = int((time.monotonic() - started) * 1000)
            if status in (401, 403):
                raise PluginError(
                    AUTH_REQUIRED, f"Authentication failed (HTTP {status}). Check your API key."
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
            model_matched = bool(selected and selected in model_names)
            return {
                "ok": True,
                "api_mode": API_MODE_OPENAI,
                "server": "OpenAI-compatible Audio API",
                "version": f"{len(models)} models listed" if models else "Connected",
                "latency_ms": latency_ms,
                "ffmpeg_available": bool(ffmpeg_version),
                "ffmpeg_version": ffmpeg_version,
                "models_count": len(models),
                "model_matched": model_matched,
                "message": (
                    f"Connected to OpenAI-compatible server ({len(models)} models available)."
                    if models
                    else "Connected to OpenAI-compatible server."
                ),
            }

        # Whisper ASR Webservice / Subgen probe sequence
        capabilities: list[str] = []
        version = ""
        server = "Whisper ASR Webservice"
        connected = False
        last_status = 0
        try:
            status, body, _ = client.get(f"{cfg['endpoint']}/status", timeout=timeout)
            last_status = status
            if status == 200:
                connected = True
                text = body.decode("utf-8", errors="replace").strip()
                if text:
                    server = "Subgen / Whisper ASR"
                    version = text[:120]
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PluginError(
                DEPENDENCY_UNAVAILABLE, f"Could not connect to {cfg['endpoint']}: {exc}"
            ) from exc

        try:
            status, body, _ = client.get(f"{cfg['endpoint']}/openapi.json", timeout=timeout)
            if status == 200 and body:
                connected = True
                spec = json.loads(body.decode("utf-8", errors="replace"))
                info = spec.get("info") if isinstance(spec, dict) else {}
                if isinstance(info, dict):
                    if info.get("title"):
                        server = str(info["title"])
                    if info.get("version") and not version:
                        version = str(info["version"])
                asr_post = ((spec.get("paths") or {}).get("/asr") or {}).get("post") or {}
                param_names = {
                    p.get("name")
                    for p in (asr_post.get("parameters") or [])
                    if isinstance(p, dict) and isinstance(p.get("name"), str)
                }
                for cap in ("vad_filter", "word_timestamps", "initial_prompt", "model", "video_file"):
                    if cap in param_names:
                        capabilities.append(cap)
        except Exception:
            pass

        if not connected:
            try:
                status, _, _ = client.get(f"{cfg['endpoint']}/docs", timeout=timeout)
                if status == 200:
                    connected = True
                else:
                    last_status = status
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE, f"Could not connect to {cfg['endpoint']}: {exc}"
                ) from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        if not connected:
            if last_status == 404:
                return {
                    "ok": True,
                    "api_mode": API_MODE_WHISPER_ASR,
                    "server": "Whisper ASR Webservice",
                    "version": "Connected (no status endpoint)",
                    "latency_ms": latency_ms,
                    "ffmpeg_available": bool(ffmpeg_version),
                    "ffmpeg_version": ffmpeg_version,
                    "capabilities": capabilities,
                    "message": "Server reachable (no /status or /openapi.json metadata).",
                }
            raise PluginError(
                DEPENDENCY_UNAVAILABLE,
                f"Whisper server responded with HTTP {last_status}.",
            )

        return {
            "ok": True,
            "api_mode": API_MODE_WHISPER_ASR,
            "server": server,
            "version": version or "Connected",
            "latency_ms": latency_ms,
            "ffmpeg_available": bool(ffmpeg_version),
            "ffmpeg_version": ffmpeg_version,
            "capabilities": capabilities,
            "message": f"Connected to {server}" + (f" ({version})" if version else "."),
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
        if cfg["api_mode"] == API_MODE_OPENAI:
            return {"language": None, "supported": False}
        audio = self.audio_runner(
            path,
            cfg["ffmpeg_path"],
            audio_stream_language=None,
            timeout_seconds=cfg["response_timeout_seconds"],
            max_duration_seconds=DETECT_SAMPLE_SECONDS,
            output_format="pcm",
        )
        _check_cancelled(ctx)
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
        if not audio_languages and cfg["api_mode"] == API_MODE_WHISPER_ASR:
            _report_progress(ctx, 1, 4, "Detecting spoken audio language")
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

        # Allow explicit task override (transcribe vs translate) when provided.
        requested_task = str(request.get("task") or "").strip().lower()
        if requested_task in {"transcribe", "translate"}:
            plan["task"] = requested_task

        _check_cancelled(ctx)
        _report_progress(ctx, 2, 4, "Extracting audio with ffmpeg")

        if cfg["api_mode"] == API_MODE_OPENAI:
            audio_format = cfg["audio_format"]
            filename, mime_type, _ = AUDIO_FORMAT_SPECS[audio_format]
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format=audio_format,
            )
            _check_cancelled(ctx)
            _report_progress(ctx, 3, 4, "Transcribing audio with WhisperAI")
            v1 = _openai_v1_base(cfg["endpoint"])
            route = (
                "/audio/translations"
                if plan["task"] == "translate"
                else "/audio/transcriptions"
            )
            fields: dict[str, str] = {
                "model": cfg["model"] or "whisper-1",
                "response_format": "srt",
            }
            if plan["task"] == "transcribe":
                lang_code = alpha3_to_alpha2(plan["input_language"])
                if lang_code:
                    fields["language"] = lang_code
            if cfg["initial_prompt"]:
                fields["prompt"] = cfg["initial_prompt"]
            if cfg["temperature"] is not None:
                fields["temperature"] = str(cfg["temperature"])
            body, _ = self._client(cfg, secrets).post_multipart(
                f"{v1}{route}",
                fields=fields,
                files={"file": (filename, audio, mime_type)},
                timeout=cfg["transcription_timeout_seconds"],
            )
        else:
            audio = self.audio_runner(
                path,
                cfg["ffmpeg_path"],
                audio_stream_language=plan.get("audio_stream_language"),
                timeout_seconds=cfg["transcription_timeout_seconds"],
                output_format="pcm",
            )
            _check_cancelled(ctx)
            _report_progress(ctx, 3, 4, "Transcribing audio with WhisperAI")
            query: dict[str, str] = {
                "task": plan["task"],
                "language": alpha3_to_alpha2(plan["input_language"]) or "en",
                "output": "srt",
                "encode": "false",
            }
            if cfg["model"]:
                query["model"] = cfg["model"]
            if cfg["vad_filter"]:
                query["vad_filter"] = "true"
            if cfg["word_timestamps"]:
                query["word_timestamps"] = "true"
            if cfg["initial_prompt"]:
                query["initial_prompt"] = cfg["initial_prompt"]
            if cfg["pass_video_name"]:
                query["video_file"] = path
            body, _ = self._client(cfg, secrets).post_multipart(
                f"{cfg['endpoint']}/asr",
                query=query,
                files={"audio_file": ("audio.raw", audio, PCM_MIME_TYPE)},
                timeout=cfg["transcription_timeout_seconds"],
            )

        _check_cancelled(ctx)
        _report_progress(ctx, 4, 4, "Transcription complete")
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
