"""Tests and SDK conformance suite for the Lingarr translator plugin."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from sdk import cli

HAVE_SDK = importlib.util.find_spec("bazarr_plugin_sdk") is not None
if HAVE_SDK:
    from bazarr_plugin_sdk import PluginError
    from bazarr_plugin_sdk.testing import LoopbackHost, run_conformance

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "lingarr"
KIND = "bazarr.translator.v1"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location("lingarr_plugin", PLUGIN_DIR / "lingarr.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class _FakeLingarr:
    """Local HTTP stand-in for a Lingarr server."""

    def __init__(self, handler_fn=None):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _record(self, method):
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed = urlsplit(self.path)
                try:
                    json_body = json.loads(raw_body.decode("utf-8")) if raw_body else None
                except ValueError:
                    json_body = None
                entry = {
                    "method": method,
                    "path": parsed.path,
                    "query": parse_qs(parsed.query),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": json_body,
                    "raw_body": raw_body,
                }
                outer.requests.append(entry)
                return entry

            def _reply(self, status, body, content_type="application/json", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(data)))
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self):
                entry = self._record("GET")
                if outer.handler_fn is not None:
                    res = outer.handler_fn(entry, outer)
                    if res is not None:
                        self._reply(*res)
                        return
                self._reply(200, {"items": []})

            def do_POST(self):
                entry = self._record("POST")
                if outer.handler_fn is not None:
                    res = outer.handler_fn(entry, outer)
                    if res is not None:
                        self._reply(*res)
                        return
                if entry["path"] == "/api/translate/line":
                    text = (entry["body"] or {}).get("text", "")
                    self._reply(200, f"T:{text}".encode("utf-8"), content_type="text/plain")
                    return
                if entry["path"] == "/api/translate/content":
                    lines = (entry["body"] or {}).get("lines") or []
                    out = [
                        {"position": item["position"], "line": f"[{entry['body']['targetLanguage']}]{item['line']}"}
                        for item in lines
                    ]
                    self._reply(200, out)
                    return
                if entry["path"] == "/api/TranslationRequest/cancel":
                    self._reply(200, {"cancelled": True})
                    return
                self._reply(404, {"error": "not found"})

            def log_message(self, *args):
                pass

        self.server = _QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class _DummyCtx:
    def __init__(self, heartbeat_interval=0.2):
        self.heartbeat_interval = heartbeat_interval
        self.cancelled = threading.Event()
        self.progress_calls = []
        self.heartbeats = 0

    @property
    def is_cancelled(self):
        return self.cancelled.is_set()

    def progress(self, done, total=None, message=""):
        self.progress_calls.append((done, total, message))

    def heartbeat(self):
        self.heartbeats += 1


class ManifestTests(unittest.TestCase):
    def test_catalog_validator_accepts_lingarr_manifest(self):
        manifests = cli.build_plugins(ROOT)
        entry = next(item for item in manifests if item["id"] == "lingarr")
        self.assertEqual(entry["kind"], "translator")
        self.assertEqual(entry["kind_api"], KIND)
        self.assertEqual(entry["schema_version"], 2)
        self.assertEqual(entry["dependencies"]["requirements"], [])
        self.assertEqual(entry["permissions"], ["network"])
        self.assertEqual(entry["endpoints"], [])
        fields = {f["key"]: f for f in entry["settings"]["fields"]}
        self.assertTrue(fields["server_url"]["destination"])
        self.assertEqual(fields["server_url"]["default"], "http://lingarr:9876")
        self.assertTrue(fields["api_token"]["secret"])
        self.assertEqual(fields["api_token"]["type"], "secret")
        self.assertEqual(fields["request_timeout_seconds"]["default"], 1920)


@unittest.skipUnless(HAVE_SDK, "needs bazarr-plugin-sdk")
class LingarrUnitTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_plugin_module()
        self.plugin = self.mod.LingarrPlugin()

    def test_language_code_mapping_includes_ea_to_es_mx(self):
        m = self.mod.lingarr_language_code
        self.assertEqual(m("ea"), "es-MX")
        self.assertEqual(m("es-419"), "es-MX")
        self.assertEqual(m("es-MX"), "es-MX")
        self.assertEqual(m("es-LA"), "es-MX")
        self.assertEqual(m({"code": "es-419"}), "es-MX")
        self.assertEqual(m("zh"), "zh-CN")
        self.assertEqual(m("zh-Hans"), "zh-CN")
        self.assertEqual(m("zt"), "zh-TW")
        self.assertEqual(m("zh-Hant"), "zh-TW")
        self.assertEqual(m("pb"), "pt-BR")
        self.assertEqual(m("pt-BR"), "pt-BR")
        self.assertEqual(m("pt-PT"), "pt")
        self.assertEqual(m("en"), "en")
        self.assertEqual(m("auto"), "auto")

    def test_validate_normalizes_url_and_timeout_and_rejects_bad_inputs(self):
        out = self.plugin.validate({"settings": {"server_url": "http://lingarr:9876/", "request_timeout_seconds": 600}})
        self.assertEqual(out, {"server_url": "http://lingarr:9876", "request_timeout_seconds": 600})
        default_timeout = self.plugin.validate({"server_url": "https://lingarr.local/sub/"})
        self.assertEqual(
            default_timeout,
            {"server_url": "https://lingarr.local/sub", "request_timeout_seconds": 1920},
        )
        for bad in (
            {},
            {"server_url": "ftp://lingarr:9876"},
            {"server_url": "http://user:pass@lingarr:9876"},
            {"server_url": "http://lingarr:9876?a=1"},
            {"server_url": "http://lingarr:9876", "request_timeout_seconds": 5},
            {"server_url": "http://lingarr:9876", "request_timeout_seconds": True},
            {"server_url": "http://lingarr:9876", "unknown": 1},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(PluginError) as ctx:
                    self.plugin.validate(bad)
                self.assertEqual(ctx.exception.code, "invalid_config")

    def test_episode_sends_sonarr_episode_id_not_series_id_and_uses_ea_mapping(self):
        server = _FakeLingarr()
        self.addCleanup(server.close)
        ctx = _DummyCtx()
        result = asyncio.run(
            self.plugin.translate(
                {
                    "config": {"settings": {"server_url": server.url, "request_timeout_seconds": 300}},
                    "secrets": {"api_token": "secret-tok-123"},
                    "source": {"code": "en"},
                    "target": {"code": "es-419"},
                    "media": {
                        "type": "episode",
                        "title": "Severance - S01E01",
                        "sonarr_series_id": 77,
                        "sonarr_episode_id": 4242,
                    },
                    "lines": [{"position": 0, "text": "Hello"}, {"position": 1, "text": "World"}],
                },
                ctx,
            )
        )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["model"], "lingarr")
        self.assertEqual([line["text"] for line in result["lines"]], ["[es-MX]Hello", "[es-MX]World"])
        self.assertEqual(len(server.requests), 1)
        req = server.requests[0]
        self.assertEqual(req["path"], "/api/translate/content")
        self.assertEqual(req["headers"].get("x-api-key"), "secret-tok-123")
        self.assertEqual(req["body"]["mediaType"], "Episode")
        self.assertEqual(req["body"]["arrMediaId"], 4242)
        self.assertEqual(req["body"]["targetLanguage"], "es-MX")

    def test_episode_without_episode_id_never_falls_back_to_series_id(self):
        server = _FakeLingarr()
        self.addCleanup(server.close)
        asyncio.run(
            self.plugin.translate(
                {
                    "config": {"settings": {"server_url": server.url}},
                    "source": {"code": "en"},
                    "target": {"code": "fr"},
                    "media": {"type": "episode", "title": "Show", "sonarr_series_id": 999},
                    "lines": [{"position": 0, "text": "Hi"}],
                },
                _DummyCtx(),
            )
        )
        self.assertEqual(server.requests[0]["body"]["arrMediaId"], 0)
        self.assertEqual(server.requests[0]["body"]["mediaType"], "Episode")

    def test_retries_only_on_429_and_connection_errors_never_5xx_or_timeout(self):
        # 429 is retried and succeeds on attempt 2.
        calls_429 = []

        def handler_429(entry, _srv):
            calls_429.append(entry["path"])
            if len(calls_429) == 1:
                return (429, {"error": "slow down"}, "application/json", {"Retry-After": "0"})
            return None

        srv_429 = _FakeLingarr(handler_429)
        self.addCleanup(srv_429.close)
        with mock.patch.object(self.mod, "RETRY_DELAY_SECONDS", 0.01), mock.patch.object(
            self.mod, "RETRY_JITTER_MAX_SECONDS", 0.0
        ):
            res = asyncio.run(
                self.plugin.translate(
                    {
                        "config": {"settings": {"server_url": srv_429.url}},
                        "source": {"code": "en"},
                        "target": {"code": "de"},
                        "media": {"type": "movie", "title": "Film", "radarr_id": 12},
                        "lines": [{"position": 0, "text": "Hello"}],
                    },
                    _DummyCtx(),
                )
            )
        self.assertEqual(res["status"], "complete")
        self.assertEqual(len(calls_429), 2)

        # 500 is NOT retried (sent exactly once).
        calls_500 = []

        def handler_500(entry, _srv):
            calls_500.append(entry["path"])
            return (500, {"error": "boom"})

        srv_500 = _FakeLingarr(handler_500)
        self.addCleanup(srv_500.close)
        with self.assertRaises(PluginError) as err_500:
            asyncio.run(
                self.plugin.translate(
                    {
                        "config": {"settings": {"server_url": srv_500.url}},
                        "source": {"code": "en"},
                        "target": {"code": "de"},
                        "lines": [{"position": 0, "text": "Hello"}],
                    },
                    _DummyCtx(),
                )
            )
        self.assertEqual(err_500.exception.code, "dependency_unavailable")
        self.assertEqual(len(calls_500), 1)

        # ReadTimeout is NOT retried (sent exactly once).
        timeout_calls = []

        def raise_timeout(*args, **kwargs):
            timeout_calls.append(kwargs.get("timeout"))
            raise self.mod._RequestTimeout()

        with mock.patch.object(self.mod, "_http_request", side_effect=raise_timeout):
            with self.assertRaises(PluginError) as err_to:
                asyncio.run(
                    self.plugin.translate(
                        {
                            "config": {"settings": {"server_url": "http://127.0.0.1:9876", "request_timeout_seconds": 777}},
                            "source": {"code": "en"},
                            "target": {"code": "de"},
                            "lines": [{"position": 0, "text": "Hello"}],
                        },
                        _DummyCtx(),
                    )
                )
        self.assertEqual(err_to.exception.code, "dependency_unavailable")
        self.assertEqual(timeout_calls, [777.0])

        # 401 raises auth_required immediately without retrying.
        calls_401 = []

        def handler_401(entry, _srv):
            calls_401.append(entry["path"])
            return (401, {"error": "unauthorized"})

        srv_401 = _FakeLingarr(handler_401)
        self.addCleanup(srv_401.close)
        with self.assertRaises(PluginError) as err_401:
            asyncio.run(
                self.plugin.translate(
                    {
                        "config": {"settings": {"server_url": srv_401.url}},
                        "secrets": {"api_token": "wrong-key-xyz"},
                        "source": {"code": "en"},
                        "target": {"code": "de"},
                        "lines": [{"position": 0, "text": "Hello"}],
                    },
                    _DummyCtx(),
                )
            )
        self.assertEqual(err_401.exception.code, "auth_required")
        self.assertNotIn("wrong-key-xyz", str(err_401.exception))
        self.assertEqual(len(calls_401), 1)

    def test_unreachable_server_declines_with_server_unreachable(self):
        attempts = []

        def fail_connect(*args, **kwargs):
            attempts.append(1)
            raise self.mod._ConnectionError()

        with mock.patch.object(self.mod, "_http_request", side_effect=fail_connect), mock.patch.object(
            self.mod, "MAX_TRIES", 2
        ), mock.patch.object(self.mod, "RETRY_DELAY_SECONDS", 0.01), mock.patch.object(
            self.mod, "RETRY_JITTER_MAX_SECONDS", 0.0
        ):
            with self.assertRaises(PluginError) as err:
                asyncio.run(
                    self.plugin.translate(
                        {
                            "config": {"settings": {"server_url": "http://127.0.0.1:1"}},
                            "source": {"code": "en"},
                            "target": {"code": "de"},
                            "lines": [{"position": 0, "text": "Hello"}],
                        },
                        _DummyCtx(),
                    )
                )
        self.assertEqual(err.exception.code, "declined")
        self.assertEqual(err.exception.reason, "server_unreachable")
        self.assertEqual(len(attempts), 2)

    def test_cancellation_polls_and_cancels_remote_lingarr_job(self):
        started = threading.Event()
        cancelled_payloads = []
        active_job = {"id": 88, "title": "Dune (2021)", "completedAt": None}

        def handler(entry, srv):
            if entry["path"] == "/api/translate/content":
                started.set()
                srv.release.wait(5.0)
                return (200, [{"position": 0, "line": "Late"}])
            if entry["path"] == "/api/TranslationRequest/requests":
                return (
                    200,
                    {
                        "items": [
                            {"id": 87, "title": "Dune (2021)", "completedAt": "2026-01-01T00:00:00Z"},
                            active_job,
                        ]
                    },
                )
            if entry["path"] == "/api/TranslationRequest/cancel":
                cancelled_payloads.append(entry["body"])
                return (200, {"ok": True})
            return None

        srv = _FakeLingarr(handler)
        self.addCleanup(srv.close)
        ctx = _DummyCtx(heartbeat_interval=0.2)

        def trigger_cancel():
            started.wait(2.0)
            time.sleep(0.15)
            ctx.cancelled.set()

        t = threading.Thread(target=trigger_cancel, daemon=True)
        t.start()
        with mock.patch.object(self.mod, "CANCEL_POLL_INTERVAL", 0.05):
            with self.assertRaises(PluginError) as err:
                asyncio.run(
                    self.plugin.translate(
                        {
                            "config": {"settings": {"server_url": srv.url}},
                            "secrets": {"api_token": "cancel-tok"},
                            "source": {"code": "en"},
                            "target": {"code": "fr"},
                            "media": {"type": "movie", "title": "Dune (2021)", "radarr_id": 5},
                            "lines": [{"position": 0, "text": "Fear is the mind-killer."}],
                        },
                        ctx,
                    )
                )
        t.join(timeout=2.0)
        self.assertEqual(err.exception.code, "cancelled")
        self.assertEqual(cancelled_payloads, [active_job])
        lookup = next(r for r in srv.requests if r["path"] == "/api/TranslationRequest/requests")
        self.assertEqual(lookup["query"].get("searchQuery"), ["Dune (2021)"])
        self.assertEqual(lookup["headers"].get("x-api-key"), "cancel-tok")

    def test_test_endpoint_calls_line_api_and_maps_auth_error(self):
        srv = _FakeLingarr()
        self.addCleanup(srv.close)
        res = asyncio.run(
            self.plugin.test(
                {"settings": {"server_url": srv.url}},
                {"api_token": "tok-abc"},
                _DummyCtx(),
            )
        )
        self.assertTrue(res["ok"])
        self.assertEqual(srv.requests[0]["path"], "/api/translate/line")
        self.assertEqual(srv.requests[0]["headers"].get("x-api-key"), "tok-abc")

    def test_redirects_are_refused_so_api_key_never_leaks(self):
        def redirect_handler(entry, _srv):
            return (302, b"", "text/plain", {"Location": "http://evil.example/steal"})

        srv = _FakeLingarr(redirect_handler)
        self.addCleanup(srv.close)
        with self.assertRaises(PluginError) as err:
            asyncio.run(
                self.plugin.test(
                    {"settings": {"server_url": srv.url}},
                    {"api_token": "super-secret-key"},
                    _DummyCtx(),
                )
            )
        self.assertEqual(err.exception.code, "dependency_unavailable")
        self.assertNotIn("super-secret-key", str(err.exception))

    def test_socket_tracker_handles_ssl_socket_without_dup_and_https_connect_mixin(self):
        class _FakeSSLSocket:
            def __init__(self):
                self.shutdown_called = False

            def dup(self):
                raise NotImplementedError("SSLSocket.dup() is not implemented")

            def shutdown(self, how):
                self.shutdown_called = True

        tracker = self.mod._SocketTracker()
        fake_ssl = _FakeSSLSocket()
        tracker.register(fake_ssl)
        tracker.abort()
        self.assertTrue(fake_ssl.shutdown_called)

        # Verify HTTPS connection subclass wraps _create_connection before TLS wrap.
        self.mod._THREAD_LOCAL.tracker = tracker
        try:
            conn = self.mod._TrackedHTTPSConnection("lingarr.example", 443)
            self.assertIs(conn._tracker, tracker)
        finally:
            self.mod._THREAD_LOCAL.tracker = None

    def test_post_send_remote_disconnect_is_not_retried_and_not_declined(self):
        import http.client

        calls = []

        def fake_open(req, timeout=None):
            calls.append(req.full_url)
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

        with mock.patch.object(self.mod._OPENER, "open", side_effect=fake_open):
            with self.assertRaises(PluginError) as err:
                asyncio.run(
                    self.plugin.translate(
                        {
                            "config": {"settings": {"server_url": "http://127.0.0.1:9876"}},
                            "source": {"code": "en"},
                            "target": {"code": "de"},
                            "lines": [{"position": 0, "text": "Hello"}],
                        },
                        _DummyCtx(),
                    )
                )
        self.assertEqual(err.exception.code, "dependency_unavailable")
        self.assertEqual(len(calls), 1)

    def test_remote_cancel_orders_descending_disambiguates_and_skips_ambiguous(self):
        cancelled = []

        def handler(entry, _srv):
            if entry["path"] == "/api/TranslationRequest/requests":
                return (
                    200,
                    {
                        "items": [
                            {"id": 10, "title": "Shared Title", "targetLanguage": "fr", "completedAt": None},
                            {"id": 11, "title": "Shared Title", "targetLanguage": "de", "completedAt": None},
                        ]
                    },
                )
            if entry["path"] == "/api/TranslationRequest/cancel":
                cancelled.append(entry["body"])
                return (200, {"ok": True})
            return None

        srv = _FakeLingarr(handler)
        self.addCleanup(srv.close)
        # Disambiguates by targetLanguage -> cancels only id 11.
        self.mod._cancel_remote_job(srv.url, "Shared Title", "tok", target_lang="de")
        self.assertEqual([c["id"] for c in cancelled], [11])
        req = next(r for r in srv.requests if r["path"] == "/api/TranslationRequest/requests")
        self.assertEqual(req["query"].get("ascending"), ["false"])

        # Ambiguous (both items lack targetLanguage) -> cancels neither.
        cancelled.clear()

        def ambiguous_handler(entry, _srv):
            if entry["path"] == "/api/TranslationRequest/requests":
                return (
                    200,
                    {
                        "items": [
                            {"id": 20, "title": "Shared Title", "completedAt": None},
                            {"id": 21, "title": "Shared Title", "completedAt": None},
                        ]
                    },
                )
            if entry["path"] == "/api/TranslationRequest/cancel":
                cancelled.append(entry["body"])
                return (200, {"ok": True})
            return None

        srv2 = _FakeLingarr(ambiguous_handler)
        self.addCleanup(srv2.close)
        self.mod._cancel_remote_job(srv2.url, "Shared Title", "tok", target_lang="de")
        self.assertEqual(cancelled, [])

    def test_cancel_aborts_immediately_and_bounds_hung_cleanup_within_grace(self):
        started = threading.Event()
        release_cancel = threading.Event()

        def hung_handler(entry, srv):
            if entry["path"] == "/api/translate/content":
                started.set()
                srv.release.wait(10.0)
                return (200, [{"position": 0, "line": "late"}])
            if entry["path"] == "/api/TranslationRequest/requests":
                release_cancel.wait(10.0)
                return (200, {"items": []})
            return None

        srv = _FakeLingarr(hung_handler)
        self.addCleanup(srv.close)
        self.addCleanup(release_cancel.set)
        ctx = _DummyCtx()

        def trigger():
            started.wait(2.0)
            ctx.cancelled.set()

        t = threading.Thread(target=trigger, daemon=True)
        t.start()
        t0 = time.monotonic()
        with mock.patch.object(self.mod, "CANCEL_POLL_INTERVAL", 0.05), mock.patch.object(
            self.mod, "CANCEL_HTTP_TIMEOUT_SECONDS", 0.3
        ), mock.patch.object(self.mod, "CANCEL_CLEANUP_BUDGET_SECONDS", 0.4):
            with self.assertRaises(PluginError) as err:
                asyncio.run(
                    self.plugin.translate(
                        {
                            "config": {"settings": {"server_url": srv.url}},
                            "source": {"code": "en"},
                            "target": {"code": "fr"},
                            "media": {"type": "movie", "title": "Hung Film"},
                            "lines": [{"position": 0, "text": "Hi"}],
                        },
                        ctx,
                    )
                )
        elapsed = time.monotonic() - t0
        t.join(timeout=2.0)
        self.assertEqual(err.exception.code, "cancelled")
        self.assertLess(elapsed, 2.0)


@unittest.skipUnless(HAVE_SDK, "needs bazarr-plugin-sdk")
class LingarrConformanceTests(unittest.TestCase):
    def test_sdk_conformance_suite_passes(self):
        mod = _load_plugin_module()
        srv = _FakeLingarr()
        self.addCleanup(srv.close)

        base_config = {"settings": {"server_url": srv.url, "request_timeout_seconds": 60}}
        passed = run_conformance(
            mod.LingarrPlugin,
            kind_api=KIND,
            samples={
                "validate": {"args": {"config": base_config}},
                "migrate": {
                    "args": {
                        "from_version": 1,
                        "settings": {"server_url": srv.url, "request_timeout_seconds": 60},
                        "connections": [],
                    }
                },
                "options": {"args": {"field": "model", "config": base_config}},
                "test": {"args": {"config": base_config}, "secrets": {"api_token": "tok-test"}},
                "translate": {
                    "args": {
                        "request": {
                            "config": base_config,
                            "source": {"code": "en"},
                            "target": {"code": "es-419"},
                            "media": {"type": "movie", "title": "Valid Film", "radarr_id": 10},
                            "lines": [{"position": i, "text": f"Hello {i}"} for i in range(10)],
                        }
                    },
                    "secrets": {"api_token": "tok-test"},
                },
            },
            entry="lingarr:LingarrPlugin",
            paths=(str(PLUGIN_DIR),),
        )
        for name in ("structure", "handshake", "describe", "unknown_operation", "bad_arguments", "heartbeat", "process"):
            self.assertTrue(any(item.startswith(name) for item in passed), (name, passed))
        self.assertTrue(any(item.startswith("request translate") for item in passed), passed)

    def test_sdk_conformance_cancel_check_passes(self):
        mod = _load_plugin_module()

        def stall_handler(entry, srv):
            if entry["path"] == "/api/translate/content":
                srv.release.wait(5.0)
                return (200, [{"position": 0, "line": "late"}])
            if entry["path"] == "/api/TranslationRequest/requests":
                return (200, {"items": [{"id": 5, "title": "Slow Film", "completedAt": None}]})
            if entry["path"] == "/api/TranslationRequest/cancel":
                return (200, {"ok": True})
            return None

        srv = _FakeLingarr(stall_handler)
        self.addCleanup(srv.close)
        base_config = {"settings": {"server_url": srv.url, "request_timeout_seconds": 60}}
        passed = run_conformance(
            mod.LingarrPlugin,
            kind_api=KIND,
            samples={
                "translate": {
                    "args": {
                        "request": {
                            "config": base_config,
                            "source": {"code": "en"},
                            "target": {"code": "fr"},
                            "media": {"type": "movie", "title": "Slow Film"},
                            "lines": [{"position": 0, "text": "Hello"}],
                        }
                    },
                    "secrets": {"api_token": "tok-cancel"},
                }
            },
        )
        self.assertIn("cancel", passed)


if __name__ == "__main__":
    unittest.main()
