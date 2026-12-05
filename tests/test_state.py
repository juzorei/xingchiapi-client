"""Контракт журнала состояния; используются только временные тестовые данные."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import errno
import importlib
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class StateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.module = importlib.import_module("xingchi_state")
        except ModuleNotFoundError as exc:
            if exc.name != "xingchi_state":
                raise
            self.fail("Модуль xingchi_state ещё не реализован.")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "state.jsonl"
        self.lock_path = self.root / "state.jsonl.lock"
        self.store = self.module.StateStore(self.path)
        self.account: dict[str, object] = {
            "site": "https://example.invalid",
            "email": "account@example.invalid",
            "password": "тестовый-пароль",
            "stage": "prepared",
        }

    def assert_state(
        self, actual: dict[str, object], expected: dict[str, object]
    ) -> None:
        self.assertTrue(actual == expected, "Состояние отличается; значения скрыты.")

    def assert_private_error(self, error: BaseException) -> None:
        rendered = repr(error) + "".join(traceback.format_exception(error))
        for secret in ("тестовый-пароль", "тестовый-api-ключ", "скрытый-токен"):
            self.assertTrue(secret not in rendered, "Ошибка раскрывает секрет.")

    @contextmanager
    def directory_sync_probe(
        self, platform: str, failing_directory: Path | None = None,
        error_number: int = errno.EIO, *, after_creation: Path | None = None,
    ) -> Iterator[list[tuple[str, Path]]]:
        """Эмулировать только дескрипторы каталогов; данные писать реально."""
        events: list[tuple[str, Path]] = []
        directories: dict[int, Path] = {}
        files: dict[int, Path] = {}
        real_open, real_fsync, real_close = os.open, os.fsync, os.close
        facade = SimpleNamespace(**vars(os))
        facade.name = platform
        next_descriptor = -1

        def open_path(path: Path, flags: int, mode: int = 0o777) -> int:
            nonlocal next_descriptor
            target = Path(path).absolute()
            if target.is_dir():
                self.assertEqual(platform, "posix", "Windows открыл каталог для fsync.")
                self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
                descriptor = next_descriptor
                next_descriptor -= 1
                directories[descriptor] = target
                events.append(("open_directory", target))
                return descriptor
            descriptor = real_open(path, flags, mode)
            files[descriptor] = target
            return descriptor

        def fsync(descriptor: int) -> None:
            if descriptor in directories:
                target = directories[descriptor]
                events.append(("sync_directory", target))
                if target == failing_directory and (
                    after_creation is None or after_creation.is_dir()
                ):
                    raise OSError(error_number, "тестовый-пароль")
            else:
                events.append(("sync_file", files[descriptor]))
                real_fsync(descriptor)

        def close(descriptor: int) -> None:
            if descriptor in directories:
                events.append(("close_directory", directories.pop(descriptor)))
            else:
                real_close(descriptor)

        facade.open, facade.fsync, facade.close = open_path, fsync, close
        try:
            with patch.object(self.module, "os", facade):
                yield events
        finally:
            self.assertFalse(directories, "Дескриптор каталога не закрыт.")

    def test_posix_append_syncs_parent_after_file_on_every_attempt(self) -> None:
        with self.directory_sync_probe("posix") as events:
            self.store.append(self.account)
            self.store.append(self.account)
        expected = [
            ("sync_file", self.path),
            ("open_directory", self.root),
            ("sync_directory", self.root),
            ("close_directory", self.root),
        ]
        self.assertEqual(events, expected + expected)
        self.assert_state(self.store.load(), self.account)

    def test_posix_directory_sync_errors_propagate_and_close_descriptor(self) -> None:
        for error_number in (errno.EIO, errno.EINVAL, errno.EACCES):
            with self.subTest(error_number=error_number):
                with self.directory_sync_probe("posix", self.root, error_number) as events:
                    with self.assertRaises(self.module.StateError) as caught:
                        self.store.append(self.account)
                self.assert_private_error(caught.exception)
                self.assertEqual(events[-1:], [("close_directory", self.root)])
                self.assert_state(self.store.load(), self.account)

    def preparation_marker(self, path: Path, anchor: Path) -> Path:
        digest = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()
        return anchor / f".{digest}.prepare.lock"

    def assert_preparation_blocked(self, path: Path, marker: Path) -> None:
        previous = marker.read_bytes() if marker.is_file() else None
        with self.directory_sync_probe("posix") as events:
            with self.assertRaises(self.module.StateError) as caught:
                with self.module.StateStore(path).locked():
                    self.fail("Новый экземпляр обошёл незавершённую подготовку.")
        self.assert_private_error(caught.exception)
        self.assertIn("ручн", str(caught.exception).lower())
        self.assertEqual(events, [], "Отказ потребовал открыть или синхронизировать предков.")
        self.assertTrue(marker.read_bytes() == previous)
        self.assertFalse(Path(str(path) + ".lock").exists())

    def test_posix_locked_syncs_new_directory_chain_before_entering(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        marker = self.preparation_marker(path, self.root)
        store = self.module.StateStore(path)
        real_mkdir = Path.mkdir
        with self.directory_sync_probe("posix") as events:
            def observe_mkdir(directory: Path, *args: object, **kwargs: object) -> None:
                self.assertTrue(marker.is_file(), "mkdir выполнен без preparation marker.")
                events.append(("mkdir", directory))
                real_mkdir(directory, *args, **kwargs)

            with patch.object(Path, "mkdir", new=observe_mkdir):
                with store.locked():
                    self.assertEqual(events[:4], [
                        ("sync_file", marker),
                        ("open_directory", self.root),
                        ("sync_directory", self.root),
                        ("close_directory", self.root),
                    ])
                    at_entry = [target for event, target in events if event == "sync_directory"]
                    self.assertEqual(at_entry, [self.root, parent, self.root / "new", self.root, self.root])
                    self.assertFalse(marker.exists())
        synced = [target for event, target in events if event == "sync_directory"]
        self.assertEqual(synced, [self.root, parent, self.root / "new", self.root, self.root, parent])
        with self.directory_sync_probe("posix"):
            with self.module.StateStore(path).locked():
                pass

    def test_posix_failed_mkdir_sync_blocks_lock_including_retry(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        store = self.module.StateStore(path)
        with self.directory_sync_probe("posix", self.root, after_creation=parent) as events:
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    events.clear()
                    with self.assertRaises(self.module.StateError) as caught:
                        with store.locked():
                            pass
                    self.assert_private_error(caught.exception)
                    self.assertIn(("sync_directory", self.root), events)
                    self.assertEqual(events[-1:], [("close_directory", self.root)])
                    self.assertFalse(Path(str(path) + ".lock").exists())
        with self.directory_sync_probe("posix") as events:
            with store.locked():
                self.assertIn(("sync_directory", self.root), events)
        self.assertFalse(Path(str(path) + ".lock").exists())

    def test_posix_new_store_retries_parent_sync_after_creation_error(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                store = self.module.StateStore(path)
                with self.directory_sync_probe("posix", self.root, after_creation=parent) as events:
                    with self.assertRaises(self.module.StateError) as caught:
                        with store.locked():
                            self.fail("Новый экземпляр обошёл обязательную синхронизацию.")
                self.assert_private_error(caught.exception)
                self.assertIn(("sync_directory", self.root), events)
                self.assertFalse(Path(str(path) + ".lock").exists())
        recovered = self.module.StateStore(path)
        with self.directory_sync_probe("posix") as events:
            with recovered.locked():
                self.assertIn(("sync_directory", self.root), events)
                recovered.append(self.account)
        self.assert_state(recovered.load(), self.account)

    def test_posix_failed_creation_removes_only_new_empty_directories(self) -> None:
        existing = self.root / "existing"
        existing.mkdir()
        parent = existing / "new" / "nested"
        store = self.module.StateStore(parent / "state.jsonl")
        with self.directory_sync_probe("posix", existing, after_creation=parent):
            with self.assertRaises(self.module.StateError) as caught:
                with store.locked():
                    self.fail("Операция началась после ошибки синхронизации.")
        self.assert_private_error(caught.exception)
        self.assertTrue(existing.is_dir(), "Существующий каталог удалён при откате.")
        self.assertFalse((existing / "new").exists(), "Новые пустые каталоги остались.")

    def test_posix_failed_creation_keeps_populated_directory(self) -> None:
        parent = self.root / "new" / "nested"
        marker = parent / "foreign.txt"
        store = self.module.StateStore(parent / "state.jsonl")
        with self.directory_sync_probe("posix", self.root, after_creation=parent):
            probe_fsync = self.module.os.fsync

            def populate_on_error(descriptor: int) -> None:
                try:
                    probe_fsync(descriptor)
                except OSError:
                    marker.write_bytes(b"foreign-content")
                    raise

            with patch.object(self.module.os, "fsync", new=populate_on_error):
                with self.assertRaises(self.module.StateError) as caught:
                    with store.locked():
                        self.fail("Операция началась после ошибки синхронизации.")
        self.assert_private_error(caught.exception)
        self.assertTrue(marker.read_bytes() == b"foreign-content")
        self.assertFalse((parent / "state.jsonl.lock").exists())
        preparation = self.preparation_marker(parent / "state.jsonl", self.root)
        self.assert_preparation_blocked(parent / "state.jsonl", preparation)
        self.assertTrue(preparation.is_file(), "ENOTEMPTY не оставил устойчивый marker.")

    def test_posix_failed_creation_keeps_replaced_empty_directory(self) -> None:
        parent = self.root / "new" / "nested"
        moved = self.root / "moved"
        store = self.module.StateStore(parent / "state.jsonl")
        replaced = False
        with self.directory_sync_probe("posix", self.root, after_creation=parent):
            probe_fsync = self.module.os.fsync

            def replace_on_error(descriptor: int) -> None:
                nonlocal replaced
                try:
                    probe_fsync(descriptor)
                except OSError:
                    if not replaced:
                        parent.rename(moved)
                        parent.mkdir()
                        replaced = True
                    raise

            with patch.object(self.module.os, "fsync", new=replace_on_error):
                with self.assertRaises(self.module.StateError) as caught:
                    with store.locked():
                        self.fail("Операция началась после ошибки синхронизации.")
        self.assert_private_error(caught.exception)
        self.assertTrue(replaced)
        self.assertTrue(parent.is_dir(), "Подменённый каталог удалён при откате.")
        self.assertTrue(moved.is_dir())
        self.assertFalse((parent / "state.jsonl.lock").exists())
        preparation = self.preparation_marker(parent / "state.jsonl", self.root)
        self.assert_preparation_blocked(parent / "state.jsonl", preparation)
        self.assertTrue(preparation.is_file(), "Подмена inode не оставила устойчивый marker.")

    def test_posix_new_store_blocks_after_failed_directory_removal(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        marker = self.preparation_marker(path, self.root)
        store = self.module.StateStore(path)
        real_rmdir = Path.rmdir

        def fail_rmdir(directory: Path) -> None:
            if directory == parent:
                raise OSError(errno.EIO, "тестовый-пароль")
            real_rmdir(directory)

        with self.directory_sync_probe("posix", self.root, after_creation=parent):
            with patch.object(Path, "rmdir", new=fail_rmdir):
                with self.assertRaises(self.module.StateError) as caught:
                    with store.locked():
                        self.fail("Операция началась после ошибки подготовки.")
        self.assert_private_error(caught.exception)
        self.assertTrue(parent.is_dir())
        self.assert_preparation_blocked(path, marker)
        self.assertTrue(marker.is_file(), "EIO при rmdir не оставил устойчивый marker.")

    def test_posix_preparation_sync_failure_prevents_mkdir_and_blocks_retry(self) -> None:
        for phase in ("file", "anchor"):
            with self.subTest(phase=phase):
                anchor = self.root / phase
                anchor.mkdir()
                parent = anchor / "new" / "nested"
                path = parent / "state.jsonl"
                marker = self.preparation_marker(path, anchor)
                store = self.module.StateStore(path)
                failing = anchor if phase == "anchor" else None
                with self.directory_sync_probe("posix", failing):
                    probe_fsync = self.module.os.fsync

                    def fail_preparation_file(descriptor: int) -> None:
                        if phase == "file" and descriptor >= 0:
                            raise OSError(errno.EIO, "тестовый-пароль")
                        probe_fsync(descriptor)

                    with patch.object(self.module.os, "fsync", new=fail_preparation_file):
                        with self.assertRaises(self.module.StateError) as caught:
                            with store.locked():
                                self.fail("Операция началась без устойчивого marker.")
                self.assert_private_error(caught.exception)
                self.assertFalse((anchor / "new").exists(), "mkdir выполнен до fsync marker.")
                self.assertTrue(marker.is_file(), "Неизвестный результат fsync не оставил marker.")
                self.assert_preparation_blocked(path, marker)

    def test_posix_preparation_exclusive_acquire_catches_marker_race(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        marker = self.preparation_marker(path, self.root)
        store = self.module.StateStore(path)
        with self.directory_sync_probe("posix"):
            probe_open = self.module.os.open

            def competing_open(target: Path, flags: int, mode: int = 0o777) -> int:
                if Path(target) == marker:
                    marker.write_bytes(b"foreign-owner")
                return probe_open(target, flags, mode)

            with patch.object(self.module.os, "open", new=competing_open):
                with self.assertRaises(self.module.StateError) as caught:
                    with store.locked():
                        self.fail("Конкурирующий preparation marker не исключил запуск.")
        self.assert_private_error(caught.exception)
        self.assertFalse((self.root / "new").exists())
        self.assertTrue(marker.read_bytes() == b"foreign-owner")
        self.assert_preparation_blocked(path, marker)

    def test_posix_preparation_scans_markers_after_directory_discovery(self) -> None:
        parent = self.root / "new" / "nested"
        path = parent / "state.jsonl"
        marker = self.preparation_marker(path, self.root)
        store = self.module.StateStore(path)
        real_stat = Path.stat
        inserted = False

        def discover_and_prepare(target: Path, *args: object, **kwargs: object) -> os.stat_result:
            nonlocal inserted
            try:
                return real_stat(target, *args, **kwargs)
            except FileNotFoundError:
                if target == parent and not inserted:
                    inserted = True
                    marker.write_bytes(b"foreign-owner")
                    parent.mkdir(parents=True)
                raise

        with self.directory_sync_probe("posix"):
            with patch.object(Path, "stat", new=discover_and_prepare):
                with self.assertRaises(self.module.StateError) as caught:
                    with store.locked():
                        self.fail("Marker, созданный при discovery, пропущен.")
        self.assert_private_error(caught.exception)
        self.assertTrue(inserted)
        self.assertTrue(marker.read_bytes() == b"foreign-owner")
        self.assert_preparation_blocked(path, marker)

    def test_posix_preparation_marker_is_journal_specific(self) -> None:
        parent = self.root / "new" / "nested"
        blocked_path = parent / "blocked.jsonl"
        marker = self.preparation_marker(blocked_path, self.root)
        marker.write_bytes(b"foreign-owner")
        other = self.module.StateStore(parent / "other.jsonl")
        with self.directory_sync_probe("posix"):
            with other.locked():
                other.append(self.account)
        self.assert_state(other.load(), self.account)
        self.assertTrue(marker.read_bytes() == b"foreign-owner")
        self.assert_preparation_blocked(blocked_path, marker)

    def test_posix_preparation_keeps_replaced_or_changed_marker(self) -> None:
        for change in ("inode", "token"):
            with self.subTest(change=change):
                anchor = self.root / change
                anchor.mkdir()
                parent = anchor / "new" / "nested"
                path = parent / "state.jsonl"
                marker = self.preparation_marker(path, anchor)
                store = self.module.StateStore(path)
                changed = False
                with self.directory_sync_probe("posix"):
                    probe_fsync = self.module.os.fsync

                    def replace_marker(descriptor: int) -> None:
                        nonlocal changed
                        probe_fsync(descriptor)
                        if descriptor < 0 and parent.is_dir() and not changed:
                            changed = True
                            if change == "inode":
                                previous = marker.read_bytes()
                                marker.rename(anchor / "moved-marker")
                                marker.write_bytes(previous)
                            else:
                                marker.write_bytes(b"foreign-owner")

                    with patch.object(self.module.os, "fsync", new=replace_marker):
                        with self.assertRaises(self.module.StateError) as caught:
                            with store.locked():
                                self.fail("Операция началась после подмены marker.")
                self.assert_private_error(caught.exception)
                self.assertTrue(changed)
                self.assertTrue(marker.is_file())
                self.assert_preparation_blocked(path, marker)

    def test_posix_lock_cleanup_syncs_parent_after_actual_unlink(self) -> None:
        real_unlink = Path.unlink

        with self.directory_sync_probe("posix") as events:
            def observe_unlink(path: Path, missing_ok: bool = False) -> None:
                real_unlink(path, missing_ok=missing_ok)
                if path == self.lock_path:
                    events.append(("unlink_lock", path))

            with patch.object(Path, "unlink", new=observe_unlink):
                with self.store.locked():
                    self.store.append(self.account)
                    events.clear()
        self.assertEqual(events, [
            ("unlink_lock", self.lock_path),
            ("open_directory", self.root),
            ("sync_directory", self.root),
            ("close_directory", self.root),
        ])
        self.assertFalse(self.lock_path.exists())
        self.assert_state(self.store.load(), self.account)

    def test_posix_lock_cleanup_sync_errors_are_not_suppressed(self) -> None:
        for error_number in (errno.EIO, errno.EINVAL, errno.EACCES, errno.ENOENT):
            with self.subTest(error_number=error_number):
                with ExitStack() as stack:
                    with self.assertRaises(self.module.StateError) as caught:
                        with self.store.locked():
                            events = stack.enter_context(self.directory_sync_probe(
                                "posix", self.root, error_number,
                            ))
                self.assert_private_error(caught.exception)
                self.assertFalse(self.lock_path.exists())
                self.assertEqual(events, [
                    ("open_directory", self.root),
                    ("sync_directory", self.root),
                    ("close_directory", self.root),
                ])

    def test_posix_cleanup_does_not_sync_without_owned_unlink(self) -> None:
        for change in ("foreign", "missing", "replaced", "changed_token"):
            with self.subTest(change=change), ExitStack() as stack:
                stack.callback(self.lock_path.unlink, missing_ok=True)
                if change == "foreign":
                    self.lock_path.write_bytes(b"foreign-owner")
                with self.directory_sync_probe("posix") as events:
                    if change == "foreign":
                        with self.assertRaises(self.module.StateError):
                            with self.store.locked():
                                self.fail("Чужая блокировка получена.")
                    else:
                        with self.store.locked():
                            if change in ("missing", "replaced"):
                                self.lock_path.unlink()
                            if change in ("replaced", "changed_token"):
                                self.lock_path.write_bytes(b"new-owner")
                            events.clear()
                self.assertEqual(events, [])
                if change == "missing":
                    self.assertFalse(self.lock_path.exists())
                else:
                    expected = b"foreign-owner" if change == "foreign" else b"new-owner"
                    self.assertTrue(self.lock_path.read_bytes() == expected)

    def test_posix_unneeded_existing_ancestor_is_not_opened(self) -> None:
        ancestor = self.root / "ancestor0711"
        available = ancestor / "available"
        ancestor.mkdir(mode=0o711)
        available.mkdir()
        for new_directories in (False, True):
            with self.subTest(new_directories=new_directories):
                parent = available / "new" / "nested" if new_directories else available
                store = self.module.StateStore(parent / "state.jsonl")
                with self.directory_sync_probe("posix") as events:
                    probe_open = self.module.os.open

                    def deny_ancestor(path: Path, flags: int, mode: int = 0o777) -> int:
                        if Path(path) == ancestor:
                            raise PermissionError(errno.EACCES, "тестовый-пароль")
                        return probe_open(path, flags, mode)

                    with patch.object(self.module.os, "open", new=deny_ancestor):
                        try:
                            with store.locked():
                                store.append(self.account)
                        except self.module.StateError as exc:
                            self.assert_private_error(exc)
                            self.fail("Блокировка потребовала открыть ненужного предка.")
                self.assertNotIn(("open_directory", ancestor), events)
                self.assert_state(store.load(), self.account)

    def test_windows_uses_file_fsync_without_directory_descriptors(self) -> None:
        path = self.root / "new" / "nested" / "state.jsonl"
        store = self.module.StateStore(path)
        with self.directory_sync_probe("nt") as events:
            with store.locked():
                store.append(self.account)
        self.assertEqual(events, [("sync_file", path)])
        self.assert_state(store.load(), self.account)

    @unittest.skipUnless(os.name == "posix", "Реальные fsync каталогов требуют POSIX.")
    def test_real_posix_syncs_journal_and_new_parent_directories(self) -> None:
        parent = self.root / "new" / "nested"
        store = self.module.StateStore(parent / "state.jsonl")
        synced: list[tuple[int, int]] = []
        real_fsync = os.fsync

        def observe_fsync(descriptor: int) -> None:
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                synced.append((info.st_dev, info.st_ino))
            real_fsync(descriptor)

        with patch.object(self.module.os, "fsync", side_effect=observe_fsync):
            with store.locked():
                store.append(self.account)
        for path in (parent, self.root / "new", self.root):
            info = path.stat()
            self.assertIn((info.st_dev, info.st_ino), synced)
        self.assert_state(store.load(), self.account)

    @unittest.skipUnless(os.name == "nt", "Алиасы с точкой и пробелом относятся к Windows.")
    def test_windows_path_aliases_cannot_bypass_existing_lock(self) -> None:
        self.store.append(self.account)
        with self.store.locked():
            for suffix in (".", " ", ". "):
                with self.subTest(suffix=repr(suffix)):
                    alias = self.path.with_name(self.path.name + suffix)
                    self.assertTrue(alias.samefile(self.path))
                    with self.assertRaises(self.module.StateError):
                        with self.module.StateStore(alias).locked():
                            pass
                    self.assertFalse(Path(str(alias) + ".lock").exists())
                    self.assertTrue(self.lock_path.exists())

    @unittest.skipUnless(os.name == "nt", "Проверка компонентов пути относится к Windows.")
    def test_windows_rejects_trailing_dot_or_space_in_parent_components(self) -> None:
        for component in ("new.", "new ", "new. "):
            with self.subTest(component=component):
                path = self.root / component / "child" / "state.jsonl"
                with self.assertRaises(self.module.StateError):
                    with self.module.StateStore(path).locked():
                        pass
        self.assertEqual(list(self.root.iterdir()), [])

    def test_symlink_path_alias_uses_canonical_lock(self) -> None:
        self.store.append(self.account)
        alias = self.root / "alias.jsonl"
        try:
            os.symlink(self.path, alias)
        except (OSError, NotImplementedError):
            self.skipTest("Создание symlink недоступно в текущем окружении.")
        with self.store.locked():
            with self.assertRaises(self.module.StateError):
                with self.module.StateStore(alias).locked():
                    pass
            self.assertTrue(self.lock_path.exists())
            self.assertFalse(Path(str(alias) + ".lock").exists())

    def test_hardlink_path_aliases_reject_read_append_and_lock(self) -> None:
        self.store.append(self.account)
        previous = self.path.read_bytes()
        alias = self.root / "alias.jsonl"
        try:
            os.link(self.path, alias)
        except (OSError, NotImplementedError):
            self.skipTest("Создание hardlink недоступно в текущем окружении.")
        self.assertTrue(alias.samefile(self.path))
        for store in (self.store, self.module.StateStore(alias)):
            for operation in ("load", "append", "locked"):
                with self.subTest(operation=operation, alias=store.path == alias):
                    with self.assertRaises(self.module.StateError) as caught:
                        if operation == "locked":
                            with store.locked():
                                pass
                        elif operation == "append":
                            store.append(self.account)
                        else:
                            store.load()
                    self.assert_private_error(caught.exception)
        self.assertTrue(self.path.read_bytes() == previous)
        self.assertFalse(self.lock_path.exists())
        self.assertFalse(Path(str(alias) + ".lock").exists())

    def test_hardlink_created_during_append_is_rejected_before_writing(self) -> None:
        self.store.append(self.account)
        previous = self.path.read_bytes()
        alias = self.root / "alias.jsonl"
        real_open = os.open

        def open_and_link(path: Path, flags: int, mode: int = 0o777) -> int:
            descriptor = real_open(path, flags, mode)
            if Path(path) == self.path and flags & os.O_APPEND:
                os.link(self.path, alias)
            return descriptor

        with patch.object(self.module.os, "open", side_effect=open_and_link):
            with self.assertRaises(self.module.StateError) as caught:
                self.store.append(self.account)
        self.assert_private_error(caught.exception)
        self.assertTrue(self.path.read_bytes() == previous, "Журнал изменён после hardlink.")

    def test_missing_journal_returns_empty_without_creating_file(self) -> None:
        self.assertEqual(self.store.load(), {})
        self.assertFalse(self.path.exists())

    def test_empty_journal_returns_empty(self) -> None:
        self.path.touch()
        self.assertEqual(self.store.load(), {})

    def test_prepared_state_does_not_require_api_key(self) -> None:
        self.store.append(self.account)
        self.assert_state(self.store.load(), self.account)

    def test_two_appends_restore_last_complete_snapshot(self) -> None:
        first = {**self.account, "api_key_name": "старое-имя"}
        second = {
            **self.account,
            "stage": "checked_in",
            "api_key": "тестовый-api-ключ",
            "check_in": {"done": True},
        }
        self.store.append(first)
        previous = self.path.read_bytes()
        self.store.append(second)
        raw = self.path.read_bytes()
        self.assertTrue(raw.startswith(previous), "Старая запись перезаписана.")
        self.assertEqual(len(raw.splitlines()), 2)
        self.assert_state(self.module.StateStore(self.path).load(), second)
        self.assertNotIn("api_key_name", self.store.load())

    def test_append_writes_one_utf8_line_with_escaped_newlines(self) -> None:
        state = {**self.account, "password": "тестовый-пароль\nвторая строка"}
        self.store.append(state)
        raw = self.path.read_bytes()
        self.assertEqual(raw.count(b"\n"), 1)
        self.assertTrue(raw.endswith(b"\n"))
        self.assertTrue("тестовый-пароль".encode("utf-8") in raw)
        self.assertTrue(b"\\u" not in raw)
        self.assert_state(json.loads(raw), state)

    def test_append_flushes_complete_record_before_real_fsync(self) -> None:
        observed: list[bool] = []
        real_fsync = os.fsync

        def observe_fsync(descriptor: int) -> None:
            raw = self.path.read_bytes()
            observed.append(raw.endswith(b"\n") and json.loads(raw) == self.account)
            real_fsync(descriptor)

        with patch.object(self.module.os, "fsync", side_effect=observe_fsync):
            self.store.append(self.account)
        self.assertTrue(observed and all(observed), "Запись не сброшена до fsync.")

    @unittest.skipUnless(os.name == "posix", "Права POSIX доступны только на POSIX.")
    def test_new_journal_is_private_on_posix(self) -> None:
        previous_umask = os.umask(0)
        try:
            self.store.append(self.account)
        finally:
            os.umask(previous_umask)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_corrupted_json_is_not_ignored_or_repaired(self) -> None:
        raw = b'{"password":"broken"\n'
        self.path.write_bytes(raw)
        with self.assertRaises(self.module.StateError) as caught:
            self.store.load()
        self.assert_private_error(caught.exception)
        self.assertTrue(self.path.read_bytes() == raw, "Журнал изменён при чтении.")

    def test_incomplete_tail_requests_backup_and_separate_repair(self) -> None:
        self.store.append(self.account)
        with self.path.open("ab") as stream:
            stream.write(b'{"stage":')
        previous = self.path.read_bytes()
        with self.assertRaises(self.module.StateError) as caught:
            self.store.load()
        message = str(caught.exception).lower()
        self.assertIn("резервн", message)
        self.assertIn("отдельно", message)
        self.assertTrue(self.path.read_bytes() == previous, "Хвост журнала исправлен.")

    def test_record_without_final_newline_is_incomplete(self) -> None:
        self.path.write_text('{"stage":"prepared"}', encoding="utf-8")
        with self.assertRaises(self.module.StateError):
            self.store.load()

    def test_invalid_journal_records_are_rejected(self) -> None:
        fixtures = (
            ("массив", b"[]\n"),
            ("null", b"null\n"),
            ("строка", b'"text"\n'),
            ("число", b"1\n"),
            ("пустая строка", b"\n"),
            ("кодировка", b'{"stage":"\xff"}\n'),
            ("нечисловое значение", b'{"count":NaN}\n'),
            ("дублирующееся поле", b'{"stage":"a","stage":"b"}\n'),
            ("тип email", b'{"email":false}\n'),
        )
        for label, raw in fixtures:
            with self.subTest(case=label):
                self.path.write_bytes(raw)
                with self.assertRaises(self.module.StateError):
                    self.store.load()

    def test_earlier_corruption_is_not_hidden_by_valid_last_record(self) -> None:
        self.path.write_bytes(b'broken\n{"stage":"prepared"}\n')
        with self.assertRaises(self.module.StateError):
            self.store.load()

    def test_append_does_not_extend_corrupted_journal(self) -> None:
        self.path.write_bytes(b'{"stage":')
        with self.assertRaises(self.module.StateError):
            self.store.append(self.account)
        self.assertTrue(self.path.read_bytes() == b'{"stage":')

    def test_append_rejects_email_or_site_change_without_writing(self) -> None:
        self.store.append(self.account)
        previous = self.path.read_bytes()
        for field, replacement in (
            ("email", "different@example.invalid"),
            ("site", "https://other.invalid"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(self.module.StateError) as caught:
                    self.store.append({**self.account, field: replacement})
                self.assert_private_error(caught.exception)
                self.assertTrue(self.path.read_bytes() == previous)

    def test_load_rejects_identity_change_anywhere_in_history(self) -> None:
        for field, replacement in (
            ("email", "different@example.invalid"),
            ("site", "https://other.invalid"),
        ):
            with self.subTest(field=field):
                states = [self.account, {**self.account, field: replacement}]
                raw = "".join(json.dumps(state) + "\n" for state in states)
                self.path.write_text(raw, encoding="utf-8")
                with self.assertRaises(self.module.StateError):
                    self.store.load()

    def test_omitted_identity_does_not_allow_switching_account(self) -> None:
        self.store.append(self.account)
        self.store.append({"stage": "prepared"})
        with self.assertRaises(self.module.StateError):
            self.store.append({**self.account, "email": "different@example.invalid"})

    def test_present_account_fields_require_nonempty_strings(self) -> None:
        for field in ("email", "site", "password"):
            for value in (None, False, 1, [], {}, "", " \t "):
                with self.subTest(field=field, value_type=type(value).__name__):
                    with self.assertRaises(self.module.StateError) as caught:
                        self.store.append({**self.account, field: value})
                    self.assert_private_error(caught.exception)
        self.assertFalse(self.path.exists(), "Некорректное состояние записано.")

    def test_control_characters_in_identity_are_rejected(self) -> None:
        for field in ("email", "site"):
            for control in ("\x00", "\n", "\r", "\t", "\x7f", "\x85", "\u202e"):
                with self.subTest(field=field, codepoint=ord(control)):
                    with self.assertRaises(self.module.StateError):
                        self.store.append({**self.account, field: "a" + control + "b"})

    def test_append_rejects_nonobjects_and_lossy_json_types(self) -> None:
        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        invalid_states = (
            [],
            None,
            "text",
            {1: "value"},
            {"nested": {1: "value"}},
            {"nested": (1, 2)},
            {"nested": object()},
            {"nested": float("nan")},
            {"nested": float("inf")},
            {"nested": "\ud800"},
            cyclic,
        )
        for index, state in enumerate(invalid_states):
            with self.subTest(case=index):
                with self.assertRaises(self.module.StateError):
                    self.store.append(state)
        self.assertFalse(self.path.exists(), "Некорректное состояние записано.")

    def test_io_errors_are_wrapped_without_secret_values(self) -> None:
        self.path.mkdir()
        for operation in (self.store.load, lambda: self.store.append(self.account)):
            with self.assertRaises(self.module.StateError) as caught:
                operation()
            self.assert_private_error(caught.exception)

    def test_lock_creates_parent_and_exact_sidecar(self) -> None:
        path = self.root / "nested" / "state.jsonl"
        sidecar = Path(str(path) + ".lock")
        with self.module.StateStore(path).locked():
            self.assertTrue(sidecar.is_file())
            self.assertFalse(path.exists())
        self.assertFalse(sidecar.exists())

    def test_lock_blocks_second_store_and_is_released(self) -> None:
        other = self.module.StateStore(self.path)
        with self.store.locked():
            previous = self.lock_path.read_bytes()
            with self.assertRaises(self.module.StateError):
                with other.locked():
                    self.fail("Вторая блокировка получена.")
            self.assertTrue(self.lock_path.read_bytes() == previous)
        self.assertFalse(self.lock_path.exists())
        with other.locked():
            self.assertTrue(self.lock_path.exists())

    def test_lock_is_released_after_body_exception(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "сбой операции"):
            with self.store.locked():
                raise RuntimeError("сбой операции")
        self.assertFalse(self.lock_path.exists())
        with self.store.locked():
            self.assertTrue(self.lock_path.exists())

    def test_existing_foreign_lock_is_not_deleted(self) -> None:
        self.lock_path.write_bytes(b"foreign-owner")
        with self.assertRaises(self.module.StateError):
            with self.store.locked():
                self.fail("Чужая блокировка получена.")
        self.assertTrue(self.lock_path.read_bytes() == b"foreign-owner")

    def test_replaced_lock_is_not_deleted_on_exit(self) -> None:
        with self.store.locked():
            self.lock_path.unlink()
            self.lock_path.write_bytes(b"new-owner")
        self.assertTrue(self.lock_path.read_bytes() == b"new-owner")

    def test_lock_excludes_another_python_process(self) -> None:
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from xingchi_state import StateStore, StateError\n"
            "try:\n"
            "    with StateStore(Path(sys.argv[2])).locked():\n"
            "        pass\n"
            "except StateError:\n"
            "    sys.exit(23)\n"
        )
        command = [
            sys.executable, "-I", "-B", "-c", script,
            str(Path(__file__).resolve().parents[1]), str(self.path),
        ]
        with self.store.locked():
            blocked = subprocess.run(
                command, cwd=self.root, capture_output=True, timeout=10, check=False
            )
        self.assertEqual(blocked.returncode, 23, "Другой процесс получил блокировку.")
        released = subprocess.run(
            command, cwd=self.root, capture_output=True, timeout=10, check=False
        )
        self.assertEqual(released.returncode, 0, "Блокировка осталась после выхода.")

    def test_legacy_import_filters_unknown_fields_without_modifying_source(self) -> None:
        legacy = self.root / "legacy.json"
        expected = {
            **self.account,
            "stage": "checked_in",
            "api_key": "тестовый-api-ключ",
            "api_key_name": "cli",
            "api_group": "default",
            "api_base_url": "https://example.invalid/v1",
            "check_in": {"done": True},
        }
        raw = json.dumps(
            {**expected, "unexpected_token": "скрытый-токен"},
            ensure_ascii=False, indent=2,
        ).encode("utf-8")
        legacy.write_bytes(raw)
        modified = legacy.stat().st_mtime_ns
        self.assert_state(self.module.import_legacy(legacy), expected)
        self.assertTrue(legacy.read_bytes() == raw, "Источник импорта изменён.")
        self.assertEqual(legacy.stat().st_mtime_ns, modified)
        self.assertEqual({path.name for path in self.root.iterdir()}, {"legacy.json"})

    def test_legacy_api_key_is_optional(self) -> None:
        legacy = self.root / "legacy.json"
        legacy.write_text(json.dumps(self.account), encoding="utf-8")
        self.assert_state(self.module.import_legacy(legacy), self.account)

    def test_legacy_import_requires_email_password_and_site(self) -> None:
        legacy = self.root / "legacy.json"
        for field in ("email", "password", "site"):
            with self.subTest(field=field):
                state = {key: value for key, value in self.account.items() if key != field}
                legacy.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaises(self.module.StateError):
                    self.module.import_legacy(legacy)

    def test_invalid_legacy_input_raises_private_error(self) -> None:
        legacy = self.root / "legacy.json"
        fixtures = (
            b"[]", b"null", b"{} {}", b'{"password":"broken"', b"\xff",
            json.dumps({**self.account, "email": False}).encode("utf-8"),
            json.dumps({**self.account, "site": "bad\nsite"}).encode("utf-8"),
            b'{"email":"a","email":"b"}',
        )
        for index, raw in enumerate(fixtures):
            with self.subTest(case=index):
                legacy.write_bytes(raw)
                with self.assertRaises(self.module.StateError) as caught:
                    self.module.import_legacy(legacy)
                self.assert_private_error(caught.exception)
                self.assertTrue(legacy.read_bytes() == raw)

    def test_missing_legacy_file_raises_state_error(self) -> None:
        with self.assertRaises(self.module.StateError):
            self.module.import_legacy(self.root / "absent.json")

    def test_validation_errors_do_not_reveal_secrets(self) -> None:
        with self.assertRaises(self.module.StateError) as caught:
            self.store.append({**self.account, "api_key": "тестовый-api-ключ", "email": []})
        self.assert_private_error(caught.exception)


if __name__ == "__main__":
    unittest.main()
