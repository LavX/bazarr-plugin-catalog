#!/usr/bin/env python3
"""Update plugin manifests in response to upstream release dispatch events."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import expand_wheel_hashes  # noqa: E402
from sdk import cli  # noqa: E402

_SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_DIGEST_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
_AI_TRANSLATOR_PACKAGE = "lavx-ai-subtitle-translator"
_AI_HARNESS_IMAGE = "ghcr.io/lavx/bazarr-ai-harness"
_GLUETUN_IMAGE = "qmcgaw/gluetun"
_SERVICE_IMAGE_TARGETS = {
    "bazarr-ai-harness": ("ai_harness", _AI_HARNESS_IMAGE),
    "ai_harness": ("ai_harness", _AI_HARNESS_IMAGE),
    "gluetun": ("gluetun_daemon", _GLUETUN_IMAGE),
    "gluetun_daemon": ("gluetun_daemon", _GLUETUN_IMAGE),
}
_BACKEND_ENDPOINTS = {
    "anthropic": ["https://api.anthropic.com:443"],
    "gemini": ["https://generativelanguage.googleapis.com:443"],
    "openrouter": ["https://openrouter.ai:443"],
}


class BumpError(Exception):
    """Raised when an auto-bump payload or upstream artifact cannot be applied safely."""


def _fetch_json(url: str, *, retries: int = 4, delay: float = 5.0) -> Any:
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bazarr-plugin-catalog-auto-bump"})
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in (404, 429, 500, 502, 503, 504) or attempt == retries - 1:
                raise BumpError(f"HTTP {exc.code} fetching {url}") from exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == retries - 1:
                raise BumpError(f"failed fetching {url}: {exc}") from exc
        time.sleep(delay * (attempt + 1))
    raise BumpError(f"failed fetching {url}: {last_exc}")


def _convert_field(field: dict[str, Any]) -> dict[str, Any]:
    out = dict(field)
    if out.get("type") == "live_choice":
        out["type"] = "options"
    show_when = out.pop("show_when", None)
    if isinstance(show_when, dict):
        converted_show = dict(show_when)
        if "field" in converted_show and "key" not in converted_show:
            converted_show["key"] = converted_show.pop("field")
        out["show_if"] = converted_show
    elif show_when is not None:
        out["show_if"] = show_when
    if isinstance(out.get("choices"), list):
        converted_choices = []
        for choice in out["choices"]:
            if isinstance(choice, dict):
                item = dict(choice)
                if "fills" in item:
                    item["sets"] = item.pop("fills")
                converted_choices.append(item)
            else:
                converted_choices.append(choice)
        out["choices"] = converted_choices
    if out.get("key") == "provider_order" and out.get("type") in ("orderable_list", "list"):
        out["type"] = "list"
        out.setdefault("max_items", 20)
        out.setdefault("forbidden_if", {"equals": "smartfast", "key": "routing"})
        if not out.get("help"):
            out["help"] = (
                "Enter providers in the order you want OpenRouter to try them. "
                "Clear the list before switching to SmartFast."
            )
    return out


def convert_settings_document(raw_settings: dict[str, Any]) -> tuple[int, dict[str, Any], list[str]]:
    """Convert ``catalog/ai_translator.settings.json`` to schema-2 ``settings`` and ``endpoints``."""
    settings_version = int(raw_settings["settings_version"])
    backend_types: dict[str, Any] = {}
    for backend_id, backend_def in raw_settings.get("backend_types", {}).items():
        fields = [_convert_field(item) for item in backend_def.get("connection", [])]
        entry: dict[str, Any] = {
            "label": backend_def["name"],
            "fields": fields,
        }
        if backend_id in _BACKEND_ENDPOINTS:
            entry["endpoints"] = list(_BACKEND_ENDPOINTS[backend_id])
        backend_types[backend_id] = entry

    settings = {
        "fields": [_convert_field(item) for item in raw_settings.get("engine", [])],
        "backend_types": backend_types,
    }
    endpoints = []
    for host in raw_settings.get("endpoints", []):
        if host.startswith(("http://", "https://")):
            endpoints.append(host)
        else:
            endpoints.append(f"https://{host}:443")
    return settings_version, settings, sorted(set(endpoints))


def _pin_wheel_hashes(requirements: list[dict[str, Any]], package_name: str, version: str, fetcher) -> None:
    data = fetcher(package_name, version)
    files = data.get("urls") or []
    wheels = [entry for entry in files if entry.get("filename", "").endswith(".whl")]
    if not wheels:
        raise BumpError(f"{package_name}=={version} has no published wheels on PyPI")
    if expand_wheel_hashes.is_target(files):
        selected = expand_wheel_hashes.select(files)
        hashes = sorted("sha256:" + digest for digest in selected.values())
    else:
        hashes = sorted(
            "sha256:" + entry["digests"]["sha256"]
            for entry in wheels
            if (entry.get("digests") or {}).get("sha256")
        )
    if not hashes:
        raise BumpError(f"no sha256 wheel hashes found for {package_name}=={version}")

    for req in requirements:
        if req.get("name") == package_name:
            req["version"] = version
            req["hashes"] = hashes
            break
    else:
        requirements.append({"name": package_name, "version": version, "hashes": hashes})

    for req in requirements:
        if req.get("name") == package_name:
            continue
        dep_name, dep_ver = req["name"], req["version"]
        dep_data = fetcher(dep_name, dep_ver)
        dep_files = dep_data.get("urls") or []
        if expand_wheel_hashes.is_target(dep_files):
            selected = expand_wheel_hashes.select(dep_files)
            if selected:
                req["hashes"] = sorted({"sha256:" + d for d in selected.values()} | set(req.get("hashes", [])))


def bump_ai_translator(
    root: Path,
    payload: dict[str, Any],
    *,
    pypi_fetcher=None,
    settings_fetcher=None,
) -> dict[str, Any]:
    """Apply an ``ai_translator`` release payload cleanly."""
    plugin = payload.get("plugin") or "ai_translator"
    if plugin != "ai_translator":
        raise BumpError(f"unsupported plugin for plugin-release: {plugin!r}")
    version = str(payload.get("version") or "").strip().lstrip("v")
    if not _SEMVER_RE.fullmatch(version):
        raise BumpError(f"invalid semantic version: {version!r}")

    plugin_dir = root / "plugins" / "ai_translator"
    manifest_path = plugin_dir / "plugin.json"
    manifest = cli.read_json(manifest_path)

    if pypi_fetcher is None:
        pypi_fetcher = lambda name, ver: _fetch_json(  # noqa: E731
            f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(ver)}/json"
        )
    if settings_fetcher is None:
        ref = str(payload.get("sha") or payload.get("tag") or "main").strip()
        settings_url = (
            f"https://raw.githubusercontent.com/LavX/ai-subtitle-translator/"
            f"{urllib.parse.quote(ref, safe='')}/catalog/ai_translator.settings.json"
        )
        settings_fetcher = lambda: _fetch_json(settings_url, retries=2, delay=2.0)  # noqa: E731

    reqs = manifest.setdefault("dependencies", {}).setdefault("requirements", [])
    _pin_wheel_hashes(reqs, _AI_TRANSLATOR_PACKAGE, version, pypi_fetcher)

    raw_settings = settings_fetcher()
    if isinstance(raw_settings, dict) and "backend_types" in raw_settings:
        s_ver, settings, endpoints = convert_settings_document(raw_settings)
        manifest["settings_version"] = s_ver
        manifest["settings"] = settings
        manifest["endpoints"] = endpoints

    already_current = (
        manifest.get("version") == version
        and json.dumps(manifest, sort_keys=True) == json.dumps(cli.read_json(manifest_path), sort_keys=True)
    )
    if already_current:
        return {"changed": False, "plugin": "ai_translator", "version": version}

    manifest["version"] = version
    manifest_path.write_text(cli.dump_json(manifest), encoding="utf-8")
    refreshed = cli.refresh_plugin_manifest(plugin_dir)
    manifest_path.write_text(cli.dump_json(refreshed), encoding="utf-8")

    catalog = cli.build_catalog(root)
    (root / "catalog.json").write_text(cli.dump_json(catalog), encoding="utf-8")
    cli.validate_catalog(root)
    return {
        "changed": True,
        "plugin": "ai_translator",
        "version": version,
        "branch": f"auto-bump/ai_translator-{version}",
        "title": f"chore(catalog): bump ai_translator to {version}",
        "body": f"Automated bump for `ai_translator` `{version}` (`{_AI_TRANSLATOR_PACKAGE}=={version}`).",
    }


def _next_service_version(current_version: str, tag: str | None) -> str:
    if tag:
        clean = tag.strip()
        match = _SEMVER_RE.fullmatch(clean)
        if match and clean.startswith("v"):
            return clean.lstrip("v")
    match = _SEMVER_RE.fullmatch(current_version)
    if not match:
        raise BumpError(f"cannot increment non-semver version {current_version!r}")
    return f"{match.group('major')}.{match.group('minor')}.{int(match.group('patch')) + 1}"


def bump_service_image(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply an OCI index digest release payload for a managed service plugin."""
    service = str(payload.get("service") or payload.get("plugin") or "bazarr-ai-harness").strip()
    target = _SERVICE_IMAGE_TARGETS.get(service)
    if target is None:
        raise BumpError(f"unsupported service for service-image-release: {service!r}")
    plugin_id, expected_image = target
    image = str(payload.get("image") or expected_image).strip()
    if image != expected_image:
        raise BumpError(f"unexpected {plugin_id} image: {image!r}")
    digest = str(payload.get("digest") or "").strip()
    if not _DIGEST_RE.fullmatch(digest):
        raise BumpError(f"digest must match sha256:<64 hex>: {digest!r}")

    plugin_dir = root / "plugins" / plugin_id
    manifest_path = plugin_dir / "plugin.json"
    manifest = cli.read_json(manifest_path)
    runtime = manifest.setdefault("runtime", {})
    if runtime.get("image") == image and runtime.get("index_digest") == digest:
        return {"changed": False, "plugin": plugin_id, "digest": digest}

    new_version = _next_service_version(str(manifest["version"]), payload.get("tag"))
    runtime["image"] = image
    runtime["index_digest"] = digest
    manifest["version"] = new_version
    manifest_path.write_text(cli.dump_json(manifest), encoding="utf-8")
    refreshed = cli.refresh_plugin_manifest(plugin_dir)
    manifest_path.write_text(cli.dump_json(refreshed), encoding="utf-8")

    catalog = cli.build_catalog(root)
    (root / "catalog.json").write_text(cli.dump_json(catalog), encoding="utf-8")
    cli.validate_catalog(root)
    short_digest = digest.removeprefix("sha256:")[:12]
    return {
        "changed": True,
        "plugin": plugin_id,
        "version": new_version,
        "digest": digest,
        "branch": f"auto-bump/{plugin_id}-{short_digest}",
        "title": f"chore(catalog): bump {plugin_id} to {new_version} ({short_digest})",
        "body": (
            f"Automated OCI index digest update for `{plugin_id}` `{new_version}`.\n\n"
            f"- Image: `{image}@{digest}`"
        ),
    }


def bump_ai_harness(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Apply a ``bazarr-ai-harness`` OCI index digest release payload."""
    return bump_service_image(root, payload)


def apply_event(
    root: Path,
    event_type: str,
    payload: dict[str, Any],
    *,
    pypi_fetcher=None,
    settings_fetcher=None,
) -> dict[str, Any]:
    if event_type == "plugin-release":
        return bump_ai_translator(
            root,
            payload,
            pypi_fetcher=pypi_fetcher,
            settings_fetcher=settings_fetcher,
        )
    if event_type == "service-image-release":
        return bump_service_image(root, payload)
    raise BumpError(f"unsupported dispatch event type: {event_type!r}")


def _write_github_output(path: Path, result: dict[str, Any]) -> None:
    lines = [f"changed={'true' if result.get('changed') else 'false'}"]
    for key in ("plugin", "version", "digest", "branch", "title", "body"):
        if key in result and result[key] is not None:
            val = str(result[key]).replace("%", "%25").replace("\r", "").replace("\n", "%0A")
            lines.append(f"{key}={val}")
    with path.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--event-type", required=True, choices=("plugin-release", "service-image-release"))
    parser.add_argument("--payload-json", default="{}")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.payload_json)
        if not isinstance(payload, dict):
            raise BumpError("--payload-json must be a JSON object")
        result = apply_event(args.root.resolve(), args.event_type, payload)
    except (ValueError, BumpError, cli.CatalogError) as exc:
        print(f"auto-bump error: {exc}", file=sys.stderr)
        return 1
    if args.github_output is not None:
        _write_github_output(args.github_output, result)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
