"""Provider 协议与中立类型（细接口，中立事件层预留）。

Provider 承担上游协议私有部分：发请求、解析事件、分类错误、凭证生命周期与额度探测。
调度、冷却、重试、统计在共享引擎（engine/）。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any, ClassVar, Protocol, runtime_checkable


def carries_openai_stream_options(provider: object) -> bool:
    """渠道出口是否为原生 OpenAI `chat/completions` 形状（缺省 **False**）。

    只有声明了 `openai_stream_body = True` 的渠道，引擎才会在出口补
    `stream_options.include_usage`（见 `engine/executor._with_stream_usage`）：
    Anthropic / Gemini / 各渠道私有信封会静默丢掉不认识的字段，往里塞
    `stream_options` 拿不到 usage，只是给上游多一个未知字段。
    同理**已自行注入的渠道**（codebuddy）不声明：它的 `prepare_body` 有自己的
    口径，引擎层再补一次属于重复改写。
    """
    return getattr(provider, "openai_stream_body", False) is True


def supports_embeddings(provider: object) -> bool:
    """渠道是否声明了向量能力（`Provider.supports_embeddings`，缺省 **False**）。

    可选能力的默认值是「没有」，所以未声明该属性的替身 / 渠道一律视为不支持
    ——这是**声明式**默认，不是对 `create_embeddings` 的方法存在性探测：路由
    只看这个布尔标记，给渠道补个桩方法不会静默改变出口白名单。
    """
    return getattr(provider, "supports_embeddings", False) is True


class EventKind(StrEnum):
    CONTENT = "content"
    REASONING = "reasoning"
    TOOL_CALLS = "tool_calls"
    USAGE = "usage"
    FINISH = "finish"
    ERROR = "error"


class ErrKind(StrEnum):
    """错误分类 → 冷却时长。

    分类的粒度决定冷却的作用域：账号级（PLAN/SOFT/DEAD/OTHER/RESTRICTED）与
    模型级（MODEL/BLOCKED）必须分开，否则单个模型打满会连累同账号的
    其他模型（实测 6004 只冷却触发的那个模型）。
    """

    PLAN = "plan"      # 权益耗尽（1005）→ 12h 长冷却
    # 余额不足（402 / 14018）：等签到恢复，冷却到次日 04:00 而非固定时长
    CREDIT = "credit"
    SOFT = "soft"      # 限流/404 → 60s，不累计错误数
    DEAD = "dead"      # session 失效 → 硬禁用
    # 账号被上游风控限制（CodeBuddy 11140「request illegal」）：账号级长冷却、
    # **当前请求不再换号**。与 DEAD 的区别：DEAD 是凭据本身失效（重登可恢复，
    # 因此永久禁用 + 人工 revive），RESTRICTED 是上游按账号/IP 拉黑（本地无解，
    # 到期自动半开，逐个号去撞只会扩大标记面）。
    RESTRICTED = "restricted"
    OTHER = "other"    # 其他 4xx/5xx → 累计，连续 3 次 → 10m
    INVALID = "invalid"  # 请求无效（如模型不存在）→ 不冷却凭证，直接 400 回客户端
    # 模型级限流（6004）：只冷却触发的那个模型，切其他模型立即可用
    MODEL = "model"
    # 并发会话打满（CodeArts TM.00001041）：在途排空即恢复，首枪用 60s 短冷却，
    # 不套 MODEL 的翻倍退避（一次打满锁 10min 起、翻倍到 2h 太久，见 scheduler）；
    # 只有「冷却到期后立刻又被打满」才按命中链升级，封顶按渠道分档
    # （默认 5min；raccoon 这类分钟级频率窗口 30min）。
    CONCURRENCY = "concurrency"
    # 该后端无此模型（11102）：(账号, 模型) 负缓存，重试无意义
    BLOCKED = "blocked"
    # 渠道端点级拒绝（TRAE `llm_utils_chat` 的 4011「rate limit」）：上游对
    # **整条通路**的调用方限流，不是这个账号的额度/状态问题（同池零消耗的冷号
    # 同样被拒，见 issue #205）。处置是「零账号惩罚 + 跳过整个渠道」：换号、
    # 换模型、重登都无效，只能等上游放开这条通路。若按 OTHER 累计，一次请求
    # 轮换 3 个号、约 3 轮就把整池锁 10min，并把人引向无效的运维动作。
    ENDPOINT = "endpoint"
    # 请求级错误（请求体坏 11101 / 渠道风控 11128 / 图片无效 11135）：不是
    # 账号的问题，不冷却、不累计；仍会换号重试。上下文超限（11115）走
    # CONTEXT、模型能力拒绝（CodeArts 001001020）走 CAPABILITY，三者处置
    # 相同但统计口径分开（见各自定义）。
    REQUEST = "request"
    # 上下文超限（CodeBuddy 11115 `prompt is too long: N > M maximum`）：与
    # REQUEST 同一处置（不冷却、不累计、换号重试），但统计要单独成类——
    # 归进 `invalid_request` 时归因面板显示「请求无效」，读起来像客户端参数
    # 写错了，实际动作是「精简上下文或换长窗口模型」（实测 2026-11-02 23:32
    # `1056943 tokens > 1048576 maximum`）。
    CONTEXT = "context"
    # 带图/带 tools 的请求形态被上游拒收（CodeBuddy 11133）：与 REQUEST 同一
    # 处置（不冷却、不累计、仍换号），但统计要单独成类——归 `invalid_request`
    # 读起来像客户端参数写错了，实际动作是「换图片格式（png/jpeg/webp）或修
    # 工具 schema」（上游实测与图片格式强相关，见 events._IMAGE_FORMAT_CODE）。
    IMAGE_FORMAT = "image_format"
    # 模型能力不匹配（CodeArts `InferHub.001001020.406 The request model is not
    # multimodal`）：与 INVALID 同一处置（跳过整个上游、全部拒绝才 400），
    # 但统计单独成类——「请求无效」会让运维去查参数，实际是「这个模型不支持
    # 这次请求形态（带图），换支持多模态的模型/渠道」。
    CAPABILITY = "capability"
    # 排队中（上游明确回 `isQueued` / `RESOURCE_LIMIT` + `retryAfterSeconds`）：
    # 既不是账号故障也不是请求错误，是「这个号现在满了，等 N 秒再打它」。
    # 不冷却、不累计、不占轮换预算，等在原号上重开（见 executor 的排队重开）。
    # 与 SOFT 的关键差别：SOFT 冷却 60s 且换号，排队按上游点名的秒数等在原号。
    QUEUE = "queue"
    # 本机网络/DNS 故障（`httpx.ConnectError` / `socket.gaierror`）：失败发生在
    # 连上游之前，与具体凭证无关。归 SOFT 会冷却整池健康号（实测 2026-11-05
    # 睡眠唤醒后 DNS 未就绪，六渠道同时 ENOTFOUND，短冷却把 codebuddy 全部号
    # 打成「无可用凭证」）。与 REQUEST/CONTEXT 同为**零动作**，但统计口径单独
    # 成类，避免归因面板把本机故障读成「上游超时」。
    NETWORK = "network"
    # 上游响应不符合协议（非 JSON / 字段缺失 / 形状不符 / SSE 帧超限 /
    # 会话票据失效）。
    # **为什么这类错误不罚号**：坏的是上游这一路的响应，不是这个账号的额度、
    # 状态或请求参数——冷却凭证只会把一个健康号打成不可用，六渠道同时抖动时
    # 还会放大成「整池无可用凭证」（与 NETWORK 同一教训）。换号重试即可。
    # **为什么必须留痕**：这类异常此前从 `_classify` 返回 None 直接上抛，被
    # `stream_guarded` 兜成 500 `internal_error`：不冷却、不写 `usage_events`，
    # 归因面板里连痕迹都没有，已出帧的 token（上游可能已真实计费）全部漏记。
    # 零动作不等于零记录：与 REQUEST/CONTEXT 同为零惩罚，但统计必须单独成类，
    # 让运维一眼看出是「渠道响应异常」而非自己参数写错。
    UPSTREAM_PROTOCOL = "upstream_protocol"
    # 裸上游 5xx（响应无业务码，CodeBuddy 500/502/503）：上游服务端瞬时故障，
    # 不是这个号的额度/状态/请求问题（workbuddy2api-panel 12-16 口径）。
    # 与 REQUEST/CONTEXT 同为**零动作**（不冷却、不累计、只换号），但统计与
    # 日志单独可辨：归 OTHER 会连续 3 次把健康号冷却 10m。
    UPSTREAM_SERVER = "upstream_server"


# 冷却作用域是「(凭证, 模型)」而非整个凭证的错误类别。
# 账号级冷却必须显式清空模型级条目（见 scheduler.note_error），
# 否则上一次模型级限流的豁免会泄漏到本次账号级冷却上（换模型错误绕过）。
MODEL_SCOPED_KINDS = frozenset({ErrKind.MODEL, ErrKind.BLOCKED, ErrKind.CONCURRENCY})

# 零动作分类：不是账号/凭证的错，不冷却、不累计，只换号重试。
# REQUEST = 请求体坏 / 渠道风控；CONTEXT = 上下文超限（11115）；
# NETWORK = 本机 DNS/连接失败（连上游之前就失败，惩罚凭证只会放大网络抖动）；
# UPSTREAM_PROTOCOL = 上游响应不符合协议（非 JSON / 形状不符 / SSE 帧超限 /
# 会话票据失效）——同样不罚号，但调用点仍要落一行 `usage_events` 留痕。
# ENDPOINT = 整条通路对调用方限流（TRAE 4011）：同样零账号惩罚，但**跳过整个
# 渠道**而不是换号——换号只会让同一份端点级拒绝在 N 个号上各撞一次。
# 与 INVALID 的区别：INVALID 跳过**整个上游**（换号也回同一条）并以 400 收尾，
# 这些是「等放量」的 503 语义。
NO_PENALTY_KINDS = frozenset({
    ErrKind.REQUEST, ErrKind.CONTEXT, ErrKind.IMAGE_FORMAT,
    ErrKind.NETWORK, ErrKind.UPSTREAM_PROTOCOL, ErrKind.ENDPOINT,
    ErrKind.UPSTREAM_SERVER,
})

# 「这次请求形态上游不接受」→ 换号无用，跳过整个上游。EXECUTOR 对这两类都
# `_skip_provider` + 以 400 收尾；统计口径分开（invalid_request / model_capability）。
REJECT_KINDS = frozenset({ErrKind.INVALID, ErrKind.CAPABILITY})

# 写进上游 HTTP 头的模型名（`X-Model-ID` / `x-model-key`）：非 ASCII 会让 httpx 抛
# UnicodeEncodeError、CRLF 抛 LocalProtocolError，两者都不是 TransportError，会
# 穿透成 500。`@` / `/` 是渠道后缀与厂商命名空间，必须放行。
_HEADER_MODEL_RE = re.compile(r"[A-Za-z0-9._:/@\-]{1,128}")


class InvalidModelName(ValueError):
    """模型名不能写进上游 HTTP 头（非白名单字符 / 超长）。

    归类 INVALID：是请求本身的问题，换号换渠道都没用，也不该冷却凭证。
    """

    def kind(self) -> ErrKind:
        return ErrKind.INVALID


def header_model_name(model: str) -> str:
    """校验要写进 HTTP 头的模型名；非法抛 `InvalidModelName`。

    只校验进头的那个值：模型名本身仍原样透传给上游。
    """
    if not _HEADER_MODEL_RE.fullmatch(model):
        raise InvalidModelName(
            f"model {model!r} contains characters not allowed in upstream headers")
    return model


def normalize_developer_role(messages: Any) -> int:
    """把 `role: "developer"` 归一为 `system`，返回改写条数。

    OpenAI 在 chat 协议里补了 `developer`（PI 一类客户端对 reasoning 模型会把
    system 转成 developer），与 `system` 语义等价（都是开发者指令，优先级高于
    user）。各渠道对它的容忍度却不同，且**都是静默或错位的失败**：

    * qoder：400 `messages[0].role: unknown variant 'developer'`（2026-11-11 实测）
    * codearts：流内 `InferHub.001001044.400 Message role cannot empty`
      （2026-11-17 实测，同一报文在三条凭证上各拒一次）
    * codebuddy：11128 渠道风控；trae：返回空流

    归一无损、幂等，且只作用于**深拷贝后的出站副本**（调用方负责拷贝）。
    非 list（畸形报文）不动：形状交给上游裁决，本层只改已知会被拒的角色变体。
    """
    if not isinstance(messages, list):
        return 0
    rewritten = 0
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "developer":
            message["role"] = "system"
            rewritten += 1
    return rewritten


def body_hint(body: bytes, limit: int = 2048) -> str:
    """上游错误响应体的单行摘要（进日志便于定位拒绝原因）。

    上限默认 2048：错误信封（含嵌套 `data`）可能远超 160，截到 160 会把真正
    的业务码/文案切掉；但也不能无界——`body` 大小本身由 BOUNDED_BODY_LIMIT
    兜底（见 read_body_bounded）。超限时明确标注截断，避免被误读为完整响应。
    """
    if not body:
        return ""
    text = body.decode("utf-8", errors="replace")
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit] + "…[truncated]"


def body_text(body: bytes) -> str:
    """上游响应体 → 小写文本（隔离非法 UTF-8，供不区分大小写的标记匹配）。

    错误正文只用来对照标记串（`_RELOGIN_MARKERS` 等），故解码即统一小写；
    非法字节按 `replace` 换成 U+FFFD 而不是抛错——上游返回半截二进制时宁可
    匹配不到（回落到状态码分类），也不能让错误路径自己炸掉。
    """
    return body.decode("utf-8", errors="replace").lower()


def www_authenticate_param(header: str | None,
                           name: str = "error_description") -> str:
    """从 `WWW-Authenticate` 头值取一个 auth-param（去引号）；取不到返回空串。

    上游（CodeBuddy APISIX 网关）在会话被撤销时返回 **HTML 401**，真正的
    原因只在响应头里：

    ```
    WWW-Authenticate: Bearer realm="copilot", error="invalid_token",
                     error_description="Session has been revoked, please login again"
    ```

    按 RFC 7235 逐字符扫描 auth-param，**不用宽正则**：`error_description`
    的值本身带逗号（上面这句就有），宽正则会把整个头甚至后续参数吞掉。
    属性名大小写不敏感；值可带引号（支持反斜杠转义）也可不带；头缺失 /
    没有该参数 / 值为空 → 空串。
    """
    if not isinstance(header, str) or not header:
        return ""
    target = name.lower()
    index = 0
    length = len(header)
    while index < length:
        # 跳过参数分隔（逗号 / 空白）
        while index < length and (header[index] == "," or header[index].isspace()):
            index += 1
        if index >= length:
            break
        name_start = index
        while (index < length and header[index] not in "=,"
               and not header[index].isspace()):
            index += 1
        key = header[name_start:index]
        if not key:
            index += 1
            continue
        while index < length and header[index].isspace():
            index += 1
        if index >= length or header[index] != "=":
            # `Bearer` 这类 scheme token 没有 '='：跳过继续找下一个参数
            continue
        index += 1
        while index < length and header[index].isspace():
            index += 1
        value: list[str] = []
        if index < length and header[index] == '"':
            index += 1
            while index < length:
                ch = header[index]
                if ch == "\\" and index + 1 < length:
                    value.append(header[index + 1])
                    index += 2
                    continue
                if ch == '"':
                    index += 1
                    break
                value.append(ch)
                index += 1
        else:
            value_start = index
            while index < length and header[index] != ",":
                index += 1
            value.append(header[value_start:index].strip())
        if key.lower() == target:
            result = "".join(value).strip()
            return result
    return ""


def session_revoked(error: Exception | None) -> bool:
    """该上游错误是否为「会话已被吊销」（`WWW-Authenticate` 明确点名 revoked）。

    只有网关 401/403 的响应头带 `error_description=... revoked ...` 才算；
    普通 401（token 过期 / 鉴权失败）没有这个头，仍走原有 `DEAD` 语义。
    """
    header = getattr(error, "www_authenticate", None)
    description = www_authenticate_param(
        header if isinstance(header, str) else None)
    return "revoked" in description.lower()


# 错误响应体的读取上限：只用于生成可读诊断，超出部分丢弃。防止恶意/异常
# 上游返回超大 body 时把代理进程读爆内存（错误路径本不需要完整正文）。
BOUNDED_BODY_LIMIT = 256 * 1024


_RETRY_AFTER_TEXT = re.compile(r"(\d+(?:\.\d+)?)\s*([A-Za-z]+)")
_RETRY_AFTER_PREFIX = re.compile(r"^(?:try\s+again\s+)?(?:in\s+)?", re.IGNORECASE)
# 文本式 `Retry-After` 的单位（`Try again in 17h 59m`）：h/m/s 及其常见长写法
_RETRY_AFTER_UNITS = {
    "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0,
    "m": 60.0, "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
}


def _header_value(headers: Any, name: str) -> str:
    """按名取响应头（大小写不敏感，兼容 httpx.Headers 与普通 dict）。"""
    getter = getattr(headers, "get", None)
    if getter is not None:
        value = getter(name)
        if value is not None:
            return str(value)
    items = getattr(headers, "items", None)
    if items is None:
        return ""
    lowered = name.lower()
    for key, value in items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def _retry_after_delta(raw: str, now: int) -> float | None:
    """`Retry-After` 原始值 → 距现在多少秒；无法识别返回 None。

    支持三种真实形态：整数秒（RFC 9110 标准）、HTTP-date（标准）、以及
    部分上游回的「Try again in 17h 59m」文本（实测 cline-proxy 一类网关）。
    负数 / 过去时刻 / 无法整除的脏值一律 None：宁可回落本地常量，也不
    让一个坏头把所有凭证瞬间打爆（见 scheduler.note_error 的双端钳制）。
    """
    text = raw.strip()
    if not text:
        return None
    if text.isdigit():
        try:
            return float(int(text))
        except (ValueError, OverflowError):
            # 超长数字（>4300 位）int() 抛 ValueError、超大整数 float() 抛
            # OverflowError；坏头不该把构造异常的一方打成 500，回落本地冷却。
            return None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        moment = None
    if moment is not None:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.timestamp() - now
    body = _RETRY_AFTER_PREFIX.sub("", text)
    total = 0.0
    cursor = 0
    matched = False
    for match in _RETRY_AFTER_TEXT.finditer(body):
        # token 之间只允许空白 / 逗号 / and（`17h 59m`、`1 hour, 30 min`）
        if not re.fullmatch(r"[\s,]*(?:and\s+)?", body[cursor:match.start()]):
            return None
        unit = _RETRY_AFTER_UNITS.get(match.group(2).lower())
        if unit is None:
            return None
        total += float(match.group(1)) * unit
        matched = True
        cursor = match.end()
    if not matched or body[cursor:].strip():
        return None
    if not math.isfinite(total):
        return None
    return total


def parse_retry_after(headers: Any, now: int) -> int | None:
    """上游 `Retry-After` → 「何时恢复」的 epoch 秒；缺头/非法返回 None。

    这是唯一解析入口：各渠道在构造 `UpstreamHTTPError` 时统一调用
    `retry_hints`（本函数的薄包装），再交给调度器按错误分类的作用域钳制。
    """
    delta = _retry_after_delta(_header_value(headers, "retry-after"), now)
    if delta is None or delta < 0:
        return None
    return int(now + delta)


def parse_retry_after_seconds(headers: Any, now: int) -> float | None:
    """上游 `Retry-After` → 距现在多少秒（同上，保留小数供诊断）。"""
    delta = _retry_after_delta(_header_value(headers, "retry-after"), now)
    if delta is None or delta < 0:
        return None
    return delta


# 响应体里点名的重置时刻：CodeBuddy 国际站 `429 + 6004` 不回 `Retry-After`
# 头，恢复时刻只写在正文里——`{"code":6004,"msg":"usage exceeds frequency
# limit, but don't worry, your usage will reset at 2026-10-25 22:34:25 UTC+8,
# alternatively, you can switch to the other models..."}`。
# 只解析这一种带显式 UTC 偏移的形态：没有偏移的本地时刻无从判断时区，
# 猜错会把冷却写到过去（立刻解冻）或几天后（长期移出池子），一律放弃。
_RESET_AT_TEXT = re.compile(
    r"reset\s+at\s+(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
    r"\s*UTC\s*([+-])(\d{1,2})(?::?(\d{2}))?",
    re.IGNORECASE)


def parse_reset_at(body: bytes | str, now: int) -> int | None:
    """响应体里的「usage will reset at … UTC+8」→ 恢复时刻 epoch；无则 None。

    与 `parse_retry_after` 同一语义（「何时恢复」的绝对时刻），供
    `retry_hints` 在**没有 `Retry-After` 头**时兜底。过去时刻 / 无法解析
    返回 None：宁可回落本地常量冷却，也不要让一个坏正文把冷却写到过去。
    """
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    if not text or "reset" not in text.lower():
        return None
    match = _RESET_AT_TEXT.search(text)
    if match is None:
        return None
    year, month, day, hour, minute, second, sign, hours, minutes = match.groups()
    try:
        offset = timedelta(hours=int(hours), minutes=int(minutes or 0))
        moment = datetime(int(year), int(month), int(day), int(hour), int(minute),
                          int(second),
                          tzinfo=timezone(-offset if sign == "-" else offset))
    except ValueError:      # 2 月 30 日 / 偏移越界这类脏值
        return None
    return int(moment.timestamp()) if int(moment.timestamp()) > now else None


def retry_hints(headers: Any, now: int | None = None,
                body: bytes | str | None = None) -> dict[str, Any]:
    """`UpstreamHTTPError` 的 retry 关键字参数（无头时两值均为 None）。

    让各渠道的 raise 点保持一行：`**retry_hints(response.headers)`。

    `body` 是**头缺失时的兜底来源**（见 `parse_reset_at`）：部分上游（CodeBuddy
    国际站 429+6004）只把恢复时刻写在正文里，不给 `Retry-After` 头，不解析正文
    就只能回落到固定 600s 基数、到期重试再撞一次 429。头优先于正文——头是协议
    标准位，正文只是文案。
    """
    moment = int(time.time()) if now is None else now
    retry_at = parse_retry_after(headers, moment)
    retry_after_seconds = parse_retry_after_seconds(headers, moment)
    if retry_at is None and body is not None:
        reset_at = parse_reset_at(body, moment)
        if reset_at is not None:
            retry_at = reset_at
            retry_after_seconds = float(reset_at - moment)
    return {"retry_at": retry_at, "retry_after_seconds": retry_after_seconds}


async def read_body_bounded(response: Any, limit: int = BOUNDED_BODY_LIMIT) -> bytes:
    """有界读取响应体：最多读 `limit` 字节即停止。

    非 2xx 时的完整 `aread()` 无大小上限；上游（或中间盒）回一个超大 body
    就会让每个失败请求都撑一次内存。这里只取够诊断的前缀。
    """
    collected = bytearray()
    async for chunk in response.aiter_bytes():
        collected.extend(chunk)
        if len(collected) >= limit:
            break
    return bytes(collected[:limit])


async def read_json_bounded(response: Any, *, what: str,
                            public: str | None = None,
                            limit: int = BOUNDED_BODY_LIMIT) -> Any:
    """有界读取成功响应体并解析 JSON。

    **成功路径**原先直接 `response.json()`（= 无上限 `aread()`）：被控上游或
    中间盒回一个超大 body 就能把进程内存撑爆。这里与错误路径走同一套有界读取，
    超过 `limit` 直接按协议违规处理——被截断的 JSON 本来也解析不出完整语义，
    早失败好过先分配几 GB。

    `what` 只用于日志/诊断（端点路径或 URL）；`public` 是可回显给客户端的
    文案，缺省沿用 `UpstreamProtocolViolation`「等于 message」的口径。
    """
    # 多读 1 字节用于判「是否超限」：刚好等于上限的完整 body 不该被误杀。
    raw = await read_body_bounded(response, limit + 1)
    if len(raw) > limit:
        raise UpstreamProtocolViolation(
            f"response body from {what} exceeds {limit} bytes",
            public="upstream returned an oversized response")
    try:
        return json.loads(raw)
    except ValueError as error:
        raise UpstreamProtocolViolation(
            f"non-JSON response from {what}", public=public) from error


#: 出口 DNS 校验结果的缓存 TTL（秒）。上游网关域名变更频率远低于聊天频率，
#: 60s 足以挡掉「每次聊天都做一次 DNS」的开销，到期重解析也能跟上 DNS 变更。
PUBLIC_HOST_CACHE_TTL = 60.0

#: `host -> 上次校验通过的 monotonic 时刻`。只缓存**通过**的结果：解析失败与
#: 命中黑名单都必须每次都重新判（失败不缓存，否则一次 DNS 抖动会把合法域名
#: 锁死 60s）。
_public_host_checked: dict[str, float] = {}

#: RFC 6598 运营商级 NAT 共享地址段。值与
#: `runtime_settings._CGNAT_SHARED` 相同，理由见 `_is_blocked_host_address`。
_CGNAT_SHARED = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_host_address(text: str) -> bool:
    """单个解析结果是否指向禁止出站的地址（SSRF 黑名单）。

    这里**复制**了一份 `runtime_settings._is_blocked_webhook_host` 的判定而不
    直接 import 它：`provider/base.py` 是中立协议层，被内置渠道与测试替身
    普遍 import；`runtime_settings` 依赖 `config.Settings`（pydantic-settings），
    反向依赖会让协议层拖上配置模块的装载链，也让「provider 不 import config」
    这条分层约定失效。两处口径必须保持一致，改动其一要同步另一处。
    """
    try:
        # IPv6 链路本地地址带 `%en0` 作用域后缀（getaddrinfo 原样返回），
        # 不剥掉 `ip_address` 会直接抛 ValueError——那等于把链路本地当公网放过。
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        # 解析结果不是 IP（畸形 DNS 应答）：宁可阻断也不赌它是公网地址。
        return True
    return (address.is_private or address.is_loopback or address.is_link_local
            or address.is_reserved or address.is_multicast
            or address.is_unspecified
            # `is_private` 不覆盖 CGNAT 共享段 100.64.0.0/10（RFC 6598），
            # 该段在部分云厂商内可达（实测 100.100.100.200 能通）。
            or address in _CGNAT_SHARED
            # 非 global 一律拦：覆盖 198.18.0.0/15 基准测试段等
            # 「保留但 is_private=False」的网段。
            or not address.is_global)


async def _resolve_addresses(host: str) -> list[str]:
    """异步解析主机名 → 地址文本列表（不阻塞事件循环）。

    单列一个函数是为了让 TTL 缓存与测试都能围绕**一个**解析入口：
    生产走 `loop.getaddrinfo`（由线程池执行，不占事件循环），测试替换本函数
    即可模拟私网/混合/解析失败，不必去 patch `asyncio` 的全局状态。
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None)
    return [info[4][0] for info in infos]


async def ensure_public_host(host: str) -> None:
    """出口前校验主机名解析出的**每一个**地址都不指向内网（SSRF 出口校验）。

    导入期只能判字面量 IP：域名要做 DNS，同步函数里解析会阻塞事件循环，也会
    让 `POST /api/credentials` 卡在 DNS 上。可这个地址最终要带**不过期的**
    `Authorization: Basic app_key:app_secret` 发出去，所以真正的出口必须补上
    解析校验——一个解析到 10.x / 169.254.169.254 的域名就是一条 SSRF 跳板，
    顺带把长期密钥递给内网主机。

    口径与告警 webhook 的投递前复核一致：每个结果各自过黑名单，**任一**命中即
    阻断；解析失败同样按阻断处理（宁可这次请求失败，也不把密钥发给一个解析不
    出来的名字）。IPv6 链路本地带 `%en0` 后缀时先剥后缀再判。
    """
    normalized = (host or "").strip().lower()
    if not normalized:
        raise UpstreamProtocolViolation(
            "url has no host", public="上游地址缺少主机名，已拒绝发送凭证")
    now = time.monotonic()
    checked_at = _public_host_checked.get(normalized)
    if checked_at is not None and now - checked_at < PUBLIC_HOST_CACHE_TTL:
        return
    try:
        addresses = await _resolve_addresses(normalized)
    except OSError as error:
        raise UpstreamProtocolViolation(
            f"cannot resolve host {normalized}: {error}",
            public="上游网关地址无法解析，已拒绝发送凭证") from error
    # 空结果当阻断：一次「解析成功但没有任何地址」不该被读成「干净的公网主机」。
    if not addresses or any(_is_blocked_host_address(item) for item in addresses):
        raise UpstreamProtocolViolation(
            f"host {normalized} resolves to a private/loopback/reserved address",
            public="上游网关地址指向内网/回环/保留地址，已拒绝发送凭证")
    _public_host_checked[normalized] = now


# 上游「排队中」信号：`isQueued` 为真，或子码点名 RESOURCE_LIMIT。
# 这是跨渠道的**协议形状**而非某家私有码，故放中立层。
QUEUE_FLAG_KEYS = ("isQueued", "is_queued", "queued")
QUEUE_WAIT_KEYS = ("retryAfterSeconds", "retry_after_seconds", "retryAfter", "retry_after")
# 队列位置：`queueCount: 0` = 已经排到队首，上游仍会给 `retryAfterSeconds`
# 但照等就是白等（2026-10-31 `mmqz/cpa-multi-plugins` 实测，本仓 10-30/11-03
# 日志里 92 次 30s 硬等全是这一类）。`null` 是「未上报」，不能当 0。
QUEUE_COUNT_KEYS = ("queueCount", "queue_count")
QUEUE_SUB_CODES = ("RESOURCE_LIMIT", "RESOURCE_LIMIT_EXCEEDED")
# 上游只说「排队」不给秒数时的兜底等待（秒）。取 5s：比 SOFT 的 60s 短得多，
# 又足以让排队轮次真正错开，不至于变成忙等。
QUEUE_DEFAULT_WAIT_SECONDS = 5.0
# 单轮最长等待（秒）：上游可能点名「2 小时后再来」，照等会把客户端连接吊死。
# 超过上限就按上限等一轮，下一轮仍排队则轮次用尽、退回普通错误处理。
QUEUE_MAX_WAIT_SECONDS = 60.0
# 单次请求最多在原号上重开几轮。上限存在的意义：上游若持续排队，无限重开
# 会把客户端连接吊死；3 轮 + 兜底 5s 最坏多等 ~15s，比直接 503 更友好。
QUEUE_MAX_ROUNDS = 3


def parse_queue_hint(body: bytes | str) -> float | None:
    """上游 body 是否表示「排队中」→ 建议等待秒数；非排队返回 None。

    形状来自上游信封：`{"isQueued": true, "retryAfterSeconds": 30,
    "subCode": "RESOURCE_LIMIT"}`。三者**任一**成立即认定排队——只认
    `isQueued` 会漏掉只给子码的上游，只认子码又会把「配额真的耗尽」误判成
    排队（故子码只认 `RESOURCE_LIMIT` 这一族，不含 `QUOTA_EXCEEDED`）。

    宁可漏判不可误判：识别不出就返回 None，走原有的错误分类路径（最坏是
    一次 SOFT 冷却换号），绝不能把普通失败当成排队而无限等下去。
    """
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    if not text.strip():
        return None
    try:
        payload = json.loads(text)
    except ValueError:  # 含 JSONDecodeError；超 4300 位整数时 json 抛 ValueError
        return None
    return _queue_wait_in(payload, depth=0)


def _queue_wait_in(node: Any, depth: int) -> float | None:
    """在（可能嵌套的）信封里找排队标记；命中返回等待秒数。

    只下钻 3 层：上游信封常见 `{"data": {"error": {...}}}`，再深就不是
    协议结构而是业务正文了，继续递归只会在长正文上白烧 CPU。

    **字符串也要下钻**：上游常把内层报文**再序列化成字符串**（Qoder 的
    排队报文就是 `{"code":"403","message":"{\\"code\\":\\"10605\\",…}"}`，
    排队标记在第二层字符串里）。只认 dict/list 会漏判排队 → 403 被当成
    硬失败 → **好凭证被硬禁用**（实测 2026-10-26：kmodel_latest 排队时
    回 403 + `isQueued`，凭证被误判死）。

    标记节点**没有**秒数时不立即回落兜底值，而是继续往深处找带秒数的
    那一层（Qoder 的 `retryAfterSeconds:30` 在最内层），实在没有才用兜底。
    """
    if depth > 3:
        return None
    if isinstance(node, dict):
        if _is_queue_flag(node):
            wait = _queue_wait_seconds(node)
            if wait is not None:
                return wait
            for value in node.values():
                found = _queue_wait_in(value, depth + 1)
                if found is not None:
                    return found
            return QUEUE_DEFAULT_WAIT_SECONDS
        for value in node.values():
            found = _queue_wait_in(value, depth + 1)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _queue_wait_in(item, depth + 1)
            if found is not None:
                return found
    elif isinstance(node, str):
        found = _queue_wait_in_text(node, depth)
        if found is not None:
            return found
    return None


def _queue_wait_in_text(text: str, depth: int) -> float | None:
    """字符串里的 JSON 载荷 → 继续找排队标记（上游把内层报文再序列化）。

    **不额外消耗深度**：串里套串（上游把排队报文序列化两次）是同一个协议
    层级，计深度会让最内层的 `retryAfterSeconds` 落在预算外（实测 Qoder
    排队报文串了两层，秒数在最内层）。真正的层级由 dict/list 分支计。
    """
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:  # 同上：超长整数抛 ValueError 而非 JSONDecodeError
        return None
    return _queue_wait_in(parsed, depth)


def _is_queue_flag(node: dict[str, Any]) -> bool:
    for key in QUEUE_FLAG_KEYS:
        if node.get(key) is True:
            return True
    for key in ("subCode", "sub_code", "errorCode", "code"):
        value = node.get(key)
        if isinstance(value, str) and value.upper() in QUEUE_SUB_CODES:
            return True
    return False


def _queue_wait_seconds(node: dict[str, Any]) -> float | None:
    """节点自带的等待秒数；没有则 None（由调用方决定回落策略）。

    `queueCount == 0` 优先：已经排到队首时上游仍可能给 `retryAfterSeconds`，
    照等就是白等（本仓实测 92 次 30s 空等）。`queueCount: null` 是「未上报」，
    不能当 0，继续看秒数。
    """
    for key in QUEUE_COUNT_KEYS:
        value = node.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value == 0:
            return 0.0
    for key in QUEUE_WAIT_KEYS:
        value = node.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            return float(value)
    return None


_BUSINESS_CODE_RE = re.compile(r'"code"\s*:\s*"?(-?\d+(?:-\d+)*)"?')


def _code_value(token: str) -> int:
    """业务码文本 → 整数。

    上游会用连字符分组写同一族码（`11-128` 即 `11128`，2026-11-02 实测
    出现在 403 的 body 里）。带连字符时按「去掉分隔符」还原；纯负数
    （`-3`）保持原义。
    """
    if "-" in token[1:]:
        return int(token.replace("-", ""))
    return int(token)


def business_codes(text: str) -> frozenset[int]:
    """提取 body 里的全部 `"code": N` 业务码（两个上游共用这个信封形状）。

    返回集合而非「第一个」：响应可能嵌套多层 envelope（`{"code":0,"data":
    {"code":11102}}`），按出现顺序取首个会漏掉真正的业务码，按集合成员判断
    才与状态码分支的优先级组合出确定结果。

    不搜裸数字：时间戳、流水号里也会出现 11102 这类片段，直接 substring
    匹配会把无关响应判成模型错误（例如 `"code":111020` 含有 `11102`）。
    只认 `"code":` 键值形态，且要求整个数字 token 相等。

    **字符串码与连字符码同样认**（2026-11-02 上游已在 wire 上发
    `{"code":"11-128"}`）：漏认的后果不对称——403/401 分支会把「请求级
    风控」误判成 `ErrKind.DEAD` 并**硬禁用整池好号**，而多认一个码最多是
    多一次冷却。故数字前后的引号视为可选，连字符按分组符还原。
    """
    return frozenset(_code_value(match) for match in _BUSINESS_CODE_RE.findall(text))


# 这些容器下的键是**用户数据**（属性名/定义名），不是 schema 关键字：
# `properties: {"pattern": {...}}` 是名为 pattern 的属性，grep 类工具的
# `properties.pattern` 就是它。往数据里递归会把用户的属性整个洗掉。
_PATTERN_DATA_KEYS = frozenset({"properties", "$defs", "definitions",
                                "dependentSchemas", "patternProperties"})

# 这些键下是**字面数据值**（不是子 schema）：`enum`/`const`/`default`/`examples`
# 的内容是用户给的常量，里面的 `pattern` 键是数据而非 schema 关键字。往值里
# 递归会把用户默认值/枚举项洗掉，违反「其余字段不变」，故整块原样保留。
_PATTERN_VALUE_KEYS = frozenset({"enum", "const", "default",
                                 "examples", "example"})


_PATTERN_DROP_NUL = "nul"
_PATTERN_DROP_COMPILE = "compile_error"
_PATTERN_DROP_TYPE = "type"


def _bad_pattern_reason(value: Any) -> str | None:
    """非法 `pattern` 的原因枚举；合法返回 None。

    NUL 码位先判：`re.compile("\x00")` 在 CPython 里能编过，但上游按 C 字符串
    解析，含 NUL 的 pattern 编译失败会把**整个 tools 数组**判成 11133，
    表现为该请求全渠道失败（`misakano7545/workbuddy2api-panel` 12-05）。
    """
    if not isinstance(value, str):
        return _PATTERN_DROP_TYPE
    if "\u0000" in value:
        return _PATTERN_DROP_NUL
    try:
        re.compile(value)
    # `re.compile` 除 `re.error` 外还会抛 `OverflowError`（`a{99999999999999999999}`
    # 这类超大重复次数）与 `RecursionError`（超深嵌套分组）。它们若逃出，出站
    # 构造处无 try 兜底会变成 500；这里一并按「编译失败」丢弃该字段即可。
    except (re.error, OverflowError, RecursionError):
        return _PATTERN_DROP_COMPILE
    return None


def _clean_schema_patterns(node: Any, *, tool: str, channel: str) -> Any:
    """递归清洗 JSON Schema 里的 `pattern`；无改动时原样返回入参（零拷贝）。"""
    if isinstance(node, list):
        cleaned = [_clean_schema_patterns(item, tool=tool, channel=channel)
                   for item in node]
        if all(new is old for new, old in zip(cleaned, node, strict=True)):
            return node
        return cleaned
    if not isinstance(node, dict):
        return node
    changed = False
    out = dict(node)
    if "pattern" in out:
        reason = _bad_pattern_reason(out["pattern"])
        if reason is not None:
            del out["pattern"]
            changed = True
            # 只记枚举与工具名：正则原文可能带用户数据，绝不写进日志
            logging.getLogger(__name__).debug(
                "出站 tools 丢弃非法 pattern：渠道=%s 工具=%s 原因=%s",
                channel, tool, reason)
    for key, value in node.items():
        if key == "pattern":
            continue
        # enum/const/default 等键下是字面数据值，不递归、原样保留
        if key in _PATTERN_VALUE_KEYS:
            continue
        # properties/$defs 里的**键**是属性名/定义名，不能当关键字看；值仍是 schema
        clean_child = (_clean_data_map if key in _PATTERN_DATA_KEYS
                       else _clean_schema_patterns)
        cleaned = clean_child(value, tool=tool, channel=channel)
        if cleaned is not value:
            out[key] = cleaned
            changed = True
    return out if changed else node


def _clean_data_map(node: Any, *, tool: str, channel: str) -> Any:
    """数据容器的值表（属性名 → schema）：键当数据、值继续当 schema 洗。"""
    if isinstance(node, list):
        cleaned = [_clean_data_map(item, tool=tool, channel=channel)
                   for item in node]
        if all(new is old for new, old in zip(cleaned, node, strict=True)):
            return node
        return cleaned
    if not isinstance(node, dict):
        return node
    changed = False
    out = dict(node)
    for key, value in node.items():
        cleaned = _clean_schema_patterns(value, tool=tool, channel=channel)
        if cleaned is not value:
            out[key] = cleaned
            changed = True
    return out if changed else node


def _clean_tool_patterns(tool: Any, *, channel: str) -> Any:
    """单个工具：只洗 `function.parameters`，其余字段原样保留。"""
    if not isinstance(tool, dict):
        return tool
    function = tool.get("function")
    if not isinstance(function, dict):
        return tool
    parameters = function.get("parameters")
    if not isinstance(parameters, (dict, list)):
        return tool
    cleaned = _clean_schema_patterns(
        parameters, tool=str(function.get("name") or "-"), channel=channel)
    if cleaned is parameters:
        return tool
    return {**tool, "function": {**function, "parameters": cleaned}}


def sanitize_tool_patterns(payload: dict[str, Any], *,
                           channel: str = "-") -> dict[str, Any]:
    """出站前丢弃 tools 里编不过的 `pattern`。

    一个坏 pattern 会让上游把**整个 tools 数组**否掉（11133/11129 同族），
    表现为该请求全渠道失败；只删 `pattern` 字段，工具与其余 schema 原样
    保留，也不罚号（请求级问题，见 `_TOOL_SCHEMA_CODES`）。

    未命中时返回**原对象**（出站体与改动前逐字段一致，零拷贝）；命中时逐层
    结构共享地返回副本——`payload` 可能正是 `request.raw`，会话粘性指纹读它，
    改写不能穿透回去。
    """
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return payload
    cleaned_tools = [_clean_tool_patterns(tool, channel=channel) for tool in tools]
    if all(new is old for new, old in zip(cleaned_tools, tools, strict=True)):
        return payload
    return {**payload, "tools": cleaned_tools}


# 客户端侧提示字段：上游不认（workbuddy2api-panel 2026-12-16 明确出站剔除），
# 留着会被部分上游当未知参数拒收。只剥顶层，嵌套对象内同名字段不动。
CLIENT_HINT_FIELDS = ("store", "prompt_cache_retention")


def strip_client_hint_fields(payload: dict[str, Any], *,
                             channel: str = "-") -> dict[str, Any]:
    """出站前剥掉 chat 体顶层的客户端侧提示字段（`store` / `prompt_cache_retention`）。

    未命中时返回**原对象**（出站体与改动前逐字段一致，零拷贝）；命中时返回
    副本，不改 `request.raw`（会话粘性指纹与续写读它）。日志只记被剥的键名，
    不记值。
    """
    removed = [key for key in CLIENT_HINT_FIELDS if key in payload]
    if not removed:
        return payload
    updated = dict(payload)
    for key in removed:
        updated.pop(key, None)
    logging.getLogger(__name__).debug(
        "出站剥离客户端侧提示字段 %s（上游 %s）", ",".join(removed), channel)
    return updated


async def aclose_stream(stream: Any) -> None:
    """关闭上游事件流，让 provider 的 `finally`（节流名额归还）**同步**执行。

    `async for ... break` 不会关闭 async generator：CPython 只在生成器耗尽、
    显式 `aclose()`、或被 GC 的 asyncgen finalizer 回收时才跑它的 `finally`。
    依赖 GC 意味着名额归还时机不确定——这在 `max_concurrency > 0` 时不是
    「节流变松」，而是**永久丢失许可**：桶停在满载，新请求在 `wait_turn`
    无限阻塞，表现为「用了三次就限制」。

    所以所有提前结束消费的地方（流内错误 break、换号重试、续写中途关闭、
    客户端断开）都必须显式关闭。对没有 `aclose` 的流（纯 AsyncIterator
    实现的测试替身）直接跳过。
    """
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        await aclose()


class UpstreamHTTPError(Exception):
    """上游非 2xx；两个 provider 共用同一形状（status + 原始 body）。

    `kind()` 由子类绑定各自的 classify_status，因为 1005 等业务码的
    判定规则是上游协议私有的。

    `retry_at` / `retry_after_seconds` 来自上游 `Retry-After` 头（见
    `parse_retry_after`）：调度器在**该错误分类的作用域**内据此拉长冷却，
    实现「上游说什么时候恢复就什么时候恢复」。缺头时为 None，行为与
    历史版本逐字节一致。
    """

    classify_status: ClassVar[Callable[[int, bytes], ErrKind]]

    def __init__(self, status: int, body: bytes, *,
                 retry_at: int | None = None,
                 retry_after_seconds: float | None = None,
                 www_authenticate: str | None = None) -> None:
        self.status = status
        self.body = body
        self.retry_at = retry_at
        self.retry_after_seconds = retry_after_seconds
        # 网关级 401 的 `WWW-Authenticate` 头：会话被上游吊销的真实原因只在这里
        #（响应体是 openresty/APISIX 的 HTML 错误页）。各 provider 在 raise 时
        # 传入；不传时为 None，行为与历史版本逐字节一致。
        self.www_authenticate = www_authenticate
        # 异常文本里的 body 摘要只进服务端日志（executor 对这些异常打 warning）；
        # 对外响应经 `_error_summary` 只取 status/受控标识，绝不回显上游正文。
        super().__init__(f"upstream http {status}: {body_hint(body)}")

    def kind(self) -> ErrKind:
        return self.classify_status(self.status, self.body)


class UpstreamReloginRequired(RuntimeError):
    """凭证的续期凭据已被上游作废，**程序侧无法自愈**，只能重新登录。

    一次性 refresh_token 被消费（CodeArts `STS5.1806 the refresh token has been
    used`）、绑定项不符（client_id / DPoP 私钥）、以及「刷新成功但响应里没有
    轮转后的 refresh_token」都属于此类：refresh_token 与 client_id / DPoP 私钥
    三者绑定，程序换不出新票，重试每次用的都是同一张废票。

    与「可重试失败」的区别只在处置方式上：RefreshTask 捕获它之后把凭证标成需
    重新登录并停止重试（`tasks/refresh.py`），否则表现是每轮任务刷一条同样的
    警告，而凭证其实早就死了。
    """


class UpstreamProtocolViolation(ValueError):
    """上游响应违反可映射的结构约束（非 JSON / 字段缺失 / 形状不符）。

    响应结构解析失败**不静默吞掉**。各渠道 `events.py` 现统一 `from
    provider.base import UpstreamProtocolViolation` 复用本类——此前每家有
    一份同名类，导致「按类型翻译探测失败原因」只能逐个渠道硬编码。

    `public` 是**可安全回显给客户端**的文案：异常文本会带上游原文或
    内部端点 URL，只能进日志；HTTP 处理器改用 `public_message`，缺省等于
    `str(self)`（多数文案本就不含上游数据），仅少数内嵌 URL/body 的调用点
    显式传 `public=` 收紧。
    """

    def __init__(self, message: str, *, public: str | None = None) -> None:
        super().__init__(message)
        self.public_message = message if public is None else public


class UpstreamTransportError(ConnectionError):
    """上游请求在传输层失败（连接超时 / DNS / 连接被拒 / 读超时）。

    只承载**原始传输异常**（`httpx.TransportError` 等），由各渠道客户端在
    请求处捕获后 `raise ... from error` 抛出，好让上层按类型翻译成可操作
    的原因（network_unreachable），而不是让 `httpx` 私有异常泄漏到翻译层。

    分类固定为 SOFT：传输层失败（连不上 / 写请求体超时 / 读超时）是**链路
    瞬态**，与具体账号无关，按 SOFT 短冷却、可换号重试，且不累计错误数——
    累计到阈值会把健康凭证踢出池子，反而放大了网络抖动的影响。
    """

    def kind(self) -> ErrKind:
        return ErrKind.SOFT


@dataclass(slots=True)
class Usage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None   # 输入中命中缓存的 token（上游可选，缺省 None）
    # 输入中**写入**缓存的 token（Anthropic 口径 `cache_creation_input_tokens`）。
    # 上游按更高单价（通常 1.25x input）计费，缺省 None = 未上报，**不推算**。
    cache_creation_tokens: int | None = None
    # 供**积分/成本估算**使用的有效命中数：上游不报缓存时由 provider 按假定
    # 比例推算（如 TRAE）。只影响定价，不落 `usage_events.cached_tokens`
    # ——报表仍显示上游真值/未上报。None = 用 cached_tokens。
    cached_tokens_effective: int | None = None
    credit: float | None = None   # 上游可选字段，两边都经常为 None
    # credit 是否为本服务推算（TRAE 按官方单价折算）。
    # True 时展示层标 ≈；上游真给 credit 的渠道恒为 False。
    credit_estimated: bool = False
    # 上游已上报的 web search 计数（OpenAI Responses tool_usage.web_search.num_requests）
    web_search_requests: int | None = None


@dataclass(slots=True)
class Event:
    kind: EventKind
    content: str | None = None
    tool_calls: list[dict] | None = None
    usage: Usage | None = None
    finish_reason: str | None = None
    error_code: int | None = None
    error_message: str | None = None
    # 流内 error 事件的业务分类：provider 解析时按自己的错误码语义定好，
    # executor 不再维护第二份 code→kind 映射（两份必然漂移）
    error_kind: ErrKind | None = None
    # 上游点名「过多久再来」（秒）：目前只有排队信号带它。executor 据此决定
    # 在原号上等多久再重开；None 表示上游没给，按 `QUEUE_DEFAULT_WAIT_SECONDS`。
    retry_after_seconds: float | None = None
    # 上游点名的恢复时刻（epoch 秒）：provider 用自己的可注入时钟换算后填，
    # `UpstreamStreamError.retry_at` 优先取它，避免全局 time.time() 漂移。
    retry_at: int | None = None
    # 上游响应的模型名（协议里有就填，缺省 None）：executor 只用来做
    # 「静默替换模型」观测，不一致时只告警、不改响应、不冷却凭证。
    model: str | None = None


def event_error_kind(event: Event) -> ErrKind:
    """中立 error 事件的业务分类，未标时按 OTHER。

    provider 解析时已按自己的错误码语义写好 `error_kind`；合成事件 / 测试桩
    未标时才落到 OTHER（「其它上游失败」），绝不猜成更重的死禁。executor 的
    流内错误处理与 `UpstreamStreamError.kind()` 共用此口径，避免两处各写一份
    兜底而漂移。
    """
    return event.error_kind if event.error_kind is not None else ErrKind.OTHER


@dataclass(slots=True)
class Quota:
    """额度探测结果。probe_failed 与「探测到 0」必须区分（三态）。"""

    remaining: float | None = None
    total: float | None = None
    cycle_end: int | None = None      # 最早到期（epoch）；无到期信息的渠道为 None
    # 到期阶梯 [(到期 epoch, 该套餐剩余积分)]：选号按"窗口内即将到期积分"排序。
    # 按包独立到期的渠道（CodeBuddy、TRAE 的权益包）有值；上游只给窗口量的渠道
    # （CodeArts 的「7 天内到期量」）把合计挂在该窗口右端；无到期信息为 None。
    expiry_ladder: list[tuple[int, float]] | None = None
    # 额度明细包：[{"name", "total", "used", "end"}]，仅用于展示。
    # 与 expiry_ladder 分开存：后者的结构装不下名称，且两者口径不同
    # （明细额外含「已过期但仍有余额」与「已用完但仍有效」的包）。
    packages: list[dict[str, Any]] | None = None
    # 网页明细源状态：None = 未配置网页 Cookie 或失败原因未知；"ok" = 网页明细
    # 正常；"expired" = 网页会话失效（凭证行提示重贴，额度仍以汇总口径为准）。
    web_cookie_state: str | None = None
    probed_at: int | None = None
    probe_failed: bool = False


UNKNOWN: int | None = None
EXHAUSTED = -1
"""HealthScore：0-100 已知；None 未知；-1 已耗尽。"""


def _ratio_health(remaining: float | None, total: float | None) -> int:
    """剩余/总量 → 0-100 百分比（夹紧）；总量缺失或 ≤0 判为「已耗尽」。"""
    if total is None or total <= 0:
        return EXHAUSTED
    return max(0, min(100, round((remaining or 0.0) / total * 100)))


def health_score(quota: Quota | None) -> int | None:
    """三态健康度：known(0-100) / unknown(None) / exhausted(-1)。"""
    if quota is None or quota.probe_failed:
        return UNKNOWN
    return _ratio_health(quota.remaining, quota.total)


@dataclass(slots=True)
class CheckinResult:
    """签到结果。already_checked_in 表示当日已签（不算错误）。"""

    ok: bool
    credit: float | None = None
    code: int | None = None
    message: str = ""
    already_checked_in: bool = False
    # 渠道可选回填的活动状态（CB 有；TRAE 为 None 或仅回填部分字段）。
    # 用 dict 而非具体类型：这是 provider 私有形状，中立层不该认识它。
    status: Any | None = None
    # 封账截止时刻（epoch 秒），None = 封到本地当日结束（`CheckinTask` 默认）。
    # 只有**渠道的签到周期不等于本地自然日**时才需要回填：Qoder 每日 10:00
    # （UTC+8）才换 campaign，凌晨 00:00 那轮看到的仍是上一轮窗口且已 CLAIMED，
    # 按自然日封账会把整天封掉 → 新窗口 10:00 出现后再也不签（只能人工点）。
    # 回填成「当前窗口 endAt」（= 下一轮开放的时刻）后，任务在新窗口出现时
    # 会自动再跑一轮，签到窗口每天只打一次上游。
    seal_until: int | None = None
    # 失败后的最早重试时刻（epoch 秒）；None = 由任务按指数退避决定。
    # 用于「上游每日积分尚未发放」这类**已知要等到某个时点**的失败，避免
    # 凌晨 00:00 刚过就每 10 分钟空锤（上游发放/账单同步有延迟）。成功时
    # 无意义；任务会把该时刻与自身退避取较晚者。
    retry_at: int | None = None
    # 按设计无法自动签到、需在网页端手动领取（如小浣熊未配侧车 / 凭证未存
    # 手机号密码）：**不是上游故障**。ok 仍为 False（不伪造成功），但记账
    # 口径按「非失败」处理——不计入 checkin_failing 连续失败、不触发失败
    # 退避，审计日志标 manual_required，管理台显示「需手动领取」而非失败。
    manual_required: bool = False


@dataclass(slots=True)
class ActivityResult:
    """活跃上报一条的结果。ok=False 时 message 必为一句人话。

    放中立层（而不是某个渠道模块）是因为两个渠道都要用：CodeBuddy 补发
    对话事件、小浣熊发设备心跳——语义相同（「让上游看到这个账号今天活跃过」），
    形状也相同，各写一份只会漂移。
    """

    ok: bool
    message: str = ""
    user_id: str = ""


@dataclass(slots=True)
class CheckinStatus:
    """签到活动状态。全字段可缺失：上游改版时不该因此报错。"""

    active: bool = False
    today_checked_in: bool = False
    streak_days: int | None = None
    today_credit: float | None = None
    total_credits: float | None = None
    activity_name: str = ""
    is_streak_day: bool = False


class StepStatus(StrEnum):
    """成长中心单步结果。区分 skipped（无事可做）与 failed（需要人看）。"""

    DONE = "done"
    IDLE = "idle"        # 无事可做（Buddy 还在路上 / 名额用完）——不是错误
    SKIPPED = "skipped"  # 渠道不支持 / 配置关闭
    FAILED = "failed"


@dataclass(slots=True)
class GrowthStep:
    """成长中心一个子步骤的结果；detail 是给人看的一句中文。

    reportable 控制该步是否进「一行汇报」：汇报是用户看的摘要，必须只含
    用户**能据此行动**的信息（领到什么、哪里出错了、需要他去做什么）。
    默认只收 DONE 与 FAILED；IDLE 里若有需要用户动手的事项（如「N 个任务
    需先在客户端完成前置任务」），显式置 reportable=True 带进汇报——
    否则用户只会看到「接单完成 共 1 个」，看不到还有 17 个被门住。
    """

    name: str
    status: StepStatus
    detail: str = ""
    credit: float | None = None
    reportable: bool | None = None      # None=按 status 判定（DONE/FAILED 进）


@dataclass(slots=True)
class GrowthResult:
    """成长中心一轮的结果。

    session_dead 必须与 failed 区分：前者要重新登录（调度器硬禁用），
    后者只是这一轮没领到。二者混同会让接口坏了却当成登录过期。
    """

    ok: bool = True
    steps: list[GrowthStep] = field(default_factory=list)
    credit: float | None = None        # 本轮累计获得积分
    energy: int | None = None
    streak_days: int | None = None
    report: str = ""                   # 一行中文汇报（存 events 表 / 直接展示）
    session_dead: bool = False

    @property
    def gained(self) -> bool:
        """本轮是否有实质收获（决定要不要落库）。"""
        return any(step.status == StepStatus.DONE for step in self.steps)

    @property
    def failed(self) -> list[GrowthStep]:
        return [step for step in self.steps if step.status == StepStatus.FAILED]


@dataclass(slots=True)
class Model:
    """模型条目：id/name 之外的可选元数据来自模型列表接口（有则透传）。"""

    id: str
    name: str = ""
    # 消耗倍数：CB 为 "x0.29 credits" 解析出的数值；TRAE 为 consumption_rate.rate
    credit_rate: float | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_images: bool | None = None
    supports_tool_call: bool | None = None
    # 推理元数据：两边上游的模型配置接口都直接给出，有则透传
    supports_reasoning: bool | None = None
    # 条目能力类型：缺省 `chat`；`embedding` 让 `/v1/models` 把它与对话模型
    # 区分开（RAG 客户端按 `type` 挑模型，chat 客户端也不会误选）。
    model_type: str = "chat"
    # 上游为该模型配置的默认档位（CB: reasoning.effort ∈ {high, medium}；
    # TRAE 的 reasoning_effort_config 只有 support_thinking 布尔，无档位，为 None）
    default_effort: str | None = None


class AuthFlow(StrEnum):
    """登录轨道类型。

    - `poll`：前端轮询 `poll_auth`，服务端监听本机回环端口
    - `callback`：浏览器 302 回本服务 `/authorize`（TRAE）
    - `paste`：用户把回调链接粘回（服务端无法监听本机回环端口，如 CodeArts）

    用枚举而非裸字符串：`"paste"` 曾被文档漏写，裸串让这类第三值悄悄漂移。
    """

    POLL = "poll"
    CALLBACK = "callback"
    PASTE = "paste"


@dataclass(slots=True)
class AuthSession:
    """登录轨道：poll 出 auth_url/interval；callback 出 callback_url；
    paste 出 auth_url 但需用户把回调链接粘回（服务端无法监听本机回环端口）。"""

    flow: AuthFlow
    state: str
    auth_url: str | None = None
    interval: int | None = None
    callback_url: str | None = None
    #: 设备码轨道的用户码（GitHub / Qwen）：上游授权页不一定会从 URL 预填，
    #: 前端必须把码显式展示给用户，否则只能对着空白输入框猜。
    user_code: str | None = None


@dataclass(slots=True)
class AuthResult:
    credential_data: dict
    nickname: str = ""


@runtime_checkable
class Provider(Protocol):
    """全部 provider 共同实现的核心接口（TECHNICAL §4）。

    `id` 是渠道标识；其余方法分三类：凭证生命周期、额度探测、执行与分类。
    签名与 `TECHNICAL.md §4` 严格一致——两处定义漂移过一次（`start_auth`
    参数、`complete_callback` 参数、缺失 `stream_chat`/`aclose`），此注释是
    防止再次漂移的锚点：改这里必须同步改 §4。
    """

    id: str

    # 凭证生命周期（上游协议私有，必然在 provider 内）
    def start_auth(self, callback_url: str) -> AuthSession: ...
    def poll_auth(self, state: str) -> AuthResult | None: ...
    async def complete_callback(self, raw_url: str, state: str) -> dict: ...
    def import_credential(self, raw: dict) -> dict: ...
    def refresh(self, credential_data: dict) -> dict: ...

    # 额度探测（调度器依赖：健康度 + 到期阶梯）
    async def probe_quota(self, credential_data: dict) -> Quota: ...

    # 执行与分类
    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]: ...
    def classify(self, status: int, body: bytes) -> ErrKind: ...
    def list_models(self, credential_data: dict) -> list[Model]: ...
    async def aclose(self) -> None: ...

    # 可选能力标记：`POST /v1/embeddings` 的转发（**不是**协议要求）。
    # 声明 `True` 的渠道才参与 embedding 路由——`/v1/embeddings` 只看这个
    # 标记，**不看**有没有 `create_embeddings` 方法，与 `list_models` 的
    # `model_type` 一起构成出口白名单。故意用显式布尔标记而非 `getattr`
    # 探测方法：否则给任意渠道补个桩方法就会静默变成可路由，而「有桩但一调
    # 就 400」比「没有这个能力」更难排查（见 `supports_embeddings()`）。
    # 声明为 `True` 的渠道必须真的实现
    # `async create_embeddings(credential_data, payload, model) -> dict`：
    # 入参 `payload` 已由兼容层归一（`input` 恒为字符串数组），返回上游
    # OpenAI 形状的响应体，由出口原样透传。
    supports_embeddings: ClassVar[bool]

    # 可选：`list_models` 的表来源申报（**不是**协议要求，缺省按上游真值处理）。
    # 有静态兜底表的渠道（TRAE / CodeBuddy）实现它，返回
    # `(是否降级, 一行原因)`；服务层据此把「这次拉到的其实是静态表」记成失败并
    # 打 `model_list_degraded` 指标——否则 provider 在内部吞掉异常后，服务层以为
    # 拉取成功，管理台完全看不出「这个渠道一直没拿到动态模型」（issue #56）。
    # def model_list_source(self) -> tuple[bool, str]: ...
