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

import json
from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import ErrKind, Event, EventKind
from ...provider.openai_chunk import openai_events

LABEL = "GitHub Copilot"

#: 400/404 里表示「该模型在本账号/本端点不可用」的响应体 `code`。
#: 这不是请求写错（INVALID），而是「后端没有这个模型」——按 BLOCKED 写
#: (账号, 模型) 负缓存，避免每次请求都白撞一次上游（与 CodeBuddy 11102 同义）。
_MODEL_UNAVAILABLE_CODES = frozenset({"model_not_supported", "unsupported_api_for_model"})

#: message 兜底的宽容子串：命中还不够，必须同时点名模型（见 `_model_unavailable`）。
_MODEL_UNAVAILABLE_MESSAGE_HINTS = (
    "not supported",
    "not accessible via",
    "not available for integrator",
)


def _model_unavailable(body: bytes) -> bool:
    """响应体是否点名「模型不可用」（非 400 的通用请求错误）。"""
    if not body:
        return False
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    if not isinstance(error, dict):
        return False
    if error.get("code") in _MODEL_UNAVAILABLE_CODES:
        return True
    message = error.get("message")
    if not isinstance(message, str):
        return False
    # 宽子串单独出现不足以判「模型不存在」：上游同一族 400 也用 'not supported'
    # 描述「该参数/该能力对本模型不支持」。要求 message 同时点名模型（含模型 id
    # 或英文 model 字样，大小写不敏感），否则判 INVALID 不写负缓存。
    lowered = message.lower()
    if "model" not in lowered:
        return False
    return any(hint in lowered for hint in _MODEL_UNAVAILABLE_MESSAGE_HINTS)


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类（400 系列先看响应体是否点名「模型不可用」）。

    * 401/403 → DEAD（短期 token 过期 / 订阅不再覆盖；重换 token 即恢复）
    * 402 → CREDIT（额度不足）
    * 400/404/422 → 响应体点名模型不可用时 BLOCKED（(账号, 模型) 负缓存，
      由探活隐藏）；否则 INVALID（请求写错，换号无意义）
    * 429 → SOFT（限流，短冷却后换号重试）
    * 5xx / 其余 → OTHER（累计后冷却）
    """
    if status in (401, 403):
        return ErrKind.DEAD
    if status == 402:
        return ErrKind.CREDIT
    if status in (400, 404, 422):
        return ErrKind.BLOCKED if _model_unavailable(body) else ErrKind.INVALID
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
