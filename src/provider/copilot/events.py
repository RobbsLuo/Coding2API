"""GitHub Copilot 上游 SSE 帧 → 中立事件 + 状态码分类。

上游是**标准 OpenAI 形状**（`choices[].delta`、`[DONE]` 收尾），故帧解析直接
复用 `provider/openai_chunk.openai_events`；本模块只放本渠道私有的部分：

* 状态码分类（`classify_status`）：Copilot 的 401/403 是「短期 token 过期或
  GitHub 订阅不再覆盖」，判 DEAD 让预刷新 / 人工重登处理；402/429 是额度与
  限流；5xx 是上游自身故障。
* 流内错误信封（`_error_event`）：Copilot 会把上游拒绝塞进 200 帧的
  `{"error": {...}}`，没有 HTTP 状态码可分类，保留原文供归因。
"""

from __future__ import annotations

from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import ErrKind, Event, EventKind
from ...provider.openai_chunk import openai_events

LABEL = "GitHub Copilot"


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类（不猜 body 语义：Copilot 的错误信封没有稳定码表）。

    * 401/403 → DEAD（短期 token 过期 / 订阅不再覆盖；重换 token 即恢复）
    * 402 → CREDIT（额度不足）
    * 400/404/422 → INVALID（模型不存在 / 请求写错，换号无意义）
    * 429 → SOFT（限流，短冷却后换号重试）
    * 5xx / 其余 → OTHER（累计后冷却）
    """
    if status in (401, 403):
        return ErrKind.DEAD
    if status == 402:
        return ErrKind.CREDIT
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status == 429:
        return ErrKind.SOFT
    return ErrKind.OTHER


def error_event(error: dict[str, Any]) -> Event:
    """流内 `{"error": {...}}` 信封 → 中立 ERROR 事件（不猜账号级冷却）。"""
    raw_code = error.get("code")
    code = (raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool)
            else None)
    message = error.get("message")
    return Event(kind=EventKind.ERROR, error_code=code,
                 error_message=str(message) if message is not None else "")


def parse_events(frame: SSEFrame) -> list[Event]:
    """一帧 → 中立事件（标准 OpenAI chunk，含 error 信封）。"""
    return openai_events(frame, LABEL, error_event=error_event)
