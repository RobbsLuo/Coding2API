"""MiniMax Code 上游事件：Anthropic SSE 解析 + 状态码分类。

渠道协议是**标准 Anthropic Messages**（`POST {mavis}/mavis/api/v1/llm/v1/messages`，
`event:` + `data:` 分帧），所以帧解析直接复用 `provider/generic/protocol.py`
的 `AnthropicStreamParser`——那里是仓内唯一一份经过测试的 Anthropic SSE
状态机，再写一份必然与它漂移（本仓已有「同名私有实现遮蔽共享实现」的
事故记录）。

**只复用协议翻译，不复用端点/鉴权**：`generic` 的 client 管的是「部署者自配
的标准端点」，本渠道的端点、头族、OAuth 都是私有的，故本包自带 client。

分类口径（按官方桌面端源码 `packages/local-runtime` 的错误处理 + 常规语义）：

| 现象 | 分类 | 理由 |
|---|---|---|
| 401 / 403 | `DEAD` | access token 失效或账号被收回；预刷新未命中时只能重登 |
| 402 | `CREDIT` | 额度/积分耗尽；账号仍有积分时由调度器降级为模型级 `BLOCKED` |
| 429 | `SOFT` | 速率限制（文档：约 1 分钟恢复，高峰动态收紧） |
| 400 / 404 / 422 | `INVALID` | 请求体坏 / 模型名不在档位内，换号无用 |
| 其余（5xx 等） | `OTHER` | 上游故障，累计 3 次冷却 |

业务码 `1000048`（`NEED_LOGIN_ERROR_CODE`）出现在 200 帧里时同样判 `DEAD`：
官方客户端据此要求重新登录，不是瞬时失败。
"""

from __future__ import annotations

from typing import Any

from ...provider.base import ErrKind, Event, EventKind
from ..generic.protocol import AnthropicStreamParser

LABEL = "MiniMax Code"

#: 官方桌面端的「需要重新登录」业务码（`matrix-account-client.ts`）。
NEED_LOGIN_ERROR_CODE = 1_000_048


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码分类（见模块 docstring 的表）。"""
    if status in (401, 403):
        return ErrKind.DEAD
    if status == 402:
        return ErrKind.CREDIT
    if status in (400, 404, 422):
        return ErrKind.INVALID
    if status == 429:
        return ErrKind.SOFT
    return ErrKind.OTHER


def error_event(error: dict[str, Any]) -> Event:
    """流内 `{"type":"error","error":{...}}` 信封 → 中立 ERROR 事件。

    Anthropic 形状的错误体是 `{"type":"error","error":{"type":…,"message":…}}`；
    `AnthropicStreamParser` 已经把 message 取出来了，这里只负责把业务码
    `1000048` 映射成「需要重新登录」的可读文案。
    """
    code = error.get("code")
    code = code if isinstance(code, int) and not isinstance(code, bool) else None
    message = error.get("message")
    text = str(message) if message is not None else ""
    if code == NEED_LOGIN_ERROR_CODE:
        text = text or "登录态已失效，请重新登录"
    return Event(kind=EventKind.ERROR, error_code=code, error_message=text)


def new_parser() -> Any:
    """一次请求一个解析器实例（持有流内状态）。"""
    return AnthropicStreamParser()


__all__ = [
    "LABEL",
    "NEED_LOGIN_ERROR_CODE",
    "classify_status",
    "error_event",
    "new_parser",
]
