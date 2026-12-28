"""脱敏统计采集与查询。

纪律（PROPOSAL §6）：不存提示词、回答、请求头、Token、工具参数、原始错误体、会话 ID。
credit 为上游可选字段，两边都经常为 None。
成本（cost_usd / cost_cny）是**估算**：OpenRouter 刊例价 × 写入时的汇率，不是上游
真实扣费；两列同生同灭，匹配不到定价时为 None（界面显示 —）。
"""

from __future__ import annotations

import atexit
import logging
import math
import sqlite3
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..pricing import PriceTable, estimate_cost_usd, to_cny
from ..request_context import get_api_key_id, get_request_id
from .query import CONTENT_REJECTED_ERROR_TYPE, not_non_upstream_sql, row_speed

logger = logging.getLogger(__name__)

#: 单次事务最多合并的明细行数（P2-15 写放大）。
#:
#: 一条聊天请求原本是「`BEGIN IMMEDIATE` + INSERT + UPSERT + 提交」一整轮，
#: 20 个并发请求就是 20 轮（20 次取写锁、20 次提交）。合并成一次事务后取锁
#: 与提交次数按并发度摊薄，`RetentionTask` 持写锁期间的 `busy_timeout` 撞车
#: 概率同步下降。20 是「一条语句的边际成本」与「队列里最长等待」的折中。
BATCH_MAX_EVENTS = 20

#: 待写队列硬上限。**刻意不用 `deque(maxlen=...)`**：满了静默丢最旧的行，正是
#: 本项要修的「静默丢用量」。到上限时新到的一行改为自己直接写（同样「写成功
#: 才返回」），既保证内存有界，也不丢行。
BATCH_MAX_PENDING = 1000

#: 进程内所有活着的采集器：`atexit` 兜底把它们队列里未落库的明细写完。
#: 用弱引用集合，测试里成百上千个临时实例不会在这里积累。
_live_collectors: weakref.WeakSet[StatsCollector] = weakref.WeakSet()


def _flush_all_collectors() -> None:
    """进程退出兜底：把各采集器队列里剩下的明细落库（P2-15）。

    为什么不是「起一个后台线程按 T 毫秒刷」：`record()` 必须保证
    **read-after-write**（统计页、日配额、实测扣费快照、以及大量测试都是
    「写完立刻读」），所以它是「入队后等本行提交」而不是 fire-and-forget。
    这样一来队列在稳定状态下基本是空的，剩下的唯一窗口是进程退出——`atexit`
    正好覆盖它（`SIGKILL` / 断电覆盖不了，那是 `synchronous=NORMAL` 自己承担
    的同一量级风险）。
    """
    for collector in list(_live_collectors):
        try:
            collector.flush()
        except Exception as error:  # noqa: BLE001 - 退出钩子绝不向外抛
            logger.warning("退出时统计落库失败: %s", error)


atexit.register(_flush_all_collectors)

CONTROLLED_ERROR_TYPES = frozenset({
    # 实际会写入的取值（与 executor / api 层的 error_type 一一对应）：
    #   client_disconnect  — 客户端中途断开（executor.stream）：非上游故障，
    #                        不计入失败归因排行与上游错误率告警（见 query.
    #                        NON_UPSTREAM_ERROR_TYPES），明细里照常落库
    #   credential_unavailable — session 失效（_error_type_for(DEAD)）
    #   account_restricted — 账号被上游风控限制（_error_type_for(RESTRICTED)）
    #   invalid_request    — 请求无效（_record_invalid）
    #   model_not_found   — 上游明确说「没有这个模型」（_error_type_for(BLOCKED)）
    #   upstream_blocked  — provider 直接上报「上游不认这个模型」。模型级失败口径
    #                        （stats.query.UPSTREAM_MODEL_ERROR_TYPES）把它计入
    #                        疑似下线视图，因此必须在白名单里，否则 record() 会
    #                        把它静默置 NULL、可用性视图永远收不到
    #   no_healthy_credential — 无可用凭证（executor 耗尽轮换）
    #   model_unavailable     — 耗尽轮换但候选全部只因**该模型**的模型级
    #                            冷却不可用（_exhaust_error_type；换个模型即可用）
    #   rate_limit         — 权益/额度耗尽（_error_type_for(PLAN/CREDIT/MODEL/
    #                        CONCURRENCY/QUEUE)）或上游限流（SOFT）
    #   endpoint_rate_limited — 端点级限流（TRAE llm_utils_chat 的 4011）：整条通路
    #                        对调用方整体限流，既不是账号额度、也不是凭证失效，
    #                        故与 `rate_limit`（等额度）分开单列一类。它是上游侧
    #                        失败，计入上游错误率告警与失败归因排行（不在
    #                        query.NON_UPSTREAM_ERROR_TYPES 里）
    #   context_overflow   — 上下文超限（11115 prompt too long）
    #   image_format       — 带图请求被拒（11133：图片格式 / tools schema 形态）
    #   model_capability   — 模型不支持该请求形态（CodeArts 001001020 not multimodal）
    #   upstream_timeout   — 链路层瞬态（连接超时 / 读超时 / TLS 中断；只看异常类型）
    #   network_error      — 本机 DNS/连接失败（ConnectError/gaierror，连上游之前）
    #   upstream_error / upstream_protocol — 其它上游失败
    #   unclassified_error — 未归类异常（`_classify` 返回 None 的逃逸异常，
    #                        含本机 OSError 等）：零冷却只留痕，与
    #                        「上游响应不符合协议」分开归因
    #   upstream_first_event_timeout — 出帧前上游不吐首个数据事件（A1）
    #   upstream_idle_timeout        — 已出帧后上游停止吐数据（A1）
    #   truncated_stream             — 流正常关闭但没走到终态（不冷却凭证，只留痕）
    "client_disconnect", "credential_unavailable",
    "account_restricted",
    "invalid_request", "model_not_found", "upstream_blocked", "no_healthy_credential",
    "model_unavailable", "context_overflow", "model_capability", "image_format",
    "rate_limit", "upstream_error", "upstream_protocol", "upstream_timeout",
    "network_error", "endpoint_rate_limited",
    "upstream_first_event_timeout", "upstream_idle_timeout",
    "truncated_stream",
    "unclassified_error",
    # 上游收下请求、走到终态却没有任何正文 / 思考 / 工具调用 / 用量
    # （executor `_record_empty_output` / 非流式 `empty` 分支）。零冷却。
    "empty_output",
    "cache_hit",
    # 内容安全拒绝（COD-144）：归因在 access_freezes，明细单列一类，不进成功率分母。
    # 字面量写在这里（而非 `CONTENT_REJECTED_ERROR_TYPE`）：web 的枚举双向同步测试
    # 从本块按字符串抓取值，一致性由 tests/engine/test_access_freezes.py 断言。
    "content_rejected",
})
MAX_MODEL_LENGTH = 64


def _safe_model(model: Any) -> str:
    if not isinstance(model, str) or not model:
        return "unknown"
    if len(model) > MAX_MODEL_LENGTH:
        return "unknown"
    if any(character.isspace() or ord(character) < 0x20 for character in model):
        return "unknown"
    return model


#: 非白名单 `error_type` 的告警去重集合，按 `(provider, value)` 每进程只告警一次：
#: 命中白名单外的值说明调用点拼错了枚举词（COD-106），需要看得见但不必刷爆
#: 日志。无锁：只做 `add` / `in`，重复告警最多多打一条，不影响正确性。
_UNCONTROLLED_ERROR_TYPE_WARNED: set[tuple[Any, Any]] = set()


def _normalize_error_type(value: Any, *, provider: Any = None) -> str | None:
    """白名单外的取值归一为 None（fail-open，统计口径不变），并告警一次。"""
    if isinstance(value, str) and value in CONTROLLED_ERROR_TYPES:
        return value
    # `None` 是合法的「无类型」（成功、缓存命中、未分类失败），不算拼错
    if value is not None:
        key = (provider, value)
        if key not in _UNCONTROLLED_ERROR_TYPE_WARNED:
            _UNCONTROLLED_ERROR_TYPE_WARNED.add(key)
            logger.warning(
                "非白名单 error_type 已归一为 None（provider=%r, value=%r）；"
                "调用点可能拼错了 CONTROLLED_ERROR_TYPES 里的枚举词",
                provider, value)
    return None


#: 两张小时汇总表的列清单**唯一**定义处：`INSERT ... ON CONFLICT` 的列名、冲突键
#: 与累加表达式都从这里拼，调用点不再逐列枚举。
#:
#: `usage_hourly`（按人/渠道/模型）与 `usage_hourly_dim`（多带凭证/Key/错误类型）
#: 只差 4 列：`_HOURLY_DIM_KEY_COLUMNS` 里多出的 3 个维度列，以及
#: `_HOURLY_DIM_ONLY_COLUMNS`。两张表共用同一份公共列元组，所以「必须逐列相等」
#: 由结构保证；再加 tests/stats/test_collector.py 的逐列相等断言兜住「有人改常量
#: 只改一处」。
_HOURLY_KEY_COLUMNS: tuple[str, ...] = ("hour_utc", "username", "provider", "model")
_HOURLY_METRIC_COLUMNS: tuple[str, ...] = (
    "requests", "ok_count",
    "input_tokens", "output_tokens", "reasoning_tokens",
    "cached_tokens", "cached_known", "cached_input_tokens",
    "cache_creation_tokens",
    "tool_calls", "tool_ok_count",
    "credit_sum", "credit_known", "credit_estimated_known",
    "cost_usd_sum", "cost_cny_sum", "cost_known",
)
_HOURLY_TAIL_COLUMNS: tuple[str, ...] = ("latency_sum", "ttfb_sum", "cache_hits")
_HOURLY_DIM_KEY_COLUMNS: tuple[str, ...] = _HOURLY_KEY_COLUMNS + (
    "credential_id", "api_key_id", "error_type")
_HOURLY_DIM_ONLY_COLUMNS: tuple[str, ...] = ("cost_unknown",)

_HOURLY_COLUMNS: tuple[str, ...] = (
    _HOURLY_KEY_COLUMNS + _HOURLY_METRIC_COLUMNS + _HOURLY_TAIL_COLUMNS)
_HOURLY_DIM_COLUMNS: tuple[str, ...] = (
    _HOURLY_DIM_KEY_COLUMNS + _HOURLY_METRIC_COLUMNS
    + _HOURLY_DIM_ONLY_COLUMNS + _HOURLY_TAIL_COLUMNS)

#: 表名白名单 → (完整列清单, upsert 冲突键)。表名只从这里取，不接受外部传入。
_HOURLY_TABLES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "usage_hourly": (_HOURLY_COLUMNS, _HOURLY_KEY_COLUMNS),
    "usage_hourly_dim": (_HOURLY_DIM_COLUMNS, _HOURLY_DIM_KEY_COLUMNS),
}

#: 增量累加的取值例外，其余列一律 `col = col + excluded.col`：`requests` 的
#: 取值由 `_hourly_values` 给（内容拒绝记 0，不占成功率分母，见
#: `CONTENT_REJECTED_ERROR_TYPE`），故这里是 `excluded.requests` 而非常量 1；
#: 成本三列可 NULL，用 COALESCE 兜底——列定义是 NOT NULL DEFAULT 0，
#: `x + NULL` 会交出 NULL 把整行污染掉。
_HOURLY_ADD_EXCEPTIONS = {
    "requests": "requests + excluded.requests",
    "credit_sum": "COALESCE(credit_sum, 0) + excluded.credit_sum",
    "cost_usd_sum": "COALESCE(cost_usd_sum, 0) + excluded.cost_usd_sum",
    "cost_cny_sum": "COALESCE(cost_cny_sum, 0) + excluded.cost_cny_sum",
}

#: 全量重算的逐列取值表达式（两张表共用；维度列用哨兵 ''，见 schema 注释）。
_HOURLY_ROLLUP_EXPRESSIONS = {
    "hour_utc": "(ts / 3600) * 3600",
    "username": "username",
    "provider": "provider",
    "model": "model",
    "credential_id": "COALESCE(credential_id, '')",
    "api_key_id": "COALESCE(api_key_id, '')",
    "error_type": "COALESCE(error_type, '')",
    # 内容拒绝只留明细、不进成功率分母（见 CONTENT_REJECTED_ERROR_TYPE）
    "requests": ("COUNT(*) - SUM(CASE WHEN error_type = '"
                 f"{CONTENT_REJECTED_ERROR_TYPE}' OR tool_type IS NOT NULL"
                 " THEN 1 ELSE 0 END)"),
    "ok_count": "SUM(CASE WHEN tool_type IS NULL THEN ok ELSE 0 END)",
    "input_tokens": "COALESCE(SUM(input_tokens), 0)",
    "output_tokens": "COALESCE(SUM(output_tokens), 0)",
    "reasoning_tokens": "COALESCE(SUM(reasoning_tokens), 0)",
    "cached_tokens": "COALESCE(SUM(cached_tokens), 0)",
    "cache_creation_tokens": "COALESCE(SUM(cache_creation_tokens), 0)",
    "tool_calls": "COALESCE(SUM(tool_calls), 0)",
    "tool_ok_count": (
        "COALESCE(SUM(CASE WHEN tool_calls > 0 AND ok = 1 THEN tool_calls"
        " ELSE 0 END), 0)"),
    "cached_known": "SUM(CASE WHEN cached_tokens IS NULL THEN 0 ELSE 1 END)",
    "cached_input_tokens": (
        "COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL"
        " THEN input_tokens END), 0)"),
    "credit_sum": "COALESCE(SUM(credit), 0)",
    "credit_known": "SUM(CASE WHEN credit IS NULL THEN 0 ELSE 1 END)",
    "credit_estimated_known": (
        "SUM(CASE WHEN credit_estimated = 1 AND credit IS NOT NULL"
        " THEN 1 ELSE 0 END)"),
    "cost_usd_sum": "COALESCE(SUM(cost_usd), 0)",
    "cost_cny_sum": "COALESCE(SUM(cost_cny), 0)",
    "cost_known": "SUM(CASE WHEN cost_usd IS NULL THEN 0 ELSE 1 END)",
    # 拿到用量却定不了价：Key 成本配额据此 fail closed（见 schema 注释）
    "cost_unknown": (
        "SUM(CASE WHEN cost_usd IS NULL"
        " AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL)"
        " THEN 1 ELSE 0 END)"),
    "latency_sum": ("COALESCE(SUM(CASE WHEN ok = 1 AND tool_type IS NULL"
                    " THEN latency_ms END), 0)"),
    "ttfb_sum": ("COALESCE(SUM(CASE WHEN ok = 1 AND tool_type IS NULL"
                 " THEN ttfb_ms END), 0)"),
    "cache_hits": "COALESCE(SUM(cache_hit), 0)",
}


@dataclass(frozen=True, slots=True)
class HourlyRollupSpec:
    """小时汇总表的公开 rollup 描述（`hourly_rollup_spec` 的返回值）。

    `scripts/` 侧的运维脚本（删失败明细后重算汇总）必须与本模块的 rollup 同源
    同口径，此前直接 import 下划线常量和按位置解包，collector 内部改名或调序
    会在真跑时炸。这里用具名不可变结构对外，字段只能按名取，杜绝位置解包：
    `columns` 是整行列清单、`conflict_key` 是 upsert/分组用的主键列、
    `expressions` 是「明细 → 汇总列」的逐列取值表达式。
    """

    table: str
    columns: tuple[str, ...]
    conflict_key: tuple[str, ...]
    expressions: Mapping[str, str]


def hourly_rollup_spec(table: str) -> HourlyRollupSpec:
    """公开取 `table` 的 rollup 描述；未知表名抛 `ValueError` 并列出支持的表。

    SQL 文本与口径与内部实现完全一致（同一份常量），脚本侧只依赖本函数。
    """
    raw = _HOURLY_TABLES.get(table)
    if raw is None:
        raise ValueError(
            f"未知的小时汇总表: {table!r}；支持 {sorted(_HOURLY_TABLES)}")
    columns, conflict = raw
    return HourlyRollupSpec(table=table, columns=columns,
                            conflict_key=conflict,
                            expressions=MappingProxyType(dict(_HOURLY_ROLLUP_EXPRESSIONS)))


def _hourly_columns(table: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """取 `table` 的 (列清单, 冲突键)；表名只认常量白名单，其它一律抛 `ValueError`。"""
    spec = _HOURLY_TABLES.get(table)
    if spec is None:
        raise ValueError(f"未知的小时汇总表: {table!r}")
    return spec


def _accumulated(columns: tuple[str, ...], conflict: tuple[str, ...]) -> tuple[str, ...]:
    """列清单去掉冲突键（主键列在 upsert 里不参与累加/覆盖）。"""
    return tuple(column for column in columns if column not in conflict)


def _hourly_add_set_clause(columns: tuple[str, ...]) -> str:
    """增量累加的 `DO UPDATE SET`：例外表达式打头，其余列一律叠加 `excluded`。

    `columns` 不含冲突键（主键列不该被累加）。
    """
    return ",\n                ".join(
        f"{column} = "
        + _HOURLY_ADD_EXCEPTIONS.get(column, f"{column} + excluded.{column}")
        for column in columns)


def _hourly_replace_set_clause(columns: tuple[str, ...]) -> str:
    """全量重算的 `DO UPDATE SET`：累加列整列覆盖成这一批聚合值（不含冲突键）。"""
    return ",\n                ".join(f"{column} = excluded.{column}" for column in columns)


_HOURLY_ADD_SET = {table: _hourly_add_set_clause(_accumulated(columns, conflict))
                   for table, (columns, conflict) in _HOURLY_TABLES.items()}
_HOURLY_REPLACE_SET = {table: _hourly_replace_set_clause(_accumulated(columns, conflict))
                       for table, (columns, conflict) in _HOURLY_TABLES.items()}


def _hourly_upsert(conn: sqlite3.Connection, table: str, body: str,
                   params: tuple[Any, ...], set_clause: str) -> sqlite3.Cursor:
    """按常量里的列清单拼 `INSERT ... ON CONFLICT` 并执行。

    表名、列名、冲突键全部来自由 `_HOURLY_TABLES` 给出的内部字面量（公开形态见
    `hourly_rollup_spec`），取值一律走
    `params`，所以这里的 SQL 拼接没有外部输入面。
    """
    columns, conflict = _hourly_columns(table)
    return conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)})\n"
        f"{body}\n"
        f"ON CONFLICT({', '.join(conflict)}) DO UPDATE SET\n{set_clause}", params)


def _hourly_upsert_row(conn: sqlite3.Connection, table: str,
                       values: Mapping[str, Any]) -> None:
    """增量：按**列名**取值累加进小时行（同 key 累加，不存在则插入）。"""
    columns, _conflict = _hourly_columns(table)
    _hourly_upsert(conn, table, f"VALUES ({', '.join('?' * len(columns))})",
                   tuple(values[column] for column in columns), _HOURLY_ADD_SET[table])


def _hourly_upsert_rollup(conn: sqlite3.Connection, table: str,
                          since: int | None,
                          until: int | None = None) -> sqlite3.Cursor:
    """按常量里的聚合表达式从明细重算这张表（幂等整行覆盖）。

    `since`/`until` 都是时间戳下/上界（None = 不限）。调用方传 `until` 时重算
    范围被收窄成一个有限区间：区间外的汇总行**一行都不碰**（整行 REPLACE 语义
    下，这是保护「明细已不全的历史小时」的唯一手段）。
    """
    columns, conflict = _hourly_columns(table)
    selected = ", ".join(f"{_HOURLY_ROLLUP_EXPRESSIONS[column]} AS {column}"
                         for column in columns)
    body = (f"SELECT {selected}\nFROM usage_events\n"
            f"WHERE (? IS NULL OR ts >= ?) AND (? IS NULL OR ts < ?)\n"
            f"GROUP BY {', '.join(conflict)}")
    return _hourly_upsert(conn, table, body, (since, since, until, until),
                          _HOURLY_REPLACE_SET[table])


@dataclass(slots=True)
class UsageEvent:
    id: str
    ts: int
    username: str
    provider: str
    credential_id: str | None
    model: str
    ok: bool
    error_type: str | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    cached_tokens: int | None
    cache_creation_tokens: int | None
    credit: float | None
    credit_estimated: bool
    cost_usd: float | None
    cost_cny: float | None
    latency_ms: int | None
    ttfb_ms: int | None
    request_id: str | None
    api_key_id: str | None
    cache_hit: bool = False
    #: 发出请求时的输入 token 估算（与上游真实 input_tokens 的比值做压缩校准）
    input_tokens_estimate: float | None = None
    #: 工具计量（COD-335）：正常推理行为 None；web_search 等托管工具每次调用一行
    tool_type: str | None = None
    tool_calls: int = 0
    tool_results: int = 0

def _hourly_values(event: UsageEvent) -> dict[str, Any]:
    """一条明细在各小时列上的增量取值（两张表共用，`usage_hourly` 用不到 4 个差异列）。

    NULL 一律折成 0 参与累加：列定义是 NOT NULL DEFAULT 0，`x + NULL` 会交出
    NULL 把整行污染掉。`cached_input_tokens` 只累加**上报过**缓存的明细输入量
    （分母不能被未上报的量稀释，见 schema.sql 注释）。
    """
    cached_known = event.cached_tokens is not None
    return {
        "hour_utc": (event.ts // 3600) * 3600,
        "username": event.username,
        "provider": event.provider,
        "model": event.model,
        # 维度列用哨兵 '' 而不是 NULL——SQLite 的主键里 NULL 不参与唯一性判定，
        # `ON CONFLICT` 不会命中，增量累加会退化成无限 INSERT。
        "credential_id": event.credential_id or "",
        "api_key_id": event.api_key_id or "",
        "error_type": event.error_type or "",
        # 与 `_HOURLY_ROLLUP_EXPRESSIONS` 同口径：内容拒绝与工具行不占请求数/成功率
        "requests": (0 if event.error_type == CONTENT_REJECTED_ERROR_TYPE
                     or event.tool_type else 1),
        "ok_count": int(event.ok) if not event.tool_type else 0,
        "input_tokens": event.input_tokens or 0,
        "output_tokens": event.output_tokens or 0,
        "reasoning_tokens": event.reasoning_tokens or 0,
        "cached_tokens": event.cached_tokens or 0,
        "cache_creation_tokens": event.cache_creation_tokens or 0,
        "tool_calls": event.tool_calls,
        "tool_ok_count": event.tool_calls if event.ok and event.tool_type else 0,
        "cached_known": 1 if cached_known else 0,
        "cached_input_tokens": (event.input_tokens or 0) if cached_known else 0,
        "credit_sum": event.credit or 0.0,
        "credit_known": 0 if event.credit is None else 1,
        "credit_estimated_known": 1 if event.credit_estimated else 0,
        "cost_usd_sum": event.cost_usd or 0.0,
        "cost_cny_sum": event.cost_cny or 0.0,
        "cost_known": 0 if event.cost_usd is None else 1,
        "cost_unknown": (1 if event.cost_usd is None
                         and (event.input_tokens is not None
                              or event.output_tokens is not None) else 0),
        "latency_sum": ((event.latency_ms or 0)
                        if event.ok and not event.tool_type else 0),
        "ttfb_sum": ((event.ttfb_ms or 0)
                     if event.ok and not event.tool_type else 0),
        "cache_hits": 1 if event.cache_hit else 0,
    }


class StatsCollector:
    def __init__(self, db, *,
                 prices: Callable[[], Mapping[str, tuple[float, ...]]] | None = None,
                 usd_cny_rate: Callable[[], float] | None = None,
                 on_record: Callable[[dict[str, Any]], None] | None = None,
                 on_write: Callable[[], None] | None = None) -> None:
        """`prices` / `usd_cny_rate` 是零参取值器（热更：每写一条现读当前价表
        与汇率）。两者都缺省为 None = 不估算成本（既有测试与老装配保持原行为，
        cost 两列恒为 NULL）。

        `on_record` 是「明细落库后」的回调（装配时接 `LiveEventHub.publish`，
        供 `GET /api/stats/events/stream` 的 SSE 实时流）。回调拿到的是**已脱敏**
        的行字典（与 `/api/stats/events` 同一字段集，另带 rowid），且异常被吞
        ——统计写入绝不能因为一个订阅者出问题而失败。

        `on_write` 是「任何一行落库后」的零参通知（装配时接
        `PaidModelRepository.invalidate`）：实测扣费校准的快照 TTL 是 600s，
        不失效的话「刚观测到上游真扣费」要等 10 分钟才影响选号，而这正是
        目录 x0 数据烧额度的窗口。异常同样吞掉。
        """
        self._db = db
        self._prices = prices
        self._usd_cny_rate = usd_cny_rate
        self._on_record = on_record
        self._on_write = on_write
        # 进程内「失败请求 × 原因」计数（供 /metrics 的 errors_total）。
        # 为什么不落库、不读明细表：① usage_hourly 没有 error_type 维度；
        # ② usage_events 只留一个保留期，用它算 `_total` 会让计数器随裁剪**下降**
        #   （Prometheus 视作 reset）；③ scrape 时对明细全表 GROUP BY 正是
        #   /metrics 要避免的开销。进程内计数器随重启归零，Prometheus 原生
        #   把 counter 下降当作 reset 处理，语义自洽。
        self._error_totals: dict[tuple[str, str], int] = {}
        # P2-15 待写队列：`record()` 入队，由「抢到写锁」的那个调用者把队列
        # 一次性写空（并发请求自然合并进同一个事务）。队列项是完整的事件对象
        # （含 id/ts），重试时原样重放，不会重新取 `now` 或 contextvar。
        self._pending: deque[UsageEvent] = deque()
        self._pending_lock = threading.Lock()
        # 串行化「drain + 一个事务」：同一时刻只有一个写者。用 RLock 是因为
        # 提交后的回调（`on_record` / `on_write`）属于外部代码——将来若有订阅者
        # 在回调里再记一条统计，不可重入锁会自锁。
        self._write_lock = threading.RLock()
        # 写失败计数（**行数**，不是事务数）：失败的批会回填队列重试，重试成功
        # 前每次失败都计一次，故它度量「写入失败次数」而不是「丢失行数」。
        # 供 `/metrics` 接线（`write_failures()`）；进程内计数，重启归零。
        self._write_failures = 0
        _live_collectors.add(self)

    def _cost(self, model: str, *, input_tokens: int | None,
              output_tokens: int | None,
              cached_tokens: int | None,
              cache_creation_tokens: int | None = None
              ) -> tuple[float | None, float | None]:
        """按写入时的价表与汇率估算 (cost_usd, cost_cny)；无法定价则 (None, None)。

        估算异常绝不能影响聊天统计：取值器/换算任何抛出都降级为无成本。
        """
        if self._prices is None or self._usd_cny_rate is None:
            return None, None
        try:
            table: PriceTable = dict(self._prices())
            usd = estimate_cost_usd(
                table, model, input_tokens=input_tokens,
                output_tokens=output_tokens, cached_tokens=cached_tokens,
                cache_creation_tokens=cache_creation_tokens)
            if usd is None:
                return None, None
            return usd, to_cny(usd, self._usd_cny_rate())
        except Exception as error:  # noqa: BLE001 - 定价失败不影响统计写入
            logger.warning("成本估算失败（model=%s）: %s", model, error)
            return None, None

    def record(
        self,
        *,
        username: str,
        provider: str,
        model: str,
        ok: bool,
        credential_id: str | None = None,
        error_type: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        cached_tokens: int | None = None,
        cache_creation_tokens: int | None = None,
        cached_tokens_effective: int | None = None,
        credit: float | None = None,
        credit_estimated: bool = False,
        latency_ms: int | None = None,
        ttfb_ms: int | None = None,
        cache_hit: bool = False,
        input_tokens_estimate: float | None = None,
        tool_type: str | None = None,
        tool_calls: int = 0,
        tool_results: int = 0,
        now: int | None = None,
    ) -> None:
        """写入单条脱敏明细。

        入队后**等本行提交**才返回（read-after-write）：统计页、日配额、实测
        扣费快照都依赖「写完立刻读得到」。并发请求在同一时刻入队时由抢到写锁
        的那个调用者合并成一次事务（见 `_write_pending`）。

        写失败照旧向上抛（调用方 `ExecutorDeps.record` 记录告警），同时累加
        `write_failures` —— 绝不静默丢用量。
        """
        event = self._build_event(
            username=username, provider=provider, model=model, ok=ok,
            credential_id=credential_id, error_type=error_type,
            input_tokens=input_tokens, output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens, cached_tokens=cached_tokens,
            cache_creation_tokens=cache_creation_tokens,
            cached_tokens_effective=cached_tokens_effective,
            credit=credit, credit_estimated=credit_estimated,
            latency_ms=latency_ms, ttfb_ms=ttfb_ms, cache_hit=cache_hit,
            input_tokens_estimate=input_tokens_estimate,
            tool_type=tool_type, tool_calls=tool_calls,
            tool_results=tool_results, now=now,
        )
        if not event.ok and event.error_type is not None:
            key = (event.provider, event.error_type)
            self._error_totals[key] = self._error_totals.get(key, 0) + 1
        self._submit(event)

    def _build_event(
        self,
        *,
        username: str,
        provider: str,
        model: str,
        ok: bool,
        credential_id: str | None = None,
        error_type: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        cached_tokens: int | None = None,
        cache_creation_tokens: int | None = None,
        cached_tokens_effective: int | None = None,
        credit: float | None = None,
        credit_estimated: bool = False,
        latency_ms: int | None = None,
        ttfb_ms: int | None = None,
        cache_hit: bool = False,
        input_tokens_estimate: float | None = None,
        tool_type: str | None = None,
        tool_calls: int = 0,
        tool_results: int = 0,
        now: int | None = None,
    ) -> UsageEvent:
        """把一次调用的入参规整成待写事件（脱敏/归一/定成本都在这里）。"""
        safe_model = _safe_model(model)
        cost_usd, cost_cny = self._cost(
            safe_model, input_tokens=_int_or_none(input_tokens),
            output_tokens=_int_or_none(output_tokens),
            # 定价可用 provider 推算的有效命中数；落库仍是上游真值
            cached_tokens=_int_or_none(cached_tokens_effective)
            if cached_tokens_effective is not None
            else _int_or_none(cached_tokens),
            cache_creation_tokens=_int_or_none(cache_creation_tokens))
        return UsageEvent(
            id=f"evt_{uuid.uuid4().hex[:16]}",
            ts=int(now if now is not None else time.time()),
            username=username or "unknown",
            provider=provider,
            credential_id=credential_id,
            model=safe_model,
            ok=bool(ok),
            error_type=_normalize_error_type(error_type, provider=provider),
            input_tokens=_int_or_none(input_tokens),
            output_tokens=_int_or_none(output_tokens),
            reasoning_tokens=_int_or_none(reasoning_tokens),
            cached_tokens=_int_or_none(cached_tokens),
            cache_creation_tokens=_int_or_none(cache_creation_tokens),
            credit=_float_or_none(credit),
            # 只有确实记下 credit 时才可能标推算：credit 为 None 的推算标记无意义
            credit_estimated=bool(credit_estimated) and _float_or_none(credit) is not None,
            cost_usd=cost_usd,
            cost_cny=cost_cny,
            latency_ms=_int_or_none(latency_ms),
            ttfb_ms=_int_or_none(ttfb_ms),
            # 请求 ID 从 contextvar 现读（中间件在请求入口设置）：调用链跨引擎层，
            # 不为一个可观测性字段给所有中间层加参数。后台任务/脚本无请求上下文
            # → None（该列可空）。
            request_id=get_request_id(),
            # Key 归属同上：由鉴权层写 contextvar，后台任务/管理台内部请求
            # 无 Key 归属 → None（该列可空，语义=未归属）。
            api_key_id=get_api_key_id(),
            # 精确响应缓存命中：落库单独一列（小时汇总要数命中率）。
            cache_hit=bool(cache_hit),
            # 输入估算：与真实 input_tokens 的比值用于按 (渠道, 模型) 校准压缩预算
            input_tokens_estimate=_float_or_none(input_tokens_estimate),
            tool_type=(tool_type if isinstance(tool_type, str) and tool_type
                       else None),
            tool_calls=max(0, int(tool_calls or 0)),
            tool_results=max(0, int(tool_results or 0)),
        )

    def _submit(self, event: UsageEvent) -> None:
        """入队并等本行落库；队列到上限时自己直接写（不丢行）。"""
        with self._pending_lock:
            queued = len(self._pending) < BATCH_MAX_PENDING
            if queued:
                self._pending.append(event)
        if not queued:
            # 积压到硬上限：不再排进队列（否则内存无界），也不丢——自己开一个
            # 事务写这一行。这条路径只在写者长时间卡在 `busy_timeout` 时出现；
            # 仍走写锁（与正常批次互斥，避免两个线程同时抢 SQLite 写锁空转），
            # 失败同样计数、同样向上抛。
            self._write_inline([event])
            return
        self._settle()

    def _write_inline(self, batch: list[UsageEvent]) -> None:
        """兜底写一批（不经队列）：失败计数后原样抛出。"""
        with self._write_lock:
            try:
                self._write_batch(batch)
            except BaseException:
                with self._pending_lock:
                    self._write_failures += len(batch)
                raise

    def _settle(self) -> None:
        """等队列写空；本行可能由别的写者的批次一起提交。"""
        with self._write_lock:
            # 抢到写锁就意味着「此刻没有别的写者」，于是队列里剩下的（含本行）
            # 都由本次 `_write_pending` 写掉。若排队期间另一个写者已经把整批
            # 连同本行提交了，这里看到的是空队列，直接返回。
            self._write_pending()

    def _write_pending(self) -> int:
        """把队列里的行按 `BATCH_MAX_EVENTS` 分批写空，返回本次写入的行数。

        失败时把这一批**回填队首**并累加 `write_failures` 后原样抛出：回填让
        等待中的调用者在拿到写锁后重试（可能这次就成功了），失败本身向上抛给
        `ExecutorDeps.record` 记录，不会静默。
        """
        written = 0
        while True:
            with self._pending_lock:
                if not self._pending:
                    return written
                size = min(len(self._pending), BATCH_MAX_EVENTS)
                batch = [self._pending.popleft() for _ in range(size)]
            try:
                self._write_batch(batch)
            except BaseException:
                with self._pending_lock:
                    self._pending.extendleft(reversed(batch))
                    self._write_failures += len(batch)
                raise
            written += len(batch)

    def _write_batch(self, batch: list[UsageEvent]) -> None:
        """一个事务写入一批明细 + 增量小时汇总，提交后逐行广播。"""
        written: list[tuple[int | None, UsageEvent]] = []
        with self._db.transaction() as conn:
            for event in batch:
                cursor = conn.execute(
                    "INSERT INTO usage_events (id, ts, username, provider, credential_id, model, "
                    "ok, error_type, input_tokens, output_tokens, reasoning_tokens, cached_tokens, "
                    "cache_creation_tokens, "
                    "credit, credit_estimated, cost_usd, cost_cny, latency_ms, ttfb_ms, "
                    "request_id, api_key_id, cache_hit, input_tokens_estimate, "
                    "tool_type, tool_calls, tool_results) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (event.id, event.ts, event.username, event.provider, event.credential_id,
                     event.model, int(event.ok), event.error_type, event.input_tokens,
                     event.output_tokens, event.reasoning_tokens, event.cached_tokens,
                     event.cache_creation_tokens,
                     event.credit, int(event.credit_estimated), event.cost_usd, event.cost_cny,
                     event.latency_ms, event.ttfb_ms, event.request_id, event.api_key_id,
                     int(event.cache_hit), event.input_tokens_estimate,
                     event.tool_type, event.tool_calls, event.tool_results),
                )
                # 当前小时增量累加：总览/图表都读小时表，不能等 5 分钟一轮的
                # retention rollup 才可见（否则刚发生的请求统计页面显示 0）。
                # 增量累加与全量重算等价：rollup 后续会把这一小时算成同样的值。
                self._bump_hourly(conn, event)
                # 事务内拿 rowid，提交后再广播：订阅者拿到的是「已落库」的行，
                # 与随后刷新 `/api/stats/events` 看到的是同一条（含 rowid 游标）。
                written.append((cursor.lastrowid, event))
        # 快照失效每批一次即可：它查询的是明细表，一批里任何一行都足以让
        # 「刚观测到的真扣费」立刻参与选号。
        self._invalidate_paid_snapshot()
        for rowid, event in written:
            self._notify(rowid, event)

    def flush(self) -> int:
        """把队列里尚未落库的明细写掉，返回本次写入的行数。

        稳定状态下队列是空的（`record()` 等本行提交），这个方法覆盖两个场景：
        进程退出（`atexit` 兜底）与测试里需要「把残留的批次刷干净」。
        写失败照旧抛给调用方（`atexit` 钩子自己吞并告警）。
        """
        with self._write_lock:
            return self._write_pending()

    def write_failures(self) -> int:
        """进程内统计写入失败的行数（供 `/metrics` 接线，只读）。

        只提供 getter 是因为 `/metrics` 的装配点不在本模块所有权内；主控接线时
        渲染成 `coding2api_stats_write_failures_total` 即可。语义与
        `error_totals()` 一致：进程内计数，Prometheus 把下降当 reset。
        """
        with self._pending_lock:
            return self._write_failures

    def _invalidate_paid_snapshot(self) -> None:
        """通知「实测扣费」快照作废（未装配 / 出问题都不影响写入）。

        放在事务提交之后：快照查询要读到这一行才有意义。
        """
        if self._on_write is None:
            return
        try:
            self._on_write()
        except Exception as error:  # noqa: BLE001 - 快照失效失败不能影响统计写入
            logger.warning("实测扣费快照失效失败: %s", error)

    def _notify(self, rowid: int | None, event: UsageEvent) -> None:
        """把刚写入的明细推给实时流订阅者（未装配 / 出问题都不影响写入）。

        广播在**事务提交之后**：订阅者收到就能立刻用 rowid 接着翻页，不会
        看到一条回滚掉的记录。回调异常一律吞掉——统计是旁路，绝不能让它
        把聊天响应搞失败。
        """
        if self._on_record is None:
            return
        # `tps` / `tps_visible` 是派生列（库里不存）：实时流行在广播点就地算，
        # 规则与 /api/stats/events 的 SQL 列同源（`row_speed`）。
        visible_tps, total_tps = row_speed(
            ok=event.ok, output_tokens=event.output_tokens,
            reasoning_tokens=event.reasoning_tokens,
            latency_ms=event.latency_ms, ttfb_ms=event.ttfb_ms)
        payload = {
            "rowid": rowid,
            "id": event.id,
            "ts": event.ts,
            "username": event.username,
            "provider": event.provider,
            "model": event.model,
            "credential_id": event.credential_id,
            "ok": int(event.ok),
            "error_type": event.error_type,
            "input_tokens": event.input_tokens,
            "output_tokens": event.output_tokens,
            "reasoning_tokens": event.reasoning_tokens,
            "cached_tokens": event.cached_tokens,
            "cache_creation_tokens": event.cache_creation_tokens,
            "credit": event.credit,
            "credit_estimated": int(event.credit_estimated),
            "cost_usd": event.cost_usd,
            "cost_cny": event.cost_cny,
            "latency_ms": event.latency_ms,
            "ttfb_ms": event.ttfb_ms,
            # 逐请求速度（派生列，见 `_notify` 开头）：与明细端点同规则
            "tps": total_tps,
            "tps_visible": visible_tps,
            "request_id": event.request_id,
            "cache_hit": int(event.cache_hit),
            "tool_type": event.tool_type,
            "tool_calls": event.tool_calls,
            "tool_results": event.tool_results,
        }
        try:
            self._on_record(payload)
        except Exception as error:  # noqa: BLE001 - 实时流失败不影响统计写入
            logger.warning("实时事件广播失败: %s", error)

    @staticmethod
    def _bump_hourly(conn, event: UsageEvent) -> None:
        """把一条明细增量累加进所属小时行（同 key 则累加，不存在则插入）。

        同一事务里写两张汇总表：`usage_hourly`（按人/渠道/模型，服务总览与图表）
        与 `usage_hourly_dim`（多带凭证/Key/错误类型，服务明细被清理后的按凭证
        与按 Key 统计）。两张表的值都由同一条明细算出，不会互相漂移。

        列清单只在模块顶部常量（`_HOURLY_TABLES` / `_HOURLY_DIM_*`）里定义一次，
        两张表必须逐列相等这一点由共用的列元组保证，并由 tests/stats/
        test_collector.py 的逐列相等断言兜住「有人改常量只改一处」，不靠人记。
        """
        values = _hourly_values(event)
        _hourly_upsert_row(conn, "usage_hourly", values)
        _hourly_upsert_row(conn, "usage_hourly_dim", values)

    def window_error_rate(self, *, since: int) -> tuple[int, int]:
        """近窗口内的 (请求数, 失败数)，供上游错误率告警。

        读明细表 `usage_events` 而不是小时汇总：告警窗是分钟级（默认 15 分钟），
        小时粒度要么整点才更新、要么跨小时口径错乱。明细只保留一个保留期，而告警
        只看最近几十分钟，不受保留期影响。

        `failed` **排除** `client_disconnect`：那是客户端自己关掉页面/连接，
        与上游健康无关；算进去会让「用户随手关页面」触发上游错误率告警
        （文案明确写的是「上游错误率」）。谓词与失败归因排行共用
        `query.not_non_upstream_sql()`（同一 `NON_UPSTREAM_ERROR_TYPES`），
        禁止在本文件内联字面量——两处漂移正是 COD-102 的成因。

        分母仍是**全部请求**（含 client_disconnect）：告警问的是「这窗里有多少
        比例的请求因上游失败掉」，中断请求属于被观测的总体，把它从分母剔掉
        会让样本量凭空变小、更容易被少数上游错误顶过阈值。
        """
        upstream_only = not_non_upstream_sql()
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS requests, "
            f"COALESCE(SUM(CASE WHEN ok = 0 AND {upstream_only} "
            "THEN 1 ELSE 0 END), 0) AS failed "
            "FROM usage_events WHERE ts >= ? AND tool_type IS NULL",
            (since,)).fetchone()
        return int(row["requests"] or 0), int(row["failed"] or 0)

    def window_dead_channels(self, *, since: int,
                            min_requests: int) -> list[dict[str, Any]]:
        """近窗口内「有流量但一次都没成功」的渠道，供渠道死亡告警。

        判据是**零成功**而不是错误率：officeace 2026-11-08 积分耗尽后回的是
        流内 401，请求记录 `ok=0`；同类故障也可能整批走 fallback 而完全不落在
        本渠道的 `ok=1` 上。按错误率算会被 `failed/requests` 的高阈值稀释，
        而「这个渠道在当前窗口内一次都没成功」是一个不会误判的信号。

        `min_requests` 过滤掉样本过少的渠道（一次失败就报警等于噪声）。返回
        `[{provider, requests, last_ok}]`，`last_ok` 供文案说明「多久没成功」。
        """
        rows = self._db.connect().execute(
            "SELECT provider, COUNT(*) AS requests, "
            "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_count, "
            "MAX(CASE WHEN ok = 1 THEN ts END) AS last_ok "
            "FROM usage_events WHERE ts >= ? GROUP BY provider",
            (since,)).fetchall()
        return [
            {"provider": row["provider"], "requests": int(row["requests"] or 0),
             "last_ok": int(row["last_ok"]) if row["last_ok"] is not None else None}
            for row in rows
            if int(row["requests"] or 0) >= max(1, min_requests)
            and int(row["ok_count"] or 0) == 0
        ]

    def window_key_usage(self, *, since: int,
                         limit: int = 50) -> list[dict[str, Any]]:
        """近窗口内按 API Key 聚合的用量（token 降序），供「单 Key 暴涨」告警。

        只统计带 `api_key_id` 的明细：Cookie 会话（Playground）没有 Key，
        按 Key 告警对它们无意义。`tokens` 是输入+输出之和，缺字段按 0 计
        （上游未上报时不给假数据，0 就是 0）。`limit` 只捞最重的几个 Key——
        告警不需要全量列表，全量在按 Key 统计页。
        """
        rows = self._db.connect().execute(
            "SELECT api_key_id, username, COUNT(*) AS requests, "
            "COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0)"
            " AS tokens "
            "FROM usage_events WHERE ts >= ? AND api_key_id IS NOT NULL "
            "GROUP BY api_key_id, username ORDER BY tokens DESC LIMIT ?",
            (since, max(1, limit))).fetchall()
        return [{"api_key_id": row["api_key_id"], "username": row["username"],
                 "requests": int(row["requests"] or 0),
                 "tokens": int(row["tokens"] or 0)} for row in rows]

    def window_cost(self, *, since: int) -> tuple[float, int, int]:
        """近窗口成本（人民币）：`(已花费, 可定价小时数, 总小时数)`。

        读小时汇总（永久保留，与统计页同口径）。后两项给告警文案用：成本只
        覆盖「匹配到 OpenRouter 刊例价 + 当时汇率」的明细，未定价模型是 0 贡献，
        覆盖率低时预算告警会偏乐观——detail 里写明覆盖情况，不假装准确。
        """
        row = self._db.connect().execute(
            "SELECT COALESCE(SUM(cost_cny_sum), 0) AS spent, "
            "COALESCE(SUM(CASE WHEN cost_known > 0 THEN 1 ELSE 0 END), 0) AS known, "
            "COUNT(*) AS hours "
            "FROM usage_hourly WHERE hour_utc >= ?", (since,)).fetchone()
        return (float(row["spent"] or 0), int(row["known"] or 0),
                int(row["hours"] or 0))

    def error_totals(self) -> list[tuple[str, str, int]]:
        """进程内「渠道 × 失败原因」累计计数（稳定排序）。

        只统计**受控**错误类型（`CONTROLLED_ERROR_TYPES`，`error_type` 为
        None 的失败不计入）。返回 (provider, kind, count)，供 `/metrics`
        渲染 `coding2api_upstream_errors_total{provider,kind}`。
        """
        return sorted((provider, kind, count)
                      for (provider, kind), count in self._error_totals.items())

    def purge_expired(self, retention_days: int = 45, now: int | None = None) -> int:
        """明细按保留期（默认 45 天）清理；小时汇总永久（PROPOSAL §6）。

        默认值与 `Settings.retention_days` 一致，生产路径由 `RetentionTask`
        显式传入运行时生效值（可热更）。

        切点向上对齐到小时边界：只删**整个小时都已过期**的明细。
        这不是保守取值而是正确性要求——`rollup_hourly` 对整行用 REPLACE
        语义，只有保证「仍有明细的小时保有全部明细」，重算才精确；
        若把边界小时只删一半，下一轮 rollup 会把汇总行覆盖为剩下的那一半，
        永久丢掉被删部分（已过期明细无法再从明细找回）。
        代价：明细最多多留 1 小时。`content_rejected` 明细是申诉凭证，默认
        永久保留（不受保留期回收，COD-358）。
        """
        raw_cutoff = int(now if now is not None else time.time()) - retention_days * 86400
        cutoff = (raw_cutoff // 3600 + 1) * 3600
        with self._db.transaction() as conn:
            # COD-358：content_rejected 是内容拒绝的逐行申诉凭证，默认永久保留，
            # 不随保留期过期；只有 purge_failure_stats.py 显式 --yes 才可删除。
            cursor = conn.execute(
                "DELETE FROM usage_events WHERE ts < ?"
                f" AND (error_type IS NULL OR error_type != '{CONTENT_REJECTED_ERROR_TYPE}')",
                (cutoff,))
        return cursor.rowcount

    def rollup_hourly(self, since: int | None = None,
                      until: int | None = None) -> int:
        """把明细汇总进小时表（幂等 upsert）。

        默认汇总全部明细：小时汇总要永久保留，不能因为「只看最近 N 小时」
        而丢掉历史数据。需要增量时由调用方显式传 since。

        `until`（时间戳上界，左闭右开）把重算范围收窄成有限区间，**区间外的
        汇总行一行都不动**：明细已被保留期裁剪、或旧版秒级切点删残的小时，
        整行 REPLACE 会把它们覆盖成残缺值，收窄范围是唯一不依赖「先重算再
        还原」的保护方式（运维脚本 `purge_failure_stats` 用它把重算集合压成
        「本次删除覆盖的小时」，见 `scripts/_common.sync_hourly`）。

        整行 REPLACE 语义要求「有明细的小时保有全部明细」——
        `purge_expired` 按整小时删除来保这个前提（见其 docstring）。

        列清单与逐列聚合表达式分别见模块常量 `_HOURLY_TABLES` 与
        `_HOURLY_ROLLUP_EXPRESSIONS`，本方法不再逐列枚举。
        """
        with self._db.transaction() as conn:
            cursor = _hourly_upsert_rollup(conn, "usage_hourly", since, until)
            # 全维度表同样重算。两张表的聚合值必须一致（同一条明细、同一套
            # SUM 口径），所以放在同一事务里，避免中途失败留下「一张新一张旧」；
            # 列清单与聚合表达式同样只在模块常量里定义一次。
            _hourly_upsert_rollup(conn, "usage_hourly_dim", since, until)
        return cursor.rowcount


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    # 拒绝 NaN/Inf：它们会进 SQLite 聚合，合法行一旦被污染就再也回不来（L1）。
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric

