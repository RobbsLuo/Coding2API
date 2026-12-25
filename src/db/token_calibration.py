"""按 (渠道, 模型) 校准上下文压缩的 token 估算系数（issue #331）。

**为什么需要它**：`engine/compress.py` 的 `estimate_tokens` 是纯启发式静态权重
（中文 1.0 / 数字 0.33 / 其他 0.25），不同国产模型 tokenizer 的中文切分差异能
到 1-2 token/字；估算偏低时 `estimate_messages(messages) <= budget` 提前成立，
压缩根本不触发。`usage_events.input_tokens` 是上游返回的真实值，同一行旁路记下
当时发往上游的估算值 `input_tokens_estimate`，两者比值的中位数就是该渠道该模型
的真实校准系数。

**为什么中位数**：缓存命中 / 工具定义不计入估算的偏差会拉高单条比值，均值容易被
离群请求带偏；中位数抗离群。**样本不足回退 1.0**（与「未知窗口不压缩」的保守
纪律一致）；系数钳制在 `[0.8, 2.0]`，避免脏数据把预算打飞。

**性能取舍**：按渠道懒加载 + TTL 快照（单渠道一次查询、按 `idx_usage_ts` 时间窗
走索引，再在内存里按归一键取中位数）；无 DB / 查询失败一律回退 1.0——校准是
增益，不能成为请求路径的故障源。
"""

from __future__ import annotations

import logging
import math
import sqlite3
import statistics
import time
from collections.abc import Callable

from ..provider.naming import normalize_model_key

logger = logging.getLogger(__name__)

#: 观测窗口与快照 TTL 同 `db/paid_models.py`：7 天覆盖完整用量周期，同时让
#: tokenizer / 模型版本变化后一周内自动收敛；10 分钟 TTL 对 tokenization 变化足够。
OBSERVATION_WINDOW_SECONDS = 7 * 24 * 3600
SNAPSHOT_TTL_SECONDS = 600.0

#: 样本不足回退 1.0：少于该条数的中位数噪声太大（单条小请求就能把系数带飞）。
MIN_SAMPLES = 20
#: 系数钳制区间：估算与真实用量差 20% 以内不校正；最多信到 2 倍（中文场景）。
MIN_FACTOR = 0.8
MAX_FACTOR = 2.0
#: 单渠道取最近多少条成功明细算中位数（走 `idx_usage_ts` 倒序扫，不扫全表）。
MAX_ROWS_PER_PROVIDER = 2000


class TokenCalibrationRepository:
    """`usage_events` 里真实 `input_tokens / input_tokens_estimate` 的中位数。

    `factor(provider_id, model)` 返回 `[0.8, 2.0]` 的系数，样本不足或查询失败
    返回 1.0；快照按渠道缓存 `ttl` 秒（按 model 归一键在内存里分组，一次查询
    服务该渠道的所有模型）。
    """

    def __init__(self, db, *, read_pool=None,
                 window: int = OBSERVATION_WINDOW_SECONDS,
                 ttl: float = SNAPSHOT_TTL_SECONDS,
                 min_samples: int = MIN_SAMPLES,
                 now_fn: Callable[[], float] = time.monotonic,
                 time_fn: Callable[[], float] = time.time) -> None:
        self._db = db
        # 只读连接来源（COD-330）：与 stats/log 查询同口径复用 `ReadOnlyPool`，
        # 避免 TTL 到期后的全渠道扫描占用主写连接、与写事务争锁；为 None 时
        # 回退主连接（测试 / 未注入只读池的场景）。
        self._read_pool = read_pool
        self._window = window
        self._ttl = ttl
        self._min_samples = min_samples
        self._now = now_fn
        self._time = time_fn
        # provider → (单调时刻, {(provider, 归一键): 系数})
        self._snapshot: dict[str, tuple[float, dict[tuple[str, str], float]]] = {}

    def invalidate(self, provider_id: str | None = None) -> None:
        """丢弃快照；`provider_id=None` 清全部（测试 / 运维脚本用）。"""
        if provider_id is None:
            self._snapshot.clear()
        else:
            self._snapshot.pop(provider_id, None)

    def factor(self, provider_id: str, model: str) -> float:
        """该 (渠道, 模型) 的校准系数；无样本 / 异常时返回 1.0。"""
        snapshot = self._snapshot.get(provider_id)
        moment = self._now()
        if snapshot is None or moment - snapshot[0] >= self._ttl:
            try:
                factors = self._query(provider_id)
            except sqlite3.Error as error:
                logger.warning("token 校准查询失败（provider=%s）: %s",
                               provider_id, error)
                return 1.0
            snapshot = (moment, factors)
            self._snapshot[provider_id] = snapshot
        key = (provider_id, normalize_model_key(model))
        value = snapshot[1].get(key)
        if value is None or not math.isfinite(value) or value <= 0:
            return 1.0
        return min(max(value, MIN_FACTOR), MAX_FACTOR)

    def _query(self, provider_id: str) -> dict[tuple[str, str], float]:
        since = int(self._time()) - self._window
        sql = (
            "SELECT model, input_tokens, input_tokens_estimate FROM usage_events "
            "WHERE ts >= ? AND provider = ? AND ok = 1 "
            "AND input_tokens IS NOT NULL AND input_tokens > 0 "
            "AND input_tokens_estimate IS NOT NULL AND input_tokens_estimate > 0 "
            "ORDER BY ts DESC LIMIT ?")
        params = (since, provider_id, MAX_ROWS_PER_PROVIDER)
        if self._read_pool is not None:
            with self._read_pool.connection() as conn:
                rows = conn.execute(sql, params).fetchall()
        else:
            rows = self._db.connect().execute(sql, params).fetchall()
        buckets: dict[tuple[str, str], list[float]] = {}
        for row in rows:
            key = (provider_id, normalize_model_key(row["model"]))
            buckets.setdefault(key, []).append(
                float(row["input_tokens"]) / float(row["input_tokens_estimate"]))
        return {key: statistics.median(values)
                for key, values in buckets.items()
                if len(values) >= self._min_samples}
