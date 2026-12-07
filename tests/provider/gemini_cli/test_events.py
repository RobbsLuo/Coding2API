"""cloudcode-pa（Gemini CLI 免费档）fixture 契约回放。

渠道本身未接（PROPOSAL §8.4 显式暂缓），所以这组断言盯的是**报文形状**：
样本一旦被「顺手改成看起来更像 Gemini CLI 的样子」、或解析器放宽到把
畸形帧静默吞掉，这里先红，而不是等接渠道那天才发现契约是假的。
"""

from __future__ import annotations

import json

import pytest

from src.engine.sse import SSEFrame
from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.gemini_cli import events as gemini_events
from tests.helpers.paths import provider_fixture
from tests.helpers.sse import parse_frames


def _stream(name: str) -> list:
    """样本 → 帧列表（走生产侧同一 SSE 状态机）。"""
    frames: list = []
    for frame in parse_frames(provider_fixture("gemini_cli", name)):
        frames.extend(gemini_events.parse_frame(frame))
    return frames


def _frame(payload: dict) -> SSEFrame:
    return SSEFrame(event="", data=json.dumps(payload))


def test_success_sample_replays_to_content_reasoning_and_finish():
    """成功流：`response` 外壳、thought part、末帧 finishReason 全部保真。"""
    events = _stream("chat-basic.sse")
    contents = "".join(e.content or "" for e in events if e.kind is EventKind.CONTENT)
    reasoning = "".join(e.content or "" for e in events if e.kind is EventKind.REASONING)
    finishes = [e.finish_reason for e in events if e.kind is EventKind.FINISH]
    assert contents == "中国的首都是北京。", "chat-basic.sse: 正文增量被改坏"
    assert reasoning == "让我想想", "chat-basic.sse: thought part 未映射成 REASONING"
    assert finishes == ["stop"], "chat-basic.sse: 结束语义丢失（无 [DONE] 哨兵）"
    usage = [e.usage for e in events if e.kind is EventKind.USAGE][-1]
    # 末帧 usageMetadata：输入 12 / 输出 12（思考 token 末帧缺省 → None）。
    assert (usage.input_tokens, usage.output_tokens, usage.reasoning_tokens) == (12, 12, None)


def test_tool_call_sample_becomes_openai_shaped_tool_calls():
    """`functionCall` → OpenAI 形状（name + JSON 字符串 arguments）。"""
    events = _stream("chat-tool-calls.sse")
    calls = [e for e in events if e.kind is EventKind.TOOL_CALLS]
    assert len(calls) == 1
    assert calls[0].tool_calls == [{
        "type": "function",
        "function": {"name": "get_weather", "arguments": json.dumps(
            {"city": "北京"}, ensure_ascii=False)},
    }]


ERROR_CASES = (
    ("error-quota.json", ErrKind.PLAN,
     "429 RESOURCE_EXHAUSTED 是免费额度/容量用尽，按日恢复：判 SOFT 会每 60s 白撞一次"),
    ("error-unauth.json", ErrKind.DEAD,
     "401 UNAUTHENTICATED 只能重新登录，重试无效"),
    ("error-permission.json", ErrKind.RESTRICTED,
     "403 PERMISSION_DENIED 是 Google 按账号/IP 拒绝，换号重试只会扩大标记面"),
    ("error-param.json", ErrKind.INVALID,
     "400 INVALID_ARGUMENT 是请求侧错误，不冷却凭证"),
)


@pytest.mark.parametrize(("name", "expected", "reason"), ERROR_CASES)
def test_error_sample_classifies_as_expected(name: str, expected: ErrKind, reason: str):
    raw = provider_fixture("gemini_cli", name)
    payload = json.loads(raw)
    code = payload["error"]["code"]
    kind = gemini_events.classify_status(code, raw.encode())
    assert kind is expected, f"gemini_cli/{name}: 期望 {expected}，实得 {kind}——{reason}"
    # 流内同形状的 `error` 帧（HTTP 仍是 200）必须与 HTTP 分支同判。
    (event,) = gemini_events.parse_frame(_frame(payload))
    assert event.kind is EventKind.ERROR
    assert (event.error_code, event.error_kind) == (code, expected)
    assert event.error_message == payload["error"]["message"]


def test_rate_limit_without_quota_marker_is_soft():
    """429 不带 quota/exhausted/capacity 才是真限流（60s 自愈）。"""
    assert gemini_events.classify_status(429, b'{"status":"RATE_LIMITED"}') is ErrKind.SOFT


def test_unknown_status_falls_back_to_other():
    """5xx / 无状态（流内 error 缺 code）都兜到 OTHER，不误伤凭证。"""
    assert gemini_events.classify_status(500) is ErrKind.OTHER
    assert gemini_events.classify_status(422) is ErrKind.INVALID
    (event,) = gemini_events.parse_frame(_frame({"error": {"message": "boom"}}))
    assert (event.error_code, event.error_kind) == (None, ErrKind.OTHER)


def test_empty_and_done_frames_yield_nothing():
    assert gemini_events.parse_frame(SSEFrame(event="", data="")) == []
    assert gemini_events.parse_frame(SSEFrame(event="", data="[DONE]")) == []


def test_bare_gemini_frame_without_envelope_is_accepted():
    """样本外的裸帧（无 `response` 外壳）同样解析，不因外壳缺失丢正文。"""
    events = gemini_events.parse_frame(_frame({
        "candidates": [{"content": {"parts": [{"text": "hi"}]}}],
        "usageMetadata": {"promptTokenCount": 1, "totalTokenCount": 2},
    }))
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE]
    assert events[1].usage.input_tokens == 1


def test_usage_without_metadata_block_is_omitted():
    """末帧没有 usageMetadata（或形状非法）时不发 0 值用量事件。"""
    events = gemini_events.parse_frame(_frame({
        "response": {"candidates": [{"finishReason": "MAX_TOKENS"}],
                     "usageMetadata": {"promptTokenCount": True}},
    }))
    assert [e.kind for e in events] == [EventKind.FINISH]
    assert events[0].finish_reason == "length"
    assert gemini_events.parse_frame(_frame({"response": {"usageMetadata": "x"}})) == []


def test_unknown_finish_reason_is_lowercased():
    events = gemini_events.parse_frame(_frame({
        "response": {"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL"}]},
    }))
    assert events[0].finish_reason == "malformed_function_call"


def test_non_text_parts_are_skipped():
    """没有文本也没有 functionCall 的 part（纯 index / 空串）不产出事件。"""
    events = gemini_events.parse_frame(_frame({
        "response": {"candidates": [{"content": {"parts": [{"text": ""}, {"index": 0}]}}]},
    }))
    assert events == []


@pytest.mark.parametrize("payload", [
    {"foo": 1},
    {"response": {"candidates": "not-a-list"}},
    {"response": {"candidates": ["not-an-object"]}},
    {"response": {"candidates": [{"content": {"parts": "not-a-list"}}]}},
    {"response": {"candidates": [{"content": {"parts": ["not-an-object"]}}]}},
])
def test_malformed_structure_fails_loudly(payload: dict):
    """结构非法必须显式失败——静默吞掉会变成「上游坏了但客户端收到空回复」。"""
    with pytest.raises(UpstreamProtocolViolation):
        gemini_events.parse_frame(_frame(payload))
