from __future__ import annotations

import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xingchi_dashboard import Handler


class FaultingWriter:
    def __init__(self, fail_at=None, error_type=ConnectionAbortedError):
        self.fail_at = fail_at
        self.error_type = error_type
        self.writes = []

    def write(self, data):
        self.writes.append(data)
        if self.fail_at is not None and len(self.writes) >= self.fail_at:
            raise self.error_type("synthetic transport failure")
        return len(data)


class SyntheticManager:
    def __init__(self, failure=None):
        self.failure = failure
        self.starts = []
        self.rows = []

    def start(self, kind, **options):
        self.starts.append((kind, options))
        if self.failure is not None:
            raise self.failure
        self.rows.append({"id": "synthetic_job", "kind": kind, "status": "running"})
        return "synthetic_job"

    def jobs(self):
        if self.failure is not None:
            raise self.failure
        return list(self.rows)


class RecordingHandler(Handler):
    def send_response(self, code, message=None):
        self.statuses.append(code)
        return super().send_response(code, message)

    def _error(self, status, message):
        self.errors.append(status)
        return super()._error(status, message)


class DashboardTransportTests(unittest.TestCase):
    def setUp(self):
        for name in ("socket.socket", "socket.create_connection", "socket.getaddrinfo"):
            self.enterContext(patch(name, side_effect=AssertionError("Сеть запрещена в transport tests.")))

    def handler(self, method="GET", path="/api/jobs", *, manager=None,
                fail_at=None, error_type=ConnectionAbortedError, bad_host=False):
        handler = RecordingHandler.__new__(RecordingHandler)
        handler.server = SimpleNamespace(
            server_port=12345, origin="http://127.0.0.1:12345",
            session_token="synthetic-session", manager=manager if manager is not None else SyntheticManager(),
        )
        body = b'{"kind":"register","count":1}'
        handler.headers = {
            "Host": "other.invalid" if bad_host else "127.0.0.1:12345",
            "Origin": handler.server.origin, "X-CSRF-Token": "synthetic-session",
            "Content-Type": "application/json", "Content-Length": str(len(body)),
        }
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.close_connection = False
        handler.rfile = io.BytesIO(body)
        handler.wfile = FaultingWriter(fail_at, error_type)
        handler.statuses = []
        handler.errors = []
        return handler

    def dispatch_without_exception(self, handler):
        try:
            getattr(handler, "do_" + handler.command)()
        except Exception as exc:
            self.fail(f"{type(exc).__name__} вышло из handler; statuses={handler.statuses}, "
                      f"writes={len(handler.wfile.writes)}")

    def test_disconnect_does_not_retry_response_or_repeat_job_start(self):
        for method, status in (("GET", 200), ("POST", 202)):
            for fail_at in (1, 2):
                for error_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                    with self.subTest(method=method, fail_at=fail_at, error=error_type.__name__):
                        manager = SyntheticManager()
                        handler = self.handler(method, manager=manager, fail_at=fail_at, error_type=error_type)
                        self.dispatch_without_exception(handler)
                        self.assertEqual(handler.statuses, [status])
                        self.assertEqual(handler.errors, [])
                        self.assertEqual(len(handler.wfile.writes), fail_at)
                        self.assertTrue(handler.close_connection)
                        expected_starts = [("register", {"count": 1})] if method == "POST" else []
                        self.assertEqual(manager.starts, expected_starts)
                        fresh = self.handler(manager=manager)
                        self.dispatch_without_exception(fresh)
                        self.assertEqual(fresh.statuses, [200])
                        items = json.loads(fresh.wfile.writes[1])["items"]
                        self.assertEqual([item["id"] for item in items],
                                         ["synthetic_job"] if method == "POST" else [])
                        self.assertEqual(manager.starts, expected_starts)

    def test_disconnect_while_sending_error_response_is_terminal(self):
        cases = (
            ("GET", "/missing", False, 404),
            ("GET", "/api/jobs?x=1&x=2", False, 400),
            ("POST", "/missing", False, 404),
            ("POST", "/api/jobs?x=1", False, 400),
            ("GET", "/api/jobs", True, 403),
        )
        for method, path, bad_host, status in cases:
            for fail_at in (1, 2):
                for error_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
                    with self.subTest(method=method, status=status, fail_at=fail_at, error=error_type.__name__):
                        handler = self.handler(method, path, bad_host=bad_host,
                                               fail_at=fail_at, error_type=error_type)
                        self.dispatch_without_exception(handler)
                        self.assertEqual(handler.statuses, [status])
                        self.assertEqual(handler.errors, [status])
                        self.assertEqual(len(handler.wfile.writes), fail_at)
                        self.assertTrue(handler.close_connection)
                        self.assertEqual(handler.server.manager.starts, [])

    def test_backend_exceptions_keep_existing_http_statuses(self):
        cases = (
            (ValueError, 400), (OSError, 503), (RuntimeError, 503),
            (ConnectionAbortedError, 503), (ConnectionResetError, 503),
            (BrokenPipeError, 503), (TimeoutError, 503), (Exception, 500),
        )
        for method in ("GET", "POST"):
            for error_type, status in cases:
                with self.subTest(method=method, error=error_type.__name__):
                    handler = self.handler(method, manager=SyntheticManager(error_type("synthetic backend error")))
                    self.dispatch_without_exception(handler)
                    self.assertEqual(handler.statuses, [status])
                    self.assertEqual(handler.errors, [status])
                    self.assertEqual(len(handler.wfile.writes), 2)
                    self.assertIsInstance(json.loads(handler.wfile.writes[1])["error"], str)

    def test_reply_serialization_failures_propagate_before_transport(self):
        for payload, error_type in (({"value": float("nan")}, ValueError), ({"value": object()}, TypeError)):
            with self.subTest(error=error_type.__name__):
                handler = self.handler()
                with self.assertRaises(error_type):
                    handler._reply(200, payload)
                self.assertEqual(handler.statuses, [])
                self.assertEqual(handler.wfile.writes, [])
                self.assertFalse(handler.close_connection)
        for error_type in (ConnectionAbortedError, TimeoutError):
            with self.subTest(encoder_error=error_type.__name__):
                handler = self.handler()
                with patch("xingchi_dashboard.json.dumps", side_effect=error_type("synthetic encoder failure")):
                    with self.assertRaises(error_type):
                        handler._reply(200, {})
                self.assertEqual(handler.statuses, [])
                self.assertEqual(handler.wfile.writes, [])
                self.assertFalse(handler.close_connection)

    def test_reply_does_not_suppress_other_transport_oserrors(self):
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                handler = self.handler(fail_at=fail_at, error_type=OSError)
                with self.assertRaises(OSError):
                    handler._reply(200, {"items": []})
                self.assertEqual(handler.statuses, [200])
                self.assertEqual(len(handler.wfile.writes), fail_at)
                self.assertFalse(handler.close_connection)

    def test_healthy_get_and_post_still_send_complete_json_response(self):
        for method, status, expected in (("GET", 200, {"items": []}),
                                         ("POST", 202, {"id": "synthetic_job"})):
            with self.subTest(method=method):
                handler = self.handler(method)
                self.dispatch_without_exception(handler)
                self.assertEqual(handler.statuses, [status])
                self.assertEqual(handler.errors, [])
                headers, body = handler.wfile.writes
                self.assertTrue(headers.startswith(f"HTTP/1.0 {status} ".encode("ascii")))
                self.assertIn(f"Content-Length: {len(body)}\r\n".encode("ascii"), headers)
                self.assertIn(b"Content-Type: application/json; charset=utf-8\r\n", headers)
                self.assertEqual(json.loads(body), expected)


if __name__ == "__main__":
    unittest.main()
