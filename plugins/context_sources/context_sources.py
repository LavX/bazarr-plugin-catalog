"""Stateless External Context Sources extension plugin for Bazarr+ (bazarr.extension.v1).

Pure Python (py3-none-any), network permission ONLY (zero data_dir access).
Fetches structured metadata, optional diegetic wiki sections, optional TMDB
credits, and optional dense embeddings strictly from fixed official HTTPS APIs:
Wikidata, AniList, Wikimedia REST, TMDB, OpenAI, OpenRouter, and Gemini.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.contributions import empty_contributions
from bazarr_plugin_sdk.errors import INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.extension.v1 import KIND_API, ExtensionPlugin

_BUNDLE_DIR = str(Path(__file__).resolve().parent)
if _BUNDLE_DIR not in sys.path:
    sys.path.insert(0, _BUNDLE_DIR)

from cs_adapters import (  # noqa: E402
    _extract_matchup_teams,
    fetch_anilist,
    fetch_embeddings,
    fetch_external_glossary,
    fetch_thesportsdb,
    fetch_thesportsdb_individual_matchup,
    fetch_tmdb_raw,
    fetch_wikidata,
    fetch_wikidata_sports,
    fetch_wikimedia_combat_card,
    fetch_wikimedia_prose,
    fetch_wikimedia_season_grid,
    fetch_wikimedia_sports_rosters,
    is_individual_or_combat_sport,
    resolve_wikidata_individual_athletes,
)
from cs_http import (  # noqa: E402
    ALLOWED_ORIGINS,
    DEFAULT_TIMEOUT,
    MAX_DECOMPRESSED_BYTES,
    HardenedHttpClient,
    RateLimitedError,
    SourceHttpError,
)

PLUGIN_ID = "context_sources"
PLUGIN_VERSION = "1.0.0"
EXTERNAL_FACT_BUNDLE_SCHEMA = "bazarr.context_facts.v1"

DEFAULT_CONFIG: dict[str, Any] = {
    "enable_wikidata": True,
    "enable_thesportsdb": True,
    "enable_anilist": True,
    "enable_wikimedia": False,
    "enable_glossary": True,
    "enable_tmdb": False,
    "request_timeout_seconds": 15,
    "embed_provider": "none",
    "embed_model": "",
    "embed_dimensions": 512,
}

ALLOWED_EMBED_PROVIDERS = frozenset({"none", "openai", "openrouter", "gemini"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_gender(value: str | None) -> str:
    low = (value or "").strip().lower()
    if low in ("male", "m"):
        return "male"
    if low in ("female", "f"):
        return "female"
    if low in ("non-binary", "non_binary", "nonbinary", "nb"):
        return "non_binary"
    if low in ("unknown", "other"):
        return "unknown"
    return ""


class ContextSourcesPluginImpl(ExtensionPlugin):
    """Stateless external context and optional embedding fetcher on bazarr.extension.v1."""

    kind_apis = (KIND_API,)
    max_in_flight = 4

    def __init__(self, *, http_client: HardenedHttpClient | None = None) -> None:
        self._injected_client = http_client

    def _client(self, timeout: float = DEFAULT_TIMEOUT) -> HardenedHttpClient:
        if self._injected_client is not None:
            return self._injected_client
        return HardenedHttpClient(timeout=timeout, max_decompressed_bytes=MAX_DECOMPRESSED_BYTES)

    def _normalize_config(self, config: dict[str, Any] | None) -> dict[str, Any]:
        merged = {**DEFAULT_CONFIG, **(config or {})}
        merged["enable_wikidata"] = bool(merged["enable_wikidata"])
        merged["enable_thesportsdb"] = bool(merged["enable_thesportsdb"])
        merged["enable_anilist"] = bool(merged["enable_anilist"])
        merged["enable_wikimedia"] = bool(merged["enable_wikimedia"])
        merged["enable_glossary"] = bool(merged["enable_glossary"])
        merged["enable_tmdb"] = bool(merged["enable_tmdb"])
        try:
            timeout = int(merged.get("request_timeout_seconds") or 15)
        except (TypeError, ValueError):
            timeout = 15
        merged["request_timeout_seconds"] = max(3, min(timeout, 60))
        prov = str(merged.get("embed_provider") or "none").strip().lower()
        merged["embed_provider"] = prov if prov in ALLOWED_EMBED_PROVIDERS else "none"
        merged["embed_model"] = str(merged.get("embed_model") or "").strip()[:120]
        try:
            dims = int(merged.get("embed_dimensions") or 512)
        except (TypeError, ValueError):
            dims = 512
        merged["embed_dimensions"] = max(64, min(dims, 3072))
        return merged

    def describe(self) -> dict[str, Any]:
        return {
            "id": PLUGIN_ID,
            "name": "External Context Sources",
            "version": PLUGIN_VERSION,
            "kind_api": KIND_API,
            "bundle_schema": EXTERNAL_FACT_BUNDLE_SCHEMA,
            "sources": [
                {
                    "id": "wikidata",
                    "name": "Wikidata",
                    "host": "https://www.wikidata.org:443",
                    "license": "CC0 1.0",
                    "default_enabled": True,
                },
                {
                    "id": "thesportsdb",
                    "name": "TheSportsDB",
                    "host": "https://www.thesportsdb.com:443",
                    "license": "TheSportsDB API",
                    "default_enabled": True,
                },
                {
                    "id": "anilist",
                    "name": "AniList",
                    "host": "https://graphql.anilist.co:443",
                    "license": "AniList API",
                    "default_enabled": True,
                },
                {
                    "id": "wikimedia",
                    "name": "Wikimedia REST (Wikipedia)",
                    "host": "https://api.wikimedia.org:443",
                    "license": "CC BY-SA 4.0",
                    "default_enabled": False,
                    "spoiler_notice": True,
                },
                {
                    "id": "glossary",
                    "name": "Wikipedia Glossary (Terminology)",
                    "host": "https://api.wikimedia.org:443",
                    "license": "CC BY-SA 4.0, CC0 1.0",
                    "default_enabled": True,
                },
                {
                    "id": "tmdb",
                    "name": "TMDB",
                    "host": "https://api.themoviedb.org:443",
                    "license": "TMDB API Terms",
                    "default_enabled": False,
                    "requires_api_key": True,
                },
            ],
            "embed_providers": sorted(ALLOWED_EMBED_PROVIDERS - {"none"}),
            "allowed_origins": sorted(f"{s}://{h}:{p}" for s, h, p in ALLOWED_ORIGINS),
            "max_decompressed_bytes": MAX_DECOMPRESSED_BYTES,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del ctx
        errors: list[dict[str, str]] = []
        raw = config or {}
        prov = str(raw.get("embed_provider") or "none").strip().lower()
        if prov not in ALLOWED_EMBED_PROVIDERS:
            errors.append({"field": "embed_provider", "message": f"Unsupported embed provider '{prov}'."})
        raw_timeout = raw.get("request_timeout_seconds", 15)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or not (3 <= raw_timeout <= 60):
            errors.append({"field": "request_timeout_seconds", "message": "Timeout must be an integer between 3 and 60."})
        raw_dims = raw.get("embed_dimensions", 512)
        if isinstance(raw_dims, bool) or not isinstance(raw_dims, int) or not (64 <= raw_dims <= 3072):
            errors.append({"field": "embed_dimensions", "message": "Embedding dimensions must be between 64 and 3072."})
        return {
            "valid": not errors,
            "errors": errors,
            "contributions": empty_contributions(),
        }

    def migrate(
        self,
        from_version: int,
        settings: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del from_version, ctx
        return {**DEFAULT_CONFIG, **(settings or {})}

    def contributions(
        self,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del config, ctx
        return empty_contributions()

    def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        del field, config, secrets, ctx
        return []

    def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del ctx
        cfg = self._normalize_config(config)
        sec = secrets or {}
        client = self._client(timeout=float(cfg["request_timeout_seconds"]))
        checks: dict[str, Any] = {}
        ok_any = False

        if cfg["enable_wikidata"]:
            try:
                resp = client.get_json("https://www.wikidata.org/w/api.php?action=query&meta=siteinfo&format=json")
                checks["wikidata"] = {"ok": resp.status == 200, "status": resp.status}
                ok_any = ok_any or (resp.status == 200)
            except Exception as exc:
                checks["wikidata"] = {"ok": False, "error": str(exc)}

        if cfg["enable_anilist"]:
            try:
                resp = client.post_json("https://graphql.anilist.co/", {"query": "query { Media(id: 1) { id } }"})
                checks["anilist"] = {"ok": resp.status == 200, "status": resp.status}
                ok_any = ok_any or (resp.status == 200)
            except Exception as exc:
                checks["anilist"] = {"ok": False, "error": str(exc)}

        if cfg["enable_wikimedia"]:
            try:
                resp = client.get_json("https://api.wikimedia.org/core/v1/wikipedia/en/page/Main_Page/bare")
                checks["wikimedia"] = {"ok": resp.status == 200, "status": resp.status}
                ok_any = ok_any or (resp.status == 200)
            except Exception as exc:
                checks["wikimedia"] = {"ok": False, "error": str(exc)}

        if cfg["enable_tmdb"]:
            tmdb_key = str(sec.get("tmdb_api_key") or "").strip()
            if not tmdb_key:
                checks["tmdb"] = {"ok": False, "error": "TMDB API key not configured"}
            else:
                try:
                    res = fetch_tmdb_raw(client, {"media_kind": "movie", "tmdb_id": 603}, api_key=tmdb_key)
                    checks["tmdb"] = {"ok": bool(res.get("found")), "warnings": res.get("warnings") or []}
                    ok_any = ok_any or bool(res.get("found"))
                except Exception as exc:
                    checks["tmdb"] = {"ok": False, "error": str(exc)}

        if not checks:
            return {"ok": True, "message": "No external sources enabled", "checks": checks}
        return {
            "ok": ok_any and all(c.get("ok") for c in checks.values()),
            "checks": checks,
        }

    def _status_payload(self, config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        cfg = self._normalize_config(config)
        sec = secrets or {}
        tmdb_configured = bool(cfg["enable_tmdb"] and str(sec.get("tmdb_api_key") or "").strip())
        embed_configured = bool(cfg["embed_provider"] != "none" and str(sec.get("embed_api_key") or "").strip())
        return {
            "ok": True,
            "plugin_id": PLUGIN_ID,
            "version": PLUGIN_VERSION,
            "sources": {
                "wikidata": cfg["enable_wikidata"],
                "thesportsdb": cfg["enable_thesportsdb"],
                "anilist": cfg["enable_anilist"],
                "wikimedia": cfg["enable_wikimedia"],
                "glossary": cfg["enable_glossary"],
                "tmdb": tmdb_configured,
            },
            "tmdb_configured": tmdb_configured,
            "embed_configured": embed_configured,
            "embed_provider": cfg["embed_provider"],
            "embed_model": cfg["embed_model"],
            "embed_dimensions": cfg["embed_dimensions"],
        }

    def fetch_bundle(
        self,
        media_identity: dict[str, Any],
        target_lang: str,
        options: dict[str, Any] | None = None,
        *,
        config: dict[str, Any] | None = None,
        secrets: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch external facts from requested enabled sources and return bazarr.context_facts.v1 bundle."""
        opts = dict(options or {})
        cfg = self._normalize_config(config if config is not None else opts.get("config"))
        sec = secrets or {}
        client = self._client(timeout=float(cfg["request_timeout_seconds"]))

        raw_mtype = str(media_identity.get("media_type") or media_identity.get("type") or "").strip().lower()
        raw_skind = str(media_identity.get("source_kind") or "").strip().lower()
        is_sports = (
            raw_mtype in ("sports", "sports_event")
            or raw_skind in ("league", "sports_event")
            or str(media_identity.get("title_key") or "").startswith("sports:")
        )

        requested_sources = opts.get("sources")
        if requested_sources is None:
            requested_sources = []
            if cfg["enable_wikidata"]:
                requested_sources.append("wikidata")
            if is_sports:
                if cfg["enable_thesportsdb"]:
                    requested_sources.append("thesportsdb")
            else:
                if cfg["enable_anilist"]:
                    requested_sources.append("anilist")
                if cfg["enable_tmdb"] and str(sec.get("tmdb_api_key") or "").strip():
                    requested_sources.append("tmdb")
            if cfg["enable_wikimedia"] and opts.get("include_wikimedia_prose", False):
                requested_sources.append("wikimedia")
        requested_set = {str(s).strip().lower() for s in requested_sources}
        if is_sports:
            requested_set.discard("anilist")
            requested_set.discard("tmdb")

        source_lang = str(
            opts.get("source_lang")
            or media_identity.get("original_language")
            or media_identity.get("original_lang")
            or "en"
        )
        raw_season = opts.get("season") if opts.get("season") is not None else media_identity.get("season")
        season: int | None = None
        if isinstance(raw_season, int) and not isinstance(raw_season, bool) and raw_season > 0:
            season = raw_season
        elif isinstance(raw_season, str) and raw_season.strip():
            s_digits = raw_season.strip()
            if s_digits.isdigit() and int(s_digits) > 0:
                season = int(s_digits)
            else:
                import re
                m_yr = re.search(r"\b(19\d{2}|20\d{2}|2100)\b", s_digits)
                if m_yr:
                    season = int(m_yr.group(1))

        all_entities: list[dict[str, Any]] = []
        all_glossary: list[dict[str, Any]] = []
        all_cards: list[dict[str, Any]] = []
        all_raw_sections: list[dict[str, Any]] = []
        all_bindings: list[dict[str, Any]] = []
        all_warnings: list[str] = []
        fuzzy_candidates: list[dict[str, Any]] = []
        sources_used: list[str] = []
        licenses: set[str] = set()
        external_url = ""
        sitelinks: dict[str, str] = {}
        wikidata_anilist_id: int | None = None
        tmdb_bundle: dict[str, Any] | None = None

        # 1. Wikidata (also feeds deterministic Wikipedia sitelinks and AniList P8729 ID).
        need_wikidata = ("wikidata" in requested_set and cfg["enable_wikidata"]) or (
            "wikimedia" in requested_set
            and (cfg["enable_wikimedia"] or opts.get("include_wikimedia_prose", False))
            and not opts.get("sitelink_title")
        )
        if need_wikidata:
            try:
                wd = (
                    fetch_wikidata_sports(client, media_identity, source_lang=source_lang, target_lang=target_lang, season=season)
                    if is_sports
                    else fetch_wikidata(
                        client,
                        media_identity,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        confirm_fuzzy=bool(opts.get("confirm_fuzzy", False)),
                        wikidata_qid=str(opts.get("wikidata_qid") or media_identity.get("wikidata_qid") or "").strip(),
                    )
                )
                if wd.get("fuzzy_candidates"):
                    fuzzy_candidates.extend(wd["fuzzy_candidates"])
                if wd.get("found"):
                    sources_used.append("wikidata")
                    licenses.add("CC0 1.0")
                    qid = str(wd.get("qid") or "")
                    if qid and not external_url:
                        external_url = f"https://www.wikidata.org/wiki/{qid}"
                    sitelinks.update(wd.get("sitelinks") or {})
                    all_bindings.extend(wd.get("external_bindings") or [])
                    for b in wd.get("external_bindings") or []:
                        if b.get("provider") == "anilist" and str(b.get("external_id") or "").isdigit():
                            wikidata_anilist_id = int(b["external_id"])
                    if "wikidata" in requested_set:
                        for e in wd.get("entities") or []:
                            all_entities.append({
                                "name": e["canonical_name"],
                                "entity_type": e.get("entity_type", "other"),
                                "gender": _normalize_gender(e.get("gender")),
                                "role": "",
                                "short_desc": "",
                                "prominence": float(e.get("prominence") or 0.0),
                                "season": int(e.get("season") or 0),
                                "trust_tier": "external_structured",
                                "aliases": e.get("aliases") or [],
                                "source_kind": "wikidata",
                                "license_info": "CC0 1.0",
                            })
                        all_glossary.extend(wd.get("glossary") or [])
                all_warnings.extend(wd.get("warnings") or [])
            except RateLimitedError as exc:
                all_warnings.append(f"wikidata_rate_limited:{exc.retry_after}")
            except SourceHttpError as exc:
                all_warnings.append(f"wikidata_error:{exc}")

        # 1b. TheSportsDB (sports leagues, teams, alternate names, and stadiums).
        tsdb_matched_teams: list[str] = []
        tsdb_player_counts: dict[str, int] = {}
        raw_event_title = str(opts.get("event_title") or media_identity.get("event_title") or "").strip()
        if not raw_event_title:
            _raw_title = str(media_identity.get("title") or "").strip()
            if _extract_matchup_teams(_raw_title):
                raw_event_title = _raw_title
        if "thesportsdb" in requested_set and cfg["enable_thesportsdb"]:
            tsdb_key = str(sec.get("thesportsdb_api_key") or "").strip()
            try:
                tsdb = fetch_thesportsdb(
                    client,
                    media_identity,
                    api_key=tsdb_key,
                    season=season,
                    event_title=raw_event_title,
                )
                if tsdb.get("found"):
                    sources_used.append("thesportsdb")
                    licenses.add("TheSportsDB API")
                    if not external_url and tsdb.get("external_url"):
                        external_url = tsdb["external_url"]
                    all_entities.extend(tsdb.get("entities") or [])
                    all_cards.extend(tsdb.get("fact_cards") or [])
                tsdb_matched_teams = list(tsdb.get("matched_teams") or [])
                tsdb_player_counts = dict(tsdb.get("matched_player_counts") or {})
                all_warnings.extend(tsdb.get("warnings") or [])
            except RateLimitedError as exc:
                all_warnings.append(f"thesportsdb_rate_limited:{exc.retry_after}")
            except SourceHttpError as exc:
                all_warnings.append(f"thesportsdb_error:{exc}")

        # 1c. Universal free sports roster, season grid, combat card, and individual matchup fallback
        #     on existing allowed origins (api.wikimedia.org, www.wikidata.org, www.thesportsdb.com).
        roster_source_enabled = (
            ("thesportsdb" in requested_set and cfg["enable_thesportsdb"])
            or ("wikimedia" in requested_set and (cfg["enable_wikimedia"] or opts.get("include_wikimedia_prose", False)))
            or ("wikidata" in requested_set and cfg["enable_wikidata"])
        )
        if is_sports and roster_source_enabled:
            sport_str = str(media_identity.get("sport") or media_identity.get("title") or "")
            league_title_str = str(media_identity.get("title") or "").strip()
            existing_names = {str(e.get("name") or "").strip().lower() for e in all_entities}
            added_wm_entities = 0
            found_matchup_rosters = False

            def _merge_entities(items: list[dict[str, Any]], *, count_wm: bool = True) -> int:
                nonlocal added_wm_entities
                added_here = 0
                for pe in items or ():
                    pname_low = str(pe.get("name") or "").strip().lower()
                    if pname_low and pname_low not in existing_names:
                        existing_names.add(pname_low)
                        all_entities.append(pe)
                        added_here += 1
                        if count_wm:
                            added_wm_entities += 1
                return added_here

            # 1c-i. Combat sports event cards FIRST (UFC / Bellator / PFL / Boxing / Wrestling) so fighter surnames
            #       never trigger team-club lookups.
            is_indiv_or_combat = is_individual_or_combat_sport(sport_str, league_title_str, raw_event_title)
            if raw_event_title:
                extracted_sides = _extract_matchup_teams(raw_event_title, league_title_str)
                if is_indiv_or_combat:
                    try:
                        combat_res = fetch_wikimedia_combat_card(
                            client,
                            raw_event_title,
                            season=season,
                            sport=sport_str,
                        )
                        if combat_res.get("found"):
                            _merge_entities(combat_res.get("entities") or [])
                            found_matchup_rosters = True
                        all_warnings.extend(combat_res.get("warnings") or [])
                    except RateLimitedError as exc:
                        all_warnings.append(f"wikimedia_roster_rate_limited:{exc.retry_after}")
                    except SourceHttpError as exc:
                        all_warnings.append(f"wikimedia_roster_error:{exc}")

                # 1c-ii. Team-vs-team matchup rosters (skipped for combat/individual sports).
                if not is_indiv_or_combat:
                    candidate_teams = list(tsdb_matched_teams[:2])
                    if len(candidate_teams) < 2:
                        seen_ct = {t.lower() for t in candidate_teams}
                        for m_team in extracted_sides:
                            if m_team.lower() not in seen_ct and not any(
                                m_team.lower() in existing or existing in m_team.lower()
                                for existing in seen_ct
                            ):
                                candidate_teams.append(m_team)
                                seen_ct.add(m_team.lower())
                                if len(candidate_teams) >= 2:
                                    break
                    teams_needing_rosters = [
                        t for t in candidate_teams[:2] if tsdb_player_counts.get(t, 0) <= 10
                    ]
                    if teams_needing_rosters:
                        try:
                            wm_rosters = fetch_wikimedia_sports_rosters(
                                client,
                                teams_needing_rosters,
                                season=season,
                                sport=sport_str,
                                preferred_lang=target_lang or source_lang,
                                allow_wikidata=cfg["enable_wikidata"],
                            )
                            if wm_rosters.get("found"):
                                _merge_entities(wm_rosters.get("entities") or [])
                                found_matchup_rosters = True
                            all_warnings.extend(wm_rosters.get("warnings") or [])
                        except RateLimitedError as exc:
                            all_warnings.append(f"wikimedia_roster_rate_limited:{exc.retry_after}")
                        except SourceHttpError as exc:
                            all_warnings.append(f"wikimedia_roster_error:{exc}")

                # 1c-iii. Individual 1-on-1 matchups (Tennis, Boxing, MMA, Darts) via TheSportsDB + Wikidata fallback.
                if extracted_sides and not tsdb_matched_teams and not found_matchup_rosters:
                    ind_ents: list[dict[str, Any]] = []
                    if "thesportsdb" in requested_set and cfg["enable_thesportsdb"]:
                        tsdb_key_ind = str(sec.get("thesportsdb_api_key") or "").strip()
                        ind_ents = fetch_thesportsdb_individual_matchup(
                            client,
                            extracted_sides,
                            api_key=tsdb_key_ind,
                            sport=sport_str,
                            season=season,
                        )
                        if ind_ents:
                            _merge_entities(ind_ents, count_wm=False)
                            if "thesportsdb" not in sources_used:
                                sources_used.append("thesportsdb")
                                licenses.add("TheSportsDB API")
                            found_matchup_rosters = True
                    if len(ind_ents) < len(extracted_sides) and (
                        "wikidata" in requested_set and cfg["enable_wikidata"]
                    ):
                        wd_ind = resolve_wikidata_individual_athletes(
                            client,
                            extracted_sides,
                            sport=sport_str,
                            season=season,
                        )
                        if wd_ind:
                            _merge_entities(wd_ind, count_wm=False)
                            if "wikidata" not in sources_used:
                                sources_used.append("wikidata")
                                licenses.add("CC0 1.0")
                            found_matchup_rosters = True

            # 1c-iv. Season-level championship grid (Motorsport F1/F2/F3/F4/MotoGP/IndyCar/WEC/WRC, Cycling, Tournaments)
            #        when this is not a resolved team matchup and fewer than 10 athletes were gathered so far.
            athlete_count = sum(1 for e in all_entities if e.get("entity_type") == "athlete")
            if league_title_str and not found_matchup_rosters and not tsdb_matched_teams and athlete_count < 10:
                try:
                    grid_res = fetch_wikimedia_season_grid(
                        client,
                        league_title_str,
                        season=season,
                        sport=sport_str,
                        sitelink_en=str(sitelinks.get("en") or ""),
                        allow_wikidata=cfg["enable_wikidata"],
                    )
                    if grid_res.get("found"):
                        _merge_entities(grid_res.get("entities") or [])
                    all_warnings.extend(grid_res.get("warnings") or [])
                except RateLimitedError as exc:
                    all_warnings.append(f"wikimedia_roster_rate_limited:{exc.retry_after}")
                except SourceHttpError as exc:
                    all_warnings.append(f"wikimedia_roster_error:{exc}")

            if added_wm_entities > 0:
                licenses.add("CC BY-SA 4.0")
                if "wikimedia_roster" not in sources_used:
                    sources_used.append("wikimedia_roster")

        # 2. AniList GraphQL (anime characters + native/romaji/non-spoiler aliases + season bindings).
        if "anilist" in requested_set and cfg["enable_anilist"]:
            anilist_id = opts.get("anilist_id") or media_identity.get("anilist_id") or wikidata_anilist_id
            try:
                al = fetch_anilist(
                    client,
                    media_identity,
                    anilist_id=int(anilist_id) if anilist_id else None,
                    season=int(season) if season is not None else None,
                    confirm_fuzzy=bool(opts.get("confirm_fuzzy", False)),
                )
                if al.get("found"):
                    sources_used.append("anilist")
                    licenses.add("AniList API")
                    if not external_url and al.get("anilist_id"):
                        external_url = f"https://anilist.co/anime/{al['anilist_id']}"
                    all_bindings.extend(al.get("external_bindings") or [])
                    for e in al.get("entities") or []:
                        all_entities.append({
                            "name": e["canonical_name"],
                            "entity_type": "person",
                            "gender": _normalize_gender(e.get("gender")),
                            "role": e.get("role", ""),
                            "short_desc": "",
                            "prominence": e.get("prominence", 10.0),
                            "trust_tier": "external_structured",
                            "aliases": e.get("aliases") or [],
                            "source_kind": "anilist",
                            "license_info": "AniList API",
                        })
                fuzzy_candidates.extend(al.get("fuzzy_candidates") or [])
                all_warnings.extend(al.get("warnings") or [])
            except RateLimitedError as exc:
                all_warnings.append(f"anilist_rate_limited:{exc.retry_after}")
            except SourceHttpError as exc:
                all_warnings.append(f"anilist_error:{exc}")

        # 3. Wikimedia REST (explicitly opt-in, resolved via Wikidata sitelink only, diegetic sections only).
        if "wikimedia" in requested_set and (cfg["enable_wikimedia"] or opts.get("include_wikimedia_prose", False)):
            wiki_lang = str(opts.get("wiki_lang") or "").strip().lower().split("-", 1)[0]
            sitelink_title = str(opts.get("sitelink_title") or "").strip()
            if sitelink_title:
                wiki_lang = wiki_lang or "en"
            else:
                src_base = str(source_lang or "").strip().lower().split("-", 1)[0]
                tgt_base = str(target_lang or "").strip().lower().split("-", 1)[0]
                candidate_langs: list[str] = []
                for cand in (wiki_lang, "en", src_base, tgt_base):
                    if cand and cand != "auto" and cand not in candidate_langs:
                        candidate_langs.append(cand)
                wiki_lang = ""
                for cand in candidate_langs:
                    if sitelinks.get(cand):
                        wiki_lang = cand
                        sitelink_title = str(sitelinks[cand]).strip()
                        break
                if not sitelink_title:
                    for sl_lang, sl_title in sitelinks.items():
                        if sl_lang and str(sl_title or "").strip():
                            wiki_lang = str(sl_lang).strip().lower()
                            sitelink_title = str(sl_title).strip()
                            break
                wiki_lang = wiki_lang or "en"
            if not sitelink_title:
                all_warnings.append("wikimedia_skipped_no_wikidata_sitelink")
            else:
                try:
                    wm = fetch_wikimedia_prose(client, sitelink_title, wiki_lang=wiki_lang)
                    if wm.get("found"):
                        sources_used.append("wikimedia")
                        licenses.add("CC BY-SA 4.0")
                        if wm.get("external_url"):
                            external_url = wm["external_url"]
                        all_entities.extend(wm.get("entities") or [])
                        all_cards.extend(wm.get("fact_cards") or [])
                        all_raw_sections.extend(wm.get("prose_sections") or [])
                    all_warnings.extend(wm.get("warnings") or [])
                except RateLimitedError as exc:
                    all_warnings.append(f"wikimedia_rate_limited:{exc.retry_after}")
                except SourceHttpError as exc:
                    all_warnings.append(f"wikimedia_error:{exc}")

        # 3b. Wikipedia Glossary (Terminology) + batched Wikidata CC0 multilingual labels (strictly quarantined).
        if "glossary" in requested_set and cfg["enable_glossary"]:
            try:
                gl_max = int(opts.get("max_glossary_terms") or 25)
                gl_res = fetch_external_glossary(
                    client,
                    media_identity,
                    source_lang=source_lang,
                    target_lang=target_lang,
                    max_terms=gl_max,
                )
                if gl_res.get("found"):
                    sources_used.append("glossary")
                    licenses.add("CC BY-SA 4.0")
                    licenses.add("CC0 1.0")
                    if not external_url and gl_res.get("external_url"):
                        external_url = gl_res["external_url"]
                    all_glossary.extend(gl_res.get("glossary") or [])
                all_warnings.extend(gl_res.get("warnings") or [])
            except RateLimitedError as exc:
                all_warnings.append(f"glossary_rate_limited:{exc.retry_after}")
            except SourceHttpError as exc:
                all_warnings.append(f"glossary_error:{exc}")

        # 4. Optional TMDB structured cast and external IDs (only when configured with user's TMDB key).
        if "tmdb" in requested_set and cfg["enable_tmdb"]:
            tmdb_key = str(sec.get("tmdb_api_key") or "").strip()
            if not tmdb_key:
                all_warnings.append("tmdb_api_key_missing")
            else:
                try:
                    tm = fetch_tmdb_raw(client, media_identity, api_key=tmdb_key, target_lang=target_lang)
                    if tm.get("found"):
                        sources_used.append("tmdb")
                        licenses.add("TMDB API Terms")
                        if not external_url and tm.get("external_url"):
                            external_url = tm["external_url"]
                        all_bindings.extend(tm.get("external_bindings") or [])
                        tmdb_bundle = {
                            "tmdb_id": tm.get("tmdb_id"),
                            "media_kind": tm.get("media_kind"),
                            "raw_payload": tm.get("raw_payload"),
                            "localized_payload": tm.get("localized_payload"),
                        }
                    all_warnings.extend(tm.get("warnings") or [])
                except RateLimitedError as exc:
                    all_warnings.append(f"tmdb_rate_limited:{exc.retry_after}")
                except SourceHttpError as exc:
                    all_warnings.append(f"tmdb_error:{exc}")

        content_digest = hashlib.sha256(
            json.dumps(
                {"entities": all_entities, "glossary": all_glossary, "fact_cards": all_cards},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        source_kind = "+".join(sources_used) if sources_used else "context_sources"
        bundle: dict[str, Any] = {
            "schema": EXTERNAL_FACT_BUNDLE_SCHEMA,
            "title_key": str(media_identity.get("title_key") or ""),
            "media": dict(media_identity),
            "source": {
                "source_kind": source_kind,
                "source_id": PLUGIN_ID,
                "external_url": external_url,
                "fetched_at": _now_iso(),
                "content_sha256": content_digest,
                "license": ", ".join(sorted(licenses)),
                "attribution": f"Fetched via {PLUGIN_ID} ({source_kind})",
            },
            "entities": all_entities,
            "glossary": all_glossary,
            "relationships": [],
            "fact_cards": all_cards,
            "raw_sections": all_raw_sections,
            "external_bindings": all_bindings,
            "warnings": sorted(set(all_warnings)),
            "sources_used": sources_used,
            "fuzzy_candidates": fuzzy_candidates,
        }
        if tmdb_bundle is not None:
            bundle["tmdb"] = tmdb_bundle
        return bundle

    def embed_texts(
        self,
        texts: list[str],
        *,
        config: dict[str, Any] | None = None,
        secrets: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute optional dense embeddings via an allowlisted official API."""
        cfg = self._normalize_config(config)
        sec = secrets or {}
        opts = dict(options or {})
        client = self._client(timeout=float(cfg["request_timeout_seconds"]))
        try:
            return fetch_embeddings(
                client,
                texts,
                provider=str(opts.get("provider") or cfg["embed_provider"]),
                api_key=str(sec.get("embed_api_key") or ""),
                model=str(opts.get("model") or cfg["embed_model"]),
                dimensions=int(opts.get("dimensions") or cfg["embed_dimensions"]),
            )
        except RateLimitedError as exc:
            return {"available": False, "reason": f"embed_rate_limited:{exc.retry_after}", "vectors": []}
        except SourceHttpError as exc:
            return {"available": False, "reason": f"embed_error:{exc}", "vectors": []}

    def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Public cross-plugin RPC entry point invoked via host.plugins.v1."""
        del ctx
        req = dict(request or {})
        cfg = req.get("config") if isinstance(req.get("config"), dict) else {}
        sec = req.get("secrets") if isinstance(req.get("secrets"), dict) else {}
        op = str(req.get("op") or "fetch").strip().lower()

        if op == "status":
            return self._status_payload(cfg, sec)
        if op == "fetch":
            media = req.get("media") or req.get("media_identity") or {}
            target_lang = str(req.get("target_lang") or "en")
            opts = req.get("options") if isinstance(req.get("options"), dict) else {}
            return self.fetch_bundle(media, target_lang, opts, config=cfg, secrets=sec)
        if op == "embed":
            texts = req.get("texts") if isinstance(req.get("texts"), list) else []
            opts = req.get("options") if isinstance(req.get("options"), dict) else {}
            return self.embed_texts([str(t) for t in texts], config=cfg, secrets=sec, options=opts)
        raise PluginError(INVALID_CONFIG, f"Unsupported context_sources op '{op}'.")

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
        del ctx, target
        p = dict(params or {})
        act = str(action or p.get("op") or "status").strip().lower()
        if act == "status":
            return self._status_payload(config, secrets)
        if act == "fetch":
            return self.fetch_bundle(
                p.get("media") or p.get("media_identity") or {},
                str(p.get("target_lang") or "en"),
                p.get("options") if isinstance(p.get("options"), dict) else p,
                config=config,
                secrets=secrets,
            )
        if act == "embed":
            return self.embed_texts(
                [str(t) for t in (p.get("texts") or [])],
                config=config,
                secrets=secrets,
                options=p,
            )
        raise PluginError(INVALID_CONFIG, f"Unsupported action '{act}'.")

    def on_task(self, task_id: str, config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del task_id, config, secrets, ctx
        return {"ok": True, "skipped": True}

    def on_event(self, event: dict[str, Any], config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del event, config, secrets, ctx
        return {"ok": True, "skipped": True}

    def on_webhook(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        del request, ctx
        return {"status": 404, "body": {"error": "Webhooks are not enabled."}}
