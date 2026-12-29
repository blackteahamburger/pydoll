"""URL matching with Playwright's glob syntax, regular expressions or predicates."""

from __future__ import annotations

import re
from urllib.parse import urljoin

from pydoll.utils.url_match import UrlPattern, glob_to_regex_pattern, url_matcher

__all__ = ['URLMatch', 'URLMatcher', 'glob_to_regex_pattern']

URLMatch = UrlPattern


class URLMatcher:
    """Match URLs the way Playwright's ``url`` options do."""

    def __init__(self, match: URLMatch, base_url: str | None = None) -> None:
        self._match = match
        if (
            isinstance(match, str)
            and base_url
            and not re.match(r'^[a-zA-Z][a-zA-Z0-9+\-.]*://', match)
            and not match.startswith('*')
        ):
            match = urljoin(base_url, match)
        self._matches = url_matcher(match)

    def matches(self, url: str) -> bool:
        return self._matches(url)
