"""服务端日志页的数据出口：`GET /api/logs`、`/api/logs/stream` 与 `/api/logs/export`（E3）。

**只读**：日志里即便已脱敏，也带着路由、上游错误文案与请求 ID，
是运维视角的全量视图；不提供任何写入/执行入口——页面上没有输入框能影响
服务，订阅者只能读。列表与 SSE 是 admin-only；导出（一次拉走整份）按账单
导出口径放宽到 operator 及以上，并写 `logs.export` 审计。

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
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..audit.actions import ACTION_LOGS_EXPORT
from ..auth.rbac import require_admin, require_operator
from ..compat.openai.errors import error_payload
from ..stats.csv import CSV_BOM, csv_line, format_cell
from ..stats.live import Subscription, TooManySubscribers
from ..webapp.log_buffer import LogBuffer, redact_or_drop, sync_root_handler
from .deps import Services, principal_from_request, request_ip

# 心跳间隔：与统计实时流同一口径（代理通常在 60s 断静默连接）。
HEARTBEAT_SECONDS = 15.0

# 非流式端点默认返回行数；上限由缓冲容量决定（不能超过实际保留的行）。
DEFAULT_LOG_LIMIT = 200

# 单次导出硬上限：导出是同步全量读取，行数不设上限会把内存和响应时间拉爆。
# 命中更多时按这个数截断（不报错），响应头 `X-Export-Truncated: 1` 标注。
EXPORT_MAX_ROWS = 5000

# 导出的列（顺序固定；下游按列名解析而不是按位置）。
EXPORT_HEADERS: tuple[str, ...] = (
    "时间", "级别", "logger", "消息", "请求 ID", "渠道", "凭证",
)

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


def _collect(services: Services, buffer: LogBuffer, *, limit: int,
             request_id: str | None, since: int | None, level: str | None,
             provider: str | None,
             credential_id: str | None) -> tuple[list[dict[str, Any]], int] | None:
    """列表与导出**共用**的一份查询：返回 `(旧→新的行, 生效容量)`；日志页关闭时 `None`。

    两条数据路径（落库 / 内存环）在这里分叉，筛选语义只此一处，避免列表与
    导出各自拼一遍 SQL 而漂移。`limit` 由调用方先夹到容量内。
    """
    repo = services.log_repo
    if repo is not None and repo.enabled:
        capacity = repo.capacity()
        return repo.query(limit=max(1, min(limit, capacity)),
                          request_id=request_id, since=since, level=level,
                          provider=provider, credential_id=credential_id), capacity
    if not buffer.enabled:
        return None
    capacity = buffer.capacity()
    # 内存环路径与落库路径同口径过滤（未标注的行该键为 None，不命中归因条件）。
    # **先过滤再截断**：与落库侧 `WHERE … LIMIT` 一致，否则被滤掉的行会
    # 占掉 `limit` 名额（导出就测不出「命中超过上限」）。
    lines = [line for line in buffer.snapshot()
             if _matches(line, request_id=request_id, since=since,
                         level=level, provider=provider,
                         credential_id=credential_id)]
    return lines[-max(1, min(limit, capacity)):], capacity


def _export_rows(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """导出前再过一道 `redact_or_drop`：命中敏感形态的**整行丢弃**。

    写入侧已经过滤过一遍，这里仍保留是因为落库表可能被手工导入或老版本
    写入过未过滤的行——导出是「一次拉走整份」的路径，宁可漏行。
    """
    kept: list[dict[str, Any]] = []
    for line in lines:
        message = line.get("message")
        if not isinstance(message, str) or redact_or_drop(message) is None:
            continue
        kept.append(line)
    return kept


def _export_cells(row: dict[str, Any]) -> list[str]:
    """一行日志 → 与 `EXPORT_HEADERS` 对齐的单元格（文本走 `format_cell` 防公式注入）。"""
    ts = row.get("ts")
    return [
        datetime.fromtimestamp(int(ts), tz=UTC).isoformat() if ts is not None else "",
        format_cell(row.get("level")),
        format_cell(row.get("logger")),
        format_cell(row.get("message")),
        format_cell(row.get("request_id")),
        format_cell(row.get("provider")),
        format_cell(row.get("credential_id")),
    ]


def _csv_rows(rows: list[dict[str, Any]]) -> Iterator[str]:
    """CSV 正文：带 BOM（Excel 打开中文表头不乱码），逐行 yield。"""
    yield CSV_BOM + csv_line(list(EXPORT_HEADERS))
    for row in rows:
        yield csv_line(_export_cells(row))


def _jsonl_rows(rows: list[dict[str, Any]]) -> Iterator[str]:
    """JSONL 正文：一行一个 JSON 对象，可被逐行 `json.loads`。"""
    for row in rows:
        yield json.dumps(row, ensure_ascii=False) + "\n"


def _export_filename(fmt: str, now: int | None = None) -> str:
    """`logs-YYYYmmdd-HHMMSS.csv|jsonl`（服务器本地时区，与运维看表的时间一致）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now if now is not None
                                                          else time.time()))
    return f"logs-{stamp}.{fmt}"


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
        collected = _collect(services, buffer, limit=limit, request_id=request_id,
                             since=since_ts, level=level, provider=provider,
                             credential_id=credential_id)
        if collected is None:
            return JSONResponse(status_code=404, content=_DISABLED)
        lines, capacity = collected
        persisted = services.log_repo is not None and services.log_repo.enabled
        return {"lines": lines, "capacity": capacity,
                "limit": max(1, min(limit, capacity)), "persisted": persisted}

    @router.get("/api/logs/export")
    async def export_logs(request: Request,
                          principal=Depends(principal_from_request),
                          format: str = "csv",
                          request_id: str | None = None,
                          since: str | None = None,
                          level: str | None = None,
                          provider: str | None = None,
                          credential_id: str | None = None):
        """导出命中的日志（`format` ∈ csv / jsonl，缺省 csv）。

        与列表**同一份查询**（`_collect`）与同一套筛选语义，只是不分页：一次取
        最多 `EXPORT_MAX_ROWS` 行，超出即截断（响应头 `X-Export-Truncated: 1`）。

        权限按账单导出口径：operator 及以上（日志是运维视图，viewer 一律 403）。
        成功后写一条 `logs.export` 审计：记录操作者、format、全部筛选参数、
        返回行数与是否截断——不记录导出内容本身。
        """
        require_operator(principal)
        if format not in ("csv", "jsonl"):
            return JSONResponse(
                status_code=422,
                content=error_payload(
                    f"不支持的 format: {format!r}（可选 csv / jsonl）",
                    "invalid_request", 422))
        try:
            since_ts = int(since) if since not in (None, "") else None
        except ValueError:
            return JSONResponse(
                status_code=400,
                content=error_payload(
                    f"since 必须是 epoch 秒整数，收到 {since!r}",
                    "invalid_request", 400))
        sync_root_handler(buffer)
        # 多取一行：用来判断「是否被截断」，不必再跑一次 count。
        collected = _collect(services, buffer, limit=EXPORT_MAX_ROWS + 1,
                             request_id=request_id, since=since_ts, level=level,
                             provider=provider, credential_id=credential_id)
        if collected is None:
            return JSONResponse(status_code=404, content=_DISABLED)
        lines, _capacity = collected
        truncated = len(lines) > EXPORT_MAX_ROWS
        # 截断保留**最近**的行（与列表「最近 N 行」同口径），丢掉最旧的那批。
        rows = _export_rows(lines[-EXPORT_MAX_ROWS:])
        now = int(time.time())
        filters = {"level": level, "provider": provider,
                   "credential_id": credential_id, "request_id": request_id,
                   "since": since_ts}
        services.audit.record(
            actor=principal.username, action=ACTION_LOGS_EXPORT, target="logs",
            detail=(f"{format.upper()} 日志 {len(rows)} 行"
                    + ("（已截断）" if truncated else "")
                    + f" 筛选 {json.dumps(filters, ensure_ascii=False, sort_keys=True)}"),
            ip=request_ip(request, services.settings))
        body = _csv_rows(rows) if format == "csv" else _jsonl_rows(rows)
        return StreamingResponse(
            body,
            media_type=("text/csv; charset=utf-8" if format == "csv"
                        else "application/x-ndjson; charset=utf-8"),
            headers={
                "Content-Disposition":
                    f'attachment; filename="{_export_filename(format, now)}"',
                "X-Export-Row-Count": str(len(rows)),
                "X-Export-Truncated": "1" if truncated else "0",
                "Cache-Control": "no-store",
            })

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
