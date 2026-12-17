"""出站请求体隐私脱敏（热更开关，默认关）。

**为什么在网关侧做**：本服务是共享凭证池，上游收到的请求体代表「池主」。
用户把工单 / 日志 / 配置粘进对话时，邮箱、手机号、内网地址、带密码的连接串
会原样发给第三方上游；日志脱敏只解决落盘，不解决出站。

**口径（与日志脱敏同取向，比它更保守）**：

- 只改**出站副本**，绝不改 `request.raw`（会话粘性指纹与续写都读原文）。
- 默认单向、不做还原：上游若把占位符回显，客户端看到的是占位符。
- 可选占位符往返（`PRIVACY_PLACEHOLDER_ROUNDTRIP`，默认关）：开启后命中替换为
  `{{KIND_xxxx}}` 并在响应 content / reasoning / tool_calls.arguments（含流式
  跨 chunk）按请求级映射表还原；映射表上限 8192 条，超限回落单向脱敏文案。
- 只处理 `messages[].content` 文本（含 text 块）与 `tools[].function.description`：
  `tool_calls` 的 `arguments` 是模型要执行的代码/数据，改它会改坏语义。
- 规则名拼错/为空一律忽略，绝不因为一条配置笔误把请求打死。

规则（`PRIVACY_RULES`，逗号或空格分隔，默认空 = 关闭）：

- `url_credentials`：`scheme://user:pass@host` 里的 userinfo
- `email`
- `cn_mobile`：中国大陆 11 位手机号
- `private_ip`：RFC1918 私有地址与 `172.16/12`
"""
from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import lru_cache
from typing import Any

from ..provider.base import Event, EventKind

__all__ = ["PLACEHOLDER_LIMIT", "RULE_ORDER", "PlaceholderTable", "Restorer",
           "parse_rules", "redact_payload", "redact_text", "restore_stream",
           "restore_text"]

PLACEHOLDER_LIMIT = 8192
_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z][A-Z_]*_\d+(?:_\d+)?\}\}")
_OPEN = "{{"
_MAX_HOLD = 64

# 规范顺序（也是应用顺序）：先吃 URL userinfo，否则邮箱/手机号会先被替换，
# `user:pass@host` 的正则就匹配不到了。
RULE_ORDER: tuple[str, ...] = ("url_credentials", "email", "cn_mobile", "private_ip")

_RULE_PATTERNS: dict[str, tuple[re.Pattern[str], str]] = {
    "url_credentials": (
        re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+@"), "[credentials]@"),
    "email": (
        re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"),
        "[email]"),
    # 前后不能紧贴数字：订单号里的 11 位片段不是手机号。
    "cn_mobile": (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[phone]"),
    "private_ip": (
        re.compile(r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
                   r"|192\.168\.\d{1,3}\.\d{1,3}"
                   r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d.])"),
        "[private-ip]"),
}


def parse_rules(raw: str | None) -> tuple[str, ...]:
    """配置文本 → 生效规则（规范顺序、去重、忽略未知名）。"""
    if not raw:
        return ()
    names = {part.strip().lower() for part in re.split(r"[,\s]+", raw) if part.strip()}
    return tuple(rule for rule in RULE_ORDER if rule in names)


@lru_cache(maxsize=32)
def _compiled(raw: str) -> tuple[tuple[re.Pattern[str], str], ...]:
    """规则文本 → 编译后的 (正则, 占位符)；同配置只编译一次。"""
    return tuple(_RULE_PATTERNS[rule] for rule in parse_rules(raw))


def redact_text(text: str, raw_rules: str | None) -> tuple[str, int]:
    """一段文本按规则打码；返回 (结果, 命中处数)。"""
    rules = _compiled(raw_rules or "")
    hits = 0
    for pattern, replacement in rules:
        text, count = pattern.subn(replacement, text)
        hits += count
    return text, hits


@lru_cache(maxsize=32)
def _table_rules(raw: str) -> tuple[tuple[str, re.Pattern[str], str], ...]:
    """规则文本 → (大写类别, 正则, 单向回落文案)。"""
    return tuple((rule.upper(), *_RULE_PATTERNS[rule]) for rule in parse_rules(raw))


class PlaceholderTable:
    """请求级占位符映射表：同一原值复用占位符，超限回落单向脱敏文案。"""

    def __init__(self, limit: int = PLACEHOLDER_LIMIT) -> None:
        self.limit = limit
        self.corpus = ""
        self._by_value: dict[tuple[str, str], str] = {}
        self._by_placeholder: dict[str, str] = {}
        self._seq = 0

    def note(self, text: str) -> None:
        """记录原文语料：生成占位符时避开与原文已有文本冲突。"""
        self.corpus += text

    def _placeholder(self, kind: str, original: str, fallback: str) -> str:
        key = (kind, original)
        existing = self._by_value.get(key)
        if existing is not None:
            return existing
        if len(self._by_placeholder) >= self.limit:
            return fallback
        self._seq += 1
        base = f"{{{{{kind}_{self._seq:04d}}}}}"
        candidate = base
        suffix = 1
        while candidate in self._by_placeholder or candidate in self.corpus:
            suffix += 1
            candidate = f"{{{{{kind}_{self._seq:04d}_{suffix}}}}}"
        self._by_value[key] = candidate
        self._by_placeholder[candidate] = original
        return candidate

    def sub_text(self, text: str, kind: str, pattern: re.Pattern[str],
                 fallback: str) -> tuple[str, int]:
        return pattern.subn(
            lambda match: self._placeholder(kind, match.group(0), fallback), text)

    def lookup(self, placeholder: str) -> str | None:
        return self._by_placeholder.get(placeholder)


def _redact_field(text: str, raw_rules: str | None,
                  table: PlaceholderTable | None) -> tuple[str, int]:
    if table is None:
        return redact_text(text, raw_rules)
    hits = 0
    for kind, pattern, fallback in _table_rules(raw_rules or ""):
        text, count = table.sub_text(text, kind, pattern, fallback)
        hits += count
    return text, hits


def redact_payload(payload: dict[str, Any],
                   raw_rules: str | None, *,
                   table: PlaceholderTable | None = None) -> tuple[dict[str, Any], int]:
    """出站请求体副本按规则打码；返回 (副本, 命中处数)。

    无规则时**原样返回**（零拷贝、逐字节不变，默认关）。传入 `table` 时
    使用占位符往返模式，否则保持原有单向脱敏文案。
    """
    rules = _compiled(raw_rules or "")
    if not rules:
        return payload, 0
    body = copy.deepcopy(payload)
    if table is not None:
        table.note(json.dumps(payload, ensure_ascii=False, default=str))
    hits = 0
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                message["content"], count = _redact_field(content, raw_rules, table)
                hits += count
            elif isinstance(content, list):
                for block in content:
                    if (isinstance(block, dict) and block.get("type") == "text"
                            and isinstance(block.get("text"), str)):
                        block["text"], count = _redact_field(
                            block["text"], raw_rules, table)
                        hits += count
    tools = body.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) else None
            if isinstance(function, dict) and isinstance(function.get("description"), str):
                function["description"], count = _redact_field(
                    function["description"], raw_rules, table)
                hits += count
    return body, hits


def restore_text(text: str, table: PlaceholderTable) -> str:
    """还原文本中映射表认识的占位符；未知占位符原样透传。"""
    def repl(match: re.Match[str]) -> str:
        found = table.lookup(match.group(0))
        return match.group(0) if found is None else found
    return _PLACEHOLDER_RE.sub(repl, text)


class Restorer:
    """单字段流式还原器：跨 chunk 挂起不完整占位符，凑齐后再还原。"""

    def __init__(self, table: PlaceholderTable) -> None:
        self.table = table
        self.buf = ""

    def feed(self, text: str) -> str:
        buf = self.buf + text
        idx = buf.rfind(_OPEN)
        if idx != -1 and "}}" not in buf[idx:] and len(buf) - idx <= _MAX_HOLD:
            self.buf = buf[idx:]
            return restore_text(buf[:idx], self.table)
        if buf.endswith("{") and not buf.endswith(_OPEN):
            self.buf = "{"
            return restore_text(buf[:-1], self.table)
        self.buf = ""
        return restore_text(buf, self.table)

    def flush(self) -> str:
        out = self.buf
        self.buf = ""
        return restore_text(out, self.table)


async def restore_stream(events: AsyncIterator[Event],
                         table: PlaceholderTable) -> AsyncIterator[Event]:
    """包装上游事件流：还原 content / reasoning / tool_calls.arguments。"""
    content = Restorer(table)
    reasoning = Restorer(table)
    tools: dict[Any, Restorer] = {}
    async for event in events:
        if event.kind in (EventKind.CONTENT, EventKind.REASONING):
            restorer = content if event.kind is EventKind.CONTENT else reasoning
            text = restorer.feed(event.content or "")
            if text:
                yield replace(event, content=text)
        elif event.kind is EventKind.TOOL_CALLS and event.tool_calls:
            kept: list[dict[str, Any]] = []
            for tc in event.tool_calls:
                function = tc.get("function") if isinstance(tc, dict) else None
                arguments = function.get("arguments") if isinstance(function, dict) else None
                if not isinstance(arguments, str):
                    kept.append(tc)
                    continue
                key = tc.get("index") if isinstance(tc.get("index"), int) else tc.get("id")
                restorer = tools.setdefault(key, Restorer(table))
                restored = restorer.feed(arguments)
                if restored or not arguments:
                    item = dict(tc)
                    item["function"] = {**function, "arguments": restored}
                    kept.append(item)
            if kept:
                yield replace(event, tool_calls=kept)
        else:
            yield event
    for kind, restorer in ((EventKind.CONTENT, content),
                           (EventKind.REASONING, reasoning)):
        tail = restorer.flush()
        if tail:
            yield Event(kind=kind, content=tail)
    for key, restorer in tools.items():
        tail = restorer.flush()
        if tail:
            yield Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
                "index": key if isinstance(key, int) else 0,
                "function": {"arguments": tail}}])