"""Kiro 测试共享装配助手。"""

from __future__ import annotations

import httpx

from src.provider.kiro.client import KiroClient
from src.provider.kiro.oauth import KiroOAuth

__all__ = ["client", "oauth", "device_code_response"]


def client(handler, **kw) -> KiroClient:
    kw.setdefault("host", "https://kiro.test")
    kw.setdefault("oidc", "https://oidc.test")
    transport = httpx.MockTransport(handler)
    return KiroClient(
        stream_client=httpx.AsyncClient(transport=transport, timeout=None),
        short_client=httpx.AsyncClient(transport=transport, timeout=None),
        **kw,
    )


def oauth(handler, **kw) -> KiroOAuth:
    kw.setdefault("host", "https://oidc.test")
    return KiroOAuth(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        **kw)


def device_code_response(**over) -> httpx.Response:
    body = {"device_code": "dc-1", "user_code": "uc-1",
            "verification_uri": "https://oidc.test/device", "interval": 5,
            "expires_in": 600}
    body.update(over)
    return httpx.Response(200, json=body)
