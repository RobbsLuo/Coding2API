"""MiniMax Code 登录轨：设备码 + PKCE（`AuthFlow.POLL`）。

流程复刻官方桌面端（`packages/oauth-core/src/oauth-client.ts`，MIT）：

1. `POST {oauth_host}/oauth2/device/code`（form-urlencoded）带
   `client_id=mcode-public` / `scope=agent.default` / `audience=agent-backend`
   / `code_challenge` + `code_challenge_method=S256` →
   `user_code` / `verification_uri` / `interval` / `expires_in`；
2. 前端轮询 `poll_auth` → `POST {oauth_host}/oauth2/token`，体为
   `grant_type=urn:ietf:params:oauth:grant-type:device_code` + `code_verifier`；
   `pending` / `slow_down` = 还在等；`denied` / `expired` = 结束；
3. 成功后把 `expires_in` 现算成 `expires_at` 一并落库（不猜 TTL）。

**两个上游怪癖**（不改就会永远转圈）：

* 响应可能**没有 `device_code`**，只给 `user_code` + `expired_in`：此时轮询
  参数必须换成 `user_code`（`tokenPollingParameter === 'user_code'`）；
* 同一形态下 `interval` 是**毫秒**（官方 `rawInterval / 1000`）。

本模块只保留 `device_code` / `code_verifier` 在服务端的 pending 载荷里；
对外 `state` 永远是本地生成的 reservation（见 `provider/auth_state.py`）。
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx

from ..auth_state import AuthStateStore
from ..base import AuthFlow, AuthResult, AuthSession, UpstreamProtocolViolation
from ..credential_fields import text_field
from ..http_json import parse_json_object
from ..proxy import build_client
from . import client as mm_client
from .credential import MiniMaxCodeCredential, credential_from_token

#: 本地 pending 会话 TTL：官方 `expires_in` 通常 10~15 分钟，留足余量。
AUTH_STATE_TTL_SECONDS = 900
#: RFC 8628 设备码 grant_type。
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
#: `slow_down` 要求的最长退避（秒）。
MAX_INTERVAL = 30
#: 「还在等用户授权」的状态词（官方两种写法都认）。
PENDING_STATUSES = {"pending", "authorization_pending", "slow_down"}
#: 终态：用户拒绝 / 过期。
DENIED_STATUSES = {"denied", "access_denied"}
EXPIRED_STATUSES = {"expired", "expired_token"}


@dataclass(slots=True)
class _Pending:
    """一条 pending 登录的渠道私有载荷。"""

    device_code: str
    code_verifier: str
    interval: int
    #: 无 `device_code` 的形态：轮询参数换 `user_code`。
    poll_by_user_code: bool = False
    user_code: str = ""
    verification_uri: str = ""


def _session(state: str, pending: _Pending) -> AuthSession:
    """pending 载荷 → 对外的 AuthSession（新申请与复用共用同一份拼装）。"""
    return AuthSession(flow=AuthFlow.POLL, state=state,
                       auth_url=pending.verification_uri or None,
                       interval=pending.interval, callback_url=None,
                       user_code=pending.user_code or None)


def _pkce_pair() -> tuple[str, str]:
    """生成 `(code_verifier, code_challenge)`；verifier 32 字节 base64url。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _authorize_url(body: dict[str, Any], verification_uri: str, user_code: str) -> str:
    """拼出可直接打开的授权链接（带 `user_code`）。

    上游响应通常直接给 `verification_uri_complete`；没有时把 `user_code` 作为
    query 补上，避免用户点到只带路径的裸链接后看到「缺少有效的 user_code」。
    """
    complete = (text_field(body, "verification_uri_complete")
                or text_field(body, "verification_uriComplete"))
    if complete:
        return complete
    parts = urlsplit(verification_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    if not query.get("user_code"):
        query["user_code"] = [user_code]
    return urlunsplit(parts._replace(query=urlencode(query, doseq=True)))


class MiniMaxCodeOAuth:
    """设备码登录轨（`AuthFlow.POLL`）。"""

    def __init__(self, *, host: str = "",
                 region: str = "cn",
                 client: httpx.AsyncClient | None = None,
                 account_client: mm_client.MiniMaxCodeClient | None = None,
                 store: AuthStateStore | None = None,
                 proxy: str | None = None) -> None:
        self.region = region
        self.host = (host or mm_client.oauth_host(region)).rstrip("/")
        self.store: AuthStateStore = store if store is not None else AuthStateStore(
            AUTH_STATE_TTL_SECONDS)
        self._client = client
        # 账号身份补全用的短请求客户端（只打 `user/info` 一条 GET）。
        # 可注入：测试不传就会真的出网；生产不传则按 region 自建。
        self._account_client = account_client
        self._proxy = proxy

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        if self._account_client is not None:
            await self._account_client.aclose()

    async def start(self, username: str) -> AuthSession:
        """申请设备码并登记 pending；同用户未过期的 pending 复用（否则旧码作废）。"""
        existing = self.store.find_for(username)
        if existing is not None:
            state, reservation = existing
            return _session(state, reservation.payload)
        verifier, challenge = _pkce_pair()
        response = await self._http.post(
            f"{self.host}{mm_client.EP_DEVICE_CODE}",
            data={"client_id": mm_client.OAUTH_CLIENT_ID,
                  "scope": mm_client.OAUTH_SCOPE,
                  "audience": mm_client.OAUTH_AUDIENCE,
                  "code_challenge": challenge,
                  "code_challenge_method": "S256"},
            headers=mm_client.oauth_headers(),
        )
        if response.status_code != 200:
            raise UpstreamProtocolViolation(
                f"MiniMax device code request rejected: HTTP {response.status_code}",
                public="MiniMax 登录接口拒绝了设备码申请，请稍后重试")
        body = parse_json_object(
            response.content, what="MiniMax device code response",
            public="MiniMax 登录接口返回了非 JSON 响应，请稍后重试")
        user_code = text_field(body, "user_code")
        device_code = text_field(body, "device_code")
        # 无 `device_code` 的形态：账号中心只给 user_code + expired_in（毫秒）。
        account_expired_ms = _positive_number(body.get("expired_in"))
        poll_by_user_code = not device_code and bool(user_code) and (
            account_expired_ms is not None)
        if poll_by_user_code:
            device_code = user_code
        verification_uri = (text_field(body, "verification_uri")
                            or text_field(body, "verification_url"))
        if not device_code or not user_code or not verification_uri:
            raise UpstreamProtocolViolation("MiniMax device code response incomplete")
        # 授权页**要求** `user_code` 出现在 URL 上：只给裸 `verification_uri`
        # 会被回「授权链接无效 / 缺少有效的 user_code」。上游优先用
        # `verification_uri_complete`（官方 `auth-command.ts` 的
        # `verificationUriComplete ?? verificationUri`），缺失时自己补 query。
        verification_uri = _authorize_url(body, verification_uri, user_code)
        raw_interval = _positive_number(body.get("interval"))
        if poll_by_user_code and raw_interval is not None:
            interval = max(1, int(raw_interval / 1000))
        else:
            interval = int(raw_interval) if raw_interval is not None and raw_interval >= 1 else 5
        payload = _Pending(device_code=device_code, code_verifier=verifier,
                           interval=interval, poll_by_user_code=poll_by_user_code,
                           user_code=user_code, verification_uri=verification_uri)
        state = self.store.begin(username, payload)
        return _session(state, payload)

    async def poll(self, auth_state: str, username: str) -> AuthResult | None:
        """返回 None 表示仍在等授权；成功后 state 被消费。"""
        payload = self.store.payload(auth_state, username)
        if payload is None:
            raise UpstreamProtocolViolation("unknown or consumed auth state")
        form: dict[str, str] = {
            "grant_type": DEVICE_GRANT,
            "client_id": mm_client.OAUTH_CLIENT_ID,
            "code_verifier": payload.code_verifier,
        }
        if payload.poll_by_user_code:
            form["user_code"] = payload.user_code
        else:
            form["device_code"] = payload.device_code
        response = await self._http.post(
            f"{self.host}{mm_client.EP_TOKEN}", data=form,
            headers=mm_client.oauth_headers())
        if response.status_code >= 500:
            # 上游 5xx 是链路瞬态，不是登录失败：保持 pending 让前端下一轮再试
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        status = (text_field(body, "status") or text_field(body, "error")).lower()
        if status in PENDING_STATUSES:
            if status == "slow_down":
                payload.interval = min(payload.interval + 5, MAX_INTERVAL)
            return None
        if status in DENIED_STATUSES:
            self.store.cancel(auth_state, username)
            raise UpstreamProtocolViolation(
                "MiniMax device login denied by user",
                public="MiniMax 登录被拒绝，请重新发起登录")
        if status in EXPIRED_STATUSES:
            self.store.cancel(auth_state, username)
            raise UpstreamProtocolViolation(
                "MiniMax device login expired",
                public="MiniMax 登录已过期，请重新发起登录")
        if status:
            self.store.cancel(auth_state, username)
            detail = text_field(body, "error_description")
            raise UpstreamProtocolViolation(
                f"MiniMax device login ended: {status}"
                + (f" ({detail})" if detail else ""))
        access_token = text_field(body, "access_token")
        if not access_token:
            return None                          # 用户还没完成授权
        if text_field(body, "token_type").lower() not in ("", "bearer"):
            raise UpstreamProtocolViolation("MiniMax token response has non-Bearer type")
        credential = credential_from_token(body, access_token)
        credential.region = self.region
        if not (credential.account_id and credential.account
                and credential.real_user_id):
            profile = await self._probe_profile(credential)
            if not credential.account_id:
                credential.account_id = profile.get("id", "")
            if not credential.account:
                credential.account = profile.get("name", "")
            if not credential.real_user_id:
                credential.real_user_id = profile.get("real_id", "")
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(
            credential_data=credential.to_dict(),
            nickname=credential.account or credential.account_id
            or "MiniMax Code")

    async def _probe_profile(self, credential: MiniMaxCodeCredential) -> dict[str, str]:
        """尽力补账号身份（额度接口要 id，展示要 name）：读不到不算登录失败。"""
        client = self._account_client or mm_client.MiniMaxCodeClient(
            region=self.region, proxy=self._proxy)
        try:
            return await client.account_profile(credential)
        except (httpx.HTTPError, UpstreamProtocolViolation, ValueError):
            return {}


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if value > 0 else None


__all__ = [
    "AUTH_STATE_TTL_SECONDS",
    "DENIED_STATUSES",
    "DEVICE_GRANT",
    "EXPIRED_STATUSES",
    "MAX_INTERVAL",
    "MiniMaxCodeOAuth",
    "PENDING_STATUSES",
]
