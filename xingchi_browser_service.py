"""Синхронный Service через выделенную браузерную сессию аккаунта.

Playwright, cookies и настоящий JWT доступны только операции на owner thread
BrowserRuntime. Внешний код получает непрозрачный session.ref и обычные DTO.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar
from urllib.parse import urlsplit

from xingchi_api import Service
from xingchi_browser_errors import BrowserInteractionRequired, BrowserUnavailable
from xingchi_http import AccountDisabled, ApiError, _CODE_TOKEN, _validated_retry_after

if TYPE_CHECKING:
    from xingchi_browser_runtime import BrowserRuntime


_T = TypeVar('_T')
_MAX_RESPONSE = 2 * 1024 * 1024
_REQUEST_TIMEOUT = 25.0
_CONTROL_TIMEOUT = 10.0
_CONTROL_INTERVAL = 0.2
_SETTLE_TIMEOUT = 3.0
_SETTINGS_KEY = 'xingchi_browser_service.turnstile_enabled'
_ERROR_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,95}\Z')
_MANAGEMENT_METHODS = {
    '/settings/public': frozenset({'GET'}),
    '/auth/me': frozenset({'GET'}),
    '/user/checkin': frozenset({'GET', 'POST'}),
    '/groups/available': frozenset({'GET'}),
    '/keys': frozenset({'GET', 'POST'}),
    '/user/dedicated-balance': frozenset({'GET'}),
    '/user/welfare': frozenset({'GET'}),
    '/lottery': frozenset({'GET'}),
    '/lottery/draw': frozenset({'POST'}),
    '/lottery/blind-box': frozenset({'GET'}),
    '/lottery/blind-box/open': frozenset({'POST'}),
    '/usage': frozenset({'GET'}),
    '/usage/stats': frozenset({'GET'}),
    '/usage/dashboard/stats': frozenset({'GET'}),
    '/usage/dashboard/trend': frozenset({'GET'}),
    '/usage/dashboard/models': frozenset({'GET'}),
    '/usage/dashboard/snapshot-v2': frozenset({'GET'}),
    '/usage/dashboard/api-keys-usage': frozenset({'POST'}),
}

# Предикат возвращает только boolean. Значение поля не передаётся в Python,
# не сохраняется и не используется для отдельного запроса или callback.
_CAPTCHA_READY = """({required}) => {
    const fields = document.querySelectorAll(
        'input[name="cf-turnstile-response"],textarea[name="cf-turnstile-response"]'
    );
    const widget = document.querySelector(
        '.cf-turnstile,iframe[src^="https://challenges.cloudflare.com/"]'
    );
    if (!required && !fields.length && !widget) return true;
    return Array.from(fields).some(field =>
        typeof field.value === 'string' && field.value.trim().length > 0
    );
}"""


class _Session(Protocol):
    context: Any
    page: Any
    ref: str
    auth_token: str | None
    data: dict[str, Any]

    async def checkpoint(self) -> None: ...


def _origin(url: str) -> tuple[str, str, int]:
    """Вернуть origin после проверки URL без неявной нормализации путей."""
    if not isinstance(url, str) or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ApiError('Недопустимый URL браузерного API.')
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in ('http', 'https') or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.fragment or '\\' in url
        ):
            raise ValueError
        return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)
    except ValueError:
        raise ApiError('Недопустимый URL браузерного API.') from None


def _configured_base(url: str, *, inference: bool) -> str:
    scheme, host, port = _origin(url)
    parts = urlsplit(url)
    try:
        loopback = host == 'localhost' or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == 'localhost'
    official = 'api.xingchiapi.com' if inference else 'xingchiapi.com'
    expected_path = '/v1' if inference else ''
    if (
        parts.query or parts.path.rstrip('/') != expected_path
        or not (loopback or (scheme == 'https' and host == official and port == 443))
    ):
        raise ApiError('Разрешены официальный HTTPS API или явно заданный loopback fixture.')
    return url.rstrip('/')


def _safe_code(payload: Any) -> int | str | None:
    if isinstance(payload, dict):
        for name in ('code', 'reason'):
            value = payload.get(name)
            if type(value) is int and value != 0:
                return value
            if isinstance(value, str) and _ERROR_CODE.fullmatch(value):
                return value
    return None


async def _dispose_response(response: Any) -> None:
    """Освободить APIResponse; page Response освобождается контекстом браузера."""
    dispose = getattr(response, 'dispose', None)
    if dispose is not None:
        await dispose()


async def _read_response(response: Any, *, mutating: bool, raw: bool = False) -> Any:
    """Прочитать обычный ответ UI/API, сохранив безопасные метаданные ошибок."""
    status = response.status
    headers = response.headers
    retry_after = _validated_retry_after(next(
        (value for key, value in headers.items() if key.lower() == 'retry-after'), None,
    ))
    try:
        payload = await response.body()
    except Exception:
        raise ApiError(
            'Ответ браузерного запроса потерян.', status=status,
            uncertain=mutating and (200 <= status < 300 or status >= 500 or 300 <= status < 400),
            retry_after=retry_after,
        ) from None
    valid_size = len(payload) <= _MAX_RESPONSE
    try:
        parsed = json.loads(payload) if valid_size else None
    except (ValueError, UnicodeError):
        parsed = None
    if not 200 <= status < 300:
        if isinstance(parsed, dict) and parsed.get('code') == 'USER_NOT_ACTIVE':
            raise AccountDisabled()
        raise ApiError(
            f'API вернул HTTP {status}.', status=status, code=_safe_code(parsed),
            uncertain=mutating and (status >= 500 or 300 <= status < 400),
            retry_after=retry_after,
        )
    if not valid_size:
        raise ApiError('Ответ API превышает допустимый размер.', uncertain=mutating)
    if not isinstance(parsed, dict):
        raise ApiError('API вернул некорректный JSON object.', uncertain=mutating)
    if raw:
        return parsed
    if 'code' not in parsed or 'data' not in parsed:
        raise ApiError('Неизвестная структура ответа API.', uncertain=mutating)
    code = parsed['code']
    if type(code) is int:
        if code != 0:
            raise ApiError('API отклонил операцию.', code=code, retry_after=retry_after)
    elif isinstance(code, str) and _CODE_TOKEN.fullmatch(code):
        if code == 'USER_NOT_ACTIVE':
            raise AccountDisabled()
        raise ApiError('API отклонил операцию.', code=code, retry_after=retry_after)
    else:
        raise ApiError('Неизвестная структура ответа API.', uncertain=mutating)
    return parsed['data']


class BrowserTransport:
    """Транспорт Service без внешнего HTTP-клиента и без повторов запросов."""

    def __init__(self, service: BrowserService) -> None:
        self._service = service

    def request(
        self, method: str, url: str, *, body: dict | None = None,
        token: str | None = None, raw: bool = False,
    ) -> Any:
        service = self._service
        if not isinstance(method, str):
            raise ApiError('Недопустимый метод браузерного API.')
        method = method.upper()
        target_origin = _origin(url)
        parts = urlsplit(url)
        inference = (
            target_origin == _origin(service.INFERENCE)
            and parts.path == urlsplit(service.INFERENCE).path + '/models'
            and method == 'GET' and body is None and raw is True
        )
        management_prefix = urlsplit(service.MANAGEMENT).path
        path = parts.path[len(management_prefix):] if parts.path.startswith(management_prefix + '/') else ''
        management = (
            target_origin == _origin(service.MANAGEMENT)
            and method in _MANAGEMENT_METHODS.get(path, ()) and not raw
        )
        if not inference and not management:
            raise ApiError('Запрос вне разрешённых browser API endpoints.')
        encoded = None
        if body is not None:
            try:
                encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
            except (TypeError, ValueError, UnicodeError):
                raise ApiError('Недопустимое тело браузерного запроса.') from None
        mutating = method not in ('GET', 'HEAD', 'OPTIONS')

        async def operation(session: _Session) -> Any:
            headers = {'Accept': 'application/json'}
            if inference:
                if token == session.ref or not Service._full_key(token):
                    raise ApiError('Для каталога моделей нужен полный API-ключ.')
                headers['Authorization'] = 'Bearer ' + token
            elif path != '/settings/public':
                if (
                    not isinstance(token, str) or token != session.ref
                    or not session.auth_token
                ):
                    raise ApiError('Ссылка не принадлежит авторизованной браузерной сессии.')
                headers['Authorization'] = 'Bearer ' + session.auth_token
                headers['X-User-UI-Request'] = '1'
            elif token is not None:
                raise ApiError('Публичные настройки не принимают токен сессии.')
            options: dict[str, Any] = {
                'method': method, 'headers': headers, 'max_redirects': 0,
                'fail_on_status_code': False, 'timeout': _REQUEST_TIMEOUT * 1000,
            }
            if encoded is not None:
                headers['Content-Type'] = 'application/json'
                options['data'] = encoded
            await session.checkpoint()
            try:
                response = await session.context.request.fetch(url, **options)
            except Exception:
                raise ApiError('Браузерный запрос не получил ответа.', uncertain=mutating) from None
            try:
                if _origin(response.url) != target_origin:
                    raise ApiError('Перенаправление браузерного API отклонено.', uncertain=mutating)
                result = await _read_response(response, mutating=mutating, raw=raw)
            except BaseException:
                try:
                    await _dispose_response(response)
                except Exception:
                    # Ошибка освобождения не должна скрывать исходный HTTP status/control.
                    pass
                raise
            try:
                await _dispose_response(response)
            except Exception:
                raise ApiError('Не удалось завершить браузерный запрос.', uncertain=mutating) from None
            if path == '/settings/public' and isinstance(result, dict):
                required = result.get('turnstile_enabled')
                if type(required) is bool:
                    session.data[_SETTINGS_KEY] = required
            return result

        return service._call(operation, mutating=mutating, timeout=_REQUEST_TIMEOUT + 5)


class BrowserService(Service):
    """Service, привязанный к одному лениво открытому BrowserLease.

    Args:
        runtime: Общий BrowserRuntime; сервис освобождает только свой lease.
        stop_event: Сигнал остановки, передаваемый в open_account.
        before_submit: Контроль лимитов, вызываемый checkpoint runtime.
        account_id: Идентификатор аккаунта для runtime.
        base_url: Origin сайта; дополнительно разрешён явно заданный loopback.
        inference_url: База /v1 каталога моделей на официальном API или loopback.
        challenge_timeout: Максимальное ожидание штатной готовности CAPTCHA.
    """

    handles_browser_interaction = True

    def __init__(
        self, runtime: BrowserRuntime, *, stop_event: Any = None,
        before_submit: Callable[[], Any] | None = None, account_id: str | int | None = None,
        base_url: str = 'https://xingchiapi.com',
        inference_url: str = 'https://api.xingchiapi.com/v1',
        challenge_timeout: float = 120,
    ) -> None:
        if (
            type(challenge_timeout) not in (int, float)
            or not math.isfinite(challenge_timeout) or challenge_timeout <= 0
        ):
            raise ValueError('Тайм-аут CAPTCHA должен быть конечным положительным числом.')
        self._base_url = _configured_base(base_url, inference=False)
        self.MANAGEMENT = self._base_url + '/api/v1'
        self.INFERENCE = _configured_base(inference_url, inference=True)
        self._runtime = runtime
        self._stop_event = stop_event
        self._before_submit = before_submit
        self._account_id = account_id
        self._challenge_timeout = float(challenge_timeout)
        self._turnstile_enabled: bool | None = None
        self._lease: Any = None
        self._lease_manager: Any = None
        self._closed = False
        self._lock = threading.RLock()
        super().__init__(http=BrowserTransport(self))

    def __enter__(self) -> BrowserService:
        with self._lock:
            if self._closed:
                raise BrowserUnavailable('Браузерный сервис уже закрыт.')
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise

    def close(self) -> None:
        """Освободить свой lease ровно один раз, не закрывая общий runtime."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            manager = self._lease_manager
            self._lease = self._lease_manager = None
            if manager is not None:
                try:
                    manager.__exit__(None, None, None)
                except ApiError:
                    raise
                except Exception:
                    raise BrowserUnavailable('Не удалось закрыть браузерную сессию.') from None

    def _call(
        self, operation: Callable[[_Session], Awaitable[_T]], *, mutating: bool,
        timeout: float,
    ) -> _T:
        with self._lock:
            if self._closed:
                raise BrowserUnavailable('Браузерный сервис уже закрыт.')
            if self._lease is None:
                try:
                    manager = self._runtime.open_account(
                        stop_event=self._stop_event, before_submit=self._before_submit,
                        account_id=self._account_id,
                    )
                    lease = manager.__enter__()
                except ApiError:
                    raise
                except Exception:
                    raise BrowserUnavailable('Не удалось открыть браузерную сессию.') from None
                self._lease_manager, self._lease = manager, lease
            try:
                return self._lease.call(operation, mutating=mutating, timeout=timeout)
            except ApiError:
                raise
            except Exception:
                raise ApiError('Браузерная операция не получила подтверждения.', uncertain=mutating) from None

    @staticmethod
    def _reject_captcha(captcha_token: str | None) -> None:
        if captcha_token is not None:
            raise BrowserInteractionRequired(
                'CAPTCHA подтверждается в открытом браузере; передача токена не поддерживается.',
            )

    @staticmethod
    def _credentials(email: str, password: str) -> None:
        if not isinstance(email, str) or not email.strip() or not isinstance(password, str) or not password:
            raise ApiError('Для авторизации нужны email и пароль.')

    def register(
        self, email: str, password: str, captcha_token: str | None = None,
        verify_code: str | None = None,
    ) -> str:
        """Зарегистрироваться обычной формой; вернуть только session.ref."""
        self._reject_captcha(captcha_token)
        self._credentials(email, password)
        if verify_code is not None and (
            not isinstance(verify_code, str) or not re.fullmatch(r'[0-9]{6}', verify_code)
        ):
            raise ApiError('Код подтверждения email должен состоять из шести цифр.')
        return self._submit_form('register', email, password=password, verify_code=verify_code)

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        """Войти обычной формой; JWT не покидает owner thread."""
        self._reject_captcha(captcha_token)
        self._credentials(email, password)
        return self._submit_form('login', email, password=password)

    def check_email(
        self, email: str, captcha_token: str | None = None, *,
        provider: str | None = None, pending_token: str | None = None,
    ) -> None:
        """Нажать отправку email-кода в форме регистрации без повтора submit."""
        self._reject_captcha(captcha_token)
        if not isinstance(email, str) or not email.strip():
            raise ApiError('Для проверки адреса нужен email.')
        if provider is not None or pending_token is not None:
            raise BrowserInteractionRequired('Для OAuth требуется взаимодействие в браузере.')
        self._submit_form('send-verify-code', email)

    @staticmethod
    async def _control(page: Any, *, placeholders: tuple[str, ...] = (),
                       labels: tuple[str, ...] = (), buttons: tuple[str, ...] = ()) -> Any:
        deadline = time.monotonic() + _CONTROL_TIMEOUT
        while True:
            for kind, names in (('placeholder', placeholders), ('label', labels), ('button', buttons)):
                for name in names:
                    if kind == 'placeholder':
                        locator = page.get_by_placeholder(name, exact=True)
                    elif kind == 'label':
                        locator = page.get_by_label(name, exact=True)
                    else:
                        locator = page.get_by_role('button', name=name, exact=True)
                    count = await locator.count()
                    if count > 1:
                        raise BrowserInteractionRequired('Форма браузера содержит неоднозначные элементы.')
                    if count == 1 and await locator.is_visible():
                        return locator
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserInteractionRequired('Не найдены ожидаемые элементы формы браузера.')
            await asyncio.sleep(min(_CONTROL_INTERVAL, remaining))

    async def _fill(self, page: Any, value: str, *, placeholders: tuple[str, ...],
                    labels: tuple[str, ...]) -> None:
        locator = await self._control(page, placeholders=placeholders, labels=labels)
        await locator.fill(value, timeout=_REQUEST_TIMEOUT * 1000)

    async def _wait_ready(self, session: _Session) -> None:
        required = session.data.get(_SETTINGS_KEY)
        if type(required) is not bool:
            raise BrowserInteractionRequired('Неизвестны настройки проверки CAPTCHA.')
        try:
            handle = await session.page.wait_for_function(
                _CAPTCHA_READY, arg={'required': required},
                timeout=self._challenge_timeout * 1000,
            )
            await handle.dispose()
        except ApiError:
            raise
        except Exception:
            raise BrowserInteractionRequired(
                'Штатное подтверждение CAPTCHA не готово; продолжите в видимом браузере.',
            ) from None

    async def _settle_auth_navigation(self, page: Any, form_url: str) -> None:
        """Дождаться клиентской навигации после подтверждённого auth-ответа.

        Тайм-аут ожидания подавляется: результат уже подтверждён ответом сервера.
        Любая другая ошибка означает потерю browser session и транслируется в
        fail-closed BrowserUnavailable(uncertain=True), чтобы не вернуть успех
        при уже мёртвом context и не опубликовать токен.
        """
        form_path = urlsplit(form_url).path

        def moved(url: Any) -> bool:
            try:
                return urlsplit(str(url)).path != form_path
            except (TypeError, ValueError):
                return False

        try:
            await page.wait_for_url(moved, timeout=_SETTLE_TIMEOUT * 1000)
        except Exception as exc:
            if isinstance(exc, TimeoutError) or type(exc).__name__ == 'TimeoutError':
                # Ответ auth уже подтверждён; ожидание клиентской навигации не меняет исход.
                return
            raise BrowserUnavailable(
                'Браузерная сессия потеряна после подтверждённой авторизации.',
                uncertain=True,
            ) from None

    def public_settings(self) -> dict:
        data = super().public_settings()
        self._turnstile_enabled = data['turnstile_enabled']
        return data

    def _submit_form(
        self, action: str, email: str, *, password: str | None = None,
        verify_code: str | None = None,
    ) -> Any:
        if self._turnstile_enabled is None:
            self.public_settings()

        async def operation(session: _Session) -> Any:
            submitted = False
            if action != 'send-verify-code':
                session.auth_token = None
            try:
                page = session.page
                form_url = self._base_url + ('/login' if action == 'login' else '/register')
                if page.url != form_url:
                    await page.goto(form_url, wait_until='domcontentloaded', timeout=_REQUEST_TIMEOUT * 1000)
                if _origin(page.url) != _origin(form_url) or urlsplit(page.url).path != urlsplit(form_url).path:
                    raise BrowserInteractionRequired('Страница формы перенаправлена; требуется проверка в браузере.')
                await self._fill(page, email, placeholders=('Enter your email',), labels=('Email',))
                if password is not None:
                    await self._fill(
                        page, password,
                        placeholders=('Enter your password', 'Password') if action == 'login' else ('Create a strong password',),
                        labels=('Password',),
                    )
                    if action == 'register':
                        await self._fill(
                            page, password, placeholders=('Confirm your new password',),
                            labels=('Confirm Password',),
                        )
                if verify_code is not None:
                    await self._fill(
                        page, verify_code, placeholders=('Enter verification code', 'Enter 6-digit code'),
                        labels=('Verification Code', 'Email Verification Code'),
                    )
                buttons = {
                    'login': ('Sign In', 'Login', 'Log in'),
                    'register': ('Create Account',),
                    'send-verify-code': ('Send Code', 'Send verification code'),
                }
                button = await self._control(page, buttons=buttons[action])
                await self._wait_ready(session)
                if _origin(page.url) != _origin(form_url) or urlsplit(page.url).path != urlsplit(form_url).path:
                    raise BrowserInteractionRequired('Страница формы изменилась до отправки.')
                endpoint = self.MANAGEMENT + '/auth/' + action
                async with page.expect_response(
                    lambda response: response.url == endpoint and response.request.method == 'POST',
                    timeout=_REQUEST_TIMEOUT * 1000,
                ) as pending:
                    await session.checkpoint()
                    submitted = True
                    await button.click(timeout=_REQUEST_TIMEOUT * 1000)
                response = await pending.value
                try:
                    data = await _read_response(response, mutating=True)
                except BaseException:
                    try:
                        await _dispose_response(response)
                    except Exception:
                        pass
                    raise
                try:
                    await _dispose_response(response)
                except Exception:
                    raise ApiError(
                        'Не удалось завершить браузерную отправку.', uncertain=True,
                    ) from None
                if action == 'send-verify-code':
                    return None
                if isinstance(data, dict) and data.get('requires_2fa') is True:
                    raise BrowserInteractionRequired('Вход требует подтверждения 2FA в браузере.')
                token = data.get('access_token') if isinstance(data, dict) else None
                if (
                    not isinstance(token, str) or not token or not token.isascii()
                    or any(ord(char) < 33 or ord(char) > 126 for char in token)
                ):
                    raise ApiError('Сервер не вернул корректный токен авторизации.', uncertain=True)
                await self._settle_auth_navigation(page, form_url)
                session.auth_token = token
                return session.ref
            except ApiError:
                raise
            except Exception:
                if submitted:
                    raise ApiError('Результат отправки формы требует проверки состояния.', uncertain=True) from None
                raise BrowserInteractionRequired('Форма требует взаимодействия в видимом браузере.') from None

        return self._call(
            operation, mutating=True,
            timeout=self._challenge_timeout + 3 * _REQUEST_TIMEOUT + 10,
        )
