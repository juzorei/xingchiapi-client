from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "E:/projects/test/xingchiapi-client")

from xingchi_accounts import AccountBook, AccountsError


SITE = "https://xingchiapi.com"
API_KEY = "sk-0123456789abcdefghijklmnop"


def state(email="a@mail.test", **extra):
    base = {
        "site": SITE, "email": email, "password": "pw-fixture", "stage": "complete",
        "api_key": API_KEY, "api_key_name": "zcode-primary", "api_group": "GPT公益",
        "api_base_url": "https://api.xingchiapi.com/v1", "check_in": {},
        "mailbox": {"provider": "tinyhost", "local": "abc", "domain": "mail.test",
                    "address": email, "secret": "drop-me"},
        "access_token": "drop-me",
    }
    base.update(extra)
    return base


class AccountBookTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "data" / "accounts.json"
        self.book = AccountBook(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_upsert_and_find_case_insensitive(self):
        self.book.upsert(state())
        self.assertIsNotNone(self.book.find("A@MAIL.TEST"))
        self.assertEqual(self.book.count(), 1)

    def test_secrets_outside_schema_are_trimmed(self):
        row = self.book.upsert(state())
        self.assertNotIn("access_token", row)
        self.assertNotIn("secret", row["mailbox"])
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("drop-me", raw)

    def test_upsert_merge_keeps_key(self):
        self.book.upsert(state())
        self.book.upsert({"site": SITE, "email": "a@mail.test", "stage": "checked_in",
                          "check_in": {"claimed_today": True}})
        row = self.book.find("a@mail.test")
        self.assertEqual(row["api_key"], API_KEY)
        self.assertEqual(row["stage"], "checked_in")

    def test_preserves_verification_checkpoint_and_status_dates(self):
        checkpoint = {"requested_at": 1795737600.0, "baseline": ["message-before"]}
        row = self.book.upsert(state(
            email_verification=checkpoint, check_in_checked_at="2026-11-27T00:00:00Z",
            check_in_date="2026-11-27", checkin_pending_date="2026-11-27",
            balance=12.5, balance_checked_at="2026-11-27T00:00:00Z"))
        self.assertEqual(row.get("email_verification"), checkpoint)
        self.assertEqual(row.get("checkin_pending_date"), "2026-11-27")
        self.assertEqual(row.get("balance"), 12.5)

    def test_site_change_rejected(self):
        self.book.upsert(state())
        with self.assertRaises(AccountsError):
            self.book.upsert(state(site="https://other.example"))

    def test_duplicate_email_rejected(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"version": 1, "accounts": [state(), state()]}),
                             encoding="utf-8")
        with self.assertRaises(AccountsError):
            self.book.accounts()

    def test_remove(self):
        self.book.upsert(state())
        self.assertTrue(self.book.remove("A@mail.test"))
        self.assertFalse(self.book.remove("a@mail.test"))

    def test_update_existing(self):
        self.book.upsert(state())
        row = self.book.update("a@mail.test", stage="complete", check_in={"x": 1})
        self.assertEqual(row["check_in"], {"x": 1})

    def test_lock_excludes_second_holder(self):
        with self.book.locked():
            with self.assertRaises(AccountsError):
                with self.book.locked():
                    pass
        with self.book.locked():
            pass

    def test_backup_created(self):
        self.book.upsert(state())
        self.book.upsert(state(stage="checked_in"))
        backups = list(self.path.parent.glob("accounts.json.*.bak"))
        self.assertEqual(len(backups), 1)

    def test_legacy_import_from_jsonl(self):
        legacy = Path(self.dir.name) / "account.jsonl"
        legacy.write_text(
            json.dumps(state("old@mail.test", stage="checked_in")) + "\n", encoding="utf-8"
        )
        self.assertEqual(AccountBook.latest_legacy(legacy)["email"], "old@mail.test")
        self.book.import_legacy_jsonl(legacy)
        self.assertIsNotNone(self.book.find("old@mail.test"))

    def test_latest_legacy_missing_file(self):
        self.assertIsNone(AccountBook.latest_legacy(Path(self.dir.name) / "none.jsonl"))


if __name__ == "__main__":
    unittest.main()
