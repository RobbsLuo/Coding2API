"""CodeBuddy OAuth 设备码轮询登录（poll 轨道）。

流程（来自 codebuddy2api 的实测实现）：
1. POST /v2/plugin/auth/state?platform=CLI → {authUrl, state}
2. 用户在浏览器打开 authUrl 授权
3. 后端轮询 GET /v2/plugin/auth/token?state=... →
   code=11217 表示「等待登录」，code=0 时给出 accessToken
4. 再 GET /v2/plugin/login/account?state=... 拿账号信息

state 的所有权与消费语义（AGENTS.md）：一旦取消或消费便不可轮询或重放。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from ...provider.auth_state import AuthStateStore as AuthStateStoreBase
from ...provider.base import AuthFlow, AuthResult, AuthSession
from ...provider.proxy import build_client
from .credential import CodeBuddyCredential, validate_domain
from .events import UpstreamProtocolViolation
from .headers import (
    CLI_VERSION,
    EP_AUTH_STATE,
    EP_AUTH_TOKEN,
    EP_LOGIN_ACCOUNT,
    auth_start_headers,
    cn_cli_base_headers,
    device_name,
    host_of,
    new_device_id,
)

AUTH_STATE_TTL_SECONDS = 600
PENDING_CODE = 11217          # 等待用户完成登录
ACCOUNT_PENDING_CODE = 12151  # 等待账号信息准备完成


def _poll_headers(host: str, *, cli_version: str | None = None,
                  intl: bool = False) -> dict[str, str]:
    """轮询 auth/token 与 login/account 的请求头。

    国内站用 Linux CLI 2.191.3 头集合（`X-Client-*` + `X-Request-ID`），
    不再带 `X-Device-*`（官方只在 auth/state 发设备头）。
    """
    if intl:
        return {"Accept": "application/json, text/plain, */*"}
    headers = cn_cli_base_headers(host, cli_version)
    headers["X-No-Authorization"] = "true"
    headers["X-No-User-Id"] = "true"
    headers["X-No-Enterprise-Id"] = "true"
    headers["X-No-Department-Info"] = "true"
    return headers


@dataclass
class AuthProgress:
    """分阶段登录进度。敏感信息只留在服务端，不进前端响应。"""

    token_data: dict[str, Any] | None = None
    stage: str = "token"


@dataclass
class _Payload:
    """本渠道载荷：上游 state（轮询必用）+ 分阶段进度（可变）+ 设备标识。"""

    upstream_state: str
    progress: AuthProgress = field(default_factory=AuthProgress)
    device_id: str = ""


class AuthStateStore(AuthStateStoreBase[_Payload]):
    """state 的归属校验、消费与过期清理。"""

    def __init__(self, ttl_seconds: int = AUTH_STATE_TTL_SECONDS) -> None:
        super().__init__(ttl_seconds)

    def begin(self, username: str, upstream_state: str, now: int | None = None,
              *, device_id: str = "") -> str:
        return super().begin(
            username,
            _Payload(upstream_state=upstream_state, device_id=device_id),
            now)

    def device_id(self, auth_state: str, username: str,
                  now: int | None = None) -> str:
        payload = self.payload(auth_state, username, now)
        return "" if payload is None else payload.device_id

    def upstream_state(self, auth_state: str, username: str,
                       now: int | None = None) -> str | None:
        """轮询上游时必须用上游发的 state，而不是本地的 reservation。"""
        payload = self.payload(auth_state, username, now)
        return None if payload is None else payload.upstream_state

    def progress(self, auth_state: str, username: str,
                 now: int | None = None) -> AuthProgress | None:
        payload = self.payload(auth_state, username, now)
        return None if payload is None else payload.progress

    def set_progress(self, auth_state: str, progress: AuthProgress) -> None:
        if auth_state in self._entries:
            self._entries[auth_state].payload.progress = progress


class CodeBuddyOAuth:
    def __init__(self, endpoint: str, *, client: httpx.AsyncClient | None = None,
                 store: AuthStateStore | None = None,
                 proxy: str | None = None,
                 intl: bool = False,
                 cli_version: str | None = None) -> None:
        self.endpoint = endpoint
        self.store = store if store is not None else AuthStateStore()
        self._client = client
        self._proxy = proxy
        # 国际站保持历史登录头集合；国内站走 Linux CLI 2.191.3 形态
        self.intl = intl
        self.cli_version = cli_version

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def start(self, username: str) -> AuthSession:
        """申请 auth state。校验通过前不登记 state、不让前端导航。"""
        device_id = "" if self.intl else new_device_id()
        headers = auth_start_headers(
            host_of(self.endpoint),
            device_id=device_id or None,
            device_name_value=None if self.intl else device_name(),
            cli_version=self.cli_version,
            intl=self.intl,
        )
        response = await self._http.post(
            f"{self.endpoint}{EP_AUTH_STATE}?platform=CLI", json={}, headers=headers)
        if response.status_code != 200:
            raise UpstreamProtocolViolation("auth service unavailable")
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get("code") != 0 or not isinstance(data, dict):
            raise UpstreamProtocolViolation("auth state request rejected")
        auth_url = data.get("authUrl")
        upstream_state = data.get("state")
        # 校验通过后才登记 state（无效的 authUrl 不允许让前端导航）
        if not isinstance(auth_url, str) or not auth_url:
            raise UpstreamProtocolViolation("auth response missing authUrl")
        if not isinstance(upstream_state, str) or not upstream_state:
            raise UpstreamProtocolViolation("auth response missing state")
        if not self.intl:
            auth_url = _with_cli_version(auth_url, self.cli_version or CLI_VERSION)
        reservation = self.store.begin(
            username, upstream_state, device_id=device_id)
        return AuthSession(
            flow=AuthFlow.POLL, state=reservation, auth_url=auth_url, interval=5,
            callback_url=None)

    async def poll(self, auth_state: str, username: str) -> AuthResult | None:
        """返回 None 表示仍在等待；成功后 state 被消费。"""
        progress = self.store.progress(auth_state, username)
        upstream_state = self.store.upstream_state(auth_state, username)
        if progress is None or upstream_state is None:
            raise UpstreamProtocolViolation("unknown or consumed auth state")

        if progress.token_data is None:
            token_data = await self._fetch_token(upstream_state)
            if token_data is None:
                return None                          # 用户还没完成授权
            progress.token_data = token_data
            progress.stage = "account"

        accounts = await self._fetch_accounts(upstream_state, progress.token_data)
        if accounts is None:
            return None                              # 账号信息还在准备
        credential = _build_credential(
            progress.token_data, accounts,
            device_id=self.store.device_id(auth_state, username))
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.nickname)

    async def _fetch_token(self, auth_state: str) -> dict[str, Any] | None:
        headers = _poll_headers(
            host_of(self.endpoint), cli_version=self.cli_version, intl=self.intl)
        response = await self._http.get(
            f"{self.endpoint}{EP_AUTH_TOKEN}?state={auth_state}", headers=headers)
        if response.status_code != 200:
            raise UpstreamProtocolViolation("auth service unavailable")
        body = response.json()
        if not isinstance(body, dict):
            raise UpstreamProtocolViolation("invalid auth response")
        code = body.get("code")
        if code == PENDING_CODE:
            return None
        if code != 0:
            raise UpstreamProtocolViolation(f"auth rejected with code {code!r}")
        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("accessToken"), str):
            raise UpstreamProtocolViolation("auth response missing accessToken")
        return data

    async def _fetch_accounts(self, auth_state: str,
                              token_data: dict[str, Any]) -> dict[str, Any] | None:
        headers = _poll_headers(
            host_of(self.endpoint), cli_version=self.cli_version, intl=self.intl,
        ) | {"Authorization": f"Bearer {token_data['accessToken']}"}
        if not self.intl and token_data.get("domain"):
            headers["X-Domain"] = str(token_data["domain"])
        response = await self._http.get(
            f"{self.endpoint}{EP_LOGIN_ACCOUNT}?state={auth_state}", headers=headers)
        if response.status_code != 200:
            raise UpstreamProtocolViolation("account service unavailable")
        body = response.json()
        if not isinstance(body, dict):
            raise UpstreamProtocolViolation("invalid account response")
        code = body.get("code")
        if code == ACCOUNT_PENDING_CODE:
            return None
        if code != 0:
            raise UpstreamProtocolViolation(f"account request rejected with code {code!r}")
        data = body.get("data")
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation("account response missing data")
        return data


def _with_cli_version(auth_url: str, cli_version: str | None) -> str:
    """给国内站授权链接补 `version=`（官方 CLI 形态，缺省时不覆盖已有值）。"""
    if not cli_version:
        return auth_url
    parts = urlsplit(auth_url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "version" and value for key, value in query):
        return auth_url
    query.append(("version", cli_version))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _build_credential(token_data: dict[str, Any],
                      accounts: dict[str, Any],
                      *, device_id: str = "") -> CodeBuddyCredential:
    account = accounts.get("account") if isinstance(accounts.get("account"), dict) else {}
    user_id = token_data.get("user_id") or accounts.get("user_id") or ""
    # OAuth 路径的 domain 同样进 Host/X-Domain：复用统一的合法性校验，
    # 不让上游下发的畸形 domain 绕过 parse_credential 的防线。
    validate_domain(str(token_data.get("domain") or ""))
    return CodeBuddyCredential(
        bearer_token=str(token_data.get("accessToken") or ""),
        user_id=str(user_id),
        account_uid=str(account.get("uid") or accounts.get("account_uid") or ""),
        domain=str(token_data.get("domain") or ""),
        enterprise_id=str(token_data.get("enterprise_id")
                          or account.get("enterpriseId") or ""),
        department_full_name=str(account.get("departmentFullName") or ""),
        refresh_token=str(token_data.get("refreshToken") or ""),
        expires_at=_expires_at(token_data),
        auth_source="oauth",                      # 只能由此可信入口写入
        nickname=str(account.get("nickname") or accounts.get("nickname") or ""),
        device_id=device_id,
    )


def _expires_at(token_data: dict[str, Any]) -> int:
    raw = token_data.get("expires_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    created = token_data.get("created_at")
    expires_in = token_data.get("expires_in")
    if isinstance(created, (int, float)) and isinstance(expires_in, (int, float)):
        return int(created) + int(expires_in)
    return 0
