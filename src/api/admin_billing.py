"""月度账单：按人 / 按 Key / 按模型聚合 + CSV / JSONL 导出。

管理面端点（`require_operator`）：账单天然是池级数据，viewer 拿不到——
与明细导出同口径。时间窗按**服务器本地时区**的整月计算（运维看的「10 月账单」
就是本地 10 月，不是 UTC 10 月）。

三种格式共用同一份查询结果：

- `json`（默认）：`{month, start, end, users, keys, models, totals}`，前端直接渲染；
- `csv`：三个维度各一行（`dimension` 列区分 `user` / `key` / `model`），带 BOM
  （Excel 打开中文表头不乱码）；
- `jsonl`：与 CSV **同一批行**（一个聚合行一个 JSON 对象），便于下游账务系统
  按 `dimension` 二次聚合。逐条明细导出仍在 `GET /api/stats/events`，账单不再
  重复提供——否则「导出与页面一致」不成立（明细行数与表格行数必然不等）。

导出同样写审计（与 `GET /api/stats/events?format=csv` 一致）：谁在什么时候
把哪个月的账单拉走了。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ..audit.actions import ACTION_DATA_EXPORT
from ..auth.rbac import require_operator
from ..compat.openai.request import InvalidRequest
from ..stats.csv import CSV_BOM, csv_line, format_cell
from .deps import Services, principal_from_request, request_ip

# 账单 CSV 的列（与前端表格列同源；顺序固定，下游按列名解析而不是按位置）。
# `dimension` 区分维度（user / key / model）：三个维度共用一个文件，
# `username` / `key` / `model` 三列只在各自的维度上有值，其余留空。
BILLING_HEADERS: tuple[str, ...] = (
    "dimension", "username", "key", "model", "requests", "ok_count",
    "input_tokens", "output_tokens", "cached_tokens", "cache_creation_tokens",
    "credit", "cost_cny",
    "success_rate",
)


def month_range(month: str) -> tuple[int, int]:
    """`YYYY-MM` → 本地时区 `[月初, 下月初)` 的 epoch 秒；格式错误抛 InvalidRequest。"""
    parts = month.split("-")
    if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
        raise InvalidRequest("month 必须是 YYYY-MM")
    try:
        year, mon = int(parts[0]), int(parts[1])
    except ValueError as error:
        raise InvalidRequest("month 必须是 YYYY-MM") from error
    # 4 位年份上限由格式校验保证（`len(parts[0]) == 4` → ≤ 9999），这里只挡下界
    if year < 1970 or not 1 <= mon <= 12:
        raise InvalidRequest("month 超出有效范围")
    nxt = (year + 1, 1) if mon == 12 else (year, mon + 1)
    start = int(time.mktime((year, mon, 1, 0, 0, 0, 0, 0, -1)))
    end = int(time.mktime((nxt[0], nxt[1], 1, 0, 0, 0, 0, 0, -1)))
    return start, end


def _cell(value: object) -> str:
    """单个单元格 → CSV 文本。

    必须复用 `stats.csv.format_cell` 而不是裸 `str()`：用户名字符集只禁了
    `:` 与换行，`=cmd|…` 这种用户名会被 Excel / WPS 当公式执行。`format_cell`
    对文本加前导单引号、对数值/布尔走原生渲染（`-3.5` 仍是可计算的数字），
    None 渲染为空串——与明细导出的口径完全一致。
    """
    return format_cell(value)


def _report_rows(report: dict) -> list[dict]:
    """账单三个维度的行拍平成一串（CSV / JSONL 共用，顺序：人 → Key → 模型）。

    每行带 `dimension`：`username` / `api_key_id` / `model` 只在各自的维度上有
    值，其余留空——下游按 `dimension` 一列就能把同一文件还原成三张表，且行数
    与金额合计跟页面三个表格完全对得上（导出即页面，不另算一套口径）。

    Key 维度补一个 `key` 列（昵称；没有昵称时用 ID 前 12 位，与页面显示同口径），
    否则 CSV 里只剩一个看不出是谁的 ID。
    """
    rows = [{**row, "dimension": "user"} for row in report["users"]]
    rows += [{**row, "dimension": "key",
              "key": row.get("key_name") or (row.get("api_key_id") or "")[:12] or None}
             for row in report["keys"]]
    rows += [{**row, "dimension": "model"} for row in report["models"]]
    return rows


def _report_csv(rows: list[dict]) -> Iterator[str]:
    yield CSV_BOM + csv_line(list(BILLING_HEADERS))
    for row in rows:
        yield csv_line([_cell(row.get(column)) for column in BILLING_HEADERS])


def _report_jsonl(rows: list[dict]) -> Iterator[str]:
    """聚合行 → JSONL：字段与 CSV 列一一对应（空列也照发，列结构才固定）。"""
    for row in rows:
        yield json.dumps({column: row.get(column) for column in BILLING_HEADERS},
                         ensure_ascii=False) + "\n"


def create_router(services: Services) -> APIRouter:
    router = APIRouter()

    @router.get("/api/billing")
    async def billing(request: Request,
                      principal=Depends(principal_from_request),
                      month: str | None = None,
                      format: str = "json"):
        """月度账单（默认当月）。`format` ∈ json / csv / jsonl。"""
        require_operator(principal)
        if format not in ("json", "csv", "jsonl"):
            raise InvalidRequest(f"不支持的 format: {format!r}")
        now = int(time.time())
        current = time.strftime("%Y-%m", time.localtime(now))
        chosen = month or current
        start, end = month_range(chosen)
        report = services.stats_query.billing(start=start, end=end)
        if format in ("csv", "jsonl"):
            rows = _report_rows(report)
            kind = format.upper()
            services.audit.record(
                actor=principal.username, action=ACTION_DATA_EXPORT,
                target="billing", detail=f"{kind} 账单 {chosen} {len(rows)} 行",
                ip=request_ip(request, services.settings))
            if format == "csv":
                return StreamingResponse(
                    _report_csv(rows), media_type="text/csv; charset=utf-8",
                    headers={
                        "Content-Disposition": f'attachment; filename="billing-{chosen}.csv"',
                        "X-Export-Row-Count": str(len(rows)),
                        "Cache-Control": "no-store",
                    })
            return StreamingResponse(
                _report_jsonl(rows), media_type="application/x-ndjson; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="billing-{chosen}.jsonl"',
                    "X-Export-Row-Count": str(len(rows)),
                    "Cache-Control": "no-store",
                })
        return {"month": chosen, **report}

    return router