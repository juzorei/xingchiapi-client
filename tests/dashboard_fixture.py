"""Локальный GUI-стенд: только синтетические данные, никаких внешних запросов.

Запуск: py -3.12 -X utf8 tests/dashboard_fixture.py
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_dashboard import create_server
from xingchi_jobs import JobManager
from xingchi_repository import Repository


class Mail:
    def new_mailbox(self, domains=None):
        return {"provider": "mailtm", "address": f"fixture-{secrets.token_hex(5)}@example.invalid",
                "password": "synthetic-mail-password"}

    def snapshot(self, box):
        return set()

    def wait_code(self, box, **kwargs):
        return "852741"


class Api:
    lock = threading.RLock()
    users = {}

    def public_settings(self):
        return {"registration_enabled": True, "email_verify_enabled": False,
                "invitation_code_enabled": False, "turnstile_enabled": False}

    def register(self, email, password, captcha_token=None, verify_code=None):
        time.sleep(0.1)
        with self.lock:
            self.users.setdefault(email, {"claimed": False, "balance": 10.0, "keys": []})
        return email

    def login(self, email, password, captcha_token=None):
        time.sleep(0.05)
        with self.lock:
            self.users.setdefault(email, {"claimed": False, "balance": 10.0, "keys": []})
        return email

    def checkin_status(self, token):
        with self.lock:
            return {"enabled": True, "claimed_today": self.users[token]["claimed"]}

    def checkin(self, token):
        with self.lock:
            self.users[token]["claimed"] = True
            self.users[token]["balance"] += 1.0
        return {"status": self.checkin_status(token), "amount": 1.0}

    def groups(self, token):
        return [{"id": 17, "name": "GPT公益"}]

    def keys(self, token):
        with self.lock:
            return list(self.users[token]["keys"])

    def create_key(self, token, name, group_id, quota=None):
        row = {"id": 1, "name": name, "group_id": group_id, "status": "active",
               "key": "sk-fixture-" + secrets.token_hex(20)}
        if quota is not None:
            row["quota"] = quota
        with self.lock:
            self.users[token]["keys"].append(row)
        return row

    def models(self, api_key):
        return ["fixture-model"]

    def me(self, token):
        with self.lock:
            return {"balance": self.users[token]["balance"]}

    def dashboard_stats(self, token):
        rows = self._usage_rows(token)
        return {"total_api_keys": len(self.keys(token)), "active_api_keys": 1,
                "total_requests": len(rows), "today_requests": 3,
                "total_tokens": sum(row["input_tokens"] + row["output_tokens"] for row in rows),
                "total_actual_cost": sum(row["actual_cost"] for row in rows),
                "today_actual_cost": 0.0345, "rpm": 2, "tpm": 640,
                "average_duration_ms": 823.0}

    def dedicated_balance(self, token):
        return {"enabled": True, "balance": 250.0, "spend_groups": ["Dedicated"],
                "week_end": "2026-11-30T00:00:00+08:00", "groups": [
                    {"group_id": 17, "group_name": "GPT公益", "per": 15000.0,
                     "amount": 5000.0, "spent": 4600.0, "next_at": 15000.0, "granted": 0.0}]}

    def welfare(self, token):
        return {"rebate": {"enabled": True, "spent": 1250.0, "rebated": 900.0,
                           "next_spend": 2400.0, "next_rebate": 1600.0,
                           "reset_at": "2026-11-28T00:00:00+08:00",
                           "tiers": [{"spend": 600, "rebate": 300},
                                     {"spend": 1200, "rebate": 600},
                                     {"spend": 2400, "rebate": 1600}]}}

    def lottery_status(self, token):
        with self.lock:
            user = self.users[token]
            return {"enabled": True, "available_tickets": user.get("tickets", 0),
                    "available_blind_boxes": user.get("boxes", 0), "total_tickets": 3,
                    "used_tickets": user.get("draws", 0), "draws_today": user.get("draws", 0),
                    "daily_limit": 10, "consume_per_ticket": 500.0,
                    "consumed_toward_next": 160.0, "reset_at": "2026-11-30T00:00:00+08:00",
                    "prizes": [{"kind": "balance", "amount": 2.0, "label": "Баланс +2"}],
                    "recent_draws": deepcopy(user.get("recent_draws", []))}

    def blind_box_status(self, token):
        with self.lock:
            available = self.users[token].get("boxes", 0)
        return {"enabled": True, "available": available, "total": available, "used": 0,
                "wheel_chance": 0.2, "reset_at": "2026-11-30T00:00:00+08:00",
                "prizes": [{"kind": "balance", "amount": 5.0, "label": "Баланс +5", "weight": 10}],
                "recent_opens": []}

    def draw_lottery(self, token):
        with self.lock:
            user = self.users[token]
            if user.get("tickets", 0) < 1:
                from xingchi_http import ApiError
                raise ApiError("Нет билетов.", status=409, code="LOTTERY_NO_TICKET")
            user["tickets"] -= 1
            user["draws"] = user.get("draws", 0) + 1
            user["balance"] += 2.0
            user.setdefault("recent_draws", []).append({"id": user["draws"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "prize_kind": "balance", "prize_amount": 2.0})
            return {"prize_index": 0, "prize_kind": "balance", "prize_amount": 2.0,
                    "available_tickets": user["tickets"], "available_blind_boxes": user.get("boxes", 0),
                    "draws_today": user["draws"], "remaining_today": 10 - user["draws"]}

    def key_usage(self, token, api_key_ids):
        rows = self._usage_rows(token)
        return {"stats": {str(key_id): {
            "today_actual_cost": 0.0345 if key_id == 1 else 0.0,
            "total_actual_cost": sum(row["actual_cost"] for row in rows if row["api_key_id"] == key_id),
        } for key_id in api_key_ids}}

    def _usage_rows(self, token, **params):
        today = datetime.now(timezone.utc).date()
        result = []
        for index in range(1, 42):
            key_id = 1 if index % 3 else 2
            day = today - timedelta(days=(index - 1) % 7)
            row = {"id": index, "created_at": f"{day.isoformat()}T12:30:00Z", "api_key_id": key_id,
                   "api_key": {"id": key_id, "name": "Основной" if key_id == 1 else "Архивный"},
                   "group": {"id": 17, "name": "GPT公益"}, "model": "fixture-large" if index % 2 else "fixture-fast",
                   "input_tokens": 300 + index * 5, "output_tokens": 80 + index,
                   "cache_read_tokens": 100 if index % 2 else 0, "cache_creation_tokens": 0,
                   "actual_cost": round(0.001 * index, 4), "total_cost": round(0.002 * index, 4),
                   "duration_ms": 700 + index * 6, "first_token_ms": 120 + index,
                   "request_type": "stream" if index % 2 else "sync", "stream": bool(index % 2),
                   "billing_type": 0, "billing_mode": "token", "rate_multiplier": 1.0,
                   "inbound_endpoint": "/v1/chat/completions", "reasoning_effort": "medium",
                   "ip_address": "192.0.2.15", "user_agent": "Synthetic fixture"}
            if params.get("start_date", day.isoformat()) > day.isoformat() or params.get("end_date", day.isoformat()) < day.isoformat():
                continue
            if any(params.get(name) is not None and params[name] != row[name]
                   for name in ("api_key_id", "model", "request_type", "stream", "billing_type", "billing_mode")):
                continue
            if params.get("group_id", 17) != 17:
                continue
            result.append(row)
        return result

    def usage(self, token, **params):
        rows = self._usage_rows(token, **params)
        page, size = params.get("page", 1), params.get("page_size", 25)
        return {"items": rows[(page - 1) * size:page * size], "total": len(rows)}

    def usage_stats(self, token, **params):
        rows = self._usage_rows(token, **params)
        return {"total_requests": len(rows),
                "total_tokens": sum(row["input_tokens"] + row["output_tokens"] for row in rows),
                "total_input_tokens": sum(row["input_tokens"] for row in rows),
                "total_output_tokens": sum(row["output_tokens"] for row in rows),
                "total_actual_cost": sum(row["actual_cost"] for row in rows),
                "total_cost": sum(row["total_cost"] for row in rows), "average_duration_ms": 823.0,
                "endpoints": [{"endpoint": "/v1/chat/completions", "requests": len(rows),
                    "actual_cost": sum(row["actual_cost"] for row in rows),
                    "total_tokens": sum(row["input_tokens"] + row["output_tokens"] for row in rows)}]}

    def usage_trend(self, token, **params):
        days = {}
        for row in self._usage_rows(token, **params):
            day = row["created_at"][:10]
            item = days.setdefault(day, {"date": day, "input_tokens": 0, "output_tokens": 0,
                                        "cache_read_tokens": 0, "cache_creation_tokens": 0, "actual_cost": 0.0})
            for name in ("input_tokens", "output_tokens", "cache_read_tokens", "actual_cost"):
                item[name] += row[name]
        return {"trend": [days[day] for day in sorted(days)]}

    def usage_models(self, token, **params):
        groups = {}
        for row in self._usage_rows(token, **params):
            item = groups.setdefault(row["model"], {"model": row["model"], "requests": 0,
                "total_tokens": 0, "actual_cost": 0.0})
            item["requests"] += 1
            item["total_tokens"] += row["input_tokens"] + row["output_tokens"]
            item["actual_cost"] += row["actual_cost"]
        return {"models": list(groups.values())}

    def usage_snapshot(self, token, **params):
        stats = self.usage_stats(token, **params)
        return {"groups": [{"group_id": 17, "group_name": "GPT公益",
                "requests": stats["total_requests"], "total_tokens": stats["total_tokens"],
                "actual_cost": stats["total_actual_cost"]}]}


def main():
    with tempfile.TemporaryDirectory(prefix="xingchi-gui-fixture-") as directory:
        repo = Repository(Path(directory) / "fixture.sqlite3")
        now = datetime.now(timezone.utc).isoformat()
        api = Api()
        for index in range(1, 33):
            email = f"test-{index:02}@example.invalid"
            keys = [{"id": key_id, "name": "Основной" if key_id == 1 else "Архивный",
                     "group_id": 17, "status": "active" if key_id == 1 else "disabled",
                     "key": f"sk-fixture-{index:04}-{key_id}-0123456789abcdefghijklmnop",
                     "created_at": now, "expires_at": None,
                     "group": {"id": 17, "name": "GPT公益", "rate_multiplier": 1.0}}
                    for key_id in (1, 2)]
            Api.users[email] = {"claimed": index % 2 == 0, "balance": round(index * 1.25, 2),
                                "keys": keys, "tickets": 3 if index == 1 else 0,
                                "boxes": 2 if index == 1 else 0, "draws": 0}
            sources = {"stats": api.dashboard_stats(email), "dedicated": api.dedicated_balance(email),
                       "welfare": api.welfare(email), "lottery": api.lottery_status(email),
                       "blind_box": api.blind_box_status(email), "keys": keys,
                       "key_usage": api.key_usage(email, [1, 2])}
            reports = {name: {"data": data, "checked_at": now, "attempted_at": now, "error": None}
                       for name, data in sources.items()}
            if index == 3:
                reports["stats"]["error"] = "Синтетическая ошибка обновления: сохранён предыдущий снимок."
                reports["stats"]["checked_at"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
                reports["dedicated"]["data"] = None
                reports["dedicated"]["checked_at"] = None
                reports["dedicated"]["error"] = "Синтетический источник временно недоступен."
            repo.upsert({"site": "https://xingchiapi.com", "email": email,
                         "password": "synthetic-account-password", "stage": "complete",
                         "api_key": keys[0]["key"],
                         "api_base_url": "https://api.xingchiapi.com/v1", "models": ["fixture-model"],
                         "check_in": {"enabled": True, "claimed_today": index % 2 == 0},
                         "checkin_pending": False, "check_in_checked_at": now,
                         "balance": Api.users[email]["balance"], "balance_checked_at": now,
                         "reports": reports, "dashboard_checked_at": now, "auto_lottery": False,
                         "lottery_pending": None})
        manager = JobManager(repo, api_factory=Api, mail_factory=lambda name: Mail())
        server = create_server(repo, manager=manager, port=8766)
        print(f"Синтетический GUI-стенд: {server.origin} — внешняя сеть не используется.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            manager.close()
            server.server_close()


if __name__ == "__main__":
    main()
