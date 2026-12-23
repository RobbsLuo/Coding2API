"""COD-316：上游未发终态即断流（truncated）时按出口协议补 error 帧，不伪造 stop。"""

from __future__ import annotations

import json

import pytest

from src.compat.anthropic.response import AnthropicStreamTranslator
from src.compat.gemini.response import GeminiStreamTranslator
from src.compat.openai.response import StreamTranslator
from src.compat.responses.response import ResponsesStreamTranslator
from src.provider.base import Event, EventKind, Usage
from tests.engine._fallback_support import ScriptedProvider, add_credential, make_executor
from tests.helpers.chat import chat_request


def _providers_no_finish():
    provider = ScriptedProvider("codebuddy", [[
        Event(kind=EventKind.CONTENT, content="part"),
        Event(kind=EventKind.USAGE, usage=Usage(11, 22, 0)),
    ]])
    return {"codebuddy": provider}


@pytest.mark.asyncio
async def test_truncated_stream_emits_openai_error_frame_not_finish(repo):
    credentials, db = repo
    add_credential(credentials, "codebuddy", "t")
    executor = make_executor(_providers_no_finish(), credentials,
                             {"chat": ("glm-5.2",)})
    frames = [f async for f in executor.stream(chat_request("glm-5.2"),
                                               username="u",
                                               translator=StreamTranslator("glm-5.2"))]
    body = b"".join(frames).decode()
    assert '"finish_reason": "stop"' not in body
    assert '"finish_reason": "length"' not in body
    assert '"code": "truncated_stream"' in body
    assert body.count("data: [DONE]") == 1
    db.close()


@pytest.mark.asyncio
async def test_truncated_stream_emits_anthropic_error_frame(repo):
    credentials, db = repo
    add_credential(credentials, "codebuddy", "t")
    executor = make_executor(_providers_no_finish(), credentials,
                             {"chat": ("glm-5.2",)})
    frames = [f async for f in executor.stream(
        chat_request("glm-5.2"), username="u",
        translator=AnthropicStreamTranslator("glm-5.2"))]
    body = b"".join(frames).decode()
    assert body.count("event: error") == 1
    assert "message_stop" not in body
    assert "message_delta" not in body
    db.close()


@pytest.mark.asyncio
async def test_truncated_stream_emits_gemini_error_frame(repo):
    credentials, db = repo
    add_credential(credentials, "codebuddy", "t")
    executor = make_executor(_providers_no_finish(), credentials,
                             {"chat": ("glm-5.2",)})
    frames = [f async for f in executor.stream(
        chat_request("glm-5.2"), username="u",
        translator=GeminiStreamTranslator("glm-5.2"))]
    payloads = [json.loads(f.decode().removeprefix("data: "))
                for f in frames if f.startswith(b"data: ")]
    assert any("error" in p for p in payloads)
    assert not any("finishReason" in (p.get("candidates") or [{}])[0]
                   for p in payloads if "candidates" in p)
    assert "error" in payloads[-1]
    db.close()


@pytest.mark.asyncio
async def test_truncated_stream_emits_responses_failed_event(repo):
    credentials, db = repo
    add_credential(credentials, "codebuddy", "t")
    executor = make_executor(_providers_no_finish(), credentials,
                             {"chat": ("glm-5.2",)})
    frames = [f async for f in executor.stream(
        chat_request("glm-5.2"), username="u",
        translator=ResponsesStreamTranslator("glm-5.2"))]
    body = b"".join(frames)
    assert b"response.failed" in body
    assert b"response.completed" not in body
    db.close()


@pytest.mark.asyncio
async def test_normal_finish_still_closes_without_error_frame(repo):
    """未截断路径不变：正常 finish 仍走 finish()，无新增错误帧。"""
    credentials, db = repo
    add_credential(credentials, "codebuddy", "t")
    provider = ScriptedProvider("codebuddy", [[
        Event(kind=EventKind.CONTENT, content="ok"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ]])
    executor = make_executor({"codebuddy": provider}, credentials,
                             {"chat": ("glm-5.2",)})
    frames = [f async for f in executor.stream(
        chat_request("glm-5.2"), username="u",
        translator=StreamTranslator("glm-5.2"))]
    body = b"".join(frames).decode()
    assert '"finish_reason": "stop"' in body
    assert '"error"' not in body
    db.close()
