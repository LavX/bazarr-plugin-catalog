import argparse
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import host_revocation, released_hosts

SCHEMA_VERSION = 1
CATALOG_NAME = "Bazarr+ Plugin Catalog"
API_VERSION = "bazarr.provider-hub.v1"
EXPECTED_SMOKE_PROVIDER_ID = "smokehub"
DEFAULT_SMOKE_CONFIG = {
    "profile_name": "smoke-profile",
    "api_token": "smoke-secret-token",
}
DEFAULT_SMOKE_VIDEOS = (
    {"kind": "movie", "title": "Smoke Movie"},
    {"kind": "episode", "series": "Smoke Show", "season": 1, "episode": 2},
)
DEFAULT_SMOKE_LANGUAGES = ({"alpha3": "eng", "hi": False, "forced": False},)
EXPECTED_SMOKE_SUBTITLE = """1
00:00:01,000 --> 00:00:02,500
SmokeHub deterministic subtitle.
"""
_HEX_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_HEX_COMMIT_RE = re.compile(r"^[a-f0-9]{40}$")
# The host's dependency rules (provider_hub/manifest.py): a bare distribution name, so no extras such
# as requests[socks], no markers and no URLs, and an exact version.
_DEPENDENCY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_DEPENDENCY_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.!+~-]*")
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CONFIG_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ENTRY_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ALLOWED_MEDIA = {"movie", "episode"}
SUPPORTED_CONFIG_TYPES = {"string", "boolean", "number", "integer"}
DISALLOWED_SCHEMA_KEYS = {"$ref", "oneOf", "anyOf", "allOf", "not", "items"}
SUPPORTED_PYTHON_REQUIRES = ">=3.13,<3.16"
SUPPORTED_PYTHON_VERSIONS = ("3.13", "3.14", "3.15")
SUPPORTED_PYTHON_ABI_TAGS = ("cp313", "cp314", "cp315", "abi3")
SUPPORTED_WHEEL_PLATFORM_TAGS = ("manylinux2014_x86_64", "manylinux2014_aarch64")
WHEEL_COVERAGE_POLICY = (
    "Use a py3-none-any wheel when available. ABI-specific wheels must include "
    "hashes for cp313, cp314, cp315, or a compatible stable-ABI wheel such as "
    "cp311-abi3, on every Bazarr+ platform you support."
)
# Packages that ship ABI/platform-specific wheels and therefore must carry hashes
# for more than one wheel (cp313/cp314/cp315 across manylinux x86_64 and aarch64,
# or a compatible abi3 wheel). A single hash means a pip --require-hashes install
# fails on any worker that resolves a different wheel than the one pinned. Use
# scripts/expand_wheel_hashes.py to regenerate the full set from PyPI.
KNOWN_MULTIWHEEL_PACKAGES = frozenset({
    "aiohttp", "brotli", "Brotli", "cffi", "charset-normalizer", "charset_normalizer",
    "cryptography", "frozenlist", "multidict", "numpy", "propcache", "psutil",
    "pycryptodome", "pycryptodomex", "pydantic-core", "pydantic_core", "pywhispercpp",
    "sherpa-onnx", "sherpa_onnx", "sherpa-onnx-core", "sherpa_onnx_core", "yarl",
})
# Archive libraries must not be bundled: the Bazarr+ host extracts zip/rar/7z members
# itself (see docs/provider-bulk-creation-guide.md "Archive extraction"), so a worker
# never carries py7zz (which has no aarch64 wheel) or another archive backend.
BUNDLED_ARCHIVE_PACKAGES = frozenset({"py7zz", "py7zr", "rarfile"})
# Fields only a schema-2 host understands. Hosts up to 2.7 ignore unknown fields,
# so a providers entry that carries one would install without the behavior it
# asks for. A schema 2 entry cannot ship in this catalog yet.
SCHEMA_2_ONLY_FIELDS = frozenset({
    "id", "kind", "kind_api", "min_host_version", "min_sdk_version", "platforms", "runtime", "settings",
    "settings_version", "requires", "provides", "extends", "permissions", "endpoints", "login",
    "settings_page", "service_spec", "ui",
})


# Schema 2 plugins live under plugins/<id>/plugin.json. Released hosts never read that
# directory: only the signed feed of a 2.8 or later host carries these entries.
PLUGIN_SCHEMA_VERSION = 2
PLUGIN_MANIFEST_FILE = "plugin.json"
# The host writes provider.json into every bundle it stages, so a bundle cannot carry one.
RESERVED_BUNDLE_FILE = "provider.json"
SIGNED_FEED_SCHEMA_VERSION = 2
SIGNED_FEED_CHANNELS = ("main", "beta")
# The revocation list of a branch: a JSON array of entries, read at the repo root. The signed feed
# carries it as the top-level "revocations" field, in the form the host's parser accepts.
REVOCATIONS_FILE = "revocations.json"
REVOCATIONS_MAX_ENTRIES = 2000
REVOCATION_MAX_VERSION = 64
REVOCATION_MAX_REASON = 300
REVOCATION_FIELDS = frozenset({"id", "version", "reason", "revoked_at"})
_REVOCATION_TIMESTAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_PLUGIN_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_PLUGIN_KIND_API_RE = re.compile(r"^bazarr\.(?P<kind>[a-z][a-z0-9_]*)\.v[1-9][0-9]*$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*$")
_OPTION_SLOT_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
_RESERVED_OPTION_SLOTS = frozenset({"constructor", "__proto__", "prototype"})
_SETTING_KEY_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_ENDPOINT_RE = re.compile(
    r"^(?P<scheme>https|http)://"
    r"(?P<host>(?=.{1,253}:)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r":(?P<port>[1-9][0-9]{0,4})$"
)
_SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_BUNDLE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.!+~-]*$")
_PYTHON_TAG_RE = re.compile(r"^(?:cp3[0-9]{1,2}|py3)$")
PLUGIN_PLATFORMS = frozenset({
    "any", "linux-x86_64", "linux-aarch64", "linux-armv7l", "linux-i686",
    "linux-musl-x86_64", "linux-musl-aarch64", "windows-x86_64", "macos-x86_64", "macos-arm64",
})
PLUGIN_RUNTIMES = frozenset({
    ("python", "worker"), ("archive", "worker"), ("archive", "daemon"), ("oci", "daemon"), ("none", "external"),
})
PLUGIN_PERMISSIONS = frozenset(
    {"network", "media_read", "media_write", "data_dir", "binaries", "docker", "interactive_login", "vpn_tunnel"}
)
PLUGIN_LOGIN_KEYS = frozenset({"argv", "flow", "paths"})
PLUGIN_LOGIN_FLOWS = frozenset({"device_code", "paste_code"})
PLUGIN_SETTING_TYPES = frozenset({
    "text", "secret", "number", "integer", "toggle", "choice", "list", "key_list", "orderable_list", "options",
})
PLUGIN_SECRET_FLAG_TYPES = frozenset({"text", "secret", "key_list"})
PLUGIN_BACKEND_HOST_FIELDS = frozenset({"model", "price_input_per_million", "price_output_per_million"})


class CatalogError(Exception):
    pass


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CatalogError(f"missing file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError(f"invalid JSON in {path}: {exc}") from exc


def dump_json(data):
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bundle_sha256(manifest, provider_dir):
    digest = hashlib.sha256()
    for relative_path in sorted(manifest["files"]):
        data = (provider_dir / relative_path).read_bytes()
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def safe_rel_path(path, allow_python=True):
    if not isinstance(path, str) or not path:
        raise CatalogError("paths must be non-empty strings")
    if path.startswith("/") or "\\" in path:
        raise CatalogError(f"unsafe path: {path}")
    parsed = PurePosixPath(path)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise CatalogError(f"unsafe path: {path}")
    if allow_python and parsed.suffix != ".py":
        raise CatalogError(f"only .py files are allowed: {path}")
    return parsed.as_posix()


def discover_provider_dirs(root):
    providers_root = root / "providers"
    if not providers_root.is_dir():
        return []
    return sorted(path for path in providers_root.iterdir() if (path / "provider.json").is_file())


def validate_dependency_lock(manifest_path, dependencies):
    if not isinstance(dependencies, dict):
        raise CatalogError(f"{manifest_path} dependencies must be an object")
    requirements = dependencies.get("requirements", [])
    if not isinstance(requirements, list):
        raise CatalogError(f"{manifest_path} dependencies.requirements must be a list")
    for requirement in requirements:
        if not isinstance(requirement, dict):
            raise CatalogError(f"{manifest_path} dependency must be an object")
        name = requirement.get("name")
        version = requirement.get("version")
        hashes = requirement.get("hashes")
        if not isinstance(name, str) or not _DEPENDENCY_NAME_RE.fullmatch(name):
            raise CatalogError(f"{manifest_path} dependency has unsafe name: {name!r}")
        if not isinstance(version, str) or not _DEPENDENCY_VERSION_RE.fullmatch(version):
            raise CatalogError(f"{manifest_path} dependency {name} must be pinned to an exact version")
        if not isinstance(hashes, list) or not hashes:
            raise CatalogError(f"{manifest_path} dependency {name} needs hashes")
        for digest in hashes:
            if not isinstance(digest, str) or not digest.startswith("sha256:") or not _HEX_SHA256_RE.match(digest[7:]):
                raise CatalogError(f"{manifest_path} dependency {name} has invalid hash")
        if re.sub(r"[-_.]+", "-", name).lower() in BUNDLED_ARCHIVE_PACKAGES:
            # Compare PEP 503 normalized names so a different casing/separator (Py7zz,
            # RarFile, py_7zz) cannot smuggle a banned archive library past the gate.
            raise CatalogError(
                f"{manifest_path} must not bundle archive library {name}; the Bazarr+ host "
                f"extracts zip/rar/7z members (return an archive_b64 download payload)"
            )
        if name in KNOWN_MULTIWHEEL_PACKAGES and len(hashes) < 2:
            raise CatalogError(
                f"{manifest_path} dependency {name} ships ABI-specific wheels but pins only "
                f"{len(hashes)} hash; include the cp313/cp314/cp315 manylinux x86_64+aarch64 "
                f"(or abi3) wheel hashes (run scripts/expand_wheel_hashes.py)"
            )


def validate_config_schema(manifest_path, config_schema, secret_fields):
    if config_schema.get("type") != "object":
        raise CatalogError(f"{manifest_path} config_schema.type must be object")
    if any(key in config_schema for key in DISALLOWED_SCHEMA_KEYS):
        raise CatalogError(f"{manifest_path} config_schema contains unsupported composition keys")

    properties = config_schema.get("properties", {})
    if not isinstance(properties, dict):
        raise CatalogError(f"{manifest_path} config_schema.properties must be an object")

    required = config_schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise CatalogError(f"{manifest_path} config_schema.required must be a string list")

    for key, field in properties.items():
        if not isinstance(key, str) or not _CONFIG_KEY_RE.match(key):
            raise CatalogError(f"{manifest_path} config key is invalid: {key}")
        if not isinstance(field, dict):
            raise CatalogError(f"{manifest_path} config field {key} must be an object")
        if any(item in field for item in DISALLOWED_SCHEMA_KEYS | {"properties"}):
            raise CatalogError(f"{manifest_path} config field {key} contains unsupported nested schema")
        field_type = field.get("type")
        if field_type not in SUPPORTED_CONFIG_TYPES:
            raise CatalogError(f"{manifest_path} config field {key} has unsupported type")
        enum = field.get("enum")
        if enum is not None:
            if not isinstance(enum, list) or not enum:
                raise CatalogError(f"{manifest_path} config field {key} enum must be a non-empty list")
            if any(not isinstance(item, (str, int, float, bool)) for item in enum):
                raise CatalogError(f"{manifest_path} config field {key} enum must use scalar values")

    for key in required:
        if key not in properties:
            raise CatalogError(f"{manifest_path} required config field is not declared: {key}")

    for key in secret_fields:
        field = properties.get(key)
        if field is None:
            raise CatalogError(f"{manifest_path} secret field is not declared in config_schema: {key}")
        if field.get("type") != "string":
            raise CatalogError(f"{manifest_path} secret field must be a string: {key}")


def validate_manifest(root, provider_dir, seen_ids):
    manifest_path = provider_dir / "provider.json"
    manifest = read_json(manifest_path)

    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise CatalogError(f"{manifest_path} schema_version must be {SCHEMA_VERSION}")
    newer_fields = sorted(SCHEMA_2_ONLY_FIELDS & set(manifest))
    if newer_fields:
        raise CatalogError(
            f"{manifest_path} uses {newer_fields}, which released hosts ignore; a schema 2 entry cannot ship in this catalog yet"
        )
    provider_id = manifest.get("provider_id")
    if not isinstance(provider_id, str) or not _PROVIDER_ID_RE.match(provider_id):
        raise CatalogError(f"{manifest_path} provider_id is invalid")
    if provider_id in seen_ids:
        raise CatalogError(f"duplicate provider id: {provider_id}")
    seen_ids.add(provider_id)

    for field in ("name", "version", "entry_module", "entry_class"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise CatalogError(f"{manifest_path} {field} must be a non-empty string")
    if not _ENTRY_MODULE_RE.match(manifest["entry_module"]):
        raise CatalogError(f"{manifest_path} entry_module must be a simple Python module name")
    if manifest.get("api_version") != API_VERSION:
        raise CatalogError(f"{manifest_path} api_version must be {API_VERSION}")
    if not isinstance(manifest.get("config_schema"), dict):
        raise CatalogError(f"{manifest_path} config_schema must be an object")
    if not isinstance(manifest.get("secret_fields"), list) or any(not isinstance(item, str) for item in manifest["secret_fields"]):
        raise CatalogError(f"{manifest_path} secret_fields must be a string list")
    validate_config_schema(manifest_path, manifest["config_schema"], manifest["secret_fields"])
    if not isinstance(manifest.get("supported_media"), list) or not manifest["supported_media"] or any(item not in ALLOWED_MEDIA for item in manifest["supported_media"]):
        raise CatalogError(f"{manifest_path} supported_media is invalid")
    if not isinstance(manifest.get("languages"), list) or not manifest["languages"] or any(not isinstance(item, str) or not item for item in manifest["languages"]):
        raise CatalogError(f"{manifest_path} languages must be a non-empty string list")

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise CatalogError(f"{manifest_path} files must be a non-empty object")
    declared_files = set()
    for relative_path, expected in files.items():
        safe_path = safe_rel_path(relative_path)
        declared_files.add(safe_path)
        file_path = provider_dir / safe_path
        if file_path.is_symlink():
            raise CatalogError(f"symlink not allowed: {file_path}")
        if not file_path.is_file():
            raise CatalogError(f"missing declared file: {file_path}")
        if expected != file_sha256(file_path):
            raise CatalogError(f"sha mismatch for {safe_path}")
    for path in provider_dir.rglob("*"):
        if "__pycache__" in path.parts:
            continue
        if path.name == "provider.json":
            continue
        if path.is_symlink():
            raise CatalogError(f"symlink not allowed: {path}")
        if path.is_file() and path.suffix == ".py":
            rel = path.relative_to(provider_dir).as_posix()
            if rel not in declared_files:
                raise CatalogError(f"undeclared python file: {rel}")
        if path.is_file() and path.suffix not in {".py", ".json"}:
            raise CatalogError(f"unexpected file: {path}")
    entry_file = safe_rel_path(f"{manifest['entry_module']}.py")
    if entry_file not in declared_files:
        raise CatalogError(f"{manifest_path} entry_module must resolve to a declared file: {entry_file}")

    if manifest.get("bundle_sha256") != bundle_sha256(manifest, provider_dir):
        raise CatalogError(f"{manifest_path} bundle_sha256 is stale")

    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("type") != "github":
        raise CatalogError(f"{manifest_path} source.type must be github")
    if source.get("repo") != "LavX/bazarr-plugin-catalog":
        raise CatalogError(f"{manifest_path} source.repo must be LavX/bazarr-plugin-catalog")
    if source.get("ref") != "main":
        raise CatalogError(f"{manifest_path} source.ref must be main")
    if not isinstance(source.get("commit"), str) or not _HEX_COMMIT_RE.match(source["commit"]):
        raise CatalogError(f"{manifest_path} source.commit must be a 40 char SHA placeholder or commit")
    expected_path = provider_dir.relative_to(root).as_posix()
    if safe_rel_path(source.get("path"), allow_python=False) != expected_path:
        raise CatalogError(f"{manifest_path} source.path must be {expected_path}")

    validate_dependency_lock(manifest_path, manifest.get("dependencies"))
    return manifest


def refresh_manifest_hashes(provider_dir):
    manifest = read_json(provider_dir / "provider.json")
    files = {}
    for path in sorted(provider_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(provider_dir).as_posix()
        files[rel] = file_sha256(path)
    manifest["files"] = files
    manifest["bundle_sha256"] = bundle_sha256(manifest, provider_dir)
    return manifest


def build_catalog(root, write_manifests=False):
    root = Path(root).resolve()
    seen_ids = set()
    manifests = []
    for provider_dir in discover_provider_dirs(root):
        manifest = refresh_manifest_hashes(provider_dir)
        if write_manifests:
            (provider_dir / "provider.json").write_text(dump_json(manifest), encoding="utf-8")
        manifests.append(validate_manifest(root, provider_dir, seen_ids))
    manifests.sort(key=lambda item: item["provider_id"])
    return {
        "schema_version": SCHEMA_VERSION,
        "name": CATALOG_NAME,
        "providers": [{"manifest": manifest} for manifest in manifests],
    }


def validate_catalog(root):
    root = Path(root).resolve()
    catalog_path = root / "catalog.json"
    catalog = read_json(catalog_path)
    expected = build_catalog(root)
    if catalog != expected:
        raise CatalogError("catalog.json is stale or invalid, run: python -m sdk build-catalog")
    if catalog["providers"]:
        errors = released_hosts.released_host_errors([item["manifest"] for item in catalog["providers"]])
        if errors:
            raise CatalogError("released hosts cannot load these providers entries:\n  " + "\n  ".join(errors))
    # plugins/ is read by 2.8 hosts only, so the released-host check above never sees it.
    build_plugins(root, taken_ids=provider_ids(catalog))
    # The revocation list rides in the signed feed only, but a bad entry would make every host refuse it.
    load_revocations(root)
    check_revocations_not_lost(root)
    return catalog


def _plugin_text(where, value, field):
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{where} {field} must be a non-empty string")
    return value


def _plugin_string_list(where, value, field):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CatalogError(f"{where} {field} must be a list of strings")
    if len(set(value)) != len(value):
        raise CatalogError(f"{where} {field} must not repeat a value")
    return list(value)


def _plugin_capabilities(where, value, field):
    items = _plugin_string_list(where, value, field)
    for item in items:
        if not _CAPABILITY_RE.match(item):
            raise CatalogError(f"{where} {field} entry {item!r} must look like name.v1")
    return items


def _plugin_endpoints(where, value, field):
    items = _plugin_string_list(where, value, field)
    for item in items:
        match = _ENDPOINT_RE.match(item)
        if not match or int(match.group("port")) > 65535:
            raise CatalogError(
                f"{where} {field} entry {item!r} must be an origin written as scheme://host:port, "
                "such as https://api.example.org:443"
            )
    return items


def _plugin_field_list(where, fields, label, host_keys=frozenset(), *, allow_constraints=False):
    if not isinstance(fields, list):
        raise CatalogError(f"{where} {label} must be a list")
    seen = set()
    for index, item in enumerate(fields):
        if not isinstance(item, dict):
            raise CatalogError(f"{where} {label}[{index}] must be an object")
        key = item.get("key")
        if not isinstance(key, str) or not _SETTING_KEY_RE.match(key):
            raise CatalogError(f"{where} {label}[{index}].key is invalid")
        if key in seen:
            raise CatalogError(f"{where} settings field {key} is declared twice")
        seen.add(key)
        if item.get("type") not in PLUGIN_SETTING_TYPES:
            raise CatalogError(f"{where} settings field {key} has an unsupported type")
        if item.get("secret") is True and item.get("type") not in PLUGIN_SECRET_FLAG_TYPES:
            raise CatalogError(f"{where} settings field {key} is marked secret, which only a text or key list field can be")
        if key in host_keys and (
            item.get("type") == "secret" or item.get("secret") is True or item.get("destination") is True
        ):
            raise CatalogError(
                f"{where} settings field {key} is kept by the host as a plain value and cannot be a secret or an address"
            )
    declared = {item["key"]: item for item in fields}
    for item in fields:
        if "forbidden_if" not in item:
            continue
        name = f"{where} {label}.{item['key']}.forbidden_if"
        if not allow_constraints:
            raise CatalogError(f"{name} is only supported on translator connection fields")
        condition = item["forbidden_if"]
        if (item["type"] != "list" or item.get("secret") is True
                or not isinstance(condition, dict) or set(condition) != {"key", "equals"}
                or not isinstance(condition["key"], str) or not isinstance(condition["equals"], str)
                or not condition["equals"].strip()):
            raise CatalogError(f"{name} needs a public list, key and nonempty equals")
        required = item.get("required")
        if (required is not None and required is not False) or item.get("default") not in (None, []):
            raise CatalogError(f"{name} needs an optional clearable list with no default entries")
        minima = (item.get("min"), item.get("min_items"), item.get("minItems"))
        max_items = item.get("max_items")
        if (any(value is not None and (type(value) not in (int, float) or value != 0) for value in minima)
                or (max_items is not None and (type(max_items) is not int or max_items < 0))):
            raise CatalogError(f"{name} needs a clearable list with limits that allow zero entries")
        if ("const" in item or "enum" in item or item.get("items") not in (None, [])
                or item.get("choices") not in (None, [])):
            raise CatalogError(f"{name} needs a clearable list without fixed values")
        controller = declared.get(condition["key"], {})
        choices = controller.get("choices")
        if controller.get("type") != "choice" or not isinstance(choices, list):
            raise CatalogError(f"{name} must name a declared choice field")
        values = set()
        for choice in choices:
            if isinstance(choice, dict):
                title, sets = choice.get("label"), choice.get("sets")
                if ((title is not None and not isinstance(title, str))
                        or (sets is not None and not isinstance(sets, dict))):
                    raise CatalogError(f"{name} controller has an invalid choice")
                choice = choice.get("value")
            if not isinstance(choice, str) or not choice.strip() or choice in values:
                raise CatalogError(f"{name} controller needs distinct nonempty choice values")
            values.add(choice)
        if condition["equals"] not in values:
            raise CatalogError(f"{name} must name a declared choice value")


def _validate_plugin_settings(where, manifest):
    settings = manifest.get("settings")
    settings_version = manifest.get("settings_version")
    if settings is None:
        if settings_version is not None:
            if manifest.get("settings_page") is None:
                raise CatalogError(f"{where} settings_version is set but there are no settings")
            if isinstance(settings_version, bool) or not isinstance(settings_version, int) or settings_version < 1:
                raise CatalogError(f"{where} settings_version must be a positive integer")
        return
    if not isinstance(settings, dict):
        raise CatalogError(f"{where} settings must be an object")
    if isinstance(settings_version, bool) or not isinstance(settings_version, int) or settings_version < 1:
        raise CatalogError(f"{where} settings_version must be a positive integer when settings are declared")
    _plugin_field_list(where, settings.get("fields"), "settings.fields")
    types = settings.get("backend_types")
    if types is None:
        return
    if not isinstance(types, dict):
        raise CatalogError(f"{where} settings.backend_types must be an object")
    for type_id in sorted(types):
        definition = types[type_id]
        if not isinstance(type_id, str) or not _SETTING_KEY_RE.match(type_id) or not isinstance(definition, dict):
            raise CatalogError(f"{where} settings.backend_types.{type_id} must be an object under a type id")
        _plugin_endpoints(where, definition.get("endpoints"), f"settings.backend_types.{type_id}.endpoints")
        _plugin_field_list(
            where, definition.get("fields") or [], f"settings.backend_types.{type_id}.fields",
            host_keys=PLUGIN_BACKEND_HOST_FIELDS, allow_constraints=manifest.get("kind") == "translator",
        )


def _validate_plugin_login(where, manifest, permissions):
    if "login" not in manifest:
        return
    login = manifest["login"]
    if not isinstance(login, dict):
        raise CatalogError(f"{where} login must be an object with argv, flow and paths")
    unknown = sorted(str(key) for key in login if key not in PLUGIN_LOGIN_KEYS)
    if unknown:
        raise CatalogError(f"{where} login names an unknown key: {', '.join(unknown)}")
    if not PLUGIN_LOGIN_KEYS <= set(login):
        raise CatalogError(f"{where} login must name argv, flow and paths")
    if not isinstance(login["flow"], str) or login["flow"] not in PLUGIN_LOGIN_FLOWS:
        raise CatalogError(f"{where} login.flow must be one of device_code or paste_code")
    argv = login["argv"]
    if (
        not isinstance(argv, list) or not 1 <= len(argv) <= 64
        or not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in argv)
    ):
        raise CatalogError(f"{where} login.argv must be a list of 1 to 64 non-empty strings without NUL bytes")
    paths = login["paths"]
    if not isinstance(paths, list) or not paths:
        raise CatalogError(f"{where} login.paths must be a non-empty list of relative paths")
    for path in paths:
        if (
            not isinstance(path, str) or path.startswith("/") or "\\" in path
            or any(part in ("", "..") for part in path.split("/"))
        ):
            raise CatalogError(f"{where} login.paths entry {path!r} must be a relative POSIX path with no empty or '..' segment")
    if "interactive_login" not in permissions:
        raise CatalogError(f"{where} login needs the interactive_login permission")


# --------------------------------------------------------------------------- Universal Plugin Contract v1
# service_spec: the declarative container description of an (oci, daemon) service plugin. The host derives
# every Docker setting (GPU requests, devices, group ids, health check, reverse-proxy routes) from these
# allowlisted values, so a manifest never names a device, a Docker flag or a command. The rules mirror the
# host's bazarr/provider_hub/service_spec.py; the host re-validates on install.
SERVICE_SPEC_KEYS = frozenset({
    "port", "control_port", "health_path", "health_mode", "gpu_profile", "network_profile", "lifecycle",
    "route_profile", "egress_routing", "env", "runtime_env_allowlist", "secret_file_allowlist",
    "cache_volume", "state_volume", "read_only_rootfs", "tmpfs", "memory_mb", "cpus", "pids_limit",
    "shm_mb", "startup_timeout_seconds", "pull_deadline_seconds", "pull_idle_timeout_seconds",
    "health_start_period_seconds", "idle_timeout_seconds", "gpu_help",
})
SERVICE_SPEC_REQUIRED_KEYS = frozenset({"port", "gpu_profile", "route_profile"})
SERVICE_GPU_PROFILES = frozenset({"none", "cuda", "vulkan"})
SERVICE_NETWORK_PROFILES = frozenset({"none", "vpn_tunnel"})
SERVICE_LIFECYCLES = frozenset({"on_demand", "persistent"})
SERVICE_HEALTH_MODES = frozenset({"http_python", "image_default"})
SERVICE_STATE_VOLUMES = frozenset({"/data"})
SERVICE_EGRESS_ROUTING = frozenset({"inherit", "bypass"})
SERVICE_ROUTE_PROFILES = frozenset({"flaresolverr", "ai_harness", "openai_audio", "egress_proxy"})
# (minimum, maximum) of each integer limit.
SERVICE_SPEC_INT_RANGES = {
    "port": (1024, 65535),
    "control_port": (1024, 65535),
    "memory_mb": (128, 16384),
    "pids_limit": (32, 4096),
    "shm_mb": (64, 1024),
    "startup_timeout_seconds": (5, 3600),
    "pull_deadline_seconds": (60, 3600),
    "pull_idle_timeout_seconds": (30, 600),
    "health_start_period_seconds": (5, 120),
    "idle_timeout_seconds": (30, 86400),
}
SERVICE_SPEC_CPUS_RANGE = (0.25, 16.0)
SERVICE_ENV_MAX_ENTRIES = 32
SERVICE_ENV_MAX_VALUE = 512
SERVICE_RUNTIME_ENV_ALLOWLIST_MAX = 64
SERVICE_SECRET_FILE_ALLOWLIST_MAX = 32
_SERVICE_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_SERVICE_SECRET_FILE_RE = re.compile(r"^/data/secrets/[A-Za-z0-9._-]{1,64}\Z")
SERVICE_ENV_DENIED_KEYS = frozenset({
    "PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME", "DOCKER_HOST", "HTTP_PROXY",
    "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "HOME", "TMPDIR", "CUDA_VISIBLE_DEVICES",
})
SERVICE_ENV_DENIED_PREFIXES = ("NVIDIA_", "AMD_", "DOCKER_", "BAZARR_", "LD_")
SERVICE_CACHE_ROOTS = ("/cache", "/data", "/models", "/root/.cache", "/tmp/cache", "/var/cache", "/home")
SERVICE_TMPFS_ROOTS = ("/tmp", "/run", "/var/tmp", "/var/run", "/var/cache")
SERVICE_TMPFS_MAX_ENTRIES = 4
SERVICE_TMPFS_MAX_MB = 2048
_SERVICE_TMPFS_SIZE_RE = re.compile(r"^[1-9][0-9]{0,3}[mM]$")
SERVICE_HEALTH_PATH_MAX = 128
SERVICE_GPU_HELP_MAX = 512

# settings_page: the declarative settings form, actions and local asset rules of a plugin. The rules mirror the
# host's bazarr/provider_hub/settings_schema.py; the host re-validates on install.
SETTINGS_PAGE_KEYS = frozenset({
    "slug", "title", "description", "test_action", "service_capability", "service_field", "service_mode_field",
    "service_mode_value", "origin_field", "sections", "actions", "local_assets",
})
SETTINGS_PAGE_SECTION_KEYS = frozenset({"id", "title", "description", "visible_when", "fields"})
SETTINGS_PAGE_FIELD_KEYS = frozenset({
    "key", "type", "label", "description", "default", "required", "options", "min", "max", "step", "placeholder",
    "visible_when", "options_op", "options_depends_on", "download_action", "delete_action", "grant", "executable_names",
    "companion_names", "extensions", "origin_bound_secret", "host_only", "free_text", "options_autoload", "pattern",
    "url", "max_length", "fields", "min_items", "max_items", "item_label_field", "add_label",
})
SETTINGS_PAGE_FIELD_TYPES = frozenset({
    "choice", "text", "secret", "integer", "number", "toggle", "textarea", "model_picker", "service_picker",
    "object_list",
})
SETTINGS_PAGE_OBJECT_LIST_SUBFIELD_TYPES = frozenset({
    "text", "textarea", "integer", "number", "toggle", "choice",
})
SETTINGS_PAGE_STRING_TYPES = frozenset({"text", "secret", "textarea", "model_picker", "service_picker"})
SETTINGS_PAGE_ACTION_KEYS = frozenset({
    "id", "op", "label", "network", "heavy", "description", "section", "visible_when", "params", "inputs",
    "result_field", "confirm",
})
SETTINGS_PAGE_INPUT_KEYS = frozenset({"key", "label", "placeholder", "required", "pattern"})
SETTINGS_PAGE_RESERVED_ACTIONS = frozenset({"prepare_service", "service_status"})
SETTINGS_PAGE_ASSET_KEYS = frozenset({
    "when", "model_field", "file_template", "dir_template", "required_files", "default_model", "allowed_models",
    "skip_prefix", "ggml_magic", "asset_id", "relative_path", "download_action",
})
SETTINGS_PAGE_MAX_SECTIONS = 32
SETTINGS_PAGE_MAX_FIELDS = 64
SETTINGS_PAGE_MAX_ACTIONS = 16
SETTINGS_PAGE_MAX_ASSETS = 16
SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS = 24
SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS = 200
SETTINGS_PAGE_TITLE_MAX = 80
SETTINGS_PAGE_LABEL_MAX = 120
SETTINGS_PAGE_TEXT_MAX = 2048
_SETTINGS_PAGE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SETTINGS_PAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SETTINGS_PAGE_EXTENSION_RE = re.compile(r"^\.[a-z0-9]{1,16}$")
_SETTINGS_PAGE_TEMPLATE_RE = re.compile(r"\{([^{}]*)\}")
# Fallback tables kept in sync with bazarr-plugin-sdk 0.2.0 for environments where the SDK is absent
# or pinned to an older release. When bazarr_plugin_sdk.kinds is importable, each served kind API is
# loaded directly from its KindSpec and merged on top of these fallbacks.
_STANDARD_WORKER_METHODS = frozenset({
    "describe", "validate", "migrate", "contributions", "options", "test", "on_task", "on_event",
    "on_webhook", "run_action", "on_install", "on_upgrade", "on_uninstall", "on_enable", "on_disable",
})


def _standard_worker_params(primary_op: str) -> dict[str, frozenset[str]]:
    return {
        "migrate": frozenset({"from_version", "settings"}),
        "options": frozenset({"field"}),
        primary_op: frozenset({"request"}),
        "on_task": frozenset({"task_id"}),
        "on_event": frozenset({"event"}),
        "on_upgrade": frozenset({"from_version"}),
        "on_webhook": frozenset({"request"}),
        "run_action": frozenset({"action"}),
    }


_FALLBACK_KIND_API_METHODS = {
    "bazarr.egress_proxy.v1": frozenset({
        "describe", "validate", "migrate", "resolve_route", "get_status", "test", "run_action",
        "on_install", "on_upgrade", "on_uninstall", "on_enable", "on_disable",
    }),
    "bazarr.extension.v1": _STANDARD_WORKER_METHODS | {"run"},
    "bazarr.media_source.v1": _STANDARD_WORKER_METHODS | {"list_items"},
    "bazarr.notifier.v1": _STANDARD_WORKER_METHODS | {"send"},
    "bazarr.ocr_engine.v1": _STANDARD_WORKER_METHODS | {"recognize"},
    "bazarr.post_processor.v1": _STANDARD_WORKER_METHODS | {"process"},
    "bazarr.subtitle_provider.v1": frozenset({
        "describe", "validate", "test", "search", "download",
        "on_install", "on_upgrade", "on_uninstall", "on_enable", "on_disable",
    }),
    "bazarr.sync_engine.v1": _STANDARD_WORKER_METHODS | {"sync"},
    "bazarr.transcriber.v1": frozenset({
        "describe", "validate", "options", "test", "detect_language", "transcribe", "download_model",
        "delete_model",
    }),
    "bazarr.translator.v1": frozenset({
        "describe", "validate", "migrate", "options", "resolve_model_pricing", "test", "translate",
    }),
    "bazarr.workflow.v1": frozenset({
        "describe", "validate", "migrate", "contributions", "options", "test", "match", "run", "on_task", "on_event",
        "on_webhook", "run_action", "on_install", "on_upgrade", "on_uninstall", "on_enable", "on_disable",
    }),
}
# The wire parameters of the methods an action can call, per kind API. An action input or param may only reuse a
# settings field name when it is one of these: anything else is merged into the config the worker receives and
# could override a field that the host has granted, origin-bound or validated.
_FALLBACK_KIND_API_METHOD_PARAMS = {
    "bazarr.egress_proxy.v1": {
        "migrate": frozenset({"from_version", "settings"}),
        "on_upgrade": frozenset({"from_version"}),
        "run_action": frozenset({"action"}),
    },
    "bazarr.extension.v1": _standard_worker_params("run"),
    "bazarr.media_source.v1": _standard_worker_params("list_items"),
    "bazarr.notifier.v1": _standard_worker_params("send"),
    "bazarr.ocr_engine.v1": _standard_worker_params("recognize"),
    "bazarr.post_processor.v1": _standard_worker_params("process"),
    "bazarr.subtitle_provider.v1": {
        "search": frozenset({"video", "languages"}),
        "download": frozenset({"subtitle"}),
        "on_upgrade": frozenset({"from_version"}),
    },
    "bazarr.sync_engine.v1": _standard_worker_params("sync"),
    "bazarr.transcriber.v1": {
        "options": frozenset({"field"}),
        "detect_language": frozenset({"request"}),
        "transcribe": frozenset({"request"}),
        "download_model": frozenset({"model"}),
        "delete_model": frozenset({"model"}),
    },
    "bazarr.translator.v1": {
        "migrate": frozenset({"from_version", "settings", "connections"}),
        "options": frozenset({"field"}),
        "resolve_model_pricing": frozenset({"backend_type", "model", "settings"}),
        "translate": frozenset({"request"}),
    },
    "bazarr.workflow.v1": {
        "migrate": frozenset({"from_version", "settings"}),
        "options": frozenset({"field"}),
        "match": frozenset({"request"}),
        "run": frozenset({"request"}),
        "on_task": frozenset({"task_id"}),
        "on_event": frozenset({"event"}),
        "on_upgrade": frozenset({"from_version"}),
        "on_webhook": frozenset({"request"}),
        "run_action": frozenset({"action"}),
    },
}


def _load_kind_api_tables():
    methods = dict(_FALLBACK_KIND_API_METHODS)
    params = {api: dict(table) for api, table in _FALLBACK_KIND_API_METHOD_PARAMS.items()}
    try:
        from bazarr_plugin_sdk import kinds as sdk_kinds
    except ImportError:
        return methods, params
    known = getattr(sdk_kinds, "known_kind_apis", None)
    getter = getattr(sdk_kinds, "get_kind", None)
    if not callable(known) or not callable(getter):
        return methods, params
    try:
        kind_apis = list(known())
    except Exception:
        return methods, params
    for kind_api in kind_apis:
        try:
            spec = getter(kind_api)
        except Exception:
            continue
        spec_methods_map = getattr(spec, "methods", None)
        if spec is None or not isinstance(spec_methods_map, dict):
            continue
        spec_methods = frozenset(spec_methods_map)
        spec_params = {
            name: frozenset(p for p in method.params if p != "config")
            for name, method in spec_methods_map.items()
            if any(p != "config" for p in method.params)
        }
        methods[kind_api] = spec_methods
        params[kind_api] = spec_params
    return methods, params


KIND_API_METHODS, KIND_API_METHOD_PARAMS = _load_kind_api_tables()


def _spec_int(where, spec, key):
    value = spec[key]
    low, high = SERVICE_SPEC_INT_RANGES[key]
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise CatalogError(f"{where} service_spec.{key} must be an integer from {low} to {high}")


def _spec_container_path(path):
    """True for an absolute, normalized POSIX path with no empty, '.' or '..' segment."""
    if not isinstance(path, str) or not path.startswith("/") or path == "/" or len(path) > 256:
        return False
    if any(ch.isspace() or ch in "\\,:\x00" for ch in path):
        return False
    return not any(part in ("", ".", "..") for part in path[1:].split("/"))


def _under_roots(path, roots):
    return any(path == root or path.startswith(root + "/") for root in roots)


def validate_service_spec(where, manifest):
    """Check the declarative container description of an (oci, daemon) service plugin."""
    runtime = manifest.get("runtime") or {}
    is_oci_daemon = (runtime.get("artifact"), runtime.get("process")) == ("oci", "daemon")
    spec = manifest.get("service_spec")
    if spec is None:
        if is_oci_daemon:
            raise CatalogError(
                f"{where} runtime oci run as daemon must declare service_spec so the host can start it "
                "without plugin-specific code"
            )
        return
    if not is_oci_daemon or manifest.get("kind") != "service":
        raise CatalogError(f"{where} service_spec is only valid on a service plugin run as an oci daemon")
    if not isinstance(spec, dict):
        raise CatalogError(f"{where} service_spec must be an object")
    unknown = sorted(str(key) for key in spec if key not in SERVICE_SPEC_KEYS)
    if unknown:
        raise CatalogError(f"{where} service_spec names an unknown key: {', '.join(unknown)}")
    missing = sorted(SERVICE_SPEC_REQUIRED_KEYS - set(spec))
    if missing:
        raise CatalogError(f"{where} service_spec must declare {', '.join(missing)}")
    for key in SERVICE_SPEC_INT_RANGES:
        if key in spec:
            _spec_int(where, spec, key)
    if "control_port" in spec and spec["control_port"] == spec["port"]:
        raise CatalogError(f"{where} service_spec.control_port must differ from service_spec.port")
    health_mode = spec.get("health_mode", "http_python")
    if not isinstance(health_mode, str) or health_mode not in SERVICE_HEALTH_MODES:
        raise CatalogError(
            f"{where} service_spec.health_mode must be one of {', '.join(sorted(SERVICE_HEALTH_MODES))}"
        )
    if "health_path" in spec:
        health_path = spec["health_path"]
        if (
            not isinstance(health_path, str) or not health_path.startswith("/") or len(health_path) > SERVICE_HEALTH_PATH_MAX
            or ".." in health_path or any(ch.isspace() or ch in "?#\\\x00" for ch in health_path)
        ):
            raise CatalogError(
                f"{where} service_spec.health_path must be an absolute URL path of at most {SERVICE_HEALTH_PATH_MAX} "
                "characters with no '..', whitespace, query or fragment"
            )
    elif health_mode == "http_python":
        raise CatalogError(f"{where} service_spec must declare health_path when health_mode is http_python")
    if spec["gpu_profile"] not in SERVICE_GPU_PROFILES:
        raise CatalogError(f"{where} service_spec.gpu_profile must be one of {', '.join(sorted(SERVICE_GPU_PROFILES))}")
    network_profile = spec.get("network_profile", "none")
    if not isinstance(network_profile, str) or network_profile not in SERVICE_NETWORK_PROFILES:
        raise CatalogError(
            f"{where} service_spec.network_profile must be one of {', '.join(sorted(SERVICE_NETWORK_PROFILES))}"
        )
    permissions = manifest.get("permissions") or []
    if network_profile == "vpn_tunnel" and "vpn_tunnel" not in permissions:
        raise CatalogError(f"{where} service_spec.network_profile 'vpn_tunnel' requires the vpn_tunnel permission")
    lifecycle = spec.get("lifecycle", "on_demand")
    if not isinstance(lifecycle, str) or lifecycle not in SERVICE_LIFECYCLES:
        raise CatalogError(f"{where} service_spec.lifecycle must be one of {', '.join(sorted(SERVICE_LIFECYCLES))}")
    if spec["route_profile"] not in SERVICE_ROUTE_PROFILES:
        raise CatalogError(
            f"{where} service_spec.route_profile must be one of {', '.join(sorted(SERVICE_ROUTE_PROFILES))}"
        )
    if "egress_routing" in spec:
        egress_routing = spec["egress_routing"]
        if not isinstance(egress_routing, str) or egress_routing not in SERVICE_EGRESS_ROUTING:
            raise CatalogError(
                f"{where} service_spec.egress_routing must be one of {', '.join(sorted(SERVICE_EGRESS_ROUTING))}"
            )
        if spec["route_profile"] == "egress_proxy" and egress_routing == "inherit":
            raise CatalogError(f"{where} service_spec.egress_routing cannot be inherit for egress_proxy route_profile")
    env = spec.get("env", {})
    if not isinstance(env, dict) or len(env) > SERVICE_ENV_MAX_ENTRIES:
        raise CatalogError(f"{where} service_spec.env must be an object of at most {SERVICE_ENV_MAX_ENTRIES} entries")
    for key, value in env.items():
        if not isinstance(key, str) or not _SERVICE_ENV_KEY_RE.match(key):
            raise CatalogError(f"{where} service_spec.env key {key!r} must be an upper-case variable name")
        if key in SERVICE_ENV_DENIED_KEYS or key.startswith(SERVICE_ENV_DENIED_PREFIXES):
            raise CatalogError(f"{where} service_spec.env must not set {key}, which the host controls")
        if (
            not isinstance(value, str) or len(value) > SERVICE_ENV_MAX_VALUE
            or any(ch in value for ch in "\x00\r\n")
        ):
            raise CatalogError(
                f"{where} service_spec.env.{key} must be text of at most {SERVICE_ENV_MAX_VALUE} characters "
                "on one line"
            )
    if "runtime_env_allowlist" in spec:
        allowlist = spec["runtime_env_allowlist"]
        if (
            not isinstance(allowlist, list)
            or not allowlist
            or len(allowlist) > SERVICE_RUNTIME_ENV_ALLOWLIST_MAX
            or len(set(allowlist)) != len(allowlist)
            or not all(isinstance(k, str) for k in allowlist)
        ):
            raise CatalogError(
                f"{where} service_spec.runtime_env_allowlist must list 1 to {SERVICE_RUNTIME_ENV_ALLOWLIST_MAX} unique keys"
            )
        for key in allowlist:
            if not _SERVICE_ENV_KEY_RE.match(key):
                raise CatalogError(
                    f"{where} service_spec.runtime_env_allowlist key {key!r} must be an upper-case variable name"
                )
            if key in SERVICE_ENV_DENIED_KEYS or key.startswith(SERVICE_ENV_DENIED_PREFIXES):
                raise CatalogError(f"{where} service_spec.runtime_env_allowlist must not allow {key}")
    if spec["route_profile"] == "flaresolverr" and env.get("LOG_LEVEL", "warning") != "warning":
        raise CatalogError(f"{where} service_spec.env.LOG_LEVEL must stay warning for a FlareSolverr route profile")
    cache = None
    if "cache_volume" in spec:
        cache = spec["cache_volume"]
        if not _spec_container_path(cache) or not _under_roots(cache, SERVICE_CACHE_ROOTS) or cache == "/home":
            raise CatalogError(
                f"{where} service_spec.cache_volume must be an absolute container path under "
                f"{', '.join(SERVICE_CACHE_ROOTS)}"
            )
    state_vol = None
    if "state_volume" in spec:
        state_vol = spec["state_volume"]
        if not isinstance(state_vol, str) or state_vol not in SERVICE_STATE_VOLUMES:
            raise CatalogError(
                f"{where} service_spec.state_volume must be one of {', '.join(sorted(SERVICE_STATE_VOLUMES))}"
            )
        if cache is not None and (
            cache == state_vol or cache.startswith(state_vol + "/") or state_vol.startswith(cache + "/")
        ):
            raise CatalogError(f"{where} service_spec.state_volume must not overlap service_spec.cache_volume")
    if "secret_file_allowlist" in spec:
        secret_files = spec["secret_file_allowlist"]
        if (
            not isinstance(secret_files, list)
            or not secret_files
            or len(secret_files) > SERVICE_SECRET_FILE_ALLOWLIST_MAX
            or len(set(secret_files)) != len(secret_files)
            or not all(isinstance(p, str) for p in secret_files)
        ):
            raise CatalogError(
                f"{where} service_spec.secret_file_allowlist must list 1 to {SERVICE_SECRET_FILE_ALLOWLIST_MAX} unique paths"
            )
        if state_vol != "/data":
            raise CatalogError(f"{where} service_spec.secret_file_allowlist requires service_spec.state_volume '/data'")
        for path in secret_files:
            if not _SERVICE_SECRET_FILE_RE.match(path) or path.rsplit("/", 1)[-1] in (".", ".."):
                raise CatalogError(
                    f"{where} service_spec.secret_file_allowlist path {path!r} must be directly under /data/secrets/"
                )
    if "read_only_rootfs" in spec and not isinstance(spec["read_only_rootfs"], bool):
        raise CatalogError(f"{where} service_spec.read_only_rootfs must be true or false")
    if "tmpfs" in spec:
        tmpfs = spec["tmpfs"]
        if not isinstance(tmpfs, dict) or not tmpfs or len(tmpfs) > SERVICE_TMPFS_MAX_ENTRIES:
            raise CatalogError(
                f"{where} service_spec.tmpfs must be an object of 1 to {SERVICE_TMPFS_MAX_ENTRIES} mounts"
            )
        for path, size in tmpfs.items():
            if not _spec_container_path(path) or not _under_roots(path, SERVICE_TMPFS_ROOTS):
                raise CatalogError(
                    f"{where} service_spec.tmpfs path {path!r} must be under {', '.join(SERVICE_TMPFS_ROOTS)}"
                )
            if state_vol is not None and (
                path == state_vol or path.startswith(state_vol + "/") or state_vol.startswith(path + "/")
            ):
                raise CatalogError(
                    f"{where} service_spec.tmpfs path {path!r} must not overlap service_spec.state_volume"
                )
            if (
                not isinstance(size, str) or not _SERVICE_TMPFS_SIZE_RE.match(size)
                or int(size[:-1]) > SERVICE_TMPFS_MAX_MB
            ):
                raise CatalogError(
                    f"{where} service_spec.tmpfs.{path} size must look like 256m, at most {SERVICE_TMPFS_MAX_MB}m"
                )
    if "cpus" in spec:
        cpus = spec["cpus"]
        low, high = SERVICE_SPEC_CPUS_RANGE
        if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not low <= cpus <= high:
            raise CatalogError(f"{where} service_spec.cpus must be a number from {low} to {high}")
    if "gpu_help" in spec:
        help_text = spec["gpu_help"]
        if not isinstance(help_text, str) or not help_text.strip() or len(help_text) > SERVICE_GPU_HELP_MAX:
            raise CatalogError(f"{where} service_spec.gpu_help must be text of at most {SERVICE_GPU_HELP_MAX} characters")
        if spec["gpu_profile"] == "none":
            raise CatalogError(f"{where} service_spec.gpu_help only applies to a GPU profile")


def _page_text(where, value, field, *, limit=SETTINGS_PAGE_TEXT_MAX, optional=False):
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise CatalogError(f"{where} settings_page {field} must be non-empty text of at most {limit} characters")
    return value


def _page_unknown(where, item, allowed, label):
    unknown = sorted(str(key) for key in item if key not in allowed)
    if unknown:
        raise CatalogError(f"{where} settings_page {label} names an unknown key: {', '.join(unknown)}")


def _page_scalar(value):
    return isinstance(value, (str, bool, int, float)) and value is not None


def _page_basenames(where, value, label):
    if not isinstance(value, list) or not value or len(set(value)) != len(value) or not all(
        isinstance(name, str) and name and name not in (".", "..") and "/" not in name and "\\" not in name
        and "\x00" not in name
        for name in value
    ):
        raise CatalogError(f"{where} settings_page {label} must be a non-empty list of distinct file names")
    return value


def _page_relative_path(where, value, label):
    if (
        not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\x00" in value
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise CatalogError(f"{where} settings_page {label} must be a relative POSIX path with no '..' segment")
    return value


def _page_template(where, value, label):
    _page_relative_path(where, value.replace("{model}", "m") if isinstance(value, str) else value, label)
    names = _SETTINGS_PAGE_TEMPLATE_RE.findall(value)
    if names != ["model"] or value.count("{") != 1 or value.count("}") != 1:
        raise CatalogError(f"{where} settings_page {label} must use the {{model}} placeholder exactly once")
    return value


def _page_regex(where, value, label):
    if not isinstance(value, str) or not value or len(value) > 256:
        raise CatalogError(f"{where} settings_page {label} must be a regular expression of at most 256 characters")
    try:
        re.compile(value)
    except re.error as exc:
        raise CatalogError(f"{where} settings_page {label} is not a valid regular expression: {exc}") from exc


def _page_field_default(where, item):
    if "default" not in item:
        return
    key, ftype, default = item["key"], item["type"], item["default"]
    name = f"field {key} default"
    if ftype == "secret":
        raise CatalogError(f"{where} settings_page {name}: a secret field cannot carry a default")
    if ftype == "toggle":
        ok = isinstance(default, bool)
    elif ftype == "integer":
        ok = isinstance(default, int) and not isinstance(default, bool)
    elif ftype == "number":
        ok = isinstance(default, (int, float)) and not isinstance(default, bool)
    elif ftype == "object_list":
        ok = isinstance(default, list) and all(isinstance(row, dict) for row in default)
    else:
        ok = isinstance(default, str) and "\x00" not in default
    if not ok:
        raise CatalogError(f"{where} settings_page {name} does not match the {ftype} type")
    if ftype in ("integer", "number"):
        if "min" in item and default < item["min"] or "max" in item and default > item["max"]:
            raise CatalogError(f"{where} settings_page {name} lies outside min and max")
    if ftype == "choice":
        options = item.get("options") or []
        option_values = {option["value"] for option in options}
        is_dynamic = bool(item.get("options_op")) or item.get("free_text") is True
        if options and default not in option_values and not is_dynamic:
            raise CatalogError(f"{where} settings_page {name} is not one of its options")
        if is_dynamic and default not in option_values:
            limit = item.get("max_length", SETTINGS_PAGE_TEXT_MAX)
            if len(default.strip()) > limit:
                raise CatalogError(f"{where} settings_page {name} exceeds max_length of {limit}")
    if ftype == "object_list":
        min_items = item.get("min_items", 0)
        max_items = item.get("max_items", SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS)
        if not (min_items <= len(default) <= max_items):
            raise CatalogError(
                f"{where} settings_page {name} must contain between {min_items} and {max_items} items"
            )
        sub_by_key = {sub["key"]: sub for sub in item.get("fields") or () if isinstance(sub, dict)}
        for row_idx, row in enumerate(default):
            for sub_key, sub_val in row.items():
                if sub_key in sub_by_key and sub_val is not None:
                    sub_copy = dict(sub_by_key[sub_key])
                    sub_copy["default"] = sub_val
                    _page_field_default(f"{where} {name}[{row_idx}]", sub_copy)
    if ftype == "text" and item.get("grant") == "executable" and default:
        names = set(item["executable_names"])
        if default not in names and not (default.startswith("/") and PurePosixPath(default).name in names):
            raise CatalogError(f"{where} settings_page {name} must be one of executable_names or an absolute path to one")


def _page_field(where, item, index, *, allow_object_list=True):
    if not isinstance(item, dict):
        raise CatalogError(f"{where} settings_page field {index} must be an object")
    _page_unknown(where, item, SETTINGS_PAGE_FIELD_KEYS, f"field {item.get('key', index)}")
    key = item.get("key")
    if not isinstance(key, str) or not _SETTING_KEY_RE.match(key):
        raise CatalogError(f"{where} settings_page field {index} key is invalid")
    ftype = item.get("type")
    if ftype not in SETTINGS_PAGE_FIELD_TYPES:
        raise CatalogError(f"{where} settings_page field {key} has an unsupported type {ftype!r}")
    if not allow_object_list and ftype not in SETTINGS_PAGE_OBJECT_LIST_SUBFIELD_TYPES:
        raise CatalogError(
            f"{where} settings_page field {key} type {ftype!r} is not allowed inside an object_list field"
        )
    _page_text(where, item.get("label"), f"field {key} label", limit=SETTINGS_PAGE_TITLE_MAX * 2)
    _page_text(where, item.get("description"), f"field {key} description", optional=True)
    _page_text(where, item.get("placeholder"), f"field {key} placeholder", optional=True)
    for flag in ("required", "free_text", "options_autoload", "origin_bound_secret", "host_only", "url"):
        if flag in item and not isinstance(item[flag], bool):
            raise CatalogError(f"{where} settings_page field {key} {flag} must be true or false")
    for bound in ("min", "max", "step"):
        if bound in item:
            value = item[bound]
            if ftype not in ("integer", "number") or isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CatalogError(f"{where} settings_page field {key} {bound} needs a numeric integer or number field")
            if ftype == "integer" and not isinstance(value, int):
                raise CatalogError(f"{where} settings_page field {key} {bound} must be an integer")
    if "min" in item and "max" in item and item["min"] > item["max"]:
        raise CatalogError(f"{where} settings_page field {key} min is above max")
    if "step" in item and item["step"] <= 0:
        raise CatalogError(f"{where} settings_page field {key} step must be positive")
    if "max_length" in item:
        limit = item["max_length"]
        allows_max_length = ftype in SETTINGS_PAGE_STRING_TYPES or (
            ftype == "choice" and (bool(item.get("options_op")) or item.get("free_text") is True)
        )
        if not allows_max_length or isinstance(limit, bool) or not isinstance(limit, int) or not (
            1 <= limit <= 65536
        ):
            raise CatalogError(f"{where} settings_page field {key} max_length must be an integer from 1 to 65536")
    if "pattern" in item:
        if ftype not in ("text", "textarea", "model_picker"):
            raise CatalogError(f"{where} settings_page field {key} pattern needs a text field")
        _page_regex(where, item["pattern"], f"field {key} pattern")
    if item.get("url") is True and ftype != "text":
        raise CatalogError(f"{where} settings_page field {key} url needs a text field")
    if item.get("origin_bound_secret") is True and ftype != "secret":
        raise CatalogError(f"{where} settings_page field {key} origin_bound_secret needs a secret field")
    if item.get("host_only") is True and ftype != "secret":
        raise CatalogError(f"{where} settings_page field {key} host_only needs a secret field")
    for flag in ("free_text", "options_autoload"):
        if flag in item and ftype not in ("model_picker", "choice"):
            raise CatalogError(f"{where} settings_page field {key} {flag} needs a model_picker or choice field")
    for flag in ("download_action", "delete_action"):
        if flag in item and ftype != "model_picker":
            raise CatalogError(f"{where} settings_page field {key} {flag} needs a model_picker field")
    if "options_op" in item:
        if ftype not in ("model_picker", "choice", "service_picker") or not isinstance(item["options_op"], str) or not (
            _SETTINGS_PAGE_ID_RE.match(item["options_op"])
        ):
            raise CatalogError(f"{where} settings_page field {key} options_op must name an op on a picker field")
    if "options_depends_on" in item:
        deps = item["options_depends_on"]
        if ftype not in ("model_picker", "choice", "service_picker"):
            raise CatalogError(f"{where} settings_page field {key} options_depends_on needs a picker field")
        if (
            not isinstance(deps, list)
            or len(deps) > 16
            or not all(isinstance(dep, str) and _SETTING_KEY_RE.match(dep) for dep in deps)
            or len(set(deps)) != len(deps)
        ):
            raise CatalogError(
                f"{where} settings_page field {key} options_depends_on must list up to 16 distinct field keys"
            )
        if key in deps:
            raise CatalogError(
                f"{where} settings_page field {key} options_depends_on cannot reference itself"
            )
    if not allow_object_list and any(
        dyn_key in item for dyn_key in ("options_op", "options_depends_on", "options_autoload")
    ):
        raise CatalogError(f"{where} settings_page field {key} dynamic options are not allowed inside object_list")
    if "options" in item or (ftype == "choice" and not item.get("options_op")):
        options = item.get("options")
        if ftype != "choice" or not isinstance(options, list) or (not options and not item.get("options_op")):
            raise CatalogError(f"{where} settings_page field {key} options must be a non-empty list on a choice field")
        values = set()
        for option in options:
            if not isinstance(option, dict) or set(option) - {"value", "label", "description"}:
                raise CatalogError(f"{where} settings_page field {key} options entries are value, label, description")
            value = option.get("value")
            if not isinstance(value, str) or value in values:
                raise CatalogError(f"{where} settings_page field {key} options need distinct text values")
            values.add(value)
            _page_text(where, option.get("label"), f"field {key} option {value} label", limit=200)
            _page_text(where, option.get("description"), f"field {key} option {value} description", optional=True)
    grant = item.get("grant")
    if grant is not None:
        if not allow_object_list:
            raise CatalogError(f"{where} settings_page field {key} grants are not allowed inside object_list")
        if grant not in ("executable", "read_file") or ftype != "text":
            raise CatalogError(f"{where} settings_page field {key} grant must be executable or read_file on a text field")
    if grant == "executable":
        _page_basenames(where, item.get("executable_names"), f"field {key} executable_names")
        if "companion_names" in item:
            _page_basenames(where, item["companion_names"], f"field {key} companion_names")
    elif "executable_names" in item or "companion_names" in item:
        raise CatalogError(f"{where} settings_page field {key} executable_names needs grant executable")
    if "extensions" in item:
        extensions = item["extensions"]
        if grant != "read_file" or not isinstance(extensions, list) or not extensions or not all(
            isinstance(ext, str) and _SETTINGS_PAGE_EXTENSION_RE.match(ext) for ext in extensions
        ):
            raise CatalogError(f"{where} settings_page field {key} extensions must list .ext names on a read_file field")
    object_list_keys = ("fields", "min_items", "max_items", "item_label_field", "add_label")
    if ftype == "object_list":
        raw_sub = item.get("fields")
        if not isinstance(raw_sub, list) or not 1 <= len(raw_sub) <= SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS:
            raise CatalogError(
                f"{where} settings_page field {key} fields must list 1 to {SETTINGS_PAGE_MAX_OBJECT_LIST_FIELDS} sub-fields"
            )
        sub_fields = {}
        for sub_idx, raw_sf in enumerate(raw_sub):
            sub_key = _page_field(where, raw_sf, sub_idx, allow_object_list=False)
            if sub_key in sub_fields:
                raise CatalogError(f"{where} settings_page field {key} fields declares duplicate sub-field {sub_key}")
            sub_fields[sub_key] = raw_sf
        for sub_key, raw_sf in sub_fields.items():
            if "visible_when" in raw_sf:
                _page_visible_when(where, raw_sf["visible_when"], sub_fields, f"field {key}.fields.{sub_key}")
                if sub_key in raw_sf["visible_when"]:
                    raise CatalogError(
                        f"{where} settings_page field {key}.fields.{sub_key} visible_when cannot reference itself"
                    )
        min_items = item.get("min_items", 0)
        if isinstance(min_items, bool) or not isinstance(min_items, int) or min_items < 0:
            raise CatalogError(f"{where} settings_page field {key} min_items must be a non-negative integer")
        max_items = item.get("max_items", SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS)
        if (
            isinstance(max_items, bool)
            or not isinstance(max_items, int)
            or not 1 <= max_items <= SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS
        ):
            raise CatalogError(
                f"{where} settings_page field {key} max_items must be an integer from 1 to {SETTINGS_PAGE_MAX_OBJECT_LIST_ITEMS}"
            )
        if min_items > max_items:
            raise CatalogError(f"{where} settings_page field {key} min_items must not exceed max_items")
        if "item_label_field" in item:
            label_field = item["item_label_field"]
            if (
                not isinstance(label_field, str)
                or not _SETTING_KEY_RE.match(label_field)
                or label_field not in sub_fields
            ):
                raise CatalogError(
                    f"{where} settings_page field {key} item_label_field must name a declared sub-field"
                )
        if "add_label" in item and item["add_label"] != "":
            _page_text(where, item["add_label"], f"field {key} add_label", limit=SETTINGS_PAGE_LABEL_MAX, optional=True)
    else:
        for ol_key in object_list_keys:
            if ol_key in item:
                raise CatalogError(f"{where} settings_page field {key} {ol_key} needs an object_list field")
    _page_field_default(where, item)
    return key


def _page_visible_when(where, condition, fields, label):
    if not isinstance(condition, dict) or not condition:
        raise CatalogError(f"{where} settings_page {label} visible_when must be a non-empty object")
    for key, expected in condition.items():
        controller = fields.get(key)
        if controller is None:
            raise CatalogError(f"{where} settings_page {label} visible_when names undeclared field {key!r}")
        if controller["type"] == "object_list":
            raise CatalogError(
                f"{where} settings_page {label} visible_when cannot reference object_list field {key!r}"
            )
        values = expected if isinstance(expected, list) else [expected]
        if not values or not all(_page_scalar(value) for value in values):
            raise CatalogError(f"{where} settings_page {label} visible_when.{key} must be a value or a list of values")
        if controller["type"] == "choice":
            options = controller.get("options") or []
            if options and not (controller.get("options_op") or controller.get("free_text") is True):
                allowed = {option["value"] for option in options}
                stray = sorted(str(value) for value in values if value not in allowed)
                if stray:
                    raise CatalogError(f"{where} settings_page {label} visible_when.{key} names unknown options {stray}")
        if controller["type"] == "toggle" and not all(isinstance(value, bool) for value in values):
            raise CatalogError(f"{where} settings_page {label} visible_when.{key} must compare a toggle with true or false")


def _page_action(where, action, fields, section_ids, kind_methods, kind_api):
    if not isinstance(action, dict):
        raise CatalogError(f"{where} settings_page actions entries must be objects")
    _page_unknown(where, action, SETTINGS_PAGE_ACTION_KEYS, f"action {action.get('id')}")
    action_id = action.get("id")
    if not isinstance(action_id, str) or not _SETTINGS_PAGE_ID_RE.match(action_id):
        raise CatalogError(f"{where} settings_page action id {action_id!r} is invalid")
    if action_id in SETTINGS_PAGE_RESERVED_ACTIONS:
        raise CatalogError(f"{where} settings_page action id {action_id} is reserved for the host")
    op = action.get("op")
    if not isinstance(op, str) or not _SETTINGS_PAGE_ID_RE.match(op):
        raise CatalogError(f"{where} settings_page action {action_id} op is invalid")
    if kind_methods is not None and op not in kind_methods:
        raise CatalogError(f"{where} settings_page action {action_id} op {op} is not a method of the plugin's kind API")
    _page_text(where, action.get("label"), f"action {action_id} label", limit=SETTINGS_PAGE_TITLE_MAX)
    _page_text(where, action.get("description"), f"action {action_id} description", optional=True)
    for flag in ("network", "heavy"):
        if not isinstance(action.get(flag), bool):
            raise CatalogError(f"{where} settings_page action {action_id} must state {flag} as true or false")
    if "confirm" in action and not isinstance(action["confirm"], (bool, str)):
        raise CatalogError(f"{where} settings_page action {action_id} confirm must be true, false or text")
    if "section" in action and action["section"] not in section_ids:
        raise CatalogError(f"{where} settings_page action {action_id} section must name a declared section")
    if "visible_when" in action:
        _page_visible_when(where, action["visible_when"], fields, f"action {action_id}")
    if "params" in action:
        params = action["params"]
        if not isinstance(params, dict) or not all(
            isinstance(name, str) and _SETTING_KEY_RE.match(name) and _page_scalar(value)
            for name, value in params.items()
        ):
            raise CatalogError(f"{where} settings_page action {action_id} params must map names to plain values")
    if "inputs" in action:
        inputs = action["inputs"]
        if not isinstance(inputs, list) or not inputs or len(inputs) > 8:
            raise CatalogError(f"{where} settings_page action {action_id} inputs must list 1 to 8 entries")
        seen = set()
        for entry in inputs:
            if not isinstance(entry, dict):
                raise CatalogError(f"{where} settings_page action {action_id} inputs entries must be objects")
            _page_unknown(where, entry, SETTINGS_PAGE_INPUT_KEYS, f"action {action_id} input")
            name = entry.get("key")
            if not isinstance(name, str) or not _SETTING_KEY_RE.match(name) or name in seen:
                raise CatalogError(f"{where} settings_page action {action_id} inputs need distinct valid keys")
            seen.add(name)
            _page_text(where, entry.get("label"), f"action {action_id} input {name} label", limit=200)
            _page_text(where, entry.get("placeholder"), f"action {action_id} input {name} placeholder", optional=True)
            if "required" in entry and not isinstance(entry["required"], bool):
                raise CatalogError(f"{where} settings_page action {action_id} input {name} required must be true or false")
            if "pattern" in entry:
                _page_regex(where, entry["pattern"], f"action {action_id} input {name} pattern")
    method_params = KIND_API_METHOD_PARAMS.get(kind_api, {}).get(op, frozenset())
    names = list(action.get("params") or {}) + [entry["key"] for entry in action.get("inputs") or []]
    for name in names:
        if name == "config" or (name in fields and name not in method_params):
            raise CatalogError(
                f"{where} settings_page action {action_id} input or param {name!r} would override a settings field"
            )
    if "result_field" in action and action["result_field"] not in fields:
        raise CatalogError(f"{where} settings_page action {action_id} result_field must name a declared field")
    return action_id


def _page_asset(where, index, asset, fields, actions):
    label = f"local_assets[{index}]"
    if not isinstance(asset, dict):
        raise CatalogError(f"{where} settings_page {label} must be an object")
    _page_unknown(where, asset, SETTINGS_PAGE_ASSET_KEYS, label)
    when = asset.get("when")
    if not isinstance(when, dict) or not when:
        raise CatalogError(f"{where} settings_page {label} when must be a non-empty object")
    for key, value in when.items():
        if key not in fields or not _page_scalar(value):
            raise CatalogError(f"{where} settings_page {label} when.{key} must compare a declared field with a value")
    anchors = {
        "file": "file_template" in asset,
        "dir": "dir_template" in asset,
        "asset": "asset_id" in asset or "relative_path" in asset,
    }
    needed = {
        "file": {"model_field", "file_template"},
        "dir": {"model_field", "dir_template", "required_files"},
        "asset": {"asset_id", "relative_path"},
    }
    matched = [name for name, present in anchors.items() if present]
    if len(matched) != 1 or not needed[matched[0]] <= set(asset):
        raise CatalogError(
            f"{where} settings_page {label} must be exactly one of model_field+file_template, "
            "model_field+dir_template+required_files, or asset_id+relative_path"
        )
    shape = matched[0]
    allowed = {
        "file": {"when", "model_field", "file_template", "default_model", "skip_prefix", "ggml_magic", "download_action"},
        "dir": {
            "when", "model_field", "dir_template", "required_files", "default_model", "allowed_models", "download_action",
        },
        "asset": {"when", "asset_id", "relative_path", "ggml_magic", "download_action"},
    }[shape]
    stray = sorted(set(asset) - allowed)
    if stray:
        raise CatalogError(f"{where} settings_page {label} does not take {', '.join(stray)} in this form")
    if shape in ("file", "dir") and asset["model_field"] not in fields:
        raise CatalogError(f"{where} settings_page {label} model_field must name a declared field")
    if shape == "file":
        _page_template(where, asset["file_template"], f"{label} file_template")
    if shape == "dir":
        _page_template(where, asset["dir_template"], f"{label} dir_template")
        _page_basenames(where, asset["required_files"], f"{label} required_files")
    if shape == "asset":
        if not isinstance(asset["asset_id"], str) or not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", asset["asset_id"]):
            raise CatalogError(f"{where} settings_page {label} asset_id is invalid")
        _page_relative_path(where, asset["relative_path"], f"{label} relative_path")
    for text_key in ("default_model", "skip_prefix"):
        if text_key in asset:
            _page_text(where, asset[text_key], f"{label} {text_key}", limit=256)
    if "default_model" in asset and ("/" in asset["default_model"] or ".." in asset["default_model"]):
        raise CatalogError(f"{where} settings_page {label} default_model must be a plain model name")
    if "allowed_models" in asset:
        models = asset["allowed_models"]
        if not isinstance(models, list) or not models or not all(
            isinstance(model, str) and model and "/" not in model and ".." not in model for model in models
        ):
            raise CatalogError(f"{where} settings_page {label} allowed_models must list plain model names")
        if "default_model" in asset and asset["default_model"] not in models:
            raise CatalogError(f"{where} settings_page {label} default_model must be one of allowed_models")
    if "ggml_magic" in asset and not isinstance(asset["ggml_magic"], bool):
        raise CatalogError(f"{where} settings_page {label} ggml_magic must be true or false")
    download = asset.get("download_action", "download_model")
    if download not in actions or actions[download].get("network") is not True:
        raise CatalogError(f"{where} settings_page {label} download_action {download!r} must name a declared network action")


def validate_settings_page(where, manifest):
    """Check a plugin's declarative settings page, its actions and its local asset rules."""
    page = manifest.get("settings_page")
    if page is None:
        return
    if not isinstance(page, dict):
        raise CatalogError(f"{where} settings_page must be an object")
    _page_unknown(where, page, SETTINGS_PAGE_KEYS, "")
    _page_text(where, page.get("title"), "title", limit=SETTINGS_PAGE_TITLE_MAX)
    _page_text(where, page.get("description"), "description", optional=True)
    slug = page.get("slug")
    if slug is not None and (not isinstance(slug, str) or not _SETTINGS_PAGE_SLUG_RE.match(slug)):
        raise CatalogError(f"{where} settings_page slug must use lowercase letters, digits, '_' or '-'")
    kind_methods = KIND_API_METHODS.get(manifest.get("kind_api"))

    sections = page.get("sections")
    if not isinstance(sections, list) or not 1 <= len(sections) <= SETTINGS_PAGE_MAX_SECTIONS:
        raise CatalogError(f"{where} settings_page sections must list 1 to {SETTINGS_PAGE_MAX_SECTIONS} sections")
    fields = {}
    section_ids = set()
    for section in sections:
        if not isinstance(section, dict):
            raise CatalogError(f"{where} settings_page sections entries must be objects")
        _page_unknown(where, section, SETTINGS_PAGE_SECTION_KEYS, f"section {section.get('id')}")
        section_id = section.get("id")
        if not isinstance(section_id, str) or not _SETTINGS_PAGE_ID_RE.match(section_id) or section_id in section_ids:
            raise CatalogError(f"{where} settings_page section id {section_id!r} is invalid or repeated")
        section_ids.add(section_id)
        _page_text(where, section.get("title"), f"section {section_id} title", limit=SETTINGS_PAGE_TITLE_MAX)
        _page_text(where, section.get("description"), f"section {section_id} description", optional=True)
        items = section.get("fields")
        if not isinstance(items, list) or not 1 <= len(items) <= SETTINGS_PAGE_MAX_FIELDS:
            raise CatalogError(
                f"{where} settings_page section {section_id} fields must list 1 to {SETTINGS_PAGE_MAX_FIELDS} fields"
            )
        for index, item in enumerate(items):
            key = _page_field(where, item, index)
            if key in fields:
                raise CatalogError(f"{where} settings_page field {key} is declared twice")
            fields[key] = item
    for section in sections:
        if "visible_when" in section:
            _page_visible_when(where, section["visible_when"], fields, f"section {section['id']}")
        for item in section["fields"]:
            if "visible_when" in item:
                _page_visible_when(where, item["visible_when"], fields, f"field {item['key']}")
            if item["type"] in ("model_picker", "choice", "service_picker") and "options_op" in item and (
                kind_methods is not None and item["options_op"] not in kind_methods
            ):
                raise CatalogError(f"{where} settings_page field {item['key']} options_op is not a method of its kind API")
            for dep in item.get("options_depends_on") or ():
                if dep not in fields or fields[dep]["type"] == "secret":
                    raise CatalogError(
                        f"{where} settings_page field {item['key']} options_depends_on names undeclared field {dep!r}"
                    )

    test_action = page.get("test_action")
    if test_action is not None:
        if not isinstance(test_action, dict) or set(test_action) != {"label", "op"}:
            raise CatalogError(f"{where} settings_page test_action must be an object with label and op")
        _page_text(where, test_action["label"], "test_action label", limit=SETTINGS_PAGE_TITLE_MAX)
        op = test_action["op"]
        if not isinstance(op, str) or not _SETTINGS_PAGE_ID_RE.match(op) or (
            kind_methods is not None and op not in kind_methods
        ):
            raise CatalogError(f"{where} settings_page test_action op must be a method of the plugin's kind API")

    service_keys = ("service_capability", "service_mode_field", "service_mode_value")
    present = [key for key in service_keys if key in page]
    if present and len(present) != len(service_keys):
        raise CatalogError(f"{where} settings_page {', '.join(service_keys)} must be declared together")
    if present:
        capability = page["service_capability"]
        if not isinstance(capability, str) or not _CAPABILITY_RE.match(capability) or capability.startswith("host."):
            raise CatalogError(f"{where} settings_page service_capability must look like name.v1")
        mode_key = page["service_mode_field"]
        controller = fields.get(mode_key) if isinstance(mode_key, str) else None
        if controller is None or controller["type"] != "choice":
            raise CatalogError(f"{where} settings_page service_mode_field must name a declared choice field")
        if page["service_mode_value"] not in {option["value"] for option in controller.get("options") or ()}:
            raise CatalogError(f"{where} settings_page service_mode_value must be one of its field's options")
    if "service_field" in page:
        if not present:
            raise CatalogError(f"{where} settings_page service_field needs service_capability")
        picker = fields.get(page["service_field"])
        if picker is None or picker["type"] not in ("service_picker", "text"):
            raise CatalogError(f"{where} settings_page service_field must name a declared service_picker field")
    if any(item["type"] == "service_picker" for item in fields.values()) and not present:
        raise CatalogError(f"{where} settings_page a service_picker field needs service_capability")
    if "origin_field" in page:
        origin = fields.get(page["origin_field"])
        if origin is None or origin["type"] != "text":
            raise CatalogError(f"{where} settings_page origin_field must name a declared text field")
    if any(item.get("origin_bound_secret") is True for item in fields.values()) and "origin_field" not in page:
        raise CatalogError(f"{where} settings_page an origin_bound_secret field needs origin_field")

    actions = {}
    raw_actions = page.get("actions", [])
    if not isinstance(raw_actions, list) or len(raw_actions) > SETTINGS_PAGE_MAX_ACTIONS:
        raise CatalogError(f"{where} settings_page actions must list at most {SETTINGS_PAGE_MAX_ACTIONS} actions")
    for action in raw_actions:
        action_id = _page_action(where, action, fields, section_ids, kind_methods, manifest.get("kind_api"))
        if action_id in actions:
            raise CatalogError(f"{where} settings_page action {action_id} is declared twice")
        actions[action_id] = action
    for item in fields.values():
        for ref in ("download_action", "delete_action"):
            if ref in item and item[ref] not in actions:
                raise CatalogError(f"{where} settings_page field {item['key']} {ref} must name a declared action")

    assets = page.get("local_assets", [])
    if not isinstance(assets, list) or len(assets) > SETTINGS_PAGE_MAX_ASSETS:
        raise CatalogError(f"{where} settings_page local_assets must list at most {SETTINGS_PAGE_MAX_ASSETS} rules")
    for index, asset in enumerate(assets):
        _page_asset(where, index, asset, fields, actions)
    if assets and "data_dir" not in (manifest.get("permissions") or []):
        raise CatalogError(f"{where} settings_page local_assets needs the data_dir permission")

    # A page renders the settings the host stores, so the two must not drift: every page field is a declared
    # setting of the same secrecy, and every declared setting has a place on the page.
    settings = manifest.get("settings")
    if isinstance(settings, dict) and isinstance(settings.get("fields"), list):
        declared = {item.get("key"): item for item in settings["fields"] if isinstance(item, dict)}
        missing = sorted(set(fields) - set(declared))
        if missing:
            raise CatalogError(f"{where} settings_page shows fields settings does not declare: {', '.join(missing)}")
        unplaced = sorted(set(declared) - set(fields))
        if unplaced:
            raise CatalogError(f"{where} settings declares fields the settings_page does not show: {', '.join(unplaced)}")
        for key, item in fields.items():
            stored_secret = declared[key].get("type") == "secret" or declared[key].get("secret") is True
            if (item["type"] == "secret") != stored_secret:
                raise CatalogError(f"{where} settings_page field {key} must be a secret exactly when settings stores it as one")


PLUGIN_UI_KEYS = frozenset({"entry", "media_panel", "settings_panel", "pages", "widgets"})
PLUGIN_UI_MEDIA_PANEL_KEYS = frozenset({"label", "icon", "media_types"})
PLUGIN_UI_SETTINGS_PANEL_KEYS = frozenset({"entry", "label", "full_bleed"})
PLUGIN_UI_PAGE_KEYS = frozenset({"id", "label", "entry", "icon", "full_bleed"})
PLUGIN_UI_WIDGET_KEYS = frozenset({"id", "label", "entry", "size", "height"})
PLUGIN_UI_MEDIA_TYPES = frozenset({"movie", "series", "episode", "source", "sports", "sports_event"})
PLUGIN_UI_SLOT_LABEL_MAX = 48
PLUGIN_UI_MAX_PAGES = 2
PLUGIN_UI_MAX_WIDGETS = 2
PLUGIN_UI_ICON_ALLOWLIST = frozenset({
    "puzzle", "plug", "wrench", "sliders", "bolt", "clock", "list", "table",
    "chart", "activity", "file", "folder", "search", "globe", "film", "tv",
})
PLUGIN_UI_WIDGET_SIZES = frozenset({"half", "full"})
PLUGIN_UI_WIDGET_HEIGHT_MIN = 160
PLUGIN_UI_WIDGET_HEIGHT_MAX = 480
_PLUGIN_UI_ICON_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,31}\Z")
_PLUGIN_UI_SLOT_ID_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,31}\Z")


def _ui_label_text(where, value, field, *, limit):
    _page_text(where, value, field, limit=limit)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise CatalogError(f"{where} {field} must not contain control characters")
    return value


def _validate_ui_html_entry(where, value, field):
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{where} {field} must be a non-empty relative path under ui/")
    if (
        value.startswith("/")
        or "\\" in value
        or value != value.strip()
        or any(ch in value for ch in ("#", "?", "%"))
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise CatalogError(f"{where} {field} must be a clean relative path under ui/")
    safe_entry = safe_rel_path(value, allow_python=False)
    filename = PurePosixPath(safe_entry).name
    if (
        not safe_entry.startswith("ui/")
        or not filename.endswith(".html")
        or len(filename) <= 5
        or set(filename[:-5]) == {"."}
    ):
        raise CatalogError(f"{where} {field} must be a relative path under ui/ ending in .html")
    return safe_entry


def _validate_ui_slot_items(where, raw_items, kind, *, allowed_keys, max_items, default_entry):
    field = f"ui.{kind}"
    if not isinstance(raw_items, list):
        raise CatalogError(f"{where} {field} must be a list")
    if not raw_items or len(raw_items) > max_items:
        raise CatalogError(f"{where} {field} must list between 1 and {max_items} items")
    seen_ids = set()
    validated = []
    for index, item in enumerate(raw_items):
        prefix = f"{field}[{index}]"
        if not isinstance(item, dict):
            raise CatalogError(f"{where} {prefix} must be an object")
        unknown = sorted(str(k) for k in item if k not in allowed_keys)
        if unknown:
            raise CatalogError(f"{where} {prefix} names an unknown key: {', '.join(unknown)}")
        slot_id = item.get("id")
        if not isinstance(slot_id, str):
            raise CatalogError(f"{where} {prefix}.id must be a string")
        if slot_id in _RESERVED_OPTION_SLOTS:
            raise CatalogError(f"{where} {prefix}.id cannot use reserved name {slot_id!r}")
        if not _PLUGIN_UI_SLOT_ID_RE.match(slot_id):
            raise CatalogError(f"{where} {prefix}.id must match ^[a-z][a-z0-9_-]{{0,31}}$")
        if slot_id in seen_ids:
            raise CatalogError(f"{where} {field} declares duplicate id {slot_id!r}")
        seen_ids.add(slot_id)
        _ui_label_text(where, item.get("label"), f"{prefix}.label", limit=PLUGIN_UI_SLOT_LABEL_MAX)
        if "entry" in item:
            _validate_ui_html_entry(where, item["entry"], f"{prefix}.entry")
        elif default_entry is None:
            raise CatalogError(f"{where} {prefix}.entry is required when ui.entry is omitted")
        validated.append((prefix, item))
    return validated


def validate_plugin_ui(where, manifest):
    """Validate optional schema-2 plugin 'ui' block (sandboxed static assets under ui/)."""
    if "ui" not in manifest:
        return
    ui = manifest["ui"]
    if not isinstance(ui, dict):
        raise CatalogError(f"{where} ui must be an object")
    unknown = sorted(str(k) for k in ui if k not in PLUGIN_UI_KEYS)
    if unknown:
        raise CatalogError(f"{where} ui names an unknown key: {', '.join(unknown)}")
    default_entry = _validate_ui_html_entry(where, ui["entry"], "ui.entry") if "entry" in ui else None
    panel = settings_panel = pages = widgets = None
    if "media_panel" in ui:
        panel = ui["media_panel"]
        if not isinstance(panel, dict):
            raise CatalogError(f"{where} ui.media_panel must be an object")
        if default_entry is None:
            raise CatalogError(f"{where} ui.entry is required when ui.media_panel is declared")
        unknown_p = sorted(str(k) for k in panel if k not in PLUGIN_UI_MEDIA_PANEL_KEYS)
        if unknown_p:
            raise CatalogError(f"{where} ui.media_panel names an unknown key: {', '.join(unknown_p)}")
        _ui_label_text(where, panel.get("label"), "ui.media_panel.label", limit=SETTINGS_PAGE_TITLE_MAX)
        if "icon" in panel:
            icon = panel["icon"]
            if not isinstance(icon, str) or not _PLUGIN_UI_ICON_RE.match(icon):
                raise CatalogError(f"{where} ui.media_panel.icon must be a lowercase icon identifier")
        media_types = _plugin_string_list(where, panel.get("media_types"), "ui.media_panel.media_types")
        if not media_types:
            raise CatalogError(f"{where} ui.media_panel.media_types must not be empty")
        bad_types = sorted(set(media_types) - PLUGIN_UI_MEDIA_TYPES)
        if bad_types:
            raise CatalogError(f"{where} ui.media_panel.media_types names unsupported types: {', '.join(bad_types)}")
    if "settings_panel" in ui:
        settings_panel = ui["settings_panel"]
        if not isinstance(settings_panel, dict):
            raise CatalogError(f"{where} ui.settings_panel must be an object")
        unknown_sp = sorted(str(k) for k in settings_panel if k not in PLUGIN_UI_SETTINGS_PANEL_KEYS)
        if unknown_sp:
            raise CatalogError(f"{where} ui.settings_panel names an unknown key: {', '.join(unknown_sp)}")
        if "entry" in settings_panel:
            _validate_ui_html_entry(where, settings_panel.get("entry"), "ui.settings_panel.entry")
        elif default_entry is None:
            raise CatalogError(f"{where} ui.settings_panel.entry is required when ui.entry is omitted")
        if "label" in settings_panel:
            _ui_label_text(where, settings_panel.get("label"), "ui.settings_panel.label", limit=SETTINGS_PAGE_TITLE_MAX)
        if "full_bleed" in settings_panel and not isinstance(settings_panel["full_bleed"], bool):
            raise CatalogError(f"{where} ui.settings_panel.full_bleed must be true or false")
    if "pages" in ui:
        pages = ui["pages"]
        for prefix, item in _validate_ui_slot_items(
            where,
            pages,
            "pages",
            allowed_keys=PLUGIN_UI_PAGE_KEYS,
            max_items=PLUGIN_UI_MAX_PAGES,
            default_entry=default_entry,
        ):
            if "icon" in item:
                icon = item["icon"]
                if not isinstance(icon, str) or icon not in PLUGIN_UI_ICON_ALLOWLIST:
                    raise CatalogError(f"{where} {prefix}.icon must be an allowed icon identifier")
            if "full_bleed" in item and not isinstance(item["full_bleed"], bool):
                raise CatalogError(f"{where} {prefix}.full_bleed must be true or false")
    if "widgets" in ui:
        widgets = ui["widgets"]
        for prefix, item in _validate_ui_slot_items(
            where,
            widgets,
            "widgets",
            allowed_keys=PLUGIN_UI_WIDGET_KEYS,
            max_items=PLUGIN_UI_MAX_WIDGETS,
            default_entry=default_entry,
        ):
            if "size" in item:
                size = item["size"]
                if not isinstance(size, str) or size not in PLUGIN_UI_WIDGET_SIZES:
                    raise CatalogError(f"{where} {prefix}.size must be 'half' or 'full'")
            if "height" in item:
                height = item["height"]
                if (
                    isinstance(height, bool)
                    or not isinstance(height, int)
                    or not (PLUGIN_UI_WIDGET_HEIGHT_MIN <= height <= PLUGIN_UI_WIDGET_HEIGHT_MAX)
                ):
                    raise CatalogError(
                        f"{where} {prefix}.height must be an integer between "
                        f"{PLUGIN_UI_WIDGET_HEIGHT_MIN} and {PLUGIN_UI_WIDGET_HEIGHT_MAX}"
                    )
    if default_entry is None and panel is None and settings_panel is None and pages is None and widgets is None:
        raise CatalogError(f"{where} ui must declare entry or at least one UI slot")


def validate_plugin_envelope(where, manifest):
    """Check a plugin manifest's envelope the way the 2.8 host's manifest parser does."""
    schema_ref = manifest.get("$schema")
    if schema_ref is not None:
        schema_ref = _plugin_text(where, schema_ref, "$schema")
        if len(schema_ref) > 2048 or any(ord(ch) < 32 for ch in schema_ref):
            raise CatalogError(f"{where} $schema must be a clean string")
    if manifest.get("schema_version") != PLUGIN_SCHEMA_VERSION:
        raise CatalogError(f"{where} schema_version must be {PLUGIN_SCHEMA_VERSION}")
    plugin_id = _plugin_text(where, manifest.get("id"), "id")
    if not _PLUGIN_ID_RE.match(plugin_id):
        raise CatalogError(f"{where} id must use lowercase plugin id syntax")
    legacy_id = manifest.get("provider_id")
    if legacy_id is not None and legacy_id != plugin_id:
        raise CatalogError(f"{where} provider_id, when present, must equal id")
    kind = _plugin_text(where, manifest.get("kind"), "kind")
    if not _PLUGIN_KIND_RE.match(kind):
        raise CatalogError(f"{where} kind must use lowercase kind syntax")
    kind_api = _plugin_text(where, manifest.get("kind_api"), "kind_api")
    api_match = _PLUGIN_KIND_API_RE.match(kind_api)
    if not api_match:
        raise CatalogError(f"{where} kind_api must look like bazarr.<kind>.v<major>")
    if api_match.group("kind") != kind:
        raise CatalogError(f"{where} kind_api {kind_api} does not belong to kind {kind}")
    _plugin_text(where, manifest.get("name"), "name")
    author = manifest.get("author")
    if author is not None:
        if (
            not isinstance(author, str)
            or not author.strip()
            or len(author.strip()) > 120
            or any(
                ord(ch) < 0x20 or ord(ch) == 0x7F or (ch.isspace() and ch != " ")
                for ch in author
            )
        ):
            raise CatalogError(f"{where} author must be a clean non-empty string up to 120 characters")
    for url_field in ("docs_url", "repository", "homepage"):
        raw_url = manifest.get(url_field)
        if raw_url is not None:
            if (
                not isinstance(raw_url, str)
                or not raw_url
                or len(raw_url) > 2048
                or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url)
            ):
                raise CatalogError(f"{where} {url_field} must be a clean http or https URL")
            try:
                parsed_url = urllib.parse.urlsplit(raw_url)
                _ = parsed_url.port
            except ValueError as exc:
                raise CatalogError(f"{where} {url_field} must be a clean http or https URL") from exc
            if (
                parsed_url.scheme not in ("http", "https")
                or not parsed_url.hostname
                or parsed_url.username is not None
                or parsed_url.password is not None
                or "@" in parsed_url.netloc
            ):
                raise CatalogError(f"{where} {url_field} must be an http or https URL")
    version = _plugin_text(where, manifest.get("version"), "version")
    if not _BUNDLE_VERSION_RE.match(version) or version in (".", ".."):
        raise CatalogError(
            f"{where} version must be a safe identifier (letters, digits, '.', '_', '-', '+', '!', '~')"
        )
    min_host_version = manifest.get("min_host_version")
    if min_host_version is not None:
        if not isinstance(min_host_version, str) or not _SEMVER_RE.match(min_host_version):
            raise CatalogError(f"{where} min_host_version must be a semantic version such as 2.8.0")
    min_sdk_version = manifest.get("min_sdk_version")
    if min_sdk_version is not None:
        if not isinstance(min_sdk_version, str) or not _SEMVER_RE.match(min_sdk_version):
            raise CatalogError(f"{where} min_sdk_version must be a semantic version such as 0.3.0")

    runtime = manifest.get("runtime")
    if runtime is None:
        artifact, process = "python", "worker"
    else:
        if not isinstance(runtime, dict):
            raise CatalogError(f"{where} runtime must be an object")
        artifact = _plugin_text(where, runtime.get("artifact"), "runtime.artifact")
        process = _plugin_text(where, runtime.get("process"), "runtime.process")
        if (artifact, process) not in PLUGIN_RUNTIMES:
            raise CatalogError(f"{where} runtime {artifact} run as {process} is not a supported combination")

    _validate_plugin_settings(where, manifest)
    if kind == "subtitle_provider":
        secret_fields = manifest.get("secret_fields", [])
        if not isinstance(secret_fields, list) or any(not isinstance(item, str) for item in secret_fields):
            raise CatalogError(f"{where} secret_fields must be a string list")
        if manifest.get("config_schema") is None:
            if secret_fields:
                raise CatalogError(f"{where} secret_fields requires a matching config_schema declaration")
        else:
            config_schema = manifest["config_schema"]
            if not isinstance(config_schema, dict):
                raise CatalogError(f"{where} config_schema must be an object")
            validate_config_schema(where, config_schema, secret_fields)
        if manifest.get("supported_media") is not None:
            supported_media = manifest["supported_media"]
            if (
                not isinstance(supported_media, list)
                or not supported_media
                or any(item not in ALLOWED_MEDIA for item in supported_media)
            ):
                raise CatalogError(f"{where} supported_media is invalid")
        if manifest.get("languages") is not None:
            languages = manifest["languages"]
            if not isinstance(languages, list) or any(not isinstance(item, str) for item in languages):
                raise CatalogError(f"{where} languages must be a string list")
    provides = _plugin_capabilities(where, manifest.get("provides"), "provides")
    if any(item.startswith("host.") for item in provides):
        raise CatalogError(f"{where} a plugin cannot provide a host capability")
    _plugin_capabilities(where, manifest.get("requires"), "requires")

    requires_option_slot = manifest.get("requires_option_slot")
    if requires_option_slot is not None:
        slot = _plugin_text(where, requires_option_slot, "requires_option_slot").strip()
        if slot != requires_option_slot:
            raise CatalogError(f"{where} requires_option_slot must not have leading or trailing whitespace")
        if slot in _RESERVED_OPTION_SLOTS:
            raise CatalogError(f"{where} requires_option_slot cannot use reserved name {slot!r}")
        if not _OPTION_SLOT_RE.match(slot):
            raise CatalogError(f"{where} requires_option_slot must match ^[a-z][a-z0-9_-]{{0,63}}$")

    requires_provides = _plugin_capabilities(where, manifest.get("requires_provides"), "requires_provides")
    for item in requires_provides:
        if item.startswith("host."):
            raise CatalogError(f"{where} requires_provides entry {item!r} must be a plugin capability, not a host capability")

    extends = manifest.get("extends")
    if extends is not None:
        if not isinstance(extends, dict):
            raise CatalogError(f"{where} extends must be an object with id and capability")
        extends_id = _plugin_text(where, extends.get("id"), "extends.id")
        if not _PLUGIN_ID_RE.match(extends_id):
            raise CatalogError(f"{where} extends.id must be a plugin id")
        capability = _plugin_text(where, extends.get("capability"), "extends.capability")
        if not _CAPABILITY_RE.match(capability) or capability.startswith("host."):
            raise CatalogError(f"{where} extends.capability must be a plugin capability such as ai_translator.backend.v1")
        if extends_id == plugin_id:
            raise CatalogError(f"{where} a plugin cannot extend itself")

    permissions = _plugin_string_list(where, manifest.get("permissions"), "permissions")
    unknown = sorted(set(permissions) - PLUGIN_PERMISSIONS)
    if unknown:
        raise CatalogError(f"{where} permissions names an unknown permission: {', '.join(unknown)}")

    platforms = manifest.get("platforms")
    if platforms is None:
        platforms = ["any"]
    else:
        platforms = _plugin_string_list(where, platforms, "platforms")
        if not platforms:
            raise CatalogError(f"{where} platforms must not be empty")
        unknown = sorted(set(platforms) - PLUGIN_PLATFORMS)
        if unknown:
            raise CatalogError(f"{where} platforms names an unknown platform: {', '.join(unknown)}")
        if "any" in platforms and len(platforms) > 1:
            raise CatalogError(f"{where} platforms lists 'any' together with specific platforms")
    if artifact == "archive" and "any" in platforms:
        raise CatalogError(
            f"{where} runtime {artifact} run as {process} ships a native build per platform, "
            "so platforms must name the platforms it is built for, not any"
        )
    if artifact == "oci" and "docker" not in permissions:
        raise CatalogError(
            f"{where} runtime {artifact} run as {process} starts a managed container, so permissions must include docker"
        )
    _validate_plugin_login(where, manifest, permissions)
    _plugin_endpoints(where, manifest.get("endpoints"), "endpoints")
    for tag in _plugin_string_list(where, manifest.get("python_tags"), "python_tags"):
        if not _PYTHON_TAG_RE.match(tag):
            raise CatalogError(f"{where} python_tags entry {tag!r} must be a tag such as cp315 or py3")
    validate_service_spec(where, manifest)
    validate_settings_page(where, manifest)
    validate_plugin_ui(where, manifest)


def discover_plugin_dirs(root):
    plugins_root = root / "plugins"
    if not plugins_root.is_dir():
        return []
    found = []
    for path in sorted(plugins_root.iterdir()):
        if path.name == "__pycache__":
            continue
        if not path.is_dir() or path.is_symlink():
            raise CatalogError(f"unexpected entry in plugins/: {path.name}")
        if not (path / PLUGIN_MANIFEST_FILE).is_file():
            raise CatalogError(f"plugins/{path.name} has no {PLUGIN_MANIFEST_FILE}")
        found.append(path)
    return found


def plugin_bundle_files(plugin_dir):
    """The files a plugin bundle carries: everything beside the manifest, as POSIX paths."""
    files = []
    for path in sorted(plugin_dir.rglob("*")):
        if "__pycache__" in path.parts:
            continue
        if path.is_symlink():
            raise CatalogError(f"symlink not allowed: {path}")
        if not path.is_file():
            continue
        relative = path.relative_to(plugin_dir).as_posix()
        if relative == PLUGIN_MANIFEST_FILE:
            continue
        files.append(relative)
    return files


def refresh_plugin_manifest(plugin_dir):
    manifest = read_json(plugin_dir / PLUGIN_MANIFEST_FILE)
    if not isinstance(manifest, dict):
        raise CatalogError(f"{plugin_dir / PLUGIN_MANIFEST_FILE} must be an object")
    manifest["files"] = {rel: file_sha256(plugin_dir / rel) for rel in plugin_bundle_files(plugin_dir)}
    manifest["bundle_sha256"] = bundle_sha256(manifest, plugin_dir)
    return manifest


def validate_plugin(root, plugin_dir, seen_ids):
    manifest_path = plugin_dir / PLUGIN_MANIFEST_FILE
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise CatalogError(f"{manifest_path} must be an object")
    validate_plugin_envelope(manifest_path, manifest)
    plugin_id = manifest["id"]
    if plugin_dir.name != plugin_id:
        raise CatalogError(f"{manifest_path} id must match its directory name {plugin_dir.name}")
    if plugin_id in seen_ids:
        raise CatalogError(f"duplicate plugin or provider id: {plugin_id}")
    seen_ids.add(plugin_id)

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise CatalogError(f"{manifest_path} files must be a non-empty object")
    declared_files = set()
    for relative_path, expected in files.items():
        safe_path = safe_rel_path(relative_path, allow_python=False)
        if safe_path in (RESERVED_BUNDLE_FILE, PLUGIN_MANIFEST_FILE):
            raise CatalogError(f"{manifest_path} files must not list {safe_path}")
        declared_files.add(safe_path)
        file_path = plugin_dir / safe_path
        if file_path.is_symlink():
            raise CatalogError(f"symlink not allowed: {file_path}")
        if not file_path.is_file():
            raise CatalogError(f"missing declared file: {file_path}")
        if expected != file_sha256(file_path):
            raise CatalogError(f"sha mismatch for {safe_path}")
    for relative in plugin_bundle_files(plugin_dir):
        if relative not in declared_files:
            raise CatalogError(f"undeclared file in plugin bundle: {plugin_id}/{relative}")
    runtime = manifest.get("runtime") or {}
    if (runtime.get("artifact", "python"), runtime.get("process", "worker")) == ("python", "worker"):
        # A Python bundle run as a worker is started from its entry point, so the entry module has
        # to be one of the bundle's files, exactly as a provider's is.
        for field in ("entry_module", "entry_class"):
            if not isinstance(manifest.get(field), str) or not manifest[field]:
                raise CatalogError(f"{manifest_path} {field} must be a non-empty string")
        if not _ENTRY_MODULE_RE.match(manifest["entry_module"]):
            raise CatalogError(f"{manifest_path} entry_module must be a simple Python module name")
        entry_file = safe_rel_path(f"{manifest['entry_module']}.py")
        if entry_file not in declared_files:
            raise CatalogError(f"{manifest_path} entry_module must resolve to a declared file: {entry_file}")
    ui_block = manifest.get("ui")
    if isinstance(ui_block, dict):
        if isinstance(ui_block.get("entry"), str):
            ui_entry = safe_rel_path(ui_block["entry"], allow_python=False)
            if ui_entry not in declared_files:
                raise CatalogError(f"{manifest_path} ui.entry must resolve to a declared file: {ui_entry}")
        sp_block = ui_block.get("settings_panel")
        if isinstance(sp_block, dict) and isinstance(sp_block.get("entry"), str):
            sp_entry = safe_rel_path(sp_block["entry"], allow_python=False)
            if sp_entry not in declared_files:
                raise CatalogError(f"{manifest_path} ui.settings_panel.entry must resolve to a declared file: {sp_entry}")
        for slot_kind in ("pages", "widgets"):
            slot_items = ui_block.get(slot_kind)
            if isinstance(slot_items, list):
                for index, slot_item in enumerate(slot_items):
                    if isinstance(slot_item, dict) and isinstance(slot_item.get("entry"), str):
                        slot_entry = safe_rel_path(slot_item["entry"], allow_python=False)
                        if slot_entry not in declared_files:
                            raise CatalogError(
                                f"{manifest_path} ui.{slot_kind}[{index}].entry must resolve to a declared file: {slot_entry}"
                            )
    if manifest.get("bundle_sha256") != bundle_sha256(manifest, plugin_dir):
        raise CatalogError(f"{manifest_path} bundle_sha256 is stale")

    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("type") != "github":
        raise CatalogError(f"{manifest_path} source.type must be github")
    if source.get("repo") != "LavX/bazarr-plugin-catalog":
        raise CatalogError(f"{manifest_path} source.repo must be LavX/bazarr-plugin-catalog")
    if source.get("ref") != "main":
        raise CatalogError(f"{manifest_path} source.ref must be main")
    if not isinstance(source.get("commit"), str) or not _HEX_COMMIT_RE.match(source["commit"]):
        raise CatalogError(f"{manifest_path} source.commit must be a 40 char SHA placeholder or commit")
    expected_path = plugin_dir.relative_to(root).as_posix()
    if safe_rel_path(source.get("path"), allow_python=False) != expected_path:
        raise CatalogError(f"{manifest_path} source.path must be {expected_path}")

    dependencies = manifest.get("dependencies", {})
    validate_dependency_lock(manifest_path, dependencies)
    validate_baked_wheels(manifest_path, plugin_dir, declared_files, dependencies)
    return manifest


def _wheel_identity(filename):
    """(normalized distribution name, version) from a wheel file name, or None when it is not one."""
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or not all(parts):
        return None
    return re.sub(r"[-_.]+", "-", parts[0]).lower(), parts[1].replace("_", "-")


def validate_baked_wheels(manifest_path, plugin_dir, declared_files, dependencies):
    """A plugin bundle that carries wheels carries exactly the ones its dependency lock names.

    Every file under ``wheels/`` is a wheel of a locked dependency, at the locked version, with a sha256 the
    lock lists, and every locked dependency has one. A wheel the lock does not name would be signed and
    served with the bundle, so it is refused here.
    """
    baked = sorted(path for path in declared_files if path == "wheels" or path.startswith("wheels/"))
    if not baked:
        return
    locked = {}
    for requirement in dependencies.get("requirements", []):
        key = re.sub(r"[-_.]+", "-", requirement["name"]).lower()
        locked[key] = requirement
    covered = set()
    for relative in baked:
        filename = relative.removeprefix("wheels/")
        identity = _wheel_identity(filename) if "/" not in filename else None
        if identity is None:
            raise CatalogError(f"{manifest_path} {relative} is not a wheel directly under wheels/")
        requirement = locked.get(identity[0])
        if requirement is None:
            raise CatalogError(f"{manifest_path} {relative} is not a locked dependency")
        if identity[1] != requirement["version"]:
            raise CatalogError(f"{manifest_path} {relative} is not the locked version {requirement['version']}")
        if f"sha256:{file_sha256(plugin_dir / relative)}" not in {digest.lower() for digest in requirement["hashes"]}:
            raise CatalogError(f"{manifest_path} {relative} is not among the hashes locked for {requirement['name']}")
        covered.add(identity[0])
    missing = sorted(set(locked) - covered)
    if missing:
        raise CatalogError(f"{manifest_path} locks {', '.join(missing)} but wheels/ carries no wheel of it")


def build_plugins(root, taken_ids=(), write_manifests=False):
    """The validated plugin manifests, sorted by id. Nothing here touches catalog.json."""
    root = Path(root).resolve()
    seen_ids = set(taken_ids)
    manifests = []
    for plugin_dir in discover_plugin_dirs(root):
        if write_manifests:
            (plugin_dir / PLUGIN_MANIFEST_FILE).write_text(dump_json(refresh_plugin_manifest(plugin_dir)), encoding="utf-8")
        manifests.append(validate_plugin(root, plugin_dir, seen_ids))
    manifests.sort(key=lambda item: item["id"])
    return manifests


def provider_ids(catalog):
    return {item["manifest"]["provider_id"] for item in catalog["providers"]}


def _refuse_control_characters(label, text, categories=("Cc", "Cs")):
    """Control characters (NUL, escapes, line breaks, tabs) and lone surrogates have no place in a version or a reason."""
    for char in text:
        if unicodedata.category(char) in categories:
            raise CatalogError(f"{label} must not hold control characters or lone surrogates (found U+{ord(char):04X})")


def _revocation_entry(where, item):
    if not isinstance(item, dict):
        raise CatalogError(f"{where} must be an object")
    unknown = sorted(str(name) for name in item if name not in REVOCATION_FIELDS)
    if unknown:
        raise CatalogError(f"{where} has fields a host does not know: {', '.join(unknown)}")
    for name, value in item.items():
        if value is None:
            raise CatalogError(f"{where} {name} must not be null, leave the field out instead")
        if not isinstance(value, str):
            raise CatalogError(f"{where} {name} must be text")
    plugin_id = item.get("id")
    # fullmatch, never match: "$" also matches before a trailing newline, and the host refuses such an id.
    if plugin_id is None or not _PROVIDER_ID_RE.fullmatch(plugin_id):
        raise CatalogError(f"{where} id is required and must look like a plugin id")
    entry = {"id": plugin_id}
    if "version" in item:
        version = item["version"]
        # A version also takes no format characters (zero-width space, joiners, bidi marks): they
        # make two releases look alike and never match the release a person meant.
        _refuse_control_characters(f"{where} version", version, ("Cc", "Cs", "Cf"))
        if not version.strip() or version != " ".join(version.split()):
            raise CatalogError(f"{where} version must be text with no blank or padding, or be left out to revoke every release")
        if len(version) > REVOCATION_MAX_VERSION:
            raise CatalogError(f"{where} version is longer than {REVOCATION_MAX_VERSION} characters")
        entry["version"] = version
    if "reason" in item:
        _refuse_control_characters(f"{where} reason", item["reason"])
        reason = " ".join(item["reason"].split())
        if not reason:
            raise CatalogError(f"{where} reason must not be blank, leave the field out instead")
        if len(reason) > REVOCATION_MAX_REASON:
            raise CatalogError(f"{where} reason is longer than {REVOCATION_MAX_REASON} characters, put the point first and shorten it")
        entry["reason"] = reason
    if "revoked_at" in item:
        stamp = item["revoked_at"]
        try:
            valid = bool(_REVOCATION_TIMESTAMP_RE.fullmatch(stamp)) and datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            valid = False
        if not valid:
            raise CatalogError(f"{where} revoked_at must look like 2026-12-31T00:00:00Z")
        entry["revoked_at"] = stamp
    return entry


def load_revocations(root):
    """The revocation list the tree carries, as the entries the signed feed publishes, or None.

    None means the tree has no revocations.json, so the feed carries no field. A file that holds
    an empty array is a list on purpose: the feed then carries ``"revocations": []``. Entries are
    sorted by id, then by version with an entry that has no version first, so a tree gives one
    list. Any entry that breaks the host's rules fails the build, because the host refuses a
    whole catalog over one bad entry.
    """
    path = Path(root).resolve() / REVOCATIONS_FILE
    if not path.is_file():
        return None
    data = read_json(path)
    if not isinstance(data, list):
        raise CatalogError(f"{REVOCATIONS_FILE} must be a JSON array of entries")
    if len(data) > REVOCATIONS_MAX_ENTRIES:
        raise CatalogError(f"{REVOCATIONS_FILE} holds at most {REVOCATIONS_MAX_ENTRIES} entries")
    entries = [_revocation_entry(f"{REVOCATIONS_FILE} entry {index}", item) for index, item in enumerate(data)]
    seen = set()
    for entry in entries:
        key = (entry["id"], entry.get("version"))
        if key in seen:
            raise CatalogError(f"{REVOCATIONS_FILE} lists {entry['id']} {entry.get('version', '(every release)')} twice")
        seen.add(key)
    entries.sort(key=lambda entry: (entry["id"], "version" in entry, entry.get("version", "")))
    check_host_reads(entries)
    return entries


def check_revocations_not_lost(root):
    """Fail when the tree has no revocations.json but a committed signed body carries a non-empty list.

    validate does not know which branch it runs on, so it looks at the signed body of every channel
    in the tree. A signing run would refuse the same tree, but this fails the pull request first.
    Lifting every entry on purpose is a revocations.json that holds [].
    """
    root = Path(root).resolve()
    if (root / REVOCATIONS_FILE).is_file():
        return
    for channel in SIGNED_FEED_CHANNELS:
        body_path = root / "signed" / channel / "catalog.json"
        if not body_path.is_file():
            continue
        held = read_json(body_path)
        held = held.get("revocations") if isinstance(held, dict) else None
        if isinstance(held, list) and held:
            raise CatalogError(
                f"signed/{channel}/catalog.json carries {len(held)} revocation(s) but {REVOCATIONS_FILE} is missing: "
                f"restore it, or set it to [] to lift every entry on purpose"
            )


def check_host_reads(entries):
    """Run the list through the vendored copy of the host's parser: whatever it refuses, the feed must not carry."""
    try:
        parsed = host_revocation.parse(entries)
    except host_revocation.RevocationFormatError as exc:
        raise CatalogError(f"a host would refuse the revocation list: {exc}") from exc
    if entries is not None and [item.as_record() for item in parsed] != entries:
        raise CatalogError("a host would read the revocation list differently from how it is written")


def build_signed_feed(root, channel):
    """The unsigned body of signed/<channel>/catalog.json.

    The four fields a signing run stamps (signed_version, not_before, expires and
    source_commit) are left out. The providers are the ones catalog.json carries, so the
    two feeds cannot drift, and the plugins come sorted by id. The same tree always gives
    the same body. When the tree has a revocations.json the body also carries its entries as
    "revocations"; without one the field is left out.
    """
    if channel not in SIGNED_FEED_CHANNELS:
        raise CatalogError(f"channel must be one of {', '.join(SIGNED_FEED_CHANNELS)}")
    root = Path(root).resolve()
    catalog = build_catalog(root)
    plugins = build_plugins(root, taken_ids=provider_ids(catalog))
    body = {
        "schema_version": SIGNED_FEED_SCHEMA_VERSION,
        "name": CATALOG_NAME,
        "channel": channel,
        "providers": catalog["providers"],
        "plugins": [{"manifest": manifest} for manifest in plugins],
    }
    revocations = load_revocations(root)
    if revocations is not None:
        body["revocations"] = revocations
    return body


def load_provider_class(provider_dir, manifest):
    path = provider_dir / f"{manifest['entry_module']}.py"
    spec = importlib.util.spec_from_file_location("provider_under_test", path)
    if spec is None or spec.loader is None:
        raise CatalogError(f"cannot import provider module: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise CatalogError(f"cannot import provider module {path}: {exc}") from exc
    cls = getattr(module, manifest["entry_class"], None)
    if cls is None:
        raise CatalogError(f"missing provider class: {manifest['entry_class']}")
    return cls


def _load_config(config_file=None, config_json=None, secret_specs=None, defaults=None):
    config = dict(defaults or {})
    if config_file:
        file_config = read_json(Path(config_file))
        if not isinstance(file_config, dict):
            raise CatalogError("--config-file must contain a JSON object")
        config.update(file_config)
    if config_json:
        try:
            inline_config = json.loads(config_json)
        except json.JSONDecodeError as exc:
            raise CatalogError(f"--config-json must be a JSON object: {exc}") from exc
        if not isinstance(inline_config, dict):
            raise CatalogError("--config-json must be a JSON object")
        config.update(inline_config)
    for spec in secret_specs or []:
        if "=" not in spec:
            raise CatalogError("--secret must use FIELD=ENV_VAR")
        field, env_var = spec.split("=", 1)
        if not _CONFIG_KEY_RE.match(field):
            raise CatalogError(f"--secret field is invalid: {field}")
        if not env_var:
            raise CatalogError("--secret requires an environment variable name")
        if env_var not in os.environ:
            raise CatalogError(f"environment variable is not set: {env_var}")
        config[field] = os.environ[env_var]
    return config


def _load_video_fixtures(paths):
    if not paths:
        return [dict(item) for item in DEFAULT_SMOKE_VIDEOS]
    videos = []
    for path in paths:
        payload = read_json(Path(path))
        if isinstance(payload, dict):
            videos.append(payload)
        elif isinstance(payload, list) and all(isinstance(item, dict) for item in payload):
            videos.extend(payload)
        else:
            raise CatalogError(f"video fixture must be an object or object list: {path}")
    if not videos:
        raise CatalogError("at least one video fixture is required")
    return videos


def _language_payloads(language_codes):
    codes = language_codes or ["eng"]
    return [{"alpha3": code, "hi": False, "forced": False} for code in codes]


def _language_code_parts(language):
    alpha3 = str(language.get("alpha3") or "")
    country = str(language.get("country_alpha2") or language.get("country") or "").upper()
    if "-" in alpha3 and not country:
        alpha3, country = alpha3.split("-", 1)
        country = country.upper()
    return alpha3, country


def _language_matches_requested(candidate_language, requested_languages):
    if not isinstance(candidate_language, dict):
        return False
    candidate_alpha3 = candidate_language.get("alpha3")
    for requested_language in requested_languages:
        if isinstance(requested_language, dict) and candidate_alpha3 == requested_language.get("alpha3"):
            return True

    candidate_alpha3, candidate_country = _language_code_parts(candidate_language)
    for requested_language in requested_languages:
        if not isinstance(requested_language, dict):
            continue
        requested_alpha3, requested_country = _language_code_parts(requested_language)
        if candidate_alpha3 != requested_alpha3:
            continue
        if not requested_country:
            return True
        if candidate_country == requested_country:
            return True
    return False


def _assert_secret_not_leaked(config, secret_fields, payload, context):
    serialized = json.dumps(payload, sort_keys=True)
    for field in secret_fields:
        value = config.get(field)
        if isinstance(value, str) and value and value in serialized:
            raise CatalogError(f"secret field {field} leaked through {context}")


def smoke_test(
    root,
    provider_id=EXPECTED_SMOKE_PROVIDER_ID,
    config=None,
    videos=None,
    languages=None,
    expect_min_results=1,
    skip_download=False,
):
    root = Path(root).resolve()
    catalog = validate_catalog(root)
    manifest = next((item["manifest"] for item in catalog["providers"] if item["manifest"]["provider_id"] == provider_id), None)
    if manifest is None:
        raise CatalogError(f"provider not found in catalog: {provider_id}")

    provider_dir = root / manifest["source"]["path"]
    provider = load_provider_class(provider_dir, manifest)()
    is_official_smoke = provider_id == EXPECTED_SMOKE_PROVIDER_ID
    secret_fields = manifest.get("secret_fields") or []
    config = dict(config or {})
    videos = videos or [dict(item) for item in DEFAULT_SMOKE_VIDEOS]
    languages = languages or [dict(item) for item in DEFAULT_SMOKE_LANGUAGES]
    last_candidate = None
    for video in videos:
        try:
            results = provider.search(video=video, languages=languages, config=config)
        except Exception as exc:
            raise CatalogError(f"{provider_id} search failed: {exc}") from exc
        if len(results) < expect_min_results:
            raise CatalogError(f"{provider_id} returned {len(results)} candidates, expected at least {expect_min_results}")
        if is_official_smoke and len(results) != 1:
            raise CatalogError(f"{provider_id} returned {len(results)} candidates, expected 1")
        candidate = results[0]
        if candidate.get("provider") != provider_id:
            raise CatalogError(f"{provider_id} returned wrong provider id")
        if not _language_matches_requested(candidate.get("language"), languages):
            raise CatalogError(f"{provider_id} returned invalid language payload")
        if not isinstance(candidate.get("provider_payload"), dict):
            raise CatalogError(f"{provider_id} returned no provider_payload")
        _assert_secret_not_leaked(config, secret_fields, candidate, f"{provider_id} search")
        last_candidate = candidate

    if skip_download:
        return provider_id

    try:
        content = provider.download(last_candidate["provider_payload"], {"alpha3": "eng"}, config)
    except Exception as exc:
        raise CatalogError(f"{provider_id} download failed: {exc}") from exc
    if not isinstance(content, dict):
        raise CatalogError(f"{provider_id} download must return a content or archive payload")
    if "archive_b64" in content:
        # Archive payloads do not carry `empty`; the host extracts the member.
        names = _validate_archive_download(provider_id, content)
        if content.get("select_member"):
            _smoke_select_archive_member(provider_id, provider, last_candidate, names, config)
    elif content.get("empty") is False:
        data = base64.b64decode(content["content_b64"].encode("ascii"), validate=True)
        if hashlib.sha256(data).hexdigest() != content.get("content_sha256"):
            raise CatalogError(f"{provider_id} download hash mismatch")
        if is_official_smoke and data.decode("utf-8") != EXPECTED_SMOKE_SUBTITLE:
            raise CatalogError(f"{provider_id} download content does not match fixed SRT")
    else:
        raise CatalogError(f"{provider_id} download must return a content or archive payload")
    _assert_secret_not_leaked(config, secret_fields, content, f"{provider_id} download")
    return provider_id


def _validate_archive_download(provider_id, content):
    """Validate an archive-mode download payload.

    Providers may hand the raw archive bytes back to the Bazarr+ host, which extracts
    the member with its own rarfile/zipfile/7z stack. The SDK validates the shape offline:
    the bytes must be a real zip, rar, or 7z archive (direct subtitle bytes belong in
    content_b64), and a named member, if given, must exist. Full extraction is exercised
    host-side on a test server.
    """
    raw = base64.b64decode(content["archive_b64"].encode("ascii"), validate=True)
    expected = content.get("archive_sha256")
    if expected and hashlib.sha256(raw).hexdigest() != str(expected).lower():
        raise CatalogError(f"{provider_id} download archive_sha256 mismatch")
    stream = io.BytesIO(raw)
    is_rar = raw[:4] == b"Rar!"
    is_7z = raw[:6] == b"7z\xbc\xaf\x27\x1c"
    names = None
    if zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as archive:
            names = archive.namelist()
    elif not is_rar and not is_7z:
        # archive_b64 must be a real zip, rar, or 7z (the formats the host extracts). A
        # non-archive payload (empty bytes, an HTML/error page, or a bare subtitle stream)
        # would pass here but fail host-side extraction; direct subtitle bytes belong in
        # content_b64, not archive_b64. rar/7z are not listable with the stdlib, so they
        # leave names=None and skip the member/subtitle checks below (the host lists them).
        raise CatalogError(
            f"{provider_id} download archive_b64 is not a valid zip, rar, or 7z archive"
        )
    member = content.get("member")
    if member and names is not None and member not in names:
        raise CatalogError(f"{provider_id} download member is not in the archive: {member}")
    if names is not None and not any(
        name.lower().endswith((".srt", ".sub", ".ssa", ".ass", ".vtt")) for name in names
    ):
        raise CatalogError(f"{provider_id} download archive has no subtitle member")
    return names


def _smoke_select_archive_member(provider_id, provider, candidate, names, config):
    """Exercise the select_archive_member op that a select_member download asks the host
    to call after listing the archive members."""
    selector = getattr(provider, "select_archive_member", None)
    if selector is None:
        raise CatalogError(
            f"{provider_id} download set select_member but exposes no select_archive_member method"
        )
    members = list(names) if names is not None else []
    try:
        decision = selector(candidate["provider_payload"], {"alpha3": "eng"}, members, config)
    except Exception as exc:
        raise CatalogError(f"{provider_id} select_archive_member failed: {exc}") from exc
    if not isinstance(decision, dict) or decision.get("decision") not in ("pin", "defer", "reject"):
        raise CatalogError(
            f"{provider_id} select_archive_member must return {{'member', 'decision': pin|defer|reject}}"
        )
    chosen = decision.get("member")
    if decision["decision"] == "pin" and (chosen is None or (names is not None and chosen not in names)):
        raise CatalogError(
            f"{provider_id} select_archive_member pinned a member not in the archive: {chosen!r}"
        )


def command_validate(args):
    validate_catalog(args.root)
    print("catalog ok")
    return 0


def command_hash(args):
    target_dir = Path(args.provider_dir).resolve()
    has_plugin = (target_dir / PLUGIN_MANIFEST_FILE).is_file()
    has_provider = (target_dir / "provider.json").is_file()
    if has_plugin and has_provider:
        raise CatalogError(f"{target_dir} contains both {PLUGIN_MANIFEST_FILE} and provider.json")
    if has_plugin:
        manifest = refresh_plugin_manifest(target_dir)
    elif has_provider:
        manifest = refresh_manifest_hashes(target_dir)
    else:
        raise CatalogError(f"missing {PLUGIN_MANIFEST_FILE} or provider.json in {target_dir}")
    print(manifest["bundle_sha256"])
    return 0


def command_build_catalog(args):
    root = Path(args.root).resolve()
    catalog = build_catalog(root, write_manifests=not args.stdout)
    # Refresh and check plugins/ as well. They never enter catalog.json.
    build_plugins(root, taken_ids=provider_ids(catalog), write_manifests=not args.stdout)
    output = dump_json(catalog)
    if args.stdout:
        print(output, end="")
    else:
        output_path = Path(args.output)
        if not output_path.is_absolute():
            output_path = root / output_path
        output_path.write_text(output, encoding="utf-8")
        try:
            display_path = output_path.relative_to(root)
        except ValueError:
            display_path = output_path
        print(f"wrote {display_path}")
    return 0


def command_build_signed_feed(args):
    root = Path(args.root).resolve()
    output = dump_json(build_signed_feed(root, args.channel))
    if not args.output:
        print(output, end="")
        return 0
    output_path = Path(args.output)
    if not output_path.is_absolute():
        output_path = root / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(output, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


def command_sign(args):
    from . import resign, signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    key = signing.private_key_from_env(args.key_env)
    source_commit = args.source_commit
    if source_commit is None and not args.renew:
        source_commit = _git_head(Path(args.root).resolve())
    result = signing.sign(
        args.root,
        args.channel,
        key,
        now=now,
        source_commit=source_commit,
        renew=args.renew,
        validity_days=args.validity_days,
    )
    print(
        f"signed {args.channel}: signed_version {result.signed_version}, "
        f"key {result.signer_key_id}, expires {signing.format_time(result.expires)}"
    )
    renew_by, alarm_by = resign.reminder_dates(result.expires)
    print()
    print(
        f"calendar: add two reminders outside GitHub, on {renew_by.isoformat()} "
        f"({resign.REMINDER_DAYS[0]} days before expiry) and {alarm_by.isoformat()} "
        f"({resign.REMINDER_DAYS[1]} days before expiry), both UTC dates"
    )
    return 0


def command_check_expiry(args):
    from . import resign, signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    channels = args.channel or SIGNED_FEED_CHANNELS
    root = Path(args.root).resolve()
    assessments = resign.check(
        root, channels, now=now, runs=resign.load_runs(args.runs), git_ref_prefix=args.git_ref_prefix
    )
    print(resign.render(assessments), end="")
    request = " ".join(item.channel for item in assessments if item.request)
    problems = [f"{item.channel}: {item.detail}" for item in assessments if item.alarm]
    # GitHub turns scheduled workflows off after 60 days without repository activity. That only matters
    # once something is signed, because only a signature can run out.
    signed = [item for item in assessments if item.state != resign.ABSENT]
    if signed and args.git_ref_prefix is not None:
        quiet = resign.quiet_days(root, channels, now=now, git_ref_prefix=args.git_ref_prefix)
        if quiet is not None:
            print(f"\nNewest commit on the signed branches: {quiet:.1f} days ago (alarm at {resign.QUIET_ALARM_DAYS}).")
            if quiet >= resign.QUIET_ALARM_DAYS:
                problems.append(
                    f"the repository has had no commit for {quiet:.0f} days; GitHub turns scheduled workflows "
                    "off after 60 days without activity"
                )
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    if args.outputs_file:
        with Path(args.outputs_file).open("a", encoding="utf-8") as handle:
            handle.write(f"request={request}\nalarm={'true' if problems else 'false'}\n")
    return 1 if problems and args.fail_on_alarm else 0


def command_verify(args):
    from . import signing

    now = signing.parse_now(args.now) if args.now else signing.utc_now()
    result = signing.verify_files(args.root, args.channel, now=now, baked=args.ignore_expiry)
    if not result.ok:
        raise CatalogError(f"{args.channel}: {result.status.value}: {result.detail}")
    print(
        f"{args.channel} ok: signed_version {result.signed_version}, key {result.signer_key_id}, "
        f"expires {signing.format_time(result.expires)}"
    )
    return 0


def _git_head(root):
    import subprocess

    try:
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CatalogError("could not read the current commit; pass --source-commit") from exc


def command_smoke_test(args):
    defaults = DEFAULT_SMOKE_CONFIG if args.provider == EXPECTED_SMOKE_PROVIDER_ID else {}
    config = _load_config(args.config_file, args.config_json, args.secret, defaults=defaults)
    provider_id = smoke_test(
        args.root,
        args.provider,
        config=config,
        videos=_load_video_fixtures(args.video_fixture),
        languages=_language_payloads(args.language),
        expect_min_results=args.expect_min_results,
        skip_download=args.skip_download,
    )
    print(f"{provider_id} ok")
    return 0


def command_runtime_matrix(args):
    matrix = {
        "python_requires": SUPPORTED_PYTHON_REQUIRES,
        "python_versions": list(SUPPORTED_PYTHON_VERSIONS),
        "abi_tags": list(SUPPORTED_PYTHON_ABI_TAGS),
        "platform_tags": list(SUPPORTED_WHEEL_PLATFORM_TAGS),
        "wheel_coverage": WHEEL_COVERAGE_POLICY,
    }
    print(dump_json(matrix), end="")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="sdk", description="Provider Hub catalog SDK tooling")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate", help="validate catalog.json and provider manifests")
    validate.add_argument("root", nargs="?", default=".", help="catalog root directory")
    validate.set_defaults(func=command_validate)

    hash_command = subparsers.add_parser("hash", help="print a provider or plugin bundle SHA256")
    hash_command.add_argument("provider_dir", help="provider or plugin directory to hash")
    hash_command.set_defaults(func=command_hash)

    build = subparsers.add_parser("build-catalog", help="build catalog.json from providers/*/provider.json")
    build.add_argument("root", nargs="?", default=".", help="catalog root directory")
    build.add_argument("--output", default="catalog.json", help="output path relative to root")
    build.add_argument("--stdout", action="store_true", help="write generated catalog to stdout")
    build.set_defaults(func=command_build_catalog)

    feed = subparsers.add_parser(
        "build-signed-feed",
        help="build the unsigned body of signed/<channel>/catalog.json from providers/ and plugins/",
    )
    feed.add_argument("root", nargs="?", default=".", help="catalog root directory")
    feed.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel the body is for")
    feed.add_argument("--output", help="write the body to this path (relative to root) instead of stdout")
    feed.set_defaults(func=command_build_signed_feed)

    sign = subparsers.add_parser(
        "sign",
        help="sign signed/<channel>/catalog.json with the CI signing key read from an environment variable",
    )
    sign.add_argument("root", nargs="?", default=".", help="catalog root directory")
    sign.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel to sign")
    sign.add_argument("--key-env", default="CATALOG_SIGNING_KEY", help="environment variable holding the PEM key")
    sign.add_argument("--source-commit", help="commit the body is built from (default: the checkout's HEAD)")
    sign.add_argument("--renew", action="store_true", help="restamp the current signed body, keeping its source_commit")
    sign.add_argument("--validity-days", type=int, default=90, help="days until expiry, 1 to 366 (default 90)")
    sign.add_argument("--now", help="signing time as YYYY-MM-DDTHH:MM:SSZ (tests and rehearsals only)")
    sign.set_defaults(func=command_sign)

    check_expiry = subparsers.add_parser(
        "check-expiry",
        help="read the expiry of each channel's signed body and decide whether to request a renewal or raise the alarm",
    )
    check_expiry.add_argument("root", nargs="?", default=".", help="catalog root directory")
    check_expiry.add_argument("--channel", action="append", choices=SIGNED_FEED_CHANNELS, help="channel to check (default: all)")
    check_expiry.add_argument("--git-ref-prefix", help="read signed/<channel>/ from <prefix><channel> of the checkout, such as origin/")
    check_expiry.add_argument("--runs", help="the publish workflow's unfinished runs (status, headBranch, event) as a JSON list or JSON lines; missing or unreadable means unknown")
    check_expiry.add_argument("--now", help="the time to judge at, as YYYY-MM-DDTHH:MM:SSZ (tests and rehearsals only)")
    check_expiry.add_argument("--outputs-file", help="append request=<channels> and alarm=<true|false> here (GITHUB_OUTPUT)")
    check_expiry.add_argument("--fail-on-alarm", action="store_true", help="exit 1 while any channel is in the alarm window")
    check_expiry.set_defaults(func=command_check_expiry)

    verify = subparsers.add_parser(
        "verify",
        help="check signed/<channel>/ with the host's verifier, the root it trusts and keys/catalog-signing-keys.json",
    )
    verify.add_argument("root", nargs="?", default=".", help="catalog root directory")
    verify.add_argument("--channel", required=True, choices=SIGNED_FEED_CHANNELS, help="channel to check")
    verify.add_argument("--ignore-expiry", action="store_true", help="check signature and chain only")
    verify.add_argument("--now", help="verification time as YYYY-MM-DDTHH:MM:SSZ")
    verify.set_defaults(func=command_verify)

    smoke = subparsers.add_parser("smoke-test", help="run the deterministic smoke provider contract")
    smoke.add_argument("root", nargs="?", default=".", help="catalog root directory")
    smoke.add_argument("--provider", default=EXPECTED_SMOKE_PROVIDER_ID, help="provider id to smoke test")
    smoke.add_argument("--config-json", help="JSON object merged into the provider config")
    smoke.add_argument("--config-file", help="path to a JSON object merged into the provider config")
    smoke.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="FIELD=ENV_VAR",
        help="read a secret config field from an environment variable",
    )
    smoke.add_argument(
        "--video-fixture",
        action="append",
        default=[],
        help="JSON video fixture object, or list of objects, to use for search",
    )
    smoke.add_argument(
        "--language",
        action="append",
        default=[],
        help="language alpha3 code to request, default eng",
    )
    smoke.add_argument(
        "--expect-min-results",
        type=int,
        default=1,
        help="minimum expected candidates per video fixture",
    )
    smoke.add_argument("--skip-download", action="store_true", help="only run search")
    smoke.set_defaults(func=command_smoke_test)

    runtime_matrix = subparsers.add_parser(
        "runtime-matrix",
        help="print the Bazarr+ Provider Hub Python runtime matrix",
    )
    runtime_matrix.set_defaults(func=command_runtime_matrix)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
