"""Gluetun HTTP Control Server client and sibling/monitor auto-detector.

Standard library only (urllib + socket). Never logs API keys or credentials.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class ControlServerError(RuntimeError):
    """Raised when a Gluetun Control Server call fails."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so X-API-Key can never be forwarded to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Gluetun Control Server redirect refused (HTTP {code})",
            headers,
            fp,
        )


class GluetunControlClient:
    """Thin stdlib client for Gluetun's ``/v1/*`` HTTP Control Server API."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        raw = (base_url or "").strip().rstrip("/")
        if not raw:
            raise ValueError("Control server base URL is required")
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("Control server base URL must be http:// or https://")
        self.base_url = raw
        self.api_key = (api_key or "").strip() or None
        self.timeout = float(timeout)

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        # Control Server calls talk to the local front/sibling directly, never via proxy env or redirects.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        try:
            with opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ControlServerError("Control server response exceeded size limit")
                if not raw:
                    return {}
                decoded = json.loads(raw.decode("utf-8"))
                return decoded if isinstance(decoded, dict) else {"data": decoded}
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise ControlServerError(f"Gluetun Control Server returned HTTP {code}") from None
        except urllib.error.URLError as exc:
            raise ControlServerError(f"Gluetun Control Server unreachable: {exc.reason}") from None
        except (OSError, ValueError) as exc:
            raise ControlServerError(f"Gluetun Control Server error: {exc}") from None

    def vpn_status(self) -> dict[str, Any]:
        return self._request("GET", "/v1/vpn/status")

    def public_ip(self) -> dict[str, Any]:
        return self._request("GET", "/v1/publicip/ip")

    def vpn_settings(self) -> dict[str, Any]:
        return self._request("GET", "/v1/vpn/settings")

    def port_forward(self) -> dict[str, Any]:
        return self._request("GET", "/v1/portforward")

    def dns_status(self) -> dict[str, Any]:
        return self._request("GET", "/v1/dns/status")

    def reconnect(self) -> dict[str, Any]:
        """Trigger a clean VPN tunnel reconnect via PUT /v1/vpn/status."""
        self._request("PUT", "/v1/vpn/status", payload={"status": "stopped"})
        return self._request("PUT", "/v1/vpn/status", payload={"status": "running"})


def _tcp_reachable(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect_existing_gluetun(
    *,
    timeout: float = 0.6,
    probe_fn=None,
) -> dict[str, Any]:
    """Probe for sibling Gluetun containers or shared ``network_mode: service:gluetun``.

    Returns structured detection flags without raising on network errors.
    """
    check = probe_fn if callable(probe_fn) else _tcp_reachable

    # 1. Monitor-only mode: Bazarr+ shares Gluetun's network namespace (127.0.0.1:8000).
    local_control = bool(check("127.0.0.1", 8000, timeout))
    # 2. Sibling Docker Compose container named 'gluetun' on shared bridge.
    sibling_proxy = bool(check("gluetun", 8888, timeout))
    sibling_control = bool(check("gluetun", 8000, timeout))

    recommended = "managed_service"
    if sibling_proxy:
        recommended = "external_proxy"
    elif local_control:
        recommended = "monitor_only"

    return {
        "local_control_detected": local_control,
        "local_control_url": "http://127.0.0.1:8000" if local_control else None,
        "sibling_proxy_detected": sibling_proxy,
        "sibling_proxy_url": "http://gluetun:8888" if sibling_proxy else None,
        "sibling_control_detected": sibling_control,
        "sibling_control_url": "http://gluetun:8000" if sibling_control else None,
        "recommended_external_mode": recommended,
    }
