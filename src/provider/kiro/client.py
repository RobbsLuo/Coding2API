"""Kiro 上游客户端：AWS EventStream 二进制流 + AWS SSO OIDC 刷新。

链路（CodeWhisperer / Kiro 血统，帧与请求字段以 `tests/provider/kiro/fixtures/`
和官方客户端抓包口径为准）：

* 聊天：`POST {host}/generateAssistantResponse`，Bearer 认证，`Content-Type:
  application/x-amz-json-1.0` + `x-amz-target:
  AmazonCodeWhispererStreamingService.GenerateAssistantResponse`，回 **AWS
  EventStream**（`events.FrameDecoder` 按 prelude 长度切帧）。
* 刷新：`POST {oidc}/token`（JSON：`clientId` / `clientSecret` /
  `refreshToken` / `grantType=refresh_token`）；失败抛
  `UpstreamReloginRequired`（凭证只能重登）。
* 没有公开的模型目录 / 额度接口：`list_models` 用内置静态表（见 provider），
  `probe_quota` 一律「未知」而非「耗尽」。

`host` 默认 `https://runtime.us-east-1.kiro.dev`，`oidc` 默认
`https://oidc.us-east-1.amazonaws.com`。
"""

from __future__ import annotations

import hashlib
import json
import uuid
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
ORIGIN = "AI_EDITOR"
TARGET = "AmazonCodeWhispererStreamingService.GenerateAssistantResponse"
SDK_VERSION = "1.0.0"
IDE_VERSION = "1.7.25"
OAUTH_CLIENT_NAME = "kiro-oauth-client"
OAUTH_SCOPES = (
    "codewhisperer:completions",
    "codewhisperer:analysis",
    "codewhisperer:conversations",
    "codewhisperer:transformations",
    "codewhisperer:taskassist",
)
START_URL = "https://view.awsapps.com/start"

__all__ = [
    "CHAT_PATH",
    "DEFAULT_CHAT_HOST",
    "DEFAULT_OIDC_HOST",
    "EP_TOKEN",
    "IDE_VERSION",
    "OAUTH_CLIENT_NAME",
    "OAUTH_SCOPES",
    "ORIGIN",
    "SDK_VERSION",
    "START_URL",
    "TARGET",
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


def _machine_id(credential: KiroCredential) -> str:
    seed = (credential.client_id or credential.profile_arn
            or credential.refresh_token or credential.access_token)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def build_request_body(payload: dict[str, Any], credential: KiroCredential,
                       model: str) -> dict[str, Any]:
    """OpenAI `messages` → CodeWhisperer `conversationState`（按官方客户端形状）。"""
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list) or not messages:
        raise UpstreamProtocolViolation(
            "kiro request payload needs a non-empty messages list")
    history: list[dict[str, Any]] = []
    for message in messages[:-1]:
        role = message.get("role") if isinstance(message, dict) else None
        text = _text_of(message)
        if role == "assistant":
            history.append({"assistantResponseMessage": {"content": text}})
        else:
            history.append({"userInputMessage": {
                "content": text, "modelId": model, "origin": ORIGIN}})
    current = {"content": _text_of(messages[-1]), "modelId": model,
               "origin": ORIGIN}
    body: dict[str, Any] = {
        "conversationState": {
            "chatTriggerType": "MANUAL",
            "conversationId": str(uuid.uuid4()),
            "currentMessage": {"userInputMessage": current},
        },
    }
    if history:
        body["conversationState"]["history"] = history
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
        identity = f"KiroIDE-{IDE_VERSION}-{_machine_id(credential)}"
        sdk = f"aws-sdk-js/{SDK_VERSION}"
        headers = {
            "Authorization": f"Bearer {credential.access_token}",
            "Content-Type": "application/x-amz-json-1.0",
            "Accept": "application/vnd.amazon.eventstream",
            "x-amz-target": TARGET,
            "x-amzn-kiro-origin": ORIGIN,
            "x-amzn-codewhisperer-optout": "true",
            "x-amzn-kiro-agent-mode": "vibe",
            "amz-sdk-invocation-id": str(uuid.uuid4()),
            "amz-sdk-request": "attempt=1; max=3",
            "User-Agent": (
                f"{sdk} ua/2.1 os/windows#10.0.26200 lang/js "
                f"md/nodejs#22.21.1 api/codewhispererstreaming#{SDK_VERSION} "
                f"m/E {identity}"),
            "x-amz-user-agent": f"{sdk} {identity}",
        }
        if credential.profile_arn:
            headers["x-amzn-kiro-profile-arn"] = credential.profile_arn
        return headers

    async def stream_chat(self, credential: KiroCredential, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        """POST 聊天并逐帧产出中立 Event；非 2xx 抛 `UpstreamHTTPError`。"""
        body = build_request_body(payload, credential, model)
        decoder = kiro_events.FrameDecoder()
        finish_reason = "stop"
        async with self._http.stream(
                "POST", f"{self.host}{CHAT_PATH}",
                content=json.dumps(body).encode("utf-8"),
                headers=self._headers(credential)) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                raise UpstreamHTTPError(response.status_code, raw)
            async for chunk in response.aiter_bytes():
                for headers, frame_payload in decoder.feed(chunk):
                    for event in kiro_events.frame_events(headers, frame_payload):
                        if event.finish_reason:
                            finish_reason = event.finish_reason
                        yield event
            decoder.finish()
        yield Event(kind=EventKind.FINISH, finish_reason=finish_reason)

    async def refresh(self, credential: KiroCredential) -> KiroCredential:
        """AWS SSO OIDC `CreateToken` 刷新；失败抛 `UpstreamReloginRequired`。"""
        response = await self._short_http.post(
            f"{self.oidc}{EP_TOKEN}",
            json={"clientId": credential.client_id,
                  "clientSecret": credential.client_secret,
                  "refreshToken": credential.refresh_token,
                  "grantType": "refresh_token"})
        if response.status_code >= 400:
            raise UpstreamReloginRequired(
                f"kiro token refresh rejected: HTTP {response.status_code}")
        body = parse_json_object(response.content, what="kiro token response")
        access_token = text_field(body, "accessToken", "access_token")
        if not access_token:
            raise UpstreamReloginRequired("kiro refresh response has no access token")
        return credential_from_token(body, access_token, old=credential)
