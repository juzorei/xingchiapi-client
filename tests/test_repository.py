"""Изолированные проверки SQLite без чтения пользовательских данных."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from xingchi_repository import Repository, RepositoryError
except ImportError:
    Repository = None
    RepositoryError = Exception


SITE = "https://xingchiapi.com"


def account(index: int = 0, **changes: object) -> dict:
    return {"site": SITE, "email": f"user{index}@example.invalid",
            "password": "пароль-тест", "stage": "prepared", **changes}


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertIsNotNone(Repository, "Нужен новый SQLite Repository")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "accounts.sqlite3"
        self.repo = Repository(self.path)

    def test_normalized_identity_partial_update_and_secret_policy(self) -> None:
        self.repo.upsert(account(email=" User@Example.invalid ", api_key="sk-test"))
        self.repo.upsert({"site": SITE, "email": "USER@example.invalid", "stage": "registered",
                          "access_token": "НЕ-СОХРАНЯТЬ", "captcha_token": "НЕ-СОХРАНЯТЬ"})
        saved = self.repo.update("user@example.invalid", balance=None, balance_error="нет данных")
        self.assertEqual(self.repo.count(), 1)
        self.assertEqual(saved["password"], "пароль-тест")
        self.assertEqual(saved["api_key"], "sk-test")
        self.assertEqual(saved["stage"], "registered")
        self.assertIn("balance", saved)
        self.assertIsNone(saved["balance"])
        self.assertNotIn("access_token", saved)
        self.assertNotIn("captcha_token", saved)
        self.assertIsNone(self.repo.find("missing@example.invalid"))
        self.assertEqual(Repository(self.path).count(), 1)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_thousand_accounts_and_parallel_updates_have_no_json_limit(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda index: self.repo.upsert(account(index)), range(1000)))
        self.assertEqual(self.repo.count(), 1000)
        self.assertEqual(len(self.repo.accounts()), 1000)
        self.assertEqual(self.repo.find("USER999@EXAMPLE.INVALID")["stage"], "prepared")

    def test_locked_does_not_hold_a_database_lock_across_network_work(self) -> None:
        finished = threading.Event()
        errors: list[Exception] = []
        def write() -> None:
            try:
                Repository(self.path).upsert(account())
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()
        with self.repo.locked():
            thread = threading.Thread(target=write)
            thread.start()
            self.assertTrue(finished.wait(2), "locked не должен удерживать SQLite на время сети")
        thread.join(2)
        self.assertFalse(errors)

    def test_import_is_atomic_idempotent_non_destructive_and_over_500(self) -> None:
        original = self.repo.upsert(account(0, stage="complete", api_key="sk-current"))
        source = Path(self.tmp.name) / "legacy.json"
        payload = json.dumps({"version": 1, "accounts": [account(i) for i in range(1000)]}, ensure_ascii=False)
        source.write_text(payload, encoding="utf-8")
        self.assertEqual(self.repo.import_json(source), 999)
        self.assertEqual(self.repo.import_json(source), 0)
        self.assertEqual(self.repo.find(original["email"]), original)
        self.assertEqual(source.read_text(encoding="utf-8"), payload)
        self.assertEqual(self.repo.count(), 1000)

    def test_bad_import_does_not_partially_insert(self) -> None:
        source = Path(self.tmp.name) / "broken.json"
        for rows in ([account(), {"email": "bad"}], [account(), account(email="USER0@example.invalid")]):
            source.write_text(json.dumps({"version": 1, "accounts": rows}), encoding="utf-8")
            with self.assertRaises(RepositoryError):
                self.repo.import_json(source)
            self.assertEqual(self.repo.count(), 0)

    def test_delete_account_is_transactional_idempotent_and_keeps_job_history(self) -> None:
        self.repo.upsert(account(0))
        self.repo.upsert(account(1))
        with self.repo._transaction(write=True) as connection:
            connection.execute(
                "INSERT INTO jobs(id,kind,status,total,params_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("job-delete", "refresh", "completed", 1, "{}", "2026-11-29T00:00:00+00:00",
                 "2026-11-29T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO job_items(id,job_id,position,email,status,attempts,retry_count,"
                "stage,error,state_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("item-delete", "job-delete", 0, "user0@example.invalid", "done", 1, 1,
                 "complete", None, "{}"),
            )
        self.assertIs(self.repo.delete(" User0@Example.invalid "), True)
        self.assertIsNone(self.repo.find("user0@example.invalid"))
        self.assertEqual(self.repo.count(), 1)
        self.assertIs(self.repo.delete("user0@example.invalid"), False)
        with self.repo._transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM job_items").fetchone()[0], 1)

    def test_invalid_states_and_identity_changes_fail_without_secret_echo(self) -> None:
        self.repo.upsert(account())
        for row in (account(email="bad"), account(password=""), account(site="https://else.invalid"),
                    account(balance=float("nan")), account(email="x\n@example.invalid")):
            with self.subTest(row=row):
                with self.assertRaises(RepositoryError):
                    self.repo.upsert(row)
        with self.assertRaises((RepositoryError, TypeError)):
            self.repo.update("user0@example.invalid", email="different@example.invalid")
        with self.assertRaises(RepositoryError):
            self.repo.update("missing@example.invalid", balance=1)
        self.assertEqual(self.repo.count(), 1)


if __name__ == "__main__":
    unittest.main()
