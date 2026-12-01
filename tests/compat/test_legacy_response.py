"""legacy `/v1/completions` 出站：流式翻译与非流式形状。"""

from __future__ import annotations

import json

from src.compat.legacy.response import (
    LegacyStreamTranslator,
    completion_to_text_completion,
)
from src.compat.openai.response import aggregate
from src.engine.sse import SSE_DONE
from src.provider.base import Event, EventKind, Usage


def _payload(chunk: bytes) -> dict:
    return json.loads(chunk.decode()[len("data: "):])


def test_translate_stream_text_finish_usage_done():
    t = LegacyStreamTranslator("glm-5.2")
    chunks = list(t.translate(Event(kind=EventKind.CONTENT, content="he")))
    chunks += list(t.translate(Event(kind=EventKind.CONTENT, content="llo")))
    chunks += list(t.translate(Event(kind=EventKind.USAGE,
                                     usage=Usage(3, 2))))
    chunks += list(t.translate(Event(kind=EventKind.FINISH, finish_reason="length")))
    assert [_payload(c)["choices"][0]["text"] for c in chunks[:2]] == ["he", "llo"]
    for chunk in chunks[:2]:
        payload = _payload(chunk)
        assert payload["object"] == "text_completion"
        assert payload["model"] == "glm-5.2"
        assert payload["choices"][0]["logprobs"] is None
        assert payload["choices"][0]["finish_reason"] is None
    finish, usage, done = _payload(chunks[2]), _payload(chunks[3]), chunks[4]
    assert finish["choices"][0]["finish_reason"] == "length"
    assert finish["choices"][0]["text"] == ""
    assert usage["choices"] == []
    assert usage["usage"]["prompt_tokens"] == 3
    assert usage["usage"]["completion_tokens"] == 2
    assert done == SSE_DONE
    assert t.done_sent is True


def test_translate_skips_reasoning_tools_and_empty_content():
    t = LegacyStreamTranslator("m")
    assert list(t.translate(Event(kind=EventKind.REASONING, content="think"))) == []
    assert list(t.translate(Event(kind=EventKind.TOOL_CALLS,
                                  tool_calls=[{"id": "c"}]))) == []
    assert list(t.translate(Event(kind=EventKind.CONTENT, content=None))) == []


def test_translate_error_event():
    t = LegacyStreamTranslator("m")
    chunk = list(t.translate(Event(kind=EventKind.ERROR, error_code=1005,
                                   error_message="quota")))[0]
    assert _payload(chunk)["error"]["code"] == 1005
    assert b"[DONE]" not in chunk


def test_finish_without_upstream_done_and_idempotent():
    t = LegacyStreamTranslator("m")
    chunks = list(t.finish())
    assert _payload(chunks[0])["choices"][0]["finish_reason"] == "stop"
    # 上游没报 usage：不补 0 占位
    assert chunks[1] == SSE_DONE
    assert list(t.finish()) == []


def test_finish_after_upstream_finish_emits_nothing():
    t = LegacyStreamTranslator("m")
    list(t.translate(Event(kind=EventKind.FINISH, finish_reason="stop")))
    assert list(t.finish()) == []


def test_keepalive_and_error_frame():
    t = LegacyStreamTranslator("m")
    assert b": " in t.keepalive() or t.keepalive().startswith(b":")
    frame = t.error_frame("boom", "internal_error")
    assert _payload(frame.split(b"\n\n")[0])["error"]["message"] == "boom"
    assert frame.endswith(SSE_DONE)


def test_completion_to_text_completion():
    completion = aggregate([Event(kind=EventKind.CONTENT, content="hello"),
                            Event(kind=EventKind.USAGE, usage=Usage(1, 2)),
                            Event(kind=EventKind.FINISH, finish_reason="stop")], "m")
    result = completion_to_text_completion(completion)
    assert result["object"] == "text_completion"
    assert result["choices"] == [{"index": 0, "text": "hello", "logprobs": None,
                                 "finish_reason": "stop"}]
    assert result["usage"] == completion["usage"]
    assert result["id"] == completion["id"]


def test_completion_to_text_completion_empty():
    result = completion_to_text_completion({})
    assert result["choices"] == [{"index": 0, "text": "", "logprobs": None,
                                 "finish_reason": "stop"}]
    assert result["id"].startswith("cmpl-")
    assert result["model"] == ""
    assert result["usage"] is None
    assert result["created"] > 0
