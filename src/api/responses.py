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
from ..provider.codebuddy.tools import ToolRejected
from .deps import ApiKeyPrincipal, Services, api_key_user, read_json_body
from .endpoints import dispatch_compat
from .tools import search_web

logger = logging.getLogger(__name__)

# 与 `/v1/tools/search` 的默认值一致（Codex 的 `web_search` 不带条数配置）
_WEB_SEARCH_RESULTS = 5

# 检索结果回填到 `web_search_call.results`：只留对客户端有用的三个字段
_RESULT_FIELDS = ("title", "url", "snippet")

# `POST /v1/responses/compact`：Codex CLI 长会话会请求服务端压缩。本服务不做
# 服务端压缩（真做要评估摘要成本与语义，另开 issue），但也不能裸 404——那会让
# 客户端弹无关兜底文案。这里注册路由只为给一条可读 400，指明替代路径。
_COMPACT_UNSUPPORTED = (
    "server-side response compaction is not supported: "
    "/v1/responses/compact is unavailable on this gateway. "
    "Compact the conversation on the client side, or keep sending the full "
    "history to /v1/responses.")


def _sources(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """上游命中 → 出口条目（`title` / `url` / `snippet`，缺字段即空串）。"""
    return [{key: str(item.get(key) or "") for key in _RESULT_FIELDS}
            for item in results if isinstance(item, dict)]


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
        # 托管 `web_search` 的代执行时机：必须**晚于**配额准入与模型白名单
        # （`dispatch_compat` 的 `before_execute` 钩子）。检索会消耗凭证池额度，
        # 放在准入之前等于给 0 配额 Key 开了一条免费检索通道。检索词在 `parse`
        # 里取（那里拿到的是 `dispatch_compat` 要解析的那份 dict），命中内容由
        # `_inject_instructions` 写回同一份 dict，再交给 `parse_responses_request`。
        search: list[tuple[str, list[dict[str, Any]]]] = []

        def parse(body: Any) -> Any:
            query = web_search_query(body)
            if query is not None:
                search.append((query, []))
            return parse_responses_request(body)

        async def before_execute(chat_request: ChatRequest) -> None:
            if not search:
                return
            query = search[0][0]
            try:
                result = await search_web(services, query,
                                          max_results=_WEB_SEARCH_RESULTS)
            except ToolRejected as error:
                logger.warning("responses: 内置检索被上游拒绝 status=%s: %s",
                               error.status, error.message)
                raise InvalidRequest(
                    f"web_search failed: built-in search upstream returned "
                    f"{error.status}") from error
            sources = _sources(result.get("results") or [])
            search[0] = (query, sources)
            _inject_instructions(chat_request, query, sources)

        def convert(completion: dict[str, Any]) -> dict[str, Any]:
            payload = completion_to_response(completion, created_at=int(time.time()))
            if search:
                query, sources = search[0]
                payload["output"].insert(0, {
                    "id": f"ws_{uuid.uuid4().hex}", "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": query},
                    "results": sources})
            return payload

        def translator_for(model: str) -> Any:
            return _SearchSink(ResponsesStreamTranslator(model), search[0]
                               if search else None)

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
