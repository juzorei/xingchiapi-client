"""SQLite-реестр аккаунтов и атомарные checkpoint пакетных заданий."""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import unicodedata
from typing import Any

from xingchi_accounts import AccountBook, AccountsError

SITE = "https://xingchiapi.com"


class RepositoryError(AccountsError):
    """Ошибка локального хранилища без содержимого аккаунта."""


def utc_now() -> str:
    """Вернуть UTC ISO timestamp, пригодный для JSON."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def normalize_email(email: str) -> str:
    """Проверить и нормализовать идентификатор аккаунта."""
    if not isinstance(email, str):
        raise RepositoryError("Email должен быть строкой.")
    normalized = unicodedata.normalize("NFKC", email.strip()).casefold()
    if (
        normalized.count("@") != 1
        or not all(normalized.split("@"))
        or any(char.isspace() or unicodedata.category(char) in ("Cc", "Cf", "Cs")
               for char in normalized)
    ):
        raise RepositoryError("Некорректный email аккаунта.")
    return normalized


def _clean(value: Any) -> Any:
    """Не переносить одноразовые токены даже из вложенного checkpoint."""
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()
                if key not in ("access_token", "captcha_token", "turnstile_token", "checkin_amount")}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def encode(value: Any) -> str:
    """Сериализовать только корректный конечный JSON без вывода содержимого."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        raise RepositoryError("Состояние не является корректным JSON.") from None


class Repository:
    """Реестр одного сайта; каждое обращение использует отдельное соединение.

    Транзакции ограничены операциями SQLite. Совместимый ``locked`` не захватывает
    SQL-транзакцию: сетевые операции нельзя помещать под блокировку реестра.
    Единственного исполнителя заданий отдельно защищает ОС-блокировка JobManager.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(descriptor)
            with self._connection() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        site TEXT NOT NULL,
                        email TEXT NOT NULL,
                        state_json TEXT NOT NULL,
                        PRIMARY KEY (site, email)
                    );
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        total INTEGER NOT NULL,
                        params_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        error TEXT,
                        pause_until REAL NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS job_items (
                        id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL REFERENCES jobs(id),
                        position INTEGER NOT NULL,
                        email TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        stage TEXT,
                        error TEXT,
                        state_json TEXT NOT NULL DEFAULT '{}',
                        UNIQUE(job_id, position),
                        UNIQUE(job_id, email)
                    );
                    CREATE INDEX IF NOT EXISTS job_items_claim
                        ON job_items(job_id, status, position);
                """)
        except (OSError, sqlite3.Error):
            raise RepositoryError("Не удалось открыть SQLite-хранилище.") from None

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=10000")
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
        except sqlite3.Error:
            raise RepositoryError("Не удалось выполнить операцию SQLite.") from None
        finally:
            if connection is not None:
                connection.close()

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """Открыть короткую транзакцию в вызывающем потоке."""
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Сохранить совместимость; каждое изменение само по себе атомарно."""
        yield

    @staticmethod
    def _decode(raw: str) -> dict[str, Any]:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            raise RepositoryError("Повреждено сохранённое состояние.") from None
        if not isinstance(value, dict):
            raise RepositoryError("Повреждено сохранённое состояние.")
        return value

    @staticmethod
    def _validate(state: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(state, dict):
            raise RepositoryError("Снимок аккаунта должен быть объектом.")
        clean = _clean(state)
        if clean.get("site") != SITE:
            raise RepositoryError("Сохранённое состояние относится к другому сайту.")
        clean["email"] = normalize_email(clean.get("email"))
        # Проверяется одна запись: старый MAX_ACCOUNTS не ограничивает новую БД.
        try:
            AccountBook._validate({"version": 1, "accounts": [clean]})
        except AccountsError:
            raise RepositoryError("В состоянии отсутствуют корректные site/email/password.") from None
        encode(clean)
        return clean

    def _upsert(self, connection: sqlite3.Connection, state: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(state, dict):
            raise RepositoryError("Снимок аккаунта должен быть объектом.")
        email = normalize_email(state.get("email"))
        site = state.get("site", SITE)
        if site != SITE:
            raise RepositoryError("Сохранённое состояние относится к другому сайту.")
        existing = connection.execute(
            "SELECT state_json FROM accounts WHERE site=? AND email=?", (site, email)
        ).fetchone()
        merged = self._decode(existing[0]) if existing else {}
        merged.update(state)
        merged.setdefault("site", SITE)
        merged.setdefault("created_at", utc_now())
        clean = self._validate(merged)
        connection.execute(
            "INSERT INTO accounts(site,email,state_json) VALUES(?,?,?) "
            "ON CONFLICT(site,email) DO UPDATE SET state_json=excluded.state_json",
            (site, email, encode(clean)),
        )
        return clean

    def accounts(self) -> list[dict[str, Any]]:
        """Прочитать независимые снимки всех аккаунтов без потолка JSON-реестра."""
        with self._transaction() as connection:
            return [self._decode(row[0]) for row in connection.execute(
                "SELECT state_json FROM accounts WHERE site=? ORDER BY email", (SITE,)
            )]

    def count(self) -> int:
        """Посчитать аккаунты текущего сайта."""
        with self._transaction() as connection:
            return int(connection.execute("SELECT count(*) FROM accounts WHERE site=?", (SITE,)).fetchone()[0])

    def find(self, email: str) -> dict[str, Any] | None:
        """Найти аккаунт по нормализованному email."""
        key = normalize_email(email)
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT state_json FROM accounts WHERE site=? AND email=?", (SITE, key)
            ).fetchone()
            return self._decode(row[0]) if row else None

    def upsert(self, state: dict[str, Any]) -> dict[str, Any]:
        """Атомарно объединить снимок с существующим аккаунтом."""
        with self._transaction(write=True) as connection:
            return self._upsert(connection, state)

    def update(self, email: str, **changes: Any) -> dict[str, Any]:
        """Изменить поля аккаунта; None сохраняется как JSON null."""
        key = normalize_email(email)
        if "email" in changes and normalize_email(changes["email"]) != key:
            raise RepositoryError("Нельзя сменить email существующего аккаунта.")
        with self._transaction(write=True) as connection:
            row = connection.execute(
                "SELECT state_json FROM accounts WHERE site=? AND email=?", (SITE, key)
            ).fetchone()
            if row is None:
                raise RepositoryError("Аккаунт отсутствует в реестре.")
            state = self._decode(row[0])
            state.update(changes)
            return self._upsert(connection, state)

    def delete(self, email: str) -> bool:
        """Удалить аккаунт атомарно; повторный вызов безопасен и возвращает False."""
        key = normalize_email(email)
        with self._transaction(write=True) as connection:
            cursor = connection.execute(
                "DELETE FROM accounts WHERE site=? AND email=?", (SITE, key)
            )
            return cursor.rowcount > 0

    def import_json(self, path: Path) -> int:
        """Импортировать старый accounts.json без изменения источника и актуальных строк."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            raise RepositoryError("Не удалось прочитать JSON-реестр для импорта.") from None
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise RepositoryError("Неизвестный формат JSON-реестра.")
        if not isinstance(data.get("accounts"), list):
            raise RepositoryError("Некорректный список аккаунтов для импорта.")
        rows = [self._validate(row) for row in data["accounts"]]
        identities = {(row["site"], row["email"]) for row in rows}
        if len(identities) != len(rows):
            raise RepositoryError("В импорте повторяется email аккаунта.")
        inserted = 0
        with self._transaction(write=True) as connection:
            for row in rows:
                row.setdefault("created_at", utc_now())
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO accounts(site,email,state_json) VALUES(?,?,?)",
                    (row["site"], row["email"], encode(row)),
                )
                inserted += cursor.rowcount
        return inserted
