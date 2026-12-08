"""MiniMax Code 上游客户端：Anthropic Messages 流 + OAuth 刷新 + 额度 + 签到。

协议来源：官方开源桌面端 `MiniMax-AI/minimax-code`（MIT，TypeScript）里
`packages/{config,oauth-core,local-runtime,local-runtime-v2,tui}/src/**`。
所有常量都能在那个仓里逐行对上，改之前先回去核。

**两条主机族**（region 决定，配置写错在装配期就报错）：

* 聊天 / 模型：`{mavis_host}/mavis/api/v1/llm/v1`（cn `agent.minimax.cn`，
  en `agent.minimax.io`）。聊天是**标准 Anthropic Messages**，
  请求头除 `Authorization` 外还要 `X-Mavis-*` 三件套 + `anthropic-version`。
* 登录 / 刷新：`{oauth_host}/oauth2/{device/code,token,revoke}`（cn
  `account.minimax.cn`）。设备码 + **PKCE S256**。

**两条独立的签名体系**（都只在额度/签到这两条只读或轻写接口上）：

* matrix 族（`agent.minimaxi.com/matrix/api/v1/*`）：query 十项 +
  `yy` / `x-timestamp` / `x-signature` 三个 md5 头；
* open-platform 族（`www.minimaxi.com/v1/api/openplatform/coding_plan/remains`）：
  只需 `X-Group-Id`，无签名头。

签到走 public gateway 族（`agent.minimaxi.com/minimax-cloud/api/v1/signin/*`），
与 matrix 同签名头、同十项 query。

三条纪律：

1. **不 import `provider/generic` 的 client**，只复用它的协议翻译
   （`anthropic_body` / `AnthropicStreamParser`）——端点、鉴权、头族都是本渠道
   私有的，共用 client 会让两边的头族互相污染。
2. **`stream: true` 无条件**：上游桌面端只走流式，非流式由引擎聚合。
3. **额度可缺失**：拿不到 `account_id` / groupId 时返回 `probe_failed=True`，
   绝不返回 `total=None`（会被判成「已耗尽」）。
"""

from __future__ import annotations

import hashlib
import sys
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from ...engine.sse import iter_frames
from .. import base
from ..base import (
    CheckinResult,
    Event,
    Model,
    Quota,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
)
from ..generic.protocol import ANTHROPIC_VERSION, AnthropicStreamParser, anthropic_body
from ..http_json import parse_json_object
from ..lazy_clients import LazyClients
from . import events as mm_events
from .credential import (
    DEFAULT_REGION,
    MiniMaxCodeCredential,
    credential_from_token,
)

#: 聊天 / 模型族（region → 主机）。
MAVIS_HOSTS: dict[str, str] = {
    "cn": "https://agent.minimax.cn",
    "en": "https://agent.minimax.io",
}
#: 登录 / 刷新族。
OAUTH_HOSTS: dict[str, str] = {
    "cn": "https://account.minimax.cn",
    "en": "https://account.minimax.io",
}
#: matrix 族（账号信息 / 会员 / 额度兜底）。
MATRIX_HOSTS: dict[str, str] = {
    "cn": "https://agent.minimaxi.com",
    "en": "https://agent.minimax.io",
}
#: open-platform 族（`coding_plan/remains`）。
OPEN_PLATFORM_HOSTS: dict[str, str] = {
    "cn": "https://www.minimaxi.com",
    "en": "https://platform.minimax.io",
}
#: public gateway 族（签到）。
PUBLIC_GATEWAY_HOSTS: dict[str, str] = {
    "cn": "https://agent.minimaxi.com",
    "en": "https://agent.minimax.io",
}

#: 聊天根：`{host}/mavis/api/v1/llm/v1` + `/messages`（Anthropic 形状）。
MAVIS_ROOT = "/mavis/api/v1/llm/v1"
EP_MESSAGES = "/messages"

#: OAuth 端点（相对 oauth host）。
EP_DEVICE_CODE = "/oauth2/device/code"
EP_TOKEN = "/oauth2/token"

#: matrix / open-platform / gateway 端点。
EP_USER_EXTRA = "/matrix/api/v1/user/get_user_extra_info"
EP_MEMBERSHIP = "/matrix/api/v1/commerce/get_membership_info"
EP_USER_INFO = "/v1/api/user/info"
EP_REMAINS = "/v1/api/openplatform/coding_plan/remains"
EP_SIGNIN_STATUS = "/minimax-cloud/api/v1/signin/status"
EP_SIGNIN_CLAIM = "/minimax-cloud/api/v1/signin/claim"

#: 官方桌面端公开的 OAuth 客户端参数（MIT 仓 `packages/oauth-core/src/contracts.ts`）。
OAUTH_CLIENT_ID = "mcode-public"
OAUTH_SCOPE = "agent.default"
OAUTH_AUDIENCE = "agent-backend"

#: 桌面端 UA：聊天与只读接口都用它（官方 `MANAGED_PROVIDER_USER_AGENT`）。
USER_AGENT = "MiniMaxAgent"

#: gateway query 里的 `desktop_version`（上游取桌面端 `appVersion`）。
#: 只参与归因、不参与鉴权；与 `version_code=22201` 同一代客户端。
DESKTOP_VERSION = "2.2.1"

#: 客户端归属头里的两段字面量（官方 `public-gateway.ts` 自称 wire-protocol
#: 常量，非凭证）。改动需要上游协同发布，故原样保留。
_SIGNATURE_PREFIX = "I*7Cf%WZ#S&%1RlZJ&C2"
_SIGNATURE_SUFFIX = "ooui"

#: 刷新失败时判「需重新登录」的标记（官方 `NEED_LOGIN_ERROR_CODE` 与 401）。
RELOGIN_MARKERS = ("invalid_grant", "invalid_token", "unauthorized")

#: 静态模型表。上游**没有公开**的 `/models` 端点（官方桌面端用随包内置目录），
#: 故这里给一份保守表；`MINIMAX_CODE_MODELS` 配置可整体覆盖。
STATIC_MODELS: tuple[tuple[str, str, int, int], ...] = (
    ("MiniMax-M4", "MiniMax M4", 512_000, 131_072),
    ("MiniMax-M3.1-Flash", "MiniMax M3.1 Flash", 512_000, 131_072),
    ("MiniMax-M3", "MiniMax M3", 512_000, 131_072),
    ("MiniMax-M2.7", "MiniMax M2.7", 196_608, 65_536),
    ("MiniMax-M2.7-highspeed", "MiniMax M2.7 Highspeed", 196_608, 65_536),
)

#: 签到结果里「今天已签」的业务码（官方 `SigninClaimResult.AlreadyClaimed = 2`）。
_SIGNIN_ALREADY = 2


class UpstreamHTTPError(base.UpstreamHTTPError):
    """上游非 2xx；kind() 走本渠道的状态码规则。"""

    classify_status = staticmethod(mm_events.classify_status)


def mavis_host(region: str) -> str:
    return MAVIS_HOSTS[region if region in MAVIS_HOSTS else DEFAULT_REGION]


def oauth_host(region: str) -> str:
    return OAUTH_HOSTS[region if region in OAUTH_HOSTS else DEFAULT_REGION]


def _md5(value: str) -> str:
    # 上游签名算法规定用 MD5，且它不承担任何安全职责（真正的授权是
    # `Authorization`），故显式声明 `usedforsecurity=False`。
    return hashlib.md5(value.encode("utf-8"), usedforsecurity=False).hexdigest()


def _attribution_headers(signature_body: str, yy_body: str, now_ms: int,
                         path_with_search: str) -> dict[str, str]:
    """客户端归属头（`yy` / `x-timestamp` / `x-signature`）。

    官方注释明确这不是凭证、也不是安全边界（真正的授权是同一请求上的
    `Authorization`），故照抄常量而不是自造。

    两处易错细节，都按上游逐字对齐：

    * `yy` 里的 `pathname?query` 要过 `encodeURIComponent`（Python 侧等价
      `quote(..., safe="")`）——不编码时服务端重算的摘要对不上，即使 token
      有效也一律 401；
    * GET 请求的 `yy` 用 `{}` 占位、`x-signature` 用空串（上游
      `input.body ?? '{}'` 与 `input.body ?? ''` 是两条不同的默认值）。
    """
    second = now_ms // 1000
    encoded = quote(path_with_search, safe="")
    return {
        "yy": _md5(f"{encoded}_{yy_body}{_md5(str(now_ms))}{_SIGNATURE_SUFFIX}"),
        "x-timestamp": str(second),
        "x-signature": _md5(f"{second}{_SIGNATURE_PREFIX}{signature_body}"),
    }


def _os_name() -> str:
    """上游取 `process.platform`；映射成同一套取值。"""
    if sys.platform.startswith("win"):
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def _tail_query(region: str, user_id: str, now_ms: int) -> dict[str, str]:
    """两族共享的尾部项（时区 / 语言 / 设备 / 账号）。

    **键顺序参与签名**：`yy` 摘的是 `pathname?query` 原文，参数换序就与服务端
    重算的值对不上（即使 token 有效也一律 401）。故这里严格按上游对象字面量的
    书写顺序拼，不要重排。
    """
    language = "zh" if region == "cn" else "en"
    offset = -time.timezone if not time.daylight else -time.altzone
    return {
        "unix": str(now_ms),
        "timezone_offset": str(offset),
        "sys_language": language,
        "lang": language,
        "device_id": "0",
        "os_name": _os_name(),
        "browser_name": "mcode",
        "user_id": user_id or "0",
        "client": "mcode",
    }


def _matrix_query(region: str, user_id: str, now_ms: int) -> dict[str, str]:
    """matrix 族 query（官方 `tui/src/account/matrix-account-client.ts::buildUrl`）。

    与 gateway 族**不同**：`device_platform=mcode`，且没有 `is_desktop` /
    `desktop_version`。两族混用一套参数会让签名与服务端重算的值错开。
    """
    return {"device_platform": "mcode", "biz_id": "3", "app_id": "3001",
            "version_code": "22201", **_tail_query(region, user_id, now_ms)}


def _gateway_query(region: str, user_id: str, now_ms: int) -> dict[str, str]:
    """public gateway（签到）族 query（官方 `tui/src/runtime/public-gateway.ts`）。

    比 matrix 多 `device_platform=web` / `is_desktop=1` / `desktop_version`。
    """
    return {"device_platform": "web", "biz_id": "3", "app_id": "3001",
            "version_code": "22201", "is_desktop": "1",
            "desktop_version": DESKTOP_VERSION,
            **_tail_query(region, user_id, now_ms)}


def chat_headers(credential: MiniMaxCodeCredential, session_id: str = "",
                 agent_id: str = "main") -> dict[str, str]:
    """聊天请求头：Bearer + Anthropic 版本 + `X-Mavis-*` 三件套。

    官方 `model-resolver-helpers.ts::buildLocalProviderHeaders` 的 managed 分支
    就是这几条；缺 `X-Mavis-Agent-Id` 时上游仍回 200，但会话归因错乱。
    """
    offset = -time.timezone if not time.daylight else -time.altzone
    headers = {
        "Authorization": f"Bearer {credential.access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": USER_AGENT,
        "anthropic-version": ANTHROPIC_VERSION,
        "X-Mavis-Agent-Id": agent_id,
        "X-Mavis-Timezone-Offset": str(offset),
    }
    if session_id:
        headers["X-Mavis-Session-Id"] = session_id
    return headers


def oauth_headers() -> dict[str, str]:
    """OAuth 表单请求头。"""
    return {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }


class MiniMaxCodeClient(LazyClients):
    """上游 HTTP 客户端；三族主机由 region 决定，可显式覆盖（测试/灰度）。"""

    def __init__(
        self,
        *,
        region: str = DEFAULT_REGION,
        mavis: str | None = None,
        oauth: str | None = None,
        matrix: str | None = None,
        open_platform: str | None = None,
        gateway: str | None = None,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        now_ms: Any | None = None,
    ) -> None:
        self.region = region if region in MAVIS_HOSTS else DEFAULT_REGION
        self.mavis = (mavis or mavis_host(self.region)).rstrip("/")
        self.oauth = (oauth or oauth_host(self.region)).rstrip("/")
        self.matrix = (matrix or MATRIX_HOSTS.get(
            self.region, MATRIX_HOSTS[DEFAULT_REGION])).rstrip("/")
        self.open_platform = (open_platform or OPEN_PLATFORM_HOSTS.get(
            self.region, OPEN_PLATFORM_HOSTS[DEFAULT_REGION])).rstrip("/")
        self.gateway = (gateway or PUBLIC_GATEWAY_HOSTS.get(
            self.region, PUBLIC_GATEWAY_HOSTS[DEFAULT_REGION])).rstrip("/")
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))

    # -------------------------------------------------------- 凭证生命周期

    async def refresh(self, credential: MiniMaxCodeCredential) -> MiniMaxCodeCredential:
        """refresh_token → 新 token 对；废票抛 `UpstreamReloginRequired`。

        上游**可能轮转** refresh_token，故整份返回新凭证由调用方落库。
        """
        response = await self._short.post(
            f"{self.oauth}{EP_TOKEN}",
            data={
                "grant_type": "refresh_token",
                "refresh_token": credential.refresh_token,
                "client_id": OAUTH_CLIENT_ID,
                "scope": OAUTH_SCOPE,
                "audience": OAUTH_AUDIENCE,
            },
            headers=oauth_headers(),
        )
        body = await base.read_body_bounded(response)
        if response.status_code >= 400:
            text = body.decode("utf-8", errors="replace").lower()
            if response.status_code in (400, 401, 403) and any(
                    marker in text for marker in RELOGIN_MARKERS):
                raise UpstreamReloginRequired("refresh token 已作废，需重新登录")
            raise UpstreamHTTPError(response.status_code, body,
                                    **base.retry_hints(response.headers))
        data = parse_json_object(body, what=EP_TOKEN)
        access_token = _text(data.get("access_token"))
        if not access_token:
            raise UpstreamProtocolViolation("refresh response missing access_token")
        return credential_from_token(data, access_token, old=credential)

    # ---------------------------------------------------------------- 聊天

    async def stream_chat(self, credential: MiniMaxCodeCredential,
                          payload: dict[str, Any], model: str,
                          session_id: str = "") -> AsyncIterator[Event]:
        """POST `{mavis}/messages` 并逐帧产出中立事件。"""
        body = anthropic_body(payload, model)
        parser = AnthropicStreamParser()
        async with self._stream.stream(
            "POST", f"{self.mavis}{MAVIS_ROOT}{EP_MESSAGES}",
            json=body, headers=chat_headers(credential, session_id),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in parser.parse(frame):
                    yield event

    # ---------------------------------------------------------------- 模型

    async def fetch_models(self, credential: MiniMaxCodeCredential,
                           static: tuple[tuple[str, str, int, int], ...] | None = None
                           ) -> list[Model]:
        """静态模型表：上游无公开 `/models`，只做一次可选探活校验。

        探活失败**不抛**：凭证能不能聊天由后续请求决定，模型表不该因为
        一次 GET 抖动就空掉（与本仓其它渠道「拿不到就抛、由上层兜底」相反，
        因为这里根本没有接口可兜）。
        """
        table = static if static is not None else STATIC_MODELS
        return [
            Model(id=model_id, name=name,
                  max_input_tokens=ctx, max_output_tokens=out,
                  supports_images=True, supports_tool_call=True,
                  supports_reasoning=True)
            for model_id, name, ctx, out in table
        ]

    # ---------------------------------------------------------------- 额度

    async def probe_quota(self, credential: MiniMaxCodeCredential) -> Quota:
        """订阅额度：`coding_plan/remains`（需 account_id + groupId 两跳）。

        任何一跳缺失/失败都返回 `probe_failed=True`——**绝不**返回
        `total=None`（会被健康度判成「已耗尽」，整条渠道停摆）。
        """
        now_ms = self._now_ms()
        try:
            account_id = credential.account_id or await self._user_id(
                credential, now_ms)
            if not account_id:
                return Quota(probe_failed=True, probed_at=int(time.time()))
            group_id = await self._group_id(credential, account_id, now_ms)
            if not group_id:
                return Quota(probe_failed=True, probed_at=int(time.time()))
            body = await self._remains(credential, group_id, now_ms)
        except (UpstreamHTTPError, UpstreamProtocolViolation, httpx.HTTPError):
            return Quota(probe_failed=True, probed_at=int(time.time()))
        return _quota_from_remains(body)

    async def user_id(self, credential: MiniMaxCodeCredential) -> str:
        """公开的账号 id 查询（登录后补身份、额度两跳共用）。"""
        return await self._user_id(credential, self._now_ms())

    async def _user_id(self, credential: MiniMaxCodeCredential, now_ms: int) -> str:
        """`GET /v1/api/user/info` → realUserID（缺失返回空串）。"""
        query = _matrix_query(self.region, "", now_ms)
        response = await self._short.get(
            f"{self.matrix}{EP_USER_INFO}",
            params=query,
            headers=self._signed_headers(
                credential, "", _path_with_query(EP_USER_INFO, query), now_ms,
                is_get=True),
        )
        if response.status_code >= 400:
            return ""
        data = _json_or_empty(response)
        return _text(data.get("real_user_id")) or _text(data.get("user_id"))

    async def _group_id(self, credential: MiniMaxCodeCredential, user_id: str,
                        now_ms: int) -> str:
        """个人 workspace → 会员信息 → groupId（两跳）。"""
        extra = await self._matrix_post(credential, EP_USER_EXTRA, {}, user_id, now_ms)
        workspace_id = _personal_workspace_id(extra)
        if not workspace_id:
            return ""
        membership = await self._matrix_post(
            credential, EP_MEMBERSHIP, {"workspace_id": workspace_id}, user_id, now_ms)
        return _group_id_from(membership) or _group_id_from(extra)

    async def _matrix_post(self, credential: MiniMaxCodeCredential, path: str,
                           payload: dict[str, Any], user_id: str,
                           now_ms: int) -> dict[str, Any]:
        body = _json_dumps(payload)
        query = _matrix_query(self.region, user_id, now_ms)
        response = await self._short.post(
            f"{self.matrix}{path}",
            params=query,
            content=body,
            headers=self._signed_headers(
                credential, body, _path_with_query(path, query), now_ms),
        )
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response))
        return _json_or_empty(response)

    async def _remains(self, credential: MiniMaxCodeCredential, group_id: str,
                       now_ms: int) -> dict[str, Any]:
        response = await self._short.get(
            f"{self.open_platform}{EP_REMAINS}",
            params={"business": "Agent", "device_platform": "desktop"},
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {credential.access_token}",
                "User-Agent": USER_AGENT,
                "X-Group-Id": group_id,
            },
        )
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response))
        return _json_or_empty(response)

    # ---------------------------------------------------------------- 签到

    async def checkin_status(self, credential: MiniMaxCodeCredential) -> dict[str, Any]:
        """`GET signin/status` → 原始 panel（含 `days[]` 与今日状态）。"""
        now_ms = self._now_ms()
        user_id = credential.account_id or ""
        body = await self._gateway_request(credential, EP_SIGNIN_STATUS, "GET",
                                           {}, user_id, now_ms)
        panel = body.get("data")
        return panel if isinstance(panel, dict) else {}

    async def checkin(self, credential: MiniMaxCodeCredential) -> CheckinResult:
        """`POST signin/claim` → 签到结果（今天已签不算失败）。"""
        now_ms = self._now_ms()
        user_id = credential.account_id or ""
        body = await self._gateway_request(credential, EP_SIGNIN_CLAIM, "POST",
                                           {}, user_id, now_ms)
        data = body.get("data")
        if not isinstance(data, dict):
            # 非 JSON / 缺 `data` 都不是「已签到」：绝不能把形状异常当成功，
            # 否则任务会按成功封账到当天，用户当天再也签不了。
            raise UpstreamProtocolViolation("signin claim response missing data")
        result = data.get("claim_result")
        points = data.get("points")
        credit = float(points) if isinstance(points, (int, float)) and not isinstance(
            points, bool) else None
        return CheckinResult(ok=True, credit=credit, code=result,
                             already_checked_in=result == _SIGNIN_ALREADY,
                             status=data or None)

    async def _gateway_request(self, credential: MiniMaxCodeCredential, path: str,
                               method: str, payload: dict[str, Any], user_id: str,
                               now_ms: int) -> dict[str, Any]:
        """public gateway 族：同 matrix 签名头，但 origin 与 query 覆盖不同。"""
        is_get = method == "GET"
        body = "" if is_get else _json_dumps(payload)
        query = _gateway_query(self.region, user_id, now_ms)
        response = await self._short.request(
            method, f"{self.gateway}{path}",
            params=query,
            content=body or None,
            headers=self._signed_headers(
                credential, body, _path_with_query(path, query), now_ms,
                is_get=is_get),
        )
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response))
        data = _json_or_empty(response)
        code = _business_code(data)
        if code not in (None, 0):
            raise UpstreamProtocolViolation(f"signin business error {code}")
        return data

    def _signed_headers(self, credential: MiniMaxCodeCredential, body: str,
                        path_with_query: str, now_ms: int, *,
                        is_get: bool = False) -> dict[str, str]:
        """matrix / gateway 族的签名头。

        `is_get` 决定两处上游默认值：GET 的 `yy` 用 `{}`、`x-signature` 用空串
        （官方 `input.body ?? '{}'` 与 `input.body ?? ''`）。GET 我们不发 body，
        若两边都按空串算，`yy` 摘要就会与服务端不一致。
        """
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credential.access_token}",
            "User-Agent": USER_AGENT,
        }
        headers.update(_attribution_headers(
            body, "{}" if is_get else body, now_ms, path_with_query))
        return headers


# ---------------------------------------------------------------- 纯函数工具


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _json_dumps(payload: dict[str, Any]) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _json_or_empty(response: Any) -> dict[str, Any]:
    """宽松读 JSON 对象：非 JSON / 非对象一律空字典（只读接口不因形状抖动失败）。"""
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _business_code(body: dict[str, Any]) -> int | None:
    """`base_resp.status_code` 或 `statusInfo.code`；缺失返回 None。"""
    for key in ("base_resp", "statusInfo"):
        inner = body.get(key)
        if isinstance(inner, dict):
            code = inner.get("status_code", inner.get("code"))
            if isinstance(code, int) and not isinstance(code, bool):
                return code
    return None


def _path_with_query(path: str, query: dict[str, str]) -> str:
    """签名用的 `pathname?query`（与真正发出去的 query 同源，同一份字典）。"""
    return f"{path}?{urlencode(query)}"


#: 上游 `workspace_type` 里「个人空间」的取值（官方
#: `subscription-quota/projection.ts::personalWorkspace` 判的是数字 `0`）。
_PERSONAL_WORKSPACE_TYPE = 0


def _personal_workspace_id(body: dict[str, Any]) -> str:
    """`get_user_extra_info` → 个人 workspace id。

    上游判据是 `workspace_type === 0`（数字），字段名是 `workspace_id`；
    为了容错额外接受 `personal` 文案与 `id` 别名，但**不**因为「只有一个
    workspace」就随便取——团队空间也可能只有一个，取错会把别人组的额度
    当成自己的。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, list):
        return ""
    for item in workspaces:
        if not isinstance(item, dict):
            continue
        kind = item.get("workspace_type", item.get("type"))
        if isinstance(kind, bool):
            continue
        personal = (kind == _PERSONAL_WORKSPACE_TYPE
                    or (isinstance(kind, str)
                        and kind.strip().lower() in ("0", "personal",
                                                     "personal_workspace")))
        if personal:
            return _text(item.get("workspace_id")) or _text(item.get("id"))
    return ""


def _group_id_from(body: dict[str, Any]) -> str:
    """从会员信息里取 groupId。

    上游（`subscription-quota/projection.ts::membership`）读的是
    `op_group_id`，且顶层与 `data` 都要看；`group_id` / `groupId` 是别处的
    口径，一并兼容。workspace 条目自带内嵌 `membership`，也要能取到。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    # 两个容器按构造都是 dict（`data` 非 dict 时回落成 `body` 本身），故不做
    # 类型判空分支——加一层 `if not isinstance(...): continue` 只会是死代码。
    for container in (data, body):
        for key in ("op_group_id", "opGroupId", "group_id", "groupId"):
            value = _text(container.get(key))
            if value:
                return value
        membership = container.get("membership")
        if isinstance(membership, dict):
            for key in ("op_group_id", "opGroupId", "group_id", "groupId"):
                value = _text(membership.get(key))
                if value:
                    return value
    return ""


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


#: `current_<kind>_status` 里表示「不限量」的取值（官方 `status === 3`）。
_QUOTA_UNLIMITED_STATUS = 3


def _window_percent(item: dict[str, Any], prefix: str) -> float | None:
    """一个额度窗口的剩余百分比（`None` = 该窗口没有可用口径）。

    上游口径（`tui/src/account/matrix-account-client.ts::readQuotaWindow`）：

    * `current_<kind>_status == 3` → 不限量（这里返回 100）；
    * 优先 `current_<kind>_remaining_percent`；
    * 老协议回落 `current_<kind>_usage_count / current_<kind>_total_count`
      ——**`usage_count` 在这套协议里表示「剩余量」**，与名字直觉相反。
    """
    status = _num(item.get(f"{prefix}_status"))
    if status == _QUOTA_UNLIMITED_STATUS:
        return 100.0
    explicit = _num(item.get(f"{prefix}_remaining_percent"))
    if explicit is not None:
        return min(100.0, max(0.0, explicit))
    total = _num(item.get(f"{prefix}_total_count"))
    remaining = _num(item.get(f"{prefix}_usage_count"))
    if total is None or total <= 0 or remaining is None:
        return None
    return min(100.0, max(0.0, remaining / total * 100.0))


def _quota_from_remains(body: dict[str, Any]) -> Quota:
    """`coding_plan/remains` → Quota（拿不到明确口径就判「未知」）。

    真实响应是 `model_remains[]`（官方 `projection.ts::projectQuotaWindows`
    与 `matrix-account-client.ts::fetchTokenPlanQuota`），每个模型条目里带
    `current_interval_*`（5 小时窗）与 `current_weekly_*`（周窗）两套**百分比**
    口径，不是 `windows[]` 的绝对数。上游只给百分比，故这里把百分比换算成
    一个 0-100 的额度刻度：`total=100`、`remaining=百分比`——引擎按比例判
    「快耗尽」，绝对值本身不可知也不该编。

    优先取 `model_name == "general"`（文本共享额度），没有才取第一条；纯
    `video` 条目不算文本额度。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    items = data.get("model_remains")
    if not isinstance(items, list):
        return Quota(probe_failed=True, probed_at=int(time.time()))
    rows = [item for item in items if isinstance(item, dict)]
    # 候选按「general 优先 → 非 video → 其余」排好，取第一个**真有可用窗口**
    # 的条目：形状抖动的行（如百分比给成 bool）不该把整条额度判成未知。
    ranked = [item for item in rows
              if _text(item.get("model_name")).lower() == "general"]
    ranked += [item for item in rows
               if item not in ranked
               and "video" not in _text(item.get("model_name")).lower()]
    general: dict[str, Any] | None = None
    windows: list[tuple[str, float]] = []
    for item in ranked:
        found: list[tuple[str, float]] = []
        for kind, prefix in (("5h", "current_interval"),
                             ("week", "current_weekly")):
            percent = _window_percent(item, prefix)
            if percent is not None:
                found.append((kind, percent))
        if found:
            general, windows = item, found
            break
    if general is None:
        return Quota(probe_failed=True, probed_at=int(time.time()))

    # 取最紧的那个窗口当整体额度：5h 与周窗同时存在时，先耗尽的是 5h。
    remaining = min(percent for _, percent in windows)
    cycle_end: int | None = None
    end_candidates = []
    for key in ("end_time", "weekly_end_time"):
        end = _num(general.get(key))
        if end is not None and end > 0:
            end_candidates.append(int(end))
    if end_candidates:
        cycle_end = min(end_candidates)

    packages = [{"name": name, "total": 100.0, "used": 100.0 - percent,
                 "end": cycle_end} for name, percent in windows]
    return Quota(remaining=remaining, total=100.0, cycle_end=cycle_end,
                 packages=packages, probed_at=int(time.time()))


__all__ = [
    "EP_DEVICE_CODE",
    "EP_MESSAGES",
    "EP_REMAINS",
    "EP_SIGNIN_CLAIM",
    "EP_SIGNIN_STATUS",
    "EP_TOKEN",
    "MAVIS_HOSTS",
    "MAVIS_ROOT",
    "OAUTH_AUDIENCE",
    "OAUTH_CLIENT_ID",
    "OAUTH_HOSTS",
    "OAUTH_SCOPE",
    "STATIC_MODELS",
    "USER_AGENT",
    "MiniMaxCodeClient",
    "UpstreamHTTPError",
    "chat_headers",
    "mavis_host",
    "oauth_headers",
    "oauth_host",
]
