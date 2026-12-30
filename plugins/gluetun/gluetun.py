"""Gluetun VPN egress_proxy plugin for Bazarr+.

Owns 100% of Gluetun domain logic: 35+ VPN provider presets, WireGuard .conf
and sanitized OpenVPN .ovpn importers, Gluetun Control Server queries, sibling
and network_mode: service:gluetun auto-detection, managed gluetun_daemon
reconciliation via host.managed_service.v1, and loopback routing control via
host.egress.v1.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
import urllib.parse
from typing import Any

from bazarr_plugin_sdk import HostClient, PluginContext, PluginError
from bazarr_plugin_sdk.egress_proxy.v1 import (
    EGRESS_MODES,
    EgressProxyPlugin,
)
from bazarr_plugin_sdk.errors import INVALID_CONFIG

from gluetun_control import (
    ControlServerError,
    GluetunControlClient,
    detect_existing_gluetun,
)
from gluetun_parsers import (
    ConfigParseError,
    parse_wireguard_conf,
    sanitize_openvpn_conf,
)
from gluetun_providers import (
    COMMON_LOCATIONS,
    get_provider,
    list_providers,
    required_fields_for,
)

DAEMON_PLUGIN_ID = "gluetun_daemon"
DAEMON_CAPABILITY = "egress_daemon.gluetun.v1"
DEFAULT_PROBE_URL = "https://ipinfo.io/json"

# Allowlisted advanced Gluetun environment variables that users may optionally set.
ALLOWED_ADVANCED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DOT",
        "DOT_PROVIDERS",
        "DNS_ADDRESS",
        "FIREWALL_OUTBOUND_SUBNETS",
        "FREE_ONLY",
        "LOG_LEVEL",
        "OPENVPN_CIPHERS",
        "OPENVPN_PROTOCOL",
        "PORT_FORWARD_ONLY",
        "PREMIUM_ONLY",
        "SECURE_CORE_ONLY",
        "SERVER_CATEGORIES",
        "SERVER_HOSTNAMES",
        "STREAM_ONLY",
        "TOR_ONLY",
        "VPN_PORT_FORWARDING",
        "VPN_PORT_FORWARDING_PROVIDER",
        "WIREGUARD_MTU",
    }
)


def _clean_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [part.strip() for part in raw.replace("\n", ",").split(",") if part.strip()]
    return []


def _build_daemon_env_and_secrets(
    config: dict[str, Any],
    secrets: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build allowlisted Gluetun runtime env vars and /data/secrets/* file payloads.

    Credentials never go into env vars: every secret is mapped to a /data/secrets/*
    file and referenced through Gluetun's *_SECRETFILE / OPENVPN_CUSTOM_CONFIG paths.
    """
    provider = str(config.get("vpn_service_provider") or "custom").strip().lower()
    vpn_type = str(config.get("vpn_type") or "wireguard").strip().lower()

    env: dict[str, str] = {
        "VPN_SERVICE_PROVIDER": provider,
        "VPN_TYPE": vpn_type,
        "STORAGE_FILEPATH": "/data/servers.json",
        "HTTP_CONTROL_SERVER_AUTH_CONFIG_FILEPATH": "/data/secrets/auth.toml",
        "HTTPPROXY": "on",
        "HTTPPROXY_LISTENING_ADDRESS": ":8888",
        "HTTP_CONTROL_SERVER_ADDRESS": ":8000",
        "PUBLICIP_FILE": "/tmp/gluetun/ip",
    }
    secret_files: dict[str, str] = {}

    for cfg_key, env_key in (
        ("server_countries", "SERVER_COUNTRIES"),
        ("server_regions", "SERVER_REGIONS"),
        ("server_cities", "SERVER_CITIES"),
        ("server_hostnames", "SERVER_HOSTNAMES"),
        ("openvpn_protocol", "OPENVPN_PROTOCOL"),
        ("wireguard_addresses", "WIREGUARD_ADDRESSES"),
        ("wireguard_public_key", "WIREGUARD_PUBLIC_KEY"),
        ("wireguard_endpoint_ip", "WIREGUARD_ENDPOINT_IP"),
    ):
        val = str(config.get(cfg_key) or "").strip()
        if val:
            env[env_key] = val

    for int_cfg_key, env_key in (
        ("wireguard_endpoint_port", "WIREGUARD_ENDPOINT_PORT"),
        ("wireguard_mtu", "WIREGUARD_MTU"),
    ):
        raw_int = config.get(int_cfg_key)
        if raw_int not in (None, ""):
            env[env_key] = str(raw_int).strip()

    if config.get("firewall_outbound_subnets"):
        env["FIREWALL_OUTBOUND_SUBNETS"] = str(config["firewall_outbound_subnets"]).strip()
    if config.get("dns_over_tls") is False:
        env["DOT"] = "off"

    # Merge explicitly allowlisted advanced env pairs
    raw_adv = config.get("advanced_env")
    if isinstance(raw_adv, dict):
        for k, v in raw_adv.items():
            key = str(k).strip().upper()
            val = str(v).strip()
            if key in ALLOWED_ADVANCED_ENV_KEYS and val:
                env[key] = val

    # Wire secrets strictly into /data/secrets/* files (never into Docker Env)
    secret_mapping = (
        ("wireguard_private_key", "WIREGUARD_PRIVATE_KEY_SECRETFILE", "/data/secrets/wg_private_key"),
        ("wireguard_preshared_key", "WIREGUARD_PRESHARED_KEY_SECRETFILE", "/data/secrets/wg_preshared_key"),
        ("openvpn_user", "OPENVPN_USER_SECRETFILE", "/data/secrets/openvpn_user"),
        ("openvpn_password", "OPENVPN_PASSWORD_SECRETFILE", "/data/secrets/openvpn_password"),
        ("openvpn_key", "OPENVPN_KEY_SECRETFILE", "/data/secrets/openvpn_key"),
        ("openvpn_cert", "OPENVPN_CERT_SECRETFILE", "/data/secrets/openvpn_cert"),
        ("openvpn_encrypted_key", "OPENVPN_ENCRYPTED_KEY_SECRETFILE", "/data/secrets/openvpn_encrypted_key"),
        ("openvpn_key_passphrase", "OPENVPN_KEY_PASSPHRASE_SECRETFILE", "/data/secrets/openvpn_key_passphrase"),
    )
    for secret_key, env_key, target_path in secret_mapping:
        val = str(secrets.get(secret_key) or "").strip()
        if val:
            secret_files[target_path] = val + "\n"
            env[env_key] = target_path

    raw_ovpn = str(secrets.get("openvpn_custom_config") or "").strip()
    if raw_ovpn and vpn_type == "openvpn" and provider == "custom":
        sanitized = sanitize_openvpn_conf(raw_ovpn)
        secret_files["/data/secrets/custom.ovpn"] = sanitized["sanitized_ovpn"]
        env["OPENVPN_CUSTOM_CONFIG"] = "/data/secrets/custom.ovpn"
        env["VPN_SERVICE_PROVIDER"] = "custom"
        env["VPN_TYPE"] = "openvpn"

    return env, secret_files


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_LOCAL_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa", ".localhost")


def _extract_host(raw_target: str) -> str:
    text = (raw_target or "").strip()
    if not text:
        return ""
    candidate = text if "://" in text else f"http://{text}"
    parsed = urllib.parse.urlsplit(candidate)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host


def _is_local_or_private_host(host: str) -> tuple[bool, str | None]:
    if not host:
        return False, None
    if host == "localhost" or host.endswith(".localhost"):
        return True, "Loopback hostname always bypasses VPN"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            return True, "Single-label LAN or Docker service hostname bypasses VPN"
        if any(host.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
            return True, "Local network domain suffix bypasses VPN"
        return False, None
    if ip.is_loopback:
        return True, "Loopback IP address always bypasses VPN"
    if ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
        return True, "Private or link-local IP address bypasses VPN"
    if ip.version == 4 and ip in _CGNAT_NET:
        return True, "CGNAT (100.64.0.0/10) IP address bypasses VPN"
    return False, None


def _matches_bypass_rule(host: str, rule: str) -> bool:
    cleaned = rule.strip().lower()
    if not cleaned:
        return False
    if cleaned == "*":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        try:
            net = ipaddress.ip_network(cleaned, strict=False)
            return ip.version == net.version and ip in net
        except ValueError:
            return host == cleaned
    suffix = cleaned.lstrip("*.")
    if not suffix:
        return False
    return host == suffix or host.endswith("." + suffix)


def evaluate_route_decision(
    target_url: str,
    config: dict[str, Any],
    host_state: dict[str, Any],
    local_targets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate whether ``target_url`` would be proxied, bypassed, or blocked."""
    host = _extract_host(target_url)
    if not host:
        return {
            "host": "",
            "decision": "invalid",
            "reason": "Could not parse a valid hostname or IP address.",
        }

    mode = str(host_state.get("mode") or config.get("mode") or "disabled").strip()
    router_state = str(host_state.get("state") or ("disabled" if mode == "disabled" else "active")).strip()
    kill_switch = bool(host_state.get("kill_switch", config.get("kill_switch", True)))
    bypass_local = bool(config.get("bypass_local_targets", True))
    route_remote_arr = bool(config.get("route_remote_arr", False))

    if mode == "disabled" or router_state == "disabled":
        return {
            "host": host,
            "decision": "bypassed",
            "reason": "VPN routing is disabled; traffic connects directly.",
        }
    if mode == "monitor_only":
        return {
            "host": host,
            "decision": "proxied",
            "reason": "Monitor-Only mode: container network namespace handles routing.",
        }

    # Loopback always bypasses regardless of toggle.
    is_loopback = host == "localhost" or host.endswith(".localhost")
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if is_loopback:
        return {
            "host": host,
            "decision": "bypassed",
            "reason": "Loopback address always bypasses VPN.",
        }

    if bypass_local:
        is_local, local_reason = _is_local_or_private_host(host)
        if is_local:
            return {
                "host": host,
                "decision": "bypassed",
                "reason": local_reason or "Local network target bypasses VPN.",
            }

    # Configured Arr / Media Server targets
    for entry in local_targets:
        t_host = str(entry.get("host") or "").strip().lower().rstrip(".")
        if t_host and t_host == host:
            is_local_entry, _ = _is_local_or_private_host(t_host)
            if is_local_entry or not route_remote_arr:
                label = str(entry.get("name") or entry.get("kind") or "Arr/Media target")
                return {
                    "host": host,
                    "decision": "bypassed",
                    "reason": f"Configured {label} target bypasses VPN.",
                }

    # Custom bypass rules
    rules = _clean_list(config.get("bypass_rules"))
    for extra_rule in _clean_list(host_state.get("bypass_rules")):
        if extra_rule not in rules:
            rules.append(extra_rule)
    for rule in rules:
        if _matches_bypass_rule(host, rule):
            return {
                "host": host,
                "decision": "bypassed",
                "reason": f"Matched custom bypass rule '{rule}'.",
            }

    if router_state in ("fail_closed", "connecting") or (kill_switch and router_state != "active"):
        return {
            "host": host,
            "decision": "blocked",
            "reason": f"Blocked by fail-closed Kill-Switch (router state: {router_state}).",
        }
    return {
        "host": host,
        "decision": "proxied",
        "reason": "Routed through Gluetun VPN tunnel.",
    }


class GluetunEgressPlugin(EgressProxyPlugin):
    """Official Gluetun VPN egress_proxy plugin."""

    def describe(self) -> dict[str, Any]:
        return {
            "id": "gluetun",
            "name": "Gluetun VPN",
            "modes": sorted(EGRESS_MODES),
            "provider_count": len(list_providers()),
            "daemon_plugin_id": DAEMON_PLUGIN_ID,
            "daemon_capability": DAEMON_CAPABILITY,
        }

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        errors: list[str] = []
        mode = str(config.get("mode") or "disabled").strip()
        if mode not in EGRESS_MODES:
            errors.append(f"Unsupported mode: {mode}")

        if mode == "external_proxy":
            proxy_url = str(config.get("external_proxy_url") or "").strip()
            if not proxy_url or not proxy_url.startswith(("http://", "https://")):
                errors.append("External proxy mode requires an http:// or https:// proxy URL.")

        if mode == "managed_service":
            provider_id = str(config.get("vpn_service_provider") or "custom").strip().lower()
            if get_provider(provider_id) is None:
                errors.append(f"Unknown VPN service provider: {provider_id}")
            vpn_type = str(config.get("vpn_type") or "wireguard").strip().lower()
            if vpn_type not in ("wireguard", "openvpn"):
                errors.append("vpn_type must be wireguard or openvpn.")

        raw_adv = config.get("advanced_env")
        if raw_adv is not None:
            if not isinstance(raw_adv, dict):
                errors.append("advanced_env must be a key-value object.")
            else:
                bad_keys = sorted(
                    str(k) for k in raw_adv if str(k).strip().upper() not in ALLOWED_ADVANCED_ENV_KEYS
                )
                if bad_keys:
                    errors.append(f"Disallowed advanced environment keys: {', '.join(bad_keys)}")

        return {"valid": not errors, "errors": errors}

    async def resolve_route(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        mode = str(config.get("mode") or "disabled").strip()
        kill_switch = bool(config.get("kill_switch", True))
        bypass_rules = _clean_list(config.get("bypass_rules"))
        bypass_local_targets = bool(config.get("bypass_local_targets", True))
        route_remote_arr = bool(config.get("route_remote_arr", False))

        if mode == "disabled":
            return {
                "mode": "disabled",
                "kill_switch": kill_switch,
                "bypass_rules": bypass_rules,
                "bypass_local_targets": bypass_local_targets,
                "route_remote_arr": route_remote_arr,
                "label": "Gluetun VPN (Disabled)",
            }

        if mode == "monitor_only":
            return {
                "mode": "monitor_only",
                "kill_switch": False,
                "bypass_rules": bypass_rules,
                "bypass_local_targets": bypass_local_targets,
                "route_remote_arr": route_remote_arr,
                "control_url": str(config.get("control_url") or "http://127.0.0.1:8000").strip(),
                "control_api_key": str(secrets.get("control_api_key") or "").strip() or None,
                "label": "Gluetun VPN (Monitor-Only)",
            }

        if mode == "external_proxy":
            return {
                "mode": "external_proxy",
                "kill_switch": kill_switch,
                "bypass_rules": bypass_rules,
                "bypass_local_targets": bypass_local_targets,
                "route_remote_arr": route_remote_arr,
                "proxy_url": str(config.get("external_proxy_url") or "").strip(),
                "proxy_username": str(secrets.get("external_proxy_username") or "").strip() or None,
                "proxy_password": str(secrets.get("external_proxy_password") or "").strip() or None,
                "control_url": str(config.get("control_url") or "").strip() or None,
                "control_api_key": str(secrets.get("control_api_key") or "").strip() or None,
                "label": "Gluetun VPN (External)",
            }

        # mode == "managed_service"
        try:
            runtime_env, secret_files = _build_daemon_env_and_secrets(config, secrets)
        except ConfigParseError as exc:
            raise PluginError(INVALID_CONFIG, str(exc)) from None

        return {
            "mode": "managed_service",
            "kill_switch": kill_switch,
            "bypass_rules": bypass_rules,
            "bypass_local_targets": bypass_local_targets,
            "route_remote_arr": route_remote_arr,
            "service_plugin_id": DAEMON_PLUGIN_ID,
            "service_capability": DAEMON_CAPABILITY,
            "runtime_env": runtime_env,
            "secret_files": secret_files,
            "label": "Gluetun VPN (Managed)",
        }

    def _query_control(
        self,
        control_url: str | None,
        api_key: str | None,
    ) -> dict[str, Any]:
        if not control_url:
            return {}
        try:
            client = GluetunControlClient(control_url, api_key=api_key, timeout=4.0)
            vpn_st = client.vpn_status()
            pub_ip = client.public_ip()
            out: dict[str, Any] = {
                "vpn_status": vpn_st.get("status"),
                "public_ip": pub_ip.get("public_ip") or pub_ip.get("ip"),
                "country": pub_ip.get("country"),
                "region": pub_ip.get("region"),
                "city": pub_ip.get("city"),
                "organization": pub_ip.get("organization"),
            }
            try:
                pf = client.port_forward()
                if pf.get("port"):
                    out["forwarded_port"] = pf.get("port")
            except ControlServerError:
                pass
            return out
        except (ValueError, ControlServerError) as exc:
            return {"control_error": str(exc)}

    async def _resolve_control_endpoint(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None,
    ) -> tuple[str | None, str | None, dict[str, Any] | None]:
        mode = str(config.get("mode") or "disabled").strip()
        if mode == "managed_service" and ctx is not None and ctx.has_capability("host.managed_service.v1"):
            client = HostClient(ctx)
            svc = await client.managed_service.status(DAEMON_PLUGIN_ID)
            return svc.get("control_endpoint"), None, dict(svc)
        if mode in ("external_proxy", "monitor_only"):
            url = str(config.get("control_url") or ("http://127.0.0.1:8000" if mode == "monitor_only" else "")).strip()
            key = str(secrets.get("control_api_key") or "").strip() or None
            return (url or None), key, None
        return None, None, None

    async def get_status(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        host_state: dict[str, Any] = {"state": "disabled", "mode": str(config.get("mode") or "disabled")}
        if ctx is not None and ctx.has_capability("host.egress.v1"):
            host_state = dict(await HostClient(ctx).egress.get_state())

        control_url, api_key, svc_status = await self._resolve_control_endpoint(config, secrets, ctx)
        ctrl = await asyncio.to_thread(self._query_control, control_url, api_key) if control_url else {}

        state = str(host_state.get("state") or "disabled")
        connected = state == "active" and ctrl.get("vpn_status", "running") == "running"
        return {
            "state": state,
            "mode": str(host_state.get("mode") or config.get("mode") or "disabled"),
            "connected": connected,
            "kill_switch": bool(host_state.get("kill_switch", config.get("kill_switch", True))),
            "public_ip": ctrl.get("public_ip"),
            "country": ctrl.get("country"),
            "region": ctrl.get("region"),
            "city": ctrl.get("city"),
            "isp": ctrl.get("organization"),
            "organization": ctrl.get("organization"),
            "uptime_seconds": (svc_status or {}).get("uptime_seconds"),
            "proxied_count": int(host_state.get("proxied_count") or 0),
            "bypassed_count": int(host_state.get("bypassed_count") or 0),
            "blocked_count": int(host_state.get("blocked_count") or 0),
            "details": {
                "vpn_status": ctrl.get("vpn_status"),
                "forwarded_port": ctrl.get("forwarded_port"),
                "control_error": ctrl.get("control_error"),
                "service": svc_status,
                "companions": host_state.get("companions") or [],
                "provider": config.get("vpn_service_provider"),
                "vpn_type": config.get("vpn_type"),
                "server_countries": config.get("server_countries"),
            },
        }

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        mode = str(config.get("mode") or "disabled").strip()
        if mode == "disabled":
            return {"ok": True, "message": "Gluetun VPN is currently disabled."}

        t0 = time.monotonic()
        if ctx is not None and ctx.has_capability("host.egress.v1") and mode in ("managed_service", "external_proxy"):
            probe = await HostClient(ctx).egress.probe_through_proxy(DEFAULT_PROBE_URL, timeout_seconds=10)
            elapsed = int((time.monotonic() - t0) * 1000)
            if not probe.get("ok"):
                return {
                    "ok": False,
                    "message": str(probe.get("error") or "VPN proxy probe failed."),
                    "latency_ms": probe.get("latency_ms", elapsed),
                }
            payload = probe.get("json") if isinstance(probe.get("json"), dict) else {}
            return {
                "ok": True,
                "message": "VPN tunnel verified end-to-end through Bazarr+ egress router.",
                "public_ip": payload.get("ip") or payload.get("public_ip"),
                "country": payload.get("country"),
                "latency_ms": probe.get("latency_ms", elapsed),
                "details": payload,
            }

        control_url, api_key, _ = await self._resolve_control_endpoint(config, secrets, ctx)
        if not control_url:
            return {"ok": False, "message": "No control server or active proxy endpoint available to test."}
        ctrl = await asyncio.to_thread(self._query_control, control_url, api_key)
        elapsed = int((time.monotonic() - t0) * 1000)
        if ctrl.get("control_error"):
            return {"ok": False, "message": str(ctrl["control_error"]), "latency_ms": elapsed}
        return {
            "ok": True,
            "message": "Gluetun Control Server reachable.",
            "public_ip": ctrl.get("public_ip"),
            "country": ctrl.get("country"),
            "latency_ms": elapsed,
            "details": ctrl,
        }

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
        payload = dict(params or {})

        if action == "detect_modes":
            host_caps: dict[str, Any] = {
                "managed_containers_enabled": False,
                "docker_available": False,
                "tun_device_available": False,
                "net_admin_supported": False,
            }
            daemon_status: dict[str, Any] = {"installed": False, "running": False, "state": "not_installed"}
            local_targets: list[dict[str, Any]] = []
            if ctx is not None and ctx.has_capability("host.managed_service.v1"):
                mc = HostClient(ctx).managed_service
                host_caps = dict(await mc.host_capabilities())
                daemon_status = dict(await mc.status(DAEMON_PLUGIN_ID))
            if ctx is not None and ctx.has_capability("host.egress.v1"):
                local_targets = list((await HostClient(ctx).egress.list_local_targets()).get("targets") or [])
            detected = await asyncio.to_thread(detect_existing_gluetun)
            return {
                "ok": True,
                "host_capabilities": host_caps,
                "daemon_status": daemon_status,
                "detected": detected,
                "local_targets": local_targets,
            }

        if action == "list_providers":
            return {
                "ok": True,
                "providers": list_providers(),
                "locations": COMMON_LOCATIONS,
                "allowed_advanced_env_keys": sorted(ALLOWED_ADVANCED_ENV_KEYS),
            }

        if action == "parse_wireguard":
            raw = str(payload.get("content") or "")
            try:
                parsed = parse_wireguard_conf(raw)
            except ConfigParseError as exc:
                raise PluginError(INVALID_CONFIG, str(exc)) from None
            return {
                "ok": True,
                "config_patch": parsed["config"],
                "secret_patch": parsed["secrets"],
                "summary": parsed["summary"],
            }

        if action == "parse_openvpn":
            raw = str(payload.get("content") or "")
            try:
                parsed = sanitize_openvpn_conf(raw)
            except ConfigParseError as exc:
                raise PluginError(INVALID_CONFIG, str(exc)) from None
            return {
                "ok": True,
                "sanitized_ovpn": parsed["sanitized_ovpn"],
                "stripped_directives": parsed["stripped_directives"],
                "stripped_count": parsed["stripped_count"],
                "summary": parsed["summary"],
            }

        if action == "apply_and_verify":
            route = await self.resolve_route(config, secrets, ctx)
            if ctx is None or not ctx.has_capability("host.egress.v1"):
                raise PluginError(INVALID_CONFIG, "host.egress.v1 capability is not granted.")
            client = HostClient(ctx)
            if route.get("mode") == "managed_service":
                if not ctx.has_capability("host.managed_service.v1"):
                    raise PluginError(INVALID_CONFIG, "host.managed_service.v1 capability is not granted.")
                await client.managed_service.reconcile(
                    DAEMON_PLUGIN_ID,
                    env=route.get("runtime_env") or {},
                    secret_files=route.get("secret_files") or {},
                    start=True,
                    force_recreate=bool(payload.get("force_recreate", False)),
                )
            applied = dict(await client.egress.apply_route(route))
            test_res = await self.test(config, secrets, ctx)
            status_res = await self.get_status(config, secrets, ctx)
            return {"ok": bool(test_res.get("ok", True)), "applied": applied, "test": test_res, "status": status_res}

        if action == "get_status":
            status_res = await self.get_status(config, secrets, ctx)
            local_targets = []
            if ctx is not None and ctx.has_capability("host.egress.v1"):
                local_targets = list((await HostClient(ctx).egress.list_local_targets()).get("targets") or [])
            return {"ok": True, "status": status_res, "local_targets": local_targets}

        if action == "reconnect":
            control_url, api_key, _ = await self._resolve_control_endpoint(config, secrets, ctx)
            if control_url:
                try:
                    await asyncio.to_thread(
                        lambda: GluetunControlClient(control_url, api_key=api_key, timeout=8.0).reconnect()
                    )
                    return {"ok": True, "message": "VPN tunnel reconnect requested."}
                except ControlServerError as exc:
                    return {"ok": False, "message": str(exc)}
            if (
                config.get("mode") == "managed_service"
                and ctx is not None
                and ctx.has_capability("host.managed_service.v1")
            ):
                res = await HostClient(ctx).managed_service.restart(DAEMON_PLUGIN_ID)
                return {"ok": bool(res.get("ok")), "message": "Managed Gluetun daemon restarted."}
            return {"ok": False, "message": "No active Gluetun tunnel to reconnect."}

        if action == "switch_location":
            country = str(payload.get("server_countries") or "").strip()
            city = str(payload.get("server_cities") or "").strip()
            next_cfg = dict(config)
            next_cfg["server_countries"] = country
            next_cfg["server_cities"] = city
            route = await self.resolve_route(next_cfg, secrets, ctx)
            if (
                route.get("mode") == "managed_service"
                and ctx is not None
                and ctx.has_capability("host.managed_service.v1")
            ):
                await HostClient(ctx).managed_service.reconcile(
                    DAEMON_PLUGIN_ID,
                    env=route.get("runtime_env") or {},
                    secret_files=route.get("secret_files") or {},
                    start=True,
                    force_recreate=True,
                )
                return {"ok": True, "message": f"Switched VPN location to {country or 'auto'}."}
            return {"ok": False, "message": "Location switching is only available in Managed Container mode."}

        if action == "emergency_pause":
            if ctx is None or not ctx.has_capability("host.egress.v1"):
                raise PluginError(INVALID_CONFIG, "host.egress.v1 capability is not granted.")
            res = dict(await HostClient(ctx).egress.apply_route({"mode": "disabled", "kill_switch": False}))
            return {"ok": True, "applied": res, "message": "VPN egress routing paused; direct routing restored."}

        if action == "test_route":
            target_url = str(payload.get("url") or "").strip()
            if not target_url:
                raise PluginError(INVALID_CONFIG, "Provide a URL or hostname to test.")
            state: dict[str, Any] = {"state": "disabled", "mode": str(config.get("mode") or "disabled")}
            targets: list[dict[str, Any]] = []
            if ctx is not None and ctx.has_capability("host.egress.v1"):
                state = dict(await HostClient(ctx).egress.get_state())
                targets = list((await HostClient(ctx).egress.list_local_targets()).get("targets") or [])
            evaluation = evaluate_route_decision(target_url, config, state, targets)
            return {
                "ok": evaluation["decision"] != "invalid",
                "target": target_url,
                "host": evaluation["host"],
                "decision": evaluation["decision"],
                "reason": evaluation["reason"],
                "state": state,
                "local_targets": targets,
            }

        if action == "get_logs":
            tail = int(payload.get("tail") or 120)
            if ctx is None or not ctx.has_capability("host.managed_service.v1"):
                return {"ok": False, "lines": [], "message": "Managed service logs unavailable."}
            res = dict(await HostClient(ctx).managed_service.logs(DAEMON_PLUGIN_ID, tail=max(1, min(tail, 500))))
            return {"ok": True, **res}

        if action == "required_fields":
            provider_id = str(payload.get("provider_id") or config.get("vpn_service_provider") or "mullvad")
            vpn_type = str(payload.get("vpn_type") or config.get("vpn_type") or "wireguard")
            return {
                "ok": True,
                "provider": get_provider(provider_id),
                "required_fields": required_fields_for(provider_id, vpn_type),
            }

        raise PluginError(INVALID_CONFIG, f"Unknown action: {action}")

    async def on_disable(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        if ctx is not None and ctx.has_capability("host.egress.v1"):
            await HostClient(ctx).egress.apply_route({"mode": "disabled", "kill_switch": False})
        if ctx is not None and ctx.has_capability("host.managed_service.v1"):
            try:
                await HostClient(ctx).managed_service.stop(DAEMON_PLUGIN_ID, wipe_secrets=True)
            except PluginError:
                pass
        return {"disabled": True}

    async def on_uninstall(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        return await self.on_disable(ctx)
