"""Drive the built image's real browser against a small local site. Run inside the container.

docker run --rm --entrypoint python3 -v "$PWD/smoke_test.py:/app/smoke_test.py:ro" IMAGE /app/smoke_test.py
"""

import asyncio
import html
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

from cf_bypasser.core.challenge import click_turnstile
from cf_bypasser.core.turnstile import inject_and_solve_turnstile

from adapter import Adapter
from egress import is_public, url_is_public
from server import PublicBrowserPool, Session

INTERSTITIAL = (
    "<html><head><title>Just a moment...</title></head><body><script>window._cf_chl_opt={};"
    "setTimeout(()=>{document.cookie='cf_clearance=ok; path=/';%s},900)</script></body></html>"
)
RELOAD = INTERSTITIAL % "location.reload()"
PRIVATE = "127.0.0.2"  # 127.0.0.1 plays the public site
LEADS_TO_PRIVATE = {
    "/redirect": "",
    "/script": "<script>location='%s'</script>",
    "/refresh": "<meta http-equiv=refresh content='0;url=%s'>",
    "/frame": "<title>Framed</title><p>rows</p><iframe src='%s'></iframe>",
}
# Cloudflare's own test sitekeys: the first always passes, the second always fails.
TURNSTILE_PASSES = "1x00000000000000000000AA"
TURNSTILE_FAILS = "2x00000000000000000000AB"
# What Turnstile sees of the browser. The brands list goes empty when the user agent is overridden.
IDENTITY = (
    "<title>Identity</title><pre></pre><script>document.querySelector('pre').textContent = JSON.stringify({"
    "agent: navigator.userAgent, brands: navigator.userAgentData.brands.map(b => b.brand), "
    "page: [innerWidth, innerHeight]})</script>"
)
STUCK = "<html><head><title>Just a moment...</title></head><body><script>window._cf_chl_opt={}</script></body></html>"


def allowed(address):
    return address == "127.0.0.1" or is_public(address)  # the Turnstile widget comes from Cloudflare


class PrivateSite(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.seen.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"<title>Router</title><p>secret</p>")

    do_POST = do_GET


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def page(self, body, status=200, headers=()):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        cookies = self.headers.get("Cookie", "")
        if self.path == "/plain":
            self.page("<title>Plain</title><p>cloudflare, access denied</p>", headers=[("Set-Cookie", "sid=1; Path=/")])
        elif self.path == "/challenged":
            self.page("<title>Results</title><p>rows</p>") if "cf_clearance=ok" in cookies else self.page(RELOAD, 403)
        elif self.path == "/identity":
            self.page(IDENTITY)
        elif self.path == "/stuck":
            self.page(STUCK, 403)
        elif self.path == "/empty":
            self.page("")
        elif self.path == "/endless":
            self.page("<title>Endless</title><p>rows</p><img src='/never'>")
        elif self.path == "/never":
            time.sleep(40)
        elif self.path == "/missing":
            self.page("<title>Missing</title><p>gone</p>", 404)
        elif self.path in LEADS_TO_PRIVATE:
            self.lead_to_private()
        elif self.path == "/file":
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="a.zip"')
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"PK\x05\x06")
        else:
            self.page("<title>Unexpected GET</title><p>form was fetched</p>", 405)

    def lead_to_private(self):
        target = f"http://{PRIVATE}:{self.server.server_port}{self.path}"
        body = LEADS_TO_PRIVATE[self.path]
        self.page(body % target) if body else self.page("", 307, [("Location", target)])

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path in LEADS_TO_PRIVATE:
            return self.lead_to_private()
        if self.path == "/slow-form":
            time.sleep(3)
        seen = json.dumps({"body": body, "origin": self.headers.get("Origin"), "cookie": self.headers.get("Cookie")})
        self.page(f"<title>Posted</title><pre>{seen}</pre>")


def check(name, passed, detail=""):
    print(f"{'ok  ' if passed else 'FAIL'} {name} {'' if passed else detail}", flush=True)
    return bool(passed)


async def main():
    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{site.server_port}"
    private = ThreadingHTTPServer((PRIVATE, site.server_port), PrivateSite)
    threading.Thread(target=private.serve_forever, daemon=True).start()
    pool = PublicBrowserPool(size=3, allowed=allowed)
    await pool.start()
    solver = Adapter(
        pool,
        session_factory=Session,
        click=click_turnstile,
        solve_turnstile=inject_and_solve_turnstile,
        url_allowed=lambda url: url_is_public(url, allowed),
        version="smoke",
    )

    async def ask(path, cmd="request.get", **extra):
        started = time.monotonic()
        payload = {"cmd": cmd, "url": base + path, "maxTimeout": 25000, **extra}
        status, answer = await solver.handle(payload)
        return status, answer, answer.get("solution") or {}, time.monotonic() - started

    results = []
    form = urlencode({"user": "a&b=\u0151", "submit": "1", "empty": ""})
    lax = [{"name": "PHPSESSID", "value": "s1"}]
    plain, challenged, missing, posted, slow, empty, endless, stuck, downloaded = await asyncio.gather(
        ask("/plain"),
        ask("/challenged"),
        ask("/missing"),
        ask("/form", "request.post", postData=form, cookies=lax),
        ask("/slow-form", "request.post", postData=form),
        ask("/empty"),
        ask("/endless"),
        ask("/stuck", maxTimeout=4000),
        ask("/file", maxTimeout=5000),
    )
    status, answer, solution, took = plain
    results.append(check("a page without a challenge", status == 200 and "rows" not in solution["response"], answer))
    results.append(check("its cookie comes back", [c["name"] for c in solution.get("cookies", [])] == ["sid"], solution))
    results.append(check("no headless marker in the user agent", "Headless" not in solution.get("userAgent", "Headless")))
    status, answer, solution, took = await ask("/identity")
    found = re.search(r"<pre>(.*?)</pre>", solution.get("response", ""))
    seen = json.loads(html.unescape(found.group(1))) if found else {}
    results.append(check("the browser names its brands", "Chromium" in seen.get("brands", []), seen))
    results.append(check("its page has a real size", min(seen.get("page", [0])) > 400, seen))
    status, answer, solution, took = challenged
    results.append(check("a challenge that clears", status == 200 and "rows" in solution.get("response", ""), answer))
    results.append(check("reported as solved", answer["message"] == "Challenge solved!" and solution.get("status") == 200, answer))
    status, answer, solution, took = missing
    results.append(check("a 404 keeps its status", solution.get("status") == 404, answer))
    status, answer, solution, took = posted
    page = solution.get("response", "")
    results.append(check("a form post arrives unchanged", status == 200 and form.replace("&", "&amp;") in page, answer))
    results.append(check("sent from the site's origin with its cookies", base in page and "PHPSESSID=s1" in page, page))
    status, answer, solution, took = slow
    results.append(check("a slow answer to a form is waited for", "a%26b" in solution.get("response", ""), answer))
    status, answer, solution, took = empty
    results.append(check("an empty page is an answer", status == 200, answer))
    status, answer, solution, took = endless
    results.append(check("a page that never finishes loading is returned", "rows" in solution.get("response", ""), answer))
    status, answer, solution, took = stuck
    results.append(check("a challenge that never clears fails in time", status == 500 and took < 20, (took, answer)))
    status, answer, solution, took = downloaded
    results.append(check("a file download fails in time", status == 500 and took < 20, (took, answer)))
    refused = await asyncio.gather(
        ask("/redirect"), ask("/script"), ask("/refresh"), ask("/redirect", "request.post", postData=form)
    )
    for name, (status, answer, solution, took) in zip(("redirect", "script", "refresh", "form redirect"), refused):
        results.append(check(f"a {name} to a private address is refused", status == 500 and took < 20, (took, answer)))
    status, answer, solution, took = await ask("/frame")
    results.append(check("a page with a private frame is still returned", "rows" in solution.get("response", ""), answer))
    results.append(check("the private address was never contacted", PrivateSite.seen == [], PrivateSite.seen))
    passed, failed = await asyncio.gather(
        ask("/plain", "turnstile.solve", sitekey=TURNSTILE_PASSES, action="download"),
        ask("/plain", "turnstile.solve", sitekey=TURNSTILE_FAILS, maxTimeout=8000),
    )
    status, answer, solution, took = passed
    results.append(check("a Turnstile widget gives a token", status == 200 and solution.get("turnstile_token"), answer))
    status, answer, solution, took = failed
    results.append(check("a Turnstile widget that refuses is an error", status == 500 and took < 20, (took, answer)))
    status, answer, solution, took = await ask("/plain")
    results.append(check("the pool still works afterwards", status == 200, answer))
    print("timings", {n: round(r[3], 1) for n, r in zip(("plain", "challenged", "missing", "post", "slow", "empty", "endless", "stuck", "file"),
          (plain, challenged, missing, posted, slow, empty, endless, stuck, downloaded))})
    await pool.stop()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
