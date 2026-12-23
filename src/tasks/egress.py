"""出口代理不可用的统一判定（任务模块共享）。

`EgressUnavailable` 继承 `httpx.ProxyError`，代理连不上/连超时是
`httpx.ConnectError` / `httpx.ConnectTimeout`，代理拒绝是 407（已在
`_EgressGuardedClient` 转为 `EgressUnavailable`）。这些都不是凭证或上游
的问题：任务不应把它们写进失败账本（`task_failed` 告警）。
`__cause__` 也看一层：provider 包成 `UpstreamTransportError` 时仍要认出来。
"""

from __future__ import annotations

import httpx

_KINDS = (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)


def is_egress_error(error: BaseException) -> bool:
    """出口代理不可用（本地链路问题）的异常 → True。"""
    if isinstance(error, _KINDS):
        return True
    return isinstance(error.__cause__, _KINDS)
