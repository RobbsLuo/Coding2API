"""Kiro（AWS CodeWhisperer 血统）私有事件流解析 + 状态码分类。

`runtime.*.kiro.dev/generateAssistantResponse` 回的是 **AWS EventStream**
二进制帧流（`application/vnd.amazon.eventstream`）：每帧 12 字节 prelude
（总长 / 头长 / prelude CRC32）+ 头（`:event-type` / `:message-type` /
`:exception-type` 等）+ JSON 载荷 + 4 字节消息 CRC32。不是 OpenAI SSE，也
不是逐行 JSON。

帧头与载荷字段以 `tests/provider/kiro/fixtures/` 的样本为准：

* `assistantResponseEvent`：`content` / `reasoningText.text` / `modelId`；
* `reasoningContentEvent`：`text` / `reasoningText.text` / `signature`；
* `codeEvent`：`content`；
* `toolUseEvent`：`toolUseId` / `name` / `input`（字符串增量或对象分片，
  也允许一次推多个的数组）；
* `metricsEvent` / `metadataEvent` / `messageMetadataEvent`：用量（`usage` /
  `tokenUsage`）与 `stopReason`；
* `messageStopEvent`：停流标记（可带 `stopReason`）；
* `:message-type=exception|error` 帧：AWS 异常（`:exception-type`）。

`contextUsageEvent` / `meteringEvent` 不做 token 计费换算，直接忽略。
"""

from __future__ import annotations

import json
import struct
import zlib
from typing import Any

from ..base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,
    Usage,
)

#: 额度 / 容量用尽的文案标记（429 判 PLAN 而非 SOFT，按日恢复）。
QUOTA_MARKERS = ("quota", "exhausted", "capacity", "limit exceeded")

PRELUDE_LENGTH = 12
MIN_FRAME_LENGTH = 16
STRING_HEADER_TYPE = 7
MAX_FRAME_LENGTH = 16 * 1024 * 1024

STOP_REASON_FINISH = {
    "TOOL_USE": "tool_calls",
    "MAX_TOKENS": "length",
    "MODEL_CONTEXT_WINDOW_EXCEEDED": "length",
    "CONTENT_FILTERED": "content_filter",
    "GUARDRAIL_INTERVENED": "content_filter",
}

EXCEPTION_STATUS = (
    ("Throttl", 429),
    ("Validation", 400),
    ("ServiceUnavailable", 503),
)


def _crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _parse_headers(raw: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    offset = 0
    while offset < len(raw):
        name_length = raw[offset]
        offset += 1
        name = raw[offset:offset + name_length].decode("utf-8", "replace")
        offset += name_length
        if offset >= len(raw):
            raise UpstreamProtocolViolation("kiro eventstream header truncated")
        header_type = raw[offset]
        offset += 1
        if header_type != STRING_HEADER_TYPE:
            raise UpstreamProtocolViolation(
                f"unsupported kiro eventstream header type {header_type}")
        if offset + 2 > len(raw):
            raise UpstreamProtocolViolation("kiro eventstream header truncated")
        value_length = struct.unpack_from(">H", raw, offset)[0]
        offset += 2
        if offset + value_length > len(raw):
            raise UpstreamProtocolViolation("kiro eventstream header truncated")
        headers[name] = raw[offset:offset + value_length].decode("utf-8", "replace")
        offset += value_length
    return headers


def decode_frame(data: bytes) -> tuple[dict[str, str], dict[str, Any] | None]:
    """一帧完整字节 → (headers, payload)；CRC / 长度 / JSON 非法即协议违规。"""
    if len(data) < MIN_FRAME_LENGTH:
        raise UpstreamProtocolViolation("kiro eventstream frame too short")
    total_length, headers_length, prelude_crc = struct.unpack_from(">III", data, 0)
    if total_length != len(data):
        raise UpstreamProtocolViolation("kiro eventstream frame length mismatch")
    if _crc32(data[:8]) != prelude_crc:
        raise UpstreamProtocolViolation("kiro eventstream prelude CRC mismatch")
    if _crc32(data[:-4]) != struct.unpack_from(">I", data, total_length - 4)[0]:
        raise UpstreamProtocolViolation("kiro eventstream message CRC mismatch")
    headers_end = PRELUDE_LENGTH + headers_length
    if headers_end > total_length - 4:
        raise UpstreamProtocolViolation("kiro eventstream headers overrun")
    headers = _parse_headers(data[PRELUDE_LENGTH:headers_end])
    payload_raw = data[headers_end:total_length - 4]
    if not payload_raw.strip():
        return headers, None
    try:
        payload = json.loads(payload_raw)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation(
            f"kiro eventstream payload is not JSON: {error}") from error
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation("kiro eventstream payload is not an object")
    return headers, payload


class FrameDecoder:
    """流式字节 → 完整帧：按 prelude 总长切帧，支持任意分片。"""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> list[tuple[dict[str, str], dict[str, Any] | None]]:
        self._buffer.extend(chunk)
        frames: list[tuple[dict[str, str], dict[str, Any] | None]] = []
        while len(self._buffer) >= 4:
            total_length = struct.unpack_from(">I", self._buffer, 0)[0]
            if total_length < MIN_FRAME_LENGTH or total_length > MAX_FRAME_LENGTH:
                raise UpstreamProtocolViolation(
                    f"kiro eventstream frame length invalid: {total_length}")
            if len(self._buffer) < total_length:
                break
            frame = bytes(self._buffer[:total_length])
            del self._buffer[:total_length]
            frames.append(decode_frame(frame))
        return frames

    def finish(self) -> None:
        """流结束时缓冲区不得残留半帧。"""
        if self._buffer:
            raise UpstreamProtocolViolation("kiro eventstream ended mid-frame")
        self._buffer.clear()


def frame_events(headers: dict[str, str], payload: dict[str, Any] | None
                 ) -> list[Event]:
    """一帧 → 中立事件列表（未知 / 无内容的事件返回空）。"""
    message_type = headers.get(":message-type", "")
    if message_type in ("exception", "error"):
        return [_error_frame(headers, payload)]
    event_type = headers.get(":event-type", "")
    body: Any = payload if payload is not None else {}
    events: list[Event] = []
    if event_type == "assistantResponseEvent":
        content = body.get("content")
        if isinstance(content, str) and content:
            events.append(Event(kind=EventKind.CONTENT, content=content))
        if "reasoningText" in body:
            events.extend(_reasoning_text(body.get("reasoningText")))
    elif event_type == "reasoningContentEvent":
        thought = body.get("text")
        if isinstance(thought, str) and thought:
            events.append(Event(kind=EventKind.REASONING, content=thought))
        if "reasoningText" in body:
            events.extend(_reasoning_text(body.get("reasoningText")))
    elif event_type == "codeEvent":
        content = body.get("content")
        if isinstance(content, str) and content:
            events.append(Event(kind=EventKind.CONTENT, content=content))
    elif event_type == "toolUseEvent":
        raw_tools = body if isinstance(body, list) else [body]
        for raw_tool in raw_tools:
            if isinstance(raw_tool, dict):
                events.append(_tool_event(raw_tool))
    elif event_type in ("metricsEvent", "metadataEvent", "messageMetadataEvent"):
        usage = _event_usage(event_type, body)
        if usage is not None:
            events.append(Event(kind=EventKind.USAGE, usage=usage))
        stop_reason = _stop_reason(body)
        if stop_reason:
            events.append(Event(kind=EventKind.FINISH,
                                finish_reason=STOP_REASON_FINISH.get(
                                    stop_reason, "stop")))
    elif event_type == "messageStopEvent":
        stop_reason = _stop_reason(body)
        if stop_reason:
            events.append(Event(kind=EventKind.FINISH,
                                finish_reason=STOP_REASON_FINISH.get(
                                    stop_reason, "stop")))
    return events


def _reasoning_text(value: Any) -> list[Event]:
    if not isinstance(value, dict):
        return []
    text = value.get("text")
    if isinstance(text, str) and text:
        return [Event(kind=EventKind.REASONING, content=text)]
    return []


def _stop_reason(body: dict[str, Any]) -> str:
    nested = body.get("metadataEvent")
    nested = nested if isinstance(nested, dict) else {}
    message_stop = body.get("messageStopEvent")
    message_stop = message_stop if isinstance(message_stop, dict) else {}
    value = body.get("stopReason") or nested.get("stopReason") or message_stop.get(
        "stopReason")
    return value.upper() if isinstance(value, str) and value else ""


def _tool_event(tool: dict[str, Any]) -> Event:
    raw_input = tool.get("input")
    if isinstance(raw_input, str):
        arguments = raw_input
    else:
        arguments = json.dumps(raw_input if raw_input is not None else {},
                               ensure_ascii=False)
    call: dict[str, Any] = {
        "type": "function",
        "function": {"name": tool.get("name"), "arguments": arguments},
    }
    tool_use_id = tool.get("toolUseId")
    if isinstance(tool_use_id, str) and tool_use_id:
        call["id"] = tool_use_id
    return Event(kind=EventKind.TOOL_CALLS, tool_calls=[call])


def _event_usage(event_type: str, body: dict[str, Any]) -> Usage | None:
    if event_type == "messageMetadataEvent":
        source = body.get("tokenUsage")
    elif event_type == "metricsEvent":
        source = body.get("usage") if isinstance(body.get("usage"), dict) else body
    else:
        source = body.get("usage")
        if not isinstance(source, dict):
            nested = body.get("metadataEvent")
            source = nested.get("usage") if isinstance(nested, dict) else None
    return _usage(source)


def _usage(token_usage: Any) -> Usage | None:
    """用量块 → 中立用量；整块缺失或全空返回 None（不报 0）。"""
    if not isinstance(token_usage, dict):
        return None

    def as_int(*keys: str) -> int | None:
        for key in keys:
            value = token_usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return None

    usage = Usage(
        input_tokens=as_int("uncachedInputTokens", "inputTokens", "prompt_tokens"),
        output_tokens=as_int("outputTokens", "completion_tokens"),
        cached_tokens=as_int("cacheReadInputTokens", "cacheReadTokens",
                             "cache_read_input_tokens"),
        cache_creation_tokens=as_int(
            "cacheWriteInputTokens", "cacheCreationInputTokens",
            "cacheCreationTokens", "cache_creation_input_tokens"),
    )
    if (usage.input_tokens is None and usage.output_tokens is None
            and usage.cached_tokens is None
            and usage.cache_creation_tokens is None):
        return None
    return usage


def _error_frame(headers: dict[str, str],
                 payload: dict[str, Any] | None) -> Event:
    if headers.get(":message-type") == "exception":
        code = headers.get(":exception-type") or "kiro_stream_error"
    else:
        code = headers.get(":error-code") or "kiro_stream_error"
    body = payload or {}
    message = (headers.get(":error-message") or body.get("message")
               or body.get("Message") or code)
    status = next((value for name, value in EXCEPTION_STATUS
                   if name in code), 502)
    return Event(
        kind=EventKind.ERROR,
        error_code=status,
        error_message=str(message),
        error_kind=classify_status(status, str(message)),
    )


def classify_status(status: int, body: bytes | str = b"") -> ErrKind:
    """HTTP 状态码 + 响应体 → 错误分类（流内异常帧按映射后的 status 调）。"""
    text = (body.decode("utf-8", "replace") if isinstance(body, bytes) else body).lower()
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status == 401:
        return ErrKind.DEAD
    if status == 403:
        return ErrKind.RESTRICTED
    if status == 402:
        return ErrKind.CREDIT
    if status == 429:
        if any(marker in text for marker in QUOTA_MARKERS):
            return ErrKind.PLAN
        return ErrKind.SOFT
    return ErrKind.OTHER


__all__ = [
    "EXCEPTION_STATUS",
    "FrameDecoder",
    "PRELUDE_LENGTH",
    "QUOTA_MARKERS",
    "STOP_REASON_FINISH",
    "classify_status",
    "decode_frame",
    "frame_events",
]
