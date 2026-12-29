"""Public extension bridge for the synchronous facades."""

import asyncio
import concurrent.futures
import inspect
import threading

import pytest

from pydoll import Tab as AsyncTab
from pydoll.sync import SyncError, Tab, run_sync
from pydoll.sync._runtime import EventLoopThread, mapping


def test_run_sync_uses_the_owner_loop_and_returns_raw_results(fake_tab):
    tab: Tab = mapping.from_impl(fake_tab)

    async def extension(impl: AsyncTab) -> AsyncTab:
        assert asyncio.get_running_loop() is EventLoopThread.instance().loop
        assert impl is fake_tab
        return impl

    assert run_sync(extension(tab.impl)) is fake_tab


def test_run_sync_preserves_errors_and_the_loop_remains_usable():
    error = ValueError('extension failed')

    async def fail():
        raise error

    with pytest.raises(ValueError) as caught:
        run_sync(fail())
    assert caught.value is error
    assert run_sync(asyncio.sleep(0, result=42)) == 42


def test_run_sync_rejects_its_own_loop_and_closes_the_coroutine():
    async def misuse():
        pending = asyncio.sleep(0)
        with pytest.raises(SyncError):
            run_sync(pending)
        assert inspect.getcoroutinestate(pending) == inspect.CORO_CLOSED

    run_sync(misuse())


def test_run_sync_timeout_requests_cancellation():
    cancelled = threading.Event()

    async def slow():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with pytest.raises(concurrent.futures.TimeoutError):
        run_sync(slow(), timeout=0.1)
    assert cancelled.wait(2)
