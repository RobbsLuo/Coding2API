#!/usr/bin/env python3
"""失败归因基线查询（COD-341，只读）。

按 provider × error_type × username × model 聚合 `usage_events.ok = 0` 的失败
明细，用于复现巡检里「近 24h 失败前三」的基线数字（zen invalid_request /
raccoon account_restricted / trae endpoint_rate_limited / codebuddy_intl
network_error），并对点名基线附凭证 × 5 分钟桶 × 模型（上游目标）归因，
支持自定义时间窗口与持续基线对比。

只读：`mode=ro` 打开，绝不写库；生产库由 docker volume 挂载，按 `--db` 指定
（默认取本机 `/tmp` 下的取证副本，避免误连线上库）。用法：

    python scripts/failure_baseline.py --db /path/coding2api.sqlite3 \
        --since '2026-12-04 00:00:00' --until '2026-12-25 00:00:00'

时间按**本地时区**解释（与面板一致）。`--last-hours N` 覆盖 `--since`，从库内
最新明细时刻往前推 N 小时，用于「近 24h 复现窗口」。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

#: 巡检报告点名的三条基线（provider, error_type），用于在分组结果后单列核对。
NAMED_BASELINES: tuple[tuple[str, str], ...] = (
    ("zen", "invalid_request"),
    ("raccoon", "account_restricted"),
    ("trae", "endpoint_rate_limited"),
    ("codebuddy_intl", "network_error"),
)

#: 点名基线的凭证维度归因（COD-353：区分单凭证出口异常 vs 整渠道网络抖动）。
CRED_SQL = """
SELECT COALESCE(NULLIF(credential_id, ''), '-') AS cred, COUNT(*) AS n,
       MIN(datetime(ts, 'unixepoch', 'localtime')),
       MAX(datetime(ts, 'unixepoch', 'localtime'))
FROM usage_events
WHERE ok = 0 AND provider = ? AND error_type = ? AND ts >= ? AND ts < ?
GROUP BY cred
ORDER BY n DESC, cred
LIMIT 10
"""

#: 点名基线的分钟级尖峰归因：固定 5 分钟桶（告警阈值「连续 3 个 5 分钟窗口」同口径）。
BUCKET_SQL = """
SELECT (ts / 300) * 300 AS bucket, COUNT(*) AS n
FROM usage_events
WHERE ok = 0 AND provider = ? AND error_type = ? AND ts >= ? AND ts < ?
GROUP BY bucket
ORDER BY bucket
"""

#: 点名基线的上游目标维度：provider × model 合计（端点不落明细表，模型即目标）。
MODEL_SQL = """
SELECT model, COUNT(*) AS n
FROM usage_events
WHERE ok = 0 AND provider = ? AND error_type = ? AND ts >= ? AND ts < ?
GROUP BY model
ORDER BY n DESC, model
"""

GROUP_SQL = """
SELECT provider, error_type, username, model, COUNT(*) AS n,
       MIN(datetime(ts, 'unixepoch', 'localtime')) AS first_seen,
       MAX(datetime(ts, 'unixepoch', 'localtime')) AS last_seen
FROM usage_events
WHERE ok = 0 AND ts >= ? AND ts < ?
GROUP BY provider, error_type, username, model
ORDER BY n DESC
LIMIT ?
"""

#: 点名基线的合计数：跨 username × model 求和，不能被 `LIMIT` 或明细末行截断。
TOTAL_SQL = """
SELECT provider, error_type, COUNT(*) AS n,
       MIN(datetime(ts, 'unixepoch', 'localtime')) AS first_seen,
       MAX(datetime(ts, 'unixepoch', 'localtime')) AS last_seen
FROM usage_events
WHERE ok = 0 AND ts >= ? AND ts < ?
GROUP BY provider, error_type
"""


def _to_epoch(text: str) -> int:
    """本地时间字符串 → unix 秒（与 sqlite `datetime(...,'localtime')` 同口径）。"""
    return int(time.mktime(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timetuple()))


def _resolve_window(conn: sqlite3.Connection, args: argparse.Namespace) -> tuple[int, int]:
    until = _to_epoch(args.until) if args.until else int(time.time()) + 1
    if args.last_hours:
        row = conn.execute("SELECT MAX(ts) FROM usage_events").fetchone()
        anchor = int(row[0]) if row and row[0] else until
        since = anchor - args.last_hours * 3600
    else:
        since = _to_epoch(args.since) if args.since else 0
    return since, until


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="失败归因基线（只读）")
    parser.add_argument("--db", required=True, type=Path, help="SQLite 路径（只读打开）")
    parser.add_argument("--since", default="2026-12-04 00:00:00",
                        help="起始（本地时间，默认 12-04 00:00:00）")
    parser.add_argument("--until", default="", help="结束（本地时间，默认现在）")
    parser.add_argument("--last-hours", type=int, default=0,
                        help="改用它：从库内最新明细往前 N 小时")
    parser.add_argument("--top", type=int, default=30, help="最多打印多少分组")
    args = parser.parse_args(argv)

    if not args.db.exists():
        print(f"库不存在: {args.db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        since, until = _resolve_window(conn, args)
        rows = conn.execute(GROUP_SQL, (since, until, args.top)).fetchall()
        totals = conn.execute(TOTAL_SQL, (since, until)).fetchall()
        by_key = {(p, e): (n, first, last) for p, e, n, first, last in totals}
        breakdowns: list[tuple[tuple[str, str], list[tuple], list[tuple], list[tuple]]] = []
        for key in NAMED_BASELINES:
            if by_key.get(key, (0, "-", "-"))[0] == 0:
                continue
            provider, etype = key
            breakdowns.append((
                key,
                conn.execute(CRED_SQL, (provider, etype, since, until)).fetchall(),
                conn.execute(BUCKET_SQL, (provider, etype, since, until)).fetchall(),
                conn.execute(MODEL_SQL, (provider, etype, since, until)).fetchall(),
            ))
    finally:
        conn.close()

    lo = datetime.fromtimestamp(since).strftime("%m-%d %H:%M")
    hi = datetime.fromtimestamp(until).strftime("%m-%d %H:%M")
    print(f"窗口 {lo} ~ {hi}（本地时区），失败分组 Top {args.top}")
    print(f"{'provider':<16}{'error_type':<22}{'user':<10}{'model':<24}"
          f"{'n':>6}  first -> last")
    for provider, etype, user, model, n, first, last in rows:
        print(f"{provider:<16}{etype:<22}{user:<10}{model:<24}{n:>6}  {first} -> {last}")

    print("\n点名基线核对（跨 user × model 合计）：")
    for provider, etype in NAMED_BASELINES:
        n, first, last = by_key.get((provider, etype), (0, "-", "-"))
        span = f"{first} -> {last}" if n else "-"
        print(f"  {provider:<10}{etype:<24}{n:>6}  {span}")

    for (provider, etype), creds, buckets, models in breakdowns:
        print(f"\n归因明细 {provider} / {etype}：")
        print("  凭证（credential_id 前十位 × 条数）：")
        for cred, n, first, last in creds:
            print(f"    {cred[:10]:<12}{n:>6}  {first} -> {last}")
        print("  5 分钟桶（分钟分布）：")
        for bucket, n in buckets:
            label = datetime.fromtimestamp(bucket).strftime("%m-%d %H:%M")
            print(f"    {label:<12}{n:>6}")
        print("  上游目标（model × 条数）：")
        for model, n in models:
            print(f"    {model:<28}{n:>6}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 脚本入口
    raise SystemExit(main())
