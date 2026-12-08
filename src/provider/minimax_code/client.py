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
import time
from collections.abc import AsyncIterator
from typing import Any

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


def _attribution_headers(body: str, now_ms: int, path_with_search: str) -> dict[str, str]:
    """客户端归属头（`yy` / `x-timestamp` / `x-signature`）。

    官方注释明确这不是凭证、也不是安全边界（真正的授权是同一请求上的
    `Authorization`），故照抄常量而不是自造。
    """
    second = now_ms // 1000
    return {
        "yy": _md5(f"{path_with_search}_{body}{_md5(str(now_ms))}{_SIGNATURE_SUFFIX}"),
        "x-timestamp": str(second),
        "x-signature": _md5(f"{second}{_SIGNATURE_PREFIX}{body}"),
    }


def _matrix_query(region: str, user_id: str, now_ms: int) -> dict[str, str]:
    """matrix / gateway 族共用的十项 query（官方 `public-gateway.ts`）。"""
    language = "zh" if region == "cn" else "en"
    offset = -time.timezone if not time.daylight else -time.altzone
    return {
        "device_platform": "web",
        "biz_id": "3",
        "app_id": "3001",
        "version_code": "22201",
        "is_desktop": "1",
        "unix": str(now_ms),
        "timezone_offset": str(offset),
        "sys_language": language,
        "lang": language,
        "device_id": "0",
        "browser_name": "mcode",
        "client": "mcode",
        "user_id": user_id or "0",
    }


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
        response = await self._short.get(
            f"{self.matrix}{EP_USER_INFO}",
            params=_matrix_query(self.region, "", now_ms),
            headers=self._signed_headers(credential, "", "", now_ms),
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
        response = await self._short.post(
            f"{self.matrix}{path}",
            params=_matrix_query(self.region, user_id, now_ms),
            content=body,
            headers=self._signed_headers(credential, body,
                                         _path_with_query(path, self.region,
                                                          user_id, now_ms), now_ms),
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
        body = _json_dumps(payload) if method != "GET" else ""
        query = _path_with_query(path, self.region, user_id, now_ms)
        response = await self._short.request(
            method, f"{self.gateway}{path}",
            params=_matrix_query(self.region, user_id, now_ms),
            content=body or None,
            headers=self._signed_headers(credential, body, query, now_ms),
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
                        path_with_query: str, now_ms: int) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credential.access_token}",
            "User-Agent": USER_AGENT,
        }
        headers.update(_attribution_headers(body, now_ms, path_with_query))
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


def _path_with_query(path: str, region: str, user_id: str, now_ms: int) -> str:
    """签名用的 `pathname?query`（与真正发出去的 query 同源）。"""
    from urllib.parse import urlencode

    return f"{path}?{urlencode(_matrix_query(region, user_id, now_ms))}"


def _personal_workspace_id(body: dict[str, Any]) -> str:
    """`get_user_extra_info` → 个人 workspace id（`workspaces[]` 里挑 personal）。"""
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, list):
        return ""
    for item in workspaces:
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("workspace_type")) or _text(item.get("type"))
        if kind.lower() in ("personal", "personal_workspace", "0"):
            return _text(item.get("id")) or _text(item.get("workspace_id"))
    # 上游可能只给一个 workspace：唯一时直接用它，避免因字段名变更而丢额度。
    if len(workspaces) == 1 and isinstance(workspaces[0], dict):
        return _text(workspaces[0].get("id")) or _text(
            workspaces[0].get("workspace_id"))
    return ""


def _group_id_from(body: dict[str, Any]) -> str:
    """从会员信息里取 groupId（字段名有两套口径，挨个试）。"""
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    # 两个容器按构造都是 dict（`data` 非 dict 时回落成 `body` 本身），故不做
    # 类型判空分支——加一层 `if not isinstance(...): continue` 只会是死代码。
    for container in (data, body):
        for key in ("group_id", "groupId", "op_group_id", "opGroupId"):
            value = _text(container.get(key))
            if value:
                return value
        membership = container.get("membership")
        if isinstance(membership, dict):
            for key in ("group_id", "groupId", "op_group_id"):
                value = _text(membership.get(key))
                if value:
                    return value
    return ""


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _quota_from_remains(body: dict[str, Any]) -> Quota:
    """`coding_plan/remains` → Quota（剩余/总量任一缺失就判「未知」）。

    字段口径按官方桌面端的投影（`subscription-quota/projection.ts` 的
    `windows[]`）：每个窗口给 `used` / `total` / `reset_time`。名称不固定，
    故只在拿得到「明确数值对」的窗口上做加总，绝不猜。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    windows = data.get("windows")
    if not isinstance(windows, list):
        return Quota(probe_failed=True, probed_at=int(time.time()))
    remaining_total = 0.0
    total_total = 0.0
    earliest_end: int | None = None
    packages: list[dict[str, Any]] = []
    saw_any = False
    for item in windows:
        if not isinstance(item, dict):
            continue
        total = _num(item.get("total")) or _num(item.get("limit"))
        used = _num(item.get("used"))
        if total is None or used is None:
            continue
        saw_any = True
        remaining = max(0.0, total - used)
        remaining_total += remaining
        total_total += total
        end = item.get("reset_time") or item.get("expire_at")
        end = int(end) if isinstance(end, (int, float)) and not isinstance(
            end, bool) else None
        if end is not None and (earliest_end is None or end < earliest_end):
            earliest_end = end
        packages.append({"name": str(item.get("name") or "plan"),
                         "total": total, "used": used, "end": end})
    if not saw_any or total_total <= 0:
        return Quota(probe_failed=True, probed_at=int(time.time()))
    return Quota(remaining=remaining_total, total=total_total,
                 cycle_end=earliest_end, packages=packages,
                 probed_at=int(time.time()))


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
