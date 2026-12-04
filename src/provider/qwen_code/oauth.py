"""Qwen Code 登录轨：设备码轮询（`poll` 轨）。

流程（与官方 Qwen Code CLI 的 Qwen Subscription 档同口径）：

1. `POST {OAUTH_HOST}/api/oauth/device/code`（form-urlencoded）→
   `device_code` / `user_code` / `verification_uri(_complete)` / `expires_in` /
   `interval`；`AuthSession` 只暴露本地 reservation，`device_code` 留在服务端
   pending 载荷里；
2. 前端轮询：`POST {OAUTH_HOST}/api/oauth/token`
   （`grant_type=urn:ietf:params:oauth:grant-type:device_code`），
   `authorization_pending` / `slow_down` = **还在等**；
   `expired_token` / `access_denied` = 登录结束（显式报错，不让前端一直转圈）；
3. 拿到 token 对后把 `expires_in` 现算成 `expires_at` 一并落库（不猜 TTL）；
4. 账号标识从 `GET {OAUTH_HOST}/api/oauth/userinfo` 尽力补，读不到不算登录失败。

旧版网页版站点（`qwen.ai` 的 chat 前台）的 `/api/v2/oauth/*` 已下线：
该路径现在回阿里云 WAF 的 HTML
验证页（HTTP 200），拿它 `response.json()` 会抛 `JSONDecodeError` → 500。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from ..auth_state import AuthStateStore
from ..base import AuthFlow, AuthResult, AuthSession, UpstreamProtocolViolation
from ..credential_fields import text_field
from ..proxy import build_client
from .client import (
    EP_TOKEN,
    OAUTH_CLIENT_ID,
    OAUTH_HOST,
    OAUTH_SCOPE,
    USER_AGENT,
    oauth_headers,
)
from .credential import QwenCredential

EP_DEVICE_CODE = "/api/oauth/device/code"
EP_USERINFO = "/api/oauth/userinfo"
#: 本地 pending 会话 TTL（上游 device_code 通常 10~15 分钟有效）
AUTH_STATE_TTL_SECONDS = 900
#: 设备码流程的 grant_type（RFC 8628）
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
#: `slow_down` 要求的最长退避（秒）
MAX_INTERVAL = 30
#: 「还在等用户授权」的错误码（RFC 8628）：不是失败，继续轮询
PENDING_ERRORS = ("authorization_pending", "slow_down")


@dataclass(slots=True)
class _Pending:
    """一条 pending 登录的渠道私有载荷。"""

    device_code: str
    interval: int
    #: 展示给用户的设备码与授权页（复用时据此重建同一张授权链接）
    user_code: str = ""
    verification_uri: str = ""


def _session(state: str, pending: _Pending) -> AuthSession:
    """pending 载荷 → 对外的 AuthSession（新申请与复用共用同一份拼装）。

    授权页必须是 `/authorize?user_code=…&client=cli`：上游 device/code 回的
    `verification_uri_complete` 指向 `/device`，打开只是聊天首页，**不出现
    设备码确认框**（2026-12-04 浏览器实测）。
    """
    #: `verification_uri` 只来自 start()：为空已被判协议违规，故这里无兜底。
    origin = urlparse(pending.verification_uri)
    query = urlencode({"user_code": pending.user_code, "client": "cli"})
    auth_url = f"{origin.scheme}://{origin.netloc}/authorize?{query}"
    return AuthSession(flow=AuthFlow.POLL, state=state, auth_url=auth_url,
                       interval=pending.interval, callback_url=None,
                       user_code=pending.user_code)


def _credential_from_token(body: dict[str, Any], access_token: str) -> QwenCredential:
    """设备码换回的 token 响应 → 凭证（`expires_in` 现算 `expires_at`）。"""
    expires_in = body.get("expires_in")
    expires_at = (int(time.time()) + expires_in
                  if isinstance(expires_in, int) and not isinstance(expires_in, bool)
                  and expires_in > 0 else 0)
    return QwenCredential(
        access_token=access_token,
        refresh_token=text_field(body, "refresh_token"),
        expires_at=expires_at,
        account=text_field(body, "account", "email", "username"),
    )


def _json_object(body: bytes, label: str) -> dict[str, Any]:
    """响应体 → JSON 对象（WAF 的 HTML 验证页也按协议违规报，不抛裸 JSON 错）。"""
    import json

    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise UpstreamProtocolViolation(
            f"non-JSON response from {label}",
            public="Qwen 登录接口返回了非 JSON 响应，请稍后重试") from error
    if not isinstance(data, dict):
        raise UpstreamProtocolViolation(f"response from {label} is not an object")
    return data


class QwenCodeOAuth:
    """设备码登录轨（`AuthFlow.POLL`）。"""

    def __init__(self, *, host: str = OAUTH_HOST,
                 client: httpx.AsyncClient | None = None,
                 store: AuthStateStore | None = None,
                 proxy: str | None = None) -> None:
        self.host = host.rstrip("/")
        self.store: AuthStateStore = store if store is not None else AuthStateStore(
            AUTH_STATE_TTL_SECONDS)
        self._client = client
        self._proxy = proxy

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def start(self, username: str) -> AuthSession:
        """申请设备码并登记 pending；校验通过前不让前端导航。

        同一用户已有未过期的 pending 时复用它：重新申请会换新 device_code，
        用户按界面上旧码授权就永远不会被轮询到。
        """
        existing = self.store.find_for(username)
        if existing is not None:
            state, reservation = existing
            return _session(state, reservation.payload)
        response = await self._http.post(
            f"{self.host}{EP_DEVICE_CODE}",
            data={"client_id": OAUTH_CLIENT_ID, "scope": OAUTH_SCOPE},
            headers=oauth_headers())
        if response.status_code != 200:
            raise UpstreamProtocolViolation(
                f"Qwen device code request rejected: HTTP {response.status_code}",
                public="Qwen 登录接口拒绝了设备码申请，请稍后重试")
        body = _json_object(response.content, "Qwen device code response")
        device_code = text_field(body, "device_code")
        user_code = text_field(body, "user_code")
        verification_uri = text_field(body, "verification_uri")
        if not device_code or not user_code or not verification_uri:
            raise UpstreamProtocolViolation("Qwen device code response incomplete")
        raw_interval = body.get("interval")
        interval = (raw_interval if isinstance(raw_interval, int)
                    and not isinstance(raw_interval, bool) and raw_interval > 0 else 5)
        payload = _Pending(
            device_code=device_code, interval=interval, user_code=user_code,
            verification_uri=verification_uri)
        state = self.store.begin(username, payload)
        return _session(state, payload)

    async def poll(self, auth_state: str, username: str) -> AuthResult | None:
        """返回 None 表示仍在等授权；成功后 state 被消费。"""
        payload = self.store.payload(auth_state, username)
        if payload is None:
            raise UpstreamProtocolViolation("unknown or consumed auth state")
        response = await self._http.post(
            f"{self.host}{EP_TOKEN}",
            data={"grant_type": DEVICE_GRANT, "device_code": payload.device_code,
                  "client_id": OAUTH_CLIENT_ID},
            headers=oauth_headers())
        if response.status_code >= 500:
            # 上游 5xx 是链路瞬态，不是登录失败：保持 pending 让前端下一轮再试
            return None
        body = _json_object(response.content, "Qwen token response")
        error = text_field(body, "error")
        if error in PENDING_ERRORS:
            payload.interval = min(payload.interval + 5, MAX_INTERVAL)
            return None
        if error:
            self.store.cancel(auth_state, username)
            detail = text_field(body, "error_description")
            raise UpstreamProtocolViolation(
                f"Qwen device login ended: {error}"
                + (f" ({detail})" if detail else ""))
        access_token = text_field(body, "access_token")
        if not access_token:
            return None                          # 用户还没完成授权
        credential = _credential_from_token(body, access_token)
        if not credential.account:
            credential.account = await self._probe_account(credential)
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.account or "Qwen Code")

    async def _probe_account(self, credential: QwenCredential) -> str:
        """尽力补账号标识（合并键与昵称）：读不到不算登录失败。"""
        try:
            response = await self._http.get(
                f"{self.host}{EP_USERINFO}",
                headers={"Authorization": f"Bearer {credential.access_token}",
                         "Accept": "application/json",
                         "User-Agent": USER_AGENT})
        except httpx.TransportError:
            return ""
        if response.status_code != 200:
            return ""
        try:
            body = response.json()
        except ValueError:
            return ""
        return text_field(body, "email", "sub", "name", "username") if isinstance(
            body, dict) else ""


__all__ = [
    "AUTH_STATE_TTL_SECONDS",
    "DEVICE_GRANT",
    "EP_DEVICE_CODE",
    "EP_USERINFO",
    "MAX_INTERVAL",
    "PENDING_ERRORS",
    "QwenCodeOAuth",
]
