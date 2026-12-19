"""Hardened stdlib HTTPS client for context_sources (strict allowlist, no cross-host redirects, 1 MiB decompressed cap)."""

from __future__ import annotations

import http.client
import json
import ssl
import urllib.parse
import zlib
from dataclasses import dataclass
from typing import Any

USER_AGENT = "BazarrPlus-ContextSources/1.0 (https://github.com/LavX/bazarr-plugin-catalog)"
MAX_DECOMPRESSED_BYTES = 1024 * 1024  # 1 MiB hard cap (gzip bomb defense)
MAX_COMPRESSED_BYTES = 1024 * 1024    # 1 MiB raw transfer cap
DEFAULT_TIMEOUT = 15.0
CHUNK_SIZE = 16384

# Exact fixed official API origins only (no wildcards, no Fandom, no user-supplied arbitrary URLs).
ALLOWED_ORIGINS: frozenset[tuple[str, str, int]] = frozenset({
    ("https", "www.wikidata.org", 443),
    ("https", "graphql.anilist.co", 443),
    ("https", "api.wikimedia.org", 443),
    ("https", "api.themoviedb.org", 443),
    ("https", "www.thesportsdb.com", 443),
    ("https", "api.openai.com", 443),
    ("https", "openrouter.ai", 443),
    ("https", "generativelanguage.googleapis.com", 443),
})


class SourceHttpError(Exception):
    """Base error for hardened context_sources HTTP client."""


class DisallowedHostError(SourceHttpError):
    """Raised when a URL targets a host, scheme, or port outside ALLOWED_ORIGINS."""


class CrossHostRedirectError(SourceHttpError):
    """Raised when a 3xx redirect points to a different host, scheme, or port."""


class ResponseTooLargeError(SourceHttpError):
    """Raised when raw or decompressed response exceeds MAX_DECOMPRESSED_BYTES (1 MiB)."""


class RateLimitedError(SourceHttpError):
    """Raised when an upstream API signals HTTP 429 or exhausted rate-limit quota."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def parse_and_validate_origin(url: str) -> tuple[str, str, int, str]:
    """Validate URL against ALLOWED_ORIGINS and return (scheme, host, port, path_and_query)."""
    if not isinstance(url, str) or not url.strip():
        raise DisallowedHostError("URL must be a non-empty string")
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise DisallowedHostError(f"Only HTTPS is allowed, got scheme {scheme!r}")
    if parsed.username or parsed.password:
        raise DisallowedHostError("Credentials in URL are forbidden")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise DisallowedHostError("Invalid port in URL") from exc
    if (scheme, host, port) not in ALLOWED_ORIGINS:
        raise DisallowedHostError(f"Host {scheme}://{host}:{port} is not in ALLOWED_ORIGINS")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return scheme, host, port, path


def read_bounded_body(
    raw_stream: Any,
    content_encoding: str = "",
    *,
    max_decompressed: int = MAX_DECOMPRESSED_BYTES,
    max_compressed: int = MAX_COMPRESSED_BYTES,
) -> bytes:
    """Stream response bytes and enforce strict decompressed byte ceiling (gzip/deflate bomb defense)."""
    enc = (content_encoding or "").strip().lower()
    decompressor = None
    if enc == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif enc == "deflate":
        decompressor = zlib.decompressobj()
    elif enc not in ("", "identity"):
        raise SourceHttpError(f"Unsupported Content-Encoding: {enc}")

    raw_total = 0
    out_chunks: list[bytes] = []
    out_total = 0

    while True:
        chunk = raw_stream.read(CHUNK_SIZE)
        if not chunk:
            break
        raw_total += len(chunk)
        if raw_total > max_compressed:
            raise ResponseTooLargeError(f"Raw response exceeded {max_compressed} bytes")

        if decompressor is None:
            out_total += len(chunk)
            if out_total > max_decompressed:
                raise ResponseTooLargeError(f"Response exceeded {max_decompressed} bytes")
            out_chunks.append(chunk)
        else:
            remaining = max_decompressed - out_total
            try:
                piece = decompressor.decompress(chunk, remaining + 1)
            except zlib.error as exc:
                raise SourceHttpError(f"Invalid compressed stream: {exc}") from exc
            out_total += len(piece)
            if out_total > max_decompressed or decompressor.unconsumed_tail:
                raise ResponseTooLargeError(f"Decompressed response exceeded {max_decompressed} bytes")
            if piece:
                out_chunks.append(piece)

    if decompressor is not None:
        remaining = max_decompressed - out_total
        tail = decompressor.flush(remaining + 1)
        out_total += len(tail)
        if out_total > max_decompressed:
            raise ResponseTooLargeError(f"Decompressed response exceeded {max_decompressed} bytes")
        if tail:
            out_chunks.append(tail)

    return b"".join(out_chunks)


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        secs = float(value.strip())
        return max(0.0, min(secs, 3600.0))
    except ValueError:
        return None


class HardenedHttpClient:
    """Stdlib HTTPS client enforcing host allowlist, redirect lock, and 1 MiB decompressed cap."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
        user_agent: str = USER_AGENT,
        transport: Any = None,
    ) -> None:
        self.timeout = timeout
        self.max_decompressed_bytes = max_decompressed_bytes
        self.user_agent = user_agent
        # Optional injectable transport for deterministic offline unit testing:
        # transport(method, scheme, host, port, path, headers, body, timeout) -> (status, headers_dict, raw_stream_or_bytes)
        self._transport = transport
        self._ssl_ctx = ssl.create_default_context()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        allow_same_host_redirect: bool = False,
    ) -> HttpResponse:
        """Execute one validated HTTPS request with strict security checks."""
        current_url = url
        hops = 0
        max_hops = 1 if allow_same_host_redirect else 0

        while True:
            scheme, host, port, path = parse_and_validate_origin(current_url)
            req_headers = {
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                "Accept-Encoding": "gzip, identity",
            }
            if headers:
                req_headers.update(headers)

            status, resp_headers, body_bytes = self._do_single_request(
                method, scheme, host, port, path, req_headers, body
            )
            low_headers = {k.lower(): v for k, v in resp_headers.items()}

            if status in (301, 302, 303, 307, 308):
                location = low_headers.get("location", "").strip()
                if not location:
                    raise CrossHostRedirectError("Redirect missing Location header")
                resolved = urllib.parse.urljoin(current_url, location)
                try:
                    r_scheme, r_host, r_port, _ = parse_and_validate_origin(resolved)
                except DisallowedHostError as exc:
                    raise CrossHostRedirectError(f"Cross-host redirect blocked: {resolved}") from exc
                if (r_scheme, r_host, r_port) != (scheme, host, port):
                    raise CrossHostRedirectError(
                        f"Cross-host redirect blocked: {host}:{port} -> {r_host}:{r_port}"
                    )
                if hops >= max_hops:
                    raise CrossHostRedirectError("Redirect limit exceeded")
                hops += 1
                current_url = resolved
                continue

            if status == 429:
                retry_after = _parse_retry_after(low_headers.get("retry-after"))
                raise RateLimitedError(f"HTTP 429 from {host}", retry_after=retry_after)

            return HttpResponse(status=status, headers=low_headers, body=body_bytes, url=current_url)

    def _do_single_request(
        self,
        method: str,
        scheme: str,
        host: str,
        port: int,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        if self._transport is not None:
            status, resp_headers, raw = self._transport(method, scheme, host, port, path, headers, body, self.timeout)
            low_headers = {k.lower(): v for k, v in resp_headers.items()}
            if isinstance(raw, (bytes, bytearray)):
                import io
                stream = io.BytesIO(raw)
            else:
                stream = raw
            data = read_bounded_body(
                stream,
                low_headers.get("content-encoding", ""),
                max_decompressed=self.max_decompressed_bytes,
            )
            return int(status), low_headers, data

        conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._ssl_ctx)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            data = read_bounded_body(
                resp,
                resp_headers.get("content-encoding", ""),
                max_decompressed=self.max_decompressed_bytes,
            )
            return int(resp.status), resp_headers, data
        finally:
            conn.close()

    def get_json(self, url: str, *, headers: dict[str, str] | None = None, allow_same_host_redirect: bool = False) -> HttpResponse:
        return self.request("GET", url, headers=headers, allow_same_host_redirect=allow_same_host_redirect)

    def post_json(self, url: str, payload: dict[str, Any], *, headers: dict[str, str] | None = None) -> HttpResponse:
        merged = {"Content-Type": "application/json"}
        if headers:
            merged.update(headers)
        encoded = json.dumps(payload).encode("utf-8")
        return self.request("POST", url, headers=merged, body=encoded, allow_same_host_redirect=False)
