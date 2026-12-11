"""Key 配额余量响应头中间件：成功才发、无快照不发、同名头剥离。"""

from __future__ import annotations

import pytest

from src.key_quota import RateLimitWindow
from src.request_context import RATE_LIMIT_SCOPE_KEY
from src.webapp.rate_limit_headers import (
    LIMIT_HEADER,
    REMAINING_HEADER,
    RESET_HEADER,
    RateLimitHeadersMiddleware,
)


def _headers(message) -> dict[bytes, bytes]:
    return {key.lower(): value for key, value in message.get("headers", [])}


async def _run(app, scope=None):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    middleware = RateLimitHeadersMiddleware(app)
    await middleware(scope or {"type": "http", "path": "/v1/chat/completions"},
                     receive, send)
    return sent


def _writer(status: int, *, window=None, spoof: bool = False, chunks: int = 1):
    async def app(scope, _receive, send):
        if window is not None:
            scope[RATE_LIMIT_SCOPE_KEY] = window
        headers = ([(b"X-Ratelimit-Remaining-Requests", b"999")]
                   if spoof else [])
        await send({"type": "http.response.start", "status": status,
                    "headers": headers})
        for _ in range(chunks):
            await send({"type": "http.response.body", "body": b"{}",
                        "more_body": chunks > 1})
    return app


@pytest.mark.parametrize(("status", "chunks"), [(200, 1), (200, 3), (201, 1)])
async def test_success_writes_three_headers(status, chunks):
    """非流式 / 流式 / 其他 2xx：三个头都写，值来自本次快照。"""
    sent = await _run(_writer(status, window=RateLimitWindow(5, 4, 90),
                             chunks=chunks))
    headers = _headers(sent[0])
    assert headers[LIMIT_HEADER] == b"5"
    assert headers[REMAINING_HEADER] == b"4"
    assert headers[RESET_HEADER] == b"1m30s"


async def test_failure_gets_no_headers_and_spoof_is_stripped():
    """失败响应维持 Retry-After 语义：不发这三个头，上游同名头也剥掉。"""
    sent = await _run(_writer(429, window=RateLimitWindow(5, 0, 5), spoof=True))
    headers = _headers(sent[0])
    assert LIMIT_HEADER not in headers
    assert REMAINING_HEADER not in headers
    assert RESET_HEADER not in headers


async def _no_window(status=200):
    return await _run(_writer(status, window=None, spoof=True))


@pytest.mark.parametrize("status", [200, 429])
async def test_no_snapshot_means_no_headers(status):
    """无快照（Playground / 配额全关）：成功与失败都不发，且剥离同名头。"""
    headers = _headers((await _no_window(status))[0])
    assert REMAINING_HEADER not in headers
    assert LIMIT_HEADER not in headers


async def test_non_http_scope_passes_through():
    """lifespan / websocket 不处理，原样交给内层 app。"""
    calls = []

    async def app(scope, _receive, _send):
        calls.append(scope["type"])

    await _run(app, scope={"type": "lifespan"})
    assert calls == ["lifespan"]
