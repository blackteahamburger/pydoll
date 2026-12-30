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


@pytest.mark.parametrize('response_first', [False, True])
async def test_promised_extra_headers_can_arrive_after_fetch(fake_tab, fake_conn, response_first):
    send = fake_conn.execute_command
    dispatched = asyncio.Event()

    def emit(event, **params):
        for callback in fake_conn.callbacks_for(event):
            callback({'method': event, 'params': {'requestId': 'ours', **params}})

    async def evaluate(command, timeout=60):
        if command['method'] != 'Runtime.evaluate':
            return await send(command, timeout=timeout)
        source = command['params']['expression'].split('//# sourceURL=')[-1]
        emit(
            NetworkEvent.REQUEST_WILL_BE_SENT,
            initiator={'stack': {'callFrames': [{'url': source}]}},
            request={'headers': {}},
        )
        emit(NetworkEvent.RESPONSE_RECEIVED, response={'headers': {}}, hasExtraInfo=True)
        dispatched.set()
        value = {'url': 'https://example.test/', 'text': '', 'status': 200, 'json': None}
        return {'result': {'result': {'value': value}}}

    fake_conn.execute_command = evaluate
    task = asyncio.create_task(fake_tab.request.get('https://example.test/'))
    try:
        await asyncio.wait_for(dispatched.wait(), 1)
        events = [
            (NetworkEvent.REQUEST_WILL_BE_SENT_EXTRA_INFO, {'X-Sent': '1'}),
            (NetworkEvent.RESPONSE_RECEIVED_EXTRA_INFO, {'Set-Cookie': 'late=ok; HttpOnly'}),
        ]
        if response_first:
            events.reverse()
        for name, headers in events:
            assert not task.done()
            emit(name, headers=headers)
            await asyncio.sleep(0)
        result = await asyncio.wait_for(task, 1)
        assert result.cookies == [{'name': 'late', 'value': 'ok'}]
        assert result.request_headers == [{'name': 'X-Sent', 'value': '1'}]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not fake_conn._callbacks
    assert not fake_tab.network_events_enabled
