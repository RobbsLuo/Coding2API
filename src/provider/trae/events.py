"""TRAE SOLO SSE → 中立事件映射。

上游事件序列（实测）：
    event:metadata → event:timing_cost → event:output ×N → event:extra_info
    → event:token_usage → event:done
    event:error 为流内业务错误（1005 = 权益不足）。
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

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
# 官方桌面客户端对话协议（3.4.x）。上游自 2026-12-23 起对旧 llm_utils_chat 返回
# 403 access_rejected [U002]（2026-12-26 起全量），改打该端点（补齐网关准入头与
# available_tool_list，见下）后正常出字；现为默认通道（参考
# iJetLi/dsh-providers-hub f3f2fb47 + star-power0/Trae2api-cn）。
EP_CHAT_AGENT_TASK = "/api/agent/v3/create_agent_task"
AGENT_TASK_CLIENT_VERSION = "3.4.38"
AGENT_TASK_CLIENT_VERSION_CODE = "20261124"
# 网关准入校验：create_agent_task 还要求请求头带 `X-Helios` / `X-Medusa`，且
# `available_tool_list` 至少有 10 个非空条目；缺任一项一律 403
# `access_rejected [U002]`（与通道/账号无关）。工具不足时补占位名，实测 16 个
# 稳定过审；已声明的工具不能截断，否则同样被拒。
AGENT_TASK_MIN_AVAILABLE_TOOLS = 16
_AGENT_TASK_TOOL_SLOT = "__trae_client_tool_slot_{}"
# 官方桌面客户端 AES-256-GCM 基础密钥：前 8 字节与每请求随机 salt 逐字节异或
# 派生本次会话密钥；pin=盐 hex、at=秒级时间戳（同时是 AAD）。
AGENT_TASK_BASE_KEY = bytes.fromhex(
    "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955")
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


# ------------------------------------------------ create_agent_task 通道
#
# 官方 create_agent_task 的事件语义（参考 f3f2fb47 的 v3Parts）：正文增量在
# thought 事件的 thought 字段、output/message 的 response/content；思考增量在
# reasoning_content；turn_completion/done/chat_done 是正常结束。这里把上游 agent
# 事件翻译成与 llm_utils_chat **同一套 SOLO SSE**（output/token_usage/done/error），
# 交给 parse_all_events 复用，保证两通道产出同一批中立事件。

AGENT_TASK_DEVICE_BRAND = "All%20Series"
AGENT_TASK_OLD_IMAGE = "[历史图片]"
TOOL_RESULT_FOLLOWUP_NOTE = (
    "[System] The tool result(s) above are the completed results of the tool calls "
    "made for this turn. Do NOT call the same tool with the same arguments again. "
    "If you now have enough information to answer the user, reply directly in plain text. "
    "Only call a tool if a DIFFERENT tool or new information is still required to "
    "complete the user's request.")
_SCHEMA_CONSTRAINT_KEYS = frozenset({
    "type", "enum", "anyOf", "oneOf", "allOf", "$ref", "const", "prefixItems",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "format",
    "items", "minItems", "maxItems", "uniqueItems", "contains", "minContains", "maxContains",
    "properties", "additionalProperties", "patternProperties", "required",
    "minProperties", "maxProperties", "dependentRequired", "dependentSchemas", "propertyNames",
    "not", "if", "then", "else", "$defs", "definitions",
})
_IMAGE_PART_TYPES = frozenset({"image_url", "image", "input_image"})
_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# 上游终止原因 → SOLO done 的 finish_reason（与 llm_utils_chat 对齐）
_AGENT_TASK_FINISH = {
    "end_turn": "stop", "stop": "stop", "tool_use": "tool_calls",
    "tool_calls": "tool_calls", "max_tokens": "length", "length": "length",
    "content_filter": "content_filter",
}
_AGENT_TASK_OUTPUT_EVENTS = frozenset({"thought", "output", "message"})
_AGENT_TASK_DONE_EVENTS = frozenset({"turn_completion", "done", "chat_done"})


def _message_text(content: Any) -> str:
    """OpenAI message.content（字符串或分片数组）→ 纯文本（对齐参考 said()）。"""
    if content is None:
        parts: list[Any] = []
    elif isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = content
    else:
        parts = [content]
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        if not isinstance(part, dict):
            continue
        if part.get("type") in _IMAGE_PART_TYPES or part.get("image_url") is not None:
            out.append(AGENT_TASK_OLD_IMAGE)
            continue
        if part.get("type") in _TEXT_PART_TYPES or ("type" not in part and "text" in part):
            out.append(str(part.get("text") or part.get("content") or ""))
    return "\n".join(p for p in out if p).strip()


def _flatten_agent_task_messages(messages: Any) -> tuple[str, str, bool] | None:
    """messages → (prompt, system, has_tool_results)。无任何对话块返回 None。"""
    if not isinstance(messages, list):
        return None
    names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            if (isinstance(call, dict) and call.get("id")
                    and isinstance(function, dict) and function.get("name")):
                names[str(call["id"])] = str(function["name"])
    blocks: list[str] = []
    system: list[str] = []
    has_tool_results = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").lower()
        if role in ("system", "developer"):
            text = _message_text(message.get("content"))
            if text:
                system.append(text)
            continue
        if role == "user":
            blocks.append("User: " + _message_text(message.get("content")))
        elif role == "assistant":
            text = _message_text(message.get("content"))
            out = f"Assistant: {text}" if text else "Assistant:"
            calls = message.get("tool_calls")
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(fn.get("name") or call.get("name") or "").strip()
                args = fn.get("arguments")
                if isinstance(args, (dict, list)):
                    args = json.dumps(args, ensure_ascii=False)
                out += (f"\n[Assistant called tool {name} (call_id={call.get('id') or ''}) "
                        f"with arguments: {'' if args is None else args}]")
            blocks.append(out)
        elif role in ("tool", "function"):
            has_tool_results = True
            call_id = str(message.get("tool_call_id") or "")
            name = str(message.get("name") or names.get(call_id) or "").strip()
            suffix = f", name={name}" if name else ""
            blocks.append(f"Tool result (call_id={call_id}{suffix}):\n"
                          + _message_text(message.get("content")))
        else:
            blocks.append(f"{role}: {_message_text(message.get('content'))}")
    if not blocks:
        return None
    return "\n\n".join(blocks), "\n\n".join(system), has_tool_results


def _sanitize_tool_schema(node: Any, *, root: bool = True) -> Any:
    """工具参数 schema 归一为 `type: object` 的 JSON Schema 对象。

    对齐参考 f3f2fb47 的 sanitizeToolSchema：根级剥 $schema/$id，裸 schema 补
    object/properties，object 缺 properties 补空，array 缺 items 补默认项。
    """
    if not isinstance(node, dict):
        return node
    out = dict(node)
    if root:
        out.pop("$schema", None)
        out.pop("$id", None)
    if out.get("type") is None and not any(key in out for key in _SCHEMA_CONSTRAINT_KEYS):
        out = {**out, "type": "object", "properties": {}}
    types = out.get("type") if isinstance(out.get("type"), list) else [out.get("type")]
    if "object" in types and "properties" not in out:
        out = {**out, "properties": {}}
    if "array" in types and "items" not in out and "prefixItems" not in out:
        out = {**out, "items": {"type": "object", "properties": {}}}
    for key in ("additionalProperties", "additionalItems", "not", "if", "then", "else",
                "contains", "propertyNames"):
        child = out.get(key)
        if isinstance(child, dict):
            out[key] = _sanitize_tool_schema(child, root=False)
    for key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        bag = out.get(key)
        if isinstance(bag, dict):
            out[key] = {name: _sanitize_tool_schema(value, root=False)
                        for name, value in bag.items()}
    for key in ("anyOf", "oneOf", "allOf", "prefixItems", "items"):
        items = out.get(key)
        if isinstance(items, list):
            out[key] = [_sanitize_tool_schema(item, root=False) for item in items]
    if isinstance(out.get("items"), dict):
        out["items"] = _sanitize_tool_schema(out["items"], root=False)
    return out


def _normalize_agent_tools(tools: Any) -> list[dict[str, Any]]:
    """OpenAI tools → 归一后的工具列表（空名跳过，schema 归一到 object）。"""
    if not isinstance(tools, list) or not tools:
        return []
    out: list[dict[str, Any]] = []
    for raw in tools:
        if not isinstance(raw, dict):
            continue
        inner = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = str(inner.get("name") or "").strip()
        if not name:
            continue
        rp = inner.get("parameters")
        schema_input = rp if isinstance(rp, dict) else {"type": "object", "properties": {}}
        cleaned = _sanitize_tool_schema(schema_input)
        if cleaned.get("type") == "object":
            parameters = cleaned
        elif "properties" in cleaned or "required" in cleaned:
            parameters = {**cleaned, "type": "object"}
            parameters.setdefault("properties", {})
        else:
            parameters = {"type": "object", "properties": {}}
        out.append({"name": name, "description": str(inner.get("description") or ""),
                    "parameters": parameters})
    return out


def _normalize_agent_tool_choice(choice: Any) -> str | None:
    """OpenAI tool_choice → offeredOf 认识的字符串（none / auto / required / 函数名）。"""
    if isinstance(choice, str):
        return choice
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "").lower().strip()
        if kind in ("none", "auto", "required"):
            return kind
        if kind == "function":
            fn = choice.get("function")
            name = fn.get("name") if isinstance(fn, dict) else None
            if isinstance(name, str) and name.strip():
                return name.strip()
            fallback = choice.get("name")
            return fallback.strip() if isinstance(fallback, str) and fallback.strip() else "auto"
    return None


def _offered_tools(tools: list[dict[str, Any]], choice: str | None) -> list[dict[str, Any]]:
    if choice == "none":
        return []
    only = choice if choice and choice not in ("auto", "required", "any") else ""
    out: dict[str, dict[str, Any]] = {}
    for tool in tools:
        name = tool["name"]
        if name in out or (only and name != only):
            continue
        out[name] = tool
    return list(out.values())


def _agent_tools_of(
    tools: list[dict[str, Any]], choice: str | None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """工具声明 → (mcp_tool_list, mcp_tool_name)；后者必须是 map（数组会被上游 400 拒）。"""
    entries = [{
        "name": tool["name"],
        "full_label": "client_" + tool["name"],
        "description": tool["description"],
        "input_schema": json.dumps(tool["parameters"], ensure_ascii=False),
    } for tool in _offered_tools(tools, choice)]
    if not entries:
        return [], {}
    return ([{"server_name": "client", "defer_loading_server_name": "client",
              "tools": entries}],
            {"client": [entry["name"] for entry in entries]})


def _agent_tool_note(names: list[str]) -> str:
    if not names:
        return ""
    joined = ", ".join(names)
    return (f"Available tools: {joined}.\n"
            "Only these can be run in this conversation. Call one through run_mcp, "
            "with server_name \"client\" and tool_name exactly as written here. "
            "A call to any other name fails, even if an earlier turn made one.")


def _agent_available_tool_list(tool_names: list[str]) -> list[str]:
    """网关准入的 `available_tool_list`：列全已声明工具并补占位至下限。"""
    names = list(tool_names)
    missing = AGENT_TASK_MIN_AVAILABLE_TOOLS - len(names)
    if missing > 0:
        names.extend(
            _AGENT_TASK_TOOL_SLOT.format(index) for index in range(missing))
    return names


def build_agent_task_body(
    payload: dict[str, Any], model: str, *, uid: str = "", device_id: str = "",
    token: str = "", conversation_id: str = "", now: datetime | None = None,
) -> dict[str, Any] | None:
    """OpenAI 请求体 → create_agent_task 请求体（未加密，对齐参考 v3Body + toolsOf）。

    messages 无任何对话块时返回 None，由调用方按协议违规处理。
    """
    flat = _flatten_agent_task_messages(payload.get("messages"))
    if flat is None:
        return None
    prompt, system, has_tool_results = flat
    tools = _normalize_agent_tools(payload.get("tools"))
    choice = _normalize_agent_tool_choice(payload.get("tool_choice"))
    tool_list, tool_names = _agent_tools_of(tools, choice)
    followup = TOOL_RESULT_FOLLOWUP_NOTE if has_tool_results else ""
    prompt = "\n\n".join(part for part in (
        prompt, _agent_tool_note(tool_names.get("client", [])), followup) if part)
    query = json.dumps([{"type": "text", "data": {"content": prompt}}], ensure_ascii=False)
    moment = (now or datetime.now(UTC)).astimezone(timezone(timedelta(hours=8)))
    variables = {
        "agent_name": "Agent", "agent_type": "solo_agent", "is_solo_mode": True,
        "is_in_chat_mode": False, "is_in_plan_v2": True,
        "finish_tool_name": "finish", "response_can_be_text": True,
        "native_function_call": True, "is_auto_mode": False,
        "powered_by": model, "date": moment.strftime("%Y-%m-%d"),
        "current_time": f"{moment.strftime('%Y%m%d')} 00:00:00, {_WEEKDAYS[moment.weekday()]}",
        "user_timezone": "Asia/Shanghai",
        "workspace_folder": "", "workspace_folders": "", "workspace_rule": "",
        "global_rule": "", "left_turns": None, "enable_multi_agent_reader": False,
        "sub_agents": None, "parent_agent_instruction": None, "user_auto_run_prompt": None,
        "custom_agent_prompt": system or None, "system_type": "Windows",
        "locale": "zh-cn", "language_settings": "zh-cn",
        "environment_context": "", "os_version": OS_VERSION, "available_commands": None,
        "actived_environments": "", "supported_environments": "", "init_env_enabled": "true",
        "has_terminal_info": True, "max_terminals_count": 5, "available_terminals_count": 0,
        "available_terminals": (
            "<available_terminal>\nNo available terminals. Running command will "
            "automatically create a new terminal.\n</available_terminal>"),
        "terminal_shell_type": "powershell7+", "memory_info": None,
        "project_chat_memory_folder": "", "chat_memory_folder": "",
        "project_id_for_chat_memory": "", "enable_chat_memory_with_history": False,
        "enable_todo_list": True, "empty_todo_list": True,
        "current_filename": "", "brand": "Trae", "hash_workspace": False,
        "hash_code": 0, "hash_file": 0, "hash_folder": 0,
        "is_command": False, "identifier": "", "is_inline_chat": False,
        "badge_clickable": True, "workspace_path": "", "file_path": None,
        "is_workspace_folder_changed": False, "is_worktree": False, "home_dir": "",
        "unique_user_id": str(device_id or uid),
        "workspace_id": "", "user_data_dir": "", "skills_dir": None,
        "vm_session_base_dir": None, "work_dir": None, "upload_dir": None,
        "design_libraries_dir": None, "enable_terminal_tool": None, "enable_plan_mode": None,
        "language": "", "raw_input": prompt, "input": prompt, "doc_type": "",
        "sandbox_mode_enabled": "true", "sandbox_filesystem_config": "",
        "sandbox_network_config": None, "ralph_loop_context": None,
        "is_scheduled_task": None,
    }
    body: dict[str, Any] = {
        "agent_id": None, "tunnel_id": None, "is_custom_model": False, "provider": "",
        "conversation_id": conversation_id or str(uuid.uuid4()),
        "session_id": secrets.token_hex(12),
        "user_id": str(uid), "device_id": str(device_id),
        "ide_version": AGENT_TASK_CLIENT_VERSION, "plugin_channel": "stable_cn",
        "agent_type": "solo_agent", "function": "solo_agent", "config_name": model,
        "model_name": model, "config_source": 1, "agent_version": "v3", "mode_type": 2,
        "is_solo_mode": True, "session_type": "side_chat",
        "permission_profile_id": "auto_approval",
        "extra": {"auth_token": token, "user_scope": "marscode"},
        "query": query,
        "user_input": {
            "id": secrets.token_hex(12),
            "messages": [{"type": "text", "text_content": prompt}], "query": query,
        },
        "history_id_list": [], "missing_history": None,
        "available_tool_list": _agent_available_tool_list(
            tool_names.get("client", [])),
        "mcp_tool_list": tool_list, "mcp_tool_name": tool_names,
        "render_context": {
            "variables": json.dumps(variables, ensure_ascii=False), "references": {},
        },
        "request_seq": 1, "queue_id": None, "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True, "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True, "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [], "skill_list_changed": False, "access_type": 0,
        "is_remote_req": False, "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True, "history_message_limit": 600,
        "raw_rules": ([{"file_path": "SYSTEM_INSTRUCTIONS.md", "content": system,
                        "rule_type": "always_apply"}] if system else []),
    }
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str):
        trimmed = effort.strip()
        if trimmed and trimmed.lower() not in ("off", "none"):
            body["reasoning_effort_level"] = trimmed
    return body


def seal_agent_task_body(
    plain: str, *, salt: bytes | None = None, nonce: bytes | None = None,
    at: int | None = None,
) -> tuple[str, str, str]:
    """AES-256-GCM 加密请求体：返回 (body, pin, at)。

    body=base64(nonce ‖ ciphertext ‖ tag)，pin=salt hex，at=秒级时间戳（同时作 AAD）。
    """
    salt = secrets.token_bytes(8) if salt is None else salt
    nonce = secrets.token_bytes(12) if nonce is None else nonce
    at = int(time.time()) if at is None else at
    key = bytearray(AGENT_TASK_BASE_KEY)
    for index in range(8):
        key[index] ^= salt[index]
    ciphertext = AESGCM(bytes(key)).encrypt(
        nonce, plain.encode("utf-8"), str(at).encode("ascii"))
    body = base64.b64encode(nonce + ciphertext).decode("ascii")
    return body, salt.hex(), str(at)


def unseal_agent_task_body(body: str, pin: str, at: str) -> str:
    """`seal_agent_task_body` 的逆运算（契约测试用，验证请求体可被独立解密）。"""
    salt = bytes.fromhex(pin)
    key = bytearray(AGENT_TASK_BASE_KEY)
    for index in range(8):
        key[index] ^= salt[index]
    raw = base64.b64decode(body)
    plaintext = AESGCM(bytes(key)).decrypt(
        raw[:12], raw[12:], str(at).encode("ascii"))
    return plaintext.decode("utf-8")


def translate_agent_task_frame(frame: SSEFrame) -> SSEFrame | None:
    """create_agent_task 上游事件帧 → 同语义 SOLO SSE 帧；无下游语义返回 None。"""
    name = frame.event.strip()
    if not frame.data:
        return None
    if not (name in _AGENT_TASK_OUTPUT_EVENTS or name == "token_usage"
            or name == "error" or name in _AGENT_TASK_DONE_EVENTS):
        return None
    try:
        payload = json.loads(frame.data)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation(
            f"unparsable agent-task SSE data for event {name!r}") from error
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation(
            f"agent-task SSE data for {name!r} is not an object")
    if name == "error":
        message = payload.get("message") or payload.get("msg")
        return SSEFrame(event="error", data=json.dumps(
            {"code": payload.get("code"), "message": message}, ensure_ascii=False))
    if name in _AGENT_TASK_OUTPUT_EVENTS:
        text = (payload.get("thought") if name == "thought"
                else payload.get("response") or payload.get("content"))
        reasoning = payload.get("reasoning_content")
        out: dict[str, Any] = {}
        if isinstance(text, str) and text:
            out["response"] = text
        if isinstance(reasoning, str) and reasoning:
            out["reasoning_content"] = reasoning
        if not out:
            return None
        return SSEFrame(event="output", data=json.dumps(out, ensure_ascii=False))
    if name == "token_usage":
        usage = payload.get("usage")
        source = usage if isinstance(usage, dict) else payload
        return SSEFrame(event="token_usage", data=json.dumps(source, ensure_ascii=False))
    reason = _AGENT_TASK_FINISH.get(
        str(payload.get("finish_reason") or payload.get("stop_reason") or "").strip().lower())
    return SSEFrame(event="done", data=json.dumps({"finish_reason": reason or "stop"}))
