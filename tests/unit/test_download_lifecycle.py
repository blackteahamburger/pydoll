"""Download timeout, cancellation, ownership and event ordering."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pydoll.exceptions import DownloadCanceled, DownloadTimeout
from pydoll.protocol.browser.types import DownloadBehavior
from pydoll.protocol.page.events import PageEvent

pytestmark = pytest.mark.asyncio
BEGIN = PageEvent.DOWNLOAD_WILL_BEGIN
PROGRESS = PageEvent.DOWNLOAD_PROGRESS


@pytest.fixture
def behavior(fake_tab):
    fake_tab._browser.set_download_behavior = AsyncMock()
    return fake_tab._browser.set_download_behavior


def _emit(connection, event, guid, **fields):
    for callback in connection.callbacks_for(event):
        callback({'method': event, 'params': {'guid': guid, **fields}})


def _directory(behavior):
    return Path(behavior.await_args_list[0].kwargs['download_path'])


def _assert_clean(connection, tab, behavior, page_enabled=False):
    assert not connection.callbacks_for(BEGIN)
    assert not connection.callbacks_for(PROGRESS)
    assert tab.page_events_enabled is page_enabled
    assert behavior.await_args.kwargs['behavior'] == DownloadBehavior.DEFAULT


@pytest.mark.parametrize('keep', [True, False])
@pytest.mark.parametrize('page', [True, False])
@pytest.mark.parametrize('error', [DownloadTimeout, ValueError, asyncio.CancelledError])
async def test_context_cleans_up_before_a_download_starts(
    fake_tab, fake_conn, behavior, tmp_path, keep, page, error
):
    if page:
        await fake_tab.enable_page_events()
    with pytest.raises(error):
        async with fake_tab.expect_download(tmp_path if keep else None, timeout=0.01):
            directory = _directory(behavior)
            (directory / 'partial').touch()
            if error is not DownloadTimeout:
                raise error()
    _assert_clean(fake_conn, fake_tab, behavior, page)
    assert directory.exists() is keep
    assert (directory / 'partial').exists() is keep


async def test_first_download_owns_completion_and_handle_waits_are_independent(
    fake_tab, fake_conn, behavior
):
    async with fake_tab.expect_download(timeout=1) as handle:
        directory = _directory(behavior)
        _emit(fake_conn, PROGRESS, 'before', state='completed')
        with pytest.raises(asyncio.TimeoutError):
            await handle.wait_started(timeout=0)
        _emit(fake_conn, BEGIN, 'one', suggestedFilename='first')
        _emit(fake_conn, BEGIN, 'two', suggestedFilename='second')
        await handle.wait_started()
        _emit(fake_conn, PROGRESS, 'two', state='completed')
        _emit(fake_conn, PROGRESS, 'one', state='inProgress')
        with pytest.raises(asyncio.TimeoutError):
            await handle.wait_finished(timeout=0)
        assert handle.file_path is None
        (directory / 'first').write_bytes(b'first download')
        _emit(fake_conn, PROGRESS, 'one', state='completed')
        _emit(fake_conn, PROGRESS, 'one', state='canceled')
        assert await handle.read_bytes() == b'first download'
    assert not directory.exists()
    _assert_clean(fake_conn, fake_tab, behavior)


async def test_cleanup_does_not_unlink_a_path_outside_the_temp_dir(
    fake_tab, fake_conn, behavior, tmp_path
):
    other = tmp_path / 'existing'
    other.write_bytes(b'unchanged')
    async with fake_tab.expect_download():
        _emit(fake_conn, BEGIN, 'one', suggestedFilename='other')
        _emit(fake_conn, PROGRESS, 'one', state='completed', filePath=str(other))
    assert other.read_bytes() == b'unchanged'
    assert not _directory(behavior).exists()


async def test_browser_cancellation_does_not_wait_for_timeout(fake_tab, fake_conn, behavior):
    with pytest.raises(DownloadTimeout) as canceled:
        async with fake_tab.expect_download(timeout=1):
            _emit(fake_conn, BEGIN, 'one', suggestedFilename='cancelled')
            _emit(fake_conn, PROGRESS, 'one', state='canceled')
    assert isinstance(canceled.value, DownloadCanceled)
    _assert_clean(fake_conn, fake_tab, behavior)
    assert not _directory(behavior).exists()


async def test_registration_failure_unwinds_prior_steps(fake_tab, fake_conn, behavior):
    register = fake_conn.register_callback

    async def fail_progress(event, callback, temporary=False):
        if event == PROGRESS:
            raise ValueError('registration')
        return await register(event, callback, temporary)

    fake_conn.register_callback = fail_progress
    with pytest.raises(ValueError, match='registration'):
        async with fake_tab.expect_download():
            pytest.fail('registration should have failed')
    _assert_clean(fake_conn, fake_tab, behavior)
    assert not _directory(behavior).exists()


async def test_cleanup_after_a_failed_behavior_reset(fake_tab, fake_conn, behavior):
    behavior.side_effect = [None, ValueError('reset')]
    with pytest.raises(ValueError, match='reset'):
        async with fake_tab.expect_download(timeout=0.01):
            pass
    _assert_clean(fake_conn, fake_tab, behavior)
    assert not _directory(behavior).exists()


async def test_cancel_during_configuration_restores_download_behavior(fake_tab, fake_conn, behavior):
    behavior.side_effect = [asyncio.CancelledError(), None]
    with pytest.raises(asyncio.CancelledError):
        async with fake_tab.expect_download():
            pytest.fail('configuration should have been cancelled')
    _assert_clean(fake_conn, fake_tab, behavior)
    assert not _directory(behavior).exists()


@pytest.mark.parametrize('started', [True, False])
async def test_cancellation_with_a_download_event_does_not_cancel_the_handle(
    fake_tab, fake_conn, behavior, started
):
    async with fake_tab.expect_download(timeout=1) as handle:
        if not started:
            _emit(fake_conn, BEGIN, 'one', suggestedFilename='one')
        waiter = handle.wait_started if started else handle.wait_finished
        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        if started:
            _emit(fake_conn, BEGIN, 'one', suggestedFilename='one')
        else:
            _emit(fake_conn, PROGRESS, 'one', state='completed')
        assert task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await waiter(timeout=0)
        if started:
            _emit(fake_conn, PROGRESS, 'one', state='completed')
    _assert_clean(fake_conn, fake_tab, behavior)
