"""CodeArts（华为云码道 / snap-access 盘古引擎）SSE → 中立事件映射。

上游用**逐行 `data:` JSON + `data:[DONE]` 结束**（标准 OpenAI 流式形状），
不能用 `engine.sse` 的 `FrameAssembler`——那个要等空行才成帧，且不会识别
`[DONE]` 语义。本模块自带逐行读取器 `iter_data_lines`（与 SSE 帧的不同点：
本引擎的 `data:` 行之间**有空行**，逐行读取天然把它当空行跳过）。

帧语义（2026-09-30 抓真实流核实）：

* **v2 `/api/v2/chat/completions`（实际走的路径）是标准 OpenAI chunk**：
  `{"choices":[{"delta":{"content":..,"reasoning_content":..},"finish_reason":..}]}`，
  增量在 `delta`（**不是**累计全文），收尾帧带 `usage`，最后 `data:[DONE]`。
* 旧形状（legacy §4 或早期记录）：`{"text":"<当前完整文本>"}` 是**累计全文**，
  用 `TextSnapshot` 转成增量（替换语义）；结束帧 `{"text":"[DONE]","error_code":"0"}`。
  解析器两种形状同时兼容，按字段是否存在分派。
* 错误帧：HTTP 仍是 200，错误内嵌在流里（`error_code` 形如
  `ChatAgent.00001001` / `TM.00001041`），上游排队/TPM/未注册模型都走这条路。

CodeArts 的业务码是**字符串**（`ChatAgent.00001001`），而中立 `Event.error_code`
只有 int 槽位，故原始码进 `error_message`，分类进 `error_kind`。
"""

from __future__ import annotations

import codecs
import datetime
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ...engine.sse import MAX_SSE_LINE_BYTES as MAX_DATA_LINE_CHARS
from ...engine.sse import SSEFrameTooLarge
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,
    Usage,
    body_text,
    business_codes,
)

# 上游技术常量（逆向记录 §2/§3/§7，勿改）
SNAP_ENGINE_HOST = "https://snap-access.cn-north-4.myhuaweicloud.com"
SNAP_MANAGER_PREFIX = "/snap-manager"
STS_HOST = "https://sts.cn-north-4.myhuaweicloud.com"
PORTAL_HOST = "https://codearts.huaweicloud.com/portal"
# refresh_token 与 client_id 绑定：换值刷新会被 STS 拒（STS5.1806）。
CLIENT_ID = "codearts-agent"

EP_CHAT_V2 = "/api/v2/chat/completions"
EP_CHAT = "/v1/chat/chat"
EP_MODEL_BUILTIN = "/v1/model/builtin"
# 积分账（内置模型计费，本渠道唯一的额度来源）：**挂在 snap 引擎根上、带
# `snap-manager` 前缀**，与 `/v1/ops/*`（签到，不带前缀）相反；不带前缀回
# APIG.0101（实测）。
EP_STATISTICS_PLUGIN = "/snap-manager/v1/statistics/plugin"
EP_LOGIN_TICKET = "/v1/login/ticket"
EP_OAUTH_TOKENS = "/v1/oauth2/tokens"
EP_CURRENT_USER = "/v1/current/user"
EP_CALLER_IDENTITY = "/v5/caller-identity"

# 运营活动（每日签到领积分）端点。**前缀与上面这批不一样：`/v1/ops/*` 挂在
# snap 引擎根上、不带 `snap-manager`**——带上会回 APIG.0101「API does not exist」
# （而 `/v1/statistics/plugin`、`/v1/current/user` 必须带）。两套前缀混用是
# 之前扫不到这些接口的根因，实测记录。
EP_OPS_DELIVERY = "/v1/ops/delivery"
EP_OPS_CLAIM = "/v1/ops/claim"
EP_OPS_CONFIRM = "/v1/ops/confirm"
# delivery 查询的渠道参数（上游按渠道返回可领活动，实测固定 `IDE`）。
OPS_CHANNEL = "IDE"

# 网页控制台（portal）积分明细：`/portal/promptcenter/v1/ops/credit/*`。
# **只认控制台会话 Cookie**（`devclouddevuibjJ_SESSION_ID` 等），AK/SK 签名
# 打不通（实测：带签名 + XHR 头回 200 空 body）。还必须带
# `X-Requested-With: XMLHttpRequest`，否则 portal 回 SPA 首页 HTML。
# overview 动态列出账号参与过的活动，campaign 按 ID 分页返回逐笔积分。
EP_CREDIT_OVERVIEW = "/promptcenter/v1/ops/credit/overview"
EP_CREDIT_CAMPAIGN = "/promptcenter/v1/ops/credit/campaign"
WEB_CREDIT_PAGE_SIZE = 100
# 翻页上限：100 条/页 × 20 页 = 2000 笔，签到账号数年也用不满；防上游
# `total` 异常导致死循环。
MAX_WEB_CREDIT_PAGES = 20
WEB_PORTAL_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) "
                 "Chrome/130.0.0.0 Safari/537.36")
# 每日签到活动的**历史** ID。早期活动 ID 是 1（「每日签到领1000 积分」）；2026-11
# 上游把它换成 ID 34（「每日签到领100积分」），旧常量匹配不到任何条目 →
# `daily_credit_campaign` 恒返回 None → checkin() 回「官方签到活动未开放」并按
# 成功封账，于是**签到任务看起来永远成功、积分却不增加**（web 端任务仍在）。
#
# 所以不能再按 ID 挑：上游会换 ID、也会改积分面额（1000 → 100），只有
# `type` = `USER_LOGIN`（`extra.triggerEvent` = `user.login`）是签到活动的稳定标识。
# ID 1 只作为极老响应的兜底保留。
CAMPAIGN_DAILY_CREDIT_LEGACY = 1
# 签到活动的类型标识（上游字段 `type`，与 `extra.triggerEvent` 同源）。
CAMPAIGN_TYPE_DAILY_LOGIN = "USER_LOGIN"

# 内置模型接口要求（逆向记录 §7）。
AGENT_TYPE_PROMPT_CENTER = "PromptCenter"

DONE_TEXT = "[DONE]"



# 该账号用不了这个模型（重试无意义）→ (账号, 模型) 负缓存。
# `InferHub.002002009.404 model is not registered` / `InferHub.4004.200
# benefit not found` 均来自逆向记录 §7 实测原文；后者是上游「权益未领取」
# 文案（福利链路已下线，仍保留：命中即模型确实拿不到，值得负缓存）。
_MODEL_ABSENT_MARKERS = ("002002009", "not registered", "4004.200", "benefit not found")
# 该账号对该模型**没有调用权限**（企业侧未开通 / 权限被收回）→ 与
# `_MODEL_ABSENT_MARKERS` 同处置：(账号, 模型) 负缓存，换号重试无意义。
#
# 实测原文 `TM.000010051 您当前无权调用该模型，请联系企业管理员开通。`
# （2026-12-02 三条 codearts 凭证在 `deepseek-v4.1-flash` 上同时命中）。
#
# 必须排在下面的 `"1005" in text` **之前**：`TM.000010051` 的子串里含 `1005`，
# 原来会被判成「权益耗尽」→ **12h 账号级冷却**。实测后果最刺眼的一例是
# 账号额度 600/600 全满、`glm-5.3-flash` / `kimi-k3.1-pro` 实测都能正常出字，
# 却因为一个模型的无权限被整条账号冻结 12 小时（连能用的模型一起封死）。
# 判 BLOCKED（MODEL_SCOPED_KINDS）才是正确作用域：只挡 (账号, 模型) 这一格。
_MODEL_FORBIDDEN_MARKERS = ("TM.000010051", "无权调用该模型",
                            "no right to call", "no permission to call")
# 内容安全拒答模型输出（实测形如 `InferHub.ModelArts.81011.403 <message>`）。
# 这是请求内容触发的拒绝，同 body 换任何账号都会命中，必须不冷却、不重试、
# 归因到发起者（executor 的 `_content_rejection_reason` 优先拦截，记
# `content_rejected` 并累计冻结；这里的 INVALID 是分类兜底）。
_CONTENT_REJECTION_CODE = "81011"
# 「权益/额度耗尽」的业务码判据：仍按子串命中 `1005`（上游真实形态未取得
# 一手证据，`ChatAgent.00001005` 一类**不能漏**），只把已实测确认属于其它语义
# 的两类点分码排除在外：
#   - `TM.000010051` 无模型权限（见 `_MODEL_FORBIDDEN_MARKERS`，本就前置返回）
#   - `InferHub.001001005` 参数无效（见 `_PARAM_INVALID_MARKERS`，本就前置返回）
# 这里再排一次是**兜底**：上面任一 marker 若因上游改文案而未命中，也不该让
# 请求侧 / 权限侧的错误退化成 12h 账号级冷却。
# 用 `\b1005\b` 全局收紧是错的：`00001005` 里 `1005` 前后都不是词边界，
# 会把真额度耗尽判丢（2026-12-02 核对发现，已回退该写法）。
_QUOTA_FALSE_POSITIVE_MARKERS = ("000010051", "001001005")
_QUOTA_CODE_RE = re.compile(r"1005")
# 并发会话打满：上游点名「在途满了」（`TM.00001041`、并发），排空即恢复，
# 走 CONCURRENCY 的 60s 首枪冷却，不套 MODEL 的翻倍退避（一次打满锁 10min 太久）。
_CONCURRENCY_MARKERS = ("00001041", "并发")
# 模型级限流：上游点名当前模型（TPM、429 等），配额类限流恢复慢，走 MODEL。
_MODEL_THROTTLE_MARKERS = ("tpm", "429", "rate limit", "throttl")
# 请求与**模型能力**不匹配（换账号没用、重试也没用）→ INVALID，跳过该上游。
# `InferHub.001001020.406 The request model is not multimodal` 是实测原文：
# 请求带了图片而该模型不支持多模态。这是「模型 + 请求形态」的确定性拒绝，
# 同渠道换任何一个号都会回同一条错误，所以必须跳过**整个上游**去试真正
# 支持图片的渠道。
#
# 曾归 `REQUEST`（换号重试）——那是按「请求体坏 / 渠道风控」的经验套的，对
# 多模态错误是错的：2026-11-01 22:18–22:20 四个带图请求，每条都在 codearts
# 的 3 条凭证上各失败一次，`MAX_ROTATE = 3` 被同一渠道吃满，请求根本没机会
# 落到 `supports_images=True` 的 codebuddy，最终 400 收尾（4 条未救回失败）。
# 与 `classify_status` 一致：同样的错误走 HTTP 400 时本来就走 INVALID。
_MODEL_CAPABILITY_MARKERS = ("001001020", "not multimodal")
# CloudWAF 拦截：上游可能回 HTTP 403 / 502 或流内信封
# `InferHub.MaaS.003002002.502 请求被 CloudWAF 访问被拦截`。这是上游网关
# 层拦截而非账号失效，必须判 UPSTREAM_SERVER（零冷却、仅换号），否则 403
# 会被 401/403 → DEAD 误杀整池健康号、502 会落 OTHER 累计冷却。判据要求
# 同时命中错误码与 WAF 文案，避免把普通 403 / 502 放成可重试。
_WAF_BLOCK_CODE = "inferhub.maas.003002002.502"
_WAF_BLOCK_MARKERS = ("cloudwaf", "访问被拦截")


def _is_waf_block_message(text: str | None) -> bool:
    """CloudWAF 拦截报文（大小写不敏感）；HTTP 与流内信封共用此判据。"""
    lowered = (text or "").lower()
    return _WAF_BLOCK_CODE in lowered and any(
        marker in lowered for marker in _WAF_BLOCK_MARKERS)


# 请求参数本身不合法：`InferHub.001001005.400 The request param is invalid,
# Please check it`（实测原文，2026-11-03 14:41 三条 codearts 凭证相继命中）。
#
# 必须排在下面的 `"1005" in text` 之前：`001001005` 是上游错误码前缀，子串里
# 含 `1005`，会命中「权益耗尽」那条**子串**判据 → PLAN → 12h 账号级冷却。
# 实测后果是三条凭证依次被判「套餐耗尽」，整条渠道（约 2.2 万剩余积分）空转
# 12h，全部负载压到 codebuddy。语义上这条是请求侧问题：换号无用、换渠道/改
# 请求才有用，判 INVALID（REJECT_KINDS：跳过整个上游并以 400 收尾）。
#
# 与 `001001020`（能力不匹配）同一手法：都用错误码前缀做前置 marker，不靠
# 业务码数字匹配——`CODE.001001005.400` 这种「点分前缀 + 子码」形态里，任何
# 裸子串判据都会误伤。同族参数错误（top_p=0 / 非法 tool type / 超长）一并
# 归请求无效，不落 OTHER 累计冷却。
_PARAM_INVALID_MARKERS = (
    "001001005", "param is invalid",
    "001001028", "top_p cannot be zero",
    "001001014", "tool type is invalid",
    "001001017", "length over limit",
)
# 消息角色不合法：`InferHub.001001044.400 Message role cannot empty`（实测
# 2026-11-17 20:00–20:51 同一报文在 codearts 三条凭证上相继命中）。触发源是
# OpenAI 的 `developer` 角色变体：上游只认 system/user/assistant/tool（v2 现已
# 在 `prepare_body` 归一为 system，这里兜住其它形态）。
#
# 与 `001001005` 同属请求侧错误，判 INVALID：换号、换渠道都回同一条 400，
# 必须跳过该上游并以 400 收尾。判 OTHER 的代价是累计 3 次 → 整条渠道冷却
# 10min——一个坏报文就能打掉整个渠道（每次请求都会在 3 个号上各撞一次）。
_ROLE_INVALID_MARKERS = ("001001044", "message role cannot empty")
# HTTP 状态码侧的限流/并发标记。与流内业务码不同，这里判的是**响应体文本**：
# 上游把并发超限放在 HTTP 400（不是 429），命中即应算可重试的限流。
# 并发与否的区分见 _CONCURRENCY_MARKERS（先判并发，再判模型级限流）。
_STATUS_THROTTLE_MARKERS = ("00001041", "tpm", "并发", "rate limit", "throttl")
# 令牌端点判定「这张 refresh_token 已经废了」的标记（实测原文，绑定关系见
# credential.py 模块文档）。命中即无法自愈：程序换不出新票，只能重新登录。
# 这里只收上游点名的那几类终态——网络抖动 / 5xx / 限流都是可重试的，误判成终态
# 会让一次偶发故障永久废掉一条好凭证。
_RELOGIN_MARKERS: tuple[str, ...] = (
    "invalid refresh token",        # STS5.1806：一次性票已被消费或已失效
    "the refresh token has been used",
    "invalid client id",            # 绑定项 client_id 不符
    "invaliddpopheader",            # 绑定项 DPoP 私钥不匹配
    "invalid_grant",                # OAuth 标准错误码
)
# 临时凭证过期（`APIG.0602 the security token has expired`）。
_STS_EXPIRED_MARKERS: tuple[str, ...] = ("apig.0602", "security token has expired")
# 结构性噪声行（心跳、被截断的裸括号）：整行只有空白与 `[]:,`，无 JSON 语义。
# `_data_payload` 会放行 `{`/`[` 开头的行，实测上游偶发只发一个括号的心跳。
_SSE_NOISE_RE = re.compile(r"^[\s{}\[\]:,]*$")


@dataclass(slots=True)
class TextSnapshot:
    """累计全文 → 增量（替换语义）。

    上游快照帧给的是「当前完整文本」而非 delta。直接转发全文会让客户端把
    已展示的内容再追加一遍（重复输出），因此必须做差：

    * 新文本以旧文本为前缀 → 只发新增后缀（常态）；
    * 否则（上游改写 / 回退 / 换了新回答）→ 无法做增量，整段重发。
      宁可重复一段，也不能丢内容。
    """

    _emitted: str = ""

    def delta(self, text: str) -> str:
        if text == self._emitted:
            return ""
        delta = (text[len(self._emitted):]
                 if text.startswith(self._emitted) else text)
        self._emitted = text
        return delta


async def iter_data_lines(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """字节流 → 逐行 `data:` 载荷（也有空行分隔，逐行读取天然跳过它们）。

    增量 UTF-8 解码，避免多字节字符被块边界切断后变成替换字符。单行缓冲设
    上限：上游一直不吐换行时 buffer 会无界增长（同 engine/sse.py 的防护）。
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    buffer = ""
    async for chunk in chunks:
        buffer += decoder.decode(chunk)
        if len(buffer) > MAX_DATA_LINE_CHARS:
            raise SSEFrameTooLarge(
                f"CodeArts data line exceeds {MAX_DATA_LINE_CHARS} characters")
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            payload = _data_payload(line)
            if payload:
                yield payload
    tail = _data_payload(buffer)          # 末行没有换行符
    if tail:
        yield tail


def _data_payload(line: str) -> str:
    """一行 → JSON 载荷；无下游语义的行（事件名/编号/注释/空行）返回空串。

    `data:[DONE]` 是流结束哨兵（非 JSON），原样保留给 `parse_line` 识别。
    """
    text = line.strip()
    if text.startswith("data:"):
        return text[5:].strip()
    if text.startswith("{"):
        return text                      # 实测部分行没有 `data:` 前缀
    return ""


def parse_line(line: str, snapshot: TextSnapshot) -> list[Event]:
    """一行载荷 → 中立事件列表（同帧可能同时带正文/思考/usage/finish）。"""
    text = line.strip()
    if text == DONE_TEXT:
        return [Event(kind=EventKind.FINISH, finish_reason="stop")]
    if _SSE_NOISE_RE.match(text):
        # 心跳 / 被截断的裸括号行：无可映射语义，跳过而不是让整条响应以
        # unparsable 失败（那会把一次心跳升级成 500，实测发生过）。
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise UpstreamProtocolViolation("unparsable CodeArts SSE data") from error
    if not isinstance(payload, dict):
        raise UpstreamProtocolViolation("CodeArts SSE data is not an object")
    return _events_from_payload(payload, snapshot)


def _events_from_payload(payload: dict[str, Any], snapshot: TextSnapshot) -> list[Event]:
    events = _events_from_payload_raw(payload, snapshot)
    model = payload.get("model")
    if isinstance(model, str) and model:
        for event in events:
            event.model = model
    return events


def _events_from_payload_raw(payload: dict[str, Any],
                             snapshot: TextSnapshot) -> list[Event]:
    error_code = payload.get("error_code")
    if isinstance(error_code, str) and error_code not in ("", "0"):
        # 业务错误内嵌在 HTTP 200 的流里：分类在解析时定死（单一来源）。
        message = payload.get("error_msg")
        detail = f"{error_code} {message}".strip() if isinstance(message, str) else error_code
        return [Event(kind=EventKind.ERROR, error_code=None, error_message=detail,
                      error_kind=classify_error_code(detail))]

    events: list[Event] = []
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        # 标准 OpenAI chunk（v2 端点实测形状）：增量在 choices[].delta。
        events.extend(_events_from_choices(choices))
    text = payload.get("text")
    if isinstance(text, str):
        # 旧形状：`text` 是累计全文 → 用快照做差。
        if text == DONE_TEXT:
            events.append(Event(kind=EventKind.FINISH, finish_reason="stop"))
        else:
            delta = snapshot.delta(text)
            if delta:
                events.append(Event(kind=EventKind.CONTENT, content=delta))
    delta_payload = payload.get("delta")
    if isinstance(delta_payload, dict):
        # 旧形状的独立 delta 帧。
        events.extend(_delta_events(delta_payload))
    # usage 可能在收尾帧（choices 为空）单独给出，故在顶层统一取。
    usage_object = payload.get("usage")
    if isinstance(usage_object, dict):
        events.append(Event(kind=EventKind.USAGE, usage=_usage_object(usage_object)))
    else:
        usage = _usage(payload)                      # 旧形状：token 数平铺在顶层
        if usage is not None:
            events.append(Event(kind=EventKind.USAGE, usage=usage))
    return events


def _events_from_choices(choices: list[Any]) -> list[Event]:
    events: list[Event] = []
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            events.extend(_delta_events(delta))
        finish_reason = choice.get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason:
            events.append(Event(kind=EventKind.FINISH, finish_reason=finish_reason))
    return events


def _delta_events(delta: dict[str, Any]) -> list[Event]:
    """增量块 → 内容 / 思考 / 工具调用事件（空串与非字符串一律忽略）。"""
    events: list[Event] = []
    tool_calls = delta.get("tool_calls")
    if isinstance(tool_calls, list):
        kept = [call for call in tool_calls if isinstance(call, dict)]
        if kept:
            events.append(Event(kind=EventKind.TOOL_CALLS, tool_calls=kept))
    content = delta.get("content")
    if isinstance(content, str) and content:
        events.append(Event(kind=EventKind.CONTENT, content=content))
    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        events.append(Event(kind=EventKind.REASONING, content=reasoning))
    return events


def _usage(payload: dict[str, Any]) -> Usage | None:
    """旧形状：token 数平铺在顶层。"""
    input_tokens = _as_int(payload.get("prompt_tokens"))
    output_tokens = _as_int(payload.get("completion_tokens"))
    if input_tokens is None and output_tokens is None:
        return None
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens)


def _usage_object(usage: dict[str, Any]) -> Usage:
    """标准 OpenAI `usage` 对象（v2 收尾帧）。"""
    return Usage(input_tokens=_as_int(usage.get("prompt_tokens")),
                 output_tokens=_as_int(usage.get("completion_tokens")),
                 cached_tokens=_details_int(
                     usage, "prompt_tokens_details", "cached_tokens"),
                 reasoning_tokens=_details_int(
                     usage, "completion_tokens_details", "reasoning_tokens"))


def _details_int(usage: dict[str, Any], details_key: str, key: str) -> int | None:
    """details 子对象优先，顶层同名字段兜底（与其他 provider 同构）。

    上游实测把两个字段放在 details 里（`cached_tokens` 未命中时报 0，是有效值
    而非缺失），顶层只是兼容形状。details 值非法（非数值 / bool）时回落顶层，
    仍缺则 None——绝不把「未上报」量化成 0。
    """
    details = usage.get(details_key)
    value = details.get(key) if isinstance(details, dict) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return _as_int(usage.get(key))


def _as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def classify_error_code(code: str | None) -> ErrKind:
    """流内业务码（字符串）分类。

    只有 `002002009.404`（模型未注册）与 `4004.200`（上游对应「权益未领取」，
    福利下线前的实测原文）是逆向记录里的实测原文，其余按语义就近映射；
    未识别的一律 OTHER（累计 3 次 → 10m 整条渠道冷却），绝不猜测成更重的死禁。
    """
    text = (code or "").strip().lower()
    if not text or text == "0":
        return ErrKind.OTHER
    if _is_waf_block_message(text):
        # CloudWAF 拦截：上游网关层瞬时拒绝，不罚号、只换号（与 HTTP 403/502 同判据）。
        return ErrKind.UPSTREAM_SERVER
    if any(marker in text for marker in _MODEL_ABSENT_MARKERS):
        return ErrKind.BLOCKED
    if any(marker.lower() in text for marker in _MODEL_FORBIDDEN_MARKERS):
        # 「无权调用该模型」= 该账号对这个模型没有权限，换号无意义，但账号
        # 本身（额度、其它模型）完全正常。必须判 BLOCKED（(账号,模型) 负缓存），
        # 绝不能落到下面的额度判据变成 12h 账号级冷却（见 marker 注释）。
        return ErrKind.BLOCKED
    if any(marker in text for marker in _CONCURRENCY_MARKERS):
        return ErrKind.CONCURRENCY
    if any(marker in text for marker in _MODEL_THROTTLE_MARKERS):
        return ErrKind.MODEL
    if _CONTENT_REJECTION_CODE in text:
        # 内容安全拒答（81011）：不冷却、不重试，由 executor 走内容拒绝记账。
        return ErrKind.INVALID
    if any(marker in text for marker in _MODEL_CAPABILITY_MARKERS):
        # 模型能力不匹配（带图请求打到非多模态模型）：换同渠道任何一个号
        # 都会回同一条错误，必须跳过整个上游。判 REQUEST 会逐个号去撞，
        # 3 条凭证正好吃满 max_rotate（见 _MODEL_CAPABILITY_MARKERS 注释）。
        # 统计口径独立成 `model_capability`：处置同 INVALID（跳过上游 + 400），
        # 但归因面板要说「这个模型不支持这次请求形态」而不是「请求写错了」。
        return ErrKind.CAPABILITY
    if any(marker in text for marker in _PARAM_INVALID_MARKERS):
        # 请求参数不合法（001001005）：见 _PARAM_INVALID_MARKERS 注释。必须排在
        # `"1005" in text` 之前，否则子串 `1005` 会把「参数无效」判成「权益耗尽」。
        return ErrKind.INVALID
    if any(marker in text for marker in _ROLE_INVALID_MARKERS):
        # 消息角色不合法（001001044）：见 _ROLE_INVALID_MARKERS 注释。请求侧
        # 问题，判 INVALID 跳过上游；判 OTHER 会累计成整渠道 10min 冷却。
        return ErrKind.INVALID
    if (_QUOTA_CODE_RE.search(text)
            and not any(m in text for m in _QUOTA_FALSE_POSITIVE_MARKERS)) \
            or "quota" in text or "insufficient" in text:
        return ErrKind.PLAN
    if "apig.0301" in text or "decrypt token" in text:
        return ErrKind.DEAD
    return ErrKind.OTHER


def relogin_required(body: bytes) -> str:
    """令牌端点的非 2xx 响应体 → 该凭证是否已**不可自愈**，需要重新登录。

    返回可直接展示的原因（不含上游正文，符合 不回显上游响应的约束）；
    可重试的失败（网络、5xx、限流、绑定项齐全的普通 4xx）返回空串。

    为什么必须在这里判终态而不是让 RefreshTask 重试：refresh_token 一次性，
    被消费/失配之后每次重试都是同一张废票。判错的代价是「一次偶发故障永久
    废掉一条好凭证」，所以只认 `_RELOGIN_MARKERS` 里上游点名的那几类。
    """
    text = body_text(body)
    if any(marker in text for marker in _RELOGIN_MARKERS):
        return "刷新令牌已失效，需重新登录"
    return ""


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码 + body 业务码分类（判定顺序即优先级）。

    与 CodeBuddy / TRAE 同序，只把 CodeArts 自己的标记点加进来：
    `APIG.0301 decrypt token fail` 实测是签名/临时凭证失效（会话失效）。
    """
    text = body.decode("utf-8", errors="replace")
    lowered = text.lower()
    codes = business_codes(text)
    if _is_waf_block_message(text):
        # 与流内 `classify_error_code` 同判据：CloudWAF 拦截（HTTP 403/502）
        # 不是账号失效，必须排在 401/403 → DEAD 与 5xx → OTHER 之前。
        return ErrKind.UPSTREAM_SERVER
    if status == 402 or 14018 in codes:
        return ErrKind.CREDIT
    if 1005 in codes:
        return ErrKind.PLAN
    if any(m.lower() in lowered for m in _MODEL_FORBIDDEN_MARKERS):
        # 与流内 `classify_error_code` 同判据：无模型权限 → (账号,模型) 负缓存。
        # 必须排在下面的 `400 → INVALID` 之前：INVALID 会让每个号各撞一次，
        # 而这里换号同样无用，但作用域只该是这一格模型，不是整条账号。
        return ErrKind.BLOCKED
    if _CONTENT_REJECTION_CODE in lowered:
        # 与流内 `classify_error_code` 同判据：内容安全拒答（81011）不冷却、
        # 不重试，executor 会优先走内容拒绝记账。必须排在 401/403 → DEAD 之前。
        return ErrKind.INVALID
    if any(m in lowered for m in _MODEL_CAPABILITY_MARKERS):
        # 与流内 `classify_error_code` 同判据：模型能力不匹配（带图请求打到
        # 非多模态模型）换号无用，跳过整个上游；统计记 `model_capability`。
        return ErrKind.CAPABILITY
    if status in (400, 404) and (
           11102 in codes or any(m in lowered for m in _MODEL_ABSENT_MARKERS)):
        return ErrKind.BLOCKED
    if status == 400 and any(m in lowered for m in _PARAM_INVALID_MARKERS):
        # 与流内 `classify_error_code` 同判据：请求参数不合法（001001005 /
        # 001001028 / 001001014 / 001001017）→ INVALID，跳过上游且不冷却凭证。
        # 只认 HTTP 400（与下方 400 → INVALID 同范围），不影响 403/5xx 分类。
        return ErrKind.INVALID
    # 临时凭证过期（`APIG.0602`，实测走 HTTP 400）：账号级的**可恢复**故障——
    # 预刷新任务下一轮就会换上新 STS 凭证。必须排在下面的 `400 → INVALID` 之前：
    # INVALID 的语义是「请求本身无效」，换 provider 也没用且不冷却，客户端只会
    # 收到 `model not available on any configured upstream`（实测 84 条 APIG.0602
    # 全走这条）。也不能判 DEAD：硬禁用会让预刷新任务跳过该凭证（`candidates()`
    # 的 disabled 分支），反而断掉唯一的自愈路径。短冷却既挡住对同一张废凭证的
    # 连续打，又把接管权留给 RefreshTask。
    if any(m in lowered for m in _STS_EXPIRED_MARKERS):
        return ErrKind.SOFT
    if status in (401, 403):
        return ErrKind.DEAD
    if status == 404:
        return ErrKind.SOFT
    # 限流/并发会话标记：HTTP 400 与 429 都可能承载（实测并发超限走 400 +
    # `TM.00001041`）。统一判为可重试的限流，避免 400 落进 INVALID → 换号重试
    # 也没用、且不触发冷却（与流内 classify_error_code 一致）；其中并发打满
    # 另判 CONCURRENCY（60s 首枪、同链升级），不套 MODEL 的翻倍退避。
    if status in (400, 429) and any(
            m in lowered for m in _STATUS_THROTTLE_MARKERS):
        if any(m in lowered for m in _CONCURRENCY_MARKERS):
            return ErrKind.CONCURRENCY
        return ErrKind.MODEL
    if status == 429:
        return ErrKind.SOFT
    if status == 400:
        return ErrKind.INVALID
    return ErrKind.OTHER


# ------------------------------------------------------------------ 每日签到
# 上游 status 语义（实测三账号同时覆盖到三档，务必区分）：
#   ELIGIBLE  → 可领，`claimable=true`、`pendingTotalAmount` 是待领积分数
#   CLAIMED   → **已领但未确认**（实测 hid_z- 就是这一档）。这不是终态：漏掉
#               `/v1/ops/confirm` 积分可能不到账，故必须补一次确认而不是当已签。
#   CONFIRMED → 已领且已确认（终态）
#   CONSUMED  → 已领且已花掉（终态）
CHECKIN_ELIGIBLE = "ELIGIBLE"
CHECKIN_CLAIMED = "CLAIMED"
CHECKIN_DONE = ("CONFIRMED", "CONSUMED")


def campaign_type(campaign: dict[str, Any] | None) -> str:
    """活动类型标识 → 归一后的字符串；缺失/形状不对返回空串。

    优先 `type`；退化时读 `extra.triggerEvent`（`user.login` → `USER_LOGIN`）。
    两者是上游同一件事的两个字段，实测同时出现；只认 `type` 时，一次只剩
    `triggerEvent` 的响应会落到 `campaignId == 1` 兼容分支，报「活动未开放」
    并按成功封账——签到从此静默失效。
    """
    if not isinstance(campaign, dict):
        return ""
    value = campaign.get("type")
    if isinstance(value, str) and value.strip():
        return value.strip()
    extra = campaign.get("extra")
    if not isinstance(extra, dict):
        return ""
    trigger = extra.get("triggerEvent")
    if not isinstance(trigger, str) or not trigger.strip():
        return ""
    # `user.login` → `USER_LOGIN`：上游两种写法指同一个活动类型。
    return trigger.strip().replace(".", "_").upper()


def campaign_id(campaign: dict[str, Any] | None) -> int:
    """活动 `campaignId` → int；缺失/非 int 返回 0。

    claim / confirm 的 body 必须带当轮响应里的真实 ID（上游会换：2026-11 从
    1 换成 34）。0 表示「上游没给」，该轮必然失败而不是打着旧 ID 去打错活动。
    """
    if not isinstance(campaign, dict):
        return 0
    return _as_int(campaign.get("campaignId")) or 0


def daily_credit_campaign(data: dict[str, Any]) -> dict[str, Any] | None:
    """delivery 响应 → 每日签到活动条目；找不到返回 None。

    上游把活动列表包在 `data.items`（不是顶层），实测同时返回推荐码 / 新用户 /
    学生认证 / 每日签到四条。**不按 `campaignId` 挑**：上游会换 ID（2026-11 从
    1 换成 34）也会改面额（1000 → 100 积分），按 ID 匹配会让签到静默失效——
    表现为任务每天「成功」封账、官网任务仍在、积分不增加。稳定标识只有
    `type == USER_LOGIN`（等价于 `extra.triggerEvent == user.login`）。

    同类型命中多条时优先 `claimable=true`（今天还没领的那条），否则取第一条；
    `campaignId` 1 只作为极老响应的兼容兜底（那时上游还没有 `type` 字段）。
    字段缺失或形状不对一律返回 None（上游改版不该让签到任务抛异常，调用方把
    None 归一为「活动未开放」）。

    **`type` 与 `extra.triggerEvent` 等价**（均已由 `campaign_type` 归一）：
    `type` 缺失只有 `triggerEvent` 时同样命中，否则一次字段调整就会让签到
    静默失效（见 `campaign_type` 的注释）。
    """
    if not isinstance(data, dict):
        return None
    envelope = data.get("data")
    if not isinstance(envelope, dict):
        return None
    items = envelope.get("items")
    if not isinstance(items, list):
        return None
    candidates: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = campaign_type(item)
        if (kind == CAMPAIGN_TYPE_DAILY_LOGIN
                or (not kind
                    and _as_int(item.get("campaignId"))
                    == CAMPAIGN_DAILY_CREDIT_LEGACY)):
            candidates.append(item)
    if not candidates:
        return None
    for candidate in candidates:
        if campaign_claimable(candidate):
            return candidate
    return candidates[0]


def campaign_status(campaign: dict[str, Any] | None) -> str:
    """活动 `status` → 归一后的字符串；缺失/非字符串返回空串。"""
    if not isinstance(campaign, dict):
        return ""
    status = campaign.get("status")
    return status.strip() if isinstance(status, str) else ""


def campaign_claimable(campaign: dict[str, Any] | None) -> bool:
    """活动是否**当前**可领。

    只认上游显式的 `claimable=true`。活动存在 ≠ 可领（实测今日已领的账号
    `claimable` 为 false），靠 status 推断会漏掉「已领未确认」那一档。
    """
    return isinstance(campaign, dict) and campaign.get("claimable") is True


def campaign_credit(campaign: dict[str, Any] | None) -> float | None:
    """活动 `benefitAmount` → 积分数；缺失/非数值返回 None（不猜）。"""
    if not isinstance(campaign, dict):
        return None
    value = campaign.get("benefitAmount")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def campaign_end_epoch(campaign: dict[str, Any] | None) -> int | None:
    """活动 `extra.endTime`（ISO8601 UTC）→ epoch；缺失/畸形返回 None。

    用于「活动已结束就别再去 claim」。返回 None 时调用方**不**按过期处理——
    宁可多调一次上游（幂等），也不因为解析失败把当天积分白白丢掉。
    """
    if not isinstance(campaign, dict):
        return None
    extra = campaign.get("extra")
    if not isinstance(extra, dict):
        return None
    text = extra.get("endTime")
    if not isinstance(text, str) or not text.strip():
        return None
    return _parse_iso8601(text.strip())


def campaign_name(campaign: dict[str, Any] | None) -> str:
    """活动 `title`；缺失时给通用名，让管理台永远有可显示的活动名。"""
    if isinstance(campaign, dict):
        title = campaign.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    return "每日签到领积分"


def _parse_iso8601(text: str) -> int | None:
    """`2026-12-30T16:00:00Z` → epoch 秒；不可解析返回 None。

    只认结尾的 `Z`（上游实测就是 UTC），不带时区后缀的按 UTC 处理——上游
    若改成带偏移量，由 Python 的 `fromisoformat` 直接处理。
    """
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return int(parsed.timestamp())
