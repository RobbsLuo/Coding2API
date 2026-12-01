"""OpenAI 兼容出口：`POST /v1/completions`（legacy 文本补全）。

text-davinci 时代的老 SDK 与企业内脚本仍会打这个端点（one-api / new-api /
LiteLLM 都保留）。这里只做薄适配：`prompt` → 单条 user 消息交给现有 chat
管线（选号 / 冷却 / 粘性 / 限流 / 统计 / 审计完全复用），再把结果翻回
`text_completion` 形状。不实现 legacy 独有能力（见 `compat/legacy/request.py`）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ..compat.legacy.request import parse_completion_request
from ..compat.legacy.response import (
    LegacyStreamTranslator,
    completion_to_text_completion,
)
from .deps import ApiKeyPrincipal, Services, api_key_user
from .endpoints import dispatch_compat


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    executor = services.executor
    settings = services.settings

    @router.post("/v1/completions")
    async def completions(request: Request,
                          principal: ApiKeyPrincipal = Depends(api_key_user)):
        return await dispatch_compat(
            executor, settings, request, principal,
            parse=parse_completion_request,
            translator_for=LegacyStreamTranslator,
            convert=completion_to_text_completion)

    return router