"""Реестр нескольких аккаунтов: один JSON-файл, атомарная запись, резервные копии."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
import json
import os
from pathlib import Path
import shutil
import time
import unicodedata
import uuid


class AccountsError(Exception):
    """Ошибка реестра без раскрытия хранящихся секретов."""


_ACCOUNT_FIELDS = frozenset({
    "site", "email", "password", "stage", "api_key", "api_key_name", "api_group",
    "api_keys", "api_key_pending_group_id", "api_key_pending_name",
    "api_base_url", "check_in", "checkin_pending", "models", "mailbox", "created_at",
    "email_verification", "check_in_checked_at", "check_in_date", "checkin_pending_date",
    "balance", "balance_checked_at", "balance_error", "last_error",
})
_MAILBOX_FIELDS = frozenset({"provider", "local", "domain", "address", "password"})
MAX_ACCOUNTS = 500


def _atomic_write(path: Path, payload: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _clean_text(value: object) -> bool:
    return bool(value) and not any(
        unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in str(value)
    )


class AccountBook:
    """Коллекция полных состояний аккаунтов, адресуемых по email."""

    def __init__(self, path: Path, *, backup_keep: int = 5) -> None:
        self.path = Path(path).resolve()
        self.backup_keep = backup_keep

    # --- чтение -----------------------------------------------------------
    def _read(self) -> dict[str, dict]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError:
            raise AccountsError("Не удалось прочитать реестр аккаунтов.") from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise AccountsError("Реестр аккаунтов повреждён; восстановите из .bak-копии.") from None
        return self._validate(data)

    @staticmethod
    def _validate(data: object) -> dict[str, dict]:
        if not isinstance(data, dict) or data.get("version") != 1:
            raise AccountsError("Неизвестный формат реестра аккаунтов.")
        rows = data.get("accounts")
        if not isinstance(rows, list) or len(rows) > MAX_ACCOUNTS:
            raise AccountsError("Некорректный список аккаунтов в реестре.")
        result: dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise AccountsError("Элемент реестра не является объектом.")
            for field in ("email", "password", "site"):
                if not isinstance(row.get(field), str) or not row[field]:
                    raise AccountsError("В реестре у аккаунта отсутствуют email/site/password.")
            email = row["email"].strip().lower()
            if not _clean_text(email) or "@" not in email:
                raise AccountsError("Некорректный email в реестре аккаунтов.")
            if email in result:
                raise AccountsError("В реестре повторяется один и тот же email.")
            result[email] = row
        return result

    def accounts(self) -> list[dict]:
        return list(self._read().values())

    def count(self) -> int:
        return len(self._read())

    def find(self, email: str) -> dict | None:
        return self._read().get(email.strip().lower())

    # --- запись -----------------------------------------------------------
    def _write(self, accounts: dict[str, dict]) -> None:
        if len(accounts) > MAX_ACCOUNTS:
            raise AccountsError("Превышен предел числа аккаунтов в реестре.")
        payload = json.dumps(
            {"version": 1, "accounts": list(accounts.values())},
            ensure_ascii=False, indent=2,
        ).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            backup = self.path.with_name(f"{self.path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
            try:
                shutil.copy2(self.path, backup)
            except OSError:
                raise AccountsError("Не удалось сделать резервную копию реестра.") from None
            self._prune_backups()
        try:
            _atomic_write(self.path, payload)
        except OSError:
            raise AccountsError("Не удалось сохранить реестр аккаунтов.") from None

    def _prune_backups(self) -> None:
        pattern = f"{self.path.name}.*.bak"
        backups = sorted(self.path.parent.glob(pattern))
        for stale in backups[: max(0, len(backups) - self.backup_keep)]:
            try:
                stale.unlink()
            except OSError:
                pass

    @staticmethod
    def _trim(state: dict) -> dict:
        row = {key: value for key, value in state.items() if key in _ACCOUNT_FIELDS}
        row.pop("access_token", None)
        row.pop("captcha_token", None)
        row.pop("checkin_amount", None)
        mailbox = row.get("mailbox")
        if isinstance(mailbox, dict):
            row["mailbox"] = {k: v for k, v in mailbox.items() if k in _MAILBOX_FIELDS}
        return row

    def upsert(self, state: dict) -> dict:
        """Сохранить снимок аккаунта по email внутри уже взятой блокировки."""
        if not isinstance(state, dict):
            raise AccountsError("Снимок аккаунта должен быть объектом.")
        email = state.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise AccountsError("В снимке отсутствует email.")
        accounts = self._read()
        key = email.strip().lower()
        existing = accounts.get(key, {})
        if existing and existing.get("site") != state.get("site"):
            raise AccountsError("Нельзя сменить сайт у существующего аккаунта.")
        merged = dict(existing)
        merged.update(self._trim(state))
        merged["email"] = email
        if "created_at" not in merged:
            merged["created_at"] = existing.get("created_at") or time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
            )
        accounts[key] = merged
        self._write(accounts)
        return merged

    def remove(self, email: str) -> bool:
        accounts = self._read()
        key = email.strip().lower()
        if key not in accounts:
            return False
        del accounts[key]
        self._write(accounts)
        return True

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Эксклюзивная блокировка sidecar-файлом рядом с реестром."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = Path(str(self.path) + ".lock")
        try:
            descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise AccountsError(
                "Реестр уже используется другим запуском. Удалите файл блокировки "
                f"{lock.name}, если клиент точно не работает."
            ) from None
        except OSError:
            raise AccountsError("Не удалось создать блокировку реестра.") from None
        token = uuid.uuid4().hex.encode("ascii")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(token)
                stream.flush()
            yield
        finally:
            try:
                if lock.read_bytes() == token:
                    lock.unlink()
            except OSError:
                pass

    # --- обновление -------------------------------------------------------
    def update(self, email: str, **changes: object) -> dict:
        """Точечно изменить поля существующего аккаунта."""
        accounts = self._read()
        key = email.strip().lower()
        if key not in accounts:
            raise AccountsError("Аккаунт отсутствует в реестре.")
        accounts[key].update(changes)
        dropped = {k for k, v in changes.items() if v is None}
        for field in dropped:
            accounts[key].pop(field, None)
        self._write(accounts)
        return accounts[key]

    # --- миграция ---------------------------------------------------------
    @staticmethod
    def latest_legacy(path: Path) -> dict | None:
        """Последний снимок старого журнала JSONL без записи в реестр."""
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            raise AccountsError("Не удалось прочитать старый журнал JSONL.") from None
        latest: dict | None = None
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise AccountsError("Старый журнал JSONL содержит повреждённую строку.") from None
            if isinstance(row, dict):
                latest = row
        return latest

    def import_legacy_jsonl(self, path: Path) -> dict | None:
        """Перенести последний снимок старого журнала JSONL в реестр."""
        latest = self.latest_legacy(path)
        if latest is None:
            return None
        return self.upsert(latest)
