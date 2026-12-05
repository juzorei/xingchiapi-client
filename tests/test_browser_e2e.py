"""Opt-in E2E реального Camoufox: XINGCHI_BROWSER_E2E=1.

Бинарник должен быть установлен заранее. Автозагрузка отключена самим способом
запуска. Сеть страниц и context.request ограничена origin синтетического сервера;
это не утверждение о системном трафике процесса Firefox вне BrowserContext.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import copy
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from browser_site_fixture import BrowserSite


class MemoryStore:
    """Только синтетические данные в RAM; никаких файлов и баз данных."""

    def __init__(self):
        self.state = {}
        self.history = []

    def load(self):
        return copy.deepcopy(self.state)

    def append(self, full_state):
        self.state = copy.deepcopy(full_state)
        self.history.append(copy.deepcopy(full_state))


_CAMOUFOX_BROWSER_PIN = "official/158.0.1-beta.41"


def _installed_executable() -> Path:
    configured = os.environ.get("XINGCHI_BROWSER_EXECUTABLE") or os.environ.get("CAMOUFOX_EXECUTABLE_PATH")
    if configured:
        candidate = Path(configured)
    else:
        from camoufox.pkgman import CamoufoxNotInstalled, selected_launch_path

        try:
            candidate = Path(selected_launch_path(_CAMOUFOX_BROWSER_PIN))
        except (CamoufoxNotInstalled, ValueError, FileNotFoundError):
            candidate = Path()
    if not candidate.is_file():
        raise RuntimeError(
            "E2E не выполнен: нужен заранее установленный Camoufox "
            f"({_CAMOUFOX_BROWSER_PIN}); укажите XINGCHI_BROWSER_EXECUTABLE. "
            "Автозагрузка запрещена."
        )
    return candidate.resolve()


class CamoufoxPreflightTests(unittest.TestCase):
    def test_default_preflight_selects_the_pinned_local_build(self):
        from camoufox import pkgman

        with patch.dict(os.environ, {"XINGCHI_BROWSER_EXECUTABLE": "", "CAMOUFOX_EXECUTABLE_PATH": ""}):
            with patch.object(pkgman, "selected_launch_path", return_value=__file__) as selected:
                self.assertEqual(_installed_executable(), Path(__file__).resolve())
        selected.assert_called_once_with("official/158.0.1-beta.41")

    def test_missing_pinned_build_is_reported_without_fallback_download(self):
        from camoufox import pkgman

        with patch.dict(os.environ, {"XINGCHI_BROWSER_EXECUTABLE": "", "CAMOUFOX_EXECUTABLE_PATH": ""}):
            with patch.object(pkgman, "selected_launch_path", side_effect=ValueError("not installed")) as selected:
                with self.assertRaisesRegex(RuntimeError, "заранее установленный Camoufox"):
                    _installed_executable()
        selected.assert_called_once_with("official/158.0.1-beta.41")


class LoopbackGuard:
    """Не передаёт в журнал URL query, заголовки, тела запросов или секреты."""

    def __init__(self):
        self.origins = set()
        self.blocked = 0
        self.page_requests = 0
        self.api_requests = 0
        self.launches = 0
        self.active_contexts = 0
        self.max_active_contexts = 0
        self.created_contexts = 0
        self.closed_contexts = 0
        self._lock = threading.Lock()

    def allows(self, url):
        if not isinstance(url, str):
            return False
        try:
            parts = urlsplit(url)
            origin = f"{parts.scheme}://{parts.netloc}"
            with self._lock:
                return (
                    parts.scheme == "http" and parts.hostname == "127.0.0.1"
                    and parts.username is None and parts.password is None
                    and not parts.fragment and origin in self.origins
                )
        except ValueError:
            return False

    def add_origin(self, origin):
        parts = urlsplit(origin)
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port:
            raise ValueError("E2E origin должен быть синтетическим loopback URL.")
        with self._lock:
            self.origins.add(origin)

    def remove_origin(self, origin):
        with self._lock:
            self.origins.discard(origin)

    async def page_route(self, route):
        if not self.allows(route.request.url):
            self.blocked += 1
            await route.abort("blockedbyclient")
            return
        self.page_requests += 1
        await route.continue_()

    async def websocket_route(self, route):
        # Этот сайт не использует WebSocket; connect_to_server не вызывается.
        self.blocked += 1
        await route.close(code=1008, reason="Synthetic fixture has no WebSocket")


class _GuardedRequest:
    def __init__(self, request, guard):
        self._request, self._guard = request, guard

    async def fetch(self, url, **kwargs):
        if not self._guard.allows(url) or kwargs.get("max_redirects") != 0:
            self._guard.blocked += 1
            raise AssertionError("APIRequestContext вышел за разрешённый loopback contract.")
        # У Playwright свой HTTP-клиент: context.route его не перехватывает.
        if kwargs.get("max_retries", 0) != 0:
            self._guard.blocked += 1
            raise AssertionError("Повторы HTTP мутаций запрещены в synthetic E2E.")
        self._guard.api_requests += 1
        return await self._request.fetch(url, **kwargs)


class _GuardedContext:
    def __init__(self, context, guard):
        self._context, self._guard = context, guard
        self.request = _GuardedRequest(context.request, guard)
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._context, name)

    async def close(self, **kwargs):
        if self._closed:
            return
        try:
            await self._context.close(**kwargs)
        finally:
            self._closed = True
            self._guard.active_contexts -= 1
            self._guard.closed_contexts += 1


class _GuardedBrowser:
    def __init__(self, browser, guard):
        self._browser, self._guard = browser, guard

    def __getattr__(self, name):
        return getattr(self._browser, name)

    async def new_context(self, **kwargs):
        kwargs["service_workers"] = "block"
        context = await self._browser.new_context(**kwargs)
        try:
            # Оба перехватчика устанавливаются до первой page/навигации.
            await context.route("**/*", self._guard.page_route)
            await context.route_web_socket("**/*", self._guard.websocket_route)
        except BaseException:
            await context.close()
            raise
        self._guard.created_contexts += 1
        self._guard.active_contexts += 1
        self._guard.max_active_contexts = max(self._guard.max_active_contexts, self._guard.active_contexts)
        return _GuardedContext(context, self._guard)


class _NativeLaunch:
    def __init__(self, binary, guard):
        self.binary, self.guard = binary, guard
        self.manager = None

    async def __aenter__(self):
        from camoufox.addons import DefaultAddons
        from camoufox.async_api import AsyncCamoufox

        # An explicit installed executable prevents pkgman from auto-fetching a build.
        self.manager = AsyncCamoufox(
            headless=False, executable_path=str(self.binary), geoip=False,
            exclude_addons=list(DefaultAddons),
            firefox_user_prefs={
                "app.update.enabled": False,
                "browser.safebrowsing.downloads.enabled": False,
                "browser.safebrowsing.malware.enabled": False,
                "browser.safebrowsing.phishing.enabled": False,
                "datareporting.healthreport.uploadEnabled": False,
                "datareporting.policy.dataSubmissionEnabled": False,
                "toolkit.telemetry.enabled": False,
                "toolkit.telemetry.unified": False,
                "network.prefetch-next": False,
                "network.dns.disablePrefetch": True,
                "network.captive-portal-service.enabled": False,
                "network.connectivity-service.enabled": False,
                "media.peerconnection.enabled": False,
            },
        )
        browser = await self.manager.__aenter__()
        self.guard.launches += 1
        return _GuardedBrowser(browser, self.guard)

    async def __aexit__(self, *args):
        if self.manager is not None:
            await self.manager.__aexit__(*args)


@unittest.skipUnless(os.environ.get("XINGCHI_BROWSER_E2E") == "1", "Real Camoufox E2E: требуется XINGCHI_BROWSER_E2E=1")
class BrowserEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # SDK и production browser modules импортируются только после явного opt-in.
        from xingchi_browser_runtime import BrowserRuntime
        from xingchi_browser_service import BrowserService

        binary = _installed_executable()
        cls.service_class = BrowserService
        cls.guard = LoopbackGuard()
        cls.runtime = BrowserRuntime(
            max_contexts=8, headed=True,
            launch_factory=lambda: _NativeLaunch(binary, cls.guard),
        )
        cls.addClassCleanup(cls.runtime.close)

    def tearDown(self):
        self.assertEqual(self.guard.blocked, 0, "Обнаружена попытка запроса вне synthetic origin.")
        self.assertEqual(self.guard.active_contexts, 0, "BrowserContext не закрыт.")
        self.assertEqual(self.runtime.status()["active_contexts"], 0)

    @contextmanager
    def synthetic_site(self, **kwargs):
        from xingchi_flow import Provisioner

        with BrowserSite(**kwargs) as site, ExitStack() as stack:
            self.guard.add_origin(site.base_url)
            stack.callback(self.guard.remove_origin, site.base_url)
            # Настоящие runners, только metadata указывают на текущий synthetic origin.
            stack.enter_context(patch.object(Provisioner, "SITE", site.base_url))
            stack.enter_context(patch.object(Provisioner, "API_BASE_URL", site.base_url + "/v1"))
            stack.enter_context(patch("xingchi_checkin.SITE", site.base_url))
            yield site

    def service(self, site, *, account_id, challenge_timeout=5, before_submit=None):
        return self.service_class(
            self.runtime, account_id=account_id,
            base_url=site.base_url, inference_url=site.base_url + "/v1",
            challenge_timeout=challenge_timeout, before_submit=before_submit,
        )

    def test_two_parallel_isolated_contexts_complete_all_runners(self):
        from xingchi_checkin import CheckinRunner
        from xingchi_flow import Provisioner
        from xingchi_reporting import REPORT_SLOTS, ReportingRunner

        with self.synthetic_site() as site:
            rendezvous = threading.Barrier(2)
            starts = self.guard.created_contexts

            def provision(index):
                email = f"parallel-{index}@example.invalid"
                store = MemoryStore()
                with self.service(site, account_id=f"synthetic-{index}") as api:
                    api.public_settings()
                    rendezvous.wait(timeout=30)
                    complete = Provisioner(api, store).run(
                        email=email, password=f"Synthetic-only-{index}-password!42",
                        key_name="synthetic-primary", group_name="GPT公益",
                    )
                    daily = CheckinRunner(api, store).run()
                    token = api.login(email, store.load()["password"])
                    report = ReportingRunner(api, store).collect(daily, token, balance=True)
                    return complete, report, api.me(token), api.keys(token)

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(provision, index) for index in range(2)]
                results = [future.result(timeout=90) for future in futures]

            self.assertEqual(self.guard.launches, 1)
            self.assertEqual(self.guard.created_contexts - starts, 2)
            self.assertGreaterEqual(self.guard.max_active_contexts, 2)
            self.assertEqual(len({state["api_key"] for state, _, _, _ in results}), 2)
            for index, (state, report, profile, keys) in enumerate(results):
                with self.subTest(account=index):
                    email = f"parallel-{index}@example.invalid"
                    self.assertEqual(state["stage"], "complete")
                    self.assertEqual(state["models"], ["fixture-model"])
                    self.assertEqual(profile["email"], email)
                    self.assertEqual(profile["balance"], 3.5)
                    self.assertEqual([key["key"] for key in keys], [state["api_key"]])
                    for slot in REPORT_SLOTS:
                        self.assertIsNone(report["reports"][slot]["error"], slot)
                        self.assertIsNotNone(report["reports"][slot]["checked_at"], slot)
                    account_id = site.account_id(email)
                    for action in ("register", "checkin", "key"):
                        self.assertEqual(site.mutation_count(action, account_id=account_id), 1)
                    self.assertEqual(site.request_count("POST", "/api/v1/user/checkin", account_id=account_id), 1)
            self.assertGreater(self.guard.page_requests, 0)
            self.assertGreater(self.guard.api_requests, 0)

    def test_uncertain_resume_reconciles_without_repeating_any_mutation(self):
        from xingchi_flow import Provisioner
        from xingchi_http import ApiError

        scenarios = (
            ("register", "registering", "/api/v1/auth/register"),
            ("checkin", "checking_in", "/api/v1/user/checkin"),
            ("key", "creating_key", "/api/v1/keys"),
        )
        for action, stage, path in scenarios:
            with self.subTest(action=action), self.synthetic_site() as site:
                store = MemoryStore()
                site.drop_next_response(action)
                with self.service(site, account_id="synthetic-resume") as api:
                    with self.assertRaises(ApiError) as caught:
                        Provisioner(api, store).run(
                            email="resume@example.test", password="Synthetic-resume-password!42",
                            key_name="synthetic-primary",
                        )
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(store.load()["stage"], stage)
                self.assertEqual(site.request_count("POST", path), 1)
                self.assertEqual(site.mutation_count(action), 1)
                with self.service(site, account_id="synthetic-resume") as api:
                    completed = Provisioner(api, store).run(key_name="synthetic-primary")
                self.assertEqual(completed["stage"], "complete")
                self.assertEqual(site.request_count("POST", path), 1)
                for mutation in ("register", "checkin", "key"):
                    self.assertEqual(site.mutation_count(mutation), 1)

    def test_native_widget_timeout_never_submits_and_delayed_widget_allows_auth(self):
        from xingchi_http import ApiError

        with self.synthetic_site(widget_delay_ms=None) as site:
            with self.service(site, account_id="synthetic-timeout", challenge_timeout=0.3) as api:
                with self.assertRaises(ApiError) as caught:
                    api.register("timeout@example.invalid", "Synthetic-timeout-password!42")
            self.assertFalse(caught.exception.uncertain)
            self.assertEqual(site.request_count("POST", "/api/v1/auth/register"), 0)
            self.assertEqual(site.mutation_count("register"), 0)
        with self.synthetic_site(widget_delay_ms=250) as site:
            with self.service(site, account_id="synthetic-delayed", challenge_timeout=5) as api:
                token = api.register("delayed@example.invalid", "Synthetic-delayed-password!42")
                self.assertEqual(api.me(token)["email"], "delayed@example.invalid")
            self.assertEqual(site.request_count("POST", "/api/v1/auth/register"), 1)


if __name__ == "__main__":
    unittest.main()
