"""MiniMax Code 上游客户端：Anthropic Messages 流 + OAuth 刷新 + 额度 + 签到。

协议来源：官方开源桌面端 `MiniMax-AI/minimax-code`（MIT，TypeScript）里
`packages/{config,oauth-core,local-runtime,local-runtime-v2,tui}/src/**`。
所有常量都能在那个仓里逐行对上，改之前先回去核。

**两条主机族**（region 决定，配置写错在装配期就报错）：

* 聊天 / 模型：`{mavis_host}/mavis/api/v1/{llm/v1/messages,models}`（cn
  `agent.minimax.cn`，en `agent.minimax.io`）。聊天是**标准 Anthropic
  Messages**，请求头除 `Authorization` 外还要 `X-Mavis-*` 三件套 +
  `anthropic-version`；模型目录是公开 GET，不需要 token 也能读。
* 登录 / 刷新：`{oauth_host}/oauth2/{device/code,token,revoke}`（cn
  `account.minimax.cn`）。设备码 + **PKCE S256**。

**两条独立的签名体系**（都只在额度/签到这两条只读或轻写接口上）：

* matrix 族（`agent.minimax.cn/matrix/api/v1/*`）：query 十项 +
  `yy` / `x-timestamp` / `x-signature` 三个 md5 头；
* open-platform 族（`www.minimaxi.com/v1/token_plan/remains` 等）：额度接口
  用开放平台 key，旧 `coding_plan/remains` 用 OAuth + `X-Group-Id`，均无签名头。

签到走 public gateway 族（`agent.minimaxi.com/minimax-cloud/api/v1/signin/*`），
与 matrix 同签名头、同十项 query。

三条纪律：

1. **不 import `provider/generic` 的 client**，只复用它的协议翻译
   （`anthropic_body` / `AnthropicStreamParser`）——端点、鉴权、头族都是本渠道
   私有的，共用 client 会让两边的头族互相污染。
2. **`stream: true` 无条件**：上游桌面端只走流式，非流式由引擎聚合。
3. **额度可缺失**：M Plan 窗口、旧路径、会员积分逐级兜底；全都拿不到才
   返回 `probe_failed=True`，绝不返回 `total=None`（会被判成「已耗尽」）。
"""

from __future__ import annotations

import hashlib
import sys
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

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
#: 模型目录根（公开，无需 token）：`{host}/mavis/api/v1/models`。
MODELS_ROOT = "/mavis/api/v1"
EP_MODELS = "/models"

#: OAuth 端点（相对 oauth host）。
EP_DEVICE_CODE = "/oauth2/device/code"
EP_TOKEN = "/oauth2/token"

#: matrix / open-platform / gateway 端点。
EP_USER_EXTRA = "/matrix/api/v1/user/get_user_extra_info"
EP_MEMBERSHIP = "/matrix/api/v1/commerce/get_membership_info"
EP_USER_INFO = "/v1/api/user/info"
#: 旧额度路径（OAuth token + X-Group-Id）；订阅账号仍可用，保留为兜底。
EP_REMAINS = "/v1/api/openplatform/coding_plan/remains"
#: 现行额度路径（开放平台 key）：先 `token_plan_credit` 取 key，再拿窗口。
EP_TOKEN_PLAN_REMAINS = "/v1/token_plan/remains"
EP_TOKEN_PLAN_CREDIT = "/backend/account/token_plan_credit"
#: 积分账本（逐笔发放/剩余/到期）；免费账号的余额与到期阶梯都从这里来。
EP_CREDIT_DETAILS = "/minimax-cloud/api/v1/credit/details"
EP_SIGNIN_STATUS = "/minimax-cloud/api/v1/signin/status"
EP_SIGNIN_CLAIM = "/minimax-cloud/api/v1/signin/claim"

#: 官方桌面端公开的 OAuth 客户端参数（MIT 仓 `packages/oauth-core/src/contracts.ts`）。
OAUTH_CLIENT_ID = "mcode-public"
OAUTH_SCOPE = "agent.default"
OAUTH_AUDIENCE = "agent-backend"

#: 聊天头族的 UA（官方 `MANAGED_PROVIDER_USER_AGENT`）。
USER_AGENT = "MiniMaxAgent"

#: 签到 / 积分云端接口的**桌面端浏览器 UA**。
#: 2026-12-17 起网关按 UA / 客户端标识区分「真客户端」和「脚本」：非桌面端的
#: `signin/claim` 只回合成成功回执（HTTP 200 + claim_result/points），积分
#: 不会进 `credit/details` 账本。官方桌面端 3.1.27 的 UA 形如
#: `MiniMaxAgent Mozilla/5.0 … MiniMax/3.1.27 Chrome/…`（issue #364）。
#: 2026-12-30 起网关还校验 query 的 `client`：必须是 `desktop`（见 `_tail_query`）。
DESKTOP_USER_AGENT_WINDOWS = (
    "MiniMaxAgent Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) MiniMax/3.1.27 "
    "Chrome/148.0.7778.280 Safari/537.36"
)
DESKTOP_USER_AGENT_MAC = (
    "MiniMaxAgent Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) MiniMax/3.1.27 "
    "Chrome/148.0.7778.280 Safari/537.36"
)

#: gateway query 里的 `desktop_version`（上游取桌面端 `appVersion`）。
#: 与 UA 的 `MiniMax/3.1.27` 对齐；`version_code=22201` 是协议版本。
DESKTOP_VERSION = "3.1.27"

#: 签到按北京时间算「今天」（与 `tasks/checkin` 同一口径）。
_CN_TZ = ZoneInfo("Asia/Shanghai")

#: 客户端归属头里的两段字面量（官方 `public-gateway.ts` 自称 wire-protocol
#: 常量，非凭证）。改动需要上游协同发布，故原样保留。
_SIGNATURE_PREFIX = "I*7Cf%WZ#S&%1RlZJ&C2"
_SIGNATURE_SUFFIX = "ooui"

#: 刷新失败时判「需重新登录」的标记（官方 `NEED_LOGIN_ERROR_CODE` 与 401）。
RELOGIN_MARKERS = ("invalid_grant", "invalid_token", "unauthorized")

#: 静态模型表（上游目录拉取失败时的兜底）。上游现行目录是
#: `MiniMax-M4` / `MiniMax-M3.1-Flash` / `MiniMax-M3`；免费积分实际只能打
#: M3.1-Flash，M4 需要 M Plan 或购买积分。`context_window_options` 最大那档
#: 是网关硬上限（1M），超过默认档只影响计费倍率，故这里用 1M 避免长会话被
#: 误判「上下文溢出」。`MINIMAX_CODE_MODELS` 配置可整体覆盖。
STATIC_MODELS: tuple[tuple[str, str, int, int], ...] = (
    ("MiniMax-M4", "MiniMax M4", 1_000_000, 128_000),
    ("MiniMax-M3.1-Flash", "MiniMax M3.1 Flash", 1_000_000, 128_000),
    ("MiniMax-M3", "MiniMax M3", 1_000_000, 128_000),
)

#: 必须显式要求 adaptive thinking 的模型（`thinking_config.mode=forced_on`）：
#: 上游对这些模型拒绝 `thinking.type=disabled`，缺省也不代表开启；不带
#: `thinking` 的请求会被当成关闭思考而回 400（2013）。M3 可切，但显式开启也
#: 合法，故一并列入。
_ADAPTIVE_THINKING_MODELS = frozenset({
    "minimax-m3", "minimax-m3.1-flash", "minimax-m4",
})

#: 签到结果里的业务码（官方 `packages/shared/src/daily-signin.ts`）：
#: `Claimed = 1` 是**本轮真的发了积分**，`AlreadyClaimed = 2` 只是「今天之前
#: 已经领过」。两者不能混——按 2 判定的「已签」意味着积分早在别处到账，
#: 而此时账本为空就是上游漏发，需要人工核对。
_SIGNIN_CLAIMED = 1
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


def _desktop_user_agent() -> str:
    """签到 / 积分接口的桌面端浏览器 UA（Windows / macOS 两套）。"""
    return (DESKTOP_USER_AGENT_WINDOWS if sys.platform.startswith("win")
            else DESKTOP_USER_AGENT_MAC)


def _tail_query(region: str, user_id: str, now_ms: int, *,
                client: str = "mcode") -> dict[str, str]:
    """两族共享的尾部项（时区 / 语言 / 设备 / 账号）。

    **键顺序参与签名**：`yy` 摘的是 `pathname?query` 原文，参数换序就与服务端
    重算的值对不上（即使 token 有效也一律 401）。故这里严格按上游对象字面量的
    书写顺序拼，不要重排。

    `client` 是网关 2026-12-30 起的新门禁：桌面端（窗口版）传 `desktop`，TUI /
    脚本传 `mcode` 会被降级成「合成成功回执」（claim_result 正常、积分不入账）。
    矩阵族仍用 `mcode`，只有签到 / 积分走的 gateway 族传 `desktop`。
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
        "client": client,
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
            **_tail_query(region, user_id, now_ms, client="desktop")}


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
        _ensure_thinking(body, payload, model)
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
        """模型目录：上游公开 `/models` 优先，失败回落静态表。

        上游桌面端自己就是读 `{mavis}/mavis/api/v1/models?region=&buildEnv=`
        （`official-model-config-sync.ts`），目录会随套餐/版本变化，静态表只做
        兜底。`MINIMAX_CODE_MODELS` 显式覆盖时直接用覆盖表，不再出网。
        """
        if static is not None:
            return _models_from_table(static)
        # 免费档上游只开放部分模型（`model_display.access_state`）：M4 显式标
        # `upgrade`，选它只会拿到 402。目录是公开的、不带套餐信息，故按当前
        # 凭证的 membership 过滤；查不到就不猜，保留完整目录（静态兜底同样过滤）。
        models = await self._live_models(credential) or _models_from_table(STATIC_MODELS)
        allowed = await self._available_models(credential)
        if allowed is not None:
            models = [model for model in models if model.id.lower() in allowed]
        return models

    async def _available_models(self, credential: MiniMaxCodeCredential,
                                now_ms: int | None = None) -> set[str] | None:
        """membership `model_display` → 当前账号可用的模型 id 集合。

        `None` = 没有可用信息（查不到账号 / 接口失败 / 响应没有该字段），
        调用方保留完整目录；空集合 = 上游明确没有任何模型可用。
        """
        if not credential.access_token:
            return None
        now_ms = now_ms if now_ms is not None else self._now_ms()
        try:
            account_id = credential.account_id or await self._user_id(
                credential, now_ms)
            if not account_id:
                return None
            body = await self._membership(credential, account_id, now_ms)
        except (UpstreamHTTPError, UpstreamProtocolViolation, httpx.HTTPError):
            return None
        display = body.get("model_display")
        if not isinstance(display, dict):
            return None
        allowed: set[str] = set()
        for key, item in display.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            if item.get("access_state") != "available":
                continue
            model_id = key.rsplit("/", 1)[-1].strip()
            if model_id:
                allowed.add(model_id.lower())
        return allowed

    async def _live_models(self, credential: MiniMaxCodeCredential) -> list[Model]:
        """公开模型目录 → Model 列表；任何失败返回空（由调用方回落静态表）。"""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if credential.access_token:
            headers["Authorization"] = f"Bearer {credential.access_token}"
        try:
            response = await self._short.get(
                f"{self.mavis}{MODELS_ROOT}{EP_MODELS}",
                params={"region": self.region, "buildEnv": "prod"},
                headers=headers,
            )
            if response.status_code >= 400:
                return []
            data = _json_or_empty(response)
        except (httpx.HTTPError, ValueError):
            return []
        return _models_from_catalog(data)

    # ---------------------------------------------------------------- 额度

    async def probe_quota(self, credential: MiniMaxCodeCredential) -> Quota:
        """额度：M Plan 窗口 → 旧窗口 → 积分账本 → 会员汇总，逐级兜底。

        优先级：

        1. `token_plan_credit` 取 `sk-cp-` 计划 key，再读
           `/v1/token_plan/remains`（官方文档现行路径，M Plan 的 5h/周窗口）；
        2. 旧 `coding_plan/remains`（OAuth token + `X-Group-Id`，订阅账号仍可用）；
        3. `minimax-cloud/credit/details` 的逐笔积分（免费账号唯一真实余额，
           带 `expire_at_ms`，能生成到期阶梯）；
        4. `get_membership_info` 的 `op_credit_summary.total_remaining_amount`
           （汇总口径，账本接口失败时兜底；`token_plan_credit` 的
           `total_credits` 对免费号恒为 0，不能拿它判余额）。

        全部失败才返回 `probe_failed=True`；**绝不**返回 `total=None`（会被健康度
        判成「已耗尽」，整条渠道停摆）。
        """
        now_ms = self._now_ms()
        pool: dict[str, Any] = {}
        try:
            pool = await self._credit_pool(credential, now_ms)
        except (UpstreamHTTPError, UpstreamProtocolViolation, httpx.HTTPError):
            pool = {}
        try:
            quota = await self._token_plan_windows(credential, pool)
            if quota is not None:
                return quota
            account_id = credential.account_id or await self._user_id(
                credential, now_ms)
            # 积分账本不依赖 `account_id`（拿不到就传空 user_id，上游仍能定位
            # 当前账号），故放在身份跳之前。
            quota = await self._credit_ledger(credential, now_ms)
            if quota is not None:
                return quota
            membership: dict[str, Any] = {}
            if account_id:
                try:
                    membership = await self._membership(credential, account_id, now_ms)
                except (UpstreamHTTPError, UpstreamProtocolViolation, httpx.HTTPError):
                    membership = {}
                group_id = (_group_id_from(membership)
                            or await self._group_id(credential, account_id, now_ms))
                if group_id:
                    body = await self._remains(credential, group_id, now_ms)
                    quota = _quota_from_remains(body)
                    if not quota.probe_failed:
                        return quota
                quota = _quota_from_membership(membership)
                if quota is not None:
                    return quota
        except (UpstreamHTTPError, UpstreamProtocolViolation, httpx.HTTPError):
            pass
        quota = _quota_from_credits(pool)
        if quota is not None:
            return quota
        return Quota(probe_failed=True, probed_at=int(time.time()))

    async def _credit_pool(self, credential: MiniMaxCodeCredential,
                           now_ms: int) -> dict[str, Any]:
        """`token_plan_credit` → 计划 key + 积分总额/余额（OAuth 鉴权）。"""
        response = await self._short.get(
            f"{self.open_platform}{EP_TOKEN_PLAN_CREDIT}",
            params={"business": "Agent", "device_platform": "desktop"},
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {credential.access_token}",
                "User-Agent": USER_AGENT,
            },
        )
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response))
        body = _json_or_empty(response)
        code = _business_code(body)
        if code not in (None, 0):
            raise UpstreamProtocolViolation(f"token_plan_credit error {code}")
        return body

    async def _token_plan_windows(self, credential: MiniMaxCodeCredential,
                                  pool: dict[str, Any]) -> Quota | None:
        """现行额度路径：计划 key → `/v1/token_plan/remains`。

        没有 key（免费账号可能没有）、业务码非 0（含 `2062` 无订阅）或窗口形状
        不可读时返回 None，交给旧路径/积分兜底——这三种都不是「请求失败」。
        """
        api_key = _text(pool.get("api_key"))
        if not api_key:
            return None
        try:
            response = await self._short.get(
                f"{self.open_platform}{EP_TOKEN_PLAN_REMAINS}",
                params={"business": "Agent", "device_platform": "desktop"},
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "User-Agent": USER_AGENT,
                },
            )
            if response.status_code >= 400:
                return None
            body = _json_or_empty(response)
        except httpx.HTTPError:
            return None
        if _business_code(body) not in (None, 0):
            return None
        quota = _quota_from_remains(body)
        return None if quota.probe_failed else quota

    async def user_id(self, credential: MiniMaxCodeCredential) -> str:
        """公开的账号 id 查询（登录后补身份、额度两跳共用）。"""
        return (await self.account_profile(credential)).get("id", "")

    async def account_profile(self, credential: MiniMaxCodeCredential) -> dict[str, str]:
        """`GET /v1/api/user/info` → `{"id", "name", "real_id"}`（失败返回空字典）。

        `id` 是会话里的短 `userID`（如 `L5KEvv3JJRN2`），`real_id` 是数字
        `realUserID`（如 `586717524587319299`）。**两者不可混用**：

        * 矩阵族（额度/会员）认短 `userID`；
        * 签到网关认 `realUserID`——官方 `checkin/http-gateway.ts::resolveAuth`
          直接以「缺 realUserID 就拒绝签到」为前提。

        登录后用 `name`（上游昵称，如 `MiniMax586289`）当凭证展示名，比
        「MiniMax Code」可分辨；没有 name 时用打码手机号兜底。
        """
        return await self._profile(credential, self._now_ms())

    async def _profile(self, credential: MiniMaxCodeCredential,
                       now_ms: int) -> dict[str, str]:
        """用户信息解析（登录 / 额度 / 签到共用）。

        现行响应是 `data.userInfo.{userID,name,phone,realUserID}`；老版本/测试
        里也出现过顶层 `real_user_id` / `user_id`，一并兼容。取错这一层会让
        额度两跳直接放弃（`account_id` 为空 → 不查 workspace），表现为
        「额度永远未知」。
        """
        query = _matrix_query(self.region, "", now_ms)
        response = await self._short.get(
            f"{self.matrix}{EP_USER_INFO}",
            params=query,
            headers=self._signed_headers(
                credential, "", _path_with_query(EP_USER_INFO, query), now_ms,
                is_get=True),
        )
        if response.status_code >= 400:
            return {}
        data = _json_or_empty(response)
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        info = inner.get("userInfo") if isinstance(inner.get("userInfo"), dict) else {}
        user_id = (_text(info.get("userID")) or _text(info.get("user_id"))
                   or _text(info.get("real_user_id"))
                   or _text(data.get("real_user_id")) or _text(data.get("user_id")))
        real_id = (_text(info.get("realUserID")) or _text(info.get("real_user_id"))
                   or _text(data.get("realUserID")))
        if not real_id:
            # 老响应只有 `realUserID` 一个口径：它同时被当成 id 用时就是数字那个。
            candidate = _text(data.get("real_user_id"))
            if candidate.isdigit():
                real_id = candidate
        name = _text(info.get("name")) or _text(info.get("nickname"))
        if not name:
            name = _mask_phone(_text(info.get("phone")))
        return {"id": user_id, "name": name, "real_id": real_id}

    async def _user_id(self, credential: MiniMaxCodeCredential, now_ms: int) -> str:
        """`GET /v1/api/user/info` → realUserID（缺失返回空串）。"""
        return (await self._profile(credential, now_ms)).get("id", "")

    async def _credit_ledger_payload(self, credential: MiniMaxCodeCredential,
                                     now_ms: int) -> dict[str, Any] | None:
        """`minimax-cloud/credit/details` → 原始响应体；失败返回 None。

        形状可能是平铺 `{details,total_count}`，也可能包在 `{data:{…}}` 里
        （issue #364 的真实响应就是后者）；两种都由 `_quota_from_ledger` /
        `_has_today_signin_grant` 统一解包。请求头与签到同为桌面端浏览器 UA。
        """
        params: dict[str, Any] = {"page_number": 1, "page_size": 100}
        real_id = credential.real_user_id
        if not real_id:
            real_id = (await self._profile(credential, now_ms)).get("real_id", "")
        if real_id:
            params["user_id"] = real_id
        try:
            response = await self._short.get(
                f"{self.matrix}{EP_CREDIT_DETAILS}",
                params=params,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {credential.access_token}",
                    "User-Agent": _desktop_user_agent(),
                    "X-Mavis-Desktop-Channel": "desktop",
                },
            )
            if response.status_code >= 400:
                return None
            body = _json_or_empty(response)
        except httpx.HTTPError:
            return None
        if _business_code(body) not in (None, 0):
            return None
        return body

    async def _credit_ledger(self, credential: MiniMaxCodeCredential,
                             now_ms: int) -> Quota | None:
        """`minimax-cloud/credit/details` → 逐笔积分（含到期）。

        这是免费账号**唯一的真实余额来源**：`token_plan_credit` 的
        `total_credits` 对免费号恒为 0，而 `op_credit_summary` 是汇总（没有
        到期信息）。本接口按批次返回 `granted_amount` / `remaining_amount` /
        `expire_at_ms`，直接给出到期阶梯。

        `user_id` 必须传数字 `realUserID`（与签到网关同一个值）；拿不到就传空串
        （上游对空串也能定位当前账号，实测可行）。失败返回 None 交给上层兜底。
        """
        body = await self._credit_ledger_payload(credential, now_ms)
        return None if body is None else _quota_from_ledger(body)

    async def _membership(self, credential: MiniMaxCodeCredential, user_id: str,
                          now_ms: int) -> dict[str, Any]:
        """`get_membership_info` → 套餐/积分/模型可用性（**不带 workspace**）。

        官方 `credits.ts::fetchMembershipDocument` 就是 POST `{}`；免费账号的
        真实余额在 `op_credit_summary.total_remaining_amount`（旧字段
        `total_remains_credit` / `opcredit_balance` 可能为 0），`model_display`
        还会标注哪些模型是 `available`、哪些要升级。
        """
        return await self._matrix_post(
            credential, EP_MEMBERSHIP, {}, user_id, now_ms)

    async def _group_id(self, credential: MiniMaxCodeCredential, user_id: str,
                        now_ms: int) -> str:
        """个人 workspace → 会员信息 → groupId（两跳）。

        官方 `subscription-quota.ts` 的取法是
        `personal.membership.groupId ?? scopedMembership.groupId`：个人 workspace
        条目里自带的 `membership.op_group_id` 优先，scoped 会员接口只是补齐。
        只看 scoped 接口时，个人条目带 group id 的账号会拿不到额度。
        """
        extra = await self._matrix_post(credential, EP_USER_EXTRA, {}, user_id, now_ms)
        workspace_id = _personal_workspace_id(extra)
        personal_group = _personal_workspace_group_id(extra)
        if not workspace_id:
            return personal_group
        membership = await self._matrix_post(
            credential, EP_MEMBERSHIP, {"workspace_id": workspace_id}, user_id, now_ms)
        return (_group_id_from(membership) or personal_group
                or _group_id_from(extra))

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
        user_id = await self._signin_user_id(credential, now_ms)
        body = await self._gateway_request(credential, EP_SIGNIN_STATUS, "GET",
                                           {}, user_id, now_ms)
        panel = body.get("data")
        return panel if isinstance(panel, dict) else {}

    async def checkin(self, credential: MiniMaxCodeCredential) -> CheckinResult:
        """`POST signin/claim` → 签到结果（今天已签不算失败）。"""
        now_ms = self._now_ms()
        user_id = await self._signin_user_id(credential, now_ms)
        body = await self._gateway_request(credential, EP_SIGNIN_CLAIM, "POST",
                                           {}, user_id, now_ms)
        data = body.get("data")
        if not isinstance(data, dict):
            # 非 JSON / 缺 `data` 都不是「已签到」：绝不能把形状异常当成功，
            # 否则任务会按成功封账到当天，用户当天再也签不了。
            raise UpstreamProtocolViolation("signin claim response missing data")
        # 只有 `claim_result` 明确说了结果才算数：字段缺失（例如上游只回 panel）
        # 说明这轮发放没有回执，不能按「已签到成功」封账。
        result = data.get("claim_result")
        if not isinstance(result, int) or isinstance(result, bool):
            raise UpstreamProtocolViolation("signin claim response missing claim_result")
        points = data.get("points")
        credit = float(points) if isinstance(points, (int, float)) and not isinstance(
            points, bool) else None
        # 2026-12-17 起网关会按 UA 把脚本请求降级成「合成成功回执」：HTTP 200、
        # claim_result 看起来正常，但积分不进 `credit/details` 账本。只信回执
        # 会把「签到成功、余额 0」封账到当天，必须用服务端账本复核（issue #364）。
        ledger = await self._credit_ledger_payload(credential, now_ms)
        granted_today = _has_today_signin_grant(ledger, now_ms)
        if granted_today is False:
            message = ("签到回执成功但积分未入账（请求可能被网关降级）"
                       if result == _SIGNIN_CLAIMED
                       else "今日已签回执但账本没有今天的入账（请求可能被网关降级）")
            return CheckinResult(ok=False, code=result, credit=None,
                                 already_checked_in=False, message=message,
                                 status=data or None)
        if result == _SIGNIN_CLAIMED and granted_today is None:
            # 账本读不到：不伪报 400 分，仍按成功收口（与第三方实现同口径）。
            return CheckinResult(ok=True, code=result, credit=None,
                                 already_checked_in=False,
                                 message="签到回执成功（积分账本暂不可读，未能复核到账）",
                                 status=data or None)
        # `Claimed = 1` 才是这次真的发放了积分；`AlreadyClaimed = 2` 只是回执
        # 「今天已领过」。`credit` 在两种情况下都带上游给的 points，但只有
        # `1` 能当成本轮新增额度记账。
        return CheckinResult(ok=True, credit=credit, code=result,
                             already_checked_in=result == _SIGNIN_ALREADY,
                             status=data or None)

    async def _signin_user_id(self, credential: MiniMaxCodeCredential,
                              now_ms: int) -> str:
        """签到网关的 `user_id`：**必须是数字 realUserID**。

        官方 `checkin/http-gateway.ts::resolveAuth` 以「拿不到 realUserID」
        为拒绝条件，`createPublicGatewayRequest` 直接把它拼进 query。这里传短
        `userID`（`L5KEvv3JJRN2`）或空串时上游仍回 200，但发放会落到别处——
        表现就是「签到成功、积分账本里却没有这笔」。故：落库值缺失时现查一次，
        查不到给空串（请求照发，但至少不会用错 id）。
        """
        if credential.real_user_id:
            return credential.real_user_id
        profile = await self._profile(credential, now_ms)
        return profile.get("real_id", "")

    async def _gateway_request(self, credential: MiniMaxCodeCredential, path: str,
                               method: str, payload: dict[str, Any], user_id: str,
                               now_ms: int) -> dict[str, Any]:
        """public gateway 族：同 matrix 签名头，但 origin 与 query 覆盖不同。"""
        is_get = method == "GET"
        body = "" if is_get else _json_dumps(payload)
        query = _gateway_query(self.region, user_id, now_ms)
        headers = self._signed_headers(
            credential, body, _path_with_query(path, query), now_ms,
            is_get=is_get, user_agent=_desktop_user_agent())
        headers["X-Mavis-Desktop-Channel"] = "desktop"
        response = await self._short.request(
            method, f"{self.gateway}{path}",
            params=query,
            content=body or None,
            headers=headers,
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
                        is_get: bool = False,
                        user_agent: str | None = None) -> dict[str, str]:
        """matrix / gateway 族的签名头。

        `is_get` 决定两处上游默认值：GET 的 `yy` 用 `{}`、`x-signature` 用空串
        （官方 `input.body ?? '{}'` 与 `input.body ?? ''`）。GET 我们不发 body，
        若两边都按空串算，`yy` 摘要就会与服务端不一致。

        `user_agent` 只给签到/积分这些 minimax-cloud 接口传桌面端浏览器 UA；
        matrix 账号接口仍用聊天 UA。
        """
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credential.access_token}",
            "User-Agent": user_agent or USER_AGENT,
        }
        headers.update(_attribution_headers(
            body, "{}" if is_get else body, now_ms, path_with_query))
        return headers


# ---------------------------------------------------------------- 纯函数工具


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _mask_phone(value: str) -> str:
    """手机号打码（`186****6203`）；不足 7 位不猜，返回空串。"""
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) < 7:
        return ""
    return f"{digits[:3]}****{digits[-4:]}"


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


def _models_from_table(
    table: tuple[tuple[str, str, int, int], ...],
) -> list[Model]:
    """`(id, 名称, 上下文, 输出)` 静态表 → Model 列表。"""
    return [
        Model(id=model_id, name=name,
              max_input_tokens=ctx, max_output_tokens=out,
              supports_images=True, supports_tool_call=True,
              supports_reasoning=True)
        for model_id, name, ctx, out in table
    ]


def _models_from_catalog(data: dict[str, Any]) -> list[Model]:
    """`/mavis/api/v1/models` → Model 列表（形状不可读时返回空）。

    目录形状（官方 `official-model-config-sync.ts`）：
    `providers[] → providerId=minimax → config.{models, model_order, whitelist}`。
    只列 `enabled != false` 且在 `whitelist` 内的模型；顺序按 `model_order`，
    未列出的按对象键顺序补在后面。
    """
    providers = data.get("providers")
    if not isinstance(providers, list):
        return []
    provider = next(
        (item for item in providers
         if isinstance(item, dict) and item.get("providerId") == "minimax"), None)
    if provider is None:
        provider = next((item for item in providers if isinstance(item, dict)), None)
    if provider is None:
        return []
    config = provider.get("config")
    if not isinstance(config, dict):
        return []
    models = config.get("models")
    if not isinstance(models, dict):
        return []
    order = config.get("model_order")
    ordered = ([item for item in order
                if isinstance(item, str) and item in models]
               if isinstance(order, list) else [])
    ordered += [model_id for model_id in models if model_id not in ordered]
    whitelist = config.get("whitelist")
    allowed = ({item for item in whitelist if isinstance(item, str)}
               if isinstance(whitelist, list) else set())
    out: list[Model] = []
    for model_id in ordered:
        if allowed and model_id not in allowed:
            continue
        raw = models.get(model_id)
        if not isinstance(raw, dict) or raw.get("enabled") is False:
            continue
        out.append(_model_from_catalog_entry(model_id, raw))
    return out


def _model_from_catalog_entry(model_id: str, raw: dict[str, Any]) -> Model:
    """目录里的单个模型条目 → Model（数字取硬上限，能力透传）。"""
    limit = raw.get("limit") if isinstance(raw.get("limit"), dict) else {}
    context = _num(limit.get("context"))
    output = _num(limit.get("output"))
    options = raw.get("context_window_options")
    if isinstance(options, list):
        numbers = [value for value in (_num(item) for item in options)
                   if value is not None]
        if numbers:
            widest = max(numbers)
            context = widest if context is None else max(context, widest)
    modalities = raw.get("modalities") if isinstance(raw.get("modalities"), dict) else {}
    inputs = modalities.get("input")
    supports_images = "image" in inputs if isinstance(inputs, list) else None
    supports_tool = raw.get("tool_call")
    supports_reasoning = raw.get("reasoning")
    return Model(
        id=model_id,
        name=_text(raw.get("name")) or model_id,
        max_input_tokens=int(context) if context is not None else None,
        max_output_tokens=int(output) if output is not None else None,
        supports_images=supports_images,
        supports_tool_call=supports_tool if isinstance(supports_tool, bool) else None,
        supports_reasoning=(supports_reasoning
                            if isinstance(supports_reasoning, bool) else None),
    )


def _quota_from_ledger(body: dict[str, Any]) -> Quota | None:
    """`credit/details` → Quota：逐笔积分换算成余额 + 到期阶梯。

    每笔是 `{granted_amount, remaining_amount, expire_at_ms}`（金额是字符串）。
    余额 = 各笔 `remaining_amount` 之和；到期阶梯 = `[[expire_at_ms//1000,
    该笔剩余]]` 按到期升序——与 CodeBuddy / TRAE 的「按包独立到期」同口径，
    调度据此优先花掉快过期的积分。

    没有 `details` 字段（或空列表）都算「账本为空」→ 返回 0 余额而不是未知：
    上游明确回 `total_count: 0` 表示这个账号确实没有积分，与「读取失败」不同。
    响应可能平铺，也可能包在 `data` 里，两种都要认。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    details = data.get("details")
    if details is None:
        total = _number(data.get("total_count"))
        if total is None:
            return None
        return Quota(remaining=0.0, total=0.0, probed_at=int(time.time()))
    if not isinstance(details, list):
        return None
    remaining_total = 0.0
    ladder: list[tuple[int, float]] = []
    packages: list[dict[str, Any]] = []
    for item in details:
        if not isinstance(item, dict):
            continue
        remaining = _number(item.get("remaining_amount"))
        if remaining is None:
            continue
        remaining_total += max(0.0, remaining)
        expire_ms = _number(item.get("expire_at_ms"))
        end = int(expire_ms // 1000) if expire_ms and expire_ms > 0 else None
        if end is not None and remaining > 0:
            ladder.append((end, remaining))
        granted = _number(item.get("granted_amount"))
        packages.append({
            "name": "grant" if end is None else time.strftime(
                "%m-%d", time.localtime(end)),
            "total": granted if granted is not None else remaining,
            "used": max(0.0, (granted or remaining) - remaining),
            "end": end,
        })
    ladder.sort(key=lambda pair: pair[0])
    cycle_end = ladder[0][0] if ladder else None
    return Quota(
        remaining=remaining_total, total=remaining_total,
        cycle_end=cycle_end, expiry_ladder=ladder or None,
        packages=packages or None, probed_at=int(time.time()))


def _cn_day(ms: float | int) -> Any:
    """epoch 毫秒 → 北京时间日期（签到按北京时间切日）。"""
    return datetime.fromtimestamp(float(ms) / 1000, _CN_TZ).date()


def _has_today_signin_grant(body: dict[str, Any] | None,
                            now_ms: int) -> bool | None:
    """账本里是否有「今天发放的签到积分」；账本读不到返回 None。

    `credit_type=2` 是每日签到发放（1 是其它赠额）；字段缺失时按候选处理，
    避免上游换字段后把真实入账误判为未到账。返回 False 仅在**账本可读、
    且没有今天的签到入账**时——这正是网关「合成成功」的可观测特征。
    """
    if not isinstance(body, dict):
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    details = data.get("details")
    if details is None:
        return False if _number(data.get("total_count")) is not None else None
    if not isinstance(details, list):
        return None
    today = _cn_day(now_ms)
    for item in details:
        if not isinstance(item, dict):
            continue
        credit_type = item.get("credit_type")
        if credit_type is not None and _number(credit_type) != 2:
            continue
        granted = _number(item.get("granted_amount"))
        granted_at = _number(item.get("granted_at_ms"))
        if granted is None or granted <= 0 or granted_at is None or granted_at <= 0:
            continue
        if _cn_day(granted_at) == today:
            return True
    return False


def _quota_from_membership(body: dict[str, Any]) -> Quota | None:
    """`get_membership_info` → 积分余额（免费账号的唯一真实额度）。

    上游只给「当前剩余」一个数（`op_credit_summary.total_remaining_amount`，
    字符串；老字段 `total_remains_credit` / `opcredit_balance` 常为 0），没有
    总量/消费口径。沿用 Raccoon 的口径：`total=remaining`——有余额就是 100 分，
    0 才是耗尽；绝不把「没有总量」当成「未知」或「已耗尽」。

    `model_display` 里的 `access_state` 不在这里用：模型过滤在
    `fetch_models`，两者同一个 membership 响应但职责不同。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    summary = data.get("op_credit_summary")
    remaining: float | None = None
    free: float | None = None
    purchased: float | None = None
    if isinstance(summary, dict):
        remaining = _number(summary.get("total_remaining_amount"))
        free = _number(summary.get("free_remaining_amount"))
        purchased = _number(summary.get("purchased_remaining_amount"))
    if remaining is None:
        remaining = _number(data.get("total_remains_credit"))
    if remaining is None:
        remaining = _number(data.get("opcredit_balance"))
    if remaining is None:
        return None
    remaining = max(0.0, remaining)
    packages: list[dict[str, Any]] = []
    for name, amount in (("free", free), ("purchased", purchased)):
        if amount is not None and amount > 0:
            packages.append({"name": name, "total": amount, "used": 0.0})
    return Quota(remaining=remaining, total=remaining,
                 packages=packages or None, probed_at=int(time.time()))


def _quota_from_credits(pool: dict[str, Any]) -> Quota | None:
    """积分包 → Quota：免费账号没有 M Plan 窗口，积分余额就是额度。

    `total_credits` / `remaining_credits` 是开放平台自己的口径；总数缺失/为 0
    时返回 None（算不出比例，不能编一个 0 出来）。
    """
    total = _number(pool.get("total_credits"))
    remaining = _number(pool.get("remaining_credits"))
    if total is None or total <= 0 or remaining is None:
        return None
    return Quota(remaining=remaining, total=total,
                 probed_at=int(time.time()))


def _ensure_thinking(body: dict[str, Any], payload: dict[str, Any],
                     model: str) -> None:
    """补 `thinking`：forced_on 模型不带它会被上游当「关闭思考」回 400。

    调用方显式给了对象就原样透传（是否合法由上游判断）；没给时只对已知
    必须开启的模型补 `{"type": "adaptive"}`，不给未知/自定义模型乱加字段。
    """
    explicit = payload.get("thinking")
    if isinstance(explicit, dict):
        body["thinking"] = dict(explicit)
    elif model.strip().lower() in _ADAPTIVE_THINKING_MODELS:
        body["thinking"] = {"type": "adaptive"}


def _path_with_query(path: str, query: dict[str, str]) -> str:
    """签名用的 `pathname?query`（与真正发出去的 query 同源，同一份字典）。"""
    return f"{path}?{urlencode(query)}"


#: 上游 `workspace_type` 里「个人空间」的取值（官方
#: `subscription-quota/projection.ts::personalWorkspace` 判的是数字 `0`）。
_PERSONAL_WORKSPACE_TYPE = 0


def _personal_workspace(body: dict[str, Any]) -> dict[str, Any] | None:
    """`get_user_extra_info` → 个人 workspace 条目。

    上游判据是 `workspace_type === 0`（数字），字段名是 `workspace_id`；
    为了容错额外接受 `personal` 文案与 `id` 别名，但**不**因为「只有一个
    workspace」就随便取——团队空间也可能只有一个，取错会把别人组的额度
    当成自己的。
    """
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, list):
        return None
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
            return item
    return None


def _personal_workspace_id(body: dict[str, Any]) -> str:
    """个人 workspace id（找不到个人空间返回空串）。"""
    item = _personal_workspace(body)
    if item is None:
        return ""
    return _text(item.get("workspace_id")) or _text(item.get("id"))


def _personal_workspace_group_id(body: dict[str, Any]) -> str:
    """个人 workspace 条目内嵌的 `membership.op_group_id`（上游优先来源）。"""
    item = _personal_workspace(body)
    return _group_id_from(item) if item is not None else ""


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


def _number(value: Any) -> float | None:
    """数字或数字字符串（上游部分字段用字符串下发）。"""
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return _num(value)


def _percent(value: Any) -> float | None:
    """百分比：接受数字与 `"19%"` 字符串（老协议用字符串下发）。"""
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%").strip())
        except ValueError:
            return None
    return _num(value)


#: `current_<kind>_status` 里表示「不限量」的取值（官方 `status === 3`）。
_QUOTA_UNLIMITED_STATUS = 3


def _window_percent(item: dict[str, Any], prefix: str) -> float | None:
    """一个额度窗口的剩余百分比（`None` = 该窗口没有可用口径）。

    上游口径（`tui/src/account/matrix-account-client.ts::readQuotaWindow`）：

    * `current_<kind>_status == 3` → 不限量（这里返回 100）；
    * 优先 `current_<kind>_remaining_percent`（数字或 `"90%"`）；
    * 老协议可能只给 `current_<kind>_used_percent`（`"19%"`），换算成剩余；
    * 再回落 `current_<kind>_usage_count / current_<kind>_total_count`
      ——**`usage_count` 在这套协议里表示「剩余量」**，与名字直觉相反。
    """
    status = _num(item.get(f"{prefix}_status"))
    if status == _QUOTA_UNLIMITED_STATUS:
        return 100.0
    explicit = _percent(item.get(f"{prefix}_remaining_percent"))
    if explicit is not None:
        return min(100.0, max(0.0, explicit))
    used = _percent(item.get(f"{prefix}_used_percent"))
    if used is not None:
        return min(100.0, max(0.0, 100.0 - used))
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
    "EP_MODELS",
    "EP_REMAINS",
    "EP_SIGNIN_CLAIM",
    "EP_SIGNIN_STATUS",
    "EP_TOKEN",
    "EP_CREDIT_DETAILS",
    "EP_TOKEN_PLAN_CREDIT",
    "EP_TOKEN_PLAN_REMAINS",
    "MAVIS_HOSTS",
    "MAVIS_ROOT",
    "MODELS_ROOT",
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
