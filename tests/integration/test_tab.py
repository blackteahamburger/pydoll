"""Critical Tab contract tests against a real ConnectionHandler + FakeCDPServer.

This is the "contract/glue" layer: the few scenarios that genuinely need the
real connection stack — event delivery through the real EventsManager worker,
navigation that waits for a load event, response parsing over a real socket,
and domain guards. The bulk of translate-only Tab methods live in the unit
suite against an in-memory FakeConnection (tests/unit/test_tab_commands.py).
"""

from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any, Callable

import pytest

from pydoll.constants import PageLoadState
from pydoll.exceptions import CommandFailed, WaitTimeout, WebSocketConnectionClosed
from pydoll.protocol.dom.methods import DomMethod
from pydoll.protocol.inspector.events import InspectorEvent
from pydoll.protocol.network.events import NetworkEvent
from pydoll.protocol.network.methods import NetworkMethod
from pydoll.protocol.page.events import PageEvent
from pydoll.protocol.page.methods import PageMethod
from pydoll.protocol.runtime.methods import RuntimeMethod

LOAD_EVENTS = [
    (None, PageEvent.LOAD_EVENT_FIRED),
    (PageLoadState.INTERACTIVE, PageEvent.DOM_CONTENT_EVENT_FIRED),
]


async def _wait_until(condition: Callable[[], Any], timeout: float = 2.0) -> Any:
    """Poll until condition() is truthy and return it; awaits async conditions."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = condition()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError('condition not met within timeout')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'enable_method, command, flag',
    [
        ('enable_page_events', PageMethod.ENABLE, 'page_events_enabled'),
        ('enable_network_events', NetworkMethod.ENABLE, 'network_events_enabled'),
        ('enable_dom_events', DomMethod.ENABLE, 'dom_events_enabled'),
        ('enable_runtime_events', RuntimeMethod.ENABLE, 'runtime_events_enabled'),
    ],
)
async def test_enable_event_domain_sets_flag_and_sends_command(
    cdp_server, fake_tab, enable_method, command, flag
):
    assert getattr(fake_tab, flag) is False
    await getattr(fake_tab, enable_method)()
    assert getattr(fake_tab, flag) is True
    assert cdp_server.commands_for(command)


@pytest.mark.asyncio
async def test_current_url_evaluates_location_and_returns_value(cdp_server, fake_tab):
    cdp_server.set_result(RuntimeMethod.EVALUATE, {'result': {'value': 'https://example.com/p'}})
    url = await fake_tab.current_url()
    assert url == 'https://example.com/p'
    sent = cdp_server.commands_for(RuntimeMethod.EVALUATE)[-1]
    assert sent['params']['expression'] == 'window.location.href'


@pytest.mark.asyncio
async def test_get_cookies_returns_parsed_cookies(cdp_server, fake_tab):
    cookies = [{'name': 'session', 'value': 'abc'}]
    cdp_server.set_result(NetworkMethod.GET_COOKIES, {'cookies': cookies})
    result = await fake_tab.get_cookies()
    assert result == cookies
    assert cdp_server.commands_for(NetworkMethod.GET_COOKIES)


@pytest.mark.asyncio
async def test_go_to_navigates_waits_for_load_and_restores_page_events(cdp_server, fake_tab):
    navigation = asyncio.create_task(fake_tab.go_to('https://example.com'))
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.NAVIGATE))
    await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED, {})
    await navigation
    navigate = cdp_server.commands_for(PageMethod.NAVIGATE)[-1]
    assert navigate['params']['url'] == 'https://example.com'
    assert fake_tab.page_events_enabled is False


@pytest.mark.asyncio
async def test_go_to_fails_fast_when_the_connection_drops_while_waiting_for_load(
    cdp_server, fake_tab
):
    navigation = asyncio.create_task(fake_tab.go_to('https://example.com', timeout=30))
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.NAVIGATE))
    await cdp_server.drop_connections()
    with pytest.raises(WebSocketConnectionClosed):
        await asyncio.wait_for(navigation, timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize('state, load_event', LOAD_EVENTS)
async def test_go_to_on_a_crashed_tab_does_not_take_the_blank_page_load_for_its_own(
    cdp_server, fake_tab, state, load_event
):
    fake_tab.page_load_state = state
    await fake_tab.enable_page_events()
    await cdp_server.push_event(InspectorEvent.TARGET_CRASHED)
    await _wait_until(lambda: fake_tab._connection_handler.target_crashed)

    navigation = asyncio.create_task(fake_tab.go_to('https://example.com', timeout=10))
    await _wait_until(
        lambda: [c['params']['url'] for c in cdp_server.commands_for(PageMethod.NAVIGATE)]
        == ['about:blank']
    )
    await asyncio.sleep(0.1)
    await cdp_server.push_event(load_event, {})
    await _wait_until(lambda: len(cdp_server.commands_for(PageMethod.NAVIGATE)) == 2)
    await asyncio.sleep(0.2)
    assert not navigation.done()

    await cdp_server.push_event(load_event, {})
    await asyncio.wait_for(navigation, timeout=5)


@pytest.mark.asyncio
async def test_go_to_preserves_page_events_when_already_enabled(cdp_server, fake_tab):
    await fake_tab.enable_page_events()
    navigation = asyncio.create_task(fake_tab.go_to('https://example.com'))
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.NAVIGATE))
    await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED, {})
    await navigation
    assert fake_tab.page_events_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize('state, load_event', LOAD_EVENTS)
async def test_refresh_reloads_waits_for_load_and_restores_page_events(
    cdp_server, fake_tab, state, load_event
):
    fake_tab.page_load_state = state
    reload = asyncio.create_task(fake_tab.refresh())
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.RELOAD))
    await cdp_server.push_event(load_event, {})
    await asyncio.wait_for(reload, timeout=5)
    assert cdp_server.commands_for(PageMethod.RELOAD)
    assert fake_tab.page_events_enabled is False


@pytest.mark.asyncio
async def test_expect_response_timeout_does_not_kill_the_event_worker(cdp_server, fake_tab):
    """``wait_for`` cancels the future the finished-callback used to read; the
    ``CancelledError`` that read raised escaped the events worker and stopped
    every later event until the socket reconnected. A slow sibling callback on
    the same event holds the dispatch open past the timeout to hit that window."""

    async def slow(_event):
        await asyncio.sleep(0.2)

    await fake_tab.on(NetworkEvent.LOADING_FINISHED, slow)
    with pytest.raises(WaitTimeout):
        async with fake_tab.expect_response('**/api/data', timeout=0.1):
            await cdp_server.push_event(NetworkEvent.LOADING_FINISHED, {'requestId': 'r1'})
            await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)

    markers: list[dict] = []
    await fake_tab.on('Custom.marker', markers.append)
    await cdp_server.push_event('Custom.marker')
    await _wait_until(lambda: len(markers) == 1)
    assert cdp_server.total_connections == 1


@pytest.mark.asyncio
async def test_on_sync_callback_receives_pushed_event(cdp_server, fake_tab):
    received = []
    await fake_tab.enable_page_events()
    await fake_tab.on(PageEvent.LOAD_EVENT_FIRED, received.append)
    await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED, {'frame': 'main'})
    await _wait_until(lambda: received)
    assert received[0]['params'] == {'frame': 'main'}


@pytest.mark.asyncio
async def test_on_async_callback_receives_pushed_event(cdp_server, fake_tab):
    received = []

    async def handler(event):
        received.append(event)

    await fake_tab.enable_page_events()
    await fake_tab.on(PageEvent.LOAD_EVENT_FIRED, handler)
    await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED, {'value': 1})
    await _wait_until(lambda: received)
    assert received[0]['params'] == {'value': 1}


@pytest.mark.asyncio
async def test_temporary_callback_fires_once(cdp_server, fake_tab):
    received = []
    marker = []
    await fake_tab.enable_page_events()
    await fake_tab.on('Custom.event', received.append, temporary=True)
    await fake_tab.on('Custom.marker', marker.append)
    await cdp_server.push_event('Custom.event', {'n': 1})
    await cdp_server.push_event('Custom.event', {'n': 2})
    await cdp_server.push_event('Custom.marker')
    await _wait_until(lambda: marker)
    assert len(received) == 1
    assert received[0]['params'] == {'n': 1}


@pytest.mark.asyncio
async def test_remove_callback_stops_delivery(cdp_server, fake_tab):
    received = []
    marker = []
    await fake_tab.enable_page_events()
    callback_id = await fake_tab.on('Custom.event', received.append)
    await fake_tab.on('Custom.marker', marker.append)
    await fake_tab.remove_callback(callback_id)
    await cdp_server.push_event('Custom.event', {})
    await cdp_server.push_event('Custom.marker', {})
    await _wait_until(lambda: marker)
    assert received == []


@pytest.mark.asyncio
async def test_clear_callbacks_removes_all(cdp_server, fake_tab):
    received = []
    await fake_tab.enable_page_events()
    await fake_tab.on('Custom.event', received.append)
    await fake_tab.clear_callbacks()
    marker = []
    await fake_tab.on('Custom.marker', marker.append)
    await cdp_server.push_event('Custom.event', {})
    await cdp_server.push_event('Custom.marker', {})
    await _wait_until(lambda: marker)
    assert received == []


@pytest.mark.asyncio
async def test_get_network_logs_records_and_filters_pushed_events(cdp_server, fake_tab):
    await fake_tab.enable_network_events()
    await cdp_server.push_event(
        NetworkEvent.REQUEST_WILL_BE_SENT,
        {'requestId': 'r1', 'request': {'url': 'https://example.com/api/users'}},
    )
    logs = await _wait_until(fake_tab.get_network_logs)
    assert len(logs) == 1
    assert await fake_tab.get_network_logs(filter='api')
    assert await fake_tab.get_network_logs(filter='nomatch') == []


@pytest.mark.asyncio
async def test_dialog_message_available_after_opening_event(cdp_server, fake_tab):
    await fake_tab.enable_page_events()
    await cdp_server.push_event(
        PageEvent.JAVASCRIPT_DIALOG_OPENING, {'message': 'Confirm?', 'type': 'confirm'}
    )
    await _wait_until(fake_tab.has_dialog)
    assert await fake_tab.get_dialog_message() == 'Confirm?'


@pytest.mark.asyncio
async def test_handle_dialog_sends_command_when_present(cdp_server, fake_tab):
    await fake_tab.enable_page_events()
    await cdp_server.push_event(
        PageEvent.JAVASCRIPT_DIALOG_OPENING, {'message': 'x', 'type': 'alert'}
    )
    await _wait_until(fake_tab.has_dialog)
    await fake_tab.handle_dialog(accept=True)
    sent = cdp_server.commands_for(PageMethod.HANDLE_JAVASCRIPT_DIALOG)[-1]
    assert sent['params']['accept'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('domain', ['Page', 'Network', 'Fetch', 'Runtime', 'DOM'])
async def test_disabling_a_lost_domain_never_reconnects_or_replays_it(
    cdp_server, fake_tab, domain
):
    name = domain.lower()
    other = 'Network' if domain == 'Page' else 'Page'
    await getattr(fake_tab, f'enable_{other.lower()}_events')()
    await getattr(fake_tab, f'enable_{name}_events')()
    await cdp_server.drop_connections()
    await asyncio.wait_for(fake_tab.wait_disconnected(), 2)

    assert await getattr(fake_tab, f'disable_{name}_events')() is None
    assert not getattr(fake_tab, f'{name}_events_enabled')
    assert not fake_tab.is_connected
    assert cdp_server.total_connections == 1
    assert not cdp_server.commands_for(f'{domain}.disable')

    await fake_tab.execute_command({'method': 'Page.getFrameTree'})
    assert len(cdp_server.commands_for(f'{domain}.enable')) == 1
    assert len(cdp_server.commands_for(f'{other}.enable')) == 2


@pytest.mark.asyncio
async def test_disabling_a_domain_while_its_session_ends(cdp_server, fake_tab):
    await fake_tab.enable_network_events()
    cdp_server.hang(NetworkMethod.DISABLE)
    disable = asyncio.create_task(fake_tab.disable_network_events())
    await _wait_until(lambda: cdp_server.commands_for(NetworkMethod.DISABLE))
    await cdp_server.drop_connections()
    assert await asyncio.wait_for(disable, 2) is None
    assert not fake_tab.network_events_enabled
    assert cdp_server.total_connections == 1

    await fake_tab.enable_page_events()
    assert len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 1


@pytest.mark.asyncio
async def test_cancelling_a_disable_does_not_report_success(cdp_server, fake_tab):
    await fake_tab.enable_network_events()
    cdp_server.hang(NetworkMethod.DISABLE)
    disable = asyncio.create_task(fake_tab.disable_network_events())
    await _wait_until(lambda: cdp_server.commands_for(NetworkMethod.DISABLE))
    disable.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disable
    assert fake_tab.network_events_enabled
    cdp_server.stop_hanging(NetworkMethod.DISABLE)
    assert await fake_tab.disable_network_events() is not None
    assert not fake_tab.network_events_enabled


@pytest.mark.asyncio
async def test_a_rejected_disable_keeps_the_subscription(cdp_server, fake_tab):
    await fake_tab.enable_network_events()
    cdp_server.set_error(NetworkMethod.DISABLE, -32000, 'cannot disable')
    with pytest.raises(CommandFailed, match='cannot disable'):
        await fake_tab.disable_network_events()
    assert fake_tab.network_events_enabled
    await cdp_server.drop_connections()
    await asyncio.wait_for(fake_tab.wait_disconnected(), 2)
    await fake_tab.enable_page_events()
    assert len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2


@pytest.mark.asyncio
async def test_disable_waits_for_a_reconnection_already_in_progress(cdp_server, fake_tab):
    await fake_tab.enable_network_events()
    await cdp_server.drop_connections()
    await asyncio.wait_for(fake_tab.wait_disconnected(), 2)
    cdp_server.hang(NetworkMethod.ENABLE)
    other = asyncio.create_task(fake_tab.enable_page_events())
    await _wait_until(lambda: len(cdp_server.commands_for(NetworkMethod.ENABLE)) == 2)
    restore = cdp_server.commands_for(NetworkMethod.ENABLE)[-1]
    disable = asyncio.create_task(fake_tab.disable_network_events())
    await asyncio.sleep(0)
    assert not cdp_server.commands_for(NetworkMethod.DISABLE)
    await cdp_server.send_raw(json.dumps({'id': restore['id'], 'result': {}}))
    _, response = await asyncio.wait_for(asyncio.gather(other, disable), 2)
    assert response['id'] == cdp_server.commands_for(NetworkMethod.DISABLE)[0]['id']
    assert fake_tab.page_events_enabled
    assert not fake_tab.network_events_enabled
    assert cdp_server.total_connections == 2


@pytest.mark.asyncio
async def test_file_chooser_cleanup_does_not_reopen_a_lost_tab(fake_tab, cdp_server):
    async with fake_tab.expect_file_chooser('example.txt'):
        await cdp_server.drop_connections()
        await asyncio.wait_for(fake_tab.wait_disconnected(), 2)
    assert not fake_tab.page_events_enabled
    assert not fake_tab.intercept_file_chooser_dialog_enabled
    assert cdp_server.total_connections == 1


@pytest.mark.asyncio
async def test_navigation_cleanup_does_not_reopen_a_lost_tab(fake_tab, cdp_server):
    cdp_server.set_result(PageMethod.NAVIGATE, {'frameId': 'root', 'loaderId': 'document'})
    visit = asyncio.create_task(fake_tab.go_to('https://example.test/', raise_for_status=True))
    await _wait_until(lambda: cdp_server.commands_for(PageMethod.NAVIGATE))
    await cdp_server.drop_connections()
    with pytest.raises(WebSocketConnectionClosed):
        await asyncio.wait_for(visit, 2)
    assert not fake_tab.page_events_enabled
    assert not fake_tab.network_events_enabled
    assert cdp_server.total_connections == 1


@pytest.mark.asyncio
async def test_wait_disconnected_does_not_open_a_connection(cdp_server, fake_tab):
    assert not fake_tab.is_connected
    error = await asyncio.wait_for(fake_tab.wait_disconnected(), timeout=1)
    assert isinstance(error, WebSocketConnectionClosed)
    assert cdp_server.total_connections == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('connected', [False, True])
async def test_detach_never_reconnects_or_sends_page_close(cdp_server, fake_tab, connected):
    listener = await fake_tab.on(PageEvent.LOAD_EVENT_FIRED, lambda _: None)
    if connected:
        await fake_tab.enable_page_events()
        await cdp_server.drop_connections()
        await asyncio.wait_for(fake_tab.wait_disconnected(), 2)
    await fake_tab.detach()
    assert not fake_tab.is_connected
    assert not fake_tab.page_events_enabled
    assert not await fake_tab.remove_callback(listener)
    for operation in (fake_tab.close(), fake_tab.title(), fake_tab.on('event', lambda _: None)):
        with pytest.raises(WebSocketConnectionClosed, match='detached'):
            await operation
    assert cdp_server.total_connections == int(connected)
    assert not cdp_server.commands_for(PageMethod.CLOSE)


@pytest.mark.asyncio
async def test_detach_fails_commands_and_releases_observers(cdp_server, fake_tab):
    cdp_server.hang(RuntimeMethod.EVALUATE)
    pending = asyncio.create_task(fake_tab.title())
    await _wait_until(lambda: cdp_server.commands_for(RuntimeMethod.EVALUATE))
    observer = asyncio.create_task(fake_tab.wait_disconnected())
    await asyncio.gather(fake_tab.detach(), fake_tab.detach())
    with pytest.raises(WebSocketConnectionClosed):
        await asyncio.wait_for(pending, 2)
    assert isinstance(await asyncio.wait_for(observer, 2), WebSocketConnectionClosed)
    await _wait_until(lambda: cdp_server.active_connections == 0)
    assert cdp_server.total_connections == 1


@pytest.mark.asyncio
async def test_detach_from_an_ordered_listener_does_not_cancel_it(cdp_server, fake_tab):
    finished = asyncio.Event()

    async def release(event):
        await fake_tab.detach()
        finished.set()

    await fake_tab.enable_page_events()
    await fake_tab._connection_handler.register_callback(PageEvent.LOAD_EVENT_FIRED, release)
    await cdp_server.push_event(PageEvent.LOAD_EVENT_FIRED)
    await asyncio.wait_for(finished.wait(), 2)
    assert not fake_tab.is_connected


@pytest.mark.asyncio
async def test_detach_during_a_handshake_releases_the_late_socket(
    cdp_server, fake_tab, monkeypatch
):
    connection = fake_tab._connection_handler
    connect = connection._ws_connector
    ready, resume = asyncio.Event(), asyncio.Event()

    async def slow_connect(*args, **kwargs):
        socket = await connect(*args, **kwargs)
        ready.set()
        await resume.wait()
        return socket

    monkeypatch.setattr(connection, '_ws_connector', slow_connect)
    sending = asyncio.create_task(fake_tab.title())
    await asyncio.wait_for(ready.wait(), 2)
    release = asyncio.create_task(fake_tab.detach())
    await asyncio.sleep(0)
    resume.set()
    await asyncio.wait_for(release, 2)
    with pytest.raises(WebSocketConnectionClosed):
        await sending
    await _wait_until(lambda: cdp_server.active_connections == 0)
    assert not cdp_server.received_commands


@pytest.mark.asyncio
async def test_wait_disconnected_tracks_only_the_current_socket(cdp_server, fake_tab):
    await fake_tab.enable_page_events()
    assert fake_tab.is_connected
    cancelled = asyncio.create_task(fake_tab.wait_disconnected())
    observer = asyncio.create_task(fake_tab.wait_disconnected())
    await asyncio.sleep(0)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    await fake_tab.enable_network_events()
    assert cdp_server.total_connections == 1
    assert not observer.done()

    await cdp_server.drop_connections()
    assert isinstance(await asyncio.wait_for(observer, timeout=2), WebSocketConnectionClosed)
    assert not fake_tab.is_connected
    assert cdp_server.total_connections == 1
    previous = cdp_server.total_connections
    await fake_tab.enable_dom_events()
    assert fake_tab.is_connected
    assert cdp_server.total_connections == previous + 1
    again = asyncio.create_task(fake_tab.wait_disconnected())
    await asyncio.sleep(0)
    assert not again.done()
    await cdp_server.drop_connections()
    assert isinstance(await asyncio.wait_for(again, timeout=2), WebSocketConnectionClosed)
