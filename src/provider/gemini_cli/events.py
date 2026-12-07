"""cloudcode-pa（Gemini CLI 免费档）SSE → 中立事件映射 + 错误分类。

本模块**不接渠道**，只钉 fixture 契约（`src/provider/fixtures/gemini_cli/`）：
PROPOSAL §8.4 把 Gemini CLI 免费 OAuth 档列为「协议可做、风控按账号 + IP，
先等 P0 两条跑稳再评估」。契约先落地的意义是——上游信封一旦再变一层（本项目
其余渠道都栽在「形状悄悄变了，只有线上 500 能发现」），样本断言会先红。

协议要点（`POST https://cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse`）：

* 请求体比 Gemini 原生多一层外壳：`{"model": ..., "project": ...,
  "request": {"contents": [...], "generationConfig": {...}}}`，`request` 内才是
  标准 `generateContent` 体；
* 响应体同样多一层：`data: {"response": {...}, "traceId": "..."}`，正文在
  `response.candidates[0].content.parts[].text`；**思考段落是同一 parts 数组里
  带 `"thought": true` 的 part**（不是 OpenAI 的 `reasoning_content` 字段）；
* 结束只有 `finishReason`（`STOP` / `MAX_TOKENS` / `SAFETY` / `RECITATION`），
  **没有** `data: [DONE]` 哨兵，末帧后直接断流；
* 用量在 `response.usageMetadata`（`promptTokenCount` / `candidatesTokenCount`
  / `totalTokenCount` / `thoughtsTokenCount`），逐帧可重复出现。

分类口径（免费档实测/文档语义，接渠道前以真号校准）：

| 现象 | 分类 | 理由 |
|---|---|---|
| 401 `UNAUTHENTICATED` | `DEAD` | OAuth access token 失效，只能重登 |
| 403 `PERMISSION_DENIED` | `RESTRICTED` | Google 按账号/IP/地区拒绝，换号重试无效 |
| 429 带 quota / exhausted / capacity | `PLAN` | 免费额度或该模型容量用尽，按日恢复，不是限流 |
| 429 其他 | `SOFT` | 每分钟请求数窗口，60s 即可 |
| 400 / 404 / 422 | `INVALID` | 请求或模型名不对，换号无用 |
| 其余（5xx 等） | `OTHER` | 上游故障，累计 3 次冷却 |
"""

from __future__ import annotations

import json
from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,
    Usage,
)
from ..openai_chunk import payload_of

#: Gemini 的 `finishReason` → 中立结束原因。
_FINISH = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
}

#: 免费额度/容量用尽（429 `RESOURCE_EXHAUSTED`）的文案标记。按日恢复，故判
#: PLAN 而不是 SOFT：判 SOFT 会在额度用尽后每 60s 白撞一次。
_QUOTA_MARKERS = ("quota", "exhausted", "capacity")


def parse_frame(frame: SSEFrame) -> list[Event]:
    """一帧 → 事件列表（正文 / 思考 / 工具调用 / 用量 / 结束可同帧出现）。"""
    payload = payload_of(frame, "cloudcode-pa")
    if payload is None:
        return []
    error = payload.get("error")
    if isinstance(error, dict):
        return [_error_event(error)]
    return _response_events(_unwrap(payload))


def _unwrap(payload: dict[str, Any]) -> dict[str, Any]:
    """剥掉 `response` 外壳；样本外的裸 Gemini 帧（无外壳）同样接受。"""
    response = payload.get("response")
    if isinstance(response, dict):
        return response
    if "candidates" in payload or "usageMetadata" in payload:
        return payload
    raise UpstreamProtocolViolation("cloudcode-pa frame has no response envelope")


def _response_events(response: dict[str, Any]) -> list[Event]:
    candidates = response.get("candidates") or []
    if not isinstance(candidates, list):
        raise UpstreamProtocolViolation("cloudcode-pa candidates is not a list")
    events: list[Event] = []
    for candidate in candidates:
        events.extend(_candidate_events(candidate))
    usage = _usage(response.get("usageMetadata"))
    if usage is not None:
        events.append(Event(kind=EventKind.USAGE, usage=usage))
    return events


def _candidate_events(candidate: Any) -> list[Event]:
    if not isinstance(candidate, dict):
        raise UpstreamProtocolViolation("cloudcode-pa candidate is not an object")
    events: list[Event] = []
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if parts is not None:
        if not isinstance(parts, list):
            raise UpstreamProtocolViolation("cloudcode-pa parts is not a list")
        for part in parts:
            events.extend(_part_events(part))
    reason = candidate.get("finishReason")
    if reason:
        events.append(Event(kind=EventKind.FINISH,
                            finish_reason=_FINISH.get(reason, str(reason).lower())))
    return events


def _part_events(part: Any) -> list[Event]:
    if not isinstance(part, dict):
        raise UpstreamProtocolViolation("cloudcode-pa part is not an object")
    call = part.get("functionCall")
    if isinstance(call, dict):
        arguments = call.get("args")
        return [Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
            "type": "function",
            "function": {
                "name": call.get("name"),
                "arguments": json.dumps(arguments if arguments is not None else {},
                                         ensure_ascii=False),
            },
        }])]
    text = part.get("text")
    if not isinstance(text, str) or text == "":
        return []
    kind = EventKind.REASONING if part.get("thought") is True else EventKind.CONTENT
    return [Event(kind=kind, content=text)]


def _usage(metadata: Any) -> Usage | None:
    """`usageMetadata` → 中立用量；整块缺失返回 None（不报 0）。"""
    if not isinstance(metadata, dict):
        return None

    def as_int(key: str) -> int | None:
        value = metadata.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    usage = Usage(
        input_tokens=as_int("promptTokenCount"),
        output_tokens=as_int("candidatesTokenCount"),
        reasoning_tokens=as_int("thoughtsTokenCount"),
    )
    if usage.input_tokens is None and usage.output_tokens is None \
            and usage.reasoning_tokens is None:
        return None                       # 三个字段全非整数：整块当没给，不发 0 值
    return usage


def _error_event(error: dict[str, Any]) -> Event:
    message = error.get("message")
    text = str(message or "")
    code = error.get("code")
    return Event(
        kind=EventKind.ERROR,
        error_code=code if isinstance(code, int) and not isinstance(code, bool) else None,
        error_message=text,
        error_kind=classify_status(code if isinstance(code, int) else 0, text),
    )


def classify_status(status: int, body: bytes | str = b"") -> ErrKind:
    """HTTP 状态码 + 响应体 → 分类（流内 `error` 帧用 `code` 当 status 调）。"""
    text = (body.decode("utf-8", "replace") if isinstance(body, bytes) else body).lower()
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status == 401:
        return ErrKind.DEAD
    if status == 403:
        return ErrKind.RESTRICTED
    if status == 429:
        if any(marker in text for marker in _QUOTA_MARKERS):
            return ErrKind.PLAN
        return ErrKind.SOFT
    return ErrKind.OTHER
