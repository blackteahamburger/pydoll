"""Runtime metadata must agree with the keys consumed by the Playwright adapter."""

from pydoll.playwright._keys import _KeyDefinition
from pydoll.playwright._locator import FilePayload


def test_required_payload_keys():
    assert FilePayload.__required_keys__ == {'name', 'buffer'}
    assert FilePayload.__optional_keys__ == {'mimeType'}
    assert _KeyDefinition.__required_keys__ == {'key', 'keyCode'}
