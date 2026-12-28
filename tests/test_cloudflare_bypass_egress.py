"""The cloudflare_bypass image only connects to public addresses."""

import asyncio
import importlib.util
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("cloudflare_bypass_egress", ROOT / "images" / "cloudflare_bypass" / "egress.py")
egress = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = egress
_spec.loader.exec_module(egress)


def lookup(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in addresses]


class AddressTests(unittest.TestCase):
    def test_public_addresses(self):
        for address in ("1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"):
            self.assertTrue(egress.is_public(address), address)

    def test_everything_else(self):
        for address in (
            "127.0.0.1", "10.0.0.1", "172.17.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
            "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fd00::1", "ff02::1", "::ffff:192.168.1.1",
        ):  # fmt: skip
            self.assertFalse(egress.is_public(address), address)


class UrlTests(unittest.TestCase):
    def test_other_spellings_of_a_private_address(self):
        for host in ("127.0.0.1", "2130706433", "0x7f000001", "0177.0.0.1", "[::1]", "[::ffff:10.0.0.1]"):
            self.assertFalse(egress.url_is_public(f"http://{host}/"), host)

    def test_a_name_with_one_private_address_is_refused(self):
        with mock.patch.object(egress.socket, "getaddrinfo", return_value=lookup("1.1.1.1", "192.168.1.1")):
            self.assertFalse(egress.url_is_public("https://subs.example/"))
        with mock.patch.object(egress.socket, "getaddrinfo", return_value=lookup("1.1.1.1")):
            self.assertTrue(egress.url_is_public("https://subs.example/"))

    def test_a_name_that_does_not_resolve_is_refused(self):
        with mock.patch.object(egress.socket, "getaddrinfo", side_effect=socket.gaierror):
            self.assertFalse(egress.url_is_public("https://subs.example/"))


class ConnectTests(unittest.IsolatedAsyncioTestCase):
    def resolves_to(self, *addresses):
        answer = mock.AsyncMock(return_value=lookup(*addresses))
        patcher = mock.patch.object(asyncio.get_running_loop(), "getaddrinfo", answer)
        patcher.start()
        self.addCleanup(patcher.stop)
        return answer

    async def test_a_private_address_is_never_connected_to(self):
        self.resolves_to("1.1.1.1", "10.0.0.1")
        with mock.patch.object(egress.asyncio, "open_connection") as connect:
            with self.assertRaises(PermissionError):
                await egress.open_public("subs.example", 443)
        connect.assert_not_called()

    async def test_the_checked_address_is_the_one_connected_to(self):
        answer = self.resolves_to("1.1.1.1")
        with mock.patch.object(egress.asyncio, "open_connection", mock.AsyncMock(return_value="streams")) as connect:
            self.assertEqual(await egress.open_public("subs.example", 443), "streams")
        connect.assert_awaited_once_with("1.1.1.1", 443)
        answer.assert_awaited_once()

    async def test_the_next_address_is_tried_when_one_is_down(self):
        self.resolves_to("2606:4700:4700::1111", "1.1.1.1")
        connect = mock.AsyncMock(side_effect=[OSError("no route"), "streams"])
        with mock.patch.object(egress.asyncio, "open_connection", connect):
            self.assertEqual(await egress.open_public("subs.example", 443), "streams")

    async def test_the_last_error_is_raised_when_all_are_down(self):
        self.resolves_to("1.1.1.1")
        with mock.patch.object(egress.asyncio, "open_connection", mock.AsyncMock(side_effect=OSError("refused"))):
            with self.assertRaisesRegex(OSError, "refused"):
                await egress.open_public("subs.example", 443)


if __name__ == "__main__":
    unittest.main()
