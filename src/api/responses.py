"""OpenAI Responses 兼容出口：POST /v1/responses（Codex CLI）。

与 `/v1/chat/completions` 共用同一 `executor`（选号 / 冷却 / 轮换 / 统计 /
会话粘性全部不动），只换入站映射与出口翻译：

- 入站：`compat/responses/request.py` 把 Responses 请求体映射成内部 chat
  载荷（`ChatRequest.raw`），本服务只实现 chat 子集，不支持项显式 400。
- 出口：流式注入 `ResponsesStreamTranslator`（把中立 Event 直接翻成
  Responses SSE 帧）；非流式复用 `executor.complete` 后转换形状。

Responses 协议没有 `[DONE]` 哨兵，终止事件（`response.completed` /
`response.incomplete` / `response.failed`）本身就是流结束。

**`previous_response_id` 由服务端拼回历史**（`_SessionTurn`）：Codex/ChatGPT
系客户端默认每轮只发增量 + 上一轮响应 id。本服务按「响应 id + api key + 模型」
把上一轮的最小前缀（chat messages + 正文，存 `response_sessions` 表）拼到本轮
`input` 前面，客户端不必重发全文，长会话的 token 成本不再随轮次线性涨。未命中
（不属于本 Key / 本模型、过期、被条数上限挤掉、上一轮含工具调用）→ 400 并明确
提示「全量重发」，而不是让客户端盲目重试。`RESPONSES_SESSION_CACHE=false` 可
关闭该特性（恢复一律 400），便于排查上游差异。

**托管检索工具 `web_search` 由网关自己执行**：客户端（Codex CLI 默认配置）
下发的 `web_search` 是推理服务端的托管工具，上游 chat 没有对应语义。这里把
它接到 `/v1/tools/search` 同一条能力（`api/tools.search_web`，同一套选号 /
换号）：模型白名单与配额准入之后、调用上游之前，用最后一条 user 文本检索，
命中内容插到首条 `system` 消息（合并客户端自带的 `instructions`）供模型
引用，并在响应里回填一条 `web_search_call`（含 `query` 与 `results` 条目），
客户端因此既拿得到答案也拿得到来源。检索**排在配额准入之后**：它消耗凭证池
的检索额度，放在准入之前等于给 0 配额 Key 开一条免费通道。
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..compat.openai.request import ChatRequest, InvalidRequest
from ..compat.responses.request import parse_responses_request, web_search_query
from ..compat.responses.response import (
    ResponsesStreamTranslator,
    completion_to_response,
)
from ..engine.executor import NoHealthyCredential
from ..provider.codebuddy.tools import ToolRejected
from ..search_result import normalize_result_date
from .deps import ApiKeyPrincipal, Services, api_key_user, read_json_body
from .endpoints import dispatch_compat
from .tools import search_web

logger = logging.getLogger(__name__)

# 与 `/v1/tools/search` 的默认值一致（Codex 的 `web_search` 不带条数配置）
_WEB_SEARCH_RESULTS = 5

# 检索结果回填到 `web_search_call.results`：只留对客户端有用的字段
# （`date` 必带：DSH 校验要求 string | null）
_RESULT_FIELDS = ("title", "url", "snippet")

# `POST /v1/responses/compact`：Codex CLI 长会话会请求服务端压缩。本服务不做
# 服务端压缩（真做要评估摘要成本与语义，另开 issue），但也不能裸 404——那会让
# 客户端弹无关兜底文案。这里注册路由只为给一条可读 400，指明替代路径。
_COMPACT_UNSUPPORTED = (
    "server-side response compaction is not supported: "
    "/v1/responses/compact is unavailable on this gateway. "
    "Compact the conversation on the client side, or keep sending the full "
    "history to /v1/responses.")

# 会话拼接未命中：明确写「为什么没了」与「怎么办」，不让客户端盲目重试
_SESSION_MISS = ("previous_response_id is not usable for this request (expired, "
                 "evicted, issued for another api key/model, or the previous turn "
                 "had tool calls): send the full input each turn")
_SESSION_DISABLED = ("previous_response_id is not supported: server-side session "
                     "stitching is disabled (RESPONSES_SESSION_CACHE=false), "
                     "send the full input each turn")


def _sources(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """上游命中 → 出口条目（`title` / `url` / `snippet` 缺字段即空串；`date` 为 string | null）。"""
    sources = []
    for item in results:
        if not isinstance(item, dict):
            continue
        source = {key: str(item.get(key) or "") for key in _RESULT_FIELDS}
        source["date"] = normalize_result_date(item)
        sources.append(source)
    return sources


def _inject_instructions(chat_request: ChatRequest, query: str,
                         sources: list[dict[str, Any]]) -> None:
    """检索命中 → 拼成 `system` 消息插在开头（与 `instructions` 同一位置）。"""
    lines = [f"## 网关内置 web_search 结果（query: {query}）",
             "以下内容由本网关代执行检索得到，回答时优先引用并给出 URL："]
    for index, item in enumerate(sources, start=1):
        lines.append(f"{index}. {item['title']} — {item['url']}")
        if item["snippet"]:
            lines.append(f"   {item['snippet']}")
    block = "\n".join(lines)
    messages = chat_request.messages
    if messages and messages[0].get("role") == "system":
        # 与客户端自带的 `instructions` 合并，不造两条 system（部分上游只取第一条）
        messages[0] = {**messages[0],
                       "content": f"{block}\n\n{messages[0]['content']}"}
    else:
        messages.insert(0, {"role": "system", "content": block})


def _split_system(messages: list[dict[str, Any]]
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """拆出开头的 `system` 消息（instructions 每轮重发，不进会话前缀）。"""
    head = 0
    while head < len(messages) and messages[head].get("role") == "system":
        head += 1
    return messages[:head], messages[head:]


def _assistant_text(output: list[dict[str, Any]]) -> str:
    """Responses 的 `output` → 正文（只取 message 项里的 `output_text`）。"""
    parts: list[str] = []
    for item in output:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if part.get("type") == "output_text":
                parts.append(str(part.get("text") or ""))
    return "".join(parts)


class _SessionTurn:
    """一次 `/v1/responses` 请求的会话前缀状态：命中拼接 + 成功后落库。

    隔离键是「api key + 请求里的 model 字符串」：同一 Key 换模型不复用上下文
    （不同模型的上下文不可互换），跨 Key 更不可能。每请求一个实例，状态不跨
    请求共享，故无并发问题。
    """

    def __init__(self, repo: Any, settings: Any,
                 principal: ApiKeyPrincipal) -> None:
        self._repo = repo
        self._enabled = bool(settings.responses_session_cache)
        self._ttl = int(settings.responses_session_ttl_seconds)
        self._capacity = int(settings.responses_session_max_per_key)
        self._key_id = principal.key_id
        self._request: ChatRequest | None = None

    def attach(self, chat_request: ChatRequest, previous_id: Any) -> None:
        """把上一轮前缀拼回 `messages`；特性关闭 / 未命中 → 可读 400。"""
        self._request = chat_request
        if previous_id is None:
            return
        if not self._enabled:
            raise InvalidRequest(_SESSION_DISABLED)
        entry = self._repo.get(previous_id, api_key_id=self._key_id,
                               model=chat_request.model, ttl_seconds=self._ttl)
        if entry is None:
            raise InvalidRequest(_SESSION_MISS)
        head, delta = _split_system(chat_request.messages)
        assistant = {"role": "assistant", "content": entry["output"]}
        merged = head + entry["messages"] + [assistant] + delta
        chat_request.messages = merged
        # 上游实际发的是 `raw`（executor 用它拼载荷）：不同步就成了「拼了历史
        # 但没发出去」，客户端以为省了 token、模型却没看到上一轮。
        chat_request.raw["messages"] = merged

    def record_payload(self, payload: dict[str, Any]) -> None:
        """非流式：从 Responses 对象取 id / 正文落库（含工具调用则不落）。"""
        output = payload.get("output") or []
        for item in output:
            if item.get("type") in ("function_call", "custom_tool_call"):
                return
        self._record(payload.get("id"), _assistant_text(output))

    def record_stream(self, translator: Any) -> None:
        """流式：终止帧已发出（`done_sent`）且只有正文时才落库。"""
        if not translator.done_sent or translator.has_tool_calls:
            return
        self._record(translator.response_id, translator.output_text)

    def _record(self, response_id: Any, output: str) -> None:
        request = self._request
        if not self._enabled or request is None or not response_id or not output:
            return
        _head, prefix = _split_system(request.messages)
        self._repo.put(response_id, api_key_id=self._key_id, model=request.model,
                       messages=prefix, output=output, ttl_seconds=self._ttl,
                       max_per_key=self._capacity)


def _record_tool(services: Services, principal: ApiKeyPrincipal, model: str,
                 meta: dict[str, Any], *, ok: bool, results: int,
                 error_type: str | None, started: float) -> None:
    """记一条脱敏的 web_search 计量事件（不存查询/结果正文，不落 token/成本）。

    统计是旁路：写失败只告警，绝不影响检索本身与聊天响应。
    """
    stats = services.stats
    if stats is None:
        return
    try:
        stats.record(
            username=principal.username,
            provider=str(meta.get("provider") or "unknown"),
            credential_id=meta.get("credential_id"),
            model=model, ok=ok, error_type=error_type,
            latency_ms=int((time.monotonic() - started) * 1000),
            tool_type="web_search", tool_calls=1, tool_results=results)
    except Exception as error:  # noqa: BLE001 - 统计失败不影响检索/响应
        logger.warning("responses: web_search 计量写入失败: %s", error)


class _SearchSink:
    """流式出口的检索回填 + 会话落库包装：首个 chunk 之前补一条 `web_search_call`。

    只包 `translate` / `finish`（唯二会产生帧的方法），其余属性（`usage` /
    `done_sent` / `error_frame` / `keepalive` / 会话落库要读的 `response_id` /
    `output_text` / `has_tool_calls`）原样转给真正的翻译器，这样 executor 的
    记账与终止判断仍作用在翻译器本体上。会话落库放在 `finish()` 之后：只有
    真的发完终止帧（`done_sent`）才算这一轮成功。
    """

    def __init__(self, delegate: Any,
                 search: tuple[str, list[dict[str, Any]]] | None,
                 turn: _SessionTurn) -> None:
        object.__setattr__(self, "_delegate", delegate)
        object.__setattr__(self, "_search", search)
        object.__setattr__(self, "_turn", turn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_delegate", "_search", "_turn"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._delegate, name, value)

    def _prelude(self) -> Iterator[bytes]:
        search, self._search = self._search, None
        if search is not None:
            yield from self._delegate.hosted_search(*search)

    def translate(self, event: Any) -> Iterator[bytes]:
        yield from self._prelude()
        yield from self._delegate.translate(event)

    def finish(self) -> Iterator[bytes]:
        yield from self._prelude()
        yield from self._delegate.finish()
        self._turn.record_stream(self._delegate)


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    executor = services.executor
    settings = services.settings

    @router.post("/v1/responses")
    async def responses(request: Request,
                        principal: ApiKeyPrincipal = Depends(api_key_user)):
        # 托管 `web_search` 的代执行时机：必须**晚于**配额准入与模型白名单
        # （`dispatch_compat` 的 `before_execute` 钩子）。检索会消耗凭证池额度，
        # 放在准入之前等于给 0 配额 Key 开了一条免费检索通道。检索词在 `parse`
        # 里取（那里拿到的是 `dispatch_compat` 要解析的那份 dict），命中内容由
        # `_inject_instructions` 写回同一份 dict，再交给 `parse_responses_request`。
        search: list[tuple[str, list[dict[str, Any]]]] = []
        # 解析期记下被桥接的 custom 工具名（放在闭包里而不是 raw：raw 会被
        # 原样发上游；也避免 apply_key_aliases 重建 ChatRequest 时丢失）。
        custom_tools: list[frozenset[str]] = []
        turn = _SessionTurn(services.response_sessions, settings, principal)

        def parse(body: Any) -> Any:
            query = web_search_query(body)
            if query is not None:
                search.append((query, []))
            chat_request = parse_responses_request(body)
            custom_tools.append(chat_request.custom_tools)
            # 历史前缀在解析之后拼：本轮增量已是归一化后的 chat messages，
            # 拼起来与「客户端全量重发」走同一条下游链路。
            turn.attach(chat_request,
                        body.get("previous_response_id") if isinstance(body, dict)
                        else None)
            return chat_request

        async def before_execute(chat_request: ChatRequest) -> None:
            if not search:
                return
            query = search[0][0]
            meta: dict[str, Any] = {}
            started = time.monotonic()
            try:
                result = await search_web(services, query,
                                          max_results=_WEB_SEARCH_RESULTS,
                                          meta=meta)
            except ToolRejected as error:
                logger.warning("responses: 内置检索被上游拒绝 status=%s: %s",
                               error.status, error.message)
                _record_tool(services, principal, chat_request.model, meta,
                             ok=False, results=0, error_type="upstream_error",
                             started=started)
                raise InvalidRequest(
                    f"web_search failed: built-in search upstream returned "
                    f"{error.status}") from error
            except NoHealthyCredential as error:
                _record_tool(services, principal, chat_request.model, meta,
                             ok=False, results=0,
                             error_type="no_healthy_credential",
                             started=started)
                raise error
            sources = _sources(result.get("results") or [])
            _record_tool(services, principal, chat_request.model, meta,
                         ok=True, results=len(sources), error_type=None,
                         started=started)
            search[0] = (query, sources)
            _inject_instructions(chat_request, query, sources)

        def convert(completion: dict[str, Any]) -> dict[str, Any]:
            payload = completion_to_response(
                completion, created_at=int(time.time()),
                custom_tools=custom_tools[0],
                web_search_requests=1 if search else 0)
            if search:
                query, sources = search[0]
                payload["output"].insert(0, {
                    "id": f"ws_{uuid.uuid4().hex}", "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": query},
                    "results": sources})
            # 落库放在检索回填之后，但正文只取 message 项：`web_search_call`
            # 不是对话内容，不进前缀（`_assistant_text` 只认 message）。
            turn.record_payload(payload)
            return payload

        def translator_for(model: str) -> Any:
            translator = ResponsesStreamTranslator(
                model, custom_tools=custom_tools[0],
                web_search_requests=1 if search else 0)
            return _SearchSink(translator, search[0] if search else None, turn)

        return await dispatch_compat(
            executor, settings, request, principal,
            parse=parse,
            translator_for=translator_for,
            convert=convert,
            before_execute=before_execute)

    @router.post("/v1/responses/compact")
    async def responses_compact(
            request: Request,
            _principal: ApiKeyPrincipal = Depends(api_key_user)):
        """服务端压缩不可用 → 可读 400（鉴权与 `/v1/responses` 同一依赖）。

        **早退**：解析完请求体就抛 `InvalidRequest`，不进 `dispatch_compat`，
        因此不选号、不占凭证、不写 usage / 成本、不碰冷却与在途计数。请求体
        非法 JSON 与「不解析 compaction 负载」都归同一个 400 形状（`read_json_body`
        + 全局 `InvalidRequest` 处理器），不是 500。
        """
        await read_json_body(request)
        raise InvalidRequest(_COMPACT_UNSUPPORTED)

    return router
