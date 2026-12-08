"""MiniMax Code 测试共享装配助手。"""

from __future__ import annotations

import httpx

from src.provider.minimax_code.client import MiniMaxCodeClient

__all__ = ["client"]


def client(handler, **kw) -> MiniMaxCodeClient:
    """用 `handler` 造 MiniMaxCodeClient（默认测试主机，便于按端点常量断言）。"""
    kw.setdefault("region", "cn")
    kw.setdefault("mavis", "https://mavis.test")
    kw.setdefault("oauth", "https://oauth.test")
    kw.setdefault("matrix", "https://matrix.test")
    kw.setdefault("open_platform", "https://open.test")
    kw.setdefault("gateway", "https://gateway.test")
    short = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None)
    return MiniMaxCodeClient(stream_client=short, short_client=short, **kw)
