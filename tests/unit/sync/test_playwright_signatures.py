"""Type aliases and context managers must refer to the actual sync facades."""

import ast
import contextlib
import typing
from pathlib import Path

from pydoll.playwright import sync_api


def test_event_context_manager_yields_sync_info():
    hints = typing.get_type_hints(sync_api.Page.expect_response)
    assert (
        hints['return'] == contextlib.AbstractContextManager[sync_api.EventInfo[sync_api.Response]]
    )


def test_route_handler_uses_sync_route_and_request():
    hints = typing.get_type_hints(sync_api.BrowserContext.route)
    short, long = typing.get_args(hints['handler'])
    assert typing.get_args(short)[0] == [sync_api.Route]
    assert typing.get_args(long)[0] == [sync_api.Route, sync_api.Request]


def test_generated_modules_import_each_alias_only_once():
    from pydoll.playwright.sync_api import _generated

    tree = ast.parse(Path(_generated.__file__).read_text(encoding='utf-8'))
    for name in ('URLMatch', 'TextMatch'):
        aliases = [
            alias
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if (alias.asname or alias.name) == name
        ]
        assert len(aliases) == 1
