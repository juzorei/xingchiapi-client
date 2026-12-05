"""Ранний balance checkpoint: настоящий Provisioner и зависимости в памяти."""
from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_flow import ACCESS_TOKEN, EMAIL, PASSWORD, FakeApi, MemoryStore
from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError
from xingchi_repository import RepositoryError
from xingchi_temp import TempMailError, TempMailTimeout

OLD_TIME = "2000-01-01T00:00:00+00:00"
SECRET = "synthetic-private-profile-response"


class BalanceApi(FakeApi):
    """Дополнить базовый fake управляемым профилем и сбоем следующего GET."""

    def __init__(self, store: MemoryStore) -> None:
        super().__init__()
        self.store: MemoryStore = store
        self.profile: Any = {"balance": 600}
        self.profile_error: Exception | None = None
        self.groups_error: ApiError | None = None
        self.keys_error: ApiError | None = None
        self.before_groups: dict[str, Any] | None = None

    def me(self, token: str) -> dict[str, Any]:
        self.call_names.append("me")
        if token != ACCESS_TOKEN:
            raise AssertionError("Профиль запрошен с другим synthetic токеном.")
        if self.profile_error is not None:
            raise self.profile_error
        return copy.deepcopy(self.profile)

    def groups(self, token: str) -> list[dict[str, Any]]:
        self.before_groups = self.store.load()
        if self.groups_error is not None:
            self.call_names.append("groups")
            raise self.groups_error
        return super().groups(token)

    def keys(self, token: str) -> list[dict[str, Any]]:
        if self.keys_error is not None:
            self.call_names.append("keys")
            raise self.keys_error
        return super().keys(token)


class InitialBalanceCheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        guard = patch("socket.socket.connect", side_effect=AssertionError("Сеть запрещена."))
        guard.start()
        self.addCleanup(guard.stop)
        started_at = datetime.now(timezone.utc)
        self.started_at = started_at.replace(microsecond=started_at.microsecond // 1000 * 1000)
        self.store = MemoryStore()
        self.api = BalanceApi(self.store)
        self.flow = Provisioner(self.api, self.store)

    def run_new(self) -> dict[str, Any]:
        return self.flow.run(email=EMAIL, password=PASSWORD)

    def seed_previous_balance(self) -> None:
        self.store.state = {
            "site": Provisioner.SITE, "email": EMAIL, "password": PASSWORD,
            "stage": "registered", "check_in": {}, "balance": 600,
            "balance_checked_at": OLD_TIME, "balance_error": "Предыдущая ошибка.",
        }

    def assert_fresh_timestamp(self, snapshot: dict[str, Any]) -> None:
        value = snapshot.get("balance_checked_at")
        self.assertIsInstance(value, str)
        checked_at = datetime.fromisoformat(value)
        self.assertEqual(checked_at.utcoffset(), timedelta(0))
        self.assertGreaterEqual(checked_at, self.started_at)
        self.assertLessEqual(checked_at, datetime.now(timezone.utc))

    def test_initial_balance_is_durable_before_groups_and_uses_profile_value(self) -> None:
        for balance in (600, 912.375, 0):
            with self.subTest(balance=balance):
                store = MemoryStore()
                api = BalanceApi(store)
                api.profile = {"balance": balance}
                result = Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertIsNotNone(api.before_groups)
                snapshot = api.before_groups or {}
                self.assertEqual(snapshot.get("balance"), balance)
                self.assertIsNone(snapshot.get("balance_error"))
                self.assert_fresh_timestamp(snapshot)
                self.assertTrue(snapshot["check_in"]["claimed_today"])
                self.assertEqual(snapshot["stage"], "checked_in")
                self.assertLess(api.call_names.index("checkin"), api.call_names.index("me"))
                self.assertLess(api.call_names.index("me"), api.call_names.index("groups"))
                self.assertEqual(result["stage"], "complete")
                self.assertEqual(result["balance"], balance)
                self.assertEqual(api.checkin_posts, 1)

    def test_initial_snapshot_survives_groups_keys_create_and_models_errors(self) -> None:
        for field in ("groups_error", "keys_error", "create_key_error", "models_error"):
            with self.subTest(field=field):
                store = MemoryStore()
                api = BalanceApi(store)
                error = ApiError("synthetic downstream error", status=503, uncertain=True)
                setattr(api, field, error)
                with self.assertRaises(ApiError) as caught:
                    Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertIs(caught.exception, error)
                self.assertEqual(store.state.get("balance"), 600)
                self.assertIsNone(store.state.get("balance_error"))
                self.assert_fresh_timestamp(store.state)
                self.assertTrue(store.state["check_in"]["claimed_today"])
                self.assertEqual(api.checkin_posts, 1)

    def test_recoverable_profile_errors_preserve_previous_value_and_allow_key_flow(self) -> None:
        for status in (None, 500, 502, 503):
            with self.subTest(status=status):
                self.seed_previous_balance()
                self.api.profile_error = ApiError(SECRET, status=status, uncertain=True)
                result = self.flow.run()
                self.assertEqual(result["stage"], "complete")
                self.assertEqual(self.store.state.get("balance"), 600)
                self.assertEqual(self.store.state.get("balance_checked_at"), OLD_TIME)
                message = self.store.state.get("balance_error")
                self.assertIsInstance(message, str)
                self.assertTrue(message.strip())
                self.assertNotEqual(message, "Предыдущая ошибка.")
                self.assertNotIn(SECRET, message)
                self.assertNotIn(PASSWORD, message)
                self.assertTrue(self.store.state["check_in"]["claimed_today"])
                self.assertIsNotNone(self.api.before_groups)
                self.assertEqual(self.api.before_groups.get("balance_error"), message)

    def test_recoverable_error_does_not_invent_balance_or_timestamp(self) -> None:
        self.api.profile_error = ApiError(SECRET, status=503)
        result = self.run_new()
        self.assertEqual(result["stage"], "complete")
        self.assertNotIn("balance", self.store.state)
        self.assertNotIn("balance_checked_at", self.store.state)
        self.assertIsInstance(self.store.state.get("balance_error"), str)
        self.assertNotIn(SECRET, self.store.state["balance_error"])

    def test_invalid_profile_values_preserve_previous_snapshot_without_blocking(self) -> None:
        cases = (
            ("bool", {"balance": True}), ("negative", {"balance": -1}),
            ("string", {"balance": "600"}), ("nan", {"balance": float("nan")}),
            ("infinity", {"balance": float("inf")}), ("overflow", {"balance": 10 ** 10000}),
            ("null", {"balance": None}), ("missing", {}), ("wrong_object", []),
        )
        for name, profile in cases:
            with self.subTest(name=name):
                self.seed_previous_balance()
                self.api.profile = profile
                result = self.flow.run()
                self.assertEqual(result["stage"], "complete")
                self.assertEqual(self.store.state.get("balance"), 600)
                self.assertEqual(self.store.state.get("balance_checked_at"), OLD_TIME)
                self.assertIsInstance(self.store.state.get("balance_error"), str)
                self.assertNotEqual(self.store.state["balance_error"], "Предыдущая ошибка.")

    def test_critical_profile_api_errors_propagate_unchanged_before_groups(self) -> None:
        cases = (
            (403, None, SECRET), (429, None, SECRET),
            (400, "CAPTCHA_REQUIRED", SECRET),
            (400, "TURNSTILE_VERIFICATION_FAILED", SECRET),
            (None, "JOB_STOPPED", SECRET),
            (None, "RATE_LIMIT_EXCEEDED", SECRET),
            (400, "EMAIL_DOMAIN_REGISTRATION_LIMIT", SECRET),
            (400, None, "synthetic captcha challenge"),
            (400, None, "synthetic turnstile challenge"),
            (400, None, "Требуется капча synthetic"),
        )
        for status, code, message in cases:
            with self.subTest(status=status, code=code, message=message):
                store = MemoryStore()
                api = BalanceApi(store)
                error = ApiError(message, status=status, code=code, retry_after="37")
                api.profile_error = error
                with self.assertRaises(ApiError) as caught:
                    Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertIs(caught.exception, error)
                self.assertEqual(error.retry_after, "37")
                self.assertNotIn("groups", api.call_names)
                self.assertNotIn("models", api.call_names)
                self.assertTrue(store.state["check_in"]["claimed_today"])

    def test_profile_storage_error_is_not_suppressed(self) -> None:
        error = RepositoryError("synthetic storage error")
        self.api.profile_error = error
        with self.assertRaises(RepositoryError) as caught:
            self.run_new()
        self.assertIs(caught.exception, error)
        self.assertNotIn("groups", self.api.call_names)

    def test_checkpoint_storage_error_is_not_suppressed(self) -> None:
        error = RepositoryError("synthetic checkpoint error")

        class FailingStore(MemoryStore):
            def append(self, full_state: dict[str, Any]) -> None:
                if "balance_checked_at" in full_state:
                    raise error
                super().append(full_state)

        store = FailingStore()
        api = BalanceApi(store)
        with self.assertRaises(RepositoryError) as caught:
            Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
        self.assertIs(caught.exception, error)
        self.assertNotIn("groups", api.call_names)
        self.assertTrue(store.state["check_in"]["claimed_today"])

    def test_expired_remaining_time_preserves_typed_timeout_before_mail_wait(self) -> None:
        state = {
            "stage": "prepared", "mailbox": {"address": EMAIL, "provider": "synthetic"},
            "email_verification": {"requested_at": 100.0, "baseline": []},
        }
        mailbox = Mock(spec=["wait_code"])
        with (
            patch("xingchi_flow.time.time", side_effect=[101.0, 106.0]),
            self.assertRaises(FlowError) as caught,
        ):
            self.flow._verify_code(state, {"email_verify_enabled": True}, None, mailbox, 5.0)
        self.assertIsInstance(caught.exception.__cause__, TempMailTimeout)
        self.assertNotIn(SECRET, str(caught.exception))
        mailbox.wait_code.assert_not_called()

    def test_mail_timeout_preserves_only_typed_cause_without_exposing_text(self) -> None:
        for error_type in (TempMailTimeout, TempMailError):
            with self.subTest(error_type=error_type.__name__):
                store = MemoryStore()
                api = BalanceApi(store)
                api.settings["email_verify_enabled"] = True
                mailbox = Mock(spec=["new_mailbox", "snapshot", "wait_code"])
                mailbox.new_mailbox.return_value = {"address": EMAIL, "provider": "synthetic"}
                mailbox.snapshot.return_value = set()
                error = error_type(SECRET)
                mailbox.wait_code.side_effect = error
                with self.assertRaises(FlowError) as caught:
                    Provisioner(api, store).run(mailbox=mailbox, password=PASSWORD)
                if error_type is TempMailTimeout:
                    self.assertIs(caught.exception.__cause__, error)
                    self.assertNotIn(SECRET, str(caught.exception))
                else:
                    self.assertIsNone(caught.exception.__cause__)
                    self.assertTrue(caught.exception.__suppress_context__)
                self.assertEqual(api.register_calls, [])

    def test_failed_checkin_does_not_query_profile(self) -> None:
        error = ApiError("synthetic check-in error", status=503)
        self.api.checkin_error = error
        with self.assertRaises(ApiError) as caught:
            self.run_new()
        self.assertIs(caught.exception, error)
        self.assertNotIn("me", self.api.call_names)

    def test_already_claimed_account_gets_fresh_balance_without_another_checkin(self) -> None:
        self.seed_previous_balance()
        self.api.claimed_today = True
        self.api.profile = {"balance": 912.375}
        result = self.flow.run()
        self.assertEqual(result["balance"], 912.375)
        self.assertIsNone(result["balance_error"])
        self.assert_fresh_timestamp(result)
        self.assertEqual(self.api.checkin_posts, 0)
        self.assertEqual(self.api.call_names.count("me"), 1)


if __name__ == "__main__":
    unittest.main()
