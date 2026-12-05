"""HTTP/JSON с явными ошибками и без повторной отправки изменений."""

from __future__ import annotations

import http.client
import json
import math
import re
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from xingchi_tor import proxy_opener, require_proxy, resolve_proxy


class ApiError(Exception):
    def __init__(
        self, message: str, *, status: int | None = None,
        code: int | str | None = None, uncertain: bool = False,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.uncertain = uncertain
        self.retry_after = retry_after


class AccountDisabled(ApiError):
    """Сайт отключил аккаунт; повтор операции не поможет."""

    def __init__(self) -> None:
        super().__init__('Аккаунт отключён на сайте.', code='USER_NOT_ACTIVE', uncertain=False)


_TURNSTILE = 'Сайт требует Turnstile: нужен свежий токен в XINGCHI_TURNSTILE_TOKEN ' \
             '(страница captcha-slot.html из сессии или браузер).'
_CODE_TOKEN = re.compile(r'[A-Z][A-Z0-9_]{2,64}\Z')
_KNOWN_ERRORS = {
    'TURNSTILE_VERIFICATION_FAILED': _TURNSTILE,
    'EMAIL_VERIFY_CODE_REQUIRED': 'Нужен код подтверждения email; запустите регистрацию через временную почту.',
    'EMAIL_VERIFY_CODE_INVALID': 'Код подтверждения email неверный или истёк.',
    'EMAIL_BLOCKED': 'Адрес заблокирован на сайте.',
    'EMAIL_DOMAIN_REGISTRATION_LIMIT': 'Достигнут лимит регистраций на этот домен почты.',
}


def _error_hint_payload(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for field in ('reason', 'code', 'message'):
        value = payload.get(field)
        if isinstance(value, str) and value in _KNOWN_ERRORS:
            return _KNOWN_ERRORS[value]
    return None


def _error_hint(exc: urllib.error.HTTPError) -> str | None:
    """Короткая подсказка по коду ошибки из тела ответа."""
    try:
        raw = exc.read(4096)
    except Exception:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    return _error_hint_payload(payload)


_HTTP_WEEKDAY = r'(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)'
_HTTP_MONTH = r'(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)'
_HTTP_TIME = r'[0-9]{2}:[0-9]{2}:[0-9]{2}'
_HTTP_DATE = re.compile(
    rf'(?:{_HTTP_WEEKDAY}, [0-9]{{2}} {_HTTP_MONTH} [0-9]{{4}} {_HTTP_TIME} GMT'
    rf'|(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), '
    rf'[0-9]{{2}}-{_HTTP_MONTH}-[0-9]{{2}} {_HTTP_TIME} GMT'
    rf'|{_HTTP_WEEKDAY} {_HTTP_MONTH} (?: [1-9]|[0-9]{{2}}) {_HTTP_TIME} [0-9]{{4}})'
)


def _validated_retry_after(value: Any) -> str | None:
    """Пропустить только ограниченное delta-seconds или HTTP-date."""
    if not isinstance(value, str) or len(value) > 128 or not value.isascii():
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    value = value.strip(' ')
    if value.isdecimal() and len(value) <= 10:
        return value
    if not _HTTP_DATE.fullmatch(value):
        return None
    try:
        parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    return value


def _retry_after_delay(value: str | None) -> float:
    if value is None:
        return 0.0
    if value.isdecimal():
        return float(value)
    moment = parsedate_to_datetime(value).replace(tzinfo=timezone.utc)
    return max(0.0, moment.timestamp() - time.time())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JsonHttp:
    MAX_RESPONSE = 2 * 1024 * 1024
    ALLOWED_HOSTS = frozenset({'xingchiapi.com', 'api.xingchiapi.com'})

    def __init__(
        self, *, timeout: float = 25.0, opener: Any = None,
        max_retries: int = 1, retry_backoff: float = 0.25, retry_budget: float = 30.0,
        proxy: str | None = None,
    ) -> None:
        """Ограничить повторы чтений числом попыток и общим бюджетом секунд."""
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Тайм-аут должен быть конечным положительным числом.')
        if type(max_retries) is not int or not 0 <= max_retries <= 5:
            raise ValueError('Число повторов должно быть целым от 0 до 5.')
        if (
            type(retry_backoff) not in (int, float) or not math.isfinite(retry_backoff)
            or retry_backoff < 0
        ):
            raise ValueError('Задержка повтора должна быть конечным неотрицательным числом.')
        if (
            type(retry_budget) not in (int, float) or not math.isfinite(retry_budget)
            or retry_budget <= 0
        ):
            raise ValueError('Бюджет повторов должен быть конечным положительным числом.')
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.retry_budget = retry_budget
        if proxy is None:
            proxy = resolve_proxy()
        self.proxy = require_proxy(proxy)
        self.opener = (
            opener if opener is not None else proxy_opener(self.proxy, NoRedirect())
        )

    def request(
        self, method: str, url: str, *, body: dict | None = None,
        token: str | None = None, raw: bool = False,
    ) -> Any:
        try:
            parts = urllib.parse.urlsplit(url)
            allowed = (
                parts.scheme == 'https'
                and parts.hostname in self.ALLOWED_HOSTS
                and parts.port in (None, 443)
                and parts.username is None and parts.password is None
                and not parts.fragment
            )
        except ValueError:
            allowed = False
        if not allowed:
            raise ApiError('Запрос разрешён только к HTTPS API Xingchi.')
        method = method.upper()
        mutating = method not in ('GET', 'HEAD', 'OPTIONS')
        headers = {'Accept': 'application/json', 'User-Agent': 'xingchiapi-client/1.0'}
        if token:
            if any(c in token for c in '\r\n'):
                raise ApiError('Некорректный токен авторизации.')
            headers['Authorization'] = 'Bearer ' + token
            if parts.hostname == 'xingchiapi.com' and parts.path.startswith('/api/v1/'):
                headers['X-User-UI-Request'] = '1'
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        safe_read = method in ('GET', 'HEAD') and body is None
        retries = self.max_retries if safe_read else 0
        deadline = time.monotonic() + self.retry_budget
        attempt_timeout = min(self.timeout, self.retry_budget) if retries else self.timeout
        attempt = 0
        while True:
            retryable = False
            try:
                with self.opener.open(request, timeout=attempt_timeout) as response:
                    status = response.status
                    response_headers = getattr(response, 'headers', None)
                    retry = _validated_retry_after(
                        response_headers.get('Retry-After') if response_headers else None
                    )
                    payload = response.read(self.MAX_RESPONSE + 1)
                if 200 <= status < 300:
                    break
                error = ApiError(
                    f'API вернул HTTP {status}.', status=status,
                    uncertain=mutating, retry_after=retry,
                )
                retryable = status in (502, 503, 504)
            except urllib.error.HTTPError as exc:
                retry = _validated_retry_after(exc.headers.get('Retry-After') if exc.headers else None)
                status = exc.code
                if status in (401, 403):
                    payload = None
                    try:
                        try:
                            raw = exc.read(self.MAX_RESPONSE + 1)
                        except Exception:
                            raw = b''
                        if len(raw) <= self.MAX_RESPONSE:
                            try:
                                payload = json.loads(raw)
                            except (ValueError, UnicodeError):
                                payload = None
                    finally:
                        exc.close()
                    hint = _error_hint_payload(payload)
                    if isinstance(payload, dict) and payload.get('code') == 'USER_NOT_ACTIVE':
                        raise AccountDisabled()
                else:
                    hint = _error_hint(exc)
                    exc.close()
                message = f'API вернул HTTP {status}.'
                if hint:
                    message += ' ' + hint
                if status == 429:
                    message += ' Лимит запросов; автоматического повтора нет.'
                    if retry is not None:
                        message += f' Retry-After: {retry}.'
                elif status in (401, 403):
                    message += ' Доступ отклонён; проверьте учётные данные и права.'
                elif 300 <= status < 400:
                    message += ' Перенаправление не выполнено.'
                error = ApiError(
                    message, status=status,
                    uncertain=mutating and (status >= 500 or 300 <= status < 400),
                    retry_after=retry,
                )
                retryable = status in (502, 503, 504)
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
                error = ApiError('Сетевая ошибка или тайм-аут.', uncertain=mutating)
                retryable = True
            if not retryable or attempt >= retries:
                raise error from None
            delay = max(self.retry_backoff * (2 ** attempt), _retry_after_delay(error.retry_after))
            if delay >= deadline - time.monotonic():
                raise error from None
            if delay:
                time.sleep(delay)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise error from None
            attempt_timeout = min(self.timeout, remaining)
            attempt += 1
        if len(payload) > self.MAX_RESPONSE:
            raise ApiError('Ответ API превышает допустимый размер.', uncertain=mutating)
        try:
            parsed = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError('API вернул некорректный JSON.', uncertain=mutating) from None
        if not isinstance(parsed, dict):
            raise ApiError('Ожидался JSON object от API.', uncertain=mutating)
        if raw:
            return parsed
        if 'code' not in parsed or 'data' not in parsed:
            raise ApiError('Неизвестная структура ответа API.', uncertain=mutating)
        code = parsed['code']
        if type(code) is int:
            if code != 0:
                raise ApiError('API отклонил операцию.', code=code)
        elif isinstance(code, str) and _CODE_TOKEN.fullmatch(code):
            if code == 'USER_NOT_ACTIVE':
                raise AccountDisabled()
            raise ApiError('API отклонил операцию.', code=code)
        else:
            raise ApiError('Некорректный код ответа API.', uncertain=mutating)
        return parsed['data']


# Публичный алиас для кода, который обращается к транспорту как HttpClient.
HttpClient = JsonHttp
