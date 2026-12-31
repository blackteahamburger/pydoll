# 标签页

标签页是你所驱动的对象：导航、查找元素以及页面上的一切都通过它进行。一个浏览器可以同时持有许多标签页，你可以并发地驱动它们，而不必一次只处理一个。

## 打开和关闭标签页

`browser.start()` 给你第一个标签页。`browser.new_tab()` 打开更多，`tab.close()` 关闭一个。`with` 块结束时浏览器本身会关闭，连同它的每一个标签页。

=== "Sync"

    ```python
    from pydoll.sync import Chrome

    def main():
        with Chrome() as browser:
            tab = browser.start()
            tab.go_to('https://news.ycombinator.com')

            # 打开另一个标签页，已经导航好了
            docs = browser.new_tab('https://en.wikipedia.org/wiki/Web_scraping')
            print(docs.title())

            docs.close()

    main()
    ```

=== "Async"

    ```python
    import asyncio

    from pydoll import Chrome


    async def main():
        async with Chrome() as browser:
            tab = await browser.start()
            await tab.go_to('https://news.ycombinator.com')

            # 打开另一个标签页，已经导航好了
            docs = await browser.new_tab('https://en.wikipedia.org/wiki/Web_scraping')
            print(await docs.title())

            await docs.close()

    asyncio.run(main())
    ```

给 `new_tab(url)` 传一个 URL，标签页会在返回之前导航到那里。不带参数调用 `new_tab()` 则得到一个空白标签页，稍后再导航。

## 检查导航的 HTTP 状态

默认情况下，`go_to()` 允许你查看 HTTP 错误页面。在同步脚本中使用 `tab.go_to(url, raise_for_status=True)`，在异步脚本中使用 `await tab.go_to(url, raise_for_status=True)`，即可在收到 4xx 或 5xx 响应时抛出 `pydoll.exceptions.HTTPError`。

此检查只使用 HTTP 重定向后主文档的最终响应，忽略子框架和子资源，不会发起额外请求。同一文档内的片段跳转没有新响应可供检查。网络故障和加载超时仍分别抛出 `NavigationError` 和 `PageLoadTimeout`。

## 一次抓取多个页面

给每个页面一个自己的标签页，并让它们同时加载，这样加载时间会重叠，而不是叠加：同步 API 里用线程池，每个线程阻塞在自己的标签页上；异步 API 里用 `asyncio.gather`。把 `start()` 得到的标签页复用为第一个工作单元，而不是让它闲置。

=== "Sync"

    ```python
    from concurrent.futures import ThreadPoolExecutor

    from pydoll.sync import Chrome


    def title_of(tab, url):
        tab.go_to(url)
        return tab.title()


    def main():
        urls = [
            'https://en.wikipedia.org/wiki/Async/await',
            'https://en.wikipedia.org/wiki/Coroutine',
            'https://en.wikipedia.org/wiki/Web_scraping',
        ]
        with Chrome() as browser:
            first = browser.start()
            tabs = [first] + [browser.new_tab() for _ in urls[1:]]

            with ThreadPoolExecutor() as pool:
                titles = list(pool.map(title_of, tabs, urls))
            for title in titles:
                print(title)

    main()
    ```

=== "Async"

    ```python
    import asyncio

    from pydoll import Chrome


    async def title_of(tab, url):
        await tab.go_to(url)
        return await tab.title()


    async def main():
        urls = [
            'https://en.wikipedia.org/wiki/Async/await',
            'https://en.wikipedia.org/wiki/Coroutine',
            'https://en.wikipedia.org/wiki/Web_scraping',
        ]
        async with Chrome() as browser:
            first = await browser.start()
            tabs = [first] + [await browser.new_tab() for _ in urls[1:]]

            titles = await asyncio.gather(*(title_of(tab, url) for tab, url in zip(tabs, urls)))
            for title in titles:
                print(title)

    asyncio.run(main())
    ```

这三个页面并发加载，所以整个运行耗时大约等于最慢的那个单页。同步调用可以安全地从多个线程同时发起。关于 `gather` 如何工作，参见[实战中的异步 Python](../basics/async-python.md)。

## 列出打开的标签页

`browser.get_opened_tabs()` 返回每一个打开的标签页。最后一项是最近打开的。

=== "Sync"

    ```python
    with Chrome() as browser:
        browser.start()
        browser.new_tab('https://github.com')
        browser.new_tab('https://news.ycombinator.com')

        tabs = browser.get_opened_tabs()
        for tab in tabs:
            print(tab.current_url())
    ```

=== "Async"

    ```python
    async with Chrome() as browser:
        await browser.start()
        await browser.new_tab('https://github.com')
        await browser.new_tab('https://news.ycombinator.com')

        tabs = await browser.get_opened_tabs()
        for tab in tabs:
            print(await tab.current_url())
    ```

## 处理页面打开的标签页

当一次点击打开了一个标签页（带 `target="_blank"` 的链接），它会出现在 `get_opened_tabs()` 中。比较点击前后的列表，新的标签页就是最后一个。

=== "Sync"

    ```python
    before = len(browser.get_opened_tabs())

    link = tab.find(text='Open in new tab')
    link.click()

    tabs = browser.get_opened_tabs()
    if len(tabs) > before:
        new_tab = tabs[-1]
        print(new_tab.current_url())
    ```

=== "Async"

    ```python
    before = len(await browser.get_opened_tabs())

    link = await tab.find(text='Open in new tab')
    await link.click()

    tabs = await browser.get_opened_tabs()
    if len(tabs) > before:
        new_tab = tabs[-1]
        print(await new_tab.current_url())
    ```

## 把标签页带到前台

自动化驱动后台标签页没问题，但有些页面只在可见时才运行定时器或动画。`bring_to_front()` 把一个标签页设为活动的那个。

=== "Sync"

    ```python
    background_tab.bring_to_front()
    ```

=== "Async"

    ```python
    await background_tab.bring_to_front()
    ```

## 查看标签页连接

`tab.browser` 返回标签页所属的浏览器，页面关闭后仍可访问。同步 API 返回原来的同步 Chrome 或 Edge 对象。

`tab.is_connected` 只检查本地连接和接收任务，不会打开连接或发送命令。第一次发送命令前或连接暂时中断时，它可能为假。要确认页面是否仍然存在，可以在 `await tab.browser.get_targets()` 的结果中查找 `tab.target_id`。

即使连接已经断开，也可以调用 `await tab.disable_network_events()`。取消事件订阅的方法在连接正常时返回 CDP 响应，无连接时只在本地移除指定订阅并返回 `None`。下次发送命令时仍可恢复其他订阅。

使用 `reason = await tab.wait_disconnected()` 等待当前连接断开。返回的 `WebSocketConnectionClosed` 异常可用于检查原因或直接抛出。没有活动连接时会立即返回。重连后需要重新等待。取消等待不会关闭连接。同步形式为 `reason = tab.wait_disconnected()`。

## 释放标签页对象并保留页面

用户手动关闭页面后，或者需要保留浏览器中的页面时，调用 `await tab.detach()`（同步形式为 `tab.detach()`）。它会解除注册、移除回调并关闭连接，不向页面发送命令。并发调用只执行一次清理。即使调用方被取消，清理也会先完成。

原对象无法重新连接。如果页面仍然存在，可以通过 `await browser.get_opened_tabs()` 取得新对象。再次释放原对象不会影响新对象。需要关闭页面时，对仍关联页面的对象调用 `await tab.close()`。

## 下一步

- [浏览器上下文](browser-contexts.md)：给标签页隔离的 cookies 和会话。
- [Cookies 和会话](cookies-and-sessions.md)：把登录状态带到多个标签页。
- [实战中的异步 Python](../basics/async-python.md)：并发标签页背后的 `gather` 模式。
