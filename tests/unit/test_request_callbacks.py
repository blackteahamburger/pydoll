"""Partial network listener setup must unwind without disturbing an existing owner."""

import asyncio

import pytest

from pydoll.exceptions import HTTPError
from pydoll.protocol.network.events import NetworkEvent

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('already_enabled', [False, True])
@pytest.mark.parametrize('record', [False, True])
@pytest.mark.parametrize('error', [ValueError, asyncio.CancelledError])
async def test_registration_failure_releases_owned_callbacks(
    fake_tab, fake_conn, already_enabled, record, error
):
    if already_enabled:
        await fake_tab.enable_network_events()
    unrelated = await fake_tab.on(NetworkEvent.REQUEST_WILL_BE_SENT, lambda _: None)
    register = fake_conn.register_callback

    async def fail_partway(name, callback, temporary=False):
        if name == NetworkEvent.RESPONSE_RECEIVED:
            raise error('registration failed')
        return await register(name, callback, temporary)

    fake_conn.register_callback = fail_partway
    expected = HTTPError if not record and error is ValueError else error
    with pytest.raises(expected, match='registration failed'):
        if record:
            async with fake_tab.request.record():
                pytest.fail('registration failed')
        else:
            await fake_tab.request.get('https://example.test/')
    assert set(fake_conn._callbacks) == {unrelated}
    assert fake_tab.network_events_enabled is already_enabled


async def test_fetch_without_a_value_raises_http_error_and_releases_callbacks(fake_conn, fake_tab):
    fake_conn.set_response('Runtime.evaluate', {'result': {'type': 'undefined'}})
    with pytest.raises(HTTPError, match='response object'):
        await fake_tab.request.get('https://example.test/')
    assert not fake_conn._callbacks
    assert not fake_tab.network_events_enabled


async def test_cancelled_fetch_does_not_unsubscribe_another_fetch(fake_tab, fake_conn):
    entered = asyncio.Queue()
    send = fake_conn.execute_command

    async def hold(command, timeout=60):
        if command['method'] == 'Runtime.evaluate':
            entered.put_nowait(None)
            await asyncio.Event().wait()
        return await send(command, timeout=timeout)

    fake_conn.execute_command = hold
    tasks = []
    try:
        for _ in range(2):
            tasks.append(asyncio.create_task(fake_tab.request.get('https://example.test/')))
            await asyncio.wait_for(entered.get(), 2)
        first, second = tasks
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        assert fake_tab.network_events_enabled
        assert len(fake_conn.callbacks_for(NetworkEvent.REQUEST_WILL_BE_SENT)) == 1
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert not fake_conn._callbacks
    assert not fake_tab.network_events_enabled
