"""Opt-in HTTP checks for Tab.go_to against the in-memory connection."""

import asyncio
from contextlib import nullcontext

import pytest

from pydoll.exceptions import HTTPError, NavigationError, PageLoadTimeout

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ('main_status', 'expected'),
    [
        (503, pytest.raises(HTTPError, match='503 Server Error')),
        (200, nullcontext()),
        (0, nullcontext()),
        (600, nullcontext()),
    ],
)
async def test_go_to_matches_the_document_even_before_navigate_returns(
    fake_conn, fake_tab, monkeypatch, main_status, expected
):
    url = 'https://example.test/'
    result = {'frameId': 'main', 'loaderId': 'current'}
    fake_conn.set_response('Page.navigate', result)
    execute = fake_conn.execute_command

    def fire(method, params, **extra):
        for callback in fake_conn.callbacks_for(method):
            callback({'method': method, 'params': params, **extra})

    async def respond(command, **kwargs):
        reply = await execute(command, **kwargs)
        if command['method'] == 'Page.navigate':
            for frame, loader, kind, status in [
                ('main', 'current', 'Document', main_status),
                ('main', 'old', 'Document', 404),
                ('child', 'current', 'Document', 500),
                ('main', 'current', 'Fetch', 403),
            ]:
                fire(
                    'Network.responseReceived',
                    {
                        'frameId': frame,
                        'loaderId': loader,
                        'type': kind,
                        'response': {'url': url, 'status': status},
                    },
                )
            fire(
                'Network.responseReceived',
                {
                    **result,
                    'type': 'Document',
                    'response': {'url': url, 'status': 502},
                },
                sessionId='child',
            )
            fire('Page.loadEventFired', {})
        return reply

    monkeypatch.setattr(fake_conn, 'execute_command', respond)
    await fake_tab.go_to(url, timeout=1)
    assert not fake_conn.commands_for('Network.enable')
    await fake_tab.enable_network_events()
    with expected:
        await fake_tab.go_to(url, timeout=1, raise_for_status=True)
    assert fake_tab.network_events_enabled
    assert not fake_conn.commands_for('Network.disable')
    assert not fake_conn.callbacks_for('Network.responseReceived')


@pytest.mark.parametrize('event', ['Page.loadEventFired', 'Inspector.targetCrashed'])
async def test_an_attached_target_cannot_finish_a_navigation(fake_conn, fake_tab, event):
    fake_conn.set_response('Page.navigate', {'frameId': 'main', 'loaderId': 'current'})
    task = asyncio.create_task(fake_tab.go_to('https://example.test/', timeout=0))
    await asyncio.sleep(0)
    listeners = fake_conn.callbacks_for(event)
    assert listeners
    for listener in listeners:
        listener({'method': event, 'params': {}, 'sessionId': 'child'})
    with pytest.raises(PageLoadTimeout):
        await task


@pytest.mark.parametrize(
    ('result', 'error'),
    [
        ({'frameId': 'main', 'errorText': 'net::ERR_FAILED'}, NavigationError),
        ({'frameId': 'main', 'loaderId': 'current'}, PageLoadTimeout),
    ],
)
async def test_go_to_preserves_navigation_failures_and_cleans_up(
    fake_conn, fake_tab, result, error
):
    fake_conn.set_response('Page.navigate', result)
    with pytest.raises(error):
        await fake_tab.go_to('https://example.test/', timeout=0, raise_for_status=True)
    assert not fake_conn.callbacks_for('Network.responseReceived')
    assert not fake_tab.network_events_enabled
    assert not fake_tab.page_events_enabled


async def test_go_to_cancellation_restores_network_events(fake_conn, fake_tab):
    fake_conn.set_response('Page.navigate', {'frameId': 'main', 'loaderId': 'current'})
    navigation = asyncio.create_task(fake_tab.go_to('https://example.test/', raise_for_status=True))
    await asyncio.sleep(0)
    assert fake_conn.callbacks_for('Network.responseReceived')
    navigation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await navigation
    assert not fake_conn.callbacks_for('Network.responseReceived')
    assert not fake_tab.network_events_enabled
