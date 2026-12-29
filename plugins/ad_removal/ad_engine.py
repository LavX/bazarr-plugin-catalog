"""Finds adverts in a subtitle and cuts them out of the original text.

The file is never parsed and written back. Lines are cut from the text as it came, so styling, positions, line
endings and everything else that is not an advert stay exactly as they were. Standard library only.
"""

from __future__ import annotations

import re
import signal
import threading
import unicodedata

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field

# Adverts are allowed to touch this many cues, or this share of the file when that is more. Above it the patterns are
# more likely to be wrong than the file is to be full of adverts.
MAX_CUES = 10
MAX_SHARE = 0.02
# "The start" and "the end" of a subtitle, counted from its first and last cue.
EDGE_MS = 120_000
MIN_PATTERN_LENGTH = 3
MAX_PATTERN_LENGTH = 200
MAX_PATTERNS = 200
# A line longer than this is matched on its beginning only.
MAX_MATCH_LENGTH = 500
# How long one file may take. Reading a long film takes far less, but a user's own expression can take forever.
MAX_SECONDS = 10.0

_LINES_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+\Z")
_CLOCK = r"(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
_TIMING_RE = re.compile(rf"\s*{_CLOCK}\s*-->\s*{_CLOCK}")
_ASS_CLOCK_RE = re.compile(r"\s*(\d+):(\d{1,2}):(\d{1,2})[.:](\d{1,3})\s*\Z")
_ASS_BREAK_RE = re.compile(r"(\\[Nn])")
_HTML_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9]*)[^<>]*>")
_OVERRIDE_RE = re.compile(r"\{[^{}]*\}")
_POSITION_RE = re.compile(r"\\(?:an?\d|pos|move)")
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u00ad]")

# Sites that hand out subtitles or films. Their address is an advert wherever it stands.
_SITES = (
    "addic7ed.com", "argenteam.net", "asia-team.net", "assrt.net", "betaseries.com", "feliratok.eu",
    "feliratok.info", "greeksubs.net", "grupots.net", "hiqve.com", "hosszupuskasub.com", "isubtitles.net",
    "isubtitles.org", "italiansubs.net", "kimo.land", "ktuvit.me", "legendas.tv", "legendasdivx.pt", "mkvking.com",
    "moviesubtitles.org", "napiprojekt.pl", "napisy24.pl", "osdb.link", "pipocas.tv", "planetdp.org",
    "podnapisi.eu", "podnapisi.net", "prijevodi-online.org", "rarbg.to", "regielive.ro", "seriecanal.com",
    "shooter.cn", "sous-titres.eu", "subadictos.net", "subdivx.com", "subdl.com", "subf2m.co", "subhd.tv",
    "subs-team.tv", "subs.ro", "subs.sab.bz", "subs4free.com", "subs4free.info", "subscene.com", "subsfactory.it",
    "subsource.net", "subsunacs.net", "subswiki.com", "subtitrari-noi.ro", "supernaturalforo.com",
    "thesubfactory.net", "titlovi.com", "titrari.ro", "titulky.com", "turkcealtyazi.org", "tvsubtitles.net",
    "vampire-d.net", "wizdom.xyz", "yavka.net", "yifysubtitles.org", "yts.ag", "yts.am", "yts.bz", "yts.lt",
    "yts.mx", "yyets.com", "zimuku.org", "zimuzu.io",
)
_SUBTITLE_WORD = r"(?:subt[ií]t|felirat|fansub|hunsub|legendas|napisy|titulky)"
_SITE_RE = re.compile(
    r"(?<![\w-])(?:"
    + "|".join(re.escape(site).replace(r"\.", r"\s?\.\s?") for site in _SITES)
    + r")(?![\w-])"
    # These names mean nothing but the site, so they need no ending. "Subscene" or "podnapisi" alone could be speech.
    + r"|open-?sub(?:t[ií]t|itl)|addic7ed|\b(?:my|mis)-subs|\byify\b|\brarbg\b"
    # Any address named after subtitles. Without "www" it wants an ending no sentence would start with.
    + r"|(?:https?://|\bwww\s?\.\s?)(?:[\w-]+\.)*[\w-]*" + _SUBTITLE_WORD
    + r"[\w-]*(?:\s?\.\s?[a-z0-9-]{2,})+"
    + r"|(?<![\w@.-])[\w-]*" + _SUBTITLE_WORD + r"[\w-]*\.(?:com|net|org|info|tv|hu)\b",
    re.IGNORECASE,
)
# Their adverts fill a whole cue and come in every language, so the lines around the address belong to it.
_WHOLE_CUE_RE = re.compile(
    r"open-?subt[ií]t|osdb\s?\.\s?link|\b(?:my|mis)-subs|regielive|kimo\s?\.\s?land|\bplayships\b"
    r"|(?P<release>\byts\s?\.|\byify\b)",
    re.IGNORECASE,
)
_BETTING_RE = re.compile(
    r"\b(?:1xbet|22bet|melbet|mostbet|betwinner|linebet|joycasino|azino\s?777|americas?\s?cardroom)\b"
    r"|\bplayships\s?\.\s?eu\b",
    re.IGNORECASE,
)
_PHRASE_RE = re.compile(r"\badvertise your (?:product|brand)|\bdirect download links?\b", re.IGNORECASE)
# Slogans of these sites. They could be said in a film, so they only count next to a line that is an advert for certain.
_COMPANION_RE = re.compile(
    r"^\W*downloaded from\b|\bofficial\b.*\bsite\b|\bbecome (?:a )?vip\b|\bremove (?:all )?ads\b"
    r"|\brate this subtitle\b|\bhelp other users\b|\bbest subtitles\b|\bwant subtitles\b|\bbrowser extension\b"
    r"|\bfree code\b|\bour (?:web)?site\b|\bmore subtitles\b|\bwatch (?:any video|online)\b"
    r"|\bdifunde la (?:cultura|palabra)\b|\bseries para todos\b|\bmundo en subt[ií]tulos\b|\bforo en español\b"
    r"|\bvis[ií]tanos\b",
    re.IGNORECASE,
)
# The same, but close enough to speech that the line has to start with it: "Join us", not "You should join us".
_INVITE_RE = re.compile(
    r"^\W*(?:please\s+)?(?:(?:support|visit|join|follow) us\b|visit our\b|sign[ -]?up\b"
    r"|(?:for )?more (?:movies|films)\b|watch (?:movies|films)\b)",
    re.IGNORECASE,
)
# What a translated advert talks about. A line without any of this may be speech, so it stays.
_ADVERT_WORD_RE = re.compile(
    r"\bvip\b|\bads\b|advert|anunci|anúnci|annon[cs]|publici|pubblici|propag|werb(?:en|ung)|reklam|reklám|hirdet"
    r"|oglas|mainos|mainok|реклам|διαφ[ηή]μ"
    r"|download|descarg|descărc|t[ée]l[ée]charg|baixad|scaricat|heruntergeladen|letölt|pobran|stažen|stiahnu|preuzet"
    r"|indiril|nedlad|lastet ned|ladattu|hentet|скач|загруж|κατέβ"
    r"|" + _SUBTITLE_WORD + r"|sous-titre|untertitel|ondertitel|undertekst|undertext|tekstity|sottotitol|altyazı"
    r"|titlov|podnapis|субтитр|υπότιτλ"
    r"|\bgratis\b|\bgratuit|\bportal\b",
    re.IGNORECASE,
)
# "Synced by", "Follow this series on": what may introduce an address besides an advert.
_LEAD_WORD_RE = re.compile(
    r"\b(?:tradu[czç]|translat|sincroni|(?:re)?sync|correc|sigue\b|follow\b|visit|present(?:ad|ed\b))", re.IGNORECASE
)

# An address anyone could mention, so it is no advert. It only tells a name from a link.
_ADDRESS_RE = re.compile(
    r"https?://\S+|\bwww\s?\.\s?[a-z0-9-]+(?:\s?\.\s?[a-z]{2,4}\b)*\S*"
    r"|(?<![\w@.-])[a-z0-9][a-z0-9.-]*\.(?:com|net|org)(?![\w-])\S*",
    re.IGNORECASE,
)
_CONTACT_RE = re.compile(
    r"[\w.+-]+@[\w-]+\.\w+|(?<!\w)@\w{3,}|\b(?:facebook|twitter|instagram|telegram|paypal|mastodon)\b"
    r"|\b(?:t|paypal)\.me/",
    re.IGNORECASE,
)

_CREDIT_RE = re.compile(
    # "Synced and corrected by NAME"
    r"\b(?:subtitles?|subs|caption(?:s|ed|ing)?|translat(?:ed|ion)|(?:re)?sync(?:ed|hroni[sz]ed)?|correct(?:ed|ions?)"
    r"|transcri(?:bed|pts?|ption)|ripped|encoded|provided|timed|proofread)\b[^.!?:]{0,40}?\bby\b\W*\w"
    # "Traducido por NAME"
    r"|\b(?:traducid[oa]|traducci[oó]n|subtitulad[oa]|subt[ií]tulos?|sincronizad[oa]|sincronizaci[oó]n|corregid[oa]s?"
    r"|correcc?i[oó]n(?:es)?|revisad[oa]|proporcionad[oa]|traduzid[oa]|legendad[oa]|legendas|tradu[cç][aã]o)\b"
    r"[^.!?:]{0,40}?\bpor\b\W*\w"
    # "Corrección de NAME", "Sincronización en español neutro: NAME"
    r"|^\W*(?:sincronizaci[oó]n|correcc?i[oó]n(?:es)?|edici[oó]n)\b[^.!?:]{0,40}?(?:\bde\b|:)\W*\w"
    r"|\b(?:traduit|sous-titr[ée]s?|synchronis[ée]s?)\s+par\b\W*\w"
    r"|\b(?:übersetzt|untertitelt|untertitel)\s+von\b\W*\w"
    r"|\b(?:tradotto\s+da|sottotitoli\s+(?:di|a\s+cura\s+di)|vertaald\s+door|översatt\s+av|oversatt\s+av)\b\W*\w"
    r"|\bfeliratot\s+(?:fordított(?:a|ák)|készített(?:e|ék))\b\W*\w"
    # "Napisy: NAME"
    r"|\b(?:subtitles?|translation|sync|corrections?|felirat|fordítás|szinkron|időzítés|traducci[oó]n|subt[ií]tulos"
    r"|traduction|sous-titres?|sous-titrage|untertitel|übersetzung|legendas?|tradu[cç][aã]o|traduzione|sottotitoli"
    r"|magyar\s+szöveg|napisy|tłumaczenie|korekta|vertaling|ondertiteling|titulky|překlad|preklad|prevod|prijevod"
    r"|traducerea|subtitrarea|çeviri|altyazı|undertexter|översättning|oversettelse|suomennos|перевод|субтитры|переклад)"
    r"\s*:\W*\w",
    re.IGNORECASE,
)
# "Fordította: NAME". These are also everyday verbs, so what follows has to look like a name.
_VERB_CREDIT_RE = re.compile(
    r"\b(?:fordított|időzített|javított|átnézt|pötyögt|szinkronizált)(?:a|e|ák|ék)\b[^.!?:]{0,40}:\W*\w"
    r"|\b(?:přeložila?|preložila?|preve(?:o|la)|çeviren|tłumaczył[ao]?|перев[её]л[аи]?|переклав)\s*:\W*\w"
    r"|^\W*(?:fordította|přeložila?|preložila?|preve(?:o|la)|çeviren|tłumaczył[ao]?|перев[её]л[аи]?|переклав)"
    r"\s+(?P<name>\w)",
    re.IGNORECASE,
)
# A credit that runs on: "Translated by", "Fordította és időzítette:", "Translated by Someone,".
_RUNS_ON_RE = re.compile(r"(?:[:,&]|\b(?:by|por|par|von|and|y|és))$", re.IGNORECASE)
_LEADS_TO_RE = re.compile(r"(?::|\b(?:from|at|by|on|por|para|de|desde|en|von|par))$", re.IGNORECASE)
_LINK_WORD_RE = re.compile(r"\b(?:for|from|at|of|para|por|de|en)\b", re.IGNORECASE)
_NAME_RE = re.compile(r"[^\W_]{2}")
_SPEECH_RE = re.compile(r"^[-\u2010-\u2015]\s*\w|[♪♫]|[.!\u2026][\"'\u201d\u2019]?$")
_WORD_OR_MUSIC_RE = re.compile(r"\w|[♪♫]")


@dataclass(frozen=True)
class Change:
    """One cue the engine touched. ``after`` is None when the whole cue goes."""

    index: int
    start_ms: int
    end_ms: int
    before: str
    after: str | None
    reason: str


@dataclass
class Result:
    text: str
    total_cues: int
    changes: list[Change] = field(default_factory=list)
    stopped: str | None = None


@dataclass
class _Cue:
    start_ms: int
    end_ms: int
    # Lines of the text and what separates each from the next: a line ending, or \N inside an ASS event.
    lines: list[tuple[str, str]]
    first: int  # the first line of the file that belongs to the cue
    last: int  # one past the last, with the blank lines that follow
    body: int  # the line of the file where the text begins
    body_end: int  # one past the line where it ends
    prefix: str = ""  # what stands before the text on an ASS event line


def _plain(line: str) -> str:
    """What a viewer reads: no tags, no invisible characters, single spaces."""
    text = _OVERRIDE_RE.sub("", _HTML_TAG_RE.sub("", line))
    text = _INVISIBLE_RE.sub("", unicodedata.normalize("NFKC", text))
    return " ".join(text.split())[:MAX_MATCH_LENGTH]


def _names_someone(text: str) -> bool:
    """Whether a line credits a person with the subtitle."""
    if _CREDIT_RE.search(text):
        return True
    verb = _VERB_CREDIT_RE.search(text)
    return verb is not None and (not verb["name"] or (verb["name"].isupper() and not text.isupper()))


def _compile_own(pattern: str) -> re.Pattern[str]:
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f"Pattern is longer than {MAX_PATTERN_LENGTH} characters: {pattern[:40]}...")
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        try:
            return re.compile(pattern[1:-1], re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Pattern {pattern} is not a valid expression: {exc}") from exc
    text = _plain(pattern)
    if len(text) < MIN_PATTERN_LENGTH:
        raise ValueError(f"Pattern is shorter than {MIN_PATTERN_LENGTH} characters: {pattern}")
    return re.compile(re.escape(text), re.IGNORECASE)


class Rules:
    """What counts as an advert. Own patterns are plain text, or an expression between slashes."""

    def __init__(
        self, remove_credits: bool = False, patterns: Sequence[str] = (), exceptions: Sequence[str] = ()
    ) -> None:
        self.remove_credits = remove_credits
        self._patterns = self._compile(patterns)
        self._exceptions = self._compile(exceptions)

    @staticmethod
    def _compile(patterns: Sequence[str]) -> list[re.Pattern[str]]:
        wanted = [item.strip() for item in patterns if item.strip()]
        if len(wanted) > MAX_PATTERNS:
            raise ValueError(f"At most {MAX_PATTERNS} patterns are allowed.")
        return [_compile_own(item) for item in wanted]

    def reasons(self, lines: Sequence[str], at_edge: bool) -> list[str | None]:
        """Why each line of one cue is an advert, or None for the lines that stay."""
        plain = [_plain(line) for line in lines]
        kept = [any(rule.search(text) for rule in self._exceptions) for text in plain]
        credit = self._credits(plain)
        found: list[str | None] = []
        for text, keep, credited in zip(plain, kept, credit):
            reason = None
            if keep or not text:
                pass
            elif any(rule.search(text) for rule in self._patterns):
                reason = "own pattern"
            elif _BETTING_RE.search(text):
                reason = "betting site"
            elif credited:
                reason = "credit" if self.remove_credits and at_edge else None
            elif _SITE_RE.search(text):
                reason = "subtitle site"
            elif _PHRASE_RE.search(text):
                reason = "advert"
            found.append(reason)
        if not any(reason is not None and reason != "credit" for reason in found):
            return found
        whole = None if any(credit) else self._whole_cue(plain)
        for position in range(len(plain) - 1, -1, -1):
            text = plain[position]
            if found[position] is not None or kept[position] or credit[position] or not text:
                continue
            leads = position + 1 < len(plain) and found[position + 1] is not None and self._leads(text)
            if leads or self._invites(text) or (whole is not None and self._belongs(text, whole)):
                found[position] = "advert"
        return found

    @staticmethod
    def _credits(plain: Sequence[str]) -> list[bool]:
        """Which lines of one cue name the people who made the subtitle."""
        # An address is not a name: "Subtitles by www.site.com" credits nobody.
        bare = [_SITE_RE.sub(" ", _ADDRESS_RE.sub(" ", text)) for text in plain]
        credit = [_names_someone(text) for text in bare]
        for position in range(1, len(plain)):
            above = plain[position - 1]
            named = _NAME_RE.search(_LINK_WORD_RE.sub(" ", bare[position])) or _CONTACT_RE.search(plain[position])
            # "Translated by" on one line and the name on the next.
            if named and _RUNS_ON_RE.search(above) and _names_someone(f"{above} X"):
                credit[position - 1] = credit[position] = True
        if any(credit):
            # The author's own link shares the credit's fate. The address of a subtitle site does not.
            credit = [
                credited
                or bool(_CONTACT_RE.search(text))
                or (bool(_ADDRESS_RE.search(text)) and not _SITE_RE.search(text) and not _NAME_RE.search(rest))
                for credited, text, rest in zip(credit, plain, bare)
            ]
        return credit

    @staticmethod
    def _whole_cue(plain: Sequence[str]) -> int | None:
        """How many words a line needs to belong to the advert of this cue. None when the advert is one line only."""
        for text in plain:
            if match := _WHOLE_CUE_RE.search(text):
                if not match["release"]:
                    return 3  # "someone" above the address is a name
                if not _NAME_RE.search(_SITE_RE.sub(" ", _ADDRESS_RE.sub(" ", text))):
                    return 1  # "Downloaded from" in any language, with nothing but the address below it
        return None

    @staticmethod
    def _leads(text: str) -> bool:
        """Whether a line introduces the address below it: "Descargado de", but not "Come on"."""
        return bool(_LEADS_TO_RE.search(text) and (_ADVERT_WORD_RE.search(text) or _LEAD_WORD_RE.search(text)))

    @staticmethod
    def _invites(text: str) -> bool:
        return bool(_COMPANION_RE.search(text) or (_INVITE_RE.search(text) and not _SPEECH_RE.search(text)))

    @staticmethod
    def _belongs(text: str, words: int) -> bool:
        """Whether a line next to an advert that fills its cue is part of it, and not speech or a name."""
        if not _ADVERT_WORD_RE.search(text):
            return False
        if _SPEECH_RE.search(text) or (text.endswith("?") and not re.search(_SUBTITLE_WORD, text, re.IGNORECASE)):
            return False
        return len(text.split()) >= words


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise ``TimeoutError`` when the work inside takes longer. ``re`` has no limit of its own, but a signal stops it."""
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(*_: object) -> None:
        raise TimeoutError

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def _clock_ms(hours: str | None, minutes: str, seconds: str, fraction: str) -> int:
    whole = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    return whole * 1000 + int(fraction.ljust(3, "0"))


def _split_ending(line: str) -> tuple[str, str]:
    text = line.rstrip("\r\n")
    return text, line[len(text):]


def _blank(line: str) -> bool:
    return not line.strip()


def _timed_cues(lines: list[str], vtt: bool) -> list[_Cue]:
    """The cues of an SRT or WebVTT file."""
    timings = [(number, match) for number, line in enumerate(lines) if (match := _TIMING_RE.match(line))]
    heads: list[int] = []
    for position, (number, _) in enumerate(timings):
        floor = timings[position - 1][0] + 1 if position else 0
        above = number - 1
        has_head = above >= floor and (
            (not _blank(lines[above]) and (above == 0 or _blank(lines[above - 1])) and lines[above][:6] != "WEBVTT")
            if vtt
            else lines[above].strip().isdecimal()
        )
        heads.append(above if has_head else number)
    cues = []
    for position, (number, match) in enumerate(timings):
        last = heads[position + 1] if position + 1 < len(heads) else len(lines)
        body_end = last
        if vtt:
            # A blank line ends a WebVTT cue. What follows it, such as a NOTE, is not part of the cue.
            body_end = next((at for at in range(number + 1, last) if _blank(lines[at])), last)
            last = next((at for at in range(body_end, last) if not _blank(lines[at])), last)
        while body_end > number + 1 and _blank(lines[body_end - 1]):
            body_end -= 1
        groups = match.groups()
        cues.append(
            _Cue(
                start_ms=_clock_ms(*groups[:4]),
                end_ms=_clock_ms(*groups[4:]),
                lines=[_split_ending(line) for line in lines[number + 1 : body_end]],
                first=heads[position],
                last=last,
                body=number + 1,
                body_end=body_end,
            )
        )
    return cues


def _ass_cues(lines: list[str]) -> list[_Cue]:
    """The Dialogue events of an ASS or SSA file."""
    cues = []
    in_events = False
    fields: list[str] = []
    for number, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            in_events = stripped.lower() == "[events]"
            continue
        if not in_events:
            continue
        kind, _, rest = line.partition(":")
        kind = kind.strip().lower()
        if kind == "format":
            fields = [name.strip().lower() for name in rest.split(",")]
        if kind != "dialogue" or not {"start", "end"} <= set(fields) or fields[-1] != "text":
            continue
        event, ending = _split_ending(line)
        values = event.partition(":")[2].split(",", len(fields) - 1)
        if len(values) != len(fields):
            continue
        start = _ASS_CLOCK_RE.match(values[fields.index("start")])
        end = _ASS_CLOCK_RE.match(values[fields.index("end")])
        if not start or not end:
            continue
        parts = _ASS_BREAK_RE.split(values[-1])
        texts = [(parts[at], parts[at + 1] if at + 1 < len(parts) else ending) for at in range(0, len(parts), 2)]
        cues.append(
            _Cue(
                start_ms=_clock_ms(*start.groups()),
                end_ms=_clock_ms(*end.groups()),
                lines=texts,
                first=number,
                last=number + 1,
                body=number,
                body_end=number + 1,
                prefix=event[: len(event) - len(values[-1])],
            )
        )
    return cues


def _without(lines: list[tuple[str, str]], reasons: Sequence[str | None]) -> list[tuple[str, str]]:
    """The lines that stay, with the tags of the removed lines moved so the cue looks as it did."""
    kept: list[tuple[str, str]] = []
    opened: list[tuple[str, str]] = []  # (tag name, tag) still open when their line went
    overrides = ""
    for (text, separator), reason in zip(lines, reasons):
        if reason is None:
            lead = overrides + "".join(tag for _, tag in opened)
            kept.append((lead + text, separator))
            opened, overrides = [], ""
            continue
        overrides += "".join(_OVERRIDE_RE.findall(text))
        for match in _HTML_TAG_RE.finditer(text):
            closing, name = match.group(1), match.group(2).lower()
            if not closing:
                opened.append((name, match.group(0)))
                continue
            partner = next((at for at in range(len(opened) - 1, -1, -1) if opened[at][0] == name), None)
            if partner is not None:
                del opened[partner]
            elif kept:
                kept[-1] = (kept[-1][0] + match.group(0), kept[-1][1])
    if not any(_WORD_OR_MUSIC_RE.search(_plain(text)) for text, _ in kept):
        return []
    position = "".join(tag for tag in _OVERRIDE_RE.findall(overrides) if _POSITION_RE.search(tag))
    kept[0] = (position + kept[0][0], kept[0][1])
    # The last line keeps the ending the cue had: the file may stop without a line break.
    kept[-1] = (kept[-1][0], lines[-1][1])
    return kept


def _readable(lines: Sequence[tuple[str, str]]) -> str:
    return "\n".join(text for text, _ in lines)


def _rebuild(lines: list[str], cues: list[_Cue], edits: dict[int, list[tuple[str, str]]], srt: bool) -> str:
    """The file with the edits applied. An empty edit removes the cue."""
    out = list(lines)
    removed = 0
    for position, cue in enumerate(cues):
        edit = edits.get(position)
        if edit is not None and not edit:
            out[cue.first : cue.last] = [""] * (cue.last - cue.first)
            removed += 1
            continue
        if edit:
            out[cue.body : cue.body_end] = [""] * (cue.body_end - cue.body)
            out[cue.body] = cue.prefix + "".join(text + separator for text, separator in edit)
        if srt and removed and cue.first < cue.body - 1:
            number = lines[cue.first].strip()
            if int(number) > removed:
                out[cue.first] = lines[cue.first].replace(number, str(int(number) - removed), 1)
    last_kept = max(position for position in range(len(cues)) if edits.get(position) != [])
    if last_kept < len(cues) - 1 and cues[last_kept].body_end < cues[last_kept].last:
        # The last cue went: the file ends the way it did, not with the gap that stood before that cue.
        tail = cues[-1]
        if tail.last == len(lines):
            gap = slice(cues[last_kept].body_end, cues[last_kept].last)
            out[gap] = [""] * (gap.stop - gap.start)
            out[tail.body_end : tail.last] = lines[tail.body_end : tail.last]
    return "".join(out)


def clean(text: str, fmt: str, rules: Rules) -> Result:
    """Remove the adverts from one subtitle, or say why nothing was removed."""
    lines = _LINES_RE.findall(text)
    fmt = fmt.lower()
    cues = _ass_cues(lines) if fmt in ("ass", "ssa") else _timed_cues(lines, vtt=fmt == "vtt")
    result = Result(text=text, total_cues=len(cues))
    if not cues:
        return result
    texts = [[line for line, _ in cue.lines] for cue in cues]
    edits: dict[int, list[tuple[str, str]]] = {}
    changes: list[Change] = []
    while True:
        # A cue that goes is not the start or the end of anything, so the ends are measured again without it.
        staying = [cue for position, cue in enumerate(cues) if edits.get(position) != []]
        if not staying:
            break
        opening = min(cue.start_ms for cue in staying) + EDGE_MS
        closing = max(cue.end_ms for cue in staying) - EDGE_MS
        gone = len(cues) - len(staying)
        edits, changes = {}, []
        for position, cue in enumerate(cues):
            at_edge = cue.start_ms <= opening or cue.end_ms >= closing
            reasons = rules.reasons(texts[position], at_edge)
            reason = next((item for item in reasons if item is not None), None)
            if reason is None:
                continue
            edit = _without(cue.lines, reasons)
            edits[position] = edit
            changes.append(
                Change(
                    index=position + 1,
                    start_ms=cue.start_ms,
                    end_ms=cue.end_ms,
                    before=_readable(cue.lines),
                    after=_readable(edit) if edit else None,
                    reason=reason,
                )
            )
        if sum(1 for edit in edits.values() if not edit) <= gone:
            break
    if not changes:
        return result
    limit = max(MAX_CUES, int(len(cues) * MAX_SHARE))
    if len(changes) > limit:
        result.stopped = (
            f"{len(changes)} of {len(cues)} cues look like adverts, more than the limit of {limit}. "
            "Nothing was changed."
        )
        return result
    if sum(1 for change in changes if change.after is None) == len(cues):
        result.stopped = "Every cue looks like an advert. Nothing was changed."
        return result
    result.text = _rebuild(lines, cues, edits, srt=fmt == "srt")
    result.changes = changes
    return result
