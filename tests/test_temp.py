from __future__ import annotations

import io
import os
import sys
import threading
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

sys.path.insert(0, "E:/projects/test/xingchiapi-client")

import xingchi_temp
from xingchi_temp import (
    MailTM, TempMailError, TempMailRateLimited, TinyHost, _wait_code, extract_code,
)


class ExtractCodeTests(unittest.TestCase):
    def test_code_inside_text(self):
        self.assertEqual(extract_code("Ваш код: 123456. Спасибо"), "123456")

    def test_urls_are_ignored(self):
        self.assertIsNone(extract_code("Ссылка https://site/x/654321 запасная"))
        self.assertIsNone(extract_code("mailto:a654321@b.c"))

    def test_requires_six_digits(self):
        self.assertIsNone(extract_code("номер 12345"))
        self.assertIsNone(extract_code("номер 1234567"))

    def test_plain_tuple_not_code(self):
        self.assertIsNone(extract_code("2026-11-26"))


class FakeMailboxes(unittest.TestCase):
    def test_tinyhost_inbox_parses_list(self):
        box = {"local": "abc", "domain": "mail.test"}
        host = TinyHost()
        host._get = lambda path: [
            {"id": 1, "subject": "Hi"},
            "garbage",
        ]
        self.assertEqual(host.inbox(box), [{"id": 1, "subject": "Hi"}])

    def test_tinyhost_inbox_parses_wrapper(self):
        host = TinyHost()
        host._get = lambda path: {"emails": [{"id": 2}]}
        self.assertEqual(host.inbox({"local": "abc", "domain": "mail.test"}), [{"id": 2}])

    def test_tinyhost_rejects_bad_address(self):
        with self.assertRaises(Exception):
            TinyHost()._path({"local": "../../etc", "domain": "mail.test"})

    def test_mailtm_domains_list_form(self):
        tm = MailTM()
        tm._request = lambda *a, **k: [
            {"domain": "mail.test", "isActive": True},
            {"domain": "off.test", "isActive": False},
            {"domain": "bad domain"},
        ]
        self.assertEqual(tm.domains(), ["mail.test"])

    def test_mailtm_domains_hydra_form(self):
        tm = MailTM()
        tm._request = lambda *a, **k: {"hydra:member": [{"domain": "mail.test"}]}
        self.assertEqual(tm.domains(), ["mail.test"])


class WaitCodeTests(unittest.TestCase):
    def test_returns_code_from_body(self):
        rows = [{"id": 1}]
        code = _wait_code(
            {}, set(), 0.2, 0.01,
            lambda box: list(rows),
            lambda box, uid: "code 000111",
        )
        self.assertEqual(code, "000111")

    def test_baseline_skips_old_mail(self):
        rows = [{"id": 1}, {"id": 2}]
        code = _wait_code(
            {}, {"1"}, 0.2, 0.01,
            lambda box: list(rows),
            lambda box, uid: f"code 99900{uid}",
        )
        self.assertEqual(code, "999002")

    def test_timeout(self):
        with self.assertRaises(Exception):
            _wait_code({}, set(), 0.05, 0.01, lambda box: [], lambda box, uid: "")


class FakeClock:
    """Детерминированное время без реальных задержек провайдера."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class MailboxThrottleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        for name, value in (
            ("_MAILBOX_THROTTLES", {}),
            ("_monotonic", self.clock.monotonic),
            ("_sleep", self.clock.sleep),
            ("MAILBOX_RETRY_BASE_DELAY", 0.25),
        ):
            patcher = patch.object(xingchi_temp, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_tinyhost_creation_is_spaced_by_shared_provider_interval(self) -> None:
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 1.5):
            host = TinyHost()
            starts: list[float] = []

            def domains() -> list[str]:
                starts.append(self.clock.monotonic())
                self.clock.now += 0.25
                return ["mail.test"]

            host.domains = domains
            first = host.new_mailbox()
            second = host.new_mailbox()

        self.assertEqual((first["domain"], second["domain"]), ("mail.test", "mail.test"))
        self.assertGreaterEqual(starts[1] - starts[0], 1.5)
        self.assertEqual(self.clock.sleeps, [1.5])

    def test_parallel_mailbox_creation_holds_one_provider_lock(self) -> None:
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 0.0):
            host = TinyHost()
            entered = threading.Event()
            release = threading.Event()
            active = 0
            peak = 0
            calls = 0
            guard = threading.Lock()

            def domains() -> list[str]:
                nonlocal active, peak, calls
                with guard:
                    active += 1
                    calls += 1
                    peak = max(peak, active)
                entered.set()
                if not release.wait(2):
                    raise AssertionError("Второй create не дождался освобождения provider lock")
                with guard:
                    active -= 1
                return ["mail.test"]

            host.domains = domains
            results: list[dict[str, str]] = []
            second_started = threading.Event()

            def create() -> None:
                results.append(host.new_mailbox())

            def create_second() -> None:
                second_started.set()
                results.append(host.new_mailbox())

            first = threading.Thread(target=create)
            first.start()
            self.assertTrue(entered.wait(1))
            second = threading.Thread(target=create_second)
            second.start()
            self.assertTrue(second_started.wait(1))
            time.sleep(0.05)
            self.assertEqual((calls, peak), (1, 1))
            release.set()
            first.join(2)
            second.join(2)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())

        self.assertEqual((calls, peak, len(results)), (2, 1, 2))

    def test_mailtm_creation_retries_only_rate_limit_twice_with_backoff(self) -> None:
        tm = MailTM()
        attempts: list[str] = []

        def request(method, path, *, token=None, body=None):
            attempts.append(path)
            if len(attempts) <= 2:
                raise TempMailRateLimited("synthetic limit")
            if path.startswith("/domains"):
                return [{"domain": "mail.test", "isActive": True}]
            if path == "/accounts":
                return {}
            if path == "/token":
                return {"token": "synthetic-mail-token"}
            raise AssertionError(path)

        tm._request = request
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 0.0):
            box = tm.new_mailbox()

        self.assertEqual(box["address"].split("@")[1], "mail.test")
        self.assertEqual(attempts, [
            "/domains?page=1", "/domains?page=1", "/domains?page=1",
            "/accounts", "/token",
        ])
        self.assertEqual(self.clock.sleeps, [0.25, 0.5])

    def test_rate_limit_retry_is_bounded_and_raises_typed_error(self) -> None:
        tm = MailTM()
        attempts: list[str] = []

        def request(method, path, *, token=None, body=None):
            attempts.append(path)
            raise TempMailRateLimited("synthetic limit")

        tm._request = request
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 0.0):
            with self.assertRaises(TempMailRateLimited) as raised:
                tm.new_mailbox()

        self.assertEqual(len(attempts), 3)
        self.assertIn("ограничил создание ящиков", str(raised.exception))
        self.assertEqual(self.clock.sleeps, [0.25, 0.5])

    def test_creation_retry_budget_is_shared_by_domains_and_account_post(self) -> None:
        tm = MailTM()
        attempts: list[str] = []

        def request(method, path, *, token=None, body=None):
            attempts.append(path)
            if path.startswith("/domains"):
                return [{"domain": "mail.test", "isActive": True}]
            raise TempMailRateLimited("synthetic account limit")

        tm._request = request
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 0.0):
            with self.assertRaises(TempMailRateLimited):
                tm.new_mailbox()

        self.assertEqual(attempts.count("/accounts"), 3)
        self.assertEqual(attempts.count("/domains?page=1"), 3)
        self.assertEqual(self.clock.sleeps, [0.25, 0.5])

    def test_non_rate_limit_error_is_not_retried(self) -> None:
        tm = MailTM()
        attempts: list[str] = []
        error = TempMailError("synthetic failure")

        def request(method, path, *, token=None, body=None):
            attempts.append(path)
            raise error

        tm._request = request
        with self.assertRaises(TempMailError) as raised:
            tm.new_mailbox()

        self.assertIs(raised.exception, error)
        self.assertEqual(attempts, ["/domains?page=1"])
        self.assertEqual(self.clock.sleeps, [])

    def test_login_rate_limit_after_account_creation_does_not_create_duplicate_account(self) -> None:
        tm = MailTM()
        attempts: list[str] = []

        def request(method, path, *, token=None, body=None):
            attempts.append(path)
            if path.startswith("/domains"):
                return [{"domain": "mail.test", "isActive": True}]
            if path == "/accounts":
                return {}
            raise TempMailRateLimited("synthetic login limit")

        tm._request = request
        with patch.object(xingchi_temp, "MAILBOX_CREATE_INTERVAL", 0.0):
            with self.assertRaises(TempMailRateLimited):
                tm.new_mailbox()

        self.assertEqual(attempts, ["/domains?page=1", "/accounts", "/token"])


class MailHttpStatusTests(unittest.TestCase):
    def test_http_429_becomes_typed_rate_limit_with_retry_after(self) -> None:
        error = urllib.error.HTTPError(
            "https://tinyhost.shop/api/email", 429, "Too Many Requests",
            {"Retry-After": "7"}, None,
        )
        with patch("xingchi_temp._open", side_effect=error):
            with self.assertRaises(TempMailRateLimited) as raised:
                xingchi_temp._read_json(
                    "https://tinyhost.shop/api/email", "GET", 1.0, 100, "tinyhost.shop",
                )
        self.assertEqual(raised.exception.retry_after, "7")

    def test_non_429_http_error_stays_generic_temp_mail_error(self) -> None:
        error = urllib.error.HTTPError(
            "https://tinyhost.shop/api/email", 503, "Unavailable", {}, None,
        )
        with patch("xingchi_temp._open", side_effect=error):
            with self.assertRaises(TempMailError) as raised:
                xingchi_temp._read_json(
                    "https://tinyhost.shop/api/email", "GET", 1.0, 100, "tinyhost.shop",
                )
        self.assertNotIsInstance(raised.exception, TempMailRateLimited)
        self.assertIn("503", str(raised.exception))


_ENV_KEYS = ("XINGCHI_PROXY", "XINGCHI_TOR_PORT", "XINGCHI_REQUIRE_TOR")


def _env(**values: str):
    base = {key: value for key, value in os.environ.items() if key not in _ENV_KEYS}
    base.update(values)
    return patch.dict(os.environ, base, clear=True)


class MailProxyTransportTests(unittest.TestCase):
    def test_read_json_uses_env_proxy_opener(self) -> None:
        response = io.BytesIO(b'{"ok":true}')
        opener = Mock()
        opener.open.return_value = response
        with _env(XINGCHI_PROXY="http://127.0.0.1:9410"), patch(
            "xingchi_temp.proxy_opener", return_value=opener,
        ) as factory:
            result = xingchi_temp._read_json(
                "https://tinyhost.shop/api/email", "GET", 3.0, 100,
                "tinyhost.shop",
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(factory.call_args.args[0], "http://127.0.0.1:9410")
        request = opener.open.call_args.args[0]
        self.assertEqual(
            request.full_url, "https://tinyhost.shop/api/email",
        )
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3.0)

    def test_require_tor_without_proxy_fails_before_network(self) -> None:
        with _env(XINGCHI_REQUIRE_TOR="1"), patch(
            "xingchi_temp.proxy_opener", side_effect=AssertionError("network"),
        ) as factory, self.assertRaises(RuntimeError):
            xingchi_temp._read_json(
                "https://api.mail.tm/domains", "GET", 1.0, 100, "api.mail.tm",
            )
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
