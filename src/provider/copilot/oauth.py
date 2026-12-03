"""GitHub Copilot 登录轨：GitHub OAuth 设备码（`poll` 轨）。

三步（GitHub 官方设备码流程）：

1. `POST https://github.com/login/device/code` → `device_code` / `user_code` /
   `verification_uri` / `interval`，`AuthSession` 把 `device_code` 塞进本地
   reservation 的载荷（浏览器只看到本地 reservation，看不到 device_code）；
2. 前端轮询 `poll`：服务端用 `device_code` 打
   `POST https://github.com/login/oauth/access_token`，
   `authorization_pending` / `slow_down` = **还在等**（不是错误），
   `expired_token` / `access_denied` = 登录结束（显式报错，不无限等）；
3. 拿到 GitHub token 后立刻换一张短期 Copilot token 一并落库，并尽力读
   `copilot_internal/user` 补用户名（合并键与昵称都靠它）。

`client_id` 是官方 VS Code 扩展的公开值（设备码流程里它不是机密），
部署者可用 `COPILOT_GITHUB_CLIENT_ID` 覆盖成自己注册的 OAuth App。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ..auth_state import AuthStateStore
from ..base import AuthFlow, AuthResult, AuthSession, UpstreamProtocolViolation
from ..credential_fields import text_field
from ..proxy import build_client
from .client import CopilotClient, UpstreamHTTPError

GITHUB_LOGIN = "https://github.com"
EP_DEVICE_CODE = "/login/device/code"
EP_ACCESS_TOKEN = "/login/oauth/access_token"
#: 官方 VS Code Copilot 扩展的公开 OAuth client id（设备码流程允许公开）
DEFAULT_CLIENT_ID = "Iv1.b507a08c87ecfe98"
#: 申请设备码时声明的 scope：只要读 GitHub 身份（Copilot 订阅由服务端判）
SCOPE = "read:user"
#: 本地 pending 会话的 TTL（GitHub 的 device_code 本身 15 分钟有效）
AUTH_STATE_TTL_SECONDS = 900
#: 上游 `slow_down` 要求的最长退避（秒）
MAX_INTERVAL = 30
#: 「还在等用户授权」的错误码（RFC 8628）：不是失败，继续轮询
PENDING_ERRORS = ("authorization_pending", "slow_down")
#: 申请设备码的尝试次数：GitHub 对直连时常「连上了但首包不来」（ReadTimeout），
#: 一次失败就把 500 甩给界面，用户只会看到「无法启动登录流程」。
DEVICE_CODE_ATTEMPTS = 3
#: 轮询时连续链路失败的上限：直连 GitHub 偶发读超时算「在等」，连续失败才报错
MAX_CONSECUTIVE_FAILURES = 3


@dataclass(slots=True)
class _Pending:
    """一条 pending 登录的渠道私有载荷。"""

    device_code: str
    interval: int
    #: 展示给用户的设备码与授权页（复用时据此重建同一张授权链接）
    user_code: str = ""
    verification_uri: str = GITHUB_LOGIN + EP_DEVICE_CODE
    #: 连续链路失败次数（读超时 / 连接被断）：连续到上限就报错，不让界面无限转圈
    failures: int = 0


def _session(state: str, pending: _Pending) -> AuthSession:
    """pending 载荷 → 对外的 AuthSession（新申请与复用共用同一份拼装）。"""
    # 带上 user_code 的完整授权页：用户点开就能直接输码，不必自己抄
    auth_url = f"{pending.verification_uri}?{urlencode({'user_code': pending.user_code})}"
    return AuthSession(flow=AuthFlow.POLL, state=state, auth_url=auth_url,
                       interval=pending.interval, callback_url=None,
                       user_code=pending.user_code)


class CopilotOAuth:
    """设备码登录轨（`AuthFlow.POLL`）。"""

    def __init__(self, *, client_id: str = DEFAULT_CLIENT_ID,
                 client: httpx.AsyncClient | None = None,
                 token_client: CopilotClient | None = None,
                 store: AuthStateStore | None = None,
                 proxy: str | None = None) -> None:
        self.client_id = client_id
        self.store: AuthStateStore = store if store is not None else AuthStateStore(
            AUTH_STATE_TTL_SECONDS)
        self._client = client
        self._tokens = token_client if token_client is not None else CopilotClient(
            proxy=proxy)
        self._proxy = proxy

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        await self._tokens.aclose()

    async def start(self, username: str) -> AuthSession:
        """申请设备码并登记 pending；校验通过前不让前端导航。

        GitHub 对直连经常「TCP 通了但首包不回」（`ReadTimeout`），一次失败就
        把 500 甩给界面会让用户以为功能坏了；这里对**链路错误**重试几次，
        业务错误（非 200 / 响应残缺）仍立即失败。

        同一用户已有未过期的 pending 时**复用它**：重新申请会换一个新
        device_code，用户按界面上旧码在 GitHub 授权就永远不会被轮询到。
        """
        existing = self.store.find_for(username)
        if existing is not None:
            state, reservation = existing
            return _session(state, reservation.payload)
        response = await self._request_device_code()
        if response.status_code != 200:
            raise UpstreamProtocolViolation("GitHub device code request rejected")
        body = _json_body(response)
        if body is None:
            raise UpstreamProtocolViolation("GitHub device code response is not JSON")
        device_code = text_field(body, "device_code")
        user_code = text_field(body, "user_code")
        verification_uri = text_field(body, "verification_uri")
        if not device_code or not user_code or not verification_uri:
            raise UpstreamProtocolViolation("GitHub device code response incomplete")
        raw_interval = body.get("interval")
        interval = (raw_interval if isinstance(raw_interval, int)
                    and not isinstance(raw_interval, bool) and raw_interval > 0 else 5)
        payload = _Pending(device_code=device_code, interval=interval,
                           user_code=user_code, verification_uri=verification_uri)
        state = self.store.begin(username, payload)
        return _session(state, payload)

    async def _request_device_code(self) -> httpx.Response:
        """申请设备码，链路错误重试（最后一轮的异常照常抛给调用方）。"""
        for attempt in range(DEVICE_CODE_ATTEMPTS):  # pragma: no branch
            try:
                return await self._http.post(
                    f"{GITHUB_LOGIN}{EP_DEVICE_CODE}",
                    data={"client_id": self.client_id, "scope": SCOPE},
                    headers={"Accept": "application/json"})
            except httpx.TransportError:
                if attempt + 1 >= DEVICE_CODE_ATTEMPTS:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover - 循环必返回或抛出

    async def poll(self, auth_state: str, username: str) -> AuthResult | None:
        """返回 None 表示仍在等授权；成功后 state 被消费。"""
        payload = self.store.payload(auth_state, username)
        if payload is None:
            raise UpstreamProtocolViolation("unknown or consumed auth state")
        try:
            response = await self._http.post(
                f"{GITHUB_LOGIN}{EP_ACCESS_TOKEN}",
                data={"client_id": self.client_id, "device_code": payload.device_code,
                      "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
                headers={"Accept": "application/json"})
        except httpx.TransportError as error:
            # 直连 GitHub 常出现「连上了但首包不回」。单次读超时不是登录失败，
            # 但连续失败说明链路真断了：到上限才报错，别让界面无限转圈。
            payload.failures += 1
            if payload.failures < MAX_CONSECUTIVE_FAILURES:
                return None
            raise UpstreamProtocolViolation(
                f"GitHub device login unreachable after {payload.failures} attempts: "
                f"{type(error).__name__}") from error
        payload.failures = 0
        # 上游默认回表单编码；只有显式要 JSON 且解析出非对象才算协议损坏。
        # 表单编码 / 空 body = 用户还没授权，按「在等」处理（不能让前端看到
        # 一条「响应格式异常」，那会把「点一下授权」误报成故障）。
        body = _json_body(response)
        if body is None:
            return None                          # 还没授权（表单编码 / 空 body）
        error = text_field(body, "error")
        if error in PENDING_ERRORS:
            # 上游要求降频：把 interval 拉长（封顶 MAX_INTERVAL），仍算「在等」
            payload.interval = min(payload.interval + 5, MAX_INTERVAL)
            return None
        if error:
            # expired_token / access_denied / 配置错误：登录已结束，别让前端
            # 一直转圈——消费掉 reservation 并显式报错。
            self.store.cancel(auth_state, username)
            raise UpstreamProtocolViolation(f"GitHub device login ended: {error}")
        github_token = text_field(body, "access_token")
        if not github_token:
            return None                          # 用户还没完成授权
        try:
            credential = await self._tokens.exchange(github_token)
        except UpstreamHTTPError as error:
            # GitHub 授权成功 ≠ Copilot 可用：免费档 / 未开通 Copilot 的账号
            # 换短期 token 会被 403 拒（文案是 GitHub 的「scraping」提示）。
            # 必须消费掉会话并给出可行动的原因，否则前端只能看到 500。
            self.store.cancel(auth_state, username)
            raise UpstreamProtocolViolation(
                "GitHub 授权成功，但换取 Copilot token 被拒"
                f"（HTTP {error.status}）：该账号可能未开通 GitHub Copilot。",
                public="GitHub 授权成功，但该账号无法换取 Copilot token"
                       "（可能未开通 GitHub Copilot）。") from error
        credential.username = await self._fetch_login(github_token) or ""
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.username or "GitHub Copilot")

    async def _fetch_login(self, github_token: str) -> str:
        """尽力补 GitHub 用户名（合并键与昵称）：读不到不算登录失败。"""
        try:
            response = await self._http.get(
                "https://api.github.com/user",
                headers={"Authorization": f"Bearer {github_token}",
                         "Accept": "application/json"})
        except httpx.TransportError:
            return ""
        if response.status_code != 200 or not _is_json(response):
            return ""
        body = response.json()
        return text_field(body, "login") if isinstance(body, dict) else ""


def _json_body(response: httpx.Response) -> dict | None:
    """响应体 → JSON 对象；非 JSON 视为「还没授权」（返回 None）。

    JSON 解析成功但不是对象属于协议损坏，必须显式失败。
    """
    if not _is_json(response):
        return None
    payload = response.json()
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation("GitHub response is not an object")
    return payload


def _is_json(response: httpx.Response) -> bool:
    """GitHub 的 token 端点默认回表单编码；只有显式要 JSON 时才可解析。

    这里用 Content-Type 判而不是直接 `response.json()`：上游把错误也回成
    `application/x-www-form-urlencoded` 时，硬解析会抛 ValueError 把「用户还
    没授权」错报成协议损坏。
    """
    return "json" in response.headers.get("content-type", "").lower()


__all__ = ["AUTH_STATE_TTL_SECONDS", "CopilotOAuth", "DEFAULT_CLIENT_ID"]