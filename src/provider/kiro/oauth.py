"""Kiro 登录轨：AWS Builder ID 设备码 + PKCE（`poll` 轨，AWS SSO OIDC）。

接口形状按真实 AWS SSO OIDC 端点实测（2026-12，`oidc.us-east-1.amazonaws.com`）：

1. `POST {oidc}/client/register`（JSON）：`clientName` / `clientType=public` /
   `scopes`（codewhisperer 五项）/ `grantTypes=[device_code, refresh_token]` /
   `issuerUrl` → `clientId` / `clientSecret`；
2. `POST {oidc}/device_authorization`（JSON）：`clientId` / `clientSecret` /
   `startUrl` + PKCE（`codeChallenge` / `codeChallengeMethod=S256`）→
   `deviceCode` / `userCode` / `verificationUri(_Complete)` / `interval` /
   `expiresIn`；
3. 前端轮询 `POST {oidc}/token`（JSON）：`clientId` / `clientSecret` /
   `deviceCode` / `grantType=…device_code` / `codeVerifier`；
   `authorization_pending` / `slow_down` = 还在等；`expired_token` /
   `access_denied` / `invalid_grant` = 登录结束（显式报错，不空转）；
4. 拿到 token 对后把 `expiresIn` 现算成 `expires_at`，并连同注册客户端
   `clientId` / `clientSecret` 一并落库（刷新必须用同一套注册件）。

`device_code` / `code_verifier` / `clientSecret` 只留在服务端 pending 载荷里，
`AuthSession` 只暴露本地 reservation 与展示用的用户码 / 授权页。
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass

import httpx

from ..auth_state import AuthStateStore
from ..base import AuthFlow, AuthResult, AuthSession, UpstreamProtocolViolation
from ..credential_fields import text_field
from ..http_json import parse_json_object
from ..proxy import build_client
from .client import DEFAULT_OIDC_HOST, OAUTH_CLIENT_NAME, OAUTH_SCOPES, START_URL
from .credential import credential_from_token

EP_REGISTER = "/client/register"
EP_DEVICE_CODE = "/device_authorization"
EP_TOKEN = "/token"
ISSUER_URL = "https://identitycenter.amazonaws.com/ssoins-722374e8c3c8e6c6"
AUTH_STATE_TTL_SECONDS = 900
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MAX_INTERVAL = 30
MIN_INTERVAL = 1
PENDING_ERRORS = ("authorization_pending", "slow_down")


def pkce_pair() -> tuple[str, str]:
    """生成 (code_verifier, code_challenge)，challenge = base64url(sha256)。"""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass(slots=True)
class _Pending:
    """一条 pending 登录的渠道私有载荷。"""

    device_code: str
    interval: int
    code_verifier: str
    client_id: str
    client_secret: str
    user_code: str = ""
    verification_uri: str = ""


def _session(state: str, pending: _Pending) -> AuthSession:
    return AuthSession(flow=AuthFlow.POLL, state=state,
                       auth_url=pending.verification_uri,
                       interval=pending.interval, callback_url=None,
                       user_code=pending.user_code)


class KiroOAuth:
    """设备码 + PKCE 登录轨（`AuthFlow.POLL`）。"""

    def __init__(self, *, host: str = DEFAULT_OIDC_HOST,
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

    async def _register_client(self) -> tuple[str, str]:
        response = await self._http.post(
            f"{self.host}{EP_REGISTER}",
            json={"clientName": OAUTH_CLIENT_NAME, "clientType": "public",
                  "scopes": list(OAUTH_SCOPES),
                  "grantTypes": [DEVICE_GRANT, "refresh_token"],
                  "issuerUrl": ISSUER_URL})
        if response.status_code != 200:
            raise UpstreamProtocolViolation(
                f"Kiro client registration rejected: HTTP {response.status_code}",
                public="Kiro 登录接口拒绝了客户端注册，请稍后重试")
        body = parse_json_object(
            response.content, what="Kiro client registration response",
            public="Kiro 登录接口返回了非 JSON 响应，请稍后重试")
        client_id = text_field(body, "clientId", "client_id")
        client_secret = text_field(body, "clientSecret", "client_secret")
        if not client_id or not client_secret:
            raise UpstreamProtocolViolation(
                "Kiro client registration response incomplete")
        return client_id, client_secret

    async def start(self, username: str) -> AuthSession:
        """注册客户端 + 申请设备码并登记 pending；已有 pending 时复用。"""
        existing = self.store.find_for(username)
        if existing is not None:
            state, reservation = existing
            return _session(state, reservation.payload)
        client_id, client_secret = await self._register_client()
        verifier, challenge = pkce_pair()
        response = await self._http.post(
            f"{self.host}{EP_DEVICE_CODE}",
            json={"clientId": client_id, "clientSecret": client_secret,
                  "startUrl": START_URL, "codeChallenge": challenge,
                  "codeChallengeMethod": "S256"})
        if response.status_code != 200:
            raise UpstreamProtocolViolation(
                f"Kiro device code request rejected: HTTP {response.status_code}",
                public="Kiro 登录接口拒绝了设备码申请，请稍后重试")
        body = parse_json_object(
            response.content, what="Kiro device code response",
            public="Kiro 登录接口返回了非 JSON 响应，请稍后重试")
        device_code = text_field(body, "deviceCode", "device_code")
        user_code = text_field(body, "userCode", "user_code")
        verification_uri = text_field(body, "verificationUriComplete",
                                      "verification_uri_complete",
                                      "verificationUri", "verification_uri")
        if not device_code or not user_code or not verification_uri:
            raise UpstreamProtocolViolation("Kiro device code response incomplete")
        raw_interval = body.get("interval")
        interval = (raw_interval if isinstance(raw_interval, int)
                    and not isinstance(raw_interval, bool)
                    and raw_interval > 0 else 5)
        payload = _Pending(device_code=device_code, interval=interval,
                           code_verifier=verifier, client_id=client_id,
                           client_secret=client_secret, user_code=user_code,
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
            json={"clientId": payload.client_id,
                  "clientSecret": payload.client_secret,
                  "deviceCode": payload.device_code,
                  "grantType": DEVICE_GRANT,
                  "codeVerifier": payload.code_verifier})
        if response.status_code >= 500:
            return None
        body = parse_json_object(
            response.content, what="Kiro token response",
            public="Kiro 登录接口返回了非 JSON 响应，请稍后重试")
        error = text_field(body, "error")
        if error in PENDING_ERRORS:
            payload.interval = min(payload.interval + 5, MAX_INTERVAL)
            return None
        if error:
            self.store.cancel(auth_state, username)
            detail = text_field(body, "error_description")
            raise UpstreamProtocolViolation(
                f"Kiro device login ended: {error}"
                + (f" ({detail})" if detail else ""))
        access_token = text_field(body, "accessToken", "access_token")
        if not access_token:
            return None
        credential = credential_from_token(
            {**body, "clientId": payload.client_id,
             "clientSecret": payload.client_secret}, access_token)
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.account or "Kiro")


__all__ = [
    "AUTH_STATE_TTL_SECONDS",
    "DEVICE_GRANT",
    "EP_DEVICE_CODE",
    "EP_REGISTER",
    "EP_TOKEN",
    "ISSUER_URL",
    "MAX_INTERVAL",
    "MIN_INTERVAL",
    "OAUTH_CLIENT_NAME",
    "OAUTH_SCOPES",
    "PENDING_ERRORS",
    "KiroOAuth",
    "pkce_pair",
]
