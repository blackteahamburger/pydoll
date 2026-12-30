"""The last operation sharing a domain releases it, irrespective of entry order."""

import asyncio

import pytest

from pydoll.exceptions import HTTPError

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('pre_enabled', [False, True])
@pytest.mark.parametrize('second', ['har', 'wait', 'request'])
async def test_an_earlier_exit_keeps_the_later_operation_listening(
    fake_tab, fake_conn, pre_enabled, second
):
    if pre_enabled:
        await fake_tab.enable_network_events()

    entered = asyncio.Event()

    async def first():
        if second == 'wait':
            operation = fake_tab.request.record()
        else:
            operation = fake_tab.expect_request('**')
        async with operation:
            entered.set()
            await asyncio.Event().wait()

    async def check_still_active():
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not fake_conn.commands_for('Network.disable')
        assert fake_tab.network_events_enabled

    task = asyncio.create_task(first())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if second == 'request':
            send = fake_conn.execute_command

            async def fetch(command, timeout=60):
                if command['method'] == 'Runtime.evaluate':
                    await check_still_active()
                    raise LookupError('stop fetch')
                return await send(command, timeout=timeout)

            fake_conn.execute_command = fetch

            with pytest.raises(HTTPError, match='stop fetch'):
                await fake_tab.request.get('https://example.test/')
        else:
            operation = {
                'har': fake_tab.request.record(),
                'wait': fake_tab.expect_response('**'),
            }[second]
            with pytest.raises(LookupError, match='stop operation'):
                async with operation:
                    await check_still_active()
                    raise LookupError('stop operation')
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert not fake_conn._callbacks
    assert len(fake_conn.commands_for('Network.enable')) == 1
    assert len(fake_conn.commands_for('Network.disable')) == (0 if pre_enabled else 1)
    assert fake_tab.network_events_enabled is pre_enabled


@pytest.mark.parametrize('domain', ['Page', 'Network'])
async def test_cancelling_enable_restores_the_domain_before_reuse(fake_tab, fake_conn, domain):
    enable_sent = asyncio.Event()
    send = fake_conn.execute_command

    async def interrupted(command, timeout=60):
        response = await send(command, timeout=timeout)
        if command['method'] == f'{domain}.enable':
            enable_sent.set()
            await asyncio.Event().wait()
        return response

    async def wait_for_event():
        wait = fake_tab.expect_navigation() if domain == 'Page' else fake_tab.expect_request('**')
        async with wait:
            pytest.fail('the enable should never finish')

    fake_conn.execute_command = interrupted
    task = asyncio.create_task(wait_for_event())
    await asyncio.wait_for(enable_sent.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fake_conn.commands_for(f'{domain}.disable')) == 1
    assert not fake_conn._callbacks
    assert not getattr(fake_tab, f'{domain.lower()}_events_enabled')
