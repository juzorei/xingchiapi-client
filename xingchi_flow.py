"""Оркестратор регистрации, отметки и ключа для одного аккаунта Xingchi."""

from __future__ import annotations

import math
import re
import secrets
import time
from typing import Any, Protocol

from xingchi_browser_errors import BrowserControlError
from xingchi_http import AccountDisabled, ApiError
from xingchi_repository import utc_now
from xingchi_temp import TempMailError, TempMailTimeout


class FlowError(Exception):
    """Ошибка бизнес-условий оркестрации без раскрытия секретов."""


class Api(Protocol):
    def public_settings(self) -> dict[str, Any]: ...
    def check_email(self, email: str, captcha_token: str | None = None, **kwargs: Any) -> None: ...
    def register(self, email: str, password: str, captcha_token: str | None = None,
                 verify_code: str | None = None) -> str: ...
    def login(self, email: str, password: str, captcha_token: str | None = None) -> str: ...
    def checkin_status(self, token: str) -> dict[str, Any]: ...
    def checkin(self, token: str) -> dict[str, Any]: ...
    def me(self, token: str) -> dict[str, Any]: ...
    def groups(self, token: str) -> list[dict[str, Any]]: ...
    def keys(self, token: str) -> list[dict[str, Any]]: ...
    def create_key(self, token: str, name: str, group_id: int,
                   quota: float | None = None) -> dict[str, Any]: ...
    def models(self, api_key: str) -> list[str]: ...


class Store(Protocol):
    def load(self) -> dict[str, Any]: ...
    def append(self, full_state: dict[str, Any]) -> None: ...


class Mailbox(Protocol):
    """Любой ящик временной почты: создать, зафиксировать, дождаться кода."""
    def new_mailbox(self, domains: list[str] | None = None) -> dict[str, str]: ...
    def snapshot(self, box: dict[str, str]) -> set[str]: ...
    def wait_code(self, box: dict[str, str], *, timeout: float = 180.0,
                  interval: float = 4.0, baseline: set[str] | None = None) -> str: ...
    def purge(self, box: dict[str, str]) -> None: ...


class Provisioner:
    """Выполняет возобновляемую оркестрацию одного аккаунта."""

    SITE = 'https://xingchiapi.com'
    API_BASE_URL = 'https://api.xingchiapi.com/v1'
    STAGES = (
        'prepared', 'registering', 'registered', 'checking_in',
        'checked_in', 'creating_key', 'key_created', 'complete',
    )

    def __init__(self, api: Api, store: Store) -> None:
        self.api = api
        self.store = store

    def run(
        self,
        *,
        email: str | None = None,
        password: str | None = None,
        key_name: str = 'zcode-primary',
        group_name: str = 'GPT公益',
        key_groups: list[str] | None = None,
        captcha_token: str | None = None,
        mailbox: Mailbox | None = None,
        code_timeout: float = 180.0,
    ) -> dict[str, Any]:
        """Выполнить или безопасно продолжить настройку аккаунта."""
        loaded = self.store.load()
        if not isinstance(loaded, dict):
            raise FlowError('Хранилище вернуло некорректное состояние.')
        state = dict(loaded)
        state.pop('access_token', None)
        state.pop('captcha_token', None)
        if not state and mailbox is not None:
            state = self._mailbox_state(mailbox, password)
            self._save(state, stage='prepared')
        elif not state:
            if not isinstance(email, str) or not email.strip():
                raise FlowError('Для нового аккаунта требуется email.')
            account_password = (
                secrets.token_urlsafe(24) if password is None else password
            )
            if not isinstance(account_password, str) or not account_password.strip():
                raise FlowError('Пароль нового аккаунта не может быть пустым.')
            state = {
                'site': self.SITE,
                'email': email,
                'password': account_password,
                'stage': 'prepared',
                'api_key': None,
                'api_key_name': None,
                'api_group': None,
                'api_base_url': None,
                'check_in': {},
                'models': [],
            }
            self._save(state, stage='prepared')
        self._validate_saved_state(state, email)
        account_email = state['email']
        account_password = state['password']
        stage = state['stage']

        if stage == 'prepared':
            token = self._register(
                state, account_email, account_password, captcha_token,
                mailbox=mailbox, code_timeout=code_timeout,
            )
        else:
            token = self._require_token(
                self.api.login(account_email, account_password, captcha_token)
            )
            if stage == 'registering':
                self._save(state, stage='registered')

        self._check_in(state, token)
        self._balance_snapshot(state, token)
        api_key = self._provision_key(state, token, key_name, group_name, key_groups)
        models = self.api.models(api_key)
        if not isinstance(models, list) or not models or any(
            not isinstance(model, str) or not model for model in models
        ):
            raise FlowError('API вернул пустой или некорректный список моделей.')
        self._save(state, stage='complete', models=list(models))
        return dict(state)

    def _validate_saved_state(self, state: dict[str, Any], email: str | None) -> None:
        if state.get('site') != self.SITE:
            raise FlowError('Сохранённое состояние относится к другому сайту.')
        saved_email = state.get('email')
        if not isinstance(saved_email, str) or not saved_email.strip():
            raise FlowError('В сохранённом состоянии отсутствует email.')
        if email is not None and email != saved_email:
            raise FlowError('Указанный email не совпадает с сохранённым аккаунтом.')
        if not isinstance(state.get('password'), str) or not state['password'].strip():
            raise FlowError('В сохранённом состоянии отсутствует пароль.')
        if state.get('stage') not in self.STAGES:
            raise FlowError('В сохранённом состоянии неизвестный этап.')

    def _mailbox_state(self, mailbox: Mailbox, password: str | None) -> dict[str, Any]:
        box = mailbox.new_mailbox()
        address = box.get('address') if isinstance(box, dict) else None
        if not isinstance(address, str) or '@' not in address:
            raise FlowError('Временная почта не выдала адрес.')
        account_password = (
            secrets.token_urlsafe(24) if password is None else password
        )
        if not isinstance(account_password, str) or not account_password.strip():
            raise FlowError('Пароль нового аккаунта не может быть пустым.')
        return {
            'site': self.SITE,
            'email': address,
            'password': account_password,
            'stage': 'prepared',
            'api_key': None,
            'api_key_name': None,
            'api_group': None,
            'api_base_url': None,
            'check_in': {},
            'models': [],
            'mailbox': dict(box),
        }

    def _register(
        self,
        state: dict[str, Any],
        email: str,
        password: str,
        captcha_token: str | None,
        *,
        mailbox: Mailbox | None = None,
        code_timeout: float = 180.0,
    ) -> str:
        settings = self.api.public_settings()
        if not isinstance(settings, dict):
            raise FlowError('API вернул некорректные настройки регистрации.')
        if settings.get('registration_enabled') is False:
            raise FlowError('Регистрация аккаунтов отключена на сайте.')
        if settings.get('invitation_code_enabled') is True:
            raise FlowError('Регистрация с кодом приглашения не поддерживается.')
        if (
            settings.get('turnstile_enabled') is True
            and not captcha_token
            and getattr(self.api, 'handles_browser_interaction', False) is not True
        ):
            raise FlowError('Для регистрации требуется captcha_token.')
        verify_code = self._verify_code(
            state, settings, captcha_token, mailbox, code_timeout,
        )
        self._save(state, stage='registering')
        try:
            token = self._require_token(
                self.api.register(email, password, captcha_token, verify_code=verify_code)
            )
        except ApiError as exc:
            if exc.uncertain is False:
                self._rollback(state, from_stage='registering', to_stage='prepared')
            raise
        if verify_code is not None:
            state['email_verification'] = None
        self._save(state, stage='registered')
        return token

    def _verify_code(
        self,
        state: dict[str, Any],
        settings: dict[str, Any],
        captcha_token: str | None,
        mailbox: Mailbox | None,
        code_timeout: float,
    ) -> str | None:
        """Запросить код и дождаться его во временной почте."""
        if settings.get('email_verify_enabled') is not True:
            return None
        box = state.get('mailbox')
        if mailbox is None or not isinstance(box, dict):
            raise FlowError('Сайт требует подтверждение email, а ящик не задан.')
        if not math.isfinite(code_timeout) or code_timeout <= 0:
            raise FlowError('Тайм-аут подтверждения должен быть положительным конечным числом.')
        pending = state.get('email_verification')
        requested_at = pending.get('requested_at') if isinstance(pending, dict) else None
        resumable = (
            type(requested_at) in (int, float) and math.isfinite(requested_at)
            and 0 <= time.time() - requested_at < code_timeout
            and isinstance(pending.get('baseline'), list)
            and all(isinstance(item, str) for item in pending['baseline'])
        )
        if resumable:
            baseline = set(pending['baseline'])
        else:
            try:
                baseline = mailbox.snapshot(box)
            except TempMailError:
                raise FlowError('Не удалось прочитать ящик перед отправкой кода.') from None
            # Сохраняем до POST: тайм-аут отправки не означает, что письмо не отправлено.
            requested_at = time.time()
            self._save(state, stage=state['stage'], email_verification={
                'requested_at': requested_at, 'baseline': sorted(baseline),
            })
            try:
                self.api.check_email(state['email'], captcha_token)
            except ApiError as exc:
                if not exc.uncertain:
                    self._save(state, stage=state['stage'], email_verification=None)
                raise
        remaining = code_timeout - (time.time() - requested_at)
        if remaining <= 0:
            timeout_error = TempMailTimeout('Истёк срок ожидания кода подтверждения email.')
            raise FlowError('Истёк срок ожидания кода подтверждения email.') from timeout_error
        try:
            return mailbox.wait_code(box, timeout=remaining, baseline=baseline)
        except TempMailTimeout as exc:
            raise FlowError('Истёк срок ожидания кода подтверждения email.') from exc
        except TempMailError as exc:
            raise FlowError(str(exc)) from None

    def _check_in(self, state: dict[str, Any], token: str) -> None:
        from xingchi_checkin import run_checkin_sequence

        run_checkin_sequence(self.api, self.store, state, token, advance_stage=True)

    def _balance_snapshot(self, state: dict[str, Any], token: str) -> None:
        """Сохранить баланс до ключа, не блокируя его из-за временной ошибки профиля."""
        try:
            profile: dict[str, Any] | None = self.api.me(token)
        except (BrowserControlError, AccountDisabled):
            raise
        except ApiError as exc:
            if (
                exc.status in (403, 429)
                or exc.code in (
                    'JOB_STOPPED', 'CAPTCHA_REQUIRED', 'TURNSTILE_VERIFICATION_FAILED',
                    'RATE_LIMIT_EXCEEDED', 'EMAIL_DOMAIN_REGISTRATION_LIMIT',
                )
                or any(word in str(exc).casefold() for word in ('captcha', 'turnstile', 'капч'))
            ):
                raise
            profile = None
        value = profile.get('balance') if isinstance(profile, dict) else None
        try:
            valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
        except OverflowError:
            valid = False
        if valid:
            state.update(balance=value, balance_checked_at=utc_now(), balance_error=None)
        else:
            state['balance_error'] = 'Не удалось обновить баланс; последний успешный снимок сохранён.'
        self.store.append(dict(state))

    def _provision_key(
        self,
        state: dict[str, Any],
        token: str,
        key_name: str,
        group_name: str,
        key_groups: list[str] | None = None,
    ) -> str:
        """Создать по одному ключу на каждую доступную группу и вернуть основной."""
        if not isinstance(key_name, str) or not key_name.strip():
            raise FlowError('Имя API-ключа не может быть пустым.')

        groups = self.api.groups(token)
        if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
            raise FlowError('API вернул некорректный список групп.')
        by_name: dict[str, dict[str, Any]] = {}
        by_id: dict[int, dict[str, Any]] = {}
        for group in groups:
            group_label = group.get('name')
            group_id = group.get('id')
            if not isinstance(group_label, str) or not group_label:
                raise FlowError('API вернул некорректное имя группы.')
            if type(group_id) is not int:
                raise FlowError('API вернул некорректный идентификатор группы.')
            if group_label in by_name or group_id in by_id:
                raise FlowError('API вернул неоднозначный список групп.')
            by_name[group_label] = group
            by_id[group_id] = group
        primary_group = by_name.get(group_name)
        if primary_group is None:
            raise FlowError('Группа с указанным именем отсутствует.')

        if key_groups is None:
            targets = list(groups)
        else:
            if not isinstance(key_groups, list) or any(
                not isinstance(name, str) or not name for name in key_groups
            ):
                raise FlowError('Некорректный список групп для ключей.')
            targets = []
            for name in key_groups:
                group = by_name.get(name)
                if group is None:
                    raise FlowError('Запрошенная группа для ключей отсутствует.')
                if group not in targets:
                    targets.append(group)
            if primary_group not in targets:
                targets.insert(0, primary_group)

        ordered = [primary_group] + [
            group for group in targets if group['id'] != primary_group['id']
        ]
        plan: list[tuple[dict[str, Any], str]] = []
        used_names: set[str] = set()
        for group in ordered:
            group_id = group['id']
            if group_id == primary_group['id']:
                base_name = key_name
            else:
                slug = re.sub(r'[^a-z0-9]+', '-', group['name'].casefold()).strip('-')
                slug = slug or f'g{group_id}'
                base_name = f'{key_name}-{slug}'
            name = base_name
            suffix = 1
            while name in used_names:
                name = (
                    f'{base_name}-{group_id}' if suffix == 1
                    else f'{base_name}-{group_id}-{suffix}'
                )
                suffix += 1
            used_names.add(name)
            plan.append((group, name))

        keys = self.api.keys(token)
        if not isinstance(keys, list) or any(not isinstance(item, dict) for item in keys):
            raise FlowError('API вернул некорректный список ключей.')

        def find_existing(group_id: int, name: str) -> dict[str, Any] | None:
            matches = [
                item for item in keys
                if item.get('name') == name
                and type(item.get('group_id')) is int
                and item.get('group_id') == group_id
            ]
            if len(matches) > 1:
                raise FlowError('Найдено несколько ключей с таким именем в группе.')
            item = matches[0] if matches else None
            if item is not None and item.get('status') != 'active':
                raise FlowError('Найденный ключ неактивен.')
            return item

        def find_by_id(key_id: int) -> dict[str, Any] | None:
            matches = [
                item for item in keys
                if type(item.get('id')) is int and item.get('id') == key_id
            ]
            if len(matches) > 1:
                raise FlowError('Найдено несколько ключей с таким идентификатором.')
            item = matches[0] if matches else None
            if item is not None and item.get('status') != 'active':
                raise FlowError('Найденный ключ неактивен.')
            return item

        primary_id = primary_group['id']
        known: dict[int, dict[str, Any]] = {}
        saved_keys = state.get('api_keys')
        if isinstance(saved_keys, list):
            for item in saved_keys:
                if (
                    isinstance(item, dict)
                    and type(item.get('group_id')) is int
                    and isinstance(item.get('name'), str) and item['name']
                    and self._is_full_key(item.get('key'))
                ):
                    known[item['group_id']] = {
                        'id': item.get('id') if type(item.get('id')) is int else None,
                        'name': item['name'],
                        'group': item.get('group') if isinstance(item.get('group'), str) else '',
                        'group_id': item['group_id'],
                        'key': item['key'],
                        'status': item.get('status') if isinstance(item.get('status'), str) else 'active',
                        'quota': item.get('quota') if type(item.get('quota')) in (int, float) else None,
                    }
        saved_key = state.get('api_key')
        saved_group_name = state.get('api_group')
        saved_group = by_name.get(saved_group_name) if isinstance(saved_group_name, str) else None
        if (
            saved_key is not None
            and saved_group is not None
            and self._is_full_key(saved_key)
            and saved_group['id'] not in known
        ):
            saved_name = state.get('api_key_name')
            known[saved_group['id']] = {
                'id': None,
                'name': saved_name if isinstance(saved_name, str) and saved_name else key_name,
                'group': saved_group['name'],
                'group_id': saved_group['id'],
                'key': saved_key,
                'status': 'active',
                'quota': None,
            }

        pending_id = state.get('api_key_pending_group_id')
        pending_name = state.get('api_key_pending_name')
        if pending_id is not None or pending_name is not None:
            if type(pending_id) is not int or not isinstance(pending_name, str) or not pending_name:
                raise FlowError('Сохранённое состояние незавершённого ключа повреждено.')
            if pending_id not in known:
                existing = find_existing(pending_id, pending_name)
                if existing is not None:
                    group_meta = existing.get('group')
                    if isinstance(group_meta, dict) and isinstance(group_meta.get('name'), str):
                        group_label = group_meta['name']
                    elif pending_id in by_id:
                        group_label = by_id[pending_id]['name']
                    else:
                        group_label = (
                            state.get('api_group')
                            if isinstance(state.get('api_group'), str) else ''
                        )
                    known[pending_id] = self._key_record(
                        existing, pending_name,
                        {'id': pending_id, 'name': group_label},
                        self._require_full_key(existing.get('key')),
                    )
                elif pending_id in by_id:
                    raise FlowError('Результат создания ключа неизвестен; повторное создание запрещено.')
            state['api_key_pending_group_id'] = None
            state['api_key_pending_name'] = None

        for index, (group, name) in enumerate(plan):
            group_id = group['id']
            if group_id in known:
                local = known[group_id]
                existing = find_existing(group_id, local['name'])
                if existing is None and type(local.get('id')) is int:
                    existing = find_by_id(local['id'])
                if existing is None:
                    raise FlowError('Ключ больше не найден на сайте; повторное создание запрещено.')
                merged = self._key_record(existing, local['name'], group, local['key'])
                if not self._is_full_key(existing.get('key')):
                    merged['key'] = local['key']
                known[group_id] = merged
                continue
            existing = find_existing(group_id, name)
            source: dict[str, Any] = {}
            if existing is not None:
                source = existing
                full_key = self._require_full_key(existing.get('key'))
            else:
                # Сохраняем намерение до POST: потеря ответа запрещает повторное создание.
                self._save(
                    state,
                    stage='creating_key',
                    api_key_pending_group_id=group_id,
                    api_key_pending_name=name,
                )
                try:
                    created = self.api.create_key(token, name, group_id)
                except ApiError as exc:
                    if exc.uncertain is False:
                        state['api_key_pending_group_id'] = None
                        state['api_key_pending_name'] = None
                        state['api_keys'] = self._known_list(known)
                        if state.get('stage') == 'creating_key':
                            state['stage'] = 'checked_in'
                        self.store.append(dict(state))
                    raise
                if not isinstance(created, dict) or created.get('status') != 'active':
                    raise FlowError('API не подтвердил создание активного ключа.')
                source = created
                full_key = self._require_full_key(created.get('key'))
            known[group_id] = self._key_record(source, name, group, full_key)
            if index < len(plan) - 1:
                self._save(
                    state,
                    stage='creating_key',
                    api_key_pending_group_id=None,
                    api_key_pending_name=None,
                    api_keys=self._known_list(known),
                )

        primary = known.get(primary_id)
        if primary is None:
            raise FlowError('Ключ основной группы не создан.')
        self._save(
            state,
            stage='key_created',
            api_key=primary['key'],
            api_key_name=primary['name'],
            api_group=primary['group'],
            api_base_url=self.API_BASE_URL,
            api_keys=self._known_list(known),
            api_key_pending_group_id=None,
            api_key_pending_name=None,
        )
        return primary['key']

    @staticmethod
    def _key_record(
        source: dict[str, Any],
        name: str,
        group: dict[str, Any],
        full_key: str,
    ) -> dict[str, Any]:
        quota = source.get('quota') if type(source.get('quota')) in (int, float) else None
        return {
            'id': source.get('id') if type(source.get('id')) is int else None,
            'name': name,
            'group': group['name'],
            'group_id': group['id'],
            'key': full_key,
            'status': 'active',
            'quota': quota,
        }

    @staticmethod
    def _known_list(known: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
        return [dict(known[group_id]) for group_id in sorted(known)]

    def _rollback(self, state: dict[str, Any], *, from_stage: str, to_stage: str) -> None:
        if state.get('stage') == from_stage:
            state['stage'] = to_stage
            self.store.append(dict(state))

    def _save(self, state: dict[str, Any], *, stage: str, **changes: Any) -> None:
        current = state.get('stage')
        if current in self.STAGES and self.STAGES.index(current) > self.STAGES.index(stage):
            stage = current
        state.update(changes)
        state['stage'] = stage
        self.store.append(dict(state))

    @staticmethod
    def _checkin_status(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or type(value.get('claimed_today')) is not bool:
            raise FlowError('API вернул некорректный статус отметки.')
        return value

    @staticmethod
    def _require_token(value: Any) -> str:
        if not isinstance(value, str) or not value:
            raise FlowError('API не вернул токен авторизации.')
        return value

    @staticmethod
    def _is_full_key(value: Any) -> bool:
        return (
            isinstance(value, str)
            and value.startswith('sk-')
            and len(value) > 24
            and '*' not in value
            and '…' not in value
        )

    @classmethod
    def _require_full_key(cls, value: Any) -> str:
        if not cls._is_full_key(value):
            raise FlowError('Полный API-ключ недоступен; создание другого ключа запрещено.')
        return value
