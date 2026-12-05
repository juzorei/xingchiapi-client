"""Тесты конфигурации Tor-транспорта без реальной сети."""

from __future__ import annotations

import io
import os
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import xingchi_tor

_ENV_KEYS = ("XINGCHI_PROXY", "XINGCHI_TOR_PORT", "XINGCHI_REQUIRE_TOR")


def _env(**values: str):
    base = {key: value for key, value in os.environ.items() if key not in _ENV_KEYS}
    base.update(values)
    return patch.dict(os.environ, base, clear=True)


class ResolveProxyTests(unittest.TestCase):
    def test_proxy_env_is_validated_and_returned(self) -> None:
        with _env(XINGCHI_PROXY="http://127.0.0.1:9410"):
            self.assertEqual(xingchi_tor.resolve_proxy(), "http://127.0.0.1:9410")

    def test_tor_port_env_builds_loopback_proxy(self) -> None:
        with _env(XINGCHI_TOR_PORT="9410"):
            self.assertEqual(xingchi_tor.resolve_proxy(), "http://127.0.0.1:9410")

    def test_proxy_env_wins_over_tor_port(self) -> None:
        with _env(
            XINGCHI_PROXY="http://localhost:9500",
            XINGCHI_TOR_PORT="9410",
        ):
            self.assertEqual(xingchi_tor.resolve_proxy(), "http://localhost:9500")

    def test_no_env_keeps_direct_transport(self) -> None:
        with _env():
            self.assertIsNone(xingchi_tor.resolve_proxy())

    def test_bad_proxy_values_are_rejected(self) -> None:
        bad_values = (
            "https://127.0.0.1:9410",
            "socks5://127.0.0.1:9410",
            "http://10.0.0.1:9410",
            "http://127.0.0.1",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:9410/path",
            "http://user:pass@127.0.0.1:9410",
            "not-a-url",
        )
        for value in bad_values:
            with self.subTest(value=value), _env(
                XINGCHI_PROXY=value,
            ), self.assertRaises(ValueError):
                xingchi_tor.resolve_proxy()

    def test_bad_tor_port_is_rejected(self) -> None:
        for value in ("0", "65536", "abc", "-1"):
            with self.subTest(value=value), _env(
                XINGCHI_TOR_PORT=value,
            ), self.assertRaises(ValueError):
                xingchi_tor.resolve_proxy()


class RequireProxyTests(unittest.TestCase):
    def test_require_tor_without_proxy_raises_russian_error(self) -> None:
        for value in ("1", "true", "TRUE", "yes"):
            with self.subTest(value=value), _env(
                XINGCHI_REQUIRE_TOR=value,
            ), self.assertRaises(RuntimeError) as caught:
                xingchi_tor.require_proxy()
            self.assertIn("Tor", str(caught.exception))

    def test_require_tor_with_proxy_returns_proxy(self) -> None:
        with _env(
            XINGCHI_REQUIRE_TOR="1",
            XINGCHI_PROXY="http://127.0.0.1:9410",
        ):
            self.assertEqual(
                xingchi_tor.require_proxy(), "http://127.0.0.1:9410",
            )

    def test_explicit_proxy_satisfies_require_tor(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"):
            self.assertEqual(
                xingchi_tor.require_proxy("http://127.0.0.1:9410"),
                "http://127.0.0.1:9410",
            )

    def test_disabled_require_tor_keeps_direct_transport(self) -> None:
        for value in ("", "0", "false", "no"):
            with self.subTest(value=value), _env(XINGCHI_REQUIRE_TOR=value):
                self.assertIsNone(xingchi_tor.require_proxy())


class ProxyOpenerTests(unittest.TestCase):
    def test_opener_contains_http_and_https_proxy(self) -> None:
        opener = xingchi_tor.proxy_opener("http://127.0.0.1:9410")
        handlers = [
            handler for handler in opener.handlers
            if isinstance(handler, urllib.request.ProxyHandler)
        ]
        self.assertEqual(len(handlers), 1)
        self.assertEqual(handlers[0].proxies, {
            "http": "http://127.0.0.1:9410",
            "https": "http://127.0.0.1:9410",
        })

    def test_opener_without_proxy_has_no_configured_proxy(self) -> None:
        with _env():
            opener = xingchi_tor.proxy_opener(None)
        handlers = [
            handler for handler in opener.handlers
            if isinstance(handler, urllib.request.ProxyHandler)
        ]
        self.assertTrue(all(not handler.proxies for handler in handlers))

    def test_bad_proxy_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            xingchi_tor.proxy_opener("http://10.0.0.1:9410")

    def test_no_proxy_env_does_not_bypass_pinned_proxy(self) -> None:
        with patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
            opener = xingchi_tor.proxy_opener("http://127.0.0.1:9410")
        handler = next(
            item for item in opener.handlers
            if isinstance(item, urllib.request.ProxyHandler)
        )
        request = urllib.request.Request("https://api.example.test/v1/models")
        self.assertIsNone(
            handler.proxy_open(request, "http://127.0.0.1:9410", "https")
        )
        self.assertEqual(request.host, "127.0.0.1:9410")


class _FakeResponse(io.BytesIO):
    pass


class _FakeOpener:
    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.calls: list[tuple[str, float | None]] = []

    def open(self, url: str, timeout: float | None = None) -> _FakeResponse:
        self.calls.append((url, timeout))
        return _FakeResponse(self.payload.encode("ascii"))


class VerifyExitTests(unittest.TestCase):
    def _factory(self, proxied_ip: str, direct_ip: str):
        proxy_opener = _FakeOpener(proxied_ip)
        direct_opener = _FakeOpener(direct_ip)

        def factory(proxy, *handlers):
            return proxy_opener if proxy is not None else direct_opener

        return factory, proxy_opener, direct_opener

    def test_different_exit_ip_is_confirmed(self) -> None:
        factory, proxied, direct = self._factory("203.0.113.7", "198.51.100.9")
        with _env(
            XINGCHI_REQUIRE_TOR="1",
            XINGCHI_PROXY="http://127.0.0.1:9410",
        ), patch("xingchi_tor.proxy_opener", side_effect=factory):
            result = xingchi_tor.verify_exit(
                "http://127.0.0.1:9410",
                echo_urls=("https://echo.test/ip",),
                timeout=7.5,
            )
        self.assertEqual(result, "203.0.113.7")
        self.assertEqual(proxied.calls, [("https://echo.test/ip", 7.5)])
        self.assertEqual(direct.calls, [("https://echo.test/ip", 7.5)])

    def test_same_exit_ip_is_rejected_without_leaking_addresses(self) -> None:
        factory, _proxied, _direct = self._factory("203.0.113.7", "203.0.113.7")
        with _env(
            XINGCHI_REQUIRE_TOR="1",
            XINGCHI_PROXY="http://127.0.0.1:9410",
        ), patch("xingchi_tor.proxy_opener", side_effect=factory), self.assertRaises(
            RuntimeError,
        ) as caught:
            xingchi_tor.verify_exit(
                "http://127.0.0.1:9410",
                echo_urls=("https://echo.test/ip",),
            )
        message = str(caught.exception)
        self.assertIn("Tor", message)
        self.assertNotIn("203.0.113.7", message)
        self.assertNotIn("198.51.100.9", message)

    def test_same_ip_is_allowed_without_require_tor(self) -> None:
        factory, _proxied, direct = self._factory("203.0.113.7", "203.0.113.7")
        with _env(
            XINGCHI_PROXY="http://127.0.0.1:9410",
        ), patch("xingchi_tor.proxy_opener", side_effect=factory):
            result = xingchi_tor.verify_exit(
                "http://127.0.0.1:9410",
                echo_urls=("https://echo.test/ip",),
            )
        self.assertEqual(result, "203.0.113.7")
        self.assertEqual(direct.calls, [])

    def test_require_tor_without_proxy_fails_before_network(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"), patch(
            "xingchi_tor.proxy_opener", side_effect=AssertionError("network"),
        ), self.assertRaises(RuntimeError):
            xingchi_tor.verify_exit(
                None, echo_urls=("https://echo.test/ip",),
            )

    def test_bad_proxy_is_rejected_before_network(self) -> None:
        with patch(
            "xingchi_tor.proxy_opener", side_effect=AssertionError("network"),
        ), self.assertRaises(ValueError):
            xingchi_tor.verify_exit(
                "http://10.0.0.1:9410",
                echo_urls=("https://echo.test/ip",),
            )

    def test_invalid_first_echo_falls_back_to_next_url(self) -> None:
        calls: list[str] = []

        class Opener:
            def open(self, url: str, timeout: float | None = None):
                calls.append(url)
                payload = "not-an-ip" if url.endswith("bad") else "203.0.113.7"
                return _FakeResponse(payload.encode("ascii"))

        with patch("xingchi_tor.proxy_opener", return_value=Opener()):
            result = xingchi_tor.verify_exit(
                "http://127.0.0.1:9410",
                echo_urls=("https://echo.test/bad", "https://echo.test/ok"),
            )
        self.assertEqual(result, "203.0.113.7")
        self.assertEqual(
            calls, ["https://echo.test/bad", "https://echo.test/ok"],
        )

    def test_all_echo_services_failing_is_reported(self) -> None:
        class Opener:
            def open(self, url: str, timeout: float | None = None):
                raise OSError("connection refused")

        with patch(
            "xingchi_tor.proxy_opener", return_value=Opener(),
        ), self.assertRaises(RuntimeError) as caught:
            xingchi_tor.verify_exit(
                "http://127.0.0.1:9410",
                echo_urls=("https://echo.test/ip",),
            )
        self.assertIn("IP", str(caught.exception))


class VerifyRequiredRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        xingchi_tor._VERIFIED_ROUTE = None
        self.addCleanup(setattr, xingchi_tor, "_VERIFIED_ROUTE", None)

    def test_without_require_tor_does_not_touch_network(self) -> None:
        with _env(XINGCHI_PROXY="http://127.0.0.1:9410"), patch(
            "xingchi_tor.verify_exit",
        ) as verify:
            self.assertEqual(
                xingchi_tor.verify_required_route(), "http://127.0.0.1:9410",
            )
        verify.assert_not_called()

    def test_require_tor_verifies_once_per_proxy(self) -> None:
        with _env(
            XINGCHI_REQUIRE_TOR="1",
            XINGCHI_PROXY="http://127.0.0.1:9410",
        ), patch("xingchi_tor.verify_exit", return_value="203.0.113.7") as verify:
            self.assertEqual(
                xingchi_tor.verify_required_route(), "http://127.0.0.1:9410",
            )
            self.assertEqual(
                xingchi_tor.verify_required_route(), "http://127.0.0.1:9410",
            )
        self.assertEqual(verify.call_count, 1)

    def test_require_tor_without_proxy_fails(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"), self.assertRaises(RuntimeError):
            xingchi_tor.verify_required_route()


if __name__ == "__main__":
    unittest.main()
