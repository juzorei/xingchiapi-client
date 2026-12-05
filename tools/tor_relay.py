"""HTTP CONNECT-релей в Tor с пиннингом circuit через SOCKS-username.

Релей слушает только loopback и проксирует каждый запрос через
``socks5h://127.0.0.1:<tor-port>`` с фиксированным username. Tor с включённым
``IsolateSOCKSAuth`` держит такой поток в отдельном circuit, поэтому браузер,
HTTP-клиент и почтовые провайдеры, направленные на один релей, используют один
exit-IP.

Запуск::

    python tools/tor_relay.py --tor-port 9100 --listen-port 9410 \
        --pin xingchi-<random>
"""

from __future__ import annotations

import argparse
import logging
import math
import re
import socket
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass

LOGGER = logging.getLogger("tor_relay")

_MAX_HEAD = 64 * 1024
_BUFSIZE = 64 * 1024
_JOIN_TIMEOUT = 2.0
# PySocks передаёт username только вместе с непустым паролем.
_SOCKS_PASSWORD = "x"
_PIN = re.compile(r"[A-Za-z0-9._~-]{1,255}\Z")
_METHOD = re.compile(rb"[A-Za-z][A-Za-z0-9_-]*\Z")
_LOOPBACK = frozenset({"127.0.0.1", "localhost"})


class RelayError(Exception):
    """Релей не может начать работу или потерял транспорт."""


class _HttpError(Exception):
    """Клиенту нужно вернуть короткий HTTP-ответ об ошибке."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class _Request:
    method: str
    target: bytes
    version: str
    headers: tuple[bytes, ...]


@dataclass(frozen=True)
class _ForwardTarget:
    host: str
    port: int
    request_target: bytes


def _load_socks():
    """Загрузить PySocks только в момент запуска релея."""
    try:
        import socks
    except ImportError as exc:
        raise RelayError("Установите PySocks (requirements-tor.txt).") from exc
    return socks


def _close_quietly(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def _shutdown_write(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def _read_head(sock: socket.socket, timeout: float) -> tuple[bytes, bytes]:
    """Прочитать заголовки до пустой строки, вернуть их и уже полученное тело."""
    sock.settimeout(timeout)
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(_BUFSIZE)
        if not chunk:
            raise _HttpError(400, "Bad Request")
        data += chunk
        if len(data) > _MAX_HEAD:
            raise _HttpError(431, "Request Header Fields Too Large")
    end = data.index(b"\r\n\r\n") + 4
    return bytes(data[:end]), bytes(data[end:])


def _parse_request(head: bytes) -> _Request:
    lines = head[:-4].split(b"\r\n")
    try:
        method_raw, target, version_raw = lines[0].split(b" ")
    except ValueError:
        raise _HttpError(400, "Bad Request") from None
    if not method_raw or not target or not version_raw:
        raise _HttpError(400, "Bad Request")
    if b"\r" in target or b"\n" in target:
        raise _HttpError(400, "Bad Request")
    if not _METHOD.fullmatch(method_raw):
        raise _HttpError(400, "Bad Request")
    try:
        method = method_raw.decode("ascii")
        version = version_raw.decode("ascii")
    except UnicodeDecodeError:
        raise _HttpError(400, "Bad Request") from None
    if version not in ("HTTP/1.0", "HTTP/1.1"):
        raise _HttpError(400, "Bad Request")
    headers: list[bytes] = []
    for line in lines[1:]:
        if (
            not line
            or line[:1] in (b" ", b"\t")
            or b":" not in line
            or b"\r" in line
            or b"\n" in line
        ):
            raise _HttpError(400, "Bad Request")
        headers.append(line)
    return _Request(method.upper(), target, version, tuple(headers))


def _header(headers: tuple[bytes, ...], name: bytes) -> bytes | None:
    for line in headers:
        header_name, _, value = line.partition(b":")
        if header_name.strip().lower() == name:
            return value.strip()
    return None


def _valid_port(port: int | None, default: int | None = None) -> int:
    if port is None:
        if default is None:
            raise _HttpError(400, "Bad Request")
        return default
    if not 1 <= port <= 65535:
        raise _HttpError(400, "Bad Request")
    return port


def _parse_authority(target: bytes) -> tuple[str, int]:
    """Разобрать authority-form ``host:port`` из CONNECT."""
    try:
        value = target.decode("ascii")
    except UnicodeDecodeError:
        raise _HttpError(400, "Bad Request") from None
    try:
        parts = urllib.parse.urlsplit("//" + value)
        port = parts.port
    except ValueError:
        raise _HttpError(400, "Bad Request") from None
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise _HttpError(400, "Bad Request")
    return parts.hostname, _valid_port(port)


def _split_hostport(value: bytes) -> tuple[str, int]:
    try:
        text = value.decode("ascii")
        parts = urllib.parse.urlsplit("//" + text)
        host = parts.hostname
        port = parts.port
    except (UnicodeDecodeError, ValueError):
        raise _HttpError(400, "Bad Request") from None
    if (
        not host
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise _HttpError(400, "Bad Request")
    return host, _valid_port(port, 80)


def _parse_forward_target(request: _Request) -> _ForwardTarget:
    """Привести absolute-form или origin-form к адресу и origin-form."""
    if request.target.startswith(b"https://"):
        raise _HttpError(501, "Not Implemented")
    if request.target.startswith(b"http://"):
        try:
            parts = urllib.parse.urlsplit(request.target.decode("latin-1"))
            port = _valid_port(parts.port, 80)
        except ValueError:
            raise _HttpError(400, "Bad Request") from None
        if not parts.hostname or parts.username is not None or parts.password is not None:
            raise _HttpError(400, "Bad Request")
        if parts.fragment:
            raise _HttpError(400, "Bad Request")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return _ForwardTarget(parts.hostname, port, path.encode("latin-1"))
    if request.target.startswith(b"/"):
        host_value = _header(request.headers, b"host")
        if not host_value:
            raise _HttpError(400, "Bad Request")
        host, port = _split_hostport(host_value)
        return _ForwardTarget(host, port, request.target)
    raise _HttpError(400, "Bad Request")


def _format_authority(host: str, port: int) -> bytes:
    if ":" in host:
        name = f"[{host}]".encode("ascii")
    else:
        try:
            name = host.encode("idna")
        except UnicodeError:
            name = host.encode("ascii", "replace")
    return name + b":" + str(port).encode("ascii")


def _forward_head(request: _Request, target: _ForwardTarget) -> bytes:
    """Собрать заголовки для origin-сервера с принудительным Connection: close."""
    lines = [request.method.encode("ascii") + b" " + target.request_target + b" " +
             request.version.encode("ascii")]
    has_host = False
    for line in request.headers:
        name = line.partition(b":")[0].strip().lower()
        if name in (b"connection", b"keep-alive", b"proxy-connection", b"proxy-authorization"):
            continue
        if name == b"host":
            has_host = True
        lines.append(line)
    if not has_host:
        lines.append(b"Host: " + _format_authority(target.host, target.port))
    lines.append(b"Connection: close")
    return b"\r\n".join(lines) + b"\r\n\r\n"


def _send_error(sock: socket.socket, status: int, reason: str) -> None:
    body = reason.encode("ascii", "replace")
    response = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii") + body
    try:
        sock.sendall(response)
    except OSError:
        pass


def _relay_bidirectional(
    client: socket.socket,
    remote: socket.socket,
    initial: bytes = b"",
) -> None:
    """Перекачивать байты в обе стороны до EOF, тайм-аута или ошибки."""

    def pump(src: socket.socket, dst: socket.socket, first: bytes) -> None:
        try:
            if first:
                dst.sendall(first)
            while True:
                chunk = src.recv(_BUFSIZE)
                if not chunk:
                    break
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            _shutdown_write(dst)

    helper = threading.Thread(target=pump, args=(client, remote, initial), daemon=True)
    helper.start()
    try:
        while True:
            chunk = remote.recv(_BUFSIZE)
            if not chunk:
                break
            client.sendall(chunk)
    except OSError:
        pass
    finally:
        _shutdown_write(client)
        _close_quietly(remote)
        _close_quietly(client)
        helper.join(timeout=_JOIN_TIMEOUT)


def _socks_connect(
    host: str,
    port: int,
    *,
    tor_port: int,
    pin: str,
    timeout: float,
) -> socket.socket:
    """Открыть соединение через локальный Tor SOCKS5 с нужным username."""
    socks = _load_socks()
    sock = socks.socksocket()
    sock.set_proxy(
        socks.SOCKS5,
        "127.0.0.1",
        tor_port,
        rdns=True,
        username=pin,
        password=_SOCKS_PASSWORD,
    )
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
    except Exception:
        _close_quietly(sock)
        raise
    return sock


class TorRelay:
    """Поток на соединение, HTTP CONNECT и обычные HTTP-запросы через Tor."""

    def __init__(
        self,
        *,
        tor_port: int,
        listen_port: int,
        pin: str,
        bind: str = "127.0.0.1",
        timeout: float = 30.0,
    ) -> None:
        if type(tor_port) is not int or not 1 <= tor_port <= 65535:
            raise ValueError("Порт Tor должен быть целым от 1 до 65535.")
        if type(listen_port) is not int or not 0 <= listen_port <= 65535:
            raise ValueError("Порт релея должен быть целым от 0 до 65535.")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Тайм-аут должен быть конечным положительным числом.")
        if bind not in _LOOPBACK:
            raise ValueError("Релей разрешено слушать только на 127.0.0.1.")
        if not isinstance(pin, str) or not _PIN.fullmatch(pin):
            raise ValueError(
                "PIN должен состоять из 1–255 символов A-Z, a-z, 0-9, точки, "
                "подчёркивания, тире или тильды."
            )
        if listen_port and listen_port == tor_port:
            raise ValueError("Порт релея не должен совпадать с портом Tor.")
        self.tor_port = tor_port
        self.listen_port = listen_port
        self.pin = pin
        self.bind = "127.0.0.1"
        self.timeout = float(timeout)

        self._listener: socket.socket | None = None
        self._port = listen_port
        self._stop_event = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._connections: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()

    @property
    def port(self) -> int:
        """Фактический порт; полезен при ``listen_port=0``."""
        return self._port

    def start(self) -> None:
        """Проверить PySocks, занять порт и запустить приём соединений."""
        if self._listener is not None:
            raise RuntimeError("Релей уже запущен.")
        _load_socks()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind((self.bind, self.listen_port))
            listener.listen(64)
            listener.settimeout(0.2)
        except OSError:
            _close_quietly(listener)
            raise
        self._listener = listener
        self._port = listener.getsockname()[1]
        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self.serve_forever,
            name="tor-relay-accept",
            daemon=True,
        )
        self._accept_thread.start()

    def serve_forever(self) -> None:
        """Принимать соединения до ``close()``."""
        listener = self._listener
        if listener is None:
            raise RuntimeError("Сначала вызовите start().")
        while not self._stop_event.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            client.settimeout(self.timeout)
            thread = threading.Thread(
                target=self._handle,
                args=(client,),
                name="tor-relay-conn",
                daemon=True,
            )
            with self._lock:
                if self._stop_event.is_set():
                    _close_quietly(client)
                    break
                self._connections.add(client)
                self._threads.add(thread)
            thread.start()

    def join(self) -> None:
        """Ждать остановки релея."""
        self._stop_event.wait()

    def close(self) -> None:
        """Остановить приём, разорвать активные соединения и дождаться потоков."""
        self._stop_event.set()
        with self._lock:
            listener, self._listener = self._listener, None
            connections = list(self._connections)
            threads = list(self._threads)
        _close_quietly(listener)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            _close_quietly(connection)
        current = threading.current_thread()
        accept_thread = self._accept_thread
        if accept_thread is not None and accept_thread is not current:
            accept_thread.join(timeout=_JOIN_TIMEOUT)
        deadline = time.monotonic() + _JOIN_TIMEOUT
        while True:
            alive = [thread for thread in threads if thread is not current and thread.is_alive()]
            if not alive or time.monotonic() >= deadline:
                break
            for thread in alive:
                thread.join(timeout=0.05)

    def _connect(self, host: str, port: int) -> socket.socket:
        try:
            return _socks_connect(
                host,
                port,
                tor_port=self.tor_port,
                pin=self.pin,
                timeout=self.timeout,
            )
        except RelayError:
            raise
        except Exception:  # noqa: BLE001 - ответ клиенту не должен раскрывать SOCKS-ошибку
            raise _HttpError(502, "Bad Gateway") from None

    def _handle(self, client: socket.socket) -> None:
        remote: socket.socket | None = None
        try:
            head, rest = _read_head(client, self.timeout)
            request = _parse_request(head)
            if request.method == "CONNECT":
                host, port = _parse_authority(request.target)
                LOGGER.info("CONNECT %s:%d", host, port)
                remote = self._connect(host, port)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                target = _parse_forward_target(request)
                LOGGER.info("%s %s", request.method, target.host)
                remote = self._connect(target.host, target.port)
                remote.sendall(_forward_head(request, target))
            # Туннель установлен: 30-секундный idle-timeout больше не нужен,
            # иначе долгие SSE/HTTP-потоки рвутся на паузе upstream.
            client.settimeout(None)
            remote.settimeout(None)
            _relay_bidirectional(client, remote, rest)
        except _HttpError as exc:
            LOGGER.warning("HTTP %d %s", exc.status, exc.reason)
            _send_error(client, exc.status, exc.reason)
        except RelayError as exc:
            LOGGER.error("%s", exc)
        except OSError:
            pass
        finally:
            _close_quietly(remote)
            _close_quietly(client)
            with self._lock:
                self._connections.discard(client)
                self._threads.discard(threading.current_thread())


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="HTTP CONNECT-релей в Tor с пиннингом SOCKS-username.",
    )
    parser.add_argument("--tor-port", type=int, required=True, help="порт Tor SOCKS5")
    parser.add_argument("--listen-port", type=int, required=True, help="порт релея")
    parser.add_argument("--pin", required=True, help="SOCKS-username для circuit")
    parser.add_argument(
        "--bind", default="127.0.0.1", help="адрес прослушивания (только 127.0.0.1)",
    )
    parser.add_argument(
        "--timeout", type=float, default=30.0,
        help="тайм-аут установки соединения и чтения заголовков, секунды",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        relay = TorRelay(
            tor_port=args.tor_port,
            listen_port=args.listen_port,
            pin=args.pin,
            bind=args.bind,
            timeout=args.timeout,
        )
        relay.start()
    except (ValueError, RelayError, OSError) as exc:
        LOGGER.error("Не удалось запустить релей: %s", exc)
        return 2
    LOGGER.info(
        "Релей слушает http://%s:%d -> socks5h://127.0.0.1:%d",
        relay.bind,
        relay.port,
        relay.tor_port,
    )
    try:
        relay.join()
    except KeyboardInterrupt:
        LOGGER.info("Остановка релея.")
    finally:
        relay.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
