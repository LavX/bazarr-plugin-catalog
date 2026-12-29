"""Schema validation, cron checks, language normalization, and contribution building."""

from __future__ import annotations

import collections
import json
import math
import re
from typing import Any, Mapping, Sequence

from bazarr_plugin_sdk.contributions import (
    CANONICAL_EVENTS as ALLOWED_EVENTS,
    MAX_INTERVAL_DAYS,
    MAX_WEBHOOKS,
    MEDIA_TYPES as ALLOWED_MEDIA_SET,
    MIN_INTERVAL_MINUTES,
    empty_contributions,
    validate_cron_expression,
    validate_schedule as _sdk_validate_schedule,
)

MAX_WORKFLOWS = 32
MAX_STEPS = 12
MAX_TRIGGERS = 8
MAX_JSON_CHARS = 65536
MAX_DURATION_SECONDS = 86400
DEFAULT_DURATION_SECONDS = 1800

SLUG_RE = re.compile(r"\A[a-z][a-z0-9_-]{1,63}\Z")
KEY_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
CAPABILITY_RE = re.compile(r"\A[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*\Z")
IDEM_KEY_RE = re.compile(r"\A[^\x00-\x1f\x7f]{1,128}\Z")
LAYOUT_NODE_ID_RE = re.compile(r"\A[a-z][a-z0-9_:-]{0,63}\Z")

ALLOWED_MEDIA_TYPES = tuple(sorted(ALLOWED_MEDIA_SET))
ALLOWED_MODES = frozenset({"manual", "provider"})
ALLOWED_TRI = frozenset({"any", "only", "exclude"})
ALLOWED_STEP_KINDS = frozenset({
    "transcriber",
    "post_processor",
    "translator",
    "builtin_tool",
    "provider_search",
    "context_enrich",
})
ALLOWED_BUILTIN_TOOLS = frozenset({"sync", "mods", "extract", "ocr"})
ALLOWED_ON_ERROR = frozenset({"fail", "skip", "fallback"})
ALLOWED_SCOPES = frozenset({"missing_subtitles", "existing_subtitles", "all_matching"})
ALLOWED_FORMATS = frozenset({"srt", "ass", "ssa", "vtt"})
ALLOWED_PREV_STATUS = frozenset({"ok", "skipped", "failed"})
ALLOWED_WHEN_KEYS = frozenset({
    "source_lang_in",
    "source_lang_not_in",
    "source_lang_ne_target",
    "score_lt",
    "score_gte",
    "target_missing",
    "prev_step_status",
    "format_in",
})
HOST_ONLY_SECRET_FIELDS = frozenset({"webhook_secret"})

_LANG_ALIASES: dict[str, str] = {
    "af": "afr", "ar": "ara", "be": "bel", "bg": "bul", "bn": "ben", "bs": "bos",
    "ca": "cat", "cs": "ces", "cze": "ces", "cy": "cym", "wel": "cym", "da": "dan",
    "de": "deu", "ger": "deu", "el": "ell", "gre": "ell", "en": "eng", "es": "spa",
    "et": "est", "eu": "eus", "baq": "eus", "fa": "fas", "per": "fas", "fi": "fin",
    "fr": "fra", "fre": "fra", "ga": "gle", "gl": "glg", "he": "heb", "iw": "heb",
    "hi": "hin", "hr": "hrv", "hu": "hun", "hy": "hye", "arm": "hye", "id": "ind",
    "is": "isl", "ice": "isl", "it": "ita", "ja": "jpn", "ka": "kat", "geo": "kat",
    "ko": "kor", "lt": "lit", "lv": "lav", "mk": "mkd", "mac": "mkd", "mr": "mar",
    "ms": "msa", "may": "msa", "mt": "mlt", "nb": "nor", "ne": "nep", "nl": "nld",
    "dut": "nld", "nn": "nor", "no": "nor", "pl": "pol", "pt": "por", "ro": "ron",
    "rum": "ron", "ru": "rus", "sk": "slk", "slo": "slk", "sl": "slv", "sq": "sqi",
    "alb": "sqi", "sr": "srp", "sv": "swe", "sw": "swa", "ta": "tam", "te": "tel",
    "th": "tha", "tl": "tgl", "tr": "tur", "uk": "ukr", "ur": "urd", "vi": "vie",
    "zh": "zho", "chi": "zho", "pb": "pob", "zt": "zht", "ea": "spl",
}

# The variants Bazarr lists as languages of their own. Any other region or script is the plain language.
_VARIANT_SUBTAGS: dict[tuple[str, str], str] = {
    ("por", "br"): "pob",
    ("zho", "tw"): "zht", ("zho", "hk"): "zht", ("zho", "hant"): "zht",
    ("spa", "mx"): "spl", ("spa", "419"): "spl", ("spa", "la"): "spl",
}
# Per variant: Bazarr's code, and the plain language transcribers and provider searches know.
_VARIANT_CODES: dict[str, tuple[str, str]] = {"pob": ("pb", "pt"), "zht": ("zt", "zh"), "spl": ("ea", "es")}
# Written differently from the plain language, so a transcript in that language is not yet the variant.
_VARIANTS_WITH_OWN_SCRIPT = frozenset({"zht"})


def normalize_lang(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw or raw == "*":
        return raw
    base, *subtags = raw.split(":", 1)[0].replace("_", "-").split("-")
    base = _LANG_ALIASES.get(base.strip(), base.strip())
    for subtag in subtags:
        variant = _VARIANT_SUBTAGS.get((base, subtag.strip()))
        if variant is not None:
            return variant
    return base


def requested_lang(code: str, country: Any = None, script: Any = None) -> str:
    """Bazarr's code for the variant a request asks for, or ``code`` unchanged when it asks for none.

    Provider requests name the plain language and send the country and script beside it.
    """
    variant = normalize_lang("-".join(str(part) for part in (code, script, country) if part))
    return _VARIANT_CODES[variant][0] if variant in _VARIANT_CODES else code


def plain_lang(code: str) -> str:
    """The plain language of a variant, or ``code`` unchanged."""
    variant = normalize_lang(code)
    return _VARIANT_CODES[variant][1] if variant in _VARIANT_CODES else code


def transcript_lang(heard: str, target: str) -> str:
    """The language of a transcript: ``target`` when speech in it cannot be told from ``heard``."""
    wanted = normalize_lang(target)
    if (
        wanted in _VARIANT_CODES
        and wanted not in _VARIANTS_WITH_OWN_SCRIPT
        and normalize_lang(heard) == normalize_lang(plain_lang(target))
    ):
        return target
    return heard


def parse_lang_tag(raw: Any) -> tuple[str, bool, bool]:
    parts = str(raw or "").strip().split(":")
    code = parts[0].strip().lower()
    flags = {p.strip().lower() for p in parts[1:]}
    return code, ("hi" in flags), ("forced" in flags)


def format_lang_tag(code: str, hi: bool, forced: bool) -> str:
    out = code.strip().lower()
    if hi:
        out += ":hi"
    if forced:
        out += ":forced"
    return out


def normalize_media_type(value: Any) -> str:
    norm = str(value or "").strip().lower()
    return "episode" if norm == "series" else norm


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_int(value: Any, label: str, low: int, high: int, errors: list[str], default: int) -> int:
    if value is None:
        return default
    if not _is_int(value) or not (low <= value <= high):
        errors.append(f"{label} must be an integer between {low} and {high}.")
        return default
    return int(value)


def _check_bool(value: Any, label: str, errors: list[str], default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        errors.append(f"{label} must be true or false.")
        return default
    return value


def _check_str_list(value: Any, label: str, errors: list[str], *, lower: bool = False) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f"{label} must be a list of strings.")
        return []
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{label}[{idx}] must be a non-empty string.")
            continue
        cleaned = item.strip().lower() if lower else item.strip()
        if cleaned not in out:
            out.append(cleaned)
    return out


def _check_int_list(value: Any, label: str, errors: list[str]) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f"{label} must be a list of positive integers.")
        return []
    out: list[int] = []
    for idx, item in enumerate(value):
        if not _is_int(item) or item <= 0:
            errors.append(f"{label}[{idx}] must be a positive integer.")
            continue
        if item not in out:
            out.append(int(item))
    return out


def validate_schedule(schedule: Any, label: str, errors: list[str]) -> dict[str, Any]:
    """Validate a task schedule using ``bazarr_plugin_sdk.contributions.validate_schedule``."""
    try:
        return _sdk_validate_schedule(schedule)
    except ValueError as exc:
        errors.append(f"{label}: {exc}.")
        return {"type": "manual"}


def _validate_when(raw: Any, label: str, errors: list[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        errors.append(f"{label} must be an object.")
        return {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if key not in ALLOWED_WHEN_KEYS:
            errors.append(f"{label} has unsupported key '{key}'.")
            continue
        if key in ("source_lang_in", "source_lang_not_in"):
            out[key] = _check_str_list(val, f"{label}.{key}", errors, lower=True)
        elif key in ("source_lang_ne_target", "target_missing"):
            out[key] = _check_bool(val, f"{label}.{key}", errors, False)
        elif key in ("score_lt", "score_gte"):
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0 <= float(val) <= 100):
                errors.append(f"{label}.{key} must be a number between 0 and 100.")
            else:
                out[key] = float(val)
        elif key == "prev_step_status":
            items = _check_str_list(val, f"{label}.{key}", errors, lower=True)
            for item in items:
                if item not in ALLOWED_PREV_STATUS:
                    errors.append(f"{label}.prev_step_status contains invalid status '{item}'.")
            out[key] = items
        elif key == "format_in":
            items = _check_str_list(val, f"{label}.{key}", errors, lower=True)
            for item in items:
                if item not in ALLOWED_FORMATS:
                    errors.append(f"{label}.format_in contains invalid format '{item}'.")
            out[key] = items
    return out


def _validate_step_target(kind: str, raw: Any, label: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"{label} must be an object.")
        return {}
    target = dict(raw)
    if target.get("plugin_id") == "workflow":
        errors.append(f"{label} cannot target the workflow plugin recursively.")
    if kind == "builtin_tool":
        tool = target.get("tool")
        if not isinstance(tool, str) or tool not in ALLOWED_BUILTIN_TOOLS:
            errors.append(f"{label}.tool must be one of: {', '.join(sorted(ALLOWED_BUILTIN_TOOLS))}.")
    elif kind == "post_processor":
        pid = target.get("plugin_id")
        cap = target.get("capability")
        if pid is None and cap is None:
            target["plugin_id"] = "auto"
        if cap is not None and (not isinstance(cap, str) or not CAPABILITY_RE.match(cap)):
            errors.append(f"{label}.capability must look like name.v1.")
        if pid is not None and not isinstance(pid, str):
            errors.append(f"{label}.plugin_id must be a string.")
    elif kind == "transcriber":
        pid = target.get("plugin_id")
        cap = target.get("capability")
        if pid is None and cap is None:
            target["plugin_id"] = "auto"
        if pid is not None and not isinstance(pid, str):
            errors.append(f"{label}.plugin_id must be a string.")
        if cap is not None and (not isinstance(cap, str) or not CAPABILITY_RE.match(cap)):
            errors.append(f"{label}.capability must look like name.v1.")
    elif kind == "translator":
        if "engine" not in target and "engine_id" not in target and "connection_id" not in target:
            target["engine"] = "default"
    elif kind == "context_enrich":
        pid = target.get("plugin_id")
        cap = target.get("capability")
        if pid is None and cap is None:
            target["capability"] = "context_memory.v1"
        if cap is not None and (not isinstance(cap, str) or not CAPABILITY_RE.match(cap)):
            errors.append(f"{label}.capability must look like name.v1.")
        if pid is not None and not isinstance(pid, str):
            errors.append(f"{label}.plugin_id must be a string.")
    elif kind == "provider_search":
        if "providers" in target:
            _check_str_list(target["providers"], f"{label}.providers", errors, lower=True)
        else:
            target["providers"] = ["all"]
        if "min_score" in target:
            ms = target["min_score"]
            if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not (0 <= float(ms) <= 100):
                errors.append(f"{label}.min_score must be a number between 0 and 100.")
    return target


def topological_order(steps: Sequence[Mapping[str, Any]]) -> tuple[list[str], set[str]]:
    """Return ``(primary_ordered_ids, fallback_target_ids)`` or raise ``ValueError`` on cycles."""
    by_id = {step["id"]: step for step in steps}
    index_of = {step["id"]: idx for idx, step in enumerate(steps)}
    fallback_targets = {
        step["fallback_step_id"]
        for step in steps
        if step.get("on_error") == "fallback" and step.get("fallback_step_id") in by_id
    }

    adj: dict[str, set[str]] = {sid: set() for sid in by_id}
    indeg: dict[str, int] = {sid: 0 for sid in by_id}

    def _add_edge(src: str, dst: str) -> None:
        if dst not in adj[src]:
            adj[src].add(dst)
            indeg[dst] += 1

    prev_primary: str | None = None
    for step in steps:
        sid = step["id"]
        deps = step.get("depends_on")
        if deps is not None:
            for dep in deps:
                if dep in by_id:
                    _add_edge(dep, sid)
        elif sid not in fallback_targets:
            if prev_primary is not None:
                _add_edge(prev_primary, sid)
        if sid not in fallback_targets:
            prev_primary = sid
        if step.get("on_error") == "fallback" and step.get("fallback_step_id") in by_id:
            _add_edge(sid, step["fallback_step_id"])

    ready = sorted((sid for sid, deg in indeg.items() if deg == 0), key=lambda s: index_of[s])
    queue: collections.deque[str] = collections.deque(ready)
    ordered: list[str] = []
    while queue:
        cur = queue.popleft()
        ordered.append(cur)
        newly_ready: list[str] = []
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            merged = sorted(list(queue) + newly_ready, key=lambda s: index_of[s])
            queue = collections.deque(merged)

    if len(ordered) != len(by_id):
        raise ValueError("workflow steps contain a cycle")

    ancestors: dict[str, set[str]] = {sid: set() for sid in by_id}
    for cur in ordered:
        reachable = ancestors[cur] | {cur}
        for nxt in adj[cur]:
            ancestors[nxt].update(reachable)

    for step in steps:
        if step.get("on_error") == "fallback" and step.get("fallback_step_id") in by_id:
            src = step["id"]
            fb = step["fallback_step_id"]
            allowed = ancestors[src] | {src}
            for dep in by_id[fb].get("depends_on") or ():
                if dep in by_id and dep not in allowed:
                    raise ValueError(
                        f"fallback step '{fb}' cannot depend on '{dep}', which is not guaranteed to run before '{src}'"
                    )

    primary = [sid for sid in ordered if sid not in fallback_targets]
    return primary, fallback_targets


def _validate_steps(raw_steps: Any, label: str, errors: list[str]) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        errors.append(f"{label} must be a non-empty list of steps.")
        return []
    if len(raw_steps) > MAX_STEPS:
        errors.append(f"{label} may contain at most {MAX_STEPS} steps.")
        return []
    steps: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_steps):
        where = f"{label}[{idx}]"
        if not isinstance(raw, Mapping):
            errors.append(f"{where} must be an object.")
            continue
        sid = raw.get("id")
        if not isinstance(sid, str) or not SLUG_RE.match(sid):
            errors.append(f"{where}.id must match ^[a-z][a-z0-9_-]{{1,63}}$.")
            continue
        if sid in seen_ids:
            errors.append(f"{where}.id '{sid}' is duplicated.")
            continue
        seen_ids.add(sid)

        kind = raw.get("kind")
        if kind == "workflow":
            errors.append(f"{where}.kind cannot be 'workflow' (nested workflows are disallowed).")
            continue
        if not isinstance(kind, str) or kind not in ALLOWED_STEP_KINDS:
            errors.append(f"{where}.kind must be one of: {', '.join(sorted(ALLOWED_STEP_KINDS))}.")
            continue

        target = _validate_step_target(kind, raw.get("target") or {}, f"{where}.target", errors)
        raw_params = raw.get("params")
        if raw_params is not None and not isinstance(raw_params, Mapping):
            errors.append(f"{where}.params must be an object.")
            params: dict[str, Any] = {}
        else:
            params = dict(raw_params or {})

        when = _validate_when(raw.get("when"), f"{where}.when", errors)
        on_error = str(raw.get("on_error") or "fail").strip().lower()
        if on_error not in ALLOWED_ON_ERROR:
            errors.append(f"{where}.on_error must be 'fail', 'skip', or 'fallback'.")
            on_error = "fail"
        fallback_step_id = raw.get("fallback_step_id")
        if fallback_step_id is not None and not isinstance(fallback_step_id, str):
            errors.append(f"{where}.fallback_step_id must be a string.")
            fallback_step_id = None

        raw_deps = raw.get("depends_on")
        deps: list[str] | None = None
        if raw_deps is not None:
            deps = _check_str_list(raw_deps, f"{where}.depends_on", errors)

        timeout_seconds: int | None = None
        if raw.get("timeout_seconds") is not None:
            timeout_seconds = _check_int(
                raw.get("timeout_seconds"), f"{where}.timeout_seconds", 1, MAX_DURATION_SECONDS, errors, 300
            )

        step_label = raw.get("label") or raw.get("name") or sid
        if not isinstance(step_label, str) or not step_label.strip():
            step_label = sid

        step_obj: dict[str, Any] = {
            "id": sid,
            "label": step_label.strip()[:120],
            "kind": kind,
            "target": target,
            "params": params,
            "when": when,
            "on_error": on_error,
        }
        if fallback_step_id is not None:
            step_obj["fallback_step_id"] = fallback_step_id
        if deps is not None:
            step_obj["depends_on"] = deps
        if timeout_seconds is not None:
            step_obj["timeout_seconds"] = timeout_seconds
        steps.append(step_obj)

    for step in steps:
        sid = step["id"]
        if step.get("depends_on") is not None:
            for dep in step["depends_on"]:
                if dep == sid:
                    errors.append(f"{label}.{sid}.depends_on cannot reference itself.")
                elif dep not in seen_ids:
                    errors.append(f"{label}.{sid}.depends_on references unknown step '{dep}'.")
        if step["on_error"] == "fallback":
            fb = step.get("fallback_step_id")
            if not fb:
                errors.append(f"{label}.{sid} requires fallback_step_id when on_error is 'fallback'.")
            elif fb == sid:
                errors.append(f"{label}.{sid}.fallback_step_id cannot reference itself.")
            elif fb not in seen_ids:
                errors.append(f"{label}.{sid}.fallback_step_id references unknown step '{fb}'.")
        elif step.get("fallback_step_id"):
            errors.append(f"{label}.{sid}.fallback_step_id is only allowed when on_error is 'fallback'.")

    if steps and not any(err.startswith(label) for err in errors):
        try:
            topological_order(steps)
        except ValueError as exc:
            errors.append(f"{label}: {exc}.")
    return steps


def _validate_match(raw: Any, label: str, errors: list[str]) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        errors.append(f"{label} must be an object.")
        return {
            "media_types": list(ALLOWED_MEDIA_TYPES),
            "target_languages": ["*"],
            "hi": "any",
            "forced": "any",
            "requires_existing_subtitle": False,
        }
    raw_media = raw.get("media_types")
    if raw_media is None:
        media_types = list(ALLOWED_MEDIA_TYPES)
    else:
        media_types = []
        for item in _check_str_list(raw_media, f"{label}.media_types", errors, lower=True):
            norm = normalize_media_type(item)
            if norm not in ALLOWED_MEDIA_SET:
                errors.append(f"{label}.media_types contains unsupported value '{item}'.")
            elif norm not in media_types:
                media_types.append(norm)
        if not media_types:
            errors.append(f"{label}.media_types must not be empty.")

    raw_langs = raw.get("target_languages")
    target_languages = ["*"] if raw_langs is None else _check_str_list(raw_langs, f"{label}.target_languages", errors, lower=True)
    if not target_languages:
        errors.append(f"{label}.target_languages must not be empty.")

    hi = str(raw.get("hi") or "any").strip().lower()
    if hi not in ALLOWED_TRI:
        errors.append(f"{label}.hi must be 'any', 'only', or 'exclude'.")
        hi = "any"
    forced = str(raw.get("forced") or "any").strip().lower()
    if forced not in ALLOWED_TRI:
        errors.append(f"{label}.forced must be 'any', 'only', or 'exclude'.")
        forced = "any"
    requires_existing = _check_bool(raw.get("requires_existing_subtitle"), f"{label}.requires_existing_subtitle", errors, False)
    return {
        "media_types": media_types,
        "target_languages": target_languages,
        "hi": hi,
        "forced": forced,
        "requires_existing_subtitle": requires_existing,
    }


def _validate_task(raw: Any, label: str, requires_existing: bool, errors: list[str]) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        errors.append(f"{label} must be an object.")
        return None
    enabled = _check_bool(raw.get("enabled"), f"{label}.enabled", errors, False)
    raw_schedule = raw.get("schedule")
    if raw_schedule is None:
        if enabled:
            errors.append(f"{label}.schedule is required when task.enabled is true.")
        schedule: dict[str, Any] = {"type": "manual"}
    else:
        schedule = validate_schedule(raw_schedule, f"{label}.schedule", errors)

    scope = str(raw.get("scope") or "missing_subtitles").strip().lower()
    if scope not in ALLOWED_SCOPES:
        errors.append(f"{label}.scope must be one of: {', '.join(sorted(ALLOWED_SCOPES))}.")
    elif scope == "missing_subtitles" and requires_existing:
        errors.append(f"{label}.scope cannot be 'missing_subtitles' when match.requires_existing_subtitle is true.")

    max_items = _check_int(raw.get("max_items_per_run"), f"{label}.max_items_per_run", 1, 500, errors, 25)
    only_unprocessed = _check_bool(raw.get("only_unprocessed"), f"{label}.only_unprocessed", errors, True)
    continue_on_error = _check_bool(raw.get("continue_on_error"), f"{label}.continue_on_error", errors, True)
    profile_ids = _check_int_list(raw.get("profile_ids"), f"{label}.profile_ids", errors)
    return {
        "enabled": enabled,
        "schedule": schedule,
        "scope": scope,
        "max_items_per_run": max_items,
        "only_unprocessed": only_unprocessed,
        "continue_on_error": continue_on_error,
        "profile_ids": profile_ids,
    }


def _validate_triggers(
    raw_triggers: Any,
    label: str,
    wf_id: str,
    requires_existing: bool,
    seen_webhook_ids: set[str],
    errors: list[str],
) -> list[dict[str, Any]]:
    if raw_triggers is None:
        return []
    if not isinstance(raw_triggers, list):
        errors.append(f"{label} must be a list.")
        return []
    if len(raw_triggers) > MAX_TRIGGERS:
        errors.append(f"{label} may contain at most {MAX_TRIGGERS} triggers.")
        return []
    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_triggers):
        where = f"{label}[{idx}]"
        if not isinstance(raw, Mapping):
            errors.append(f"{where} must be an object.")
            continue
        ttype = raw.get("type")
        if ttype == "event":
            ev_name = raw.get("event")
            if not isinstance(ev_name, str) or ev_name not in ALLOWED_EVENTS:
                errors.append(f"{where}.event must be one of: {', '.join(sorted(ALLOWED_EVENTS))}.")
                continue
            if ev_name in ("subtitle_downloaded", "subtitle_upgraded") and not requires_existing:
                errors.append(
                    f"{where}.event '{ev_name}' requires match.requires_existing_subtitle to be true."
                )
            enabled = _check_bool(raw.get("enabled"), f"{where}.enabled", errors, True)
            raw_filters = raw.get("filters")
            if raw_filters is None:
                raw_filters = {}
            elif not isinstance(raw_filters, Mapping):
                errors.append(f"{where}.filters must be an object.")
                raw_filters = {}
            media_types = []
            for item in _check_str_list(raw_filters.get("media_types"), f"{where}.filters.media_types", errors, lower=True):
                norm = normalize_media_type(item)
                if norm not in ALLOWED_MEDIA_SET:
                    errors.append(f"{where}.filters.media_types contains unsupported value '{item}'.")
                elif norm not in media_types:
                    media_types.append(norm)
            min_score = raw_filters.get("min_score")
            max_score = raw_filters.get("max_score")
            if min_score is not None:
                min_score = _check_int(min_score, f"{where}.filters.min_score", 0, 100, errors, 0)
            if max_score is not None:
                max_score = _check_int(max_score, f"{where}.filters.max_score", 0, 100, errors, 100)
            if min_score is not None and max_score is not None and min_score > max_score:
                errors.append(f"{where}.filters.min_score must not exceed max_score.")
            filters = {
                "providers": _check_str_list(raw_filters.get("providers"), f"{where}.filters.providers", errors, lower=True),
                "exclude_providers": _check_str_list(
                    raw_filters.get("exclude_providers"), f"{where}.filters.exclude_providers", errors, lower=True
                ),
                "media_types": media_types,
                "languages": _check_str_list(raw_filters.get("languages"), f"{where}.filters.languages", errors, lower=True),
                "min_score": min_score,
                "max_score": max_score,
                "skip_generated": _check_bool(raw_filters.get("skip_generated"), f"{where}.filters.skip_generated", errors, True),
                "skip_manual": _check_bool(raw_filters.get("skip_manual"), f"{where}.filters.skip_manual", errors, False),
                "skip_upgrade": _check_bool(raw_filters.get("skip_upgrade"), f"{where}.filters.skip_upgrade", errors, False),
                "profile_ids": _check_int_list(raw_filters.get("profile_ids"), f"{where}.filters.profile_ids", errors),
            }
            out.append({
                "type": "event",
                "event": ev_name,
                "enabled": enabled,
                "filters": filters,
                "max_items_per_burst": _check_int(raw.get("max_items_per_burst"), f"{where}.max_items_per_burst", 1, 100, errors, 25),
                "cooldown_seconds": _check_int(raw.get("cooldown_seconds"), f"{where}.cooldown_seconds", 0, 86400, errors, 0),
            })
        elif ttype == "webhook":
            hook_id = raw.get("id") if raw.get("id") is not None else wf_id
            if not isinstance(hook_id, str) or not SLUG_RE.match(hook_id):
                errors.append(f"{where}.id must match ^[a-z][a-z0-9_-]{{1,63}}$.")
                continue
            if hook_id in seen_webhook_ids:
                errors.append(f"{where}.id '{hook_id}' duplicates another webhook id.")
                continue
            seen_webhook_ids.add(hook_id)
            enabled = _check_bool(raw.get("enabled"), f"{where}.enabled", errors, False)
            require_sig = _check_bool(raw.get("require_signature"), f"{where}.require_signature", errors, False)
            secret_field = raw.get("secret_field") if raw.get("secret_field") is not None else "webhook_secret"
            if not isinstance(secret_field, str) or not KEY_RE.match(secret_field):
                errors.append(f"{where}.secret_field must be a valid field key.")
                secret_field = "webhook_secret"
            elif require_sig and secret_field not in HOST_ONLY_SECRET_FIELDS:
                errors.append(f"{where}.secret_field '{secret_field}' must name a declared host_only secret field.")
            out.append({
                "type": "webhook",
                "id": hook_id,
                "enabled": enabled,
                "require_signature": require_sig,
                "secret_field": secret_field,
                "allow_batch": _check_bool(raw.get("allow_batch"), f"{where}.allow_batch", errors, False),
                "max_targets": _check_int(raw.get("max_targets"), f"{where}.max_targets", 1, 100, errors, 10),
                "allow_param_overrides": _check_bool(
                    raw.get("allow_param_overrides"), f"{where}.allow_param_overrides", errors, False
                ),
                "rate_limit_per_minute": _check_int(
                    raw.get("rate_limit_per_minute"), f"{where}.rate_limit_per_minute", 1, 120, errors, 30
                ),
            })
        else:
            errors.append(f"{where}.type must be 'event' or 'webhook'.")
    return out


def _validate_layout(raw: Any, label: str, errors: list[str]) -> dict[str, Any] | None:
    """Validate optional visual canvas layout metadata (node coordinates and viewport)."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        errors.append(f"{label} must be an object.")
        return None
    out: dict[str, Any] = {}
    raw_nodes = raw.get("nodes")
    if raw_nodes is not None:
        if not isinstance(raw_nodes, Mapping):
            errors.append(f"{label}.nodes must be an object.")
        elif len(raw_nodes) > 48:
            errors.append(f"{label}.nodes may contain at most 48 entries.")
        else:
            nodes: dict[str, dict[str, float]] = {}
            for key, pos in raw_nodes.items():
                if not isinstance(key, str) or not LAYOUT_NODE_ID_RE.match(key):
                    errors.append(f"{label}.nodes contains invalid node key '{key}'.")
                    continue
                if not isinstance(pos, Mapping):
                    errors.append(f"{label}.nodes.{key} must be an object with x and y.")
                    continue
                x = pos.get("x")
                y = pos.get("y")
                if (
                    isinstance(x, bool)
                    or isinstance(y, bool)
                    or not isinstance(x, (int, float))
                    or not isinstance(y, (int, float))
                    or not math.isfinite(float(x))
                    or not math.isfinite(float(y))
                    or not (-20000.0 <= float(x) <= 20000.0)
                    or not (-20000.0 <= float(y) <= 20000.0)
                ):
                    errors.append(f"{label}.nodes.{key} coordinates must be finite numbers between -20000 and 20000.")
                    continue
                nodes[key] = {"x": round(float(x), 1), "y": round(float(y), 1)}
            if nodes:
                out["nodes"] = nodes
    raw_vp = raw.get("viewport")
    if raw_vp is not None:
        if not isinstance(raw_vp, Mapping):
            errors.append(f"{label}.viewport must be an object.")
        else:
            vx, vy, vz = raw_vp.get("x"), raw_vp.get("y"), raw_vp.get("zoom")
            if (
                any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (vx, vy, vz))
                or not all(math.isfinite(float(v)) for v in (vx, vy, vz))
                or not (-50000.0 <= float(vx) <= 50000.0)
                or not (-50000.0 <= float(vy) <= 50000.0)
                or not (0.2 <= float(vz) <= 2.5)
            ):
                errors.append(f"{label}.viewport must have finite x, y, and zoom (0.2 to 2.5).")
            else:
                out["viewport"] = {
                    "x": round(float(vx), 1),
                    "y": round(float(vy), 1),
                    "zoom": round(float(vz), 3),
                }
    return out or None


def validate_workflows_list(raw: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate and normalize a decoded list of workflow objects."""
    errors: list[str] = []
    if not isinstance(raw, list):
        return [], ["workflows_json must decode to a JSON array."]
    if len(raw) > MAX_WORKFLOWS:
        return [], [f"workflows_json may contain at most {MAX_WORKFLOWS} workflows."]

    workflows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_webhooks: set[str] = set()

    for idx, item in enumerate(raw):
        where = f"workflows[{idx}]"
        if not isinstance(item, Mapping):
            errors.append(f"{where} must be an object.")
            continue
        wf_id = item.get("id")
        if not isinstance(wf_id, str) or not SLUG_RE.match(wf_id):
            errors.append(f"{where}.id must match ^[a-z][a-z0-9_-]{{1,63}}$.")
            continue
        if wf_id in seen_ids:
            errors.append(f"{where}.id '{wf_id}' is duplicated.")
            continue
        seen_ids.add(wf_id)

        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            errors.append(f"{where}.name must be a non-empty string up to 128 characters.")
            name_str = wf_id
        else:
            name_str = name.strip()

        desc = item.get("description") or ""
        if not isinstance(desc, str) or len(desc) > 512:
            errors.append(f"{where}.description must be a string up to 512 characters.")
            desc_str = ""
        else:
            desc_str = desc.strip()

        enabled = _check_bool(item.get("enabled"), f"{where}.enabled", errors, True)
        raw_modes = item.get("modes")
        modes = ["manual"] if raw_modes is None else _check_str_list(raw_modes, f"{where}.modes", errors, lower=True)
        for mode in modes:
            if mode not in ALLOWED_MODES:
                errors.append(f"{where}.modes contains unsupported mode '{mode}'.")
        allow_upgrades = _check_bool(item.get("allow_upgrades"), f"{where}.allow_upgrades", errors, False)
        max_duration = _check_int(
            item.get("max_duration_seconds"),
            f"{where}.max_duration_seconds",
            1,
            MAX_DURATION_SECONDS,
            errors,
            DEFAULT_DURATION_SECONDS,
        )
        match = _validate_match(item.get("match"), f"{where}.match", errors)
        task = _validate_task(item.get("task"), f"{where}.task", match["requires_existing_subtitle"], errors)
        triggers = _validate_triggers(
            item.get("triggers"),
            f"{where}.triggers",
            wf_id,
            match["requires_existing_subtitle"],
            seen_webhooks,
            errors,
        )
        steps = _validate_steps(item.get("steps"), f"{where}.steps", errors)
        layout = _validate_layout(item.get("layout"), f"{where}.layout", errors)

        wf_obj: dict[str, Any] = {
            "id": wf_id,
            "name": name_str,
            "description": desc_str,
            "enabled": enabled,
            "modes": modes,
            "allow_upgrades": allow_upgrades,
            "max_duration_seconds": max_duration,
            "match": match,
            "triggers": triggers,
            "steps": steps,
        }
        if task is not None:
            wf_obj["task"] = task
        if layout is not None:
            wf_obj["layout"] = layout
        workflows.append(wf_obj)

    emitted_webhooks = sum(
        1
        for wf in workflows
        if wf.get("enabled", True)
        for trig in (wf.get("triggers") or ())
        if trig.get("type") == "webhook"
    )
    if emitted_webhooks > MAX_WEBHOOKS:
        errors.append(
            f"workflows_json may emit at most {MAX_WEBHOOKS} webhooks across enabled workflows (found {emitted_webhooks})."
        )

    return workflows, errors


def parse_workflows(config: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], list[str]]:
    cfg = config if isinstance(config, Mapping) else {}
    raw_text = cfg.get("workflows_json")
    if raw_text is None or raw_text == "":
        return [], []
    if not isinstance(raw_text, str):
        return [], ["workflows_json must be a JSON string."]
    if len(raw_text) > MAX_JSON_CHARS:
        return [], [f"workflows_json exceeds {MAX_JSON_CHARS} characters."]
    try:
        decoded = json.loads(
            raw_text,
            parse_constant=lambda _tok: (_ for _ in ()).throw(ValueError("non-finite JSON constant")),
        )
    except ValueError as exc:
        return [], [f"workflows_json is not valid JSON: {exc}."]
    return validate_workflows_list(decoded)


def build_contributions(workflows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Build a host-compliant contributions dict from normalized workflows."""
    subtitle_actions: list[dict[str, Any]] = []
    media_actions: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    seen_events: set[str] = set()
    webhooks: list[dict[str, Any]] = []
    fallback_options: list[dict[str, str]] = []

    for wf in workflows:
        if not wf.get("enabled", True):
            continue
        wf_id = wf["id"]
        name = wf["name"]
        desc = wf.get("description") or ""
        match = wf.get("match") or {}
        media_types = list(match.get("media_types") or ALLOWED_MEDIA_TYPES)
        req_existing = bool(match.get("requires_existing_subtitle", False))
        modes = set(wf.get("modes") or ())

        if "manual" in modes:
            action = {
                "id": wf_id,
                "label": name,
                "description": desc,
                "op": "run",
                "media_types": media_types,
                "requires_existing_subtitle": req_existing,
                "group": "Workflows",
            }
            if req_existing:
                subtitle_actions.append(action)
            else:
                media_actions.append(action)
                subtitle_actions.append(dict(action, media_types=list(media_types)))

        if "provider" in modes:
            fallback_options.append({
                "id": wf_id,
                "label": name,
                "description": desc[:256],
            })

        task = wf.get("task")
        if isinstance(task, Mapping) and task.get("enabled") and isinstance(task.get("schedule"), Mapping):
            tasks.append({
                "id": wf_id,
                "name": f"Workflow: {name}"[:160],
                "schedule": dict(task["schedule"]),
            })

        for trig in wf.get("triggers") or ():
            if trig.get("type") == "event" and trig.get("enabled", True):
                ev_name = trig["event"]
                if ev_name not in seen_events:
                    seen_events.add(ev_name)
                    events.append({"event": ev_name, "priority": 100})
            elif trig.get("type") == "webhook":
                webhooks.append({
                    "id": trig["id"],
                    "enabled": bool(trig.get("enabled", False)),
                    "require_signature": bool(trig.get("require_signature", False)),
                    "secret_field": str(trig.get("secret_field") or "webhook_secret"),
                    "rate_limit_per_minute": int(trig.get("rate_limit_per_minute", 30)),
                })

    if len(webhooks) > MAX_WEBHOOKS:
        raise ValueError(f"at most {MAX_WEBHOOKS} webhooks may be emitted (found {len(webhooks)})")

    result = empty_contributions()
    result["subtitle_actions"] = subtitle_actions
    result["media_actions"] = media_actions
    result["tasks"] = tasks
    result["events"] = events
    result["webhooks"] = webhooks
    if fallback_options:
        result["selectable_options"]["fallback_workflow"] = fallback_options
        result["option_slots"] = {
            "fallback_workflow": {
                "label": "Pinned fallback workflow",
                "description": "Workflow used when standard subtitle providers find no match.",
            }
        }
    return result


def lang_matches_list(code: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return True
    norm = normalize_lang(code)
    for pat in patterns:
        if pat == "*":
            return True
        if normalize_lang(pat) == norm:
            return True
    return False


def tri_matches(value: bool, rule: str) -> bool:
    if rule == "only":
        return value
    if rule == "exclude":
        return not value
    return True
