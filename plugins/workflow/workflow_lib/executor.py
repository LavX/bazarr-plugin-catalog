"""Topological DAG workflow executor using universal host capabilities."""

from __future__ import annotations

import base64
import math
import time
from typing import Any, Mapping

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.errors import (
    BUDGET_EXCEEDED,
    CANCELLED,
    CONFLICT,
    DECLINED,
    DEPENDENCY_UNAVAILABLE,
    INVALID_CONFIG,
    NOT_FOUND,
    QUOTA_EXHAUSTED,
    RATE_LIMITED,
    TIMEOUT,
    PluginError,
)

from .schema import (
    normalize_lang,
    parse_lang_tag,
    plain_lang,
    requested_lang,
    topological_order,
    transcript_lang,
)

MAX_SUBTITLE_BYTES = 16 * 1024 * 1024
_PRESERVED_STEP_CODES = frozenset({
    CONFLICT,
    DEPENDENCY_UNAVAILABLE,
    INVALID_CONFIG,
    NOT_FOUND,
    RATE_LIMITED,
    TIMEOUT,
})


def is_abort_error(exc: PluginError) -> str | None:
    """Return ``'cancelled'`` or ``'budget_exceeded'`` when an error must never be swallowed."""
    if exc.code == CANCELLED:
        return "cancelled"
    if exc.code in (BUDGET_EXCEEDED, QUOTA_EXHAUSTED) or exc.reason == "budget_exceeded":
        return "budget_exceeded"
    return None


def _rethrow_budget_error(exc: PluginError) -> None:
    code = BUDGET_EXCEEDED if (exc.code == BUDGET_EXCEEDED or exc.reason == "budget_exceeded") else QUOTA_EXHAUSTED
    raise PluginError(code, exc.message or str(exc), reason="budget_exceeded") from exc


def _encode_subtitle(raw: bytes) -> dict[str, str]:
    """Encode subtitle bytes inline; SDK spillover packs payloads above 512 KiB."""
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise PluginError(DECLINED, "Subtitle payload exceeds 16 MiB.", reason="invalid_input")
    return {"content_b64": base64.b64encode(raw).decode("ascii")}


def _decode_subtitle(payload: Mapping[str, Any]) -> bytes:
    """Decode inline subtitle bytes after SDK spillover unpacking."""
    if isinstance(payload.get("content_b64"), str):
        raw_b64 = payload["content_b64"]
    elif isinstance(payload.get("srt_b64"), str):
        raw_b64 = payload["srt_b64"]
    elif isinstance(payload.get("content"), str):
        raw = payload["content"].encode("utf-8")
        if len(raw) > MAX_SUBTITLE_BYTES:
            raise PluginError(DECLINED, "Subtitle content exceeds 16 MiB.", reason="invalid_input")
        return raw
    else:
        raise PluginError(DECLINED, "Step returned no subtitle content.", reason="step_failed")
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise PluginError(DECLINED, "Step returned invalid base64 content.", reason="step_failed") from exc
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise PluginError(DECLINED, "Subtitle content exceeds 16 MiB.", reason="invalid_input")
    return raw


def substitute_tokens(value: Any, tokens: Mapping[str, Any]) -> Any:
    """Strictly substitute allowlisted ``$...`` tokens with no eval or shell expansion."""
    if isinstance(value, str):
        if value in ("$hi", "$forced"):
            return bool(tokens[value])
        if value in tokens:
            return str(tokens[value])
        out = value
        for key in ("$target_lang", "$source_lang", "$audio_lang", "$hi", "$forced"):
            if key in out:
                rep = "true" if (isinstance(tokens[key], bool) and tokens[key]) else (
                    "false" if isinstance(tokens[key], bool) else str(tokens[key])
                )
                out = out.replace(key, rep)
        return out
    if isinstance(value, list):
        return [substitute_tokens(item, tokens) for item in value]
    if isinstance(value, dict):
        return {k: substitute_tokens(v, tokens) for k, v in value.items()}
    return value


def evaluate_when(when: Mapping[str, Any] | None, state: Mapping[str, Any]) -> bool:
    """Evaluate a step's conditional ``when`` gate against current execution state."""
    if not when:
        return True
    src_norm = normalize_lang(state.get("source_lang") or "")
    tgt_norm = normalize_lang(state.get("target_lang") or "")
    score = state.get("score")
    fmt = str(state.get("format") or "srt").lower()
    prev_status = state.get("prev_step_status")

    if "source_lang_in" in when:
        allowed = {normalize_lang(x) for x in when["source_lang_in"]}
        if not src_norm or src_norm not in allowed:
            return False
    if "source_lang_not_in" in when:
        blocked = {normalize_lang(x) for x in when["source_lang_not_in"]}
        if src_norm and src_norm in blocked:
            return False
    if "source_lang_ne_target" in when:
        differs = bool(src_norm and tgt_norm and src_norm != tgt_norm)
        if differs != bool(when["source_lang_ne_target"]):
            return False
    if "score_lt" in when:
        if score is None or float(score) >= float(when["score_lt"]):
            return False
    if "score_gte" in when:
        if score is None or float(score) < float(when["score_gte"]):
            return False
    if "target_missing" in when:
        if bool(state.get("target_missing", False)) != bool(when["target_missing"]):
            return False
    if "prev_step_status" in when:
        if prev_status not in set(when["prev_step_status"]):
            return False
    if "format_in" in when:
        if fmt not in {str(x).lower() for x in when["format_in"]}:
            return False
    return True


def _resolve_post_processor_id(target: Mapping[str, Any], catalog: Mapping[str, Any]) -> str | None:
    plugins = [
        p for p in (catalog.get("plugins") or ())
        if isinstance(p, Mapping) and p.get("kind") == "post_processor"
    ]
    explicit = target.get("plugin_id")
    if isinstance(explicit, str) and explicit and explicit != "auto":
        for entry in plugins:
            if entry.get("id") == explicit:
                return explicit
        return None
    cap = target.get("capability")
    if isinstance(cap, str) and cap:
        for entry in plugins:
            if cap in (entry.get("provides") or ()):
                return str(entry["id"])
        return None
    return str(plugins[0]["id"]) if plugins else None


def resolve_step_availability(step: Mapping[str, Any], catalog: Mapping[str, Any]) -> tuple[bool, str]:
    kind = step["kind"]
    target = step.get("target") or {}
    if kind == "post_processor":
        pid = _resolve_post_processor_id(target, catalog)
        if pid is None:
            desc = target.get("capability") or target.get("plugin_id") or "auto"
            return False, f"no active post_processor matches {desc}"
        return True, f"post_processor:{pid}"
    if kind == "transcriber":
        plugins = [p for p in (catalog.get("plugins") or ()) if isinstance(p, Mapping) and p.get("kind") == "transcriber"]
        explicit = target.get("plugin_id")
        if isinstance(explicit, str) and explicit and explicit != "auto":
            ok = any(p.get("id") == explicit for p in plugins)
            return ok, (f"transcriber:{explicit}" if ok else f"transcriber '{explicit}' is not active")
        cap = target.get("capability")
        if isinstance(cap, str) and cap:
            match = next((p["id"] for p in plugins if cap in (p.get("provides") or ())), None)
            return (match is not None), (f"transcriber:{match}" if match else f"no active transcriber provides {cap}")
        return (bool(plugins)), (f"transcriber:{plugins[0]['id']}" if plugins else "no active transcriber plugin")
    if kind == "builtin_tool":
        tool = target.get("tool")
        tools = set(catalog.get("builtin_tools") or ())
        ok = tool in tools if tools else True
        return ok, (f"tool:{tool}" if ok else f"built-in tool '{tool}' is unavailable")
    if kind == "translator":
        return True, "host:translate"
    if kind == "provider_search":
        return True, "host:search"
    if kind == "context_enrich":
        plugins = [p for p in (catalog.get("plugins") or ()) if isinstance(p, Mapping)]
        explicit = target.get("plugin_id")
        if isinstance(explicit, str) and explicit and explicit != "auto":
            ok = any(p.get("id") == explicit for p in plugins)
            return ok, (f"context_memory:{explicit}" if ok else f"plugin '{explicit}' is not active")
        cap = str(target.get("capability") or "context_memory.v1").strip()
        match = next((str(p["id"]) for p in plugins if cap in (p.get("provides") or ())), None)
        return (match is not None), (f"context_memory:{match}" if match else f"no active plugin provides {cap}")
    return False, f"unknown step kind '{kind}'"


def _host_remaining_deadline(ctx: PluginContext) -> float | None:
    rem = getattr(ctx, "remaining_deadline", None)
    if rem is not None:
        return float(rem)
    return None


def _remaining_timeout(ctx: PluginContext, deadline: float, cap: float | None = None) -> float:
    rem = deadline - time.monotonic()
    host_rem = _host_remaining_deadline(ctx)
    if host_rem is not None:
        rem = min(rem, host_rem)
    if not math.isfinite(rem) or rem <= 0.0:
        raise PluginError(TIMEOUT, "Workflow execution exceeded its duration limit.", reason="timeout")
    if cap is not None:
        if not math.isfinite(cap) or cap <= 0.0:
            raise PluginError(DECLINED, "Step timeout must be a positive finite number.", reason="invalid_input")
        return min(rem, cap)
    return rem


def _first_concrete_lang(request: Mapping[str, Any]) -> str:
    raw_langs = request.get("languages")
    if isinstance(raw_langs, (list, tuple)):
        for entry in raw_langs:
            if isinstance(entry, Mapping):
                code = str(entry.get("alpha3") or entry.get("code") or entry.get("language") or "").strip().lower()
                code = requested_lang(code, entry.get("country_alpha2"), entry.get("script"))
            else:
                code, _, _ = parse_lang_tag(entry)
            if code and code != "auto":
                return code
    return ""


def _subtitle_slot(lang: str, hi: bool, forced: bool) -> tuple[str, bool, bool]:
    return (normalize_lang(lang), bool(hi), bool(forced))


async def execute_workflow(
    workflow: Mapping[str, Any],
    request: Mapping[str, Any],
    ctx: PluginContext,
    *,
    write: bool | None = None,
) -> dict[str, Any]:
    """Execute ``workflow`` in topological order over universal host capabilities."""
    ctx.raise_if_cancelled()
    is_provider_mode = (
        ("search_context" in request and request.get("search_context") is not None)
        or str(request.get("mode") or "").strip().lower() == "provider"
    )
    if write is None:
        should_write = False if is_provider_mode else bool(request.get("write", True))
    else:
        should_write = bool(write)
    if is_provider_mode and should_write:
        should_write = False
    target = request.get("target")
    if not isinstance(target, Mapping) or not target.get("media_type") or not target.get("id"):
        raise PluginError(DECLINED, "target with media_type and id is required.", reason="invalid_input")
    target_dict = {
        "media_type": str(target["media_type"]).strip().lower(),
        "id": target["id"],
        "arr_instance_id": target.get("arr_instance_id"),
    }

    raw_lang = request.get("target_language") or request.get("language") or ""
    sub_ref_in = request.get("subtitle_ref") if isinstance(request.get("subtitle_ref"), Mapping) else None
    if not raw_lang and sub_ref_in:
        raw_lang = sub_ref_in.get("language") or ""
    target_lang, parsed_hi, parsed_forced = parse_lang_tag(raw_lang)
    hi = bool(request.get("hi", sub_ref_in.get("hi", parsed_hi) if sub_ref_in else parsed_hi))
    forced = bool(request.get("forced", sub_ref_in.get("forced", parsed_forced) if sub_ref_in else parsed_forced))
    audio_lang = str(request.get("audio_language") or "").strip().lower()
    if target_lang == "auto":
        target_lang = ""
    if target_lang:
        target_lang = requested_lang(target_lang, request.get("country_alpha2"), request.get("script"))
    else:
        target_lang = _first_concrete_lang(request)

    max_duration = float(workflow.get("max_duration_seconds") or 1800)
    if not math.isfinite(max_duration) or max_duration <= 0.0:
        raise PluginError(DECLINED, "max_duration_seconds must be a positive finite number.", reason="invalid_workflow")
    start_mono = time.monotonic()
    workflow_deadline = start_mono + max_duration
    initial_host_rem = _host_remaining_deadline(ctx)
    if initial_host_rem is not None:
        workflow_deadline = min(workflow_deadline, start_mono + initial_host_rem)

    match = workflow.get("match") or {}
    req_existing = bool(match.get("requires_existing_subtitle", False))
    override_params = request.get("params") if isinstance(request.get("params"), Mapping) else {}
    media_info = dict(request["media"]) if isinstance(request.get("media"), Mapping) else {"type": target_dict["media_type"]}

    content_bytes: bytes | None = None
    fmt = str(request.get("format") or "srt").strip().lstrip(".").lower() or "srt"
    source_lang = str(request.get("source_language") or "").strip().lower()
    expected_file_version = request.get("expected_file_version")
    read_slot: tuple[str, bool, bool] | None = None

    if any(request.get(k) is not None for k in ("content_b64", "srt_b64", "content")):
        content_bytes = _decode_subtitle(request)
        if not source_lang:
            source_lang = target_lang
        if expected_file_version is not None:
            ref_lang = str((sub_ref_in.get("language") if sub_ref_in else None) or source_lang or target_lang or "en")
            ref_hi = bool(sub_ref_in.get("hi", hi) if sub_ref_in else hi)
            ref_forced = bool(sub_ref_in.get("forced", forced) if sub_ref_in else forced)
            read_slot = _subtitle_slot(ref_lang, ref_hi, ref_forced)
    elif req_existing:
        ref = dict(sub_ref_in) if sub_ref_in else {"language": target_lang or "en", "hi": hi, "forced": forced}
        if not ref.get("language"):
            ref["language"] = target_lang or "en"
        try:
            read_res = await ctx.host_call(
                "host.subtitles.v1",
                {"op": "read", "target": target_dict, "subtitle_ref": ref},
                timeout=_remaining_timeout(ctx, workflow_deadline, 60.0),
                cancellable=True,
            )
        except PluginError as exc:
            abort = is_abort_error(exc)
            if abort == "cancelled":
                raise PluginError(CANCELLED, str(exc)) from exc
            if abort == "budget_exceeded":
                _rethrow_budget_error(exc)
            raise
        content_bytes = _decode_subtitle(read_res)
        fmt = str(read_res.get("format") or fmt).strip().lstrip(".").lower() or "srt"
        read_lang = str(read_res.get("language") or ref.get("language") or target_lang).strip().lower()
        read_hi = bool(read_res.get("hi", ref.get("hi", hi)))
        read_forced = bool(read_res.get("forced", ref.get("forced", forced)))
        source_lang = read_lang
        read_slot = _subtitle_slot(read_lang, read_hi, read_forced)
        if expected_file_version is None:
            expected_file_version = read_res.get("file_version") or ref.get("file_version")

    state: dict[str, Any] = {
        "content": content_bytes,
        "format": fmt,
        "source_lang": source_lang,
        "target_lang": target_lang,
        "audio_lang": audio_lang,
        "hi": hi,
        "forced": forced,
        "score": request.get("score"),
        "target_missing": content_bytes is None,
        "prev_step_status": None,
        "sidecar_removed": False,
    }

    steps = workflow.get("steps") or []
    by_id = {step["id"]: step for step in steps}
    try:
        primary_ids, _fallback_ids = topological_order(steps)
    except ValueError as exc:
        raise PluginError(DECLINED, str(exc), reason="invalid_workflow") from exc

    catalog_cache: dict[str, Any] | None = None

    async def _get_catalog() -> dict[str, Any]:
        nonlocal catalog_cache
        if catalog_cache is None:
            res = await ctx.host_call(
                "host.plugins.v1",
                {"op": "catalog"},
                timeout=_remaining_timeout(ctx, workflow_deadline, 30.0),
                cancellable=True,
            )
            catalog_cache = dict(res) if isinstance(res, Mapping) else {}
        return catalog_cache

    def _tokens() -> dict[str, Any]:
        return {
            "$target_lang": state["target_lang"],
            "$source_lang": state["source_lang"] or state["target_lang"],
            "$audio_lang": state["audio_lang"] or state["source_lang"] or state["target_lang"],
            "$hi": state["hi"],
            "$forced": state["forced"],
        }

    async def _invoke_step(step: Mapping[str, Any]) -> None:
        kind = step["kind"]
        step_target = step.get("target") or {}
        merged_params = dict(step.get("params") or {})
        step_overrides = override_params.get(step["id"])
        if isinstance(step_overrides, Mapping):
            merged_params.update(step_overrides)
        params = substitute_tokens(merged_params, _tokens())
        raw_step_cap = step.get("timeout_seconds")
        step_cap = float(raw_step_cap) if raw_step_cap is not None else None
        step_timeout = _remaining_timeout(ctx, workflow_deadline, step_cap)

        if kind == "transcriber":
            explicit_pid = str(step_target.get("plugin_id") or "").strip()
            if explicit_pid and explicit_pid not in ("auto", "whisper"):
                raise PluginError(
                    DECLINED,
                    f"Transcriber plugin_id '{explicit_pid}' is not supported by host transcribe.",
                    reason="unsupported_target",
                )
            explicit_cap = str(step_target.get("capability") or "").strip()
            if explicit_cap and explicit_cap != "whisper.transcriber.v1":
                raise PluginError(
                    DECLINED,
                    f"Transcriber capability '{explicit_cap}' is not supported by host transcribe.",
                    reason="unsupported_target",
                )
            raw_step_lang = str(params.get("language") or "").strip()
            if not raw_step_lang or raw_step_lang.lower() == "auto":
                req_lang = str(state["target_lang"] or "").strip() or _first_concrete_lang(request)
                if not req_lang or req_lang.lower() == "auto":
                    raise PluginError(
                        DECLINED,
                        "Transcriber step requires a concrete target_language rather than 'auto'.",
                        reason="invalid_input",
                    )
            else:
                req_lang = raw_step_lang
            step_params = dict(params)
            if str(step_params.get("language") or "").strip().lower() in ("", "auto"):
                step_params.pop("language", None)
            res = await ctx.host_call(
                "host.subtitles.v1",
                {
                    "op": "transcribe",
                    "target": target_dict,
                    "target_language": plain_lang(req_lang),
                    "params": step_params,
                },
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res)
            state["format"] = str(res.get("format") or "srt").strip().lstrip(".").lower()
            if res.get("language"):
                state["source_lang"] = transcript_lang(str(res["language"]).strip().lower(), state["target_lang"])
            state["target_missing"] = False
            state["sidecar_removed"] = False
            return

        if kind == "provider_search":
            payload: dict[str, Any] = {
                "op": "search",
                "target": target_dict,
                "target_language": plain_lang(str(params.get("target_language") or state["target_lang"] or "en")),
                "hi": state["hi"],
                "forced": state["forced"],
            }
            raw_providers = step_target.get("providers")
            if isinstance(raw_providers, list):
                cleaned_providers = [
                    str(p).strip() for p in raw_providers if isinstance(p, str) and str(p).strip()
                ]
                if cleaned_providers and not any(p.lower() in ("all", "*") for p in cleaned_providers):
                    payload["providers"] = cleaned_providers
            if "min_score" in step_target:
                payload["min_score"] = step_target["min_score"]
            if "min_score" in params:
                payload["min_score"] = params["min_score"]
            res = await ctx.host_call(
                "host.subtitles.v1",
                payload,
                timeout=step_timeout,
                cancellable=True,
            )
            if not res.get("found"):
                raise PluginError(NOT_FOUND, "No matching subtitle found from regular providers.", reason="not_found")
            state["content"] = _decode_subtitle(res)
            state["format"] = str(res.get("format") or "srt").strip().lstrip(".").lower()
            state["score"] = res.get("score")
            state["source_lang"] = str(payload["target_language"]).strip().lower()
            state["target_missing"] = False
            state["sidecar_removed"] = False
            return

        if kind == "builtin_tool":
            tool = str(step_target.get("tool") or "").strip().lower()
            payload = {
                "op": "run_tool",
                "target": target_dict,
                "tool": tool,
                "format": state["format"],
                "language": state["source_lang"] or state["target_lang"],
                "hi": state["hi"],
                "forced": state["forced"],
                "params": params,
            }
            if tool in ("sync", "mods"):
                if state["content"] is None:
                    raise PluginError(DECLINED, f"Tool '{tool}' requires subtitle content.", reason="missing_input")
                payload.update(_encode_subtitle(state["content"]))
            res = await ctx.host_call(
                "host.subtitles.v1",
                payload,
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res)
            state["format"] = str(res.get("format") or state["format"]).strip().lstrip(".").lower()
            if not state["source_lang"]:
                state["source_lang"] = state["target_lang"]
            state["target_missing"] = False
            state["sidecar_removed"] = False
            return

        if kind == "context_enrich":
            cap = str(step_target.get("capability") or "context_memory.v1").strip()
            explicit_pid = str(step_target.get("plugin_id") or "").strip()
            cm_id = ""
            if explicit_pid and explicit_pid != "auto":
                cm_id = explicit_pid
            else:
                try:
                    listed = await ctx.host_call(
                        "host.plugins.v1",
                        {"op": "list", "provides": cap},
                        timeout=5.0,
                        cancellable=True,
                    )
                    plugins_list = listed.get("plugins") if isinstance(listed, Mapping) else []
                    for p_item in plugins_list or ():
                        if isinstance(p_item, Mapping) and str(p_item.get("id") or "").strip():
                            cm_id = str(p_item["id"]).strip()
                            break
                except PluginError as exc:
                    if is_abort_error(exc):
                        raise
                    cm_id = ""
                except Exception:
                    cm_id = ""
                if not cm_id:
                    catalog = await _get_catalog()
                    for p_item in catalog.get("plugins") or ():
                        if isinstance(p_item, Mapping) and cap in (p_item.get("provides") or ()):
                            cm_id = str(p_item.get("id") or "").strip()
                            if cm_id:
                                break
            if not cm_id:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"No active context memory plugin matches step '{step['id']}'.",
                    reason="dependency_unavailable",
                )
            cm_req: dict[str, Any] = {
                "op": "auto_enrich",
                "target": target_dict,
                "media": media_info,
                "target_lang": str(params.get("target_language") or state["target_lang"] or "").strip(),
                "force": bool(params.get("force", False)),
                "include_wikimedia_prose": bool(params.get("include_wikimedia_prose", False)),
            }
            if isinstance(params.get("sources"), list) and params["sources"]:
                cm_req["sources"] = [str(s).strip().lower() for s in params["sources"] if str(s).strip()]
            if params.get("min_active_entries") is not None and not isinstance(params.get("min_active_entries"), bool):
                try:
                    cm_req["min_active_entries"] = max(1, int(params["min_active_entries"]))
                except (TypeError, ValueError):
                    pass
            cm_res = await ctx.host_call(
                "host.plugins.v1",
                {
                    "op": "call",
                    "plugin_id": cm_id,
                    "target_op": "run",
                    "timeout": step_timeout,
                    "request": cm_req,
                },
                timeout=step_timeout,
                cancellable=True,
            )
            if isinstance(cm_res, Mapping):
                cm_payload = cm_res.get("result") if isinstance(cm_res.get("result"), Mapping) else cm_res
                if cm_payload.get("ok") is False:
                    err_msg = str(cm_payload.get("error") or "Context Memory enrichment failed.")
                    raise PluginError(DECLINED, err_msg, reason="enrich_failed")
            return

        if kind == "post_processor":
            if state["content"] is None:
                raise PluginError(DECLINED, f"Step '{step['id']}' requires subtitle content.", reason="missing_input")
            catalog = await _get_catalog()
            pid = _resolve_post_processor_id(step_target, catalog)
            if pid is None:
                raise PluginError(
                    DEPENDENCY_UNAVAILABLE,
                    f"No active post-processor plugin matches step '{step['id']}'.",
                    reason="dependency_unavailable",
                )
            encoded = _encode_subtitle(state["content"])
            res = await ctx.host_call(
                "host.plugins.v1",
                {
                    "op": "call",
                    "plugin_id": pid,
                    "target_op": "process",
                    "timeout": step_timeout,
                    "request": {
                        **encoded,
                        "format": state["format"],
                        "language": state["source_lang"] or state["target_lang"],
                        "hi": state["hi"],
                        "forced": state["forced"],
                        "target": target_dict,
                        "media": media_info,
                        "params": params,
                        "dry_run": False,
                    },
                },
                timeout=step_timeout,
                cancellable=True,
            )
            res_map = res if isinstance(res, Mapping) else {}
            sidecar_removed = bool(res_map.get("sidecar_removed", False))
            if not sidecar_removed and isinstance(res_map.get("stats"), Mapping):
                sidecar_removed = bool(res_map["stats"].get("sidecar_removed", False))
            has_content = any(res_map.get(k) is not None for k in ("content_b64", "srt_b64", "content"))
            if has_content or not sidecar_removed:
                state["content"] = _decode_subtitle(res_map)
            state["format"] = str(res_map.get("format") or state["format"]).strip().lstrip(".").lower()
            state["sidecar_removed"] = sidecar_removed
            return

        if kind == "translator":
            if state["content"] is None:
                raise PluginError(DECLINED, f"Step '{step['id']}' requires subtitle content.", reason="missing_input")
            dst_lang = str(params.get("target_language") or state["target_lang"]).strip()
            src_lang = str(params.get("source_language") or state["source_lang"] or "auto").strip()
            encoded = _encode_subtitle(state["content"])
            explicit_engine = str(step_target.get("engine") or "").strip()
            if explicit_engine and explicit_engine.lower() not in ("default", "auto"):
                raise PluginError(
                    DECLINED,
                    f"Translator engine '{explicit_engine}' is not supported by host translate (use 'default', 'auto', or connection_id).",
                    reason="unsupported_target",
                )
            conn_id_int: int | None = None
            raw_conn_id = step_target.get("connection_id")
            if raw_conn_id in (None, ""):
                raw_conn_id = step_target.get("engine_id")
            if raw_conn_id not in (None, "") and str(raw_conn_id).strip().lower() not in ("default", "auto"):
                try:
                    if isinstance(raw_conn_id, bool):
                        raise ValueError("bool")
                    conn_id_int = int(raw_conn_id)
                    if conn_id_int <= 0:
                        raise ValueError("non-positive")
                except (TypeError, ValueError) as exc:
                    raise PluginError(
                        DECLINED,
                        f"Step '{step['id']}' connection_id must be a positive integer.",
                        reason="invalid_input",
                    ) from exc

            # Optional Per-Title Context Memory translation when opted in and installed.
            if bool(params.get("use_context_memory", False)) and (
                not explicit_engine or explicit_engine.lower() in ("default", "auto")
            ):
                cm_id = ""
                try:
                    listed = await ctx.host_call(
                        "host.plugins.v1",
                        {"op": "list", "provides": "context_memory.v1"},
                        timeout=5.0,
                        cancellable=True,
                    )
                    plugins_list = listed.get("plugins") if isinstance(listed, Mapping) else []
                    for p_item in plugins_list or ():
                        if isinstance(p_item, Mapping) and str(p_item.get("id") or "").strip():
                            cm_id = str(p_item["id"]).strip()
                            break
                except PluginError as exc:
                    if is_abort_error(exc):
                        raise
                    cm_id = ""
                except Exception:
                    cm_id = ""

                if cm_id:
                    cm_req: dict[str, Any] = {
                        "op": "translate_with_context",
                        "sync": True,
                        "write": False,
                        "return_content": True,
                        **encoded,
                        "format": state["format"],
                        "source_lang": "" if src_lang.lower() == "auto" else src_lang,
                        "target_lang": dst_lang,
                        "target": target_dict,
                        "media": media_info,
                    }
                    if conn_id_int is not None:
                        cm_req["connection_id"] = str(conn_id_int)
                    try:
                        cm_res = await ctx.host_call(
                            "host.plugins.v1",
                            {
                                "op": "call",
                                "plugin_id": cm_id,
                                "target_op": "run",
                                "timeout": step_timeout,
                                "request": cm_req,
                            },
                            timeout=step_timeout,
                            cancellable=True,
                        )
                        if isinstance(cm_res, Mapping) and (cm_res.get("content_b64") or cm_res.get("content")):
                            state["content"] = _decode_subtitle(cm_res)
                            state["format"] = str(cm_res.get("format") or state["format"]).strip().lstrip(".").lower()
                            state["source_lang"] = dst_lang.lower()
                            state["sidecar_removed"] = False
                            return
                        # Older context_memory.v1 providers may ignore return_content=True and return only
                        # translated_cues without serialized subtitle content; fall back to standard translation.
                    except PluginError as exc:
                        if is_abort_error(exc):
                            raise
                        if exc.code in (NOT_FOUND, DEPENDENCY_UNAVAILABLE) or exc.reason in (
                            "capability_unavailable",
                            "no_provider",
                            "plugin_not_found",
                        ):
                            pass
                        else:
                            raise

            tr_payload: dict[str, Any] = {
                "op": "translate",
                "target": target_dict,
                **encoded,
                "format": state["format"],
                "source_language": src_lang,
                "target_language": dst_lang,
            }
            if conn_id_int is not None:
                tr_payload["connection_id"] = conn_id_int
            res = await ctx.host_call(
                "host.subtitles.v1",
                tr_payload,
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res)
            state["format"] = str(res.get("format") or state["format"]).strip().lstrip(".").lower()
            state["source_lang"] = dst_lang.lower()
            state["sidecar_removed"] = False
            return

        raise PluginError(DECLINED, f"Unsupported step kind '{kind}'.", reason="invalid_workflow")

    step_trace: list[dict[str, Any]] = []
    total = len(primary_ids)

    async def _run_branch(step_id: str, *, step_num: int, is_fallback: bool) -> None:
        ctx.raise_if_cancelled()
        step = by_id[step_id]
        label = str(step.get("label") or step_id)
        if not is_fallback:
            ctx.progress(step_num, total, f"Step {step_num}/{total}: {label}")
        if not evaluate_when(step.get("when"), state):
            step_trace.append({"id": step_id, "kind": step["kind"], "status": "skipped", "reason": "when_false"})
            state["prev_step_status"] = "skipped"
            return
        try:
            await _invoke_step(step)
        except PluginError as exc:
            abort = is_abort_error(exc)
            if abort == "cancelled":
                raise PluginError(CANCELLED, str(exc)) from exc
            if abort == "budget_exceeded":
                _rethrow_budget_error(exc)
            if exc.code == TIMEOUT or exc.reason == "timeout":
                host_rem = _host_remaining_deadline(ctx)
                if time.monotonic() >= workflow_deadline or (host_rem is not None and host_rem <= 0.0):
                    raise
            on_error = step.get("on_error") or "fail"
            if on_error == "skip":
                step_trace.append({"id": step_id, "kind": step["kind"], "status": "skipped", "error": exc.message or str(exc)})
                state["prev_step_status"] = "skipped"
                return
            if on_error == "fallback" and step.get("fallback_step_id"):
                fb_id = str(step["fallback_step_id"])
                step_trace.append({
                    "id": step_id,
                    "kind": step["kind"],
                    "status": "failed",
                    "fallback_to": fb_id,
                    "error": exc.message or str(exc),
                })
                state["prev_step_status"] = "failed"
                await _run_branch(fb_id, step_num=step_num, is_fallback=True)
                return
            step_trace.append({"id": step_id, "kind": step["kind"], "status": "failed", "error": exc.message or str(exc)})
            out_code = exc.code if exc.code in _PRESERVED_STEP_CODES else DECLINED
            out_reason = exc.reason or (exc.code if exc.code != DECLINED else "step_failed")
            raise PluginError(out_code, f"Step '{step_id}' failed: {exc.message or exc}", reason=out_reason) from exc

        trace_entry: dict[str, Any] = {
            "id": step_id,
            "kind": step["kind"],
            "status": "ok",
            "fallback": is_fallback,
        }
        if step["kind"] == "post_processor" and state["sidecar_removed"]:
            trace_entry["sidecar_removed"] = True
        step_trace.append(trace_entry)
        state["prev_step_status"] = "ok"

    for pos, sid in enumerate(primary_ids, start=1):
        await _run_branch(sid, step_num=pos, is_fallback=False)

    ctx.raise_if_cancelled()
    final_bytes = state["content"]
    if final_bytes is None:
        raise PluginError(DECLINED, "Workflow completed without producing subtitle content.", reason="empty_output")

    out_lang = state["source_lang"] or state["target_lang"] or "en"
    out_fmt = state["format"]
    if should_write and state["sidecar_removed"]:
        return {
            "ok": True,
            "written": False,
            "sidecar_removed": True,
            "workflow_id": workflow["id"],
            "format": out_fmt,
            "language": out_lang,
            "hi": hi,
            "forced": forced,
            "step_trace": step_trace,
        }
    if should_write:
        encoded = _encode_subtitle(final_bytes)
        write_payload: dict[str, Any] = {
            "op": "write",
            "target": target_dict,
            **encoded,
            "language": out_lang,
            "hi": hi,
            "forced": forced,
            "format": out_fmt,
            "create_backup": True,
            "history_note": f"Workflow: {workflow['name']}"[:256],
        }
        write_slot = _subtitle_slot(out_lang, hi, forced)
        if expected_file_version is not None and read_slot is not None and write_slot == read_slot:
            write_payload["expected_file_version"] = expected_file_version
        write_res = await ctx.host_call(
            "host.subtitles.v1",
            write_payload,
            timeout=_remaining_timeout(ctx, workflow_deadline, 60.0),
            cancellable=True,
        )
        return {
            "ok": True,
            "written": True,
            "workflow_id": workflow["id"],
            "format": out_fmt,
            "language": out_lang,
            "hi": hi,
            "forced": forced,
            "file_version": write_res.get("file_version"),
            "step_trace": step_trace,
        }

    b64 = base64.b64encode(final_bytes).decode("ascii")
    out: dict[str, Any] = {
        "ok": True,
        "written": False,
        "srt_b64": b64,
        "content_b64": b64,
        "format": out_fmt,
        "language": out_lang,
        "hi": hi,
        "forced": forced,
        "workflow_id": workflow["id"],
        "step_trace": step_trace,
    }
    if state["sidecar_removed"]:
        out["sidecar_removed"] = True
    return out
