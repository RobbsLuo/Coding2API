"""服务端日志页的数据出口：`GET /api/logs` 与 `GET /api/logs/stream`（E3）。

**只读、admin-only**：日志里即便已脱敏，也带着路由、上游错误文案与请求 ID，
是运维视角的全量视图；不提供任何写入/执行入口——页面上没有输入框能影响
服务，订阅者只能读。

关闭方式：热更项 `log_buffer_lines = 0`，两个端点都回 404（与 `/metrics`
关闭时的口径一致），而不是回空列表——「页面关了」和「确实没有日志」必须
能区分。

SSE 与 `/api/stats/events/stream` 同一范式（有界缓冲、每订阅者上限、
超限 429 + `Retry-After`、15s 注释帧、`Cache-Control: no-store` +
`X-Accel-Buffering: no`）。差异只有两处：

1. **首帧回放**：先把缓冲里的最近 N 行按旧→新发一遍，再转实时。否则打开
   页面是一条空白，要等到下一条日志才知道连上了。回放与实时用 `seq` 去重：
   订阅先建、快照后取，两者交叠的那几行只发一次。
2. 每行都是独立 JSON，前端按 `seq` 排序/去重。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth.rbac import require_admin
from ..compat.openai.errors import error_payload
from ..stats.live import Subscription, TooManySubscribers
from ..webapp.log_buffer import LogBuffer, sync_root_handler
from .deps import Services, principal_from_request

# 心跳间隔：与统计实时流同一口径（代理通常在 60s 断静默连接）。
HEARTBEAT_SECONDS = 15.0

# 非流式端点默认返回行数；上限由缓冲容量决定（不能超过实际保留的行）。
DEFAULT_LOG_LIMIT = 200

_DISABLED = error_payload("log page disabled", "not_found", 404)


def _matches(line: dict[str, Any], *, request_id: str | None,
             since: int | None, level: str | None, provider: str | None,
             credential_id: str | None) -> bool:
    """单条记录级过滤谓词：内存环路径用，语义与落库 SQL 严格同口径。

    空条件不参与过滤（与 `LogRepository.query` 的 `if xxx:` 一致）；`since`
    含边界（`ts >= since`，落库侧是 `ts >= ?`），`level` 精确匹配但把入参
    折成大写（落库侧存的是 `record.levelname`，也是大写）。
    """
    if request_id and line.get("request_id") != request_id:
        return False
    if provider and line.get("provider") != provider:
        return False
    if credential_id and line.get("credential_id") != credential_id:
        return False
    if since is not None and line.get("ts", 0) < since:
        return False
    return not (level and line.get("level") != level.upper())


def _sse_frame(line: dict[str, Any]) -> str:
    """一帧 SSE：与统计实时流同格式（单行 `data:` + 空行）。"""
    return f"data: {json.dumps(line, ensure_ascii=False, separators=(',', ':'))}\n\n"


async def _stream_logs(request: Request, buffer: LogBuffer,
                       subscription: Subscription, *, limit: int,
                       heartbeat: float = HEARTBEAT_SECONDS) -> AsyncIterator[str]:
    """SSE 主体：注释帧 → 回放快照 → 实时推送（按 seq 去重）→ 断开即注销。

    `finally` 注销是硬要求：客户端关标签页时生成器被取消，漏注销会把
    订阅槽位耗到全员 429。
    """
    try:
        # 首条注释帧：让 EventSource 立刻进入 OPEN，页面不必等到第一行真实日志。
        yield ": connected\n\n"
        last_seq = 0
        for line in buffer.snapshot(limit=limit):
            last_seq = max(last_seq, int(line.get("seq") or 0))
            yield _sse_frame(line)
        while True:
            if await request.is_disconnected():
                return
            # 热更关闭日志页：结束流（浏览器会自动重连并拿到 404，页面显示关闭状态）。
            if not buffer.enabled:
                return
            batch = subscription.drain()
            if batch:
                for line in batch:
                    seq = int(line.get("seq") or 0)
                    # 快照与 push 可能交叠（订阅先建、快照后取）：按 seq 去重。
                    if seq <= last_seq:
                        continue
                    last_seq = seq
                    yield _sse_frame(line)
                continue
            try:
                await asyncio.wait_for(subscription.wakeup.wait(), timeout=heartbeat)
            except TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        buffer.hub.unsubscribe(subscription)


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    buffer = services.log_buffer

    @router.get("/api/logs")
    async def list_logs(principal=Depends(principal_from_request),
                        limit: int = DEFAULT_LOG_LIMIT,
                        request_id: str | None = None,
                        since: str | None = None,
                        level: str | None = None,
                        provider: str | None = None,
                        credential_id: str | None = None):
        """最近 N 行（旧→新）；可按 `request_id` / 时间窗 / 级别 / 渠道 / 凭证过滤。

        全部条件按 AND 组合，两条数据路径（落库 / 内存环）返回集合同口径：

        - `since`：epoch 秒整数，**含边界**（`ts >= since`）；无法解析为整数
          时两条路径一律 400（不再静默忽略）。
        - `level`：严格等值（大小写不敏感，两侧都折大写），未知取值返回空
          列表而不是 4xx。

        `provider`（渠道内部标识）与 `credential_id`（凭证 id）是精确匹配，
        与其余条件一律 AND：多账号池下「这条错误来自哪个渠道 / 哪个凭证」是
        最高频的排障问题。历史行两列为 NULL，不匹配任何值；未知值返回空列表
        而不是 4xx（筛选框允许自由输入）。

        三条数据路径，按优先级：

        1. **带 `request_id`** → 直接查落库表（`log_events`）。一次请求的全部
           日志（含轮换到别的渠道的尝试）都带同一个 id，这是排障主入口。
        2. **落库开启** → 查落库表（重启后仍有历史），内存环只用于 SSE。
        3. **落库关闭** → 退回内存环，过滤条件与路径 2 同口径（`since` / `level`
           补齐后不再被静默忽略），只有保留期不同。

        为什么 2 不合并内存环：两边是同一份数据的两种保留期，合并要去重 `seq`
        且顺序会交错；页面只需要一份稳定的历史。
        """
        require_admin(principal)
        sync_root_handler(buffer)          # 热更从 0 打开后无需重启即可挂上
        # `since` 收原始字符串自行解析：两条路径共用这一处校验，坏值统一 400。
        try:
            since_ts = int(since) if since not in (None, "") else None
        except ValueError:
            return JSONResponse(
                status_code=400,
                content=error_payload(
                    f"since 必须是 epoch 秒整数，收到 {since!r}",
                    "invalid_request", 400))
        repo = services.log_repo
        if repo is not None and repo.enabled:
            capacity = repo.capacity()
            clamped = max(1, min(limit, capacity))
            return {"lines": repo.query(limit=clamped, request_id=request_id,
                                        since=since_ts, level=level,
                                        provider=provider,
                                        credential_id=credential_id),
                    "capacity": capacity, "limit": clamped,
                    "persisted": True}
        if not buffer.enabled:
            return JSONResponse(status_code=404, content=_DISABLED)
        capacity = buffer.capacity()
        clamped = max(1, min(limit, capacity))
        # 内存环路径与落库路径同口径过滤（未标注的行该键为 None，不命中归因条件）。
        lines = [line for line in buffer.snapshot(limit=clamped)
                 if _matches(line, request_id=request_id, since=since_ts,
                             level=level, provider=provider,
                             credential_id=credential_id)]
        return {"lines": lines, "capacity": capacity, "limit": clamped,
                "persisted": False}

    @router.get("/api/logs/stream")
    async def stream_logs(request: Request,
                          principal=Depends(principal_from_request),
                          limit: int = DEFAULT_LOG_LIMIT):
        """实时流（SSE）：先回放最近 N 行，再逐条推送新行。"""
        require_admin(principal)
        sync_root_handler(buffer)
        if not buffer.enabled:
            return JSONResponse(status_code=404, content=_DISABLED)
        try:
            subscription = buffer.hub.subscribe()
        except TooManySubscribers:
            return JSONResponse(
                status_code=429,
                content=error_payload("too many log subscribers",
                                      "rate_limit_exceeded", 429),
                headers={"Retry-After": "10"})
        buffer.bind_loop(asyncio.get_running_loop())
        capacity = buffer.capacity()
        return StreamingResponse(
            _stream_logs(request, buffer, subscription,
                         limit=max(1, min(limit, capacity))),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                     "Connection": "keep-alive"},
        )

    return router
