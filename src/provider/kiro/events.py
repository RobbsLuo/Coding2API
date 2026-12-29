"""Kiro（CodeWhisperer 血统）JSON 事件流 → 中立事件 + 状态码分类。

Kiro 的 `runtime.*.kiro.dev/generateAssistantResponse` 回的是**私有 JSON 事件
流**（每行一个 JSON 事件对象，键名即事件类型），不是 OpenAI SSE。本模块只做
「一帧 → 中立事件」的映射与错误分类，帧形状以 `tests/provider/kiro/fixtures/`
的脱敏样本为准（协议逆向产出的契约，改动时先改 fixture）。

事件类型（样本内出现过的）：

* `assistantResponseEvent.content` → 正文；
* `reasoningContentEvent.text` → 思考段落；
* `toolUseEvent` → 工具调用（`name` + `input`，input 可能是字符串或对象）；
* `messageMetadataEvent.tokenUsage` → 用量；
* `{"error": {...}}` / 裸 `{"message": ..., "reason": ...}` → 错误。

结束**没有** `[DONE]` 哨兵，末帧后直接断流；FINISH 由客户端在流结束时补。
"""

from __future__ import annotations

import json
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


def parse_line(line: str) -> list[Event]:
    """一行原文 → 事件列表（空行 / `[DONE]` 返回空）。"""
    text = line.strip()
    if not text:
        return []
    if text.startswith("data:"):
        text = text[5:].strip()
    if text == "[DONE]":
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation(f"kiro event is not JSON: {error}") from error
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation("kiro event is not an object")
    return _events(payload)


def _events(payload: dict[str, Any]) -> list[Event]:
    if "error" in payload:
        return [_error_event(payload["error"])]
    if "message" in payload and "reason" in payload:
        return [_error_event(payload)]
    events: list[Event] = []
    assistant = payload.get("assistantResponseEvent")
    if isinstance(assistant, dict):
        content = assistant.get("content")
        if isinstance(content, str) and content:
            events.append(Event(kind=EventKind.CONTENT, content=content))
    reasoning = payload.get("reasoningContentEvent")
    if isinstance(reasoning, dict):
        thought = reasoning.get("text")
        if isinstance(thought, str) and thought:
            events.append(Event(kind=EventKind.REASONING, content=thought))
    tool = payload.get("toolUseEvent")
    if isinstance(tool, dict):
        events.append(_tool_event(tool))
    metadata = payload.get("messageMetadataEvent")
    if isinstance(metadata, dict):
        usage = _usage(metadata.get("tokenUsage"))
        if usage is not None:
            events.append(Event(kind=EventKind.USAGE, usage=usage))
    return events


def _tool_event(tool: dict[str, Any]) -> Event:
    raw_input = tool.get("input")
    if isinstance(raw_input, str):
        arguments = raw_input
    else:
        arguments = json.dumps(raw_input if raw_input is not None else {},
                               ensure_ascii=False)
    return Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
        "type": "function",
        "function": {"name": tool.get("name"), "arguments": arguments},
    }])


def _usage(token_usage: Any) -> Usage | None:
    """`tokenUsage` → 中立用量；整块缺失返回 None（不报 0）。"""
    if not isinstance(token_usage, dict):
        return None

    def as_int(key: str) -> int | None:
        value = token_usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    input_tokens = as_int("uncachedInputTokens")
    if input_tokens is None:
        input_tokens = as_int("inputTokens")
    usage = Usage(input_tokens=input_tokens,
                  output_tokens=as_int("outputTokens"),
                  reasoning_tokens=as_int("reasoningTokens"))
    if (usage.input_tokens is None and usage.output_tokens is None
            and usage.reasoning_tokens is None):
        return None
    return usage


def _error_event(error: Any) -> Event:
    if not isinstance(error, dict):
        return Event(kind=EventKind.ERROR, error_message=str(error))
    code = error.get("code")
    is_code = isinstance(code, int) and not isinstance(code, bool)
    message = error.get("message") or error.get("reason") or ""
    return Event(
        kind=EventKind.ERROR,
        error_code=code if is_code else None,
        error_message=str(message),
        error_kind=classify_status(code if is_code else 0, str(message)),
    )


def classify_status(status: int, body: bytes | str = b"") -> ErrKind:
    """HTTP 状态码 + 响应体 → 错误分类（流内 `error.code` 当 status 调）。"""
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


__all__ = ["QUOTA_MARKERS", "classify_status", "parse_line"]
