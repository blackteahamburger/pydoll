"""Handle events without a payload and remote objects without a usable value."""

import pytest

from pydoll.browser.requests.har_recorder import HarRecorder
from pydoll.exceptions import HTTPError, InvalidResponse, NoDialogPresent
from pydoll.protocol.network.events import NetworkEvent


@pytest.mark.parametrize(
    'callback',
    [
        '_on_request_will_be_sent',
        '_on_request_extra_info',
        '_on_response_received',
        '_on_response_extra_info',
        '_on_data_received',
        '_on_loading_finished',
        '_on_loading_failed',
    ],
)
def test_har_ignores_events_without_params(fake_tab, callback):
    recorder = HarRecorder(fake_tab)
    getattr(recorder, callback)({'method': 'Network.test'})
    assert recorder._entries == []
    assert not recorder._pending


def test_request_metadata_skips_events_without_params(fake_tab):
    request = fake_tab.request
    request._requests_received = [{'method': NetworkEvent.RESPONSE_RECEIVED_EXTRA_INFO}]
    request._requests_sent = [{'method': NetworkEvent.REQUEST_WILL_BE_SENT}]
    assert request._extract_set_cookies() == []
    assert request._extract_received_headers() == []
    assert request._extract_sent_headers() == []


@pytest.mark.asyncio
async def test_fetch_without_a_value_raises_http_error_and_releases_callbacks(fake_conn, fake_tab):
    fake_conn.set_response('Runtime.evaluate', {'result': {'type': 'undefined'}})
    with pytest.raises(HTTPError, match='response object'):
        await fake_tab.request.get('https://example.test/')
    assert not fake_conn._callbacks


@pytest.mark.asyncio
async def test_filtered_logs_skip_events_without_params(fake_conn, fake_tab):
    await fake_tab.enable_network_events()
    match = {'params': {'request': {'url': 'https://example.test/'}}}
    fake_conn.network_logs = [{'method': NetworkEvent.REQUEST_WILL_BE_SENT}, match]
    assert await fake_tab.get_network_logs('example.test') == [match]


@pytest.mark.asyncio
async def test_incomplete_dialog_has_no_message(fake_conn, fake_tab):
    fake_conn.dialog = {'method': 'Page.javascriptDialogOpening'}
    with pytest.raises(NoDialogPresent):
        await fake_tab.get_dialog_message()


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['current_url', 'page_source'])
async def test_missing_string_result_raises_protocol_error(fake_conn, fake_tab, method):
    fake_conn.set_response('Runtime.evaluate', {'result': {'type': 'undefined'}})
    with pytest.raises(InvalidResponse):
        await getattr(fake_tab, method)()
