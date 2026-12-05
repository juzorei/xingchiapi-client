"""CLI регистрации, продолжения и проверки одного аккаунта Xingchi."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from xingchi_api import Service
from xingchi_checkin import CheckinRunner
from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError
from xingchi_state import StateError, StateStore, import_legacy
from xingchi_tor import verify_required_route

DEFAULT_STATE = Path(__file__).resolve().parent / 'data' / 'account.jsonl'


def summary(state: dict, path: Path) -> dict:
    key = state.get('api_key')
    masked = key[:6] + '…' + key[-4:] if isinstance(key, str) and len(key) >= 24 else None
    return {
        'email': state.get('email'),
        'stage': state.get('stage'),
        'api_key_masked': masked,
        'api_base_url': 'https://api.xingchiapi.com/v1',
        'models': state.get('models', []),
        'state_file': str(path.resolve()),
    }


def checkin_summary(state: dict, path: Path) -> dict:
    source = state.get('check_in')
    status: dict[str, object] = {}
    if isinstance(source, dict):
        for field in ('enabled', 'claimed_today'):
            if type(source.get(field)) is bool:
                status[field] = source[field]
        for field in ('amount', 'total_amount'):
            value = source.get(field)
            if type(value) is int and value >= 0:
                status[field] = value
            elif type(value) is float and math.isfinite(value) and value >= 0:
                status[field] = value
        count = source.get('total_count')
        if type(count) is int and count >= 0:
            status['total_count'] = count
    result = {
        'email': state.get('email'),
        'stage': state.get('stage'),
        'claimed_today': status.get('claimed_today') is True,
        'check_in': status,
        'state_file': str(path.resolve()),
    }
    amount = state.get('checkin_amount')
    if type(amount) is int and amount >= 0:
        result['amount'] = amount
    elif type(amount) is float and math.isfinite(amount) and amount >= 0:
        result['amount'] = amount
    return result


def checkin_text(output: dict) -> str:
    """Человекочитаемый итог check-in для запуска по кнопке."""
    status = output.get('check_in') if isinstance(output.get('check_in'), dict) else {}
    lines = [
        f'Аккаунт: {output.get("email")}',
        'Отметка за сегодня: ' + ('получена' if output.get('claimed_today') is True else 'не получена'),
    ]
    amount = output.get('amount')
    if amount is not None:
        lines.append(f'Начислено за отметку: {amount:g}')
    if status.get('total_amount') is not None:
        lines.append(f'Всего накоплено: {status["total_amount"]:g}')
    if status.get('total_count') is not None:
        lines.append(f'Дней отмечено: {status["total_count"]}')
    lines.append(f'Журнал: {output.get("state_file")}')
    return '\n'.join(lines)


def provision_text(output: dict) -> str:
    """Человекочитаемый итог регистрации или продолжения для запуска по кнопке."""
    models = output.get('models') or []
    lines = [
        f'Аккаунт: {output.get("email")}',
        f'Этап: {output.get("stage")}',
        f'API-ключ: {output.get("api_key_masked") or "нет"}',
    ]
    if models:
        preview = ', '.join(models[:5]) + (' …' if len(models) > 5 else '')
        lines.append(f'Моделей доступно: {len(models)} ({preview})')
    lines.append(f'Журнал: {output.get("state_file")}')
    return '\n'.join(lines)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description='Регистрация и обслуживание одного аккаунта Xingchi API.')
    commands = result.add_subparsers(dest='command', required=True)
    for name, help_text in (
        ('run', 'Создать аккаунт или продолжить сохранённый сценарий.'),
        ('status', 'Проверить сохранённый API-ключ через каталог моделей.'),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument('--state', type=Path, default=DEFAULT_STATE, help='Секретный журнал JSONL.')
        command.add_argument('--import-state', type=Path, help='Импорт старого JSON без изменения источника.')
    run = commands.choices['run']
    run.add_argument('--email', help='Адрес для одного нового аккаунта; при продолжении необязателен.')
    run.add_argument('--key-name', default='zcode-primary')
    run.add_argument('--group', default='GPT公益')
    run.add_argument('--format', choices=('json', 'text'), default='json', help='Формат вывода.')
    checkin = commands.add_parser('checkin', help='Выполнить только check-in сохранённого аккаунта.')
    checkin.add_argument('--state', type=Path, default=DEFAULT_STATE, help='Секретный журнал JSONL.')
    checkin.add_argument('--format', choices=('json', 'text'), default='json', help='Формат вывода.')
    for command in commands.choices.values():
        command.add_argument(
            '--execution-mode', choices=('browser', 'http'), default='browser',
            help='Исполнитель: browser по умолчанию; http для прямого HTTP API.',
        )
    return result


@contextmanager
def _api_scope(execution_mode: str, *, account_id: str | None = None) -> Iterator[Service]:
    """Выдать сервис и закрыть service перед runtime при любом выходе."""
    with ExitStack() as stack:
        if execution_mode == 'http':
            api = Service()
        else:
            try:
                from xingchi_browser_runtime import BrowserRuntime
                from xingchi_browser_service import BrowserService
            except ImportError:
                raise ApiError('Браузерный исполнитель недоступен. Проверьте установку зависимостей.') from None
            runtime = BrowserRuntime(max_contexts=1, headed=True)
            stack.callback(runtime.close)
            api = BrowserService(runtime, account_id=account_id)
        close = getattr(api, 'close', None)
        if callable(close):
            stack.callback(close)
        yield api


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        verify_required_route()
    except (RuntimeError, ValueError):
        print('Ошибка Tor: маршрут через прокси не подтверждён.', file=sys.stderr)
        return 2
    try:
        store = StateStore(args.state)
        with store.locked():
            state = store.load()
            if state and state.get('site') != Provisioner.SITE:
                raise StateError('Сохранённое состояние относится к другому сайту.')
            if args.command != 'checkin' and args.import_state is not None:
                if args.import_state.resolve() == args.state.resolve():
                    raise StateError('Источник импорта и журнал должны быть разными файлами.')
                imported = import_legacy(args.import_state)
                if imported.get('site') != Provisioner.SITE:
                    raise StateError('Импортируемое состояние относится к другому сайту.')
                if state:
                    if state.get('email') != imported.get('email') or state.get('site') != imported.get('site'):
                        raise StateError('Журнал уже принадлежит другому аккаунту; импорт остановлен.')
                else:
                    store.append(imported)
                    state = imported
            account_id = state.get('email') or getattr(args, 'email', None)
            with _api_scope(args.execution_mode, account_id=account_id) as api:
                if args.command == 'status':
                    key = state.get('api_key')
                    if not isinstance(key, str) or not key.startswith('sk-') or len(key) < 24:
                        raise FlowError('В журнале нет полного API-ключа для проверки.')
                    state = dict(state)
                    state['models'] = api.models(key)
                    output = summary(state, args.state)
                elif args.command == 'checkin':
                    state = CheckinRunner(api, store).run(
                        captcha_token=(
                            os.environ.get('XINGCHI_TURNSTILE_TOKEN')
                            if args.execution_mode == 'http' else None
                        ),
                    )
                    output = checkin_summary(state, args.state)
                else:
                    state = Provisioner(api, store).run(
                        email=args.email, password=os.environ.get('XINGCHI_PASSWORD'),
                        key_name=args.key_name, group_name=args.group,
                        captcha_token=(
                            os.environ.get('XINGCHI_TURNSTILE_TOKEN')
                            if args.execution_mode == 'http' else None
                        ),
                    )
                    output = summary(state, args.state)
            if getattr(args, 'format', 'json') == 'text':
                print(checkin_text(output) if args.command == 'checkin' else provision_text(output))
            else:
                print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except (ApiError, FlowError, StateError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        if isinstance(exc, ApiError) and exc.uncertain:
            if args.command == 'checkin':
                print('Результат check-in неизвестен. Pending сохранён; при следующем запуске статус будет сверён без повтора POST.', file=sys.stderr)
            else:
                print('Результат последней операции неизвестен. Этап сохранён; повторный run проверит серверное состояние.', file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print('Ошибка чтения, записи или параметров. Проверьте пути, права доступа и формат состояния.', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print('Остановлено. Сохранённый журнал можно использовать для продолжения.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
