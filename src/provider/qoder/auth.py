"""Qoder 设备码 PKCE 登录（poll 轨道）。

流程（PROPOSAL §2.3 / 逆向记录）：

1. 本地生成 PKCE `verifier/challenge(S256)` 与 `nonce`，拼出授权 URL
   `{website}/device/selectAccounts?...`，用户浏览器授权；
2. 后端轮询 `GET {openapi}/api/v1/deviceToken/poll?nonce=&verifier=&challenge_method=S256`
   —— HTTP 404/202 = **等待授权**（不是错误）；
3. 拿到 token 后尽力 `GET {openapi}/api/v1/userinfo` 补 uid/昵称/组织，
   归一成凭证返回。

state 归属与消费语义（对齐 CodeBuddy，AGENTS.md）：reservation 是**本地**
随机串，只有发起登录的那个 username 能轮询；取消或成功消费后不可重放；TTL 到期
自动清理。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from ...provider.auth_state import AuthStateStore as AuthStateStoreBase
from ...provider.base import AuthFlow, AuthResult, AuthSession
from ...provider.proxy import build_client
from .credential import QoderCredential, credential_from_device
from .events import (
    CLIENT_UA,
    DEFAULT_REALM,
    EP_DEVICE_POLL,
    EP_USERINFO,
    REALM_CONFIGS,
    UpstreamProtocolViolation,
    detect_realm_from_domain,
    get_realm_config,
)

logger = logging.getLogger(__name__)

AUTH_STATE_TTL_SECONDS = 600
# 设备授权接口用 404/202 表示「用户还没完成授权」，不是错误（实测）
PENDING_STATUS = (202, 404)
CHALLENGE_METHOD = "S256"
_PKCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"


def machine_id_for(realm: str) -> str:
    """本机在官方客户端里的 machine_id（优先读官方落盘，缺则生成）。

    与官方客户端共用同一个设备标识能显著降低风控概率；读不到时返回一个
    **进程级常量**（按平台模块生成一次），而不是每次登录换一个随机值。
    """
    config = get_realm_config(realm)
    home = os.path.expanduser("~")
    candidates = [os.path.join(home, config.domain, ".auth", "machine_id"),
                  os.path.join(home, f".{config.domain}", ".auth", "machine_id")]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError:
            continue
        if value:
            return value
    return _fallback_machine_id()


def _fallback_machine_id() -> str:
    """读不到官方 machine_id 时的稳定回落（同一进程内一致）。"""
    cached = getattr(_fallback_machine_id, "_cached", "")
    if cached:
        return cached
    seed = f"{uuid.getnode()}:{os.getpid()}:qoder-machine"
    # usedforsecurity=False：这里只是复刻官方客户端的设备指纹派生，不是
    # 本服务的安全机制（该值随进程变化且不含密钥）。
    digest = hashlib.md5(seed.encode("utf-8"), usedforsecurity=False).hexdigest()
    # 官方客户端的 machine_id 是带横线 UUID 形态（issue #3：无横线 32 位 hex
    # 会被授权页判「参数无效」），回落值也拼成同形态。
    value = "-".join((digest[:8], digest[8:12], digest[12:16],
                      digest[16:20], digest[20:]))
    _fallback_machine_id._cached = value  # type: ignore[attr-defined]
    return value


def pkce_pair(verifier: str | None = None) -> tuple[str, str]:
    """RFC 7636 S256：`(verifier, challenge)`，challenge 为 BASE64URL(SHA256)。"""
    if verifier is None:
        verifier = "".join(
            _PKCE_ALPHABET[byte % len(_PKCE_ALPHABET)] for byte in os.urandom(64))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def build_auth_url(realm: str, *, challenge: str, nonce: str,
                   machine_id: str) -> str:
    """按区域拼授权 URL（参数集差异见 events.RealmConfig 的 send_* 开关）。

    注：当前所有区域 `send_redirect_uri` 均为 False——官方客户端（CN CLI 1.1.32
    / 国际桌面端）的授权链接都不带 redirect_uri（issue #3 取证）；开关保留供
    上游参数变化时快速恢复（分支由 test_auth_url_redirect_uri_switch 覆盖）。
    """
    config = get_realm_config(realm)
    query = {"challenge": challenge, "challenge_method": CHALLENGE_METHOD,
             "nonce": nonce}
    if config.send_redirect_uri:
        query["redirect_uri"] = config.redirect_uri
    if config.send_client_id:
        query["client_id"] = config.client_id
        query["machine_id"] = machine_id
    return f"{config.website}/device/selectAccounts?{urlencode(query)}"


@dataclass
class _Reservation:
    """本渠道载荷：PKCE verifier + 设备码 nonce + 组织/机器标识 + 区域主机。"""

    verifier: str
    nonce: str
    realm: str
    machine_id: str
    openapi: str = ""
    website: str = ""

    def __post_init__(self) -> None:
        # 旧式构造（未传主机）按区域配置补齐，避免 polling 时拿到空主机。
        config = get_realm_config(self.realm)
        self.openapi = (self.openapi or config.openapi).rstrip("/")
        self.website = (self.website or config.website).rstrip("/")


class AuthStateStore(AuthStateStoreBase[_Reservation]):
    """state 的归属校验、消费与过期清理（与 CodeBuddy 同语义，不同存储载荷）。"""

    def __init__(self, ttl_seconds: int = AUTH_STATE_TTL_SECONDS) -> None:
        super().__init__(ttl_seconds)

    def begin(self, username: str, *, verifier: str, nonce: str, realm: str,
              machine_id: str, openapi: str = "", website: str = "",
              now: int | None = None) -> str:
        return super().begin(username, _Reservation(
            verifier=verifier, nonce=nonce, realm=realm,
            machine_id=machine_id, openapi=openapi, website=website), now)

    def reservation(self, auth_state: str, username: str,
                    now: int | None = None) -> _Reservation | None:
        return self.payload(auth_state, username, now)


def resolve_realm(value: str | None) -> str | None:
    """`realm` 名或域名 → 区域名；空值返回 None（用实例默认区域）。

    管理台既能传 `realm=intl`，也能直接传粘贴凭证里的 `domain=qoder.sh`：
    区域判定不再只由部署配置的 openapi 主机反推。
    """
    text = str(value or "").strip()
    if not text:
        return None
    if text in REALM_CONFIGS:
        return text
    return detect_realm_from_domain(text)


class QoderOAuth:
    """设备码 PKCE 登录（poll 轨道）。

    `realm` 决定默认的 openapi / website；`client` 可注入（测试与 MockTransport）。
    默认区域由主线程按 `QODER_API_ENDPOINT` 推导，一个实例服务一个区域；但
    **发起登录时可用 `start(realm=...)` 覆盖**：国际版账号在国内配置的部署上
    也要能登录（区域由用户选的登录页/粘贴凭证的 domain 决定，不由部署 host
    唯一决定）。每次 `start` 都把实际使用的 openapi/website 记进 reservation，
    `poll` 照 reservation 打，避免同一实例的并发登录互相串区域。
    """

    def __init__(
        self,
        realm: str = DEFAULT_REALM,
        *,
        client: httpx.AsyncClient | None = None,
        store: AuthStateStore | None = None,
        machine_id: str | None = None,
        openapi: str | None = None,
        website: str | None = None,
        ttl_seconds: int = AUTH_STATE_TTL_SECONDS,
        now: Any | None = None,
        proxy: str | None = None,
    ) -> None:
        self.realm = realm
        config = get_realm_config(realm)
        self.openapi = (openapi or config.openapi).rstrip("/")
        self.website = (website or config.website).rstrip("/")
        self.store = (store if store is not None
                      else AuthStateStore(ttl_seconds=ttl_seconds))
        self._machine_id = machine_id
        self._client = client
        self._now = now or (lambda: int(time.time()))
        self._proxy = proxy

    @property
    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_client(timeout=httpx.Timeout(30.0), proxy=self._proxy)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _machine(self) -> str:
        return self._machine_id or machine_id_for(self.realm)

    def _target(self, realm: str | None) -> tuple[str, str, str]:
        """`(realm, openapi, website)`：本次登录实际要打的主机。

        显式 `realm` 优先（也接受 `domain`，如 `qoder.sh` → intl），其次实例
        默认区域。实例构造时传入的 `openapi` / `website` 只覆盖**默认区域**
        （测试/私有部署注入点），覆盖区域仍走区域配置——否则 intl 登录会被实例
        上的国内主机拖回国。
        """
        chosen = resolve_realm(realm) or self.realm
        if chosen == self.realm:
            return chosen, self.openapi, self.website
        config = get_realm_config(chosen)
        return chosen, config.openapi.rstrip("/"), config.website.rstrip("/")

    async def start(self, username: str, *, realm: str | None = None,
                    force_login: bool = False) -> AuthSession:
        """生成 PKCE 与授权 URL 并登记 state（不触达上游，纯本地构造）。

        `realm`：本次登录的区域（`cn` / `intl`），缺省用实例默认区域。
        `force_login`：与其它渠道同签名，Qoder 无上游会话概念，忽略。
        """
        del force_login                                     # 仅接口对齐
        realm, _openapi, _website = self._target(realm)
        verifier, challenge = pkce_pair()
        config = get_realm_config(realm)
        nonce = str(uuid.uuid4()) if config.nonce_dashed else uuid.uuid4().hex
        machine_id = self._machine()
        auth_url = build_auth_url(realm, challenge=challenge, nonce=nonce,
                                  machine_id=machine_id)
        realm, openapi, website = self._target(realm)
        reservation = self.store.begin(username, verifier=verifier, nonce=nonce,
                                       realm=realm, machine_id=machine_id,
                                       openapi=openapi, website=website)
        return AuthSession(flow=AuthFlow.POLL, state=reservation, auth_url=auth_url,
                           interval=5, callback_url=None)

    async def poll(self, auth_state: str, username: str) -> AuthResult | None:
        """返回 None 表示仍在等待授权；成功后 state 被消费。"""
        reservation = self.store.reservation(auth_state, username)
        if reservation is None:
            raise UpstreamProtocolViolation("unknown or consumed auth state")
        data = await self._fetch_device_token(reservation)
        if data is None:
            return None                                    # 用户还没完成授权
        userinfo = await self._fetch_userinfo(
            credential_from_device(data, realm=reservation.realm), reservation)
        credential = credential_from_device(data, realm=reservation.realm,
                                            userinfo=userinfo)
        if not credential.access_token:
            raise UpstreamProtocolViolation("device token response missing token")
        # uid 拿不到时用 device token 前 16 位占位：随机值会让同一账号每次登录
        # 变成不同设备（COSY 机器码漂移 → 风控），前缀至少对同一 token 稳定。
        if not credential.uid:
            credential.uid = credential.access_token[:16]
        if not self.store.consume(auth_state, username):
            raise UpstreamProtocolViolation("auth state was consumed concurrently")
        return AuthResult(credential_data=credential.to_dict(),
                          nickname=credential.nickname)

    async def _fetch_device_token(self, reservation: _Reservation,
                                  ) -> dict[str, Any] | None:
        response = await self._http.get(
            f"{reservation.openapi}{EP_DEVICE_POLL}",
            params={"nonce": reservation.nonce, "verifier": reservation.verifier,
                    "challenge_method": CHALLENGE_METHOD},
            headers={"Accept": "application/json", "User-Agent": CLIENT_UA})
        if response.status_code in PENDING_STATUS:
            return None
        if response.status_code != 200:
            # 内部文案带上游正文片段仅供日志；对外只给受控 status。
            logger.info("Qoder device poll HTTP %s: %r", response.status_code,
                        response.content[:160])
            raise UpstreamProtocolViolation(
                f"device poll http {response.status_code}",
                public=f"device poll failed with http {response.status_code}")
        body = _json_object(response, "device poll")
        token = body.get("token") or body.get("device_token")
        if not isinstance(token, str) or not token.strip():
            return None                                    # 授权完成但 token 未就绪
        return body

    async def _fetch_userinfo(self, credential: QoderCredential,
                              reservation: _Reservation | None = None,
                              ) -> dict[str, Any]:
        """尽力补身份：失败只记日志（uid 缺失已由 poll 兜底）。"""
        if not credential.access_token:
            return {}
        openapi = reservation.openapi if reservation is not None else self.openapi
        try:
            response = await self._http.get(
                f"{openapi}{EP_USERINFO}",
                headers={"Accept": "application/json", "User-Agent": CLIENT_UA,
                         "Authorization": f"Bearer {credential.access_token}"})
        except httpx.HTTPError as error:
            logger.warning("Qoder userinfo 拉取失败: %s", error)
            return {}
        if response.status_code != 200:
            logger.warning("Qoder userinfo HTTP %s", response.status_code)
            return {}
        body = _json_object(response, "userinfo")
        return body


def _json_object(response: httpx.Response, what: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as error:
        raise UpstreamProtocolViolation(f"{what} response is not JSON") from error
    if not isinstance(data, dict):
        raise UpstreamProtocolViolation(f"{what} response is not an object")
    return data


# `sys` 仅在类型/平台分支下使用；显式声明以免 ruff 误删（见 machine_id_for）。
