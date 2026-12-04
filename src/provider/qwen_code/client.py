"""Qwen Code 上游客户端：OpenAI 兼容流 + OAuth 刷新 + 模型目录。

链路（与官方 Qwen Code CLI 的 Qwen Subscription 档同口径）：

* 聊天：`POST {host}/chat/completions`，标准 OpenAI 请求体、仅流式；只带
  Bearer，无私有签名、无设备指纹。
* 刷新：`POST https://auth.qwen.ai/api/oauth/token`，`grant_type=refresh_token`；
  **refresh_token 一次性轮转**，响应里的新值必须整份写回凭证，否则下一次刷新
  拿废票（`UpstreamReloginRequired`）。
* 模型：`GET {host}/models`（`id` / `display_name` / `context_window_tokens` /
  `input_modalities`）。
* 额度：该档没有额度接口，一律判「未知」而不是「耗尽」——照样能聊天。

`host` 默认 `https://api.qwen.ai/compatible-mode/v1`，可由
`QWEN_CODE_API_ENDPOINT` 覆盖（白名单校验）。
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

#: 聊天 / 模型目录的默认网关（OpenAI 兼容）
DEFAULT_HOST = "https://api.qwen.ai/compatible-mode/v1"
#: OAuth 设备码 / 刷新 / 账号信息所在的站点
OAUTH_HOST = "https://auth.qwen.ai"
#: 官方 CLI 公开的 OAuth client id
OAUTH_CLIENT_ID = "qwen-code-cli"
#: CLI 登录请求的 scope
OAUTH_SCOPE = "model:invoke profile:read"
#: 上游 WAF 会拦默认的 httpx/Python UA（回 HTML 验证页而不是 JSON）
USER_AGENT = "QwenCode/0.27.4 (darwin; arm64)"
EP_CHAT = "/chat/completions"
EP_TOKEN = "/api/oauth/token"
EP_MODELS = "/models"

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
        "User-Agent": USER_AGENT,
    }


def oauth_headers() -> dict[str, str]:
    """OAuth 表单请求头：CLI 同款 UA 才能过阿里云 WAF。"""
    return {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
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
        return (credential.resource_url or self.host).rstrip("/")

    # ------------------------------------------------------ 凭证生命周期

    async def refresh(self, credential: QwenCredential) -> QwenCredential:
        """refresh_token → 新 token 对；废票抛 `UpstreamReloginRequired`。

        上游轮转 refresh_token，故**整份**返回新凭证（`credential.to_dict()`
        由调用方落库）；只换 access token 会让下一次刷新用废票。
        """
        response = await self._short.post(
            f"{OAUTH_HOST}{EP_TOKEN}",
            data={"grant_type": "refresh_token",
                  "refresh_token": credential.refresh_token,
                  "client_id": OAUTH_CLIENT_ID},
            headers=oauth_headers())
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
            headers={**chat_headers(access_token), "Accept": "application/json"})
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
        """该档没有额度接口：一律「未知」，不当成耗尽。"""
        return Quota(probe_failed=True, probed_at=int(time.time()))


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


def _model_from_item(item: dict[str, Any], model_id: str) -> Model:
    """`/models` 条目 → 中立 Model（能力与上限有则透传）。"""
    name = item.get("display_name", item.get("name"))
    modalities = item.get("input_modalities")
    modalities = modalities if isinstance(modalities, list) else []
    return Model(
        id=model_id,
        name=name if isinstance(name, str) else "",
        max_input_tokens=_int_or_none(item.get("context_window_tokens")),
        max_output_tokens=_int_or_none(item.get("max_output_tokens")),
        supports_images=("image" in modalities) if modalities else None,
        supports_tool_call=_bool_or_none(item.get("supports_tool_calls")),
    )


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


__all__ = [
    "DEFAULT_HOST",
    "EP_CHAT",
    "EP_MODELS",
    "EP_TOKEN",
    "OAUTH_CLIENT_ID",
    "OAUTH_HOST",
    "OAUTH_SCOPE",
    "RELOGIN_MARKERS",
    "USER_AGENT",
    "QwenClient",
    "UpstreamHTTPError",
    "chat_headers",
    "oauth_headers",
    "prepare_body",
]
