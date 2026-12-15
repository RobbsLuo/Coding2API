"""请求体上限（纯 ASGI 中间件，PROPOSAL §6）。

登录接口 8KB（PBKDF2 是 CPU 密集操作，超大 body 无意义），备份恢复 512MB
（SQLite 快照本来就是几十到几百 MB），其余 16MB（聊天请求可能带图片 base64）。
必须挂在最外层：放在内层时下游会先读完 body，限制就失去意义。
"""

from __future__ import annotations

import json
import zlib

from ..compat.anthropic.response import (
    anthropic_error_payload,
    is_anthropic_messages_path,
)
from ..compat.openai.errors import error_payload

# 请求体上限：登录 8KB（PBKDF2 是 CPU 密集操作，超大 body 无意义）；
# 其余 16MB（聊天请求可能带图片 base64）。
LOGIN_BODY_LIMIT = 8 * 1024
DEFAULT_BODY_LIMIT = 16 * 1024 * 1024
# 备份恢复：与 `admin_backups.MAX_UPLOAD_BYTES` 必须同值。不同值时的表现是
# 「端点声称支持 512MB，中间件在 16MB 就 413」——大库的「恢复备份」功能
# 静默不可用，而错误文案说的是 request body too large，与备份毫无关联。
BACKUP_UPLOAD_LIMIT = 512 * 1024 * 1024

# 按路径给上限：长的先比（登录路径本身很短，顺序无所谓，但显式排序更稳）。
_PATH_LIMITS: tuple[tuple[str, int], ...] = (
    ("/api/auth/login", LOGIN_BODY_LIMIT),
    ("/api/backups/restore", BACKUP_UPLOAD_LIMIT),
)


def _body_limit(path: str) -> int:
    # rstrip 处理尾斜杠：/api/auth/login/ 同样按登录上限（8KB），否则会先被
    # 按 16MB 读完再 307 重定向，绕过登录限流一次
    trimmed = path.rstrip("/")
    for prefix, limit in _PATH_LIMITS:
        if trimmed == prefix:
            return limit
    return DEFAULT_BODY_LIMIT


async def _send_too_large(send, size: int, limit: int, path: str = "") -> None:
    # 回填实测大小与配置上限：只有「too large」时用户无法判断是哪个限制、
    # 差多少——调大请求体或改配置都需要这两个数字。
    message = f"request body {size} bytes exceeds limit {limit} bytes"
    anthropic = is_anthropic_messages_path(path)
    code = "request_too_large" if anthropic else "invalid_request"
    payload = (anthropic_error_payload(message, code, 413) if anthropic
               else error_payload(message, code, 413))
    body = json.dumps(payload)
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body.encode()})


async def _send_unsupported_encoding(send, encoding: str, path: str = "") -> None:
    """不支持的入站 `Content-Encoding`：415 + 说清支持哪些。

    不静默按原文当 JSON 解析——那样客户端拿到的是「invalid JSON」400，
    完全看不出真正原因（压缩层），排障会跑去查请求体拼装。
    """
    message = (f"unsupported Content-Encoding {encoding!r}; "
               "send uncompressed or gzip")
    payload = (anthropic_error_payload(
                   message, "unsupported_content_encoding", 415)
               if is_anthropic_messages_path(path) else
               error_payload(message, "unsupported_content_encoding", 415))
    body = json.dumps(payload)
    await send({"type": "http.response.start", "status": 415,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body.encode()})


# 入站压缩解码：只认 gzip（唯一有真实客户端用的，见模块 docstring）。
# 解压用流式 `zlib.decompressobj` 而不是 `gzip.decompress(全部字节)`：
# 后者要先拼出整个压缩体，等于把「上限」的判断推后到解压之后。
# 单次 `decompress` 的产出上限：超出的部分留在 `unconsumed_tail`，由下一次
# 循环继续处理——这样单块解压不会一次分配出几十 MB（zip bomb 的第一道闸）。
_MAX_INFLATE_CHUNK = 256 * 1024


def _content_encoding(scope: dict) -> str:
    """取入站 `Content-Encoding`（小写、去空白）；多个值时按 RFC 取最后一个。"""
    for name, value in scope.get("headers", ()):
        if name == b"content-encoding":
            text = value.decode("latin-1").strip().lower()
            if not text or text == "identity":
                return ""
            # `gzip, identity` 这类列表按 RFC 7231：编码按顺序应用，解码要倒序
            return text.split(",")[-1].strip()
    return ""


class BodySizeLimitMiddleware:
    """请求体上限（纯 ASGI）：content-length 与实际分块计数双管。

    只看 content-length 头会被 `Transfer-Encoding: chunked` 绕过——
    分块请求根本不带这个头。这里在 receive 层累计字节数，
    超限立即换成 413 响应并截断下游消费。

    **入站 gzip**（`Content-Encoding: gzip`）：不少客户端与反向代理默认压缩
    请求体。此前会原样交给 `json.loads` → 400「invalid JSON」，且上限按
    **压缩后**字节数判定，等于把 16MB 限额放大成「16MB 压缩体 ≈ 数百 MB 明文」。
    这里在 receive 层就地解压，并按**解压后**字节数判上限；解压流式进行
    （边解边判），超限立刻 413，不会先把整个明文拼出来。

    只支持 gzip：`br` / `zstd` 需要额外依赖，且没有已知客户端在用；其余
    编码回 415 并说明支持范围（不静默当明文解析）。
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = _body_limit(path)
        encoding = _content_encoding(scope)
        if encoding and encoding != "gzip":
            await _send_unsupported_encoding(send, encoding, path)
            return
        # content-length 已超限时直接拒，不必读 body。压缩体只能按压缩后大小
        # 粗判（真实明文大小要解压才知道）：压缩体本身超过上限，明文必然更大，
        # 直接拒是安全的（gzip 不会把数据压大很多，但极端情况下可略大）。
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        # 未读 body，回填的是声明的 content-length（与实际一致）
                        await _send_too_large(send, int(value), limit, path)
                        return
                except ValueError:
                    break

        # 两个计数分开：`raw` 是**压缩体**读入量（防无限读），`received` 是
        # **解压后**的明文量（这才是限额的语义）。合并计数会让「压缩体 5MB、
        # 明文 12MB」这类正常请求被误判，也会让报错文案里的数字含义错位。
        raw = 0
        received = 0
        exceeded = False
        replaced = False
        # 解压状态：只在 `Content-Encoding: gzip` 时非 None
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding else None
        pending: list[bytes] = []
        done = False

        def _feed(body: bytes) -> list[bytes]:
            """解压一块（可能产出多段）；`eof` 后剩余的尾巴不再解压。"""
            nonlocal done
            chunks: list[bytes] = []
            data = body
            while data and not done:
                out = inflater.decompress(data, _MAX_INFLATE_CHUNK)
                if out:
                    chunks.append(out)
                data = inflater.unconsumed_tail
                if inflater.eof:
                    done = True
            return chunks

        async def limited_receive():
            nonlocal raw, received, exceeded
            if pending:
                return {"type": "http.request", "body": pending.pop(0),
                        "more_body": bool(pending)}
            message = await receive()
            if message["type"] != "http.request":
                return message
            body = message.get("body", b"")
            raw += len(body)
            if inflater is None:
                received = raw
                if received > limit:
                    exceeded = True
                    # 截断：让下游读到 EOF，避免继续消费攻击流量
                    return {"type": "http.request", "body": b"", "more_body": False}
                return message
            # 压缩体本身也设上限：gzip 最多把数据压小，压缩体超过限额时明文
            # 必然也超（除非内容完全不可压缩，那时明文 ≈ 压缩体），直接拒。
            if raw > limit:
                exceeded = True
                return {"type": "http.request", "body": b"", "more_body": False}
            try:
                chunks = _feed(body)
            except zlib.error:
                # 坏压缩体：当空体交给下游 → JSON 解析失败 → 400 invalid_request
                # （不在这里另造一个 400，避免与既有错误形状漂移）
                return {"type": "http.request", "body": b"", "more_body": False}
            received += sum(len(chunk) for chunk in chunks)
            if received > limit:
                exceeded = True
                return {"type": "http.request", "body": b"", "more_body": False}
            if not chunks:
                # 该块还没解出数据：继续读下一块，保持 more_body 语义
                if message.get("more_body", False) and not done:
                    return {"type": "http.request", "body": b"", "more_body": True}
                return {"type": "http.request", "body": b"", "more_body": False}
            pending.extend(chunks)
            more = message.get("more_body", False) and not done
            first = pending.pop(0)
            return {"type": "http.request", "body": first,
                    "more_body": more or bool(pending)}

        async def guarded_send(message):
            """超限后丢弃下游的全部响应，只发出我们自己的 413。"""
            nonlocal replaced
            if not exceeded:
                await send(message)
                return
            if message["type"] != "http.response.start":
                return                      # 丢弃下游 body
            if not replaced:
                replaced = True
                # 分块请求没有 content-length，回填的是累计读到的实际字节数
                # （gzip 入站时是解压后的明文量，与限额同量纲）
                await _send_too_large(send, received, limit, path)

        await self.app(scope, limited_receive, guarded_send)
