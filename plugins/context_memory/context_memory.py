"""Per-Title Context Memory extension plugin for Bazarr+ (bazarr.extension.v1).

Pure Python (py3-none-any), zero network permission, zero secrets, zero native ML wheels.
Runs directly on frozen Bazarr+ v2.8.3-rc1 and bazarr-plugin-sdk v0.3.0 using standard
HostClient capabilities:
- host.media.v1: read-only media metadata and subtitle index
- host.subtitles.v1: read source subtitles and write translated subtitles atomically
- host.ai_transform.v1: AI-only translation and out-of-band extraction/distillation
  (structurally restricted by the host to ai_translator.backend.v1 connections)
- host.plugins.v1: optional discovery and RPC to context_sources (provides context_sources.v1)
- host.jobs.v1 / host.events.v1: optional background tasks and event subscriptions
"""

from __future__ import annotations

import base64
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping

from bazarr_plugin_sdk import HostClient, PluginContext
from bazarr_plugin_sdk.contributions import empty_contributions
from bazarr_plugin_sdk.errors import DECLINED, INVALID_CONFIG, NOT_FOUND, PluginError
from bazarr_plugin_sdk.extension.v1 import KIND_API, ExtensionPlugin

# Ensure sibling helper modules in the plugin bundle directory are importable even
# when loaded via importlib.util.spec_from_file_location in standalone tests.
_BUNDLE_DIR = str(Path(__file__).resolve().parent)
if _BUNDLE_DIR not in sys.path:
    sys.path.insert(0, _BUNDLE_DIR)

from cm_matching import (  # noqa: E402
    harvest_cross_episode_glossary,
    harvest_human_sub_glossary,
    harvest_single_episode_entities,
    mine_season_prescan_entities,
)
from cm_retrieval import (  # noqa: E402
    build_context_pack,
    distill_external_prose_via_llm,
    extract_candidates_via_llm,
    index_card_vectors,
    query_batch_notes,
    resolve_token_budget,
    suggest_glossary_via_llm,
)
from cm_security import MAX_EPISODE_BLURB_CHARS, clean_text, normalize_lang  # noqa: E402
from cm_storage import (  # noqa: E402
    HARD_CAP_BYTES,
    LIMIT_BYTES,
    PACK_SCHEMA,
    WARN_BYTES,
    ContextMemoryStore,
    canonical_title_key,
    parse_season_int,
)
from cm_subtitles import (  # noqa: E402
    align_cues_by_timestamp,
    extract_cue_spans,
    parse_subtitle,
    render_translation_system_prompt,
    serialize_subtitle,
    subtitle_bytes_from_host_result,
)
from cm_tmdb import parse_raw_tmdb_response  # noqa: E402

PLUGIN_ID = "context_memory"
PLUGIN_VERSION = "1.0.1"
SOURCES_CAPABILITY = "context_sources.v1"

logger = logging.getLogger("bazarr_plugin_sdk.plugin.context_memory")

DEFAULT_CONFIG: dict[str, Any] = {
    "auto_translate_opt_in": False,
    "default_token_budget": 550,
    "enable_llm_extraction": False,
    "enable_vector_retrieval": True,
    "enable_batch_recall": False,
    "vector_dimensions": 512,
    "default_connection_id": "",
    "default_model_override": "",
    "translation_chunk_size": 40,
}


def _unwrap_request(request: dict[str, Any] | None) -> dict[str, Any]:
    """Accept flat requests as well as nested {'media': ..., 'payload': {...}} envelopes."""
    raw = dict(request or {})
    nested = raw.get("payload")
    if isinstance(nested, dict):
        merged = dict(nested)
        for key, value in raw.items():
            if key == "payload":
                continue
            if value is not None or key not in merged:
                merged[key] = value
        return merged
    return raw


def _host_target(target: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a panel target for host.media.v1 / host.subtitles.v1 calls."""
    if not isinstance(target, Mapping) or target.get("id") is None:
        return None
    mtype = str(target.get("media_type") or "").strip().lower()
    host_mtype = "sports" if mtype == "sports_event" else mtype
    out: dict[str, Any] = {"media_type": host_mtype, "id": target.get("id")}
    if target.get("arr_instance_id") is not None:
        out["arr_instance_id"] = target.get("arr_instance_id")
    entity = str(target.get("entity") or "").strip().lower()
    if entity:
        out["entity"] = entity
    return out


def _media_from_target(target: Mapping[str, Any] | None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a canonical media identity dict from a host target and optional extra fields."""
    media = dict(extra or {})
    if not isinstance(target, Mapping):
        return media
    mtype = str(target.get("media_type") or media.get("media_type") or "").strip().lower()
    raw_id = target.get("id")
    arr_id = target.get("arr_instance_id")
    raw_entity = str(target.get("entity") or media.get("entity") or "").strip().lower()
    if mtype:
        media["media_type"] = mtype
    if raw_entity:
        media["entity"] = raw_entity
    elif mtype == "sports_event":
        media["entity"] = "event"
    if arr_id is not None and media.get("arr_instance_id") is None:
        media["arr_instance_id"] = arr_id
    if raw_id is not None:
        if mtype == "movie":
            media.setdefault("radarr_id", raw_id)
            media.setdefault("media_id", raw_id)
        elif mtype == "series":
            media.setdefault("sonarr_series_id", raw_id)
            media.setdefault("media_id", raw_id)
        elif mtype == "episode":
            media.setdefault("sonarr_episode_id", raw_id)
            media.setdefault("media_id", raw_id)
        elif mtype == "source":
            media.setdefault("source_item_id", raw_id)
            media.setdefault("media_id", raw_id)
        elif mtype in ("sports", "sports_event"):
            if media.get("entity") == "league":
                media.setdefault("sportarr_league_id", raw_id)
            else:
                media.setdefault("sportarr_event_id", raw_id)
            media.setdefault("media_id", raw_id)
        else:
            media.setdefault("media_id", raw_id)
    return media


class ContextMemoryStorePlugin(ExtensionPlugin):
    """Per-Title Context Memory extension plugin (bazarr.extension.v1) with bundled sandboxed UI."""

    kind_apis = (KIND_API,)
    max_in_flight = 4

    def __init__(self, *, data_dir: str | Path | None = None) -> None:
        self._explicit_data_dir = Path(data_dir) if data_dir is not None else None
        self._stores: dict[str, ContextMemoryStore] = {}

    def _get_store(self, ctx: PluginContext | None = None) -> ContextMemoryStore:
        raw_dir: str | Path | None = self._explicit_data_dir
        if raw_dir is None and ctx is not None and getattr(ctx, "data_dir", None):
            raw_dir = ctx.data_dir
        if raw_dir is None:
            env_dir = os.environ.get("BAZARR_PLUGIN_DATA_DIR")
            if env_dir:
                raw_dir = env_dir
        if raw_dir is None:
            raise RuntimeError("data_dir is required for context_memory")
        key = str(Path(raw_dir).resolve())
        store = self._stores.get(key)
        if store is None:
            store = ContextMemoryStore(key)
            self._stores[key] = store
        return store

    def _normalize_config(self, config: dict[str, Any] | None) -> dict[str, Any]:
        merged = {**DEFAULT_CONFIG, **(config or {})}
        merged["auto_translate_opt_in"] = bool(merged["auto_translate_opt_in"])
        merged["enable_llm_extraction"] = bool(merged["enable_llm_extraction"])
        merged["enable_vector_retrieval"] = bool(merged["enable_vector_retrieval"])
        merged["enable_batch_recall"] = bool(merged["enable_batch_recall"])
        try:
            budget = int(merged.get("default_token_budget") or 550)
        except (TypeError, ValueError):
            budget = 550
        merged["default_token_budget"] = max(120, min(budget, 1000))
        try:
            dims = int(merged.get("vector_dimensions") or 512)
        except (TypeError, ValueError):
            dims = 512
        merged["vector_dimensions"] = max(64, min(dims, 3072))
        merged["default_connection_id"] = str(merged.get("default_connection_id") or "").strip()
        merged["default_model_override"] = str(merged.get("default_model_override") or "").strip()
        try:
            chunk = int(merged.get("translation_chunk_size") or 40)
        except (TypeError, ValueError):
            chunk = 40
        merged["translation_chunk_size"] = max(10, min(chunk, 120))
        return merged

    def _host(self, ctx: PluginContext | None) -> HostClient | None:
        if ctx is None or not hasattr(ctx, "host_call_sync"):
            return None
        return HostClient(ctx)

    # ------------------------------------------------------------------ Optional HostClient bridges

    def _discover_sources_plugin_id(self, ctx: PluginContext | None) -> str | None:
        host = self._host(ctx)
        if host is None:
            return None
        try:
            res = host.plugins.list_sync(provides=SOURCES_CAPABILITY, timeout=5.0)
            for item in res.get("plugins") or []:
                pid = str(item.get("id") or "").strip()
                if pid and pid != PLUGIN_ID:
                    return pid
        except Exception as exc:
            logger.debug("Failed to discover %s plugin: %s", SOURCES_CAPABILITY, exc)
            return None
        return None

    def _probe_sources_status(self, ctx: PluginContext | None) -> dict[str, Any]:
        host = self._host(ctx)
        if host is None:
            return {
                "available": False,
                "plugin_id": None,
                "sources_enabled": [],
                "tmdb_configured": False,
                "embed_configured": False,
            }
        pid = self._discover_sources_plugin_id(ctx)
        if not pid:
            return {
                "available": False,
                "plugin_id": None,
                "sources_enabled": [],
                "tmdb_configured": False,
                "embed_configured": False,
            }
        try:
            status = host.plugins.call_sync(pid, "run", {"op": "status"}, timeout=8.0)
            if isinstance(status, dict) and status.get("ok"):
                src_map = status.get("sources") if isinstance(status.get("sources"), dict) else {}
                enabled = sorted(k for k, v in src_map.items() if v)
                return {
                    "available": True,
                    "plugin_id": pid,
                    "sources_enabled": enabled,
                    "tmdb_configured": bool(status.get("tmdb_configured", False)),
                    "embed_configured": bool(status.get("embed_configured", False)),
                    "embed_provider": str(status.get("embed_provider") or "none"),
                }
        except Exception as exc:
            logger.debug("Failed to probe status for plugin %s: %s", pid, exc)
        return {
            "available": True,
            "plugin_id": pid,
            "sources_enabled": ["wikidata", "anilist"],
            "tmdb_configured": False,
            "embed_configured": False,
        }

    def _make_embed_fn(self, ctx: PluginContext | None, config: dict[str, Any] | None = None):
        cfg = self._normalize_config(config)
        if not cfg.get("enable_vector_retrieval", True):
            return None
        host = self._host(ctx)
        if host is None:
            return None
        dims = int(cfg.get("vector_dimensions") or 512)
        cached_pid: dict[str, str | None] = {"pid": None, "probed": False}

        def _embed(texts: list[str]) -> dict[str, Any] | None:
            if not texts:
                return {"available": False}
            if not cached_pid["probed"]:
                cached_pid["pid"] = self._discover_sources_plugin_id(ctx)
                cached_pid["probed"] = True
            pid = cached_pid["pid"]
            if not pid:
                return {"available": False}
            try:
                res = host.plugins.call_sync(
                    pid,
                    "run",
                    {"op": "embed", "texts": list(texts), "options": {"dimensions": dims}},
                    timeout=20.0,
                )
                return res if isinstance(res, dict) else {"available": False}
            except Exception as exc:
                logger.debug("Embedding call via plugin %s failed: %s", pid, exc)
                return {"available": False}

        return _embed

    def _make_transform_fn(
        self,
        ctx: PluginContext | None,
        *,
        config: dict[str, Any] | None = None,
        connection_id: str | int | None = None,
        model_override: str | None = None,
    ):
        host = self._host(ctx)
        if host is None:
            return None
        cfg = self._normalize_config(config)
        conn = connection_id or cfg.get("default_connection_id") or None
        model = model_override or cfg.get("default_model_override") or None

        def _transform(payload: dict[str, Any]) -> dict[str, Any] | None:
            try:
                sys_prompt = str(payload.get("system_prompt") or "")
                input_lines = payload.get("lines")
                if isinstance(input_lines, list) and input_lines:
                    lines_to_send = [str(x) for x in input_lines]
                else:
                    if payload.get("json_schema"):
                        sys_prompt += "\nReturn a single valid JSON object matching the requested schema. No markdown fences or commentary."
                    lines_to_send = [str(payload.get("user_prompt") or "")]
                res = host.ai_transform.transform_lines_sync(
                    lines_to_send,
                    sys_prompt,
                    task_tag=str(payload.get("task_tag") or "context_memory"),
                    connection_id=conn,
                    model_override=model,
                    timeout=60.0,
                )
                if not isinstance(res, Mapping):
                    return {"available": False}
                if str(res.get("partial_error") or "").strip():
                    return {"available": False}
                lines = res.get("lines")
                if isinstance(lines, list) and lines:
                    return {
                        "lines": [str(x) for x in lines],
                        "text": "\n".join(str(x) for x in lines),
                        "model": res.get("model") or res.get("model_used") or "",
                    }
                return res
            except Exception as exc:
                logger.debug("AI transform call failed (task_tag=%s): %s", payload.get("task_tag"), exc)
                return {"available": False}

        return _transform

    def _resolve_host_media(
        self,
        ctx: PluginContext | None,
        target: Mapping[str, Any] | None,
        fallback_media: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Resolve media metadata and indexed external subtitles via host.media.v1.

        Supports both leaf targets (movie, episode, sports event, source item) and container
        targets (series, sports league, source group), while remaining 100% backwards-compatible
        with older hosts that do not support container targets or additive metadata fields.
        """
        media = _media_from_target(target, fallback_media)
        subtitles: list[dict[str, Any]] = []
        mtype = str((target or {}).get("media_type") or media.get("media_type") or "").strip().lower()
        entity = str((target or {}).get("entity") or media.get("entity") or "").strip().lower()

        host = self._host(ctx)
        host_item_accepted = False
        host_mtype = "sports" if mtype == "sports_event" else mtype
        if host is not None and isinstance(target, Mapping) and host_mtype in ("episode", "movie", "series", "sports", "source") and target.get("id") is not None:
            host_target: dict[str, Any] = {
                "media_type": host_mtype,
                "id": target.get("id"),
            }
            if target.get("arr_instance_id") is not None:
                host_target["arr_instance_id"] = target.get("arr_instance_id")
            if entity:
                host_target["entity"] = entity
            try:
                res = host.media.get_item_sync(host_target, timeout=10.0)
                item = res.get("item") if isinstance(res, Mapping) else None
                if isinstance(item, Mapping):
                    item_entity = str(item.get("entity") or "").strip().lower()
                    item_source_kind = str(item.get("source_kind") or "").strip().lower()
                    # Backwards-compat guard: older hosts ignore `entity="league"` on sports and return
                    # TableSportsEvents instead of TableSportsLeagues. Only accept container responses
                    # when the host explicitly confirms the container entity/kind.
                    if host_mtype == "sports" and entity == "league" and item_entity != "league":
                        item = None
                    elif host_mtype == "source" and entity == "group" and item_entity != "group" and item_source_kind not in ("show", "league"):
                        item = None

                if isinstance(item, Mapping):
                    host_item_accepted = True
                    raw_item_title = str(item.get("title") or "").strip()
                    series_title = str(item.get("series_title") or "").strip()
                    league_title = str(item.get("league_title") or "").strip()
                    is_ep_leaf = host_mtype == "episode" or (host_mtype == "source" and item_source_kind == "episode")
                    if series_title:
                        media["series_title"] = series_title
                    if league_title:
                        media["league_title"] = league_title
                    if is_ep_leaf:
                        if series_title and not media.get("title"):
                            media["title"] = series_title
                        else:
                            media["_is_episode_leaf"] = True
                            if raw_item_title and not media.get("title"):
                                media["title"] = raw_item_title
                    elif raw_item_title and not media.get("title"):
                        media["title"] = raw_item_title
                    if raw_item_title or series_title:
                        media["_host_title_resolved"] = True
                    if item.get("year") and not media.get("year"):
                        media["year"] = item["year"]
                    if item.get("audio_languages") and not media.get("audio_languages"):
                        media["audio_languages"] = list(item["audio_languages"])
                    if isinstance(item.get("seasons"), list) and not media.get("seasons"):
                        clean_seasons = sorted({parse_season_int(s) for s in item["seasons"] if parse_season_int(s) > 0})
                        if clean_seasons:
                            media["seasons"] = clean_seasons
                    if isinstance(item.get("profile_languages"), list) and not media.get("profile_languages"):
                        media["profile_languages"] = [
                            normalize_lang(str(x)) for x in item["profile_languages"] if str(x or "").strip()
                        ]
                    if isinstance(item.get("missing_subtitles"), list) and not media.get("missing_subtitles"):
                        media["missing_subtitles"] = list(item["missing_subtitles"])
                    if item.get("entity") and not media.get("entity"):
                        media["entity"] = str(item["entity"]).strip().lower()
                    for id_key in ("tmdb_id", "tvdb_id", "imdb_id"):
                        val = item.get(id_key)
                        if val is not None and str(val).strip() not in ("", "0") and not media.get(id_key):
                            media[id_key] = str(val).strip()
                    if item.get("series_id") is not None and media.get("series_id") is None:
                        media["series_id"] = item["series_id"]
                        media.setdefault("sonarr_series_id", item["series_id"])
                    if item.get("season_number") is not None and media.get("season_number") is None:
                        media["season_number"] = item["season_number"]
                    if item.get("episode_number") is not None and media.get("episode_number") is None:
                        media["episode_number"] = item["episode_number"]
                    if item.get("league_id") is not None and media.get("league_id") is None:
                        media["league_id"] = item["league_id"]
                    if item.get("sport") and not media.get("sport"):
                        media["sport"] = str(item["sport"]).strip()
                    if item.get("season") is not None and media.get("season") is None:
                        media["season"] = item["season"]
                    if item.get("source_group_id") is not None and media.get("source_group_id") is None:
                        media["source_group_id"] = item["source_group_id"]
                    if item.get("source_kind") and not media.get("source_kind"):
                        media["source_kind"] = str(item["source_kind"]).strip().lower()
                    raw_subs = item.get("subtitles")
                    if isinstance(raw_subs, list):
                        subtitles = [dict(s) for s in raw_subs if isinstance(s, Mapping)]
            except Exception as exc:
                logger.debug("host.media.v1 lookup failed for target %s: %s", target, exc)

        # Normalize active season/episode fields from host metadata.
        if media.get("season") is None and media.get("season_number") is not None:
            media["season"] = parse_season_int(media["season_number"])
        if media.get("episode") is None and media.get("episode_number") is not None:
            try:
                media["episode"] = int(media["episode_number"])
            except (TypeError, ValueError):
                pass
        is_sports_media = (
            mtype in ("sports", "sports_event")
            or str(media.get("source_kind") or "").lower() in ("league", "sports_event")
        )
        if is_sports_media and parse_season_int(media.get("season")) == 0 and media.get("year"):
            media["season"] = parse_season_int(media["year"])

        # Auto-link parent league key for Sportarr events and Local Source sports events.
        eff_entity = str(media.get("entity") or entity).strip().lower()
        eff_skind = str(media.get("source_kind") or "").strip().lower()
        if mtype in ("sports", "sports_event") and eff_entity != "league" and media.get("league_id") is not None:
            lid = str(media["league_id"]).strip()
            if lid:
                arr_inst = str(media.get("arr_instance_id") if media.get("arr_instance_id") is not None else "").strip()
                media["auto_parent_title_key"] = (
                    f"sports:league:{arr_inst}:{lid}" if arr_inst else f"sports:league:{lid}"
                )
        elif mtype == "source" and eff_skind == "sports_event" and media.get("source_group_id") is not None:
            gid = str(media["source_group_id"]).strip()
            if gid:
                media["auto_parent_title_key"] = f"sports:source_league:{gid}"

        # Graceful fallback for older hosts (or missing container fields): hydrate from stored titles metadata.
        if not host_item_accepted or not media.get("title") or (is_sports_media and not media.get("sport")):
            try:
                store = self._get_store(ctx)
                tk = canonical_title_key(media)
                stored = store.get_title_meta(tk)
                if stored:
                    if stored.get("title") and not media.get("title"):
                        media["title"] = stored["title"]
                    if stored.get("sport") and not media.get("sport"):
                        media["sport"] = stored["sport"]
                    if stored.get("year") and not media.get("year"):
                        media["year"] = stored["year"]
                    for id_key in ("tmdb_id", "tvdb_id", "imdb_id"):
                        if stored.get(id_key) and not media.get(id_key):
                            media[id_key] = stored[id_key]
            except Exception as exc:
                logger.debug("Fallback store metadata hydration failed: %s", exc)
        return media, subtitles

    def _list_ai_connections(self, ctx: PluginContext | None) -> dict[str, Any]:
        """List enabled AI translator connections via host.ai_transform.v1 (strictly AI-only)."""
        host = self._host(ctx)
        if host is None:
            return {"available": False, "connections": []}
        try:
            res = host.ai_transform.list_connections_sync(timeout=10.0)
            conns = [dict(c) for c in (res.get("connections") or []) if isinstance(c, Mapping)]
            return {"available": bool(conns), "connections": conns}
        except Exception as exc:
            return {"available": False, "connections": [], "error": str(exc)}

    def _list_connection_models(self, ctx: PluginContext | None, connection_id: str | int) -> list[str]:
        host = self._host(ctx)
        if host is None or not connection_id:
            return []
        try:
            res = host.ai_transform.list_models_sync(connection_id, timeout=10.0)
            raw_models = res.get("models") if isinstance(res, Mapping) else []
            out: list[str] = []
            for m in raw_models or []:
                if isinstance(m, str) and m.strip():
                    out.append(m.strip())
                elif isinstance(m, Mapping):
                    mid = str(m.get("id") or m.get("name") or "").strip()
                    if mid:
                        out.append(mid)
            return out
        except Exception as exc:
            logger.debug("list_models failed for connection %s: %s", connection_id, exc)
            return []

    # ------------------------------------------------------------------ ExtensionPlugin lifecycle

    def describe(self) -> dict[str, Any]:
        return {
            "id": PLUGIN_ID,
            "name": "Per-Title Context Memory",
            "version": PLUGIN_VERSION,
            "kind_api": KIND_API,
            "pack_schema": PACK_SCHEMA,
            "fact_bundle_schema": "bazarr.context_facts.v1",
            "capabilities": {
                "structured_glossary": True,
                "fts5_dual": True,
                "season_prescan": True,
                "llm_extraction": True,
                "vector_rrf": True,
                "batch_recall": True,
                "ai_context_translation": True,
                "bundled_ui": True,
                "network": False,
            },
            "storage_limits": {
                "warn_bytes": WARN_BYTES,
                "limit_bytes": LIMIT_BYTES,
                "hard_cap_bytes": HARD_CAP_BYTES,
            },
        }

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del ctx
        cfg = self._normalize_config(config)
        contrib = empty_contributions()
        contrib["media_actions"] = [
            {
                "id": "translate_with_context",
                "label": "Translate with Context Memory",
                "description": "Translate an existing subtitle using this title's verified glossary, character genders, and T/V registers via your AI Subtitle Translator backend.",
                "op": "run",
                "media_types": ["episode", "movie", "source", "sports"],
                "requires_existing_subtitle": True,
                "group": "Context Memory",
            },
            {
                "id": "bootstrap_context",
                "label": "Bootstrap Context Memory",
                "description": "Run local Season Pre-Scan over indexed source subtitles to populate candidate character names and terms.",
                "op": "run",
                "media_types": ["episode", "movie", "source", "sports"],
                "requires_existing_subtitle": False,
                "group": "Context Memory",
            },
        ]
        contrib["subtitle_actions"] = [
            {
                "id": "translate_with_context",
                "label": "Translate with Context Memory",
                "description": "Translate this subtitle with Per-Title Context Memory injected into the AI translator prompt.",
                "op": "run",
                "media_types": ["episode", "movie", "source", "sports"],
                "requires_existing_subtitle": True,
                "supports_preview": True,
                "formats": ["srt", "vtt", "ass", "ssa"],
                "group": "Context Memory",
            }
        ]
        if cfg["auto_translate_opt_in"]:
            contrib["events"] = [{"event": "media_imported", "priority": 200}]
        return contrib

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        raw = config or {}
        errors: list[dict[str, str]] = []
        raw_budget = raw.get("default_token_budget", 550)
        if isinstance(raw_budget, bool) or not isinstance(raw_budget, int) or not (120 <= raw_budget <= 1000):
            errors.append({"field": "default_token_budget", "message": "Token budget must be an integer between 120 and 1000."})
        raw_dims = raw.get("vector_dimensions", 512)
        if isinstance(raw_dims, bool) or not isinstance(raw_dims, int) or not (64 <= raw_dims <= 3072):
            errors.append({"field": "vector_dimensions", "message": "Vector dimensions must be between 64 and 3072."})
        raw_chunk = raw.get("translation_chunk_size", 40)
        if isinstance(raw_chunk, bool) or not isinstance(raw_chunk, int) or not (10 <= raw_chunk <= 120):
            errors.append({"field": "translation_chunk_size", "message": "Translation chunk size must be between 10 and 120."})
        return {
            "valid": not errors,
            "errors": errors,
            "contributions": self.contributions(raw, ctx),
        }

    def migrate(
        self,
        from_version: int,
        settings: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del from_version, ctx
        return {**DEFAULT_CONFIG, **(settings or {})}

    def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        del secrets
        if field == "default_connection_id":
            info = self._list_ai_connections(ctx)
            return [
                {"value": str(c["id"]), "label": str(c.get("label") or c["id"])}
                for c in info["connections"]
                if c.get("enabled", True)
            ]
        if field == "default_model_override":
            conn_id = str((config or {}).get("default_connection_id") or "").strip()
            if not conn_id:
                return []
            return [{"value": m, "label": m} for m in self._list_connection_models(ctx, conn_id)]
        return []

    def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del secrets
        validated = self._normalize_config(config)
        store = self._get_store(ctx)
        stats = store.global_stats()
        ai_info = self._list_ai_connections(ctx)
        sources = self._probe_sources_status(ctx)
        return {
            "ok": True,
            "message": (
                f"SQLite WAL store ready ({stats['titles']} titles, {stats['storage']['db_bytes']} bytes; "
                f"AI connections: {len(ai_info['connections'])}; "
                f"external sources: {'connected' if sources['available'] else 'offline'})"
            ),
            "config": validated,
            "storage": stats["storage"],
            "ai_connections": len(ai_info["connections"]),
            "sources_available": sources["available"],
        }

    # ------------------------------------------------------------------ ExtensionPlugin entry points

    def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Unified extension.v1 run entry point for media actions, subtitle actions, and cross-plugin RPC."""
        req = _unwrap_request(request)
        op = str(req.get("op") or req.get("action_id") or req.get("action") or "query").strip().lower()
        target = req.get("target") if isinstance(req.get("target"), Mapping) else None
        config = req.get("config") if isinstance(req.get("config"), dict) else {}

        if op in ("translate", "translate_with_context"):
            return self.translate_with_context(req, ctx, target=target, config=config)
        if op == "translate_job":
            return self.translate_job(req, ctx, target=target, config=config)
        if op in ("bootstrap", "bootstrap_context", "prescan"):
            return self.bootstrap(req, ctx, target=target)
        if op == "query":
            return self.query(req, ctx, target=target)
        if op == "preview":
            return self.preview(req, ctx, target=target)
        if op == "query_batch":
            return self.query_batch(req, ctx, target=target)
        if op == "enrich":
            return self.enrich(req, ctx, target=target)
        if op == "auto_enrich":
            return self.auto_enrich(req, ctx, target=target)
        if op == "enrich_job":
            return self.enrich_job(req, ctx, target=target)
        if op == "suggest_glossary":
            return self.enqueue_suggest_glossary(req, ctx, target=target)
        if op == "suggest_glossary_job":
            return self.suggest_glossary_job(req, ctx, target=target)
        if op == "job_status":
            return self.job_status(req, ctx)
        if op in ("ingest", "facts"):
            return self.ingest(req, ctx, target=target)
        if op == "review":
            return self.review(req, ctx, target=target)
        if op == "entries":
            return self.entries(req, ctx, target=target)
        if op == "connections":
            return self.connections(req, ctx, target=target)
        if op == "export_pack":
            return self.export_pack(req, ctx, target=target)
        if op == "import_pack":
            return self.import_pack(req, ctx, target=target)
        if op == "extract_candidates":
            return self.extract_candidates(req, ctx, target=target)
        if op == "compact":
            return self.compact(req, ctx)
        if op == "set_title_meta":
            return self.set_title_meta(req, ctx, target=target)
        if op == "link_league":
            return self.link_league(req, ctx, target=target)
        if op == "delete_title":
            return self.delete_title(req, ctx, target=target)
        if op in ("presets", "list_presets"):
            return self.list_presets(req, ctx, target=target)
        if op == "create_preset":
            return self.create_preset(req, ctx)
        if op == "update_preset":
            return self.update_preset(req, ctx)
        if op == "delete_preset":
            return self.delete_preset(req, ctx)
        if op == "upsert_preset_entry":
            return self.upsert_preset_entry(req, ctx)
        if op == "delete_preset_entry":
            return self.delete_preset_entry(req, ctx)
        if op == "attach_preset":
            return self.attach_preset(req, ctx, target=target)
        if op == "detach_preset":
            return self.detach_preset(req, ctx, target=target)
        if op == "export_preset_pack":
            return self.export_preset_pack(req, ctx)
        if op == "import_preset_pack":
            return self.import_preset_pack(req, ctx, target=target)
        if op == "status":
            return self.status(req, ctx)
        if op == "sources_status":
            return self.sources_status(req, ctx)
        raise PluginError(INVALID_CONFIG, f"Unsupported context_memory op '{op}'.")

    def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Handle both settings_page actions and sandboxed media panel actions."""
        del secrets
        req = dict(params or {})
        req["config"] = config or {}
        if target is not None:
            req["target"] = dict(target)
            req["media"] = _media_from_target(target, req.get("media") if isinstance(req.get("media"), Mapping) else None)
        act = str(action or req.get("action") or "entries").strip().lower()
        if act in ("entries", "list"):
            return self.entries(req, ctx, target=target)
        if act in ("connections", "translate_options"):
            return self.connections(req, ctx, target=target)
        if act == "bootstrap":
            return self.bootstrap(req, ctx, target=target)
        if act == "enrich":
            return self.enqueue_enrich(req, ctx, target=target)
        if act == "suggest_glossary":
            return self.enqueue_suggest_glossary(req, ctx, target=target)
        if act == "job_status":
            return self.job_status(req, ctx)
        if act in ("ingest", "facts"):
            return self.ingest(req, ctx, target=target)
        if act == "review":
            return self.review(req, ctx, target=target)
        if act == "preview":
            return self.preview(req, ctx, target=target)
        if act in ("translate", "translate_with_context"):
            return self.enqueue_translate(req, ctx, target=target, config=config)
        if act == "extract_candidates":
            return self.extract_candidates(req, ctx, target=target)
        if act == "export_pack":
            return self.export_pack(req, ctx, target=target)
        if act == "import_pack":
            return self.import_pack(req, ctx, target=target)
        if act in ("compact", "compact_store"):
            return self.compact(req, ctx)
        if act == "set_title_meta":
            return self.set_title_meta(req, ctx, target=target)
        if act == "link_league":
            return self.link_league(req, ctx, target=target)
        if act == "delete_title":
            return self.delete_title(req, ctx, target=target)
        if act in ("presets", "list_presets"):
            return self.list_presets(req, ctx, target=target)
        if act == "create_preset":
            return self.create_preset(req, ctx)
        if act == "update_preset":
            return self.update_preset(req, ctx)
        if act == "delete_preset":
            return self.delete_preset(req, ctx)
        if act == "upsert_preset_entry":
            return self.upsert_preset_entry(req, ctx)
        if act == "delete_preset_entry":
            return self.delete_preset_entry(req, ctx)
        if act == "attach_preset":
            return self.attach_preset(req, ctx, target=target)
        if act == "detach_preset":
            return self.detach_preset(req, ctx, target=target)
        if act == "export_preset_pack":
            return self.export_preset_pack(req, ctx)
        if act == "import_preset_pack":
            return self.import_preset_pack(req, ctx, target=target)
        if act == "status":
            return self.status(req, ctx)
        if act == "sources_status":
            return self.sources_status(req, ctx)
        raise PluginError(INVALID_CONFIG, f"Unsupported panel action '{act}'.")

    def on_task(self, task_id: str, config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del secrets
        if task_id == "compact_store":
            return self.compact({"force": False, "config": config}, ctx)
        return {"ok": True, "skipped": True, "task_id": task_id}

    def on_event(self, event: dict[str, Any], config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del secrets
        ev = dict(event or {})
        name = str(ev.get("event") or "").strip().lower()
        payload = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        if name == "media_imported" and bool((config or {}).get("auto_translate_opt_in", False)):
            target = payload.get("target") if isinstance(payload.get("target"), Mapping) else None
            if target is not None:
                return self.bootstrap({"target": dict(target), "config": config}, ctx, target=target)
        return {"ok": True, "skipped": True, "event": name}

    def on_webhook(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del request, ctx
        return {"status": 404, "body": {"error": "Webhooks are not enabled."}}

    # ------------------------------------------------------------------ Context-Aware AI Translation

    def connections(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return enabled AI-only translator connections, models, and indexed external subtitles for target."""
        req = _unwrap_request(request)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, subtitles = self._resolve_host_media(ctx, tgt, req.get("media") if isinstance(req.get("media"), Mapping) else None)
        ai_info = self._list_ai_connections(ctx)
        requested_conn = str(req.get("connection_id") or "").strip()
        models: list[str] = []
        if requested_conn:
            models = self._list_connection_models(ctx, requested_conn)
        elif ai_info["connections"]:
            first_id = str(ai_info["connections"][0].get("id") or "")
            if first_id:
                models = self._list_connection_models(ctx, first_id)
        external_subs = [s for s in subtitles if not s.get("embedded")]
        return {
            "ok": True,
            "available": ai_info["available"],
            "connections": ai_info["connections"],
            "models": models,
            "subtitles": external_subs,
            "media": media,
        }

    def enqueue_translate(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enqueue Context Memory translation as a Bazarr+ background job (host.jobs.v1); sync for dry_run/fallback."""
        req = _unwrap_request(request)
        if bool(req.get("dry_run", False)) or bool(req.get("sync", False)):
            return self.translate_with_context(req, ctx, target=target, config=config)

        target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        if not target_lang:
            raise PluginError(INVALID_CONFIG, "target_lang is required for translation.")

        ai_info = self._list_ai_connections(ctx)
        if not ai_info.get("available"):
            raise PluginError(INVALID_CONFIG, "No AI Subtitle Translator connection is available.")

        host = self._host(ctx)
        can_enqueue = host is not None and hasattr(host, "jobs") and (
            ctx is None or not hasattr(ctx, "has_capability") or ctx.has_capability("host.jobs.v1")
        )
        if not can_enqueue:
            return self.translate_with_context(req, ctx, target=target, config=config)

        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        raw_media = req.get("media") if isinstance(req.get("media"), Mapping) else (
            req.get("media_identity") if isinstance(req.get("media_identity"), Mapping) else None
        )
        media, _ = self._resolve_host_media(ctx, tgt, raw_media)
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
        elif title_key:
            store.ensure_title({"title_key": title_key, "media_type": "movie", "title": title_key})
        else:
            raise PluginError(INVALID_CONFIG, "A media target or title_key is required for translation.")

        source_lang = normalize_lang(req.get("source_lang") or req.get("source_language") or "")
        if not source_lang and isinstance(req.get("subtitle_ref"), Mapping) and req["subtitle_ref"].get("language"):
            source_lang = normalize_lang(str(req["subtitle_ref"]["language"]))
        src_disp = source_lang or "auto"
        display_title = str((media or {}).get("title") or title_key or "Title").strip()
        run_id = uuid.uuid4().hex
        job_req: dict[str, Any] = {
            "op": "translate_job",
            "run_id": run_id,
            "target": dict(tgt) if isinstance(tgt, Mapping) else None,
            "media": dict(media) if media else None,
            "title_key": title_key,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "write": bool(req.get("write", True)),
            "extract_candidates": bool(req.get("extract_candidates", False)),
            "config": dict(config if config is not None else (req.get("config") or {})),
        }
        for opt_key in (
            "subtitle_ref",
            "source_cues",
            "lines",
            "content",
            "content_b64",
            "format",
            "source_sub_sha256",
            "connection_id",
            "model_override",
            "chunk_size",
            "token_budget",
            "context_length",
            "season",
            "episode",
            "hi",
            "forced",
            "use_llm",
        ):
            if req.get(opt_key) is not None:
                job_req[opt_key] = req[opt_key]

        job_name = f"Context Memory: Translate {display_title[:48]} ({src_disp}->{target_lang})"
        try:
            queued = host.jobs.enqueue_sync(
                target_op="run",
                request=job_req,
                job_name=job_name,
                timeout=10.0,
            )
            job_id = queued.get("job_id") if isinstance(queued, Mapping) else None
            if job_id is not None:
                store.save_job_result(
                    run_id,
                    job_id=int(job_id),
                    title_key=title_key,
                    status="queued",
                    summary={"ok": True, "queued": True, "title_key": title_key, "display_title": display_title},
                )
                return {
                    "ok": True,
                    "queued": True,
                    "job_id": int(job_id),
                    "run_id": run_id,
                    "title_key": title_key,
                    "job_name": job_name,
                }
        except Exception as exc:
            logger.warning(
                "host.jobs.v1 enqueue failed for translate_start (%s); falling back to synchronous execution: %s",
                title_key,
                exc,
            )
        return self.translate_with_context(req, ctx, target=target, config=config)

    def translate_job(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Background job handler for host.jobs.v1 Context Memory translation with live chunk progress."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        run_id = str(req.get("run_id") or "").strip()
        title_key = str(req.get("title_key") or "").strip()
        if run_id:
            store.save_job_result(run_id, title_key=title_key, status="running", summary={"ok": True, "running": True})
        try:
            res = self.translate_with_context(req, ctx, target=target, config=config)
            compact_summary = {
                "ok": bool(res.get("ok", True)),
                "title_key": str(res.get("title_key") or title_key),
                "source_lang": str(res.get("source_lang") or ""),
                "target_lang": str(res.get("target_lang") or ""),
                "cue_count": int(res.get("cue_count") or 0),
                "written": bool(res.get("written", False)),
                "write_result": res.get("write_result"),
                "model": str(res.get("model") or ""),
                "connection_id": str(res.get("connection_id") or ""),
                "context_pack_stats": res.get("context_pack_stats") or {},
                "extraction": res.get("extraction"),
            }
            if run_id:
                store.save_job_result(
                    run_id,
                    title_key=compact_summary["title_key"],
                    status="completed",
                    summary=compact_summary,
                )
            return res
        except Exception as exc:
            is_cancelled = "cancel" in type(exc).__name__.lower()
            if is_cancelled:
                cancel_res = {
                    "ok": False,
                    "cancelled": True,
                    "error": str(exc) or "cancelled",
                    "title_key": title_key,
                    "cue_count": 0,
                    "written": False,
                }
                if run_id:
                    store.save_job_result(run_id, title_key=title_key, status="cancelled", summary=cancel_res)
                raise
            err_res = {
                "ok": False,
                "error": str(exc) or type(exc).__name__,
                "title_key": title_key,
                "cue_count": 0,
                "written": False,
            }
            if run_id:
                store.save_job_result(run_id, title_key=title_key, status="failed", summary=err_res)
            raise

    def translate_with_context(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Translate a subtitle using host.ai_transform.v1 with verified Context Memory injected."""
        req = _unwrap_request(request)
        cfg = self._normalize_config(config if config is not None else req.get("config"))
        store = self._get_store(ctx)
        host = self._host(ctx)

        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, subtitles = self._resolve_host_media(ctx, tgt, req.get("media") if isinstance(req.get("media"), Mapping) else None)
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, drift = store.ensure_title(media)
        elif title_key:
            store.ensure_title({"title_key": title_key, "media_type": "movie", "title": title_key})
            drift = {"detected": False}
        else:
            raise PluginError(INVALID_CONFIG, "A media target or title_key is required for translation.")

        target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        if not target_lang:
            raise PluginError(INVALID_CONFIG, "target_lang is required for translation.")
        raw_src_lang = str(req.get("source_lang") or req.get("source_language") or "").strip()
        source_lang = "" if raw_src_lang.lower() == "auto" else normalize_lang(raw_src_lang)

        # 1. Load source subtitle cues (from inline content, inline cues, or host.subtitles.v1).
        parsed = None
        inline_cues = req.get("source_cues") or req.get("lines")
        raw_content = req.get("content")
        raw_b64 = req.get("content_b64")
        sub_fmt = str(req.get("format") or "srt").lstrip(".").lower()
        source_sha = str(req.get("source_sub_sha256") or "")
        selected_sub_ref: Mapping[str, Any] | None = (
            req["subtitle_ref"] if isinstance(req.get("subtitle_ref"), Mapping) else None
        )
        read_res: Mapping[str, Any] | None = None

        if isinstance(raw_b64, str) and raw_b64:
            parsed = parse_subtitle(base64.b64decode(raw_b64), sub_fmt)
        elif isinstance(raw_content, str) and raw_content.strip():
            parsed = parse_subtitle(raw_content.encode("utf-8"), sub_fmt)
        elif isinstance(inline_cues, list) and inline_cues:
            source_cues = [str(c) for c in inline_cues]
        else:
            if host is None or not isinstance(tgt, Mapping):
                raise PluginError(NOT_FOUND, "No source subtitle or host target available.")
            sub_ref = selected_sub_ref
            if not isinstance(sub_ref, Mapping):
                external_subs = [s for s in subtitles if not s.get("embedded")]
                if source_lang:
                    matching = [s for s in external_subs if normalize_lang(s.get("language") or "") == source_lang]
                    if matching:
                        sub_ref = matching[0]
                if sub_ref is None and external_subs:
                    sub_ref = external_subs[0]
            if not isinstance(sub_ref, Mapping):
                raise PluginError(NOT_FOUND, "No external source subtitle found on this media item.")
            selected_sub_ref = sub_ref
            if not source_lang and sub_ref.get("language"):
                source_lang = normalize_lang(str(sub_ref["language"]))
            raw_read_res = host.subtitles.read_sync(_host_target(tgt) or tgt, sub_ref, timeout=20.0)
            read_res = raw_read_res if isinstance(raw_read_res, Mapping) else None
            if not source_lang and read_res is not None and read_res.get("language"):
                source_lang = normalize_lang(str(read_res["language"]))
            raw_bytes, sub_fmt = subtitle_bytes_from_host_result(raw_read_res)
            parsed = parse_subtitle(raw_bytes, sub_fmt)

        if parsed is not None:
            source_cues = parsed.cues
            source_sha = source_sha or parsed.sha256
        if not source_cues:
            raise PluginError(NOT_FOUND, "Source subtitle contains no dialogue cues.")

        # 2. Build deterministic sanitized context pack (Layers 1 + 2 + optional v2 hybrid RRF).
        embed_fn = self._make_embed_fn(ctx, cfg)
        token_budget = req.get("token_budget") or cfg.get("default_token_budget")
        context_length = req.get("context_length")
        raw_season = req.get("season") if req.get("season") is not None else media.get("season")
        raw_episode = req.get("episode") if req.get("episode") is not None else media.get("episode")
        season = parse_season_int(raw_season) or None
        episode = int(raw_episode) if raw_episode is not None and str(raw_episode).strip().isdigit() else None

        pack_result = build_context_pack(
            store,
            title_key,
            target_lang,
            source_cues,
            source_lang=source_lang,
            season=season,
            episode=episode,
            token_budget=resolve_token_budget(requested_budget=token_budget, context_length=context_length),
            context_length=context_length,
            embed_fn=embed_fn,
        )
        context_pack = pack_result.get("context_pack") or {}
        system_prompt = render_translation_system_prompt(
            context_pack,
            source_lang=source_lang,
            target_lang=target_lang,
            title=str(media.get("title") or ""),
            media_type=str(media.get("media_type") or ""),
            source_kind=str(media.get("source_kind") or ""),
        )

        pack_stats = {
            "estimated_tokens": int(pack_result.get("estimated_tokens") or 0),
            "token_budget": int(pack_result.get("token_budget") or 550),
            "retrieval": pack_result.get("retrieval") or {},
        }

        # Dry-run preview returns context pack + rendered prompt without calling LLM or writing disk.
        if bool(req.get("dry_run", False)):
            return {
                "ok": True,
                "dry_run": True,
                "title_key": title_key,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "cue_count": len(source_cues),
                "context_pack": context_pack,
                "stats": pack_stats,
                "system_prompt_preview": system_prompt,
                "drift": drift if drift.get("detected") else None,
            }

        # 3. Call frozen host.ai_transform.v1 (strictly AI translator backends; google_translate/lingarr impossible).
        if host is None:
            raise PluginError(INVALID_CONFIG, "Host AI transform capability is not available.")

        connection_id = req.get("connection_id") or cfg.get("default_connection_id") or None
        model_override = req.get("model_override") or cfg.get("default_model_override") or None
        chunk_size = max(10, min(int(req.get("chunk_size") or cfg.get("translation_chunk_size") or 40), 120))

        total_cues = len(source_cues)
        media_ctx = {"title": str(media.get("title") or ""), "media_type": str(media.get("media_type") or "")}
        self._emit_progress(ctx, 0, total_cues, f"Translating {total_cues} cues into {target_lang}...")
        ai_res = host.ai_transform.transform_lines_sync(
            source_cues,
            system_prompt,
            language=target_lang,
            task_tag="context_memory_translate",
            connection_id=connection_id,
            model_override=model_override,
            chunk_size=chunk_size,
            overlap_context=2,
            media=media_ctx,
            timeout=1800.0,
        )
        if not isinstance(ai_res, Mapping):
            raise PluginError(
                DECLINED,
                "AI translator returned an invalid response payload.",
                reason="validation_failed",
            )
        partial_error = str(ai_res.get("partial_error") or "").strip()
        if partial_error:
            raise PluginError(
                DECLINED,
                f"AI translator returned incomplete translation: {partial_error}",
                reason="validation_failed",
            )
        raw_lines = ai_res.get("lines")
        used_model = str(ai_res.get("model") or model_override or "")
        used_conn = str(ai_res.get("connection_id") or connection_id or "")
        if not isinstance(raw_lines, list) or len(raw_lines) != total_cues:
            got_desc = len(raw_lines) if isinstance(raw_lines, list) else "invalid"
            raise PluginError(
                DECLINED,
                f"AI translator returned {got_desc} lines for {total_cues} source cues.",
                reason="validation_failed",
            )
        translated_cues: list[str] = []
        empty_cue_indices: list[int] = []
        for cue_idx, (src_cue, raw_line) in enumerate(zip(source_cues, raw_lines), start=1):
            if not isinstance(raw_line, str):
                raise PluginError(
                    DECLINED,
                    f"AI translator returned non-text output for cue {cue_idx}.",
                    reason="validation_failed",
                )
            if str(src_cue).strip() and not raw_line.strip():
                empty_cue_indices.append(cue_idx)
            translated_cues.append(raw_line)
        if empty_cue_indices:
            raise PluginError(
                DECLINED,
                (
                    f"AI translator returned empty text for {len(empty_cue_indices)} of {total_cues} "
                    f"source cues (first empty cue: #{empty_cue_indices[0]})."
                ),
                reason="validation_failed",
            )
        self._emit_progress(ctx, total_cues, total_cues, f"Translated {total_cues}/{total_cues} cues.")

        # 4. Reassemble subtitle and write atomically via host.subtitles.v1 when requested.
        written_info: dict[str, Any] | None = None
        output_text = serialize_subtitle(parsed, translated_cues) if parsed is not None else "\n".join(translated_cues)
        should_write = bool(req.get("write", True)) and isinstance(tgt, Mapping) and parsed is not None
        out_b64: str | None = None
        if parsed is not None and (should_write or bool(req.get("return_content", False)) or not should_write):
            out_b64 = base64.b64encode(output_text.encode("utf-8")).decode("ascii")
        if should_write and out_b64 is not None:
            def _resolve_flag(key: str) -> bool:
                if key in req and req.get(key) is not None:
                    return bool(req.get(key))
                if read_res is not None and key in read_res and read_res.get(key) is not None:
                    return bool(read_res.get(key))
                if selected_sub_ref is not None and key in selected_sub_ref and selected_sub_ref.get(key) is not None:
                    return bool(selected_sub_ref.get(key))
                return False

            written_info = dict(
                host.subtitles.write_sync(
                    _host_target(tgt) or tgt,
                    content_b64=out_b64,
                    language=target_lang,
                    hi=_resolve_flag("hi"),
                    forced=_resolve_flag("forced"),
                    format=parsed.fmt,
                    create_backup=True,
                    history_note="Translated with Per-Title Context Memory",
                    timeout=30.0,
                )
            )

        # 5. Optional post-translation candidate extraction and deterministic cross-episode memory loop
        #    (ALWAYS quarantined in Review Inbox; NEVER auto-promotes AI-translated terms).
        extraction_result: dict[str, Any] | None = None
        if bool(req.get("extract_candidates", False)):
            extraction_result = self.extract_candidates(
                {
                    "title_key": title_key,
                    "media": media,
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "source_cues": source_cues,
                    "translated_cues": translated_cues,
                    "season": season or 0,
                    "episode": episode or 0,
                    "source_sub_sha256": source_sha,
                    "model_id": used_model,
                    "use_llm": bool(cfg.get("enable_llm_extraction", False) or req.get("use_llm", False)),
                    "connection_id": connection_id,
                    "model_override": model_override,
                    "config": cfg,
                },
                ctx,
            )

        cross_episode_harvested = {"entities": 0, "glossary": 0}
        media_type_norm = str(media.get("media_type") or "").strip().lower()
        source_kind_norm = str(media.get("source_kind") or "").strip().lower()
        is_sports_media = (
            media_type_norm in ("sports", "sports_event")
            or source_kind_norm in ("league", "sports_event")
            or title_key.startswith("sports:")
        )
        is_movie_media = media_type_norm == "movie" or title_key.startswith("movie:")
        is_episodic_tv = (not is_sports_media) and (not is_movie_media) and bool(episode)
        if bool(req.get("harvest_cross_episode", cfg.get("enable_cross_episode_harvest", True))) and is_episodic_tv:
            ep_season = int(season or 0)
            ep_number = int(episode or 0)
            ep_tag = f"S{ep_season:02d}E{ep_number:02d}"
            if source_sha and (ep_season or ep_number):
                store.mark_episode_candidates_stale(title_key, ep_season, ep_number, source_sha)
            cur_ent = store.get_title_entries(title_key)
            known_entity_tokens: set[str] = set()
            known_entity_full: set[str] = set()
            for ent in cur_ent.get("entities") or []:
                if (ent.get("provenance") or {}).get("source_kind") == "cross_episode":
                    continue
                ename = str(ent.get("name") or "").strip().lower()
                if not ename:
                    continue
                known_entity_full.add(ename)
                for tok in ename.split():
                    if len(tok) >= 3:
                        known_entity_tokens.add(tok)

            ep_entities = harvest_single_episode_entities(
                source_cues,
                season=ep_season,
                episode=ep_number,
                source_sub_sha256=source_sha,
            )
            for item in ep_entities:
                cname_l = str(item["canonical_name"]).strip().lower()
                if cname_l in known_entity_full or (" " not in cname_l and cname_l in known_entity_tokens):
                    continue
                eid = store.upsert_entity(
                    title_key,
                    item["canonical_name"],
                    entity_type=item["entity_type"],
                    prominence=float(item["mentions"]),
                    trust_tier="candidate",
                    origin="cross_episode",
                    source_kind="cross_episode",
                    distinct_episodes=item["distinct_episodes"],
                    aliases=item["aliases"],
                    source_sub_sha256=source_sha,
                    season=ep_season,
                    episode=ep_number,
                    scope_season=0,
                )
                if eid is not None:
                    cross_episode_harvested["entities"] += 1

            if target_lang and normalize_lang(target_lang) != normalize_lang(source_lang):
                known_names = [item["canonical_name"] for item in ep_entities]
                known_names.extend(e["name"] for e in (cur_ent.get("entities") or [])[:60])
                existing_active_gl = {
                    str(g.get("source_term") or "").strip().lower()
                    for g in (cur_ent.get("glossary") or [])
                    if normalize_lang(str(g.get("target_lang") or "")) == normalize_lang(target_lang)
                    and g.get("trust_tier") != "candidate"
                }
                ai_gl_hits = harvest_human_sub_glossary(
                    list(dict.fromkeys(known_names)),
                    source_cues,
                    translated_cues,
                    source_lang,
                    target_lang,
                    min_pair_hits=2,
                )
                for g in ai_gl_hits:
                    src_l = g["source_term"].strip().lower()
                    tgt_l = str(g.get("target_term") or "").strip().lower()
                    if src_l in existing_active_gl:
                        continue
                    # Skip redundant identity rules (e.g. Bancroft -> Bancroft) for names already covered by known cast/entities,
                    # while preserving divergent translations (e.g. Kovacs -> Kovács) as drift alerts.
                    is_identity = bool(g.get("dnt")) or (tgt_l != "" and tgt_l == src_l)
                    if is_identity and (src_l in known_entity_full or (" " not in src_l and src_l in known_entity_tokens)):
                        continue
                    gid = store.upsert_glossary_rule(
                        title_key,
                        g["source_term"],
                        g["target_lang"],
                        target_term=g["target_term"],
                        source_lang=g["source_lang"],
                        dnt=g["dnt"],
                        note=f"Cross-episode candidate ({ep_tag})",
                        trust_tier="candidate",
                        origin="ai_translated",
                        source_kind="cross_episode",
                        model_id=used_model,
                        source_sub_sha256=source_sha,
                        season=ep_season,
                        episode=ep_number,
                        scope_season=0,
                    )
                    if gid is not None:
                        cross_episode_harvested["glossary"] += 1

        out_payload: dict[str, Any] = {
            "ok": True,
            "title_key": title_key,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "cue_count": len(translated_cues),
            "written": bool(written_info is not None),
            "write_result": written_info,
            "model": used_model,
            "connection_id": used_conn,
            "context_pack_stats": pack_stats,
            "context_pack": context_pack,
            "translated_cues": translated_cues if not should_write else translated_cues[:20],
            "extraction": extraction_result,
            "cross_episode_harvested": cross_episode_harvested,
        }
        if parsed is not None and (bool(req.get("return_content", False)) or not should_write) and out_b64 is not None:
            out_payload["content_b64"] = out_b64
            out_payload["format"] = parsed.fmt
        return out_payload

    # ------------------------------------------------------------------ Core memory operations

    def status(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del request
        store = self._get_store(ctx)
        stats = store.global_stats()
        sources = self._probe_sources_status(ctx)
        ai_info = self._list_ai_connections(ctx)
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": PLUGIN_VERSION,
            "titles": stats["titles"],
            "entities": stats["entities"],
            "glossary": stats["glossary"],
            "fact_cards": stats["fact_cards"],
            "fact_vectors": stats["fact_vectors"],
            "storage": stats["storage"],
            "sources_available": sources["available"],
            "sources_plugin_id": sources["plugin_id"],
            "sources_enabled": sources["sources_enabled"],
            "tmdb_configured": sources["tmdb_configured"],
            "embed_configured": sources["embed_configured"],
            "ai_available": ai_info["available"],
            "ai_connections": len(ai_info["connections"]),
        }

    def sources_status(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del request
        sources = self._probe_sources_status(ctx)
        return {"ok": True, **sources}

    def query(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip()
        if not title_key:
            title_key = canonical_title_key(media)
        if media:
            title_key, drift = store.ensure_title(media)
        else:
            drift = {"detected": False}

        config = req.get("config") or {}
        embed_fn = self._make_embed_fn(ctx, config)
        token_budget = req.get("token_budget") or config.get("default_token_budget")
        context_length = req.get("context_length")

        season_arg = req.get("season")
        if season_arg is None:
            season_arg = media.get("season") if media.get("season") is not None else media.get("season_number")
        episode_arg = req.get("episode")
        if episode_arg is None:
            episode_arg = media.get("episode") if media.get("episode") is not None else media.get("episode_number")

        result = build_context_pack(
            store,
            title_key,
            str(req.get("target_lang") or req.get("target_language") or ""),
            list(req.get("cues") or req.get("cue_sample") or req.get("lines") or []),
            source_lang=str(req.get("source_lang") or req.get("source_language") or ""),
            season=parse_season_int(season_arg) or None,
            episode=int(episode_arg) if episode_arg is not None and str(episode_arg).strip().isdigit() else None,
            token_budget=token_budget,
            context_length=context_length,
            embed_fn=embed_fn,
        )
        if drift.get("detected"):
            result["drift"] = drift
        return result

    def preview(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dry-run context_pack resolution with token budget and warnings (no LLM calls)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, subtitles = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        if media:
            title_key, _ = store.ensure_title(media)

        cues = list(req.get("cues") or req.get("cue_sample") or req.get("lines") or [])
        source_lang = str(req.get("source_lang") or req.get("source_language") or "")

        # Optionally sample cues from an indexed subtitle on the target if caller passed none.
        host = self._host(ctx)
        if not cues and host is not None and isinstance(tgt, Mapping):
            sub_ref = req.get("subtitle_ref")
            if not isinstance(sub_ref, Mapping):
                ext_subs = [s for s in subtitles if not s.get("embedded")]
                if ext_subs:
                    sub_ref = ext_subs[0]
            if isinstance(sub_ref, Mapping):
                try:
                    read_res = host.subtitles.read_sync(_host_target(tgt) or tgt, sub_ref, timeout=15.0)
                    raw_bytes, fmt = subtitle_bytes_from_host_result(read_res)
                    parsed = parse_subtitle(raw_bytes, fmt)
                    cues = parsed.cues
                    if not source_lang and sub_ref.get("language"):
                        source_lang = str(sub_ref["language"])
                except Exception as exc:
                    logger.warning(
                        "Failed to read subtitle cue sample for query (%s): %s",
                        title_key,
                        exc,
                    )

        config = req.get("config") or {}
        token_budget = req.get("token_budget") or config.get("default_token_budget")
        context_length = req.get("context_length")
        return build_context_pack(
            store,
            title_key,
            str(req.get("target_lang") or req.get("target_language") or ""),
            cues,
            source_lang=source_lang,
            season=req.get("season") if req.get("season") is not None else media.get("season"),
            episode=req.get("episode") if req.get("episode") is not None else media.get("episode"),
            token_budget=resolve_token_budget(requested_budget=token_budget, context_length=context_length),
            context_length=context_length,
            embed_fn=self._make_embed_fn(ctx, config),
        )

    def query_batch(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """v2 Tier B per-batch user-message lore recall (never mutates system prompts)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        config = req.get("config") or {}
        return query_batch_notes(
            store,
            title_key,
            dict(req.get("batches") or {}),
            season=req.get("season") if req.get("season") is not None else media.get("season"),
            episode=req.get("episode") if req.get("episode") is not None else media.get("episode"),
            static_notes=list(req.get("static_notes") or []),
            embed_fn=self._make_embed_fn(ctx, config),
        )

    def _ingest_tmdb_payload(
        self,
        store: ContextMemoryStore,
        title_key: str,
        media: Mapping[str, Any],
        tmdb_raw: dict[str, Any],
        *,
        source_lang: str,
        target_lang: str,
        max_season: int | None,
    ) -> dict[str, int]:
        added = {"entities": 0, "glossary": 0, "fact_cards": 0}
        tmdb = parse_raw_tmdb_response(
            tmdb_raw,
            media_type=str(media.get("media_type") or media.get("type") or "movie"),
            max_season=max_season,
        )
        for item in tmdb.get("entities") or tmdb.get("cast") or []:
            if not isinstance(item, dict):
                continue
            eid = store.upsert_entity(
                title_key,
                str(item.get("name") or item.get("canonical_name") or ""),
                entity_type=str(item.get("entity_type") or "person"),
                gender=str(item.get("gender") or ""),
                role=str(item.get("role") or ""),
                short_desc=str(item.get("short_desc") or ""),
                prominence=float(item.get("prominence") or item.get("episode_count") or 1.0),
                trust_tier="metadata",
                origin="metadata",
                source_kind="tmdb",
                license_info="TMDB API",
                aliases=item.get("aliases"),
            )
            if eid is not None:
                added["entities"] += 1

        for ep_item in tmdb.get("episodes") or []:
            if not isinstance(ep_item, dict):
                continue
            ep_overview = clean_text(ep_item.get("overview") or "", max_chars=MAX_EPISODE_BLURB_CHARS)
            if ep_overview:
                s_num = int(ep_item.get("season") or 0)
                e_num = int(ep_item.get("episode") or 0)
                ep_title = clean_text(ep_item.get("title") or "", max_chars=60)
                prefix = f"S{s_num:02d}E{e_num:02d} {ep_title}: " if ep_title else f"S{s_num:02d}E{e_num:02d}: "
                fid = store.upsert_fact_card(
                    title_key,
                    clean_text(f"{prefix}{ep_overview}", max_chars=180),
                    category="episode",
                    season_from=s_num,
                    episode_from=e_num,
                    trust_tier="metadata",
                    origin="metadata",
                    source_kind="tmdb",
                    license_info="TMDB API",
                )
                if fid is not None:
                    added["fact_cards"] += 1

        if target_lang and tmdb.get("localized_title") and media.get("title"):
            loc_title = str(tmdb["localized_title"])
            src_title = str(media["title"])
            if loc_title.strip() and loc_title.strip().lower() != src_title.strip().lower():
                gid = store.upsert_glossary_rule(
                    title_key,
                    src_title,
                    target_lang,
                    target_term=loc_title,
                    source_lang=source_lang,
                    trust_tier="metadata",
                    origin="metadata",
                    source_kind="tmdb",
                    license_info="TMDB API",
                    note="Localized title",
                )
                if gid is not None:
                    added["glossary"] += 1
        return added

    def bootstrap(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bootstrap a title from local metadata, host.subtitles.v1 Season Pre-Scan, reference subs, and optional TMDB."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, subtitles = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key, drift = store.ensure_title(media)
        warnings: list[str] = []
        if drift.get("detected"):
            warnings.append(f"External ID drift detected: {drift.get('reason')}")

        added = {"entities": 0, "glossary": 0, "fact_cards": 0, "candidates": 0}
        target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        source_lang = normalize_lang(
            req.get("source_lang") or media.get("original_language") or media.get("original_lang") or ""
        )
        max_season = req.get("season") if req.get("season") is not None else media.get("season")
        max_season_int = int(max_season) if isinstance(max_season, int) else None

        # 1. Optional TMDB credits (inline caller bundle or via optional context_sources plugin).
        tmdb_fetched = False
        tmdb_raw = req.get("tmdb") or req.get("tmdb_bundle")
        if isinstance(tmdb_raw, dict) and tmdb_raw:
            counts = self._ingest_tmdb_payload(
                store, title_key, media, tmdb_raw,
                source_lang=source_lang, target_lang=target_lang, max_season=max_season_int,
            )
            for k, v in counts.items():
                added[k] += v
            tmdb_fetched = True
        elif req.get("include_tmdb", False):
            host = self._host(ctx)
            pid = self._discover_sources_plugin_id(ctx)
            if host is not None and pid:
                try:
                    res = host.plugins.call_sync(
                        pid,
                        "run",
                        {
                            "op": "fetch",
                            "media": media,
                            "target_lang": target_lang or "en",
                            "options": {"sources": ["tmdb"], "source_lang": source_lang},
                        },
                        timeout=25.0,
                    )
                    if isinstance(res, dict) and isinstance(res.get("tmdb"), dict):
                        tm = res["tmdb"]
                        tmdb_envelope = {
                            "details": tm.get("raw_payload") or {},
                            "localized_details": tm.get("localized_payload"),
                        }
                        counts = self._ingest_tmdb_payload(
                            store, title_key, media, tmdb_envelope,
                            source_lang=source_lang, target_lang=target_lang, max_season=max_season_int,
                        )
                        for k, v in counts.items():
                            added[k] += v
                        tmdb_fetched = True
                    else:
                        warnings.append("tmdb_metadata_unavailable")
                except Exception:
                    warnings.append("tmdb_metadata_unavailable")
            else:
                warnings.append("tmdb_metadata_unavailable")

        # 2. Season Pre-Scan deterministic cue entity mining across local source subtitles.
        prescan_episodes = list(req.get("prescan_episodes") or [])
        if not prescan_episodes and isinstance(req.get("source_subtitles"), list):
            for raw_sub in req["source_subtitles"]:
                if not isinstance(raw_sub, dict):
                    continue
                cues = raw_sub.get("cues") or raw_sub.get("lines") or []
                if not cues:
                    continue
                prescan_episodes.append({
                    "season": int(raw_sub.get("season") or 0),
                    "episode": int(raw_sub.get("episode") or 0),
                    "source_sub_sha256": str(raw_sub.get("source_sub_sha256") or raw_sub.get("sha256") or ""),
                    "source_lang": str(raw_sub.get("source_lang") or raw_sub.get("language") or raw_sub.get("lang") or source_lang),
                    "cues": list(cues),
                })

        # Auto-read indexed external subtitle from host.subtitles.v1 when caller did not pass cues.
        host = self._host(ctx)
        if not prescan_episodes and host is not None and isinstance(tgt, Mapping):
            ext_subs = [s for s in subtitles if not s.get("embedded")]
            if ext_subs:
                chosen = ext_subs[0]
                if source_lang:
                    for s in ext_subs:
                        if normalize_lang(s.get("language") or "") == source_lang:
                            chosen = s
                            break
                try:
                    read_res = host.subtitles.read_sync(_host_target(tgt) or tgt, chosen, timeout=15.0)
                    raw_bytes, fmt = subtitle_bytes_from_host_result(read_res)
                    parsed = parse_subtitle(raw_bytes, fmt)
                    if parsed.cues:
                        prescan_episodes.append({
                            "season": int(media.get("season") or 0),
                            "episode": int(media.get("episode") or 0),
                            "source_sub_sha256": parsed.sha256,
                            "source_lang": normalize_lang(str(chosen.get("language") or source_lang)),
                            "cues": parsed.cues,
                        })
                except Exception:
                    warnings.append("host_subtitle_read_unavailable")
            else:
                # Series container (Sonarr series or Local Source show group): enumerate child episodes via host.media.v1 list_items!
                tgt_mtype = str(tgt.get("media_type") or media.get("media_type") or "").strip().lower()
                tgt_skind = str(media.get("source_kind") or "").strip().lower()
                is_series_container = tgt_mtype == "series" or (
                    tgt_mtype == "source" and str(tgt.get("entity") or media.get("entity") or "").lower() == "group" and tgt_skind in ("show", "")
                )
                if is_series_container and ctx is not None and hasattr(ctx, "host_call_sync"):
                    filter_season = parse_season_int(req.get("season"))
                    list_mtype = "episode" if tgt_mtype == "series" else "source"
                    raw_list_payload: dict[str, Any] = {
                        "op": "list_items",
                        "media_types": [list_mtype],
                        "limit": 200,
                    }
                    if tgt_mtype == "series":
                        raw_list_payload["series_id"] = tgt.get("id")
                    else:
                        raw_list_payload["source_group_id"] = tgt.get("id")
                    if tgt.get("arr_instance_id") is not None:
                        raw_list_payload["arr_instance_id"] = tgt.get("arr_instance_id")
                    if filter_season > 0:
                        raw_list_payload["season_number"] = filter_season
                    try:
                        try:
                            listed = ctx.host_call_sync("host.media.v1", raw_list_payload, timeout=15.0)
                        except Exception:
                            # Fallback for older hosts/LoopbackHost that only accept canonical list_items_sync args.
                            listed = host.media.list_items_sync(media_types=[list_mtype], limit=200, timeout=15.0)
                        items = (listed.get("items") if isinstance(listed, Mapping) else None) or []
                        scanned_count = 0
                        for ep_item in items:
                            if not isinstance(ep_item, Mapping):
                                continue
                            # Guard filter in case older host ignored series_id/source_group_id/arr_instance_id filter params.
                            if tgt_mtype == "series" and ep_item.get("series_id") is not None and str(ep_item["series_id"]) != str(tgt.get("id")):
                                continue
                            if tgt_mtype == "source" and ep_item.get("source_group_id") is not None and str(ep_item["source_group_id"]) != str(tgt.get("id")):
                                continue
                            raw_ep_target = ep_item.get("target") if isinstance(ep_item.get("target"), Mapping) else {}
                            ep_id = raw_ep_target.get("id") if raw_ep_target.get("id") is not None else ep_item.get("id")
                            if ep_id is None:
                                continue
                            ep_arr_id = raw_ep_target.get("arr_instance_id")
                            if ep_arr_id is None:
                                ep_arr_id = ep_item.get("arr_instance_id")
                            if tgt.get("arr_instance_id") is not None and ep_arr_id is not None and str(ep_arr_id) != str(tgt.get("arr_instance_id")):
                                continue
                            ep_season = parse_season_int(ep_item.get("season_number") or ep_item.get("season"))
                            if filter_season > 0 and ep_season and ep_season != filter_season:
                                continue
                            ep_subs = [s for s in (ep_item.get("subtitles") or []) if isinstance(s, Mapping) and not s.get("embedded")]
                            if not ep_subs:
                                continue
                            chosen_ep_sub = ep_subs[0]
                            if source_lang:
                                for s in ep_subs:
                                    if normalize_lang(s.get("language") or "") == source_lang:
                                        chosen_ep_sub = s
                                        break
                            ep_target: dict[str, Any] = {
                                "media_type": str(raw_ep_target.get("media_type") or list_mtype),
                                "id": ep_id,
                            }
                            if ep_arr_id is not None:
                                ep_target["arr_instance_id"] = ep_arr_id
                            elif tgt.get("arr_instance_id") is not None:
                                ep_target["arr_instance_id"] = tgt["arr_instance_id"]
                            try:
                                read_res = host.subtitles.read_sync(ep_target, chosen_ep_sub, timeout=15.0)
                                raw_bytes, fmt = subtitle_bytes_from_host_result(read_res)
                                parsed = parse_subtitle(raw_bytes, fmt)
                                if parsed.cues:
                                    ep_src_lang = normalize_lang(str(chosen_ep_sub.get("language") or source_lang))
                                    ep_entry: dict[str, Any] = {
                                        "season": ep_season,
                                        "episode": int(ep_item.get("episode_number") or 0),
                                        "source_sub_sha256": parsed.sha256,
                                        "source_lang": ep_src_lang,
                                        "cues": parsed.cues,
                                    }
                                    if target_lang and normalize_lang(target_lang) != ep_src_lang:
                                        tgt_sub = next(
                                            (
                                                s for s in ep_subs
                                                if s is not chosen_ep_sub
                                                and normalize_lang(str(s.get("language") or "")) == normalize_lang(target_lang)
                                            ),
                                            None,
                                        )
                                        if tgt_sub is not None:
                                            try:
                                                t_res = host.subtitles.read_sync(ep_target, tgt_sub, timeout=15.0)
                                                t_bytes, t_fmt = subtitle_bytes_from_host_result(t_res)
                                                t_parsed = parse_subtitle(t_bytes, t_fmt)
                                                if t_parsed.cues:
                                                    a_src, a_tgt = align_cues_by_timestamp(
                                                        extract_cue_spans(parsed),
                                                        extract_cue_spans(t_parsed),
                                                    )
                                                    if a_src and a_tgt:
                                                        ep_entry["aligned_source_cues"] = a_src
                                                        ep_entry["target_cues"] = a_tgt
                                            except Exception as exc:
                                                logger.debug(
                                                    "Failed to read aligned target subtitle during prescan (%s): %s",
                                                    title_key,
                                                    exc,
                                                )
                                    prescan_episodes.append(ep_entry)
                                    scanned_count += 1
                                    if scanned_count >= 24:
                                        break
                            except Exception as exc:
                                logger.debug(
                                    "Skipping episode during prescan (%s) after read/parse error: %s",
                                    title_key,
                                    exc,
                                )
                                continue
                    except Exception:
                        warnings.append("host_episode_list_unavailable")

        if prescan_episodes:
            for ep in prescan_episodes:
                sha = str(ep.get("source_sub_sha256") or "")
                s_num = int(ep.get("season") or 0)
                e_num = int(ep.get("episode") or 0)
                if sha and (s_num or e_num):
                    store.mark_episode_candidates_stale(title_key, s_num, e_num, sha)
            mined = mine_season_prescan_entities(prescan_episodes)
            for item in mined:
                eid = store.upsert_entity(
                    title_key,
                    item["canonical_name"],
                    entity_type=item["entity_type"],
                    prominence=float(item["mentions"]),
                    trust_tier=item["trust_tier"],
                    origin="prescan",
                    source_kind="season_prescan",
                    distinct_episodes=item["distinct_episodes"],
                    aliases=item["aliases"],
                    source_sub_sha256=(item["source_sub_shas"][0] if item["source_sub_shas"] else ""),
                )
                if eid is not None:
                    if item["trust_tier"] == "candidate":
                        added["candidates"] += 1
                    else:
                        added["entities"] += 1

            # Cross-episode bilingual glossary loop: recurring term pairs across >= 2 episodes land in Review Inbox.
            paired_eps = [
                {
                    "season": ep.get("season") or 0,
                    "episode": ep.get("episode") or 0,
                    "source_sub_sha256": ep.get("source_sub_sha256") or "",
                    "source_cues": ep.get("aligned_source_cues") or ep.get("cues") or [],
                    "target_cues": ep.get("target_cues") or [],
                }
                for ep in prescan_episodes
                if ep.get("target_cues")
            ]
            if len(paired_eps) >= 2 and target_lang:
                cur_ent = store.get_title_entries(title_key)
                known_terms = [e["name"] for e in (cur_ent.get("entities") or [])[:80]]
                ep_src_lang = str(prescan_episodes[0].get("source_lang") or source_lang)
                ce_glossary = harvest_cross_episode_glossary(
                    paired_eps,
                    ep_src_lang,
                    target_lang,
                    known_terms=known_terms,
                    min_episodes=2,
                    origin="cross_episode",
                )
                for cg in ce_glossary:
                    contrib = list(cg.get("contributing_episodes") or []) or [
                        {"season": 0, "episode": 0, "source_sub_sha256": ""}
                    ]
                    gid = None
                    for ep_meta in contrib:
                        gid = store.upsert_glossary_rule(
                            title_key,
                            cg["source_term"],
                            cg["target_lang"],
                            target_term=cg["target_term"],
                            source_lang=cg["source_lang"],
                            dnt=cg["dnt"],
                            note=cg["note"],
                            trust_tier="candidate",
                            origin="cross_episode",
                            source_kind="cross_episode",
                            source_sub_sha256=str(ep_meta.get("source_sub_sha256") or ""),
                            season=int(ep_meta.get("season") or 0),
                            episode=int(ep_meta.get("episode") or 0),
                            scope_season=0,
                        )
                    if gid is not None:
                        added["candidates"] += 1

        # 3. Trusted non-AI human reference subtitle glossary harvesting.
        reference_subs = list(req.get("reference_subs") or [])
        if reference_subs:
            current = store.get_title_entries(title_key)
            known_names = [
                e["name"]
                for e in current["entities"]
                if e["trust_tier"] in ("pinned", "metadata", "human_sub", "promoted")
            ]
            for ref in reference_subs:
                if not isinstance(ref, dict):
                    continue
                harvested = harvest_human_sub_glossary(
                    known_names,
                    list(ref.get("source_cues") or []),
                    list(ref.get("target_cues") or []),
                    str(ref.get("source_lang") or source_lang),
                    str(ref.get("target_lang") or target_lang),
                )
                for g in harvested:
                    gid = store.upsert_glossary_rule(
                        title_key,
                        g["source_term"],
                        g["target_lang"],
                        target_term=g["target_term"],
                        source_lang=g["source_lang"],
                        dnt=g["dnt"],
                        note=g["note"],
                        trust_tier="human_sub",
                        origin="human_sub",
                        source_kind="reference_sub",
                    )
                    if gid is not None:
                        added["glossary"] += 1

        # 4. Lazy vector indexing when > 30 approved cards and optional embeddings are configured.
        embed_fn = self._make_embed_fn(ctx, req.get("config"))
        if embed_fn is not None and req.get("index_vectors", True):
            index_card_vectors(store, title_key, embed_fn)

        return {
            "ok": True,
            "title_key": title_key,
            "tmdb_fetched": tmdb_fetched,
            "prescan_episodes": len(prescan_episodes),
            "added": added,
            "drift": drift,
            "warnings": warnings,
        }

    def _emit_progress(self, ctx: PluginContext | None, done: int, total: int, message: str) -> None:
        if ctx is None:
            return
        fn = getattr(ctx, "progress", None)
        if callable(fn):
            try:
                fn(done, total, message)
            except Exception as exc:
                logger.debug("Progress callback failed (%s/%s): %s", done, total, exc)

    def _hydrate_media_from_store(
        self,
        store: ContextMemoryStore,
        title_key: str,
        media: dict[str, Any],
    ) -> dict[str, Any]:
        """Hydrate missing title, sport, year, and external IDs from stored title metadata."""
        meta = store.get_title_meta(title_key)
        if not meta:
            return media
        out = dict(media)
        if not str(out.get("title") or "").strip() and meta.get("title"):
            out["title"] = meta["title"]
        if not str(out.get("sport") or "").strip() and meta.get("sport"):
            out["sport"] = meta["sport"]
        if not out.get("year") and meta.get("year"):
            out["year"] = meta["year"]
        for key in ("tmdb_id", "tvdb_id", "imdb_id"):
            if not str(out.get(key) or "").strip() and meta.get(key):
                out[key] = meta[key]
        return out

    def enqueue_enrich(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enqueue enrichment as a real Bazarr+ background job (host.jobs.v1), falling back to sync when absent."""
        req = _unwrap_request(request)
        if req.get("sync"):
            return self.enrich(req, ctx, target=target)

        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
            media = self._hydrate_media_from_store(store, title_key, media)
            media["title_key"] = title_key
        elif title_key:
            media = self._hydrate_media_from_store(store, title_key, {"title_key": title_key})

        host = self._host(ctx)
        can_enqueue = host is not None and hasattr(host, "jobs") and (
            ctx is None or not hasattr(ctx, "has_capability") or ctx.has_capability("host.jobs.v1")
        )
        if not can_enqueue:
            return self.enrich(req, ctx, target=tgt)

        display_title = str(media.get("title") or title_key or "Title").strip()
        run_id = uuid.uuid4().hex
        job_req: dict[str, Any] = {
            "op": "enrich_job",
            "run_id": run_id,
            "target": dict(tgt) if isinstance(tgt, Mapping) else None,
            "media": dict(media) if media else None,
            "title_key": title_key,
            "sources": list(req.get("sources") or []),
            "target_lang": str(req.get("target_lang") or req.get("target_language") or ""),
            "include_wikimedia_prose": bool(req.get("include_wikimedia_prose", False)),
            "confirm_fuzzy": bool(req.get("confirm_fuzzy", False)),
            "distill_prose": bool(req.get("distill_prose", False)),
            "config": dict(req.get("config") or {}),
        }
        for opt_key in ("season", "anilist_id", "wikidata_qid", "source_lang"):
            if req.get(opt_key) is not None:
                job_req[opt_key] = req[opt_key]

        try:
            queued = host.jobs.enqueue_sync(
                target_op="run",
                request=job_req,
                job_name=f"Context Memory: Enrich {display_title[:64]}",
                timeout=10.0,
            )
            job_id = queued.get("job_id") if isinstance(queued, Mapping) else None
            if job_id is not None:
                store.save_job_result(
                    run_id,
                    job_id=int(job_id),
                    title_key=title_key,
                    status="queued",
                    summary={"ok": True, "queued": True, "title_key": title_key, "display_title": display_title},
                )
                return {
                    "ok": True,
                    "queued": True,
                    "job_id": int(job_id),
                    "run_id": run_id,
                    "title_key": title_key,
                    "job_name": f"Context Memory: Enrich {display_title[:64]}",
                }
        except Exception as exc:
            # Fall back to synchronous execution if host.jobs.v1 is unavailable in this environment.
            logger.warning(
                "host.jobs.v1 enqueue failed for enrich_start (%s); falling back to synchronous execution: %s",
                title_key,
                exc,
            )
        return self.enrich(req, ctx, target=tgt)

    def enrich_job(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Background job handler for host.jobs.v1 external enrichment with live progress and stored summary."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        run_id = str(req.get("run_id") or "").strip()
        title_key = str(req.get("title_key") or "").strip()
        if run_id:
            store.save_job_result(run_id, title_key=title_key, status="running", summary={"ok": True, "running": True})
        try:
            res = self.enrich(req, ctx, target=target)
            final_status = "completed" if res.get("ok") else "failed"
            if run_id:
                store.save_job_result(
                    run_id,
                    title_key=str(res.get("title_key") or title_key),
                    status=final_status,
                    summary=res,
                )
            return res
        except Exception as exc:
            err_res = {
                "ok": False,
                "error": str(exc),
                "title_key": title_key,
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": [f"enrich_job_error:{exc}"],
            }
            if run_id:
                store.save_job_result(run_id, title_key=title_key, status="failed", summary=err_res)
            return err_res

    def job_status(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Return live Bazarr+ job status (host.jobs.v1) combined with stored job_results summary."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        run_id = str(req.get("run_id") or "").strip()
        raw_job_id = req.get("job_id")
        job_id = int(raw_job_id) if raw_job_id is not None and str(raw_job_id).strip() != "" else None

        stored = store.get_job_result(run_id) if run_id else None
        if job_id is None and stored and stored.get("job_id") is not None:
            job_id = int(stored["job_id"])

        host_status: dict[str, Any] = {}
        host = self._host(ctx)
        if host is not None and job_id is not None:
            try:
                res = host.jobs.status_sync(job_id, timeout=5.0)
                if isinstance(res, Mapping):
                    host_status = dict(res)
            except Exception as exc:
                host_status = {"error": str(exc)}

        state = str(
            host_status.get("status")
            or (stored.get("status") if stored else "")
            or "unknown"
        ).strip().lower()
        terminal = state in ("completed", "done", "succeeded", "failed", "error", "cancelled", "canceled")
        # If our SQLite summary already recorded terminal status before host polled, treat as terminal.
        if stored and stored.get("status") in ("completed", "failed", "cancelled"):
            terminal = True
            if state in ("unknown", "queued", "running", "pending"):
                state = str(stored["status"])

        stored_result = (
            stored.get("summary")
            if (stored and stored.get("status") in ("completed", "failed"))
            else None
        )

        return {
            "ok": True,
            "run_id": run_id,
            "job_id": job_id,
            "status": state,
            "terminal": terminal,
            "progress": host_status.get("progress"),
            "message": host_status.get("message") or "",
            "error": host_status.get("error") or "",
            "result": stored_result,
        }

    def auto_enrich(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Idempotent, fail-open enrichment helper for workflows and automated pipelines.

        Skips in milliseconds when the title already has >= min_active_entries active entities/glossary
        (unless force=True) or when context_sources is not installed.
        """
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
            media = self._hydrate_media_from_store(store, title_key, media)
            media["title_key"] = title_key
        elif title_key:
            media = self._hydrate_media_from_store(store, title_key, {"title_key": title_key})
        else:
            return {
                "ok": True,
                "skipped": True,
                "reason": "missing_media_identity",
                "title_key": "",
                "active_entries": 0,
            }

        raw_min = req.get("min_active_entries", 3)
        try:
            min_active = max(1, min(100, int(raw_min))) if not isinstance(raw_min, bool) else 3
        except (TypeError, ValueError):
            min_active = 3
        force = bool(req.get("force", False))

        active_tiers = ("pinned", "metadata", "human_sub", "external_structured", "promoted")
        external_markers = {
            "external_structured",
            "external_prose",
            "external_glossary",
            "wikidata",
            "tmdb",
            "anilist",
            "thesportsdb",
            "wikimedia",
            "wikimedia_cast",
        }
        req_season = parse_season_int(
            req.get("season") if req.get("season") is not None else media.get("season")
        )
        req_target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        cur = store.get_title_entries(
            title_key,
            target_lang=(req_target_lang or None),
            season=(req_season or None),
        )
        active_count = sum(
            1 for e in (cur.get("entities") or []) if e.get("trust_tier") in active_tiers
        ) + sum(
            1 for g in (cur.get("glossary") or []) if g.get("trust_tier") in active_tiers
        )
        external_count = sum(
            1
            for coll in (cur.get("entities") or [], cur.get("glossary") or [], cur.get("fact_cards") or [])
            for entry in coll
            if (
                str((entry.get("provenance") or {}).get("origin") or "").lower() in external_markers
                or str((entry.get("provenance") or {}).get("source_kind") or "").lower() in external_markers
            )
        )
        if not force and (active_count >= min_active or external_count >= min_active):
            return {
                "ok": True,
                "skipped": True,
                "reason": "already_enriched",
                "title_key": title_key,
                "active_entries": active_count,
                "external_entries": external_count,
            }

        pid = self._discover_sources_plugin_id(ctx)
        if not pid:
            return {
                "ok": True,
                "skipped": True,
                "reason": "context_sources_unavailable",
                "title_key": title_key,
                "active_entries": active_count,
            }

        is_sports = (
            str(media.get("media_type") or "").strip().lower() in ("sports", "sports_event")
            or str(media.get("source_kind") or "").strip().lower() in ("league", "sports_event")
            or title_key.startswith("sports:")
        )
        raw_sources = req.get("sources")
        if isinstance(raw_sources, list) and any(str(s).strip() for s in raw_sources):
            sources = [str(s).strip().lower() for s in raw_sources if str(s).strip()]
        else:
            sources = ["wikidata", "thesportsdb"] if is_sports else ["wikidata", "tmdb"]
        include_wikimedia = bool(req.get("include_wikimedia_prose", False))
        if include_wikimedia and "wikimedia" not in sources:
            sources.append("wikimedia")

        enrich_req: dict[str, Any] = {
            "media": media,
            "title_key": title_key,
            "sources": sources,
            "target_lang": str(req.get("target_lang") or req.get("target_language") or ""),
            "include_wikimedia_prose": include_wikimedia,
            "confirm_fuzzy": bool(req.get("confirm_fuzzy", False)),
        }
        if req.get("season") is not None:
            enrich_req["season"] = req["season"]
        elif media.get("season") is not None:
            enrich_req["season"] = media["season"]

        res = self.enrich(enrich_req, ctx, target=tgt)
        return {
            **res,
            "skipped": False,
            "active_entries_before": active_count,
        }

    def enrich(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Optional external enrichment via host.plugins.v1 -> context_sources (keeping context_memory zero-network)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        self._emit_progress(ctx, 1, 5, "Resolving title metadata...")
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
            media = self._hydrate_media_from_store(store, title_key, media)
            media["title_key"] = title_key
        elif title_key:
            media = self._hydrate_media_from_store(store, title_key, {"title_key": title_key})
        else:
            return {
                "ok": False,
                "error": "missing_media_identity",
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": [],
            }

        is_sports = (
            str(media.get("media_type") or "").strip().lower() in ("sports", "sports_event")
            or str(media.get("source_kind") or "").strip().lower() in ("league", "sports_event")
            or title_key.startswith("sports:")
        )
        is_sports_event = is_sports and (
            str(media.get("entity") or "").strip().lower() != "league"
            and str(media.get("source_kind") or "").strip().lower() != "league"
            and not title_key.startswith("sports:league:")
            and not title_key.startswith("sports:source_league:")
        )
        # For Sports Event enrichment, query the parent League's title (never the event filename/match title).
        fetch_media = dict(media)
        if is_sports_event:
            ev_title = str(media.get("event_title") or media.get("title") or "").strip()
            if ev_title and not fetch_media.get("event_title"):
                fetch_media["event_title"] = ev_title
            lg_title = str(media.get("league_title") or "").strip()
            if not lg_title:
                t_meta = store.get_title_meta(title_key)
                p_key = str((t_meta or {}).get("parent_title_key") or media.get("auto_parent_title_key") or "").strip()
                if p_key:
                    p_meta = store.get_title_meta(p_key)
                    lg_title = str((p_meta or {}).get("title") or "").strip()
            if lg_title:
                fetch_media["title"] = lg_title

        if is_sports and not str(fetch_media.get("title") or "").strip():
            err_code = "sports_event_missing_league_title" if is_sports_event else "sports_missing_league_title"
            return {
                "ok": False,
                "error": err_code,
                "title_key": title_key,
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": [err_code],
            }

        host = self._host(ctx)
        pid = self._discover_sources_plugin_id(ctx)
        if host is None or not pid:
            return {
                "ok": False,
                "error": "context_sources_unavailable",
                "title_key": title_key,
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": ["context_sources_unavailable"],
            }

        default_sources = ["wikidata", "thesportsdb"] if is_sports else ["wikidata", "anilist"]
        requested_sources = [str(s).strip().lower() for s in (req.get("sources") or default_sources) if str(s).strip()]
        include_wikimedia = bool(req.get("include_wikimedia_prose", False))
        if include_wikimedia and "wikimedia" not in requested_sources:
            requested_sources.append("wikimedia")
        target_lang = str(req.get("target_lang") or req.get("target_language") or "")
        fetch_options: dict[str, Any] = {
            "sources": requested_sources,
            "include_wikimedia_prose": bool(include_wikimedia or "wikimedia" in requested_sources),
            "confirm_fuzzy": bool(req.get("confirm_fuzzy", False)),
        }
        if req.get("season") is not None:
            fetch_options["season"] = req["season"]
        if req.get("anilist_id") is not None:
            fetch_options["anilist_id"] = req["anilist_id"]
        if req.get("wikidata_qid"):
            fetch_options["wikidata_qid"] = str(req["wikidata_qid"]).strip()
        if req.get("source_lang"):
            fetch_options["source_lang"] = req["source_lang"]

        src_label = ", ".join(requested_sources) if requested_sources else "external sources"
        self._emit_progress(ctx, 2, 5, f"Querying {src_label}...")
        try:
            bundle = host.plugins.call_sync(
                pid,
                "run",
                {
                    "op": "fetch",
                    "media": fetch_media,
                    "target_lang": target_lang,
                    "options": fetch_options,
                },
                timeout=35.0,
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": str(exc),
                "title_key": title_key,
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": [f"context_sources_error:{exc}"],
            }

        if not isinstance(bundle, dict):
            return {
                "ok": False,
                "error": "invalid_context_sources_response",
                "title_key": title_key,
                "sources_used": [],
                "ingested": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "added": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "deduplicated": {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
                "per_source": {},
                "fuzzy_candidates": [],
                "warnings": ["invalid_context_sources_response"],
            }

        # Tally per-source hits before ingestion so feedback is always transparent.
        per_source: dict[str, dict[str, int]] = {}
        for s_name in requested_sources:
            per_source[s_name] = {"entities": 0, "glossary": 0, "fact_cards": 0}
        for e in bundle.get("entities") or []:
            if isinstance(e, dict):
                sk = str(e.get("source_kind") or "external").lower()
                if sk == "wikimedia_cast" and "wikimedia" in per_source:
                    sk = "wikimedia"
                per_source.setdefault(sk, {"entities": 0, "glossary": 0, "fact_cards": 0})["entities"] += 1
        for g in bundle.get("glossary") or []:
            if isinstance(g, dict):
                sk = str(g.get("source_kind") or "external").lower()
                if sk == "wikipedia_glossary" and "glossary" in per_source:
                    sk = "glossary"
                per_source.setdefault(sk, {"entities": 0, "glossary": 0, "fact_cards": 0})["glossary"] += 1
        for fc in bundle.get("fact_cards") or []:
            if isinstance(fc, dict):
                sk = str(fc.get("source_kind") or "external").lower()
                per_source.setdefault(sk, {"entities": 0, "glossary": 0, "fact_cards": 0})["fact_cards"] += 1

        self._emit_progress(ctx, 4, 5, "Saving candidates to Review Inbox...")
        ing = self.ingest(
            {
                "title_key": title_key,
                "media": media,
                "bundle": bundle,
                "distill_prose": bool(req.get("distill_prose", False)),
                "config": req.get("config"),
                "target_lang": target_lang,
            },
            ctx,
            target=tgt,
        )
        self._emit_progress(ctx, 5, 5, "Enrichment complete.")
        return {
            "ok": bool(ing.get("ok")),
            "title_key": title_key,
            "sources_used": list(bundle.get("sources_used") or []),
            "ingested": ing.get("ingested") or {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
            "added": ing.get("added") or {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
            "deduplicated": ing.get("deduplicated") or {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0},
            "per_source": per_source,
            "fuzzy_candidates": list(bundle.get("fuzzy_candidates") or []),
            "warnings": sorted(set(list(ing.get("warnings") or []) + list(bundle.get("warnings") or []))),
        }

    def enqueue_suggest_glossary(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enqueue AI glossary suggestion as a real Bazarr+ background job (host.jobs.v1), sync fallback when absent."""
        req = _unwrap_request(request)
        if req.get("sync"):
            return self.suggest_glossary(req, ctx, target=target)

        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
            media = self._hydrate_media_from_store(store, title_key, media)
            media["title_key"] = title_key
        elif title_key:
            media = self._hydrate_media_from_store(store, title_key, {"title_key": title_key})
        else:
            return {"ok": False, "error": "missing_media_identity", "added": 0, "deduplicated": 0}

        source_lang = normalize_lang(req.get("source_lang") or req.get("source_language") or "en")
        target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        if not source_lang or not target_lang:
            return {"ok": False, "error": "missing_language", "added": 0, "deduplicated": 0}
        if source_lang == target_lang:
            return {"ok": False, "error": "same_source_and_target_lang", "added": 0, "deduplicated": 0}

        ai_info = self._list_ai_connections(ctx)
        if not ai_info.get("available"):
            return {"ok": False, "error": "no_ai_connection", "added": 0, "deduplicated": 0}

        host = self._host(ctx)
        can_enqueue = host is not None and hasattr(host, "jobs") and (
            ctx is None or not hasattr(ctx, "has_capability") or ctx.has_capability("host.jobs.v1")
        )
        if not can_enqueue:
            return self.suggest_glossary(req, ctx, target=tgt)

        display_title = str(media.get("title") or title_key or "Title").strip()
        run_id = uuid.uuid4().hex
        job_req: dict[str, Any] = {
            "op": "suggest_glossary_job",
            "run_id": run_id,
            "target": dict(tgt) if isinstance(tgt, Mapping) else None,
            "media": dict(media) if media else None,
            "title_key": title_key,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "max_terms": int(req.get("max_terms") or 12),
            "config": dict(req.get("config") or {}),
        }
        if req.get("connection_id"):
            job_req["connection_id"] = req["connection_id"]
        if req.get("model_override"):
            job_req["model_override"] = req["model_override"]
        if req.get("season") is not None:
            job_req["season"] = req["season"]

        job_name = f"Context Memory: Suggest Glossary ({display_title[:48]}, {source_lang}->{target_lang})"
        try:
            queued = host.jobs.enqueue_sync(
                target_op="run",
                request=job_req,
                job_name=job_name,
                timeout=10.0,
            )
            job_id = queued.get("job_id") if isinstance(queued, Mapping) else None
            if job_id is not None:
                store.save_job_result(
                    run_id,
                    job_id=int(job_id),
                    title_key=title_key,
                    status="queued",
                    summary={"ok": True, "queued": True, "title_key": title_key, "display_title": display_title},
                )
                return {
                    "ok": True,
                    "queued": True,
                    "job_id": int(job_id),
                    "run_id": run_id,
                    "title_key": title_key,
                    "job_name": job_name,
                }
        except Exception as exc:
            logger.warning(
                "host.jobs.v1 enqueue failed for suggest_glossary_start (%s); falling back to synchronous execution: %s",
                title_key,
                exc,
            )
        return self.suggest_glossary(req, ctx, target=tgt)

    def suggest_glossary_job(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Background job handler for host.jobs.v1 AI glossary suggestion."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        run_id = str(req.get("run_id") or "").strip()
        title_key = str(req.get("title_key") or "").strip()
        if run_id:
            store.save_job_result(run_id, title_key=title_key, status="running", summary={"ok": True, "running": True})
        try:
            res = self.suggest_glossary(req, ctx, target=target)
            final_status = "completed" if res.get("ok") else "failed"
            if run_id:
                store.save_job_result(
                    run_id,
                    title_key=str(res.get("title_key") or title_key),
                    status=final_status,
                    summary=res,
                )
            return res
        except Exception as exc:
            err_res = {
                "ok": False,
                "error": str(exc),
                "title_key": title_key,
                "added": 0,
                "deduplicated": 0,
                "rejected": 0,
            }
            if run_id:
                store.save_job_result(run_id, title_key=title_key, status="failed", summary=err_res)
            return err_res

    def suggest_glossary(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Generate AI glossary candidates strictly quarantined in Review Inbox (candidate tier)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        self._emit_progress(ctx, 1, 4, "Resolving title context...")
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
            media = self._hydrate_media_from_store(store, title_key, media)
            media["title_key"] = title_key
        elif title_key:
            media = self._hydrate_media_from_store(store, title_key, {"title_key": title_key})
        else:
            return {"ok": False, "error": "missing_media_identity", "added": 0, "deduplicated": 0, "rejected": 0}

        source_lang = normalize_lang(req.get("source_lang") or req.get("source_language") or "en")
        target_lang = normalize_lang(req.get("target_lang") or req.get("target_language") or "")
        if not source_lang or not target_lang:
            return {"ok": False, "error": "missing_language", "title_key": title_key, "added": 0, "deduplicated": 0, "rejected": 0}
        if source_lang == target_lang:
            return {"ok": False, "error": "same_source_and_target_lang", "title_key": title_key, "added": 0, "deduplicated": 0, "rejected": 0}

        transform_fn = self._make_transform_fn(
            ctx,
            config=req.get("config"),
            connection_id=req.get("connection_id"),
            model_override=req.get("model_override"),
        )
        if transform_fn is None:
            return {"ok": False, "error": "no_ai_connection", "title_key": title_key, "added": 0, "deduplicated": 0, "rejected": 0}

        existing_data = store.get_title_entries(title_key, target_lang=target_lang)
        existing_entities = [e["name"] for e in existing_data.get("entities") or [] if e.get("trust_tier") != "banned"]
        existing_glossary = [g["source_term"] for g in existing_data.get("glossary") or []]
        existing_facts = [f["summary"] for f in existing_data.get("fact_cards") or [] if f.get("trust_tier") != "banned"]

        is_sports = (
            str(media.get("media_type") or "").strip().lower() in ("sports", "sports_event")
            or str(media.get("source_kind") or "").strip().lower() in ("league", "sports_event")
            or title_key.startswith("sports:")
        )
        self._emit_progress(ctx, 2, 4, f"Generating {source_lang} -> {target_lang} glossary suggestions...")
        llm_res = suggest_glossary_via_llm(
            title=str(media.get("title") or title_key),
            media_type=str(media.get("media_type") or "movie"),
            sport=str(media.get("sport") or ""),
            year=media.get("year") if isinstance(media.get("year"), int) else None,
            source_lang=source_lang,
            target_lang=target_lang,
            existing_entities=existing_entities,
            existing_glossary=existing_glossary,
            existing_facts=existing_facts,
            transform_fn=transform_fn,
            max_terms=int(req.get("max_terms") or 12),
            is_sports=is_sports,
        )
        if not llm_res.get("ok"):
            return {
                "ok": False,
                "error": str(llm_res.get("error") or "ai_suggest_failed"),
                "title_key": title_key,
                "added": 0,
                "deduplicated": int(llm_res.get("deduplicated") or 0),
                "rejected": int(llm_res.get("rejected") or 0),
            }

        self._emit_progress(ctx, 3, 4, "Quarantining suggestions in Review Inbox...")
        used_model = str(llm_res.get("model") or "")
        counts_before = store.count_title_items(title_key)["glossary"]
        attempted = 0
        for item in llm_res.get("suggestions") or []:
            gid = store.upsert_glossary_rule(
                title_key,
                item["source_term"],
                target_lang,
                target_term=item["target_term"],
                source_lang=source_lang,
                dnt=bool(item.get("dnt", False)),
                note=str(item.get("note") or ""),
                trust_tier="candidate",  # ALWAYS quarantined in Review Inbox
                origin="llm_suggest",
                source_kind="ai_glossary_suggest",
                model_id=used_model,
                scope_season=0,
            )
            if gid is not None:
                attempted += 1
        counts_after = store.count_title_items(title_key)["glossary"]
        added_count = max(0, counts_after - counts_before)
        dedup_count = int(llm_res.get("deduplicated") or 0) + max(0, attempted - added_count)

        self._emit_progress(ctx, 4, 4, "Glossary suggestions ready for review.")
        return {
            "ok": True,
            "title_key": title_key,
            "source_lang": source_lang,
            "target_lang": target_lang,
            "model": used_model,
            "added": added_count,
            "deduplicated": dedup_count,
            "rejected": int(llm_res.get("rejected") or 0),
            "terms": [s["source_term"] for s in (llm_res.get("suggestions") or [])],
        }

    def facts(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Alias forwarding straight to ingest()."""
        return self.ingest(request, ctx)

    def ingest(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Ingest a normalized ExternalFactBundle (bazarr.context_facts.v1)."""
        req = _unwrap_request(request)
        if req.get("action") == "enrich":
            return self.enrich(req, ctx, target=target)
        store = self._get_store(ctx)
        bundle = req.get("bundle") if isinstance(req.get("bundle"), dict) else req
        if not isinstance(bundle, dict):
            return {"ok": False, "error": "bundle_must_be_object", "ingested": {}, "warnings": []}

        schema = bundle.get("schema")
        if schema and schema != "bazarr.context_facts.v1":
            return {"ok": False, "error": f"unsupported_bundle_schema:{schema}", "ingested": {}, "warnings": []}

        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        raw_media = dict(req.get("media") or bundle.get("media") or {})
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, raw_media)
        else:
            media = raw_media
        title_key = str(req.get("title_key") or bundle.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
        elif title_key:
            store.ensure_title({"title_key": title_key, "media_type": "movie", "title": title_key})
        else:
            return {"ok": False, "error": "missing_title_key_or_media", "ingested": {}, "warnings": []}

        counts_before = store.count_title_items(title_key)

        source_meta = bundle.get("source") if isinstance(bundle.get("source"), dict) else {}
        source_kind = str(source_meta.get("source_kind") or "external")
        external_url = str(source_meta.get("external_url") or "")
        license_info = str(source_meta.get("license") or source_meta.get("license_info") or "")
        content_sha = str(source_meta.get("content_sha256") or "")

        ingested = {"entities": 0, "glossary": 0, "registers": 0, "fact_cards": 0}
        warnings = list(bundle.get("warnings") or [])

        for bind in bundle.get("external_bindings") or []:
            if isinstance(bind, dict) and bind.get("provider") and bind.get("external_id"):
                store.add_external_binding(
                    title_key,
                    str(bind["provider"]),
                    str(bind["external_id"]),
                    season_from=int(bind.get("season_from") or 0),
                    season_to=int(bind.get("season_to") or 0),
                    verified=bool(bind.get("verified", True)),
                )

        # Optional TMDB raw payload included by context_sources when user configured TMDB API key.
        if isinstance(bundle.get("tmdb"), dict) and isinstance(bundle["tmdb"].get("raw_payload"), dict):
            tm = bundle["tmdb"]
            tmdb_envelope = {
                "details": tm["raw_payload"],
                "localized_details": tm.get("localized_payload"),
            }
            counts = self._ingest_tmdb_payload(
                store,
                title_key,
                media,
                tmdb_envelope,
                source_lang=normalize_lang(str(media.get("original_language") or "en")),
                target_lang=normalize_lang(str(req.get("target_lang") or "")),
                max_season=int(media["season"]) if isinstance(media.get("season"), int) else None,
            )
            for k, v in counts.items():
                ingested[k] += v

        for e in bundle.get("entities") or []:
            if not isinstance(e, dict):
                continue
            tier = str(e.get("trust_tier") or "external_structured")
            origin = str(e.get("origin") or ("metadata" if tier == "metadata" else "external_structured"))
            ent_season = parse_season_int(
                e.get("season") if e.get("season") is not None else e.get("season_from")
            )
            eid = store.upsert_entity(
                title_key,
                str(e.get("name") or e.get("canonical_name") or ""),
                entity_type=str(e.get("entity_type") or "person"),
                gender=str(e.get("gender") or ""),
                role=str(e.get("role") or ""),
                short_desc=str(e.get("short_desc") or ""),
                prominence=float(e["prominence"]) if e.get("prominence") is not None else 1.0,
                trust_tier=tier,
                origin=origin,
                source_kind=str(e.get("source_kind") or source_kind),
                license_info=str(e.get("license_info") or license_info),
                aliases=e.get("aliases"),
                season=ent_season,
                episode=int(e.get("episode_from") or 0),
                scope_season=ent_season,
            )
            if eid is not None:
                ingested["entities"] += 1

        for g in bundle.get("glossary") or []:
            if not isinstance(g, dict):
                continue
            tier = str(g.get("trust_tier") or "candidate")
            origin = str(g.get("origin") or ("metadata" if tier == "metadata" else "external_structured"))
            gl_season = parse_season_int(
                g.get("season") if g.get("season") is not None else g.get("season_from")
            )
            gid = store.upsert_glossary_rule(
                title_key,
                str(g.get("source_term") or ""),
                str(g.get("target_lang") or ""),
                target_term=str(g.get("target_term") or ""),
                source_lang=str(g.get("source_lang") or ""),
                dnt=bool(g.get("dnt", False)),
                note=str(g.get("note") or ""),
                trust_tier=tier,
                origin=origin,
                source_kind=str(g.get("source_kind") or source_kind),
                license_info=str(g.get("license_info") or license_info),
                scope_season=gl_season,
            )
            if gid is not None:
                ingested["glossary"] += 1

        rel_items = bundle.get("relationships") if bundle.get("relationships") is not None else (bundle.get("registers") or [])
        for r in rel_items:
            if not isinstance(r, dict):
                continue
            reg_season = parse_season_int(
                r.get("season") if r.get("season") is not None else r.get("season_from")
            )
            rid = store.upsert_register_rule(
                title_key,
                str(r.get("from_entity") or r.get("from") or ""),
                str(r.get("to_entity") or r.get("to") or ""),
                str(r.get("target_lang") or ""),
                str(r.get("register") or ""),
                note=str(r.get("note") or ""),
                trust_tier=str(r.get("trust_tier") or "candidate"),
                origin=str(r.get("origin") or "external_structured"),
                source_kind=str(r.get("source_kind") or source_kind),
                scope_season=reg_season,
            )
            if rid is not None:
                ingested["registers"] += 1

        for card in bundle.get("fact_cards") or []:
            if not isinstance(card, dict):
                continue
            origin = str(card.get("origin") or "external_prose")
            tier = str(card.get("trust_tier") or "candidate")
            fc_season = parse_season_int(
                card.get("season_from") if card.get("season_from") is not None else card.get("season")
            )
            fid = store.upsert_fact_card(
                title_key,
                str(card.get("summary") or ""),
                category=str(card.get("category") or "lore"),
                subject_entities=card.get("subject_entities") or [],
                season_from=fc_season,
                episode_from=int(card.get("episode_from") or 0),
                trust_tier=tier,
                origin=origin,
                source_kind=str(card.get("source_kind") or source_kind),
                external_url=str(card.get("external_url") or external_url),
                license_info=str(card.get("license_info") or license_info),
                content_sha256=content_sha,
            )
            if fid is not None:
                ingested["fact_cards"] += 1

        # Optional v1.5 zero-tool LLM distillation of raw diegetic wiki sections into quarantined Fact Cards.
        raw_sections = bundle.get("raw_sections") or []
        if raw_sections and req.get("distill_prose", False):
            transform_fn = self._make_transform_fn(ctx, config=req.get("config"))
            if transform_fn is not None:
                dist = distill_external_prose_via_llm(
                    store,
                    title_key,
                    list(raw_sections),
                    transform_fn,
                    source_kind=source_kind,
                    external_url=external_url,
                    license_info=license_info or "CC BY-SA 4.0",
                )
                if dist.get("ok"):
                    ingested["fact_cards"] += int(dist.get("added") or 0)
                else:
                    warnings.append("prose_distillation_unavailable")

        embed_fn = self._make_embed_fn(ctx, req.get("config"))
        if embed_fn is not None and req.get("index_vectors", True):
            index_card_vectors(store, title_key, embed_fn)

        counts_after = store.count_title_items(title_key)
        added = {
            k: max(0, counts_after[k] - counts_before[k])
            for k in ("entities", "glossary", "registers", "fact_cards")
        }
        deduplicated = {
            k: max(0, int(ingested.get(k, 0)) - added[k])
            for k in ("entities", "glossary", "registers", "fact_cards")
        }
        return {
            "ok": True,
            "title_key": title_key,
            "ingested": ingested,
            "added": added,
            "deduplicated": deduplicated,
            "warnings": warnings,
        }

    def review(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        action = str(req.get("action") or "").strip().lower()
        if action == "resolve_drift":
            resolution = str(req.get("drift_resolution") or req.get("resolution") or "rebind").strip().lower()
            return store.resolve_drift(media, resolution)
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        if media and action == "add":
            title_key, _ = store.ensure_title(media)
        res = store.review_item(
            title_key,
            action,
            req.get("item_type"),
            req.get("item_id"),
            req.get("fields"),
        )
        if res.get("ok") and req.get("item_type") == "fact_card" and action in ("pin", "approve", "add", "edit"):
            embed_fn = self._make_embed_fn(ctx, req.get("config"))
            if embed_fn is not None:
                index_card_vectors(store, title_key, embed_fn)
        return {"ok": bool(res.get("ok")), "updated": res, "title_key": title_key}

    def entries(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, subtitles = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        drift_override = None
        if media:
            title_key, drift_override = store.ensure_title(media)
        data = store.get_title_entries(
            title_key,
            target_lang=req.get("target_lang") or req.get("target_language"),
            season=req.get("season"),
        )
        active_season = parse_season_int(
            media.get("season") if media.get("season") is not None else media.get("season_number")
        )
        host_seasons = sorted({parse_season_int(s) for s in (media.get("seasons") or []) if parse_season_int(s) > 0})
        avail = set(data.get("available_seasons") or [])
        avail.update(host_seasons)
        if active_season > 0:
            avail.add(active_season)
        data["available_seasons"] = sorted(avail)
        data["host_seasons"] = host_seasons
        data["active_season"] = active_season or None
        data["host_title_resolved"] = bool(media.get("_host_title_resolved"))

        # Compute smart default_target_lang from host profile_languages or missing_subtitles (avoiding en -> en).
        audio_langs = {normalize_lang(str(a)) for a in (media.get("audio_languages") or []) if str(a or "").strip()}
        src_lang_hint = normalize_lang(str(media.get("original_lang") or media.get("original_language") or ""))
        if not src_lang_hint and audio_langs:
            src_lang_hint = sorted(audio_langs)[0]
        if not src_lang_hint:
            src_lang_hint = "en"
        candidate_targets: list[str] = []
        for raw_m in media.get("missing_subtitles") or []:
            code = raw_m.get("code2") or raw_m.get("language") or raw_m.get("lang") if isinstance(raw_m, Mapping) else raw_m
            norm = normalize_lang(str(code or ""))
            if norm and norm not in candidate_targets:
                candidate_targets.append(norm)
        for pl in media.get("profile_languages") or []:
            norm = normalize_lang(str(pl or ""))
            if norm and norm not in candidate_targets:
                candidate_targets.append(norm)
        default_target = ""
        for cand in candidate_targets:
            if cand != src_lang_hint and cand not in audio_langs:
                default_target = cand
                break
        if not default_target and candidate_targets:
            default_target = candidate_targets[0]
        data["default_source_lang"] = src_lang_hint
        data["default_target_lang"] = default_target or "en"

        if drift_override and drift_override.get("detected"):
            data["drift"] = drift_override
        sources = self._probe_sources_status(ctx)
        ai_info = self._list_ai_connections(ctx)
        data["available"] = True
        data["media"] = {k: v for k, v in media.items() if not str(k).startswith("_")}
        data["subtitles"] = [s for s in subtitles if not s.get("embedded")]
        data["ai_available"] = ai_info["available"]
        data["ai_connections"] = ai_info["connections"]
        data["sources_available"] = sources["available"]
        data["sources_enabled"] = sources["sources_enabled"]
        data["tmdb_configured"] = sources["tmdb_configured"]
        data["embed_configured"] = sources["embed_configured"]
        data["storage"] = store.storage_status()
        return data

    def export_pack(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        return store.export_pack(title_key, include_external=bool(req.get("include_external", False)))

    def import_pack(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        pack = req.get("pack") if isinstance(req.get("pack"), dict) else req
        title_key = str(req.get("title_key") or "").strip()
        if media:
            title_key, _ = store.ensure_title(media)
        else:
            if not title_key and isinstance(pack, dict):
                title_key = str(pack.get("title_key") or "").strip()
            if title_key:
                store.ensure_title({"title_key": title_key, "media_type": "movie", "title": title_key})
        if not title_key:
            return {"ok": False, "error": "missing_title_key", "imported": {}, "warnings": []}
        return store.import_pack(title_key, pack)

    def extract_candidates(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """v1.5 out-of-band candidate extraction (quarantined in Review Inbox, never auto-promoted)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        if media:
            title_key, _ = store.ensure_title(media)

        source_cues = list(req.get("source_cues") or [])
        translated_cues = list(req.get("translated_cues") or [])
        season = int(req.get("season") or media.get("season") or 0)
        episode = int(req.get("episode") or media.get("episode") or 0)
        source_sha = str(req.get("source_sub_sha256") or "")

        if source_sha and (season or episode):
            store.mark_episode_candidates_stale(title_key, season, episode, source_sha)

        transform_fn = self._make_transform_fn(
            ctx,
            config=req.get("config"),
            connection_id=req.get("connection_id"),
            model_override=req.get("model_override"),
        )
        if transform_fn is not None and req.get("use_llm", True):
            res = extract_candidates_via_llm(
                store,
                title_key,
                transform_fn,
                source_lang=str(req.get("source_lang") or ""),
                target_lang=str(req.get("target_lang") or ""),
                source_cues=source_cues,
                translated_cues=translated_cues,
                season=season,
                episode=episode,
                source_sub_sha256=source_sha,
                model_id=str(req.get("model_id") or ""),
            )
            if res.get("ok"):
                return res

        mined = mine_season_prescan_entities([
            {"season": season, "episode": episode, "source_sub_sha256": source_sha, "cues": source_cues}
        ])
        added_entities = 0
        for item in mined:
            eid = store.upsert_entity(
                title_key,
                item["canonical_name"],
                entity_type=item["entity_type"],
                prominence=float(item["mentions"]),
                trust_tier="candidate",
                origin="prescan",
                source_kind="deterministic_extract",
                distinct_episodes=item["distinct_episodes"],
                aliases=item["aliases"],
                source_sub_sha256=source_sha,
                season=season,
                episode=episode,
            )
            if eid is not None:
                added_entities += 1
        return {
            "ok": True,
            "available": False,
            "mode": "deterministic_fallback",
            "added": {"entities": added_entities, "glossary": 0, "registers": 0, "fact_cards": 0},
        }

    def compact(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        return store.compact(
            force=bool(req.get("force", True)),
            pages_per_step=int(req.get("pages_per_step") or 256),
        )

    def set_title_meta(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Set or update human-readable title and optional sport label (e.g., for sports leagues)."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") if isinstance(req.get("media"), Mapping) else None)
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        if media:
            title_key, _ = store.ensure_title(media)
        elif title_key:
            store.ensure_title({"title_key": title_key, "media_type": "sports", "title": str(req.get("title") or title_key)})
        return store.set_title_meta(
            title_key,
            title=req.get("title") if "title" in req else None,
            sport=req.get("sport") if "sport" in req else None,
        )

    def link_league(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Link or unlink a sports event memory to a parent sports:league:* memory."""
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        media, _ = self._resolve_host_media(ctx, tgt, req.get("media") if isinstance(req.get("media"), Mapping) else None)
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        if media:
            title_key, _ = store.ensure_title(media)
        league_key = str(req.get("league_title_key") or req.get("parent_title_key") or "").strip()
        return store.link_league(title_key, league_key or None)

    def delete_title(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, req.get("media") or req.get("media_identity"))
        else:
            media = dict(req.get("media") or req.get("media_identity") or {})
        title_key = str(req.get("title_key") or "").strip() or canonical_title_key(media)
        deleted = store.delete_title(title_key)
        return {"ok": True, "deleted": deleted, "title_key": title_key}

    # ------------------------------------------------------------------ Reusable Glossary Presets

    def _resolve_optional_title_key(
        self,
        req: dict[str, Any],
        ctx: PluginContext | None,
        *,
        target: Mapping[str, Any] | None = None,
        ensure: bool = False,
    ) -> str:
        store = self._get_store(ctx)
        tgt = target or (req.get("target") if isinstance(req.get("target"), Mapping) else None)
        raw_media = req.get("media") if isinstance(req.get("media"), Mapping) else (
            req.get("media_identity") if isinstance(req.get("media_identity"), Mapping) else None
        )
        media: dict[str, Any] = {}
        if tgt is not None:
            media, _ = self._resolve_host_media(ctx, tgt, raw_media)
        elif raw_media is not None:
            media = dict(raw_media)
        title_key = str(req.get("title_key") or "").strip()
        if media:
            if ensure:
                title_key, _ = store.ensure_title(media)
            elif not title_key:
                title_key = canonical_title_key(media)
        elif title_key and ensure:
            store.ensure_title({"title_key": title_key, "media_type": "movie", "title": title_key})
        return title_key

    def list_presets(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        include_entries = bool(req.get("include_entries", True))
        presets = store.list_presets(include_entries=include_entries)
        title_key = self._resolve_optional_title_key(req, ctx, target=target, ensure=False)
        attached = store.list_title_presets(title_key, include_entries=False) if title_key else []
        return {
            "ok": True,
            "presets": presets,
            "title_key": title_key or None,
            "attached_presets": attached,
        }

    def create_preset(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        name = str(req.get("name") or "").strip()
        description = str(req.get("description") or "")
        target_lang = str(req.get("target_lang") or req.get("target_language") or "*")
        source_lang = str(req.get("source_lang") or req.get("source_language") or "")
        try:
            preset = store.create_preset(
                name,
                description=description,
                target_lang=target_lang,
                source_lang=source_lang,
                preset_id=str(req.get("preset_id") or "").strip() or None,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "preset": preset}

    def update_preset(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        if not preset_id:
            return {"ok": False, "error": "preset_id_required"}
        try:
            preset = store.update_preset(
                preset_id,
                name=str(req["name"]) if "name" in req else None,
                description=str(req["description"]) if "description" in req else None,
                target_lang=str(req["target_lang"]) if "target_lang" in req else (
                    str(req["target_language"]) if "target_language" in req else None
                ),
                source_lang=str(req["source_lang"]) if "source_lang" in req else (
                    str(req["source_language"]) if "source_language" in req else None
                ),
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if preset is None:
            return {"ok": False, "error": "preset_not_found"}
        return {"ok": True, "preset": preset}

    def delete_preset(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        if not preset_id:
            return {"ok": False, "error": "preset_id_required"}
        deleted = store.delete_preset(preset_id)
        return {"ok": True, "deleted": deleted, "preset_id": preset_id}

    def upsert_preset_entry(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        if not preset_id:
            return {"ok": False, "error": "preset_id_required"}
        try:
            entry = store.upsert_preset_entry(
                preset_id,
                str(req.get("source_term") or ""),
                target_term=str(req.get("target_term") or ""),
                target_lang=req.get("target_lang") if "target_lang" in req else req.get("target_language"),
                source_lang=req.get("source_lang") if "source_lang" in req else req.get("source_language"),
                dnt=bool(req.get("dnt", req.get("do_not_translate", False))),
                note=str(req.get("note") or req.get("notes") or ""),
                entry_id=str(req.get("entry_id") or "").strip() or None,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if entry is None:
            return {"ok": False, "error": "invalid_or_missing_preset_entry"}
        return {"ok": True, "entry": entry}

    def delete_preset_entry(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        entry_id = str(req.get("entry_id") or "").strip()
        if not preset_id or not entry_id:
            return {"ok": False, "error": "preset_id_and_entry_id_required"}
        deleted = store.delete_preset_entry(preset_id, entry_id)
        return {"ok": True, "deleted": deleted, "preset_id": preset_id, "entry_id": entry_id}

    def attach_preset(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        if not preset_id:
            return {"ok": False, "error": "preset_id_required"}
        title_key = self._resolve_optional_title_key(req, ctx, target=target, ensure=True)
        if not title_key:
            return {"ok": False, "error": "missing_title_key"}
        try:
            priority = int(req.get("priority") if req.get("priority") is not None else 0)
        except (TypeError, ValueError):
            priority = 0
        return store.attach_preset(title_key, preset_id, priority=priority)

    def detach_preset(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip()
        if not preset_id:
            return {"ok": False, "error": "preset_id_required"}
        title_key = self._resolve_optional_title_key(req, ctx, target=target, ensure=False)
        if not title_key:
            return {"ok": False, "error": "missing_title_key"}
        detached = store.detach_preset(title_key, preset_id)
        return {"ok": True, "detached": detached, "title_key": title_key, "preset_id": preset_id}

    def export_preset_pack(self, request: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        preset_id = str(req.get("preset_id") or "").strip() or None
        return store.export_preset_pack(preset_id=preset_id)

    def import_preset_pack(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        req = _unwrap_request(request)
        store = self._get_store(ctx)
        pack = req.get("pack") if isinstance(req.get("pack"), dict) else req
        attach = bool(req.get("attach", False))
        title_key = (
            self._resolve_optional_title_key(req, ctx, target=target, ensure=True)
            if attach
            else None
        )
        return store.import_preset_pack(
            pack,
            attach_title_key=title_key or None,
            overwrite=bool(req.get("overwrite", False)),
        )
