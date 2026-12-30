"""WireGuard .conf parser and OpenVPN .ovpn parser/sanitizer for Gluetun.

All parsing is standard-library-only and enforces strict size and syntax bounds.
OpenVPN configs are strictly sanitized to strip any directive capable of
executing external scripts, plugins, or modifying container processes.
"""

from __future__ import annotations

import base64
import ipaddress
import re
from typing import Any

MAX_CONFIG_BYTES = 256 * 1024  # 256 KiB ceiling for .conf / .ovpn uploads

# Directives stripped unconditionally from imported .ovpn files to prevent
# arbitrary command execution, privilege abuse, or container file reads inside
# the VPN container. Inline XML blocks (<ca>, <cert>, <key>, <tls-auth>,
# <tls-crypt>, <dh>) are preserved; top-level file-path forms are stripped.
DANGEROUS_OVPN_DIRECTIVES: frozenset[str] = frozenset(
    {
        "script-security",
        "up",
        "down",
        "route-up",
        "route-pre-down",
        "ipchange",
        "client-connect",
        "client-disconnect",
        "learn-address",
        "auth-user-pass-verify",
        "tls-verify",
        "plugin",
        "setenv",
        "setenv-safe",
        "management",
        "management-client",
        "daemon",
        "chroot",
        "writepid",
        "log",
        "log-append",
        "status",
        # File inclusion / arbitrary container file read directives
        "config",
        "cd",
        "askpass",
        "http-proxy-user-pass",
        "tmp-dir",
        "crl-verify",
        # External file-path forms of certificate/key directives (inline blocks stay allowed)
        "ca",
        "capath",
        "cert",
        "key",
        "tls-auth",
        "tls-crypt",
        "tls-crypt-v2",
        "dh",
        "extra-certs",
        "pkcs12",
        "secret",
    }
)

_WG_KEY_RE = re.compile(r"^[A-Za-z0-9+/]{42,44}={0,2}$")
_SAFE_MTU_MIN = 576
_SAFE_MTU_MAX = 9000


class ConfigParseError(ValueError):
    """Raised when an imported WireGuard or OpenVPN file is malformed."""


def _is_valid_wg_key(value: str) -> bool:
    raw = value.strip()
    if not _WG_KEY_RE.match(raw):
        return False
    try:
        decoded = base64.b64decode(raw.encode("ascii"), validate=True)
    except Exception:
        return False
    return len(decoded) == 32


def _parse_endpoint(raw: str) -> tuple[str, str]:
    text = raw.strip()
    if not text:
        raise ConfigParseError("WireGuard Peer Endpoint is empty.")
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or end + 1 >= len(text) or text[end + 1] != ":":
            raise ConfigParseError("Invalid IPv6 WireGuard Endpoint format.")
        host = text[1:end].strip()
        port = text[end + 2 :].strip()
    elif ":" in text:
        host, port = text.rsplit(":", 1)
        host = host.strip()
        port = port.strip()
    else:
        raise ConfigParseError("WireGuard Endpoint must include host:port.")
    if not host or not port.isdigit() or not (1 <= int(port) <= 65535):
        raise ConfigParseError("WireGuard Endpoint port must be between 1 and 65535.")
    return host, port


def _validate_wg_addresses(raw: str) -> str:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ConfigParseError("WireGuard Interface Address is empty.")
    validated: list[str] = []
    for item in parts:
        try:
            if "/" in item:
                iface = ipaddress.ip_interface(item)
                validated.append(str(iface))
            else:
                addr = ipaddress.ip_address(item)
                suffix = 128 if addr.version == 6 else 32
                validated.append(f"{addr}/{suffix}")
        except ValueError as exc:
            raise ConfigParseError(f"Invalid WireGuard interface address: {item!r}") from exc
    return ",".join(validated)


def parse_wireguard_conf(text: str) -> dict[str, Any]:
    """Parse a WireGuard ``.conf`` into Gluetun config and write-only secret fields.

    Returns ``{"config": {...}, "secrets": {...}, "summary": {...}}`` where
    ``secrets`` holds ``wireguard_private_key`` and optional ``wireguard_preshared_key``
    (never echoed in ``summary``).
    """
    if not isinstance(text, str) or not text.strip():
        raise ConfigParseError("WireGuard configuration text is empty.")
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ConfigParseError(f"WireGuard configuration exceeds {MAX_CONFIG_BYTES} bytes.")
    if "\x00" in text:
        raise ConfigParseError("WireGuard configuration contains NUL bytes.")

    section: str | None = None
    interface: dict[str, str] = {}
    peer: dict[str, str] = {}
    comments: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#") or line.startswith(";"):
            comments.append(line.lstrip("#; ").lower())
            continue
        # Strip inline comments cleanly (only when preceded by whitespace).
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if line.startswith("[") and line.endswith("]"):
            sec_name = line[1:-1].strip().lower()
            if sec_name in ("interface", "peer"):
                section = sec_name
            else:
                section = None
            continue
        if "=" not in line or section is None:
            continue
        key, val = line.split("=", 1)
        k = key.strip().lower()
        v = val.strip()
        if section == "interface":
            interface[k] = v
        elif section == "peer":
            peer[k] = v

    private_key = interface.get("privatekey", "").strip()
    if not private_key:
        raise ConfigParseError("WireGuard [Interface] is missing PrivateKey.")
    if not _is_valid_wg_key(private_key):
        raise ConfigParseError("WireGuard PrivateKey is not a valid 32-byte base64 key.")

    raw_addresses = interface.get("address", "").strip()
    if not raw_addresses:
        raise ConfigParseError("WireGuard [Interface] is missing Address.")
    addresses = _validate_wg_addresses(raw_addresses)

    config: dict[str, Any] = {
        "vpn_type": "wireguard",
        "wireguard_addresses": addresses,
    }
    secrets: dict[str, str] = {
        "wireguard_private_key": private_key,
    }

    mtu_raw = interface.get("mtu", "").strip()
    if mtu_raw:
        if not mtu_raw.isdigit() or not (_SAFE_MTU_MIN <= int(mtu_raw) <= _SAFE_MTU_MAX):
            raise ConfigParseError("WireGuard MTU must be an integer between 576 and 9000.")
        config["wireguard_mtu"] = int(mtu_raw)

    public_key = peer.get("publickey", "").strip()
    if public_key:
        if not _is_valid_wg_key(public_key):
            raise ConfigParseError("WireGuard Peer PublicKey is not a valid 32-byte base64 key.")
        config["wireguard_public_key"] = public_key

    preshared = peer.get("presharedkey", "").strip()
    if preshared:
        if not _is_valid_wg_key(preshared):
            raise ConfigParseError("WireGuard Peer PresharedKey is not a valid 32-byte base64 key.")
        secrets["wireguard_preshared_key"] = preshared

    endpoint_raw = peer.get("endpoint", "").strip()
    endpoint_host = ""
    endpoint_port = ""
    endpoint_is_ip = False
    if endpoint_raw:
        endpoint_host, endpoint_port = _parse_endpoint(endpoint_raw)
        try:
            ipaddress.ip_address(endpoint_host)
            endpoint_is_ip = True
        except ValueError:
            endpoint_is_ip = False

    # Best-effort provider hint detection from comments/addresses/endpoints
    joined_comments = " ".join(comments)
    detected_provider = "custom"
    if "mullvad" in joined_comments or ".mullvad." in endpoint_host.lower():
        detected_provider = "mullvad"
    elif "proton" in joined_comments or "protonvpn" in joined_comments:
        detected_provider = "protonvpn"
    elif "surfshark" in joined_comments or "surfshark" in endpoint_host.lower():
        detected_provider = "surfshark"
    elif "windscribe" in joined_comments or "windscribe" in endpoint_host.lower():
        detected_provider = "windscribe"
    elif "airvpn" in joined_comments or "airdns" in endpoint_host.lower():
        detected_provider = "airvpn"
    elif "ivpn" in joined_comments or "ivpn" in endpoint_host.lower():
        detected_provider = "ivpn"

    if detected_provider == "custom":
        if endpoint_host and not endpoint_is_ip:
            raise ConfigParseError(
                "Custom WireGuard Endpoint must use a literal IP address, not a hostname."
            )
        if endpoint_host:
            config["wireguard_endpoint_ip"] = endpoint_host
            config["wireguard_endpoint_port"] = int(endpoint_port)
    elif endpoint_host and endpoint_is_ip:
        config["wireguard_endpoint_ip"] = endpoint_host
        config["wireguard_endpoint_port"] = int(endpoint_port)

    config["vpn_service_provider"] = detected_provider

    return {
        "config": config,
        "secrets": secrets,
        "summary": {
            "detected_provider": detected_provider,
            "addresses": addresses,
            "has_private_key": True,
            "has_preshared_key": bool(preshared),
            "has_public_key": bool(public_key),
            "endpoint": f"{endpoint_host}:{endpoint_port}" if endpoint_host else None,
            "mtu": config.get("wireguard_mtu"),
        },
    }


def sanitize_openvpn_conf(text: str) -> dict[str, Any]:
    """Validate and sanitize an OpenVPN ``.ovpn`` configuration file.

    Strips all directives in :data:`DANGEROUS_OVPN_DIRECTIVES` outside inline
    PEM blocks (``<ca>``, ``<cert>``, ``<key>``, ``<tls-auth>``, ``<tls-crypt>``)
    and rejects malformed or oversized files.
    """
    if not isinstance(text, str) or not text.strip():
        raise ConfigParseError("OpenVPN configuration text is empty.")
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ConfigParseError(f"OpenVPN configuration exceeds {MAX_CONFIG_BYTES} bytes.")
    if "\x00" in text:
        raise ConfigParseError("OpenVPN configuration contains NUL bytes.")

    sanitized_lines: list[str] = []
    stripped: list[str] = []
    in_block: str | None = None
    remotes: list[str] = []
    proto = "udp"
    has_auth_user_pass = False

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        stripped_line = line.strip()

        if in_block is not None:
            sanitized_lines.append(line)
            if stripped_line.lower() == f"</{in_block}>":
                in_block = None
            continue

        if not stripped_line:
            sanitized_lines.append("")
            continue

        if stripped_line.startswith("#") or stripped_line.startswith(";"):
            sanitized_lines.append(line)
            continue

        if stripped_line.startswith("<") and stripped_line.endswith(">") and not stripped_line.startswith("</"):
            tag = stripped_line[1:-1].strip().lower()
            if tag in ("ca", "cert", "key", "tls-auth", "tls-crypt", "tls-crypt-v2", "dh", "extra-certs"):
                in_block = tag
                sanitized_lines.append(line)
                continue
            # Unknown XML-like block outside allowlist is stripped defensively
            stripped.append(f"<{tag}>")
            continue

        tokens = stripped_line.split()
        directive = tokens[0].lower().lstrip("-")
        if directive in DANGEROUS_OVPN_DIRECTIVES:
            stripped.append(directive)
            continue

        if directive == "remote" and len(tokens) >= 2:
            remotes.append(" ".join(tokens[1:3]))
        elif directive == "proto" and len(tokens) >= 2:
            proto = tokens[1].lower()
        elif directive == "auth-user-pass":
            has_auth_user_pass = True
            # Strip any file path argument so OpenVPN never reads arbitrary container paths;
            # Gluetun supplies credentials via its own secretfile wiring.
            sanitized_lines.append("auth-user-pass")
            continue

        sanitized_lines.append(line)

    if in_block is not None:
        raise ConfigParseError(f"Unclosed <{in_block}> block in OpenVPN configuration.")
    if not remotes:
        raise ConfigParseError("OpenVPN configuration is missing a 'remote' directive.")

    sanitized_text = "\n".join(sanitized_lines).strip() + "\n"
    return {
        "sanitized_ovpn": sanitized_text,
        "stripped_directives": sorted(set(stripped)),
        "stripped_count": len(stripped),
        "summary": {
            "remotes": remotes[:5],
            "protocol": proto,
            "requires_credentials": has_auth_user_pass,
            "stripped_directives": sorted(set(stripped)),
        },
    }
