"""Qwen Code 渠道（PROPOSAL §8.3 首批两条之一）。

与其余渠道的差异（决定了本包这样切）：

1. **标准 OpenAI 协议 + 设备码 OAuth**：`/v1/chat/completions` 是标准
   SSE（`delta` / `[DONE]`），帧解析复用 `provider/openai_chunk`；登录轨是
   设备码轮询（`oauth.QwenCodeOAuth`，挂到 `app.state.upstream_auth`）。
2. **一次性 refresh_token**：刷新会轮转，必须整份写回凭证，否则下一次刷新
   拿废票（`client.refresh` 抛 `UpstreamReloginRequired`，由刷新任务标成需重登）。
3. **聊天与 OAuth 分属两个站点**：聊天 `api.qwen.ai/compatible-mode/v1`，
   登录 / 刷新 / 账号信息 `auth.qwen.ai`。`resource_url` 存在时聊天打到它上面。
4. **没有额度接口**：一律判「未知」，不判「耗尽」——照样能聊天。

手工导入也支持：贴 `{"access_token": "…"}`（没有 refresh token 时不可自愈）。
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ...tasks.pacer import paced
from ..base import ErrKind, Event, Model, Quota, UpstreamProtocolViolation
from ..login_identity import login_identity_for
from . import events as qwen_events
from .client import QwenClient
from .credential import QwenCredential


@dataclass(slots=True)
class QwenCodeProvider:
    """Provider 协议实现（细接口）。只依赖注入的 client，不 import config。"""

    client: QwenClient = field(default_factory=QwenClient)
    pacer: Any | None = None

    id: str = "qwen_code"

    #: 出口是原生 OpenAI `chat/completions`：引擎据此在流式请求出站前补
    #: `stream_options.include_usage=true`（见 `base.carries_openai_stream_options`）。
    openai_stream_body: ClassVar[bool] = True

    # ------------------------------------------------------ 凭证生命周期

    def import_credential(self, raw: dict) -> dict:
        """手工导入：`{"access_token": "…"}`（可选 refresh_token / resource_url）。"""
        return QwenCredential.from_import(raw).to_dict()

    def credential_from(self, credential_data: dict) -> QwenCredential:
        """供 RefreshTask 判断是否进入预刷新窗口。"""
        return QwenCredential.from_dict(credential_data)

    async def refresh(self, credential_data: dict) -> dict:
        """OAuth 预刷新；没有 refresh token 时原样返回（只能重登）。"""
        credential = QwenCredential.from_dict(credential_data)
        if not credential.refresh_token:
            return credential_data
        refreshed = await self.client.refresh(credential)
        # 保留导入时可能带上的自定义字段（导出/再导入可逆）
        data = dict(credential_data)
        data.update(refreshed.to_dict())
        return data

    def login_identity(self, credential_data: dict) -> str:
        """重新登录合并键：账号（邮箱），缺省用 token 哈希。"""
        return login_identity_for(self.id, credential_data)

    # ---------------------------------------------------------------- 执行

    def classify(self, status: int, body: bytes) -> ErrKind:
        return qwen_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        credential = QwenCredential.from_dict(credential_data)
        if not credential.access_token:
            return Quota(probe_failed=True, probed_at=int(time.time()))
        return await self.client.probe_quota(credential)

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = QwenCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("qwen_code credential missing access_token")
        return await self.client.fetch_models(
            credential.access_token, self.client.base_of(credential))

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = QwenCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("qwen_code credential missing access_token")
        async with paced(self.pacer, credential.identity()):
            async for event in self.client.stream_chat(credential, payload, model):
                yield event

    async def aclose(self) -> None:
        await self.client.aclose()


__all__ = ["QwenCodeProvider"]
