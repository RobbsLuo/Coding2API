"""入站请求体上限 + `Content-Encoding: gzip` 解压（`webapp/limits.py`）。

覆盖重点：
- 不压缩时行为逐字节不变（原上限语义）；
- gzip 入站按**解压后**明文量判上限（压缩体小、明文超限也要 413）；
- 分块 gzip（压缩体被切成多段）能完整拼回明文；
- 不支持的编码回 415 并说明支持范围；坏 gzip 交给下游按 400 处理。
"""

from __future__ import annotations

import asyncio
import gzip
import json

import pytest

from src.webapp.limits import (
    LOGIN_BODY_LIMIT,
    BodySizeLimitMiddleware,
    _content_encoding,
)

_CHAT = "/v1/chat/completions"


def _scope(headers=(), path=_CHAT):
    return {"type": "http", "path": path,
            "headers": [(k.encode(), v.encode()) for k, v in headers]}


async def _drive(headers=(), chunks=(), path=_CHAT, *, collect=True):
    """跑一遍中间件：下游读完整请求体 → 回 200；返回 (sent, received_bytes)。"""
    sent: list[dict] = []
    queue = list(chunks)
    received = bytearray()

    async def receive():
        if queue:
            return {"type": "http.request", "body": queue.pop(0), "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        if collect:
            while True:
                message = await receive_()
                if message["type"] != "http.request":
                    break
                received.extend(message.get("body", b""))
                if not message.get("more_body"):
                    break
        await send_({"type": "http.response.start", "status": 200, "headers": []})
        await send_({"type": "http.response.body", "body": b"ok"})

    await BodySizeLimitMiddleware(app)(_scope(headers, path), receive, send)
    return sent, bytes(received)


def _status(sent):
    return sent[0]["status"]


def _body(sent):
    return json.loads(sent[1]["body"])


def test_non_http_scope_passes_through():
    """lifespan / websocket 不在本中间件职责内，原样放行。"""
    seen: list[dict] = []

    async def app(scope, receive, send):
        seen.append(scope)

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(_message):
        return None

    asyncio.run(BodySizeLimitMiddleware(app)(
        {"type": "lifespan"}, receive, send))
    assert seen == [{"type": "lifespan"}]


def test_plain_body_unchanged():
    payload = json.dumps({"x": "y"}).encode()
    sent, received = asyncio.run(_drive(chunks=[payload]))
    assert _status(sent) == 200
    assert received == payload


def test_identity_encoding_treated_as_plain():
    payload = b'{"x":"y"}'
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "identity")], chunks=[payload]))
    assert _status(sent) == 200
    assert received == payload


def test_content_encoding_parsing():
    """空 / identity / 列表取最后一个（RFC 7231：编码按顺序应用，解码倒序）。"""
    assert _content_encoding({"headers": []}) == ""
    assert _content_encoding({"headers": [(b"content-encoding", b"  ")]}) == ""
    assert _content_encoding({"headers": [(b"content-encoding", b"identity")]}) == ""
    assert _content_encoding({"headers": [(b"content-encoding", b"GZip")]}) == "gzip"
    assert _content_encoding(
        {"headers": [(b"content-encoding", b"gzip, identity")]}) == "identity"


def test_gzip_body_is_inflated():
    payload = json.dumps({"x": "y"}).encode()
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")], chunks=[gzip.compress(payload)]))
    assert _status(sent) == 200
    assert received == payload


def test_gzip_chunked_across_many_pieces():
    """压缩体被切成 10 字节一段（真实网络分块）：明文必须完整拼回。"""
    payload = json.dumps({"x": "y", "pad": "b" * 3000}).encode()
    compressed = gzip.compress(payload)
    pieces = [compressed[i:i + 10] for i in range(0, len(compressed), 10)]
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")], chunks=pieces))
    assert _status(sent) == 200
    assert received == payload


def test_gzip_inflated_size_is_what_is_limited():
    """压缩体很小、明文超限：必须 413，且文案里报的是**明文**大小。

    这是修复前最危险的形态——按压缩后字节计数时，16MB 限额实际放行
    数百 MB 明文（zip bomb 的第一道口子）。
    """
    payload = json.dumps({"x": "y", "pad": "a" * 20000}).encode()
    compressed = gzip.compress(payload)
    assert len(compressed) < LOGIN_BODY_LIMIT        # 压缩体没超
    assert len(payload) > LOGIN_BODY_LIMIT           # 明文超了
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")], chunks=[compressed],
               path="/api/auth/login"))
    assert _status(sent) == 413
    body = _body(sent)
    assert str(len(payload)) in body["error"]["message"]
    assert str(LOGIN_BODY_LIMIT) in body["error"]["message"]
    assert received == b""                            # 下游读到的是空体


def test_compressed_stream_itself_bounded():
    """压缩体本身也设上限：不压缩的畸形流不能无限读（无 content-length 时）。"""
    sent, _ = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")],
               chunks=[b"\x1f\x8b" + b"\x00" * (LOGIN_BODY_LIMIT + 10)],
               path="/api/auth/login"))
    assert _status(sent) == 413


def test_bad_gzip_yields_empty_body_for_downstream_400():
    """坏压缩体不另造状态码：交给下游 JSON 解析失败 → 既有 400 invalid_request。"""
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")], chunks=[b"not-gzip"]))
    assert _status(sent) == 200
    assert received == b""


def test_unsupported_encoding_returns_415():
    sent, _ = asyncio.run(
        _drive(headers=[("content-encoding", "br")], chunks=[b"x"]))
    assert _status(sent) == 415
    body = _body(sent)
    assert body["error"]["code"] == "unsupported_content_encoding"
    assert "gzip" in body["error"]["message"]


def test_anthropic_messages_body_limit_returns_anthropic_envelope():
    """Anthropic Messages 路径的 413 用 Anthropic 信封（type=request_too_large）。"""
    oversized = b"{" + b"x" * (16 * 1024 * 1024 + 1) + b"}"
    sent, _ = asyncio.run(
        _drive(headers=[("content-length", str(len(oversized)))],
               chunks=[oversized], path="/anthropic/v1/messages"))
    assert _status(sent) == 413
    body = _body(sent)
    assert body["type"] == "error"
    assert body["error"]["type"] == "request_too_large"
    assert "exceeds limit" in body["error"]["message"]


def test_anthropic_messages_unsupported_encoding_returns_anthropic_envelope():
    sent, _ = asyncio.run(
        _drive(headers=[("content-encoding", "br")], chunks=[b"x"],
               path="/v1/messages/count_tokens"))
    assert _status(sent) == 415
    body = _body(sent)
    assert body["type"] == "error"
    assert body["error"]["type"] == "invalid_request_error"
    assert "unsupported Content-Encoding" in body["error"]["message"]


@pytest.mark.parametrize("declared", [LOGIN_BODY_LIMIT + 1])
def test_declared_content_length_over_limit_rejected_without_reading(declared):
    """content-length 已超限：直接 413，不读 body（省带宽）。"""
    read: list[int] = []

    async def receive():
        read.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        await send_({"type": "http.response.start", "status": 200, "headers": []})

    asyncio.run(BodySizeLimitMiddleware(app)(
        _scope([("content-length", str(declared))], "/api/auth/login"),
        receive, send))
    assert _status(sent) == 413
    assert read == []


def test_invalid_content_length_falls_back_to_streaming_count():
    """非数字 content-length 不能崩：回落到分块计数路径。"""
    payload = b'{"x":"y"}'
    sent, received = asyncio.run(
        _drive(headers=[("content-length", "abc")], chunks=[payload]))
    assert _status(sent) == 200
    assert received == payload


def test_chunked_body_over_limit_reports_actual_bytes():
    """分块请求无 content-length：413 文案报的是累计读到的实际字节数。"""
    chunks = [b"a" * 5000, b"b" * 5000]
    sent, _ = asyncio.run(_drive(chunks=chunks, path="/api/auth/login"))
    assert _status(sent) == 413
    assert "10000" in _body(sent)["error"]["message"]


def test_gzip_partial_frame_with_more_body_keeps_reading():
    """一段压缩体还没解出数据（只到 gzip 头）时，不能提前宣布 EOF。"""
    payload = json.dumps({"x": "y" * 100}).encode()
    compressed = gzip.compress(payload)
    # 前 2 字节只是 magic，decompress 不出内容 → 必须继续读下一块
    sent, received = asyncio.run(
        _drive(headers=[("content-encoding", "gzip")],
               chunks=[compressed[:2], compressed[2:]]))
    assert _status(sent) == 200
    assert received == payload

async def _drain_until_eof(headers, chunks, path=_CHAT):
    """按中间件给出的 more_body 语义读到底（含 pending 多段输出）。"""
    queue = list(chunks)
    received = bytearray()
    sent: list[dict] = []

    async def receive():
        if queue:
            return {"type": "http.request", "body": queue.pop(0), "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        while True:
            message = await receive_()
            if message["type"] != "http.request":
                break
            received.extend(message.get("body", b""))
            if not message.get("more_body"):
                break
        await send_({"type": "http.response.start", "status": 200, "headers": []})
        await send_({"type": "http.response.body", "body": b"ok"})

    await BodySizeLimitMiddleware(app)(_scope(headers, path), receive, send)
    return sent, bytes(received)


async def test_gzip_large_block_yields_multiple_pending_chunks():
    """单块解压出超过 256KB 明文：多段用 pending 队列依次交出，不得丢数据。

    这条路径只在单块压缩体解出的明文超过 `_MAX_INFLATE_CHUNK` 时走到
    （真实场景：客户端一次写大 body）。
    """
    payload = json.dumps({"pad": "z" * (600 * 1024)}).encode()
    compressed = gzip.compress(payload)
    sent, received = await _drain_until_eof(
        [("content-encoding", "gzip")], [compressed])
    assert _status(sent) == 200
    assert received == payload


async def test_gzip_trailer_block_after_eof_is_empty():
    """gzip 流已 eof 后仍收到空块：解不出新数据，必须按 EOF 收尾（不死循环）。"""
    payload = b'{"x":"y"}'
    compressed = gzip.compress(payload)

    async def receive():
        # 先给完整压缩体，再给一个空块（more_body 仍为真）
        return {"type": "http.request", "body": compressed, "more_body": True}

    states = {"first": True}

    async def receive_sequence():
        if states["first"]:
            states["first"] = False
            return await receive()
        return {"type": "http.request", "body": b"", "more_body": True}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        bodies = []
        while True:
            message = await receive_()
            if message["type"] != "http.request":
                break
            bodies.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        assert b"".join(bodies) == payload
        await send_({"type": "http.response.start", "status": 200, "headers": []})

    await BodySizeLimitMiddleware(app)(
        _scope([("content-encoding", "gzip")]), receive_sequence, send)
    assert _status(sent) == 200

async def test_non_request_message_passthrough():
    """`http.disconnect` 这类非 request 消息必须原样交给下游（例如断开检测）。"""
    seen: list[dict] = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        return None

    async def app(scope, receive_, send_):
        seen.append(await receive_())

    await BodySizeLimitMiddleware(app)(
        _scope([("content-encoding", "gzip")]), receive, send)
    assert seen == [{"type": "http.disconnect"}]


async def test_gzip_eof_mid_stream_terminates_with_empty_body():
    """压缩体解到 eof 后再读：不再产出新数据，按 EOF 收尾（不无限 more_body）。"""
    payload = b'{"x":"y"}'
    compressed = gzip.compress(payload)
    calls = {"n": 0}

    async def receive():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"type": "http.request", "body": compressed, "more_body": True}
        # eof 之后的空块（某些客户端会多发一个空 tail）
        return {"type": "http.request", "body": b"", "more_body": True}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        bodies = []
        while True:
            message = await receive_()
            if message["type"] != "http.request":
                break
            bodies.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        assert b"".join(bodies) == payload

    await BodySizeLimitMiddleware(app)(
        _scope([("content-encoding", "gzip")], "/api/auth/login"), receive, send)
    # 一次读就拿到完整明文（eof 已置位 → more_body=False），下游不会再读空 tail
    assert calls["n"] == 1


async def test_over_limit_drops_downstream_body_and_emits_single_413():
    """超限后下游写的 body 全部丢弃，只发一次 413（不重复写）。"""
    written: list[dict] = []

    oversized = b"a" * (LOGIN_BODY_LIMIT + 1)

    async def receive():
        return {"type": "http.request", "body": oversized, "more_body": True}

    async def send(message):
        written.append(message)

    async def app(scope, receive_, send_):
        # 下游先读一个超限块，然后照常写响应（两个 start、两个 body）
        await receive_()
        await send_({"type": "http.response.start", "status": 200, "headers": []})
        await send_({"type": "http.response.body", "body": b"first"})
        await send_({"type": "http.response.start", "status": 200, "headers": []})
        await send_({"type": "http.response.body", "body": b"second"})

    await BodySizeLimitMiddleware(app)(
        _scope([], "/api/auth/login"), receive, send)
    starts = [m for m in written if m["type"] == "http.response.start"]
    bodies = [m for m in written if m["type"] == "http.response.body"]
    assert len(starts) == 1 and starts[0]["status"] == 413
    assert len(bodies) == 1 and b"exceeds limit" in bodies[0]["body"]

async def test_gzip_unfinished_frame_without_more_body_ends_stream():
    """压缩体只发了半截且客户端声明结束：解不出内容时按 EOF 收尾（不挂住）。"""
    payload = b'{"x":"y"}'
    compressed = gzip.compress(payload)
    calls = {"n": 0}

    async def receive():
        calls["n"] += 1
        if calls["n"] == 1:
            # 只给 gzip 头两字节：decompress 解不出任何明文
            return {"type": "http.request", "body": compressed[:2],
                    "more_body": True}
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        bodies = []
        while True:
            message = await receive_()
            if message["type"] != "http.request":
                break
            bodies.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        assert b"".join(bodies) == b""
        await send_({"type": "http.response.start", "status": 400, "headers": []})

    await BodySizeLimitMiddleware(app)(
        _scope([("content-encoding", "gzip")]), receive, send)
    # 无明文可给、客户端又声明结束 → 必须收尾
    assert calls["n"] == 2
    assert _status(sent) == 400

async def test_content_length_exactly_at_limit_is_allowed():
    """content-length 恰好等于上限不拒（判据是严格大于）。"""
    payload = b"a" * LOGIN_BODY_LIMIT

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def app(scope, receive_, send_):
        await receive_()
        await send_({"type": "http.response.start", "status": 200, "headers": []})

    await BodySizeLimitMiddleware(app)(
        _scope([("content-length", str(LOGIN_BODY_LIMIT))], "/api/auth/login"),
        receive, send)
    assert _status(sent) == 200