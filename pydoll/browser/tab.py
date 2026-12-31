from __future__ import annotations

import asyncio
import base64 as _b64
import contextlib
import io
import json
import logging
import zipfile
from contextlib import asynccontextmanager
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Awaitable,
    Callable,
    Literal,
    TypeVar,
    cast,
)

import aiofiles

from pydoll import exceptions
from pydoll.browser.fingerprint_applier import FingerprintApplier
from pydoll.browser.requests import Request
from pydoll.browser.requests import Response as HTTPResponse
from pydoll.commands import (
    DomCommands,
    FetchCommands,
    NetworkCommands,
    PageCommands,
    RuntimeCommands,
    StorageCommands,
    TargetCommands,
)
from pydoll.connection import ConnectionHandler
from pydoll.connection.managers.events_manager import BackgroundCallback
from pydoll.constants import PageLoadState
from pydoll.elements.mixins import FindElementsMixin
from pydoll.elements.shadow_root import ShadowRoot
from pydoll.elements.web_element import WebElement
from pydoll.exceptions import (
    CommandExecutionTimeout,
    CommandFailed,
    DownloadCanceled,
    DownloadTimeout,
    InvalidFileExtension,
    InvalidResponse,
    InvalidScriptWithElement,
    InvalidTabInitialization,
    MissingScreenshotPath,
    NavigationError,
    NetworkEventsNotEnabled,
    NoDialogPresent,
    PageLoadTimeout,
    ScriptEvaluationError,
    TargetCrashed,
    TopLevelTargetRequired,
    WaitElementTimeout,
    WaitTimeout,
    WebSocketConnectionClosed,
)
from pydoll.extractor.engine import ExtractionEngine
from pydoll.interactions import KeyboardAPI, MouseAPI, ScrollAPI
from pydoll.interactions.iframe import IFrameContext
from pydoll.protocol.base import CDPCallback
from pydoll.protocol.browser.types import DownloadBehavior, DownloadProgressState
from pydoll.protocol.dom.types import Node, ShadowRootType
from pydoll.protocol.inspector.events import InspectorEvent
from pydoll.protocol.network.events import NetworkEvent
from pydoll.protocol.network.types import ResourceType
from pydoll.protocol.page.events import PageEvent
from pydoll.protocol.page.types import FrameResourceTree, ScreenshotFormat
from pydoll.protocol.runtime.methods import (
    EvaluateResponse,
    SerializationOptions,
)
from pydoll.protocol.runtime.types import ExceptionDetails, RemoteObject
from pydoll.protocol.target.types import TargetInfo
from pydoll.utils import (
    PollInterval,
    UrlPattern,
    decode_base64_to_bytes,
    has_return_outside_function,
    url_matcher,
)
from pydoll.utils.bundle import (
    build_asset_filename,
    collect_frame_resources,
    filter_fetchable_resources,
    inline_all_assets,
    rewrite_html_urls,
)

if TYPE_CHECKING:
    from pydoll.browser.chromium.base import Browser
    from pydoll.extractor.model import ExtractionModel
    from pydoll.protocol.base import EmptyResponse
    from pydoll.protocol.base import Response as CDPResponse
    from pydoll.protocol.dom.methods import (
        DescribeNodeResponse,
        GetDocumentResponse,
        QuerySelectorAllResponse,
        ResolveNodeResponse,
    )
    from pydoll.protocol.fetch.types import AuthChallengeResponseType, HeaderEntry, RequestStage
    from pydoll.protocol.fingerprint.types import FingerprintConfig
    from pydoll.protocol.network.events import RequestWillBeSentEvent
    from pydoll.protocol.network.methods import GetCookiesResponse as NetworkGetCookiesResponse
    from pydoll.protocol.network.methods import GetResponseBodyResponse
    from pydoll.protocol.network.types import (
        Cookie,
        CookieParam,
        ErrorReason,
        RequestMethod,
    )
    from pydoll.protocol.page.events import (
        DownloadProgressEvent,
        DownloadWillBeginEvent,
        FileChooserOpenedEvent,
    )
    from pydoll.protocol.page.methods import (
        CaptureScreenshotResponse,
        GetNavigationHistoryResponse,
        GetResourceContentResponse,
        GetResourceTreeResponse,
        NavigateResponse,
        PrintToPDFResponse,
    )
    from pydoll.protocol.runtime.methods import EvaluateResponse
    from pydoll.protocol.target.methods import (
        AttachToTargetResponse,
        GetTargetsResponse,
    )

logger = logging.getLogger(__name__)


T = TypeVar('T', bound='ExtractionModel')

_CLOUDFLARE_RETRYABLE_ERRORS = (exceptions.ElementException, exceptions.WaitElementTimeout)
_CLOUDFLARE_CHALLENGE_DOMAIN = 'challenges.cloudflare.com'
_CLOUDFLARE_IFRAME_SELECTOR = f'iframe[src*="{_CLOUDFLARE_CHALLENGE_DOMAIN}"]'
_CLOUDFLARE_CHECKBOX_SELECTOR = 'input[type="checkbox"]'


class Tab(FindElementsMixin):
    """
    Controls a browser tab via Chrome DevTools Protocol.

    Primary interface for web page automation including navigation, DOM manipulation,
    JavaScript execution, event handling, network monitoring, and specialized tasks
    like Cloudflare Turnstile handling.
    """

    _RECOVERY_LOAD_TIMEOUT = 5

    def __init__(
        self,
        browser: Browser,
        connection_port: int | None = None,
        target_id: str | None = None,
        browser_context_id: str | None = None,
        ws_address: str | None = None,
        connection_handler: ConnectionHandler | None = None,
    ):
        """
        Initialize tab controller for existing browser tab.

        Args:
            browser: Browser instance that created this tab.
            connection_port: CDP WebSocket port.
            target_id: CDP target identifier for this tab.
            browser_context_id: Optional browser context ID.
            ws_address: Optional WebSocket address for this tab.
            connection_handler: Pre-built connection handler; created from
                connection details when omitted (mainly for testing).
        """
        if not any([connection_port, target_id, ws_address]):
            raise InvalidTabInitialization()

        self._browser = browser
        self._connection_port = connection_port
        self._target_id = target_id
        self._ws_address = ws_address
        self._browser_context_id = browser_context_id
        self._connection_handler = connection_handler or self._get_connection_handler()
        self._page_load_state: PageLoadState | None = None
        self._event_domain_lock = asyncio.Lock()
        self._event_domain_users: dict[str, int] = {}
        self._reset_event_flags()
        self._fingerprint_applier: FingerprintApplier | None = None
        self._request: Request | None = None
        self._scroll: ScrollAPI | None = None
        self._keyboard: KeyboardAPI | None = None
        self._mouse: MouseAPI = MouseAPI(self._connection_handler)
        self._extraction_engine: ExtractionEngine | None = None
        logger.debug(
            'Tab initialized: target_id=%s, ws_address_set=%s, context_id=%s, port=%s',
            self._target_id,
            bool(self._ws_address),
            self._browser_context_id,
            self._connection_port,
        )

    def _reset_event_flags(self) -> None:
        self._page_events_enabled = False
        self._network_events_enabled = False
        self._fetch_events_enabled = False
        self._dom_events_enabled = False
        self._runtime_events_enabled = False
        self._intercept_file_chooser_dialog_enabled = False

    @property
    def target_id(self) -> str | None:
        """CDP target id of this tab, when known."""
        return self._target_id

    @property
    def browser(self) -> Browser:
        """The browser that owns this tab, even after the page closes."""
        return self._browser

    @property
    def browser_context_id(self) -> str | None:
        """Browser context this tab belongs to (None for the default context)."""
        return self._browser_context_id

    @property
    def page_load_state(self) -> PageLoadState:
        """Load state for go_to(), refresh() and expect_navigation().

        Each tab follows the browser's current page_load_state until assigned
        its own state. Assign None to resume following the browser.
        """
        if self._page_load_state is None:
            return self._browser.options.page_load_state
        return self._page_load_state

    @page_load_state.setter
    def page_load_state(self, state: PageLoadState | None) -> None:
        self._page_load_state = state

    @property
    def page_load_event(self) -> PageEvent:
        """CDP event that completes navigation waits on this tab.

        Raises:
            ValueError: The configured state has no corresponding load event.
        """
        state = self.page_load_state
        try:
            return self._PAGE_LOAD_EVENT_MAP[state]
        except KeyError as exc:
            raise ValueError(f'Unsupported page load state: {state}') from exc

    @property
    def page_events_enabled(self) -> bool:
        """Whether CDP Page domain events are enabled."""
        return self._page_events_enabled

    @property
    def network_events_enabled(self) -> bool:
        """Whether CDP Network domain events are enabled."""
        return self._network_events_enabled

    @property
    def fetch_events_enabled(self) -> bool:
        """Whether CDP Fetch domain events (request interception) are enabled."""
        return self._fetch_events_enabled

    @property
    def dom_events_enabled(self) -> bool:
        """Whether CDP DOM domain events are enabled."""
        return self._dom_events_enabled

    @property
    def runtime_events_enabled(self) -> bool:
        """Whether CDP Runtime domain events are enabled."""
        return self._runtime_events_enabled

    @property
    def request(self) -> Request:
        """
        Get the request object for making HTTP requests using the browser's fetch API.

        Returns:
            Request: An instance of the Request class for making HTTP requests.
        """
        if self._request is None:
            self._request = Request(self)
        return self._request

    @property
    def scroll(self) -> ScrollAPI:
        """
        Get the scroll API for controlling page scroll behavior.

        Returns:
            ScrollAPI: An instance of the ScrollAPI class for scroll operations.
        """
        if self._scroll is None:
            self._scroll = ScrollAPI(self)
        return self._scroll

    @property
    def keyboard(self) -> KeyboardAPI:
        """
        Get the keyboard API for controlling keyboard input at page level.

        Returns:
            KeyboardAPI: An instance of the KeyboardAPI class for keyboard operations.
        """
        if self._keyboard is None:
            self._keyboard = KeyboardAPI(self)
        return self._keyboard

    @property
    def mouse(self) -> MouseAPI:
        """
        Get the mouse API for controlling mouse input.

        Returns:
            MouseAPI: An instance of the MouseAPI class for mouse operations.
        """
        return self._mouse

    @property
    def _extractor(self) -> ExtractionEngine:
        """Lazy-initialized extraction engine."""
        if self._extraction_engine is None:
            self._extraction_engine = ExtractionEngine(self)
        return self._extraction_engine

    async def extract(
        self,
        model: type[T],
        *,
        scope: str | None = None,
        timeout: int = 0,
    ) -> T:
        """Extract structured data from the page into a typed model.

        Args:
            model: ExtractionModel subclass defining the extraction schema.
            scope: Optional CSS/XPath selector to limit extraction region.
            timeout: Seconds to wait for elements (0 = no wait).

        Returns:
            Populated model instance with extracted data.

        Raises:
            FieldExtractionFailed: If a required field cannot be extracted.
            InvalidExtractionModel: If model definition is invalid.
        """
        return await self._extractor.extract(model, scope=scope, timeout=timeout)

    async def extract_all(
        self,
        model: type[T],
        *,
        scope: str,
        timeout: int = 0,
        limit: int | None = None,
    ) -> list[T]:
        """Extract multiple items from repeated containers on the page.

        Each element matching the scope selector generates one model instance.
        Fields are resolved relative to each scope container.

        Args:
            model: ExtractionModel subclass defining the extraction schema.
            scope: CSS/XPath selector for the repeated container (required).
            timeout: Seconds to wait for elements (0 = no wait).
            limit: Maximum number of items to extract (None = all).

        Returns:
            List of populated model instances.
        """
        return await self._extractor.extract_all(model, scope=scope, timeout=timeout, limit=limit)

    @property
    def intercept_file_chooser_dialog_enabled(self) -> bool:
        """Whether file chooser dialog interception is active."""
        return self._intercept_file_chooser_dialog_enabled

    async def current_url(self) -> str:
        """Get current page URL (reflects redirects and client-side navigation)."""
        return await self._evaluate_string('window.location.href')

    async def page_source(self) -> str:
        """Get complete HTML source of current page (live DOM state)."""
        return await self._evaluate_string('document.documentElement.outerHTML')

    async def _evaluate_string(self, expression: str) -> str:
        response: EvaluateResponse = await self._execute_command(
            RuntimeCommands.evaluate(expression)
        )
        value = response['result']['result'].get('value')
        if not isinstance(value, str):
            raise InvalidResponse(f'Expected a string from {expression}')
        return value

    async def title(self) -> str:
        """Get current page title."""
        response: EvaluateResponse = await self._execute_command(
            RuntimeCommands.evaluate('document.title')
        )
        return response['result']['result'].get('value', '')

    async def enable_page_events(self) -> CDPResponse[EmptyResponse]:
        """Enable CDP Page domain events (load, navigation, dialogs, etc.)."""
        logger.debug('Enabling Page events')
        response: CDPResponse[EmptyResponse] = await self._execute_command(PageCommands.enable())
        self._page_events_enabled = True
        logger.debug('Page events enabled')
        return response

    async def enable_network_events(self) -> CDPResponse[EmptyResponse]:
        """Enable CDP Network domain events (requests, responses, etc.)."""
        logger.debug('Enabling Network events')
        response: CDPResponse[EmptyResponse] = await self._execute_command(NetworkCommands.enable())
        self._network_events_enabled = True
        logger.debug('Network events enabled')
        return response

    async def enable_fetch_events(
        self,
        handle_auth: bool = False,
        resource_type: ResourceType | None = None,
        request_stage: RequestStage | None = None,
    ) -> CDPResponse[EmptyResponse]:
        """
        Enable CDP Fetch domain for request interception.

        Args:
            handle_auth: Intercept authentication challenges.
            resource_type: Filter by resource type (all if None).
            request_stage: When to intercept (Request/Response).

        Note:
            Intercepted requests must be explicitly continued or timeout.
        """
        logger.debug(
            'Enabling Fetch events: handle_auth=%s, resource_type=%s, stage=%s',
            handle_auth,
            resource_type,
            request_stage,
        )
        response: CDPResponse[EmptyResponse] = await self._execute_command(
            FetchCommands.enable(
                handle_auth_requests=handle_auth,
                resource_type=resource_type,
                request_stage=request_stage,
            )
        )
        self._fetch_events_enabled = True
        logger.debug('Fetch events enabled')
        return response

    async def enable_dom_events(self) -> CDPResponse[EmptyResponse]:
        """Enable CDP DOM domain events (document structure changes)."""
        logger.debug('Enabling DOM events')
        response: CDPResponse[EmptyResponse] = await self._execute_command(DomCommands.enable())
        self._dom_events_enabled = True
        logger.debug('DOM events enabled')
        return response

    async def enable_runtime_events(self) -> CDPResponse[EmptyResponse]:
        """Enable CDP Runtime domain events."""
        logger.debug('Enabling Runtime events')
        response: CDPResponse[EmptyResponse] = await self._execute_command(RuntimeCommands.enable())
        self._runtime_events_enabled = True
        logger.debug('Runtime events enabled')
        return response

    async def enable_intercept_file_chooser_dialog(self) -> CDPResponse[EmptyResponse]:
        """
        Enable file chooser dialog interception for automated uploads.

        Note:
            Use expect_file_chooser context manager for convenience.
        """
        logger.info('Enabling file chooser interception')
        response: CDPResponse[EmptyResponse] = await self._execute_command(
            PageCommands.set_intercept_file_chooser_dialog(True)
        )
        self._intercept_file_chooser_dialog_enabled = True
        logger.debug('File chooser interception enabled')
        return response

    async def disable_fetch_events(self) -> CDPResponse[EmptyResponse] | None:
        """Release paused requests. Return None if the session is gone."""
        logger.debug('Disabling Fetch events')
        response = await self._connection_handler._disable_events(FetchCommands.disable())
        self._fetch_events_enabled = False
        logger.debug('Fetch events disabled')
        return response

    async def disable_page_events(self) -> CDPResponse[EmptyResponse] | None:
        """Disable Page events. Return None if the session is gone."""
        logger.debug('Disabling Page events')
        response = await self._connection_handler._disable_events(PageCommands.disable())
        self._page_events_enabled = False
        logger.debug('Page events disabled')
        return response

    async def disable_network_events(self) -> CDPResponse[EmptyResponse] | None:
        """Disable Network events. Return None if the session is gone."""
        logger.debug('Disabling Network events')
        response = await self._connection_handler._disable_events(NetworkCommands.disable())
        self._network_events_enabled = False
        logger.debug('Network events disabled')
        return response

    async def disable_dom_events(self) -> CDPResponse[EmptyResponse] | None:
        """Disable DOM events. Return None if the session is gone."""
        logger.debug('Disabling DOM events')
        response = await self._connection_handler._disable_events(DomCommands.disable())
        self._dom_events_enabled = False
        logger.debug('DOM events disabled')
        return response

    async def disable_runtime_events(self) -> CDPResponse[EmptyResponse] | None:
        """Disable Runtime events. Return None if the session is gone."""
        logger.debug('Disabling Runtime events')
        response = await self._connection_handler._disable_events(RuntimeCommands.disable())
        self._runtime_events_enabled = False
        logger.debug('Runtime events disabled')
        return response

    async def disable_intercept_file_chooser_dialog(self) -> CDPResponse[EmptyResponse] | None:
        """Disable file chooser interception. Return None if the session is gone."""
        logger.info('Disabling file chooser interception')
        response = await self._connection_handler._disable_events(
            PageCommands.set_intercept_file_chooser_dialog(False)
        )
        self._intercept_file_chooser_dialog_enabled = False
        logger.debug('File chooser interception disabled')
        return response

    @property
    def is_connected(self) -> bool:
        """Whether this tab currently has an open socket and an active reader.

        This snapshot does no I/O. A new tab may have no connection yet, and
        a live page can outlast its socket. Use browser.get_targets() to check
        whether the target still exists.
        """
        return self._connection_handler._is_connection_healthy()

    async def wait_disconnected(self) -> WebSocketConnectionClosed:
        """Wait for the current tab connection to close and return the reason.

        Returns immediately if there is no active connection. The wait never
        opens a connection or follows a reconnect. Cancelling it leaves the
        connection and other waiters untouched.
        """
        return await self._connection_handler.wait_disconnected()

    async def detach(self) -> None:
        """Release this Tab and its callbacks without closing the browser page.

        Safe to repeat, including after the target disappeared. No command
        is sent to the target. Further commands on this handle raise
        WebSocketConnectionClosed. If the page is still open, obtain a new
        handle with browser.get_opened_tabs().
        """
        tabs = self._browser._tabs_opened
        if self._target_id and tabs.get(self._target_id) is self:
            del tabs[self._target_id]
        try:
            await self._browser._finish_cleanup(self._connection_handler._begin_detach())
        finally:
            self._reset_event_flags()

    async def close(self) -> CDPResponse[EmptyResponse]:
        """
        Close this browser tab.

        Note:
            Tab instance becomes invalid after calling this method. It is
            removed from the browser and its connection is closed, which drops
            its callbacks, even when closing fails because the tab was already
            closed elsewhere. Another Tab object the browser keeps for the same
            target is dropped and closed with it.
        """
        logger.info('Closing tab: target_id=%s', self._target_id)
        self._connection_handler._check_attached()
        registered = self._browser._tabs_opened.get(self._target_id) if self._target_id else None
        try:
            result: CDPResponse[EmptyResponse] = await self._execute_command(PageCommands.close())
        finally:
            if self._target_id and self._browser._tabs_opened.get(self._target_id) is registered:
                await self._browser._forget_tab(self._target_id)
            if registered is not self:
                await self._connection_handler.close()
        logger.debug('Tab closed and removed from browser registry')
        return result

    async def find_shadow_roots(self, deep: bool = False, timeout: float = 0) -> list[ShadowRoot]:
        """
        Find all shadow roots in the page.

        Traverses the entire DOM tree (including iframes and nested shadow DOMs)
        to collect all shadow roots found. This is especially useful when the
        shadow host element selector is unknown or dynamic (e.g., Cloudflare
        challenge pages).

        Args:
            deep: If True, also traverses cross-origin iframes (OOPIFs) to
                discover shadow roots inside them. The returned ShadowRoot
                objects will automatically route CDP commands through the
                correct OOPIF session.
            timeout: Maximum seconds to wait for shadow roots to appear.
                When > 0, repeatedly polls the DOM (starting every 20 ms and backing
                off to 250 ms) until at least one shadow root is found or the timeout
                expires. Useful when shadow hosts are injected asynchronously (e.g.,
                Cloudflare Turnstile loading inside an OOPIF).

        Returns:
            List of ShadowRoot instances found in the page.

        Raises:
            WaitElementTimeout: If timeout > 0 and no shadow roots are found
                within the specified duration.
        """
        logger.debug('Finding all shadow roots in page (timeout=%s)', timeout)

        if not timeout:
            return await self._collect_all_shadow_roots(deep)

        start_time = asyncio.get_running_loop().time()
        interval = PollInterval()
        while True:
            shadow_roots = await self._collect_all_shadow_roots(deep)
            if shadow_roots:
                return shadow_roots

            if asyncio.get_running_loop().time() - start_time > timeout:
                raise WaitElementTimeout(
                    f'Timed out after {timeout}s waiting for shadow roots in page'
                )

            await interval.wait()

    async def _collect_all_shadow_roots(
        self, deep: bool, *, raise_connection_errors: bool = False
    ) -> list[ShadowRoot]:
        """Collect shadow roots from the main document and optionally OOPIFs."""
        response: GetDocumentResponse = await self._execute_command(
            DomCommands.get_document(depth=-1, pierce=True)
        )
        root_node = response.get('result', {}).get('root', {})

        shadow_roots = await self._resolve_shadow_roots(
            root_node, raise_connection_errors=raise_connection_errors
        )
        if deep:
            oopif_roots = await self._collect_oopif_shadow_roots()
            shadow_roots.extend(oopif_roots)

        logger.debug('Found %s shadow roots', len(shadow_roots))
        return shadow_roots

    async def _resolve_shadow_roots(
        self, root_node: Node, *, raise_connection_errors: bool
    ) -> list[ShadowRoot]:
        """Resolve the shadow roots of a document or a selected subtree."""
        shadow_root_entries: list[tuple[Node, int | None]] = []
        self._collect_shadow_roots_from_tree(root_node, shadow_root_entries)

        # General discovery is best effort. A targeted wait must distinguish a
        # lost connection from a document with no matching root.
        ignored: tuple[type[Exception], ...] = (CommandFailed, KeyError)
        if not raise_connection_errors:
            ignored += (CommandExecutionTimeout, WebSocketConnectionClosed)

        shadow_roots: list[ShadowRoot] = []
        for shadow_data, host_backend_id in shadow_root_entries:
            backend_node_id = shadow_data.get('backendNodeId')
            if not backend_node_id:
                continue

            try:
                resolve_response: ResolveNodeResponse = await self._execute_command(
                    DomCommands.resolve_node(backend_node_id=backend_node_id)
                )
                shadow_object_id = resolve_response['result']['object'].get('objectId')
                if shadow_object_id is None:
                    continue
            except ignored:
                logger.debug('Failed to resolve shadow root: backend_node_id=%s', backend_node_id)
                continue

            try:
                host_element = await self._resolve_shadow_host(host_backend_id)
            except ignored:
                logger.debug('Failed to resolve shadow host: backend_node_id=%s', host_backend_id)
                host_element = None
            mode = ShadowRootType(shadow_data.get('shadowRootType', 'open'))
            shadow_roots.append(
                ShadowRoot(
                    object_id=shadow_object_id,
                    connection_handler=self._connection_handler,
                    mode=mode,
                    host_element=host_element,
                )
            )

        return shadow_roots

    async def _resolve_shadow_host(self, host_backend_id: int | None) -> WebElement | None:
        """Resolve the host element for a shadow root (best-effort)."""
        if not host_backend_id:
            return None

        host_response: ResolveNodeResponse = await self._execute_command(
            DomCommands.resolve_node(backend_node_id=host_backend_id)
        )
        host_object_id = host_response['result']['object'].get('objectId')
        if host_object_id is None:
            return None
        host_attrs = await self._get_object_attributes(object_id=host_object_id)
        return WebElement(
            host_object_id, self._connection_handler, attributes_list=host_attrs, mouse=self._mouse
        )

    async def _collect_oopif_shadow_roots(self) -> list[ShadowRoot]:
        """Discover shadow roots inside cross-origin iframes (OOPIFs)."""
        browser_handler = ConnectionHandler(
            connection_port=self._connection_port,
            ws_address=self._ws_address,
            max_message_size=self._browser.options.max_message_size,
        )
        try:
            targets_response: GetTargetsResponse = await browser_handler.execute_command(
                TargetCommands.get_targets()
            )

            target_infos = targets_response.get('result', {}).get('targetInfos', [])
            iframe_targets = [t for t in target_infos if t.get('type') == 'iframe']

            if not iframe_targets:
                logger.debug('No OOPIF targets found')
                return []

            shadow_roots: list[ShadowRoot] = []
            for target in iframe_targets:
                roots = await self._collect_shadow_roots_from_oopif_target(target, browser_handler)
                shadow_roots.extend(roots)

            logger.debug('Found %s shadow roots in OOPIFs', len(shadow_roots))
            return shadow_roots
        finally:
            await browser_handler.close()

    async def _collect_shadow_roots_from_oopif_target(
        self,
        target: TargetInfo,
        browser_handler: ConnectionHandler,
    ) -> list[ShadowRoot]:
        """Collect shadow roots from a single OOPIF target."""
        target_id = target.get('targetId', '')
        try:
            attach_response: AttachToTargetResponse = await browser_handler.execute_command(
                TargetCommands.attach_to_target(target_id=target_id, flatten=True)
            )
            session_id = attach_response.get('result', {}).get('sessionId')
            if not session_id:
                return []
        except (CommandExecutionTimeout, CommandFailed, WebSocketConnectionClosed):
            logger.debug('Failed to attach to OOPIF target: %s', target_id)
            return []

        try:
            get_doc_command = DomCommands.get_document(depth=-1, pierce=True)
            get_doc_command['sessionId'] = session_id
            doc_response: GetDocumentResponse = await browser_handler.execute_command(
                get_doc_command
            )
            root_node = doc_response.get('result', {}).get('root', {})
        except (CommandExecutionTimeout, CommandFailed, WebSocketConnectionClosed):
            logger.debug('Failed to get document from OOPIF target: %s', target_id)
            return []

        entries: list[tuple[Node, int | None]] = []
        self._collect_shadow_roots_from_tree(root_node, entries)

        iframe_context = IFrameContext(
            frame_id=target_id,
            session_handler=browser_handler,
            session_id=session_id,
        )

        results: list[ShadowRoot] = []
        for shadow_data, host_backend_id in entries:
            sr = await self._resolve_oopif_shadow_entry(
                shadow_data, host_backend_id, browser_handler, session_id, iframe_context
            )
            if sr:
                results.append(sr)
        return results

    async def _resolve_oopif_shadow_entry(
        self,
        shadow_data: Node,
        host_backend_id: int | None,
        browser_handler: ConnectionHandler,
        session_id: str,
        iframe_context: IFrameContext,
    ) -> ShadowRoot | None:
        """Resolve a single shadow root entry from an OOPIF."""
        backend_node_id = shadow_data.get('backendNodeId')
        if not backend_node_id:
            return None

        try:
            resolve_command = DomCommands.resolve_node(backend_node_id=backend_node_id)
            resolve_command['sessionId'] = session_id
            resolve_response: ResolveNodeResponse = await browser_handler.execute_command(
                resolve_command
            )
            shadow_object_id = resolve_response['result']['object'].get('objectId')
            if shadow_object_id is None:
                return None
        except (CommandExecutionTimeout, CommandFailed, WebSocketConnectionClosed, KeyError):
            logger.debug('Failed to resolve OOPIF shadow root: backend_node_id=%s', backend_node_id)
            return None

        host_element = await self._resolve_oopif_shadow_host(
            host_backend_id, browser_handler, session_id
        )

        if host_element:
            host_element._iframe_context = iframe_context

        mode = ShadowRootType(shadow_data.get('shadowRootType', 'open'))
        sr = ShadowRoot(
            object_id=shadow_object_id,
            connection_handler=self._connection_handler,
            mode=mode,
            host_element=host_element,
        )

        if not host_element:
            sr._iframe_context = iframe_context

        return sr

    async def _resolve_oopif_shadow_host(
        self,
        host_backend_id: int | None,
        browser_handler: ConnectionHandler,
        session_id: str,
    ) -> WebElement | None:
        """Resolve the host element for a shadow root inside an OOPIF (best-effort)."""
        if not host_backend_id:
            return None

        try:
            resolve_command = DomCommands.resolve_node(backend_node_id=host_backend_id)
            resolve_command['sessionId'] = session_id
            host_response: ResolveNodeResponse = await browser_handler.execute_command(
                resolve_command
            )
            host_object_id = host_response['result']['object'].get('objectId')
            if host_object_id is None:
                return None

            describe_command = DomCommands.describe_node(object_id=host_object_id)
            describe_command['sessionId'] = session_id
            describe_response: DescribeNodeResponse = await browser_handler.execute_command(
                describe_command
            )
            node_info = describe_response.get('result', {}).get('node', {})
            attributes = node_info.get('attributes', [])
            tag_name = node_info.get('nodeName', '').lower()
            attributes.extend(['tag_name', tag_name])

            return WebElement(
                host_object_id,
                self._connection_handler,
                attributes_list=attributes,
                mouse=self._mouse,
            )
        except (CommandExecutionTimeout, CommandFailed, WebSocketConnectionClosed, KeyError):
            logger.debug('Failed to resolve OOPIF shadow host: backend_node_id=%s', host_backend_id)
            return None

    @staticmethod
    def _collect_shadow_roots_from_tree(node: Node, results: list[tuple[Node, int | None]]) -> None:
        """Recursively walk a DOM tree collecting shadow root entries."""
        host_backend_id = node.get('backendNodeId')
        for shadow_root in node.get('shadowRoots', []):
            results.append((shadow_root, host_backend_id))
            Tab._collect_shadow_roots_from_tree(shadow_root, results)

        for child in node.get('children', []):
            Tab._collect_shadow_roots_from_tree(child, results)

        content_doc = node.get('contentDocument')
        if content_doc:
            Tab._collect_shadow_roots_from_tree(content_doc, results)

    async def bring_to_front(self):
        """Brings the page to front."""
        logger.info('Bringing page to front')
        return await self._execute_command(PageCommands.bring_to_front())

    async def get_cookies(self) -> list[Cookie]:
        """Get all cookies of this tab's browser context.

        A tab that lives in a browser context created with
        ``browser.create_browser_context()`` reads them through the browser
        connection, because Chrome only accepts ``browserContextId`` on the
        browser target, not on a page session.
        """
        logger.debug('Fetching cookies for current page')
        if self._browser_context_id:
            return await self._browser.get_cookies(self._browser_context_id)

        response_network: NetworkGetCookiesResponse = await self._execute_command(
            NetworkCommands.get_cookies()
        )
        cookies = response_network['result']['cookies']
        logger.debug('Fetched %s cookies', len(cookies))
        return cookies

    async def get_network_response_body(self, request_id: str) -> str:
        """
        Get the response body for a given request ID.

        Args:
            request_id: Request ID to get the response body for.

        Returns:
            The response body for the given request ID.

        Raises:
            NetworkEventsNotEnabled: If network events are not enabled.
        """
        if not self.network_events_enabled:
            raise NetworkEventsNotEnabled('Network events must be enabled to get response body')

        response: GetResponseBodyResponse = await self._execute_command(
            NetworkCommands.get_response_body(request_id)
        )
        logger.debug('Retrieved network response body for request_id=%s', request_id)
        return response['result']['body']

    async def get_network_logs(self, filter: str | None = None) -> list[RequestWillBeSentEvent]:
        """
        Get network logs.

        Args:
            filter: Filter to apply to the network logs.

        Returns:
            The network logs.

        Raises:
            NetworkEventsNotEnabled: If network events are not enabled.
        """
        if not self.network_events_enabled:
            raise NetworkEventsNotEnabled('Network events must be enabled to get network logs')

        logs = self._connection_handler.network_logs
        if filter:
            logs = [
                log
                for log in logs
                if 'params' in log and filter in log['params'].get('request', {}).get('url', '')
            ]
        logger.debug('Returning %s network logs (filtered=%s)', len(logs), bool(filter))
        return logs

    async def set_cookies(self, cookies: list[CookieParam]):
        """
        Set multiple cookies for current page.

        Args:
            cookies: Cookie parameters (name/value required, others optional).

        Note:
            Defaults to current page's domain if not specified.
        """
        logger.info('Setting %s cookies on current page', len(cookies))
        if self._browser_context_id:
            return await self._browser.set_cookies(cookies, self._browser_context_id)
        return await self._execute_command(StorageCommands.set_cookies(cookies))

    async def delete_all_cookies(self):
        """Delete all cookies from current browser context."""
        logger.info('Clearing all cookies from current browser context')
        if self._browser_context_id:
            return await self._browser.delete_all_cookies(self._browser_context_id)
        return await self._execute_command(StorageCommands.clear_cookies())

    async def apply_fingerprint(
        self, fingerprint: FingerprintConfig, *, cross_origin_iframes: bool = True
    ) -> None:
        """Apply a browser fingerprint profile to this tab.

        Delegates to a per-tab :class:`FingerprintApplier` (created once and
        reused), which overrides browser identity signals via CDP commands and
        JavaScript injection and replays them on Web Worker targets and cross-site
        iframes. Call before navigating to any page for full effect, since JS
        overrides register via ``Page.addScriptToEvaluateOnNewDocument``.

        Args:
            fingerprint: Fingerprint configuration. Only specified fields
                are overridden; unspecified fields keep real browser values.
            cross_origin_iframes: When true (default), the identity is also
                replayed into every cross-site iframe (OOPIF), so a fingerprinting
                script embedded in a cross-origin challenge or captcha frame reads
                the same identity as the page. Set false to cover only the top
                page, same-origin frames, and workers.
        """
        if self._fingerprint_applier is None:
            self._fingerprint_applier = FingerprintApplier(self)
        await self._fingerprint_applier.apply(
            fingerprint, cross_origin_iframes=cross_origin_iframes
        )

    async def go_to(self, url: str, timeout: int = 300, *, raise_for_status: bool = False) -> None:
        """
        Navigate to URL and wait for loading to complete.

        Args:
            url: Target URL to navigate to.
            timeout: Maximum seconds to wait for page load (default 300).
            raise_for_status: Check the main document's HTTP status after redirects.
                Defaults to False. Same-document navigations have no new response.

        On a tab whose renderer crashed, the navigation starts a new renderer
        first, so the tab recovers.

        Raises:
            HTTPError: If the final HTTP response is 4xx or 5xx and the check is enabled.
            NavigationError: If the navigation fails (e.g., DNS error).
            PageLoadTimeout: If page doesn't finish loading within timeout.
        """
        logger.info('Navigating to URL: %s (timeout=%ss)', url, timeout)
        load_event = self.page_load_event
        if self._connection_handler.target_crashed:
            await self._recover_crashed_renderer(load_event, timeout)
        capture = self._document_responses() if raise_for_status else contextlib.nullcontext()
        async with capture as documents, self._wait_page_load(load_event, timeout) as loaded:
            response: NavigateResponse = await self._execute_command(PageCommands.navigate(url))
            result = response['result']
            if error_text := result.get('errorText'):
                raise NavigationError(url, error_text)
            loader_id = result.get('loaderId')
            if raise_for_status and not loader_id and not result.get('isDownload'):
                # A same-document navigation has no new response or load event.
                loaded.set()

        if documents and loader_id:
            document = documents.get((result['frameId'], loader_id))
            if document is not None:
                status, final_url = document
                HTTPResponse(status, url=final_url).raise_for_status()
        logger.info('Navigation complete: %s', url)

    @asynccontextmanager
    async def _document_responses(
        self,
    ) -> AsyncGenerator[dict[tuple[str, str], tuple[int, str]], None]:
        # A response can precede the Page.navigate reply that identifies its loader.
        documents: dict[tuple[str, str], tuple[int, str]] = {}

        def record(event: dict) -> None:
            if 'sessionId' in event:
                return
            params = event['params']
            if params['type'] != ResourceType.DOCUMENT or 'frameId' not in params:
                return
            response = params['response']
            status, url = response['status'], response['url']
            if status in range(200, 600) and url.startswith(('http://', 'https://')):
                documents[params['frameId'], params['loaderId']] = status, url

        async with self._listen_for_events('network', (NetworkEvent.RESPONSE_RECEIVED, record)):
            yield documents

    async def wait_for_url(self, url: UrlPattern, timeout: float = 30) -> str:
        """
        Wait until the tab's URL matches a pattern and return it.

        Covers full navigations and in-page changes (``pushState``) alike,
        because it reads the live URL instead of listening to one event.

        Args:
            url: A glob (``'*/checkout/*'``), a compiled regular expression,
                or a callable that receives the URL and returns True to match.
            timeout: Maximum seconds to wait.

        Returns:
            The URL that matched.

        Raises:
            WaitTimeout: If no matching URL is seen within ``timeout``.
        """
        matches = url_matcher(url)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = PollInterval()
        while True:
            current = await self.current_url()
            if matches(current):
                return current
            if loop.time() >= deadline:
                raise WaitTimeout(
                    f'Timed out after {timeout}s waiting for the URL to match {url!r}'
                )
            await interval.wait()

    async def wait_for_script(self, script: str, timeout: float = 30) -> Any:
        """
        Wait until a JavaScript expression evaluates to a truthy value and return it.

        Truthiness is JavaScript's, judged on the page side: a DOM node, a
        function, an object (even ``{}`` or ``[]``) and a non-empty string or
        non-zero number are truthy; ``undefined``, ``null``, ``false``, ``0``,
        ``NaN``, ``-0``, ``0n`` and ``''`` are falsy. A promise is awaited and
        its settled value is judged.

        Args:
            script: An expression such as ``'window.app && window.app.ready'``,
                or a script with a ``return``.
            timeout: Maximum seconds to wait.

        Returns:
            The value itself when it is a primitive (string, number, ``True``),
            ``True`` for any object, node or function.

        Raises:
            WaitTimeout: If the script stays falsy for ``timeout`` seconds.
            ScriptEvaluationError: As soon as the script throws or its promise
                rejects, with the JavaScript error text.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = PollInterval()
        while True:
            response = await self.execute_script(script, return_by_value=False, await_promise=True)
            evaluated = response['result']
            details = evaluated.get('exceptionDetails')
            if details is not None:
                await self._release_remote_object(details.get('exception'))
                raise ScriptEvaluationError(_exception_text(details))
            remote = evaluated['result']
            await self._release_remote_object(remote)
            if _remote_object_is_truthy(remote):
                return remote['value'] if 'value' in remote else True
            if loop.time() >= deadline:
                raise WaitTimeout(f'Timed out after {timeout}s waiting for script: {script!r}')
            await interval.wait()

    async def _release_remote_object(self, remote: RemoteObject | None) -> None:
        """Free the handle Chrome kept for an object returned by reference."""
        if remote is None or 'objectId' not in remote:
            return
        with contextlib.suppress(CommandFailed):
            await self._execute_command(RuntimeCommands.release_object(remote['objectId']))

    async def wait_for_absence(
        self,
        id: str | None = None,
        class_name: str | None = None,
        name: str | None = None,
        tag_name: str | None = None,
        text: str | None = None,
        timeout: float = 30,
        **attributes: str,
    ) -> None:
        """
        Wait until no element matches the criteria, the same criteria ``find()`` takes.

        Use it for the thing that has to go away before you continue: a
        loading overlay, a "saving" badge, a modal that closes on its own.

        Args:
            id: Element ID.
            class_name: CSS class.
            name: Name attribute.
            tag_name: HTML tag.
            text: Text to match.
            timeout: Maximum seconds to wait.
            **attributes: Additional HTML attributes, as in ``find()``.

        Raises:
            WaitTimeout: If a matching element is still present after ``timeout``.
        """
        criteria: dict[str, str] = {
            key: value
            for key, value in {
                'id': id,
                'class_name': class_name,
                'name': name,
                'tag_name': tag_name,
                'text': text,
            }.items()
            if value is not None
        }
        criteria.update(attributes)
        finder = cast('Callable[..., Awaitable[WebElement | None]]', self.find)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = PollInterval()
        while True:
            element = await finder(timeout=0, raise_exc=False, **criteria)
            if element is None:
                return
            if loop.time() >= deadline:
                raise WaitTimeout(f'Timed out after {timeout}s waiting for an element to disappear')
            await interval.wait()

    @asynccontextmanager
    async def _event_domain(self, domain: Literal['page', 'network']) -> AsyncGenerator[None, None]:
        """Release a domain enabled here only after its last user exits."""
        async with self._event_domain_lock:
            if domain == 'page':
                enabled = self.page_events_enabled
                enable, disable = self.enable_page_events, self.disable_page_events
            else:
                enabled = self.network_events_enabled
                enable, disable = self.enable_network_events, self.disable_network_events

            if not enabled:
                try:
                    await enable()
                except asyncio.CancelledError:
                    # The browser may already have accepted the enable command.
                    with contextlib.suppress(Exception):
                        await disable()
                    raise
                self._event_domain_users.setdefault(domain, 0)
            managed = domain in self._event_domain_users
            if managed:
                self._event_domain_users[domain] += 1

        try:
            yield
        finally:
            if managed:
                async with self._event_domain_lock:
                    self._event_domain_users[domain] -= 1
                    if not self._event_domain_users[domain]:
                        del self._event_domain_users[domain]
                        with contextlib.suppress(Exception):
                            await disable()

    @asynccontextmanager
    async def _listen_for_events(
        self,
        domain: Literal['page', 'network'],
        *listeners: tuple[str, CDPCallback],
    ) -> AsyncGenerator[None, None]:
        """Unregister only listeners installed here, even after partial setup."""
        async with self._event_domain(domain), contextlib.AsyncExitStack() as stack:
            for event, listener in listeners:
                callback_id = await self.on(event, listener)
                stack.push_async_callback(self.remove_callback, callback_id)
            yield

    async def wait_for_network_idle(self, idle_time: float = 0.5, timeout: float = 30) -> None:
        """
        Wait until the page has had no network requests in flight for ``idle_time`` seconds.

        Requests are counted from the moment this method is called, so call
        it right after the action that starts them (a navigation, a click that
        loads data). A request that never finishes keeps the page busy until
        ``timeout``.

        Args:
            idle_time: Seconds without any request in flight that count as idle.
            timeout: Maximum seconds to wait.

        Raises:
            WaitTimeout: If the network is never idle for ``idle_time`` within ``timeout``.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        in_flight: set[str] = set()
        quiet_since = loop.time()

        def started(event: dict) -> None:
            nonlocal quiet_since
            in_flight.add(event['params']['requestId'])
            quiet_since = loop.time()

        def finished(event: dict) -> None:
            nonlocal quiet_since
            in_flight.discard(event['params']['requestId'])
            if not in_flight:
                quiet_since = loop.time()

        async with self._listen_for_events(
            'network',
            (NetworkEvent.REQUEST_WILL_BE_SENT, started),
            (NetworkEvent.LOADING_FINISHED, finished),
            (NetworkEvent.LOADING_FAILED, finished),
        ):
            while True:
                if not in_flight and loop.time() - quiet_since >= idle_time:
                    return
                if loop.time() >= deadline:
                    raise WaitTimeout(
                        f'Timed out after {timeout}s waiting for the network to be idle '
                        f'({len(in_flight)} requests in flight)'
                    )
                await asyncio.sleep(min(0.05, idle_time))

    @asynccontextmanager
    async def expect_navigation(
        self, url: UrlPattern | None = None, timeout: float = 30
    ) -> AsyncGenerator[None, None]:
        """
        Wait for a navigation started inside the block, and for the new page to load.

        Register before acting, act inside the block, and the block only
        exits once the main frame has navigated (to a URL matching ``url``,
        when given) and reached this tab's ``page_load_state``.

        Args:
            url: Optional glob, regular expression or callable the new URL must match.
            timeout: Maximum seconds to wait after the block.

        Raises:
            WaitTimeout: If the navigation or the load does not happen in time.
        """
        matches = url_matcher(url) if url is not None else None
        loop = asyncio.get_running_loop()
        navigated: asyncio.Future[str] = loop.create_future()
        loaded: asyncio.Future[None] = loop.create_future()
        load_event = self.page_load_event

        def on_frame_navigated(event: dict) -> None:
            if 'sessionId' in event:
                return
            frame = event['params']['frame']
            if frame.get('parentId'):
                return
            url = frame.get('url', '')
            if _matches_url(navigated, matches, url):
                navigated.set_result(url)

        def on_loaded(event: dict) -> None:
            if 'sessionId' not in event and navigated.done() and not loaded.done():
                loaded.set_result(None)

        async with self._listen_for_events(
            'page',
            (PageEvent.FRAME_NAVIGATED, on_frame_navigated),
            (load_event, on_loaded),
        ):
            yield
            deadline = loop.time() + timeout
            message = f'Timed out after {timeout}s waiting for a navigation'
            await _wait_for_event(navigated, timeout, message)
            await _wait_for_event(loaded, max(deadline - loop.time(), 0), message)

    @asynccontextmanager
    async def expect_request(
        self, url: UrlPattern, timeout: float = 30
    ) -> AsyncGenerator[RequestHandle, None]:
        """
        Capture the first request whose URL matches, sent during the block.

        The handle is empty inside the block and filled when the block exits,
        which is when the wait happens.

        Args:
            url: A glob, a compiled regular expression, or a callable on the URL.
            timeout: Maximum seconds to wait after the block for the request.

        Yields:
            RequestHandle: URL, method, headers and body of the request.

        Raises:
            WaitTimeout: If no matching request is sent within ``timeout``.
        """
        matches = url_matcher(url)
        loop = asyncio.get_running_loop()
        seen: asyncio.Future[dict] = loop.create_future()

        def on_request(event: dict) -> None:
            request = event['params']['request']
            if _matches_url(seen, matches, request['url']):
                seen.set_result(event['params'])

        async with self._listen_for_events(
            'network',
            (NetworkEvent.REQUEST_WILL_BE_SENT, on_request),
        ):
            handle = RequestHandle()
            yield handle
            message = f'Timed out after {timeout}s waiting for a request to {url!r}'
            handle._fill(await _wait_for_event(seen, timeout, message))

    @asynccontextmanager
    async def expect_response(
        self, url: UrlPattern, timeout: float = 30
    ) -> AsyncGenerator[ResponseHandle, None]:
        """
        Capture the first response whose URL matches, received during the block.

        The block exits once the response has arrived and its body has been
        read, so ``response.json()`` is ready right after the block: the usual
        way to read the API call a click triggers instead of scraping the DOM.
        A 204, 205 or 304 response has no body by definition (Chrome reports
        its load as aborted), so it completes with an empty body.

        Args:
            url: A glob, a compiled regular expression, or a callable on the URL.
            timeout: Maximum seconds to wait after the block for the response.

        Yields:
            ResponseHandle: status, headers and body of the response.

        Raises:
            WaitTimeout: If no matching response completes within ``timeout``.
        """
        matches = url_matcher(url)
        loop = asyncio.get_running_loop()
        received: asyncio.Future[dict] = loop.create_future()
        finished: asyncio.Future[bool] = loop.create_future()
        captured: list[dict] = []

        def on_response(event: dict) -> None:
            params = event['params']
            if _matches_url(received, matches, params['response']['url']):
                captured.append(params)
                received.set_result(params)

        def on_finished(event: dict) -> None:
            if not captured or finished.done():
                return
            if event['params']['requestId'] != captured[0]['requestId']:
                return
            if event['method'] == NetworkEvent.LOADING_FINISHED:
                finished.set_result(True)
                return
            status = int(captured[0]['response'].get('status', 0))
            error_text = event['params'].get('errorText', '')
            aborted = event['params'].get('canceled', False) or 'ERR_ABORTED' in error_text
            finished.set_result(status in _BODILESS_STATUSES and aborted)

        async with self._listen_for_events(
            'network',
            (NetworkEvent.RESPONSE_RECEIVED, on_response),
            (NetworkEvent.LOADING_FINISHED, on_finished),
            (NetworkEvent.LOADING_FAILED, on_finished),
        ):
            handle = ResponseHandle()
            yield handle
            message = f'Timed out after {timeout}s waiting for a response from {url!r}'
            params = await _wait_for_event(received, timeout, message)
            completed = await _wait_for_event(finished, timeout, message)
            body: bytes | None = None
            if completed and int(params['response'].get('status', 0)) in _BODILESS_STATUSES:
                body = b''
            elif completed:
                raw: GetResponseBodyResponse = await self._execute_command(
                    NetworkCommands.get_response_body(params['requestId'])
                )
                result = raw['result']
                body = (
                    decode_base64_to_bytes(result['body'])
                    if result.get('base64Encoded')
                    else result['body'].encode('utf-8')
                )
            handle._fill(params, body)

    async def refresh(
        self,
        ignore_cache: bool = False,
        script_to_evaluate_on_load: str | None = None,
    ):
        """
        Reload current page and wait for completion.

        On a tab whose renderer crashed, there is no live page to reload: the
        tab loads the crashed page's URL again in a new renderer, and
        ``ignore_cache`` and ``script_to_evaluate_on_load`` do not apply.

        Args:
            ignore_cache: Bypass browser cache if True.
            script_to_evaluate_on_load: JavaScript to execute after load.

        Raises:
            PageLoadTimeout: If page doesn't finish loading within timeout.
        """
        logger.info(
            'Reloading page (ignore_cache=%s, script_on_load=%s)',
            ignore_cache,
            bool(script_to_evaluate_on_load),
        )
        if self._connection_handler.target_crashed:
            history: GetNavigationHistoryResponse = await self._execute_command(
                PageCommands.get_navigation_history()
            )
            entries = history['result']['entries']
            await self.go_to(entries[history['result']['currentIndex']]['url'])
            return
        async with self._wait_page_load(self.page_load_event):
            await self._execute_command(
                PageCommands.reload(
                    ignore_cache=ignore_cache,
                    script_to_evaluate_on_load=script_to_evaluate_on_load,
                )
            )
        logger.info('Page reloaded successfully')

    async def take_screenshot(
        self,
        path: str | Path | None = None,
        quality: int = 100,
        beyond_viewport: bool = False,
        as_base64: bool = False,
    ) -> str | None:
        """
        Capture screenshot of current page.

        Args:
            path: File path for screenshot (extension determines format).
            quality: Image quality 0-100 (default 100).
            beyond_viewport: The page will be scrolled to the bottom and the screenshot will
                include the entire page
            as_base64: Return as base64 string instead of saving file.

        Returns:
            Base64 screenshot data if as_base64=True, None otherwise.

        Raises:
            InvalidFileExtension: If file extension not supported.
            MissingScreenshotPath: If path is None and as_base64 is False.
        """
        if not path and not as_base64:
            raise MissingScreenshotPath()

        if path and isinstance(path, str):
            output_extension = path.split('.')[-1]
        elif path and isinstance(path, Path):
            output_extension = path.suffix.lstrip('.')
        else:
            output_extension = ScreenshotFormat.JPEG

        # Normalize jpg to jpeg (CDP only accepts jpeg)
        output_extension = (
            output_extension.replace('jpg', 'jpeg')
            if output_extension == 'jpg'
            else output_extension
        )

        if not ScreenshotFormat.has_value(output_extension):
            raise InvalidFileExtension(f'{output_extension} extension is not supported.')

        output_format = ScreenshotFormat.get_value(output_extension)

        logger.info(
            'Taking screenshot: path=%s, quality=%s, beyond_viewport=%s, as_base64=%s',
            path,
            quality,
            beyond_viewport,
            as_base64,
        )
        response: CaptureScreenshotResponse = await self._execute_command(
            PageCommands.capture_screenshot(
                format=output_format,
                quality=quality,
                capture_beyond_viewport=beyond_viewport,
            )
        )

        try:
            screenshot_data = response['result']['data']
        except KeyError:
            raise TopLevelTargetRequired(
                'Command can only be executed on top-level targets. Please use '
                'take_screenshot method on the WebElement object instead.'
            )

        if as_base64:
            logger.info('Screenshot captured and returned as base64')
            return screenshot_data

        if path:
            screenshot_bytes = decode_base64_to_bytes(screenshot_data)
            async with aiofiles.open(str(path), 'wb') as file:
                await file.write(screenshot_bytes)
            logger.info('Screenshot saved to: %s', path)

        return None

    async def print_to_pdf(
        self,
        path: str | Path | None = None,
        landscape: bool = False,
        display_header_footer: bool = False,
        print_background: bool = True,
        scale: float = 1.0,
        as_base64: bool = False,
    ) -> str | None:
        """
        Generate PDF of current page.

        Args:
            path: File path for PDF output. Required if as_base64=False.
            landscape: Use landscape orientation.
            display_header_footer: Include header/footer.
            print_background: Include background graphics.
            scale: Scale factor (0.1-2.0).
            as_base64: Return as base64 string instead of saving.

        Returns:
            Base64 PDF data if as_base64=True, None otherwise.

        Raises:
            ValueError: If path is not provided when as_base64=False.
        """
        logger.info(
            'Generating PDF: path=%s, landscape=%s, header_footer=%s, '
            'print_bg=%s, scale=%s, as_base64=%s',
            path,
            landscape,
            display_header_footer,
            print_background,
            scale,
            as_base64,
        )
        response: PrintToPDFResponse = await self._execute_command(
            PageCommands.print_to_pdf(
                landscape=landscape,
                display_header_footer=display_header_footer,
                print_background=print_background,
                scale=scale,
            )
        )
        pdf_data = response['result']['data']
        if as_base64:
            logger.info('PDF generated and returned as base64')
            return pdf_data

        if path is None:
            raise ValueError('path is required when as_base64=False')

        pdf_bytes = decode_base64_to_bytes(pdf_data)
        async with aiofiles.open(path, 'wb') as file:
            await file.write(pdf_bytes)
        logger.info('PDF saved to: %s', path)

        return None

    async def save_bundle(self, path: str | Path, inline_assets: bool = False) -> None:
        """
        Save current page and its assets as a .zip bundle for offline viewing.

        Captures the page HTML along with CSS, JS, images, fonts, and media
        into a single zip archive. The archive contains an ``index.html`` with
        URLs rewritten to reference local asset files.

        Args:
            path: Destination path for the ``.zip`` file.
            inline_assets: When True, embed all assets directly into
                ``index.html`` using data URIs, ``<style>``, and ``<script>``
                tags instead of saving them as separate files.

        Raises:
            InvalidFileExtension: If path does not end with ``.zip``.
        """
        path = Path(path)
        if path.suffix.lower() != '.zip':
            raise InvalidFileExtension(f'Expected .zip extension, got {path.suffix!r}')

        logger.info('Saving page bundle: path=%s, inline=%s', path, inline_assets)

        async with self._event_domain('page'):
            tree_response: GetResourceTreeResponse = await self._execute_command(
                PageCommands.get_resource_tree()
            )
            frame_tree: FrameResourceTree = tree_response['result']['frameTree']
            page_url = frame_tree['frame']['url']
            html = await self._fetch_document_html(frame_tree)
            asset_map = await self._fetch_bundle_assets(frame_tree, page_url)

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                if inline_assets:
                    html = inline_all_assets(html, asset_map)
                else:
                    html = rewrite_html_urls(html, asset_map)
                zf.writestr('index.html', html.encode('utf-8'))
                if not inline_assets:
                    for _url, (filename, data, _mime, _rtype) in asset_map.items():
                        zf.writestr(f'assets/{filename}', data)

            async with aiofiles.open(path, 'wb') as f:
                await f.write(buf.getvalue())
            logger.info('Page bundle saved to: %s', path)

    async def _fetch_document_html(self, frame_tree: FrameResourceTree) -> str:
        """Fetch the main document HTML from the frame tree."""
        frame_id = frame_tree['frame']['id']
        page_url = frame_tree['frame']['url']
        try:
            doc_response: GetResourceContentResponse = await self._execute_command(
                PageCommands.get_resource_content(frame_id, page_url)
            )
            result = doc_response['result']
            html = result['content']
            if result.get('base64Encoded'):
                html = _b64.b64decode(html).decode('utf-8', errors='replace')
            return html
        except Exception:
            logger.debug('getResourceContent failed for document, falling back to JS')
            return await self.page_source()

    async def _fetch_bundle_assets(
        self,
        frame_tree: FrameResourceTree,
        page_url: str,
    ) -> dict[str, tuple[str, bytes, str, ResourceType]]:
        """Fetch all bundleable resources and return an asset map."""
        all_resources = collect_frame_resources(frame_tree)
        fetchable = filter_fetchable_resources(all_resources, page_url)

        fetch_tasks: list[Awaitable[GetResourceContentResponse]] = [
            self._execute_command(PageCommands.get_resource_content(fid, res['url']))
            for fid, res in fetchable
        ]
        results = await asyncio.gather(*fetch_tasks, return_exceptions=True)

        asset_map: dict[str, tuple[str, bytes, str, ResourceType]] = {}
        for idx, ((_fid, res), result) in enumerate(zip(fetchable, results)):
            if isinstance(result, BaseException):
                logger.warning(f'Failed to fetch resource {res["url"]}: {result}')
                continue
            response: GetResourceContentResponse = result
            content_result = response.get('result')
            if content_result is None:
                logger.warning(f'No result for resource {res["url"]}: {response.get("error")}')
                continue
            raw_content: str = content_result['content']
            is_base64: bool = content_result.get('base64Encoded', False)
            data = _b64.b64decode(raw_content) if is_base64 else raw_content.encode('utf-8')
            filename = build_asset_filename(res['url'], res['mimeType'], idx)
            asset_map[res['url']] = (filename, data, res['mimeType'], res['type'])
        return asset_map

    async def has_dialog(self) -> bool:
        """
        Check if JavaScript dialog is currently displayed.

        Note:
            Page events must be enabled to detect dialogs.
        """
        if self._connection_handler.dialog:
            logger.debug('Dialog present')
            return True

        return False

    async def get_dialog_message(self) -> str:
        """
        Get message text from current JavaScript dialog.

        Raises:
            NoDialogPresent: If no dialog is currently displayed.
        """
        dialog = self._connection_handler.dialog
        if not dialog or 'params' not in dialog:
            raise NoDialogPresent()
        message = dialog['params']['message']
        logger.debug('Dialog message retrieved: %s', message)
        return message

    async def handle_dialog(self, accept: bool, prompt_text: str | None = None):
        """
        Respond to JavaScript dialog.

        Args:
            accept: Accept/confirm dialog if True, dismiss/cancel if False.
            prompt_text: Text for prompt dialogs (ignored for alert/confirm).

        Raises:
            NoDialogPresent: If no dialog is currently displayed.

        Note:
            Page events must be enabled to handle dialogs.
        """
        if not await self.has_dialog():
            raise NoDialogPresent()
        logger.info('Handling dialog: accept=%s, has_prompt_text=%s', accept, bool(prompt_text))
        return await self._execute_command(
            PageCommands.handle_javascript_dialog(accept=accept, prompt_text=prompt_text)
        )

    async def execute_script(
        self,
        script: str,
        *,
        object_group: str | None = None,
        include_command_line_api: bool | None = None,
        silent: bool | None = None,
        context_id: int | None = None,
        return_by_value: bool | None = None,
        generate_preview: bool | None = None,
        user_gesture: bool | None = None,
        await_promise: bool | None = None,
        throw_on_side_effect: bool | None = None,
        timeout: float | None = None,
        disable_breaks: bool | None = None,
        repl_mode: bool | None = None,
        allow_unsafe_eval_blocked_by_csp: bool | None = None,
        unique_context_id: str | None = None,
        serialization_options: SerializationOptions | None = None,
    ) -> EvaluateResponse:
        """
        Execute JavaScript in page context.

        Args:
            script (str): JavaScript code to execute.
            object_group (str | None): Symbolic group name for the result (Runtime.evaluate).
            include_command_line_api (bool | None): Whether to include command line API
                (Runtime.evaluate).
            silent (bool | None): Whether to silence exceptions (Runtime.evaluate).
            context_id (int | None): ID of the execution context to evaluate in
                (Runtime.evaluate).
            return_by_value (bool | None): Whether to return the result by value instead of
                reference (Runtime.evaluate).
            generate_preview (bool | None): Whether to generate a preview for the result
                (Runtime.evaluate).
            user_gesture (bool | None): Whether to treat evaluation as initiated by user
                gesture (Runtime.evaluate).
            await_promise (bool | None): Whether to await promise result (Runtime.evaluate).
            throw_on_side_effect (bool | None): Whether to throw if side effect cannot be
                ruled out (Runtime.evaluate).
            timeout (float | None): Timeout in milliseconds (Runtime.evaluate).
            disable_breaks (bool | None): Whether to disable breakpoints during evaluation
                (Runtime.evaluate).
            repl_mode (bool | None): Whether to execute in REPL mode (Runtime.evaluate).
            allow_unsafe_eval_blocked_by_csp (bool | None): Allow unsafe evaluation
                (Runtime.evaluate).
            unique_context_id (str | None): Unique context ID for evaluation
                (Runtime.evaluate).
            serialization_options (SerializationOptions | None): Serialization options for
                the result (Runtime.evaluate).

        Returns:
            EvaluateResponse: The result of the script execution.

        Raises:
            InvalidScriptWithElement: If the script references ``argument``; run it through
                ``WebElement.execute_script()`` instead.

        Examples:
            # Execute a simple script to log a message
            await tab.execute_script('console.log("Hello World")')

            # Execute a script that returns the page title
            await tab.execute_script('return document.title')
        """
        if has_return_outside_function(script):
            script = f'(function(){{ {script} }})()'

        command = self._get_evaluate_command(
            script,
            object_group=object_group,
            include_command_line_api=include_command_line_api,
            silent=silent,
            context_id=context_id,
            return_by_value=return_by_value,
            generate_preview=generate_preview,
            user_gesture=user_gesture,
            await_promise=await_promise,
            throw_on_side_effect=throw_on_side_effect,
            timeout=timeout,
            disable_breaks=disable_breaks,
            repl_mode=repl_mode,
            allow_unsafe_eval_blocked_by_csp=allow_unsafe_eval_blocked_by_csp,
            unique_context_id=unique_context_id,
            serialization_options=serialization_options,
        )
        logger.debug('Executing script: length=%s', len(script))
        result: EvaluateResponse = await self._execute_command(command)
        self._validate_argument_error(result)
        return result

    # TODO: think about how to remove these duplications with the base class
    async def continue_request(
        self,
        request_id: str,
        url: str | None = None,
        method: RequestMethod | None = None,
        post_data: str | None = None,
        headers: list[HeaderEntry] | None = None,
        intercept_response: bool | None = None,
    ):
        """
        Continue paused request without modifications.
        """
        logger.debug('Continue request on tab: id=%s', request_id)
        return await self._execute_command(
            FetchCommands.continue_request(
                request_id=request_id,
                url=url,
                method=method,
                post_data=post_data,
                headers=headers,
                intercept_response=intercept_response,
            )
        )

    async def fail_request(self, request_id: str, error_reason: ErrorReason):
        """Fail request with error code."""
        logger.debug('Fail request on tab: id=%s, reason=%s', request_id, error_reason)
        return await self._execute_command(FetchCommands.fail_request(request_id, error_reason))

    async def fulfill_request(
        self,
        request_id: str,
        response_code: int,
        response_headers: list[HeaderEntry] | None = None,
        body: str | None = None,
        response_phrase: str | None = None,
    ):
        """Fulfill request with response data."""
        logger.debug(
            'Fulfill request on tab: id=%s, code=%s, headers_set=%s, body_set=%s',
            request_id,
            response_code,
            bool(response_headers),
            bool(body),
        )
        return await self._execute_command(
            FetchCommands.fulfill_request(
                request_id=request_id,
                response_code=response_code,
                response_headers=response_headers,
                body=body,
                response_phrase=response_phrase,
            )
        )

    async def continue_with_auth(
        self,
        request_id: str,
        auth_challenge_response: AuthChallengeResponseType,
        proxy_username: str | None = None,
        proxy_password: str | None = None,
    ):
        """Continue a paused request replying to an authentication challenge.

        Useful for proxy auth (407) or server auth (401) when Fetch is enabled
        with handle_auth=True.
        """
        logger.debug(
            'Continue with auth on tab: id=%s, response=%s, user_set=%s',
            request_id,
            auth_challenge_response,
            bool(proxy_username),
        )
        return await self._execute_command(
            FetchCommands.continue_request_with_auth(
                request_id=request_id,
                auth_challenge_response=auth_challenge_response,
                proxy_username=proxy_username,
                proxy_password=proxy_password,
            )
        )

    @asynccontextmanager
    async def expect_file_chooser(
        self, files: str | Path | list[str | Path]
    ) -> AsyncGenerator[None, None]:
        """
        Context manager for automatic file upload handling.

        Args:
            files: File path(s) for upload.
        """

        paths = [str(file) for file in files] if isinstance(files, list) else [str(files)]
        upload: asyncio.Task[Any] | None = None

        def event_handler(event: FileChooserOpenedEvent) -> None:
            nonlocal upload
            if 'params' not in event or 'backendNodeId' not in event['params']:
                return
            if upload is None:
                command = DomCommands.set_file_input_files(
                    files=paths, backend_node_id=event['params']['backendNodeId']
                )
                upload = asyncio.create_task(self._execute_command(command))

        async with self._event_domain('page'), contextlib.AsyncExitStack() as stack:
            if not self.intercept_file_chooser_dialog_enabled:
                stack.push_async_callback(self.disable_intercept_file_chooser_dialog)
                await self.enable_intercept_file_chooser_dialog()

            # Stop listening before turning interception off, even on cancellation.
            callback_id = await self.on(PageEvent.FILE_CHOOSER_OPENED, event_handler)
            stack.push_async_callback(self.remove_callback, callback_id)
            try:
                yield
                if upload is None and self.is_connected:
                    # Chrome can acknowledge a click before delivering its chooser
                    # event. Flush pending page messages before removing the listener.
                    await self._execute_command(PageCommands.get_frame_tree())
                if upload is not None:
                    await upload
            except BaseException:
                if upload is not None:
                    upload.cancel()
                    await asyncio.gather(upload, return_exceptions=True)
                raise

    async def click_cloudflare_turnstile(
        self, timeout: float = 5, *, widget_selector: str | None = None
    ) -> None:
        """Click one Turnstile checkbox on the current document.

        Args:
            timeout: Time budget in seconds. Zero makes one attempt without polling.
            widget_selector: CSS selector for one widget container in the main
                document. Omit it to use the first widget found on the page.
                Each retry looks up the container again.

        Raises:
            WaitTimeout: No actionable checkbox was found within the budget.
            ValueError: The timeout is negative or non-finite, or the selector
                is invalid or ambiguous.

        Check the application's response separately after the click completes.
        """
        if not isfinite(timeout) or timeout < 0:
            raise ValueError('timeout must be finite and non-negative')
        if widget_selector is not None and not widget_selector.strip():
            raise ValueError('widget_selector must be a non-empty CSS selector')

        last_error: Exception | None = None
        stopped = False

        async def click() -> bool:
            nonlocal last_error
            interval = PollInterval()
            while True:
                try:
                    shadow_root = await self._find_cloudflare_shadow_root(widget_selector)
                    if shadow_root is not None and not stopped:
                        await self._click_cloudflare_checkbox(shadow_root)
                        return True
                except _CLOUDFLARE_RETRYABLE_ERRORS as error:
                    last_error = error
                if stopped or timeout == 0:
                    return False
                await interval.wait()

        # Keep caller cancellation distinct from an expired deadline, even if
        # the lookup finishes in the same loop iteration.
        task = asyncio.create_task(click())
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout or None)
            if not done or not task.result():
                raise WaitTimeout('No actionable Turnstile checkbox') from last_error
        finally:
            # A pending command can return its reply even after cancellation.
            stopped = True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @asynccontextmanager
    async def expect_cloudflare_turnstile(
        self,
        time_to_wait_captcha: float = 5,
        *,
        widget_selector: str | None = None,
    ) -> AsyncGenerator[None, None]:
        """Handle the first page load in the block and finish all work before exit.

        Args:
            time_to_wait_captcha: Seconds to allow for the interaction. On normal
                exit, wait at most this long even if no page load ever arrives.
            widget_selector: CSS selector for one widget container in the main
                document. Omit it to use the first widget found on the page.

        Raises:
            ValueError: The timeout is negative or non-finite, or the selector
                is invalid or ambiguous.
        """
        if not isfinite(time_to_wait_captcha) or time_to_wait_captcha < 0:
            raise ValueError('time_to_wait_captcha must be finite and non-negative')
        if widget_selector is not None and not widget_selector.strip():
            raise ValueError('widget_selector must be a non-empty CSS selector')

        handler: asyncio.Task[None] | None = None
        finished: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def on_load(event: dict) -> None:
            nonlocal handler
            if 'sessionId' not in event and handler is None:
                handler = asyncio.create_task(
                    self._handle_cloudflare_turnstile(
                        event,
                        time_to_wait_captcha=time_to_wait_captcha,
                        widget_selector=widget_selector,
                    )
                )
                handler.add_done_callback(lambda _: finished.set_result(None))

        async with self._listen_for_events('page', (PageEvent.LOAD_EVENT_FIRED, on_load)):
            try:
                yield
                with contextlib.suppress(asyncio.TimeoutError):
                    await _wait_for_event(finished, time_to_wait_captcha)
                if handler is not None and handler.done():
                    handler.result()
            finally:
                if handler is not None:
                    handler.cancel()
                    await asyncio.gather(handler, return_exceptions=True)

    @asynccontextmanager
    async def expect_download(
        self,
        keep_file_at: str | Path | None = None,
        timeout: float | None = None,
    ) -> AsyncGenerator[DownloadHandle, None]:
        """
        Context manager for handling a file download triggered inside the block.

        Behavior:
        - If keep_file_at is provided, configure browser to save into that directory and keep file.
        - Otherwise, a temporary directory is used and cleaned up after the context.

        Args:
            keep_file_at: Directory to persist the file. If None, uses a temporary
                directory and cleans it up afterwards.
            timeout: Max seconds to wait for download completion. Defaults to 60.

        Yields:
            DownloadHandle: Handle to read the downloaded file (bytes/base64) and check its path.

        Raises:
            DownloadCanceled: The browser canceled the download.
            DownloadTimeout: The download did not complete in time.
        """
        download_timeout = 60.0 if timeout is None else float(timeout)

        async with contextlib.AsyncExitStack() as stack:
            if keep_file_at is None:
                download_dir = stack.enter_context(TemporaryDirectory(prefix='pydoll-download-'))
            else:
                download_dir = str(Path(keep_file_at))
                Path(download_dir).mkdir(parents=True, exist_ok=True)

            # Chrome may apply ALLOW even if the caller cancels before its reply.
            stack.push_async_callback(
                self._browser.set_download_behavior,
                behavior=DownloadBehavior.DEFAULT,
                browser_context_id=self._browser_context_id,
            )
            await self._browser.set_download_behavior(
                behavior=DownloadBehavior.ALLOW,
                download_path=download_dir,
                browser_context_id=self._browser_context_id,
            )

            loop = asyncio.get_running_loop()
            will_begin: asyncio.Future[bool] = loop.create_future()
            done: asyncio.Future[bool] = loop.create_future()
            stack.callback(will_begin.cancel)
            stack.callback(done.cancel)
            state: dict[str, Any] = {}

            def on_will_begin(event: DownloadWillBeginEvent) -> None:
                if will_begin.done() or 'params' not in event:
                    return
                state.update(event['params'])
                will_begin.set_result(True)

            def on_progress(event: DownloadProgressEvent) -> None:
                params = event.get('params')
                if params is None or done.done() or params['guid'] != state.get('guid'):
                    return
                if params['state'] == DownloadProgressState.CANCELED:
                    done.set_result(False)
                elif params['state'] == DownloadProgressState.COMPLETED:
                    state['filePath'] = params.get('filePath') or str(
                        Path(download_dir) / Path(state['suggestedFilename']).name
                    )
                    done.set_result(True)

            await stack.enter_async_context(
                self._listen_for_events(
                    'page',
                    (PageEvent.DOWNLOAD_WILL_BEGIN, on_will_begin),
                    (PageEvent.DOWNLOAD_PROGRESS, on_progress),
                )
            )
            handle = DownloadHandle(state, will_begin, done, download_timeout)
            yield handle
            try:
                await handle.wait_finished()
            except asyncio.TimeoutError as exc:
                raise DownloadTimeout() from exc

    async def on(self, event_name: str, callback: CDPCallback, temporary: bool = False) -> int:
        """
        Register CDP event listener.

        The async API runs awaitable results in the background.
        The sync API requires a plain function.

        Args:
            event_name: CDP event name (e.g., 'Page.loadEventFired').
            callback: Function that receives the event payload.
            temporary: Remove after first invocation.

        Returns:
            Callback ID for removal.

        Note:
            Corresponding domain must be enabled before events fire.
        """

        return await self._connection_handler.register_callback(
            event_name, BackgroundCallback(callback), temporary
        )

    async def remove_callback(self, callback_id: int) -> bool:
        """Remove a tab callback. Return False if it was already absent."""
        logger.debug('Removing callback from tab: id=%s', callback_id)
        return await self._connection_handler.remove_callback(callback_id)

    async def clear_callbacks(self) -> None:
        """Clear all registered event callbacks."""
        logger.debug('Clearing all callbacks from tab')
        await self._connection_handler.clear_callbacks()

    def _get_connection_handler(self) -> ConnectionHandler:
        max_message_size = self._browser.options.max_message_size
        if self._ws_address:
            logger.debug('Using WebSocket address for connection handler')
            return ConnectionHandler(ws_address=self._ws_address, max_message_size=max_message_size)
        logger.debug(
            'Using port/target for connection handler: port=%s, target_id=%s',
            self._connection_port,
            self._target_id,
        )
        return ConnectionHandler(
            self._connection_port, self._target_id, max_message_size=max_message_size
        )

    @staticmethod
    def _get_evaluate_command(
        script: str,
        *,
        object_group: str | None = None,
        include_command_line_api: bool | None = None,
        silent: bool | None = None,
        context_id: int | None = None,
        return_by_value: bool | None = None,
        generate_preview: bool | None = None,
        user_gesture: bool | None = None,
        await_promise: bool | None = None,
        throw_on_side_effect: bool | None = None,
        timeout: float | None = None,
        disable_breaks: bool | None = None,
        repl_mode: bool | None = None,
        allow_unsafe_eval_blocked_by_csp: bool | None = None,
        unique_context_id: str | None = None,
        serialization_options: SerializationOptions | None = None,
    ):
        """Create an evaluate command with the given parameters."""
        return RuntimeCommands.evaluate(
            expression=script,
            object_group=object_group,
            include_command_line_api=include_command_line_api,
            silent=silent,
            context_id=context_id,
            return_by_value=return_by_value,
            generate_preview=generate_preview,
            user_gesture=user_gesture,
            await_promise=await_promise,
            throw_on_side_effect=throw_on_side_effect,
            timeout=timeout,
            disable_breaks=disable_breaks,
            repl_mode=repl_mode,
            allow_unsafe_eval_blocked_by_csp=allow_unsafe_eval_blocked_by_csp,
            unique_context_id=unique_context_id,
            serialization_options=serialization_options,
        )

    @staticmethod
    def _validate_argument_error(response: EvaluateResponse) -> None:
        """
        Validate that script didn't fail with ReferenceError about 'argument' being undefined.

        Raises:
            InvalidScriptWithElement: If script uses 'argument' keyword but no element was provided.
        """
        evaluate_result = response.get('result')
        if not isinstance(evaluate_result, dict):
            return

        remote_object = evaluate_result.get('result')
        if not isinstance(remote_object, dict):
            return

        if not (
            remote_object.get('type') == 'object'
            and remote_object.get('subtype') == 'error'
            and remote_object.get('className') == 'ReferenceError'
        ):
            return

        description = remote_object.get('description', '')
        if 'argument is not defined' in description:
            raise InvalidScriptWithElement('Script contains "argument" but no element was provided')

    _PAGE_LOAD_EVENT_MAP = {
        PageLoadState.INTERACTIVE: PageEvent.DOM_CONTENT_EVENT_FIRED,
        PageLoadState.COMPLETE: PageEvent.LOAD_EVENT_FIRED,
    }

    @asynccontextmanager
    async def _wait_page_load(self, event_name: PageEvent, timeout: int = 300):
        page_loaded = asyncio.Event()
        renderer_crashed = asyncio.Event()

        async with self._listen_for_events(
            'page',
            (event_name, _signal_on_tab_event(page_loaded)),
            (InspectorEvent.TARGET_CRASHED, _signal_on_tab_event(renderer_crashed)),
        ):
            logger.debug('Waiting for page load via %s (timeout=%ss)', event_name, timeout)
            yield page_loaded
            try:
                await self._wait_loaded_or_lost(page_loaded, renderer_crashed, timeout)
            except asyncio.TimeoutError as error:
                raise PageLoadTimeout() from error
            logger.debug('Page load event received: %s', event_name)

    async def _recover_crashed_renderer(self, load_event: PageEvent, timeout: float) -> None:
        logger.info('Tab renderer crashed; starting a new one before navigating')
        blank_loaded = asyncio.Event()
        callback_id: int | None = None
        if self._page_events_enabled:
            callback_id = await self.on(load_event, _signal_on_tab_event(blank_loaded))
        try:
            await self._execute_command(PageCommands.navigate('about:blank'))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            interval = PollInterval()
            while self._connection_handler.target_crashed:
                if loop.time() >= deadline:
                    raise TargetCrashed()
                await interval.wait()
            if callback_id is not None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(blank_loaded.wait(), self._RECOVERY_LOAD_TIMEOUT)
        finally:
            if callback_id is not None:
                with contextlib.suppress(Exception):
                    await self.remove_callback(callback_id)

    async def _wait_loaded_or_lost(
        self, page_loaded: asyncio.Event, renderer_crashed: asyncio.Event, timeout: int
    ) -> None:
        loaded = asyncio.ensure_future(page_loaded.wait())
        crashed = asyncio.ensure_future(renderer_crashed.wait())
        disconnected = asyncio.ensure_future(self.wait_disconnected())
        try:
            await asyncio.wait(
                {loaded, crashed, disconnected},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            loaded.cancel()
            crashed.cancel()
            disconnected.cancel()
        if page_loaded.is_set():
            return
        if renderer_crashed.is_set():
            logger.error('Tab renderer crashed while waiting for the page to load')
            raise TargetCrashed()
        if disconnected.done() and not disconnected.cancelled():
            logger.error('Tab connection closed while waiting for the page to load')
            raise disconnected.result()
        raise asyncio.TimeoutError()

    async def _turnstile_container(self, selector: str) -> Node | None:
        """Read only the selected subtree, including nested shadow hosts."""
        document: GetDocumentResponse = await self._execute_command(
            DomCommands.get_document(depth=0)
        )
        root_id = document['result']['root'].get('nodeId')
        if root_id is None:
            return None
        try:
            matches: QuerySelectorAllResponse = await self._execute_command(
                DomCommands.query_selector_all(root_id, selector)
            )
        except CommandFailed as exc:
            if 'DOM Error while querying' in str(exc):
                raise ValueError('widget_selector must be a valid CSS selector') from exc
            raise
        ids = matches['result']['nodeIds']
        if not ids:
            return None
        if len(ids) > 1:
            raise ValueError('widget_selector matched multiple containers')
        try:
            description: DescribeNodeResponse = await self._execute_command(
                DomCommands.describe_node(node_id=ids[0], depth=-1, pierce=True)
            )
        except CommandFailed as exc:
            if 'Could not find node' in str(exc):
                return None  # The container was replaced after the query.
            raise
        return description['result']['node']

    async def _find_cloudflare_shadow_root(
        self, widget_selector: str | None = None
    ) -> ShadowRoot | None:
        """Find the first widget globally or require one in a selected container."""
        if widget_selector is None:
            roots = await self._collect_all_shadow_roots(deep=False, raise_connection_errors=True)
        else:
            container = await self._turnstile_container(widget_selector)
            if container is None:
                return None
            roots = await self._resolve_shadow_roots(container, raise_connection_errors=True)

        match = None
        for shadow_root in roots:
            with contextlib.suppress(*_CLOUDFLARE_RETRYABLE_ERRORS):
                if _CLOUDFLARE_CHALLENGE_DOMAIN not in await shadow_root.inner_html():
                    continue
                if widget_selector is None:
                    return shadow_root
                if match is not None:
                    raise ValueError('widget_selector contains multiple Turnstile widgets')
                match = shadow_root
        return match

    @staticmethod
    async def _click_cloudflare_checkbox(shadow_root: ShadowRoot) -> None:
        """Traverse the Turnstile widget and click its verification checkbox.

        Navigates shadow root -> challenge iframe -> body -> inner shadow root
        and clicks the ``input[type="checkbox"]`` element. Every step fails
        fast (``timeout=0``): any node captured here can go stale while
        Cloudflare re-renders the iframe, and polling locally on a stale node
        both wastes time and can let four sequential waits overrun the caller's
        deadline. The next attempt starts from the current document.
        """
        iframe = await shadow_root.query(_CLOUDFLARE_IFRAME_SELECTOR, timeout=0)
        body = await iframe.find(tag_name='body', timeout=0)
        inner_shadow = await body.get_shadow_root(timeout=0)
        checkbox = await inner_shadow.query(_CLOUDFLARE_CHECKBOX_SELECTOR, timeout=0)
        await checkbox.click()

    async def _handle_cloudflare_turnstile(
        self,
        event: dict,
        time_to_wait_captcha: float = 5,
        *,
        widget_selector: str | None = None,
    ) -> None:
        """Keep the load-event handler best effort when the widget is optional."""
        try:
            await self.click_cloudflare_turnstile(
                timeout=time_to_wait_captcha, widget_selector=widget_selector
            )
        except WaitTimeout:
            pass
        except ValueError:
            # A selector error belongs to the caller, even for an optional widget.
            raise
        except Exception:
            logger.exception('Error handling Cloudflare Turnstile')


class DownloadHandle:
    """Handle returned by expect_download to access the downloaded file."""

    def __init__(
        self,
        state: dict[str, Any],
        will_begin_future: asyncio.Future[bool],
        done_future: asyncio.Future[bool],
        timeout: float,
    ) -> None:
        self._state = state
        self._will_begin_future = will_begin_future
        self._done_future = done_future
        self._timeout = timeout

    @property
    def file_path(self) -> str | None:
        return self._state.get('filePath')

    async def wait_started(self, timeout: float | None = None) -> None:
        await _wait_for_event(
            self._will_begin_future, self._timeout if timeout is None else timeout
        )

    async def wait_finished(self, timeout: float | None = None) -> None:
        completed = await _wait_for_event(
            self._done_future, self._timeout if timeout is None else timeout
        )
        if not completed:
            raise DownloadCanceled()

    async def read_bytes(self) -> bytes:
        await self.wait_finished()
        if not self.file_path:
            raise FileNotFoundError('Download file path not available')
        async with aiofiles.open(self.file_path, 'rb') as f:  # type: ignore[arg-type]
            return await f.read()

    async def read_base64(self) -> str:
        data = await self.read_bytes()
        return _b64.b64encode(data).decode('ascii')


def _signal_on_tab_event(signal: asyncio.Event) -> Callable[[dict[str, Any]], None]:
    """Ignore loads and crashes of other targets sharing this CDP connection."""

    def receive(event: dict[str, Any]) -> None:
        if 'sessionId' not in event:
            signal.set()

    return receive


_EventResult = TypeVar('_EventResult')


async def _wait_for_event(
    future: asyncio.Future[_EventResult], timeout: float, message: str | None = None
) -> _EventResult:
    # wait_for can lose cancellation when an event arrives in the same loop
    # turn on Python 3.10 and 3.11. A timeout must also leave other waiters alone.
    if not future.done() and timeout > 0:
        await asyncio.wait({future}, timeout=timeout)
    if not future.done():
        if message is None:
            raise asyncio.TimeoutError
        raise WaitTimeout(message)
    return future.result()


_SUCCESS_STATUSES = range(200, 300)
_BODILESS_STATUSES = frozenset({204, 205, 304})
_FALSY_UNSERIALIZABLE = frozenset({'NaN', '-0', '0n'})


def _matches_url(
    waiting: asyncio.Future[Any], matches: Callable[[str], bool] | None, url: str
) -> bool:
    """Pass predicate errors to the waiting caller, outside the event dispatcher."""
    if waiting.done():
        return False
    try:
        return matches is None or matches(url)
    except asyncio.CancelledError:
        waiting.cancel()
    except Exception as error:
        waiting.set_exception(error)
        # The body may itself fail before the context gets to await this future.
        waiting.exception()
    return False


def _remote_object_is_truthy(remote: RemoteObject) -> bool:
    """JavaScript truthiness of a ``Runtime.evaluate`` result returned by reference.

    Primitives travel with ``value`` (or ``unserializableValue`` for NaN, -0,
    the infinities and bigints); anything carrying an object handle (an
    object, node, function or symbol) is truthy.
    """
    if remote.get('type') == 'undefined' or remote.get('subtype') == 'null':
        return False
    if 'unserializableValue' in remote:
        return remote['unserializableValue'] not in _FALSY_UNSERIALIZABLE
    if 'value' in remote:
        return bool(remote['value'])
    return True


def _exception_text(details: ExceptionDetails) -> str:
    """The first line of the thrown error (``ReferenceError: x is not defined``)."""
    exception = details.get('exception')
    if exception is not None:
        description = exception.get('description') or str(exception.get('value', ''))
        if description:
            return description.split('\n', 1)[0]
    return details.get('text', 'Uncaught')


class RequestHandle:
    """What ``expect_request()`` captured: filled when its block exits."""

    def __init__(self) -> None:
        self._params: dict | None = None

    def _fill(self, params: dict) -> None:
        self._params = params

    @property
    def _request(self) -> dict:
        if self._params is None:
            raise WaitTimeout('The request has not been captured yet; read it after the block')
        return self._params['request']

    @property
    def request_id(self) -> str:
        """CDP request id, usable with ``tab.get_network_response_body()``."""
        if self._params is None:
            raise WaitTimeout('The request has not been captured yet; read it after the block')
        return self._params['requestId']

    @property
    def url(self) -> str:
        return self._request['url']

    @property
    def method(self) -> str:
        return self._request['method']

    @property
    def headers(self) -> dict[str, str]:
        return dict(self._request.get('headers', {}))

    @property
    def post_data(self) -> str | None:
        """The request body, when it had one."""
        return self._request.get('postData')

    @property
    def resource_type(self) -> str | None:
        """Chrome's resource type: Document, XHR, Fetch, Image, ..."""
        if self._params is None:
            return None
        return self._params.get('type')


class ResponseHandle:
    """What ``expect_response()`` captured: filled, body included, when its block exits."""

    def __init__(self) -> None:
        self._params: dict | None = None
        self._body: bytes | None = None

    def _fill(self, params: dict, body: bytes | None) -> None:
        self._params = params
        self._body = body

    @property
    def _response(self) -> dict:
        if self._params is None:
            raise WaitTimeout('The response has not been captured yet; read it after the block')
        return self._params['response']

    @property
    def request_id(self) -> str:
        if self._params is None:
            raise WaitTimeout('The response has not been captured yet; read it after the block')
        return self._params['requestId']

    @property
    def url(self) -> str:
        return self._response['url']

    @property
    def status(self) -> int:
        return int(self._response['status'])

    @property
    def ok(self) -> bool:
        """True for a 2xx status."""
        return self.status in _SUCCESS_STATUSES

    @property
    def headers(self) -> dict[str, str]:
        return dict(self._response.get('headers', {}))

    @property
    def mime_type(self) -> str:
        return self._response.get('mimeType', '')

    def body(self) -> bytes:
        """The raw body, empty for a 204, 205 or 304.

        Raises when loading failed, so there was no body to read.
        """
        if self._body is None:
            self._response
            raise WaitTimeout('The response body was not received (the request failed)')
        return self._body

    def text(self, encoding: str = 'utf-8') -> str:
        return self.body().decode(encoding, errors='replace')

    def json(self) -> Any:
        return json.loads(self.text())
