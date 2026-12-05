"""Общая fail-closed последовательность check-in для одного аккаунта."""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from typing import Any, Protocol

from xingchi_http import ApiError
from xingchi_flow import FlowError


SITE = 'https://xingchiapi.com'
STAGES = (
    'prepared', 'registering', 'registered', 'checking_in',
    'checked_in', 'creating_key', 'key_created', 'complete',
)


class CheckinApi(Protocol):
    def login(self, email: str, password: str, captcha_token: str | None = None) -> str: ...
    def checkin_status(self, token: str) -> dict[str, Any]: ...
    def checkin(self, token: str) -> dict[str, Any]: ...


class CheckinStore(Protocol):
    def load(self) -> dict[str, Any]: ...
    def append(self, full_state: dict[str, Any]) -> None: ...


class CheckinRunner:
    """Выполняет ежедневный check-in для уже сохранённого аккаунта."""

    def __init__(self, api: CheckinApi, store: CheckinStore) -> None:
        self.api = api
        self.store = store

    def run(self, *, captcha_token: str | None = None) -> dict[str, Any]:
        loaded = self.store.load()
        if not isinstance(loaded, dict) or not loaded:
            raise FlowError('Для check-in требуется существующий журнал аккаунта.')
        state = dict(loaded)
        state.pop('access_token', None)
        state.pop('captcha_token', None)
        self._validate_saved_state(state)
        token = _require_token(
            self.api.login(state['email'], state['password'], captcha_token)
        )
        outcome = run_checkin_sequence(
            self.api, self.store, state, token, advance_stage=False,
        )
        result = dict(state)
        if outcome.get('amount') is not None:
            result['checkin_amount'] = outcome['amount']
        return result

    @staticmethod
    def _validate_saved_state(state: dict[str, Any]) -> None:
        if state.get('site') != SITE:
            raise FlowError('Сохранённое состояние относится к другому сайту.')
        if not isinstance(state.get('email'), str) or not state['email'].strip():
            raise FlowError('В сохранённом состоянии отсутствует email.')
        if not isinstance(state.get('password'), str) or not state['password'].strip():
            raise FlowError('В сохранённом состоянии отсутствует пароль.')
        stage = state.get('stage')
        if stage not in STAGES:
            raise FlowError('В сохранённом состоянии неизвестный этап.')
        if stage in ('prepared', 'registering'):
            raise FlowError('Check-in доступен только для уже зарегистрированного аккаунта.')


def run_checkin_sequence(
    api: CheckinApi,
    store: CheckinStore,
    state: dict[str, Any],
    token: str,
    *,
    advance_stage: bool,
) -> dict[str, Any]:
    """Сверить серверный статус и выполнить не более одного POST."""
    status = _checkin_status(api.checkin_status(token))
    checked_at = datetime.now(timezone.utc)
    today = checked_at.date()
    if status['claimed_today']:
        stage = _next_stage(state, 'checked_in') if advance_stage else state['stage']
        if (
            state.get('check_in') != status
            or state.get('checkin_pending') is not False
            or state.get('stage') != stage
            or state.get('check_in_date') not in (None, today.isoformat())
            or 'checkin_pending_date' in state
        ):
            _save(store, state, status, pending=False, stage=stage, checked_at=checked_at)
        return {'status': status, 'amount': _amount(status.get('amount'))}

    pending = state.get('checkin_pending', state.get('stage') == 'checking_in')
    if type(pending) is not bool:
        raise FlowError('Некорректное состояние ожидания отметки; повторная отправка запрещена.')
    if pending and not _pending_before_today(state.get('checkin_pending_date'), today):
        _save(store, state, status, pending=True, stage=state['stage'], checked_at=checked_at)
        raise FlowError('Ожидание подтверждения предыдущей отметки; повторная отправка запрещена.')

    stage = _next_stage(state, 'checking_in') if advance_stage else state['stage']
    _save(
        store, state, status, pending=True, stage=stage, checked_at=checked_at,
        pending_date=datetime.now(timezone.utc).date().isoformat(),
    )
    try:
        receipt = api.checkin(token)
    except ApiError as exc:
        if exc.uncertain is False:
            _save(store, state, status, pending=False, stage=stage, checked_at=checked_at)
        raise

    amount = _amount(receipt.get('amount')) if isinstance(receipt, dict) else None
    status = _checkin_status(api.checkin_status(token))
    checked_at = datetime.now(timezone.utc)
    if not status['claimed_today']:
        raise FlowError('Сервер не подтвердил отметку за сегодня.')
    stage = _next_stage(state, 'checked_in') if advance_stage else state['stage']
    _save(store, state, status, pending=False, stage=stage, checked_at=checked_at)
    return {'status': status, 'amount': amount if amount is not None else _amount(status.get('amount'))}


def _save(
    store: CheckinStore,
    state: dict[str, Any],
    status: dict[str, Any],
    *,
    pending: bool,
    stage: str,
    checked_at: datetime,
    pending_date: str | None = None,
) -> None:
    state.update(
        check_in=status, checkin_pending=pending, stage=stage,
        check_in_checked_at=checked_at.isoformat(), check_in_date=checked_at.date().isoformat(),
    )
    if not pending:
        state.pop('checkin_pending_date', None)
    elif pending_date is not None:
        state['checkin_pending_date'] = pending_date
    store.append(dict(state))


def _pending_before_today(value: Any, today: date) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        attempted = date.fromisoformat(value)
    except ValueError:
        return False
    return attempted.isoformat() == value and attempted < today


def _next_stage(state: dict[str, Any], requested: str) -> str:
    current = state.get('stage')
    if current in STAGES and STAGES.index(current) > STAGES.index(requested):
        return current
    return requested


def _checkin_status(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or type(value.get('claimed_today')) is not bool:
        raise FlowError('API вернул некорректный статус отметки.')
    return value


def _require_token(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise FlowError('API не вернул токен авторизации.')
    return value


def _amount(value: Any) -> int | float | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None
