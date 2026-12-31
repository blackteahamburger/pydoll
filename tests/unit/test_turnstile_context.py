"""Lifecycle probes use inert handlers and no widget or network."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pydoll.protocol.page.events import PageEvent

pytestmark = pytest.mark.asyncio
LOAD = PageEvent.LOAD_EVENT_FIRED


def _load(connection):
    for callback in connection.callbacks_for(LOAD):
        callback({'method': LOAD, 'params': {}})


@pytest.mark.parametrize('page_enabled', [True, False])
@pytest.mark.parametrize('outcome', ['error', 'cancel-body', 'cancel-exit', 'timeout'])
async def test_context_drains_its_task_before_the_tab_is_reused(
    fake_tab, fake_conn, page_enabled, outcome
):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            stopped.set()

    if page_enabled:
        await fake_tab.enable_page_events()
    fake_tab._handle_cloudflare_turnstile = AsyncMock(side_effect=wait)

    async def visit():
        async with fake_tab.expect_cloudflare_turnstile(0.05 if outcome == 'timeout' else 2):
            _load(fake_conn)
            _load(fake_conn)
            await started.wait()
            if outcome == 'error':
                raise ValueError('body')
            if outcome == 'cancel-body':
                await asyncio.Event().wait()

    task = asyncio.create_task(visit())
    await asyncio.wait_for(started.wait(), 1)
    if outcome.startswith('cancel'):
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == 'error':
        with pytest.raises(ValueError, match='body'):
            await task
    else:
        await asyncio.wait_for(task, 1)
    assert stopped.is_set()
    assert not fake_conn.callbacks_for(LOAD)
    assert fake_tab.page_events_enabled is page_enabled
    _load(fake_conn)
    fake_tab._handle_cloudflare_turnstile.assert_awaited_once()


async def test_context_does_not_hang_without_a_load(fake_tab, fake_conn):
    async def visit():
        async with fake_tab.expect_cloudflare_turnstile(0.02):
            pass

    await asyncio.wait_for(visit(), 1)
    assert not fake_conn.callbacks_for(LOAD)
    assert not fake_tab.page_events_enabled


@pytest.mark.parametrize('timeout', [-1, float('nan'), float('inf')])
async def test_invalid_timeout_fails_before_registration(fake_tab, fake_conn, timeout):
    with pytest.raises(ValueError, match='time_to_wait_captcha'):
        async with fake_tab.expect_cloudflare_turnstile(timeout):
            pytest.fail('invalid timeout')
    assert not fake_conn.commands
    assert not fake_conn._callbacks


async def test_context_waits_for_a_late_load_and_keeps_other_listeners(fake_tab, fake_conn):
    seen = []
    await fake_tab.on(LOAD, seen.append)
    fake_tab._handle_cloudflare_turnstile = AsyncMock()
    async with fake_tab.expect_cloudflare_turnstile(1):
        for listener in fake_conn.callbacks_for(LOAD):
            listener({'method': LOAD, 'params': {}, 'sessionId': 'child'})
        asyncio.get_running_loop().call_soon(_load, fake_conn)
    fake_tab._handle_cloudflare_turnstile.assert_awaited_once()
    assert 'sessionId' not in fake_tab._handle_cloudflare_turnstile.await_args.args[0]
    _load(fake_conn)
    assert len(seen) == 3
    assert seen[0]['sessionId'] == 'child'


async def test_registration_failure_restores_page_events(fake_tab, fake_conn):
    fake_conn.register_callback = AsyncMock(side_effect=LookupError('registration'))
    with pytest.raises(LookupError, match='registration'):
        async with fake_tab.expect_cloudflare_turnstile():
            pytest.fail('registration failed')
    assert not fake_tab.page_events_enabled


async def test_unexpected_handler_error_reaches_caller(fake_tab, fake_conn):
    fake_tab._handle_cloudflare_turnstile = AsyncMock(side_effect=ValueError('handler'))
    with pytest.raises(ValueError, match='handler'):
        async with fake_tab.expect_cloudflare_turnstile():
            _load(fake_conn)
    assert not fake_tab.page_events_enabled
    assert not fake_conn.callbacks_for(LOAD)
