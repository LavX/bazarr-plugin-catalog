"""Public addresses only: what the browser may connect to.

A page can send the browser anywhere, with a redirect, a script or a hostname that changes its address between two
lookups. So the rule is applied where the connection is made, to the very address that is connected to.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Callable
from urllib.parse import urlsplit

CONNECT_TIMEOUT_SECONDS = 10.0


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


def _public_addresses(infos: list, allowed: Callable[[str], bool]) -> list[str]:
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses or not all(allowed(address) for address in addresses):
        raise PermissionError("not a public address")
    return addresses


def url_is_public(url: str, allowed: Callable[[str], bool] = is_public) -> bool:
    """False for a private address and for a name that does not resolve."""
    try:
        return bool(_public_addresses(socket.getaddrinfo(urlsplit(url).hostname, None), allowed))
    except (OSError, ValueError):
        return False


async def open_public(host: str, port: int, allowed: Callable[[str], bool] = is_public):
    """Connect to ``host``. The name is looked up once, so the address that was checked is the one that is used."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    failure: Exception = OSError("no address")
    for address in _public_addresses(infos, allowed):
        try:
            return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT_SECONDS)
        except (OSError, asyncio.TimeoutError) as error:
            failure = error
    raise failure
