"""Test the current-document action with inert stand-ins, without a site or keys."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pydoll.exceptions import (
    CommandExecutionTimeout,
    CommandFailed,
    ElementNotFound,
    TargetCrashed,
    WaitTimeout,
    WebSocketConnectionClosed,
)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('timeout', [0, 1])
async def test_clicks_once_without_waiting_for_or_emitting_a_load(fake_tab, fake_conn, timeout):
    root = object()
    fake_tab._find_cloudflare_shadow_root = AsyncMock(return_value=root)
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    assert await fake_tab.click_cloudflare_turnstile(timeout=timeout) is None
    fake_tab._find_cloudflare_shadow_root.assert_awaited_once_with()
    fake_tab._click_cloudflare_checkbox.assert_awaited_once_with(root)
    assert not fake_tab.page_events_enabled
    assert not fake_conn._callbacks
    assert not fake_conn.commands


@pytest.mark.parametrize('timeout', [0, 0.02])
async def test_absent_checkbox_never_clicks(fake_tab, timeout):
    fake_tab._find_cloudflare_shadow_root = AsyncMock(return_value=None)
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    with pytest.raises(WaitTimeout):
        await fake_tab.click_cloudflare_turnstile(timeout)
    if timeout == 0:
        fake_tab._find_cloudflare_shadow_root.assert_awaited_once()
    fake_tab._click_cloudflare_checkbox.assert_not_awaited()


async def test_stale_element_can_be_replaced(fake_tab):
    second = object()
    fake_tab._find_cloudflare_shadow_root = AsyncMock(side_effect=[ElementNotFound(), second])
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    await fake_tab.click_cloudflare_turnstile(timeout=2)
    fake_tab._click_cloudflare_checkbox.assert_awaited_once_with(second)


async def test_timeout_preserves_the_last_element_error(fake_tab):
    failure = ElementNotFound()
    fake_tab._find_cloudflare_shadow_root = AsyncMock(side_effect=failure)
    with pytest.raises(WaitTimeout) as exc:
        await fake_tab.click_cloudflare_turnstile(timeout=0.01)
    assert exc.value.__cause__ is failure


@pytest.mark.parametrize(
    'error',
    [
        TargetCrashed(),
        WebSocketConnectionClosed(),
        CommandExecutionTimeout(),
        CommandFailed(),
        RuntimeError('unexpected'),
    ],
)
async def test_terminal_errors_are_not_retried_or_hidden(fake_tab, error):
    root = AsyncMock()
    root.inner_html.side_effect = error
    fake_tab._collect_all_shadow_roots = AsyncMock(return_value=[root])
    with pytest.raises(type(error)) as exc:
        await fake_tab.click_cloudflare_turnstile(timeout=1)
    assert exc.value is error
    root.inner_html.assert_awaited_once()


@pytest.mark.parametrize('error', [WebSocketConnectionClosed(), CommandExecutionTimeout()])
async def test_disconnection_during_node_resolution_is_terminal(fake_tab, fake_conn, error):
    root = {'shadowRoots': [{'backendNodeId': 7, 'shadowRootType': 'open'}]}
    fake_conn.set_response('DOM.getDocument', {'root': root})
    fake_conn._failures['DOM.resolveNode'] = error
    assert await fake_tab.find_shadow_roots() == []
    with pytest.raises(type(error)):
        await fake_tab.click_cloudflare_turnstile(timeout=0.1)


@pytest.mark.parametrize('cancel', [True, False])
async def test_cancellation_and_timeout_drain_an_in_progress_lookup(fake_tab, cancel):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hold():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            stopped.set()

    fake_tab._find_cloudflare_shadow_root = hold
    task = asyncio.create_task(fake_tab.click_cloudflare_turnstile(1 if cancel else 0.03))
    await asyncio.wait_for(started.wait(), 1)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else WaitTimeout):
        await asyncio.wait_for(task, 0.5)
    assert stopped.is_set()


@pytest.mark.parametrize('timeout', [-1, float('inf'), float('nan')])
async def test_invalid_budget_is_rejected_before_lookup(fake_tab, fake_conn, timeout):
    with pytest.raises(ValueError, match='finite and non-negative'):
        await fake_tab.click_cloudflare_turnstile(timeout)
    assert not fake_conn.commands


async def test_cancelling_as_the_click_finishes_still_cancels_the_caller(fake_tab):
    async def finish(root):
        task.cancel()

    fake_tab._find_cloudflare_shadow_root = AsyncMock(return_value=object())
    fake_tab._click_cloudflare_checkbox = finish
    task = asyncio.create_task(fake_tab.click_cloudflare_turnstile())
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize('late_root', [None, object()])
async def test_late_lookup_cannot_restart_polling_or_click_after_cancellation(fake_tab, late_root):
    started = asyncio.Event()

    async def lookup():
        if started.is_set():
            raise AssertionError('unexpected retry')
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return late_root

    fake_tab._find_cloudflare_shadow_root = AsyncMock(side_effect=lookup)
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    task = asyncio.create_task(fake_tab.click_cloudflare_turnstile())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 0.5)
    fake_tab._find_cloudflare_shadow_root.assert_awaited_once_with()
    fake_tab._click_cloudflare_checkbox.assert_not_awaited()
