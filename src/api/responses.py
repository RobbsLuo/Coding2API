"""OpenAI Responses 兼容出口：POST /v1/responses（Codex CLI）。

与 `/v1/chat/completions` 共用同一 `executor`（选号 / 冷却 / 轮换 / 统计 /
会话粘性全部不动），只换入站映射与出口翻译：

- 入站：`compat/responses/request.py` 把 Responses 请求体映射成内部 chat
  载荷（`ChatRequest.raw`），本服务只实现 chat 子集，不支持项显式 400。
- 出口：流式注入 `ResponsesStreamTranslator`（把中立 Event 直接翻成
  Responses SSE 帧）；非流式复用 `executor.complete` 后转换形状。

Responses 协议没有 `[DONE]` 哨兵，终止事件（`response.completed` /
`response.incomplete` / `response.failed`）本身就是流结束。

**托管检索工具 `web_search` 由网关自己执行**：客户端（Codex CLI 默认配置）
下发的 `web_search` 是推理服务端的托管工具，上游 chat 没有对应语义。这里把
它接到 `/v1/tools/search` 同一条能力（`api/tools.search_web`，同一套选号 /
换号）：解析前用最后一条 user 文本检索，命中内容注入 `instructions` 供模型
引用，并在响应里回填一条 `web_search_call`（含 `query` 与 `results` 条目），
客户端因此既拿得到答案也拿得到来源。
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..compat.openai.request import InvalidRequest
from ..compat.responses.request import parse_responses_request, web_search_query
from ..compat.responses.response import (
    ResponsesStreamTranslator,
    completion_to_response,
)
from ..provider.codebuddy.tools import ToolRejected
from .deps import ApiKeyPrincipal, Services, api_key_user, read_json_body
from .endpoints import dispatch_compat
from .tools import search_web

logger = logging.getLogger(__name__)

# 与 `/v1/tools/search` 的默认值一致（Codex 的 `web_search` 不带条数配置）
_WEB_SEARCH_RESULTS = 5

# 检索结果回填到 `web_search_call.results`：只留对客户端有用的三个字段
_RESULT_FIELDS = ("title", "url", "snippet")


def _sources(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """上游命中 → 出口条目（`title` / `url` / `snippet`，缺字段即空串）。"""
    return [{key: str(item.get(key) or "") for key in _RESULT_FIELDS}
            for item in results if isinstance(item, dict)]


def _context_block(query: str, sources: list[dict[str, Any]]) -> str:
    """检索命中 → 注入 `instructions` 的上下文块（带来源 URL）。"""
    lines = [f"## 网关内置 web_search 结果（query: {query}）",
             "以下内容由本网关代执行检索得到，回答时优先引用并给出 URL："]
    for index, item in enumerate(sources, start=1):
        lines.append(f"{index}. {item['title']} — {item['url']}")
        if item["snippet"]:
            lines.append(f"   {item['snippet']}")
    return "\n".join(lines)


async def _prefetch(services: Services, body: Any) -> tuple[str, list[dict[str, Any]]] | None:
    """带 `web_search` 时先跑一次检索，返回 `(query, sources)`。

    无托管工具 → None。上游拒绝时抛可读的 `InvalidRequest`：静默丢弃会让
    客户端拿到一段无出处的答案却无从判断。
    """
    query = web_search_query(body)
    if query is None:
        return None
    try:
        result = await search_web(services, query, max_results=_WEB_SEARCH_RESULTS)
    except ToolRejected as error:
        logger.warning("responses: 内置检索被上游拒绝 status=%s: %s",
                       error.status, error.message)
        raise InvalidRequest(
            f"web_search failed: built-in search upstream returned "
            f"{error.status}") from error
    return query, _sources(result.get("results") or [])


class _SearchSink:
    """流式出口的检索回填包装：首个 chunk 之前补一条 `web_search_call`。

    只包 `translate` / `finish`（唯二会产生帧的方法），其余属性（`usage` /
    `done_sent` / `error_frame` / `keepalive`）原样转给真正的翻译器，这样
    executor 的记账与终止判断仍作用在翻译器本体上。
    """

    def __init__(self, delegate: Any,
                 search: tuple[str, list[dict[str, Any]]] | None) -> None:
        object.__setattr__(self, "_delegate", delegate)
        object.__setattr__(self, "_search", search)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("_delegate", "_search"):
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


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    executor = services.executor
    settings = services.settings

    @router.post("/v1/responses")
    async def responses(request: Request,
                        principal: ApiKeyPrincipal = Depends(api_key_user)):
        # 先读一次体：Starlette 缓存 `request.body()`，`dispatch_compat` 再读
        # 是同一份字节（但会重新解析成新 dict），所以检索命中的注入必须放在
        # `parse` 包装里——那里拿到的就是 `dispatch_compat` 要解析的那个 dict。
        search = await _prefetch(services, await read_json_body(request))

        def parse(body: Any) -> Any:
            if search is not None:
                block = _context_block(search[0], search[1])
                existing = body.get("instructions")
                body["instructions"] = (
                    f"{block}\n\n{existing}"
                    if isinstance(existing, str) and existing else block)
            return parse_responses_request(body)

        def convert(completion: dict[str, Any]) -> dict[str, Any]:
            payload = completion_to_response(completion, created_at=int(time.time()))
            if search is not None:
                payload["output"].insert(0, {
                    "id": f"ws_{uuid.uuid4().hex}", "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": search[0]},
                    "results": search[1]})
            return payload

        def translator_for(model: str) -> Any:
            return _SearchSink(ResponsesStreamTranslator(model), search)

        return await dispatch_compat(
            executor, settings, request, principal,
            parse=parse,
            translator_for=translator_for,
            convert=convert)

    return router
