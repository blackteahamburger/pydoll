"""Only ordinary local HTML controls are used in these tests."""

from unittest.mock import AsyncMock

import pytest

from pydoll.exceptions import WaitTimeout
from pydoll.sync import Chrome

HTML = 'data:text/html,<title>plain</title><input type="checkbox" id="ordinary">'


@pytest.mark.asyncio
async def test_current_document_does_not_reload_or_click_unrelated_controls(tab):
    await tab.go_to(HTML)
    await tab.execute_script("document.title = 'unchanged'")
    with pytest.raises(WaitTimeout):
        await tab.click_cloudflare_turnstile(timeout=0.1)
    assert await tab.title() == 'unchanged'
    checked = await tab.execute_script('return document.querySelector("input").checked')
    assert checked['result']['result']['value'] is False


def test_sync_action_waits_until_the_browser_action_finishes(ci_chrome_options, monkeypatch):
    with Chrome(options=ci_chrome_options) as browser:
        tab = browser.start()
        tab.go_to(HTML)
        with pytest.raises(WaitTimeout):
            tab.click_cloudflare_turnstile(timeout=0)

        async def click(checkbox):
            await checkbox.click()

        control = tab.find(id='ordinary')
        monkeypatch.setattr(
            tab.impl, '_find_cloudflare_shadow_root', AsyncMock(return_value=control.impl)
        )
        monkeypatch.setattr(tab.impl, '_click_cloudflare_checkbox', click)
        assert tab.click_cloudflare_turnstile(timeout=2) is None
        assert (
            tab.execute_script('return document.querySelector("input").checked')['result'][
                'result'
            ]['value']
            is True
        )
