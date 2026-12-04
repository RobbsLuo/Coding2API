"""Copilot 客户端：短期 token 预刷新、聊天流、模型表、额度与分类。"""

from __future__ import annotations

import json

import httpx

from src.provider.base import ErrKind, EventKind
from src.provider.copilot import events as copilot_events
from src.provider.copilot.client import (
    EP_CHAT,
    EP_MODELS,
    EP_TOKEN,
    EP_USER,
    CopilotClient,
    UpstreamHTTPError,
    _model_from_item,
    _num,
    _quota_snapshot,
    _servable_chat,
    chat_headers,
    github_headers,
    prepare_body,
)
from src.provider.copilot.credential import CopilotCredential
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_text_done as _sse
from tests.provider.copilot._support import client as _client


def test_prepare_body_forces_stream_and_deepcopies_messages():
    messages = [{"role": "developer", "content": "hi"}]
    body = prepare_body({"messages": messages, "stream": False, "temperature": 0.5},
                        "gpt-4o")
    assert body["stream"] is True
    assert body["model"] == "gpt-4o"
    assert body["temperature"] == 0.5
    # developer → system 归一（上游只认 system）
    assert body["messages"][0]["role"] == "system"
    body["messages"][0]["content"] = "changed"
    assert messages[0]["content"] == "hi"


def test_headers_carry_token_and_plugin_disguise():
    chat = chat_headers("cp")
    assert chat["Authorization"] == "Bearer cp"
    assert chat["Copilot-Integration-Id"]
    assert chat["Editor-Version"]
    gh = github_headers("gho")
    assert gh["Authorization"] == "Bearer gho"
    assert gh["Accept"] == "application/json"


async def test_exchange_returns_credential_with_expiry():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        assert request.headers["authorization"] == "Bearer gho"
        return httpx.Response(200, json={"token": "cp1", "expires_at": 1_700_000_000})

    credential = await _client(handler).exchange("gho", username="octocat")
    assert credential.copilot_token == "cp1"
    assert credential.expires_at == 1_700_000_000
    assert credential.username == "octocat"


async def test_exchange_rejects_malformed_responses():
    for payload, message in (
        (["not", "an", "object"], "not an object"),
        ({"expires_at": 1}, "missing token"),
    ):
        def handler(request: httpx.Request, payload=payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        try:
            await _client(handler).exchange("gho")
        except Exception as error:  # noqa: BLE001 - 断言类型与文案
            assert "UpstreamProtocolViolation" in type(error).__name__
            assert message in str(error)
        else:  # pragma: no cover - 失败即说明没抛
            raise AssertionError("expected UpstreamProtocolViolation")


async def test_exchange_propagates_http_error_with_classification():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "bad credentials"})

    try:
        await _client(handler).exchange("gho")
    except UpstreamHTTPError as error:
        assert error.status == 401
        assert error.kind() is ErrKind.DEAD
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")


async def test_ensure_token_reuses_valid_and_refreshes_expired():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"token": "fresh", "expires_at": 9_999_999_999})

    client = _client(handler)
    valid = CopilotCredential(github_token="gho", copilot_token="cp",
                              expires_at=9_999_999_999)
    assert await client.ensure_token(valid) is valid
    assert calls == []

    expired = CopilotCredential(github_token="gho", copilot_token="cp", expires_at=1)
    refreshed = await client.ensure_token(expired)
    assert refreshed.copilot_token == "fresh"
    assert calls == [EP_TOKEN]

    # 没有 GitHub token：换不出来，原样返回（上游 401 → DEAD）
    manual = CopilotCredential(copilot_token="cp", expires_at=1)
    assert await client.ensure_token(manual) is manual


async def test_stream_chat_yields_events_and_sends_headers():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_CHAT
        seen["auth"] = request.headers["authorization"]
        body = json.loads(request.content)
        assert body["stream"] is True
        return httpx.Response(200, text=_sse(
            chunk({"content": "hi"}),
            chunk({}, finish="stop", usage={"prompt_tokens": 3, "completion_tokens": 1})))

    credential = CopilotCredential(github_token="gho", copilot_token="cp",
                                   expires_at=9_999_999_999)
    events = [event async for event in _client(handler).stream_chat(
        credential, {"messages": [{"role": "user", "content": "hi"}]}, "gpt-4o")]
    assert seen["auth"] == "Bearer cp"
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE,
                                        EventKind.FINISH]
    assert events[0].content == "hi"


async def test_stream_chat_retries_once_after_401_with_new_token():
    tokens: list[str] = []
    refreshed: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN:
            refreshed.append(True)
            return httpx.Response(200, json={"token": "cp2", "expires_at": 9_999_999_999})
        tokens.append(request.headers["authorization"])
        if len(tokens) == 1:
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, text=_sse(chunk({"content": "ok"})))

    credential = CopilotCredential(github_token="gho", copilot_token="cp1",
                                   expires_at=9_999_999_999)
    events = [event async for event in _client(handler).stream_chat(
        credential, {"messages": []}, "gpt-4o")]
    assert refreshed == [True]
    assert tokens == ["Bearer cp1", "Bearer cp2"]
    assert events[0].content == "ok"


async def test_stream_chat_does_not_retry_without_github_token():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "expired"})

    credential = CopilotCredential(copilot_token="cp", expires_at=9_999_999_999)
    try:
        [event async for event in _client(handler).stream_chat(
            credential, {"messages": []}, "gpt-4o")]
    except UpstreamHTTPError as error:
        assert error.status == 401
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")
    assert calls == [EP_CHAT]


async def test_stream_chat_gives_up_after_second_401():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"token": "cp2", "expires_at": 9_999_999_999})
        return httpx.Response(401, json={"error": "expired"})

    credential = CopilotCredential(github_token="gho", copilot_token="cp1",
                                   expires_at=9_999_999_999)
    try:
        [event async for event in _client(handler).stream_chat(
            credential, {"messages": []}, "gpt-4o")]
    except UpstreamHTTPError as error:
        assert error.status == 401
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")
    assert calls == [EP_CHAT, EP_TOKEN, EP_CHAT]


async def test_fetch_models_maps_capabilities():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_MODELS
        return httpx.Response(200, json={"data": [
            {"id": "gpt-4o", "name": "GPT-4o",
             "capabilities": {"supports_vision": True, "supports_tool_calls": True},
             "limits": {"max_context_window_tokens": 128000,
                        "max_output_tokens": 4096}},
            {"id": "", "name": "skip"},
            "junk",
            {"id": "claude"},
        ]})

    models = await _client(handler).fetch_models("cp")
    assert [m.id for m in models] == ["gpt-4o", "claude"]
    assert models[0].max_input_tokens == 128000
    assert models[0].supports_images is True
    assert models[1].supports_images is None


async def test_fetch_models_drops_unservable_entries():
    """`/models` 不是「本账号可用表」：只登记 chat 出口真正能调的模型。

    上游按产品线列全部候选——向量 / 决策类型、对本账号 disabled 的、
    只支持 `/responses` 的，本客户端都不能通过 `/chat/completions` 调用。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [
            {"id": "gpt-4o", "capabilities": {"type": "chat"}},
            {"id": "emb", "capabilities": {"type": "embeddings"}},
            {"id": "dec", "capabilities": {"type": "decisions"}},
            {"id": "off", "capabilities": {"type": "chat"},
             "policy": {"state": "disabled"}},
            {"id": "resp-only", "capabilities": {"type": "chat"},
             "supported_endpoints": ["/responses", "ws:/responses"]},
            {"id": "chat-ok", "capabilities": {"type": "chat"},
             "supported_endpoints": ["/chat/completions", "/responses"]},
        ]})

    models = await _client(handler).fetch_models("cp")
    assert [m.id for m in models] == ["gpt-4o", "chat-ok"]
    # 本渠道不登记向量模型：入表项类型恒为 chat
    assert {m.model_type for m in models} == {"chat"}


def test_servable_chat_rules():
    assert _servable_chat({}) is True
    assert _servable_chat({"capabilities": {"type": "chat"}}) is True
    assert _servable_chat({"capabilities": "junk"}) is True
    assert _servable_chat({"capabilities": {"type": "embeddings"}}) is False
    assert _servable_chat({"policy": {"state": "disabled"}}) is False
    assert _servable_chat({"policy": "junk"}) is True
    # 端点列表含 chat/completions → 放行；只含其它端点 → 剔除
    assert _servable_chat(
        {"supported_endpoints": ["/chat/completions"]}) is True
    assert _servable_chat(
        {"supported_endpoints": ["/responses"]}) is False
    assert _servable_chat({"supported_endpoints": []}) is True
    assert _servable_chat(
        {"supported_endpoints": [123, "/chat/completions"]}) is True


def test_model_from_item_reads_nested_capabilities():
    """真形状：limits/supports 嵌在 capabilities 里，不是顶层。"""
    model = _model_from_item({
        "id": "gpt-4o", "name": "GPT-4o",
        "capabilities": {
            "type": "chat",
            "limits": {"max_context_window_tokens": 128000,
                       "max_output_tokens": 4096},
            "supports": {"vision": True, "tool_calls": True,
                         "reasoning_effort": ["low", "high"]},
        },
    }, "gpt-4o")
    assert model.max_input_tokens == 128000
    assert model.max_output_tokens == 4096
    assert model.supports_images is True
    assert model.supports_tool_call is True
    assert model.supports_reasoning is True
    assert model.model_type == "chat"
    # 类型不做透传：即便直接喂 embeddings 项也只产出 chat（公网路径已在
    # `_servable_chat` 剔除，这里仅为锁定「本渠道不登记向量模型」）
    emb = _model_from_item(
        {"id": "e", "capabilities": {"type": "embeddings"}}, "e")
    assert emb.model_type == "chat"
    # reasoning_effort 非列表 → None（不把缺失量化成 False）
    none_reasoning = _model_from_item(
        {"id": "x", "capabilities": {"supports": {"reasoning_effort": "junk"}}},
        "x")
    assert none_reasoning.supports_reasoning is None


async def test_fetch_models_rejects_missing_data_list():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"nope": 1})

    try:
        await _client(handler).fetch_models("cp")
    except Exception as error:  # noqa: BLE001
        assert "missing data list" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_probe_quota_reads_premium_snapshot():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_USER
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"remaining": 12, "entitlement": 300}}})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 12.0
    assert quota.total == 300.0
    assert quota.probe_failed is False


async def test_probe_quota_falls_back_to_chat_snapshot_on_free_plan():
    """免费档 premium_interactions 恒为 0/0（没有该权益），不能判成耗尽。

    实测 `free_limited_copilot` 的账号面：premium 0/0 且
    `has_quota=false`，真正约束聊天的是 `chat`（200 条）。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {
                "remaining": 0, "entitlement": 0, "has_quota": False},
            "chat": {"remaining": 200, "entitlement": 200},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 200.0
    assert quota.total == 200.0
    assert quota.probe_failed is False


async def test_probe_quota_ignores_completions_snapshot():
    """completions 是补齐式自动补全额度，不是聊天额度 → 不得当聊天额度兜底。

    新套餐 / 字段改名导致 premium_interactions 与 chat 都缺失时，展示补全余量
    会让用户按错误的数字判断「还能聊多少」，故回落「未知」。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"remaining": 0, "entitlement": 0},
            "completions": {"remaining": 1999, "entitlement": 2000},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is True
    assert quota.remaining is None
    assert quota.total is None


async def test_probe_quota_prefers_premium_when_chat_missing():
    """chat 缺失但 premium_interactions 在 → 仍按付费档取值（优先级不变）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"remaining": 7, "entitlement": 300},
            "completions": {"remaining": 1999, "entitlement": 2000},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 7.0
    assert quota.total == 300.0
    assert quota.probe_failed is False


async def test_probe_quota_unlimited_snapshot_is_unknown_not_exhausted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"unlimited": True, "remaining": 0,
                                     "entitlement": 0},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is False
    assert quota.remaining is None
    assert quota.total is None


async def test_probe_quota_is_unknown_when_snapshot_missing_or_broken():
    for payload in ({"quota_snapshots": {"chat": {"remaining": 1}}},
                    {"quota_snapshots": "junk"}, []):
        def handler(request: httpx.Request, payload=payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        quota = await _client(handler).probe_quota(
            CopilotCredential(github_token="gho"))
        assert quota.probe_failed is True
        assert quota.remaining is None


async def test_probe_quota_degrades_on_http_error_and_missing_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is True
    # 手工只贴了短期票：读不到额度面（判未知而非耗尽）
    quota = await _client(handler).probe_quota(CopilotCredential(copilot_token="cp"))
    assert quota.probe_failed is True


async def test_probe_quota_degrades_on_protocol_violation():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is True


def test_classify_status_table():
    assert copilot_events.classify_status(401) is ErrKind.DEAD
    assert copilot_events.classify_status(403) is ErrKind.DEAD
    assert copilot_events.classify_status(402) is ErrKind.CREDIT
    assert copilot_events.classify_status(400) is ErrKind.INVALID
    assert copilot_events.classify_status(404) is ErrKind.INVALID
    assert copilot_events.classify_status(422) is ErrKind.INVALID
    assert copilot_events.classify_status(429) is ErrKind.SOFT
    assert copilot_events.classify_status(500) is ErrKind.OTHER
    assert copilot_events.classify_status(418) is ErrKind.OTHER


def _body(payload: object) -> bytes:
    return json.dumps(payload).encode()


def test_classify_status_model_unavailable_code_hit_is_blocked():
    """分支一：`code` 精确命中 `_MODEL_UNAVAILABLE_CODES` → BLOCKED（不看 message）。

    免费档对大量付费模型回 400 `model_not_supported`；当 INVALID 处理会每次
    白撞上游且永不隐藏。判 BLOCKED 后写负缓存、由探活判死并从列表摘除。
    """
    for code in ("model_not_supported", "unsupported_api_for_model"):
        assert copilot_events.classify_status(
            400, _body({"error": {"code": code, "message": "x"}})) is ErrKind.BLOCKED
    # 大小写/前缀相近的 code 不算命中（只做精确匹配，不做模糊匹配）
    assert copilot_events.classify_status(
        400, _body({"error": {"code": "model_not_supported_v2",
                             "message": "x"}})) is ErrKind.INVALID


def test_classify_status_wide_substring_without_model_word_is_not_blocked():
    """分支二：只命中宽子串、message 未点名模型/带 model 字样 → INVALID。

    上游同一族 400 也用 'not supported' 描述「该参数/该能力对本模型不支持」；
    判 BLOCKED 会把本可用模型藏到下次探活刷新，故收紧为不命中。
    """
    for message in (
        "reasoning is not supported for this request",
        "tool choice is not accessible via this endpoint",
        "the temperature parameter is not available for integrator",
    ):
        assert copilot_events.classify_status(
            400, _body({"error": {"code": "invalid_request_error",
                                 "message": message}})) is ErrKind.INVALID


def test_classify_status_wide_substring_with_model_word_is_blocked():
    """分支三：宽子串 + message 点名模型（模型 id 或 'model'，大小写不敏感）→ BLOCKED。

    上游缺稳定 code 时仍要兜底，但必须同时出现 'model' 字样或模型 id，
    否则视为参数/能力类 400。
    """
    assert copilot_events.classify_status(
        400, _body({"error": {"message": "The requested model is not supported."}})
    ) is ErrKind.BLOCKED
    assert copilot_events.classify_status(
        400, _body({"error": {
            "message": 'model "gpt-5.4-nano" is not accessible via the '
                       "/chat/completions endpoint"}})) is ErrKind.BLOCKED
    assert copilot_events.classify_status(
        400, _body({"error": {
            "message": 'The requested model is not available for integrator "x"'}})
    ) is ErrKind.BLOCKED
    # 大小写不同的写法行为一致
    assert copilot_events.classify_status(
        400, _body({"error": {
            "message": 'The requested Model is Not Supported.'}})) is ErrKind.BLOCKED
    assert copilot_events.classify_status(
        400, _body({"error": {
            "message": 'MODEL "gpt-5.4-NANO" is NOT ACCESSIBLE VIA this endpoint'}})
    ) is ErrKind.BLOCKED
    # 仅出现模型 id（本模块拿不到被请求的模型 id，无从比对）→ 按 INVALID 保守处理
    assert copilot_events.classify_status(
        400, _body({"error": {
            "message": 'gpt-5.4-nano is not supported'}})) is ErrKind.INVALID


def test_classify_status_malformed_body_is_invalid():
    """非法 JSON / 非 dict 信封 / 非 dict error / 无可用字段 → INVALID，不误判 BLOCKED。"""
    assert copilot_events.classify_status(
        400, _body({"error": {"code": "invalid_request_error",
                             "message": "bad param"}})) is ErrKind.INVALID
    assert copilot_events.classify_status(400, b"not json") is ErrKind.INVALID
    assert copilot_events.classify_status(400, _body(["x"])) is ErrKind.INVALID
    assert copilot_events.classify_status(
        400, _body({"error": "plain string"})) is ErrKind.INVALID
    assert copilot_events.classify_status(
        400, _body({"error": {"code": "invalid_request_error"}})) is ErrKind.INVALID
    assert copilot_events.classify_status(
        400, _body({"error": {"message": 123}})) is ErrKind.INVALID


def test_error_event_keeps_code_and_message():
    event = copilot_events.error_event({"code": 7, "message": "denied"})
    assert event.kind is EventKind.ERROR
    assert event.error_code == 7
    assert event.error_message == "denied"
    # 非整数码（含 bool）留空；缺 message 也留空串
    assert copilot_events.error_event({"code": True}).error_code is None
    assert copilot_events.error_event({}).error_message == ""


def test_parse_events_flags_error_envelope():
    from tests.helpers.http import sse_frame

    events = copilot_events.parse_events(
        sse_frame({"error": {"code": 1, "message": "nope"}}))
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_message == "nope"


def test_model_and_number_helpers():
    model = _model_from_item({"id": "x", "name": "X", "limits": "junk",
                              "capabilities": {"supports_vision": "yes"}}, "x")
    assert model.name == "X"
    assert model.max_input_tokens is None
    assert model.supports_images is None
    assert _num(True) is None
    assert _num("3") is None
    assert _num(3) == 3.0
    assert _quota_snapshot(None) == {}
    # 没有任何「有权益」的快照 → 空 dict（调用方据此判未知）
    assert _quota_snapshot({"quota_snapshots": {
        "premium_interactions": {"remaining": 0, "entitlement": 0}}}) == {}
    assert _quota_snapshot({"quota_snapshots": "junk"}) == {}


def test_default_client_hosts():
    client = CopilotClient()
    assert client.host == "https://api.githubcopilot.com"
    assert client.github_host == "https://api.github.com"
