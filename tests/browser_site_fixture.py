"""Изолированный синтетический UI/API для браузерных тестов, без внешней сети."""

from __future__ import annotations

from collections import Counter
import copy
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


@dataclass(frozen=True)
class RequestRecord:
    method: str
    path: str
    status: int
    account_id: int | None
    body_fields: tuple[str, ...] = ()
    mutation: str | None = None
    committed: bool = False
    response_dropped: bool = False


@dataclass
class _Account:
    id: int
    email: str
    password_digest: bytes = field(repr=False)
    balance: float = 3.0
    claimed_today: bool = False
    keys: list[dict[str, Any]] = field(default_factory=list, repr=False)


class BrowserSite:
    """Владеет собственным сервером, состоянием, fault-планом и безопасным журналом."""

    def __init__(self, *, widget_delay_ms: int | None = 25, email_verify_enabled: bool = False):
        if widget_delay_ms is not None and (type(widget_delay_ms) is not int or widget_delay_ms < 0):
            raise ValueError("Задержка виджета должна быть неотрицательным целым или None.")
        self.widget_delay_ms = widget_delay_ms
        self.email_verify_enabled = email_verify_enabled
        self._lock = threading.RLock()
        self._accounts: dict[str, _Account] = {}
        self._tokens: dict[str, _Account] = {}
        self._verify_sent: set[str] = set()
        self._journal: list[RequestRecord] = []
        self._faults: Counter[tuple[str, int | None]] = Counter()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._next_key = 1
        self._base_url: str | None = None

    @property
    def base_url(self) -> str:
        if self._base_url is None:
            raise RuntimeError("Синтетический сервер ещё не запущен.")
        return self._base_url

    @property
    def journal(self) -> tuple[RequestRecord, ...]:
        with self._lock:
            return tuple(self._journal)

    def account_id(self, email: str) -> int:
        with self._lock:
            return self._accounts[email].id

    def request_count(self, method: str, path: str, *, account_id: int | None = None) -> int:
        return sum(
            row.method == method and row.path == path
            and (account_id is None or row.account_id == account_id)
            for row in self.journal
        )

    def mutation_count(self, action: str, *, account_id: int | None = None) -> int:
        return sum(
            row.committed and row.mutation == action
            and (account_id is None or row.account_id == account_id)
            for row in self.journal
        )

    def drop_next_response(self, action: str, *, account_id: int | None = None) -> None:
        if action not in ("register", "checkin", "key"):
            raise ValueError("Неизвестная мутация синтетического сервера.")
        with self._lock:
            self._faults[action, account_id] += 1

    def start(self) -> BrowserSite:
        if self._server is not None:
            return self
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                self.connection.settimeout(3)

            def log_message(self, format, *args):
                # BaseHTTPRequestHandler иначе пишет URI/данные ошибок в stderr.
                pass

            def do_GET(self):
                self._serve()

            def do_POST(self):
                self._serve()

            def _serve(self):
                parsed = urlsplit(self.path)
                path = parsed.path
                body: dict[str, Any] = {}
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 <= size <= 65536 or self.headers.get("Transfer-Encoding"):
                        self._reply(413, {"code": 1, "data": None})
                        return
                    if size:
                        body = json.loads(self.rfile.read(size))
                        if not isinstance(body, dict):
                            raise ValueError("Нужен JSON object.")
                except (ValueError, UnicodeError, OSError):
                    self._reply(400, {"code": 1, "data": None})
                    return
                with fixture._lock:
                    status, payload, account, action, committed = fixture._dispatch(
                        self.command, path, parse_qs(parsed.query), body,
                        self.headers.get("Authorization", ""),
                    )
                    account_id = account.id if account is not None else None
                    drop = False
                    if committed:
                        for fault in ((action, account_id), (action, None)):
                            if fixture._faults[fault] > 0:
                                fixture._faults[fault] -= 1
                                drop = True
                                break
                    fixture._journal.append(RequestRecord(
                        method=self.command, path=path if fixture._known_path(path) else "/unknown",
                        status=status, account_id=account_id,
                        body_fields=tuple(sorted(key for key in body if key in {
                            "email", "password", "verify_code", "turnstile_token",
                            "name", "group_id", "api_key_ids",
                        })),
                        mutation=action, committed=committed, response_dropped=drop,
                    ))
                if drop:
                    # Заголовки доставляются, тело обрывается на середине: браузер
                    # получает response event и не повторяет POST.
                    self._reply(status, payload, drop=True)
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                self._reply(status, payload)

            def _reply(self, status, payload, *, drop=False):
                is_html = isinstance(payload, str)
                encoded = (payload if is_html else json.dumps(payload, ensure_ascii=False)).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "text/html; charset=utf-8" if is_html else "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; form-action 'self'; frame-src 'none'")
                    self.end_headers()
                    if drop:
                        self.wfile.write(encoded[: len(encoded) // 2])
                        self.wfile.flush()
                        return
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02},
            name="synthetic-browser-site", daemon=True,
        )
        self._thread.start()
        return self

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("Поток синтетического сервера не завершился.")

    def __enter__(self) -> BrowserSite:
        return self.start()

    def __exit__(self, *args):
        self.close()

    @staticmethod
    def _valid_email(email: Any) -> bool:
        if not isinstance(email, str) or email.count("@") != 1:
            return False
        local, domain = email.rsplit("@", 1)
        return bool(local) and not any(char.isspace() for char in email) and (
            domain.endswith(".invalid") or domain.endswith(".test")
        )

    @staticmethod
    def _known_path(path: str) -> bool:
        return path in {
            "/", "/register", "/login", "/dashboard", "/keys", "/favicon.ico", "/v1/models",
            "/api/v1/settings/public", "/api/v1/auth/register", "/api/v1/auth/login",
            "/api/v1/auth/send-verify-code", "/api/v1/auth/me", "/api/v1/user/checkin",
            "/api/v1/groups/available", "/api/v1/keys", "/api/v1/usage",
            "/api/v1/usage/stats", "/api/v1/usage/dashboard/stats",
            "/api/v1/usage/dashboard/trend", "/api/v1/usage/dashboard/models",
            "/api/v1/usage/dashboard/snapshot-v2", "/api/v1/usage/dashboard/api-keys-usage",
            "/api/v1/user/dedicated-balance", "/api/v1/user/welfare",
            "/api/v1/lottery", "/api/v1/lottery/blind-box",
        }

    def _dispatch(self, method, path, query, body, authorization):
        account = self._tokens.get(authorization.removeprefix("Bearer ")) if authorization.startswith("Bearer ") else None

        def result(data, status=200, *, action=None, committed=False, raw=False):
            payload = copy.deepcopy(data) if raw else {"code": 0 if status == 200 else 1, "data": copy.deepcopy(data)}
            return status, payload, account, action, committed

        if method == "GET" and path in ("/register", "/login"):
            return 200, self._auth_page(path == "/register"), None, None, False
        if method == "GET" and path in ("/", "/dashboard", "/keys"):
            return 200, self._dashboard_page(), None, None, False
        if method == "GET" and path == "/favicon.ico":
            return 204, "", None, None, False
        if method == "GET" and path == "/api/v1/settings/public":
            return result({
                "registration_enabled": True, "email_verify_enabled": self.email_verify_enabled,
                "invitation_code_enabled": False, "turnstile_enabled": False,
                "tencent_captcha_enabled": False, "aliyun_captcha_enabled": False,
            })
        if method == "POST" and path == "/api/v1/auth/send-verify-code":
            if not self._valid_email(body.get("email")):
                return result(None, 422)
            self._verify_sent.add(body["email"])
            return result({"sent": True})
        if method == "POST" and path in ("/api/v1/auth/register", "/api/v1/auth/login"):
            email, password = body.get("email"), body.get("password")
            if not self._valid_email(email) or not isinstance(password, str) or not password:
                return result(None, 422)
            digest = hashlib.sha256(password.encode()).digest()
            account = self._accounts.get(email)
            registering = path.endswith("/register")
            if registering:
                if account is not None:
                    return result(None, 409)
                if self.email_verify_enabled and (email not in self._verify_sent or body.get("verify_code") != "123456"):
                    return result(None, 422)
                account = _Account(id=len(self._accounts) + 1, email=email, password_digest=digest)
                self._accounts[email] = account
            elif account is None or account.password_digest != digest:
                return result(None, 401)
            token = "fixture-access-" + uuid4().hex
            self._tokens[token] = account
            return result({"access_token": token, "token_type": "Bearer", "expires_in": 3600,
                           "user": self._profile(account)},
                          action="register" if registering else None, committed=registering)
        if method == "GET" and path == "/v1/models":
            key = authorization.removeprefix("Bearer ")
            owner = next((a for a in self._accounts.values() if any(row["key"] == key for row in a.keys)), None)
            if owner is None:
                return result(None, 401)
            account = owner
            return result({"object": "list", "data": [{"id": "fixture-model", "object": "model", "owned_by": "fixture"}]}, raw=True)
        if account is None:
            return result(None, 401)
        if method == "GET" and path == "/api/v1/auth/me":
            return result(self._profile(account))
        if path == "/api/v1/user/checkin":
            if method == "GET":
                return result(self._checkin_status(account))
            if method == "POST":
                if account.claimed_today:
                    return result(None, 409)
                account.claimed_today = True
                account.balance += 0.5
                return result({"amount": 0.5, "status": self._checkin_status(account)}, action="checkin", committed=True)
        if method == "GET" and path == "/api/v1/groups/available":
            return result([{"id": 17, "name": "GPT公益", "rate_multiplier": 1.0}])
        if path == "/api/v1/keys":
            if method == "GET":
                try:
                    page, size = int(query.get("page", ["1"])[0]), int(query.get("page_size", ["100"])[0])
                except ValueError:
                    return result(None, 422)
                if page < 1 or not 1 <= size <= 100:
                    return result(None, 422)
                total = len(account.keys)
                return result({"items": account.keys[(page - 1) * size:page * size], "total": total,
                               "pages": (total + size - 1) // size})
            if method == "POST":
                name, group_id = body.get("name"), body.get("group_id")
                if not isinstance(name, str) or not name.strip() or type(group_id) is not int or group_id != 17:
                    return result(None, 422)
                key = {"id": self._next_key, "name": name, "group_id": 17, "status": "active",
                       "key": "sk-fixture-" + uuid4().hex, "created_at": "2026-11-27T00:00:00Z",
                       "expires_at": None, "last_used_at": None, "quota": None, "quota_used": 0,
                       "group": {"id": 17, "name": "GPT公益", "rate_multiplier": 1.0}}
                self._next_key += 1
                account.keys.append(key)
                return result(key, action="key", committed=True)
        if method == "POST" and path == "/api/v1/usage/dashboard/api-keys-usage":
            ids = body.get("api_key_ids")
            if not isinstance(ids, list) or any(type(value) is not int for value in ids):
                return result(None, 422)
            owned_ids = {row["id"] for row in account.keys}
            if any(value not in owned_ids for value in ids):
                return result(None, 403)
            return result({"stats": {str(value): {"today_actual_cost": 0.01, "total_actual_cost": 0.02} for value in ids}})
        if method == "GET":
            reports = self._reports(account)
            if path in reports:
                return result(reports[path])
        return result(None, 404)

    @staticmethod
    def _profile(account):
        return {"id": account.id, "email": account.email, "username": account.email.split("@")[0],
                "balance": account.balance, "status": "active"}

    @staticmethod
    def _checkin_status(account):
        return {"enabled": True, "claimed_today": account.claimed_today,
                "amount": 0.5 if account.claimed_today else 0,
                "total_amount": 0.5 if account.claimed_today else 0,
                "total_count": int(account.claimed_today)}

    @staticmethod
    def _reports(account):
        metrics = {"total_api_keys": len(account.keys), "active_api_keys": len(account.keys),
                   "total_requests": 2, "today_requests": 1, "total_tokens": 16, "today_tokens": 8,
                   "total_input_tokens": 10, "today_input_tokens": 5, "total_output_tokens": 6,
                   "today_output_tokens": 3, "total_cache_creation_tokens": 0, "today_cache_creation_tokens": 0,
                   "total_cache_read_tokens": 0, "today_cache_read_tokens": 0, "total_cost": 0.02,
                   "today_cost": 0.01, "total_actual_cost": 0.02, "today_actual_cost": 0.01,
                   "rpm": 0, "tpm": 0, "average_duration_ms": 12}
        series = {"requests": 2, "tokens": 16, "input_tokens": 10, "output_tokens": 6,
                  "cache_read_tokens": 0, "cache_creation_tokens": 0, "cost": 0.02, "actual_cost": 0.02}
        trend = [{"date": "2026-11-27", **series}]
        models = [{"model": "fixture-model", **series}]
        groups = [{"group_id": 17, "group_name": "GPT公益", **series}]
        key_identity = {"id": account.keys[0]["id"], "name": account.keys[0]["name"]} if account.keys else None
        usage = {"id": 1, "created_at": "2026-11-27T00:00:00Z", "api_key": key_identity,
                 "group": {"id": 17, "name": "GPT公益"}, "model": "fixture-model", "reasoning_effort": None,
                 "inbound_endpoint": "/v1/chat/completions", "ip_address": "127.0.0.1", "request_type": 1,
                 "stream": False, "openai_ws_mode": False, "native_compaction_v2": False, "billing_mode": 1,
                 "input_tokens": 5, "output_tokens": 3, "cache_read_tokens": 0, "cache_creation_tokens": 0,
                 "rate_multiplier": 1.0, "actual_cost": 0.01, "total_cost": 0.01,
                 "first_token_ms": None, "duration_ms": 12, "user_agent": "synthetic-fixture"}
        return {
            "/api/v1/usage/dashboard/stats": {**metrics, "by_platform": [{"platform": "fixture", **series}]},
            "/api/v1/user/dedicated-balance": {
                "enabled": True, "balance": 1.0, "week_end": None, "spend_groups": [17],
                "groups": [{"group_id": 17, "group_name": "GPT公益", "per": 1.0, "amount": 1.0,
                            "spent": 0, "next_at": None, "granted": True}],
            },
            "/api/v1/user/welfare": {"rebate": {"enabled": True, "spent": 0.02, "rebated": 0,
                "next_spend": 1.0, "next_rebate": 0.1, "reset_at": None,
                "tiers": [{"spend": 1.0, "rebate": 0.1}]}},
            "/api/v1/lottery": {"enabled": True, "available_tickets": 0, "available_blind_boxes": 0,
                "consume_per_ticket": 1.0, "consumed_toward_next": 0.02, "total_tickets": 0,
                "used_tickets": 0, "reset_at": "2026-11-28T00:00:00Z", "daily_limit": 0,
                "draws_today": 0, "remaining_today": 0, "prizes": [{"index": 0, "kind": "balance",
                    "amount": 0.5, "name": "Synthetic reward", "probability": 1.0, "weight": 1}], "recent_draws": []},
            "/api/v1/lottery/blind-box": {"enabled": True, "available": 0, "total": 0, "used": 0,
                "wheel_chance": 0, "reset_at": None, "prizes": [], "recent_opens": []},
            "/api/v1/usage": {"items": [usage], "total": 1},
            "/api/v1/usage/stats": {**metrics, "endpoints": [{"endpoint": "/v1/chat/completions", **series}]},
            "/api/v1/usage/dashboard/trend": {"trend": trend},
            "/api/v1/usage/dashboard/models": {"models": models},
            "/api/v1/usage/dashboard/snapshot-v2": {"trend": trend, "models": models, "groups": groups},
        }

    def _auth_page(self, register: bool) -> str:
        action = "register" if register else "login"
        title = "Create Account" if register else "Sign In"
        placeholder = "Create a strong password" if register else "Enter your password"
        confirm = '<label for="confirm_password">Confirm Password</label><input id="confirm_password" name="confirm_password" type="password" placeholder="Confirm your new password" required>' if register else ""
        verify = '<label for="verify_code">Verification Code</label><input id="verify_code" name="verify_code" placeholder="Enter verification code" inputmode="numeric" maxlength="6"><button id="send-code" type="button">Send Code</button>' if register and self.email_verify_enabled else ""
        delay = json.dumps(self.widget_delay_ms)
        return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font:16px system-ui;background:#f8fafc;color:#172033}}main{{max-width:420px;margin:48px auto;padding:32px;background:white}}label,input,button{{display:block;margin:12px 0}}input{{box-sizing:border-box;width:100%;padding:10px}}button{{padding:10px 18px}}</style></head><body><main><h1>{title}</h1>
<form id="auth-form"><label for="email">Email</label><input id="email" name="email" type="email" placeholder="Enter your email" required>
<label for="password">Password</label><input id="password" name="password" type="password" placeholder="{placeholder}" required>{confirm}{verify}
<div id="fixture-widget" data-testid="fixture-widget" role="status" data-state="pending" aria-label="Synthetic readiness">Preparing synthetic widget</div>
<input type="hidden" name="cf-turnstile-response" value=""><button id="submit" type="submit" disabled>{title}</button><p id="error" role="alert"></p></form></main>
<script>
const form = document.querySelector('form');
const button = document.getElementById('submit');
const widget = document.getElementById('fixture-widget');
const delay = {delay};
if (delay !== null) setTimeout(() => {{
  form.elements['cf-turnstile-response'].value = 'synthetic-ready';
  widget.dataset.state = 'ready'; widget.textContent = 'Synthetic widget ready'; button.disabled = false;
}}, delay);
const sendCode = document.getElementById('send-code');
if (sendCode) sendCode.addEventListener('click', async () => {{
  try {{
    const response = await fetch('/api/v1/auth/send-verify-code', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{email:form.elements.email.value}})}});
    document.getElementById('error').textContent = response.ok ? 'Verification code sent' : 'Verification unavailable';
  }} catch (_) {{ document.getElementById('error').textContent = 'Connection interrupted'; }}
}});
form.addEventListener('submit', async event => {{
  event.preventDefault();
  if (widget.dataset.state !== 'ready') return;
  const fields = form.elements;
  if (fields.confirm_password && fields.password.value !== fields.confirm_password.value) {{ document.getElementById('error').textContent = 'Passwords do not match'; return; }}
  button.disabled = true;
  const body = {{email:fields.email.value, password:fields.password.value}};
  if (fields.verify_code && fields.verify_code.value) body.verify_code = fields.verify_code.value;
  try {{
    const response = await fetch('/api/v1/auth/{action}', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify(body)}});
    const payload = await response.json();
    if (!response.ok || payload.code !== 0) throw new Error('Authentication failed');
    localStorage.setItem('access_token', payload.data.access_token);
    window.location.assign('/dashboard');
  }} catch (_) {{ document.getElementById('error').textContent = 'Authentication could not be confirmed'; button.disabled = false; }}
}});
</script></body></html>'''

    @staticmethod
    def _dashboard_page() -> str:
        return '''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Synthetic dashboard</title></head><body>
<h1>Dashboard</h1><p id="account" role="status">Loading account</p><script>
const token = localStorage.getItem('access_token');
if (token) fetch('/api/v1/auth/me', {headers:{Authorization:'Bearer ' + token}})
.then(response => response.json()).then(payload => {
  document.getElementById('account').textContent = payload.code === 0 ? payload.data.email : 'Not signed in';
}).catch(() => { document.getElementById('account').textContent = 'Account unavailable'; });
else document.getElementById('account').textContent = 'Not signed in';
</script></body></html>'''
