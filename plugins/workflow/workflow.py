"""Subtitle Workflows plugin (bazarr.workflow.v1).

100% Python standard library. Owns workflow schema validation, DAG execution,
conditional gates, fallback routing, scheduled sweeps, event filtering with
burst/cooldown limits, and atomic webhook idempotency backed by SQLite in
``ctx.data_dir / "state.db"``. Receives no worker-side secrets.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.errors import CANCELLED, CONFLICT, DECLINED, NOT_FOUND, RATE_LIMITED, PluginError
from bazarr_plugin_sdk.workflow.v1 import WorkflowPlugin as BaseWorkflowPlugin

from workflow_lib.executor import execute_workflow, is_abort_error, resolve_step_availability
from workflow_lib.presets import PRESET_IDS, PRESETS, get_preset
from workflow_lib.schema import (
    ALLOWED_MEDIA_SET,
    IDEM_KEY_RE,
    MAX_JSON_CHARS,
    MAX_STEPS,
    MAX_TRIGGERS,
    MAX_WORKFLOWS,
    build_contributions,
    format_lang_tag,
    lang_matches_list,
    normalize_lang,
    normalize_media_type,
    parse_lang_tag,
    parse_workflows,
    requested_lang,
    topological_order,
    tri_matches,
)
from workflow_lib.state import StateStore


def _parse_allowlist(raw: Any) -> set[str]:
    if raw is None:
        return set()
    items: list[str]
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        return set()
    out: set[str] = set()
    for item in items:
        cleaned = item[len("workflow:"):] if item.startswith("workflow:") else item
        if cleaned:
            out.add(cleaned)
    return out


def _recorded_version(
    pre_version: str,
    run_result: Any,
    *,
    tracked_subtitle: bool,
    language: str,
    hi: bool,
    forced: bool,
) -> str:
    """Return the post-write ``file_version`` when an existing subtitle slot was overwritten."""
    if not tracked_subtitle or not isinstance(run_result, Mapping):
        return pre_version
    if not run_result.get("written", True):
        return pre_version
    post_ver = run_result.get("file_version")
    if post_ver is None:
        return pre_version
    post_str = str(post_ver)
    if not post_str:
        return pre_version
    out_lang = str(run_result.get("language") or language)
    out_hi = bool(run_result.get("hi", hi))
    out_forced = bool(run_result.get("forced", forced))
    if (normalize_lang(out_lang), out_hi, out_forced) == (normalize_lang(language), bool(hi), bool(forced)):
        return post_str
    return pre_version


def _parse_requested_language(entry: Any) -> tuple[str, bool, bool, dict[str, Any]]:
    if isinstance(entry, Mapping):
        code = str(entry.get("alpha3") or entry.get("code") or entry.get("language") or "").strip().lower()
        hi = bool(entry.get("hi", False))
        forced = bool(entry.get("forced", False))
        obj = {"alpha3": code, "hi": hi, "forced": forced}
        for key in ("country_alpha2", "script"):
            if entry.get(key):
                obj[key] = str(entry[key])
        return requested_lang(code, obj.get("country_alpha2"), obj.get("script")), hi, forced, obj
    code, hi, forced = parse_lang_tag(entry)
    return code, hi, forced, {"alpha3": code, "hi": hi, "forced": forced}


def _scope_key(prefix: str, target: Mapping[str, Any], lang_tag: str) -> str:
    mtype = normalize_media_type(target.get("media_type"))
    iid = target.get("id")
    arr_id = target.get("arr_instance_id")
    return f"{prefix}:{mtype}:{iid}:{arr_id if arr_id is not None else 'none'}:{lang_tag}"


def _event_trigger_matches(
    trigger: Mapping[str, Any],
    ev_list: Sequence[str],
    payload: Mapping[str, Any],
    media_type: str,
    lang_code: str,
) -> bool:
    if trigger.get("type") != "event" or not trigger.get("enabled", True):
        return False
    if trigger.get("event") not in ev_list:
        return False
    filters = trigger.get("filters") or {}
    traits = payload.get("provider_traits") if isinstance(payload.get("provider_traits"), Mapping) else {}
    provider = str(payload.get("provider") or "").strip().lower()

    if filters.get("providers") and provider not in set(filters["providers"]):
        return False
    if filters.get("exclude_providers") and provider in set(filters["exclude_providers"]):
        return False
    if filters.get("media_types") and media_type and media_type not in set(filters["media_types"]):
        return False
    if filters.get("languages") and lang_code and not lang_matches_list(lang_code, filters["languages"]):
        return False
    if filters.get("skip_generated", True) and (
        traits.get("generated_subtitle") or traits.get("skip_auto_translate")
    ):
        return False
    if filters.get("skip_manual", False) and payload.get("is_manual"):
        return False
    if filters.get("skip_upgrade", False) and (payload.get("is_upgrade") or "subtitle_upgraded" in ev_list):
        return False
    profile_ids = filters.get("profile_ids") or []
    if profile_ids and payload.get("profile_id") not in set(profile_ids):
        return False

    score = payload.get("percent_score")
    if score is not None and not isinstance(score, bool):
        try:
            score_val = float(score)
        except (TypeError, ValueError):
            score_val = None
        if score_val is not None:
            if filters.get("min_score") is not None and score_val < float(filters["min_score"]):
                return False
            if filters.get("max_score") is not None and score_val > float(filters["max_score"]):
                return False
    return True


def _workflow_has_transcriber(wf: Mapping[str, Any]) -> bool:
    return any(step.get("kind") == "transcriber" for step in (wf.get("steps") or ()))


def _extract_pinned_workflow(search_ctx: Mapping[str, Any]) -> str | None:
    profile_options = search_ctx.get("profile_options")
    if not isinstance(profile_options, Mapping):
        return None
    raw = profile_options.get("fallback_workflow")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


class WorkflowPlugin(BaseWorkflowPlugin):
    """Thin-core, plugin-owned multi-step subtitle workflow engine."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "workflow",
            "max_workflows": MAX_WORKFLOWS,
            "max_steps": MAX_STEPS,
            "max_triggers": MAX_TRIGGERS,
            "presets": list(PRESET_IDS),
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        return {
            "valid": not errors,
            "errors": errors,
            "contributions": build_contributions(workflows) if not errors else build_contributions(()),
        }

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        if errors:
            return build_contributions(())
        return build_contributions(workflows)

    async def options(
        self,
        field: str,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        if field == "preset_to_add":
            return [
                {
                    "value": pid,
                    "label": PRESETS[pid]["name"],
                    "description": PRESETS[pid]["description"],
                }
                for pid in PRESET_IDS
            ]
        return []

    async def test(
        self,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        if errors:
            return {
                "ok": False,
                "message": "; ".join(errors[:5]),
                "errors": errors,
                "workflows": 0,
            }
        enabled = [wf for wf in workflows if wf.get("enabled", True)]
        warnings: list[str] = []
        catalog: Mapping[str, Any] | None = None
        catalog_checked = False
        if ctx is not None:
            try:
                reply = await ctx.host_call("host.plugins.v1", {"op": "catalog"}, timeout=30.0)
            except PluginError:
                warnings.append("Live plugin availability could not be checked.")
            else:
                if isinstance(reply, Mapping):
                    catalog = reply
                    catalog_checked = True
        if catalog is not None:
            for wf in enabled:
                for step in wf.get("steps") or ():
                    ok, detail = resolve_step_availability(step, catalog)
                    if not ok:
                        warnings.append(f"{wf['id']}.{step['id']}: {detail}")
        msg = f"Validated {len(workflows)} workflow(s) ({len(enabled)} enabled)."
        if warnings:
            msg += f" {len(warnings)} step warning(s): " + "; ".join(warnings[:3])
        return {
            "ok": True,
            "message": msg,
            "workflows": len(workflows),
            "enabled": len(enabled),
            "catalog_checked": catalog_checked,
            "warnings": warnings,
        }

    async def match(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        req = request if isinstance(request, Mapping) else {}
        search_ctx = req.get("search_context") if isinstance(req.get("search_context"), Mapping) else {}
        is_upgrade = bool(search_ctx.get("is_upgrade", req.get("is_upgrade", False)))
        pin_echo = _extract_pinned_workflow(search_ctx)

        def _reply(cands: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "candidates": cands,
                "is_upgrade": is_upgrade,
                "search_context": dict(search_ctx),
            }

        workflows, errors = parse_workflows(req.get("config"))
        if errors or not workflows:
            return _reply([])

        provider_cfg = (
            req.get("provider_config")
            if isinstance(req.get("provider_config"), Mapping)
            else (req.get("params") if isinstance(req.get("params"), Mapping) else {})
        )
        provider_allow_upgrades = provider_cfg.get("allow_upgrades")
        if is_upgrade and provider_allow_upgrades is False:
            return _reply([])

        pinned_id: str | None = None
        if pin_echo is not None:
            if ":" in pin_echo:
                pin_pid, pin_wf = pin_echo.split(":", 1)
                if pin_pid != "workflow" or not pin_wf:
                    return _reply([])
                pinned_id = pin_wf
            else:
                pinned_id = pin_echo

        raw_allowlist = req.get("workflow_ids") if "workflow_ids" in req else provider_cfg.get("workflow_ids")
        allowlist = _parse_allowlist(raw_allowlist)

        target = req.get("target") if isinstance(req.get("target"), Mapping) else {}
        video = req.get("video") if isinstance(req.get("video"), Mapping) else {}
        media_type = normalize_media_type(
            target.get("media_type") or video.get("kind") or req.get("media_type") or ""
        )
        raw_languages = req.get("languages") or []
        if not isinstance(raw_languages, list):
            raw_languages = [raw_languages]

        video_hash = str(req.get("video_hash") or "").strip()
        if not video_hash:
            seed = json.dumps({"target": dict(target), "video": dict(video)}, sort_keys=True, default=str)
            video_hash = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

        subtitles = req.get("subtitles") if isinstance(req.get("subtitles"), list) else None
        explicit_has_existing = req.get("has_existing_subtitle")

        eligible = [
            wf for wf in workflows
            if wf.get("enabled", True) and "provider" in (wf.get("modes") or ())
        ]
        if pinned_id is not None:
            eligible = [wf for wf in eligible if wf["id"] == pinned_id]
            if not eligible:
                return _reply([])
        if allowlist:
            eligible = [wf for wf in eligible if wf["id"] in allowlist]
            if not eligible:
                return _reply([])

        candidates: list[dict[str, Any]] = []
        for wf in eligible:
            if is_upgrade and not wf.get("allow_upgrades", False):
                continue
            m = wf["match"]
            if media_type and media_type not in set(m["media_types"]):
                continue
            ai_translated = any(s["kind"] == "translator" for s in wf["steps"])
            has_transcriber = _workflow_has_transcriber(wf)
            for raw_lang in raw_languages:
                code, hi, forced, lang_obj = _parse_requested_language(raw_lang)
                if not code:
                    continue
                if not lang_matches_list(code, m["target_languages"]):
                    continue
                if not tri_matches(hi, m["hi"]) or not tri_matches(forced, m["forced"]):
                    continue
                if m["requires_existing_subtitle"]:
                    if subtitles is not None:
                        has_sub = any(
                            isinstance(s, Mapping)
                            and not s.get("embedded")
                            and normalize_lang(s.get("language")) == normalize_lang(code)
                            and bool(s.get("hi", False)) == hi
                            and bool(s.get("forced", False)) == forced
                            for s in subtitles
                        )
                    elif explicit_has_existing is not None:
                        has_sub = bool(explicit_has_existing)
                    else:
                        has_sub = False
                    if not has_sub:
                        continue
                lang_tag = format_lang_tag(code, hi, forced)
                candidates.append({
                    "id": f"workflow:{wf['id']}:{video_hash}:{lang_tag}",
                    "workflow_id": wf["id"],
                    "plugin_id": "workflow",
                    "name": wf["name"],
                    "release_info": f"Workflow: {wf['name']} ({code})",
                    "language": lang_obj,
                    "matches": ["hash", "hearing_impaired"] if hi else ["hash"],
                    "ai_translated": ai_translated,
                    "has_transcriber": has_transcriber,
                    "allow_upgrades": bool(wf.get("allow_upgrades", False)),
                    "provider_payload": {
                        "provider": "workflow_provider",
                        "schema": 1,
                        "plugin_id": "workflow",
                        "workflow_id": wf["id"],
                        "target_language": code,
                        "hi": hi,
                        "forced": forced,
                    },
                })
        return _reply(candidates)

    async def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        req = request if isinstance(request, Mapping) else {}
        workflows, errors = parse_workflows(req.get("config"))
        if errors:
            raise PluginError(DECLINED, f"Invalid workflow configuration: {errors[0]}", reason="invalid_config")
        wf_id = str(req.get("action_id") or req.get("workflow_id") or "").strip()
        wf = next((item for item in workflows if item["id"] == wf_id and item.get("enabled", True)), None)
        if wf is None:
            raise PluginError(NOT_FOUND, f"Workflow '{wf_id}' was not found or is disabled.", reason="not_found")

        has_search_ctx = "search_context" in req and req.get("search_context") is not None
        search_ctx = req.get("search_context") if isinstance(req.get("search_context"), Mapping) else {}
        provider_cfg = req.get("provider_config") if isinstance(req.get("provider_config"), Mapping) else {}
        is_upgrade = bool(search_ctx.get("is_upgrade", req.get("is_upgrade", False)))
        if is_upgrade and (provider_cfg.get("allow_upgrades") is False or not wf.get("allow_upgrades", False)):
            raise PluginError(DECLINED, f"Workflow '{wf_id}' is not allowed for subtitle upgrades.", reason="denied")

        raw_allowlist = req.get("workflow_ids") if "workflow_ids" in req else provider_cfg.get("workflow_ids")
        allowlist = _parse_allowlist(raw_allowlist)
        if allowlist and wf_id not in allowlist:
            raise PluginError(DECLINED, f"Workflow '{wf_id}' is not in the configured workflow allowlist.", reason="denied")

        pin = _extract_pinned_workflow(search_ctx)
        if pin is not None:
            expected = pin.split(":", 1)[1] if pin.startswith("workflow:") else pin
            if (":" in pin and not pin.startswith("workflow:")) or wf_id != expected:
                raise PluginError(DECLINED, f"Workflow '{wf_id}' does not match pinned workflow.", reason="denied")

        provider_mode = has_search_ctx or str(req.get("mode") or "").strip().lower() == "provider"
        if provider_mode:
            if req.get("write") is True:
                raise PluginError(DECLINED, "Subtitle writes are not permitted during provider search.", reason="denied")
            write = False
        else:
            write = bool(req.get("write", True))
        return await execute_workflow(wf, req, ctx, write=write)

    async def on_task(self, task_id: str, config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        if errors:
            return {"ok": False, "processed": 0, "skipped": 0, "failed": 0, "error": errors[0]}
        wf = next(
            (
                item for item in workflows
                if item["id"] == task_id
                and item.get("enabled", True)
                and isinstance(item.get("task"), Mapping)
                and item["task"].get("enabled")
            ),
            None,
        )
        if wf is None:
            return {"ok": True, "processed": 0, "skipped": 0, "failed": 0}

        store = StateStore(ctx.data_dir) if ctx.data_dir is not None else None
        if store is not None:
            store.prune_old()

        task = wf["task"]
        match = wf["match"]
        scope = task["scope"]
        max_items = int(task["max_items_per_run"])
        only_unprocessed = bool(task["only_unprocessed"])
        continue_on_error = bool(task["continue_on_error"])
        profile_ids = task.get("profile_ids") or None

        processed = 0
        skipped = 0
        failed = 0
        offset = 0
        page_size = min(500, max_items * 2 if only_unprocessed else max_items)
        attempted_skeys: set[str] = set()
        counted_skipped_skeys: set[str] = set()
        exhausted = False

        while processed < max_items and not exhausted:
            needed = max_items - processed
            planned: list[tuple[str, str, dict[str, Any] | None, str, bool, bool, dict[str, Any]]] = []
            planned_skeys: set[str] = set()
            prev_page_sig: tuple[Any, ...] | None = None

            # Snapshot eligible targets across pages BEFORE executing any mutating
            # workflows so completed items removed from missing_only results cannot
            # shift subsequent offsets and skip unvisited media.
            while len(planned) < needed:
                ctx.raise_if_cancelled()
                list_payload: dict[str, Any] = {
                    "op": "list_items",
                    "media_types": list(match["media_types"]),
                    "limit": page_size,
                    "offset": offset,
                    "missing_only": (scope == "missing_subtitles"),
                }
                if profile_ids:
                    list_payload["profile_ids"] = list(profile_ids)
                reply = await ctx.host_call("host.media.v1", list_payload, timeout=60.0, cancellable=True)
                items = reply.get("items") if isinstance(reply, Mapping) else None
                if not isinstance(items, list) or not items:
                    exhausted = True
                    break

                page_sig = tuple(
                    (
                        normalize_media_type(it["target"].get("media_type")),
                        it["target"].get("id"),
                        it["target"].get("arr_instance_id"),
                    )
                    if isinstance(it, Mapping) and isinstance(it.get("target"), Mapping)
                    else None
                    for it in items
                )
                if prev_page_sig is not None and page_sig == prev_page_sig:
                    exhausted = True
                    break
                prev_page_sig = page_sig

                page_start = offset
                stopped_early_at: int | None = None
                for item_idx, item in enumerate(items):
                    if len(planned) >= needed:
                        stopped_early_at = item_idx
                        break
                    ctx.raise_if_cancelled()
                    if not isinstance(item, Mapping) or not item.get("has_file", True):
                        continue
                    target = item.get("target")
                    if not isinstance(target, Mapping):
                        continue
                    mtype = normalize_media_type(target.get("media_type"))
                    if mtype not in set(match["media_types"]):
                        continue
                    source_ver = str(item.get("source_version") or "")
                    audio_langs = item.get("audio_languages") or []
                    audio_lang = str(audio_langs[0]).lower() if audio_langs else ""

                    work_units: list[tuple[str, bool, bool, str, dict[str, Any] | None]] = []
                    if scope in ("missing_subtitles", "all_matching") and not match["requires_existing_subtitle"]:
                        for raw_tag in item.get("missing_subtitles") or ():
                            code, hi, forced = parse_lang_tag(raw_tag)
                            if not code:
                                continue
                            if not lang_matches_list(code, match["target_languages"]):
                                continue
                            if not tri_matches(hi, match["hi"]) or not tri_matches(forced, match["forced"]):
                                continue
                            work_units.append((code, hi, forced, source_ver, None))
                    if scope in ("existing_subtitles", "all_matching"):
                        for sub in item.get("subtitles") or ():
                            if not isinstance(sub, Mapping) or sub.get("embedded"):
                                continue
                            code, hi, forced = parse_lang_tag(sub.get("language"))
                            hi = bool(sub.get("hi", hi))
                            forced = bool(sub.get("forced", forced))
                            if not code:
                                continue
                            if not lang_matches_list(code, match["target_languages"]):
                                continue
                            if not tri_matches(hi, match["hi"]) or not tri_matches(forced, match["forced"]):
                                continue
                            ver = str(sub.get("file_version") or source_ver)
                            ref = {
                                "language": code,
                                "hi": hi,
                                "forced": forced,
                                "file_version": sub.get("file_version"),
                            }
                            work_units.append((code, hi, forced, ver, ref))

                    seen_units: set[tuple[str, bool, bool]] = set()
                    for code, hi, forced, ver, ref in work_units:
                        if len(planned) >= needed:
                            stopped_early_at = item_idx
                            break
                        unit_key = (normalize_lang(code), hi, forced)
                        if unit_key in seen_units:
                            continue
                        seen_units.add(unit_key)
                        lang_tag = format_lang_tag(code, hi, forced)
                        skey = _scope_key("task", target, lang_tag)
                        if skey in attempted_skeys or skey in planned_skeys:
                            continue
                        if only_unprocessed and store is not None and store.should_skip_run(wf["id"], skey, ver):
                            if skey not in counted_skipped_skeys:
                                counted_skipped_skeys.add(skey)
                                skipped += 1
                            continue
                        run_req: dict[str, Any] = {
                            "target": dict(target),
                            "workflow_id": wf["id"],
                            "mode": "task",
                            "target_language": code,
                            "hi": hi,
                            "forced": forced,
                            "audio_language": audio_lang,
                            "media": {"type": mtype, "title": item.get("title"), "year": item.get("year")},
                            "write": True,
                        }
                        if ref is not None:
                            run_req["subtitle_ref"] = ref
                            if ref.get("file_version") is not None:
                                run_req["expected_file_version"] = ref.get("file_version")
                        planned_skeys.add(skey)
                        planned.append((skey, ver, ref, code, hi, forced, run_req))
                    if stopped_early_at is not None:
                        break

                if stopped_early_at is not None:
                    offset = page_start + stopped_early_at
                    break
                offset = page_start + len(items)
                if len(items) < page_size:
                    exhausted = True
                    break

            if not planned:
                break

            wrote_any = False
            for skey, ver, ref, code, hi, forced, run_req in planned:
                if processed >= max_items:
                    break
                ctx.raise_if_cancelled()
                attempted_skeys.add(skey)
                try:
                    run_res = await execute_workflow(wf, run_req, ctx, write=True)
                except PluginError as exc:
                    abort = is_abort_error(exc)
                    if abort == "cancelled":
                        raise PluginError(CANCELLED, str(exc)) from exc
                    if abort == "budget_exceeded":
                        if store is not None:
                            store.record_run(wf["id"], skey, ver, "failed")
                        return {
                            "ok": False,
                            "processed": processed,
                            "skipped": skipped,
                            "failed": failed + 1,
                            "halted": "budget_exceeded",
                            "error": exc.message or str(exc),
                        }
                    if store is not None:
                        store.record_run(wf["id"], skey, ver, "failed")
                    failed += 1
                    if not continue_on_error:
                        return {
                            "ok": False,
                            "processed": processed,
                            "skipped": skipped,
                            "failed": failed,
                            "error": exc.message or str(exc),
                        }
                    continue
                if store is not None:
                    recorded_ver = _recorded_version(
                        ver,
                        run_res,
                        tracked_subtitle=(ref is not None),
                        language=code,
                        hi=hi,
                        forced=forced,
                    )
                    store.record_run(wf["id"], skey, recorded_ver, "ok")
                processed += 1
                wrote_any = True

            if processed < max_items and not exhausted and scope == "missing_subtitles" and wrote_any:
                # Completed writes shrink the host's missing_only list, so restart
                # scanning from offset 0 while skipping already-attempted keys.
                offset = 0

        return {"ok": failed == 0, "processed": processed, "skipped": skipped, "failed": failed}

    async def on_event(self, event: dict[str, Any], config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        if errors or not workflows:
            return {"handled": False, "ran": 0, "skipped": 0, "workflows": []}

        ev = event if isinstance(event, Mapping) else {}
        ev_type = str(ev.get("type") or "")
        ev_list = ev.get("events") if isinstance(ev.get("events"), list) else ([ev_type] if ev_type else [])
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        target = payload.get("target") if isinstance(payload.get("target"), Mapping) else {}
        traits = payload.get("provider_traits") if isinstance(payload.get("provider_traits"), Mapping) else {}

        is_dl_or_up = bool({"subtitle_downloaded", "subtitle_upgraded"} & set(ev_list))
        if is_dl_or_up and traits.get("host_workflow"):
            return {"handled": False, "ran": 0, "skipped": 0, "workflows": [], "reason": "host_workflow_excluded"}

        media_type = normalize_media_type(target.get("media_type") or payload.get("media_type") or "")
        if not target.get("id") and payload.get("id") is not None and media_type:
            target = {
                "media_type": media_type,
                "id": payload["id"],
                "arr_instance_id": payload.get("arr_instance_id"),
            }
        if not media_type or not target.get("id"):
            return {"handled": False, "ran": 0, "skipped": 0, "workflows": []}

        sub = payload.get("subtitle") if isinstance(payload.get("subtitle"), Mapping) else {}
        raw_lang = sub.get("language") if sub else payload.get("language")
        lang_code, parsed_hi, parsed_forced = parse_lang_tag(raw_lang or "")
        hi = bool(sub.get("hi", payload.get("hi", parsed_hi))) if sub else bool(payload.get("hi", parsed_hi))
        forced = bool(sub.get("forced", payload.get("forced", parsed_forced))) if sub else bool(payload.get("forced", parsed_forced))

        attempted_langs = {
            normalize_lang(code)
            for code in (payload.get("attempted_transcriber_languages") or ())
            if code
        }
        store = StateStore(ctx.data_dir) if ctx.data_dir is not None else None
        if store is not None:
            store.prune_if_due()
        item_cache: dict[str, Any] | None = None

        ran = 0
        skipped = 0
        ran_ids: list[str] = []

        for wf in workflows:
            ctx.raise_if_cancelled()
            if not wf.get("enabled", True):
                continue
            match = wf["match"]
            if media_type not in set(match["media_types"]):
                continue

            # Pick at most one matching trigger per workflow (dedupes download + upgrade).
            matched_trigger: Mapping[str, Any] | None = None
            for trig in wf.get("triggers") or ():
                if _event_trigger_matches(trig, ev_list, payload, media_type, lang_code):
                    matched_trigger = trig
                    break
            if matched_trigger is None:
                continue

            base_ver = str(payload.get("file_version") or payload.get("source_version") or "")
            lang_entries: list[tuple[str, bool, bool, str, dict[str, Any] | None]] = []
            if "media_imported" in ev_list and not lang_code:
                if item_cache is None:
                    res = await ctx.host_call(
                        "host.media.v1",
                        {"op": "get_item", "target": dict(target)},
                        timeout=30.0,
                        cancellable=True,
                    )
                    item_cache = dict(res.get("item") or {}) if isinstance(res, Mapping) else {}
                item_ver = base_ver or str(item_cache.get("source_version") or "")
                if match["requires_existing_subtitle"]:
                    for existing_sub in item_cache.get("subtitles") or ():
                        if not isinstance(existing_sub, Mapping) or existing_sub.get("embedded"):
                            continue
                        c, h, f = parse_lang_tag(existing_sub.get("language"))
                        h = bool(existing_sub.get("hi", h))
                        f = bool(existing_sub.get("forced", f))
                        if not c:
                            continue
                        sub_ver = str(existing_sub.get("file_version") or item_ver)
                        sub_ref: dict[str, Any] = {"language": c, "hi": h, "forced": f}
                        if existing_sub.get("file_version") is not None:
                            sub_ref["file_version"] = existing_sub["file_version"]
                        lang_entries.append((c, h, f, sub_ver, sub_ref))
                else:
                    for raw_tag in item_cache.get("missing_subtitles") or ():
                        c, h, f = parse_lang_tag(raw_tag)
                        if c:
                            lang_entries.append((c, h, f, item_ver, None))
                if not lang_entries:
                    skipped += 1
                    continue
            else:
                if not lang_code:
                    skipped += 1
                    continue
                dl_ref: dict[str, Any] | None = None
                if is_dl_or_up or match["requires_existing_subtitle"]:
                    dl_ref = {"language": lang_code, "hi": hi, "forced": forced}
                    if payload.get("file_version") is not None:
                        dl_ref["file_version"] = payload.get("file_version")
                lang_entries = [(lang_code, hi, forced, base_ver, dl_ref)]

            cooldown = int(matched_trigger.get("cooldown_seconds") or 0)
            burst_cap = int(matched_trigger.get("max_items_per_burst") or 25)
            trigger_langs = (matched_trigger.get("filters") or {}).get("languages") or []

            for c, h, f, entry_ver, entry_ref in lang_entries:
                if trigger_langs and not lang_matches_list(c, trigger_langs):
                    skipped += 1
                    continue
                if not lang_matches_list(c, match["target_languages"]):
                    skipped += 1
                    continue
                if not tri_matches(h, match["hi"]) or not tri_matches(f, match["forced"]):
                    skipped += 1
                    continue
                if "subtitle_missing" in ev_list and _workflow_has_transcriber(wf) and normalize_lang(c) in attempted_langs:
                    skipped += 1
                    continue

                lang_tag = format_lang_tag(c, h, f)
                skey = _scope_key("event", target, lang_tag)
                if store is not None and (
                    store.is_in_cooldown(wf["id"], skey, cooldown)
                    or store.should_skip_run(wf["id"], skey, entry_ver)
                ):
                    skipped += 1
                    continue
                if store is not None and not store.try_consume_burst(wf["id"], burst_cap):
                    skipped += 1
                    continue

                run_req: dict[str, Any] = {
                    "target": dict(target),
                    "workflow_id": wf["id"],
                    "mode": "event",
                    "target_language": c,
                    "hi": h,
                    "forced": f,
                    "score": payload.get("percent_score"),
                    "write": True,
                }
                if entry_ref is not None:
                    run_req["subtitle_ref"] = entry_ref
                    if entry_ref.get("file_version") is not None:
                        run_req["expected_file_version"] = entry_ref["file_version"]
                try:
                    run_res = await execute_workflow(wf, run_req, ctx, write=True)
                except PluginError as exc:
                    abort = is_abort_error(exc)
                    if abort == "cancelled":
                        raise PluginError(CANCELLED, str(exc)) from exc
                    if abort == "budget_exceeded":
                        return {
                            "handled": ran > 0,
                            "ran": ran,
                            "skipped": skipped,
                            "workflows": ran_ids,
                            "halted": "budget_exceeded",
                        }
                    if store is not None:
                        store.record_run(wf["id"], skey, entry_ver, "failed")
                    skipped += 1
                    continue

                if store is not None:
                    recorded_ver = _recorded_version(
                        entry_ver,
                        run_res,
                        tracked_subtitle=(entry_ref is not None),
                        language=c,
                        hi=h,
                        forced=f,
                    )
                    store.record_run(wf["id"], skey, recorded_ver, "ok")
                ran += 1
                if wf["id"] not in ran_ids:
                    ran_ids.append(wf["id"])

        return {"handled": ran > 0, "ran": ran, "skipped": skipped, "workflows": ran_ids}

    async def on_webhook(self, request: dict[str, Any], config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        workflows, errors = parse_workflows(config)
        if errors:
            return {"status": 500, "body": {"error": "Workflow configuration is invalid."}}

        req = request if isinstance(request, Mapping) else {}
        hook_id = str(req.get("hook_id") or "").strip()
        matched: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None
        for wf in workflows:
            if not wf.get("enabled", True):
                continue
            for trig in wf.get("triggers") or ():
                if trig.get("type") == "webhook" and trig.get("id") == hook_id:
                    matched = (wf, trig)
                    break
            if matched is not None:
                break
        if matched is None:
            return {"status": 404, "body": {"error": "Webhook not found."}}
        wf, trig = matched
        if not trig.get("enabled", False):
            return {"status": 403, "body": {"error": "Webhook is disabled."}}

        body = req.get("body")
        if not isinstance(body, Mapping):
            return {"status": 400, "body": {"error": "Request body must be a JSON object."}}

        raw_params = body.get("params")
        params: dict[str, Any] = {}
        if raw_params is not None:
            if not isinstance(raw_params, Mapping):
                return {"status": 400, "body": {"error": "params must be an object."}}
            if raw_params and not trig.get("allow_param_overrides", False):
                return {"status": 400, "body": {"error": "Parameter overrides are not enabled for this webhook."}}
            params = dict(raw_params)

        media_type = normalize_media_type(body.get("media_type"))
        if media_type not in ALLOWED_MEDIA_SET:
            return {"status": 400, "body": {"error": f"Unsupported media_type '{body.get('media_type')}'."}}

        has_id = "id" in body and body.get("id") is not None
        has_ids = "ids" in body and body.get("ids") is not None
        if has_id == has_ids:
            return {"status": 400, "body": {"error": "Provide exactly one of 'id' or 'ids'."}}
        if has_ids:
            if not trig.get("allow_batch", False):
                return {"status": 400, "body": {"error": "Batch 'ids' is not enabled for this webhook."}}
            raw_ids = body.get("ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                return {"status": 400, "body": {"error": "ids must be a non-empty list of positive integers."}}
            if len(raw_ids) > int(trig.get("max_targets", 10)):
                return {"status": 400, "body": {"error": f"ids exceeds max_targets ({trig.get('max_targets', 10)})."}}
            target_ids: list[int] = []
            for item in raw_ids:
                if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                    return {"status": 400, "body": {"error": "ids must contain only positive integers."}}
                if item not in target_ids:
                    target_ids.append(item)
        else:
            single = body.get("id")
            if isinstance(single, bool) or not isinstance(single, int) or single <= 0:
                return {"status": 400, "body": {"error": "id must be a positive integer."}}
            target_ids = [single]

        idem_key = body.get("idempotency_key")
        if idem_key is not None:
            if not isinstance(idem_key, str) or not IDEM_KEY_RE.match(idem_key):
                return {"status": 400, "body": {"error": "idempotency_key must be 1 to 128 printable characters."}}

        try:
            inst_res = await ctx.host_call(
                "host.media.v1",
                {
                    "op": "resolve_instance",
                    "media_type": media_type,
                    "arr_instance_id": body.get("arr_instance_id"),
                    "arr_instance_key": body.get("arr_instance_key"),
                },
                timeout=15.0,
                cancellable=True,
            )
        except PluginError as exc:
            status = 404 if (exc.code == NOT_FOUND or exc.reason == "not_found") else 400
            return {"status": status, "body": {"error": exc.message or str(exc)}}
        resolved_iid = inst_res.get("arr_instance_id") if isinstance(inst_res, Mapping) else None

        canonical_targets: list[dict[str, Any]] = []
        for tid in target_ids:
            cand = {"media_type": media_type, "id": tid, "arr_instance_id": resolved_iid}
            try:
                item_res = await ctx.host_call(
                    "host.media.v1",
                    {"op": "get_item", "target": cand},
                    timeout=15.0,
                    cancellable=True,
                )
            except PluginError as exc:
                status = 404 if (exc.code == NOT_FOUND or exc.reason == "not_found") else 400
                return {"status": status, "body": {"error": exc.message or str(exc)}}
            item_obj = item_res.get("item") if isinstance(item_res, Mapping) else {}
            resolved_target = item_obj.get("target") if isinstance(item_obj, Mapping) else None
            canonical_targets.append(dict(resolved_target) if isinstance(resolved_target, Mapping) else cand)

        digest = str(req.get("body_sha256") or "").strip()
        if not digest:
            canonical_body = json.dumps(dict(body), sort_keys=True, separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha256(canonical_body).hexdigest()

        store: StateStore | None = StateStore(ctx.data_dir) if ctx.data_dir is not None else None
        if store is not None:
            store.prune_if_due()
        if idem_key is not None:
            if store is None:
                return {"status": 500, "body": {"error": "Plugin data directory is unavailable."}}
            outcome, existing = store.claim_webhook_idempotency(wf["id"], idem_key, digest)
            if outcome == "conflict":
                return {
                    "status": 409,
                    "body": {"error": "Idempotency key was already used with a different payload."},
                }
            if outcome == "duplicate":
                saved = store.get_webhook_response(wf["id"], idem_key)
                if saved is not None:
                    return {"status": 200, "body": {**saved, "duplicate": True}}
                return {
                    "status": 200,
                    "body": {
                        "workflow_id": wf["id"],
                        "duplicate": True,
                        "status": existing["status"] if existing else "claiming",
                        "job_id": existing["job_id"] if existing else None,
                    },
                }

        jobs: list[dict[str, Any]] = []
        # Jobs an earlier attempt with this key already queued, so a retry adds only the targets left over.
        queued = store.get_webhook_jobs(wf["id"], idem_key) if store is not None and idem_key is not None else {}
        raw_lang = body.get("target_language") or body.get("language")
        hi = body.get("hi")
        forced = body.get("forced")
        try:
            for tgt in canonical_targets:
                target_key = _scope_key("webhook", tgt, "")
                if target_key in queued:
                    jobs.append(queued[target_key])
                    continue
                run_req: dict[str, Any] = {
                    "target": tgt,
                    "workflow_id": wf["id"],
                    "mode": "webhook",
                    "params": params,
                    "write": True,
                }
                if raw_lang:
                    run_req["target_language"] = str(raw_lang).strip()
                if isinstance(hi, bool):
                    run_req["hi"] = hi
                if isinstance(forced, bool):
                    run_req["forced"] = forced
                enq = await ctx.host_call(
                    "host.jobs.v1",
                    {
                        "op": "enqueue",
                        "target_op": "run",
                        "job_name": f"Workflow {wf['name']}: {media_type} {tgt['id']}"[:160],
                        "request": run_req,
                    },
                    timeout=15.0,
                    cancellable=True,
                )
                jobs.append({
                    "target": tgt,
                    "job_id": enq.get("job_id") if isinstance(enq, Mapping) else None,
                    "session": enq.get("session") if isinstance(enq, Mapping) else None,
                })
                if store is not None and idem_key is not None:
                    store.record_webhook_job(wf["id"], idem_key, target_key, jobs[-1])
        except PluginError as exc:
            if store is not None and idem_key is not None:
                if not jobs:
                    store.release_webhook_claim(wf["id"], idem_key)
                else:
                    store.record_run(wf["id"], f"webhook:{idem_key}", digest, "partial", job_id=jobs[0]["job_id"])
            status = 429 if exc.code == RATE_LIMITED else (409 if exc.code == CONFLICT else 500)
            return {"status": status, "body": {"error": exc.message or str(exc)}}

        resp_body: dict[str, Any] = {
            "workflow_id": wf["id"],
            "job_id": jobs[0]["job_id"] if len(jobs) == 1 else None,
            "session": jobs[0]["session"] if len(jobs) == 1 else None,
            "jobs": jobs,
        }
        if store is not None and idem_key is not None:
            first_job_id = jobs[0]["job_id"] if jobs else None
            store.record_run(wf["id"], f"webhook:{idem_key}", digest, "queued", job_id=first_job_id)
            store.record_webhook_response(wf["id"], idem_key, resp_body)
        return {"status": 202, "body": resp_body}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        if action == "add_preset":
            raw_text = cfg.get("workflows_json")
            if raw_text in (None, ""):
                current: list[Any] = []
            else:
                try:
                    decoded = json.loads(str(raw_text))
                except ValueError as exc:
                    return {"ok": False, "error": f"workflows_json is not valid JSON: {exc}"}
                if not isinstance(decoded, list):
                    return {"ok": False, "error": "workflows_json must be a JSON array."}
                current = list(decoded)
            if len(current) >= MAX_WORKFLOWS:
                return {"ok": False, "error": f"Cannot exceed {MAX_WORKFLOWS} workflows."}
            preset_id = str(cfg.get("preset_to_add") or PRESET_IDS[0]).strip()
            preset = get_preset(preset_id)
            if preset is None:
                return {"ok": False, "error": f"Unknown preset '{preset_id}'."}
            existing_ids = {item.get("id") for item in current if isinstance(item, Mapping)}
            base_id = preset["id"]
            if base_id in existing_ids:
                suffix = 2
                while f"{base_id}_{suffix}" in existing_ids:
                    suffix += 1
                preset["id"] = f"{base_id}_{suffix}"
                preset["name"] = f"{preset['name']} ({suffix})"
            current.append(preset)
            new_json = json.dumps(current, indent=2)
            if len(new_json) > MAX_JSON_CHARS:
                return {"ok": False, "error": f"workflows_json would exceed {MAX_JSON_CHARS} characters."}
            return {
                "ok": True,
                "message": f"Added preset '{preset['name']}'.",
                "value": new_json,
                "workflows_json": new_json,
            }

        if action == "validate_all":
            res = self.validate(dict(cfg), ctx)
            workflows, _ = parse_workflows(cfg)
            if res["valid"]:
                return {
                    "ok": True,
                    "valid": True,
                    "errors": [],
                    "message": f"All {len(workflows)} workflow(s) are valid.",
                }
            return {
                "ok": False,
                "valid": False,
                "errors": res["errors"],
                "message": "; ".join(res["errors"]),
            }

        if action == "dry_run_plan":
            workflows, errors = parse_workflows(cfg)
            if errors:
                return {"ok": False, "valid": False, "errors": errors, "message": "; ".join(errors)}
            catalog: Mapping[str, Any] = {}
            catalog_checked = False
            warnings: list[str] = []
            if ctx is not None:
                try:
                    reply = await ctx.host_call("host.plugins.v1", {"op": "catalog"}, timeout=30.0)
                except PluginError:
                    warnings.append("Live plugin availability could not be checked.")
                else:
                    if isinstance(reply, Mapping):
                        catalog = reply
                        catalog_checked = True
            plans: list[dict[str, Any]] = []
            for wf in workflows:
                if not wf.get("enabled", True):
                    continue
                primary_ids, fallback_ids = topological_order(wf["steps"])
                by_id = {s["id"]: s for s in wf["steps"]}
                plan_steps = []
                for sid in primary_ids:
                    step = by_id[sid]
                    ok, detail = resolve_step_availability(step, catalog) if catalog_checked else (True, "not checked")
                    plan_steps.append({
                        "id": sid,
                        "kind": step["kind"],
                        "label": step["label"],
                        "when": step.get("when") or {},
                        "on_error": step.get("on_error") or "fail",
                        "fallback_step_id": step.get("fallback_step_id"),
                        "available": ok,
                        "resolved": detail,
                    })
                plans.append({
                    "id": wf["id"],
                    "name": wf["name"],
                    "modes": wf["modes"],
                    "primary_order": primary_ids,
                    "fallback_steps": sorted(fallback_ids),
                    "steps": plan_steps,
                })
            return {
                "ok": True,
                "message": f"Compiled {len(plans)} enabled workflow plan(s).",
                "catalog_checked": catalog_checked,
                "warnings": warnings,
                "plans": plans,
            }

        return {
            "ok": False,
            "error": f"Unknown action: {action}",
            "message": f"Unknown action: {action}",
        }
