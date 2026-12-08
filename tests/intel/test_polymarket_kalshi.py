"""Offline header test for the Polymarket/Kalshi default HTTP transport.

SPEC-W7-07g: ``_default_http_get`` must send an explicit
``User-Agent`` and ``Accept: application/json`` over ``GET`` so the real
``clob.polymarket.com`` endpoint does not reject the request with
HTTP 403 for the default ``Python-urllib/*`` agent. Zero network calls
(``urllib.request.urlopen`` is mocked).
"""

from __future__ import annotations

import urllib.request
from unittest.mock import patch

from src.intel.connectors.polymarket import _default_http_get


def test_default_http_get_sends_explicit_headers_over_get() -> None:
    """``_default_http_get`` must GET with the explicit financeBot headers."""
    captured: dict = {}

    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self) -> bytes:
            return b'{"history": []}'

    def _fake_urlopen(req, timeout=None):
        captured["req"] = req
        captured["timeout"] = timeout
        return _FakeResponse()

    url = "https://clob.polymarket.com/prices-history?market=123&startTs=1&endTs=2&fidelity=60"
    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        body = _default_http_get(url)

    assert body == b'{"history": []}'
    req = captured["req"]
    assert isinstance(req, urllib.request.Request)
    assert req.full_url == url
    assert req.get_method() == "GET"
    headers = {key.lower(): value for key, value in req.header_items()}
    assert headers.get("user-agent") == "financeBot/1.0 (read-only)"
    assert headers.get("accept") == "application/json"
    assert captured["timeout"] == 30
