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


def test_quota_from_remains_reads_percent_windows():
    """真实响应是 `model_remains[]` 的百分比口径（上游 `readQuotaWindow`）。"""
    body = {"data": {"model_remains": [
        {"model_name": "general",
         "current_interval_remaining_percent": 80,
         "current_interval_status": 1,
         "end_time": 1_700_000_000_000,
         "current_weekly_remaining_percent": 40,
         "current_weekly_status": 1,
         "weekly_end_time": 1_700_100_000_000},
        {"model_name": "video-01", "current_interval_total_count": 10},
    ]}}
    quota = _quota_from_remains(body)
    assert quota.probe_failed is False
    # 取最紧的窗口（周窗 40%）当整体额度
    assert quota.remaining == 40.0
    assert quota.total == 100.0
    # 到期取最早的那个（毫秒时间戳原样保留，与上游一致）
    assert quota.cycle_end == 1_700_000_000_000
    assert [p["name"] for p in quota.packages or []] == ["5h", "week"]


def test_quota_from_remains_supports_legacy_count_and_unlimited():
    """老协议 `usage_count` 表示**剩余量**；`status == 3` 表示不限量。"""
    legacy = {"data": {"model_remains": [
        {"model_name": "general",
         "current_interval_total_count": 100,
         "current_interval_usage_count": 25,
         "current_interval_status": 1}]}}
    assert _quota_from_remains(legacy).remaining == 25.0

    unlimited = {"data": {"model_remains": [
        {"model_name": "general", "current_interval_status": 3}]}}
    assert _quota_from_remains(unlimited).remaining == 100.0


def test_quota_from_remains_reports_unknown_on_broken_shapes():
    for broken in ({}, {"data": {}}, {"data": {"model_remains": []}},
                   {"data": {"model_remains": ["junk"]}},
                   {"data": {"model_remains": [{"model_name": "general"}]}},
                   {"data": {"model_remains": [
                       {"model_name": "video-01",
                        "current_interval_remaining_percent": 50}]}},
                   # total 为 0 时老协议无口径 → 未知
                   {"data": {"model_remains": [
                       {"model_name": "general",
                        "current_interval_total_count": 0,
                        "current_interval_usage_count": 0}]}}):
        assert _quota_from_remains(broken).probe_failed is True


async def test_probe_quota_walks_user_extra_and_membership():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/v1/api/user/info"):
            return httpx.Response(200, json={"real_user_id": "u9"})
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"data": {"workspaces": [
                {"workspace_id": "ws-personal", "workspace_type": 0}]}})
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"data": {"op_group_id": "g1"}})
        if request.url.path == EP_REMAINS:
            return httpx.Response(200, json={"data": {"model_remains": [
                {"model_name": "general",
                 "current_interval_remaining_percent": 75,
                 "current_interval_status": 1}]}})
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
        ({"data": {"workspaces": [{"id": "w", "workspace_type": 0}]}}, "w"),
        ({"data": {"workspaces": [{"workspace_id": "w2", "workspace_type": 0}]}},
         "w2"),
        # 多个非个人空间 → 不猜（取错会把别人组的额度当成自己的）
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



def test_query_order_and_signature_match_upstream_vectors(monkeypatch):
    """签名向量的回归锁。

    `yy` 摘的是 `pathname?query` **原文**，参数换序就会与服务端重算的值错开，
    表现为「token 明明有效却一律 401」。下面两组期望值是用上游
    `matrix-account-client.ts::buildUrl/postMatrixJson` 与
    `public-gateway.ts::createPublicGatewayRequest` 在同一输入下算出来的。

    `os_name` 与 `timezone_offset` 是平台相关的（CI 是 linux/UTC，开发机常是
    darwin/+08:00），故显式钉死，否则期望向量只能在一种机器上成立。
    """
    from src.provider.minimax_code import client as mm_client

    monkeypatch.setattr(mm_client.sys, "platform", "darwin")
    monkeypatch.setattr(mm_client.time, "timezone", -28800)
    monkeypatch.setattr(mm_client.time, "daylight", 0)

    now = 1_796_771_889_123

    matrix_query = mm_client._matrix_query("cn", "u1", now)
    assert list(matrix_query)[:4] == ["device_platform", "biz_id", "app_id",
                                      "version_code"]
    assert matrix_query["device_platform"] == "mcode"
    assert "is_desktop" not in matrix_query
    headers = mm_client._attribution_headers(
        "{}", "{}", now,
        mm_client._path_with_query("/matrix/api/v1/user/get_user_extra_info",
                                   matrix_query))
    assert headers == {
        "yy": "87c54f7c618b2de37896f21bce8a1aaf",
        "x-timestamp": "1796771889",
        "x-signature": "5f1556314807358d970300ceee252c7e",
    }

    gateway_query = mm_client._gateway_query("cn", "u1", now)
    assert gateway_query["device_platform"] == "web"
    assert gateway_query["is_desktop"] == "1"
    assert gateway_query["desktop_version"] == mm_client.DESKTOP_VERSION
    headers = mm_client._attribution_headers(
        "", "{}", now,
        mm_client._path_with_query("/minimax-cloud/api/v1/signin/status",
                                   gateway_query))
    assert headers == {
        "yy": "0dcf7e176b0b833d84b0c667568b6b1a",
        "x-timestamp": "1796771889",
        "x-signature": "6561f4e4c8a6e3452663e951040dee40",
    }
