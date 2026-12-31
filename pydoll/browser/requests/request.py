"""
This module provides a Request class that mimics the behavior of requests.
It allows making HTTP requests using the browser's fetch API.
"""

from __future__ import annotations

import asyncio
import json as jsonlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from uuid import uuid4

from pydoll.browser.requests.har_recorder import HarCapture, HarRecorder
from pydoll.browser.requests.response import Response
from pydoll.commands.runtime_commands import RuntimeCommands
from pydoll.constants import Scripts
from pydoll.exceptions import HTTPError
from pydoll.protocol.fetch.types import HeaderEntry
from pydoll.protocol.network.events import (
    NetworkEvent,
    RequestWillBeSentEvent,
    RequestWillBeSentExtraInfoEvent,
    ResponseReceivedEvent,
    ResponseReceivedExtraInfoEvent,
)
from pydoll.protocol.network.types import CookieParam, Headers, ResourceType

logger = logging.getLogger(__name__)

# A disconnected renderer or incomplete CDP implementation may omit promised events.
_EXTRA_INFO_TIMEOUT = 1.0

if TYPE_CHECKING:
    from pydoll.browser.tab import Tab
    from pydoll.protocol.runtime.methods import EvaluateResponse


class Request:
    """High-level interface for making HTTP requests using the browser's fetch API.

    This class provides a requests-like interface that executes HTTP requests in the
    browser's JavaScript context. All requests inherit the browser's current session
    state including cookies, authentication headers, and other automatic browser
    behaviors. This allows for seamless interaction with websites that require
    authentication or have complex cookie management.

    Key Features:
    - Executes requests in the browser's JavaScript context using fetch API
    - Automatically includes browser cookies and session state
    - Preserves browser's security context and CORS policies
    - Captures both request and response headers for analysis
    - Supports all standard HTTP methods (GET, POST, PUT, DELETE, etc.)

    Note:
    - Headers passed to methods are additional headers, not replacements
    - Browser's automatic headers (User-Agent, Accept, etc.) are preserved
    - Cookies are managed automatically by the browser
    """

    def __init__(self, tab: Tab):
        """Initialize a new Request instance bound to a browser tab.

        Args:
            tab: The browser tab instance where requests will be executed.
                This tab provides the JavaScript execution context and maintains
                the browser's session state (cookies, authentication, etc.).
        """
        self.tab = tab
        logger.debug('Request helper initialized for tab')

    async def request(
        self,
        method: str,
        url: str,
        params: dict[str, str] | None = None,
        data: dict | list | tuple | str | bytes | None = None,
        json: dict[str, Any] | None = None,
        headers: list[HeaderEntry] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Execute an HTTP request in the browser's JavaScript context.

        This method uses the browser's fetch API to make requests, inheriting all
        browser session state including cookies, authentication, and security context.
        The request is executed as if made by the browser itself.

        Args:
            method: HTTP method (GET, POST, PUT, DELETE, etc.). Case insensitive.
            url: Target URL for the request. Can be relative or absolute.
            params: Query parameters to append to the URL. These are URL-encoded
                and merged with any existing query string in the URL.
            data: Request body data. Behavior depends on type:
                - dict/list/tuple: URL-encoded as form data (application/x-www-form-urlencoded)
                - str/bytes: Sent as-is with no Content-Type modification
                Mutually exclusive with 'json' parameter.
            json: Data to be JSON-serialized as request body. Automatically sets
                Content-Type to application/json. Mutually exclusive with 'data'.
            headers: Additional headers to include. These are ADDED to browser's
                automatic headers, not replacements.
                Format: [{'name': 'X-Custom', 'value': 'value'}]
            **kwargs: Additional fetch API options (e.g., credentials, mode, cache).

        Returns:
            Response object containing status, headers, content, and cookies from
            both the request and response phases.

        Raises:
            HTTPError: If the request execution fails or network error occurs.

        Note:
            - Browser cookies are automatically included
            - CORS policies are enforced by the browser
            - Authentication headers are preserved from browser session
            - Headers and cookies describe the final exchange after redirects.
              If the browser omits the initiator stack, only response headers
              visible to fetch are available.
            - When CDP promises additional headers, the request waits up to one
              second for any that have not arrived by the time fetch returns.
        """
        final_url = self._build_url_with_params(url, params)
        options = self._build_request_options(method, headers, json, data, **kwargs)
        logger.info(f'Executing request: method={method.upper()}, url={final_url}')
        logger.debug(
            f'Executing request: method={method.upper()}, url={final_url}, '
            f'headers={bool(headers)}, json={json is not None}, data={data is not None}'
        )
        capture = _RequestCapture()
        try:
            async with self.tab._listen_for_events(
                'network',
                (NetworkEvent.REQUEST_WILL_BE_SENT, capture.request_sent),
                (NetworkEvent.REQUEST_WILL_BE_SENT_EXTRA_INFO, capture.request_extra),
                (NetworkEvent.RESPONSE_RECEIVED, capture.response_received),
                (NetworkEvent.RESPONSE_RECEIVED_EXTRA_INFO, capture.response_extra),
            ):
                result = await self._execute_fetch_request(final_url, options, capture.source_url)
                await capture.wait_for_extra_info()
        except Exception as exc:
            logger.error(f'Request failed: {exc}')
            raise HTTPError(f'Request failed: {str(exc)}') from exc
        result_value = result['result']['result'].get('value')
        if not isinstance(result_value, dict):
            raise HTTPError('Fetch did not return a response object')
        if 'error' in result_value:
            raise HTTPError(f'Fetch error: {result_value["error"]}')
        return self._build_response(result_value, capture)

    async def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Execute a GET request for retrieving data.

        Args:
            url: Target URL to retrieve data from.
            params: Query parameters to append to URL.
            **kwargs: Additional fetch options.

        Returns:
            Response object with retrieved data.
        """
        return await self.request('GET', url, params=params, **kwargs)

    async def post(
        self,
        url: str,
        data: dict | list | tuple | str | bytes | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Execute a POST request for creating or submitting data.

        Args:
            url: Target URL for data submission.
            data: Form data to submit (URL-encoded).
            json: JSON data to submit.
            **kwargs: Additional fetch options.

        Returns:
            Response object with server's response to the submission.
        """
        return await self.request('POST', url, data=data, json=json, **kwargs)

    async def put(
        self,
        url: str,
        data: dict | list | tuple | str | bytes | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Execute a PUT request for updating/replacing resources.

        Args:
            url: Target URL of resource to update.
            data: Form data for the update.
            json: JSON data for the update.
            **kwargs: Additional fetch options.

        Returns:
            Response object confirming the update operation.
        """
        return await self.request('PUT', url, data=data, json=json, **kwargs)

    async def patch(
        self,
        url: str,
        data: dict | list | tuple | str | bytes | None = None,
        json: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Response:
        """Execute a PATCH request for partial resource updates.

        Args:
            url: Target URL of resource to partially update.
            data: Form data with changes to apply.
            json: JSON data with changes to apply.
            **kwargs: Additional fetch options.

        Returns:
            Response object confirming the partial update.
        """
        return await self.request('PATCH', url, data=data, json=json, **kwargs)

    async def delete(self, url: str, **kwargs: Any) -> Response:
        """Execute a DELETE request for removing resources.

        Args:
            url: Target URL of resource to delete.
            **kwargs: Additional fetch options.

        Returns:
            Response object confirming the deletion.
        """
        return await self.request('DELETE', url, **kwargs)

    async def head(self, url: str, **kwargs: Any) -> Response:
        """Execute a HEAD request to retrieve only response headers.

        Useful for checking resource existence, size, or modification date
        without downloading the full content.

        Args:
            url: Target URL to check headers for.
            **kwargs: Additional fetch options.

        Returns:
            Response object with headers but no body content.
        """
        return await self.request('HEAD', url, **kwargs)

    async def options(self, url: str, **kwargs: Any) -> Response:
        """Execute an OPTIONS request to check allowed methods and capabilities.

        Used for CORS preflight checks and discovering server capabilities.

        Args:
            url: Target URL to check options for.
            **kwargs: Additional fetch options.

        Returns:
            Response object with allowed methods and CORS headers.
        """
        return await self.request('OPTIONS', url, **kwargs)

    @asynccontextmanager
    async def record(
        self,
        resource_types: list[ResourceType] | None = None,
    ) -> AsyncIterator[HarCapture]:
        """Record network traffic as HAR.

        Context manager that captures all network activity on the tab
        and produces a HarCapture object for export.

        Args:
            resource_types: Optional list of resource types to capture.
                When provided, only requests matching these types are
                recorded. When None (default), all resource types are
                captured.

        Usage::

            async with tab.request.record() as capture:
                await tab.go_to('https://example.com')
            capture.save('flow.har')

            # Record only fetch and XHR requests
            async with tab.request.record(
                resource_types=[ResourceType.FETCH, ResourceType.XHR]
            ) as capture:
                await tab.go_to('https://example.com')
            capture.save('api_calls.har')

        Yields:
            HarCapture: Object with .save(), .to_dict(), and .entries.
        """
        recorder = HarRecorder(self.tab, resource_types=resource_types)
        capture = HarCapture(recorder)
        await recorder.start()
        try:
            yield capture
        finally:
            await recorder.stop()

    @staticmethod
    def _build_url_with_params(url: str, params: dict[str, str] | None) -> str:
        """Build final URL with query parameters."""
        logger.debug(f'Building URL with params: url={url}, params={params}')
        if not params:
            return url

        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        for key, value in params.items():
            query[key] = [value]

        return urlunparse(parsed._replace(query=urlencode(query, doseq=True)))

    def _build_request_options(
        self,
        method: str,
        headers: list[HeaderEntry] | None,
        json: dict[str, Any] | None,
        data: dict | list | tuple | str | bytes | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Build request options dictionary."""
        headers_dict = self._convert_header_entries_to_dict(headers) if headers else {}
        options = {
            'method': method.upper(),
            'headers': headers_dict,
            **kwargs,
        }
        logger.debug(f'Building request options: options={options}')
        self._add_request_body(options, json, data)
        return options

    def _add_request_body(
        self,
        options: dict[str, Any],
        json: dict[str, Any] | None,
        data: dict | list | tuple | str | bytes | None,
    ) -> None:
        """Add request body and appropriate Content-Type header."""
        if json is not None:
            self._handle_json_options(options, json)
        elif data is not None:
            self._handle_data_options(options, data)

    @staticmethod
    def _handle_json_options(options: dict[str, Any], json: dict[str, Any] | None) -> None:
        """Handle JSON options."""
        options['body'] = jsonlib.dumps(json)
        options['headers'].setdefault('Content-Type', 'application/json')
        logger.debug('Request JSON body set and content-type applied')

    @staticmethod
    def _handle_data_options(
        options: dict[str, Any], data: dict | list | tuple | str | bytes | None
    ) -> None:
        """Handle data options."""
        if isinstance(data, (dict, list, tuple)):
            options['body'] = urlencode(data, doseq=True)
            options['headers'].setdefault('Content-Type', 'application/x-www-form-urlencoded')
            logger.debug('Request data encoded as form-urlencoded')
        else:
            options['body'] = data
            logger.debug('Request data set as raw payload')

    async def _execute_fetch_request(
        self, url: str, options: dict[str, Any], source_url: str
    ) -> EvaluateResponse:
        """Execute the fetch request using browser's runtime."""
        script = Scripts.MAKE_REQUEST.format(url=jsonlib.dumps(url), options=jsonlib.dumps(options))
        logger.debug('Registered network callbacks and executing fetch via Runtime.evaluate')

        return await self.tab._execute_command(
            RuntimeCommands.evaluate(
                expression=f'{script}\n//# sourceURL={source_url}',
                return_by_value=True,
                await_promise=True,
            )
        )

    @staticmethod
    def _build_response(result_value: dict[str, Any], capture: _RequestCapture) -> Response:
        """Build the response using only the network exchange that issued this fetch."""
        return Response(
            status_code=result_value['status'],
            content=bytes(result_value.get('content', b'')),
            text=result_value['text'],
            json=result_value['json'],
            response_headers=capture.response_headers(result_value.get('headers', {})),
            request_headers=capture.request_headers(),
            cookies=capture.cookies(),
            url=result_value['url'],
        )

    @staticmethod
    def _convert_header_entries_to_dict(headers: list[HeaderEntry]) -> dict[str, str]:
        """Convert HeaderEntry objects to a plain dictionary format.

        Used for preparing headers for the JavaScript fetch API which expects
        a simple object mapping header names to values.

        Args:
            headers: List of HeaderEntry objects with 'name' and 'value' keys.

        Returns:
            Dictionary mapping header names to values.
        """
        logger.debug(f'Converting header entries to dictionary: headers={headers}')
        return {header['name']: header['value'] for header in headers}


class _RequestCapture:
    """Correlate one evaluated fetch with its CDP request, without changing the HTTP request."""

    def __init__(self) -> None:
        self.source_url = f'pydoll://fetch/{uuid4().hex}.js'
        self._request_id: str | None = None
        self._request: Headers = {}
        self._response: Headers | None = None
        self._sent_extra: list[tuple[str, Headers]] = []
        self._received_extra: list[tuple[str, Headers]] = []
        self._redirects_with_extra = 0
        self._has_extra: bool | None = None
        self._extra_ready: asyncio.Future[None] | None = None

    def request_sent(self, event: RequestWillBeSentEvent) -> None:
        params = event.get('params')
        if not params:
            return
        if self._request_id is None:
            # Matching by URL cannot distinguish concurrent fetches to the same endpoint.
            if params.get('type', ResourceType.FETCH) != ResourceType.FETCH:
                return
            initiator = params.get('initiator')
            stack = initiator.get('stack') if initiator else None
            frames = stack.get('callFrames') if stack else None
            if not frames or frames[0].get('url') != self.source_url:
                return
            self._request_id = params['requestId']
        if params['requestId'] == self._request_id:
            # Chrome reuses the ID across redirects. Only the last hop belongs to Response.
            self._request = params['request']['headers']
            if params.get('redirectHasExtraInfo'):
                self._redirects_with_extra += 1

    def response_received(self, event: ResponseReceivedEvent) -> None:
        params = event.get('params')
        if params and params['requestId'] == self._request_id:
            self._response = params['response']['headers']
            self._has_extra = params.get('hasExtraInfo')

    def request_extra(self, event: RequestWillBeSentExtraInfoEvent) -> None:
        params = event.get('params')
        if params and (self._request_id is None or self._request_id == params['requestId']):
            self._sent_extra.append((params['requestId'], params['headers']))
            self._check_extra_info()

    def response_extra(self, event: ResponseReceivedExtraInfoEvent) -> None:
        params = event.get('params')
        if params and (self._request_id is None or self._request_id == params['requestId']):
            self._received_extra.append((params['requestId'], params['headers']))
            self._check_extra_info()

    def _final_extra(self, events: list[tuple[str, Headers]]) -> Headers | None:
        # ExtraInfo can precede the matching requestWillBeSent event.
        if self._request_id is None or self._has_extra is False:
            return None
        matches = [headers for key, headers in events if key == self._request_id]
        if len(matches) <= self._redirects_with_extra:
            return None
        return matches[self._redirects_with_extra]

    def _check_extra_info(self) -> None:
        if (
            self._extra_ready is not None
            and not self._extra_ready.done()
            and self._final_extra(self._sent_extra) is not None
            and self._final_extra(self._received_extra) is not None
        ):
            self._extra_ready.set_result(None)

    async def wait_for_extra_info(self) -> None:
        """The fetch promise can resolve before both advertised ExtraInfo events arrive."""
        if not self._has_extra:
            return
        self._extra_ready = asyncio.get_running_loop().create_future()
        self._check_extra_info()
        if not self._extra_ready.done():
            await asyncio.wait({self._extra_ready}, timeout=_EXTRA_INFO_TIMEOUT)

    @staticmethod
    def _headers(primary: Headers, extra: Headers) -> list[HeaderEntry]:
        # Prefer the values actually sent on the wire, including browser-added fields.
        merged = {
            name.lower(): HeaderEntry(name=name, value=value)
            for fields in (primary, extra)
            for name, value in fields.items()
        }
        return list(merged.values())

    def request_headers(self) -> list[HeaderEntry]:
        return self._headers(self._request, self._final_extra(self._sent_extra) or {})

    def response_headers(self, fallback: Headers) -> list[HeaderEntry]:
        return self._headers(
            fallback if self._response is None else self._response,
            self._final_extra(self._received_extra) or {},
        )

    def cookies(self) -> list[CookieParam]:
        cookies: list[CookieParam] = []
        for field, value in (self._final_extra(self._received_extra) or {}).items():
            if field.lower() != 'set-cookie':
                continue
            for line in value.splitlines():
                name, sep, content = line.partition(';')[0].partition('=')
                if sep and name.strip():
                    cookie = CookieParam(name=name.strip(), value=content.strip())
                    if cookie not in cookies:
                        cookies.append(cookie)
        return cookies
