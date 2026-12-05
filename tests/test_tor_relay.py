"""Тесты HTTP CONNECT-релея с фейковым SOCKS5-сервером, без внешней сети."""

from __future__ import annotations

import logging
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.tor_relay import TorRelay

_PIN = "xingchi-testpin"


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("сокет закрыт")
        data += chunk
    return bytes(data)


def _read_until(sock: socket.socket, marker: bytes, limit: int = 65536) -> bytes:
    data = bytearray()
    while marker not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
        if len(data) > limit:
            raise AssertionError("превышен лимит ответа")
    return bytes(data)


def _read_all(sock: socket.socket, limit: int = 65536) -> bytes:
    data = bytearray()
    while len(data) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return bytes(data)


class FakeSocks5Server:
    """Минимальный SOCKS5: username/password или no-auth, затем эхо."""

    def __init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self.pins: list[str | None] = []
        self.targets: list[tuple[str, int]] = []
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._accept = threading.Thread(target=self._run, daemon=True)
        self._accept.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            client.settimeout(5.0)
            thread = threading.Thread(target=self._handle, args=(client,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _handle(self, client: socket.socket) -> None:
        try:
            greeting = _recv_exact(client, 2)
            if greeting[0] != 5:
                return
            methods = _recv_exact(client, greeting[1])
            if 0x02 in methods:
                client.sendall(b"\x05\x02")
                _version, user_length = _recv_exact(client, 2)
                username = _recv_exact(client, user_length)
                password_length = _recv_exact(client, 1)[0]
                _recv_exact(client, password_length)
                self.pins.append(username.decode("ascii"))
                client.sendall(b"\x01\x00")
            else:
                self.pins.append(None)
                client.sendall(b"\x05\x00")
            _version, _command, _reserved, address_type = _recv_exact(client, 4)
            if address_type == 3:
                length = _recv_exact(client, 1)[0]
                host = _recv_exact(client, length).decode("ascii")
            elif address_type == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
            elif address_type == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
            else:
                return
            port = struct.unpack("!H", _recv_exact(client, 2))[0]
            self.targets.append((host, port))
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                client.sendall(chunk)
        except (OSError, EOFError):
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._accept.join(timeout=2.0)
        for thread in self._threads:
            thread.join(timeout=2.0)


class TorRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        logger = logging.getLogger("tor_relay")
        previous_level = logger.level
        logger.setLevel(logging.CRITICAL)
        self.addCleanup(logger.setLevel, previous_level)
        self.socks = FakeSocks5Server()
        self.relay = TorRelay(
            tor_port=self.socks.port,
            listen_port=0,
            pin=_PIN,
            timeout=3.0,
        )
        self.relay.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.relay.close()
        self.socks.close()
        time.sleep(0.05)
        self.assertFalse(
            any(thread.is_alive() for thread in self.relay._threads),
            "остались живые потоки релея",
        )

    def _connect(self) -> socket.socket:
        client = socket.create_connection(("127.0.0.1", self.relay.port), timeout=3.0)
        self.addCleanup(client.close)
        return client

    def test_connect_tunnel_echoes_and_forwards_pin(self) -> None:
        client = self._connect()
        client.sendall(
            b"CONNECT echo.test:443 HTTP/1.1\r\n"
            b"Host: echo.test:443\r\n\r\n"
        )
        head = _read_until(client, b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200"), head)
        client.sendall(b"ping-through-tunnel")
        self.assertEqual(_recv_exact(client, 19), b"ping-through-tunnel")
        self.assertEqual(self.socks.pins, [_PIN])
        self.assertIn(("echo.test", 443), self.socks.targets)

    def test_plain_get_is_forwarded_and_response_returned(self) -> None:
        client = self._connect()
        client.sendall(
            b"GET http://plain.test/resource?q=1 HTTP/1.1\r\n"
            b"Host: plain.test\r\n\r\n"
        )
        client.shutdown(socket.SHUT_WR)
        response = _read_all(client)
        self.assertIn(b"GET /resource?q=1 HTTP/1.1", response)
        self.assertIn(b"Connection: close", response)
        self.assertNotIn(b"http://plain.test", response)
        self.assertEqual(self.socks.pins, [_PIN])
        self.assertIn(("plain.test", 80), self.socks.targets)

    def test_origin_form_uses_host_header(self) -> None:
        client = self._connect()
        client.sendall(
            b"HEAD /health HTTP/1.1\r\nHost: origin.test:8080\r\n\r\n"
        )
        client.shutdown(socket.SHUT_WR)
        response = _read_all(client)
        self.assertIn(b"HEAD /health HTTP/1.1", response)
        self.assertIn(("origin.test", 8080), self.socks.targets)

    def test_malformed_request_is_rejected(self) -> None:
        client = self._connect()
        client.sendall(
            b"GET http://plain.test/ HTTP/1.1\r\n"
            b"Host: plain.test\r\nX: value\nInjected: yes\r\n\r\n"
        )
        response = _read_until(client, b"\r\n\r\n")
        self.assertTrue(response.startswith(b"HTTP/1.1 400"), response)

    def test_connect_without_port_is_rejected(self) -> None:
        client = self._connect()
        client.sendall(b"CONNECT echo.test HTTP/1.1\r\n\r\n")
        response = _read_until(client, b"\r\n\r\n")
        self.assertTrue(response.startswith(b"HTTP/1.1 400"), response)

    def test_busy_listen_port_is_rejected(self) -> None:
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        relay = TorRelay(
            tor_port=self.socks.port,
            listen_port=blocker.getsockname()[1],
            pin=_PIN,
        )
        with self.assertRaises(OSError):
            relay.start()

    def test_double_start_is_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            self.relay.start()

    def test_invalid_arguments_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            TorRelay(tor_port=0, listen_port=9410, pin=_PIN)
        with self.assertRaises(ValueError):
            TorRelay(tor_port=9100, listen_port=70000, pin=_PIN)
        with self.assertRaises(ValueError):
            TorRelay(tor_port=9100, listen_port=9410, pin="bad pin")
        with self.assertRaises(ValueError):
            TorRelay(tor_port=9100, listen_port=9100, pin=_PIN)
        with self.assertRaises(ValueError):
            TorRelay(
                tor_port=9100, listen_port=9410, pin=_PIN, bind="0.0.0.0",
            )


if __name__ == "__main__":
    unittest.main()
