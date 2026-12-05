"""Ошибки чтения баланса: настоящий refresh с API и store в памяти."""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from xingchi_http import ApiError
from xingchi_jobs import JobManager

OLD_CHECKED_AT = "2026-11-26T12:00:00+00:00"
NOW = "2026-11-27T12:34:56+00:00"
RAW_SECRETS = (
    "synthetic-password",
    "synthetic-access-token",
    "sk-synthetic-key-for-refresh-test",
)
STATUS = {"enabled": True, "claimed_today": True, "total_count": 2, "total_amount": 600}


class MemoryStore:
    """Фиксировать независимые снимки без файлов и SQLite."""

    def __init__(self) -> None:
        self.snapshots: list[dict[str, Any]] = []

    def append(self, state: dict[str, Any]) -> None:
        self.snapshots.append(copy.deepcopy(state))


class RefreshApi:
    """Выдать synthetic статус и отдельный результат чтения профиля."""

    def __init__(self, *, profile: Any = None, error: ApiError | None = None) -> None:
        self.profile = profile
        self.error = error

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        if (email, password, captcha_token) != (
            "synthetic@example.invalid", RAW_SECRETS[0], None,
        ):
            raise AssertionError("Некорректные аргументы synthetic login.")
        return RAW_SECRETS[1]

    def checkin_status(self, token: str) -> dict[str, Any]:
        if token != RAW_SECRETS[1]:
            raise AssertionError("Некорректный synthetic токен.")
        return copy.deepcopy(STATUS)

    def me(self, token: str) -> Any:
        if token != RAW_SECRETS[1]:
            raise AssertionError("Некорректный synthetic токен.")
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.profile)


class RefreshBalanceErrorsTests(unittest.TestCase):
    def setUp(self) -> None:
        guard = patch("socket.socket.connect", side_effect=AssertionError("Сеть запрещена."))
        guard.start()
        self.addCleanup(guard.stop)
        clock = patch("xingchi_jobs.utc_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def state() -> dict[str, Any]:
        return {
            "site": "https://xingchiapi.com",
            "email": "synthetic@example.invalid",
            "password": RAW_SECRETS[0],
            "stage": "complete",
            "api_key": RAW_SECRETS[2],
            "balance": 600,
            "balance_checked_at": OLD_CHECKED_AT,
            "balance_error": None,
            "check_in": {"enabled": True, "claimed_today": False},
            "check_in_checked_at": OLD_CHECKED_AT,
            "check_in_date": "2026-11-26",
        }

    def test_me_api_error_preserves_balance_and_propagates_same_error_safely(self) -> None:
        cases = (
            (503, "UPSTREAM_ERROR", True, None, "API отклонил запрос (HTTP 503)."),
            (403, "FORBIDDEN", False, None, "API отклонил запрос (HTTP 403)."),
            (429, "RATE_LIMIT_EXCEEDED", False, "37",
             "Достигнут лимит API или почтового провайдера; выполнение приостановлено."),
            (400, "CAPTCHA_REQUIRED", False, None, "Требуется свежий одноразовый токен CAPTCHA."),
            (None, None, True, None, "Запрос API завершился ошибкой; сохранённый этап сохранён."),
        )
        for status, code, uncertain, retry_after, expected_message in cases:
            with self.subTest(status=status, code=code):
                state = self.state()
                store = MemoryStore()
                error = ApiError(" | ".join(RAW_SECRETS), status=status, code=code,
                                 uncertain=uncertain, retry_after=retry_after)
                with self.assertRaises(ApiError) as caught:
                    JobManager._refresh(RefreshApi(error=error), store, state, None)
                self.assertIs(caught.exception, error)
                self.assertEqual((error.status, error.code, error.uncertain, error.retry_after),
                                 (status, code, uncertain, retry_after))
                self.assertTrue(store.snapshots)
                persisted = store.snapshots[-1]
                self.assertEqual(persisted["balance"], 600)
                self.assertEqual(persisted["balance_checked_at"], OLD_CHECKED_AT)
                self.assertEqual(persisted["balance_error"], expected_message)
                self.assertEqual(state["balance_error"], expected_message)
                self.assertEqual(persisted["check_in"], {
                    "enabled": True, "claimed_today": True, "total_count": 2, "total_amount": 600,
                })
                self.assertEqual(persisted["check_in_checked_at"], NOW)
                self.assertEqual(persisted["check_in_date"], "2026-11-27")
                self.assertEqual(persisted["stage"], "complete")
                for secret in RAW_SECRETS:
                    self.assertNotIn(secret, persisted["balance_error"])

    def test_me_api_error_without_previous_balance_keeps_it_unknown(self) -> None:
        for explicit_null in (False, True):
            with self.subTest(explicit_null=explicit_null):
                state = self.state()
                if explicit_null:
                    state.update(balance=None, balance_checked_at=None)
                else:
                    state.pop("balance")
                    state.pop("balance_checked_at")
                store = MemoryStore()
                error = ApiError(" | ".join(RAW_SECRETS), status=503)
                with self.assertRaises(ApiError) as caught:
                    JobManager._refresh(RefreshApi(error=error), store, state, None)
                self.assertIs(caught.exception, error)
                persisted = store.snapshots[-1]
                self.assertEqual(persisted["balance_error"], "API отклонил запрос (HTTP 503).")
                if explicit_null:
                    self.assertIsNone(persisted["balance"])
                    self.assertIsNone(persisted["balance_checked_at"])
                else:
                    self.assertNotIn("balance", persisted)
                    self.assertNotIn("balance_checked_at", persisted)
                self.assertTrue(persisted["check_in"]["claimed_today"])
                self.assertEqual(persisted["check_in_checked_at"], NOW)

    def test_successful_profile_preserves_existing_refresh_contract(self) -> None:
        for balance in (12.5, 0, -1):
            with self.subTest(balance=balance):
                state = self.state()
                state["balance_error"] = "Предыдущая ошибка обновления."
                store = MemoryStore()
                result = JobManager._refresh(RefreshApi(profile={"balance": balance}), store, state, None)
                self.assertIs(result, state)
                self.assertEqual(store.snapshots[-1]["balance"], balance)
                self.assertEqual(store.snapshots[-1]["balance_checked_at"], NOW)
                self.assertIsNone(store.snapshots[-1]["balance_error"])
                self.assertTrue(store.snapshots[-1]["check_in"]["claimed_today"])

    def test_invalid_profile_preserves_last_successful_balance_and_timestamp(self) -> None:
        cases = (
            ("bool", {"balance": True}),
            ("string", {"balance": "600"}),
            ("infinity", {"balance": float("inf")}),
            ("nan", {"balance": float("nan")}),
            ("overflow", {"balance": 10 ** 10000}),
            ("null_balance", {"balance": None}),
            ("missing_balance", {}),
            ("null_profile", None),
        )
        for name, profile in cases:
            with self.subTest(name=name):
                state = self.state()
                store = MemoryStore()
                result = JobManager._refresh(RefreshApi(profile=profile), store, state, None)
                self.assertIs(result, state)
                persisted = store.snapshots[-1]
                self.assertEqual(persisted["balance"], 600)
                self.assertEqual(persisted["balance_checked_at"], OLD_CHECKED_AT)
                self.assertEqual(persisted["balance_error"],
                                 "API не вернул конечное числовое значение balance.")
                self.assertTrue(persisted["check_in"]["claimed_today"])


if __name__ == "__main__":
    unittest.main()
