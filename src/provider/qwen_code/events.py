"""Qwen Code 上游 SSE 帧 → 中立事件 + 状态码分类。

`chat.qwen.ai/api/v2/chat/completions` 是**标准 OpenAI 形状**的 SSE（`delta`、
`usage`、`[DONE]` 收尾），故帧解析直接复用 `provider/openai_chunk.openai_events`。
本模块只放渠道私有的部分：

* 状态码分类：Qwen Code 的 401/403 是 token 过期或被上游收回（判 DEAD，预刷新
  或重登可恢复）；402 是额度；429 是限流；5xx 是上游故障。
* 流内错误信封：上游会把拒绝塞进 200 帧的 `{"error": {...}}`。
"""

from __future__ import annotations

from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import ErrKind, Event, EventKind
from ...provider.openai_chunk import openai_events

LABEL = "Qwen Code"


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类。

    * 401/403 → DEAD（token 失效 / 免费档资格被收回）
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
