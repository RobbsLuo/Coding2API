"""成本档：按最近窗口内的实测单位价给候选排序（默认关闭）。

与 `engine/latency.py` 同构（窗口 / 样本阈值 / TTL 常量直接复用），只换聚合
口径。数据源是 `usage_events` **已有**的 `cost_usd` 与 token 列（写入时按刊例
价定值，见 `src/pricing.py`），不加表、不加列。口径：

* 只取 `ok = 1`、`cost_usd IS NOT NULL` 且有 token 的**成功**行——失败请求的
  成本是错误路径上的部分计费，不能代表这条渠道跑正常流量的单价。
* 按 **模型 + 凭证** 聚合：不同模型的 input/output 配比不同，跨模型比单价
  没有意义。模型键用归一模型名（与成功行的 `model` 列一致）。
* 单位价 = Σ`cost_usd` / Σ(`input_tokens` + `output_tokens`)。分母与计价口径
  对齐：`estimate_cost_usd` 把缓存读 / 写 token 算在 `input_tokens` 之内
  （`cached_tokens` 只是其中命中部分），所以 input + output 就是计费 token
  总量，不重复计缓存。**不做**上游积分 → 货币换算，只复用既有落库值。
* 样本数低于阈值或 token 总量为 0 的凭证视为**无数据**（排在有数据的后面），
  不拿 2 条样本去否定一个号。
* 单价**升序**即便宜者优先。

聚合结果按模型做短 TTL 缓存（与延迟档同为 30s）：选号是每请求一次的热路径，
窗口内的单价变化很慢，没必要每次选号都扫一遍明细表。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable

from ..config import live
from .latency import (
    LATENCY_MIN_SAMPLES,
    LATENCY_SNAPSHOT_TTL_SECONDS,
    LATENCY_WINDOW_SECONDS,
)

# 与延迟档对齐：同一窗口、同一样本阈值、同一缓存 TTL、同一缓存上界。
COST_WINDOW_SECONDS = LATENCY_WINDOW_SECONDS
COST_MIN_SAMPLES = LATENCY_MIN_SAMPLES
COST_SNAPSHOT_TTL_SECONDS = LATENCY_SNAPSHOT_TTL_SECONDS
COST_MAX_MODELS = 64


def cost_rows(db, since: int, model: str) -> list[tuple[str, float, int]]:
    """窗口内某模型的成功请求：[(credential_id, cost_usd, billed_tokens), ...]。

    只读 `usage_events` 现有列（`ts` / `ok` / `cost_usd` / `input_tokens` /
    `output_tokens` / `credential_id` / `model`），走 `idx_usage_ts` 的时间
    范围；不加索引、不加列。`billed_tokens` 缺失按 0 计（聚合时会被剔除）。
    """
    rows = db.connect().execute(
        "SELECT credential_id, cost_usd, input_tokens, output_tokens "
        "FROM usage_events WHERE ts >= ? AND ok = 1 AND cost_usd IS NOT NULL "
        "AND credential_id IS NOT NULL AND model = ?",
        (since, model)).fetchall()
    return [(row["credential_id"], float(row["cost_usd"]),
             int(row["input_tokens"] or 0) + int(row["output_tokens"] or 0))
            for row in rows]


class CostRanking:
    """`(凭证, 模型)` → 窗口内实测单位价（USD / token），带短 TTL 缓存。

    `source(since, model)` 给出 `[(credential_id, cost_usd, billed_tokens), ...]`；
    判定本身不依赖数据库，测试可注入假实现。`window` / `min_samples` 传标量
    或零参 callable（热更），见 `config.live`。
    """

    def __init__(self, source: Callable[[int, str], Iterable[tuple[str, float, int]]],
                 *, window: object = COST_WINDOW_SECONDS,
                 min_samples: object = COST_MIN_SAMPLES,
                 ttl: float = COST_SNAPSHOT_TTL_SECONDS,
                 now_fn: Callable[[], float] = time.time) -> None:
        self._source = source
        self._window = live(window)
        self._min_samples = live(min_samples)
        self._ttl = ttl
        self._now = now_fn
        # 模型 → (聚合时刻, {credential_id: 单价})
        self._cache: dict[str, tuple[float, dict[str, float]]] = {}

    def invalidate(self) -> None:
        """丢弃全部缓存（窗口/阈值被热更后由调用方决定是否调用）。"""
        self._cache.clear()

    def unit_cost_for(self, model: str) -> dict[str, float]:
        """该模型下各凭证的实测单位价；样本不足 / 无数据的凭证**不出现**。"""
        now = self._now()
        cached = self._cache.get(model)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        since = int(now) - max(int(self._window()), 0)
        minimum = max(int(self._min_samples()), 1)
        samples: dict[str, int] = {}
        totals: dict[str, float] = {}
        tokens: dict[str, int] = {}
        for credential_id, cost, billed in self._source(since, model):
            if not credential_id or cost is None:
                continue
            billed = max(int(billed or 0), 0)
            if billed <= 0:
                # 分母不可用：拿 0 token 折算单价会得出无穷大/免费，宁可丢样本。
                continue
            samples[credential_id] = samples.get(credential_id, 0) + 1
            totals[credential_id] = totals.get(credential_id, 0.0) + float(cost)
            tokens[credential_id] = tokens.get(credential_id, 0) + billed
        ranks = {
            credential_id: totals[credential_id] / tokens[credential_id]
            for credential_id, count in samples.items()
            if count >= minimum
        }
        if len(self._cache) >= COST_MAX_MODELS:
            # 模型名来自请求（不可信数量），缓存必须有界：超了整表丢，代价是
            # 下一批选号各重算一次聚合。
            self._cache.clear()
        self._cache[model] = (now, ranks)
        return ranks
