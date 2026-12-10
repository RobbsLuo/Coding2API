"""延迟档：按最近窗口内的 p50 延迟给候选排序（默认关闭）。

数据源是 `usage_events` **已有**的 `latency_ms` 列（executor 每次请求都写），
不加表、不加列。口径：

* 只取 `ok = 1` 且 `latency_ms IS NOT NULL` 的**成功**行——失败请求的耗时是
  超时/错误路径，不代表正常响应速度，混进中位数会把「总是快速报错」的号
  排到最前面。
* 按 **模型 + 凭证** 聚合：跨模型比延迟没有意义（同一个号跑大模型必然更慢）。
  模型键用归一模型名（与成功行的 `model` 列一致）。
* 用**中位数**（p50）而非均值：一两条超时就会把均值拉偏。
* 样本数低于阈值的凭证视为**无数据**（排在有样本的后面），不拿 2 条样本
  去否定一个号。

聚合结果按模型做短 TTL 缓存（默认 30s）：选号是每请求一次的热路径，窗口内
的延迟分布变化很慢，没必要每次选号都扫一遍明细表。缓存键含模型名，避免
A 模型的结论套到 B 模型上。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Sequence

from ..config import live

# 默认窗口 30 分钟、样本阈值 5 条：窗口短到能反映「当前这一阵」的速度，又长到
# 单账号在中等流量下能凑够样本。两者都可热更（见 runtime_settings）。
LATENCY_WINDOW_SECONDS = 30 * 60
LATENCY_MIN_SAMPLES = 5
# 选号热路径的缓存 TTL：30s 内的新样本不会改变结论（中位数对单条不敏感）。
LATENCY_SNAPSHOT_TTL_SECONDS = 30.0
# 缓存里最多留多少个模型的结论；超了整表丢弃（重新聚合一次，代价可控）。
LATENCY_MAX_MODELS = 64


def percentile_50(samples: Sequence[int]) -> float:
    """中位数（偶数样本取中间两个的均值），空样本返回 0。"""
    if not samples:
        return 0.0
    ordered = sorted(samples)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def latency_rows(db, since: int, model: str) -> list[tuple[str, int]]:
    """窗口内某模型的成功请求耗时：[(credential_id, latency_ms), ...]。

    只读 `usage_events` 现有列（`ts` / `ok` / `latency_ms` / `credential_id` /
    `model`），走 `idx_usage_ts` 的时间范围；不加索引、不加列。
    """
    rows = db.connect().execute(
        "SELECT credential_id, latency_ms FROM usage_events "
        "WHERE ts >= ? AND ok = 1 AND latency_ms IS NOT NULL "
        "AND credential_id IS NOT NULL AND model = ?",
        (since, model)).fetchall()
    return [(row["credential_id"], row["latency_ms"]) for row in rows]


class LatencyRanking:
    """`(凭证, 模型)` → 窗口内 p50 延迟，带短 TTL 缓存。

    `source(since, model)` 给出 `[(credential_id, latency_ms), ...]`；判定本身
    不依赖数据库，测试可注入假实现。`window` / `min_samples` 传标量或零参
    callable（热更），见 `config.live`。
    """

    def __init__(self, source: Callable[[int, str], Iterable[tuple[str, int]]],
                 *, window: object = LATENCY_WINDOW_SECONDS,
                 min_samples: object = LATENCY_MIN_SAMPLES,
                 ttl: float = LATENCY_SNAPSHOT_TTL_SECONDS,
                 now_fn: Callable[[], float] = time.time) -> None:
        self._source = source
        self._window = live(window)
        self._min_samples = live(min_samples)
        self._ttl = ttl
        self._now = now_fn
        # 模型 → (聚合时刻, {credential_id: p50})
        self._cache: dict[str, tuple[float, dict[str, float]]] = {}

    def invalidate(self) -> None:
        """丢弃全部缓存（窗口/阈值被热更后由调用方决定是否调用）。"""
        self._cache.clear()

    def p50_for(self, model: str) -> dict[str, float]:
        """该模型下各凭证的 p50 延迟；样本不足或无数据的凭证**不出现**在结果里。"""
        now = self._now()
        cached = self._cache.get(model)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        since = int(now) - max(int(self._window()), 0)
        minimum = max(int(self._min_samples()), 1)
        buckets: dict[str, list[int]] = {}
        for credential_id, latency in self._source(since, model):
            if not credential_id or latency is None:
                continue
            buckets.setdefault(credential_id, []).append(int(latency))
        ranks = {
            credential_id: percentile_50(samples)
            for credential_id, samples in buckets.items()
            if len(samples) >= minimum
        }
        if len(self._cache) >= LATENCY_MAX_MODELS:
            # 模型名来自请求（不可信数量），缓存必须有界：超了整表丢，代价是
            # 下一批选号各重算一次聚合。
            self._cache.clear()
        self._cache[model] = (now, ranks)
        return ranks
