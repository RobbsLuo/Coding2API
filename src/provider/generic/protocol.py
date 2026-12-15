"""`generic` 渠道的出站协议分支：OpenAI 信封（默认）与 Anthropic 原生。

标准 OpenAI 端点只认 `/chat/completions`，但部分官方套餐只给 Anthropic 原生
出口（MiniMax M Plan = `https://api.minimax.io/anthropic`，Command Code 同理）。
`GENERIC_CHANNELS` 的条目因此支持可选后缀 `名字=端点#anthropic`：命中时请求打到
`{端点}/v1/messages`、头换 `x-api-key` + `anthropic-version`、体按 Messages 形状
（`system` / `max_tokens` 顶层字段）。**出口不变**——上游响应在这里折回中立
`Event`，executor 统一翻成 OpenAI `chat.completion(.chunk)`，路由 / 统计 / 冷却 /
会话粘性一行都不用改。

无后缀等价 `#openai`（存量配置行为逐字节不变）；未知后缀在配置解析期就报错，
早失败优于静默降级。
"""

from __future__ import annotations

import json
from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import Event, EventKind, Usage
from ...provider.openai_chunk import payload_of

#: 支持的出站协议；配置后缀必须命中（`名字=端点#协议`，缺省 `openai`）。
PROTOCOLS = ("openai", "anthropic")

#: Anthropic Messages 的版本头。固定值即可：本渠道只用 chat 子集（messages /
#: tools / temperature），不依赖任何版本新增字段。
ANTHROPIC_VERSION = "2023-06-01"

#: 请求体缺 `max_tokens` 时的兜底（Anthropic 必填；取主流模型的常见上限）。
DEFAULT_MAX_TOKENS = 8192

_STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


def split_protocol(raw: str) -> tuple[str, str]:
    """`端点#协议` → `(端点, 协议)`；无后缀 = `openai`，未知后缀 `ValueError`。

    只切**最后一个** `#`：端点本身带 fragment 的情况不存在（URL fragment 不会
    发给上游），但它若真出现，前面的部分仍会被完整保留。
    """
    endpoint, sep, protocol = raw.rpartition("#")
    if not sep:
        return raw.strip(), "openai"
    protocol = protocol.strip().lower()
    if protocol not in PROTOCOLS:
        raise ValueError(
            f"协议后缀 {protocol!r} 不受支持（可选：{' / '.join(PROTOCOLS)}）")
    return endpoint.strip(), protocol


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


#: Anthropic thinking 块的占位签名：上游响应的 signature 在兼容层不落库，
#: 但多轮请求回灌历史 assistant 时必须带 thinking + signature 块。与
#: `compat/anthropic/response.py` 的 `_THINKING_SIGNATURE` 保持同一字面量。
_THINKING_SIGNATURE = "coding2api"


def _system_blocks(content: Any) -> list[dict[str, Any]]:
    """system 内容 → Anthropic text 块数组（保留每块的 `cache_control`）。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        marker = block.get("cache_control")
        if not text and marker is None:
            continue
        item: dict[str, Any] = {"type": "text", "text": text}
        if marker is not None:
            item["cache_control"] = marker
        blocks.append(item)
    return blocks


def _system_content(content: Any) -> str | list[dict[str, Any]] | None:
    """单条 system 内容：无标记折成字符串；有标记保留块数组。"""
    blocks = _system_blocks(content)
    if not blocks:
        return None
    if any("cache_control" in block for block in blocks):
        return blocks
    return "".join(block["text"] for block in blocks)


def _combine_system(contents: list[Any]) -> str | list[dict[str, Any]] | None:
    """开头连续 system 内容合并（无标记仍是换行拼接的字符串）。

    只有非空消息才参与；带 `cache_control` 时保留块数组，消息边界补一个
    换行 text 块，保持旧行为的文本分隔。
    """
    groups = [_system_blocks(content) for content in contents]
    nonempty = [blocks for blocks in groups if blocks]
    if not nonempty:
        return None
    if any("cache_control" in block for blocks in nonempty for block in blocks):
        combined: list[dict[str, Any]] = []
        for blocks in nonempty:
            if combined:
                combined.append({"type": "text", "text": "\n"})
            combined.extend(blocks)
        return combined
    return "\n".join("".join(block["text"] for block in blocks) for blocks in nonempty)


def _thinking_block(item: dict[str, Any]) -> dict[str, Any] | None:
    """assistant 的 `reasoning_content` → Anthropic `thinking` 块。"""
    reasoning = item.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        return {"type": "thinking", "thinking": reasoning,
                "signature": _THINKING_SIGNATURE}
    return None


def _image_block(value: Any) -> dict[str, Any] | None:
    """chat 的 `image_url` 内容块 → Anthropic `image` 块。

    data URL 拆成 `base64` + `media_type`，其余（http(s) 直链）走 `url`。
    """
    url = value.get("url") if isinstance(value, dict) else value
    if not isinstance(url, str) or not url:
        return None
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header.split(";")[0][len("data:"):] or "image/png"
        return {"type": "image",
                "source": {"type": "base64", "media_type": media_type,
                           "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    """chat 消息内容 → Anthropic 内容块数组（无等价物的块丢弃）。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        marker = part.get("cache_control")
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and (text or marker is not None):
                block: dict[str, Any] = {"type": "text", "text": text}
                if marker is not None:
                    block["cache_control"] = marker
                blocks.append(block)
        elif kind == "image_url":
            image = _image_block(part.get("image_url"))
            if image is not None:
                if marker is not None:
                    image["cache_control"] = marker
                blocks.append(image)
    return blocks


def _tool_result_content(content: Any) -> str | list[dict[str, Any]]:
    """tool 消息内容：纯文本保持字符串；含图片/标记时用内容块数组。"""
    blocks = _content_blocks(content)
    if not blocks:
        return ""
    if all(block["type"] == "text" for block in blocks) and not any(
            "cache_control" in block for block in blocks):
        return "".join(block["text"] for block in blocks)
    return blocks


def _tool_input(arguments: Any) -> dict[str, Any]:
    """chat 的 `arguments`（JSON 串）→ Anthropic `input` 对象。

    解析不出对象就给空对象：Anthropic 要求 `input` 是 object，留空（而不是
    400 整轮）与「历史里的坏参数串不值得打死整轮对话」一致。
    """
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _tool_use_blocks(tool_calls: Any) -> list[dict[str, Any]]:
    """chat assistant 的 `tool_calls` → Anthropic `tool_use` 内容块。"""
    if not isinstance(tool_calls, list):
        return []
    blocks: list[dict[str, Any]] = []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function")
        function = function if isinstance(function, dict) else {}
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        block: dict[str, Any] = {
            "type": "tool_use",
            "id": str(call.get("id") or "call"),
            "name": name,
            "input": _tool_input(function.get("arguments")),
        }
        marker = call.get("cache_control")
        if marker is not None:
            block["cache_control"] = marker
        blocks.append(block)
    return blocks


def _message(item: dict[str, Any]) -> dict[str, Any] | None:
    """单条 chat 消息 → Anthropic 消息（空消息返回 None）。"""
    role = item.get("role")
    if role == "tool":
        tool_id = item.get("tool_call_id")
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tool_id if isinstance(tool_id, str) else "",
            "content": _tool_result_content(item.get("content")),
        }
        marker = item.get("cache_control")
        if marker is not None:
            block["cache_control"] = marker
        return {"role": "user", "content": [block]}
    if role == "system":
        content = _system_content(item.get("content"))
        return {"role": "system", "content": content} if content is not None else None
    blocks = _content_blocks(item.get("content"))
    if role == "assistant":
        thinking = _thinking_block(item)
        if thinking is not None:
            blocks.insert(0, thinking)
        blocks.extend(_tool_use_blocks(item.get("tool_calls")))
        return {"role": "assistant", "content": blocks} if blocks else None
    return {"role": "user", "content": blocks} if blocks else None


def _max_tokens(payload: dict[str, Any]) -> int:
    for key in ("max_completion_tokens", "max_tokens"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return DEFAULT_MAX_TOKENS


def _tools(raw: Any) -> list[dict[str, Any]]:
    """chat `tools` → Anthropic `tools`（`parameters` → `input_schema`）。"""
    if not isinstance(raw, list):
        return []
    tools: list[dict[str, Any]] = []
    for item in raw:
        function = item.get("function") if isinstance(item, dict) else None
        function = function if isinstance(function, dict) else {}
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        tool: dict[str, Any] = {"name": name}
        description = function.get("description")
        if isinstance(description, str):
            tool["description"] = description
        schema = function.get("parameters")
        tool: dict[str, Any] = {"name": name}
        description = function.get("description")
        if isinstance(description, str):
            tool["description"] = description
        tool["input_schema"] = (
            schema if isinstance(schema, dict)
            else {"type": "object", "properties": {}})
        marker = item.get("cache_control")
        if marker is not None:
            tool["cache_control"] = marker
        tools.append(tool)
    return tools


def _tool_choice(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        # Anthropic 的 tool_choice 只认 auto/any/tool：`none`（chat 语义「本次
        # 禁用工具」）没有对应值，发 `{"type": "none"}` 必被上游 400。禁用工具
        # 只能靠不传 `tools`，见 `anthropic_body` 里的 `tools_disabled` 分支。
        return {"auto": {"type": "auto"}, "required": {"type": "any"}}.get(raw)
    function = raw.get("function") if isinstance(raw, dict) else None
    name = function.get("name") if isinstance(function, dict) else None
    if isinstance(name, str) and name:
        return {"type": "tool", "name": name}
    return None


def anthropic_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """chat 请求体 → Anthropic Messages 请求体（强制 `stream=true`）。

    与 `prepare_body` 同一条纪律：深拷内容是逐块重建的，不回写引擎持有的
    `request.raw`；`model` 写死成本渠道要的那个 id。
    """
    raw_messages = payload.get("messages")
    messages = raw_messages if isinstance(raw_messages, list) else []
    system_parts: list[Any] = []
    mapped: list[dict[str, Any]] = []
    in_prefix = True
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role == "system" and in_prefix:
            system_parts.append(item.get("content"))
            continue
        if role != "system":
            in_prefix = False
        message = _message(item)
        if message is None:
            continue
        if (mapped and mapped[-1]["role"] == message["role"]
                and isinstance(mapped[-1]["content"], list)
                and isinstance(message["content"], list)):
            # Anthropic 要求 user/assistant 交替：连续的 tool 结果与 user 文本
            # 合并成一条（多个 tool_result 本来就得挤在同一条 user 里）。
            mapped[-1]["content"].extend(message["content"])
        else:
            mapped.append(message)
    body: dict[str, Any] = {
        "model": model,
        "messages": mapped,
        "max_tokens": _max_tokens(payload),
        "stream": True,
    }
    system = _combine_system(system_parts)
    if system is not None:
        body["system"] = system
    for key in ("temperature", "top_p"):
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            body[key] = value
    stop = payload.get("stop")
    if isinstance(stop, str):
        stop = [stop]
    if isinstance(stop, list):
        sequences = [item for item in stop if isinstance(item, str) and item]
        if sequences:
            body["stop_sequences"] = sequences
    # `tool_choice=none` = 本次请求禁用工具：Anthropic 无对应 tool_choice 取值，
    # 唯一表达方式是不下发 `tools`（否则默认 auto，模型仍可调工具）。
    tools_disabled = payload.get("tool_choice") == "none"
    tools = [] if tools_disabled else _tools(payload.get("tools"))
    if tools:
        body["tools"] = tools
    choice = _tool_choice(payload.get("tool_choice"))
    if choice is not None:
        body["tool_choice"] = choice
    return body


class AnthropicStreamParser:
    """Anthropic Messages SSE → 中立事件（一次请求一个实例，持有流内状态）。

    事件序列：`message_start`（usage）→ `content_block_start` / `_delta` /
    `_stop`（正文、思考、工具）→ `message_delta`（stop_reason + usage）→
    `message_stop`。这里把「正文分片」直接当 CONTENT，把工具分片累积到
    `content_block_stop` 才整块发出（Anthropic 的 `partial_json` 不保证是可解析
    的 JSON，逐片转成 OpenAI chunk 会让客户端收到半截 arguments）。
    """

    def __init__(self) -> None:
        self._input_tokens: int | None = None
        self._output_tokens: int | None = None
        self._cached_tokens: int | None = None
        self._cache_creation_tokens: int | None = None
        self._reasoning_tokens: int | None = None
        # 按 Anthropic 的 content block index 分槽：并行工具调用会交错下发
        # `start`/`delta`/`stop`，单槽会在后一块 start 时吞掉前一块。
        self._tools: dict[int | None, dict[str, Any]] = {}
        self._tool_seq = 0
        self._finish: str | None = None

    @staticmethod
    def _block_index(payload: dict[str, Any]) -> int | None:
        """帧的 `content_block` 序号；缺失/非整数时统一落 `None` 槽。"""
        index = payload.get("index")
        return index if isinstance(index, int) and not isinstance(index, bool) else None

    def _read_usage(self, raw: Any) -> None:
        """Anthropic usage → 内部口径（`input_tokens` 已含缓存命中，故直接映射）。"""
        usage = raw if isinstance(raw, dict) else {}
        input_tokens = _int_or_none(usage.get("input_tokens"))
        output_tokens = _int_or_none(usage.get("output_tokens"))
        cached = _int_or_none(usage.get("cache_read_input_tokens"))
        created = _int_or_none(usage.get("cache_creation_input_tokens"))
        details = usage.get("output_tokens_details")
        reasoning = (_int_or_none(details.get("thinking_tokens"))
                     if isinstance(details, dict) else None)
        if input_tokens is not None:
            self._input_tokens = input_tokens
        if output_tokens is not None:
            self._output_tokens = output_tokens
        if cached is not None:
            self._cached_tokens = cached
        if created is not None:
            self._cache_creation_tokens = created
        if reasoning is not None:
            self._reasoning_tokens = reasoning

    def parse(self, frame: SSEFrame) -> list[Event]:
        """一帧 → 0..N 个事件（坏帧显式抛 `UpstreamProtocolViolation`）。"""
        payload = payload_of(frame, "Anthropic 上游")
        if payload is None:
            return []
        kind = payload.get("type")
        if kind == "message_start":
            message = payload.get("message")
            self._read_usage(message.get("usage") if isinstance(message, dict) else None)
            return []
        if kind == "content_block_start":
            block = payload.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                # OpenAI 的 index 是「第几个工具调用」（与正文块编号无关），
                # 故按出现顺序单独编号，不直接复用 content block index。
                self._tools[self._block_index(payload)] = {
                    "id": str(block.get("id") or "call"),
                    "name": str(block.get("name") or ""),
                    "arguments": "",
                    "index": self._tool_seq}
                self._tool_seq += 1
            return []
        if kind == "content_block_delta":
            return self._delta(payload.get("delta"), self._block_index(payload))
        if kind == "content_block_stop":
            return self._flush_tool(self._block_index(payload))
        if kind == "message_delta":
            delta = payload.get("delta")
            reason = delta.get("stop_reason") if isinstance(delta, dict) else None
            if isinstance(reason, str) and reason:
                self._finish = _STOP_REASONS.get(reason, "stop")
            self._read_usage(payload.get("usage"))
            return []
        if kind == "message_stop":
            usage = Usage(input_tokens=self._input_tokens,
                          output_tokens=self._output_tokens,
                          cached_tokens=self._cached_tokens,
                          cache_creation_tokens=self._cache_creation_tokens,
                          reasoning_tokens=self._reasoning_tokens)
            return [Event(kind=EventKind.USAGE, usage=usage),
                    Event(kind=EventKind.FINISH,
                          finish_reason=self._finish if self._finish else "stop")]
        if kind == "error":
            error = payload.get("error")
            error = error if isinstance(error, dict) else {}
            message = error.get("message")
            return [Event(kind=EventKind.ERROR,
                          error_message="" if message is None else str(message))]
        return []

    def _delta(self, delta: Any, index: int | None) -> list[Event]:
        block = delta if isinstance(delta, dict) else {}
        text = block.get("text")
        if isinstance(text, str) and text:
            return [Event(kind=EventKind.CONTENT, content=text)]
        thinking = block.get("thinking")
        if isinstance(thinking, str) and thinking:
            return [Event(kind=EventKind.REASONING, content=thinking)]
        partial = block.get("partial_json")
        tool = self._tools.get(index)
        if isinstance(partial, str) and tool is not None:
            tool["arguments"] += partial
        return []

    def _flush_tool(self, index: int | None) -> list[Event]:
        tool = self._tools.pop(index, None)
        if tool is None:
            return []
        return [Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
            "index": tool["index"],
            "id": tool["id"],
            "type": "function",
            "function": {"name": tool["name"],
                         "arguments": tool["arguments"] or "{}"},
        }])]
