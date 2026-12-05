"""Возобновляемые пакетные задания без повторной отправки неопределённых POST."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
import inspect
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, BinaryIO, Iterator
import uuid

from xingchi_browser_errors import BrowserControlError, BrowserInteractionRequired, BrowserUnavailable
from xingchi_api import Service
from xingchi_checkin import CheckinRunner
from xingchi_flow import FlowError, Provisioner
from xingchi_http import AccountDisabled, ApiError
from xingchi_repository import Repository, RepositoryError, encode, normalize_email, utc_now
from xingchi_reporting import ReportingRunner
from xingchi_temp import TempMailCancelled, TempMailError, TempMailRateLimited, TempMailTimeout, provider


_DISABLED_NOTE = "Аккаунт отключён на сайте и удалён из панели."


class JobError(Exception):
    """Ошибка управления заданием, не содержащая секретов."""


class _Stopped(ApiError):
    """Остановка до отправки: flow может безопасно откатить подготовленный POST."""

    def __init__(self) -> None:
        super().__init__("Операция остановлена до отправки запроса.", code="JOB_STOPPED", uncertain=False)


class _CaptchaRequired(ApiError):
    """Предыдущий одноразовый токен уже использован; запрос не отправлен."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="CAPTCHA_REQUIRED", uncertain=False)


class _ExecutorLock:
    """Настоящая ОС-блокировка: файл остаётся, блокировка исчезает при аварии."""

    def __init__(self, path: Path) -> None:
        self.stream: BinaryIO | None = None
        try:
            self.stream = open(path, "a+b")
            self.stream.seek(0, os.SEEK_END)
            if self.stream.tell() == 0:
                self.stream.write(b"\0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if self.stream is not None:
                self.stream.close()
                self.stream = None
            raise JobError("База уже занята исполнителем или ОС-блокировка недоступна.") from None

    def close(self) -> None:
        """Освободить дескриптор, не удаляя общий lock-файл."""
        if self.stream is not None:
            self.stream.close()
            self.stream = None


def _structured_captcha_error(exc: Exception) -> bool:
    """Распознать только согласованные коды API, включая отказ HTTP 403."""
    return isinstance(exc, ApiError) and exc.code in (
        "CAPTCHA_REQUIRED", "TURNSTILE_VERIFICATION_FAILED",
    )


def _mail_timeout(exc: Exception) -> bool:
    """Проверить явную cause-цепочку FlowError без текстовых эвристик."""
    if not isinstance(exc, (FlowError, TempMailTimeout)):
        return False
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, TempMailTimeout):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _captcha_error(exc: Exception) -> bool:
    if isinstance(exc, ApiError) and exc.status == 403:
        return _structured_captcha_error(exc)
    text = str(exc).casefold()
    return _structured_captcha_error(exc) or isinstance(exc, _CaptchaRequired) or any(
        word in text for word in ("captcha", "turnstile", "капч")
    )


def _unclear_error(exc: Exception) -> bool:
    text = str(exc).casefold()
    return any(word in text for word in ("неизвестен", "неизвестно", "повторная отправка", "не подтвердил"))


def _limited(exc: Exception) -> bool:
    if isinstance(exc, TempMailRateLimited):
        return True
    code = getattr(exc, "code", None)
    if code in ("EMAIL_DOMAIN_REGISTRATION_LIMIT", "RATE_LIMIT_EXCEEDED"):
        return True
    text = str(exc).casefold()
    return isinstance(exc, TempMailError) and any(word in text for word in ("429", "лимит", "rate limit"))


def _safe_error(exc: Exception) -> str:
    # Текст исключений может содержать пароль/ключ/тело ответа; в отчёт он не попадает.
    if isinstance(exc, AccountDisabled):
        return _DISABLED_NOTE
    if isinstance(exc, RepositoryError):
        return "Ошибка хранилища; выполнение остановлено до проверки базы."
    if isinstance(exc, BrowserInteractionRequired):
        return "Требуется подтверждение в браузере; этап сохранён для продолжения."
    if isinstance(exc, BrowserUnavailable):
        return "Браузер недоступен; этап сохранён для продолжения после восстановления движка."
    if isinstance(exc, BrowserControlError):
        return "Операция браузера приостановлена; этап сохранён для продолжения."
    if _mail_timeout(exc):
        return "Истёк срок ожидания кода; почтовый ящик и этап сохранены для продолжения."
    if _captcha_error(exc):
        return "Требуется свежий одноразовый токен CAPTCHA."
    if _limited(exc):
        return "Достигнут лимит API или почтового провайдера; выполнение приостановлено."
    if isinstance(exc, ApiError):
        status = exc.status
        if type(status) is int and 100 <= status <= 599:
            return f"API отклонил запрос (HTTP {status})."
        return "Запрос API завершился ошибкой; сохранённый этап сохранён."
    if isinstance(exc, TempMailError):
        return "Ошибка почтового провайдера; ящик сохранён, если был получен."
    if isinstance(exc, FlowError):
        if _unclear_error(exc):
            return "Результат операции не подтверждён; требуется сверка сохранённого состояния."
        return "Оркестратор отклонил состояние или ответ сервера."
    return "Непредвиденная ошибка элемента задания."


def _retry_deadline(value: Any) -> float:
    now = time.time()
    if isinstance(value, str):
        try:
            delay = float(value)
            if math.isfinite(delay) and delay >= 0:
                deadline = now + delay
                if math.isfinite(deadline):
                    return deadline
        except (ValueError, OverflowError):
            pass
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(now, date.timestamp())
        except (TypeError, ValueError, OverflowError):
            pass
    return now + 1.0


@dataclass
class _Runtime:
    manager: JobManager
    job_id: str
    params: dict[str, Any]
    lease: _ExecutorLock
    captcha: str | None = field(default=None, repr=False)
    stop_event: threading.Event = field(default_factory=threading.Event)
    guard: threading.Lock = field(default_factory=threading.Lock)
    thread: threading.Thread | None = None
    next_call: float = 0.0
    pause_until: float = 0.0
    fatal_error: str | None = None

    def take_captcha(self) -> str | None:
        with self.guard:
            token, self.captcha = self.captcha, None
            return token

    def abort(self, error: str) -> None:
        with self.guard:
            self.fatal_error = self.fatal_error or error
            self.stop_event.set()

    def wait_gate(self, *, reserve: bool = True) -> None:
        """Общий для worker потоков интервал и Retry-After; сеть вне mutex."""
        while not self.stop_event.is_set():
            with self.guard:
                pause = max(0.0, self.pause_until - time.time())
                delay = max(pause, self.next_call - time.monotonic()) if reserve else pause
                if delay <= 0:
                    if self.pause_until:
                        with self.manager.repo._transaction(write=True) as connection:
                            connection.execute(
                                "UPDATE jobs SET status='running',pause_until=0,updated_at=? WHERE id=?",
                                (utc_now(), self.job_id),
                            )
                        self.pause_until = 0.0
                    if reserve:
                        self.next_call = time.monotonic() + self.params["interval"]
                    return
            self.stop_event.wait(min(delay, 0.5))
        raise _Stopped()

    def reserve_lottery_draw(self) -> bool:
        """Общий durable предел POST для всех аккаунтов, retry и resume этого job."""
        with self.guard:
            with self.manager.repo._transaction(write=True) as connection:
                row = connection.execute("SELECT params_json FROM jobs WHERE id=?", (self.job_id,)).fetchone()
                if row is None:
                    raise RepositoryError("Задание отсутствует при резервировании розыгрыша.")
                params = self.manager.repo._decode(row[0])
                attempts = params.get("lottery_attempts", 0)
                if type(attempts) is not int or not 0 <= attempts < 100:
                    return False
                params["lottery_attempts"] = attempts + 1
                connection.execute("UPDATE jobs SET params_json=?,updated_at=? WHERE id=?",
                                   (encode(params), utc_now(), self.job_id))
                return True

    def rate_limited(self, exc: ApiError) -> None:
        with self.guard:
            self.pause_until = max(self.pause_until, _retry_deadline(exc.retry_after))
            with self.manager.repo._transaction(write=True) as connection:
                connection.execute(
                    "UPDATE jobs SET status='paused',pause_until=?,error=?,updated_at=? WHERE id=?",
                    (self.pause_until, "Общий лимит HTTP 429; ожидается Retry-After.", utc_now(), self.job_id),
                )


class _ApiGuard:
    """Остановка/общий лимит вокруг существующего API, без повторов POST."""

    def __init__(
        self, api: Any, runtime: _Runtime, *,
        before_lottery_draw: Callable[[], None] | None = None,
    ) -> None:
        self.api, self.runtime = api, runtime
        self.before_lottery_draw = before_lottery_draw
        self.captcha_used = False
        self.session_token: str | None = None
        self._submitting_name: str | None = None

    def before_submit(self) -> None:
        """Повторить stop/rate и durable guard после интерактивного ожидания."""
        self.runtime.wait_gate(reserve=False)
        if self._submitting_name == "draw_lottery" and self.before_lottery_draw is not None:
            self.before_lottery_draw()

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.api, name)
        if not callable(method):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            self.runtime.wait_gate()
            if name == "draw_lottery" and self.before_lottery_draw is not None:
                self.before_lottery_draw()
            position = {"check_email": 1, "login": 2, "register": 2}.get(name)
            token = kwargs.get("captcha_token")
            if position is not None and len(args) > position:
                token = args[position]
            if token is not None:
                if self.captcha_used:
                    raise _CaptchaRequired("Требуется новый токен CAPTCHA для следующей операции.")
                self.captcha_used = True
            self._submitting_name = name
            try:
                result = method(*args, **kwargs)
                if name in ("login", "register") and isinstance(result, str) and result:
                    self.session_token = result
                return result
            except ApiError as exc:
                if exc.status == 429:
                    self.runtime.rate_limited(exc)
                elif exc.status == 403 and not _structured_captcha_error(exc):
                    self.runtime.abort("API запретил доступ (HTTP 403); всё задание остановлено.")
                raise
            finally:
                self._submitting_name = None
        return call


class _MailboxGuard:
    def __init__(self, mail: Any, runtime: _Runtime, *, existing: bool) -> None:
        self.mail, self.runtime, self.existing = mail, runtime, existing

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.mail, name)
        if not callable(method):
            return method

        def call(*args: Any, **kwargs: Any) -> Any:
            if name == "new_mailbox" and self.existing:
                raise FlowError("Для существующего состояния новый ящик запрещён.")
            self.runtime.wait_gate()
            if name == "wait_code":
                try:
                    parameters = inspect.signature(method).parameters.values()
                except (ValueError, TypeError):
                    parameters = ()
                if any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    or (parameter.name == "stop_event" and parameter.kind in (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
                    )) for parameter in parameters
                ):
                    kwargs["stop_event"] = self.runtime.stop_event
            try:
                return method(*args, **kwargs)
            except TempMailCancelled:
                raise _Stopped() from None
            except ApiError as exc:
                if exc.status == 429:
                    self.runtime.rate_limited(exc)
                elif exc.status == 403:
                    self.runtime.abort("Почтовый API запретил доступ (HTTP 403); задание остановлено.")
                raise
        return call


class _ItemStore:
    """Store Provisioner/CheckinRunner: аккаунт и item фиксируются одним COMMIT."""

    def __init__(self, repo: Repository, job_id: str, item_id: str) -> None:
        self.repo, self.job_id, self.item_id = repo, job_id, item_id

    def load(self) -> dict[str, Any]:
        with self.repo._transaction() as connection:
            row = connection.execute(
                "SELECT state_json FROM job_items WHERE id=? AND job_id=?", (self.item_id, self.job_id)
            ).fetchone()
            if row is None:
                raise RepositoryError("Checkpoint элемента отсутствует.")
            return self.repo._decode(row[0])

    def require_auto_lottery(self) -> None:
        """Перечитать durable preference после rate gate прямо перед отправкой."""
        with self.repo._transaction() as connection:
            row = connection.execute(
                "SELECT a.state_json FROM accounts a JOIN job_items i "
                "ON a.site=? AND a.email=i.email WHERE i.id=? AND i.job_id=?",
                (Provisioner.SITE, self.item_id, self.job_id),
            ).fetchone()
        if row is None or self.repo._decode(row[0]).get("auto_lottery") is not True:
            raise ApiError("Автоматический розыгрыш выключен до отправки.",
                           code="AUTO_LOTTERY_DISABLED", uncertain=False)

    def append(self, full_state: dict[str, Any]) -> None:
        self.save(full_state)

    def save(self, state: dict[str, Any], *, done: bool = False) -> None:
        with self.repo._transaction(write=True) as connection:
            row = connection.execute(
                "SELECT email,status FROM job_items WHERE id=? AND job_id=?", (self.item_id, self.job_id)
            ).fetchone()
            if row is None or row["status"] != "running":
                raise RepositoryError("Элемент не принадлежит текущему исполнителю.")
            if row["email"] is not None and normalize_email(state.get("email")) != row["email"]:
                raise RepositoryError("Checkpoint пытается сменить аккаунт элемента.")
            if row["email"] is None and connection.execute(
                "SELECT 1 FROM accounts WHERE site=? AND email=?",
                (Provisioner.SITE, normalize_email(state.get("email"))),
            ).fetchone() is not None:
                raise FlowError("Провайдер повторно выдал уже сохранённый адрес; новый аккаунт запрещён.")
            # Preference принадлежит routes: stale checkpoint не перекрывает её обновление.
            latest = connection.execute(
                "SELECT state_json FROM accounts WHERE site=? AND email=?",
                (Provisioner.SITE, normalize_email(state.get("email"))),
            ).fetchone()
            preference = self.repo._decode(latest[0]).get("auto_lottery") if latest else state.get("auto_lottery")
            current = {**state, "auto_lottery": preference is True}
            clean = self.repo._upsert(connection, current)
            connection.execute(
                "UPDATE job_items SET state_json=?,email=?,stage=?,status=?,error=NULL WHERE id=?",
                (encode(clean), clean["email"], clean.get("stage"), "done" if done else "running", self.item_id),
            )
            connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", (utc_now(), self.job_id))
            self._resolve_lottery_origin(connection, clean)
        state["auto_lottery"] = clean["auto_lottery"]

    def _resolve_lottery_origin(self, connection: Any, state: dict[str, Any]) -> None:
        """Разрешить исходный item вместе с GET-сверкой другого задания."""
        resolution = state.get("lottery_resolution")
        if not isinstance(resolution, dict):
            return
        origin, operation = resolution.get("origin_item_id"), resolution.get("operation_id")
        if not isinstance(origin, str) or not isinstance(operation, str) or origin == self.item_id:
            return
        row = connection.execute(
            "SELECT state_json,job_id FROM job_items WHERE id=? AND email=?",
            (origin, state["email"]),
        ).fetchone()
        if row is None:
            return
        checkpoint = self.repo._decode(row["state_json"])
        pending = checkpoint.get("lottery_pending")
        if not isinstance(pending, dict) or pending.get("operation_id") != operation:
            return
        checkpoint.update(
            lottery_pending=None,
            lottery_completed_item=origin,
            lottery_last_draw=state.get("lottery_last_draw"),
            lottery_result=state.get("lottery_result"),
        )
        connection.execute("UPDATE job_items SET state_json=? WHERE id=?", (encode(checkpoint), origin))
        connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", (utc_now(), row["job_id"]))


class JobManager:
    """Постоянные задания и единственный фоновый исполнитель на одну SQLite-БД."""

    STATUS_ITEM_LIMIT = 200

    def __init__(
        self, repo: Repository, *, api_factory: Callable[[], Any] | None = None,
        mail_factory: Callable[[str], Any] = provider,
        execution_mode: str | None = None,
    ) -> None:
        self.repo = repo
        self.api_factory = api_factory if api_factory is not None else Service
        self._custom_api_factory = api_factory is not None
        self.execution_mode = self._execution_mode(
            execution_mode, default="http" if self._custom_api_factory else "browser",
        )
        self.mail_factory = mail_factory
        self._mutex = threading.RLock()
        self._scope_condition = threading.Condition(self._mutex)
        self._scope_count = 0
        self._scope_stop = threading.Event()
        self._browser_runtime: Any = None
        self._runtimes: dict[str, _Runtime] = {}
        self._closed = False
        self._shutdown_complete = False

    @staticmethod
    def _execution_mode(value: str | None, *, default: str) -> str:
        if value is None:
            return default
        if not isinstance(value, str) or value not in ("http", "browser"):
            raise JobError("Режим исполнения должен быть browser или http.")
        return value

    @contextmanager
    def api_scope(
        self, *, execution_mode: str | None = None,
        runtime: _Runtime | None = None, account_id: str | None = None,
    ) -> Iterator[Any]:
        """Выдать один API/контекст и освободить его до общего shutdown браузера."""
        mode = self._execution_mode(execution_mode, default=self.execution_mode)
        api: Any = None
        guarded: _ApiGuard | None = None
        body_error: BaseException | None = None

        def before_submit() -> None:
            # BrowserRuntime исполняет sync callback вне своего event loop.
            if guarded is not None:
                guarded.before_submit()
            elif self._scope_stop.is_set():
                raise _Stopped()

        with self._scope_condition:
            self._ensure_open()
            self._scope_count += 1
        try:
            if self._custom_api_factory or mode == "http":
                api = self.api_factory()
            else:
                from xingchi_browser_runtime import BrowserRuntime
                from xingchi_browser_service import BrowserService

                with self._mutex:
                    if self._browser_runtime is None:
                        self._browser_runtime = BrowserRuntime(max_contexts=8, headed=True)
                    browser_runtime = self._browser_runtime
                api = BrowserService(
                    browser_runtime,
                    stop_event=runtime.stop_event if runtime is not None else self._scope_stop,
                    before_submit=before_submit, account_id=account_id,
                )
            if runtime is not None:
                guarded = _ApiGuard(api, runtime)
            yield guarded if guarded is not None else api
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            try:
                close = getattr(api, "close", None)
                if callable(close):
                    close()
            except Exception:
                if runtime is not None:
                    # Cleanup не меняет результат операции и durable checkpoint.
                    error = "Не удалось закрыть контекст API; задание остановлено."
                    if isinstance(body_error, RepositoryError):
                        error = f"{_safe_error(body_error)} {error}"
                    runtime.abort(error)
                elif body_error is None:
                    raise
            finally:
                with self._scope_condition:
                    self._scope_count -= 1
                    self._scope_condition.notify_all()

    def browser_status(self) -> dict[str, Any]:
        """Вернуть только безопасные mode/engine/status и счётчик общего пула."""
        with self._mutex:
            runtime, closed = self._browser_runtime, self._closed
        status: dict[str, Any] = {
            "execution_mode": self.execution_mode, "engine": "camoufox",
            "status": "closed" if closed else "idle", "active_contexts": 0,
        }
        if runtime is not None and not closed:
            try:
                raw = runtime.status()
            except Exception:
                status["status"] = "unavailable"
            else:
                if isinstance(raw, dict):
                    if raw.get("engine") in ("chromium", "camoufox", "firefox"):
                        status["engine"] = raw["engine"]
                    if raw.get("status") in ("idle", "ready", "unavailable", "closed"):
                        status["status"] = raw["status"]
                    active = raw.get("active_contexts")
                    if type(active) is int and 0 <= active <= 8:
                        status["active_contexts"] = active
        return status

    @staticmethod
    def _validate_token(token: str | None) -> None:
        if token is not None and (not isinstance(token, str) or not token.strip()):
            raise JobError("Токен CAPTCHA должен быть непустой строкой.")

    @staticmethod
    def _params(
        kind: str, count: int, mail_name: str, workers: int, interval: float,
        max_attempts: int, key_name: str, group_name: str,
    ) -> dict[str, Any]:
        if kind not in ("register", "checkin", "refresh", "lottery"):
            raise JobError("Неизвестный вид задания.")
        for value, low, high, label in (
            (workers, 1, 8, "Число потоков"), (count, 1, 100000, "Количество"),
            (max_attempts, 1, 10, "Число попыток"),
        ):
            if type(value) is not int or not low <= value <= high:
                raise JobError(f"{label} должно быть целым от {low} до {high}.")
        if type(interval) not in (int, float):
            raise JobError("Интервал должен быть конечным неотрицательным числом.")
        try:
            valid_interval = math.isfinite(interval) and interval >= 0
        except OverflowError:
            valid_interval = False
        if not valid_interval:
            raise JobError("Интервал должен быть конечным неотрицательным числом.")
        for value in (mail_name, key_name, group_name):
            if not isinstance(value, str) or not value.strip():
                raise JobError("Провайдер, имя ключа и группа не могут быть пустыми.")
        return {"workers": workers, "interval": float(interval), "max_attempts": max_attempts,
                "mail_name": mail_name, "key_name": key_name, "group_name": group_name}

    def start(
        self, kind: str, *, count: int = 1, mail_name: str = "tinyhost", workers: int = 1,
        interval: float = 1.0, max_attempts: int = 3, key_name: str = "zcode-primary",
        group_name: str = "GPT公益", emails: list[str] | None = None,
        captcha_token: str | None = None, execution_mode: str | None = None,
    ) -> str:
        """Зафиксировать задание и запустить фоновый поток без сетевого вызова здесь."""
        params = self._params(kind, count, mail_name, workers, interval, max_attempts, key_name, group_name)
        params["execution_mode"] = self._execution_mode(execution_mode, default=self.execution_mode)
        self._validate_token(captcha_token)
        if kind == "register" and emails is not None:
            raise JobError("Список email предназначен для checkin/refresh/lottery; регистрацию продолжает resume.")
        selected: list[str] | None = None
        if emails is not None:
            if not isinstance(emails, (list, tuple)) or not 1 <= len(emails) <= 100000:
                raise JobError("Нужен непустой список не более 100000 email.")
            selected = [normalize_email(email) for email in emails]
            if len(set(selected)) != len(selected):
                raise JobError("Email в задании не должны повторяться.")
        with self._mutex:
            self._ensure_open()
            lease = self._acquire()
            try:
                job_id = uuid.uuid4().hex
                now = utc_now()
                with self.repo._transaction(write=True) as connection:
                    states: list[dict[str, Any]] = []
                    if kind != "register":
                        if selected is None:
                            states = [self.repo._decode(row[0]) for row in connection.execute(
                                "SELECT state_json FROM accounts ORDER BY email"
                            )]
                        else:
                            for email in selected:
                                row = connection.execute(
                                    "SELECT state_json FROM accounts WHERE site=? AND email=?", (Provisioner.SITE, email)
                                ).fetchone()
                                if row is None:
                                    raise JobError("Один из выбранных аккаунтов отсутствует в реестре.")
                                states.append(self.repo._decode(row[0]))
                        if len(states) > 100000:
                            raise JobError("Слишком много аккаунтов; выберите не более 100000 email.")
                    total = count if kind == "register" else len(states)
                    connection.execute(
                        "INSERT INTO jobs(id,kind,status,total,params_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (job_id, kind, "running", total, encode(params), now, now),
                    )
                    connection.executemany(
                        "INSERT INTO job_items(id,job_id,position,email,stage,state_json) VALUES(?,?,?,?,?,?)",
                        ((uuid.uuid4().hex, job_id, index, state.get("email"), state.get("stage"), encode(state))
                         for index, state in enumerate(states if kind != "register" else ({} for _ in range(count)))),
                    )
                self._launch(job_id, params, lease, captcha_token)
                return job_id
            except BaseException:
                lease.close()
                raise

    def resume(self, job_id: str, *, captcha_token: str | None = None) -> str:
        """Продолжить pending/waiting; running восстанавливаются только под ОС lock."""
        self._validate_token(captcha_token)
        with self._mutex:
            self._ensure_open()
            lease = self._acquire()
            try:
                with self.repo._transaction(write=True) as connection:
                    row = connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if row is None:
                        raise JobError("Задание не найдено.")
                    params = self.repo._decode(row["params_json"])
                    mode = self._execution_mode(params.get("execution_mode"), default=self.execution_mode)
                    if "execution_mode" not in params:
                        params["execution_mode"] = mode
                        connection.execute("UPDATE jobs SET params_json=? WHERE id=?", (encode(params), job_id))
                    connection.execute(
                        "UPDATE job_items SET status='pending',retry_count=0,error=NULL "
                        "WHERE job_id=? AND status IN ('running','waiting','pending')", (job_id,),
                    )
                    connection.execute(
                        "UPDATE jobs SET status='running',updated_at=?,error=NULL WHERE id=?", (utc_now(), job_id)
                    )
                    pause = row["pause_until"]
                self._launch(job_id, params, lease, captcha_token, pause_until=pause)
                return job_id
            except BaseException:
                lease.close()
                raise

    def _ensure_open(self) -> None:
        if self._closed:
            raise JobError("Менеджер заданий закрыт.")

    def _acquire(self) -> _ExecutorLock:
        return _ExecutorLock(self.repo.path.with_name(self.repo.path.name + ".executor.lock"))

    def _launch(
        self, job_id: str, params: dict[str, Any], lease: _ExecutorLock,
        token: str | None, *, pause_until: float = 0.0,
    ) -> None:
        runtime = _Runtime(self, job_id, params, lease, captcha=token, pause_until=pause_until)
        runtime.thread = threading.Thread(target=self._run, args=(runtime,), name=f"xingchi-{job_id[:8]}", daemon=True)
        self._runtimes[job_id] = runtime
        try:
            runtime.thread.start()
        except RuntimeError:
            self._runtimes.pop(job_id, None)
            with self.repo._transaction(write=True) as connection:
                connection.execute(
                    "UPDATE jobs SET status='failed',error=?,updated_at=? WHERE id=?",
                    ("Не удалось запустить фоновый поток.", utc_now(), job_id),
                )
            raise JobError("Не удалось запустить фоновый поток.") from None

    def stop(self, job_id: str) -> None:
        """Попросить свой фоновый исполнитель остановиться перед следующим запросом."""
        with self._mutex:
            runtime = self._runtimes.get(job_id)
            if runtime is not None and runtime.thread is not None and runtime.thread.is_alive():
                runtime.stop_event.set()
                return
        status = self.status(job_id)
        if status["status"] in ("running", "paused"):
            raise JobError("Задание исполняется другим менеджером; остановите его через владельца.")

    def wait(self, job_id: str, timeout: float | None = None) -> bool:
        """Дождаться завершения фонового прохода, включая переход в waiting/stopped."""
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0):
            raise JobError("Тайм-аут должен быть конечным неотрицательным числом.")
        with self._mutex:
            runtime = self._runtimes.get(job_id)
            thread = runtime.thread if runtime else None
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.status(job_id)["status"] in ("running", "paused"):
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def close(self) -> None:
        """Остановить свои задания и дождаться последнего checkpoint; повторяемо."""
        with self._mutex:
            self._closed = True
            self._scope_stop.set()
            runtimes = list(self._runtimes.values())
            for runtime in runtimes:
                runtime.stop_event.set()
        for runtime in runtimes:
            if runtime.thread is not None and runtime.thread is not threading.current_thread():
                runtime.thread.join()
        with self._scope_condition:
            while self._scope_count:
                self._scope_condition.wait()
            if not self._shutdown_complete:
                if self._browser_runtime is not None:
                    self._browser_runtime.close()
                self._shutdown_complete = True

    @staticmethod
    def _summary(connection: Any, row: Any) -> dict[str, Any]:
        counts = {key: 0 for key in ("done", "failed", "waiting", "pending", "running")}
        for group in connection.execute(
            "SELECT status,count(*) AS n FROM job_items WHERE job_id=? GROUP BY status", (row["id"],)
        ):
            if group["status"] in counts:
                counts[group["status"]] = group["n"]
        params = Repository._decode(row["params_json"])
        mode = params.get("execution_mode")
        return {"id": row["id"], "kind": row["kind"], "status": row["status"], "total": row["total"],
                "execution_mode": mode if mode in ("http", "browser") else None,
                **counts, "created_at": row["created_at"], "updated_at": row["updated_at"], "error": row["error"]}

    def jobs(self) -> list[dict[str, Any]]:
        """Сводки заданий без вложенных items и без содержимого checkpoint."""
        with self.repo._transaction() as connection:
            rows = connection.execute("SELECT * FROM jobs ORDER BY created_at DESC,id DESC").fetchall()
            return [self._summary(connection, row) for row in rows]

    def status(self, job_id: str) -> dict[str, Any]:
        """Безопасная JSON-сводка и первые 200 items с признаком has_more."""
        with self.repo._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobError("Задание не найдено.")
            result = self._summary(connection, row)
            items = connection.execute(
                "SELECT id,email,status,attempts,stage,error FROM job_items WHERE job_id=? ORDER BY position LIMIT ?",
                (job_id, self.STATUS_ITEM_LIMIT),
            ).fetchall()
            result["items"] = [dict(item) for item in items]
            for item in result["items"]:
                if item["stage"] not in Provisioner.STAGES:
                    item["stage"] = None
            result["has_more"] = row["total"] > len(items)
            return result

    def _claim(self, runtime: _Runtime) -> dict[str, Any] | None:
        with self.repo._transaction(write=True) as connection:
            if runtime.stop_event.is_set():
                return None
            row = connection.execute(
                "SELECT * FROM job_items WHERE job_id=? AND status='pending' ORDER BY position LIMIT 1",
                (runtime.job_id,),
            ).fetchone()
            if row is None:
                return None
            if row["email"] is not None:
                # Другой завершённый job мог обновить ключ/баланс после этого checkpoint.
                latest = connection.execute(
                    "SELECT state_json FROM accounts WHERE site=? AND email=?",
                    (Provisioner.SITE, row["email"]),
                ).fetchone()
                if latest is None:
                    raise RepositoryError("Аккаунт checkpoint отсутствует в реестре.")
                state = self.repo._decode(latest[0])
                checkpoint = self.repo._decode(row["state_json"])
                # Завершение относится к item и не заменяется снимком другого job.
                if checkpoint.get("lottery_completed_item") == row["id"]:
                    state["lottery_completed_item"] = row["id"]
                    if isinstance(checkpoint.get("lottery_result"), dict):
                        state["lottery_result"] = checkpoint["lottery_result"]
                connection.execute(
                    "UPDATE job_items SET state_json=?,stage=? WHERE id=?", (encode(state), state.get("stage"), row["id"])
                )
            connection.execute(
                "UPDATE job_items SET status='running',attempts=attempts+1,retry_count=retry_count+1,error=NULL "
                "WHERE id=? AND status='pending'", (row["id"],),
            )
            connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", (utc_now(), runtime.job_id))
            item = dict(row)
            item["attempts"] += 1
            item["retry_count"] += 1
            return item

    def _run(self, runtime: _Runtime) -> None:
        try:
            with self.repo._transaction() as connection:
                kind = connection.execute("SELECT kind FROM jobs WHERE id=?", (runtime.job_id,)).fetchone()[0]
            with ThreadPoolExecutor(max_workers=runtime.params["workers"], thread_name_prefix="xingchi-item") as pool:
                futures = [pool.submit(self._worker, runtime, kind) for _ in range(runtime.params["workers"])]
                for future in futures:
                    future.result()
        except Exception as exc:
            runtime.abort(_safe_error(exc))
        finally:
            try:
                with self.repo._transaction(write=True) as connection:
                    connection.execute(
                        "UPDATE job_items SET status='pending' WHERE job_id=? AND status='running'", (runtime.job_id,)
                    )
                    counts = dict(connection.execute(
                        "SELECT status,count(*) FROM job_items WHERE job_id=? GROUP BY status", (runtime.job_id,)
                    ).fetchall())
                    if runtime.fatal_error:
                        status = "failed"
                    elif runtime.stop_event.is_set():
                        status = "stopped"
                    elif counts.get("waiting"):
                        status = "waiting"
                    elif counts.get("pending"):
                        status = "stopped"
                    elif counts.get("failed"):
                        status = "completed_with_errors"
                    else:
                        status = "completed"
                    connection.execute(
                        "UPDATE jobs SET status=?,updated_at=?,error=? WHERE id=?",
                        (status, utc_now(), runtime.fatal_error, runtime.job_id),
                    )
            except RepositoryError:
                runtime.abort("Не удалось сохранить итог задания; требуется проверить SQLite-хранилище.")
            finally:
                runtime.captcha = None
                runtime.lease.close()

    def _worker(self, runtime: _Runtime, kind: str) -> None:
        try:
            while not runtime.stop_event.is_set():
                runtime.wait_gate(reserve=False)
                item = self._claim(runtime)
                if item is None:
                    return
                self._process(runtime, kind, item)
        except _Stopped:
            return
        except Exception as exc:
            runtime.abort(_safe_error(exc))

    def _process(self, runtime: _Runtime, kind: str, item: dict[str, Any]) -> None:
        store = _ItemStore(self.repo, runtime.job_id, item["id"])
        state: dict[str, Any] = {}
        try:
            state = store.load()
            token = runtime.take_captcha()
            with self.api_scope(
                execution_mode=runtime.params.get("execution_mode"), runtime=runtime,
                account_id=state.get("email"),
            ) as api:
                api.before_lottery_draw = store.require_auto_lottery if kind != "lottery" else None
                if kind == "register":
                    box = state.get("mailbox")
                    if state and isinstance(box, dict):
                        name = box.get("provider")
                        if not isinstance(name, str) or not name.strip():
                            raise FlowError("В сохранённом ящике отсутствует провайдер.")
                    elif state:
                        # Старое ручное состояние можно продолжить, но ящик не пересоздаётся.
                        name = None
                    else:
                        name = runtime.params["mail_name"]
                    mail = _MailboxGuard(self.mail_factory(name), runtime, existing=bool(state)) if name else None
                    result = Provisioner(api, store).run(
                        mailbox=mail, key_name=runtime.params["key_name"], group_name=runtime.params["group_name"],
                        captcha_token=token,
                    )
                elif kind == "checkin":
                    result = CheckinRunner(api, store).run(captcha_token=token)
                elif kind == "refresh":
                    result = self._refresh(api, store, state, token)
                elif kind == "lottery":
                    CheckinRunner._validate_saved_state(state)
                    session = api.login(state["email"], state["password"], token)
                    if not isinstance(session, str) or not session:
                        raise FlowError("Не получен токен авторизации.")
                    result = state
                else:
                    raise FlowError("Неизвестный вид сохранённого задания.")
                session = api.session_token
                if not isinstance(session, str) or not session:
                    raise FlowError("Не получен токен авторизации для отчётов.")
                reporting = ReportingRunner(api, store, error_formatter=_safe_error,
                                            reserve_draw=runtime.reserve_lottery_draw, item_id=item["id"])
                reporting.collect(result, session, balance=kind != "refresh")
                reporting.run_lottery(result, session, force=kind == "lottery")
                store.save(result, done=True)
        except AccountDisabled:
            self._disabled_account(runtime, item, state)
        except _Stopped:
            self._set_item(runtime, item["id"], "pending", None)
        except RepositoryError as exc:
            runtime.abort(_safe_error(exc))
        except Exception as exc:
            self._failed(runtime, item, store, exc)

    def _disabled_account(self, runtime: _Runtime, item: dict[str, Any], state: dict[str, Any]) -> None:
        """Удалить отключённый аккаунт и завершить элемент без повторов."""
        email = state.get("email") if isinstance(state, dict) else None
        if not isinstance(email, str) or not email.strip():
            email = item.get("email")
        if isinstance(email, str) and email.strip():
            self.repo.delete(email)
        self._set_item(
            runtime, item["id"], "done", _DISABLED_NOTE, clear_state=True,
        )

    @staticmethod
    def _refresh(api: Any, store: _ItemStore, state: dict[str, Any], captcha: str | None) -> dict[str, Any]:
        CheckinRunner._validate_saved_state(state)
        token = api.login(state["email"], state["password"], captcha)
        if not isinstance(token, str) or not token:
            raise FlowError("Не получен токен авторизации.")
        status = api.checkin_status(token)
        if not isinstance(status, dict) or type(status.get("claimed_today")) is not bool:
            raise FlowError("Некорректный статус отметки.")
        now = utc_now()
        state.update(check_in=status, check_in_checked_at=now, check_in_date=now[:10])
        store.append(state)
        try:
            profile = api.me(token)
        except ApiError as exc:
            state["balance_error"] = _safe_error(exc)
            store.append(state)
            raise
        value = profile.get("balance") if isinstance(profile, dict) else None
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if valid:
            state.update(balance=value, balance_checked_at=utc_now(), balance_error=None)
        else:
            state["balance_error"] = "API не вернул конечное числовое значение balance."
        store.append(state)
        return state

    def _set_item(self, runtime: _Runtime, item_id: str, status: str, error: str | None,
                  *, clear_state: bool = False) -> None:
        with self.repo._transaction(write=True) as connection:
            if clear_state:
                # У отключённого аккаунта не оставляем пароль/ключ в checkpoint.
                connection.execute(
                    "UPDATE job_items SET status=?,error=?,state_json='{}' "
                    "WHERE id=? AND job_id=?",
                    (status, error, item_id, runtime.job_id),
                )
            else:
                connection.execute(
                    "UPDATE job_items SET status=?,error=? WHERE id=? AND job_id=?",
                    (status, error, item_id, runtime.job_id),
                )
            connection.execute("UPDATE jobs SET updated_at=? WHERE id=?", (utc_now(), runtime.job_id))

    def _failed(self, runtime: _Runtime, item: dict[str, Any], store: _ItemStore, exc: Exception) -> None:
        error = _safe_error(exc)
        if (
            runtime.params.get("execution_mode") == "browser"
            and not isinstance(exc, BrowserControlError) and _captcha_error(exc)
        ):
            error = _safe_error(BrowserInteractionRequired())
        state = store.load()
        stage = state.get("stage")
        exhausted = item["retry_count"] >= runtime.params["max_attempts"]
        if isinstance(exc, BrowserControlError):
            if exc.code == "JOB_STOPPED":
                runtime.stop_event.set()
                self._set_item(runtime, item["id"], "pending", None)
                return
            status = "waiting"
        elif isinstance(exc, ApiError) and exc.status == 403 and not _structured_captcha_error(exc):
            runtime.abort("API запретил доступ (HTTP 403); всё задание остановлено.")
            status = "failed"
        elif _mail_timeout(exc):
            status = "waiting"
        elif _limited(exc):
            runtime.abort(error)
            status = "waiting"
        elif _captcha_error(exc):
            status = "waiting"
        elif isinstance(exc, FlowError):
            status = "waiting" if _unclear_error(exc) else "failed"
        elif stage == "registering" and not (isinstance(exc, ApiError) and exc.uncertain):
            status = "pending" if isinstance(exc, ApiError) and exc.status == 429 and not exhausted else "waiting"
        elif isinstance(exc, ApiError):
            retryable = exc.uncertain or exc.status is None or exc.status == 429 or (
                type(exc.status) is int and exc.status >= 500
            )
            if retryable and not exhausted:
                status = "pending"
            elif exc.uncertain:
                status = "waiting"
            else:
                status = "failed"
        else:
            status = "failed"
        self._set_item(runtime, item["id"], status, error)
