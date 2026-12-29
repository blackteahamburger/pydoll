"""A borrowed tab must have no pending work from an earlier visit."""

import asyncio

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize('exit_mode', ['error', 'cancel', 'cancel-exit', 'reload'])
async def test_reuse_tab_after_context(tab, monkeypatch, enabled, exit_mode):
    if enabled:
        await tab.enable_page_events()
    started = asyncio.Event()
    stopped = asyncio.Event()
    release = asyncio.Event()
    entered = asyncio.Event()
    calls = []

    async def inert(*args, **kwargs):
        calls.append(1)
        started.set()
        try:
            await release.wait()
        finally:
            await asyncio.sleep(0)
            stopped.set()

    monkeypatch.setattr(tab, '_handle_cloudflare_turnstile', inert)

    async def visit():
        async with tab.expect_cloudflare_turnstile():
            await tab.go_to('data:text/html,<title>first</title>')
            await started.wait()
            entered.set()
            if exit_mode == 'error':
                raise ValueError('body')
            if exit_mode == 'cancel':
                await asyncio.Event().wait()
            if exit_mode == 'reload':
                await tab.go_to('data:text/html,<title>reload</title>')
                release.set()

    task = asyncio.create_task(visit())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if exit_mode.startswith('cancel'):
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif exit_mode == 'error':
            with pytest.raises(ValueError, match='body'):
                await task
        else:
            await task
        assert stopped.is_set()
        assert tab.page_events_enabled is enabled
        await tab.go_to('data:text/html,<title>next visit</title>')
        assert await tab.title() == 'next visit'
        assert calls == [1]
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
