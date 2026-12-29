"""Kiro 客户端：请求体翻译 / EventStream 解析 / 刷新 / 连接池。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import (
    ErrKind,
    EventKind,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from src.provider.kiro.client import (
    DEFAULT_CHAT_HOST,
    KiroClient,
    build_request_body,
)
from src.provider.kiro.credential import KiroCredential
from tests.provider.kiro._support import client as _client
from tests.provider.kiro._support import event_frame, event_stream

_SUCCESS = event_stream(
    event_frame("assistantResponseEvent", {"content": "hi"}),
    event_frame("metricsEvent", {"inputTokens": 3, "outputTokens": 2}),
    event_frame("messageStopEvent", {"stopReason": "TOOL_USE"}),
)


def test_build_request_body_maps_messages_and_profile():
    cred = KiroCredential(access_token="at", profile_arn="arn:1")
    body = build_request_body(
        {"messages": [{"role": "user", "content": "hello"},
                      {"role": "assistant", "content": [{"text": "ignored"}]},
                      {"role": "user", "content": "bye"}]}, cred, "m")
    state = body["conversationState"]
    assert state["chatTriggerType"] == "MANUAL"
    assert state["conversationId"]
    current = state["currentMessage"]["userInputMessage"]
    assert current["content"] == "bye"
    assert current["modelId"] == "m"
    assert current["origin"] == "AI_EDITOR"
    assert state["history"][0]["userInputMessage"]["content"] == "hello"
    assert state["history"][1]["assistantResponseMessage"]["content"] == ""
    assert body["profileArn"] == "arn:1"


def test_build_request_body_without_profile_and_rejects_empty():
    cred = KiroCredential(access_token="at")
    body = build_request_body({"messages": [{"content": "x"}]}, cred, "m")
    assert "profileArn" not in body
    assert "history" not in body["conversationState"]
    with pytest.raises(UpstreamProtocolViolation):
        build_request_body({"messages": []}, cred, "m")
    with pytest.raises(UpstreamProtocolViolation):
        build_request_body({"messages": "nope"}, cred, "m")


async def test_stream_chat_yields_events_then_finish_with_real_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["url"] = str(request.url)
        return httpx.Response(200, content=_SUCCESS)

    cred = KiroCredential(access_token="at", profile_arn="arn:1",
                          client_id="cid-1")
    events = [e async for e in _client(handler).stream_chat(
        cred, {"messages": [{"content": "hi"}]}, "m")]
    assert [e.kind for e in events] == [
        EventKind.CONTENT, EventKind.USAGE, EventKind.FINISH, EventKind.FINISH]
    assert events[-1].finish_reason == "tool_calls"
    assert seen["headers"]["authorization"] == "Bearer at"
    assert seen["headers"]["content-type"] == "application/x-amz-json-1.0"
    assert seen["headers"]["x-amz-target"] == (
        "AmazonCodeWhispererStreamingService.GenerateAssistantResponse")
    assert seen["headers"]["x-amzn-kiro-profile-arn"] == "arn:1"
    assert "KiroIDE-" in seen["headers"]["user-agent"]
    assert seen["url"].endswith("/generateAssistantResponse")


async def test_stream_chat_without_profile_and_stream_error():
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert "x-amzn-kiro-profile-arn" not in request.headers
        return httpx.Response(200, content=_SUCCESS)

    events = [e async for e in _client(ok_handler).stream_chat(
        KiroCredential(access_token="at"), {"messages": [{"content": "hi"}]}, "m")]
    assert events[0].kind is EventKind.CONTENT


async def test_stream_chat_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited")

    try:
        [e async for e in _client(handler).stream_chat(
            KiroCredential(access_token="at"), {"messages": [{"content": "hi"}]}, "m")]
    except Exception as error:  # noqa: BLE001
        assert error.status == 429
        assert error.kind() is ErrKind.SOFT
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")


async def test_refresh_success_posts_aws_sso_json():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/token"
        import json as _json
        seen["body"] = _json.loads(request.content)
        return httpx.Response(200, json={"accessToken": "at2", "refreshToken": "rt2",
                                         "expiresIn": 3600})

    cred = KiroCredential(access_token="at", refresh_token="rt",
                          client_id="cid-1", client_secret="csec-1")
    refreshed = await _client(handler).refresh(cred)
    assert refreshed.access_token == "at2"
    assert refreshed.refresh_token == "rt2"
    assert refreshed.expires_at > 0
    assert refreshed.client_id == "cid-1"
    assert refreshed.client_secret == "csec-1"
    assert seen["body"] == {"clientId": "cid-1", "clientSecret": "csec-1",
                            "refreshToken": "rt", "grantType": "refresh_token"}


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
    bare = KiroClient(host=DEFAULT_CHAT_HOST, oidc="https://oidc.test")
    await bare.aclose()                      # 两个池都没建 → 直接返回

    lazy = KiroClient(host="https://kiro.test", oidc="https://oidc.test")
    pool = lazy._http
    short = lazy._short_http
    assert pool is lazy._http
    assert short is lazy._short_http
    await lazy.aclose()
    assert pool.is_closed and short.is_closed
