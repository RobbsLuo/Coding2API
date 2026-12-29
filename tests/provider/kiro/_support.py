"""Kiro 测试共享装配助手。"""

from __future__ import annotations

import json
import struct
import zlib

import httpx

from src.provider.kiro.client import KiroClient
from src.provider.kiro.oauth import KiroOAuth

__all__ = ["client", "oauth", "device_code_response", "register_response",
           "event_frame", "event_stream"]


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


def register_response(**over) -> httpx.Response:
    body = {"clientId": "cid-1", "clientSecret": "csec-1"}
    body.update(over)
    return httpx.Response(200, json=body)


def device_code_response(**over) -> httpx.Response:
    body = {"deviceCode": "dc-1", "userCode": "uc-1",
            "verificationUri": "https://oidc.test/device",
            "verificationUriComplete": "https://oidc.test/device?user_code=uc-1",
            "interval": 5, "expiresIn": 600}
    body.update(over)
    return httpx.Response(200, json=body)


def event_frame(event_type: str, payload: dict) -> bytes:
    def header(name: str, value: str) -> bytes:
        n, v = name.encode(), value.encode()
        return bytes([len(n)]) + n + bytes([7]) + struct.pack(">H", len(v)) + v

    headers = header(":message-type", "event") + header(":event-type", event_type)
    body = json.dumps(payload, separators=(",", ":")).encode()
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude_crc = struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + prelude_crc + headers + body
    return message + struct.pack(">I", zlib.crc32(message) & 0xFFFFFFFF)


def event_stream(*frames: bytes) -> bytes:
    return b"".join(frames)
