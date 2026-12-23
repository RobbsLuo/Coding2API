"""小浣熊上游客户端 + Provider 实现。

标准 OpenAI 协议，只有三处渠道私有：Bearer 是网页会话 JWT、免费档看
`billing_effective_multiplier`、未知模型会静默回落（用上游回显的 `model`
兜住）。额度按请求扣积分（每笔 1 分，与 token 量无关）。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

import httpx

from ...engine.sse import iter_frames
from ...provider import base
from ...provider.base import ActivityResult, CheckinResult, ErrKind, Event, Model, Quota
from ...tasks.pacer import paced
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from . import activity as raccoon_activity
from . import captcha_bridge as raccoon_captcha_bridge
from . import credential as raccoon_credential
from . import events as raccoon_events
from . import login as raccoon_login
from .credential import RaccoonCredential

#: 上游主机（网页与 API 同域）
RACCOON_HOST = "https://xiaohuanxiong.com"
EP_CHAT = "/api/web/llm/v2/chat/completions"
EP_MODELS = "/api/web/llm/v2/model_catalog"
EP_BALANCE = "/api/web/points/v1/balance"
EP_BILLS = "/api/web/points/v2/bills"
#: 每日积分领取（2026-12 起上游现行签到方式）：官方前端先 prepare 拿
#: `claim_token`，再用 `{claim_token, captcha_param}` 领；`captcha_param` 来自
#: 阿里云滑块。主服务签到不再调用这两个端点（纯后端必回 1000201），只保留低层
#: client 方法，实际领取由 `bridge/raccoon_captcha` 走官方网页完成。
EP_DAILY_CLAIM_PREPARE = "/api/web/points/v2/daily-claim/prepare"
EP_DAILY_CLAIM = "/api/web/points/v2/daily-claim"
#: 侧车每日最多尝试次数：每次都要用手机号 + 密码新登录，登录被拒会单独停手；
#: 其它瞬时失败（浏览器崩溃 / 滑块刷新）留 2 次重试，避免一天反复登录放大风控。
_BRIDGE_MAX_ATTEMPTS_PER_DAY = 3
#: 流水过滤口径：`all` 混消费；`income` 只留发放（签到/到期阶梯用后者）
BILL_TYPE_ALL = "all"
BILL_TYPE_INCOME = "income"
EP_HEARTBEAT = "/api/web/auth/v1/devices_current_heartbeat"
#: 网页会话级「页面访问」：每日积分延期/账单物化的触发点（心跳不算）
EP_USER_INFO = "/api/web/auth/v1/user_info"
#: 密码登录（**现行**）：`{nation_code, phone, password}`，后两者 AES-CFB 加密
#: （见 `login.py`）。`nation_code` 带 `+` 前缀（`"+86"`），与旧接口不同。
#:
#: 2026-11-19 更正：浏览器前端早已改用 IAM 登录链路，旧的
#: `POST /api/web/auth/v1/login_with_password` 虽然仍回 200 并给出可用 token，
#: 但**不再补发当天 `daily_grant`**——这是「按需登录成功却依然没积分」的根因。
EP_LOGIN = "/api/iam/v1/auth/login/password/phone"
#: IAM 登录后的**必需**一步：不确认的 token 打任何 `/api/web/*` 都回
#: `400 200901 iam_confirm_required`（实测 2026-11-19）。浏览器在拿到 token 后
#: 立刻发这一枪，之后才去 `user_info`。
EP_IAM_CONFIRM = "/api/web/auth/v1/iam/confirm"
#: 设备绑定：浏览器登录后立刻调用，把**新会话**绑到当前设备上。不绑的会话是
#: `session_without_bound_device`（`trusted=false`），心跳恒 400，也不能延期。
EP_BIND_DEVICE = "/api/web/auth/v1/devices_current_bind"
#: 网页应用首页（`/work` 产品）。积分**真正入账**发生在这个页面启动时：
#: 2026-11-19 实测 0347e5 用 IAM 登录后 7 分钟仍无 `daily_grant`，一打开
#: `/work/home` 就在 09:48:16 到账；834993 同样在页面加载 6 秒后到账。
#: 只打 `user_info`/`balance` 复现不出来（见 `activity.py` 模块文档）。
EP_PAGE_HOME = "/work/home?lang=zh"
#: 页面启动时前端依次拉的几个接口，按浏览器实测顺序串起来（都幂等只读）。
EP_AGREEMENT_CHECK = "/api/iam/v1/products/work/agreement/check"
EP_OFFICE_SETTING = "/api/web/office/v3/setting_info"
EP_ONLINE_ACTIVITY = "/api/web/office/v3/online_activities/current"
#: 活动上报（`event_name=activity`），前端每次页面加载都打；`machine_id` 是
#: 官方 bundle 里写死的常量，照抄即可（服务端按它识别「真人客户端」）。
EP_METRICS = "/api/web/b/v1/m"
PAGE_MACHINE_ID = ("simulator-f31d2afc795804bbff66711fdc50fd44228798698e70"
                   "438c70d4ba1501b248b8")

#: 官方 LLM 子进程的 User-Agent（openai SDK 形态）；不带也不影响调用，
#: 带上只是为了不把自己标成脚本——本渠道没有其它指纹伪装。
OFFICIAL_UA = "AsyncOpenAI/Python 2.8.0"
#: 登录请求单独用浏览器 UA：这是网页表单的真实来源，用 SDK UA 提交登录态
#: 没有先例，换来的是额外的风控风险，不值得省。
LOGIN_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")


def prepare_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """下游请求体 → 上游请求体：深拷 messages、写死 model、强制 stream。

    `messages` 必须深拷贝：下游可能原地改写，不能穿透回引擎持有的
    `request.raw`（会话粘性指纹与续写都读它）。非流式由引擎聚合，故 `stream`
    无条件置 true——与其余渠道同口径，少一条分支。
    """
    body = dict(payload)
    body["messages"] = copy.deepcopy(payload.get("messages"))
    base.normalize_developer_role(body["messages"])
    body["model"] = model
    body["stream"] = True
    _apply_sampling_constraints(body, model)
    return body


#: Kimi-K3 采样参数约束：仅当请求体**显式包含**该键且数值不等于期望值时才改写。
#: 未提供不新增；bool / 非数值不处理；其他模型不动。
_KIMI_K3_CONSTRAINTS: dict[str, float | int] = {
    "top_p": 0.95, "presence_penalty": 0, "frequency_penalty": 0,
}

#: 模型名分段归一分隔符：下划线 / 点 / 空白统一成连字符（小写在前）。
_MODEL_SEP = re.compile(r"[_.\s]+")


def _is_kimi_k3(model: str) -> bool:
    """`model` 是否 Kimi-K3：按**规范化后的独立分段**判定，不做子串包含。

    先规范化模型名：小写、去掉渠道 / 厂商前缀（路径 `vendor/model` 与冒号
    `vendor:model` 取末段，小浣熊的 `sn-` 厂商前缀），再把 `_` / `.` / 空白
    统一成连字符。**只有**规范化后等于 `kimi-k3` 或以 `kimi-k3-` 开头（版本 /
    变体后缀）才算命中——`kimi-k30`、`kimi-k3x`、`not-kimi-k3`、
    `my-kimi-k3-old` 这些只含子串的名字不会被误判改写采样参数。
    """
    name = str(model or "").strip().lower()
    name = name.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if name.startswith("sn-"):
        name = name[len("sn-"):]
    name = _MODEL_SEP.sub("-", name)
    return name == "kimi-k3" or name.startswith("kimi-k3-")


def _apply_sampling_constraints(body: dict[str, Any], model: str) -> None:
    """按模型名改写已知采样参数约束（Kimi-K3 只认 `top_p=0.95`、惩罚项 0）。"""
    if not _is_kimi_k3(model):
        return
    for key, want in _KIMI_K3_CONSTRAINTS.items():
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if float(value) != float(want):
            body[key] = want


def request_headers(token: str, *, accept: str = "text/event-stream",
                    device_id: str = "", origin: str = RACCOON_HOST) -> dict[str, str]:
    """上游请求头。

    `device_id` 给定时补上浏览器那组客户端头（`x-client-*` 等）。

    **模型调用必须带**（2026-11-23 上游实测根因，见 docs/.scan 与
    llm011/buddy-proxy 的 `raccoon/upstream.py`）：设备绑定成功后上游按设备认
    会话，聊天请求却不声明自己属于那台设备，等于「已绑定设备 + 一个不带设备
    标识的陌生会话在调模型」——正是 200108/200109 风控要抓的形态。补齐后
    同一账号实测恢复 200。

    头名与 `activity.heartbeat_headers` / `page_boot` 用**同一套值**：两边不
    一致时上游会认为是两台设备，等于自己把绑定作废。
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": OFFICIAL_UA,
    }
    if device_id:
        headers.update({
            "Accept-Language": "zh-CN,zh;q=0.9",
            "x-client-device-id": device_id,
            "x-client-platform": "web",
            "x-client-version": "156.0.0.0",
            "x-raccoon-language": "zh",
            "Origin": origin,
            "Referer": f"{origin}/work/home?lang=zh",
        })
    return headers


def bind_device_body(device_id: str) -> dict[str, Any]:
    """设备绑定的请求体（字段名与枚举值都是**上游契约**，改一个就绑不上）。

    2026-11-30 实测对齐（llm011/buddy-proxy 的 `raccoon/upstream.py`
    `bind_device_body`，逐字段由上游报错反推出来的）：

    * `client_device_id_source` 要的是**来源枚举** `"web"`，不是设备 id。
      发成设备 id 时上游回 `param client_device_id_source ...`，绑定一直 400；
    * `push_permission` 只认 `"denied"`，`default` / `granted` 一律
      `invalid_push_endpoint`。

    绑定失败是**静默**的（调用方 `bind_device` 吞掉 4xx 返回 None），所以这两
    处错误不会报错、只会让会话一直停在未绑定态——而所有模型调用都来自未绑定
    会话，正是上游判 200108/200109 的理由。
    """
    return {
        "application": "web",
        "client_device_id": device_id,
        "client_device_id_source": "web",
        "client_platform": "web",
        "client_version": "156.0.0.0",
        "device_name": "MacBook Pro",
        "os": "macOS",
        "os_version": "15.5",
        "push_permission": "denied",
    }


class UpstreamHTTPError(base.UpstreamHTTPError):
    """上游非 2xx；`kind()` 走本渠道的状态码规则。

    `retry_at` 在这里补齐一次：`200108` 的恢复时刻由正文业务码算出（见
    `events.risk_control_retry_at`），否则调度器只能用它自己的 3h 下界。
    """

    classify_status = staticmethod(raccoon_events.classify_status)

    def __init__(self, status: int, body: bytes, *,
                 retry_at: int | None = None,
                 retry_after_seconds: float | None = None) -> None:
        if retry_at is None:
            now = int(time.time())
            hint = raccoon_events.risk_control_retry_at(body, now)
            if hint is not None:
                retry_at = hint
                retry_after_seconds = float(hint - now)
        super().__init__(status, body, retry_at=retry_at,
                         retry_after_seconds=retry_after_seconds)


class UpstreamProtocolViolation(base.UpstreamProtocolViolation):
    """上游返回了本渠道约定之外的东西（模型回显不一致等）。"""


class LoginRejected(base.UpstreamReloginRequired):
    """密码登录被上游拒绝（账号密码错 / 格式不符）。

    继承 `UpstreamReloginRequired` 是刻意的：这类失败**重试无意义**，再试只会
    累积风控与锁定风险。签到任务捕获它之后把凭证标成「需重新登录」并停手，
    与「刷新令牌已作废」同一处置（见 `tasks/refresh.py` 的同名分支）。
    """


class DailyClaimRejected(RuntimeError):
    """每日积分领取被上游按业务码拒绝（验证码 / 已领 / 过期…）。

    `code` 保留上游业务码（1000201~1000207），由 `activity.daily_claim_failure`
    翻译成「成功（已领）/ 需网页端手动领 / 稍后重试」三类结论。
    """

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(f"daily claim rejected: {code}")


def _nonzero_code(data: Any) -> int | None:
    """响应信封 `code` → 非零 int；缺失 / 0 / 非法一律 None（= 成功）。"""
    if not isinstance(data, dict):
        return None
    try:
        code = int(data.get("code"))
    except (TypeError, ValueError):
        return None
    return code or None


def _is_number(value: Any) -> bool:
    """积分字段：接受 int/float，排除 bool（`True` 会被当成 1）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# 设备绑定互斥（issue #57）：签到与活跃上报是两个并发循环（`tasks/runner.py`），
# 都会「读 user_info → 决定是否 bind」。不加锁时两边可能同时看到 unbound 并各
# 绑一次，上游对第二次回 `device_session_mismatch`，账号从此永久锁死。
# 按凭证 uid 分片；加锁后调用方必须**重读**会话再决定，否则等待者仍会重复 bind。
_BIND_LOCKS: dict[str, asyncio.Lock] = {}


def _bind_lock(key: str) -> asyncio.Lock:
    """取（或懒建）某凭证的绑定锁；key 为 uid，缺失时退化为 token。"""
    lock = _BIND_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _BIND_LOCKS[key] = lock
    return lock


class RaccoonClient(LazyClients):
    """上游 HTTP 客户端。host 可覆盖，便于测试与灰度。"""

    def __init__(
        self,
        *,
        host: str = RACCOON_HOST,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
    ) -> None:
        self.host = host.rstrip("/")
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy

    async def stream_chat(self, payload: dict[str, Any], model: str,
                          token: str, device_id: str = "") -> AsyncIterator[Event]:
        """POST chat/completions 并逐事件产出；非 2xx 抛 UpstreamHTTPError。

        **模型回显校验**：上游对未知模型名静默回落默认模型（实测 2026-11-04），
        首帧带 `model` 时立即比对，不一致抛协议违规——宁可这次请求失败，也不让
        客户端「问 A 答 B」。

        `device_id` 是**客户端设备 id**（`credential.derive_device_id` 派生的
        那个，绑定请求里发的也是它），不是上游分配的设备记录 id——后者发到
        `x-client-device-id` 上会被判 `device_session_mismatch`。
        """
        body = prepare_body(payload, model)
        expected = model.strip().lower()
        async with self._stream.stream(
            "POST", f"{self.host}{EP_CHAT}", json=body,
            headers=request_headers(token, device_id=device_id,
                                    origin=self.host),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in raccoon_events.parse_frame(frame):
                    echoed = event.model
                    if isinstance(echoed, str) and echoed.strip() \
                            and echoed.strip().lower() != expected:
                        raise UpstreamProtocolViolation(
                            f"model echo mismatch: asked {model!r}, "
                            f"upstream returned {echoed!r}")
                    yield event

    async def fetch_models(self, token: str) -> list[Model]:
        """GET 模型目录：一层的 `categories[].models[]`，按 id 去重。"""
        response = await self._short.get(
            f"{self.host}{EP_MODELS}",
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "models",
            message="non-JSON models response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        categories = payload.get("categories") if isinstance(payload, dict) else None
        if not isinstance(categories, list):
            raise UpstreamProtocolViolation("models response missing categories")
        models: dict[str, Model] = {}
        for category in categories:
            if not isinstance(category, dict):
                continue
            items = category.get("models")
            if not isinstance(items, list):
                continue
            for item in items:
                model = _model_from_item(item)
                if model is not None:
                    models.setdefault(model.id.lower(), model)
        if not models:
            raise UpstreamProtocolViolation("models api returned no models")
        return list(models.values())

    async def fetch_quota(self, token: str) -> Quota:
        """GET 积分余额 + 流水 → 额度（含四个池的明细与逐笔到期阶梯）。

        上游只给「当前可用」一个总数，没有总量/消费口径；`total=remaining`
        （健康度恒 100 直到 0）。**不编造**其它来源：日额度耗尽与余额耗尽是
        两回事，猜错会让调度把备用渠道误判为已耗尽。

        明细（`packages`）来自 balance 的四个池，逐笔到期（`expiry_ladder`）
        来自流水的 `daily_grant`——两者口径不同，不能互相换算，故分开取。
        流水失败**不影响**余额结论（余额是本接口的主要产物，到期阶梯只是
        调度排序的加分项）：流水拿不到就退化成「无阶梯」。
        """
        response = await self._short.get(
            f"{self.host}{EP_BALANCE}",
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "balance",
            message="non-JSON balance response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        points = payload.get("available_points") if isinstance(payload, dict) else None
        if not isinstance(points, (int, float)) or isinstance(points, bool):
            raise UpstreamProtocolViolation("balance response missing available_points")
        remaining = float(points)
        now = int(time.time())
        # 流水只取一次：明细（逐笔发放 + 到期）与到期阶梯同一份数据，避免
        # 两个请求之间上游又发了一笔导致面板与阶梯对不上。
        items = await self._fetch_income(token)
        packages = raccoon_activity.quota_packages(payload, items)
        # 阶梯与明细同源：组头「窗口内到期」按明细里每笔的**剩余**算，
        # 不再用「发放额」（那样会把已消耗的部分也算成将要过期）。
        ladder = raccoon_activity.ladder_from_packages(packages)
        return Quota(remaining=remaining, total=remaining, packages=packages or None,
                     expiry_ladder=ladder, probed_at=now)

    async def _fetch_income(self, token: str) -> list[Any] | None:
        """发放流水（`type=income`）；失败返回 None（不阻断额度探测）。"""
        try:
            return await self.fetch_bills(token, bill_type=BILL_TYPE_INCOME)
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return None

    async def fetch_bills(self, token: str,
                          limit: int = raccoon_activity.BILL_LOOKBACK,
                          bill_type: str = BILL_TYPE_ALL) -> list[Any]:
        """GET 积分流水（最近 `limit` 条）。

        `type` 是上游的**服务端过滤**：`all` 混着逐次调用的消费流水，
        `income` 只留发放（`daily_grant` / `reward_grant`）。签到与到期阶梯
        必须用 `income`——`all` 里消费占绝大多数，活跃账号的每日发放会被
        挤出条数窗口（实测 2026-11-10：055920 的 11-09 那笔排在第 62 条，
        60 条窗口里一条 grant 都看不到，于是误报「今日尚未发放」）。
        """
        response = await self._short.get(
            f"{self.host}{EP_BILLS}",
            params={"paging.limit": limit, "type": bill_type},
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "bills",
            message="non-JSON bills response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise UpstreamProtocolViolation("bills response missing items")
        return items

    async def fetch_daily_claim_state(self, token: str) -> dict[str, Any]:
        """GET `setting_info` → `data.daily_point_claim`（现行签到状态源）。

        上游已把每日积分从「当天登录自动补发」改成「网页端手动领取」：
        `status=claimable` 才表示今天还能领，`claimed` 表示已领。字段缺失
        （账号未灰度 / 上游改版）按协议违规上抛，调用方据此回落旧流水判定。
        """
        response = await self._short.get(
            f"{self.host}{EP_OFFICE_SETTING}",
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "setting_info",
            message="non-JSON setting_info response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        claim = payload.get("daily_point_claim") if isinstance(payload, dict) else None
        if not isinstance(claim, dict):
            raise UpstreamProtocolViolation("setting_info missing daily_point_claim")
        return claim

    async def prepare_daily_claim(self, token: str) -> dict[str, Any]:
        """POST `daily-claim/prepare`（空 body）→ `{claim_token, points}`。

        浏览器端紧接着用 `claim_token` 去领；`prepare` 本身不消耗领取资格。
        业务码非 0 时抛 `DailyClaimRejected`，调用方统一翻译。
        """
        response = await self._short.post(
            f"{self.host}{EP_DAILY_CLAIM_PREPARE}", json={},
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "daily-claim/prepare",
            message="non-JSON daily claim prepare response",
            violation_cls=UpstreamProtocolViolation)
        code = _nonzero_code(data)
        if code is not None:
            raise DailyClaimRejected(code)
        payload = data.get("data") if isinstance(data, dict) else None
        if not isinstance(payload, dict):
            raise UpstreamProtocolViolation("daily claim prepare missing data")
        claim_token = payload.get("claim_token")
        if not isinstance(claim_token, str) or not claim_token:
            raise UpstreamProtocolViolation("daily claim prepare missing claim_token")
        if not _is_number(payload.get("points")):
            raise UpstreamProtocolViolation("daily claim prepare missing points")
        return payload

    async def claim_daily_points(self, token: str, claim_token: str, *,
                                 captcha_param: str = "") -> dict[str, Any]:
        """POST `daily-claim` → 确认领取结果（`status=claimed` 才算成功）。

        `captcha_param` 是阿里云滑块产出的凭证；服务端拿不到，故默认发一个
        **非空占位值**（见 `activity.CLAIM_CAPTCHA_PLACEHOLDER`——空串会被上游
        判 `400 100000` 请求体非法，连验证码校验都到不了）。验证码类业务码
        （1000201/1000202）由调用方转成「需网页端手动领取」；`alreadyClaimed`
        （1000204）按已签到收口。
        """
        placeholder = captcha_param or raccoon_activity.CLAIM_CAPTCHA_PLACEHOLDER
        response = await self._short.post(
            f"{self.host}{EP_DAILY_CLAIM}",
            json={"claim_token": claim_token, "captcha_param": placeholder},
            headers=request_headers(token, accept="application/json"),
            timeout=15.0)
        data = await json_or_raise(
            response, UpstreamHTTPError, "daily-claim",
            message="non-JSON daily claim response",
            violation_cls=UpstreamProtocolViolation)
        code = _nonzero_code(data)
        if code is not None:
            raise DailyClaimRejected(code)
        payload = data.get("data") if isinstance(data, dict) else None
        if (not isinstance(payload, dict)
                or payload.get("status") != "claimed"
                or not _is_number(payload.get("granted_points"))
                or not _is_number(payload.get("available_points"))):
            raise UpstreamProtocolViolation("unconfirmed daily claim result")
        return payload

    async def visit(self, token: str) -> dict[str, Any]:
        """GET 网页会话 `user_info`：模拟一次页面访问（幂等、只读）。

        为什么仍然要它：**不是为了签出积分**（2026-11-18 复测：只拿旧 token 打
        `user_info` 不会补发 `daily_grant`，见 `activity.py` 模块文档），而是为了
        拿到 `trusted_device`——会话是否已被上游判为不可信、需不需要重登，只有
        这个接口会说。另有一个副作用：刷新设备/会话的 `last_seen_at`，让会话
        看起来仍是活的。积分补发只发生在**新登录会话**（`login()`）。
        """
        response = await self._short.get(
            f"{self.host}{EP_USER_INFO}",
            headers=request_headers(token, accept="application/json"))
        data = await json_or_raise(
            response, UpstreamHTTPError, "user_info",
            message="non-JSON user_info response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    async def heartbeat(self, token: str, device_id: str) -> dict[str, Any]:
        """POST 设备心跳（网页端真实接口，幂等）。

        缺 `x-client-*` 头族会回 `100002 params_invalid_error` /
        `param client headers required invalid`——实测 2026-11-04。
        """
        headers = request_headers(token, accept="application/json")
        headers.update(raccoon_activity.heartbeat_headers(device_id))
        response = await self._short.post(
            f"{self.host}{EP_HEARTBEAT}", headers=headers)
        data = await json_or_raise(
            response, UpstreamHTTPError, "heartbeat",
            message="non-JSON heartbeat response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        return payload if isinstance(payload, dict) else {}

    async def bind_device(self, token: str, device_id: str) -> dict[str, Any] | None:
        """把当前会话绑定到一台设备（浏览器登录后立刻做的动作，幂等）。

        为什么登录后必须绑：实测新登录的会话是 `session_without_bound_device`
        （`needs_bind=true`, `trusted=false`），此时心跳恒回
        `400 200811 device_bind_required`，且「当天登录后延期 7 天」的判定也
        不成立——浏览器正是靠这一步把会话变成 trusted。

        失败返回 None 而不是抛：绑定只影响「会话可信」，登录本身已经成功
        （token 能聊天、能触发当天补发），不该因为绑定失败把登录整体判负。
        """
        headers = request_headers(token, accept="application/json",
                                  device_id=device_id, origin=self.host)
        payload = bind_device_body(device_id)
        try:
            response = await self._short.post(
                f"{self.host}{EP_BIND_DEVICE}", json=payload, headers=headers)
        except httpx.HTTPError:
            return None
        if response.status_code >= 400:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        body = data.get("data") if isinstance(data, dict) else None
        return body if isinstance(body, dict) else {}

    async def login(self, phone: str, password: str) -> dict[str, Any]:
        """手机号 + 密码登录 → `{access_token, refresh_token}`（新会话）。

        走**现行 IAM 链路**：`POST /api/iam/v1/auth/login/password/phone` →
        `POST /api/web/auth/v1/iam/confirm`。加密口径见 `login.py`。

        为什么必须换链路（2026-11-19 实测，勿回退）：旧接口
        `login_with_password` 仍可用、仍发 token，但服务端**不再补发当天
        `daily_grant`**；换成 IAM 登录 + confirm 后同样的账号当天就能拿到 300。
        这解释了此前「自动登录成功、签到仍然没积分」。

        `refresh_token` 在网页会话下与 access 同源（实测 `POST /refresh` 原样
        换回同一张），故只取 `access_token`，不落 refresh。

        抛错口径：

        * 密码短于上游下限 → `LoginRejected`（本地拦，省一次必然被拒的请求）；
        * `401 AUTH_ACCOUNT_OR_PASSWORD_INVALID` / `400 COMMON_INVALID_ARGUMENT`
          → `LoginRejected`：**重试无意义**，只会累积风控与锁定风险；
        * 其余 4xx/5xx → `UpstreamHTTPError`（网络/上游故障，可稍后再试）。
        """
        if len(password) < raccoon_login.MIN_PASSWORD_LENGTH:
            raise LoginRejected(
                f"登录密码少于 {raccoon_login.MIN_PASSWORD_LENGTH} 位，"
                "上游不接受（密码错误或未设置密码请改用网页登录后重贴凭据）")
        body = {
            "nation_code": raccoon_login.NATION_CODE,
            "phone": raccoon_login.encrypt_param(
                raccoon_login.normalize_phone(phone)),
            "password": raccoon_login.encrypt_param(password),
        }
        response = await self._short.post(
            f"{self.host}{EP_LOGIN}", json=body,
            headers={"Content-Type": "application/json",
                     "Accept": "application/json",
                     "Accept-Language": "zh-Hans",
                     "Origin": self.host,
                     "Referer": f"{self.host}/login?lang=zh",
                     "User-Agent": LOGIN_UA})
        raw = await base.read_body_bounded(response)
        if response.status_code >= 400:
            # 账号密码错与参数格式错都属于「这张凭证自愈不了」，不能当网络故障
            # 反复重试——上游对连续失败会加验证码甚至锁号。
            lowered = raw.lower()
            if b"auth_account_or_password_invalid" in lowered \
                    or b"common_invalid_argument" in lowered:
                raise LoginRejected(
                    "上游拒绝登录（手机号或密码错误/格式不符）：请核对凭据里的 "
                    f"phone/password，或改用网页登录后重贴 token（原始响应：{raw[:160]!r}）")
            raise UpstreamHTTPError(response.status_code, raw)
        data = await json_or_raise(
            response, UpstreamHTTPError, "login",
            message="non-JSON login response",
            violation_cls=UpstreamProtocolViolation)
        payload = data.get("data") if isinstance(data, dict) else None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise UpstreamProtocolViolation("login response missing access_token")
        # IAM 确认是**必需**的：不确认的 token 打 `/api/web/*` 全 400
        # `200901 iam_confirm_required`，等于换了一张不能用的会话。
        await self.confirm_iam(token)
        return payload

    async def ensure_device(self, token: str, device_id: str, *,
                            bind: bool) -> str:
        """需要时把会话绑到设备，返回**本次请求该用的** device id。

        `bind=False` 原样返回（已绑会话：再报一个不同 id 会被判
        `device_session_mismatch` 永久锁死，见 `activity.session_needs_bind`）。

        `bind=True` 走 `devices_current_bind`，并**优先采用上游分配的 id**——
        上游首次绑定自己发一台，与传入值无关；后续心跳/页面启动都得沿用那台。

        ⚠ 上游分配的那个是**设备记录 id**（`dev<hex>-<uuid>`，58 字符），只能
        用于心跳与页面启动；聊天用的 `x-client-device-id` 必须是客户端自己派生
        的 `client_device_id`——把记录 id 发到聊天头上会被判
        `device_session_mismatch` → `suspicious` → 账号永久锁死（历史 bug，
        见 llm011/buddy-proxy 的 `raccoon/devices.py`）。故聊天路径不用本函数
        的返回值，直接用 `credential.derive_device_id(uid)`。

        绑定失败（返回 None / 缺 device_id）时退回传入值，不阻断调用方。
        """
        if not bind:
            return device_id
        bound = await self.bind_device(token, device_id)
        if isinstance(bound, dict):
            assigned = bound.get("device_id")
            if isinstance(assigned, str) and assigned:
                return assigned
        return device_id

    async def page_boot(self, token: str, device_id: str, *,
                        bind: bool = True) -> str:
        """模拟浏览器打开 `/work/home` 的启动序列 —— 每日积分的**实际入账点**。

        为什么登录之外还要这一步（2026-11-19 实测，勿删）：拿 IAM 登录得到的新
        会话只打 `user_info` / `balance`，当天 `daily_grant` 依然不来；把浏览器
        那个页面加载（首页 HTML + 一组启动 XHR + 活动上报）走一遍，积分就在几秒
        内入账。也就是说上游把「补发」挂在**页面启动**这一事件上，而不是登录本
        身——只做 login + bind 的旧实现因此长期「登录成功但没积分」。

        `bind` 默认 True（新登录会话必须绑一次）；已绑会话必须传 False，否则
        重复 bind 会把账号打成 `device_session_mismatch`（见 `ensure_device`）。

        全部幂等只读（`b/v1/m` 只是埋点）。**尽力而为**：每一步的失败都吞掉，
        因为签到判定仍以流水为准，这里失败最多是这一轮少到一笔，不该把登录整体
        判负。返回心跳实际使用的 device id，供调用方对齐后续请求。
        """
        headers = {**request_headers(token, accept="application/json"),
                   "Cookie": f"xhx_token={token}",
                   "Accept-Language": "zh-CN,zh;q=0.9",
                   "X-Client-Platform": "web",
                   "X-Client-Version": "156.0.0.0",
                   "X-Client-Device-ID": device_id,
                   "X-Raccoon-Language": "zh",
                   "Origin": self.host,
                   "Referer": f"{self.host}/work/home?lang=zh"}
        # ① 首页 HTML：真正的「页面加载」事件（SSR 侧才看得到浏览器会话）
        with contextlib.suppress(httpx.HTTPError):
            await self._short.get(f"{self.host}{EP_PAGE_HOME}",
                                  headers={**headers, "Accept": "text/html"})
        # ② 页面启动时的接口序列（顺序与浏览器实测一致）
        for path in (EP_AGREEMENT_CHECK, EP_OFFICE_SETTING, EP_ONLINE_ACTIVITY):
            with contextlib.suppress(httpx.HTTPError):
                await self._short.get(f"{self.host}{path}", headers=headers)
        # ③ 绑定（仅当上游说还差一次）+ 心跳：把会话变成 trusted，同日才认「登录过」
        device_id = await self.ensure_device(token, device_id, bind=bind)
        with contextlib.suppress(httpx.HTTPError):
            await self.heartbeat(token, device_id)
        # ④ 活动上报：`machine_id` 是官方 bundle 写死的常量
        with contextlib.suppress(httpx.HTTPError):
            await self._short.post(
                f"{self.host}{EP_METRICS}",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "common_header": {"client_agent": LOGIN_UA,
                                      "machine_id": PAGE_MACHINE_ID},
                    "metrics": [{"metric_type": "event", "event": {
                        "event_name": "activity",
                        "event_params": {"id": "1", "name": "activity",
                                         "prompt": str(int(time.time() * 1000))}}}],
                })
        return device_id

    async def confirm_iam(self, token: str) -> dict[str, Any]:
        """IAM 登录后确认（浏览器同款第二步，幂等）。

        不调这一步的会话对 `/api/web/*` 一律不可用（`400 200901
        iam_confirm_required`），签到/绑定/流水全部读不到。失败抛
        `UpstreamHTTPError`：确认不成功说明这次登录拿不到可用会话，调用方
        应把它当登录失败处理，而不是把半张会话落库。
        """
        response = await self._short.post(
            f"{self.host}{EP_IAM_CONFIRM}",
            json={"registration_attribution": {"registration_source": "web"}},
            headers={**request_headers(token, accept="application/json"),
                     "Origin": self.host,
                     "Referer": f"{self.host}/"})
        data = await json_or_raise(
            response, UpstreamHTTPError, "iam/confirm",
            message="non-JSON iam/confirm response",
            violation_cls=UpstreamProtocolViolation)
        return data if isinstance(data, dict) else {}


def _model_from_item(item: Any) -> Model | None:
    """目录条目 → 中立 Model；缺 id 的条目跳过。

    倍率取 `billing_effective_multiplier`（含限时优惠后的**实际**倍率）：
    0 就是免费（调度器会优先选），非 0 透传。上下文/输出上限上游不提供，
    留 None——**不猜**（本仓压缩只在有上限时才裁剪）。
    """
    if not isinstance(item, dict):
        return None
    model_id = item.get("name") or item.get("model_name")
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    tags = item.get("tags")
    tag_set = {str(tag).lower() for tag in tags} if isinstance(tags, list) else set()
    rate = item.get("billing_effective_multiplier")
    return Model(
        id=model_id.strip(),
        name=model_id.strip(),
        credit_rate=(float(rate)
                     if isinstance(rate, (int, float)) and not isinstance(rate, bool)
                     else None),
        supports_images=("vision" in tag_set) if tag_set else None,
        supports_tool_call=True,
        supports_reasoning=("reasoning" in tag_set) if tag_set else None,
    )


@dataclass(slots=True)
class RaccoonProvider:
    """Provider 协议实现。

    登录轨道不实现：凭证来自浏览器会话，只能由用户从 DevTools 复制后经
    「JSON 导入」录入（见 `credential.py`）。因此这里没有 `start_auth` /
    `poll_auth` / `complete_callback`——写了也只是永远不被调用的死代码；
    与 Zen/Kilo 的「按方法缺失自然跳过」同一分工。
    """

    client: RaccoonClient = field(default_factory=RaccoonClient)
    pacer: Any | None = None
    #: 可选验证码侧车基址（`bridge/raccoon_captcha`）。空 = 不启用；签到发现
    #: 可领取时只提示「需网页端手动领取」，不再向 `daily-claim` 发必败的裸领。
    captcha_bridge_url: str = ""
    #: 侧车每日尝试记录：uid/phone → (日期, 次数)。登录被拒单独记在下面。
    _bridge_attempts: dict[str, tuple[str, int]] = field(
        default_factory=dict, init=False, repr=False)
    _bridge_login_rejected: dict[str, str] = field(
        default_factory=dict, init=False, repr=False)

    id: str = "raccoon"
    #: 人工重置签到计数的作用域枚举（COD-205）：进程内 dict 只能清本进程（见
    #: `reset_checkin_attempts`）。只下发机器可读值，中文提示归 `web/src/i18n`。
    checkin_reset_scope: ClassVar[str] = "process_local"
    #: 出口是原生 OpenAI `chat/completions`：引擎据此在流式请求出站前补
    #: `stream_options.include_usage=true`（上游只在该字段存在时才回 usage，
    #: 见 `raccoon/events.py` 模块注释）。声明见
    #: `base.carries_openai_stream_options`。
    openai_stream_body: ClassVar[bool] = True
    # 最近一次目录里的模型（小写）；用于发请求前的廉价校验。空集表示还没拉过
    # 目录，放行（真实保护靠上游回显的 `model`）。`init=False` 让它不参与构造。
    known_models: set[str] = field(default_factory=set, init=False)

    def import_credential(self, raw: dict) -> dict:
        """导入入参 → 落库形态；token 为空直接报错（不让空凭证进池）。"""
        credential = RaccoonCredential.from_import(raw)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "missing access token: paste the xhx_token cookie value "
                "or {\"access_token\": \"...\"}")
        return credential.to_dict()

    def credential_expires_at(self, credential_data: dict) -> int:
        """JWT `exp`：供管理台提示「30 天后要重新取」；0 = 未知。"""
        return RaccoonCredential.from_dict(credential_data).expires_at

    async def _revisit(self, token: str) -> dict[str, Any] | None:
        """绑定锁内重读会话状态；失败返回 None（读不到 = 不盲绑）。"""
        try:
            return await self.client.visit(token)
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return None

    def set_login_secret(self, credential_data: dict, phone: str,
                         password: str) -> dict:
        """写入/清除按需登录用的手机号与密码（管理台入口在
        `PUT /api/credentials/{id}/login-secret`）。

        两个都空 = 清除（按需登录随之停用，签到回落到「需人工重登」提示）。
        只动这两个字段，其余凭证内容原样保留——运营改密码不该把 token 冲掉。
        """
        data = dict(credential_data)
        data["phone"] = phone
        data["password"] = password
        return data

    def preserve_on_import(self, previous: dict | None, incoming: dict) -> dict:
        """重新导入 token（=小浣熊的「重新登录」）时继承已存的手机号/密码。

        用户换 token 通常只从浏览器复制 `xhx_token`，导入框里不会带手机号与
        密码；若整份覆盖，`login_secret` 会被重算成空，按需登录静默失效
        （2026-12-03 045920 就是这样丢的）。只在**新数据没带**对应字段时继承
        旧值；要改密码或清除请走 `PUT /api/credentials/{id}/login-secret`。
        """
        merged = dict(incoming)
        previous = previous or {}
        for name in ("phone", "password"):
            if not merged.get(name) and previous.get(name):
                merged[name] = previous[name]
        return merged

    def classify(self, status: int, body: bytes) -> ErrKind:
        return raccoon_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return Quota(probe_failed=True, probed_at=int(time.time()))
        return await self.client.fetch_quota(credential.access_token)

    # ---------------------------------------------------------- 签到 / 活跃

    async def checkin(self, credential_data: dict) -> CheckinResult:
        """「签到」= 读 `daily_point_claim` → 可领时交给侧车真实领取。

        2026-12 起上游改成网页端手动领取（见 `activity.py` 模块文档）：先读
        `setting_info.daily_point_claim`；`claimable` 时不再由主服务发
        `daily-claim`（带占位值也必回 1000201），只交给可选侧车登录官方网页
        点按钮完成。没有侧车 / 缺登录凭据就明确报「需在网页端手动领取」并推
        次日，不每轮空锤。

        注意**不能**回成功：只有 `status=claimed` / `alreadyClaimed` 才算签过。
        上游 `503 1000208 claim_busy` 是常态，按失败 + 半小时重试收口。

        `setting_info` 没有该字段（未灰度 / 老账号）时回落 `_legacy_checkin`
        的流水判定，灰度期两套口径都能用。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return CheckinResult(ok=False, message="凭证缺少 token")
        state = await self._daily_claim_state(credential.access_token)
        if state is not None:
            return await self._checkin_daily_claim(state, credential)
        return await self._legacy_checkin(credential)

    async def _daily_claim_state(self, token: str) -> dict[str, Any] | None:
        """读现行领取状态；读不到 / 未灰度 / 功能关闭 → None（回落旧流水）。"""
        try:
            state = await self.client.fetch_daily_claim_state(token)
        except (UpstreamHTTPError, UpstreamProtocolViolation):
            return None
        if not isinstance(state, dict) or not state:
            return None
        if state.get("enabled") is False:
            return None
        return state

    async def _checkin_daily_claim(self, state: dict[str, Any],
                                   credential: RaccoonCredential) -> CheckinResult:
        """按 `daily_point_claim` 领一次；没有可用侧车就只提示手动领取。

        2026-12 起滑块验证与领取写死在官方前端的同一个回调里（见
        `activity.py`），主服务自己发 `daily-claim` 必然 `1000201`，且每天一次
        必败请求正是上游风控最容易识别的形态。故这里**不再裸领**：

        * 配置了侧车且凭证带手机号/密码 → 交给侧车登录网页真实领取；
        * 没有侧车 / 缺登录凭据 → 直接报「需网页端手动领取」，推到次日窗口；
        * 侧车登录被拒 → 当天停手，提示重新登录。
        """
        early = raccoon_activity.daily_claim_state_result(state)
        if early is not None:
            return early
        now = raccoon_activity.now_cst()
        outcome = await self._claim_via_bridge(credential, now)
        if outcome is not None:
            return outcome
        return CheckinResult(
            ok=False, retry_at=raccoon_activity.next_claim_window(now),
            manual_required=True,
            message="需在网页端手动领取每日积分"
                    "（未配置自动领取侧车或凭证未存手机号/密码）")

    def reset_checkin_attempts(self, credential_data: dict) -> tuple[tuple[str, int], str]:
        """管理台「立即签到」前清零当日的侧车尝试计数与「登录被拒」标记。

        `_BRIDGE_MAX_ATTEMPTS_PER_DAY` 是给**自动**签到防「密码登录轰炸」用的；
        人工点击是显式意图，且用户往往正是刚改过密码才来点，理应能立即重试。
        不碰上游。

        **仅清本进程状态**（COD-190）：`_bridge_attempts` / `_bridge_login_rejected`
        是进程内 dict，多进程 / sidecar 部署下管理台与签到 worker 若不在同一
        进程，这里清不到对侧那份计数，「次数已用完」仍可能复现——需重启对应
        签到 worker 才彻底清空。跨进程共享状态是独立议题（不引入 Redis / 广播）。

        返回 `((日期, 次数), 登录被拒日期)` 的重置前快照（无记录为空串 / 0），
        供调用方写审计：事后能判断是否还有另一进程在计数。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        key = credential.uid or credential.phone
        if not key:
            return (("", 0), "")
        attempts = self._bridge_attempts.pop(key, ("", 0))
        rejected = self._bridge_login_rejected.pop(key, "")
        return attempts, rejected

    async def _claim_via_bridge(self, credential: RaccoonCredential,
                                now: datetime) -> CheckinResult | None:
        """让侧车完整领一次；不适用（未配置 / 无登录凭据）时返回 None。

        侧车自己发 prepare 与 claim，故这里不走 `claim_token` 那条路：官方前端
        也是自己 prepare 完立刻领，中间不留空档给别的调用方抢名额。
        """
        if not self.captcha_bridge_url:
            return None
        if not credential.phone or not credential.password:
            return None
        key = credential.uid or credential.phone
        day = now.astimezone(raccoon_activity.CST).date().isoformat()
        if self._bridge_login_rejected.get(key) == day:
            return CheckinResult(
                ok=False, retry_at=raccoon_activity.next_claim_window(now),
                message="侧车登录被上游拒绝，今日不再自动尝试；"
                        "请在网页端重新登录后再试")
        stored_day, attempts = self._bridge_attempts.get(key, ("", 0))
        if stored_day != day:
            attempts = 0
        if attempts >= _BRIDGE_MAX_ATTEMPTS_PER_DAY:
            return CheckinResult(
                ok=False, retry_at=raccoon_activity.next_claim_window(now),
                message="今日自动领取尝试次数已用完，需在网页端手动领取")
        self._bridge_attempts[key] = (day, attempts + 1)

        claim = await raccoon_captcha_bridge.claim_via_bridge(
            self.captcha_bridge_url, credential.phone, credential.password)
        if claim.ok:
            self._bridge_attempts.pop(key, None)
            self._bridge_login_rejected.pop(key, None)
            return self._bridge_success(claim)
        if claim.kind == "login_rejected":
            self._bridge_login_rejected[key] = day
            return CheckinResult(
                ok=False, retry_at=raccoon_activity.next_claim_window(now),
                message="侧车登录被上游拒绝，需在网页端重新登录后再试")
        # 上游业务码明确的失败：沿用签到原有的退避表（busy 30m / 验证码次日 /
        # 过期 10m / 已知错误 10m；1000204 已领会直接收口成功）。
        if claim.kind in {"busy", "captcha_failed", "expired", "rejected"}:
            code = claim.code or {
                "busy": 1000208,
                "captcha_failed": 1000201,
                "expired": 1000207,
            }.get(claim.kind)
            if code is not None:
                return raccoon_activity.daily_claim_failure(
                    frozenset({code}), now=now)
        detail = claim.message or claim.kind or "未知原因"
        return CheckinResult(
            ok=False, message=f"领取侧车失败（{detail}），稍后重试")

    @staticmethod
    def _bridge_success(claim: raccoon_captcha_bridge.BridgeClaim) -> CheckinResult:
        """侧车领取成功 → 签到结论；缺点数时按「已领」保守收口。"""
        if claim.already or claim.granted_points is None:
            return CheckinResult(ok=True, already_checked_in=True,
                                 message="今日已签到（每日积分已领取）")
        credit = float(claim.granted_points)
        expire = raccoon_activity.parse_iso(claim.expire_at)
        suffix = ""
        if expire is not None:
            suffix = f"（{expire.astimezone(raccoon_activity.CST):%Y-%m-%d} 到期）"
        return CheckinResult(ok=True, credit=credit, already_checked_in=False,
                             message=f"每日积分 +{credit:g}{suffix}")

    async def _legacy_checkin(self, credential: RaccoonCredential) -> CheckinResult:
        """未灰度账号的旧口径：页面访问 + （未到账时）页面启动 + 流水核对。

        上游没有领取接口（见 `activity.py` 模块文档），故本方法是**幂等只读**
        的组合：`user_info`（顺带读会话信任状态）→ bills 先看今天有没有 →
        没有就走一遍 `page_boot`（浏览器打开 `/work/home` 的启动序列，每日积分
        的**实际入账点**）→ 再读 bills 核对。只认流水，不看 HTTP 200。

        **不能把「账户里还有旧积分」当今天已签**：上游当天没登录就不会补发
        `daily_grant`（2026-11-18 复测，见 `activity.py`）。

        页面访问失败不阻断核对：签到本身还带了余额与流水两个请求，只要流水能
        读出来就照样能判定；失败原因会经 `user_info` 的 `trusted_device` 反映。
        """
        started = time.time()
        # ① 页面级访问，同时拿到会话信任状态（需重登的唯一机器可读信号）
        user_info: dict[str, Any] | None = None
        with contextlib.suppress(UpstreamHTTPError, UpstreamProtocolViolation):
            user_info = await self.client.visit(credential.access_token)
        # ② 先看今天到底有没有到账：已有就直接判定，不白走一遍页面启动
        #    （页面启动有 5~6 个请求，签到每小时一轮，不该每轮都打）
        items: list[Any] | None = None
        with contextlib.suppress(UpstreamHTTPError, UpstreamProtocolViolation):
            items = await self.client.fetch_bills(credential.access_token,
                                                  bill_type=BILL_TYPE_INCOME)
        if items is not None and raccoon_activity.pick_today_grant(
                items, raccoon_activity.now_cst()) is not None:
            return raccoon_activity.checkin_result(
                items, started, user_info=user_info)
        # ③ 还没到账 → 补一遍**页面启动**（每日积分的实际入账点，见
        #    `client.page_boot`）。这一步而不是「重新登录」才是当天已登录却没
        #    拿到积分时的正解：token 有效时新登录未必被上游当作「又一天登录」。
        #
        #    设备 id 与「要不要绑」都由上游的 `trusted_device` 决定（issue #57）：
        #    * 已 bound → 沿用上游那台，**绝不再 bind**（重复 bind 会判
        #      `device_session_mismatch` 永久锁死）；
        #    * unbound → 绑一次即 trusted，这才是新导入账号的自愈路径；
        #    * `user_info` 读不到（visit 失败）→ 不盲绑，只用派生 id 打心跳。
        if not raccoon_activity.session_needs_relogin(user_info) \
                and credential.uid:
            device_id = (raccoon_activity.bound_device_id(user_info)
                         or raccoon_credential.derive_device_id(credential.uid))
            bind = raccoon_activity.session_needs_bind(user_info)
            if bind:
                # 与活跃上报并发时只能有一个循环 bind（issue #57）：加锁后重读
                # 会话，若别的循环已经绑好就只打心跳、不再重复绑定。
                async with _bind_lock(credential.uid):
                    fresh = await self._revisit(credential.access_token)
                    # 重读失败不等于「已绑好」：保持首次判定，绝不因为一次
                    # 读失败把该绑的会话拖成永久 unbound。
                    bind = (raccoon_activity.session_needs_bind(fresh)
                            if fresh is not None else True)
                    if fresh is not None:
                        device_id = (raccoon_activity.bound_device_id(fresh)
                                     or device_id)
                    with contextlib.suppress(httpx.HTTPError):
                        await self.client.page_boot(
                            credential.access_token, device_id, bind=bind)
            else:
                with contextlib.suppress(httpx.HTTPError):
                    await self.client.page_boot(
                        credential.access_token, device_id, bind=False)
        # ④ 触达积分服务并重读流水核对（必须用 `income` 过滤——`all` 里消费
        #    流水占绝大多数，活跃账号的每日发放会被挤出条数窗口）。
        await self.client.fetch_quota(credential.access_token)
        try:
            items = await self.client.fetch_bills(credential.access_token,
                                                  bill_type=BILL_TYPE_INCOME)
        except UpstreamHTTPError as error:
            return CheckinResult(ok=False, message=f"流水查询失败（HTTP {error.status}）")
        except UpstreamProtocolViolation:
            return CheckinResult(ok=False, message="流水响应格式异常")
        return raccoon_activity.checkin_result(items, started, user_info=user_info)

    async def checkin_status(self, credential_data: dict) -> dict:
        """只读签到状态：优先读 `daily_point_claim`，未灰度时回落流水。

        与 `checkin` 同一口径——`status=claimed` 才算今天已签；`claimable`
        表示还没领，绝不拿「账户里还有旧积分」冒充今天已签。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return {"active": False, "today_checked_in": False}
        state = await self._daily_claim_state(credential.access_token)
        if state is not None:
            status = state.get("status")
            claimed = status == raccoon_activity.CLAIM_STATUS_CLAIMED
            return {
                "active": True,
                "today_checked_in": claimed,
                "today_credit": (raccoon_activity.daily_claim_points(state)
                                 if claimed else None),
                "activity_name": "每日积分（网页端领取）",
            }
        items = await self.client.fetch_bills(credential.access_token,
                                              bill_type=BILL_TYPE_INCOME)
        row = raccoon_activity.pick_today_grant(items, raccoon_activity.now_cst())
        credit = float(row.get("points") or 0) if row is not None else None
        return {
            "active": True,
            "today_checked_in": credit is not None,
            "today_credit": credit,
            "activity_name": "每日积分（当天网页登录后发放）",
        }

    def checkin_scope(self, credential_data: dict) -> str:
        """签到隔离键：uid；身份未知返回空串（调用方回落凭证 ID）。

        与 CodeArts / Qoder 同取向：返回空串而非 `raccoon|`——后者会让同渠道
        所有身份未知的凭证算出同一 scope，`CheckinTask` 的 seen 集合只跑第一个。
        """
        uid = RaccoonCredential.from_dict(credential_data).uid
        return f"raccoon|{uid}" if uid else ""

    async def relogin(self, credential_data: dict) -> dict[str, Any] | None:
        """按需登录：手机号 + 密码换一份**新会话**凭据（没有登录凭据时返回 None）。

        为什么需要它：会话过期 / 设备被判定异常时，旧 token 无论怎么访问都
        不会自愈（见 `activity.py`）。`RefreshTask` 的 refresh 轨道在这里没用
        ——`/refresh` 只是原样换回同一张 token（sid 与 iat 都不变，实测），
        产生不了「新登录」这一事件。所以只能真登录。

        **登录本身不再补发每日积分**（2026-12 起改为网页端手动领取，见
        `activity.py` 模块文档）；登录的意义是恢复一份可用会话，签到随后按
        `daily_point_claim` 走 prepare + claim。

        **登录链路必须是 IAM 那条**（`client.login` 内部已含 `iam/confirm`）：
        旧的 `login_with_password` 能换 token 但拿不到可用会话，2026-11-19
        三大号「自动登录成功、签到仍无积分」就是栽在这上面。

        返回的 dict 沿用落库形态并保留 `phone` / `password`（否则下一次按需登录
        就没凭据了）；`uid` / `nickname` / `expires_at` 从新 token 的 claims 重解。

        `LoginRejected`（账号密码错/格式不符）向上抛：调用方应把凭证标成
        「需重新登录」并停止重试，避免连续失败把账号打进风控或锁号。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.phone or not credential.password:
            return None
        payload = await self.client.login(credential.phone, credential.password)
        refreshed = RaccoonCredential.from_import({
            "access_token": payload["access_token"],
            "phone": credential.phone,
            "password": credential.password,
            "nickname": credential.nickname,
        })
        # 登录后走一遍**页面启动**（浏览器同款流程）：绑设备 + 首页加载 + 活动
        # 上报。只 bind 不加载页面的会话 trusted 虽为 true，当天积分仍不到账
        # （2026-11-19 实测）；页面启动失败不判登录失败（token 已可用）。
        # 新登录会话天然是 `unbound`，故这里保持 `bind=True`（绑一次即 trusted）。
        if refreshed.uid:
            await self.client.page_boot(
                refreshed.access_token,
                raccoon_credential.derive_device_id(refreshed.uid))
        return refreshed.to_dict()

    async def activity(self, credential_data: dict) -> ActivityResult:
        """活跃上报：页面访问 + 设备心跳（都幂等、只读）。

        心跳只刷新设备 `last_seen_at`；`user_info` 的 `trusted_device` 才是会话
        状态的真相（`needs_relogin` / `device_bind_state`）。进入
        `device_session_mismatch` 后心跳恒回 `400 200811 device_bind_required`，
        而该状态**无法自愈**（`devices_current_bind` 同样 400、`refresh` 只换同一
        张 token）——只能让用户在网页重新登录后重新导入，故这里点名说出来，
        而不是回一句「心跳失败（HTTP 400）」。
        """
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            return ActivityResult(ok=False, message="凭证缺少 token")
        token = credential.access_token
        visit_error: str | None = None
        user_info: dict[str, Any] | None = None
        try:
            user_info = await self.client.visit(token)
        except UpstreamHTTPError as error:
            visit_error = f"页面访问失败（HTTP {error.status}）"
        except UpstreamProtocolViolation:
            visit_error = "页面访问响应格式异常"
        relogin = raccoon_activity.session_needs_relogin(user_info)
        if relogin:
            # 心跳在这种会话下必然 400：不再白发一次，直接报可操作原因。
            # 走到这里说明 visit 成功并拿到了 trusted_device，故没有 visit_error
            # 可拼（visit 抛异常时 user_info 为空，relogin 也必为空）。
            return ActivityResult(ok=False, user_id=credential.uid, message=relogin)
        # 设备 id 与签到同一口径：已绑沿用上游那台；unbound 先绑一次（心跳在
        # 未绑会话下必然 400，绑定才是自愈路径，见 `activity.session_needs_bind`）。
        device_id = (raccoon_activity.bound_device_id(user_info)
                     or raccoon_credential.derive_device_id(credential.uid))
        if raccoon_activity.session_needs_bind(user_info):
            # 与签到并发时只能有一个循环 bind（issue #57）：加锁后重读会话。
            async with _bind_lock(credential.uid or token):
                fresh = await self._revisit(token)
                still_unbound = (raccoon_activity.session_needs_bind(fresh)
                                 if fresh is not None else True)
                if fresh is not None:
                    device_id = (raccoon_activity.bound_device_id(fresh)
                                 or device_id)
                if still_unbound:
                    device_id = await self.client.ensure_device(
                        token, device_id, bind=True)
        try:
            payload = await self.client.heartbeat(token, device_id)
        except UpstreamHTTPError as error:
            message = f"心跳失败（HTTP {error.status}）"
            if raccoon_activity.heartbeat_needs_relogin(error.body):
                message += f"；{raccoon_activity.RELOGIN_HINT}"
            if visit_error:
                message += f"；{visit_error}"
            return ActivityResult(ok=False, message=message)
        except UpstreamProtocolViolation:
            message = "心跳响应格式异常"
            if visit_error:
                message += f"；{visit_error}"
            return ActivityResult(ok=False, message=message)
        seen = payload.get("last_seen_at")
        trusted = payload.get("trusted_device")
        detail = "设备心跳已上报"
        if isinstance(seen, str) and seen:
            detail += f"（上游 last_seen_at={seen}）"
        if trusted is False:
            detail += f"；{raccoon_activity.RELOGIN_HINT}"
        if visit_error:
            return ActivityResult(ok=False, user_id=credential.uid,
                                  message=f"{visit_error}；{detail}")
        return ActivityResult(ok=True, message=f"页面访问已上报；{detail}",
                              user_id=credential.uid)

    def activity_scope(self, credential_data: dict) -> str:
        """活跃上报隔离键：uid（同账号多凭证共享「每天一次」）。"""
        uid = RaccoonCredential.from_dict(credential_data).uid
        return f"raccoon|{uid}" if uid else ""

    async def list_models(self, credential_data: dict) -> list[Model]:
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        models = await self.client.fetch_models(credential.access_token)
        self.known_models = {model.id.lower() for model in models}
        return models

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = RaccoonCredential.from_dict(credential_data)
        if not credential.access_token:
            raise UpstreamProtocolViolation("raccoon credential missing token")
        if self.known_models and model.strip().lower() not in self.known_models:
            # 目录里没有的模型：上游会静默回落默认模型并 200。这里按「模型不存在」
            # 处理（400/INVALID），不进上游也不冷却凭证。
            raise UpstreamHTTPError(
                404, b'{"error":{"message":"model not found in raccoon catalog"}}')
        key = credential.uid or "raccoon"
        # 聊天必须声明自己属于哪台设备：绑定成功后上游按设备认会话，不带
        # `x-client-device-id` 的请求会被当成「陌生会话」——正是 200108/200109
        # 风控要抓的形态（见 `request_headers`）。
        device_id = raccoon_credential.derive_device_id(credential.uid)
        async with paced(self.pacer, key):
            async for event in self.client.stream_chat(
                    payload, model, credential.access_token,
                    device_id=device_id):
                yield event

    async def aclose(self) -> None:
        await self.client.aclose()