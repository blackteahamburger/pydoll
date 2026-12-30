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
