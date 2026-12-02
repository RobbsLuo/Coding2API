"""zen 免费档 Bun 侧车（`bridge/zen/bridge.ts`）存活探测。

**为什么需要**（issue COD-30）：镜像内是「一个容器两个进程」——Bun 侧车与
Python 服务并列启动，侧车被 OOM kill 后没人重启，也没有任何端点看得见：
`/health` 只看进程活着、doctor 只探上游域名、`/metrics` 只报凭证与请求，
于是免费档 zen 静默失效，运维读到的却是「全绿」。

本模块只负责**判定**：GET `{ZEN_BRIDGE_URL}/healthz`（侧车恒回 200 "ok"）。
恢复（看守重启）由镜像 CMD 的循环负责——判定与恢复分离，进程内不必再起
后台线程；1 秒超时 + 5 秒 TTL 缓存，避免每次抓取都真连一次本机端口。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import httpx

#: 探测路径：`bridge.ts` 里的 `/healthz`。
HEALTH_PATH = "/healthz"
#: 探测超时（秒）。侧车在本机回环，1 秒足够；同时不能顶穿容器 healthcheck
#: 的 5 秒超时，否则 `/health` 自己会被判超时。
PROBE_TIMEOUT = 1.0
#: 结果缓存时长（秒）。/health 30s 一次、/metrics 15s 一次，缓存 5 秒既能
#: 在一个探测周期内反映侧车状态，又不会每次抓取都打一次本机连接。
CACHE_TTL = 5.0


@dataclass(frozen=True)
class BridgeState:
    """侧车存活快照。`status` 三态：`ok` / `down` / `disabled`（未配置桥）。"""

    status: str
    detail: str = ""

    @property
    def up(self) -> bool:
        """侧车是否健康（`disabled` 也算不健康：免费档根本用不了）。"""
        return self.status == "ok"


class _Response(Protocol):
    """只用到 `status_code`；测试替身不必实现 httpx.Response 全套。"""

    status_code: int


class _Client(Protocol):
    """探测用的可注入客户端（httpx.AsyncClient 或测试替身）。"""

    async def get(self, url: str) -> _Response: ...


class ZenBridgeMonitor:
    """侧车存活探测 + TTL 缓存。一个 app 实例一个，挂在 `app.state` 上。"""

    def __init__(self, bridge_url: str, *, timeout: float = PROBE_TIMEOUT,
                 ttl: float = CACHE_TTL, client: _Client | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        # 统一成无尾斜杠，与 ZenClient 的 `_chat_url()` 同一个拼接口径
        self._url = (bridge_url or "").strip().rstrip("/")
        self._timeout = timeout
        self._ttl = ttl
        self._client = client
        self._clock = clock
        self._cached: BridgeState | None = None
        self._checked_at = 0.0

    @property
    def url(self) -> str:
        """配置的侧车基址（未配置时为空串）。"""
        return self._url

    async def state(self) -> BridgeState:
        """当前存活状态；未配置桥时恒 `disabled`（免费档本就关着，不算故障）。"""
        if not self._url:
            return BridgeState("disabled", "ZEN_BRIDGE_URL 未配置，免费档关闭")
        now = self._clock()
        if self._cached is not None and now - self._checked_at < self._ttl:
            return self._cached
        target = f"{self._url}{HEALTH_PATH}"
        try:
            if self._client is None:
                async with httpx.AsyncClient(timeout=self._timeout) as owned:
                    response = await owned.get(target)
            else:
                response = await self._client.get(target)
        except Exception as error:  # noqa: BLE001 - 探活失败只影响这一条结论
            result = BridgeState("down",
                                 f"{target} 不可达（{type(error).__name__}）")
        else:
            result = (BridgeState("ok", f"{target} HTTP {response.status_code}")
                      if response.status_code == 200 else
                      BridgeState("down", f"{target} HTTP {response.status_code}"))
        self._cached, self._checked_at = result, now
        return result
