"""Reports и durable lottery: fake API, настоящие потоки и временная SQLite."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import uuid
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_http import ApiError
from xingchi_jobs import JobManager, _ItemStore, _Runtime
from xingchi_repository import Repository, RepositoryError, encode

SITE = "https://xingchiapi.com"
KEY = "sk-fixture0123456789abcdefghijklmnop"
PASSWORD = "REPORT-PASSWORD-SECRET"
RESET = "2026-11-28T00:00:00+08:00"
SLOTS = ("stats", "dedicated", "welfare", "lottery", "blind_box", "keys", "key_usage")
STATS = {
    "total_requests": 83,
    "today_requests": 7,
    "total_tokens": 15200,
    "today_tokens": 950,
    "total_actual_cost": 2.4,
    "today_actual_cost": 0.21,
    "total_cost": 3.1,
    "today_cost": 0.3,
    "rpm": 2,
    "tpm": 245,
    "average_duration_ms": 198,
    "total_input_tokens": 10000,
    "total_output_tokens": 5200,
    "today_input_tokens": 600,
    "today_output_tokens": 350,
    "api_key_count": 1,
    "active_api_key_count": 1,
}
DEDICATED = {
    "enabled": True,
    "balance": 8.5,
    "spend_groups": [17],
    "week_end": RESET,
    "groups": [{"id": 17, "name": "fixture"}],
}
WELFARE = {
    "rebate": {
        "enabled": True,
        "spent": 1.2,
        "rebated": 0.1,
        "next_spend": 2,
        "next_rebate": 0.2,
        "reset_at": RESET,
        "tiers": [{"spend": 2, "rebate": 0.2}],
    }
}
BLIND = {
    "enabled": True,
    "available": 3,
    "total": 4,
    "used": 1,
    "reset_at": RESET,
    "wheel_chance": 0.1,
    "prizes": [{"id": 4, "name": "fixture"}],
    "recent_opens": [],
}


def saved(index: int = 0, **changes: Any) -> dict[str, Any]:
    return {
        "site": SITE,
        "email": f"report{index}@example.invalid",
        "password": PASSWORD,
        "stage": "complete",
        "api_key": KEY,
        "checkin_pending": False,
        **changes,
    }


class ReportingServer:
    """Только граница внешнего API; состояние jobs и repo остаётся настоящим."""

    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.records: dict[str, dict[str, Any]] = {}
        self.events: list[tuple[str, str]] = []
        self.failures: dict[str, list[Exception]] = {}
        self.callbacks: dict[str, Callable[[str], None]] = {}
        self.stats = deepcopy(STATS)
        self.status_overrides: dict[str, Any] = {}
        self.apply_draw = True
        self.apply_on_error = False
        self.pending_seen: list[dict[str, Any]] = []
        self.usage_ids: list[list[int]] = []
        self.usage_stats = {
            "7": {"today_actual_cost": 0.125, "total_actual_cost": 1.75}
        }

    def account(self, email: str) -> dict[str, Any]:
        return self.records.setdefault(
            email,
            {
                "claimed": True,
                "keys": [self.key()],
                "tickets": 0,
                "used": 0,
                "total": 0,
                "draws": [],
                "balance": 12.5,
            },
        )

    @staticmethod
    def key() -> dict[str, Any]:
        return {
            "id": 7,
            "key": KEY,
            "name": "zcode-primary",
            "group_id": 17,
            "status": "active",
        }

    def touch(self, name: str, email: str) -> None:
        self.events.append((name, email))
        callback = self.callbacks.pop(name, None)
        if callback:
            callback(email)
        errors = self.failures.get(name, [])
        if errors:
            raise errors.pop(0)

    def api(self) -> ReportingApi:
        return ReportingApi(self)

    def count(self, name: str, email: str | None = None) -> int:
        return sum(
            method == name and (email is None or account == email)
            for method, account in self.events
        )


class ReportingApi:
    def __init__(self, server: ReportingServer) -> None:
        self.server = server

    def _read(self, name: str, token: str) -> dict[str, Any]:
        if not token.startswith("BEARER-SECRET:"):
            raise AssertionError("Ожидался токен сессии, а не API key")
        email = token.removeprefix("BEARER-SECRET:")
        self.server.touch(name, email)
        return self.server.account(email)

    def public_settings(self) -> dict[str, bool]:
        return {
            "registration_enabled": True,
            "email_verify_enabled": False,
            "turnstile_enabled": False,
            "invitation_code_enabled": False,
        }

    def login(self, email: str, password: str, captcha_token: str | None = None) -> str:
        if password != PASSWORD:
            raise AssertionError("Изменён пароль сохранённого аккаунта")
        self.server.touch("login", email)
        self.server.account(email)
        return "BEARER-SECRET:" + email

    def register(
        self,
        email: str,
        password: str,
        captcha_token: str | None = None,
        verify_code: str | None = None,
    ) -> str:
        self.server.touch("register", email)
        self.server.account(email).update(claimed=False, keys=[])
        return "BEARER-SECRET:" + email

    def checkin_status(self, token: str) -> dict[str, Any]:
        row = self._read("checkin_status", token)
        return {"enabled": True, "claimed_today": row["claimed"]}

    def checkin(self, token: str) -> dict[str, Any]:
        self._read("checkin", token)["claimed"] = True
        return {"amount": 1}

    def groups(self, token: str) -> list[dict[str, Any]]:
        self._read("groups", token)
        return [{"id": 17, "name": "GPT公益"}]

    def keys(self, token: str) -> list[dict[str, Any]]:
        return deepcopy(self._read("keys", token)["keys"])

    def create_key(self, token: str, name: str, group_id: int) -> dict[str, Any]:
        row = self._read("create_key", token)
        row["keys"].append(self.server.key())
        return self.server.key()

    def models(self, key: str) -> list[str]:
        if key != KEY:
            raise AssertionError("Полный приватный ключ потерян")
        self.server.events.append(("models", ""))
        return ["fixture-model"]

    def me(self, token: str) -> dict[str, Any]:
        return {"balance": self._read("me", token)["balance"]}

    def dashboard_stats(self, token: str) -> dict[str, Any]:
        self._read("dashboard_stats", token)
        return deepcopy(self.server.stats)

    def dedicated_balance(self, token: str) -> dict[str, Any]:
        row = self._read("dedicated_balance", token)
        return {**deepcopy(DEDICATED), "balance": row["balance"] - 4}

    def welfare(self, token: str) -> dict[str, Any]:
        self._read("welfare", token)
        return deepcopy(WELFARE)

    def lottery_status(self, token: str) -> dict[str, Any]:
        row = self._read("lottery_status", token)
        return {
            "enabled": True,
            "available_tickets": row["tickets"],
            "available_blind_boxes": 3,
            "total_tickets": row["total"],
            "used_tickets": row["used"],
            "consume_per_ticket": 5,
            "consumed_toward_next": 1.2,
            "reset_at": RESET,
            "daily_limit": 0,
            "draws_today": row["used"],
            "prizes": [{"id": 1, "name": "fixture"}],
            "recent_draws": deepcopy(row["draws"]),
            **deepcopy(self.server.status_overrides),
        }

    def blind_box_status(self, token: str) -> dict[str, Any]:
        self._read("blind_box_status", token)
        return deepcopy(BLIND)

    def key_usage(self, token: str, ids: list[int]) -> dict[str, Any]:
        self._read("key_usage", token)
        self.server.usage_ids.append(list(ids))
        return {"stats": deepcopy(self.server.usage_stats)}

    def draw_lottery(self, token: str) -> dict[str, Any]:
        email = token.removeprefix("BEARER-SECRET:")
        pending = self.server.repo.find(email).get("lottery_pending")
        if not isinstance(pending, dict):
            raise AssertionError("До POST не сохранён durable pending")  # noqa: TRY004
        self.server.pending_seen.append(deepcopy(pending))
        errors = self.server.failures.get("draw_lottery", [])
        error = errors.pop(0) if errors else None
        self.server.events.append(("draw_lottery", email))
        row = self.server.account(email)
        if self.server.apply_draw and (error is None or self.server.apply_on_error):
            row["tickets"] -= 1
            row["used"] += 1
            row["balance"] += 0.5
            row["draws"].insert(0, {"id": f"draw-{row['used']}", "prize_id": 1})
        if error:
            raise error
        return {
            "id": f"draw-{row['used']}",
            "prize": {"id": 1, "name": "fixture", "amount": 0.5},
        }


class ReportingJobsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Repository(Path(self.tmp.name) / "reporting.sqlite3")
        self.server = ReportingServer(self.repo)
        self.manager = self.make_manager()

    def make_manager(self) -> JobManager:
        def no_mail(name: str) -> None:
            raise AssertionError("В reporting тестах mailbox запрещён")

        manager = JobManager(
            self.repo, api_factory=self.server.api, mail_factory=no_mail
        )
        self.addCleanup(manager.close)
        return manager

    def seed(self, index: int = 0, tickets: int = 0, **changes: Any) -> str:
        row = saved(index, **changes)
        self.repo.upsert(row)
        self.server.account(row["email"]).update(tickets=tickets, total=tickets)
        return row["email"]

    def finish(self, kind: str = "refresh", **kwargs: Any) -> dict[str, Any]:
        job = self.manager.start(kind, interval=0, **kwargs)
        return self.wait(job)

    def wait(self, job: str) -> dict[str, Any]:
        self.assertTrue(self.manager.wait(job, 25), "Задание не завершилось")
        return self.manager.status(job)

    def resume_register(self, index: int = 0, **changes: Any) -> dict[str, Any]:
        state = saved(index, stage="prepared", api_key=None, **changes)
        self.repo.upsert(state)
        job = uuid.uuid4().hex
        with self.repo._transaction(write=True) as connection:
            connection.execute(
                "INSERT INTO jobs(id,kind,status,total,params_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (
                    job,
                    "register",
                    "stopped",
                    1,
                    encode(
                        {
                            "workers": 1,
                            "interval": 0,
                            "max_attempts": 3,
                            "mail_name": "unused",
                            "key_name": "zcode-primary",
                            "group_name": "GPT公益",
                        }
                    ),
                    "2026-11-27T00:00:00+00:00",
                    "2026-11-27T00:00:00+00:00",
                ),
            )
            connection.execute(
                "INSERT INTO job_items(id,job_id,position,email,stage,state_json) VALUES(?,?,?,?,?,?)",
                (uuid.uuid4().hex, job, 0, state["email"], "prepared", encode(state)),
            )
        self.manager.resume(job)
        return self.wait(job)

    def assert_utc(self, value: str) -> None:
        self.assertEqual(
            datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset(),
            timedelta(0),
        )

    def test_refresh_aggregates_all_sources_without_losing_key_usage_units(
        self,
    ) -> None:
        email = self.seed()
        result = self.finish()
        self.assertEqual(result["done"], 1)
        row = self.repo.find(email)
        reports = row.get("reports")
        self.assertIsInstance(
            reports, dict, "Refresh должен собирать независимые report-слоты"
        )
        self.assertEqual(set(reports), set(SLOTS))
        self.assertEqual(reports["stats"]["data"], STATS)
        self.assertEqual(reports["dedicated"]["data"], DEDICATED)
        self.assertEqual(reports["welfare"]["data"], WELFARE)
        self.assertEqual(reports["blind_box"]["data"], BLIND)
        self.assertEqual(reports["keys"]["data"][0]["key"], KEY)
        self.assertEqual(
            reports["key_usage"]["data"]["stats"]["7"]["total_actual_cost"], 1.75
        )
        self.assertEqual(self.server.usage_ids, [[7]])
        for slot in reports.values():
            self.assertIsNone(slot["error"])
            self.assert_utc(slot["checked_at"])
            self.assert_utc(slot["attempted_at"])
        self.assert_utc(row["dashboard_checked_at"])
        self.assertIs(row["auto_lottery"], False)
        self.assertEqual(
            (self.server.count("checkin"), self.server.count("draw_lottery")), (0, 0)
        )

    def test_valid_partial_reports_replace_stale_snapshots_without_zero_fills(
        self,
    ) -> None:
        email = self.seed()
        self.server.stats = {"total_requests": 2}
        self.server.usage_stats = {"7": {"today_actual_cost": 0.25}}
        self.assertEqual(self.finish()["done"], 1)
        reports = self.repo.find(email)["reports"]
        self.assertEqual(reports["stats"]["data"], {"total_requests": 2})
        self.assertIsNone(reports["stats"]["error"])
        self.assertEqual(
            reports["key_usage"]["data"], {"stats": {"7": {"today_actual_cost": 0.25}}}
        )
        self.assertIsNone(reports["key_usage"]["error"])

    def test_lottery_refuses_before_post_when_status_has_no_reconcile_channel(
        self,
    ) -> None:
        email = self.seed(tickets=3)
        self.server.status_overrides = {
            "used_tickets": None,
            "reset_at": None,
            "recent_draws": None,
        }
        result = self.finish("lottery")
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 0)
        row = self.repo.find(email)
        self.assertIsNone(row["lottery_pending"])
        self.assertEqual(row["lottery_result"]["status"], "status_error")
        self.assertTrue(row["lottery_result"]["error"])

    def test_explicit_lottery_source_error_fails_the_item(self) -> None:
        email = self.seed(tickets=3)
        self.server.failures["lottery_status"] = [ApiError(PASSWORD, status=401)]
        result = self.finish("lottery")
        self.assertEqual((result["done"], result["failed"]), (0, 1))
        self.assertEqual(self.server.count("draw_lottery"), 0)
        self.assertTrue(self.repo.find(email)["lottery_result"]["error"])

    def test_reconcile_is_complete_after_checkpoint_or_done_write_failure(self) -> None:
        real_append, real_save = _ItemStore.append, _ItemStore.save
        for index, window in enumerate(("result_append", "done_save")):
            with self.subTest(window=window):
                email = self.seed(
                    index,
                    tickets=2,
                    lottery_pending={
                        "before": {
                            "available_tickets": 3,
                            "used_tickets": 0,
                            "total_tickets": 3,
                        },
                        "known_draw_ids": [],
                        "reset_at": RESET,
                        "started_at": "2026-11-27T00:00:00+00:00",
                        "beijing_day": "2026-11-27",
                    },
                )
                self.server.account(email).update(
                    used=1, total=3, draws=[{"id": "already-applied"}]
                )
                fault_seen = False

                def fail_append(
                    store: _ItemStore,
                    state: dict[str, Any],
                    *,
                    fault_window: str = window,
                ) -> None:
                    nonlocal fault_seen
                    if (
                        fault_window == "result_append"
                        and not fault_seen
                        and state.get("lottery_result", {}).get("status")
                        == "reconciled"
                    ):
                        fault_seen = True
                        raise RepositoryError("injected result checkpoint failure")
                    real_append(store, state)

                def fail_done(
                    store: _ItemStore,
                    state: dict[str, Any],
                    *,
                    done: bool = False,
                    fault_window: str = window,
                ) -> None:
                    nonlocal fault_seen
                    if (
                        fault_window == "done_save"
                        and done
                        and not fault_seen
                        and state.get("lottery_result", {}).get("status")
                        == "reconciled"
                    ):
                        fault_seen = True
                        raise RepositoryError("injected done checkpoint failure")
                    real_save(store, state, done=done)

                with (
                    patch.object(_ItemStore, "append", fail_append),
                    patch.object(_ItemStore, "save", fail_done),
                ):
                    job = self.manager.start("lottery", emails=[email], interval=0)
                    self.wait(job)
                self.assertTrue(fault_seen)
                self.manager.close()
                self.repo = Repository(self.repo.path)
                self.server.repo = self.repo
                self.manager = self.make_manager()
                self.manager.resume(job)
                self.assertEqual(self.wait(job)["done"], 1)
                self.assertEqual(self.server.count("draw_lottery"), 0)
                self.assertEqual(
                    self.repo.find(email)["lottery_result"]["status"], "reconciled"
                )
                self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
                self.assertEqual(self.server.count("draw_lottery", email), 2)
                self.server.events.clear()

    def test_uncertain_draw_proved_by_get_stays_complete_after_done_failure(
        self,
    ) -> None:
        email = self.seed(tickets=3)
        self.server.failures["draw_lottery"] = [ApiError("timeout", uncertain=True)]
        self.server.apply_on_error = True
        real_save = _ItemStore.save
        fault_seen = False

        def fail_done(
            store: _ItemStore, state: dict[str, Any], *, done: bool = False
        ) -> None:
            nonlocal fault_seen
            if (
                done
                and not fault_seen
                and state.get("lottery_result", {}).get("status") == "reconciled"
            ):
                fault_seen = True
                raise RepositoryError(
                    "injected done checkpoint failure after uncertain draw"
                )
            real_save(store, state, done=done)

        with patch.object(_ItemStore, "save", fail_done):
            job = self.manager.start("lottery", emails=[email], interval=0)
            self.wait(job)
        self.assertTrue(fault_seen)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertIsNone(self.repo.find(email)["lottery_pending"])
        self.manager.close()
        self.repo = Repository(self.repo.path)
        self.server.repo = self.repo
        self.manager = self.make_manager()
        self.manager.resume(job)
        self.assertEqual(self.wait(job)["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertEqual(
            self.repo.find(email)["lottery_result"]["status"], "reconciled"
        )
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 3)

    def test_completed_item_survives_another_jobs_reconciliation_marker(self) -> None:
        email = self.seed(tickets=4)
        self.server.apply_on_error = True
        real_save = _ItemStore.save
        fault_seen = False

        def fail_done(
            store: _ItemStore, state: dict[str, Any], *, done: bool = False
        ) -> None:
            nonlocal fault_seen
            if (
                done
                and not fault_seen
                and state.get("lottery_result", {}).get("status") == "reconciled"
            ):
                fault_seen = True
                raise RepositoryError("injected done failure before cross-job run")
            real_save(store, state, done=done)

        self.server.failures["draw_lottery"] = [ApiError("timeout A", uncertain=True)]
        with patch.object(_ItemStore, "save", fail_done):
            first = self.manager.start("lottery", emails=[email], interval=0)
            self.wait(first)
        self.assertTrue(fault_seen)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.server.failures["draw_lottery"] = [ApiError("timeout B", uncertain=True)]
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 2)
        self.manager.close()
        self.repo = Repository(self.repo.path)
        self.server.repo = self.repo
        self.manager = self.make_manager()
        self.manager.resume(first)
        self.assertEqual(self.wait(first)["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 2)
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 4)

    def test_other_job_reconciliation_durably_completes_the_pending_origin(
        self,
    ) -> None:
        email = self.seed(tickets=3)
        self.server.apply_on_error = True
        self.server.failures["draw_lottery"] = [ApiError("timeout A", uncertain=True)]
        self.server.status_overrides = {"used_tickets": 0, "recent_draws": []}
        first = self.manager.start("lottery", emails=[email], interval=0)
        self.assertEqual(self.wait(first)["waiting"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertIsInstance(self.repo.find(email)["lottery_pending"], dict)
        self.server.status_overrides.clear()
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertIsNone(self.repo.find(email)["lottery_pending"])
        self.manager.close()
        self.repo = Repository(self.repo.path)
        self.server.repo = self.repo
        self.manager = self.make_manager()
        self.manager.resume(first)
        self.assertEqual(self.wait(first)["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 3)

    def test_cross_job_resolution_rolls_back_with_account_pending(self) -> None:
        email = self.seed(tickets=3)
        self.server.apply_on_error = True
        self.server.failures["draw_lottery"] = [ApiError("timeout A", uncertain=True)]
        self.server.status_overrides = {"used_tickets": 0, "recent_draws": []}
        first = self.manager.start("lottery", emails=[email], interval=0)
        self.assertEqual(self.wait(first)["waiting"], 1)
        pending = deepcopy(self.repo.find(email)["lottery_pending"])
        self.server.status_overrides.clear()
        real_resolve = _ItemStore._resolve_lottery_origin
        fault_seen = False

        def fail_after_origin_write(
            store: _ItemStore, connection: Any, state: dict[str, Any]
        ) -> None:
            nonlocal fault_seen
            real_resolve(store, connection, state)
            if not fault_seen and state.get("lottery_resolution"):
                fault_seen = True
                raise RepositoryError(
                    "injected rollback after origin checkpoint update"
                )

        with patch.object(
            _ItemStore, "_resolve_lottery_origin", fail_after_origin_write
        ):
            self.finish("lottery", emails=[email])
        self.assertTrue(fault_seen)
        self.assertEqual(self.repo.find(email)["lottery_pending"], pending)
        with self.repo._transaction() as connection:
            raw = connection.execute(
                "SELECT state_json,id FROM job_items WHERE job_id=?", (first,)
            ).fetchone()
        checkpoint = self.repo._decode(raw["state_json"])
        self.assertEqual(checkpoint["lottery_pending"], pending)
        self.assertNotEqual(checkpoint.get("lottery_completed_item"), raw["id"])
        self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
        self.manager.resume(first)
        self.assertEqual(self.wait(first)["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)

    def test_auto_lottery_rechecks_preference_after_wait_gate(self) -> None:
        email = self.seed(tickets=2, auto_lottery=True)
        blocked, release = threading.Event(), threading.Event()
        real_gate = _Runtime.wait_gate

        def wait_before_dispatch(runtime: _Runtime, *, reserve: bool = True) -> None:
            real_gate(runtime, reserve=reserve)
            if reserve and self.repo.find(email).get("lottery_pending") is not None:
                blocked.set()
                if not release.wait(5):
                    raise AssertionError("Тест не освободил gate")

        with patch.object(_Runtime, "wait_gate", wait_before_dispatch):
            job = self.manager.start("refresh", interval=0)
            try:
                self.assertTrue(blocked.wait(5), "POST не дошёл до gate")
                self.repo.update(email, auto_lottery=False)
            finally:
                release.set()
            self.assertEqual(self.wait(job)["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 0)
        row = self.repo.find(email)
        self.assertIsNone(row["lottery_pending"])
        self.assertIs(row["auto_lottery"], False)
        self.assertEqual(row["lottery_result"]["status"], "preference_disabled")

    def test_partial_failure_retains_successful_data_and_timestamp_and_recovers(
        self,
    ) -> None:
        old = {
            "data": {"total_requests": 19},
            "checked_at": "2026-11-20T01:02:03+00:00",
            "attempted_at": "2026-11-20T01:02:03+00:00",
            "error": None,
        }
        email = self.seed(reports={"stats": old})
        self.server.failures["dashboard_stats"] = [
            RuntimeError(PASSWORD + KEY + "BEARER-SECRET:leak")
        ]
        self.assertEqual(self.finish()["done"], 1)
        reports = self.repo.find(email).get("reports", {})
        self.assertIn(
            "key_usage", reports, "Сбой stats не должен останавливать следующие GET"
        )
        self.assertEqual(reports["stats"]["data"], {"total_requests": 19})
        self.assertEqual(reports["stats"]["checked_at"], old["checked_at"])
        self.assertNotEqual(reports["stats"]["attempted_at"], old["attempted_at"])
        self.assertTrue(reports["stats"]["error"])
        serialized = json.dumps(reports)
        self.assertNotIn(PASSWORD, serialized)
        self.assertNotIn("BEARER-SECRET", serialized)
        self.assertEqual(self.finish()["done"], 1)
        self.assertEqual(self.repo.find(email)["reports"]["stats"]["data"], STATS)
        self.assertIsNone(self.repo.find(email)["reports"]["stats"]["error"])

    def test_missing_optional_methods_are_explicit_unknowns_not_zero(self) -> None:
        email = self.seed()
        real = self.server.api()

        class LegacyApi:
            login = real.login
            me = real.me
            checkin_status = real.checkin_status
            keys = real.keys

        self.manager.api_factory = LegacyApi
        self.assertEqual(self.finish()["done"], 1)
        reports = self.repo.find(email).get("reports", {})
        self.assertEqual(set(reports), set(SLOTS))
        for name in (
            "stats",
            "dedicated",
            "welfare",
            "lottery",
            "blind_box",
            "key_usage",
        ):
            self.assertIsNone(reports[name]["data"])
            self.assertIsNone(reports[name]["checked_at"])
            self.assertTrue(reports[name]["error"])

    def test_register_pipeline_keeps_single_checkin_key_and_session(self) -> None:
        result = self.resume_register()
        self.assertEqual(result["done"], 1)
        row = self.repo.find("report0@example.invalid")
        self.assertIn("reports", row)
        self.assertEqual(
            (row["stage"], row["api_key"], row["models"]),
            ("complete", KEY, ["fixture-model"]),
        )
        self.assertEqual(
            (
                self.server.count("register"),
                self.server.count("checkin"),
                self.server.count("create_key"),
                self.server.count("login"),
            ),
            (1, 1, 1, 0),
        )
        self.assertEqual(self.server.count("dashboard_stats"), 1)

    def test_one_click_checkin_updates_every_saved_account_exactly_once(self) -> None:
        emails = [self.seed(index) for index in range(3)]
        for email in emails:
            self.server.account(email)["claimed"] = False
        self.assertEqual(self.finish("checkin", workers=1)["done"], 3)
        for email in emails:
            row = self.repo.find(email)
            self.assertIn("reports", row)
            self.assertTrue(row["check_in"]["claimed_today"])
            self.assertEqual(
                (
                    self.server.count("checkin", email),
                    self.server.count("login", email),
                ),
                (1, 1),
            )

    def test_auto_lottery_requires_exact_true_and_fresh_enabled_ticket_status(
        self,
    ) -> None:
        for preference in (False, None, 1, "true"):
            with self.subTest(preference=preference):
                email = self.seed(tickets=2, auto_lottery=preference)
                self.assertEqual(self.finish()["done"], 1)
                self.assertEqual(self.server.count("draw_lottery"), 0)
                self.assertEqual(
                    self.repo.find(email)["reports"]["lottery"]["data"][
                        "available_tickets"
                    ],
                    2,
                )
        self.repo.update(email, auto_lottery=True)
        self.assertEqual(self.finish()["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 2)
        row = self.repo.find(email)
        self.assertEqual(row["reports"]["lottery"]["data"]["available_tickets"], 0)
        self.assertEqual(row["balance"], 13.5)
        self.assertEqual(row["reports"]["dedicated"]["data"]["balance"], 9.5)
        self.assertGreaterEqual(self.server.count("blind_box_status"), 3)

    def test_explicit_lottery_ignores_preference_and_targets_selected_accounts(
        self,
    ) -> None:
        first = self.seed(0, tickets=2)
        other = self.seed(1, tickets=5)
        result = self.finish("lottery", emails=[first])
        self.assertEqual((result["total"], result["done"]), (1, 1))
        self.assertEqual(
            (
                self.server.count("draw_lottery", first),
                self.server.count("draw_lottery", other),
            ),
            (2, 0),
        )
        row = self.repo.find(first)
        self.assertIsNone(row["lottery_pending"])
        self.assertEqual(row["lottery_result"]["draws"], 2)
        self.assertEqual(row["lottery_result"]["status"], "exhausted")
        self.assertEqual(row["lottery_last_draw"]["data"]["id"], "draw-2")
        self.assertIs(row["auto_lottery"], False)
        self.assertEqual(self.server.count("checkin"), 0)
        self.assertEqual(len(self.server.pending_seen), 2)
        pending = self.server.pending_seen[0]
        self.assertEqual(pending["before"]["used_tickets"], 0)
        self.assertEqual(pending["reset_at"], RESET)
        self.assert_utc(pending["started_at"])
        self.assertRegex(pending["beijing_day"], r"^\d{4}-\d{2}-\d{2}$")

    def test_checkin_and_register_collect_rewards_then_auto_draw_without_rechecking_in(
        self,
    ) -> None:
        email = self.seed(0, tickets=1, auto_lottery=True)
        self.server.account(email)["claimed"] = False
        self.assertEqual(self.finish("checkin")["done"], 1)
        self.assertEqual(
            (self.server.count("checkin"), self.server.count("draw_lottery")), (1, 1)
        )
        email2 = "report1@example.invalid"
        self.server.account(email2).update(tickets=1, total=1)
        self.assertEqual(self.resume_register(1, auto_lottery=True)["done"], 1)
        self.assertEqual(
            (
                self.server.count("checkin", email2),
                self.server.count("draw_lottery", email2),
            ),
            (1, 1),
        )

    def test_zero_disabled_and_malformed_counts_never_post(self) -> None:
        email = self.seed(auto_lottery=True)
        self.assertEqual(self.finish("lottery")["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 0)
        self.server.account(email).update(tickets=2, total=2)
        for override in (
            {"enabled": False},
            {"available_tickets": True},
            {"available_tickets": "2"},
            {"available_tickets": -1},
            {"enabled": "true"},
        ):
            with self.subTest(override=override):
                self.server.status_overrides = override
                self.finish("lottery")
                self.assertEqual(self.server.count("draw_lottery"), 0)

    def test_daily_limit_and_remaining_today_bound_draws_without_treating_zero_as_disabled(
        self,
    ) -> None:
        email = self.seed(tickets=5, auto_lottery=True)
        self.server.status_overrides = {"daily_limit": 1}
        self.assertEqual(self.finish("lottery")["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertEqual(
            self.repo.find(email)["lottery_result"]["status"], "daily_limit"
        )
        self.server.status_overrides = {"daily_limit": 0, "remaining_today": 0}
        self.assertEqual(self.finish("lottery")["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.server.status_overrides = {"daily_limit": 0}
        self.assertEqual(self.finish("lottery")["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 5)

    def test_confirmed_server_rejections_stop_without_retry_and_leave_visible_reason(
        self,
    ) -> None:
        email = self.seed(tickets=3)
        for code in ("NO_TICKET", "DAILY_LIMIT", "BUSY"):
            with self.subTest(code=code):
                self.server.failures["draw_lottery"] = [
                    ApiError(PASSWORD, code=code, uncertain=False)
                ]
                before = self.server.count("draw_lottery")
                result = self.finish("lottery", max_attempts=3)
                self.assertEqual(result["done"], 1)
                self.assertEqual(self.server.count("draw_lottery") - before, 1)
                row = self.repo.find(email)
                self.assertIsNone(row["lottery_pending"])
                self.assertEqual(row["lottery_result"]["status"], code.lower())
                self.assertTrue(row["lottery_result"]["error"])
                self.assertNotIn(PASSWORD, row["lottery_result"]["error"])

    def test_uncertain_post_survives_new_manager_resume_and_new_job_without_retry(
        self,
    ) -> None:
        email = self.seed(tickets=3)
        self.server.failures["draw_lottery"] = [
            ApiError(PASSWORD + KEY + "BEARER-SECRET", uncertain=True)
        ]
        job = self.manager.start("lottery", interval=0, max_attempts=3)
        self.assertEqual(self.wait(job)["waiting"], 1)
        pending = self.repo.find(email)["lottery_pending"]
        self.assertIsInstance(pending, dict)
        self.manager.close()
        self.repo = Repository(self.repo.path)
        self.server.repo = self.repo
        self.manager = self.make_manager()
        self.manager.resume(job)
        self.assertEqual(self.wait(job)["waiting"], 1)
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        row = self.repo.find(email)
        self.assertEqual(row["lottery_pending"], pending)
        errors = json.dumps([self.manager.jobs(), row["lottery_result"]])
        for secret in (PASSWORD, KEY, "BEARER-SECRET"):
            self.assertNotIn(secret, errors)

    def test_uncertain_busy_is_not_a_confirmed_refusal(self) -> None:
        email = self.seed(tickets=2)
        self.server.failures["draw_lottery"] = [
            ApiError("busy", code="BUSY", uncertain=True)
        ]
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertIsInstance(self.repo.find(email)["lottery_pending"], dict)
        self.assertEqual(self.server.count("draw_lottery"), 1)

    def test_post_receipt_and_available_balance_drop_alone_cannot_clear_pending(
        self,
    ) -> None:
        email = self.seed(tickets=2)
        self.server.apply_draw = False

        def balance_drop(account: str) -> None:
            self.server.account(account).update(tickets=1, balance=13)

        self.server.callbacks["me"] = balance_drop
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertIsInstance(self.repo.find(email)["lottery_pending"], dict)
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)

    def test_pending_reconciles_by_same_window_counter_or_new_draw_id_and_only_gets(
        self,
    ) -> None:
        for index, status in enumerate(
            ({"used": 2, "draws": []}, {"used": 1, "draws": [{"id": "new-proof"}]})
        ):
            with self.subTest(status=status):
                email = self.seed(
                    index,
                    tickets=4,
                    lottery_pending={
                        "before": {
                            "available_tickets": 5,
                            "used_tickets": 1,
                            "total_tickets": 6,
                        },
                        "known_draw_ids": ["old-proof"],
                        "reset_at": RESET,
                        "started_at": "2026-11-27T00:00:00+00:00",
                        "beijing_day": "2026-11-27",
                    },
                )
                self.server.account(email).update(**status)
                self.assertEqual(self.finish("lottery", emails=[email])["done"], 1)
                self.assertIsNone(self.repo.find(email)["lottery_pending"])
                self.assertEqual(
                    self.repo.find(email)["lottery_result"]["status"], "reconciled"
                )
        self.assertEqual(self.server.count("draw_lottery"), 0)

    def test_incomplete_draw_history_never_proves_an_uncertain_post(self) -> None:
        email = self.seed(tickets=2)
        self.server.account(email)["draws"] = [{}]
        self.server.failures["draw_lottery"] = [ApiError("timeout", uncertain=True)]

        def install_history_correction(account: str) -> None:
            self.server.callbacks["me"] = lambda current: self.server.account(
                current
            ).update(draws=[{"id": "preexisting-draw"}])

        self.server.callbacks["lottery_status"] = install_history_correction
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        row = self.repo.find(email)
        self.assertIsInstance(row["lottery_pending"], dict)
        self.assertIsNone(row["lottery_pending"]["known_draw_ids"])
        self.assertEqual(self.server.count("draw_lottery"), 1)
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 1)

    def test_reconciled_pending_does_not_relabel_an_older_prize(self) -> None:
        email = self.seed(
            tickets=4,
            lottery_pending={
                "before": {
                    "available_tickets": 5,
                    "used_tickets": 1,
                    "total_tickets": 6,
                },
                "known_draw_ids": ["old-proof"],
                "reset_at": RESET,
                "started_at": "2026-11-27T01:00:00+00:00",
                "beijing_day": "2026-11-27",
            },
            lottery_last_draw={
                "data": {"id": "old-proof", "prize": {"amount": 100}},
                "checked_at": "2026-11-27T00:00:00+00:00",
                "reconciled": False,
            },
        )
        self.server.account(email)["used"] = 2
        self.assertEqual(self.finish("lottery")["done"], 1)
        row = self.repo.find(email)
        self.assertIsNone(row["lottery_pending"])
        self.assertIsNone(row["lottery_last_draw"]["data"])
        self.assertIs(row["lottery_last_draw"]["reconciled"], True)
        self.assertEqual(self.server.count("draw_lottery"), 0)

    def test_counter_from_different_reset_window_does_not_confirm_old_pending(
        self,
    ) -> None:
        email = self.seed(
            tickets=4,
            lottery_pending={
                "before": {
                    "available_tickets": 5,
                    "used_tickets": 1,
                    "total_tickets": 6,
                },
                "known_draw_ids": [],
                "reset_at": "2026-11-20T00:00:00+08:00",
                "started_at": "2026-11-19T00:00:00+00:00",
                "beijing_day": "2026-11-19",
            },
        )
        self.server.account(email)["used"] = 3
        self.assertEqual(self.finish("lottery")["waiting"], 1)
        self.assertIsInstance(self.repo.find(email)["lottery_pending"], dict)
        self.assertEqual(self.server.count("draw_lottery"), 0)

    def test_stale_report_after_status_failure_never_authorizes_draw(self) -> None:
        email = self.seed(tickets=2, auto_lottery=True)
        self.assertEqual(self.finish()["done"], 1)
        self.server.account(email).update(tickets=2, total=4)
        self.server.failures["lottery_status"] = [ApiError("неизвестен " + PASSWORD)]
        self.assertEqual(self.finish()["done"], 1)
        self.assertEqual(self.server.count("draw_lottery"), 2)
        self.assertTrue(self.repo.find(email)["reports"]["lottery"]["error"])

    def test_checkpoint_does_not_overwrite_preference_changed_during_read(self) -> None:
        email = self.seed(tickets=2, auto_lottery=True)
        self.server.callbacks["dashboard_stats"] = lambda account: self.repo.update(
            account, auto_lottery=False
        )
        self.assertEqual(self.finish()["done"], 1)
        self.assertIs(self.repo.find(email)["auto_lottery"], False)
        self.assertEqual(self.server.count("draw_lottery"), 0)
        self.server.callbacks["dashboard_stats"] = lambda account: self.repo.update(
            account, auto_lottery=True
        )
        self.assertEqual(self.finish()["done"], 1)
        self.assertIs(self.repo.find(email)["auto_lottery"], True)
        self.assertEqual(self.server.count("draw_lottery"), 2)

    def test_draw_cap_survives_stop_and_new_manager_resume(self) -> None:
        first = self.seed(0, tickets=100)
        second = self.seed(1, tickets=5)

        def stop_after_ninety_nine(account: str) -> None:
            if self.server.account(first)["used"] < 99:
                self.server.callbacks["me"] = stop_after_ninety_nine
                return
            with self.repo._transaction() as connection:
                row = connection.execute(
                    "SELECT id FROM jobs ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
            self.manager.stop(row[0])

        self.server.callbacks["me"] = stop_after_ninety_nine
        job = self.manager.start("lottery", workers=1, interval=0)
        self.assertEqual(self.wait(job)["status"], "stopped")
        self.assertEqual(self.server.count("draw_lottery"), 99)
        self.assertIsInstance(self.repo.find(first)["lottery_pending"], dict)
        self.manager.close()
        self.repo = Repository(self.repo.path)
        self.server.repo = self.repo
        self.manager = self.make_manager()
        self.manager.resume(job)
        self.assertEqual(self.wait(job)["done"], 2)
        self.assertEqual(self.server.count("draw_lottery"), 100)
        self.assertEqual(
            self.repo.find(second)["lottery_result"]["status"], "limit_reached"
        )
        with self.repo._transaction() as connection:
            params = json.loads(
                connection.execute(
                    "SELECT params_json FROM jobs WHERE id=?", (job,)
                ).fetchone()[0]
            )
        self.assertEqual(params["lottery_attempts"], 100)

    def test_hundred_draw_cap_is_shared_by_accounts_and_leftovers_are_explicit(
        self,
    ) -> None:
        first = self.seed(0, tickets=60)
        second = self.seed(1, tickets=60)
        result = self.finish("lottery", workers=1)
        self.assertEqual(result["done"], 2)
        self.assertEqual(self.server.count("draw_lottery"), 100)
        rows = [self.repo.find(email) for email in (first, second)]
        limited = [
            row for row in rows if row["lottery_result"]["status"] == "limit_reached"
        ]
        self.assertEqual(len(limited), 1)
        self.assertTrue(limited[0]["lottery_result"]["message"])
        self.assertEqual(
            sum(row["reports"]["lottery"]["data"]["available_tickets"] for row in rows),
            20,
        )


if __name__ == "__main__":
    unittest.main()
