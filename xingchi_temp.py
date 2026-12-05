"""Временные почты (TinyHost и Mail.tm): адрес, ожидание кода, очистка."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from xingchi_tor import proxy_opener, require_proxy


class TempMailError(Exception):
    """Ошибка временной почты без включения содержимого писем."""


class TempMailTimeout(TempMailError):
    """Исчерпан deadline ожидания кода в сохранённом почтовом ящике."""


class TempMailCancelled(TempMailError):
    """Ожидание кода остановлено вызывающим исполнителем."""


class TempMailRateLimited(TempMailError):
    """Провайдер ограничил частоту; создание ящика можно безопасно повторить."""

    def __init__(self, message: str, *, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


MAILBOX_CREATE_INTERVAL = 1.5
MAILBOX_CREATE_RETRIES = 2
MAILBOX_RETRY_BASE_DELAY = 0.5
MAILBOX_RETRY_MAX_DELAY = 4.0

_T = TypeVar("_T")


def _monotonic() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


class _MailboxThrottle:
    """Один provider-level lock и интервал между созданиями ящиков."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.lock = threading.Lock()
        self.last: float | None = None

    def run(self, action: Callable[[], _T]) -> _T:
        with self.lock:
            if self.last is not None:
                delay = self.interval - (_monotonic() - self.last)
                if delay > 0:
                    _sleep(delay)
            try:
                return action()
            finally:
                self.last = _monotonic()


_MAILBOX_THROTTLES: dict[str, _MailboxThrottle] = {}
_MAILBOX_THROTTLES_GUARD = threading.Lock()


def _mailbox_throttle(name: str) -> _MailboxThrottle:
    with _MAILBOX_THROTTLES_GUARD:
        throttle = _MAILBOX_THROTTLES.get(name)
        if throttle is None:
            throttle = _MAILBOX_THROTTLES[name] = _MailboxThrottle(MAILBOX_CREATE_INTERVAL)
        return throttle


def _retry_rate_limit(action: Callable[[], _T], *, name: str) -> _T:
    """Повторить только явный rate-limit, максимум два раза с backoff."""
    for attempt in range(MAILBOX_CREATE_RETRIES + 1):
        try:
            return action()
        except TempMailRateLimited:
            if attempt >= MAILBOX_CREATE_RETRIES:
                break
            _sleep(min(MAILBOX_RETRY_MAX_DELAY, MAILBOX_RETRY_BASE_DELAY * (2 ** attempt)))
    raise TempMailRateLimited(
        f"Провайдер {name} ограничил создание ящиков; повторите позже."
    ) from None


_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{1,30}[a-z0-9])$")
_DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{1,60}[a-z0-9])$")
# Ссылки и mailto-адреса вырезаются, чтобы числа из них не принимались за код.
_URL_LIKE = re.compile(r"(?:https?://|mailto:)\S+", re.I)
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def extract_code(text: str) -> str | None:
    """Найти шестизначный код подтверждения вне URL и адресов."""
    match = _CODE.search(_URL_LIKE.sub(" ", text))
    return match.group(1) if match else None


class Mailbox(Protocol):
    def provider(self) -> str: ...
    def new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]: ...
    def snapshot(self, box: dict[str, str]) -> set[str]: ...
    def wait_code(
        self, box: dict[str, str], *, timeout: float = 180.0,
        interval: float = 4.0, baseline: set[str] | None = None,
        stop_event: threading.Event | None = None,
    ) -> str: ...
    def purge(self, box: dict[str, str]) -> None: ...


class TinyHost:
    """Публичный API TinyHost: домены и чтение ящика без пароля."""

    BASE = "https://tinyhost.shop/api"
    LIMIT = 1024 * 1024

    def __init__(self, *, timeout: float = 20.0) -> None:
        self.timeout = timeout

    def provider(self) -> str:
        return "tinyhost"

    def _get(self, path: str) -> object:
        return _read_json(self.BASE + path, "GET", self.timeout, self.LIMIT, "tinyhost.shop")

    def domains(self) -> list[str]:
        data = self._get("/random-domains/?page=1&limit=50")
        rows = data.get("domains") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise TempMailError("Неизвестная структура списка доменов TinyHost.")
        result = [
            row.strip().lower() for row in rows
            if isinstance(row, str) and _DOMAIN.fullmatch(row.strip().lower())
        ]
        if not result:
            raise TempMailError("TinyHost не вернул ни одного домена.")
        return result

    def new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]:
        def create() -> dict[str, str]:
            return _retry_rate_limit(lambda: self._new_mailbox(domains), name="tinyhost")
        return _mailbox_throttle("tinyhost").run(create)

    def _new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]:
        pool = domains if domains is not None else self.domains()
        if not pool or any(
            not isinstance(d, str) or not _DOMAIN.fullmatch(d.lower()) for d in pool
        ):
            raise TempMailError("Некорректный пул доменов TinyHost.")
        label = "xc" + secrets.token_hex(6)
        domain = pool[0].lower()
        return {
            "provider": "tinyhost", "local": label, "domain": domain,
            "address": f"{label}@{domain}",
        }

    def _path(self, box: dict[str, str]) -> str:
        label, domain = box.get("local", ""), box.get("domain", "")
        if not _LABEL.fullmatch(label) or not _DOMAIN.fullmatch(domain):
            raise TempMailError("Некорректный адрес ящика TinyHost.")
        return f"/email/{urllib.parse.quote(domain)}/{urllib.parse.quote(label)}/"

    def inbox(self, box: dict[str, str]) -> list[dict]:
        data = self._get(self._path(box) + "?limit=50&include_total=false")
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("emails", data.get("items", data.get("results")))
        else:
            rows = None
        if not isinstance(rows, list):
            raise TempMailError("Неизвестная структура списка писем TinyHost.")
        return [row for row in rows if isinstance(row, dict)]

    def message(self, box: dict[str, str], uid: object) -> str:
        if not isinstance(uid, (str, int)) or isinstance(uid, bool):
            raise TempMailError("Некорректный идентификатор письма TinyHost.")
        data = self._get(self._path(box) + urllib.parse.quote(str(uid)))
        if not isinstance(data, dict):
            raise TempMailError("Неизвестная структура письма TinyHost.")
        return json.dumps(data, ensure_ascii=False, default=str)

    def snapshot(self, box: dict[str, str]) -> set[str]:
        return {str(_uid(row)) for row in self.inbox(box) if _uid(row) is not None}

    def wait_code(
        self, box: dict[str, str], *, timeout: float = 180.0,
        interval: float = 4.0, baseline: set[str] | None = None,
        stop_event: threading.Event | None = None,
    ) -> str:
        return _wait_code(box, baseline, timeout, interval, self.inbox, self.message,
                          stop_event=stop_event)

    def purge(self, box: dict[str, str]) -> None:
        return None


class MailTM:
    """Mail.tm: ящик с паролем, живёт за счёт ежедневного входа."""

    BASE = "https://api.mail.tm"
    LIMIT = 1024 * 1024

    def __init__(self, *, timeout: float = 20.0) -> None:
        self.timeout = timeout

    def provider(self) -> str:
        return "mailtm"

    def _request(self, method: str, path: str, *, token: str | None = None,
                 body: dict | None = None) -> object:
        return _read_json(self.BASE + path, method, self.timeout, self.LIMIT,
                          "api.mail.tm", token=token, body=body)

    def domains(self) -> list[str]:
        data = self._request("GET", "/domains?page=1")
        if isinstance(data, dict):
            rows = data.get("hydra:member", data.get("member"))
        else:
            rows = data
        if not isinstance(rows, list):
            raise TempMailError("Неизвестная структура доменов Mail.tm.")
        result = [
            row["domain"].strip().lower() for row in rows
            if isinstance(row, dict) and isinstance(row.get("domain"), str)
            and row.get("isActive") is not False
            and _DOMAIN.fullmatch(row["domain"].strip().lower())
        ]
        if not result:
            raise TempMailError("Mail.tm не вернул активных доменов.")
        return result

    def _login(self, box: dict[str, str]) -> str:
        data = self._request("POST", "/token", body={
            "address": box.get("address"), "password": box.get("password"),
        })
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise TempMailError("Mail.tm не выдал токен доступа к ящику.")
        return token

    def new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]:
        return _mailbox_throttle("mailtm").run(lambda: self._new_mailbox(domains))

    def _new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]:
        def create() -> dict[str, str]:
            pool = domains if domains is not None else self.domains()
            if not pool:
                raise TempMailError("Нет доменов Mail.tm.")
            label = "xc" + secrets.token_hex(6)
            domain = pool[0].lower()
            address, password = f"{label}@{domain}", secrets.token_urlsafe(18)
            try:
                self._request("POST", "/accounts", body={"address": address, "password": password})
            except TempMailRateLimited:
                raise
            except TempMailError:
                raise TempMailError("Не удалось создать ящик Mail.tm.") from None
            return {
                "provider": "mailtm", "local": label, "domain": domain,
                "address": address, "password": password,
            }

        box = _retry_rate_limit(create, name="mailtm")
        self._login(box)
        return box

    def inbox(self, box: dict[str, str]) -> list[dict]:
        data = self._request("GET", "/messages?page=1", token=self._login(box))
        if isinstance(data, dict):
            rows = data.get("hydra:member", data.get("member"))
        else:
            rows = data
        if not isinstance(rows, list):
            raise TempMailError("Неизвестная структура списка писем Mail.tm.")
        return [row for row in rows if isinstance(row, dict)]

    def message(self, box: dict[str, str], uid: object) -> str:
        if not isinstance(uid, str) or not uid or any(c in uid for c in "/?#"):
            raise TempMailError("Некорректный идентификатор письма Mail.tm.")
        data = self._request("GET", "/messages/" + urllib.parse.quote(uid),
                             token=self._login(box))
        if not isinstance(data, dict):
            raise TempMailError("Неизвестная структура письма Mail.tm.")
        return json.dumps(data, ensure_ascii=False, default=str)

    def snapshot(self, box: dict[str, str]) -> set[str]:
        return {str(_uid(row)) for row in self.inbox(box) if _uid(row) is not None}

    def wait_code(
        self, box: dict[str, str], *, timeout: float = 180.0,
        interval: float = 4.0, baseline: set[str] | None = None,
        stop_event: threading.Event | None = None,
    ) -> str:
        return _wait_code(box, baseline, timeout, interval, self.inbox, self.message,
                          stop_event=stop_event)

    def purge(self, box: dict[str, str]) -> None:
        try:
            self._request("DELETE", "/accounts/me", token=self._login(box))
        except TempMailError:
            return None


def provider(name: str) -> Mailbox:
    if name == "tinyhost":
        return TinyHost()
    if name == "mailtm":
        return MailTM()
    raise TempMailError("Неизвестный провайдер временной почты.")


def _uid(row: dict) -> object:
    return row.get("id", row.get("uid"))


def _open(request_or_url: urllib.request.Request | str, timeout: float) -> Any:
    """Единая точка сетевых вызовов почтовых провайдеров через прокси."""
    proxy = require_proxy()
    return proxy_opener(proxy).open(request_or_url, timeout=timeout)


def _read_json(
    url: str, method: str, timeout: float, limit: int, host: str, *,
    token: str | None = None, body: dict | None = None,
) -> object:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != host:
        raise TempMailError("Запрос разрешён только к API временной почты.")
    headers = {"Accept": "application/json", "User-Agent": "xingchiapi-client/1.2"}
    data = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _open(request, timeout) as response:
            payload = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
        exc.close()
        if code == 429:
            raise TempMailRateLimited(
                "Почта ограничила частоту запросов (HTTP 429).", retry_after=retry_after,
            ) from None
        raise TempMailError(f"Почта вернула HTTP {code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TempMailError("Сетевая ошибка при обращении к временной почте.") from None
    if len(payload) > limit:
        raise TempMailError("Ответ временной почты превышает допустимый размер.")
    try:
        return json.loads(payload)
    except (ValueError, UnicodeError):
        raise TempMailError("Временная почта вернула некорректный JSON.") from None


def _wait_code(box, baseline, timeout, interval, inbox, read, *,
               stop_event: threading.Event | None = None) -> str:
    def check_stop() -> None:
        if stop_event is not None and stop_event.is_set():
            raise TempMailCancelled("Ожидание кода остановлено.")

    check_stop()
    seen = set(baseline or ())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        check_stop()
        for row in inbox(box):
            check_stop()
            uid = _uid(row)
            if uid is None or str(uid) in seen:
                continue
            seen.add(str(uid))
            code = extract_code(read(box, uid))
            check_stop()
            if code:
                return code
            for field in ("subject", "intro"):
                value = row.get(field)
                if isinstance(value, str) and (code := extract_code(value)):
                    return code
        check_stop()
        if stop_event is not None:
            stop_event.wait(min(interval, max(0.0, deadline - time.monotonic())))
        else:
            time.sleep(interval)
    check_stop()
    raise TempMailTimeout("Код подтверждения не пришёл за отведённое время.")
