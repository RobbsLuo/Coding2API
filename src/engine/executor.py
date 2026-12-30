"""执行引擎：选号 → 上游流 → 轮换重试 → 统计（轮换 ≤3 次）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import socket
import ssl
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

import httpx
from starlette.requests import ClientDisconnect

from ..compat.openai.errors import UpstreamStreamError, stream_error_frame
from ..compat.openai.request import ChatRequest, InvalidRequest, ModelNotFound
from ..compat.openai.response import (
    StreamTranslator,
    aggregate,
)
from ..config import live
from ..db.crypto import CredentialDecryptError
from ..db.repo import CredentialRepository
from ..provider.base import (
    EXHAUSTED,
    NO_PENALTY_KINDS,
    QUEUE_DEFAULT_WAIT_SECONDS,
    QUEUE_MAX_ROUNDS,
    QUEUE_MAX_WAIT_SECONDS,
    REJECT_KINDS,
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
    UpstreamTransportError,
    Usage,
    aclose_stream,
    business_codes,
    carries_openai_stream_options,
    event_error_kind,
    sanitize_tool_patterns,
    session_revoked,
    strip_client_hint_fields,
    supports_embeddings,
)
from ..provider.naming import normalize_model_key
from ..request_context import (
    credential_scope,
    get_api_key_id,
    set_credential_id,
    set_provider,
)
from ..stats.query import CONTENT_REJECTED_ERROR_TYPE
from . import privacy
from .compress import estimate_messages
from .continuation import ContinuationStream
from .model_resolver import (
    ModelTarget,
    ProviderCatalog,
    UnknownModelError,
    ordered_fallback_chain,
    resolve,
)
from .model_tier import TierRule, match_tier
from .reasoning import (
    downgrade_effort,
    is_effort_rejection,
    map_effort,
    parse_effort_map,
)
from .response_cache import ResponseCache, cache_key
from .scheduler import Candidate, ErrorOutcome, Scheduler
from .sse import SSEFrameTooLarge

logger = logging.getLogger(__name__)

# 用量对账：正文少于该字符数不判定（短回复的 token/字符比噪声极大）
USAGE_MIN_CHARS = 200
# 正常中英文混合约 1–4 字符/token；超过该比值视为 usage 低估或静默替换
USAGE_UNDERREPORT_RATIO = 12.0

# 同一渠道两次「账号被上游风控限制」的间隔窗口：窗口内再次命中说明不是单号
# 偶发，而是整批同源账号（同出口 IP / 同设备）被上游拉黑，此时继续放剩余号
# 去撞只会扩大标记面。实测一次请求连打 3 个号全 403，新号加入 3 分钟即封。
RESTRICTED_BURST_WINDOW_SECONDS = 10 * 60
# 窗口内**不同凭证**命中受限的最少个数：同一个号连撞两次不算「整批同源账号」
# （单号 2h 冷却已经挡住重复撞），必须是第二个号也中，才说明是整批被拉黑。
# 用「不同凭证数」而不是「命中次数」，是为了不让单一凭证/单一租户的连续两个
# 请求直接升级成整渠道 24h 暂停。
#
# 但「第二个号」本身不等于整批：只有渠道**只剩这两个号**时，2 个就是全部，
# 才够格说「整批同源」。3 个号里中 2 个只是「可能有号还好」——2026-12-01
# 20:30/20:36 实测正是这种形态（3 个号中 2 个先后 200108，第三个号 3 秒后
# 照常 200），规则却把整渠道停了 24h，把两个健康号一起闲置。
# 故升级条件是「窗口内中招的不同凭证数 == 该渠道当前可用凭证总数」。
RESTRICTED_BURST_CREDENTIALS = 2
# 渠道级暂停时长：只冷却、不禁用，到期自动恢复。给运维留出换出口 / 申诉的时间。
#
# 24h 只对「上游按整批定性」的渠道（CodeBuddy 11140，实测新号 3 分钟即封）成立。
# 小浣熊的 200108/200109 是**账号级**风控，实测同一出口下第三个号照常 200，
# 整批暂停 24h 会让健康号一起闲置一整天（2026-11-30 12:25、2026-12-01 20:36
# 各误停一次）。它的整批退避取 1h：够让窗口内剩余的号冷一冷，又不至于把
# 一个误判放大成一天不可用。
RESTRICTED_PROVIDER_PAUSE_SECONDS = 24 * 3600
#: 按渠道分档的整批暂停时长；未列出的渠道用上面的默认值。
RESTRICTED_PROVIDER_PAUSE_BY_PROVIDER: dict[str, int] = {
    "raccoon": 3600,
}
# 端点级限流（TRAE `llm_utils_chat` 的 4011 / 403 `access_rejected`）的
# **按端点背压**：命中一次后该渠道在进程内暂停调度，期间不再把新请求送上去
# 撞同一条拒绝。只跳过、不冷却凭证（换号/重登对通路级拒绝无效），也不做
# 全局降并发；连续命中在同一窗口内翻倍，封顶 5 分钟。重启即清空——它只是
# 「别把一次上游拒绝复制成 N 次」的加速器，不是凭证健康状态。
ENDPOINT_BACKOFF_SECONDS = 60
ENDPOINT_BACKOFF_MAX_SECONDS = 300
# DEAD 现场复探额度的节流窗口（秒）：重负载下同一凭证会**同时**收到多个 401
# （正是积分被烧光的场景），不去重就会对同一账号并发打 N 次订阅接口。
# 只影响「复探失败 / 复探仍是正数」两种情形（结论都是 DEAD，去重安全）：
# 复探出 0 会立刻写回，后续请求在 `_quota_exhausted` 处就短路，不会进这里。
DEAD_QUOTA_PROBE_TTL_SECONDS = 60.0
# 请求失败（400 INVALID / PLAN 等）现场复探额度的触发渠道：这些渠道的聊天流
# **不携带余额字段**，余额只能靠周期探额按频率刷新（codearts 默认 60 分钟一轮），
# 积分被几分钟烧光后本地 `quota_remaining` 仍为正数、`health` 仍是 known，调度器
# 继续选中该渠道，客户端持续拿到 400（issue #352 实测：反复 `InvalidArgument`
# 直到周期探额偶然写回 0）。只限这些渠道：其它渠道的额度来自响应 `usage`/探活，
# 为每次 400 现场出网探额只会放大无意义的请求，且可能把 400 参数错误判成额度问题。
_LIVE_QUOTA_PROBE_PROVIDERS = frozenset({"codearts"})
# 响应缓存命中的统计标记（`usage_events.error_type`）：成功行的 `error_type`
# 平时为 NULL，命中时填这个受控字符串供统计页/明细/导出筛选（见
# `stats/collector.CONTROLLED_ERROR_TYPES`）。
CACHE_HIT_ERROR_TYPE = "cache_hit"
# 流式收尾时上游上报的「异常 finish_reason」名单（COD-272）：上游把这类
# 终止原因当正常结束发出来，但语义上是失败（workbuddy2api-panel 12-16 已
# 把它们补进异常名单）。命中时按失败记账（ok=False + upstream_error），
# 冷却成本取最小值 S（零冷却：不 save_error、不降健康度、不换号）。
# 比较前做小写与去空白归一化；未知取值维持现状记成功，避免误伤上游新增
# 的正常枚举。truncated 口径不变。
ABNORMAL_FINISH_REASONS = frozenset({"error", "network_error"})
# 与账号无关、但会触发换号的失败：换号成功后**不把会话粘性搬到新号**。
# 上游前缀缓存按账号隔离（`misakano7545/workbuddy2api-panel` 实测换号后
# 命中 97–99% → 0–12%），而这些错误下一轮大概率不再出现，搬走等于白丢缓存。
# NETWORK 刻意不在此列：本仓按凭证分配出口代理，网络失败可能是该号出口挂了，
# 继续粘它会让每条请求都先白撞一次。
STICKY_KEEP_KINDS = frozenset({
    ErrKind.REQUEST, ErrKind.CONTEXT, ErrKind.IMAGE_FORMAT})


class StreamSink(Protocol):
    """出口形状的注入缝：把中立 `Event` 翻成某个协议的 SSE 帧。

    默认实现是 chat 出口的 `StreamTranslator`；`/v1/responses` 注入自己的
    实现，从而复用同一套选号 / 轮换 / 记账（见 TECHNICAL §3.7）。
    """

    usage: Usage | None
    done_sent: bool

    def translate(self, event: Event) -> Iterator[bytes]: ...

    def finish(self) -> Iterator[bytes]: ...

    def error_frame(self, message: str, code: str) -> bytes: ...

    def keepalive(self) -> bytes: ...


class NoHealthyCredential(Exception):
    """池内无可用凭证 → 503。

    `retry_after`：最早一个候选的自动恢复秒数（账号级与模型级取较晚者）。
    客户端（OpenAI SDK / Claude Code）据此退避；缺失时它们会立即重试，
    把一次限流放大成请求风暴。None = 没有会自行恢复的候选（全被禁用）。
    """

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NoProviderForModel(Exception):
    pass


class ProviderAccessFrozen(Exception):
    """发起者在该渠道上因内容拒绝累计达阈值而被冻结 → 403。

    冻结键是 `(发起者, 渠道)` 而不是凭证：内容拒绝由请求内容触发，同池换号
    只会在更多账号上留下同样的拒绝记录（见 `access_freezes` 表）。
    """


class ContentRejected(InvalidRequest):
    """上游以内容安全理由拒绝请求：不换号、不冷却、只归因发起者。

    继承 `InvalidRequest` 以便复用 400 处理器与「请求无效」的对外文案，
    但 `complete()` 的回退链循环必须显式放行它——否则同一个违规请求会被
    发到回退模型/渠道，等同于换号重试（本类要避免的正是这件事）。
    """


# 内容拒绝的识别范围：
# - CodeBuddy 11128：HTTP 403 + `Illegal API invocation from an unapproved
#   channel`（400 形态也同码，但只在 403 上拦截——403 在 CodeBuddy 分类里原本
#   会落 DEAD 硬禁用整池号，必须抢先识别；400 保持原请求级分类）。
# - CodeArts 81011：内容安全拒答（`InferHub.ModelArts.81011.403`），HTTP 通常
#   是 403，流内错误事件也会携带该码。
# 其余渠道的 403（lingxi 归 SOFT 等）没有已核实的内容拒绝语义，保持原分类。
CONTENT_REJECTION_CODES = frozenset({11128, 81011})
_CONTENT_REJECTION_CODE_RE = re.compile(
    r"(?<!\d)(?:" + "|".join(str(code) for code in sorted(CONTENT_REJECTION_CODES))
    + r")(?!\d)")


@dataclass
class UpstreamTrace:
    """本次请求的上游尝试轨迹（响应头用）。

    用 contextvar 持有**同一个可变对象**：中间件在请求入口创建并读取，
    executor 在流式/非流式的子任务里就地更新。之所以不直接把字段放
    contextvar 再 set（contextvar 的 set 在子任务里不会回流到父任务），
    是因为 StreamingResponse 的响应体迭代发生在 anyio 子任务中；共享对象
    引用才能让父级中间件在 `http.response.start` 时读到最新值。
    """

    attempts: int = 0
    degraded: bool = False


_upstream_trace: ContextVar[UpstreamTrace | None] = ContextVar(
    "upstream_trace", default=None)


def begin_upstream_trace() -> UpstreamTrace:
    """请求入口创建轨迹（中间件调用；返回对象供就地读取）。"""
    trace = UpstreamTrace()
    _upstream_trace.set(trace)
    return trace


def clear_upstream_trace() -> None:
    """请求结束复原（中间件 finally 调用）。"""
    _upstream_trace.set(None)


def get_upstream_trace() -> UpstreamTrace | None:
    """读当前请求的轨迹；无请求上下文返回 None。"""
    return _upstream_trace.get()


def _note_upstream_attempts(count: int) -> None:
    trace = _upstream_trace.get()
    if trace is not None:
        trace.attempts = count


def _note_upstream_degraded() -> None:
    trace = _upstream_trace.get()
    if trace is not None:
        trace.degraded = True


class _ModelExhausted(Exception):
    """流式当前模型在**产出任何响应帧之前**就用尽（回退链内部信号，不对外）。

    带上收尾文案与错误码，供整条回退链都失败时用最后一个链项的 translator
    产出终帧；避免在还有回退项时就把错误帧写给客户端。
    """

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class _AggregateOverflow(Exception):
    """非流式聚合事件数超上限：上游持续吐 chunk 而不结束。

    内部信号，按瞬态错误处理（换号重试），不对外暴露。
    """

    def __init__(self, limit: int) -> None:
        super().__init__(f"aggregate exceeded {limit} events")
        self.limit = limit


class _Queued(Exception):
    """上游排队中（`ErrKind.QUEUE`）：内部信号，等 `wait` 秒后原号重开。

    用异常而不是 `break`+标志位，是因为非流式的读流包在 `try/except/else` 里，
    `break` 出来会落到 `else` 分支把**半截** events 拿去聚合。异常能干净地
    跳过 `else`，走 finally 释放租约后再等待。

    携带完整的 `plan`（而不只是秒数）：计数与 pinned 在抛出点已经算好，
    `except` 分支直接落账，避免两处各算一遍而漂移。
    """

    def __init__(self, plan: _QueueRestart) -> None:
        super().__init__(f"upstream queued {plan.wait}s")
        self.plan = plan


@dataclass(slots=True)
class _QueueRestart:
    """一次排队重开的计划（四个入口共用，见 `_plan_queue_restart`）。"""

    wait: float
    rounds: int
    attempts: int
    pinned: tuple[str, dict[str, Any]]


@dataclass(slots=True)
class _KindRouting:
    """`_route_kind` 的处置结果：调用方要接住的**全部**副作用。

    `_route_kind` 只做两件事面：调用 `_handle_restricted` / `_handle_endpoint`
    并产出新的 `last_error`/`last_kind`/`attributed`；改哪个变量由调用方拿结果
    自己赋值（`last_error, last_kind = ...` 或 `last_kind = ...` 两种结算形态）。

    `last_error` 是 `_route_kind` **包装后**的异常：流内信封（`Event`）在这里
    统一变成 `UpstreamStreamError(event)`，调用方一律读它，不要就地重建——
    否则同一字段会有两个产出点，两处是否等价只能靠人比对。
    """
    last_error: Exception
    last_kind: ErrKind
    attributed: bool


def _route_kind(kind: ErrKind, *, executor: Executor, provider_id: str,
                credential_id: str, model: str, error: Exception | Event,
                username: str, started: float, attributed: bool,
                tried: set[str]) -> _KindRouting | None:
    """RESTRICTED / ENDPOINT 这两类「跳过整个渠道」的处置**唯一实现**。

    四个调用点（流式 HTTP / 流式信封 / 非流式 HTTP / 非流式聚合）共用：这段
    逻辑曾经逐字抄了四份，改端点限流的处置口径（例如要求落 usage_events 或
    改跳过粒度）时很容易只改一处，剩下的三处静默沿用旧口径。收敛成一个入口
    后，`tests/engine/test_executor_stats.py` 的参数化用例钉死四处一致。

    返回 None = 该 kind 不归这里管（调用方继续走 REJECT / 普通错误分支）。
    日志与惩罚口径完全在 `_handle_restricted` / `_handle_endpoint` 内，本函数
    不新增任何可观察副作用。

    `error` 的鸭子类型契约：既可能是异常（HTTP 错误 / 传输异常），也可能是
    流式信封的 `Event`（流内 error 事件）。信封在这里统一包装成
    `UpstreamStreamError(event)`——处置与 `last_error` 用的是**同一个**对象，
    构造方式与消息文案与调用方原先就地重建时完全一致。
    """
    wrapped: Exception = (UpstreamStreamError(error)
                          if isinstance(error, Event) else error)
    if kind is ErrKind.RESTRICTED:
        # 账号被上游风控限制：同渠道其余号大概率同样被限，逐个换号只会在
        # 上游多留几条记录（见 _handle_restricted）
        attributed = executor._handle_restricted(
            provider_id=provider_id, credential_id=credential_id, model=model,
            error=wrapped, username=username, started=started,
            attributed=attributed, tried=tried)
    elif kind is ErrKind.ENDPOINT:
        # 端点级限流（TRAE 4011）：同渠道每个号都会回同一条，跳过整个渠道；
        # 零账号惩罚（见 _handle_endpoint）
        executor._handle_endpoint(
            provider_id=provider_id, credential_id=credential_id,
            error=wrapped, tried=tried)
    else:
        return None
    return _KindRouting(last_error=wrapped, last_kind=kind, attributed=attributed)


class _StreamTimeout(Exception):
    """流式取下一事件的计时超时（A1）。

    `phase` 区分两种语义完全不同的超时：

    - `first_event`：还没向客户端出过帧。此时切换凭证是安全的（客户端没
      收到任何内容），按 SOFT 冷却后继续换号。
    - `idle`：已经出过帧。半截输出不可回滚，换号会把两个账号的内容拼进
      同一条回复，只能以错误帧收尾。

    `kind()` 让通用的 `_classify` 也能识别（SOFT：短冷却、不累计），
    `error_code` 供 `_error_summary` 生成受控的对外标识。
    """

    def __init__(self, seconds: float, phase: str) -> None:
        super().__init__(f"upstream {phase} timed out after {seconds:g}s")
        self.seconds = seconds
        self.phase = phase
        # 统计口径（collector 白名单）与对外受控标识（`_error_summary`）
        self.error_code = f"upstream_{phase}_timeout"
        self.summary = f"upstream {phase.replace('_', '-')} timeout"

    def kind(self) -> ErrKind:
        return ErrKind.SOFT


class _TimedReader:
    """带超时地取下一个上游事件：**可复用 Task**，超时绝不取消上游。

    不能用 `asyncio.wait_for(anext(gen))`：超时会 cancel 掉 `anext` 协程，
    取消穿透进上游生成器并把它关闭——计时超时反而变成断流（`with_keepalive`
    的 docstring 已踩过这个坑）。这里用 `asyncio.wait` 与超时竞争，超时后
    `_pending` 原样保留，下一次 `next()` 继续等同一个 Task。
    """

    def __init__(self, iterator: Any) -> None:
        self._iterator = iterator
        self._pending: asyncio.Task[Event] | None = None

    async def next(self, timeout: float | None) -> Event:
        """取下一个事件；`timeout=None` 表示不设上限（关闭超时）。"""
        if self._pending is None:
            self._pending = asyncio.ensure_future(anext(self._iterator))
        if timeout is not None:
            done, _ = await asyncio.wait({self._pending}, timeout=timeout)
            if not done:
                # 保留 pending：上游可能只是慢，稍后还会吐；取消它就断流了
                raise TimeoutError
        try:
            return await self._pending
        finally:
            self._pending = None

    async def aclose(self) -> None:
        """关闭前清掉在途任务（避免 "Task was destroyed" 告警）。"""
        pending, self._pending = self._pending, None
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@dataclass(slots=True)
class ExecutorDeps:
    """注入点：provider 客户端、仓储、调度器、统计采集。"""

    providers: dict[str, Any]           # provider_id → 带 stream_chat 的客户端适配器
    credentials: CredentialRepository
    scheduler: Scheduler
    default_model: str = "glm-5.2"
    stats: Any | None = None            # StatsCollector；None 表示不采集（测试可用）
    upstream_model_name: Any | None = None  # (provider_id, 归一名) → 上游原始名；None 则原样传
    model_suggestions: Any | None = None    # (模型名) → 相近可用模型列表；None 则不给建议
    # provider → {小写模型名: 上游原始 id}；api/models.list_models 拉取后就地更新。
    # 用于把独有模型的候选上游收窄到真正登记了它的上游，避免白打一次请求
    model_aliases: dict[str, dict[str, str]] | None = None
    # 按请求特征分档选模型（`MODEL_TIER_RULES`）：配置文本 → `{档位: TierRule}`。
    # 命中就先把请求解析到档位指定的廉价模型，再照常走原选号流程；None / 空 =
    # 不分档（默认，零行为变化）。零参 callable 时每次请求现读（热更）。
    # 解析与判定见 src/engine/model_tier.py。
    tier_rules: Any | None = None
    # provider → {小写原始 id: Model}：模型目录原始表（api/models 的进程内缓存）。
    # 与 model_aliases 一起构成「对外 id → 渠道 → 倍率」查询，供调度器的
    # 免费优先档（候选中存在 x0 渠道时优先选它）注入 credit_rate；None / 空
    # 表示目录未就绪，倍率未知，调度退回原排序（向后兼容）。
    model_list_cache: dict[str, dict[str, Any]] | None = None
    # 实测扣费校准（`db/paid_models.py`）：() → {(渠道, 归一键): 均值}。
    # 目录写 x0 但最近 24h 有上游明确扣费（`credit_estimated=0` 且 credit>0）
    # 的模型，注入时按实测均值覆盖——否则一条过期的目录数据就会让该渠道
    # 永远占住免费档，压过所有到期积分。None = 不校准（测试与旧装配兼容）。
    paid_models: Callable[[], dict[tuple[str, str], float]] | None = None
    # 会话粘性（ConversationAffinity）；None 表示关闭。对话进行中固定用原
    # 凭证，出错才轮换，成功后重新粘定实际服务的凭证
    affinity: Any | None = None
    # 截断续写上限：上游 finish_reason=length 时同凭证续写，最多该次数；
    # 0 关闭。续写在事件流包装器内完成，不参与凭证轮换
    max_auto_continues: int = 0
    # 流式 usage 注入（默认开）：对声明了 `openai_stream_body` 的渠道在出站前
    # 补 `stream_options.include_usage=true`——多数上游只在该字段存在时才回
    # usage，缺了它成本/配额统计整列 NULL（见 `_with_stream_usage`）。
    # 标量或零参 callable（热更），见 config.live
    stream_usage_include: Any = True
    # 非流式聚合整体超时（秒）：流式路径有心跳与 read=None 兜底，非流式
    # 聚合没有——上游连接半开停滞会让请求无限悬挂并占住凭证。超时按瞬态
    # 错误（SOFT：短冷却不累计）换号重试；≤0 关闭
    complete_timeout_seconds: float = 600
    # 非流式聚合的事件条数上限：上游若持续吐 chunk（超长回答 / 死循环
    # 输出）而不结束，`events` 会无界增长直到 OOM——超时只兜住「慢」，兜不住
    # 「快而无穷」。超过即按瞬态错误换号重试；≤0 关闭
    complete_max_events: int = 200_000
    # 流式首事件超时（秒）：接了连接却迟迟不吐第一个**数据事件**时，在出帧前
    # 换号（此时客户端还没收到任何内容，切换安全）。注释帧/心跳不算数据，
    # 不重置计时。≤0 关闭（默认）。标量或零参 callable（热更），见 config.live
    first_event_timeout_seconds: Any = 0
    # 流式空闲超时（秒）：**已出帧**后上游长时间不再吐数据，只能以错误帧收尾
    # （半截输出不可回滚）。≤0 关闭（默认）。标量或零参 callable（热更）
    stream_idle_timeout_seconds: Any = 0
    # 按 model / model|effort 覆盖的流式空闲超时映射（空 dict = 不启用）。
    # 标量或零参 callable（热更），见 engine/idle_timeout.py。
    model_idle_timeout_overrides: Any | None = None
    # 短冷却「等待续上」（秒）：全池都在短冷却、没有任何立即可用候选时，若
    # 最短的剩余冷却 ≤ 该值则等它到期后重取一次（而不是直接 503）。等待期间
    # 不占在途租约，也不消耗轮换预算。≤0 关闭（默认）。标量或零参 callable
    short_cooldown_wait_seconds: Any = 0
    # 跨渠道 fallback 兼容组：配置文本 → 组的解析值（dict）；None 表示
    # 关闭。零参 callable 时每次请求现读（热更）。空 dict 与 None 等价（无组）。
    fallback_groups: Any | None = None
    # 上下文压缩（修订）：选号后按**实际服务渠道**的输入窗口压缩请求体。
    # (provider_id, 归一名, payload) → payload；None 表示不压缩。契约：实现
    # 必须返回新对象或原样返回，不得原地改入参——同一请求可能在轮换/回退里
    # 对不同渠道各压一次，且 affinity 指纹读的是未压缩原文
    context_compress: Any | None = None
    # 前缀缓存诊断（src/engine/prefix_debug.py）：(凭证, 渠道, 模型, payload) →
    # None，写一行指纹日志。None 表示未装配（默认，零开销）；实现在闭包里现读
    # 运行态开关，关时连摘要都不算。
    prefix_debug: Any | None = None
    # 凭证级限额护栏（src/engine/limits.py 的 LimitGuard）：选号前过滤掉
    # 「当日用量/余额触顶」的候选；None 表示不启用（向后兼容）。
    limits: Any | None = None
    # 凭证在途租约（src/engine/inflight.py 的 InflightGuard）：选号前过滤掉
    # 「并发已占满」的候选，选中后登记、请求结束（含断开/异常）释放；
    # 在途计数同时注入候选快照供调度器做「最少连接」负载均衡。None 表示
    # 不启用（向后兼容，此时无过滤也无负载键）。
    inflight: Any | None = None
    # 冷却到期半开探测（src/engine/half_open.py 的 HalfOpenGuard）：冷却刚
    # 到期的凭证先只放 1 个在途请求，成功后再全量回池；None 表示不启用
    # （向后兼容，届时到期即全量回池）。
    half_open: Any | None = None
    # 成本档（src/engine/cost.py 的 CostRanking）：选号前按**当前模型**聚合
    # 最近窗口内的实测单位价（usage_events 已有 cost_usd / token 列），注入
    # `Candidate` 之后的排序键。None = 未装配（此时恒关闭）。**开关与聚合层
    # 分开传**：零参 callable 时每次选号现读（热更），所以生产装配传
    # `cost_enabled=lambda: runtime.cost_routing_enabled`，管理台改完下一个
    # 请求即生效；标量 True/False 用于测试与向后兼容。
    cost: Any | None = None
    cost_enabled: Any = False
    # 延迟档（src/engine/latency.py 的 LatencyRanking）：选号前按**当前模型**
    # 聚合最近窗口内的 p50 延迟（数据源是 usage_events 已有列），注入
    # `Candidate` 之后的排序键。None = 未装配（此时恒关闭）。**开关与聚合层
    # 分开传**：零参 callable 时每次选号现读（热更），所以生产装配传
    # `latency_enabled=lambda: runtime.latency_routing_enabled`，管理台改完
    # 下一个请求即生效；标量 True/False 用于测试与向后兼容。
    latency: Any | None = None
    latency_enabled: Any = False
    # 出站剥离思考内容：真值 → 丢掉 `EventKind.REASONING` 事件（三个出口
    # 一致生效，流式/非流式都覆盖）。**只过滤响应、不改请求体**：上游仍照常
    # 思考（reasoning_effort 原样透传），只是不交给客户端。零参 callable 时
    # 每次请求现读（热更）；默认关。
    force_disable_thinking: Any = False
    # 出站 `reasoning_effort` 档位映射：配置文本 → `{渠道: {源: 目标}}`。
    # 只改写客户端**显式**给的档位（渠道自身的 setdefault 补值不动）；目标
    # `none` 表示删除该键。None / 空文本 = 原样透传。零参 callable 时每次
    # 请求现读（热更）。解析见 src/engine/reasoning.py。
    reasoning_effort_map: Any | None = None
    # 出站隐私脱敏规则文本（逗号/空格分隔；空 = 关闭，默认）。只改出站副本：
    # messages 正文与 tools 描述，`request.raw` / `tool_calls` 参数 / JSON schema
    # 都不动（见 src/engine/privacy.py）。零参 callable 时每次请求现读（热更）。
    privacy_rules: Any | None = None
    # 出站脱敏占位符往返（默认关，需同时配置 privacy_rules）：开启后出站命中
    # 替换为 `{{KIND_xxxx}}`，响应 content / reasoning / tool_calls.arguments
    # （含流式跨 chunk）按请求级映射表还原；映射表上限 8192，超限回落单向脱敏。
    privacy_placeholder_roundtrip: Any = False
    # 访问冻结仓储（`db/repo.py` 的 AccessFreezeRepository）：内容拒绝按
    # (发起者, 渠道) 计数 / 冻结。None = 不启用（向后兼容，行为与旧版一致）。
    access_freezes: Any | None = None
    # 冻结阈值（整数；0 = 只记录不冻结）。标量或零参 callable（热更）。
    access_freeze_threshold: Any = 0
    # 按 (渠道, 模型) 的事前节流（`engine/model_rate.py` 的 ModelRateLimiter）：
    # 上游按模型限速时只拖慢命中的模型。None = 关闭（零开销，行为不变）。
    model_rate: Any | None = None
    # 本 app 的渠道目录（内置渠道 + 本部署的 `GENERIC_CHANNELS` 实例）：
    # 装配期算好一次注入。**不读进程级全局量**——同进程第二个 build_app
    # （测试、多实例嵌载）不得改变先建 app 的 `@渠道` 校验结果。
    provider_catalog: ProviderCatalog = field(default_factory=ProviderCatalog)
    # 精确响应缓存（`engine/response_cache.py`）：None = 关闭（零开销，行为
    # 与加入缓存前逐字节一致）。开启后同 Key + 同模型 + 同请求体在首帧前
    # 短路返回，命中记 `cache_hit`；计费口径见该模块 docstring。
    response_cache: ResponseCache | None = None

    def record(self, **fields: Any) -> None:
        """统计写入失败绝不能影响聊天响应。"""
        if self.stats is None:
            return
        try:
            self.stats.record(**fields)
        except Exception as error:  # noqa: BLE001
            # 高并发写锁竞争（issue #305）下用量会静默丢失：告警带上凭证与
            # 异常类型，排障时才能从日志区分 `database is locked` 等具体原因。
            logger.warning("usage stats write failed (credential=%s, error=%s): %s",
                           fields.get("credential_id"), type(error).__name__, error)


@dataclass(slots=True)
class _LocalPenalty:
    """本请求**自己写进库**的一条惩罚（冷却 / 禁用）的本地镜像。

    只承载「这次请求刚做了什么」——库里的历史状态留在快照行里，两者不混。
    `model_cooling` 按**上游原始模型名**登记，与 `credential_model_cooldowns`
    同键（见 `_model_scope`）：模型级冷却只对那个模型生效，换模型/回退模型
    时不能连带排除（否则回退链会平白少一个候选）。
    """

    cooling_until: int | None = None                           # 账号级冷却截止（epoch）
    model_cooling: dict[str, int] = field(default_factory=dict)  # 上游模型名 → 截止
    disabled: bool = False

    def with_cooling(self, until: int) -> _LocalPenalty:
        """追加一条账号级冷却（渠道级暂停用）：账号级冷却在库里会清空模型级条目。"""
        cooling = until if self.cooling_until is None else max(self.cooling_until, until)
        return _LocalPenalty(cooling_until=cooling, disabled=self.disabled)


@dataclass(slots=True)
class _CandidateSnapshot:
    """一次请求作用域内的候选**只读快照** + 本地排除集合（P2-17）。

    为什么是「快照 + 排除集合」而不是缓存候选实体 / 缓存过期状态：

    * `CredentialRepository.candidates()` 每次都要全表读 credentials 与
      credential_model_cooldowns。一次请求在选号 → 短冷却等待 → 选号耗尽
      归因（`_pool_hint` / `_recovery_seconds`）/ DEAD 现场复探里会重复调用
      3–5 次，读放大全在这里。请求开始读一次就够。
    * 轮换期间的排除是**本请求自己的判断**（谁试过了、谁被本请求写坏了），
      用集合表达即可，不必缓存实体：缓存实体就得回答「刚写进去的冷却从哪
      一刻算生效」，还会顺带把别的请求写的新状态冻结成陈旧值。
    * 本地写库（`note_error` / `cool_provider`）的结论就地记进排除集合，
      下一次重试按「快照行 + 本地惩罚」合起来算，**语义与每次重读一致**
      ——本请求刚冷却的号不会在同一请求里被再选一次，`Retry-After` 与成因
      拆解也仍能看见它（它还在快照里，只是被标为不可选）。
    * 跨请求不共享：`stream` / `complete` / `pick_aux` 各取一份，别的请求
      写的新冷却不会串进本请求；代价是本请求看不到**别人**中途写的冷却，
      这与「同请求内自己写的必须看见」是同一取舍的两面（后者由排除集合补上）。
    """

    rows: tuple[Candidate, ...]
    excluded: dict[str, _LocalPenalty] = field(default_factory=dict)

    def all_rows(self, providers: Iterable[str] | None = None, *,
                 selectable_only: bool = False) -> list[Candidate]:
        """快照里**全部**候选（含本请求已排除的，供归因/等待/复探使用）。

        `selectable_only` 与仓储同名参数同口径（剔除硬禁用与用户暂停）：只有
        「不该拿去打上游」的调用方（辅助端点选号）才传，选号主路径要看全量
        才能把成因归类（disabled / paused 各计一类）。
        """
        rows = (list(self.rows) if providers is None else
                [candidate for candidate in self.rows
                 if candidate.provider in set(providers)])
        if not selectable_only:
            return rows
        return [candidate for candidate in rows if candidate.enabled and not candidate.disabled]

    def penalty(self, credential_id: str) -> _LocalPenalty | None:
        return self.excluded.get(credential_id)

    def penalized(self, credential_id: str, scope: str | None, now: int) -> bool:
        """本请求是否已把该凭证在该模型作用域上排除（本地写库的镜像）。"""
        penalty = self.excluded.get(credential_id)
        if penalty is None:
            return False
        if penalty.disabled:
            return True
        if penalty.cooling_until is not None and penalty.cooling_until > now:
            return True
        if scope:
            until = penalty.model_cooling.get(scope)
            if until is not None and until > now:
                return True
        return False

    def exclude(self, credential_id: str, outcome: ErrorOutcome) -> None:
        """把本次 `note_error` 的结论记进排除集合。

        没有任何时间上/状态上的惩罚（`OTHER` 未到阈值、`SOFT` 到期即恢复的
        零动作分支）时不登记：那类错误本请求之后就不再选它（它已在 `tried`），
        但它对**别的**判断仍然可用（例如成因拆解不该把它算成「冷却中」）。
        """
        model_cooling = {model: entry.cooling_until
                         for model, entry
                         in (getattr(outcome, "model_cooldowns", None) or {}).items()}
        if outcome.cooling_until is None and not outcome.disabled and not model_cooling:
            return
        prior = self.excluded.get(credential_id, _LocalPenalty())
        if outcome.cooling_until is not None:
            # 账号级冷却在库里会清空该凭证的模型级条目：本地同样丢弃。
            merged: dict[str, int] = {}
        else:
            merged = {**prior.model_cooling, **model_cooling}
        self.excluded[credential_id] = _LocalPenalty(
            cooling_until=_later(prior.cooling_until, outcome.cooling_until),
            model_cooling=merged,
            disabled=prior.disabled or outcome.disabled)

    def exclude_provider(self, provider: str, *, until: int) -> None:
        """渠道级暂停：该渠道全部凭证一起进排除集合（`cool_provider` 的镜像）。"""
        for candidate in self.rows:
            if candidate.provider != provider:
                continue
            prior = self.excluded.get(candidate.credential_id, _LocalPenalty())
            self.excluded[candidate.credential_id] = prior.with_cooling(until)

    def clear(self, credential_id: str) -> None:
        """解除本地排除：短冷却等到了，那条惩罚已过期，重新放回候选。"""
        self.excluded.pop(credential_id, None)


def binding_providers(binding: str | None) -> tuple[str, ...]:
    """API Key 渠道绑定文本（逗号分隔渠道列表，'' = 自动）→ 渠道元组。

    绑定语义是**白名单**：空 = 不限定（全部渠道）；否则候选上游收窄到列出的
    渠道集合。单值 `trae` 与多值 `trae,codebuddy` 是同一语义（前者是后者的退
    化）。解析宽容：去空白、丢空段，非法渠道名在这里不校验（写入时
    `_parse_binding` 已挡，读路径只做拆分，坏值不外泄成异常）。
    """
    if not binding:
        return ()
    return tuple(part for part in (chunk.strip() for chunk in binding.split(",")) if part)


def _later(first: int | None, second: int | None) -> int | None:
    """两个可选截止时刻取较晚者（None = 无截止）。"""
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


# 当前请求作用域的候选快照。请求入口（`stream` / `complete` / `pick_aux`）
# set、结束还原；同一 Context 内的子协程继承同一份。
# 注意流式出口的驱动方式：`with_keepalive` 每取一帧都新建 Task（各自 copy
# 一份 Context），所以快照只覆盖「一帧内」的多次读，跨帧仍按需现读——这是
# 取帧实现决定的，不是缓存失效；还原也正因此不能用 token（见 `_request_scope`）。
# 不放进 Executor 实例：实例是应用级单例，放实例上等于跨请求共享（P2-17 的另一半）。
_candidate_scope: ContextVar[_CandidateSnapshot | None] = ContextVar(
    "candidate_scope", default=None)


class Executor:
    def __init__(self, deps: ExecutorDeps) -> None:
        self._deps = deps
        # 流式超时的时钟：默认真实单调钟，测试可换成假时钟以精确断言
        # 「只有数据事件重置计时」而不必真的等满窗口（见 test_executor_stream_timeout）
        self._clock = time.monotonic
        # provider → (窗口起点, 窗口内命中受限的凭证集合)：窗口内**第二个不同
        # 凭证**命中时升级为渠道级长暂停（见 `_note_upstream_error`）。按凭证
        # 集合而不是计数：同一个号重复命中不该升级（单号 2h 冷却已挡住重复撞），
        # 否则单一租户/单一凭证的两个请求就能把整渠道暂停 24h。只在进程内，
        # 重启丢失无所谓——它只是「别让剩余号继续撞」的加速器。
        self._restricted_hits: dict[str, tuple[int, set[str]]] = {}
        # provider → (暂停截止, 连续命中次数)：端点级限流的进程内背压，见
        # `ENDPOINT_BACKOFF_SECONDS`。与 `_restricted_hits` 一样只做加速器，
        # 不写凭证冷却（`note_error` 对 ENDPOINT 仍是零动作）。
        self._endpoint_blocked: dict[str, tuple[int, int]] = {}
        # 半开探测：`_select` 选中后、`_lease` 登记前暂存 key（同一事件循环
        # 内同步传递，不会有并发交错）；`_probe_leases` 是请求存活期间的
        # 探测位（按凭证分组，先进后出释放）。
        self._pending_probe: dict[str, tuple[str, str]] = {}
        self._probe_leases: dict[str, list[tuple[str, str]]] = {}
        # DEAD 现场复探额度的在途/最近一次结果：{credential_id: (完成时刻, 是否耗尽)}。
        # 同号并发 401 共用一次探测（见 `DEAD_QUOTA_PROBE_TTL_SECONDS`）。
        self._dead_quota_probes: dict[str, tuple[float, bool]] = {}

    # ---------------------------------------------------- 请求作用域候选快照

    def _new_scope(self, model: str | None = None) -> _CandidateSnapshot:
        """读一次候选表，得到本次请求（该模型）的只读快照。

        用仓储的默认口径（不传 `selectable_only`）：禁用 / 暂停由选号阶段各道
        闸门自己判（`_selectable` / `_no_pick_breakdown` 都要看到它们才能归类
        成因），这里只负责「读一次」，不做过滤。

        **`model` 传进仓储做账号级模型白名单收窄**（v39）：过滤放在候选生成层
        而不是 `_selectable` 里，因为候选集是「本次请求有哪些号可选」的唯一
        出口——在这里收窄，调度器/半开探测/限额护栏/成因拆解都只看到合规的号，
        且**不产生状态副作用**（不硬禁用、不写冷却，换别的模型照常可用）。
        白名单列不在 `Candidate` 上、快照又不能再查库，所以一个请求对**每个
        尝试的模型**各读一次——同模型只读一次（普通请求就是一次；只有配置了
        `fallback_groups` 且真的切到下一个模型时才多一次）。
        """
        return _CandidateSnapshot(
            rows=tuple(self._deps.credentials.candidates(model=model)))

    def _scope(self) -> _CandidateSnapshot:
        """当前请求的快照；不在请求作用域里（自检 / 直接单测）时现取一份。

        现取是为了让「无作用域」的调用仍看到最新库状态——与快照前的行为一致，
        代价只是一次读，不影响请求路径（请求路径里恒命中已有快照）。
        """
        scope = _candidate_scope.get()
        return scope if scope is not None else self._new_scope()

    @staticmethod
    def _mutable_scope() -> _CandidateSnapshot | None:
        """当前请求的快照（只用于**就地登记**本地惩罚；无作用域时为 None）。

        写惩罚的旁路（`_note_upstream_error` / 渠道级暂停 / 短冷却解禁）在
        无作用域时没有「本请求」可记，直接跳过——临时的快照对象没人再读，
        记上去也没意义。
        """
        return _candidate_scope.get()

    @contextlib.contextmanager
    def _request_scope(self, model: str | None = None) -> Iterator[_CandidateSnapshot]:
        """进入一次「请求 × 模型」作用域：取一次快照，退出时还原上层的（若有）。

        **还原用 `set(previous)` 而不是 `reset(token)`**：流式出口每取一帧都由
        `with_keepalive` 新建 Task 驱动（`ensure_future(anext(...))`，各自 copy
        一份 Context），进入与退出落在不同 Context，`reset(token)` 会抛
        `ValueError: ... was created in a different Context`——2026-11-23 起
        全量流式请求在收尾时命中（见 `test_request_scope_survives_cross_context`）。
        `set()` 不校验 Context 归属：在哪个 Context 退出，就把那个 Context
        还原成进入前读到的值。
        """
        scope = self._new_scope(model)
        previous = _candidate_scope.get()
        _candidate_scope.set(scope)
        try:
            yield scope
        finally:
            _candidate_scope.set(previous)

    def _record_invalid(self, username: str, provider_id: str, credential_id: str,
                        model: str, started: float, error: object,
                        kind: ErrKind = ErrKind.INVALID) -> None:
        """请求无效：只记统计（invalid_request / model_capability 等），绝不冷却/禁用凭证。"""
        self._deps.record(
            username=username, provider=provider_id, credential_id=credential_id,
            model=model, ok=False, error_type=_error_type_for(kind),
            latency_ms=_elapsed_ms(started))

    def _suggestions(self, model: str) -> list[str] | None:
        """400 时给用户的相近模型建议（未注入或无候选则 None）。"""
        if self._deps.model_suggestions is None:
            return None
        try:
            return self._deps.model_suggestions(model) or None
        except Exception:  # noqa: BLE001 - 建议失败不影响主错误
            return None

    def _recovery_seconds(self, target: ModelTarget) -> int | None:
        """全池耗尽时，最早一个候选**自动恢复**的秒数（给 503 的 `Retry-After`）。

        口径与 `_wait_short_cooldown` 一致：账号级与模型级冷却取较晚者；
        只统计「真的在冷却」的候选——禁用 / 限额停用 / 在途占满都不是时间
        问题，等几秒不会变好，不参与。没有任何会自行恢复的候选时返回 None
        （此时 `Retry-After` 缺失比给一个错的值更有用）。

        为什么不是「最后一次尝试的提示」：那次尝试可能只是个立刻失败的
        子集，而池里另一个号 20 秒后就到期。取所有候选里的最小值，客户端
        一次退避就能等到最近的恢复点。
        """
        registered = self._registered(target)
        if not registered:
            return None
        now = int(time.time())
        scope = self._scope()
        remaining: int | None = None
        for candidate in scope.all_rows(registered):
            penalty = scope.penalty(candidate.credential_id)
            if candidate.disabled or not candidate.enabled:
                continue
            if penalty is not None and penalty.disabled:
                continue
            if (self._deps.limits is not None
                    and self._deps.limits.blocked(candidate, target.model)):
                continue
            until = self._unavailable_until(candidate, target, scope)
            if until is None or until <= now:
                continue
            wait = until - now
            if remaining is None or wait < remaining:
                remaining = wait
        return remaining

    def _unavailable_until(self, candidate: Candidate, target: ModelTarget,
                           scope: _CandidateSnapshot) -> int | None:
        """该候选在当前模型上「最早会自己恢复」的时刻（账号级与模型级取较晚者）。

        快照行 + 本请求的本地惩罚合起来算：本请求刚写进库的冷却必须算进去，
        否则 503 的 `Retry-After` 与短冷却等待都会漏掉「自己刚打冷却的号」
        （正是「全池都在短冷却」最需要等待续上的场景）。
        """
        penalty = scope.penalty(candidate.credential_id)
        return _later(self._account_deadline(candidate, penalty),
                      self._model_deadline(candidate, penalty, target))

    def pick_aux(self, providers: tuple[str, ...]) -> list[tuple[str, dict[str, Any]]]:
        """为「没有模型概念」的辅助端点（search / fetch）按健康度排出候选凭证。

        与聊天选号的区别：这些端点不针对某个模型，所以**不做模型级冷却过滤**
        （没有模型名可查）；账号级冷却、禁用、限额、在途仍然生效——那些是账号
        状态，与调用哪条路径无关。

        返回**有序**列表而不是单个：调用方按顺序尝试，遇到「当前号不可用」
        （上游 401/403）就换下一个。全部候选都不可用时返回空列表，由调用方回
        503 并带同样的 `_model_cooled` 之外的成因说明。

        为什么不复用 `_pick`：`_pick` 绑定 `ModelTarget`（含模型归属收窄、
        粘性、半开探测位），把工具调用塞进去会让「一张凭证在一次工具调用里
        长期占着半开探测位」，而工具调用既不计费也不该影响聊天侧的探测节奏。

        **不传 model 进快照**：辅助端点（search / fetch）没有模型名，账号级
        模型白名单无从判定，按「不限制」处理——白名单只约束对话/推理选号，
        不该顺手把工具调用整条链路锁死。
        """
        with self._request_scope():
            candidates = self._scope().all_rows(providers, selectable_only=True)
            if not candidates:
                return []
            now = int(time.time())
            ordered: list[str] = []
            remaining = list(candidates)
            while remaining:
                credential_id = self._deps.scheduler.select(remaining, set(), now)
                if credential_id is None:
                    break
                ordered.append(credential_id)
                remaining = [c for c in remaining if c.credential_id != credential_id]
            result: list[tuple[str, dict[str, Any]]] = []
            for credential_id in ordered:
                data = self._safe_credential_data(credential_id)
                if data is not None:
                    result.append((credential_id, data))
            return result

    def _no_pick_breakdown(self, target: ModelTarget,
                          tried: set[str]) -> dict[str, int]:
        """选不到号时，把**每个候选被哪道闸门挡下**归类计数。

        为什么需要：503 只回一句 `unavailable_text` 时，运维看到的池子
        「明明还有号」却一直失败——`/healthz` 的四态（ready/cooling/paused/
        disabled）不足以区分「全在冷却」「全被在途占满」「全被限额停牌」「本轮
        已经全试过」。同一句文案背后是五类完全不同的成因，处置也完全不同。

        **判据顺序必须与 `_selectable` / `_choose` 一致**（disabled → paused →
        账号级冷却 → 模型级冷却 → 限额 → 在途 → 本轮试过），否则「选不到」与
        「归到哪类」会自相矛盾。`selectable` 是最后剩下的那一类：它 > 0 而
        `_pick` 仍返回 None，说明还有本函数看不到的闸门（半开探测位被别的请求
        占着 / 粘性绑定失效），按「自检」看待。

        已探明额度耗尽（`candidate.exhausted`，#352）与账号级冷却同档归为
        `cooling`：对调度而言都是「这个号现在不可选、要等其他号或等签到恢复」。
        多拆一类只会让既有 `cooling=…` 文案/测试口径分叉，且用户处置相同。
        """
        registered = self._registered(target)
        now = int(time.time())
        counts: dict[str, int] = {}
        limits = self._deps.limits
        inflight = self._deps.inflight
        scope = self._scope()

        def bump(kind: str) -> None:
            counts[kind] = counts.get(kind, 0) + 1

        for candidate in scope.all_rows(registered):
            penalty = scope.penalty(candidate.credential_id)
            account_until = self._account_deadline(candidate, penalty)
            model_until = self._model_deadline(candidate, penalty, target)
            if candidate.disabled or (penalty is not None and penalty.disabled):
                bump("disabled")
            elif not candidate.enabled:
                bump("paused")
            elif (account_until is not None and account_until > now) \
                    or candidate.exhausted:
                # 账号级冷却与「已探明耗尽」同归 cooling：对调度而言都是
                # 「这个号现在不可选、要等其它号或等签到恢复」（#352）。
                bump("cooling")
            elif model_until is not None and model_until > now:
                bump("model_cooled")
            elif limits is not None and limits.blocked(candidate, target.model):
                bump("limits")
            elif inflight is not None and inflight.blocked(candidate.credential_id):
                bump("inflight")
            elif candidate.credential_id in tried:
                bump("tried")
            else:
                bump("selectable")
        return counts

    def _account_deadline(self, candidate: Candidate,
                          penalty: _LocalPenalty | None) -> int | None:
        """账号级冷却截止：快照行与本请求本地惩罚取较晚者。"""
        return _later(candidate.cooling_until,
                      None if penalty is None else penalty.cooling_until)

    def _model_deadline(self, candidate: Candidate, penalty: _LocalPenalty | None,
                        target: ModelTarget) -> int | None:
        """该模型在该凭证上的冷却截止：快照行与本地惩罚取较晚者。"""
        model_scope = self._model_scope(candidate.provider, target.model)
        return _later(candidate.model_cooling_until(model_scope),
                      None if penalty is None else penalty.model_cooling.get(model_scope))

    def _pool_hint(self, target: ModelTarget, tried: set[str]) -> str:
        """`_no_pick_breakdown` 的单行文本（`total=25 cooling=20 tried=3 …`）。

        只列**非零**项：全 `selectable` 时不该给一串 0 噪声；空池返回空串
        （没有候选就没什么可拆解的）。
        """
        counts = self._no_pick_breakdown(target, tried)
        total = sum(counts.values())
        if total == 0:
            return ""
        parts = [f"total={total}"]
        parts.extend(f"{kind}={value}" for kind, value in counts.items() if value)
        return " ".join(parts)

    def _unavailable_text(self, target: ModelTarget, last_error: Exception | None) -> str:
        """耗尽轮换后的 503 文案。

        若该模型在所有候选凭证上都处于**模型级**冷却（上游限流或上游节点
        故障，如 Qoder 的 `[FAIL]node:…Execution failed`），给出「模型暂时
        不可用」的文案而不是误导性的「凭证不可用」——账号本身是好的，换个
        模型立即可用。端点级限流（TRAE 4011）同理单列：换号 / 重登都无效。
        """
        if _endpoint_limited(last_error):
            return _endpoint_limited_message(last_error)
        if self._all_model_cooled(target):
            return _model_cooled_message(target.model, last_error,
                                         self._suggestions(target.model))
        return _unavailable_message(last_error)

    def _exhaust_error_type(self, target: ModelTarget,
                            last_kind: ErrKind | None = None,
                            last_error: Exception | None = None) -> str:
        """轮换耗尽时落统计的受控 error_type（与 503 文案分流同源）。

        所有候选都只因**该模型的模型级冷却**被排除时（`_all_model_cooled`，
        与 `_unavailable_text` 同一判据）记 `model_unavailable`，否则按**导致
        耗尽的真实原因**归类：`last_kind` 有值时走 `_failure_type`（SOFT →
        rate_limit、传输异常 → upstream_timeout、本机网络失败 → network_error、
        CONTEXT → context_overflow…），
        一次都没选中凭证（`last_kind is None`）才回落 `no_healthy_credential`。

        为什么不再一律 `no_healthy_credential`：该标签读起来是「整池凭证挂了」，
        而实测 2026-11-03 zen 单凭证被 429 冷却到次日 08:00 后，每一条明细都标
        「无可用凭证」，运维去查凭证池只会白折腾——真实原因是上游限流等额度。
        对外错误码不变（仍 `no_healthy_credential`，兼容层映射依赖它）。
        """
        if self._all_model_cooled(target):
            return "model_unavailable"
        if last_kind is None:
            return "no_healthy_credential"
        return _failure_type(last_kind, last_error)

    def _model_cooled_only(self, providers: Iterable[str],
                           target: ModelTarget, now: int) -> bool:
        """这些上游的凭证是否**全部**只因该模型的模型级冷却而不可选。

        只认模型级冷却：账号级冷却 / 硬禁用 / 暂停属于「凭证不可用」，不能
        冒充模型故障——那种情况下换个模型也未必能用，文案不能指向「换个
        模型即可」。候选集为空（该上游一条凭证都没有）同样不算：那是
        目录 / 凭证侧的问题，不是上游在限流。仅用于耗尽时的 503 文案
        分流（见 `_unavailable_text`）。
        """
        candidates = self._scope().all_rows(providers)
        if not candidates:
            return False
        scope = self._scope()
        for candidate in candidates:
            penalty = scope.penalty(candidate.credential_id)
            account_until = self._account_deadline(candidate, penalty)
            model_until = self._model_deadline(candidate, penalty, target)
            disabled = candidate.disabled or (penalty is not None and penalty.disabled)
            account_cooled = account_until is not None and account_until > now
            model_cooled = model_until is not None and model_until > now
            if not disabled and candidate.enabled and not account_cooled and not model_cooled:
                return False                        # 还有可用候选（只是都试过了）
            if disabled or not candidate.enabled or account_cooled:
                return False                        # 账号级原因 → 非模型故障
        return True

    def _all_model_cooled(self, target: ModelTarget) -> bool:
        """候选凭证是否**全部**因该模型的模型级冷却而不可选（账号本身可选）。

        只认模型级冷却：账号级冷却/禁用属于「凭证不可用」，不能冒充模型故障。
        用于把两种耗尽的文案区分开（见 `_unavailable_text`），也用于决定
        「收窄后无可用候选」时**是否**该放宽重试（见 `_select`）。

        调用点在 `_pick` 返回 None 之后，此时 `_select` 已保证至少注册了一个
        上游（全无注册时它会先抛 NoProviderForModel），故无需再判空上游。
        """
        return self._model_cooled_only(self._registered(target), target,
                                       int(time.time()))

    def _skip_provider(self, provider_id: str, tried: set[str]) -> None:
        """INVALID 后跳过该上游：把它的全部凭证都标记为已试。"""
        for candidate in self._scope().all_rows([provider_id]):
            tried.add(candidate.credential_id)

    def _attribution_provider(self, target: ModelTarget, observed: str) -> str:
        """失败明细里的渠道名：真打过就用实际渠道，一次都没选中就用候选渠道。

        `_pick` **首轮**返回 None（候选全在冷却 / 一个凭证都没有）时，渠道名
        还停在占位 `"-"`：归因面板只剩一个横杠，看不出是哪个渠道挂的（实测
        2026-10-29 10:18 `deepseek-v4.1-flash-sg`——唯一持有它的
        codebuddy_intl 两个号刚因 ConnectTimeout 进 SOFT 冷却，明细落成
        `provider="-"`）。收窄后的候选按声明顺序取第一个：那是「本该服务它」
        的渠道，也是运维该去查的那个。

        候选必然非空：`_select` 在无注册上游时先抛 `NoProviderForModel`，
        走到 `_pick` 返回 None 的分支时注册集已校验过。
        """
        return observed if observed != "-" else self._registered(target)[0]

    def _upstream_model(self, provider_id: str, model: str) -> str:
        """归一模型名 → 该上游注册的原始 id（大小写变体映射，未知则原样）。"""
        if self._deps.upstream_model_name is None:
            return model
        return self._deps.upstream_model_name(provider_id, model)

    def _tier_rules(self) -> dict[str, TierRule]:
        """当前生效的分档规则（热更：每次请求现读）。"""
        raw = self._deps.tier_rules
        if raw is None:
            return {}
        return live(raw)()

    def _tier_target(self, request: ChatRequest,
                     provider_binding: str | None = None) -> ModelTarget | None:
        """请求特征命中的档位 → 该档目标模型；未命中 / 目标无可用凭证 → None。

        回落到原模型的条件只有一个：**档位目标模型一个已注册上游都没有**（配置
        写了个本部署不存在的模型、或该渠道凭证池空）。此时记一条 warning 并返回
        None，调用方照原模型解析——小请求降级失败不该让主请求流程变成 5xx。
        档位目标模型有上游但全在冷却时**不**回落：那是正常选号结果（503 会带
        Retry-After），静默换回贵模型等于悄悄烧掉稀缺额度。

        API Key 钉了渠道时按该渠道判可用性：档位目标不在这个渠道上同样回落，
        而不是让 `_apply_binding` 抛 400——分档是可选优化，不该把原本能成的
        请求变失败。
        """
        rules = self._tier_rules()
        if not rules:
            return None
        rule = match_tier(request, rules)
        if rule is None:
            return None
        try:
            tier_target = resolve(rule.model, rule.model, self._deps.provider_catalog)
        except UnknownModelError:
            logger.warning("分档规则 %s → %r 含未知渠道，已忽略并沿用原模型",
                           rule.tier, rule.model)
            return None
        if not self._tier_available(tier_target, provider_binding):
            logger.warning("分档规则 %s → %r 无可用上游凭证%s，回落到请求模型 %r",
                           rule.tier, tier_target.model,
                           f"（渠道绑定 {provider_binding}）" if provider_binding else "",
                           request.model)
            return None
        logger.info("请求特征命中档位 %s，模型 %r → %r", rule.tier,
                    request.model, tier_target.model)
        return tier_target

    def _tier_available(self, target: ModelTarget,
                        provider_binding: str | None) -> bool:
        """档位目标模型在本部署是否真的能发出去（否则回落原模型）。

        两道判据，都只读现状、不产生副作用：

        1. 渠道级：`_registered` 收窄后的候选渠道里，要有**凭证行**能服务它。
           API Key 钉了渠道时按该渠道判——档位是可选优化，不该把原本能成的
           请求变成 400。
        2. 目录级：目录已就绪（`model_aliases` 非空）时，目标模型必须登记在
           某个候选渠道上。"写错的模型名" 与 "没凭证" 对调用方是同一件事：
           档位没生效，照原模型走，另记一条 warning 供运维查配置。
        3. 凭证级：剩下的凭证里至少有一个**真能选**（`selectable_only=True`：
           剔除硬禁用与用户暂停，再按账号级模型白名单收窄）。判档位可用性
           必须与选号口径一致——拿「库里有行」当可用会把硬禁用/暂停/白名单
           排除的号算成可用，于是档位照切、选号却 0 个候选，小请求直接 503
           而不是回落原模型。
        """
        providers = self._registered(target)
        allowed = binding_providers(provider_binding)
        if allowed:
            allowed_set = set(allowed)
            providers = [pid for pid in providers if pid in allowed_set]
        if not providers:
            return False
        aliases = self._deps.model_aliases
        if aliases:
            lower = target.model.lower()
            providers = [pid for pid in providers if lower in aliases.get(pid, {})]
            if not providers:
                return False
        return bool(self._deps.credentials.candidates(
            providers, selectable_only=True, model=target.model))

    def resolve_target(self, request: ChatRequest,
                       provider_binding: str | None = None) -> ModelTarget:
        # 分档先于扁平名解析：命中即把「这次请求该用哪个模型」定下来，随后
        # `_apply_binding` / 兼容组链 / 选号全部照旧作用在这个模型上。
        tier = self._tier_target(request, provider_binding)
        if tier is not None:
            return self._apply_binding(tier, provider_binding)
        target = resolve(request.model, live(self._deps.default_model)(),
                         self._deps.provider_catalog)
        return self._apply_binding(target, provider_binding)

    def _fallback_chain(self, target: ModelTarget) -> tuple[ModelTarget, ...]:
        """请求模型的回退链；未配置或未命中任何组时只有它自己。

        兼容组 `fast=glm-4.6,glm-5`：组名只是入口别名（不进链），成员
        `glm-4.6`/`glm-5` 才是候选模型。`@渠道` 强制指定与 API Key 渠道绑定
        都表示「用户已把渠道钉死」，不参与跨渠道回退，直接返回原目标。

        目录过滤（「兼容组白名单」，避免给不存在的模型白打一次上游）：目录可用
        时剔除不在任何候选渠道登记的回退成员；目录未就绪时全部放行，交给执行层
        兜底候选（与 `_apply_binding` 同方针）。链首若就是用户请求的那个模型，
        无论目录是否认识都保留（那是明确的用户意图）。成员按名去重。
        """
        if target.forced:
            return (target,)
        raw = self._deps.fallback_groups
        groups = live(raw)() if raw is not None else {}
        if not groups:
            return (target,)
        chain = ordered_fallback_chain(target.model, groups)
        if not chain:
            return (target,)
        resolved: list[ModelTarget] = []
        seen: set[str] = set()
        for name in chain:
            # 链首若是原请求模型，沿用已解析的 target
            if name.lower() == target.model.lower():
                member = target
            else:
                try:
                    member = resolve(name, name, self._deps.provider_catalog)
                except UnknownModelError:
                    logger.warning("兼容组成员 %r 含未知渠道，已跳过", name)
                    continue
            key = member.model.lower()
            if key in seen:
                continue
            seen.add(key)
            resolved.append(member)
        if not resolved:
            return (target,)
        head_is_requested = resolved[0].model.lower() == target.model.lower()
        head = resolved[0] if head_is_requested else None
        rest = resolved[1:] if head_is_requested else resolved
        filtered = [member for member in rest if self._fallback_allowed(member)]
        if head is not None:
            return (head, *filtered)
        return tuple(filtered) or (target,)

    @staticmethod
    def _with_model(request: ChatRequest, model: str) -> ChatRequest:
        """同一请求换模型（回退用）：模型名两处都要改——顶层字段与 raw。"""
        if request.raw.get("model") == model and request.model == model:
            return request
        raw = dict(request.raw)
        raw["model"] = model
        return ChatRequest(model=model, messages=request.messages,
                           stream=request.stream, raw=raw)

    def _fallback_allowed(self, target: ModelTarget) -> bool:
        """回退成员是否允许尝试：目录能确认它挂在候选渠道上，或目录未就绪。

        目录未就绪（冷启动快照缺失 / 拉取失败）时**放行**交给执行层兜底候选，
        与 `_apply_binding` 的保守策略一致；目录可用但该模型不在任何候选渠道
        时跳过，避免对不存在的模型白打一次上游（这正是「兼容组白名单」的含义）。
        """
        aliases = self._deps.model_aliases
        if not aliases:
            return True
        lower = target.model.lower()
        return any(lower in aliases.get(pid, {}) for pid in target.providers)

    def _apply_binding(self, target: ModelTarget,
                       binding: str | None) -> ModelTarget:
        """按 API Key 的渠道绑定收窄候选上游。

        绑定是 Key 的策略，不是请求参数：`binding_providers` 把它解析成一个
        **允许的渠道集合**（空 = 不限定）。候选上游收窄到该集合，并把 `forced`
        置真（跳过下游模型目录收窄，因为归属已在此判断过；也避免落到跨渠道
        兼容组回退——「钉死渠道」与 `模型@渠道` 一样是用户明确意图）。

        集合内可能有多个渠道：模型目录能证明该模型只挂在其中部分渠道时，进一步
        收窄到「允许 ∩ 实际提供该模型」的子集；一个都不提供才给 400（此时模型
        确实属于别家渠道）。400 而不是「无可用凭证」503——前者是「你请求错了」，
        后者读起来像服务坏了。目录未就绪（拉取失败）时不做归属判断，保守放行给
        下游选号，避免用缓存外的信息误拒。
        """
        allowed = binding_providers(binding)
        if not allowed:
            return target
        allowed_set = set(allowed)
        if target.forced:
            # `模型@渠道` 强制指定与绑定冲突：明确意图冲突，不静默改道。
            if target.providers[0] not in allowed_set:
                raise InvalidRequest(
                    f"model {target.model!r} is bound to provider {target.providers[0]!r} "
                    f"but this api key is restricted to {binding!r}")
            return target
        aliases = self._deps.model_aliases
        if aliases:
            lower = target.model.lower()
            known = tuple(pid for pid in aliases if lower in aliases.get(pid, {}))
            if known:
                narrowed = tuple(pid for pid in allowed if pid in known)
                if not narrowed:
                    raise InvalidRequest(
                        f"model {target.model!r} is not available on provider {binding!r} "
                        f"(this api key is bound to {binding!r}; provided by "
                        f"{', '.join(sorted(known))})")
                return ModelTarget(model=target.model, providers=narrowed, forced=True)
        return ModelTarget(model=target.model, providers=allowed, forced=True)

    def preflight(self, request: ChatRequest,
                  provider_binding: str | None = None,
                  *, username: str = "unknown") -> ModelTarget:
        """流式路由建立 StreamingResponse 之前的前置校验。

        生成器体内的异常发生在响应头（200）已发出之后，只能表现为连接被
        截断——客户端拿到空 body，误以为请求成功。凡是"请求本身不可能成功"
        的错误（未知 provider、模型不属于任何已注册上游）必须在返回
        StreamingResponse 之前抛给异常处理器，才能得到正确的 400。

        回退链启用时按整条链判断：链首无注册上游但有回退项可用时放行，交给
        `stream` 逐链项尝试。

        内容拒绝冻结也在这里前置：冻结是「该发起者在该渠道被停用」，
        必须在建流之前给 403，而不是等上游再拒一次才报错。
        """
        target = self.resolve_target(request, provider_binding)
        chain = self._fallback_chain(target)
        self._ensure_access_allowed(chain, username)
        for attempt in chain:
            if self._registered(attempt):
                return target
        raise NoProviderForModel(f"no provider registered for model {target.model!r}")

    # ------------------------------------------------------- 内容拒绝 / 冻结

    def _freeze_subject(self, username: str) -> str:
        """冻结键里的「发起者」：用户名优先，无用户名回落 API Key id。

        用户名来自鉴权结果；Key id 只在 `username` 缺失（后台/测试直调）时
        兜底——绝不读入站头（那是客户端可写的，信它等于把冻结权交给调用方）。
        """
        if username and username != "unknown":
            return username
        return get_api_key_id() or "unknown"

    def _ensure_access_allowed(self, chain: tuple[ModelTarget, ...],
                               username: str) -> None:
        """冻结达阈值时前置 403；阈值 ≤0 或无仓储时完全不动（旧行为）。

        判定粒度是「链项的所有候选渠道都被冻结」才拦：多上游模型里只冻结
        其中一家时，另一个渠道仍然可用，不该整体拒绝。绑定渠道/`@渠道`
        只有一个候选，命中即拦。
        """
        freezes = self._deps.access_freezes
        if freezes is None:
            return
        threshold = int(live(self._deps.access_freeze_threshold)() or 0)
        if threshold <= 0:
            return
        subject = self._freeze_subject(username)
        blocked: list[str] = []
        for attempt in chain:
            providers = self._registered(attempt)
            if not providers:
                continue
            allowed = [provider for provider in providers
                       if not freezes.is_frozen(subject=subject, provider=provider,
                                                threshold=threshold)]
            if allowed:
                return
            blocked.extend(providers)
        if blocked:
            raise ProviderAccessFrozen(
                f"access to provider {blocked[0]!r} is frozen for this caller "
                "after repeated content policy violations; contact an operator")

    def _record_content_rejection(self, *, username: str, provider_id: str,
                                  credential_id: str | None, model: str,
                                  started: float, error: Exception,
                                  usage: Usage | None = None,
                                  ttfb_ms: int | None = None) -> str:
        """内容拒绝只归因、不罚号：记冻结命中 + 一行 usage，返回原因标识。

        不写凭证冷却、不累计错误数、不换号——这三个动作都属于「账号有问题」，
        而内容拒绝属于「这次请求内容有问题」。统计 error_type 独立成
        `content_rejected`（受控白名单，不进成功率分母）：复用 `invalid_request`
        会被 `scripts/cleanup_invalid_stats.py` 当白打整组删掉，失败归因页显示 0
        而 `access_freezes` 计数还在（COD-144）。
        """
        reason = _content_rejection_reason(error) or "content_rejected"
        freezes = self._deps.access_freezes
        if freezes is not None:
            try:
                freezes.record_hit(subject=self._freeze_subject(username),
                                   provider=provider_id, reason=reason)
            except Exception as failure:  # noqa: BLE001 - 记录失败不影响主响应
                logger.warning("access freeze record failed: %s", failure)
        self._deps.record(
            username=username, provider=provider_id,
            credential_id=credential_id, model=model, ok=False,
            error_type=CONTENT_REJECTED_ERROR_TYPE,
            **_usage_fields(usage),
            ttfb_ms=ttfb_ms, latency_ms=_elapsed_ms(started))
        return reason

    async def stream_guarded(self, request: ChatRequest, *, username: str = "unknown",
                             translator: StreamSink | None = None,
                             provider_binding: str | None = None,
                             on_terminal: Callable[[str, str], None] | None = None,
                             ) -> AsyncIterator[bytes]:
        """流式出口的最终兜底：任何逃逸异常都转成 SSE 错误帧。

        没有这一层时，未预期的异常（如凭证在轮换中途被删除）会让连接
        静默断开，客户端无法区分"空回复"与"服务出错"。

        `on_terminal(code, message)` 在**整条链未出帧就用尽**、即将产出终帧时
        回调一次：出口据此在响应头发出前把「请求级错误」改判为 400（见
        `api/streaming.respond_with_stream_start`）。默认 None 时行为逐字节不变。
        """
        inner = self.stream(request, username=username,
                            translator=translator,
                            provider_binding=provider_binding,
                            on_terminal=on_terminal)
        try:
            async for frame in inner:
                yield frame
        except (GeneratorExit, asyncio.CancelledError):
            raise                          # 客户端断开：已由 stream() 记账
        except Exception as error:  # noqa: BLE001 - 流已开始，只能以错误帧收尾
            logger.exception("流式响应失败: %s", error)
            yield _stream_error_frame(translator, "internal server error", "internal_error")
        finally:
            # 同 stream()：break / 客户端断开都不会关闭内层流，必须显式关闭，
            # 否则上游流的节流名额只能等 GC 回收
            await aclose_stream(inner)

    async def stream(self, request: ChatRequest, *, username: str = "unknown",
                     translator: StreamSink | None = None,
                     provider_binding: str | None = None,
                     on_terminal: Callable[[str, str], None] | None = None,
                     ) -> AsyncIterator[bytes]:
        """流式执行；上游错误按分类冷却并换号，最多 3 次。

        启用兼容组回退链时，**只有在当前链项还没产出任何响应帧之前**
        才允许切到下一链项——已出帧后换模型会让客户端看到两个模型的混合输出。
        每链项内部仍是完整的选号 / 冷却 / 轮换 / 粘性 / 统计路径；整条链都用尽
        时用最后一个链项的 translator 产出终帧。

        客户端中途断开时（生成器被关闭 / 任务被取消）把已产生的用量
        记入统计，标记 client_disconnect：否则统计里的用量低于真实消耗，
        而断开是长回复场景下的常态。

        例外：完整响应（[DONE]）已产出后的断开不算中途——客户端拿到
        回调后立即关闭连接是正常收尾（SSE 流在 [DONE] 发出到结束帧
        more_body=False 之间有一拍竞态，框架会把它当断开），按成功记账。
        """
        target = self.resolve_target(request, provider_binding)
        chain = self._fallback_chain(target)
        state = _StreamState(translator=translator or StreamTranslator(target.model),
                             started=time.monotonic(), username=username)
        if self._deps.affinity is not None:
            state.affinity_id = self._deps.affinity.pin_for(request.raw, username)
        exhausted: _ModelExhausted | None = None
        for index, attempt in enumerate(chain):
            if index:
                # 走到第二项及以后 = 本次请求用了 fallback 兼容组：响应头
                # X-Upstream-Degraded 据此为 true（见 webapp/upstream_headers.py）
                _note_upstream_degraded()
            # 「首字前同号重开一次」预算按链项重置：上一链项用掉重开机会，
            # 不能让下一链项（不同模型）失去自己的保前缀缓存重开。
            state.reopen_retried = False
            # 每个链项一个「请求 × 模型」候选快照作用域：同模型内的选号 / 等待
            # 续上 / 成因拆解 / 归因复用同一份只读快照，不再逐次全表读库（P2-17）。
            with self._request_scope(attempt.model):
                if translator is None:
                    # 每链项自成一路出口（默认 chat 出口）：模型名随链项走。
                    # 注入的 translator（responses / anthropic）由调用方持有，
                    # 回退只在未出帧前发生，复用同一实例不会有半截状态。
                    state.translator = StreamTranslator(attempt.model)
                loop_source = self._stream_loop(
                    self._with_model(request, attempt.model), attempt, state)
                try:
                    async for frame in loop_source:
                        yield frame
                except _ModelExhausted as error:
                    exhausted = error
                    continue
                except ContentRejected as error:
                    # 内容拒绝：循环里已记过归因/冻结命中，这里只收尾。不换号、
                    # 不转回退模型（那等于换渠道重试同一份违规内容）。
                    yield state.translator.error_frame(str(error), "invalid_request")
                    return
                except (GeneratorExit, asyncio.CancelledError):
                    if not state.recorded and (state.translator.usage is not None
                                               or state.ttfb_ms() is not None):
                        if state.translator.done_sent:
                            # [DONE] 已产出：客户端收尾断开，按成功记账（tokens 如实记录）
                            if state.credential_id is not None:
                                self._deps.credentials.save_success(state.credential_id)
                                self._confirm_probe(state.credential_id)
                            self._record_success(attempt, state, state.provider,
                                                 state.credential_id or "-",
                                                 truncated=not state.saw_finish)
                        else:
                            self._record_disconnect(attempt, state)
                    raise
                finally:
                    # 客户端断开（GeneratorExit / CancelledError）时上面的 async for
                    # 不会关闭 _stream_loop，不显式关闭的话上游流的节流名额只能等
                    # GC 回收——生产路径靠 with_keepalive 取消 task 侥幸及时，换个调用
                    # 方就会攒满 max_concurrency 后永久阻塞
                    await aclose_stream(loop_source)
                return
        # 链至少一项，循环里每项要么正常 return、要么抛 _ModelExhausted；能走到
        # 这里说明整条链都在**未出帧前**用尽——用最后链项的 translator 收尾。
        if exhausted is None:  # pragma: no cover - 按构造不可达（链非空且必抛）
            raise RuntimeError("fallback chain produced no terminal error")
        # 出口要据此把「请求级错误」在头阶段改判 400：回调必须发生在 yield
        # 终帧之前，否则调用方已经从流里拿到 200 错误帧，改不回状态码。
        if on_terminal is not None:
            on_terminal(exhausted.code, exhausted.message)
        yield state.translator.error_frame(exhausted.message, exhausted.code)

    async def _stream_loop(self, request: ChatRequest, target: ModelTarget,
                           state: _StreamState) -> AsyncIterator[bytes]:
        tried: set[str] = set()
        # 真正打过上游的次数（与 tried 分开）：INVALID 的 _skip_provider 会把
        # 被跳过的上游全部凭证塞进 tried，但那些都没被尝试过，不能计入轮换预算
        # ——否则一个不认模型的上游就能占满 max_rotate，永试不到别的上游（H2）。
        attempts = 0
        last_error: Exception | None = None
        last_kind: ErrKind | None = None
        # 本链项是否已落过尝试级明细（DEAD）：是则选号耗尽时不再落收尾行，
        # 否则同一请求在 requests 里算两次、Key 配额扣两次。
        attributed = False
        # 本链项是否已向客户端出过响应帧：出了就绝不再换模型**或换号**
        # （半截输出不可回滚，换号会让两个凭证的内容拼进同一条回复）
        emitted = False
        # 出站剥离思考内容：每次请求现读（热更）。放在这里（executor 消费
        # 上游事件的循环）而不是 `_stream_source` 里，是因为续写包装器在
        # `_stream_source` 内层、需要 reasoning 原文来拼续写上下文；剥在
        # 外层既保住续写质量，又对三个出口（chat/Anthropic/Responses）一致。
        hide_reasoning = self._thinking_disabled()

        # 精确缓存：开关关着时这里恒为 None，下面读写全部零开销。
        cache_key_value = self._cache_key(request)
        cached_events = self._cache_get(cache_key_value)
        if cached_events is not None:
            # 命中：把缓存的事件序列重放成当前出口的帧，绝不碰上游。命中发生在
            # 首帧之前（`_cache_get` 只在整个请求开头查一次），故「已发出首帧
            # 则正常走上游」这条边界由构造保证。
            for event in cached_events:
                for frame in state.translator.translate(event):
                    state.mark_first_byte()
                    emitted = True
                    yield frame
            for frame in state.translator.finish():
                emitted = True
                yield frame
            self._record_cache_hit(target, state=state)
            return
        # 本次尝试产出的可缓存事件：只有**成功收尾**才写回（工具调用 / 流内
        # 错误由 `is_cacheable` 拦掉）。
        recorded_events: list[Event] = []

        # 排队重开（F3）：上游回「排队中 + retryAfterSeconds」时，等它点名的
        # 秒数后在**原号**上重开，不冷却、不换号、不占轮换预算。
        # `pinned` 是被点名的凭证（下一轮跳过 `_pick` 直接用），
        # `queued_wait` 是本轮要等的秒数（等完 `continue`）。
        queue_rounds = 0
        pinned: tuple[str, dict[str, Any]] | None = None
        # 推理档位降级（默认从不触发）：只有上游明确拒绝该档位时才降一档，
        # 原号重试一次；`effort_cap` 覆盖后续轮次的出站档位。
        effort_cap: str | None = None
        effort_retried = False
        # 内容拒绝（可识别的上游内容/渠道风控）：不换号、不冷却、不转回退
        # 模型；本项直接收尾。真正记账/冻结命中在 `_record_content_rejection`。
        content_rejected = False

        def terminal(message: str, code: str) -> bytes:
            """终帧：本项未出帧时抛信号让外层试下一链项；已出帧则写错误帧收尾。"""
            if not emitted:
                raise _ModelExhausted(message, code)
            return state.translator.error_frame(message, code)

        while True:
            if pinned is not None:
                # 排队重开：复用被点名的凭证，不走 `_pick`（否则可能选到别的号，
                # 排队语义就丢了）。凭证可能已被并发删除，删了就退回正常选号。
                # **不计入 attempts**：排队不是一次「换号尝试」，吃掉轮换预算
                # 会让三次排队就把整个请求打成 503。
                credential_id, credential_data = pinned
                pinned = None
                if self._safe_credential_data(credential_id) is None:
                    continue
                provider_id = self._deps.credentials.provider_of(credential_id)
                state.provider, state.credential_id = provider_id or "-", credential_id
            else:
                pick = await self._pick(target, tried, state.affinity_id)
                if pick is None:
                    # 走到这里 emitted 必为 False：已出帧的路径在上面 `if emitted or
                    # not should_rotate` 就 return 了，所以 `terminal()` 在这里**必定**
                    # 抛 `_ModelExhausted`（交给回退链下一项）。直接抛，不留永远
                    # 走不到的 `yield`+`return`。
                    if last_kind in REJECT_KINDS:
                        # 所有候选上游都拒绝了该模型 / 这次请求形态：400 语义而非 503
                        raise _ModelExhausted(
                            _reject_message(target.model, last_error,
                                            self._suggestions(target.model)),
                            "invalid_request")
                    if not attributed:
                        self._deps.record(
                            username=state.username,
                            provider=self._attribution_provider(target, state.provider),
                            credential_id=state.credential_id, model=target.model, ok=False,
                            error_type=self._exhaust_error_type(
                                target, last_kind, last_error),
                            latency_ms=_elapsed_ms(state.started))
                    hint = self._pool_hint(target, tried)
                    if hint:
                        logger.warning("选不到号 %s：%s", target.model, hint)
                    raise _ModelExhausted(
                        _with_pool_hint(self._unavailable_text(target, last_error), hint),
                        "no_healthy_credential")
                credential_id, credential_data = pick
                provider_id = self._deps.credentials.provider_of(credential_id)
                state.provider, state.credential_id = provider_id or "-", credential_id
                tried.add(credential_id)
                attempts += 1
                _note_upstream_attempts(attempts)
            await self._wait_model_rate(provider_id, target.model)
            # 按实际服务渠道压缩（未启用/未知窗口/未超限时原样返回）：窗口
            # 取该渠道自己的上限，不再被更小窗口的兄弟渠道拖累误裁
            payload = self._compress_payload(request, provider_id, target.model)
            payload = self._with_stream_usage(payload, provider_id, True)
            # 档位映射放在选号之后：目标档位依赖**实际服务渠道**（同名模型
            # 跨渠道接受的档位不同）。返回值可能是新 dict，不改 `request.raw`
            payload = self._map_effort(provider_id, payload)
            payload = self._clamp_effort(payload, effort_cap)
            payload, restore_table = self._redact_payload(payload, provider_id)
            # 坏 pattern 会让上游把整个 tools 数组否掉（全渠道失败）：最后一刻
            # 丢掉该字段，放在诊断之前才反映上游真正看到的体
            payload = sanitize_tool_patterns(payload, channel=provider_id or "-")
            # 客户端侧提示键（store / prompt_cache_retention）上游不认，出站前剥掉
            payload = strip_client_hint_fields(payload, channel=provider_id or "-")
            # 空闲超时的 `model|effort` 键取**实际出站档位**（渠道 map 改写 + 渠道
            # 默认档补全），不是客户端原始值——否则运维照日志里的实际档位配键
            # 会静默不命中。见 `_outbound_effort`。
            outbound_effort = self._outbound_effort(provider_id, payload)
            # 图片 mime 白名单（CodeBuddy 11133）：上游不收的格式在出站前拦下，
            # 直接 400 说清，不发一次必被拒的请求、也不污染凭证健康度。
            image_error = self._unsupported_image_error(payload, provider_id)
            if image_error is not None:
                # 未出帧：抛信号交外层，出口据此把这次请求改判 400
                # （`_ModelExhausted` 的 code 就是对外错误码）。
                raise _ModelExhausted(str(image_error), "invalid_request")
            # 前缀诊断报告压缩后的载荷（见 _debug_prefix）：压缩每轮裁一条
            # 就会让上游只能命中 system 段，这里记录的就是上游实际看到的前缀
            self._debug_prefix(credential_id, provider_id, target.model, payload)
            # 记下本次出站载荷的输入估算（成功/断开/失败行带出，供 usage 校准）
            state.input_estimate = _payload_input_estimate(payload)
            # 显式持有迭代器并在 finally 里关闭：下面两处 `break`（流内错误）
            # 只跳出 `async for`，不会关闭上游 async generator，provider 的
            # 节流名额归还（pacer.release 在其 finally 里）会推迟到 GC。
            # 轮换重试每次都要重新 wait_turn，泄漏累积到 max_concurrency 后
            # 新请求永久阻塞——「用了三次就限制」。见 aclose_stream 注释。
            source = self._stream_source(
                provider_id, credential_data, payload, target.model,
                credential_id)
            if restore_table is not None:
                source = privacy.restore_stream(source, restore_table)
            iterator = source.__aiter__()
            # 在途登记放在创建迭代器之后、`try` 之前：选号到此全同步，不会与
            # 并发请求交错超额；释放统一走下面的 finally，覆盖成功/轮换/断开。
            self._lease(credential_id)
            reader = _TimedReader(iterator)
            state.deadline = None
            # 终态标记按尝试重置：上一次尝试的 FINISH 不能替这一次背书
            state.saw_finish = False
            state.finish_reason = None
            state.saw_output = False
            broke_out = False
            empty_final = False
            queued_wait: float | None = None
            reopen_pending = False
            reopen_blocked = False
            # 覆盖表解析提前到事件循环外：同一请求内 model / effort 与覆盖表
            # 都不会变，循环内直接复用解析结果（COD-286）。effort 用上面算好的
            # **实际出站档位**（COD-287），不是客户端原始 reasoning_effort。
            # 出帧态的生效 idle 窗口提前算好：覆盖表解析只此一次，循环内零
            # json.loads（COD-286）；首事件窗口在 `_next_event` 里照旧现读。
            idle_windows = self._idle_windows(target.model, outbound_effort)
            try:
                while True:
                    event = await self._next_event(
                        reader, state, emitted, model=target.model,
                        effort=outbound_effort, idle=idle_windows[1])
                    if event is None:
                        break                       # 上游正常结束
                    if hide_reasoning and event.kind is EventKind.REASONING:
                        # 出站剥离思考：上游仍照常生成，只是不交给客户端
                        continue
                    if event.model and state.observed_model is None:
                        state.observed_model = event.model
                        self._check_model_substitution(
                            target.model, event.model, provider_id, credential_id)
                    if event.kind is EventKind.ERROR:
                        if _event_content_rejection(event):
                            # 内容拒绝：不换号、不冷却、不占轮换预算；记账在
                            # `_record_content_rejection`（冻结命中 + usage 行）。
                            rejection = UpstreamStreamError(event)
                            self._record_content_rejection(
                                username=state.username, provider_id=provider_id,
                                credential_id=credential_id, model=target.model,
                                started=state.started, error=rejection,
                                usage=state.translator.usage,
                                ttfb_ms=state.ttfb_ms())
                            last_error = ContentRejected(
                                "upstream rejected the request content "
                                f"({_content_rejection_reason(rejection)})")
                            content_rejected = True
                            broke_out = True
                            break
                        kind = await self._credit_if_exhausted(
                            _event_kind(event), credential_id, provider_id)
                        if kind is ErrKind.QUEUE:
                            # 排队：上游点名「等 N 秒再来」。未出帧时在原号上
                            # 重开（pin 原号），但把这段时间记成凭证冷却，避免
                            # 同渠道其它请求反复选中它撞上游；已出帧则无法
                            # 重开（半截输出不可回滚），按 SOFT 收尾。
                            plan = self._plan_queue_restart(
                                event.retry_after_seconds, emitted=emitted,
                                rounds=queue_rounds, attempts=attempts,
                                provider_id=provider_id, credential_id=credential_id,
                                credential_data=credential_data)
                            if plan is not None:
                                queue_rounds = plan.rounds
                                attempts = plan.attempts
                                pinned = plan.pinned
                                queued_wait = plan.wait
                                self._note_queue_wait(
                                    credential_id, provider_id, target.model,
                                    plan.wait, username=state.username,
                                    started=state.started)
                                broke_out = True
                                break
                            # 排队轮次耗尽/已出帧：按原逻辑降级 SOFT，不触发首字前
                            # 同号重开（否则排队分支优先级被重开抢走，多打一次上游）。
                            kind = ErrKind.SOFT
                            reopen_blocked = True
                        if kind in REJECT_KINDS:
                            # 推理档位被拒：原号降一档重试一次（不换号、不冷却）。
                            # 上游拒绝的是档位而不是凭证或模型，换号再撞只会
                            # 让同一条请求在多个号上各失败一次。
                            lower = (None if emitted else self._downgrade_effort(
                                payload, event.error_message, effort_retried))
                            if lower is not None:
                                logger.warning(
                                    "上游 %s 不认推理档位 %s（凭证 %s）→ 降到 %s 原号重试",
                                    provider_id, payload.get("reasoning_effort"),
                                    credential_id, lower)
                                effort_cap, effort_retried = lower, True
                                pinned = (credential_id, credential_data)
                                broke_out = True
                                break
                            # 流内 4001 等参数/模型错误：换凭证没用，
                            # 跳过该上游继续试其他上游；全部拒绝才以 400 结束
                            logger.warning(
                                "上游 %s 流内拒绝模型 %s（凭证 %s 跳过）: code=%s %s",
                                provider_id, target.model, credential_id,
                                event.error_code, event.error_message)
                            self._record_invalid(state.username, provider_id, credential_id,
                                                 target.model, state.started, event, kind)
                            last_error = UpstreamStreamError(event)
                            last_kind = kind
                            self._skip_provider(provider_id, tried)
                            broke_out = True
                            break
                        routing = _route_kind(
                            kind, executor=self, provider_id=provider_id,
                            credential_id=credential_id, model=target.model,
                            error=event, username=state.username,
                            started=state.started, attributed=attributed,
                            tried=tried)
                        if routing is not None:
                            # RESTRICTED / ENDPOINT：跳过整个渠道（见 _route_kind）
                            attributed = routing.attributed
                            last_error = routing.last_error
                            last_kind = routing.last_kind
                            broke_out = True
                            break
                        wrapped_stream_error = UpstreamStreamError(event)
                        if (not reopen_blocked and _can_reopen_same_account(
                                wrapped_stream_error, kind, emitted, state)):
                            state.reopen_retried = True
                            reopen_pending = True
                            logger.warning(
                                "上游 %s 首字前错误（凭证 %s，kind=%s）"
                                "——同号重开一次（保前缀缓存）",
                                provider_id, credential_id, kind)
                            pinned = (credential_id, credential_data)
                            last_error, last_kind = wrapped_stream_error, kind
                            broke_out = True
                            break
                        logger.warning(
                            "上游 %s 流内错误（凭证 %s，kind=%s）: code=%s %s",
                            provider_id, credential_id, kind,
                            event.error_code, event.error_message)
                        attributed = self._note_upstream_error(
                            credential_id, kind, provider_id, target.model,
                            wrapped_stream_error,
                            username=state.username, started=state.started) or attributed
                        last_error = wrapped_stream_error
                        broke_out = True
                        break
                    if event.kind is EventKind.FINISH:
                        state.saw_finish = True
                        state.finish_reason = event.finish_reason
                    if event.kind is EventKind.CONTENT and event.content:
                        state.content_chars += len(event.content)
                    if _empty_output(event):
                        state.saw_output = True
                    # 「收下请求却零输出」：上游走到终态但没有任何正文 / 思考 /
                    # 工具调用 / 用量。此前会落成 `ok=True`（健康度不降、成功率
                    # 虚高），客户端只看到空回复。
                    #
                    # **必须在把 FINISH 交给 translator 之前判**：重试时不能把
                    # 这次尝试的 FINISH 留给 translator（否则会记录挂起的收尾
                    # 状态，重试后的响应可能混入上一次的终态语义）。这里不罚号
                    # （不是账号的错）、不换号（同号重试才能判断是不是偶发），
                    # 每个链项重试一次；仍空则按失败留痕 `empty_output`（受控统计
                    # 类型，零冷却）。
                    if (event.kind is EventKind.FINISH and not state.saw_output
                            and not state.empty_retried):
                        state.empty_retried = True
                        logger.warning(
                            "上游 %s 收下请求但零输出（凭证 %s，模型 %s）"
                            "——同号重试一次", provider_id, credential_id,
                            target.model)
                        # 必须钉住原号：`tried` 已含它，直接 continue 会让
                        # `_pick` 排除掉唯一候选，把「重试一次」错判成整池耗尽。
                        pinned = (credential_id, credential_data)
                        broke_out = True
                        break
                    if (event.kind is EventKind.FINISH and not state.saw_output
                            and state.empty_retried):
                        # 重试一次后仍零输出：上游「收下请求却不出内容」。
                        # 仍然要把终态帧写给客户端（否则它会挂住等 [DONE]），
                        # 但按失败留痕、零冷却（见 `_record_empty_output`）。
                        logger.warning(
                            "上游 %s 重试后仍零输出（凭证 %s，模型 %s）"
                            "——按失败记账，不冷却凭证",
                            provider_id, credential_id, target.model)
                        empty_final = True
                    # 收集可缓存事件：剥思考已在循环顶部 `continue`，能到这里
                    # 的事件就是客户端实际收到的内容（缓存重放必须与真实响应
                    # 同口径，否则开关切换后命中会把隐藏的 reasoning 吐出来）。
                    recorded_events.append(event)
                    for frame in state.translator.translate(event):
                        state.mark_first_byte()
                        emitted = True
                        yield frame
                if not broke_out:
                    self._deps.credentials.save_success(
                        credential_id, model=self._model_scope(provider_id, target.model))
                    self._confirm_probe(credential_id)
                    self._remember(request, state.username, credential_id,
                                   keep_existing=last_kind in STICKY_KEEP_KINDS)
                    if empty_final:
                        self._record_empty_output(
                            target, state, provider_id, credential_id)
                        # FINISH 现在只记录挂起原因、不立即成帧，仍必须走 finish()
                        # 给客户端补终态帧，否则会挂住等 [DONE]。
                        for frame in state.translator.finish():
                            emitted = True
                            yield frame
                        return
                    truncated = not state.saw_finish
                    abnormal_finish = _abnormal_finish_reason(state.finish_reason)
                    if truncated:
                        # 连接正常结束但没走到终态事件：响应不完整，但上游没报错，
                        # 凭证照常算健康（不冷却、不换号），只在统计里留痕。
                        logger.warning(
                            "上游 %s 流未走到终态即结束（凭证 %s，模型 %s）"
                            "——按截断记账，不冷却凭证",
                            provider_id, credential_id, target.model)
                    elif abnormal_finish:
                        # 异常 finish_reason：按失败记账，零冷却（成本 S）。
                        # 不冷却凭证、不换号，只让统计反映真实异常结束。
                        logger.warning(
                            "上游 %s 以异常 finish_reason=%s 结束（凭证 %s，模型 %s）"
                            "——按失败记账，不冷却凭证",
                            provider_id, state.finish_reason, credential_id, target.model)
                    self._record_success(target, state, provider_id, credential_id,
                                         truncated=truncated)
                    # 缓存写回：只存完整成功响应（截断/异常结束不缓存）。
                    if not truncated and not abnormal_finish:
                        self._cache_put(cache_key_value, recorded_events)
                    if truncated:
                        # 截断不能补 finish()（会伪造 stop/length 让客户端误以为
                        # 回答完整）；按出口协议补一帧 error 收尾（COD-316）。
                        emitted = True
                        yield state.translator.error_frame(
                            "upstream stream ended before terminal event "
                            "(truncated)", "truncated_stream")
                        return
                    for frame in state.translator.finish():
                        emitted = True
                        yield frame
                    return
            except Exception as error:  # noqa: BLE001 - 统一转为冷却或上抛
                if isinstance(error, InvalidRequest):
                    # 渠道出站组装阶段的本地请求校验（如 CodeArts 图片超限）：
                    # 未发上游、不冷却，直接以原可行动文案 400 收尾。
                    raise _ModelExhausted(str(error), "invalid_request") from None
                reason = _content_rejection_reason(error)
                if reason is not None:
                    # 内容拒绝：不进入任何冷却/换号分支（见 `_record_content_rejection`）。
                    self._record_content_rejection(
                        username=state.username, provider_id=provider_id,
                        credential_id=credential_id, model=target.model,
                        started=state.started, error=error,
                        usage=state.translator.usage, ttfb_ms=state.ttfb_ms())
                    last_error = ContentRejected(
                        f"upstream rejected the request content ({reason})")
                    content_rejected = True
                else:
                    kind = await self._credit_if_exhausted(
                        _classify(error), credential_id, provider_id,
                        error=error)
                    if kind is None:
                        # 未归类的逃逸异常：`stream_guarded` 会把它兜成 500
                        # internal_error。必须先留一行明细（已出帧时上游可能已真实
                        # 计费）再原样上抛——不冷却凭证（无从判断是谁的问题）。
                        # 已由 DEAD/RESTRICTED 尝试行覆盖本请求且未出帧时不重复
                        # 记账，避免 `requests` 虚高（与下面收尾行同一口径）。
                        if emitted or not attributed:
                            self._record_unclassified_failure(
                                username=state.username, provider_id=provider_id,
                                credential_id=credential_id, model=target.model,
                                started=state.started, error=error, state=state)
                        raise
                    if kind is ErrKind.QUEUE:
                        # 排队也可能以 HTTP 403 + 排队 body 的形式抛出（见
                        # qoder.events.classify_status）：同样在原号上等后重开，
                        # 并在等待期内把凭证记成短冷却，避免并发请求继续撞。
                        plan = self._plan_queue_restart(
                            getattr(error, "retry_after_seconds", None),
                            emitted=emitted, rounds=queue_rounds, attempts=attempts,
                            provider_id=provider_id, credential_id=credential_id,
                            credential_data=credential_data)
                        if plan is not None:
                            queue_rounds = plan.rounds
                            attempts = plan.attempts
                            pinned = plan.pinned
                            queued_wait = plan.wait
                            self._note_queue_wait(
                                credential_id, provider_id, target.model,
                                plan.wait, username=state.username,
                                started=state.started)
                        else:
                            kind = ErrKind.SOFT
                            logger.warning("上游 %s 排队但无法重开（凭证 %s）: %s",
                                           provider_id, credential_id, _error_detail(error))
                            self._note_upstream_error(credential_id, kind, provider_id,
                                                      target.model, error,
                                                      username=state.username,
                                                      started=state.started)
                            last_error, last_kind = error, kind
                    elif kind in REJECT_KINDS:
                        # 请求无效（如该上游不认识模型 / 模型不支持该请求形态）：
                        # 不冷却凭证，跳过该上游继续试其他上游；全部拒绝才以 400 结束
                        # 推理档位被拒：原号降一档重试一次（HTTP 400 形态，
                        # 与流内 error 事件同一套语义）
                        lower = (None if emitted else self._downgrade_effort(
                            payload, _error_detail(error), effort_retried))
                        if lower is not None:
                            logger.warning(
                                "上游 %s 不认推理档位 %s（凭证 %s）→ 降到 %s 原号重试",
                                provider_id, payload.get("reasoning_effort"),
                                credential_id, lower)
                            effort_cap, effort_retried = lower, True
                            pinned = (credential_id, credential_data)
                            continue
                        logger.warning("上游 %s 拒绝模型 %s（凭证 %s 跳过）: %s",
                                       provider_id, target.model, credential_id,
                                       _error_detail(error))
                        self._record_invalid(state.username, provider_id, credential_id,
                                             target.model, state.started, error, kind)
                        last_error, last_kind = error, kind
                        self._skip_provider(provider_id, tried)
                    elif (routing := _route_kind(
                            kind, executor=self, provider_id=provider_id,
                            credential_id=credential_id, model=target.model,
                            error=error, username=state.username,
                            started=state.started, attributed=attributed,
                            tried=tried)) is not None:
                        # RESTRICTED / ENDPOINT：跳过整个渠道（见 _route_kind）
                        attributed = routing.attributed
                        last_error, last_kind = routing.last_error, routing.last_kind
                    elif _can_reopen_same_account(error, kind, emitted, state):
                        # 首字前链路瞬态：先在**同一凭证**上重开一次（保前缀缓存）。
                        # 不冷却、不换号、不记失败明细；仍失败才落回下面的常规
                        # 冷却+换号路径（reopen_retried 已置位，不会再重复）。
                        state.reopen_retried = True
                        reopen_pending = True
                        logger.warning(
                            "上游 %s 首字前错误（凭证 %s，kind=%s）"
                            "——同号重开一次（保前缀缓存）",
                            provider_id, credential_id, kind)
                        pinned = (credential_id, credential_data)
                        last_error, last_kind = error, kind
                    else:
                        logger.warning("上游 %s 错误（凭证 %s，kind=%s）: %s",
                                       provider_id, credential_id, kind,
                                       _error_detail(error))
                        attributed = self._note_upstream_error(
                            credential_id, kind, provider_id, target.model,
                            error, username=state.username,
                            started=state.started) or attributed
                        last_error, last_kind = error, kind
            finally:
                # break / 异常 / 客户端断开都走到这里：先清掉在途的取帧任务
                # （超时后它可能还在等上游），再关闭上游流归还节流名额。
                # 顺序不能反：生成器正在被 anext 驱动时 aclose 会抛
                # "asynchronous generator is already running"。
                await reader.aclose()
                await aclose_stream(iterator)
                self._release(credential_id)
            if content_rejected:
                # 已出帧：只能以错误帧收尾；未出帧：抛给外层 `stream()` 由它
                # 用同一 translator 写首帧（不换号、不转回退模型）。
                message = str(last_error)
                if emitted:
                    yield state.translator.error_frame(message, "invalid_request")
                    return
                raise ContentRejected(message)
            if reopen_pending:
                # 已释放租约并关闭上游流；回到 while 顶部用 pinned 在当前
                # 凭证上重开，target 保持不变（不换模型），deadline 在重建
                # reader 时清空（首事件超时重新计时）。
                continue
            if queued_wait is not None:
                # 在租约与上游流都释放**之后**才等：等待期间不占并发名额，
                # 也不让上游连接白挂着。等完回到 while 顶部用 `pinned` 重开。
                await asyncio.sleep(queued_wait)
                continue
            if not self._deps.scheduler.should_rotate(attempts) or emitted:
                if last_kind in REJECT_KINDS:
                    # 流已开始（200 已发出），以 invalid_request 错误帧结束
                    yield terminal(
                        _reject_message(target.model, last_error,
                                        self._suggestions(target.model)),
                        "invalid_request")
                    return
                # 已出帧后收尾：上游可能已生成内容（真实计费），按已知用量记账，
                # 否则这次尝试的 token 全部漏记（与断开路径同一理由）。
                # 未出帧且 DEAD 已落尝试行时不再落收尾行：一次请求两行会让
                # usage_hourly.requests 虚高、成功率虚低，按 Key 计的日请求
                # 额度被扣两次（与 _complete 的 should_rotate 分支同一口径）。
                if emitted or not attributed:
                    usage = state.translator.usage
                    self._deps.record(
                        username=state.username, provider=provider_id,
                        credential_id=credential_id, model=target.model, ok=False,
                        error_type=_stream_error_type(
                            last_error,
                            quota_exhausted=self._quota_exhausted(
                                credential_id, provider_id)),
                        **_usage_fields(usage),
                        latency_ms=_elapsed_ms(state.started))
                if isinstance(last_error, _StreamTimeout):
                    # 空闲超时（已出帧）：半截输出不可回滚，不换号，直接以错误帧
                    # 收尾；对外文案带上受控标识（A1 验收口径）
                    yield state.translator.error_frame(
                        _unavailable_message(last_error), "no_healthy_credential")
                    return
                yield terminal(self._unavailable_text(target, last_error),
                               "no_healthy_credential")
                return

    def _idle_windows(self, model: str | None,
                      effort: str | None) -> tuple[float, float]:
        """提前算好两态（未出帧 / 已出帧）的生效窗口：`(first, idle)`。

        未出帧用 `first_event_timeout_seconds`；已出帧用覆盖表命中值（
        `model|effort` → `model`）否则回落全局 `stream_idle_timeout_seconds`。
        覆盖表在这里解析一次，`_next_event` 循环内不再解析（COD-286）。
        """
        first = float(live(self._deps.first_event_timeout_seconds)() or 0)
        idle = float(live(self._deps.stream_idle_timeout_seconds)() or 0)
        overrides = live(self._deps.model_idle_timeout_overrides)() or {}
        if overrides:
            from .idle_timeout import resolve_idle_timeout

            idle = float(resolve_idle_timeout(overrides, model, effort, idle))
        return first, idle

    async def _next_event(self, reader: _TimedReader, state: _StreamState,
                          emitted: bool, model: str | None = None,
                          effort: str | None = None,
                          idle: float | None = None) -> Event | None:
        """取下一个上游事件，按出帧状态施加首事件/空闲超时（A1）。

        返回 None 表示上游流正常结束；超时抛 `_StreamTimeout`，由外层
        `_stream_loop` 统一按 SOFT 冷却（未出帧 → 换号；已出帧 → 错误帧收尾）。

        计时口径：

        - 未出帧 → `first_event_timeout_seconds`；已出帧 → `stream_idle_timeout_seconds`
        - **只有数据事件重置计时**：注释帧在更外层（`with_keepalive`）且不经过
          这里，空事件（无内容/无工具调用/无 usage/finish）直接 continue 重取，
          都不刷新 deadline——否则一个只会发心跳或空 delta 的上游永远不超时。
        - ≤0 关闭对应计时（行为与历史版本一致）。

        截止时刻存进 `state`：跨尝试保留（换号后重新计时的语义是「新尝试
        重新计首事件」，故每次进入新凭证时由 `_stream_loop` 重置）。
        """
        first = float(live(self._deps.first_event_timeout_seconds)() or 0)
        resolved_idle = idle
        if resolved_idle is None:
            # 直接调用（未走 `_stream_loop` 提前解析）时的兜底：现算一次。
            resolved_idle = self._idle_windows(model, effort)[1]
        timeout = resolved_idle if emitted else first
        phase = "idle" if emitted else "first_event"
        remaining = None
        if timeout > 0:
            deadline = state.deadline
            now = self._clock()
            if deadline is None:
                deadline = now + timeout
                state.deadline = deadline
            # 可能为负（时钟跳过窗口，如进程被挂起）：负超时让等待立刻返回
            # 「未完成」，等价于「窗口已耗尽」，不必单独判一次
            remaining = deadline - now
        try:
            event = await reader.next(remaining)
        except StopAsyncIteration:
            return None
        except TimeoutError:
            raise _StreamTimeout(timeout, phase) from None
        if _is_data_event(event):
            state.deadline = None
        return event

    def _with_stream_usage(self, payload: dict[str, Any], provider_id: str | None,
                           stream: bool) -> dict[str, Any]:
        """OpenAI 兼容出口补 `stream_options.include_usage=true`（热更可关）。

        统一在引擎出口做（而不是各 provider 各写一遍）：新渠道只声明
        `openai_stream_body`，就不会再漏注入。四条纪律：

        * 只对流式请求补：`stream=false` 走聚合，上游不认该字段，补了等于给
          本来逐字节一致的载荷多一个键；
        * 只对声明了 OpenAI 形状的渠道补：Anthropic / Gemini / 私有信封会静默
          丢弃未知字段，补了拿不到 usage 只是徒增差异；已自行注入的渠道
          （codebuddy）不声明，避免重复改写；
        * `setdefault` 语义：客户端显式给了 `include_usage`（含 false）就不动
          它——补缺省值不等于替客户端做主；
        * 返回副本：`request.raw` 同时是会话粘性指纹与续写的输入，不能就地改。
        """
        provider = self._deps.providers.get(provider_id or "")
        if not stream or provider is None:
            return payload
        if not carries_openai_stream_options(provider):
            return payload
        if not bool(live(self._deps.stream_usage_include)()):
            return payload
        options = payload.get("stream_options")
        if options is not None and not isinstance(options, dict):
            # 坏形状交给上游裁决：本层只补缺省值，不把畸形体改写成合法体
            return payload
        if isinstance(options, dict) and "include_usage" in options:
            return payload
        updated = dict(payload)
        updated["stream_options"] = {**(options or {}), "include_usage": True}
        return updated

    def _compress_payload(self, request: ChatRequest, provider_id: str | None,
                          model: str) -> dict[str, Any]:
        """按实际服务渠道压缩请求体；未装配 / 未启用 / 未知窗口时原样返回。

        放在选号之后（而不是 API 入口）是为了用**该渠道自己的**输入上限：
        同名模型跨渠道窗口不同（180K vs 1M），路由前只能取 min，会把大窗口
        渠道的会话误裁到前缀不稳定、击穿上游前缀缓存。读 `request.raw` 原文
        而非上一轮压缩结果：换号/回退可能落到不同窗口的渠道，必须每轮从
        原文重压（实现契约禁止原地修改，见 ExecutorDeps.context_compress）。
        """
        if self._deps.context_compress is None:
            return request.raw
        return self._deps.context_compress(provider_id or "-", model, request.raw)

    def _unsupported_image_error(self, payload: dict[str, Any],
                                 provider_id: str | None) -> InvalidRequest | None:
        """出站前拦掉渠道不收的图片格式（`InvalidRequest` → 400）。

        上游 CodeBuddy 的 11133「带图/带 tools 的请求形态被拒」实测与图片格式
        强相关（`misakano7545/workbuddy2api-panel` 先试 tiff→png 转码、实测后
        revert）。转码不做，改成**在发请求之前**按渠道声明的白名单拦下：发出去
        只会换回一次请求级拒绝 + 一次换号，多打一次上游、多一条失败统计，客户端
        拿到的仍是 400——但错误信息说得清「支持哪几种」。

        白名单由渠道声明（`provider.image_mime_whitelist`，缺省不拦），避免
        executor 写死一份渠道私有协议细节。只认 `data:` URL 的 mime：裸链接的
        格式本地不可知，交上游裁决。**遍历全部图片**：多图混合载荷（png 在前、
        tiff 在后）只校验首张就会整体放行，等于没拦。
        """
        provider = self._deps.providers.get(provider_id) if provider_id else None
        allowed = getattr(provider, "image_mime_whitelist", None)
        if not allowed:
            return None
        mimes = _image_mimes(payload)
        bad = next((m for m in mimes if m not in allowed), None)
        if bad is None:
            return None
        return InvalidRequest(
            f"unsupported image format {bad!r}: this upstream only accepts "
            f"{', '.join(sorted(allowed))}")

    def _redact_payload(self, payload: dict[str, Any],
                        provider_id: str | None
                        ) -> tuple[dict[str, Any], privacy.PlaceholderTable | None]:
        """出站隐私脱敏（默认关）：返回 (副本, 还原映射表或 None)，不改原文。

        放在压缩/档位映射之后：这两步都可能换掉 dict 引用；脱敏必须作用于
        **最终要发出去的那份**。`request.raw` 是会话粘性指纹与续写的输入，
        改它会静默改变选号与续写行为。占位符往返开启时返回请求级映射表，
        响应侧据此还原；映射表不落盘、不进日志。

        命中数只进 debug 日志：每个请求一行 info 会把日志刷满，而无命中时
        连 debug 都不打（零开销是默认关的一部分）。
        """
        if self._deps.privacy_rules is None:
            return payload, None
        raw_rules = live(self._deps.privacy_rules)()
        if not raw_rules:
            return payload, None
        table = privacy.PlaceholderTable() if self._privacy_roundtrip() else None
        redacted, hits = privacy.redact_payload(payload, raw_rules, table=table)
        if hits:
            logger.debug("出站隐私脱敏 %d 处（上游 %s）", hits, provider_id)
        return redacted, table

    def _privacy_roundtrip(self) -> bool:
        """占位符往返开关（热更，默认关）。"""
        return bool(live(self._deps.privacy_placeholder_roundtrip)())

    def _debug_prefix(self, credential_id: str, provider_id: str | None,
                      model: str, payload: dict[str, Any]) -> None:
        """前缀缓存诊断（默认关）：未装配时零开销，装配后由闭包现读热更开关。

        报告**压缩后**、即将发往上游的那份载荷——诊断要回答的是「上游看到了
        什么前缀」，而不是客户端发了什么。
        """
        if self._deps.prefix_debug is None:
            return
        self._deps.prefix_debug(credential_id, provider_id or "-", model, payload)

    def _thinking_disabled(self) -> bool:
        """出站是否剥离思考内容（热更）。未装配 / 标量 False 时即关闭。"""
        return bool(live(self._deps.force_disable_thinking)())

    def _map_effort(self, provider_id: str | None,
                    payload: dict[str, Any]) -> dict[str, Any]:
        """按实际服务渠道改写客户端显式给的 `reasoning_effort`。

        只动客户端**显式**给的值：渠道各自的 `setdefault` 补默认档发生在
        provider 侧、晚于这里，故不受影响（见 ExecutorDeps.reasoning_effort_map）。
        需要改写时返回**新 dict**——`payload` 可能正是 `request.raw`，原地改会
        污染会话粘性指纹、也会把改写泄漏到下一轮轮换。
        """
        if self._deps.reasoning_effort_map is None:
            return payload
        raw = live(self._deps.reasoning_effort_map)()
        if not raw:
            return payload
        effort = payload.get("reasoning_effort")
        if not isinstance(effort, str) or not effort:
            return payload
        mapped = map_effort(parse_effort_map(str(raw)), provider_id, effort)
        if mapped == effort:
            return payload
        updated = dict(payload)
        if mapped is None:
            updated.pop("reasoning_effort", None)
        else:
            updated["reasoning_effort"] = mapped
        return updated

    def _outbound_effort(self, provider_id: str | None,
                         payload: dict[str, Any]) -> str | None:
        """出站**实际**档位：渠道 map 改写后的值，缺省用渠道声明的默认档。

        与 provider 侧 `setdefault` 同口径：客户端显式值优先，未给时才取
        `default_reasoning_effort`（只读声明，不改载荷——请求体构造仍在
        provider 内部）。两者都没有 → None：不参与 `model|effort` 键匹配，
        回落 `model` 键与全局空闲超时。
        """
        effort = payload.get("reasoning_effort")
        if isinstance(effort, str) and effort.strip():
            return effort
        provider = self._deps.providers.get(provider_id or "")
        default = getattr(provider, "default_reasoning_effort", None)
        return default if isinstance(default, str) and default.strip() else None

    def _check_model_substitution(self, requested: str, observed: str,
                                  provider_id: str, credential_id: str) -> None:
        """上游自报模型 ≠ 请求模型：只告警（不改响应、不冷却、不写 error_type）。

        与 `_check_usage_consistency` 同口径：这是观测信号，不是确定失败。
        乱写失败归因会让成功率虚低，告警日志足够定位。
        """
        if not _model_mismatch(requested, observed):
            return
        logger.warning(
            "上游 %s 返回模型 %s 与请求模型 %s 不一致（凭证 %s）"
            "——疑似静默替换，仅告警不改响应",
            provider_id, observed, requested, credential_id)

    def _clamp_effort(self, payload: dict[str, Any],
                      cap: str | None) -> dict[str, Any]:
        """把出站档位压到 `cap`（降级重试后的上限）；未设置时原样返回。"""
        if cap is None:
            return payload
        effort = payload.get("reasoning_effort")
        if not isinstance(effort, str) or not effort or effort == cap:
            return payload
        # 只可能由 `_downgrade_effort` 设值，cap 一定低于当时档位：
        # 直接覆盖，不做二次排序比较（未知档位不参与推断）。
        updated = dict(payload)
        updated["reasoning_effort"] = cap
        return updated

    def _downgrade_effort(self, payload: dict[str, Any], message: str | None,
                          already: bool) -> str | None:
        """上游拒收档位时给出降一档的目标；不该降（已降过 / 无档位 / 非档位错）→ None。"""
        if already:
            return None
        effort = payload.get("reasoning_effort")
        if not isinstance(effort, str) or not effort:
            return None
        if not is_effort_rejection(message):
            return None
        return downgrade_effort(effort)

    def _stream_source(self, provider_id: str, credential_data: dict[str, Any],
                       payload: dict[str, Any], model: str,
                       credential_id: str | None = None) -> AsyncIterator[Event]:
        """上游事件流入口；开启截断续写时包一层。

        续写在包装器内固定用同一凭证续发请求，因此凭证轮换/记账/统计
        逻辑完全不需要感知它——executor 只会看到一条更长的流。

        `credential_id` 写进 contextvar 供 provider 选出口代理（一号一出口）：
        换号重试时每次调用都会重设，不会沿用上一个凭证的出口。
        """
        set_credential_id(credential_id)
        # 渠道一并进上下文：日志由统一封装处读它落 `log_events.provider`，
        # 换号重试每次重设，故日志里的渠道就是**这一轮**实际服务的渠道。
        set_provider(provider_id)
        upstream_model = self._upstream_model(provider_id, model)
        stream = self._deps.providers[provider_id].stream_chat(
            credential_data, payload, upstream_model)
        # 续写上限可热更：0 表示关闭，每次请求读当前值
        max_continues = int(live(self._deps.max_auto_continues)())
        if max_continues <= 0:
            return stream
        return ContinuationStream(
            self._deps.providers[provider_id], credential_data, payload,
            upstream_model, max_continues=max_continues)

    def _record_success(self, target: ModelTarget, state: _StreamState,
                        provider_id: str, credential_id: str, *,
                        truncated: bool = False) -> None:
        state.recorded = True
        usage = state.translator.usage
        abnormal_finish = _abnormal_finish_reason(state.finish_reason)
        fields: dict[str, Any] = {}
        if truncated:
            # 只有截断/异常结束才带 error_type：正常成功保持「无该键」
            # （统计落库为 NULL），与历史上成功行的形状一致。
            fields["error_type"] = "truncated_stream"
        elif abnormal_finish:
            # 异常 finish_reason：复用受控枚举 upstream_error（影响面限于
            # 执行器记账，不动前端枚举），按失败落账。
            fields["error_type"] = "upstream_error"
        self._deps.record(
            username=state.username, provider=provider_id, credential_id=credential_id,
            model=target.model, ok=not (truncated or abnormal_finish),
            **fields,
            **_usage_fields(usage),
            input_tokens_estimate=state.input_estimate,
            ttfb_ms=state.ttfb_ms(), latency_ms=_elapsed_ms(state.started))
        self._check_usage_consistency(
            provider_id=provider_id, credential_id=credential_id, model=target.model,
            content_chars=state.content_chars,
            output_tokens=_usage_field(usage, "output_tokens"))

    def _record_empty_output(self, target: ModelTarget, state: _StreamState,
                             provider_id: str, credential_id: str) -> None:
        """「收下请求却零输出」记账：`ok=False` + `empty_output`，**零冷却**。

        与 `_record_success` 字段同款（上游可能已真实计费，token 照记），只把
        `ok` 翻成 False 并带上受控 `error_type`。刻意**不**调
        `credentials.save_error`：这不是账号故障（同号重试一次仍空，说明是
        上游对这类请求形态的处理问题），冷却它只会把健康号踢出池子。
        """
        state.recorded = True
        usage = state.translator.usage
        self._deps.record(
            username=state.username, provider=provider_id, credential_id=credential_id,
            model=target.model, ok=False, error_type="empty_output",
            **_usage_fields(usage),
            input_tokens_estimate=state.input_estimate,
            ttfb_ms=state.ttfb_ms(), latency_ms=_elapsed_ms(state.started))

    def _check_usage_consistency(self, *, provider_id: str, credential_id: str,
                                 model: str, content_chars: int,
                                 output_tokens: int | None) -> None:
        """成功请求的「用量 ↔ 正文体量」对账（只告警，不改响应）。

        **上游静默替换/截断**没有可靠的直接信号（中立事件层不带上游返回的
        `model`，各渠道的 SSE 字段也各不相同），但两条间接特征足够明显：

        - 正文很长却**一个输出 token 都没报**：上游把 usage 吞了，或只回了一
          小段就收尾（截断）；
        - 上报的 token 数远小于正文长度（> `USAGE_UNDERREPORT_RATIO` 字符/token）：
          正常中英文混合约 1–4 字符/token，超过 12 基本只能解释为「usage 被
          低估」或「响应被上游换成了更小的模型再截断」。

        刻意**不**写 `error_type`、不改响应、不冷却：这是观测信号，不是确定的
        失败（乱报会让归因面板和成功率失真）。正文 < `USAGE_MIN_CHARS` 时不判定
        ——短回复的 token/字符比噪声极大。
        """
        if content_chars < USAGE_MIN_CHARS:
            return
        if not output_tokens:
            logger.warning(
                "上游 %s 输出 %d 字符但未上报输出 token（凭证 %s，模型 %s）"
                "——疑似 usage 被吞或响应被截断",
                provider_id, content_chars, credential_id, model)
            return
        ratio = content_chars / output_tokens
        if ratio > USAGE_UNDERREPORT_RATIO:
            logger.warning(
                "上游 %s 输出 %d 字符仅上报 %d 输出 token（%.1f 字符/token，"
                "凭证 %s，模型 %s）——疑似 usage 低估或模型被静默替换",
                provider_id, content_chars, output_tokens, ratio,
                credential_id, model)

    def _record_disconnect(self, target: ModelTarget, state: _StreamState) -> None:
        """客户端断开：按已知用量记账，标记 client_disconnect。

        字段与 `_record_success` 同款（含 credit/credit_estimated）：断连时上游
        往往**已经真实计费**，只记 token 会让 `daily_credits` 护栏（按
        `SUM(credit)` 判定）系统性低估实扣——客户端频繁中断就能绕过限额。
        """
        state.recorded = True
        usage = state.translator.usage
        self._deps.record(
            username=state.username, provider=state.provider,
            credential_id=state.credential_id, model=target.model, ok=False,
            error_type="client_disconnect",
            **_usage_fields(usage),
            input_tokens_estimate=state.input_estimate,
            ttfb_ms=state.ttfb_ms(), latency_ms=_elapsed_ms(state.started))

    def _record_complete_disconnect(self, *, username: str, provider_id: str,
                                    credential_id: str, model: str,
                                    events: list[Event], started: float,
                                    first_event_at: float | None) -> None:
        """非流式客户端断开：与流式 `_record_disconnect` 同一口径记账。

        流式断开由生成器关闭/任务取消触发；非流式只能靠 `is_disconnected`
        探测。两种路径的落库口径必须一致（`ok=False` + `client_disconnect`
        + 已知用量），否则「客户端主动中断」在两边的成功率里各算一套。
        不调 `save_error`、不冷却凭证：断开的不是上游/账号的问题。
        """
        usage = _last_usage(events)
        self._deps.record(
            username=username, provider=provider_id,
            credential_id=credential_id, model=model, ok=False,
            error_type="client_disconnect",
            **_usage_fields(usage),
            ttfb_ms=(int((first_event_at - started) * 1000)
                     if first_event_at is not None else None),
            latency_ms=_elapsed_ms(started))

    async def complete(self, request: ChatRequest, *, username: str = "unknown",
                       provider_binding: str | None = None,
                       is_disconnected: Callable[[], Any] | None = None,
                       ) -> dict[str, Any]:
        """非流式：按兼容组回退链依次尝试，逐链项走完整的换号重试。

        回退只在**整条链**都用尽时以最后一个链项的 503/400 收尾；单链项内部
        的选号 / 冷却 / 轮换 / 会话粘性 / 统计全部沿用既有路径。

        `is_disconnected`：客户端连接探测（`Request.is_disconnected`）。非流式
        没有 SSE 的断开信号，聚合期间客户端早断只靠它发现；断开按与流式同一
        口径记 `client_disconnect`（能拿到多少用量记多少）且绝不冷却凭证。
        """
        target = self.resolve_target(request, provider_binding)
        chain = self._fallback_chain(target)
        self._ensure_access_allowed(chain, username)
        last_error: Exception | None = None
        for index, attempt in enumerate(chain):
            if index:
                # 本次请求用了 fallback 兼容组（响应头 X-Upstream-Degraded）
                _note_upstream_degraded()
            try:
                # 每个链项一个候选快照作用域：同链项内的选号 / 等待续上 / 成因
                # 拆解 / 归因复用同一份只读快照，不再逐次全表读库（P2-17）。
                with self._request_scope(attempt.model):
                    return await self._complete_model(
                        self._with_model(request, attempt.model), attempt, username,
                        is_disconnected=is_disconnected)
            except ContentRejected:
                # 内容拒绝不转回退模型：那等于换渠道重试同一份违规内容
                raise
            except (NoHealthyCredential, InvalidRequest) as error:
                last_error = error
        if last_error is None:  # pragma: no cover - 按构造不可达（链非空且必抛）
            raise NoHealthyCredential(self._unavailable_text(chain[0], None))
        raise last_error

    async def create_embeddings(self, request: ChatRequest, *,
                                provider_binding: str | None = None,
                                username: str = "unknown") -> dict[str, Any]:
        """`POST /v1/embeddings` 的非流式执行（单一模型，不走回退链）。

        与 `complete` 共用选号 / 冷却 / 轮换 / 统计（一次调用恰好一行），
        区别只在出站调用与候选范围：

        - 候选只含声明了 `supports_embeddings` 的渠道（`_embedding_providers`）：
          向量与对话是不同的上游接口，没实现它的渠道一律不当候选，避免「拿
          chat 端点打 embedding 模型」白打一轮并误伤凭证健康度；
        - 不参与对话粘性 / 精确响应缓存：embedding 请求不带会话，命中缓存会
          凭空造出一次没发生的上游调用；
        - 响应体原样返回（OpenAI 形状），用量取上游 `usage.prompt_tokens`，
          据此算成本；不落库输入文本与向量。

        错误口径与 chat 一致：所有上游都拒绝该模型 → 404 `model_not_found`，
        候选全在冷却 → 503。
        """
        try:
            target = self.resolve_target(request, provider_binding)
        except UnknownModelError as error:
            # `emb@nope` 这类「写了个不存在的渠道」：对调用方就是「没有这个
            # 模型」，与 `GET /v1/models/{id}` 同口径回 404，而不是 400。
            raise ModelNotFound(f"model not found: {request.model}") from error
        model = target.model
        self._require_known_model(model)
        providers = self._embedding_providers(target)
        if not providers:
            # 目录里认识这个模型，但没有任何候选渠道声明向量能力：对调用方就是
            # 「这个模型不能拿来做向量」——与 `GET /v1/models/{id}` 同口径回 404
            # `model_not_found`，否则同一个模型在两个出口给出两种答案，RAG 客户端
            # 的 SDK 只会把它当成请求体不合法（400）去改 body，永远修不好。
            raise ModelNotFound(
                f"model not found: {model} (not available for embeddings)")
        # 收窄到向量能力集后再走既有选号：`_select` 的 `_registered` 会与已注册
        # 渠道取交，故等价于「在支持向量的渠道里选号」，冷却 / 限额 / 在途判定
        # 全部复用，不另写一份。
        narrowed = replace(target, providers=providers)
        tried: set[str] = set()
        attempts = 0
        started = time.monotonic()
        last_error: Exception | None = None
        last_kind: ErrKind | None = None
        attributed = False
        last_provider = "-"
        last_credential: str | None = None
        with self._request_scope(model):
            while True:
                picked = await self._pick(narrowed, tried)
                if picked is None:
                    if last_kind in REJECT_KINDS:
                        # 上游明确不认这个模型 → 404（与 `GET /v1/models/{id}`
                        # 同口径）；能力类拒绝仍是 400（模型存在，只是不会向量）。
                        raise self._reject_error(model, last_kind, last_error)
                    if not attributed:
                        self._deps.record(
                            username=username,
                            provider=self._attribution_provider(target, last_provider),
                            credential_id=last_credential, model=model, ok=False,
                            error_type=_failure_type(last_kind, last_error),
                            latency_ms=_elapsed_ms(started))
                    raise NoHealthyCredential(
                        self._unavailable_text(target, last_error),
                        retry_after=self._recovery_seconds(target))
                credential_id, credential_data = picked
                provider_id = self._deps.credentials.provider_of(credential_id) or "-"
                last_provider, last_credential = provider_id, credential_id
                attempts += 1
                # 引擎注入的「模型名 → 上游原 id」映射对 embedding 同样成立
                upstream_model = self._upstream_model(provider_id, model)
                payload = dict(request.raw)
                payload["model"] = upstream_model
                self._lease(credential_id)
                try:
                    result = await self._deps.providers[provider_id].create_embeddings(
                        credential_data, payload, upstream_model)
                except Exception as error:  # noqa: BLE001
                    kind = _classify(error)
                    logger.warning("上游 %s embedding 失败（凭证 %s，kind=%s）: %s",
                                   provider_id, credential_id, kind,
                                   _error_detail(error))
                    last_error, last_kind = error, kind
                    if kind in REJECT_KINDS:
                        # 该上游不认这个模型：跳过**整个上游**（把所有凭证记进
                        # tried），与 chat 路径的 `_skip_provider` 同口径。
                        self._record_invalid(username, provider_id, credential_id,
                                             model, started, error, kind)
                        tried.update(row.credential_id
                                     for row in self._scope().all_rows([provider_id]))
                        if not self._deps.scheduler.should_rotate(attempts):
                            raise self._reject_error(model, kind, error) from error
                        continue
                    attributed = self._note_upstream_error(
                        credential_id, kind or ErrKind.OTHER, provider_id, model,
                        error, username=username, started=started) or attributed
                    if not self._deps.scheduler.should_rotate(attempts):
                        if not attributed:
                            self._deps.record(
                                username=username, provider=provider_id,
                                credential_id=credential_id, model=model, ok=False,
                                error_type=_failure_type(kind, error),
                                latency_ms=_elapsed_ms(started))
                        raise NoHealthyCredential(
                            self._unavailable_text(target, error),
                            retry_after=self._recovery_seconds(target)) from error
                    continue
                finally:
                    self._release(credential_id)
                self._deps.credentials.save_success(
                    credential_id, model=self._model_scope(provider_id, model))
                self._confirm_probe(credential_id)
                usage = result.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                prompt_tokens = usage.get("prompt_tokens")
                prompt_tokens = (prompt_tokens
                                 if isinstance(prompt_tokens, int)
                                 and not isinstance(prompt_tokens, bool) else None)
                self._deps.record(
                    username=username, provider=provider_id,
                    credential_id=credential_id, model=model, ok=True,
                    input_tokens=prompt_tokens,
                    # 向量化没有「输出 token」：`total_tokens` 与输入的差额也
                    # 不能记成 completion（会污染对话统计的产出比），统一记 0。
                    output_tokens=0 if prompt_tokens is not None else None,
                    latency_ms=_elapsed_ms(started))
                return result

    def _require_known_model(self, model: str) -> None:
        """目录已就绪时，未登记在任何候选渠道上的模型 → 404 `model_not_found`。

        与 `GET /v1/models/{id}` 同一判据（`match_entry` 的三种写法），否则同一个
        模型在列表出口 404、在 embedding 出口 400，客户端没法统一处理。目录未就绪
        （`model_aliases` 为空：冷启动窗口 / 全部渠道没凭证）时放行，交给上游裁决
        —— 此时「不认识」只说明目录还没拉，不是模型不存在。
        """
        aliases = self._deps.model_aliases
        if not aliases:
            return
        lower = model.lower()
        if any(lower in table for table in aliases.values()):
            return
        raise ModelNotFound(f"model not found: {model}")

    def _reject_error(self, model: str, kind: ErrKind | None,
                      error: Exception | None) -> InvalidRequest:
        """上游拒绝该模型时的对外异常：INVALID → 404，其余（能力类）→ 400。"""
        if kind is not ErrKind.INVALID:
            return InvalidRequest(_reject_message(model, error))
        summary = _error_summary(error)
        detail = f": {summary}" if summary else ""
        return ModelNotFound(f"model not found: {model}{detail}")

    def _embedding_providers(self, target: ModelTarget) -> tuple[str, ...]:
        """当前可服务该模型向量的渠道（声明了 `supports_embeddings` 的那些）。

        判据是显式能力标记，不是「有没有 `create_embeddings` 方法」：后者的
        `getattr` 探测会让「给某渠道补个桩」静默变成可路由（桩一调就 400，
        比 404「没有这个能力」更难查）。本仓当前只有 zen 与 generic（含其
        多实例）声明该标记。
        """
        return tuple(pid for pid in target.providers
                     if supports_embeddings(self._deps.providers.get(pid)))

    async def _complete_model(self, request: ChatRequest, target: ModelTarget,
                              username: str, *,
                              is_disconnected: Callable[[], Any] | None = None,
                              ) -> dict[str, Any]:
        """单个模型的非流式执行（原 complete 主体）。"""
        tried: set[str] = set()
        # 真正打过的凭证数（与 tried 分开），理由同 _stream_loop：INVALID 的
        # _skip_provider 把上游全部凭证塞进 tried 只为排除候选，不计轮换预算（H2）。
        attempts = 0
        last_error: Exception | None = None
        last_kind: ErrKind | None = None
        # 本次请求是否已落过尝试级明细（DEAD）：是则选号耗尽时不再落收尾行，
        # 否则同一请求在 requests 里算两次、Key 配额扣两次。
        attributed = False
        started = time.monotonic()
        last_provider = "-"
        last_credential: str | None = None
        # 首事件时刻：上游响应的第一个事件（TTFE，非流式的首字延迟）；跨重试只记最早一次
        first_event_at: float | None = None
        # 会话粘性：对话上一轮用过哪个凭证，本轮优先复用
        affinity_id = (self._deps.affinity.pin_for(request.raw, username)
                       if self._deps.affinity is not None else None)
        # 出站剥离思考内容：与 _stream_loop 同口径，每次请求现读（热更）。
        # 在**聚合前**丢弃 reasoning 事件，`aggregate()` 便不会写出
        # `reasoning_content`；三个出口共用 complete 路径，故一致生效。
        hide_reasoning = self._thinking_disabled()

        # 精确缓存：与非流式同口径（同一份缓存，流式/非流式共用）。命中时跳
        # 过选号 → 不占凭证租约 → 不写成功/冷却。
        cache_key_value = self._cache_key(request)
        cached_events = self._cache_get(cache_key_value)
        if cached_events is not None:
            try:
                result = aggregate(cached_events, target.model)
            except UpstreamStreamError:  # pragma: no cover - 按构造不可达（写回前已滤）
                cached_events = None
            else:
                self._record_cache_hit(
                    target, username=username, started=started,
                    provider=target.providers[0] if target.providers else "-")
                return result

        # 排队重开：与 `_stream_loop` 同一套语义（不冷却、不换号、不占轮换预算）。
        # 非流式同样要处理：排队信号在上游流里，聚合前不拦就会被 `aggregate`
        # 当成流内错误，直接冷却换号。
        queue_rounds = 0
        pinned: tuple[str, dict[str, Any]] | None = None
        # 推理档位降级：与 _stream_loop 同口径（上游拒档 → 原号降一档重试一次）
        effort_cap: str | None = None
        effort_retried = False
        # 「收下请求却零输出」已同号重试过（每链项只重试一次，与 _stream_loop 同口径）
        empty_retried = False

        while True:
            if pinned is not None:
                credential_id, credential_data = pinned
                pinned = None
                if self._safe_credential_data(credential_id) is None:
                    continue
                provider_id = self._deps.credentials.provider_of(credential_id)
                last_provider, last_credential = provider_id or "-", credential_id
            else:
                pick = await self._pick(target, tried, affinity_id)
                if pick is None:
                    if last_kind in REJECT_KINDS:
                        # 所有候选上游都拒绝了该模型：400 而非 503
                        raise InvalidRequest(_reject_message(
                            target.model, last_error, self._suggestions(target.model)))
                    if not attributed:
                        self._deps.record(
                            username=username,
                            provider=self._attribution_provider(target, last_provider),
                            credential_id=last_credential,
                            model=target.model, ok=False,
                            error_type=self._exhaust_error_type(
                                target, last_kind, last_error),
                            latency_ms=_elapsed_ms(started))
                    hint = self._pool_hint(target, tried)
                    if hint:
                        logger.warning("选不到号 %s：%s", target.model, hint)
                    raise NoHealthyCredential(
                        _with_pool_hint(self._unavailable_text(target, last_error), hint),
                        retry_after=self._recovery_seconds(target))
                credential_id, credential_data = pick
                tried.add(credential_id)
                attempts += 1
                _note_upstream_attempts(attempts)
                provider_id = self._deps.credentials.provider_of(credential_id)
                last_provider, last_credential = provider_id or "-", credential_id
            await self._wait_model_rate(provider_id, target.model)
            # 与 _stream_loop 同理：按实际服务渠道压缩（对同一请求可能压多次，
            # 但实现必须无副作用——每轮都从原文出发），再按实际服务渠道映射档位
            payload = self._compress_payload(request, provider_id, target.model)
            payload = self._with_stream_usage(payload, provider_id, False)
            payload = self._map_effort(provider_id, payload)
            payload = self._clamp_effort(payload, effort_cap)
            payload, restore_table = self._redact_payload(payload, provider_id)
            payload = sanitize_tool_patterns(payload, channel=provider_id or "-")
            payload = strip_client_hint_fields(payload, channel=provider_id or "-")
            image_error = self._unsupported_image_error(payload, provider_id)
            if image_error is not None:
                # 非流式：`complete()` 会把它当 400 上抛（与 preflight 同一出口）
                raise image_error
            self._debug_prefix(credential_id, provider_id, target.model, payload)
            input_estimate = _payload_input_estimate(payload)
            events: list[Event] = []
            # 上游自报模型名（首个带 model 的事件）：只用于静默替换观测
            observed_model: str | None = None
            saw_output = False
            # 与 _stream_loop 同理：显式关闭上游流，让节流名额在每次尝试
            # 结束时同步归还，不依赖 GC 的 asyncgen finalize
            source = self._stream_source(
                provider_id, credential_data, payload, target.model,
                credential_id)
            if restore_table is not None:
                source = privacy.restore_stream(source, restore_table)
            iterator = source.__aiter__()
            # 与 _stream_loop 同理：在途登记 + finally 释放（含超时/断开）
            self._lease(credential_id)
            queued_wait: float | None = None
            try:
                # 非流式没有 SSE 的断开信号：进聚合前先探一次，避免客户端
                # 已经走了还白打上游并占着凭证。
                if is_disconnected is not None and await is_disconnected():
                    raise ClientDisconnect()
                # 聚合整体超时兜底（见 ExecutorDeps.complete_timeout_seconds）
                async with (asyncio.timeout(self._deps.complete_timeout_seconds)
                            if self._deps.complete_timeout_seconds > 0
                            else contextlib.nullcontext()):
                    async for event in iterator:
                        if first_event_at is None:
                            first_event_at = time.monotonic()
                        if hide_reasoning and event.kind is EventKind.REASONING:
                            # 出站剥离思考：上游仍照常生成，只是不交给客户端
                            continue
                        if event.model and observed_model is None:
                            observed_model = event.model
                            self._check_model_substitution(
                                target.model, event.model, provider_id, credential_id)
                        if (event.kind is EventKind.ERROR
                                and _event_content_rejection(event)):
                            # 内容拒绝：不换号、不冷却、不转回退模型。记账在
                            # `_record_content_rejection`（冻结命中 + usage 行）。
                            rejection = UpstreamStreamError(event)
                            self._record_content_rejection(
                                username=username, provider_id=provider_id,
                                credential_id=credential_id, model=target.model,
                                started=started, error=rejection,
                                usage=_last_usage(events),
                                ttfb_ms=(int((first_event_at - started) * 1000)
                                         if first_event_at is not None else None))
                            raise ContentRejected(
                                "upstream rejected the request content "
                                f"({_content_rejection_reason(rejection)})")
                        if (event.kind is EventKind.ERROR
                                and _event_kind(event) is ErrKind.QUEUE):
                            # 排队信号必须在入 events **之前**拦下：进了 events
                            # 就会被 `aggregate` 当成流内错误，直接冷却换号。
                            plan = self._plan_queue_restart(
                                event.retry_after_seconds, emitted=False,
                                rounds=queue_rounds, attempts=attempts,
                                provider_id=provider_id, credential_id=credential_id,
                                credential_data=credential_data)
                            if plan is not None:
                                self._note_queue_wait(
                                    credential_id, provider_id, target.model,
                                    plan.wait, username=username, started=started)
                                raise _Queued(plan)
                            # 轮次用尽：降级为普通瞬态错误，交给既有路径处理
                            event = replace(event, error_kind=ErrKind.SOFT)
                        events.append(event)
                        if _empty_output(event):
                            saw_output = True
                        # 事件条数上限：超长/死循环输出下 events 会无界
                        # 增长直到 OOM，超时兜不住「快而无穷」。按瞬态错误换号。
                        if (self._deps.complete_max_events > 0
                                and len(events) > self._deps.complete_max_events):
                            raise _AggregateOverflow(
                                self._deps.complete_max_events)
                        # 聚合期间每拿到一个事件探一次断开：非流式没有框架
                        # 取消信号，不探就会把整个上游调用跑完再发现没人收。
                        if is_disconnected is not None and await is_disconnected():
                            raise ClientDisconnect()
            except ContentRejected:
                # 已记账；直接交给上层（不进入冷却/换号/回退）
                raise
            except ClientDisconnect:
                self._record_complete_disconnect(
                    username=username, provider_id=provider_id,
                    credential_id=credential_id, model=target.model,
                    events=events, started=started, first_event_at=first_event_at)
                raise
            except asyncio.CancelledError:
                # 保持连接超时/非流式保活包装取消工作协程时走这里：与流式
                # 同一口径记 client_disconnect（上游可能已真实计费），不冷却。
                self._record_complete_disconnect(
                    username=username, provider_id=provider_id,
                    credential_id=credential_id, model=target.model,
                    events=events, started=started, first_event_at=first_event_at)
                raise
            except _Queued as queued:
                queue_rounds = queued.plan.rounds
                attempts = queued.plan.attempts
                pinned = queued.plan.pinned
                queued_wait = queued.plan.wait
            except TimeoutError:
                logger.warning(
                    "上游 %s 非流式聚合超过 %ss（凭证 %s，按瞬态错误换号）",
                    provider_id, self._deps.complete_timeout_seconds, credential_id)
                self._note_upstream_error(credential_id, ErrKind.SOFT,
                                          provider_id, target.model,
                                          username=username, started=started)
                last_error = UpstreamStreamError(Event(
                    kind=EventKind.ERROR,
                    error_message=(f"upstream complete timed out after "
                                   f"{self._deps.complete_timeout_seconds}s")))
            except _AggregateOverflow as overflow:
                logger.warning(
                    "上游 %s 非流式聚合事件超过 %s 条（凭证 %s，按瞬态错误换号）",
                    provider_id, overflow.limit, credential_id)
                self._note_upstream_error(credential_id, ErrKind.SOFT,
                                          provider_id, target.model,
                                          username=username, started=started)
                last_error = UpstreamStreamError(Event(
                    kind=EventKind.ERROR,
                    error_message=(f"upstream complete exceeded "
                                   f"{overflow.limit} events")))
            except Exception as error:  # noqa: BLE001
                if isinstance(error, InvalidRequest):
                    # 渠道出站组装阶段的本地请求校验（如 CodeArts 图片超限）：
                    # 不冷却、不记未归类失败，原样上抛 400 由上层保留可行动文案。
                    raise
                reason = _content_rejection_reason(error)
                if reason is not None:
                    # 内容拒绝：不换号、不冷却、不转回退模型（见 `_record_content_rejection`）。
                    self._record_content_rejection(
                        username=username, provider_id=provider_id,
                        credential_id=credential_id, model=target.model,
                        started=started, error=error,
                        usage=_last_usage(events),
                        ttfb_ms=(int((first_event_at - started) * 1000)
                                 if first_event_at is not None else None))
                    raise ContentRejected(
                        f"upstream rejected the request content ({reason})") from None
                else:
                    kind = await self._credit_if_exhausted(
                        _classify(error), credential_id, provider_id,
                        error=error)
                    if kind is None:
                        # 同 `_stream_loop`：留痕后原样上抛，不冷却凭证。
                        if not attributed:
                            self._record_unclassified_failure(
                                username=username, provider_id=provider_id,
                                credential_id=credential_id, model=target.model,
                                started=started, error=error)
                        raise
                    if kind is ErrKind.QUEUE:
                        # HTTP 级排队（403 + 排队 body）：与流内排队同一套语义
                        plan = self._plan_queue_restart(
                            getattr(error, "retry_after_seconds", None),
                            emitted=False, rounds=queue_rounds, attempts=attempts,
                            provider_id=provider_id, credential_id=credential_id,
                            credential_data=credential_data)
                        if plan is not None:
                            queue_rounds = plan.rounds
                            attempts = plan.attempts
                            pinned = plan.pinned
                            queued_wait = plan.wait
                            self._note_queue_wait(
                                credential_id, provider_id, target.model,
                                plan.wait, username=username, started=started)
                        else:
                            logger.warning("上游 %s 排队但无法重开（凭证 %s）: %s",
                                           provider_id, credential_id, _error_detail(error))
                            self._note_upstream_error(credential_id, ErrKind.SOFT,
                                                      provider_id, target.model, error,
                                                      username=username, started=started)
                            last_error, last_kind = error, ErrKind.SOFT
                    elif kind in REJECT_KINDS:
                        # 推理档位被拒：原号降一档重试一次（非流式同一口径）
                        lower = self._downgrade_effort(
                            payload, _error_detail(error), effort_retried)
                        if lower is not None:
                            logger.warning(
                                "上游 %s 不认推理档位 %s（凭证 %s）→ 降到 %s 原号重试",
                                provider_id, payload.get("reasoning_effort"),
                                credential_id, lower)
                            effort_cap, effort_retried = lower, True
                            pinned = (credential_id, credential_data)
                            continue
                        # 请求无效（如该上游不认识模型 / 模型不支持该请求形态）：
                        # 不冷却凭证，跳过该上游继续试其他上游；全部拒绝才以 400 结束
                        logger.warning("上游 %s 拒绝模型 %s（凭证 %s 跳过）: %s",
                                       provider_id, target.model, credential_id,
                                       _error_detail(error))
                        self._record_invalid(username, provider_id, credential_id,
                                             target.model, started, error, kind)
                        last_error, last_kind = error, kind
                        self._skip_provider(provider_id, tried)
                    elif (routing := _route_kind(
                            kind, executor=self, provider_id=provider_id,
                            credential_id=credential_id, model=target.model,
                            error=error, username=username, started=started,
                            attributed=attributed, tried=tried)) is not None:
                        # RESTRICTED / ENDPOINT：跳过整个渠道（见 _route_kind）
                        attributed = routing.attributed
                        last_error, last_kind = routing.last_error, routing.last_kind
                    else:
                        logger.warning("上游 %s 错误（凭证 %s，kind=%s）: %s",
                                       provider_id, credential_id, kind,
                                       _error_detail(error))
                        attributed = self._note_upstream_error(
                            credential_id, kind, provider_id, target.model,
                            error, username=username, started=started) or attributed
                        last_error, last_kind = error, kind
            else:
                try:
                    result = aggregate(events, target.model)
                except UpstreamStreamError as error:
                    kind = await self._credit_if_exhausted(
                        _event_kind(error.event), credential_id, provider_id)
                    if kind in REJECT_KINDS:
                        # 推理档位被拒（流内 error 事件形态）：原号降一档重试一次
                        lower = self._downgrade_effort(
                            payload, error.event.error_message, effort_retried)
                        if lower is not None:
                            logger.warning(
                                "上游 %s 不认推理档位 %s（凭证 %s）→ 降到 %s 原号重试",
                                provider_id, payload.get("reasoning_effort"),
                                credential_id, lower)
                            effort_cap, effort_retried = lower, True
                            pinned = (credential_id, credential_data)
                            continue
                        # 流内参数/模型错误：跳过该上游继续轮换，不冷却
                        logger.warning(
                            "上游 %s 流内拒绝模型 %s（凭证 %s 跳过）: code=%s %s",
                            provider_id, target.model, credential_id,
                            error.event.error_code, error.event.error_message)
                        self._record_invalid(username, provider_id, credential_id,
                                             target.model, started, error, kind)
                        last_error, last_kind = error, kind
                        self._skip_provider(provider_id, tried)
                    elif (routing := _route_kind(
                            kind, executor=self, provider_id=provider_id,
                            credential_id=credential_id, model=target.model,
                            error=error, username=username, started=started,
                            attributed=attributed, tried=tried)) is not None:
                        # RESTRICTED / ENDPOINT：跳过整个渠道（见 _route_kind）
                        attributed = routing.attributed
                        last_error, last_kind = routing.last_error, routing.last_kind
                    else:
                        attributed = self._note_upstream_error(
                            credential_id, kind, provider_id, target.model, error,
                            username=username, started=started) or attributed
                        last_error, last_kind = error, kind
                else:
                    # 「收下请求却零输出」（非流式，与 _stream_loop 同一口径）：
                    # 不罚号、不换号，同号重试一次；仍空则按失败留痕
                    # `empty_output`（零冷却）后照常返回，客户端看到的是空回复。
                    empty = not saw_output and any(
                        event.kind is EventKind.FINISH for event in events)
                    if empty and not empty_retried:
                        empty_retried = True
                        logger.warning(
                            "上游 %s 收下请求但零输出（凭证 %s，模型 %s）"
                            "——同号重试一次", provider_id, credential_id,
                            target.model)
                        pinned = (credential_id, credential_data)
                        continue
                    self._deps.credentials.save_success(
                        credential_id, model=self._model_scope(provider_id, target.model))
                    self._confirm_probe(credential_id)
                    self._remember(request, username, credential_id,
                                   keep_existing=last_kind in STICKY_KEEP_KINDS)
                    usage = result.get("usage") or {}
                    # credit 不在对外响应里（客户端不需要，见 compat 出口），
                    # 但统计要记：从 USAGE 事件取，非流式路径否则会整条漏掉。
                    # 取**最后一个**而非第一个：CodeArts v2 每个 chunk 都带 usage，
                    # 前面的帧是 0/0 或空占位、只有收尾帧是真值，取第一个会让积分
                    # 记成空/0。末尾优先与流式路径（translator.usage）和
                    # `aggregate()` 同语义，落库的 usage 与对外响应才同源。
                    usage_event = next(
                        (e.usage for e in reversed(events)
                         if e.kind is EventKind.USAGE and e.usage is not None), None)
                    self._deps.record(
                        username=username, provider=provider_id,
                        credential_id=credential_id, model=target.model,
                        ok=not empty,
                        error_type="empty_output" if empty else None,
                        input_tokens=usage.get("prompt_tokens"),
                        output_tokens=usage.get("completion_tokens"),
                        reasoning_tokens=(usage.get("completion_tokens_details") or {})
                        .get("reasoning_tokens"),
                        cached_tokens=(usage.get("prompt_tokens_details") or {})
                        .get("cached_tokens"),
                        cache_creation_tokens=(usage_event.cache_creation_tokens
                                               if usage_event else None),
                        cached_tokens_effective=(usage_event.cached_tokens_effective
                                                 if usage_event else None),
                        credit=(usage_event.credit if usage_event else None),
                        credit_estimated=bool(usage_event.credit_estimated)
                        if usage_event else False,
                        input_tokens_estimate=input_estimate,
                        ttfb_ms=(int((first_event_at - started) * 1000)
                                 if first_event_at is not None else None),
                        latency_ms=_elapsed_ms(started))
                    # 缓存写回：`events` 已经是剥掉 reasoning 后的客户端视角事件，
                    # 直接可作重放源；工具调用 / 零输出 / 截断由 `is_cacheable`
                    # 与下面两个条件拦掉。
                    if not empty:
                        self._cache_put(cache_key_value, events)
                    # 与流式路径同一口径：成功请求的用量 ↔ 正文体量对账
                    self._check_usage_consistency(
                        provider_id=provider_id, credential_id=credential_id,
                        model=target.model,
                        content_chars=sum(
                            len(e.content) for e in events
                            if e.kind is EventKind.CONTENT and e.content),
                        output_tokens=usage.get("completion_tokens"))
                    return result
            finally:
                await aclose_stream(iterator)
                self._release(credential_id)
            if queued_wait is not None:
                # 租约与上游流都释放**之后**才等（同 _stream_loop）
                await asyncio.sleep(queued_wait)
                continue
            if not self._deps.scheduler.should_rotate(attempts):
                if last_kind in REJECT_KINDS:
                    raise InvalidRequest(_reject_message(
                        target.model, last_error, self._suggestions(target.model)))
                kind = (await self._credit_if_exhausted(
                    _classify(last_error), credential_id, provider_id,
                    error=last_error)
                    if last_error is not None else None)
                # DEAD 尝试行已落过明细时不再落收尾行：一次请求两行会让
                # usage_hourly.requests 虚高、成功率虚低，按 Key 计的日请求
                # 额度被扣两次（与 _stream_loop / _complete 的 pick-is-None
                # 分支同一口径）。
                if not attributed:
                    self._deps.record(
                        username=username, provider=provider_id, credential_id=credential_id,
                        model=target.model, ok=False,
                        error_type=_failure_type(kind, last_error),
                        latency_ms=_elapsed_ms(started))
                raise NoHealthyCredential(
                    self._unavailable_text(target, last_error),
                    retry_after=self._recovery_seconds(target))

    # -------------------------------------------------------------- 缓存

    def _cache_key(self, request: ChatRequest) -> str | None:
        """当前请求的缓存键；缓存未装配 / 关闭 / 无 Key 归属时返回 None。"""
        cache = self._deps.response_cache
        if cache is None or not cache.active() or self._privacy_roundtrip():
            return None
        return cache_key(request, get_api_key_id())

    def _cache_get(self, key: str | None) -> list[Event] | None:
        cache = self._deps.response_cache
        if cache is None or key is None:
            return None
        return cache.get(key, time.time())

    def _cache_put(self, key: str | None, events: list[Event]) -> None:
        cache = self._deps.response_cache
        if cache is None or key is None:
            return
        cache.put(key, events, time.time())

    def _record_cache_hit(self, target: ModelTarget, *, username: str = "",
                          started: float = 0.0, provider: str = "-",
                          state: _StreamState | None = None) -> None:
        """命中记账：`error_type='cache_hit'`，token/credit/成本一律不落。

        为什么不把上游的 token 填回去：上游根本没被调用（零额度消耗、零扣费），
        落 token 会让月度账单与 Key 配额把一个没发生的调用算成已发生。命中
        行本身就是「有一次请求、零上游开销」的事实，统计页按 `cache_hit`
        错误类型单独可见。
        """
        if state is not None:
            state.recorded = True
            self._deps.record(
                username=state.username, provider=provider, credential_id=None,
                model=target.model, ok=True, error_type=CACHE_HIT_ERROR_TYPE,
                ttfb_ms=state.ttfb_ms(), latency_ms=_elapsed_ms(state.started),
                cache_hit=True)
            return
        self._deps.record(
            username=username, provider=provider, credential_id=None,
            model=target.model, ok=True, error_type=CACHE_HIT_ERROR_TYPE,
            latency_ms=_elapsed_ms(started), cache_hit=True)

    # -------------------------------------------------------------- 内部

    def _remember(self, request: ChatRequest, username: str, credential_id: str,
                  *, keep_existing: bool = False) -> None:
        """成功后把本对话粘到实际服务的凭证（轮换降级后随之换粘）。

        `keep_existing=True` 表示**本次请求里发生过与账号无关的失败**
        （内容风控 / 上下文超限，见 `STICKY_KEEP_KINDS`），换号只是这一次的
        绕行，不该把整段对话的粘性永久搬到新号：
        上游前缀缓存按账号隔离，`misakano7545/workbuddy2api-panel` 实测
        换号后命中率 97–99% → 0–12%，而这类错误在下一轮大概率不再出现。
        """
        if self._deps.affinity is None:
            return
        if keep_existing and self._deps.affinity.pin_for(
                request.raw, username) is not None:
            return
        self._deps.affinity.remember(request.raw, username, credential_id)

    async def _pick(self, target: ModelTarget, tried: set[str],
                    affinity_id: str | None = None):
        """选一个「仓库里还在」的凭证；被并发删除就换下一个。

        循环而不是递归：候选池理论上无上限，`tried` 又只在删一个后加一项，
        极端情况下（大量凭证被并发删除）递归深度能顶到 Python 的递归上限。
        循环写法没有这个上限，也省掉每次递归的栈开销。

        短冷却「等待续上」（A4，`short_cooldown_wait_seconds`）：没有任何
        **立即可用**候选、但最短的剩余冷却不超过该上限时，等待到期后重取
        一次。目的：全池都在 60s 软冷却时，与其立刻 503 让客户端自己重试
        （重试往往更密集），不如在原连接上等几秒续上。

        约束（计划 A4 明确要求）：

        - 只在「一个立即可用候选都没有」时等待——有可用号就必须马上用，
          等冷却中的号等于白降吞吐。
        - 等待期间**不占在途租约**（租约在选中之后才 acquire），所以等待
          不会把并发堆成连接洪峰：N 个请求一起等，到期后仍按原规则分摊。
        - **不计入 `max_rotate`**：等待发生在选号阶段，`attempts` 由调用方
          按真正打过的凭证数计，这里不碰。
        - 只重取一次：到期后仍有别的请求抢走名额就照常返回 None（503），
          不做「等第二轮」，否则慢请求会在池子打满时层层排队。
        - 等到的号**从 `tried` 解禁**再重取（B1）：轮换刚把唯一/最后一个号
          打进软冷却时，不解禁的话重取仍按「本轮试过」排除它，等于白等一轮
          再 503。它在本请求候选快照上的**本地排除**也要一并解除：那条惩罚
          正是本请求自己刚写进库的冷却，等到期后已过期，不解禁同样白等。
        """
        waited = False
        while True:
            credential_id = self._select(target, tried, affinity_id)
            if credential_id is None:
                # 没有立即可用候选：短冷却「等待续上」只允许一次（见 docstring）
                retry_id = None if waited else await self._wait_short_cooldown(target)
                if retry_id is None:
                    return None
                waited = True
                # 等待前被轮换拉黑的号到期后必须解禁，否则重取还是选不到它；
                # 它若已不在候选池（并发删除）则 discard / pop 都是空操作。
                if (scope := self._mutable_scope()) is not None:
                    scope.clear(retry_id)
                tried.discard(retry_id)
                continue
            credential_data = self._safe_credential_data(credential_id)
            if credential_data is not None:
                return credential_id, credential_data
            # 选中的号在真正使用前被淘汰：半开探测位不能跟着卡住
            self._drop_probe(credential_id)
            tried.add(credential_id)  # 并发删除 / 解不开：标记后重选

    def _safe_credential_data(self, credential_id: str) -> dict[str, Any] | None:
        """取凭证明文；**解不开**时跳过该凭证而不是让整个请求失败。

        解密失败（APP_SECRET 换过 / 密文损坏）早先直接冒泡 → 一条坏凭证
        就让**整个聊天请求**回 500（实测 2026-10-26 14:48：
        `/v1/chat/completions` 500，栈顶「凭证解密失败：APP_SECRET 是否被
        更换过？」），其余好凭证白白连坐。

        这里吞掉它并返回 None（= 「这条凭证用不了」，与并发删除同义）→
        选号继续找下一个号。单条探测端点仍把该错误如实报给管理员
        （见 `webapp.handlers` 的可行动 500），两处口径不冲突：一个是
        「这个号不能用，换一个」，一个是「请处理这个号」。

        走 `credential_data`（而不是仓储的 `credential_data_or_skip`）：
        测试替身只实现前者，后者是仓储层的具体能力。
        """
        try:
            return self._deps.credentials.credential_data(credential_id)
        except CredentialDecryptError:
            logger.error("凭证解密失败（凭证 %s）：APP_SECRET 是否被更换过？"
                         "该凭证已跳过，其余凭证不受影响", credential_id)
            return None

    async def _wait_short_cooldown(self, target: ModelTarget) -> str | None:
        """没有立即可用候选时，若最短剩余冷却够短则等它到期；返回可复用凭证。

        `remaining` 取**所有候选里最短的**剩余冷却（账号级与模型级取较晚者）：
        池子里只要有一个号 N 秒后可用，等 N 秒就能续上；上限是热更的
        `short_cooldown_wait_seconds`（≤0 关闭，直接快速失败）。

        候选来源与 `_select` 一致（限额/在途过滤相同），但刻意**不套
        `_selectable`**：被在途占满的号不是「等几秒就好」（它要等一个完整
        请求跑完，可能几分钟），把它算进等待会放大排队。

        **本轮试过的号同样参与**（B1）：轮换把每个 429 过的号塞进 `tried`
        后，旧的「按 `tried` 排除」口径会得出「没有可等的号」直接 503——
        而「一轮试完、全池都在短冷却」恰恰是最需要等待续上的场景。真正
        不该等的是 DEAD / INVALID / 额度耗尽这类长冷却，它们的剩余时间
        远超上限，由 `remaining > limit` 自然挡掉，不额外特判错误类型。

        返回要复用的凭证 id（调用方须先从 `tried` 解禁再重取）；不值得等
        时返回 None。
        """
        limit = float(live(self._deps.short_cooldown_wait_seconds)() or 0)
        if limit <= 0:
            return None
        registered = self._registered(target)
        if not registered:
            return None
        now = int(time.time())
        scope = self._scope()
        remaining: int | None = None
        retry_id: str | None = None
        for candidate in scope.all_rows(registered):
            penalty = scope.penalty(candidate.credential_id)
            if candidate.disabled or not candidate.enabled:
                continue
            if penalty is not None and penalty.disabled:
                continue
            if (self._deps.limits is not None
                    and self._deps.limits.blocked(candidate, target.model)):
                continue
            if (self._deps.inflight is not None
                    and self._deps.inflight.blocked(candidate.credential_id)):
                continue
            # 账号级与模型级取**较晚**的那个：两个都过期才真的可用
            until = self._unavailable_until(candidate, target, scope)
            # 没有冷却、或冷却已经过期却仍不可选（被别的条件挡掉）：等几秒
            # 也不会变好，跳过它——只统计「真的在冷却」的候选
            if until is None or until <= now:
                continue
            wait = until - now
            if remaining is None or wait < remaining:
                remaining = wait
                retry_id = candidate.credential_id
        if remaining is None or remaining > limit:
            return None
        logger.info("全部候选处于短冷却（最短剩余 %ss ≤ %.0fs），等待续上",
                    remaining, limit)
        await asyncio.sleep(remaining)
        return retry_id

    def _sticky(self, candidates: list, tried: set[str],
                affinity_id: str | None) -> str | None:
        """会话粘性：指纹命中的凭证仍可选时直接复用，不参与排序。

        只校验「在候选池里且未冷却/禁用/本请求已轮换过」；其余情况
        （凭证被删、冷却中、用户强制了别的上游）回退常规调度，成功后
        重新粘定，对话不会因此永久失粘。

        手动 pin 优先于粘性（PROPOSAL §3.3「手动 pin 优先 → 过滤 healthy →
        到期积分」）：管理员显式指定了凭证时，粘性不得把它顶掉，否则"指定"
        在对话中途失效且无处可见。

        入参 candidates 已由 `_select` 按模型作用域过滤过，这里不再重查
        模型级冷却——传归一模型名进来会与按上游原始名登记的冷却表对不上。
        """
        if affinity_id is None or affinity_id in tried:
            return None
        now = int(time.time())
        pinned = [c for c in candidates
                  if c.pinned and c.credential_id not in tried and c.is_selectable(now)]
        if pinned:
            return None
        match = next((c for c in candidates if c.credential_id == affinity_id), None)
        if match is None or not match.is_selectable(now):
            return None
        return affinity_id

    def _registered(self, target: ModelTarget) -> list[str]:
        """收窄后的候选渠道 ∩ 已注册渠道（决定「这个模型能不能发出去」）。"""
        return [pid for pid in self._narrow_providers(target)
                if pid in self._deps.providers]

    def _narrow_providers(self, target: ModelTarget) -> tuple[str, ...]:
        """模型目录能证明归属时，把候选上游收窄到登记了该模型的上游。

        CodeBuddy 独有模型用扁平名请求时，若先选中 TRAE 凭证会真实打一次
        TRAE 上游：对侧账号留请求记录、统计多一条 invalid_request，随后才
        轮换到正确上游。强制指定（@provider）是用户明确意图，不过滤；
        目录未就绪或没有任何已注册上游登记该模型时保持原候选（保守：
        模型列表只是展示口径，直连指定不受黑名单影响，见 README）。
        """
        aliases = self._deps.model_aliases
        if target.forced or not aliases:
            return target.providers
        lower = target.model.lower()
        known = tuple(
            pid for pid in target.providers
            if pid in self._deps.providers and lower in aliases.get(pid, {}))
        return known or target.providers

    def _model_rates(self, target: ModelTarget) -> dict[str, float | None]:
        """候选渠道请求**当前模型**的消耗倍率（provider_id → credit_rate）。

        数据源是模型目录（`services.model_list_cache` 的原始表，渠道原 id 经
        别名表换回）。目录里查不到的渠道（该模型不在其登记表 / 目录未就绪 /
        上游没给倍率）记 None——调度端未知倍率不参与免费优先，与 0（确认
        免费）严格区分。免费渠道（zen / kilo）的条目显式标 0.0。

        **目录的 x0 会被实测扣费覆盖**（`_observed_paid_rate`）：上游改计费
        策略时不改目录，x0 就一直留在快照里，而免费档压过全部到期积分——
        实测 2026-11-03 起 intl 的 `deepseek-v4.1-flash` 目录写 x0、每次实扣
        0.14 积分，officeace 15.8 小时内到期的 100 积分包整夜闲置。
        """
        aliases = self._deps.model_aliases
        cache = self._deps.model_list_cache
        if not aliases or not cache:
            return {}
        lower = target.model.lower()
        rates: dict[str, float | None] = {}
        for pid in target.providers:
            raw = aliases.get(pid, {}).get(lower)
            if raw is None:
                continue
            model = cache.get(pid, {}).get(raw.lower())
            if model is None:
                continue
            rate = model.credit_rate
            if rate == 0:
                rate = self._observed_paid_rate(pid, target.model, rate)
            rates[pid] = rate
        return rates

    def _observed_paid_rate(self, provider_id: str, model: str,
                            declared: float | None) -> float | None:
        """目录说 x0 时，用最近窗口内的实测扣费把它纠正成真实倍率。

        只对 `declared == 0` 生效：目录给的正数已经是上游自报的倍率，实测
        均值反而更粗（受缓存命中率影响）；None（目录未给倍率）也**不能**被
        实测值补成「免费」或「收费」——未知就该继续未知。

        校准数据源缺失（未装配）或窗口内没有该 (渠道, 模型) 的实扣记录时
        原样返回 0：宁可信目录，也不凭「没观测到扣费」判免费（夜里没人用
        就没有观测行，那不是免费的证据）。
        """
        source = self._deps.paid_models
        if declared != 0 or source is None:
            return declared
        observed = source().get((provider_id, normalize_model_key(model)))
        return observed if observed is not None else declared

    def _candidate_or_none(self, credential_id: str, provider_id: str = "") -> Candidate:
        """同 `_candidate`，但凭证已被并发删除时用占位候选而不是抛异常。

        用于「记错误」这类旁路：凭证在请求过程中被管理员删掉是正常竞态，
        此时再抛 `NoHealthyCredential` 会把这个信息性异常冒泡成 503
        （流式路径更糟：响应头已发出，只能断流），而真正原因是一次删除。
        占位候选只承载「哪个渠道、哪条凭证」——`note_error` 用它算冷却时长
        与命中次数，写库那一步本来就按 credential_id 定位（行已不存在时
        写入是 no-op）。

        **刻意读库、不走请求候选快照**（P2-17 的唯一例外）：这里拿到的
        `err_count` / `model_cooldowns.hits` / `quota_remaining` 正是**本请求
        刚刚写过的那几列**——指数退避要按最新命中次数升级（漏读会让 blocked
        的 hits 每次从 1 重来）、额度证据要看复探刚写回的 0。快照是请求开始
        时的只读视图，用它算这两件事会把本请求自己写进去的状态抹掉。
        """
        for candidate in self._deps.credentials.candidates():
            if candidate.credential_id == credential_id:
                return candidate
        return Candidate(credential_id=credential_id, provider=provider_id)

    def _quota_exhausted(self, credential_id: str,
                         provider_id: str = "") -> bool:
        """该凭证额度是否**已探明**耗尽（`health == -1` 或 `quota_remaining <= 0`）。

        没探测过（`quota_remaining is None`）＝未知，返回 False：未知不等于
        耗尽，不能拿「没测过」当「用完了」的证据（与 `health_score` 的三态
        口径一致：None 未知 / -1 耗尽 / 0-100 已知）。
        """
        candidate = self._candidate_or_none(credential_id, provider_id)
        if candidate.health == EXHAUSTED:
            return True
        return (candidate.quota_remaining is not None
                and candidate.quota_remaining <= 0)

    async def _credit_if_exhausted(self, kind: ErrKind | None, credential_id: str,
                                   provider_id: str,
                                   error: Exception | None = None) -> ErrKind | None:
        """DEAD 且额度证据成立 → CREDIT；证据不成立时以现场复探收口。

        非 DEAD 直接返回，不做候选查询：这条判据只在「凭据失效」这一分类上
        需要额度证据（见 `_dead_as_credit`），其它分类的冷却口径不受影响。

        本地已探明耗尽（`_quota_exhausted`）就直接降级，不再出网。**证据陈旧**
        （`quota_remaining` 还是正数或未探测）时必须现场复探一次：积分是分钟级
        烧完的，而周期探额 60 分钟一轮，401 往往早于下一次探测（见
        `_probe_quota_now`）。复探失败＝证据仍不明 → 保持 DEAD。

        **本地已探明耗尽时，DEAD 与「额度相关分类」都升为 CREDIT**（issue #352）：
        余额已确认为 0（或 health-exhausted），无论是 400 INVALID、PLAN、CREDIT
        还是 DEAD，都只说明这个号已经没额度——「跳过上游 / 零冷却 / 12h PLAN 冷却」
        都不对；升为 CREDIT 才会冷却到次日 04:00 签到恢复，避免每轮请求继续
        撞它。未探明耗尽（正数 / 未知）时保持原 kind，只有 DEAD 才走现场复探
        （`_live_quota_probe_applies`）。

        **与余额无关的分类在查库前就返回**：SOFT / REQUEST / NETWORK / MODEL 等
        早退既保持旧行为（零查询），也不破坏「一次请求只读一次候选表」的
        P2-17 纪律——否则每次轮换都因 `_quota_exhausted` 多读一遍。
        """
        if kind is not ErrKind.DEAD and not _live_quota_probe_applies(provider_id, kind):
            return kind
        if kind is ErrKind.DEAD and session_revoked(error):
            # 网关明确说「会话已被吊销」时，额度复探只会再撞一次 401，且复探
            # 失败会保持 DEAD，不会改变处置。跳过这次白打的请求：会话族已死，
            # 唯一动作是重新登录（且重登后仍可能被上游风控再次撤销）。
            return kind
        if self._quota_exhausted(credential_id, provider_id):
            return ErrKind.CREDIT
        if kind is not ErrKind.DEAD:
            # 无余额字段的渠道（codearts）：400 / INVALID 也可能是积分耗尽，
            # 现场复探一次；探明 0 就按耗尽收口（CREDIT）。（#352）
            if await self._probe_quota_now(credential_id, provider_id):
                return ErrKind.CREDIT
            return kind
        return _dead_as_credit(
            quota_exhausted=await self._probe_quota_now(credential_id, provider_id))

    async def _probe_quota_now(self, credential_id: str,
                               provider_id: str) -> bool:
        """DEAD 现场复探该凭证额度，写回后按**新鲜证据**再判是否耗尽。

        为什么必须现场探：officeAce 积分耗尽写成 `401 APIG.1009`（与 AppKey
        真坏同文案），判据只能是额度证据；而周期探额 60 分钟一轮，重负载下几十
        个请求几分钟就能把剩余积分烧光——401 到达时库里往往还是正数，
        `_dead_as_credit` 收不了口（实测 2026-11-03：三条凭证 07:39/08:00/08:25
        被硬禁用，401 前最后一次探额分别是 56.66 / 100 / 51.37，复探立刻为 0）。

        探测能力缺失（provider 没有 `probe_quota`）、凭证取不到（并发删除 /
        解不开）、或探测本身失败，都返回 False＝保持 DEAD：宁可硬禁用一条额度
        不明的凭证，也不能把「AppKey 真坏了」静默成「等签到」。`probe_failed`
        的结果不入库，免得把已探明的正数被一次网络抖动抹成未知。

        **同号并发去重**：积分烧光时同一凭证会同时收到多个 401，逐个去探等于
        对同一账号并发打 N 次订阅接口。`DEAD_QUOTA_PROBE_TTL_SECONDS` 内复用
        最近一次结论；复探出 0 时立刻写回额度，后续请求在 `_quota_exhausted`
        就短路，不会走到这里。
        """
        now = time.monotonic()
        cached = self._dead_quota_probes.get(credential_id)
        if cached is not None and now - cached[0] < DEAD_QUOTA_PROBE_TTL_SECONDS:
            return cached[1]
        exhausted = await self._probe_quota_uncached(credential_id, provider_id)
        self._dead_quota_probes[credential_id] = (time.monotonic(), exhausted)
        return exhausted

    async def _probe_quota_uncached(self, credential_id: str,
                                    provider_id: str) -> bool:
        """`_probe_quota_now` 的实际探测体（不看去重缓存）。"""
        provider = self._deps.providers.get(provider_id)
        probe = getattr(provider, "probe_quota", None)
        if probe is None:
            return False
        data = self._safe_credential_data(credential_id)
        if data is None:
            return False
        try:
            # 出口 IP 粘性：复探与推理必须走同一出口（见 provider/proxy.py）
            with credential_scope(credential_id):
                quota = await probe(data)
        except Exception as error:  # noqa: BLE001 - 探测失败＝证据仍不明
            logger.warning("DEAD 现场复探额度失败（凭证 %s）: %s",
                           credential_id, _error_detail(error))
            return False
        if not quota.probe_failed:
            self._deps.credentials.save_quota(credential_id, quota)
        return self._quota_exhausted(credential_id, provider_id)

    def _select(self, target: ModelTarget, tried: set[str],
                affinity_id: str | None = None) -> str | None:
        """按模型收窄候选 → 过滤该模型上被冷却的凭证 → 粘性/pin/排序选号。

        模型冷却按凭证所属上游的原始模型名登记（见 `_model_scope`），
        因此逐凭证查自己的那份名字：同一账号在不同上游的大小写可能不同。
        未命中冷却时查询恒为空，代价可忽略。

        **候选渠道只信模型目录**（`_narrow_providers` 的收窄结果，即模型
        对应缓存列表）：目录登记了该模型的渠道全部不可用时直接判「无可用
        凭证」，不再放宽到没登记它的渠道——那只是拿请求逐个渠道试错。
        实测（2026-10-10 `longcat-2.5-preview`）：目录里只有 zen 登记它，
        zen 匿名免费层 429 让虚拟凭证进 60s 账号级冷却后，旧逻辑每次请求都
        放宽扇出到 CB/TRAE/kilo/CodeArts，各回 11102/4001/401/404——客户端
        拿到误导性的 400 而非「该渠道暂时不可用」，还给 CodeBuddy 写下 6
        小时起步的 (凭证, 模型) 负缓存。目录证不了归属时（模型不在任何渠道
        的登记表里）`_narrow_providers` 本就放行全部候选，不存在「漏试真正
        持有它的新渠道」——模型列表 TTL 300s + 后台兜底刷新即新鲜度上限。
        """
        registered = self._registered(target)
        if not registered:
            raise NoProviderForModel(f"no provider registered for model {target.model!r}")
        now = int(time.time())
        # 同一请求内复用已有快照；无作用域（自检 / 单测直接调用）现取一份。
        scope = self._scope()
        usable = self._selectable(scope.all_rows(registered), target, now, scope)
        if not usable:
            return None
        return self._choose(usable, target, tried, affinity_id, now)

    def _choose(self, usable: list, target: ModelTarget, tried: set[str],
                affinity_id: str | None, now: int) -> str | None:
        """在可用的候选里选号，并处理冷却到期的**半开探测**。

        候选集里「冷却刚过期」的凭证（`cooling_until <= now`，库里那一行还没
        被留存任务清掉）不直接回池，而是先只放 1 个请求：探测位被别的请求
        占着就换下一个号；没有别的号时按「无可用」返回（客户端重试）。探通
        后的 `RECOVERED_TTL_SECONDS` 内正常放行，避免刚恢复的号被逐个排队。
        只有被选中的候选才会占用探测位——未选中的请求不占，也就不会泄漏。
        """
        guard = self._deps.half_open
        while usable:
            credential_id = (self._sticky(usable, tried, affinity_id)
                             or self._deps.scheduler.select(
                                 usable, tried, now,
                                 cost_ranks=self._cost_ranks(target.model),
                                 latency_ranks=self._latency_ranks(target.model)))
            if credential_id is None:
                return None
            if guard is None:
                return credential_id
            candidate = next(c for c in usable
                             if c.credential_id == credential_id)
            key = self._half_open_key(candidate, target, now)
            if key is None or guard.recovered(key):
                return credential_id
            if guard.acquire(key):
                self._pending_probe[credential_id] = key
                return credential_id
            # 探测位被占：本次请求换别的号，别跟着一起撞刚解冻的账号
            usable = [c for c in usable
                      if c.credential_id != credential_id]
        return None

    def _cost_ranks(self, model: str) -> dict[str, float] | None:
        """当前模型的成本档：`{credential_id: 实测单价}`；关闭/未装配则 None。

        归一模型名与成功统计行写入的 `model` 列同口径，聚合才能对上同一批样本。
        聚合层自带短 TTL 缓存，这里只负责一次字典查询，选号热路径零额外开销。
        开关每次现读（`live`），管理台热更后下一个请求即生效；关闭时直接返回
        None，连聚合层都不查——排序退回到原链，与改动前逐字节一致。
        """
        source = self._deps.cost
        if source is None or not live(self._deps.cost_enabled)():
            return None
        return source.unit_cost_for(model)

    def _latency_ranks(self, model: str) -> dict[str, float] | None:
        """当前模型的延迟档：`{credential_id: p50 毫秒}`；关闭/未装配则 None。

        归一模型名与成功统计行写入的 `model` 列同口径，聚合才能对上同一批样本。
        聚合层自带短 TTL 缓存，这里只负责一次字典查询，选号热路径零额外开销。
        开关每次现读（`live`），管理台热更后下一个请求即生效；关闭时直接返回
        None，连聚合层都不查——排序退回到原链，与改动前逐字节一致。
        """
        source = self._deps.latency
        if source is None or not live(self._deps.latency_enabled)():
            return None
        return source.p50_for(model)

    def _half_open_key(self, candidate, target: ModelTarget,
                       now: int) -> tuple[str, str] | None:
        """该候选是否处在「冷却已过期」的半开窗口；是则返回探测键。

        账号级优先于模型级：账号级冷却覆盖全部模型，先恢复它。`scope` 用
        上游原始模型名，与 `credential_model_cooldowns` 的登记键一致。
        """
        credential_id = candidate.credential_id
        cooling = candidate.cooling_until
        if cooling is not None and cooling <= now:
            return (credential_id, "")
        scope = self._model_scope(candidate.provider, target.model)
        model_until = candidate.model_cooling_until(scope)
        if model_until is not None and model_until <= now:
            return (credential_id, scope)
        return None

    def _selectable(self, candidates: list, target: ModelTarget, now: int,
                    scope: _CandidateSnapshot | None = None) -> list:
        """按「该凭证所属上游的原始模型名」过滤出当前可选的候选。

        顺手把**当前模型**的消耗倍率按渠道注进候选快照（free-tier 优先档的
        数据源，见 Scheduler.select）。候选集（就是 `_select` 按模型目录
        收窄后的那些渠道）在此一次注入。

        另按限额护栏二次过滤（`deps.limits`，未装配则跳过）：被限额停用的
        凭证**只剩它时**会走到「无可用凭证」503——与「全部因模型级冷却」区分，
        后者仍报 model_unavailable（限额是账号级原因，换个模型也未必能用）。

        再按在途租约过滤（`deps.inflight`，未装配则跳过）：并发已达上限的
        凭证本轮不参与选号，避免把单账号打进上游限流/封号。同一份在途计数
        顺手注入候选快照（`Candidate.inflight`），供调度器做「最少连接」负载
        均衡——未装配时恒为 0，排序退回原链。

        最后扣掉**本请求自己刚写进库**的冷却/禁用（候选快照的本地排除集合）：
        快照行里的 `cooling_until` 是请求开始时的值，不扣的话本请求刚打冷却的
        号会在同一请求里被再选一次（旧实现靠每次重读库来避免这点）。

        已探明额度耗尽（`Candidate.exhausted`，#352）的凭证：只要池里还有没耗尽的
        候选就排除它（与「冷却中」同属「现在不该打上游」）；池里全是耗尽号时
        保留它们（详见下方 `selected` 处的注释）。
        """
        rates = self._model_rates(target)
        guard = self._deps.limits
        inflight = self._deps.inflight
        scope = self._scope() if scope is None else scope
        endpoint_blocked = {
            provider for provider, (until, _hits) in self._endpoint_blocked.items()
            if until > now
        }
        selected = [
            c for c in candidates
            if c.provider not in endpoint_blocked
            and c.is_selectable(now, self._model_scope(c.provider, target.model))
            and not scope.penalized(c.credential_id,
                                    self._model_scope(c.provider, target.model), now)
            and (guard is None or not guard.blocked(c, target.model))
            and (inflight is None or not inflight.blocked(c.credential_id))
        ]
        # 已探明额度耗尽（`quota_remaining <= 0`，#352）：只要还有没耗尽的候选，
        # 就把耗尽号排除，避免反复撞上游 400；池里全是耗尽号时保留它们去试一次
        # （让请求以额度错误收口并冷却到次日，见 `Scheduler.select` 同段注释）。
        if any(not c.exhausted for c in selected):
            selected = [c for c in selected if not c.exhausted]
        if inflight is not None:
            selected = [replace(c, inflight=inflight.count(c.credential_id))
                        for c in selected]
        if not rates:
            return selected
        return [
            replace(c, credit_rate=rates[c.provider]) if c.provider in rates else c
            for c in selected
        ]

    async def _wait_model_rate(self, provider_id: str, model: str) -> None:
        """按 (渠道, 模型) 补足事前间隔（未装配 = 立即返回，零开销）。

        调用点在 `_lease` **之前**：等待期间不占在途名额，否则「模型限速」会
        被误算成「并发已满」，把同号其它模型也一起挤掉。异常绝不上抛——节流
        失败最多是这一次没睡，不影响请求本身。
        """
        limiter = self._deps.model_rate
        if limiter is None:
            return
        try:
            await limiter.wait(provider_id, model)
        except Exception as error:  # noqa: BLE001 - 节流异常不得影响请求
            logger.warning("按模型节流失败（渠道 %s，模型 %s）: %s",
                           provider_id, model, str(error)[:200])

    def _lease(self, credential_id: str) -> None:
        """请求开始：登记一个在途租约（未装配护栏则跳过）。"""
        if self._deps.inflight is not None:
            self._deps.inflight.acquire(credential_id)
        key = self._pending_probe.pop(credential_id, None)
        if key is not None:
            self._probe_leases.setdefault(credential_id, []).append(key)

    def _release(self, credential_id: str) -> None:
        """请求结束（成功/轮换/异常/断开）：释放一个在途租约（幂等）。"""
        if self._deps.inflight is not None:
            self._deps.inflight.release(credential_id)
        keys = self._probe_leases.get(credential_id)
        if keys:
            self._deps.half_open.release(keys.pop())
            if not keys:
                self._probe_leases.pop(credential_id, None)

    def _drop_probe(self, credential_id: str) -> None:
        """选中的凭证在真正使用前被淘汰（并发删除/解不开）：归还探测位。"""
        key = self._pending_probe.pop(credential_id, None)
        if key is not None:
            self._deps.half_open.release(key)

    def _confirm_probe(self, credential_id: str | None) -> None:
        """请求成功：该号若在探测中则标记「已恢复」，后续请求不再排队。"""
        if credential_id is None:
            return
        keys = self._probe_leases.get(credential_id)
        if keys:
            self._deps.half_open.confirm(keys[-1])

    def _note_upstream_error(self, credential_id: str, kind: ErrKind,
                             provider_id: str, model: str,
                             error: Exception | None = None, *,
                             username: str, started: float,
                             retry_at: int | None = None) -> bool:
        """对一次上游错误作出反应：记账 + 落库（DEAD/RESTRICTED 另落一条统计）。
        REQUEST / CONTEXT / NETWORK 类零动作。

        返回值 = **本次是否落了尝试级明细**（仅 DEAD/RESTRICTED 为真）。调用方
        据此在轮换耗尽时跳过收尾行，避免同一个请求在 `requests` 里被算两次、
        Key 配额被扣两次。

        请求级/上下文错误（11101 请求体坏 / 11115 上下文超限 / 11128 渠道风控 /
        11135 图片无效）不是账号的问题：冷却或累计错误数都会在阈值处把健康
        凭证踢掉。
        也绝不落库——save_error 会把已有 cooling_until 写成 NULL，
        等于顺手解掉别的错误留下的冷却。调用方只换号重试。

        **DEAD / RESTRICTED 额外落一条明细**：硬禁用只写 `credentials.disabled`，
        归因卡片读的是 `usage_events`，不落明细就完全看不到（实测 2026-10-23
        officeace 两次 401 `AppKey or AppSecret is invalid` 在统计页零痕迹）。
        **每次尝试**落一行，换号成功后由 `errors()` 的 `rescued` 标为「已救回」。
        其他分类（SOFT / CREDIT / PLAN / MODEL）不在此落行——它们每次请求可能
        触发多次，落行会把明细表灌满噪声；这些请求的失败由轮换耗尽时的收尾行
        覆盖，收尾行的类型取**最后一次错误的真实归因**（见 `_exhaust_error_type`）。

        **换号耗尽时收尾行不再落**（调用方看返回值）：否则一次请求两行，
        `usage_hourly.requests` 虚高、成功率虚低，按 Key 计的日请求额度也会
        被扣两次。DEAD 尝试行已经是这次失败的完整归因。

        `error` 带 `retry_at` 时（上游 `Retry-After`，见 provider.base）交给
        调度器在**该错误分类的作用域**内覆盖冷却时长；缺失/过去时刻回落常量。
        """
        if kind in NO_PENALTY_KINDS:
            # REQUEST / CONTEXT / NETWORK 不是账号的问题：不冷却、不累计、
            # 不落错写库。NETWORK 是本机 DNS/连接失败，惩罚凭证会把一次网络
            # 抖动放大成整池「无可用凭证」。也绝不落库——save_error 会把已有
            # cooling_until 写成 NULL，等于顺手解掉别的错误留下的冷却。
            return False
        if self._deps.half_open is not None and kind is not ErrKind.QUEUE:
            # 又记了一次错误 → 之前「已探通」的结论作废，下次到期重新半开。
            # QUEUE 是「等几秒原号重开」，不是凭证故障，不必重置。
            scope = self._model_scope(provider_id, model)
            self._deps.half_open.reset(credential_id, "")
            self._deps.half_open.reset(credential_id, scope)
        now = int(time.time())
        moment = retry_at if retry_at is not None else getattr(error, "retry_at", None)
        outcome = self._deps.scheduler.note_error(
            self._candidate_or_none(credential_id, provider_id),
            kind, now,
            model=self._model_scope(provider_id, model),
            retry_at=moment)
        if kind is ErrKind.DEAD:
            # 401/403 不都是 session 过期：11140 是账号被上游风控限制，管理台
            # 看到 "session dead" 会误以为是重登能解决的事。原因由 provider 识别。
            outcome = replace(outcome, disabled_reason=self._disabled_reason(provider_id, error))
        self._deps.credentials.save_error(credential_id, outcome)
        # 本请求刚写进库的惩罚就地记进候选快照的本地排除集合：同一请求的下一次
        # 重试不能再选它（快照行还是请求开始时的旧值）。见 `_CandidateSnapshot`。
        if (scope := self._mutable_scope()) is not None:
            scope.exclude(credential_id, outcome)
        if kind is ErrKind.RESTRICTED:
            # 同渠道短时间**第二个不同凭证**受限 → 整渠道暂停
            # （见 `_pause_provider_on_burst`）。必须在这里做而不是调用方：
            # 流式/非流式两条路径都汇到这里。
            self._pause_provider_on_burst(provider_id, credential_id)
        if kind not in (ErrKind.DEAD, ErrKind.RESTRICTED):
            return False
        self._deps.record(
            username=username, provider=provider_id, credential_id=credential_id,
            model=model, ok=False, error_type=_error_type_for(kind),
            latency_ms=_elapsed_ms(started))
        return True

    def _record_unclassified_failure(self, *, username: str, provider_id: str,
                                     credential_id: str, model: str,
                                     started: float, error: Exception,
                                     state: _StreamState | None = None) -> None:
        """未归类异常（`_classify` 返回 None）的**留痕**行。

        这类异常会一路逃到 `stream_guarded` 变成 500 `internal_error`：无法
        判断是账号 / 上游 / 本机哪一侧的问题，所以**不冷却凭证**（惩罚一个
        完全健康的号只会把一次上游抖动放大成整池不可用）；但也绝不能不留
        记录——归因面板看不到，已出帧的 token（上游可能已真实计费）全部漏记。
        字段口径与 `_record_success` / 收尾行保持一致。
        """
        usage = state.translator.usage if state is not None else None
        self._deps.record(
            username=username, provider=provider_id, credential_id=credential_id,
            model=model, ok=False,
            # kind 为 None 时 `_failure_type` 落到受控兜底值 `unclassified_error`：
            # 与真正的协议违规（`upstream_protocol`）分开——本机未预期异常
            # （磁盘满、句柄耗尽等 OSError）与「上游响应坏」在归因面板上
            # 不能同型，否则运维只会一律去查上游。
            error_type=_failure_type(None, error),
            **_usage_fields(usage),
            latency_ms=_elapsed_ms(started))

    def _pause_provider_on_burst(self, provider_id: str, credential_id: str) -> None:
        """同渠道窗口内第二个**不同凭证**被上游限制 → 整渠道冷却。

        单号 2h 冷却只挡住这一个号：下一个请求会挑同渠道另一个号继续撞，
        每次都在上游留一条风控记录（实测 08:21 一次请求连打 3 个号、08:38
        再来一轮，08:41 新号 3 分钟就被封）。**另一个号**也在窗口内中招，
        才说明是整批同源账号，此时该渠道整体退避才是止损。

        两道判据，缺一不可：

        1. 「窗口内不同凭证的个数」而不是「命中次数」：同一个号重复中招不算
           整批同源（它已被单号冷却挡住），只按命中次数升级会让单一凭证 /
           单一租户的两个连续请求把整渠道暂停——那是跨用户的停服面；
        2. 中招的不同凭证数必须**等于该渠道当前可用凭证总数**：3 个号里中 2 个
           仍有号可用（2026-12-01 20:36 实测第三个号 3 秒后照常 200），把渠道
           整体停掉只会把健康号一起闲置。只有「全部号都中招」才够格说整批同源。

        暂停时长按渠道分档（`RESTRICTED_PROVIDER_PAUSE_BY_PROVIDER`）：上游按
        整批定性的渠道才值 24h，账号级风控的渠道 1h 即可（见常量注释）。
        """
        now = int(time.time())
        window_start, hit = self._restricted_hits.get(provider_id, (now, set()))
        if now - window_start > RESTRICTED_BURST_WINDOW_SECONDS:
            # 窗口过期：重新开窗，别把上一轮的号算进本轮
            window_start, hit = now, set()
        hit.add(credential_id)
        self._restricted_hits[provider_id] = (window_start, hit)
        if len(hit) < RESTRICTED_BURST_CREDENTIALS:
            return
        # 渠道当前可用凭证总数（启用且未硬禁用）：只有全部中招才是「整批同源」。
        # 读库失败时保守地**不**升级——误停整渠道比少停一次的代价大得多。
        try:
            pool = self._deps.credentials.candidates(
                providers=[provider_id], selectable_only=True)
        except Exception:  # noqa: BLE001 - 读不到池子就不升级，见上
            logger.warning("渠道 %s 整批暂停判定读池失败，跳过本次升级", provider_id,
                           exc_info=True)
            return
        if len(hit) < len(pool):
            return
        pause = RESTRICTED_PROVIDER_PAUSE_BY_PROVIDER.get(
            provider_id, RESTRICTED_PROVIDER_PAUSE_SECONDS)
        until = now + pause
        paused = self._deps.credentials.cool_provider(provider_id, until=until)
        # 本地镜像：同请求的后续重试不该再从这条渠道里挑号（快照行还没被推后）
        if (scope := self._mutable_scope()) is not None:
            scope.exclude_provider(provider_id, until=until)
        logger.warning(
            "渠道 %s 在 %d 秒内被 %d 个凭证相继受限：整渠道暂停 %d 秒（%d 条凭证）",
            provider_id, now - window_start, len(hit),
            RESTRICTED_PROVIDER_PAUSE_SECONDS, paused)

    def _handle_restricted(self, *, provider_id: str, credential_id: str,
                           model: str, error: Exception, username: str,
                           started: float, attributed: bool,
                           tried: set[str]) -> bool:
        """账号被上游风控限制的统一处置：记错误 + 跳过整个渠道。

        四个调用点（流式 HTTP / 流式信封 / 非流式 HTTP / 非流式聚合）共用：
        处置必须一致，散着写很容易只改一处（历史教训：信封路径跳渠道而 HTTP
        路径继续换号，同一个号被反复拿去撞上游）。首号长冷却、同渠道**全部**
        凭证也中招时升级整渠道暂停（时长按渠道分档），都在
        `_note_upstream_error` 内。

        日志只打**受控标识**（业务码 / 状态码 / 异常类名，见
        `_restricted_summary`）：上游 body 可能回显用户内容或请求回显，与
        prefix_debug「只记摘要」的口径一致。返回调用方新的 `attributed`。
        """
        logger.warning("上游 %s 限制账号（凭证 %s 跳过该渠道）: %s",
                       provider_id, credential_id, _restricted_summary(error))
        self._skip_provider(provider_id, tried)
        return self._note_upstream_error(
            credential_id, ErrKind.RESTRICTED, provider_id, model, error,
            username=username, started=started) or attributed

    def _handle_endpoint(self, *, provider_id: str, credential_id: str,
                         error: Exception, tried: set[str]) -> None:
        """渠道端点级拒绝（TRAE `llm_utils_chat` 的 4011）：跳过该渠道，不罚号。

        与 `_handle_restricted` 的差别只在**惩罚**：ENDPOINT ∈ NO_PENALTY_KINDS，
        `note_error` 零动作（不冷却、不累计、不写 `credentials`），所以这里不调
        `_note_upstream_error`。为什么必须跳过整个渠道：4011 是通路的拒绝
        （同池零消耗的冷号同样被拒，见 issue #205），同渠道每个号都会回同一条，
        逐个换号只会把一次上游拒绝复制成 N 次尝试、并把整池写进冷却。
        """
        now = int(time.time())
        previous_until, hits = self._endpoint_blocked.get(provider_id, (0, 0))
        hits = hits + 1 if previous_until > now else 1
        duration = min(ENDPOINT_BACKOFF_SECONDS * (2 ** min(hits - 1, 5)),
                       ENDPOINT_BACKOFF_MAX_SECONDS)
        self._endpoint_blocked[provider_id] = (now + duration, hits)
        logger.warning(
            "上游 %s 端点限流（凭证 %s 跳过该渠道，不罚号，%ds 内不再调度）: %s",
            provider_id, credential_id, duration, _restricted_summary(error))
        self._skip_provider(provider_id, tried)

    def _disabled_reason(self, provider_id: str, error: Exception | None) -> str:
        """DEAD 的可操作原因：交由 provider 识别上游点名的账号级限制。

        识别不到返回空串，落库回落到历史的 "session dead"。只接受 `bytes`
        的 `body`（`UpstreamHTTPError.body`）：流内错误 / 传输异常没有 body，
        自然回落，不会把上游正文写进管理台字段。
        """
        body = getattr(error, "body", None)
        if not isinstance(body, bytes):
            return ""
        resolver = getattr(self._deps.providers.get(provider_id),
                           "disabled_reason", None)
        if not callable(resolver):
            return ""
        return str(resolver(
            body,
            www_authenticate=getattr(error, "www_authenticate", None),
        ) or "")

    def _queue_wait(self, retry_after: float | None, emitted: bool,
                    rounds: int) -> float | None:
        """排队信号 → 本轮等待秒数；不该重开时返回 None（调用方降级为 SOFT）。

        三条约束：

        - **已出帧不重开**：半截输出不可回滚，重开会把两个号的内容拼进同一条
          回复。此时返回 None，让调用方按 SOFT 收尾。
        - **轮次上限**：`QUEUE_MAX_ROUNDS` 用尽后返回 None，否则持续排队的
          上游会把客户端连接吊死到它自己的超时。
        - **单轮封顶**：上游可能点名「2 小时后再来」，照等等于把请求挂死；
          按 `QUEUE_MAX_WAIT_SECONDS` 封顶，超了先等一轮再说。
        """
        if emitted or rounds >= QUEUE_MAX_ROUNDS:
            return None
        wait = QUEUE_DEFAULT_WAIT_SECONDS if retry_after is None else float(retry_after)
        return min(max(wait, 0.0), QUEUE_MAX_WAIT_SECONDS)

    def _note_queue_wait(self, credential_id: str, provider_id: str, model: str,
                         wait: float, *, username: str, started: float) -> None:
        """排队等待期间给凭证记一段短冷却（issue #359）。

        上游已明确排队时，同渠道其它请求不应继续选中这条凭证撞上游；但**当前
        请求**仍通过 `pinned` 在原号上等待重开，`pinned` 跳过选号，不受冷却
        影响。冷却长度就是本轮实际等待（已被 `QUEUE_MAX_WAIT_SECONDS` 封顶），
        所以等待结束后自然到期，不会把刚成功的号多锁一段时间。
        """
        if wait <= 0:
            return
        now = int(time.time())
        self._note_upstream_error(
            credential_id, ErrKind.QUEUE, provider_id, model, None,
            username=username, started=started,
            retry_at=now + max(1, int(math.ceil(wait))))

    def _plan_queue_restart(
        self, retry_after: float | None, *, emitted: bool, rounds: int,
        attempts: int, provider_id: str, credential_id: str,
        credential_data: dict[str, Any],
    ) -> _QueueRestart | None:
        """排队信号 → 重开计划；不该重开时返回 None（调用方降级为 SOFT）。

        四个入口（流式事件 / 流式异常 / 非流式 `_Queued` / 非流式异常）原本各
        写一份「计数 + 记 pinned + 打日志」，收敛到这里保证四处的预算口径一致：

        - `attempts -= 1`：排队不是「换号尝试」。不归还的话三次排队就把
          `max_rotate` 吃满，请求直接 503。
        - `pinned` 记下被点名的凭证，下一轮跳过 `_pick` 直接用——否则可能选到
          别的号，排队语义就丢了。
        """
        wait = self._queue_wait(retry_after, emitted, rounds)
        if wait is None:
            return None
        rounds += 1
        logger.info("上游 %s 排队中（凭证 %s，第 %s/%s 轮），%.1fs 后原号重开",
                    provider_id, credential_id, rounds, QUEUE_MAX_ROUNDS, wait)
        return _QueueRestart(wait=wait, rounds=rounds, attempts=attempts - 1,
                             pinned=(credential_id, credential_data))

    def _model_scope(self, provider_id: str, model: str) -> str:
        """冷却表登记的模型名：用上游原始名（与 provider 实际调用的名字一致）。"""
        return self._upstream_model(provider_id, model)

def _can_reopen_same_account(error: Exception | None, kind: ErrKind | None,
                             emitted: bool, state: _StreamState) -> bool:
    """首字前同号重开一次（保前缀缓存）的判定。

    只在尚未向客户端写出任何帧时放行：已出帧绝不能重开（半截输出不可回滚）。
    每链项只有一次预算（`state.reopen_retried`）。仅认可安全重试的链路瞬态：
    - `_StreamTimeout` 仅限 `first_event`（尚未出帧重新计时重开；`idle` 属于
      已出帧语义，绝不放行）；
    - 其它 SOFT / NETWORK 异常（429 等软失败、传输层瞬态、本机 DNS/连接失败）。
    内容拒绝 / 无效请求 / 排队 / DEAD / RESTRICTED / ENDPOINT / INVALID 等原有
    分支优先级在此函数之前，不能误判成同号重开。
    """
    if emitted or state.reopen_retried:
        return False
    if isinstance(error, InvalidRequest):
        return False
    if error is not None and _content_rejection_reason(error) is not None:
        return False
    if isinstance(error, _StreamTimeout):
        return error.phase == "first_event"
    return kind in (ErrKind.SOFT, ErrKind.NETWORK)


@dataclass(slots=True)
class _StreamState:
    """流式轮换过程中需要跨尝试保留的状态（统计用）。"""

    translator: StreamSink
    started: float
    username: str
    provider: str = "-"
    credential_id: str | None = None
    affinity_id: str | None = None
    _first_byte_at: float | None = None
    # 已记账标记：断开分支防与正常成功路径重复记账
    recorded: bool = False
    # 流式超时的截止时刻（monotonic）：None = 下一次取事件时重新计时。
    # 只被数据事件重置（见 `_is_data_event`），跨尝试由 _stream_loop 显式清空
    deadline: float | None = None
    # 本次尝试输出的正文字符数：成功时与上游上报的 output_tokens 对账，
    # 比例离谱说明上游静默换了模型/截断（见 `_check_usage_consistency`）
    content_chars: int = 0
    # 本次尝试是否见过终态事件（FINISH）：正常结束必须见过；没见过说明上游
    # 连接正常关闭但响应不完整（见 `_record_success` 的 truncated 口径）
    saw_finish: bool = False
    # 本次尝试 FINISH 事件携带的 finish_reason（原始值，按尝试重置）；
    # `_abnormal_finish_reason` 据此判定异常结束（见 ABNORMAL_FINISH_REASONS）
    finish_reason: str | None = None
    # 上游自报的模型名（首个带 model 的事件）：只用于「静默替换」观测
    observed_model: str | None = None
    # 本次尝试是否产出过任何非空输出（正文 / 思考 / 工具调用 / 用量）。
    # 与 `content_chars` 分开：后者只数正文，工具调用/思考不该被当成「空回复」。
    saw_output: bool = False
    # 「收下请求却零输出」已同号重试过（每链项只重试一次，见 `_stream_loop`）
    empty_retried: bool = False
    # 首字前链路瞬态已同号重开过（每链项只重开一次，与 empty_retried 分开计数）
    reopen_retried: bool = False
    # 本次尝试发往上游的输入 token 估算（`engine.compress.estimate_messages`）：
    # 落库为 `usage_events.input_tokens_estimate`，与真实 `input_tokens` 的比值
    # 用于按 (渠道, 模型) 校准压缩预算（issue #331）。None = 未计算（无 messages）
    input_estimate: float | None = None

    def mark_first_byte(self) -> None:
        if self._first_byte_at is None:
            self._first_byte_at = time.monotonic()

    def ttfb_ms(self) -> int | None:
        if self._first_byte_at is None:
            return None
        return int((self._first_byte_at - self.started) * 1000)


def _elapsed_ms(started: float, end: float | None = None) -> int:
    return int(((end if end is not None else time.monotonic()) - started) * 1000)


def _is_data_event(event: Event) -> bool:
    """该事件是否算「数据」（重置流式空闲计时）。

    只认真正推进响应的帧：正文 / 思考 / 工具调用 / usage / 结束。空事件
    （所有载荷字段都为空的 delta）与流内 error 都不算——否则上游只要每
    N 秒发一个空 delta，空闲计时就永远不触发，超时形同虚设。
    """
    if event.kind in (EventKind.CONTENT, EventKind.REASONING):
        return bool(event.content)
    if event.kind is EventKind.TOOL_CALLS:
        return bool(event.tool_calls)
    if event.kind is EventKind.USAGE:
        return event.usage is not None
    return event.kind is EventKind.FINISH


# data URL 的 mime 段：`data:image/png;base64,...`。大小写不敏感（上游/客户端
# 两种写法都见过），`;` 前的部分才是 mime。
_DATA_URL_MIME = re.compile(r"^data:([^;,]+)", re.IGNORECASE)


def _image_mimes(payload: dict[str, Any]) -> list[str]:
    """载荷里所有 `image_url` 的 data URL mime（小写），按出现顺序。

    只看 `messages[].content[]` 的 `image_url` 块：那是三个入站协议（chat /
    anthropic / responses）归一后的唯一图片形态。`tools` 侧不看——11133 的
    tools 语义由上游 schema 裁决，本仓不复制一份校验。

    必须遍历**全部**图片：多图混合载荷（如 png 在前、tiff 在后）若只校验第一
    张就会整体放行，把上游不收的格式放出去。畸形块静默跳过（宽松透传，交
    上游裁决）。
    """
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return []
    mimes: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else None
            if not isinstance(url, str):
                continue
            match = _DATA_URL_MIME.match(url)
            if match is not None:
                mimes.append(match.group(1).strip().lower())
    return mimes


def _event_kind(event: Event) -> ErrKind:
    """流内 error 事件的业务分类：provider 解析时已定（Event.error_kind）。

    缺失（无码事件 / 测试桩未带分类）按 OTHER 处理。口径与
    `UpstreamStreamError.kind()` 共用 `event_error_kind`，避免两处兜底漂移。
    """
    return event_error_kind(event)


# 上游把「未指定/自动路由」回显成这些占位名（实测 Qoder 每帧都回 `auto`）：
# 占位名不构成「替换」证据，忽略，否则每条请求都刷一条假告警。
_MODEL_PLACEHOLDERS = frozenset({"auto", "default", "unknown", "none"})
# 部署端点 ID（trae 实测回 `ep-20261020194436-p4fjc`）不含模型信息，同样不是
# 「换成了别的模型」的证据；不识别会把每条 trae 请求都记成疑似替换。
_DEPLOYMENT_MODEL_ID = re.compile(r"^ep-\d{12,}-[a-z0-9]+$")
# 版本/日期尾缀：`glm-5.2-20261001`、raccoon 的 `sn-deepseek-v4-1-flash-1017`
# 都是同一模型的不同发布号，4 位起才算（避免剥掉 `-7b` 这类参数量）。
_MODEL_RELEASE_SUFFIX = re.compile(r"-\d{4,}$")


def _normalize_model_id(name: str) -> str:
    """把模型名归一成可比较形式；返回 `""` 表示「没有可比信息」。

    渠道命名习惯不同，直接比较会满屏假告警（实测 raccoon/trae 的告警里
    1481 条全是这一种）：厂商前缀 `sn-`、点号转连字符
    （`deepseek-v4.1-flash` vs `sn-deepseek-v4-1-flash-1017`）、发布号尾缀。
    归一只做这些**无损**变换，不猜别名——真换成别的模型（如 `glm-5.2` →
    `glm-4.6`）归一后仍不构成前缀关系，照样命中。
    """
    value = name.strip().lower()
    if not value:
        return ""
    if value.startswith("models/"):
        value = value[len("models/"):]
    if _DEPLOYMENT_MODEL_ID.match(value):
        return ""
    if value.startswith("sn-"):
        value = value[len("sn-"):]
    value = value.replace(".", "-").replace("_", "-")
    while True:
        stripped = _MODEL_RELEASE_SUFFIX.sub("", value)
        if stripped == value:
            break
        value = stripped
    return re.sub(r"-{2,}", "-", value).strip("-")


def _model_mismatch(requested: str, observed: str) -> bool:
    """上游自报模型与请求模型是否「明显不是同一个」。

    两侧先归一（见 `_normalize_model_id`），再按大小写无关的前缀关系判定：
    容忍版本/日期后缀（`glm-5.2` vs `glm-5.2-20261001`）——双向都不构成前缀
    关系才判为不一致，真正的静默替换（换成别的模型）才会命中。
    """
    raw_right = observed.strip().lower()
    if raw_right in _MODEL_PLACEHOLDERS:
        return False
    left = _normalize_model_id(requested)
    right = _normalize_model_id(observed)
    if not left or not right or left == right:
        return False
    return not (left.startswith(right) or right.startswith(left))


# 上游响应「不符合协议」的异常族：统一归 `UPSTREAM_PROTOCOL`（零冷却、不罚号，
# 但调用点必须留痕）。
# 只列协议语义的具体类，**不**放开到 `ValueError` 整体：同为空值错误的
# `InvalidModelName` 自带 `kind()`（INVALID），放开会改掉它的语义。
# 渠道私有的「会话/票据过期」（lingxi `RunExpired`、codearts `_WebCookieExpired`）
# 在各自客户端里实现 `kind()`——engine 不反向依赖具体渠道模块。
_PROTOCOL_VIOLATION_ERRORS: tuple[type[BaseException], ...] = (
    UpstreamProtocolViolation,
    UpstreamReloginRequired,
    SSEFrameTooLarge,
    json.JSONDecodeError,
    UnicodeDecodeError,
)


def _rejection_codes_in_text(text: str) -> set[int]:
    """从任意错误文本里提取内容拒绝码（数字边界收紧，避免请求 id 误命中）。"""
    return {int(match.group(0)) for match in _CONTENT_REJECTION_CODE_RE.finditer(text)}


def _rejection_codes_from_event(event: Event) -> set[int]:
    """error 事件的业务码（int/字符串）与文案里可能携带的内容拒绝码。"""
    codes: set[int] = set()
    error_code = event.error_code
    if error_code is not None:
        parsed = _business_code(error_code)
        if parsed is not None:
            codes.add(parsed)
        if isinstance(error_code, str):
            codes |= _rejection_codes_in_text(error_code)
    message = event.error_message
    if isinstance(message, str):
        codes |= _rejection_codes_in_text(message)
    return codes


def _event_content_rejection(event: Event) -> bool:
    """流内 error 事件是不是可识别的内容拒绝（无 HTTP 状态，按业务码/文案认）。

    CodeBuddy 11128 由 `error_code` 识别；CodeArts 81011 的 `Event.error_code`
    为 None，原始业务码（`InferHub.ModelArts.81011.403`）在 `error_message`
    里，故两处都要看。
    """
    return bool(_rejection_codes_from_event(event) & CONTENT_REJECTION_CODES)


def _content_rejection_reason(error: Exception) -> str | None:
    """错误是否可识别为「上游内容/渠道风控拒绝」；是则返回脱敏标识。

    覆盖 CodeBuddy 11128 与 CodeArts 81011：
    - HTTP 形态必须带 `status == 403`（其余状态保持原分类）；403 在这两家
      分类里原本会落 `DEAD` 硬禁用，必须抢在硬禁用之前识别。体里的数字码
      既可能是 `"code": N`，也可能是字符串业务码（`ModelArts.81011.403`）。
    - 流内形态（`UpstreamStreamError.event`）没有 HTTP 状态，业务码在
      `error_code` 或 `error_message` 中，直接认可。

    其余渠道的 403（lingxi → SOFT 等）没有已核实的内容拒绝语义，返回 None
    保持原分类——宁可漏判让一次普通失败走旧路径，也不误冻结整家渠道。
    """
    event = getattr(error, "event", None)
    codes: set[int] = set()
    if event is not None:
        codes |= _rejection_codes_from_event(event)
    body = getattr(error, "body", None)
    if isinstance(body, (bytes, bytearray)):
        text = body.decode("utf-8", errors="replace")
        codes |= business_codes(text) | _rejection_codes_in_text(text)
    elif isinstance(body, str):
        codes |= business_codes(body) | _rejection_codes_in_text(body)
    status = getattr(error, "status", None)
    if status is not None and status != 403:
        return None
    hit = codes & CONTENT_REJECTION_CODES
    if not hit:
        return None
    return f"code={min(hit)}"


def _business_code(value: object) -> int | None:
    """业务码归一：整数直接用；字符串去掉连字符/非数字后再转（`11-128` → 11128）。"""
    if isinstance(value, int):
        return value
    digits = re.sub(r"\D", "", str(value))
    return int(digits) if digits else None


def _last_usage(events: list[Event]) -> Usage | None:
    """事件流里最后一个 usage（收尾帧才有真值；与成功路径同一口径）。"""
    return next((event.usage for event in reversed(events)
                 if event.kind is EventKind.USAGE and event.usage is not None), None)


def _abnormal_finish_reason(reason: str | None) -> bool:
    """finish_reason 是否命中异常名单（小写 + 去空白归一化后比较）。"""
    return (reason is not None
            and reason.strip().lower() in ABNORMAL_FINISH_REASONS)


def _empty_output(event: Event) -> bool:
    """该事件是否带了「非空输出」（正文 / 思考 / 工具调用 / 用量）。

    只用于判定「收下请求却零输出」：上游回了 FINISH、但全程没有任何正文、
    思考、工具调用，也没上报用量。这类响应在客户端表现为「空回复」，但
    此前被记成成功——健康度不降、不换号、成功率虚高（`10router` `861c6660`
    实测同一现象：0-token 假成功）。
    """
    if event.kind is EventKind.CONTENT or event.kind is EventKind.REASONING:
        return bool(event.content)
    if event.kind is EventKind.TOOL_CALLS:
        return bool(event.tool_calls)
    if event.kind is EventKind.USAGE:
        return event.usage is not None
    return False


def _classify(error: Exception) -> ErrKind | None:
    """上游错误 → ErrKind；不认识的原样上抛（由调用点负责先留痕再上抛）。

    本机网络/DNS 失败（`ConnectError` / `gaierror`）先单独归 `NETWORK`：它不是
    凭证或上游服务的问题，冷却凭证只会把网络抖动放大成「整池无可用凭证」。
    `kind()` 次之（provider 自己按上游错误码语义分类）。之后兜住
    `httpx.TransportError`：连接超时 / 写请求体超时 / 读超时是链路瞬态，
    与具体账号无关，按 SOFT 短冷却换号重试。

    **为什么统一放在这里，而不是让每个 provider 各自包装**：httpx 的传输
    异常会从 `client.stream()` 的 `__aenter__`、`aiter_bytes()`、写请求体
    等多个位置抛出，逐点 `try/except` 必然漏掉其中某个；而且 6 个渠道各写
    一遍，新增渠道还会再漏一次。分类是「传输层失败」这一件事的公共语义，
    放在唯一的错误出口最省也最不容易漏。

    刻意**不**泛化到 `OSError` / `ConnectionError`：文件系统类错误（磁盘满、
    句柄耗尽）也是它们的子类，误判成上游故障会去冷却一个完全健康的凭证。
    `UpstreamTransportError` 自带 `kind()`，已被上面第一段覆盖。

    **`ssl.SSLError` 单独列出**：TLS 层的 record layer failure / 证书链握手
    失败在 anyio 的 `_call_sslobject_method` 里只有 `SSLEOFError` 被转成
    `BrokenResourceError`，其余 `SSLError` 原样上抛（见 anyio/streams/tls.py）。
    它是 `OSError` 子类但**不是** `httpx.TransportError`，落不进上面的判断——
    实测 2026-10-25 15:50 两次 codebuddy_intl 走 7897 代理时 `[SSL] record
    layer failure` 直接逃到 `stream_guarded`，表现为一帧 `internal_error`：
    不换号、不冷却、不记统计，失败归因面板里连痕迹都没有。TLS 中断与读中断
    同属链路瞬态，归 SOFT。仍然只认**具体类**，不放开到 `OSError` 整体。

    **末段兜住「上游响应不符合协议」**（见 `_PROTOCOL_VIOLATION_ERRORS`）：
    它们此前落到 `return None`，调用点直接 `raise`，最终被 `stream_guarded`
    兜成 500 `internal_error`——不冷却、不落 `usage_events`、已出帧的 token
    全部漏记。归 `UPSTREAM_PROTOCOL` 后零冷却（不罚号）但**必须留痕**。
    """
    kind_method = getattr(error, "kind", None)
    if _is_network_error(error):
        # DNS / TCP 连接失败发生在拿到响应之前：本机代理、DNS、网络切换都可能
        # 造成，与账号额度、上游限流无关。优先于 provider 的 kind()，否则被
        # 包成 `UpstreamTransportError`（固定 SOFT）时仍会冷却健康凭证。
        return ErrKind.NETWORK
    if callable(kind_method):
        return kind_method()
    if isinstance(error, (httpx.TransportError, ssl.SSLError)):
        return ErrKind.SOFT
    if isinstance(error, _PROTOCOL_VIOLATION_ERRORS):
        return ErrKind.UPSTREAM_PROTOCOL
    return None


def _restricted_summary(error: object) -> str:
    """受限错误的**受控标识**：上游业务码 / HTTP 状态码 / 异常类名。

    不给上游正文：`error_message` / `body_hint` 可能是回显的用户内容或被上游
    回显的请求片段，与 `_error_summary`（对外文案）同一口径，只是这条进服务端
    日志。正常输入必然命中前两支（信封事件带 `error_code`，`UpstreamStreamError`
    经 `.event` 取码，HTTP 错误带 `status`），末支只兜住测试桩等无码对象。
    """
    code = getattr(getattr(error, "event", error), "error_code", None)
    if code:
        return f"code={code}"
    status = getattr(error, "status", None)
    if isinstance(status, int) and status > 0:
        return f"status={status}"
    return f"kind={type(error).__name__}"


def _error_detail(error: Exception | None) -> str:
    """服务端日志用的错误描述：`异常类名: 消息`。

    为什么不能只 `%s` 格式化异常：`httpx` 的传输异常经常 `str()` 为空
    （`Server disconnected without sending a response.` 之外的大量读超时 /
    写超时都是空串），日志只剩「kind=soft）: 」，排障时分不清是读断、写超时
    还是连接重置（实测 2026-10-23 codebuddy_intl 两次 158s/162s 的 SOFT 错误
    都是空正文）。类名本身不含用户数据与上游正文，与既有 `body_hint` 截断
    正文的口径一致，只进服务端日志。
    """
    if error is None:
        return "-"
    name = type(error).__name__
    text = str(error)
    return f"{name}: {text}" if text else name


def _error_summary(error: Exception | None) -> str:
    """对外错误文案里的错误标识：**只给受控分类，不回显上游正文**。

    上游错误体可能包含上游内部 schema、请求回显，甚至（若上游回显请求头）
    credential/token 片段；透传给任意 API 消费者等于信息泄露。完整正文只进
    服务端日志（见各 provider 的 warning）。这里给调用方可据以行动的短标识：
    HTTP 状态码 / 上游业务码 / 异常类名。
    """
    if error is None:
        return ""
    summary = getattr(error, "summary", None)
    if isinstance(summary, str) and summary:
        return summary
    status = getattr(error, "status", None)
    if isinstance(status, int) and status > 0:
        return f"upstream status {status}"
    code = getattr(error, "error_code", None)
    if code:
        return f"upstream code {code}"
    return type(error).__name__


def _unavailable_message(last_error: Exception | None) -> str:
    """503 文案：带上最后一次错误的**受控标识**便于排查（不回显上游正文）。"""
    message = "all credentials unavailable"
    summary = _error_summary(last_error)
    if summary:
        message += f": {summary}"
    if _is_account_permission_denied(last_error):
        # 灵犀实测：cookie 与额度都还在，是账号的对话通路权限被收回。这条提示
        # 必须写死，否则用户会照着「all credentials unavailable」去重贴 Cookie /
        # 换号——两件事在这里都无效（见 lingxi.events._PERMISSION_DENIED）。
        message += (" (upstream denied this account's chat permission: "
                    "re-login and switching accounts do not help)")
    return message


def _is_account_permission_denied(error: Exception | None) -> bool:
    """是不是「账号对话通路权限被收回」（而非限流 / 凭证失效）。"""
    if error is None:
        return False
    try:
        return error.kind() is ErrKind.RESTRICTED
    except Exception:  # noqa: BLE001 - kind() 是可选协议，不实现就当不是
        return False


def _endpoint_limited(error: Exception | None) -> bool:
    """是不是「整条通路被上游限流」（TRAE 4011，而非账号额度 / 凭证失效）。

    与 `_is_account_permission_denied` 同形：`kind()` 是可选协议，不实现就
    当作不是；取的是**最后一个**尝试的真实归因（`_unavailable_text` 只在该
    请求所有候选都失败后调用）。
    """
    if error is None:
        return False
    try:
        return error.kind() is ErrKind.ENDPOINT
    except Exception:  # noqa: BLE001 - kind() 是可选协议，不实现就当不是
        return False


def _endpoint_limited_message(last_error: Exception | None) -> str:
    """端点级限流的 503 文案：换号 / 重登都无效，只能等上游放开这条通路。

    不能沿用「all credentials unavailable」——那句读起来是「整池凭证挂了」，
    会把人引向重登、换号、加号，而这三件事在通路级拒绝下全部无效。
    """
    message = ("upstream endpoint is rate limiting this deployment "
               "(switching accounts does not help; retry later or use "
               "another provider)")
    summary = _error_summary(last_error)
    if summary:
        message += f": {summary}"
    return message


def _model_cooled_message(model: str, last_error: Exception | None,
                          suggestions: list[str] | None = None) -> str:
    """模型级冷却耗尽候选时的 503 文案（账号没问题，只是这个模型暂不可用）。

    与 `_unavailable_message`（凭证整体不可用）区分：上游把该模型限流或
    其执行节点故障时，冷却只锁这一个模型，换模型即可用——提示要指着模型。
    """
    message = (f"model {model!r} temporarily unavailable on upstream "
               f"(cooling down; retry later or use another model)")
    summary = _error_summary(last_error)
    if summary:
        message += f": {summary}"
    if suggestions:
        message += f" (similar available models: {', '.join(suggestions)})"
    return message


def _stream_error_frame(translator: StreamSink | None, message: str, code: str) -> bytes:
    """流已开始后的错误帧；形状由出口的 translator 决定（chat / Responses）。"""
    builder = getattr(translator, "error_frame", None)
    if callable(builder):
        return builder(message, code)
    return stream_error_frame(message, code)


def _usage_field(usage: object, name: str) -> object:
    """上游可能完全没有 usage 帧，统计字段要容忍缺失。"""
    return getattr(usage, name, None) if usage is not None else None


def _payload_input_estimate(payload: dict[str, Any] | None) -> float | None:
    """出站 payload 的输入 token 估算（供 `usage_events.input_tokens_estimate`）。

    只数 `messages`（与 `/v1/messages/count_tokens` 同口径），不算 tools /
    system prompt 之外的协议字段；估算偏低/偏高由校准系数收敛。无 messages 或
    估算为 0（空消息）返回 None，不把 0 写进比值分母。
    """
    if not isinstance(payload, dict):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    value = estimate_messages(messages)
    return value if value > 0 else None


def _usage_fields(usage: object) -> dict[str, Any]:
    """`Usage` → 统计落库的用量七字段（成功 / 失败 / 断开各行共用同一口径）。

    与 `_record_success` 同款字段，集中在此而不是每个落行点各写一遍：漏记
    reasoning / cached 会让缓存命中率与推理 token 偏低；漏记 credit 会让
    `daily_credits` 护栏按 `SUM(credit)` 低估实扣（半途失败 / 客户端中断的
    上游可能已真实计费），客户端频繁中断即可绕过限额。新增用量字段只改这一处。
    """
    return {
        "input_tokens": _usage_field(usage, "input_tokens"),
        "output_tokens": _usage_field(usage, "output_tokens"),
        "reasoning_tokens": _usage_field(usage, "reasoning_tokens"),
        "cached_tokens": _usage_field(usage, "cached_tokens"),
        "cache_creation_tokens": _usage_field(usage, "cache_creation_tokens"),
        "cached_tokens_effective": _usage_field(usage, "cached_tokens_effective"),
        "credit": _usage_field(usage, "credit"),
        "credit_estimated": bool(_usage_field(usage, "credit_estimated")),
    }


def _with_pool_hint(text: str, hint: str) -> str:
    """503 文案追加池子成因（`… (total=25 cooling=20)`）。

    只在 hint 非空时追加：空池 / 无法归类时保持原文案逐字节不变。
    放在这里而不是 `Executor` 里：纯函数，便于单独钉住格式。
    """
    return f"{text} ({hint})" if hint else text


def _reject_message(model: str, last_error: Exception | None,
                    suggestions: list[str] | None = None) -> str:
    """所有上游都拒绝该模型时的 400 文案（只带受控标识，不回显上游正文）。"""
    summary = _error_summary(last_error)
    detail = f": {summary}" if summary else ""
    message = f"model {model!r} not available on any configured upstream{detail}"
    if suggestions:
        message += f" (similar available models: {', '.join(suggestions)})"
    return message


def _live_quota_probe_applies(provider_id: str, kind: ErrKind | None) -> bool:
    """该渠道的非 DEAD 失败是否值得现场复探额度（issue #352）。

    只限 `_LIVE_QUOTA_PROBE_PROVIDERS` 的**额度可能耗尽**类错误：`INVALID`
    （上游用 400 报余额不足 / 不明原因）、`PLAN`（权益耗尽）与 `CREDIT`（已
    明确是额度类，若本地缓存仍是正数则复探刷新）。其它 kind（SOFT 限流、
    MODEL 模型限流、BLOCKED 模型无权限、CAPABILITY 多模态不匹配等）都与余额
    无关，复探只会白打上游。
    """
    if provider_id not in _LIVE_QUOTA_PROBE_PROVIDERS:
        return False
    return kind in (ErrKind.INVALID, ErrKind.PLAN, ErrKind.CREDIT)


def _dead_as_credit(*, quota_exhausted: bool) -> ErrKind:
    """DEAD 的额度证据成立 → 改判 CREDIT（不硬禁用）。

    上游把「额度用完」写成了凭据失效：officeace 积分耗尽时回 `HTTP 401
    APIG.1009 AppKey or AppSecret is invalid`（实测 2026-11-02：三条凭证
    `quota_remaining = 0 / quota_total = 4100`，同一条错误同时出现在模型列表
    接口上），而 `APIG.1009` 正是 officeace 的「凭据真坏了」标记 → 判 DEAD。
    DEAD 的处置是**硬禁用**（`scheduler.note_error`）＋归因落
    `credential_unavailable`：面板读成「凭证不可用」，运维于是 revive／重登
    ——积分仍是 0，重登无解（当天实测 revive 5 次 + OAuth 重登换号 1 次，
    401 照旧）。判 CREDIT 的处置是「冷却到次日 04:00 等签到恢复」，与真实
    恢复路径一致，也不会把一条额度会回来的凭证永久踢出池子。

    `quota_exhausted` 由调用方给**新鲜**证据：`_credit_if_exhausted` 先看本地
    额度，证据陈旧（正数 / 未探测）时现场复探一次再传进来。没探测过（None）
    且复探失败时保持 DEAD——宁可硬禁用一条额度不明的凭证，也不能把「AppKey
    真坏了」静默成「等签到」。判据只看额度证据，不看渠道名，任何渠道
    「DEAD 与额度耗尽同时成立」都按额度处理。
    """
    return ErrKind.CREDIT if quota_exhausted else ErrKind.DEAD


def _stream_error_type(error: Exception | None, *,
                       quota_exhausted: bool = False) -> str:
    """流已开始后的失败类型：流式超时单独成类，其余沿用通用映射。

    `_StreamTimeout.kind()` 是 SOFT（冷却口径），但统计页要把「上游首字超时」
    与「上游流中断」分开看（A1 验收），所以这里先按异常类型分流，再落到
    `_error_type_for`。三个取值都在 collector 的受控白名单里。

    `quota_exhausted` 与 `_credit_if_exhausted` 同一判据：收尾行（调用方在
    DEAD/CREDIT 未落尝试行时补的失败明细）必须与尝试行的归因一致，否则同一次
    请求会出现「第一次记 credential_unavailable、收尾记 rate_limit」的矛盾
    （见 `_dead_as_credit`）。
    """
    if isinstance(error, _StreamTimeout):
        return error.error_code
    kind = _classify(error) if error is not None else None
    return _failure_type(kind, error, quota_exhausted=quota_exhausted)


def _failure_type(kind: ErrKind | None, error: Exception | None = None, *,
                  quota_exhausted: bool = False) -> str:
    """一次失败的受控统计类型：先按**异常形态**分流，再落 ErrKind 映射。

    本机网络/DNS 失败与链路层瞬态（`httpx.TransportError` / TLS 中断）必须先
    分开：都表现为「连不上」，但一个该查本机 DNS/代理，一个该查上游链路。
    归因面板若都记 `upstream_timeout`，运维会去排查上游（实测 2026-11-05
    睡眠唤醒后六渠道同时 ENOTFOUND，面板全显示「上游超时」）。传输异常随后
    在 SOFT 之前兜住：`upstream_timeout` 而不是 `rate_limit`。

    分类不出（`kind is None`）时落 `unclassified_error`，**不**复用
    `upstream_protocol`：后者是「上游响应不符合协议」的明确归因，混用会把
    本机侧意外（磁盘满 / 句柄耗尽等 `OSError`）指向上游。
    """
    if _is_network_error(error):
        return "network_error"
    if _is_transport_error(error):
        return "upstream_timeout"
    if kind is ErrKind.DEAD:
        kind = _dead_as_credit(quota_exhausted=quota_exhausted)
    return _error_type_for(kind) if kind else "unclassified_error"


def _is_network_error(error: Exception | None) -> bool:
    """是不是本机 DNS / 连接建立失败（而非上游返回错误或读超时）。

    只认具体类：`httpx.ConnectError`（TCP/DNS 建连失败）、`httpx.ProxyError`
    （本机代理通道不可用——2026-11 实测代理进程挂掉时走的是这一类，不是
    `ConnectError`，漏掉它会让健康凭证按 `upstream_timeout` 冷却）与底层
    `socket.gaierror`（解析失败）。`ConnectTimeout` 不在此列——它可能是上游慢，
    沿用 `upstream_timeout`。`__cause__` 也看一层：provider 把原始异常包成
    `UpstreamTransportError` 时仍要识别出网络根因。
    """
    if error is None:
        return False
    kinds = (httpx.ConnectError, httpx.ProxyError, socket.gaierror)
    if isinstance(error, kinds):
        return True
    return isinstance(error.__cause__, kinds)


def _is_transport_error(error: Exception | None) -> bool:
    """是不是链路层瞬态（连接超时 / DNS / 读超时 / TLS 中断）。

    只认**具体类型**，不放开到 `OSError` 整体：文件系统类错误（磁盘满、句柄
    耗尽）也是它的子类，误判成上游故障会去冷却一条完全健康的凭证（与
    `_classify` 同一纪律）。
    """
    if error is None:
        return False
    return isinstance(error, (UpstreamTransportError, httpx.TransportError, ssl.SSLError))


def _error_type_for(kind: ErrKind) -> str:
    """ErrKind → 受控的统计失败类型（web/src/api/display.ts 同步维护）。

    本机网络/DNS 失败（NETWORK）独立成 `network_error`：它发生在连上游之前，
    不能混进「上游超时」——后者指向渠道，前者指向本机代理/DNS。链路层瞬态
    （`httpx.TransportError` / TLS 中断）不在这里分流——由 `_failure_type`
    先按异常形态判成 `upstream_timeout`，否则会被误读成「上游限流」。
    """
    if kind is ErrKind.NETWORK:
        return "network_error"
    if kind is ErrKind.ENDPOINT:
        # 端点级限流（TRAE 4011）：不是账号额度、不是凭证失效，换号换模型都无效。
        # 归 `rate_limit` 会让运维去等额度恢复或加号；单列一类才读得出「这条
        # 通路被上游整体限了，只能等放开或换渠道」。
        return "endpoint_rate_limited"
    if kind is ErrKind.UPSTREAM_PROTOCOL:
        # 上游响应不符合协议（非 JSON / 形状不符 / SSE 帧超限 / 会话票据
        # 失效）：既不是额度也不是请求参数写错，独立成「渠道响应异常」。
        # 零冷却，但必须出现在归因面板与 usage_events 里（见 ErrKind 注释）。
        return "upstream_protocol"
    if kind in (ErrKind.PLAN, ErrKind.CREDIT, ErrKind.MODEL,
                ErrKind.CONCURRENCY, ErrKind.QUEUE, ErrKind.SOFT):
        # MODEL / CONCURRENCY 都是模型级限流，展示口径同为额度类；
        # QUEUE 是「上游排队中」，同属容量不足，与额度类同档展示。
        # SOFT 是上游限流/软限流（429 等）——比笼统的「渠道错误」更可行动：
        # 运维看到「额度耗尽」知道要等冷却或换号，看到「渠道错误」只会去查
        # 渠道配置（实测 2026-11-03 zen 免费层 429 走 SOFT，归因面板此前
        # 记 `upstream_error`，读不出「等额度」）。冷却作用域与时长差异在 schema 层。
        return "rate_limit"
    if kind is ErrKind.DEAD:
        return "credential_unavailable"
    if kind is ErrKind.RESTRICTED:
        # 账号被上游风控限制：与「凭证失效」分开——前者换号/重登都无效，
        # 归到 credential_unavailable 会让运维去重新登录一个被拉黑的账号。
        return "account_restricted"
    if kind is ErrKind.BLOCKED:
        # 「该后端无此模型」（11102 / 81004 / 81009 / InferHub 002002009）：
        # **不是**请求无效。归到 `invalid_request` 会让归因面板把「上游没这个
        # 模型」读成「客户端参数写错了」（实测 2026-10-26 officeAce
        # `deepseek-v4.1-flash-1017` 404 `ModelArts.81009` 就是被标成
        # 「请求无效」）。独立成类才能让运维一眼看出是模型下线而非请求错。
        return "model_not_found"
    if kind is ErrKind.CONTEXT:
        # 上下文超限（11115）：动作是「精简上下文 / 换长窗口模型」，
        # 与「请求写错了」分开，否则运维会去查参数写法。
        return "context_overflow"
    if kind is ErrKind.IMAGE_FORMAT:
        # 带图/带 tools 的请求形态被拒（11133）：动作是「换图片格式（png/jpeg/
        # webp）或修工具 schema」，不是「参数写错了」也不是渠道故障。
        return "image_format"
    if kind is ErrKind.CAPABILITY:
        # 模型能力不匹配（001001020 not multimodal）：动作是「换支持该形态的
        # 模型 / 渠道」，同样不能混进「请求无效」。
        return "model_capability"
    if kind in (ErrKind.INVALID, ErrKind.REQUEST):
        return "invalid_request"
    return "upstream_error"


