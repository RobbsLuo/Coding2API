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
    assert json.loads(_translate("chat_done", "{}").data) == {"finish_reason": None}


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
    assert body["user_input"]["messages"][0]["text_content"] == "user: hi\nthere"
    assert json.loads(body["query"])[0]["data"]["content"] == "user: hi\nthere"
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


@pytest.mark.parametrize("messages", [
    None, "x", [], ["notdict"], [{"role": "system", "content": "s"}],
    [{"role": "user", "content": ""}],
    [{"role": "user"}],
    [{"role": "user", "content": [1, {"foo": 2}, {"text": "ok"}]}],
])
def test_build_agent_task_body_message_shapes(messages):
    body = trae_events.build_agent_task_body({"messages": messages}, "m")
    if messages == [{"role": "user", "content": [1, {"foo": 2}, {"text": "ok"}]}]:
        assert body["user_input"]["messages"][0]["text_content"] == "user: ok"
    else:
        assert body is None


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
