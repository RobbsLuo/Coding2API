"""Kiro 渠道（AWS CodeWhisperer 血统，PROPOSAL §8.2 P1 → 已接）。

与其它渠道的差异（决定本包这样切）：

1. **私有事件流**：`runtime.*.kiro.dev/generateAssistantResponse` 回的是 AWS
   EventStream 二进制帧流（`:event-type` 头 + JSON 载荷），帧解析见
   `events.py`（契约以 `tests/provider/kiro/fixtures/` 样本为准）；
2. **设备码 + PKCE**：登录走 `oauth.KiroOAuth`（挂到 `app.state.upstream_auth`
   的 `poll` 轨），刷新走 `client.refresh`；
3. **无公开模型目录 / 额度接口**：`list_models` 用内置静态表，`probe_quota`
   一律「未知」而非「耗尽」；
4. **仅接入部署方自有账号**：AWS 条款禁止共享 / 转售，不做账号池对外分发。

手工导入也支持：贴 `{"access_token": "…", "refresh_token": "…"}`。
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ...tasks.pacer import paced
from ..base import ErrKind, Event, Model, Quota, UpstreamProtocolViolation
from ..login_identity import login_identity_for
from . import events as kiro_events
from .client import KiroClient
from .credential import KiroCredential

#: Kiro 内置静态模型表（私有协议无公开目录）：(raw id, 展示名)。
DEFAULT_MODELS: tuple[tuple[str, str], ...] = (
    ("claude-sonnet-4.5", "Claude Sonnet 4.5"),
    ("claude-haiku-4.5", "Claude Haiku 4.5"),
)


@dataclass(slots=True)
class KiroProvider:
    """Provider 协议实现（细接口）。只依赖注入的 client，不 import config。"""

    client: KiroClient = field(default_factory=KiroClient)
    pacer: Any | None = None

    id: str = "kiro"

    #: 私有 JSON 事件流，没有向量端点。
    supports_embeddings: ClassVar[bool] = False

    # ------------------------------------------------------ 凭证生命周期

    def import_credential(self, raw: dict) -> dict:
        """手工导入：`{"access_token": "…"}`（可选 refresh_token / region / profile_arn）。"""
        return KiroCredential.from_import(raw).sanitized().to_dict()

    def credential_from(self, credential_data: dict) -> KiroCredential:
        """供 RefreshTask 判断是否进入预刷新窗口。"""
        return KiroCredential.from_dict(credential_data)

    async def refresh(self, credential_data: dict) -> dict:
        """OAuth 预刷新；没有 refresh token 时原样返回（只能重登）。"""
        credential = KiroCredential.from_dict(credential_data)
        if not credential.refresh_token:
            return credential_data
        refreshed = await self.client.refresh(credential)
        data = dict(credential_data)
        data.update(refreshed.to_dict())
        return data

    def login_identity(self, credential_data: dict) -> str:
        """重新登录合并键：账号（邮箱），缺省用 token 哈希。"""
        return login_identity_for(self.id, credential_data)

    # ---------------------------------------------------------------- 执行

    def classify(self, status: int, body: bytes) -> ErrKind:
        return kiro_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        """Kiro 无公开额度接口：一律「未知」而非「耗尽」，照样能聊天。"""
        return Quota(probe_failed=True, probed_at=int(time.time()))

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = KiroCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "kiro credential missing access_token")
        return [Model(id=raw_id, name=name) for raw_id, name in DEFAULT_MODELS]

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = KiroCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "kiro credential missing access_token")
        async with paced(self.pacer, credential.identity()):
            async for event in self.client.stream_chat(credential, payload, model):
                yield event

    async def aclose(self) -> None:
        await self.client.aclose()


__all__ = ["DEFAULT_MODELS", "KiroProvider"]
