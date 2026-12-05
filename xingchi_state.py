"""Журнал полных состояний одного аккаунта без HTTP и CLI.

Весь цикл чтения и изменения состояния следует выполнять внутри locked().
Секреты хранятся открытым текстом; существующие записи не исправляются.
"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
import hashlib
import json
import math
import os
from pathlib import Path
import unicodedata
import uuid


class StateError(Exception):
    """Ошибка состояния без включения его секретных значений."""


_LEGACY_FIELDS = frozenset(
    {
        "site", "email", "password", "stage", "api_key", "api_key_name",
        "api_group", "api_keys", "api_key_pending_group_id", "api_key_pending_name",
        "api_base_url", "check_in",
    }
)


def _validate_json(value: object, parents: set[int]) -> None:
    if value is None or type(value) in (bool, int):
        return
    if type(value) is str:
        value.encode("utf-8")
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) not in (dict, list) or id(value) in parents:
        raise ValueError("Недопустимое значение JSON.")
    parents.add(id(value))
    try:
        if isinstance(value, dict):
            if any(type(key) is not str for key in value):
                raise ValueError("Ключи объекта должны быть строками.")
            for key in value:
                _validate_json(key, parents)
            values = value.values()
        else:
            values = value
        for item in values:
            _validate_json(item, parents)
    finally:
        parents.remove(id(value))


def _validate_state(state: object) -> dict[str, object]:
    if not isinstance(state, dict):
        raise StateError("Состояние должно быть объектом JSON.")
    try:
        _validate_json(state, set())
    except (ValueError, UnicodeError, RecursionError):
        raise StateError("Состояние содержит недопустимые типы или значения JSON.") from None
    for field in ("email", "site", "password"):
        if field not in state:
            continue
        value = state[field]
        if not isinstance(value, str) or not value.strip():
            raise StateError("Поля email, site и password должны быть непустыми строками.")
        if field != "password" and any(
            unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value
        ):
            raise StateError("Управляющие символы в email и site запрещены.")
    return state


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющееся поле JSON.")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("Недопустимая константа JSON.")


def _decode(raw: bytes) -> dict[str, object]:
    try:
        state = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise StateError("Некорректный JSON состояния или кодировка UTF-8.") from None
    return _validate_state(state)


def _check_identity(state: dict[str, object], identity: dict[str, object]) -> None:
    for field in ("email", "site"):
        if field in state:
            if field in identity and state[field] != identity[field]:
                raise StateError("Нельзя менять email или site в существующем журнале.")
            identity[field] = state[field]


def _canonical_path(path: Path) -> Path:
    candidate = Path(path)
    if os.name == "nt" and any(
        part not in (".", "..") and part.endswith((".", " "))
        for part in candidate.parts
    ):
        raise StateError("Компоненты пути Windows не должны оканчиваться точкой или пробелом.")
    try:
        return candidate.resolve()
    except (OSError, RuntimeError):
        raise StateError("Не удалось определить канонический путь журнала.") from None


def _check_single_link(info: os.stat_result) -> None:
    if info.st_nlink > 1:
        raise StateError("Журнал с несколькими жёсткими ссылками не поддерживается.")


def _fsync_directory(path: Path) -> None:
    """Сохранить записи каталога на POSIX; ошибки передать вызывающему коду."""
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


_PREPARATION_ERROR = (
    "Подготовка каталога журнала не завершена. Требуется ручная проверка "
    "маркера подготовки и каталогов перед продолжением."
)


def _release_preparation(
    marker: Path, owned: os.stat_result | None, token: bytes,
) -> None:
    """Удалить только собственный маркер после сохранения каталогов или отката."""
    current = marker.lstat()
    if owned is None or (current.st_dev, current.st_ino) != (owned.st_dev, owned.st_ino):
        raise StateError(_PREPARATION_ERROR)
    if marker.read_bytes() != token:
        raise StateError(_PREPARATION_ERROR)
    marker.unlink()
    _fsync_directory(marker.parent)


class StateStore:
    """Хранилище JSONL; блокировка охватывает весь цикл работы вызывающего кода."""

    def __init__(self, path: Path) -> None:
        self.path: Path = _canonical_path(path)

    def _read(self) -> tuple[dict[str, object], dict[str, object]]:
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            return {}, {}
        except OSError:
            raise StateError("Не удалось открыть журнал состояния для чтения.") from None
        latest: dict[str, object] = {}
        identity: dict[str, object] = {}
        try:
            with stream:
                _check_single_link(os.fstat(stream.fileno()))
                for number, raw in enumerate(stream, 1):
                    try:
                        if not raw.endswith(b"\n"):
                            raise StateError("Незавершённая строка журнала.")
                        latest = _decode(raw)
                        _check_identity(latest, identity)
                    except StateError:
                        raise StateError(
                            f"Журнал повреждён: строка {number}. Сделайте резервную "
                            "копию и исправьте журнал отдельно; автоисправление отключено."
                        ) from None
        except OSError:
            raise StateError("Не удалось прочитать журнал состояния.") from None
        return latest, identity

    def load(self) -> dict[str, object]:
        """Вернуть последний полный снимок после проверки всей истории."""
        return self._read()[0]

    def append(self, state: dict[str, object]) -> None:
        """Добавить снимок, синхронизировать файл и на POSIX его каталог."""
        validated = _validate_state(state)
        _, identity = self._read()
        _check_identity(validated, identity)
        try:
            record = (json.dumps(validated, ensure_ascii=False, allow_nan=False) + "\n").encode(
                "utf-8"
            )
            descriptor = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
                0o600,
            )
            with os.fdopen(descriptor, "ab") as stream:
                _check_single_link(os.fstat(stream.fileno()))
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            _fsync_directory(self.path.parent)
        except (OSError, ValueError, UnicodeError, RecursionError):
            raise StateError(
                "Не удалось сохранить состояние. Перед продолжением проверьте журнал."
            ) from None

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Эксклюзивно занять sidecar; чужую или заменённую блокировку не удалять."""
        self.path = _canonical_path(self.path)
        try:
            _check_single_link(self.path.stat())
        except FileNotFoundError:
            pass
        except OSError:
            raise StateError("Не удалось проверить журнал перед блокировкой.") from None
        lock_path = Path(str(self.path) + ".lock")
        token = uuid.uuid4().hex.encode("ascii")
        created: list[tuple[Path, os.stat_result | None]] = []
        existing = self.path.parent
        marker: Path | None = None
        marker_owned: os.stat_result | None = None
        marker_ready = False
        try:
            missing: list[Path] = []
            while True:
                try:
                    existing.stat()
                except FileNotFoundError:
                    if existing == existing.parent:
                        raise
                    missing.append(existing)
                    existing = existing.parent
                else:
                    break
            if os.name == "posix":
                name = "." + hashlib.sha256(os.fsencode(self.path)).hexdigest() + ".prepare.lock"
                # Discovery предшествует поиску: конкурент мог уже начать mkdir.
                for ancestor in self.path.parents:
                    try:
                        (ancestor / name).lstat()
                    except FileNotFoundError:
                        continue
                    raise StateError(_PREPARATION_ERROR)
                if missing:
                    marker = existing / name
                    try:
                        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    except FileExistsError:
                        raise StateError(_PREPARATION_ERROR) from None
                    with os.fdopen(descriptor, "wb") as stream:
                        marker_owned = os.fstat(stream.fileno())
                        stream.write(token)
                        stream.flush()
                        os.fsync(stream.fileno())
                    _fsync_directory(existing)
                    marker_ready = True
            for directory in reversed(missing):
                try:
                    directory.mkdir()
                except FileExistsError:
                    if not directory.is_dir():
                        raise
                else:
                    created.append((directory, None))
                    created[-1] = (directory, directory.lstat())
            if missing:
                for directory in (*missing, existing):
                    _fsync_directory(directory)
        except OSError:
            if marker is not None and not marker_ready:
                raise StateError(_PREPARATION_ERROR) from None
            try:
                for directory, owned in reversed(created):
                    if owned is None:
                        raise StateError(_PREPARATION_ERROR)
                    try:
                        current = directory.lstat()
                    except FileNotFoundError:
                        continue
                    if (current.st_dev, current.st_ino) != (owned.st_dev, owned.st_ino):
                        raise StateError(_PREPARATION_ERROR)
                    directory.rmdir()
                if marker is not None:
                    for directory in missing:
                        try:
                            directory.lstat()
                        except FileNotFoundError:
                            continue
                        raise StateError(_PREPARATION_ERROR)
                if created:
                    _fsync_directory(existing)
                if marker is not None:
                    _release_preparation(marker, marker_owned, token)
            except (OSError, StateError):
                raise StateError(_PREPARATION_ERROR) from None
            raise StateError("Не удалось создать или синхронизировать каталог журнала.") from None
        if marker is not None:
            try:
                _release_preparation(marker, marker_owned, token)
            except OSError:
                raise StateError(_PREPARATION_ERROR) from None
        try:
            descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise StateError("Журнал уже заблокирован; другой запуск не допускается.") from None
        except OSError:
            raise StateError("Не удалось создать блокировку журнала.") from None
        owned: os.stat_result | None = None
        initialized = False
        try:
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    owned = os.fstat(stream.fileno())
                    stream.write(token)
                    stream.flush()
                initialized = True
            except OSError:
                raise StateError("Не удалось записать блокировку журнала.") from None
            yield
        finally:
            try:
                current = lock_path.lstat()
                if owned is not None and (current.st_dev, current.st_ino) == (
                    owned.st_dev, owned.st_ino
                ):
                    if not initialized or lock_path.read_bytes() == token:
                        lock_path.unlink()
                        try:
                            _fsync_directory(lock_path.parent)
                        except OSError:
                            raise StateError(
                                "Не удалось синхронизировать каталог после удаления блокировки."
                            ) from None
            except FileNotFoundError:
                pass
            except OSError:
                raise StateError("Не удалось освободить блокировку журнала.") from None


def import_legacy(path: Path) -> dict[str, object]:
    """Прочитать один старый объект JSON и вернуть только известные поля."""
    try:
        state = _decode(Path(path).read_bytes())
    except OSError:
        raise StateError("Не удалось прочитать файл импорта.") from None
    if any(field not in state for field in ("email", "password", "site")):
        raise StateError("Для импорта необходимы email, password и site.")
    return {key: value for key, value in state.items() if key in _LEGACY_FIELDS}
