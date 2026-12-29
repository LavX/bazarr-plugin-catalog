"""Tests for the text engine of plugins/ad_removal: what goes, what stays, and that nothing else changes."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "plugins" / "ad_removal" / "ad_engine.py"


def _load_engine():
    spec = importlib.util.spec_from_file_location("ad_engine_under_test", ENGINE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


engine = _load_engine()


def _stamp(seconds: int, sep: str = ",") -> str:
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}{sep}000"


def srt(cues, newline="\n"):
    """Build an SRT from (start_seconds, text) pairs, each cue two seconds long."""
    blocks = [
        f"{number}\n{_stamp(start)} --> {_stamp(start + 2)}\n{text}\n"
        for number, (start, text) in enumerate(cues, 1)
    ]
    return "\n".join(blocks).replace("\n", newline)


def film(*extra, length=200):
    """A film of plain dialogue, one cue every 30 seconds, with extra cues put in by time."""
    cues = [(10 + 30 * n, f"Line number {n}.") for n in range(length)]
    return srt(sorted([*cues, *extra]))


def clean(text, fmt="srt", **rules):
    return engine.clean(text, fmt, engine.Rules(**rules))


MIDDLE = 3001


class KnownAdvertTests(unittest.TestCase):
    ADVERTS = (
        "Advertise your product or brand here\ncontact www.OpenSubtitles.org today",
        "Support us and become VIP member\nto remove all ads from www.OpenSubtitles.org",
        "Please rate this subtitle at www.osdb.link/abc12\nHelp other users to choose the best subtitles",
        "-== [ www.OpenSubtitles.org ] ==-",
        "<font color=\"#ffff00\">Subtitles downloaded from www.OpenSubtitles.org</font>",
        "Downloaded from\nYTS.MX",
        "Official YIFY movies site:\nYTS.MX",
        "Do you want subtitles for any video?\n-=[ ai.OpenSubtitles.com ]=-",
        "Watch any video online with Open-SUBTITLES\nFree Browser extension: osdb.link/ext",
        "Play at 1XBET, the best betting site",
        "Use the free code JOINNOW at\nwww.playships.eu",
    )

    def test_known_adverts_go_anywhere_in_the_film(self):
        plain = film()
        for advert in self.ADVERTS:
            with self.subTest(advert=advert):
                result = clean(film((MIDDLE, advert)))
                self.assertEqual(result.text, plain)
                self.assertEqual(len(result.changes), 1)
                self.assertIsNone(result.changes[0].after)
                self.assertIsNone(result.stopped)

    def test_a_subtitle_without_adverts_is_returned_as_it_was(self):
        text = film()
        result = clean(text)
        self.assertEqual(result.text, text)
        self.assertEqual(result.changes, [])
        self.assertEqual(result.total_cues, 200)


class DialogueStaysTests(unittest.TestCase):
    def test_dialogue_that_resembles_an_advert_stays(self):
        for line in (
            "Go to www.example.com and look it up.",
            "Did you become a VIP member?",
            "I downloaded it from the server.",
            "Please rate your stay with us.",
            "He was translated by the machine.",
            "We should bet on the other horse.",
            "Subscene of the crime.",
        ):
            with self.subTest(line=line):
                text = film((MIDDLE, line))
                self.assertEqual(clean(text, remove_credits=True).text, text)

    def test_a_missing_space_after_a_full_stop_is_not_an_address(self):
        for line in ("Come on.Tv is broken.", "Stop it.No way.", "He left.Com on, move."):
            with self.subTest(line=line):
                text = film((1, line))
                self.assertEqual(clean(text).text, text)


class AddressTests(unittest.TestCase):
    def test_an_ordinary_address_stays_wherever_it_stands(self):
        for line in (
            "If you need help, visit\nWWW.SOME-HELPLINE.EXAMPLE",
            "Call 555 or go to www.somehelpline.org.",
            "- Of course.\n- Myrivalisawful.com.",
            "He runs Myrivalisawful.com.\nJust got in from Seoul.",
            "https://www.example.com/more",
        ):
            for start in (1, MIDDLE, 5999):
                with self.subTest(line=line, start=start):
                    text = film((start, line))
                    self.assertEqual(clean(text).text, text)
                    self.assertEqual(clean(text, remove_credits=True).text, text)

    def test_an_address_named_after_subtitles_goes_anywhere(self):
        for advert in (
            "www.subtitulamos.tv",
            ".: www.MisSubtitulos.es :.",
            "www.nagyonjofeliratok.hu",
            "https://legendas-gratis.example.com/film",
            "Visit www . fansubs-forever . net",
        ):
            for start in (1, MIDDLE, 5999):
                with self.subTest(advert=advert, start=start):
                    self.assertEqual(clean(film((start, advert))).text, film())

    def test_a_word_about_subtitles_before_a_missing_space_is_not_an_address(self):
        for line in ("Lee los subtitulos.Es lo que hay.", "I read the subs.Come on."):
            with self.subTest(line=line):
                text = film((1, line))
                self.assertEqual(clean(text).text, text)


class WholeCueTests(unittest.TestCase):
    def test_a_translated_advert_goes_with_all_its_lines(self):
        for advert in (
            "Anuncie su producto o marca aquí\npóngase en contacto con www.OpenSubtitles.org hoy",
            "Apóyanos y conviértete en miembro VIP Para\neliminar todos los anuncios www.MY-SUBS.org",
            "Támogasson minket, legyen VIP tag, így megszűnnek\na reklámok www.OpenSubtitles.org",
            "Califique este subtítulo en www.osdb.link/abc12\nAyuda a otros usuarios a elegir los mejores subtítulos",
            "¿Quieres subtítulos para algún vídeo?\n-=[ ai.OpenSubtitles.com ]=-",
            "Utilice el Código gratuito JOINNOW en\nwww.playships.eu",
            "Letöltötte\nYts.mx",
            "Descargado de\nYTS.BZ",
        ):
            with self.subTest(advert=advert):
                self.assertEqual(clean(film((MIDDLE, advert))).text, film())

    def test_dialogue_in_the_same_cue_stays(self):
        for line in ("Hello there.", "- Where to?", "Get out of here!", "Are you coming with us?", "♪ La la la la ♪"):
            with self.subTest(line=line):
                result = clean(film((MIDDLE, f"{line}\nAdvertise here www.OpenSubtitles.org")))
                self.assertEqual(result.text, film((MIDDLE, line)))

    def test_dialogue_without_a_full_stop_stays(self):
        for line in (
            "I love you", "You should join us", "You should join us.", "They support us and\nwe trust them", "Come on",
            "I will never go back there", "It was downloaded from the server.", "We watch films together",
        ):  # fmt: skip
            for address in ("www.OpenSubtitles.org", "YTS.MX", "www.titlovi.com"):
                with self.subTest(line=line, address=address):
                    result = clean(film((MIDDLE, f"{line}\n{address}")))
                    self.assertEqual(result.text, film((MIDDLE, line)))

    def test_a_name_above_the_address_stays(self):
        for name in (">>>someone<<<", "Subtitles by someone", "Sincronización y correcciones por alguien"):
            with self.subTest(name=name):
                result = clean(film((MIDDLE, f"{name}\nwww.OpenSubtitles.org")))
                self.assertEqual(result.text, film((MIDDLE, name)))

    def test_words_that_led_to_the_address_go_with_it(self):
        for advert in ("Traducción y sincronización:\nwww.addic7ed.com", "Descargado de\nwww.titlovi.com"):
            with self.subTest(advert=advert):
                self.assertEqual(clean(film((MIDDLE, advert))).text, film())


class EdgeTests(unittest.TestCase):
    def test_the_ends_are_counted_from_the_first_and_last_cue(self):
        cues = [(600 + 30 * n, f"Line {n}.") for n in range(100)]
        self.assertEqual(clean(srt([(599, "Subtitles by someone"), *cues]), remove_credits=True).text, srt(cues))

    def test_a_removed_advert_does_not_count_as_the_first_or_last_cue(self):
        credit = (6100, "Subtitles by someone")
        text = film(credit, (6400, "www.OpenSubtitles.org"))
        result = clean(text, remove_credits=True)
        self.assertEqual(result.text, film())
        self.assertEqual(clean(result.text, remove_credits=True).changes, [])


class CreditTests(unittest.TestCase):
    CREDITS = (
        "Synced and corrected by honeybunny",
        "Subtitles by explosiveskull",
        "Fordította: Kovács Anna",
        "Traducido por Marta",
        "Sous-titres : Jean",
        "Captioned by Media Access Group at WGBH access.wgbh.org",
    )

    def test_credits_stay_by_default(self):
        for credit in self.CREDITS:
            with self.subTest(credit=credit):
                text = film((1, credit))
                self.assertEqual(clean(text).text, text)

    def test_credits_go_at_the_ends_when_asked(self):
        for credit in self.CREDITS:
            with self.subTest(credit=credit):
                self.assertEqual(clean(film((1, credit)), remove_credits=True).text, film())
                middle = film((MIDDLE, credit))
                self.assertEqual(clean(middle, remove_credits=True).text, middle)

    def test_a_credit_takes_its_other_lines_with_it(self):
        for credit in (
            "Fordította és időzítette:\nValaki és Más",
            "Translated by Someone,\nAnother & Third",
            "Fordította: Valaki\nIdőzítette: Más",
            "Fordította: Valaki\nvalaki@example.com",
            "Fordította: Valaki\nTwitter: @ValakiSub | @masik",
            "Magyar szöveg: Valaki\nfacebook.com/valakisubs",
            "Subtitle sync and corrections by\nsomeone for www.addic7ed.com.",
            "Sincronización y correción en español neutro:\nalguien para subdivx.com.",
            "Corregidos por:\nalguien@TheSubFactory.Net",
            "Captioned by\nSome Access Group\naccess.example.org",
            "A feliratot fordította:\nValaki Más",
            "Přeložil Někdo",
        ):
            with self.subTest(credit=credit):
                text = film((1, credit))
                self.assertEqual(clean(text).text, text)
                self.assertEqual(clean(text, remove_credits=True).text, film())

    def test_everyday_verbs_are_no_credit(self):
        for line in (
            "Átnézte egy ügyvéd is.",
            "Megjavította, aztán elment.",
            "Fordította a kulcsot, de nem nyílt.",
            "Он перевёл деньги вчера.",
            "Přeložil ten dopis včera.",
        ):
            with self.subTest(line=line):
                text = film((1, line))
                self.assertEqual(clean(text, remove_credits=True).text, text)

    def test_what_stands_next_to_a_credit_stays(self):
        for line in ("Sleep now, my son.", "1x02 - The Chestnut"):
            with self.subTest(line=line):
                result = clean(film((1, f"{line}\nFordította: Valaki")), remove_credits=True)
                self.assertEqual(result.text, film((1, line)))

    def test_the_credit_stays_when_the_site_address_next_to_it_goes(self):
        result = clean(film((1, "Synced and corrected by honeybunny\n- www.addic7ed.com -")))
        self.assertEqual(result.text, film((1, "Synced and corrected by honeybunny")))
        self.assertEqual(result.changes[0].after, "Synced and corrected by honeybunny")

    def test_a_credit_that_runs_into_the_address_stays(self):
        result = clean(film((1, "Corrección de Alguien para\nWww.Subadictos.Net...")))
        self.assertEqual(result.text, film((1, "Corrección de Alguien para")))

    def test_a_credit_and_address_on_one_line_stays(self):
        text = film((1, "Synced by honeybunny - www.addic7ed.com"))
        self.assertEqual(clean(text).text, text)

    def test_a_site_crediting_itself_is_an_advert(self):
        for advert in ("Subtitles by www.OpenSubtitles.org", "Subtitles by www . OpenSubtitles . org"):
            with self.subTest(advert=advert):
                self.assertEqual(clean(film((MIDDLE, advert))).text, film())

    def test_a_personal_link_under_a_credit_belongs_to_the_credit(self):
        text = film((1, "Provided by explosiveskull\nhttps://twitter.com/kaboomskull"))
        self.assertEqual(clean(text).text, text)
        self.assertEqual(clean(text, remove_credits=True).text, film())


class LimitTests(unittest.TestCase):
    ADVERT = "www.OpenSubtitles.org"

    def test_ten_are_removed_from_a_short_file_and_eleven_stop_it(self):
        ten = film(*[(MIDDLE + 30 * n, self.ADVERT) for n in range(10)])
        self.assertEqual(clean(ten).text, film())
        eleven = film(*[(MIDDLE + 30 * n, self.ADVERT) for n in range(11)])
        result = clean(eleven)
        self.assertEqual(result.text, eleven)
        self.assertEqual(result.changes, [])
        self.assertIn("11", result.stopped)

    def test_two_percent_applies_to_a_long_file(self):
        adverts = [(MIDDLE + 30 * n, self.ADVERT) for n in range(20)]
        self.assertEqual(clean(film(*adverts, length=1000)).text, film(length=1000))

    def test_a_file_of_adverts_only_is_left_alone(self):
        text = srt([(1, self.ADVERT), (5, "Downloaded from\nYTS.MX")])
        result = clean(text)
        self.assertEqual(result.text, text)
        self.assertIsNotNone(result.stopped)


class OwnRuleTests(unittest.TestCase):
    def test_own_patterns_apply_anywhere(self):
        text = film((MIDDLE, "Brought to you by My Tracker"))
        self.assertEqual(clean(text, patterns=["my tracker"]).text, film())
        self.assertEqual(clean(text, patterns=[r"/^brought to you by .+$/"]).text, film())

    def test_exceptions_win_over_everything(self):
        text = film((MIDDLE, "www.OpenSubtitles.org"))
        self.assertEqual(clean(text, exceptions=["opensubtitles.org"]).text, text)
        self.assertEqual(clean(text, patterns=["opensubtitles"], exceptions=["opensubtitles"]).text, text)

    def test_a_bad_pattern_is_named(self):
        with self.assertRaisesRegex(ValueError, r"/\(unclosed/"):
            engine.Rules(patterns=["/(unclosed/"])
        with self.assertRaises(ValueError):
            engine.Rules(patterns=["ab"])

    def test_a_pattern_that_can_take_forever_is_refused(self):
        for pattern in ("/(a+)+$/", "/(\\w+\\s?)*x/", "/((ab*)){2,}/", "/([a-z]{2,}-?)+/"):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, "take forever"):
                engine.Rules(patterns=[pattern])
        for pattern in (r"/^visit .+/", r"/\(a+\)+/", "/[(a+)]+/", "/(?:foo|bar)+ baz*/", "/(www)?.+/"):
            with self.subTest(pattern=pattern):
                engine.Rules(patterns=[pattern])

    def test_blank_lines_in_the_list_are_ignored(self):
        text = film()
        self.assertEqual(clean(text, patterns=["", "   "]).text, text)


class FormattingTests(unittest.TestCase):
    def test_tags_stay_balanced_when_one_line_goes(self):
        result = clean(film((MIDDLE, "<i>Downloaded from YTS.MX\nHello there.</i>")))
        self.assertEqual(result.text, film((MIDDLE, "<i>Hello there.</i>")))
        result = clean(film((MIDDLE, "<i>Hello there.\nDownloaded from YTS.MX</i>")))
        self.assertEqual(result.text, film((MIDDLE, "<i>Hello there.</i>")))

    def test_the_position_tag_survives(self):
        result = clean(film((MIDDLE, "{\\an8}Downloaded from YTS.MX\nHello there.")))
        self.assertEqual(result.text, film((MIDDLE, "{\\an8}Hello there.")))

    def test_line_endings_and_odd_spacing_stay(self):
        text = srt([(1, "www.OpenSubtitles.org"), (400, "  Hello.  "), (800, "Bye.")], newline="\r\n")
        self.assertEqual(clean(text).text, srt([(400, "  Hello.  "), (800, "Bye.")], newline="\r\n"))

    def test_text_with_a_blank_line_inside_a_cue_stays_whole(self):
        text = film((MIDDLE, "First half.\n\nSecond half."), (1, "www.OpenSubtitles.org"))
        self.assertEqual(clean(text).text, film((MIDDLE, "First half.\n\nSecond half.")))

    def test_a_single_byte_ellipsis_does_not_split_a_line(self):
        text = film((MIDDLE, "Well\x85 maybe."), (1, "www.OpenSubtitles.org"))
        self.assertEqual(clean(text).text, film((MIDDLE, "Well\x85 maybe.")))

    def test_vtt_keeps_its_header_notes_and_cue_names(self):
        head = "WEBVTT\n\nSTYLE\n::cue { color: white }\n\n"
        advert = "intro\n00:01.000 --> 00:03.000 line:0\nwww.OpenSubtitles.org\n\n"
        rest = (
            "NOTE made by hand, see www.OpenSubtitles.org\n\n"
            "first\n00:10:00.000 --> 00:10:02.000 align:start\nHello.\n\n"
            "00:20:00.000 --> 00:20:02.000\nBye.\n"
        )
        self.assertEqual(clean(head + advert + rest, "vtt").text, head + rest)

    def test_ass_keeps_everything_but_the_advert(self):
        head = (
            "[Script Info]\n; Script generated by Aegisub\n; http://www.aegisub.org/\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname\nStyle: Default,Arial\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        comment = "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,www.OpenSubtitles.org\n"
        advert = "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\an8}www.OpenSubtitles.org\n"
        hello = "Dialogue: 0,0:10:00.00,0:10:02.00,Default,,0,0,0,,{\\i1}Hello, you{\\i0}\\NBye\n"
        mixed = "Dialogue: 0,0:20:00.00,0:20:02.00,Default,,0,0,0,,{\\an8}Downloaded from YTS.MX\\NStay, please\n"
        fonts = "\n[Fonts]\nfontname: x.ttf\n"
        result = clean(head + comment + advert + hello + mixed + fonts, "ass")
        kept = "Dialogue: 0,0:20:00.00,0:20:02.00,Default,,0,0,0,,{\\an8}Stay, please\n"
        self.assertEqual(result.text, head + comment + hello + kept + fonts)
        self.assertEqual(result.total_cues, 3)

    def test_an_unreadable_file_has_no_cues(self):
        result = clean("this is not a subtitle www.OpenSubtitles.org")
        self.assertEqual(result.total_cues, 0)
        self.assertEqual(result.changes, [])


if __name__ == "__main__":
    unittest.main()
