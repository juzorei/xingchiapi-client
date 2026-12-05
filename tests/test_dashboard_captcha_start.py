"""In-process HTTP-проверки передачи ручного CAPTCHA-токена при старте."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_dashboard import AccountsError, ApiError, FlowError, Handler


ORIGIN = "http://127.0.0.1:18765"
SESSION_TOKEN = "synthetic-dashboard-session"
CAPTCHA_TOKEN = "manual-synthetic-captcha-confidential-value"


class MemoryConnection:
    """Минимальное соединение Handler без сокетов и запуска сервера."""

    def __init__(self, request: bytes) -> None:
        self.incoming = BytesIO(request)
        self.outgoing = BytesIO()

    def makefile(self, mode: str, buffering: int = -1) -> BytesIO:
        if mode != "rb":
            raise AssertionError("Ожидался только входной поток HTTP.")
        return self.incoming

    def sendall(self, data: bytes) -> None:
        self.outgoing.write(data)


class FakeManager:
    """Отделяет приватный аргумент от обычных параметров запуска."""

    def __init__(self) -> None:
        self.private_tokens: list[str | None] = []
        self.params: list[dict[str, Any]] = []
        self.error_type: type[Exception] | None = None

    def start(
        self, kind: str, *, captcha_token: str | None = None, **params: Any
    ) -> str:
        self.private_tokens.append(captcha_token)
        self.params.append({"kind": kind, **params})
        if self.error_type is not None:
            raise self.error_type(f"Синтетическая ошибка запуска: {captcha_token}")
        return "synthetic_job"


class DashboardCaptchaStartTests(unittest.TestCase):
    """Проверяют настоящий POST-путь, guard, JSON и HTTP-ответ в памяти."""

    def setUp(self) -> None:
        self.manager = FakeManager()
        self.context = SimpleNamespace(
            manager=self.manager,
            server_port=18765,
            origin=ORIGIN,
            session_token=SESSION_TOKEN,
        )
        self.payload: dict[str, Any] = {
            "kind": "register",
            "execution_mode": "http",
            "count": 2,
            "workers": 1,
            "interval": 0,
            "max_attempts": 3,
            "mail_name": "mailtm",
            "key_name": "synthetic-key",
            "group_name": "synthetic-group",
        }

    def post(
        self,
        body: dict[str, Any],
        *,
        headers: dict[str, str | None] | None = None,
    ) -> tuple[int, dict[str, Any], bytes, str]:
        raw = json.dumps(body).encode("utf-8")
        request_headers = {
            "Host": "127.0.0.1:18765",
            "Origin": ORIGIN,
            "X-CSRF-Token": SESSION_TOKEN,
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
            "Connection": "close",
        }
        for name, value in (headers or {}).items():
            if value is None:
                request_headers.pop(name, None)
            else:
                request_headers[name] = value
        request = (
            "POST /api/jobs HTTP/1.1\r\n"
            + "".join(f"{name}: {value}\r\n" for name, value in request_headers.items())
            + "\r\n"
        ).encode("ascii") + raw
        connection = MemoryConnection(request)
        output = StringIO()
        with (
            patch("socket.socket", side_effect=AssertionError("Сеть запрещена в тесте.")),
            patch("sqlite3.connect", side_effect=AssertionError("БД запрещена в тесте.")),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            Handler(connection, ("127.0.0.1", 12345), self.context)
        response = connection.outgoing.getvalue()
        head, separator, content = response.partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), json.loads(content), response, output.getvalue()

    def test_manual_token_reaches_private_argument_without_response_or_params_leak(self) -> None:
        status, data, response, output = self.post({**self.payload, "captcha_token": CAPTCHA_TOKEN})

        self.assertEqual(status, 202)
        self.assertEqual(data, {"id": "synthetic_job"})
        self.assertEqual(self.manager.private_tokens, [CAPTCHA_TOKEN])
        self.assertEqual(self.manager.params, [self.payload])
        self.assertNotIn(CAPTCHA_TOKEN, repr(self.manager.params))
        self.assertNotIn(b"captcha_token", response)
        self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
        self.assertEqual(output, "")
        self.assertIn(b"Cache-Control: no-store\r\n", response)
        self.assertIn(b"Content-Security-Policy:", response)

    def test_missing_token_keeps_existing_start_options(self) -> None:
        status, data, response, output = self.post(self.payload)

        self.assertEqual(status, 202)
        self.assertEqual(data, {"id": "synthetic_job"})
        self.assertEqual(self.manager.private_tokens, [None])
        self.assertEqual(self.manager.params, [self.payload])
        self.assertNotIn(b"captcha_token", response)
        self.assertEqual(output, "")

    def test_null_token_matches_optional_resume_contract(self) -> None:
        status, data, _, _ = self.post({**self.payload, "captcha_token": None})

        self.assertEqual(status, 202)
        self.assertEqual(data, {"id": "synthetic_job"})
        self.assertEqual(self.manager.private_tokens, [None])
        self.assertEqual(self.manager.params, [self.payload])

    def test_manual_token_accepts_both_length_boundaries(self) -> None:
        for token in ("x", "c" * 16384):
            with self.subTest(length=len(token)):
                before = len(self.manager.params)
                status, data, response, output = self.post({**self.payload, "captcha_token": token})
                self.assertEqual(status, 202)
                self.assertEqual(data, {"id": "synthetic_job"})
                self.assertEqual(len(self.manager.params), before + 1)
                self.assertEqual(self.manager.private_tokens[-1], token)
                self.assertEqual(self.manager.params[-1], self.payload)
                self.assertNotIn(b"captcha_token", response)
                if len(token) > 1:
                    self.assertNotIn(token.encode(), response)
                self.assertEqual(output, "")

    def test_invalid_token_type_or_length_is_rejected_before_start(self) -> None:
        invalid = (True, False, 0, 1, 1.5, [], {}, [CAPTCHA_TOKEN],
                   {"value": CAPTCHA_TOKEN}, "", CAPTCHA_TOKEN + "x" * 16384)
        for token in invalid:
            with self.subTest(type=type(token).__name__, length=len(token) if isinstance(token, str) else None):
                status, data, response, output = self.post({**self.payload, "captcha_token": token})
                self.assertEqual(status, 400)
                self.assertTrue(data.get("error"))
                self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
                self.assertEqual(output, "")
        self.assertEqual(self.manager.params, [])
        self.assertEqual(self.manager.private_tokens, [])

    def test_host_origin_fetch_site_and_csrf_guards_still_reject_manual_token(self) -> None:
        invalid_headers = (
            {"Host": "example.invalid"},
            {"Origin": "https://example.invalid"},
            {"Origin": None},
            {"Sec-Fetch-Site": "cross-site"},
            {"X-CSRF-Token": None},
            {"X-CSRF-Token": "wrong-synthetic-session"},
        )
        for headers in invalid_headers:
            with self.subTest(headers=headers):
                status, data, response, output = self.post(
                    {**self.payload, "captcha_token": CAPTCHA_TOKEN}, headers=headers
                )
                self.assertEqual(status, 403)
                self.assertTrue(data.get("error"))
                self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
                self.assertEqual(output, "")
        self.assertEqual(self.manager.params, [])
        self.assertEqual(self.manager.private_tokens, [])

    def test_body_size_limit_still_rejects_before_start(self) -> None:
        status, data, response, output = self.post(
            {**self.payload, "captcha_token": CAPTCHA_TOKEN + "x" * 65536}
        )

        self.assertEqual(status, 400)
        self.assertTrue(data.get("error"))
        self.assertEqual(self.manager.params, [])
        self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
        self.assertEqual(output, "")

    def test_unknown_fields_remain_rejected_without_reflecting_token(self) -> None:
        status, data, response, output = self.post(
            {**self.payload, "captcha_token": CAPTCHA_TOKEN, "unexpected": CAPTCHA_TOKEN}
        )

        self.assertEqual(status, 400)
        self.assertTrue(data.get("error"))
        self.assertEqual(self.manager.params, [])
        self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
        self.assertEqual(output, "")

    def test_expected_start_errors_do_not_reflect_private_token(self) -> None:
        for error_type, expected_status in (
            (ValueError, 400), (AccountsError, 409), (FlowError, 409), (ApiError, 409)
        ):
            with self.subTest(error_type=error_type.__name__):
                self.manager.error_type = error_type
                status, data, response, output = self.post(
                    {**self.payload, "captcha_token": CAPTCHA_TOKEN}
                )
                self.assertEqual(status, expected_status)
                self.assertTrue(data.get("error"))
                self.assertEqual(self.manager.private_tokens[-1], CAPTCHA_TOKEN)
                self.assertEqual(self.manager.params[-1], self.payload)
                self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
                self.assertEqual(output, "")

    def test_unexpected_start_error_is_explicit_and_does_not_reflect_token(self) -> None:
        self.manager.error_type = RuntimeError
        status, data, response, output = self.post({**self.payload, "captcha_token": CAPTCHA_TOKEN})

        self.assertEqual(status, 503)
        self.assertTrue(data.get("error"))
        self.assertEqual(self.manager.private_tokens, [CAPTCHA_TOKEN])
        self.assertEqual(self.manager.params, [self.payload])
        self.assertNotIn(CAPTCHA_TOKEN.encode(), response)
        self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
