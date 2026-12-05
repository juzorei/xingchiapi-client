"""Массовая регистрация через временную почту и ежедневный check-in по кнопке."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any

from xingchi_accounts import AccountBook
from xingchi_checkin import CheckinRunner
from xingchi_flow import FlowError, Provisioner
from xingchi_http import ApiError
from xingchi_state import StateStore
from xingchi_temp import TempMailError, provider as mail_provider


class AccountStore(StateStore):
    """Журнал одного аккаунта, который после каждой записи обновляет реестр."""

    def __init__(self, path, book: AccountBook) -> None:
        super().__init__(path)
        self.book = book

    def append(self, state: dict[str, object]) -> None:
        super().append(state)
        self.book.upsert(dict(state))


class MultiRunner:
    def __init__(self, api, book: AccountBook, *, temp_dir) -> None:
        self.api = api
        self.book = book
        self.temp_dir = temp_dir

    # --- регистрация ------------------------------------------------------
    def register_many(
        self,
        count: int,
        *,
        mail_name: str = "tinyhost",
        captcha_token: str | None = None,
        key_name: str = "zcode-primary",
        group_name: str = "GPT公益",
        code_timeout: float = 180.0,
        stop_on_error: bool = False,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        if type(count) is not int or not 1 <= count <= 50:
            raise FlowError("Количество регистраций должно быть от 1 до 50.")
        mail = mail_provider(mail_name)
        results: list[dict[str, Any]] = []
        for index in range(1, count + 1):
            entry: dict[str, Any] = {"index": index, "ok": False, "error": None}
            path = self.temp_dir / f"{secrets.token_hex(8)}.jsonl"
            store = AccountStore(path, self.book)
            try:
                with store.locked():
                    state = Provisioner(self.api, store).run(
                        mailbox=mail, password=None, key_name=key_name,
                        group_name=group_name, captcha_token=captcha_token,
                        code_timeout=code_timeout,
                    )
                entry.update(self._entry(state))
                entry["ok"] = True
                entry.pop("error", None)
            except TempMailError as exc:
                entry["error"] = str(exc)
            except (ApiError, FlowError) as exc:
                entry["error"] = str(exc)
                entry["uncertain"] = bool(getattr(exc, "uncertain", False))
            if entry["ok"]:
                path.unlink(missing_ok=True)
            elif path.exists():
                saved = store.load()
                entry["email"] = saved.get("email")
                entry["stage"] = saved.get("stage")
                entry["recovery_file"] = path.name
            results.append(entry)
            if progress is not None:
                progress(dict(entry))
            if not entry["ok"] and stop_on_error:
                break
        return results

    # --- ежедневный check-in ---------------------------------------------
    def checkin_all(
        self, *, captcha_token: str | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for account in self.book.accounts():
            entry: dict[str, Any] = {"email": account.get("email"), "ok": False}
            try:
                state = self._run_checkin(account, captcha_token)
                status = state.get("check_in") if isinstance(state.get("check_in"), dict) else {}
                entry.update({
                    "ok": True,
                    "claimed_today": status.get("claimed_today") is True,
                    "stage": state.get("stage"),
                })
                if isinstance(status.get("total_amount"), (int, float)):
                    entry["total_amount"] = status["total_amount"]
                if isinstance(status.get("total_count"), int):
                    entry["total_count"] = status["total_count"]
            except ApiError as exc:
                entry["error"] = str(exc)
                entry["uncertain"] = exc.uncertain
            except (FlowError, OSError, ValueError) as exc:
                entry["error"] = str(exc)
            results.append(entry)
            if progress is not None:
                progress(dict(entry))
        return results

    def _run_checkin(self, account: dict, captcha_token: str | None) -> dict:
        path = self.temp_dir / f"{secrets.token_hex(8)}.jsonl"
        store = AccountStore(path, self.book)
        try:
            with store.locked():
                if not store.load():
                    store.append(dict(account))
                state = CheckinRunner(self.api, store).run(captcha_token=captcha_token)
                self.book.upsert(dict(state))
                return dict(state)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
            try:
                path.with_name(path.name + ".lock").unlink()
            except OSError:
                pass

    # --- отчёты -----------------------------------------------------------
    @staticmethod
    def _entry(state: dict[str, Any]) -> dict[str, Any]:
        key = state.get("api_key")
        return {
            "email": state.get("email"),
            "stage": state.get("stage"),
            "api_key_masked": (
                key[:6] + "…" + key[-4:] if isinstance(key, str) and len(key) >= 24 else None
            ),
            "models": len(state.get("models") or []),
        }
