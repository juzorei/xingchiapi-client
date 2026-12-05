from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_checkin import CheckinRunner, FlowError
from xingchi_http import ApiError


EMAIL = "saved-account@example.invalid"
PASSWORD = "synthetic-password"
LOGIN_TOKEN = "synthetic-login-token"
CAPTCHA_TOKEN = "synthetic-turnstile-token"


def saved_state(stage: str = "complete") -> dict[str, Any]:
    return {
        "site": "https://xingchiapi.com",
        "email": EMAIL,
        "password": PASSWORD,
        "stage": stage,
        "api_key": "sk-" + "x" * 40,
        "api_key_name": "existing-key",
        "api_group": "GPT公益",
        "api_base_url": "https://api.xingchiapi.com/v1",
        "check_in": {"enabled": True, "claimed_today": True},
        "checkin_pending": False,
    }


class MemoryStore:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = copy.deepcopy(state)
        self.history: list[dict[str, Any]] = []

    def load(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def append(self, full_state: dict[str, Any]) -> None:
        snapshot = copy.deepcopy(full_state)
        self.history.append(snapshot)
        self.state = snapshot


class FakeApi:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.calls: list[str] = []
        self.login_calls: list[tuple[str, str, str | None]] = []
        self.claimed_today = True
        self.status_results: list[dict[str, Any]] = []
        self.checkin_error: ApiError | None = None
        self.commit_checkin_before_error = False
        self.checkin_posts = 0

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        self.calls.append("login")
        self.login_calls.append((email, password, captcha_token))
        return LOGIN_TOKEN

    def checkin_status(self, token: str) -> dict[str, Any]:
        self.calls.append("checkin_status")
        if self.status_results:
            return copy.deepcopy(self.status_results.pop(0))
        return {"enabled": True, "claimed_today": self.claimed_today}

    def checkin(self, token: str) -> dict[str, Any]:
        self.calls.append("checkin")
        self.checkin_posts += 1
        if self.store.state.get("checkin_pending") is not True:
            raise AssertionError("pending не сохранён до POST")
        if self.checkin_error is not None:
            error, self.checkin_error = self.checkin_error, None
            if self.commit_checkin_before_error:
                self.claimed_today = True
            raise error
        self.claimed_today = True
        return {"amount": 300.0, "status": {"enabled": True, "claimed_today": True}}


class CheckinRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(saved_state())
        self.api = FakeApi(self.store)
        self.runner = CheckinRunner(self.api, self.store)
        self.now = datetime(2026, 11, 27, 12, 30, tzinfo=timezone.utc)
        clock = patch('xingchi_checkin.datetime', create=True)
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)

    def test_already_claimed_uses_server_status_without_post_or_journal_write(self) -> None:
        before = copy.deepcopy(self.store.state)

        result = self.runner.run()

        self.assertEqual(self.api.calls, ["login", "checkin_status"])
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(result["check_in"]["claimed_today"], True)
        self.assertEqual(self.store.history, [])
        self.assertEqual(self.store.state, before)

    def test_unclaimed_day_saves_pending_posts_once_and_confirms_from_server(self) -> None:
        self.api.claimed_today = False

        result = self.runner.run(captcha_token=CAPTCHA_TOKEN)

        self.assertEqual(self.api.calls, ["login", "checkin_status", "checkin", "checkin_status"])
        self.assertEqual(self.api.login_calls, [(EMAIL, PASSWORD, CAPTCHA_TOKEN)])
        self.assertEqual(self.api.checkin_posts, 1)
        self.assertEqual(self.store.history[0]["checkin_pending"], True)
        self.assertEqual(self.store.history[0]["stage"], "complete")
        self.assertEqual(self.store.state["checkin_pending"], False)
        self.assertEqual(self.store.state["stage"], "complete")
        self.assertEqual(result["checkin_amount"], 300.0)
        self.assertNotIn("access_token", self.store.state)
        self.assertNotIn("captcha_token", self.store.state)

    def test_uncertain_post_with_stale_unclaimed_status_never_repeats(self) -> None:
        self.api.claimed_today = False
        self.api.checkin_error = ApiError("неопределённый результат", uncertain=True)
        self.api.commit_checkin_before_error = False

        with self.assertRaises(ApiError):
            self.runner.run()
        self.assertTrue(self.store.state["checkin_pending"])

        with self.assertRaises(FlowError):
            CheckinRunner(self.api, self.store).run()

        self.assertEqual(self.api.checkin_posts, 1)
        self.assertTrue(self.store.state["checkin_pending"])

    def test_definite_rejection_clears_pending_and_allows_a_later_attempt(self) -> None:
        self.api.claimed_today = False
        self.api.checkin_error = ApiError("отказ сервера", status=429, uncertain=False)

        with self.assertRaises(ApiError):
            self.runner.run()

        self.assertFalse(self.store.state["checkin_pending"])
        self.assertEqual(self.api.checkin_posts, 1)

        result = CheckinRunner(self.api, self.store).run()

        self.assertEqual(self.api.checkin_posts, 2)
        self.assertTrue(self.store.state["check_in"]["claimed_today"])
        self.assertFalse(self.store.state["checkin_pending"])
        self.assertEqual(result["stage"], "complete")

    def test_pre_registration_stages_are_rejected_before_network(self) -> None:
        for stage in ("prepared", "registering"):
            with self.subTest(stage=stage):
                store = MemoryStore(saved_state(stage))
                api = FakeApi(store)

                with self.assertRaises(FlowError):
                    CheckinRunner(api, store).run()

                self.assertEqual(api.calls, [])

    def test_access_and_captcha_tokens_are_not_persisted_or_returned(self) -> None:
        self.api.claimed_today = False

        result = self.runner.run(captcha_token=CAPTCHA_TOKEN)

        serialized = repr((result, self.store.history, self.store.state))
        self.assertNotIn(LOGIN_TOKEN, serialized)
        self.assertNotIn(CAPTCHA_TOKEN, serialized)

    def test_incomplete_saved_account_is_rejected_before_login(self) -> None:
        self.store.state.pop("password")

        with self.assertRaises(FlowError):
            self.runner.run()

        self.assertEqual(self.api.calls, [])

    def test_saved_status_has_utc_checked_at_and_check_in_date(self) -> None:
        self.api.claimed_today = False
        result = self.runner.run()
        for snapshot in self.store.history:
            self.assertEqual(snapshot.get('check_in_checked_at'), '2026-11-27T12:30:00+00:00')
            self.assertEqual(snapshot.get('check_in_date'), '2026-11-27')
        self.assertEqual(result['check_in_date'], '2026-11-27')
        self.assertEqual(self.store.history[0].get('checkin_pending_date'), '2026-11-27')
        self.assertNotIn('checkin_pending_date', self.store.state)

    def test_previous_day_pending_allows_exactly_one_checkin_today(self) -> None:
        self.store.state.update(checkin_pending=True, checkin_pending_date='2026-11-26')
        self.api.claimed_today = False
        result = self.runner.run()
        self.assertEqual(self.api.checkin_posts, 1)
        self.assertFalse(result['checkin_pending'])
        self.assertEqual(self.store.history[0].get('checkin_pending_date'), '2026-11-27')
        self.assertEqual(result.get('check_in_date'), '2026-11-27')
        self.assertEqual(result['stage'], 'complete')

    def test_same_day_pending_refreshes_status_and_waits_without_second_post(self) -> None:
        self.store.state.update(
            checkin_pending=True, checkin_pending_date='2026-11-27',
            check_in_checked_at='2026-11-27T11:00:00+00:00',
        )
        self.api.claimed_today = False
        with self.assertRaises(FlowError) as caught:
            self.runner.run()
        self.assertEqual(self.api.calls, ['login', 'checkin_status'])
        self.assertEqual(self.api.checkin_posts, 0)
        self.assertIn('ожидан', str(caught.exception).lower())
        self.assertTrue(self.store.state['checkin_pending'])
        self.assertFalse(self.store.state['check_in']['claimed_today'])
        self.assertEqual(self.store.state.get('check_in_checked_at'), '2026-11-27T12:30:00+00:00')
        self.assertEqual(self.store.state.get('checkin_pending_date'), '2026-11-27')

    def test_unknown_malformed_or_future_pending_date_stays_fail_closed(self) -> None:
        for pending_date in (None, '', 'yesterday', '2026-11-28', '20261126', 20261126):
            with self.subTest(pending_date=pending_date):
                self.store.state.update(checkin_pending=True, checkin_pending_date=pending_date)
                self.api.claimed_today = False
                with self.assertRaises(FlowError):
                    self.runner.run()
                self.assertEqual(self.api.checkin_posts, 0)

    def test_invalid_pending_flag_cannot_be_cleared_by_an_old_date(self) -> None:
        for pending in (None, 1, 'true', [], {}):
            with self.subTest(pending=pending):
                self.store.state.update(checkin_pending=pending, checkin_pending_date='2026-11-26')
                self.api.claimed_today = False
                with self.assertRaises(FlowError):
                    self.runner.run()
                self.assertEqual(self.api.checkin_posts, 0)

    def test_confirmed_pending_clears_attempt_date_and_records_current_status(self) -> None:
        self.store.state.update(checkin_pending=True, checkin_pending_date='2026-11-26')
        result = self.runner.run()
        self.assertTrue(result['check_in']['claimed_today'])
        self.assertFalse(result['checkin_pending'])
        self.assertNotIn('checkin_pending_date', result)
        self.assertEqual(result.get('check_in_date'), '2026-11-27')
        self.assertEqual(self.api.checkin_posts, 0)

    def test_already_claimed_previous_day_snapshot_is_refreshed(self) -> None:
        self.store.state.update(
            check_in_date='2026-11-26', check_in_checked_at='2026-11-26T12:30:00+00:00',
        )
        result = self.runner.run()
        self.assertEqual(result.get('check_in_date'), '2026-11-27')
        self.assertEqual(result.get('check_in_checked_at'), '2026-11-27T12:30:00+00:00')
        self.assertEqual(self.api.checkin_posts, 0)

    def test_uncertain_attempt_records_today_and_reopens_only_after_utc_day_rollover(self) -> None:
        self.api.claimed_today = False
        self.api.checkin_error = ApiError('неопределённый результат', uncertain=True)
        with self.assertRaises(ApiError):
            self.runner.run()
        self.assertEqual(self.store.state.get('checkin_pending_date'), '2026-11-27')
        with self.assertRaises(FlowError):
            self.runner.run()
        self.assertEqual(self.api.checkin_posts, 1)
        with patch('xingchi_checkin.datetime', create=True) as clock:
            clock.now.return_value = datetime(2026, 11, 28, 0, 0, 1, tzinfo=timezone.utc)
            result = self.runner.run()
        self.assertEqual(self.api.checkin_posts, 2)
        self.assertFalse(result['checkin_pending'])
        self.assertEqual(result.get('check_in_date'), '2026-11-28')

    def test_definite_rejection_removes_pending_date_and_preserves_retry_after(self) -> None:
        self.api.claimed_today = False
        self.api.checkin_error = ApiError('Лимит запросов.', status=429, retry_after='90')
        with self.assertRaises(ApiError) as caught:
            self.runner.run()
        self.assertFalse(self.store.state['checkin_pending'])
        self.assertNotIn('checkin_pending_date', self.store.state)
        self.assertEqual(caught.exception.retry_after, '90')
        self.assertEqual(self.store.state.get('check_in_date'), '2026-11-27')


if __name__ == "__main__":
    unittest.main()
