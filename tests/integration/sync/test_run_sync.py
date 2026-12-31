"""Public extension bridge for the synchronous API."""

import asyncio

import pytest
from typing_extensions import assert_type

from pydoll import Tab as AsyncTab
from pydoll.sync import Chrome, run_sync


def test_run_sync_uses_the_owner_loop_and_returns_raw_results(ci_chrome_options) -> None:
    async def extension(impl: AsyncTab) -> AsyncTab:
        assert await impl.title() == 'extension'
        return impl

    with Chrome(options=ci_chrome_options) as browser:
        tab = browser.start()
        tab.go_to('data:text/html,<title>extension</title>')
        impl = assert_type(tab.impl, AsyncTab)
        result = assert_type(run_sync(extension(impl), timeout=5), AsyncTab)
        assert result is tab.impl


def test_run_sync_propagates_exceptions_from_custom_awaitables() -> None:
    error = ValueError('extension failed')

    class Extension:
        def __await__(self):
            yield
            raise error

    with pytest.raises(ValueError, match='extension failed') as caught:
        run_sync(Extension())
    assert caught.value is error
    assert run_sync(asyncio.sleep(0, result='ready')) == 'ready'


def test_run_sync_leaves_a_pending_future_on_another_loop_untouched() -> None:
    loop = asyncio.new_event_loop()
    try:
        pending = loop.create_future()
        with pytest.raises(RuntimeError, match='different loop'):
            run_sync(pending, timeout=1)
        assert not pending.done()
        pending.cancel()
    finally:
        loop.close()
