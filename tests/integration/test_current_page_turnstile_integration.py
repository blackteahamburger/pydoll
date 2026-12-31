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


def two_widgets():
    """Build two independent local controls with no remote resources."""
    html = """
    <title>untouched</title>
    <main>
      <form id="login"><div class="widget"></div></form>
      <form id="download"><div class="widget"><span></span></div></form>
      <div id="empty"></div>
    </main>
    <script>
    window.clicks = [];
    function mount(host, name) {
        const root = host.attachShadow({mode: 'closed'});
        const frame = document.createElement('iframe');
        frame.src = 'about:blank#challenges.cloudflare.com';
        frame.srcdoc = '<body></body>';
        frame.onload = () => {
            const inner = frame.contentDocument.body.attachShadow({mode: 'closed'});
            inner.innerHTML = '<input type="checkbox">';
            inner.querySelector('input').onclick = () => {
                clicks.push(name);
                document.title = clicks.join(',');
            };
        };
        root.appendChild(frame);
    }
    mount(document.querySelector('#login .widget'), 'login');
    mount(document.querySelector('#download span'), 'download');
    </script>
    """
    return 'data:text/html,' + quote(html)


@pytest.mark.asyncio
async def test_selector_limits_search_to_the_named_widget_or_its_descendants(tab):
    await tab.go_to(two_widgets())
    await tab.click_cloudflare_turnstile(widget_selector='#download .widget')
    assert await tab.title() == 'download'
    await tab.click_cloudflare_turnstile()
    assert await tab.title() == 'download,login'


@pytest.mark.asyncio
async def test_missing_and_ambiguous_selectors_never_click_a_neighbor(tab):
    await tab.go_to(two_widgets())
    for selector in ('#missing', '#empty'):
        with pytest.raises(WaitTimeout):
            await tab.click_cloudflare_turnstile(0, widget_selector=selector)
    for selector in ('.widget', 'main', 'input[=bad]'):
        with pytest.raises(ValueError, match='widget_selector'):
            await tab.click_cloudflare_turnstile(0, widget_selector=selector)
    assert await tab.title() == 'untouched'


@pytest.mark.asyncio
async def test_widget_inserted_after_first_lookup(tab):
    await tab.go_to(two_widgets())
    await tab.execute_script("""
        setTimeout(() => {
            const host = document.createElement('div');
            host.id = 'late';
            document.querySelector('#empty').replaceWith(host);
            mount(host, 'late');
        }, 300)
    """)
    await tab.click_cloudflare_turnstile(4, widget_selector='#late')
    assert await tab.title() == 'late'


@pytest.mark.asyncio
async def test_selected_context_surfaces_ambiguity_and_can_be_reused(tab):
    with pytest.raises(ValueError, match='widget_selector'):
        async with tab.expect_cloudflare_turnstile(widget_selector='.widget'):
            await tab.go_to(two_widgets())
    assert await tab.title() == 'untouched'
    async with tab.expect_cloudflare_turnstile(widget_selector='#download .widget'):
        await tab.go_to(two_widgets())
    assert await tab.title() == 'download'


def test_sync_both_entry_points_scope_the_click(ci_chrome_options):
    with Chrome(options=ci_chrome_options) as browser:
        tab = browser.start()
        with tab.expect_cloudflare_turnstile(widget_selector='#download .widget'):
            tab.go_to(two_widgets())
        assert tab.title() == 'download'
        tab.click_cloudflare_turnstile(widget_selector='#login .widget')
        assert tab.title() == 'download,login'
