"""Lexical entity matching (short ASCII, inflections, CJK/anime), Season Pre-Scan, and human-sub harvesting."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from typing import Any

from cm_security import clean_text, normalize_lang, validate_no_injection

_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_ASCII_TOKEN_RE = re.compile(r"^[A-Za-z0-9]+$")
_TAG_STRIP_RE = re.compile(r"</?[A-Za-z][^<>]*>|\{\\[^{}]*\}")

# Japanese honorific suffixes attached to romanized or CJK character names.
_JP_HONORIFICS_LATIN = ("san", "sama", "kun", "chan", "sensei", "senpai", "dono", "shi")
_JP_HONORIFICS_CJK = ("さん", "様", "さま", "くん", "君", "ちゃん", "先生", "先輩", "殿")
_JP_HONORIFIC_PATTERN_LATIN = re.compile(
    r"([A-Z][a-z]{1,24})-(san|sama|kun|chan|sensei|senpai|dono|shi)\b"
)
_JP_HONORIFIC_PATTERN_CJK = re.compile(
    r"([\u3040-\u30ff\u4e00-\u9fff]{1,12})(さん|様|さま|くん|君|ちゃん|先生|先輩|殿)"
)

# Common English / European sentence-start words never mined as proper nouns.
_STOPWORDS = frozenset({
    "the", "and", "but", "for", "nor", "not", "you", "your", "yours", "she", "her", "hers",
    "him", "his", "they", "them", "their", "theirs", "this", "that", "these", "those",
    "what", "when", "where", "which", "who", "whom", "whose", "why", "how", "here", "there",
    "then", "than", "now", "just", "only", "very", "really", "maybe", "perhaps", "please",
    "sorry", "thanks", "thank", "yes", "yeah", "nope", "okay", "well", "look", "listen",
    "wait", "stop", "come", "going", "got", "get", "let", "lets", "hey", "hello", "good",
    "morning", "evening", "night", "today", "tomorrow", "yesterday", "right", "left", "back",
    "down", "over", "under", "again", "still", "never", "always", "everyone", "someone",
    "anyone", "nobody", "nothing", "something", "anything", "everything", "because", "before",
    "after", "while", "until", "about", "into", "from", "with", "without", "have", "has",
    "had", "will", "would", "could", "should", "must", "might", "can", "cant", "dont",
    "didnt", "wont", "isnt", "arent", "wasnt", "werent", "been", "being", "were", "was",
    "are", "all", "any", "some", "many", "much", "more", "most", "other", "another", "first",
    "second", "third", "last", "next", "new", "old", "man", "men", "woman", "women", "boy",
    "girl", "god", "lord", "sir", "maam", "miss", "mrs", "mr", "dr", "professor", "captain",
    "doctor", "officer", "detective", "agent", "king", "queen", "prince", "princess",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "our", "ours", "out", "off", "too", "also", "even", "such", "own", "same", "both",
    "each", "few", "little", "big", "great", "long", "short", "high", "low", "true", "false",
    "tell", "ask", "find", "give", "call", "bring", "take", "keep", "send", "meet", "save",
    "kill", "help", "leave", "watch", "follow", "protect", "trust", "remember", "forget",
    "know", "think", "feel", "hear", "see", "say", "speak", "talk", "run", "walk", "stay",
    "hold", "open", "close", "turn", "move", "check", "show", "make", "put", "set", "try",
    "use", "need", "want", "love", "hate", "fear", "join", "fight", "serve", "warn", "stop",
    "english", "spanish", "french", "german", "italian", "russian", "japanese", "korean",
    "chinese", "hungarian", "american", "british", "european", "latin", "arabic", "portuguese",
    "dutch", "polish", "swedish", "greek", "indian", "mexican", "canadian", "australian",
    "irish", "scottish", "african", "asian",
    "lieutenant", "sergeant", "inspector", "commander", "general", "colonel", "major",
    "admiral", "corporal", "private", "president", "senator", "governor", "mayor", "minister",
    "chief", "boss", "duke", "madam", "mister", "judge", "sheriff", "warden", "marshal",
    "director", "father", "mother", "brother", "sister", "uncle", "aunt",
})

# Multi-word or mid-sentence capitalized proper noun pattern for deterministic Season Pre-Scan.
# Strictly separate Unicode uppercase (Lu) vs lowercase (Ll) letters so accented lowercase words
# like "écoute école" never match as capitalized proper nouns.
_LATIN_EXT_UPPER = "".join(
    chr(cp) for cp in range(0x00C0, 0x0250) if unicodedata.category(chr(cp)) == "Lu"
)
_LATIN_EXT_LOWER = "".join(
    chr(cp) for cp in range(0x00C0, 0x0250) if unicodedata.category(chr(cp)) == "Ll"
)
_UPPER_CLASS = "A-Z" + _LATIN_EXT_UPPER
_LOWER_CLASS = "a-z" + _LATIN_EXT_LOWER
_PROPER_MULTI_RE = re.compile(
    rf"\b([{_UPPER_CLASS}][{_LOWER_CLASS}]{{2,20}}(?:\s+[{_UPPER_CLASS}][{_LOWER_CLASS}]{{2,20}}){{1,2}})\b"
)
_PROPER_SINGLE_RE = re.compile(rf"\b([{_UPPER_CLASS}][{_LOWER_CLASS}]{{2,24}})\b")
_PROPER_MID_SENTENCE_RE = re.compile(
    rf"(?<=[{_LOWER_CLASS},;:])\s+([{_UPPER_CLASS}][{_LOWER_CLASS}]{{2,20}})\b"
)
_SPEAKER_LABEL_RE = re.compile(r"^\s*([A-Z][A-Za-z]{2,20}):\s+")

# Common agglutinative / possessive suffixes allowed on longer (>= 4 char) Latin proper nouns.
_INFLECTION_SUFFIX_RE = (
    r"(?:['\u2019]s|s['\u2019]|nak|nek|t[\u00f3o]l|t[\u0151o\u00f6]l|ban|ben|val|vel"
    r"|ba|be|ra|re|hoz|hez|h[\u00f6o]z|n[\u00e1a]l|n[\u00e9e]l|ig|k[\u00e9e]nt"
    r"|en|es|em|om|ov|ev|a|e|i|o|u|t|k|s)?"
)


def has_cjk(text: str) -> bool:
    """Return True if text contains Japanese, Chinese, or Korean characters."""
    return bool(_CJK_CHAR_RE.search(text or ""))


def strip_subtitle_markup(text: str) -> str:
    """Strip HTML/ASS subtitle formatting tags from a cue line."""
    return _TAG_STRIP_RE.sub("", text or "").strip()


def fold_diacritics(text: str) -> str:
    """Fold Latin diacritics to ASCII equivalents for fallback matching on longer names."""
    if not text or text.isascii():
        return text
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def detect_script(text: str) -> str:
    """Return a coarse script tag for an alias surface form."""
    if not text:
        return "latin"
    if re.search(r"[\u3040-\u30ff]", text):
        return "japanese"
    if re.search(r"[\uac00-\ud7af]", text):
        return "hangul"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "han"
    if re.search(r"[\u0400-\u04ff]", text):
        return "cyrillic"
    if re.search(r"[\u0600-\u06ff]", text):
        return "arabic"
    if re.search(r"[\u0590-\u05ff]", text):
        return "hebrew"
    return "latin"


def build_surface_pattern(surface: str) -> re.Pattern[str] | None:
    """Compile a precision-tuned regex for matching a surface form in subtitle cues.

    Rules:
    - CJK forms: normalized substring matching (plus optional Japanese honorifics).
    - Short ASCII tokens (<= 3 chars like 'Al', 'Ed', 'Vi', 'Ma', 'Neo'):
      strictly case-sensitive on word boundaries so 'always'/'made'/'video' never false-match.
    - Longer Latin forms (>= 4 chars): case-insensitive word-boundary start with possessive/case
      suffix support (Morpheus's, Hungarian/German/Slavic inflections, Japanese -san/-sama).
    """
    term = clean_text(surface, max_chars=80)
    if not term:
        return None
    if has_cjk(term):
        escaped = re.escape(term)
        return re.compile(escaped)
    if len(term) <= 3 and _ASCII_TOKEN_RE.match(term):
        escaped = re.escape(term)
        return re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?:['\u2019]s)?(?![A-Za-z0-9_])")
    escaped = re.escape(term)
    if len(term) >= 4 and " " not in term and _ASCII_TOKEN_RE.match(fold_diacritics(term)):
        honorifics = "|".join(_JP_HONORIFICS_LATIN)
        return re.compile(
            rf"(?<!\w){escaped}(?:-(?:{honorifics})|{_INFLECTION_SUFFIX_RE})(?!\w)",
            re.IGNORECASE,
        )
    return re.compile(rf"(?<!\w){escaped}(?:['\u2019]s)?(?!\w)", re.IGNORECASE)


def match_term_in_text(surface: str, haystack: str, folded_haystack: str | None = None) -> bool:
    """Return True if surface form appears in haystack under lexical hygiene rules."""
    term = clean_text(surface, max_chars=80)
    if not term or not haystack:
        return False
    pattern = build_surface_pattern(term)
    if pattern is None:
        return False
    if pattern.search(haystack):
        return True
    # Diacritic-folded fallback only for longer (>= 4 chars) non-CJK Latin names.
    if not has_cjk(term) and len(term) >= 4:
        folded_term = fold_diacritics(term)
        if folded_term != term:
            f_hay = folded_haystack if folded_haystack is not None else fold_diacritics(haystack)
            f_pat = build_surface_pattern(folded_term)
            if f_pat is not None and f_pat.search(f_hay):
                return True
    return False


def extract_honorific_mentions(cues: list[str]) -> list[dict[str, str]]:
    """Extract character + Japanese honorific pairs from cues for register/alias hints."""
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cue in cues:
        plain = strip_subtitle_markup(cue)
        for name, hon in _JP_HONORIFIC_PATTERN_LATIN.findall(plain):
            key = (name, hon.lower())
            if key not in seen and name.lower() not in _STOPWORDS:
                seen.add(key)
                found.append({"name": name, "honorific": hon.lower(), "surface": f"{name}-{hon}"})
        for name, hon in _JP_HONORIFIC_PATTERN_CJK.findall(plain):
            key = (name, hon)
            if key not in seen:
                seen.add(key)
                found.append({"name": name, "honorific": hon, "surface": f"{name}{hon}"})
    return found


def mine_season_prescan_entities(
    episodes: list[dict[str, Any]],
    *,
    min_episode_count_for_promote: int = 2,
    min_single_episode_mentions: int = 3,
    max_entities: int = 120,
) -> list[dict[str, Any]]:
    """Deterministic Season Pre-Scan miner across multiple episode cue lists.

    Each item in `episodes`:
        {"season": int, "episode": int, "source_sub_sha256": str, "cues": [str], "source_lang": str}

    Anti-poisoning invariant:
    - Entities seen across >= 2 DISTINCT (season, episode) pairs are promoted to
      trust_tier="promoted" (SOURCE-SIDE ENTITY ONLY, empty target_term).
    - Entities seen in 1 episode with >= min_single_episode_mentions stay in "candidate".
    - Re-scanning the same (season, episode) never double-counts toward promotion.
    """
    ep_sets: dict[str, set[tuple[int, int]]] = defaultdict(set)
    counts: Counter[str] = Counter()
    canonical_case: dict[str, Counter[str]] = defaultdict(Counter)
    ep_shas: dict[str, set[str]] = defaultdict(set)
    honorifics_by_name: dict[str, set[str]] = defaultdict(set)

    for ep in episodes:
        season = int(ep.get("season") or 0)
        episode = int(ep.get("episode") or 0)
        ep_key = (season, episode)
        sub_sha = str(ep.get("source_sub_sha256") or "")
        cues = ep.get("cues") or []
        ep_local_counts: Counter[str] = Counter()

        for raw_cue in cues:
            plain = strip_subtitle_markup(str(raw_cue))
            if not plain:
                continue
            # Speaker prefixes like "MORPHEUS: ..." or "Trinity: ..."
            sp = _SPEAKER_LABEL_RE.match(plain)
            if sp:
                token = clean_text(sp.group(1), max_chars=50)
                if token.lower() not in _STOPWORDS:
                    ep_local_counts[token] += 1
            for m in _PROPER_MULTI_RE.findall(plain):
                parts = m.split()
                while parts and parts[0].lower() in _STOPWORDS:
                    parts.pop(0)
                while parts and parts[-1].lower() in _STOPWORDS:
                    parts.pop()
                if not parts:
                    continue
                cleaned_m = " ".join(parts)
                if len(cleaned_m) >= 3:
                    ep_local_counts[cleaned_m] += 1
            for m in _PROPER_MID_SENTENCE_RE.findall(plain):
                if m.lower() not in _STOPWORDS:
                    ep_local_counts[m] += 1
            for hon in extract_honorific_mentions([plain]):
                name = hon["name"]
                ep_local_counts[name] += 1
                honorifics_by_name[name.lower()].add(hon["surface"])

        for surface, cnt in ep_local_counts.items():
            ok, _ = validate_no_injection(surface, strict_name=True)
            if not ok:
                continue
            key = surface.lower()
            counts[key] += cnt
            canonical_case[key][surface] += cnt
            if ep_key != (0, 0):
                ep_sets[key].add(ep_key)
            if sub_sha:
                ep_shas[key].add(sub_sha)

    results: list[dict[str, Any]] = []
    for key, total_mentions in counts.most_common(max_entities * 2):
        distinct_eps = sorted(ep_sets.get(key, set()))
        if len(distinct_eps) >= min_episode_count_for_promote:
            tier = "promoted"
        elif total_mentions >= min_single_episode_mentions:
            tier = "candidate"
        else:
            continue
        best_name = canonical_case[key].most_common(1)[0][0]
        results.append({
            "canonical_name": best_name,
            "entity_type": "person",
            "trust_tier": tier,
            "distinct_episodes": [f"S{s:02d}E{e:02d}" for s, e in distinct_eps],
            "mentions": total_mentions,
            "aliases": sorted(honorifics_by_name.get(key, set())),
            "source_sub_shas": sorted(ep_shas.get(key, set())),
            "origin": "prescan",
        })
        if len(results) >= max_entities:
            break
    return results


def harvest_human_sub_glossary(
    known_entities: list[str],
    source_cues: list[str],
    target_cues: list[str],
    source_lang: str,
    target_lang: str,
    *,
    min_pair_hits: int = 2,
) -> list[dict[str, Any]]:
    """Harvest glossary rules from aligned source + trusted non-AI human target subtitles.

    Only aligns known source entities to recurring surface forms in the paired target cues.
    Output carries origin="human_sub" and trust_tier="human_sub" when consistent.
    """
    src_l = normalize_lang(source_lang)
    tgt_l = normalize_lang(target_lang)
    if not tgt_l or not known_entities:
        return []
    pair_len = min(len(source_cues), len(target_cues))
    if pair_len == 0:
        return []

    clean_src = [strip_subtitle_markup(str(c)) for c in source_cues[:pair_len]]
    clean_tgt = [strip_subtitle_markup(str(c)) for c in target_cues[:pair_len]]
    harvested: list[dict[str, Any]] = []

    for ent in known_entities:
        term = clean_text(ent, max_chars=50)
        if not term:
            continue
        pat = build_surface_pattern(term)
        if pat is None:
            continue
        matched_target_lines = [clean_tgt[i] for i in range(pair_len) if pat.search(clean_src[i])]
        if len(matched_target_lines) < min_pair_hits:
            continue
        # Check if the exact source term appears verbatim in target (DNT / kept name).
        verbatim_hits = sum(1 for line in matched_target_lines if pat.search(line))
        if verbatim_hits >= min_pair_hits and verbatim_hits / len(matched_target_lines) >= 0.6:
            harvested.append({
                "source_lang": src_l,
                "target_lang": tgt_l,
                "source_term": term,
                "target_term": term,
                "dnt": True,
                "trust_tier": "human_sub",
                "origin": "human_sub",
                "note": "Kept verbatim in reference subtitle",
            })
            continue
        # Otherwise mine recurring capitalized or CJK spans across the matched target cues.
        cand_counts: Counter[str] = Counter()
        for line in matched_target_lines:
            tokens_in_line: set[str] = set()
            for m in _PROPER_MULTI_RE.findall(line):
                tokens_in_line.add(m)
                parts = m.split()
                if len(parts) == 3:
                    tokens_in_line.add(f"{parts[0]} {parts[1]}")
                    tokens_in_line.add(f"{parts[1]} {parts[2]}")
            for m in _PROPER_SINGLE_RE.findall(line):
                if m.lower() not in _STOPWORDS:
                    tokens_in_line.add(m)
            for tok in tokens_in_line:
                cand_counts[tok] += 1
        if cand_counts:
            best_target, hits = max(
                cand_counts.items(),
                key=lambda kv: (kv[1], len(kv[0].split()), len(kv[0])),
            )
            ok, _ = validate_no_injection(best_target, strict_name=True)
            if ok and hits >= min_pair_hits and hits / len(matched_target_lines) >= 0.6:
                harvested.append({
                    "source_lang": src_l,
                    "target_lang": tgt_l,
                    "source_term": term,
                    "target_term": best_target,
                    "dnt": best_target.lower() == term.lower(),
                    "trust_tier": "human_sub",
                    "origin": "human_sub",
                    "note": "Harvested from reference subtitle",
                })
    return harvested


def harvest_single_episode_entities(
    source_cues: list[str],
    *,
    season: int = 0,
    episode: int = 0,
    source_sub_sha256: str = "",
    min_mentions: int = 2,
    max_entities: int = 40,
) -> list[dict[str, Any]]:
    """Deterministically mine recurring proper nouns from one episode for cross-episode accumulation.

    Always outputs trust_tier='candidate' and origin='cross_episode' so recurring episode-original
    names accumulate distinct_episodes across episodes in Review Inbox without auto-promoting.
    """
    if not source_cues or (not season and not episode):
        return []
    mined = mine_season_prescan_entities(
        [
            {
                "season": int(season or 0),
                "episode": int(episode or 0),
                "source_sub_sha256": source_sub_sha256,
                "cues": list(source_cues),
            }
        ],
        min_episode_count_for_promote=999,
        min_single_episode_mentions=max(2, int(min_mentions)),
        max_entities=max_entities,
    )
    for item in mined:
        item["trust_tier"] = "candidate"
        item["origin"] = "cross_episode"
    return mined


def harvest_cross_episode_glossary(
    episode_pairs: list[dict[str, Any]],
    source_lang: str,
    target_lang: str,
    *,
    known_terms: list[str] | None = None,
    min_episodes: int = 2,
    min_hits_per_episode: int = 1,
    origin: str = "cross_episode",
    max_terms: int = 60,
) -> list[dict[str, Any]]:
    """Harvest recurring bilingual term pairs appearing consistently across >= min_episodes distinct episodes.

    Each entry in `episode_pairs` contains:
        {"season": int, "episode": int, "source_cues": [str], "target_cues": [str]}

    Anti-poisoning invariant:
    - Output ALWAYS carries trust_tier='candidate' (quarantined in Review Inbox; NEVER auto-promoted).
    - Requires the same (source_term -> target_term) mapping to recur across >= min_episodes distinct
      (season, episode) pairs so one-off mistranslations never pollute Review Inbox.
    """
    src_l = normalize_lang(source_lang)
    tgt_l = normalize_lang(target_lang)
    if not tgt_l or not episode_pairs or (src_l and src_l == tgt_l):
        return []

    term_pool: list[str] = []
    seen_pool: set[str] = set()
    for t in known_terms or []:
        c = clean_text(t, max_chars=50)
        if c and c.lower() not in seen_pool:
            seen_pool.add(c.lower())
            term_pool.append(c)

    mined_src = mine_season_prescan_entities(
        [
            {
                "season": int(ep.get("season") or 0),
                "episode": int(ep.get("episode") or 0),
                "cues": list(ep.get("source_cues") or []),
            }
            for ep in episode_pairs
        ],
        min_episode_count_for_promote=max(2, int(min_episodes)),
        min_single_episode_mentions=2,
        max_entities=max_terms,
    )
    for item in mined_src:
        c = clean_text(item["canonical_name"], max_chars=50)
        if c and c.lower() not in seen_pool:
            seen_pool.add(c.lower())
            term_pool.append(c)

    if not term_pool:
        return []

    pair_episodes: dict[tuple[str, str], set[str]] = defaultdict(set)
    pair_ep_meta: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    pair_surface: dict[tuple[str, str], tuple[str, str, bool]] = {}

    for ep in episode_pairs:
        s_num = int(ep.get("season") or 0)
        e_num = int(ep.get("episode") or 0)
        if s_num == 0 and e_num == 0:
            continue
        ep_tag = f"S{s_num:02d}E{e_num:02d}"
        ep_sha = str(ep.get("source_sub_sha256") or "")
        s_cues = list(ep.get("source_cues") or [])
        t_cues = list(ep.get("target_cues") or [])
        if not s_cues or not t_cues:
            continue
        ep_hits = harvest_human_sub_glossary(
            term_pool,
            s_cues,
            t_cues,
            src_l,
            tgt_l,
            min_pair_hits=max(1, int(min_hits_per_episode)),
        )
        for h in ep_hits:
            k = (h["source_term"].lower(), h["target_term"].lower())
            pair_episodes[k].add(ep_tag)
            pair_ep_meta[k][ep_tag] = {
                "season": s_num,
                "episode": e_num,
                "source_sub_sha256": ep_sha,
            }
            if k not in pair_surface:
                pair_surface[k] = (h["source_term"], h["target_term"], bool(h["dnt"]))

    out: list[dict[str, Any]] = []
    seen_src: set[str] = set()
    ranked = sorted(pair_episodes.items(), key=lambda kv: (-len(kv[1]), kv[0][0]))
    for (src_low, _tgt_low), eps in ranked:
        if len(eps) < max(2, int(min_episodes)) or src_low in seen_src:
            continue
        seen_src.add(src_low)
        src_disp, tgt_disp, is_dnt = pair_surface[(src_low, _tgt_low)]
        ep_list = sorted(eps)
        meta_list = [pair_ep_meta[(src_low, _tgt_low)][tag] for tag in ep_list]
        preview_eps = ", ".join(ep_list[:4]) + ("..." if len(ep_list) > 4 else "")
        out.append({
            "source_lang": src_l,
            "target_lang": tgt_l,
            "source_term": src_disp,
            "target_term": tgt_disp,
            "dnt": is_dnt,
            "trust_tier": "candidate",
            "origin": origin,
            "distinct_episodes": ep_list,
            "contributing_episodes": meta_list,
            "note": f"Seen in {len(ep_list)} episodes ({preview_eps})",
        })
        if len(out) >= max_terms:
            break
    return out
