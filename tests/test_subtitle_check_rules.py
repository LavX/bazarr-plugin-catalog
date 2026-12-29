"""Tests for the rules of plugins/subtitle_check: what is reported, and above all what is not."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "subtitle_check"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", PLUGIN / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


text = _load("sc_text")
timing = _load("sc_timing")

HUNGARIAN = [
    "Hová tűnt a hosszú, fehér kabátom?",
    "Az őrség már régóta figyeli a házat.",
    "Nem tudom, mikor jön vissza a főnök.",
    "Gyere be, és ülj le ide mellém!",
]
RUSSIAN = ["Куда ты положил мои ключи?", "Мы должны уйти до рассвета.", "Он ничего не сказал об этом."]
MINUTE = 60_000


def _stamp(ms):
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def srt(lines, count=60, step=5000, length=2000):
    return "".join(
        f"{n + 1}\n{_stamp(n * step)} --> {_stamp(n * step + length)}\n{lines[n % len(lines)]}\n\n" for n in range(count)
    )


def read(content, language="hu", fmt="srt"):
    return text.read(content if isinstance(content, bytes) else content.encode(), fmt, language)


class ReadingTests(unittest.TestCase):
    def test_numbers_styles_and_empty_lines_are_not_text(self):
        subtitle = read("1\n00:00:01,000 --> 00:00:02,500\n<i>Szia!</i>\n\n2\n00:00:03,000 --> 00:00:04,000\n{\\an8}7\n")
        self.assertEqual([(cue.start, cue.end, cue.text) for cue in subtitle.cues], [(1000, 2500, "Szia!"), (3000, 4000, "7")])

    def test_webvtt_without_hours(self):
        subtitle = read("WEBVTT\n\n01:02.500 --> 01:04.000 align:start\nSzia!\n", fmt="vtt")
        self.assertEqual([(cue.start, cue.text) for cue in subtitle.cues], [(62_500, "Szia!")])

    def test_ass_dialogue_without_drawings_and_comments(self):
        subtitle = read(
            "[Script Info]\nTitle: x\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
            "Comment: 0,0:00:01.00,0:00:02.00,Default,rejtett\n"
            "Dialogue: 0,0:00:01.00,0:00:02.50,Default,{\\i1}Szia,\\Nte is!\n"
            "Dialogue: 0,0:00:01.00,0:00:02.50,Default,{\\p1}m 0 0 l 100 0\n",
            fmt="ass",
        )
        self.assertEqual([(cue.start, cue.end, cue.text) for cue in subtitle.cues], [(1000, 2500, "Szia,\nte is!")])

    def test_one_stray_cue_at_the_end_does_not_move_the_end(self):
        subtitle = read(srt(HUNGARIAN) + "99\n09:59:00,000 --> 09:59:01,000\nwww\n")
        self.assertEqual(subtitle.ends, 59 * 5000 + 2000)

    def test_hostile_input_is_quick(self):
        for raw in (b"<" * 300_000, b"{" * 300_000, b"1:" * 200_000, "\u00c0".encode() * 200_000, b"\x00" * 300_000):
            subtitle = read(b"1\n00:00:01,000 --> 00:00:02,000\n" + raw)
            text.check_characters(subtitle, "hu")


class CharacterTests(unittest.TestCase):
    def assertFinding(self, outcome, check):
        self.assertIsInstance(outcome, text.Finding)
        self.assertEqual(outcome.check, check)

    def test_good_files_in_every_usual_encoding(self):
        for language, lines, encodings in (
            ("hu", HUNGARIAN, ("utf-8", "utf-8-sig", "utf-16", "cp1250")),
            ("ru", RUSSIAN, ("utf-8", "utf-16", "cp1251")),
            ("es", ["\u00bfQu\u00e9 pas\u00f3, se\u00f1or?", "\u00a1No, ma\u00f1ana!"], ("utf-8", "cp1252")),
        ):
            for encoding in encodings:
                with self.subTest(language=language, encoding=encoding):
                    self.assertIsNone(text.check_characters(read(srt(lines).encode(encoding), language), language))

    def test_text_read_with_the_wrong_encoding(self):
        for language, lines, right, wrong in (
            ("hu", HUNGARIAN, "utf-8", "cp1250"),
            ("hu", HUNGARIAN, "utf-8", "latin-1"),
            ("ru", RUSSIAN, "utf-8", "latin-1"),
            ("ru", RUSSIAN, "cp1251", "latin-1"),
        ):
            with self.subTest(right=right, wrong=wrong):
                broken = srt(lines).encode(right).decode(wrong, "replace")
                self.assertFinding(text.check_characters(read(broken, language), language), text.CHARACTERS)

    def test_letters_lost_to_question_marks(self):
        broken = srt([line.replace("\u0151", "?").replace("\u0171", "?").replace("\u00e9", "?") for line in HUNGARIAN])
        self.assertFinding(text.check_characters(read(broken), "hu"), text.CHARACTERS)

    def test_a_question_mark_without_a_space_here_and_there_is_fine(self):
        self.assertIsNone(text.check_characters(read(srt(HUNGARIAN) + srt(["Mi?Nem!"], count=2)), "hu"))

    def test_hungarian_with_western_accents(self):
        broken = srt(HUNGARIAN).replace("\u0151", "\u00f5").replace("\u0171", "\u00fb")
        self.assertFinding(text.check_characters(read(broken), "hu"), text.ACCENTS)
        self.assertIsNone(text.check_characters(read(srt(["N\u00e3o, s\u00f5es e m\u00fbsica."]), "pt"), "pt"))

    def test_a_file_without_lines(self):
        for raw in (b"", b"<html>404 Not Found</html>", b"1\n00:00:01,000 --> 00:00:02,000\n\n"):
            self.assertFinding(text.check_characters(read(raw), "hu"), text.CHARACTERS)


class StructureTests(unittest.TestCase):
    def test_a_good_file(self):
        self.assertIsNone(text.check_structure(read(srt(HUNGARIAN))))

    def test_lines_that_end_before_they_start(self):
        cues = tuple(text.Cue(n * 1000 + 500, n * 1000, "x") for n in range(10))
        self.assertEqual(text.check_structure(text.Subtitle(cues)).check, text.STRUCTURE)

    def test_order_counts_except_in_styled_files(self):
        cues = tuple(text.Cue(start, start + 500, "x") for n in range(30) for start in (n * 1000, 90_000 - n * 1000))
        self.assertEqual(text.check_structure(text.Subtitle(cues)).check, text.STRUCTURE)
        self.assertIsNone(text.check_structure(text.Subtitle(cues, styled=True)))


class LengthTests(unittest.TestCase):
    def _ends_at(self, minutes):
        return text.Subtitle(tuple(text.Cue(n * MINUTE, (n + 1) * MINUTE, "x") for n in range(minutes)))

    def test_against_the_video(self):
        for ends, video, reported in ((110, 118, False), (84, 118, False), (51, 118, True), (118, 90, True), (91, 90, False)):
            with self.subTest(ends=ends, video=video):
                outcome = text.check_length(self._ends_at(ends), video * MINUTE)
                self.assertEqual(isinstance(outcome, text.Finding), reported)
        self.assertEqual(text.check_length(self._ends_at(51), 118 * MINUTE).message, "Ends at 0:51:00 of 1:58:00")

    def test_another_subtitle_that_ends_as_early_clears_it(self):
        self.assertIsNone(text.check_length(self._ends_at(51), 118 * MINUTE, [52 * MINUTE]))
        self.assertIsInstance(text.check_length(self._ends_at(51), 118 * MINUTE, [110 * MINUTE]), text.Finding)

    def test_without_the_length_of_the_video(self):
        self.assertIs(text.check_length(self._ends_at(51), None), text.SKIPPED)
        self.assertIsNone(text.check_length(self._ends_at(51), None, [55 * MINUTE]))
        self.assertIsInstance(text.check_length(self._ends_at(51), None, [110 * MINUTE]), text.Finding)


class LanguageTests(unittest.TestCase):
    KNOWN = ("hu", "en", "es", "sr", "hr", "pt", "no", "da")

    def _check(self, lines, language, count=60):
        """The stand-in detector goes by the first word of the first full line: ``en ...`` is English."""

        def classify(sample):
            words = [line.split()[0] for line in sample.split("\n") if len(line.split()) > 1 and line.split()[0] in self.KNOWN]
            return max(sorted(set(words)), key=words.count) if words else "en"

        return text.check_language(read(srt(lines, count=count), language), language, classify, self.KNOWN, str.upper)

    def test_another_language_is_reported(self):
        outcome = self._check(["es una frase bastante larga"], "hu")
        self.assertEqual((outcome.check, outcome.message), (text.LANGUAGE, "The text is ES"))

    def test_the_right_language_its_relatives_and_variants_are_not(self):
        for spoken, label in (("hu", "hu"), ("sr", "hr"), ("no", "da"), ("pt", "pb"), ("es", "ea"), ("pt", "pt-BR")):
            with self.subTest(spoken=spoken, label=label):
                self.assertIsNone(self._check([f"{spoken} words that make a line"], label))

    def test_a_bilingual_file_is_not_wrong(self):
        self.assertIsNone(self._check(["en a full line of words\nes una frase bastante larga"], "es"))

    def test_much_foreign_dialogue_is_not_wrong(self):
        self.assertIsNone(self._check(["hu words that make a line"] * 4 + ["es una frase bastante larga"] * 6, "hu"))

    def test_too_little_text_or_an_unknown_language_is_skipped(self):
        self.assertIs(self._check(["es una frase bastante larga"], "hu", count=5), text.SKIPPED)
        self.assertIs(self._check(["es una frase bastante larga"], "tlh"), text.SKIPPED)


def _found(offset, speed=1.0, spread=None):
    return {"status": "success", "offset_seconds": offset, "framerate_scale_factor": speed, "p90_offset_seconds": spread}


DECLINED = {"status": "failed", "reason": "engine_declined", "offset_seconds": None}
MISSING = {"status": "skipped", "reason": "missing_engine", "offset_seconds": None}


class TimingTests(unittest.TestCase):
    """The first five cases are what the real engines measured on a real film."""

    def _judge(self, **answers):
        self.asked = []

        def measure(engine):
            self.asked.append(engine)
            return answers.get(engine, MISSING)

        return timing.judge(measure, 1.0)

    def test_a_good_subtitle_needs_one_engine(self):
        verdict = self._judge(ffsubsync=_found(0.06), autosubsync=_found(0.15), alass=_found(1.919, spread=210.54))
        self.assertEqual((verdict.verdict, self.asked), (timing.IN_TIME, ["ffsubsync"]))

    def test_four_seconds_late(self):
        verdict = self._judge(ffsubsync=_found(-3.94), autosubsync=_found(-3.85, 1.001001), alass=_found(-2.081, spread=206.54))
        self.assertEqual((verdict.verdict, verdict.message), (timing.SHIFTED, "3.9 s late"))
        self.assertEqual(self.asked, ["ffsubsync", "autosubsync"])

    def test_another_frame_rate(self):
        verdict = self._judge(ffsubsync=_found(-173.92), autosubsync=_found(0.15, 1.0427))
        self.assertEqual((verdict.verdict, verdict.message), (timing.SPEED, "Drifts, runs 4.3% too fast"))

    def test_engines_that_disagree_or_decline(self):
        for answers in (
            {"ffsubsync": _found(89.36), "autosubsync": DECLINED, "alass": _found(-88.081, spread=147.92)},
            {"ffsubsync": _found(-218.4), "autosubsync": DECLINED},
            {"ffsubsync": _found(-4.0), "autosubsync": _found(-6.0)},
            {"ffsubsync": _found(-4.0)},
            {"ffsubsync": _found(-4.0, 1.04), "autosubsync": _found(-4.0)},
        ):
            with self.subTest(answers=answers):
                self.assertEqual(self._judge(**answers).verdict, timing.UNSURE)

    def test_the_second_engine_can_clear_a_subtitle(self):
        self.assertEqual(self._judge(ffsubsync=_found(40.0), autosubsync=_found(0.2)).verdict, timing.IN_TIME)

    def test_alass_stands_in_and_counts_only_when_it_moved_everything_alike(self):
        even = self._judge(ffsubsync=_found(3.0), alass=_found(3.2, spread=3.3))
        self.assertEqual((even.verdict, even.message), (timing.SHIFTED, "3.1 s early"))
        self.assertEqual(self._judge(ffsubsync=_found(3.0), alass=_found(3.2, spread=90.0)).verdict, timing.UNSURE)
        self.assertEqual(self._judge(alass=_found(0.1, spread=90.0)).verdict, timing.UNSURE)

    def test_no_engine_or_an_older_host(self):
        self.assertEqual(self._judge().verdict, timing.UNAVAILABLE)
        self.assertEqual(timing.judge(lambda engine: None, 1.0).verdict, timing.UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
