"""Конфигурация сетевого транспорта: локальный Tor-релей и проверка exit-IP."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import os
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence

PROXY_ENV = "XINGCHI_PROXY"
TOR_PORT_ENV = "XINGCHI_TOR_PORT"
REQUIRE_TOR_ENV = "XINGCHI_REQUIRE_TOR"

DEFAULT_ECHO_URLS: tuple[str, ...] = (
    "https://api.ipify.org",
    "https://ifconfig.me/ip",
    "https://icanhazip.com",
)
_MAX_ECHO_BODY = 256
_TRUE = frozenset({"1", "true", "yes"})


def _require_tor() -> bool:
    value = os.environ.get(REQUIRE_TOR_ENV, "").strip().lower()
    return value in _TRUE


def validate_proxy(proxy: str) -> str:
    """Пропустить только HTTP-прокси на loopback с явным портом."""
    if not isinstance(proxy, str):
        raise TypeError("Прокси должен быть строкой.")
    try:
        parts = urllib.parse.urlsplit(proxy)
        port = parts.port
    except ValueError:
        raise ValueError(
            "Прокси должен иметь вид http://127.0.0.1:<1..65535> "
            "или http://localhost:<1..65535>."
        ) from None
    allowed = (
        parts.scheme == "http"
        and parts.hostname in {"127.0.0.1", "localhost"}
        and port is not None
        and 1 <= port <= 65535
        and parts.username is None
        and parts.password is None
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )
    if not allowed:
        raise ValueError(
            "Прокси должен иметь вид http://127.0.0.1:<1..65535> "
            "или http://localhost:<1..65535>."
        )
    return proxy


def _tor_port() -> str | None:
    value = os.environ.get(TOR_PORT_ENV, "").strip()
    if not value:
        return None
    if not value.isdecimal():
        raise ValueError(f"{TOR_PORT_ENV} должен быть целым числом от 1 до 65535.")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError(f"{TOR_PORT_ENV} должен быть целым числом от 1 до 65535.")
    return f"http://127.0.0.1:{port}"


def resolve_proxy() -> str | None:
    """Вернуть прокси из env или ``None``, если транспорт прямой."""
    value = os.environ.get(PROXY_ENV, "").strip()
    if value:
        return validate_proxy(value)
    return _tor_port()


def require_proxy(proxy: str | None = None) -> str | None:
    """Проверить обязательность Tor и вернуть действующий прокси.

    Если ``proxy`` передан явно, он считается действующим транспортом;
    иначе значение берётся из окружения.
    """
    proxy = validate_proxy(proxy) if proxy is not None else resolve_proxy()
    if _require_tor() and proxy is None:
        raise RuntimeError(
            f"{REQUIRE_TOR_ENV} требует Tor, но прокси не задан: "
            f"укажите {PROXY_ENV} или {TOR_PORT_ENV}."
        )
    return proxy


_VERIFIED_ROUTE: str | None = None


def verify_required_route() -> str | None:
    """При ``XINGCHI_REQUIRE_TOR`` проверить exit до первого сетевого запроса.

    Проверка кешируется на процесс для одного и того же прокси, чтобы не делать
    лишний echo-запрос на каждый вызов.
    """
    global _VERIFIED_ROUTE
    proxy = require_proxy()
    if proxy is None:
        return None
    if _require_tor() and _VERIFIED_ROUTE != proxy:
        verify_exit(proxy)
        _VERIFIED_ROUTE = proxy
    return proxy


class _PinnedProxyHandler(urllib.request.ProxyHandler):
    """ProxyHandler без ``proxy_bypass``: NO_PROXY не должен обходить Tor."""

    def proxy_open(self, req, proxy, type):  # type: ignore[override]
        orig_type = req.type
        proxy_type, user, password, hostport = urllib.request._parse_proxy(proxy)
        if proxy_type is None:
            proxy_type = orig_type
        if user and password:
            user_pass = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(password)}"
            creds = base64.b64encode(user_pass.encode()).decode("ascii")
            req.add_header("Proxy-authorization", "Basic " + creds)
        hostport = urllib.parse.unquote(hostport)
        req.set_proxy(hostport, proxy_type)
        if orig_type == proxy_type or orig_type == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def proxy_opener(
    proxy: str | None,
    *handlers: urllib.request.BaseHandler,
) -> urllib.request.OpenerDirector:
    """Собрать opener с HTTP/HTTPS-прокси на loopback.

    Прокси обязателен и не отключается через NO_PROXY. При ``proxy=None``
    ставится пустой ProxyHandler, чтобы не подхватить HTTP(S)_PROXY из env.
    """
    if proxy is not None:
        validate_proxy(proxy)
        proxy_handler = _PinnedProxyHandler({"http": proxy, "https": proxy})
        return urllib.request.build_opener(proxy_handler, *handlers)
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *handlers)


def _fetch_ip(
    proxy: str | None,
    echo_urls: Sequence[str],
    timeout: float,
) -> str:
    opener = proxy_opener(proxy)
    error: Exception | None = None
    for url in echo_urls:
        try:
            with opener.open(url, timeout=timeout) as response:
                payload = response.read(_MAX_ECHO_BODY + 1)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            error = exc
            continue
        if len(payload) > _MAX_ECHO_BODY:
            continue
        try:
            text = payload.decode("ascii").strip()
        except UnicodeDecodeError:
            continue
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            continue
    raise RuntimeError("Не удалось получить внешний IP через echo-сервис.") from error


def verify_exit(
    proxy: str | None,
    *,
    echo_urls: Iterable[str] = DEFAULT_ECHO_URLS,
    timeout: float = 25.0,
) -> str:
    """Получить exit-IP через прокси и при необходимости сравнить с прямым."""
    if _require_tor() and proxy is None:
        raise RuntimeError(
            f"{REQUIRE_TOR_ENV} требует Tor, но прокси не задан: "
            f"укажите {PROXY_ENV} или {TOR_PORT_ENV}."
        )
    if proxy is not None:
        validate_proxy(proxy)
    urls = tuple(echo_urls)
    if not urls:
        raise ValueError("Список echo-URL не должен быть пустым.")
    proxied = _fetch_ip(proxy, urls, timeout)
    if _require_tor() and proxy is not None:
        direct = _fetch_ip(None, urls, timeout)
        if proxied == direct:
            raise RuntimeError("Маршрутизация через Tor не подтверждена.")
    return proxied
