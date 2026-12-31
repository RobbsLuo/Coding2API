"""TRAE create_agent_task 备选通道：请求构造、事件信封解析与 403 回退。

离线 fixture 依据 iJetLi/dsh-providers-hub f3f2fb47 的结论：thought 的正文在
`thought` 字段、思考在 `reasoning_content`、turn_completion 收尾；翻译成同一套
SOLO SSE 后由 parse_all_events 复用，保证与 llm_utils_chat 一致的中立事件。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from src.engine.sse import SSEFrame
from src.provider import base
from src.provider.base import EventKind, Usage
from src.provider.trae import events as trae_events
from src.provider.trae.client import TraeClient, TraeCredential, UpstreamHTTPError
from tests.helpers.sse import parse_frames
from tests.provider.trae._support import fixture


def _client(handler, **kw) -> TraeClient:
    transport = httpx.MockTransport(handler)
    return TraeClient(
        stream_client=httpx.AsyncClient(transport=transport, timeout=None),
        short_client=httpx.AsyncClient(transport=transport, timeout=None), **kw)


def _translate(event: str, data: str) -> SSEFrame | None:
    return trae_events.translate_agent_task_frame(SSEFrame(event=event, data=data))


# ------------------------------------------------------- 事件信封（fixture 契约）

def test_fixture_translates_to_neutral_events():
    events = []
    for frame in parse_frames(fixture("agent-task-basic.sse")):
        translated = trae_events.translate_agent_task_frame(frame)
        if translated is not None:
            events.extend(trae_events.parse_all_events(translated))
    kinds = [e.kind for e in events]
    assert kinds == [EventKind.CONTENT, EventKind.REASONING, EventKind.USAGE, EventKind.FINISH]
    assert next(e for e in events if e.kind is EventKind.CONTENT).content == "中国"
    assert next(e for e in events if e.kind is EventKind.USAGE).usage == Usage(21, 142, 135)
    assert events[-1].finish_reason == "stop"


def test_translate_skips_empty_and_unknown():
    assert _translate("thought", "") is None
    assert _translate("metadata", '{"a":1}') is None


@pytest.mark.parametrize("bad", ["not-json", "[]"])
def test_translate_rejects_bad_payload(bad):
    with pytest.raises(base.UpstreamProtocolViolation):
        _translate("output", bad)


def test_translate_output_fields():
    both = _translate("thought", '{"thought":"t","reasoning_content":"r"}')
    assert both is not None and both.event == "output"
    assert json.loads(both.data) == {"response": "t", "reasoning_content": "r"}
    assert json.loads(_translate("message", '{"content":"c"}').data) == {"response": "c"}
    assert json.loads(_translate("output", '{"response":"x"}').data) == {"response": "x"}
    assert json.loads(_translate("output", '{"reasoning_content":"only"}').data) == {
        "reasoning_content": "only"}
    assert _translate("output", '{"response":""}') is None


def test_translate_error_usage_done():
    err = _translate("error", '{"code":4011,"message":"boom"}')
    assert err.event == "error" and json.loads(err.data) == {"code": 4011, "message": "boom"}
    assert json.loads(_translate("error", '{"msg":"m2"}').data) == {"code": None, "message": "m2"}
    assert json.loads(_translate("token_usage", '{"prompt_tokens":1}').data) == {"prompt_tokens": 1}
    assert json.loads(_translate("token_usage", '{"usage":{"prompt_tokens":2}}').data) == {
        "prompt_tokens": 2}
    assert json.loads(_translate("turn_completion", '{"finish_reason":"end_turn"}').data) == {
        "finish_reason": "stop"}
    assert json.loads(_translate("done", '{"stop_reason":"max_tokens"}').data) == {
        "finish_reason": "length"}
    assert json.loads(_translate("chat_done", "{}").data) == {"finish_reason": "stop"}


# ------------------------------------------------------------- 请求构造

def test_build_agent_task_body_text():
    body = trae_events.build_agent_task_body(
        {"messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}, "there"]},
        ]},
        "glm-5.2", uid="u1", device_id="d1", token="tok", conversation_id="conv-1",
        now=datetime(2026, 12, 24, 0, 0, tzinfo=UTC))
    assert body is not None
    assert body["conversation_id"] == "conv-1"
    assert body["model_name"] == "glm-5.2"
    assert body["user_id"] == "u1" and body["device_id"] == "d1"
    assert body["extra"]["auth_token"] == "tok"
    assert body["user_input"]["messages"][0]["text_content"] == "User: hi\nthere"
    assert json.loads(body["query"])[0]["data"]["content"] == "User: hi\nthere"
    assert body["raw_rules"][0]["content"] == "sys"
    variables = json.loads(body["render_context"]["variables"])
    assert variables["powered_by"] == "glm-5.2"
    assert variables["custom_agent_prompt"] == "sys"


def test_build_agent_task_body_defaults():
    body = trae_events.build_agent_task_body(
        {"messages": [{"role": "user", "content": "hi"}]}, "m")
    assert body is not None
    assert body["conversation_id"]  # 自动生成 uuid
    assert body["raw_rules"] == []
    assert json.loads(body["render_context"]["variables"])["custom_agent_prompt"] is None
    # 网关准入：available_tool_list 至少 16 条，未声明工具时补占位名
    assert len(body["available_tool_list"]) == trae_events.AGENT_TASK_MIN_AVAILABLE_TOOLS
    assert all(body["available_tool_list"])
    assert body["available_tool_list"][0].startswith("__trae_client_tool_slot_")


def test_available_tool_list_keeps_declared_and_all_over_floor():
    tools = [{"type": "function", "function": {"name": f"t{i}"}}
             for i in range(trae_events.AGENT_TASK_MIN_AVAILABLE_TOOLS + 2)]
    body = trae_events.build_agent_task_body(
        {"messages": [{"role": "user", "content": "q"}], "tools": tools}, "m")
    listed = body["available_tool_list"]
    assert listed == [f"t{i}" for i in range(18)]  # 超过下限不截断、不补占位
    few = trae_events.build_agent_task_body(
        {"messages": [{"role": "user", "content": "q"}],
         "tools": [{"type": "function", "function": {"name": "only"}}]}, "m")
    assert few["available_tool_list"][0] == "only"
    assert len(few["available_tool_list"]) == trae_events.AGENT_TASK_MIN_AVAILABLE_TOOLS


@pytest.mark.parametrize("messages,expected", [
    (None, None), ("x", None), ([], None), (["notdict"], None),
    ([{"role": "system", "content": "s"}], None),
    ([{"role": "user", "content": ""}], "User: "),
    ([{"role": "user"}], "User: "),
    ([{"role": "user", "content": [1, {"foo": 2}, {"text": "ok"}]}], "User: ok"),
])
def test_build_agent_task_body_message_shapes(messages, expected):
    body = trae_events.build_agent_task_body({"messages": messages}, "m")
    if expected is None:
        assert body is None
    else:
        assert body["user_input"]["messages"][0]["text_content"] == expected


def test_seal_unseal_roundtrip():
    salt, nonce = bytes(range(8)), bytes(range(12))
    body, pin, at = trae_events.seal_agent_task_body(
        "hello", salt=salt, nonce=nonce, at=1700000000)
    assert pin == salt.hex() and at == "1700000000"
    assert trae_events.unseal_agent_task_body(body, pin, at) == "hello"


def test_seal_defaults_random_material():
    body, pin, at = trae_events.seal_agent_task_body("hi")
    assert len(bytes.fromhex(pin)) == 8
    assert trae_events.unseal_agent_task_body(body, pin, at) == "hi"


# ------------------------------------------------------------- 客户端通道选择

async def test_agent_task_transport_posts_new_endpoint_and_decrypts():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = request.content
        seen["pin"] = request.headers.get("X-Request-Pin")
        seen["at"] = request.headers.get("X-Requested-At")
        return httpx.Response(200, text=fixture("agent-task-basic.sse"))

    client = _client(handler, chat_transport=lambda: "create_agent_task")
    events = [e async for e in client.stream_chat(
        TraeCredential(access_token="a", uid="u1"),
        {"messages": [{"role": "user", "content": "hi"}]}, "glm-5.2")]
    assert seen["path"] == trae_events.EP_CHAT_AGENT_TASK
    decrypted = trae_events.unseal_agent_task_body(
        seen["body"].decode(), seen["pin"], seen["at"])
    assert json.loads(decrypted)["model_name"] == "glm-5.2"
    kinds = [e.kind for e in events]
    assert EventKind.CONTENT in kinds and kinds[-1] is EventKind.FINISH


async def test_agent_task_falls_back_on_access_rejected(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("create_agent_task"):
            return httpx.Response(
                403, content=b'{"code":4011,"message":"access_rejected [U002]"}')
        assert request.url.path == "/api/agent/v3/llm_utils_chat"
        return httpx.Response(200, text=fixture("chat-basic.sse"))

    client = _client(handler, chat_transport=lambda: "create_agent_task")
    with caplog.at_level(logging.WARNING):
        events = [e async for e in client.stream_chat(
            TraeCredential(access_token="a"),
            {"messages": [{"role": "user", "content": "hi"}]}, "glm-5.2")]
    assert [e.kind for e in events][-1] is EventKind.FINISH
    assert any("回退 llm_utils_chat" in r.message for r in caplog.records)


@pytest.mark.parametrize("status,body", [(500, b"boom"), (403, b'{"code":500}')])
async def test_agent_task_non_rejected_error_does_not_fall_back(status, body):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(status, content=body)

    client = _client(handler, chat_transport=lambda: "create_agent_task")
    with pytest.raises(UpstreamHTTPError):
        [e async for e in client.stream_chat(
            TraeCredential(access_token="a"),
            {"messages": [{"role": "user", "content": "hi"}]}, "m")]
    assert calls == [trae_events.EP_CHAT_AGENT_TASK]


async def test_agent_task_empty_messages_is_protocol_violation():
    client = _client(lambda request: httpx.Response(200, text=""),
                     chat_transport=lambda: "create_agent_task")
    with pytest.raises(base.UpstreamProtocolViolation):
        [e async for e in client.stream_chat(
            TraeCredential(access_token="a"), {"messages": []}, "m")]


# ------------------------------------------------- 对齐参考 f3f2fb47 的请求/头契约

def test_agent_task_headers_match_reference():
    from src.provider.trae.client import agent_task_headers
    from src.provider.trae.credential import TraeCredential as Cred
    headers = agent_task_headers(
        Cred(access_token="tok", uid="u1"), pin="p1", at="1700000000",
        now_ms=1700000000123, trace="a" * 32)
    assert headers["User-Agent"] == "TraeClient/TTNet"
    assert headers["App-Version"] == "3.4.38"
    assert headers["X-Ide-Version-Code"] == "20261124"
    assert headers["X-Ide-Version-Type"] == "stable"
    assert headers["X-Plugin-Channel"] == "stable_cn"
    assert headers["Package-Type"] == "stable_cn"
    assert headers["X-Device-Cpu"] == "Intel"
    assert headers["X-Device-Brand"] == "All%20Series"
    assert headers["X-User-Region"] == "CN"
    assert headers["X-Harness"] == "1"
    assert headers["X-Bridge-Transport"] == "aha"
    assert headers["X-Agent-Host-Type"] == "0"
    assert headers["X-Lgw-Req-Sdk-Type"] == "3"
    assert headers["X-Custom-Trace-Id"] == "a" * 32
    span = headers["Traceparent"].split("-")[2]
    assert headers["X-Helios"] == f"1:{'a' * 32}:{span}"
    assert headers["X-Medusa"] == "m" + span
    assert headers["Traceparent"].startswith("00-" + "a" * 32 + "-")
    assert headers["X-Flow-Traceparent"].startswith("04-" + "a" * 32 + "-")
    assert headers["X-Request-Id"].startswith("req_")
    assert headers["X-Trae-Request-Id"]
    assert headers["X-Request-Pin"] == "p1"
    assert headers["X-Requested-At"] == "1700000000"
    assert headers["X-Requested-At-Ms"] == "1700000000123"
    with_ids = agent_task_headers(
        Cred(access_token="tok", uid="u1", machine_id="m1", device_id="123456"),
        pin="p", at="1")
    assert with_ids["X-Machine-Id"] == "m1" and with_ids["X-Device-Id"] == "123456"
    bare_cred = agent_task_headers(Cred(access_token=""), pin="p", at="1")
    assert "X-Device-Id" not in bare_cred
    generated = agent_task_headers(Cred(access_token="tok"), pin="p", at="1")
    assert len(generated["X-Custom-Trace-Id"]) == 32
    assert generated["X-Requested-At-Ms"].isdigit()


def test_build_agent_task_body_tools_and_followup():
    payload = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "lookup", "arguments": {"x": 1}}},
                {"id": "c2", "function": {"name": "noargs"}},
                {"foo": "bar"},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "res"},
            {"role": "function", "name": "noargs", "content": "res2"},
        ],
        "tools": [
            {"type": "function", "function": {
                "name": "lookup", "description": "d",
                "parameters": {"$schema": "x", "$id": "y", "properties": {
                    "q": {"type": "array"}, "r": {"type": ["object", "null"]},
                    "s": {"type": "object", "properties": {}},
                    "t": {"minimum": 0},
                    "u": {"anyOf": [{"type": "string"}],
                          "additionalProperties": {"type": "object"}},
                }}}},
            {"name": "bare", "parameters": "not-dict"},
            {"type": "function", "function": {"name": ""}},
            "skip",
            {"name": "nodict-type", "parameters": {"properties": {"a": {"type": "string"}}}},
            {"name": "strtype", "parameters": {"type": "string", "required": ["a"]}},
            {"name": "othertype", "parameters": {"type": "string"}},
            {"name": "lookup"},
        ],
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
        "reasoning_effort": "high",
    }
    body = trae_events.build_agent_task_body(payload, "m", uid="u", device_id="d")
    assert body is not None
    assert body["reasoning_effort_level"] == "high"
    names = body["mcp_tool_name"]["client"]
    assert names == ["lookup"]
    tool = body["mcp_tool_list"][0]["tools"][0]
    assert tool["full_label"] == "client_lookup" and tool["description"] == "d"
    schema = json.loads(tool["input_schema"])
    assert "$schema" not in schema and "$id" not in schema
    assert schema["properties"]["q"]["items"] == {"type": "object", "properties": {}}
    assert schema["properties"]["r"]["properties"] == {}
    assert schema["properties"]["t"] == {"minimum": 0}  # 带约束关键字不补 type
    assert schema["properties"]["u"]["additionalProperties"] == {"type": "object", "properties": {}}
    prompt = body["user_input"]["messages"][0]["text_content"]
    assert "Available tools: lookup." in prompt
    assert "run_mcp" in prompt and "[System]" in prompt
    assert "Assistant called tool lookup" in prompt and "Assistant called tool noargs" in prompt
    assert "Tool result (call_id=c1, name=lookup)" in prompt
    assert "Tool result (call_id=, name=noargs)" in prompt
    assert "foo" not in prompt  # 非 dict tool_call 跳过

    bare = trae_events.build_agent_task_body(
        {"messages": [{"role": "user", "content": "q"}], "tools": [
            {"name": "bare", "parameters": "x"},
            {"name": "nodict-type", "parameters": {"properties": {"a": {"type": "string"}}}},
            {"name": "strtype", "parameters": {"type": "string", "required": ["a"]}},
            {"name": "othertype", "parameters": {"type": "string"}},
        ]}, "m")
    tools = bare["mcp_tool_list"][0]["tools"]
    schemas = {t["name"]: json.loads(t["input_schema"]) for t in tools}
    assert schemas["bare"] == {"type": "object", "properties": {}}
    assert schemas["nodict-type"]["type"] == "object" and schemas["nodict-type"]["properties"]
    assert schemas["strtype"]["properties"] == {} and schemas["strtype"]["required"] == ["a"]
    assert schemas["othertype"] == {"type": "object", "properties": {}}
    assert "reasoning_effort_level" not in bare

    extra = trae_events.build_agent_task_body(
        {"messages": [
            {"role": "system", "content": ""},
            {"role": "assistant", "tool_calls": [1]},
            {"role": "weird", "content": "w"},
        ], "tools": [{"name": "x", "parameters": {"description": "d"},
                      "description": "x"}]}, "m")
    assert extra["mcp_tool_name"]["client"] == ["x"]
    assert "weird: w" in extra["user_input"]["messages"][0]["text_content"]
    assert extra["raw_rules"] == []
    assert json.loads(extra["mcp_tool_list"][0]["tools"][0]["input_schema"]) == {
        "description": "d", "type": "object", "properties": {}}

    nested = trae_events._sanitize_tool_schema(
        {"type": "object", "properties": {"a": 5}}, root=False)
    assert nested["properties"]["a"] == 5


@pytest.mark.parametrize("choice,expected", [
    ("none", []), ("auto", ["a", "b"]), ("a", ["a"]),
    ({"type": "none"}, []), ({"type": "auto"}, ["a", "b"]),
    ({"type": "function", "name": "b"}, ["b"]),
    ({"type": "function", "function": {}}, ["a", "b"]),
    ({"type": "weird"}, ["a", "b"]), (None, ["a", "b"]), (123, ["a", "b"]),
])
def test_offered_tools_variants(choice, expected):
    body = trae_events.build_agent_task_body(
        {"messages": [{"role": "user", "content": "q"}],
         "tools": [{"name": "a"}, {"name": "b"}, {"name": "a"}],
         "tool_choice": choice}, "m")
    assert body["mcp_tool_name"].get("client", []) == expected
    if not expected:
        assert body["mcp_tool_list"] == []


def test_build_agent_task_body_effort_variants():
    for effort in ("off", "none", "  ", None, 5):
        body = trae_events.build_agent_task_body(
            {"messages": [{"role": "user", "content": "q"}],
             "reasoning_effort": effort}, "m")
        assert "reasoning_effort_level" not in body


def test_message_text_variants():
    assert trae_events._message_text(None) == ""
    assert trae_events._message_text(5) == ""
    assert trae_events._message_text([
        {"type": "image_url"}, {"image_url": "x"}, {"type": "input_text", "text": "t"},
        {"text": "u"}, {"type": "other"}, 3, None,
    ]) == "[历史图片]\n[历史图片]\nt\nu"
