from __future__ import annotations

from contextlib import nullcontext
import http.client
import json
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_browser_errors import BrowserControlError
from xingchi_dashboard import (
    ACCOUNT_DISABLED_MESSAGE, _created_key_row, create_server, public_account, public_reports,
)
from xingchi_http import AccountDisabled, ApiError


def mailbox(local: str, password: str) -> dict:
    return {
        "provider": "mailtm", "local": local, "domain": "example.invalid",
        "address": local + "@example.invalid", "password": password,
    }


class FakeRepository:
    def __init__(self):
        self.rows = [{"site": "https://xingchiapi.com", "email": "a@example.invalid",
                      "password": "private-password", "api_key": "sk-private-key-01234567890",
                      "mailbox": mailbox("a", "mail-password"), "stage": "complete",
                      "balance": 12.5, "check_in": {"claimed_today": True},
                      "reports": {"keys": {"data": [{
                          "id": 5, "key": "sk-saved-private-0123456789", "status": "active",
                      }]}}}]

    def accounts(self):
        return list(self.rows)

    def find(self, email):
        return next((row for row in self.rows if row["email"] == email), None)

    def delete(self, email):
        before = len(self.rows)
        self.rows = [row for row in self.rows if row["email"] != email]
        return len(self.rows) != before


class FakeKeyAPI:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.available_groups = [{"id": 17, "name": "GPT公益"}]
        self.existing: list[dict] = []
        self.created: list[dict] = []
        self.fail_on_create: int | None = None
        self.create_error: Exception | None = None
        self.login_errors: dict[str, Exception] = {}

    def login(self, email, password):
        self.calls.append(("login", email, password))
        if email in self.login_errors:
            raise self.login_errors[email]
        return "private-login-token"

    def groups(self, token):
        self.calls.append(("groups", token))
        return [dict(group) for group in self.available_groups]

    def keys(self, token):
        self.calls.append(("keys", token))
        return [dict(row) for row in self.existing]

    def create_key(self, token, name, group_id, quota=None):
        self.calls.append(("create_key", token, name, group_id, quota))
        if self.fail_on_create == len(self.created) + 1 and self.create_error is not None:
            raise self.create_error
        row = {"id": len(self.created) + 1, "name": name, "group_id": group_id,
               "key": "sk-" + "k" * 40, "status": "active"}
        if quota is not None:
            row["quota"] = quota
        self.created.append(row)
        return row


class BulkKeyAPI:
    def __init__(self, keys_by_email=None, login_errors=None):
        self.calls = []
        self.keys_by_email = keys_by_email or {}
        self.login_errors = login_errors or {}
        self.create_errors = {}
        self.next_id = 1

    def login(self, email, password):
        self.calls.append(("login", email))
        if email in self.login_errors:
            raise self.login_errors[email]
        return "token:" + email

    def keys(self, token):
        self.calls.append(("keys", token))
        email = token.removeprefix("token:")
        return [dict(row) for row in self.keys_by_email.get(email, [])]

    def create_key(self, token, name, group_id, quota=None):
        self.calls.append(("create_key", token, name, group_id, quota))
        email = token.removeprefix("token:")
        if email in self.create_errors:
            raise self.create_errors[email]
        row = {
            "id": self.next_id, "name": name, "group_id": group_id,
            "key": "sk-bulk-" + str(self.next_id).zfill(4), "status": "active",
        }
        self.next_id += 1
        if quota is not None:
            row["quota"] = quota
        self.keys_by_email.setdefault(email, []).append(row)
        return row


class FakeManager:
    def __init__(self):
        self.calls = []
        self.api = FakeKeyAPI()

    def api_scope(self, *, execution_mode=None, runtime=None, account_id=None):
        return nullcontext(self.api)

    def jobs(self):
        return []

    def start(self, kind, **options):
        self.calls.append((kind, options))
        return "job123"

    def status(self, job_id):
        return {"id": job_id, "status": "completed", "items": []}

    def stop(self, job_id):
        self.calls.append(("stop", job_id))

    def resume(self, job_id, **options):
        self.calls.append(("resume", job_id, options))
        return job_id


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepository()
        self.manager = FakeManager()
        self.server = create_server(self.repo, manager=self.manager, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def token(self):
        status, _, raw = self.request("GET", "/api/session")
        self.assertEqual(status, 200)
        return json.loads(raw)["token"]

    def post(self, path, value, token=None, origin=None):
        return self.request("POST", path, json.dumps(value), {
            "Content-Type": "application/json", "X-CSRF-Token": token or self.token(),
            "Origin": origin or self.origin})

    def test_accounts_never_expose_credentials(self):
        status, headers, raw = self.request("GET", "/api/accounts")
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["email"], "a@example.invalid")
        self.assertEqual(result["items"][0]["balance"], 12.5)
        for secret in ("private-password", "sk-private-key-01234567890", "mail-password", "mailtm"):
            self.assertNotIn(secret, raw.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_public_account_keeps_identity_email_and_redacts_mailbox_credentials(self):
        rows = [
            {"email": "first@example.invalid", "mailbox": mailbox("first", "first-mail-secret"),
             "balance_error": "first-mail-secret"},
            {"email": "second@example.invalid", "mailbox": mailbox("second", "second-mail-secret"),
             "balance_error": "second-mail-secret"},
        ]
        first, second = (public_account(row) for row in rows)
        self.assertEqual(first["email"], "first@example.invalid")
        self.assertEqual(second["email"], "second@example.invalid")
        self.assertNotEqual(first["email"], second["email"])
        self.assertEqual(first["balance_error"], "[скрыто]")
        self.assertEqual(second["balance_error"], "[скрыто]")
        for account, secret in ((first, "first-mail-secret"), (second, "second-mail-secret")):
            self.assertNotIn(secret, json.dumps(account, ensure_ascii=False))

    def test_identity_sanitizer_allows_secret_like_email_parts(self):
        for email in (
            "secret=abc@example.invalid",
            "sk-abcdefgh@example.invalid",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig@example.invalid",
        ):
            with self.subTest(email=email):
                account = public_account({
                    "email": email,
                    "mailbox": {"password": "private-password"},
                    "balance_error": "private-password",
                })
                self.assertEqual(account["email"], email)
                self.assertEqual(account["id"], email)
                self.assertEqual(account["balance_error"], "[скрыто]")


        self.repo.rows = [
            {"email": "first@example.invalid", "mailbox": mailbox("first", "first-mail-secret"),
             "stage": "complete"},
            {"email": "second@example.invalid", "mailbox": mailbox("second", "second-mail-secret"),
             "stage": "complete"},
        ]
        status, _, raw = self.request("GET", "/api/accounts")
        self.assertEqual(status, 200)
        result = json.loads(raw)
        emails = [item["email"] for item in result["items"]]
        self.assertEqual(emails, ["first@example.invalid", "second@example.invalid"])
        self.assertEqual(len(set(emails)), len(emails))
        for secret in ("first-mail-secret", "second-mail-secret", "mailtm"):
            self.assertNotIn(secret, raw.decode())

    def test_search_pagination_and_bad_page(self):
        status, _, raw = self.request("GET", "/api/accounts?q=missing&page=1&page_size=25")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["items"], [])
        self.assertEqual(self.request("GET", "/api/accounts?page=0")[0], 400)
        self.assertEqual(self.request("GET", "/api/accounts?page_size=100000")[0], 400)

    def test_cross_origin_and_missing_csrf_cannot_start_jobs(self):
        self.assertEqual(self.post("/api/jobs", {"kind": "register"}, origin="https://other.invalid")[0], 403)
        self.assertEqual(self.post("/api/jobs", {"kind": "register"}, token="wrong")[0], 403)
        self.assertEqual(self.manager.calls, [])

    def test_host_and_cross_site_fetch_are_rejected(self):
        self.assertEqual(self.request("GET", "/api/session", headers={"Host": "other.invalid"})[0], 403)
        self.assertEqual(self.request("GET", "/api/session", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_key_requires_explicit_protected_post(self):
        self.assertEqual(self.request("GET", "/api/accounts/key")[0], 404)
        self.assertEqual(self.post("/api/accounts/key", {"email": "a@example.invalid"})[0], 400)
        status, _, raw = self.post(
            "/api/accounts/key", {"email": "a@example.invalid", "key_id": 5})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["api_key"], "sk-saved-private-0123456789")

    def test_key_groups_use_scoped_login_and_hide_tokens(self):
        self.assertEqual(
            self.request("GET", "/api/accounts/key-groups?email=a@example.invalid")[0], 404)
        status, headers, raw = self.post(
            "/api/accounts/key-groups", {"email": "a@example.invalid"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"groups": [{"id": 17, "name": "GPT公益"}]})
        self.assertEqual([call[0] for call in self.manager.api.calls], ["login", "groups"])
        self.assertNotIn("private-login-token", raw.decode())
        self.assertNotIn("private-password", raw.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertEqual(
            self.post("/api/accounts/key-groups", {"email": "a@example.invalid"}, token="wrong")[0],
            403,
        )

    def test_create_keys_creates_sequential_full_keys_and_omits_missing_quota(self):
        status, headers, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 2, "group_id": 17,
            "quota": 0, "name_prefix": "custom",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["email"], "a@example.invalid")
        self.assertIsNone(result["error"])
        self.assertIs(result["uncertain"], False)
        self.assertEqual([key["name"] for key in result["created"]], ["custom-1", "custom-2"])
        self.assertTrue(all(key["key"].startswith("sk-") for key in result["created"]))
        self.assertEqual([key["quota"] for key in result["created"]], [0, 0])
        self.assertEqual(
            [call for call in self.manager.api.calls if call[0] == "create_key"],
            [("create_key", "private-login-token", "custom-1", 17, 0),
             ("create_key", "private-login-token", "custom-2", 17, 0)],
        )
        self.assertNotIn("private-login-token", raw.decode())
        self.assertNotIn("private-password", raw.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")

        self.manager.api.calls.clear()
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 1, "group_id": 17,
        })
        self.assertEqual(status, 200)
        self.assertEqual(
            [call for call in self.manager.api.calls if call[0] == "create_key"],
            [("create_key", "private-login-token", "zcode-1", 17, None)],
        )
        self.assertNotIn("quota", json.loads(raw)["created"][0])

    def test_created_key_dto_includes_only_finite_nonnegative_quota(self):
        base = {"id": 1, "name": "zcode-1", "group_id": 17, "key": "sk-test"}
        self.assertEqual(
            _created_key_row({**base, "quota": 12.5}, "zcode-1", 17),
            {**base, "quota": 12.5},
        )
        self.assertEqual(_created_key_row({**base, "quota": 0}, "zcode-1", 17)["quota"], 0)
        for quota in (None, -1, True, "12", 1_000_000_001, float("inf"), float("nan")):
            with self.subTest(quota=quota):
                self.assertNotIn(
                    "quota", _created_key_row({**base, "quota": quota}, "zcode-1", 17))

    def test_create_keys_rejects_name_collisions_without_creating(self):
        self.manager.api.existing = [{
            "id": 3, "name": "zcode-2", "group_id": 17,
            "key": "sk-existing", "status": "active",
        }]
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 3, "group_id": 17, "name_prefix": "zcode",
        })
        self.assertEqual(status, 409)
        self.assertIn("zcode-2", json.loads(raw)["error"])
        self.assertEqual(
            [call for call in self.manager.api.calls if call[0] == "create_key"], [])

    def test_create_keys_stops_on_uncertain_error_with_partial_result(self):
        self.manager.api.fail_on_create = 2
        self.manager.api.create_error = ApiError("connection lost", uncertain=True)
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 3, "group_id": 17,
            "quota": 1.5, "name_prefix": "zcode",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(len(result["created"]), 1)
        self.assertTrue(result["uncertain"])
        self.assertIn("connection lost", result["error"])
        creates = [call for call in self.manager.api.calls if call[0] == "create_key"]
        self.assertEqual(len(creates), 2)
        self.assertEqual(creates[1][4], 1.5)
        self.assertNotIn("private-login-token", raw.decode())

    def test_create_keys_validates_count_group_quota_and_prefix(self):
        cases = [
            {"count": 0, "group_id": 17},
            {"count": 21, "group_id": 17},
            {"count": True, "group_id": 17},
            {"count": 1, "group_id": 0},
            {"count": 1, "group_id": 999},
            {"count": 1, "group_id": 17, "quota": -1},
            {"count": 1, "group_id": 17, "quota": True},
            {"count": 1, "group_id": 17, "quota": "1"},
            {"count": 1, "group_id": 17, "name_prefix": ""},
            {"count": 1, "group_id": 17, "name_prefix": " bad"},
            {"count": 1, "group_id": 17, "name_prefix": "x" * 62},
            {"count": 1, "group_id": 17, "name_prefix": "x" * 65},
            {"count": 1, "group_id": 17, "name_prefix": "bad prefix"},
            {"count": 1, "group_id": 17, "name_prefix": "bad/prefix"},
            {"count": 1, "group_id": 17, "name_prefix": "bad\u0000prefix"},
            {"count": 1, "group_id": 17, "name_prefix": "bad\u200bprefix"},
            {"count": 1, "group_id": 17, "name_prefix": "bad\nprefix"},
            {"count": 1, "group_id": 17, "quota": 1_000_000_001},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                status, _, raw = self.post("/api/accounts/keys/create", {
                    "email": "a@example.invalid", **changes,
                })
                self.assertEqual(status, 400)
                self.assertNotIn("private-login-token", raw.decode())
        self.assertEqual(
            [call for call in self.manager.api.calls if call[0] == "create_key"], [])

    def test_create_keys_requires_csrf_and_same_origin(self):
        body = {"email": "a@example.invalid", "count": 1, "group_id": 17}
        self.assertEqual(self.post("/api/accounts/keys/create", body, token="wrong")[0], 403)
        self.assertEqual(
            self.post("/api/accounts/keys/create", body, origin="https://other.invalid")[0], 403)
        self.assertEqual(
            [call for call in self.manager.api.calls if call[0] == "create_key"], [])
        self.assertEqual(self.post("/api/accounts/keys/create", {**body, "extra": 1})[0], 400)

    def test_create_keys_accepts_max_quota_and_prefix_boundary(self):
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 1, "group_id": 17,
            "quota": 1_000_000_000, "name_prefix": "x" * 61,
        })
        self.assertEqual(status, 200)
        line = json.loads(raw)["created"][0]
        self.assertEqual(line["quota"], 1_000_000_000)
        self.assertEqual(line["name"], "x" * 61 + "-1")

    def test_key_creation_is_serialized_by_email(self):
        body = {"email": "a@example.invalid", "count": 1, "group_id": 17}
        self.assertTrue(self.server.acquire_key_slots(["a@example.invalid"]))
        try:
            self.manager.api.calls.clear()
            self.assertEqual(self.post("/api/accounts/keys/create", body)[0], 409)
            self.assertEqual(self.post("/api/accounts/keys/ensure", {
                "emails": ["a@example.invalid"], "group_id": 17,
            })[0], 409)
            self.assertEqual(self.manager.api.calls, [])
        finally:
            self.server.release_key_slots(["a@example.invalid"])
        self.assertEqual(self.post("/api/accounts/keys/create", body)[0], 200)

    def test_create_keys_returns_partial_on_browser_control_error(self):
        self.manager.api.fail_on_create = 2
        self.manager.api.create_error = BrowserControlError("browser down")
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 3, "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(len(result["created"]), 1)
        self.assertTrue(result["uncertain"])
        self.assertIn("browser down", result["error"])
        self.assertTrue(result["created"][0]["key"].startswith("sk-"))

    def test_create_key_partial_error_redacts_token_and_created_key(self):
        secret = "sk-" + "k" * 40
        self.manager.api.fail_on_create = 2
        self.manager.api.create_error = ApiError(
            "boom private-login-token " + secret, uncertain=True)
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 3, "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(len(result["created"]), 1)
        self.assertNotIn("private-login-token", result["error"])
        self.assertNotIn(secret, result["error"])
        self.assertIn("[скрыто]", result["error"])

    def test_bulk_ensure_continues_after_browser_control_error(self):
        api = BulkKeyAPI({"a@example.invalid": [{
            "id": 1, "name": "one", "group_id": 17, "key": "sk-a-one", "status": "active",
        }]})
        api.create_errors["b@example.invalid"] = BrowserControlError("browser down")
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "b@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid", "b@example.invalid"], "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 2, "created": 0, "reused": 1, "failed": 1})
        self.assertEqual(len(result["jsonl"].splitlines()), 1)
        self.assertIn("browser down", result["errors"][0]["error"])

    def test_api_fetch_site_and_csrf_boundaries(self):
        for site in ("same-origin", "none"):
            self.assertEqual(self.request(
                "GET", "/api/session", headers={"Sec-Fetch-Site": site})[0], 200)
        self.assertEqual(self.request(
            "GET", "/api/session", headers={"Sec-Fetch-Site": "same-site"})[0], 403)
        body = {"email": "a@example.invalid", "count": 1, "group_id": 17}
        self.assertEqual(self.post("/api/accounts/keys/create", body, token="é")[0], 403)
        self.assertEqual(self.post("/api/accounts/keys/create", body, token="x" * 1000)[0], 403)

    def test_created_full_key_is_not_returned_by_account_projections(self):
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 1, "group_id": 17,
        })
        self.assertEqual(status, 200)
        full_key = json.loads(raw)["created"][0]["key"]
        for path in ("/api/accounts", "/api/accounts/detail?email=a@example.invalid"):
            status, _, detail = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertNotIn(full_key, detail.decode())

    def test_account_disabled_removes_account_on_key_groups(self):
        self.manager.api.login_errors["a@example.invalid"] = AccountDisabled()
        status, _, raw = self.post(
            "/api/accounts/key-groups", {"email": "a@example.invalid"})
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(raw), {"error": ACCOUNT_DISABLED_MESSAGE})
        self.assertIsNone(self.repo.find("a@example.invalid"))
        for secret in ("private-password", "sk-secret-token", "private-login-token"):
            self.assertNotIn(secret, raw.decode())

    def test_account_disabled_removes_account_on_keys_create(self):
        self.manager.api.login_errors["a@example.invalid"] = AccountDisabled()
        status, _, raw = self.post("/api/accounts/keys/create", {
            "email": "a@example.invalid", "count": 1, "group_id": 17,
        })
        self.assertEqual(status, 410)
        self.assertEqual(json.loads(raw), {"error": ACCOUNT_DISABLED_MESSAGE})
        self.assertIsNone(self.repo.find("a@example.invalid"))

    def test_account_disabled_bulk_ensure_continues_and_removes_only_that_account(self):
        api = BulkKeyAPI(
            {"a@example.invalid": [{
                "id": 1, "name": "one", "group_id": 17, "key": "sk-a-one", "status": "active",
            }]},
            login_errors={"b@example.invalid": AccountDisabled()},
        )
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "b@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid", "b@example.invalid"], "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 2, "created": 0, "reused": 1, "failed": 1})
        self.assertIn(ACCOUNT_DISABLED_MESSAGE, json.dumps(result["errors"], ensure_ascii=False))
        self.assertEqual(len(result["jsonl"].splitlines()), 1)
        self.assertIsNotNone(self.repo.find("a@example.invalid"))
        self.assertIsNone(self.repo.find("b@example.invalid"))

    def test_account_disabled_bulk_export_continues_and_removes_only_that_account(self):
        api = BulkKeyAPI(
            {"a@example.invalid": [{
                "id": 1, "name": "one", "group_id": 17, "key": "sk-a-one", "status": "active",
            }]},
            login_errors={"b@example.invalid": AccountDisabled()},
        )
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "b@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/export", {
            "emails": ["a@example.invalid", "b@example.invalid"], "source": "site",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 2, "keys": 1, "failed": 1})
        self.assertIn(ACCOUNT_DISABLED_MESSAGE, json.dumps(result["errors"], ensure_ascii=False))
        self.assertIsNotNone(self.repo.find("a@example.invalid"))
        self.assertIsNone(self.repo.find("b@example.invalid"))

    def test_rate_limit_does_not_delete_account(self):
        self.manager.api.login_errors["a@example.invalid"] = ApiError(
            "rate limit", status=429)
        status, _, _ = self.post(
            "/api/accounts/key-groups", {"email": "a@example.invalid"})
        self.assertEqual(status, 409)
        self.assertIsNotNone(self.repo.find("a@example.invalid"))

    def test_bulk_ensure_reuses_saved_key_and_creates_missing(self):
        api = BulkKeyAPI({
            "a@example.invalid": [
                {"id": 1, "name": "old", "group_id": 18, "key": "sk-a-old",
                 "status": "active", "quota": 1.5},
                {"id": 2, "name": "saved", "group_id": 17, "key": "sk-a-saved",
                 "status": "active", "quota": 0},
            ],
        })
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "api_key": "sk-a-saved", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "b@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, headers, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid", "b@example.invalid"],
            "group_id": 17, "quota": 5, "name_prefix": "z", "source": "site",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 2, "created": 1, "reused": 1, "failed": 0})
        self.assertEqual(result["errors"], [])
        lines = [json.loads(line) for line in result["jsonl"].splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(set(lines[0]), {"email", "key_id", "name", "group_id", "quota", "created", "key"})
        self.assertEqual(lines[0], {
            "email": "a@example.invalid", "key_id": 2, "name": "saved",
            "group_id": 17, "quota": 0, "created": False, "key": "sk-a-saved",
        })
        self.assertEqual(lines[1]["email"], "b@example.invalid")
        self.assertEqual(lines[1]["name"], "z-1")
        self.assertEqual(lines[1]["group_id"], 17)
        self.assertEqual(lines[1]["quota"], 5)
        self.assertTrue(lines[1]["created"])
        self.assertTrue(lines[1]["key"].startswith("sk-bulk-"))
        self.assertEqual(
            [call for call in api.calls if call[0] == "create_key"],
            [("create_key", "token:b@example.invalid", "z-1", 17, 5)],
        )
        self.assertNotIn("private-password", raw.decode())
        self.assertNotIn("token:", raw.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_bulk_ensure_prefers_requested_group_over_saved_key(self):
        api = BulkKeyAPI({
            "a@example.invalid": [
                {"id": 1, "name": "saved", "group_id": 18, "key": "sk-saved", "status": "active"},
                {"id": 2, "name": "group", "group_id": 17, "key": "sk-group", "status": "active"},
            ],
        })
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "a@example.invalid",
            "password": "private-password", "api_key": "sk-saved", "stage": "complete",
        }]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "all": True, "group_id": 17, "source": "site",
        })
        self.assertEqual(status, 200)
        line = json.loads(json.loads(raw)["jsonl"])
        self.assertEqual((line["key_id"], line["name"], line["key"]), (2, "group", "sk-group"))
        self.assertFalse(line["created"])

    def test_bulk_ensure_continues_after_account_error_without_retry(self):
        api = BulkKeyAPI(
            {"a@example.invalid": [{
                "id": 1, "name": "one", "group_id": 17, "key": "sk-a-one", "status": "active",
            }]},
            login_errors={"c@example.invalid": ApiError(
                "bad password private-password", uncertain=True)},
        )
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "c@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid", "c@example.invalid"], "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 2, "created": 0, "reused": 1, "failed": 1})
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(result["errors"][0]["email"], "c@example.invalid")
        self.assertNotIn("private-password", raw.decode())
        self.assertNotIn("token:", raw.decode())
        self.assertEqual(len(result["jsonl"].splitlines()), 1)
        self.assertEqual(len([call for call in api.calls if call[0] == "login"]), 2)
        self.assertEqual([call for call in api.calls if call[0] == "create_key"], [])

    def test_bulk_ensure_reports_missing_group_for_new_key(self):
        api = BulkKeyAPI()
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "b@example.invalid",
            "password": "private-password", "stage": "complete",
        }]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["b@example.invalid"], "name_prefix": "z",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 1, "created": 0, "reused": 0, "failed": 1})
        self.assertIn("группу", result["errors"][0]["error"])
        self.assertEqual([call for call in api.calls if call[0] == "create_key"], [])

    def test_local_export_uses_saved_keys_without_manager(self):
        def explode(*args, **kwargs):
            raise AssertionError("manager API must not be used for local export")
        self.manager.api_scope = explode
        status, headers, raw = self.post("/api/accounts/keys/export", {})
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 1, "keys": 2, "failed": 0})
        lines = [json.loads(line) for line in result["jsonl"].splitlines()]
        self.assertEqual(
            [line["key"] for line in lines],
            ["sk-saved-private-0123456789", "sk-private-key-01234567890"],
        )
        self.assertTrue(all(line["email"] == "a@example.invalid" for line in lines))
        self.assertEqual(lines[0]["key_id"], 5)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.manager.api.calls, [])

    def test_local_export_reports_account_without_full_key(self):
        def explode(*args, **kwargs):
            raise AssertionError("manager API must not be used for local export")
        self.manager.api_scope = explode
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "empty@example.invalid",
            "password": "private-password", "stage": "prepared", "reports": {},
        }]
        status, _, raw = self.post("/api/accounts/keys/export", {
            "emails": ["empty@example.invalid"], "source": "local",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 1, "keys": 0, "failed": 1})
        self.assertIn("нет полного ключа", result["errors"][0]["error"])
        self.assertEqual(result["jsonl"], "")
        self.assertEqual(self.manager.api.calls, [])

    def test_local_ensure_reuses_saved_key_without_manager(self):
        def explode(*args, **kwargs):
            raise AssertionError("manager API must not be used for local ensure reuse")
        self.manager.api_scope = explode
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid"],
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 1, "created": 0, "reused": 1, "failed": 0})
        line = json.loads(result["jsonl"])
        self.assertEqual(line["key_id"], 5)
        self.assertEqual(line["key"], "sk-saved-private-0123456789")
        self.assertFalse(line["created"])
        self.assertEqual(self.manager.api.calls, [])

    def test_local_export_uses_primary_key_when_snapshot_empty(self):
        def explode(*args, **kwargs):
            raise AssertionError("manager API must not be used for local export")
        self.manager.api_scope = explode
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "primary@example.invalid",
            "password": "private-password", "api_key": "sk-primary-private-0123456789",
            "api_key_name": "zcode-primary", "stage": "complete", "reports": {},
        }]
        status, headers, raw = self.post("/api/accounts/keys/export", {
            "emails": ["primary@example.invalid"], "source": "local",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 1, "keys": 1, "failed": 0})
        line = json.loads(result["jsonl"])
        self.assertEqual(line["key_id"], None)
        self.assertEqual(line["name"], "zcode-primary")
        self.assertEqual(line["key"], "sk-primary-private-0123456789")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.manager.api.calls, [])

    def test_local_ensure_reuses_primary_key_when_snapshot_empty(self):
        def explode(*args, **kwargs):
            raise AssertionError("manager API must not be used for local ensure")
        self.manager.api_scope = explode
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "primary@example.invalid",
            "password": "private-password", "api_key": "sk-primary-private-0123456789",
            "api_key_name": "zcode-primary", "stage": "complete", "reports": {},
        }]
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["primary@example.invalid"], "source": "local",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 1, "created": 0, "reused": 1, "failed": 0})
        line = json.loads(result["jsonl"])
        self.assertEqual(line["key_id"], None)
        self.assertFalse(line["created"])
        self.assertEqual(line["key"], "sk-primary-private-0123456789")
        self.assertEqual(self.manager.api.calls, [])

    def test_local_ensure_falls_back_to_site_create_without_local_key(self):
        api = BulkKeyAPI()
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "new@example.invalid",
            "password": "private-password", "stage": "complete", "reports": {},
        }]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["new@example.invalid"], "group_id": 17, "source": "local",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 1, "created": 1, "reused": 0, "failed": 0})
        self.assertTrue(json.loads(result["jsonl"])["created"])
        self.assertEqual(len([call for call in api.calls if call[0] == "create_key"]), 1)

    def test_site_ensure_ignores_local_snapshot(self):
        api = BulkKeyAPI({"a@example.invalid": [{
            "id": 9, "name": "site", "group_id": 17, "key": "sk-site-key", "status": "active",
        }]})
        self.repo.rows = [{
            "site": "https://xingchiapi.com", "email": "a@example.invalid",
            "password": "private-password", "stage": "complete",
            "reports": {"keys": {"data": [{
                "id": 5, "name": "local", "group_id": 17,
                "key": "sk-local-key", "status": "active",
            }]}},
        }]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["a@example.invalid"], "source": "site",
        })
        self.assertEqual(status, 200)
        line = json.loads(json.loads(raw)["jsonl"])
        self.assertEqual(line["key"], "sk-site-key")
        self.assertEqual(line["key_id"], 9)

    def test_bulk_source_validation(self):
        for path in ("/api/accounts/keys/ensure", "/api/accounts/keys/export"):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {"all": True, "source": "cloud"})[0], 400)

    def test_bulk_export_writes_all_full_keys(self):
        api = BulkKeyAPI({
            "a@example.invalid": [
                {"id": 1, "name": "one", "group_id": 17, "key": "sk-a-one",
                 "status": "active", "quota": 12.5, "quota_used": 3},
                {"id": 2, "name": "two", "group_id": 18, "key": "sk-a-two",
                 "status": "disabled", "quota_used": 0},
                {"id": 3, "name": "no-full", "group_id": 17, "key": "", "status": "active"},
            ],
            "b@example.invalid": [{
                "id": 4, "name": "three", "group_id": 17, "key": "sk-b-three",
                "status": "active", "quota": 0, "quota_used": 1.5,
            }],
        })
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "b@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, headers, raw = self.post(
            "/api/accounts/keys/export", {"all": True, "source": "site"})
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 2, "keys": 3, "failed": 0})
        self.assertEqual(result["errors"], [])
        lines = [json.loads(line) for line in result["jsonl"].splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(set(lines[0]), {
            "email", "key_id", "name", "group_id", "quota", "quota_used", "status", "key",
        })
        self.assertEqual(lines[0], {
            "email": "a@example.invalid", "key_id": 1, "name": "one", "group_id": 17,
            "quota": 12.5, "quota_used": 3, "status": "active", "key": "sk-a-one",
        })
        self.assertEqual((lines[1]["quota"], lines[1]["quota_used"]), (None, 0))
        self.assertEqual(lines[2]["key"], "sk-b-three")
        self.assertNotIn("private-password", raw.decode())
        self.assertNotIn("token:", raw.decode())
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_bulk_export_continues_after_account_error(self):
        api = BulkKeyAPI(
            {"a@example.invalid": [{
                "id": 1, "name": "one", "group_id": 17, "key": "sk-a-one", "status": "active",
            }]},
            login_errors={"c@example.invalid": ApiError("bad password private-password")},
        )
        self.repo.rows = [
            {"site": "https://xingchiapi.com", "email": "a@example.invalid",
             "password": "private-password", "stage": "complete"},
            {"site": "https://xingchiapi.com", "email": "c@example.invalid",
             "password": "private-password", "stage": "complete"},
        ]
        self.manager.api = api
        status, _, raw = self.post("/api/accounts/keys/export", {
            "emails": ["a@example.invalid", "c@example.invalid"], "source": "site",
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"accounts": 2, "keys": 1, "failed": 1})
        self.assertEqual(result["errors"][0]["email"], "c@example.invalid")
        self.assertEqual(len(result["jsonl"].splitlines()), 1)
        self.assertNotIn("private-password", raw.decode())
        self.assertNotIn("token:", raw.decode())

    def test_bulk_endpoints_validate_and_require_csrf(self):
        api = BulkKeyAPI()
        self.manager.api = api
        cases = [
            ("/api/accounts/keys/ensure", {"all": "yes"}),
            ("/api/accounts/keys/ensure", {"emails": "a@example.invalid"}),
            ("/api/accounts/keys/ensure", {"emails": ["not-an-email"]}),
            ("/api/accounts/keys/ensure", {"group_id": 0}),
            ("/api/accounts/keys/ensure", {"quota": -1}),
            ("/api/accounts/keys/ensure", {"quota": True}),
            ("/api/accounts/keys/ensure", {"name_prefix": ""}),
            ("/api/accounts/keys/ensure", {"name_prefix": " bad"}),
            ("/api/accounts/keys/ensure", {"extra": 1}),
            ("/api/accounts/keys/export", {"all": "yes"}),
            ("/api/accounts/keys/export", {"emails": "a@example.invalid"}),
            ("/api/accounts/keys/export", {"emails": ["not-an-email"]}),
            ("/api/accounts/keys/export", {"group_id": 17}),
        ]
        for path, body in cases:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.post(path, body)[0], 400)
        for path in ("/api/accounts/keys/ensure", "/api/accounts/keys/export"):
            self.assertEqual(self.post(path, {"all": True}, token="wrong")[0], 403)
            self.assertEqual(
                self.post(path, {"all": True}, origin="https://other.invalid")[0], 403)
        self.assertEqual(api.calls, [])

    def test_bulk_ensure_unknown_email_is_account_error(self):
        self.manager.api = BulkKeyAPI()
        status, _, raw = self.post("/api/accounts/keys/ensure", {
            "emails": ["missing@example.invalid"], "group_id": 17,
        })
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertEqual(result["summary"], {"total": 1, "created": 0, "reused": 0, "failed": 1})
        self.assertEqual(result["errors"], [{
            "email": "missing@example.invalid", "error": "Аккаунт не найден.",
        }])

    def test_job_actions_use_manager(self):
        status, _, raw = self.post("/api/jobs", {"kind": "register", "count": 2, "mail_name": "mailtm", "execution_mode": "http"})
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(raw)["id"], "job123")
        self.assertEqual(self.manager.calls[0][0], "register")
        self.assertEqual(self.post("/api/jobs/job123/stop", {})[0], 200)
        self.assertEqual(self.post("/api/jobs/job123/resume", {})[0], 202)

    def test_rejects_unknown_fields_and_invalid_payload(self):
        self.assertEqual(self.post("/api/jobs", {"kind": "register", "url": "http://other.invalid"})[0], 400)
        self.assertEqual(self.post("/api/jobs", {"kind": "register", "count": True})[0], 400)
        self.assertEqual(self.post("/api/jobs", {"kind": "other"})[0], 400)
        self.assertEqual(self.post("/api/accounts/key", [1])[0], 400)

    def test_static_page_has_browser_protections(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cross-Origin-Resource-Policy"], "same-origin")


class RegistrationKeysTests(unittest.TestCase):
    def test_reports_include_keys_created_at_registration_before_refresh(self):
        row = {
            "email": "a@example.invalid",
            "api_keys": [
                {"id": 5, "name": "zcode-primary", "group": "GPT公益", "group_id": 17,
                 "key": "sk-" + "a" * 30, "status": "active", "quota": None},
                {"id": 6, "name": "zcode-primary-astra", "group": "Astra",
                 "group_id": 18, "key": "sk-" + "b" * 30, "status": "active", "quota": None},
            ],
        }

        data = public_reports(row)["keys"]["data"]

        self.assertEqual(
            [(item["name"], item["group_id"]) for item in data],
            [("zcode-primary", 17), ("zcode-primary-astra", 18)],
        )
        self.assertTrue(all(item["key_masked"] for item in data))
        rendered = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("sk-" + "a" * 30, rendered)
        self.assertNotIn("sk-" + "b" * 30, rendered)

    def test_reports_do_not_duplicate_key_present_in_both_sources(self):
        key = {"id": 5, "name": "zcode-primary", "group_id": 17,
               "key": "sk-" + "c" * 30, "status": "active"}
        row = {"api_keys": [dict(key)], "reports": {"keys": {"data": [dict(key)]}}}

        data = public_reports(row)["keys"]["data"]

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "zcode-primary")

    def test_full_api_key_wins_over_masked_report_with_same_id(self):
        full = "sk-" + "d" * 30
        row = {
            "api_keys": [{"id": 5, "name": "k", "group_id": 17, "key": full,
                          "status": "active", "quota": None}],
            "reports": {"keys": {"data": [{
                "id": 5, "name": "k", "group_id": 17,
                "key": "sk-…", "status": "active",
            }]}},
        }

        data = public_reports(row)["keys"]["data"]

        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]["key_masked"].endswith("dddd"))
        self.assertNotIn("sk-…", json.dumps(data, ensure_ascii=False))

    def test_same_id_with_different_names_is_merged_by_id(self):
        row = {
            "api_keys": [{"id": 5, "name": "renamed", "group_id": 17,
                          "key": "sk-" + "e" * 30, "status": "active"}],
            "reports": {"keys": {"data": [{
                "id": 5, "name": "old-name", "group_id": 17,
                "key": "sk-" + "f" * 30, "status": "active",
            }]}},
        }

        data = public_reports(row)["keys"]["data"]

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], 5)
        self.assertEqual(data[0]["name"], "old-name")

    def test_successful_empty_snapshot_hides_stale_registration_keys(self):
        row = {
            "api_keys": [{"id": 5, "name": "k", "group_id": 17,
                          "key": "sk-" + "a" * 30, "status": "active"}],
            "reports": {"keys": {"data": []}},
        }

        self.assertIsNone(public_reports(row)["keys"]["data"])


if __name__ == "__main__":
    unittest.main()
