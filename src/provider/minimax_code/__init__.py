"""MiniMax Code（桌面端 OAuth 档）渠道。

与「M Plan 订阅 Key」是**两条不同的通道**，不要混：

* **本渠道**：复用 MiniMax Code 桌面端（`mcode`）的官方 OAuth 设备码，
  端点 `{region host}/mavis/api/v1/llm/v1/messages`（标准 Anthropic Messages），
  凭证形态是 `access_token` + 一次性轮转的 `refresh_token`；
  独有额度来源是**每日签到积分（400/日，第 4/7 天 1000，周 4000，30 天有效）**，
  官方文档明写「仅限 MiniMax Code 使用」，所以只有本渠道能花掉它。
* **M Plan 订阅 Key**：官方公开的 OpenAI / Anthropic 双协议端点
  （`api.minimax.cn/v1` 或 `api.minimax.cn/anthropic`），**付费额度**，
  配 `GENERIC_CHANNELS=名字=https://api.minimax.cn/anthropic#anthropic` 即可，
  不需要本渠道。

本包只承担渠道私有的四件事：

1. 主机分族（聊天 / OAuth / matrix / open-platform / 签到，各一组，见 `client.py`）；
2. 认证头族（`Authorization` + `anthropic-version` + `X-Mavis-*`）；
3. OAuth 设备码 + PKCE 与两个上游怪癖（`user_code` 轮询 / 毫秒 interval）；
4. 签到（`signin/status|claim`）与额度（现行 `token_plan/remains`，旧
   `coding_plan/remains` 兜底，免费账号回落会员积分 `op_credit_summary`）。

协议翻译（chat 载荷 → Anthropic Messages、SSE → 中立事件）**复用**
`provider/generic/protocol.py`，不另写一份状态机。
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from ...tasks.pacer import paced
from ..base import ErrKind, Event, Model, Quota, UpstreamProtocolViolation
from ..login_identity import login_identity_for
from . import events as mm_events
from .client import MiniMaxCodeClient
from .credential import MiniMaxCodeCredential


@dataclass(slots=True)
class MiniMaxCodeProvider:
    """Provider 协议实现（细接口）。只依赖注入的 client，不 import config。"""

    client: MiniMaxCodeClient = field(
        default_factory=lambda: MiniMaxCodeClient())
    pacer: Any | None = None
    #: 模型表覆盖（`MINIMAX_CODE_MODELS` 配置解析后注入）；None = 先读上游
    #: 公开目录、失败才回落内置静态表。
    models: tuple[tuple[str, str, int, int], ...] | None = None

    id: str = "minimax_code"

    #: 只覆盖 Anthropic 对话族，没有向量端点。
    supports_embeddings: ClassVar[bool] = False

    # ------------------------------------------------------ 凭证生命周期

    def import_credential(self, raw: dict) -> dict:
        """手工导入：`{"access_token": "…"}`（可选 refresh_token / region）。"""
        return MiniMaxCodeCredential.from_import(raw).sanitized().to_dict()

    def credential_from(self, credential_data: dict) -> MiniMaxCodeCredential:
        """供 RefreshTask 判断是否进入预刷新窗口。"""
        return MiniMaxCodeCredential.from_dict(credential_data)

    async def refresh(self, credential_data: dict) -> dict:
        """OAuth 预刷新；没有 refresh token 时原样返回（只能重登）。"""
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.refresh_token:
            return credential_data
        refreshed = await self.client.refresh(credential)
        # 保留导入时可能带上的自定义字段（导出/再导入可逆）
        data = dict(credential_data)
        data.update(refreshed.to_dict())
        return data

    def login_identity(self, credential_data: dict) -> str:
        """重新登录合并键：账号 id > 邮箱 > token 哈希。"""
        return login_identity_for(self.id, credential_data)

    # ---------------------------------------------------------------- 执行

    def classify(self, status: int, body: bytes) -> ErrKind:
        return mm_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.access_token:
            return Quota(probe_failed=True, probed_at=int(time.time()))
        return await self.client.probe_quota(credential)

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "minimax_code credential missing access_token")
        return await self.client.fetch_models(credential, self.models)

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "minimax_code credential missing access_token")
        session_id = _session_id(payload)
        async with paced(self.pacer, credential.identity()):
            async for event in self.client.stream_chat(
                    credential, payload, model, session_id=session_id):
                yield event

    # ---------------------------------------------------------------- 签到

    async def checkin(self, credential_data: dict) -> Any:
        from ..base import CheckinResult

        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.access_token:
            return CheckinResult(ok=False, message="凭证缺少 access_token")
        try:
            return await self.client.checkin(credential)
        except Exception as error:  # noqa: BLE001 - 签到失败不阻断任何主链路
            return CheckinResult(ok=False, message=_checkin_error_text(error))

    async def checkin_status(self, credential_data: dict) -> dict:
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        if not credential.access_token:
            return {}
        try:
            return await self.client.checkin_status(credential)
        except Exception:  # noqa: BLE001 - 状态查询纯展示，失败返回空
            return {}

    def checkin_scope(self, credential_data: dict) -> str:
        """签到封账范围：按账号（同账号多份凭证只该签一次）。"""
        credential = MiniMaxCodeCredential.from_dict(credential_data)
        return credential.identity()

    async def aclose(self) -> None:
        await self.client.aclose()


def _session_id(payload: dict[str, Any]) -> str:
    """`X-Mavis-Session-Id`：显式会话键 > 消息前缀哈希。

    上游用这个把「同一段对话」归到同一条会话（缓存命中与归因）。没有显式键
    时按首条消息派生，保证同一请求重放拿到同一个 id，而不是每次随机。
    """
    from ...engine.affinity import resolve_explicit

    explicit = resolve_explicit(payload)
    if explicit:
        return str(explicit)
    messages = payload.get("messages")
    seed = messages[0] if isinstance(messages, list) and messages else payload.get("model")
    digest = hashlib.sha256(
        repr(seed).encode("utf-8", errors="replace")).hexdigest()
    return f"mavis-{digest[:24]}"


def _checkin_error_text(error: Exception) -> str:
    """签到异常 → 一句可读文案（不把堆栈甩给 UI）。"""
    from ..base import UpstreamHTTPError, UpstreamProtocolViolation

    if isinstance(error, UpstreamHTTPError):
        if error.status in (401, 403):
            return "登录态已失效，请重新登录"
        return f"签到失败（HTTP {error.status}）"
    if isinstance(error, UpstreamProtocolViolation):
        return "签到响应格式异常"
    return "签到失败"


__all__ = ["MiniMaxCodeProvider"]
