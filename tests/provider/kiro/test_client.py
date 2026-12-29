"""Kiro 客户端：请求体翻译 / 事件流 / 刷新 / 连接池。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import (
    EventKind,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from src.provider.kiro.client import KiroClient, build_request_body
from src.provider.kiro.credential import KiroCredential
from tests.provider.kiro._support import client as _client

_SUCCESS = (
    '{"assistantResponseEvent": {"content": "hi"}}\n'
    '{"messageMetadataEvent": {"tokenUsage": {"outputTokens": 2}}}\n'
)


def test_build_request_body_maps_messages_and_profile():
    cred = KiroCredential(access_token="at", profile_arn="arn:1")
    body = build_request_body(
        {"messages": [{"role": "user", "content": "hello"},
                      {"role": "assistant", "content": [{"text": "ignored"}]},
                      {"role": "user", "content": "bye"}]}, cred, "m")
    state = body["conversationState"]
    assert state["currentMessage"]["userInputMessage"]["content"] == "bye"
    assert state["history"][0]["userInputMessage"]["content"] == "hello"
    assert state["history"][1]["userInputMessage"]["content"] == ""  # 非 str 内容
    assert body["profileArn"] == "arn:1"


def test_build_request_body_without_profile_and_rejects_empty():
    cred = KiroCredential(access_token="at")
    body = build_request_body({"messages": [{"content": "x"}]}, cred, "m")
    assert "profileArn" not in body
    with pytest.raises(UpstreamProtocolViolation):
        build_request_body({"messages": []}, cred, "m")
    with pytest.raises(UpstreamProtocolViolation):
        build_request_body({"messages": "nope"}, cred, "m")


async def test_stream_chat_yields_events_then_finish():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["url"] = str(request.url)
        return httpx.Response(200, text=_SUCCESS)

    events = [e async for e in _client(handler).stream_chat(
        KiroCredential(access_token="at"), {"messages": [{"content": "hi"}]}, "m")]
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE,
                                        EventKind.FINISH]
    assert events[-1].finish_reason == "stop"
    assert seen["auth"] == "Bearer at"
    assert seen["url"].endswith("/generateAssistantResponse")


async def test_stream_chat_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited")

    from src.provider.base import ErrKind
    try:
        [e async for e in _client(handler).stream_chat(
            KiroCredential(access_token="at"), {"messages": [{"content": "hi"}]}, "m")]
    except Exception as error:  # noqa: BLE001
        assert error.status == 429
        assert error.kind() is ErrKind.SOFT
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")


async def test_refresh_success():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/token"
        return httpx.Response(200, json={"accessToken": "at2", "refreshToken": "rt2",
                                         "expiresIn": 3600})

    cred = KiroCredential(access_token="at", refresh_token="rt")
    refreshed = await _client(handler).refresh(cred)
    assert refreshed.access_token == "at2"
    assert refreshed.refresh_token == "rt2"
    assert refreshed.expires_at > 0


async def test_refresh_error_and_missing_token():
    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="invalid_grant")

    with pytest.raises(UpstreamReloginRequired):
        await _client(error_handler).refresh(
            KiroCredential(access_token="at", refresh_token="rt"))

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "bearer"})

    with pytest.raises(UpstreamReloginRequired):
        await _client(empty_handler).refresh(
            KiroCredential(access_token="at", refresh_token="rt"))


async def test_aclose_without_pool_and_lazy_pool():
    bare = KiroClient(host="https://kiro.test", oidc="https://oidc.test")
    await bare.aclose()                      # 两个池都没建 → 直接返回

    lazy = KiroClient(host="https://kiro.test", oidc="https://oidc.test")
    pool = lazy._http
    short = lazy._short_http
    assert pool is lazy._http
    assert short is lazy._short_http
    await lazy.aclose()
    assert pool.is_closed and short.is_closed
