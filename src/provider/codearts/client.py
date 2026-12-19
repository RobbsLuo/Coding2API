"""CodeArts 上游客户端：华为云 `SDK-HMAC-SHA256` 签名 + snap 引擎 SSE。

三条链路（逆向记录 §2/§4/§7）：

* **推理** `POST {snap}/api/v2/chat/completions`（原生 OpenAI 形状）。旧端点
  `/v1/chat/chat` 走 §4 的 `task=chat` 形状，作为兼容路径保留。
* **模型发现** `GET {snap}/v1/model/builtin`（`Agent-Type: PromptCenter`）。
* **额度** `GET {snap}/snap-manager/v1/statistics/plugin`（`Agent-Type:
  PromptCenter`），单位本身就是积分（内置模型计费）；上游只给「7 天内到期量」
  （`package_credit_expiring_amount`），按该口径登记成 `expiry_ladder` 参与调度
  「快过期的先用」。**每日签到**
  走另一套接口（`GET {snap}/v1/ops/delivery` → `claim` → `confirm`，见下），
  临时凭证的续期由 `tasks.refresh.RefreshTask` 独占（先落库再同步）；
  额度探测只读余额，绝不在此刷新一次性 refresh_token，见 `probe_quota`。

签名不是 bearer：`x-auth-token` 传 STS security_token 会被 APIG 拒
（`APIG.0301 decrypt token fail`），真正的凭据是 AK/SK 签名（+ X-Security-Token）。
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx

from ...compat.openai.request import InvalidRequest
from ...provider import base
from ...provider.base import (
    ErrKind,
    Event,
    Model,
    Quota,
    UpstreamReloginRequired,
)
from .. import naming
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from . import auth as codearts_auth
from . import events as codearts_events
from . import signer
from .credential import CodeArtsCredential, merge_refreshed
from .events import (
    AGENT_TYPE_PROMPT_CENTER,
    EP_CHAT,
    EP_CHAT_V2,
    EP_CREDIT_CAMPAIGN,
    EP_CREDIT_OVERVIEW,
    EP_CURRENT_USER,
    EP_MODEL_BUILTIN,
    EP_OPS_CLAIM,
    EP_OPS_CONFIRM,
    EP_OPS_DELIVERY,
    EP_STATISTICS_PLUGIN,
    MAX_WEB_CREDIT_PAGES,
    OPS_CHANNEL,
    PORTAL_HOST,
    SNAP_ENGINE_HOST,
    STS_HOST,
    WEB_CREDIT_PAGE_SIZE,
    WEB_PORTAL_UA,
    UpstreamProtocolViolation,
)

logger = logging.getLogger(__name__)

# 流式无总超时防长流截断；短请求 30s 防悬挂（与 TRAE / Kilo 同策略）
# 写超时覆盖的是上传请求体阶段，不是首字等待：大上下文请求体可达数 MB，
# 经代理链路 10s 会稳定超时；首字等待由 read=None +
# stream_first_event_timeout_seconds 负责，两者不要混为一谈。



# 签名与请求必须同值，实现归 signer（officeace 共用同一份）
sdk_date = signer.sdk_date

#: claim 成功但 confirm 未完成时 `claim_daily_credit` 回的业务码。上游业务码
#: 恒为非负（`-1` 已用于「上游没给 code」），故取 -2 作本地标记；非 0 即可让
#: `checkin()` 归失败。见 `claim_daily_credit` / `_confirm_daily_credit`。
CONFIRM_FAILED_CODE = -2


def new_chat_id() -> str:
    """32 位十六进制 chat_id（UUID 去连字符）；上游对格式有硬校验。"""
    return secrets.token_hex(16)


def derive_chat_id(payload: dict[str, Any]) -> str:
    """由请求体派生稳定的 chat_id（32 hex）。

    稳定性即 prompt cache 亲和：同一段会话每轮都得到同一个 chat_id，上游的
    缓存命中率才起得来。取摘要而不是随机值，也就不需要在服务端维护会话状态。
    请求体缺失/不可序列化时退回随机值（宁可丢亲和也不能不发）。
    """
    try:
        raw = json.dumps(payload.get("messages"), sort_keys=True, ensure_ascii=False,
                         default=str)
    except (TypeError, ValueError):
        return new_chat_id()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _sign_credential(credential: CodeArtsCredential) -> signer.SignCredential:
    return signer.SignCredential(
        access_key_id=credential.access_key_id,
        secret_access_key=credential.secret_access_key,
        security_token=credential.security_token)


def request_path(url: str) -> tuple[str, str]:
    """URL → `(path, raw_query)`（签名用；去掉 host，保留原始 query 文本）。"""
    split = urlsplit(url)
    return split.path or "/", split.query


# 输出上限硬上限：目录里 11 个内置模型的 `max_tokens` **全部**是 65536，
# 上游把它当上限而非默认值（客户端给 384000 会被拒收）。下游只校验全局
# `MAX_OUTPUT_TOKENS = 4_000_000`，故必须在这里按渠道夹取——直接拒收会让
# 客户端以为整条渠道不可用（判「参数无效」跳过）。取不到目录时也用这个值：
# 它同时是全量内置模型的最小与最大值。
MAX_OUTPUT_TOKENS = 65536
# 上游请求体上限约 10MB；超过后 gateway 直接 413，请求因图片过大在客户端
# 看到的是不可行动的 413。这里预留 0.5MB 给 JSON 信封/其它字段，按 **base64
# 文本字节总量**（含 data URL 里 `base64,` 之后的部分，不是解码后的图片字节）
# 统计；渠道入站协议（chat / Anthropic / Responses）都已归一成 `image_url`。
MAX_IMAGE_BASE64_BYTES = int(9.5 * 1024 * 1024)


def _image_url_of(part: dict[str, Any]) -> str | None:
    """记录里的图片地址：归一后的 `image_url`（dict.url）或 Responses 原形。"""
    kind = part.get("type")
    raw = part.get("image_url")
    if kind == "image_url":
        if not isinstance(raw, dict):
            return None
        url = raw.get("url")
        return url if isinstance(url, str) else None
    if kind == "input_image":
        return raw if isinstance(raw, str) else None
    return None


def _base64_data_bytes(url: str) -> int:
    """data URL 中 base64 段的字节数；http(s) URL 或非法形态计 0。"""
    header, sep, data = url.partition(",")
    if not sep:
        return 0
    lowered = header.lower()
    if not lowered.startswith("data:") or ";base64" not in lowered:
        return 0
    return len(data.encode("utf-8"))


def image_base64_bytes(payload: dict[str, Any]) -> int:
    """统计载荷中所有图片 data URL 的 base64 文本字节总量（纯函数）。"""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return 0
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            url = _image_url_of(part)
            if url is None:
                continue
            total += _base64_data_bytes(url)
    return total


def validate_image_size(payload: dict[str, Any]) -> None:
    """图片 base64 总量超 9.5 MiB 时本地 400（不发上游、不冷却账号）。

    文案给出可行动动作（压缩图片 / 减少图片数量），避免上游 gateway 的笼统
    413 让客户端无从下手。
    """
    total = image_base64_bytes(payload)
    if total > MAX_IMAGE_BASE64_BYTES:
        raise InvalidRequest(
            f"image payload too large for CodeArts: {total} base64 bytes exceeds "
            f"{MAX_IMAGE_BASE64_BYTES} bytes (9.5 MiB); compress images or "
            "reduce the number of images（请压缩图片或减少图片数量）")


def prepare_body(payload: dict[str, Any], model: str, *,
                 chat_id: str, user_id: str = "",
                 legacy: bool = False) -> dict[str, Any]:
    """下游请求体 → 上游请求体。

    v2（默认）：原生 OpenAI 形状，强制 `stream=true`（非流式由引擎聚合）。

    legacy（`/v1/chat/chat`）：§4 的 `task=chat` 形状，`messages` 是**内容块
    数组（无 role）**。多轮对话如何折进无 role 的形状，逆向记录里只有单轮
    样例，故此处是**推断**：把每条消息折成一个文本块、非 user 角色加
    `role: ` 前缀以保留轮次边界。v2 才是官方客户端在用的路径。

    `messages` 深拷贝：下游可能原地改写，不能穿透回引擎持有的 `request.raw`
    （会话粘性指纹与续写都读它）。
    """
    messages = copy.deepcopy(payload.get("messages"))
    if not legacy:
        # 上游只认 system/user/assistant/tool，OpenAI 的 `developer` 变体直接
        # 400 `InferHub.001001044.400 Message role cannot empty`（实测 2026-11-17
        # 同一报文 codearts 三个号相继拒绝，请求整条失败）。归一见
        # `base.normalize_developer_role`（全渠道共用）。
        rewritten = base.normalize_developer_role(messages)
        if rewritten:
            logger.debug("CodeArts 请求把 %d 条 developer 角色归一为 system", rewritten)
    if legacy:
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "client": "IDE",
            "task": "chat",
            "messages": _legacy_blocks(messages),
            "task_parameters": {"ide": "CodeArts Agent"},
            "batch_task_parameters": [],
            "attempt": 1,
            "not_allow_external_model": True,
            "stream": True,
            "model": model,
        }
        if user_id:
            body["user_id"] = user_id
        return body

    # 只挡「必须由本渠道改写/注入」的键，其余原样透传。
    #
    # 这里曾经是 9 个键的白名单：上游是原生 OpenAI 形状，白名单会把
    # `top_k` / `seed` / `parallel_tool_calls` / `max_completion_tokens` /
    # `stream_options` 等**上游其实支持**的字段静默丢弃——客户端不报错，只是
    # 行为悄悄变了（采样参数失效、用量拿不到）。黑名单把「透传」设为默认，
    # 新字段不需要再回来改这一行。
    _OVERRIDDEN = ("model", "stream", "messages", "chat_id",
                   "prompt_cache_key", "tool_stream")
    body = {key: value for key, value in payload.items() if key not in _OVERRIDDEN}
    body.update({
        "model": model,
        "stream": True,
        "messages": messages,
        "chat_id": chat_id,
        "prompt_cache_key": chat_id,
        "tool_stream": True,
    })
    # 输出上限必须夹取：上游把 65536 当**上限**（目录 11 个模型全是这个值），
    # 超出的 `max_tokens` / `max_completion_tokens` 一律收到上限，不拒单。
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            body[key] = min(value, MAX_OUTPUT_TOKENS)
    _validate_top_p(body)
    validate_image_size(body)
    return body


def _validate_top_p(body: dict[str, Any]) -> None:
    """`top_p` 本地校验：非 None 时必须是 (0, 1] 数值，否则本地 400。

    上游对 `top_p=0` 回 `InferHub.001001028 top_p cannot be zero`（HTTP 400 /
    流内信封）；提前拦下可避免把客户端参数错误发到上游并按失败记账。
    `bool` 在 Python 里是 `int` 子类，必须显式排除；`top_k` / `seed` 等其它
    字段保持原样透传。
    """
    if "top_p" not in body or body["top_p"] is None:
        return
    value = body["top_p"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(
            "top_p must be a number in (0, 1]（top_p 必须是 0 到 1 之间的数值）")
    if not 0 < value <= 1:
        raise InvalidRequest(
            "top_p must be > 0 and <= 1（top_p 必须大于 0 且不超过 1）")


def _legacy_blocks(messages: Any) -> list[dict[str, Any]]:
    """OpenAI messages → §4 的内容块数组（无 role），推断映射见 `prepare_body`。"""
    blocks: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        return blocks
    for message in messages:
        if not isinstance(message, dict):
            continue
        text = _flatten_content(message.get("content"))
        if not text:
            continue
        role = message.get("role")
        if isinstance(role, str) and role and role != "user":
            text = f"{role}: {text}"
        blocks.append({"type": "text", "text": text})
    return blocks


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def chat_headers(credential: CodeArtsCredential, *, trace_id: str) -> dict[str, str]:
    """聊天请求头（签名前）。"""
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "x-auth-token": credential.security_token,
        "x-snap-traceid": trace_id,
        "X-Language": "zh-cn",
        "app-id": "CodeAgent3.0",
        "is_confidential": "false",
    }
    return headers


def short_headers(agent_type: str | None = None) -> dict[str, str]:
    """短请求（模型/额度/身份）公共头；security token 由签名器补。"""
    headers = {"Content-Type": "application/json", "X-Language": "zh-cn"}
    if agent_type:
        headers["Agent-Type"] = agent_type
    return headers


class UpstreamHTTPError(base.UpstreamHTTPError):
    """CodeArts 上游非 2xx；kind() 走 CodeArts 的状态码规则。"""

    classify_status = staticmethod(codearts_events.classify_status)


class _WebCookieExpired(Exception):
    """portal 会话失效（未登录）。

    portal 未登录不是 401：实测带失效 Cookie + XHR 头回 **200 空 body**，
    页面导航请求回 SPA HTML，登录跳转则回 3xx 到 `auth.huaweicloud.com`。
    这些形态都归「需要重贴 Cookie」，与 5xx/网络/形状变化（只是暂时拿不到
    明细）分开，前者才在管理台打「已失效」标记。

    分类为 `UPSTREAM_PROTOCOL`（零冷却、不罚号）：响应形态不符合协议，
    不是账号额度/状态问题；留痕由 executor 的失败行负责。
    """

    def kind(self) -> ErrKind:
        return ErrKind.UPSTREAM_PROTOCOL


class CodeArtsClient(LazyClients):
    """上游 HTTP 客户端。主机与登录配置可覆盖，便于测试与灰度。"""

    def __init__(
        self,
        *,
        endpoint: str = SNAP_ENGINE_HOST,
        sts_host: str = STS_HOST,
        legacy: bool = False,
        login: codearts_auth.LoginConfig | None = None,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.sts_host = sts_host.rstrip("/")
        self._legacy = legacy
        self.login = login or codearts_auth.LoginConfig(
            snap_manager=self.endpoint + codearts_events.SNAP_MANAGER_PREFIX,
            sts_host=self.sts_host)
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy

    def chat_url(self) -> str:
        """本次聊天要用的完整地址（legacy 走 `/v1/chat/chat`）。"""
        path = EP_CHAT if self._legacy else EP_CHAT_V2
        return f"{self.endpoint}{path}"

    # --------------------------------------------------------------- 聊天流

    async def stream_chat(self, credential: CodeArtsCredential, payload: dict[str, Any],
                          model: str) -> AsyncIterator[Event]:
        """POST 聊天端点并逐行产出中立事件。非 2xx 抛 UpstreamHTTPError。

        流量走 `/api/v2/chat/completions`。CodeArts 的 SSE **没有空行分隔**，
        故不能用 `engine.sse.iter_frames`；逐行解析 + `TextSnapshot`
        （累计全文 → 增量）在 `events.py`。
        """
        url = self.chat_url()
        chat_id = derive_chat_id(payload)
        body = prepare_body(payload, model, chat_id=chat_id,
                            user_id=credential.user_name, legacy=self._legacy)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        path, query = request_path(url)
        headers = signer.sign_headers(
            _sign_credential(credential), method="POST", path=path, raw_query=query,
            headers=chat_headers(credential, trace_id=secrets.token_hex(16)),
            payload=raw, x_sdk_date=sdk_date())
        snapshot = codearts_events.TextSnapshot()
        async with self._stream.stream("POST", url, content=raw, headers=headers) as response:
            if response.status_code >= 400:
                body_bytes = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, body_bytes,
                                        **base.retry_hints(response.headers))
            async for line in codearts_events.iter_data_lines(response.aiter_bytes()):
                for event in codearts_events.parse_line(line, snapshot):
                    yield event

    # ------------------------------------------------------------ 模型发现

    async def fetch_models(self, credential: CodeArtsCredential) -> list[Model]:
        """内置模型列表；空结果按上游协议违规处理（不静默返回空）。

        空列表会被下游读成「这个渠道没有模型」（列表接口据此剔除该渠道），而
        「这次没拉到」该退避重试，两者不是一回事，故抛违规让调用方退避。
        """
        builtin = await self._fetch_builtin_models(credential)
        if not builtin:
            raise UpstreamProtocolViolation(
                "models api returned empty list",
                public="upstream returned no available models")
        return builtin

    async def _fetch_builtin_models(self, credential: CodeArtsCredential) -> list[Model]:
        url = f"{self.endpoint}{EP_MODEL_BUILTIN}"
        data = await self._get_json(url, credential,
                                    short_headers(AGENT_TYPE_PROMPT_CENTER))
        return _models_from_items(data.get("builtinModels"))

    # ------------------------------------------------------------ 额度

    async def probe_quota(self, credential: CodeArtsCredential) -> Quota:
        """积分余额（只读，不刷新）；有网页 Cookie 时叠加逐笔到期明细。

        `statistics/plugin` 是**汇总口径的唯一来源**（remaining / total /
        套餐到期日），网页明细只负责「哪一笔积分什么时候到期」：

        * 无 `web_cookie` → 原样返回 statistics 结果，`expiry_ladder` 仍是
          「7 天内到期量挂在探测时刻 + 7 天」的近似桶；
        * 有 `web_cookie` → 拉 portal 的 activities/benefits，用真实 `expireAt`
          构造逐包明细与到期阶梯；Cookie 失效/形状变化**静默回退**，不把
          额度探测判失败（那会让账号看起来耗尽）。

        临时凭证的续期**不在**这里做：refresh_token 是一次性的，必须由
        `tasks.refresh.RefreshTask`（先落库再同步）独占轮转。若此处顺手刷新，
        一个 refresh_token 会被两个地方各消费一次，后到的报
        `the refresh token has been used`，且此处刷新结果不落库、DB 里的
        token 被烧成废票——实测由此把整条渠道打成 APIG.0602 硬失效。
        """
        quota = await self._fetch_credits(credential)
        if not credential.web_cookie:
            return quota
        try:
            detail = await self._probe_web_credits(credential)
        except _WebCookieExpired as error:
            # 会话过期只能重贴（portal 只认浏览器登录态，STS/refresh_token
            # 都换不出新会话，实测）。这里只打标记供管理台提示，额度继续用汇总。
            logger.warning("CodeArts 网页 Cookie 已失效（%s），额度详情节回退汇总口径；"
                           "请在管理台重新粘贴", error)
            return replace(quota, web_cookie_state="expired")
        except (httpx.HTTPError, ValueError, UpstreamProtocolViolation) as error:
            logger.info("CodeArts 网页额度接口不可用（%s: %s），回退汇总口径",
                        type(error).__name__, error)
            return quota
        if detail is None:
            return replace(quota, web_cookie_state="ok")
        packages, ladder = detail
        return _merge_web_credits(quota, packages, ladder, "ok")

    async def _fetch_credits(self, credential: CodeArtsCredential) -> Quota:
        """`/snap-manager/v1/statistics/plugin` → 额度（单位已是积分）。

        **前缀必须带 `snap-manager`**（实测不带回 APIG.0101），与 `/v1/ops/*`
        相反；头 `Agent-Type: PromptCenter` 同内置模型接口。
        """
        url = f"{self.endpoint}{EP_STATISTICS_PLUGIN}"
        data = await self._get_json(
            url, credential, short_headers(AGENT_TYPE_PROMPT_CENTER))
        return parse_credits(data)

    async def _probe_web_credits(
        self, credential: CodeArtsCredential,
    ) -> tuple[list[dict[str, Any]], list[tuple[int, float]] | None] | None:
        """网页控制台逐笔积分；无活动/无有效条目返回 None。

        `_WebCookieExpired` 单独上抛（由 `probe_quota` 标记状态）；其余失败
        （5xx、网络、形状变化）也上抛，由调用方回退汇总口径，不判探测失败。
        """
        overview = await self._portal_json(credential, EP_CREDIT_OVERVIEW)
        rows: list[tuple[Any, Any]] = []
        for campaign_id in _campaign_ids(overview):
            rows.extend(await self._web_campaign_rows(credential, campaign_id))
        return parse_web_credits(rows)

    async def _web_campaign_rows(
        self, credential: CodeArtsCredential, campaign_id: int,
    ) -> list[tuple[Any, Any]]:
        """单个活动的逐笔积分（按 `total` 翻页，页大小 100）。"""
        rows: list[tuple[Any, Any]] = []
        page = 1
        while page <= MAX_WEB_CREDIT_PAGES:
            data = await self._portal_json(
                credential, f"{EP_CREDIT_CAMPAIGN}/{campaign_id}",
                params={"pageNum": page, "pageSize": WEB_CREDIT_PAGE_SIZE})
            benefits = data.get("benefits")
            if not isinstance(benefits, list):
                raise UpstreamProtocolViolation(
                    "credit campaign response missing benefits")
            title = data.get("campaignTitle")
            rows.extend((title, item) for item in benefits)
            if not benefits:
                break
            total = data.get("total")
            if isinstance(total, int) and not isinstance(total, bool):
                if len(rows) >= total:
                    break
            elif len(benefits) < WEB_CREDIT_PAGE_SIZE:
                break
            page += 1
        return rows

    async def _portal_json(self, credential: CodeArtsCredential, path: str, *,
                           params: dict[str, Any] | None = None) -> dict[str, Any]:
        """portal（控制台会话）GET → `data`；非 0 业务码按协议违规上抛。

        必须带 `X-Requested-With`：缺了它 portal 把请求当页面导航，回 SPA
        首页 HTML。AK/SK 签名对这些端点无效，**不要**在这里加签。
        """
        url = f"{PORTAL_HOST}{path}"
        origin = _origin(PORTAL_HOST)
        headers = {
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Cookie": credential.web_cookie,
            "User-Agent": WEB_PORTAL_UA,
            "Origin": origin,
            "Referer": f"{origin}/",
        }
        response = await self._short.get(url, headers=headers, params=params)
        # 3xx 是跳登录/门户首页；401/403 是显式拒绝。都说明会话已失效。
        if response.status_code in (301, 302, 303, 307, 308, 401, 403):
            raise _WebCookieExpired(f"HTTP {response.status_code} from {path}")
        response.raise_for_status()
        text = response.text
        # 未登录时 portal 回 SPA 首页（HTML）或 200 空 body（XHR + 失效 Cookie）。
        if not text.strip() or text.lstrip().startswith("<"):
            raise _WebCookieExpired(f"login/HTML response from {path}")
        try:
            payload = response.json()
        except ValueError as error:
            raise UpstreamProtocolViolation(
                f"non-JSON response from {url}") from error
        if not isinstance(payload, dict):
            raise UpstreamProtocolViolation(
                f"unexpected response from {url}")
        code = payload.get("code")
        if code in (401, 403):
            raise _WebCookieExpired(f"business code {code} from {path}")
        if code != 0:
            raise UpstreamProtocolViolation(
                f"unexpected response from {url}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation(
                f"missing data from {url}")
        return data

    # ------------------------------------------------------------ 每日签到

    async def fetch_checkin_status(self, credential: CodeArtsCredential,
                                   ) -> dict[str, Any] | None:
        """查每日签到活动（只读）；上游没有/改版返回 None。

        走 `snap` 根的 `/v1/ops/delivery`——**不带 `snap-manager` 前缀**（带了
        回 APIG.0101）。
        """
        url = (f"{self.endpoint}{EP_OPS_DELIVERY}"
               f"?channel={OPS_CHANNEL}")
        data = await self._get_json(
            url, credential, short_headers(AGENT_TYPE_PROMPT_CENTER))
        return codearts_events.daily_credit_campaign(data)

    async def claim_daily_credit(self, credential: CodeArtsCredential,
                                 campaign_id: int,
                                 ) -> tuple[int, str]:
        """领取当日签到积分，返回 `(业务码, 提示文案)`。

        `campaign_id` 必须来自当轮 delivery 响应：上游会换 ID（2026-11 从 1 换成
        34），写死会让 claim 打到不存在的活动上。调用方（`checkin`）已拿到活动
        条目，这里不再二次查询。

        **claim 之后必须 confirm**：`CLAIMED`（已领未确认）是上游真实存在的
        状态（实测三账号之一正卡在这一档），漏掉 confirm 积分可能不到账。
        所以本方法把两步捆在一起，调用方无需知道这个两步协议。

        业务码取上游 `code`（`0` 为成功）。非 0 是**业务**失败而非签名失败——
        实测有 `40001尚未到达权益刷新时间` 这类码，走 HTTP 200，所以不能只看
        HTTP 状态码。

        confirm 失败**回 `CONFIRM_FAILED_CODE`**（见该常量的注释）：早先吞掉它的
        返回值，会让 `checkin()` 报「签到成功」而积分实际未确认到账（实测用户反馈：
        界面显示成功、官网不加积分）。
        """
        url = f"{self.endpoint}{EP_OPS_CLAIM}"
        key = f"claim_{campaign_id}_{int(time.time() * 1000)}"
        body = {"campaignId": campaign_id,
                "idempotentKey": key, "channel": OPS_CHANNEL}
        data = await self._request_json(
            "POST", url, credential,
            short_headers(AGENT_TYPE_PROMPT_CENTER), body)
        code = _opt_int(data.get("code"))
        message = str(data.get("message") or "")
        if code != 0:
            return (-1 if code is None else code), (message or "领取失败")
        # confirm 是领取的第二步，它的结果**必须上抛**：回非 0 让 checkin() 归
        # 失败、CheckinTask 当轮不封账；下轮上游 status 已是 CLAIMED，走「只补
        # confirm」分支把状态收尾。吞掉失败则当日封账、再也不补确认。
        if not await self._confirm_daily_credit(credential, campaign_id):
            return CONFIRM_FAILED_CODE, "签到确认失败，稍后重试"
        return 0, message

    async def _confirm_daily_credit(self, credential: CodeArtsCredential,
                                    campaign_id: int) -> bool:
        """确认已领积分（claim 的第二步）；返回是否成功。

        积分在 **claim 时就已到账**（实测：claim 后总额增加当轮面额），confirm 只把
        状态从 `CLAIMED` 推到 `CONFIRMED`。所以 confirm 失败不丢积分，但它决定
        两个调用方的返回值——`checkin()` 的 `CLAIMED` 分支与 `claim_daily_credit`
        的 claim 分支都靠它决定是否封账，吞掉失败会让 `CheckinTask` 当天封账后
        再也不补确认。
        """
        try:
            await self._request_json(
                "POST", f"{self.endpoint}{EP_OPS_CONFIRM}", credential,
                short_headers(AGENT_TYPE_PROMPT_CENTER),
                {"campaignId": campaign_id})
        except (UpstreamHTTPError, UpstreamProtocolViolation) as error:
            logger.warning("CodeArts 签到确认失败: %s", error)
            return False
        return True

    async def checkin(self, credential: CodeArtsCredential,
                      *, now: int | None = None) -> base.CheckinResult:
        """每日签到状态机：查活动 → 按 status 决定领/补确认/跳过。

        `CheckinTask` 只认 `CheckinResult.ok`（成功即当日封账）与
        `already_checked_in`（已签不算错误），故这里把上游四种 status 归一到
        该语义，细节见 `codearts_events` 顶部的 status 说明。三种真实状态
        （实测三账号各占一档）都有对应分支：

        * `ELIGIBLE` 且 `claimable` → claim + confirm；
        * `CLAIMED`（已领未确认）→ **只补 confirm**，不能当已签跳过；
        * `CONFIRMED` / `CONSUMED` → 已签，不碰写接口。

        活动不存在 / 已过期一律 `ok=True`（不是错误），否则后台任务会每 10 分钟
        刷失败日志；`ELIGIBLE` 但不可领、或未知 status 归 `ok=False` 让任务重试
        —— 漏签一天 100 积分的代价高于多刷几行日志。
        """
        campaign = await self.fetch_checkin_status(credential)
        if campaign is None:
            # 活动列表里没有签到活动，多半是上游换了 campaignId/类型的标识；
            # 归成功封账是为了不刷失败日志，但会掩盖「任务在、积分不涨」。
            # 因此这条只在**确实没有签到活动**时出现，`campaign_type` 兜底见
            # `daily_credit_campaign`（按 type 而不是 ID 挑）。
            return base.CheckinResult(ok=True, message="官方签到活动未开放")
        campaign_id = codearts_events.campaign_id(campaign)
        if not campaign_id:
            # `campaignId` 缺失 = 上游形状变了，这一轮必然失败。**不能**带着 0
            # 去打 claim：那是一个真实写请求（`{"campaignId": 0}` + 幂等键），
            # 白打一次上游、还可能命中别的活动；`ok=False` 让任务重试并留痕。
            return base.CheckinResult(
                ok=False, message="上游未返回签到活动 campaignId，稍后重试")
        stamp = int(time.time()) if now is None else now
        end = codearts_events.campaign_end_epoch(campaign)
        if end is not None and end <= stamp:
            return base.CheckinResult(ok=True, message="官方签到活动已结束")
        status = codearts_events.campaign_status(campaign)
        if status in codearts_events.CHECKIN_DONE:
            return base.CheckinResult(ok=True, already_checked_in=True, code=0,
                                      message="今日已签到")
        if status == codearts_events.CHECKIN_CLAIMED:
            # 已领未确认：补齐第二步。confirm 失败要 ok=False，否则 CheckinTask
            # 当日封账、再也不会补确认（积分已在 claim 时到账，这里只是状态收尾）。
            confirmed = await self._confirm_daily_credit(credential, campaign_id)
            if not confirmed:
                return base.CheckinResult(ok=False, message="签到确认失败，稍后重试")
            return base.CheckinResult(ok=True, code=0, message="已补确认签到",
                                      credit=codearts_events.campaign_credit(campaign))
        if (status == codearts_events.CHECKIN_ELIGIBLE
                and codearts_events.campaign_claimable(campaign)):
            code, message = await self.claim_daily_credit(credential, campaign_id)
            if code != 0:
                return base.CheckinResult(ok=False, code=code, message=message)
            return base.CheckinResult(
                ok=True, credit=codearts_events.campaign_credit(campaign), code=0,
                message=message or "签到成功")
        # ELIGIBLE 但不可领 / 未知 status：交给下一轮重试，不静默吞掉。
        return base.CheckinResult(ok=False, message="当前不可领取")

    # ------------------------------------------------------------ 身份/刷新

    async def caller_identity(self, credential: CodeArtsCredential,
                              ) -> tuple[str, str, str]:
        """`GET {sts}/v5/caller-identity` → `(uid, name, domain_id)`。

        只在 `sts.cn-north-4` 域可用（`iam.myhuaweicloud.com` 返回 APIGW.0101）。
        """
        url = f"{self.sts_host}{codearts_events.EP_CALLER_IDENTITY}"
        data = await self._get_json(url, credential, short_headers())
        urn = data.get("principal_urn")
        name = ""
        if isinstance(urn, str) and ":user:" in urn:
            name = urn.rsplit(":user:", 1)[1]
        return (str(data.get("principal_id") or ""), name,
                str(data.get("account_id") or ""))

    async def current_user(self, credential: CodeArtsCredential) -> tuple[str, str, str]:
        """`GET {snap}/snap-manager/v1/current/user` → `(user_id, user_name, domain_id)`。

        前缀 `snap-manager` 必须带：漏掉返回 `APIG.0101 The API does not exist`。
        """
        url = (f"{self.endpoint}{codearts_events.SNAP_MANAGER_PREFIX}"
               f"{EP_CURRENT_USER}")
        data = await self._get_json(url, credential, short_headers())
        return (str(data.get("user_id") or ""), str(data.get("user_name") or ""),
                str(data.get("domain_id") or ""))

    async def refresh_token(self, credential: CodeArtsCredential) -> CodeArtsCredential:
        """refresh_token 换新 STS 凭证，**回写轮转后的 refresh_token**。

        `client_id` / DPoP 私钥随 refresh_token 绑定，必须沿用凭证里的原值；
        否则上游回 `invalid client id` / `InvalidDPoPHeader`。

        令牌端点把终态错误（票已消费/失配）翻译成 `UpstreamReloginRequired`，
        好让 RefreshTask 停手并提示重新登录，而不是每小时拿同一张废票重试。
        非终态的 5xx / 网络失败原样上抛：那类可重试，交给 RefreshTask 下一轮。
        """
        try:
            tokens = await codearts_auth.refresh_tokens(
                self._short, self.login, refresh_token=credential.refresh_token,
                dpop_private_jwk=credential.dpop_private_jwk,
                code_verifier=credential.code_verifier)
        except codearts_auth.TokenEndpointError as error:
            reason = codearts_events.relogin_required(error.body)
            if not reason:
                raise
            raise UpstreamReloginRequired(reason) from error
        return merge_refreshed(credential, tokens)

    # --------------------------------------------------------------- 内部

    async def _get_json(self, url: str, credential: CodeArtsCredential,
                        headers: dict[str, str]) -> dict[str, Any]:
        return await self._request_json("GET", url, credential, headers, None)

    async def _request_json(self, method: str, url: str, credential: CodeArtsCredential,
                            headers: dict[str, str], body: dict[str, Any] | None,
                            ) -> dict[str, Any]:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
        path, query = request_path(url)
        signed = signer.sign_headers(
            _sign_credential(credential), method=method, path=path, raw_query=query,
            headers=headers, payload=raw, x_sdk_date=sdk_date())
        response = await self._short.request(method, url, content=raw if body is not None
                                               else None, headers=signed)
        data = await json_or_raise(
            response, UpstreamHTTPError, url,
            public="upstream returned a non-JSON response")
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation(
                f"unexpected response shape from {url}",
                public="upstream returned an unexpected response shape")
        return data


# 上游把同一模型按快照日 / 分发口径挂成不同 id 时，**只改展示名**、不改 raw id：
# raw id 是请求 key，上游只认带快照日的那条，改了直接 404；但展示名是合并键
# （`api.model_merge` 按展示名归一键跨渠道合并），不改就会让同一模型对外多出
# 一条、并在渠道间拆成两套统计。
# 2026-11-30 实测：CodeArts 内置目录只挂 `deepseek-v4.1-flash-1017`
# （`DeepSeek-V4.1-Flash-1017`，0.18x），而其余渠道都叫 `deepseek-v4.1-flash`。
_DISPLAY_NAME_ALIASES: dict[str, str] = {
    "deepseek-v4.1-flash-1017": "deepseek-v4.1-flash",
}
# 查表用去分隔符形式：上游写 `v4.1` / `v4-1` 两种拼法都归到同一条，不必为每种
# 写法各登记一次。刻意**不**走 `aggregation_key`——它会先过 `MODEL_SYNONYMS`
# （`deepseek-v4-1-flash-1017` 已被收敛成 `deepseek-v4.1-flash`，快照日丢了），
# 这里只按去分隔符的原始 id 查表，保留 CodeArts 自己这条 raw id 的展示名口径。
_DISPLAY_NAME_ALIAS_INDEX: dict[str, str] = {
    naming.separator_free(alias): canonical
    for alias, canonical in _DISPLAY_NAME_ALIASES.items()}


def _models_from_items(items: Any) -> list[Model]:
    """内置模型条目 → 中立 Model；畸形条目跳过。

    倍率：条目带 `credit[]`，其中 `ratio_display`（如 `"0.7x"`）是官方对外
    展示的消耗倍率，取首条可解析项作为本渠道 `credit_rate`；上游不给该字段时
    保持 `None`（**不**冒充 zen/kilo 的 x0「免费」——免费层是另一回事）。

    展示名先过 `_DISPLAY_NAME_ALIASES`：上游按快照日挂 id 时收敛到通用名，
    与其余渠道的同模型合并成一条（raw id 仍是上游那条，见上表注释）。
    """
    if not isinstance(items, list):
        return []
    models: list[Model] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = _first_str(item, ("model_id", "modelId", "id", "model_name", "name"))
        if not model_id:
            continue
        # 命中别名：展示名由通用 id 现派生（`deepseek-v4.1-flash` →
        # `DeepSeek V4.1 Flash`），忽略上游自带的 `-1017` 后缀名。
        canonical = _DISPLAY_NAME_ALIAS_INDEX.get(
            naming.separator_free(model_id.strip()))
        models.append(Model(
            id=model_id,
            name=(naming.display_model_name(canonical) if canonical else
                  _first_str(item, ("model_name", "modelName", "name", "display_name"))
                  or model_id),
            credit_rate=_credit_rate(item.get("credit")),
            max_input_tokens=_first_int(item, ("context_window", "contextWindow",
                                               "max_input_tokens")),
            max_output_tokens=_first_int(item, ("max_tokens", "maxTokens",
                                                "max_output_tokens")),
        ))
    return models


# 常规档标记：缺省（字段缺失）/ 空串 / `"default"`。其余（`off_peak` 等）是
# 折扣或分时档，其 `ratio_display` 不是模型的常规价，一律不采信。
_REGULAR_TIME_SLOTS: tuple[Any, ...] = (None, "", "default")


def _credit_rate(credit: Any) -> float | None:
    """内置条目的 `credit[]` → 消耗倍率（`ratio_display` 形如 `"0.7x"`）。

    多档（按上下文长度分段计费）时取首条：同一模型的各档倍率一致，取哪档都一样。
    上游换成纯数字或去掉了 `x` 后缀时按同义处理；取不到返回 None（不猜）。

    **必须跳过时段档**（`time_slot_id` 非 default）：2026-11-04 真号实测
    `deepseek-v4.1-flash` 等模型的 `credit[]` 里，`off_peak` 行是**折扣价**
    （0.18x → 0.09x，原价写在 `before_display_ratio`）。取到它会让
    `credit_rate` 比常规价低一半；若上游出现「错峰 x0」，`scheduler` 的
    `credit_rate == 0 → 免费渠道整体优先` 会把它当**永久免费**，整池流量
    打到该渠道。当前上游恰好把 default 排在前面，但那是顺序巧合，不是契约。
    """
    if not isinstance(credit, list):
        return None
    for tier in credit:
        if not isinstance(tier, dict):
            continue
        if tier.get("time_slot_id") not in _REGULAR_TIME_SLOTS:
            continue
        rate = _parse_ratio(tier.get("ratio_display"))
        if rate is not None:
            return rate
    return None


def _parse_ratio(value: Any) -> float | None:
    """`"0.7x"` / `"0.7"` / `0.7` → 0.7；其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _RATIO_RE.match(value.strip())
    if match is None:
        return None
    return float(match.group(1))


_RATIO_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)x?$")


def _first_str(item: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _first_int(item: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = item.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _opt_int(value: Any) -> int | None:
    """可空的整数字段 → int；非 int / bool / 缺失返回 None（区分「未提供」与 0）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


# 积分账里代表「本账号积分合计」的那一条 metric（实测：其余是分项包）。
_CREDIT_TOTAL_METRIC = "usageTotalPackageCredit"
# 分项包 → 中文包名（展示用）。上游只给英文 metric 名，包名映射写在这里，
# 未知 metric 回落到 metric 名本身（上游加包时前端不至于显示空白）。
_CREDIT_PACKAGE_NAMES: dict[str, str] = {
    "usageBasicPackageCredit": "基础积分",
    "usageOnDemandPackageCredit": "按需积分",
    "usageBonusPackageCredit": "福利积分",
}
#: `package_credit_expiring_amount` 的口径：上游固定统计「7 天内到期量」。
#: 阶梯只能按这个窗口登记（上游不给逐批到期日），见 `parse_credits`。
CREDIT_EXPIRING_WINDOW_SECONDS = 7 * 86400


def parse_credits(data: dict[str, Any], *, now: int | None = None) -> Quota:
    """`/snap-manager/v1/statistics/plugin` 响应 → Quota（单位：积分）。

    内置模型（GLM-5.2 / OpenPangu 等）按积分计费，这是本渠道唯一的额度来源。
    上游数值本身已是积分，**不做单位折算**。

    形状（实测 2026-10-15）：
    `metrics[]` 每项含 `package_credit_amount` / `_used` / `_remain`，其中
    `usageTotalPackageCredit` 是合计，其余（Basic/OnDemand/Bonus）是分项包。
    故 `remaining/total` 取合计项，分项写进 `packages`（展示用）；分项自带的
    `package_credit_expiring_amount`（7 天内到期量）原样透传到 `packages[].expiring`
    供悬浮明细展示。

    **到期阶梯只认上游的「7 天内到期量」，不认顶层 `end_date`。** 实测同一响应
    里两者自相矛盾：某账号 `end_date` 距探测只有 2.5 天，而 `expiring` 只有
    4,868 / 24,391；若 `end_date` 真会把整份余额清零，7 天内到期量必然等于全部
    余额。结论：`end_date` 是套餐/账期到期日，**不是**逐笔积分的作废时刻（福利
    积分按批次到账、各自到期），拿它给整份剩余记阶梯会虚构「36 小时内全部作废」
    的告警，并把选号排序带偏。

    上游没有逐批到期日，只给一个窗口量，故把合计挂到「探测时刻 + 7 天」这一个
    桶上：36h 窗口不会误报，7 天窗口拿到真实数字，随着探测推进该桶会自然逼近
    真实到期时刻（epoch 不变、now 前进）。

    取不到合计项、或合计项无有效数值时返回 `probe_failed=True`（**未知**），
    绝不返回 `remaining=0` 被判「已耗尽」——积分账缺失不代表内置模型不能用。
    """
    stamp = int(time.time()) if now is None else now
    metrics = data.get("metrics")
    if not isinstance(metrics, list):
        return Quota(probe_failed=True, probed_at=stamp)
    total_item = next(
        (item for item in metrics
         if isinstance(item, dict) and item.get("name") == _CREDIT_TOTAL_METRIC),
        None)
    if total_item is None:
        return Quota(probe_failed=True, probed_at=stamp)
    remaining = _opt_number(total_item, "package_credit_remain")
    total = _opt_number(total_item, "package_credit_amount")
    if remaining is None and total is None:
        return Quota(probe_failed=True, probed_at=stamp)
    end = _package_end_date(data.get("end_date"))
    packages: list[dict[str, Any]] = []
    # 上游只给「7 天内到期量」且不给逐批日期：合计后挂在探测时刻 + 7 天这一个桶上
    # （见 docstring）。已过期/零量不登记，避免 0 值把阶梯变成「有到期信息」。
    expiring_total = 0.0
    for item in metrics:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or name == _CREDIT_TOTAL_METRIC:
            continue
        amount = _opt_number(item, "package_credit_amount")
        used = _opt_number(item, "package_credit_used")
        expiring = _opt_number(item, "package_credit_expiring_amount")
        if expiring is not None:
            expiring_total += max(0.0, expiring)
        if amount is None and used is None:
            continue
        packages.append({
            "name": _CREDIT_PACKAGE_NAMES.get(name, name),
            "total": amount or 0.0,
            "used": used or 0.0,
            "end": end,
            # 7 天内到期的积分。福利积分按批次到账、各自到期，顶层 end_date 只是
            # 整份套餐的到期日；这个字段才是「最近要作废多少」的唯一上游口径。
            "expiring": expiring,
        })
    ladder = (
        [(stamp + CREDIT_EXPIRING_WINDOW_SECONDS, expiring_total)]
        if expiring_total > 0 and remaining and remaining > 0 else None)
    return Quota(remaining=remaining, total=total, cycle_end=end,
                 expiry_ladder=ladder, packages=packages or None, probed_at=stamp)


def _opt_number(obj: dict[str, Any], key: str) -> float | None:
    """取可空数值字段；bool / 非数值 / 缺失返回 None（区分「未提供」与 0）。"""
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


# 网页明细替换掉的分项包：portal 的 campaign benefits 就是福利积分，
# 用它逐笔展开替代 statistics 里那一行汇总（基础/按需仍保留汇总口径）。
_CREDIT_BONUS_PACKAGE = "福利积分"


def parse_web_credits(
    rows: list[tuple[Any, Any]], *, now: int | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[int, float]] | None] | None:
    """portal campaign benefits → `(packages, expiry_ladder)`；无有效条目返回 None。

    每条 benefit 是一次发放：`claimedAmount` 面额、`consumedAmount` 已用、
    `expiredAmount` 已作废、`expireAt` 真实到期时刻。**逐笔到期只能在这里拿到**
    （statistics 只给「7 天内到期量」总量）。

    口径（实测 2026-11-11）：

    * `expiredAmount` 不可信：已过 `expireAt` 的条目仍可能是 0，`status` 也
      停在 `CLAIMED`/`CONFIRMED`。判死只看 `expireAt <= now`，不依赖这两个字段。
    * 阶梯只收「还在有效期内且有剩余」的条目；**已过期的条目整体丢弃**（不展示），
      剩余 = 面额 − 已用 − 已作废，
      夹紧到 [0, 面额]，上游数值偶有超出（消耗统计滞后）。
    * `expiring`（7 天内到期）由同一份明细按窗口算，替代 statistics 的
      汇总窗口量，展示与阶梯因此同源。
    """
    stamp = int(time.time()) if now is None else now
    packages: list[dict[str, Any]] = []
    ladder: list[tuple[int, float]] = []
    for title, item in rows:
        if not isinstance(item, dict):
            continue
        claimed = _opt_number(item, "claimedAmount")
        if claimed is None or claimed <= 0:
            continue
        consumed = _opt_number(item, "consumedAmount") or 0.0
        expired = _opt_number(item, "expiredAmount") or 0.0
        used = min(claimed, max(0.0, consumed + expired))
        remaining = claimed - used
        end = _iso_epoch(item.get("expireAt"))
        # 已过期的逐笔积分不展示：`expiredAmount`/`status` 会滞后（过期后仍可能
        # 是 0 / CLAIMED），只能按 `expireAt` 判死；留着只会把「早已作废、
        # 上游还没回填」的余额画成可用额度。
        if end is not None and end <= stamp:
            continue
        expiring: float | None = None
        if end is not None and remaining > 0:
            ladder.append((end, remaining))
            if end - stamp <= CREDIT_EXPIRING_WINDOW_SECONDS:
                expiring = remaining
        name = item.get("benefitText")
        packages.append({
            "name": name if isinstance(name, str) and name.strip()
                    else (title if isinstance(title, str) else ""),
            "total": claimed,
            "used": used,
            "end": end,
            "expiring": expiring,
        })
    if not packages:
        return None
    ladder.sort()
    return packages, (ladder or None)


def _merge_web_credits(
    quota: Quota, packages: list[dict[str, Any]],
    ladder: list[tuple[int, float]] | None,
    state: str,
) -> Quota:
    """web 逐笔明细替换汇总里的福利包；余额/总量仍以 statistics 为准。"""
    kept = [item for item in (quota.packages or [])
            if item.get("name") != _CREDIT_BONUS_PACKAGE]
    return Quota(remaining=quota.remaining, total=quota.total,
                 cycle_end=quota.cycle_end, expiry_ladder=ladder,
                 packages=(kept + packages) or None, probed_at=quota.probed_at,
                 probe_failed=quota.probe_failed, web_cookie_state=state)


def _campaign_ids(overview: dict[str, Any]) -> list[int]:
    """overview `items[]` → 去重后的 campaignId 列表（畸形条目跳过）。"""
    items = overview.get("items")
    if not isinstance(items, list):
        return []
    ids: list[int] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        campaign_id = _opt_int(item.get("campaignId"))
        if campaign_id is not None and campaign_id > 0 and campaign_id not in ids:
            ids.append(campaign_id)
    return ids


def _iso_epoch(value: Any) -> int | None:
    """ISO8601（`2026-11-11T16:10:13.866Z`）→ epoch 秒；不可解析返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return int(parsed.timestamp())


def _origin(url: str) -> str:
    """`https://host/portal` → `https://host`（Origin / Referer 用）。"""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _package_end_date(value: Any) -> int | None:
    """套餐到期日（`"2026-11-02"`，本地 0 点）→ epoch；解析不出返回 None。

    上游只给日期不给时刻，按服务端本地时区（部署为 Asia/Shanghai）取当日 0 点，
    与「0 点清零」的其它口径一致。
    """
    if not isinstance(value, str):
        return None
    match = _DATE_RE.match(value.strip())
    if match is None:
        return None
    try:
        local = time.strptime(match.group(0), "%Y-%m-%d")
    except ValueError:
        # 正则只保证「四位-两位-两位」形状，月份/日仍可能是 13/45 这类非法值。
        return None
    return int(time.mktime((local.tm_year, local.tm_mon, local.tm_mday,
                            0, 0, 0, 0, 0, -1)))


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
