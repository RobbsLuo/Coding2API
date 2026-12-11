"""按「模型 + 窗口」聚合排名的共用骨架（成本档 / 延迟档）。

延迟档（`engine/latency.py`）与成本档（`engine/cost.py`）的选号辅助只差聚合
口径：窗口长度、样本阈值、TTL 缓存、缓存上界、`live()` 热更取参全一致。这里
把这些共同部分收在一处，子类只实现 `aggregate(rows, min_samples)`：

* 缓存键是**模型名**（来自请求，数量不可信）：命中且未过期直接复用，超上界整
  表丢弃，避免无界增长。
* `window` / `min_samples` 收标量或零参 callable（热更，见 `config.live`），
  每次重算时现取，管理台改完下一个请求即生效。
* `source(since, model)` 由调用方注入（生产的实现读 `usage_events`），基类不
  依赖数据库，测试可传假实现。

两档的默认数值各自独立定义在各自模块里：调延迟档的口径不该顺手改掉成本档。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from typing import Any

from ..config import live


class WindowRanking(ABC):
    """`(凭证, 模型)` → 窗口内的聚合指标，带短 TTL 有界缓存。

    子类必须给出 `aggregate(rows, min_samples)`；缓存与取参逻辑不重复实现。
    """

    #: 缓存里最多留多少个模型的结论；超了整表丢弃（重新聚合一次，代价可控）。
    max_models: int = 64

    def __init__(self, source: Callable[[int, str], Iterable[Any]],
                 *, window: object, min_samples: object,
                 ttl: float,
                 now_fn: Callable[[], float] = time.time) -> None:
        self._source = source
        self._window = live(window)
        self._min_samples = live(min_samples)
        self._ttl = ttl
        self._now = now_fn
        # 模型 → (聚合时刻, {credential_id: 聚合值})
        self._cache: dict[str, tuple[float, dict[str, float]]] = {}

    def invalidate(self) -> None:
        """丢弃全部缓存（窗口/阈值被热更后由调用方决定是否调用）。"""
        self._cache.clear()

    @abstractmethod
    def aggregate(self, rows: Iterable[Any], min_samples: int) -> dict[str, float]:
        """把 `source` 给出的原始行折成 `{credential_id: 聚合值}`。

        样本数不足、缺字段的凭证不出现在结果里；丢弃口径由子类决定。
        """

    def ranks_for(self, model: str) -> dict[str, float]:
        """该模型下各凭证的聚合值；样本不足 / 无数据的凭证**不出现**。"""
        now = self._now()
        cached = self._cache.get(model)
        if cached is not None and now - cached[0] < self._ttl:
            return cached[1]
        since = int(now) - max(int(self._window()), 0)
        minimum = max(int(self._min_samples()), 1)
        ranks = self.aggregate(self._source(since, model), minimum)
        if len(self._cache) >= self.max_models:
            # 模型名来自请求（不可信数量），缓存必须有界。
            self._cache.clear()
        self._cache[model] = (now, ranks)
        return ranks
