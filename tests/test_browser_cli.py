"""CLI browser executor на синтетическом SQLite и fake API/runtime без сети."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import xingchi
import xingchi_multi_cli as multi
from xingchi_http import ApiError
from xingchi_repository import Repository
from xingchi_state import StateStore

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_flow import API_KEY, EMAIL, PASSWORD, FakeApi
from test_multi_cli import FakeManager


class BrowserApi(FakeApi):
    """Fake API сохраняет только наблюдаемые операции и порядок cleanup."""

    handles_browser_interaction = True
    instances: ClassVar[list[BrowserApi]] = []
    failure: BaseException | None = None

    def __init__(self, runtime: BrowserRuntime, **kwargs: object) -> None:
        super().__init__()
        self.runtime = runtime
        self.settings["turnstile_enabled"] = True
        self.instances.append(self)
        runtime.active += 1
        runtime.events.append("service-open")

    def models(self, api_key: str) -> list[str]:
        if self.failure is not None:
            raise self.failure
        return super().models(api_key)

    def close(self) -> None:
        self.runtime.active -= 1
        self.runtime.events.append("service-close")


class BrowserRuntime:
    instances: ClassVar[list[BrowserRuntime]] = []

    def __init__(self, **kwargs: object) -> None:
        self.events: list[str] = []
        self.active = 0
        self.instances.append(self)

    def close(self) -> None:
        if self.active:
            raise AssertionError("Сервис должен закрыться раньше runtime")
        self.events.append("runtime-close")


@contextlib.contextmanager
def fake_browser() -> Iterator[None]:
    runtime = types.ModuleType("xingchi_browser_runtime")
    runtime.BrowserRuntime = BrowserRuntime
    service = types.ModuleType("xingchi_browser_service")
    service.BrowserService = BrowserApi
    with patch.dict(
        sys.modules, {runtime.__name__: runtime, service.__name__: service}
    ):
        yield


class CliIsolation(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "synthetic.sqlite3"
        self.journal = self.root / "synthetic.jsonl"
        for name, value in (
            ("DEFAULT_DB", self.db),
            ("LEGACY_JSON", self.root / "absent.json"),
            ("LEGACY_JSONL", self.root / "absent.jsonl"),
        ):
            guard = patch.object(multi, name, value)
            guard.start()
            self.addCleanup(guard.stop)
        network = patch(
            "xingchi_api.JsonHttp.request",
            side_effect=ApiError("HTTP не разрешён в browser-тесте"),
        )
        network.start()
        self.addCleanup(network.stop)
        connection = patch(
            "socket.socket.connect", side_effect=AssertionError("Сеть запрещена")
        )
        connection.start()
        self.addCleanup(connection.stop)
        BrowserApi.instances = []
        BrowserApi.failure = None
        BrowserRuntime.instances = []
        self.state = {
            "site": "https://xingchiapi.com",
            "email": EMAIL,
            "password": PASSWORD,
            "stage": "complete",
            "api_key": API_KEY,
        }

    def invoke(
        self, module: types.ModuleType, arguments: list[str]
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = module.main(arguments)
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def unreadable_captcha(self) -> Iterator[None]:
        original = os.environ.get

        def get(name: str, default: object = None):
            if name == "XINGCHI_TURNSTILE_TOKEN":
                raise AssertionError("Browser mode прочитал manual CAPTCHA env")
            return original(name, default)

        with patch.object(os.environ, "get", side_effect=get):
            yield


class LegacyBrowserCliTests(CliIsolation):
    def test_default_run_provisions_with_browser_without_reading_manual_captcha(
        self,
    ) -> None:
        with (
            fake_browser(),
            self.unreadable_captcha(),
            patch.dict(os.environ, {"XINGCHI_PASSWORD": PASSWORD}),
        ):
            code, out, err = self.invoke(
                xingchi,
                [
                    "run",
                    "--state",
                    str(self.journal),
                    "--email",
                    EMAIL,
                ],
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["stage"], "complete")
        self.assertEqual(StateStore(self.journal).load()["api_key"], API_KEY)
        self.assertEqual(
            BrowserApi.instances[0].register_calls, [(EMAIL, PASSWORD, None)]
        )
        self.assertEqual(
            BrowserRuntime.instances[0].events[-2:], ["service-close", "runtime-close"]
        )
        for secret in (PASSWORD, API_KEY):
            self.assertNotIn(secret, out + err)

    def test_browser_status_and_checkin_use_scoped_service_and_release_resources(
        self,
    ) -> None:
        for command in ("status", "checkin"):
            with self.subTest(command=command):
                StateStore(self.journal).append(self.state)
                with fake_browser(), self.unreadable_captcha():
                    code, out, err = self.invoke(
                        xingchi,
                        [
                            command,
                            "--execution-mode",
                            "browser",
                            "--state",
                            str(self.journal),
                        ],
                    )
                self.assertEqual(code, 0, err)
                output = json.loads(out)
                if command == "status":
                    self.assertEqual(output["models"], ["gpt-fixture"])
                else:
                    self.assertTrue(output["claimed_today"])
                    self.assertEqual(
                        BrowserApi.instances[-1].login_calls, [(EMAIL, PASSWORD, None)]
                    )
                self.assertEqual(
                    BrowserRuntime.instances[-1].events[-2:],
                    ["service-close", "runtime-close"],
                )

    def test_browser_cleanup_on_api_error_and_keyboard_interrupt(self) -> None:
        StateStore(self.journal).append(self.state)
        for failure, expected in (
            (ApiError("Синтетическая ошибка"), 2),
            (KeyboardInterrupt(), 130),
        ):
            with self.subTest(failure=type(failure).__name__):
                BrowserApi.failure = failure
                with fake_browser():
                    code, out, err = self.invoke(
                        xingchi, ["status", "--state", str(self.journal)]
                    )
                self.assertEqual(code, expected)
                self.assertEqual(out, "")
                self.assertTrue(err)
                self.assertEqual(
                    BrowserRuntime.instances[-1].events[-2:],
                    ["service-close", "runtime-close"],
                )

    def test_runtime_closes_when_browser_service_construction_fails(self) -> None:
        StateStore(self.journal).append(self.state)
        with fake_browser():
            module = sys.modules["xingchi_browser_service"]
            with patch.object(
                module, "BrowserService", side_effect=ApiError("Нет сессии")
            ):
                code, out, err = self.invoke(
                    xingchi, ["status", "--state", str(self.journal)]
                )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err)
        self.assertEqual(BrowserRuntime.instances[-1].events, ["runtime-close"])

    def test_explicit_http_uses_manual_token_and_does_not_import_browser_sdk(
        self,
    ) -> None:
        StateStore(self.journal).append(self.state)
        api = FakeApi()
        with (
            patch.object(xingchi, "Service", return_value=api),
            patch.dict(
                sys.modules,
                {"xingchi_browser_runtime": None, "camoufox": None, "playwright": None},
            ),
            patch.dict(
                os.environ, {"XINGCHI_TURNSTILE_TOKEN": "synthetic-manual-token"}
            ),
        ):
            code, out, err = self.invoke(
                xingchi,
                [
                    "checkin",
                    "--execution-mode",
                    "http",
                    "--state",
                    str(self.journal),
                ],
            )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["claimed_today"])
        self.assertEqual(api.login_calls, [(EMAIL, PASSWORD, "synthetic-manual-token")])
        self.assertEqual(BrowserRuntime.instances, [])
        self.assertNotIn("synthetic-manual-token", out + err)

    def test_all_legacy_commands_reject_unknown_execution_mode(self) -> None:
        for command in ("run", "status", "checkin"):
            with (
                self.subTest(command=command),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as raised:
                    xingchi.parser().parse_args(
                        [command, "--execution-mode", "automatic"]
                    )
                self.assertEqual(raised.exception.code, 2)


class MultiBrowserCliTests(CliIsolation):
    def invoke_manager(
        self, arguments: list[str], manager: FakeManager
    ) -> tuple[int, str, str]:
        with patch.object(multi, "JobManager", return_value=manager):
            return self.invoke(multi, ["--db", str(self.db), *arguments])

    def test_start_forwards_only_explicit_mode_and_never_reads_browser_captcha(
        self,
    ) -> None:
        for command in ("register", "checkin", "refresh"):
            for flags, explicit in (
                ([], False),
                (["--execution-mode", "browser"], True),
            ):
                with self.subTest(command=command, explicit=explicit):
                    manager = FakeManager()
                    manager.execution_mode = "browser"
                    with self.unreadable_captcha():
                        code, _, err = self.invoke_manager([command, *flags], manager)
                    self.assertEqual(code, 0, err)
                    options = manager.events[0][2]
                    self.assertEqual(
                        options.get("execution_mode"), "browser" if explicit else None
                    )
                    self.assertEqual("execution_mode" in options, explicit)
                    self.assertIsNone(options.get("captcha_token"))
                    self.assertEqual(manager.events[-1], "close")

    def test_explicit_http_passes_manual_captcha_for_every_job_kind(self) -> None:
        for command in ("register", "checkin", "refresh"):
            with self.subTest(command=command):
                manager = FakeManager()
                manager.execution_mode = "browser"
                with patch.dict(
                    os.environ, {"XINGCHI_TURNSTILE_TOKEN": "synthetic-manual-token"}
                ):
                    code, out, err = self.invoke_manager(
                        [command, "--execution-mode", "http"],
                        manager,
                    )
                self.assertEqual(code, 0, err)
                options = manager.events[0][2]
                self.assertEqual(options["execution_mode"], "http")
                self.assertEqual(options["captcha_token"], "synthetic-manual-token")
                self.assertNotIn("synthetic-manual-token", out + err)

    def test_omitted_mode_preserves_effective_http_default_of_injected_manager(
        self,
    ) -> None:
        manager = FakeManager()
        manager.execution_mode = "http"
        with patch.dict(
            os.environ, {"XINGCHI_TURNSTILE_TOKEN": "synthetic-manual-token"}
        ):
            code, _, err = self.invoke_manager(["checkin"], manager)
        self.assertEqual(code, 0, err)
        options = manager.events[0][2]
        self.assertNotIn("execution_mode", options)
        self.assertEqual(options["captcha_token"], "synthetic-manual-token")

    def test_resume_uses_saved_mode_without_override_or_printing_checkpoint(
        self,
    ) -> None:
        for saved_mode, expected in (
            ("browser", None),
            ("http", "synthetic-manual-token"),
            (None, None),
        ):
            with self.subTest(mode=saved_mode):
                manager = FakeManager()
                manager.execution_mode = "browser"
                original_status = manager.status

                def status(
                    job_id: str,
                    source: Callable[[str], dict[str, Any]] = original_status,
                    mode: str | None = saved_mode,
                ) -> dict[str, Any]:
                    row = source(job_id)
                    if mode is not None:
                        row["execution_mode"] = mode
                    else:
                        row.pop("execution_mode", None)
                    return row

                manager.status = status
                with contextlib.ExitStack() as stack:
                    if saved_mode == "http":
                        stack.enter_context(
                            patch.dict(
                                os.environ, {"XINGCHI_TURNSTILE_TOKEN": expected}
                            )
                        )
                    else:
                        stack.enter_context(self.unreadable_captcha())
                    code, out, err = self.invoke_manager(
                        ["resume", "--job", manager.job_id], manager
                    )
                self.assertEqual(code, 0, err)
                event = next(
                    item
                    for item in manager.events
                    if isinstance(item, tuple) and item[0] == "resume"
                )
                self.assertNotIn("execution_mode", event[2])
                self.assertEqual(event[2].get("captcha_token"), expected)
                for secret in (
                    "private-password",
                    "session-private",
                    "synthetic-manual-token",
                ):
                    self.assertNotIn(secret, out + err)

    def test_legacy_resume_null_saved_mode_uses_effective_http_default(self) -> None:
        manager = FakeManager()
        manager.execution_mode = "http"
        original_status = manager.status

        def status(job_id: str) -> dict:
            return dict(original_status(job_id), execution_mode=None)

        manager.status = status
        with patch.dict(
            os.environ, {"XINGCHI_TURNSTILE_TOKEN": "synthetic-manual-token"}
        ):
            code, out, err = self.invoke_manager(
                ["resume", "--job", manager.job_id], manager
            )
        self.assertEqual(code, 0, err)
        event = next(
            item
            for item in manager.events
            if isinstance(item, tuple) and item[0] == "resume"
        )
        self.assertEqual(event[2], {"captcha_token": "synthetic-manual-token"})
        self.assertNotIn("synthetic-manual-token", out + err)

    def test_real_manager_persists_explicit_modes_and_browser_default_for_empty_queue(
        self,
    ) -> None:
        for flags, expected in (
            ([], "browser"),
            (["--execution-mode", "browser"], "browser"),
            (["--execution-mode", "http"], "http"),
        ):
            with (
                self.subTest(expected=expected, flags=flags),
                self.unreadable_captcha()
                if expected == "browser"
                else contextlib.nullcontext(),
            ):
                code, out, err = self.invoke(
                    multi, ["--db", str(self.db), "checkin", *flags]
                )
                self.assertEqual(code, 0, err)
                repo = Repository(self.db)
                with repo._transaction() as connection:
                    modes = [
                        json.loads(row[0])["execution_mode"]
                        for row in connection.execute(
                            "SELECT params_json FROM jobs ORDER BY rowid"
                        )
                    ]
                self.assertEqual(modes[-1], expected)
                self.assertIn("completed", out)
        self.assertEqual(BrowserRuntime.instances, [])

    def test_menu_registration_keeps_browser_default_without_extra_prompts(
        self,
    ) -> None:
        manager = FakeManager()
        manager.execution_mode = "browser"
        with (
            patch("builtins.input", side_effect=["", "", ""]),
            self.unreadable_captcha(),
        ):
            code, _, err = self.invoke_manager(
                ["menu", "--action", "register"], manager
            )
        self.assertEqual(code, 0, err)
        self.assertNotIn("execution_mode", manager.events[0][2])
        self.assertIsNone(manager.events[0][2].get("captcha_token"))

    def test_resume_and_dashboard_do_not_accept_job_mode_override(self) -> None:
        for arguments in (
            ["resume", "--job", "synthetic-job"],
            ["dashboard", "--no-browser"],
        ):
            with (
                self.subTest(arguments=arguments),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as raised:
                    multi.parser().parse_args([*arguments, "--execution-mode", "http"])
                self.assertEqual(raised.exception.code, 2)

    def test_no_browser_flag_controls_only_dashboard_opening(self) -> None:
        import xingchi_dashboard

        with patch.object(xingchi_dashboard, "serve") as serve:
            code, _, err = self.invoke(
                multi, ["--db", str(self.db), "dashboard", "--no-browser"]
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(serve.call_args.kwargs, {"port": 8765, "open_browser": False})


if __name__ == "__main__":
    unittest.main()
