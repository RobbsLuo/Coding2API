"""Console 新口径：对话模型过滤、免费判定、展示名、稳定会话 id、成本映射。

覆盖 2026-12-01 那次实测暴露的四条偏差：

1. 清单是**多模态目录**（chat / decision / embedding / image / video /
   realtime / transcription），旧口径只看 `-free` 后缀，会把 decision 当成
   chat 塞进 Playground（选中必 400）；
2. 免费判定只认后缀，`big-pickle` 这类**零价无后缀**的整条漏掉；
3. `x-opencode-session` 每次请求随机新建，违反上游「同一对话稳定」口径
   （Go 档直接 `400 MissingSessionID`）；
4. Console 在 `usage` 里给真实美元扣费 `cost`，旧实现只取 token 丢掉了
   唯一的成本真值。
"""

from __future__ import annotations

import httpx
import pytest

from src.provider.zen import events as zen_events
from src.provider.zen.client import (
    EP_MODELS,
    SESSION_TIME_BUCKET_SECONDS,
    conversation_session_id,
    is_chat_model,
    is_free_model,
    model_name,
)
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_frame as frame
from tests.helpers.http import sse_text_done as _sse
from tests.provider.zen._support import SESSION_RE
from tests.provider.zen._support import client as _client

pytestmark = pytest.mark.real_upstream("zen")

# 2026-12-01 实测的清单形状（三条真实条目摘录）
CHAT_FREE = {"id": "big-pickle", "name": "Big Pickle", "type": "chat",
             "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}
CHAT_PAID = {"id": "glm-5.3", "name": "GLM 5.3", "type": "chat",
             "cost": {"text": {"input": {"price": 1.4}, "output": {"price": 4.4}}}}
DECISION_FREE = {"id": "jev-1.13-free", "name": "JEV 1.13 Free",
                 "type": "decision",
                 "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}


# --------------------------------------------------------------- 纯函数口径


def test_is_chat_model_filters_non_chat_types():
    """只有 chat 进列表；类型缺失按 chat 处理（旧清单没有该字段）。"""
    assert is_chat_model(CHAT_FREE) is True
    assert is_chat_model({"id": "no-type"}) is True
    assert is_chat_model({"id": "blank", "type": "  "}) is True
    assert is_chat_model({"id": "cased", "type": "CHAT"}) is True
    assert is_chat_model(DECISION_FREE) is False
    assert is_chat_model({"id": "emb", "type": "embedding"}) is False
    assert is_chat_model({"id": "img", "type": "image"}) is False


def test_is_free_model_union_of_suffix_and_zero_price():
    """后缀与零价取并集：`big-pickle` 零价无后缀必须认出来。"""
    assert is_free_model({"id": "alpha-free"}) is True
    assert is_free_model({"id": "ALPHA-FREE"}) is True          # 大小写不敏感
    assert is_free_model(CHAT_FREE) is True                     # 零价无后缀
    assert is_free_model(CHAT_PAID) is False
    # 价格判不了时只靠后缀，不做臆测
    assert is_free_model({"id": "unknown"}) is False
    assert is_free_model({"id": "unknown", "cost": "junk"}) is False
    # 自定义后缀同样生效
    assert is_free_model({"id": "m1-lite"}, "-lite") is True


def test_model_name_prefers_upstream_name_then_derives():
    """上游 `name` 优先；缺失/空/非字符串才从 id 派生。"""
    assert model_name(CHAT_FREE) == "Big Pickle"
    assert model_name({"id": "glm-5.3", "name": "  GLM 5.3  "}) == "GLM 5.3"
    assert model_name({"id": "glm-5.3", "name": ""}) == "GLM 5.3"
    assert model_name({"id": "glm-5.3", "name": 42}) == "GLM 5.3"
    assert model_name({"id": "longcat-2.5-preview-free"}) == "LongCat 2.5 Preview"
    assert model_name({}) == ""                                 # 既无 name 也无 id


# ------------------------------------------------------------ 稳定会话 id


def test_conversation_session_id_is_stable_within_bucket():
    """同一对话反复请求 → 同一个 id（prompt cache 才可能命中）。"""
    payload = {"conversation_id": "abc", "messages": [{"role": "user", "content": "hi"}]}
    first = conversation_session_id(payload, now_ms=1_000_000)
    second = conversation_session_id(payload, now_ms=1_000_000 + 1)
    assert first == second
    assert SESSION_RE.match(first or "")

    # 跨桶才换（且不是随机换，仍是确定性派生）
    bucket = SESSION_TIME_BUCKET_SECONDS * 1000
    later = conversation_session_id(payload, now_ms=1_000_000 + bucket)
    assert later != first
    assert SESSION_RE.match(later or "")
    # 同一桶的另一个时刻 lại 拿到同一个值（确定性，不是随机）
    assert conversation_session_id(payload, now_ms=1_000_000 + bucket + 5) == later


def test_conversation_session_id_differs_per_conversation():
    a = conversation_session_id({"conversation_id": "a"}, now_ms=1_000_000)
    b = conversation_session_id({"conversation_id": "b"}, now_ms=1_000_000)
    assert a != b
    assert SESSION_RE.match(a or "") and SESSION_RE.match(b or "")


def test_conversation_session_id_falls_back_to_none():
    """没有任何会话线索 → None，调用方回落随机新 session（不造假稳定）。"""
    assert conversation_session_id({}, now_ms=1_000_000) is None
    assert conversation_session_id({"messages": []}, now_ms=1_000_000) is None
    assert conversation_session_id({"conversation_id": "   "}, now_ms=1_000_000) is None


async def test_stream_chat_sends_stable_session_header():
    """同一对话的两次请求共用同一个 `x-opencode-session`。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-opencode-session"])
        return httpx.Response(200, text=_sse(chunk({"content": "x"}, finish="stop")))

    client = _client(handler)
    payload = {"conversation_id": "c1", "messages": [{"role": "user", "content": "hi"}]}
    for _ in range(2):
        assert [e async for e in client.stream_chat(payload, "m")]
    await client.aclose()

    assert len(seen) == 2
    assert seen[0] == seen[1]
    assert SESSION_RE.match(seen[0])


async def test_stream_chat_without_hint_still_generates_session():
    """无会话线索时仍带合法 session（旧行为不退化），且每次不同。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-opencode-session"])
        return httpx.Response(200, text=_sse(chunk({"content": "x"}, finish="stop")))

    client = _client(handler)
    for _ in range(2):
        assert [e async for e in client.stream_chat({"messages": []}, "m")]
    await client.aclose()

    assert all(SESSION_RE.match(value) for value in seen)
    assert seen[0] != seen[1]


async def test_stream_chat_gate_403_retry_uses_fresh_session():
    """403 抖动重试换新 session：旧连接可能已被上游记住。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["x-opencode-session"])
        if len(calls) == 1:
            return httpx.Response(403, json={"error": {"type": "FreeTierError"}})
        return httpx.Response(200, text=_sse(chunk({"content": "x"}, finish="stop")))

    client = _client(handler)
    events = [e async for e in client.stream_chat(
        {"conversation_id": "c1", "messages": []}, "m")]
    await client.aclose()

    assert len(calls) == 2
    assert calls[0] != calls[1]          # 重试必须是新会话
    assert [e.kind for e in events]


# ------------------------------------------------------- 清单过滤（免费档）


async def test_fetch_models_filters_type_and_picks_zero_price():
    """chat 与 embedding 免费条目进列表（带能力类型）；其余类型与付费条目不进。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_MODELS:
            return httpx.Response(200, json={"data": [
                CHAT_FREE,                                   # 零价无后缀 → 保留
                CHAT_PAID,                                   # 付费 → 剔除
                DECISION_FREE,                               # 无出口 → 剔除
                {"id": "emb-free", "type": "embedding"},      # 匿名档无向量 → 剔除
                {"id": "img-free", "type": "image"},          # images 本轮不做 → 剔除
                {"id": "alpha-free", "name": "Alpha Free"},   # 后缀 → 保留
                "junk",                                      # 非 dict 跳过
            ]})
        return httpx.Response(200, text="")

    models = await _client(handler).fetch_models()
    assert [m.id for m in models] == ["big-pickle", "alpha-free"]
    assert [m.name for m in models] == ["Big Pickle", "Alpha Free"]
    assert [m.model_type for m in models] == ["chat", "chat"]


def test_model_type_only_recognizes_declared_embedding():
    """`model_type` 只认上游声明的 embedding，其余（含未知类型）一律 chat。"""
    from src.provider.zen.client import is_supported_model, model_type

    assert model_type({"id": "e", "type": "EMBEDDING"}) == "embedding"
    assert model_type({"id": "c", "type": "chat"}) == "chat"
    assert model_type({"id": "x"}) == "chat"
    assert model_type({"id": "i", "type": "image"}) == "chat"
    assert is_supported_model({"id": "i", "type": "image"}) is False
    assert is_supported_model({"id": "e", "type": "embedding"}) is True
    # 匿名免费档不认向量端点，embedding 条目在该档下不注册（无幽灵模型）
    assert is_supported_model({"id": "e", "type": "embedding"},
                              embeddings=False) is False
    assert is_supported_model({"id": "x"}, embeddings=False) is True


# ------------------------------------------------------------- 401 两套语义


def test_classify_401_splits_by_body_evidence():
    """付费档 key 失效 → DEAD；缺 key（匿名档）→ INVALID。"""
    paid = b'{"error":{"type":"authentication_error","message":"Invalid credential"}}'
    assert zen_events.classify_status(401, paid) is zen_events.ErrKind.DEAD

    anon = b'{"type":"error","error":{"type":"AuthError","message":"Missing API key."}}'
    assert zen_events.classify_status(401, anon) is zen_events.ErrKind.INVALID

    # 无正文 / 不认识的正文 → 保持历史行为（INVALID，不误判凭证死亡）
    assert zen_events.classify_status(401) is zen_events.ErrKind.INVALID
    assert zen_events.classify_status(401, b"") is zen_events.ErrKind.INVALID
    assert zen_events.classify_status(401, b'nope') is zen_events.ErrKind.INVALID

    # 大小写不敏感
    assert zen_events.classify_status(
        401, b'{"message":"INVALID CREDENTIAL"}') is zen_events.ErrKind.DEAD


def test_classify_other_statuses_unchanged():
    """401 之外的口径逐条不变（回归护栏）。"""
    assert zen_events.classify_status(429) is zen_events.ErrKind.SOFT
    assert zen_events.classify_status(400) is zen_events.ErrKind.INVALID
    assert zen_events.classify_status(404) is zen_events.ErrKind.INVALID
    assert zen_events.classify_status(422) is zen_events.ErrKind.INVALID
    assert zen_events.classify_status(403) is zen_events.ErrKind.REQUEST
    assert zen_events.classify_status(500) is zen_events.ErrKind.OTHER


# --------------------------------------------------------------- 成本真值


def test_usage_cost_becomes_credit():
    """Console 的 `usage.cost` → `Usage.credit`（上游真值，不是估算）。"""
    event = zen_events.parse_frame(frame(chunk(
        {}, choices=[], usage={
            "prompt_tokens": 1200, "completion_tokens": 300, "cost": 0.00412})))
    assert event is not None and event.usage is not None
    assert event.usage.credit == pytest.approx(0.00412)
    assert event.usage.credit_estimated is False
    assert event.usage.input_tokens == 1200


def test_usage_cost_marked_estimated_for_byok():
    """`opencode.estimated`（BYOK 推算金额）→ 展示层加 ≈。"""
    event = zen_events.parse_frame(frame(chunk(
        {}, choices=[], usage={
            "prompt_tokens": 1, "cost": 0.5,
            "opencode": {"billing_source": "byok", "estimated": True}})))
    assert event is not None and event.usage is not None
    assert event.usage.credit == pytest.approx(0.5)
    assert event.usage.credit_estimated is True


def test_usage_cost_absent_or_malformed_is_not_zero():
    """没有 `cost` / 畸形 → credit 仍 None，绝不量化成 0。"""
    for usage in ({}, {"prompt_tokens": 1}, {"cost": "0.1"}, {"cost": True},
                  {"cost": None}, {"cost": [1]}):
        event = zen_events.parse_frame(
            frame(chunk({}, choices=[], usage=usage)))
        assert event is not None and event.usage is not None
        assert event.usage.credit is None
        assert event.usage.credit_estimated is False


def test_usage_estimated_flag_needs_strict_true():
    """`opencode.estimated` 只认严格 True；非 dict / 字符串都不标估算。"""
    for info in ("junk", {"estimated": "true"}, {"estimated": 1}, None):
        event = zen_events.parse_frame(frame(chunk(
            {}, choices=[], usage={"cost": 1, "opencode": info})))
        assert event is not None and event.usage is not None
        assert event.usage.credit == pytest.approx(1.0)
        assert event.usage.credit_estimated is False


def test_usage_credit_field_wins_over_cost():
    """历史字段 `credit` 优先：上游若同时给两者，取信用点数而非美元。"""
    event = zen_events.parse_frame(frame(chunk(
        {}, choices=[], usage={"credit": 0.25, "cost": 9.99})))
    assert event is not None and event.usage is not None
    assert event.usage.credit == pytest.approx(0.25)
