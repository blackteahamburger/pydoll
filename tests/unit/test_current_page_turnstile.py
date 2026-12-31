"""Test the current-document action with inert stand-ins, without a site or keys."""

import asyncio
from unittest.mock import AsyncMock, patch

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
    fake_tab._find_cloudflare_shadow_root.assert_awaited_once_with(None)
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

    async def hold(selector):
        assert selector is None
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

    async def lookup(selector):
        assert selector is None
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
    fake_tab._find_cloudflare_shadow_root.assert_awaited_once_with(None)
    fake_tab._click_cloudflare_checkbox.assert_not_awaited()


@pytest.mark.parametrize('selector', ['', '  '])
async def test_empty_selector_is_invalid_before_any_side_effect(fake_tab, fake_conn, selector):
    with pytest.raises(ValueError, match='widget_selector'):
        await fake_tab.click_cloudflare_turnstile(widget_selector=selector)
    with pytest.raises(ValueError, match='widget_selector'):
        async with fake_tab.expect_cloudflare_turnstile(widget_selector=selector):
            pytest.fail('Empty selector should fail before navigation')
    assert not fake_conn.commands
    assert not fake_conn._callbacks


async def test_a_document_without_a_node_id_cannot_be_queried(fake_tab, fake_conn):
    fake_conn.set_response('DOM.getDocument', {'root': {}})
    with pytest.raises(WaitTimeout):
        await fake_tab.click_cloudflare_turnstile(0, widget_selector='#selected')
    assert not fake_conn.commands_for('DOM.querySelectorAll')


@pytest.mark.parametrize('node_ids', [[], [1, 2]])
async def test_missing_or_ambiguous_container_never_falls_back(fake_tab, fake_conn, node_ids):
    fake_conn.set_response('DOM.getDocument', {'root': {'nodeId': 15}})
    fake_conn.set_response('DOM.querySelectorAll', {'nodeIds': node_ids})
    fake_tab._collect_all_shadow_roots = AsyncMock()
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    with pytest.raises(ValueError if node_ids else WaitTimeout):
        await fake_tab.click_cloudflare_turnstile(0, widget_selector='#selected')
    assert fake_conn.last_command()['params'] == {'nodeId': 15, 'selector': '#selected'}
    fake_tab._collect_all_shadow_roots.assert_not_called()
    fake_tab._click_cloudflare_checkbox.assert_not_called()


async def test_replaced_container_is_resolved_again(fake_tab, fake_conn):
    fake_conn.set_response('DOM.getDocument', {'root': {'nodeId': 1}})
    fake_conn.set_response('DOM.querySelectorAll', {'nodeIds': [2]})
    fake_conn.set_failure('DOM.describeNode', -32000, 'Could not find node with given id')
    fake_tab._click_cloudflare_checkbox = AsyncMock()
    root = AsyncMock()
    root.inner_html.return_value = 'challenges.cloudflare.com'
    fake_tab._resolve_shadow_roots = AsyncMock(return_value=[root])

    async def replace():
        fake_conn._failures.pop('DOM.describeNode')
        fake_conn.set_response('DOM.querySelectorAll', {'nodeIds': [3]})
        fake_conn.set_response('DOM.describeNode', {'node': {'nodeId': 3}})

    with patch('pydoll.browser.tab.PollInterval.wait', side_effect=replace):
        await fake_tab.click_cloudflare_turnstile(1, widget_selector='#selected')
    assert [cmd['params']['nodeId'] for cmd in fake_conn.commands_for('DOM.describeNode')] == [2, 3]
    fake_tab._resolve_shadow_roots.assert_awaited_once_with(
        {'nodeId': 3}, raise_connection_errors=True
    )
    fake_tab._click_cloudflare_checkbox.assert_awaited_once_with(root)


@pytest.mark.parametrize('method', ['DOM.getDocument', 'DOM.querySelectorAll', 'DOM.describeNode'])
async def test_unrelated_protocol_errors_are_not_selector_errors(fake_tab, fake_conn, method):
    fake_conn.set_response('DOM.getDocument', {'root': {'nodeId': 15}})
    fake_conn.set_response('DOM.querySelectorAll', {'nodeIds': [3]})
    fake_conn.set_failure(method, -32000, 'Target disconnected')
    with pytest.raises(CommandFailed, match='Target disconnected'):
        await fake_tab.click_cloudflare_turnstile(0, widget_selector='#only')


@pytest.mark.parametrize('ambiguous', [True, False])
async def test_selector_context_preserves_target_on_duplicate_loads(fake_tab, fake_conn, ambiguous):
    action = AsyncMock(side_effect=ValueError('ambiguous') if ambiguous else WaitTimeout())
    fake_tab.click_cloudflare_turnstile = action

    async def visit():
        async with fake_tab.expect_cloudflare_turnstile(1, widget_selector='#only'):
            (callback,) = fake_conn.callbacks_for('Page.loadEventFired')
            for _ in range(2):
                callback({'method': 'Page.loadEventFired', 'params': {}})

    if ambiguous:
        with pytest.raises(ValueError, match='ambiguous'):
            await visit()
    else:
        await visit()
    action.assert_awaited_once_with(timeout=1, widget_selector='#only')
    assert not fake_conn._callbacks
    assert not fake_tab.page_events_enabled
