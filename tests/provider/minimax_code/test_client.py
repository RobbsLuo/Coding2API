"""MiniMax Code 客户端：聊天流、刷新、模型表、额度两跳、签到、签名头。"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

import httpx
import pytest

from src.provider.base import (
    ErrKind,
    EventKind,
    UpstreamHTTPError,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from src.provider.minimax_code.client import (
    EP_MESSAGES,
    EP_REMAINS,
    EP_SIGNIN_CLAIM,
    EP_SIGNIN_STATUS,
    EP_TOKEN,
    MAVIS_ROOT,
    MiniMaxCodeClient,
    _quota_from_remains,
    chat_headers,
)
from src.provider.minimax_code.client import (
    UpstreamHTTPError as MMUpstreamError,
)
from src.provider.minimax_code.credential import MiniMaxCodeCredential
from tests.provider.minimax_code._support import client as _client

CRED = MiniMaxCodeCredential(access_token="at", account_id="u1")


def _anthropic_stream(text: str = "hi") -> bytes:
    frames = [
        ("message_start", {"type": "message_start",
                           "message": {"usage": {"input_tokens": 3}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 2}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return b"".join(
        f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
        for kind, payload in frames)


def test_mavis_hosts_by_region():
    assert MiniMaxCodeClient(region="cn").mavis == "https://agent.minimax.cn"
    assert MiniMaxCodeClient(region="en").mavis == "https://agent.minimax.io"
    # 非法 region 回落 cn，避免把 token 发往不存在的主机
    assert MiniMaxCodeClient(region="jp").region == "cn"


def test_chat_headers_carry_mavis_and_anthropic():
    headers = chat_headers(CRED, session_id="s1")
    assert headers["Authorization"] == "Bearer at"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["X-Mavis-Session-Id"] == "s1"
    assert headers["X-Mavis-Agent-Id"] == "main"
    assert "X-Mavis-Timezone-Offset" in headers
    # 缺 session 时不发该头（上游会当成新会话）
    assert "X-Mavis-Session-Id" not in chat_headers(CRED)


async def test_stream_chat_translates_anthropic_frames():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{MAVIS_ROOT}{EP_MESSAGES}"
        assert request.headers["Authorization"] == "Bearer at"
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["model"] == "MiniMax-M4"
        return httpx.Response(200, content=_anthropic_stream("hey"))

    client = _client(handler)
    events = [event async for event in
              client.stream_chat(CRED, {"messages": [{"role": "user",
                                                     "content": "x"}]},
                                "MiniMax-M4")]
    kinds = [event.kind for event in events]
    assert EventKind.CONTENT in kinds
    assert EventKind.FINISH in kinds
    assert any(event.content == "hey" for event in events
               if event.kind is EventKind.CONTENT)


async def test_stream_chat_raises_classified_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, content=b"slow down")

    client = _client(handler)
    with pytest.raises(UpstreamHTTPError) as info:
        [event async for event in client.stream_chat(CRED, {"messages": []}, "m")]
    assert info.value.kind() is ErrKind.SOFT


async def test_refresh_rotates_token_and_rejects_dead_grant():
    seen: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        seen.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"access_token": "at2",
                                         "refresh_token": "rt2",
                                         "expires_in": 60})

    client = _client(handler)
    refreshed = await client.refresh(
        MiniMaxCodeCredential(access_token="at1", refresh_token="rt1"))
    assert refreshed.access_token == "at2"
    assert refreshed.refresh_token == "rt2"
    assert seen[0]["grant_type"] == ["refresh_token"]
    assert seen[0]["audience"] == ["agent-backend"]

    def dead(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    with pytest.raises(UpstreamReloginRequired):
        await _client(dead).refresh(
            MiniMaxCodeCredential(access_token="at", refresh_token="rt"))


async def test_refresh_http_error_and_missing_token():
    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"nope")

    with pytest.raises(MMUpstreamError):
        await _client(boom).refresh(
            MiniMaxCodeCredential(access_token="at", refresh_token="rt"))

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"refresh_token": "rt2"})

    with pytest.raises(UpstreamProtocolViolation, match="missing access_token"):
        await _client(empty).refresh(
            MiniMaxCodeCredential(access_token="at", refresh_token="rt"))


async def test_fetch_models_uses_static_table_and_override():
    client = _client(lambda request: httpx.Response(500))
    defaults = await client.fetch_models(CRED)
    assert defaults[0].id == "MiniMax-M4"
    assert defaults[0].supports_tool_call is True

    custom = await client.fetch_models(CRED, (("X-1", "X One", 1000, 100),))
    assert [(m.id, m.name, m.max_input_tokens) for m in custom] == [
        ("X-1", "X One", 1000)]


def test_quota_from_remains_sums_windows_and_reports_unknown():
    body = {"data": {"windows": [
        {"name": "5h", "total": 100, "used": 40, "reset_time": 200},
        {"name": "week", "total": 300, "used": 100, "reset_time": 100},
        {"name": "junk"},
    ]}}
    quota = _quota_from_remains(body)
    assert quota.remaining == 260.0
    assert quota.total == 400.0
    assert quota.cycle_end == 100
    assert [p["name"] for p in quota.packages or []] == ["5h", "week"]

    for broken in ({}, {"data": {}}, {"data": {"windows": []}},
                   {"data": {"windows": [{"total": 0, "used": 0}]}}):
        assert _quota_from_remains(broken).probe_failed is True


async def test_probe_quota_walks_user_extra_and_membership():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/v1/api/user/info"):
            return httpx.Response(200, json={"real_user_id": "u9"})
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"data": {"workspaces": [
                {"id": "ws-personal", "workspace_type": "personal"}]}})
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"data": {"group_id": "g1"}})
        if request.url.path == EP_REMAINS:
            return httpx.Response(200, json={"data": {"windows": [
                {"name": "week", "total": 100, "used": 25}]}})
        return httpx.Response(404)

    client = _client(handler)
    quota = await client.probe_quota(MiniMaxCodeCredential(access_token="at"))
    assert quota.probe_failed is False
    assert quota.remaining == 75.0
    assert calls[0].endswith("/v1/api/user/info")
    # 已有 account_id 时不需要再查 user/info
    calls.clear()
    quota2 = await client.probe_quota(MiniMaxCodeCredential(
        access_token="at", account_id="u9"))
    assert "/v1/api/user/info" not in " ".join(calls)
    assert quota2.probe_failed is False


async def test_probe_quota_degrades_to_unknown_on_any_hop_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"down")

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at", account_id="u1"))
    assert quota.probe_failed is True


async def test_probe_quota_unknown_without_group_id():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"data": {"workspaces": []}})
        return httpx.Response(200, json={})

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at", account_id="u1"))
    assert quota.probe_failed is True


async def test_checkin_status_and_claim():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_SIGNIN_STATUS:
            assert request.method == "GET"
            assert request.headers["Authorization"] == "Bearer at"
            assert "yy" in request.headers and "x-signature" in request.headers
            return httpx.Response(200, json={"data": {"scene": 2, "days": []}})
        if request.url.path == EP_SIGNIN_CLAIM:
            assert request.method == "POST"
            return httpx.Response(200, json={"data": {
                "claim_result": 2, "points": 400}})
        return httpx.Response(404)

    client = _client(handler)
    status = await client.checkin_status(CRED)
    assert status["scene"] == 2

    result = await client.checkin(CRED)
    assert result.ok is True
    assert result.already_checked_in is True
    assert result.credit == 400.0


async def test_checkin_maps_business_error_and_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"base_resp": {"status_code": 7}})

    with pytest.raises(UpstreamProtocolViolation, match="business error 7"):
        await _client(handler).checkin(CRED)

    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b"expired")

    with pytest.raises(MMUpstreamError):
        await _client(boom).checkin(CRED)


async def test_checkin_status_tolerates_non_json():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    assert await _client(handler).checkin_status(CRED) == {}


async def test_checkin_rejects_response_without_data():
    """形状异常不能当「已签到」：否则任务封账到当天，用户当天再也签不了。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    with pytest.raises(UpstreamProtocolViolation, match="missing data"):
        await _client(handler).checkin(CRED)


async def test_personal_workspace_fallbacks():
    texts = [
        ({"data": {"workspaces": [{"id": "w", "type": "0"}]}}, "w"),
        ({"data": {"workspaces": [{"workspace_id": "w2"}]}}, "w2"),
        ({"data": {"workspaces": [{"id": "a"}, {"id": "b"}]}}, ""),
        ({"data": {}}, ""),
    ]
    from src.provider.minimax_code.client import _personal_workspace_id
    for body, expected in texts:
        assert _personal_workspace_id(body) == expected


async def test_group_id_variants():
    from src.provider.minimax_code.client import _group_id_from

    assert _group_id_from({"data": {"opGroupId": "g"}}) == "g"
    assert _group_id_from({"membership": {"groupId": "g2"}}) == "g2"
    assert _group_id_from({}) == ""

