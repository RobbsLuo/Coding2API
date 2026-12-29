"""Kiro 上游客户端：私有 JSON 事件流 + OAuth 刷新。

链路（CodeWhisperer / Kiro 血统，以 `tests/provider/kiro/fixtures/` 为准）：

* 聊天：`POST {host}/generateAssistantResponse`，Bearer 认证，回**私有 JSON
  事件流**（每行一个事件对象），逐行解析成中立事件；末尾客户端补 FINISH。
* 刷新：`POST {oidc}/token`，`grantType=refresh_token`；失败抛
  `UpstreamReloginRequired`（凭证只能重登）。
* 没有公开的模型目录 / 额度接口：`list_models` 用内置静态表（见 provider），
  `probe_quota` 一律「未知」而非「耗尽」。

`host` 默认 `https://runtime.us-east-1.kiro.dev`，`oidc` 默认
`https://oidc.us-east-1.amazonaws.com`。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .. import base
from ..base import (
    Event,
    EventKind,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from ..credential_fields import text_field
from ..http_json import parse_json_object
from ..proxy import build_client
from . import events as kiro_events
from .credential import KiroCredential, credential_from_token

DEFAULT_CHAT_HOST = "https://runtime.us-east-1.kiro.dev"
DEFAULT_OIDC_HOST = "https://oidc.us-east-1.amazonaws.com"
CHAT_PATH = "/generateAssistantResponse"
EP_TOKEN = "/token"
USER_AGENT = "Kiro/1.0 (kiro-cli)"

__all__ = [
    "CHAT_PATH",
    "DEFAULT_CHAT_HOST",
    "DEFAULT_OIDC_HOST",
    "EP_TOKEN",
    "USER_AGENT",
    "KiroClient",
    "UpstreamHTTPError",
    "build_request_body",
]


class UpstreamHTTPError(base.UpstreamHTTPError):
    """Kiro 上游非 2xx；`kind()` 交给 `events.classify_status`。"""

    def kind(self):  # noqa: ANN201 - 与 base 同签名
        return kiro_events.classify_status(self.status, self.body)


def _text_of(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


def build_request_body(payload: dict[str, Any], credential: KiroCredential,
                       model: str) -> dict[str, Any]:
    """OpenAI `messages` → CodeWhisperer `conversationState`（薄翻译，不猜字段）。"""
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list) or not messages:
        raise UpstreamProtocolViolation(
            "kiro request payload needs a non-empty messages list")
    history = [{"userInputMessage": {"content": _text_of(message), "modelId": model}}
               for message in messages[:-1]]
    body: dict[str, Any] = {
        "conversationState": {
            "chatTriggerType": "MANUAL",
            "currentMessage": {
                "userInputMessage": {"content": _text_of(messages[-1]),
                                     "modelId": model}},
            "history": history,
        },
    }
    if credential.profile_arn:
        body["profileArn"] = credential.profile_arn
    return body


class KiroClient:
    """Kiro 聊天 / 刷新客户端（长连接流 + 短连接刷新，各自建池）。"""

    def __init__(self, *, host: str = DEFAULT_CHAT_HOST,
                 oidc: str = DEFAULT_OIDC_HOST,
                 proxy: str | None = None,
                 stream_client: httpx.AsyncClient | None = None,
                 short_client: httpx.AsyncClient | None = None) -> None:
        self.host = host.rstrip("/")
        self.oidc = oidc.rstrip("/")
        self._proxy = proxy
        self._stream = stream_client
        self._short = short_client

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._stream is None:
            self._stream = build_client(timeout=httpx.Timeout(60.0), proxy=self._proxy)
        return self._stream

    @property
    def _short_http(self) -> httpx.AsyncClient:
        if self._short is None:
            self._short = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._short

    async def aclose(self) -> None:
        if self._stream is not None:
            await self._stream.aclose()
        if self._short is not None:
            await self._short.aclose()

    @staticmethod
    def _headers(credential: KiroCredential) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {credential.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    async def stream_chat(self, credential: KiroCredential, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        """POST 聊天并逐事件产出中立 Event；非 2xx 抛 `UpstreamHTTPError`。"""
        body = build_request_body(payload, credential, model)
        async with self._http.stream(
                "POST", f"{self.host}{CHAT_PATH}", json=body,
                headers=self._headers(credential)) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                raise UpstreamHTTPError(response.status_code, raw)
            async for line in response.aiter_lines():
                for event in kiro_events.parse_line(line):
                    yield event
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    async def refresh(self, credential: KiroCredential) -> KiroCredential:
        """`grantType=refresh_token`；失败抛 `UpstreamReloginRequired`。"""
        response = await self._short_http.post(
            f"{self.oidc}{EP_TOKEN}",
            json={"clientId": "kiro-oauth-client", "grantType": "refresh_token",
                  "refreshToken": credential.refresh_token})
        if response.status_code >= 400:
            raise UpstreamReloginRequired(
                f"kiro token refresh rejected: HTTP {response.status_code}")
        body = parse_json_object(response.content, what="kiro token response")
        access_token = text_field(body, "accessToken", "access_token")
        if not access_token:
            raise UpstreamReloginRequired("kiro refresh response has no access token")
        return credential_from_token(body, access_token, old=credential)
