"""MiniMaxCodeProvider 委托：分类、模型表、额度、签到、会话 id、预刷新。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import (
    CheckinResult,
    ErrKind,
    EventKind,
    Quota,
    UpstreamHTTPError,
    UpstreamProtocolViolation,
)
from src.provider.minimax_code import MiniMaxCodeProvider, _session_id
from src.provider.minimax_code.client import (
    EP_REMAINS,
    MiniMaxCodeClient,
)
from src.provider.minimax_code.credential import MiniMaxCodeCredential
from tests.provider.minimax_code._support import client as _client


def test_default_id_and_client():
    provider = MiniMaxCodeProvider()
    assert provider.id == "minimax_code"
    assert provider.supports_embeddings is False
    assert provider.client.mavis == "https://agent.minimax.cn"
    assert provider.client.oauth == "https://account.minimax.cn"


def test_import_credential_and_credential_from():
    provider = MiniMaxCodeProvider()
    assert provider.import_credential({"access_token": " at "}) == {
        "access_token": "at", "region": "cn"}
    assert isinstance(provider.credential_from({"access_token": "at"}),
                      MiniMaxCodeCredential)


def test_classify_delegates_to_events():
    provider = MiniMaxCodeProvider()
    assert provider.classify(401, b"") is ErrKind.DEAD
    assert provider.classify(402, b"") is ErrKind.CREDIT
    assert provider.classify(429, b"") is ErrKind.SOFT
    assert provider.classify(400, b"") is ErrKind.INVALID
    assert provider.classify(500, b"") is ErrKind.OTHER


def test_login_identity_and_checkin_scope():
    provider = MiniMaxCodeProvider()
    assert provider.login_identity({"account_id": "u1"}) == "u1"
    assert provider.login_identity({"account": "a@b.c"}) == "a@b.c"
    assert provider.checkin_scope({"account_id": "u1"}) == "mm-u1"


async def test_refresh_without_token_is_noop():
    provider = MiniMaxCodeProvider()
    data = {"access_token": "at"}
    assert await provider.refresh(data) is data


async def test_refresh_keeps_extra_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "at2",
                                         "refresh_token": "rt2", "expires_in": 60})

    provider = MiniMaxCodeProvider(client=_client(handler))
    data = {"access_token": "at1", "refresh_token": "rt1", "custom": "keep"}
    refreshed = await provider.refresh(data)
    assert refreshed["access_token"] == "at2"
    assert refreshed["refresh_token"] == "rt2"
    assert refreshed["custom"] == "keep"


async def test_probe_quota_without_token_is_unknown():
    provider = MiniMaxCodeProvider()
    assert (await provider.probe_quota({})).probe_failed is True


async def test_list_models_requires_token_and_honors_override():
    provider = MiniMaxCodeProvider()
    with pytest.raises(UpstreamProtocolViolation, match="missing access_token"):
        await provider.list_models({})

    provider = MiniMaxCodeProvider(models=(("A", "A", 1, 1),))
    models = await provider.list_models({"access_token": "at"})
    assert [m.id for m in models] == ["A"]


async def test_stream_chat_requires_token_and_delegates():
    provider = MiniMaxCodeProvider()
    with pytest.raises(UpstreamProtocolViolation, match="missing access_token"):
        [event async for event in provider.stream_chat({}, {"messages": []}, "m")]

    def handler(request: httpx.Request) -> httpx.Response:
        # 会话 id 由 provider 派生并透传成 X-Mavis-Session-Id
        assert request.headers["X-Mavis-Session-Id"].startswith("mavis-")
        body = (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n'
            b'event: content_block_start\n'
            b'data: {"type":"content_block_start","index":0,'
            b'"content_block":{"type":"text","text":""}}\n\n'
            b'event: content_block_delta\n'
            b'data: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"text_delta","text":"ok"}}\n\n'
            b'event: message_stop\n'
            b'data: {"type":"message_stop"}\n\n'
        )
        return httpx.Response(200, content=body)

    provider = MiniMaxCodeProvider(client=_client(handler))
    events = [event async for event in provider.stream_chat(
        {"access_token": "at"}, {"messages": [{"role": "user", "content": "hi"}]}, "m")]
    assert any(e.kind is EventKind.CONTENT and e.content == "ok" for e in events)


async def test_checkin_handles_missing_token_and_errors():
    provider = MiniMaxCodeProvider()
    result = await provider.checkin({})
    assert isinstance(result, CheckinResult)
    assert result.ok is False and "access_token" in result.message

    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b"expired")

    provider = MiniMaxCodeProvider(client=_client(unauthorized))
    result = await provider.checkin({"access_token": "at"})
    assert result.ok is False
    assert "重新登录" in result.message
    # 状态查询同口径：失败返回空 dict 而不是抛
    assert await provider.checkin_status({"access_token": "at"}) == {}

    def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    provider = MiniMaxCodeProvider(client=_client(server_error))
    result = await provider.checkin({"access_token": "at"})
    assert "HTTP 500" in result.message

    def garbage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>")

    provider = MiniMaxCodeProvider(client=_client(garbage))
    result = await provider.checkin({"access_token": "at"})
    assert result.message == "签到响应格式异常"


async def test_checkin_status_without_token_is_empty():
    provider = MiniMaxCodeProvider()
    assert await provider.checkin_status({}) == {}


async def test_checkin_generic_exception_text():
    class Boom(MiniMaxCodeClient):
        async def checkin(self, credential):  # pragma: no cover - 替换实现
            raise RuntimeError("unexpected")

    provider = MiniMaxCodeProvider(client=Boom())
    result = await provider.checkin({"access_token": "at"})
    assert result.ok is False and result.message == "签到失败"


def test_session_id_prefers_explicit_key_then_hash():
    explicit = _session_id({"model": "m", "metadata": {"session_id": "abc"}})
    assert "abc" in explicit
    derived_a = _session_id({"messages": [{"role": "user", "content": "x"}]})
    derived_b = _session_id({"messages": [{"role": "user", "content": "x"}]})
    assert derived_a == derived_b
    assert derived_a.startswith("mavis-")
    # 只有 model 没有 messages 也能派生
    assert _session_id({"model": "m"}).startswith("mavis-")


async def test_aclose_releases_client():
    provider = MiniMaxCodeProvider(client=_client(lambda r: httpx.Response(200)))
    await provider.aclose()


async def test_checkin_real_business_error_message():
    """业务码非 0 时由 client 抛协议违规，provider 转成可读文案。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"base_resp": {"status_code": 9}})

    provider = MiniMaxCodeProvider(client=_client(handler))
    result = await provider.checkin({"access_token": "at"})
    assert result.ok is False and result.message == "签到响应格式异常"


async def test_probe_quota_and_remains_endpoint_used():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == EP_REMAINS:
            return httpx.Response(200, json={"data": {"model_remains": [
                {"model_name": "general",
                 "current_interval_remaining_percent": 50,
                 "current_interval_status": 1}]}})
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"data": {"workspaces": [
                {"workspace_id": "w", "workspace_type": 0}]}})
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"data": {"op_group_id": "g"}})
        return httpx.Response(404)

    provider = MiniMaxCodeProvider(client=_client(handler))
    quota = await provider.probe_quota({"access_token": "at", "account_id": "u1"})
    assert isinstance(quota, Quota)
    assert quota.remaining == 50.0
    assert EP_REMAINS in seen


async def test_probe_quota_survives_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"nope")

    provider = MiniMaxCodeProvider(client=_client(handler))
    quota = await provider.probe_quota({"access_token": "at", "account_id": "u1"})
    assert quota.probe_failed is True


async def test_upstream_error_kind_is_wired():
    """客户端抛的异常带分类（executor 依赖 kind() 决定冷却）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, content=b"no credit")

    provider = MiniMaxCodeProvider(client=_client(handler))
    with pytest.raises(UpstreamHTTPError) as info:
        [event async for event in provider.stream_chat(
            {"access_token": "at"}, {"messages": []}, "m")]
    assert info.value.kind() is ErrKind.CREDIT
