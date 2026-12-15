"""OpenCode Go（`opencode_go`）：三协议客户端、会话头、分类与调度接入。

与 `zen` 的关键差别都在这里钉住：

1. **端点与认证独立**：Go 走 `/inference/go`，必带 `x-opencode-session`
   （缺失上游回 `400 MissingSessionID`）；不复用 zen 的客户端/门禁伪装。
2. **三族请求体各自翻译**：入站是内部 chat 载荷，出站按 `protocol` 翻成
   OpenAI / Anthropic / Gemini 的形状——不能把 chat 形状直接发出去。
3. **分类按真实 key 口径**：`401` → `DEAD`（与 zen 免费层的 `INVALID` 相反）。
4. **调度接入**：`模型@opencode_go` 强制命中；无凭证时不出现在清单里。

全部用 `httpx.MockTransport`，不打真上游。
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.config import Settings
from src.engine.model_resolver import KNOWN_PROVIDERS
from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.opencode_go import client as go_client
from src.provider.opencode_go.client import (
    GO_ANTHROPIC_PATH,
    GO_GEMINI_PATH,
    GO_MODELS_PATH,
    GO_OPENAI_PATH,
    OpenCodeGoClient,
    OpenCodeGoProvider,
    UpstreamHTTPError,
    classify_status,
    conversation_session_id,
    new_session_id,
)
from src.provider.tos import tos_for
from tests.helpers.constants import SECRET
from tests.helpers.http import (
    chunk_payload,
    client_with_handler,
    sse_text_done,
)

SESSION_RE = r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$"


def _client(handler, **kw) -> OpenCodeGoClient:
    return client_with_handler(OpenCodeGoClient, handler,
                               host="https://go.test", **kw)


def _models_payload(*items) -> dict:
    return {"data": list(items)}


# ---------------------------------------------------------------- 会话 id


def test_new_session_id_shape():
    """`ses_` + 12 位小写 hex + 14 位 base62（Go 的硬门禁形态）。"""
    import re

    value = new_session_id(now_ms=1_700_000_000_000)
    assert re.match(SESSION_RE, value)


def test_conversation_session_id_stable_within_bucket():
    """同一对话在同一时间桶内得到同一个 id（prompt cache 才可能命中）。"""
    payload = {"conversation_id": "abc"}
    first = conversation_session_id(payload, now_ms=1_700_000_000_000)
    second = conversation_session_id(payload, now_ms=1_700_000_000_001)
    assert first == second
    assert first is not None


def test_conversation_session_id_changes_across_bucket():
    """跨桶换 id：桶外的对话不该永久复用同一个会话。"""
    payload = {"conversation_id": "abc"}
    bucket_ms = go_client.SESSION_TIME_BUCKET_SECONDS * 1000
    first = conversation_session_id(payload, now_ms=1_700_000_000_000)
    second = conversation_session_id(payload, now_ms=1_700_000_000_000 + bucket_ms)
    assert first != second


def test_conversation_session_id_none_without_hint():
    """无会话线索 → None，调用方回落随机新 session（不制造假稳定）。"""
    assert conversation_session_id({"messages": []}) is None


def test_conversation_session_id_differs_per_conversation():
    """不同对话得到不同后缀（否则两条对话共用一个上游会话）。"""
    a = conversation_session_id({"conversation_id": "a"}, now_ms=1_700_000_000_000)
    b = conversation_session_id({"conversation_id": "b"}, now_ms=1_700_000_000_000)
    assert a != b


# ---------------------------------------------------------------- 请求体


def test_openai_body_forces_stream_and_copies_messages():
    """OpenAI 族：强制 `stream:true`，且 messages 是深拷（不改引擎持有的 raw）。"""
    payload = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    body = go_client._openai_body(payload, "kimi-k3")
    assert body["stream"] is True
    assert body["model"] == "kimi-k3"
    assert body["messages"] == payload["messages"]
    assert body["messages"] is not payload["messages"]


def test_openai_body_normalizes_developer_role():
    """OpenAI 族：`developer` 归一为 `system`（上游只认 system，且不回写 raw）。"""
    payload = {"messages": [{"role": "developer", "content": "be terse"},
                            {"role": "user", "content": "hi"}]}
    body = go_client._openai_body(payload, "kimi-k3")
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert payload["messages"][0]["role"] == "developer"


def test_anthropic_body_splits_system_and_fills_max_tokens():
    """Anthropic 族：`system` 提到顶层、必填 `max_tokens`、只留非 system 消息。"""
    payload = {
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
        ],
        "temperature": 0.2,
        "stop": "END",
    }
    body = go_client._anthropic_body(payload, "claude-x")
    assert body["system"] == "be brief"
    assert body["max_tokens"] == go_client.DEFAULT_MAX_TOKENS
    assert body["stream"] is True
    assert body["temperature"] == 0.2
    assert body["stop_sequences"] == ["END"]
    assert [m["role"] for m in body["messages"]] == ["user"]


def test_anthropic_body_keeps_explicit_max_tokens_and_tool_list():
    """给了 `max_tokens` 就用它；`stop` 数组原样；tools 换成 `input_schema`。"""
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 128,
        "stop": ["A", "B"],
        "top_p": 0.9,
        "tools": [{
            "type": "function",
            "function": {"name": "f", "description": "d",
                         "parameters": {"type": "object"}},
        }],
    }
    body = go_client._anthropic_body(payload, "m")
    assert body["max_tokens"] == 128
    assert body["stop_sequences"] == ["A", "B"]
    assert body["top_p"] == 0.9
    assert body["tools"] == [{"name": "f", "description": "d",
                              "input_schema": {"type": "object"}}]


def test_anthropic_body_skips_malformed_tools():
    """tools 里非对象 / 无 name 的条目跳过；无 parameters 时给空 schema。"""
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "tools": ["nope", {"function": {"name": ""}}, {"function": {"name": "ok"}}],
    }
    body = go_client._anthropic_body(payload, "m")
    assert body["tools"] == [{"name": "ok", "description": "",
                              "input_schema": {"type": "object", "properties": {}}}]


def test_anthropic_body_maps_tool_call_round_trip():
    """assistant 的 tool_calls → `tool_use` 块；tool 消息 → user 的 `tool_result`。"""
    payload = {
        "messages": [
            {"role": "user", "content": "run it"},
            {"role": "assistant", "content": "sure", "tool_calls": [{
                "id": "c1", "function": {"name": "f", "arguments": '{"a": 1}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "done"},
        ],
    }
    body = go_client._anthropic_body(payload, "m")
    assistant = body["messages"][1]
    assert assistant["content"][0] == {"type": "text", "text": "sure"}
    assert assistant["content"][1] == {"type": "tool_use", "id": "c1",
                                       "name": "f", "input": {"a": 1}}
    tool_result = body["messages"][2]["content"][0]
    assert tool_result["type"] == "tool_result"
    assert tool_result["tool_use_id"] == "c1"
    assert tool_result["content"] == "done"


def test_anthropic_body_tolerates_bad_tool_arguments():
    """坏 `arguments`（非 JSON）不炸：按空对象发，让上游裁决。"""
    payload = {
        "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "f", "arguments": "not json"}}]},
        ],
    }
    body = go_client._anthropic_body(payload, "m")
    assert body["messages"][0]["content"][0]["input"] == {}


def test_anthropic_body_ignores_empty_assistant():
    """assistant 既无正文也无 tool_call → 不产出空 content 消息。"""
    payload = {"messages": [{"role": "assistant", "content": ""},
                            {"role": "user", "content": "hi"}]}
    body = go_client._anthropic_body(payload, "m")
    assert [m["role"] for m in body["messages"]] == ["user"]


def test_anthropic_body_sends_images():
    """图片 part 翻成 Anthropic 的 `image` + `source.url`。"""
    payload = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]}]}
    body = go_client._anthropic_body(payload, "m")
    blocks = body["messages"][0]["content"]
    assert {"type": "image", "source": {"type": "url", "url": "https://x/y.png"}} in blocks


def test_gemini_body_maps_contents_and_config():
    """Gemini 族：`systemInstruction` 顶层、assistant → `model`、config 改名。"""
    payload = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "yo"},
        ],
        "temperature": 0.5,
        "max_tokens": 64,
        "stop": "END",
    }
    body = go_client._gemini_body(payload, "gemini-x")
    assert body["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert [c["role"] for c in body["contents"]] == ["user", "model"]
    assert body["generationConfig"] == {
        "temperature": 0.5, "maxOutputTokens": 64, "stopSequences": ["END"]}


def test_gemini_body_data_url_becomes_inline_data():
    """data URL 图片 → `inline_data`；http(s) 图片 → `file_data`。"""
    payload = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]}]}
    parts = go_client._gemini_body(payload, "m")["contents"][0]["parts"]
    assert {"inline_data": {"mime_type": "image/jpeg", "data": "AAA"}} in parts
    assert {"file_data": {"file_uri": "https://x/y.png"}} in parts


def test_gemini_body_tool_round_trip():
    """tools → `functionDeclarations`；tool_calls → `functionCall`；tool → `functionResponse`。"""
    payload = {
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "tool_calls": [{
                "function": {"name": "f", "arguments": '{"a": 1}'}}]},
            {"role": "tool", "name": "f", "content": "ok"},
        ],
        "tools": [{"type": "function",
                   "function": {"name": "f", "description": "d",
                                "parameters": {"type": "object"}}}],
    }
    body = go_client._gemini_body(payload, "m")
    assert body["tools"] == [{"functionDeclarations": [{
        "name": "f", "description": "d", "parameters": {"type": "object"}}]}]
    call = body["contents"][1]["parts"][0]["functionCall"]
    assert call == {"name": "f", "args": {"a": 1}}
    assert body["contents"][2]["parts"][0]["functionResponse"]["name"] == "f"


def test_gemini_body_skips_malformed_tools_and_args():
    """tools 里非对象 / 无 name 跳过；坏 arguments 按空对象；空 parts 不产出消息。"""
    payload = {
        "messages": [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "f", "arguments": "bad"}}]},
        ],
        "tools": ["x", {"function": {"name": ""}}],
    }
    body = go_client._gemini_body(payload, "m")
    assert "tools" not in body
    assert body["contents"][0]["parts"][0]["functionCall"]["args"] == {}


def test_gemini_body_omits_empty_system_and_config():
    """没有 system / 采样参数时不写这两个键（上游对空对象也会挑刺）。"""
    body = go_client._gemini_body({"messages": [{"role": "user", "content": "hi"}]}, "m")
    assert "systemInstruction" not in body
    assert "generationConfig" not in body


def test_text_of_handles_non_string_content():
    """`content` 不是字符串/数组时取空串（畸形报文不该让翻译层崩）。"""
    assert go_client._text_of(None) == ""
    assert go_client._text_of([{"type": "text", "text": "a"}, "x"]) == "a"


# ---------------------------------------------------------------- 分类


@pytest.mark.parametrize("status, kind", [
    (400, ErrKind.INVALID),
    (401, ErrKind.DEAD),
    (402, ErrKind.CREDIT),
    (403, ErrKind.RESTRICTED),
    (404, ErrKind.INVALID),
    (422, ErrKind.INVALID),
    (429, ErrKind.SOFT),
    (500, ErrKind.OTHER),
    (503, ErrKind.OTHER),
])
def test_classify_status(status, kind):
    """有真实 key：401 判 DEAD（与 zen 免费层相反），429 走 SOFT。"""
    assert classify_status(status, b"") is kind


def test_upstream_error_carries_kind_and_retry_hints():
    """`UpstreamHTTPError` 自带分类与 `Retry-After`（调度器据此拉长冷却）。"""
    error = UpstreamHTTPError(429, b"{}", retry_after_seconds=42.0)
    assert error.kind() is ErrKind.SOFT
    assert error.retry_after_seconds == 42.0


# ---------------------------------------------------------------- 客户端


async def test_stream_chat_openai_sends_session_and_bearer():
    """OpenAI 族：路径、`Bearer`、`x-opencode-session` 三件都要对。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{go_client.GO_API_ROOT}{GO_OPENAI_PATH}"
        assert request.headers["authorization"] == "Bearer sk-go"
        assert request.headers["x-opencode-session"].startswith("ses_")
        body = json.loads(request.content)
        assert body["stream"] is True
        return httpx.Response(200, text=sse_text_done(
            chunk_payload({"role": "assistant", "reasoning_content": "r"}),
            chunk_payload({"content": "hi"}),
            chunk_payload({"content": "!"}, finish="stop"),
            chunk_payload({}, choices=[], usage={"prompt_tokens": 1,
                                                "completion_tokens": 2,
                                                "cost": 0.5}),
        ))

    events = [e async for e in _client(handler).stream_chat(
        {"messages": [{"role": "user", "content": "x"}]}, "kimi-k3", "sk-go")]
    assert [e.kind for e in events] == [
        EventKind.REASONING, EventKind.CONTENT, EventKind.CONTENT,
        EventKind.FINISH, EventKind.USAGE]
    assert events[0].model is None
    assert events[-1].usage.credit == 0.5


async def test_stream_chat_openai_reports_upstream_model():
    """上游自报模型名进事件（引擎只用于「静默替换模型」观测）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        chunk = chunk_payload({"content": "hi"})
        chunk["model"] = "kimi-k3"
        return httpx.Response(200, text=sse_text_done(chunk))

    events = [e async for e in _client(handler).stream_chat({}, "kimi-k3", "k")]
    assert events[0].model == "kimi-k3"


async def test_stream_chat_openai_stream_error_envelope():
    """流内 `{"error": {...}}` → ERROR 事件（不静默成空回复）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done(
            {"error": {"code": 429, "message": "slow down"}}))

    events = [e async for e in _client(handler).stream_chat({}, "m", "k")]
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_code == 429
    assert events[0].error_message == "slow down"


async def test_stream_chat_anthropic_frames():
    """Anthropic 族：message_start 的 usage、文本/思考 delta、tool_use、stop_reason。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{go_client.GO_API_ROOT}{GO_ANTHROPIC_PATH}"
        body = json.loads(request.content)
        assert body["max_tokens"] == go_client.DEFAULT_MAX_TOKENS
        return httpx.Response(200, text=sse_text_done(
            {"type": "message_start", "message": {"usage": {
                "input_tokens": 3, "output_tokens": 0,
                "cache_read_input_tokens": 1}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "c1", "name": "f"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hi"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "thinking_delta", "thinking": "hmm"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"a":'}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 7}},
        ))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {"messages": [{"role": "user", "content": "x"}]}, "claude-x", "k")]
    kinds = [e.kind for e in events]
    assert kinds == [
        EventKind.USAGE, EventKind.TOOL_CALLS, EventKind.CONTENT,
        EventKind.REASONING, EventKind.TOOL_CALLS, EventKind.USAGE, EventKind.FINISH]
    assert events[0].usage.cached_tokens == 1
    assert events[1].tool_calls[0]["function"]["name"] == "f"
    assert events[5].usage.output_tokens == 7
    assert events[6].finish_reason == "tool_calls"


async def test_stream_chat_anthropic_error_and_ignored_frames():
    """`error` 帧 → ERROR；ping / 未知 type / 非对象 delta 一律跳过。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done(
            {"type": "ping"},
            {"type": "content_block_delta", "delta": "nope"},
            {"type": "content_block_delta", "delta": {"type": "weird"}},
            {"type": "error", "error": {"message": "boom"}},
        ))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {}, "m", "k")]
    assert [e.kind for e in events] == [EventKind.ERROR]
    assert events[0].error_message == "boom"


async def test_stream_chat_anthropic_error_frame_without_error_object():
    """`error` 帧没有嵌套 error 对象时用整帧兜底（仍是 ERROR 事件）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done(
            {"type": "error", "message": "flat"}))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {}, "m", "k")]
    assert events[0].error_message == "flat"


async def test_stream_chat_anthropic_message_start_without_usage():
    """`message_start` 无 usage → 不产出事件（空帧不该变成噪声）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done({"type": "message_start"}))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {}, "m", "k")]
    assert events == []


async def test_stream_chat_anthropic_text_block_start_is_ignored():
    """`content_block_start` 只有 tool_use 才产出事件（text 块靠 delta）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done(
            {"type": "content_block_start", "content_block": {"type": "text"}},
            {"type": "content_block_start", "content_block": "nope"},
        ))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {}, "m", "k")]
    assert events == []


async def test_stream_chat_anthropic_message_delta_without_stop_reason():
    """`message_delta` 无 stop_reason / 无 usage → 空事件列表。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done({"type": "message_delta", "delta": {}}))

    events = [e async for e in _client(handler, protocol="anthropic").stream_chat(
        {}, "m", "k")]
    assert events == []


async def test_stream_chat_gemini_frames():
    """Gemini 族：裸 JSON 数组分片 → 正文 / functionCall / finishReason / usage。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == (
            f"{go_client.GO_API_ROOT}"
            f"{GO_GEMINI_PATH.format(model='gemini-x')}")
        return httpx.Response(200, text=json.dumps([
            {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]},
            {"candidates": [{"content": {"parts": [
                {"functionCall": {"name": "f", "args": {"a": 1}}}]},
                "finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 3,
                               "thoughtsTokenCount": 1,
                               "cachedContentTokenCount": 1}},
        ]))

    events = [e async for e in _client(handler, protocol="gemini").stream_chat(
        {}, "gemini-x", "k")]
    kinds = [e.kind for e in events]
    assert kinds == [EventKind.CONTENT, EventKind.TOOL_CALLS, EventKind.FINISH,
                     EventKind.USAGE]
    assert json.loads(events[1].tool_calls[0]["function"]["arguments"]) == {"a": 1}
    assert events[2].finish_reason == "stop"
    assert events[3].usage.reasoning_tokens == 1


async def test_stream_chat_gemini_error_and_empty_frames():
    """Gemini 的 error 对象 → ERROR；无 candidates / 空 parts 帧跳过。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=json.dumps([
            {}, {"candidates": [{"content": {}}]}, {"candidates": ["nope"]},
            {"error": {"message": "bad"}},
        ]))

    events = [e async for e in _client(handler, protocol="gemini").stream_chat(
        {}, "m", "k")]
    assert [e.kind for e in events] == [EventKind.ERROR]


async def test_gemini_frame_splitter_survives_split_chunks_and_braces():
    """分块边界落在对象中间、正文里带花括号/引号时仍能正确切帧。"""
    payload = json.dumps([{"candidates": [{"content": {
        "parts": [{"text": 'a {"b": "}"}'}]}}]}])

    def handler(_request: httpx.Request) -> httpx.Response:
        # 每 7 字节切一块：故意切在引号与括号中间
        async def body():
            for start in range(0, len(payload), 7):
                yield payload[start:start + 7].encode()
        return httpx.Response(200, content=body())

    events = [e async for e in _client(handler, protocol="gemini").stream_chat(
        {}, "m", "k")]
    assert events[0].content == 'a {"b": "}"}'


async def test_stream_chat_non_2xx_raises_with_retry_hints():
    """非 2xx → `UpstreamHTTPError`，带上 `Retry-After`（冷却按上游点名时刻）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text='{"error":"slow"}',
                              headers={"retry-after": "30"})

    with pytest.raises(UpstreamHTTPError) as info:
        async for _ in _client(handler).stream_chat({}, "m", "k"):
            pass
    assert info.value.kind() is ErrKind.SOFT
    assert info.value.retry_after_seconds == 30.0


async def test_stream_chat_rejects_non_json_frame():
    """坏帧（非 JSON）显式失败，不静默成「空回复」。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="data: not-json\n\n")

    with pytest.raises(UpstreamProtocolViolation):
        async for _ in _client(handler).stream_chat({}, "m", "k"):
            pass


async def test_stream_chat_rejects_non_object_frame():
    """帧是 JSON 但不是对象（数组/标量）同样按协议违规。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="data: [1,2]\n\n")

    with pytest.raises(UpstreamProtocolViolation):
        async for _ in _client(handler).stream_chat({}, "m", "k"):
            pass


async def test_stream_chat_skips_done_and_empty_frames():
    """`[DONE]` 与空帧跳过（SSE 收尾的常规形态）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse_text_done(
            chunk_payload({"content": "hi"})))

    events = [e async for e in _client(handler).stream_chat({}, "m", "k")]
    assert [e.kind for e in events] == [EventKind.CONTENT]


async def test_client_rejects_unknown_protocol():
    """未知协议族在构造期报错（配置笔误不该留到运行期）。"""
    with pytest.raises(ValueError, match="未知 Go 协议族"):
        OpenCodeGoClient(host="https://go.test", protocol="grpc")


async def test_client_session_id_override_is_used():
    """显式注入的固定 session 优先（单槽部署 / 测试用）。"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-opencode-session"])
        return httpx.Response(200, text=sse_text_done(chunk_payload({"content": "x"})))

    client = _client(handler, session_id="ses_fixed")
    async for _ in client.stream_chat({}, "m", "k"):
        pass
    assert seen == ["ses_fixed"]


async def test_client_omits_authorization_without_key():
    """无 key 时不发空的 `Authorization`（上游会当成畸形鉴权）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(200, text=sse_text_done(chunk_payload({"content": "x"})))

    async for _ in _client(handler).stream_chat({}, "m"):
        pass


# ---------------------------------------------------------------- 模型清单


async def test_fetch_models_filters_non_chat_and_reads_go_directory():
    """清单取自 Go 端点；非 chat 类型 / 空 id 跳过；名字有则透传。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{go_client.GO_API_ROOT}{GO_MODELS_PATH}"
        assert request.headers["x-opencode-session"].startswith("ses_")
        # 清单是普通 JSON：别把 SSE 的 Accept 发过去（严格网关会 406）
        assert request.headers["accept"] == "*/*"
        return httpx.Response(200, json=_models_payload(
            {"id": "kimi-k3", "name": "Kimi K3", "go": {"monthly_usage": 1}},
            {"id": "text-embedding-3", "type": "embedding"},
            {"id": ""},
            "nope",
            {"id": "glm-5.3"},
        ))

    models = await _client(handler).fetch_models("sk-go")
    assert [(m.id, m.name) for m in models] == [("kimi-k3", "Kimi K3"),
                                                ("glm-5.3", "")]


async def test_fetch_models_accepts_explicit_chat_type():
    """显式 `type=chat` 照收（上游给类型时不该被过滤掉）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_models_payload(
            {"id": "a", "type": "chat"}, {"id": "b", "type": " CHAT "}))

    models = await _client(handler).fetch_models()
    assert [m.id for m in models] == ["a", "b"]


async def test_fetch_models_non_2xx_raises():
    """清单端点非 2xx → 抛（上层用上次缓存兜底，不静默清空渠道）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="nope")

    with pytest.raises(UpstreamHTTPError) as info:
        await _client(handler).fetch_models()
    assert info.value.kind() is ErrKind.DEAD


async def test_fetch_models_rejects_non_json():
    """非 JSON → 协议违规。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    with pytest.raises(UpstreamProtocolViolation):
        await _client(handler).fetch_models()


async def test_fetch_models_rejects_missing_data_list():
    """缺 `data` 数组 → 协议违规（形状不符不能当成「零模型」）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": []})

    with pytest.raises(UpstreamProtocolViolation):
        await _client(handler).fetch_models()


async def test_fetch_models_rejects_empty_result():
    """全是非 chat 条目 → 协议违规（而不是「这个渠道没有模型」）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_models_payload({"id": "x", "type": "image"}))

    with pytest.raises(UpstreamProtocolViolation):
        await _client(handler).fetch_models()


# ---------------------------------------------------------------- Provider


def test_provider_id_and_capabilities():
    """渠道 id、无向量能力（Go 只有三族对话）。"""
    provider = OpenCodeGoProvider(client=OpenCodeGoClient(host="https://go.test"))
    assert provider.id == "opencode_go"
    assert provider.supports_embeddings is False


def test_provider_import_credential_aliases():
    """Key 字段别名与裸字符串都收；空值/非字符串不收。"""
    provider = OpenCodeGoProvider(client=OpenCodeGoClient(host="https://go.test"))
    for raw, expected in (
        ("sk-1", {"api_key": "sk-1"}),
        ({"api_key": "sk-2"}, {"api_key": "sk-2"}),
        ({"apiKey": "sk-3"}, {"api_key": "sk-3"}),
        ({"token": "sk-4"}, {"api_key": "sk-4"}),
        ({"access_token": "sk-5"}, {"api_key": "sk-5"}),
        ({"api_key": "  "}, {}),
        ({"api_key": 1}, {}),
        ({"other": "x"}, {}),
        (["x"], {}),
    ):
        assert provider.import_credential(raw) == expected


def test_provider_import_credential_sanitizes_header_value():
    """Key 里的换行/控制字符必须清掉（否则进 HTTP 头会抛）。"""
    provider = OpenCodeGoProvider(client=OpenCodeGoClient(host="https://go.test"))
    assert provider.import_credential({"api_key": "sk-a\r\nb"}) == {"api_key": "sk-ab"}


def test_provider_classify_delegates():
    """`classify` 与模块级分类同口径（executor 用的是这个方法）。"""
    provider = OpenCodeGoProvider(client=OpenCodeGoClient(host="https://go.test"))
    assert provider.classify(401, b"") is ErrKind.DEAD


async def test_provider_probe_quota_reads_usage_windows():
    """`probe_quota` 打 `/inference/go/v1/usage`：Bearer + session，解析三窗口。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"{go_client.GO_API_ROOT}{go_client.GO_USAGE_PATH}"
        assert request.headers["authorization"] == "Bearer sk-go"
        assert request.headers["x-opencode-session"].startswith("ses_")
        assert request.headers["accept"] == "*/*"
        return httpx.Response(200, json={"usage": {
            "rolling": {"status": "ok", "percent": 30,
                        "resetsAt": "2026-11-21T15:00:00.000Z"},
            "weekly": {"status": "ok", "percent": 80,
                       "resetsAt": "2026-11-23T00:00:00.000Z"},
            "monthly": {"status": "ok", "percent": 20,
                        "resetsAt": "2026-12-01T00:00:00.000Z"},
        }})

    provider = OpenCodeGoProvider(client=_client(handler))
    quota = await provider.probe_quota({"api_key": "sk-go"})
    assert quota.probe_failed is False
    assert quota.remaining == 20.0
    assert quota.total == 100.0
    assert [p["name"] for p in quota.packages or []] == [
        "rolling", "weekly", "monthly"]


async def test_provider_probe_quota_degrades_to_unknown():
    """缺字段 / 非 2xx / 坏 JSON / 传输异常 → `probe_failed`，绝不误判耗尽。"""
    def missing_field(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"usage": {"rolling": {
            "status": "ok", "percent": 10,
            "resetsAt": "2026-11-21T15:00:00.000Z"}}})

    def http_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"subscription required")

    def bad_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    def transport_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    for handler in (missing_field, http_error, bad_json, transport_error):
        quota = await OpenCodeGoProvider(client=_client(handler)).probe_quota(
            {"api_key": "sk-go"})
        assert quota.probe_failed is True
        assert quota.probed_at is not None


def test_quota_from_usage_maps_percent_windows():
    body = {"usage": {
        "rolling": {"status": "ok", "percent": 30,
                    "resetsAt": "2026-11-21T15:00:00.000Z"},
        "weekly": {"status": "rate-limited", "percent": 100,
                   "resetsAt": "2026-11-23T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 50,
                    "resetsAt": "2026-12-01T00:00:00Z"},
    }}
    quota = go_client._quota_from_usage(body, now=123)
    assert quota.probe_failed is False
    assert quota.probed_at == 123
    assert quota.remaining == 0.0
    assert quota.total == 100.0
    assert quota.cycle_end == go_client._parse_reset(
        "2026-11-21T15:00:00.000Z")
    assert [p["used"] for p in quota.packages or []] == [30.0, 100.0, 50.0]

    # 剩余取最紧窗口（不是第一个）；无时区的 resetsAt 按 UTC 解释
    naive = {"usage": {
        "rolling": {"status": "ok", "percent": 30,
                    "resetsAt": "2026-11-22T00:00:00"},
        "weekly": {"status": "ok", "percent": 80,
                   "resetsAt": "2026-11-23T00:00:00"},
        "monthly": {"status": "ok", "percent": 20,
                    "resetsAt": "2026-12-01T00:00:00"},
    }}
    quota = go_client._quota_from_usage(naive)
    assert quota.remaining == 20.0
    assert quota.cycle_end == go_client._parse_reset("2026-11-22T00:00:00")


def test_quota_from_usage_rejects_bad_shapes():
    def window(**overrides):
        base = {"status": "ok", "percent": 10,
                "resetsAt": "2026-11-21T15:00:00.000Z"}
        base.update(overrides)
        return base

    def payload(**windows):
        body = {name: window() for name in ("rolling", "weekly", "monthly")}
        body.update(windows)
        return {"usage": body}

    bad_bodies = [
        None, [], {}, {"usage": []},
        {"usage": {"rolling": window(), "weekly": "nope", "monthly": window()}},
        payload(rolling=window(percent=True)),
        payload(rolling=window(percent="10")),
        payload(rolling=window(percent=float("nan"))),
        payload(rolling=window(percent=-1)),
        payload(rolling=window(percent=101)),
        payload(rolling=window(status="")),
        payload(rolling=window(status=1)),
        payload(rolling=window(resetsAt=123)),
        payload(rolling=window(resetsAt="not-a-date")),
        {"usage": {"rolling": window(), "weekly": window()}},
    ]
    for body in bad_bodies:
        assert go_client._quota_from_usage(body, now=5).probe_failed is True


async def test_fetch_usage_errors_are_protocol_errors():
    async def fails(handler, exc):
        with pytest.raises(exc):
            await _client(handler).fetch_usage("sk-go")

    await fails(lambda _request: httpx.Response(503, content=b"down"),
                UpstreamHTTPError)
    await fails(lambda _request: httpx.Response(200, content=b"not json"),
                UpstreamProtocolViolation)
    await fails(lambda _request: httpx.Response(200, json=["not", "object"]),
                UpstreamProtocolViolation)


def test_anthropic_events_read_thinking_tokens_and_order_usage_first():
    from src.engine.sse import SSEFrame

    start = go_client._anthropic_events(SSEFrame(event="", data=json.dumps({
        "type": "message_start", "message": {"usage": {
            "input_tokens": 1, "output_tokens": 2,
            "output_tokens_details": {"thinking_tokens": 3}}}})))
    assert start[0].usage.reasoning_tokens == 3
    delta = go_client._anthropic_events(SSEFrame(event="", data=json.dumps({
        "type": "message_delta", "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 7,
                  "output_tokens_details": {"thinking_tokens": 4}}})))
    assert [event.kind for event in delta] == [EventKind.USAGE, EventKind.FINISH]
    assert delta[0].usage.reasoning_tokens == 4
    bad = go_client._anthropic_events(SSEFrame(event="", data=json.dumps({
        "type": "message_start", "message": {"usage": {
            "output_tokens_details": "junk"}}})))
    assert bad[0].usage.reasoning_tokens is None


async def test_provider_stream_chat_passes_key_and_model():
    """Provider 层把凭证里的 key 传给客户端，并走节流桶。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-go"
        assert json.loads(request.content)["model"] == "kimi-k3"
        return httpx.Response(200, text=sse_text_done(chunk_payload({"content": "hi"})))

    provider = OpenCodeGoProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"api_key": "sk-go"}, {"messages": [{"role": "user", "content": "x"}]},
        "kimi-k3")]
    assert [e.kind for e in events] == [EventKind.CONTENT]


async def test_provider_list_models_and_aclose():
    """`list_models` 用凭证 key 拉 Go 目录；`aclose` 释放连接池。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_models_payload({"id": "kimi-k3"}))

    client = _client(handler)
    provider = OpenCodeGoProvider(client=client)
    assert [m.id for m in await provider.list_models({"api_key": "sk-go"})] == ["kimi-k3"]
    await provider.aclose()


# ---------------------------------------------------------------- 配置 / 装配


def _settings(**overrides) -> Settings:
    base = dict(_env_file=None, APP_SECRET=SECRET, DATA_DIR="/tmp/c2a-go",
                ADMIN_USERNAMES="root")
    base.update(overrides)
    return Settings(**base)


def test_known_providers_and_tos_registered():
    """内置渠道顺序含 `opencode_go`，且 ToS 登记为 green（官方明列第三方 agent）。"""
    assert "opencode_go" in KNOWN_PROVIDERS
    risk = tos_for("opencode_go")
    assert risk.level == "green"
    assert "coding agents" in risk.reason


def test_settings_endpoint_and_protocol_defaults():
    """端点 / 协议 / UA 默认值；白名单解析去尾斜杠。"""
    settings = _settings()
    assert settings.opencode_go_api_endpoint == "https://opencode.ai"
    assert settings.opencode_go_protocol == "openai"
    assert settings.opencode_go_allowed == ("https://opencode.ai",)
    assert settings.opencode_go_chat_min_interval == 0


def test_endpoint_must_pass_whitelist(tmp_path):
    """白名单外的主机直接启动失败（Go key 是真实凭证）。"""
    from src.main import build_app

    with pytest.raises(ValueError, match="OPENCODE_GO_API_ENDPOINT"):
        build_app(_settings(DATA_DIR=str(tmp_path),
                            OPENCODE_GO_API_ENDPOINT="https://evil.example.com"))


def test_unknown_protocol_fails_at_startup(tmp_path):
    """协议族写错在装配期就报错。"""
    from src.main import build_app

    with pytest.raises(ValueError, match="未知 Go 协议族"):
        build_app(_settings(DATA_DIR=str(tmp_path), OPENCODE_GO_PROTOCOL="grpc"))


def test_provider_registered_in_default_assembly(tmp_path):
    """默认装配里 `opencode_go` 在 registry 中，id 与内置名一致。"""
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path)))
    provider = app.state.services.registry["opencode_go"]
    assert provider.id == "opencode_go"
    assert "opencode_go" in app.state.services.provider_catalog


# ---------------------------------------------------------------- 翻译层边角


def test_image_parts_skips_malformed_entries():
    """`image_url` 不是对象 / url 不是字符串 → 跳过（读不懂的图片不该 400）。"""
    assert go_client._image_parts("plain") == []
    assert go_client._image_parts([{"type": "image_url", "image_url": "url"}]) == []
    assert go_client._image_parts([{"type": "image_url", "image_url": {"url": 1}}]) == []
    assert go_client._image_parts([{"type": "text", "text": "x"}]) == []


def test_split_system_drops_empty_system_content():
    """空 system 消息不进顶层 `system`（上游对空串会挑刺）。"""
    system, rest = go_client._split_system([
        {"role": "system", "content": ""},
        {"role": "user", "content": "hi"},
    ])
    assert system == ""
    assert len(rest) == 1


def test_anthropic_body_preserves_markers_mid_system_thinking_and_tool_images():
    marker = {"type": "ephemeral", "ttl": "1h"}
    tool_marker = {"type": "ephemeral"}
    payload = {
        "messages": [
            {"role": "system", "content": 42},
            {"role": "system", "content": [
                "junk", {"text": 1},
                {"type": "text", "text": "lead"},
                {"type": "text", "text": ""},
            ]},
            {"role": "system", "content": [
                {"type": "text", "text": " cached", "cache_control": marker},
                {"type": "text", "text": ""},
            ]},
            {"role": "user", "content": "u1"},
            {"role": "system", "content": "mid"},
            {"role": "assistant", "content": "", "reasoning_content": "think",
             "tool_calls": [{"id": "c1", "function": {
                 "name": "f", "arguments": "{}"}, "cache_control": marker}]},
            {"role": "tool", "tool_call_id": "c1", "content": [
                {"type": "text", "text": "res", "cache_control": marker},
                {"type": "image_url", "image_url": {
                    "url": "data:;base64,AAA"}, "cache_control": marker},
            ], "cache_control": tool_marker},
            {"role": "tool", "tool_call_id": "c2", "content": [
                {"type": "text", "text": "plain"}]},
            {"role": "tool", "tool_call_id": "c3", "content": []},
            {"role": "system", "content": [
                {"type": "text", "text": "mid cached", "cache_control": marker}]},
            {"role": "system", "content": ""},
            {"role": "user", "content": [
                "junk", {"type": "audio"},
                {"type": "text", "text": "look", "cache_control": marker},
                {"type": "text", "text": "", "cache_control": marker},
                {"type": "text", "text": ""},
                {"type": "image_url", "image_url": {"url": "https://x/i.png"},
                 "cache_control": marker},
                {"type": "image_url", "image_url": "https://raw/i.png"},
                {"type": "image_url", "image_url": {}},
            ]},
        ],
        "tools": [{"type": "function", "function": {"name": "f"},
                   "cache_control": marker}],
    }
    body = go_client._anthropic_body(payload, "m")
    assert body["system"] == [
        {"type": "text", "text": "lead"},
        {"type": "text", "text": "\n\n"},
        {"type": "text", "text": " cached", "cache_control": marker},
    ]
    assert body["tools"][0]["cache_control"] == marker
    messages = body["messages"]
    assert [m["role"] for m in messages] == [
        "user", "system", "assistant", "user", "system", "user"]
    assert messages[1]["content"] == "mid"
    assert messages[2]["content"] == [
        {"type": "thinking", "thinking": "think", "signature": "coding2api"},
        {"type": "tool_use", "id": "c1", "name": "f", "input": {},
         "cache_control": marker},
    ]
    assert messages[3]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": [
            {"type": "text", "text": "res", "cache_control": marker},
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "AAA"},
             "cache_control": marker},
        ], "cache_control": tool_marker},
        {"type": "tool_result", "tool_use_id": "c2", "content": "plain"},
        {"type": "tool_result", "tool_use_id": "c3", "content": ""},
    ]
    assert messages[4]["content"] == [
        {"type": "text", "text": "mid cached", "cache_control": marker}]
    assert messages[5]["content"] == [
        {"type": "text", "text": "look", "cache_control": marker},
        {"type": "text", "text": "", "cache_control": marker},
        {"type": "image", "source": {"type": "url", "url": "https://x/i.png"},
         "cache_control": marker},
        {"type": "image", "source": {"type": "url", "url": "https://raw/i.png"}},
    ]


def test_anthropic_messages_skips_malformed_tool_calls():
    """assistant 的 tool_calls 里非对象条目跳过（其余块照常）。"""
    payload = {"messages": [{"role": "assistant", "content": "x",
                             "tool_calls": ["nope", {"id": "c1"}]}]}
    body = go_client._anthropic_body(payload, "m")
    assert body["messages"][0]["content"] == [{"type": "text", "text": "x"}]


def test_anthropic_messages_skips_empty_user_message():
    """user 既无文本也无图片 → 不产出空 content 消息。"""
    body = go_client._anthropic_body(
        {"messages": [{"role": "user", "content": ""},
                      {"role": "user", "content": "hi"}]}, "m")
    assert len(body["messages"]) == 1


def test_anthropic_body_image_only_user_message():
    """只有图片的 user 消息也要发（纯图提问是常见形态）。"""
    body = go_client._anthropic_body({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}}]}]}, "m")
    assert body["messages"][0]["content"] == [
        {"type": "image", "source": {"type": "url", "url": "https://x/y.png"}}]


def test_gemini_tools_skips_bad_description_and_schema():
    """description 非字符串 / parameters 非对象 → 不写这两个键。"""
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"function": {"name": "f", "description": 1, "parameters": []}}],
    }
    body = go_client._gemini_body(payload, "m")
    assert body["tools"] == [{"functionDeclarations": [{"name": "f"}]}]


def test_gemini_body_skips_message_without_parts():
    """既无文本也无 tool_call 的消息不产出 contents 条目。"""
    body = go_client._gemini_body(
        {"messages": [{"role": "user", "content": ""},
                      {"role": "user", "content": "hi"}]}, "m")
    assert len(body["contents"]) == 1


def test_usage_from_openai_tolerates_missing_and_bool_fields():
    """缺失字段 / 布尔值都不当成 token 数；无 cost 时不写 credit。"""
    usage = go_client._usage_from_openai({"prompt_tokens": True, "cost": "1"})
    assert usage.input_tokens is None
    assert usage.credit is None
    assert go_client._usage_from_openai({}).cached_tokens is None


def test_usage_from_openai_reads_cached_tokens_and_cost():
    """`prompt_tokens_details.cached_tokens` 与 `cost` 都进中立 Usage。"""
    usage = go_client._usage_from_openai({
        "input_tokens": 1, "output_tokens": 2,
        "prompt_tokens_details": {"cached_tokens": 5}, "cost": 0.25})
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (1, 2, 5)
    assert usage.credit == 0.25


def test_openai_events_ignores_empty_and_malformed_frames():
    """空帧 / 无 choices 的 usage 帧 / 非对象 choice 都不产出事件。"""
    from src.engine.sse import SSEFrame

    assert go_client._openai_events(SSEFrame(event="", data="")) == []
    assert go_client._openai_events(SSEFrame(event="", data='{"choices": ["x"]}')) == []


def test_openai_events_passes_tool_calls_and_skips_bad_finish():
    """delta 里的 tool_calls 原样透传；非字符串 finish_reason 不算结束。"""
    from src.engine.sse import SSEFrame

    frame = SSEFrame(event="", data=json.dumps({"choices": [{
        "delta": {"tool_calls": [{"index": 0, "function": {"name": "f"}}]},
        "finish_reason": 1}]}))
    events = go_client._openai_events(frame)
    assert [e.kind for e in events] == [EventKind.TOOL_CALLS]


def test_anthropic_events_skip_empty_deltas():
    """text / thinking / partial_json 为空或非字符串 → 不产出事件。"""
    from src.engine.sse import SSEFrame

    for delta in ({"type": "text_delta", "text": ""},
                  {"type": "thinking_delta", "thinking": ""},
                  {"type": "input_json_delta", "partial_json": ""}):
        frame = SSEFrame(event="", data=json.dumps(
            {"type": "content_block_delta", "delta": delta}))
        assert go_client._anthropic_events(frame) == []


def test_anthropic_events_unknown_type_returns_empty():
    """未知事件类型（上游新增帧）跳过，不抛。"""
    from src.engine.sse import SSEFrame

    assert go_client._anthropic_events(
        SSEFrame(event="", data=json.dumps({"type": "message_stop"}))) == []


def test_gemini_events_skip_non_dict_parts():
    """parts 里的非对象条目跳过（其余照常解析）。"""
    from src.engine.sse import SSEFrame

    frame = SSEFrame(event="", data=json.dumps({"candidates": [{"content": {
        "parts": ["x", {"text": "hi"}]}}]}))
    assert [e.content for e in go_client._gemini_events(frame)] == ["hi"]


def test_parse_events_dispatches_all_three_families():
    """三族分派：openai 走默认分支，anthropic / gemini 各走自己的解析。"""
    from src.engine.sse import SSEFrame

    openai_frame = SSEFrame(event="", data=json.dumps({"choices": [{
        "delta": {"content": "a"}}]}))
    assert go_client._parse_events("openai", openai_frame)[0].content == "a"
    assert go_client._parse_events("anthropic", SSEFrame(
        event="", data=json.dumps({"type": "message_stop"}))) == []
    assert go_client._parse_events("gemini", SSEFrame(
        event="", data=json.dumps({"candidates": [{"content": {"parts": [
            {"text": "g"}]}}]})))[0].content == "g"


def test_gemini_body_skips_malformed_tool_call_entries():
    """assistant 的 tool_calls 里非对象 / 无 function 的条目跳过。"""
    body = go_client._gemini_body({"messages": [
        {"role": "assistant", "content": "x", "tool_calls": ["nope", {"id": "c"}]},
    ]}, "m")
    assert body["contents"][0]["parts"] == [{"text": "x"}]


def test_openai_events_skips_usage_frame_without_choices():
    """收尾的 `choices: []` + usage 帧只产出 USAGE（不是「空帧丢弃」）。"""
    from src.engine.sse import SSEFrame

    frame = SSEFrame(event="", data=json.dumps(
        {"choices": [], "usage": {"prompt_tokens": 1}}))
    events = go_client._openai_events(frame)
    assert [e.kind for e in events] == [EventKind.USAGE]


def test_gemini_events_empty_payload_is_silent():
    """无 candidates 也无 error 的帧（保活）返回空列表。"""
    from src.engine.sse import SSEFrame

    assert go_client._gemini_events(SSEFrame(event="", data="{}")) == []


def test_openai_events_handles_choice_without_delta():
    """choice 里 delta 不是对象（只有 finish_reason）→ 只出 FINISH。"""
    from src.engine.sse import SSEFrame

    frame = SSEFrame(event="", data=json.dumps(
        {"choices": [{"delta": "nope", "finish_reason": "stop"}]}))
    assert [e.kind for e in go_client._openai_events(frame)] == [EventKind.FINISH]


def test_gemini_events_skips_empty_frame():
    """空帧在 Gemini 族同样返回空列表（与 OpenAI 族同一口径）。"""
    from src.engine.sse import SSEFrame

    assert go_client._gemini_events(SSEFrame(event="", data="")) == []
