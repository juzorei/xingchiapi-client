"""Локальный OpenAI-совместимый пул-релей поверх ключей одной группы.

Модуль читает снимок ключей из SQLite строго в режиме ``mode=ro``, поднимает
``ThreadingHTTPServer`` на loopback и пересылает ``/v1/*`` запросы в апстрим.
Слоты считаются на аккаунт: сайт блокирует аккаунт при более чем 10
параллельных потоках, поэтому несколько ключей одного аккаунта не умножают
лимит.

Все апстрим-запросы при заданном ``--proxy`` идут только через этот HTTP-прокси.
Ключи никогда не печатаются: в stdout и логи попадает только маска.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import dataclasses
import hmac
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    Request,
)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from xingchi_chat_bridge import (
    BridgeError,
    StreamTranslator,
    chat_to_responses,
    parse_sse_data,
    responses_to_chat,
)
from xingchi_history_merge import merge_messages, merge_responses
from xingchi_tor import proxy_opener, validate_proxy

DEFAULT_BASE_URL = "https://api.xingchiapi.com/v1"
DEFAULT_MODEL = "gpt-6.1-sol"
DEFAULT_ORIGINATOR = "codex_cli_rs"
DEFAULT_GROUP = "gpt"
DEFAULT_CHAT_BRIDGE = True
ALLOWED_UPSTREAM_HOST = "api.xingchiapi.com"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
DEFAULT_ECHO_URL = "https://api.ipify.org"
SSE_KEEPALIVE = 15.0
MAX_REQUEST_BODY = 128 * 1024 * 1024
MAX_KEY_LENGTH = 512
PROBE_TIMEOUT = 10.0
PROBE_ATTEMPTS = 2
ACTIVE_STATUSES = frozenset({"active", "enabled", "valid", "normal"})

# Заголовки, которые нельзя слепо копировать в новый запрос.
_HOP_BY_HOP = frozenset(
    {
        "host",
        "authorization",
        "content-length",
        "connection",
        "proxy-connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "expect",
    }
)


class PoolError(Exception):
    """Ошибка пула без содержимого ключей."""


class QueueTimeoutError(Exception):
    """Свободный слот не появился за отведённое время."""


class _BodyError(Exception):
    """Некорректное тело клиентского запроса."""


class _ClientGone(Exception):
    """Клиент разорвал соединение до отправки тела."""


class _UpstreamFailure(Exception):
    """Ошибка апстрима до отправки ответа клиенту; можно повторить."""

    def __init__(self, status: int, payload: bytes, content_type: str | None,
                 encoding: str | None, headers: dict[str, str]) -> None:
        super().__init__(f"upstream {status}")
        self.status = status
        self.payload = payload
        self.content_type = content_type
        self.encoding = encoding
        self.headers = headers

    @property
    def retryable(self) -> bool:
        return self.status in (401, 403, 429) or 500 <= self.status <= 599


class _NoRedirect(HTTPRedirectHandler):
    """Не следовать редиректам: статус и тело апстрима уходят клиенту как есть."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> None:
        return None


@dataclasses.dataclass(slots=True, frozen=True)
class AccountKeys:
    """Один аккаунт и выбранный для пула ключ."""

    email: str
    key_name: str
    key: str
    group_id: int | None
    group: str
    base_url: str
    quota: int | float | None = None
    used: int | float | None = None
    status: str | None = None


@dataclasses.dataclass(slots=True)
class Pool:
    """Снимок пула, прочитанный из SQLite."""

    accounts: list[AccountKeys]
    model_catalog: list[str] | None = None
    skipped: int = 0


@dataclasses.dataclass(slots=True)
class ProbeResult:
    """Результат живой проверки ключей перед стартом сервера."""

    pool: Pool
    probed: int
    skipped: int


def mask_key(value: object) -> str:
    """Показать только начало и конец ключа."""
    if not isinstance(value, str) or not value:
        return "-"
    if len(value) <= 12:
        return "MASKED"
    return f"{value[:6]}…{value[-4:]}"


def mask_email(value: object) -> str:
    """Скрыть локальную часть email, оставив домен."""
    if not isinstance(value, str) or not value:
        return "-"
    local, separator, domain = value.partition("@")
    if not separator:
        return "MASKED"
    shown = local[:2] if len(local) > 2 else local[:1]
    return f"{shown}***@{domain}"


def _number(value: object) -> int | float | None:
    """Вернуть конечное неотрицательное число или None."""
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def _full_key_text(value: object) -> bool:
    """Отличить полный ключ от маски и мусора."""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_KEY_LENGTH:
        return False
    if "…" in value or "***" in value or value.startswith("MASKED"):
        return False
    return all(char >= " " and char != "\x7f" for char in value)


def _valid_base_url(value: object) -> str | None:
    """Проверить URL апстрима; неверное значение заменяется значением по умолчанию."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.casefold() not in ("http", "https") or not parts.netloc:
        return None
    return text.rstrip("/") or text


def _valid_proxy(value: str) -> str:
    """Проверить loopback HTTP-прокси тем же валидатором, что и Tor-транспорт."""
    try:
        return validate_proxy(value)
    except ValueError as exc:
        raise PoolError(str(exc)) from None


def _group_fields(item: dict[str, Any]) -> tuple[int | None, str | None]:
    """Достать id и имя группы из элемента списка ключей.

    ``group`` встречается и объектом ``{id,name}``, и простой строкой имени.
    """
    group = item.get("group")
    if isinstance(group, dict):
        group_id = group.get("id")
        group_name = group.get("name")
    else:
        group_id = None
        group_name = group if isinstance(group, str) else None
    if group_id is None:
        group_id = item.get("group_id")
    if group_name is None:
        group_name = item.get("group_name")
    if type(group_id) is not int or group_id <= 0:
        group_id = None
    if not isinstance(group_name, str) or not group_name.strip():
        group_name = None
    return group_id, group_name


def _group_matches(group: str, group_id: int | None, group_name: str | None) -> bool:
    """Сопоставить группу по id (если задано число) или по вхождению имени."""
    spec = group.strip().casefold()
    if spec.isdigit():
        return group_id == int(spec)
    return group_name is not None and spec in group_name.casefold()


def _is_active(status: object) -> bool:
    """Неизвестный статус считаем активным, явно выключенный — нет."""
    if status is None:
        return True
    if not isinstance(status, str):
        return False
    return status.strip().casefold() in ACTIVE_STATUSES


@dataclasses.dataclass(slots=True)
class _Candidate:
    """Внутренний кандидат до выбора одного ключа на аккаунт."""

    key: str
    name: str
    group_id: int | None
    group: str
    status: str | None
    quota: int | float | None
    used: int | float | None


def _key_candidates(data: object) -> list[_Candidate]:
    """Преобразовать список записей ключей в кандидатов с полным ключом."""
    if not isinstance(data, list):
        return []
    candidates: list[_Candidate] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not _full_key_text(key) or key in seen:
            continue
        seen.add(key)
        group_id, group_name = _group_fields(item)
        name = item.get("name")
        status = item.get("status")
        candidates.append(
            _Candidate(
                key=key,
                name=name.strip() if isinstance(name, str) else "",
                group_id=group_id,
                group=group_name or "",
                status=status if isinstance(status, str) else None,
                quota=_number(item.get("quota")),
                used=_number(item.get("quota_used")),
            )
        )
    return candidates


def _report_candidates(state: dict[str, Any]) -> list[_Candidate]:
    """Собрать полные ключи из снимка reports.keys.data."""
    reports = state.get("reports")
    slot = reports.get("keys") if isinstance(reports, dict) else None
    data = slot.get("data") if isinstance(slot, dict) else None
    return _key_candidates(data)


def _api_keys_candidates(state: dict[str, Any]) -> list[_Candidate]:
    """Собрать полные ключи из api_keys — источника свежих аккаунтов."""
    return _key_candidates(state.get("api_keys"))


def _fill_group_ids(candidates: list[_Candidate]) -> None:
    """Подставить id группы, если запись знает только имя группы."""
    known: dict[str, set[int]] = {}
    for item in candidates:
        if item.group and item.group_id is not None:
            known.setdefault(item.group.casefold(), set()).add(item.group_id)
    for item in candidates:
        if item.group_id is None and item.group:
            ids = known.get(item.group.casefold(), set())
            if len(ids) == 1:
                item.group_id = next(iter(ids))


def _merge_candidates(primary: list[_Candidate],
                      secondary: list[_Candidate]) -> list[_Candidate]:
    """Дедуп по (group_id, name); записи primary (api_keys) важнее reports."""
    merged: dict[tuple[int | None, str], _Candidate] = {}
    for item in [*primary, *secondary]:
        merged.setdefault((item.group_id, item.name), item)
    return list(merged.values())


def _primary_candidate(state: dict[str, Any]) -> _Candidate | None:
    """Запасной вариант, когда снимка ключей нет, но primary-ключ полный."""
    key = state.get("api_key")
    group_name = state.get("api_group")
    if not _full_key_text(key) or not isinstance(group_name, str):
        return None
    name = state.get("api_key_name")
    return _Candidate(
        key=key,
        name=name.strip() if isinstance(name, str) else "",
        group_id=None,
        group=group_name,
        status=None,
        quota=None,
        used=None,
    )


def _choose(candidates: list[_Candidate], group: str) -> _Candidate | None:
    """Выбрать первый активный ключ группы детерминированно по имени."""
    matched = [item for item in candidates
               if _group_matches(group, item.group_id, item.group or None)]
    if not matched:
        return None
    active = [item for item in matched if _is_active(item.status)]
    if not active:
        return None
    active.sort(key=lambda item: (item.name.casefold(), item.name, item.key))
    return active[0]


def _read_rows(path: Path) -> list[tuple[str, str]]:
    """Прочитать таблицу accounts через SQLite только для чтения."""
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        raise PoolError("Не удалось открыть SQLite-базу только для чтения.") from None
    try:
        rows = connection.execute(
            "SELECT email, state_json FROM accounts "
            "ORDER BY email COLLATE NOCASE, email"
        ).fetchall()
    except sqlite3.Error:
        raise PoolError("В базе нет доступной таблицы accounts.") from None
    finally:
        connection.close()
    return [(str(row[0]), str(row[1])) for row in rows]


def load_pool(db_path: str | Path, *, group: str = DEFAULT_GROUP) -> Pool:
    """Прочитать пул из SQLite, не изменяя базу и не печатая ключи.

    Источники ключей: ``api_keys`` (свежие аккаунты), ``reports.keys.data``
    (снимок панели) и ``api_key``/``api_group`` как запасной primary-вариант.
    Записи ``api_keys`` и ``reports`` дедуплицируются по (group_id, name),
    приоритет у ``api_keys``; primary используется, только если полных ключей
    выбранной группы в списках нет.

    Args:
        db_path: путь к SQLite с таблицей accounts(email, state_json).
        group: имя группы (вхождение без учёта регистра) или её числовой id.

    Returns:
        Pool с одним ключом на аккаунт, отсортированный по email.

    Raises:
        PoolError: база недоступна, повреждена или группа задана неверно.
    """
    if not isinstance(group, str) or not group.strip():
        raise PoolError("Группа должна быть непустой строкой.")
    path = Path(db_path)
    if not path.is_file():
        raise PoolError("Файл базы не найден.")
    rows = _read_rows(path)
    accounts: list[AccountKeys] = []
    models: set[str] = set()
    valid_emails: set[str] = set()
    resolved: set[str] = set()
    invalid_rows = 0
    for raw_email, raw_state in rows:
        email = raw_email.strip()
        identity = email.casefold()
        if not email or "@" not in email:
            invalid_rows += 1
            continue
        valid_emails.add(identity)
        if identity in resolved:
            continue
        try:
            state = json.loads(raw_state)
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(state, dict):
            continue
        api_candidates = _api_keys_candidates(state)
        report_candidates = _report_candidates(state)
        _fill_group_ids([*api_candidates, *report_candidates])
        candidates = _merge_candidates(api_candidates, report_candidates)
        chosen = _choose(candidates, group)
        if chosen is None:
            primary = _primary_candidate(state)
            chosen = _choose([primary] if primary is not None else [], group)
        if chosen is None:
            continue
        base_url = _valid_base_url(state.get("api_base_url")) or DEFAULT_BASE_URL
        raw_models = state.get("models")
        if isinstance(raw_models, list):
            models.update(item.strip() for item in raw_models
                          if isinstance(item, str) and item.strip())
        accounts.append(
            AccountKeys(
                email=identity,
                key_name=chosen.name,
                key=chosen.key,
                group_id=chosen.group_id,
                group=chosen.group,
                base_url=base_url,
                quota=chosen.quota,
                used=chosen.used,
                status=chosen.status,
            )
        )
        resolved.add(identity)
    accounts.sort(key=lambda item: item.email.casefold())
    return Pool(
        accounts=accounts,
        model_catalog=sorted(models) if models else None,
        skipped=len(valid_emails - resolved) + invalid_rows,
    )


class Scheduler:
    """Лимит слотов на аккаунт и выбор least-in-flight с round-robin."""

    def __init__(self, accounts: list[AccountKeys], per_account: int) -> None:
        if per_account < 1:
            raise ValueError("per_account должно быть положительным.")
        self._accounts = list(accounts)
        self._per_account = per_account
        self._counts = [0] * len(self._accounts)
        self._semaphores = [threading.BoundedSemaphore(per_account)
                            for _ in self._accounts]
        self._condition = threading.Condition()
        self._cursor = 0
        self._in_flight = 0
        self._disabled: set[int] = set()
        self._cooldowns: dict[int, float] = {}

    @property
    def per_account(self) -> int:
        return self._per_account

    @property
    def in_flight(self) -> int:
        """Общее число занятых слотов."""
        with self._condition:
            return self._in_flight

    def snapshot(self) -> list[int]:
        """Копия счётчиков по аккаунтам (для диагностики и тестов)."""
        with self._condition:
            return list(self._counts)

    def disable(self, index: int) -> None:
        """Исключить аккаунт из ротации (например, USER_INACTIVE)."""
        with self._condition:
            self._disabled.add(index)
            self._condition.notify_all()

    def cooldown(self, index: int, seconds: float = 30.0) -> None:
        """Временно исключить аккаунт после 429."""
        with self._condition:
            self._cooldowns[index] = time.monotonic() + max(0.0, seconds)
            self._condition.notify_all()

    def has_eligible(self, exclude: set[int] | None = None) -> bool:
        """Есть ли аккаунт, который вообще можно попробовать (без cooldown)."""
        excluded = set(exclude or ())
        with self._condition:
            return any(
                index not in self._disabled and index not in excluded
                for index in range(len(self._accounts))
            )

    def acquire(self, timeout: float, exclude: set[int] | None = None) -> int:
        """Занять слот; ждать до timeout секунд, затем QueueTimeoutError."""
        if timeout < 0:
            timeout = 0.0
        deadline = time.monotonic() + timeout
        excluded = set(exclude or ())
        with self._condition:
            while True:
                now = time.monotonic()
                available = [
                    index for index, count in enumerate(self._counts)
                    if count < self._per_account
                    and index not in self._disabled
                    and index not in excluded
                    and self._cooldowns.get(index, 0.0) <= now
                ]
                if available:
                    minimum = min(self._counts[index] for index in available)
                    choices = [index for index in available
                               if self._counts[index] == minimum]
                    start = self._cursor
                    chosen = min(choices, key=lambda index: (index - start) % len(self._accounts))
                    if self._semaphores[chosen].acquire(blocking=False):
                        self._counts[chosen] += 1
                        self._in_flight += 1
                        self._cursor = (chosen + 1) % len(self._accounts)
                        return chosen
                    raise PoolError("Внутренняя ошибка планировщика.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QueueTimeoutError("Нет свободного слота пула.")
                potential = [
                    index for index in range(len(self._accounts))
                    if index not in self._disabled and index not in excluded
                ]
                if not potential:
                    raise QueueTimeoutError("Нет доступных аккаунтов пула.")
                wait_for = remaining
                cooldown_left = [
                    self._cooldowns.get(index, 0.0) - now
                    for index in potential
                    if self._cooldowns.get(index, 0.0) > now
                ]
                if cooldown_left:
                    wait_for = min(wait_for, max(0.0, min(cooldown_left)))
                self._condition.wait(wait_for)

    def release(self, index: int) -> None:
        """Освободить слот; повторный release игнорируется."""
        with self._condition:
            if not 0 <= index < len(self._counts) or self._counts[index] <= 0:
                return
            self._counts[index] -= 1
            self._in_flight -= 1
            self._semaphores[index].release()
            self._condition.notify_all()


def _join_url(base_url: str, raw_path: str) -> str:
    """Склеить base_url и клиентский путь без дублирования /v1."""
    split = urlsplit(raw_path)
    path = split.path or "/"
    base_path = urlsplit(base_url).path.rstrip("/")
    if base_path and (path == base_path or path.startswith(base_path + "/")):
        path = path[len(base_path):] or "/"
    query = f"?{split.query}" if split.query else ""
    return base_url.rstrip("/") + path + query


def _is_event_stream(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.split(";", 1)[0].strip().casefold() == "text/event-stream"


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.strip().casefold() == "localhost"


def _fetch_ip(proxy: str | None, echo_url: str, timeout: float) -> str:
    """Получить exit IP через прокси (proxy=None — прямой запрос)."""
    opener = proxy_opener(proxy)
    try:
        request = Request(
            echo_url,
            headers={"User-Agent": "xingchi-pool/1.0", "Accept": "text/plain"},
        )
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(128)
    except Exception:
        raise PoolError("Не удалось получить exit IP.") from None
    text = raw.decode("ascii", "ignore").strip()
    try:
        ipaddress.ip_address(text)
    except ValueError:
        raise PoolError("Echo-сервис вернул не IP-адрес.") from None
    return text


def verify_tor_route(proxy: str, *, echo_url: str = DEFAULT_ECHO_URL,
                     timeout: float = 8.0) -> None:
    """Убедиться, что exit IP через прокси отличается от прямого.

    Совпадение адресов или любая ошибка означают отказ. Сами адреса не
    попадают ни в сообщение, ни в лог.
    """
    if not proxy:
        raise PoolError("Для проверки Tor нужен --proxy.")
    direct = _fetch_ip(None, echo_url, timeout)
    proxied = _fetch_ip(proxy, echo_url, timeout)
    if direct == proxied:
        raise PoolError("Прямой и проксируемый IP совпадают.")


def _probe_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/models"


def _probe_once(account: AccountKeys, proxy: str | None,
                timeout: float) -> tuple[bool, str, bool]:
    """Один GET /models: (жив, причина, имеет ли смысл повторить)."""
    opener = proxy_opener(proxy, _NoRedirect())
    request = Request(
        _probe_url(account.base_url),
        headers={
            "Authorization": f"Bearer {account.key}",
            "Accept": "application/json",
            "User-Agent": "xingchi-pool/1.0",
        },
        method="GET",
    )
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as exc:
        code = exc.code
        try:
            exc.read(256)
        except Exception:
            pass
        finally:
            exc.close()
        if code in (401, 403):
            return False, f"HTTP {code}", False
        return False, f"HTTP {code}", True
    except (URLError, TimeoutError, OSError, http.client.HTTPException):
        return False, "сеть/таймаут", True
    except ValueError:
        return False, "некорректный URL", False
    except Exception:
        return False, "ошибка запроса", False
    try:
        status = response.status
    finally:
        response.close()
    if 200 <= status < 300:
        return True, f"HTTP {status}", False
    return False, f"HTTP {status}", True


def _probe_account(account: AccountKeys, proxy: str | None, timeout: float,
                   attempts: int = PROBE_ATTEMPTS) -> tuple[bool, str]:
    """Проверить ключ; сетевую ошибку повторить один раз, затем исключить."""
    reason = "ошибка"
    for _ in range(max(1, attempts)):
        alive, reason, retryable = _probe_once(account, proxy, timeout)
        if alive:
            return True, reason
        if not retryable:
            return False, reason
    return False, reason


def probe_pool(pool: Pool, *, proxy: str | None = None, workers: int = 8,
               timeout: float = PROBE_TIMEOUT) -> ProbeResult:
    """Проверить все ключи пула через GET {base_url}/models.

    2xx — ключ живой; 401/403 — сразу исключить; сетевая ошибка или иной
    статус — один повтор, затем исключить. В лог уходят только маска email,
    группа и статус.
    """
    for account in pool.accounts:
        _validate_account_base(account)
    accounts = list(pool.accounts)
    outcomes: dict[int, tuple[bool, str]] = {}
    if accounts:
        limit = max(1, min(workers, len(accounts)))
        with ThreadPoolExecutor(max_workers=limit) as executor:
            futures = {
                executor.submit(_probe_account, account, proxy, timeout): index
                for index, account in enumerate(accounts)
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    outcomes[index] = future.result()
                except Exception:
                    outcomes[index] = (False, "ошибка проверки")
    live: list[AccountKeys] = []
    for index, account in enumerate(accounts):
        alive, reason = outcomes.get(index, (False, "ошибка проверки"))
        if alive:
            live.append(account)
        state = "жив" if alive else f"исключён ({reason})"
        print(
            f"Проверка: {mask_email(account.email)} {account.group or '-'} — {state}",
            flush=True,
        )
    return ProbeResult(
        pool=Pool(
            accounts=live,
            model_catalog=pool.model_catalog,
            skipped=pool.skipped,
        ),
        probed=len(accounts),
        skipped=len(accounts) - len(live),
    )


class PoolHandler(BaseHTTPRequestHandler):
    """HTTP-обработчик пула: локальные /health и /v1/models, остальное — апстрим."""

    protocol_version = "HTTP/1.1"
    server_version = "xingchi-pool/1.0"

    def log_message(self, format: str, *args: object) -> None:
        """Не дублировать стандартный лог; пул пишет свою сводку."""

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()

    def do_DELETE(self) -> None:
        self._handle()

    def do_OPTIONS(self) -> None:
        self._handle()

    def _request_allowed(self) -> bool:
        """Защита loopback-пула от CSRF/DNS rebinding; при client-key решает auth."""
        if self.server.client_key:
            return True
        port = str(self.server.server_address[1])
        host = self.headers.get("Host", "").strip().casefold()
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            try:
                parts = urlsplit(origin)
            except ValueError:
                return False
            if (
                parts.scheme not in ("http", "https")
                or parts.hostname not in ("127.0.0.1", "localhost", "::1")
                or parts.port != int(port)
            ):
                return False
        return True

    def _handle(self) -> None:
        started = time.perf_counter()
        self._headers_sent = False
        path = urlsplit(self.path).path or "/"
        account_tag = "-"
        status: int | None = None
        try:
            if not self._request_allowed():
                status = self._json_error(
                    403, "Пул доступен только локальному клиенту.", "forbidden"
                )
            elif path == "/health":
                status = self._health()
            elif path == "/v1/models":
                status = self._models()
            elif path.startswith("/v1/"):
                status, account_tag = self._relay()
            else:
                status = self._json_error(404, "Маршрут не найден.", "not_found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            status = status if status is not None else 499
            self.close_connection = True
        except _ClientGone:
            status = 499
            self.close_connection = True
        except Exception:
            if self._headers_sent:
                status = status if status is not None else 499
                self.close_connection = True
            elif status is None:
                try:
                    status = self._json_error(
                        502, "Внутренняя ошибка пула.", "pool_error"
                    )
                except Exception:
                    status = 502
                    self.close_connection = True
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            shown = status if status is not None else 499
            print(
                f"{self.command} {path} {account_tag} {shown} {elapsed:.0f}мс",
                file=sys.stderr,
                flush=True,
            )

    def _authorized(self) -> bool:
        expected = self.server.client_key
        if not expected:
            return True
        header = self.headers.get("Authorization", "")
        scheme, _, credentials = header.partition(" ")
        if scheme.casefold() != "bearer":
            return False
        return hmac.compare_digest(credentials.strip(), expected)

    def _health(self) -> int:
        if not self._authorized():
            return self._unauthorized()
        scheduler: Scheduler = self.server.scheduler
        accounts = len(self.server.pool.accounts)
        return self._json(
            200,
            {
                "status": "ok",
                "accounts": accounts,
                "slots": accounts * self.server.per_account,
                "in_flight": scheduler.in_flight,
                "probed": self.server.probed,
                "skipped": self.server.skipped,
                "model": self.server.model,
            },
        )

    def _models(self) -> int:
        if not self._authorized():
            return self._unauthorized()
        return self._json(
            200,
            {
                "object": "list",
                "data": [
                    {
                        "id": self.server.model,
                        "object": "model",
                        "created": int(time.time()),
                        "owned_by": "xingchi-pool",
                    }
                ],
            },
        )

    def _relay(self) -> tuple[int, str]:
        if not self._authorized():
            return self._unauthorized(), "-"
        try:
            body = self._read_body()
        except _BodyError as exc:
            return self._json_error(400, str(exc), "invalid_request_error"), "-"
        path = (urlsplit(self.path).path or "/").rstrip("/") or "/"
        bridge_payload: dict[str, Any] | None = None
        relay_body = body
        if self.server.merge and path == "/v1/responses":
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("Тело должно быть JSON-объектом.")
            except ValueError as exc:
                return self._json_error(400, str(exc), "invalid_request_error"), "-"
            payload, stats = merge_responses(
                payload,
                keep_recent=self.server.merge_keep_recent,
                max_items=self.server.merge_max_items,
                cache_stride=self.server.merge_stride,
            )
            relay_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            print(
                f"merge responses original={stats['original']} sent={stats['sent']} "
                f"collapsed={stats['collapsed']}",
                file=sys.stderr, flush=True,
            )
        if (
            self.server.merge
            and self.server.claude_base_url
            and path == "/v1/messages"
        ):
            try:
                claude_payload = json.loads(body or b"{}")
                if not isinstance(claude_payload, dict):
                    raise ValueError("Тело должно быть JSON-объектом.")
            except ValueError as exc:
                return self._json_error(400, str(exc), "invalid_request_error"), "-"
            return self._forward_claude(claude_payload), "-"
        if path == "/v1/chat/completions" and self.server.chat_bridge:
            try:
                payload = json.loads(body or b"{}")
                bridge_payload = chat_to_responses(payload)
            except (ValueError, BridgeError) as exc:
                return self._json_error(400, str(exc), "invalid_request_error"), "-"
        if not self.server.pool.accounts:
            return self._json_error(
                503, "Пул пуст: нет аккаунтов с ключом выбранной группы.",
                "service_unavailable",
            ), "-"
        attempts = self.server.retries + 1 if bridge_payload is not None else 1
        tried: set[int] = set()
        last_failure: _UpstreamFailure | None = None
        last_tag = "-"
        for _ in range(attempts):
            try:
                index = self.server.scheduler.acquire(
                    self.server.queue_timeout, exclude=tried,
                )
            except QueueTimeoutError:
                if last_failure is not None:
                    return self._send_failure(last_failure), last_tag
                return self._json_error(
                    429,
                    "Все слоты пула заняты; повторите запрос позже.",
                    "rate_limit_error",
                    code="queue_timeout",
                    headers={"Retry-After": "1"},
                ), "-"
            tried.add(index)
            account = self.server.pool.accounts[index]
            last_tag = mask_email(account.email)
            try:
                if bridge_payload is not None:
                    return self._forward_chat(account, bridge_payload), last_tag
                return self._forward(account, relay_body), last_tag
            except _UpstreamFailure as exc:
                last_failure = exc
                if exc.status in (401, 403):
                    self.server.scheduler.disable(index)
                elif exc.status == 429:
                    self.server.scheduler.cooldown(index, 30.0)
            finally:
                self.server.scheduler.release(index)
            if not self.server.scheduler.has_eligible(exclude=tried):
                break
        if last_failure is not None:
            return self._send_failure(last_failure), last_tag
        return self._json_error(502, "Апстрим недоступен.", "upstream_error"), "-"

    def _read_body(self) -> bytes:
        transfer = self.headers.get("Transfer-Encoding")
        if transfer and "chunked" in transfer.casefold():
            raise _BodyError("Chunked тело запроса не поддерживается.")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError:
            raise _BodyError("Некорректный Content-Length.") from None
        if length < 0 or length > MAX_REQUEST_BODY:
            raise _BodyError("Недопустимый размер тела запроса.")
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            chunk = self.rfile.read(remaining)
            if not chunk:
                raise _ClientGone
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _forward(self, account: AccountKeys, body: bytes) -> int:
        url = _join_url(account.base_url, self.path)
        headers: dict[str, str] = {}
        for name, value in self.headers.items():
            if name.casefold() in _HOP_BY_HOP:
                continue
            headers[name] = value
        if self.server.originator and not any(
            name.casefold() == "originator" and value.strip()
            for name, value in self.headers.items()
        ):
            # XingchiAPI принимает Responses только с Codex Originator.
            headers["Originator"] = self.server.originator
        headers["Authorization"] = f"Bearer {account.key}"
        data = body if body or self.command not in ("GET", "HEAD", "OPTIONS") else None
        request = Request(url, data=data, headers=headers, method=self.command)
        opener: OpenerDirector = self.server.opener
        try:
            response = opener.open(request, timeout=self.server.upstream_timeout)
        except HTTPError as exc:
            return self._upstream_error(exc)
        except (URLError, TimeoutError, OSError, http.client.HTTPException):
            return self._json_error(
                502, "Апстрим недоступен.", "upstream_error"
            )
        try:
            status = response.status
            content_type = response.headers.get("Content-Type")
            encoding = response.headers.get("Content-Encoding")
            if _is_event_stream(content_type):
                self._stream_response(status, response, content_type, encoding)
            else:
                payload = response.read()
                self._send_buffered(status, payload, content_type, encoding)
            return status
        finally:
            response.close()

    def _forward_chat(self, account: AccountKeys, payload: dict[str, Any]) -> int:
        """Перевести Chat Completions в Responses и вернуть Chat-ответ."""
        stream = payload.get("stream") is True
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        url = _join_url(account.base_url, "/v1/responses")
        headers: dict[str, str] = {}
        for name, value in self.headers.items():
            if name.casefold() in _HOP_BY_HOP:
                continue
            if name.casefold() in ("content-type", "accept", "accept-encoding"):
                continue
            headers[name] = value
        if self.server.originator and not any(
            name.casefold() == "originator" and value.strip()
            for name, value in self.headers.items()
        ):
            headers["Originator"] = self.server.originator
        headers["Authorization"] = f"Bearer {account.key}"
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "text/event-stream" if stream else "application/json"
        headers["Accept-Encoding"] = "identity"
        request = Request(url, data=body, headers=headers, method="POST")
        opener: OpenerDirector = self.server.opener
        try:
            response = opener.open(request, timeout=self.server.upstream_timeout)
        except HTTPError as exc:
            failure = self._http_failure(exc)
            if failure.retryable:
                raise failure
            return self._send_failure(failure)
        except (URLError, TimeoutError, OSError, http.client.HTTPException):
            raise _UpstreamFailure(
                502,
                json.dumps({"error": {"message": "Апстрим недоступен.",
                                      "type": "upstream_error"}}).encode("utf-8"),
                "application/json", None, {},
            ) from None
        model = payload.get("model")
        model = model if isinstance(model, str) and model else self.server.model
        try:
            content_type = response.headers.get("Content-Type")
            if _is_event_stream(content_type):
                if not stream:
                    raise _UpstreamFailure(
                        502,
                        json.dumps({"error": {
                            "message": "Апстрим вернул SSE на не-стриминговый запрос.",
                            "type": "upstream_error",
                        }}).encode("utf-8"),
                        "application/json", None, {},
                    )
                self._bridge_stream(response, model)
                return 200
            try:
                raw = response.read()
            except (OSError, http.client.HTTPException):
                raise _UpstreamFailure(
                    502,
                    json.dumps({"error": {
                        "message": "Апстрим оборвал ответ.",
                        "type": "upstream_error",
                    }}).encode("utf-8"),
                    "application/json", None, {},
                ) from None
            try:
                translated = responses_to_chat(json.loads(raw), model=model)
            except (ValueError, BridgeError):
                raise _UpstreamFailure(
                    502,
                    json.dumps({"error": {
                        "message": "Апстрим вернул некорректный Responses-ответ.",
                        "type": "upstream_error",
                    }}).encode("utf-8"),
                    "application/json", None, {},
                ) from None
            if stream:
                self._chat_as_stream(translated)
            else:
                self._json(200, translated)
            return 200
        finally:
            response.close()

    def _forward_claude(self, body: dict[str, Any]) -> int:
        """Проксировать /v1/messages (Claude) на отдельный upstream."""
        payload, stats = merge_messages(
            payload,
            keep_recent=self.server.merge_keep_recent,
            max_items=self.server.merge_max_items,
            cache_stride=self.server.merge_stride,
        )
        print(
            f"merge messages original={stats['original']} sent={stats['sent']} "
            f"collapsed={stats['collapsed']}",
            file=sys.stderr, flush=True,
        )
        scheduler = self.server.scheduler
        try:
            index = scheduler.acquire(self.server.queue_timeout)
        except QueueTimeoutError:
            return self._json_error(
                429, "Все слоты пула заняты; повторите запрос позже.",
                "rate_limit_error", code="queue_timeout",
                headers={"Retry-After": "1"},
            )
        try:
            account = self.server.pool.accounts[index]
            url = self.server.claude_base_url.rstrip("/") + "/messages"
            headers: dict[str, str] = {}
            for name, value in self.headers.items():
                if name.casefold() in _HOP_BY_HOP or name.casefold() in (
                    "accept-encoding", "content-length", "authorization",
                    "x-api-key", "api-key", "host",
                ):
                    continue
                headers[name] = value
            headers.setdefault("x-app", "cli")
            headers.setdefault("anthropic-version", "2023-06-01")
            headers.setdefault("User-Agent", "claude-cli/2.1.220 (external, sdk-cli)")
            headers["Content-Type"] = "application/json"
            headers["Accept-Encoding"] = "identity"
            headers["Authorization"] = f"Bearer {account.key}"
            request = Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                response = self.server.opener.open(
                    request, timeout=self.server.upstream_timeout,
                )
            except HTTPError as exc:
                failure = self._http_failure(exc)
                if failure.status in (401, 403):
                    scheduler.disable(index)
                elif failure.status == 429:
                    scheduler.cooldown(index, 30.0)
                return self._send_failure(failure)
            except (URLError, TimeoutError, OSError, http.client.HTTPException):
                return self._json_error(502, "Апстрим недоступен.", "upstream_error")
            try:
                content_type = response.headers.get("Content-Type")
                if _is_event_stream(content_type):
                    self._stream_response(response.status, response, content_type, None)
                else:
                    self._send_buffered(response.status, response.read(), content_type, None)
                return response.status
            finally:
                response.close()
        finally:
            scheduler.release(index)

    def _http_failure(self, exc: HTTPError) -> _UpstreamFailure:
        try:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            content_type = exc.headers.get("Content-Type") if exc.headers else None
            encoding = exc.headers.get("Content-Encoding") if exc.headers else None
            extra: dict[str, str] = {}
            if exc.headers:
                for name in ("Retry-After", "x-request-id"):
                    value = exc.headers.get(name)
                    if value:
                        extra[name] = value
            return _UpstreamFailure(exc.code, payload, content_type, encoding, extra)
        finally:
            exc.close()

    def _send_failure(self, failure: _UpstreamFailure) -> int:
        self._send_buffered(
            failure.status, failure.payload, failure.content_type,
            failure.encoding, headers=failure.headers,
        )
        return failure.status

    def _chat_as_stream(self, translated: dict[str, Any]) -> None:
        """Отдать уже готовый Chat-ответ одним SSE-потоком."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        if self.request_version == "HTTP/1.0":
            self.send_header("Connection", "close")
            self.close_connection = True
            chunked = False
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            chunked = True
        self.end_headers()
        self._headers_sent = True
        choice = translated["choices"][0]
        message = choice.get("message") or {}
        delta: dict[str, Any] = {"role": "assistant"}
        if message.get("content") is not None:
            delta["content"] = message["content"]
        if isinstance(message.get("refusal"), str):
            delta["refusal"] = message["refusal"]
        if isinstance(message.get("tool_calls"), list):
            delta["tool_calls"] = [
                {**call, "index": index}
                for index, call in enumerate(message["tool_calls"])
            ]
        base = {
            "id": translated.get("id"),
            "object": "chat.completion.chunk",
            "created": translated.get("created"),
            "model": translated.get("model"),
        }
        chunks = [
            {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**base, "choices": [{
                "index": 0, "delta": {}, "finish_reason": choice.get("finish_reason"),
            }]},
        ]
        if isinstance(translated.get("usage"), dict):
            chunks[-1]["usage"] = translated["usage"]

        def write(payload: bytes) -> None:
            if chunked:
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
                self.wfile.write(payload)
                self.wfile.write(b"\r\n")
            else:
                self.wfile.write(payload)
            self.wfile.flush()

        for payload in chunks:
            write(f"data: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n".encode())
        write(b"data: [DONE]\n\n")
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _bridge_stream(self, response: Any, model: str) -> None:
        """Передать Responses SSE как Chat Completions SSE."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        if self.request_version == "HTTP/1.0":
            self.send_header("Connection", "close")
            self.close_connection = True
            chunked = False
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            chunked = True
        self.end_headers()
        self._headers_sent = True
        self.wfile.flush()
        translator = StreamTranslator(model)

        def write(payload: bytes) -> None:
            if chunked:
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
                self.wfile.write(payload)
                self.wfile.write(b"\r\n")
            else:
                self.wfile.write(payload)
            self.wfile.flush()

        # Читатель в отдельном потоке: пауза апстрима не ставит timeout на
        # HTTPResponse (после socket timeout объект непригоден для чтения).
        lines: queue.Queue = queue.Queue(maxsize=1024)
        stop = threading.Event()

        def emit(item: Any) -> bool:
            while not stop.is_set():
                try:
                    lines.put(item, timeout=1.0)
                    return True
                except queue.Full:
                    continue
            return False

        def reader() -> None:
            try:
                while not stop.is_set():
                    line = response.readline()
                    if not emit(line):
                        break
                    if not line:
                        break
            except BaseException as exc:  # noqa: BLE001 - передаём ошибку в основной поток
                if not stop.is_set():
                    emit(exc)

        thread = threading.Thread(target=reader, daemon=True, name="pool-sse-read")
        thread.start()
        failed = False
        try:
            while True:
                try:
                    item = lines.get(timeout=SSE_KEEPALIVE)
                except queue.Empty:
                    write(b": ping\n\n")
                    continue
                if isinstance(item, BaseException):
                    failed = True
                    break
                if not item:
                    break
                event = parse_sse_data(item)
                if event is None:
                    continue
                for chunk in translator.feed(event):
                    write(chunk)
                if translator.finished:
                    break
        except (OSError, http.client.HTTPException):
            failed = True
        finally:
            stop.set()
            try:
                response.close()
            except Exception:
                pass
            thread.join(timeout=1.0)
        if failed:
            for chunk in translator.abort("Upstream stream interrupted"):
                write(chunk)
        else:
            for chunk in translator.finish():
                write(chunk)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _upstream_error(self, exc: HTTPError) -> int:
        try:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            content_type = exc.headers.get("Content-Type") if exc.headers else None
            encoding = exc.headers.get("Content-Encoding") if exc.headers else None
            extra: dict[str, str] = {}
            if exc.headers:
                for name in ("Retry-After", "x-request-id"):
                    value = exc.headers.get(name)
                    if value:
                        extra[name] = value
            self._send_buffered(exc.code, payload, content_type, encoding, headers=extra)
            return exc.code
        finally:
            exc.close()

    def _stream_response(self, status: int, response: Any, content_type: str | None,
                         encoding: str | None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "text/event-stream")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Cache-Control", "no-cache")
        if self.request_version == "HTTP/1.0":
            self.send_header("Connection", "close")
            self.close_connection = True
            chunked = False
        else:
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            chunked = True
        self.end_headers()
        self._headers_sent = True
        self.wfile.flush()
        read1 = getattr(response, "read1", None)
        while True:
            chunk = read1(8192) if read1 is not None else response.read(8192)
            if not chunk:
                break
            if chunked:
                self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
            else:
                self.wfile.write(chunk)
            self.wfile.flush()
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _send_buffered(self, status: int, payload: bytes, content_type: str | None,
                       encoding: str | None,
                       headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        if status not in (204, 304):
            self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self._headers_sent = True
        if self.command != "HEAD" and payload and status not in (204, 304):
            self.wfile.write(payload)
            self.wfile.flush()

    def _json(self, status: int, payload: dict[str, Any],
              headers: dict[str, str] | None = None) -> int:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._headers_sent = True
        self.wfile.write(body)
        self.wfile.flush()
        return status

    def _json_error(self, status: int, message: str, error_type: str, *,
                    code: str | None = None,
                    headers: dict[str, str] | None = None) -> int:
        error: dict[str, Any] = {"message": message, "type": error_type}
        if code is not None:
            error["code"] = code
        return self._json(status, {"error": error}, headers)

    def _unauthorized(self) -> int:
        return self._json_error(
            401,
            "Требуется клиентский ключ пула.",
            "authentication_error",
            headers={"WWW-Authenticate": "Bearer"},
        )


class PoolHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer с пулом, планировщиком и opener апстрима."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(
        self,
        address: tuple[str, int],
        pool: Pool,
        *,
        per_account: int,
        model: str,
        proxy: str | None,
        client_key: str | None,
        queue_timeout: float,
        upstream_timeout: float,
        originator: str = DEFAULT_ORIGINATOR,
        chat_bridge: bool = DEFAULT_CHAT_BRIDGE,
        retries: int = 1,
        merge: bool = True,
        merge_keep_recent: int = 24,
        merge_max_items: int = 90,
        merge_stride: int = 16,
        claude_base_url: str | None = None,
        probed: int = 0,
        skipped: int = 0,
    ) -> None:
        self.pool = pool
        self.per_account = per_account
        self.model = model
        self.originator = originator
        self.chat_bridge = chat_bridge
        self.retries = retries
        self.merge = merge
        self.merge_keep_recent = merge_keep_recent
        self.merge_max_items = merge_max_items
        self.merge_stride = merge_stride
        self.claude_base_url = claude_base_url
        self.proxy = proxy
        self.client_key = client_key
        self.queue_timeout = queue_timeout
        self.upstream_timeout = upstream_timeout
        self.probed = probed
        self.skipped = skipped
        self.scheduler = Scheduler(pool.accounts, per_account)
        self.opener = proxy_opener(proxy, _NoRedirect())
        super().__init__(address, PoolHandler)


def _validate_account_base(account: AccountKeys) -> None:
    """Не отправлять ключи на произвольный host из подменённого state_json."""
    try:
        parts = urlsplit(account.base_url)
        port = parts.port
    except ValueError:
        raise PoolError("Некорректный base_url аккаунта.") from None
    host = (parts.hostname or "").casefold()
    if parts.username or parts.password or parts.query or parts.fragment:
        raise PoolError("base_url аккаунта не должен содержать userinfo, query или fragment.")
    if parts.scheme.casefold() == "https" and host == ALLOWED_UPSTREAM_HOST and port in (None, 443):
        return
    if host in LOOPBACK_HOSTS and parts.scheme.casefold() in ("http", "https"):
        return
    if host.endswith(".invalid") and parts.scheme.casefold() in ("http", "https"):
        # RFC 2606: тестовые имена не маршрутизируются.
        return
    raise PoolError(
        f"Недопустимый base_url у аккаунта {mask_email(account.email)}: "
        f"разрешён только https://{ALLOWED_UPSTREAM_HOST} или loopback для тестов."
    )


def create_server(
    pool: Pool,
    *,
    host: str = "127.0.0.1",
    port: int = 8799,
    per_account: int = 10,
    model: str = DEFAULT_MODEL,
    proxy: str | None = None,
    client_key: str | None = None,
    queue_timeout: float = 30.0,
    upstream_timeout: float = 600.0,
    originator: str = DEFAULT_ORIGINATOR,
    chat_bridge: bool = DEFAULT_CHAT_BRIDGE,
    retries: int = 1,
    merge: bool = True,
    merge_keep_recent: int = 24,
    merge_max_items: int = 90,
    merge_stride: int = 16,
    claude_base_url: str | None = None,
    probed: int = 0,
    skipped: int = 0,
) -> PoolHTTPServer:
    """Создать (не запустить) сервер пула."""
    if merge and not 1 <= merge_keep_recent < merge_max_items:
        raise PoolError("merge_keep_recent должен быть меньше merge_max_items.")
    if merge and merge_stride < 1:
        raise PoolError("merge_stride должен быть положительным.")
    if claude_base_url is not None:
        if not merge:
            raise PoolError("--claude-upstream требует --merge.")
        try:
            parts = urlsplit(claude_base_url)
        except ValueError:
            raise PoolError("Некорректный --claude-upstream.") from None
        if (
            parts.scheme.casefold() != "https"
            or (parts.hostname or "").casefold() != ALLOWED_UPSTREAM_HOST
            or parts.username or parts.password or parts.query or parts.fragment
        ):
            raise PoolError(
                f"--claude-upstream допускает только https://{ALLOWED_UPSTREAM_HOST}/…"
            )
        claude_base_url = claude_base_url.rstrip("/")
    if per_account < 1:
        raise PoolError("--per-account должен быть не меньше 1.")
    if type(retries) is not int or not 0 <= retries <= 3:
        raise PoolError("--retries должен быть целым от 0 до 3.")
    if not model.strip():
        raise PoolError("Имя модели не должно быть пустым.")
    if any(ord(char) < 32 or ord(char) == 127 for char in originator):
        raise PoolError("Originator содержит управляющие символы.")
    for account in pool.accounts:
        _validate_account_base(account)
    if proxy is not None:
        proxy = _valid_proxy(proxy)
    return PoolHTTPServer(
        (host, port),
        pool,
        per_account=per_account,
        model=model,
        proxy=proxy,
        client_key=client_key,
        queue_timeout=queue_timeout,
        upstream_timeout=upstream_timeout,
        originator=originator,
        chat_bridge=chat_bridge,
        retries=retries,
        merge=merge,
        merge_keep_recent=merge_keep_recent,
        merge_max_items=merge_max_items,
        merge_stride=merge_stride,
        claude_base_url=claude_base_url,
        probed=probed,
        skipped=skipped,
    )


def export_csv(pool: Pool, path: str | Path) -> int:
    """Записать CSV с полными ключами; вернуть число строк."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", lineterminator="\r\n")
        writer.writerow(
            ["email", "key_name", "group", "group_id", "quota", "used", "status", "key"]
        )
        for account in pool.accounts:
            writer.writerow(
                [
                    account.email,
                    account.key_name,
                    account.group,
                    "" if account.group_id is None else account.group_id,
                    "" if account.quota is None else account.quota,
                    "" if account.used is None else account.used,
                    account.status or "",
                    account.key,
                ]
            )
    _chmod_private(target)
    return len(pool.accounts)


def export_jsonl(pool: Pool, path: str | Path) -> int:
    """Записать JSONL с полными ключами; вернуть число строк."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        for account in pool.accounts:
            record = {
                "email": account.email,
                "name": account.key_name,
                "key": account.key,
                "group": account.group,
                "group_id": account.group_id,
                "base_url": account.base_url,
            }
            handle.write(json.dumps(record, ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
    _chmod_private(target)
    return len(pool.accounts)


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _print_pool(pool: Pool, *, group: str, per_account: int, model: str) -> None:
    """Напечатать сводку пула; только маски ключей."""
    slots = len(pool.accounts) * per_account
    print(
        f"Группа: {group}; аккаунтов: {len(pool.accounts)}; "
        f"слотов: {slots}; модель: {model}"
    )
    for account in pool.accounts:
        group_text = account.group or "-"
        group_id = "-" if account.group_id is None else account.group_id
        print(
            f"{mask_email(account.email)}  {mask_key(account.key)}  "
            f"{account.key_name or '-'}  {group_text} (id {group_id})  "
            f"{account.base_url}"
        )
    if pool.skipped:
        print(f"Пропущено аккаунтов: {pool.skipped}")
    if pool.model_catalog:
        print(f"Модели в снимке: {', '.join(pool.model_catalog)}")


def _port(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужен номер порта.") from None
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError("Порт должен быть от 0 до 65535.")
    return number


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужно целое число.") from None
    if number < 1:
        raise argparse.ArgumentTypeError("Значение должно быть не меньше 1.")
    return number


def _non_negative_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужно число.") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("Значение должно быть неотрицательным.")
    return number


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужно число.") from None
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Значение должно быть положительным.")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Собрать CLI-парсер пула."""
    parser = argparse.ArgumentParser(
        description="Локальный OpenAI-совместимый пул ключей xingchiapi.",
    )
    parser.add_argument("--db", required=True, help="SQLite-база с таблицей accounts.")
    parser.add_argument("--group", default=DEFAULT_GROUP,
                        help="Группа: вхождение имени (gpt) или числовой id (3).")
    parser.add_argument("--per-account", type=_positive_int, default=10,
                        help="Слотов на аккаунт; сайт блокирует при >10.")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="Единая модель, которую отдаёт /v1/models.")
    parser.add_argument("--originator", default=DEFAULT_ORIGINATOR,
                        help="Originator для /v1/responses (Codex); пусто — не добавлять.")
    parser.add_argument("--chat-bridge", action=argparse.BooleanOptionalAction,
                        default=DEFAULT_CHAT_BRIDGE,
                        help="Переводить /v1/chat/completions в Responses (по умолчанию включено).")
    parser.add_argument("--retries", type=int, default=1,
                        help="Повторы на другом аккаунте при 401/403/429/5xx; 0–3.")
    parser.add_argument("--merge", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="Склеивать старую историю /v1/responses в один блок "
                             "(лимит ходов провайдера); --no-merge отключает.")
    parser.add_argument("--merge-keep-recent", type=int, default=24,
                        help="Сколько последних элементов оставлять структурными.")
    parser.add_argument("--merge-max-items", type=int, default=90,
                        help="Порог, выше которого old-история склеивается.")
    parser.add_argument("--merge-stride", type=int, default=16,
                        help="Шаг границы склейки для стабильного prompt cache.")
    parser.add_argument("--claude-upstream", default=None,
                        help="Upstream для /v1/messages, например "
                             "https://api.xingchiapi.com/v1; по умолчанию выключено.")
    parser.add_argument("--probe", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="Проверять живость ключей при старте (по умолчанию включено).")
    parser.add_argument("--probe-workers", type=_positive_int, default=8,
                        help="Параллельных проверок ключей при старте.")
    parser.add_argument("--host", default="127.0.0.1", help="Адрес прослушивания.")
    parser.add_argument("--port", type=_port, default=8799, help="Порт прослушивания.")
    parser.add_argument("--proxy", help="HTTP-прокси для всех апстрим-запросов.")
    parser.add_argument("--require-tor", action="store_true",
                        help="Проверить, что exit IP через прокси отличается от прямого.")
    parser.add_argument("--allow-direct", action="store_true",
                        help="Разрешить апстрим без прокси (прямой IP).")
    parser.add_argument("--client-key",
                        help="Bearer-ключ, который обязаны присылать клиенты пула.")
    parser.add_argument("--queue-timeout", type=_non_negative_float, default=30.0,
                        help="Сколько секунд ждать свободный слот.")
    parser.add_argument("--upstream-timeout", type=_positive_float, default=600.0,
                        help="Таймаут сокета апстрима, секунды.")
    parser.add_argument("--tor-echo-url",
                        default=os.environ.get("XINGCHI_POOL_ECHO_URL", DEFAULT_ECHO_URL),
                        help="Echo-сервис, возвращающий plain-text IP.")
    parser.add_argument("--export-csv", help="Выгрузить пул в CSV и выйти.")
    parser.add_argument("--export-jsonl", help="Выгрузить пул в JSONL и выйти.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI-точка входа; возвращает код выхода."""
    args = build_parser().parse_args(argv)
    if not args.model.strip():
        print("Ошибка: --model не должен быть пустым.", file=sys.stderr)
        return 2
    if not args.group.strip():
        print("Ошибка: --group не должен быть пустым.", file=sys.stderr)
        return 2
    if args.client_key is not None and not args.client_key.strip():
        print("Ошибка: --client-key не должен быть пустым.", file=sys.stderr)
        return 2
    try:
        pool = load_pool(args.db, group=args.group)
    except PoolError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    if args.export_csv or args.export_jsonl:
        _print_pool(pool, group=args.group, per_account=args.per_account,
                    model=args.model)
        try:
            if args.export_csv:
                count = export_csv(pool, args.export_csv)
                print(f"CSV: {Path(args.export_csv)} — {count} строк; "
                      "ключи в файле полные, в stdout скрыты.")
            if args.export_jsonl:
                count = export_jsonl(pool, args.export_jsonl)
                print(f"JSONL: {Path(args.export_jsonl)} — {count} строк; "
                      "ключи в файле полные, в stdout скрыты.")
        except OSError:
            print("Ошибка: не удалось записать файл экспорта.", file=sys.stderr)
            return 1
        return 0
    if args.require_tor and not args.proxy:
        print("Ошибка: --require-tor требует --proxy.", file=sys.stderr)
        return 2
    if args.proxy:
        try:
            _valid_proxy(args.proxy)
        except PoolError as exc:
            print(f"Ошибка: {exc}", file=sys.stderr)
            return 2
    if not args.proxy and not args.allow_direct:
        print(
            "Ошибка: без --proxy апстрим пойдёт напрямую. "
            "Добавьте --allow-direct, если это осознанное решение.",
            file=sys.stderr,
        )
        return 2
    if not _loopback(args.host) and not args.client_key:
        print(
            "Ошибка: --host вне loopback требует --client-key.",
            file=sys.stderr,
        )
        return 2
    if args.require_tor:
        try:
            verify_tor_route(args.proxy, echo_url=args.tor_echo_url)
        except PoolError as exc:
            print(f"Ошибка: проверка Tor не пройдена: {exc}", file=sys.stderr)
            return 3
        print("Маршрут через прокси подтверждён: exit IP отличается от прямого.")
    elif args.proxy:
        print("Апстрим идёт через HTTP-прокси; проверка Tor не выполнялась.")
    else:
        print("Внимание: апстрим напрямую, без прокси (--allow-direct).")
    probed = 0
    probe_skipped = 0
    if args.probe:
        result = probe_pool(pool, proxy=args.proxy, workers=args.probe_workers)
        pool = result.pool
        probed = result.probed
        probe_skipped = result.skipped
        if not pool.accounts:
            print(
                "Ошибка: после проверки ключей не осталось живых аккаунтов "
                f"(проверено {probed}, исключено {probe_skipped}).",
                file=sys.stderr,
            )
            return 5
        print(f"Проверка ключей: живо {len(pool.accounts)}, исключено {probe_skipped}.")
    else:
        print("Проверка ключей отключена (--no-probe).")
    if args.per_account > 10:
        print("Внимание: сайт банит аккаунт при более чем 10 потоках.")
    _print_pool(pool, group=args.group, per_account=args.per_account,
                model=args.model)
    if args.client_key:
        print("Клиентская Bearer-авторизация включена.")
    else:
        print("Пул без клиентской авторизации: только loopback.")
    try:
        server = create_server(
            pool,
            host=args.host,
            port=args.port,
            per_account=args.per_account,
            model=args.model,
            proxy=args.proxy,
            client_key=args.client_key,
            queue_timeout=args.queue_timeout,
            upstream_timeout=args.upstream_timeout,
            originator=args.originator,
            chat_bridge=args.chat_bridge,
            retries=args.retries,
            merge=args.merge,
            merge_keep_recent=args.merge_keep_recent,
            merge_max_items=args.merge_max_items,
            merge_stride=args.merge_stride,
            claude_base_url=args.claude_upstream,
            probed=probed,
            skipped=probe_skipped,
        )
    except (OSError, PoolError) as exc:
        message = exc if isinstance(exc, PoolError) else "не удалось занять адрес"
        print(f"Ошибка: {message}.", file=sys.stderr)
        return 4
    actual_host, actual_port = server.server_address[:2]
    print(f"Слушаю http://{actual_host}:{actual_port} (health: /health)")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("Остановка.", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
