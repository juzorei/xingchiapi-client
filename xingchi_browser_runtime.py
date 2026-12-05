"""Потокобезопасный владелец Camoufox и изолированных browser contexts."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import sys
import threading
import time
import uuid
from pathlib import Path
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeAlias

from xingchi_browser_errors import (
    BrowserControlError,
    BrowserStopped,
    BrowserUnavailable,
)
from xingchi_http import ApiError
from xingchi_tor import require_proxy, resolve_proxy


JSONValue: TypeAlias = (
    None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
)
BrowserOperation: TypeAlias = Callable[["BrowserSession"], Awaitable[JSONValue]]


class BrowserSession:
    """Сеансовые данные для одной изолированной browser lease."""

    def __init__(
        self,
        context: Any,
        page: Any,
        *,
        stop_event: Any = None,
        before_submit: Callable[[], Any] | None = None,
    ) -> None:
        self.context = context
        self.page = page
        self.ref = uuid.uuid4().hex
        self.auth_token: str | None = None
        self.data: dict[str, Any] = {}
        self._stop_event = stop_event
        self._before_submit = before_submit
        self._deadline: float | None = None
        self._mutating = False
        self._may_have_submitted = False
        self._lease_state: _LeaseState | None = None

    async def checkpoint(self) -> None:
        """Проверить stop/deadline и выполнить пред-submit callback вне owner loop."""
        self._check_control_state()
        callback = self._before_submit
        if callback is not None:
            try:
                await asyncio.to_thread(self._invoke_before_submit, callback)
            except BrowserControlError:
                raise
            except Exception:
                raise BrowserControlError(
                    "Не удалось выполнить пред-submit проверку.",
                    code="BROWSER_CHECKPOINT_FAILED",
                    uncertain=self._mutating and self._may_have_submitted,
                ) from None
        self._check_control_state()
        self._may_have_submitted = True

    @staticmethod
    def _invoke_before_submit(callback: Callable[[], Any]) -> None:
        result = callback()
        if inspect.isawaitable(result):
            asyncio.run(result)

    def _begin_call(self, *, deadline: float | None, mutating: bool) -> None:
        self._deadline = deadline
        self._mutating = mutating
        self._may_have_submitted = False

    def _end_call(self) -> None:
        self._deadline = None
        self._mutating = False
        self._may_have_submitted = False

    def _check_control_state(self) -> None:
        state = self._lease_state
        if state is None or state.closed or state.closing:
            raise BrowserUnavailable()
        if self._stop_event is not None and self._stop_event.is_set():
            if self._mutating and self._may_have_submitted:
                raise ApiError(
                    "Результат браузерной операции неизвестен.",
                    code="BROWSER_RESULT_UNCERTAIN",
                    uncertain=True,
                )
            raise BrowserStopped()
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise ApiError(
                "Истекло время ожидания браузерной операции.",
                code="BROWSER_TIMEOUT",
                uncertain=self._mutating and self._may_have_submitted,
            )


@dataclass(slots=True)
class _LeaseState:
    lease_id: str
    context: Any
    page: Any
    session: BrowserSession
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_operation: asyncio.Task[Any] | None = None
    closing: bool = False
    closed: bool = False
    context_closed: bool = False
    slot_released: bool = False


class BrowserLease:
    """Синхронный lease handle; browser objects остаются на owner loop."""

    def __init__(self, runtime: BrowserRuntime, lease_id: str) -> None:
        self._runtime = runtime
        self._lease_id = lease_id

    def __enter__(self) -> BrowserLease:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    def call(
        self,
        operation: BrowserOperation,
        *,
        mutating: bool = False,
        timeout: float | None = None,
    ) -> JSONValue:
        """Синхронно выполнить async operation в browser owner loop."""
        return self._runtime._call(self._lease_id, operation, mutating=mutating, timeout=timeout)

    def close(self) -> None:
        """Закрыть только context этой lease и дождаться drain операции."""
        self._runtime._close_lease(self._lease_id)


class BrowserRuntime:
    """Один browser, один asyncio owner loop и ограниченное число contexts."""

    ENGINE = "camoufox"
    _CAMOUFOX_BUILD = "official/158.0.1-beta.41"
    _OWNER_START_TIMEOUT = 10.0

    def __init__(
        self,
        *,
        max_contexts: int = 8,
        launch_factory: Callable[[], Any] | None = None,
        headed: bool = True,
        proxy: str | None = None,
    ) -> None:
        if type(max_contexts) is not int or max_contexts < 1:
            raise ValueError("max_contexts должен быть положительным целым числом.")
        if launch_factory is not None and not callable(launch_factory):
            raise TypeError("launch_factory должен быть вызываемым объектом.")
        if type(headed) is not bool:
            raise TypeError("headed должен иметь тип bool.")
        self.max_contexts = max_contexts
        self._launch_factory = launch_factory
        self._headed = headed
        self._proxy = require_proxy(
            proxy if proxy is not None else resolve_proxy()
        )

        self._condition = threading.Condition()
        self._owner_ready = threading.Event()
        self._shutdown_done = threading.Event()
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._owner_thread: threading.Thread | None = None
        self._owner_error = False
        self._closed = False
        self._closing = False
        self._launch_state = "idle"
        self._reservations = 0
        self._active_ids: set[str] = set()

        self._browser: Any = None
        self._browser_exit: Callable[..., Any] | None = None
        self._launch_lock: asyncio.Lock | None = None
        self._leases: dict[str, _LeaseState] = {}

    def open_account(
        self,
        *,
        stop_event: Any = None,
        before_submit: Callable[[], Any] | None = None,
        account_id: str | None = None,
    ) -> BrowserLease:
        """Открыть изолированные context/page после получения слота."""
        del account_id
        if stop_event is not None and not callable(getattr(stop_event, "is_set", None)):
            raise TypeError("stop_event должен предоставлять is_set().")
        if before_submit is not None and not callable(before_submit):
            raise TypeError("before_submit должен быть вызываемым объектом.")
        self._ensure_not_owner_thread()

        with self._condition:
            while True:
                if self._closed or self._closing:
                    raise BrowserUnavailable()
                if self._is_stopped(stop_event):
                    raise BrowserStopped()
                used = len(self._active_ids) + self._reservations
                if used < self.max_contexts:
                    self._reservations += 1
                    break
                self._condition.wait(timeout=0.1)

        try:
            self._ensure_owner()
            lease_id = self._submit(
                self._open_lease_owner(stop_event=stop_event, before_submit=before_submit)
            )
            return BrowserLease(self, lease_id)
        except ApiError:
            raise
        except Exception:
            raise BrowserUnavailable() from None
        finally:
            with self._condition:
                self._reservations -= 1
                self._condition.notify_all()

    def status(self) -> dict[str, str | int]:
        """Вернуть только безопасные агрегированные runtime-поля."""
        with self._condition:
            if self._closed:
                status = "closed"
            elif self._launch_state == "unavailable" or self._owner_error:
                status = "unavailable"
            elif self._launch_state == "ready":
                status = "ready"
            else:
                status = "idle"
            return {
                "engine": self.ENGINE,
                "status": status,
                "active_contexts": len(self._active_ids),
            }

    def close(self) -> None:
        """Закрыть contexts/browser и завершить owner thread."""
        self._ensure_not_owner_thread()
        with self._condition:
            if self._closed:
                already_closed = True
                owner_thread = self._owner_thread
            elif self._closing:
                already_closed = False
                owner_thread = self._owner_thread
                wait_for_close = True
            else:
                self._closing = True
                self._closed = True
                self._condition.notify_all()
                already_closed = False
                owner_thread = self._owner_thread
                wait_for_close = False

        if already_closed:
            if owner_thread is not None and owner_thread.is_alive():
                self._shutdown_done.wait()
                owner_thread.join()
            return
        if "wait_for_close" in locals() and wait_for_close:
            self._shutdown_done.wait()
            return

        with self._condition:
            while self._reservations:
                self._condition.wait(timeout=0.1)
            owner_thread = self._owner_thread
            owner_loop = self._owner_loop

        cleanup_failed = False
        if owner_thread is not None and owner_loop is not None and owner_thread.is_alive():
            try:
                self._submit(self._shutdown_owner(), allow_closed=True)
            except ApiError:
                cleanup_failed = True
            except Exception:
                cleanup_failed = True
            finally:
                owner_loop.call_soon_threadsafe(owner_loop.stop)
                owner_thread.join()
        else:
            self._shutdown_done.set()

        if cleanup_failed:
            raise BrowserUnavailable("Не удалось корректно завершить browser runtime.")

    def _call(
        self,
        lease_id: str,
        operation: BrowserOperation,
        *,
        mutating: bool,
        timeout: float | None,
    ) -> JSONValue:
        if not callable(operation):
            raise TypeError("operation должен быть вызываемым async-объектом.")
        if type(mutating) is not bool:
            raise TypeError("mutating должен иметь тип bool.")
        if timeout is not None and (
            type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
        ):
            raise ValueError("timeout должен быть конечным положительным числом.")
        with self._condition:
            if self._closed or lease_id not in self._active_ids:
                raise BrowserUnavailable()
        self._ensure_not_owner_thread()
        return self._submit(
            self._call_owner(lease_id, operation, mutating=mutating, timeout=timeout)
        )

    def _close_lease(self, lease_id: str) -> None:
        self._ensure_not_owner_thread()
        with self._condition:
            active = lease_id in self._active_ids
            closed = self._closed
            owner_thread = self._owner_thread
        if not active:
            return
        if closed:
            if owner_thread is not None:
                self._shutdown_done.wait()
            return
        self._submit(self._close_lease_owner(lease_id))

    def _ensure_owner(self) -> None:
        with self._condition:
            if self._closed or self._closing:
                raise BrowserUnavailable()
            if self._owner_thread is None:
                self._owner_ready.clear()
                thread = threading.Thread(
                    target=self._owner_main,
                    name="xingchi-browser-owner",
                    daemon=False,
                )
                self._owner_thread = thread
                thread.start()
        if not self._owner_ready.wait(self._OWNER_START_TIMEOUT):
            raise BrowserUnavailable()
        with self._condition:
            if self._owner_error or self._owner_loop is None:
                raise BrowserUnavailable()

    def _owner_main(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        try:
            if sys.platform == "win32" and hasattr(asyncio, "ProactorEventLoop"):
                loop = asyncio.ProactorEventLoop()
            else:
                loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self._condition:
                self._owner_loop = loop
            self._owner_ready.set()
            loop.run_forever()
        except Exception:
            with self._condition:
                self._owner_error = True
                if not self._closed:
                    self._launch_state = "unavailable"
            self._owner_ready.set()
        finally:
            if loop is not None:
                try:
                    loop.close()
                except Exception:
                    with self._condition:
                        self._owner_error = True
            asyncio.set_event_loop(None)
            self._shutdown_done.set()
            with self._condition:
                self._condition.notify_all()

    def _submit(self, coroutine: Awaitable[Any], *, allow_closed: bool = False) -> Any:
        with self._condition:
            loop = self._owner_loop
            if loop is None or (self._closed and not allow_closed):
                if inspect.iscoroutine(coroutine):
                    coroutine.close()
                raise BrowserUnavailable()
            thread = self._owner_thread
        if thread is not None and threading.current_thread() is thread:
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            raise BrowserControlError("Синхронный вызов из owner loop запрещён.")
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, loop)
            return future.result()
        except ApiError:
            raise
        except Exception:
            raise BrowserUnavailable() from None

    @staticmethod
    def _preflight_camoufox() -> None:
        try:
            from camoufox.pkgman import INSTALL_DIR, Version, selected_launch_path

            if not INSTALL_DIR.is_dir():
                raise BrowserUnavailable(
                    "Camoufox build отсутствует в локальном cache; установите pinned build заранее."
                )
            executable = Path(selected_launch_path(BrowserRuntime._CAMOUFOX_BUILD))
            version = Version.from_path(executable.parent)
            if not executable.is_file() or not version.is_supported():
                raise BrowserUnavailable(
                    "Локальный Camoufox build отсутствует или не поддерживается."
                )
        except BrowserUnavailable:
            raise
        except Exception:
            raise BrowserUnavailable(
                "Локальный pinned Camoufox build недоступен."
            ) from None

    async def _ensure_browser_owner(self) -> None:
        if self._launch_lock is None:
            self._launch_lock = asyncio.Lock()
        async with self._launch_lock:
            if self._launch_state == "ready":
                return
            if self._launch_state == "unavailable":
                raise BrowserUnavailable()
            self._launch_state = "launching"
            try:
                if self._launch_factory is None:
                    self._preflight_camoufox()
                    from camoufox.async_api import AsyncCamoufox

                    options: dict[str, Any] = {
                        "headless": not self._headed,
                        "browser": self._CAMOUFOX_BUILD,
                    }
                    if self._proxy is not None:
                        options["proxy"] = {"server": self._proxy}
                    created = AsyncCamoufox(**options)
                else:
                    created = self._launch_factory()
                if inspect.isawaitable(created):
                    created = await created
                enter = getattr(created, "__aenter__", None)
                if callable(enter):
                    browser = await enter()
                    exit_method = getattr(created, "__aexit__", None)
                    self._browser_exit = exit_method if callable(exit_method) else None
                else:
                    browser = created
                    self._browser_exit = None
                if browser is None:
                    raise RuntimeError("Browser factory returned no browser")
                self._browser = browser
                self._launch_state = "ready"
            except Exception:
                self._browser = None
                self._browser_exit = None
                self._launch_state = "unavailable"
                raise BrowserUnavailable() from None

    async def _open_lease_owner(
        self,
        *,
        stop_event: Any,
        before_submit: Callable[[], Any] | None,
    ) -> str:
        await self._ensure_browser_owner()
        context: Any = None
        page: Any = None
        try:
            context = await self._await_if_needed(self._browser.new_context())
            page = await self._await_if_needed(context.new_page())
        except Exception:
            cleanup_failed = False
            if context is not None:
                try:
                    await self._await_if_needed(context.close())
                except Exception:
                    cleanup_failed = True
            if cleanup_failed:
                lease_id = uuid.uuid4().hex
                session = BrowserSession(
                    context,
                    page,
                    stop_event=stop_event,
                    before_submit=before_submit,
                )
                state = _LeaseState(lease_id, context, page, session)
                session._lease_state = state
                self._leases[lease_id] = state
                with self._condition:
                    self._active_ids.add(lease_id)
                    self._condition.notify_all()
                raise BrowserUnavailable(
                    "Не удалось очистить незавершённый browser context."
                ) from None
            raise BrowserUnavailable("Не удалось открыть browser context.") from None

        lease_id = uuid.uuid4().hex
        session = BrowserSession(
            context,
            page,
            stop_event=stop_event,
            before_submit=before_submit,
        )
        state = _LeaseState(lease_id, context, page, session)
        session._lease_state = state
        self._leases[lease_id] = state
        with self._condition:
            self._active_ids.add(lease_id)
            self._condition.notify_all()
        return lease_id

    async def _call_owner(
        self,
        lease_id: str,
        operation: BrowserOperation,
        *,
        mutating: bool,
        timeout: float | None,
    ) -> JSONValue:
        state = self._leases.get(lease_id)
        if state is None or state.closed or state.closing:
            raise BrowserUnavailable()
        async with state.command_lock:
            if state.closed or state.closing:
                raise BrowserUnavailable()
            deadline = time.monotonic() + timeout if timeout is not None else None
            state.session._begin_call(deadline=deadline, mutating=mutating)
            task = asyncio.create_task(self._invoke(operation, state.session))
            state.active_operation = task
            try:
                if timeout is None:
                    result = await task
                else:
                    done, _ = await asyncio.wait({task}, timeout=timeout)
                    if not done:
                        cleanup_failed = await self._close_state_owner(state, from_call=True)
                        error = ApiError(
                            "Истекло время ожидания браузерной операции.",
                            code="BROWSER_TIMEOUT",
                            uncertain=mutating and state.session._may_have_submitted,
                        )
                        if cleanup_failed:
                            raise ApiError(
                                "Не удалось подтвердить результат браузерной операции.",
                                code="BROWSER_RESULT_UNCERTAIN",
                                uncertain=mutating and state.session._may_have_submitted,
                            ) from None
                        raise error
                    result = task.result()
                return self._json_result(result)
            except BrowserStopped as exc:
                uncertain = exc.uncertain or (mutating and state.session._may_have_submitted)
                cleanup_failed = await self._close_state_owner(state, from_call=True)
                if cleanup_failed:
                    raise BrowserUnavailable(
                        "Не удалось завершить остановленный browser context.",
                        uncertain=uncertain,
                    ) from None
                if uncertain:
                    raise BrowserStopped(uncertain=True) from None
                raise exc
            except ApiError as exc:
                if exc.code in ("JOB_STOPPED", "BROWSER_TIMEOUT", "BROWSER_RESULT_UNCERTAIN"):
                    cleanup_failed = await self._close_state_owner(state, from_call=True)
                    if cleanup_failed:
                        raise ApiError(
                            "Не удалось подтвердить результат браузерной операции.",
                            code="BROWSER_RESULT_UNCERTAIN",
                            uncertain=mutating and state.session._may_have_submitted,
                        ) from None
                raise self._safe_api_error(
                    exc,
                    mutating=mutating,
                    may_have_submitted=state.session._may_have_submitted,
                ) from None
            except asyncio.CancelledError:
                cleanup_failed = await self._close_state_owner(state, from_call=True)
                raise ApiError(
                    "Браузерная операция была прервана.",
                    code="BROWSER_OPERATION_INTERRUPTED",
                    uncertain=mutating and state.session._may_have_submitted or cleanup_failed,
                ) from None
            except Exception:
                raise ApiError(
                    "Браузерная операция завершилась ошибкой.",
                    code="BROWSER_OPERATION_FAILED",
                    uncertain=mutating and state.session._may_have_submitted,
                ) from None
            finally:
                if state.active_operation is task and task.done():
                    state.active_operation = None
                state.session._end_call()

    @staticmethod
    async def _invoke(operation: BrowserOperation, session: BrowserSession) -> JSONValue:
        result = operation(session)
        if not inspect.isawaitable(result):
            raise TypeError("Browser operation must be awaitable")
        return await result

    async def _close_lease_owner(self, lease_id: str) -> None:
        state = self._leases.get(lease_id)
        if state is None:
            return
        if await self._close_state_owner(state):
            raise BrowserUnavailable("Не удалось корректно закрыть browser context.")

    async def _close_state_owner(self, state: _LeaseState, *, from_call: bool = False) -> bool:
        del from_call
        cleanup_failed = False
        async with state.close_lock:
            if state.closed:
                return False
            state.closing = True
            if not state.context_closed:
                try:
                    await self._await_if_needed(state.context.close())
                except Exception:
                    cleanup_failed = True
                else:
                    state.context_closed = True

        if cleanup_failed:
            return True

        active = state.active_operation
        if active is not None and active is not asyncio.current_task() and not active.done():
            await asyncio.gather(active, return_exceptions=True)

        async with state.close_lock:
            if state.closed:
                return False
            if not state.context_closed:
                return True
            state.closed = True
            self._leases.pop(state.lease_id, None)
            self._release_active(state)
        return False

    def _release_active(self, state: _LeaseState) -> None:
        if state.slot_released:
            return
        state.slot_released = True
        with self._condition:
            self._active_ids.discard(state.lease_id)
            self._condition.notify_all()

    async def _shutdown_owner(self) -> None:
        for state in tuple(self._leases.values()):
            await self._close_state_owner(state)

        cleanup_failed = False
        browser_closed = self._browser is None
        if self._browser is not None:
            try:
                if self._browser_exit is not None:
                    await self._await_if_needed(self._browser_exit(None, None, None))
                else:
                    close = getattr(self._browser, "close", None)
                    if callable(close):
                        await self._await_if_needed(close())
                browser_closed = True
            except Exception:
                cleanup_failed = True
            finally:
                self._browser = None
                self._browser_exit = None

        if browser_closed:
            states = tuple(self._leases.values())
            active_operations = [
                state.active_operation for state in states
                if state.active_operation is not None
                and state.active_operation is not asyncio.current_task()
                and not state.active_operation.done()
            ]
            if active_operations:
                await asyncio.gather(*active_operations, return_exceptions=True)
            for state in states:
                async with state.close_lock:
                    state.context_closed = True
                    state.closed = True
                    self._leases.pop(state.lease_id, None)
                    self._release_active(state)

        with self._condition:
            self._launch_state = "closed"
            self._condition.notify_all()
        if cleanup_failed:
            raise BrowserUnavailable("Не удалось корректно закрыть browser runtime.")

    @staticmethod
    async def _await_if_needed(value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    @staticmethod
    def _json_result(value: Any) -> JSONValue:
        try:
            encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
            normalized = json.loads(encoded)
        except (TypeError, ValueError, OverflowError):
            raise ApiError(
                "Результат browser operation не является JSON-совместимым.",
                code="BROWSER_INVALID_RESULT",
                uncertain=False,
            ) from None
        if not BrowserRuntime._is_json_value(normalized):
            raise ApiError(
                "Результат browser operation не является JSON-совместимым.",
                code="BROWSER_INVALID_RESULT",
                uncertain=False,
            )
        return normalized

    @staticmethod
    def _is_json_value(value: Any) -> bool:
        if value is None or isinstance(value, (bool, int, str)):
            return True
        if isinstance(value, float):
            return math.isfinite(value)
        if isinstance(value, list):
            return all(BrowserRuntime._is_json_value(item) for item in value)
        if isinstance(value, dict):
            return all(
                isinstance(key, str) and BrowserRuntime._is_json_value(item)
                for key, item in value.items()
            )
        return False

    @staticmethod
    def _safe_api_error(
        error: ApiError,
        *,
        mutating: bool,
        may_have_submitted: bool,
    ) -> ApiError:
        confirmed_http_refusal = error.status is not None and not error.uncertain
        confirmed_app_refusal = type(error.code) is int and error.code != 0 and not error.uncertain
        uncertain = error.uncertain or (
            mutating
            and may_have_submitted
            and not (confirmed_http_refusal or confirmed_app_refusal)
        )
        if isinstance(error, BrowserStopped) and not uncertain:
            return BrowserStopped()
        if isinstance(error, BrowserControlError) and not uncertain:
            return error
        return ApiError(
            "Браузерная операция завершилась ошибкой.",
            status=error.status,
            code=error.code,
            uncertain=uncertain,
            retry_after=error.retry_after,
        )

    @staticmethod
    def _is_stopped(stop_event: Any) -> bool:
        return stop_event is not None and bool(stop_event.is_set())

    def _ensure_not_owner_thread(self) -> None:
        thread = self._owner_thread
        if thread is not None and threading.current_thread() is thread:
            raise BrowserControlError("Синхронный вызов из owner loop запрещён.")
