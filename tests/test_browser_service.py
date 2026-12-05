"""Контракты browser service на границе Playwright, без браузера и сети."""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import subprocess
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch
from urllib.parse import urlsplit

from xingchi_http import AccountDisabled, ApiError


SITE = 'https://xingchiapi.com'
MANAGEMENT = SITE + '/api/v1'
INFERENCE = 'https://api.xingchiapi.com/v1'
EMAIL = 'fixture@example.invalid'
PASSWORD = 'synthetic-password-only'
AUTH_TOKEN = 'synthetic-owner-only-jwt'
API_KEY = 'sk-synthetic-key-12345678901234567890'
SETTINGS = {
    'registration_enabled': True, 'email_verify_enabled': False,
    'invitation_code_enabled': False, 'turnstile_enabled': True,
    'tencent_captcha_enabled': False, 'aliyun_captcha_enabled': False,
}
KEY_ROW = {'id': 11, 'name': 'primary', 'group_id': 3, 'status': 'active', 'key': API_KEY}


def envelope(data: Any) -> dict[str, Any]:
    return {'code': 0, 'data': data}


class FakeResponse:
    def __init__(self, url: str, payload: Any, *, status: int = 200,
                 headers: dict[str, str] | None = None, method: str = 'GET') -> None:
        self.url = url
        self.status = status
        self.headers = headers or {}
        self.payload = payload
        self.request = SimpleNamespace(method=method)
        self.disposed = False

    async def body(self) -> bytes:
        if isinstance(self.payload, Exception):
            raise self.payload
        if isinstance(self.payload, bytes):
            return self.payload
        return json.dumps(self.payload).encode()

    async def dispose(self) -> None:
        self.disposed = True


class FakeLocator:
    def __init__(self, page: FakePage, kind: str, name: str) -> None:
        self.page, self.kind, self.name = page, kind, name

    async def count(self) -> int:
        self.page.session.assert_owner()
        key = (self.kind, self.name)
        polls = self.page.polls.get(key, 0)
        self.page.polls[key] = polls + 1
        if key in self.page.ambiguous:
            return 2
        delay = self.page.appear_after.get(key)
        if delay is not None and polls < delay:
            return 0
        return int(key in self.page.controls)

    async def is_visible(self, **kwargs: Any) -> bool:
        return bool(await self.count())

    async def is_enabled(self, **kwargs: Any) -> bool:
        return bool(await self.count())

    async def is_editable(self, **kwargs: Any) -> bool:
        return bool(await self.count())

    async def fill(self, value: str, **kwargs: Any) -> None:
        if not await self.count():
            raise AssertionError('Нет такого элемента fixture.')
        self.page.filled[self.name] = value
        self.page.session.events.append(('fill', self.name))

    async def click(self, **kwargs: Any) -> None:
        if not await self.count():
            raise AssertionError('Нет такой кнопки fixture.')
        self.page.clicks.append(self.name)
        self.page.session.events.append(('click', self.name))
        if self.page.click_error:
            raise self.page.click_error
        self.page.expectation.clicked = True


class FakeExpectation:
    def __init__(self, page: FakePage, predicate: Callable[[FakeResponse], bool]) -> None:
        self.page, self.predicate = page, predicate
        self.clicked = False

    async def __aenter__(self) -> FakeExpectation:
        self.page.expectation = self
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    @property
    def value(self) -> Any:
        async def receive() -> FakeResponse:
            if not self.clicked or not self.page.responses:
                raise TimeoutError('Ответ формы потерян ' + PASSWORD + AUTH_TOKEN)
            response = self.page.responses.pop(0)
            if not self.predicate(response):
                raise TimeoutError('Получен ответ другой формы.')
            return response
        return receive()


class FakePage:
    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.url = 'about:blank'
        self.controls = {
            ('placeholder', 'Enter your email'),
            ('placeholder', 'Create a strong password'),
            ('placeholder', 'Confirm your new password'),
            ('placeholder', 'Enter your password'),
            ('placeholder', 'Enter verification code'),
            ('button', 'Create Account'), ('button', 'Sign In'), ('button', 'Send Code'),
        }
        self.responses: list[FakeResponse] = []
        self.filled: dict[str, str] = {}
        self.clicks: list[str] = []
        self.navigations: list[str] = []
        self.click_error: Exception | None = None
        self.wait_error: Exception | None = None
        self.on_ready: Callable[[], None] | None = None
        self.waits = 0
        self.wait_args: list[Any] = []
        self.wait_expressions: list[str] = []
        self.captcha_ready = True
        self.expectation: FakeExpectation
        self.settle_calls: list[float | None] = []
        self.settle_predicates: list[Callable[[Any], bool]] = []
        self.settle_error: Exception | None = None
        self.appear_after: dict[tuple[str, str], int] = {}
        self.polls: dict[tuple[str, str], int] = {}
        self.ambiguous: set[tuple[str, str]] = set()

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.session.assert_owner()
        self.navigations.append(url)
        self.url = url

    async def wait_for_url(self, url: Any, **kwargs: Any) -> None:
        self.session.assert_owner()
        self.settle_calls.append(kwargs.get('timeout'))
        self.settle_predicates.append(url)
        if self.settle_error is not None:
            raise self.settle_error

    def get_by_placeholder(self, name: str, **kwargs: Any) -> FakeLocator:
        self.session.assert_owner()
        if kwargs.get('exact') is not True:
            raise AssertionError('Fixture требует точного совпадения.')
        return FakeLocator(self, 'placeholder', name)

    def get_by_label(self, name: str, **kwargs: Any) -> FakeLocator:
        self.session.assert_owner()
        return FakeLocator(self, 'label', name)

    def get_by_role(self, role: str, *, name: str, **kwargs: Any) -> FakeLocator:
        self.session.assert_owner()
        if kwargs.get('exact') is not True:
            raise AssertionError('Fixture требует точного совпадения.')
        return FakeLocator(self, role, name)

    def expect_response(self, predicate: Callable[[FakeResponse], bool], **kwargs: Any) -> FakeExpectation:
        self.session.assert_owner()
        return FakeExpectation(self, predicate)

    async def wait_for_function(self, expression: str, **kwargs: Any) -> Any:
        self.session.assert_owner()
        self.waits += 1
        self.wait_args.append(kwargs.get('arg'))
        self.wait_expressions.append(expression)
        self.session.events.append(('ready',))
        if not isinstance(kwargs.get('arg'), dict) or type(kwargs['arg'].get('required')) is not bool:
            raise AssertionError('CAPTCHA readiness must receive a known boolean requirement.')
        if kwargs['arg']['required'] and not self.captcha_ready:
            raise TimeoutError('Synthetic CAPTCHA remains pending.')
        if self.wait_error:
            raise self.wait_error
        if self.on_ready:
            self.on_ready()

        async def dispose() -> None:
            return None
        # Значение штатного CAPTCHA field никогда не покидает fake DOM.
        return SimpleNamespace(dispose=dispose)


class FakeRequest:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    async def fetch(self, url: str, **kwargs: Any) -> FakeResponse:
        self.session.assert_owner()
        self.session.events.append(('request', kwargs['method'], url))
        self.session.requests.append((url, kwargs))
        key = (kwargs['method'], url.split('?')[0])
        queue = self.session.routes.get(key, [])
        if not queue:
            raise AssertionError('Нет сетевого ответа fixture для ' + str(key))
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeSession:
    _owned = frozenset({'page', 'context', 'ref', 'auth_token', 'data'})

    def __init__(self, index: int, stop_event: Any, before_submit: Any) -> None:
        self.owner = threading.get_ident()
        self.events: list[tuple[Any, ...]] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.routes: dict[tuple[str, str], list[Any]] = {
            ('GET', MANAGEMENT + '/settings/public'): [
                FakeResponse(MANAGEMENT + '/settings/public', envelope(SETTINGS)),
            ],
        }
        self.ref = f'opaque-session-{index}'
        self.auth_token: str | None = None
        self.data: dict[str, Any] = {}
        self.stop_event, self.before_submit = stop_event, before_submit
        self.context = SimpleNamespace(request=FakeRequest(self))
        self.page = FakePage(self)

    def __getattribute__(self, name: str) -> Any:
        if name in object.__getattribute__(self, '_owned'):
            self.assert_owner()
        return object.__getattribute__(self, name)

    def assert_owner(self) -> None:
        if threading.get_ident() != self.owner:
            raise AssertionError('Playwright/session прочитан вне owner thread.')

    async def checkpoint(self) -> None:
        self.assert_owner()
        self.events.append(('checkpoint',))
        if self.stop_event is not None and self.stop_event.is_set():
            raise ApiError('Остановлено.', code='STOPPED')
        if self.before_submit is not None:
            self.before_submit()


class FakeLease:
    def __init__(self, index: int, **kwargs: Any) -> None:
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.session = self.executor.submit(
            FakeSession, index, kwargs['stop_event'], kwargs['before_submit'],
        ).result()
        self.closed = 0
        self.entered = 0
        self.calls: list[dict[str, Any]] = []
        self.call_error: Exception | None = None

    def __enter__(self) -> FakeLease:
        self.entered += 1
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        if not self.closed:
            self.closed += 1
            self.executor.shutdown()

    def call(self, operation: Any, *, mutating: bool = False, timeout: float | None = None) -> Any:
        self.calls.append({'mutating': mutating, 'timeout': timeout})
        if self.call_error:
            raise self.call_error
        result = self.executor.submit(lambda: asyncio.run(operation(self.session))).result()
        self._plain(result)
        return result

    @classmethod
    def _plain(cls, value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                cls._plain(key)
                cls._plain(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                cls._plain(item)
        elif value is not None and type(value) not in (str, int, float, bool):
            raise AssertionError('Owner вернул не DTO.')

    def owner(self, operation: Callable[[FakeSession], Any]) -> Any:
        return self.executor.submit(operation, self.session).result()


class FakeRuntime:
    def __init__(self) -> None:
        self.leases: list[FakeLease] = []
        self.open_args: list[dict[str, Any]] = []
        self.configure: Callable[[FakeSession], None] = lambda session: None

    def open_account(self, **kwargs: Any) -> FakeLease:
        self.open_args.append(kwargs)
        lease = FakeLease(len(self.leases) + 1, **kwargs)
        lease.owner(self.configure)
        self.leases.append(lease)
        return lease


class RuntimeFakeLocator:
    def __init__(self, page: RuntimeFakePage, kind: str, name: str) -> None:
        self.page, self.kind, self.name = page, kind, name

    async def count(self) -> int:
        return int((self.kind, self.name) in self.page.controls)

    async def is_visible(self, **kwargs: Any) -> bool:
        return bool(await self.count())

    async def fill(self, value: str, **kwargs: Any) -> None:
        if not await self.count():
            raise AssertionError('Нет такого элемента runtime fixture.')
        self.page.filled[self.name] = value

    async def click(self, **kwargs: Any) -> None:
        if not await self.count():
            raise AssertionError('Нет такой кнопки runtime fixture.')
        self.page.clicks.append(self.name)
        if self.page.expectation is not None:
            self.page.expectation.clicked = True
        if self.page.click_error is not None:
            raise self.page.click_error


class RuntimeFakeExpectation:
    def __init__(self, page: RuntimeFakePage, predicate: Callable[[FakeResponse], bool]) -> None:
        self.page, self.predicate = page, predicate
        self.clicked = False

    async def __aenter__(self) -> RuntimeFakeExpectation:
        self.page.expectation = self
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    @property
    def value(self) -> Any:
        async def receive() -> FakeResponse:
            if not self.clicked or not self.page.responses:
                raise TimeoutError('Ответ формы не получен в runtime fixture.')
            response = self.page.responses.pop(0)
            if not self.predicate(response):
                raise TimeoutError('Получен ответ другой формы.')
            return response
        return receive()


class RuntimeFakePage:
    def __init__(self, browser: RuntimeFakeBrowser) -> None:
        self.browser = browser
        self.url = 'about:blank'
        self.controls = {
            ('placeholder', 'Enter your email'),
            ('placeholder', 'Enter your password'),
            ('button', 'Sign In'),
        }
        self.responses = [FakeResponse(
            MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
        )]
        self.filled: dict[str, str] = {}
        self.clicks: list[str] = []
        self.waits = 0
        self.expectation: RuntimeFakeExpectation | None = None

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.url = url

    def get_by_placeholder(self, name: str, **kwargs: Any) -> RuntimeFakeLocator:
        if kwargs.get('exact') is not True:
            raise AssertionError('Runtime fixture требует точного совпадения.')
        return RuntimeFakeLocator(self, 'placeholder', name)

    def get_by_label(self, name: str, **kwargs: Any) -> RuntimeFakeLocator:
        return RuntimeFakeLocator(self, 'label', name)

    def get_by_role(self, role: str, *, name: str, **kwargs: Any) -> RuntimeFakeLocator:
        if kwargs.get('exact') is not True:
            raise AssertionError('Runtime fixture требует точного совпадения.')
        return RuntimeFakeLocator(self, role, name)

    async def wait_for_url(self, url: Any, **kwargs: Any) -> None:
        return None

    def expect_response(
        self, predicate: Callable[[FakeResponse], bool], **kwargs: Any,
    ) -> RuntimeFakeExpectation:
        return RuntimeFakeExpectation(self, predicate)

    async def wait_for_function(self, expression: str, **kwargs: Any) -> Any:
        self.waits += 1
        if self.browser.wait_error is not None:
            raise self.browser.wait_error

        async def dispose() -> None:
            return None
        return SimpleNamespace(dispose=dispose)


class RuntimeFakeRequest:
    def __init__(self, browser: RuntimeFakeBrowser) -> None:
        self.browser = browser

    async def fetch(self, url: str, **kwargs: Any) -> FakeResponse:
        self.browser.requests.append((url, kwargs))
        if url != MANAGEMENT + '/settings/public':
            raise AssertionError('Runtime fixture не допускает этот запрос: ' + url)
        return FakeResponse(url, envelope(SETTINGS))


class RuntimeFakeContext:
    def __init__(self, browser: RuntimeFakeBrowser) -> None:
        self.browser = browser
        self.request = RuntimeFakeRequest(browser)
        self.page: RuntimeFakePage | None = None
        self.closed = False

    async def new_page(self) -> RuntimeFakePage:
        self.page = RuntimeFakePage(self.browser)
        self.browser.pages.append(self.page)
        return self.page

    async def close(self) -> None:
        self.closed = True


class RuntimeFakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[RuntimeFakeContext] = []
        self.pages: list[RuntimeFakePage] = []
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.wait_error: Exception | None = TimeoutError('synthetic CAPTCHA remains pending')
        self.closed = False

    async def new_context(self) -> RuntimeFakeContext:
        context = RuntimeFakeContext(self)
        self.contexts.append(context)
        return context

    async def close(self) -> None:
        self.closed = True


class RuntimeFakeLaunchFactory:
    def __init__(self) -> None:
        self.browser = RuntimeFakeBrowser()
        self.calls = 0

    def __call__(self) -> RuntimeFakeBrowser:
        self.calls += 1
        return self.browser


class BrowserServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.browser_module = importlib.import_module('xingchi_browser_service')
            self.service_type = self.browser_module.BrowserService
        except ModuleNotFoundError as exc:
            if exc.name != 'xingchi_browser_service':
                raise
            self.fail('BrowserService ещё не реализован: ожидаемый RED нового контракта.')
        self.runtime = FakeRuntime()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        # Наружные HTTP-клиенты запрещены даже при отказах browser context.
        self.stack.enter_context(patch('xingchi_http.JsonHttp.__init__', side_effect=AssertionError('HTTP fallback')))
        self.stack.enter_context(patch('xingchi_http.JsonHttp.request', side_effect=AssertionError('HTTP fallback')))
        self.service = self.stack.enter_context(self.service_type(self.runtime))

    def configure(self, action: Callable[[FakeSession], None]) -> None:
        self.runtime.configure = action

    def ui(self, action: str = 'login', payload: Any = None, *, status: int = 200,
           headers: dict[str, str] | None = None) -> None:
        def configure(session: FakeSession) -> None:
            session.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/' + action,
                envelope({'access_token': AUTH_TOKEN}) if payload is None else payload,
                status=status, method='POST', headers=headers,
            ))
        self.configure(configure)

    def login(self) -> str:
        self.ui()
        return self.service.login(EMAIL, PASSWORD)

    @property
    def lease(self) -> FakeLease:
        return self.runtime.leases[-1]

    def owner(self, action: Callable[[FakeSession], Any]) -> Any:
        return self.lease.owner(action)

    def route(self, path: str, data: Any, *, method: str = 'GET', raw: bool = False,
              status: int = 200, headers: dict[str, str] | None = None,
              base: str = MANAGEMENT) -> FakeResponse:
        response = FakeResponse(base + path, data if raw else envelope(data), status=status, headers=headers)
        self.owner(lambda session: session.routes.setdefault((method, base + path), []).append(response))
        return response

    def test_lazy_lifetime_and_finally_close_release_exactly_one_lease(self) -> None:
        self.assertEqual(self.runtime.open_args, [])
        ref = self.login()
        self.assertEqual(ref, 'opaque-session-1')
        lease = self.lease
        self.assertEqual(lease.entered, 1)
        self.service.close()
        self.service.close()
        self.assertEqual(lease.closed, 1)
        with self.assertRaises(ApiError):
            self.service.public_settings()
        self.assertEqual(len(self.runtime.open_args), 1)

    def test_contextmanager_closes_on_exception_without_opening_unused_service(self) -> None:
        unused = self.service_type(self.runtime)
        unused.close()
        self.assertEqual(self.runtime.open_args, [])
        self.ui()
        with self.assertRaisesRegex(ValueError, 'fixture'):
            with self.service:
                self.service.login(EMAIL, PASSWORD)
                raise ValueError('fixture')
        self.assertEqual(self.lease.closed, 1)

    def test_login_is_owner_ui_auth_and_returns_only_ref(self) -> None:
        response = FakeResponse(
            MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
        )
        self.configure(lambda session: session.page.responses.append(response))
        ref = self.service.login(EMAIL, PASSWORD)
        self.assertTrue(self.service.handles_browser_interaction)
        self.assertNotIn(AUTH_TOKEN, repr(vars(self.service)))
        self.assertNotIn(AUTH_TOKEN, ref)
        self.assertEqual(self.owner(lambda s: s.auth_token), AUTH_TOKEN)
        self.assertEqual(self.owner(lambda s: s.page.filled), {
            'Enter your email': EMAIL, 'Enter your password': PASSWORD,
        })
        self.assertEqual(self.owner(lambda s: s.page.clicks), ['Sign In'])
        requests = self.owner(lambda s: s.requests)
        self.assertEqual(
            [url for url, _ in requests],
            [MANAGEMENT + '/settings/public'],
        )
        events = self.owner(lambda s: s.events)
        settings_request = events.index(('request', 'GET', MANAGEMENT + '/settings/public'))
        ready = events.index(('ready',))
        click = events.index(('click', 'Sign In'))
        self.assertLess(settings_request, ready)
        self.assertLess(ready, click)
        self.assertEqual(self.owner(lambda s: s.page.wait_args), [{'required': True}])
        self.assertTrue(response.disposed)

    def test_login_accepts_playwright_page_response_without_apiresponse_dispose(self) -> None:
        response = FakeResponse(
            MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
        )
        response.dispose = None
        self.configure(lambda session: session.page.responses.append(response))
        self.assertEqual(self.service.login(EMAIL, PASSWORD), 'opaque-session-1')
        self.assertEqual(self.owner(lambda s: s.auth_token), AUTH_TOKEN)

    def test_auth_settle_waits_for_client_navigation_only_after_login_or_register(self) -> None:
        for action in ('login', 'register'):
            runtime = FakeRuntime()

            def configure(session: FakeSession, action: str = action) -> None:
                session.page.responses.append(FakeResponse(
                    MANAGEMENT + '/auth/' + action,
                    envelope({'access_token': AUTH_TOKEN}), method='POST',
                ))

            runtime.configure = configure
            with self.service_type(runtime) as service:
                with self.subTest(action=action):
                    call = service.login if action == 'login' else service.register
                    self.assertEqual(call(EMAIL, PASSWORD), 'opaque-session-1')
                    lease = runtime.leases[0]
                    self.assertEqual(lease.owner(lambda s: s.page.settle_calls), [3000.0])
                    predicate = lease.owner(lambda s: s.page.settle_predicates[0])
                    self.assertFalse(predicate(SITE + '/' + action))
                    self.assertFalse(predicate(SITE + '/' + action + '?fixture=1'))
                    self.assertTrue(predicate(SITE + '/dashboard'))
                    self.assertEqual(lease.owner(lambda s: s.auth_token), AUTH_TOKEN)

    def test_auth_settle_is_skipped_for_send_verify_code(self) -> None:
        runtime = FakeRuntime()
        runtime.configure = lambda session: session.page.responses.append(FakeResponse(
            MANAGEMENT + '/auth/send-verify-code', envelope(None), method='POST',
        ))
        with self.service_type(runtime) as service:
            self.assertIsNone(service.check_email(EMAIL))
            self.assertEqual(runtime.leases[0].owner(lambda s: s.page.settle_calls), [])

    def test_auth_settle_timeout_does_not_change_confirmed_login(self) -> None:
        runtime = FakeRuntime()

        def configure(session: FakeSession) -> None:
            session.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
            ))
            session.page.settle_error = TimeoutError('synthetic navigation timeout')

        runtime.configure = configure
        with self.service_type(runtime) as service:
            self.assertEqual(service.login(EMAIL, PASSWORD), 'opaque-session-1')
            self.assertEqual(runtime.leases[0].owner(lambda s: s.auth_token), AUTH_TOKEN)

    def test_auth_settle_non_timeout_failure_never_publishes_token_or_ref(self) -> None:
        from xingchi_browser_errors import BrowserUnavailable

        runtime = FakeRuntime()

        def configure(session: FakeSession) -> None:
            session.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
            ))
            session.page.settle_error = RuntimeError('synthetic dead page ' + PASSWORD)

        runtime.configure = configure
        with self.service_type(runtime) as service:
            with self.assertRaises(ApiError) as caught:
                service.login(EMAIL, PASSWORD)
            self.assertIsInstance(caught.exception, BrowserUnavailable)
            self.assertTrue(caught.exception.uncertain)
            self.assertEqual(caught.exception.code, 'BROWSER_UNAVAILABLE')
            self.assertEqual(
                str(caught.exception),
                'Браузерная сессия потеряна после подтверждённой авторизации.',
            )
            self.assertNotIn('synthetic', str(caught.exception))
            self.assertNotIn(PASSWORD, str(caught.exception))
            self.assertIsNone(runtime.leases[0].owner(lambda s: s.auth_token))

    def test_auth_settle_playwright_timeout_class_returns_confirmed_login(self) -> None:
        class PlaywrightTimeout(Exception):
            pass

        PlaywrightTimeout.__name__ = 'TimeoutError'
        self.assertFalse(issubclass(PlaywrightTimeout, TimeoutError))

        runtime = FakeRuntime()

        def configure(session: FakeSession) -> None:
            session.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
            ))
            session.page.settle_error = PlaywrightTimeout('synthetic navigation timeout')

        runtime.configure = configure
        with self.service_type(runtime) as service:
            self.assertEqual(service.login(EMAIL, PASSWORD), 'opaque-session-1')
            self.assertEqual(runtime.leases[0].owner(lambda s: s.auth_token), AUTH_TOKEN)

    def test_register_fills_confirm_and_code_using_normal_form_response(self) -> None:
        self.ui('register')
        ref = self.service.register(EMAIL, PASSWORD, verify_code='123456')
        self.assertEqual(ref, 'opaque-session-1')
        self.assertEqual(self.owner(lambda s: s.page.filled), {
            'Enter your email': EMAIL, 'Create a strong password': PASSWORD,
            'Confirm your new password': PASSWORD, 'Enter verification code': '123456',
        })
        self.assertEqual(self.owner(lambda s: s.page.clicks), ['Create Account'])
        events = self.owner(lambda s: s.events)
        click = events.index(('click', 'Create Account'))
        self.assertEqual(events[click - 1], ('checkpoint',))
        self.assertLess(events.index(('ready',)), click - 1)
        self.assertTrue(self.lease.calls[-1]['mutating'])

    def test_send_verification_code_uses_ui_not_direct_post(self) -> None:
        self.ui('send-verify-code', envelope(None))
        self.assertIsNone(self.service.check_email(EMAIL))
        self.assertEqual(self.owner(lambda s: s.page.filled), {'Enter your email': EMAIL})
        self.assertEqual(self.owner(lambda s: s.page.clicks), ['Send Code'])
        self.assertEqual(self.owner(lambda s: s.requests)[0][0], MANAGEMENT + '/settings/public')

    def test_external_captcha_and_pending_oauth_are_rejected_before_submit(self) -> None:
        calls = [
            lambda: self.service.login(EMAIL, PASSWORD, 'do-not-transfer-captcha'),
            lambda: self.service.register(EMAIL, PASSWORD, 'do-not-transfer-captcha'),
            lambda: self.service.check_email(EMAIL, 'do-not-transfer-captcha'),
            lambda: self.service.check_email(EMAIL, pending_token='do-not-transfer-pending'),
            lambda: self.service.check_email(EMAIL, provider='github'),
        ]
        for call in calls:
            with self.subTest(call=call), self.assertRaises(ApiError) as caught:
                call()
            self.assertFalse(caught.exception.uncertain)
            self.assertNotIn('do-not-transfer', str(caught.exception))
        self.assertEqual(self.runtime.open_args, [])

    def test_invalid_auth_input_never_opens_browser(self) -> None:
        for call in (
            lambda: self.service.login('', PASSWORD),
            lambda: self.service.register(EMAIL, ''),
            lambda: self.service.register(EMAIL, PASSWORD, verify_code='１２３４５６'),
            lambda: self.service.register(EMAIL, PASSWORD, verify_code='bad'),
            lambda: self.service.check_email(''),
        ):
            with self.subTest(call=call), self.assertRaises(ApiError):
                call()
        self.assertEqual(self.runtime.open_args, [])

    @unittest.skipUnless(shutil.which('node'), 'Node.js нужен для локальной проверки JS predicate.')
    def test_turnstile_readiness_predicate_returns_only_boolean_for_widget_states(self) -> None:
        cases = [
            {'required': True, 'fields': [], 'widget': False},
            {'required': True, 'fields': [{'value': 'fixture-ready'}], 'widget': True},
            {'required': False, 'fields': [], 'widget': False},
            {'required': False, 'fields': [], 'widget': True},
            {'required': False, 'fields': [{'value': ''}], 'widget': False},
            {'required': False, 'fields': [{'value': 'fixture-ready'}], 'widget': False},
        ]
        script = r"""
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const predicate = eval('(' + input.expression + ')');
const values = input.cases.map(testCase => {
  globalThis.document = {
    querySelectorAll: () => testCase.fields,
    querySelector: () => testCase.widget ? {} : null,
  };
  const value = predicate({required: testCase.required});
  if (typeof value !== 'boolean') throw new Error('predicate must return boolean');
  return value;
});
process.stdout.write(JSON.stringify(values));
"""
        process = subprocess.run(
            ['node', '-e', script],
            input=json.dumps({'expression': self.browser_module._CAPTCHA_READY, 'cases': cases}),
            capture_output=True, text=True, check=True, timeout=10,
        )
        self.assertEqual(json.loads(process.stdout), [False, True, True, False, False, True])

    def test_browser_runtime_keeps_pre_click_captcha_failure_definite(self) -> None:
        from xingchi_browser_runtime import BrowserRuntime

        factory = RuntimeFakeLaunchFactory()
        runtime = BrowserRuntime(launch_factory=factory)
        self.addCleanup(runtime.close)
        with self.service_type(runtime) as service:
            with self.assertRaises(ApiError) as caught:
                service.login(EMAIL, PASSWORD)

        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(factory.calls, 1)
        self.assertEqual(factory.browser.pages[0].waits, 1)
        self.assertEqual(factory.browser.pages[0].clicks, [])
        self.assertEqual(len(factory.browser.pages[0].responses), 1)
        self.assertEqual(
            [url for url, _ in factory.browser.requests],
            [MANAGEMENT + '/settings/public'],
        )

    def test_widget_timeout_is_certain_and_does_not_click_or_retry(self) -> None:
        def configure(session: FakeSession) -> None:
            session.page.wait_error = TimeoutError('widget ' + PASSWORD)
        self.configure(configure)
        with self.assertRaises(ApiError) as caught:
            self.service.login(EMAIL, PASSWORD)
        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])
        self.assertEqual(len(self.lease.calls), 2)

    def test_stop_after_widget_wait_is_checked_immediately_before_click(self) -> None:
        stop = threading.Event()
        service = self.stack.enter_context(self.service_type(self.runtime, stop_event=stop))
        self.configure(lambda s: setattr(s.page, 'on_ready', stop.set))
        with self.assertRaises(ApiError) as caught:
            service.login(EMAIL, PASSWORD)
        self.assertEqual(caught.exception.code, 'STOPPED')
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_callback_and_account_identity_are_forwarded_to_runtime(self) -> None:
        before = lambda: None
        stop = threading.Event()
        service = self.stack.enter_context(self.service_type(
            self.runtime, stop_event=stop, before_submit=before, account_id='fixture-account',
        ))
        self.ui()
        service.login(EMAIL, PASSWORD)
        self.assertEqual(self.runtime.open_args, [{
            'stop_event': stop, 'before_submit': before, 'account_id': 'fixture-account',
        }])

    def test_missing_settings_fail_closed_before_readiness_or_submit(self) -> None:
        self.configure(lambda session: session.routes.pop(('GET', MANAGEMENT + '/settings/public')))
        with self.assertRaises(ApiError) as caught:
            self.service.login(EMAIL, PASSWORD)
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.owner(lambda s: s.page.waits), 0)
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_required_widget_is_never_treated_as_ready_while_empty(self) -> None:
        self.configure(lambda session: setattr(session.page, 'captcha_ready', False))
        with self.assertRaises(ApiError) as caught:
            self.service.login(EMAIL, PASSWORD)
        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.owner(lambda s: s.page.wait_args), [{'required': True}])
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_control_polls_until_hydrated_email_field_appears(self) -> None:
        def configure(session: FakeSession) -> None:
            session.page.appear_after[('placeholder', 'Enter your email')] = 3
            session.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/login', envelope({'access_token': AUTH_TOKEN}), method='POST',
            ))

        self.configure(configure)
        with patch.object(self.browser_module, '_CONTROL_INTERVAL', 0.01), \
                patch.object(self.browser_module, '_CONTROL_TIMEOUT', 1.0):
            self.assertEqual(self.service.login(EMAIL, PASSWORD), 'opaque-session-1')
        self.assertEqual(self.owner(lambda s: s.page.filled['Enter your email']), EMAIL)
        self.assertGreaterEqual(
            self.owner(lambda s: s.page.polls[('placeholder', 'Enter your email')]), 4,
        )

    def test_control_polls_for_whole_budget_then_fails_closed(self) -> None:
        self.configure(lambda session: session.page.controls.discard(('placeholder', 'Enter your email')))
        started = time.monotonic()
        with patch.object(self.browser_module, '_CONTROL_INTERVAL', 0.01), \
                patch.object(self.browser_module, '_CONTROL_TIMEOUT', 0.05):
            with self.assertRaises(ApiError) as caught:
                self.service.login(EMAIL, PASSWORD)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertGreater(
            self.owner(lambda s: s.page.polls[('placeholder', 'Enter your email')]), 1,
        )
        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_control_ambiguity_fails_immediately_without_polling(self) -> None:
        self.configure(lambda session: session.page.ambiguous.add(('placeholder', 'Enter your email')))
        started = time.monotonic()
        with self.assertRaises(ApiError) as caught:
            self.service.login(EMAIL, PASSWORD)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(
            self.owner(lambda s: s.page.polls[('placeholder', 'Enter your email')]), 1,
        )
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_missing_or_ambiguous_form_field_fails_closed_before_submit(self) -> None:
        self.configure(lambda s: s.page.controls.discard(('placeholder', 'Enter your email')))
        with patch.object(self.browser_module, '_CONTROL_TIMEOUT', 0.05):
            with self.assertRaises(ApiError) as caught:
                self.service.login(EMAIL, PASSWORD)
        self.assertEqual(caught.exception.code, 'BROWSER_INTERACTION_REQUIRED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.owner(lambda s: s.page.clicks), [])

    def test_lost_form_response_and_click_failure_are_uncertain_without_resubmit(self) -> None:
        for click_failure in (False, True):
            with self.subTest(click_failure=click_failure):
                runtime = FakeRuntime()
                if click_failure:
                    runtime.configure = lambda s: setattr(s.page, 'click_error', OSError(PASSWORD + AUTH_TOKEN))
                with self.service_type(runtime) as service:
                    with self.assertRaises(ApiError) as caught:
                        service.register(EMAIL, PASSWORD)
                    self.assertTrue(caught.exception.uncertain)
                    self.assertNotIn(PASSWORD, str(caught.exception))
                    self.assertNotIn(AUTH_TOKEN, str(caught.exception))
                    self.assertEqual(runtime.leases[0].owner(lambda s: s.page.clicks), ['Create Account'])

    def test_ui_response_must_match_post_endpoint_not_external_or_get(self) -> None:
        for url, method in ((MANAGEMENT + '/auth/login', 'GET'),
                            ('https://evil.invalid/api/v1/auth/login', 'POST')):
            self.ui()
            self.configure(lambda s, url=url, method=method: s.page.responses.append(FakeResponse(
                url, envelope({'access_token': AUTH_TOKEN}), method=method,
            )))
            runtime = FakeRuntime()
            runtime.configure = self.runtime.configure
            with self.service_type(runtime) as service:
                with self.subTest(url=url, method=method), self.assertRaises(ApiError) as caught:
                    service.login(EMAIL, PASSWORD)
                self.assertTrue(caught.exception.uncertain)
                self.assertIsNone(runtime.leases[0].owner(lambda s: s.auth_token))

    def test_auth_validation_and_2fa_never_publish_token(self) -> None:
        for data in ({}, {'access_token': '\r\nbad'}, {'access_token': 'has space'},
                     {'requires_2fa': True, 'access_token': AUTH_TOKEN}):
            runtime = FakeRuntime()
            runtime.configure = lambda s, data=data: s.page.responses.append(FakeResponse(
                MANAGEMENT + '/auth/login', envelope(data), method='POST',
            ))
            with self.service_type(runtime) as service:
                with self.subTest(data=data), self.assertRaises(ApiError):
                    service.login(EMAIL, PASSWORD)
                self.assertIsNone(runtime.leases[0].owner(lambda s: s.auth_token))
                if data.get('requires_2fa') is True:
                    self.assertEqual(
                        runtime.leases[0].owner(lambda s: s.page.settle_calls), [],
                    )

    def test_management_bearer_resolves_only_own_session_ref(self) -> None:
        ref = self.login()
        response = self.route('/auth/me', {'balance': 7.25, 'email': EMAIL})
        self.assertEqual(self.service.me(ref), {'balance': 7.25, 'email': EMAIL})
        url, options = self.owner(lambda s: s.requests[-1])
        self.assertEqual(url, MANAGEMENT + '/auth/me')
        self.assertEqual(options['headers']['Authorization'], 'Bearer ' + AUTH_TOKEN)
        self.assertNotIn(ref, str(options['headers']))
        self.assertEqual(options['headers']['X-User-UI-Request'], '1')
        self.assertEqual(options['max_redirects'], 0)
        self.assertTrue(response.disposed)
        events = self.owner(lambda s: s.events)
        self.assertEqual(events[-2][0], 'checkpoint')
        self.assertEqual(events[-1][0], 'request')
        with self.assertRaises(ApiError):
            self.service.me('foreign-session-ref')
        self.assertEqual(len(self.owner(lambda s: s.requests)), 2)

    def test_unauthenticated_and_foreign_account_do_not_reuse_other_context(self) -> None:
        ref = self.login()
        other = self.stack.enter_context(self.service_type(self.runtime))
        with self.assertRaises(ApiError) as caught:
            other.me(ref)
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(len(self.runtime.leases), 2)
        self.assertEqual(self.owner(lambda s: s.requests), [])
        self.assertIsNone(self.owner(lambda s: s.auth_token))

    def test_models_is_real_get_with_api_key_and_raw_shape_without_inference(self) -> None:
        ref = self.login()
        self.route('/models', {'data': [{'id': 'model-b'}, {'id': 'model-a'}, {'id': 'model-b'}]},
                   raw=True, base=INFERENCE)
        self.assertEqual(self.service.models(API_KEY), ['model-b', 'model-a'])
        url, options = self.owner(lambda s: s.requests[-1])
        self.assertEqual(url, INFERENCE + '/models')
        self.assertEqual(options['method'], 'GET')
        self.assertEqual(options['headers']['Authorization'], 'Bearer ' + API_KEY)
        self.assertNotIn('X-User-UI-Request', options['headers'])
        with self.assertRaises(ApiError):
            self.service.models(ref)
        self.assertEqual(len(self.owner(lambda s: s.requests)), 2)

    def test_transport_rejects_foreign_origins_paths_and_direct_auth(self) -> None:
        ref = self.login()
        for method, url in (
            ('GET', 'http://xingchiapi.com/api/v1/auth/me'),
            ('GET', 'https://xingchiapi.com.evil.invalid/api/v1/auth/me'),
            ('GET', 'https://user:pass@xingchiapi.com/api/v1/auth/me'),
            ('GET', 'https://xingchiapi.com:444/api/v1/auth/me'),
            ('GET', MANAGEMENT + '/auth/me#fragment'),
            ('GET', MANAGEMENT + '/%2e%2e/auth/me'),
            ('GET', MANAGEMENT + '/../../other'),
            ('POST', MANAGEMENT + '/auth/login'),
            ('POST', INFERENCE + '/chat/completions'),
            ('GET', INFERENCE + '/models/../chat/completions'),
            ('GET', 'https://evil.invalid/'),
        ):
            with self.subTest(url=url), self.assertRaises(ApiError) as caught:
                self.service.http.request(method, url, token=ref)
            self.assertFalse(caught.exception.uncertain)
        self.assertEqual(
            self.owner(lambda s: [url for url, _ in s.requests]),
            [MANAGEMENT + '/settings/public'],
        )

    def test_loopback_configuration_keeps_management_and_inference_bases_distinct(self) -> None:
        runtime = FakeRuntime()
        def configure(session: FakeSession) -> None:
            session.routes[('GET', 'http://127.0.0.1:8910/api/v1/settings/public')] = [
                FakeResponse('http://127.0.0.1:8910/api/v1/settings/public', envelope(SETTINGS)),
            ]
            session.routes[('GET', 'http://127.0.0.1:8911/v1/models')] = [
                FakeResponse('http://127.0.0.1:8911/v1/models', {'data': [{'id': 'fixture-model'}]}),
            ]
        runtime.configure = configure
        with self.service_type(runtime, base_url='http://127.0.0.1:8910/',
                               inference_url='http://127.0.0.1:8911/v1') as service:
            self.assertEqual(service.public_settings(), SETTINGS)
            self.assertEqual(service.models(API_KEY), ['fixture-model'])
            self.assertEqual(runtime.leases[0].owner(lambda s: [url for url, _ in s.requests]), [
                'http://127.0.0.1:8910/api/v1/settings/public', 'http://127.0.0.1:8911/v1/models',
            ])

    def test_untrusted_base_urls_are_rejected_without_opening_browser(self) -> None:
        for kwargs in ({'base_url': 'https://evil.invalid'},
                       {'base_url': 'http://xingchiapi.com'},
                       {'base_url': SITE + '/?token=bad'},
                       {'inference_url': 'https://evil.invalid/v1'},
                       {'challenge_timeout': 0}, {'challenge_timeout': float('inf')}):
            with self.subTest(kwargs=kwargs), self.assertRaises((ApiError, ValueError)):
                self.service_type(self.runtime, **kwargs)
        self.assertEqual(self.runtime.open_args, [])

    def test_management_403_user_not_active_maps_to_account_disabled(self) -> None:
        ref = self.login()
        response = self.route('/auth/me', {'code': 'USER_NOT_ACTIVE', 'data': None},
                              raw=True, status=403)
        with self.assertRaises(AccountDisabled) as caught:
            self.service.me(ref)
        self.assertEqual(caught.exception.code, 'USER_NOT_ACTIVE')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(str(caught.exception), 'Аккаунт отключён на сайте.')
        self.assertTrue(response.disposed)

    def test_management_403_other_code_stays_ordinary_error(self) -> None:
        ref = self.login()
        self.route('/auth/me', {'code': 'CAPTCHA_REQUIRED', 'data': None},
                   raw=True, status=403, headers={'retry-after': '9'})
        with self.assertRaises(ApiError) as caught:
            self.service.me(ref)
        self.assertNotIsInstance(caught.exception, AccountDisabled)
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, 'CAPTCHA_REQUIRED')
        self.assertEqual(caught.exception.retry_after, '9')
        self.assertFalse(caught.exception.uncertain)

    def test_management_user_not_active_string_code_maps_to_account_disabled(self) -> None:
        ref = self.login()
        self.route('/auth/me', {'code': 'USER_NOT_ACTIVE', 'data': None}, raw=True)
        with self.assertRaises(AccountDisabled) as caught:
            self.service.me(ref)
        self.assertEqual(caught.exception.code, 'USER_NOT_ACTIVE')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(str(caught.exception), 'Аккаунт отключён на сайте.')

    def test_management_other_string_and_int_codes_keep_previous_meaning(self) -> None:
        ref = self.login()
        self.route('/auth/me', {'code': 'RATE_LIMITED', 'data': None}, raw=True)
        with self.assertRaises(ApiError) as caught:
            self.service.me(ref)
        self.assertNotIsInstance(caught.exception, AccountDisabled)
        self.assertEqual(caught.exception.code, 'RATE_LIMITED')
        self.assertFalse(caught.exception.uncertain)

        self.route('/auth/me', {'code': 403, 'data': None}, raw=True)
        with self.assertRaises(ApiError) as caught:
            self.service.me(ref)
        self.assertEqual(caught.exception.code, 403)

    def test_management_non_token_code_is_rejected_before_payload_use(self) -> None:
        ref = self.login()
        for code in (True, '0', 'user_not_active', 'AB'):
            with self.subTest(code=code):
                self.route('/auth/me', {'code': code, 'data': {'secret': API_KEY}}, raw=True)
                with self.assertRaises(ApiError) as caught:
                    self.service.me(ref)
                self.assertNotIn(API_KEY, str(caught.exception))

    def test_http_errors_preserve_status_code_retry_and_certain_4xx_without_echo(self) -> None:
        ref = self.login()
        for status, code, uncertain in ((403, 'EMAIL_BLOCKED', False), (429, 'RATE_LIMITED', False),
                                        (503, 'UNAVAILABLE', True), (302, None, True)):
            response = self.route('/user/checkin', {'code': code, 'message': PASSWORD + AUTH_TOKEN},
                                  method='POST', raw=True, status=status, headers={'Retry-After': '17'})
            with self.subTest(status=status), self.assertRaises(ApiError) as caught:
                self.service.checkin(ref)
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(caught.exception.retry_after, '17')
            self.assertEqual(caught.exception.uncertain, uncertain)
            self.assertNotIn(PASSWORD, str(caught.exception))
            self.assertNotIn(AUTH_TOKEN, str(caught.exception))
            self.assertTrue(response.disposed)
        self.assertEqual(len(self.owner(lambda s: s.requests)), 5)

    def test_ui_http_error_keeps_metadata_and_never_resubmits(self) -> None:
        self.ui(payload={'code': 'RATE_LIMITED', 'message': PASSWORD}, status=429,
                headers={'retry-after': '19'})
        with self.assertRaises(ApiError) as caught:
            self.service.login(EMAIL, PASSWORD)
        self.assertEqual((caught.exception.status, caught.exception.code,
                          caught.exception.retry_after, caught.exception.uncertain),
                         (429, 'RATE_LIMITED', '19', False))
        self.assertEqual(self.owner(lambda s: s.page.clicks), ['Sign In'])
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_invalid_retry_after_is_discarded_and_application_code_is_retained(self) -> None:
        ref = self.login()
        self.route('/auth/me', {'code': 71, 'data': None}, raw=True,
                   headers={'Retry-After': '1\r\nSecret: ' + AUTH_TOKEN})
        with self.assertRaises(ApiError) as caught:
            self.service.me(ref)
        self.assertEqual(caught.exception.code, 71)
        self.assertFalse(caught.exception.uncertain)
        self.assertIsNone(caught.exception.retry_after)

    def test_broken_response_and_network_failure_are_uncertain_only_for_mutation(self) -> None:
        ref = self.login()
        for method, path, mutate in (('POST', '/user/checkin', True), ('GET', '/auth/me', False)):
            for failure in (b'{not-json', b'[]', b'{}', {'code': '0', 'data': {}},
                            OSError('network ' + PASSWORD + AUTH_TOKEN), b'x' * (2 * 1024 * 1024 + 1)):
                response = self.route(path, failure, raw=True, method=method)
                with self.subTest(method=method, failure=type(failure)), self.assertRaises(ApiError) as caught:
                    self.service.http.request(method, MANAGEMENT + path, token=ref)
                self.assertEqual(caught.exception.uncertain, mutate)
                self.assertNotIn(PASSWORD, str(caught.exception))
                self.assertNotIn(AUTH_TOKEN, str(caught.exception))
                self.assertTrue(response.disposed)

    def test_context_request_timeout_never_falls_back_or_retries(self) -> None:
        ref = self.login()
        self.owner(lambda s: s.routes.setdefault(('POST', MANAGEMENT + '/user/checkin'), []).append(
            TimeoutError(PASSWORD + AUTH_TOKEN),
        ))
        with self.assertRaises(ApiError) as caught:
            self.service.checkin(ref)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(len(self.owner(lambda s: s.requests)), 2)
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_service_shapes_and_validators_remain_those_of_existing_service(self) -> None:
        ref = self.login()
        cases = [
            ('checkin_status', '/user/checkin', {'enabled': True, 'claimed_today': False, 'total_count': 0},
             {'enabled': True, 'claimed_today': False, 'total_count': 0}, {}),
            ('groups', '/groups/available', [{'id': 3, 'name': 'fixture-group'}],
             [{'id': 3, 'name': 'fixture-group'}], {}),
            ('keys', '/keys', {'items': [KEY_ROW], 'total': 1, 'pages': 1}, [KEY_ROW], {}),
            ('dashboard_stats', '/usage/dashboard/stats', {'total_requests': 0, 'secret': PASSWORD},
             {'total_requests': 0}, {}),
            ('dedicated_balance', '/user/dedicated-balance', {'enabled': False}, {'enabled': False}, {}),
            ('welfare', '/user/welfare', {'rebate': {'enabled': False}}, {'rebate': {'enabled': False}}, {}),
            ('lottery_status', '/lottery', {'enabled': False, 'daily_limit': 0},
             {'enabled': False, 'daily_limit': 0}, {}),
            ('blind_box_status', '/lottery/blind-box', {'enabled': False}, {'enabled': False}, {}),
            ('usage', '/usage', {'items': [{'id': 1, 'total_cost': 0}], 'total': 1},
             {'items': [{'id': 1, 'total_cost': 0}], 'total': 1}, {'page_size': 1}),
            ('usage_stats', '/usage/stats', {'total_requests': 0}, {'total_requests': 0}, {}),
            ('usage_trend', '/usage/dashboard/trend', {'trend': []}, {'trend': []}, {}),
            ('usage_models', '/usage/dashboard/models', {'models': []}, {'models': []}, {}),
            ('usage_snapshot', '/usage/dashboard/snapshot-v2', {'trend': []}, {'trend': []},
             {'include_trend': True, 'include_model_stats': False, 'include_group_stats': False}),
        ]
        for name, path, payload, want, kwargs in cases:
            with self.subTest(name=name):
                self.route(path, payload)
                self.assertEqual(getattr(self.service, name)(ref, **kwargs), want)
                url, options = self.owner(lambda s: s.requests[-1])
                self.assertIn('timezone=UTC', url)
                self.assertEqual(options['method'], 'GET')
        self.route('/auth/me', {'balance': -1})
        with self.assertRaises(ApiError):
            self.service.me(ref)
        self.route('/user/checkin', {'enabled': True, 'claimed_today': 'false'})
        with self.assertRaises(ApiError):
            self.service.checkin_status(ref)

    def test_known_http_denial_remains_certain_when_error_body_is_lost(self) -> None:
        ref = self.login()
        for status in (403, 429):
            response = self.route('/user/checkin', OSError(PASSWORD + AUTH_TOKEN), method='POST',
                                  raw=True, status=status, headers={'Retry-After': '23'})
            with self.subTest(status=status), self.assertRaises(ApiError) as caught:
                self.service.checkin(ref)
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(caught.exception.retry_after, '23')
            self.assertFalse(caught.exception.uncertain)
            self.assertTrue(response.disposed)
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_runtime_control_and_generic_failure_are_safe_without_http_fallback(self) -> None:
        from xingchi_browser_errors import BrowserUnavailable

        self.login()
        control = BrowserUnavailable(status=503, retry_after='31')
        self.lease.call_error = control
        with self.assertRaises(BrowserUnavailable) as caught:
            self.service.me('opaque-session-1')
        self.assertIs(caught.exception, control)
        self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.retry_after),
                         ('BROWSER_UNAVAILABLE', 503, '31'))
        self.lease.call_error = OSError(PASSWORD + AUTH_TOKEN)
        with self.assertRaises(ApiError) as caught:
            self.service.checkin('opaque-session-1')
        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertNotIn(AUTH_TOKEN, str(caught.exception))
        self.assertEqual(self.owner(lambda s: [url for url, _ in s.requests]), [
            MANAGEMENT + '/settings/public',
        ])

    def test_failed_auth_invalidates_previous_owner_token(self) -> None:
        ref = self.login()
        self.owner(lambda s: s.page.responses.append(FakeResponse(
            MANAGEMENT + '/auth/login', envelope({}), method='POST',
        )))
        with self.assertRaises(ApiError):
            self.service.login(EMAIL, PASSWORD)
        self.assertIsNone(self.owner(lambda s: s.auth_token))
        with self.assertRaises(ApiError):
            self.service.me(ref)
        self.assertEqual(self.owner(lambda s: [url for url, _ in s.requests]), [
            MANAGEMENT + '/settings/public',
        ])

    def test_stop_before_context_request_preserves_control_and_sends_nothing(self) -> None:
        stop = threading.Event()
        service = self.stack.enter_context(self.service_type(self.runtime, stop_event=stop))
        self.ui()
        ref = service.login(EMAIL, PASSWORD)
        stop.set()
        with self.assertRaises(ApiError) as caught:
            service.checkin(ref)
        self.assertEqual(caught.exception.code, 'STOPPED')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.owner(lambda s: s.page.clicks), ['Sign In'])
        self.assertEqual(self.owner(lambda s: [url for url, _ in s.requests]), [
            MANAGEMENT + '/settings/public',
        ])

    def test_payload_disposal_failure_does_not_hide_original_http_denial(self) -> None:
        ref = self.login()
        response = self.route('/user/checkin', {'code': 'RATE_LIMITED'}, method='POST',
                              raw=True, status=429, headers={'Retry-After': '29'})
        async def broken_dispose() -> None:
            raise OSError(PASSWORD + AUTH_TOKEN)
        response.dispose = broken_dispose
        with self.assertRaises(ApiError) as caught:
            self.service.checkin(ref)
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.uncertain),
                         (429, 'RATE_LIMITED', False))
        self.assertEqual(caught.exception.retry_after, '29')
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_finally_close_does_not_mask_original_uncertain_mutation(self) -> None:
        runtime = FakeRuntime()
        service = self.service_type(runtime)
        def broken_exit(lease: FakeLease, *args: Any) -> None:
            lease.close()
            raise OSError(PASSWORD)
        with patch.object(FakeLease, '__exit__', new=broken_exit):
            with self.assertRaises(ApiError) as caught:
                with service:
                    service.register(EMAIL, PASSWORD)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(runtime.leases[-1].closed, 1)
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_create_key_quota_is_forwarded_by_browser_transport(self) -> None:
        ref = self.login()
        for quota in (0, 12.5):
            with self.subTest(quota=quota):
                self.route('/keys', KEY_ROW, method='POST')
                self.assertEqual(self.service.create_key(ref, 'primary', 3, quota=quota), KEY_ROW)
                _, options = self.owner(lambda s: s.requests[-1])
                self.assertEqual(json.loads(options['data']), {
                    'name': 'primary', 'group_id': 3, 'quota': quota,
                })

    def test_create_key_invalid_quota_is_rejected_before_browser_request(self) -> None:
        ref = self.login()
        requests_before = len(self.owner(lambda s: s.requests))
        for quota in (-1, float('nan'), float('inf'), True):
            with self.subTest(quota=quota), self.assertRaises(ApiError) as caught:
                self.service.create_key(ref, 'primary', 3, quota=quota)
            self.assertFalse(caught.exception.uncertain)
            self.assertNotIn(API_KEY, str(caught.exception))
        self.assertEqual(len(self.owner(lambda s: s.requests)), requests_before)

    def test_mutation_payloads_use_service_validation_and_no_implicit_retries(self) -> None:
        ref = self.login()
        self.route('/keys', KEY_ROW, method='POST')
        self.assertEqual(self.service.create_key(ref, 'primary', 3), KEY_ROW)
        _, options = self.owner(lambda s: s.requests[-1])
        data = options.get('data')
        self.assertEqual(json.loads(data) if isinstance(data, (str, bytes)) else data,
                         {'name': 'primary', 'group_id': 3})
        result = {'prize_index': 0, 'prize_kind': 'balance', 'prize_amount': 0,
                  'available_tickets': 0, 'draws_today': 1}
        self.route('/lottery/draw', result, method='POST')
        self.assertEqual(self.service.draw_lottery(ref), result)
        self.route('/usage/dashboard/api-keys-usage', {'stats': {'11': {'total_actual_cost': 0}}}, method='POST')
        self.assertEqual(self.service.key_usage(ref, [11]), {'stats': {'11': {'total_actual_cost': 0}}})
        self.assertEqual(len(self.owner(lambda s: s.requests)), 4)


if __name__ == '__main__':
    unittest.main()
