"""Anthropic 出口：Event → Anthropic SSE 帧翻译与 completion_to_message。"""

from __future__ import annotations

import json

from src.compat.anthropic.response import AnthropicStreamTranslator, completion_to_message
from src.provider.base import Event, EventKind, Usage


def _drain(*events: Event, model: str = "glm-5.2") -> tuple[AnthropicStreamTranslator, list[str]]:
    translator = AnthropicStreamTranslator(model)
    frames: list[bytes] = []
    for event in events:
        frames.extend(translator.translate(event))
    frames.extend(translator.finish())
    names = [f.decode().split("\n", 1)[0][7:] for f in frames]
    return translator, names

def _drain_names(*events: Event) -> list[str]:
    translator, names = _drain(*events)
    return names

def _payloads(frames: list[bytes]) -> list[dict]:
    return [json.loads(f.decode().split("data: ", 1)[1]) for f in frames]

def test_translator_text_sequence():
    translator, names = _drain(
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.USAGE, usage=Usage(input_tokens=2, output_tokens=3)),
        Event(kind=EventKind.FINISH, finish_reason="stop"))
    assert names == ["message_start", "content_block_start", "content_block_delta",
                     "content_block_stop", "message_delta", "message_stop"]
    assert translator.usage.input_tokens == 2
    assert translator.done_sent is True

def test_translator_reasoning_emits_signature_before_stop():
    _, names = _drain(
        Event(kind=EventKind.REASONING, content="th"),
        Event(kind=EventKind.FINISH, finish_reason="stop"))
    assert "content_block_delta" in names
    assert names.count("content_block_stop") == 1

def test_translator_tool_calls_open_block_per_index():
    translator = AnthropicStreamTranslator("m")
    frames = list(translator.translate(Event(kind=EventKind.TOOL_CALLS, tool_calls=[
        {"index": 0, "id": "c1", "function": {"name": "f", "arguments": '{"a":'}}])))
    frames += list(translator.translate(Event(kind=EventKind.TOOL_CALLS, tool_calls=[
        {"index": 0, "function": {"arguments": "1}"}}])))
    frames += list(translator.translate(Event(kind=EventKind.TOOL_CALLS, tool_calls=[
        {"id": "c2", "function": {"name": "g"}}])))
    text = b"".join(frames).decode()
    assert text.count("event: content_block_start") == 2       # 两个工具块
    assert '"type": "input_json_delta"' in text
    assert '"name": "g"' in text

def test_translator_ignores_empty_events_and_unknown():
    translator = AnthropicStreamTranslator("m")
    assert list(translator.translate(Event(kind=EventKind.CONTENT, content=""))) == []
    assert list(translator.translate(Event(kind=EventKind.REASONING, content=""))) == []
    assert list(translator.translate(Event(kind=EventKind.TOOL_CALLS, tool_calls=[]))) == []
    assert list(translator.translate(Event(kind=EventKind.USAGE))) == []

def test_translator_finish_event_defers_terminal_frames_until_finish():
    translator = AnthropicStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="hi")))
    assert list(translator.translate(
        Event(kind=EventKind.FINISH, finish_reason="stop"))) == []
    assert translator.done_sent is False
    names = [f.decode().split("\n", 1)[0][7:] for f in translator.finish()]
    assert names[-2:] == ["message_delta", "message_stop"]
    assert translator.done_sent is True

def test_translator_usage_after_finish_reaches_message_delta():
    """OpenAI 标准流：FINISH 后的 usage-only chunk 必须进入最终 message_delta。"""
    translator = AnthropicStreamTranslator("m")
    frames: list[bytes] = []
    for event in (
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
        Event(kind=EventKind.USAGE, usage=Usage(input_tokens=7, output_tokens=5)),
    ):
        frames.extend(translator.translate(event))
    frames.extend(translator.finish())
    deltas = [p for p in _payloads(frames) if p["type"] == "message_delta"]
    assert len(deltas) == 1
    assert deltas[0]["usage"] == {"input_tokens": 7, "output_tokens": 5}

def test_translator_finish_event_without_usage_still_closes():
    translator, names = _drain(
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.FINISH, finish_reason="stop"))
    assert names[-2:] == ["message_delta", "message_stop"]
    assert translator.done_sent is True

def test_translator_error_after_pending_finish_emits_error_and_finish_is_noop():
    translator = AnthropicStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="hi")))
    assert list(translator.translate(
        Event(kind=EventKind.FINISH, finish_reason="stop"))) == []
    frames = list(translator.translate(
        Event(kind=EventKind.ERROR, error_message="late")))
    assert frames[0].decode().startswith("event: error")
    assert translator.done_sent is True
    assert list(translator.finish()) == []

def test_translator_finish_without_finish_event_closes_stream():
    translator = AnthropicStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    frames = list(translator.finish())
    names = [f.decode().split("\n", 1)[0][7:] for f in frames]
    assert names[-1] == "message_stop"
    # 已收尾后再 finish 是幂等的
    assert list(translator.finish()) == []

def test_translator_finish_before_any_event_still_emits_start_and_stop():
    translator = AnthropicStreamTranslator("m")
    names = [f.decode().split("\n", 1)[0][7:] for f in translator.finish()]
    assert names == ["message_start", "message_delta", "message_stop"]

def test_translator_error_event_and_frame():
    translator = AnthropicStreamTranslator("m")
    frames = list(translator.translate(Event(kind=EventKind.ERROR,
                                             error_message="boom")))
    assert frames[0].decode().startswith("event: error")
    assert translator.done_sent is True
    assert b"invalid_request_error" in AnthropicStreamTranslator("m").error_frame(
        "bad", "invalid_request")
    assert b"overloaded_error" in AnthropicStreamTranslator("m").error_frame(
        "x", "no_healthy_credential")
    other = AnthropicStreamTranslator("m")
    assert b"api_error" in other.error_frame("x", "weird")
    assert other.done_sent is True
    # 已收尾后的错误帧不再发出
    assert list(other._fail("again")) == []

def test_translator_error_without_message_uses_default():
    translator = AnthropicStreamTranslator("m")
    frames = list(translator.translate(Event(kind=EventKind.ERROR)))
    assert b"upstream error" in frames[0]

def test_translator_keepalive_is_ping_event():
    """Anthropic 心跳是具名 `ping` 事件，不是 SSE 注释帧。

    官方流式规范里 ping 带 `event: ping` + `data: {"type": "ping"}`；只解析
    `event:` 行的客户端会忽略注释帧，长静默下仍会判超时断开。
    """
    assert (AnthropicStreamTranslator("m").keepalive()
            == b'event: ping\ndata: {"type": "ping"}\n\n')

def test_translator_stop_reason_mapping():
    from src.compat.anthropic.response import _stop_reason

    assert _stop_reason("length") == "max_tokens"
    assert _stop_reason("tool_calls") == "tool_use"
    assert _stop_reason("content_filter") == "refusal"
    assert _stop_reason("refusal") == "refusal"
    assert _stop_reason("weird") == "end_turn"

def test_translator_usage_payload_none():
    from src.compat.anthropic.response import _usage_payload

    assert _usage_payload(None) == {"input_tokens": 0, "output_tokens": 0}

def test_usage_payload_splits_cache_read_from_input():
    """内部 input_tokens 含缓存命中（OpenAI 口径），Anthropic 要拆成两笔。"""
    from src.compat.anthropic.response import _usage_payload

    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=2, cached_tokens=6)) == {
            "input_tokens": 4, "output_tokens": 2, "cache_read_input_tokens": 6}

def test_usage_payload_splits_cache_creation_from_input():
    """缓存写入与命中互斥，同样从 input_tokens 扣除并单列。"""
    from src.compat.anthropic.response import _usage_payload

    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=2,
              cache_creation_tokens=4)) == {
            "input_tokens": 6, "output_tokens": 2,
            "cache_creation_input_tokens": 4}
    # 命中与写入同时上报：两笔都从输入里扣，不重复计费
    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=1, cached_tokens=3,
              cache_creation_tokens=4)) == {
            "input_tokens": 3, "output_tokens": 1,
            "cache_read_input_tokens": 3, "cache_creation_input_tokens": 4}
    # 上游没报写入就不补 0 占位
    assert "cache_creation_input_tokens" not in _usage_payload(
        Usage(input_tokens=10, output_tokens=1))


def test_usage_payload_cache_edge_cases():
    from src.compat.anthropic.response import _usage_payload

    # cached=0 不算命中，不补占位字段
    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=1, cached_tokens=0)) == {
            "input_tokens": 10, "output_tokens": 1}
    # 上游数据异常（命中 > 输入）时夹到 0，不出现负输入
    assert _usage_payload(
        Usage(input_tokens=3, output_tokens=1, cached_tokens=9)) == {
            "input_tokens": 0, "output_tokens": 1, "cache_read_input_tokens": 9}
    # 总输入未知（None）时不拆缓存：只报 input=0 会与 cache_read 配成
    # 「整段提示全部命中缓存」，把用量算反——宁可不报命中，也不伪造。
    assert _usage_payload(Usage(cached_tokens=5)) == {
        "input_tokens": 0, "output_tokens": 0}

def test_translator_reuses_open_block_for_consecutive_same_kind():
    """连续同类型增量并入同一个块（不重复 start/stop），已收尾后再收尾是幂等的。"""
    translator = AnthropicStreamTranslator("m")
    frames: list[bytes] = []
    for event in (Event(kind=EventKind.CONTENT, content="a"),
                  Event(kind=EventKind.CONTENT, content="b"),
                  Event(kind=EventKind.REASONING, content="t1"),
                  Event(kind=EventKind.REASONING, content="t2"),
                  Event(kind=EventKind.FINISH, finish_reason="stop"),
                  Event(kind=EventKind.FINISH, finish_reason="stop")):
        frames.extend(translator.translate(event))
    frames.extend(translator.finish())
    names = [f.decode().split("\n", 1)[0][7:] for f in frames]
    assert names.count("content_block_start") == 2
    assert names.count("content_block_stop") == 2
    assert names.count("message_stop") == 1

def test_translator_reopens_same_kind_after_other_block():
    """先文本 → 再思考 → 再文本：第三个文本块要重新开一个（不并入旧块）。"""
    names = _drain_names(
        Event(kind=EventKind.CONTENT, content="a"),
        Event(kind=EventKind.REASONING, content="t"),
        Event(kind=EventKind.CONTENT, content="b"),
        Event(kind=EventKind.FINISH, finish_reason="stop"))
    assert names.count("content_block_start") == 3
    assert names.count("content_block_stop") == 3

def test_content_from_message_covers_all_block_kinds():
    from src.compat.anthropic.response import _content_from_message

    blocks = _content_from_message({
        "content": "x", "reasoning_content": "r",
        "tool_calls": [None, {"id": "c", "function": {"arguments": {"a": 1}}}]})
    assert [b["type"] for b in blocks] == ["thinking", "text", "tool_use"]
    assert blocks[-1]["input"] == {"a": 1}
    assert _content_from_message({}) == []

def test_error_frame_after_finish_is_empty():
    translator = AnthropicStreamTranslator("m")
    list(translator.finish())
    assert translator.error_frame("x", "api_error") == b""

def test_completion_to_message_shapes():
    payload = completion_to_message({
        "model": "glm-5.2",
        "choices": [{"finish_reason": "stop", "message": {"content": "x"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 3}})
    assert payload["type"] == "message" and payload["role"] == "assistant"
    assert payload["content"] == [{"type": "text", "text": "x"}]
    assert payload["stop_reason"] == "end_turn"
    assert payload["usage"] == {"input_tokens": 2, "output_tokens": 3}

def test_completion_to_message_tolerates_missing_fields():
    payload = completion_to_message({"choices": [{"message": {}}]})
    assert payload["content"] == []
    assert payload["usage"] == {"input_tokens": 0, "output_tokens": 0}

def test_completion_to_message_maps_cache_creation():
    payload = completion_to_message({
        "choices": [{"message": {}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                  "prompt_tokens_details": {"cached_tokens": 0,
                                            "cache_creation_tokens": 4}}})
    assert payload["usage"] == {"input_tokens": 6, "output_tokens": 2,
                                "cache_creation_input_tokens": 4}


def test_completion_to_message_maps_cache_read():
    payload = completion_to_message({
        "choices": [{"message": {}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                  "prompt_tokens_details": {"cached_tokens": 6}}})
    assert payload["usage"] == {"input_tokens": 4, "output_tokens": 2,
                                "cache_read_input_tokens": 6}

def test_completion_to_message_ignores_malformed_usage_counts():
    payload = completion_to_message({
        "choices": [{"message": {}}],
        "usage": {"prompt_tokens": True, "completion_tokens": "3",
                  "prompt_tokens_details": 5}})
    assert payload["usage"] == {"input_tokens": 0, "output_tokens": 0}

def test_completion_to_message_ignores_non_int_cached():
    payload = completion_to_message({
        "choices": [{"message": {}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 1,
                  "prompt_tokens_details": {"cached_tokens": "2"}}})
    assert payload["usage"] == {"input_tokens": 4, "output_tokens": 1}

def test_completion_to_message_parses_arguments():
    payload = completion_to_message({"choices": [{"message": {"tool_calls": [
        {"id": "c1", "function": {"name": "f", "arguments": '{"a": 1}'}},
        {"id": "c2", "function": {"name": "g", "arguments": {}}},
        {"id": "c3", "function": {"name": "h", "arguments": "not-json"}},
        {"id": "c4", "function": {"name": "i", "arguments": "[1,2]"}},
        None,
    ]}}]})
    inputs = [b["input"] for b in payload["content"]]
    assert inputs == [{"a": 1}, {}, {}, {}]


def test_usage_payload_emits_thinking_tokens_when_reported():
    from src.compat.anthropic.response import _usage_payload

    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=5, reasoning_tokens=3)) == {
            "input_tokens": 10, "output_tokens": 5,
            "output_tokens_details": {"thinking_tokens": 3}}
    # 0 是明确上报，不是缺失：照常输出，不补占位只在 None 时生效
    assert _usage_payload(
        Usage(input_tokens=10, output_tokens=5, reasoning_tokens=0)) == {
            "input_tokens": 10, "output_tokens": 5,
            "output_tokens_details": {"thinking_tokens": 0}}
    # 上游没报思考 token → 不输出该字段
    assert "output_tokens_details" not in _usage_payload(
        Usage(input_tokens=10, output_tokens=5))


def test_completion_to_message_maps_reasoning_tokens():
    payload = completion_to_message({
        "choices": [{"message": {}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "completion_tokens_details": {"reasoning_tokens": 3}}})
    assert payload["usage"] == {
        "input_tokens": 10, "output_tokens": 5,
        "output_tokens_details": {"thinking_tokens": 3}}


def test_completion_to_message_ignores_missing_or_malformed_reasoning():
    # completion_tokens_details 缺失 / 非对象 / reasoning_tokens 非整数：都不输出
    for usage in (
        {"prompt_tokens": 10, "completion_tokens": 5},
        {"prompt_tokens": 10, "completion_tokens": 5,
         "completion_tokens_details": 7},
        {"prompt_tokens": 10, "completion_tokens": 5,
         "completion_tokens_details": {"reasoning_tokens": "3"}},
    ):
        payload = completion_to_message({
            "choices": [{"message": {}}], "usage": usage})
        assert payload["usage"] == {"input_tokens": 10, "output_tokens": 5}


def test_translator_stream_final_usage_maps_thinking_tokens():
    translator = AnthropicStreamTranslator("m")
    frames: list[bytes] = []
    for event in (
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.USAGE,
              usage=Usage(input_tokens=2, output_tokens=5, reasoning_tokens=3)),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ):
        frames.extend(translator.translate(event))
    frames.extend(translator.finish())
    payloads = _payloads(frames)
    message_delta = [p for p in payloads if p["type"] == "message_delta"][0]
    assert message_delta["usage"] == {
        "input_tokens": 2, "output_tokens": 5,
        "output_tokens_details": {"thinking_tokens": 3}}


def test_translator_stream_final_usage_omits_missing_thinking_tokens():
    translator = AnthropicStreamTranslator("m")
    frames: list[bytes] = []
    for event in (
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.USAGE, usage=Usage(input_tokens=2, output_tokens=5)),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ):
        frames.extend(translator.translate(event))
    frames.extend(translator.finish())
    payloads = _payloads(frames)
    message_delta = [p for p in payloads if p["type"] == "message_delta"][0]
    assert message_delta["usage"] == {"input_tokens": 2, "output_tokens": 5}


def test_anthropic_error_payload_shape_and_code_mapping():
    from src.compat.anthropic.response import (
        _error_type_for,
        anthropic_error_payload,
    )

    assert anthropic_error_payload("bad key", "invalid_api_key", 401) == {
        "type": "error",
        "error": {"type": "authentication_error", "message": "bad key"}}
    cases = {
        "invalid_api_key": "authentication_error",
        "authentication_error": "authentication_error",
        "model_not_found": "not_found_error",
        "not_found": "not_found_error",
        "not_found_error": "not_found_error",
        "no_healthy_credential": "overloaded_error",
        "service_paused": "overloaded_error",
        "egress_unavailable": "overloaded_error",
        "overloaded_error": "overloaded_error",
        "rate_limited": "rate_limit_error",
        "rate_limit": "rate_limit_error",
        "quota_exceeded": "rate_limit_error",
        "rate_limit_error": "rate_limit_error",
        "provider_access_frozen": "permission_error",
        "forbidden": "permission_error",
        "ip_blocked": "permission_error",
        "permission_error": "permission_error",
        "request_too_large": "request_too_large",
        "invalid_request": "invalid_request_error",
        "invalid_credential": "invalid_request_error",
        "unsupported_content_encoding": "invalid_request_error",
        "invalid_request_error": "invalid_request_error",
        "internal_error": "api_error",
        "upstream_unavailable": "api_error",
        "upstream_error": "api_error",
        "api_error": "api_error",
    }
    for code, expected in cases.items():
        assert _error_type_for(code) == expected
    assert _error_type_for("unknown_code") == "api_error"


def test_is_anthropic_messages_path_covers_aliases_and_trailing_slash():
    from src.compat.anthropic.response import is_anthropic_messages_path

    for path in (
        "/v1/messages",
        "/v1/messages/",
        "/anthropic/v1/messages",
        "/anthropic/v1/messages/",
        "/v1/messages/count_tokens",
        "/anthropic/v1/messages/count_tokens",
    ):
        assert is_anthropic_messages_path(path) is True
    for path in ("/v1/chat/completions", "/v1/responses", "/v1/messages/extra",
                 "/api/messages", ""):
        assert is_anthropic_messages_path(path) is False
