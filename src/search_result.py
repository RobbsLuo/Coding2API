"""检索结果条目的公共归一：`date` 为 string | null。

DSH 等消费者校验 `date` 必为 string 或 null，缺失（undefined）或数字等非字符串
会判无效。上游字段通常缺失或类型不一，`/v1/tools/search`、`/v1/alpha/search`
与 Responses `web_search` 三个出口共用这一处口径，避免各自复制后分叉。
"""

from __future__ import annotations

from typing import Any


def normalize_result_date(item: dict[str, Any]) -> str | None:
    """条目 `date` 归一：字符串原样保留，其余（缺失/None/数字/dict…）→ None。"""
    date = item.get("date")
    return date if isinstance(date, str) else None


def normalize_results(items: list[Any] | None) -> list[dict[str, Any]]:
    """结果列表归一：跳过非对象条目，每条补/覆盖 `date`（string | null）。"""
    normalized: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        normalized.append({**item, "date": normalize_result_date(item)})
    return normalized
