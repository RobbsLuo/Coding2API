"""`captcha_bridge.solve_captcha`：侧车软依赖，任何失败都返回 None。"""

from __future__ import annotations

import json

import httpx
import pytest

from src.provider.raccoon import captcha_bridge


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None)


async def test_new_client_is_async_client():
    client = captcha_bridge._new_client()
    assert isinstance(client, httpx.AsyncClient)
    await client.aclose()


async def test_solve_returns_none_when_not_configured():
    assert await captcha_bridge.solve_captcha("", "tok", "ct") is None
    assert await captcha_bridge.solve_captcha("   ", "tok", "ct") is None


async def test_solve_posts_and_returns_param(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"captcha_param": "solved"})

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    assert await captcha_bridge.solve_captcha("http://bridge/", "tok", "ct") == "solved"
    assert seen["url"] == "http://bridge/solve"
    assert seen["body"]["claim_token"] == "ct"
    assert seen["body"]["access_token"] == "tok"


@pytest.mark.parametrize("handler", [
    lambda _request: httpx.Response(502, content=b"bad gateway"),
    lambda _request: httpx.Response(200, text="not json"),
    lambda _request: httpx.Response(200, json={}),
    lambda _request: httpx.Response(200, json={"captcha_param": ""}),
    lambda _request: httpx.Response(200, json={"captcha_param": 123}),
    lambda _request: httpx.Response(200, json=[]),
])
async def test_solve_failures_return_none(monkeypatch, handler):
    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    assert await captcha_bridge.solve_captcha("http://bridge", "tok", "ct") is None


async def test_solve_network_error_returns_none(monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    assert await captcha_bridge.solve_captcha("http://bridge", "tok", "ct") is None
