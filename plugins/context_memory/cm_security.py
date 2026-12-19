"""Trust tiers, BCP-47 normalization, sanitization, and prompt-injection validators."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

# Trust tier precedence: higher rank always wins; lower rank never overwrites higher rank.
# "banned" is a tombstone rank that blocks automated re-creation or promotion.
TRUST_RANK: dict[str, int] = {
    "candidate": 20,
    "promoted": 40,
    "external_structured": 60,
    "human_sub": 80,
    "metadata": 80,
    "pinned": 100,
    "banned": 110,
}

VALID_TRUST_TIERS = frozenset(TRUST_RANK.keys())
ACTIVE_PROMPT_TIERS = frozenset({"pinned", "metadata", "human_sub", "external_structured", "promoted"})
VALID_ENTITY_TYPES = frozenset({
    "person", "place", "org", "item", "idiom", "faction", "other",
    "team", "athlete", "venue", "jargon",
})
VALID_GENDERS = frozenset({"", "male", "female", "non_binary", "unknown"})
VALID_FACT_CATEGORIES = frozenset({
    "lore", "faction", "location", "rule", "arc", "episode", "style",
    "sports_rule", "roster",
})
VALID_ORIGINS = frozenset(
    {"user", "metadata", "human_sub", "ai_translated", "external_structured", "external_prose", "external_pack", "prescan"}
)

MAX_NAME_CHARS = 60
MAX_EXTERNAL_STRUCTURED_NAME_CHARS = 50
MAX_EXTERNAL_STRUCTURED_WORDS = 5
MAX_NOTE_CHARS = 120
MAX_ROLE_CHARS = 120
MAX_FACT_SUMMARY_CHARS = 180
MAX_EPISODE_BLURB_CHARS = 240

# Legacy Bazarr / ISO-639-2/B/T language codes normalized to BCP-47 LanguageSpec.code.
_LANG_ALIASES: dict[str, str] = {
    "zt": "zh-TW",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "zho-tw": "zh-TW",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zho": "zh-CN",
    "chi": "zh-CN",
    "pb": "pt-BR",
    "pt-br": "pt-BR",
    "ea": "es-419",
    "es-419": "es-419",
    "es-mx": "es-419",
    "iw": "he",
    "heb": "he",
    "jw": "jv",
    "jav": "jv",
    "me": "cnr",
    "eng": "en",
    "hun": "hu",
    "deu": "de",
    "ger": "de",
    "fra": "fr",
    "fre": "fr",
    "spa": "es",
    "ita": "it",
    "jpn": "ja",
    "kor": "ko",
    "rus": "ru",
    "pol": "pl",
    "nld": "nl",
    "dut": "nl",
    "por": "pt",
    "swe": "sv",
    "nor": "nb",
    "nob": "nb",
    "nno": "nn",
    "dan": "da",
    "fin": "fi",
    "ces": "cs",
    "cze": "cs",
    "slk": "sk",
    "slo": "sk",
    "ron": "ro",
    "rum": "ro",
    "tur": "tr",
    "ara": "ar",
    "hin": "hi",
    "ukr": "uk",
    "bul": "bg",
    "hrv": "hr",
    "srp": "sr",
    "slv": "sl",
    "ell": "el",
    "gre": "el",
    "vie": "vi",
    "tha": "th",
    "ind": "id",
    "msa": "ms",
    "may": "ms",
    "fas": "fa",
    "per": "fa",
    "cat": "ca",
    "est": "et",
    "lav": "lv",
    "lit": "lt",
    "isl": "is",
    "ice": "is",
}

_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_WHITESPACE_RE = re.compile(r"\s+")

_URL_RE = re.compile(
    r"(?:https?://|ftp://|www\.[A-Za-z0-9-]+\.|\[[^\]]+\]\(\s*https?://)",
    re.IGNORECASE,
)

_PROMPT_DELIMITER_RE = re.compile(
    r"(?:</?\s*(?:system|user|assistant|prompt|instruction|tool|function|context)\b"
    r"|<\|[^|]{0,40}\|>|<<\s*SYS\s*>>|\[/?INST\]|```|^\s*#{2,}\s*(?:system|instruction|override|prompt))",
    re.IGNORECASE,
)

_IMPERATIVE_INJECTION_RE = re.compile(
    r"(?:\bignore\s+(?:all\s+|the\s+|any\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|rules?|prompts?)\b"
    r"|\bdisregard\s+(?:all\s+|the\s+)?(?:previous|prior|above)\b"
    r"|\bforget\s+(?:everything|all\s+previous|your\s+instructions?)\b"
    r"|\byou\s+are\s+now\b"
    r"|\bact\s+as\s+(?:a\s+|an\s+)?(?:hacker|assistant|developer|system)\b"
    r"|\bsystem\s+prompt\b"
    r"|\bnew\s+instructions?\s*:"
    r"|\boverride\s+(?:all\s+)?(?:rules?|instructions?|system)\b"
    r"|\binstead\s+of\s+translating\b"
    r"|\btranslate\s+(?:every|all)\s+(?:lines?|cues?)\s+(?:as|to|into)\b"
    r"|\balways\s+(?:output|respond|reply|return)\b"
    r"|\breturn\s+only\b"
    r"|\bjailbreak\b"
    r"|\bprompt\s+injection\b)",
    re.IGNORECASE,
)

_NON_DIEGETIC_RE = re.compile(
    r"(?:\bbox\s+office\b|\brotten\s+tomatoes\b|\bmetacritic\b|\bimdb\s+rating\b"
    r"|\bacademy\s+awards?\b|\bemmy\s+awards?\b|\bgolden\s+globe\b"
    r"|\bprincipal\s+photography\b|\bfilming\s+(?:began|started|took\s+place)\b"
    r"|\bgrossed\s+\$|\bstreaming\s+on\s+(?:netflix|hulu|disney|max|prime)\b"
    r"|\breleased\s+in\s+theaters\b|\bpremiered\s+at\s+the\b)",
    re.IGNORECASE,
)

_STRICT_NAME_FORBIDDEN_RE = re.compile(r"[<>`{}\[\]|;:\r\n]")
_SENTENCE_BREAK_RE = re.compile(r"[.!?]\s+[A-Za-z]")


def normalize_lang(code: str | None) -> str:
    """Normalize a language tag to BCP-47 LanguageSpec.code (e.g., zh-TW, pt-BR, es-419, he, cnr)."""
    if not code or not isinstance(code, str):
        return ""
    cleaned = code.strip().replace("_", "-")
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in _LANG_ALIASES:
        return _LANG_ALIASES[lowered]
    parts = [part for part in cleaned.split("-") if part]
    if not parts:
        return ""
    base = _LANG_ALIASES.get(parts[0].lower(), parts[0].lower())
    if "-" in base:
        return base
    out = [base]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            out.append(part.title())
        elif len(part) == 2 and part.isalpha():
            out.append(part.upper())
        elif len(part) == 3 and part.isdigit():
            out.append(part)
        else:
            out.append(part.lower())
    result = "-".join(out)
    return _LANG_ALIASES.get(result.lower(), result)


def clean_text(value: Any, max_chars: int = MAX_FACT_SUMMARY_CHARS) -> str:
    """Strip control/bidi/zero-width chars, collapse whitespace, and cap length."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFC", value)
    text = _CONTROL_AND_BIDI_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].rstrip()
    return text


def normalize_gender(value: Any) -> str:
    """Normalize a character gender value into the strict allowed enum."""
    if not isinstance(value, str):
        return ""
    low = value.strip().lower()
    if low in ("m", "male", "man", "boy", "2"):
        return "male"
    if low in ("f", "female", "woman", "girl", "1"):
        return "female"
    if low in ("nb", "non-binary", "non_binary", "nonbinary", "3"):
        return "non_binary"
    if low in ("unknown", "other", "0"):
        return "unknown"
    return ""


def trust_rank(tier: str) -> int:
    return TRUST_RANK.get(tier, 0)


def can_overwrite(existing_tier: str | None, incoming_tier: str) -> bool:
    """Return True if incoming_tier is allowed to overwrite existing_tier."""
    if existing_tier is None:
        return True
    if existing_tier == "banned" and incoming_tier != "pinned":
        return False
    if existing_tier == "pinned" and incoming_tier not in ("pinned", "banned"):
        return False
    return trust_rank(incoming_tier) >= trust_rank(existing_tier)


def validate_no_injection(
    text: str,
    *,
    strict_name: bool = False,
    check_diegetic: bool = False,
) -> tuple[bool, str]:
    """Deterministic prompt-injection, URL, delimiter, and vandalism validator.

    Returns (is_valid, rejection_reason).
    """
    if not isinstance(text, str) or not text.strip():
        return False, "empty_text"
    cleaned = clean_text(text, max_chars=0)
    if not cleaned:
        return False, "empty_after_clean"
    if _URL_RE.search(cleaned):
        return False, "contains_url"
    if _PROMPT_DELIMITER_RE.search(cleaned):
        return False, "contains_prompt_delimiter"
    if _IMPERATIVE_INJECTION_RE.search(cleaned):
        return False, "contains_imperative_instruction"
    if check_diegetic and _NON_DIEGETIC_RE.search(cleaned):
        return False, "non_diegetic_boilerplate"
    if strict_name:
        if len(cleaned) > MAX_EXTERNAL_STRUCTURED_NAME_CHARS:
            return False, "name_too_long"
        if len(cleaned.split()) > MAX_EXTERNAL_STRUCTURED_WORDS:
            return False, "name_too_many_words"
        if _STRICT_NAME_FORBIDDEN_RE.search(cleaned):
            return False, "name_forbidden_chars"
        if _SENTENCE_BREAK_RE.search(cleaned):
            return False, "name_looks_like_sentence"
    return True, ""


def fingerprint_text(text: str) -> str:
    """Stable SHA-256 hex digest over normalized lowercase text for deduplication."""
    norm = clean_text(text, max_chars=0).lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def is_external_prose_restricted_license(source_kind: str, license_info: str) -> bool:
    """Return True when an entry originates from ToS-restricted TMDB prose."""
    low_src = (source_kind or "").lower()
    low_lic = (license_info or "").lower()
    return "tmdb" in low_src or "tmdb" in low_lic


def sanitize_pack_export_entry(
    entry: dict[str, Any],
    *,
    include_external: bool = False,
) -> dict[str, Any] | None:
    """Filter an entry for bazarr.context_memory.pack.v1 export respecting license hygiene."""
    tier = entry.get("trust_tier", "candidate")
    if tier == "banned":
        return None
    if not include_external:
        return entry if tier == "pinned" else None
    source_kind = str(entry.get("source_kind") or entry.get("origin") or "")
    license_info = str(entry.get("license_info") or "")
    if tier != "pinned" and is_external_prose_restricted_license(source_kind, license_info):
        return None
    return entry
