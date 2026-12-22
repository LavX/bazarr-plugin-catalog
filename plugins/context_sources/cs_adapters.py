"""Official API adapters for Wikidata (single-host CirrusSearch+wbgetentities), AniList GraphQL, and Wikimedia REST."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import re
import urllib.parse
from typing import Any

from cs_http import HardenedHttpClient, RateLimitedError, ResponseTooLargeError, SourceHttpError

BUNDLE_SCHEMA = "bazarr.context_facts.v1"

_VALID_WIKI_LANG_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})?$")
_NON_LANG_WIKI_PROJECTS = frozenset({
    "commons", "meta", "species", "wikidata", "mediawiki", "incubator",
    "simple", "outreach", "foundation", "sources", "strategy", "quality",
    "test", "test2",
})

# Wikidata property IDs for exact deterministic ID lookup (zero title ambiguity, zero SPARQL).
WD_PROP_IMDB = "P345"
WD_PROP_TMDB_MOVIE = "P4947"
WD_PROP_TMDB_TV = "P4983"
WD_PROP_TVDB_TV = "P4835"
WD_PROP_CHARACTERS = "P674"
WD_PROP_CAST_MEMBER = "P161"
WD_PROP_CHARACTER_ROLE = "P453"
WD_PROP_BASED_ON = "P144"
WD_PROP_NARRATIVE_LOCATION = "P840"
WD_PROP_UNIVERSE = "P1080"
WD_PROP_SEX_GENDER = "P21"
WD_PROP_ANILIST = "P8729"

_WD_GENDER_MAP = {
    "Q6581097": "male",
    "Q6581072": "female",
    "Q48270": "non_binary",
    "Q1097630": "non_binary",
}

# Non-diegetic Wikipedia sections dropped during ephemeral Stage-1 filtering.
_NON_DIEGETIC_HEADINGS = frozenset({
    "production", "development", "casting", "filming", "music", "soundtrack", "release",
    "marketing", "home media", "reception", "critical reception", "critical response",
    "box office", "ratings", "awards", "accolades", "awards and nominations", "trivia",
    "references", "external links", "see also", "notes", "bibliography", "further reading",
    "behind the scenes", "broadcast", "distribution", "merchandise", "sequel", "spin-off",
})

_DIEGETIC_HEADINGS = frozenset({
    "lead", "premise", "plot", "synopsis", "story", "storyline", "characters",
    "cast", "cast and characters", "main", "recurring", "main cast", "recurring cast",
    "supporting", "supporting cast", "voice cast", "starring",
    "main characters", "recurring characters", "setting",
    "world", "fictional universe", "terminology", "glossary", "factions", "locations",
    "lore", "mythology", "episodes", "summary",
    "history", "rules", "format", "scoring", "points", "racing", "constructors",
    "drivers", "teams", "players", "athletes", "circuits", "venues", "grands prix",
    "cars and technology", "technology", "equipment", "gameplay", "competition",
    "structure", "overview", "background",
})

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WIKI_LINK_RE = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
_WIKI_TEMPLATE_RE = re.compile(r"\{\{[^{}]*\}\}")
_WIKI_REF_RE = re.compile(r"<ref[^>]*>.*?</ref>|<ref[^/]*/\s*>", re.IGNORECASE | re.DOTALL)
_WIKI_HEADING_RE = re.compile(r"^(={2,4})\s*([^=]+?)\s*\1\s*$", re.MULTILINE)
_WS_RE = re.compile(r"\s+")


def _base_lang(code: str | None) -> str:
    if not code:
        return "en"
    low = code.strip().replace("_", "-").lower()
    if low in ("zh-tw", "zh-hant", "zt"):
        return "zh-tw"
    if low in ("zh-cn", "zh-hans", "zh"):
        return "zh"
    if low in ("pt-br", "pb"):
        return "pt"
    if low in ("es-419", "ea"):
        return "es"
    return low.split("-")[0] or "en"


_FILE_BLOCK_START_RE = re.compile(r"\[\[(?:File|Image):", re.IGNORECASE)


def _strip_nested_file_blocks(text: str) -> str:
    """Remove [[File:...]] and [[Image:...]] blocks including arbitrarily nested [[...]] links."""
    out: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _FILE_BLOCK_START_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        i = m.end()
        depth = 1
        while i < n and depth > 0:
            if text[i : i + 2] == "[[":
                depth += 1
                i += 2
            elif text[i : i + 2] == "]]":
                depth -= 1
                i += 2
            else:
                i += 1
        out.append(" ")
        pos = i
    return "".join(out)


def _strip_wiki_markup(text: str) -> str:
    cleaned = _WIKI_REF_RE.sub(" ", text or "")
    # Drop nested [[File:...]] / [[Image:...]] blocks cleanly before unwrapping normal wikilinks.
    cleaned = _strip_nested_file_blocks(cleaned)
    for _ in range(4):
        cleaned = _WIKI_TEMPLATE_RE.sub(" ", cleaned)
    for _ in range(3):
        cleaned = _WIKI_LINK_RE.sub(r"\1", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = cleaned.replace("'''", "").replace("''", "")
    # Drop any residual image caption prefix like "thumb|..."
    cleaned = re.sub(r"\b(?:thumb|left|right|upright(?:=[^|\s]+)?)\|[^.\n]*?(?=\s+[A-Z]|$)", " ", cleaned)
    # Remove any stray unmatched wikilink brackets.
    cleaned = cleaned.replace("[[", "").replace("]]", "")
    return _WS_RE.sub(" ", cleaned).strip()


# ------------------------------------------------------------------ 1. Wikidata (single host www.wikidata.org:443)


def _extract_claim_values(entity: dict[str, Any], prop: str) -> list[str]:
    claims = (entity.get("claims") or {}).get(prop) or []
    out: list[str] = []
    for stmt in claims:
        dv = ((stmt.get("mainsnak") or {}).get("datavalue") or {})
        val = dv.get("value")
        if isinstance(val, str) and val:
            out.append(val)
        elif isinstance(val, dict) and isinstance(val.get("id"), str):
            out.append(val["id"])
    return out


def _is_tv_media(media: dict[str, Any]) -> bool:
    mtype = str(media.get("media_kind") or media.get("media_type") or media.get("type") or "").strip().lower()
    skind = str(media.get("source_kind") or "").strip().lower()
    return mtype in ("series", "episode", "tv") or skind in ("show", "episode")


def fetch_wikidata(
    client: HardenedHttpClient,
    media: dict[str, Any],
    *,
    source_lang: str = "en",
    target_lang: str = "",
    max_linked_entities: int = 30,
    confirm_fuzzy: bool = False,
) -> dict[str, Any]:
    """Resolve Wikidata QID via CirrusSearch haswbstatement and fetch labels/aliases/sitelinks on www.wikidata.org:443."""
    is_tv = _is_tv_media(media)
    imdb_id = str(media.get("imdb_id") or media.get("imdbId") or "").strip()
    tmdb_id = str(media.get("tmdb_id") or media.get("tmdbId") or "").strip()
    tvdb_id = str(media.get("tvdb_id") or media.get("tvdbId") or "").strip()

    probes: list[tuple[str, str]] = []
    if imdb_id:
        probes.append((WD_PROP_IMDB, imdb_id))
    if tmdb_id and tmdb_id != "0":
        probes.append((WD_PROP_TMDB_TV if is_tv else WD_PROP_TMDB_MOVIE, tmdb_id))
    if tvdb_id and tvdb_id != "0" and is_tv:
        probes.append((WD_PROP_TVDB_TV, tvdb_id))

    qid = ""
    qid_verified = True
    wd_fuzzy_candidates: list[dict[str, Any]] = []
    for prop, val in probes:
        query = urllib.parse.urlencode({
            "action": "query",
            "list": "search",
            "srsearch": f"haswbstatement:{prop}={val}",
            "srlimit": "1",
            "format": "json",
        })
        resp = client.get_json(f"https://www.wikidata.org/w/api.php?{query}")
        if resp.status != 200:
            continue
        hits = ((resp.json().get("query") or {}).get("search") or [])
        if hits and isinstance(hits[0].get("title"), str) and hits[0]["title"].startswith("Q"):
            qid = hits[0]["title"]
            break

    if not qid:
        # Fallback to title search via wbsearchentities when media has no external IDs (e.g. local sources).
        raw_title = str(media.get("title") or "").strip()
        raw_orig = str(media.get("original_title") or "").strip()
        low_titles = {t.lower() for t in (raw_title, raw_orig) if t}
        req_year = str(media.get("year") or "").strip()
        if raw_title:
            search_q = urllib.parse.urlencode({
                "action": "wbsearchentities",
                "search": raw_title[:100],
                "language": _base_lang(source_lang),
                "limit": "10",
                "format": "json",
            })
            s_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{search_q}")
            if s_resp.status == 200:
                s_hits = (s_resp.json() or {}).get("search") or []
                wanted_hints = (
                    ("television", "anime", "series", "manga", "tv", "show")
                    if is_tv
                    else ("film", "movie", "television", "anime", "series")
                )
                exact_media_year: str = ""
                exact_media: str = ""
                exact_any: str = ""
                fuzzy_media_hits: list[dict[str, Any]] = []
                for hit in s_hits:
                    cand_id = str(hit.get("id") or "").strip()
                    if not cand_id.startswith("Q"):
                        continue
                    label_str = str(hit.get("label") or "").strip()
                    label_low = label_str.lower()
                    aliases_raw = hit.get("aliases") or []
                    alias_lows = {str(a).strip().lower() for a in aliases_raw if str(a).strip()}
                    match_text = str((hit.get("match") or {}).get("text") or "").strip().lower()
                    desc_raw = str(hit.get("description") or "").strip()
                    desc = desc_raw.lower()
                    is_exact = bool(low_titles & ({label_low, match_text} | alias_lows))
                    has_media_hint = any(w in desc for w in wanted_hints)
                    has_year_hint = bool(req_year and req_year in desc)
                    if is_exact:
                        if has_media_hint and has_year_hint and not exact_media_year:
                            exact_media_year = cand_id
                        elif has_media_hint and not exact_media:
                            exact_media = cand_id
                        elif not exact_any:
                            exact_any = cand_id
                    elif has_media_hint:
                        fuzzy_media_hits.append({
                            "source": "wikidata",
                            "external_id": cand_id,
                            "title": label_str or cand_id,
                            "description": desc_raw,
                        })

                picked_qid = exact_media_year or exact_media or exact_any
                if picked_qid.startswith("Q"):
                    qid = picked_qid
                elif fuzzy_media_hits:
                    wd_fuzzy_candidates = fuzzy_media_hits[:5]
                    if confirm_fuzzy:
                        qid = str(fuzzy_media_hits[0]["external_id"])
                        qid_verified = False

    if not qid:
        return {
            "source": "wikidata",
            "found": False,
            "entities": [],
            "glossary": [],
            "external_bindings": [],
            "sitelinks": {},
            "fuzzy_candidates": wd_fuzzy_candidates,
            "warnings": (
                ["wikidata_confirmation_required"]
                if wd_fuzzy_candidates
                else ["wikidata_no_exact_id_match"]
            ),
        }

    src_wd = _base_lang(source_lang)
    tgt_wd = _base_lang(target_lang) if target_lang else ""
    langs = "|".join(sorted({x for x in ("en", src_wd, tgt_wd) if x}))

    ent_query = urllib.parse.urlencode({
        "action": "wbgetentities",
        "ids": qid,
        "props": "labels|aliases|claims|sitelinks",
        "languages": langs,
        "format": "json",
    })
    ent_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{ent_query}")
    if ent_resp.status != 200:
        raise SourceHttpError(f"Wikidata wbgetentities failed with HTTP {ent_resp.status}")
    work = ((ent_resp.json().get("entities") or {}).get(qid) or {})

    sitelinks_raw = work.get("sitelinks") or {}
    sitelinks: dict[str, str] = {}
    for wiki_key, info in sitelinks_raw.items():
        if isinstance(info, dict) and wiki_key.endswith("wiki") and info.get("title"):
            lang_code = wiki_key[:-4].replace("_", "-").lower()
            if _VALID_WIKI_LANG_RE.match(lang_code) and lang_code not in _NON_LANG_WIKI_PROJECTS:
                sitelinks[lang_code] = str(info["title"])

    external_bindings: list[dict[str, Any]] = [
        {"provider": "wikidata", "external_id": qid, "season_from": 0, "season_to": 0, "verified": qid_verified}
    ]
    for anilist_val in _extract_claim_values(work, WD_PROP_ANILIST):
        external_bindings.append({
            "provider": "anilist",
            "external_id": anilist_val,
            "season_from": 0,
            "season_to": 0,
            "verified": True,
        })

    # Collect linked characters (P674), cast member character roles (P161 -> qualifier P453),
    # locations (P840), and fictional universe (P1080).
    linked_specs: list[tuple[str, str]] = []
    char_qids: list[str] = []
    seen_char_qids: set[str] = set()
    for cid in _extract_claim_values(work, WD_PROP_CHARACTERS):
        if cid.startswith("Q") and cid not in seen_char_qids:
            seen_char_qids.add(cid)
            char_qids.append(cid)
    for stmt in (work.get("claims") or {}).get(WD_PROP_CAST_MEMBER) or []:
        if not isinstance(stmt, dict):
            continue
        quals = (stmt.get("qualifiers") or {}).get(WD_PROP_CHARACTER_ROLE) or []
        for q_snak in quals:
            if not isinstance(q_snak, dict):
                continue
            q_val = (q_snak.get("datavalue") or {}).get("value")
            if isinstance(q_val, dict) and isinstance(q_val.get("id"), str):
                role_qid = q_val["id"]
                if role_qid.startswith("Q") and role_qid not in seen_char_qids:
                    seen_char_qids.add(role_qid)
                    char_qids.append(role_qid)

    # Secondary lookup: if P674 + P161->P453 yielded < 3 characters, check P144 ("based on") works.
    if len(char_qids) < 3:
        based_on_qids = [b for b in _extract_claim_values(work, WD_PROP_BASED_ON) if b.startswith("Q")][:3]
        if based_on_qids:
            bo_map: dict[str, Any] = {}
            bo_q = urllib.parse.urlencode({
                "action": "wbgetentities",
                "ids": "|".join(based_on_qids),
                "props": "claims",
                "format": "json",
            })
            try:
                bo_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{bo_q}")
                if bo_resp.status == 200:
                    bo_map = bo_resp.json().get("entities") or {}
            except RateLimitedError:
                raise
            except ResponseTooLargeError:
                for b_qid in based_on_qids:
                    try:
                        one_q = urllib.parse.urlencode({
                            "action": "wbgetentities",
                            "ids": b_qid,
                            "props": "claims",
                            "format": "json",
                        })
                        one_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{one_q}")
                        if one_resp.status == 200:
                            bo_map.update(one_resp.json().get("entities") or {})
                    except RateLimitedError:
                        raise
                    except (ResponseTooLargeError, SourceHttpError):
                        continue
            except SourceHttpError:
                bo_map = {}
            for b_qid in based_on_qids:
                b_node = bo_map.get(b_qid) or {}
                for cid in _extract_claim_values(b_node, WD_PROP_CHARACTERS):
                    if cid.startswith("Q") and cid not in seen_char_qids:
                        seen_char_qids.add(cid)
                        char_qids.append(cid)

    loc_qids = [lid for lid in _extract_claim_values(work, WD_PROP_NARRATIVE_LOCATION) if lid.startswith("Q")]
    univ_qids = [uid for uid in _extract_claim_values(work, WD_PROP_UNIVERSE) if uid.startswith("Q")]
    reserved_non_char = min(len(loc_qids) + len(univ_qids), 8)
    char_cap = max(1, max_linked_entities - reserved_non_char)

    for cid in char_qids[:char_cap]:
        linked_specs.append((cid, "person"))
    for lid in loc_qids:
        linked_specs.append((lid, "place"))
    for uid in univ_qids:
        linked_specs.append((uid, "other"))

    dedup_specs: list[tuple[str, str]] = []
    seen_qids: set[str] = set()
    for l_qid, l_type in linked_specs:
        if l_qid.startswith("Q") and l_qid not in seen_qids:
            seen_qids.add(l_qid)
            dedup_specs.append((l_qid, l_type))
            if len(dedup_specs) >= max_linked_entities:
                break

    entities_out: list[dict[str, Any]] = []
    glossary_out: list[dict[str, Any]] = []

    if dedup_specs:
        # 1) Fetch lightweight labels|aliases FIRST in chunks of 15 QIDs (never blows 1 MiB cap).
        linked_map: dict[str, Any] = {}
        for i in range(0, len(dedup_specs), 15):
            chunk_ids = "|".join(q for q, _ in dedup_specs[i : i + 15])
            lbl_q = urllib.parse.urlencode({
                "action": "wbgetentities",
                "ids": chunk_ids,
                "props": "labels|aliases",
                "languages": langs,
                "format": "json",
            })
            try:
                lbl_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{lbl_q}")
                if lbl_resp.status == 200:
                    linked_map.update(lbl_resp.json().get("entities") or {})
            except RateLimitedError:
                raise
            except (ResponseTooLargeError, SourceHttpError):
                continue

        # 2) Fetch claims (P21 gender ONLY) strictly for person QIDs in chunks of 5, with per-QID fallback.
        person_qids = [q for q, lt in dedup_specs if lt == "person" and q in linked_map]
        person_claims_map: dict[str, Any] = {}
        for i in range(0, len(person_qids), 5):
            p_chunk = person_qids[i : i + 5]
            cl_q = urllib.parse.urlencode({
                "action": "wbgetentities",
                "ids": "|".join(p_chunk),
                "props": "claims",
                "format": "json",
            })
            try:
                cl_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{cl_q}")
                if cl_resp.status == 200:
                    person_claims_map.update(cl_resp.json().get("entities") or {})
            except RateLimitedError:
                raise
            except ResponseTooLargeError:
                for pq in p_chunk:
                    try:
                        one_cl_q = urllib.parse.urlencode({
                            "action": "wbgetentities",
                            "ids": pq,
                            "props": "claims",
                            "format": "json",
                        })
                        one_cl_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{one_cl_q}")
                        if one_cl_resp.status == 200:
                            person_claims_map.update(one_cl_resp.json().get("entities") or {})
                    except RateLimitedError:
                        raise
                    except (ResponseTooLargeError, SourceHttpError):
                        continue
            except SourceHttpError:
                continue

        char_idx = 0
        for l_qid, l_type in dedup_specs:
            node = linked_map.get(l_qid) or {}
            labels = node.get("labels") or {}
            aliases_map = node.get("aliases") or {}
            src_label = (
                (labels.get(src_wd) or {}).get("value")
                or (labels.get("en") or {}).get("value")
                or ""
            )
            if not src_label:
                continue
            gender = ""
            if l_type == "person":
                c_node = person_claims_map.get(l_qid) or node
                for g_qid in _extract_claim_values(c_node, WD_PROP_SEX_GENDER):
                    if g_qid in _WD_GENDER_MAP:
                        gender = _WD_GENDER_MAP[g_qid]
                        break

            alias_items: list[dict[str, Any]] = []
            for l_code, lbl in labels.items():
                if isinstance(lbl, dict) and lbl.get("value"):
                    alias_items.append({"lang": l_code, "surface_form": lbl["value"], "is_canonical": True})
            for l_code, alist in aliases_map.items():
                for a in alist or []:
                    if isinstance(a, dict) and a.get("value"):
                        alias_items.append({"lang": l_code, "surface_form": a["value"], "is_canonical": False})

            if l_type == "person":
                ent_prominence = max(15.0, round(35.0 - char_idx * 1.0, 2))
                char_idx += 1
            else:
                ent_prominence = 10.0

            entities_out.append({
                "canonical_name": src_label,
                "entity_type": l_type,
                "gender": gender,
                "prominence": ent_prominence,
                "trust_tier": "external_structured",
                "origin": "external_structured",
                "source_kind": "wikidata",
                "license_info": "CC0 1.0",
                "aliases": alias_items,
            })
            if tgt_wd and tgt_wd in labels and labels[tgt_wd].get("value"):
                tgt_label = labels[tgt_wd]["value"]
                glossary_out.append({
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "source_term": src_label,
                    "target_term": tgt_label,
                    "dnt": tgt_label.lower() == src_label.lower(),
                    "trust_tier": "candidate",  # Unverified target overrides stay quarantined
                    "origin": "external_structured",
                    "source_kind": "wikidata",
                    "license_info": "CC0 1.0",
                    "note": f"Wikidata {l_qid}",
                })

    return {
        "source": "wikidata",
        "found": True,
        "qid": qid,
        "entities": entities_out,
        "glossary": glossary_out,
        "external_bindings": external_bindings,
        "sitelinks": sitelinks,
        "warnings": [],
    }


# ------------------------------------------------------------------ 2. AniList GraphQL (graphql.anilist.co:443)


_ANILIST_BY_ID_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    id
    seasonYear
    format
    title { romaji english native }
    characters(sort: [ROLE, RELEVANCE], perPage: 40) {
      edges {
        role
        node {
          id
          gender
          name { full native alternative }
        }
      }
    }
  }
}
"""

_ANILIST_SEARCH_QUERY = """
query ($search: String) {
  Page(perPage: 5) {
    media(search: $search, type: ANIME) {
      id
      seasonYear
      format
      episodes
      title { romaji english native }
    }
  }
}
"""


def fetch_anilist(
    client: HardenedHttpClient,
    media: dict[str, Any],
    *,
    anilist_id: int | None = None,
    season: int | None = None,
    confirm_fuzzy: bool = False,
) -> dict[str, Any]:
    """Fetch anime characters (native/romaji/english/non-spoiler alternative) from graphql.anilist.co:443.

    Never auto-ingests fuzzy title matches without explicit user confirmation (returns fuzzy_candidates instead).
    Explicitly excludes AniList's `alternativeSpoiler` field.
    """
    endpoint = "https://graphql.anilist.co/"
    resolved_id = int(anilist_id) if anilist_id else None

    if resolved_id is None:
        title = str(media.get("title") or "").strip()
        if not title:
            return {"source": "anilist", "found": False, "entities": [], "external_bindings": [], "fuzzy_candidates": [], "warnings": ["anilist_missing_title"]}
        resp = client.post_json(endpoint, {"query": _ANILIST_SEARCH_QUERY, "variables": {"search": title}})
        _check_anilist_ratelimit(resp)
        if resp.status != 200:
            raise SourceHttpError(f"AniList search failed with HTTP {resp.status}")
        items = (((resp.json().get("data") or {}).get("Page") or {}).get("media") or [])
        candidates = [
            {
                "anilist_id": item.get("id"),
                "title_romaji": (item.get("title") or {}).get("romaji") or "",
                "title_english": (item.get("title") or {}).get("english") or "",
                "title_native": (item.get("title") or {}).get("native") or "",
                "year": item.get("seasonYear"),
                "format": item.get("format"),
                "episodes": item.get("episodes"),
            }
            for item in items
            if item.get("id")
        ]
        exact_matches = [
            c for c in candidates
            if (
                str(c.get("title_english") or "").strip().lower() == title.lower()
                or str(c.get("title_romaji") or "").strip().lower() == title.lower()
            )
        ]
        exact_match = exact_matches[0] if len(exact_matches) == 1 and len(candidates) == 1 else None
        if (not confirm_fuzzy and exact_match is None) or not candidates:
            return {
                "source": "anilist",
                "found": False,
                "entities": [],
                "external_bindings": [],
                "fuzzy_candidates": candidates,
                "warnings": ["anilist_confirmation_required"] if candidates else ["anilist_no_match"],
            }
        # Pick exact title match if found, otherwise match requested year or top candidate.
        req_year = media.get("year")
        picked = exact_match or candidates[0]
        if req_year:
            for c in candidates:
                if c.get("year") == req_year:
                    picked = c
                    break
        resolved_id = int(picked["anilist_id"])

    resp = client.post_json(endpoint, {"query": _ANILIST_BY_ID_QUERY, "variables": {"id": resolved_id}})
    _check_anilist_ratelimit(resp)
    if resp.status != 200:
        raise SourceHttpError(f"AniList query failed with HTTP {resp.status}")
    m = ((resp.json().get("data") or {}).get("Media") or {})
    if not m:
        return {"source": "anilist", "found": False, "entities": [], "external_bindings": [], "fuzzy_candidates": [], "warnings": ["anilist_not_found"]}

    entities_out: list[dict[str, Any]] = []
    edges = ((m.get("characters") or {}).get("edges") or [])
    for idx, edge in enumerate(edges):
        node = edge.get("node") or {}
        name_obj = node.get("name") or {}
        full_name = str(name_obj.get("full") or "").strip()
        native_name = str(name_obj.get("native") or "").strip()
        if not full_name and not native_name:
            continue
        canonical = full_name or native_name
        role = str(edge.get("role") or "").lower()
        prominence = (100.0 if role == "main" else 40.0) - idx * 0.5
        aliases: list[dict[str, Any]] = []
        if full_name:
            aliases.append({"lang": "en", "surface_form": full_name, "is_canonical": True})
        if native_name:
            aliases.append({"lang": "ja", "surface_form": native_name, "is_canonical": True})
        # Explicitly ONLY use `alternative`, NEVER `alternativeSpoiler`.
        for alt in name_obj.get("alternative") or []:
            if isinstance(alt, str) and alt.strip():
                aliases.append({"lang": "", "surface_form": alt.strip(), "is_canonical": False})

        entities_out.append({
            "canonical_name": canonical,
            "entity_type": "person",
            "gender": str(node.get("gender") or ""),
            "role": role,
            "prominence": max(1.0, prominence),
            "trust_tier": "external_structured",
            "origin": "external_structured",
            "source_kind": "anilist",
            "license_info": "AniList API",
            "aliases": aliases,
        })

    s_num = int(season) if season and season > 0 else 0
    bindings = [{
        "provider": "anilist",
        "external_id": str(resolved_id),
        "season_from": s_num,
        "season_to": s_num,
        "verified": True,
    }]
    return {
        "source": "anilist",
        "found": True,
        "anilist_id": resolved_id,
        "entities": entities_out,
        "external_bindings": bindings,
        "fuzzy_candidates": [],
        "warnings": [],
    }


def _check_anilist_ratelimit(resp: Any) -> None:
    remaining = resp.headers.get("x-ratelimit-remaining")
    if remaining is not None:
        try:
            if int(remaining) <= 0:
                retry = resp.headers.get("retry-after")
                raise RateLimitedError("AniList rate limit exhausted", retry_after=float(retry) if retry else 60.0)
        except ValueError:
            pass


# ------------------------------------------------------------------ 3. Wikimedia REST (api.wikimedia.org:443)


def filter_diegetic_sections(wikitext: str) -> list[dict[str, str]]:
    """Split MediaWiki wikitext into sections and keep ONLY diegetic sections (dropping Production/Reception/Awards/Trivia)."""
    if not wikitext:
        return []
    matches = list(_WIKI_HEADING_RE.finditer(wikitext))
    sections: list[tuple[str, str]] = []
    if not matches:
        sections.append(("Lead", wikitext))
    else:
        lead = wikitext[: matches[0].start()].strip()
        if lead:
            sections.append(("Lead", lead))
        for i, m in enumerate(matches):
            heading = m.group(2).strip()
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(wikitext)
            body = wikitext[start:end].strip()
            sections.append((heading, body))

    kept: list[dict[str, str]] = []
    for heading, body in sections:
        low = heading.lower().strip()
        if low in _NON_DIEGETIC_HEADINGS or any(bad in low for bad in ("production", "reception", "award", "box office", "reference", "external link", "trivia", "home media", "revenue", "media coverage", "broadcast")):
            continue
        if low in _DIEGETIC_HEADINGS or any(good in low for good in ("plot", "premise", "character", "setting", "lore", "terminolog", "faction", "location", "synopsis", "world", "history", "rule", "format", "scor", "racing", "constructor", "driver", "team", "circuit", "venue", "grand prix", "grands prix", "technolog", "gameplay", "overview")):
            plain = _strip_wiki_markup(body)
            if len(plain) >= 30:
                kept.append({"heading": heading, "text": plain[:2000]})
    return kept


_CAST_SECTION_HEADINGS = frozenset({
    "cast", "cast and characters", "characters", "main", "recurring",
    "main cast", "recurring cast", "supporting", "supporting cast",
    "voice cast", "starring", "main characters", "recurring characters",
    "szereplők", "szereplok", "főszereplők", "foszereplok", "mellékszereplők", "mellekszereplok",
    "besetzung", "darsteller", "hauptdarsteller", "nebendarsteller",
    "reparto", "elenco", "personajes", "reparto principal", "reparto recurrente",
    "personaggi", "interpreti", "personaggi e interpreti", "personnages",
    "obsada", "rolverdeling", "в ролях", "актёры", "актеры",
})
_CAST_EXCLUDED_SUBSTRS = (
    "casting", "alkotók", "alkotok", "stáb", "stab", "produktion",
    "équipe technique", "equipe technique", "equipo técnico", "equipo tecnico",
    "crew", "production",
)
_CAST_AS_SPLIT_RE = re.compile(
    r"\b(?:as|als|como|dans le r[oô]le de|en tant que|mint|jako)\s+",
    re.IGNORECASE,
)
_ACTOR_NAME_PARTICLES = frozenset({
    "de", "del", "della", "da", "di", "van", "von", "der", "la", "le", "du",
    "y", "e", "ifj.", "id.", "jr.", "sr.", "st.", "dr.",
})
_CAST_LABEL_LEFT_DENY = frozenset({
    "main cast", "starring", "created by", "narrator", "director", "producer",
    "voices", "voice cast", "supporting cast", "recurring cast", "guest cast",
    "rendező", "rendezo", "főszerepben", "foszerepben", "író", "iro",
    "forgatókönyv", "forgatokonyv", "zene", "operatőr", "operator", "producer",
})


def _looks_like_actor_name(text: str) -> bool:
    """Return True when text is a 2-4 word capitalized actor name (allowing initials and known particles)."""
    clean = text.strip(" ,:;-\u2013\u2014()[]\"'")
    if not clean or len(clean) > 50 or any(ch.isdigit() for ch in clean):
        return False
    if any(p in clean for p in ("!", "?", ";", "/", ",")):
        return False
    words = clean.split()
    if not (2 <= len(words) <= 4):
        return False
    cap_count = 0
    for w in words:
        w_low = w.lower()
        if w_low in _ACTOR_NAME_PARTICLES:
            continue
        if "." in w:
            if not (len(w) == 2 and w[0].isupper() and w[1] == "."):
                return False
            cap_count += 1
            continue
        if not w[0].isupper():
            return False
        cap_count += 1
    return cap_count >= 2
_CAST_PAREN_RE = re.compile(r"\([^()]*\)")
# Double quotes only (never single apostrophe ') so Irish/alien names like O'Neill or Teal'c are never mangled.
_CAST_QUOTE_NICK_RE = re.compile(r"""["\u201c\u201d]([^"\u201c\u201d]{2,24})["\u201c\u201d]""")
_CAST_BAD_START_RE = re.compile(
    r"^(?:a|an|the|various|several|multiple|unnamed|unknown|uncredited|himself|herself|themselves|young|older)\b",
    re.IGNORECASE,
)
_CAST_PROSE_PREFIX_RE = re.compile(
    r"^(?:also|known|serves?|served|serving|appears?|appeared|acts?|acted|works?|worked|functions?|"
    r"operates?|used|originally|later|previously|formerly|sometimes|often|usually|referred|billed|credited)\b",
    re.IGNORECASE,
)


def _strip_nested_parens(text: str) -> str:
    cur = text
    for _ in range(6):
        nxt = _CAST_PAREN_RE.sub(" ", cur)
        if nxt == cur:
            break
        cur = nxt
    return _WS_RE.sub(" ", cur).strip()


def _valid_cast_person_name(name: str) -> bool:
    if not name or len(name) < 2 or len(name) > 50:
        return False
    if _CAST_BAD_START_RE.match(name):
        return False
    words = name.split()
    if len(words) > 5:
        return False
    if not any(ch.isalpha() for ch in name) or "http" in name.lower() or "www." in name.lower():
        return False
    if not any(w[0].isupper() for w in words if w):
        return False
    return True


def parse_wikimedia_cast_entities(
    wikitext: str,
    *,
    page_url: str = "",
    wiki_lang: str = "en",
    max_entities: int = 40,
) -> list[dict[str, Any]]:
    """Extract structured character entities from multilingual Wikipedia Cast/Characters bullets."""
    if not wikitext:
        return []
    matches = list(_WIKI_HEADING_RE.finditer(wikitext))
    if not matches:
        return []

    lang = _base_lang(wiki_lang or "en")
    cast_bodies: list[tuple[str, str]] = []
    in_cast_parent = False
    parent_level = 0
    for i, m in enumerate(matches):
        level = len(m.group(1))
        heading = m.group(2).strip()
        low = heading.lower().strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(wikitext)
        body = wikitext[start:end].strip()

        is_fr_distribution = lang == "fr" and (low == "distribution" or low.startswith("distribution "))
        if not is_fr_distribution and (
            low in _NON_DIEGETIC_HEADINGS or any(bad in low for bad in _CAST_EXCLUDED_SUBSTRS)
        ):
            if level <= parent_level or not in_cast_parent:
                in_cast_parent = False
            continue
        if (
            is_fr_distribution
            or low in _CAST_SECTION_HEADINGS
            or ("cast" in low and "casting" not in low)
            or "character" in low
            or any(k in low for k in ("szereplő", "szereplo", "besetzung", "darsteller", "reparto", "elenco", "personaggi", "interpreti", "obsada", "rolverdeling", "в ролях"))
        ):
            if not in_cast_parent or level <= parent_level:
                in_cast_parent = True
                parent_level = level
            if any(k in low for k in ("supporting", "mellékszerepl", "mellekszerepl", "nebendarsteller", "secundar", "secondair")):
                tier_bucket = "supporting"
            elif any(k in low for k in ("recurring", "recurrent", "guest", "other")):
                tier_bucket = "recurring"
            else:
                tier_bucket = "main"
            cast_bodies.append((tier_bucket, body))
        elif in_cast_parent and level > parent_level:
            if low in ("main", "main cast", "starring", "principaux", "principales", "hauptdarsteller", "főszereplők", "foszereplok"):
                cast_bodies.append(("main", body))
            elif low in ("supporting", "supporting cast", "secondaires", "secundarios", "nebendarsteller", "mellékszereplők", "mellekszereplok"):
                cast_bodies.append(("supporting", body))
            elif low in ("recurring", "recurring cast", "recurrentes", "récurrents", "guest", "guests", "voice", "others"):
                cast_bodies.append(("recurring", body))
        else:
            if level <= parent_level:
                in_cast_parent = False

    entities: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    tier_counts = {"main": 0, "supporting": 0, "recurring": 0}
    for tier_bucket, body in cast_bodies:
        for raw_line in body.splitlines():
            ln = raw_line.strip()
            if not ln.startswith("*") or ln.startswith("**"):
                continue
            plain = _strip_wiki_markup(ln.lstrip("*").strip())
            if not plain or len(plain) < 5:
                continue
            # Strip nested parentheticals BEFORE searching for " as " so "(credited as Johnny D) as Takeshi Kovacs"
            # and "(season 1 (main); season 2 (guest))" never corrupt actor/character splitting.
            plain_no_parens = _strip_nested_parens(plain)
            as_match = _CAST_AS_SPLIT_RE.search(plain_no_parens)
            raw_char_block = ""
            raw_role = ""
            if as_match:
                actor_prefix = plain_no_parens[: as_match.start()].strip(" .,:;-\u2013\u2014()[]\"'")
                if not actor_prefix or not actor_prefix[0].isupper() or _CAST_PROSE_PREFIX_RE.match(actor_prefix):
                    continue
                after_as_clean = plain_no_parens[as_match.end() :].strip()
                if not after_as_clean:
                    continue
                parts = re.split(r"(?:,\s+|:\s+|;\s+|\s+[\-\u2013\u2014]\s+)", after_as_clean, maxsplit=1)
                raw_char_block = parts[0].strip()
                raw_role = parts[1].strip() if len(parts) > 1 else ""
            elif ":" in plain_no_parens and lang in ("fr", "it", "hu"):
                left_side, right_side = plain_no_parens.split(":", 1)
                left_clean = left_side.strip(" .,:;-\u2013\u2014()[]\"'")
                right_clean = right_side.strip()
                if not left_clean or not right_clean or left_clean.lower() in _CAST_LABEL_LEFT_DENY:
                    continue
                if lang in ("fr", "it"):
                    # French/Italian Wikipedia cast bullets use 'Actor : Character, role'.
                    if not _looks_like_actor_name(left_clean):
                        continue
                    parts = re.split(r"(?:,\s+|;\s+|\s+[\-\u2013\u2014]\s+)", right_clean, maxsplit=1)
                    raw_char_block = parts[0].strip()
                    raw_role = parts[1].strip() if len(parts) > 1 else ""
                else:
                    # Hungarian Wikipedia cast bullets use 'Character: Actor'.
                    if any(ch.isdigit() for ch in left_clean):
                        continue
                    if not _looks_like_actor_name(right_clean):
                        continue
                    raw_char_block = left_clean
            else:
                continue

            role_note = ""
            if raw_role:
                role_clean = _strip_nested_parens(raw_role)
                role_clean = re.split(r"(?<=[.!?])\s+", role_clean)[0].strip(" .,:;")
                role_clean = _WS_RE.sub(" ", role_clean).strip()
                if 3 <= len(role_clean) <= 80:
                    role_note = role_clean
                elif len(role_clean) > 80:
                    role_note = role_clean[:77].rsplit(" ", 1)[0].rstrip(",;:")

            # Split multi-character "A and B" entries into separate candidate character entities.
            and_segments = [seg.strip() for seg in re.split(r"\s+and\s+", raw_char_block) if seg.strip()]
            for seg in and_segments:
                # Split "Primary / Alias" dual-name entries (secondary kept as alias when valid proper noun).
                slash_parts = [sp.strip() for sp in seg.split("/") if sp.strip()]
                if not slash_parts:
                    continue
                raw_primary = slash_parts[0]
                extra_aliases: list[dict[str, Any]] = []
                nick_m = _CAST_QUOTE_NICK_RE.search(raw_primary)
                if nick_m:
                    nick = nick_m.group(1).strip()
                    if nick and len(nick) >= 2:
                        extra_aliases.append({"lang": lang, "surface_form": nick, "is_canonical": False})
                    raw_primary = _CAST_QUOTE_NICK_RE.sub(" ", raw_primary)

                char_name = _WS_RE.sub(" ", raw_primary).strip(" .,:;-\u2013\u2014/()[]\"'")
                if not _valid_cast_person_name(char_name):
                    continue
                low_name = char_name.lower()
                if low_name in seen_names:
                    continue
                seen_names.add(low_name)

                for alt_raw in slash_parts[1:]:
                    alt_clean = _WS_RE.sub(" ", _CAST_QUOTE_NICK_RE.sub(" ", alt_raw)).strip(" .,:;-\u2013\u2014/()[]\"'")
                    if _valid_cast_person_name(alt_clean) and alt_clean.lower() != low_name:
                        extra_aliases.append({"lang": lang, "surface_form": alt_clean, "is_canonical": False})

                aliases_out = [{"lang": lang, "surface_form": char_name, "is_canonical": True}]
                seen_al = {low_name}
                for al in extra_aliases:
                    al_low = al["surface_form"].lower()
                    if al_low not in seen_al:
                        seen_al.add(al_low)
                        aliases_out.append(al)

                sec_idx = tier_counts[tier_bucket]
                tier_counts[tier_bucket] = sec_idx + 1
                if tier_bucket == "main":
                    cast_prominence = max(20.0, round(40.0 - sec_idx * 1.0, 2))
                elif tier_bucket == "supporting":
                    cast_prominence = max(10.0, round(18.0 - sec_idx * 0.5, 2))
                else:
                    cast_prominence = max(1.0, round(6.0 - sec_idx * 0.25, 2))

                entities.append({
                    "name": char_name,
                    "canonical_name": char_name,
                    "entity_type": "person",
                    "gender": "",
                    "role": role_note,
                    "short_desc": "",
                    "prominence": cast_prominence,
                    "trust_tier": "candidate",
                    "origin": "external_prose",
                    "source_kind": "wikimedia_cast",
                    "external_url": page_url,
                    "license_info": "CC BY-SA 4.0",
                    "aliases": aliases_out,
                })
                if len(entities) >= max_entities:
                    return entities
    return entities


def fetch_wikimedia_prose(
    client: HardenedHttpClient,
    sitelink_title: str,
    *,
    wiki_lang: str = "en",
) -> dict[str, Any]:
    """Fetch Wikipedia page wikitext strictly on single fixed host api.wikimedia.org:443 via Wikidata sitelink."""
    if not sitelink_title:
        return {"source": "wikimedia", "found": False, "prose_sections": [], "fact_cards": [], "warnings": ["wikimedia_missing_sitelink"]}
    lang = _base_lang(wiki_lang)
    encoded_title = urllib.parse.quote(sitelink_title.replace(" ", "_"), safe="")
    url = f"https://api.wikimedia.org/core/v1/wikipedia/{lang}/page/{encoded_title}"
    resp = client.get_json(url, allow_same_host_redirect=True)
    if resp.status != 200:
        return {"source": "wikimedia", "found": False, "prose_sections": [], "fact_cards": [], "warnings": [f"wikimedia_http_{resp.status}"]}
    payload = resp.json()
    source_text = str(payload.get("source") or "")
    sections = filter_diegetic_sections(source_text)
    page_url = f"https://{lang}.wikipedia.org/wiki/{encoded_title}"
    cast_entities = parse_wikimedia_cast_entities(source_text, page_url=page_url, wiki_lang=lang)

    # Produce bounded deterministic sentence-level candidate Fact Cards from lead/premise/terminology
    # (always quarantined as trust_tier="candidate", origin="external_prose"), plus raw diegetic
    # sections for optional v1.5 LLM distillation in context_memory.
    candidate_cards: list[dict[str, Any]] = []
    seen_summaries: set[str] = set()
    for sec in sections[:8]:
        # Take at most 2 clean sentences per section, trimming cleanly to <= 180 chars.
        sentences = re.split(r"(?<=[.!?])\s+", sec["text"])
        sec_added = 0
        for sent in sentences[:4]:
            s = sent.strip()
            if len(s) < 30:
                continue
            if len(s) > 180:
                cut = s[:177].rsplit(" ", 1)[0].rstrip(",;:")
                if len(cut) < 30:
                    continue
                s = cut + "..."
            low_s = s.lower()
            if low_s in seen_summaries:
                continue
            seen_summaries.add(low_s)
            head_low = sec["heading"].lower()
            cat = "location" if any(k in head_low for k in ("location", "circuit", "venue")) else ("sports_rule" if any(k in head_low for k in ("rule", "format", "scor", "racing")) else "lore")
            candidate_cards.append({
                "category": cat,
                "subject_entities": [],
                "summary": s,
                "trust_tier": "candidate",
                "origin": "external_prose",
                "source_kind": "wikimedia",
                "external_url": page_url,
                "license_info": "CC BY-SA 4.0",
            })
            sec_added += 1
            if sec_added >= 2 or len(candidate_cards) >= 8:
                break
        if len(candidate_cards) >= 8:
            break

    return {
        "source": "wikimedia",
        "found": True,
        "external_url": page_url,
        "license_info": "CC BY-SA 4.0",
        "spoiler_warning": True,
        "entities": cast_entities,
        "prose_sections": sections,
        "fact_cards": candidate_cards,
        "warnings": ["wikimedia_spoiler_notice"] if sections else [],
    }


# ---------------------------------------------------------------------------
# 4. Optional TMDB Structured Credits Adapter (api.themoviedb.org:443)
# ---------------------------------------------------------------------------


def _tmdb_headers_and_query(api_key: str, extra_params: dict[str, str]) -> tuple[dict[str, str], str]:
    """Use Bearer auth for v4 JWT tokens or query param for v3 API keys."""
    key = (api_key or "").strip()
    headers: dict[str, str] = {"Accept": "application/json"}
    params = dict(extra_params)
    if "." in key and len(key) > 40:
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    return headers, urllib.parse.urlencode(params)


def fetch_tmdb_raw(
    client: HardenedHttpClient,
    media_identity: dict[str, Any],
    *,
    api_key: str,
    target_lang: str = "en",
) -> dict[str, Any]:
    """Fetch raw TMDB movie or TV metadata + credits strictly from api.themoviedb.org:443."""
    key = (api_key or "").strip()
    if not key:
        return {"source": "tmdb", "found": False, "warnings": ["tmdb_api_key_missing"]}

    is_tv = _is_tv_media(media_identity)
    tmdb_id = media_identity.get("tmdb_id")
    imdb_id = str(media_identity.get("imdb_id") or "").strip()
    warnings: list[str] = []

    if not tmdb_id and imdb_id:
        headers, qs = _tmdb_headers_and_query(key, {"external_source": "imdb_id"})
        resp = client.get_json(f"https://api.themoviedb.org/3/find/{urllib.parse.quote(imdb_id, safe='')}?{qs}", headers=headers)
        if resp.status == 200:
            found_data = resp.json()
            tv_hits = found_data.get("tv_results") or []
            movie_hits = found_data.get("movie_results") or []
            if is_tv and tv_hits:
                tmdb_id = tv_hits[0].get("id")
            elif not is_tv and movie_hits:
                tmdb_id = movie_hits[0].get("id")
            elif tv_hits:
                tmdb_id = tv_hits[0].get("id")
                is_tv = True
            elif movie_hits:
                tmdb_id = movie_hits[0].get("id")
                is_tv = False

    if not tmdb_id:
        return {"source": "tmdb", "found": False, "warnings": ["tmdb_id_missing"]}

    try:
        tid = int(str(tmdb_id).strip())
    except ValueError:
        return {"source": "tmdb", "found": False, "warnings": ["tmdb_id_invalid"]}

    endpoint_kind = "tv" if is_tv else "movie"
    append = "aggregate_credits,external_ids" if is_tv else "credits,external_ids"
    headers, qs = _tmdb_headers_and_query(key, {"append_to_response": append, "language": "en-US"})
    resp = client.get_json(f"https://api.themoviedb.org/3/{endpoint_kind}/{tid}?{qs}", headers=headers)
    if resp.status != 200:
        return {"source": "tmdb", "found": False, "warnings": [f"tmdb_http_{resp.status}"]}

    raw_payload = resp.json()
    localized_payload: dict[str, Any] | None = None
    norm_target = (target_lang or "").strip()
    if norm_target and norm_target.lower() not in ("en", "en-us", "eng"):
        loc_headers, loc_qs = _tmdb_headers_and_query(key, {"language": norm_target})
        loc_resp = client.get_json(f"https://api.themoviedb.org/3/{endpoint_kind}/{tid}?{loc_qs}", headers=loc_headers)
        if loc_resp.status == 200:
            localized_payload = loc_resp.json()
        else:
            warnings.append(f"tmdb_localized_http_{loc_resp.status}")

    ext_ids = raw_payload.get("external_ids") or {}
    bindings: list[dict[str, Any]] = [
        {"provider": "tmdb", "external_id": str(tid), "season": None, "confidence": 1.0, "matched_by": "tmdb_direct"}
    ]
    if ext_ids.get("imdb_id"):
        bindings.append({"provider": "imdb", "external_id": str(ext_ids["imdb_id"]), "season": None, "confidence": 1.0, "matched_by": "tmdb_external_ids"})
    if ext_ids.get("tvdb_id"):
        bindings.append({"provider": "tvdb", "external_id": str(ext_ids["tvdb_id"]), "season": None, "confidence": 1.0, "matched_by": "tmdb_external_ids"})

    return {
        "source": "tmdb",
        "found": True,
        "tmdb_id": tid,
        "media_kind": "series" if is_tv else "movie",
        "raw_payload": raw_payload,
        "localized_payload": localized_payload,
        "external_bindings": bindings,
        "external_url": f"https://www.themoviedb.org/{endpoint_kind}/{tid}",
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 5. Optional Text Embeddings Adapter (OpenAI / OpenRouter / Gemini)
# ---------------------------------------------------------------------------

_DEFAULT_EMBED_MODELS: dict[str, str] = {
    "openai": "text-embedding-3-small",
    "openrouter": "openai/text-embedding-3-small",
    "gemini": "text-embedding-004",
}


def fetch_embeddings(
    client: HardenedHttpClient,
    texts: list[str],
    *,
    provider: str,
    api_key: str,
    model: str = "",
    dimensions: int = 512,
) -> dict[str, Any]:
    """Fetch dense text embeddings from an allowlisted official API when configured."""
    prov = (provider or "none").strip().lower()
    key = (api_key or "").strip()
    clean_texts = [str(t or "").strip()[:2000] for t in (texts or []) if str(t or "").strip()]
    if prov in ("", "none") or not key:
        return {"available": False, "reason": "embedding_not_configured", "vectors": []}
    if not clean_texts:
        return {"available": True, "vectors": [], "model": model or _DEFAULT_EMBED_MODELS.get(prov, ""), "dimensions": 0}
    if prov not in _DEFAULT_EMBED_MODELS:
        return {"available": False, "reason": f"unsupported_embed_provider:{prov}", "vectors": []}

    resolved_model = (model or "").strip() or _DEFAULT_EMBED_MODELS[prov]
    dim = max(64, min(int(dimensions or 512), 3072))

    if prov in ("openai", "openrouter"):
        url = (
            "https://api.openai.com/v1/embeddings"
            if prov == "openai"
            else "https://openrouter.ai/api/v1/embeddings"
        )
        payload: dict[str, Any] = {"model": resolved_model, "input": clean_texts}
        if prov == "openai" and resolved_model.startswith("text-embedding-3"):
            payload["dimensions"] = dim
        resp = client.post_json(url, payload, headers={"Authorization": f"Bearer {key}"})
        if resp.status != 200:
            return {"available": False, "reason": f"embed_http_{resp.status}", "vectors": []}
        data = resp.json()
        rows = sorted(data.get("data") or [], key=lambda item: int(item.get("index", 0)))
        vectors = [[float(v) for v in (row.get("embedding") or [])] for row in rows]
        if len(vectors) != len(clean_texts) or not vectors or not vectors[0]:
            return {"available": False, "reason": "embed_empty_response", "vectors": []}
        return {
            "available": True,
            "vectors": vectors,
            "model": f"{prov}:{resolved_model}",
            "dimensions": len(vectors[0]),
        }

    # Gemini batchEmbedContents on generativelanguage.googleapis.com:443
    model_path = resolved_model if resolved_model.startswith("models/") else f"models/{resolved_model}"
    url = f"https://generativelanguage.googleapis.com/v1beta/{urllib.parse.quote(model_path, safe='/')}:batchEmbedContents"
    requests_body = [
        {
            "model": model_path,
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": dim,
        }
        for text in clean_texts
    ]
    resp = client.post_json(url, {"requests": requests_body}, headers={"x-goog-api-key": key})
    if resp.status != 200:
        return {"available": False, "reason": f"embed_http_{resp.status}", "vectors": []}
    data = resp.json()
    embeds = data.get("embeddings") or []
    vectors = [[float(v) for v in (item.get("values") or [])] for item in embeds]
    if len(vectors) != len(clean_texts) or not vectors or not vectors[0]:
        return {"available": False, "reason": "embed_empty_response", "vectors": []}
    return {
        "available": True,
        "vectors": vectors,
        "model": f"gemini:{resolved_model}",
        "dimensions": len(vectors[0]),
    }


# ---------------------------------------------------------------------------
# 6. Sports External Sources: Wikidata Sports & TheSportsDB
# ---------------------------------------------------------------------------


def _clean_sports_term(raw: Any) -> str:
    """Enforce <= 50 chars and <= 5 words cap for external_structured sports terms."""
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text or len(text) > 50:
        return ""
    if len(text.split()) > 5:
        return ""
    if "http://" in text.lower() or "https://" in text.lower():
        return ""
    return text


def fetch_wikidata_sports(
    client: HardenedHttpClient,
    media_identity: dict[str, Any],
    *,
    source_lang: str = "en",
    target_lang: str = "en",
    season: int | None = None,
) -> dict[str, Any]:
    """Fetch multilingual sports league, team, and venue labels strictly from www.wikidata.org:443."""
    query_title = str(media_identity.get("title") or "").strip()
    if not query_title:
        return {"source": "wikidata", "found": False, "entities": [], "glossary": [], "sitelinks": {}, "external_bindings": [], "warnings": ["wikidata_sports_missing_title"]}

    src_l = _base_lang(source_lang)
    tgt_l = _base_lang(target_lang)
    search_qs = urllib.parse.urlencode({
        "action": "wbsearchentities",
        "search": query_title[:100],
        "language": src_l,
        "limit": "3",
        "format": "json",
    })
    resp = client.get_json(f"https://www.wikidata.org/w/api.php?{search_qs}")
    if resp.status != 200:
        return {"source": "wikidata", "found": False, "entities": [], "glossary": [], "sitelinks": {}, "external_bindings": [], "warnings": [f"wikidata_http_{resp.status}"]}

    hits = (resp.json() or {}).get("search") or []
    if not hits:
        return {"source": "wikidata", "found": False, "entities": [], "glossary": [], "sitelinks": {}, "external_bindings": [], "warnings": ["wikidata_sports_not_found"]}

    root_qid = str(hits[0].get("id") or "").strip()
    if not root_qid:
        return {"source": "wikidata", "found": False, "entities": [], "glossary": [], "sitelinks": {}, "external_bindings": [], "warnings": ["wikidata_sports_not_found"]}

    langs = "|".join(sorted({src_l, tgt_l, "en"}))
    ent_qs = urllib.parse.urlencode({
        "action": "wbgetentities",
        "ids": root_qid,
        "props": "labels|aliases|claims|sitelinks",
        "languages": langs,
        "format": "json",
    })
    e_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{ent_qs}")
    if e_resp.status != 200:
        return {"source": "wikidata", "found": False, "entities": [], "glossary": [], "sitelinks": {}, "external_bindings": [], "warnings": [f"wikidata_http_{e_resp.status}"]}

    root_ent = ((e_resp.json() or {}).get("entities") or {}).get(root_qid) or {}
    claims = root_ent.get("claims") or {}
    sitelinks: dict[str, str] = {}
    for sl_key, sl_val in (root_ent.get("sitelinks") or {}).items():
        if isinstance(sl_val, dict) and sl_key.endswith("wiki") and sl_val.get("title"):
            sitelinks[sl_key[:-4]] = str(sl_val["title"])

    # Collect linked teams (P1923), participants/athletes (P710), venues (P276, P115), organizer (P664), sport (P641).
    # Tuple format: (qid, entity_type, season_year) where 0 = timeless/permanent.
    child_specs: list[tuple[str, str, int]] = []
    for prop, etype in (
        ("P1923", "team"),
        ("P710", "athlete"),
        ("P276", "venue"),
        ("P115", "venue"),
        ("P664", "org"),
        ("P641", "jargon"),
    ):
        for stmt in (claims.get(prop) or [])[:15]:
            dv = ((stmt.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}
            cid = str(dv.get("id") or "").strip()
            if cid and cid.startswith("Q"):
                child_specs.append((cid, etype, 0))

    entities: list[dict[str, Any]] = []
    glossary: list[dict[str, Any]] = []

    # Always emit the root sports league/competition entity with official aliases (e.g. F1, Formula 1) at season=0.
    root_labels = root_ent.get("labels") or {}
    root_aliases_map = root_ent.get("aliases") or {}
    root_src = _clean_sports_term((root_labels.get(src_l) or root_labels.get("en") or {}).get("value"))
    root_tgt = _clean_sports_term((root_labels.get(tgt_l) or {}).get("value"))
    if root_src:
        root_aliases: list[dict[str, str]] = []
        seen_root_sf = {root_src.lower()}
        for lcode, lbl_obj in root_labels.items():
            lv = _clean_sports_term((lbl_obj or {}).get("value"))
            if lv and lv.lower() not in seen_root_sf:
                root_aliases.append({"lang": lcode, "surface_form": lv})
                seen_root_sf.add(lv.lower())
        for lcode, alist in root_aliases_map.items():
            for a in (alist or [])[:6]:
                av = _clean_sports_term((a or {}).get("value"))
                if av and av.lower() not in seen_root_sf:
                    root_aliases.append({"lang": lcode, "surface_form": av})
                    seen_root_sf.add(av.lower())
        entities.append({
            "canonical_name": root_src,
            "entity_type": "org",
            "gender": "",
            "season": 0,
            "aliases": root_aliases[:8],
        })

    # Season-scoped lookup: when an explicit year is requested (e.g. 2024 or 2025), query that exact year;
    # otherwise fall back to recent seasons (current UTC year, previous year) only when root has < 3 team/athlete claims.
    current_year = datetime.now(timezone.utc).year
    explicit_year = int(season) if (isinstance(season, int) and not isinstance(season, bool) and 1900 <= season <= 2100) else 0
    years_to_probe: list[int] = []
    if explicit_year:
        years_to_probe = [explicit_year]
    elif len([c for c in child_specs if c[1] in ("team", "athlete")]) < 3 and root_src:
        years_to_probe = [current_year, current_year - 1]

    if years_to_probe and (root_src or query_title):
        season_base = root_src or query_title
        for yr in years_to_probe:
            s_qs = urllib.parse.urlencode({
                "action": "wbsearchentities",
                "search": f"{yr} {season_base}"[:100],
                "language": src_l,
                "limit": "2",
                "format": "json",
            })
            s_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{s_qs}")
            if s_resp.status != 200:
                break
            s_hits = (s_resp.json() or {}).get("search") or []
            season_qid = str(s_hits[0].get("id") or "").strip() if s_hits else ""
            if not season_qid or not season_qid.startswith("Q") or season_qid == root_qid:
                continue
            se_qs = urllib.parse.urlencode({
                "action": "wbgetentities",
                "ids": season_qid,
                "props": "claims",
                "format": "json",
            })
            se_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{se_qs}")
            if se_resp.status != 200:
                continue
            se_claims = (((se_resp.json() or {}).get("entities") or {}).get(season_qid) or {}).get("claims") or {}
            added_season = 0
            # Only map genuine teams (P1923), athletes/participants (P710), venues (P276, P115), and organizer (P664).
            # Never map P527 ("has part", e.g. race events / playoff rounds) to venue.
            for prop, etype, cap in (("P1923", "team", 12), ("P710", "athlete", 16), ("P276", "venue", 8), ("P115", "venue", 8), ("P664", "org", 2)):
                for stmt in (se_claims.get(prop) or [])[:cap]:
                    dv = ((stmt.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}
                    cid = str(dv.get("id") or "").strip()
                    if cid and cid.startswith("Q"):
                        # Keep organizer and venues timeless (0); scope season-specific teams/athletes to yr.
                        tag_year = 0 if etype in ("org", "venue") else yr
                        child_specs.append((cid, etype, tag_year))
                        added_season += 1
            if added_season >= 3:
                break

    if root_src and root_tgt and root_src.lower() != root_tgt.lower():
        glossary.append({
            "source_term": root_src,
            "target_term": root_tgt,
            "source_lang": src_l,
            "target_lang": tgt_l,
            "season": 0,
            "trust_tier": "external_structured",
            "source_kind": "wikidata",
            "license_info": "CC0 1.0",
        })

    if child_specs:
        unique_qids = list(dict.fromkeys(cid for cid, _, _ in child_specs))[:30]
        type_by_qid: dict[str, str] = {}
        season_by_qid: dict[str, int] = {}
        for cid, etype, yr_tag in child_specs:
            type_by_qid.setdefault(cid, etype)
            # Keep timeless (0) if root already linked it; otherwise use season year tag.
            if cid not in season_by_qid:
                season_by_qid[cid] = yr_tag
        c_qs = urllib.parse.urlencode({
            "action": "wbgetentities",
            "ids": "|".join(unique_qids),
            "props": "labels|aliases|claims",
            "languages": langs,
            "format": "json",
        })
        c_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{c_qs}")
        if c_resp.status == 200:
            c_map = (c_resp.json() or {}).get("entities") or {}
            for cid in unique_qids:
                cent = c_map.get(cid) or {}
                lbls = cent.get("labels") or {}
                cname = _clean_sports_term((lbls.get("en") or lbls.get(src_l) or {}).get("value"))
                if not cname:
                    continue
                gender = ""
                for g_qid in _extract_claim_values(cent, WD_PROP_SEX_GENDER):
                    if g_qid in _WD_GENDER_MAP:
                        gender = _WD_GENDER_MAP[g_qid]
                        break
                aliases: list[dict[str, str]] = []
                seen_sf = {cname.lower()}
                for lcode in sorted({src_l, tgt_l, "en"}):
                    lv = _clean_sports_term((lbls.get(lcode) or {}).get("value"))
                    if lv and lv.lower() not in seen_sf:
                        aliases.append({"lang": lcode, "surface_form": lv})
                        seen_sf.add(lv.lower())
                    for a_obj in (cent.get("aliases") or {}).get(lcode) or []:
                        av = _clean_sports_term(a_obj.get("value") if isinstance(a_obj, dict) else "")
                        if av and av.lower() not in seen_sf:
                            aliases.append({"lang": lcode, "surface_form": av})
                            seen_sf.add(av.lower())
                ent_season = season_by_qid.get(cid, 0)
                entities.append({
                    "canonical_name": cname,
                    "entity_type": type_by_qid.get(cid, "team"),
                    "gender": gender,
                    "season": ent_season,
                    "aliases": aliases[:8],
                })
                tgt_lbl = _clean_sports_term((lbls.get(tgt_l) or {}).get("value"))
                if tgt_lbl and tgt_lbl.lower() != cname.lower():
                    glossary.append({
                        "source_term": cname,
                        "target_term": tgt_lbl,
                        "source_lang": src_l,
                        "target_lang": tgt_l,
                        "season": ent_season,
                        "trust_tier": "external_structured",
                        "source_kind": "wikidata",
                        "license_info": "CC0 1.0",
                    })

    return {
        "source": "wikidata",
        "found": True,
        "qid": root_qid,
        "entities": entities,
        "glossary": glossary,
        "sitelinks": sitelinks,
        "external_bindings": [{"provider": "wikidata", "external_id": root_qid, "season_from": 0, "season_to": 0, "verified": True}],
        "warnings": [],
    }


_TEAM_HQ_RE = re.compile(
    r"\b(?:technical\s+cent(?:re|er)|technology\s+cent(?:re|er)|headquarters|factory|campus|hq|base|"
    r"f1\s+team|formula\s+(?:one|1)\s+team|racing|motorsport|scuderia|llc|gmbh|ltd)\b",
    re.IGNORECASE,
)


_GENUINE_VENUE_RE = re.compile(
    r"\b(?:stadium|arena|circuit|speedway|raceway|autodromo|ring|park|field|dome|oval|track|velodrome|coliseum)\b",
    re.IGNORECASE,
)


def _is_team_hq_venue(name: str, team_name: str = "") -> bool:
    n = (name or "").strip()
    if not n:
        return True
    if _TEAM_HQ_RE.search(n):
        return True
    # Allow genuine sports venues (e.g. "Yankee Stadium", "Red Bull Ring") even if the name embeds the team name.
    if _GENUINE_VENUE_RE.search(n):
        return False
    t = (team_name or "").strip()
    if t:
        n_low = n.lower()
        t_low = t.lower()
        if n_low == t_low or n_low in t_low or t_low in n_low:
            return True
        n_toks = {w for w in re.findall(r"[a-z0-9]+", n_low) if len(w) >= 3}
        t_toks = {w for w in re.findall(r"[a-z0-9]+", t_low) if len(w) >= 3}
        if n_toks and t_toks and len(n_toks & t_toks) >= max(2, min(len(n_toks), len(t_toks))):
            return True
    return False


_SPORTS_MATCHUP_RE = re.compile(r"\b(?:vs|v)\.(?=\s|$)|\b(?:vs|v|at)\b|\s@\s", re.IGNORECASE)
_SPORTS_RELEASE_TAIL_RE = re.compile(
    r"(?:\s*\[.*$|\s+-\s*(?:WEBDL|WEB-DL|WEBRip|HDTV|BluRay|720p|1080p|2160p|4K|x264|x265|H\.?264|H\.?265|sportarr-ev-).*$|\s+sportarr-ev-\d+.*$)",
    re.IGNORECASE,
)
_SPORTS_SEASON_TOKEN_RE = re.compile(
    r"\b(?:S\d{2,4}E\d+|Round\s+\d+|Matchday\s+\d+|Week\s+\d+|Game\s+\d+|"
    r"(?:19|20)\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2}|(?:19|20)\d{2}(?:[-\u2013]\d{2,4})?)\b",
    re.IGNORECASE,
)
_SPORTS_NON_TEAM_SESSION_WORDS = frozenset({
    "qualifying", "practice", "race", "sprint", "live", "highlights",
    "replay", "preview", "pregame", "postgame", "warmup", "warm-up",
    "shootout", "ceremony", "press conference", "post-race", "pre-race",
})


def _extract_matchup_teams(raw_event: str, league_title: str = "") -> list[str]:
    """Extract up to 2 opponent team names from a matchup event title (e.g. 'NHL - San Jose Sharks vs Minnesota Wild')."""
    text = str(raw_event or "").strip()
    if not text or not _SPORTS_MATCHUP_RE.search(text):
        return []
    cleaned = _SPORTS_RELEASE_TAIL_RE.sub("", text).strip()
    parts = _SPORTS_MATCHUP_RE.split(cleaned, maxsplit=1)
    if len(parts) < 2:
        return []
    left_raw, right_raw = parts[0], parts[1]
    league_low = str(league_title or "").strip().lower()

    # For the left side, take the trailing segment after league/episode delimiters (' - ', ': ').
    if " - " in left_raw:
        left_raw = left_raw.rsplit(" - ", 1)[-1]
    elif ": " in left_raw:
        left_raw = left_raw.rsplit(": ", 1)[-1]
    # For the right side, strip trailing metadata after ' - ', ' | ', or ' ('.
    for sep in (" - ", " | ", " ("):
        if sep in right_raw:
            right_raw = right_raw.split(sep, 1)[0]

    out: list[str] = []
    seen: set[str] = set()
    for side in (left_raw, right_raw):
        s = _SPORTS_SEASON_TOKEN_RE.sub(" ", side)
        if league_low:
            s = re.sub(rf"^\s*{re.escape(league_title.strip())}\b[:\-\s.]*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"[\s.\-\u2013\u2014:|/]+$", "", re.sub(r"^[\s.\-\u2013\u2014:|/]+", "", s))
        s = _clean_sports_term(s)
        if not s or len(s) < 2:
            continue
        if s.lower() in _SPORTS_NON_TEAM_SESSION_WORDS:
            return []
        if len(re.findall(r"[A-Za-z\u00c0-\u024f]", s)) < 2:
            continue
        if league_low and s.lower() == league_low:
            continue
        if s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out[:2] if len(out) == 2 else []


_SPORTS_GENERIC_TEAM_WORDS = frozenset({
    "city", "united", "club", "team", "real", "sporting", "athletic",
    "hockey", "football", "basketball", "baseball", "soccer", "racing",
    "national", "state", "county", "metropolitan",
})
_SPORTS_GENERIC_SHORT_CODES = frozenset({"AFC", "CFC", "BFC", "SFC", "UFC", "WFC", "RFC", "LFC"})


def _team_matches_event_title(team: dict[str, Any], raw_event: str) -> bool:
    """Whole-word match of team name, alternate, nickname, or case-sensitive 3+ char acronym against raw_event."""
    if not raw_event:
        return False
    event_norm = raw_event.lower()
    ci_candidates: list[str] = []
    tname = _clean_sports_term(team.get("strTeam"))
    if tname:
        ci_candidates.append(tname)
        words = [w for w in re.findall(r"[A-Za-z0-9\u00c0-\u024f]+", tname) if len(w) >= 4]
        if words and words[-1].lower() not in _SPORTS_GENERIC_TEAM_WORDS:
            ci_candidates.append(words[-1])
    alt_field = str(team.get("strTeamAlternate") or team.get("strAlternate") or "")
    for part in alt_field.split(","):
        ca = _clean_sports_term(part)
        if not ca or len(ca) < 4:
            continue
        if " " not in ca and ca.lower() in _SPORTS_GENERIC_TEAM_WORDS:
            continue
        ci_candidates.append(ca)
    for cand in ci_candidates:
        pat = rf"(?<![A-Za-z0-9]){re.escape(cand.lower())}(?![A-Za-z0-9])"
        if re.search(pat, event_norm):
            return True

    # 3+ char uppercase acronyms (e.g. SJS, MIN, BOS) ONLY match case-sensitively against raw_event.
    if team.get("strTeamShort"):
        short = _clean_sports_term(team.get("strTeamShort"))
        if short and len(short) >= 3 and short.isupper() and short not in _SPORTS_GENERIC_SHORT_CODES:
            pat_cs = rf"(?<![A-Za-z0-9]){re.escape(short)}(?![A-Za-z0-9])"
            if re.search(pat_cs, raw_event):
                return True
    return False


def fetch_thesportsdb(
    client: HardenedHttpClient,
    media_identity: dict[str, Any],
    *,
    api_key: str = "",
    season: int | None = None,
    event_title: str = "",
) -> dict[str, Any]:
    """Fetch sports league teams, alternate names, and stadiums strictly from www.thesportsdb.com:443."""
    query = str(media_identity.get("title") or "").strip()
    if not query:
        return {"source": "thesportsdb", "found": False, "entities": [], "warnings": ["thesportsdb_missing_title"]}
    raw_event = str(
        event_title
        or media_identity.get("event_title")
        or media_identity.get("matchup")
        or ""
    ).strip()
    if not raw_event and _SPORTS_MATCHUP_RE.search(query):
        raw_event = query

    current_year = datetime.now(timezone.utc).year
    req_year = int(season) if (isinstance(season, int) and not isinstance(season, bool) and 1900 <= season <= 2100) else 0
    tsdb_warnings: list[str] = []
    # TheSportsDB search_all_teams/lookup_all_players ALWAYS return the current year's roster;
    # tag with current_year (never 0) so current teams never leak into historical years.
    roster_season = current_year
    if req_year and req_year != current_year:
        tsdb_warnings.append("thesportsdb_current_roster_only")

    key = (api_key or "").strip() or "123"
    encoded_key = urllib.parse.quote(key, safe="")
    qs = urllib.parse.urlencode({"l": query[:100]})
    resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/search_all_teams.php?{qs}")
    teams = []
    http_warn = ""
    if resp.status == 200:
        data = resp.json() or {}
        teams = data.get("teams") or []
    elif resp.status != 404:
        http_warn = f"thesportsdb_http_{resp.status}"
    if not teams:
        qs2 = urllib.parse.urlencode({"t": query[:100]})
        resp2 = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/searchteams.php?{qs2}")
        if resp2.status == 200:
            teams = (resp2.json() or {}).get("teams") or []
        elif resp2.status != 404 and not http_warn:
            http_warn = f"thesportsdb_http_{resp2.status}"

    if not teams:
        return {"source": "thesportsdb", "found": False, "entities": [], "warnings": [http_warn or "thesportsdb_not_found"]}

    # Partition teams so playing teams matching event_title come FIRST (prominence 40.0, up to 25 players).
    valid_teams = [t for t in teams[:40] if isinstance(t, dict)]
    matched_teams: list[dict[str, Any]] = []
    other_teams: list[dict[str, Any]] = []
    seen_team_ids: set[str] = set()
    seen_team_names: set[str] = set()
    league_id = ""
    league_sport = str(media_identity.get("sport") or "").strip().lower()
    for t in valid_teams:
        if not league_id and t.get("idLeague"):
            league_id = str(t["idLeague"]).strip()
        if not league_sport and t.get("strSport"):
            league_sport = str(t["strSport"]).strip().lower()
        tid_val = str(t.get("idTeam") or "").strip()
        tname_low = _clean_sports_term(t.get("strTeam")).lower()
        if tid_val:
            seen_team_ids.add(tid_val)
        if tname_low:
            seen_team_names.add(tname_low)
        if raw_event and _team_matches_event_title(t, raw_event):
            matched_teams.append(t)
        else:
            other_teams.append(t)

    # Free-tier TheSportsDB search_all_teams.php caps league responses (e.g. first 10 teams A-D).
    # For any matchup opponent missing from matched_teams, query searchteams.php?t=<team> directly.
    matchup_names = _extract_matchup_teams(raw_event, query)
    for m_name in matchup_names:
        if any(_team_matches_event_title(mt, m_name) for mt in matched_teams):
            continue
        try:
            mt_qs = urllib.parse.urlencode({"t": m_name[:100]})
            mt_resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/searchteams.php?{mt_qs}")
            if mt_resp.status != 200 or not mt_resp.body:
                continue
            cands = [c for c in ((mt_resp.json() or {}).get("teams") or []) if isinstance(c, dict)]
            if not cands:
                continue
            q_low = query.lower()
            picked = None
            # Prefer same idLeague -> same league name -> same sport -> exact team name -> top candidate.
            if league_id:
                picked = next((c for c in cands if str(c.get("idLeague") or "").strip() == league_id), None)
            if picked is None and q_low:
                picked = next(
                    (
                        c for c in cands
                        if q_low in str(c.get("strLeague") or "").lower()
                        or q_low in str(c.get("strLeague2") or "").lower()
                    ),
                    None,
                )
            if picked is None and league_sport:
                picked = next(
                    (c for c in cands if league_sport in str(c.get("strSport") or "").lower()),
                    None,
                )
            if picked is None and not league_id and not league_sport:
                m_low = m_name.lower()
                picked = next(
                    (c for c in cands if _clean_sports_term(c.get("strTeam")).lower() == m_low),
                    cands[0],
                )
            if picked is not None:
                p_tid = str(picked.get("idTeam") or "").strip()
                p_name_low = _clean_sports_term(picked.get("strTeam")).lower()
                if (p_tid and p_tid in seen_team_ids) or (p_name_low and p_name_low in seen_team_names):
                    # Promote existing team from other_teams into matched_teams if present.
                    for idx_o, ot in enumerate(other_teams):
                        if (p_tid and str(ot.get("idTeam") or "").strip() == p_tid) or (
                            p_name_low and _clean_sports_term(ot.get("strTeam")).lower() == p_name_low
                        ):
                            matched_teams.append(other_teams.pop(idx_o))
                            break
                else:
                    if p_tid:
                        seen_team_ids.add(p_tid)
                    if p_name_low:
                        seen_team_names.add(p_name_low)
                    matched_teams.append(picked)
        except RateLimitedError:
            tsdb_warnings.append("thesportsdb_teams_rate_limited")
            break
        except Exception:
            continue

    ordered_teams = [(t, True) for t in matched_teams] + [(t, False) for t in other_teams]

    entities: list[dict[str, Any]] = []
    fact_cards: list[dict[str, Any]] = []
    seen_venues: set[str] = set()
    seen_athletes: set[str] = set()
    matched_team_ids: list[tuple[str, str]] = []
    other_team_ids: list[tuple[str, str]] = []
    matched_player_counts: dict[str, int] = {}
    for t, is_matched in ordered_teams:
        if not league_id and t.get("idLeague"):
            league_id = str(t["idLeague"]).strip()
        tname = _clean_sports_term(t.get("strTeam"))
        if not tname:
            continue
        if t.get("idTeam"):
            tid_pair = (str(t["idTeam"]).strip(), tname)
            if is_matched:
                matched_team_ids.append(tid_pair)
            else:
                other_team_ids.append(tid_pair)
        aliases: list[dict[str, str]] = []
        seen_sf = {tname.lower()}
        raw_alts: list[str] = []
        if t.get("strTeamShort"):
            raw_alts.append(str(t["strTeamShort"]))
        if t.get("strAlternate") or t.get("strTeamAlternate"):
            alt_field = str(t.get("strTeamAlternate") or t.get("strAlternate") or "")
            raw_alts.extend(part.strip() for part in alt_field.split(","))
        for raw_a in raw_alts:
            ca = _clean_sports_term(raw_a)
            if ca and ca.lower() not in seen_sf:
                aliases.append({"lang": "en", "surface_form": ca})
                seen_sf.add(ca.lower())
        role = _clean_sports_term(t.get("strLeague") or t.get("strSport") or "")
        entities.append({
            "name": tname,
            "entity_type": "team",
            "gender": "",
            "role": role,
            "short_desc": "",
            "prominence": 40.0 if is_matched else 10.0,
            "season": roster_season,
            "trust_tier": "external_structured",
            "aliases": aliases[:6],
            "source_kind": "thesportsdb",
            "license_info": "TheSportsDB API",
        })

        stadium = _clean_sports_term(t.get("strStadium"))
        if stadium and not _is_team_hq_venue(stadium, tname) and stadium.lower() not in seen_venues:
            seen_venues.add(stadium.lower())
            entities.append({
                "name": stadium,
                "entity_type": "venue",
                "gender": "",
                "role": f"Home venue ({tname})"[:60],
                "short_desc": "",
                "prominence": 10.0,
                "season": 0,
                "trust_tier": "external_structured",
                "aliases": [],
                "source_kind": "thesportsdb",
                "license_info": "TheSportsDB API",
            })

    # Bounded athlete/driver roster lookup (<= 10 teams total):
    # Matched playing teams get up to 25 players (prominence 35..20); remaining teams capped for speed/rate safety.
    roster_plan: list[tuple[str, str, int, bool]] = []
    if matched_team_ids:
        for tid, tname in matched_team_ids[:10]:
            roster_plan.append((tid, tname, 25, True))
        if len(matched_team_ids) < 2:
            rem_cap = min(4, 10 - len(roster_plan))
            for tid, tname in other_team_ids[:rem_cap]:
                roster_plan.append((tid, tname, 6, False))
    else:
        for tid, tname in other_team_ids[:10]:
            roster_plan.append((tid, tname, 6, False))

    for tid, tname, player_cap, is_matched in roster_plan:
        try:
            p_qs = urllib.parse.urlencode({"id": tid})
            p_resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/lookup_all_players.php?{p_qs}")
            if p_resp.status != 200 or not p_resp.body:
                continue
            players = (p_resp.json() or {}).get("player") or []
            p_idx = 0
            for p in players[:player_cap]:
                if not isinstance(p, dict):
                    continue
                pname = _clean_sports_term(p.get("strPlayer"))
                if not pname or pname.lower() in seen_athletes:
                    continue
                seen_athletes.add(pname.lower())
                pos = _clean_sports_term(p.get("strPosition") or "")
                role_str = f"{pos}, {tname}" if pos else tname
                p_prom = (
                    max(20.0, round(35.0 - p_idx * 0.5, 2))
                    if is_matched
                    else max(5.0, round(10.0 - p_idx * 0.5, 2))
                )
                p_idx += 1
                if is_matched:
                    matched_player_counts[tname] = matched_player_counts.get(tname, 0) + 1
                entities.append({
                    "name": pname,
                    "entity_type": "athlete",
                    "gender": str(p.get("strGender") or "").strip().lower() if str(p.get("strGender") or "").strip().lower() in ("male", "female") else "",
                    "role": role_str[:80],
                    "short_desc": "",
                    "prominence": p_prom,
                    "season": roster_season,
                    "trust_tier": "external_structured",
                    "aliases": [],
                    "source_kind": "thesportsdb",
                    "license_info": "TheSportsDB API",
                })
        except RateLimitedError:
            tsdb_warnings.append("thesportsdb_players_rate_limited")
            break
        except Exception:
            continue

    # Bounded league overview Fact Card + recent/upcoming event venues.
    if league_id:
        try:
            l_qs = urllib.parse.urlencode({"id": league_id})
            l_resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/lookupleague.php?{l_qs}")
            if l_resp.status == 200 and l_resp.body:
                l_rows = (l_resp.json() or {}).get("leagues") or []
                if l_rows and isinstance(l_rows[0], dict):
                    desc_raw = _WS_RE.sub(" ", str(l_rows[0].get("strDescriptionEN") or "")).strip()
                    if desc_raw:
                        first_sent = re.split(r"(?<=[.!?])\s+", desc_raw)[0].strip()
                        if len(first_sent) > 180:
                            first_sent = first_sent[:177].rsplit(" ", 1)[0].rstrip(",;:") + "..."
                        if len(first_sent) >= 25:
                            fact_cards.append({
                                "category": "lore",
                                "subject_entities": [],
                                "summary": first_sent,
                                "trust_tier": "candidate",
                                "origin": "external_prose",
                                "source_kind": "thesportsdb",
                                "external_url": "https://www.thesportsdb.com",
                                "license_info": "TheSportsDB API",
                            })
        except Exception:
            pass
        for ep in ("eventspastleague.php", "eventsnextleague.php"):
            try:
                e_qs = urllib.parse.urlencode({"id": league_id})
                e_resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/{ep}?{e_qs}")
                if e_resp.status != 200 or not e_resp.body:
                    continue
                for ev in ((e_resp.json() or {}).get("events") or [])[:10]:
                    if not isinstance(ev, dict):
                        continue
                    venue = _clean_sports_term(ev.get("strVenue"))
                    if venue and not _is_team_hq_venue(venue) and venue.lower() not in seen_venues:
                        seen_venues.add(venue.lower())
                        ev_name = _clean_sports_term(ev.get("strEvent") or "")
                        entities.append({
                            "name": venue,
                            "entity_type": "venue",
                            "gender": "",
                            "role": ev_name[:60],
                            "short_desc": "",
                            "season": 0,
                            "trust_tier": "external_structured",
                            "aliases": [],
                            "source_kind": "thesportsdb",
                            "license_info": "TheSportsDB API",
                        })
            except Exception:
                continue

    return {
        "source": "thesportsdb",
        "found": bool(entities or fact_cards),
        "entities": entities,
        "fact_cards": fact_cards,
        "matched_teams": [tname for _, tname in matched_team_ids],
        "matched_player_counts": matched_player_counts,
        "external_url": "https://www.thesportsdb.com",
        "warnings": tsdb_warnings,
    }


# ---------------------------------------------------------------------------
# 6b. Free Wikipedia Sports Roster Fallback (api.wikimedia.org:443)
# ---------------------------------------------------------------------------

_WIKI_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_WIKI_REDIRECT_RE = re.compile(r"^\s*#REDIRECT\s*\[\[([^|\[\]#]+)", re.IGNORECASE)
_WIKI_ROSTER_STOP_RE = re.compile(
    r"(?:==+\s*(?:coaching|head\s+coach|assistant\s+coach|staff|management|front\s+office|"
    r"practice\s+squad|injured\s+reserve|reserve|out\s+on\s+loan|other\s+players|"
    r"hall\s+of\s+fame|retired\s+numbers|team\s+captains|former\s+players|see\s+also|references)\b|"
    r"\|\s*(?:Practice\s*Squad|Reserve\s*Lists?|Injured\s*Reserve|Coaching\s*Staff|Head\s*Coach)\s*=)",
    re.IGNORECASE,
)
_WIKI_FIRST_LAST_TPL_RE = re.compile(
    r"\{\{\s*(?:Ice hockey team player|player2|NBA player|WNBA player|MLB roster player)\b([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_FS_PLAYER_TPL_RE = re.compile(
    r"\{\{\s*(?:Fs2?\s+player|Football\s+squad2?\s+player)\b([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_POS_ARG_PLAYER_TPL_RE = re.compile(
    r"\{\{\s*(?:NFL\s*player|MLB\s*player)\s*\|([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_ROSTER_TRANSCLUDE_RE = re.compile(r"\{\{\s*([^{}|]+?\broster)\s*(?:\|[^{}]*)?\}\}", re.IGNORECASE)
_WIKI_SQUAD_SECTION_RE = re.compile(
    r"==+\s*(?:Current\s+squad|First[- ]team\s+squad|Current\s+roster|Roster|Players)\s*==+",
    re.IGNORECASE,
)


def _strip_wiki_inline(raw: str) -> str:
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", str(raw or ""), flags=re.IGNORECASE | re.DOTALL)
    s = re.sub(r"<ref[^/]*/>", "", s, flags=re.IGNORECASE)
    s = s.replace("&nbsp;", " ")
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\[\[[^|\[\]]+\|([^\[\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[\[([^\[\]]+)\]\]", r"\1", s)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = s.replace("'''", "").replace("''", "")
    return _WS_RE.sub(" ", s).strip()


def _parse_tpl_params(body: str) -> dict[str, str]:
    """Parse flat pipe-separated MediaWiki template params into lowercase keys + positional '1','2'."""
    out: dict[str, str] = {}
    pos_idx = 0
    # Split on '|' outside [[...]] and {{...}}
    parts: list[str] = []
    buf: list[str] = []
    depth_sq = 0
    depth_cu = 0
    i = 0
    n = len(body)
    while i < n:
        two = body[i : i + 2]
        if two == "[[":
            depth_sq += 1
            buf.append(two)
            i += 2
            continue
        if two == "]]" and depth_sq > 0:
            depth_sq -= 1
            buf.append(two)
            i += 2
            continue
        if two == "{{":
            depth_cu += 1
            buf.append(two)
            i += 2
            continue
        if two == "}}" and depth_cu > 0:
            depth_cu -= 1
            buf.append(two)
            i += 2
            continue
        ch = body[i]
        if ch == "|" and depth_sq == 0 and depth_cu == 0:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))

    for part in parts:
        seg = part.strip()
        if not seg:
            continue
        if "=" in seg:
            k, v = seg.split("=", 1)
            k_norm = k.strip().lower()
            if k_norm and "{" not in k_norm and "[" not in k_norm:
                out[k_norm] = v.strip()
                continue
        pos_idx += 1
        out[str(pos_idx)] = seg
    return out


def parse_wikimedia_roster_players(
    wikitext: str,
    team_name: str,
    *,
    season: int | None = None,
    max_players: int = 35,
) -> list[dict[str, Any]]:
    """Extract active player entities from Wikipedia sports roster/squad wikitext templates."""
    if not wikitext or not team_name:
        return []
    # Strip HTML comments first so commented-out inactive/traded players are never included.
    text = _WIKI_COMMENT_RE.sub("", wikitext)
    stop_m = _WIKI_ROSTER_STOP_RE.search(text)
    if stop_m:
        text = text[: stop_m.start()]

    current_year = datetime.now(timezone.utc).year
    roster_season = current_year
    del season  # Wikipedia live roster templates always represent the current active squad.

    extracted: list[tuple[str, str]] = []
    seen_names: set[str] = set()

    def _add(raw_name: str, raw_pos: str = "") -> None:
        clean_n = _clean_sports_term(_strip_wiki_inline(raw_name))
        if not clean_n or len(re.findall(r"[A-Za-z\u00c0-\u024f]", clean_n)) < 3:
            return
        if clean_n.lower() in seen_names or clean_n.lower() == team_name.lower():
            return
        seen_names.add(clean_n.lower())
        clean_p = _clean_sports_term(_strip_wiki_inline(raw_pos))
        extracted.append((clean_n, clean_p))

    # 1. NHL / NBA / WNBA structured first+last templates.
    for m in _WIKI_FIRST_LAST_TPL_RE.finditer(text):
        params = _parse_tpl_params(m.group(1))
        first = _strip_wiki_inline(params.get("first") or "")
        last = _strip_wiki_inline(params.get("last") or "")
        full = f"{first} {last}".strip() if (first or last) else _strip_wiki_inline(params.get("name") or "")
        if full:
            _add(full, params.get("pos") or params.get("position") or "")

    # 2. Football / Soccer {{Fs player}} / {{Football squad player}} templates.
    for m in _WIKI_FS_PLAYER_TPL_RE.finditer(text):
        params = _parse_tpl_params(m.group(1))
        pname = params.get("name") or params.get("4") or params.get("3") or ""
        if pname:
            _add(pname, params.get("pos") or params.get("3" if params.get("4") else "2") or "")

    # 3. NFL / MLB positional player templates ({{NFLplayer|15|Patrick Mahomes}}, {{MLBplayer|45|[[Gerrit Cole]]}}).
    for m in _WIKI_POS_ARG_PLAYER_TPL_RE.finditer(text):
        params = _parse_tpl_params(m.group(1))
        pname = params.get("2") or params.get("name") or ""
        if pname:
            _add(pname, params.get("pos") or "")

    entities: list[dict[str, Any]] = []
    for idx, (pname, pos) in enumerate(extracted[:max_players]):
        role_str = f"{pos}, {team_name}" if pos else team_name
        entities.append({
            "name": pname,
            "entity_type": "athlete",
            "gender": "",
            "role": role_str[:80],
            "short_desc": "",
            "prominence": max(20.0, round(35.0 - idx * 0.4, 2)),
            "season": roster_season,
            "trust_tier": "external_structured",
            "aliases": [],
            "source_kind": "wikimedia_roster",
            "license_info": "CC BY-SA 4.0",
        })
    return entities


def _fetch_wikimedia_en_source(client: HardenedHttpClient, page_title: str) -> str:
    """Fetch English Wikipedia wikitext on api.wikimedia.org:443, following at most 1 #REDIRECT."""
    title = str(page_title or "").strip()
    if not title:
        return ""
    for _ in range(2):
        enc = urllib.parse.quote(title.replace(" ", "_"), safe="")
        resp = client.get_json(
            f"https://api.wikimedia.org/core/v1/wikipedia/en/page/{enc}",
            allow_same_host_redirect=True,
        )
        if resp.status != 200 or not resp.body:
            return ""
        src = str((resp.json() or {}).get("source") or "")
        redir = _WIKI_REDIRECT_RE.match(src)
        if redir:
            target = redir.group(1).strip()
            if target and target.lower() != title.lower():
                title = target
                continue
        return src
    return ""


def fetch_wikimedia_sports_rosters(
    client: HardenedHttpClient,
    team_names: list[str],
    *,
    season: int | None = None,
    sport: str = "",
    max_players_per_team: int = 35,
) -> dict[str, Any]:
    """Fetch free full team rosters from api.wikimedia.org:443 for up to 2 matchup teams."""
    entities: list[dict[str, Any]] = []
    seen_athletes: set[str] = set()
    teams_resolved: list[str] = []
    warnings: list[str] = []
    sport_low = str(sport or "").strip().lower()
    is_football = any(k in sport_low for k in ("soccer", "football", "premier", "liga", "bundesliga", "serie a", "ligue 1", "champions"))

    for raw_team in [t for t in team_names if str(t or "").strip()][:2]:
        team = _clean_sports_term(raw_team)
        if not team:
            continue
        try:
            players: list[dict[str, Any]] = []
            # 1. Direct Template:<Team> roster (NHL, NBA, NFL, MLB, MLS, WNBA) - 1 small request.
            tpl_src = _fetch_wikimedia_en_source(client, f"Template:{team} roster")
            if tpl_src:
                players = parse_wikimedia_roster_players(
                    tpl_src, team, season=season, max_players=max_players_per_team
                )
            # 2. Fallback to team page (follows #REDIRECT, e.g. Real Madrid -> Real Madrid CF, or Arsenal F.C.).
            if not players:
                page_candidates = [team]
                if is_football and not team.lower().endswith(("f.c.", "fc", "cf", "c.f.")):
                    page_candidates.append(f"{team} F.C.")
                for p_title in page_candidates:
                    page_src = _fetch_wikimedia_en_source(client, p_title)
                    if not page_src:
                        continue
                    # Follow transcluded {{... roster}} template if referenced on the page.
                    tr_m = _WIKI_ROSTER_TRANSCLUDE_RE.search(page_src)
                    if tr_m:
                        sub_tpl = _fetch_wikimedia_en_source(client, f"Template:{tr_m.group(1).strip()}")
                        if sub_tpl:
                            players = parse_wikimedia_roster_players(
                                sub_tpl, team, season=season, max_players=max_players_per_team
                            )
                            if players:
                                break
                    # Otherwise slice from Current squad / First-team squad / Players section.
                    sec_m = _WIKI_SQUAD_SECTION_RE.search(page_src)
                    chunk = page_src[sec_m.start() : sec_m.start() + 30000] if sec_m else page_src[:30000]
                    players = parse_wikimedia_roster_players(
                        chunk, team, season=season, max_players=max_players_per_team
                    )
                    if players:
                        break
            if players:
                teams_resolved.append(team)
                for p in players:
                    p_low = p["name"].lower()
                    if p_low not in seen_athletes:
                        seen_athletes.add(p_low)
                        entities.append(p)
        except RateLimitedError:
            warnings.append("wikimedia_roster_rate_limited")
            break
        except Exception:
            continue

    return {
        "source": "wikimedia_roster",
        "found": bool(entities),
        "entities": entities,
        "teams_resolved": teams_resolved,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 7. External Wikipedia / Wikidata Glossary Lookup (api.wikimedia.org + www.wikidata.org)
# ---------------------------------------------------------------------------

_GLOSSARY_TITLE_HINT_RE = re.compile(r"\b(?:glossary|terminology|terms)\b", re.IGNORECASE)
_ACRONYM_RE = re.compile(r"^[A-Z0-9]{2,5}$")
_FIRST_WIKILINK_RE = re.compile(r"\[\[([^|\[\]#]+)(?:#[^|\[\]]*)?(?:\|([^\[\]]+))?\]\]")
_GLOSSARY_TERM_TPL_RE = re.compile(r"\{\{\s*term\s*\|([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}", re.IGNORECASE)
_GLOSSARY_DEFN_TPL_RE = re.compile(r"\{\{\s*defn\s*\|([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}", re.IGNORECASE)
_GLOSSARY_STOPWORDS = frozenset({
    "glossary", "list", "terms", "terminology", "the", "and", "for", "with", "from", "of", "in",
})


def _extract_wiki_article_link(raw: str) -> str:
    """Return the first genuine Wikipedia article title linked in wikitext (skipping File/Image/Category)."""
    for m in _FIRST_WIKILINK_RE.finditer(raw or ""):
        target = m.group(1).strip()
        if not target:
            continue
        low = target.lower()
        if any(low.startswith(p) for p in ("file:", "image:", "category:", "special:", "help:", "wikipedia:", "wikt:", "wiktionary:")):
            continue
        return target
    return ""


def _extract_template_primary_arg(body: str) -> str:
    """Extract the primary text argument from {{term|...}} or {{defn|...}} template body."""
    # Split on top-level pipes (ignoring pipes inside [[...]] or {{...}}).
    parts: list[str] = []
    buf: list[str] = []
    sq = 0
    cu = 0
    i = 0
    n = len(body)
    while i < n:
        two = body[i : i + 2]
        if two == "[[":
            sq += 1
            buf.append(two)
            i += 2
            continue
        if two == "]]" and sq > 0:
            sq -= 1
            buf.append(two)
            i += 2
            continue
        if two == "{{":
            cu += 1
            buf.append(two)
            i += 2
            continue
        if two == "}}" and cu > 0:
            cu -= 1
            buf.append(two)
            i += 2
            continue
        if body[i] == "|" and sq == 0 and cu == 0:
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(body[i])
        i += 1
    if buf:
        parts.append("".join(buf).strip())

    # Prefer explicit 1= / term= / content= / defn=, else first positional arg.
    for key_prefix in ("1=", "term=", "content=", "defn="):
        for p in parts:
            if p.lower().startswith(key_prefix):
                val = p[len(key_prefix) :].strip()
                if val:
                    return val
    for p in parts:
        if p and "=" not in p.split("[[", 1)[0]:
            return p
    return ""


def _clean_glossary_note(raw: str, max_chars: int = 140) -> str:
    plain = _strip_wiki_markup(raw)
    if not plain:
        return ""
    first_sent = re.split(r"(?<=[.!?])\s+", plain)[0].strip()
    out = first_sent or plain
    if len(out) > max_chars:
        cut = out[: max_chars - 3].rsplit(" ", 1)[0].rstrip(",;:")
        out = (cut + "...") if cut else out[: max_chars - 3] + "..."
    return out


def parse_wikipedia_glossary(wikitext: str, *, max_candidates: int = 80) -> list[dict[str, str]]:
    """Parse Wikipedia glossary wikitext ({{term}}/{{defn}}, '; Term / : Defn', '* '''Term'''') into structured items."""
    if not wikitext:
        return []
    items: list[dict[str, str]] = []
    seen_terms: set[str] = set()

    def _add(raw_term: str, raw_defn: str) -> None:
        if len(items) >= max_candidates:
            return
        article = _extract_wiki_article_link(raw_term)
        clean_term = _strip_wiki_markup(raw_term).strip(" :;-\u2013\u2014.,()[]\"'")
        # Drop leading/trailing noise or parenthetical-only fragments
        clean_term = _clean_sports_term(clean_term)
        if not clean_term or len(clean_term) < 2:
            return
        low = clean_term.lower()
        if low in seen_terms:
            return
        if not article and raw_defn:
            # Fall back to first wikilink in the definition only when the term itself is not linked.
            # Only accept if the linked title loosely matches the term to avoid grabbing unrelated articles.
            cand_art = _extract_wiki_article_link(raw_defn)
            if cand_art and (low in cand_art.lower() or cand_art.lower().split("(")[0].strip() in low):
                article = cand_art
        note = _clean_glossary_note(raw_defn, max_chars=140)
        seen_terms.add(low)
        items.append({"term": clean_term, "article": article, "note": note})

    # 1. {{term|...}} + optional following {{defn|...}}
    term_matches = list(_GLOSSARY_TERM_TPL_RE.finditer(wikitext))
    for idx, m in enumerate(term_matches):
        raw_t = _extract_template_primary_arg(m.group(1))
        if not raw_t:
            continue
        window_end = term_matches[idx + 1].start() if idx + 1 < len(term_matches) else min(len(wikitext), m.end() + 1200)
        window = wikitext[m.end() : window_end]
        dm = _GLOSSARY_DEFN_TPL_RE.search(window)
        raw_d = _extract_template_primary_arg(dm.group(1)) if dm else ""
        _add(raw_t, raw_d)

    # 2. Definition lists: "; Term" followed by ": Definition", plus "* '''Term''' ..." bullets.
    lines = wikitext.splitlines()
    i = 0
    n_lines = len(lines)
    while i < n_lines and len(items) < max_candidates:
        ln = lines[i].strip()
        if ln.startswith(";") and not ln.startswith(";;"):
            raw_t = ln[1:].strip()
            raw_d = ""
            if ":" in raw_t and not raw_t.startswith("[["):
                # Handle single-line "; Term : Definition"
                left, right = raw_t.split(":", 1)
                if left.strip():
                    raw_t = left.strip()
                    raw_d = right.strip()
            if not raw_d and i + 1 < n_lines and lines[i + 1].strip().startswith(":"):
                raw_d = lines[i + 1].strip().lstrip(":").strip()
                i += 1
            _add(raw_t, raw_d)
        elif ln.startswith("*"):
            bm = re.match(r"^\*+\s*(?:'''([^']{2,60})'''|(\[\[[^\[\]]{2,80}\]\]))\s*(?:[:\-\u2013\u2014]\s*(.*))?$", ln)
            if bm:
                raw_t = bm.group(1) or bm.group(2) or ""
                raw_d = bm.group(3) or ""
                _add(raw_t, raw_d)
        i += 1

    return items


def fetch_external_glossary(
    client: HardenedHttpClient,
    media_identity: dict[str, Any],
    *,
    source_lang: str = "en",
    target_lang: str = "en",
    max_terms: int = 25,
) -> dict[str, Any]:
    """Search Wikipedia glossary pages on api.wikimedia.org:443 and enrich translations via www.wikidata.org:443."""
    src_l = _base_lang(source_lang)
    tgt_l = _base_lang(target_lang) if target_lang else src_l
    raw_title = str(media_identity.get("title") or "").strip()
    raw_sport = str(media_identity.get("sport") or "").strip()
    raw_mtype = str(media_identity.get("media_type") or media_identity.get("type") or "").strip().lower()
    raw_skind = str(media_identity.get("source_kind") or "").strip().lower()
    is_sports = (
        raw_mtype in ("sports", "sports_event")
        or raw_skind in ("league", "sports_event")
        or str(media_identity.get("title_key") or "").startswith("sports:")
        or bool(raw_sport)
    )

    if not raw_title and not raw_sport:
        return {"source": "glossary", "found": False, "glossary": [], "warnings": ["glossary_missing_title"]}

    queries: list[str] = []
    if is_sports:
        if raw_sport:
            queries.append(f"Glossary of {raw_sport} terms")
            queries.append(f"Glossary of {raw_sport}")
        if raw_title:
            queries.append(f"Glossary of {raw_title} terms")
            queries.append(f"List of {raw_title} terms")
    else:
        if raw_title:
            queries.append(f"Glossary of {raw_title}")
            queries.append(f"Glossary of {raw_title} terms")
            queries.append(f"List of {raw_title} terminology")
    # Deduplicate preserving order
    dedup_queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))

    # Keywords that must relate the matched glossary page to our subject (reject random unrelated glossaries).
    subject_tokens = {
        tok
        for tok in re.findall(r"[a-z0-9]+", f"{raw_sport} {raw_title}".lower())
        if len(tok) >= 3 and tok not in _GLOSSARY_STOPWORDS
    }

    matched_page_title = ""
    matched_page_key = ""
    for q in dedup_queries[:4]:
        qs = urllib.parse.urlencode({"q": q[:100], "limit": "5"})
        resp = client.get_json(
            f"https://api.wikimedia.org/core/v1/wikipedia/{src_l}/search/title?{qs}",
            allow_same_host_redirect=True,
        )
        if resp.status != 200:
            continue
        pages = (resp.json() or {}).get("pages") or []
        for p in pages:
            if not isinstance(p, dict):
                continue
            p_title = str(p.get("title") or "").strip()
            p_key = str(p.get("key") or p_title.replace(" ", "_")).strip()
            if not p_title or not _GLOSSARY_TITLE_HINT_RE.search(p_title):
                continue
            p_tokens = set(re.findall(r"[a-z0-9]+", p_title.lower()))
            if subject_tokens and not (subject_tokens & p_tokens):
                continue
            matched_page_title = p_title
            matched_page_key = p_key
            break
        if matched_page_title:
            break

    if not matched_page_title:
        return {"source": "glossary", "found": False, "glossary": [], "warnings": ["glossary_page_not_found"]}

    encoded_key = urllib.parse.quote(matched_page_key.replace(" ", "_"), safe="")
    page_resp = client.get_json(
        f"https://api.wikimedia.org/core/v1/wikipedia/{src_l}/page/{encoded_key}",
        allow_same_host_redirect=True,
    )
    if page_resp.status != 200:
        return {"source": "glossary", "found": False, "glossary": [], "warnings": [f"glossary_http_{page_resp.status}"]}

    wikitext = str((page_resp.json() or {}).get("source") or "")
    parsed = parse_wikipedia_glossary(wikitext, max_candidates=600)
    if not parsed:
        return {"source": "glossary", "found": False, "glossary": [], "warnings": ["glossary_parse_empty"]}

    # Filter out bare cross-reference stubs ("See ...") that add no terminology value.
    filtered_parsed = [
        it
        for it in parsed
        if not re.match(r"^(?:see|also\s+called|also\s+known\s+as)\b", (it.get("note") or "").strip(), re.IGNORECASE)
    ]
    if filtered_parsed:
        parsed = filtered_parsed

    # Batched Wikidata label lookup for terms with linked Wikipedia articles (plus direct term-title candidates)
    # when target_lang != source_lang, with redirects=1 so Wikipedia redirects resolve to their Wikidata QID.
    translations_by_key: dict[str, str] = {}
    if tgt_l and tgt_l != src_l:
        explicit_articles = list(dict.fromkeys(it["article"] for it in parsed if it.get("article")))
        # Also include concise 1-3 word glossary terms spread across A-Z as direct Wikipedia title candidates.
        term_candidates = [
            it["term"][0].upper() + it["term"][1:]
            for it in parsed
            if not it.get("article") and 1 <= len(it["term"].split()) <= 3 and len(it["term"]) >= 3
        ]
        # Stride-sample direct term candidates across A-Z so later letters (P-Z: Pit stop, Pole position, Safety car, Slipstream) are covered.
        remaining_budget = max(0, 180 - len(explicit_articles))
        sampled_terms: list[str] = []
        if term_candidates and remaining_budget > 0:
            if len(term_candidates) <= remaining_budget:
                sampled_terms = term_candidates
            else:
                step = len(term_candidates) / float(remaining_budget)
                sampled_terms = [term_candidates[int(i * step)] for i in range(remaining_budget)]
        lookup_titles = list(dict.fromkeys(explicit_articles + sampled_terms))[:180]
        for batch_start in range(0, len(lookup_titles), 45):
            batch = lookup_titles[batch_start : batch_start + 45]
            if not batch:
                break
            wd_qs = urllib.parse.urlencode({
                "action": "wbgetentities",
                "sites": f"{src_l}wiki",
                "titles": "|".join(batch),
                "redirects": "1",
                "props": "labels|sitelinks",
                "languages": f"{src_l}|{tgt_l}",
                "format": "json",
            })
            try:
                wd_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{wd_qs}")
                if wd_resp.status == 200:
                    wd_ents = (wd_resp.json() or {}).get("entities") or {}
                    for _qid, ent in wd_ents.items():
                        if not isinstance(ent, dict) or _qid.startswith("-"):
                            continue
                        tgt_lbl = _clean_sports_term(((ent.get("labels") or {}).get(tgt_l) or {}).get("value"))
                        if not tgt_lbl:
                            continue
                        sl = (ent.get("sitelinks") or {}).get(f"{src_l}wiki") or {}
                        src_art = str(sl.get("title") or "").strip()
                        if src_art:
                            translations_by_key[src_art.lower()] = tgt_lbl
                        src_lbl = _clean_sports_term(((ent.get("labels") or {}).get(src_l) or {}).get("value"))
                        if src_lbl:
                            translations_by_key[src_lbl.lower()] = tgt_lbl
            except Exception:
                continue

    page_url = f"https://{src_l}.wikipedia.org/wiki/{encoded_key}"
    prioritized: list[tuple[int, int, dict[str, Any]]] = []
    for idx, it in enumerate(parsed):
        term = it["term"]
        art = it.get("article") or ""
        note = it.get("note") or ""
        tgt_val = (
            (translations_by_key.get(art.lower(), "") if art else "")
            or translations_by_key.get(term.lower(), "")
        )
        is_acronym = bool(_ACRONYM_RE.fullmatch(term)) and sum(1 for ch in term if ch.isupper()) >= 2
        dnt = False
        note_tokens = set(re.findall(r"[a-z0-9]+", f"{term} {note}".lower()))
        matches_subject = bool(subject_tokens and (subject_tokens & note_tokens))
        if tgt_val:
            dnt = tgt_val.lower() == term.lower()
            priority = 0  # Highest: official CC0 Wikidata translation in target_lang
        elif is_acronym:
            tgt_val = term
            dnt = True
            priority = 1  # Second: universal acronym (DRS, VSC, DNF, VAR, FIA)
        elif matches_subject:
            if tgt_l == src_l:
                tgt_val = term
                dnt = True
            priority = 2  # Third: term directly referencing the title/sport subject
        else:
            if tgt_l == src_l:
                tgt_val = term
                dnt = True
            priority = 3  # Fourth: defined glossary term awaiting user target term

        prioritized.append((
            priority,
            idx,
            {
                "source_lang": src_l,
                "target_lang": tgt_l,
                "source_term": term,
                "target_term": tgt_val,
                "dnt": dnt,
                "do_not_translate": dnt,
                "note": note,
                "trust_tier": "candidate",
                "origin": "external_glossary",
                "source_kind": "wikipedia_glossary",
                "external_url": page_url,
                "license_info": "CC BY-SA 4.0 / CC0 1.0",
            },
        ))

    prioritized.sort(key=lambda tup: (tup[0], tup[1]))
    glossary_out = [entry for _, _, entry in prioritized[: max(1, min(int(max_terms or 25), 50))]]

    return {
        "source": "glossary",
        "found": bool(glossary_out),
        "page_title": matched_page_title,
        "external_url": page_url,
        "license_info": "CC BY-SA 4.0 / CC0 1.0",
        "glossary": glossary_out,
        "warnings": [],
    }
