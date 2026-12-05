"""Локальная панель аккаунтов и устойчивых пакетных заданий."""

from __future__ import annotations

from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import secrets
import threading
from contextlib import nullcontext
import unicodedata
from typing import Any
from urllib.parse import parse_qs, urlsplit
import webbrowser

from xingchi_accounts import AccountsError
from xingchi_browser_errors import BrowserControlError
from xingchi_flow import FlowError
from xingchi_http import AccountDisabled, ApiError


HERE = Path(__file__).resolve().parent
MAX_BODY = 64 * 1024
MAX_QUOTA = 1_000_000_000
MAX_NAME_PREFIX = 61
ACCOUNT_DISABLED_MESSAGE = "Аккаунт отключён на сайте и удалён из панели."
JOB_FIELDS = frozenset({
    "id", "kind", "status", "total", "done", "failed", "waiting", "pending", "running",
    "created_at", "updated_at", "error", "has_more", "cooldown_until", "stop_requested",
    "execution_mode",
})
ITEM_FIELDS = frozenset({"id", "email", "status", "attempts", "stage", "error"})


def _text(value: Any, limit: int = 512) -> str | None:
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if c >= " " and c != "\x7f")[:limit]


REPORT_SLOTS = ("stats", "dedicated", "welfare", "lottery", "blind_box", "keys", "key_usage")
_METRICS = dict.fromkeys((
    "total_api_keys", "active_api_keys", "total_requests", "today_requests",
    "total_tokens", "today_tokens", "total_input_tokens", "today_input_tokens",
    "total_output_tokens", "today_output_tokens", "total_cache_creation_tokens",
    "today_cache_creation_tokens", "total_cache_read_tokens", "today_cache_read_tokens",
    "total_cost", "today_cost", "total_actual_cost", "today_actual_cost",
    "rpm", "tpm", "average_duration_ms",
), "number")
_SERIES = {**_METRICS, **dict.fromkeys((
    "requests", "tokens", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_creation_tokens", "cost", "actual_cost",
), "number")}
_IDENTITY = {"id": "id", "name": "text"}
_GROUP = {**_IDENTITY, "rate_multiplier": "number"}
_KEY = {
    "id": "id", "name": "text", "group_id": "id", "status": "text",
    "created_at": "text", "expires_at": "text", "last_used_at": "text",
    "quota": "number", "quota_used": "number", "group": _GROUP,
}
_PRIZE = {
    "index": "count", "kind": "text", "amount": "number", "name": "text",
    "prize_index": "count", "prize_kind": "text", "prize_amount": "number",
    "probability": "number", "weight": "number",
}
_DRAW = {
    "id": "id", "created_at": "text", "prize_index": "count",
    "prize_kind": "text", "prize_amount": "number",
}
_REPORT_SCHEMAS = {
    "stats": {**_METRICS, "by_platform": [{**_SERIES, "platform": "text"}]},
    "dedicated": {
        "enabled": "bool", "balance": "number", "week_end": "text", "spend_groups": ["id"],
        "groups": [{"group_id": "id", "group_name": "text", "per": "number",
                    "amount": "number", "spent": "number", "next_at": "text", "granted": "bool"}],
    },
    "welfare": {"rebate": {
        "enabled": "bool", "spent": "number", "rebated": "number", "next_spend": "number",
        "next_rebate": "number", "reset_at": "text", "tiers": [{"spend": "number", "rebate": "number"}],
    }},
    "lottery": {
        "enabled": "bool", "available_tickets": "count", "available_blind_boxes": "count",
        "consume_per_ticket": "number", "consumed_toward_next": "number",
        "total_tickets": "count", "used_tickets": "count", "reset_at": "text",
        "daily_limit": "count", "draws_today": "count", "remaining_today": "count",
        "prizes": [_PRIZE], "recent_draws": [_DRAW],
    },
    "blind_box": {
        "enabled": "bool", "available": "count", "total": "count", "used": "count",
        "wheel_chance": "number", "reset_at": "text", "prizes": [_PRIZE], "recent_opens": [_DRAW],
    },
}
_USAGE = {
    "id": "id", "created_at": "text", "api_key": _IDENTITY, "group": _IDENTITY,
    "model": "text", "reasoning_effort": "text", "inbound_endpoint": "text",
    "ip_address": "text", "request_type": "enum", "stream": "bool",
    "openai_ws_mode": "bool", "native_compaction_v2": "bool", "billing_mode": "enum",
    "input_tokens": "count", "output_tokens": "count", "cache_read_tokens": "count",
    "cache_creation_tokens": "count", "rate_multiplier": "number", "actual_cost": "number",
    "total_cost": "number", "first_token_ms": "number", "duration_ms": "number", "user_agent": "text",
}
_USAGE_STATS = {**_METRICS, "endpoints": [{**_SERIES, "endpoint": "text", "inbound_endpoint": "text"}]}
_TREND = {**_SERIES, **dict.fromkeys(("date", "time", "hour", "day", "timestamp"), "text")}
_MODELS = {**_SERIES, "model": "text"}
_GROUP_STATS = {**_SERIES, "group_id": "id", "group_name": "text"}
_USAGE_FIELDS = frozenset({
    "email", "start_date", "end_date", "page", "page_size", "api_key_id", "model", "group_id",
    "request_type", "billing_type", "billing_mode", "timezone",
})


def _number(value: Any) -> int | float | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def _counter(value: Any, *, positive: bool = False) -> int | None:
    return value if type(value) is int and value >= (1 if positive else 0) else None


def _mask(key: Any) -> str | None:
    if isinstance(key, str) and len(key) > 12:
        return key[:6] + "…" + key[-4:]
    return None


def _secret_values(*sources: Any) -> tuple[str, ...]:
    """Собрать известные credentials до проекции и ограничения длины строк."""
    found: set[str] = set()
    stack = [(source, False) for source in sources]
    visited: set[tuple[int, bool]] = set()
    while stack:
        value, private = stack.pop()
        if isinstance(value, str):
            if private and value:
                found.add(value)
                cleaned = "".join(char for char in value if char >= " " and char != "\x7f")
                if cleaned:
                    found.add(cleaned)
        elif isinstance(value, (dict, list, tuple)):
            identity = (id(value), private)
            if identity in visited:
                continue
            visited.add(identity)
            if isinstance(value, dict):
                for key, item in value.items():
                    name = re.sub(r"[^a-z0-9]", "", key.casefold()) if isinstance(key, str) else ""
                    sensitive = (
                        private or name in ("key", "apikey", "fullkey", "keyvalue", "authorization", "mailbox")
                        or any(part in name for part in ("password", "passwd", "token", "secret", "credential"))
                    )
                    # api_key может быть публичной identity, но не полным строковым ключом.
                    stack.append((item, private or (sensitive and not (name == "apikey" and isinstance(item, dict)))))
            else:
                stack.extend((item, private) for item in value)
    return tuple(sorted(found, key=len, reverse=True))


def _safe_message(
    value: Any, row: dict | None = None, *, redactions: tuple[str, ...] = (), limit: int = 512,
) -> str | None:
    if not isinstance(value, str):
        return None
    message = "".join(char for char in value if char >= " " and char != "\x7f")
    for candidate in sorted(set(redactions) | set(_secret_values(row)), key=len, reverse=True):
        message = message.replace(candidate, "[скрыто]")
    message = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[ключ скрыт]", message)
    message = re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer [скрыто]", message)
    message = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[токен скрыт]", message)
    message = re.sub(
        r"(?i)\b(?:private|secret|cookie|access[_ -]?token|captcha[_ -]?token|session[_ -]?ref)[=: _-]+[^\s,;]+",
        "[скрыто]",
        message,
    )
    return message[:limit]


def _project(value: Any, schema: Any, redactions: tuple[str, ...]) -> Any:
    """Публичный DTO формируется заново: входные объекты никогда не возвращаются."""
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            return None
        return {name: _project(value.get(name), kind, redactions) for name, kind in schema.items()}
    if isinstance(schema, list):
        if not isinstance(value, list):
            return []
        return [item for raw in value for item in [_project(raw, schema[0], redactions)] if item is not None]
    if schema == "number":
        return _number(value)
    if schema in ("count", "id"):
        return _counter(value, positive=schema == "id")
    if schema == "bool":
        return value if type(value) is bool else None
    if schema == "enum" and type(value) is int:
        return _counter(value)
    return _safe_message(value, redactions=redactions)


def _report_slot(row: dict, name: str) -> dict:
    reports = row.get("reports")
    slot = reports.get(name) if isinstance(reports, dict) else None
    return slot if isinstance(slot, dict) else {}


def _usable_key(value: Any) -> bool:
    return (
        _full_key_text(value)
        and value == value.strip()
        and "*" not in value
        and "…" not in value
    )


def _saved_keys(row: dict) -> list[dict]:
    """Ключи снимка и созданные при автореге: без дублей и потери полного ключа."""
    slot = _report_slot(row, "keys")
    raw = slot.get("data")
    report_keys = (
        [dict(key) for key in raw if isinstance(key, dict)]
        if isinstance(raw, list) else []
    )
    created: list[dict] = []
    source = row.get("api_keys")
    if isinstance(source, list):
        for item in source:
            if (
                isinstance(item, dict)
                and _usable_key(item.get("key"))
                and isinstance(item.get("name"), str)
                and type(item.get("group_id")) is int
            ):
                created.append(dict(item))
    # Успешный снимок авторитетен: локальные ключи только уточняют его записи.
    strict = isinstance(raw, list) and not slot.get("error")
    merged: list[dict] = []
    by_id: dict[int, dict] = {}
    by_name: dict[tuple[str, int], dict] = {}

    def locate(key: dict) -> dict | None:
        key_id = key.get("id")
        if type(key_id) is int and key_id in by_id:
            return by_id[key_id]
        name, group_id = key.get("name"), key.get("group_id")
        if isinstance(name, str) and type(group_id) is int:
            return by_name.get((name, group_id))
        return None

    def register(key: dict) -> None:
        key_id = key.get("id")
        if type(key_id) is int and key_id not in by_id:
            by_id[key_id] = key
        name, group_id = key.get("name"), key.get("group_id")
        if isinstance(name, str) and type(group_id) is int and (name, group_id) not in by_name:
            by_name[(name, group_id)] = key

    def add(key: dict, *, append: bool) -> None:
        target = locate(key)
        if target is not None:
            if _usable_key(key.get("key")) and not _usable_key(target.get("key")):
                target.update(key)
            return
        if not append:
            return
        merged.append(key)
        register(key)

    for key in report_keys:
        add(key, append=True)
    for key in created:
        add(key, append=not strict)
    return merged


def _report_error(value: Any, redactions: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    return _safe_message(value, redactions=redactions) or "Источник отчёта сообщил об ошибке."


def public_reports(row: dict) -> dict:
    """Вернуть семь локальных снимков, вырезав полные ключи и неизвестные поля."""
    redactions = _secret_values(row)
    result = {}
    for name in REPORT_SLOTS:
        slot = _report_slot(row, name)
        raw = slot.get("data")
        data = None
        if name == "keys":
            saved = _saved_keys(row)
            data = [{**_project(key, _KEY, redactions),
                     "key_masked": _safe_message(_mask(key.get("key")), redactions=redactions)}
                    for key in saved] if saved else None
        elif name == "key_usage" and isinstance(raw, dict):
            stats = raw.get("stats")
            data = {"stats": {
                key: _project(item, {"today_actual_cost": "number", "total_actual_cost": "number"}, redactions)
                for key, item in (stats.items() if isinstance(stats, dict) else ())
                if isinstance(key, str) and key.isascii() and key.isdecimal() and not key.startswith("0")
                and isinstance(item, dict)
            }}
        elif name in _REPORT_SCHEMAS:
            data = _project(raw, _REPORT_SCHEMAS[name], redactions)
        result[name] = {
            "data": data,
            "checked_at": _safe_message(slot.get("checked_at"), redactions=redactions, limit=64),
            "attempted_at": _safe_message(slot.get("attempted_at"), redactions=redactions, limit=64),
            "error": _report_error(slot.get("error"), redactions),
        }
    return result


def _identity_redactions(redactions: tuple[str, ...], identity: Any) -> tuple[str, ...]:
    """Не скрывать публичную identity из-за совпадающих с ней частей mailbox."""
    if not isinstance(identity, str) or not identity:
        return redactions
    return tuple(value for value in redactions if value not in identity)


def _identity_text(value: Any, redactions: tuple[str, ...] = ()) -> str | None:
    """Санитайзер identity: control chars и только точные redactions, без regex."""
    if not isinstance(value, str):
        return None
    message = "".join(char for char in value if char >= " " and char != "\x7f")
    for candidate in sorted(set(redactions), key=len, reverse=True):
        if candidate:
            message = message.replace(candidate, "[скрыто]")
    return message[:512]


def _valid_name_prefix(value: Any) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= MAX_NAME_PREFIX
        and re.fullmatch(r"[A-Za-z0-9._-]+", value) is not None
        and all(unicodedata.category(char) not in ("Cc", "Cf", "Cs") for char in value)
    )


def _key_redactions(row: dict, token: Any = None, created: Any = None) -> tuple[str, ...]:
    sources: list[Any] = [row]
    if isinstance(token, str) and token:
        sources.append({"access_token": token})
    if created:
        sources.append(created)
    return _secret_values(*sources)


def public_account(row: dict) -> dict:
    redactions = _secret_values(row)
    # Email — публичная identity аккаунта. Части mailbox (local/domain/address)
    # не должны скрывать собственную строку списка; остальные поля редактируются полностью.
    email = _identity_text(
        row.get("email"), _identity_redactions(redactions, row.get("email")),
    ) or ""
    checkin = row.get("check_in")
    checkin = checkin if isinstance(checkin, dict) else {}
    visible = {}
    for name in ("enabled", "claimed_today"):
        if type(checkin.get(name)) is bool:
            visible[name] = checkin[name]
    for name in ("amount", "total_count", "total_amount"):
        value = _number(checkin.get(name))
        if value is not None:
            visible[name] = value
    labelled = [f"{name}: {message}" for name in REPORT_SLOTS
                for message in [_report_error(_report_slot(row, name).get("error"), redactions)]
                if message is not None]
    own_error = _report_error(row.get("reports_error"), redactions)
    if own_error:
        labelled.insert(0, own_error)
    lottery = _report_slot(row, "lottery").get("data")
    blind_box = _report_slot(row, "blind_box").get("data")
    return {
        "id": email, "email": email, "stage": _safe_message(row.get("stage"), redactions=redactions, limit=64),
        "balance": _number(row.get("balance")),
        "balance_checked_at": _safe_message(row.get("balance_checked_at"), redactions=redactions, limit=64),
        "balance_error": _safe_message(row.get("balance_error"), redactions=redactions),
        "check_in": visible,
        "check_in_checked_at": _safe_message(row.get("check_in_checked_at"), redactions=redactions, limit=64),
        "api_key_masked": _safe_message(_mask(row.get("api_key")), redactions=redactions),
        "last_error": _safe_message(row.get("last_error"), redactions=redactions),
        "lottery_tickets": _counter(lottery.get("available_tickets")) if isinstance(lottery, dict) else None,
        "blind_boxes": _counter(blind_box.get("available")) if isinstance(blind_box, dict) else None,
        "auto_lottery": row.get("auto_lottery") is True,
        "lottery_pending": row.get("lottery_pending") is not None and row.get("lottery_pending") is not False,
        "dashboard_checked_at": _safe_message(row.get("dashboard_checked_at"), redactions=redactions, limit=64),
        "reports_error": "; ".join(labelled) or None,
    }


def public_job(job: dict, *, items: bool = False) -> dict:
    result = {name: value for name, value in job.items() if name in JOB_FIELDS}
    mode = job.get("execution_mode")
    result["execution_mode"] = mode if mode in ("browser", "http") else "http"
    result["error"] = _safe_message(job.get("error"))
    if items:
        result["items"] = [
            {name: (_safe_message(value) if name == "error" else value)
             for name, value in row.items() if name in ITEM_FIELDS}
            for row in job.get("items", [])[:200] if isinstance(row, dict)
        ]
        result["has_more"] = bool(job.get("has_more")) or len(job.get("items", [])) > 200
    return result


def _valid_bulk_email(value: Any) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 512
        and re.fullmatch(r"[^\s\x00-\x1f\x7f@]+@[^\s\x00-\x1f\x7f@]+", value) is not None
    )


def _full_key_text(value: Any) -> bool:
    return (
        isinstance(value, str) and 0 < len(value) <= 512
        and all(char >= " " and char != "\x7f" for char in value)
    )


def _public_key_groups(value: Any) -> list[dict[str, Any]]:
    """Проверить и безопасно спроецировать группы, доступные для ключей."""
    if not isinstance(value, list):
        raise ApiError("Неизвестная структура списка групп.")
    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ApiError("Неизвестная структура списка групп.")
        group_id = _counter(item.get("id"), positive=True)
        name = _safe_message(item.get("name"), redactions=(), limit=128)
        if group_id is None or not name or group_id in seen:
            raise ApiError("Неизвестная структура списка групп.")
        seen.add(group_id)
        result.append({"id": group_id, "name": name})
    return result


def _created_key_row(value: Any, name: str, group_id: int) -> dict[str, Any] | None:
    """Оставить только безопасные поля явно созданного ключа."""
    if not isinstance(value, dict):
        return None
    key_id = _counter(value.get("id"), positive=True)
    key = value.get("key")
    if key_id is None or value.get("name") != name or value.get("group_id") != group_id:
        return None
    if not isinstance(key, str) or not key or len(key) > 512:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in key):
        return None
    result = {"id": key_id, "name": name, "group_id": group_id, "key": key}
    quota = value.get("quota")
    if type(quota) in (int, float) and math.isfinite(quota) and 0 <= quota <= MAX_QUOTA:
        result["quota"] = quota
    return result


def _public_browser_status(value: Any) -> dict[str, Any]:
    """Project manager runtime state to the four-field public contract."""
    source = value if isinstance(value, dict) else {}
    mode = source.get("execution_mode")
    status = source.get("status")
    active = source.get("active_contexts")
    return {
        "execution_mode": mode if mode in ("browser", "http") else "browser",
        "engine": "camoufox",
        "status": status if status in ("idle", "ready", "unavailable", "closed") else "unavailable",
        "active_contexts": active if type(active) is int and 0 <= active <= 8 else 0,
    }


def _usage_api_scope(manager: Any, account_id: str | None):
    """Use the manager lifecycle; nullcontext is only for injected legacy fakes."""
    scoped = getattr(manager, "api_scope", None)
    if callable(scoped):
        return scoped(account_id=account_id)
    factory = getattr(manager, "api_factory", None)
    if callable(factory):
        return nullcontext(factory())
    return None


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, handler, *, repo, manager):
        self.repo = repo
        self.manager = manager
        self.session_token = secrets.token_urlsafe(32)
        self.key_inflight: set[str] = set()
        self.key_inflight_lock = threading.Lock()
        super().__init__(address, handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    @staticmethod
    def _key_slot_name(email: str) -> str:
        return email.casefold()

    def acquire_key_slots(self, emails: list[str]) -> bool:
        keys = {self._key_slot_name(email) for email in emails if isinstance(email, str) and email}
        with self.key_inflight_lock:
            if self.key_inflight & keys:
                return False
            self.key_inflight |= keys
            return True

    def release_key_slots(self, emails: list[str]) -> None:
        keys = {self._key_slot_name(email) for email in emails if isinstance(email, str) and email}
        with self.key_inflight_lock:
            self.key_inflight -= keys

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    server_version = "XingchiLocal/2"

    def log_message(self, format, *args):
        # HTTP-журнал не должен сохранять адреса аккаунтов и параметры запросов.
        return

    def _reply(self, status: int, payload: Any, *, html: bool = False, nonce: str = "") -> None:
        data = payload.encode("utf-8") if html else json.dumps(
            payload, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            policy = (
                "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                "form-action 'self'; connect-src 'self'; img-src 'self' data:; "
                f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; font-src 'self'"
            )
            self.send_header("Content-Security-Policy", policy)
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _discard_body(self) -> None:
        """Дочитать тело перед ошибкой, иначе close с непрочитанным телом даёт RST."""
        if getattr(self, "_body_read", False):
            return
        if self.headers.get("Transfer-Encoding"):
            return
        raw_length = self.headers.get("Content-Length", "")
        if (
            not raw_length.isascii() or not raw_length.isdecimal()
            or len(raw_length) > 8
        ):
            return
        remaining = min(int(raw_length), MAX_BODY)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _error(self, status: int, message: str) -> None:
        self._discard_body()
        self._reply(status, {"error": message})

    def _guard(self, *, mutate: bool = False) -> bool:
        expected_host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get("Host") != expected_host:
            self._error(403, "Панель доступна только по своему локальному адресу.")
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site is not None and fetch_site not in ("same-origin", "none"):
            self._error(403, "Запрос с другого сайта отклонён.")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            self._error(403, "Источник запроса не совпадает с адресом панели.")
            return False
        if mutate:
            if origin != self.server.origin:
                self._error(403, "Сессия панели устарела. Обновите страницу.")
                return False
            token = self.headers.get("X-CSRF-Token", "")
            valid = isinstance(token, str) and token.isascii() and len(token) <= 256
            if valid:
                try:
                    valid = secrets.compare_digest(token, self.server.session_token)
                except TypeError:
                    valid = False
            if not valid:
                self._error(403, "Сессия панели устарела. Обновите страницу.")
                return False
        return True

    def _path(self):
        parts = urlsplit(self.path)
        if parts.scheme or parts.netloc or parts.fragment:
            raise ValueError("Некорректный адрес запроса.")
        query = parse_qs(parts.query, keep_blank_values=True, max_num_fields=10)
        if any(len(values) != 1 for values in query.values()):
            raise ValueError("Параметры запроса не должны повторяться.")
        return parts.path, {key: values[0] for key, values in query.items()}

    def _body(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Потоковая передача запроса не поддерживается.")
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("Ожидается запрос application/json.")
        raw_length = self.headers.get("Content-Length", "")
        if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 8:
            raise ValueError("Нужна корректная длина тела запроса.")
        length = int(raw_length)
        if not 0 < length <= MAX_BODY:
            raise ValueError("Размер запроса должен быть от 1 до 65536 байт.")
        raw = self.rfile.read(length)
        self._body_read = True
        if len(raw) != length:
            raise ValueError("Тело запроса получено не полностью.")
        try:
            body = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeError):
            raise ValueError("Нужен корректный JSON без NaN и Infinity.") from None
        if not isinstance(body, dict):
            raise ValueError("Тело запроса должно быть JSON-объектом.")
        return body

    def do_GET(self):
        self._body_read = False
        if not self._guard():
            return
        try:
            path, query = self._path()
            if path == "/":
                nonce = secrets.token_urlsafe(24)
                html = (HERE / "dashboard.html").read_text(encoding="utf-8")
                html = re.sub(r"<(script|style)\b", lambda match: match[0] + f' nonce="{nonce}"', html, flags=re.I)
                self._reply(200, html, html=True, nonce=nonce)
            elif path == "/api/session":
                self._reply(200, {"token": self.server.session_token})
            elif path == "/api/accounts":
                self._accounts(query)
            elif path == "/api/accounts/detail":
                self._only(query, {"email"})
                row = self._account(query)
                if row is not None:
                    self._reply(200, {"account": public_account(row), "reports": public_reports(row)})
            elif path == "/api/browser/status":
                status = getattr(self.server.manager, "browser_status", None)
                if not callable(status):
                    self._error(503, "Состояние browser runtime недоступно.")
                else:
                    self._reply(200, _public_browser_status(status()))
            elif path == "/api/jobs":
                self._reply(200, {"items": [public_job(job) for job in self.server.manager.jobs()]})
            elif re.fullmatch(r"/api/jobs/[A-Za-z0-9_-]{1,80}", path):
                self._reply(200, public_job(self.server.manager.status(path.rsplit("/", 1)[1]), items=True))
            else:
                self._error(404, "Страница не найдена.")
        except ValueError as exc:
            self._error(400, str(exc))
        except BrowserControlError as exc:
            self._error(503, _safe_message(str(exc)) or "Browser runtime недоступен.")
        except (AccountsError, FlowError, ApiError) as exc:
            self._error(409, _safe_message(str(exc)) or "Операция недоступна.")
        except (OSError, RuntimeError):
            self._error(503, "Не удалось прочитать состояние панели. Повторите запрос.")
        except Exception:
            self._error(500, "Внутренняя ошибка панели. Данные аккаунтов сохранены в хранилище.")

    def _accounts(self, query):
        if set(query) - {"q", "page", "page_size", "filter"}:
            raise ValueError("Неизвестные параметры списка аккаунтов.")
        try:
            page, size = int(query.get("page", "1")), int(query.get("page_size", "25"))
        except ValueError:
            raise ValueError("Номер страницы и размер должны быть числами.") from None
        if not 1 <= page <= 1000000 or not 1 <= size <= 100:
            raise ValueError("Размер страницы — от 1 до 100, номер страницы — положительный.")
        search = query.get("q", "").strip().casefold()
        mode = query.get("filter", "all")
        if len(search) > 512 or mode not in ("all", "complete", "pending", "error"):
            raise ValueError("Некорректный фильтр аккаунтов.")
        accounts = []
        for row in self.server.repo.accounts():
            visible = public_account(row)
            if search and search not in visible["email"].casefold():
                continue
            complete = visible["stage"] == "complete"
            if mode == "complete" and not complete:
                continue
            if mode == "pending" and complete:
                continue
            if mode == "error" and not any(visible[name] for name in ("last_error", "balance_error", "reports_error")):
                continue
            accounts.append(visible)
        start = (page - 1) * size
        self._reply(200, {"items": accounts[start:start + size], "total": len(accounts),
                          "page": page, "page_size": size})

    @staticmethod
    def _only(body, fields):
        if set(body) - set(fields):
            raise ValueError("Запрос содержит неизвестные поля.")

    def do_POST(self):
        self._body_read = False
        if not self._guard(mutate=True):
            return
        redactions = ()
        body = {}
        try:
            path, query = self._path()
            if query:
                raise ValueError("Действия не принимают параметры в адресе.")
            body = self._body()
            redactions = _secret_values({"captcha_token": body.get("captcha_token")})
            if path == "/api/jobs":
                self._start_job(body)
            elif path == "/api/accounts/key":
                self._key(body)
            elif path == "/api/accounts/key-groups":
                self._only(body, {"email"})
                self._key_groups(body.get("email"))
            elif path == "/api/accounts/keys/create":
                self._create_keys(body)
            elif path == "/api/accounts/keys/ensure":
                self._ensure_keys(body)
            elif path == "/api/accounts/keys/export":
                self._export_keys(body)
            elif path == "/api/accounts/preferences":
                self._preferences(body)
            elif path == "/api/accounts/usage":
                self._usage(body)
            elif re.fullmatch(r"/api/jobs/[A-Za-z0-9_-]{1,80}/(stop|resume)", path):
                job_id, action = path.split("/")[3:5]
                self._only(body, {"captcha_token"} if action == "resume" else set())
                if action == "stop":
                    self.server.manager.stop(job_id)
                    self._reply(200, {"id": job_id})
                else:
                    saved = self.server.manager.status(job_id)
                    saved_mode = saved.get("execution_mode") if isinstance(saved, dict) else None
                    mode = saved_mode if saved_mode in ("browser", "http") else "http"
                    if mode == "browser":
                        if "captcha_token" in body:
                            raise ValueError("Browser-задача не принимает ручной токен CAPTCHA.")
                        self.server.manager.resume(job_id)
                    else:
                        token = body.get("captcha_token")
                        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 16384):
                            raise ValueError("Некорректный токен CAPTCHA.")
                        if token is None:
                            self.server.manager.resume(job_id)
                        else:
                            self.server.manager.resume(job_id, captcha_token=token)
                    self._reply(202, {"id": job_id})
            else:
                self._error(404, "Действие не найдено.")
        except AccountDisabled:
            email = body.get("email") if isinstance(body, dict) else None
            row = self.server.repo.find(email) if isinstance(email, str) and email else None
            if row is not None:
                self._delete_disabled(row)
            else:
                self._error(410, ACCOUNT_DISABLED_MESSAGE)
        except ValueError as exc:
            self._error(400, _safe_message(str(exc), redactions=redactions) or "Некорректные параметры действия.")
        except BrowserControlError as exc:
            self._error(503, _safe_message(str(exc), redactions=redactions) or "Browser runtime недоступен.")
        except (AccountsError, FlowError, ApiError) as exc:
            self._error(409, _safe_message(str(exc), redactions=redactions) or "Операция недоступна.")
        except (OSError, RuntimeError):
            self._error(503, "Не удалось выполнить действие. Проверьте состояние задания перед повтором.")
        except Exception:
            self._error(500, "Ошибка выполнения действия. Обновите статус перед повтором.")

    def _account(self, values: dict) -> dict | None:
        email = values.get("email")
        if (
            not isinstance(email, str) or not 1 <= len(email) <= 512
            or not re.fullmatch(r"[^\s\x00-\x1f\x7f@]+@[^\s\x00-\x1f\x7f@]+", email)
        ):
            raise ValueError("Укажите корректный email аккаунта.")
        row = self.server.repo.find(email)
        if row is None:
            self._error(404, "Аккаунт не найден.")
        return row

    def _key(self, body: dict) -> None:
        self._only(body, {"email", "key_id"})
        if "key_id" not in body:
            raise ValueError("key_id обязателен.")
        if _counter(body.get("key_id"), positive=True) is None:
            raise ValueError("key_id должен быть положительным целым числом.")
        row = self._account(body)
        if row is None:
            return
        matches = [item for item in _saved_keys(row)
                   if type(item.get("id")) is int and item["id"] == body["key_id"]]
        if len(matches) != 1:
            self._error(404, "Сохранённый ключ этого аккаунта не найден.")
            return
        key = matches[0].get("key")
        if not _usable_key(key):
            self._error(404, "Полный ключ недоступен.")
            return
        self._reply(200, {"api_key": key})

    def _delete_disabled(self, row: dict, *, reply: bool = True) -> str:
        email = row.get("email")
        if isinstance(email, str) and email:
            self.server.repo.delete(email)
        if reply:
            self._error(410, ACCOUNT_DISABLED_MESSAGE)
        return ACCOUNT_DISABLED_MESSAGE

    def _key_groups(self, email: str | None) -> None:
        row = self._account({"email": email})
        if row is None:
            return
        scope = _usage_api_scope(self.server.manager, row.get("email"))
        if scope is None:
            self._error(503, "Список групп ключей недоступен: API панели не подключён.")
            return
        token = None
        try:
            with scope as api:
                token = api.login(row.get("email"), row.get("password"))
                if not isinstance(token, str) or not token:
                    raise ApiError("API не вернул токен авторизации.")
                groups = _public_key_groups(api.groups(token))
                self._reply(200, {"groups": groups})
        except AccountDisabled:
            self._delete_disabled(row)
        except BrowserControlError as exc:
            redactions = _key_redactions(row, token)
            self._error(503, _safe_message(str(exc), redactions=redactions) or "Browser runtime недоступен.")
        except (ApiError, FlowError) as exc:
            redactions = _key_redactions(row, token)
            self._error(409, _safe_message(str(exc), redactions=redactions) or "Не удалось прочитать группы ключей.")
        except (OSError, RuntimeError):
            self._error(503, "Не удалось прочитать группы ключей: runtime API недоступен.")
        except Exception:
            self._error(503, "Не удалось прочитать группы ключей: внутренняя ошибка API.")

    def _create_keys(self, body: dict) -> None:
        email = body.get("email") if isinstance(body, dict) else None
        if not _valid_bulk_email(email):
            self._create_keys_locked(body)
            return
        if not self.server.acquire_key_slots([email]):
            self._error(409, "Создание ключей для этого аккаунта уже выполняется.")
            return
        try:
            self._create_keys_locked(body)
        finally:
            self.server.release_key_slots([email])

    def _create_keys_locked(self, body: dict) -> None:
        self._only(body, {"email", "count", "group_id", "quota", "name_prefix"})
        count = body.get("count")
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("Количество ключей должно быть целым числом от 1 до 20.")
        group_id = body.get("group_id")
        if type(group_id) is not int or group_id <= 0:
            raise ValueError("group_id должен быть положительным целым числом.")
        quota = body.get("quota")
        if quota is None or quota == "":
            quota = None
        else:
            quota = _number(quota)
            if quota is None or quota > MAX_QUOTA:
                raise ValueError(
                    "Квота ключа должна быть конечным неотрицательным числом "
                    "не больше 1000000000."
                )
        prefix = body.get("name_prefix", "zcode")
        if not _valid_name_prefix(prefix):
            raise ValueError(
                "Префикс имени: 1–61 символ из A-Z, a-z, 0-9, точка, дефис или подчёркивание."
            )
        row = self._account(body)
        if row is None:
            return
        scope = _usage_api_scope(self.server.manager, row.get("email"))
        if scope is None:
            self._error(503, "Создание ключей недоступно: API панели не подключён.")
            return
        names = [f"{prefix}-{index}" for index in range(1, count + 1)]
        created: list[dict[str, Any]] = []
        token = None
        try:
            with scope as api:
                try:
                    token = api.login(row.get("email"), row.get("password"))
                    if not isinstance(token, str) or not token:
                        raise ApiError("API не вернул токен авторизации.")
                    groups = _public_key_groups(api.groups(token))
                except AccountDisabled:
                    self._delete_disabled(row)
                    return
                except BrowserControlError:
                    raise
                except (ApiError, FlowError) as exc:
                    redactions = _key_redactions(row, token, created)
                    self._error(409, _safe_message(str(exc), redactions=redactions)
                                or "Не удалось подготовить создание ключей.")
                    return
                except (OSError, RuntimeError):
                    self._error(503, "Не удалось подготовить создание ключей: runtime API недоступен.")
                    return
                except Exception:
                    self._error(503, "Не удалось подготовить создание ключей: внутренняя ошибка API.")
                    return
                if group_id not in {group["id"] for group in groups}:
                    self._error(400, "Выбранная группа недоступна для аккаунта.")
                    return
                try:
                    existing = api.keys(token)
                    if not isinstance(existing, list):
                        raise ApiError("Неизвестная структура списка ключей.")
                except AccountDisabled:
                    self._delete_disabled(row)
                    return
                except BrowserControlError:
                    raise
                except (ApiError, FlowError) as exc:
                    redactions = _key_redactions(row, token, created)
                    self._error(409, _safe_message(str(exc), redactions=redactions)
                                or "Не удалось прочитать существующие ключи.")
                    return
                except (OSError, RuntimeError):
                    self._error(503, "Не удалось прочитать существующие ключи: runtime API недоступен.")
                    return
                except Exception:
                    self._error(503, "Не удалось прочитать существующие ключи: внутренняя ошибка API.")
                    return
                existing_names = {
                    item.get("name") for item in existing
                    if isinstance(item, dict) and isinstance(item.get("name"), str)
                }
                conflicts = [name for name in names if name in existing_names]
                if conflicts:
                    shown = ", ".join(conflicts[:5])
                    suffix = " и другие" if len(conflicts) > 5 else ""
                    self._error(409, f"Ключи с такими именами уже существуют: {shown}{suffix}.")
                    return
                for name in names:
                    try:
                        latest = api.keys(token)
                        if not isinstance(latest, list):
                            raise ApiError("Неизвестная структура списка ключей.")
                        latest_names = {
                            item.get("name") for item in latest
                            if isinstance(item, dict) and isinstance(item.get("name"), str)
                        }
                        if name in latest_names:
                            message = f"Ключ с именем {name} уже существует."
                            if created:
                                self._reply(200, {
                                    "email": row.get("email"),
                                    "created": created,
                                    "error": message,
                                    "uncertain": False,
                                })
                                return
                            self._error(409, message)
                            return
                        if quota is None:
                            value = api.create_key(token, name, group_id)
                        else:
                            value = api.create_key(token, name, group_id, quota=quota)
                        safe = _created_key_row(value, name, group_id)
                        if safe is None:
                            raise ApiError("Сервер не вернул полный созданный ключ.", uncertain=True)
                        created.append(safe)
                    except AccountDisabled:
                        self._delete_disabled(row)
                        return
                    except BrowserControlError as exc:
                        if created:
                            redactions = _key_redactions(row, token, created)
                            self._reply(200, {
                                "email": row.get("email"),
                                "created": created,
                                "error": _safe_message(str(exc), redactions=redactions)
                                         or "Browser runtime недоступен.",
                                "uncertain": True,
                            })
                            return
                        raise
                    except (ApiError, FlowError) as exc:
                        redactions = _key_redactions(row, token, created)
                        self._reply(200, {
                            "email": row.get("email"),
                            "created": created,
                            "error": _safe_message(str(exc), redactions=redactions)
                                     or "Не удалось создать ключ.",
                            "uncertain": bool(getattr(exc, "uncertain", False)),
                        })
                        return
                    except (OSError, RuntimeError):
                        redactions = _key_redactions(row, token, created)
                        self._reply(200, {
                            "email": row.get("email"),
                            "created": created,
                            "error": _safe_message(
                                "Создание ключа прервано: runtime API недоступен.",
                                redactions=redactions,
                            ),
                            "uncertain": True,
                        })
                        return
                    except Exception:
                        redactions = _key_redactions(row, token, created)
                        self._reply(200, {
                            "email": row.get("email"),
                            "created": created,
                            "error": _safe_message(
                                "Создание ключа прервано: внутренняя ошибка API.",
                                redactions=redactions,
                            ),
                            "uncertain": True,
                        })
                        return
            self._reply(200, {
                "email": row.get("email"),
                "created": created,
                "error": None,
                "uncertain": False,
            })
        except AccountDisabled:
            self._delete_disabled(row)
        except BrowserControlError as exc:
            redactions = _key_redactions(row, token, created)
            self._error(503, _safe_message(str(exc), redactions=redactions) or "Browser runtime недоступен.")
        except (OSError, RuntimeError):
            self._error(503, "Не удалось создать ключи: runtime API недоступен.")
        except Exception:
            self._error(503, "Не удалось создать ключи: внутренняя ошибка API.")

    def _bulk_targets(self, body: dict, *, ensure: bool):
        fields = {"emails", "all", "source"}
        if ensure:
            fields |= {"group_id", "quota", "name_prefix"}
        self._only(body, fields)
        source = body.get("source", "local")
        if source not in ("local", "site"):
            raise ValueError("source должен быть local или site.")
        emails = body.get("emails")
        all_flag = body.get("all", False)
        if type(all_flag) is not bool:
            raise ValueError("all должен быть логическим значением.")
        if emails is not None:
            if not isinstance(emails, list):
                raise ValueError("emails должен быть списком адресов.")
            if any(not _valid_bulk_email(email) for email in emails):
                raise ValueError("Укажите корректные email аккаунтов.")
        group_id = None
        quota = None
        prefix = "zcode"
        if ensure:
            if "group_id" in body:
                group_id = body["group_id"]
                if type(group_id) is not int or group_id <= 0:
                    raise ValueError("group_id должен быть положительным целым числом.")
            if "quota" in body:
                raw_quota = body["quota"]
                if raw_quota is None or raw_quota == "":
                    quota = None
                else:
                    quota = _number(raw_quota)
                    if quota is None or quota > MAX_QUOTA:
                        raise ValueError(
                            "Квота ключа должна быть конечным неотрицательным числом "
                            "не больше 1000000000."
                        )
            if "name_prefix" in body:
                prefix = body["name_prefix"]
                if not _valid_name_prefix(prefix):
                    raise ValueError(
                        "Префикс имени: 1–61 символ из A-Z, a-z, 0-9, "
                        "точка, дефис или подчёркивание."
                    )
        selected = list(dict.fromkeys(emails or []))
        targets: list[tuple[str, dict | None]] = []
        if all_flag or not selected:
            for row in self.server.repo.accounts():
                if isinstance(row, dict) and isinstance(row.get("email"), str) and row["email"]:
                    targets.append((row["email"], row))
        else:
            for email in selected:
                row = self.server.repo.find(email)
                canonical = row.get("email") if isinstance(row, dict) else None
                targets.append((canonical if isinstance(canonical, str) and canonical else email, row))
        return targets, group_id, quota, prefix, source

    @staticmethod
    def _bulk_error(exc: BaseException, row: dict | None, token: Any = None,
                    created: Any = None) -> str:
        redactions = _key_redactions(row, token, created)
        return _safe_message(str(exc), redactions=redactions) or "Не удалось обработать аккаунт."

    @staticmethod
    def _full_key_record(key: Any) -> dict | None:
        if not isinstance(key, dict):
            return None
        key_id = _counter(key.get("id"), positive=True)
        name = key.get("name")
        group_id = key.get("group_id")
        if key_id is None or (name is not None and not isinstance(name, str)):
            return None
        if group_id is not None and (type(group_id) is not int or group_id <= 0):
            return None
        if not _usable_key(key.get("key")):
            return None
        return key

    @staticmethod
    def _primary_key_record(row: dict) -> dict | None:
        key = row.get("api_key")
        if not _usable_key(key):
            return None
        name = row.get("api_key_name")
        return {
            "email": row.get("email"), "key_id": None,
            "name": name if isinstance(name, str) and name else "primary",
            "group_id": None, "quota": None, "quota_used": None,
            "status": "active", "key": key,
        }

    def _choose_reused(self, row: dict, full: list[dict], group_id: int | None) -> dict:
        saved = row.get("api_key")
        pools: list[list[dict]] = []
        if group_id is not None:
            pools.append([key for key in full if key.get("group_id") == group_id])
        pools.append(full)
        chosen = None
        for pool in pools:
            if not pool:
                continue
            if isinstance(saved, str) and saved:
                match = next((
                    key for key in pool
                    if key.get("key") == saved and key.get("status") == "active"
                ), None)
                if match is not None:
                    chosen = match
                    break
            match = next((key for key in pool if key.get("status") == "active"), None)
            if match is not None:
                chosen = match
                break
        if chosen is None:
            raise ApiError("Нет активного ключа с полным значением.")
        return {
            "email": row.get("email"), "key_id": chosen.get("id"), "name": chosen.get("name"),
            "group_id": chosen.get("group_id"), "quota": _number(chosen.get("quota")),
            "created": False, "key": chosen.get("key"),
        }

    def _ensure_one(self, api, token: str, row: dict, keys: list, group_id: int | None,
                    quota: int | float | None, prefix: str) -> dict:
        full = [key for key in keys if self._full_key_record(key) is not None]
        if full:
            return self._choose_reused(row, full, group_id)
        if keys:
            raise ApiError("У аккаунта есть ключи, но нет полного активного ключа.")
        if group_id is None:
            raise ApiError("Для создания ключа укажите группу.")
        latest = api.keys(token)
        if not isinstance(latest, list):
            raise ApiError("Неизвестная структура списка ключей.")
        latest_full = [key for key in latest if self._full_key_record(key) is not None]
        if latest_full:
            return self._choose_reused(row, latest_full, group_id)
        if latest:
            raise ApiError("У аккаунта есть ключи, но нет полного активного ключа.")
        name = f"{prefix}-1"
        if quota is None:
            created = api.create_key(token, name, group_id)
        else:
            created = api.create_key(token, name, group_id, quota=quota)
        safe = _created_key_row(created, name, group_id)
        if safe is None:
            raise ApiError("Сервер не вернул полный созданный ключ.", uncertain=True)
        return {
            "email": row.get("email"), "key_id": safe["id"], "name": safe["name"],
            "group_id": safe["group_id"], "quota": safe.get("quota", quota),
            "created": True, "key": safe["key"],
        }

    def _ensure_keys(self, body: dict) -> None:
        targets, group_id, quota, prefix, source = self._bulk_targets(body, ensure=True)
        emails = [email for email, _ in targets]
        if not self.server.acquire_key_slots(emails):
            self._error(409, "Создание ключей для одного из аккаунтов уже выполняется.")
            return
        try:
            self._ensure_keys_locked(targets, group_id, quota, prefix, source)
        finally:
            self.server.release_key_slots(emails)

    def _ensure_keys_locked(self, targets: list[tuple[str, dict | None]], group_id: int | None,
                            quota: int | float | None, prefix: str, source: str) -> None:
        summary = {"total": len(targets), "created": 0, "reused": 0, "failed": 0}
        errors: list[dict[str, str]] = []
        lines: list[str] = []
        created_records: list[dict] = []
        for email, row in targets:
            if row is None:
                summary["failed"] += 1
                errors.append({"email": email, "error": "Аккаунт не найден."})
                continue
            if source == "local":
                try:
                    local_full = [key for key in _saved_keys(row)
                                  if self._full_key_record(key) is not None]
                    if local_full:
                        record = self._choose_reused(row, local_full, group_id)
                        lines.append(json.dumps(
                            record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                        summary["reused"] += 1
                        created_records.append(record)
                        continue
                    primary = self._primary_key_record(row)
                    if primary is not None:
                        record = {
                            "email": primary.get("email"), "key_id": primary.get("key_id"),
                            "name": primary.get("name"), "group_id": primary.get("group_id"),
                            "quota": primary.get("quota"), "created": False, "key": primary.get("key"),
                        }
                        lines.append(json.dumps(
                            record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                        summary["reused"] += 1
                        created_records.append(record)
                        continue
                except Exception as exc:
                    summary["failed"] += 1
                    errors.append({
                        "email": row.get("email"),
                        "error": self._bulk_error(exc, row, None, created_records),
                    })
                    continue
            token = None
            try:
                scope = _usage_api_scope(self.server.manager, row.get("email"))
                if scope is None:
                    raise ApiError("API панели не подключён.")
                with scope as api:
                    token = api.login(row.get("email"), row.get("password"))
                    if not isinstance(token, str) or not token:
                        raise ApiError("API не вернул токен авторизации.")
                    keys = api.keys(token)
                    if not isinstance(keys, list):
                        raise ApiError("Неизвестная структура списка ключей.")
                    record = self._ensure_one(api, token, row, keys, group_id, quota, prefix)
                lines.append(json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                summary["created" if record["created"] else "reused"] += 1
                created_records.append(record)
            except AccountDisabled:
                self._delete_disabled(row, reply=False)
                summary["failed"] += 1
                errors.append({"email": row.get("email"), "error": ACCOUNT_DISABLED_MESSAGE})
            except BrowserControlError as exc:
                summary["failed"] += 1
                errors.append({
                    "email": row.get("email"),
                    "error": self._bulk_error(exc, row, token, created_records),
                })
            except Exception as exc:
                summary["failed"] += 1
                errors.append({
                    "email": row.get("email"),
                    "error": self._bulk_error(exc, row, token, created_records),
                })
        self._reply(200, {"jsonl": "\n".join(lines), "summary": summary, "errors": errors})

    @staticmethod
    def _export_records(row: dict, keys: list) -> list[dict]:
        records = []
        for key in keys:
            if not isinstance(key, dict):
                continue
            key_id = _counter(key.get("id"), positive=True)
            name = key.get("name")
            group_id = key.get("group_id")
            if key_id is None or (name is not None and not isinstance(name, str)):
                continue
            if group_id is not None and (type(group_id) is not int or group_id <= 0):
                continue
            if not _usable_key(key.get("key")):
                continue
            records.append({
                "email": row.get("email"), "key_id": key_id, "name": name if isinstance(name, str) else "",
                "group_id": group_id, "quota": _number(key.get("quota")),
                "quota_used": _number(key.get("quota_used")),
                "status": key.get("status") if isinstance(key.get("status"), str) else None,
                "key": key.get("key"),
            })
        return records

    def _export_keys(self, body: dict) -> None:
        targets, _, _, _, source = self._bulk_targets(body, ensure=False)
        summary = {"accounts": len(targets), "keys": 0, "failed": 0}
        errors: list[dict[str, str]] = []
        lines: list[str] = []
        for email, row in targets:
            if row is None:
                summary["failed"] += 1
                errors.append({"email": email, "error": "Аккаунт не найден."})
                continue
            if source == "local":
                records = self._export_records(row, _saved_keys(row))
                primary = self._primary_key_record(row)
                if primary is not None and all(
                    record.get("key") != primary["key"] for record in records
                ):
                    records.append(primary)
                if not records:
                    summary["failed"] += 1
                    errors.append({
                        "email": row.get("email"),
                        "error": "В сохранённом снимке нет полного ключа.",
                    })
                    continue
                for record in records:
                    lines.append(json.dumps(
                        record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                    summary["keys"] += 1
                continue
            token = None
            try:
                scope = _usage_api_scope(self.server.manager, row.get("email"))
                if scope is None:
                    raise ApiError("API панели не подключён.")
                with scope as api:
                    token = api.login(row.get("email"), row.get("password"))
                    if not isinstance(token, str) or not token:
                        raise ApiError("API не вернул токен авторизации.")
                    keys = api.keys(token)
                    if not isinstance(keys, list):
                        raise ApiError("Неизвестная структура списка ключей.")
                    records = self._export_records(row, keys)
                for record in records:
                    lines.append(json.dumps(
                        record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                    summary["keys"] += 1
            except AccountDisabled:
                self._delete_disabled(row, reply=False)
                summary["failed"] += 1
                errors.append({"email": row.get("email"), "error": ACCOUNT_DISABLED_MESSAGE})
            except BrowserControlError as exc:
                summary["failed"] += 1
                errors.append({
                    "email": row.get("email"),
                    "error": self._bulk_error(exc, row, token),
                })
            except Exception as exc:
                summary["failed"] += 1
                errors.append({
                    "email": row.get("email"),
                    "error": self._bulk_error(exc, row, token),
                })
        self._reply(200, {"jsonl": "\n".join(lines), "summary": summary, "errors": errors})

    def _preferences(self, body: dict) -> None:
        self._only(body, {"email", "auto_lottery"})
        if type(body.get("auto_lottery")) is not bool:
            raise ValueError("auto_lottery должен быть логическим значением.")
        row = self._account(body)
        if row is not None:
            updated = self.server.repo.update(row["email"], auto_lottery=body["auto_lottery"])
            self._reply(200, {"account": public_account(updated)})

    def _usage_filters(self, body: dict) -> dict:
        self._only(body, _USAGE_FIELDS)
        dates = []
        for name in ("start_date", "end_date"):
            value = body.get(name)
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Даты должны иметь формат ISO YYYY-MM-DD.")
            try:
                dates.append(date.fromisoformat(value))
            except ValueError:
                raise ValueError("Укажите корректные календарные даты.") from None
        days = (dates[1] - dates[0]).days
        if not 0 <= days <= 93:
            raise ValueError("Конец периода должен быть не раньше начала; период — не более 93 дней.")
        result = {"start_date": body["start_date"], "end_date": body["end_date"], "timezone": "UTC"}
        for name, default, maximum in (("page", 1, 1000000), ("page_size", 25, 100)):
            value = body.get(name, default)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} должен быть целым числом от 1 до {maximum}.")
            result[name] = value
        for name in ("api_key_id", "group_id"):
            if name in body:
                if _counter(body[name], positive=True) is None:
                    raise ValueError(f"{name} должен быть положительным целым числом.")
                result[name] = body[name]
        if "model" in body:
            model = body["model"]
            if (
                not isinstance(model, str) or not model.strip() or len(model) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in model)
            ):
                raise ValueError("model должен быть непустой строкой до 256 символов без управляющих знаков.")
            result["model"] = model
        for name, allowed in (
            ("request_type", ("sync", "stream", "ws_v2", "live")),
            ("billing_mode", ("token", "per_request", "image", "video")),
            ("timezone", ("UTC",)),
        ):
            if name in body:
                if not isinstance(body[name], str) or body[name] not in allowed:
                    raise ValueError(f"Некорректный параметр {name}.")
                result[name] = body[name]
        if "billing_type" in body:
            if type(body["billing_type"]) is not int or body["billing_type"] not in (0, 1):
                raise ValueError("billing_type должен быть целым числом 0 или 1.")
            result["billing_type"] = body["billing_type"]
        return result

    def _usage(self, body: dict) -> None:
        filters = self._usage_filters(body)
        row = self._account(body)
        if row is None:
            return
        if "api_key_id" in filters:
            matches = [item for item in _saved_keys(row)
                       if type(item.get("id")) is int and item["id"] == filters["api_key_id"]]
            if len(matches) != 1:
                self._error(404, "Сохранённый ключ этого аккаунта не найден.")
                return
        scope = _usage_api_scope(self.server.manager, row.get("email"))
        if scope is None:
            self._error(503, "Чтение usage недоступно: API панели не подключён.")
            return
        try:
            with scope as api:
                try:
                    token = api.login(row.get("email"), row.get("password"))
                    if not isinstance(token, str) or not token:
                        raise ApiError("API не вернул токен авторизации.")
                except AccountDisabled:
                    self._delete_disabled(row)
                    return
                except BrowserControlError:
                    raise
                except (ApiError, FlowError) as exc:
                    message = _safe_message(str(exc), row) or "Не удалось войти в аккаунт для чтения usage."
                    self._error(409, message)
                    return
                except Exception:
                    self._error(503, "Не удалось авторизоваться для чтения usage: внутренняя ошибка API.")
                    return
                common = {key: value for key, value in filters.items() if key not in ("page", "page_size")}
                request_type = filters.get("request_type")
                if request_type in ("sync", "stream", "ws_v2"):
                    common["stream"] = request_type != "sync"
                requests = (
                    ("usage", "usage", {**common, "page": filters["page"], "page_size": filters["page_size"]}),
                    ("stats", "usage_stats", common),
                    ("trend", "usage_trend", {**common, "granularity": "day"}),
                    ("models", "usage_models", {**common, "model_source": "requested"}),
                    ("groups", "usage_snapshot", {**common, "include_trend": False,
                                                     "include_model_stats": False, "include_group_stats": True}),
                )
                raw_results = {}
                failures = {}
                redaction_sources = [row, {"access_token": token}]
                for name, method_name, params in requests:
                    try:
                        value = getattr(api, method_name)(token, **params)
                        redaction_sources.append(value)
                        if not isinstance(value, dict) or (name != "stats" and not isinstance(
                            value.get("items" if name == "usage" else name), list,
                        )):
                            raise ApiError("Источник вернул некорректную структуру отчёта.")
                        raw_results[name] = value
                    except AccountDisabled:
                        raise
                    except BrowserControlError:
                        raise
                    except (ApiError, FlowError) as exc:
                        failures[name] = str(exc)
                    except Exception:
                        failures[name] = "Не удалось прочитать источник отчёта: внутренняя ошибка API."
                redactions = _secret_values(redaction_sources)
                identity_redactions = _identity_redactions(redactions, row.get("email"))
                usage = raw_results.get("usage", {})
                result = {
                    "email": _identity_text(row.get("email"), identity_redactions),
                    "filters": {key: (_safe_message(value, redactions=redactions) if isinstance(value, str) else value)
                                for key, value in filters.items()},
                    "usage": {
                        "items": _project(usage.get("items"), [_USAGE], redactions),
                        "total": _counter(usage.get("total")),
                        "page": filters["page"], "page_size": filters["page_size"],
                    },
                    "stats": _project(raw_results.get("stats"), _USAGE_STATS, redactions),
                    "trend": _project(raw_results.get("trend", {}).get("trend"), [_TREND], redactions),
                    "models": _project(raw_results.get("models", {}).get("models"), [_MODELS], redactions),
                    "groups": _project(raw_results.get("groups", {}).get("groups"), [_GROUP_STATS], redactions),
                    "errors": {name: _safe_message(message, redactions=redactions) or "Источник отчёта недоступен."
                               for name, message in failures.items()},
                    "checked_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                }
                self._reply(200, result)
        except AccountDisabled:
            self._delete_disabled(row)
        except BrowserControlError:
            raise
        except (OSError, RuntimeError):
            self._error(503, "Не удалось прочитать usage: runtime API недоступен.")
        except Exception:
            self._error(503, "Не удалось прочитать usage: внутренняя ошибка API.")

    def _start_job(self, body):
        self._only(body, {"kind", "count", "workers", "interval", "max_attempts", "mail_name", "emails", "key_name", "group_name", "captcha_token", "execution_mode"})
        kind = body.get("kind")
        if kind not in ("register", "checkin", "refresh", "lottery"):
            raise ValueError("Неизвестный тип задания.")
        mode = body.get("execution_mode", "browser")
        if mode not in ("browser", "http"):
            raise ValueError("Режим исполнения должен быть browser или http.")
        for name, minimum, maximum in (("count", 1, 100000), ("workers", 1, 8), ("max_attempts", 1, 10)):
            value = body.get(name, 1 if name != "max_attempts" else 3)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Параметр {name} должен быть от {minimum} до {maximum}.")
        interval = body.get("interval", 1.0)
        if type(interval) not in (int, float) or not math.isfinite(interval) or not 0 <= interval <= 86400:
            raise ValueError("Интервал должен быть от 0 до 86400 секунд.")
        if body.get("mail_name", "tinyhost") not in ("mailtm", "tinyhost"):
            raise ValueError("Неизвестный почтовый провайдер.")
        emails = body.get("emails")
        if emails is not None and (
            not isinstance(emails, list) or not emails
            or any(not isinstance(email, str) or not email or len(email) > 512 for email in emails)
        ):
            raise ValueError("Укажите непустой список email аккаунтов.")
        if kind == "register" and emails is not None:
            raise ValueError("Для регистрации задайте количество новых аккаунтов.")
        for name in ("key_name", "group_name"):
            if name in body and (not isinstance(body[name], str) or not body[name].strip() or len(body[name]) > 128):
                raise ValueError("Имя ключа и группа должны быть непустыми строками до 128 символов.")
        token = body.get("captcha_token")
        if mode == "browser" and "captcha_token" in body:
            raise ValueError("Browser-задача не принимает ручной токен CAPTCHA.")
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 16384):
            raise ValueError("Некорректный токен CAPTCHA.")
        options = {key: value for key, value in body.items() if key != "kind"}
        self._reply(202, {"id": self.server.manager.start(kind, **options)})


def create_server(repo, *, manager=None, host="127.0.0.1", port=8765) -> DashboardServer:
    if host != "127.0.0.1":
        raise ValueError("Панель может слушать только 127.0.0.1.")
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("Порт должен быть от 0 до 65535.")
    if manager is None:
        from xingchi_jobs import JobManager
        manager = JobManager(repo)
    return DashboardServer((host, port), Handler, repo=repo, manager=manager)


def serve(repo, *, port=8765, open_browser=False):
    server = create_server(repo, port=port)
    print(f"Панель аккаунтов: {server.origin}", flush=True)
    if open_browser:
        webbrowser.open(server.origin)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("Останавливаю панель и сохраняю задания…", flush=True)
    finally:
        server.manager.close()
        server.server_close()
