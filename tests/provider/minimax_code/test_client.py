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
    EP_TOKEN_PLAN_CREDIT,
    MAVIS_ROOT,
    MiniMaxCodeClient,
    _has_today_signin_grant,
    _quota_from_ledger,
    _quota_from_membership,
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


def _catalog(**overrides) -> dict:
    config = {
        "model_order": ["MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"],
        "whitelist": ["MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"],
        "models": {
            "MiniMax-M3": {
                "name": "M3", "tool_call": True, "reasoning": True,
                "limit": {"context": 512000, "output": 128000},
                "modalities": {"input": ["text", "image"]},
                "context_window_options": [512000, 1000000],
            },
            "MiniMax-M3.1-Flash": {
                "name": "M3.1-Flash", "tool_call": True, "reasoning": True,
                "limit": {"context": 512000, "output": 128000},
                "context_window_options": [512000, 1000000],
            },
            "MiniMax-M4": {
                "name": "M4", "tool_call": False, "reasoning": False,
                "limit": {"context": 400000, "output": 128000},
                "context_window_options": [400000, 1000000],
            },
        },
    }
    config.update(overrides)
    return {"providers": [{"providerId": "minimax", "config": config}]}


async def test_fetch_models_prefers_live_catalog():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/get_membership_info"):
            # 没有 model_display → 不过滤模型（本用例只验证目录解析）
            return httpx.Response(200, json={})
        assert request.url.path == "/mavis/api/v1/models"
        assert request.url.params["region"] == "cn"
        assert request.url.params["buildEnv"] == "prod"
        assert request.headers["Authorization"] == "Bearer at"
        return httpx.Response(200, json=_catalog())

    models = await _client(handler).fetch_models(CRED)
    assert [model.id for model in models] == [
        "MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"]
    m4 = models[0]
    assert (m4.name, m4.max_input_tokens, m4.max_output_tokens) == (
        "M4", 1_000_000, 128_000)
    assert m4.supports_tool_call is False
    assert m4.supports_reasoning is False
    # 无 modalities 时能力未知（None），不编造
    assert m4.supports_images is None
    assert models[1].supports_images is None
    assert models[2].supports_images is True


async def test_fetch_models_without_token_skips_authorization():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        return httpx.Response(200, json=_catalog())

    models = await _client(handler).fetch_models(
        MiniMaxCodeCredential(access_token=""))
    assert models[0].id == "MiniMax-M4"


async def test_fetch_models_filters_by_membership_model_display():
    display = {
        "minimax/MiniMax-M4": {"access_state": "upgrade"},
        "minimax/MiniMax-M3.1-Flash": {"access_state": "available"},
        "minimax/MiniMax-M3": {"access_state": "available"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mavis/api/v1/models":
            return httpx.Response(200, json=_catalog())
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"model_display": display})
        return httpx.Response(404)

    models = await _client(handler).fetch_models(CRED)
    assert [model.id for model in models] == ["MiniMax-M3.1-Flash", "MiniMax-M3"]


async def test_fetch_models_keeps_all_when_membership_is_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mavis/api/v1/models":
            return httpx.Response(200, json=_catalog())
        return httpx.Response(500)

    models = await _client(handler).fetch_models(CRED)
    assert [model.id for model in models] == [
        "MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"]


async def test_available_models_shapes_and_fallbacks():
    display = {
        "minimax/MiniMax-M3": {"access_state": "available"},
        "minimax/MiniMax-M4": {"access_state": "upgrade"},
        "junk": "junk",
        "/": {"access_state": "available"},
        "minimax/MiniMax-M2": {"access_state": "available"},
    }

    def build(user_info: dict, membership: dict) -> MiniMaxCodeClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/api/user/info"):
                return httpx.Response(200, json={"data": {"userInfo": user_info}})
            if request.url.path.endswith("/get_membership_info"):
                return httpx.Response(200, json=membership)
            return httpx.Response(404)
        return _client(handler)

    # 没有 account_id：先查 user/info，再查 membership
    allowed = await build({"userID": "u1"}, {"model_display": display}) \
        ._available_models(MiniMaxCodeCredential(access_token="at"))  # noqa: SLF001
    assert allowed == {"minimax-m3", "minimax-m2"}
    # 已有 account_id：不再查 user/info；没有 model_display → 不过滤
    assert await build({"userID": "u1"}, {})._available_models(CRED) is None  # noqa: SLF001
    # 没有 token / 没有账号 id → 不过滤
    assert await build({"userID": "u1"}, {"model_display": display}) \
        ._available_models(MiniMaxCodeCredential(access_token="")) is None  # noqa: SLF001
    assert await build({}, {"model_display": display}) \
        ._available_models(MiniMaxCodeCredential(access_token="at")) is None  # noqa: SLF001


async def test_probe_quota_uses_membership_credits_for_free_account():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={"base_resp": {"status_code": 0}})
        if request.url.path.endswith("/v1/api/user/info"):
            return httpx.Response(200, json={"data": {"userInfo": {"userID": "u1"}}})
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"op_credit_summary": {
                "total_remaining_amount": "799.508",
                "free_remaining_amount": "799.508",
                "purchased_remaining_amount": "0"}})
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"workspaces": []})
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at", account_id="u1"))
    assert quota.probe_failed is False
    assert (quota.remaining, quota.total) == (799.508, 799.508)
    assert quota.packages == [
        {"name": "free", "total": 799.508, "used": 0.0}]


async def test_fetch_models_live_failures_fall_back_to_static():
    # HTTP 错误 → 静态表
    models = await _client(lambda request: httpx.Response(
        500)).fetch_models(CRED)
    assert models[0].id == "MiniMax-M4"

    # 传输异常 → 静态表
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    models = await _client(boom).fetch_models(CRED)
    assert models[0].id == "MiniMax-M4"

    # 200 但不是可读目录 → 静态表
    models = await _client(lambda request: httpx.Response(
        200, content=b"not json")).fetch_models(CRED)
    assert models[0].id == "MiniMax-M4"


async def test_fetch_models_catalog_shape_tolerances():
    from src.provider.minimax_code.client import _models_from_catalog

    # 非列表 providers / 空列表
    assert _models_from_catalog({"providers": "junk"}) == []
    assert _models_from_catalog({"providers": []}) == []
    # 没有 minimax provider 时取第一个对象
    first = {"providerId": "other", "config": {
        "models": {"X": {"name": "X"}}}}
    assert [m.id for m in _models_from_catalog({"providers": [first]})] == ["X"]
    # 非对象条目跳过
    assert _models_from_catalog({"providers": ["junk", {"config": {}}]}) == []
    # config / models 形状不对
    assert _models_from_catalog({"providers": [{"config": "junk"}]}) == []
    assert _models_from_catalog({"providers": [{"config": {"models": []}}]}) == []
    # model_order / whitelist 非列表时按对象键顺序，且不过滤
    catalog = {"providers": [{"providerId": "minimax", "config": {
        "model_order": "junk", "whitelist": "junk",
        "models": {"A": {"name": "A"}, "B": "junk"}}}]}
    assert [m.id for m in _models_from_catalog(catalog)] == ["A"]
    # enabled=false 与不在 whitelist 内的条目被摘掉
    catalog["providers"][0]["config"].update({
        "whitelist": ["A"], "models": {
            "A": {"name": "A", "enabled": False},
            "B": {"name": "B"},
        }})
    assert _models_from_catalog(catalog) == []


def test_model_entry_tolerates_missing_and_bad_limits():
    from src.provider.minimax_code.client import _model_from_catalog_entry

    bare = _model_from_catalog_entry("M", {"name": ""})
    assert (bare.id, bare.name) == ("M", "M")
    assert bare.max_input_tokens is None
    assert bare.max_output_tokens is None
    assert bare.supports_images is None
    assert bare.supports_tool_call is None
    assert bare.supports_reasoning is None

    # limit 非对象、context_window_options 含非法值
    odd = _model_from_catalog_entry("M", {
        "limit": "junk",
        "context_window_options": [None, "x", True, 700],
        "tool_call": "yes", "reasoning": 1,
        "modalities": {"input": "text"},
    })
    assert odd.max_input_tokens == 700
    assert odd.max_output_tokens is None
    assert odd.supports_images is None
    assert odd.supports_tool_call is None
    assert odd.supports_reasoning is None

    # 窗口列表里没有一个合法数字 → 不覆盖 limit 的上下文
    fallback = _model_from_catalog_entry("M", {
        "limit": {"context": 123},
        "context_window_options": [None, "x"],
    })
    assert fallback.max_input_tokens == 123


async def test_stream_chat_requests_adaptive_thinking_for_forced_models():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, content=_anthropic_stream())

    client = _client(handler)
    for model in ("MiniMax-M3.1-Flash", "MiniMax-M4", "MiniMax-M3"):
        [event async for event in client.stream_chat(
            CRED, {"messages": []}, model)]
        assert bodies[-1]["thinking"] == {"type": "adaptive"}
    # 未知/自定义模型不乱加字段
    [event async for event in client.stream_chat(
        CRED, {"messages": []}, "custom-model")]
    assert "thinking" not in bodies[-1]
    # 调用方显式给的对象原样透传
    [event async for event in client.stream_chat(
        CRED, {"messages": [], "thinking": {"type": "disabled"}},
        "MiniMax-M4")]
    assert bodies[-1]["thinking"] == {"type": "disabled"}


async def test_stream_chat_shares_protocol_markers_thinking_and_tool_images():
    """MiniMax 复用 generic.protocol：system/assistant/tool 标记与思考块一致。"""
    marker = {"type": "ephemeral", "ttl": "1h"}
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=_anthropic_stream())

    payload = {"messages": [
        {"role": "system", "content": [
            {"type": "text", "text": "sys", "cache_control": marker}]},
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "mid"},
        {"role": "assistant", "content": "", "reasoning_content": "think",
         "tool_calls": [{"id": "c1", "function": {
             "name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": [
            {"type": "text", "text": "ok", "cache_control": marker},
            {"type": "image_url", "image_url": {"url": "https://x/i.png"},
             "cache_control": marker},
        ]},
    ]}
    [event async for event in _client(handler).stream_chat(
        CRED, payload, "MiniMax-M4")]
    body = seen[0]
    assert body["thinking"] == {"type": "adaptive"}
    assert body["system"] == [
        {"type": "text", "text": "sys", "cache_control": marker}]
    assert [m["role"] for m in body["messages"]] == [
        "user", "system", "assistant", "user"]
    assert body["messages"][1]["content"] == "mid"
    assert body["messages"][2]["content"][0] == {
        "type": "thinking", "thinking": "think", "signature": "coding2api"}
    assert body["messages"][3]["content"][0]["content"] == [
        {"type": "text", "text": "ok", "cache_control": marker},
        {"type": "image", "source": {"type": "url", "url": "https://x/i.png"},
         "cache_control": marker},
    ]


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


def test_quota_from_membership_prefers_credit_summary():
    quota = _quota_from_membership({"op_credit_summary": {
        "total_remaining_amount": "799.508",
        "free_remaining_amount": "749.508",
        "purchased_remaining_amount": "50"}})
    assert quota is not None
    assert (quota.remaining, quota.total) == (799.508, 799.508)
    assert quota.packages == [
        {"name": "free", "total": 749.508, "used": 0.0},
        {"name": "purchased", "total": 50.0, "used": 0.0}]
    # 旧字段兜底（老账号/测试形状）
    assert _quota_from_membership({"total_remains_credit": 12}).remaining == 12.0
    assert _quota_from_membership(
        {"opcredit_balance": "3.5"}).remaining == 3.5
    # 0 是「确实没积分」，不是未知：total=0 会让健康度判已耗尽
    zero = _quota_from_membership({"op_credit_summary": {
        "total_remaining_amount": "0"}})
    assert zero is not None and (zero.remaining, zero.total) == (0.0, 0.0)
    assert _quota_from_membership({}) is None
    assert _quota_from_membership({"op_credit_summary": {
        "total_remaining_amount": "junk"}}) is None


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
            # 先按官方 `{}` 查会员/积分；没有 group id 时 `_group_id` 再按
            # workspace 查一次（带 workspace_id）补 group id。
            if b"workspace_id" in request.content:
                return httpx.Response(200, json={"op_group_id": "g1"})
            return httpx.Response(200, json={"op_credit_summary": {
                "total_remaining_amount": "75"}})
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
    # 先试现行额度路径（token_plan_credit），没有 key 才走 user/info → 会员
    assert calls[0].endswith(EP_TOKEN_PLAN_CREDIT)
    assert (calls.index("/v1/api/user/info")
            < calls.index("/matrix/api/v1/commerce/get_membership_info"))
    assert ("/matrix/api/v1/user/get_user_extra_info"
            in calls)
    # 已有 account_id 且带 real_user_id 时不再查 user/info
    calls.clear()
    quota2 = await client.probe_quota(MiniMaxCodeCredential(
        access_token="at", account_id="u9", real_user_id="123456789"))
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
            assert request.headers["User-Agent"].startswith("MiniMaxAgent Mozilla/5.0")
            assert request.headers["X-Mavis-Desktop-Channel"] == "desktop"
            return httpx.Response(200, json={"data": {"scene": 2, "days": []}})
        if request.url.path == EP_SIGNIN_CLAIM:
            assert request.method == "POST"
            assert request.headers["User-Agent"].startswith("MiniMaxAgent Mozilla/5.0")
            assert request.headers["X-Mavis-Desktop-Channel"] == "desktop"
            assert request.url.params["desktop_version"] == "3.1.27"
            assert request.url.params["client"] == "desktop"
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


async def test_checkin_verifies_ledger_and_rejects_synthetic_success():
    """claim_result=1 但账本没有今天的入账 → 不报成功（issue #364）。"""
    now_ms = 1_700_000_000_000

    def ledger(body):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == EP_SIGNIN_CLAIM:
                return httpx.Response(200, json={"data": {
                    "claim_result": 1, "points": 400}})
            if request.url.path == "/minimax-cloud/api/v1/credit/details":
                assert request.headers["User-Agent"].startswith("MiniMaxAgent Mozilla/5.0")
                return (httpx.Response(404) if body is None
                        else httpx.Response(200, json=body))
            return httpx.Response(404)
        return handler

    cred = MiniMaxCodeCredential(access_token="at", account_id="u1",
                                 real_user_id="123456789")
    granted = {"credit_type": 2, "granted_amount": "400.00",
               "remaining_amount": "400.00", "granted_at_ms": now_ms}
    ok = await _client(ledger({"data": {"total_count": 1, "details": [granted]}}),
                       now_ms=lambda: now_ms).checkin(cred)
    assert ok.ok is True and ok.credit == 400.0 and not ok.already_checked_in

    synthetic = await _client(ledger({"data": {"total_count": 0, "details": []}}),
                              now_ms=lambda: now_ms).checkin(cred)
    assert synthetic.ok is False and synthetic.credit is None
    assert not synthetic.already_checked_in and "未入账" in synthetic.message

    unreadable = await _client(ledger(None), now_ms=lambda: now_ms).checkin(cred)
    assert unreadable.ok is True and unreadable.credit is None
    assert "未能复核" in unreadable.message

    def already(body):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == EP_SIGNIN_CLAIM:
                return httpx.Response(200, json={"data": {
                    "claim_result": 2, "points": 400}})
            if request.url.path == "/minimax-cloud/api/v1/credit/details":
                return httpx.Response(200, json=body)
            return httpx.Response(404)
        return handler

    false_already = await _client(already({"total_count": 0}),
                                  now_ms=lambda: now_ms).checkin(cred)
    assert false_already.ok is False and "今日已签" in false_already.message
    true_already = await _client(already({"details": [granted]}),
                                 now_ms=lambda: now_ms).checkin(cred)
    assert true_already.ok is True and true_already.already_checked_in is True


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
    # 2026-12-30 起网关只认 client=desktop；mcode 会拿到合成成功回执。
    assert gateway_query["client"] == "desktop"
    headers = mm_client._attribution_headers(
        "", "{}", now,
        mm_client._path_with_query("/minimax-cloud/api/v1/signin/status",
                                   gateway_query))
    assert headers == {
        "yy": "b25f500a571dc573bcf403c12a9faa78",
        "x-timestamp": "1796771889",
        "x-signature": "6561f4e4c8a6e3452663e951040dee40",
    }


def test_quota_from_ledger_builds_balance_and_expiry_ladder():
    quota = _quota_from_ledger({"details": [
        {"granted_amount": "400.00", "remaining_amount": "399.51",
         "expire_at_ms": 1_799_251_200_000},
        {"granted_amount": "400.00", "remaining_amount": "400.00",
         "expire_at_ms": 1_799_337_600_000},
        "junk",
        {"remaining_amount": "junk"},
        {"granted_amount": "400.00", "remaining_amount": "0.00",
         "expire_at_ms": 1_799_000_000_000},
    ]})
    assert quota is not None
    assert quota.remaining == 799.51
    assert quota.total == 799.51
    # 到期升序；已用完的那笔不进阶梯（避免虚增「即将到期」）
    assert quota.expiry_ladder == [(1_799_251_200, 399.51),
                                   (1_799_337_600, 400.0)]
    assert quota.cycle_end == 1_799_251_200
    assert [package["total"] for package in quota.packages] == [400.0, 400.0, 400.0]
    assert quota.probe_failed is False


def test_quota_from_ledger_distinguishes_empty_ledger_from_failure():
    # 上游明确回 total_count=0：这个账号确实没有积分（不是读取失败）
    empty = _quota_from_ledger({"total_count": 0})
    assert empty is not None
    assert (empty.remaining, empty.total) == (0.0, 0.0)
    assert empty.expiry_ladder is None
    assert empty.packages is None
    # 形状不可读 → 未知
    assert _quota_from_ledger({}) is None
    assert _quota_from_ledger({"details": "junk"}) is None
    # issue #364 的真实响应包在 data 里：两种形状都要能读。
    wrapped = _quota_from_ledger({"data": {"total_count": 1, "details": [
        {"granted_amount": "400.00", "remaining_amount": "400.00",
         "expire_at_ms": 1_799_337_600_000}]}})
    assert wrapped is not None and wrapped.remaining == 400.0
    assert _quota_from_ledger({"data": {"total_count": 0}}) is not None


def test_has_today_signin_grant_recognizes_only_todays_credit():
    """账本复核：只认北京时间的签到发放；读不到= None，可读但无= False。"""
    now = 1_700_000_000_000
    today_grant = {"credit_type": 2, "granted_amount": "400.00",
                   "remaining_amount": "400.00", "granted_at_ms": now}
    old_grant = {"credit_type": 2, "granted_amount": "400.00",
                 "remaining_amount": "400.00", "granted_at_ms": now - 3 * 86400_000}
    assert _has_today_signin_grant(None, now) is None
    assert _has_today_signin_grant({"total_count": 0}, now) is False
    assert _has_today_signin_grant({}, now) is None
    assert _has_today_signin_grant({"details": "junk"}, now) is None
    assert _has_today_signin_grant({"data": {"total_count": 0}}, now) is False
    assert _has_today_signin_grant({"details": [today_grant]}, now) is True
    assert _has_today_signin_grant({"data": {"details": [today_grant]}}, now) is True
    # 非签到赠额 / 过去入账 / 非正发放 / 脏条目都不算今天签到
    assert _has_today_signin_grant({"details": [
        {**today_grant, "credit_type": 1}]}, now) is False
    assert _has_today_signin_grant({"details": [old_grant]}, now) is False
    assert _has_today_signin_grant({"details": [
        {"credit_type": 2, "granted_amount": "0", "granted_at_ms": now}]}, now) is False
    assert _has_today_signin_grant({"details": [
        {"credit_type": 2, "granted_amount": "400", "granted_at_ms": 0}]}, now) is False
    assert _has_today_signin_grant({"details": ["junk", today_grant]}, now) is True


async def test_credit_ledger_uses_real_user_id_and_degrades_on_failure():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/api/user/info":
            return httpx.Response(200, json={"data": {"userInfo": {
                "userID": "short", "realUserID": "123456789"}}})
        assert request.url.path == "/minimax-cloud/api/v1/credit/details"
        seen.append(request.url.params.get("user_id", ""))
        return httpx.Response(200, json={"details": [
            {"granted_amount": "400.00", "remaining_amount": "400.00",
             "expire_at_ms": 1_799_337_600_000}]})

    client = _client(handler)
    quota = await client._credit_ledger(   # noqa: SLF001
        MiniMaxCodeCredential(access_token="at"), 1)
    assert quota is not None and quota.remaining == 400.0
    # 没有 real_user_id 时现查一次 user/info，把数字 id 填进 query
    assert seen == ["123456789"]

    async def ledger_for(kwargs, status=200, body=None, boom=False):
        def h(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/api/user/info":
                return httpx.Response(200, json={})
            if boom:
                raise httpx.ConnectError("down")
            return httpx.Response(status, json=body or {})
        return await _client(h)._credit_ledger(   # noqa: SLF001
            MiniMaxCodeCredential(access_token="at", **kwargs), 1)

    assert await ledger_for({}, status=500) is None
    assert await ledger_for({}, body={"base_resp": {"status_code": 7}}) is None
    assert await ledger_for({}, boom=True) is None
    assert await ledger_for({"real_user_id": "1"}, body={"total_count": 0}) is not None


async def test_probe_quota_prefers_credit_ledger_over_membership_summary():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={"base_resp": {"status_code": 0}})
        if request.url.path == "/minimax-cloud/api/v1/credit/details":
            return httpx.Response(200, json={"details": [
                {"granted_amount": "400.00", "remaining_amount": "250.00",
                 "expire_at_ms": 1_799_337_600_000}]})
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at", account_id="u1",
                              real_user_id="123456789"))
    assert quota.probe_failed is False
    assert quota.remaining == 250.0
    assert quota.expiry_ladder == [(1_799_337_600, 250.0)]
    # 账本已经给出结论，就不再打会员接口
    assert "/matrix/api/v1/commerce/get_membership_info" not in calls
