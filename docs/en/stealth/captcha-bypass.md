# Cloudflare Turnstile

Pydoll can click a Cloudflare Turnstile checkbox for you, the same click a person makes on the widget. It does not solve image or puzzle challenges, and whether the click is accepted depends on your IP reputation and fingerprint, not on Pydoll. Treat this as automating the click, not defeating the captcha.

<iframe scrolling="no" src="/docs/resources/visuals/captcha-turnstile.html" aria-label="Pydoll clicking a Turnstile checkbox, with the outcome depending on IP reputation" style="width: 100%; height: 345px; border: 0;" loading="lazy"></iframe>

## Handle Turnstile while you navigate

The context manager waits for the Turnstile widget to appear during the block, clicks its checkbox, and lets your code continue once it has acted. Put the navigation that triggers the challenge inside the block.

=== "Sync"

    ```python
    from pydoll.sync import Chrome

    def main():
        with Chrome() as browser:
            tab = browser.start()

            with tab.expect_cloudflare_turnstile():
                tab.go_to('https://a-site-behind-turnstile.com')

            content = tab.find(id='protected-content', timeout=10, raise_exc=False)
            print(content.text() if content else 'Still challenged.')

    main()
    ```

=== "Async"

    ```python
    import asyncio

    from pydoll import Chrome


    async def main():
        async with Chrome() as browser:
            tab = await browser.start()

            async with tab.expect_cloudflare_turnstile():
                await tab.go_to('https://a-site-behind-turnstile.com')

            content = await tab.find(id='protected-content', timeout=10, raise_exc=False)
            print(await content.text() if content else 'Still challenged.')

    asyncio.run(main())
    ```

Replace the URL with the site you are automating. There is no public, stable Turnstile page to point at.

## Interact with a widget already on a test page

Use `await tab.click_cloudflare_turnstile(timeout=5)` on the current document. In the sync API, call `tab.click_cloudflare_turnstile(timeout=5)`. The first lookup starts immediately. A positive timeout is a time budget in seconds. Zero performs one lookup without polling.

The method returns `None` when the click completes and raises `WaitTimeout` when no actionable checkbox appears. Connection failures and cancellation propagate to the caller. Check your own application's response separately. Use test pages and test keys for automated checks.

## Choose one widget on a test page

By default, PyDoll uses the first matching widget. To choose a particular one, pass
a CSS selector for its container in the main document. For example, use
`widget_selector='#download .cf-turnstile'` with either
`click_cloudflare_turnstile()` or `expect_cloudflare_turnstile()`. Both the
sync and async APIs accept this keyword. The selector identifies the widget container.
The hidden response input serves a different purpose.

PyDoll looks up the container again on each attempt. A missing container never
causes a click elsewhere. An invalid selector, multiple matching containers or
several widgets inside the selected container raise `ValueError`. The context
manager handles the first load and stops its work before the tab can be reused.

## Give the widget time to appear

Some sites render Turnstile after the initial load. `time_to_wait_captcha` (default 5 seconds) is how long Pydoll waits for the widget before giving up. Raise it for a slow site.

=== "Sync"

    ```python
    with tab.expect_cloudflare_turnstile(time_to_wait_captcha=15):
        tab.go_to('https://a-site-behind-turnstile.com')
    ```

=== "Async"

    ```python
    async with tab.expect_cloudflare_turnstile(time_to_wait_captcha=15):
        await tab.go_to('https://a-site-behind-turnstile.com')
    ```

The context manager skips the interaction if the widget never appears within `time_to_wait_captcha`. The current-page method raises `WaitTimeout` instead.

Remove the old `custom_selector` and `time_before_click` arguments when migrating. PyDoll handles detection automatically.

## What determines whether the click is accepted

Clicking the checkbox is only part of it. Turnstile decides whether to accept it from signals Pydoll does not control:

- **IP reputation.** A clean residential or mobile IP is usually accepted; a datacenter IP is often challenged or blocked. No browser configuration overcomes a flagged IP. See [Proxies](../guides/proxies.md).
- **Fingerprint consistency.** The identity your browser presents must agree with itself and with your IP. Two things trip Turnstile most:
    - **A Chrome version mismatch.** With [Fingerprint injection](fingerprint-injection.md), the profile's advertised version must match the real binary (align it to `await browser.get_version()`), or the page stays on "Just a moment...".
    - **An identity that stops at the page.** The widget reads the fingerprint inside its own cross-origin iframe, so the profile has to reach there too. `apply_fingerprint()` does that by default (`cross_origin_iframes`), and matching the profile's locale, timezone, and geolocation to the egress IP rounds it out.
- **Headful vs headless.** Headless emits a weaker display signal that can lower the trust score, but it is not a wall. With a coherent fingerprint and a locale matched to the IP, headless clears Turnstile on a decent IP. On a marginal IP, prefer headful, or headful under a virtual framebuffer (Xvfb) on a server, so the display signal stops counting against you.

If the checkbox is clicked but a puzzle or image challenge follows, the trust score was too low. Pydoll cannot solve that challenge; improve the IP and fingerprint instead.

<iframe scrolling="no" src="/docs/resources/visuals/turnstile-trust-score.html" aria-label="IP reputation, fingerprint consistency, and browser mode feed a trust score that resolves to accepted, challenged, or blocked; the click Pydoll automates is only one input" style="width: 100%; height: 430px; border: 0;" loading="lazy"></iframe>

## What it does not do

- It does not solve image selection or puzzle challenges.
- It does not handle reCAPTCHA or hCaptcha. Those are not supported by this feature.
- It does not change your IP or fingerprint. Pair it with a good proxy and a consistent fingerprint for the click to land.

!!! warning "Respect the site's terms"
    Automating a captcha may violate a site's Terms of Service. Use this only where you are authorized to: testing your own applications, monitoring services you control, or research with permission.

## What's next

- [Staying undetected](index.md): how captcha handling fits with the rest of the stealth layers.
- [Proxies](../guides/proxies.md): the IP reputation that decides most Turnstile outcomes.
- [Human-like interactions](human-like-interactions.md): humanized behavior before and around the click.
