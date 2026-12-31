"""Only ordinary local HTML controls are used in these tests."""

from urllib.parse import quote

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


def test_sync_clicks_once_on_the_loaded_document(ci_chrome_options):
    # srcdoc supplies the entire frame locally. Its inert URL fragment is just
    # the marker used by the existing widget lookup.
    html = """
    <title>ready</title>
    <div id="host"></div>
    <script>
    const root = document.getElementById('host').attachShadow({mode: 'open'});
    const frame = document.createElement('iframe');
    frame.src = 'about:blank#challenges.cloudflare.com';
    frame.srcdoc = '<body></body>';
    frame.onload = () => {
        const inner = frame.contentDocument.body.attachShadow({mode: 'open'});
        inner.innerHTML = '<input type="checkbox">';
        inner.querySelector('input').onclick = () => document.title += '-clicked';
    };
    root.appendChild(frame);
    </script>
    """
    with Chrome(options=ci_chrome_options) as browser:
        tab = browser.start()
        tab.go_to('data:text/html,' + quote(html))
        assert tab.click_cloudflare_turnstile(timeout=5) is None
        assert tab.title() == 'ready-clicked'
