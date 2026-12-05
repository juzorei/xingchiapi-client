"""Проверки CLI на синтетических данных, без сетевых обращений."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import xingchi_multi_cli as cli
from xingchi_repository import Repository


class FakeManager:
    """Детерминированная граница фонового исполнителя для проверки CLI."""

    def __init__(self, final: str = "completed", *, interrupt: bool = False) -> None:
        self.final = final
        self.execution_mode = "http"
        self.interrupt = interrupt
        self.events: list[object] = []
        self.waits = 0
        self.job_id = "0123456789abcdef0123456789abcdef"

    def start(self, kind: str, **kwargs: object) -> str:
        self.events.append(("start", kind, kwargs))
        return self.job_id

    def resume(self, job_id: str, **kwargs: object) -> str:
        self.events.append(("resume", job_id, kwargs))
        return job_id

    def stop(self, job_id: str) -> None:
        self.events.append(("stop", job_id))
        self.final = "stopped"

    def wait(self, job_id: str, timeout: float | None = None) -> bool:
        self.events.append(("wait", job_id, timeout))
        self.waits += 1
        if self.interrupt and self.waits == 1:
            raise KeyboardInterrupt
        return self.waits > 1

    def status(self, job_id: str) -> dict:
        finished = self.waits > 1
        return {
            "id": job_id,
            "kind": "checkin",
            "execution_mode": self.execution_mode,
            "status": self.final if finished else "running",
            "total": 2,
            "done": 1 if not finished or self.final != "completed" else 2,
            "failed": int(
                finished and self.final in ("failed", "completed_with_errors")
            ),
            "waiting": int(finished and self.final == "waiting"),
            "pending": int(not finished),
            "running": 0,
            "error": "private-password sk-SYNTHETIC-PRIVATE-KEY captcha-private",
            "items": [
                {"password": "private-password", "access_token": "session-private"}
            ],
        }

    def jobs(self) -> list[dict]:
        self.events.append("jobs")
        return [self.status(self.job_id)]

    def close(self) -> None:
        self.events.append("close")


class MultiCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.db = self.data / "client.sqlite3"
        for name, value in (
            ("HERE", self.root),
            ("DEFAULT_DB", self.db),
            ("LEGACY_JSON", self.data / "accounts.json"),
            ("LEGACY_JSONL", self.data / "account.jsonl"),
        ):
            patcher = patch.object(cli, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        network = patch(
            "socket.socket.connect",
            side_effect=AssertionError("Сеть запрещена в тестах"),
        )
        network.start()
        self.addCleanup(network.stop)
        self.state = {
            "site": "https://xingchiapi.com",
            "email": "owner@example.invalid",
            "password": "private-password",
            "stage": "complete",
            "api_key": "sk-SYNTHETIC-PRIVATE-KEY",
            "api_base_url": "http://127.0.0.1:9999/v1",
        }

    def invoke(
        self, *args: str, manager: FakeManager | None = None
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        factory = patch.object(
            cli, "JobManager", return_value=manager or FakeManager(), create=True
        )
        with factory, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def parse_failure(self, *args: str) -> None:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            cli.parser().parse_args(list(args))
        self.assertEqual(raised.exception.code, 2)

    def test_register_defaults_and_parallel_options(self) -> None:
        args = cli.parser().parse_args(["register"])
        self.assertEqual((args.db, args.mail, args.count), (self.db, "tinyhost", 1))
        self.assertEqual((args.workers, args.interval, args.max_attempts), (1, 1.0, 3))
        selected = cli.parser().parse_args(
            [
                "register",
                "--count",
                "3",
                "--mail",
                "tinyhost",
                "--workers",
                "8",
                "--interval",
                "0.25",
                "--max-attempts",
                "4",
                "--group",
                "test-group",
                "--key-name",
                "test-primary",
            ]
        )
        self.assertEqual(
            (selected.count, selected.workers, selected.interval), (3, 8, 0.25)
        )
        self.assertEqual(
            (selected.group, selected.key_name), ("test-group", "test-primary")
        )

    def test_registration_menu_defaults_to_tinyhost(self) -> None:
        with patch("builtins.input", side_effect=["", "", ""]):
            arguments = cli._registration_arguments()
        self.assertEqual(
            arguments,
            ["register", "--mail", "tinyhost", "--count", "1", "--workers", "1"],
        )

    def test_parser_rejects_invalid_limits_and_cli_captcha(self) -> None:
        for flag, value in (
            ("--count", "0"),
            ("--workers", "0"),
            ("--workers", "9"),
            ("--interval", "-1"),
            ("--interval", "nan"),
            ("--interval", "inf"),
            ("--max-attempts", "0"),
            ("--max-attempts", "11"),
        ):
            with self.subTest(flag=flag, value=value):
                self.parse_failure("register", flag, value)
        self.parse_failure("register", "--captcha-token", "not-allowed")

    def test_parser_supports_repeated_emails_and_database_on_either_side(self) -> None:
        for kind in ("checkin", "refresh"):
            args = cli.parser().parse_args(
                [
                    kind,
                    "--email",
                    "one@example.invalid",
                    "--email",
                    "two@example.invalid",
                    "--workers",
                    "2",
                ]
            )
            self.assertEqual(args.email, ["one@example.invalid", "two@example.invalid"])
        for tokens in (
            ["--db", "custom.sqlite3", "status"],
            ["status", "--db", "custom.sqlite3"],
        ):
            self.assertEqual(cli.parser().parse_args(tokens).db, Path("custom.sqlite3"))
        for kind in ("resume", "stop"):
            self.parse_failure(kind)
        self.parse_failure("dashboard", "--port", "0")
        self.parse_failure("dashboard", "--port", "65536")

    def test_register_waits_reports_job_and_only_passes_env_captcha(self) -> None:
        manager = FakeManager()
        with patch.dict(os.environ, {"XINGCHI_TURNSTILE_TOKEN": "captcha-private"}):
            code, out, err = self.invoke(
                "register",
                "--count",
                "2",
                "--mail",
                "tinyhost",
                "--workers",
                "2",
                "--interval",
                "0.5",
                "--max-attempts",
                "4",
                "--execution-mode",
                "http",
                manager=manager,
            )
        self.assertEqual(code, 0, err)
        self.assertIn(manager.job_id, out)
        self.assertIn("1/2", out)
        self.assertIn("2/2", out)
        self.assertIn(
            (
                "start",
                "register",
                {
                    "count": 2,
                    "mail_name": "tinyhost",
                    "workers": 2,
                    "interval": 0.5,
                    "max_attempts": 4,
                    "key_name": "zcode-primary",
                    "group_name": "GPT公益",
                    "execution_mode": "http",
                    "captcha_token": "captcha-private",
                },
            ),
            manager.events,
        )
        self.assertEqual(manager.events[-1], "close")
        self.assertNotIn("captcha-private", out + err)
        self.assertNotIn("private-password", out + err)
        self.assertNotIn("session-private", out + err)

    def test_refresh_and_checkin_forward_email_selection(self) -> None:
        for kind in ("refresh", "checkin"):
            manager = FakeManager()
            code, _, err = self.invoke(
                kind, "--email", self.state["email"], manager=manager
            )
            self.assertEqual(code, 0, err)
            event = next(
                event
                for event in manager.events
                if isinstance(event, tuple) and event[0] == "start"
            )
            self.assertEqual(event[1], kind)
            self.assertEqual(event[2]["emails"], ["owner@example.invalid"])

    def test_unsuccessful_final_states_return_two(self) -> None:
        for final in ("waiting", "stopped", "failed", "completed_with_errors"):
            with self.subTest(final=final):
                code, out, err = self.invoke("checkin", manager=FakeManager(final))
                self.assertEqual(code, 2, err)
                self.assertIn(final, out)

    def test_completed_with_failed_items_is_not_success(self) -> None:
        manager = FakeManager()
        original = manager.status

        def status(job_id: str) -> dict:
            result = original(job_id)
            result["failed"] = 1
            return result

        manager.status = status
        self.assertEqual(self.invoke("checkin", manager=manager)[0], 2)

    def test_completed_with_incomplete_done_count_is_not_success(self) -> None:
        manager = FakeManager()
        original = manager.status

        def status(job_id: str) -> dict:
            result = original(job_id)
            result["done"] = 1
            return result

        manager.status = status
        self.assertEqual(self.invoke("checkin", manager=manager)[0], 2)

    def test_ctrl_c_stops_waits_for_checkpoint_closes_and_exits_130(self) -> None:
        manager = FakeManager(interrupt=True)
        code, out, err = self.invoke("checkin", manager=manager)
        self.assertEqual(code, 130, err)
        stop_at = manager.events.index(("stop", manager.job_id))
        later = manager.events[stop_at + 1 :]
        self.assertTrue(
            any(isinstance(event, tuple) and event[0] == "wait" for event in later)
        )
        self.assertEqual(manager.events[-1], "close")
        self.assertIn("stopped", out)

    def test_resume_uses_same_job_and_waits(self) -> None:
        manager = FakeManager()
        with patch.dict(os.environ, {"XINGCHI_TURNSTILE_TOKEN": "captcha-private"}):
            code, out, err = self.invoke(
                "resume", "--job", manager.job_id, manager=manager
            )
        self.assertEqual(code, 0, err)
        self.assertIn(
            ("resume", manager.job_id, {"captcha_token": "captcha-private"}),
            manager.events,
        )
        self.assertFalse(
            any(
                isinstance(event, tuple) and event[0] == "start"
                for event in manager.events
            )
        )
        self.assertNotIn("captcha-private", out + err)

    def test_status_list_and_single_job_never_start_work_or_print_private_fields(
        self,
    ) -> None:
        for extra in ([], ["--job", "0123456789abcdef0123456789abcdef"]):
            manager = FakeManager()
            code, out, err = self.invoke("status", *extra, manager=manager)
            self.assertEqual(code, 0, err)
            self.assertIn(manager.job_id, out)
            for secret in (
                "private-password",
                "sk-SYNTHETIC-PRIVATE-KEY",
                "captcha-private",
                "session-private",
            ):
                self.assertNotIn(secret, out + err)
            self.assertFalse(
                any(
                    isinstance(event, tuple) and event[0] in ("start", "resume", "wait")
                    for event in manager.events
                )
            )

    def test_stop_requests_cross_process_stop_without_start_or_wait(self) -> None:
        manager = FakeManager()
        code, out, err = self.invoke("stop", "--job", manager.job_id, manager=manager)
        self.assertEqual(code, 0, err)
        self.assertIn(("stop", manager.job_id), manager.events)
        self.assertFalse(
            any(
                isinstance(event, tuple) and event[0] in ("start", "resume", "wait")
                for event in manager.events
            )
        )
        self.assertIn(manager.job_id, out)

    def test_backend_error_is_nonzero_and_never_exposes_exception_secrets(self) -> None:
        manager = FakeManager()
        with patch.object(
            manager,
            "start",
            side_effect=RuntimeError("captcha-private private-password"),
        ):
            code, out, err = self.invoke("register", manager=manager)
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())
        self.assertNotIn("captcha-private", out + err)
        self.assertNotIn("private-password", out + err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(manager.events[-1], "close")

    def test_keys_are_masked_by_default_and_reveal_requires_flag(self) -> None:
        Repository(self.db).upsert(self.state)
        for flags, reveal in (([], False), (["--reveal"], True)):
            code, out, err = self.invoke("keys", *flags)
            self.assertEqual(code, 0, err)
            self.assertEqual(self.state["api_key"] in out, reveal)
            if not reveal:
                self.assertIn("MASKED", out)
            self.assertIn("http://127.0.0.1:9999/v1", out)
            self.assertNotIn(self.state["password"], out + err)

    def test_short_keys_are_fully_hidden_and_url_uses_service_fallback(self) -> None:
        state = dict(self.state, api_key="abc")
        state.pop("api_base_url")
        Repository(self.db).upsert(state)
        with patch.object(cli.Service, "INFERENCE", "http://127.0.0.1:54321/v1"):
            code, out, err = self.invoke("keys")
        self.assertEqual(code, 0, err)
        self.assertNotIn("\tabc\t", out)
        self.assertIn("http://127.0.0.1:54321/v1", out)

    def test_automatic_json_migration_is_idempotent_and_preserves_source(self) -> None:
        source = self.data / "accounts.json"
        source.write_text(
            json.dumps({"version": 1, "accounts": [self.state]}), encoding="utf-8"
        )
        before = source.read_bytes()
        code, _, err = self.invoke("keys")
        self.assertEqual(code, 0, err)
        repo = Repository(self.db)
        self.assertEqual(repo.count(), 1)
        repo.update(self.state["email"], api_key="sk-newer-synthetic-key")
        self.assertEqual(self.invoke("keys")[0], 0)
        self.assertEqual(
            repo.find(self.state["email"])["api_key"], "sk-newer-synthetic-key"
        )
        self.assertEqual(source.read_bytes(), before)

    def test_old_json_database_argument_creates_sqlite_sibling(self) -> None:
        source = self.root / "custom.json"
        source.write_text(
            json.dumps({"version": 1, "accounts": [self.state]}), encoding="utf-8"
        )
        before = source.read_bytes()
        code, out, err = self.invoke("keys", "--db", str(source))
        self.assertEqual(code, 0, err)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(Repository(source.with_suffix(".sqlite3")).count(), 1)
        self.assertIn(self.state["email"], out)

    def test_jsonl_is_imported_without_moving_or_overwriting_newer_account(
        self,
    ) -> None:
        source = self.data / "account.jsonl"
        source.write_text(json.dumps(self.state) + "\n", encoding="utf-8")
        before = source.read_bytes()
        self.assertEqual(self.invoke("keys")[0], 0)
        repo = Repository(self.db)
        self.assertEqual(repo.count(), 1)
        repo.update(self.state["email"], password="newer-private-password")
        self.assertEqual(self.invoke("keys")[0], 0)
        self.assertEqual(
            repo.find(self.state["email"])["password"], "newer-private-password"
        )
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse((self.data / "legacy").exists())

    def test_malformed_import_returns_two_without_changing_source(self) -> None:
        source = self.data / "accounts.json"
        source.write_text("{broken-private-password", encoding="utf-8")
        before = source.read_bytes()
        code, out, err = self.invoke("status")
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())
        self.assertNotIn("private-password", out + err)
        self.assertEqual(source.read_bytes(), before)

    def test_dashboard_delegates_browser_flag_and_port_without_starting_job(
        self,
    ) -> None:
        import xingchi_dashboard

        for flags, expected in (([], True), (["--no-browser"], False)):
            with patch.object(xingchi_dashboard, "serve", create=True) as serve:
                code, _, err = self.invoke("dashboard", "--port", "8767", *flags)
            self.assertEqual(code, 0, err)
            self.assertEqual(
                serve.call_args.kwargs, {"port": 8767, "open_browser": expected}
            )
            self.assertIsInstance(serve.call_args.args[0], Repository)

    def test_interactive_menu_rejects_shell_strings_without_execution(self) -> None:
        with patch("builtins.input", side_effect=["& calc.exe", "0"]):
            code, out, err = self.invoke("menu")
        self.assertEqual(code, 0, err)
        self.assertIn("Выбор", out)

    def test_real_empty_queue_completes_without_service_or_network(self) -> None:
        from xingchi_jobs import JobManager

        out, err = io.StringIO(), io.StringIO()

        def forbidden_service() -> cli.Service:
            raise AssertionError("Сервис не нужен для пустой очереди")

        def factory(repo: Repository) -> JobManager:
            return JobManager(repo, api_factory=forbidden_service)

        with (
            patch.object(cli, "JobManager", side_effect=factory),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["checkin"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("completed", out.getvalue())
        self.assertIn("0/0", out.getvalue())
        self.assertEqual(Repository(self.db).count(), 0)

    @unittest.skipUnless(
        os.name == "nt" and shutil.which("py"), "Проверка Windows BAT с launcher"
    )
    def test_bat_wrappers_prefer_launcher_pass_fixed_arguments_and_preserve_exit_code(
        self,
    ) -> None:
        source = Path(__file__).resolve().parents[1]
        folder = self.root / "isolated-bat"
        folder.mkdir()
        # Подставной PATH python не должен вызываться при наличии launcher.
        (folder / "python.cmd").write_bytes(b"@exit /b 99\r\n")
        (folder / "xingchi_multi_cli.py").write_text(
            "import sys\nprint(repr(sys.argv[1:]))\nraise SystemExit(17)\n",
            encoding="utf-8",
        )
        env = dict(
            os.environ, PATH=str(folder) + os.pathsep + os.environ.get("PATH", "")
        )
        for filename, expected in (
            ("Shops.bat", "['menu']"),
            ("Register.bat", "['menu', '--action', 'register']"),
            ("Checkin.bat", "['menu', '--action', 'checkin']"),
        ):
            with self.subTest(filename=filename):
                target = folder / filename
                shutil.copyfile(source / filename, target)
                result = subprocess.run(
                    ["cmd.exe", "/d", "/c", str(target)],
                    input=b"\r\n",
                    capture_output=True,
                    cwd=folder,
                    env=env,
                    timeout=20,
                    check=False,
                )
                output = result.stdout.decode("utf-8", errors="replace")
                self.assertEqual(result.returncode, 17, output + repr(result.stderr))
                self.assertIn(expected, output)


if __name__ == "__main__":
    unittest.main()
