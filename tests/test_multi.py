from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "E:/projects/test/xingchiapi-client")

from xingchi_accounts import AccountBook
from xingchi_api import Service
from xingchi_flow import Provisioner
from xingchi_http import ApiError
from xingchi_multi import MultiRunner
from xingchi_temp import TempMailError


SITE = "https://xingchiapi.com"
API_KEY = "sk-0123456789abcdefghijklmnop"
GROUP = {"id": 17, "name": "GPT公益"}


class FakeMail:
    def __init__(self):
        self.created = 0
        self.purged = []
        self.codes = ["123456"]
        self.snapshot_result: set[str] = set()
        self.wait_calls = []

    def provider(self):
        return "fake"

    def new_mailbox(self, domains=None):
        self.created += 1
        label = f"box{self.created}"
        return {"provider": "fake", "local": label, "domain": "mail.test",
                "address": f"{label}@mail.test"}

    def snapshot(self, box):
        return set(self.snapshot_result)

    def wait_code(self, box, *, timeout=180.0, interval=4.0, baseline=None):
        self.wait_calls.append((box["address"], baseline))
        if not self.codes:
            raise TempMailError("код не пришёл")
        return self.codes.pop(0)

    def purge(self, box):
        self.purged.append(box["address"])


class FakeApi:
    def __init__(self):
        self.settings = {
            "registration_enabled": True, "email_verify_enabled": True,
            "invitation_code_enabled": False, "turnstile_enabled": False,
        }
        self.register_calls = []
        self.login_calls = []
        self.check_email_calls = []
        self.claimed = False
        self.register_error = None
        self.keys_result = []

    def public_settings(self):
        return dict(self.settings)

    def check_email(self, email, captcha_token=None, **kwargs):
        self.check_email_calls.append((email, captcha_token))

    def register(self, email, password, captcha_token=None, verify_code=None):
        self.register_calls.append((email, password, captcha_token, verify_code))
        if self.register_error is not None:
            error, self.register_error = self.register_error, None
            raise error
        return "access-token"

    def login(self, email, password, captcha_token=None):
        self.login_calls.append((email, password, captcha_token))
        return "access-token"

    def checkin_status(self, token):
        return {"enabled": True, "claimed_today": self.claimed}

    def checkin(self, token):
        self.claimed = True
        return {"status": {"enabled": True, "claimed_today": True}, "amount": 300}

    def me(self, token: str) -> dict[str, float]:
        return {"balance": 912.375}

    def groups(self, token):
        return [dict(GROUP)]

    def keys(self, token):
        return copy.deepcopy(self.keys_result)

    def create_key(self, token, name, group_id):
        created = {"id": 81, "name": name, "group_id": group_id,
                   "key": API_KEY, "status": "active"}
        self.keys_result.append(created)
        return created

    def models(self, api_key):
        return ["gpt-fixture"]


class WaitCodeIntegrationTests(unittest.TestCase):
    def test_verify_code_flow(self):
        mail, api = FakeMail(), FakeApi()
        store = _Store()
        result = Provisioner(api, store).run(mailbox=mail, key_name="k")
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(mail.wait_calls, [("box1@mail.test", set())])
        self.assertEqual(api.check_email_calls, [("box1@mail.test", None)])
        self.assertEqual(api.register_calls[0][3], "123456")
        self.assertEqual(result["mailbox"]["address"], "box1@mail.test")
        self.assertEqual(result["balance"], 912.375)
        self.assertEqual(store.state["balance"], 912.375)

    def test_requires_captcha_with_verify(self):
        mail, api = FakeMail(), FakeApi()
        api.settings["turnstile_enabled"] = True
        with self.assertRaises(Exception):
            Provisioner(api, _Store()).run(mailbox=mail)
        self.assertEqual(api.check_email_calls, [])

    def test_no_code_does_not_register(self):
        mail, api = FakeMail(), FakeApi()
        mail.codes = []
        with self.assertRaises(Exception):
            Provisioner(api, _Store()).run(mailbox=mail)
        self.assertEqual(api.register_calls, [])

    def test_resume_reuses_sent_verification_without_new_mailbox(self):
        mail, api, store = FakeMail(), FakeApi(), _Store()
        mail.codes = ["852741", "852741"]
        api.register_error = ApiError("Нужен свежий токен", code="CAPTCHA_REQUIRED", uncertain=False)
        with self.assertRaises(ApiError):
            Provisioner(api, store).run(mailbox=mail)
        self.assertEqual(store.state["stage"], "prepared")
        result = Provisioner(api, store).run(mailbox=mail)
        self.assertEqual(result["stage"], "complete")
        self.assertEqual(mail.created, 1)
        self.assertEqual(len(api.check_email_calls), 1)
        self.assertIsNone(store.state.get("email_verification"))
        self.assertNotIn("852741", str(store.state))

    def test_uncertain_verify_delivery_is_not_sent_again_on_resume(self):
        mail, api, store = FakeMail(), FakeApi(), _Store()
        from unittest.mock import Mock
        send = Mock(side_effect=ApiError("Тайм-аут отправки", uncertain=True))
        api.check_email = send
        with self.assertRaises(ApiError):
            Provisioner(api, store).run(mailbox=mail)
        send.side_effect = None
        Provisioner(api, store).run(mailbox=mail)
        self.assertEqual(send.call_count, 1)

    def test_without_verify_code_is_skipped(self):
        mail, api = FakeMail(), FakeApi()
        api.settings["email_verify_enabled"] = False
        Provisioner(api, _Store()).run(mailbox=mail)
        self.assertEqual(api.check_email_calls, [])
        self.assertIsNone(api.register_calls[0][3])


class _Store:
    def __init__(self):
        self.state = {}

    def load(self):
        return dict(self.state)

    def append(self, state):
        self.state = dict(state)


class MultiRunnerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.book = AccountBook(self.root / "accounts.json")
        self.runner = MultiRunner(FakeApi(), self.book, temp_dir=self.root)

    def tearDown(self):
        self.dir.cleanup()

    def test_register_many_saves_each_account(self):
        from unittest.mock import patch
        mail = FakeMail()
        mail.codes = ["111111", "222222"]
        with patch("xingchi_multi.mail_provider", return_value=mail):
            results = self.runner.register_many(2, mail_name="tinyhost",
                                                progress=lambda row: None)
        self.assertEqual([r["ok"] for r in results], [True, True])
        self.assertEqual(len(self.runner.book.accounts()), 2)
        self.assertEqual([row["balance"] for row in self.runner.book.accounts()], [912.375, 912.375])
        self.assertEqual(mail.purged, [])

    def test_one_mailbox_matches_report_and_saved_account(self):
        from unittest.mock import patch
        mail = FakeMail()
        with patch("xingchi_multi.mail_provider", return_value=mail):
            results = self.runner.register_many(1, mail_name="mailtm")
        self.assertEqual(mail.created, 1)
        self.assertEqual(results[0]["email"], "box1@mail.test")
        self.assertEqual(self.book.accounts()[0]["mailbox"]["address"], results[0]["email"])

    def test_failed_registration_preserves_recovery_journal(self):
        from unittest.mock import patch
        mail = FakeMail()
        self.runner.api.register_error = ApiError("Тайм-аут", uncertain=True)
        with patch("xingchi_multi.mail_provider", return_value=mail):
            results = self.runner.register_many(1, mail_name="mailtm")
        self.assertFalse(results[0]["ok"])
        self.assertEqual(len(list(self.root.glob("*.jsonl"))), 1)
        self.assertEqual(results[0]["email"], self.book.accounts()[0]["email"])

    def test_failed_registry_write_preserves_recovery_journal(self):
        from unittest.mock import patch
        from xingchi_accounts import AccountsError
        mail = FakeMail()
        with patch("xingchi_multi.mail_provider", return_value=mail), patch.object(
            self.book, "upsert", side_effect=AccountsError("Ошибка диска")
        ):
            with self.assertRaises(AccountsError):
                self.runner.register_many(1, mail_name="mailtm")
        self.assertEqual(len(list(self.root.glob("*.jsonl"))), 1)
        self.assertEqual(mail.created, 1)
        self.assertEqual(mail.purged, [])

    def test_register_failure_purges_and_keeps_going(self):
        from unittest.mock import patch
        mail = FakeMail()
        mail.codes = []
        api = self.runner.api
        api.settings["email_verify_enabled"] = False

        def timeout(email, password, captcha_token=None, verify_code=None):
            raise ApiError("Сетевая ошибка", uncertain=True)
        api.register = timeout
        with patch("xingchi_multi.mail_provider", return_value=mail):
            results = self.runner.register_many(2, mail_name="tinyhost",
                                                progress=lambda row: None)
        self.assertEqual([r["ok"] for r in results], [False, False])
        # Аккаунт сохранён на этапе registering — ящик нельзя удалять, иначе вход невозможен.
        self.assertEqual(mail.purged, [])
        self.assertEqual(self.runner.book.count(), 2)

    def test_register_failure_keeps_saved_box(self):
        from unittest.mock import patch
        mail = FakeMail()
        api = self.runner.api
        api.public_settings = lambda: (_ for _ in ()).throw(ApiError("HTTP 503"))
        with patch("xingchi_multi.mail_provider", return_value=mail):
            results = self.runner.register_many(2, mail_name="tinyhost",
                                                progress=lambda row: None)
        self.assertEqual([r["ok"] for r in results], [False, False])
        # Адрес сохраняется до запроса настроек (возможен сбой сети), поэтому ящик живёт.
        self.assertEqual(mail.purged, [])
        self.assertFalse(any(row["ok"] for row in results))

    def test_checkin_all_updates_book(self):
        self.book.upsert({"site": SITE, "email": "a@mail.test", "password": "pw",
                          "stage": "complete", "api_key": API_KEY,
                          "check_in": {}, "mailbox": {"provider": "tinyhost"}})
        results = self.runner.checkin_all(progress=lambda row: None)
        self.assertTrue(results[0]["ok"])
        self.assertTrue(results[0]["claimed_today"])
        self.assertTrue(self.book.find("a@mail.test")["check_in"]["claimed_today"])

    def test_checkin_failure_reports_error(self):
        self.book.upsert({"site": SITE, "email": "a@mail.test", "password": "pw",
                          "stage": "complete"})
        api = self.runner.api

        def boom(email, password, captcha_token=None):
            raise ApiError("HTTP 400", status=400)
        api.login = boom
        results = self.runner.checkin_all()
        self.assertFalse(results[0]["ok"])
        self.assertIn("400", results[0]["error"])


class ServiceSignatureTests(unittest.TestCase):
    def test_register_passes_verify_code(self):
        calls = []

        class FakeHttp:
            def request(self, method, url, body=None, token=None, raw=False):
                calls.append((method, url, body))
                return {"access_token": "a" * 32}

        Service(http=FakeHttp()).register("a@b.test", "pw", "cap", verify_code="123456")
        self.assertEqual(calls[0][2]["verify_code"], "123456")
        self.assertEqual(calls[0][2]["turnstile_token"], "cap")

    def test_bad_verify_code_rejected_locally(self):
        with self.assertRaises(ApiError):
            Service(http=object()).register("a@b.test", "pw", None, verify_code="12ab56")

    def test_check_email_posts_body(self):
        calls = []

        class FakeHttp:
            def request(self, method, url, body=None, token=None, raw=False):
                calls.append((url, body))
                return {}

        Service(http=FakeHttp()).check_email("a@b.test", "cap")
        self.assertTrue(calls[0][0].endswith("/auth/send-verify-code"))
        self.assertEqual(calls[0][1], {"email": "a@b.test", "turnstile_token": "cap"})


if __name__ == "__main__":
    unittest.main()
