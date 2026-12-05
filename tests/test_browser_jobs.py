"""Регрессии browser jobs: локальные fakes, без сети и файлов реестра."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_flow import API_KEY, EMAIL, PASSWORD, FakeApi, MemoryStore
from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError
from xingchi_jobs import JobError, JobManager, _ApiGuard, _MailboxGuard, _Stopped
from xingchi_temp import MailTM, TempMailTimeout, TinyHost, _wait_code
from xingchi_browser_errors import (
    BrowserControlError, BrowserInteractionRequired, BrowserUnavailable,
)
from xingchi_reporting import ReportingRunner
from xingchi_repository import Repository, RepositoryError, encode
from test_jobs import Server, saved


class FakeGate:
    """Gate jobs с наблюдаемой остановкой до настоящей fake-отправки."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.gates: list[bool] = []
        self.rates: list[ApiError] = []
        self.aborts: list[str] = []

    def wait_gate(self, *, reserve: bool = True) -> None:
        self.gates.append(reserve)
        if self.stop_event.is_set():
            raise _Stopped()

    def rate_limited(self, exc: ApiError) -> None:
        self.rates.append(exc)

    def abort(self, message: str) -> None:
        self.aborts.append(message)
        self.stop_event.set()


class FakeBrowserRuntime:
    instances: list[FakeBrowserRuntime] = []

    def __init__(self, *, max_contexts: int, headed: bool = True) -> None:
        self.max_contexts = max_contexts
        self.headed = headed
        self.closed = False
        self.active = 0
        self.events: list[str] = []
        self.instances.append(self)

    def status(self) -> dict:
        return {"engine": "camoufox", "status": "ready", "active_contexts": self.active,
                "max_contexts": self.max_contexts, "secret": "NEVER-EXPOSE"}

    def close(self) -> None:
        if self.active:
            raise AssertionError("Runtime закрыт до services")
        self.closed = True
        self.events.append("runtime-close")


class FakeBrowserService(FakeApi):
    handles_browser_interaction = True

    def __init__(self, runtime, *, stop_event=None, before_submit=None, account_id=None) -> None:
        super().__init__()
        self.runtime = runtime
        self.settings["turnstile_enabled"] = True
        self.stop_event = stop_event
        self.before_submit = before_submit
        self.account_id = account_id
        self.closed = False
        self.runtime.active += 1
        self.runtime.events.append("service-open")

    def close(self) -> None:
        self.closed = True
        self.runtime.active -= 1
        self.runtime.events.append("service-close")


@contextmanager
def browser_modules():
    runtime_module = types.ModuleType("xingchi_browser_runtime")
    runtime_module.BrowserRuntime = FakeBrowserRuntime
    service_module = types.ModuleType("xingchi_browser_service")
    service_module.BrowserService = FakeBrowserService
    with patch.dict(sys.modules, {runtime_module.__name__: runtime_module,
                                  service_module.__name__: service_module}):
        yield


class BrowserFlowTests(unittest.TestCase):
    def test_browser_capability_runs_registration_without_manual_token(self) -> None:
        api, store = FakeApi(), MemoryStore()
        api.handles_browser_interaction = True
        api.settings["turnstile_enabled"] = True
        result = Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(api.register_calls, [(EMAIL, PASSWORD, None)])
        self.assertTrue(api.settings["turnstile_enabled"])

    def test_http_and_truthy_untrusted_capabilities_keep_captcha_guard(self) -> None:
        for capability in (None, False, "yes", 1):
            with self.subTest(capability=capability):
                api, store = FakeApi(), MemoryStore()
                api.handles_browser_interaction = capability
                api.settings["turnstile_enabled"] = True
                with self.assertRaises(FlowError):
                    Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertEqual(api.register_calls, [])
                self.assertEqual(store.state["stage"], "prepared")


class ApiScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeBrowserRuntime.instances = []
        self.repo = object()

    def test_injected_zero_argument_factory_is_http_compatible_and_closes_on_error(self) -> None:
        api = FakeApi()
        closed = []
        api.close = lambda: closed.append("closed")
        manager = JobManager(self.repo, api_factory=lambda: api)
        self.addCleanup(manager.close)
        with self.assertRaisesRegex(ValueError, "caller"):
            with manager.api_scope(account_id=EMAIL) as scoped:
                self.assertIs(scoped, api)
                raise ValueError("caller")
        self.assertEqual(closed, ["closed"])
        self.assertEqual(manager.browser_status()["execution_mode"], "http")
        self.assertEqual(FakeBrowserRuntime.instances, [])

    def test_production_scopes_share_one_runtime_and_close_services_before_shutdown(self) -> None:
        manager = JobManager(self.repo)
        with browser_modules():
            try:
                with manager.api_scope(account_id=EMAIL) as first:
                    with manager.api_scope(account_id="other@example.invalid") as second:
                        self.assertIsNot(first, second)
                        self.assertIs(first.runtime, second.runtime)
                        self.assertEqual(first.account_id, EMAIL)
                        status = manager.browser_status()
                        self.assertEqual(status["execution_mode"], "browser")
                        self.assertEqual(status["engine"], "camoufox")
                        self.assertEqual(status["status"], "ready")
                        self.assertEqual(set(status), {"execution_mode", "engine", "status", "active_contexts"})
                        self.assertEqual(status["active_contexts"], 2)
                        self.assertNotIn("NEVER-EXPOSE", json.dumps(status))
                    self.assertTrue(second.closed)
                    self.assertFalse(first.runtime.closed)
                self.assertTrue(first.closed)
            finally:
                manager.close()
        self.assertEqual(len(FakeBrowserRuntime.instances), 1)
        runtime = FakeBrowserRuntime.instances[0]
        self.assertEqual(runtime.max_contexts, 8)
        self.assertEqual(runtime.events[-2:], ["service-close", "runtime-close"])

    def test_job_callback_rechecks_stop_after_browser_wait(self) -> None:
        manager, gate = JobManager(self.repo), FakeGate()
        with browser_modules():
            try:
                with manager.api_scope(runtime=gate, account_id=EMAIL) as api:
                    self.assertIsInstance(api, _ApiGuard)
                    api.public_settings()
                    gate.stop_event.set()
                    with self.assertRaises(_Stopped):
                        api.api.before_submit()
                self.assertTrue(api.api.closed)
            finally:
                manager.close()
        self.assertEqual(gate.gates, [True, False])

    def test_standalone_scope_keeps_runtime_alive_until_scope_finally(self) -> None:
        manager = JobManager(self.repo)
        closing = threading.Event()
        finished = threading.Event()
        with browser_modules():
            with manager.api_scope(account_id=EMAIL) as api:
                def close_manager() -> None:
                    closing.set()
                    manager.close()
                    finished.set()
                thread = threading.Thread(target=close_manager)
                thread.start()
                self.assertTrue(closing.wait(1))
                self.assertTrue(api.stop_event.wait(1))
                self.assertFalse(finished.is_set())
                self.assertFalse(api.runtime.closed)
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(finished.is_set())
            self.assertTrue(api.runtime.closed)
        with self.assertRaises(JobError):
            with manager.api_scope():
                self.fail("Закрытый manager открыл scope")


class MailCancellationTests(unittest.TestCase):
    def test_wait_code_stops_between_poll_requests_without_waiting_timeout(self) -> None:
        from xingchi_temp import TempMailCancelled
        stop = threading.Event()
        calls = []
        def inbox(box):
            calls.append("inbox")
            stop.set()
            return []
        started = time.monotonic()
        with self.assertRaises(TempMailCancelled):
            _wait_code({}, set(), 30, 10, inbox, lambda box, uid: "", stop_event=stop)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(calls, ["inbox"])

    def test_provider_wait_code_forwards_cancellation_and_keeps_timeout_type(self) -> None:
        from xingchi_temp import TempMailCancelled
        stop = threading.Event()
        stop.set()
        for cls in (TinyHost, MailTM):
            with self.subTest(provider=cls.__name__):
                mailbox = cls()
                mailbox.inbox = lambda box: self.fail("Отмена должна предшествовать чтению")
                with self.assertRaises(TempMailCancelled):
                    mailbox.wait_code({}, stop_event=stop)
        with self.assertRaises(TempMailTimeout):
            _wait_code({}, set(), 0, 0, lambda box: [], lambda box, uid: "")

    def test_mailbox_guard_passes_stop_only_to_compatible_signature(self) -> None:
        class Cancellable:
            def wait_code(self, box, *, timeout, baseline, stop_event=None):
                self.seen = stop_event
                return "123456"
        class Legacy:
            def wait_code(self, box, *, timeout, baseline):
                return "654321"
        gate, new, old = FakeGate(), Cancellable(), Legacy()
        self.assertEqual(_MailboxGuard(new, gate, existing=True).wait_code(
            {}, timeout=1, baseline=set()), "123456")
        self.assertIs(new.seen, gate.stop_event)
        self.assertEqual(_MailboxGuard(old, gate, existing=True).wait_code(
            {}, timeout=1, baseline=set()), "654321")

    def test_mailbox_typeerror_is_not_retried_as_signature_detection(self) -> None:
        class Broken:
            calls = 0
            def wait_code(self, box, *, timeout, baseline, stop_event=None):
                self.calls += 1
                raise TypeError("Ошибка внутри провайдера")
        mailbox = Broken()
        with self.assertRaises(TypeError):
            _MailboxGuard(mailbox, FakeGate(), existing=True).wait_code({}, timeout=1, baseline=set())
        self.assertEqual(mailbox.calls, 1)


class BrowserControlPropagationTests(unittest.TestCase):
    def test_balance_snapshot_propagates_browser_controls_before_key_creation(self) -> None:
        for error_type in (BrowserInteractionRequired, BrowserUnavailable, BrowserControlError):
            with self.subTest(error=error_type.__name__):
                api, store = FakeApi(), MemoryStore()
                error = error_type("PRIVATE URL/SECRET")
                def fail(token):
                    raise error
                api.me = fail
                with self.assertRaises(error_type) as raised:
                    Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertIs(raised.exception, error)
                self.assertEqual(api.create_key_calls, [])
                self.assertEqual(store.state["stage"], "checked_in")

    def test_reporting_balance_and_slots_propagate_controls_instead_of_done_snapshot(self) -> None:
        for balance in (False, True):
            for error_type in (BrowserInteractionRequired, BrowserUnavailable, BrowserControlError):
                with self.subTest(balance=balance, error=error_type.__name__):
                    api, store = FakeApi(), MemoryStore()
                    error = error_type("PRIVATE PROFILE/SECRET")
                    def fail(token):
                        raise error
                    api.me = api.dashboard_stats = fail
                    runner = ReportingRunner(api, store)
                    with self.assertRaises(error_type) as raised:
                        runner.collect({}, "opaque-session", balance=balance, slots=("stats",))
                    self.assertIs(raised.exception, error)
                    self.assertEqual(store.history, [])


class ReviewRegressionTests(unittest.TestCase):
    def test_scope_cleanup_does_not_replace_original_uncertain_operation_error(self) -> None:
        api = FakeApi()
        original = ApiError("PRIVATE mutation", uncertain=True)
        def close():
            raise BrowserUnavailable("PRIVATE cleanup")
        api.close = close
        gate = FakeGate()
        manager = JobManager(object(), api_factory=lambda: api)
        self.addCleanup(manager.close)
        with self.assertRaises(ApiError) as raised:
            with manager.api_scope(runtime=gate):
                raise original
        self.assertIs(raised.exception, original)
        self.assertTrue(raised.exception.uncertain)
        self.assertTrue(gate.stop_event.is_set())
        self.assertNotIn("PRIVATE", json.dumps(gate.aborts))

    def test_reporting_propagates_structured_captcha_without_http403(self) -> None:
        for code in ("CAPTCHA_REQUIRED", "TURNSTILE_VERIFICATION_FAILED"):
            for status in (None, 400):
                for balance in (False, True):
                    with self.subTest(code=code, status=status, balance=balance):
                        api, store = FakeApi(), MemoryStore()
                        error = ApiError("PRIVATE", status=status, code=code, uncertain=False)
                        def fail(token):
                            raise error
                        api.me = api.dashboard_stats = fail
                        with self.assertRaises(ApiError) as raised:
                            ReportingRunner(api, store).collect({}, "opaque", slots=("stats",), balance=balance)
                        self.assertIs(raised.exception, error)
                        self.assertEqual(store.history, [])

    def test_invalid_refresh_preserves_last_successful_balance_and_timestamp(self) -> None:
        for profile in ({}, None, {"balance": True}, {"balance": float("nan")}, {"balance": "23.5"}):
            with self.subTest(profile=profile):
                api, store = FakeApi(), MemoryStore()
                api.me = lambda token: profile
                state = saved(balance=23.5, balance_checked_at="2026-11-26T00:00:00+00:00")
                JobManager._refresh(api, store, state, None)
                self.assertEqual(store.state["balance"], 23.5)
                self.assertEqual(store.state["balance_checked_at"], "2026-11-26T00:00:00+00:00")
                self.assertTrue(store.state["balance_error"])


class BrowserJobPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repository(Path(self.tmp.name) / "synthetic.sqlite3")
        self.server = Server()
        self.managers = []
        self.addCleanup(self.close_managers)

    def close_managers(self) -> None:
        for manager in self.managers:
            manager.close()

    def manager(self, *, production=False, **kwargs):
        if not production:
            kwargs.setdefault("api_factory", self.server.api)
        manager = JobManager(self.repo, mail_factory=self.server.mail, **kwargs)
        if production:
            def forbid_http():
                raise AssertionError("Production browser job попытался вызвать HTTP Service")
            manager.api_factory = forbid_http
        self.managers.append(manager)
        return manager

    def finish(self, manager, job):
        self.assertTrue(manager.wait(job, 5), "Fake job не завершился")
        return manager.status(job)

    def test_production_job_defaults_browser_without_token_and_closes_attempt_lease(self) -> None:
        FakeBrowserRuntime.instances = []
        manager = self.manager(production=True)
        with browser_modules():
            job = manager.start("register", interval=0)
            result = self.finish(manager, job)
            self.assertEqual(result["done"], 1)
            self.assertEqual(result["waiting"], 0)
            self.assertEqual(manager.browser_status()["execution_mode"], "browser")
            runtime = FakeBrowserRuntime.instances[0]
            self.assertEqual(runtime.active, 0)
            self.assertFalse(runtime.closed)
            self.assertEqual(runtime.events, ["service-open", "service-close"])
            with self.repo._transaction() as connection:
                params = self.repo._decode(connection.execute(
                    "SELECT params_json FROM jobs WHERE id=?", (job,)).fetchone()[0])
            self.assertEqual(params["execution_mode"], "browser")
            self.assertNotIn("opaque", json.dumps(params))

    def test_injected_factory_default_http_is_saved_and_each_retry_is_closed(self) -> None:
        created = []
        def factory():
            api = self.server.api()
            api.closed = False
            api.close = lambda: setattr(api, "closed", True)
            created.append(api)
            return api
        self.server.fail["register"] = [ApiError("unknown", uncertain=True)]
        manager = self.manager(api_factory=factory)
        job = manager.start("register", interval=0)
        result = self.finish(manager, job)
        self.assertEqual(result["done"], 1)
        self.assertEqual((self.server.posts, self.server.logins), (1, 1))
        self.assertEqual(len(created), 2)
        self.assertTrue(all(api.closed for api in created))
        with self.repo._transaction() as connection:
            params = self.repo._decode(connection.execute(
                "SELECT params_json FROM jobs WHERE id=?", (job,)).fetchone()[0])
        self.assertEqual(params["execution_mode"], "http")

    def test_legacy_resume_sets_mode_atomically_without_changing_checkpoints_or_eligibility(self) -> None:
        manager = self.manager(execution_mode="browser")
        launches = []
        def launch(job_id, params, lease, token, **kwargs):
            with self.repo._transaction() as connection:
                persisted = self.repo._decode(connection.execute(
                    "SELECT params_json FROM jobs WHERE id=?", (job_id,)).fetchone()[0])
            launches.append((copy.deepcopy(params), persisted))
            lease.close()
        with patch.object(manager, "_launch", side_effect=launch):
            job = manager.start("register", count=4, interval=0, execution_mode="http")
            checkpoint = saved(stage="creating_key", mailbox={"provider": "mailtm", "address": EMAIL},
                               checkin_pending=True, lottery_pending={"operation_id": "pending-op"})
            with self.repo._transaction(write=True) as connection:
                params = self.repo._decode(connection.execute(
                    "SELECT params_json FROM jobs WHERE id=?", (job,)).fetchone()[0])
                params.pop("execution_mode", None)
                connection.execute("UPDATE jobs SET params_json=? WHERE id=?", (encode(params), job))
                rows = connection.execute("SELECT id FROM job_items WHERE job_id=? ORDER BY position", (job,)).fetchall()
                for row, status in zip(rows, ("waiting", "done", "failed", "pending")):
                    connection.execute("UPDATE job_items SET status=?,attempts=7,stage=?,state_json=? WHERE id=?",
                                       (status, "creating_key", encode(checkpoint), row[0]))
            manager.resume(job)
        params, persisted = launches[-1]
        self.assertEqual(params["execution_mode"], "browser")
        self.assertEqual(persisted["execution_mode"], "browser")
        with self.repo._transaction() as connection:
            rows = connection.execute("SELECT status,attempts,stage,state_json FROM job_items WHERE job_id=? ORDER BY position",
                                      (job,)).fetchall()
        self.assertEqual([row["status"] for row in rows], ["pending", "done", "failed", "pending"])
        for row in rows:
            self.assertEqual(row["attempts"], 7)
            self.assertEqual(row["stage"], "creating_key")
            self.assertEqual(self.repo._decode(row["state_json"]), checkpoint)

    def test_saved_http_mode_is_preserved_when_manager_now_defaults_browser(self) -> None:
        first = self.manager()
        self.server.settings["turnstile_enabled"] = True
        job = first.start("register", interval=0, execution_mode="http")
        self.assertEqual(self.finish(first, job)["waiting"], 1)
        second = self.manager(execution_mode="browser")
        captured = []
        def launch(job_id, params, lease, token, **kwargs):
            captured.append(copy.deepcopy(params))
            lease.close()
        with patch.object(second, "_launch", side_effect=launch):
            second.resume(job)
        self.assertEqual(captured[0]["execution_mode"], "http")

    def test_browser_control_marks_waiting_without_retry_or_secret_token_hint(self) -> None:
        for method in ("login", "me"):
            for error_type in (BrowserInteractionRequired, BrowserUnavailable, BrowserControlError):
                with self.subTest(method=method, error=error_type.__name__):
                    self.repo.upsert(saved())
                    self.server.fail[method] = [error_type("SECRET captcha_token PRIVATE URL")]
                    manager = self.manager(execution_mode="browser")
                    job = manager.start("refresh", interval=0)
                    result = self.finish(manager, job)
                    self.assertEqual((result["waiting"], result["done"], result["failed"]), (1, 0, 0))
                    self.assertEqual(result["items"][0]["attempts"], 1)
                    public = json.dumps(result, ensure_ascii=False)
                    self.assertNotIn("SECRET", public)
                    self.assertNotIn("captcha_token", public)
                    self.assertNotIn("одноразовый токен", public)
                    self.assertIn("браузер", public.casefold())

    def test_repository_error_remains_primary_in_persisted_job_error_when_cleanup_fails(self) -> None:
        for index in range(3):
            self.repo.upsert(saved(index))
        created = []

        def factory():
            api = self.server.api()
            created.append(api)
            if len(created) == 2:
                def close():
                    raise BrowserUnavailable("PRIVATE cleanup URL/token")
                api.close = close
            return api

        original_upsert = self.repo._upsert

        def fail_second_checkpoint(connection, state):
            if state["email"] == "user1@example.invalid":
                raise RepositoryError("PRIVATE database path/password")
            return original_upsert(connection, state)

        manager = self.manager(api_factory=factory)
        with patch.object(self.repo, "_upsert", side_effect=fail_second_checkpoint):
            job = manager.start("refresh", interval=0, workers=1)
            result = self.finish(manager, job)
        with self.repo._transaction() as connection:
            persisted_error = connection.execute(
                "SELECT error FROM jobs WHERE id=?", (job,),
            ).fetchone()[0]
        self.assertEqual(result["status"], "failed")
        self.assertEqual((result["done"], result["pending"]), (1, 2))
        self.assertEqual([item["attempts"] for item in result["items"]], [1, 1, 0])
        self.assertTrue(manager._runtimes[job].stop_event.is_set())
        self.assertEqual(result["error"], persisted_error)
        self.assertTrue(persisted_error.startswith("Ошибка хранилища;"), persisted_error)
        self.assertIn("Не удалось закрыть контекст API", persisted_error)
        self.assertNotIn("PRIVATE", persisted_error)
        self.assertNotIn("path/password", persisted_error)
        self.assertNotIn("URL/token", persisted_error)

    def test_durable_done_is_not_demoted_when_attempt_cleanup_fails(self) -> None:
        for error_type in (BrowserUnavailable, _Stopped):
            with self.subTest(error=error_type.__name__):
                def factory():
                    api = self.server.api()
                    def close():
                        raise error_type()
                    api.close = close
                    return api
                manager = self.manager(api_factory=factory)
                before = self.server.posts
                job = manager.start("register", interval=0)
                result = self.finish(manager, job)
                self.assertEqual((result["done"], result["waiting"], result["pending"]), (1, 0, 0))
                self.assertEqual(self.server.posts, before + 1)
                self.assertEqual(result["items"][0]["attempts"], 1)
                manager.resume(job)
                self.assertEqual(self.finish(manager, job)["done"], 1)
                self.assertEqual(self.server.posts, before + 1)

    def test_browser_stop_after_wait_keeps_item_pending_and_does_not_close_whole_runtime(self) -> None:
        class StopsBeforeSubmit(FakeBrowserService):
            def login(self, email, password, captcha_token=None):
                self.stop_event.set()
                self.before_submit()
                raise AssertionError("Submit после Stop")
        self.repo.upsert(saved())
        manager = self.manager(production=True)
        with browser_modules():
            with patch.object(sys.modules["xingchi_browser_service"], "BrowserService", StopsBeforeSubmit):
                result = self.finish(manager, manager.start("checkin", interval=0))
        self.assertEqual((result["status"], result["pending"], result["done"]), ("stopped", 1, 0))
        self.assertEqual(FakeBrowserRuntime.instances[-1].active, 0)
        self.assertFalse(FakeBrowserRuntime.instances[-1].closed)


if __name__ == "__main__":
    unittest.main()
