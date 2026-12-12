"""OpenAI 兼容出口：`POST /v1/embeddings`（非流式，RAG / 知识库客户端的第一步）。

与 chat 四协议共用**全部**治理面：API Key 鉴权、Key / 用户双层配额与限流、
公共凭证池、健康度调度、`模型@渠道` 强制指定、Key 的渠道绑定与模型白名单、
统计与成本估算。本出口只做三件自己的事：

1. 形状校验（`compat.openai.embeddings`）：`input` 单字符串 / 字符串数组，
   拒绝 `stream=true`；`encoding_format` 收 `float` / `base64`；
2. 白名单与配额准入（与 chat 同判据）；
3. 把上游响应回给客户端（OpenAI Embeddings 形状）；`encoding_format=base64`
   时由网关侧把 float 向量编码成 base64（上游恒按 float 请求）。

不做流式、不落库输入文本与向量、不参与对话粘性与响应缓存。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..compat.openai.embeddings import encode_embeddings_base64, parse_embedding_request
from ..key_quota import QuotaExceeded
from .deps import ApiKeyPrincipal, Services, api_key_user, read_json_body
from .endpoints import (
    _admit_quota,
    apply_key_aliases,
    ensure_model_allowed,
    quota_exceeded_response,
)


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    executor = services.executor
    settings = services.settings

    @router.post("/v1/embeddings")
    async def embeddings(request: Request,
                         principal: ApiKeyPrincipal = Depends(api_key_user)):
        body = await read_json_body(request)
        embedding_request = parse_embedding_request(body)
        # 投影成 ChatRequest 只为复用白名单与配额判据（TPM 按输入文本估算）
        chat_request = apply_key_aliases(embedding_request.as_chat_request(),
                                         principal)
        ensure_model_allowed(chat_request, principal, settings)
        # 配额准入在调用上游之前：超限返回 429 且不消耗任何上游额度
        try:
            lease = _admit_quota(request, principal, chat_request)
        except QuotaExceeded as error:
            return quota_exceeded_response(error)
        try:
            result = await executor.create_embeddings(
                chat_request, provider_binding=principal.provider_binding,
                username=principal.username)
        finally:
            lease.release()
        if embedding_request.encoding_format == "base64":
            # 上游恒按 float 取回，这里只改响应编码（不动入参、不动上游请求体）
            result = encode_embeddings_base64(result)
        return JSONResponse(result)

    return router
