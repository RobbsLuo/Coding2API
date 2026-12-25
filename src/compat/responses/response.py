"""Responses 出站：中立 Event → Responses SSE 帧 / 非流式对象。

字段形状全部取自官方 openai-python 3.x 的类型定义（由 OpenAI OpenAPI
生成，见 `openai/types/responses/*.py`），不凭记忆写。本模块只发 Codex
CLI 会话需要的子集：

    response.created
    response.in_progress
    response.output_item.added        （message / reasoning / function_call /
                                       custom_tool_call）
    response.content_part.added       （output_text）
    response.output_text.delta × N
    response.output_text.done
    response.content_part.done
    response.output_item.done
    response.function_call_arguments.delta / .done
    response.custom_tool_call_input.delta / .done
    response.reasoning_summary_text.delta / .done
    response.completed | response.incomplete

Responses 协议**没有 `[DONE]` 哨兵**，终止事件本身就是结束；`done_sent`
在发出终止事件时置位，供 executor 区分「正常收尾」与「中途断开」。
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

from ...provider.base import Event, EventKind, Usage


def _id(prefix: str, index: int | None = None) -> str:
    """生成唯一 ID；带输出下标时追加 `_<index>`，同响应内多 item 可读且不撞。"""
    suffix = "" if index is None else f"_{index}"
    return f"{prefix}_{uuid.uuid4().hex}{suffix}"


def _frame(event_type: str, payload: dict[str, Any]) -> bytes:
    """Responses SSE 帧：`event:` 行 + `data:` 行（与官方格式一致）。"""
    body = {"type": event_type, **payload}
    return (f"event: {event_type}\n"
            f"data: {json.dumps(body, ensure_ascii=False)}\n\n").encode()


def _tool_usage_payload(web_search_requests: int) -> dict[str, Any]:
    """OpenAI Responses 的 tool_usage：网关代执行的 web_search 计数。"""
    if web_search_requests <= 0:
        return {}
    return {"tool_usage": {"web_search": {"num_requests": web_search_requests}}}


def _usage_payload(usage: Usage | None, *, web_search_requests: int = 0) -> dict[str, Any]:
    """Responses 的 usage 形状：必填计数缺省 0；可选明细未上报就不写。

    `cached_tokens` / `reasoning_tokens` / `cache_creation_tokens` 缺失或
    null 时省略对应 key，避免把「未观测」伪装成「0 命中」。
    `tool_usage` 同样只在确有 web search 调用时出现；上游已报计数与网关
    实际执行数合并去重取较大值（不叠加）。
    """
    prompt = (usage.input_tokens if usage is not None else None) or 0
    completion = (usage.output_tokens if usage is not None else None) or 0
    input_details: dict[str, int] = {}
    output_details: dict[str, int] = {}
    upstream_requests = 0
    if usage is not None:
        if usage.cached_tokens is not None:
            input_details["cached_tokens"] = usage.cached_tokens
        if usage.cache_creation_tokens:
            input_details["cache_creation_tokens"] = usage.cache_creation_tokens
        if usage.reasoning_tokens is not None:
            output_details["reasoning_tokens"] = usage.reasoning_tokens
        upstream_requests = usage.web_search_requests or 0
    web_search = max(web_search_requests, upstream_requests)
    return {
        "input_tokens": prompt,
        "input_tokens_details": input_details,
        "output_tokens": completion,
        "output_tokens_details": output_details,
        "total_tokens": prompt + completion,
        **_tool_usage_payload(web_search),
    }


def _empty_response(model: str, response_id: str, created_at: int, *,
                    status: str = "in_progress") -> dict[str, Any]:
    """Response 对象的公共骨架；`output` 由调用方填充。

    必填字段（官方类型）：id / created_at / model / object / output /
    parallel_tool_calls / tool_choice / tools。
    """
    return {
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "status": status,
        "model": model,
        "output": [],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "metadata": {},
        "previous_response_id": None,
        "reasoning": None,
        "text": None,
        "temperature": None,
        "top_p": None,
        "truncation": "disabled",
        "user": None,
    }


def _text_part(text: str) -> dict[str, Any]:
    return {"type": "output_text", "text": text, "annotations": []}


def _error_code_for(code: str) -> str:
    """本服务的错误码 → Responses/Codex 认识的错误码。

    Codex CLI 按 code 分类（见 codex-rs/codex-api/src/sse/responses.rs）：
    `context_length_exceeded` / `rate_limit_exceeded` / `server_is_overloaded`
    / `insufficient_quota` 等，未识别的一律按「可重试」处理。
    """
    return {
        "invalid_request": "invalid_request",
        "no_healthy_credential": "server_is_overloaded",
        "internal_error": "internal_error",
    }.get(code, code)


class ResponsesStreamTranslator:
    """把 Event 序列翻译为 Responses SSE 帧序列。

    接口与 `compat.openai.response.StreamTranslator` 对齐（translate /
    finish / keepalive / usage / done_sent），由 executor 注入使用，
    因此引擎侧的轮换、冷却、统计逻辑完全无感。
    """

    def __init__(self, model: str, *, response_id: str | None = None,
                 created_at: int | None = None,
                 custom_tools: frozenset[str] = frozenset(),
                 web_search_requests: int = 0) -> None:
        self.model = model
        self.response_id = response_id or _id("resp")
        self.created_at = created_at if created_at is not None else int(time.time())
        # 本次请求经 Responses 入站桥接成 function 的 custom 工具名：同名
        # tool_call 出口还原为 custom_tool_call + input（其余保持 function_call）。
        self._custom_tools = frozenset(custom_tools)
        self.usage: Usage | None = None
        self._web_search_requests = web_search_requests
        # 挂起的 finish_reason：等 finish()（上游 EOF）再收尾，以带上最终 usage
        self._pending_finish: str | None = None
        self.done_sent = False
        self._sequence = 0
        self._created = False
        self._order: list[int] = []                 # output_index 顺序
        self._items: dict[int, dict[str, Any]] = {}
        self._text_index: int | None = None
        self._text: list[str] = []
        self._reasoning_index: int | None = None
        self._reasoning: list[str] = []
        # chat 的 tool_calls index → 本出口的 output_index 与其参数累积
        self._tool_slots: dict[int, dict[str, Any]] = {}

    # ------------------------------------------------------------ 内部工具

    def _next_sequence(self) -> int:
        value = self._sequence
        self._sequence += 1
        return value

    def _emit(self, event_type: str, payload: dict[str, Any]) -> bytes:
        return _frame(event_type, {"sequence_number": self._next_sequence(), **payload})

    def _add_item(self, item: dict[str, Any]) -> int:
        index = len(self._order)
        self._order.append(index)
        self._items[index] = item
        return index

    def _response_snapshot(self, *, status: str,
                           incomplete_reason: str | None = None) -> dict[str, Any]:
        response = _empty_response(self.model, self.response_id, self.created_at,
                                   status=status)
        output = [self._items[i] for i in self._order]
        phase = "commentary" if self._tool_slots else "final_answer"
        for item in output:
            if item.get("type") == "message":
                item["phase"] = phase
        response["output"] = output
        response["usage"] = _usage_payload(
            self.usage, web_search_requests=self._web_search_requests)
        if incomplete_reason is not None:
            response["incomplete_details"] = {"reason": incomplete_reason}
        return response

    # ------------------------------------------------------------ 事件翻译

    def translate(self, event: Event) -> Iterator[bytes]:
        if event.kind is EventKind.USAGE:
            # 与 chat 出口一致：usage 不单独成帧，留给终止事件承载
            self.usage = event.usage
            return
        if event.kind is EventKind.ERROR:
            # executor 在调用 translate 前已拦截流内错误事件；这里只做兜底
            yield from self._fail(event.error_message or "upstream error")
            return
        if event.kind is EventKind.CONTENT and event.content:
            yield from self._content(event.content)
            return
        if event.kind is EventKind.REASONING and event.content:
            yield from self._reasoning_event(event.content)
            return
        if event.kind is EventKind.TOOL_CALLS and event.tool_calls:
            yield from self._tool_calls(event.tool_calls)
            return
        if event.kind is EventKind.FINISH:
            self._pending_finish = event.finish_reason or "stop"

    def finish(self) -> Iterator[bytes]:
        """流结束：统一发终止事件（挂起的 FINISH 原因，缺省按 stop）。"""
        yield from self._close(self._pending_finish or "stop")

    @property
    def output_text(self) -> str:
        """已产出的正文（会话前缀落库用；与终止帧里的 `output_text` 同源）。"""
        return "".join(self._text)

    @property
    def has_tool_calls(self) -> bool:
        """本轮是否发过工具调用：这类轮次无法只用正文还原，不落会话前缀。"""
        return bool(self._tool_slots)

    def keepalive(self) -> bytes:
        """SSE 注释帧心跳（与 chat 出口同一约定）。

        **不能改成 `event: ping`**：Responses API 没有 ping 事件类型，严格
        解析器收到未知事件会直接报错（`MAXeaglet/commandcode-proxy` 的实测
        结论，与 Anthropic 出口的处理相反）。
        """
        from ...engine.sse import SSE_COMMENT

        return SSE_COMMENT

    def error_frame(self, message: str, code: str) -> bytes:
        """出口错误帧：Responses 用 `response.failed` 事件（无 [DONE] 哨兵）。"""
        return b"".join(self._fail(message, code=_error_code_for(code)))

    # ------------------------------------------------------------ 分块细节

    def _content(self, chunk: str) -> Iterator[bytes]:
        if not self._created:
            yield from self._created_event()
        if self._text_index is None:
            index = len(self._order)
            item = {"id": _id("msg", index), "type": "message",
                    "role": "assistant", "status": "in_progress",
                    "content": [_text_part("")]}
            index = self._add_item(item)
            self._text_index = index
            item = self._items[index]
            yield self._emit("response.output_item.added", {
                "output_index": index, "item": item})
            yield self._emit("response.content_part.added", {
                "output_index": index, "item_id": item["id"], "content_index": 0,
                "part": _text_part("")})
        self._text.append(chunk)
        item = self._items[self._text_index]
        yield self._emit("response.output_text.delta", {
            "output_index": self._text_index, "item_id": item["id"],
            "content_index": 0, "delta": chunk, "logprobs": []})

    def _reasoning_event(self, chunk: str) -> Iterator[bytes]:
        if not self._created:
            yield from self._created_event()
        if self._reasoning_index is None:
            index = len(self._order)
            item = {"id": _id("rs", index), "type": "reasoning",
                    "summary": [], "status": "in_progress"}
            index = self._add_item(item)
            self._reasoning_index = index
            item = self._items[index]
            item["summary"] = [{"type": "summary_text", "text": ""}]
            yield self._emit("response.output_item.added", {
                "output_index": index, "item": item})
            yield self._emit("response.reasoning_summary_part.added", {
                "output_index": index, "item_id": item["id"], "summary_index": 0,
                "part": {"type": "summary_text", "text": ""}})
        self._reasoning.append(chunk)
        item = self._items[self._reasoning_index]
        yield self._emit("response.reasoning_summary_text.delta", {
            "output_index": self._reasoning_index, "item_id": item["id"],
            "summary_index": 0, "delta": chunk})

    def _tool_calls(self, deltas: list[dict[str, Any]]) -> Iterator[bytes]:
        if not self._created:
            yield from self._created_event()
        for delta in deltas:
            index = delta.get("index")
            if not isinstance(index, int) or isinstance(index, bool):
                index = max(self._tool_slots, default=-1) + 1
            function = delta.get("function") or {}
            slot = self._tool_slots.get(index)
            if slot is None:
                name = function.get("name") or ""
                custom = name in self._custom_tools
                index_next = len(self._order)
                item_id = _id("ctc" if custom else "fc", index_next)
                call_id = delta.get("id") or _id("call", index_next)
                if custom:
                    item = {"id": item_id, "type": "custom_tool_call",
                            "call_id": call_id, "name": name, "input": "",
                            "status": "in_progress"}
                else:
                    item = {"id": item_id, "type": "function_call",
                            "call_id": call_id, "name": name,
                            "arguments": "", "status": "in_progress"}
                output_index = self._add_item(item)
                slot = {"output_index": output_index, "item": item,
                        "args": [], "custom": custom}
                self._tool_slots[index] = slot
                yield self._emit("response.output_item.added", {
                    "output_index": output_index, "item": item})
            elif isinstance(function.get("name"), str) and function["name"]:
                # 少数上游把函数名放在后续分片；补齐以免 done 事件里是空名
                slot["item"]["name"] = function["name"]
            fragment = function.get("arguments")
            if isinstance(fragment, str) and fragment:
                slot["args"].append(fragment)
                if not slot["custom"]:
                    yield self._emit("response.function_call_arguments.delta", {
                        "output_index": slot["output_index"],
                        "item_id": slot["item"]["id"], "delta": fragment})

    def _created_event(self) -> Iterator[bytes]:
        self._created = True
        yield self._emit("response.created", {
            "response": self._response_snapshot(status="in_progress")})
        # 官方事件流在 created 后补 in_progress（只发一次，供等该事件的客户端）。
        yield self._emit("response.in_progress", {
            "response": self._response_snapshot(status="in_progress")})

    def hosted_search(self, query: str, results: list[dict[str, Any]]) -> Iterator[bytes]:
        """网关自己执行的 `web_search` → `web_search_call` 条目（结果 + 来源）。

        托管工具本该由推理服务端执行；本仓改成网关侧调 `/v1/tools/search`
        同一套能力后，用官方同名字段（`action.query`）加上 `results` 明细把
        命中条目回填给客户端，避免客户端只看到一段无出处的正文。
        调用方（`api/responses.py`）保证在首个 chunk 之前调用一次，
        使该条目落在 `output_index == 0`。
        """
        if not self._created:
            yield from self._created_event()
        item = {"id": _id("ws", len(self._order)), "type": "web_search_call",
                "status": "completed",
                "action": {"type": "search", "query": query},
                "results": list(results)}
        index = self._add_item(item)
        yield self._emit("response.output_item.added", {
            "output_index": index, "item": item})
        yield self._emit("response.output_item.done", {
            "output_index": index, "item": item})

    def _close_text(self) -> Iterator[bytes]:
        if self._text_index is None:
            return
        item = self._items[self._text_index]
        text = "".join(self._text)
        item["content"] = [_text_part(text)]
        item["status"] = "completed"
        yield self._emit("response.output_text.done", {
            "output_index": self._text_index, "item_id": item["id"],
            "content_index": 0, "text": text, "logprobs": []})
        yield self._emit("response.content_part.done", {
            "output_index": self._text_index, "item_id": item["id"],
            "content_index": 0, "part": _text_part(text)})

    def _close_reasoning(self) -> Iterator[bytes]:
        if self._reasoning_index is None:
            return
        item = self._items[self._reasoning_index]
        text = "".join(self._reasoning)
        item["summary"] = [{"type": "summary_text", "text": text}]
        item["status"] = "completed"
        yield self._emit("response.reasoning_summary_text.done", {
            "output_index": self._reasoning_index, "item_id": item["id"],
            "summary_index": 0, "text": text})
        yield self._emit("response.reasoning_summary_part.done", {
            "output_index": self._reasoning_index, "item_id": item["id"],
            "summary_index": 0, "part": {"type": "summary_text", "text": text}})

    def _close_tools(self) -> Iterator[bytes]:
        for slot in self._tool_slots.values():
            item = slot["item"]
            arguments = "".join(slot["args"])
            if slot["custom"]:
                # custom 调用的上游参数仍是 JSON 串；还原出自由文本 input。
                # 参数非法 / 缺 input 时把原始 arguments 当 input（不丢数据，
                # 流里已经发过 custom_tool_call added，无法再改 item 类型）。
                extracted = _custom_input_from_arguments(arguments)
                input_text = extracted if extracted is not None else arguments
                item["input"] = input_text
                item["status"] = "completed"
                yield self._emit("response.custom_tool_call_input.delta", {
                    "output_index": slot["output_index"],
                    "item_id": item["id"], "delta": input_text})
                yield self._emit("response.custom_tool_call_input.done", {
                    "output_index": slot["output_index"],
                    "item_id": item["id"], "input": input_text})
                continue
            item["arguments"] = arguments
            item["status"] = "completed"
            yield self._emit("response.function_call_arguments.done", {
                "output_index": slot["output_index"], "item_id": item["id"],
                "arguments": arguments})

    def _close_items(self) -> Iterator[bytes]:
        phase = "commentary" if self._tool_slots else "final_answer"
        for index in self._order:
            item = self._items[index]
            item["status"] = "completed"
            if item.get("type") == "message":
                item["phase"] = phase
            yield self._emit("response.output_item.done", {
                "output_index": index, "item": item})

    def _close(self, finish_reason: str) -> Iterator[bytes]:
        if self.done_sent:
            return
        if not self._created:
            yield from self._created_event()
        yield from self._close_text()
        yield from self._close_reasoning()
        yield from self._close_tools()
        yield from self._close_items()
        # length / content_filter 不是「正常完成」，如实回 incomplete
        if finish_reason == "length":
            status, reason = "incomplete", "max_output_tokens"
        elif finish_reason == "content_filter":
            status, reason = "incomplete", "content_filter"
        else:
            status, reason = "completed", None
        self.done_sent = True
        if status == "incomplete":
            yield self._emit("response.incomplete", {
                "response": self._response_snapshot(status=status,
                                                    incomplete_reason=reason)})
        else:
            yield self._emit("response.completed", {
                "response": self._response_snapshot(status=status)})

    def _fail(self, message: str, *, code: str = "upstream_error") -> Iterator[bytes]:
        if self.done_sent:
            return
        if not self._created:
            yield from self._created_event()
        self.done_sent = True
        response = self._response_snapshot(status="failed")
        # Codex CLI 按 error.code 分类（context_length_exceeded / rate_limit_exceeded
        # / server_is_overloaded …），必须给字符串码；未知码它按 Retryable 处理
        response["error"] = {"code": code, "message": message}
        yield self._emit("response.failed", {"response": response})


def _custom_input_from_arguments(arguments: str) -> str | None:
    """从桥接后的 function arguments JSON 里取回 custom 的 `input` 字符串。

    非法 JSON / 非对象 / 缺 `input` / `input` 非字符串都返回 None，由调用方
    按不丢数据原则回落（非流式保留 function_call，流式保留原始 arguments）。
    """
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
        return parsed["input"]
    return None


def _output_from_message(
        message: dict[str, Any], *,
        custom_tools: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """chat 的 assistant message → Responses 的 output item 列表。

    `custom_tools` 里的工具名对应入站桥接的 custom 工具：把 `input` 从参数
    JSON 取回并输出 `custom_tool_call`；参数畸形时不丢数据，原样保留
    `function_call`（arguments 仍是完整原文）。
    """
    output: list[dict[str, Any]] = []
    has_tools = any(isinstance(call, dict)
                    for call in (message.get("tool_calls") or []))
    phase = "commentary" if has_tools else "final_answer"
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        output.append({"id": _id("rs", len(output)), "type": "reasoning",
                       "status": "completed",
                       "summary": [{"type": "summary_text", "text": reasoning}]})
    content = message.get("content")
    if isinstance(content, str) and content:
        output.append({"id": _id("msg", len(output)), "type": "message",
                       "phase": phase, "role": "assistant",
                       "status": "completed", "content": [_text_part(content)]})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        name = function.get("name") or ""
        arguments = function.get("arguments") or ""
        call_id = call.get("id") or _id("call", len(output))
        if name in custom_tools:
            custom_input = _custom_input_from_arguments(arguments)
            if custom_input is not None:
                output.append({
                    "id": _id("ctc", len(output)), "type": "custom_tool_call",
                    "call_id": call_id, "name": name,
                    "input": custom_input, "status": "completed",
                })
                continue
        output.append({
            "id": _id("fc", len(output)), "type": "function_call",
            "call_id": call_id, "name": name,
            "arguments": arguments, "status": "completed",
        })
    return output


def completion_to_response(
        completion: dict[str, Any], *, response_id: str | None = None,
        created_at: int | None = None,
        custom_tools: frozenset[str] = frozenset(),
        web_search_requests: int = 0) -> dict[str, Any]:
    """聚合好的 chat.completion → Responses 的 `response` 对象（非流式出口）。

    复用 `executor.complete`（同一套选号/重试/统计），只做出口形状转换。
    """
    choice = (completion.get("choices") or [])[0]
    message = choice.get("message") or {}
    finish_reason = choice.get("finish_reason") or "stop"
    if finish_reason == "length":
        status, reason = "incomplete", "max_output_tokens"
    elif finish_reason == "content_filter":
        status, reason = "incomplete", "content_filter"
    else:
        status, reason = "completed", None

    usage = completion.get("usage") or {}
    prompt = _first_int(usage, "prompt_tokens")
    completion_tokens = _first_int(usage, "completion_tokens")
    total_tokens = _first_int(usage, "total_tokens")
    payload = _empty_response(completion.get("model") or "",
                              response_id or _id("resp"),
                              created_at if created_at is not None else int(time.time()),
                              status=status)
    payload["output"] = _output_from_message(message, custom_tools=custom_tools)
    input_details: dict[str, int] = {}
    cached = _nested_int(usage, "prompt_tokens_details", "cached_tokens")
    if cached is None:
        cached = _first_int(usage, "cache_read_input_tokens", "cached_tokens",
                            "prompt_cache_hit_tokens")
    if cached is not None:
        input_details["cached_tokens"] = cached
    created = _nested_int(usage, "prompt_tokens_details", "cache_creation_tokens")
    if created is None:
        created = _first_int(usage, "cache_creation_input_tokens",
                             "cache_creation_tokens")
    if created:
        input_details["cache_creation_tokens"] = created
    output_details: dict[str, int] = {}
    reasoning = _nested_int(usage, "completion_tokens_details",
                            "reasoning_tokens")
    if reasoning is not None:
        output_details["reasoning_tokens"] = reasoning
    payload["usage"] = {
        "input_tokens": prompt if prompt is not None else 0,
        "input_tokens_details": input_details,
        "output_tokens": completion_tokens if completion_tokens is not None else 0,
        "output_tokens_details": output_details,
        "total_tokens": total_tokens if total_tokens is not None
        else (prompt or 0) + (completion_tokens or 0),
        **_tool_usage_payload(web_search_requests),
    }
    if reason is not None:
        payload["incomplete_details"] = {"reason": reason}
    return payload


def _non_bool_int(value: Any) -> int | None:
    """非 bool 的 int 判据；bool 当缺失（不计成 0/1）。"""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _nested_int(source: dict[str, Any], key: str, inner: str) -> int | None:
    """取嵌套计数；缺失 / null / 非非 bool int 一律 None（不伪装成 0）。"""
    value = source.get(key)
    if isinstance(value, dict):
        return _non_bool_int(value.get(inner))
    return None


def _first_int(source: dict[str, Any], *keys: str) -> int | None:
    """按顺序取顶层别名计数；仅接受非 bool 的 int，缺失/null 继续看下一个。"""
    for key in keys:
        result = _non_bool_int(source.get(key))
        if result is not None:
            return result
    return None
