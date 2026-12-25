"""OpenCode Zen SSE → 中立事件映射。

Zen 是标准 OpenAI 流式协议（`data: {chat.completion.chunk}`，`data: [DONE]`
结束），无需私有协议解析。实测要点（2026-09-29）：

* 正文在 `choices[0].delta.content`，思考在 `delta.reasoning_content`；
* `finish_reason` 可能与最后一段正文同帧（同一 chunk 里既有 content 又有
  finish_reason）→ 必须用 `parse_all_events` 才能同时拿到两者；
* `usage` 在收尾的独立帧里给出（`choices: []`），含
  `prompt_tokens_details.cached_tokens`；
* `[DONE]` 之后还有一帧 `{"choices": [], "cost": "0"}`，无下游语义，跳过。

解析宽松：不做完整协议校验，但结构非法（JSON 坏 / 非对象 / choices 非数组）
必须显式失败而非静默，否则会变成「上游坏了但客户端收到空回复」。
"""

from __future__ import annotations

from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,  # noqa: F401 - 测试经本模块访问
    Usage,
)
from ..openai_chunk import openai_event, openai_events, payload_of, usage_from_openai


def parse_frame(frame: SSEFrame) -> Event | None:
    """单帧 → 单个代表性事件；`[DONE]` 与无内容帧返回 None。"""
    payload = payload_of(frame, "Zen")
    return None if payload is None else openai_event(
        payload, error_event=_error_event, usage=_usage)


def parse_all_events(frame: SSEFrame) -> list[Event]:
    """一帧拆成多个事件：同一 chunk 可同时携带正文与 finish_reason。"""
    return openai_events(frame, "Zen", error_event=_error_event, usage=_usage)


# 上下文超限的正文/错误码证据。Zen 上游把「请求 token 超过模型窗口」也回
# HTTP 400 `invalid_request_error`（实测 2026-12-04~25，admin Key 打
# deepseek-v4.1-flash 全部是这个），带 `code: context_length_exceeded` / 文案
# `more tokens than this model's maximum context length allows`。归 INVALID 会
# 让归因面板把「该精简上下文」读成「客户端参数写错」，并按 INVALID 跳过整个
# 上游——所以单独识别成 CONTEXT（与 CodeBuddy 11115 同一口径）。
_CONTEXT_OVERFLOW_MARKS: tuple[str, ...] = (
    "context_length_exceeded",
    "maximum context length",
    "resulted in more tokens than",
)


def _is_context_overflow(text: str) -> bool:
    """错误码/正文是否表示「输入 token 超出模型上下文窗口」。"""
    lowered = text.lower()
    return any(mark in lowered for mark in _CONTEXT_OVERFLOW_MARKS)


def _error_event(error: dict[str, Any]) -> Event:
    """流内错误信封（OpenAI 兼容网关可能返回 `{"error": {...}}`）。

    `error.code` 可能是 int 也可能是字符串（如 `invalid_request_error`）；
    只有 int 才进 error_code，其余按消息分类。上下文超限要单独归 CONTEXT：
    上游把 `context_length_exceeded` 也塞进 `invalid_request_error` 信封。
    """
    raw_code = error.get("code")
    code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    message = error.get("message")
    kind = classify_error_code(code)
    if _is_context_overflow(f"{raw_code or ''} {message or ''}"):
        kind = ErrKind.CONTEXT
    return Event(
        kind=EventKind.ERROR,
        error_code=code,
        error_message=str(message) if message is not None else "",
        error_kind=kind,
    )


def _usage(raw: dict[str, Any]) -> Usage:
    """`usage` 对象 → 中立 Usage；Console 的 `cost` 一并映射成 credit。

    Console 在 `usage` 里直接给本次请求的美元扣费（免费模型与 Go 限额内为 0），
    并在 `usage.opencode` 里给账单来源。对 Zen 来说这是**上游真值**，
    比按 OpenRouter 刊例价估算准得多，故装进 `Usage.credit`（统计侧现有列，
    零 schema 变更）。

    `opencode.estimated` 为真（BYOK：用自己的 provider key，金额是推算值）
    时标 `credit_estimated`，展示层会加 `≈`——与本项目对 Credit 估算的既有
    约定一致。`cost` 缺失或非数值则不填，绝不量化成 0（0 是「免费」的语义）。
    """
    usage = usage_from_openai(raw, credit=True)
    cost = raw.get("cost")
    if (isinstance(cost, (int, float)) and not isinstance(cost, bool)
            and usage.credit is None):
        usage.credit = float(cost)
    info = raw.get("opencode")
    if isinstance(info, dict) and info.get("estimated") is True and usage.credit is not None:
        usage.credit_estimated = True
    return usage


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类。

    Zen 免费层的拒绝来自**请求形状**（UA 版本过低 426 / 门禁 403），不是
    凭证问题；把它归成 DEAD 会把无凭证渠道直接打停，归成 REQUEST 则只
    轮换不惩罚。400 表示模型不可用（如已下线的 free 模型）→ INVALID，
    跳过该渠道而不是冷却虚拟凭证。

    401 是**两套语义**，按响应体证据分流（2026-12-01 实测两种文案）：

    * 匿名档 `Missing API key.`：Zen 无凭证，401 只说明**这个模型需要付费
      key**，不是虚拟凭证失效——归 DEAD 会因一次付费模型请求把整条 zen
      渠道硬禁用，故按 INVALID 跳过；
    * 付费档 `Invalid credential`：key 真废了，归 INVALID 会让它永远留在池里
      每次换号再撞一次，必须按 DEAD 交由刷新任务/人工复活（与 `generic`
      渠道同一纪律）。

    不看状态码、只看正文的原因：`classify` 的协议签名是 `(status, body)`，
    引擎层不会把「这次凭证有没有 key」传进来；而 body 文案是上游自己的口径，
    比在分类器里猜凭证内容更可靠。判不出时保持历史行为（INVALID）。
    """
    if status == 401:
        return _auth_kind(body)
    if status == 429:
        return ErrKind.SOFT
    if status in (400, 404, 422):
        # 上下文超限同样走 400，识别出来归 CONTEXT（换号无用，需精简上下文）。
        if _is_context_overflow(body.decode("utf-8", "ignore")):
            return ErrKind.CONTEXT
        return ErrKind.INVALID
    if status == 403:
        return ErrKind.REQUEST
    return ErrKind.OTHER


# 付费档 key 失效的正文证据。用「否定式词汇 + credential」组合而不是单个
# `credential`：`Missing API key` 那种匿名档文案里也可能出现 key 字样。
_INVALID_CREDENTIAL_MARKS: tuple[str, ...] = (
    "invalid credential", "invalid api key", "incorrect api key",
    "invalid token", "authentication_error",
)


def _auth_kind(body: bytes) -> ErrKind:
    """401 的正文分类：明确的「key 无效」→ DEAD，其余（缺 key / 无正文）→ INVALID。"""
    text = body.decode("utf-8", "ignore").lower()
    if any(mark in text for mark in _INVALID_CREDENTIAL_MARKS):
        return ErrKind.DEAD
    return ErrKind.INVALID


def classify_error_code(code: int | None) -> ErrKind:
    """流内错误码 → 错误分类（仅 int 码；字符串码走 OTHER）。"""
    if code == 401:
        return ErrKind.INVALID
    if code == 429:
        return ErrKind.SOFT
    if code in (400, 404, 422):
        return ErrKind.INVALID
    if code == 403:
        return ErrKind.REQUEST
    return ErrKind.OTHER
