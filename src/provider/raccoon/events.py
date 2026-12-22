"""小浣熊 SSE → 中立事件映射 + 错误分类。

协议是标准 OpenAI 流式（`data: {chat.completion.chunk}`、`data: [DONE]`），
共享 `provider/openai_chunk.py` 的解析原语即可。实测补充（2026-11-04）：

* 正文 `delta.content`，思考 `delta.reasoning_content`（`sn-glm-5-3` 实测），
  同一帧可能同时带正文与 `finish_reason` → 用 `openai_events`；
* `usage` 只在带了 `stream_options.include_usage` 的末帧出现（没有就完全没有）；
* 每个 chunk 都带 `model` 回显——本渠道用它防「未知模型静默回落默认模型」；
* 错误信封是 `{"error": {"code": "...", "message": "..."}}`，`code` 是**字符串**
  （`user_model_rate_limited`），不是数字。

分类口径（都有真机证据）：

| 现象 | 分类 | 理由 |
|---|---|---|
| 401 / 403 + 身份校验失败 | `DEAD` | 会话 JWT 过期或被撤销，只能重新登录后重贴 |
| `200009` | `DEAD` | 登录态失效需重登；只认 `"code": N` 键值，不搜裸数字 |
| 中文「请重新登录」「凭证已失效」等文案 | `DEAD`（仅 401/403）/ 临时错误 | 文案过宽，需鉴权上下文 |
| `1000007`（额度/积分耗尽） | `CREDIT` | 等次日积分恢复，不硬禁用；同样只认 `"code": N` |
| `200108` / `200109`（账号级风控） | `RESTRICTED` | 上游把整号定性为异常调用，换号换模型都无效 |
| 402 / 余额不足（points、积分、insufficient、balance） | `CREDIT` | 等次日积分发放，不是凭证坏了 |
| 429 + `user_model_rate_limited` | `CONCURRENCY` | 账号×模型频率窗口：中位恢复 25min，封顶 30min |
| 429 其他 | `SOFT` | 账号级短限流 |
| 400 / 404 / 422 | `INVALID` | 请求或模型名不对，换号无用 |
| 5xx | `OTHER` | 上游故障，累计 3 次冷却 |

风控码必须拦在 429 之前：它们的 HTTP 状态也是 429，且正文带
`"type":"rate_limit_error"`，按限流处置会落成**模型级 30min 冷却**——换个
模型立刻又能打同一个已被定性的账号，等于主动延长封禁（2026-11-30 实测：
`cred_313036d7c7654a03` 09:30 被判 200109，冷却 30min 到期后又连撞两次）。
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
    body_text,
    business_codes,
)
from ..openai_chunk import openai_events, usage_from_openai

#: 账号级风控的业务码（`"code"` 键值形态，见 `base.business_codes`）。
#:
#: * `200108`「系统检测到当前账号存在异常调用，模型调用功能已暂时受限」——上游
#:   实测封禁分双峰：一簇 ≤60min，主体 4~12h，最长 870min（n=36，无一超过 24h）；
#: * `200109`「检测到异常调用或非官方客户端访问，账号已临时限制使用，限制将在
#:   几小时后自动解除，期间不支持提前恢复」——更重的一档，但我们自己**没有**
#:   实测封禁时长，按「几小时」取保守下沿。
#:
#: 两者都是账号级判定：换号、换模型、重登都无效，只能等上游自行解除。
_RISK_CONTROL_CODES = frozenset({200108, 200109})
#: 风控文案兜底：上游只给人类可读文案时用。**只认这两句**，不做「异常调用」
#: 这类宽匹配——用户回显内容里出现同样的词就会把一次普通 400 判成账号封禁。
_RISK_CONTROL_PHRASES = ("存在异常调用", "检测到异常调用", "非官方客户端")
#: `200108` 的冷却下界（调用方用它填 `UpstreamHTTPError.retry_at`）。
#:
#: 两个风控码共用同一个 `ErrKind.RESTRICTED`，但封禁时长不是一回事：调度器给的
#: raccoon 下界是 `200109` 的 3h，`200108` 实测中位 6.5h、24/36 落在 8h 内，
#: 按 3h 去探等于在「还封着」的时候再撞一次，而那次探路本身就是新的「异常调用」。
#: 故 200108 在 raise 时把恢复时刻写明，由 `scheduler.clamp_retry_at` 采纳
#: （12h > 3h 下界，且仍受 24h 上界约束）。
RISK_CONTROL_RETRY_HINT_SECONDS = 12 * 3600
#: 429 的频率限流标记（实测 `{"error":{"code":"user_model_rate_limited"}}`）：
#: 这是账号×模型的**分钟级窗口**，不是 CodeArts 那种「在途满了」，冷却封顶
#: 30min（见 scheduler.CONCURRENCY_LONG_WINDOW_PROVIDERS）。
#:
#: 这里**不能**写宽泛的 `rate_limit`：风控码的正文带 `"type":"rate_limit_error"`，
#: 宽匹配会让 200108/200109 在进风控分支前先被判成限流（2026-11-30 的线上误判
#: 正是由此而来）。
_RATE_LIMIT_MARKERS = ("user_model_rate_limited", "请求频率超限")
#: 身份校验失败标记（英文强语义）：会话 JWT 不可用，命中即 DEAD。
_IDENTITY_MARKERS = ("identity could not be verified", "invalid token",
                     "unauthorized", "token authentication failed")
#: 中文身份失效文案：语义过宽，普通业务报错或用户回显命中同一句话就会误杀
#: 健康凭证。仅当响应确实来自鉴权失败路径（HTTP 401/403）且是完整身份失效
#: 提示时才判 DEAD，其余一律降级为临时错误（不硬禁用）。
_IDENTITY_PHRASES = ("登录态已失效", "凭证已失效", "请重新登录")
#: 登录态/凭证失效的业务码：`200009` 需重新登录（`ErrKind.DEAD`）。
#: 只认 `"code": N` 键值形态（`business_codes`），不搜裸数字——用户回显里
#: 出现这六个数字不能把一次普通限流判成凭证失效。
_SESSION_DEAD_CODES = frozenset({200009})
#: 余额/积分不足标记
_CREDIT_MARKERS = ("insufficient", "balance", "points", "积分", "余额")
#: 额度/积分耗尽的业务码：`1000007` 归 `CREDIT`（等次日积分恢复，不硬禁用）。
#: 同样只认 `"code": N` 键值，避免正文裸数字误判。
_CREDIT_CODES = frozenset({1000007})


def parse_frame(frame: SSEFrame) -> list[Event]:
    """一帧 → 若干中立事件（空帧 / `[DONE]` → 空表）。"""
    return openai_events(frame, "Raccoon",
                         reasoning_keys=("reasoning_content", "reasoning"),
                         error_event=_error_event, usage=_usage)


def _error_event(error: dict[str, Any]) -> Event:
    code = error.get("code")
    message = error.get("message")
    return Event(
        kind=EventKind.ERROR,
        error_message=str(message) if message is not None else "",
        error_kind=classify_error(body=error_body(str(code or ""), message)),
    )


def error_body(code: str, message: Any) -> str:
    """流内信封 → 分类用的文本：`{"code": N}` 形态 + 原文。

    数字业务码统一包成 `{"code": 200109}` 再交给 `business_codes` 解析，与
    HTTP 路径完全同源。**不能**只是把 `"200109"` 拼进文本：那样码会躺在正文
    任意位置（用户回显、request id），失去「只认 `"code":` 键值」这层保护，
    一次普通限流就会被判成整号封禁。

    字符串码（`user_model_rate_limited`）本身就是语义，原样拼进来给限流标记
    匹配——它不是业务码，不进 `business_codes`。
    """
    literal = str(code or "").strip()
    if literal.isdigit():
        return f'{{"code": {literal}}} ' + (
            str(message) if message is not None else "")
    return literal + " " + (str(message) if message is not None else "")


def _usage(raw: dict[str, Any]) -> Usage:
    return usage_from_openai(raw)


def _lower(body: bytes | str) -> str:
    if isinstance(body, bytes):
        return body_text(body)
    return body.lower()


def _is_identity_failure(text: str, status: int | None = None) -> bool:
    """身份/凭证失效判定：业务码之外的两档文案判据。

    英文强标记语义明确（`identity could not be verified` 等），直接命中；
    中文文案（`请重新登录` / `凭证已失效` / `登录态已失效`）过宽，只有叠加
    鉴权失败上下文（401/403）才算 DEAD。流内信封（`status=None`）无法证明
    来自鉴权路径，中文文案一律不判 DEAD，交给常规失败统计与冷却。
    """
    if any(marker in text for marker in _IDENTITY_MARKERS):
        return True
    return status in (401, 403) and any(p in text for p in _IDENTITY_PHRASES)


def _is_risk_control(text: str, status: int | None = None) -> bool:
    """账号级风控：业务码 `200108` / `200109`，或点名了那几句文案。

    码走 `business_codes`（只认 `"code": N` 键值形态），不搜裸数字：正文里
    任意位置出现这六个数字（用户回显、request id）都会把一次普通 429 判成
    整号封禁 —— 那是账号级长冷却，误判代价远大于漏判。

    `status` 给定时（HTTP 路径），文案兜底只认风控实际出现的状态码
    （`200` 流内信封 / `403` 风控拒绝 / `429` 限流位）。不设这道闸的话，
    一个含「非官方客户端」字样的 5xx 错误页就会让好号冷却 3h 起。
    流内信封走 `status=None`（必然来自 HTTP 200 的 SSE 帧），直接查文案。
    """
    if business_codes(text) & _RISK_CONTROL_CODES:
        return True
    if status is not None and status not in (200, 403, 429):
        return False
    return any(phrase in text for phrase in _RISK_CONTROL_PHRASES)


def risk_control_retry_at(body: bytes | str, now: int) -> int | None:
    """风控正文 → 该给调度器的恢复时刻；不是 `200108` 时返回 None。

    `200108` 与 `200109` 共用 `ErrKind.RESTRICTED`，但时长不同。上游都不给
    `Retry-After`，`200109` 的「几小时后」太含糊（调度器按 3h 下界处理），
    `200108` 有实测分布（中位 6.5h、24/36 落在 8h 内），故这里给它补一个
    12h 的恢复时刻；`200109` 不补，让调度器用它自己的下界。
    """
    if 200108 not in business_codes(_lower(body)):
        return None
    return now + RISK_CONTROL_RETRY_HINT_SECONDS


def classify_error(body: bytes | str) -> ErrKind:
    """流内错误信封 → 分类（按文本判据，`code` 是字符串或数字）。"""
    text = _lower(body)
    codes = business_codes(text)
    if codes & _SESSION_DEAD_CODES:
        return ErrKind.DEAD
    if _is_identity_failure(text):
        return ErrKind.DEAD
    if _is_risk_control(text):
        return ErrKind.RESTRICTED
    if codes & _CREDIT_CODES:
        return ErrKind.CREDIT
    if any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return ErrKind.CONCURRENCY
    if any(marker in text for marker in _CREDIT_MARKERS):
        return ErrKind.CREDIT
    return ErrKind.OTHER


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码 + 响应体 → 分类。

    先按语义标记判（账号级风控、429 的并发限流、403 的身份失败、余额不足四类
    都在正常状态码里出现），再按裸状态码兜底。

    风控必须先于 429：`200108` / `200109` 的 HTTP 状态就是 429，且正文带
    `"type":"rate_limit_error"`，漏判就会落成模型级短冷却——换个模型立刻又能
    打同一个已被定性的账号。
    """
    text = _lower(body)
    codes = business_codes(text)
    if codes & _SESSION_DEAD_CODES:
        return ErrKind.DEAD
    if _is_risk_control(text, status):
        return ErrKind.RESTRICTED
    if status in (401, 403):
        # 401 一定是凭据问题；403 只有点到「身份校验」才算凭据问题（否则可能是
        # 风控/权限，按请求级处理，不硬禁用一条好凭证）
        if status == 401 or _is_identity_failure(text, status):
            return ErrKind.DEAD
        return ErrKind.REQUEST
    if status == 402 or codes & _CREDIT_CODES:
        return ErrKind.CREDIT
    if status == 429:
        if any(marker in text for marker in _RATE_LIMIT_MARKERS):
            return ErrKind.CONCURRENCY
        return ErrKind.SOFT
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status in (502, 503, 504):
        return ErrKind.OTHER
    return ErrKind.OTHER
