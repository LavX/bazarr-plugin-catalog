"""Lingarr translator plugin for Bazarr+ (``bazarr.translator.v1``).

Translates subtitle files through a self-hosted Lingarr server over its HTTP
API (``/api/translate/content`` and ``/api/translate/line``).

Each engine instance points at one Lingarr server URL (``server_url``) with an
optional origin-bound API key (``api_token``, sent as ``X-Api-Key``) and a
configurable request timeout (``request_timeout_seconds``, default 1920s).

Retry and cancellation rules:
- Retries only HTTP 429 and connection errors (never 5xx or read timeouts) so a
  slow remote job is never re-sent and orphaned on Lingarr.
- Declines with ``server_unreachable`` when the server cannot be reached so
  Bazarr+ can fall back to another configured engine instance.
- Polls for cancellation while a content translation is in flight, sends
  periodic heartbeats to the host, and requests remote cancellation via
  ``/api/TranslationRequest/requests`` + ``/api/TranslationRequest/cancel`` when
  cancelled.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from bazarr_plugin_sdk import PluginContext, PluginError
from bazarr_plugin_sdk.translator.v1 import TranslatorPlugin

DEFAULT_SERVER_URL = "http://lingarr:9876"
DEFAULT_TIMEOUT_SECONDS = 1920
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 7200
TEST_TIMEOUT_SECONDS = 15.0
CANCEL_HTTP_TIMEOUT_SECONDS = 1.0
CANCEL_CLEANUP_BUDGET_SECONDS = 2.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024

# Retry policy: retry only HTTP 429 and connection errors (before Lingarr
# accepted and began processing the request). Never retry 5xx or read timeouts.
MAX_TRIES = 5
RETRY_DELAY_SECONDS = 15.0
RETRY_BACKOFF_FACTOR = 2.0
RETRY_JITTER_MAX_SECONDS = 5.0
RETRY_MAX_DELAY_SECONDS = 120.0
THROTTLE_RETRY_MIN = 30.0
THROTTLE_RETRY_MAX = 3600.0
CANCEL_POLL_INTERVAL = 0.25

MODEL = "lingarr"
TEST_PHRASE = "Hello"
TEST_SOURCE = "en"
TEST_TARGET = "es"
USER_AGENT = "BazarrPlus-LingarrPlugin/0.1.0"

_HOST_CONFIG_KEYS = frozenset({"settings", "connection", "limits"})
_ALLOWED_SETTING_KEYS = frozenset({"server_url", "api_token", "request_timeout_seconds"})

# Map Bazarr+ / BCP-47 language codes to Lingarr's expected codes.
_LANGUAGE_CODE_MAP = {
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zho": "zh-CN",
    "chi": "zh-CN",
    "zt": "zh-TW",
    "zht": "zh-TW",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "zh-hk": "zh-TW",
    "zh-mo": "zh-TW",
    "pb": "pt-BR",
    "pob": "pt-BR",
    "pt-br": "pt-BR",
    "pt-pt": "pt",
    "por": "pt",
    "ea": "es-MX",
    "spl": "es-MX",
    "es-419": "es-MX",
    "es-mx": "es-MX",
    "es-la": "es-MX",
    "iw": "he",
    "in": "id",
    "ji": "yi",
    "jw": "jv",
    "mo": "ro",
}
_SUBTAG_RE = re.compile(r"^[A-Za-z]{2,3}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so X-Api-Key is never forwarded to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


class _TrackedConnectionMixin:
    """Tracks raw sockets before TLS wrapping (so dup() works on HTTPS) and records when bytes are sent."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tracker = getattr(_THREAD_LOCAL, "tracker", None)
        if self._tracker is not None:
            orig_create = self._create_connection

            def _tracked_create(address, timeout=None, source_address=None):
                sock = orig_create(address, timeout, source_address)
                self._tracker.register(sock)
                return sock

            self._create_connection = _tracked_create

    def send(self, data):
        if self._tracker is not None:
            self._tracker.mark_sent()
        return super().send(data)


class _TrackedHTTPConnection(_TrackedConnectionMixin, http.client.HTTPConnection):
    pass


class _TrackedHTTPSConnection(_TrackedConnectionMixin, http.client.HTTPSConnection):
    pass


class _TrackedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_TrackedHTTPConnection, req)


class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TrackedHTTPSConnection, req, context=self._context)


_THREAD_LOCAL = threading.local()
_OPENER = urllib.request.build_opener(_NoRedirect, _TrackedHTTPHandler, _TrackedHTTPSHandler)


class _SocketTracker:
    """Holds abortable socket handles and tracks whether request bytes were sent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._aborted = False
        self.request_sent = False
        self._dups: list[socket.socket] = []
        self._direct: list[socket.socket] = []

    def mark_sent(self) -> None:
        self.request_sent = True

    def register(self, sock: socket.socket) -> None:
        dup = None
        try:
            dup = sock.dup()
        except (OSError, NotImplementedError):
            dup = None
        with self._lock:
            if self._aborted:
                target = dup if dup is not None else sock
                try:
                    target.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                if dup is not None:
                    dup.close()
                return
            if dup is not None:
                self._dups.append(dup)
            else:
                self._direct.append(sock)

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            dups, self._dups = self._dups, []
            direct, self._direct = self._direct, []
        for dup in dups:
            try:
                dup.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                dup.close()
            except OSError:
                pass
        for sock in direct:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            dups, self._dups = self._dups, []
            self._direct = []
        for dup in dups:
            try:
                dup.close()
            except OSError:
                pass


class _ConnectionError(Exception):
    """Server could not be reached before accepting the request (retryable)."""


class _PostSendTransportError(Exception):
    """Connection dropped or failed after request bytes were sent (non-retryable)."""


class _RateLimited(Exception):
    """Server answered HTTP 429 (retryable)."""

    def __init__(self, retry_after: float | None = None):
        super().__init__()
        self.retry_after = retry_after


class _AuthFailed(Exception):
    """Server answered HTTP 401 or 403 (non-retryable)."""


class _ServerError(Exception):
    """Server answered HTTP 5xx (non-retryable to avoid orphaned jobs)."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class _RequestTimeout(Exception):
    """Socket read timed out (non-retryable to avoid orphaned jobs)."""


class _ClientError(Exception):
    """Server answered non-401/403/429 4xx or unexpected redirect (non-retryable)."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class _InvalidResponse(Exception):
    """Server returned malformed or oversized payload (non-retryable)."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _is_cancelled(ctx: PluginContext | None) -> bool:
    if ctx is None:
        return False
    if getattr(ctx, "is_cancelled", False):
        return True
    event = getattr(ctx, "cancelled", None)
    return bool(event is not None and event.is_set())


def _own_settings(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise PluginError("invalid_config", "The configuration must be an object.")
    if config and set(config) <= _HOST_CONFIG_KEYS:
        settings = config.get("settings")
        if settings is None:
            return {}
        if not isinstance(settings, dict):
            raise PluginError("invalid_config", "The settings must be an object.")
        return dict(settings)
    return dict(config)


def normalize_server_url(raw: Any) -> str:
    """Validate and normalize the Lingarr server base URL."""
    if not isinstance(raw, str) or not raw.strip():
        raise PluginError(
            "invalid_config",
            "Server URL is required.",
            field_errors={"server_url": "Enter the URL of your Lingarr server."},
        )
    text = raw.strip()
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        raise PluginError(
            "invalid_config",
            "Server URL is not a valid URL.",
            field_errors={"server_url": "Enter a valid http:// or https:// URL."},
        ) from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise PluginError(
            "invalid_config",
            "Server URL must start with http:// or https://.",
            field_errors={"server_url": "Use http:// or https://."},
        )
    if parts.query or parts.fragment:
        raise PluginError(
            "invalid_config",
            "Server URL must not include a query string or fragment.",
            field_errors={"server_url": "Remove any query string or fragment."},
        )
    if parts.username is not None or parts.password is not None:
        raise PluginError(
            "invalid_config",
            "Server URL must not include embedded credentials.",
            field_errors={"server_url": "Put credentials in the API key field instead."},
        )
    try:
        port = parts.port
    except ValueError:
        raise PluginError(
            "invalid_config",
            "Server URL has an invalid port.",
            field_errors={"server_url": "Use a valid port number."},
        ) from None
    host = parts.hostname
    if not host:
        raise PluginError(
            "invalid_config",
            "Server URL must include a host.",
            field_errors={"server_url": "Include a hostname or IP address."},
        )
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    normalized = f"{scheme}://{netloc}{parts.path.rstrip('/')}"
    if not normalized.isascii():
        raise PluginError(
            "invalid_config",
            "Server URL must use ASCII characters.",
            field_errors={"server_url": "Use ASCII hostnames (punycode if needed)."},
        )
    return normalized


def normalize_timeout(raw: Any) -> int:
    """Validate and normalize request_timeout_seconds."""
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT_SECONDS
    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdecimal():
        value = int(raw.strip())
    else:
        value = None
    if value is None or not (MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS):
        raise PluginError(
            "invalid_config",
            f"Request timeout must be a whole number between {MIN_TIMEOUT_SECONDS} and {MAX_TIMEOUT_SECONDS} seconds.",
            field_errors={
                "request_timeout_seconds": f"Enter a whole number from {MIN_TIMEOUT_SECONDS} to {MAX_TIMEOUT_SECONDS}."
            },
        )
    return value


def lingarr_language_code(value: Any) -> str:
    """Map a Bazarr+ language spec or BCP-47 tag to a Lingarr language code."""
    if isinstance(value, dict):
        value = value.get("code")
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().replace("_", "-")
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower == "auto":
        return "auto"
    if lower in _LANGUAGE_CODE_MAP:
        return _LANGUAGE_CODE_MAP[lower]
    parts = lower.split("-")
    base = parts[0]
    if base in _LANGUAGE_CODE_MAP and len(parts) == 1:
        return _LANGUAGE_CODE_MAP[base]
    if not _SUBTAG_RE.match(base):
        return ""
    if base == "zh":
        region = parts[-1].upper() if len(parts) > 1 else ""
        if region in ("TW", "HK", "MO", "HANT"):
            return "zh-TW"
        return "zh-CN"
    if base == "pt" and len(parts) > 1 and parts[-1].upper() == "BR":
        return "pt-BR"
    if base == "es" and len(parts) > 1 and parts[-1].upper() in ("419", "MX", "LA"):
        return "es-MX"
    return _LANGUAGE_CODE_MAP.get(base, base)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdecimal():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _media_payload(media: Any) -> tuple[str, int, str]:
    """Return ``(api_media_type, arr_media_id, title)`` for Lingarr.

    For episodes, uses ``sonarr_episode_id`` (never ``sonarr_series_id``).
    """
    info = media if isinstance(media, dict) else {}
    raw_type = str(info.get("type") or info.get("media_type") or "").strip().lower()
    if raw_type == "episode":
        api_media_type = "Episode"
        arr_media_id = (
            _positive_int(info.get("sonarr_episode_id"))
            or _positive_int(info.get("sonarrEpisodeId"))
            or _positive_int(info.get("episode_id"))
            or _positive_int(info.get("media_id"))
            or 0
        )
    else:
        api_media_type = "Movie"
        arr_media_id = (
            _positive_int(info.get("radarr_id"))
            or _positive_int(info.get("radarrId"))
            or _positive_int(info.get("media_id"))
            or 0
        )
    title = (
        str(info.get("title") or info.get("media_title") or info.get("series") or "").strip()
        or "Subtitle"
    )
    return api_media_type, arr_media_id, title


def _extract_token(secrets: Any) -> str:
    if not isinstance(secrets, dict):
        return ""
    token = secrets.get("api_token")
    if isinstance(token, str):
        token = token.strip()
        if token and all("\x20" <= ch <= "\x7e" for ch in token):
            return token
    return ""


def _retry_after_seconds(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return None
    if seconds != seconds or seconds < 0 or seconds > 10**7:
        return None
    return seconds


def _read_bounded(response: Any, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(min(READ_CHUNK_BYTES, max_bytes + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise _InvalidResponse("Lingarr response exceeded size limit.")
        chunks.append(chunk)
    return b"".join(chunks)


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    timeout: float,
    tracker: _SocketTracker | None = None,
) -> tuple[bytes, str]:
    """Perform one HTTP request against Lingarr with strict error classification."""
    data = None
    req_headers = dict(headers)
    req_headers.setdefault("User-Agent", USER_AGENT)
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    active_tracker = tracker if tracker is not None else _SocketTracker()
    _THREAD_LOCAL.tracker = active_tracker
    try:
        try:
            response = _OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as error:
            status = error.code
            retry_after = _retry_after_seconds(error.headers)
            error.close()
            if status in (401, 403):
                raise _AuthFailed() from None
            if status == 429:
                raise _RateLimited(retry_after) from None
            if status >= 500:
                raise _ServerError(status) from None
            raise _ClientError(status) from None
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise _RequestTimeout() from None
            if active_tracker.request_sent or isinstance(reason, http.client.HTTPException):
                raise _PostSendTransportError() from None
            raise _ConnectionError() from None
        except (TimeoutError, socket.timeout):
            raise _RequestTimeout() from None
        except http.client.HTTPException:
            # RemoteDisconnected, BadStatusLine, IncompleteRead occur after request send.
            raise _PostSendTransportError() from None
        except (ssl.SSLError, ConnectionError, OSError):
            if active_tracker.request_sent:
                raise _PostSendTransportError() from None
            raise _ConnectionError() from None
        with response:
            status = response.getcode()
            if status != 200:
                if status in (401, 403):
                    raise _AuthFailed()
                if status == 429:
                    raise _RateLimited(_retry_after_seconds(response.headers))
                if status >= 500:
                    raise _ServerError(status)
                raise _ClientError(status)
            try:
                body = _read_bounded(response)
            except (TimeoutError, socket.timeout):
                raise _RequestTimeout() from None
            except (OSError, http.client.HTTPException):
                raise _PostSendTransportError() from None
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            return body, content_type
    finally:
        _THREAD_LOCAL.tracker = None
        if tracker is None:
            active_tracker.close()


def _matches_remote_job(
    item: dict[str, Any],
    *,
    title: str,
    source_lang: str = "",
    target_lang: str = "",
    arr_media_id: int | None = None,
    api_media_type: str = "",
) -> bool:
    if item.get("completedAt") is not None:
        return False
    if str(item.get("title") or "").strip() != title.strip():
        return False
    item_target = str(item.get("targetLanguage") or item.get("targetLanguageCode") or "").strip().lower()
    if item_target and target_lang and item_target != target_lang.strip().lower():
        return False
    item_source = str(item.get("sourceLanguage") or item.get("sourceLanguageCode") or "").strip().lower()
    if item_source and source_lang and source_lang.lower() != "auto" and item_source != source_lang.strip().lower():
        return False
    item_media_id = _positive_int(item.get("arrMediaId"))
    if item_media_id is not None and arr_media_id and item_media_id != arr_media_id:
        return False
    item_media_type = str(item.get("mediaType") or "").strip().lower()
    if item_media_type and api_media_type and item_media_type != api_media_type.strip().lower():
        return False
    return True


def _cancel_remote_job(
    base_url: str,
    title: str,
    token: str,
    *,
    source_lang: str = "",
    target_lang: str = "",
    arr_media_id: int | None = None,
    api_media_type: str = "",
) -> None:
    """Best-effort cancellation of an unambiguously matched in-flight Lingarr request."""
    headers = {"Accept": "application/json"}
    if token:
        headers["X-Api-Key"] = token
    query = urllib.parse.urlencode(
        {
            "searchQuery": title,
            "orderBy": "CreatedAt",
            "ascending": "false",
            "pageNumber": "1",
        }
    )
    try:
        body, _ = _http_request(
            "GET",
            f"{base_url}/api/TranslationRequest/requests?{query}",
            headers=headers,
            timeout=CANCEL_HTTP_TIMEOUT_SECONDS,
        )
        data = json.loads(body.decode("utf-8"))
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return
        matches = [
            item
            for item in items
            if isinstance(item, dict)
            and _matches_remote_job(
                item,
                title=title,
                source_lang=source_lang,
                target_lang=target_lang,
                arr_media_id=arr_media_id,
                api_media_type=api_media_type,
            )
        ]
        # Skip cancelling if zero or multiple ambiguous active jobs match.
        if len(matches) != 1:
            return
        _http_request(
            "POST",
            f"{base_url}/api/TranslationRequest/cancel",
            headers=headers,
            json_body=matches[0],
            timeout=CANCEL_HTTP_TIMEOUT_SECONDS,
        )
    except Exception:
        # Cancellation cleanup is best-effort and must never mask the cancel error.
        return


def _line_text(line: Any) -> str:
    text = line.get("text") if isinstance(line, dict) else line
    return text if isinstance(text, str) else ""


def _position(line: Any, index: int) -> int:
    value = line.get("position") if isinstance(line, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else index


def _with_text(line: Any, text: str, index: int) -> dict[str, Any]:
    return {**line, "text": text} if isinstance(line, dict) else {"position": index, "text": text}


def _parse_content_response(body: bytes) -> dict[int, str]:
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _InvalidResponse("Lingarr did not return valid JSON.") from exc
    if not isinstance(parsed, list):
        raise _InvalidResponse("Lingarr returned an unexpected response shape.")
    mapping: dict[int, str] = {}
    for item in parsed:
        if not isinstance(item, dict) or "position" not in item or "line" not in item:
            raise _InvalidResponse("Lingarr returned a malformed subtitle line entry.")
        pos = item["position"]
        line = item["line"]
        if isinstance(pos, bool) or not isinstance(pos, int):
            raise _InvalidResponse("Lingarr returned a non-integer line position.")
        if line is not None and not isinstance(line, str):
            raise _InvalidResponse("Lingarr returned a non-string translated line.")
        if isinstance(line, str):
            mapping[pos] = line
    return mapping


def _parse_line_response(body: bytes, content_type: str) -> str:
    if content_type == "application/json":
        try:
            text = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise _InvalidResponse("Lingarr line endpoint returned invalid JSON.") from exc
    elif content_type in ("text/plain", ""):
        text = body.decode("utf-8", errors="replace")
    else:
        raise _InvalidResponse("Lingarr line endpoint did not return text.")
    if not isinstance(text, str) or not text.strip():
        raise _InvalidResponse("Lingarr line endpoint returned no translated text.")
    head = text.lstrip().lower()
    if head.startswith(("<html", "<!doctype")):
        raise _InvalidResponse("Lingarr line endpoint returned an HTML page.")
    return text


class LingarrPlugin(TranslatorPlugin):
    """The ``lingarr`` translator plugin (``bazarr.translator.v1``)."""

    max_in_flight = 2

    def describe(self) -> dict[str, Any]:
        return {
            "backend_types": [],
            "source_languages": ["auto"],
            "target_languages": [],
            "auto_detect": True,
            "limits": {
                "concurrent_requests": self.max_in_flight,
                "request_timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
            },
        }

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        settings = _own_settings(config)
        unknown = sorted(str(key) for key in settings if key not in _ALLOWED_SETTING_KEYS)
        if unknown:
            raise PluginError(
                "invalid_config",
                f"Unknown Lingarr setting(s): {', '.join(unknown)}.",
                field_errors={name: "Unknown setting." for name in unknown},
            )
        server_url = normalize_server_url(settings.get("server_url"))
        timeout = normalize_timeout(settings.get("request_timeout_seconds"))
        return {
            "server_url": server_url,
            "request_timeout_seconds": timeout,
        }

    def migrate(
        self,
        from_version: int,
        settings: dict[str, Any],
        connections: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if from_version != 1:
            raise PluginError(
                "invalid_config",
                f"There is no migration from settings version {from_version}.",
            )
        return {"settings": settings, "connections": connections}

    async def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        del field, config, secrets, ctx
        return []

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        validated = self.validate(config)
        base_url = validated["server_url"]
        token = _extract_token(secrets)
        headers = {"Accept": "text/plain, application/json"}
        if token:
            headers["X-Api-Key"] = token
        payload = {
            "text": TEST_PHRASE,
            "sourceLanguage": TEST_SOURCE,
            "targetLanguage": TEST_TARGET,
        }
        try:
            body, content_type = await self._run_cancellable(
                ctx,
                lambda tracker: _http_request(
                    "POST",
                    f"{base_url}/api/translate/line",
                    headers=headers,
                    json_body=payload,
                    timeout=min(TEST_TIMEOUT_SECONDS, float(validated["request_timeout_seconds"])),
                    tracker=tracker,
                ),
            )
            _parse_line_response(body, content_type)
        except PluginError:
            raise
        except _AuthFailed:
            raise PluginError(
                "auth_required",
                "Lingarr rejected the API key. Check the API key setting.",
            ) from None
        except _RateLimited as error:
            wait = error.retry_after
            wait = THROTTLE_RETRY_MIN if wait is None else min(THROTTLE_RETRY_MAX, max(THROTTLE_RETRY_MIN, wait))
            raise PluginError(
                "rate_limited",
                "Lingarr is rate limiting requests.",
                retry_after=wait,
            ) from None
        except (_ConnectionError, _PostSendTransportError):
            raise PluginError(
                "dependency_unavailable",
                "Lingarr server could not be reached.",
            ) from None
        except _RequestTimeout:
            raise PluginError(
                "dependency_unavailable",
                "Lingarr test request timed out.",
            ) from None
        except _ServerError as error:
            raise PluginError(
                "dependency_unavailable",
                f"Lingarr server returned HTTP {error.status}.",
            ) from None
        except _ClientError as error:
            raise PluginError(
                "dependency_unavailable",
                f"Lingarr rejected the test request (HTTP {error.status}).",
            ) from None
        except _InvalidResponse as error:
            raise PluginError("internal", error.detail) from None
        return {"ok": True, "message": "Lingarr server answered."}

    async def translate(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        validated = self.validate(request.get("config") or {})
        base_url = validated["server_url"]
        timeout_seconds = float(validated["request_timeout_seconds"])
        token = _extract_token(request.get("secrets"))

        source_lang = lingarr_language_code(request.get("source")) or "auto"
        target_lang = lingarr_language_code(request.get("target"))
        if not target_lang:
            raise PluginError(
                "declined",
                "Lingarr could not determine the target language.",
                reason="language_unsupported",
            )

        lines = request.get("lines")
        if not isinstance(lines, list):
            raise PluginError("internal", "The request has no lines to translate.")
        total = len(lines)
        if total == 0:
            return {"status": "complete", "lines": [], "missing": [], "model": MODEL}

        api_media_type, arr_media_id, title = _media_payload(request.get("media"))
        lines_payload = [
            {"position": index, "line": _line_text(line)}
            for index, line in enumerate(lines)
        ]
        payload = {
            "arrMediaId": arr_media_id,
            "title": title,
            "sourceLanguage": source_lang,
            "targetLanguage": target_lang,
            "mediaType": api_media_type,
            "lines": lines_payload,
        }
        headers = {"Accept": "application/json"}
        if token:
            headers["X-Api-Key"] = token

        ctx.progress(0, total, f"Sending {total} lines to Lingarr")
        body = await self._post_content_with_retry(
            base_url=base_url,
            headers=headers,
            payload=payload,
            timeout_seconds=timeout_seconds,
            title=title,
            token=token,
            source_lang=source_lang,
            target_lang=target_lang,
            arr_media_id=arr_media_id,
            api_media_type=api_media_type,
            ctx=ctx,
        )
        try:
            translated_map = _parse_content_response(body)
        except _InvalidResponse as error:
            raise PluginError("internal", error.detail) from None

        result_lines: list[dict[str, Any]] = []
        missing: list[int] = []
        for index, orig_line in enumerate(lines):
            orig_text = _line_text(orig_line)
            pos = _position(orig_line, index)
            translated = translated_map.get(index)
            if not orig_text.strip():
                result_lines.append(_with_text(orig_line, orig_text, pos))
                continue
            if translated is None or not translated.strip():
                missing.append(pos)
            else:
                result_lines.append(_with_text(orig_line, translated, pos))

        ctx.progress(total, total, "Lingarr translation finished")
        if missing and len(missing) == sum(1 for item in lines if _line_text(item).strip()):
            raise PluginError("internal", "Lingarr returned no usable translated lines.")
        status = "partial" if missing else "complete"
        return {
            "status": status,
            "lines": result_lines,
            "missing": missing,
            "model": MODEL,
        }

    async def _post_content_with_retry(
        self,
        *,
        base_url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_seconds: float,
        title: str,
        token: str,
        source_lang: str,
        target_lang: str,
        arr_media_id: int,
        api_media_type: str,
        ctx: PluginContext,
    ) -> bytes:
        delay = RETRY_DELAY_SECONDS
        for attempt in range(1, MAX_TRIES + 1):
            if _is_cancelled(ctx):
                raise PluginError("cancelled", "Lingarr translation was cancelled.")
            try:
                body, _ = await self._run_cancellable(
                    ctx,
                    lambda tracker: _http_request(
                        "POST",
                        f"{base_url}/api/translate/content",
                        headers=headers,
                        json_body=payload,
                        timeout=timeout_seconds,
                        tracker=tracker,
                    ),
                    on_cancel=lambda: _cancel_remote_job(
                        base_url,
                        title,
                        token,
                        source_lang=source_lang,
                        target_lang=target_lang,
                        arr_media_id=arr_media_id,
                        api_media_type=api_media_type,
                    ),
                )
                return body
            except PluginError:
                raise
            except _AuthFailed:
                raise PluginError(
                    "auth_required",
                    "Lingarr rejected the API key. Check the API key setting.",
                ) from None
            except _ServerError as error:
                # Never retry 5xx: Lingarr may have already processed the file.
                raise PluginError(
                    "dependency_unavailable",
                    f"Lingarr server returned HTTP {error.status}.",
                ) from None
            except _RequestTimeout:
                # Never retry read timeouts: Lingarr may still be finishing the job.
                raise PluginError(
                    "dependency_unavailable",
                    "Lingarr translation request timed out.",
                ) from None
            except _PostSendTransportError:
                # Never retry disconnects after the request was sent: avoid duplicating jobs.
                raise PluginError(
                    "dependency_unavailable",
                    "Lingarr closed the connection after receiving the translation request.",
                ) from None
            except _ClientError as error:
                raise PluginError(
                    "internal",
                    f"Lingarr rejected the translation request (HTTP {error.status}).",
                ) from None
            except _InvalidResponse as error:
                raise PluginError("internal", error.detail) from None
            except _RateLimited as error:
                if attempt >= MAX_TRIES:
                    wait = error.retry_after
                    wait = (
                        THROTTLE_RETRY_MIN
                        if wait is None
                        else min(THROTTLE_RETRY_MAX, max(THROTTLE_RETRY_MIN, wait))
                    )
                    raise PluginError(
                        "rate_limited",
                        "Lingarr is rate limiting translation requests.",
                        retry_after=wait,
                    ) from None
                sleep_for = error.retry_after if error.retry_after is not None else delay
                sleep_for = min(RETRY_MAX_DELAY_SECONDS, max(0.0, sleep_for))
                await self._sleep_cancellable(sleep_for, ctx)
                delay = min(RETRY_MAX_DELAY_SECONDS, delay * RETRY_BACKOFF_FACTOR)
            except _ConnectionError:
                if attempt >= MAX_TRIES:
                    raise PluginError(
                        "declined",
                        "Lingarr server is unreachable.",
                        reason="server_unreachable",
                    ) from None
                jitter = random.uniform(0.0, RETRY_JITTER_MAX_SECONDS) if RETRY_JITTER_MAX_SECONDS > 0 else 0.0
                await self._sleep_cancellable(min(RETRY_MAX_DELAY_SECONDS, delay + jitter), ctx)
                delay = min(RETRY_MAX_DELAY_SECONDS, delay * RETRY_BACKOFF_FACTOR)
        raise PluginError("declined", "Lingarr server is unreachable.", reason="server_unreachable")

    async def _sleep_cancellable(self, seconds: float, ctx: PluginContext) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        hb_interval = max(0.5, float(getattr(ctx, "heartbeat_interval", 5.0) or 5.0) * 0.5)
        last_hb = time.monotonic()
        while True:
            if _is_cancelled(ctx):
                raise PluginError("cancelled", "Lingarr translation was cancelled.")
            now = time.monotonic()
            if now >= deadline:
                return
            if now - last_hb >= hb_interval:
                ctx.heartbeat()
                last_hb = now
            await asyncio.sleep(min(CANCEL_POLL_INTERVAL, max(0.01, deadline - now)))

    async def _run_cancellable(
        self,
        ctx: PluginContext | None,
        fn: Any,
        *,
        on_cancel: Any = None,
    ) -> Any:
        tracker = _SocketTracker()
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def worker() -> None:
            try:
                outcome["value"] = fn(tracker)
            except BaseException as exc:  # noqa: BLE001 - re-raised in caller
                outcome["error"] = exc
            finally:
                tracker.close()
                done.set()

        thread = threading.Thread(target=worker, name="lingarr-http", daemon=True)
        thread.start()

        hb_interval = (
            max(0.5, float(getattr(ctx, "heartbeat_interval", 5.0) or 5.0) * 0.5)
            if ctx is not None
            else 5.0
        )
        last_hb = time.monotonic()
        while not done.is_set():
            if _is_cancelled(ctx):
                # Abort the blocked socket first so the worker thread unblocks immediately,
                # then run best-effort remote cancellation inside a strict grace budget.
                tracker.abort()
                if on_cancel is not None:
                    loop = asyncio.get_running_loop()
                    try:
                        await asyncio.wait_for(
                            loop.run_in_executor(None, on_cancel),
                            timeout=CANCEL_CLEANUP_BUDGET_SECONDS,
                        )
                    except (asyncio.TimeoutError, Exception):
                        pass
                raise PluginError("cancelled", "Lingarr request was cancelled.")
            now = time.monotonic()
            if ctx is not None and now - last_hb >= hb_interval:
                ctx.heartbeat()
                last_hb = now
            await asyncio.sleep(CANCEL_POLL_INTERVAL)

        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]
