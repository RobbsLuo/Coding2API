"""按 (渠道, 模型) 的最小请求间隔节流（热更 `model_chat_min_intervals`）。

为什么需要独立于 `tasks/pacer.py`：Pacer 的桶键是「渠道 + 凭证身份」，服务
的是**账号级**频率风控（CodeBuddy 5s、CodeArts 并发 3）。上游还有一类
**模型级**限流——同一个号换模型立即可用（`ErrKind.MODEL` 的 6004 就是这种），
反过来「某模型被限速」也不该拖住同号的其它模型。Pacer 按凭证分桶时，两条
约束挤在一个桶里，只能二选一：

- 用凭证桶的间隔 → 一个模型的限流会把该号所有模型一起拖慢；
- 不用 → 事前完全没有保护，只能等上游 429 后被动冷却。

本模块补的是事前那一档：配置 `渠道:模型=秒`（渠道可省 = 所有渠道，模型支持
fnmatch glob），只对命中的请求补足「距该桶上次请求开始」的间隔。

纪律：

- **默认空 = 零行为变化**：没有配置时 `wait()` 立即返回，不建桶、不取时间。
- 只「向上等待」，不并发上限：等完就放行，不占在途租约（调用点在 `_lease`
  之前），因此不会把 pacer 的并发名额算到等待里去。
- 桶数有上限：每桶只在首次使用时建，进程内 LRU 淘汰，防止畸形成百上千个
  模型名把内存撑起来（模型名来自客户端请求，属不可信输入）。
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable

# 桶数上限：模型名由客户端请求决定，不设上限等于允许无界内存增长。
MAX_BUCKETS = 512

# `渠道:模型=秒` / `模型=秒`：渠道与模型都允许 fnmatch glob（`*` / `?`）。
_ENTRY_SPLIT = re.compile(r"[;,]")


def parse_model_intervals(raw: object) -> tuple[tuple[str, str, float], ...]:
    """配置文本 → `((渠道 glob, 模型 glob, 间隔秒), …)`。

    格式：`渠道:模型=秒`（渠道省略 = `*`），条目用 `;` 或 `,` 分隔。
    宽容解析：空段 / 缺 `=` / 秒数非正 / glob 非法一律跳过——一行坏配置不能
    让整个网关起不来，也不能顺手把别的合法条目丢掉（与 `MODEL_ALIASES` /
    `MODEL_FALLBACK_GROUPS` 同一方针）。
    """
    if not isinstance(raw, str) or not raw.strip():
        return ()
    out: list[tuple[str, str, float]] = []
    for chunk in _ENTRY_SPLIT.split(raw):
        entry = chunk.strip()
        if not entry or "=" not in entry:
            continue
        head, _, seconds = entry.rpartition("=")
        try:
            interval = float(seconds.strip())
        except ValueError:
            continue
        if interval <= 0:
            continue
        provider, colon, model = head.partition(":")
        if colon:
            provider = provider.strip() or "*"
            model = model.strip()
        else:
            # 无 `:` = 只给模型名：对所有渠道生效（最常用的写法）
            provider, model = "*", head.strip()
        if not model:
            continue
        # glob 里只有 `*` / `?` 是有意义的元字符；其余原样（模型名含 `.`/`-`
        # 是常态，不当正则处理）。
        if "[" in model or "]" in model:
            continue
        out.append((provider, model, interval))
    return tuple(out)


def interval_for(parsed: tuple[tuple[str, str, float], ...],
                 provider: str, model: str) -> float:
    """命中间隔：**最后一条匹配生效**（同 glob 写两遍时后者覆盖前者）。

    匹配口径与 `auth.access.model_allowed` 一致：大小写不敏感、fnmatch glob。
    """
    if not parsed:
        return 0.0
    import fnmatch

    name = (model or "").strip().lower()
    provider_id = (provider or "").strip().lower()
    matched = 0.0
    for rule_provider, rule_model, seconds in parsed:
        if not fnmatch.fnmatchcase(provider_id, rule_provider.lower()):
            continue
        if fnmatch.fnmatchcase(name, rule_model.lower()):
            matched = seconds
    return matched


class ModelRateLimiter:
    """进程内「每 (渠道, 模型) 最小间隔」闸门；配置现读，故天然支持热更。"""

    def __init__(self, rules: Callable[[], object],
                 *, sleep: Callable[[float], Awaitable[None]] | None = None,
                 now: Callable[[], float] | None = None) -> None:
        # 存取值器而不是解析结果：热更后下一次请求立即按新配置计算
        self._rules = rules
        self._sleep = sleep
        self._now = now or time.monotonic
        # 桶 → 上次请求的开始时刻；OrderedDict 供超限时淘汰最久未用的桶
        self._last: OrderedDict[tuple[str, str], float] = OrderedDict()

    def _parsed(self) -> tuple[tuple[str, str, float], ...]:
        return parse_model_intervals(self._rules())

    async def wait(self, provider: str, model: str) -> None:
        """按需等待，使本次请求距同桶上次开始 ≥ 配置间隔。

        `sleep` 延迟注入（生产用 `asyncio.sleep`，测试替换为记录器）：
        测试里真睡会拖慢整套用例，而这个模块的全部逻辑就是「该等多久」。
        """
        parsed = self._parsed()
        if not parsed:
            return
        seconds = interval_for(parsed, provider, model)
        if seconds <= 0:
            return
        bucket = ((provider or "").strip().lower(), (model or "").strip().lower())
        current = self._now()
        last = self._last.get(bucket)
        if last is not None:
            remaining = seconds - (current - last)
            if remaining > 0:
                sleep = self._sleep
                if sleep is None:
                    import asyncio

                    await asyncio.sleep(remaining)
                else:
                    await sleep(remaining)
                current = self._now()
        self._last[bucket] = current
        self._last.move_to_end(bucket)
        if len(self._last) > MAX_BUCKETS:
            self._last.popitem(last=False)

    def clear(self) -> None:
        """清空桶（测试与配置热更后的重置用）。"""
        self._last.clear()