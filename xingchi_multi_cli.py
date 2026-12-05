"""Локальный CLI SQLite-очереди; сетевую работу выполняет только JobManager."""

from __future__ import annotations

import argparse
import math
import os
import sys
from pathlib import Path
from typing import Any

from xingchi_accounts import AccountBook, AccountsError
from xingchi_api import Service
from xingchi_jobs import JobError, JobManager
from xingchi_repository import Repository
from xingchi_tor import verify_required_route

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "data" / "client.sqlite3"
LEGACY_JSON = HERE / "data" / "accounts.json"
LEGACY_JSONL = HERE / "data" / "account.jsonl"
POLL_INTERVAL = 0.25


def _integer(value: str, low: int, high: int) -> int:
    """Разобрать целое в разрешённом диапазоне."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужно целое число.") from None
    if not low <= number <= high:
        raise argparse.ArgumentTypeError(f"Допустимо от {low} до {high}.")
    return number


def _count(value: str) -> int:
    return _integer(value, 1, 100000)


def _workers(value: str) -> int:
    return _integer(value, 1, 8)


def _attempts(value: str) -> int:
    return _integer(value, 1, 10)


def _port(value: str) -> int:
    return _integer(value, 1, 65535)


def _interval(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Нужен числовой интервал.") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(
            "Интервал должен быть конечным и неотрицательным."
        )
    return number


def _nonempty(value: str) -> str:
    if not value.strip() or any(not char.isprintable() for char in value):
        raise argparse.ArgumentTypeError(
            "Нужна непустая строка без управляющих символов."
        )
    return value


def parser() -> argparse.ArgumentParser:
    """Создать парсер всех локальных команд и параметров заданий."""
    result = argparse.ArgumentParser(
        description="SQLite-очередь собственного сервиса/стенда."
    )
    result.add_argument("--db", type=Path, default=DEFAULT_DB, help="Путь SQLite-базы.")
    commands = result.add_subparsers(dest="command", required=True)
    for name in (
        "register",
        "checkin",
        "refresh",
        "status",
        "resume",
        "stop",
        "keys",
        "dashboard",
        "menu",
    ):
        command = commands.add_parser(name)
        command.add_argument("--db", type=Path, default=argparse.SUPPRESS)
    for name in ("register", "checkin", "refresh"):
        command = commands.choices[name]
        command.add_argument(
            "--execution-mode",
            choices=("browser", "http"),
            default=None,
            help="Исполнитель; без параметра используется режим менеджера (browser).",
        )
        command.add_argument(
            "--workers", type=_workers, default=1, help="Потоков: 1–8."
        )
        command.add_argument(
            "--interval",
            type=_interval,
            default=1.0,
            help="Общий интервал запросов, секунды.",
        )
        command.add_argument(
            "--max-attempts", type=_attempts, default=3, help="Предел попыток: 1–10."
        )
    register = commands.choices["register"]
    register.add_argument("-n", "--count", type=_count, default=1)
    register.add_argument("--mail", choices=("mailtm", "tinyhost"), default="tinyhost")
    register.add_argument("--key-name", type=_nonempty, default="zcode-primary")
    register.add_argument("--group", type=_nonempty, default="GPT公益")
    for name in ("checkin", "refresh"):
        commands.choices[name].add_argument(
            "--email",
            type=_nonempty,
            action="append",
            help="Повторите для выбора нескольких аккаунтов.",
        )
    commands.choices["status"].add_argument("--job", type=_nonempty)
    for name in ("resume", "stop"):
        commands.choices[name].add_argument("--job", type=_nonempty, required=True)
    commands.choices["keys"].add_argument(
        "--reveal", action="store_true", help="Явно вывести полные API-ключи."
    )
    dashboard = commands.choices["dashboard"]
    dashboard.add_argument("--port", type=_port, default=8765)
    dashboard.add_argument("--no-browser", action="store_true")
    commands.choices["menu"].add_argument("--action", choices=("register", "checkin"))
    return result


def _open_repository(path: Path) -> Repository:
    """Импортировать старые источники, никогда не записывая в JSON/JSONL."""
    requested = Path(path).resolve()
    source = requested if requested.suffix.casefold() == ".json" else None
    target = requested.with_suffix(".sqlite3") if source else requested
    repo = Repository(target)
    sources = [LEGACY_JSON]
    if source is not None:
        sources.append(source)
    imported: set[Path] = set()
    for candidate in sources:
        candidate = candidate.resolve()
        if candidate in imported:
            continue
        imported.add(candidate)
        if candidate.exists():
            repo.import_json(candidate)
    legacy = AccountBook.latest_legacy(LEGACY_JSONL)
    if legacy and legacy.get("email"):
        with repo.locked():
            if repo.find(legacy["email"]) is None:
                repo.upsert(legacy)
    return repo


def _text(value: object) -> str:
    """Убрать управляющие последовательности из табличных меток."""
    return "".join(char if char.isprintable() else " " for char in str(value))


def _mask_key(value: object) -> str:
    """Оставить части только достаточно длинного API-ключа."""
    if not isinstance(value, str) or not value:
        return "-"
    if len(value) <= 12:
        return "MASKED [скрыт]"
    return f"MASKED {_text(value[:6])}…{_text(value[-4:])}"


def _keys_text(accounts: list[dict[str, Any]], *, reveal: bool = False) -> str:
    """Показать ключи только по явному запросу, без паролей и mailbox."""
    lines = ["Email\tAPI-ключ\tAPI base URL"]
    for row in accounts:
        key = row.get("api_key")
        shown = (
            _text(key) if reveal and isinstance(key, str) and key else _mask_key(key)
        )
        url = row.get("api_base_url") or Service.INFERENCE
        lines.append(f"{_text(row.get('email', '-'))}\t{shown}\t{_text(url)}")
    lines.append(f"Всего аккаунтов: {len(accounts)}")
    return "\n".join(lines)


def _number(row: dict[str, Any], field: str) -> int:
    value = row.get(field, 0)
    return value if type(value) is int and value >= 0 else 0


def _job_text(row: dict[str, Any]) -> str:
    """Печатать только сводку; checkpoint, items и тексты ошибок не выводятся."""
    return (
        f"jobid={_text(row.get('id', '-'))} | {_text(row.get('kind', '-'))} | "
        f"{_text(row.get('status', '-'))} | {_number(row, 'done')}/{_number(row, 'total')} "
        f"готово | failed={_number(row, 'failed')} waiting={_number(row, 'waiting')} "
        f"pending={_number(row, 'pending')} running={_number(row, 'running')}"
    )


def _wait_job(manager: JobManager, job_id: str) -> int:
    """Ждать фонового прохода; Ctrl+C сохраняет checkpoint перед exit 130."""
    interrupted = False
    previous: str | None = None
    while True:
        try:
            snapshot = manager.status(job_id)
            current = _job_text(snapshot)
            if current != previous:
                print(current, flush=True)
                previous = current
            if manager.wait(job_id, timeout=POLL_INTERVAL):
                snapshot = manager.status(job_id)
                current = _job_text(snapshot)
                if current != previous:
                    print(current, flush=True)
                if interrupted:
                    return 130
                success = (
                    snapshot.get("status") == "completed"
                    and _number(snapshot, "done") == _number(snapshot, "total")
                    and all(
                        _number(snapshot, field) == 0
                        for field in ("failed", "waiting", "pending", "running")
                    )
                )
                return 0 if success else 2
        except KeyboardInterrupt:
            if not interrupted:
                interrupted = True
                print(
                    "Остановка запрошена; ожидаю сохранения состояния.",
                    file=sys.stderr,
                    flush=True,
                )
                manager.stop(job_id)


def _job_options(
    args: argparse.Namespace, *, execution_mode: str
) -> dict[str, Any]:
    """Сохранить default менеджера; manual CAPTCHA доступна только HTTP."""
    options: dict[str, Any] = {
        "workers": args.workers,
        "interval": args.interval,
        "max_attempts": args.max_attempts,
    }
    if args.execution_mode is not None:
        options["execution_mode"] = args.execution_mode
    if execution_mode == "http":
        options["captcha_token"] = os.environ.get("XINGCHI_TURNSTILE_TOKEN") or None
    if args.command == "register":
        options.update(
            count=args.count,
            mail_name=args.mail,
            key_name=args.key_name,
            group_name=args.group,
        )
    else:
        options["emails"] = args.email
    return options


def _dispatch(args: argparse.Namespace, repo: Repository) -> int:
    if args.command == "keys":
        print(_keys_text(repo.accounts(), reveal=args.reveal))
        return 0
    if args.command == "dashboard":
        from xingchi_dashboard import serve

        serve(repo, port=args.port, open_browser=not args.no_browser)
        return 0
    manager = JobManager(repo)
    try:
        if args.command in ("register", "checkin", "refresh"):
            mode = args.execution_mode or manager.execution_mode
            job_id = manager.start(
                args.command, **_job_options(args, execution_mode=mode)
            )
            print(f"Задание создано: jobid={_text(job_id)}", flush=True)
            return _wait_job(manager, job_id)
        if args.command == "resume":
            saved_mode = (
                manager.status(args.job).get("execution_mode") or manager.execution_mode
            )
            token = (
                os.environ.get("XINGCHI_TURNSTILE_TOKEN") or None
                if saved_mode == "http"
                else None
            )
            job_id = manager.resume(args.job, captcha_token=token)
            print(f"Задание продолжено: jobid={_text(job_id)}", flush=True)
            return _wait_job(manager, job_id)
        if args.command == "stop":
            manager.stop(args.job)
            print(f"Запрос остановки сохранён: jobid={_text(args.job)}", flush=True)
            return 0
        rows = [manager.status(args.job)] if args.job else manager.jobs()
        for row in rows:
            print(_job_text(row))
        if not rows:
            print("Заданий пока нет.")
        return 0
    finally:
        manager.close()


def _registration_arguments() -> list[str]:
    """Собрать argv внутри Python; ввод никогда не передаётся cmd.exe."""
    mail = input("Почта: 1 — mailtm, 2 — tinyhost [2]: ").strip() or "2"
    if mail not in ("1", "2"):
        raise ValueError("Неверный провайдер")
    count = _count(input("Количество [1]: ").strip() or "1")
    workers = _workers(input("Потоков, 1–8 [1]: ").strip() or "1")
    return [
        "register",
        "--mail",
        "mailtm" if mail == "1" else "tinyhost",
        "--count",
        str(count),
        "--workers",
        str(workers),
    ]


def _checkin_arguments() -> list[str]:
    selected = input("Email через запятую; Enter — все аккаунты: ").strip()
    arguments = ["checkin"]
    if selected:
        for email in selected.split(","):
            arguments.extend(["--email", _nonempty(email.strip())])
    return arguments


def _menu(args: argparse.Namespace) -> int:
    """Обслужить BAT-обёртки безопасным Python-меню без ввода секретов."""
    if args.action:
        arguments = (
            _registration_arguments()
            if args.action == "register"
            else _checkin_arguments()
        )
        return main(["--db", str(args.db), *arguments])
    while True:
        print(
            "\nSQLite-очередь собственного сервиса/стенда\n"
            "1 — Локальная панель\n2 — Регистрация (tinyhost/mailtm)\n"
            "3 — Check-in\n4 — Статус заданий\n5 — Продолжить задание\n"
            "6 — Ключи (MASKED)\n7 — Остановить задание\n0 — Выход\nВыбор"
        )
        choice = input("> ").strip()
        if choice == "0":
            return 0
        try:
            if choice == "1":
                arguments = ["dashboard"]
            elif choice == "2":
                arguments = _registration_arguments()
            elif choice == "3":
                arguments = _checkin_arguments()
            elif choice == "4":
                arguments = ["status"]
            elif choice in ("5", "7"):
                job_id = _nonempty(input("jobid: ").strip())
                arguments = ["resume" if choice == "5" else "stop", "--job", job_id]
            elif choice == "6":
                arguments = ["keys"]
            else:
                print("Неизвестный пункт меню.")
                continue
        except (ValueError, argparse.ArgumentTypeError):
            print("Неверные параметры; повторите ввод.", file=sys.stderr)
            continue
        code = main(["--db", str(args.db), *arguments])
        if code == 130:
            return 130
        print(f"Код завершения: {code}")


def main(argv: list[str] | None = None) -> int:
    """Вернуть 0 при успехе, 2 при ошибке/ожидании, 130 при прерывании."""
    args = parser().parse_args(argv)
    try:
        verify_required_route()
    except (RuntimeError, ValueError):
        print("Ошибка Tor: маршрут через прокси не подтверждён.", file=sys.stderr)
        return 2
    try:
        if args.command == "menu":
            return _menu(args)
        return _dispatch(args, _open_repository(args.db))
    except (KeyboardInterrupt, EOFError):
        print("Остановлено; сохранённое состояние остаётся в SQLite.", file=sys.stderr)
        return 130
    except AccountsError:
        print(
            "Ошибка хранилища или импорта. Проверьте формат источников и доступ к SQLite.",
            file=sys.stderr,
        )
        return 2
    except JobError:
        print(
            "Операция отклонена менеджером: проверьте jobid, параметры и владельца задания через status.",
            file=sys.stderr,
        )
        return 2
    except Exception:  # noqa: BLE001 - граница CLI скрывает секреты исключений.
        # Исключение от зависимости может содержать пароль, токен или тело HTTP.
        print(
            "Ошибка выполнения. Состояние задания проверьте командой status; секреты скрыты.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
