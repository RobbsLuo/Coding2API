"""GitHub Copilot 上游客户端：短期 token 预刷新 + 标准 OpenAI 流 + 额度探测。

链路（PROPOSAL §8.2 / §8.3，均为公开文档与实测口径）：

1. `GET https://api.github.com/copilot_internal/v2/token`（`Authorization: Bearer
   <GitHub token>`）→ `{"token": …, "expires_at": …}`，寿命约 30 分钟；
2. `POST https://api.githubcopilot.com/chat/completions`，头里带短期 token 与
   `Copilot-Integration-Id` / `Editor-Version` 伪装（缺这两个头上游直接 400）；
3. `GET https://api.github.com/copilot_internal/user` → `quota_snapshots`，
   额度探测只读这一处（聊天端点不报额度）。

**刷新策略**：短期 token 过期（含提前 `REFRESH_SKEW_SECONDS`）才换，聊天请求
回 401 且**尚未下发任何内容**时强制重换一次。401 判定在读完响应头、开始吐帧
之前，故重试不会重放已下发的片段。
"""

from __future__ import annotations

import copy
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ...engine.sse import iter_frames
from .. import base
from ..base import Event, Model, Quota, UpstreamProtocolViolation
from ..credential_fields import expiration_from_raw
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from . import events as copilot_events
from .credential import FALLBACK_TOKEN_TTL_SECONDS, CopilotCredential

#: 聊天端点（公开事实，非用户可配置输入）
COPILOT_HOST = "https://api.githubcopilot.com"
#: 换短期 token / 读额度的 GitHub 端点
GITHUB_HOST = "https://api.github.com"
EP_CHAT = "/chat/completions"
EP_MODELS = "/models"
EP_TOKEN = "/copilot_internal/v2/token"
EP_USER = "/copilot_internal/user"
#: 换票端点拒绝、但聊天端点仍认 GitHub token 的状态码（403 = GitHub 防爬策略）
GITHUB_TOKEN_FALLBACK_STATUSES = frozenset({403})

#: 伪装成官方 VS Code 插件（上游按这两个头放行）
INTEGRATION_ID = "vscode-chat"
EDITOR_VERSION = "vscode/1.99.0"


def prepare_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """上游请求体：深拷 messages、强制 stream、写死 model。

    deepcopy 的必要性与其它渠道相同：下游可能原地改写 messages，不能穿透回
    引擎持有的 `request.raw`（会话粘性指纹与续写都读它）。
    """
    body = dict(payload)
    body["messages"] = copy.deepcopy(payload.get("messages"))
    base.normalize_developer_role(body["messages"])
    body["model"] = model
    body["stream"] = True
    return body


def chat_headers(copilot_token: str) -> dict[str, str]:
    """聊天请求头：短期 token + 官方插件伪装。"""
    return {
        "Authorization": f"Bearer {copilot_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Copilot-Integration-Id": INTEGRATION_ID,
        "Editor-Version": EDITOR_VERSION,
    }


def github_headers(github_token: str) -> dict[str, str]:
    """GitHub API 请求头（换 token / 读额度共用）。"""
    return {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/json",
        "Editor-Version": EDITOR_VERSION,
        "Copilot-Integration-Id": INTEGRATION_ID,
    }


class UpstreamHTTPError(base.UpstreamHTTPError):
    """上游非 2xx；kind() 走本渠道的状态码规则。"""

    classify_status = staticmethod(copilot_events.classify_status)


class CopilotClient(LazyClients):
    """上游 HTTP 客户端；两个 host 均可覆盖，便于测试与灰度。"""

    def __init__(
        self,
        *,
        host: str = COPILOT_HOST,
        github_host: str = GITHUB_HOST,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self.github_host = github_host.rstrip("/")
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy

    # ------------------------------------------------------ 凭证生命周期

    async def exchange(self, github_token: str, *,
                       username: str = "") -> CopilotCredential:
        """GitHub token → 短期 Copilot token（每次现换，不猜 TTL）。

        GitHub 对部分账号在换票端点上回 403（防爬提示），而聊天端点仍接受
        GitHub token 本身。此时退回「用 GitHub token 当 Bearer」并给一个
        有限有效期：登录 / 聊天不再直接失败，预刷新之后会再试换票。
        """
        response = await self._short.get(f"{self.github_host}{EP_TOKEN}",
                                         headers=github_headers(github_token))
        if response.status_code in GITHUB_TOKEN_FALLBACK_STATUSES:
            return CopilotCredential(
                github_token=github_token,
                copilot_token=github_token,
                expires_at=int(time.time()) + FALLBACK_TOKEN_TTL_SECONDS,
                username=username,
            )
        data = await json_or_raise(
            response, UpstreamHTTPError, EP_TOKEN,
            message="non-JSON copilot token response")
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation("copilot token response is not an object")
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise UpstreamProtocolViolation("copilot token response missing token")
        return CopilotCredential(
            github_token=github_token,
            copilot_token=token,
            expires_at=expiration_from_raw(data.get("expires_at")),
            username=username,
        )

    async def ensure_token(self, credential: CopilotCredential) -> CopilotCredential:
        """短期 token 仍可用则原样返回，过期则换一张。

        没有 GitHub token（手工只贴了短期票）时保持原凭证：过期后上游回 401
        → 判 DEAD，只能重新登录。这里不猜「也许还能用」。
        """
        if not credential.expired() or not credential.github_token:
            return credential
        return await self.exchange(credential.github_token, username=credential.username)

    # ---------------------------------------------------------- 聊天

    async def stream_chat(self, credential: CopilotCredential,
                          payload: dict[str, Any], model: str) -> AsyncIterator[Event]:
        """聊天：短期 token 被上游轮换时强制重换一次（401 且尚未吐帧）。"""
        credential = await self.ensure_token(credential)
        body = prepare_body(payload, model)
        # 两轮要么 return 要么 raise，循环不会自然耗尽（按构造不可达分支）
        for attempt in (0, 1):  # pragma: no branch
            try:
                async for event in self._stream_once(credential, body):
                    yield event
                return
            except UpstreamHTTPError as error:
                # 401 的判定发生在读完响应头之后、产出任何事件之前（见
                # `_stream_once`），所以这里重试不会重放已下发的片段。
                if attempt or error.status != 401 or not credential.github_token:
                    raise
                credential = await self.exchange(
                    credential.github_token, username=credential.username)

    async def _stream_once(self, credential: CopilotCredential,
                           body: dict[str, Any]) -> AsyncIterator[Event]:
        async with self._stream.stream(
            "POST", f"{self.host}{EP_CHAT}", json=body,
            headers=chat_headers(credential.copilot_token),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in copilot_events.parse_events(frame):
                    yield event

    # ---------------------------------------------------------- 模型

    async def fetch_models(self, copilot_token: str) -> list[Model]:
        """GET /models → 中立模型表（能力与上限有则透传）。"""
        response = await self._short.get(
            f"{self.host}{EP_MODELS}", headers=chat_headers(copilot_token))
        data = await json_or_raise(response, UpstreamHTTPError, EP_MODELS,
                                   message="non-JSON models response")
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise UpstreamProtocolViolation("models response missing data list")
        models: list[Model] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            model_id = item.get("id")
            if not (isinstance(model_id, str) and model_id):
                continue
            if not _servable_chat(item):
                continue
            models.append(_model_from_item(item, model_id))
        return models

    # ---------------------------------------------------------- 额度

    async def probe_quota(self, credential: CopilotCredential) -> Quota:
        """`copilot_internal/user` 的 `quota_snapshots` → 中立额度。

        按套餐取真正约束聊天的快照（见 `_quota_snapshot`）：付费档读
        `premium_interactions`，免费档读 `chat`。上游给的是「剩余条数 /
        权益条数」，不做积分换算。
        """
        now = int(time.time())
        if not credential.github_token:
            return Quota(probe_failed=True, probed_at=now)
        try:
            response = await self._short.get(f"{self.github_host}{EP_USER}",
                                             headers=github_headers(credential.github_token))
            data = await json_or_raise(response, UpstreamHTTPError, EP_USER,
                                       message="non-JSON copilot user response")
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return Quota(probe_failed=True, probed_at=now)
        snapshot = _quota_snapshot(data)
        if snapshot.get("unlimited") is True:
            # 无限额度不是「0/0 耗尽」，也不是探测失败：返回未知量纲
            return Quota(probed_at=now)
        remaining = _num(snapshot.get("remaining"))
        total = _num(snapshot.get("entitlement"))
        if remaining is None and total is None:
            return Quota(probe_failed=True, probed_at=now)
        return Quota(remaining=remaining, total=total, probed_at=now)


#: 快照优先级：付费档看 premium_interactions，免费档看 chat。
#: completions 是补齐式自动补全的额度，**不是聊天额度**，故不参与兜底：
#: 两档都缺失（新套餐 / 字段改名）时宁可回「未知」，也不把补全余量当成
#: 还能聊多少。
_QUOTA_SNAPSHOT_ORDER = ("premium_interactions", "chat")


def _quota_snapshot(data: Any) -> dict[str, Any]:
    """取真正约束聊天的额度快照（缺失/畸形返回空 dict）。

    免费档（`free_limited_copilot`）的 `premium_interactions` 恒为
    `remaining=0 / entitlement=0 / has_quota=false`，它表示「没有这项权益」，
    不是「额度用光」。只读它会立刻把新登录的免费账号判成耗尽；因此按顺序
    跳过 entitlement 为 0 的占位快照，落到实际计量的 `chat`。两者都不可用时
    返回空 dict（调用方判未知）：`completions` 是补全额度，不计入聊天额度。
    """
    if not isinstance(data, dict):
        return {}
    snapshots = data.get("quota_snapshots")
    if not isinstance(snapshots, dict):
        return {}
    for name in _QUOTA_SNAPSHOT_ORDER:
        snapshot = snapshots.get(name)
        if not isinstance(snapshot, dict):
            continue
        if snapshot.get("unlimited") is True:
            return snapshot
        total = _num(snapshot.get("entitlement"))
        if total is not None and total > 0:
            return snapshot
    return {}


def _num(value: Any) -> float | None:
    """数值字段：非数字 / bool 一律 None（不把「未上报」量化成 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _servable_chat(item: dict[str, Any]) -> bool:
    """这个模型能否被本渠道的 chat 出口真正调用（按上游元数据判断）。

    上游 `/models` **不是**「本账号可用的模型表」：它按产品线列出全部候选，
    含本账号无权的付费模型、只走 `/responses` 的新模型、向量/决策模型。
    本客户端只实现了 `/chat/completions`，把这些原样登记只会让用户选中后
    一律 400（实测免费档 40 个里仅 12 个真能调）。故入表前按元数据剔除：

    * `capabilities.type` 非 `chat`（`embeddings` / `decisions`）——没有对应出口；
      本渠道**不登记**向量模型：`embeddings` 在这里已被整条剔除，故
      `_model_from_item` 产出的 `model_type` 恒为 `chat`（不做类型透传）；
    * `policy.state == "disabled"`——上游明确对本账号禁用；
    * `supported_endpoints` 非空且不含 `.../chat/completions`——只支持
      `/responses` 等本网关没有实现的端点。

    **不**据此判断账号套餐额度：`policy.state == "enabled"` 也可能因免费档
    额度（premium 为 0）而 400，那类由真实请求触发的 BLOCKED 负缓存 +
    探活兜底（见 `events.classify_status`）。
    """
    capabilities = item.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    cap_type = capabilities.get("type")
    if isinstance(cap_type, str) and cap_type != "chat":
        return False
    policy = item.get("policy")
    if isinstance(policy, dict) and policy.get("state") == "disabled":
        return False
    endpoints = item.get("supported_endpoints")
    if not isinstance(endpoints, list) or not endpoints:
        return True
    return any(isinstance(ep, str) and ep.endswith("/chat/completions")
               for ep in endpoints)


def _model_from_item(item: dict[str, Any], model_id: str) -> Model:
    """`/models` 条目 → 中立 Model（`capabilities` / `limits` 有则透传）。

    上游把 `limits` / `supports` 嵌在 `capabilities` 里（`capabilities.limits`
    / `capabilities.supports`）；早期实现读的是顶层 `limits` 与扁平的
    `capabilities.supports_vision`，实测全为 None（模型表里上限一栏永远是空）。
    这里优先读嵌套真形状，同时保留扁平旧写法兜底。
    """
    name = item.get("name")
    capabilities = item.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    limits = capabilities.get("limits")
    if not isinstance(limits, dict):
        limits = item.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    supports = capabilities.get("supports")
    supports = supports if isinstance(supports, dict) else {}

    def as_int(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def as_bool(value: Any) -> bool | None:
        return value if isinstance(value, bool) else None

    def supports_flag(nested_key: str, flat_key: str) -> bool | None:
        """`capabilities.supports.<键>` 优先，回落 `capabilities.<扁平键>`。"""
        if nested_key in supports:
            return as_bool(supports.get(nested_key))
        return as_bool(capabilities.get(flat_key))

    reasoning_efforts = supports.get("reasoning_effort")
    supports_reasoning = (bool(reasoning_efforts)
                          if isinstance(reasoning_efforts, list) else None)
    # 本渠道只走 `/chat/completions`：非 chat 类型（含 embeddings）已在
    # `_servable_chat` 过滤，走到这里一律是 chat，故类型恒为 `chat`。
    return Model(
        id=model_id,
        name=name if isinstance(name, str) else "",
        max_input_tokens=as_int(limits.get("max_context_window_tokens")),
        max_output_tokens=as_int(limits.get("max_output_tokens")),
        supports_images=supports_flag("vision", "supports_vision"),
        supports_tool_call=supports_flag("tool_calls", "supports_tool_calls"),
        supports_reasoning=supports_reasoning,
        model_type="chat",
    )


__all__ = [
    "COPILOT_HOST",
    "EP_CHAT",
    "EP_MODELS",
    "EP_TOKEN",
    "EP_USER",
    "GITHUB_HOST",
    "CopilotClient",
    "UpstreamHTTPError",
    "chat_headers",
    "github_headers",
    "prepare_body",
]


