"""Пакетный backend: реальные SQLite/потоки и только локальные fake API."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from xingchi_http import ApiError
from xingchi_temp import TempMailError, TempMailRateLimited
try:
    from xingchi_repository import Repository, RepositoryError
    from xingchi_jobs import JobManager, JobError
except ImportError:
    Repository = JobManager = None
    RepositoryError = JobError = Exception

SITE = "https://xingchiapi.com"
KEY = "sk-0123456789abcdefghijklmnop"


def saved(index: int = 0, **changes: object) -> dict:
    return {"site": SITE, "email": f"user{index}@example.invalid", "password": "SECRET-PASSWORD",
            "stage": "complete", "api_key": KEY, "checkin_pending": False, **changes}


class Server:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.accounts: dict[str, dict] = {}
        self.created = 0
        self.posts = 0
        self.logins = 0
        self.key_posts = 0
        self.mail_names: list[str] = []
        self.tokens: list[str] = []
        self.settings = {"registration_enabled": True, "email_verify_enabled": False,
                         "turnstile_enabled": False, "invitation_code_enabled": False}
        self.fail: dict[str, list[Exception]] = {}
        self.balance: object = 12.5
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False
        self.call_times: list[float] = []
        self.before_register = None

    def error(self, method: str) -> None:
        with self.lock:
            errors = self.fail.get(method, [])
            error = errors.pop(0) if errors else None
        if error:
            raise error

    def api(self) -> FakeApi:
        return FakeApi(self)

    def mail(self, name: str) -> FakeMail:
        with self.lock:
            self.mail_names.append(name)
        return FakeMail(self, name)


class FakeMail:
    def __init__(self, server: Server, name: str) -> None:
        self.server, self.name = server, name

    def new_mailbox(self, domains=None) -> dict:
        self.server.error("mail")
        with self.server.lock:
            self.server.created += 1
            address = f"new{self.server.created}@example.invalid"
        return {"provider": self.name, "address": address, "password": "MAILBOX-SECRET"}

    def snapshot(self, box: dict) -> set:
        return set()

    def wait_code(self, box: dict, **kwargs) -> str:
        return "123456"


class FakeApi:
    def __init__(self, server: Server) -> None:
        self.server = server

    def public_settings(self) -> dict:
        self.server.error("settings")
        return dict(self.server.settings)

    def register(self, email: str, password: str, captcha_token=None, verify_code=None) -> str:
        if self.server.before_register:
            self.server.before_register(email)
        with self.server.lock:
            self.server.posts += 1
            self.server.accounts[email] = {"claimed": False, "keys": []}
            if captcha_token:
                self.server.tokens.append(captcha_token)
        self.server.error("register")
        return email

    def check_email(self, email, captcha_token=None) -> None:
        if captcha_token:
            self.server.tokens.append(captcha_token)

    def login(self, email: str, password: str, captcha_token=None) -> str:
        with self.server.lock:
            self.server.logins += 1
            self.server.call_times.append(time.monotonic())
            if captcha_token:
                self.server.tokens.append(captcha_token)
        self.server.entered.set()
        if self.server.block:
            if not self.server.release.wait(5):
                raise RuntimeError("Тайм-аут fake login")
        self.server.error("login")
        self.server.accounts.setdefault(email, {"claimed": True, "keys": []})
        return email

    def checkin_status(self, token: str) -> dict:
        self.server.error("status")
        return {"enabled": True, "claimed_today": self.server.accounts[token]["claimed"]}

    def checkin(self, token: str) -> dict:
        self.server.accounts[token]["claimed"] = True
        self.server.error("checkin")
        return {"amount": 1}

    def groups(self, token: str) -> list:
        return [{"id": 17, "name": "GPT公益"}]

    def keys(self, token: str) -> list:
        return list(self.server.accounts[token]["keys"])

    def create_key(self, token: str, name: str, group_id: int) -> dict:
        self.server.key_posts += 1
        row = {"id": 1, "name": name, "group_id": group_id, "status": "active", "key": KEY}
        self.server.accounts[token]["keys"].append(row)
        self.server.error("key")
        return row

    def models(self, key: str) -> list:
        if key != KEY:
            raise AssertionError("Потерян полный ключ")
        self.server.error("models")
        return ["fixture-model"]

    def me(self, token: str) -> dict:
        self.server.error("me")
        return {"balance": self.server.balance}


class JobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertIsNotNone(JobManager, "Нужен новый JobManager")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "accounts.sqlite3"
        self.repo = Repository(self.path)
        self.server = Server()
        self.manager = self.make_manager()
        self.addCleanup(self.server.release.set)

    def make_manager(self):
        manager = JobManager(self.repo, api_factory=self.server.api, mail_factory=self.server.mail)
        self.addCleanup(manager.close)
        return manager

    def finish(self, job: str, timeout: float = 20) -> dict:
        self.assertTrue(self.manager.wait(job, timeout), "Фоновое задание не завершилось")
        result = self.manager.status(job)
        json.dumps(result, allow_nan=False)
        return result

    def test_register_defaults_to_tinyhost_provider(self) -> None:
        result = self.finish(self.manager.start("register", interval=0))
        self.assertEqual(result["done"], 1)
        self.assertEqual(self.server.mail_names, ["tinyhost"])

    def test_mailbox_rate_limit_marks_item_waiting_without_registration_post(self) -> None:
        class LimitedMail:
            def new_mailbox(self, domains=None):
                raise TempMailRateLimited("PRIVATE provider detail")

        manager = JobManager(
            self.repo, api_factory=self.server.api, mail_factory=lambda name: LimitedMail(),
        )
        self.addCleanup(manager.close)
        job = manager.start("register", interval=0, max_attempts=1)
        self.assertTrue(manager.wait(job, 20), "Задание с лимитом почты не завершилось")
        result = manager.status(job)
        self.assertEqual((result["waiting"], result["failed"], result["done"]), (1, 0, 0))
        self.assertEqual(result["items"][0]["status"], "waiting")
        self.assertIn("лимит", result["items"][0]["error"].casefold())
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertEqual(self.server.posts, 0)

    def test_register_checkpoint_precedes_post_and_thousand_items_complete(self) -> None:
        def inspect(email: str) -> None:
            row = self.repo.find(email)
            self.assertEqual(row["stage"], "registering")
            self.assertIn("password", row)
        self.server.before_register = inspect
        job = self.manager.start("register", count=1000, workers=8, interval=0)
        result = self.finish(job, 60)
        self.assertEqual((result["status"], result["done"], result["failed"]), ("completed", 1000, 0))
        self.assertEqual(self.repo.count(), 1000)
        self.assertEqual(self.server.created, 1000)
        self.assertEqual(self.server.posts, 1000)
        self.assertLessEqual(len(result["items"]), 250)
        self.assertTrue(result["has_more"])
        self.assertNotIn("items", self.manager.jobs()[0])
        self.assertEqual(self.repo.find("new1@example.invalid")["api_key"], KEY)

    def test_uncertain_register_reconciles_with_login_without_second_post(self) -> None:
        self.server.fail["register"] = [ApiError("SECRET-PASSWORD", uncertain=True)]
        result = self.finish(self.manager.start("register", interval=0))
        self.assertEqual(result["done"], 1)
        self.assertEqual((self.server.created, self.server.posts, self.server.logins), (1, 1, 1))
        self.assertEqual(self.repo.accounts()[0]["stage"], "complete")

    def test_uncertain_login_failure_waits_and_resume_reuses_provider(self) -> None:
        self.server.fail["register"] = [ApiError("после POST", uncertain=True)]
        self.server.fail["login"] = [ApiError("неясно", status=401)]
        job = self.manager.start("register", mail_name="saved-provider", interval=0)
        result = self.finish(job)
        self.assertEqual((result["waiting"], result["failed"]), (1, 0))
        self.assertEqual(self.repo.accounts()[0]["stage"], "registering")
        self.assertEqual(self.manager.resume(job), job)
        self.assertEqual(self.finish(job)["done"], 1)
        self.assertEqual((self.server.created, self.server.posts), (1, 1))
        self.assertEqual(set(self.server.mail_names), {"saved-provider"})

    def test_failed_item_is_not_replaced_or_automatically_resumed(self) -> None:
        self.server.fail["settings"] = [ApiError("нет связи") for _ in range(3)]
        job = self.manager.start("register", interval=0, max_attempts=3)
        result = self.finish(job)
        self.assertEqual((result["failed"], self.server.created, result["items"][0]["attempts"]), (1, 1, 3))
        self.manager.resume(job)
        self.assertEqual(self.finish(job)["failed"], 1)
        self.assertEqual(self.server.created, 1)

    def test_uncertain_key_keeps_single_server_key(self) -> None:
        self.server.fail["key"] = [ApiError("после POST ключа", uncertain=True)]
        result = self.finish(self.manager.start("register", interval=0))
        self.assertEqual(result["done"], 1)
        self.assertEqual(self.server.key_posts, 1)
        self.assertEqual(self.repo.accounts()[0]["api_key"], KEY)

    def test_stop_resume_preserves_inflight_checkpoint_and_process_lock(self) -> None:
        for i in range(6):
            self.repo.upsert(saved(i))
        self.server.block = True
        job = self.manager.start("refresh", workers=1, interval=0)
        self.assertTrue(self.server.entered.wait(3))
        second = self.make_manager()
        with self.assertRaises(JobError):
            second.start("checkin", interval=0)
        with self.assertRaises(JobError):
            second.resume(job)
        self.manager.stop(job)
        self.server.release.set()
        result = self.finish(job)
        self.assertEqual(result["status"], "stopped")
        self.assertGreater(result["pending"], 0)
        self.assertEqual(result["running"], 0)
        self.manager.close()
        self.manager = second
        self.server.block = False
        second.resume(job)
        result = self.finish(job)
        self.assertEqual((result["done"], result["failed"]), (6, 0))

    def test_new_repository_does_not_reset_live_running(self) -> None:
        self.repo.upsert(saved())
        self.server.block = True
        job = self.manager.start("refresh", interval=0)
        self.assertTrue(self.server.entered.wait(3))
        Repository(self.path)
        self.assertEqual(self.manager.status(job)["running"], 1)
        self.server.release.set()
        self.assertEqual(self.finish(job)["done"], 1)

    def test_duplicate_start_race_has_only_one_executor(self) -> None:
        self.repo.upsert(saved())
        self.server.block = True
        managers = [self.make_manager() for _ in range(4)]
        barrier = threading.Barrier(4)
        def start(manager):
            barrier.wait(3)
            try:
                return manager.start("refresh", interval=0)
            except JobError:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(start, managers))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.server.release.set()
        for manager, job in zip(managers, results):
            if job:
                self.assertTrue(manager.wait(job, 5))
        self.assertEqual(self.server.logins, 1)

    def test_refresh_only_reads_balance_and_saves_utc_timestamps(self) -> None:
        self.repo.upsert(saved())
        for value, expected in ((12.5, 12.5), (0, 0), (-1, -1), (True, None),
                                ("12.5", None), (float("inf"), None), (float("nan"), None), (None, None)):
            previous = self.repo.find("user0@example.invalid")
            self.server.balance = value
            result = self.finish(self.manager.start("refresh", interval=0))
            self.assertEqual(result["done"], 1)
            row = self.repo.find("user0@example.invalid")
            self.assertEqual(row["balance"], previous["balance"] if expected is None else expected)
            if expected is None:
                self.assertEqual(row["balance_checked_at"], previous["balance_checked_at"])
            for field in ("balance_checked_at", "check_in_checked_at"):
                self.assertEqual(datetime.fromisoformat(row[field].replace("Z", "+00:00")).utcoffset(), timedelta(0))
            self.assertEqual(bool(row.get("balance_error")), expected is None)
            self.assertEqual(row["api_key"], KEY)
        self.assertEqual((self.server.posts, self.server.key_posts), (0, 0))

    def test_status_never_leaks_exception_or_state_secrets(self) -> None:
        self.repo.upsert(saved(mailbox={"provider": "fake", "password": "MAILBOX-SECRET"}))
        self.server.fail["login"] = [RuntimeError("SECRET-PASSWORD " + KEY + " CAPTCHA-SECRET MAILBOX-SECRET")]
        result = self.finish(self.manager.start("refresh", interval=0, max_attempts=1, captcha_token="CAPTCHA-SECRET"))
        public = json.dumps([result, self.manager.jobs()], ensure_ascii=False)
        for secret in ("SECRET-PASSWORD", KEY, "CAPTCHA-SECRET", "MAILBOX-SECRET", "mailbox", "password", "api_key", "captcha_token"):
            self.assertNotIn(secret, public)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            dump = "\n".join(connection.iterdump())
        self.assertNotIn("CAPTCHA-SECRET", dump)
        self.assertIsNotNone(result["items"][0]["error"])

    def test_captcha_only_one_account_and_fresh_token_on_resume(self) -> None:
        self.server.settings["turnstile_enabled"] = True
        job = self.manager.start("register", count=3, workers=1, interval=0, captcha_token="one-use")
        result = self.finish(job)
        self.assertEqual((result["done"], result["waiting"]), (1, 2))
        self.assertEqual(self.server.tokens, ["one-use"])
        self.manager.resume(job, captcha_token="fresh-use")
        result = self.finish(job)
        self.assertEqual((result["done"], result["waiting"]), (2, 1))
        self.assertEqual(self.server.created, 3)
        self.assertEqual(self.server.tokens, ["one-use", "fresh-use"])

    def test_captcha_not_reused_for_two_api_operations(self) -> None:
        self.server.settings.update(turnstile_enabled=True, email_verify_enabled=True)
        result = self.finish(self.manager.start("register", interval=0, captcha_token="single-operation"))
        self.assertEqual(result["waiting"], 1)
        self.assertEqual(self.server.tokens, ["single-operation"])
        self.assertEqual(self.server.posts, 0)

    def test_429_pauses_whole_job_and_retries_are_bounded(self) -> None:
        for i in range(2):
            self.repo.upsert(saved(i))
        self.server.fail["login"] = [ApiError("лимит", status=429, retry_after="0.2")]
        result = self.finish(self.manager.start("refresh", interval=0, workers=1))
        self.assertEqual(result["done"], 2)
        self.assertGreaterEqual(self.server.call_times[1] - self.server.call_times[0], 0.17)
        self.server.fail["login"] = [ApiError("лимит", status=429, retry_after="0") for _ in range(4)]
        result = self.finish(self.manager.start("refresh", emails=["user0@example.invalid"], interval=0, max_attempts=2))
        self.assertEqual((result["failed"], result["items"][0]["attempts"]), (1, 2))

    def test_http_date_pause_can_be_stopped_promptly(self) -> None:
        self.repo.upsert(saved())
        retry = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
        self.server.fail["login"] = [ApiError("лимит", status=429, retry_after=retry)]
        job = self.manager.start("refresh", interval=0)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.manager.status(job)["status"] != "paused":
            time.sleep(0.01)
        self.assertEqual(self.manager.status(job)["status"], "paused")
        self.manager.stop(job)
        self.assertTrue(self.manager.wait(job, 2))
        self.assertEqual(self.manager.status(job)["status"], "stopped")

    def test_403_is_systemic_but_individual_failure_does_not_kill_job(self) -> None:
        for i in range(3):
            self.repo.upsert(saved(i))
        self.server.fail["login"] = [ApiError("доступ", status=403)]
        result = self.finish(self.manager.start("refresh", interval=0))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["pending"], 2)
        self.assertEqual(self.server.logins, 1)
        self.server.fail["login"] = [ApiError("неверный пароль", status=401)]
        result = self.finish(self.manager.start("refresh", interval=0))
        self.assertEqual((result["done"], result["failed"]), (2, 1))

    def test_claim_atomic_checkpoint_rollback_and_stale_resume(self) -> None:
        self.repo.upsert(saved())
        self.server.block = True
        job = self.manager.start("refresh", interval=0)
        self.assertTrue(self.server.entered.wait(3))
        self.manager.stop(job)
        self.server.release.set()
        self.finish(job)
        # Имитируем checkpoint аварийно завершённого процесса при свободной ОС-блокировке.
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE job_items SET status='running' WHERE job_id=?", (job,))
            connection.execute("UPDATE jobs SET status='running' WHERE id=?", (job,))
        self.server.block = False
        self.manager.resume(job)
        self.assertEqual(self.finish(job)["done"], 1)

    def test_checkpoint_rolls_back_account_when_item_update_fails(self) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON job_items "
                               "WHEN NEW.stage='registered' BEGIN SELECT RAISE(ABORT,'fixture'); END")
        job = self.manager.start("register", interval=0)
        result = self.finish(job)
        self.assertEqual(result["status"], "failed")
        self.assertIsNotNone(result["error"])
        self.assertEqual(self.repo.accounts()[0]["stage"], "registering")
        self.assertEqual(result["items"][0]["stage"], "registering")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("DROP TRIGGER fail_checkpoint")
        self.manager.resume(job)
        self.assertEqual(self.finish(job)["done"], 1)
        self.assertEqual(self.server.posts, 1)

    def test_duplicate_mailbox_cannot_overwrite_existing_account(self) -> None:
        original = self.repo.upsert(saved(email="new1@example.invalid"))
        result = self.finish(self.manager.start("register", interval=0))
        self.assertEqual(self.repo.find("new1@example.invalid"), original)
        self.assertEqual(self.server.posts, 0)
        self.assertEqual(result["failed"], 1)

    def test_resume_reads_fresh_account_instead_of_overwriting_new_key(self) -> None:
        self.repo.upsert(saved(api_key="sk-old"))
        self.server.fail["login"] = [ApiError("captcha", code="CAPTCHA_REQUIRED")]
        job = self.manager.start("refresh", interval=0)
        self.assertEqual(self.finish(job)["waiting"], 1)
        self.repo.update("user0@example.invalid", api_key=KEY)
        self.manager.resume(job)
        self.assertEqual(self.finish(job)["done"], 1)
        self.assertEqual(self.repo.find("user0@example.invalid")["api_key"], KEY)

    def test_captcha_code_waits_even_with_uninformative_message(self) -> None:
        self.repo.upsert(saved())
        self.server.fail["login"] = [ApiError("требуется проверка", code="CAPTCHA_REQUIRED")]
        result = self.finish(self.manager.start("refresh", interval=0))
        self.assertEqual((result["waiting"], result["failed"]), (1, 0))

    def test_os_lock_rejects_another_process_and_crash_releases_only_its_job(self) -> None:
        self.repo.upsert(saved())
        script = '''
import sys, threading, os
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from xingchi_repository import Repository
from xingchi_jobs import JobManager
class BlockingApi:
    def login(self, *args):
        print("READY", flush=True)
        threading.Event().wait(10)
        raise RuntimeError("тайм-аут стенда")
threading.Timer(15, lambda: os._exit(4)).start()
m = JobManager(Repository(Path(sys.argv[2])), api_factory=BlockingApi)
j = m.start("refresh", interval=0)
m.wait(j)
'''
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1]), str(self.path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        def cleanup() -> None:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        self.addCleanup(cleanup)
        self.assertEqual(process.stdout.readline().strip(), "READY")
        job = self.manager.jobs()[0]["id"]
        self.assertEqual(self.manager.status(job)["running"], 1)
        with self.assertRaises(JobError):
            self.manager.resume(job)
        Repository(self.path)
        self.assertEqual(self.manager.status(job)["running"], 1)
        process.kill()
        process.communicate(timeout=5)
        self.manager.resume(job)
        self.assertEqual(self.finish(job)["done"], 1)

    def test_parameter_validation_has_no_background_side_effects(self) -> None:
        for kwargs in ({"kind": "bad"}, {"workers": 0}, {"workers": 9}, {"workers": True},
                       {"count": 0}, {"count": 100001}, {"count": True}, {"interval": -1},
                       {"interval": float("nan")}, {"interval": float("inf")}, {"interval": True},
                       {"max_attempts": 0}, {"max_attempts": 11}, {"max_attempts": True},
                       {"captcha_token": ""}, {"key_name": ""}, {"mail_name": ""}, {"group_name": ""}):
            options = {"kind": "register", **kwargs}
            with self.subTest(options=options), self.assertRaises((JobError, ValueError)):
                self.manager.start(**options)
        self.assertEqual(self.manager.jobs(), [])
        with self.assertRaises((JobError, ValueError)):
            self.manager.status("missing")
        self.manager.close()
        with self.assertRaises(JobError):
            self.manager.start("register")


if __name__ == "__main__":
    unittest.main()
