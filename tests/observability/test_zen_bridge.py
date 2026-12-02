"""zen 免费档 Bun 侧车存活探测（COD-30）。"""

from __future__ import annotations

import asyncio

from src.observability import zen_bridge
from src.observability.zen_bridge import BridgeState, ZenBridgeMonitor


class _Response:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _StubClient:
    """最小的 httpx.AsyncClient 替身：只实现本模块调用到的 `get`。"""

    def __init__(self, response: _Response | None = None,
                 error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls: list[str] = []

    async def get(self, url: str) -> _Response:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        assert self.response is not None
        return self.response


def _state(monitor: ZenBridgeMonitor) -> BridgeState:
    return asyncio.run(monitor.state())


def test_disabled_when_bridge_url_missing():
    """未配置桥 = 免费档本就关着，不算故障，也不该真连端口。"""
    client = _StubClient(_Response(200))
    monitor = ZenBridgeMonitor("   ", client=client)
    state = _state(monitor)
    assert (state.status, state.up) == ("disabled", False)
    assert monitor.url == ""
    assert client.calls == []


def test_ok_when_sidecar_answers_healthz():
    client = _StubClient(_Response(200))
    monitor = ZenBridgeMonitor("http://127.0.0.1:18799/", client=client)
    state = _state(monitor)
    assert (state.status, state.up) == ("ok", True)
    assert state.detail == "http://127.0.0.1:18799/healthz HTTP 200"
    assert monitor.url == "http://127.0.0.1:18799"


def test_down_when_sidecar_returns_non_200():
    monitor = ZenBridgeMonitor("http://127.0.0.1:18799", client=_StubClient(_Response(503)))
    state = _state(monitor)
    assert (state.status, state.up) == ("down", False)
    assert "HTTP 503" in state.detail


def test_down_when_connection_fails():
    """侧车被 OOM kill 后最典型的表现：连接被拒（ConnectError）。"""
    monitor = ZenBridgeMonitor("http://127.0.0.1:18799",
                               client=_StubClient(error=ConnectionRefusedError()))
    state = _state(monitor)
    assert state.status == "down"
    assert "ConnectionRefusedError" in state.detail


def test_result_is_cached_within_ttl_then_probed_again():
    """探测周期内复用结果（/health 30s、/metrics 15s 各来一次，不重复连本机）。"""
    now = [100.0]
    client = _StubClient(_Response(200))
    monitor = ZenBridgeMonitor("http://127.0.0.1:18799", ttl=5.0,
                               client=client, clock=lambda: now[0])
    _state(monitor)
    now[0] = 104.0
    _state(monitor)
    assert len(client.calls) == 1
    now[0] = 106.0
    _state(monitor)
    assert len(client.calls) == 2


def test_owned_client_is_used_when_none_injected(monkeypatch):
    """生产路径没有注入 client：自己建 AsyncClient（带 1s 超时）。"""
    seen: dict[str, object] = {}

    class _Owned:
        def __init__(self, timeout: float) -> None:
            seen["timeout"] = timeout

        async def __aenter__(self) -> _Owned:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def get(self, url: str) -> _Response:
            seen["url"] = url
            return _Response(200)

    monkeypatch.setattr(zen_bridge.httpx, "AsyncClient", _Owned)
    state = _state(ZenBridgeMonitor("http://127.0.0.1:18799"))
    assert state.status == "ok"
    assert seen == {"timeout": zen_bridge.PROBE_TIMEOUT,
                    "url": "http://127.0.0.1:18799/healthz"}
