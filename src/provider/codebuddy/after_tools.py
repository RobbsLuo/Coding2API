"""CodeBuddy 11153「对话必须以 user 消息结尾」的请求级抢救。

上游个别模型拒绝「工具结果后直接跟 user 消息」的历史：工具执行后客户端补一条
用户提醒、工具图片，或用户在任务中途插话，都会触发 400 code=11153。同一段历史
上游其实接受——只要工具结果与用户消息之间隔一条空 assistant（看起来像「模型
这一轮没说话」）。

因此命中后在这种形态的工具结果与尾部 user 之间插一条
`{"role": "assistant", "content": ""}`。属请求形态问题、与账号无关：换号必然
再撞，按请求级抢救（不罚号、不占轮转预算）：provider 的 `stream_chat` 把
paced 节流上下文包在重试循环外层，一次用户请求只扣一次配额，11153 修复
重试复用同一层上下文。

流内 ERROR 触发重试时流回退到修复后的请求重发：一旦已向客户端 yield 过可见
事件（content / reasoning / tool_calls / finish），就不再整段重试，直接把
该 ERROR 事件透出收尾，避免客户端看到重复片段；首个可见事件之前失败仍可重试。

记忆是进程级（重启即清）但**有界且按凭证隔离**：每个凭证键独立 LRU 桶
（默认上限 256 条，无凭证键时落入进程级默认桶）。同凭证下某模型命中过一次后，
后续同模型请求出站前直接先修好，不必每条都先吃一次 400；不会影响其他凭证。
"""

from __future__ import annotations

import copy
from collections import OrderedDict
from typing import Any

from ...provider.base import Event, business_codes

_AFTER_TOOLS_CODE = 11153
_AFTER_TOOLS_PHRASE = "must end with a user message"
_EMPTY_ASSISTANT: dict[str, str] = {"role": "assistant", "content": ""}

# 每个凭证桶最多记住的模型数（LRU 淘汰，纯进程内存、重启即清）。
AFTER_TOOLS_MODEL_LIMIT = 256

# 已确认需要该修复的模型：凭证键 → LRU 有序集合（缺省键 "" 为进程级默认桶）。
_AFTER_TOOLS_MODELS: dict[str, OrderedDict[str, None]] = {}


def _bucket_key(credential_key: object) -> str:
    """凭证键归一：非字符串 / 空白归入进程级默认桶 ""。"""
    return credential_key.strip() if isinstance(credential_key, str) else ""


def is_after_tools_refusal(error: object) -> bool:
    """响应 / 事件 / 错误文本是否表示 11153「must end with a user message」。

    业务码走 `business_codes` 精确匹配（只认 `"code": N` 键值形态，111530 这类
    更长数字不会误命中）；文案大小写不敏感兜底。支持 UpstreamHTTPError
    （`.body`）、`Event`（错误码 / 文案）以及 str / bytes / 一般异常文本。
    """
    if isinstance(error, Event):
        if error.error_code == _AFTER_TOOLS_CODE:
            return True
        message = error.error_message or ""
        return _AFTER_TOOLS_PHRASE in message.lower()
    if isinstance(error, (bytes, bytearray)):
        text = bytes(error).decode("utf-8", errors="replace")
    elif isinstance(error, str):
        text = error
    else:
        body = getattr(error, "body", None)
        if isinstance(body, (bytes, bytearray)):
            text = bytes(body).decode("utf-8", errors="replace")
        else:
            text = str(error)
    if _AFTER_TOOLS_CODE in business_codes(text):
        return True
    return _AFTER_TOOLS_PHRASE in text.lower()


def _role(message: Any) -> str:
    """消息角色（小写去空白）；非 dict / 非字符串角色返回空串。"""
    if not isinstance(message, dict):
        return ""
    role = message.get("role")
    return role.strip().lower() if isinstance(role, str) else ""


def repair_after_tools(payload: Any) -> dict[str, Any] | None:
    """在工具结果与尾部 user 之间插入空 assistant；返回新 payload 或 None。

    深拷贝 payload，不改调用方入参。只认「结尾是若干 user、其前紧邻一条 tool」
    的形态：结尾是 assistant（prefill）或工具结果后没有 user 的不碰——那是
    客户端自己的形态，上游照旧拒绝。形态不符 / 非 dict / 非 list 返回 None。
    """
    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    index = len(messages) - 1
    while index >= 0 and _role(messages[index]) == "user":
        index -= 1
    if index == len(messages) - 1 or index < 0:
        return None
    if _role(messages[index]) != "tool":
        return None
    fixed = copy.deepcopy(payload)
    fixed_messages = fixed["messages"]
    fixed_messages.insert(index + 1, dict(_EMPTY_ASSISTANT))
    return fixed


def remember_after_tools(model: object, credential_key: object = None) -> None:
    """在凭证桶里记住需要该修复的模型（空白模型名忽略，超上限 LRU 淘汰）。"""
    if not isinstance(model, str):
        return
    name = model.strip()
    if not name:
        return
    bucket = _AFTER_TOOLS_MODELS.setdefault(_bucket_key(credential_key), OrderedDict())
    bucket.pop(name, None)
    bucket[name] = None
    while len(bucket) > AFTER_TOOLS_MODEL_LIMIT:
        bucket.popitem(last=False)


def apply_remembered_after_tools(model: object, payload: Any,
                                 credential_key: object = None) -> Any:
    """该凭证已记住的模型先尝试修复；未记住 / 形态不符时原样返回（命中刷新 LRU）。"""
    if not isinstance(model, str):
        return payload
    name = model.strip()
    bucket = _AFTER_TOOLS_MODELS.get(_bucket_key(credential_key))
    if bucket is None or name not in bucket:
        return payload
    bucket.move_to_end(name)
    fixed = repair_after_tools(payload)
    return payload if fixed is None else fixed


def _reset_after_tools_memory() -> None:
    """清空全部凭证桶的模型记忆（测试用）。"""
    _AFTER_TOOLS_MODELS.clear()
