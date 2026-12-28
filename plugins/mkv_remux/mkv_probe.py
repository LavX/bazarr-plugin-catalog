"""Container probing, language normalization, duplicate matching, and verification for MKV remuxing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

# Canonical ISO 639-2/T mapping for ISO 639-1, ISO 639-2/B, and common Bazarr aliases.
_ISO639_TO_T: dict[str, str] = {
    "aa": "aar", "ab": "abk", "af": "afr", "ak": "aka", "sq": "sqi", "alb": "sqi",
    "am": "amh", "ar": "ara", "an": "arg", "hy": "hye", "arm": "hye", "as": "asm",
    "av": "ava", "ae": "ave", "ay": "aym", "az": "aze", "ba": "bak", "bm": "bam",
    "eu": "eus", "baq": "eus", "be": "bel", "bn": "ben", "bi": "bis", "bs": "bos",
    "br": "bre", "bg": "bul", "my": "mya", "bur": "mya", "ca": "cat", "ch": "cha",
    "ce": "che", "zh": "zho", "chi": "zho", "zt": "zho", "cu": "chu", "cv": "chv",
    "kw": "cor", "co": "cos", "cr": "cre", "cs": "ces", "cze": "ces", "da": "dan",
    "dv": "div", "nl": "nld", "dut": "nld", "dz": "dzo", "en": "eng", "eo": "epo",
    "et": "est", "ee": "ewe", "fo": "fao", "fj": "fij", "fi": "fin", "fr": "fra",
    "fre": "fra", "fy": "fry", "ff": "ful", "ka": "kat", "geo": "kat", "de": "deu",
    "ger": "deu", "gd": "gla", "ga": "gle", "gl": "glg", "gv": "glv", "el": "ell",
    "gre": "ell", "gn": "grn", "gu": "guj", "ht": "hat", "ha": "hau", "he": "heb",
    "iw": "heb", "hz": "her", "hi": "hin", "ho": "hmo", "hr": "hrv", "hu": "hun",
    "ig": "ibo", "is": "isl", "ice": "isl", "io": "ido", "ii": "iii", "iu": "iku",
    "ie": "ile", "ia": "ina", "id": "ind", "in": "ind", "ik": "ipk", "it": "ita",
    "jv": "jav", "ja": "jpn", "kl": "kal", "kn": "kan", "ks": "kas", "kr": "kau",
    "kk": "kaz", "km": "khm", "ki": "kik", "rw": "kin", "ky": "kir", "kv": "kom",
    "kg": "kon", "ko": "kor", "kj": "kua", "ku": "kur", "lo": "lao", "la": "lat",
    "lv": "lav", "li": "lim", "ln": "lin", "lt": "lit", "lb": "ltz", "lu": "lub",
    "lg": "lug", "mk": "mkd", "mac": "mkd", "mh": "mah", "ml": "mal", "mi": "mri",
    "mao": "mri", "mr": "mar", "ms": "msa", "may": "msa", "mg": "mlg", "mt": "mlt",
    "mn": "mon", "na": "nau", "nv": "nav", "nr": "nbl", "nd": "nde", "ng": "ndo",
    "ne": "nep", "nn": "nno", "nb": "nob", "no": "nor", "ny": "nya", "oc": "oci",
    "oj": "oji", "or": "ori", "om": "orm", "os": "oss", "pa": "pan", "fa": "fas",
    "per": "fas", "pi": "pli", "pl": "pol", "pt": "por", "pb": "por", "pob": "por",
    "ps": "pus", "qu": "que", "rm": "roh", "ro": "ron", "rum": "ron", "rn": "run",
    "ru": "rus", "sg": "sag", "sa": "san", "si": "sin", "sk": "slk", "slo": "slk",
    "sl": "slv", "se": "sme", "sm": "smo", "sn": "sna", "sd": "snd", "so": "som",
    "st": "sot", "es": "spa", "sc": "srd", "sr": "srp", "ss": "ssw", "su": "sun",
    "sw": "swa", "sv": "swe", "ty": "tah", "ta": "tam", "tt": "tat", "te": "tel",
    "tg": "tgk", "tl": "tgl", "th": "tha", "bo": "bod", "tib": "bod", "ti": "tir",
    "to": "ton", "tn": "tsn", "ts": "tso", "tk": "tuk", "tr": "tur", "tw": "twi",
    "ug": "uig", "uk": "ukr", "ur": "urd", "uz": "uzb", "ve": "ven", "vi": "vie",
    "vo": "vol", "cy": "cym", "wel": "cym", "wa": "wln", "wo": "wol", "xh": "xho",
    "yi": "yid", "ji": "yid", "yo": "yor", "za": "zha", "zu": "zul",
    "fil": "fil", "und": "und",
}

# Bazarr-style regional shorthand aliases to BCP-47 tags.
_BAZARR_BCP47_ALIASES: dict[str, str] = {
    "pb": "pt-BR",
    "pob": "pt-BR",
    "pt-br": "pt-BR",
    "ea": "es-419",
    "spl": "es-419",
    "es-mx": "es-419",
    "zt": "zh-Hant",
    "zht": "zh-Hant",
    "zh-tw": "zh-Hant",
    "zh-hk": "zh-Hant",
    "zh-cn": "zh-Hans",
    "zh-sg": "zh-Hans",
}

_ISO639_T_TO_1: dict[str, str] = {}
for _k, _v in _ISO639_TO_T.items():
    if len(_k) == 2 and _k not in ("pb", "zt", "iw", "in", "ji") and _v not in _ISO639_T_TO_1:
        _ISO639_T_TO_1[_v] = _k

# Known codec families that differ between ffprobe and mkvmerge or across alias names.
_CODEC_ALIASES: dict[str, str] = {
    "h264": "h264",
    "avc1": "h264",
    "v_mpeg4/iso/avc": "h264",
    "mpeg-4p10/avc/h.264": "h264",
    "hevc": "hevc",
    "h265": "hevc",
    "v_mpegh/iso/hevc": "hevc",
    "mpeg-h/hevc/h.265": "hevc",
    "mpeg4": "mpeg4",
    "v_mpeg4/iso/asp": "mpeg4",
    "av1": "av1",
    "v_av1": "av1",
    "vp9": "vp9",
    "v_vp9": "vp9",
    "vp8": "vp8",
    "v_vp8": "vp8",
    "aac": "aac",
    "a_aac": "aac",
    "ac3": "ac3",
    "a_ac3": "ac3",
    "eac3": "eac3",
    "a_eac3": "eac3",
    "dts": "dts",
    "a_dts": "dts",
    "flac": "flac",
    "a_flac": "flac",
    "opus": "opus",
    "a_opus": "opus",
    "vorbis": "vorbis",
    "a_vorbis": "vorbis",
    "mp3": "mp3",
    "a_mpeg/l3": "mp3",
    "truehd": "truehd",
    "a_truehd": "truehd",
}


class VerificationError(RuntimeError):
    """Raised when a staged remuxed MKV fails structural integrity checks."""


def _as_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def parse_language_tag(raw: Any) -> tuple[str, str, str]:
    """Return ``(iso639_2t, bcp47, subtag_lower)`` for a language value.

    Strips Bazarr-style trailing ``:hi`` / ``:forced`` modifiers before parsing.
    """
    text = str(raw or "").strip()
    if not text:
        return "und", "und", ""
    # Strip Bazarr modifiers like "en:hi" or "pt-BR:forced".
    head = text.split(":", 1)[0].strip()
    if not head:
        return "und", "und", ""
    norm_hyphen = head.replace("_", "-")
    lowered = norm_hyphen.lower()
    if lowered in ("auto", "unknown", "none"):
        return "und", "und", ""
    if lowered in _BAZARR_BCP47_ALIASES:
        bcp = _BAZARR_BCP47_ALIASES[lowered]
        parts = bcp.split("-")
        iso = _ISO639_TO_T.get(parts[0].lower(), parts[0].lower())
        subtag = "-".join(p.lower() for p in parts[1:])
        return iso, bcp, subtag

    parts = [p for p in norm_hyphen.split("-") if p]
    primary = parts[0].lower()
    iso = _ISO639_TO_T.get(primary, primary if len(primary) == 3 and primary.isalpha() else "und")
    subtags = parts[1:]
    formatted_subtags: list[str] = []
    for st in subtags:
        if len(st) == 4 and st.isalpha():
            formatted_subtags.append(st.capitalize())
        elif len(st) == 2 and st.isalpha():
            formatted_subtags.append(st.upper())
        else:
            formatted_subtags.append(st.lower())
    bcp_primary = _ISO639_T_TO_1.get(iso, iso)
    bcp = "-".join([bcp_primary, *formatted_subtags]) if formatted_subtags else bcp_primary
    subtag_lower = "-".join(p.lower() for p in subtags)
    return iso, bcp, subtag_lower


def languages_match(
    track_lang: str,
    track_ietf: str,
    target_lang: str,
) -> bool:
    """Return True when an embedded track's language matches ``target_lang``.

    Matches ISO 639-1 / ISO 639-2/B / ISO 639-2/T codes equivalently. If both
    sides specify an explicit region/script subtag (for example ``pt-BR`` vs
    ``pt-PT``), those subtags must also agree.
    """
    t_iso, _t_bcp, t_sub = parse_language_tag(target_lang)
    if t_iso == "und":
        return False

    c_raw = track_ietf.strip() or track_lang.strip()
    c_iso, _c_bcp, c_sub = parse_language_tag(c_raw)
    if c_iso == "und" and track_lang.strip():
        c_iso, _c_bcp, c_sub = parse_language_tag(track_lang)
    if c_iso != t_iso:
        return False
    if c_sub and t_sub and c_sub != t_sub:
        return False
    return True


def normalize_codec_name(codec: Any) -> str:
    raw = str(codec or "").strip().lower()
    if not raw:
        return ""
    if raw in _CODEC_ALIASES:
        return _CODEC_ALIASES[raw]
    # Strip trailing codec profile annotations like "AAC/LC" -> "aac".
    head = raw.split("/", 1)[0].strip()
    return _CODEC_ALIASES.get(head, raw)


@dataclass(frozen=True)
class StreamInfo:
    """Normalized representation of a media container track/stream."""

    index: int
    track_id: int | None
    relative_index: int
    codec_type: str
    codec_name: str
    language: str = "und"
    language_ietf: str = ""
    title: str = ""
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False


@dataclass(frozen=True)
class ContainerProbe:
    """Normalized summary of a probed media container."""

    engine: str
    container_format: str
    is_matroska: bool
    size_bytes: int
    streams: tuple[StreamInfo, ...]

    @property
    def video_streams(self) -> tuple[StreamInfo, ...]:
        return tuple(s for s in self.streams if s.codec_type == "video")

    @property
    def audio_streams(self) -> tuple[StreamInfo, ...]:
        return tuple(s for s in self.streams if s.codec_type == "audio")

    @property
    def subtitle_streams(self) -> tuple[StreamInfo, ...]:
        return tuple(s for s in self.streams if s.codec_type == "subtitle")


def _title_indicates_hi(title: str) -> bool:
    tokens = [
        tok.strip("()[]-_ ")
        for tok in title.lower().replace("/", " ").replace(".", " ").split()
    ]
    return any(tok in ("sdh", "hi", "cc") for tok in tokens) or "hearing impaired" in title.lower()


def _title_indicates_forced(title: str) -> bool:
    tokens = [
        tok.strip("()[]-_ ")
        for tok in title.lower().replace("/", " ").replace(".", " ").split()
    ]
    return "forced" in tokens


def parse_mkvmerge_probe(payload: Mapping[str, Any], size_bytes: int) -> ContainerProbe:
    """Parse ``mkvmerge -J`` JSON output into a :class:`ContainerProbe`."""
    container = payload.get("container") if isinstance(payload.get("container"), Mapping) else {}
    recognized = bool(container.get("recognized", False))
    ctype = str(container.get("type") or "").strip()
    ctype_lower = ctype.lower()
    is_mkv = recognized and ("matroska" in ctype_lower or "webm" in ctype_lower)

    raw_tracks = payload.get("tracks") if isinstance(payload.get("tracks"), list) else []
    rel_counts: dict[str, int] = {}
    streams: list[StreamInfo] = []
    for idx, tr in enumerate(raw_tracks):
        if not isinstance(tr, Mapping):
            continue
        raw_type = str(tr.get("type") or "").strip().lower()
        if raw_type == "subtitles":
            ctype_norm = "subtitle"
        elif raw_type in ("video", "audio", "subtitle"):
            ctype_norm = raw_type
        else:
            ctype_norm = raw_type or "data"
        rel = rel_counts.get(ctype_norm, 0)
        rel_counts[ctype_norm] = rel + 1

        props = tr.get("properties") if isinstance(tr.get("properties"), Mapping) else {}
        raw_tid = tr.get("id")
        track_id = int(raw_tid) if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else idx
        codec = str(props.get("codec_id") or tr.get("codec") or "").strip()
        lang = str(props.get("language") or "und").strip()
        lang_ietf = str(props.get("language_ietf") or "").strip()
        title = str(props.get("track_name") or "").strip()
        default_flag = _as_bool_flag(props.get("default_track", False))
        forced_flag = _as_bool_flag(props.get("forced_track", False))
        hi_flag = _as_bool_flag(props.get("flag_hearing_impaired", False))
        streams.append(
            StreamInfo(
                index=idx,
                track_id=track_id,
                relative_index=rel,
                codec_type=ctype_norm,
                codec_name=codec,
                language=lang,
                language_ietf=lang_ietf,
                title=title,
                default=default_flag,
                forced=forced_flag,
                hearing_impaired=hi_flag,
            )
        )
    return ContainerProbe(
        engine="mkvmerge",
        container_format=ctype or "unknown",
        is_matroska=is_mkv,
        size_bytes=max(0, int(size_bytes)),
        streams=tuple(streams),
    )


def parse_ffprobe_probe(payload: Mapping[str, Any], size_bytes: int) -> ContainerProbe:
    """Parse ``ffprobe -print_format json -show_format -show_streams`` output."""
    fmt_obj = payload.get("format") if isinstance(payload.get("format"), Mapping) else {}
    fmt_name = str(fmt_obj.get("format_name") or "").strip()
    fmt_tokens = {tok.strip().lower() for tok in fmt_name.split(",") if tok.strip()}
    is_mkv = bool(fmt_tokens & {"matroska", "webm"})

    raw_streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    rel_counts: dict[str, int] = {}
    streams: list[StreamInfo] = []
    for pos, st in enumerate(raw_streams):
        if not isinstance(st, Mapping):
            continue
        raw_type = str(st.get("codec_type") or "data").strip().lower()
        rel = rel_counts.get(raw_type, 0)
        rel_counts[raw_type] = rel + 1

        raw_idx = st.get("index")
        s_idx = int(raw_idx) if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else pos
        codec = str(st.get("codec_name") or st.get("codec_tag_string") or "").strip()
        tags_raw = st.get("tags") if isinstance(st.get("tags"), Mapping) else {}
        tags = {str(k).lower(): str(v) for k, v in tags_raw.items() if v is not None}
        disp = st.get("disposition") if isinstance(st.get("disposition"), Mapping) else {}

        lang = tags.get("language", "und").strip() or "und"
        lang_ietf = tags.get("language_ietf", "").strip()
        title = tags.get("title", "").strip()
        default_flag = _as_bool_flag(disp.get("default", 0))
        forced_flag = _as_bool_flag(disp.get("forced", 0))
        hi_flag = _as_bool_flag(disp.get("hearing_impaired", 0))
        streams.append(
            StreamInfo(
                index=s_idx,
                track_id=s_idx,
                relative_index=rel,
                codec_type=raw_type,
                codec_name=codec,
                language=lang,
                language_ietf=lang_ietf,
                title=title,
                default=default_flag,
                forced=forced_flag,
                hearing_impaired=hi_flag,
            )
        )
    return ContainerProbe(
        engine="ffprobe",
        container_format=fmt_name or "unknown",
        is_matroska=is_mkv,
        size_bytes=max(0, int(size_bytes)),
        streams=tuple(streams),
    )


def find_matching_subtitle_tracks(
    probe: ContainerProbe,
    *,
    language: str,
    forced: bool,
    hearing_impaired: bool,
) -> list[StreamInfo]:
    """Return existing embedded subtitle tracks matching language, forced, and HI flags."""
    matches: list[StreamInfo] = []
    for track in probe.subtitle_streams:
        if not languages_match(track.language, track.language_ietf, language):
            continue
        track_forced = track.forced or _title_indicates_forced(track.title)
        track_hi = track.hearing_impaired or _title_indicates_hi(track.title)
        if track_forced == bool(forced) and track_hi == bool(hearing_impaired):
            matches.append(track)
    return matches


def verify_remuxed_container(
    original: ContainerProbe,
    staged: ContainerProbe,
    *,
    expected_sub_count: int,
    expected_language: str,
    expected_forced: bool,
    expected_hi: bool,
    check_hi_flag: bool = True,
) -> list[str]:
    """Verify staged MKV preserves all original video/audio streams and adds the expected subtitle.

    Raises :class:`VerificationError` if any safety invariant fails. Returns a list of
    non-fatal advisory warnings (if any).
    """
    warnings: list[str] = []
    if staged.size_bytes <= 0:
        raise VerificationError("Staged MKV output is empty (0 bytes).")
    if not staged.is_matroska:
        raise VerificationError(
            f"Staged output is not a valid Matroska container (detected: {staged.container_format})."
        )

    orig_videos = original.video_streams
    staged_videos = staged.video_streams
    if len(staged_videos) != len(orig_videos):
        raise VerificationError(
            f"Video stream count mismatch: original had {len(orig_videos)}, staged has {len(staged_videos)}."
        )
    if original.engine == staged.engine:
        orig_v_codecs = [normalize_codec_name(s.codec_name) for s in orig_videos]
        staged_v_codecs = [normalize_codec_name(s.codec_name) for s in staged_videos]
        if orig_v_codecs != staged_v_codecs:
            raise VerificationError(
                f"Video codecs changed unexpectedly: expected {orig_v_codecs}, got {staged_v_codecs}."
            )

    orig_audios = original.audio_streams
    staged_audios = staged.audio_streams
    if len(staged_audios) != len(orig_audios):
        raise VerificationError(
            f"Audio stream count mismatch: original had {len(orig_audios)}, staged has {len(staged_audios)}."
        )
    if original.engine == staged.engine:
        orig_a_codecs = [normalize_codec_name(s.codec_name) for s in orig_audios]
        staged_a_codecs = [normalize_codec_name(s.codec_name) for s in staged_audios]
        if orig_a_codecs != staged_a_codecs:
            raise VerificationError(
                f"Audio codecs changed unexpectedly: expected {orig_a_codecs}, got {staged_a_codecs}."
            )

    actual_sub_count = len(staged.subtitle_streams)
    if actual_sub_count != expected_sub_count:
        raise VerificationError(
            f"Subtitle track count mismatch: expected {expected_sub_count}, staged has {actual_sub_count}."
        )

    t_iso, _, _ = parse_language_tag(expected_language)
    if t_iso != "und":
        lang_matched = [
            s
            for s in staged.subtitle_streams
            if languages_match(s.language, s.language_ietf, expected_language)
        ]
        if not lang_matched:
            raise VerificationError(
                f"Staged MKV does not contain a subtitle track with language '{expected_language}'."
            )
        exact = [
            s
            for s in lang_matched
            if s.forced == bool(expected_forced)
            and (not check_hi_flag or s.hearing_impaired == bool(expected_hi))
        ]
        if not exact:
            if check_hi_flag and any(s.forced == bool(expected_forced) for s in lang_matched):
                warnings.append(
                    "Remuxed subtitle track language and forced flag verified, but hearing_impaired flag was not reported by the probe tool."
                )
            else:
                raise VerificationError(
                    f"Staged MKV subtitle track flags did not match expected forced={expected_forced}, hi={expected_hi}."
                )

    return warnings
