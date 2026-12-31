"""The file chooser owns one upload and restores only the state it changed."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pydoll.exceptions import CommandFailed
from pydoll.protocol.page.events import PageEvent

pytestmark = pytest.mark.asyncio
CHOOSER = PageEvent.FILE_CHOOSER_OPENED


def _open(connection, node=5):
    for callback in connection.callbacks_for(CHOOSER):
        callback({'method': CHOOSER, 'params': {'backendNodeId': node}})


@pytest.mark.parametrize('page', [False, True])
@pytest.mark.parametrize('intercept', [False, True])
@pytest.mark.parametrize('error', [None, ValueError, asyncio.CancelledError])
async def test_unused_listener_never_handles_a_later_chooser(
    fake_conn, fake_tab, page, intercept, error
):
    if page:
        await fake_tab.enable_page_events()
    if intercept:
        await fake_tab.enable_intercept_file_chooser_dialog()

    async def open_context():
        async with fake_tab.expect_file_chooser('unused.txt'):
            assert fake_tab.page_events_enabled
            assert fake_tab.intercept_file_chooser_dialog_enabled
            assert len(fake_conn.callbacks_for(CHOOSER)) == 1
            if error:
                raise error()

    if error:
        with pytest.raises(error):
            await open_context()
    else:
        await open_context()
    assert fake_tab.page_events_enabled is page
    assert fake_tab.intercept_file_chooser_dialog_enabled is intercept
    assert not fake_conn.callbacks_for(CHOOSER)
    _open(fake_conn)
    assert not fake_conn.commands_for('DOM.setFileInputFiles')


async def test_first_chooser_upload_is_finished_before_exit(fake_conn, fake_tab, tmp_path):
    async with fake_tab.expect_file_chooser([tmp_path / 'a', 'b']):
        _open(fake_conn)
        _open(fake_conn, 6)
    commands = fake_conn.commands_for('DOM.setFileInputFiles')
    assert len(commands) == 1
    assert commands[0]['params'] == {'backendNodeId': 5, 'files': [str(tmp_path / 'a'), 'b']}
    assert not fake_conn.callbacks_for(CHOOSER)


async def test_upload_error_propagates_after_cleanup(fake_conn, fake_tab):
    fake_conn.set_failure('DOM.setFileInputFiles', -1, 'upload failed')
    with pytest.raises(CommandFailed, match='upload failed'):
        async with fake_tab.expect_file_chooser('a'):
            _open(fake_conn)
    assert not fake_conn.callbacks_for(CHOOSER)
    assert not fake_tab.page_events_enabled
    assert not fake_tab.intercept_file_chooser_dialog_enabled


async def test_registration_failure_restores_state(fake_conn, fake_tab):
    fake_conn.register_callback = AsyncMock(side_effect=ValueError('registration'))
    with pytest.raises(ValueError, match='registration'):
        async with fake_tab.expect_file_chooser('a'):
            pytest.fail('registration failed before entering the block')
    assert not fake_tab.page_events_enabled
    assert not fake_tab.intercept_file_chooser_dialog_enabled


async def test_cancellation_drains_the_upload(fake_conn, fake_tab, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()
    execute = fake_conn.execute_command

    async def block(command, **kwargs):
        if command['method'] != 'DOM.setFileInputFiles':
            return await execute(command, **kwargs)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(fake_conn, 'execute_command', block)

    async def choose():
        async with fake_tab.expect_file_chooser('a'):
            _open(fake_conn)
            await asyncio.Event().wait()

    task = asyncio.create_task(choose())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert not fake_conn.callbacks_for(CHOOSER)
    assert not fake_tab.page_events_enabled
    assert not fake_tab.intercept_file_chooser_dialog_enabled
