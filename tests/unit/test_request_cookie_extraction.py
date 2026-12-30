"""Check attribution of request, response and extra headers independently of CDP timing."""

import asyncio

import pytest

from pydoll.browser.requests.request import _RequestCapture


def _start(capture, request_id='main', *, source=None, kind='Fetch'):
    capture.request_sent({
        'params': {
            'requestId': request_id,
            'type': kind,
            'request': {'headers': {'X-Source': request_id}},
            'initiator': {'stack': {'callFrames': [{'url': source or capture.source_url}]}},
        },
    })


def _extra(value, request_id='main'):
    return {'params': {'requestId': request_id, 'headers': {'Set-Cookie': value}}}


def test_extract_set_cookies_parses_name_and_value():
    capture = _RequestCapture()
    _start(capture)
    capture.response_extra(_extra('session=abc123; Path=/; HttpOnly'))
    assert capture.cookies() == [{'name': 'session', 'value': 'abc123'}]


def test_extract_set_cookies_skips_malformed_lines():
    capture = _RequestCapture()
    _start(capture)
    capture.response_extra(_extra(
        'good=value1; Path=/\nnovalue\n=emptyname; Path=/\nsecond=value2\ngood=value1'
    ))
    assert capture.cookies() == [
        {'name': 'good', 'value': 'value1'},
        {'name': 'second', 'value': 'value2'},
    ]


def test_extract_set_cookies_ignores_non_extra_info_events():
    capture = _RequestCapture()
    _start(capture)
    capture.response_received({
        'params': {'requestId': 'main', 'response': {'headers': {'Set-Cookie': 'x=1'}}}
    })
    assert capture.cookies() == []


def test_extract_set_cookies_empty_without_events():
    assert _RequestCapture().cookies() == []


def test_extra_info_may_precede_the_initiator_and_can_arrive_out_of_order():
    capture = _RequestCapture()
    capture.request_extra({'params': {'requestId': 'other', 'headers': {'X-Other': 'yes'}}})
    capture.response_extra(_extra('wrong=1', 'other'))
    capture.response_extra(_extra('right=2'))
    _start(capture, 'preflight', kind='Preflight')
    _start(capture, 'other', source='page.js')
    _start(capture)
    capture.request_extra({'params': {'requestId': 'main', 'headers': {'x-source': 'wire'}}})
    capture.response_received({
        'params': {'requestId': 'other', 'response': {'headers': {'X-Other': 'yes'}}}
    })
    assert capture.request_headers() == [{'name': 'x-source', 'value': 'wire'}]
    assert capture.response_headers({}) == [{'name': 'Set-Cookie', 'value': 'right=2'}]
    assert capture.cookies() == [{'name': 'right', 'value': '2'}]


def test_keep_only_the_final_redirect_hop_and_handle_missing_extra_info():
    capture = _RequestCapture()
    _start(capture)
    capture.response_extra(_extra('redirect=1'))
    capture.request_extra({'params': {'requestId': 'main', 'headers': {'X-From': 'redirect'}}})
    capture.request_sent({
        'params': {
            'requestId': 'main', 'redirectHasExtraInfo': True,
            'request': {'headers': {'X-From': 'final'}},
        }
    })
    assert capture.cookies() == []
    assert capture.request_headers() == [{'name': 'X-From', 'value': 'final'}]
    capture.response_extra({
        'params': {'requestId': 'main', 'headers': {'set-cookie': 'final=a=b; Secure'}}
    })
    assert capture.cookies() == [{'name': 'final', 'value': 'a=b'}]


def test_missing_initiator_never_borrows_page_headers_or_cookies():
    capture = _RequestCapture()
    capture.request_sent({'params': {'requestId': 'other', 'initiator': {'type': 'other'}}})
    capture.request_extra({'params': {'requestId': 'other', 'headers': {'X-Other': 'page'}}})
    capture.response_extra(_extra('page=1', 'other'))
    for handler in (
        capture.request_sent, capture.request_extra, capture.response_received, capture.response_extra
    ):
        handler({})
    assert capture.request_headers() == []
    assert capture.response_headers({'X-Fallback': 'ok'}) == [{'name': 'X-Fallback', 'value': 'ok'}]
    assert capture.cookies() == []


def test_cached_response_without_extra_info_does_not_reuse_old_headers():
    capture = _RequestCapture()
    _start(capture)
    capture.response_extra(_extra('old=1'))
    capture.response_received({
        'params': {'requestId': 'main', 'hasExtraInfo': False, 'response': {'headers': {}}}
    })
    assert capture.response_headers({'X-Fallback': 'ignored'}) == []
    assert capture.cookies() == []


def _incomplete_capture():
    capture = _RequestCapture()
    _start(capture)
    capture.response_received({
        'params': {'requestId': 'main', 'hasExtraInfo': True, 'response': {'headers': {}}}
    })
    capture.response_extra(_extra('arrived=1'))
    return capture


@pytest.mark.asyncio
async def test_missing_promised_event_does_not_hang(monkeypatch):
    capture = _incomplete_capture()
    monkeypatch.setattr('pydoll.browser.requests.request._EXTRA_INFO_TIMEOUT', 0.01)
    await asyncio.wait_for(capture.wait_for_extra_info(), 0.5)
    assert capture.cookies() == [{'name': 'arrived', 'value': '1'}]


@pytest.mark.asyncio
async def test_extra_info_wait_respects_cancellation():
    capture = _incomplete_capture()
    task = asyncio.create_task(capture.wait_for_extra_info())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancellation_with_the_last_extra_header_reaches_the_caller():
    capture = _incomplete_capture()
    task = asyncio.create_task(capture.wait_for_extra_info())
    await asyncio.sleep(0)
    capture.request_extra({'params': {'requestId': 'main', 'headers': {}}})
    assert task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
