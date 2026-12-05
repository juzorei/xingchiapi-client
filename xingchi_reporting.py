"""Независимые report-снимки и fail-closed розыгрыш уже заработанных tickets."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from xingchi_browser_errors import BrowserControlError
from xingchi_flow import FlowError
from xingchi_http import AccountDisabled, ApiError
from xingchi_repository import RepositoryError, utc_now

REPORT_SLOTS = (
    "stats",
    "dedicated",
    "welfare",
    "lottery",
    "blind_box",
    "keys",
    "key_usage",
)
REWARD_SLOTS = ("dedicated", "welfare", "lottery", "blind_box")
_METHODS = {
    "stats": "dashboard_stats",
    "dedicated": "dedicated_balance",
    "welfare": "welfare",
    "lottery": "lottery_status",
    "blind_box": "blind_box_status",
    "keys": "keys",
    "key_usage": "key_usage",
}
_BATCHES = (
    ("stats", "dedicated", "welfare"),
    ("lottery", "blind_box"),
    ("keys", "key_usage"),
)
_STATS_NUMBERS = (
    "total_requests",
    "today_requests",
    "total_tokens",
    "today_tokens",
    "total_actual_cost",
    "today_actual_cost",
    "total_cost",
    "today_cost",
    "rpm",
    "tpm",
    "average_duration_ms",
)
_UNCONFIRMED = "Результат розыгрыша неизвестен; повторная отправка запрещена до сверки."
_DISABLED_NOTE = "Аккаунт отключён на сайте и удалён из панели."
_BEIJING = timezone(timedelta(hours=8))


class ReportStore(Protocol):
    """Checkpoint не должен возвращаться до durable сохранения полного снимка."""

    def load(self) -> dict[str, Any]: ...
    def append(self, full_state: dict[str, Any]) -> None: ...


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, AccountDisabled):
        return _DISABLED_NOTE
    if isinstance(exc, AttributeError):
        return "Метод чтения этого источника недоступен."
    if (
        isinstance(exc, ApiError)
        and type(exc.status) is int
        and 100 <= exc.status <= 599
    ):
        return f"API отклонил запрос (HTTP {exc.status})."
    if isinstance(exc, FlowError):
        return "Источник вернул некорректные или неполные данные."
    return "Не удалось прочитать источник; последний успешный снимок сохранён."


def _must_propagate(exc: Exception) -> bool:
    if isinstance(exc, (BrowserControlError, AccountDisabled)):
        return True
    return isinstance(exc, RepositoryError) or (
        isinstance(exc, ApiError) and (
            exc.status == 403
            or exc.code in ("JOB_STOPPED", "CAPTCHA_REQUIRED", "TURNSTILE_VERIFICATION_FAILED")
        )
    )


def _number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _counter(value: Any) -> bool:
    return type(value) is int and value >= 0


def _snapshot(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, allow_nan=False, ensure_ascii=False))
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise FlowError("Источник вернул некорректный JSON-снимок.") from None


def _validate(name: str, value: Any) -> Any:
    if name == "keys":
        valid = isinstance(value, list) and all(
            isinstance(item, dict) and _counter(item.get("id")) for item in value
        )
    else:
        valid = isinstance(value, dict)
        if valid and name == "stats":
            valid = _number(value.get("total_requests")) and all(
                _number(value[key]) for key in _STATS_NUMBERS if key in value
            )
        elif valid and name in ("lottery", "blind_box"):
            valid = type(value.get("enabled")) is bool
            count = "available_tickets" if name == "lottery" else "available"
            valid = valid and (not value["enabled"] or _counter(value.get(count)))
            if valid and name == "lottery":
                valid = all(
                    value.get(key) is None or _counter(value[key])
                    for key in (
                        "used_tickets",
                        "total_tickets",
                        "daily_limit",
                        "draws_today",
                        "remaining_today",
                    )
                )
        elif valid and name == "welfare":
            valid = isinstance(value.get("rebate"), dict)
        elif valid and name == "key_usage":
            stats = value.get("stats")
            valid = isinstance(stats, dict) and all(
                isinstance(item, dict)
                and all(
                    _number(item[key])
                    for key in ("today_actual_cost", "total_actual_cost")
                    if key in item
                )
                for item in stats.values()
            )
    if not valid:
        raise FlowError("Источник вернул некорректные или неполные данные.")
    return _snapshot(value)


def _draw_ids(status: dict[str, Any]) -> list[str] | None:
    draws = status.get("recent_draws")
    if not isinstance(draws, list):
        return None
    result = []
    for draw in draws:
        value = draw.get("id") if isinstance(draw, dict) else None
        if type(value) is int or (isinstance(value, str) and value):
            result.append(str(value))
        else:
            return None
    return result


def _confirmed(pending: dict[str, Any], status: dict[str, Any]) -> bool:
    before = pending.get("before")
    used = before.get("used_tickets") if isinstance(before, dict) else None
    current = status.get("used_tickets")
    reset = pending.get("reset_at")
    if (
        isinstance(reset, str)
        and reset
        and reset == status.get("reset_at")
        and _counter(used)
        and _counter(current)
        and current > used
    ):
        return True
    known = pending.get("known_draw_ids")
    current_ids = _draw_ids(status)
    return (
        isinstance(known, list)
        and all(isinstance(item, str) for item in known)
        and current_ids is not None
        and bool(set(current_ids) - set(known))
    )


class ReportingRunner:
    """Собрать отчёты и безопасно расходовать только имеющиеся earned tickets.

    ``collect`` фиксирует независимые снимки между тремя группами чтений.
    ``run_lottery`` использует только свежий lottery-слот этого экземпляра.
    ``reserve_draw`` резервирует общий durable бюджет задания перед каждым POST.
    """

    def __init__(
        self,
        api: Any,
        store: ReportStore,
        *,
        error_formatter: Callable[[Exception], str] = _safe_error,
        reserve_draw: Callable[[], bool] | None = None,
        item_id: str | None = None,
    ) -> None:
        self.api = api
        self.store = store
        self.error_formatter = error_formatter
        self.reserve_draw = reserve_draw
        self.item_id = item_id
        self._lottery_fresh = False

    def collect(
        self,
        state: dict[str, Any],
        token: str,
        *,
        balance: bool = False,
        slots: Sequence[str] = REPORT_SLOTS,
    ) -> dict[str, Any]:
        """Обновить выбранные источники; ошибка одного чтения не стирает его snapshot."""
        if any(name not in REPORT_SLOTS for name in slots):
            raise FlowError("Неизвестный источник отчёта.")
        old = state.get("reports")
        old = old if isinstance(old, dict) else {}
        state["reports"] = {
            name: {
                "data": slot.get("data"),
                "checked_at": slot.get("checked_at"),
                "attempted_at": slot.get("attempted_at"),
                "error": slot.get("error"),
            }
            for name in REPORT_SLOTS
            for slot in [old.get(name) if isinstance(old.get(name), dict) else {}]
        }
        state.setdefault("auto_lottery", False)
        state.setdefault("lottery_pending", None)
        if balance:
            self._balance(state, token)
        batches = [tuple(name for name in batch if name in slots) for batch in _BATCHES]
        batches = [batch for batch in batches if batch]
        for index, batch in enumerate(batches):
            for name in batch:
                self._read(state, token, name)
            if index == len(batches) - 1:
                state["dashboard_checked_at"] = utc_now()
            self.store.append(state)
        return state

    def _read(self, state: dict[str, Any], token: str, name: str) -> None:
        slot = state["reports"][name]
        slot["attempted_at"] = utc_now()
        if name == "lottery":
            self._lottery_fresh = False
        try:
            method = getattr(self.api, _METHODS[name])
            if not callable(method):
                raise AttributeError("Метод источника недоступен.")  # noqa: TRY004
            if name == "key_usage":
                keys = state["reports"]["keys"]
                if keys["error"] or not isinstance(keys["data"], list):
                    raise FlowError(
                        "Нельзя прочитать usage без актуального списка ключей."
                    )
                ids = [item["id"] for item in keys["data"]]
                data = method(token, ids)
            else:
                data = method(token)
            data = _validate(name, data)
        except Exception as exc:
            if _must_propagate(exc):
                raise
            slot["error"] = self.error_formatter(exc)
        else:
            slot.update(data=data, checked_at=utc_now(), error=None)
            if name == "lottery":
                self._lottery_fresh = True

    def _balance(self, state: dict[str, Any], token: str) -> None:
        try:
            profile = self.api.me(token)
            value = profile.get("balance") if isinstance(profile, dict) else None
            if not _number(value):
                raise FlowError("API не вернул конечное числовое значение balance.")
        except Exception as exc:
            if _must_propagate(exc):
                raise
            state["balance_error"] = self.error_formatter(exc)
        else:
            state.update(
                balance=value, balance_checked_at=utc_now(), balance_error=None
            )

    def _status(self, state: dict[str, Any]) -> dict[str, Any] | None:
        slot = state["reports"]["lottery"]
        if (
            self._lottery_fresh
            and slot["error"] is None
            and isinstance(slot["data"], dict)
        ):
            return slot["data"]
        return None

    def _result(
        self,
        state: dict[str, Any],
        status: str,
        draws: int,
        *,
        error: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        state["lottery_result"] = {
            "status": status,
            "draws": draws,
            "error": error,
            "message": message,
            "checked_at": utc_now(),
        }
        self.store.append(state)
        return state

    def _reconcile(
        self, state: dict[str, Any], *, terminal: bool = False, draws: int = 0
    ) -> bool:
        pending, status = state.get("lottery_pending"), self._status(state)
        if (
            not isinstance(pending, dict)
            or status is None
            or not _confirmed(pending, status)
        ):
            return False
        state["lottery_pending"] = None
        receipt = pending.get("receipt")
        data = receipt if isinstance(receipt, dict) else None
        state["lottery_last_draw"] = {
            "data": data,
            "checked_at": utc_now(),
            "reconciled": True,
        }
        if terminal:
            if self.item_id is not None:
                state["lottery_completed_item"] = self.item_id
            origin = pending.get("origin_item_id")
            operation = pending.get("operation_id")
            if (
                isinstance(origin, str)
                and origin
                and isinstance(operation, str)
                and operation
            ):
                state["lottery_resolution"] = {
                    "origin_item_id": origin,
                    "operation_id": operation,
                }
            # Clear, итог и разрешение исходного item должны попасть в один COMMIT.
            self._result(state, "reconciled", draws)
        else:
            self.store.append(state)
        return True

    def _status_failure(
        self, state: dict[str, Any], draws: int, error: str, *, force: bool
    ) -> dict[str, Any]:
        result = self._result(state, "status_error", draws, error=error)
        if force:
            raise FlowError(error)
        return result

    def _unconfirmed(self, state: dict[str, Any], draws: int) -> None:
        self._result(state, "pending", draws, error=_UNCONFIRMED)
        raise FlowError(_UNCONFIRMED) from None

    def run_lottery(
        self, state: dict[str, Any], token: str, *, force: bool = False
    ) -> dict[str, Any]:
        """Сверить pending либо выполнить до 100 подтверждаемых draw без покупки tickets."""
        if (
            self.item_id is not None
            and state.get("lottery_completed_item") == self.item_id
        ):
            return state
        if state.get("lottery_pending") is not None:
            if self._reconcile(state, terminal=True):
                return state
            self._unconfirmed(state, 0)
        if not force and state.get("auto_lottery") is not True:
            return state
        draws = 0
        for _ in range(100):
            if not force and state.get("auto_lottery") is not True:
                return self._result(state, "preference_disabled", draws)
            status = self._status(state)
            if status is None:
                return self._status_failure(
                    state,
                    draws,
                    "Нет актуального подтверждённого статуса lottery; POST запрещён.",
                    force=force,
                )
            if status["enabled"] is not True:
                return self._result(state, "disabled", draws)
            if status["available_tickets"] == 0:
                return self._result(state, "exhausted", draws)
            remaining = status.get("remaining_today")
            limit, today = status.get("daily_limit"), status.get("draws_today")
            if remaining == 0 or (
                _counter(limit) and limit > 0 and _counter(today) and today >= limit
            ):
                return self._result(state, "daily_limit", draws)
            if (
                _counter(limit)
                and limit > 0
                and not _counter(today)
                and remaining is None
            ):
                return self._status_failure(
                    state,
                    draws,
                    "API не подтвердил остаток дневного лимита lottery.",
                    force=force,
                )
            reset = status.get("reset_at")
            has_counter = (
                _counter(status.get("used_tickets"))
                and isinstance(reset, str)
                and bool(reset)
            )
            if not has_counter and _draw_ids(status) is None:
                return self._status_failure(
                    state,
                    draws,
                    "API не предоставил счётчик в reset window или полную историю draw для сверки; POST запрещён.",
                    force=force,
                )
            try:
                draw = self.api.draw_lottery
                if not callable(draw):
                    raise AttributeError("Метод lottery недоступен.")  # noqa: TRY004
            except AttributeError as exc:
                return self._status_failure(
                    state, draws, self.error_formatter(exc), force=force
                )
            if self.reserve_draw is not None and not self.reserve_draw():
                return self._limit(state, draws)
            state["lottery_resolution"] = None
            state["lottery_pending"] = {
                "origin_item_id": self.item_id,
                "operation_id": uuid4().hex,
                "before": {
                    name: status.get(name)
                    for name in ("available_tickets", "used_tickets", "total_tickets")
                },
                "known_draw_ids": _draw_ids(status),
                "reset_at": status.get("reset_at"),
                "started_at": utc_now(),
                "beijing_day": datetime.now(_BEIJING).date().isoformat(),
            }
            self.store.append(state)
            if not force and state.get("auto_lottery") is not True:
                state["lottery_pending"] = None
                return self._result(state, "preference_disabled", draws)
            try:
                receipt = draw(token)
            except Exception as exc:
                if isinstance(exc, ApiError) and exc.uncertain is False:
                    state["lottery_pending"] = None
                    self.store.append(state)
                    if exc.code == "AUTO_LOTTERY_DISABLED":
                        return self._result(state, "preference_disabled", draws)
                    if exc.code in ("NO_TICKET", "DAILY_LIMIT", "BUSY"):
                        self.collect(state, token, slots=REWARD_SLOTS, balance=True)
                        return self._result(
                            state,
                            exc.code.lower(),
                            draws,
                            error="Сервер подтвердил отказ в розыгрыше: "
                            + exc.code
                            + ".",
                        )
                    raise
                if _must_propagate(exc):
                    raise
                self.collect(state, token, slots=REWARD_SLOTS, balance=True)
                if self._reconcile(state, terminal=True, draws=draws + 1):
                    return state
                self._unconfirmed(state, draws)
            else:
                # Успешный ответ сохраняем отдельно; он не заменяет объективную GET-сверку.
                try:
                    data = _snapshot(receipt) if isinstance(receipt, dict) else None
                except FlowError:
                    data = None
                state["lottery_pending"]["receipt"] = data
                state["lottery_last_draw"] = {
                    "data": data,
                    "checked_at": utc_now(),
                    "reconciled": False,
                }
                self.store.append(state)
                self.collect(state, token, slots=REWARD_SLOTS, balance=True)
                if not self._reconcile(state):
                    self._unconfirmed(state, draws)
                state["lottery_last_draw"]["reconciled"] = False
                draws += 1
                self.store.append(state)
        status = self._status(state)
        if status is not None and status.get("available_tickets") == 0:
            return self._result(state, "exhausted", draws)
        return self._limit(state, draws)

    def _limit(self, state: dict[str, Any], draws: int) -> dict[str, Any]:
        return self._result(
            state,
            "limit_reached",
            draws,
            message="Достигнут предел 100 попыток на задание; оставшиеся tickets доступны в новом запуске.",
        )
