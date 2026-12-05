"""Отключённые на сайте аккаунты: удаление, done и отсутствие повторов."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_flow import FakeApi, MemoryStore
from test_jobs import Server, saved
from xingchi_checkin import CheckinRunner
from xingchi_flow import Provisioner
from xingchi_http import AccountDisabled, ApiError
from xingchi_jobs import JobManager
from xingchi_jobs import _safe_error as jobs_safe_error
from xingchi_reporting import ReportingRunner
from xingchi_reporting import _safe_error as reporting_safe_error
from xingchi_repository import Repository

NOTE = "Аккаунт отключён на сайте и удалён из панели."


class DisabledApi:
    """Обёртка fake API, отключающая ровно один аккаунт на выбранном шаге."""

    def __init__(self, server: Server, method: str, email: str, events: list[tuple[str, str]]) -> None:
        self.api = server.api()
        self.method = method
        self.email = email
        self.events = events
        self.active = False

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        self.events.append(("login", email))
        if email == self.email:
            self.active = True
            if self.method == "login":
                raise AccountDisabled()
        return self.api.login(email, password, captcha_token)

    def __getattr__(self, name: str):
        attr = getattr(self.api, name)
        if name != self.method or not self.active:
            return attr

        def call(*args, **kwargs):
            self.events.append((name, self.email))
            raise AccountDisabled()

        return call


class DisabledAccountJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repository(Path(self.tmp.name) / "accounts.sqlite3")
        self.server = Server()
        self.events: list[tuple[str, str]] = []
        self.managers: list[JobManager] = []
        self.addCleanup(self.close_managers)

    def close_managers(self) -> None:
        for manager in self.managers:
            manager.close()

    def manager(self, method: str, email: str = "user0@example.invalid") -> JobManager:
        manager = JobManager(
            self.repo,
            api_factory=lambda: DisabledApi(self.server, method, email, self.events),
            mail_factory=self.server.mail,
        )
        self.managers.append(manager)
        return manager

    def finish(self, manager: JobManager, job: str) -> dict:
        self.assertTrue(manager.wait(job, 20), "Задание не завершилось")
        return manager.status(job)

    @staticmethod
    def item(result: dict, email: str) -> dict:
        return next(item for item in result["items"] if item["email"] == email)

    def test_refresh_deletes_disabled_account_marks_done_and_continues(self) -> None:
        self.repo.upsert(saved(0))
        self.repo.upsert(saved(1))
        manager = self.manager("me")
        result = self.finish(manager, manager.start("refresh", interval=0, max_attempts=3))

        self.assertEqual(
            (result["status"], result["done"], result["failed"], result["waiting"]),
            ("completed", 2, 0, 0),
        )
        self.assertIsNone(self.repo.find("user0@example.invalid"))
        self.assertIsNotNone(self.repo.find("user1@example.invalid"))
        disabled = self.item(result, "user0@example.invalid")
        self.assertEqual((disabled["status"], disabled["attempts"]), ("done", 1))
        self.assertEqual(disabled["error"], NOTE)
        self.assertIsNone(self.item(result, "user1@example.invalid")["error"])
        self.assertEqual(
            [event for event in self.events if event[1] == "user0@example.invalid"],
            [("login", "user0@example.invalid"), ("me", "user0@example.invalid")],
        )

    def test_disabled_account_clears_checkpoint_state(self) -> None:
        self.repo.upsert(saved(0))
        manager = self.manager("me")
        result = self.finish(manager, manager.start("refresh", interval=0, max_attempts=3))
        self.assertEqual(result["status"], "completed")
        connection = sqlite3.connect(str(self.repo.path))
        try:
            rows = connection.execute(
                "SELECT state_json FROM job_items WHERE email=?",
                ("user0@example.invalid",),
            ).fetchall()
        finally:
            connection.close()
        self.assertTrue(rows)
        self.assertTrue(all(row[0] == "{}" for row in rows))

    def test_checkin_deletes_disabled_account_marks_done_and_continues(self) -> None:
        self.repo.upsert(saved(0))
        self.repo.upsert(saved(1))
        self.server.accounts["user1@example.invalid"] = {"claimed": True, "keys": []}
        manager = self.manager("checkin_status")
        result = self.finish(manager, manager.start("checkin", interval=0, max_attempts=3))

        self.assertEqual(
            (result["status"], result["done"], result["failed"], result["waiting"]),
            ("completed", 2, 0, 0),
        )
        self.assertIsNone(self.repo.find("user0@example.invalid"))
        self.assertIsNotNone(self.repo.find("user1@example.invalid"))
        disabled = self.item(result, "user0@example.invalid")
        self.assertEqual((disabled["status"], disabled["attempts"]), ("done", 1))
        self.assertEqual(disabled["error"], NOTE)
        self.assertIsNone(self.item(result, "user1@example.invalid")["error"])
        self.assertEqual(self.server.posts, 0)

    def test_disabled_at_login_is_done_without_retry_for_refresh_and_checkin(self) -> None:
        for kind in ("refresh", "checkin"):
            with self.subTest(kind=kind):
                self.repo.upsert(saved(0))
                manager = self.manager("login")
                result = self.finish(manager, manager.start(kind, interval=0, max_attempts=3))
                item = self.item(result, "user0@example.invalid")
                self.assertEqual((item["status"], item["attempts"]), ("done", 1))
                self.assertEqual(item["error"], NOTE)
                self.assertIsNone(self.repo.find("user0@example.invalid"))
                self.assertEqual(self.server.posts, 0)
                self.repo.upsert(saved(0))

    def test_captcha_limit_and_network_errors_do_not_delete_account(self) -> None:
        cases = (
            ("captcha", ApiError("private", status=403, code="CAPTCHA_REQUIRED", uncertain=False)),
            ("limit", ApiError("private", status=429, uncertain=False)),
            ("network", ApiError("private", status=None, uncertain=False)),
        )
        for name, error in cases:
            with self.subTest(name=name):
                self.repo.upsert(saved(0))

                def factory(error=error):
                    api = self.server.api()

                    def login(*args, **kwargs):
                        raise error

                    api.login = login
                    return api

                manager = JobManager(
                    self.repo, api_factory=factory, mail_factory=self.server.mail,
                )
                self.managers.append(manager)
                result = self.finish(
                    manager, manager.start("refresh", interval=0, max_attempts=1),
                )
                item = self.item(result, "user0@example.invalid")
                self.assertIsNotNone(self.repo.find("user0@example.invalid"))
                self.assertNotEqual(item["status"], "done")
                self.assertNotEqual(item["error"], NOTE)
                self.assertEqual(item["attempts"], 1)


class DisabledAccountPropagationTests(unittest.TestCase):
    def test_reporting_read_and_balance_propagate_disabled_account(self) -> None:
        def fail(token):
            raise AccountDisabled()

        api, store = FakeApi(), MemoryStore()
        api.dashboard_stats = fail
        with self.assertRaises(AccountDisabled):
            ReportingRunner(api, store).collect({}, "opaque", slots=("stats",))
        self.assertEqual(store.history, [])

        api, store = FakeApi(), MemoryStore()
        api.me = fail
        with self.assertRaises(AccountDisabled):
            ReportingRunner(api, store).collect({}, "opaque", balance=True)
        self.assertEqual(store.history, [])

    def test_provisioner_balance_snapshot_propagates_disabled_account(self) -> None:
        api, store = FakeApi(), MemoryStore()

        def fail(token):
            raise AccountDisabled()

        api.me = fail
        state = saved()
        with self.assertRaises(AccountDisabled):
            Provisioner(api, store)._balance_snapshot(state, "opaque")
        self.assertNotIn("balance_error", state)
        self.assertEqual(store.history, [])

    def test_checkin_runner_propagates_disabled_account(self) -> None:
        api, store = FakeApi(), MemoryStore()
        store.state = saved()

        def fail(*args, **kwargs):
            raise AccountDisabled()

        api.login = fail
        with self.assertRaises(AccountDisabled):
            CheckinRunner(api, store).run()

    def test_safe_error_maps_disabled_account_note(self) -> None:
        self.assertEqual(jobs_safe_error(AccountDisabled()), NOTE)
        self.assertEqual(reporting_safe_error(AccountDisabled()), NOTE)


if __name__ == "__main__":
    unittest.main()
