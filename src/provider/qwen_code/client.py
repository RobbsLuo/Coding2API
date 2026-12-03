"""Qwen Code 上游客户端：标准 OpenAI 流 + OAuth 刷新 + 额度探测。

链路（PROPOSAL §8.2 / §8.3）：

* 聊天：`POST {resource_url}/api/v2/chat/completions`，标准 OpenAI 请求体，
  仅流式；带 `Authorization: Bearer <access_token>` 与 `X-DashScope-CacheControl`
  之外不加私有签名（无 COSY / 无设备指纹）。
* 刷新：`POST https://chat.qwen.ai/api/v2/oauth/token`，
  `grant_type=refresh_token`；**refresh_token 一次性轮转**，响应里的新值必须
  整份写回凭证，否则下一次刷新拿废票（`UpstreamReloginRequired`）。
* 额度：`GET {resource_url}/api/v2/me` 的 `quota`（免费档按日给量）；读不到判
  「未知」而不是「耗尽」——没有额度接口的账号照样能聊天。

`resource_url` 由凭证提供（上游登录时下发），缺失回落 `DEFAULT_HOST`。
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ...engine.sse import iter_frames
from .. import base
from ..base import (
    Event,
    Model,
    Quota,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from ..credential_fields import text_field
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from . import events as qwen_events
from .credential import QwenCredential

#: 登录 / 刷新 / 额度都在这个主机上（公开事实，非用户可配置输入）
DEFAULT_HOST = "https://chat.qwen.ai"
EP_CHAT = "/api/v2/chat/completions"
EP_TOKEN = "/api/v2/oauth/token"
EP_MODELS = "/api/v2/models"
EP_ME = "/api/v2/me"

#: 上游点名的「refresh token 已作废」标记：只能重新登录，重试是废票
RELOGIN_MARKERS = ("invalid_grant", "invalid_refresh_token", "refresh token expired")


def prepare_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """上游请求体：深拷 messages、强制 stream、写死 model。

    与其它渠道同理：`stream` 无条件置 true——上游只有流式，非流式由引擎聚合；
    deepcopy 防止下游原地改写穿透回引擎持有的 `request.raw`。
    """
    body = dict(payload)
    body["messages"] = copy.deepcopy(payload.get("messages"))
    base.normalize_developer_role(body["messages"])
    body["model"] = model
    body["stream"] = True
    return body


def chat_headers(access_token: str) -> dict[str, str]:
    """聊天请求头：Bearer + SSE 接受。"""
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }


class UpstreamHTTPError(base.UpstreamHTTPError):
    """上游非 2xx；kind() 走本渠道的状态码规则。"""

    classify_status = staticmethod(qwen_events.classify_status)


class QwenClient(LazyClients):
    """上游 HTTP 客户端；host 可覆盖，便于测试与灰度。"""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy

    def base_of(self, credential: QwenCredential) -> str:
        """本账号的网关根：凭证里下发的 `resource_url` 优先。"""
        return credential.resource_url or self.host

    # ------------------------------------------------------ 凭证生命周期

    async def refresh(self, credential: QwenCredential) -> QwenCredential:
        """refresh_token → 新 token 对；废票抛 `UpstreamReloginRequired`。

        上游轮转 refresh_token，故**整份**返回新凭证（`credential.to_dict()`
        由调用方落库）；只换 access token 会让下一次刷新用废票。
        """
        response = await self._short.post(
            f"{self.base_of(credential)}{EP_TOKEN}",
            json={"grant_type": "refresh_token",
                  "refresh_token": credential.refresh_token,
                  "client_id": "qwen-code"},
            headers={"Content-Type": "application/json",
                     "Accept": "application/json"})
        body = await base.read_body_bounded(response)
        if response.status_code >= 400:
            text = body.decode("utf-8", errors="replace").lower()
            if response.status_code in (400, 401, 403) and any(
                    marker in text for marker in RELOGIN_MARKERS):
                raise UpstreamReloginRequired("refresh token 已作废，需重新登录")
            raise UpstreamHTTPError(response.status_code, body,
                                    **base.retry_hints(response.headers))
        data = _json_object(body, EP_TOKEN)
        access_token = text_field(data, "access_token")
        if not access_token:
            raise UpstreamProtocolViolation("refresh response missing access_token")
        return _credential_from_token(data, credential, access_token)

    # ---------------------------------------------------------- 聊天

    async def stream_chat(self, credential: QwenCredential,
                          payload: dict[str, Any], model: str) -> AsyncIterator[Event]:
        """POST chat/completions 并逐事件产出中立 Event。非 2xx 抛 UpstreamHTTPError。"""
        body = prepare_body(payload, model)
        async with self._stream.stream(
            "POST", f"{self.base_of(credential)}{EP_CHAT}", json=body,
            headers=chat_headers(credential.access_token),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in qwen_events.parse_events(frame):
                    yield event

    # ---------------------------------------------------------- 模型

    async def fetch_models(self, access_token: str,
                           base_url: str | None = None) -> list[Model]:
        """GET /models → 中立模型表（能力与上限有则透传）。"""
        response = await self._short.get(
            f"{(base_url or self.host).rstrip('/')}{EP_MODELS}",
            headers=chat_headers(access_token))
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
            models.append(_model_from_item(item, model_id))
        return models

    # ---------------------------------------------------------- 额度

    async def probe_quota(self, credential: QwenCredential) -> Quota:
        """`/me` 的额度字段 → 中立额度；无该接口时判「未知」。"""
        now = int(time.time())
        try:
            response = await self._short.get(
                f"{self.base_of(credential)}{EP_ME}",
                headers=chat_headers(credential.access_token))
            data = await json_or_raise(response, UpstreamHTTPError, EP_ME,
                                       message="non-JSON qwen me response")
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return Quota(probe_failed=True, probed_at=now)
        quota = data.get("quota") if isinstance(data, dict) else None
        quota = quota if isinstance(quota, dict) else {}
        remaining = _num(quota.get("remaining"))
        total = _num(quota.get("total"))
        if remaining is None and total is None:
            return Quota(probe_failed=True, probed_at=now)
        return Quota(remaining=remaining, total=total, probed_at=now)


def _json_object(body: bytes, label: str) -> dict[str, Any]:
    """有界 body → JSON 对象（非 JSON / 非对象都按协议违规）。"""
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise UpstreamProtocolViolation(f"non-JSON response from {label}") from error
    if not isinstance(data, dict):
        raise UpstreamProtocolViolation(f"response from {label} is not an object")
    return data


def _credential_from_token(data: dict[str, Any], old: QwenCredential,
                           access_token: str) -> QwenCredential:
    """刷新响应 → 新凭证：轮转的 refresh_token 优先，缺失时保留旧值。"""
    expires_in = data.get("expires_in")
    expires_at = (int(time.time()) + expires_in
                  if isinstance(expires_in, int) and not isinstance(expires_in, bool)
                  and expires_in > 0 else 0)
    return QwenCredential(
        access_token=access_token,
        refresh_token=text_field(data, "refresh_token") or old.refresh_token,
        expires_at=expires_at,
        resource_url=text_field(data, "resource_url").rstrip("/") or old.resource_url,
        account=old.account,
    )


def _num(value: Any) -> float | None:
    """数值字段：非数字 / bool 一律 None（不把「未上报」量化成 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _model_from_item(item: dict[str, Any], model_id: str) -> Model:
    """`/models` 条目 → 中立 Model（能力与上限有则透传）。"""
    name = item.get("name")
    limits = item.get("limits")
    limits = limits if isinstance(limits, dict) else {}

    def as_int(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def as_bool(value: Any) -> bool | None:
        return value if isinstance(value, bool) else None

    return Model(
        id=model_id,
        name=name if isinstance(name, str) else "",
        max_input_tokens=as_int(limits.get("max_context_window_tokens")),
        max_output_tokens=as_int(limits.get("max_output_tokens")),
        supports_images=as_bool(item.get("supports_vision")),
        supports_tool_call=as_bool(item.get("supports_tool_calls")),
    )


__all__ = [
    "DEFAULT_HOST",
    "EP_CHAT",
    "EP_ME",
    "EP_MODELS",
    "EP_TOKEN",
    "RELOGIN_MARKERS",
    "QwenClient",
    "UpstreamHTTPError",
    "chat_headers",
    "prepare_body",
]
