"""Universal free sports roster, season grid, and combat card resolvers.

Strictly uses existing allowed origins only:
- https://api.wikimedia.org:443 (English + local-language Wikipedia wikitext)
- https://www.wikidata.org:443 (wbsearchentities + CirrusSearch + wbgetentities)
- https://www.thesportsdb.com:443 (free key 123 fallback for full-name individual athletes)

Covers all major Sportarr archetypes without paid API keys or hardcoded league lists:
1. Team sports (North American template rosters + global/European clubs via Wikidata sitelinks and local wikis)
2. Season-level motorsport / racing / cycling championships (Teams and drivers / riders / Entries wikitables)
3. Combat sports cards (UFC / MMA / Boxing / Wrestling fight cards via {{MMAevent bout}} and fight-card tables)
4. Individual head-to-head matchups (Tennis, Boxing, Darts, Snooker) via full-name player lookup
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import unicodedata
import urllib.parse
from typing import Any

from cs_http import HardenedHttpClient, RateLimitedError

logger = logging.getLogger("bazarr_plugin_sdk.plugin.context_sources.sports_rosters")

_WS_RE = re.compile(r"\s+")
_VALID_WIKI_LANG_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})?$")
_NON_LANG_WIKI_PROJECTS = frozenset({
    "commons", "meta", "species", "wikidata", "mediawiki", "incubator", "outreach", "simple",
})

_WIKI_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_WIKI_REDIRECT_RE = re.compile(
    r"^\s*#(?:REDIRECT|ÁTIRÁNYÍTÁS|WEITERLEITUNG|REDIRECTION|REDIRECCIÓN|RINVIA|PATRZ|DOORVERWIJZING|REDIRECIONAMENTO|ПЕРЕНАПРАВЛЕНИЕ)\s*\[\[([^|\[\]#]+)",
    re.IGNORECASE,
)

# Stop parsing team roster/squad sections when reaching coaching staff, reserves, or historical lists.
_WIKI_ROSTER_STOP_RE = re.compile(
    r"(?:==+\s*(?:coaching|head\s+coach|assistant\s+coach|staff|management|front\s+office|"
    r"practice\s+squad|injured\s+reserve|reserve|out\s+on\s+loan|other\s+players|"
    r"hall\s+of\s+fame|retired\s+numbers|team\s+captains|former\s+players|see\s+also|references|"
    r"szakmai\s+stáb|edzők|vezetőség|kölcsönben|korábbi\s+játékosok|"
    r"trainerstab|betreuerstab|cuerpo\s+técnico|staff\s+technique|staff\s+tecnico|sztab\s+szkoleniowy)\b|"
    r"\|\s*(?:Practice\s*Squad|Reserve\s*Lists?|Injured\s*Reserve|Coaching\s*Staff|Head\s*Coach)\s*=)",
    re.IGNORECASE,
)

_WIKI_FIRST_LAST_TPL_RE = re.compile(
    r"\{\{\s*(?:Ice hockey team player|player2|NBA player|WNBA player|MLB roster player)\b([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_FS_PLAYER_TPL_RE = re.compile(
    r"\{\{\s*(?:Fs2?\s+player|Football\s+squad2?\s+player|Fsp|Labdarúgó-játékoskeret|Futball-játékoskeret|Focista)\b([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_POS_ARG_PLAYER_TPL_RE = re.compile(
    r"\{\{\s*(?:NFL\s*player|MLB\s*player)\s*\|([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_ROSTER_TRANSCLUDE_RE = re.compile(r"\{\{\s*([^{}|]+?\broster)\s*(?:\|[^{}]*)?\}\}", re.IGNORECASE)
_WIKI_SQUAD_SECTION_RE = re.compile(
    r"==+\s*(?:Current\s+squad|First[- ]team\s+squad|Current\s+roster|Roster|Players|"
    r"Játékoskeret|Aktuális\s+keret|Keret|Kader|Aktueller\s+Kader|Plantilla|Effectif|Rosa|Skład|Selectie|Elenco)\s*==+",
    re.IGNORECASE,
)

# Season-level motorsport / racing / cycling / tournament grid sections.
_WIKI_GRID_SECTION_RE = re.compile(
    r"==+\s*(?:Teams?\s+and\s+(?:drivers?|riders?)|Signed\s+teams?\s+and\s+(?:drivers?|riders?)|"
    r"Entries|Entry\s+list|Entrants|Competitors|Participants|Teams|Singles\s+players)\s*==+",
    re.IGNORECASE,
)

# Combat sports event card templates & sections.
_WIKI_MMA_BOUT_RE = re.compile(
    r"\{\{\s*MMA\s*event\s*bout\b([^{}]*(?:\{\{[^{}]*\}\}[^{}]*)*)\}\}",
    re.IGNORECASE,
)
_WIKI_COMBAT_SECTION_RE = re.compile(
    r"==+\s*(?:Results|Fight\s+card|Official\s+fight\s+card|Card|Main\s+card|Matches|Bouts)\s*==+",
    re.IGNORECASE,
)
_COMBAT_EVENT_HINT_RE = re.compile(
    r"\b(?:UFC|Bellator|PFL|ONE\s+Championship|ONE\s+Fight|KSW|RIZIN|Cage\s+Warriors|"
    r"WrestleMania|SummerSlam|Royal\s+Rumble|AEW|Boxing|Fight\s+Night)\b",
    re.IGNORECASE,
)
_MOTORSPORT_OR_SERIES_HINT_RE = re.compile(
    r"\b(?:formula|f1|f2|f3|f4|motogp|moto2|moto3|motoe|indycar|nascar|wec|wrc|dtm|"
    r"super\s+formula|gt\s+world|imsa|supercars|rally|racing|motorsport|grand\s+prix|"
    r"tour\s+de\s+france|giro|vuelta|cycling|wimbledon|roland\s+garros|open|pga|lpga|"
    r"snooker|darts|pdc|biathlon|ski|championship|world\s+cup)\b",
    re.IGNORECASE,
)

_INDIVIDUAL_SPORT_RE = re.compile(
    r"\b(?:tennis|boxing|mma|mixed\s+martial\s+arts|fighting|ufc|bellator|pfl|ksw|rizin|"
    r"wrestling|darts|snooker|golf|chess|badminton|table\s+tennis|squash|fencing|judo|karate|taekwondo)\b",
    re.IGNORECASE,
)
_INDIVIDUAL_ATHLETE_DESC_HINTS = (
    "tennis player", "boxer", "mixed martial artist", "martial artist", "fighter",
    "wrestler", "darts player", "snooker player", "golfer", "chess", "badminton player",
    "table tennis player", "athlete", "sportsperson",
)


def is_individual_or_combat_sport(sport: str = "", title: str = "", event_title: str = "") -> bool:
    blob = f"{sport} {title} {event_title}"
    return bool(_INDIVIDUAL_SPORT_RE.search(blob) or _COMBAT_EVENT_HINT_RE.search(blob))


def resolve_wikidata_individual_athletes(
    client: HardenedHttpClient,
    competitor_names: list[str],
    *,
    sport: str = "",
    season: int | None = None,
) -> list[dict[str, Any]]:
    """Resolve full-name (2+ word) individual athletes via www.wikidata.org when TheSportsDB is unavailable."""
    current_year = datetime.now(timezone.utc).year
    tag_season = int(season) if (isinstance(season, int) and 1900 <= season <= 2100) else current_year
    sport_toks = {w for w in re.findall(r"[a-z]+", str(sport or "").lower()) if len(w) >= 3}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_name in competitor_names[:2]:
        clean_n = _clean_sports_term(raw_name)
        if not clean_n or len(clean_n.split()) < 2:
            continue
        try:
            qs = urllib.parse.urlencode({
                "action": "wbsearchentities",
                "search": clean_n[:80],
                "language": "en",
                "limit": "4",
                "format": "json",
            })
            resp = client.get_json(f"https://www.wikidata.org/w/api.php?{qs}")
            if resp.status != 200 or not resp.body:
                continue
            hits = (resp.json() or {}).get("search") or []
            target_norm = _norm_entity_label(clean_n)
            best_hit: tuple[int, str, str] | None = None
            for h in hits:
                desc = str(h.get("description") or "").lower()
                lbl = _clean_sports_term(h.get("label"))
                if not lbl:
                    continue
                has_sport_tok = bool(sport_toks and any(st in desc for st in sport_toks))
                has_athlete_hint = any(k in desc for k in _INDIVIDUAL_ATHLETE_DESC_HINTS)
                if not (has_sport_tok or has_athlete_hint):
                    continue
                cand_forms = [lbl]
                for al in h.get("aliases") or []:
                    if isinstance(al, str) and al.strip():
                        cand_forms.append(al.strip())
                match_txt = str((h.get("match") or {}).get("text") or "").strip()
                if match_txt:
                    cand_forms.append(match_txt)
                if not any(_norm_entity_label(f) == target_norm for f in cand_forms):
                    continue
                score = (10 if _norm_entity_label(lbl) == target_norm else 5) + (4 if has_sport_tok else 1)
                if best_hit is None or score > best_hit[0]:
                    best_hit = (score, lbl, _clean_sports_term(h.get("description") or sport))
            if best_hit is None:
                continue
            _, pname, role_str = best_hit
            if pname.lower() in seen:
                continue
            seen.add(pname.lower())
            out.append({
                "name": pname,
                "entity_type": "athlete",
                "gender": "",
                "role": (role_str or _clean_sports_term(sport))[:60],
                "short_desc": "",
                "prominence": 38.0,
                "season": tag_season,
                "trust_tier": "external_structured",
                "aliases": [],
                "source_kind": "wikidata",
                "license_info": "CC0 1.0",
            })
        except RateLimitedError:
            break
        except Exception as exc:
            logger.warning("Wikidata athlete search failed for %r: %s", clean_n, exc)
            continue
    return out


_CLUB_DESC_HINTS = (
    "club", "team", "franchise", "football", "soccer", "hockey", "basketball",
    "baseball", "handball", "rugby", "volleyball", "water polo", "cricket",
    "futsal", "athletic", "sporting", "omnisports", "sports", "racing",
)
_CLUB_DESC_DENY = (
    "wikimedia", "disambiguation", "category", "template", "season of",
    "footballer", "player", "coach", "manager", "stadium", "arena",
    "municipality", "town", "village", "city", "commune", "photographer",
    "singer", "actor", "album", "song", "film", "movie", "book",
)
_LEAGUE_DESC_HINTS = (
    "league", "championship", "competition", "tournament", "series", "cup",
    "division", "tier", "racing", "motorsport", "football", "soccer", "hockey",
    "basketball", "baseball", "tennis", "cycling", "sport", "grand prix", "tour",
)
_LEAGUE_DESC_DENY = (
    "wikimedia", "disambiguation", "category", "template", "photographer",
    "actor", "singer", "album", "song", "film", "novel", "municipality", "town",
)

_NON_PERSON_CELL_VALUES = frozenset({
    "tba", "tbd", "all", "none", "n/a", "rookie", "guest", "wildcard", "wild card",
    "def.", "vs.", "vs", "nc", "draw", "ko", "tko", "submission", "decision",
    "yes", "no", "active", "injured", "captain", "vice-captain",
})

_LOCAL_WIKI_PRIORITY = ("hu", "de", "es", "fr", "it", "pt", "pl", "nl", "tr", "cs", "hr", "ro", "sv", "sr", "ru", "ja", "ko")


def _clean_sports_term(raw: Any) -> str:
    """Enforce <= 50 chars and <= 5 words cap for external_structured sports terms."""
    text = _WS_RE.sub(" ", str(raw or "").strip())
    if not text or len(text) > 50:
        return ""
    if len(text.split()) > 5:
        return ""
    if "http://" in text.lower() or "https://" in text.lower():
        return ""
    return text


def _strip_wiki_inline(raw: str, *, preserve_newlines: bool = False) -> str:
    s = re.sub(r"<ref[^>]*>.*?</ref>", "", str(raw or ""), flags=re.IGNORECASE | re.DOTALL)
    s = re.sub(r"<ref[^/]*/>", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\{\{\s*(?:efn|note|sfn|cite|flagicon|flagu|flagathlete|flag|abbr|tooltip|small|sup|sub|sortname)\b[^{}]*\}\}", lambda m: _extract_sortname_or_blank(m.group(0)), s, flags=re.IGNORECASE)
    s = s.replace("&nbsp;", " ")
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\[\[[^|\[\]]+\|([^\[\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[\[([^\[\]]+)\]\]", r"\1", s)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = s.replace("'''", "").replace("''", "")
    if preserve_newlines:
        lines_out: list[str] = []
        for ln in s.splitlines():
            clean_ln = re.sub(r"[ \t\r\f\v]+", " ", ln).strip()
            clean_ln = re.sub(
                r"\s*\((?:c|ic|r|w|g|gk|fw|mf|df|cap|captain|vice-captain|rookie|guest|loan|on loan)\)\s*$",
                "",
                clean_ln,
                flags=re.IGNORECASE,
            ).strip()
            if clean_ln:
                lines_out.append(clean_ln)
        return "\n".join(lines_out)
    # Strip trailing parenthetical annotations like "(c)", "(ic)", "(R)", "(W)"
    s = re.sub(r"\s*\((?:c|ic|r|w|g|gk|fw|mf|df|cap|captain|vice-captain|rookie|guest|loan|on loan)\)\s*$", "", s, flags=re.IGNORECASE)
    return _WS_RE.sub(" ", s).strip()


def _extract_sortname_or_blank(tpl_text: str) -> str:
    """Preserve player names wrapped in {{sortname|First|Last}} or {{flagathlete|[[Name]]|COD}}."""
    low = tpl_text.lower()
    if low.startswith("{{sortname") or low.startswith("{{flagathlete"):
        inner = tpl_text[2:-2]
        if "|" in inner:
            _, rest = inner.split("|", 1)
            params = _parse_tpl_params(rest)
            if low.startswith("{{sortname"):
                p1 = params.get("1") or ""
                p2 = params.get("2") or ""
                return f"{p1} {p2}".strip()
            return params.get("1") or ""
    return ""


def _parse_tpl_params(body: str) -> dict[str, str]:
    """Parse flat pipe-separated MediaWiki template params into lowercase keys + positional '1','2',..."""
    out: dict[str, str] = {}
    pos_idx = 0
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


def fetch_wikimedia_page_source(
    client: HardenedHttpClient,
    page_title: str,
    *,
    wiki_lang: str = "en",
) -> str:
    """Fetch Wikipedia wikitext strictly on api.wikimedia.org:443, following at most 1 #REDIRECT."""
    lang = str(wiki_lang or "en").strip().lower().split("-", 1)[0]
    if not _VALID_WIKI_LANG_RE.match(lang) or lang in _NON_LANG_WIKI_PROJECTS:
        lang = "en"
    title = str(page_title or "").strip()
    if not title:
        return ""
    for _ in range(2):
        enc = urllib.parse.quote(title.replace(" ", "_"), safe="")
        resp = client.get_json(
            f"https://api.wikimedia.org/core/v1/wikipedia/{lang}/page/{enc}",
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


def _fetch_wikimedia_en_source(client: HardenedHttpClient, page_title: str) -> str:
    return fetch_wikimedia_page_source(client, page_title, wiki_lang="en")


def _extract_sitelinks(entity: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for sl_key, sl_val in (entity.get("sitelinks") or {}).items():
        if isinstance(sl_val, dict) and sl_key.endswith("wiki") and sl_val.get("title"):
            code = sl_key[:-4].replace("_", "-").lower()
            if _VALID_WIKI_LANG_RE.match(code) and code not in _NON_LANG_WIKI_PROJECTS:
                out[code] = str(sl_val["title"])
    return out


_SUBTEAM_QUALIFIERS = (
    "women",
    "woman",
    "ladies",
    "lady",
    "feminino",
    "femenino",
    "feminin",
    "frauen",
    "noi",
    "youth",
    "junior",
    "academy",
    "reserve",
    "reserves",
    "u17",
    "u18",
    "u19",
    "u20",
    "u21",
    "u23",
    "ii",
    "b team",
    "2nd team",
)


def _norm_entity_label(text: str) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    raw = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()
    return _WS_RE.sub(" ", raw)


def resolve_wikidata_sports_entity(
    client: HardenedHttpClient,
    query: str,
    *,
    kind: str = "league",
    sport: str = "",
) -> dict[str, Any] | None:
    """Resolve a sports league, season, or club QID + sitelinks via Wikidata CirrusSearch."""
    q_clean = _WS_RE.sub(" ", str(query or "").strip())[:100]
    if not q_clean:
        return None
    sport_clean = _WS_RE.sub(" ", str(sport or "").strip())[:40]
    hints = _CLUB_DESC_HINTS if kind == "club" else _LEAGUE_DESC_HINTS
    deny = _CLUB_DESC_DENY if kind == "club" else _LEAGUE_DESC_DENY

    search_queries = [q_clean]
    if kind == "club" and sport_clean and sport_clean.lower() not in q_clean.lower():
        search_queries.insert(0, f"{q_clean} {sport_clean}")
        if "club" not in q_clean.lower() and "team" not in q_clean.lower():
            search_queries.append(f"{q_clean} club")
    elif kind == "league" and sport_clean and sport_clean.lower() not in q_clean.lower():
        search_queries.append(f"{q_clean} {sport_clean}")

    candidate_qids: list[str] = []
    for sq in search_queries[:2]:
        qs = urllib.parse.urlencode({
            "action": "query",
            "list": "search",
            "srsearch": sq[:100],
            "srlimit": "5",
            "format": "json",
        })
        resp = client.get_json(f"https://www.wikidata.org/w/api.php?{qs}")
        if resp.status != 200 or not resp.body:
            continue
        for h in ((resp.json() or {}).get("query") or {}).get("search") or []:
            qid = str(h.get("title") or "").strip()
            if qid.startswith("Q") and qid not in candidate_qids:
                candidate_qids.append(qid)
        if len(candidate_qids) >= 5:
            break

    if not candidate_qids:
        return None

    ent_qs = urllib.parse.urlencode({
        "action": "wbgetentities",
        "ids": "|".join(candidate_qids[:5]),
        "props": "labels|aliases|descriptions|sitelinks",
        "languages": "en",
        "format": "json",
    })
    e_resp = client.get_json(f"https://www.wikidata.org/w/api.php?{ent_qs}")
    if e_resp.status != 200 or not e_resp.body:
        return None
    ents = (e_resp.json() or {}).get("entities") or {}

    q_norm = _norm_entity_label(q_clean)
    q_tokens = {w for w in q_norm.split() if len(w) >= 3}
    q_wants_subteam = any(
        re.search(rf"\b{re.escape(qual)}\b", q_norm) for qual in _SUBTEAM_QUALIFIERS
    )
    club_suffixes = (
        f"{q_norm} fc",
        f"{q_norm} sc",
        f"{q_norm} se",
        f"{q_norm} ac",
        f"{q_norm} cf",
        f"{q_norm} afc",
        f"{q_norm} fk",
        f"{q_norm} sk",
        f"{q_norm} hc",
        f"{q_norm} bc",
        f"fc {q_norm}",
        f"sc {q_norm}",
        f"ac {q_norm}",
        f"hc {q_norm}",
    )

    best: dict[str, Any] | None = None
    best_rank: tuple[int, int] = (-10**9, -10**9)
    sport_toks = {w for w in re.findall(r"[a-z]+", sport_clean.lower()) if len(w) >= 3}
    for qid in candidate_qids[:5]:
        ent = ents.get(qid) or {}
        desc = str(((ent.get("descriptions") or {}).get("en") or {}).get("value") or "").lower()
        lbl = str(((ent.get("labels") or {}).get("en") or {}).get("value") or "").strip()
        if any(d in desc for d in deny):
            continue
        if not any(h in desc for h in hints):
            continue
        sitelinks = _extract_sitelinks(ent)
        if not sitelinks:
            continue

        alias_vals = [
            str(a.get("value") or "").strip()
            for a in ((ent.get("aliases") or {}).get("en") or [])
            if isinstance(a, dict) and str(a.get("value") or "").strip()
        ]
        cand_norms = [
            _norm_entity_label(v)
            for v in (lbl, *alias_vals, sitelinks.get("en", ""))
            if v
        ]
        cand_norms = [c for c in cand_norms if c]
        lbl_norm = _norm_entity_label(lbl)
        cand_tokens = {tok for cn in cand_norms for tok in cn.split() if len(tok) >= 3}

        if q_tokens:
            if not (q_tokens & cand_tokens) and not any(q_norm in cn for cn in cand_norms):
                continue
        elif q_norm and not any(q_norm in cn for cn in cand_norms):
            continue

        score = 1
        if q_norm and any(cn == q_norm for cn in cand_norms):
            score += 25
        elif kind == "club" and q_norm and any(cn in club_suffixes for cn in cand_norms):
            score += 22
        elif q_tokens and q_tokens.issubset(cand_tokens):
            score += 10

        if not q_wants_subteam:
            desc_norm = _norm_entity_label(desc)
            if any(
                re.search(rf"\b{re.escape(qual)}\b", lbl_norm)
                or re.search(rf"\b{re.escape(qual)}\b", desc_norm)
                for qual in _SUBTEAM_QUALIFIERS
            ):
                score -= 15

        if "en" in sitelinks:
            score += 2
        if sport_toks and any(st in desc for st in sport_toks):
            score += 3
        if kind == "club" and any(w in desc for w in ("football club", "hockey team", "basketball team", "sports club", "ice hockey")):
            score += 2

        rank_key = (score, -min(len(lbl_norm or q_norm), 120))
        if rank_key > best_rank:
            best_rank = rank_key
            best = {"qid": qid, "label": lbl, "description": desc, "sitelinks": sitelinks}
    return best


def _extract_first_wikitable_rows(wikitext: str) -> list[tuple[list[str], list[list[tuple[str, int, int]]]]]:
    """Parse MediaWiki {| ... |} tables into (headers, rows_of_(text, rowspan, colspan))."""
    tables: list[tuple[list[str], list[list[tuple[str, int, int]]]]] = []
    pos = 0
    n = len(wikitext)
    while pos < n and len(tables) < 6:
        start = wikitext.find("{|", pos)
        if start < 0:
            break
        # Find matching |} accounting for nested {| ... |}
        depth = 0
        i = start
        end = -1
        while i < n - 1:
            two = wikitext[i : i + 2]
            if two == "{|":
                depth += 1
                i += 2
                continue
            if two == "|}":
                depth -= 1
                i += 2
                if depth == 0:
                    end = i
                    break
                continue
            i += 1
        if end < 0:
            break
        tbl_body = wikitext[start + 2 : end - 2]
        pos = end

        # If this outer wrapper contains a nested wikitable (common in motorsport pages), skip outer wrapper
        # and let the loop parse the inner table cleanly.
        inner_start = wikitext.find("{|", start + 2, end - 2)
        if inner_start >= 0:
            pos = inner_start
            continue

        headers: list[str] = []
        rows: list[list[tuple[str, int, int]]] = []
        cur_row: list[tuple[str, int, int]] = []
        in_header_row = False

        def _expand_header_row(hrow: list[tuple[str, int, int]]) -> list[str]:
            expanded: list[str] = []
            for cell_txt, _rs, cs in hrow:
                lbl = _strip_wiki_inline(cell_txt).lower()
                expanded.extend([lbl] * max(1, cs))
            return expanded

        for raw_line in tbl_body.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("|+"):
                continue
            if line.startswith("|-"):
                if cur_row:
                    if in_header_row and not headers:
                        headers = _expand_header_row(cur_row)
                    else:
                        rows.append(cur_row)
                    cur_row = []
                in_header_row = False
                continue
            if line.startswith("!"):
                if not cur_row:
                    in_header_row = True
                for seg in re.split(r"!!|\|\|", line[1:]):
                    cur_row.append(_parse_wikitable_cell(seg))
                continue
            if line.startswith("|"):
                if in_header_row and cur_row and not headers:
                    headers = _expand_header_row(cur_row)
                    cur_row = []
                    in_header_row = False
                for seg in _split_wiki_cells(line[1:]):
                    cur_row.append(_parse_wikitable_cell(seg))

        if cur_row:
            if in_header_row and not headers:
                headers = _expand_header_row(cur_row)
            else:
                rows.append(cur_row)
        if headers and rows:
            tables.append((headers, rows))
    return tables


def _split_wiki_cells(line_body: str) -> list[str]:
    """Split a table row line on '||' outside [[...]] and {{...}}."""
    out: list[str] = []
    buf: list[str] = []
    dsq = dcu = 0
    i = 0
    n = len(line_body)
    while i < n:
        two = line_body[i : i + 2]
        if two == "[[":
            dsq += 1
            buf.append(two)
            i += 2
            continue
        if two == "]]" and dsq > 0:
            dsq -= 1
            buf.append(two)
            i += 2
            continue
        if two == "{{":
            dcu += 1
            buf.append(two)
            i += 2
            continue
        if two == "}}" and dcu > 0:
            dcu -= 1
            buf.append(two)
            i += 2
            continue
        if two == "||" and dsq == 0 and dcu == 0:
            out.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(line_body[i])
        i += 1
    out.append("".join(buf))
    return out


def _parse_wikitable_cell(raw_cell: str) -> tuple[str, int, int]:
    """Extract (content, rowspan, colspan) from a MediaWiki cell like 'rowspan=5 | [[Team]]'."""
    seg = raw_cell.strip()
    rowspan = 1
    colspan = 1
    # Check for single '|' separating cell attributes from content outside [[...]] / {{...}}.
    dsq = dcu = 0
    split_at = -1
    i = 0
    n = len(seg)
    while i < n:
        two = seg[i : i + 2]
        if two == "[[":
            dsq += 1
            i += 2
            continue
        if two == "]]" and dsq > 0:
            dsq -= 1
            i += 2
            continue
        if two == "{{":
            dcu += 1
            i += 2
            continue
        if two == "}}" and dcu > 0:
            dcu -= 1
            i += 2
            continue
        if seg[i] == "|" and dsq == 0 and dcu == 0:
            split_at = i
            break
        i += 1

    if split_at >= 0:
        attrs = seg[:split_at]
        content = seg[split_at + 1 :].strip()
        rm = re.search(r'rowspan\s*=\s*"?(\d+)"?', attrs, re.IGNORECASE)
        if rm:
            rowspan = max(1, min(60, int(rm.group(1))))
        cm = re.search(r'colspan\s*=\s*"?(\d+)"?', attrs, re.IGNORECASE)
        if cm:
            colspan = max(1, min(20, int(cm.group(1))))
        return content, rowspan, colspan
    return seg, rowspan, colspan


def _expand_rowspan_grid(rows: list[list[tuple[str, int, int]]], num_cols: int) -> list[list[str]]:
    """Expand rowspan/colspan cells into a regular 2D grid of cell strings."""
    grid: list[list[str]] = []
    carry: dict[int, tuple[str, int]] = {}  # col_idx -> (value, remaining_rows)
    for row in rows:
        out_row: list[str] = [""] * num_cols
        col = 0
        cell_idx = 0
        while col < num_cols:
            if col in carry:
                val, rem = carry[col]
                out_row[col] = val
                if rem <= 1:
                    del carry[col]
                else:
                    carry[col] = (val, rem - 1)
                col += 1
                continue
            if cell_idx >= len(row):
                break
            val, rs, cs = row[cell_idx]
            cell_idx += 1
            for offset in range(cs):
                if col + offset < num_cols:
                    out_row[col + offset] = val
                    if rs > 1:
                        carry[col + offset] = (val, rs - 1)
            col += cs
        grid.append(out_row)
    return grid


def _is_plausible_person_name(name: str) -> bool:
    if not name or len(name) < 3:
        return False
    low = name.lower()
    if low in _NON_PERSON_CELL_VALUES:
        return False
    if len(re.findall(r"[A-Za-z\u00c0-\u024f\u0400-\u04ff]", name)) < 3:
        return False
    if re.fullmatch(r"[\d\s\-\u2013\u2014.,/#]+", name):
        return False
    return True


def parse_wikimedia_roster_players(
    wikitext: str,
    team_name: str,
    *,
    season: int | None = None,
    max_players: int = 35,
) -> list[dict[str, Any]]:
    """Extract active player entities from Wikipedia sports roster/squad templates or wikitables."""
    if not wikitext or not team_name:
        return []
    text = _WIKI_COMMENT_RE.sub("", wikitext)
    stop_m = _WIKI_ROSTER_STOP_RE.search(text)
    if stop_m:
        text = text[: stop_m.start()]

    current_year = datetime.now(timezone.utc).year
    roster_season = current_year
    del season

    extracted: list[tuple[str, str]] = []
    seen_names: set[str] = set()

    def _add(raw_name: str, raw_pos: str = "") -> None:
        clean_n = _clean_sports_term(_strip_wiki_inline(raw_name))
        if not _is_plausible_person_name(clean_n):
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

    # 2. Football / Soccer {{Fs player}} / {{Football squad player}} / localized templates.
    for m in _WIKI_FS_PLAYER_TPL_RE.finditer(text):
        params = _parse_tpl_params(m.group(1))
        pname = (
            params.get("name")
            or params.get("név")
            or params.get("játékos")
            or params.get("4")
            or params.get("3")
            or ""
        )
        pos_val = (
            params.get("pos")
            or params.get("poszt")
            or params.get("3" if params.get("4") else "2")
            or ""
        )
        if pname:
            _add(pname, pos_val)

    # 3. NFL / MLB positional player templates.
    for m in _WIKI_POS_ARG_PLAYER_TPL_RE.finditer(text):
        params = _parse_tpl_params(m.group(1))
        pname = params.get("2") or params.get("name") or ""
        if pname:
            _add(pname, params.get("pos") or "")

    # 4. Generic multilingual squad wikitable fallback (for clubs/sports using plain wikitables).
    if not extracted:
        for headers, rows in _extract_first_wikitable_rows(text):
            name_cols: list[int] = []
            pos_col = -1
            for ci, h in enumerate(headers):
                if any(k in h for k in ("player", "name", "név", "játékos", "spieler", "jugador", "joueur", "giocatore", "zawodnik", "speler", "athlete")):
                    name_cols.append(ci)
                elif pos_col < 0 and any(k in h for k in ("pos", "poszt", "role", "position")):
                    pos_col = ci
            if not name_cols:
                continue
            grid = _expand_rowspan_grid(rows, len(headers))
            for r in grid:
                raw_p = r[pos_col] if (0 <= pos_col < len(r)) else ""
                for nc in name_cols:
                    raw_n = r[nc] if nc < len(r) else ""
                    for part in _strip_wiki_inline(raw_n, preserve_newlines=True).splitlines():
                        _add(part, raw_p)
            if extracted:
                break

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


def fetch_wikimedia_sports_rosters(
    client: HardenedHttpClient,
    team_names: list[str],
    *,
    season: int | None = None,
    sport: str = "",
    preferred_lang: str = "",
    allow_wikidata: bool = True,
    max_players_per_team: int = 35,
) -> dict[str, Any]:
    """Fetch free full team rosters from api.wikimedia.org:443 (+ Wikidata sitelink disambiguation)."""
    entities: list[dict[str, Any]] = []
    seen_athletes: set[str] = set()
    teams_resolved: list[str] = []
    warnings: list[str] = []
    sport_low = str(sport or "").strip().lower()
    pref_lang = str(preferred_lang or "").strip().lower().split("-", 1)[0]
    is_football = any(k in sport_low for k in ("soccer", "football", "premier", "liga", "bundesliga", "serie a", "ligue 1", "champions", "nb ii", "nb i", "nemzeti"))

    def _parse_page_source(src: str, team_label: str) -> list[dict[str, Any]]:
        if not src:
            return []
        tr_m = _WIKI_ROSTER_TRANSCLUDE_RE.search(src)
        if tr_m:
            sub_tpl = _fetch_wikimedia_en_source(client, f"Template:{tr_m.group(1).strip()}")
            if sub_tpl:
                parsed = parse_wikimedia_roster_players(
                    sub_tpl, team_label, season=season, max_players=max_players_per_team
                )
                if parsed:
                    return parsed
        sec_m = _WIKI_SQUAD_SECTION_RE.search(src)
        chunk = src[sec_m.start() : sec_m.start() + 35000] if sec_m else src[:35000]
        return parse_wikimedia_roster_players(
            chunk, team_label, season=season, max_players=max_players_per_team
        )

    for raw_team in [t for t in team_names if str(t or "").strip()][:2]:
        team = _clean_sports_term(raw_team)
        if not team:
            continue
        try:
            players: list[dict[str, Any]] = []
            # 1. Direct Template:<Team> roster (NHL, NBA, NFL, MLB, MLS, WNBA) - 1 tiny request.
            tpl_src = _fetch_wikimedia_en_source(client, f"Template:{team} roster")
            if tpl_src:
                players = parse_wikimedia_roster_players(
                    tpl_src, team, season=season, max_players=max_players_per_team
                )
            # 2. Direct English Wikipedia page (follows #REDIRECT) + common football suffixes.
            if not players:
                page_candidates = [team]
                if is_football and not team.lower().endswith(("f.c.", "fc", "cf", "c.f.", "sc", "s.c.", "sk", "fk")):
                    page_candidates.extend([f"{team} F.C.", f"{team} FC", f"{team} SC"])
                for p_title in page_candidates:
                    page_src = _fetch_wikimedia_en_source(client, p_title)
                    if not page_src:
                        continue
                    players = _parse_page_source(page_src, team)
                    if players:
                        break
            # 3. Universal Wikidata sports-club sitelink fallback (covers niche/European clubs + local wikis).
            if not players and allow_wikidata:
                wd_club = resolve_wikidata_sports_entity(client, team, kind="club", sport=sport)
                if wd_club and wd_club.get("sitelinks"):
                    sitelinks = wd_club["sitelinks"]
                    lang_order: list[str] = []
                    for lc in ("en", pref_lang, *_LOCAL_WIKI_PRIORITY, *sorted(sitelinks.keys())):
                        if lc and lc in sitelinks and lc not in lang_order:
                            lang_order.append(lc)
                    for lc in lang_order[:3]:
                        sl_title = sitelinks.get(lc)
                        if not sl_title:
                            continue
                        p_src = fetch_wikimedia_page_source(client, sl_title, wiki_lang=lc)
                        if not p_src:
                            continue
                        players = _parse_page_source(p_src, team)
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
        except Exception as exc:
            logger.warning("Wikimedia team roster fetch failed for %r: %s", team, exc)
            continue

    return {
        "source": "wikimedia_roster",
        "found": bool(entities),
        "entities": entities,
        "teams_resolved": teams_resolved,
        "warnings": warnings,
    }


def parse_wikimedia_season_grid(
    wikitext: str,
    series_name: str,
    *,
    season: int,
    max_teams: int = 25,
    max_athletes: int = 60,
) -> list[dict[str, Any]]:
    """Parse season-level Teams and drivers / riders / Entries wikitables (F1/F2/F3/F4/MotoGP/IndyCar/Cycling)."""
    if not wikitext:
        return []
    text = _WIKI_COMMENT_RE.sub("", wikitext)
    sec_m = _WIKI_GRID_SECTION_RE.search(text)
    if not sec_m:
        return []
    chunk = text[sec_m.start() : sec_m.start() + 50000]
    # Stop at the next top-level == Heading == after the grid section
    next_h = re.search(r"\n==[^=].*?==", chunk[len(sec_m.group(0)) :])
    if next_h:
        chunk = chunk[: len(sec_m.group(0)) + next_h.start()]

    teams_out: list[dict[str, Any]] = []
    athletes_out: list[dict[str, Any]] = []
    seen_teams: set[str] = set()
    seen_athletes: set[str] = set()

    for headers, rows in _extract_first_wikitable_rows(chunk):
        team_cols: list[int] = []
        athlete_cols: list[int] = []
        for ci, h in enumerate(headers):
            if any(k in h for k in ("team", "entrant", "constructor", "squad", "manufacturer")):
                team_cols.append(ci)
            if any(k in h for k in ("driver", "rider", "pilot", "player", "cyclist", "competitor", "athlete", "name")):
                athlete_cols.append(ci)
        if not team_cols and not athlete_cols:
            continue

        grid = _expand_rowspan_grid(rows, len(headers))
        for r in grid:
            t_clean = ""
            for tc in team_cols:
                if tc >= len(r):
                    continue
                cleaned_t = _strip_wiki_inline(r[tc], preserve_newlines=True)
                raw_t = cleaned_t.splitlines()[0] if cleaned_t else ""
                cand_t = _clean_sports_term(raw_t)
                if cand_t and _is_plausible_person_name(cand_t):
                    t_clean = cand_t
                    if t_clean.lower() not in seen_teams and len(teams_out) < max_teams:
                        seen_teams.add(t_clean.lower())
                        teams_out.append({
                            "name": t_clean,
                            "entity_type": "team",
                            "gender": "",
                            "role": _clean_sports_term(series_name)[:60],
                            "short_desc": "",
                            "prominence": 36.0,
                            "season": season,
                            "trust_tier": "external_structured",
                            "aliases": [],
                            "source_kind": "wikimedia_roster",
                            "license_info": "CC BY-SA 4.0",
                        })
                    break
            for ac in athlete_cols:
                if ac >= len(r):
                    continue
                cleaned_cell = _strip_wiki_inline(r[ac], preserve_newlines=True)
                for line_part in cleaned_cell.splitlines():
                    a_clean = _clean_sports_term(line_part)
                    if (
                        a_clean
                        and _is_plausible_person_name(a_clean)
                        and a_clean.lower() not in seen_athletes
                        and a_clean.lower() != t_clean.lower()
                        and len(athletes_out) < max_athletes
                    ):
                        seen_athletes.add(a_clean.lower())
                        athletes_out.append({
                            "name": a_clean,
                            "entity_type": "athlete",
                            "gender": "",
                            "role": (t_clean or _clean_sports_term(series_name))[:80],
                            "short_desc": "",
                            "prominence": max(20.0, round(35.0 - len(athletes_out) * 0.25, 2)),
                            "season": season,
                            "trust_tier": "external_structured",
                            "aliases": [],
                            "source_kind": "wikimedia_roster",
                            "license_info": "CC BY-SA 4.0",
                        })
        if teams_out or athletes_out:
            break

    return teams_out + athletes_out


def fetch_wikimedia_season_grid(
    client: HardenedHttpClient,
    series_title: str,
    *,
    season: int | None = None,
    sport: str = "",
    sitelink_en: str = "",
    allow_wikidata: bool = True,
) -> dict[str, Any]:
    """Fetch a season-level Teams & Drivers/Riders/Entries grid from api.wikimedia.org:443."""
    title = str(series_title or "").strip()
    if not title:
        return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": []}

    current_year = datetime.now(timezone.utc).year
    req_year = int(season) if (isinstance(season, int) and not isinstance(season, bool) and 1900 <= season <= 2100) else current_year
    years = [req_year] if (isinstance(season, int) and 1900 <= season <= 2100) else [current_year, current_year - 1]

    candidates: list[tuple[str, int]] = []
    seen_c: set[str] = set()
    for yr in years:
        for base in (sitelink_en, title):
            b = str(base or "").strip()
            if b and f"{yr} {b}".lower() not in seen_c:
                seen_c.add(f"{yr} {b}".lower())
                candidates.append((f"{yr} {b}", yr))

    try:
        for page_name, yr in candidates[:3]:
            src = _fetch_wikimedia_en_source(client, page_name)
            if src:
                ents = parse_wikimedia_season_grid(src, title, season=yr)
                if ents:
                    return {"source": "wikimedia_roster", "found": True, "entities": ents, "warnings": []}

        # Fallback: resolve season page title via Wikidata CirrusSearch (e.g. "2026 Formula 4 Italy" -> "2026 Italian F4 Championship")
        if allow_wikidata:
            for yr in years[:1]:
                wd_season = resolve_wikidata_sports_entity(client, f"{yr} {title}", kind="league", sport=sport)
                en_title = ((wd_season or {}).get("sitelinks") or {}).get("en")
                if en_title and en_title.lower() not in seen_c:
                    src = _fetch_wikimedia_en_source(client, en_title)
                    if src:
                        ents = parse_wikimedia_season_grid(src, wd_season.get("label") or title, season=yr)
                        if ents:
                            return {"source": "wikimedia_roster", "found": True, "entities": ents, "warnings": []}
    except RateLimitedError:
        return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": ["wikimedia_roster_rate_limited"]}
    except Exception as exc:
        logger.warning("Wikimedia season grid lookup failed for %r: %s", title, exc)

    return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": []}


def parse_wikimedia_combat_card(
    wikitext: str,
    event_label: str,
    *,
    season: int | None = None,
    max_fighters: int = 36,
) -> list[dict[str, Any]]:
    """Parse combat sports event cards (UFC/MMA/Boxing/Wrestling) from {{MMAevent bout}} or fight-card tables."""
    if not wikitext:
        return []
    text = _WIKI_COMMENT_RE.sub("", wikitext)
    sec_m = _WIKI_COMBAT_SECTION_RE.search(text)
    chunk = text[sec_m.start() : sec_m.start() + 35000] if sec_m else text[:35000]
    current_year = datetime.now(timezone.utc).year
    tag_season = int(season) if (isinstance(season, int) and 1900 <= season <= 2100) else current_year

    extracted: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(raw_name: str, weight: str = "") -> None:
        clean_n = _clean_sports_term(_strip_wiki_inline(raw_name))
        if not _is_plausible_person_name(clean_n) or clean_n.lower() in seen:
            return
        seen.add(clean_n.lower())
        extracted.append((clean_n, _clean_sports_term(_strip_wiki_inline(weight))))

    # 1. {{MMAevent bout | Weight | Fighter 1 | def./vs. | Fighter 2 | ...}}
    for m in _WIKI_MMA_BOUT_RE.finditer(chunk):
        params = _parse_tpl_params(m.group(1))
        weight = params.get("1") or ""
        f1 = params.get("2") or ""
        f2 = params.get("4") or ""
        if f1:
            _add(f1, weight)
        if f2:
            _add(f2, weight)

    # 2. Generic fight-card wikitable fallback (skipping method/round/time/notes columns & method phrases)
    _combat_skip_hdrs = ("method", "round", "time", "notes", "stipulation", "weight", "class", "result", "no.", "date", "location")
    _combat_method_re = re.compile(
        r"\b(?:decision|knockout|technical|submission|disqualification|no\s+contest|championship|"
        r"unanimous|split|majority|forfeit|referee|stoppage|choke|armbar|punches|head\s+kick)\b|"
        r"^(?:ko|tko|ud|sd|md|sub|dq|nc)\b",
        re.IGNORECASE,
    )
    if not extracted:
        for headers, rows in _extract_first_wikitable_rows(chunk):
            if not any(k in " ".join(headers) for k in ("weight", "fighter", "boxer", "bout", "match", "method")):
                continue
            fighter_cols = [
                ci for ci, h in enumerate(headers)
                if not any(sk in h for sk in _combat_skip_hdrs)
            ]
            weight_col = next((ci for ci, h in enumerate(headers) if "weight" in h or "class" in h), -1)
            grid = _expand_rowspan_grid(rows, len(headers))
            for r in grid:
                weight = _strip_wiki_inline(r[weight_col]) if (0 <= weight_col < len(r)) else ""
                for ci in fighter_cols:
                    if ci >= len(r):
                        continue
                    c_txt = _strip_wiki_inline(r[ci])
                    if not c_txt or c_txt.lower() in ("def.", "vs.", "vs", "draw", "nc"):
                        continue
                    if _combat_method_re.search(c_txt):
                        continue
                    _add(c_txt, weight)

    entities: list[dict[str, Any]] = []
    for idx, (fname, weight) in enumerate(extracted[:max_fighters]):
        role_str = f"{weight}, {event_label}" if weight else event_label
        entities.append({
            "name": fname,
            "entity_type": "athlete",
            "gender": "",
            "role": role_str[:80],
            "short_desc": "",
            "prominence": max(24.0, round(38.0 - idx * 0.4, 2)),
            "season": tag_season,
            "trust_tier": "external_structured",
            "aliases": [],
            "source_kind": "wikimedia_roster",
            "license_info": "CC BY-SA 4.0",
        })
    return entities


def fetch_wikimedia_combat_card(
    client: HardenedHttpClient,
    event_title: str,
    *,
    season: int | None = None,
    sport: str = "",
) -> dict[str, Any]:
    """Fetch fighter roster for a combat sports event card (e.g. 'UFC 300', 'UFC 310 - Pantoja vs Asakura')."""
    raw = str(event_title or "").strip()
    if not raw:
        return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": []}
    if not (_COMBAT_EVENT_HINT_RE.search(raw) or any(k in str(sport or "").lower() for k in ("mma", "fight", "ufc", "boxing", "wrestling", "combat"))):
        return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": []}

    # Extract clean event card title (e.g. "UFC 300" from "UFC 300 - Pereira vs Hill - WEBDL-1080p")
    clean_ev = re.sub(r"\s*(?:\[.*$|-\s*(?:WEBDL|WEB-DL|HDTV|720p|1080p|2160p|sportarr-ev-).*$)", "", raw, flags=re.IGNORECASE).strip()
    card_candidates: list[str] = []
    m_num = re.search(r"\b((?:UFC|Bellator|PFL|KSW|RIZIN|WrestleMania)\s+\d+)\b", clean_ev, re.IGNORECASE)
    if m_num:
        card_candidates.append(m_num.group(1).strip())
    if " - " in clean_ev:
        card_candidates.append(clean_ev.split(" - ", 1)[0].strip())
    if clean_ev not in card_candidates:
        card_candidates.append(clean_ev)

    try:
        for cand in dict.fromkeys(c for c in card_candidates if len(c) >= 4):
            src = _fetch_wikimedia_en_source(client, cand)
            if src:
                ents = parse_wikimedia_combat_card(src, cand, season=season)
                if ents:
                    return {"source": "wikimedia_roster", "found": True, "entities": ents, "warnings": []}
    except RateLimitedError:
        return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": ["wikimedia_roster_rate_limited"]}
    except Exception as exc:
        logger.warning("Wikimedia combat card lookup failed for %r: %s", clean_ev, exc)
    return {"source": "wikimedia_roster", "found": False, "entities": [], "warnings": []}


def fetch_thesportsdb_individual_matchup(
    client: HardenedHttpClient,
    competitor_names: list[str],
    *,
    api_key: str = "",
    sport: str = "",
    season: int | None = None,
) -> list[dict[str, Any]]:
    """Resolve full-name (2+ word) individual competitors (Tennis, Boxing, MMA, Darts) via free TheSportsDB searchplayers.php."""
    key = (api_key or "").strip() or "123"
    encoded_key = urllib.parse.quote(key, safe="")
    sport_low = str(sport or "").strip().lower()
    current_year = datetime.now(timezone.utc).year
    tag_season = int(season) if (isinstance(season, int) and 1900 <= season <= 2100) else current_year
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_name in competitor_names[:2]:
        clean_n = _clean_sports_term(raw_name)
        # Require 2+ words to prevent surname-only false matches (e.g. 'Alcaraz' -> wrong sport).
        if not clean_n or len(clean_n.split()) < 2:
            continue
        try:
            qs = urllib.parse.urlencode({"p": clean_n[:80]})
            resp = client.get_json(f"https://www.thesportsdb.com/api/v1/json/{encoded_key}/searchplayers.php?{qs}")
            if resp.status != 200 or not resp.body:
                continue
            rows = [r for r in ((resp.json() or {}).get("player") or []) if isinstance(r, dict)]
            target_norm = _norm_entity_label(clean_n)
            exact_rows = [
                r for r in rows
                if _norm_entity_label(_clean_sports_term(r.get("strPlayer"))) == target_norm
            ]
            picked = None
            if sport_low:
                picked = next(
                    (r for r in exact_rows if sport_low in str(r.get("strSport") or "").lower()),
                    None,
                )
            if picked is None and exact_rows:
                # Only fall back to an exact name without sport match when no sport filter was requested
                # or the record omits strSport.
                if not sport_low:
                    picked = exact_rows[0]
                else:
                    picked = next(
                        (r for r in exact_rows if not str(r.get("strSport") or "").strip()),
                        None,
                    )
            if picked is None:
                continue
            pname = _clean_sports_term(picked.get("strPlayer"))
            if not pname or pname.lower() in seen:
                continue
            seen.add(pname.lower())
            p_sport = _clean_sports_term(picked.get("strSport") or sport or "")
            out.append({
                "name": pname,
                "entity_type": "athlete",
                "gender": str(picked.get("strGender") or "").strip().lower() if str(picked.get("strGender") or "").strip().lower() in ("male", "female") else "",
                "role": p_sport[:60],
                "short_desc": "",
                "prominence": 38.0,
                "season": tag_season,
                "trust_tier": "external_structured",
                "aliases": [],
                "source_kind": "thesportsdb",
                "license_info": "TheSportsDB API",
            })
        except RateLimitedError:
            break
        except Exception as exc:
            logger.warning("TheSportsDB individual player lookup failed for %r: %s", clean_n, exc)
            continue
    return out
