"""Listener setup and teardown can fail before a wait ever starts."""

import asyncio

import pytest

from pydoll.protocol.network.events import NetworkEvent

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('operation', ['idle', 'navigation', 'request', 'response', 'load'])
@pytest.mark.parametrize('error', [LookupError, asyncio.CancelledError])
@pytest.mark.parametrize('already_enabled', [False, True])
async def test_partial_registration_rolls_back_only_its_own_state(
    fake_conn, fake_tab, operation, error, already_enabled
):
    if already_enabled:
        await fake_tab.enable_network_events()
        await fake_tab.enable_page_events()
    other_id = await fake_tab.on('other', lambda _: None)
    register = fake_conn.register_callback
    calls = 0

    async def fail_on_register(event, callback, temporary=False):
        nonlocal calls
        calls += 1
        if calls == (1 if operation == 'request' else 2):
            raise error('registration error')
        return await register(event, callback, temporary)

    fake_conn.register_callback = fail_on_register
    with pytest.raises(error, match='registration error'):
        if operation == 'idle':
            await fake_tab.wait_for_network_idle()
        else:
            wait = {
                'navigation': fake_tab.expect_navigation(),
                'request': fake_tab.expect_request('**'),
                'response': fake_tab.expect_response('**'),
                'load': fake_tab._wait_page_load(fake_tab.page_load_event),
            }[operation]
            async with wait:
                pytest.fail('the context must not enter')

    assert set(fake_conn._callbacks) == {other_id}
    assert fake_tab.page_events_enabled is already_enabled
    assert fake_tab.network_events_enabled is already_enabled


async def test_overlapping_waits_keep_the_shared_domain_until_the_last_exit(fake_tab, fake_conn):
    entered = asyncio.Event()

    async def first():
        async with fake_tab.expect_request('**', timeout=1):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(first())
    await asyncio.wait_for(entered.wait(), 1)
    async with fake_tab.expect_request('**', timeout=1) as handle:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fake_tab.network_events_enabled
        for callback in fake_conn.callbacks_for(NetworkEvent.REQUEST_WILL_BE_SENT):
            callback({'params': {'request': {'url': 'https://example.test/'}}})
    assert handle.url == 'https://example.test/'
    assert not fake_tab.network_events_enabled
    assert not fake_conn._callbacks


@pytest.mark.parametrize('operation', ['request', 'response', 'navigation'])
async def test_cancellation_with_the_last_event_releases_the_listener(
    fake_tab, fake_conn, operation
):
    ready = asyncio.Event()

    def emit(name, **params):
        for callback in fake_conn.callbacks_for(name):
            callback({'method': name, 'params': params})

    async def listen():
        async with getattr(fake_tab, 'expect_' + operation)('**', timeout=1):
            if operation == 'response':
                emit('Network.responseReceived', requestId='one', response={'url': '/', 'status': 204})
            if operation == 'navigation':
                emit('Page.frameNavigated', frame={'url': '/'})
            ready.set()

    task = asyncio.create_task(listen())
    await asyncio.wait_for(ready.wait(), 1)
    if operation == 'request':
        emit('Network.requestWillBeSent', request={'url': '/'})
    elif operation == 'response':
        emit('Network.loadingFinished', requestId='one')
    else:
        emit('Page.loadEventFired', timestamp=1)
    assert task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not fake_conn._callbacks
    assert not fake_tab.page_events_enabled
    assert not fake_tab.network_events_enabled
