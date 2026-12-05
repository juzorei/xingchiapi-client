from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch


class FakeDriverError(RuntimeError):
    pass


class FakeContext:
    def __init__(self, context_id: int) -> None:
        self.context_id = context_id
        self.closed = False
        self.close_calls = 0
        self.close_event = asyncio.Event()
        self.close_started = threading.Event()
        self.close_release: threading.Event | None = None
        self.fail_close = False
        self.pages: list[FakePage] = []

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.close_calls += 1
        self.close_started.set()
        if self.close_release is not None:
            await asyncio.to_thread(self.close_release.wait, 1.0)
        if self.fail_close:
            raise FakeDriverError("synthetic-private-driver-detail")
        self.closed = True
        self.close_event.set()


class FakePage:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.submit_started = asyncio.Event()
        self.submit_started_sync = threading.Event()
        self.submit_finished = False
        self.submit_calls = 0

    async def submit_until_context_closes(self) -> None:
        self.submit_calls += 1
        self.submit_started.set()
        self.submit_started_sync.set()
        await self.context.close_event.wait()
        self.submit_finished = True
        raise FakeDriverError("synthetic-private-driver-detail")


class FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []
        self.closed = False
        self.close_calls = 0

    async def new_context(self) -> FakeContext:
        context = FakeContext(len(self.contexts) + 1)
        self.contexts.append(context)
        return context

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class FakeLaunchFactory:
    def __init__(self) -> None:
        self.browser = FakeBrowser()
        self.calls = 0

    def __call__(self) -> FakeBrowser:
        self.calls += 1
        return self.browser


class BrowserErrorContractTests(unittest.TestCase):
    def test_control_errors_share_api_error_contract_and_safe_codes(self) -> None:
        from xingchi_browser_errors import (
            BrowserControlError,
            BrowserInteractionRequired,
            BrowserUnavailable,
        )
        from xingchi_http import ApiError

        self.assertTrue(issubclass(BrowserControlError, ApiError))
        interaction = BrowserInteractionRequired()
        unavailable = BrowserUnavailable()
        self.assertEqual(interaction.code, "BROWSER_INTERACTION_REQUIRED")
        self.assertFalse(interaction.uncertain)
        self.assertEqual(unavailable.code, "BROWSER_UNAVAILABLE")
        self.assertFalse(unavailable.uncertain)


class BrowserRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        from xingchi_browser_runtime import BrowserRuntime

        self.factory = FakeLaunchFactory()
        self.runtime = BrowserRuntime(launch_factory=self.factory)
        self.addCleanup(self.runtime.close)

    def test_open_launches_once_and_gives_each_lease_an_isolated_context(self) -> None:
        first = self.runtime.open_account(account_id="account-a")
        second = self.runtime.open_account(account_id="account-b")

        first_context_id = first.call(
            lambda session: self._context_result(session), timeout=1.0
        )
        second_context_id = second.call(
            lambda session: self._context_result(session), timeout=1.0
        )

        self.assertEqual(self.factory.calls, 1)
        self.assertNotEqual(first_context_id, second_context_id)
        self.assertEqual(len(self.factory.browser.contexts), 2)
        self.assertEqual(self.runtime.status(), {
            "engine": "camoufox",
            "status": "ready",
            "active_contexts": 2,
        })
        first.close()
        second.close()

    @staticmethod
    async def _context_result(session: Any) -> dict[str, int]:
        return {"context_id": session.context.context_id}

    def test_operations_run_on_owner_loop_and_are_serialized_per_lease(self) -> None:
        lease = self.runtime.open_account()
        active = 0
        maximum_active = 0
        order: list[str] = []
        owner_threads: list[int] = []

        async def operation(session: Any) -> dict[str, bool]:
            nonlocal active, maximum_active
            owner_threads.append(threading.get_ident())
            active += 1
            maximum_active = max(maximum_active, active)
            order.append("start")
            await asyncio.sleep(0.025)
            order.append("end")
            active -= 1
            return {"ok": True}

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(lease.call, operation, timeout=1.0)
            second = pool.submit(lease.call, operation, timeout=1.0)
            self.assertEqual(first.result(timeout=2.0), {"ok": True})
            self.assertEqual(second.result(timeout=2.0), {"ok": True})

        self.assertEqual(maximum_active, 1)
        self.assertEqual(order, ["start", "end", "start", "end"])
        self.assertEqual(len(set(owner_threads)), 1)
        self.assertNotEqual(owner_threads[0], threading.get_ident())

    def test_different_leases_execute_concurrently_on_the_shared_owner_loop(self) -> None:
        first_lease = self.runtime.open_account()
        second_lease = self.runtime.open_account()
        arrivals = 0
        gate: asyncio.Event | None = None

        async def rendezvous(session: Any) -> dict[str, bool]:
            nonlocal arrivals, gate
            if gate is None:
                gate = asyncio.Event()
            arrivals += 1
            if arrivals == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=0.5)
            return {"met": True}

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(first_lease.call, rendezvous, timeout=1.0)
            second = pool.submit(second_lease.call, rendezvous, timeout=1.0)
            self.assertEqual(first.result(timeout=2.0), {"met": True})
            self.assertEqual(second.result(timeout=2.0), {"met": True})

    def test_context_cap_waits_until_a_lease_releases_its_slot(self) -> None:
        from xingchi_browser_runtime import BrowserRuntime

        factory = FakeLaunchFactory()
        runtime = BrowserRuntime(max_contexts=1, launch_factory=factory)
        self.addCleanup(runtime.close)
        first = runtime.open_account()
        entered = threading.Event()
        returned: list[Any] = []

        def open_second() -> None:
            entered.set()
            returned.append(runtime.open_account())

        thread = threading.Thread(target=open_second)
        thread.start()
        self.assertTrue(entered.wait(1.0))
        time.sleep(0.05)
        self.assertEqual(len(factory.browser.contexts), 1)
        first.close()
        thread.join(1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(returned), 1)
        self.assertEqual(len(factory.browser.contexts), 2)
        returned[0].close()

    def test_checkpoint_runs_before_submit_callback_off_the_owner_loop(self) -> None:
        callback_threads: list[int] = []
        operation_threads: list[int] = []

        def before_submit() -> None:
            callback_threads.append(threading.get_ident())
            time.sleep(0.02)

        lease = self.runtime.open_account(before_submit=before_submit)

        async def operation(session: Any) -> dict[str, bool]:
            operation_threads.append(threading.get_ident())
            await session.checkpoint()
            return {"submitted": True}

        self.assertEqual(lease.call(operation, timeout=1.0), {"submitted": True})
        self.assertEqual(len(callback_threads), 1)
        self.assertNotEqual(callback_threads[0], operation_threads[0])

    def test_stop_during_pre_submit_callback_prevents_the_submit(self) -> None:
        from xingchi_http import ApiError

        stop_event = threading.Event()
        callback_started = threading.Event()
        callback_release = threading.Event()
        callback_threads: list[int] = []

        def before_submit() -> None:
            callback_threads.append(threading.get_ident())
            callback_started.set()
            callback_release.wait(1.0)

        lease = self.runtime.open_account(
            stop_event=stop_event,
            before_submit=before_submit,
        )
        submit_calls: list[int] = []
        failures: list[BaseException] = []

        async def operation(session: Any) -> dict[str, bool]:
            await session.checkpoint()
            submit_calls.append(1)
            return {"submitted": True}

        def run_call() -> None:
            try:
                lease.call(operation, mutating=True, timeout=1.0)
            except BaseException as exc:
                failures.append(exc)

        thread = threading.Thread(target=run_call)
        thread.start()
        self.assertTrue(callback_started.wait(1.0))
        stop_event.set()
        callback_release.set()
        thread.join(1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(submit_calls, [])
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], ApiError)
        self.assertEqual(failures[0].code, "JOB_STOPPED")
        self.assertFalse(failures[0].uncertain)
        self.assertNotEqual(callback_threads[0], threading.get_ident())

    def test_mutating_timeout_closes_only_its_context_and_drains_the_operation(self) -> None:
        from xingchi_http import ApiError

        timed_lease = self.runtime.open_account()
        other_lease = self.runtime.open_account()
        timed_context = self.factory.browser.contexts[0]
        other_context = self.factory.browser.contexts[1]
        page = timed_context.pages[0]

        async def blocked_submit(session: Any) -> dict[str, bool]:
            await session.checkpoint()
            await session.page.submit_until_context_closes()
            return {"submitted": True}

        with self.assertRaises(ApiError) as caught:
            timed_lease.call(blocked_submit, mutating=True, timeout=0.04)

        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("synthetic-private-driver-detail", str(caught.exception))
        self.assertTrue(timed_context.closed)
        self.assertEqual(timed_context.close_calls, 1)
        self.assertTrue(page.submit_finished)
        self.assertFalse(other_context.closed)
        self.assertEqual(self.runtime.status()["active_contexts"], 1)
        self.assertEqual(other_lease.call(self._context_result), {"context_id": 2})

    def test_browser_objects_cannot_escape_as_call_results(self) -> None:
        from xingchi_http import ApiError

        lease = self.runtime.open_account()

        async def return_page(session: Any) -> Any:
            return session.page

        with self.assertRaises(ApiError) as caught:
            lease.call(return_page, timeout=1.0)

        self.assertNotIn("FakePage", str(caught.exception))
        self.assertEqual(lease.call(self._context_result), {"context_id": 1})

    def test_mutating_failure_before_checkpoint_is_definite(self) -> None:
        from xingchi_http import ApiError

        lease = self.runtime.open_account()

        async def fail_before_submit(session: Any) -> None:
            raise FakeDriverError("synthetic-private-driver-detail")

        with self.assertRaises(ApiError) as caught:
            lease.call(fail_before_submit, mutating=True, timeout=1.0)

        self.assertFalse(caught.exception.uncertain)
        self.assertNotIn("synthetic-private-driver-detail", str(caught.exception))

    def test_async_before_submit_callback_runs_off_the_owner_loop(self) -> None:
        callback_threads: list[int] = []
        operation_threads: list[int] = []

        async def before_submit() -> None:
            callback_threads.append(threading.get_ident())
            await asyncio.sleep(0)

        lease = self.runtime.open_account(before_submit=before_submit)

        async def operation(session: Any) -> dict[str, bool]:
            operation_threads.append(threading.get_ident())
            await session.checkpoint()
            return {"submitted": True}

        self.assertEqual(lease.call(operation, timeout=1.0), {"submitted": True})
        self.assertNotEqual(callback_threads[0], operation_threads[0])

    def test_driver_exception_text_is_not_exposed(self) -> None:
        from xingchi_http import ApiError

        lease = self.runtime.open_account()

        async def fail_with_driver_detail(session: Any) -> None:
            await session.checkpoint()
            raise FakeDriverError("synthetic-private-driver-detail")

        with self.assertRaises(ApiError) as caught:
            lease.call(fail_with_driver_detail, mutating=True, timeout=1.0)

        self.assertTrue(caught.exception.uncertain)
        self.assertNotIn("synthetic-private-driver-detail", str(caught.exception))

    def test_confirmed_api_refusals_remain_definite_after_submit_checkpoint(self) -> None:
        from xingchi_browser_service import _read_response
        from xingchi_http import ApiError

        class FakeResponse:
            def __init__(self, status: int, payload: bytes | OSError) -> None:
                self.status = status
                self.headers: dict[str, str] = {}
                self.payload = payload

            async def body(self) -> bytes:
                if isinstance(self.payload, OSError):
                    raise self.payload
                return self.payload

        refusals = (
            (403, b'{"code":"CAPTCHA_REQUIRED"}', "CAPTCHA_REQUIRED", 403),
            (429, b'{"code":"RATE_LIMITED"}', "RATE_LIMITED", 429),
            (200, b'{"code":1001,"reason":"CAPTCHA_REQUIRED","data":null}', 1001, None),
        )
        lease = self.runtime.open_account()

        for status, payload, expected_code, expected_status in refusals:
            async def operation(session: Any) -> Any:
                await session.checkpoint()
                return await _read_response(
                    FakeResponse(status, payload), mutating=True,
                )

            with self.subTest(status=status, code=expected_code):
                with self.assertRaises(ApiError) as caught:
                    lease.call(operation, mutating=True, timeout=1.0)
                self.assertEqual(caught.exception.status, expected_status)
                self.assertEqual(caught.exception.code, expected_code)
                self.assertFalse(caught.exception.uncertain)

        async def lost_response(session: Any) -> Any:
            await session.checkpoint()
            return await _read_response(
                FakeResponse(200, OSError("synthetic response loss")),
                mutating=True,
            )

        with self.assertRaises(ApiError) as caught:
            lease.call(lost_response, mutating=True, timeout=1.0)
        self.assertTrue(caught.exception.uncertain)

    def test_runtime_close_drains_contexts_closes_browser_and_is_idempotent(self) -> None:
        first = self.runtime.open_account()
        second = self.runtime.open_account()
        contexts = self.factory.browser.contexts

        self.runtime.close()
        self.runtime.close()

        self.assertTrue(all(context.closed for context in contexts))
        self.assertEqual([context.close_calls for context in contexts], [1, 1])
        self.assertTrue(self.factory.browser.closed)
        self.assertEqual(self.factory.browser.close_calls, 1)
        self.assertEqual(self.runtime.status(), {
            "engine": "camoufox",
            "status": "closed",
            "active_contexts": 0,
        })
        with self.assertRaises(Exception):
            first.call(self._context_result, timeout=1.0)
        second.close()

    def test_default_factory_rejects_missing_local_cache_before_launcher_creation(self) -> None:
        from xingchi_browser_errors import BrowserUnavailable
        from xingchi_browser_runtime import BrowserRuntime

        launcher_calls: list[bool] = []
        fake_camoufox = ModuleType("camoufox")
        fake_camoufox.__path__ = []
        fake_pkgman = ModuleType("camoufox.pkgman")
        fake_pkgman.INSTALL_DIR = Path("Z:/synthetic-missing-camoufox-cache")
        selected_calls: list[str] = []

        class FakeVersion:
            @staticmethod
            def from_path(path: Path) -> Any:
                raise AssertionError("version lookup must not run without a cache")

        def selected_launch_path(specifier: str) -> str:
            selected_calls.append(specifier)
            raise AssertionError("pinned build lookup must not run without a cache")

        fake_pkgman.Version = FakeVersion
        fake_pkgman.selected_launch_path = selected_launch_path
        fake_async_api = ModuleType("camoufox.async_api")

        class FakeAsyncCamoufox:
            def __init__(self, **kwargs: Any) -> None:
                launcher_calls.append(True)

            async def __aenter__(self) -> Any:
                raise AssertionError("launcher must not be entered")

        fake_async_api.AsyncCamoufox = FakeAsyncCamoufox
        runtime = BrowserRuntime()
        self.addCleanup(runtime.close)
        with patch.dict("sys.modules", {
            "camoufox": fake_camoufox,
            "camoufox.pkgman": fake_pkgman,
            "camoufox.async_api": fake_async_api,
        }):
            with self.assertRaises(BrowserUnavailable) as caught:
                runtime.open_account()

        self.assertEqual(launcher_calls, [])
        self.assertEqual(selected_calls, [])
        self.assertNotIn("Z:/synthetic-missing-camoufox-cache", str(caught.exception))
        self.assertEqual(runtime.status()["status"], "unavailable")

    def test_launch_failure_is_sanitized_and_not_retried(self) -> None:
        from xingchi_browser_errors import BrowserUnavailable
        from xingchi_browser_runtime import BrowserRuntime

        calls = 0

        def fail_launch() -> FakeBrowser:
            nonlocal calls
            calls += 1
            raise RuntimeError("synthetic-private-driver-detail")

        runtime = BrowserRuntime(launch_factory=fail_launch)
        self.addCleanup(runtime.close)
        for _ in range(2):
            with self.assertRaises(BrowserUnavailable) as caught:
                runtime.open_account()
            self.assertNotIn("synthetic-private-driver-detail", str(caught.exception))
        self.assertEqual(calls, 1)
        self.assertEqual(runtime.status(), {
            "engine": "camoufox",
            "status": "unavailable",
            "active_contexts": 0,
        })

    def test_parallel_first_open_launches_browser_once(self) -> None:
        from xingchi_browser_runtime import BrowserRuntime

        browsers: list[FakeBrowser] = []
        launch_calls = 0

        class AsyncLaunch:
            def __init__(self, browser: FakeBrowser) -> None:
                self.browser = browser

            async def __aenter__(self) -> FakeBrowser:
                await asyncio.sleep(0.04)
                return self.browser

        def launch() -> AsyncLaunch:
            nonlocal launch_calls
            launch_calls += 1
            browser = FakeBrowser()
            browsers.append(browser)
            return AsyncLaunch(browser)

        runtime = BrowserRuntime(launch_factory=launch)
        self.addCleanup(runtime.close)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(runtime.open_account)
            second_future = pool.submit(runtime.open_account)
            first = first_future.result(timeout=2.0)
            second = second_future.result(timeout=2.0)

        self.assertEqual(launch_calls, 1)
        self.assertEqual(len(browsers), 1)
        self.assertEqual(len(browsers[0].contexts), 2)
        runtime.close()
        self.assertEqual(browsers[0].close_calls, 1)
        first.close()
        second.close()

    def test_timeout_and_external_close_do_not_deadlock(self) -> None:
        script = r'''
import asyncio
import os
import sys
import threading
import time
from xingchi_browser_runtime import BrowserRuntime

class Context:
    def __init__(self):
        self.closed_event = asyncio.Event()
        self.close_started = threading.Event()
        self.release_close = threading.Event()
    async def new_page(self):
        self.page = Page(self)
        return self.page
    async def close(self):
        self.close_started.set()
        await asyncio.to_thread(self.release_close.wait, 2.0)
        self.closed_event.set()
    
class Page:
    def __init__(self, context):
        self.context = context
        self.started = threading.Event()
    async def submit(self):
        self.started.set()
        await self.context.closed_event.wait()

class Browser:
    def __init__(self):
        self.context = Context()
    async def new_context(self):
        return self.context
    async def close(self):
        return None

runtime = BrowserRuntime(launch_factory=Browser)
lease = runtime.open_account()
context = runtime._leases[lease._lease_id].context
result = []
def operation_thread():
    try:
        async def operation(session):
            await session.checkpoint()
            await session.page.submit()
            return {"ok": True}
        lease.call(operation, mutating=True, timeout=0.15)
    except Exception as error:
        result.append(error)
call_thread = threading.Thread(target=operation_thread)
call_thread.start()
if not context.page.started.wait(1.0):
    os._exit(4)
close_thread = threading.Thread(target=lease.close)
close_thread.start()
if not context.close_started.wait(1.0):
    os._exit(5)
time.sleep(0.25)
context.release_close.set()
call_thread.join(1.0)
close_thread.join(1.0)
if call_thread.is_alive() or close_thread.is_alive():
    sys.stdout.write("deadlocked")
    sys.stdout.flush()
    os._exit(6)
runtime.close()
sys.stdout.write("drained")
'''
        try:
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("timeout/close interleaving left child process blocked")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "drained")

    def test_browser_stopped_from_callback_after_submit_is_uncertain(self) -> None:
        from xingchi_browser_errors import BrowserStopped

        callback_calls = 0

        def before_submit() -> None:
            nonlocal callback_calls
            callback_calls += 1
            if callback_calls == 2:
                raise BrowserStopped()

        lease = self.runtime.open_account(before_submit=before_submit)
        checkpoints: list[str] = []

        async def operation(session: Any) -> None:
            await session.checkpoint()
            checkpoints.append("possible-submit")
            await session.checkpoint()

        with self.assertRaises(BrowserStopped) as caught:
            lease.call(operation, mutating=True, timeout=1.0)

        self.assertEqual(checkpoints, ["possible-submit"])
        self.assertEqual(callback_calls, 2)
        self.assertEqual(caught.exception.code, "JOB_STOPPED")
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(self.runtime.status()["active_contexts"], 0)

    def test_browser_stopped_after_submit_preserves_uncertainty_on_cleanup_failure(self) -> None:
        from xingchi_browser_errors import BrowserStopped
        from xingchi_http import ApiError

        callback_calls = 0

        def before_submit() -> None:
            nonlocal callback_calls
            callback_calls += 1
            if callback_calls == 2:
                raise BrowserStopped()

        lease = self.runtime.open_account(before_submit=before_submit)
        context = self.factory.browser.contexts[0]
        context.fail_close = True

        async def operation(session: Any) -> None:
            await session.checkpoint()
            await session.checkpoint()

        with self.assertRaises(ApiError) as caught:
            lease.call(operation, mutating=True, timeout=1.0)

        self.assertTrue(caught.exception.uncertain)
        self.assertFalse(context.closed)
        self.assertEqual(self.runtime.status()["active_contexts"], 1)
        context.fail_close = False
        lease.close()
        self.assertEqual(self.runtime.status()["active_contexts"], 0)

    def test_stop_after_submit_checkpoint_is_uncertain(self) -> None:
        from xingchi_http import ApiError

        stop_event = threading.Event()
        callback_calls = 0

        def before_submit() -> None:
            nonlocal callback_calls
            callback_calls += 1
            if callback_calls == 2:
                stop_event.set()

        lease = self.runtime.open_account(
            stop_event=stop_event,
            before_submit=before_submit,
        )
        submissions: list[str] = []

        async def operation(session: Any) -> None:
            await session.checkpoint()
            submissions.append("synthetic-submit")
            await session.checkpoint()

        with self.assertRaises(ApiError) as caught:
            lease.call(operation, mutating=True, timeout=1.0)

        self.assertEqual(submissions, ["synthetic-submit"])
        self.assertEqual(caught.exception.code, "BROWSER_RESULT_UNCERTAIN")
        self.assertTrue(caught.exception.uncertain)

    def test_failed_context_close_keeps_lease_tracked_until_retry(self) -> None:
        from xingchi_http import ApiError

        lease = self.runtime.open_account()
        context = self.factory.browser.contexts[0]
        context.fail_close = True

        with self.assertRaises(ApiError) as caught:
            lease.close()

        self.assertNotIn("synthetic-private-driver-detail", str(caught.exception))
        self.assertFalse(context.closed)
        self.assertEqual(context.close_calls, 1)
        self.assertEqual(self.runtime.status()["active_contexts"], 1)

        context.fail_close = False
        lease.close()
        self.assertTrue(context.closed)
        self.assertEqual(context.close_calls, 2)
        self.assertEqual(self.runtime.status()["active_contexts"], 0)

    def test_partial_context_remains_tracked_after_page_and_close_failures(self) -> None:
        from xingchi_browser_errors import BrowserUnavailable
        from xingchi_browser_runtime import BrowserRuntime

        class PartialContext(FakeContext):
            async def new_page(self) -> FakePage:
                raise FakeDriverError("synthetic-new-page-failure")

            async def close(self) -> None:
                self.close_calls += 1
                if self.close_calls == 1:
                    raise FakeDriverError("synthetic-first-close-failure")
                self.closed = True
                self.close_event.set()

        class PartialBrowser(FakeBrowser):
            async def new_context(self) -> PartialContext:
                context = PartialContext(1)
                self.contexts.append(context)
                return context

        browser = PartialBrowser()
        runtime = BrowserRuntime(
            max_contexts=1,
            launch_factory=lambda: browser,
        )
        self.addCleanup(runtime.close)

        with self.assertRaises(BrowserUnavailable):
            runtime.open_account()

        context = browser.contexts[0]
        self.assertFalse(context.closed)
        self.assertEqual(context.close_calls, 1)
        self.assertEqual(runtime.status()["active_contexts"], 1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending_open = pool.submit(runtime.open_account)
            time.sleep(0.05)
            self.assertFalse(pending_open.done())
            self.assertEqual(len(browser.contexts), 1)

            runtime.close()

            with self.assertRaises(BrowserUnavailable):
                pending_open.result(timeout=1.0)

        self.assertTrue(context.closed)
        self.assertEqual(context.close_calls, 2)
        self.assertEqual(runtime.status()["active_contexts"], 0)


if __name__ == "__main__":
    unittest.main()
