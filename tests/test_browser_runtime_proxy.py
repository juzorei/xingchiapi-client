"""Тесты передачи Tor-прокси в AsyncCamoufox без запуска браузера."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xingchi_browser_runtime import BrowserRuntime

_PROXY = "http://127.0.0.1:9410"
_ENV_KEYS = ("XINGCHI_PROXY", "XINGCHI_TOR_PORT", "XINGCHI_REQUIRE_TOR")
_INSTANCES: list[_FakeAsyncCamoufox] = []


def _env(**values: str):
    base = {key: value for key, value in os.environ.items() if key not in _ENV_KEYS}
    base.update(values)
    return patch.dict(os.environ, base, clear=True)


class _FakePage:
    async def close(self) -> None:
        return None


class _FakeContext:
    async def new_page(self) -> _FakePage:
        return _FakePage()

    async def close(self) -> None:
        return None


class _FakeBrowser:
    async def new_context(self) -> _FakeContext:
        return _FakeContext()

    async def close(self) -> None:
        return None


class _FakeAsyncCamoufox:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        _INSTANCES.append(self)

    async def __aenter__(self) -> _FakeBrowser:
        return _FakeBrowser()

    async def __aexit__(self, *exc_info) -> bool:
        return False


def _fake_modules() -> dict[str, ModuleType]:
    package = ModuleType("camoufox")
    package.__path__ = []  # type: ignore[attr-defined]
    async_api = ModuleType("camoufox.async_api")
    async_api.AsyncCamoufox = _FakeAsyncCamoufox
    package.async_api = async_api  # type: ignore[attr-defined]
    return {"camoufox": package, "camoufox.async_api": async_api}


class BrowserRuntimeProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        _INSTANCES.clear()

    def _launch(self, runtime: BrowserRuntime) -> None:
        with patch.dict(sys.modules, _fake_modules()), patch.object(
            BrowserRuntime, "_preflight_camoufox", staticmethod(lambda: None),
        ):
            lease = runtime.open_account()
            lease.close()

    def test_env_proxy_is_passed_to_camoufox(self) -> None:
        with _env(XINGCHI_PROXY=_PROXY):
            runtime = BrowserRuntime()
        try:
            self._launch(runtime)
        finally:
            runtime.close()
        self.assertEqual(len(_INSTANCES), 1)
        self.assertEqual(_INSTANCES[0].kwargs["proxy"], {"server": _PROXY})
        self.assertFalse(_INSTANCES[0].kwargs["headless"])

    def test_explicit_proxy_is_passed_to_camoufox(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"):
            runtime = BrowserRuntime(proxy=_PROXY)
        try:
            self._launch(runtime)
        finally:
            runtime.close()
        self.assertEqual(_INSTANCES[0].kwargs["proxy"], {"server": _PROXY})

    def test_no_proxy_keeps_camoufox_options_unchanged(self) -> None:
        with _env():
            runtime = BrowserRuntime()
        try:
            self._launch(runtime)
        finally:
            runtime.close()
        self.assertNotIn("proxy", _INSTANCES[0].kwargs)

    def test_require_tor_without_proxy_refuses_to_start(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"), self.assertRaises(RuntimeError) as caught:
            BrowserRuntime()
        self.assertIn("Tor", str(caught.exception))
        self.assertEqual(_INSTANCES, [])

    def test_invalid_proxy_is_rejected(self) -> None:
        with _env(), self.assertRaises(ValueError):
            BrowserRuntime(proxy="http://10.0.0.1:9410")

    def test_tor_port_env_is_normalized_for_camoufox(self) -> None:
        with _env(XINGCHI_TOR_PORT="9410"):
            runtime = BrowserRuntime()
        try:
            self._launch(runtime)
        finally:
            runtime.close()
        self.assertEqual(
            _INSTANCES[0].kwargs["proxy"], {"server": "http://127.0.0.1:9410"},
        )


if __name__ == "__main__":
    unittest.main()
