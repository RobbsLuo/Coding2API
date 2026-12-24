"""TRAE SOLO SSE → 中立事件映射。

上游事件序列（实测）：
    event:metadata → event:timing_cost → event:output ×N → event:extra_info
    → event:token_usage → event:done
    event:error 为流内业务错误（1005 = 权益不足）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,
    Usage,
    business_codes,
)

# 有下游语义的事件名；其余（metadata/timing_cost/progress_notice/…）一律跳过。
# 实测 progress_notice 的 data 可能不是 JSON 对象，提前短路避免误判协议违规。
KNOWN_EVENT_NAMES = frozenset({"output", "token_usage", "done", "error"})

# 上游技术常量（来自逆向实测，勿改）
AGENT_HOST = "https://trae-api-cn.mchost.guru"
UG_HOST = "https://api.trae.cn"
OAUTH_HOST = "https://api.trae.com.cn"
CLIENT_ID = "en1oxy7wnw8j9n"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
IDE_VERSION = "0.1.52"
IDE_VERSION_CODE = "20260811"
DEVICE_BRAND = "83DG"
OS_VERSION = "Windows 11 Pro"
FUNCTION = "solo_work_lite"
EP_CHAT = "/api/agent/v3/llm_utils_chat"
EP_MODELS = "/api/ide/v1/get_detail_param"
EP_EXCHANGE = "/cloudide/api/v3/trae/oauth/ExchangeToken"
EP_USER_INFO = "/cloudide/api/v3/trae/GetUserInfo"
EP_CHECKIN_STATUS = "/trae/api/v2/ug/checkin_credits/status"
EP_CHECKIN_CLAIM = "/trae/api/v2/ug/checkin_credits/claim"



def parse_frame(frame: SSEFrame) -> Event | None:
    """单帧 → 中立事件；无内容的心跳/元数据帧返回 None。

    注意：output 帧可能同时携带 response 与 reasoning_content，此处按 content 优先，
    需要两者都保留时用 parse_all_events()。
    """
    name = frame.event.strip()
    if not frame.data:
        return None
    if name not in KNOWN_EVENT_NAMES:
        # metadata / timing_cost / progress_notice 等无下游语义；
        # 实测 progress_notice 的 data 可能不是 JSON 对象，不能解析检查
        return None
    try:
        payload = json.loads(frame.data)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation(f"unparsable SSE data for event {name!r}") from error
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation(f"SSE data for {name!r} is not an object")

    if name == "output":
        return _attach_model(_parse_output(payload), payload)
    if name == "token_usage":
        return _attach_model(Event(kind=EventKind.USAGE, usage=_parse_usage(payload)),
                             payload)
    if name == "done":
        reason = payload.get("finish_reason")
        finish = reason if isinstance(reason, str) else None
        return _attach_model(Event(kind=EventKind.FINISH, finish_reason=finish), payload)
    if name == "error":
        code = payload.get("code")
        message = payload.get("message")
        normalized_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        return _attach_model(Event(
            kind=EventKind.ERROR,
            error_code=normalized_code,
            error_message=message if isinstance(message, str) else None,
            # 分类在解析时定死（单一来源）；executor 直接消费
            error_kind=classify_error_code(normalized_code),
        ), payload)
    # name ∈ KNOWN_EVENT_NAMES，上面分支已穷尽；防御未来新增名字漏写分支
    raise UpstreamProtocolViolation(  # pragma: no cover
        f"unhandled known event {name!r}")


def _is_blank_solo_tool_call(fn: dict) -> bool:
    """无 name 且 arguments 为空（None / 空串 / 空 JSON 串 / 空对象）的噪声增量。

    正常分片续块无 name 但带实际 arguments，必须保留（否则客户端按
    index 拼出的参数 JSON 被截断）；空名且空参才是真正的噪声调用。
    """
    if str(fn.get("name") or "").strip():
        return False
    args = fn.get("arguments")
    return args in (None, "", "{}", {})


def _normalize_solo_tool_call(item: Any) -> dict | None:
    """SOLO tool_call → OpenAI 形状。

    上游流里的 tool_call 用 function_call{name, arguments}（SOLO 协议），
    客户端契约是 OpenAI 的 function{name, arguments}。工具调用按 index 分片：
    首片带 name，后续片只有 arguments 增量——**无 name 但有实际 arguments 的
    续片必须保留**（丢弃会让客户端拿到截断的 JSON 参数 → 工具执行报错 →
    原样重试同一轮 → 死循环）。只丢弃无 name 且 arguments 为空的噪声条目。
    """
    if not isinstance(item, dict):
        return None
    fn = item.get("function_call")
    if not isinstance(fn, dict):
        fn = item.get("function")
    if not isinstance(fn, dict) or _is_blank_solo_tool_call(fn):
        return None
    out = {k: v for k, v in item.items() if k not in ("function", "function_call")}
    out["function"] = fn
    return out


def _named_tool_calls(tool_calls: list) -> list:
    """归一为 OpenAI 形状，剔除空名空参噪声（保留无 name 的参数续片）。"""
    out = []
    for tc in tool_calls:
        normalized = _normalize_solo_tool_call(tc)
        if normalized is not None:
            out.append(normalized)
    return out


def _parse_output(payload: dict) -> Event | None:
    content = payload.get("response")
    reasoning = payload.get("reasoning_content")
    tool_calls = payload.get("tool_calls")

    has_content = isinstance(content, str) and content != ""
    has_reasoning = isinstance(reasoning, str) and reasoning != ""
    tool_calls = _named_tool_calls(tool_calls) if isinstance(tool_calls, list) else tool_calls
    has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0

    if has_tools:
        return Event(kind=EventKind.TOOL_CALLS, tool_calls=tool_calls)
    if has_content:
        return Event(kind=EventKind.CONTENT, content=content)
    if has_reasoning:
        return Event(kind=EventKind.REASONING, content=reasoning)
    return None


def _parse_usage(payload: dict) -> Usage:
    def as_int(key: str) -> int | None:
        value = payload.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    # 缓存命中解析链：OpenAI 惯例（prompt_tokens_details.cached_tokens）→ 顶层
    # cached_tokens 兜底 → TRAE 官方字段 cache_read_input_tokens（实测真实返回该
    # 字段，且未命中时值为 0——0 是有效值必须保留，不能当缺失）。
    details = payload.get("prompt_tokens_details")
    cached = (details or {}).get("cached_tokens") if isinstance(details, dict) else None
    if not isinstance(cached, int) or isinstance(cached, bool):
        cached = as_int("cached_tokens")
    if not isinstance(cached, int) or isinstance(cached, bool):
        cached = as_int("cache_read_input_tokens")

    return Usage(
        input_tokens=as_int("prompt_tokens"),
        output_tokens=as_int("completion_tokens"),
        reasoning_tokens=as_int("reasoning_tokens"),
        cached_tokens=cached,
    )


def parse_all_events(frame: SSEFrame) -> list[Event]:
    """完整映射：一帧拆成多个事件，content 与 reasoning 都不丢。

    TRAE 的 output 帧实测会同时给出 response 与 reasoning_content
    （参考实现 trae2api-web 也是两个都转发）。
    """
    name = frame.event.strip()
    if name != "output" or not frame.data:
        event = parse_frame(frame)
        return [] if event is None else [event]
    try:
        payload = json.loads(frame.data)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation(
            f"unparsable SSE data for event {name!r}") from error
    if not isinstance(payload, dict):
        # output 承载内容语义，data 非对象才是真正的协议违规
        raise UpstreamProtocolViolation(f"SSE data for {name!r} is not an object")

    events: list[Event] = []
    content = payload.get("response")
    reasoning = payload.get("reasoning_content")
    tool_calls = payload.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        named = _named_tool_calls(tool_calls)
        if named:
            events.append(Event(kind=EventKind.TOOL_CALLS, tool_calls=named))
    if isinstance(content, str) and content:
        events.append(Event(kind=EventKind.CONTENT, content=content))
    if isinstance(reasoning, str) and reasoning:
        events.append(Event(kind=EventKind.REASONING, content=reasoning))
    return events


def classify_error_code(code: int | None) -> ErrKind:
    """流内错误码分类。

    TRAE 侧未观测到 6004/11102，但两侧共用同一套 ErrKind 语义；
    这里只把「明确等价」的码映射过去，不臆造未观测的码。

    1005  = 权益不足（PLAN）
    14018 = 余额不足（CREDIT）
    4008  = 请求额度/配额耗尽（实测原文 "Your requests have exceeded the quota."）：
            与 14018 同为「等恢复」语义，冷却到次日签到，避免继续选号失败
    6004  = 模型不可用（MODEL）
    4001  = 参数/模型不可用（实测原文 "the param is invalid"）：换凭证没用，
            跳过该上游 —— 与 classify_status 的 400 分支同一结论。
    4011  = 端点级限流（实测原文 "We're sorry, your requests have exceeded the
            rate limit."，HTTP 200 + 流内 error 帧，无 Retry-After）：按整条
            `llm_utils_chat` 通路对调用方整体拒绝，不是单个账号的额度问题
            （同池零消耗的冷号同样被拒，见 issue #205）。按账号级 OTHER 累计
            → 3 次锁 10min 会把整池号打空、并把人引向「重登 / 换号」这类无效
            动作；这里判 ENDPOINT：零账号惩罚，命中即跳过该渠道（同渠道其余
            号一次都不打）。换号/换模型都无效，只能等上游放开这条通路。
    """
    if code == 1005:
        return ErrKind.PLAN
    if code in (14018, 4008):
        return ErrKind.CREDIT
    if code == 6004:
        return ErrKind.MODEL
    if code == 4001:
        return ErrKind.INVALID
    if code == 4011:
        return ErrKind.ENDPOINT
    return ErrKind.OTHER


# 403 对话通路被拒：上游对旧 llm_utils_chat 明文端点返回
# `{"code":4011,"message":"access_rejected [U002]"}`（issue #292）。
# 这是端点级拒绝，换号/重贴都无效 → RESTRICTED 快速失败、跳过该渠道，
# 不能落 OTHER 触发账号级累计 3 次锁 10min、误换健康号。
# body 里可能同时带业务码 4011，故本判定必须排在 4011→ENDPOINT 之前。
_ACCESS_REJECTED = re.compile(r"access_rejected", re.I)


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类（与 CodeBuddy 侧同序，见其 classify_status 的说明）。

    body 里的业务码经 business_codes() 提取，与流内 classify_error_code 对齐：
    14018/4008 都是配额耗尽 → CREDIT（等签到恢复）。

    HTTP 403 且 body 标识 `access_rejected`：对话通路被上游拒绝（换号/重贴
    无效）→ RESTRICTED，对齐 lingxi 的 PermissionDenied 403→RESTRICTED。
    其余 403 保持既有默认分类。
    """
    text = body.decode("utf-8", errors="replace")
    codes = business_codes(text)
    if status == 403 and _ACCESS_REJECTED.search(text):
        return ErrKind.RESTRICTED
    if 4011 in codes:
        # 端点级限流：TRAE 正常走 HTTP 200 + 流内 error 帧，但同一拒绝也可能
        # 出现在非 2xx 信封里（见 classify_error_code 的 4011 说明）。
        return ErrKind.ENDPOINT
    if status == 402 or 14018 in codes or 4008 in codes:
        return ErrKind.CREDIT
    if 1005 in codes:
        return ErrKind.PLAN
    if status in (400, 404) and 11102 in codes:
        return ErrKind.BLOCKED
    if status == 401:
        return ErrKind.DEAD
    if status == 404:
        return ErrKind.SOFT
    if status == 429:
        return ErrKind.MODEL if 6004 in codes else ErrKind.SOFT
    if status == 400:
        # 4001 = TRAE 的参数/模型不可用（实测 "the param is invalid"）：
        # 换凭证没用 → 跳过该上游；其余 400 同样按请求无效处理
        return ErrKind.INVALID
    return ErrKind.OTHER


def _attach_model(event: Event | None, payload: dict[str, Any]) -> Event | None:
    """把上游自报的模型名挂到事件上（观测用；缺省保持 None）。"""
    model = payload.get("model")
    if event is not None and isinstance(model, str) and model:
        event.model = model
    return event


# 实测 TRAE 只有元数据帧回显真实模型：`metadata.model`（偶发空串）、
# `extra_info.model`（真实模型名）、`timing_cost.provider_model_name`。
# output / done / token_usage 帧都不带 → 由 client 把这里取到的名字贴到后续事件。
_MODEL_HINT_EVENTS = frozenset({"metadata", "timing_cost", "extra_info"})


def frame_model(frame: SSEFrame) -> str | None:
    """元数据帧里回显的真实模型名；缺帧 / 空串 / 坏 JSON 一律 None。"""
    if frame.event.strip() not in _MODEL_HINT_EVENTS or not frame.data:
        return None
    try:
        payload = json.loads(frame.data)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("model", "provider_model_name"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None
