"""Copilot 测试共享装配助手。"""

from __future__ import annotations

import httpx

from src.provider.copilot.client import CopilotClient

__all__ = ["client"]


def client(handler, **kw) -> CopilotClient:
    """用 `handler` 造 CopilotClient（默认测试主机，便于按端点常量断言）。"""
    kw.setdefault("host", "https://copilot.test")
    kw.setdefault("github_host", "https://github.test")
    transport = httpx.MockTransport(handler)
    return CopilotClient(
        stream_client=httpx.AsyncClient(transport=transport, timeout=None),
        short_client=httpx.AsyncClient(transport=transport, timeout=None),
        **kw,
    )
