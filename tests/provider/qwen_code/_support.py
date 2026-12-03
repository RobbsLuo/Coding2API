"""Qwen Code 测试共享装配助手。"""

from __future__ import annotations

import httpx

from src.provider.qwen_code.client import QwenClient

__all__ = ["client"]


def client(handler, **kw) -> QwenClient:
    """用 `handler` 造 QwenClient（默认测试主机，便于按端点常量断言）。"""
    kw.setdefault("host", "https://qwen.test")
    transport = httpx.MockTransport(handler)
    return QwenClient(
        stream_client=httpx.AsyncClient(transport=transport, timeout=None),
        short_client=httpx.AsyncClient(transport=transport, timeout=None),
        **kw,
    )
