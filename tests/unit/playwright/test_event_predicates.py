"""Event predicates share the same lifecycle for pages, contexts and network events."""

import asyncio
import inspect
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pydoll.playwright import sync_api
from pydoll.playwright._browser_context import BrowserContext
from pydoll.playwright._errors import TimeoutError as PlaywrightTimeoutError
from pydoll.playwright._page import Page


def _page(fake_tab, tmp_path):
    context = BrowserContext(fake_tab._browser, None, {'downloads_path': str(tmp_path)})
    return Page(context, fake_tab)


def _wait(page, owner, predicate, timeout=500):
    if owner == 'response':
        return page, page.expect_response(predicate, timeout=timeout)
    emitter = page if owner == 'page' else page.context
    return emitter, emitter.expect_event('response', predicate, timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['page', 'context', 'response'])
async def test_immediate_emission_checks_async_results(fake_tab, tmp_path, owner):
    calls = []

    async def predicate(value):
        calls.append(value)
        return value == 2

    emitter, wait = _wait(_page(fake_tab, tmp_path), owner, predicate)
    async with wait as info:
        emitter.emit('response', 1)
        emitter.emit('response', 2)
    assert await info.value == 2
    assert calls == [1, 2]
    assert not emitter.listener_count('response')


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['page', 'context', 'response'])
async def test_a_foreign_predicate_future_is_rejected_without_cancelling_it(
    fake_tab, tmp_path, owner
):
    other = asyncio.new_event_loop()
    pending = other.create_future()
    try:
        emitter, wait = _wait(_page(fake_tab, tmp_path), owner, lambda _: pending)
        with pytest.raises(ValueError, match='different loop'):
            async with wait:
                emitter.emit('response', 1)
        assert not pending.done()
        assert not emitter.listener_count('response')
    finally:
        pending.cancel()
        other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['page', 'context', 'response'])
@pytest.mark.parametrize('deferred', [True, False])
async def test_predicate_errors_propagate_directly(fake_tab, tmp_path, owner, deferred):
    def fail(value):
        raise LookupError('invalid value')

    async def reject(value):
        await asyncio.sleep(0)
        fail(value)

    emitter, wait = _wait(_page(fake_tab, tmp_path), owner, reject if deferred else fail)
    with pytest.raises(LookupError, match='invalid value'):
        async with wait:
            emitter.emit('response', 1)
    assert not emitter.listener_count('response')


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['page', 'context', 'response'])
async def test_pending_checks_are_drained_when_a_later_event_matches(fake_tab, tmp_path, owner):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def predicate(value):
        if value == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return True

    emitter, wait = _wait(_page(fake_tab, tmp_path), owner, lambda value: predicate(value))
    async with wait as info:
        emitter.emit('response', 1)
        await started.wait()
        emitter.emit('response', 2)
        emitter.emit('response', 3)
    assert await info.value == 2
    assert stopped.is_set()
    assert not emitter.listener_count('response')


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['page', 'context', 'response'])
@pytest.mark.parametrize('error', [PlaywrightTimeoutError, ValueError, asyncio.CancelledError])
async def test_cleanup_on_timeout_or_aborting_the_block(fake_tab, tmp_path, owner, error):
    async def reject(_):
        return False

    emitter, wait = _wait(_page(fake_tab, tmp_path), owner, reject, timeout=30)
    with pytest.raises(error):
        async with wait:
            emitter.emit('response', 1)
            if error is not PlaywrightTimeoutError:
                raise error()
    assert not emitter.listener_count('response')


@pytest.mark.asyncio
async def test_ready_failure_unregisters_the_listener(fake_tab, tmp_path):
    page = _page(fake_tab, tmp_path)
    page._enable_runtime = AsyncMock(side_effect=RuntimeError('enable failed'))
    with pytest.raises(RuntimeError, match='enable failed'):
        async with page.expect_event('console', timeout=0):
            pytest.fail('event source failed')
    assert not page.listener_count('console')


@pytest.mark.asyncio
@pytest.mark.parametrize('matcher', ['**/match', re.compile('/match$')])
async def test_network_url_matcher_is_installed_before_enter_returns(fake_tab, tmp_path, matcher):
    page = _page(fake_tab, tmp_path)
    async with page.expect_request(matcher, timeout=200) as info:
        page.emit('request', SimpleNamespace(url='https://example.test/skip'))
        page.emit('request', SimpleNamespace(url='https://example.test/match'))
    assert (await info.value).url.endswith('/match')
    assert not page.listener_count('request')


def test_only_async_facades_advertise_awaitable_predicates():
    for implementation, facade in [
        (Page, sync_api.Page),
        (BrowserContext, sync_api.BrowserContext),
    ]:
        signature = inspect.signature(implementation.expect_event)
        assert 'Awaitable' in str(signature.parameters['predicate'].annotation)
        signature = inspect.signature(facade.expect_event)
        assert 'Awaitable' not in str(signature.parameters['predicate'].annotation)
