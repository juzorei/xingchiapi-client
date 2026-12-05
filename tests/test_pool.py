"""Проверки пула на localhost-фейках: без реальной сети и живых ключей."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
import csv
import http.client
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import xingchi_pool
from xingchi_pool import (
    DEFAULT_BASE_URL,
    AccountKeys,
    Pool,
    PoolError,
    PoolHTTPServer,
    create_server,
    load_pool,
    main,
    mask_email,
    mask_key,
    probe_pool,
    verify_tor_route,
)

ALICE_ALPHA = "sk-alice-gpt-alpha-0001"
ALICE_ZETA = "sk-alice-gpt-zeta-0001"
ALICE_ASTRA = "sk-alice-astra-0001"
BOB_ONLY = "sk-bob-gpt-only-0001"
BOB_ASTRA = "sk-bob-astra-0001"
CAROL_ASTRA = "sk-carol-astra-0001"
DAVE_MASKED = "sk-dave…"


def key_entry(name: str, group_name: str, group_id: int, key_text: str, *,
              status: str = "active", quota: int | float = 100,
              used: int | float = 0, key_id: int = 1) -> dict:
    return {
        "id": key_id,
        "name": name,
        "key": key_text,
        "group_id": group_id,
        "group": {"id": group_id, "name": group_name},
        "status": status,
        "quota": quota,
        "quota_used": used,
    }


def loader_rows(base_url: str | None = None) -> list[tuple[str, dict]]:
    """3 аккаунта с двумя ключами, один без gpt-ключа и один с маской."""
    alice_base = base_url or "https://api.example.invalid/v1"
    alice = {
        "email": "alice@example.invalid",
        "api_key": "sk-alice-primary-0001",
        "api_key_name": "primary",
        "api_group": "GPT公益",
        "api_base_url": alice_base,
        "models": ["gpt-6.1-sol"],
        "reports": {
            "keys": {
                "data": [
                    key_entry("zeta", "GPT公益", 3, ALICE_ZETA, used=1, key_id=11),
                    key_entry("alpha", "GPT公益", 3, ALICE_ALPHA,
                              quota=100, used=2.5, key_id=12),
                    key_entry("astra", "Astra-专属余额", 4, ALICE_ASTRA, key_id=13),
                ]
            }
        },
    }
    bob = {
        "email": "Bob@Example.Invalid",
        "api_key": "sk-bob-primary-0001",
        "api_key_name": "primary",
        "api_group": "GPT公益",
        "reports": {
            "keys": {
                "data": [
                    key_entry("only", "GPT公益", 3, BOB_ONLY, quota=7, used=0.5, key_id=21),
                    key_entry("ast", "Astra-专属余额", 4, BOB_ASTRA, key_id=22),
                ]
            }
        },
    }
    if base_url is not None:
        bob["api_base_url"] = base_url
    carol = {
        "email": "carol@example.invalid",
        "api_key": "sk-carol-primary-0001",
        "api_key_name": "primary",
        "api_group": "Astra-专属余额",
        "api_base_url": alice_base,
        "reports": {
            "keys": {
                "data": [key_entry("ast", "Astra-专属余额", 4, CAROL_ASTRA, key_id=31)]
            }
        },
    }
    dave = {
        "email": "dave@example.invalid",
        "api_base_url": alice_base,
        "reports": {
            "keys": {
                "data": [
                    key_entry("masked", "GPT公益", 3, DAVE_MASKED, key_id=41),
                    key_entry("empty", "GPT公益", 3, "", key_id=42),
                ]
            }
        },
    }
    return [
        ("alice@example.invalid", alice),
        ("ALICE@example.invalid", alice),
        ("Bob@Example.Invalid", bob),
        ("carol@example.invalid", carol),
        ("dave@example.invalid", dave),
    ]


def write_database(path: Path, rows: list[tuple[str, dict]]) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE accounts (email TEXT, state_json TEXT)")
        connection.executemany(
            "INSERT INTO accounts (email, state_json) VALUES (?, ?)",
            [(email, json.dumps(state, ensure_ascii=False)) for email, state in rows],
        )
        connection.commit()
    finally:
        connection.close()


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def wait_until(predicate: Callable[[], bool], timeout: float = 3.0,
               interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class _UpstreamServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, owner: "FakeUpstream") -> None:
        self.owner = owner
        super().__init__(("127.0.0.1", 0), _UpstreamHandler)


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Не шуметь в stderr тестов."""

    @property
    def state(self) -> "FakeUpstream":
        return self.server.owner  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        try:
            self._get()
        except OSError:
            self.close_connection = True

    def _get(self) -> None:
        self.state.record(self.command, self.path, self.headers, b"")
        authorization = self.headers.get("Authorization", "")
        key = authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""
        if key in self.state.drop_once_keys:
            self.state.drop_once_keys.discard(key)
            self.close_connection = True
            return
        if key in self.state.dead_keys:
            self._send(401, _json_bytes({
                "error": {"message": "USER_INACTIVE", "type": "authentication_error"},
            }), "application/json")
            return
        self._send(200, _json_bytes({"object": "list", "data": [{"id": "upstream"}]}),
                   "application/json")

    def do_POST(self) -> None:
        try:
            self._post()
        except OSError:
            self.close_connection = True

    def _post(self) -> None:
        raw_length = self.headers.get("Content-Length")
        length = int(raw_length) if raw_length else 0
        body = self.rfile.read(length) if length else b""
        self.state.record(self.command, self.path, self.headers, body)
        authorization = self.headers.get("Authorization", "")
        key = authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""
        if key in self.state.dead_keys:
            self._send(401, _json_bytes({
                "error": {"message": "USER_INACTIVE", "type": "authentication_error"},
            }), "application/json")
            return
        if key in self.state.rate_keys:
            self._send(429, _json_bytes({
                "error": {"message": "rate limited", "type": "rate_limit_error"},
            }), "application/json", headers={"Retry-After": "1"})
            return
        if key in self.state.server_error_keys:
            self._send(500, _json_bytes({
                "error": {"message": "upstream 500", "type": "server_error"},
            }), "application/json")
            return
        if key in self.state.bad_request_keys:
            self._send(400, _json_bytes({
                "error": {"message": "bad request", "type": "invalid_request_error"},
            }), "application/json")
            return
        if key in self.state.drop_once_keys:
            self.state.drop_once_keys.discard(key)
            self.close_connection = True
            return
        if self.headers.get("X-Test-Fail") == "1":
            payload = b'{"error":{"message":"upstream limit","type":"rate_limit_error"}}'
            self._send(429, payload, "application/json",
                       headers={"Retry-After": "7"})
            return
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            data = {}
        if self.path.split("?", 1)[0].endswith("/responses"):
            self._responses(data)
            return
        authorization = self.headers.get("Authorization", "")
        key = authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""
        if key in self.state.delay_keys:
            with self.state.condition:
                self.state.delay_started += 1
                self.state.condition.notify_all()
            self.state.gate.wait(10)
        if isinstance(data, dict) and data.get("stream"):
            self._sse()
            return
        payload = _json_bytes({
            "id": "upstream-1",
            "object": "chat.completion",
            "model": data.get("model") if isinstance(data, dict) else None,
            "choices": [],
        })
        self._send(200, payload, "application/json")

    def _responses(self, data: Any) -> None:
        if self.state.wrong_shape:
            self._send(200, _json_bytes({
                "id": "chatcmpl-x", "object": "chat.completion", "choices": [],
            }), "application/json")
            return
        if isinstance(data, dict) and data.get("stream") and not self.state.force_json:
            self._responses_sse()
        else:
            self._responses_json()

    def _responses_json(self) -> None:
        if self.state.force_tool_call:
            output = [{
                "type": "function_call", "id": "fc_1", "call_id": "call_1",
                "name": "lookup", "arguments": '{"q":"x"}',
            }]
        else:
            output = [{
                "type": "message", "id": "msg_1", "role": "assistant",
                "content": [{"type": "output_text", "text": "hello"}],
            }]
        payload = _json_bytes({
            "id": "resp_test",
            "object": "response",
            "created_at": 1700000000,
            "model": "gpt-6.1-sol",
            "status": "completed",
            "output": output,
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        })
        self._send(200, payload, "application/json")

    def _responses_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.state.sse_delay:
            time.sleep(self.state.sse_delay)
        events = [{
            "type": "response.created",
            "response": {"id": "resp_test", "model": "gpt-6.1-sol",
                         "created_at": 1700000000},
        }]
        if self.state.force_tool_call:
            events.extend([
                {"type": "response.output_item.added", "item": {
                    "type": "function_call", "id": "fc_1", "call_id": "call_1",
                    "name": "lookup", "arguments": "",
                }},
                {"type": "response.function_call_arguments.delta",
                 "item_id": "fc_1", "delta": '{"q":'},
                {"type": "response.function_call_arguments.delta",
                 "item_id": "fc_1", "delta": '"x"}'},
            ])
        else:
            events.extend([
                {"type": "response.output_text.delta", "delta": "he"},
                {"type": "response.output_text.delta", "delta": "llo"},
            ])
        if not self.state.omit_completed:
            events.append({
                "type": "response.completed",
                "response": {"status": "completed",
                             "usage": {"input_tokens": 5, "output_tokens": 2,
                                       "total_tokens": 7}},
            })
        for event in events:
            data = json.dumps(event, ensure_ascii=False).encode("utf-8")
            self._chunk(b"data: " + data + b"\n\n")
        self._chunk(b"data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self._chunk(b'data: {"id":"chunk-1","choices":[]}\n\n')
        self.state.sse_started.set()
        self.state.sse_gate.wait(10)
        self._chunk(b'data: [DONE]\n\n')
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self.state.sse_done.set()

    def _chunk(self, payload: bytes) -> None:
        self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
        self.wfile.write(payload)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _send(self, status: int, payload: bytes, content_type: str,
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        self.wfile.write(payload)
        self.wfile.flush()


class FakeUpstream:
    """Локальный апстрим: записывает запросы, умеет задержки и SSE."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.calls: list[dict] = []
        self.force_tool_call = False
        self.force_json = False
        self.omit_completed = False
        self.wrong_shape = False
        self.sse_delay = 0.0
        self.rate_keys: set[str] = set()
        self.server_error_keys: set[str] = set()
        self.bad_request_keys: set[str] = set()
        self.delay_keys: set[str] = set()
        self.dead_keys: set[str] = set()
        self.drop_once_keys: set[str] = set()
        self.delay_started = 0
        self.gate = threading.Event()
        self.sse_gate = threading.Event()
        self.sse_started = threading.Event()
        self.sse_done = threading.Event()
        self.server = _UpstreamServer(self)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def record(self, method: str, path: str, headers: Any, body: bytes) -> None:
        with self.condition:
            self.calls.append({
                "method": method,
                "path": path,
                "auth": headers.get("Authorization", ""),
                "headers": {name.casefold(): value for name, value in headers.items()},
                "body": body,
            })
            self.condition.notify_all()

    def wait_delays(self, count: int, timeout: float = 3.0) -> bool:
        with self.condition:
            return self.condition.wait_for(
                lambda: self.delay_started >= count, timeout=timeout
            )

    def release_all(self) -> None:
        self.gate.set()
        self.sse_gate.set()

    def stop(self) -> None:
        self.release_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, owner: "FakeProxy") -> None:
        self.owner = owner
        super().__init__(("127.0.0.1", 0), _ProxyHandler)


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Не шуметь в stderr тестов."""

    @property
    def state(self) -> "FakeProxy":
        return self.server.owner  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def _handle(self) -> None:
        raw_length = self.headers.get("Content-Length")
        length = int(raw_length) if raw_length else 0
        body = self.rfile.read(length) if length else b""
        self.state.requests.append({
            "method": self.command,
            "path": self.path,
            "auth": self.headers.get("Authorization", ""),
            "body": body,
        })
        payload = _json_bytes({"via": "proxy", "path": self.path})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(payload)
        self.wfile.flush()


class FakeProxy:
    """HTTP-прокси на localhost: принимает absolute-form запросы."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.server = _ProxyServer(self)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


@contextlib.contextmanager
def running_pool(pool: Pool, **options: Any) -> Iterator[PoolHTTPServer]:
    server = create_server(
        pool,
        host="127.0.0.1",
        port=0,
        upstream_timeout=10.0,
        **options,
    )
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        assert not thread.is_alive(), "поток сервера не остановился"


def request(port: int, method: str, path: str, body: bytes | None = None,
            headers: dict[str, str] | None = None,
            timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        return response.status, dict(response.getheaders()), payload
    finally:
        connection.close()


def post_json(port: int, path: str, payload: dict,
              headers: dict[str, str] | None = None,
              timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    return request(port, "POST", path, _json_bytes(payload), merged, timeout)


class LoadPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "pool.sqlite3"
        write_database(self.path, loader_rows())

    def test_selects_one_active_gpt_key_dedupes_and_skips(self) -> None:
        pool = load_pool(self.path)
        self.assertEqual([item.email for item in pool.accounts],
                         ["alice@example.invalid", "bob@example.invalid"])
        alice, bob = pool.accounts
        self.assertEqual(alice.key, ALICE_ALPHA)
        self.assertEqual(alice.key_name, "alpha")
        self.assertEqual(alice.group_id, 3)
        self.assertEqual(alice.group, "GPT公益")
        self.assertEqual(alice.quota, 100)
        self.assertEqual(alice.used, 2.5)
        self.assertEqual(alice.status, "active")
        self.assertEqual(bob.email, "bob@example.invalid")
        self.assertEqual(bob.key, BOB_ONLY)
        self.assertEqual(bob.base_url, DEFAULT_BASE_URL)
        self.assertEqual(pool.skipped, 2)
        self.assertEqual(pool.model_catalog, ["gpt-6.1-sol"])
        for account in pool.accounts:
            self.assertNotIn(account.key, mask_key(account.key))
            self.assertIn("…", mask_key(account.key))

    def test_group_by_name_and_numeric_id(self) -> None:
        astra = load_pool(self.path, group="astra")
        self.assertEqual(len(astra.accounts), 3)
        self.assertEqual(astra.accounts[0].key, ALICE_ASTRA)
        self.assertEqual(astra.accounts[0].group_id, 4)
        numeric = load_pool(self.path, group="3")
        self.assertEqual([item.email for item in numeric.accounts],
                         ["alice@example.invalid", "bob@example.invalid"])
        self.assertTrue(all(item.group_id == 3 for item in numeric.accounts))

    def test_api_keys_source_dedupe_and_primary_fallback(self) -> None:
        path = Path(self.tmp.name) / "fresh.sqlite3"
        fresh = {
            "email": "fresh@example.invalid",
            "api_base_url": "https://api.example.invalid/v1",
            "api_keys": [
                {"id": 1, "name": "fresh", "group": "GPT公益", "group_id": 3,
                 "key": "sk-fresh-gpt-0001", "status": "active", "quota": 50},
                {"id": 2, "name": "fresh-astra", "group": "Astra-专属余额",
                 "group_id": 4, "key": "sk-fresh-astra-0001", "status": "active",
                 "quota": 10},
            ],
        }
        mixed = {
            "email": "mixed@example.invalid",
            "api_keys": [
                {"id": 3, "name": "same", "group": "GPT公益",
                 "key": "sk-mixed-fresh-0001", "status": "active", "quota": 20},
            ],
            "reports": {"keys": {"data": [
                key_entry("same", "GPT公益", 3, "sk-mixed-stale-0001", key_id=4),
            ]}},
        }
        masked = {
            "email": "masked@example.invalid",
            "api_key": "sk-primary-masked-0001",
            "api_key_name": "primary",
            "api_group": "GPT公益",
            "api_keys": [
                {"id": 5, "name": "masked", "group": "GPT公益", "group_id": 3,
                 "key": "sk-masked…", "status": "active", "quota": 3},
            ],
        }
        write_database(path, [
            ("fresh@example.invalid", fresh),
            ("mixed@example.invalid", mixed),
            ("masked@example.invalid", masked),
        ])
        pool = load_pool(path, group="gpt")
        self.assertEqual([item.email for item in pool.accounts],
                         ["fresh@example.invalid", "masked@example.invalid",
                          "mixed@example.invalid"])
        by_email = {item.email: item for item in pool.accounts}
        self.assertEqual(by_email["fresh@example.invalid"].key, "sk-fresh-gpt-0001")
        self.assertEqual(by_email["fresh@example.invalid"].group_id, 3)
        self.assertEqual(by_email["mixed@example.invalid"].key, "sk-mixed-fresh-0001")
        self.assertEqual(by_email["masked@example.invalid"].key,
                         "sk-primary-masked-0001")
        self.assertIsNone(by_email["masked@example.invalid"].group_id)

    def test_duplicate_email_uses_row_with_full_key(self) -> None:
        path = Path(self.tmp.name) / "duplicate.sqlite3"
        broken = {
            "email": "dup@example.invalid",
            "reports": {"keys": {"data": [
                key_entry("masked", "GPT公益", 3, DAVE_MASKED, key_id=71),
            ]}},
        }
        full = {
            "email": "DUP@example.invalid",
            "reports": {"keys": {"data": [
                key_entry("full", "GPT公益", 3, "sk-dup-full-0001", key_id=72),
            ]}},
        }
        write_database(path, [
            ("dup@example.invalid", broken),
            ("DUP@example.invalid", full),
        ])
        pool = load_pool(path, group="gpt")
        self.assertEqual(len(pool.accounts), 1)
        self.assertEqual(pool.accounts[0].email, "dup@example.invalid")
        self.assertEqual(pool.accounts[0].key, "sk-dup-full-0001")
        self.assertEqual(pool.skipped, 0)

    def test_invalid_or_missing_database_is_rejected(self) -> None:
        with self.assertRaises(PoolError):
            load_pool(Path(self.tmp.name) / "missing.sqlite3")
        with self.assertRaises(PoolError):
            load_pool(self.path, group=" ")

    def test_mask_helpers_do_not_reveal_short_values(self) -> None:
        self.assertEqual(mask_key(""), "-")
        self.assertEqual(mask_key(None), "-")
        self.assertEqual(mask_key("sk-short"), "MASKED")
        self.assertEqual(mask_key("sk-1234567890abcdef"), "sk-123…cdef")
        self.assertEqual(mask_email("alice@example.invalid"), "al***@example.invalid")
        self.assertEqual(mask_email("a@example.invalid"), "a***@example.invalid")
        self.assertEqual(mask_email("broken"), "MASKED")


class ExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "pool.sqlite3"
        write_database(self.db, loader_rows())
        self.csv_path = self.dir / "pool.csv"
        self.jsonl_path = self.dir / "pool.jsonl"

    def test_export_writes_full_keys_and_stdout_stays_masked(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([
                "--db", str(self.db),
                "--export-csv", str(self.csv_path),
                "--export-jsonl", str(self.jsonl_path),
            ])
        self.assertEqual(code, 0, err.getvalue())
        stdout = out.getvalue()
        self.assertIn(mask_key(ALICE_ALPHA), stdout)
        self.assertIn(mask_email("alice@example.invalid"), stdout)
        self.assertNotIn(ALICE_ALPHA, stdout)
        self.assertNotIn(BOB_ONLY, stdout)

        with self.csv_path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle, delimiter=";"))
        self.assertEqual(
            rows[0],
            ["email", "key_name", "group", "group_id", "quota", "used", "status", "key"],
        )
        alice = next(row for row in rows[1:] if row[0] == "alice@example.invalid")
        self.assertEqual(alice[1], "alpha")
        self.assertEqual(alice[2], "GPT公益")
        self.assertEqual(alice[3], "3")
        self.assertEqual(alice[4], "100")
        self.assertEqual(alice[5], "2.5")
        self.assertEqual(alice[6], "active")
        self.assertEqual(alice[7], ALICE_ALPHA)
        self.assertIn(ALICE_ALPHA, self.csv_path.read_text(encoding="utf-8"))

        records = [
            json.loads(line)
            for line in self.jsonl_path.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(records), 2)
        self.assertEqual(set(records[0]), {
            "email", "name", "key", "group", "group_id", "base_url",
        })
        self.assertEqual(records[0]["key"], ALICE_ALPHA)
        self.assertEqual(records[1]["key"], BOB_ONLY)
        self.assertEqual(records[1]["base_url"], DEFAULT_BASE_URL)


class StartupSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "pool.sqlite3"
        write_database(self.db, loader_rows())

    def _run(self, arguments: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", str(self.db), *arguments])
        return code, out.getvalue(), err.getvalue()

    def test_non_loopback_without_client_key_is_refused(self) -> None:
        code, out, err = self._run(["--host", "0.0.0.0", "--allow-direct"])
        self.assertNotEqual(code, 0)
        self.assertIn("client-key", err)
        self.assertNotIn("Слушаю", out)

    def test_create_server_rejects_foreign_base_url(self) -> None:
        account = AccountKeys(
            email="a@example.invalid", key_name="k", key="sk-" + "x" * 30,
            group_id=3, group="GPT公益", base_url="http://10.0.0.1/v1",
        )
        with self.assertRaises(PoolError):
            create_server(Pool(accounts=[account]), port=0)

    def test_create_server_rejects_non_loopback_proxy(self) -> None:
        with self.assertRaises(PoolError):
            create_server(Pool(accounts=[]), port=0, proxy="http://10.0.0.1:3128")
        with self.assertRaises(PoolError):
            create_server(Pool(accounts=[]), port=0, proxy="http://user:pass@127.0.0.1:9410")

    def test_require_tor_needs_proxy(self) -> None:
        code, _, err = self._run(["--require-tor", "--allow-direct"])
        self.assertNotEqual(code, 0)
        self.assertIn("proxy", err)

    def test_direct_upstream_needs_explicit_allow(self) -> None:
        code, _, err = self._run([])
        self.assertNotEqual(code, 0)
        self.assertIn("allow-direct", err)

    def test_tor_route_comparison_never_echoes_ips(self) -> None:
        proxy = "http://127.0.0.1:9410"
        with patch.object(xingchi_pool, "_fetch_ip",
                          side_effect=["203.0.113.10", "198.51.100.20"]) as fetch:
            verify_tor_route(proxy, echo_url="https://echo.invalid", timeout=1.0)
            self.assertEqual(fetch.call_args_list[0].args,
                             (None, "https://echo.invalid", 1.0))
            self.assertEqual(fetch.call_args_list[1].args,
                             (proxy, "https://echo.invalid", 1.0))
        with patch.object(xingchi_pool, "_fetch_ip",
                          side_effect=["203.0.113.10", "203.0.113.10"]):
            with self.assertRaises(PoolError) as caught:
                verify_tor_route(proxy, echo_url="https://echo.invalid")
            self.assertNotIn("203.0.113.10", str(caught.exception))
        with patch.object(xingchi_pool, "_fetch_ip",
                          side_effect=PoolError("нет связи")):
            with self.assertRaises(PoolError):
                verify_tor_route(proxy, echo_url="https://echo.invalid")


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.stop)
        self.addCleanup(self.upstream.release_all)
        self.db = Path(self.tmp.name) / "pool.sqlite3"
        write_database(self.db, loader_rows(base_url=self.upstream.base_url))
        self.pool = load_pool(self.db)
        self.assertTrue(
            all(account.base_url.startswith("http://127.0.0.1:")
                for account in self.pool.accounts),
            "все серверные тесты обязаны ходить только на localhost-фейк",
        )

    def start(self, pool: Pool | None = None, **options: Any) -> PoolHTTPServer:
        # Старые raw-proxy тесты проверяют исходный путь; мост включают явно.
        options.setdefault("chat_bridge", False)
        return self.enterContext(running_pool(pool or self.pool, **options))

    def test_models_and_health_are_local_and_secret_free(self) -> None:
        server = self.start(per_account=2, model="pool-model")
        status, headers, body = request(
            server.server_address[1], "GET", "/v1/models"
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["object"], "list")
        self.assertEqual([item["id"] for item in data["data"]], ["pool-model"])
        health_status, _, health_body = request(
            server.server_address[1], "GET", "/health"
        )
        self.assertEqual(health_status, 200)
        health = json.loads(health_body)
        self.assertEqual(health, {
            "status": "ok",
            "accounts": 2,
            "slots": 4,
            "in_flight": 0,
            "probed": 0,
            "skipped": 0,
            "model": "pool-model",
        })
        self.assertEqual(self.upstream.calls, [])
        text = (body + health_body).decode("utf-8")
        for account in self.pool.accounts:
            self.assertNotIn(account.key, text)

    def test_probe_keeps_only_live_account(self) -> None:
        dead = self.pool.accounts[1].key
        self.upstream.dead_keys.add(dead)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = probe_pool(self.pool, proxy=None, workers=2, timeout=2)
        self.assertEqual(result.probed, 2)
        self.assertEqual(result.skipped, 1)
        self.assertEqual([item.email for item in result.pool.accounts],
                         ["alice@example.invalid"])
        log = out.getvalue()
        self.assertIn(mask_email("bob@example.invalid"), log)
        self.assertIn("HTTP 401", log)
        self.assertNotIn(dead, log)
        server = self.start(
            result.pool, per_account=2, probed=result.probed,
            skipped=result.skipped,
        )
        health = json.loads(request(server.server_address[1], "GET", "/health")[2])
        self.assertEqual(health["accounts"], 1)
        self.assertEqual(health["slots"], 2)
        self.assertEqual(health["probed"], 2)
        self.assertEqual(health["skipped"], 1)

    def test_probe_retries_network_error_once(self) -> None:
        retried = self.pool.accounts[1].key
        self.upstream.drop_once_keys.add(retried)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = probe_pool(self.pool, proxy=None, workers=2, timeout=2)
        self.assertEqual(result.probed, 2)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(len(result.pool.accounts), 2)
        probe_calls = [call for call in self.upstream.calls
                       if call["method"] == "GET"]
        self.assertEqual(len(probe_calls), 3)
        self.assertNotIn(retried, out.getvalue())

    def test_no_probe_cli_keeps_both_accounts(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(xingchi_pool.PoolHTTPServer, "serve_forever",
                          return_value=None) as serve:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([
                    "--db", str(self.db),
                    "--no-probe",
                    "--allow-direct",
                    "--port", "0",
                    "--per-account", "1",
                ])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("аккаунтов: 2", out.getvalue())
        self.assertIn("Проверка ключей отключена", out.getvalue())
        serve.assert_called_once()

    def test_probe_cli_refuses_when_all_keys_are_dead(self) -> None:
        for account in self.pool.accounts:
            self.upstream.dead_keys.add(account.key)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(xingchi_pool.PoolHTTPServer, "serve_forever") as serve:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([
                    "--db", str(self.db),
                    "--allow-direct",
                    "--port", "0",
                    "--per-account", "1",
                ])
        self.assertNotEqual(code, 0)
        self.assertIn("не осталось живых", err.getvalue())
        self.assertNotIn("Слушаю", out.getvalue())
        serve.assert_not_called()
        for account in self.pool.accounts:
            self.assertNotIn(account.key, out.getvalue())
            self.assertNotIn(account.key, err.getvalue())

    def test_round_robin_rotates_accounts_and_replaces_authorization(self) -> None:
        server = self.start(per_account=1, model="pool-model", queue_timeout=2)
        port = server.server_address[1]
        body = b'{"model":"pool-model","messages":[{"role":"user","content":"hi"}]}'
        auths = []
        for _ in range(3):
            status, _, _ = request(
                port, "POST", "/v1/chat/completions", body,
                {
                    "Content-Type": "application/json",
                    "Authorization": "Bearer client-placeholder",
                    "X-Custom": "kept",
                },
            )
            self.assertEqual(status, 200)
        auths = [call["auth"] for call in self.upstream.calls]
        keys = [account.key for account in self.pool.accounts]
        self.assertEqual(auths, [
            f"Bearer {keys[0]}",
            f"Bearer {keys[1]}",
            f"Bearer {keys[0]}",
        ])
        first = self.upstream.calls[0]
        self.assertEqual(first["path"], "/v1/chat/completions")
        self.assertEqual(first["body"], body)
        self.assertEqual(first["headers"].get("x-custom"), "kept")
        self.assertNotIn("client-placeholder", first["auth"])

    def test_other_v1_path_and_query_are_forwarded(self) -> None:
        server = self.start(per_account=1, queue_timeout=2)
        status, _, _ = post_json(
            server.server_address[1], "/v1/completions?trace=1", {"prompt": "x"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.calls[0]["path"], "/v1/completions?trace=1")

    def test_responses_request_adds_codex_originator(self) -> None:
        server = self.start(per_account=1, queue_timeout=2)
        status, _, _ = post_json(
            server.server_address[1], "/v1/responses",
            {"model": "gpt-6.1-sol", "input": "hi", "stream": False},
        )
        self.assertEqual(status, 200)
        call = self.upstream.calls[0]
        self.assertEqual(call["path"], "/v1/responses")
        self.assertEqual(call["headers"].get("originator"), "codex_cli_rs")

    def test_client_originator_is_not_overridden(self) -> None:
        server = self.start(per_account=1, queue_timeout=2)
        status, _, _ = post_json(
            server.server_address[1], "/v1/responses",
            {"model": "gpt-6.1-sol", "input": "hi"},
            headers={"Originator": "custom-client"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            self.upstream.calls[0]["headers"].get("originator"), "custom-client"
        )

    def test_originator_can_be_disabled(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, originator="")
        status, _, _ = post_json(
            server.server_address[1], "/v1/responses",
            {"model": "gpt-6.1-sol", "input": "hi"},
        )
        self.assertEqual(status, 200)
        self.assertNotIn("originator", self.upstream.calls[0]["headers"])

    def test_upstream_requests_go_through_configured_proxy(self) -> None:
        proxy = FakeProxy()
        self.addCleanup(proxy.stop)
        account = AccountKeys(
            email="proxy@example.invalid",
            key_name="proxy-key",
            key="sk-proxy-account-0001",
            group_id=3,
            group="GPT公益",
            base_url="http://api.example.invalid/v1",
        )
        server = self.start(
            Pool(accounts=[account]), per_account=1, proxy=proxy.url,
            queue_timeout=2,
        )
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {"model": "x"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["via"], "proxy")
        self.assertEqual(proxy.requests[0]["path"],
                         "http://api.example.invalid/v1/chat/completions")
        self.assertEqual(proxy.requests[0]["auth"], f"Bearer {account.key}")

    def test_hundred_parallel_requests_fill_ten_accounts(self) -> None:
        accounts = [
            AccountKeys(
                email=f"user{i}@example.invalid", key_name=f"key-{i}",
                key=f"sk-{i:02d}" + "x" * 30, group_id=3, group="GPT公益",
                base_url=self.upstream.base_url,
            )
            for i in range(10)
        ]
        self.upstream.delay_keys.update(account.key for account in accounts)
        server = self.start(
            Pool(accounts=accounts), per_account=10, queue_timeout=20,
            chat_bridge=False,
        )
        results: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            status, _, _ = post_json(
                server.server_address[1], "/v1/chat/completions",
                {"model": "gpt-6.1-sol",
                 "messages": [{"role": "user", "content": "x"}]},
                timeout=30,
            )
            with lock:
                results.append(status)

        threads = [threading.Thread(target=worker) for _ in range(100)]
        for thread in threads:
            thread.start()
        self.assertTrue(
            self.upstream.wait_delays(100, timeout=10),
            f"до апстрима дошло {self.upstream.delay_started} из 100",
        )
        self.upstream.gate.set()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(results), [200] * 100)
        self.assertEqual(len(self.upstream.calls), 100)
        self.assertEqual(server.scheduler.in_flight, 0)

    def test_least_in_flight_beats_round_robin(self) -> None:
        server = self.start(per_account=2, queue_timeout=2)
        port = server.server_address[1]
        busy_key = self.pool.accounts[0].key
        self.upstream.delay_keys.add(busy_key)
        results: list[tuple[int, bytes]] = []

        def slow() -> None:
            status, _, payload = post_json(port, "/v1/chat/completions",
                                           {"model": "pool-model"})
            results.append((status, payload))

        thread = threading.Thread(target=slow, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.assertTrue(self.upstream.wait_delays(1), "медленный запрос не дошёл")
        server.scheduler._cursor = 0
        status, _, _ = post_json(port, "/v1/chat/completions", {"model": "pool-model"})
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.calls[0]["auth"], f"Bearer {busy_key}")
        self.assertEqual(self.upstream.calls[1]["auth"],
                         f"Bearer {self.pool.accounts[1].key}")
        self.upstream.gate.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0][0], 200)

    def test_per_account_limit_returns_429_after_queue_timeout(self) -> None:
        one = Pool(accounts=self.pool.accounts[:1])
        server = self.start(one, per_account=2, queue_timeout=0.25)
        port = server.server_address[1]
        self.upstream.delay_keys.add(one.accounts[0].key)
        results: list[int] = []

        def blocked() -> None:
            status, _, _ = post_json(port, "/v1/chat/completions", {"model": "x"})
            results.append(status)

        threads = [threading.Thread(target=blocked, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join, 5)
        self.assertTrue(self.upstream.wait_delays(2), "два запроса не заняли слоты")
        status, headers, payload = post_json(
            port, "/v1/chat/completions", {"model": "x"}
        )
        self.assertEqual(status, 429)
        error = json.loads(payload)["error"]
        self.assertEqual(error["type"], "rate_limit_error")
        self.assertEqual(error["code"], "queue_timeout")
        self.assertEqual(headers.get("Retry-After"), "1")
        self.assertEqual(server.scheduler.in_flight, 2)
        self.upstream.gate.set()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, [200, 200])
        self.assertTrue(wait_until(lambda: server.scheduler.in_flight == 0))

    def test_second_request_waits_for_release_then_succeeds(self) -> None:
        one = Pool(accounts=self.pool.accounts[:1])
        server = self.start(one, per_account=1, queue_timeout=5)
        port = server.server_address[1]
        self.upstream.delay_keys.add(one.accounts[0].key)
        results: list[int] = []

        def call() -> None:
            status, _, _ = post_json(port, "/v1/chat/completions", {"model": "x"})
            results.append(status)

        first = threading.Thread(target=call, daemon=True)
        first.start()
        self.addCleanup(first.join, 5)
        self.assertTrue(self.upstream.wait_delays(1))
        second = threading.Thread(target=call, daemon=True)
        second.start()
        self.addCleanup(second.join, 5)
        time.sleep(0.25)
        self.assertEqual(results, [])
        with self.upstream.condition:
            self.assertEqual(self.upstream.delay_started, 1)
        self.upstream.gate.set()
        first.join(5)
        second.join(5)
        self.assertEqual(results, [200, 200])
        self.assertTrue(wait_until(lambda: server.scheduler.in_flight == 0))

    def test_sse_is_streamed_before_upstream_finishes(self) -> None:
        one = Pool(accounts=self.pool.accounts[:1])
        server = self.start(one, per_account=1, queue_timeout=2)
        port = server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(connection.close)
        try:
            connection.request(
                "POST", "/v1/chat/completions",
                body=_json_bytes({"model": "x", "stream": True}),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", response.getheader("Content-Type", ""))
            self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
            self.assertTrue(self.upstream.sse_started.wait(2))
            first = response.read(16)
            self.assertIn(b"data:", first)
            self.assertFalse(self.upstream.sse_done.is_set(),
                             "апстрим не должен завершиться до чтения клиентом")
            self.upstream.sse_gate.set()
            rest = response.read()
            self.assertIn(b"[DONE]", first + rest)
            self.assertTrue(self.upstream.sse_done.wait(2))
        finally:
            self.upstream.sse_gate.set()
        self.assertTrue(wait_until(lambda: server.scheduler.in_flight == 0))

    def test_client_disconnect_releases_slot(self) -> None:
        one = Pool(accounts=self.pool.accounts[:1])
        server = self.start(one, per_account=1, queue_timeout=2)
        port = server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(
                "POST", "/v1/chat/completions",
                body=_json_bytes({"model": "x", "stream": True}),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(self.upstream.sse_started.wait(2))
            self.assertTrue(response.read(16))
        finally:
            connection.close()
            self.upstream.sse_gate.set()
        self.assertTrue(
            wait_until(lambda: server.scheduler.in_flight == 0, timeout=3),
            "слот не освободился после обрыва клиента",
        )
        status, _, _ = post_json(
            port, "/v1/chat/completions", {"model": "x"}, timeout=5
        )
        self.assertEqual(status, 200)

    def test_upstream_error_status_and_body_are_passed_through(self) -> None:
        server = self.start(per_account=1, queue_timeout=2)
        status, headers, payload = post_json(
            server.server_address[1],
            "/v1/chat/completions",
            {"model": "x"},
            {"X-Test-Fail": "1"},
        )
        self.assertEqual(status, 429)
        self.assertEqual(payload,
                         b'{"error":{"message":"upstream limit","type":"rate_limit_error"}}')
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(len(self.upstream.calls), 1)

    def test_client_key_protects_v1_and_health(self) -> None:
        server = self.start(per_account=1, client_key="client-secret", queue_timeout=2)
        port = server.server_address[1]
        status, headers, _ = request(port, "GET", "/v1/models")
        self.assertEqual(status, 401)
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")
        status, _, _ = request(port, "GET", "/v1/models",
                               headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        status, _, _ = request(port, "GET", "/health")
        self.assertEqual(status, 401)
        status, _, _ = request(port, "GET", "/health",
                               headers={"Authorization": "Bearer client-secret"})
        self.assertEqual(status, 200)
        status, _, _ = request(port, "GET", "/v1/models",
                               headers={"Authorization": "Bearer client-secret"})
        self.assertEqual(status, 200)
        status, _, _ = post_json(
            port, "/v1/chat/completions", {"model": "x"},
            {"Authorization": "Bearer client-secret"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.calls[0]["auth"],
                         f"Bearer {self.pool.accounts[0].key}")

    def test_chat_completions_is_bridged_to_responses(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [
                    {"role": "system", "content": "be brief"},
                    {"role": "user", "content": "hi"},
                ],
                "max_tokens": 32,
            },
        )
        self.assertEqual(status, 200)
        data = json.loads(payload)
        self.assertEqual(data["object"], "chat.completion")
        self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        self.assertEqual(data["usage"], {
            "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
        })
        call = self.upstream.calls[0]
        self.assertEqual(call["path"], "/v1/responses")
        self.assertEqual(call["headers"].get("originator"), "codex_cli_rs")
        self.assertEqual(call["auth"], f"Bearer {self.pool.accounts[0].key}")
        self.assertEqual(call["headers"].get("accept-encoding"), "identity")
        self.assertEqual(call["headers"].get("content-type"), "application/json")
        body = json.loads(call["body"])
        self.assertNotIn("messages", body)
        self.assertEqual(body["instructions"], "be brief")
        self.assertEqual(body["max_output_tokens"], 32)
        self.assertEqual(body["input"], [{"role": "user", "content": "hi"}])

    def test_chat_stream_is_translated_to_chat_chunks(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, headers, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        text = payload.decode("utf-8")
        events = [
            json.loads(line[5:].strip())
            for line in text.splitlines()
            if line.startswith("data: ") and "[DONE]" not in line
        ]
        self.assertTrue(events)
        self.assertEqual(events[0]["choices"][0]["delta"]["role"], "assistant")
        content = "".join(
            event["choices"][0]["delta"].get("content", "") for event in events
        )
        self.assertEqual(content, "hello")
        self.assertEqual(events[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(events[-1]["usage"], {
            "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
        })
        self.assertIn("data: [DONE]", text)
        upstream_body = json.loads(self.upstream.calls[0]["body"])
        self.assertTrue(upstream_body["stream"])
        self.assertEqual(self.upstream.calls[0]["path"], "/v1/responses")

    def test_chat_tool_call_is_translated_both_ways(self) -> None:
        self.upstream.force_tool_call = True
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "find"}],
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "description": "Lookup",
                        "parameters": {"type": "object"},
                    },
                }],
                "tool_choice": "auto",
            },
        )
        self.assertEqual(status, 200)
        data = json.loads(payload)
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(choice["message"]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(
            choice["message"]["tool_calls"][0]["function"]["name"], "lookup"
        )
        self.assertEqual(
            choice["message"]["tool_calls"][0]["function"]["arguments"], '{"q":"x"}'
        )
        upstream_body = json.loads(self.upstream.calls[0]["body"])
        self.assertEqual(upstream_body["tools"], [{
            "type": "function",
            "name": "lookup",
            "description": "Lookup",
            "parameters": {"type": "object"},
        }])
        self.assertEqual(upstream_body["tool_choice"], "auto")

    def test_chat_bridge_rejects_invalid_json_before_acquiring_slot(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, _, payload = request(
            server.server_address[1], "POST", "/v1/chat/completions", b"{bad",
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload)["error"]["type"], "invalid_request_error")
        self.assertEqual(self.upstream.calls, [])
        self.assertEqual(server.scheduler.in_flight, 0)

    def test_chat_bridge_stream_synthesizes_sse_from_json(self) -> None:
        self.upstream.force_json = True
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, headers, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        text = payload.decode()
        chunks = [
            json.loads(line[5:].strip())
            for line in text.splitlines()
            if line.startswith("data: ") and "[DONE]" not in line
        ]
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "hello")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertIn("data: [DONE]", text)

    def test_chat_bridge_keepalive_during_upstream_silence(self) -> None:
        self.upstream.sse_delay = 0.5
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        with patch("xingchi_pool.SSE_KEEPALIVE", 0.1):
            status, _, payload = post_json(
                server.server_address[1], "/v1/chat/completions", {
                    "model": "gpt-6.1-sol",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                },
            )
        self.assertEqual(status, 200)
        text = payload.decode()
        self.assertIn(": ping", text)
        chunks = [
            json.loads(line[5:].strip())
            for line in text.splitlines()
            if line.startswith("data: ") and "[DONE]" not in line
        ]
        content = "".join(
            chunk["choices"][0]["delta"].get("content", "") for chunk in chunks
        )
        self.assertEqual(content, "hello")
        self.assertNotIn('"error"', text)

    def test_chat_bridge_aborts_stream_without_completed(self) -> None:
        self.upstream.omit_completed = True
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        )
        self.assertEqual(status, 200)
        text = payload.decode()
        self.assertIn('"type": "upstream_error"', text)
        self.assertIn('"finish_reason":null', text)
        self.assertIn("data: [DONE]", text)

    def test_chat_bridge_rejects_non_responses_json(self) -> None:
        self.upstream.wrong_shape = True
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(payload)["error"]["type"], "upstream_error")

    def test_chat_bridge_passes_retry_after(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=True)
        status, headers, _ = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers={"X-Test-Fail": "1"},
        )
        self.assertEqual(status, 429)
        self.assertEqual(headers.get("Retry-After"), "7")

    def test_merge_is_on_by_default(self) -> None:
        args = xingchi_pool.build_parser().parse_args(["--db", "x.sqlite3"])
        self.assertTrue(args.merge)
        self.assertFalse(
            xingchi_pool.build_parser().parse_args(
                ["--db", "x.sqlite3", "--no-merge"]
            ).merge
        )

    def test_foreign_host_and_origin_are_rejected(self) -> None:
        server = self.start(per_account=1, queue_timeout=2)
        status, _, _ = request(
            server.server_address[1], "GET", "/health",
            headers={"Host": "evil.example"},
        )
        self.assertEqual(status, 403)
        status, _, _ = request(
            server.server_address[1], "GET", "/health",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        status, _, _ = request(
            server.server_address[1], "GET", "/health",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)

    def test_chat_failover_disables_dead_key_and_uses_next_account(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.dead_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["choices"][0]["message"]["content"], "hello")
        self.assertEqual(len(self.upstream.calls), 2)
        self.assertEqual(self.upstream.calls[0]["auth"], f"Bearer {first}")
        self.assertNotEqual(self.upstream.calls[1]["auth"], f"Bearer {first}")
        self.assertIn(0, server.scheduler._disabled)

    def test_disabled_key_is_not_reused_on_next_request(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.dead_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        for _ in range(2):
            status, _, _ = post_json(
                server.server_address[1], "/v1/chat/completions", {
                    "model": "gpt-6.1-sol",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.calls), 3)
        self.assertEqual(
            sum(1 for call in self.upstream.calls
                if call["auth"] == f"Bearer {first}"),
            1,
        )

    def test_chat_failover_cools_down_rate_limited_key(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.rate_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, _ = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.calls), 2)
        self.assertGreater(server.scheduler._cooldowns.get(0, 0.0), time.monotonic())

    def test_chat_failover_retries_transport_error_on_next_account(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.drop_once_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, _ = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.calls), 2)
        self.assertNotEqual(
            self.upstream.calls[1]["auth"], f"Bearer {first}"
        )

    def test_chat_failover_on_5xx_uses_next_account(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.server_error_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, _ = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.upstream.calls), 2)
        self.assertNotEqual(
            self.upstream.calls[1]["auth"], f"Bearer {first}"
        )

    def test_chat_non_retryable_400_is_passed_through(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.bad_request_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 400)
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertIn("bad request", payload.decode())

    def test_chat_all_attempts_exhausted_returns_one_final_error(self) -> None:
        for account in self.pool.accounts:
            self.upstream.dead_keys.add(account.key)
        server = self.start(per_account=1, chat_bridge=True, retries=1)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 401)
        self.assertEqual(len(self.upstream.calls), 2)
        self.assertIn("USER_INACTIVE", payload.decode())

    def test_scheduler_all_disabled_fails_fast(self) -> None:
        scheduler = xingchi_pool.Scheduler(self.pool.accounts, 1)
        for index in range(len(self.pool.accounts)):
            scheduler.disable(index)
        started = time.monotonic()
        with self.assertRaises(xingchi_pool.QueueTimeoutError):
            scheduler.acquire(1.0)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_chat_failover_can_be_disabled(self) -> None:
        first = self.pool.accounts[0].key
        self.upstream.dead_keys.add(first)
        server = self.start(per_account=1, chat_bridge=True, retries=0)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 401)
        self.assertEqual(len(self.upstream.calls), 1)
        self.assertIn("USER_INACTIVE", payload.decode())

    def test_chat_bridge_can_be_disabled(self) -> None:
        server = self.start(per_account=1, queue_timeout=2, chat_bridge=False)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {
                "model": "gpt-6.1-sol",
                "messages": [],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.upstream.calls[0]["path"], "/v1/chat/completions")
        self.assertEqual(json.loads(self.upstream.calls[0]["body"])["messages"], [])
        self.assertEqual(json.loads(payload)["object"], "chat.completion")

    def test_empty_pool_returns_503(self) -> None:
        server = self.start(Pool(accounts=[]), per_account=1, queue_timeout=0.1)
        status, _, payload = post_json(
            server.server_address[1], "/v1/chat/completions", {"model": "x"}
        )
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(payload)["error"]["type"], "service_unavailable")
        health = json.loads(request(server.server_address[1], "GET", "/health")[2])
        self.assertEqual(health["accounts"], 0)
        self.assertEqual(health["slots"], 0)

    def test_non_v1_route_is_404(self) -> None:
        server = self.start(per_account=1, queue_timeout=1)
        status, _, _ = request(server.server_address[1], "GET", "/")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
