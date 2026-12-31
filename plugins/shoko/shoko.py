"""Shoko Server v3 metadata refiner plugin for Bazarr+ (bazarr.extension.v1).

Pure Python stdlib (no third-party dependencies). Connects only to the
operator-configured Shoko Server v3 URL with an origin-bound API key, caches
authoritative AniDB identifiers inside plugin data_dir, and fails open cleanly
when files are unmapped or Shoko Server is unreachable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.contributions import empty_contributions
from bazarr_plugin_sdk.errors import INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.extension.v1 import KIND_API, ExtensionPlugin

_BUNDLE_DIR = str(Path(__file__).resolve().parent)
if _BUNDLE_DIR not in sys.path:
    sys.path.insert(0, _BUNDLE_DIR)

from shoko_cache import ShokoLookupCache  # noqa: E402

PLUGIN_ID = "shoko"
PLUGIN_VERSION = "1.0.0"
CONTRACT_API = "metadata_refiner.v1"

DEFAULT_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 30
DEFAULT_CACHE_TTL_HOURS = 24
NEGATIVE_CACHE_TTL_SECONDS = 900.0
MAX_RESPONSE_BYTES = 512 * 1024

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

ALLOWED_IDENTIFIER_KEYS = frozenset({
    "series_anidb_id",
    "series_anidb_episode_id",
    "series_anidb_episode_no",
    "series_anidb_season_episode_offset",
    "absolute_episode",
    "imdb_id",
    "tvdb_id",
    "tmdb_id",
})


class ShokoHttpError(Exception):
    """Sanitized HTTP error from Shoko Server (never includes API keys)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def normalize_server_url(raw_url: str | None) -> str:
    """Validate and normalize the operator-configured Shoko Server base URL."""
    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("Server URL is required.")
    if _CONTROL_CHAR_RE.search(url):
        raise ValueError("Server URL contains invalid control characters.")
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Server URL must start with http:// or https://.")
    if not parsed.hostname:
        raise ValueError("Server URL must include a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Server URL must not embed credentials; use the API Key field.")
    if parsed.query or parsed.fragment:
        raise ValueError("Server URL must not include query parameters or fragments.")
    path = parsed.path.rstrip("/")
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return f"{scheme}://{netloc}{path}"


def parse_path_mappings(raw: str | None) -> list[tuple[str, str]]:
    """Parse newline- or semicolon-separated `from=to` path prefix pairs."""
    text = str(raw or "").strip()
    if not text:
        return []
    pairs: list[tuple[str, str]] = []
    for chunk in re.split(r"[\r\n;]+", text):
        item = chunk.strip()
        if not item or "=" not in item:
            continue
        left, right = item.split("=", 1)
        src = left.strip().replace("\\", "/").rstrip("/")
        dst = right.strip().replace("\\", "/").rstrip("/")
        if src and dst:
            pairs.append((src, dst))
    return pairs


def build_lookup_suffixes(
    *,
    path: str | None = None,
    filename: str | None = None,
    path_mappings: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Build ordered, safe path suffixes for Shoko `/api/v3/File/PathEndsWith/{path}`."""
    raw_path = str(path or "").strip().replace("\\", "/")
    raw_name = str(filename or "").strip().replace("\\", "/")
    if raw_name and "/" in raw_name:
        raw_name = raw_name.rsplit("/", 1)[-1]

    mapped_path = raw_path
    if mapped_path and path_mappings:
        for src, dst in path_mappings:
            if mapped_path == src or mapped_path.startswith(src + "/"):
                mapped_path = dst + mapped_path[len(src):]
                break

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        cleaned = val.strip().strip("/")
        if not cleaned or _CONTROL_CHAR_RE.search(cleaned):
            return
        parts = [p for p in cleaned.split("/") if p and p not in (".", "..")]
        if not parts:
            return
        joined = "/".join(parts)
        if joined not in seen:
            seen.add(joined)
            candidates.append(joined)

    for p in (mapped_path, raw_path):
        if not p:
            continue
        parts = [seg for seg in p.split("/") if seg and seg not in (".", "..")]
        if len(parts) >= 2:
            _add("/".join(parts[-2:]))
        if parts:
            _add(parts[-1])
    if raw_name:
        _add(raw_name)
    return candidates


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject cross-origin redirects so the Shoko apikey header never leaks."""

    def __init__(self, expected_origin: tuple[str, str, int]) -> None:
        super().__init__()
        self._expected_origin = expected_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if _origin_tuple(resolved) != self._expected_origin:
            raise ShokoHttpError(code, "Blocked cross-origin redirect from Shoko Server.")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _default_http_get_json(
    base_url: str,
    endpoint_path: str,
    *,
    api_key: str,
    timeout: float,
) -> Any:
    url = f"{base_url}{endpoint_path}"
    expected_origin = _origin_tuple(base_url)
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "User-Agent": f"BazarrPlus-ShokoPlugin/{PLUGIN_VERSION}",
            **({"apikey": api_key} if api_key else {}),
        },
    )
    opener = urllib.request.build_opener(_SameOriginRedirectHandler(expected_origin))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ShokoHttpError(502, "Shoko Server response exceeded size limit.")
            if not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ShokoHttpError(502, f"Invalid JSON from Shoko Server: {exc}") from exc
    except ShokoHttpError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 500) or 500)
        if status in (401, 403):
            raise ShokoHttpError(status, "Shoko Server rejected the API key.") from None
        if status == 404:
            raise ShokoHttpError(404, "Shoko Server resource not found.") from None
        raise ShokoHttpError(status, f"Shoko Server returned HTTP {status}.") from None
    except urllib.error.URLError:
        raise ShokoHttpError(503, "Could not reach Shoko Server.") from None
    except TimeoutError:
        raise ShokoHttpError(504, "Shoko Server request timed out.") from None


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _extract_from_file_record(
    record: Mapping[str, Any],
    *,
    requested_season: int | None = None,
    requested_episode: int | None = None,
    fetch_episode_anidb: Callable[[int], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Extract normalized allowlisted identifiers from one Shoko v3 File object."""
    xrefs = record.get("SeriesIDs")
    if not isinstance(xrefs, list) or not xrefs:
        xrefs = record.get("CrossReferences")
    if not isinstance(xrefs, list) or not xrefs:
        return {}

    anidb_series_id: int | None = None
    anidb_ep_id: int | None = None
    anidb_ep_no: int | None = None
    anidb_ep_type: str = ""
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    shoko_ep_id: int | None = None

    for xref in xrefs:
        if not isinstance(xref, Mapping):
            continue
        series_id_block = xref.get("SeriesID") if isinstance(xref.get("SeriesID"), Mapping) else xref.get("Series")
        if isinstance(series_id_block, Mapping):
            anidb_series_id = anidb_series_id or _pos_int(series_id_block.get("AniDB"))
            tvdb_list = series_id_block.get("TvDB") or series_id_block.get("TVDB")
            if isinstance(tvdb_list, list) and tvdb_list:
                tvdb_id = tvdb_id or _pos_int(tvdb_list[0])
            else:
                tvdb_id = tvdb_id or _pos_int(tvdb_list)
            tmdb_block = series_id_block.get("TMDB")
            if isinstance(tmdb_block, Mapping):
                shows = tmdb_block.get("Show") or tmdb_block.get("Movie")
                if isinstance(shows, list) and shows:
                    tmdb_id = tmdb_id or _pos_int(shows[0])
            elif isinstance(tmdb_block, list) and tmdb_block:
                tmdb_id = tmdb_id or _pos_int(tmdb_block[0])
            else:
                tmdb_id = tmdb_id or _pos_int(tmdb_block)

        ep_entries = xref.get("EpisodeIDs")
        if not isinstance(ep_entries, list) or not ep_entries:
            ep_entries = xref.get("Episodes")
        if isinstance(ep_entries, list):
            chosen: Mapping[str, Any] | None = None
            for ep in ep_entries:
                if not isinstance(ep, Mapping):
                    continue
                if chosen is None:
                    chosen = ep
                # Prefer the episode matching requested_episode when a multi-episode file is mapped.
                ep_num = _pos_int(
                    ep.get("EpisodeNumber")
                    or (ep.get("AniDB") if isinstance(ep.get("AniDB"), Mapping) else {}).get("EpisodeNumber")
                )
                if requested_episode and ep_num == requested_episode:
                    chosen = ep
                    break
            if chosen is not None:
                anidb_block = chosen.get("AniDB")
                if isinstance(anidb_block, Mapping):
                    anidb_ep_id = anidb_ep_id or _pos_int(anidb_block.get("ID"))
                    anidb_ep_no = anidb_ep_no or _pos_int(anidb_block.get("EpisodeNumber"))
                    anidb_ep_type = str(anidb_block.get("Type") or anidb_ep_type)
                else:
                    anidb_ep_id = anidb_ep_id or _pos_int(anidb_block)
                anidb_ep_no = anidb_ep_no or _pos_int(chosen.get("EpisodeNumber"))
                anidb_ep_type = str(chosen.get("Type") or anidb_ep_type)
                shoko_ep_id = shoko_ep_id or _pos_int(chosen.get("ID"))
        if anidb_series_id:
            break

    # Also support top-level inline AniDB block when Shoko returns `includeDataFrom=AniDB`.
    top_anidb = record.get("AniDB")
    if isinstance(top_anidb, Mapping):
        anidb_series_id = anidb_series_id or _pos_int(top_anidb.get("AnimeID") or top_anidb.get("SeriesID"))
        anidb_ep_id = anidb_ep_id or _pos_int(top_anidb.get("EpisodeID"))
        anidb_ep_no = anidb_ep_no or _pos_int(top_anidb.get("EpisodeNumber"))
        anidb_ep_type = str(top_anidb.get("Type") or anidb_ep_type)

    # If we got a Shoko internal episode ID but still lack AniDB episode number/type, fetch `/api/v3/Episode/{id}/AniDB`.
    if shoko_ep_id and (anidb_ep_no is None or not anidb_ep_type) and fetch_episode_anidb is not None:
        ep_detail = fetch_episode_anidb(shoko_ep_id)
        if isinstance(ep_detail, Mapping):
            anidb_ep_id = anidb_ep_id or _pos_int(ep_detail.get("ID"))
            anidb_ep_no = anidb_ep_no or _pos_int(ep_detail.get("EpisodeNumber"))
            anidb_ep_type = str(ep_detail.get("Type") or anidb_ep_type)
            anidb_series_id = anidb_series_id or _pos_int(ep_detail.get("AnimeID"))

    out: dict[str, Any] = {}
    if anidb_series_id:
        out["series_anidb_id"] = anidb_series_id
    if anidb_ep_id:
        out["series_anidb_episode_id"] = anidb_ep_id
    if anidb_ep_no:
        out["series_anidb_episode_no"] = anidb_ep_no

    is_special = (
        (requested_season is not None and requested_season == 0)
        or anidb_ep_type.strip().lower() in ("special", "credits", "trailer", "parody", "other")
    )
    if not is_special and anidb_ep_no:
        if requested_episode and requested_episode > anidb_ep_no:
            out["series_anidb_season_episode_offset"] = requested_episode - anidb_ep_no
        else:
            out["series_anidb_season_episode_offset"] = 0
            out["absolute_episode"] = anidb_ep_no

    if tvdb_id:
        out["tvdb_id"] = tvdb_id
    if tmdb_id:
        out["tmdb_id"] = tmdb_id

    return {k: v for k, v in out.items() if k in ALLOWED_IDENTIFIER_KEYS}


class ShokoPlugin(ExtensionPlugin):
    """Optional Shoko Server v3 metadata refiner extension plugin."""

    kind_apis = (KIND_API,)
    max_in_flight = 4

    def __init__(
        self,
        *,
        http_get_json: Callable[..., Any] | None = None,
    ) -> None:
        self._http_get_json = http_get_json or _default_http_get_json
        self._caches: dict[str, ShokoLookupCache] = {}

    def _get_cache(self, ctx: PluginContext | None) -> ShokoLookupCache | None:
        data_dir = getattr(ctx, "data_dir", None) if ctx is not None else None
        if not data_dir:
            return None
        key = str(Path(data_dir).resolve())
        cache = self._caches.get(key)
        if cache is None:
            cache = ShokoLookupCache(key)
            self._caches[key] = cache
        return cache

    @staticmethod
    def _normalize_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
        cfg = dict(config or {})
        raw_url = str(cfg.get("server_url") or "").strip()
        try:
            timeout = int(cfg.get("request_timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT_SECONDS
        timeout = max(1, min(MAX_TIMEOUT_SECONDS, timeout))
        try:
            ttl_hours = int(cfg.get("cache_ttl_hours") or DEFAULT_CACHE_TTL_HOURS)
        except (TypeError, ValueError):
            ttl_hours = DEFAULT_CACHE_TTL_HOURS
        ttl_hours = max(1, min(720, ttl_hours))
        return {
            "server_url": raw_url,
            "path_mappings": parse_path_mappings(cfg.get("path_mappings")),
            "request_timeout_seconds": timeout,
            "cache_ttl_seconds": float(ttl_hours) * 3600.0,
        }

    def describe(self) -> dict[str, Any]:
        return {
            "id": PLUGIN_ID,
            "name": "Shoko Server",
            "version": PLUGIN_VERSION,
            "kind_api": KIND_API,
            "provides": [CONTRACT_API],
            "allowed_identifier_keys": sorted(ALLOWED_IDENTIFIER_KEYS),
        }

    def contributions(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        del config
        return empty_contributions()

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        del ctx
        raw_url = str((config or {}).get("server_url") or "").strip()
        if raw_url:
            try:
                normalize_server_url(raw_url)
            except ValueError as exc:
                return {"ok": False, "errors": {"server_url": str(exc)}}
        return {"ok": True}

    def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        del ctx
        norm = self._normalize_config(config)
        try:
            base_url = normalize_server_url(norm["server_url"])
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        api_key = str((secrets or {}).get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "message": "Shoko Server API key is required."}
        timeout = float(norm["request_timeout_seconds"])
        try:
            version_info = self._http_get_json(
                base_url,
                "/api/v3/Init/Version",
                api_key=api_key,
                timeout=timeout,
            )
            # Verify API key against an authenticated v3 endpoint.
            self._http_get_json(
                base_url,
                "/api/v3/Dashboard/Stats",
                api_key=api_key,
                timeout=timeout,
            )
        except ShokoHttpError as exc:
            return {"ok": False, "status": exc.status, "message": exc.message}

        server_ver = ""
        if isinstance(version_info, Mapping):
            server_block = version_info.get("Server")
            if isinstance(server_block, Mapping):
                server_ver = str(server_block.get("Version") or "")
            else:
                server_ver = str(version_info.get("Version") or "")
        label = f"Shoko Server {server_ver}".strip() if server_ver else "Shoko Server"
        return {
            "ok": True,
            "version": server_ver or None,
            "message": f"Connected to {label}.",
        }

    def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        req = dict(request or {})
        op = str(req.get("op") or "refine").strip().lower()
        config = req.get("config") if isinstance(req.get("config"), Mapping) else {}
        secrets = req.get("secrets") if isinstance(req.get("secrets"), Mapping) else {}

        if op == "test":
            return self.test(dict(config), dict(secrets), ctx)
        if op == "refine":
            return self.refine(req, dict(config), dict(secrets), ctx)
        if op == "clear_cache":
            return self.clear_cache(ctx)
        if op == "status":
            return self.status(ctx)
        raise PluginError(INVALID_CONFIG, f"Unsupported shoko op '{op}'.")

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
        del target
        act = str(action or "test").strip().lower()
        req = dict(params or {})
        if act == "test":
            return self.test(config or {}, secrets or {}, ctx)
        if act == "clear_cache":
            return self.clear_cache(ctx)
        if act == "status":
            return self.status(ctx)
        if act == "refine":
            return self.refine(req, config or {}, secrets or {}, ctx)
        raise PluginError(INVALID_CONFIG, f"Unsupported shoko action '{act}'.")

    def clear_cache(self, ctx: PluginContext | None) -> dict[str, Any]:
        cache = self._get_cache(ctx)
        if cache is None:
            return {"ok": True, "cleared": 0}
        removed = cache.clear()
        return {"ok": True, "cleared": removed, "message": f"Cleared {removed} cached Shoko lookups."}

    def status(self, ctx: PluginContext | None) -> dict[str, Any]:
        cache = self._get_cache(ctx)
        stats = cache.stats() if cache is not None else {"total_entries": 0, "active_entries": 0}
        return {"ok": True, "id": PLUGIN_ID, "version": PLUGIN_VERSION, "cache": stats}

    def refine(
        self,
        request: Mapping[str, Any],
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        ctx: PluginContext | None,
    ) -> dict[str, Any]:
        """Resolve authoritative AniDB identifiers for one episode/series/movie via Shoko v3."""
        norm = self._normalize_config(config)
        try:
            base_url = normalize_server_url(norm["server_url"])
        except ValueError as exc:
            return {"ok": False, "matched": False, "error": str(exc), "identifiers": {}}
        api_key = str((secrets or {}).get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "matched": False, "error": "API key is not configured.", "identifiers": {}}

        media = request.get("media") if isinstance(request.get("media"), Mapping) else request
        path = str(media.get("path") or "").strip()
        filename = str(media.get("filename") or "").strip()
        if not filename and path:
            filename = os.path.basename(path.replace("\\", "/"))
        raw_season = media.get("season")
        requested_season = int(raw_season) if isinstance(raw_season, int) and not isinstance(raw_season, bool) else None
        requested_episode = _pos_int(media.get("episode"))

        suffixes = build_lookup_suffixes(
            path=path,
            filename=filename,
            path_mappings=norm["path_mappings"],
        )
        if not suffixes:
            return {"ok": True, "matched": False, "cached": False, "identifiers": {}}

        cache_key = hashlib.sha256(
            json.dumps(
                {
                    "origin": base_url,
                    "suffixes": suffixes,
                    "season": requested_season,
                    "episode": requested_episode,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        cache = self._get_cache(ctx)
        if cache is not None:
            cached = cache.get(cache_key)
            if cached is not None:
                return {
                    "ok": True,
                    "matched": bool(cached["matched"]),
                    "cached": True,
                    "identifiers": dict(cached["identifiers"]),
                }

        timeout = float(norm["request_timeout_seconds"])

        def _fetch_episode_anidb(shoko_ep_id: int) -> Mapping[str, Any] | None:
            try:
                res = self._http_get_json(
                    base_url,
                    f"/api/v3/Episode/{shoko_ep_id}/AniDB",
                    api_key=api_key,
                    timeout=timeout,
                )
                return res if isinstance(res, Mapping) else None
            except ShokoHttpError:
                return None

        identifiers: dict[str, Any] = {}
        try:
            for suffix in suffixes:
                encoded = urllib.parse.quote(suffix, safe="/")
                try:
                    payload = self._http_get_json(
                        base_url,
                        f"/api/v3/File/PathEndsWith/{encoded}?includeXRefs=true",
                        api_key=api_key,
                        timeout=timeout,
                    )
                except ShokoHttpError as exc:
                    if exc.status == 404:
                        continue
                    raise
                records = payload if isinstance(payload, list) else (
                    payload.get("List") if isinstance(payload, Mapping) and isinstance(payload.get("List"), list) else []
                )
                for rec in records:
                    if not isinstance(rec, Mapping):
                        continue
                    extracted = _extract_from_file_record(
                        rec,
                        requested_season=requested_season,
                        requested_episode=requested_episode,
                        fetch_episode_anidb=_fetch_episode_anidb,
                    )
                    if extracted.get("series_anidb_id"):
                        identifiers = extracted
                        break
                if identifiers:
                    break
        except ShokoHttpError as exc:
            # Never cache auth or transient network errors so recovery is immediate.
            return {
                "ok": False,
                "matched": False,
                "cached": False,
                "status": exc.status,
                "error": exc.message,
                "identifiers": {},
            }

        matched = bool(identifiers)
        if cache is not None:
            cache.put(
                cache_key,
                matched=matched,
                identifiers=identifiers,
                ttl_seconds=norm["cache_ttl_seconds"] if matched else NEGATIVE_CACHE_TTL_SECONDS,
            )

        return {
            "ok": True,
            "matched": matched,
            "cached": False,
            "identifiers": identifiers,
        }
