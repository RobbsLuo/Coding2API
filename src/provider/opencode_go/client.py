"""OpenCode Go 上游客户端：三协议（OpenAI / Anthropic / Gemini）+ 会话头。

端点与鉴权（官方 Console 文档 `docs/console/harnesses` + 2026-12-01 探活）：

* Go 基址 `https://opencode.ai/inference/go`，三族各自一个根：
  - OpenAI 兼容 `POST /openai/v1/chat/completions`（`data: {...}` SSE）；
  - Anthropic `POST /anthropic/v1/messages`（`event: …` + `data: {...}` SSE）；
  - Gemini `POST /google/v1beta/models/<m>:streamGenerateContent`（裸 JSON 数组）；
* 模型清单 `GET /inference/go/v1/models`（**Go 自己的目录**，与按量档
  `/inference/v1/models` 不是同一份）；
* 认证 = `Authorization: Bearer <Go key>` + `x-opencode-session`。后者是 Go 的
  硬门禁：缺失即 `400 MissingSessionID`（实测无 key 也先撞它，说明校验在鉴权
  之前）；带合法 session 无 key 才 `401 "OpenCode Go requires an API key"`。

三条纪律：

1. **不 import `provider/zen`**：Go 与 zen 是两套端点 / 认证 / 目录，复用 zen
   的客户端会把 zen 的门禁伪装（UA 版本、伪造 bash/read 工具）带到付费档，
   而 Go 明确允许第三方 agent，不需要伪装；
2. **请求体按族分派**：入站是内部 chat 载荷（四个出口归一后的形状），出站由
   `_openai_body` / `_anthropic_body` / `_gemini_body` 各自翻译，绝不把 chat
   形状直接发出去——三族对 `messages` / `system` / `tools` / `stream` 的要求
   互不兼容（Anthropic 的 `system` 是顶层字段且必填 `max_tokens`；Gemini 是
   `contents` + `generationConfig`）；
3. **响应统一翻回中立事件**：三族的流式帧形状不同，解析后都产出
   `provider.base.Event`，上层四个出口不需要知道用的是哪族。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import secrets
import string
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar

import httpx

from ...engine.affinity import resolve_explicit
from ...engine.sse import SSEFrame, iter_frames
from ...provider import base
from ...provider.base import ErrKind, Event, EventKind, Model, Quota, Usage
from ...tasks.pacer import paced
from ..credential_fields import sanitize_header_value
from ..lazy_clients import LazyClients

# 三协议族（对外只有这三个值；配置写错在装配期就报错）。
PROTOCOLS: tuple[str, ...] = ("openai", "anthropic", "gemini")
DEFAULT_PROTOCOL = "openai"

# Go 端点根（公开事实，非用户可配置输入）。三族各自拼接：
#   {GO_API_ROOT}{GO_OPENAI_PATH} / {GO_ANTHROPIC_PATH} / {GO_GEMINI_PATH}
GO_API_ROOT = "/inference/go"
GO_MODELS_PATH = "/v1/models"
# Go 订阅用量端点（官方 Console Go 文档 2026-12 列出；本仓未用真号验证）：
# 响应形状 {"usage": {"rolling"|"weekly"|"monthly": {"status", "percent", "resetsAt"}}}，
# percent = 已用百分比（0-100），resetsAt = ISO 8601。只读这一个入口，不循环尝试别名。
GO_USAGE_PATH = "/v1/usage"
GO_OPENAI_PATH = "/openai/v1/chat/completions"
GO_ANTHROPIC_PATH = "/anthropic/v1/messages"
# Gemini 的路径里带模型名与 RPC 名，故是模板（`{model}` 占位）。
GO_GEMINI_PATH = "/google/v1beta/models/{model}:streamGenerateContent"

# 导入时可接受的 Key 字段名（与 Zen / Generic 同一套别名，方便批量脚本复用）。
API_KEY_FIELDS: tuple[str, ...] = ("api_key", "apiKey", "token", "access_token")

# Anthropic 族必填 `max_tokens`，缺失即 400。chat 载荷里没有这个字段时用它兜底
# （够一次普通回答；上游按实际用量计费，不会因为上限高就多扣）。
DEFAULT_MAX_TOKENS = 8192

# 与 `generic/protocol.py` / `compat/anthropic/response.py` 同一占位签名：
# 入站兼容层回灌历史 assistant 时只剩 `reasoning_content`，上游要求 thinking
# 块带 signature，故用本仓既有占位值。
_THINKING_SIGNATURE = "coding2api"

# 会话 id 形态与时间编码：与 Zen 同一套官方 `Identifier.create`（`ses_` + 12 位
# 时间 hex + 14 位 base62）。这里**独立实现**而不是 import zen——两个渠道的上游
# 门禁会各自演进（Go 明确允许第三方 agent，zen 免费层要伪装），共用一个编码器
# 会让一边的收紧/放松静默影响另一边。
_SESSION_ALPHABET = string.ascii_letters + string.digits
_SESSION_TIME_SHIFT = 0x1000
_SESSION_TIME_MASK = (1 << 48) - 1
SESSION_TIME_BUCKET_SECONDS = 300

# Gemini 的 finishReason → OpenAI 口径（下游出口按 OpenAI 语义翻译）。
_GEMINI_FINISH = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "OTHER": "stop",
}
# Anthropic 的 stop_reason → OpenAI 口径。
_ANTHROPIC_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


class UpstreamHTTPError(base.UpstreamHTTPError):
    """Go 上游非 2xx。分类见 `classify_status`。"""

    classify_status = staticmethod(lambda status, body: classify_status(status, body))


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """Go 档的状态码分类：**有真实 API key**，故 401 是 key 废了。

    与 zen 免费层相反（那边 401 只意味着「这个模型要付费 key」，判 INVALID 才
    不会把虚拟凭证打成死号）。这里凭证是用户自己订阅的 Go key：

    * 400 → INVALID（`MissingSessionID` / 请求体坏：换号无用，也不该冷却）
    * 401 → DEAD（key 失效 / 订阅过期；人工换 key 或 revive 才能恢复）
    * 403 → RESTRICTED（账号被上游限制，本地无解，长冷却后自动半开）
    * 404/422 → INVALID（模型不在 Go 目录里 / 请求写错）
    * 402 → CREDIT（Go 额度用尽，等月度窗口恢复）
    * 429 → SOFT（限流；`Retry-After` 由 `retry_hints` 抬到上游点名时刻）
    * 5xx → OTHER（累计后冷却）
    """
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status == 401:
        return ErrKind.DEAD
    if status == 403:
        return ErrKind.RESTRICTED
    if status == 402:
        return ErrKind.CREDIT
    if status == 429:
        return ErrKind.SOFT
    return ErrKind.OTHER


def _session_time_prefix(now_ms: int) -> str:
    """毫秒时间戳 → 会话 id 的 12 位十六进制前缀（官方编码的复刻）。"""
    value = (~(now_ms * _SESSION_TIME_SHIFT + 1)) & _SESSION_TIME_MASK
    return format(value, "012x")


def new_session_id(*, now_ms: int | None = None) -> str:
    """随机新会话 id（无会话线索时的兜底）。"""
    millis = int(time.time() * 1000) if now_ms is None else int(now_ms)
    suffix = "".join(secrets.choice(_SESSION_ALPHABET) for _ in range(14))
    return f"ses_{_session_time_prefix(millis)}{suffix}"


def conversation_session_id(payload: dict[str, Any], *,
                            now_ms: int | None = None) -> str | None:
    """请求体 → **同一对话稳定**的 session id；无会话线索返回 None。

    Go 的硬门禁只要求「有这个头」，但官方口径是同一段对话复用同一个值以命中
    prompt cache——每轮新开一个 session 等于每轮重建缓存。故按引擎的会话粘性
    口径（`affinity.resolve_explicit`：显式会话键 > 请求头会话标识）派生后缀，
    时间前缀按 `SESSION_TIME_BUCKET_SECONDS` 取整（同桶内同一对话恒定）。

    线索缺失时返回 None，调用方回落随机新 session（不制造假稳定）。
    """
    seed = resolve_explicit(payload)
    if seed is None:
        return None
    millis = int(time.time() * 1000) if now_ms is None else int(now_ms)
    bucket = SESSION_TIME_BUCKET_SECONDS * 1000
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    suffix = "".join(_SESSION_ALPHABET[byte % len(_SESSION_ALPHABET)]
                     for byte in digest[:14])
    return f"ses_{_session_time_prefix(millis - millis % bucket)}{suffix}"


# ---------------------------------------------------------------- 出站请求体


def _text_of(content: Any) -> str:
    """chat 的 `content`（字符串或 parts 数组）→ 纯文本（供 Anthropic/Gemini）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    return "\n".join(parts)


def _image_parts(content: Any) -> list[dict[str, Any]]:
    """chat 里的 `image_url` parts → 中立图片块（两族各自再翻译）。

    只认 data URL 与 http(s) URL：其余形态（file id 等）本服务不解析，丢弃而不
    报错——一条读不懂的图片不该让整轮对话 400。
    """
    if not isinstance(content, list):
        return []
    images: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            continue
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else None
        if isinstance(url, str) and url:
            images.append({"url": url})
    return images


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


def _split_system(
    messages: list[dict[str, Any]],
) -> tuple[str | list[dict[str, Any]], list[dict[str, Any]]]:
    """拆出**开头连续**的 system 消息（Anthropic 的 `system` 是顶层字段）。

    只提升连续前缀；首个非 system 消息之后的 mid-session system 留在 rest
    中按原位置输出，不能一律顶到顶层（会改变对话语义）。
    """
    contents: list[Any] = []
    rest: list[dict[str, Any]] = []
    in_prefix = True
    for message in messages:
        if in_prefix and message.get("role") == "system":
            contents.append(message.get("content"))
        else:
            in_prefix = False
            rest.append(message)
    groups = [_system_blocks(content) for content in contents]
    nonempty = [blocks for blocks in groups if blocks]
    if not nonempty:
        return "", rest
    if any("cache_control" in block for blocks in nonempty for block in blocks):
        combined: list[dict[str, Any]] = []
        for blocks in nonempty:
            if combined:
                combined.append({"type": "text", "text": "\n\n"})
            combined.extend(blocks)
        return combined, rest
    return "\n\n".join(
        "".join(block["text"] for block in blocks) for blocks in nonempty), rest


def _anthropic_image(value: Any) -> dict[str, Any] | None:
    """chat 的 `image_url` 值 → Anthropic `image` 块（data URL 拆 base64）。"""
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


def _anthropic_content_blocks(content: Any) -> list[dict[str, Any]]:
    """chat content → Anthropic 内容块数组（保留块上的 `cache_control`）。"""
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
            image = _anthropic_image(part.get("image_url"))
            if image is not None:
                if marker is not None:
                    image["cache_control"] = marker
                blocks.append(image)
    return blocks


def _anthropic_tool_result_content(content: Any) -> str | list[dict[str, Any]]:
    """tool 结果：纯文本保持字符串；含图片/标记时用内容块数组。"""
    blocks = _anthropic_content_blocks(content)
    if not blocks:
        return ""
    if all(block["type"] == "text" for block in blocks) and not any(
            "cache_control" in block for block in blocks):
        return "\n".join(block["text"] for block in blocks)
    return blocks


def _anthropic_thinking_block(message: dict[str, Any]) -> dict[str, Any] | None:
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        return {"type": "thinking", "thinking": reasoning,
                "signature": _THINKING_SIGNATURE}
    return None


def _anthropic_tools(tools: Any) -> list[dict[str, Any]]:
    """OpenAI `tools` → Anthropic `tools`（`input_schema` 取代 `parameters`）。"""
    if not isinstance(tools, list):
        return []
    converted: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        schema = function.get("parameters")
        converted_tool: dict[str, Any] = {
            "name": name,
            "description": str(function.get("description") or ""),
            "input_schema": schema if isinstance(schema, dict)
            else {"type": "object", "properties": {}},
        }
        marker = tool.get("cache_control")
        if marker is not None:
            converted_tool["cache_control"] = marker
        converted.append(converted_tool)
    return converted


def _anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """chat messages → Anthropic messages（含 mid-system / tool_result / thinking）。"""
    converted: list[dict[str, Any]] = []

    def append(message: dict[str, Any]) -> None:
        previous = converted[-1] if converted else None
        if (previous is not None and previous["role"] == message["role"]
                and isinstance(previous["content"], list)
                and isinstance(message["content"], list)):
            previous["content"].extend(message["content"])
        else:
            converted.append(message)

    for message in messages:
        role = message.get("role")
        if role == "system":
            content = _system_content(message.get("content"))
            if content is not None:
                append({"role": "system", "content": content})
            continue
        if role == "tool":
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": _anthropic_tool_result_content(message.get("content")),
            }
            marker = message.get("cache_control")
            if marker is not None:
                result["cache_control"] = marker
            append({"role": "user", "content": [result]})
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            thinking = _anthropic_thinking_block(message)
            if thinking is not None:
                blocks.append(thinking)
            blocks.extend(_anthropic_content_blocks(message.get("content")))
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict):
                    continue
                raw_args = function.get("arguments")
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
                except ValueError:
                    # 坏 arguments 已经由兼容层 fail-closed，这里只兜住非 JSON 串
                    args = {}
                tool_block: dict[str, Any] = {
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "input": args if isinstance(args, dict) else {},
                }
                marker = call.get("cache_control")
                if marker is not None:
                    tool_block["cache_control"] = marker
                blocks.append(tool_block)
            if blocks:
                append({"role": "assistant", "content": blocks})
            continue
        blocks = _anthropic_content_blocks(message.get("content"))
        if blocks:
            append({"role": "user", "content": blocks})
    return converted


def _anthropic_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """chat 载荷 → Anthropic Messages 请求体（Go 的 `/anthropic/v1/messages`）。"""
    system, rest = _split_system(payload.get("messages") or [])
    body: dict[str, Any] = {
        "model": model,
        "messages": _anthropic_messages(rest),
        "max_tokens": payload.get("max_tokens") or DEFAULT_MAX_TOKENS,
        "stream": True,
    }
    if system:
        body["system"] = system
    for key in ("temperature", "top_p"):
        if payload.get(key) is not None:
            body[key] = payload[key]
    if payload.get("stop") is not None:
        stop = payload["stop"]
        body["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    tools = _anthropic_tools(payload.get("tools"))
    if tools:
        body["tools"] = tools
    return body


def _gemini_parts(content: Any) -> list[dict[str, Any]]:
    """chat content → Gemini `parts`（文本 + inline/URL 图片）。"""
    parts: list[dict[str, Any]] = []
    text = _text_of(content)
    if text:
        parts.append({"text": text})
    for image in _image_parts(content):
        url = image["url"]
        if url.startswith("data:"):
            header, _, data = url.partition(",")
            mime = header[len("data:"):].split(";", 1)[0] or "image/png"
            parts.append({"inline_data": {"mime_type": mime, "data": data}})
        else:
            parts.append({"file_data": {"file_uri": url}})
    return parts


def _gemini_tools(tools: Any) -> list[dict[str, Any]]:
    """OpenAI `tools` → Gemini `tools[].functionDeclarations`。"""
    if not isinstance(tools, list):
        return []
    declarations: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        declaration: dict[str, Any] = {"name": name}
        description = function.get("description")
        if isinstance(description, str) and description:
            declaration["description"] = description
        schema = function.get("parameters")
        if isinstance(schema, dict):
            declaration["parameters"] = schema
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else []


def _gemini_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """chat 载荷 → Gemini `generateContent` 请求体（`system` 是顶层 instruction）。"""
    system, rest = _split_system(payload.get("messages") or [])
    contents: list[dict[str, Any]] = []
    for message in rest:
        role = message.get("role")
        if role == "tool":
            contents.append({"role": "user", "parts": [{
                "functionResponse": {
                    "name": str(message.get("name") or message.get("tool_call_id") or ""),
                    "response": {"content": _text_of(message.get("content"))},
                },
            }]})
            continue
        parts = _gemini_parts(message.get("content"))
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            raw_args = function.get("arguments")
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) and raw_args else {}
            except ValueError:
                args = {}
            parts.append({"functionCall": {
                "name": str(function.get("name") or ""),
                "args": args if isinstance(args, dict) else {},
            }})
        if parts:
            contents.append({"role": "model" if role == "assistant" else "user",
                             "parts": parts})
    body: dict[str, Any] = {"contents": contents}
    system_text = _text_of(system)
    if system_text:
        body["systemInstruction"] = {"parts": [{"text": system_text}]}
    config: dict[str, Any] = {}
    for src, dst in (("temperature", "temperature"), ("top_p", "topP"),
                     ("max_tokens", "maxOutputTokens")):
        if payload.get(src) is not None:
            config[dst] = payload[src]
    if payload.get("stop") is not None:
        stop = payload["stop"]
        config["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)
    if config:
        body["generationConfig"] = config
    tools = _gemini_tools(payload.get("tools"))
    if tools:
        body["tools"] = tools
    return body


def _openai_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """chat 载荷 → OpenAI Chat Completions 请求体（深拷 messages，强制流式）。"""
    body = dict(payload)
    body["messages"] = copy.deepcopy(payload.get("messages"))
    body["model"] = model
    body["stream"] = True
    # Go 的 OpenAI 族只认 system/user/assistant/tool：客户端（PI 等）把 system
    # 转成 developer 时上游直接判 400，与其余渠道共用同一份归一。
    base.normalize_developer_role(body["messages"])
    return body


# ---------------------------------------------------------------- 流内事件解析


def _usage_from_openai(raw: dict[str, Any]) -> Usage:
    """标准 OpenAI `usage` → 中立 Usage（含 cached_tokens / cost）。"""
    def number(*keys: str) -> int | None:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return None

    details = raw.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    usage = Usage(
        input_tokens=number("prompt_tokens", "input_tokens"),
        output_tokens=number("completion_tokens", "output_tokens"),
        cached_tokens=cached if isinstance(cached, int) and not isinstance(cached, bool) else None,
    )
    cost = raw.get("cost")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        # Go 在 usage 里直接给本次扣费（限额内为 0）：上游真值，不是估算。
        usage.credit = float(cost)
    return usage


def _error_event(error: dict[str, Any]) -> Event:
    """流内 `{"error": {...}}` 信封（三族共用形状）。"""
    raw_code = error.get("code")
    code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    message = error.get("message")
    return Event(kind=EventKind.ERROR, error_code=code,
                 error_message=str(message) if message is not None else "")


def _payload(frame: SSEFrame, label: str) -> dict[str, Any] | None:
    """SSE 帧 → JSON 对象；空帧 / `[DONE]` 返回 None，坏帧显式失败。"""
    if not frame.data:
        return None
    if frame.data.strip() == "[DONE]":
        return None
    try:
        data = json.loads(frame.data)
    except ValueError as error:
        raise base.UpstreamProtocolViolation(
            f"{label} returned a non-JSON frame") from error
    if not isinstance(data, dict):
        raise base.UpstreamProtocolViolation(f"{label} frame is not a JSON object")
    return data


def _openai_events(frame: SSEFrame) -> list[Event]:
    """OpenAI 族一帧 → 事件（同一 chunk 可同时带正文与 finish_reason）。"""
    payload = _payload(frame, "OpenCode Go")
    if payload is None:
        return []
    error = payload.get("error")
    if isinstance(error, dict):
        return [_error_event(error)]
    events: list[Event] = []
    choice = (payload.get("choices") or [None])[0]
    if isinstance(choice, dict):
        delta = choice.get("delta")
        if isinstance(delta, dict):
            reasoning = delta.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning:
                events.append(Event(kind=EventKind.REASONING, content=reasoning))
            calls = delta.get("tool_calls")
            if isinstance(calls, list) and calls:
                events.append(Event(kind=EventKind.TOOL_CALLS, tool_calls=calls))
            content = delta.get("content")
            if isinstance(content, str) and content:
                events.append(Event(kind=EventKind.CONTENT, content=content))
        finish = choice.get("finish_reason")
        if isinstance(finish, str) and finish:
            events.append(Event(kind=EventKind.FINISH, finish_reason=finish))
    usage = payload.get("usage")
    if isinstance(usage, dict):
        events.append(Event(kind=EventKind.USAGE, usage=_usage_from_openai(usage)))
    model = payload.get("model")
    if isinstance(model, str) and model:
        for event in events:
            event.model = model
    return events


def _anthropic_events(frame: SSEFrame) -> list[Event]:
    """Anthropic 族一帧 → 事件（`message_start` / `content_block_delta` / …）。"""
    payload = _payload(frame, "OpenCode Go")
    if payload is None:
        return []
    kind = payload.get("type")
    if kind == "error":
        error = payload.get("error")
        return [_error_event(error if isinstance(error, dict) else payload)]
    if kind == "message_start":
        message = payload.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if isinstance(usage, dict):
            return [Event(kind=EventKind.USAGE, usage=Usage(
                input_tokens=_int_of(usage.get("input_tokens")),
                output_tokens=_int_of(usage.get("output_tokens")),
                cached_tokens=_int_of(usage.get("cache_read_input_tokens")),
                reasoning_tokens=_anthropic_reasoning_tokens(usage),
            ))]
        return []
    if kind == "content_block_start":
        block = payload.get("content_block")
        if isinstance(block, dict) and block.get("type") == "tool_use":
            return [Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
                "index": payload.get("index") or 0,
                "id": str(block.get("id") or ""),
                "type": "function",
                "function": {"name": str(block.get("name") or ""), "arguments": ""},
            }])]
        return []
    if kind == "content_block_delta":
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            return []
        if delta.get("type") == "text_delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                return [Event(kind=EventKind.CONTENT, content=text)]
        if delta.get("type") == "thinking_delta":
            thinking = delta.get("thinking")
            if isinstance(thinking, str) and thinking:
                return [Event(kind=EventKind.REASONING, content=thinking)]
        if delta.get("type") == "input_json_delta":
            partial = delta.get("partial_json")
            if isinstance(partial, str) and partial:
                return [Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
                    "index": payload.get("index") or 0,
                    "function": {"arguments": partial},
                }])]
        return []
    if kind == "message_delta":
        events: list[Event] = []
        usage = payload.get("usage")
        if isinstance(usage, dict):
            # usage 必须先于 FINISH：出口在 FINISH 处收尾，反过来会把用量吞成 0。
            events.append(Event(kind=EventKind.USAGE, usage=Usage(
                output_tokens=_int_of(usage.get("output_tokens")),
                reasoning_tokens=_anthropic_reasoning_tokens(usage),
            )))
        delta = payload.get("delta")
        reason = delta.get("stop_reason") if isinstance(delta, dict) else None
        if isinstance(reason, str) and reason:
            events.append(Event(kind=EventKind.FINISH,
                                finish_reason=_ANTHROPIC_FINISH.get(reason, "stop")))
        return events
    return []


def _int_of(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _anthropic_reasoning_tokens(usage: dict[str, Any]) -> int | None:
    """Anthropic `output_tokens_details.thinking_tokens` → 中立思考 token。"""
    details = usage.get("output_tokens_details")
    if not isinstance(details, dict):
        return None
    return _int_of(details.get("thinking_tokens"))


def _gemini_events(frame: SSEFrame) -> list[Event]:
    """Gemini 族一帧 → 事件（`candidates[0].content.parts` + `usageMetadata`）。"""
    payload = _payload(frame, "OpenCode Go")
    if payload is None:
        return []
    error = payload.get("error")
    if isinstance(error, dict):
        return [_error_event(error)]
    events: list[Event] = []
    candidate = (payload.get("candidates") or [None])[0]
    if isinstance(candidate, dict):
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                events.append(Event(kind=EventKind.CONTENT, content=text))
            call = part.get("functionCall")
            if isinstance(call, dict):
                events.append(Event(kind=EventKind.TOOL_CALLS, tool_calls=[{
                    "index": 0,
                    "id": str(call.get("name") or ""),
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(call.get("args") or {}),
                    },
                }]))
        reason = candidate.get("finishReason")
        if isinstance(reason, str) and reason:
            events.append(Event(kind=EventKind.FINISH,
                                finish_reason=_GEMINI_FINISH.get(reason, "stop")))
    meta = payload.get("usageMetadata")
    if isinstance(meta, dict):
        events.append(Event(kind=EventKind.USAGE, usage=Usage(
            input_tokens=_int_of(meta.get("promptTokenCount")),
            output_tokens=_int_of(meta.get("candidatesTokenCount")),
            reasoning_tokens=_int_of(meta.get("thoughtsTokenCount")),
            cached_tokens=_int_of(meta.get("cachedContentTokenCount")),
        )))
    return events


def _parse_events(protocol: str, frame: SSEFrame) -> list[Event]:
    """按协议族分派帧解析（未知族在构造期已挡，这里不重复校验）。"""
    if protocol == "anthropic":
        return _anthropic_events(frame)
    if protocol == "gemini":
        return _gemini_events(frame)
    return _openai_events(frame)


def _iter_gemini_frames(chunks: AsyncIterator[bytes]) -> AsyncIterator[SSEFrame]:
    """Gemini 的流式响应是**裸 JSON 数组分片**（`[{...},{...}]`），不是 SSE。

    逐块解码后按顶层对象边界切开：官方 `streamGenerateContent` 默认把结果拼成
    一个数组（除非加 `?alt=sse`），故不能用 `iter_frames`。切分只认括号深度，
    引号内的 `{` / `}` 由 `_in_string` 状态机跳过——正文里出现花括号是常态。
    """

    async def _frames() -> AsyncIterator[SSEFrame]:
        buffer = ""
        index = 0
        start = -1
        depth = 0
        in_string = False
        escaped = False
        async for chunk in chunks:
            buffer += chunk.decode("utf-8", "ignore")
            while index < len(buffer):
                char = buffer[index]
                if in_string:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_string = False
                elif char == '"':
                    in_string = True
                elif char == "{":
                    if depth == 0:
                        start = index
                    depth += 1
                elif char == "}" and depth:
                    depth -= 1
                    if depth == 0 and start >= 0:
                        yield SSEFrame(event="", data=buffer[start:index + 1])
                        start = -1
                index += 1
            # 丢掉已消费的前缀，未闭合的对象留在缓冲里等下一块
            cut = start if (depth and start >= 0) else index
            buffer = buffer[cut:]
            index -= cut
            if start >= 0:
                start -= cut

    return _frames()


# ---------------------------------------------------------------- 客户端


class OpenCodeGoClient(LazyClients):
    """Go 三协议客户端：对话（按族）+ 模型清单。

    端点由构造参数注入（`host` + 三个路径），便于测试与后续上游演进；认证与
    会话头在 `headers` 里统一生成——**每次请求都带 `x-opencode-session`**，
    这是 Go 的硬门禁，不做「先试不带、400 再补」的重试。
    """

    def __init__(self, *, host: str, api_root: str = GO_API_ROOT,
                 protocol: str = DEFAULT_PROTOCOL,
                 user_agent: str = "opencode/latest/cli",
                 session_id: str | None = None,
                 stream_client: httpx.AsyncClient | None = None,
                 short_client: httpx.AsyncClient | None = None,
                 proxy: str | None = None) -> None:
        if protocol not in PROTOCOLS:
            raise ValueError(f"未知 Go 协议族 {protocol!r}，可选 {PROTOCOLS}")
        self.host = host.rstrip("/")
        self.api_root = api_root.rstrip("/")
        self.protocol = protocol
        self.user_agent = user_agent
        # 显式注入的固定 session（测试/单槽部署用）；None = 按请求派生
        self.session_id = session_id
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy

    def headers(self, api_key: str, payload: dict[str, Any] | None = None) -> dict[str, str]:
        """出站头：`Bearer` + `x-opencode-session`（Go 缺后者直接 400）。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": self.user_agent,
            "x-opencode-session": (self.session_id
                                   or conversation_session_id(payload or {})
                                   or new_session_id()),
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def models_url(self) -> str:
        return f"{self.host}{self.api_root}{GO_MODELS_PATH}"

    def usage_url(self) -> str:
        return f"{self.host}{self.api_root}{GO_USAGE_PATH}"

    def chat_url(self, model: str = "") -> str:
        """按协议族拼对话 URL（Gemini 的模型名在路径里，故要 model）。"""
        if self.protocol == "anthropic":
            return f"{self.host}{self.api_root}{GO_ANTHROPIC_PATH}"
        if self.protocol == "gemini":
            return f"{self.host}{self.api_root}{GO_GEMINI_PATH.format(model=model)}"
        return f"{self.host}{self.api_root}{GO_OPENAI_PATH}"

    def build_body(self, payload: dict[str, Any], model: str) -> dict[str, Any]:
        """chat 载荷 → 该协议族的请求体。"""
        if self.protocol == "anthropic":
            return _anthropic_body(payload, model)
        if self.protocol == "gemini":
            return _gemini_body(payload, model)
        return _openai_body(payload, model)

    async def stream_chat(self, payload: dict[str, Any], model: str,
                          api_key: str = "") -> AsyncIterator[Event]:
        """逐帧产出中立事件；非 2xx 抛 `UpstreamHTTPError`。"""
        body = self.build_body(payload, model)
        headers = self.headers(api_key, payload)
        async with self._stream.stream(
            "POST", self.chat_url(model), json=body, headers=headers,
        ) as response:
            if response.status_code >= 400:
                raise UpstreamHTTPError(response.status_code,
                                        await base.read_body_bounded(response),
                                        **base.retry_hints(response.headers))
            if self.protocol == "gemini":
                async for frame in _iter_gemini_frames(response.aiter_bytes()):
                    for event in _gemini_events(frame):
                        yield event
                return
            async for frame in iter_frames(response.aiter_bytes()):
                for event in _parse_events(self.protocol, frame):
                    yield event

    async def fetch_models(self, api_key: str = "") -> list[Model]:
        """`GET /inference/go/v1/models`：Go 目录是**唯一真源**，不做静态差集。

        清单里非 chat 类型（decision / embedding / image …）一律跳过：本渠道
        只接对话四协议，混进来只会让 Playground 出现「选了必 400」的条目。
        """
        headers = self.headers(api_key)
        headers.pop("Accept", None)
        response = await self._short.get(self.models_url(), headers=headers)
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response),
                                    **base.retry_hints(response.headers))
        try:
            data = response.json()
        except ValueError as error:
            raise base.UpstreamProtocolViolation(
                "non-JSON models response") from error
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise base.UpstreamProtocolViolation("models response missing data list")
        models: list[Model] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not (isinstance(model_id, str) and model_id):
                continue
            kind = item.get("type")
            if isinstance(kind, str) and kind.strip().lower() not in ("", "chat"):
                continue
            name = item.get("name")
            models.append(Model(id=model_id,
                                name=name if isinstance(name, str) else ""))
        if not models:
            raise base.UpstreamProtocolViolation("models api returned no models")
        return models

    async def fetch_usage(self, api_key: str = "") -> dict[str, Any]:
        """`GET /inference/go/v1/usage`：Go 订阅三窗口用量（普通 JSON）。"""
        headers = self.headers(api_key)
        headers.pop("Accept", None)
        response = await self._short.get(self.usage_url(), headers=headers)
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response),
                                    **base.retry_hints(response.headers))
        try:
            data = response.json()
        except ValueError as error:
            raise base.UpstreamProtocolViolation("non-JSON usage response") from error
        if not isinstance(data, dict):
            raise base.UpstreamProtocolViolation("usage response is not a JSON object")
        return data

    async def fetch_quota(self, api_key: str = "") -> Quota:
        """读取并解析 Go 订阅额度；读不懂返回 `probe_failed=True`。"""
        return _quota_from_usage(await self.fetch_usage(api_key))


@dataclass(slots=True)
class OpenCodeGoProvider:
    """Provider 协议实现：Go 订阅档 + 真实 API key。

    只实现对话 / 模型列表 / 额度三件事。签到、成长、活跃上报、token 刷新一律
    **不实现**——任务层用 `getattr` 探测，缺方法就跳过。
    """

    client: OpenCodeGoClient = field(
        default_factory=lambda: OpenCodeGoClient(host=""))
    pacer: Any | None = None

    id: str = "opencode_go"

    # Go 档没有向量端点（`/inference/go` 只覆盖三族对话），故显式声明 False：
    # `/v1/embeddings` 的路由只看这个标记（见 `base.supports_embeddings`）。
    supports_embeddings: ClassVar[bool] = False

    def import_credential(self, raw: dict) -> dict:
        """导入：`{"api_key": "sk-…"}` / `{"apiKey": …}` / 裸字符串 → 落 Key。"""
        if isinstance(raw, str):
            raw = {"api_key": raw}
        if not isinstance(raw, dict):
            return {}
        for key in API_KEY_FIELDS:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return {"api_key": sanitize_header_value(value.strip())}
        return {}

    def classify(self, status: int, body: bytes) -> ErrKind:
        return classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        """Go 订阅三窗口用量 → 0-100 标度；任何读取/形状异常都回落「未知」。"""
        moment = int(time.time())
        try:
            return await self.client.fetch_quota(_api_key(credential_data))
        except (httpx.HTTPError, base.UpstreamHTTPError,
                base.UpstreamProtocolViolation):
            return Quota(probe_failed=True, probed_at=moment)

    async def list_models(self, credential_data: dict) -> list[Model]:
        return await self.client.fetch_models(_api_key(credential_data))

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        api_key = _api_key(credential_data)
        async with paced(self.pacer, self.id):
            async for event in self.client.stream_chat(payload, model, api_key):
                yield event

    async def aclose(self) -> None:
        await self.client.aclose()


def _api_key(credential_data: dict) -> str:
    return str(credential_data.get("api_key") or "")


# Go 订阅三个额度窗口，顺序与上游响应一致（也是 packages 的展示顺序）。
_USAGE_WINDOWS = ("rolling", "weekly", "monthly")


def _percent_of(window: dict[str, Any]) -> float | None:
    """校验窗口 `percent`（已用百分比 0-100）与 `status`。"""
    percent = window.get("percent")
    status = window.get("status")
    if (isinstance(percent, bool) or not isinstance(percent, (int, float))
            or not math.isfinite(percent) or percent < 0 or percent > 100):
        return None
    if not isinstance(status, str) or not status:
        return None
    return float(percent)


def _parse_reset(value: Any) -> int | None:
    """ISO 8601 `resetsAt` → epoch 秒；非法/缺失返回 None。"""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp())


def _quota_from_usage(body: Any, *, now: int | None = None) -> Quota:
    """Go `usage` 响应 → Quota（0-100 刻度，取最紧窗口为 remaining）。

    三个窗口缺一不可：缺字段/类型不对/超范围都按「未知」处理，绝不默认成
    0% 已用（会被判成还有额度）或 0 剩余（会误判耗尽）。
    """
    stamp = int(time.time()) if now is None else now
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return Quota(probe_failed=True, probed_at=stamp)
    packages: list[dict[str, Any]] = []
    remaining_candidates: list[float] = []
    reset_candidates: list[int] = []
    for name in _USAGE_WINDOWS:
        window = usage.get(name)
        if not isinstance(window, dict):
            return Quota(probe_failed=True, probed_at=stamp)
        percent = _percent_of(window)
        reset = _parse_reset(window.get("resetsAt"))
        if percent is None or reset is None:
            return Quota(probe_failed=True, probed_at=stamp)
        packages.append({"name": name, "total": 100.0,
                         "used": percent, "end": reset})
        remaining_candidates.append(100.0 - percent)
        reset_candidates.append(reset)
    return Quota(
        remaining=min(remaining_candidates),
        total=100.0,
        cycle_end=min(reset_candidates),
        packages=packages,
        probed_at=stamp,
    )
