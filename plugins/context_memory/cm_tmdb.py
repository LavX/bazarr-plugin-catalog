"""TMDB character-name cleaning and raw bundle parsing (runs inside context_memory plugin)."""

from __future__ import annotations

import re
from typing import Any

_TMDB_GENDER_MAP = {1: "female", 2: "male", 3: "non_binary"}
_PAREN_RE = re.compile(r"\([^)]*\)")
_WS_RE = re.compile(r"\s+")
_GENERIC_EXTRA_RE = re.compile(
    r"^(?:"
    r"(?:young|old|elderly|tall|short|angry|drunk|dead|injured|wounded|first|second|third|"
    r"lead|head|chief|senior|junior|male|female|unnamed|uncredited|additional)\s+"
    r")?"
    r"(?:"
    r"self|himself|herself|themselves|narrator|announcer|voice|voices|additional\s+voices|"
    r"extra|extras|crowd|bystander|pedestrian|passerby|customer|patron|guest|visitor|"
    r"man|woman|boy|girl|kid|child|baby|teen|teenager|guy|lady|person|stranger|"
    r"guard|security\s+guard|bodyguard|soldier|trooper|marine|officer|police|police\s+officer|"
    r"cop|detective|agent|fed|swat|sheriff|deputy|warden|prisoner|inmate|"
    r"waiter|waitress|bartender|barista|server|hostess|chef|cook|cashier|clerk|"
    r"driver|taxi\s+driver|cab\s+driver|chauffeur|pilot|captain|crew|crew\s+member|"
    r"doctor|nurse|paramedic|emt|medic|surgeon|patient|orderly|"
    r"reporter|journalist|anchor|news\s+anchor|interviewer|cameraman|photographer|"
    r"teacher|professor|student|principal|coach|referee|umpire|"
    r"lawyer|attorney|judge|bailiff|juror|prosecutor|"
    r"secretary|receptionist|assistant|intern|manager|executive|worker|technician|scientist|"
    r"thug|henchman|goon|gangster|mercenary|assassin|bandit|pirate|cultist|minion|"
    r"priest|minister|pastor|monk|nun|vendor|shopkeeper|merchant|farmer|villager|citizen|"
    r"dancer|singer|musician|performer|actor|actress|model|host|contestant"
    r")"
    r"(?:\s*(?:#|no\.?|number)?\s*\d+)?$",
    re.IGNORECASE,
)


def clean_tmdb_character_name(raw: Any) -> tuple[str | None, list[str]]:
    """Deterministically clean a TMDB character string into (primary_name, aliases).

    Splits '/' aliases, strips parentheticals like '(voice)' or '(uncredited)',
    and drops generic unnamed extras such as 'Guard #2', 'Waitress', or 'Self'.
    """
    if not isinstance(raw, str):
        return None, []
    parts = [segment.strip() for segment in raw.split("/")]
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in parts:
        text = _PAREN_RE.sub(" ", part)
        text = text.strip(" \t\r\n\"'-,;:")
        text = _WS_RE.sub(" ", text).strip()
        if not text or len(text) > 80:
            continue
        if _GENERIC_EXTRA_RE.match(text):
            continue
        low = text.lower()
        if low in seen:
            continue
        seen.add(low)
        cleaned.append(text)
    if not cleaned:
        return None, []
    return cleaned[0], cleaned[1:]


def extract_clean_cast(
    cast_rows: Any, *, limit: int = 35, aggregate: bool = False
) -> list[dict[str, Any]]:
    """Clean, deduplicate, rank, and cap raw TMDB cast or aggregate_credits rows."""
    if not isinstance(cast_rows, list):
        return []
    cap = max(1, min(int(limit), 40))
    ranked: list[tuple[tuple[int, int], dict[str, Any]]] = []
    seen_names: set[str] = set()
    for idx, row in enumerate(cast_rows):
        if not isinstance(row, dict):
            continue
        raw_characters: list[str] = []
        episode_count = 0
        if aggregate:
            roles = row.get("roles")
            if isinstance(roles, list):
                for role in roles:
                    if isinstance(role, dict):
                        char = role.get("character")
                        if isinstance(char, str) and char.strip():
                            raw_characters.append(char.strip())
                        ep_cnt = role.get("episode_count")
                        if isinstance(ep_cnt, int) and ep_cnt > 0:
                            episode_count += ep_cnt
            total_ep = row.get("total_episode_count")
            if isinstance(total_ep, int) and total_ep > episode_count:
                episode_count = total_ep
        else:
            char = row.get("character")
            if isinstance(char, str) and char.strip():
                raw_characters.append(char.strip())

        if not raw_characters:
            continue

        primary: str | None = None
        aliases: list[str] = []
        alias_seen: set[str] = set()
        for raw_char in raw_characters:
            p, extra = clean_tmdb_character_name(raw_char)
            if p is None:
                continue
            if primary is None:
                primary = p
                alias_seen.add(p.lower())
            elif p.lower() not in alias_seen:
                alias_seen.add(p.lower())
                aliases.append(p)
            for al in extra:
                if al.lower() not in alias_seen:
                    alias_seen.add(al.lower())
                    aliases.append(al)

        if primary is None or primary.lower() in seen_names:
            continue
        seen_names.add(primary.lower())

        order_val = row.get("order")
        order = order_val if isinstance(order_val, int) and order_val >= 0 else 10000 + idx
        raw_gender = row.get("gender")
        gender = _TMDB_GENDER_MAP.get(raw_gender, "") if isinstance(raw_gender, int) else ""
        sort_key = (-episode_count, order) if aggregate else (0, order)
        prominence = float(episode_count) if (aggregate and episode_count > 0) else max(1.0, 50.0 - order)
        entry: dict[str, Any] = {
            "name": primary,
            "entity_type": "person",
            "aliases": aliases,
            "gender": gender,
            "role": "main" if (order < 6 or episode_count >= 5) else "supporting",
            "prominence": prominence,
        }
        if aggregate:
            entry["episode_count"] = episode_count
        ranked.append((sort_key, entry))

    ranked.sort(key=lambda item: item[0])
    return [item[1] for item in ranked[:cap]]


def parse_raw_tmdb_response(
    raw_resp: dict[str, Any],
    *,
    media_type: str = "movie",
    max_season: int | None = None,
    cast_limit: int = 35,
) -> dict[str, Any]:
    """Normalize a raw host.tmdb_metadata.v1 reply into {entities, episodes, localized_title, external_ids}.

    Supports both nested {details, localized_details, seasons} and flat raw TMDB payloads.
    """
    if not isinstance(raw_resp, dict):
        return {"entities": [], "episodes": [], "localized_title": "", "external_ids": {}}

    # Accept pre-cleaned bundles transparently too.
    if "entities" in raw_resp and isinstance(raw_resp["entities"], list):
        return {
            "entities": list(raw_resp["entities"]),
            "episodes": list(raw_resp.get("episodes") or []),
            "localized_title": str(raw_resp.get("localized_title") or ""),
            "external_ids": dict(raw_resp.get("external_ids") or {}),
        }

    details = raw_resp.get("details") if isinstance(raw_resp.get("details"), dict) else raw_resp
    localized = raw_resp.get("localized_details") if isinstance(raw_resp.get("localized_details"), dict) else details
    is_tv = str(media_type).lower() in ("series", "episode", "show", "tv") or "aggregate_credits" in details

    if is_tv:
        agg = details.get("aggregate_credits") if isinstance(details.get("aggregate_credits"), dict) else {}
        cast_rows = agg.get("cast")
        if not isinstance(cast_rows, list) and isinstance(details.get("credits"), dict):
            cast_rows = details["credits"].get("cast")
        entities = extract_clean_cast(cast_rows, limit=cast_limit, aggregate=bool(agg.get("cast")))
        localized_title = str(localized.get("name") or localized.get("title") or "").strip()
    else:
        credits_obj = details.get("credits") if isinstance(details.get("credits"), dict) else {}
        entities = extract_clean_cast(credits_obj.get("cast"), limit=cast_limit, aggregate=False)
        localized_title = str(localized.get("title") or localized.get("name") or "").strip()

    ext_raw = details.get("external_ids") if isinstance(details.get("external_ids"), dict) else {}
    external_ids: dict[str, Any] = {}
    for k in ("imdb_id", "tvdb_id", "wikidata_id"):
        val = ext_raw.get(k) or (details.get(k) if k == "imdb_id" else None)
        if val:
            external_ids[k] = val

    episodes: list[dict[str, Any]] = []
    season_cap = int(max_season) if isinstance(max_season, int) and max_season > 0 else None
    raw_seasons = raw_resp.get("seasons") if isinstance(raw_resp.get("seasons"), list) else []
    for s_obj in raw_seasons:
        if not isinstance(s_obj, dict):
            continue
        s_num = s_obj.get("season_number") if s_obj.get("season_number") is not None else s_obj.get("season")
        if not isinstance(s_num, int) or s_num <= 0:
            continue
        if season_cap is not None and s_num > season_cap:
            continue
        for ep in s_obj.get("episodes") or []:
            if not isinstance(ep, dict):
                continue
            ep_num = ep.get("episode_number") if ep.get("episode_number") is not None else ep.get("episode")
            if not isinstance(ep_num, int) or ep_num < 1:
                continue
            episodes.append({
                "season": s_num,
                "episode": ep_num,
                "title": str(ep.get("name") or ep.get("title") or "").strip()[:300],
                "overview": str(ep.get("overview") or "").strip()[:600],
            })

    # Also accept pre-flattened raw_resp["episodes"] if present.
    if not episodes and isinstance(raw_resp.get("episodes"), list):
        for ep in raw_resp["episodes"]:
            if not isinstance(ep, dict):
                continue
            s_num = ep.get("season") if ep.get("season") is not None else ep.get("season_number")
            ep_num = ep.get("episode") if ep.get("episode") is not None else ep.get("episode_number")
            if not isinstance(s_num, int) or not isinstance(ep_num, int):
                continue
            if season_cap is not None and s_num > season_cap:
                continue
            episodes.append({
                "season": s_num,
                "episode": ep_num,
                "title": str(ep.get("title") or ep.get("name") or "").strip()[:300],
                "overview": str(ep.get("overview") or "").strip()[:600],
            })

    return {
        "entities": entities,
        "episodes": episodes,
        "localized_title": localized_title,
        "external_ids": external_ids,
    }
