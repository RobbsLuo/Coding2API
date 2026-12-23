"""OpenAI 兼容错误形状（error_payload）与流内错误异常（TECHNICAL §2）。"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from ...engine.sse import SSE_DONE, format_openai_frame
from ...provider.base import ErrKind, Event, event_error_kind


class InvalidToolArguments(Exception):
    """上游给出的工具调用参数不是合法 JSON 对象（协议级失败）。

    **fail-closed**：不把坏 `arguments` 透传给客户端去执行，也不冷却凭证
    （不是账号的错）。分类为 INVALID：换号/换上游重试，全部失败时对外 400
    `invalid_request`，客户端能明确知道「这次调用不可用」而不是拿到半截 JSON。
    """

    def __init__(self, function: str, arguments: Any) -> None:
        super().__init__(
            f"tool call {function!r} returned invalid JSON arguments: {arguments!r}")
        self.function = function
        self.arguments = arguments

    def kind(self) -> ErrKind:
        return ErrKind.INVALID


class UpstreamStreamError(Exception):
    """流内业务错误（聚合路径抛出，由 executor 转成冷却 + 轮换）。

    `kind()` 让 executor 的分类器（`_classify` 只认 `.kind()`）能像处理 HTTP
    错误那样分类这条流内错误。此前缺这个方法，流内业务错误在轮换耗尽时被
    兜底成 `upstream_protocol`（界面「渠道响应异常」），真实类型（额度耗尽 /
    请求无效 / 渠道错误）全被吞掉——CodeArts 的业务错误内嵌在 HTTP 200 的
    SSE 流里，走的正是这条路。
    """

    def __init__(self, event: Event, now: Callable[[], int | float] | None = None) -> None:
        super().__init__(event.error_message or "upstream stream error")
        self.event = event
        # 时钟来源可注入（Qoder 的 `QoderClient._now`），缺省仍走 time.time()，
        # 保持无参构造兼容；注入后流内 retry_at 与 HTTP 路径同一时间基准。
        self._now = now

    def kind(self) -> ErrKind:
        return event_error_kind(self.event)

    @property
    def retry_at(self) -> int | None:
        """流内信封点名的恢复时刻（`Event.retry_after_seconds` → epoch 秒）。

        上游把 `Retry-After` 类提示包在 HTTP 200 的流内错误里时（Qoder
        `insufficient_quota` 等），没有 HTTP 头可解析；没有这个属性，executor
        的 `_note_upstream_error` 只能看到 `retry_at=None`，退回常量冷却，
        HTTP 与流内两条路径的行为会不一致。

        时间基准：事件自带 `retry_at`（provider 用其注入时钟换算）优先；否则
        用构造传入的 `now`；都缺时回退 `time.time()`。按需换算为 `now + seconds`。
        """
        if self.event.retry_at is not None:
            return self.event.retry_at
        seconds = self.event.retry_after_seconds
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
            return None
        if seconds <= 0:
            return None
        base = self._now() if self._now is not None else time.time()
        return int(base + seconds)


def error_payload(message: str, code: str, status: int) -> dict[str, Any]:
    return {"error": {"message": message, "type": "api_error", "code": code,
                      "status": status}}


def stream_error_frame(message: str, code: str) -> bytes:
    """OpenAI 兼容的流内错误帧：`data: {"error": ...}` + `[DONE]`。

    chat 出口（`compat/openai/response.py`）与执行层（`engine/executor.py`
    的兜底路径）共用同一形状，放这里避免两处各写一份 JSON 拼装而漂移。
    """
    payload = {"error": {"message": message, "type": "api_error", "code": code}}
    return format_openai_frame(json.dumps(payload, ensure_ascii=False)) + SSE_DONE
