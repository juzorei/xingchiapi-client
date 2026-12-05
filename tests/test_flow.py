from __future__ import annotations

import copy
import sys
import unittest
from typing import Any
from unittest.mock import patch

sys.path.insert(0, "E:/projects/test/xingchiapi-client")

from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError


EMAIL = "account@example.invalid"
PASSWORD = "fixed-test-password"
ACCESS_TOKEN = "access-token-fixture"
API_KEY = "sk-0123456789abcdefghijklmnop"
GROUP = {"id": 17, "name": "GPT公益"}


class MemoryStore:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {}
        self.history: list[dict[str, Any]] = []

    def load(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def append(self, full_state: dict[str, Any]) -> None:
        snapshot = copy.deepcopy(full_state)
        self.history.append(snapshot)
        self.state = snapshot


class FakeApi:
    def __init__(self) -> None:
        self.settings: dict[str, Any] = {
            "registration_enabled": True,
            "email_verify_enabled": False,
            "invitation_code_enabled": False,
            "turnstile_enabled": False,
        }
        self.call_names: list[str] = []
        self.register_calls: list[tuple[str, str, str | None]] = []
        self.login_calls: list[tuple[str, str, str | None]] = []
        self.checkin_posts = 0
        self.create_key_calls: list[tuple[str, int, float | None]] = []
        self.create_key_fail_on: int | None = None
        self.create_key_uncertain_on: int | None = None
        self.claimed_today = False
        self.signup_error: ApiError | None = None
        self.checkin_error: ApiError | None = None
        self.create_key_error: ApiError | None = None
        self.models_error: ApiError | None = None
        self.commit_checkin_before_error = False
        self.commit_key_before_error = True
        self.groups_result = [dict(GROUP)]
        self.keys_result: list[dict[str, Any]] = []
        self.created_key_result = {
            "id": 81,
            "name": "zcode-primary",
            "group_id": 17,
            "key": API_KEY,
            "status": "active",
        }
        self.models_result = ["gpt-fixture"]

    def public_settings(self) -> dict[str, Any]:
        self.call_names.append("public_settings")
        return dict(self.settings)

    def check_email(self, email: str, captcha_token: str | None = None, **kwargs: Any) -> None:
        self.call_names.append("check_email")

    def register(self, email: str, password: str, captcha_token: str | None = None,
                 verify_code: str | None = None) -> str:
        self.call_names.append("register")
        self.register_calls.append((email, password, captcha_token))
        if self.signup_error is not None:
            error, self.signup_error = self.signup_error, None
            raise error
        return ACCESS_TOKEN

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        self.call_names.append("login")
        self.login_calls.append((email, password, captcha_token))
        return ACCESS_TOKEN

    def checkin_status(self, token: str) -> dict[str, Any]:
        self.call_names.append("checkin_status")
        return {"claimed_today": self.claimed_today, "date": "2026-11-26"}

    def checkin(self, token: str) -> dict[str, Any]:
        self.call_names.append("checkin")
        self.checkin_posts += 1
        if self.checkin_error is not None:
            error, self.checkin_error = self.checkin_error, None
            if self.commit_checkin_before_error:
                self.claimed_today = True
            raise error
        self.claimed_today = True
        return {"success": True}

    def me(self, token: str) -> dict[str, Any]:
        self.call_names.append("me")
        return {"balance": 600}

    def groups(self, token: str) -> list[dict[str, Any]]:
        self.call_names.append("groups")
        return copy.deepcopy(self.groups_result)

    def keys(self, token: str) -> list[dict[str, Any]]:
        self.call_names.append("keys")
        return copy.deepcopy(self.keys_result)

    def create_key(self, token: str, name: str, group_id: int,
                   quota: float | None = None) -> dict[str, Any]:
        self.call_names.append("create_key")
        self.create_key_calls.append((name, group_id, quota))
        created = copy.deepcopy(self.created_key_result)
        created["name"] = name
        created["group_id"] = group_id
        created["id"] = 80 + len(self.create_key_calls)
        if group_id != 17:
            created["key"] = "sk-" + f"{group_id:02d}" + "b" * 26
        if (
            self.create_key_fail_on is not None
            and len(self.create_key_calls) == self.create_key_fail_on
        ):
            self.create_key_fail_on = None
            raise ApiError("rate limited", status=429, uncertain=False)
        if (
            self.create_key_uncertain_on is not None
            and len(self.create_key_calls) == self.create_key_uncertain_on
        ):
            self.create_key_uncertain_on = None
            self.keys_result.append(copy.deepcopy(created))
            raise ApiError("тайм-аут создания ключа", uncertain=True)
        if self.create_key_error is not None:
            error, self.create_key_error = self.create_key_error, None
            if self.commit_key_before_error:
                self.keys_result.append(copy.deepcopy(created))
            raise error
        self.keys_result.append(copy.deepcopy(created))
        return created

    def models(self, api_key: str) -> list[str]:
        self.call_names.append("models")
        if self.models_error is not None:
            error, self.models_error = self.models_error, None
            raise error
        return list(self.models_result)


class ProvisionerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.store = MemoryStore()
        self.flow = Provisioner(self.api, self.store)

    def run_new(self, **kwargs: Any) -> dict[str, Any]:
        return self.flow.run(email=EMAIL, password=PASSWORD, **kwargs)

    def test_happy_path_persists_each_transition_and_returns_completed_state(self) -> None:
        result = self.run_new()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(result["site"], "https://xingchiapi.com")
        self.assertEqual(result["email"], EMAIL)
        self.assertEqual(result["password"], PASSWORD)
        self.assertEqual(result["api_key"], API_KEY)
        self.assertEqual(result["api_key_name"], "zcode-primary")
        self.assertEqual(result["api_group"], "GPT公益")
        self.assertEqual(result["api_base_url"], "https://api.xingchiapi.com/v1")
        self.assertEqual(result["check_in"]["claimed_today"], True)
        self.assertEqual(result["models"], ["gpt-fixture"])
        self.assertEqual(
            [snapshot["stage"] for snapshot in self.store.history],
            ["prepared", "registering", "registered", "checking_in", "checked_in",
             "checked_in", "creating_key", "key_created", "complete"],
        )
        self.assertNotIn("access_token", result)
        self.assertNotIn("captcha_token", result)
        self.assertEqual(self.api.register_calls, [(EMAIL, PASSWORD, None)])

    def test_creates_one_key_per_group_and_returns_primary(self) -> None:
        self.api.groups_result = [dict(GROUP), {"id": 18, "name": "Astra-专属余额"}]

        result = self.run_new()

        self.assertEqual(
            [(name, group_id) for name, group_id, _ in self.api.create_key_calls],
            [("zcode-primary", 17), ("zcode-primary-astra", 18)],
        )
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(result["api_key"], API_KEY)
        self.assertEqual(result["api_key_name"], "zcode-primary")
        self.assertEqual(result["api_group"], "GPT公益")
        self.assertEqual(
            [(item["name"], item["group_id"]) for item in result["api_keys"]],
            [("zcode-primary", 17), ("zcode-primary-astra", 18)],
        )

    def test_definite_failure_of_second_group_resumes_only_missing_one(self) -> None:
        self.api.groups_result = [dict(GROUP), {"id": 18, "name": "Astra-专属余额"}]
        self.api.create_key_fail_on = 2

        with self.assertRaises(ApiError):
            self.run_new()

        self.assertEqual(self.store.state["stage"], "checked_in")
        self.assertEqual(
            [item["group_id"] for item in self.store.state["api_keys"]], [17]
        )

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(
            [(name, group_id) for name, group_id, _ in self.api.create_key_calls],
            [("zcode-primary", 17), ("zcode-primary-astra", 18),
             ("zcode-primary-astra", 18)],
        )

    def test_uncertain_second_group_reuses_server_key_without_repeat(self) -> None:
        self.api.groups_result = [dict(GROUP), {"id": 18, "name": "Astra-专属余额"}]
        self.api.create_key_uncertain_on = 2

        with self.assertRaises(ApiError):
            self.run_new()

        self.assertEqual(self.store.state["stage"], "creating_key")
        self.assertEqual(
            [item["group_id"] for item in self.store.state["api_keys"]], [17]
        )

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.create_key_calls), 2)
        self.assertEqual(
            [item["group_id"] for item in result["api_keys"]], [17, 18]
        )

    def test_definite_failure_after_complete_clears_pending_and_allows_retry(self) -> None:
        self.run_new()
        self.api.groups_result = [dict(GROUP), {"id": 18, "name": "Astra"}]
        self.api.create_key_fail_on = 2

        with self.assertRaises(ApiError):
            Provisioner(self.api, self.store).run()

        self.assertEqual(self.store.state["stage"], "complete")
        self.assertIsNone(self.store.state["api_key_pending_group_id"])
        self.assertIsNone(self.store.state["api_key_pending_name"])

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(
            [item["group_id"] for item in result["api_keys"]], [17, 18]
        )

    def test_legacy_api_group_is_not_reassigned_to_new_primary_group(self) -> None:
        self.run_new()
        state = self.store.state
        legacy_key = state["api_key"]
        state.pop("api_keys")
        state.pop("api_key_pending_group_id", None)
        state.pop("api_key_pending_name", None)
        self.store.state = state

        self.api.groups_result = [
            dict(GROUP), {"id": 18, "name": "Other"},
        ]
        result = Provisioner(self.api, self.store).run(group_name="Other")

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(
            [(name, group_id) for name, group_id, _ in self.api.create_key_calls],
            [("zcode-primary", 17), ("zcode-primary", 18)],
        )
        by_group = {item["group_id"]: item for item in result["api_keys"]}
        self.assertEqual(by_group[17]["key"], legacy_key)
        self.assertEqual(by_group[17]["group"], "GPT公益")
        self.assertNotEqual(by_group[18]["key"], legacy_key)
        self.assertEqual(result["api_group"], "Other")

    def test_legacy_key_picks_up_server_id_and_quota(self) -> None:
        self.run_new()
        state = self.store.state
        state.pop("api_keys")
        state.pop("api_key_pending_group_id", None)
        state.pop("api_key_pending_name", None)
        self.store.state = state
        self.api.keys_result[0]["quota"] = 12.5

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(len(result["api_keys"]), 1)
        self.assertEqual(result["api_keys"][0]["id"], self.api.keys_result[0]["id"])
        self.assertEqual(result["api_keys"][0]["quota"], 12.5)

    def test_pending_for_removed_group_is_recovered_from_server_key(self) -> None:
        self.api.groups_result = [dict(GROUP), {"id": 18, "name": "Astra"}]
        self.run_new()
        state = self.store.state
        state["stage"] = "creating_key"
        state["api_keys"] = [item for item in state["api_keys"] if item["group_id"] == 17]
        state["api_key_pending_group_id"] = 18
        state["api_key_pending_name"] = "zcode-primary-astra"
        self.store.state = state
        self.api.groups_result = [dict(GROUP)]
        creates_before = len(self.api.create_key_calls)

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.create_key_calls), creates_before)
        self.assertIsNone(result["api_key_pending_group_id"])
        self.assertEqual(
            [item["group_id"] for item in result["api_keys"]], [17, 18]
        )

    def test_group_slug_collisions_get_unique_names(self) -> None:
        self.api.groups_result = [
            dict(GROUP),
            {"id": 18, "name": "Astra"},
            {"id": 19, "name": "ASTRA"},
            {"id": 20, "name": "Astra 20"},
        ]

        result = self.run_new()

        names = [name for name, _, _ in self.api.create_key_calls]
        self.assertEqual(len(names), 4)
        self.assertEqual(len(set(names)), 4)
        self.assertIn("zcode-primary-astra", names)
        self.assertIn("zcode-primary-astra-19", names)
        self.assertIn("zcode-primary-astra-20", names)
        self.assertEqual(len(result["api_keys"]), 4)

    def test_restart_logs_in_without_repeating_registration_checkin_or_key_creation(self) -> None:
        self.run_new()
        previous_registers = len(self.api.register_calls)
        previous_posts = self.api.checkin_posts
        previous_creates = len(self.api.create_key_calls)

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.register_calls), previous_registers)
        self.assertEqual(len(self.api.login_calls), 1)
        self.assertEqual(self.api.checkin_posts, previous_posts)
        self.assertEqual(len(self.api.create_key_calls), previous_creates)

    def test_signup_timeout_restarts_with_login_only(self) -> None:
        self.api.signup_error = ApiError("тайм-аут регистрации", uncertain=True)
        with self.assertRaises(ApiError):
            self.run_new()
        self.assertEqual(self.store.state["stage"], "registering")

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.register_calls), 1)
        self.assertEqual(len(self.api.login_calls), 1)

    def test_definite_signup_error_returns_to_prepared_for_a_later_run(self) -> None:
        self.api.signup_error = ApiError(
            "registration rejected", status=400, uncertain=False
        )

        with self.assertRaises(ApiError):
            self.run_new()

        self.assertEqual(self.store.state["stage"], "prepared")
        self.assertEqual(len(self.api.register_calls), 1)
        self.assertEqual(self.api.login_calls, [])

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.register_calls), 2)
        self.assertEqual(self.api.login_calls, [])

    def test_definite_key_rejection_allows_one_attempt_on_a_later_run(self) -> None:
        self.api.create_key_error = ApiError(
            "rate limited", status=429, uncertain=False
        )
        self.api.commit_key_before_error = False

        with self.assertRaises(ApiError):
            self.run_new()

        self.assertEqual(self.store.state["stage"], "checked_in")
        self.assertEqual(len(self.api.create_key_calls), 1)
        self.assertEqual(self.api.keys_result, [])

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.create_key_calls), 2)
        self.assertEqual(self.api.checkin_posts, 1)

    def test_invalid_key_name_does_not_enter_creating_stage_and_can_be_fixed(self) -> None:
        with self.assertRaises(FlowError):
            self.run_new(key_name=" ")

        self.assertEqual(self.store.state["stage"], "checked_in")
        self.assertEqual(self.api.create_key_calls, [])

        result = Provisioner(self.api, self.store).run(key_name="zcode-primary")

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(self.api.create_key_calls, [("zcode-primary", 17, None)])

    def test_checkin_timeout_restarts_by_reading_server_status(self) -> None:
        self.api.checkin_error = ApiError("тайм-аут отметки", uncertain=True)
        self.api.commit_checkin_before_error = True
        with self.assertRaises(ApiError):
            self.run_new()
        self.assertEqual(self.store.state["stage"], "checking_in")
        self.assertEqual(self.api.checkin_posts, 1)

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(self.api.checkin_posts, 1)
        self.assertTrue(result["check_in"]["claimed_today"])

    def test_uncertain_checkin_with_stale_status_does_not_post_again(self) -> None:
        self.api.checkin_error = ApiError("тайм-аут отметки", uncertain=True)
        self.api.commit_checkin_before_error = True
        with self.assertRaises(ApiError):
            self.run_new()
        self.api.claimed_today = False
        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()
        self.assertEqual(self.api.checkin_posts, 1)
        self.assertTrue(self.store.state.get("checkin_pending"))

        self.api.claimed_today = True
        result = Provisioner(self.api, self.store).run()
        self.assertEqual(result["stage"], "complete")
        self.assertFalse(result["checkin_pending"])
        self.assertEqual(self.api.checkin_posts, 1)

    def test_checkin_after_complete_keeps_pending_when_status_is_stale(self) -> None:
        self.run_new()
        self.api.claimed_today = False
        self.api.checkin_error = ApiError("тайм-аут новой отметки", uncertain=True)
        self.api.commit_checkin_before_error = True
        with self.assertRaises(ApiError):
            Provisioner(self.api, self.store).run()
        self.assertEqual(self.store.state["stage"], "complete")
        self.api.claimed_today = False
        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()
        self.assertEqual(self.api.checkin_posts, 2)
        self.assertEqual(len(self.api.create_key_calls), 1)

    def test_definite_checkin_rejection_allows_a_later_attempt(self) -> None:
        self.api.checkin_error = ApiError("отказ отметки", status=429, uncertain=False)
        with self.assertRaises(ApiError):
            self.run_new()
        self.assertIs(self.store.state.get("checkin_pending"), False)
        self.assertEqual(self.api.checkin_posts, 1)

        result = Provisioner(self.api, self.store).run()
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(self.api.checkin_posts, 2)
        self.assertFalse(result["checkin_pending"])

    def test_failed_status_read_after_checkin_does_not_allow_another_post(self) -> None:
        with patch.object(self.api, "checkin_status", side_effect=[
            {"claimed_today": False}, ApiError("ошибка чтения статуса"),
        ]):
            with self.assertRaises(ApiError):
                self.run_new()
        self.api.claimed_today = False
        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()
        self.assertEqual(self.api.checkin_posts, 1)

    def test_legacy_checking_in_without_pending_marker_does_not_repeat_post(self) -> None:
        self.api.checkin_error = ApiError("тайм-аут отметки", uncertain=True)
        with self.assertRaises(ApiError):
            self.run_new()
        self.store.state.pop("checkin_pending", None)

        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()
        self.assertEqual(self.api.checkin_posts, 1)

    def test_create_key_timeout_reuses_server_key_on_restart(self) -> None:
        self.api.create_key_error = ApiError("тайм-аут создания ключа", uncertain=True)
        with self.assertRaises(ApiError):
            self.run_new()
        self.assertEqual(self.store.state["stage"], "creating_key")

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["api_key"], API_KEY)
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(len(self.api.create_key_calls), 1)

    def test_unknown_key_creation_without_server_match_fails_closed(self) -> None:
        self.api.commit_key_before_error = False
        self.api.create_key_error = ApiError("тайм-аут создания ключа", uncertain=True)
        with self.assertRaises(ApiError):
            self.run_new()

        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()

        self.assertEqual(len(self.api.create_key_calls), 1)
        self.assertEqual(self.store.state["stage"], "creating_key")

    def test_model_error_keeps_created_key_for_restart(self) -> None:
        self.api.models_error = ApiError("тайм-аут моделей")
        with self.assertRaises(ApiError):
            self.run_new()
        self.assertEqual(self.store.state["stage"], "key_created")
        self.assertEqual(self.store.state["api_key"], API_KEY)

        result = Provisioner(self.api, self.store).run()

        self.assertEqual(result["stage"], "complete")
        self.assertEqual(result["api_key"], API_KEY)
        self.assertEqual(len(self.api.create_key_calls), 1)

    def test_required_captcha_stops_in_prepared_before_signup(self) -> None:
        self.api.settings["turnstile_enabled"] = True

        with self.assertRaises(FlowError):
            self.run_new()
        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run(email=EMAIL, password=PASSWORD)

        self.assertEqual(self.store.state["stage"], "prepared")
        self.assertEqual(self.api.register_calls, [])
        self.assertNotIn("captcha_token", self.store.state)
        self.assertEqual(self.api.call_names, ["public_settings", "public_settings"])

    def test_generated_password_is_persisted_and_used_for_registration(self) -> None:
        result = self.flow.run(email=EMAIL)

        self.assertIsInstance(result["password"], str)
        self.assertGreaterEqual(len(result["password"]), 24)
        self.assertEqual(self.api.register_calls[0][1], result["password"])

    def test_existing_password_is_preserved_and_email_switch_is_rejected(self) -> None:
        self.run_new()

        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run(
                email="other@example.invalid", password="replacement-password"
            )
        result = Provisioner(self.api, self.store).run(
            email=EMAIL, password="replacement-password"
        )

        self.assertEqual(result["password"], PASSWORD)
        self.assertEqual(self.api.login_calls[-1][:2], (EMAIL, PASSWORD))

    def test_captcha_is_forwarded_but_never_persisted(self) -> None:
        captcha = "captcha-fixture-secret"
        self.api.settings["turnstile_enabled"] = True

        self.run_new(captcha_token=captcha)

        self.assertEqual(self.api.register_calls[0][2], captcha)
        for snapshot in self.store.history:
            self.assertNotIn("captcha_token", snapshot)
            self.assertNotIn(captcha, snapshot.values())

    def test_registration_modes_that_need_unavailable_steps_stop_prepared(self) -> None:
        settings = (
            {"registration_enabled": False},
            {"email_verify_enabled": True},
            {"invitation_code_enabled": True},
        )
        for config in settings:
            with self.subTest(config=config):
                api = FakeApi()
                api.settings.update(config)
                store = MemoryStore()
                with self.assertRaises(FlowError):
                    Provisioner(api, store).run(email=EMAIL, password=PASSWORD)
                self.assertEqual(store.state["stage"], "prepared")
                self.assertEqual(api.register_calls, [])

    def test_existing_masked_key_fails_without_creating_a_duplicate(self) -> None:
        self.api.keys_result = [
            {
                "id": 81,
                "name": "zcode-primary",
                "group_id": 17,
                "key": "sk-…",
                "status": "active",
            }
        ]

        with self.assertRaises(FlowError):
            self.run_new()

        self.assertEqual(self.api.create_key_calls, [])
        self.assertEqual(self.store.state["stage"], "checked_in")

    def test_inactive_matching_key_is_not_replaced(self) -> None:
        self.run_new()
        creates_before_restart = len(self.api.create_key_calls)
        self.api.keys_result[0]["status"] = "disabled"

        with self.assertRaises(FlowError):
            Provisioner(self.api, self.store).run()

        self.assertEqual(self.store.state["api_key"], API_KEY)
        self.assertEqual(len(self.api.create_key_calls), creates_before_restart)


if __name__ == "__main__":
    unittest.main()
