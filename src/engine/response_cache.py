"""精确匹配响应缓存（可选，默认关闭）。

为什么只做**精确**缓存：命中语义缓存要判断「两条 prompt 意思是否相同」，
判错就是把 A 的回答交给 B——在免费额度池里这直接是错误答案外加串号隐私
风险；精确缓存只在「同 Key + 同模型 + 同请求体（去掉流式开关）」时命中，
语义边界与上游完全一致（同输入同输出），没有猜测。

作用域为什么包含 API Key：本仓按 Key 计量、按 Key 做配额与白名单，跨 Key
共享缓存等于 A 的 payload 命中后 B 拿到 A 的回答（含 system prompt 里的
私有上下文），并把 B 的统计记成命中而没有真实上游调用。故缓存键含 Key id，
无 Key 的调用（管理台 Playground 会话直连）不进缓存——那里额度按人算，
缓存会绕过用户的每日配额。

计费口径（本期刻意选择，见 PROPOSAL「响应缓存」）：**命中即免单**——
明细记 `error_type='cache_hit'`，token / credit / 成本四列一律 NULL。
理由：上游根本没被调用，既不消耗额度也不产生扣费；落上游的 token 数会
让月度账单与 Key 配额把一个没发生的调用算成已发生，`usage_hourly.requests`
也会虚高。命中行本身就是「有一次请求、零上游开销」的事实记录，统计页按
`error_type=cache_hit` 单独可见。

进程内实现（单进程部署，与 inflight / half_open 等同构）：不落库、重启
清空，容量按条数上限，TTL 按秒。存的是**事件序列**而不是成品帧，因此三条
出口（chat / messages / responses）都能从同一份缓存重放并各自翻译自己的
协议帧。已出首帧的流式响应不缓存（见 `is_cacheable` 与 executor 的
`_stream_loop`），带工具调用的响应也不缓存（工具结果取决于客户端行为）。
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..compat.openai.request import ChatRequest
from ..provider.base import Event, EventKind

# 流式开关不是输出内容的一部分：同一个 prompt 先非流式后流式，应当命中同一
# 条缓存（反过来也一样），否则客户端换个 SDK 参数就白白再打一次上游。
_STREAM_KEYS = frozenset({"stream", "stream_options"})


def cache_key(request: ChatRequest, api_key_id: str | None) -> str | None:
    """请求 → 缓存键；不可缓存的请求（无 Key）返回 None。

    键 = sha256(api_key_id + 规范化请求体)。规范化只做一件事：按 key 排序的
    JSON 序列化，使 `{"a":1,"b":2}` 与 `{"b":2,"a":1}` 视为同一请求；除此之外
    **一字节都不改写**——temperature / top_p / tools / seed / response_format
    等全部影响输出的字段随原样入键，多一个字段就多一个分组，绝不会把「不同
    请求」误判成同一个。
    """
    if not api_key_id:
        return None
    body = {key: value for key, value in request.raw.items() if key not in _STREAM_KEYS}
    # 模型名可能被 `@渠道` 修饰或别名改写，`request.model` 是归一后的对外名，
    # 与 raw 里的原值可能不同（如 `auto`）——以归一值入键，保证「同一模型」
    # 的判定与路由判定同源。
    body["model"] = request.model
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return f"{api_key_id}:{digest}"


def is_cacheable(events: Iterable[Event]) -> bool:
    """响应是否值得缓存：零工具调用、零流内错误、至少有一个终态事件。

    工具调用请求的应答通常与客户端后续行为耦合（参数里可能带路径/时间戳），
    缓存它会让下一次调用拿到上一次的工具参数；流内错误更不能缓存（那是
    一次失败的上游尝试，不是可复用的答案）。
    """
    saw_terminal = False
    for event in events:
        if event.kind is EventKind.ERROR:
            return False
        if event.kind is EventKind.TOOL_CALLS:
            return False
        if event.kind is EventKind.FINISH:
            saw_terminal = True
    return saw_terminal


@dataclass(slots=True)
class CacheEntry:
    events: list[Event]
    stored_at: float
    # 命中次数（供 /metrics 观测命中热度；不落库）
    hits: int = 0


@dataclass(slots=True)
class ResponseCache:
    """LRU + TTL 的事件序列缓存。

    `enabled` / `ttl_seconds` / `max_entries` 都是零参 callable 时逐次现读
    （热更：管理台改完下一个请求即生效）；标量则固定。关闭时 `get` / `put`
    都退化为空操作，调用方无需判断。
    """

    enabled: Any = False
    ttl_seconds: Any = 3600
    max_entries: Any = 600
    _data: OrderedDict[str, CacheEntry] = field(default_factory=OrderedDict,
                                               init=False, repr=False)
    _lock: Callable[[], Any] = field(default=threading.Lock, init=False, repr=False)
    _hits: int = field(default=0, init=False, repr=False)
    _misses: int = field(default=0, init=False, repr=False)

    # ------------------------------------------------------------------ 参数

    @staticmethod
    def _value(source: Any) -> Any:
        """标量或零参 callable → 当前值（与 config.live 同语义，避免循环导入）。"""
        return source() if callable(source) else source

    def active(self) -> bool:
        return bool(self._value(self.enabled))

    def _ttl(self) -> float:
        try:
            return float(self._value(self.ttl_seconds))
        except (TypeError, ValueError):  # pragma: no cover - 配置层已校验
            return 0.0

    def _capacity(self) -> int:
        try:
            return int(self._value(self.max_entries))
        except (TypeError, ValueError):  # pragma: no cover - 配置层已校验
            return 0

    # ------------------------------------------------------------------ 读写

    def get(self, key: str | None, now: float) -> list[Event] | None:
        """命中返回事件序列副本；未命中/过期/关闭返回 None。"""
        if key is None or not self.active():
            return None
        ttl = self._ttl()
        if ttl <= 0:
            return None
        with self._lock():
            entry = self._data.get(key)
            if entry is None:
                self._misses += 1
                return None
            if now - entry.stored_at >= ttl:
                del self._data[key]
                self._misses += 1
                return None
            # LRU：命中的挪到队尾（淘汰从队首开始）
            self._data.move_to_end(key)
            entry.hits += 1
            self._hits += 1
            return list(entry.events)

    def put(self, key: str | None, events: list[Event], now: float) -> None:
        """写入一条（关闭/容量为 0/不可缓存时不写）。"""
        if key is None or not self.active() or not is_cacheable(events):
            return
        capacity = self._capacity()
        if capacity <= 0 or self._ttl() <= 0:
            return
        with self._lock():
            self._data[key] = CacheEntry(events=list(events), stored_at=now)
            self._data.move_to_end(key)
            while len(self._data) > capacity:
                self._data.popitem(last=False)

    def clear(self) -> None:
        """清空（管理台「清空缓存」/ 测试用）。"""
        with self._lock():
            self._data.clear()

    def stats(self) -> dict[str, int]:
        """进程内命中/未命中/条数（供 /metrics 与诊断）。"""
        with self._lock():
            return {"entries": len(self._data), "hits": self._hits,
                    "misses": self._misses}
