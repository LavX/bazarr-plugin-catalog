"""NFO Folder Source: enumerates local video files and Kodi/Jellyfin .nfo sidecar metadata."""

from __future__ import annotations

import asyncio
import hashlib
import os
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bazarr_plugin_sdk.context import PluginContext
from bazarr_plugin_sdk.errors import INVALID_CONFIG, PluginError
from bazarr_plugin_sdk.media_source.v1 import MediaSourcePlugin

VIDEO_EXTENSIONS = frozenset({".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov"})


def _parse_roots(raw: Any) -> list[Path]:
    if isinstance(raw, list):
        entries = [str(item).strip() for item in raw if str(item).strip()]
    else:
        entries = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    return [Path(entry) for entry in entries]


def _read_nfo_metadata(video_path: Path) -> dict[str, Any]:
    nfo_path = video_path.with_suffix(".nfo")
    if not nfo_path.is_file() or nfo_path.is_symlink():
        return {}
    try:
        raw = nfo_path.read_bytes()[:262_144]
        root = ET.fromstring(raw)  # noqa: S314
    except Exception:
        return {}
    tag = root.tag.lower()
    meta: dict[str, Any] = {}
    if tag == "episodedetails":
        meta["media_type"] = "episode"
    elif tag == "movie":
        meta["media_type"] = "movie"
    for field in ("title", "showtitle", "year", "imdbid", "tmdbid", "season", "episode"):
        elem = root.find(field)
        if elem is not None and elem.text and elem.text.strip():
            meta[field] = elem.text.strip()
    return meta


def _scan_root(root: Path, *, limit: int) -> list[dict[str, Any]]:
    resolved_root = root.resolve()
    items: list[dict[str, Any]] = []
    for dirpath, _dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current_dir = Path(dirpath).resolve()
        if current_dir != resolved_root and resolved_root not in current_dir.parents:
            continue
        for filename in sorted(filenames):
            if len(items) >= limit:
                return items
            candidate = current_dir / filename
            if candidate.is_symlink() or candidate.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            resolved = candidate.resolve()
            if resolved_root not in resolved.parents:
                continue
            meta = _read_nfo_metadata(resolved)
            ext_id = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:24]
            items.append(
                {
                    "external_id": ext_id,
                    "media_type": meta.get("media_type", "movie"),
                    "title": meta.get("title") or resolved.stem,
                    "show_title": meta.get("showtitle"),
                    "year": meta.get("year"),
                    "imdb_id": meta.get("imdbid"),
                    "tmdb_id": meta.get("tmdbid"),
                    "season": meta.get("season"),
                    "episode": meta.get("episode"),
                    "path": str(resolved),
                }
            )
    return items


class NfoFolderSourcePlugin(MediaSourcePlugin):
    """Read-only folder + Kodi/Jellyfin .nfo media source connector plugin."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "nfo_folder_source",
            "media_types": ["movie", "episode"],
            "extensions": sorted(VIDEO_EXTENSIONS),
            "reads_nfo": True,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        cfg = config if isinstance(config, Mapping) else {}
        errors: list[str] = []
        roots = _parse_roots(cfg.get("roots"))
        for root in roots:
            if not root.is_absolute():
                errors.append(f"Media root must be an absolute path: {root}")
        return {"valid": not errors, "errors": errors, "contributions": {}}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        checked = self.validate(config, ctx)
        if not checked["valid"]:
            return {"ok": False, "message": "; ".join(checked["errors"])}
        roots = _parse_roots((config or {}).get("roots"))
        if not roots:
            return {"ok": False, "message": "Add at least one media folder path."}
        missing = await asyncio.to_thread(lambda: [str(root) for root in roots if not root.is_dir()])
        if missing:
            return {"ok": False, "message": f"Folder not found: {', '.join(missing)}"}
        return {"ok": True, "message": f"Verified {len(roots)} readable media folder(s)."}

    async def list_items(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        cfg = request.get("config") if isinstance(request.get("config"), Mapping) else {}
        roots = _parse_roots(request.get("roots", cfg.get("roots")))
        limit = max(1, min(int(request.get("limit") or cfg.get("max_items") or 500), 5000))
        for root in roots:
            if not root.is_absolute():
                raise PluginError(INVALID_CONFIG, f"Media root must be absolute: {root}")

        def _collect() -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for root in roots:
                if not root.is_dir():
                    continue
                remaining = limit - len(found)
                if remaining <= 0:
                    break
                found.extend(_scan_root(root, limit=remaining))
            return found

        items = await asyncio.to_thread(_collect)
        return {"items": items, "total": len(items), "cursor": None}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if action == "test":
            return await self.test(config, secrets, ctx)
        return {"ok": False, "message": f"Unknown action: {action}"}
