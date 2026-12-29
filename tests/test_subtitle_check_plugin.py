"""Tests for plugins/subtitle_check against a stand-in host with files, versions, searches and jobs."""

from __future__ import annotations

import base64
import importlib.util
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bazarr_plugin_sdk.errors import CANCELLED, CONFLICT, NOT_FOUND, PluginError

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "subtitle_check"


def _load():
    sys.path.insert(0, str(PLUGIN))
    try:
        spec = importlib.util.spec_from_file_location("subtitle_check_under_test", PLUGIN / "subtitle_check.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(PLUGIN))


plugin_module = _load()

LANGUAGES = ("hu", "en", "es")
IN_TIME = {"ffsubsync": 0.1, "autosubsync": 0.1}
LATE = {"ffsubsync": -4.0, "autosubsync": -3.9}


def _stamp(seconds):
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d},000"


def srt(language="hu", minutes=100, line="words that make up a line"):
    return "".join(
        f"{n + 1}\n{_stamp(n * 30)} --> {_stamp(n * 30 + 5)}\n{language} {line} {n}\n\n" for n in range(minutes * 2)
    ).encode()


BROKEN = srt(line="\u00c3\u00a1lom \u00c3\u00a9s val\u00c3\u00b3s\u00c3\u00a1g")


class Host:
    def __init__(self):
        self.files = {}
        self.items = {}
        self.tools = ["sync", "sync_check", "mods", "extract"]
        self.engines = dict(IN_TIME)
        self.after_sync = None
        self.found = []
        self.plugins = []
        self.cleaned = None
        self.searched = []
        self.written = []
        self.checked = 0
        self.jobs = {}
        self.failing = {}
        self.before_write = None
        self._version = 0

    def add(self, media_id=1, raw=None, *, media_type="movie", instance=None, language="hu", forced=False, **item):
        target = {"media_type": media_type, "id": media_id, "arr_instance_id": instance}
        owner = (media_type, media_id, instance)
        self.items.setdefault(
            owner,
            {"target": target, "title": f"Film {media_id}", "year": 2020, "has_file": True, "duration_seconds": 6100.0},
        ).update(item)
        self.put(owner, (language, False, forced), raw if raw is not None else srt(language))
        return target, {"language": language, "hi": False, "forced": forced}

    def put(self, owner, ref, raw):
        self._version += 1
        self.files[(owner, ref)] = (raw, f"v{self._version}")

    @staticmethod
    def _owner(target):
        return (target["media_type"], target["id"], target.get("arr_instance_id"))

    @staticmethod
    def _ref(ref):
        return (ref["language"], bool(ref.get("hi")), bool(ref.get("forced")))

    def _item(self, owner):
        subtitles = [
            {
                "language": ref[0], "hi": ref[1], "forced": ref[2], "embedded": False, "combined": False,
                "format": "srt", "file_version": version,
            }
            for (where, ref), (_raw, version) in self.files.items()
            if where == owner
        ]  # fmt: skip
        embedded = {"language": "en", "hi": False, "forced": False, "embedded": True, "format": "srt", "file_version": None}
        return {**self.items[owner], "subtitles": [embedded, *subtitles]}

    def call(self, name, params):
        op = params.get("tool") if params["op"] == "run_tool" else params["op"]
        if op in self.failing:
            raise self.failing[op]
        return getattr(self, f"_{name.split('.')[1]}_{params['op']}")(params)

    def _media_get_item(self, params):
        owner = self._owner(params["target"])
        if owner not in self.items:
            raise PluginError(NOT_FOUND, "Media item was not found.")
        return {"item": self._item(owner)}

    def _media_list_items(self, params):
        owners = [owner for owner in self.items if owner[0] in params["media_types"]]
        items = [self._item(owner) for owner in owners[params["offset"] :][: params["limit"]]]
        return {"items": [{k: v for k, v in item.items() if k != "duration_seconds"} for item in items]}

    def _subtitles_read(self, params):
        found = self.files.get((self._owner(params["target"]), self._ref(params["subtitle_ref"])))
        if found is None:
            raise PluginError(NOT_FOUND, "Subtitle file is missing.")
        return {"content_b64": base64.b64encode(found[0]).decode(), "format": "srt", "file_version": found[1]}

    def _subtitles_write(self, params):
        where = (self._owner(params["target"]), self._ref(params))
        if self.before_write:
            self.before_write(where)
        if self.files[where][1] != params["expected_file_version"]:
            raise PluginError(CONFLICT, "Subtitle file changed before write.")
        assert params["create_backup"] is True
        self.written.append((params["history_note"], base64.b64decode(params["content_b64"])))
        self.put(*where, self.written[-1][1])
        return {"file_version": self.files[where][1]}

    def _subtitles_run_tool(self, params):
        if params["tool"] == "sync_check":
            self.checked += 1
            (engine,) = params["params"]["engines"]
            offset = self.engines.get(engine)
            if self.after_sync is not None and base64.b64decode(params["content_b64"]) == self.after_sync:
                offset = 0.0
            if offset is None:
                return {"engines": [{"engine": engine, "status": "skipped", "reason": "missing_engine"}]}
            return {"engines": [{"engine": engine, "status": "success", "offset_seconds": offset, "framerate_scale_factor": 1.0}]}
        out = self.after_sync or base64.b64decode(params["content_b64"])
        return {"content_b64": base64.b64encode(out).decode(), "format": "srt", "synced": self.after_sync is not None}

    def _subtitles_search(self, params):
        self.searched.append(params["providers"])
        for provider, raw, fmt in self.found:
            if provider in params["providers"]:
                return {"found": True, "provider": provider, "format": fmt, "content_b64": base64.b64encode(raw).decode()}
        return {"found": False}

    def _plugins_catalog(self, params):
        return {"plugins": self.plugins, "builtin_tools": self.tools, "regular_providers": ["one", "two", "three", "four"]}

    def _plugins_call(self, params):
        assert (params["plugin_id"], params["target_op"]) == ("ads", "process")
        assert params["request"]["automatic"] is True and params["request"]["format"] == "srt"
        if isinstance(self.cleaned, Exception):
            raise self.cleaned
        return self.cleaned(base64.b64decode(params["request"]["content_b64"]))

    def _jobs_enqueue(self, params):
        self.jobs[len(self.jobs) + 1] = {**params, "status": "pending"}
        return {"job_id": len(self.jobs)}

    def _jobs_status(self, params):
        return {"job_id": params["job_id"], "status": self.jobs[params["job_id"]]["status"]}


class Context:
    def __init__(self, host, folder):
        self.host = host
        self.data_dir = folder
        self.logger = logging.getLogger("subtitle_check_test")
        self.logger.setLevel(logging.CRITICAL)
        self.messages = []
        self.remaining_deadline = None
        self.cancelled = False

    def host_call_sync(self, name, params, *, timeout=None, cancellable=True):
        self.raise_if_cancelled()
        return self.host.call(name, params)

    def raise_if_cancelled(self):
        if self.cancelled:
            raise PluginError(CANCELLED, "cancelled")

    def progress(self, done, total, message=""):
        self.messages.append(message)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.host = Host()
        self.ctx = Context(self.host, folder.name)

        def classify(text):
            words = [line.split()[0] for line in text.split("\n") if len(line.split()) > 1 and line.split()[0] in LANGUAGES]
            return (max(sorted(set(words)), key=words.count) if words else "en", 1.0)

        self.model = SimpleNamespace(classify=classify, labels=LANGUAGES)

    @property
    def plugin(self):
        """The host starts a new process for every call, so nothing the plugin keeps in memory is there next time."""
        plugin = plugin_module.SubtitleCheckPlugin()
        plugin._detector._model, plugin._detector.failed = self.model, self.model is None
        return plugin

    def event(self, target, ref, provider="one", **config):
        event = {"type": "subtitle_downloaded", "payload": {"target": target, "subtitle": ref, "provider": provider}}
        return self.plugin.on_event(event, config, {}, self.ctx)

    def library(self, **config):
        return self.plugin.on_task("library", config, {}, self.ctx)

    def act(self, action, **params):
        return self.plugin.run_action(action, {}, {}, self.ctx, params=params)

    def shown(self, show="open"):
        return self.act("list", show=show)["items"]

    def click(self, action, row, **config):
        """Press a button on the page and run the job it queues."""
        job_id = self.act(action, **{name: row[name] for name in ("target", "subtitle_ref", "file_version")})["job_id"]
        self.host.jobs[job_id]["status"] = "completed"
        return self.plugin.run({**self.host.jobs[job_id]["request"], "config": config}, self.ctx)["message"]


class CheckTests(Case):
    def test_a_good_download_is_not_listed(self):
        self.assertEqual(self.event(*self.host.add()), {"handled": True, "message": "No problems found"})
        self.assertEqual((self.shown(), self.act("list")["counts"]["checked"]), ([], 1))
        self.assertEqual(self.host.written, [])

    def test_each_problem_is_shown_with_its_fixes(self):
        for number, (raw, message, fixes) in enumerate(
            (
                (srt("es"), "The text is Spanish", ["replace"]),
                (BROKEN, "Broken characters", ["replace"]),
                (srt(minutes=50), "Ends at 0:49:35 of 1:41:40", ["replace"]),
                (srt(minutes=110), "Runs to 1:49:35, but the video ends at 1:41:40", ["replace"]),
            ),
            start=1,
        ):
            with self.subTest(message=message):
                self.assertEqual(self.event(*self.host.add(number, raw))["message"], message)
                row = self.shown()[0]
                self.assertEqual((row["title"], row["problems"], row["fixes"]), (f"Film {number} (2020)", [message], fixes))
        self.assertEqual(self.host.checked, 0)

    def test_timing(self):
        self.host.engines = dict(LATE)
        self.event(*self.host.add())
        row = self.shown()[0]
        self.assertEqual((row["status"], row["problems"], row["fixes"]), ("bad", ["4.0 s late"], ["resync", "replace"]))
        self.host.engines = {"ffsubsync": -4.0, "autosubsync": 9.0}
        self.event(*self.host.add(2))
        row = next(row for row in self.shown() if row["title"].startswith("Film 2"))
        self.assertEqual((row["status"], row["problems"], row["fixes"]), ("unsure", ["Could not confirm the timing"], ["resync"]))

    def test_an_older_host_only_misses_the_timing(self):
        self.host.tools = ["sync", "mods", "extract"]
        target, ref = self.host.add(raw=srt("es"))
        self.host.items[("movie", 1, None)]["duration_seconds"] = None
        self.assertEqual(self.event(target, ref)["message"], "The text is Spanish")
        listed = self.act("list")
        self.assertEqual((listed["can_time"], self.host.checked), (False, 0))
        self.assertIn("newer Bazarr+", self.plugin.test({}, {}, self.ctx)["message"])

    def test_without_the_video_length_another_subtitle_is_the_measure(self):
        target, ref = self.host.add(raw=srt(minutes=50), duration_seconds=None)
        self.assertEqual(self.event(target, ref)["message"], "No problems found")
        self.host.add(language="en")
        self.assertEqual(self.event(target, ref)["message"], "Ends at 0:49:35, another subtitle runs to 1:39:35")

    def test_forced_subtitles_are_only_read_for_broken_characters(self):
        self.host.engines = dict(LATE)
        self.assertEqual(self.event(*self.host.add(raw=srt("es", minutes=10), forced=True))["message"], "No problems found")
        self.assertEqual(self.host.checked, 0)

    def test_episodes_are_named_like_episodes(self):
        self.event(*self.host.add(raw=BROKEN, media_type="episode", title="Series - Pilot", series_title="Series", season_number=2, episode_number=5))
        self.assertEqual(self.shown()[0]["title"], "Series 2x05 Pilot")

    def test_the_same_video_in_two_instances_is_kept_apart(self):
        self.event(*self.host.add(raw=BROKEN, instance=1))
        self.event(*self.host.add(instance=2))
        self.assertEqual([row["target"]["arr_instance_id"] for row in self.shown()], [1])

    def test_without_the_language_detector_the_rest_still_works(self):
        self.model = None
        self.assertEqual(self.event(*self.host.add(raw=srt("es")))["message"], "No problems found")
        self.assertEqual(self.event(*self.host.add(2, BROKEN))["message"], "Broken characters")
        self.assertFalse(self.act("list")["can_read_language"])

    def test_the_page_learns_that_the_language_detector_works_again(self):
        model, self.model = self.model, None
        self.event(*self.host.add())
        self.model = model
        self.event(*self.host.add(2))
        self.assertTrue(self.act("list")["can_read_language"])

    def test_a_file_that_is_gone(self):
        target, ref = self.host.add(raw=BROKEN)
        self.event(target, ref)
        self.host.files.clear()
        self.assertEqual(self.click("check", self.shown()[0]), "The subtitle is gone")
        self.assertEqual(self.shown(), [])

    def test_a_film_that_is_gone(self):
        self.event(*self.host.add(raw=BROKEN))
        row = self.shown()[0]
        self.host.items.clear()
        for action in ("check", "replace"):
            self.assertEqual(self.click(action, row), "The subtitle is gone")
        self.assertEqual(self.shown(), [])

    def test_the_page_can_follow_every_fix_it_started(self):
        self.host.jobs = {n: {"status": "pending"} for n in range(1, 60)}
        self.host.jobs[59]["status"] = "failed"
        jobs = self.act("list", jobs=list(self.host.jobs))["jobs"]
        self.assertEqual((len(jobs), jobs["58"], jobs["59"]), (59, "pending", "failed"))

    def test_a_timing_failure_is_tried_again_later(self):
        self.host.failing["sync_check"] = PluginError("timeout", "too slow")
        self.assertEqual(self.event(*self.host.add())["message"], "No problems found")
        self.assertEqual(self.act("list")["counts"]["timing_open"], 1)
        self.host.failing.clear()
        self.assertEqual(self.library()["timed"], 1)
        self.assertEqual(self.act("list")["counts"]["timing_open"], 0)


class FixTests(Case):
    def test_resync_keeps_a_result_that_is_in_time(self):
        self.host.engines, self.host.after_sync = dict(LATE), srt(line="now in time")
        self.event(*self.host.add())
        self.assertEqual(self.click("resync", self.shown()[0]), "Resynced")
        self.assertEqual(self.host.written, [("Resynced by Subtitle Check", self.host.after_sync)])
        self.assertEqual(self.shown(), [])

    def test_resync_leaves_the_file_when_it_does_not_help(self):
        self.host.engines = dict(LATE)
        self.event(*self.host.add())
        self.assertEqual(self.click("resync", self.shown()[0]), "Resync changed nothing")
        self.host.after_sync = srt(line="still late")
        original = self.host._subtitles_run_tool

        def still_late(params):
            keep, self.host.after_sync = self.host.after_sync, self.host.after_sync if params["tool"] == "sync" else None
            try:
                return original(params)
            finally:
                self.host.after_sync = keep

        self.host._subtitles_run_tool = still_late
        message = self.click("resync", self.shown()[0])
        self.assertEqual(message, "Resync did not bring it in time, so the file was left alone")
        self.assertEqual((self.host.written, self.shown()[0]["note"]), ([], message))

    def test_replace_skips_the_provider_of_the_bad_file(self):
        self.event(*self.host.add(raw=srt("es")), provider="one")
        self.host.found = [("one", srt(line="from one"), "srt"), ("two", srt(line="from two"), "srt")]
        self.assertEqual(self.click("replace", self.shown()[0]), "Replaced")
        self.assertEqual(self.host.searched, [["two", "three", "four"]])
        self.assertEqual(self.host.written, [("Replaced by Subtitle Check, from two", srt(line="from two"))])
        self.assertEqual(self.shown(), [])

    def test_replace_never_takes_the_same_a_bad_or_a_differently_formatted_file(self):
        self.event(*self.host.add(raw=srt("es")), provider="")
        for found, reason, searches in (
            ([], "No other subtitle was found", 1),
            ([("one", srt("es"), "srt")], "Only the same subtitle was found", 2),
            ([("one", BROKEN, "srt"), ("two", srt("en"), "srt")], "The subtitles that were found have problems too", 3),
            ([("one", srt(), "ass")], "Only a subtitle in another format was found", 2),
        ):
            with self.subTest(reason=reason):
                self.host.found, self.host.searched = found, []
                self.assertEqual(self.click("replace", self.shown()[0]), f"{reason}, so the file was left alone")
                self.assertEqual(len(self.host.searched), searches)
        self.assertEqual(self.host.written, [])

    def test_the_same_words_at_other_times_are_another_subtitle(self):
        late = srt().replace(b"00:00:00,000", b"00:00:04,000", 1)
        self.host.engines = dict(LATE)
        self.event(*self.host.add(raw=late), provider="one")
        self.host.engines, self.host.found = dict(IN_TIME), [("two", srt(), "srt")]
        self.assertEqual(self.click("replace", self.shown()[0]), "Replaced")
        self.assertEqual((self.host.written[0][1], self.shown()), (srt(), []))

    def test_a_bad_find_leads_to_the_next_provider(self):
        self.event(*self.host.add(raw=srt("es")), provider="")
        self.host.found = [("one", BROKEN, "srt"), ("two", srt(line="good"), "srt")]
        self.assertEqual(self.click("replace", self.shown()[0]), "Replaced")

    def test_a_replacement_goes_through_the_ad_removal_plugin_first(self):
        good, advert = srt(line="good"), b"999\n01:41:00,000 --> 01:41:05,000\nAdvert\n\n"
        without = {"content_b64": base64.b64encode(good).decode()}
        for name, plugins, cleaned, expected in (
            ("removed", ["subtitle.ad_removal.v1"], lambda raw: without if raw == good + advert else {}, good),
            ("no such plugin", ["something.else.v1"], None, good + advert),
            ("switched off", ["subtitle.ad_removal.v1"], PluginError("declined", "Switched off."), good + advert),
            ("empty answer", ["subtitle.ad_removal.v1"], lambda raw: {}, good + advert),
        ):
            with self.subTest(name):
                self.event(*self.host.add(raw=srt("es")), provider="")
                self.host.plugins, self.host.cleaned = [{"id": "ads", "provides": plugins}], cleaned
                self.host.found, self.host.written = [("one", good + advert, "srt")], []
                self.assertEqual(self.click("replace", self.shown()[0]), "Replaced")
                self.assertEqual(self.host.written[0][1], expected)

    def test_a_file_that_changed_since_the_check_is_checked_again_instead(self):
        target, ref = self.host.add(raw=srt("es"))
        self.event(target, ref)
        row = self.shown()[0]
        self.host.found = [("two", srt(line="good"), "srt")]
        self.host.add(raw=srt(line="fixed by hand"))
        self.assertEqual(self.click("replace", row), "The file had changed, so it was checked again")
        self.assertEqual((self.host.written, self.shown()), ([], []))

    def test_a_file_that_changes_during_the_fix_is_not_overwritten(self):
        self.event(*self.host.add(raw=srt("es")))
        self.host.found = [("two", srt(line="good"), "srt")]
        self.host.before_write = lambda where: self.host.put(*where, srt(line="edited meanwhile"))
        self.assertEqual(self.click("replace", self.shown()[0]), "The file changed meanwhile")
        self.assertEqual((self.host.written, self.shown()), ([], []))

    def test_of_two_fixes_at_once_one_is_saved(self):
        self.event(*self.host.add(raw=srt("es")))
        row = self.shown()[0]
        self.host.found = [("two", srt(line="good"), "srt")]
        original, messages = self.host._subtitles_search, []

        def search(params):
            # The second click runs from start to end while the first is still searching.
            self.host._subtitles_search = original
            messages.append(self.click("replace", row))
            return original(params)

        self.host._subtitles_search = search
        messages.append(self.click("replace", row))
        self.assertEqual(messages, ["Replaced", "The file changed meanwhile"])
        self.assertEqual((len(self.host.written), self.shown()), (1, []))

    def test_ignore_lasts_until_the_file_changes(self):
        target, ref = self.host.add(raw=srt("es"))
        self.event(target, ref)
        row = self.shown()[0]
        self.act("ignore", **{name: row[name] for name in ("target", "subtitle_ref", "file_version")})
        self.event(target, ref)
        self.assertEqual((self.shown(), len(self.shown("ignored"))), ([], 1))
        self.host.add(raw=srt("es", line="another bad file"))
        self.event(target, ref)
        self.assertEqual((len(self.shown()), self.shown("ignored")), (1, []))

    def test_an_ignored_file_can_be_brought_back(self):
        self.event(*self.host.add(raw=srt("es")))
        row = {name: self.shown()[0][name] for name in ("target", "subtitle_ref", "file_version")}
        self.act("ignore", **row)
        self.act("unignore", **row)
        self.assertEqual(len(self.shown()), 1)


class AutomaticTests(Case):
    def test_it_is_off_by_default(self):
        self.host.found = [("two", srt(line="good"), "srt")]
        self.event(*self.host.add(raw=srt("es")))
        self.assertEqual((self.host.searched, self.host.written), ([], []))

    def test_a_certain_problem_is_fixed(self):
        self.host.found = [("two", srt(line="good"), "srt")]
        self.assertEqual(self.event(*self.host.add(raw=srt("es")), auto_fix=True)["message"], "Replaced")
        self.host.engines, self.host.after_sync = dict(LATE), srt(line="now in time")
        self.assertEqual(self.event(*self.host.add(2), auto_fix=True)["message"], "Resynced")

    def test_what_is_not_certain_is_only_reported(self):
        self.host.found, self.host.after_sync = [("two", srt(line="good"), "srt")], srt(line="synced")
        accents = srt(line="\u00f5rs\u00e9g \u00e9s t\u00fbz")
        self.assertIn("Wrong accents", self.event(*self.host.add(raw=accents), auto_fix=True)["message"])
        self.event(*self.host.add(2, srt(minutes=110)), auto_fix=True)
        self.host.engines = {"ffsubsync": -4.0, "autosubsync": 9.0}
        self.event(*self.host.add(3), auto_fix=True)
        self.assertEqual((len(self.shown()), self.host.searched, self.host.written), (3, [], []))

    def test_each_file_gets_one_attempt(self):
        target, ref = self.host.add(raw=srt("es"))
        self.event(target, ref, auto_fix=True)
        searches = len(self.host.searched)
        self.event(target, ref, auto_fix=True)
        self.library(auto_fix=True)
        self.assertEqual((searches, len(self.host.searched)), (1, 1))

    def test_a_replacement_with_a_problem_of_its_own_is_not_replaced_again(self):
        self.host.found = [("two", srt(line="good text"), "srt")]
        self.host.engines = dict(LATE)
        target, ref = self.host.add(raw=srt("es"))
        self.assertEqual(self.event(target, ref, auto_fix=True)["message"], "Replaced")
        self.event(target, ref, auto_fix=True)
        self.assertEqual((len(self.host.written), self.shown()[0]["problems"]), (1, ["4.0 s late"]))

    def test_a_file_that_changes_before_or_during_the_fix_keeps_its_attempt(self):
        for moment in ("before", "during"):
            with self.subTest(moment=moment):
                self.setUp()
                target, ref = self.host.add(raw=srt("es"))
                self.library()
                other = srt("es", line="another wrong one")
                self.host.found = [("two", srt(line="good"), "srt")]
                read, where = self.host._subtitles_read, (("movie", 1, None), ("hu", False, False))

                def change(*_args):
                    self.host.before_write, self.host._subtitles_read = None, read
                    self.host.put(*where, other)

                if moment == "before":
                    self.host._subtitles_read = lambda params: (change(), read(params))[1]
                    self.plugin._fix_automatically(self.ctx, self.plugin._settings({}), plugin_module.Key.of(target, ref))
                else:
                    self.host.before_write = change
                    self.library(auto_fix=True)
                self.assertEqual((self.host.written, len(self.shown())), ([], 1))
                self.assertEqual(self.library(auto_fix=True)["fixed"], 1)
                self.assertEqual((len(self.host.written), self.shown()), (1, []))

    def test_an_ignored_file_is_left_alone(self):
        target, ref = self.host.add(raw=srt("es"))
        self.event(target, ref)
        row = self.shown()[0]
        self.act("ignore", **{name: row[name] for name in ("target", "subtitle_ref", "file_version")})
        self.event(target, ref, auto_fix=True)
        self.assertEqual(self.host.searched, [])


class LibraryTests(Case):
    def test_new_and_changed_files_are_read_and_timed_once(self):
        for number in range(1, 6):
            self.host.add(number)
        self.host.add(6, BROKEN)
        first = self.library()
        self.assertEqual((first["read"], first["timed"], len(self.shown())), (6, 5, 1))
        second = self.library()
        self.assertEqual((second["read"], second["timed"]), (0, 0))
        self.host.add(3, srt("es"))
        self.assertEqual(self.library()["read"], 1)
        self.assertEqual(len(self.shown()), 2)

    def test_problems_found_before_automatic_fixing_was_on_are_fixed(self):
        self.host.add(1, srt("es"))
        self.host.add(2, BROKEN)
        self.host.add(3, srt("es"))
        self.host.engines, self.host.after_sync = dict(LATE), srt(line="now in time")
        self.host.add(4)
        self.library()
        ignored = next(row for row in self.shown() if row["target"]["id"] == 3)
        self.act("ignore", **{name: ignored[name] for name in ("target", "subtitle_ref", "file_version")})
        self.assertEqual(self.host.written, [])
        self.host.engines, self.host.found = dict(IN_TIME), [("two", srt(line="good"), "srt")]
        run = self.library(auto_fix=True)
        self.assertEqual((run["read"], run["timed"], run["fixed"]), (0, 0, 3))
        self.assertEqual(sorted(note.split(",")[0] for note, _raw in self.host.written), [
            "Replaced by Subtitle Check", "Replaced by Subtitle Check", "Resynced by Subtitle Check",
        ])  # fmt: skip
        self.assertEqual((self.shown(), self.library(auto_fix=True)["fixed"]), ([], 0))

    def test_another_limit_is_applied_to_files_that_were_timed_before(self):
        self.host.engines = dict(LATE)
        self.host.add(1)
        self.host.add(2, BROKEN)
        self.assertEqual((self.library()["timed"], len(self.shown())), (1, 2))
        self.assertEqual((self.library(timing_limit=10)["timed"], len(self.shown())), (1, 1))
        self.assertEqual(self.library(timing_limit=10)["timed"], 0)
        self.assertEqual((self.library(timing_limit=2)["timed"], len(self.shown())), (1, 2))

    def test_files_that_cannot_be_timed_do_not_hold_up_the_others(self):
        for number in range(1, 5):
            self.host.add(number, srt(line=f"film {number}"))
        self.library(nightly_timing=0)
        tried = []
        run_tool, read = self.host._subtitles_run_tool, self.host._subtitles_read

        def unreadable(params):
            if params["target"]["id"] == 1:
                tried.append(1)
                raise PluginError("internal", "The file cannot be read.")
            return read(params)

        def measure(params):
            tried.append(params["target"]["id"])
            if params["target"]["id"] == 2:
                raise PluginError("timeout", "too slow")
            return run_tool(params)

        self.host._subtitles_read, self.host._subtitles_run_tool = unreadable, measure
        for _ in range(4):
            self.library(nightly_timing=1)
        self.assertEqual(set(tried), {1, 2, 3, 4})
        self.assertEqual(self.act("list")["counts"]["timing_open"], 2)

    def test_long_libraries_are_read_page_by_page(self):
        for number in range(1, plugin_module.LIST_SIZE + 6):
            self.host.add(number, srt(minutes=1), duration_seconds=65.0)
        self.assertEqual(self.library(check_timing=False)["read"], plugin_module.LIST_SIZE + 5)

    def test_the_timing_limit_per_run(self):
        for number in range(1, 6):
            self.host.add(number)
        self.assertEqual([self.library(nightly_timing=2)["timed"] for _ in range(4)], [2, 2, 1, 0])

    def test_a_run_that_is_out_of_time_is_continued(self):
        for number in range(1, 6):
            self.host.add(number)
        reads = []
        original = self.host._subtitles_read

        def read(params):
            reads.append(1)
            if len(reads) == 2:
                self.ctx.remaining_deadline = 10.0
            return original(params)

        self.host._subtitles_read = read
        first = self.library()
        self.assertEqual((first["complete"], first["read"], first["timed"]), (False, 2, 0))
        self.ctx.remaining_deadline = None
        second = self.library()
        self.assertEqual((second["complete"], second["read"], second["timed"]), (True, 3, 5))

    def test_files_that_are_gone_are_forgotten_but_not_after_a_failed_listing(self):
        self.host.add(1, BROKEN)
        self.host.add(2, BROKEN)
        self.library()
        del self.host.items[("movie", 2, None)]
        self.host.failing["list_items"] = PluginError("internal", "database is busy")
        self.assertFalse(self.library()["complete"])
        self.assertEqual(len(self.shown()), 2)
        self.host.failing.clear()
        self.library()
        self.assertEqual(len(self.shown()), 1)

    def test_one_unreadable_file_does_not_stop_the_run(self):
        self.host.add(1)
        self.host.add(2, BROKEN)
        original = self.host._subtitles_read

        def read(params):
            if params["target"]["id"] == 1:
                raise PluginError(NOT_FOUND, "Subtitle file is missing.")
            return original(params)

        self.host._subtitles_read = read
        self.library()
        self.assertEqual(len(self.shown()), 1)

    def test_a_cancelled_run_stops(self):
        self.host.add()
        self.ctx.cancelled = True
        with self.assertRaises(PluginError) as stopped:
            self.library()
        self.assertEqual(stopped.exception.code, CANCELLED)

    def test_the_button_starts_one_run_at_a_time(self):
        self.act("check_library")
        self.act("check_library")
        self.assertEqual([job["target_op"] for job in self.host.jobs.values()], ["on_task"])
        self.assertTrue(self.act("list")["library_running"])
        self.host.jobs[1]["status"] = "completed"
        self.assertFalse(self.act("list")["library_running"])


class SettingsTests(Case):
    def test_contributions_follow_the_settings(self):
        found = self.plugin.contributions({})
        self.assertEqual([event["event"] for event in found["events"]], ["subtitle_downloaded", "subtitle_upgraded"])
        self.assertEqual({event["priority"] for event in found["events"]}, {900})
        self.assertEqual(found["tasks"][0]["schedule"], {"type": "manual"})
        found = self.plugin.contributions({"nightly": True, "check_new": False})
        self.assertEqual((found["events"], found["tasks"][0]["schedule"]["type"]), ([], "cron"))

    def test_numbers_are_checked(self):
        self.assertTrue(self.plugin.validate({})["valid"])
        for config in ({"timing_limit": 0}, {"timing_limit": "1"}, {"nightly_timing": -1}, {"nightly_timing": True}):
            with self.subTest(config=config):
                self.assertFalse(self.plugin.validate(config)["valid"])

    def test_the_page_lists_in_pages(self):
        for number in range(1, plugin_module.PAGE_SIZE + 4):
            self.host.add(number, BROKEN)
        self.library(check_timing=False)
        first, second = self.act("list"), self.act("list", offset=plugin_module.PAGE_SIZE)
        self.assertEqual((len(first["items"]), first["more"], len(second["items"]), second["more"]), (50, True, 3, False))

    def test_unknown_requests_are_refused(self):
        for call in (
            lambda: self.act("format_disk", target={"media_type": "movie", "id": 1}, subtitle_ref={"language": "hu"}),
            lambda: self.act("ignore"),
            lambda: self.plugin.run({"action_id": "check"}, self.ctx),
            lambda: self.plugin.on_task("other", {}, {}, self.ctx),
        ):
            with self.assertRaises(PluginError):
                call()


if __name__ == "__main__":
    unittest.main()
