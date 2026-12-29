"""What can be wrong with a subtitle by reading it: its language, characters, order and length.

The limits were set on 2,500 real files, where every reported file had the reported defect.

Every check answers with a :class:`Finding`, with ``None`` for "nothing wrong", or with :data:`SKIPPED` when it
cannot judge the file. A doubtful file is never reported.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

LANGUAGE = "language"
CHARACTERS = "characters"
ACCENTS = "accents"
STRUCTURE = "structure"
LENGTH = "length"
OVERRUN = "overrun"

# The language check needs this much text, and this share of it in one other language.
MIN_LETTERS = 400
OTHER_SHARE = 0.8
# A file with this share of lines in the expected language is bilingual, not wrong.
BILINGUAL_SHARE = 0.25
MIN_LINE_LETTERS = 15

BROKEN_CUE_SHARE = 0.05
BROKEN_CUES = 5
REVERSED_CUE_SHARE = 0.02
UNORDERED_CUE_SHARE = 0.10

EARLY_END = 0.70
LATE_START_MS = 60_000
LONGER_BY_MS = 5 * 60_000


@dataclass(frozen=True)
class Cue:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Finding:
    check: str
    message: str


class _Skipped:
    def __repr__(self) -> str:
        return "SKIPPED"


SKIPPED = _Skipped()
Outcome = Finding | _Skipped | None
Classify = Callable[[str], str]


@dataclass(frozen=True)
class Subtitle:
    cues: tuple[Cue, ...]
    styled: bool = False
    undecodable: bool = False

    @property
    def text(self) -> str:
        return "\n".join(cue.text for cue in self.cues)

    @property
    def ends(self) -> int:
        """When the last spoken line ends. One stray cue far behind the others does not count."""
        ends = sorted(cue.end for cue in self.cues if cue.text)
        if len(ends) >= 20 and ends[-1] - ends[-2] > 10 * 60_000:
            return ends[-2]
        return ends[-1] if ends else 0


# --------------------------------------------------------------------------- reading

_CODE_PAGES = {
    "cp1250": "bs cs hr hu pl ro sk sl sq",
    "cp1251": "be bg kk ky mk mn ru sr tg tt uk",
    "cp1253": "el",
    "cp1254": "az tr",
    "cp1255": "he",
    "cp1256": "ar fa ps ur",
    "cp1257": "et lt lv",
    "cp1258": "vi",
    "cp874": "th",
    "gb18030": "zh",
    "big5hkscs": "zt",
    "cp932": "ja",
    "cp949": "ko",
}
_CODE_PAGE = {language: page for page, languages in _CODE_PAGES.items() for language in languages.split()}
_SAME_AS = {"pb": "pt", "ea": "es", "zt": "zh", "nb": "no", "nn": "no", "iw": "he", "in": "id", "sh": "sr"}

_TIME = r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
_TIMING_RE = re.compile(rf"^\s*{_TIME}\s*-->\s*{_TIME}")
_ASS_TIME_RE = re.compile(r"^\s*(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})\s*$")
_MARKUP_RE = re.compile(r"<[^<>\n]{0,200}>|\{[^{}\n]*\}")
_DRAWING_RE = re.compile(r"\{[^}]*\\p[1-9]")


def base_language(code: str) -> str:
    code = str(code or "").replace("_", "-").split("-", 1)[0].split(":", 1)[0].lower()
    return _SAME_AS.get(code, code)


def _decode(raw: bytes, language: str) -> tuple[str, bool]:
    for mark, encoding in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if raw.startswith(mark):
            return raw.decode(encoding, "replace"), False
    code = str(language or "").lower()
    for encoding in ("utf-8", _CODE_PAGE.get(code) or _CODE_PAGE.get(base_language(code)) or "cp1252"):
        try:
            return raw.decode(encoding), False
        except UnicodeDecodeError:
            continue
    # A few stray bytes do not make a file unreadable. Many do.
    text = raw.decode("utf-8", "replace")
    return text, text.count("\ufffd") > max(20, len(text) // 200)


def _ms(hours: str | None, minutes: str, seconds: str, fraction: str) -> int:
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(fraction.ljust(3, "0")[:3])


def _timed_cues(lines: Sequence[str]) -> list[Cue]:
    marks = [(number, match) for number, line in enumerate(lines) if (match := _TIMING_RE.match(line))]
    cues = []
    for index, (number, match) in enumerate(marks):
        last = marks[index + 1][0] if index + 1 < len(marks) else len(lines)
        body = [line.strip() for line in lines[number + 1 : last]]
        # The number of the next cue belongs to that cue.
        if index + 1 < len(marks) and body and body[-1].isdigit() and (len(body) < 2 or not body[-2]):
            body.pop()
        text = "\n".join(line for line in (_MARKUP_RE.sub("", line).strip() for line in body) if line)
        parts = match.groups()
        cues.append(Cue(_ms(*parts[:4]), _ms(*parts[4:]), text))
    return cues


def _ass_cues(lines: Sequence[str]) -> list[Cue]:
    columns: list[str] = []
    in_events = False
    cues = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
            continue
        name, _, rest = stripped.partition(":")
        if not in_events or not rest:
            continue
        if name.lower() == "format":
            columns = [column.strip().lower() for column in rest.split(",")]
        elif name.lower() == "dialogue" and {"start", "end", "text"} <= set(columns):
            values = rest.split(",", len(columns) - 1)
            if len(values) != len(columns):
                continue
            row = dict(zip(columns, values, strict=True))
            start, end = _ASS_TIME_RE.match(row["start"]), _ASS_TIME_RE.match(row["end"])
            if not start or not end or _DRAWING_RE.search(row["text"]):
                continue
            text = _MARKUP_RE.sub("", row["text"]).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
            cues.append(
                Cue(_ms(*start.groups()), _ms(*end.groups()), "\n".join(filter(None, map(str.strip, text.split("\n")))))
            )
    return cues


def read(raw: bytes, fmt: str, language: str) -> Subtitle:
    text, undecodable = _decode(raw, language)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    styled = str(fmt or "").lower().lstrip(".") in ("ass", "ssa")
    cues = _ass_cues(lines) if styled else _timed_cues(lines)
    return Subtitle(tuple(cues), styled, undecodable)


# --------------------------------------------------------------------------- characters

# UTF-8 read as a Western or Central European code page, and letters lost to question marks or boxes.
_MOJIBAKE_RE = re.compile(
    "\u00c3[\u0080-\u00bf\u0102-\u017e\u2013-\u2122]"
    "|\u0102[\u0080-\u00bf\u0141-\u017e\u02d8-\u02dd]"
    "|\u00c5[\u0080-\u00bf\u0152-\u017e\u2018-\u2030]"
    "|\u00e2\u20ac"
    "|[\u00d0\u00d1][\u0080-\u00bf\u0152-\u0192\u2013-\u2122]"
    "|[^\\W\\d_]\\?[^\\W\\d_]"
    "|\ufffd"
)
# Another alphabet read as Western European: long runs of accented letters.
_ACCENT_RUN_RE = re.compile("[\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff]{4,}")
_HUNGARIAN_WRONG = frozenset("\u00f5\u00fb\u00d5\u00db")
_HUNGARIAN_RIGHT = frozenset("\u0151\u0171\u0150\u0170")


def _many(broken: int, total: int) -> bool:
    return broken >= min(BROKEN_CUES, max(1, total)) and broken >= total * BROKEN_CUE_SHARE


def check_characters(subtitle: Subtitle, language: str) -> Outcome:
    if subtitle.undecodable:
        return Finding(CHARACTERS, "The text cannot be read")
    if not any(cue.text for cue in subtitle.cues):
        return Finding(CHARACTERS, "The file has no readable lines")
    broken = sum(1 for cue in subtitle.cues if _MOJIBAKE_RE.search(cue.text) or _ACCENT_RUN_RE.search(cue.text))
    if _many(broken, len(subtitle.cues)):
        return Finding(CHARACTERS, "Broken characters")
    if base_language(language) == "hu":
        letters = set(subtitle.text)
        wrong = sum(1 for cue in subtitle.cues if _HUNGARIAN_WRONG & set(cue.text))
        if wrong and not _HUNGARIAN_RIGHT & letters and _many(wrong, len(subtitle.cues)):
            return Finding(ACCENTS, "Wrong accents: \u00f5 and \u00fb instead of \u0151 and \u0171")
    return None


# --------------------------------------------------------------------------- order


def check_structure(subtitle: Subtitle) -> Outcome:
    cues = subtitle.cues
    if len(cues) < 2:
        return SKIPPED
    reversed_cues = sum(1 for cue in cues if cue.end < cue.start)
    if reversed_cues > len(cues) * REVERSED_CUE_SHARE:
        return Finding(STRUCTURE, "Lines end before they start")
    if subtitle.styled:
        # Styled files may list signs and dialogue one after the other.
        return None
    unordered = sum(1 for before, cue in zip(cues, cues[1:], strict=False) if cue.start < before.start)
    if unordered > len(cues) * UNORDERED_CUE_SHARE:
        return Finding(STRUCTURE, "Lines are out of order")
    return None


# --------------------------------------------------------------------------- length


def clock(ms: int) -> str:
    minutes, hours = ms // 60_000 % 60, ms // 3_600_000
    return f"{hours}:{minutes:02d}:{ms // 1000 % 60:02d}"


def check_length(subtitle: Subtitle, duration_ms: int | None, others_end: Iterable[int] = ()) -> Outcome:
    """``others_end`` holds where the other full subtitles of the same video end."""
    if not any(cue.text for cue in subtitle.cues):
        return SKIPPED
    ends = subtitle.ends
    longest = max(others_end, default=0)
    if duration_ms is None:
        if not longest:
            return SKIPPED
        if ends < longest * EARLY_END and longest - ends >= LONGER_BY_MS:
            return Finding(LENGTH, f"Ends at {clock(ends)}, another subtitle runs to {clock(longest)}")
        return None
    if ends - duration_ms > LATE_START_MS:
        return Finding(OVERRUN, f"Runs to {clock(ends)}, but the video ends at {clock(duration_ms)}")
    if ends < duration_ms * EARLY_END and (not longest or longest - ends >= LONGER_BY_MS):
        return Finding(LENGTH, f"Ends at {clock(ends)} of {clock(duration_ms)}")
    return None


# --------------------------------------------------------------------------- language

# Languages the detector cannot tell apart well enough, or that pass for each other.
_RELATIVES = (
    {"sr", "hr", "bs", "me", "cnr", "sl"},
    {"no", "da", "nb", "nn"},
    {"id", "ms", "jv"},
    {"bg", "mk"},
    {"pt", "gl"},
    {"zh", "yue", "wuu"},
    {"ar", "ary", "arz"},
    {"fa", "ps", "ur"},
    {"hi", "ne", "mr", "sa"},
)


def related(one: str, other: str) -> bool:
    return one == other or any(one in group and other in group for group in _RELATIVES)


def _letters(text: str) -> int:
    return sum(1 for char in text if char.isalpha())


def check_language(
    subtitle: Subtitle, language: str, classify: Classify, known: Iterable[str], name: Callable[[str], str]
) -> Outcome:
    """``classify`` names the language of a text, ``known`` lists the languages it can name."""
    expected = base_language(language)
    lines = [line for cue in subtitle.cues for line in cue.text.split("\n") if _letters(line)]
    if expected not in set(known) or sum(map(_letters, lines)) < MIN_LETTERS:
        return SKIPPED
    text = "\n".join(lines)
    size = max(1, min(8, len(text) // 2000))
    step = len(text) // size
    votes = [base_language(classify(text[at * step : (at + 1) * step])) for at in range(size)]
    found = max(set(votes), key=votes.count)
    if related(expected, found) or votes.count(found) < size * OTHER_SHARE:
        return None
    long_lines = [line for line in lines if _letters(line) >= MIN_LINE_LETTERS]
    sample = long_lines[:: max(1, len(long_lines) // 200)]
    own = sum(1 for line in sample if related(expected, base_language(classify(line))))
    if sample and own >= len(sample) * BILINGUAL_SHARE:
        return None
    return Finding(LANGUAGE, f"The text is {name(found)}")
