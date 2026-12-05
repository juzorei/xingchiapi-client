from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_dashboard import ACCOUNT_DISABLED_MESSAGE, create_server
from xingchi_http import AccountDisabled, ApiError
from xingchi_repository import Repository


EMAIL = "report@example.invalid"
PASSWORD = "report-private-password"
MAIL_PASSWORD = "mail-private-password"
MAIL_TOKEN = "mail-private-token"
MAIL_EMAIL = "private-mailbox@example.invalid"
PRIMARY_KEY = "sk-primary-private-0123456789"
SAVED_KEY = "unprefixed-full-saved-key-0123456789"
LOGIN_TOKEN = "private-login-session-token"
NESTED_SECRET = "nested-private-credential"
STAMP = "2026-11-27T12:34:56+00:00"
SLOTS = ("stats", "dedicated", "welfare", "lottery", "blind_box", "keys", "key_usage")


def account() -> dict:
    return {
        "site": "https://xingchiapi.com", "email": EMAIL, "password": PASSWORD,
        "api_key": PRIMARY_KEY, "stage": "complete", "balance": 12.5,
        "mailbox": {"email": MAIL_EMAIL, "password": MAIL_PASSWORD, "token": MAIL_TOKEN},
        "auto_lottery": False, "lottery_pending": None,
        "dashboard_checked_at": STAMP,
        "reports": {
            "stats": {"data": {"total_requests": 9, "today_actual_cost": 1.5}},
            "dedicated": {"data": {"enabled": True, "balance": 4.5, "groups": [
                {"group_id": 3, "group_name": "Dedicated", "amount": 2.5}]}},
            "welfare": {"data": {"rebate": {"enabled": True, "spent": 3.5,
                                             "tiers": [{"spend": 3, "rebate": 0.5}]}}},
            "lottery": {"data": {"enabled": True, "available_tickets": 3,
                                  "daily_limit": 0, "draws_today": 1,
                                  "prizes": [{"index": 0, "name": "Credit", "amount": 1}]}},
            "blind_box": {"data": {"enabled": True, "available": 2}},
            "keys": {"data": [{"id": 7, "name": "Saved", "group_id": 3,
                                 "key": SAVED_KEY, "status": "active", "quota_used": 1.25,
                                 "group": {"id": 3, "name": "Group", "rate_multiplier": 1.5}}]},
            "key_usage": {"data": {"stats": {"7": {"today_actual_cost": 1.25,
                                                        "total_actual_cost": 7.5}}}},
        },
    }


class FakeAPI:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.failures: dict[str, Exception] = {}
        self.results = {
            "usage": {"items": [{"id": 17, "model": "model-a", "actual_cost": 0.25,
                                    "api_key": {"id": 7, "name": "Saved"},
                                    "group": {"id": 3, "name": "Group"}}], "total": 1},
            "stats": {"total_requests": 1, "total_actual_cost": 0.25},
            "trend": {"trend": [{"date": "2026-11-26", "requests": 1, "actual_cost": 0.25}]},
            "models": {"models": [{"model": "model-a", "requests": 1, "actual_cost": 0.25}]},
            "groups": {"trend": [], "groups": [{"group_id": 3, "group_name": "Group",
                                                  "requests": 1, "actual_cost": 0.25}]},
        }

    def login(self, email: str, password: str) -> str:
        self.calls.append(("login", email, password))
        if "login" in self.failures:
            raise self.failures["login"]
        return LOGIN_TOKEN

    def _read(self, name: str, token: str, params: dict) -> dict:
        self.calls.append((name, token, deepcopy(params)))
        if name in self.failures:
            raise self.failures[name]
        return deepcopy(self.results[name])

    def usage(self, token: str, **params) -> dict:
        return self._read("usage", token, params)

    def usage_stats(self, token: str, **params) -> dict:
        return self._read("stats", token, params)

    def usage_trend(self, token: str, **params) -> dict:
        return self._read("trend", token, params)

    def usage_models(self, token: str, **params) -> dict:
        return self._read("models", token, params)

    def usage_snapshot(self, token: str, **params) -> dict:
        return self._read("groups", token, params)


class FakeManager:
    def __init__(self, api: FakeAPI) -> None:
        self.api = api
        self.factory_calls = 0
        self.calls: list[tuple] = []

    def api_factory(self) -> FakeAPI:
        self.factory_calls += 1
        return self.api

    def start(self, kind: str, **options) -> str:
        self.calls.append((kind, options))
        return "lottery-job"

    def jobs(self) -> list:
        return []


class ReportingDashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Repository(Path(self.temp.name) / "fixture.sqlite3")
        self.repo.upsert(account())
        self.api = FakeAPI()
        self.manager = FakeManager(self.api)
        self.server = create_server(self.repo, manager=self.manager, port=0)
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.01), daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.csrf = self.get("/api/session")[2]["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, method: str, path: str, body=None, headers=None) -> tuple:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), json.loads(raw)
        finally:
            connection.close()

    def get(self, path: str, headers=None) -> tuple:
        return self.request("GET", path, headers=headers)

    def post(self, path: str, value, headers=None) -> tuple:
        return self.request("POST", path, json.dumps(value), {
            "Origin": self.origin, "X-CSRF-Token": self.csrf,
            "Content-Type": "application/json", **(headers or {})})

    def usage(self, **changes) -> tuple:
        return self.post("/api/accounts/usage", {
            "email": EMAIL, "start_date": "2026-11-01", "end_date": "2026-11-27", **changes})

    def assert_no_secrets(self, value, *extra: str) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        for secret in (PASSWORD, MAIL_PASSWORD, MAIL_TOKEN, MAIL_EMAIL, PRIMARY_KEY,
                       SAVED_KEY, LOGIN_TOKEN, NESTED_SECRET, *extra):
            self.assertNotIn(secret, raw)

    def test_usage_account_disabled_deletes_account(self) -> None:
        self.api.failures["login"] = AccountDisabled()
        status, _, result = self.usage()
        self.assertEqual(status, 410)
        self.assertEqual(result, {"error": ACCOUNT_DISABLED_MESSAGE})
        self.assertIsNone(self.repo.find(EMAIL))
        self.assertNotIn(PASSWORD, json.dumps(result, ensure_ascii=False))

    def test_accounts_add_reporting_summary_and_surface_slot_errors(self) -> None:
        row = self.repo.find(EMAIL)
        row["reports"]["welfare"]["error"] = "Unavailable " + PASSWORD
        row["lottery_pending"] = {}
        self.repo.upsert(row)
        status, headers, result = self.get("/api/accounts?filter=error")
        self.assertEqual(status, 200)
        self.assertEqual(result["total"], 1)
        item = result["items"][0]
        self.assertEqual(item["lottery_tickets"], 3)
        self.assertEqual(item["blind_boxes"], 2)
        self.assertIs(item["auto_lottery"], False)
        self.assertIs(item["lottery_pending"], True)
        self.assertEqual(item["dashboard_checked_at"], STAMP)
        self.assertIn("welfare", item["reports_error"])
        self.assert_no_secrets(result)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.manager.factory_calls, 0)

    def test_usage_identity_keeps_secret_like_email_parts(self) -> None:
        special = "secret=abc@example.invalid"
        row = account()
        row["email"] = special
        row["mailbox"] = {
            "provider": "mailtm", "local": "secret=abc", "domain": "example.invalid",
            "address": special, "password": MAIL_PASSWORD,
        }
        self.repo.upsert(row)
        status, _, result = self.post("/api/accounts/usage", {
            "email": special, "start_date": "2026-11-01", "end_date": "2026-11-27",
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["email"], special)
        self.assertNotIn(MAIL_PASSWORD, json.dumps(result, ensure_ascii=False))

    def test_identity_email_remains_in_detail_and_usage_with_full_mailbox(self) -> None:
        self.repo.update(EMAIL, mailbox={
            "provider": "mailtm", "local": "report", "domain": "example.invalid",
            "address": EMAIL, "password": MAIL_PASSWORD,
        })
        status, _, detail = self.get("/api/accounts/detail?email=" + EMAIL)
        self.assertEqual(status, 200)
        self.assertEqual(detail["account"]["email"], EMAIL)
        self.assertEqual(detail["account"]["id"], EMAIL)
        self.assertNotIn(MAIL_PASSWORD, json.dumps(detail, ensure_ascii=False))
        status, _, usage = self.usage()
        self.assertEqual(status, 200)
        self.assertEqual(usage["email"], EMAIL)
        self.assertNotIn(MAIL_PASSWORD, json.dumps(usage, ensure_ascii=False))

    def test_detail_projects_seven_local_reports_and_unknown_numbers_are_null(self) -> None:
        status, _, result = self.get("/api/accounts/detail?email=" + EMAIL)
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"account", "reports"})
        self.assertEqual(set(result["reports"]), set(SLOTS))
        for slot in result["reports"].values():
            self.assertEqual(set(slot), {"data", "checked_at", "attempted_at", "error"})
        self.assertEqual(result["reports"]["dedicated"]["data"]["balance"], 4.5)
        self.assertIsNone(result["reports"]["stats"]["data"]["today_requests"])
        key = result["reports"]["keys"]["data"][0]
        self.assertEqual(set(key), {"id", "name", "group_id", "status", "key_masked",
                                    "created_at", "expires_at", "last_used_at", "quota",
                                    "quota_used", "group"})
        self.assertIsNone(key["quota"])
        self.assertEqual(key["group"]["rate_multiplier"], 1.5)
        self.assertEqual(result["reports"]["key_usage"]["data"]["stats"]["7"],
                         {"today_actual_cost": 1.25, "total_actual_cost": 7.5})
        self.assert_no_secrets(result)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.manager.factory_calls, 0)

    def test_missing_reports_and_invalid_optional_numbers_never_become_zero(self) -> None:
        self.repo.update(EMAIL, reports={"lottery": {"data": {"available_tickets": True}},
                                        "blind_box": {"data": {"available": -1}}})
        status, _, result = self.get("/api/accounts/detail?email=" + EMAIL)
        self.assertEqual(status, 200)
        self.assertIsNone(result["account"]["lottery_tickets"])
        self.assertIsNone(result["account"]["blind_boxes"])
        self.assertIsNone(result["reports"]["stats"]["data"])
        self.assertIsNone(result["reports"]["lottery"]["data"]["available_tickets"])
        self.assert_no_secrets(result)

    def test_all_allowed_report_strings_are_scrubbed_and_nested_extras_removed(self) -> None:
        row = self.repo.find(EMAIL)
        message = " / ".join((PASSWORD, MAIL_PASSWORD, MAIL_TOKEN, PRIMARY_KEY, SAVED_KEY, NESTED_SECRET))
        row["stage"] = message
        row["balance_checked_at"] = PASSWORD
        row["dashboard_checked_at"] = MAIL_PASSWORD
        row["reports"]["keys"]["data"][0].update(
            name=message, status=message, created_at=message,
            group={"id": 3, "name": message, "password": NESTED_SECRET})
        row["reports"]["lottery"]["data"]["prizes"][0]["name"] = message
        row["reports"]["dedicated"]["data"]["groups"][0]["group_name"] = message
        row["reports"]["stats"].update(checked_at=message, attempted_at=message, error=message)
        row["reports"]["stats"]["data"]["by_platform"] = [
            {"platform": message, "total_requests": 2, "raw": {"token": NESTED_SECRET}}]
        row["reports"]["key_usage"]["data"]["stats"][NESTED_SECRET] = {"password": PASSWORD}
        row["reports"]["stats"]["data"]["raw"] = {"password": NESTED_SECRET}
        self.repo.upsert(row)
        for path in ("/api/accounts", "/api/accounts/detail?email=" + EMAIL):
            status, _, result = self.get(path)
            self.assertEqual(status, 200)
            self.assert_no_secrets(result)
        projected = result["reports"]["stats"]["data"]
        self.assertNotIn("raw", projected)
        self.assertNotIn("raw", projected["by_platform"][0])

    def test_detail_validates_query_and_not_found(self) -> None:
        for suffix in ("", "?email=", "?email=x&email=y", "?email=" + EMAIL + "&extra=1"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.get("/api/accounts/detail" + suffix)[0], 400)
        self.assertEqual(self.get("/api/accounts/detail?email=absent@example.invalid")[0], 404)

    def test_protected_key_reveal_selects_only_saved_account_key(self) -> None:
        status, _, result = self.post("/api/accounts/key", {"email": EMAIL, "key_id": 7})
        self.assertEqual((status, result), (200, {"api_key": SAVED_KEY}))
        self.assertEqual(self.post("/api/accounts/key", {"email": EMAIL})[0], 400)
        other = account()
        other.update(email="other@example.invalid", reports={"keys": {"data": [
            {"id": 99, "key": "sk-other-private-0123456789"}]}})
        self.repo.upsert(other)
        self.assertEqual(self.post("/api/accounts/key", {"email": EMAIL, "key_id": 99})[0], 404)
        for key_id in (True, False, 0, -1, 7.0, "7", None):
            with self.subTest(key_id=key_id):
                self.assertEqual(self.post("/api/accounts/key", {"email": EMAIL, "key_id": key_id})[0], 400)
        self.assertEqual(self.manager.factory_calls, 0)

    def test_preferences_use_atomic_update_without_overwriting_concurrent_reports(self) -> None:
        original_find = self.repo.find
        original_update = self.repo.update
        calls = []

        def find_and_refresh(email):
            stale = original_find(email)
            original_update(email, balance=98.5)
            return stale

        def update(email, **changes):
            calls.append((email, changes))
            return original_update(email, **changes)

        self.repo.find = find_and_refresh
        self.repo.update = update
        status, _, result = self.post("/api/accounts/preferences", {"email": EMAIL, "auto_lottery": True})
        self.assertEqual(status, 200)
        self.assertEqual(calls, [(EMAIL, {"auto_lottery": True})])
        self.assertIs(result["account"]["auto_lottery"], True)
        stored = original_find(EMAIL)
        self.assertEqual(stored["balance"], 98.5)
        self.assertEqual(stored["reports"]["lottery"]["data"]["available_tickets"], 3)
        self.assert_no_secrets(result)

    def test_preferences_forbid_unknown_fields_and_non_boolean(self) -> None:
        for body in ({"email": EMAIL}, {"email": EMAIL, "auto_lottery": 1},
                     {"email": EMAIL, "auto_lottery": "true"},
                     {"email": EMAIL, "auto_lottery": True, "password": "changed"}):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/accounts/preferences", body)[0], 400)
        self.assertEqual(self.post("/api/accounts/preferences", {
            "email": "absent@example.invalid", "auto_lottery": True})[0], 404)
        self.assertIs(self.repo.find(EMAIL)["auto_lottery"], False)

    def test_lottery_job_uses_existing_manager_contract(self) -> None:
        status, _, result = self.post("/api/jobs", {"kind": "lottery", "emails": [EMAIL]})
        self.assertEqual((status, result), (202, {"id": "lottery-job"}))
        self.assertEqual(self.manager.calls, [("lottery", {"emails": [EMAIL]})])

    def test_new_post_routes_require_csrf_origin_and_same_site_host(self) -> None:
        bodies = {
            "/api/accounts/preferences": {"email": EMAIL, "auto_lottery": True},
            "/api/accounts/usage": {"email": EMAIL, "start_date": "2026-11-01", "end_date": "2026-11-27"},
            "/api/accounts/key": {"email": EMAIL, "key_id": 7},
        }
        for path, body in bodies.items():
            for headers in ({"X-CSRF-Token": ""}, {"Origin": "https://other.invalid"},
                            {"Sec-Fetch-Site": "cross-site"}, {"Host": "other.invalid"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.post(path, body, headers)[0], 403)
        self.assertEqual(self.manager.factory_calls, 0)
        self.assertIs(self.repo.find(EMAIL)["auto_lottery"], False)
        self.assertEqual(self.get("/api/accounts/detail?email=" + EMAIL,
                                  {"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_usage_logs_in_once_scopes_every_read_and_keeps_pagination_off_charts(self) -> None:
        status, headers, result = self.usage(
            page=2, page_size=25, api_key_id=7, model="model-a", group_id=3,
            request_type="ws_v2", billing_type=1, billing_mode="token", timezone="UTC")
        self.assertEqual(status, 200)
        self.assertEqual(self.manager.factory_calls, 1)
        self.assertEqual(self.api.calls[0], ("login", EMAIL, PASSWORD))
        self.assertEqual(len([call for call in self.api.calls if call[0] == "login"]), 1)
        common = {"start_date": "2026-11-01", "end_date": "2026-11-27", "api_key_id": 7,
                  "model": "model-a", "group_id": 3, "request_type": "ws_v2", "stream": True,
                  "billing_type": 1, "billing_mode": "token", "timezone": "UTC"}
        expected = {
            "usage": {**common, "page": 2, "page_size": 25},
            "stats": common,
            "trend": {**common, "granularity": "day"},
            "models": {**common, "model_source": "requested"},
            "groups": {**common, "include_trend": False, "include_model_stats": False,
                       "include_group_stats": True},
        }
        self.assertEqual({name: params for name, token, params in self.api.calls[1:]}, expected)
        self.assertTrue(all(call[1] == LOGIN_TOKEN for call in self.api.calls[1:]))
        self.assertEqual(result["usage"]["total"], 1)
        self.assertEqual((result["usage"]["page"], result["usage"]["page_size"]), (2, 25))
        self.assertEqual(result["stats"]["total_requests"], 1)
        self.assertEqual(result["groups"][0]["group_id"], 3)
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["email"], EMAIL)
        self.assertEqual(result["filters"]["api_key_id"], 7)
        self.assertEqual(datetime.fromisoformat(result["checked_at"]).utcoffset(), timezone.utc.utcoffset(None))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assert_no_secrets(result)
        self.assertNotIn("access_token", json.dumps(self.repo.find(EMAIL)))

    def test_usage_request_type_stream_mapping(self) -> None:
        for request_type, stream in (("sync", False), ("stream", True), ("ws_v2", True), ("live", None)):
            self.api.calls.clear()
            status, _, result = self.usage(request_type=request_type)
            self.assertEqual(status, 200)
            for _, _, params in self.api.calls[1:]:
                self.assertEqual(params["request_type"], request_type)
                if stream is None:
                    self.assertNotIn("stream", params)
                else:
                    self.assertIs(params["stream"], stream)
            self.assertEqual(result["filters"]["request_type"], request_type)

    def test_usage_unknown_key_is_rejected_before_login(self) -> None:
        self.assertEqual(self.usage(api_key_id=999)[0], 404)
        for key_id in (True, 0, -1, "7", 7.0, None):
            with self.subTest(key_id=key_id):
                self.assertEqual(self.usage(api_key_id=key_id)[0], 400)
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.manager.factory_calls, 0)

    def test_usage_strict_input_validation(self) -> None:
        invalid = [
            {"start_date": "2026-1-01"}, {"start_date": "2026-02-30"},
            {"start_date": 20261101}, {"start_date": "2026-11-01T00:00:00Z"},
            {"start_date": "2026-11-28"}, {"start_date": "2026-01-01"},
            {"end_date": None}, {"page": 0}, {"page": True}, {"page": 1000001},
            {"page_size": 0}, {"page_size": 101}, {"page_size": False},
            {"model": ""}, {"model": "a\nb"}, {"model": ["a"]}, {"model": "a" * 257},
            {"group_id": False}, {"group_id": 0}, {"group_id": "3"},
            {"request_type": "other"}, {"request_type": True},
            {"billing_type": True}, {"billing_type": 2}, {"billing_type": "1"},
            {"billing_mode": "other"}, {"timezone": "Europe/Moscow"},
            {"stream": True}, {"sort_by": "id"}, {"email": ""},
        ]
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assertEqual(self.usage(**changes)[0], 400)
        self.assertEqual(self.manager.factory_calls, 0)

    def test_usage_accepts_boundary_pagination_and_all_billing_modes(self) -> None:
        for mode in ("token", "per_request", "image", "video"):
            with self.subTest(mode=mode):
                self.assertEqual(self.usage(page=1000000, page_size=100,
                                            billing_type=0, billing_mode=mode)[0], 200)

    def test_usage_partial_failure_keeps_independent_successes(self) -> None:
        self.api.failures["stats"] = ApiError("failed " + PASSWORD + " " + LOGIN_TOKEN)
        self.api.failures["groups"] = RuntimeError("untrusted traceback " + MAIL_PASSWORD)
        before = self.repo.find(EMAIL)
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assertEqual(result["usage"]["total"], 1)
        self.assertEqual(result["trend"][0]["requests"], 1)
        self.assertEqual(result["models"][0]["model"], "model-a")
        self.assertIsNone(result["stats"])
        self.assertEqual(result["groups"], [])
        self.assertEqual(set(result["errors"]), {"stats", "groups"})
        self.assertTrue(all(isinstance(value, str) and value for value in result["errors"].values()))
        self.assert_no_secrets(result)
        self.assertNotIn("untrusted traceback", json.dumps(result))
        self.assertEqual(self.repo.find(EMAIL), before)
        self.assertEqual(len(self.api.calls), 6)

    def test_usage_failure_does_not_hide_successful_stats_charts_or_groups(self) -> None:
        self.api.failures["usage"] = ValueError("internal details " + PASSWORD)
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assertEqual(result["usage"], {"items": [], "total": None, "page": 1, "page_size": 25})
        self.assertEqual(result["stats"]["total_requests"], 1)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(set(result["errors"]), {"usage"})
        self.assertNotIn("internal details", json.dumps(result))

    def test_usage_whitelists_arbitrary_nested_data_and_scrubs_every_user_string(self) -> None:
        message = " ".join((PASSWORD, MAIL_PASSWORD, MAIL_TOKEN, PRIMARY_KEY, SAVED_KEY,
                             LOGIN_TOKEN, NESTED_SECRET))
        self.api.results["usage"]["items"][0].update(
            model=message, created_at=message, user_agent=message,
            api_key={"id": 7, "name": message, "key": SAVED_KEY},
            group={"id": 3, "name": message, "password": NESTED_SECRET},
            debug={"password": NESTED_SECRET}, token=LOGIN_TOKEN)
        self.api.results["stats"]["endpoints"] = [{"endpoint": message, "total_requests": 1,
                                                    "debug": {"token": LOGIN_TOKEN}}]
        self.api.results["trend"]["trend"][0].update(date=message, raw={"key": SAVED_KEY})
        self.api.results["models"]["models"][0].update(model=message, secret=PASSWORD)
        self.api.results["groups"]["groups"][0].update(group_name=message, credentials={"token": MAIL_TOKEN})
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assert_no_secrets(result)
        item = result["usage"]["items"][0]
        self.assertNotIn("debug", item)
        self.assertEqual(set(item["api_key"]), {"id", "name"})
        self.assertEqual(set(item["group"]), {"id", "name"})
        self.assertIsNone(item["duration_ms"])
        self.assertIsNone(result["stats"]["today_requests"])
        self.assertNotIn("debug", result["stats"]["endpoints"][0])
        self.assertNotIn("secret", result["models"][0])
        self.assertNotIn("credentials", result["groups"][0])

    def test_usage_login_error_scrubs_mailbox_credentials_and_never_runs_reports(self) -> None:
        self.api.failures["login"] = ApiError("login " + " ".join(
            (PASSWORD, MAIL_PASSWORD, MAIL_TOKEN, MAIL_EMAIL, SAVED_KEY)))
        status, _, result = self.usage()
        self.assertEqual(status, 409)
        self.assertTrue(result["error"])
        self.assert_no_secrets(result)
        self.assertEqual(self.api.calls, [("login", EMAIL, PASSWORD)])

    def test_malformed_source_secrets_are_scrubbed_from_other_successful_sources(self) -> None:
        secret = "malformed-source-cross-report-credential"
        self.api.results["trend"] = {"trend": "malformed", "credentials": {"password": secret}}
        self.api.results["usage"]["items"][0]["model"] = secret
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assertEqual(set(result["errors"]), {"trend"})
        self.assertEqual(result["usage"]["total"], 1)
        self.assert_no_secrets(result, secret)

    def test_nested_api_key_identity_does_not_reset_private_credentials_in_reports(self) -> None:
        secret = "private-dict-api-key-report-name"
        row = self.repo.find(EMAIL)
        row["reports"]["stats"]["data"].update(
            credentials={"api_key": {"name": secret}},
            by_platform=[{"platform": secret, "total_requests": 1}])
        self.repo.upsert(row)
        status, _, result = self.get("/api/accounts/detail?email=" + EMAIL)
        self.assertEqual(status, 200)
        self.assert_no_secrets(result, secret)

    def test_nested_api_key_identity_does_not_reset_private_credentials_in_usage(self) -> None:
        secret = "private-dict-api-key-usage-name"
        self.api.results["stats"]["credentials"] = {"api_key": {"name": secret}}
        self.api.results["usage"]["items"][0]["model"] = secret
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assert_no_secrets(result, secret)

    def test_scrub_happens_before_truncation_and_removes_embedded_control_characters(self) -> None:
        row = self.repo.find(EMAIL)
        row["reports"]["keys"]["data"][0]["name"] = "a" * 510 + SAVED_KEY
        row["reports"]["keys"]["data"][0]["created_at"] = PASSWORD[:8] + "\x01" + PASSWORD[8:]
        self.repo.upsert(row)
        status, _, result = self.get("/api/accounts/detail?email=" + EMAIL)
        self.assertEqual(status, 200)
        self.assert_no_secrets(result)
        self.assertNotIn(SAVED_KEY[:12], json.dumps(result))

    def test_usage_without_api_factory_is_explicitly_unavailable(self) -> None:
        self.server.manager = object()
        status, _, result = self.usage()
        self.assertEqual(status, 503)
        self.assertTrue(result["error"])
        self.assert_no_secrets(result)
        self.assertEqual(self.get("/api/accounts")[0], 200)

    def test_unexpected_login_exception_is_explicit_but_never_raw(self) -> None:
        self.api.failures["login"] = LookupError("private traceback " + PASSWORD)
        status, _, result = self.usage()
        self.assertIn(status, (500, 503))
        self.assertTrue(result["error"])
        self.assertNotIn("private traceback", json.dumps(result))
        self.assert_no_secrets(result)

    def test_malformed_usage_sources_report_errors_instead_of_silent_empty_success(self) -> None:
        self.api.results.update(usage={"items": "bad"}, stats=[], trend={"trend": {}},
                                models=None, groups={"groups": "bad"})
        status, _, result = self.usage()
        self.assertEqual(status, 200)
        self.assertEqual(set(result["errors"]), {"usage", "stats", "trend", "models", "groups"})
        self.assertIsNone(result["usage"]["total"])
        self.assertIsNone(result["stats"])
        self.assertEqual(result["trend"], [])


if __name__ == "__main__":
    unittest.main()
