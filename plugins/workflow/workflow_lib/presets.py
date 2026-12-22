"""Built-in starter workflow preset templates."""

from __future__ import annotations

import copy
from typing import Any

PRESETS: dict[str, dict[str, Any]] = {
    "transcribe_repair_translate": {
        "id": "transcribe_repair_translate",
        "name": "Transcribe, Repair, and Translate",
        "description": "Transcribe audio, run AI repair on the transcript, then translate (using Per-Title Context Memory when installed) when the target language differs.",
        "enabled": True,
        "modes": ["manual", "provider"],
        "allow_upgrades": False,
        "max_duration_seconds": 3600,
        "match": {
            "media_types": ["episode", "movie", "sports", "source"],
            "target_languages": ["*"],
            "hi": "any",
            "forced": "exclude",
            "requires_existing_subtitle": False,
        },
        "triggers": [],
        "steps": [
            {
                "id": "transcribe",
                "label": "Transcribe audio",
                "kind": "transcriber",
                "target": {"plugin_id": "auto"},
                "params": {},
                "on_error": "fail",
            },
            {
                "id": "repair",
                "label": "AI repair",
                "kind": "post_processor",
                "target": {"capability": "subtitle.repair.v1"},
                "params": {"profile": "whisper_hallucination"},
                "on_error": "skip",
            },
            {
                "id": "translate",
                "label": "Translate subtitle",
                "kind": "translator",
                "target": {"engine": "default"},
                "params": {"target_language": "$target_lang", "use_context_memory": True},
                "when": {"source_lang_ne_target": True},
                "on_error": "fail",
            },
        ],
    },
    "sync_repair": {
        "id": "sync_repair",
        "name": "Sync and Repair",
        "description": "Synchronize an existing subtitle to the video, then run formatting and timing repair.",
        "enabled": True,
        "modes": ["manual"],
        "allow_upgrades": False,
        "max_duration_seconds": 1800,
        "match": {
            "media_types": ["episode", "movie", "sports", "source"],
            "target_languages": ["*"],
            "hi": "any",
            "forced": "any",
            "requires_existing_subtitle": True,
        },
        "triggers": [],
        "steps": [
            {
                "id": "sync",
                "label": "Sync subtitle",
                "kind": "builtin_tool",
                "target": {"tool": "sync"},
                "params": {},
                "on_error": "fail",
            },
            {
                "id": "repair",
                "label": "AI repair",
                "kind": "post_processor",
                "target": {"capability": "subtitle.repair.v1"},
                "params": {"profile": "formatting_timing"},
                "on_error": "fail",
            },
        ],
    },
    "repair_translate": {
        "id": "repair_translate",
        "name": "Repair and Translate",
        "description": "Clean up an existing subtitle with AI repair, then translate when the target language differs.",
        "enabled": True,
        "modes": ["manual"],
        "allow_upgrades": False,
        "max_duration_seconds": 1800,
        "match": {
            "media_types": ["episode", "movie", "sports", "source"],
            "target_languages": ["*"],
            "hi": "any",
            "forced": "any",
            "requires_existing_subtitle": True,
        },
        "triggers": [],
        "steps": [
            {
                "id": "repair",
                "label": "AI repair",
                "kind": "post_processor",
                "target": {"capability": "subtitle.repair.v1"},
                "params": {"profile": "asr_cleanup"},
                "on_error": "fail",
            },
            {
                "id": "translate",
                "label": "Translate subtitle",
                "kind": "translator",
                "target": {"engine": "default"},
                "params": {"target_language": "$target_lang", "use_context_memory": True},
                "when": {"source_lang_ne_target": True},
                "on_error": "fail",
            },
        ],
    },
    "search_repair": {
        "id": "search_repair",
        "name": "Search and Repair",
        "description": "Search regular providers, fall back to transcription if none match, then run AI repair.",
        "enabled": True,
        "modes": ["manual", "provider"],
        "allow_upgrades": False,
        "max_duration_seconds": 3600,
        "match": {
            "media_types": ["episode", "movie", "sports", "source"],
            "target_languages": ["*"],
            "hi": "any",
            "forced": "exclude",
            "requires_existing_subtitle": False,
        },
        "triggers": [],
        "steps": [
            {
                "id": "search",
                "label": "Search providers",
                "kind": "provider_search",
                "target": {"providers": ["all"]},
                "params": {},
                "on_error": "fallback",
                "fallback_step_id": "transcribe",
            },
            {
                "id": "transcribe",
                "label": "Transcribe fallback",
                "kind": "transcriber",
                "target": {"plugin_id": "auto"},
                "params": {},
                "on_error": "fail",
            },
            {
                "id": "repair",
                "label": "AI repair",
                "kind": "post_processor",
                "target": {"capability": "subtitle.repair.v1"},
                "params": {"profile": "asr_cleanup"},
                "on_error": "fail",
            },
        ],
    },
}

PRESET_IDS: tuple[str, ...] = tuple(PRESETS.keys())


def get_preset(preset_id: str) -> dict[str, Any] | None:
    template = PRESETS.get(preset_id)
    return copy.deepcopy(template) if template is not None else None
