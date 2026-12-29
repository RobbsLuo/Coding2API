"""Kiro 私有 EventStream 事件流 → 中立事件 + 错误分类（含 fixture 契约断言）。"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.kiro.events import (
    FrameDecoder,
    classify_status,
    decode_frame,
    frame_events,
)
from src.provider.kiro.events import _parse_headers as parse_headers

_FIXTURES = Path(__file__).parent / "fixtures"


def _load_frames(name: str):
    raw = (_FIXTURES / name).read_bytes()
    decoder = FrameDecoder()
    frames = decoder.feed(raw)
    decoder.finish()
    return frames


def _events(name: str) -> list:
    return [event for headers, payload in _load_frames(name)
            for event in frame_events(headers, payload)]


def _frame(event_type: str, payload: dict, message_type: str = "event") -> bytes:
    def header(name: str, value: str) -> bytes:
        n, v = name.encode(), value.encode()
        return bytes([len(n)]) + n + bytes([7]) + struct.pack(">H", len(v)) + v

    headers = header(":message-type", message_type) + header(":event-type", event_type)
    body = json.dumps(payload, separators=(",", ":")).encode()
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + prelude_crc + headers + body
    return message + struct.pack(">I", zlib.crc32(message) & 0xFFFFFFFF)


def test_success_fixture_contract():
    events = _events("chat-success.eventstream")
    assert [e.kind for e in events] == [
        EventKind.CONTENT, EventKind.REASONING, EventKind.TOOL_CALLS,
        EventKind.USAGE, EventKind.FINISH]
    assert events[0].content == "中国"
    assert events[1].content == "让我想想"
    tool = events[2].tool_calls[0]
    assert tool["id"] == "tool-placeholder-0001"
    assert tool["function"]["name"] == "get_weather"
    assert json.loads(tool["function"]["arguments"])["city"] == "beijing"
    usage = events[3].usage
    assert (usage.input_tokens, usage.output_tokens,
            usage.cached_tokens, usage.cache_creation_tokens) == (12, 3, 4, 2)
    assert events[4].finish_reason == "stop"


def test_error_fixture_classifies_throttling_as_plan():
    events = _events("error-quota.eventstream")
    assert len(events) == 1
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_code == 429
    assert events[0].error_kind is ErrKind.SOFT
    assert "Too many requests" in (events[0].error_message or "")


def test_live_probe_unauth_response_shape_classifies_invalid():
    raw = (_FIXTURES / "error-unauth.json").read_bytes()
    assert classify_status(400, raw) is ErrKind.INVALID
    assert json.loads(raw) == {
        "message": "profileArn is required for this request.", "reason": None}


def test_live_probes_file_shape():
    lines = (_FIXTURES / "live-probes.jsonl").read_text(encoding="utf-8").splitlines()
    probes = {json.loads(line)["probe"] for line in lines}
    assert "runtime_unauth_no_profile" in probes
    assert "oidc_device_authorization_public_client" in probes


def test_decoder_handles_fragmented_bytes_and_rejects_trailing_half_frame():
    raw = _frame("assistantResponseEvent", {"content": "hi"})
    decoder = FrameDecoder()
    assert decoder.feed(raw[:2]) == []
    frames = decoder.feed(raw[2:])
    decoder.finish()
    assert len(frames) == 1
    assert frames[0][0][":event-type"] == "assistantResponseEvent"

    broken = FrameDecoder()
    broken.feed(raw[:5])
    with pytest.raises(UpstreamProtocolViolation):
        broken.finish()


@pytest.mark.parametrize("mutate", [
    lambda b: b[:-1],                                   # 长度不符
    lambda b: b[:8] + bytes([b[8] ^ 0xFF]) + b[9:],     # prelude CRC
    lambda b: b[:-1] + bytes([b[-1] ^ 0xFF]),          # message CRC
    lambda b: b[:12] + bytes([b[12]]) + b"\xff" + b[14:],  # header type
])
def test_decode_frame_rejects_corruption(mutate):
    raw = _frame("assistantResponseEvent", {"content": "hi"})
    with pytest.raises(UpstreamProtocolViolation):
        decode_frame(mutate(raw))


def test_decode_frame_rejects_header_and_payload_errors():
    good = _frame("assistantResponseEvent", {"content": "hi"})
    # prelude 后紧跟 headers 段长度，直接构造头区畸形的帧
    def build(headers_raw: bytes, body_raw: bytes) -> bytes:
        total = 12 + len(headers_raw) + len(body_raw) + 4
        prelude = struct.pack(">II", total, len(headers_raw))
        prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
        message = prelude + prelude_crc + headers_raw + body_raw
        return message + struct.pack(">I", zlib.crc32(message) & 0xFFFFFFFF)

    with pytest.raises(UpstreamProtocolViolation):     # name truncated
        decode_frame(build(b"\x05abc", b""))
    with pytest.raises(UpstreamProtocolViolation):     # unsupported header type
        decode_frame(build(b"\x01a\x00", b""))
    with pytest.raises(UpstreamProtocolViolation):     # value length missing
        decode_frame(build(b"\x01a\x07\x00", b""))
    with pytest.raises(UpstreamProtocolViolation):     # value truncated
        decode_frame(build(b"\x01a\x07\x00\x05ab", b""))
    with pytest.raises(UpstreamProtocolViolation):     # header value runs past header block
        parse_headers(b"\x01a\x07\x00\x05ab")
    with pytest.raises(UpstreamProtocolViolation):     # payload not JSON
        decode_frame(build(b"\x01a\x07\x00\x01b", b"{x"))
    with pytest.raises(UpstreamProtocolViolation):     # payload not object
        decode_frame(build(b"\x01a\x07\x00\x01b", b"[]"))
    with pytest.raises(UpstreamProtocolViolation):     # frame too short
        decode_frame(good[:4])
    # 头区长度声明大于整帧可用区：总长匹配、CRC 合法、但 headers_length 越界
    overrun = bytearray(_frame("assistantResponseEvent", {}))
    struct.pack_into(">I", overrun, 4, len(overrun))
    struct.pack_into(">I", overrun, 8,
                     zlib.crc32(bytes(overrun[:8])) & 0xFFFFFFFF)
    struct.pack_into(">I", overrun, len(overrun) - 4,
                     zlib.crc32(bytes(overrun[:-4])) & 0xFFFFFFFF)
    with pytest.raises(UpstreamProtocolViolation):
        decode_frame(bytes(overrun))
    # 头区长度声明超过帧内可用空间 → headers overrun
    bad = bytearray(good)
    struct.pack_into(">I", bad, 4, len(good))
    prelude = bytes(bad[:8])
    bad[8:12] = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    with pytest.raises(UpstreamProtocolViolation):
        decode_frame(bytes(bad))


def test_decoder_rejects_invalid_length_prefix():
    decoder = FrameDecoder()
    with pytest.raises(UpstreamProtocolViolation):
        decoder.feed(b"\x00\x00\x00\x03")


def test_decode_frame_rejects_truncated_headers_and_non_object_payload():
    good = _frame("assistantResponseEvent", {"content": "hi"})
    with pytest.raises(UpstreamProtocolViolation):
        decode_frame(b"\x00\x00\x00\x20\x00\x00\x00\xff" + good[8:])
    # 构造载荷为数组的合法帧
    bad = _frame("assistantResponseEvent", {"content": "hi"})
    array_body = b"[1,2]"
    headers = bad[12:12 + struct.unpack_from(">I", bad, 4)[0]]
    total = 12 + len(headers) + len(array_body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + prelude_crc + headers + array_body
    raw = message + struct.pack(">I", zlib.crc32(message) & 0xFFFFFFFF)
    with pytest.raises(UpstreamProtocolViolation):
        decode_frame(raw)


def test_empty_payload_and_unknown_event_yield_no_events():
    headers, payload = decode_frame(_frame("messageStopEvent", {}))
    assert payload == {}
    assert frame_events(headers, payload) == []
    # 空载荷帧（payload 段空白）→ payload None
    empty = bytearray(_frame("messageStopEvent", {}))
    body_len = struct.unpack_from(">I", empty, 0)[0]
    del empty[body_len - 6:body_len - 4]          # 去掉 "" 两字节
    struct.pack_into(">I", empty, 0, len(empty))
    prelude = bytes(empty[:8])
    struct.pack_into(">I", empty, 8, zlib.crc32(prelude) & 0xFFFFFFFF)
    struct.pack_into(">I", empty, len(empty) - 4,
                     zlib.crc32(bytes(empty[:-4])) & 0xFFFFFFFF)
    headers, payload = decode_frame(bytes(empty))
    assert payload is None
    headers, payload = decode_frame(_frame("unknownEvent", {"x": 1}))
    assert frame_events(headers, payload) == []
    assert frame_events({":event-type": "assistantResponseEvent"}, None) == []
    assert frame_events({":event-type": "assistantResponseEvent"},
                        {"content": ""}) == []
    assert frame_events({":event-type": "assistantResponseEvent"},
                        {"content": 5}) == []


def test_reasoning_and_code_and_tool_variants():
    events = frame_events({":event-type": "reasoningContentEvent"},
                          {"reasoningText": {"text": "r"}})
    assert events[0].kind is EventKind.REASONING
    events = frame_events({":event-type": "reasoningContentEvent"},
                          {"signature": "sig-only"})
    assert events == []
    events = frame_events({":event-type": "assistantResponseEvent"},
                          {"reasoningText": {"text": "variant"}})
    assert events[0].kind is EventKind.REASONING
    events = frame_events({":event-type": "codeEvent"}, {"content": "code"})
    assert events[0].kind is EventKind.CONTENT
    events = frame_events({":event-type": "codeEvent"}, {})
    assert events == []
    events = frame_events({":event-type": "toolUseEvent"},
                          {"name": "f", "input": None})
    assert events[0].tool_calls[0]["function"]["arguments"] == "{}"
    assert "id" not in events[0].tool_calls[0]
    events = frame_events({":event-type": "toolUseEvent"},
                          {"name": "f", "input": {"a": 1}})
    assert json.loads(events[0].tool_calls[0]["function"]["arguments"]) == {"a": 1}
    events = frame_events({":event-type": "toolUseEvent"},
                          [{"name": "a"}, "skip", {"name": "b"}])
    assert [e.tool_calls[0]["function"]["name"] for e in events] == ["a", "b"]
    assert frame_events({":event-type": "toolUseEvent"}, []) == []
    non_dict = frame_events({":event-type": "toolUseEvent"}, ["skip"])
    assert non_dict == []
    assert frame_events({":event-type": "assistantResponseEvent"},
                        {"reasoningText": "not-a-dict"}) == []
    assert frame_events({":event-type": "reasoningContentEvent"},
                        {"reasoningText": "not-a-dict"}) == []
    # 空 reasoningText 对象也不产出事件（覆盖 _reasoning_text 尾部 return []）
    assert frame_events({":event-type": "assistantResponseEvent"},
                        {"reasoningText": {}}) == []


def test_usage_variants_and_stop_reasons():
    events = frame_events({":event-type": "metricsEvent"},
                          {"inputTokens": 4, "outputTokens": 6})
    assert (events[0].usage.input_tokens, events[0].usage.output_tokens) == (4, 6)
    events = frame_events({":event-type": "metricsEvent"},
                          {"usage": {"prompt_tokens": 1, "completion_tokens": 2}})
    assert events[0].usage.input_tokens == 1
    events = frame_events({":event-type": "messageMetadataEvent"},
                          {"tokenUsage": {"uncachedInputTokens": 7}})
    assert events[0].usage.input_tokens == 7
    assert frame_events({":event-type": "messageMetadataEvent"},
                        {"tokenUsage": {}}) == []
    assert frame_events({":event-type": "metadataEvent"}, {}) == []
    events = frame_events(
        {":event-type": "metadataEvent"},
        {"metadataEvent": {"usage": {"inputTokens": 2}},
         "messageStopEvent": {"stopReason": "TOOL_USE"}})
    assert events[0].usage.input_tokens == 2
    assert events[1].finish_reason == "tool_calls"
    events = frame_events({":event-type": "messageStopEvent"},
                          {"stopReason": "MAX_TOKENS"})
    assert events[0].finish_reason == "length"
    events = frame_events({":event-type": "messageStopEvent"},
                          {"stopReason": "END_TURN"})
    assert events[0].finish_reason == "stop"
    filtered = frame_events({":event-type": "messageStopEvent"},
                            {"metadataEvent": {"stopReason": "CONTENT_FILTERED"}})
    assert filtered[0].finish_reason == "content_filter"
    assert frame_events({":event-type": "messageStopEvent"}, {"x": 1}) == []


def test_exception_and_error_frames():
    events = frame_events({":message-type": "exception",
                           ":exception-type": "ValidationException",
                           ":error-message": "bad"}, None)
    assert events[0].error_code == 400
    assert events[0].error_kind is ErrKind.INVALID
    events = frame_events({":message-type": "exception",
                           ":exception-type": "ServiceUnavailableException"},
                          {"Message": "down"})
    assert events[0].error_code == 503
    assert events[0].error_kind is ErrKind.OTHER
    events = frame_events({":message-type": "error",
                           ":error-code": "ThrottlingException",
                           ":error-message": "slow down"}, None)
    assert events[0].error_code == 429
    assert events[0].error_kind is ErrKind.SOFT
    events = frame_events({":message-type": "error"}, {})
    assert events[0].error_code == 502
    assert events[0].error_message == "kiro_stream_error"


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
