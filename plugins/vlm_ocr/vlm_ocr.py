"""VLM OCR Engine: recognizes bitmap subtitle cues via an OpenAI-compatible vision endpoint."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import DEPENDENCY_UNAVAILABLE, INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.ocr_engine.v1 import OcrEnginePlugin

FORMATS = ("pgs", "vobsub", "png", "webp", "jpeg")
_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _validate_endpoint_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise PluginError(INVALID_CONFIG, "Endpoint URL is required.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.netloc:
        raise PluginError(INVALID_CONFIG, "Endpoint URL must use http:// or https:// with a valid host.")
    return cleaned.rstrip("/")


def _format_srt_ms(ms: int) -> str:
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _build_srt(cues: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for cue in cues:
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        start = _format_srt_ms(int(cue.get("start_ms", 0)))
        end = _format_srt_ms(int(cue.get("end_ms", 1000)))
        blocks.append(f"{len(blocks) + 1}\n{start} --> {end}\n{text}\n")
    return "\n".join(blocks)


def _probe_models(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            ok = 200 <= resp.status < 300
            return {"ok": ok, "message": f"Endpoint responded with HTTP {resp.status}."}
    except urllib.error.URLError as exc:
        return {"ok": False, "message": f"Could not reach OCR endpoint: {exc}"}


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise PluginError(DEPENDENCY_UNAVAILABLE, f"OCR endpoint unreachable: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise PluginError(DEPENDENCY_UNAVAILABLE, "OCR endpoint returned non-JSON output.") from exc
    if not isinstance(parsed, dict):
        raise PluginError(DEPENDENCY_UNAVAILABLE, "OCR endpoint returned unexpected payload.")
    return parsed


class VlmOcrPlugin(OcrEnginePlugin):
    """HTTP OpenAI-compatible vision OCR engine for PGS and VobSub subtitle bitmaps."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "vlm_ocr",
            "formats": list(FORMATS),
            "output_formats": ["srt"],
            "supports_batch_frames": True,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors: list[str] = []
        raw_url = str(cfg.get("endpoint_url") or "").strip()
        if raw_url:
            try:
                _validate_endpoint_url(raw_url)
            except PluginError as exc:
                errors.append(str(exc))
        if not str(cfg.get("model") or "").strip():
            errors.append("Model name is required.")
        return {"valid": not errors, "errors": errors, "contributions": {}}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        checked = self.validate(config, ctx)
        if not checked["valid"]:
            return {"ok": False, "message": "; ".join(checked["errors"])}
        endpoint = _validate_endpoint_url(str(config.get("endpoint_url") or ""))
        headers = {"Accept": "application/json"}
        api_key = str((secrets or {}).get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return await asyncio.to_thread(_probe_models, f"{endpoint}/models", headers, 10.0)

    async def recognize(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        cfg = request.get("config") if isinstance(request.get("config"), Mapping) else {}
        secrets = request.get("secrets") if isinstance(request.get("secrets"), Mapping) else {}
        endpoint = _validate_endpoint_url(str(request.get("endpoint_url") or cfg.get("endpoint_url") or ""))
        model = str(request.get("model") or cfg.get("model") or "").strip()
        if not model:
            raise PluginError(INVALID_CONFIG, "Model name is required.")
        language = str(request.get("language") or "en").strip()
        frames = request.get("frames") or []
        if not isinstance(frames, list):
            raise PluginError(INVALID_CONFIG, "frames must be a list of image cue descriptors.")

        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        api_key = str(secrets.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        recognized_cues: list[dict[str, Any]] = []
        warnings: list[str] = []
        total = max(1, len(frames))
        for idx, frame in enumerate(frames):
            if ctx.is_cancelled:
                break
            ctx.progress(idx + 1, total, f"Recognizing subtitle frame {idx + 1}/{total}")
            if not isinstance(frame, Mapping):
                continue
            image_b64 = str(frame.get("image_b64") or "").strip()
            mime = str(frame.get("mime_type") or "image/png").strip()
            if not image_b64:
                warnings.append(f"Frame {idx + 1} had no image_b64 payload and was skipped.")
                continue
            payload = {
                "model": model,
                "temperature": 0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Transcribe the exact {language} subtitle text shown in this image. "
                                    "Return only the subtitle text with no commentary."
                                ),
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{image_b64}"},
                            },
                        ],
                    }
                ],
            }
            data = await asyncio.to_thread(
                _post_json, f"{endpoint}/chat/completions", payload, headers, 60.0
            )
            choices = data.get("choices") or []
            text = ""
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message") if isinstance(choices[0], Mapping) else {}
                text = str((msg or {}).get("content") or "").strip()
            recognized_cues.append(
                {
                    "index": idx + 1,
                    "start_ms": int(frame.get("start_ms", idx * 2000)),
                    "end_ms": int(frame.get("end_ms", (idx + 1) * 2000)),
                    "text": text,
                }
            )

        return {
            "content": _build_srt(recognized_cues),
            "format": "srt",
            "language": language,
            "cues": recognized_cues,
            "warnings": warnings,
        }

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if action == "test":
            return await self.test(config, secrets, ctx)
        return {"ok": False, "message": f"Unknown action: {action}"}
