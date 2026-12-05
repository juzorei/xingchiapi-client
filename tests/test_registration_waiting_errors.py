"""Классификация waiting: только memory fakes, без потоков, файлов и сети."""

from __future__ import annotations

import sys
import threading
import unittest
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xingchi_temp as temp
from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError
from xingchi_jobs import JobManager, _ApiGuard

EMAIL = "waiting@example.invalid"
SECRET = "synthetic-secret-not-for-errors"
BOX = {
    "provider": "tinyhost",
    "address": EMAIL,
    "local": "waiting",
    "domain": "example.invalid",
}


class MemoryStore:
    """Снимки checkpoint без диска и без обхода Provisioner."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.state = deepcopy(
            state
            if state is not None
            else {
                "site": Provisioner.SITE,
                "email": EMAIL,
                "password": SECRET,
                "stage": "prepared",
                "api_key": None,
                "mailbox": BOX,
            }
        )
        self.done = False

    def require_auto_lottery(self) -> None:
        raise AssertionError(
            "Автоматический lottery в registration regression выключен"
        )

    def load(self) -> dict[str, Any]:
        return deepcopy(self.state)

    def append(self, state: dict[str, Any]) -> None:
        self.save(state)

    def save(self, state: dict[str, Any], *, done: bool = False) -> None:
        self.state = deepcopy(state)
        self.done = done


class MemoryRuntime:
    """Синхронная граница scheduler без _Runtime, lease и worker-потоков."""

    def __init__(self, captcha: str | None = None) -> None:
        self.job_id = "memory-job"
        self.params = {
            "max_attempts": 3,
            "key_name": "primary",
            "group_name": "fixture",
        }
        self.captcha = captcha
        self.stop_event = threading.Event()
        self.aborts: list[str] = []
        self.rate_limits: list[ApiError] = []

    def take_captcha(self) -> str | None:
        token, self.captcha = self.captcha, None
        return token

    def wait_gate(self, *, reserve: bool = True) -> None:
        return None

    def abort(self, error: str) -> None:
        self.aborts.append(error)

    def rate_limited(self, error: ApiError) -> None:
        self.rate_limits.append(error)

    def reserve_lottery_draw(self) -> bool:
        raise AssertionError("Lottery в registration regression не вызывается")


class MemoryManager(JobManager):
    """Настоящие _process/_failed с памятью вместо job-items SQL boundary."""

    def __init__(self, api: Any, mail: Any = None) -> None:
        super().__init__(None, api_factory=lambda: api, mail_factory=lambda name: mail)
        self.transitions: list[tuple[str, str | None]] = []
        self.errors: list[Exception] = []

    def _failed(
        self, runtime: Any, item: dict[str, Any], store: Any, exc: Exception
    ) -> None:
        self.errors.append(exc)
        super()._failed(runtime, item, store, exc)

    def _set_item(
        self, runtime: Any, item_id: str, status: str, error: str | None
    ) -> None:
        self.transitions.append((status, error))


class RegistrationApi:
    def __init__(
        self, error: ApiError | None = None, *, email_verify: bool = False
    ) -> None:
        self.error = error
        self.email_verify = email_verify
        self.register_tokens: list[str | None] = []
        self.login_tokens: list[str | None] = []
        self.email_requests = 0
        self.checkins = 0

    def public_settings(self) -> dict[str, bool]:
        return {
            "registration_enabled": True,
            "email_verify_enabled": self.email_verify,
            "turnstile_enabled": True,
        }

    def register(
        self,
        email: str,
        password: str,
        captcha_token: str | None = None,
        verify_code: str | None = None,
    ) -> str:
        self.register_tokens.append(captcha_token)
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return "synthetic-session"

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        self.login_tokens.append(captcha_token)
        return "synthetic-session"

    def check_email(self, email: str, captcha_token: str | None = None) -> None:
        self.email_requests += 1

    def checkin_status(self, token: str) -> dict[str, bool]:
        return {"enabled": True, "claimed_today": True}

    def checkin(self, token: str) -> dict[str, int]:
        self.checkins += 1
        raise AssertionError("Уже выполненная отметка не повторяется")

    def me(self, token: str) -> dict[str, float]:
        return {"balance": 4.5}

    def groups(self, token: str) -> list[dict[str, Any]]:
        return [{"id": 1, "name": "fixture"}]

    def keys(self, token: str) -> list[dict[str, Any]]:
        return [
            {
                "id": 7,
                "name": "primary",
                "group_id": 1,
                "status": "active",
                "key": "sk-synthetic0123456789abcdefghijk",
            }
        ]

    def models(self, key: str) -> list[str]:
        return ["fixture-model"]


class RegistrationWaitingErrorsTests(unittest.TestCase):
    def item(self) -> dict[str, Any]:
        return {"id": "memory-item", "retry_count": 1}

    def process(
        self, manager: MemoryManager, store: MemoryStore, runtime: MemoryRuntime
    ) -> None:
        with patch("xingchi_jobs._ItemStore", return_value=store):
            manager._process(runtime, "register", self.item())

    def deadline_error(self, provider: Any | None = None) -> temp.TempMailError:
        mail = provider if provider is not None else temp.TinyHost()
        with (
            patch.object(mail, "inbox", return_value=[]),
            patch("xingchi_temp.time.monotonic", side_effect=[0.0, 0.1, 1.1]),
            patch("xingchi_temp.time.sleep"),
        ):
            try:
                mail.wait_code(BOX, timeout=1, interval=0.1)
            except temp.TempMailError as exc:
                return exc
        self.fail("Исчерпанный deadline обязан завершить ожидание исключением")

    def test_structured_captcha_403_waits_without_aborting_runtime(self) -> None:
        for code in ("CAPTCHA_REQUIRED", "TURNSTILE_VERIFICATION_FAILED"):
            with self.subTest(code=code):
                api = RegistrationApi(ApiError(SECRET, status=403, code=code))
                runtime = MemoryRuntime()
                guard = _ApiGuard(api, runtime)
                with self.assertRaises(ApiError) as caught:
                    guard.register(EMAIL, SECRET, "manual-one")
                manager, store = MemoryManager(api), MemoryStore()
                manager._failed(runtime, self.item(), store, caught.exception)
                self.assertEqual(
                    manager.transitions[-1][0], "waiting", repr(manager.errors)
                )
                self.assertEqual(runtime.aborts, [])
                self.assertEqual(api.register_tokens, ["manual-one"])
                self.assertNotIn(SECRET, manager.transitions[-1][1])

    def test_manual_fresh_token_resumes_same_registration_checkpoint(self) -> None:
        api = RegistrationApi(ApiError(SECRET, status=403, code="CAPTCHA_REQUIRED"))
        manager, store = MemoryManager(api), MemoryStore()
        first = MemoryRuntime("manual-first")
        self.process(manager, store, first)
        self.assertEqual(manager.transitions[-1][0], "waiting", repr(manager.errors))
        self.assertEqual(first.aborts, [])
        self.assertEqual(store.state["stage"], "prepared")
        self.assertEqual(store.state["mailbox"], BOX)
        second = MemoryRuntime("manual-fresh")
        self.process(manager, store, second)
        self.assertTrue(store.done, repr(manager.errors))
        self.assertEqual(store.state["stage"], "complete")
        self.assertEqual(store.state["mailbox"], BOX)
        self.assertEqual(api.register_tokens, ["manual-first", "manual-fresh"])
        self.assertEqual(api.login_tokens, [])
        self.assertEqual(api.checkins, 0)
        self.assertNotIn("captcha_token", store.state)
        self.assertNotIn("access_token", store.state)

    def test_same_guard_never_sends_the_consumed_manual_token_again(self) -> None:
        api = RegistrationApi(ApiError(SECRET, status=403, code="CAPTCHA_REQUIRED"))
        runtime = MemoryRuntime()
        guard = _ApiGuard(api, runtime)
        with self.assertRaises(ApiError):
            guard.register(EMAIL, SECRET, "manual-one")
        with self.assertRaises(ApiError) as caught:
            guard.register(EMAIL, SECRET, "manual-one")
        self.assertEqual(caught.exception.code, "CAPTCHA_REQUIRED")
        self.assertEqual(api.register_tokens, ["manual-one"])

    def test_non_captcha_403_aborts_even_if_message_mentions_captcha(self) -> None:
        for code in ("FORBIDDEN", None, "captcha_required", "TURNSTILE_FAILED"):
            with self.subTest(code=code):
                api = RegistrationApi(
                    ApiError("captcha turnstile " + SECRET, status=403, code=code)
                )
                runtime = MemoryRuntime()
                with self.assertRaises(ApiError) as caught:
                    _ApiGuard(api, runtime).register(EMAIL, SECRET)
                self.assertTrue(runtime.aborts)
                manager = MemoryManager(api)
                manager._failed(runtime, self.item(), MemoryStore(), caught.exception)
                self.assertEqual(manager.transitions[-1][0], "failed")
                self.assertIn("403", manager.transitions[-1][1])
                self.assertNotIn(SECRET, manager.transitions[-1][1])

    def test_uncertain_registration_captcha_keeps_checkpoint_and_resumes_by_login(
        self,
    ) -> None:
        api = RegistrationApi(
            ApiError(
                SECRET, status=403, code="TURNSTILE_VERIFICATION_FAILED", uncertain=True
            )
        )
        manager, store = MemoryManager(api), MemoryStore()
        runtime = MemoryRuntime("manual-first")
        self.process(manager, store, runtime)
        self.assertEqual(manager.transitions[-1][0], "waiting", repr(manager.errors))
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(store.state["stage"], "registering")
        self.process(manager, store, MemoryRuntime("manual-fresh"))
        self.assertTrue(store.done, repr(manager.errors))
        self.assertEqual(api.register_tokens, ["manual-first"])
        self.assertEqual(api.login_tokens, ["manual-fresh"])

    def test_429_still_uses_rate_limit_policy(self) -> None:
        error = ApiError(SECRET, status=429, retry_after="3")
        api, runtime = RegistrationApi(error), MemoryRuntime()
        with self.assertRaises(ApiError):
            _ApiGuard(api, runtime).register(EMAIL, SECRET)
        manager = MemoryManager(api)
        manager._failed(runtime, self.item(), MemoryStore(), error)
        self.assertEqual(manager.transitions[-1][0], "pending")
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(runtime.rate_limits, [error])
        exhausted = {**self.item(), "retry_count": 3}
        manager._failed(runtime, exhausted, MemoryStore(), error)
        self.assertEqual(manager.transitions[-1][0], "failed")

    def test_only_polling_deadline_has_the_specific_timeout_type(self) -> None:
        for mail in (temp.TinyHost(), temp.MailTM()):
            with self.subTest(provider=mail.provider()):
                error = self.deadline_error(mail)
                timeout_type = getattr(temp, "TempMailTimeout", None)
                self.assertIsNotNone(
                    timeout_type, "Нет отдельного типа исчерпанного deadline"
                )
                self.assertIsInstance(error, timeout_type)
                self.assertIsInstance(error, temp.TempMailError)
                with (
                    patch.object(
                        mail,
                        "inbox",
                        side_effect=temp.TempMailError("invalid response"),
                    ),
                    self.assertRaises(temp.TempMailError) as caught,
                ):
                    mail.wait_code(BOX, timeout=1)
                self.assertNotIsInstance(caught.exception, timeout_type)

    def test_explicit_timeout_cause_chain_waits_without_losing_state(self) -> None:
        timeout = self.deadline_error()
        inner = FlowError("mailbox " + SECRET)
        inner.__cause__ = timeout
        outer = FlowError("registration " + SECRET)
        outer.__cause__ = inner
        runtime, store, manager = MemoryRuntime(), MemoryStore(), MemoryManager(None)
        before = store.load()
        manager._failed(runtime, self.item(), store, outer)
        self.assertEqual(manager.transitions[-1][0], "waiting", repr(manager.errors))
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(store.load(), before)
        self.assertNotIn(SECRET, manager.transitions[-1][1])

    def test_flow_preserves_timeout_cause_and_existing_mail_request(self) -> None:
        timeout = self.deadline_error()
        api, store = RegistrationApi(email_verify=True), MemoryStore()
        runtime, manager = MemoryRuntime("manual-first"), MemoryManager(api)
        mailbox = unittest.mock.Mock()
        mailbox.snapshot.return_value = {"old-message"}
        mailbox.wait_code.side_effect = timeout
        manager.mail_factory = lambda name: mailbox
        self.process(manager, store, runtime)
        self.assertEqual(manager.transitions[-1][0], "waiting", repr(manager.errors))
        self.assertIs(manager.errors[-1].__cause__, timeout)
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(store.state["stage"], "prepared")
        self.assertEqual(store.state["mailbox"], BOX)
        request = deepcopy(store.state["email_verification"])
        self.assertEqual(api.email_requests, 1)
        self.assertEqual(api.register_tokens, [])
        mailbox.wait_code.side_effect = None
        mailbox.wait_code.return_value = "123456"
        self.process(manager, store, MemoryRuntime("manual-fresh"))
        self.assertTrue(store.done, repr(manager.errors))
        self.assertEqual(api.email_requests, 1)
        self.assertEqual(request["baseline"], ["old-message"])
        self.assertEqual(api.register_tokens, ["manual-fresh"])
        self.assertEqual(store.state["mailbox"], BOX)

    def test_deadline_expiring_before_polling_waits_without_new_mail_request(
        self,
    ) -> None:
        api, store = RegistrationApi(email_verify=True), MemoryStore()
        store.state["email_verification"] = {
            "requested_at": 100.0,
            "baseline": ["old-message"],
        }
        before = store.load()
        runtime, manager = MemoryRuntime("manual-one"), MemoryManager(api)
        mailbox = unittest.mock.Mock()
        mailbox.wait_code.side_effect = AssertionError(
            "Исчерпанный deadline нельзя передавать polling"
        )
        manager.mail_factory = lambda name: mailbox
        with patch("xingchi_flow.time.time", side_effect=[200.0, 281.0]):
            self.process(manager, store, runtime)
        self.assertEqual(manager.transitions[-1][0], "waiting", repr(manager.errors))
        self.assertIsInstance(manager.errors[-1].__cause__, temp.TempMailTimeout)
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(store.load(), before)
        self.assertEqual(api.email_requests, 0)
        self.assertEqual(api.register_tokens, [])

    def test_flow_keeps_non_deadline_mail_error_terminal_without_exposing_cause(
        self,
    ) -> None:
        api, store = RegistrationApi(email_verify=True), MemoryStore()
        runtime, manager = MemoryRuntime("manual-one"), MemoryManager(api)
        mailbox = unittest.mock.Mock()
        mailbox.snapshot.return_value = {"old-message"}
        mailbox.wait_code.side_effect = temp.TempMailError(
            "provider invalid response " + SECRET
        )
        manager.mail_factory = lambda name: mailbox
        self.process(manager, store, runtime)
        self.assertEqual(manager.transitions[-1][0], "failed")
        self.assertIsNone(manager.errors[-1].__cause__)
        self.assertNotIn(SECRET, manager.transitions[-1][1])
        self.assertEqual(store.state["stage"], "prepared")
        self.assertEqual(store.state["mailbox"], BOX)
        self.assertEqual(api.register_tokens, [])

    def test_direct_deadline_timeout_waits_even_when_retry_budget_is_exhausted(
        self,
    ) -> None:
        runtime, store, manager = MemoryRuntime(), MemoryStore(), MemoryManager(None)
        before = store.load()
        manager._failed(
            runtime, {**self.item(), "retry_count": 3}, store, self.deadline_error()
        )
        self.assertEqual(manager.transitions[-1][0], "waiting")
        self.assertEqual(runtime.aborts, [])
        self.assertEqual(store.load(), before)

    def test_suppressed_context_is_not_treated_as_an_explicit_timeout_cause(
        self,
    ) -> None:
        timeout = self.deadline_error()
        try:
            raise timeout
        except temp.TempMailError:
            try:
                raise FlowError("invalid state") from None
            except FlowError as error:
                runtime, manager = MemoryRuntime(), MemoryManager(None)
                manager._failed(runtime, self.item(), MemoryStore(), error)
        self.assertEqual(manager.transitions[-1][0], "failed")
        self.assertEqual(runtime.aborts, [])

    def test_generic_mail_and_flow_errors_remain_failed(self) -> None:
        wrapped = FlowError("email timeout")
        wrapped.__cause__ = temp.TempMailError("deadline exhausted")
        cycle = FlowError("invalid state")
        cycle.__cause__ = cycle
        for error in (
            temp.TempMailError("timeout"),
            FlowError("email timeout"),
            wrapped,
            cycle,
        ):
            with self.subTest(error=type(error).__name__):
                runtime, manager = MemoryRuntime(), MemoryManager(None)
                manager._failed(runtime, self.item(), MemoryStore(), error)
                self.assertEqual(manager.transitions[-1][0], "failed")
                self.assertEqual(runtime.aborts, [])


if __name__ == "__main__":
    unittest.main()
