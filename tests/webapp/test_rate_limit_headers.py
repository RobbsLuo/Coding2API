"""Key 配额余量响应头中间件：成功才发、无快照不发、同名头剥离。"""

from __future__ import annotations

import logging

import pytest

from src.key_quota import RateLimitWindow
from src.request_context import RATE_LIMIT_SCOPE_KEY
from src.webapp.rate_limit_headers import (
    LIMIT_HEADER,
    REMAINING_HEADER,
    RESET_HEADER,
    TOKEN_LIMIT_HEADER,
    TOKEN_REMAINING_HEADER,
    TOKEN_RESET_HEADER,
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
        headers = ([(b"X-Ratelimit-Remaining-Requests", b"999"),
                    (b"X-Ratelimit-Remaining-Tokens", b"999")]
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
    sent = await _run(_writer(status, window=(RateLimitWindow(5, 4, 90),),
                             chunks=chunks))
    headers = _headers(sent[0])
    assert headers[LIMIT_HEADER] == b"5"
    assert headers[REMAINING_HEADER] == b"4"
    assert headers[RESET_HEADER] == b"1m30s"


async def test_failure_gets_no_headers_and_spoof_is_stripped():
    """失败响应维持 Retry-After 语义：不发这三个头，上游同名头也剥掉。"""
    sent = await _run(_writer(429, window=(RateLimitWindow(5, 0, 5),
                                           RateLimitWindow(50, 0, 5, "tokens")),
                             spoof=True))
    headers = _headers(sent[0])
    for name in (LIMIT_HEADER, REMAINING_HEADER, RESET_HEADER,
                 TOKEN_LIMIT_HEADER, TOKEN_REMAINING_HEADER, TOKEN_RESET_HEADER):
        assert name not in headers


async def _no_window(status=200):
    return await _run(_writer(status, window=None, spoof=True))


@pytest.mark.parametrize("status", [200, 429])
async def test_no_snapshot_means_no_headers(status):
    """无快照（Playground / 配额全关）：成功与失败都不发，且剥离同名头。"""
    headers = _headers((await _no_window(status))[0])
    assert REMAINING_HEADER not in headers
    assert LIMIT_HEADER not in headers
    assert TOKEN_REMAINING_HEADER not in headers   # 上游同名 tokens 头同样剥离


async def test_non_http_scope_passes_through():
    """lifespan / websocket 不处理，原样交给内层 app。"""
    calls = []

    async def app(scope, _receive, _send):
        calls.append(scope["type"])

    await _run(app, scope={"type": "lifespan"})
    assert calls == ["lifespan"]


async def test_success_writes_requests_and_tokens_headers():
    """rpm + tpm 同配：requests 与 tokens 两组三件套一起发，reset 同一写法。"""
    sent = await _run(_writer(200, window=(RateLimitWindow(5, 4, 90),
                                          RateLimitWindow(1000, 700, 45, "tokens"))))
    headers = _headers(sent[0])
    assert (headers[LIMIT_HEADER], headers[REMAINING_HEADER],
            headers[RESET_HEADER]) == (b"5", b"4", b"1m30s")
    assert (headers[TOKEN_LIMIT_HEADER], headers[TOKEN_REMAINING_HEADER],
            headers[TOKEN_RESET_HEADER]) == (b"1000", b"700", b"45s")


async def test_only_tokens_snapshot_writes_tokens_headers_only():
    """只配 daily_tokens：只发 tokens 三件套，requests 组缺席（不发假数字）。"""
    sent = await _run(_writer(200, window=(RateLimitWindow(1000, 200, 43_200,
                                                          "tokens"),)))
    headers = _headers(sent[0])
    assert LIMIT_HEADER not in headers
    assert TOKEN_LIMIT_HEADER in headers


async def test_unknown_unit_drops_only_that_group(caplog):
    """未登记的 unit 只丢该组头：状态码与 body 照常，其余头与 warning 都在。

    该代码在 `http.response.start` 阶段执行，此前直接索引 `_HEADER_SETS`
    抛 KeyError 会把已就绪的响应变成断连/500。
    """
    caplog.set_level(logging.WARNING, logger="src.webapp.rate_limit_headers")
    sent = await _run(_writer(200, window=(RateLimitWindow(5, 4, 90),
                                          RateLimitWindow(50, 7, 30, "Tokens"))))
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"{}"
    headers = _headers(sent[0])
    assert (headers[LIMIT_HEADER], headers[REMAINING_HEADER],
            headers[RESET_HEADER]) == (b"5", b"4", b"1m30s")
    for name in (TOKEN_LIMIT_HEADER, TOKEN_REMAINING_HEADER, TOKEN_RESET_HEADER):
        assert name not in headers
    messages = [record.getMessage() for record in caplog.records]
    assert any("'Tokens'" in message for message in messages)


async def test_only_unknown_unit_writes_no_headers(caplog):
    """快照里全是未知 unit：一个 x-ratelimit 头都不发，响应仍然发出。"""
    caplog.set_level(logging.WARNING, logger="src.webapp.rate_limit_headers")
    sent = await _run(_writer(200, window=(RateLimitWindow(50, 7, 30, "token"),)))
    headers = _headers(sent[0])
    assert headers == {}
    assert len(caplog.records) == 1
    assert "'token'" in caplog.records[0].getMessage()
