"""Kiro 登录轨：AWS Builder ID 设备码 + PKCE（`poll` 轨）。

流程（RFC 8628 设备码 + RFC 7636 PKCE）：

1. `POST {oidc}/device_authorization`（form）：`client_id` / `scope` /
   `code_challenge` / `code_challenge_method=S256` → `device_code` /
   `user_code` / `verification_uri(_complete)` / `interval` / `expires_in`；
2. 前端轮询 `POST {oidc}/token`（`grant_type=…device_code` + `device_code` +
   `code_verifier`）；`authorization_pending` / `slow_down` = 还在等；
   `expired_token` / `access_denied` = 登录结束（显式报错，不空转）；
3. 拿到 token 对后把 `expires_in` 现算成 `expires_at` 一并落库（不猜 TTL）。

`device_code` 与 `code_verifier` 只留在服务端 pending 载荷里，`AuthSession`
只暴露本地 reservation 与展示用的用户码 / 授权页。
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
from .client import DEFAULT_OIDC_HOST
from .credential import credential_from_token

EP_DEVICE_CODE = "/device_authorization"
EP_TOKEN = "/token"
OAUTH_CLIENT_ID = "kiro-oauth-client"
OAUTH_SCOPE = "codewhisperer:completions codewhisperer:analysis"
AUTH_STATE_TTL_SECONDS = 900
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
MAX_INTERVAL = 30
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

    async def start(self, username: str) -> AuthSession:
        """申请设备码并登记 pending；同一用户已有 pending 时复用。"""
        existing = self.store.find_for(username)
        if existing is not None:
            state, reservation = existing
            return _session(state, reservation.payload)
        verifier, challenge = pkce_pair()
        response = await self._http.post(
            f"{self.host}{EP_DEVICE_CODE}",
            data={"client_id": OAUTH_CLIENT_ID, "scope": OAUTH_SCOPE,
                  "code_challenge": challenge, "code_challenge_method": "S256"})
        if response.status_code != 200:
            raise UpstreamProtocolViolation(
                f"Kiro device code request rejected: HTTP {response.status_code}",
                public="Kiro 登录接口拒绝了设备码申请，请稍后重试")
        body = parse_json_object(
            response.content, what="Kiro device code response",
            public="Kiro 登录接口返回了非 JSON 响应，请稍后重试")
        device_code = text_field(body, "device_code", "deviceCode")
        user_code = text_field(body, "user_code", "userCode")
        verification_uri = text_field(body, "verification_uri", "verificationUri")
        if not device_code or not user_code or not verification_uri:
            raise UpstreamProtocolViolation("Kiro device code response incomplete")
        raw_interval = body.get("interval")
        interval = (raw_interval if isinstance(raw_interval, int)
                    and not isinstance(raw_interval, bool) and raw_interval > 0 else 5)
        payload = _Pending(device_code=device_code, interval=interval,
                           code_verifier=verifier, user_code=user_code,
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
                  "client_id": OAUTH_CLIENT_ID,
                  "code_verifier": payload.code_verifier})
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
        access_token = text_field(body, "access_token", "accessToken")
        if not access_token:
            return None
        credential = credential_from_token(body, access_token)
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.account or "Kiro")


__all__ = [
    "AUTH_STATE_TTL_SECONDS",
    "DEVICE_GRANT",
    "EP_DEVICE_CODE",
    "EP_TOKEN",
    "MAX_INTERVAL",
    "OAUTH_CLIENT_ID",
    "OAUTH_SCOPE",
    "PENDING_ERRORS",
    "KiroOAuth",
    "pkce_pair",
]
