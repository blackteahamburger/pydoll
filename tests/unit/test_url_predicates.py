"""String URL filters are synchronous in both APIs."""

import asyncio
import inspect

import pytest

from pydoll.playwright._glob import URLMatcher
from pydoll.utils.url_match import url_matcher


@pytest.mark.parametrize('factory', [url_matcher, URLMatcher])
def test_async_url_filters_are_rejected(factory):
    class Filter:
        async def __call__(self, url):
            return False

    for predicate in (Filter(), Filter().__call__):
        with pytest.raises(TypeError, match='synchronous'):
            factory(predicate)


@pytest.mark.parametrize('playwright', [True, False])
def test_deferred_filters_are_closed_instead_of_matching_every_url(playwright):
    async def reject():
        return False

    coroutine = reject()

    def predicate(url):
        return coroutine

    matches = URLMatcher(predicate).matches if playwright else url_matcher(predicate)
    with pytest.raises(TypeError, match='synchronous'):
        matches('https://example.test/')
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'method,event,field',
    [
        ('expect_navigation', 'Page.frameNavigated', 'frame'),
        ('expect_request', 'Network.requestWillBeSent', 'request'),
        ('expect_response', 'Network.responseReceived', 'response'),
    ],
)
@pytest.mark.parametrize('error', [ValueError, asyncio.TimeoutError, asyncio.CancelledError])
async def test_filter_error_reaches_caller_and_stops_matching(
    fake_conn, fake_tab, method, event, field, error
):
    calls = []

    def fail(url):
        calls.append(url)
        raise error()

    with pytest.raises(error):
        async with getattr(fake_tab, method)(fail, timeout=0.1):
            for url in ('first', 'second'):
                for callback in fake_conn.callbacks_for(event):
                    callback({'params': {field: {'url': url}}})
    assert calls == ['first']
    assert not fake_conn._callbacks
    assert not fake_tab.page_events_enabled
    assert not fake_tab.network_events_enabled
