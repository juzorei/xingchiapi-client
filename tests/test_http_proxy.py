"""Тесты прокси в JsonHttp без реальных сетевых вызовов."""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xingchi_http import JsonHttp, NoRedirect

_PROXY = "http://127.0.0.1:9410"
_ENV_KEYS = ("XINGCHI_PROXY", "XINGCHI_TOR_PORT", "XINGCHI_REQUIRE_TOR")


def _env(**values: str):
    base = {key: value for key, value in os.environ.items() if key not in _ENV_KEYS}
    base.update(values)
    return patch.dict(os.environ, base, clear=True)


class _Response(io.BytesIO):
    status = 200

    def __init__(self, payload: bytes = b'{"code":0,"data":{"ok":true}}') -> None:
        super().__init__(payload)
        self.headers: dict[str, str] = {}


class JsonHttpProxyTests(unittest.TestCase):
    def test_env_proxy_builds_opener_with_no_redirect(self) -> None:
        fake_opener = Mock()
        with _env(XINGCHI_PROXY=_PROXY), patch(
            "xingchi_http.proxy_opener", return_value=fake_opener,
        ) as factory:
            client = JsonHttp()
        self.assertIs(client.opener, fake_opener)
        self.assertEqual(factory.call_args.args[0], _PROXY)
        self.assertTrue(
            any(isinstance(handler, NoRedirect) for handler in factory.call_args.args[1:]),
        )

    def test_request_goes_through_proxy_opener(self) -> None:
        fake_opener = Mock()
        fake_opener.open.return_value = _Response()
        with _env(XINGCHI_PROXY=_PROXY), patch(
            "xingchi_http.proxy_opener", return_value=fake_opener,
        ):
            client = JsonHttp()
            result = client.request(
                "GET", "https://api.xingchiapi.com/v1/models",
                token="test-token",
            )
        self.assertEqual(result, {"ok": True})
        request = fake_opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.xingchiapi.com/v1/models")
        self.assertEqual(fake_opener.open.call_args.kwargs["timeout"], 25.0)

    def test_require_tor_without_proxy_fails_before_opener(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"), patch(
            "xingchi_http.proxy_opener", side_effect=AssertionError("network"),
        ) as factory, self.assertRaises(RuntimeError):
            JsonHttp()
        factory.assert_not_called()

    def test_invalid_proxy_is_rejected(self) -> None:
        with _env(), self.assertRaises(ValueError):
            JsonHttp(proxy="http://10.0.0.1:9410")

    def test_explicit_opener_is_kept(self) -> None:
        opener = Mock()
        with _env(XINGCHI_PROXY=_PROXY), patch(
            "xingchi_http.proxy_opener", side_effect=AssertionError("unused"),
        ):
            client = JsonHttp(opener=opener)
        self.assertIs(client.opener, opener)


if __name__ == "__main__":
    unittest.main()
