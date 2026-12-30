"""The /v1 adapter of the cloudflare_bypass image, against a scripted browser tab and a fake clock."""

import asyncio
import importlib.util
import json
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "images" / "cloudflare_bypass" / "adapter.py"
_spec = importlib.util.spec_from_file_location("cloudflare_bypass_adapter", SOURCE)
adapter = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = adapter  # dataclasses looks its module up by name
_spec.loader.exec_module(adapter)

URL = "https://subs.example/search?q=a"
CHALLENGE = ("Just a moment...", "<html><script>window._cf_chl_opt={}</script></html>")
RESULTS = ("Results", "<html><body>rows</body></html>")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.01)


class FakeTab:
    """Shows each scripted page for one read, then keeps showing the last one."""

    def __init__(self, pages, url=URL, status=200, loaded=True, ready="complete"):
        self.pages = list(pages)
        self.url = url
        self.status = status
        self.loaded = loaded
        self.ready = ready
        self.visited = []
        self.timeouts = []
        self.scripts = []
        self.html = ""
        self.driver = self
        self.paused = None
        self.cdp = []

    def get(self, url, retry=0, timeout=None):
        self.visited.append(url)
        self.timeouts.append(timeout)
        if self.paused:
            self.paused(requestId="r1", resourceType="Document", request={"url": url})
        return self.loaded

    def run_js(self, script, *args):
        if script == adapter.USER_AGENT_JS:
            return "Mozilla/5.0 Chrome/159"
        if script == adapter.SUBMIT_JS:
            self.scripts.append(script)
            return None
        title, self.html = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
        return json.dumps([self.ready, title, self.status])

    def set_callback(self, event, callback, immediate=False):
        self.paused = callback

    def run_cdp(self, method, **params):
        self.cdp.append((method, params))

    run = run_cdp


class FakeSession:
    def __init__(self, tab, cookies=()):
        self.tab = tab
        self.jar = list(cookies)
        self.given = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def set_cookies(self, cookies, url):
        self.given = (cookies, url)

    def all_cookies(self):
        return self.jar

    def user_agent(self):
        return self.tab.run_js(adapter.USER_AGENT_JS)


class FakeSlot:
    browser = object()
    poisoned = False


class FakePool:
    def __init__(self, hang=False):
        self.slot = FakeSlot()
        self.hang = hang

    @asynccontextmanager
    async def lease(self):
        yield self.slot

    async def run(self, fn, *args):
        if self.hang and fn.__name__ == "_job":
            await asyncio.sleep(30)
        return fn(*args)


class AdapterTestCase(unittest.TestCase):
    turnstile_result = SimpleNamespace(success=True, token="0.token", error=None)

    def build(self, tab, cookies=(), pool=None, allowed=True, clicks=None):
        self.clock = Clock()
        self.turnstile_calls = []
        self.session = FakeSession(tab, cookies)
        self.pool = pool or FakePool()

        def click(_tab):
            if clicks is not None:
                clicks.append(self.clock.now)
            return clicks is not None

        def solve_turnstile(tab, **options):
            self.turnstile_calls.append((tab, options))
            return self.turnstile_result

        return adapter.Adapter(
            self.pool,
            session_factory=lambda browser: self.session,
            click=click,
            solve_turnstile=solve_turnstile,
            url_allowed=allowed if callable(allowed) else lambda url: allowed,
            version="3.0.0",
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def call(self, solver, **payload):
        return asyncio.run(solver.handle({"cmd": "request.get", "url": URL, "maxTimeout": 25000, **payload}))


class SolveTests(AdapterTestCase):
    def test_a_challenged_page_is_solved_and_returned(self):
        tab = FakeTab([CHALLENGE, CHALLENGE, RESULTS])
        status, body = self.call(self.build(tab))
        self.assertEqual((status, body["status"], body["message"]), (200, "ok", "Challenge solved!"))
        solution = body["solution"]
        self.assertEqual(solution["response"], RESULTS[1])
        self.assertEqual((solution["url"], solution["status"], solution["headers"]), (URL, 200, {}))
        self.assertEqual(solution["userAgent"], "Mozilla/5.0 Chrome/159")
        self.assertLessEqual(body["startTimestamp"], body["endTimestamp"])

    def test_a_page_without_a_challenge_says_so(self):
        _status, body = self.call(self.build(FakeTab([RESULTS])))
        self.assertEqual(body["message"], "Challenge not detected!")

    def test_ordinary_pages_that_mention_cloudflare_or_access_denied_are_not_challenges(self):
        page = ("Forum", "<html><script src='https://cdnjs.cloudflare.com/x.js'></script>access denied</html>")
        status, body = self.call(self.build(FakeTab([page])))
        self.assertEqual((status, body["solution"]["response"]), (200, page[1]))

    def test_the_empty_page_between_the_challenge_and_the_site_is_not_returned(self):
        blank = ("", "<html><head></head><body></body></html>")
        _status, body = self.call(self.build(FakeTab([CHALLENGE, blank, blank, blank, RESULTS])))
        self.assertEqual(body["solution"]["response"], RESULTS[1])

    def test_a_page_that_never_stops_changing_is_returned_after_the_settle_limit(self):
        pages = [("Live", f"<html><body>{'x' * n}</body></html>") for n in range(1, 400)]
        solver = self.build(FakeTab(pages))
        started = self.clock.now
        status, _body = self.call(solver)
        self.assertEqual(status, 200)
        self.assertLess(self.clock.now - started, adapter.SETTLE_MAX_SECONDS + 2)

    def test_an_unsolved_challenge_ends_at_the_callers_deadline(self):
        clicks = []
        solver = self.build(FakeTab([CHALLENGE]), clicks=clicks)
        started = self.clock.now
        status, body = self.call(solver, maxTimeout=10000)
        self.assertEqual((status, body["status"]), (500, "error"))
        self.assertIn("Timeout after 10.0 seconds", body["message"])
        self.assertLess(self.clock.now - started, 11)
        self.assertGreater(len(clicks), 1)
        self.assertTrue(all(b - a >= adapter.CLICK_COOLDOWN_SECONDS for a, b in zip(clicks, clicks[1:])))
        self.assertFalse(self.pool.slot.poisoned)

    def test_an_empty_page_is_returned_after_the_settle_limit(self):
        solver = self.build(FakeTab([("", "<html><head></head><body></body></html>")]))
        started = self.clock.now
        status, _body = self.call(solver)
        self.assertEqual(status, 200)
        self.assertLess(self.clock.now - started, adapter.SETTLE_MAX_SECONDS + 2)

    def test_a_page_that_never_finishes_loading_is_returned_with_what_it_has(self):
        tab = FakeTab([RESULTS], ready="interactive", loaded=False)
        status, body = self.call(self.build(tab))
        self.assertEqual((status, body["solution"]["response"]), (200, RESULTS[1]))
        self.assertLess(tab.timeouts[0], 25 - adapter.SETTLE_MAX_SECONDS)

    def test_a_request_that_waited_too_long_does_not_open_the_page(self):
        tab = FakeTab([RESULTS])
        solver = self.build(tab)
        with self.assertRaisesRegex(adapter.SolveError, "Timeout"):
            solver._job(object(), adapter.parse_request({"cmd": "request.get", "url": URL}), self.clock.now - 1)
        self.assertEqual(tab.visited, [])

    def test_a_browser_error_is_reported_and_logged_by_type_only(self):
        tab = FakeTab([RESULTS])
        tab.get = mock.Mock(side_effect=RuntimeError("cookie=secret"))
        with self.assertLogs("cloudflare_bypass", "WARNING") as logs:
            status, body = self.call(self.build(tab))
        self.assertEqual(status, 500)
        self.assertIn("RuntimeError", body["message"])
        self.assertNotIn("secret", body["message"] + " ".join(logs.output))

    def test_a_block_page_fails_at_once(self):
        solver = self.build(FakeTab([("Attention Required! | Cloudflare", "<html>blocked</html>")]))
        started = self.clock.now
        status, body = self.call(solver)
        self.assertEqual(status, 500)
        self.assertIn("blocked", body["message"])
        self.assertLess(self.clock.now - started, 2)

    def test_a_network_error_page_fails_at_once(self):
        status, body = self.call(self.build(FakeTab([RESULTS], url="chrome-error://chromewebdata/", loaded=False)))
        self.assertEqual(status, 500)
        self.assertIn("could not be opened", body["message"])

    def test_a_page_that_ends_at_a_private_address_is_not_returned(self):
        tab = FakeTab([RESULTS], url="http://192.168.1.1/admin")
        status, body = self.call(self.build(tab, allowed=lambda url: "192.168." not in url))
        self.assertEqual(status, 500)
        self.assertIn("private address", body["message"])
        self.assertNotIn("solution", body)

    def test_a_script_that_leads_to_an_error_page_fails(self):
        status, body = self.call(self.build(FakeTab([RESULTS], url="chrome-error://chromewebdata/")))
        self.assertEqual((status, "solution" in body), (500, False))

    def test_the_sites_own_error_status_is_passed_on(self):
        _status, body = self.call(self.build(FakeTab([("Not found", "<html><body>gone</body></html>")], status=404)))
        self.assertEqual(body["solution"]["status"], 404)

    def test_a_browser_that_hangs_is_replaced(self):
        solver = self.build(FakeTab([RESULTS]), pool=FakePool(hang=True))
        solver.grace = 0.05
        status, body = self.call(solver, maxTimeout=0)
        self.assertEqual(status, 500)
        self.assertIn("Timeout", body["message"])
        self.assertTrue(self.pool.slot.poisoned)


class CookieTests(AdapterTestCase):
    def test_only_the_sites_cookies_come_back_in_selenium_form(self):
        jar = [
            {"name": "cf_clearance", "value": "v", "domain": ".subs.example", "path": "/", "expires": 1800000000.5,
             "httpOnly": True, "secure": True, "sameSite": "None", "size": 9},
            {"name": "PHPSESSID", "value": "s", "domain": "subs.example", "path": "/", "expires": -1,
             "httpOnly": False, "secure": False},
            {"name": "ad", "value": "x", "domain": ".ads.example", "path": "/", "expires": -1},
            {"name": "near", "value": "x", "domain": "othersubs.example", "path": "/", "expires": -1},
        ]
        _status, body = self.call(self.build(FakeTab([RESULTS]), jar))
        self.assertEqual(body["solution"]["cookies"], [
            {"name": "cf_clearance", "value": "v", "domain": ".subs.example", "path": "/", "httpOnly": True,
             "secure": True, "sameSite": "None", "expiry": 1800000000},
            {"name": "PHPSESSID", "value": "s", "domain": "subs.example", "path": "/", "httpOnly": False,
             "secure": False},
        ])

    def test_request_cookies_are_set_without_the_old_clearance(self):
        solver = self.build(FakeTab([RESULTS]))
        self.call(solver, cookies=[{"name": "PHPSESSID", "value": "s"}, {"name": "cf_clearance", "value": "old"},
                                   {"name": "__cf_bm", "value": "old"}])
        self.assertEqual(self.session.given, ({"PHPSESSID": "s"}, URL))

    def test_return_only_cookies_leaves_the_page_out(self):
        _status, body = self.call(self.build(FakeTab([RESULTS])), returnOnlyCookies=True)
        self.assertNotIn("response", body["solution"])
        self.assertIn("cookies", body["solution"])


class PostTests(AdapterTestCase):
    def test_a_form_is_submitted_from_the_sites_own_origin(self):
        tab = FakeTab([RESULTS])
        status, _body = self.call(self.build(tab), cmd="request.post", postData="user=a%26b&submit=1&empty=")
        self.assertEqual(status, 200)
        self.assertEqual(tab.visited, [URL])
        self.assertEqual(tab.scripts, [adapter.SUBMIT_JS])
        names = [method for method, _params in tab.cdp]
        self.assertEqual(names, ["Fetch.enable", "Fetch.fulfillRequest", "Fetch.disable"])
        self.assertIsNone(tab.paused)

    def test_the_form_itself_is_never_the_answer(self):
        form = ("", adapter.form_page(URL, [("a", "1")]))
        _status, body = self.call(self.build(FakeTab([form] * 40 + [RESULTS])), cmd="request.post", postData="a=1")
        self.assertEqual(body["solution"]["response"], RESULTS[1])

    def test_form_values_are_escaped(self):
        page = adapter.form_page("https://x.example/?a=1&b=2", [("q", '"><script>alert(1)</script>'), ("submit", "1")])
        self.assertNotIn("<script>", page)
        self.assertIn('action="https://x.example/?a=1&amp;b=2"', page)
        self.assertIn("&quot;&gt;&lt;script&gt;", page)

    def test_a_body_that_is_not_a_form_is_refused(self):
        for body in (None, 7, '{"a": 1}'):
            with self.subTest(body=body):
                status, answer = self.call(self.build(FakeTab([RESULTS])), cmd="request.post", postData=body)
                self.assertEqual((status, answer["status"]), (500, "error"))
                self.assertIn("postData", answer["message"])


class TurnstileTests(AdapterTestCase):
    def solve(self, solver, **payload):
        return self.call(solver, **{"cmd": "turnstile.solve", "sitekey": "0x4AAA_b-c", **payload})

    def test_a_token_is_returned_for_the_sites_widget(self):
        tab = FakeTab([RESULTS])
        status, body = self.solve(self.build(tab), action="download")
        self.assertEqual((status, body["status"]), (200, "ok"))
        self.assertEqual(
            body["solution"],
            {"url": URL, "turnstile_token": "0.token", "userAgent": "Mozilla/5.0 Chrome/159"},
        )
        [(used, options)] = self.turnstile_calls
        self.assertIs(used, tab)
        self.assertEqual((options["url"], options["sitekey"], options["action"]), (URL, "0x4AAA_b-c", "download"))
        self.assertEqual(options["timeout"], 25.0)

    def test_the_action_is_optional(self):
        self.assertEqual(self.solve(self.build(FakeTab([RESULTS])))[0], 200)
        self.assertIsNone(self.turnstile_calls[0][1]["action"])

    def test_a_widget_that_is_not_solved_is_an_error_with_its_code(self):
        self.turnstile_result = SimpleNamespace(success=False, token=None, error="110200")
        with self.assertLogs("cloudflare_bypass", "WARNING"):
            status, body = self.solve(self.build(FakeTab([RESULTS])))
        self.assertEqual((status, body["status"], "solution" in body), (500, "error", False))
        self.assertIn("110200", body["message"])

    def test_unusable_requests_never_reach_the_browser(self):
        for pattern, payload in (
            ("sitekey", {"sitekey": None}),
            ("sitekey", {"sitekey": "a</script>"}),
            ("action", {"action": "a</script>"}),
            ("action", {"action": 7}),
            ("proxy", {"proxy": {"url": "http://p:1"}}),
            ("url", {"url": "file:///etc/passwd"}),
        ):
            with self.subTest(payload=payload), self.assertLogs("cloudflare_bypass", "WARNING"):
                status, body = self.solve(self.build(FakeTab([RESULTS])), **payload)
                self.assertEqual(status, 500)
                self.assertRegex(body["message"], pattern)
                self.assertEqual(self.turnstile_calls, [])

    def test_a_private_address_is_refused(self):
        with self.assertLogs("cloudflare_bypass", "WARNING"):
            status, body = self.solve(self.build(FakeTab([RESULTS]), allowed=False))
        self.assertEqual((status, self.turnstile_calls), (500, []))
        self.assertIn("private", body["message"])


class RequestTests(AdapterTestCase):
    def refused(self, pattern, allowed=True, **payload):
        tab = FakeTab([RESULTS])
        status, body = self.call(self.build(tab, allowed=allowed), **payload)
        self.assertEqual((status, body["status"]), (500, "error"))
        self.assertRegex(body["message"], pattern)
        self.assertEqual(tab.visited, [])

    def test_unusable_requests_never_reach_the_browser(self):
        self.refused("cmd", cmd="request.put")
        self.refused("sessions", cmd="sessions.create")
        self.refused("url", url=None)
        self.refused("url", url="file:///etc/passwd")
        self.refused("private", allowed=False)
        self.refused("proxy", proxy={"url": "http://p:1"})
        self.refused("maxTimeout", maxTimeout="soon")
        self.refused("cookies", cookies="a=b")

    def test_a_body_that_is_not_an_object_is_refused(self):
        status, body = asyncio.run(self.build(FakeTab([RESULTS])).handle(["cmd"]))
        self.assertEqual((status, body["status"]), (500, "error"))

    def test_sessions_list_answers_the_hosts_address_test(self):
        status, body = asyncio.run(self.build(FakeTab([RESULTS])).handle({"cmd": "sessions.list"}))
        self.assertEqual((status, body["status"], body["sessions"]), (200, "ok", []))

    def test_the_timeout_is_capped(self):
        self.assertEqual(adapter.timeout_seconds({}), 60.0)
        self.assertEqual(adapter.timeout_seconds({"maxTimeout": 25000}), 25.0)
        self.assertEqual(adapter.timeout_seconds({"maxTimeout": 10**9}), adapter.MAX_TIMEOUT_SECONDS)

    def test_the_index_is_recognised_by_the_hosts_address_test(self):
        # bazarr/provider_hub/endpoints.py looks for this word in the msg of GET /.
        self.assertIn("flaresolverr", self.build(FakeTab([RESULTS])).index()["msg"].casefold())


if __name__ == "__main__":
    unittest.main()
