"""Subtitle Check: says which subtitles are bad, why, and offers to fix each one.

It reads the text for the wrong language, broken characters, a broken order and an early end, and has the host's
sync engines measure the timing. Files change only when the user asks for it, or when automatic fixing is on.
"""

from __future__ import annotations

import base64
import binascii
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sc_text
import sc_timing
from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import CANCELLED, CONFLICT, INVALID_CONFIG, NOT_FOUND, PluginError
from bazarr_plugin_sdk.extension.v1 import ExtensionPlugin
from bazarr_plugin_sdk.host import HostClient
from sc_store import BAD, GOOD, UNSURE, Key, Store

VERSION = "0.1.0"
DEFAULTS: dict[str, Any] = {
    "check_new": True,
    "check_timing": True,
    "timing_limit": 1.0,
    "nightly": False,
    "nightly_timing": 50,
    "auto_fix": False,
}
NUMBERS = {"timing_limit": (0.3, 10.0), "nightly_timing": (0, 1000)}

MEDIA_TYPES = ["episode", "movie", "source", "sports"]
FORMATS = ["srt", "ass", "ssa", "vtt"]
REF = ("language", "hi", "forced")
LIBRARY_TASK = "library"
PAGE_SIZE = 50
MAX_JOBS = 200
UNFINISHED = ("pending", "running")
LIST_SIZE = 200
# One engine can wait for other syncs and then read a long film.
ENGINE_TIMEOUT = 900.0
SEARCH_TIMEOUT = 600.0
SEARCHES = 3
AD_REMOVAL = "subtitle.ad_removal.v1"
AD_REMOVAL_TIMEOUT = 60.0
# A run stops this long before the host would end it, and the next one continues.
TIME_LEFT = 120.0
# The furthest a resync may move a file, in seconds.
FURTHEST = 600

GONE = "The subtitle is gone"
CHANGED_BEFORE = "The file had changed, so it was checked again"
CHANGED_DURING = "The file changed meanwhile"

RESYNC = "resync"
REPLACE = "replace"
_FIXES = {
    sc_text.LANGUAGE: (REPLACE,),
    sc_text.CHARACTERS: (REPLACE,),
    sc_text.ACCENTS: (REPLACE,),
    sc_text.STRUCTURE: (REPLACE,),
    sc_text.LENGTH: (REPLACE,),
    sc_text.OVERRUN: (REPLACE,),
    sc_timing.SHIFTED: (RESYNC, REPLACE),
    sc_timing.SPEED: (RESYNC, REPLACE),
    sc_timing.UNSURE: (RESYNC,),
}
# Automatic fixing only acts on what is certain. The rest is shown and left to the user.
_AUTOMATIC = {
    sc_text.LANGUAGE: REPLACE,
    sc_text.CHARACTERS: REPLACE,
    sc_text.LENGTH: REPLACE,
    sc_timing.SHIFTED: RESYNC,
}

_NAMES = {
    "ar": "Arabic", "bg": "Bulgarian", "bn": "Bengali", "bs": "Bosnian", "ca": "Catalan", "cs": "Czech",
    "da": "Danish", "de": "German", "el": "Greek", "en": "English", "es": "Spanish", "et": "Estonian",
    "eu": "Basque", "fa": "Persian", "fi": "Finnish", "fr": "French", "gl": "Galician", "he": "Hebrew",
    "hi": "Hindi", "hr": "Croatian", "hu": "Hungarian", "id": "Indonesian", "is": "Icelandic", "it": "Italian",
    "ja": "Japanese", "ko": "Korean", "lt": "Lithuanian", "lv": "Latvian", "mk": "Macedonian", "ms": "Malay",
    "nl": "Dutch", "no": "Norwegian", "pl": "Polish", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian",
    "sk": "Slovak", "sl": "Slovenian", "sq": "Albanian", "sr": "Serbian", "sv": "Swedish", "th": "Thai",
    "tl": "Filipino", "tr": "Turkish", "uk": "Ukrainian", "ur": "Urdu", "vi": "Vietnamese", "zh": "Chinese",
}  # fmt: skip


def language_name(code: str) -> str:
    return _NAMES.get(code, f"in another language ({code})")


@dataclass(frozen=True)
class Checked:
    findings: tuple[sc_text.Finding, ...]
    timing: sc_timing.Timing | None

    @property
    def status(self) -> str:
        if self.findings or (self.timing and self.timing.verdict in (sc_timing.SHIFTED, sc_timing.SPEED)):
            return BAD
        return UNSURE if self.timing and self.timing.verdict == sc_timing.UNSURE else GOOD

    @property
    def problems(self) -> list[dict[str, str]]:
        found = [{"check": finding.check, "message": finding.message} for finding in self.findings]
        if self.timing and self.timing.message:
            found.append({"check": self.timing.verdict, "message": self.timing.message})
        return found

    @property
    def message(self) -> str:
        return ". ".join(problem["message"] for problem in self.problems) or "No problems found"


class _Detector:
    """The language detector, loaded on first use. A machine that cannot load it only misses this check."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model: Any = None
        self.failed: bool | None = None

    def load(self) -> Any:
        with self._lock:
            if self.failed is None:
                try:
                    from py3langid.langid import LanguageIdentifier

                    self._model = LanguageIdentifier.from_model_file("data/model.npz.xz", norm_probs=True)
                    self.failed = False
                except Exception:
                    self.failed = True
        return self._model


def _content(reply: Mapping[str, Any]) -> bytes:
    try:
        return base64.b64decode(str(reply.get("content_b64") or ""), validate=True)
    except (binascii.Error, ValueError):
        return b""


def _title(item: Mapping[str, Any]) -> str:
    title = str(item.get("title") or "").strip() or "Untitled"
    season, episode = item.get("season_number"), item.get("episode_number")
    series = str(item.get("series_title") or "").strip()
    if series and isinstance(season, int) and isinstance(episode, int):
        # The host puts the series in front of the titles of Sonarr episodes, not of folder episodes.
        return f"{series} {season}x{episode:02d} {title.removeprefix(f'{series} - ')}"
    year = item.get("year")
    return f"{title} ({year})" if year and str(year) not in title else title


def _described(item: Mapping[str, Any], ref: Mapping[str, Any]) -> dict[str, Any] | None:
    wanted = (str(ref.get("language")), bool(ref.get("hi")), bool(ref.get("forced")))
    for found in _own_files(item):
        if (found["language"], bool(found.get("hi")), bool(found.get("forced"))) == wanted:
            return found
    return None


def _own_files(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The subtitle files that can be checked: not inside the video, not two languages combined in one file."""
    return [
        dict(found)
        for found in item.get("subtitles") or ()
        if not found.get("embedded")
        and not found.get("combined")
        and found.get("file_version")
        and str(found.get("format") or "").lower() in FORMATS
    ]


class SubtitleCheckPlugin(ExtensionPlugin):
    max_in_flight = 4

    def __init__(self) -> None:
        self._detector = _Detector()
        self._stores: dict[Path, Store] = {}
        self._lock = threading.Lock()
        self._measures: bool | None = None

    # ------------------------------------------------------------------ settings

    def describe(self) -> dict[str, Any]:
        return {"name": "Subtitle Check", "version": VERSION}

    @staticmethod
    def _settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
        return {name: (config or {}).get(name, default) for name, default in DEFAULTS.items()}

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        settings = self._settings(config)
        errors = []
        for name, (low, high) in NUMBERS.items():
            value = settings[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                errors.append({"field": name, "message": f"Must be a number between {low:g} and {high:g}."})
        return {"valid": not errors, "errors": errors, "contributions": self.contributions(config, ctx)}

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        settings = self._settings(config)
        schedule = {"type": "cron", "expression": "30 3 * * *"} if settings["nightly"] else {"type": "manual"}
        events = ["subtitle_downloaded", "subtitle_upgraded"] if settings["check_new"] else []
        return {
            "subtitle_actions": [
                {
                    "id": "check",
                    "label": "Check subtitle",
                    "description": "Look for the wrong language, broken characters, an early end and bad timing.",
                    "op": "run",
                    "media_types": MEDIA_TYPES,
                    "formats": FORMATS,
                }
            ],
            "tasks": [{"id": LIBRARY_TASK, "name": "Check the subtitle library", "schedule": schedule}],
            # After other plugins have changed the file.
            "events": [{"event": event, "priority": 900} for event in events],
        }

    def test(self, config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del secrets
        self._detector.load()
        notes = []
        if self._detector.failed:
            notes.append("The language check cannot run on this machine")
        if ctx is not None and not self._can_measure(HostClient(ctx)):
            notes.append("The timing check needs a newer Bazarr+")
        return {"ok": True, "message": ". ".join(notes) or "All checks can run"}

    # ------------------------------------------------------------------ checking

    def _store(self, ctx: PluginContext) -> Store:
        if ctx.data_dir is None:
            raise PluginError(INVALID_CONFIG, "Subtitle Check needs its data folder.")
        folder = Path(ctx.data_dir)
        with self._lock:
            if folder not in self._stores:
                self._stores[folder] = Store(folder)
            return self._stores[folder]

    def _can_measure(self, host: HostClient) -> bool:
        # The host starts new workers when it is updated, so asking once is enough.
        if self._measures is None:
            self._measures = "sync_check" in (host.plugins.catalog_sync().get("builtin_tools") or ())
        return self._measures

    def _judge_text(
        self,
        subtitle: sc_text.Subtitle,
        ref: Mapping[str, Any],
        duration: float | None,
        others: Callable[[], list[int]],
        *,
        sports: bool,
    ) -> tuple[sc_text.Finding, ...]:
        language, forced = str(ref["language"]), bool(ref.get("forced"))
        outcomes = [sc_text.check_characters(subtitle, language)]
        if not isinstance(outcomes[0], sc_text.Finding) or outcomes[0].check == sc_text.ACCENTS:
            outcomes.append(sc_text.check_structure(subtitle))
            model = None if forced else self._detector.load()
            if model is not None:
                outcomes.append(
                    sc_text.check_language(
                        subtitle, language, lambda text: model.classify(text)[0], model.labels, language_name
                    )
                )
            if not forced and not sports:
                length = None if duration is None else int(duration * 1000)
                # The other subtitles are only read when this one looks too short, or nothing else can tell.
                if length is None or subtitle.ends < length * sc_text.EARLY_END:
                    outcomes.append(sc_text.check_length(subtitle, length, others()))
                else:
                    outcomes.append(sc_text.check_length(subtitle, length))
        return tuple(outcome for outcome in outcomes if isinstance(outcome, sc_text.Finding))

    def _judge_timing(
        self, host: HostClient, target: Mapping[str, Any], ref: Mapping[str, Any], fmt: str, raw: bytes, limit: float
    ) -> sc_timing.Timing:
        content = base64.b64encode(raw).decode("ascii")

        def measure(engine: str) -> Mapping[str, Any] | None:
            try:
                reply = host.subtitles.run_tool_sync(
                    target,
                    "sync_check",
                    content_b64=content,
                    format=fmt,
                    language=str(ref["language"]),
                    hi=bool(ref.get("hi")),
                    params={"engines": [engine]},
                    timeout=ENGINE_TIMEOUT,
                )
            except PluginError as error:
                if error.code == CANCELLED:
                    raise
                return None
            engines = reply.get("engines")
            return engines[0] if isinstance(engines, list) and engines else None

        return sc_timing.judge(measure, limit)

    def _other_ends(self, host: HostClient, item: Mapping[str, Any], ref: Mapping[str, Any]) -> list[int]:
        ends = []
        for other in _own_files(item):
            same = (other["language"], bool(other.get("hi"))) == (ref["language"], bool(ref.get("hi")))
            if other.get("forced") or same:
                continue
            try:
                reply = host.subtitles.read_sync(item["target"], {name: other.get(name) for name in REF})
            except PluginError as error:
                if error.code == CANCELLED:
                    raise
                continue
            ends.append(sc_text.read(_content(reply), str(other["format"]), str(other["language"])).ends)
        return ends

    def _check(
        self,
        ctx: PluginContext,
        settings: Mapping[str, Any],
        target: Mapping[str, Any],
        ref: Mapping[str, Any],
        *,
        timing: bool,
        provider: str = "",
        note: str = "",
    ) -> tuple[Checked, dict[str, Any], bytes] | None:
        """Check one subtitle and remember the result. ``None`` when the file is gone."""
        host, store = HostClient(ctx), self._store(ctx)
        item = host.media.get_item_sync(target)["item"]
        key = Key.of(item.get("target") or target, ref)
        described = _described(item, ref)
        if described is None:
            store.forget(key)
            return None
        reply = host.subtitles.read_sync(target, {name: described.get(name) for name in REF})
        raw, fmt = _content(reply), str(reply.get("format") or described["format"])
        version = str(reply.get("file_version") or described["file_version"])
        subtitle = sc_text.read(raw, fmt, key.language)
        duration = item.get("duration_seconds")
        findings = self._judge_text(
            subtitle,
            key.ref,
            float(duration) if isinstance(duration, (int, float)) else None,
            lambda: self._other_ends(host, item, key.ref),
            sports=key.media_type == "sports",
        )
        # The page asks in another process, so it has to be written down.
        if self._detector.failed is not None and self._detector.failed != bool(store.recall("no_language_check")):
            store.remember("no_language_check", self._detector.failed)
        verdict = None
        # Timing says nothing about a file that has to be replaced anyway.
        judged = key.forced or any(finding.check != sc_text.ACCENTS for finding in findings)
        if timing and settings["check_timing"] and not judged and self._can_measure(host):
            store.follow_limit(float(settings["timing_limit"]))
            verdict = self._judge_timing(host, target, key.ref, fmt, raw, float(settings["timing_limit"]))
        checked = Checked(findings, verdict)
        store.save(
            key,
            title=_title(item),
            file_version=version,
            status=checked.status,
            findings=checked.problems,
            timing=verdict.verdict if verdict else "",
            timing_done=judged or (verdict is not None and verdict.verdict != sc_timing.UNAVAILABLE),
            provider=provider,
            note=note,
        )
        return checked, {"key": key, "item": item, "format": fmt, "file_version": version}, raw

    # ------------------------------------------------------------------ fixing

    def _resync(self, ctx: PluginContext, settings: Mapping[str, Any], key: Key, file: Mapping[str, Any], raw: bytes) -> str:
        """Sync a copy and keep it only when it is in time afterwards. Returns what happened."""
        host = HostClient(ctx)
        ctx.progress(1, 3, "Resyncing")
        row = self._store(ctx).get(key) or {}
        params: dict[str, Any] = {"max_offset_seconds": FURTHEST}
        if row.get("timing") == sc_timing.SPEED:
            params |= {"no_fix_framerate": False, "gss": False}
        reply = host.subtitles.run_tool_sync(
            key.target,
            "sync",
            content_b64=base64.b64encode(raw).decode("ascii"),
            format=file["format"],
            language=key.language,
            hi=key.hi,
            params=params,
            timeout=ENGINE_TIMEOUT,
        )
        synced = _content(reply)
        if not synced or synced == raw or reply.get("synced") is False:
            return "Resync changed nothing"
        if self._can_measure(host):
            ctx.progress(2, 3, "Checking the result")
            after = self._judge_timing(
                host, key.target, key.ref, file["format"], synced, float(settings["timing_limit"])
            )
            if after.verdict != sc_timing.IN_TIME:
                return "Resync did not bring it in time, so the file was left alone"
        self._write(host, key, file, synced, "Resynced by Subtitle Check")
        return "Resynced"

    def _replace(self, ctx: PluginContext, key: Key, file: Mapping[str, Any], raw: bytes) -> tuple[str, str]:
        """Find another subtitle that passes the text checks. Returns what happened and the new provider."""
        host = HostClient(ctx)
        row = self._store(ctx).get(key) or {}
        catalog = host.plugins.catalog_sync()
        providers = [name for name in catalog.get("regular_providers") or () if name != row.get("provider")]
        cleaners = [plugin["id"] for plugin in catalog.get("plugins") or () if AD_REMOVAL in plugin.get("provides", ())]
        item, reason = file["item"], "No other subtitle was found"
        duration = item.get("duration_seconds")
        old = sc_text.read(raw, file["format"], key.language).cues
        for attempt in range(SEARCHES):
            if not providers:
                break
            ctx.progress(attempt, SEARCHES, "Searching for another subtitle")
            reply = host.subtitles.search_sync(
                key.target,
                target_language=key.language,
                hi=key.hi,
                forced=key.forced,
                providers=providers,
                timeout=SEARCH_TIMEOUT,
            )
            if not reply.get("found"):
                break
            provider, fmt = str(reply.get("provider") or ""), str(reply.get("format") or "srt")
            found = self._without_ads(host, cleaners, _content(reply), fmt)
            subtitle = sc_text.read(found, fmt, key.language)
            findings = self._judge_text(
                subtitle,
                key.ref,
                float(duration) if isinstance(duration, (int, float)) else None,
                lambda: self._other_ends(host, item, key.ref),
                sports=key.media_type == "sports",
            )
            if subtitle.cues == old:
                reason = "Only the same subtitle was found"
            elif fmt.lower().lstrip(".") != str(file["format"]).lower():
                reason = "Only a subtitle in another format was found"
            elif findings:
                reason = "The subtitles that were found have problems too"
            else:
                self._write(host, key, file, found, f"Replaced by Subtitle Check, from {provider}")
                return "Replaced", provider
            if provider not in providers:
                break
            providers.remove(provider)
        return f"{reason}, so the file was left alone", ""

    @staticmethod
    def _without_ads(host: HostClient, cleaners: list[str], content: bytes, fmt: str) -> bytes:
        """What the ad removal plugin makes of a download. The host runs it on its own downloads only."""
        for plugin_id in cleaners:
            request = {"content_b64": base64.b64encode(content).decode("ascii"), "format": fmt, "automatic": True}
            try:
                reply = host.plugins.call_sync(plugin_id, "process", request, timeout=AD_REMOVAL_TIMEOUT)
                content = _content(reply) or content
            except PluginError as error:
                if error.code == CANCELLED:
                    raise
        return content

    @staticmethod
    def _write(host: HostClient, key: Key, file: Mapping[str, Any], content: bytes, note: str) -> None:
        host.subtitles.write_sync(
            key.target,
            content_b64=base64.b64encode(content).decode("ascii"),
            language=key.language,
            hi=key.hi,
            forced=key.forced,
            format=file["format"],
            expected_file_version=file["file_version"],
            create_backup=True,
            history_note=note,
        )

    def _fix(self, ctx: PluginContext, settings: Mapping[str, Any], key: Key, action: str, seen_version: str = "") -> str:
        """Resync or replace one subtitle, then check it again. Returns what the user should read."""
        store = self._store(ctx)
        host = HostClient(ctx)
        item = host.media.get_item_sync(key.target)["item"]
        described = _described(item, key.ref)
        if described is None:
            store.forget(key)
            return GONE
        reply = host.subtitles.read_sync(key.target, key.ref)
        raw = _content(reply)
        file = {
            "item": item,
            "format": str(reply.get("format") or described["format"]),
            "file_version": str(reply.get("file_version") or described["file_version"]),
        }
        if seen_version and file["file_version"] != seen_version:
            self._check(ctx, settings, key.target, key.ref, timing=True, note=CHANGED_BEFORE)
            return CHANGED_BEFORE
        provider = ""
        try:
            if action == RESYNC:
                note = self._resync(ctx, settings, key, file, raw)
            else:
                note, provider = self._replace(ctx, key, file, raw)
        except PluginError as error:
            if error.code == CANCELLED:
                raise
            note = CHANGED_DURING if error.code == CONFLICT else f"Failed: {error.message}"
        ctx.progress(3, 3, note)
        self._check(ctx, settings, key.target, key.ref, timing=True, provider=provider, note=note)
        return note

    def _fix_automatically(self, ctx: PluginContext, settings: Mapping[str, Any], key: Key) -> str:
        """Act on the stored result, when it is certain and was not acted on before."""
        store = self._store(ctx)
        row = store.get(key)
        if row is None or row["status"] != BAD:
            return ""
        action = next((_AUTOMATIC[p["check"]] for p in row["findings"] if p["check"] in _AUTOMATIC), None)
        if action is None:
            return ""
        if row["file_version"] in (row["attempted_version"], row["ignored_version"]):
            return ""
        note = self._fix(ctx, settings, key, action, row["file_version"])
        after = store.get(key)
        if after is not None and note not in (CHANGED_BEFORE, CHANGED_DURING):
            # One attempt, whether it helped or not. A file that changed was not tried yet.
            store.set(key, attempted_version=after["file_version"])
        return note

    # ------------------------------------------------------------------ entry points

    def on_event(
        self, event: dict[str, Any], config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext
    ) -> dict[str, Any]:
        del secrets
        settings = self._settings(config)
        payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else event
        target, ref = payload.get("target"), payload.get("subtitle")
        if not settings["check_new"] or not isinstance(target, Mapping) or not isinstance(ref, Mapping):
            return {"handled": False}
        result = self._check(ctx, settings, target, ref, timing=True, provider=str(payload.get("provider") or ""))
        if result is None:
            return {"handled": False}
        checked, file, _raw = result
        note = self._fix_automatically(ctx, settings, file["key"]) if settings["auto_fix"] else ""
        return {"handled": True, "message": note or checked.message}

    def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        settings = self._settings(request.get("config"))
        target, ref = request.get("target"), request.get("subtitle_ref")
        action = str(request.get("action_id") or "")
        if not isinstance(target, Mapping) or not isinstance(ref, Mapping) or not ref.get("language"):
            raise PluginError(INVALID_CONFIG, "Choose a subtitle to check.")
        if action not in ("check", RESYNC, REPLACE):
            raise PluginError(INVALID_CONFIG, f"Unknown action '{action}'.")
        key = Key.of(target, ref)
        try:
            if action == "check":
                result = self._check(ctx, settings, target, ref, timing=True)
                message = result[0].message if result else GONE
            else:
                message = self._fix(ctx, settings, key, action, str(request.get("file_version") or ""))
        except PluginError as error:
            if error.code != NOT_FOUND:
                raise
            self._store(ctx).forget(key)
            message = GONE
        ctx.progress(1, 1, message)
        return {"ok": True, "message": message}

    def on_task(
        self, task_id: str, config: dict[str, Any], secrets: dict[str, Any], ctx: PluginContext
    ) -> dict[str, Any]:
        del secrets
        if task_id != LIBRARY_TASK:
            raise PluginError(INVALID_CONFIG, f"Unknown task '{task_id}'.")
        return self._check_library(ctx, self._settings(config))

    def _check_library(self, ctx: PluginContext, settings: Mapping[str, Any]) -> dict[str, Any]:
        """Read every new or changed subtitle, then time some. What does not fit is left for the next run."""
        host, store = HostClient(ctx), self._store(ctx)

        def out_of_time() -> bool:
            ctx.raise_if_cancelled()
            left = ctx.remaining_deadline
            return left is not None and left < TIME_LEFT

        known = store.versions()
        seen: set[Key] = set()
        texts: list[Key] = []
        complete = True
        for media_type in MEDIA_TYPES:
            offset = 0
            while True:
                try:
                    items = host.media.list_items_sync(media_types=[media_type], limit=LIST_SIZE, offset=offset)["items"]
                except PluginError as error:
                    if error.code == CANCELLED:
                        raise
                    ctx.logger.warning("Could not list %s subtitles: %s", media_type, error.message)
                    complete = False
                    break
                for item in items:
                    for found in _own_files(item) if item.get("has_file") else ():
                        key = Key.of(item["target"], found)
                        seen.add(key)
                        if known.get(key) != found["file_version"]:
                            texts.append(key)
                offset += LIST_SIZE
                if len(items) < LIST_SIZE or out_of_time():
                    break
        if out_of_time():
            complete = False
        if complete:
            store.forget_all_but(seen)
        done = fixed = 0

        def attempt(work: Callable[[], Any], key: Key) -> Any:
            """One file that fails must not stop the others."""
            try:
                return work()
            except PluginError as error:
                if error.code == CANCELLED:
                    raise
                ctx.logger.warning("Could not check a subtitle: %s", error.message)
                store.put_last(key)
                return None

        def check(key: Key, timing: bool) -> None:
            attempt(lambda: self._check(ctx, settings, key.target, key.ref, timing=timing), key)

        for key in texts:
            if out_of_time():
                complete = False
                break
            ctx.progress(done, len(texts), "Reading subtitles")
            check(key, timing=False)
            done += 1
        timed = 0
        if not out_of_time() and settings["check_timing"] and self._can_measure(host):
            store.follow_limit(float(settings["timing_limit"]))
            budget = store.waiting_for_timing()[: int(settings["nightly_timing"])]
            for key in budget:
                if out_of_time():
                    break
                ctx.progress(timed, len(budget), "Checking the timing")
                check(key, timing=True)
                timed += 1
        # Every problem that was found, in this run or before automatic fixing was switched on.
        problems = store.not_yet_fixed() if settings["auto_fix"] else []
        for number, key in enumerate(problems):
            if out_of_time():
                break
            ctx.progress(number, len(problems), "Fixing")
            if attempt(lambda key=key: self._fix_automatically(ctx, settings, key), key):
                fixed += 1
        counts = store.counts()
        message = f"{done} read, {timed} timed, {counts['bad']} with problems"
        ctx.progress(1, 1, message)
        return {"ok": True, "message": message, "complete": complete, "read": done, "timed": timed, "fixed": fixed}

    # ------------------------------------------------------------------ the page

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
        del secrets, target
        if ctx is None:
            raise PluginError(INVALID_CONFIG, "This action needs the host.")
        params = params or {}
        host, store = HostClient(ctx), self._store(ctx)
        if action == "list":
            return self._list(host, store, params)
        if action == "check_library":
            running = self._job(host, store.recall("library_job")) in UNFINISHED
            if not running:
                queued = host.jobs.enqueue_sync("on_task", {"task_id": LIBRARY_TASK}, job_name="Check the subtitle library")
                store.remember("library_job", queued.get("job_id"))
            return {"ok": True}
        key = self._page_key(params)
        version = str(params.get("file_version") or "")
        if action in ("ignore", "unignore"):
            store.set(key, ignored_version=version if action == "ignore" else "")
            return {"ok": True}
        if action in (RESYNC, REPLACE, "check"):
            row = store.get(key)
            verb = {RESYNC: "Resync", REPLACE: "Replace", "check": "Check"}[action]
            queued = host.jobs.enqueue_sync(
                "run",
                {"action_id": action, "target": key.target, "subtitle_ref": key.ref, "file_version": version},
                job_name=f"{verb} subtitle: {row['title'] if row else key.language}",
            )
            return {"ok": True, "job_id": queued.get("job_id")}
        raise PluginError(INVALID_CONFIG, f"Unknown action '{action}'.")

    @staticmethod
    def _page_key(params: Mapping[str, Any]) -> Key:
        try:
            return Key.of(params["target"], params["subtitle_ref"])
        except (KeyError, TypeError, ValueError):
            raise PluginError(INVALID_CONFIG, "Choose a subtitle first.") from None

    @staticmethod
    def _job(host: HostClient, job_id: Any) -> str:
        """The state of a job, or nothing when the host does not know it any more."""
        if not isinstance(job_id, int):
            return ""
        try:
            return str(host.jobs.status_sync(job_id).get("status") or "")
        except PluginError as error:
            if error.code == CANCELLED:
                raise
            return ""

    def _list(self, host: HostClient, store: Store, params: Mapping[str, Any]) -> dict[str, Any]:
        show = "ignored" if params.get("show") == "ignored" else "open"
        offset = params.get("offset")
        offset = offset if isinstance(offset, int) and not isinstance(offset, bool) and offset > 0 else 0
        jobs = params.get("jobs")
        rows = store.page(show, PAGE_SIZE + 1, offset)
        return {
            "items": [self._shown(row) for row in rows[:PAGE_SIZE]],
            "more": len(rows) > PAGE_SIZE,
            "counts": store.counts(),
            "library_running": self._job(host, store.recall("library_job")) in UNFINISHED,
            "jobs": {str(job): self._job(host, job) for job in jobs[:MAX_JOBS]} if isinstance(jobs, list) else {},
            "can_time": self._can_measure(host),
            "can_read_language": not store.recall("no_language_check"),
        }

    @staticmethod
    def _shown(row: Mapping[str, Any]) -> dict[str, Any]:
        key: Key = row["key"]
        fixes = {fix for problem in row["findings"] for fix in _FIXES.get(problem["check"], ())}
        if any(problem["check"] in (sc_text.LANGUAGE, sc_text.CHARACTERS) for problem in row["findings"]):
            fixes.discard(RESYNC)
        return {
            "target": key.target,
            "subtitle_ref": key.ref,
            "file_version": row["file_version"],
            "title": row["title"],
            "status": row["status"],
            "problems": [problem["message"] for problem in row["findings"]],
            "fixes": [fix for fix in (RESYNC, REPLACE) if fix in fixes],
            "note": row["note"],
        }
