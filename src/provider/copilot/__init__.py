"""GitHub Copilot 渠道（PROPOSAL §8.3 首批两条之一）。

与其余渠道的差异（决定了本包这样切）：

1. **两层凭证**：用户持长期 GitHub token，上游只认约 30 分钟的短期 Copilot
   token（见 `credential.py`）。短期票由 `client.ensure_token` 现换现用，
   401 时再强制换一次；落库的只有 GitHub token，故凭证能自愈。
2. **标准 OpenAI 协议**：`/chat/completions` 是标准 SSE（含 `[DONE]`），
   帧解析直接复用 `provider/openai_chunk`，本包只补状态码分类。
3. **额度只在账号面**：聊天端点不报额度，`probe_quota` 读
   `copilot_internal/user` 的 `quota_snapshots`；读不到判「未知」而非「耗尽」。

登录轨是 GitHub OAuth 设备码（`oauth.CopilotOAuth`，挂到
`app.state.upstream_auth["copilot"]`）；手工导入也支持，贴 `github_token` 即可。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ...tasks.pacer import paced
from ..base import ErrKind, Event, Model, Quota, UpstreamProtocolViolation
from ..login_identity import login_identity_for
from . import events as copilot_events
from .client import CopilotClient
from .credential import CopilotCredential


@dataclass(slots=True)
class CopilotProvider:
    """Provider 协议实现（细接口）。只依赖注入的 client，不 import config。"""

    client: CopilotClient = field(default_factory=CopilotClient)
    pacer: Any | None = None

    id: str = "copilot"

    #: 出口是标准 OpenAI `/chat/completions`：引擎据此在流式请求出站前补
    #: `stream_options.include_usage=true`（见 `base.carries_openai_stream_options`）。
    openai_stream_body: ClassVar[bool] = True

    # ------------------------------------------------------ 凭证生命周期

    def import_credential(self, raw: dict) -> dict:
        """手工导入：`{"github_token": "gho_…"}`（或裸 token 字符串包装）。"""
        return CopilotCredential.from_import(raw).to_dict()

    def credential_from(self, credential_data: dict) -> CopilotCredential:
        """供 RefreshTask 判断是否进入预刷新窗口。"""
        return CopilotCredential.from_dict(credential_data)

    async def refresh(self, credential_data: dict) -> dict:
        """预刷新：GitHub token → 新的短期 Copilot token。

        没有 GitHub token（手工只贴了短期票）时原样返回：换不出来，只能重登。
        """
        credential = CopilotCredential.from_dict(credential_data)
        if not credential.github_token:
            return credential_data
        refreshed = await self.client.exchange(
            credential.github_token, username=credential.username)
        # 保留导入时可能带上的自定义字段（导出/再导入可逆）
        data = dict(credential_data)
        data.update(refreshed.to_dict())
        return data

    def login_identity(self, credential_data: dict) -> str:
        """重新登录合并键：GitHub 用户名（缺省用 GitHub token 哈希）。"""
        return login_identity_for(self.id, credential_data)

    # ---------------------------------------------------------------- 执行

    def classify(self, status: int, body: bytes) -> ErrKind:
        return copilot_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        return await self.client.probe_quota(
            CopilotCredential.from_dict(credential_data))

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = CopilotCredential.from_dict(credential_data)
        if not credential.github_token and not credential.copilot_token:
            raise UpstreamProtocolViolation("copilot credential missing token")
        resolved = await self.client.ensure_token(credential)
        return await self.client.fetch_models(resolved.copilot_token)

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = CopilotCredential.from_dict(credential_data)
        if not credential.github_token and not credential.copilot_token:
            raise UpstreamProtocolViolation("copilot credential missing token")
        async with paced(self.pacer, credential.identity()):
            async for event in self.client.stream_chat(credential, payload, model):
                yield event

    async def aclose(self) -> None:
        await self.client.aclose()


__all__ = ["CopilotProvider"]
