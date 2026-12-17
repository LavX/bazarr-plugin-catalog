"""Topological DAG workflow executor using universal host capabilities."""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path
from typing import Any, Mapping

from bazarr_plugin_sdk import PluginContext, fs
from bazarr_plugin_sdk.errors import CANCELLED, DECLINED, QUOTA_EXHAUSTED, PluginError

from .schema import normalize_lang, parse_lang_tag, topological_order

INLINE_LIMIT = 512 * 1024
MAX_SUBTITLE_BYTES = 16 * 1024 * 1024


def is_abort_error(exc: PluginError) -> str | None:
    """Return ``'cancelled'`` or ``'budget_exceeded'`` when an error must never be swallowed."""
    if exc.code == CANCELLED:
        return "cancelled"
    if exc.code == QUOTA_EXHAUSTED or exc.reason == "budget_exceeded":
        return "budget_exceeded"
    return None


def _safe_temp_name(name: Any, field: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 128
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or name in (".", "..")
        or ".." in name
    ):
        raise PluginError(DECLINED, f"{field} must be a relative filename.", reason="invalid_input")
    return name


def _encode_subtitle(raw: bytes, temp_dir: Path | None, prefix: str) -> dict[str, str]:
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise PluginError(DECLINED, "Subtitle payload exceeds 16 MiB.", reason="invalid_input")
    encoded = base64.b64encode(raw).decode("ascii")
    if len(encoded) > INLINE_LIMIT and temp_dir is not None:
        fname = f"{prefix}_{uuid.uuid4().hex[:8]}.json"
        blob = json.dumps({"content_b64": encoded}, separators=(",", ":")).encode("utf-8")
        fs.write_file(temp_dir / fname, blob)
        return {"content_file": fname}
    return {"content_b64": encoded}


def _decode_subtitle(payload: Mapping[str, Any], temp_dir: Path | None) -> bytes:
    if payload.get("content_file") is not None:
        if temp_dir is None:
            raise PluginError(DECLINED, "content_file requires BAZARR_PLUGIN_TEMP_DIR.", reason="invalid_input")
        safe = _safe_temp_name(payload["content_file"], "content_file")
        target = temp_dir / safe
        if target.is_symlink() or not target.is_file():
            raise PluginError(DECLINED, "content_file was not found.", reason="invalid_input")
        if target.stat().st_size > MAX_SUBTITLE_BYTES:
            raise PluginError(DECLINED, "content_file exceeds 16 MiB.", reason="invalid_input")
        data = json.loads(target.read_bytes().decode("utf-8"))
        if isinstance(data, Mapping) and isinstance(data.get("content_b64"), str):
            raw_b64 = data["content_b64"]
        elif isinstance(data, Mapping) and isinstance(data.get("content"), str):
            return data["content"].encode("utf-8")
        else:
            raise PluginError(DECLINED, "content_file is missing subtitle data.", reason="invalid_input")
    elif isinstance(payload.get("content_b64"), str):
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
    return False, f"unknown step kind '{kind}'"


def _remaining_timeout(ctx: PluginContext, fallback: float) -> float:
    getter = getattr(ctx, "_remaining_deadline", None)
    if callable(getter):
        rem = getter()
        if rem is not None:
            return max(0.0, min(float(rem), fallback))
    return fallback


async def execute_workflow(
    workflow: Mapping[str, Any],
    request: Mapping[str, Any],
    ctx: PluginContext,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """Execute ``workflow`` in topological order over universal host capabilities."""
    ctx.raise_if_cancelled()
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
    if not target_lang:
        target_lang = "en"

    max_duration = float(workflow.get("max_duration_seconds") or 1800)
    match = workflow.get("match") or {}
    req_existing = bool(match.get("requires_existing_subtitle", False))
    override_params = request.get("params") if isinstance(request.get("params"), Mapping) else {}
    media_info = dict(request["media"]) if isinstance(request.get("media"), Mapping) else {"type": target_dict["media_type"]}

    content_bytes: bytes | None = None
    fmt = str(request.get("format") or "srt").strip().lstrip(".").lower() or "srt"
    source_lang = str(request.get("source_language") or "").strip().lower()
    expected_file_version = request.get("expected_file_version")

    if any(k in request for k in ("content_b64", "content_file", "content")):
        content_bytes = _decode_subtitle(request, ctx.temp_dir)
        if not source_lang:
            source_lang = target_lang
    elif req_existing:
        ref = dict(sub_ref_in) if sub_ref_in else {"language": target_lang, "hi": hi, "forced": forced}
        if not ref.get("language"):
            ref["language"] = target_lang
        try:
            read_res = await ctx.host_call(
                "host.subtitles.v1",
                {"op": "read", "target": target_dict, "subtitle_ref": ref},
                timeout=_remaining_timeout(ctx, 60.0),
                cancellable=True,
            )
        except PluginError as exc:
            abort = is_abort_error(exc)
            if abort == "cancelled":
                raise PluginError(CANCELLED, str(exc)) from exc
            if abort == "budget_exceeded":
                raise PluginError(QUOTA_EXHAUSTED, exc.message or str(exc), reason="budget_exceeded") from exc
            raise
        content_bytes = _decode_subtitle(read_res, ctx.temp_dir)
        fmt = str(read_res.get("format") or fmt).strip().lstrip(".").lower() or "srt"
        source_lang = str(read_res.get("language") or target_lang).strip().lower()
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
                timeout=_remaining_timeout(ctx, 30.0),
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
        step_timeout = _remaining_timeout(ctx, float(step.get("timeout_seconds") or max_duration))

        if kind == "transcriber":
            req_lang = str(params.get("language") or state["target_lang"] or "auto").strip()
            res = await ctx.host_call(
                "host.subtitles.v1",
                {
                    "op": "transcribe",
                    "target": target_dict,
                    "target_language": req_lang,
                    "params": params,
                },
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res, ctx.temp_dir)
            state["format"] = str(res.get("format") or "srt").strip().lstrip(".").lower()
            if res.get("language"):
                state["source_lang"] = str(res["language"]).strip().lower()
            state["target_missing"] = False
            return

        if kind == "provider_search":
            payload: dict[str, Any] = {
                "op": "search",
                "target": target_dict,
                "target_language": str(params.get("target_language") or state["target_lang"]),
                "hi": state["hi"],
                "forced": state["forced"],
            }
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
                raise PluginError(DECLINED, "No matching subtitle found from regular providers.", reason="not_found")
            state["content"] = _decode_subtitle(res, ctx.temp_dir)
            state["format"] = str(res.get("format") or "srt").strip().lstrip(".").lower()
            state["score"] = res.get("score")
            state["source_lang"] = str(payload["target_language"]).strip().lower()
            state["target_missing"] = False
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
                payload.update(_encode_subtitle(state["content"], ctx.temp_dir, tool))
            res = await ctx.host_call(
                "host.subtitles.v1",
                payload,
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res, ctx.temp_dir)
            state["format"] = str(res.get("format") or state["format"]).strip().lstrip(".").lower()
            if not state["source_lang"]:
                state["source_lang"] = state["target_lang"]
            state["target_missing"] = False
            return

        if kind == "post_processor":
            if state["content"] is None:
                raise PluginError(DECLINED, f"Step '{step['id']}' requires subtitle content.", reason="missing_input")
            catalog = await _get_catalog()
            pid = _resolve_post_processor_id(step_target, catalog)
            if pid is None:
                raise PluginError(
                    DECLINED,
                    f"No active post-processor plugin matches step '{step['id']}'.",
                    reason="dependency_unavailable",
                )
            encoded = _encode_subtitle(state["content"], ctx.temp_dir, "pp_in")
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
                        "media": media_info,
                        "params": params,
                        "dry_run": False,
                    },
                },
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res, ctx.temp_dir)
            state["format"] = str(res.get("format") or state["format"]).strip().lstrip(".").lower()
            return

        if kind == "translator":
            if state["content"] is None:
                raise PluginError(DECLINED, f"Step '{step['id']}' requires subtitle content.", reason="missing_input")
            dst_lang = str(params.get("target_language") or state["target_lang"]).strip()
            src_lang = str(params.get("source_language") or state["source_lang"] or "auto").strip()
            encoded = _encode_subtitle(state["content"], ctx.temp_dir, "tr_in")
            res = await ctx.host_call(
                "host.subtitles.v1",
                {
                    "op": "translate",
                    "target": target_dict,
                    **encoded,
                    "format": state["format"],
                    "source_language": src_lang,
                    "target_language": dst_lang,
                },
                timeout=step_timeout,
                cancellable=True,
            )
            state["content"] = _decode_subtitle(res, ctx.temp_dir)
            state["format"] = str(res.get("format") or state["format"]).strip().lstrip(".").lower()
            state["source_lang"] = dst_lang.lower()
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
                raise PluginError(QUOTA_EXHAUSTED, exc.message or str(exc), reason="budget_exceeded") from exc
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
            raise PluginError(DECLINED, f"Step '{step_id}' failed: {exc.message or exc}", reason=exc.reason or "step_failed") from exc

        step_trace.append({"id": step_id, "kind": step["kind"], "status": "ok", "fallback": is_fallback})
        state["prev_step_status"] = "ok"

    for pos, sid in enumerate(primary_ids, start=1):
        await _run_branch(sid, step_num=pos, is_fallback=False)

    ctx.raise_if_cancelled()
    final_bytes = state["content"]
    if final_bytes is None:
        raise PluginError(DECLINED, "Workflow completed without producing subtitle content.", reason="empty_output")

    out_lang = state["source_lang"] or state["target_lang"]
    out_fmt = state["format"]
    if write:
        encoded = _encode_subtitle(final_bytes, ctx.temp_dir, "wf_out")
        write_res = await ctx.host_call(
            "host.subtitles.v1",
            {
                "op": "write",
                "target": target_dict,
                **encoded,
                "language": out_lang,
                "hi": hi,
                "forced": forced,
                "format": out_fmt,
                "expected_file_version": expected_file_version,
                "create_backup": True,
                "history_note": f"Workflow: {workflow['name']}"[:256],
            },
            timeout=_remaining_timeout(ctx, 60.0),
            cancellable=True,
        )
        return {
            "ok": True,
            "workflow_id": workflow["id"],
            "format": out_fmt,
            "language": out_lang,
            "file_version": write_res.get("file_version"),
            "step_trace": step_trace,
        }

    b64 = base64.b64encode(final_bytes).decode("ascii")
    return {
        "ok": True,
        "srt_b64": b64,
        "content_b64": b64,
        "format": out_fmt,
        "language": out_lang,
        "workflow_id": workflow["id"],
        "step_trace": step_trace,
    }
