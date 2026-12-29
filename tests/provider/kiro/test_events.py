"""Kiro 私有 JSON 事件流 → 中立事件 + 错误分类（含 fixture 契约断言）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.kiro.events import classify_status, parse_line

_FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> list:
    text = (_FIXTURES / name).read_text(encoding="utf-8")
    return [event for line in text.splitlines() for event in parse_line(line)]


def test_success_fixture_contract():
    events = _load("chat-success.jsonl")
    assert [e.kind for e in events] == [
        EventKind.CONTENT, EventKind.REASONING, EventKind.TOOL_CALLS, EventKind.USAGE]
    assert events[0].content == "中国"
    assert events[1].content == "让我想想"
    tool = events[2].tool_calls[0]["function"]
    assert tool["name"] == "get_weather"
    assert json.loads(tool["arguments"])["city"] == "beijing"
    usage = events[3].usage
    assert (usage.input_tokens, usage.output_tokens, usage.reasoning_tokens) == (12, 3, 6)


def test_error_fixtures_classify():
    quota = _load("error-quota.jsonl")[0]
    assert quota.kind is EventKind.ERROR
    assert quota.error_code == 429
    assert quota.error_kind is ErrKind.PLAN
    unauth = _load("error-unauth.json")[0]
    assert unauth.error_code == 401
    assert unauth.error_kind is ErrKind.DEAD


def test_parse_line_blank_and_done():
    assert parse_line("") == []
    assert parse_line("   ") == []
    assert parse_line("[DONE]") == []


def test_parse_line_strips_data_prefix():
    events = parse_line('data: {"assistantResponseEvent": {"content": "hi"}}')
    assert events[0].content == "hi"


def test_parse_line_rejects_non_json_and_non_object():
    with pytest.raises(UpstreamProtocolViolation):
        parse_line("{not json")
    with pytest.raises(UpstreamProtocolViolation):
        parse_line("[1, 2, 3]")


def test_empty_content_and_unknown_event_yield_nothing():
    assert parse_line('{"assistantResponseEvent": {"content": ""}}') == []
    assert parse_line('{"assistantResponseEvent": {"content": 5}}') == []
    assert parse_line('{"reasoningContentEvent": {"text": ""}}') == []
    assert parse_line('{"unknownEvent": {}}') == []


def test_tool_event_input_variants():
    none_input = parse_line('{"toolUseEvent": {"name": "f", "input": null}}')[0]
    assert none_input.tool_calls[0]["function"]["arguments"] == "{}"
    obj_input = parse_line('{"toolUseEvent": {"name": "f", "input": {"a": 1}}}')[0]
    assert json.loads(obj_input.tool_calls[0]["function"]["arguments"]) == {"a": 1}


def test_message_metadata_without_usage_yields_nothing():
    assert parse_line('{"messageMetadataEvent": {}}') == []
    assert parse_line('{"messageMetadataEvent": {"tokenUsage": {}}}') == []


def test_usage_falls_back_to_input_tokens():
    event = parse_line(
        '{"messageMetadataEvent": {"tokenUsage": {"inputTokens": 7}}}')[0]
    assert event.usage.input_tokens == 7


def test_error_event_variants():
    none_dict = parse_line('{"error": "boom"}')[0]
    assert none_dict.error_code is None
    assert none_dict.error_message == "boom"
    no_code = parse_line('{"error": {"message": "x"}}')[0]
    assert no_code.error_code is None
    assert no_code.error_message == "x"
    bare = parse_line('{"message": "bad", "reason": "why"}')[0]
    assert bare.error_message == "bad"
    assert bare.error_kind is ErrKind.OTHER


@pytest.mark.parametrize("status,expected", [
    (400, ErrKind.INVALID), (404, ErrKind.INVALID), (422, ErrKind.INVALID),
    (401, ErrKind.DEAD), (403, ErrKind.RESTRICTED), (402, ErrKind.CREDIT),
    (500, ErrKind.OTHER), (429, ErrKind.SOFT),
])
def test_classify_status(status, expected):
    assert classify_status(status, b"") is expected


def test_classify_429_quota_markers_and_str_body():
    assert classify_status(429, "quota exhausted") is ErrKind.PLAN
    assert classify_status(429, b"capacity reached") is ErrKind.PLAN
