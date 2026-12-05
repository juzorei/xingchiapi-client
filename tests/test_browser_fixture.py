"""Контракт синтетического сайта: только настоящий HTTP на loopback."""

from __future__ import annotations

import concurrent.futures
import http.client
import importlib
import json
from pathlib import Path
import socket
import sys
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from xingchi_api import Service
from xingchi_http import ApiError, NoRedirect

EMAIL = "alice@example.invalid"
PASSWORD = "Synthetic-only-password!42"


class LoopbackHttp:
    """Проверяет Service validators поверх локального HTTP, без JsonHttp allowlist."""

    def __init__(self, base_url: str) -> None:
        self.origin = urlsplit(base_url)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method, url, *, body=None, token=None, raw=False):
        target = urlsplit(url)
        if (target.scheme, target.netloc) != (self.origin.scheme, self.origin.netloc):
            raise AssertionError("Тестовый HTTP разрешён только на origin fixture.")
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            url, method=method, headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with self.opener.open(request, timeout=3) as response:
                payload = json.load(response)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise ApiError("Синтетический HTTP отклонён.", status=status) from None
        except (http.client.HTTPException, OSError):
            raise ApiError("Синтетическое соединение оборвано.", uncertain=method == "POST") from None
        if raw:
            return payload
        if payload["code"] != 0:
            raise ApiError("Синтетическая операция отклонена.", code=payload["code"])
        return payload["data"]


class BrowserSiteFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.fixture_module = importlib.import_module("browser_site_fixture")
        except ModuleNotFoundError as exc:
            if exc.name != "browser_site_fixture":
                raise
            cls.fixture_module = None

    def setUp(self):
        # RED при отсутствии реализации показывает незакрытый контракт, а не import error.
        self.assertIsNotNone(self.fixture_module, "Синтетический BrowserSite ещё не реализован.")

    def site(self, **kwargs):
        site = self.fixture_module.BrowserSite(**kwargs)
        self.addCleanup(site.close)
        site.start()
        return site

    def api(self, site):
        api = Service(http=LoopbackHttp(site.base_url))
        api.MANAGEMENT = site.base_url + "/api/v1"
        api.INFERENCE = site.base_url + "/v1"
        return api

    def page(self, site, path):
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(site.base_url + path, timeout=3) as response:
            return response.read().decode("utf-8")

    def test_registration_commits_account_and_profile_balance(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        self.assertEqual(api.me(token)["email"], EMAIL)
        self.assertEqual(api.me(token)["balance"], 3.0)
        self.assertEqual(site.mutation_count("register"), 1)

    def test_login_rejects_wrong_password_without_creating_account(self):
        site = self.site()
        api = self.api(site)
        api.register(EMAIL, PASSWORD)
        with self.assertRaises(ApiError) as raised:
            api.login(EMAIL, "wrong-synthetic-password")
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(site.mutation_count("register"), 1)

    def test_authentication_cannot_cross_independent_server_instances(self):
        left, right = self.site(), self.site()
        token = self.api(left).register(EMAIL, PASSWORD)
        with self.assertRaises(ApiError) as raised:
            self.api(right).me(token)
        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(right.mutation_count("register"), 0)

    def test_checkin_commits_once_and_updates_balance(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        self.assertFalse(api.checkin_status(token)["claimed_today"])
        self.assertEqual(api.checkin(token)["amount"], 0.5)
        with self.assertRaises(ApiError):
            api.checkin(token)
        self.assertEqual(api.me(token)["balance"], 3.5)
        self.assertEqual(site.mutation_count("checkin"), 1)
        self.assertEqual(site.request_count("POST", "/api/v1/user/checkin"), 2)

    def test_keys_and_models_are_validated_and_isolated_between_accounts(self):
        site = self.site()
        api = self.api(site)
        first = api.register(EMAIL, PASSWORD)
        second = api.register("bob@example.test", PASSWORD)
        self.assertEqual(api.groups(first)[0]["name"], "GPT公益")
        created = api.create_key(first, "synthetic-primary", 17)
        self.assertEqual(api.keys(first), [created])
        self.assertEqual(api.keys(second), [])
        self.assertEqual(api.models(created["key"]), ["fixture-model"])
        self.assertEqual(api.me(second)["email"], "bob@example.test")

    def test_every_reporting_read_satisfies_actual_service_validators(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        key = api.create_key(token, "synthetic-primary", 17)
        self.assertEqual(api.dashboard_stats(token)["total_requests"], 2)
        self.assertEqual(api.dedicated_balance(token)["groups"][0]["amount"], 1.0)
        self.assertTrue(api.welfare(token)["rebate"]["enabled"])
        self.assertEqual(api.lottery_status(token)["daily_limit"], 0)
        self.assertEqual(api.blind_box_status(token)["available"], 0)
        self.assertEqual(api.usage(token, page=1, page_size=1)["total"], 1)
        self.assertEqual(api.usage_stats(token)["endpoints"][0]["requests"], 2)
        self.assertEqual(api.usage_trend(token)["trend"][0]["tokens"], 16)
        self.assertEqual(api.usage_models(token)["models"][0]["model"], "fixture-model")
        snapshot = api.usage_snapshot(
            token, include_trend=True, include_group_stats=True, include_model_stats=True,
        )
        self.assertEqual(set(snapshot), {"trend", "groups", "models"})
        self.assertEqual(api.key_usage(token, [key["id"]]), {
            "stats": {str(key["id"]): {"today_actual_cost": 0.01, "total_actual_cost": 0.02}},
        })

    def test_register_response_drop_preserves_login_and_records_one_commit(self):
        site = self.site()
        site.drop_next_response("register")
        api = self.api(site)
        with self.assertRaises(ApiError) as raised:
            api.register(EMAIL, PASSWORD)
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual(api.me(api.login(EMAIL, PASSWORD))["email"], EMAIL)
        self.assertEqual(site.request_count("POST", "/api/v1/auth/register"), 1)
        self.assertEqual(site.mutation_count("register"), 1)
        self.assertTrue(site.journal[0].response_dropped)

    def test_dropped_post_delivers_headers_then_incomplete_body_without_retry(self):
        site = self.site()
        site.drop_next_response("register")
        target = urlsplit(site.base_url)
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=3)
        self.addCleanup(connection.close)
        connection.request(
            "POST", "/api/v1/auth/register",
            body=json.dumps({"email": EMAIL, "password": PASSWORD}),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/json")
        declared = int(response.getheader("Content-Length"))
        with self.assertRaises(http.client.IncompleteRead) as caught:
            response.read()
        self.assertGreater(declared, len(caught.exception.partial))
        self.assertEqual(site.request_count("POST", "/api/v1/auth/register"), 1)
        self.assertEqual(site.mutation_count("register"), 1)
        self.assertTrue(site.journal[0].response_dropped)

    def test_checkin_response_drop_can_be_reconciled_by_reading_status(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        site.drop_next_response("checkin")
        with self.assertRaises(ApiError) as raised:
            api.checkin(token)
        self.assertTrue(raised.exception.uncertain)
        self.assertTrue(api.checkin_status(token)["claimed_today"])
        self.assertEqual(site.mutation_count("checkin"), 1)
        self.assertEqual(site.request_count("POST", "/api/v1/user/checkin"), 1)

    def test_key_response_drop_is_recoverable_without_second_creation(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        site.drop_next_response("key")
        with self.assertRaises(ApiError) as raised:
            api.create_key(token, "synthetic-primary", 17)
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual([row["name"] for row in api.keys(token)], ["synthetic-primary"])
        self.assertEqual(site.mutation_count("key"), 1)
        self.assertEqual(site.request_count("POST", "/api/v1/keys"), 1)

    def test_request_journal_does_not_retain_payloads_or_auth_secrets(self):
        site = self.site()
        api = self.api(site)
        token = api.register(EMAIL, PASSWORD)
        key = api.create_key(token, "synthetic-primary", 17)
        api.models(key["key"])
        with self.assertRaises(ApiError):
            api.login(EMAIL, "wrong-synthetic-password")
        safe_journal = repr(site.journal)
        for secret in (EMAIL, PASSWORD, "wrong-synthetic-password", token, key["key"]):
            with self.subTest(secret_type="синтетический секрет"):
                self.assertNotIn(secret, safe_journal)
        self.assertEqual(site.journal[1].path, "/api/v1/keys")
        self.assertEqual(site.journal[1].body_fields, ("group_id", "name"))

    def test_verify_code_route_is_local_and_requires_only_synthetic_email(self):
        site = self.site(email_verify_enabled=True)
        api = self.api(site)
        self.assertTrue(api.public_settings()["email_verify_enabled"])
        api.check_email(EMAIL)
        with self.assertRaises(ApiError):
            api.register(EMAIL, PASSWORD, verify_code="000000")
        token = api.register(EMAIL, PASSWORD, verify_code="123456")
        self.assertEqual(api.me(token)["email"], EMAIL)
        self.assertEqual(site.request_count("POST", "/api/v1/auth/send-verify-code"), 1)

    def test_threaded_requests_do_not_share_authenticated_account_state(self):
        site = self.site()

        def create(index):
            api = self.api(site)
            token = api.register(f"parallel-{index}@example.invalid", PASSWORD)
            api.checkin(token)
            key = api.create_key(token, "synthetic-primary", 17)
            return api.me(token)["email"], api.keys(token), key

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(create, range(4)))
        self.assertEqual(len({email for email, _, _ in results}), 4)
        self.assertEqual(len({key["key"] for _, _, key in results}), 4)
        for _, keys, created in results:
            self.assertEqual(keys, [created])
        self.assertEqual(site.mutation_count("checkin"), 4)

    def test_closing_fixture_releases_listening_socket(self):
        site = self.site()
        host, port = urlsplit(site.base_url).hostname, urlsplit(site.base_url).port
        site.close()
        with self.assertRaises(OSError):
            socket.create_connection((host, port), timeout=0.3)


if __name__ == "__main__":
    unittest.main()
