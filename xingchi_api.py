"""Конкретные endpoints Xingchi; изменения не повторяются автоматически."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import date
from typing import Any
from urllib.parse import urlencode

from xingchi_http import ApiError, JsonHttp

_METRICS = dict.fromkeys((
    'total_api_keys', 'active_api_keys', 'total_requests', 'today_requests',
    'total_tokens', 'today_tokens', 'total_input_tokens', 'today_input_tokens',
    'total_output_tokens', 'today_output_tokens', 'total_cache_creation_tokens',
    'today_cache_creation_tokens', 'total_cache_read_tokens', 'today_cache_read_tokens',
    'total_cost', 'today_cost', 'total_actual_cost', 'today_actual_cost',
    'rpm', 'tpm', 'average_duration_ms',
), 'number')
_SERIES_METRICS = {
    **_METRICS,
    **dict.fromkeys((
        'requests', 'tokens', 'input_tokens', 'output_tokens', 'cache_read_tokens',
        'cache_creation_tokens', 'cost', 'actual_cost',
    ), 'number'),
}
_USAGE_FILTERS = frozenset({
    'start_date', 'end_date', 'api_key_id', 'model', 'group_id', 'request_type',
    'stream', 'native_compaction_v2', 'billing_type', 'billing_mode', 'timezone',
})
_REPORT_PARAMS = {
    '/usage': _USAGE_FILTERS | {'page', 'page_size', 'sort_by', 'sort_order'},
    '/usage/stats': _USAGE_FILTERS | {'period'},
    '/usage/dashboard/trend': _USAGE_FILTERS | {'period', 'granularity'},
    '/usage/dashboard/models': _USAGE_FILTERS | {'period', 'model_source'},
    '/usage/dashboard/snapshot-v2': _USAGE_FILTERS | {
        'period', 'granularity', 'model_source',
        'include_trend', 'include_model_stats', 'include_group_stats',
    },
}

_Field = str | Callable[[Any], Any]


class Service:
    MANAGEMENT = 'https://xingchiapi.com/api/v1'
    INFERENCE = 'https://api.xingchiapi.com/v1'

    def __init__(self, *, http: JsonHttp | None = None) -> None:
        self.http = http if http is not None else JsonHttp()

    def _get(self, path: str, token: str | None = None, **params: Any) -> Any:
        # Публичные настройки не принимают timezone: сервер отвечает 422 на лишний query.
        query = urlencode({'timezone': 'UTC', **params} if path != '/settings/public' else params)
        url = self.MANAGEMENT + path + ('?' + query if query else '')
        return self.http.request('GET', url, token=token)

    def public_settings(self) -> dict:
        data = self._get('/settings/public')
        flags = (
            'registration_enabled', 'email_verify_enabled', 'invitation_code_enabled',
            'turnstile_enabled', 'tencent_captcha_enabled', 'aliyun_captcha_enabled',
        )
        if not isinstance(data, dict) or any(type(data.get(flag)) is not bool for flag in flags):
            raise ApiError('Неизвестная структура настроек регистрации.')
        if data['tencent_captcha_enabled'] or data['aliyun_captcha_enabled']:
            raise ApiError('Сайт требует неподдерживаемый способ CAPTCHA.')
        return data

    def check_email(self, email: str, captcha_token: str | None = None, *,
                    provider: str | None = None, pending_token: str | None = None) -> None:
        """Проверить адрес до отправки кода подтверждения."""
        if not isinstance(email, str) or not email.strip():
            raise ApiError('Для проверки адреса нужен email.')
        path = '/auth/oauth/pending/send-verify-code' if pending_token else '/auth/send-verify-code'
        body: dict[str, Any] = {'email': email}
        if pending_token:
            body['pending_auth_token'] = pending_token
        if provider:
            body['provider'] = provider
        if captcha_token is not None:
            if not isinstance(captcha_token, str) or not captcha_token.strip():
                raise ApiError('Передан пустой или некорректный токен CAPTCHA.')
            body['turnstile_token'] = captcha_token
        self.http.request('POST', self.MANAGEMENT + path, body=body)

    def register(self, email: str, password: str, captcha_token: str | None = None,
                 verify_code: str | None = None) -> str:
        return self._auth('register', email, password, captcha_token, verify_code=verify_code)

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        return self._auth('login', email, password, captcha_token)

    def _auth(self, action: str, email: str, password: str, captcha_token: str | None,
              *, verify_code: str | None = None) -> str:
        if not isinstance(email, str) or not email.strip() or not isinstance(password, str) or not password:
            raise ApiError('Для авторизации нужны email и пароль.')
        body: dict[str, Any] = {'email': email, 'password': password}
        if verify_code is not None:
            if not isinstance(verify_code, str) or len(verify_code) != 6 or not verify_code.isdigit():
                raise ApiError('Код подтверждения email должен состоять из шести цифр.')
            body['verify_code'] = verify_code
        if captcha_token is not None:
            if not isinstance(captcha_token, str) or not captcha_token.strip():
                raise ApiError('Передан пустой или некорректный токен CAPTCHA.')
            body['turnstile_token'] = captcha_token
        data = self.http.request('POST', self.MANAGEMENT + '/auth/' + action, body=body)
        if isinstance(data, dict) and data.get('requires_2fa') is True:
            raise ApiError('Вход требует дополнительного подтверждения 2FA.')
        token = data.get('access_token') if isinstance(data, dict) else None
        if (
            not isinstance(token, str) or not token or not token.isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in token)
        ):
            raise ApiError('Сервер не вернул корректный токен авторизации.', uncertain=True)
        return token

    @staticmethod
    def _nonnegative_number(value: Any) -> bool:
        return (
            type(value) is int and value >= 0
            or type(value) is float and math.isfinite(value) and value >= 0
        )

    def _checkin_status(self, data: Any) -> dict:
        if (
            not isinstance(data, dict) or type(data.get('enabled')) is not bool
            or type(data.get('claimed_today')) is not bool
        ):
            raise ApiError('Неизвестная структура статуса check-in.')
        if not data['enabled']:
            raise ApiError('Check-in отключён на сайте.')
        result = {'enabled': data['enabled'], 'claimed_today': data['claimed_today']}
        for field in ('amount', 'total_amount', 'total_count'):
            if field not in data:
                continue
            value = data[field]
            if not self._nonnegative_number(value) or (field == 'total_count' and type(value) is not int):
                raise ApiError('Некорректные значения статуса check-in.')
            result[field] = value
        return result

    def checkin_status(self, token: str) -> dict:
        return self._checkin_status(self._get('/user/checkin', token))

    def checkin(self, token: str) -> dict:
        data = self.http.request('POST', self.MANAGEMENT + '/user/checkin', token=token)
        try:
            if not isinstance(data, dict) or not self._nonnegative_number(data.get('amount')):
                raise ApiError('Неизвестная структура результата check-in.')
            status = self._checkin_status(data.get('status'))
            if not status['claimed_today']:
                raise ApiError('Сервер не подтвердил check-in.')
        except ApiError:
            raise ApiError('Результат check-in требует проверки состояния сервера.', uncertain=True) from None
        return {'status': status, 'amount': data['amount']}

    def groups(self, token: str) -> list[dict]:
        data = self._get('/groups/available', token)
        if not isinstance(data, list) or any(
            not isinstance(row, dict) or type(row.get('id')) is not int
            or row['id'] <= 0 or not isinstance(row.get('name'), str) or not row['name']
            for row in data
        ):
            raise ApiError('Неизвестная структура списка групп.')
        return data

    @staticmethod
    def _key_row(data: Any) -> dict:
        if (
            not isinstance(data, dict) or type(data.get('id')) is not int or data['id'] <= 0
            or not isinstance(data.get('name'), str) or not data['name'].strip()
            or 'group_id' not in data
            or (data['group_id'] is not None and (type(data['group_id']) is not int or data['group_id'] <= 0))
            or not isinstance(data.get('status'), str) or not data['status']
            or not isinstance(data.get('key'), str) or not data['key']
        ):
            raise ApiError('Неизвестная структура элемента списка ключей.')
        result = {field: data[field] for field in ('id', 'name', 'group_id', 'key', 'status')}
        result.update(Service._report_object(data, {
            'created_at': 'string', 'expires_at': 'string?', 'last_used_at': 'string?',
            'quota': 'number?', 'quota_used': 'number',
            'group': lambda value: None if value is None else Service._report_object(value, {
                'id': 'id', 'name': 'string', 'rate_multiplier': 'number',
            }),
        }))
        return result

    def keys(self, token: str) -> list[dict]:
        result = []
        seen = set()
        expected_total = None
        expected_pages = None
        page = 1
        while True:
            data = self._get(
                '/keys', token, page=page, page_size=100,
                sort_by='created_at', sort_order='asc',
            )
            if (
                not isinstance(data, dict) or not isinstance(data.get('items'), list)
                or type(data.get('total')) is not int or data['total'] < 0
                or type(data.get('pages')) is not int or not 0 <= data['pages'] <= 1000
            ):
                raise ApiError('Неизвестная структура пагинации ключей.')
            total, pages, items = data['total'], data['pages'], data['items']
            if page == 1:
                expected_total, expected_pages = total, pages
            elif (total, pages) != (expected_total, expected_pages):
                raise ApiError('Список ключей изменился во время чтения; создание ключа остановлено.')
            if total == 0:
                if page != 1 or items or pages not in (0, 1):
                    raise ApiError('Противоречивые значения пустого списка ключей.')
                return []
            if pages < page or pages > total or not items or len(items) > 100:
                raise ApiError('Список ключей прочитан не полностью.')
            for item in items:
                row = self._key_row(item)
                if row['id'] in seen:
                    raise ApiError('Сервер повторил элемент списка ключей.')
                seen.add(row['id'])
                result.append(row)
            if len(result) > total:
                raise ApiError('Количество ключей не совпадает с пагинацией.')
            if page == pages:
                if len(result) != total:
                    raise ApiError('Список ключей прочитан не полностью.')
                return result
            page += 1

    def create_key(self, token: str, name: str, group_id: int,
                   quota: float | None = None) -> dict:
        if quota is not None and not self._nonnegative_number(quota):
            raise ApiError('Квота ключа должна быть конечным неотрицательным числом.')
        if not isinstance(name, str) or not name.strip() or type(group_id) is not int or group_id <= 0:
            raise ApiError('Для ключа нужны имя и положительный идентификатор группы.')
        body = {'name': name, 'group_id': group_id}
        if quota is not None:
            body['quota'] = quota
        data = self.http.request(
            'POST', self.MANAGEMENT + '/keys', token=token, body=body,
        )
        try:
            created = self._key_row(data)
        except ApiError:
            created = None
        if (
            created is not None and created['name'] == name and created['group_id'] == group_id
            and created['status'] == 'active' and self._full_key(created['key'])
        ):
            return created
        # Интерфейс сайта также перечитывает список после создания ключа.
        try:
            matches = [
                row for row in self.keys(token)
                if row['name'] == name and row['group_id'] == group_id
            ]
            if len(matches) == 1 and matches[0]['status'] == 'active' and self._full_key(matches[0]['key']):
                return matches[0]
        except ApiError as exc:
            raise ApiError(
                'Ключ мог быть создан; перечитать список не удалось.', uncertain=True,
                status=exc.status, code=exc.code, retry_after=exc.retry_after,
            ) from None
        raise ApiError('Сервер не вернул полный созданный ключ.', uncertain=True)

    @staticmethod
    def _full_key(value: Any) -> bool:
        return (
            isinstance(value, str) and value.startswith('sk-') and len(value) > 24
            and value.isascii() and all(c.isalnum() or c in '_-' for c in value)
        )

    def me(self, token: str) -> dict:
        """Прочитать профиль с балансом, отдельно от награды check-in."""
        data = self.http.request('GET', self.MANAGEMENT + '/auth/me', token=token)
        if not isinstance(data, dict):
            raise ApiError('Неизвестная структура профиля пользователя.')
        if not self._nonnegative_number(data.get('balance')):
            raise ApiError('Сервер не вернул корректный баланс пользователя.')
        return data

    def models(self, api_key: str) -> list[str]:
        if not self._full_key(api_key):
            raise ApiError('Для проверки требуется полный API-ключ.')
        data = self.http.request('GET', self.INFERENCE + '/models', token=api_key, raw=True)
        rows = data.get('data') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows or any(
            not isinstance(row, dict) or not isinstance(row.get('id'), str)
            or not row['id'].strip() for row in rows
        ):
            raise ApiError('Каталог моделей пуст или имеет неизвестную структуру.')
        return list(dict.fromkeys(row['id'] for row in rows))

    @classmethod
    def _report_scalar(cls, value: Any, kind: str) -> Any:
        if kind.endswith('?'):
            if value is None:
                return None
            kind = kind[:-1]
        if kind == 'number':
            valid = cls._nonnegative_number(value)
        elif kind in ('count', 'id'):
            valid = type(value) is int and value >= (1 if kind == 'id' else 0)
        elif kind == 'bool':
            valid = type(value) is bool
        elif kind == 'string':
            valid = isinstance(value, str)
        elif kind == 'text':
            valid = isinstance(value, str) and bool(value.strip())
        elif kind == 'enum':
            valid = (
                type(value) is int and value >= 0
                or isinstance(value, str) and bool(value.strip())
            )
        else:
            raise ValueError('Неизвестный тип поля reporting API.')
        if not valid:
            raise ApiError('Некорректное значение поля reporting API.')
        return value

    @classmethod
    def _report_object(
        cls, data: Any, fields: dict[str, _Field], *, required: tuple[str, ...] = (),
    ) -> dict:
        """Спроецировать известные поля; отсутствующие optional поля не создавать."""
        if not isinstance(data, dict) or any(field not in data for field in required):
            raise ApiError('Неизвестная структура ответа reporting API.')
        return {
            field: parser(data[field]) if callable(parser) else cls._report_scalar(data[field], parser)
            for field, parser in fields.items() if field in data
        }

    @staticmethod
    def _report_list(data: Any, parser: Callable[[Any], Any]) -> list:
        if not isinstance(data, list):
            raise ApiError('Ожидался список reporting API.')
        return [parser(row) for row in data]

    @classmethod
    def _identity(cls, data: Any) -> dict | None:
        if data is None:
            return None
        return cls._report_object(data, {'id': 'id', 'name': 'string'})

    @classmethod
    def _series_row(cls, data: Any, *labels: str) -> dict:
        return cls._report_object(data, {
            **_SERIES_METRICS, **dict.fromkeys(labels, 'string'),
        })

    def dashboard_stats(self, token: str) -> dict:
        """Прочитать общую статистику и известные метрики платформ."""
        return self._report_object(self._get('/usage/dashboard/stats', token), {
            **_METRICS,
            'by_platform': lambda value: self._report_list(
                value, lambda row: self._series_row(row, 'platform'),
            ),
        }, required=('total_requests',))

    def dedicated_balance(self, token: str) -> dict:
        """Прочитать выделенный баланс и условия выдачи по группам."""
        return self._report_object(self._get('/user/dedicated-balance', token), {
            'enabled': 'bool', 'balance': 'number', 'week_end': 'string?',
            'spend_groups': lambda value: self._report_list(
                value, lambda group_id: self._report_scalar(group_id, 'id'),
            ),
            'groups': lambda value: self._report_list(value, lambda row: self._report_object(row, {
                'group_id': 'id', 'group_name': 'string', 'per': 'number',
                'amount': 'number', 'spent': 'number', 'next_at': 'string?', 'granted': 'bool',
            })),
        }, required=('enabled',))

    def welfare(self, token: str) -> dict:
        """Прочитать состояние возврата расходов и известные уровни наград."""
        return self._report_object(self._get('/user/welfare', token), {
            'rebate': lambda value: self._report_object(value, {
                'enabled': 'bool', 'spent': 'number', 'rebated': 'number',
                'next_spend': 'number', 'next_rebate': 'number', 'reset_at': 'string?',
                'tiers': lambda tiers: self._report_list(tiers, lambda row: self._report_object(row, {
                    'spend': 'number', 'rebate': 'number',
                })),
            }, required=('enabled',)),
        }, required=('rebate',))

    @classmethod
    def _prize_row(cls, data: Any) -> dict:
        return cls._report_object(data, {
            'index': 'count', 'kind': 'text', 'amount': 'number', 'name': 'string',
            'prize_index': 'count', 'prize_kind': 'text', 'prize_amount': 'number',
            'probability': 'number', 'weight': 'number',
        })

    @classmethod
    def _draw_row(cls, data: Any) -> dict:
        return cls._report_object(data, {
            'id': 'id', 'created_at': 'string', 'prize_index': 'count',
            'prize_kind': 'text', 'prize_amount': 'number',
        })

    def lottery_status(self, token: str) -> dict:
        """Прочитать билеты; нулевой daily_limit сохранить без переинтерпретации."""
        result = self._report_object(self._get('/lottery', token), {
            'enabled': 'bool', 'available_tickets': 'count', 'available_blind_boxes': 'count',
            'consume_per_ticket': 'number', 'consumed_toward_next': 'number',
            'total_tickets': 'count', 'used_tickets': 'count', 'reset_at': 'string?',
            'daily_limit': 'count', 'draws_today': 'count', 'remaining_today': 'count',
            'prizes': lambda value: self._report_list(value, self._prize_row),
            'recent_draws': lambda value: self._report_list(value, self._draw_row),
        }, required=('enabled',))
        if result['enabled'] and any(field not in result for field in ('available_tickets', 'draws_today')):
            raise ApiError('Сервер не вернул счётчики доступной лотереи.')
        return result

    def blind_box_status(self, token: str) -> dict:
        """Прочитать доступность боксов и известные поля наград."""
        result = self._report_object(self._get('/lottery/blind-box', token), {
            'enabled': 'bool', 'available': 'count', 'total': 'count', 'used': 'count',
            'wheel_chance': 'number', 'reset_at': 'string?',
            'prizes': lambda value: self._report_list(value, self._prize_row),
            'recent_opens': lambda value: self._report_list(value, self._draw_row),
        }, required=('enabled',))
        if result['enabled'] and 'available' not in result:
            raise ApiError('Сервер не вернул число доступных боксов.')
        return result

    def _prize_mutation(self, path: str, token: str, *, blind_box: bool = False) -> dict:
        data = self.http.request('POST', self.MANAGEMENT + path, token=token)
        fields: dict[str, _Field] = {
            'prize_index': 'count', 'prize_kind': 'text', 'prize_amount': 'number',
        }
        required = ('prize_index', 'prize_kind', 'prize_amount')
        if blind_box:
            fields['available'] = 'count'
            required += ('available',)
        else:
            fields.update(dict.fromkeys((
                'available_tickets', 'available_blind_boxes', 'draws_today', 'remaining_today',
            ), 'count'))
            required += ('available_tickets', 'draws_today')
        try:
            return self._report_object(data, fields, required=required)
        except ApiError:
            raise ApiError('Результат розыгрыша требует проверки состояния сервера.', uncertain=True) from None

    def draw_lottery(self, token: str) -> dict:
        """Отправить один розыгрыш без body и без повторов."""
        return self._prize_mutation('/lottery/draw', token)

    def open_blind_box(self, token: str) -> dict:
        """Отправить одно открытие бокса без body и без повторов."""
        return self._prize_mutation('/lottery/blind-box/open', token, blind_box=True)

    @classmethod
    def _report_query(cls, path: str, params: dict[str, Any]) -> dict:
        if params.keys() - _REPORT_PARAMS[path]:
            raise ApiError('Недопустимые параметры reporting API.')
        result: dict[str, Any] = {}
        for field, value in params.items():
            if value is None:
                continue
            if field in ('page', 'page_size', 'api_key_id', 'group_id'):
                cls._report_scalar(value, 'id')
                if (field == 'page' and value > 1_000_000) or (field == 'page_size' and value > 100):
                    raise ApiError('Пагинация reporting API превышает допустимый предел.')
            elif field in ('start_date', 'end_date'):
                if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                    raise ApiError('Дата должна иметь формат ISO YYYY-MM-DD.')
                try:
                    date.fromisoformat(value)
                except ValueError:
                    raise ApiError('Некорректная календарная дата reporting API.') from None
            elif field in ('stream', 'native_compaction_v2', 'include_trend',
                           'include_model_stats', 'include_group_stats'):
                cls._report_scalar(value, 'bool')
                value = 'true' if value else 'false'
            else:
                if field in ('request_type', 'billing_type', 'billing_mode') and type(value) is int:
                    cls._report_scalar(value, 'count')
                elif (
                    not isinstance(value, str) or not value.strip() or len(value) > 256
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)
                ):
                    raise ApiError('Некорректный строковый параметр reporting API.')
                if field == 'sort_order' and value not in ('asc', 'desc'):
                    raise ApiError('Порядок сортировки должен быть asc или desc.')
            result[field] = value
        if result.get('start_date') and result.get('end_date') and result['start_date'] > result['end_date']:
            raise ApiError('Начало периода должно быть не позже его конца.')
        return result

    def _report_get(self, path: str, token: str, params: dict[str, Any]) -> Any:
        return self._get(path, token, **self._report_query(path, params))

    @classmethod
    def _usage_row(cls, data: Any) -> dict:
        return cls._report_object(data, {
            'id': 'id', 'created_at': 'string', 'api_key': cls._identity, 'group': cls._identity,
            'model': 'string', 'reasoning_effort': 'string?', 'inbound_endpoint': 'string',
            'ip_address': 'string', 'request_type': 'enum', 'stream': 'bool',
            'openai_ws_mode': 'bool', 'native_compaction_v2': 'bool', 'billing_mode': 'enum',
            'input_tokens': 'count', 'output_tokens': 'count', 'cache_read_tokens': 'count',
            'cache_creation_tokens': 'count', 'rate_multiplier': 'number',
            'actual_cost': 'number', 'total_cost': 'number', 'first_token_ms': 'number?',
            'duration_ms': 'number?', 'user_agent': 'string',
        }, required=('id',))

    def usage(self, token: str, **params: Any) -> dict:
        """Прочитать одну ограниченную страницу журнала использования."""
        data = self._report_get('/usage', token, params)
        result = self._report_object(data, {
            'items': lambda value: self._report_list(value, self._usage_row), 'total': 'count',
        }, required=('items', 'total'))
        page_size = params.get('page_size')
        limit = 100 if page_size is None else page_size
        if len(result['items']) > limit or len(result['items']) > result['total']:
            raise ApiError('Некорректная пагинация журнала использования.')
        return result

    def usage_stats(self, token: str, **params: Any) -> dict:
        """Прочитать агрегаты журнала и метрики endpoints."""
        return self._report_object(self._report_get('/usage/stats', token, params), {
            **_METRICS,
            'endpoints': lambda value: self._report_list(
                value, lambda row: self._series_row(row, 'endpoint', 'inbound_endpoint'),
            ),
        }, required=('total_requests',))

    def usage_trend(self, token: str, **params: Any) -> dict:
        """Прочитать точки временного ряда без синтеза пропущенных метрик."""
        return self._report_object(self._report_get('/usage/dashboard/trend', token, params), {
            'trend': lambda value: self._report_list(
                value, lambda row: self._series_row(row, 'date', 'time', 'hour', 'day', 'timestamp'),
            ),
        }, required=('trend',))

    def usage_models(self, token: str, **params: Any) -> dict:
        """Прочитать агрегаты по моделям."""
        return self._report_object(self._report_get('/usage/dashboard/models', token, params), {
            'models': lambda value: self._report_list(value, lambda row: self._series_row(row, 'model')),
        }, required=('models',))

    @classmethod
    def _group_stats_row(cls, data: Any) -> dict:
        return cls._report_object(data, {
            **_SERIES_METRICS, 'group_id': 'id', 'group_name': 'string',
        })

    def usage_snapshot(self, token: str, **params: Any) -> dict:
        """Прочитать snapshot; include_* передаёт вызывающий код."""
        sections = {
            'trend': 'include_trend', 'groups': 'include_group_stats', 'models': 'include_model_stats',
        }
        required = tuple(field for field, flag in sections.items() if params.get(flag) is True)
        result = self._report_object(self._report_get('/usage/dashboard/snapshot-v2', token, params), {
            'trend': lambda value: self._report_list(
                value, lambda row: self._series_row(row, 'date', 'time', 'hour', 'day', 'timestamp'),
            ),
            'groups': lambda value: self._report_list(value, self._group_stats_row),
            'models': lambda value: self._report_list(value, lambda row: self._series_row(row, 'model')),
        }, required=required)
        if not result and not all(params.get(flag) is False for flag in sections.values()):
            raise ApiError('Сервер не вернул ни одной секции snapshot.')
        return result

    @classmethod
    def _key_usage_stats(cls, data: Any) -> dict:
        if not isinstance(data, dict) or any(
            not isinstance(key, str) or not key.isascii() or not key.isdecimal() or key.startswith('0')
            for key in data
        ):
            raise ApiError('Некорректные идентификаторы статистики ключей.')
        return {key: cls._report_object(row, {
            'today_actual_cost': 'number', 'total_actual_cost': 'number',
        }) for key, row in data.items()}

    def key_usage(self, token: str, api_key_ids: list[int]) -> dict:
        """Прочитать расходы ключей; total_actual_cost сохранить под серверным именем."""
        if not isinstance(api_key_ids, list) or any(type(key) is not int or key <= 0 for key in api_key_ids):
            raise ApiError('Нужен список положительных целых идентификаторов API-ключей.')
        data = self.http.request(
            'POST', self.MANAGEMENT + '/usage/dashboard/api-keys-usage',
            token=token, body={'api_key_ids': list(api_key_ids)},
        )
        return self._report_object(data, {'stats': self._key_usage_stats}, required=('stats',))
