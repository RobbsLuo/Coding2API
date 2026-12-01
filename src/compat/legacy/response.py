"""Legacy 文本补全出站：chat completion / 中立 Event → `text_completion`。

只翻译形状，调度与统计完全复用 chat 管线：

- 非流式：`completion_to_text_completion` 把聚合好的 `chat.completion` 转成
  `object=text_completion`，正文搬到 `choices[].text`，`finish_reason` 透传，
  `usage` 原样带回（同一份 token 口径，不重复计数）。
- 流式：`LegacyStreamTranslator` 把中立 Event 逐帧翻成 legacy 分片
  （`choices[].text` 增量），收尾帧给 `finish_reason`，随 `[DONE]` 之前补一帧
  `choices: []` + `usage`（与 OpenAI legacy 形态一致）。

legacy 协议没有承载思考过程与工具调用的字段：`REASONING` / `TOOL_CALLS`
直接丢弃（入站已拒绝 `tools`，正常不会出现）。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

from ...engine.sse import SSE_COMMENT, SSE_DONE, format_openai_frame
from ...provider.base import Event, EventKind, Usage
from ..openai.errors import stream_error_frame
from ..openai.response import usage_payload


def _completion_id() -> str:
    return "cmpl-" + f"{time.time_ns():x}"


def _frame(model: str, text: str | None, *,
           finish_reason: str | None = None,
           usage: Usage | None = None) -> bytes:
    """legacy SSE 帧：`text=None` 表示 usage 帧（`choices` 为空数组）。"""
    payload: dict[str, Any] = {
        "id": _completion_id(),
        "object": "text_completion",
        "created": int(time.time()),
        "model": model,
        "choices": [] if text is None else [{
            "index": 0, "text": text, "logprobs": None,
            "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage_payload(usage)
    return format_openai_frame(json.dumps(payload, ensure_ascii=False))


class LegacyStreamTranslator:
    """把 Event 序列翻译为 legacy `text_completion` SSE 帧序列。"""

    def __init__(self, model: str) -> None:
        self.model = model
        self.usage: Usage | None = None
        self.done_sent = False
        self._finished = False

    def translate(self, event: Event) -> Iterator[bytes]:
        if event.kind is EventKind.ERROR:
            yield format_openai_frame(json.dumps(
                {"error": {"message": event.error_message or "upstream error",
                           "type": "upstream_error", "code": event.error_code}},
                ensure_ascii=False))
            return
        if event.kind is EventKind.USAGE:
            # 不成帧：与 chat 一致，收尾之后、[DONE] 之前补一帧。
            self.usage = event.usage
            return
        if event.kind is EventKind.FINISH:
            yield from self._close(event.finish_reason or "stop")
            return
        if event.kind is not EventKind.CONTENT or not event.content:
            return  # REASONING / TOOL_CALLS：legacy 无承载字段，丢弃
        yield _frame(self.model, event.content)

    def finish(self) -> Iterator[bytes]:
        """上游未发 done 就断流：补结束帧，保证客户端不会挂住。"""
        if self._finished:
            return
        yield from self._close("stop")

    def keepalive(self) -> bytes:
        return SSE_COMMENT

    def error_frame(self, message: str, code: str) -> bytes:
        """流内错误帧：与 chat 出口同一形状（`data: {"error": ...}` + `[DONE]`）。"""
        return stream_error_frame(message, code)

    def _close(self, finish_reason: str) -> Iterator[bytes]:
        self._finished = True
        yield _frame(self.model, "", finish_reason=finish_reason)
        # 上游没报 usage 就不补 0 占位（与 chat 出口同一纪律）。
        if self.usage is not None:
            yield _frame(self.model, None, usage=self.usage)
        # 在产出 [DONE] 前置位：executor 据此区分正常收尾与中途断开。
        self.done_sent = True
        yield SSE_DONE


def completion_to_text_completion(completion: dict[str, Any]) -> dict[str, Any]:
    """聚合好的 `chat.completion` → legacy `text_completion`（非流式）。"""
    choice = (completion.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return {
        "id": completion.get("id") or _completion_id(),
        "object": "text_completion",
        "created": completion.get("created") or int(time.time()),
        "model": completion.get("model") or "",
        "choices": [{
            "index": 0,
            "text": message.get("content") or "",
            "logprobs": None,
            "finish_reason": choice.get("finish_reason") or "stop",
        }],
        "usage": completion.get("usage"),
    }