#!/usr/bin/env python3
"""清理失败明细（`usage_events.ok = 0`），即「失败归因」面板的数据源。

背景：失败归因（`GET /api/stats/errors`）直接聚合**明细表**里 `ok=0` 的行，
没有独立表可清。想让面板归零，只能删明细。本脚本与
`cleanup_invalid_stats.py` 的区别：后者只删「跨上游白打」这一种保守判定，
本脚本按**显式过滤条件**删，用于「自己压测/联调打出来的一堆失败」这类
确认过没有诊断价值的数据。

判定（必须显式给条件之一，避免误删全部历史）：
  - `--provider`     只删该渠道
  - `--error-type`   只删该错误类型
  - `--days N`       只删最近 N 天（切点按整点**向上**对齐，按整天删除）
  - `--all`          无条件删全部失败明细（最危险，需 `--apply --yes` 同时确认，
                     且不能再叠加 `--provider` / `--error-type` / `--days`）
成功行（`ok=1`）一律不动。

`--days` 的切点为什么按整点：`rollup_hourly` 对小时行是整行 REPLACE，只有
保证「仍有明细的小时保有全部明细」重算才精确。秒级切点会在一小时内只删掉
后半段明细，随后重算把该小时汇总写成「剩下的那一半」，被删部分永久丢失——
这正是 `StatsCollector.purge_expired` 把切点向上对齐到整点要规避的问题，本脚本
与之同口径（`aligned_cutoff`）。代价：明细最多多留 1 小时。

汇总同步：`usage_hourly` 与 `usage_hourly_dim` 都由明细全量重算
（`StatsCollector.rollup_hourly` 幂等），删除后再清掉**本次删除覆盖的小时**里
不再有明细对应的孤儿行（两张表同口径），保证明细与汇总严格一致。
重算前的兜底校验（`sync_hourly_guarded`）：区间内「仍有明细、但条数少于现有
汇总 requests」的小时视为明细已被部分删除（历史保留期裁剪或旧版秒级切点
留下的偏差），该小时**跳过 REPLACE** 并打印 warning，保留原汇总而不是写入
残缺值。被跳过的小时列表会打印出来便于核对；已删掉的明细无法还原，既有偏差
不回填。
`usage_hourly_dim` 是失败趋势 `/api/stats/error-trend` 的唯一数据源，漏清会让
已删的失败数永久留着。只清这些小时是关键：小时汇总永久保留，而超出保留期的
明细已被 `purge_expired` 删掉，无条件清孤儿会把历史汇总一起删掉。
注意副作用：失败明细
删掉后，该小时的 `requests` 会下降、成功率会「变好」——这是删数据的必然结果，
不是统计口径变了。

执行顺序（禁止直连生产库预览/删除）：    1. 取生产一致性快照：`python3 scripts/backup_db.py`
    2. 对快照只读预览（按渠道/模型/错误分类给出组、行数与时间范围）：
       `python3 scripts/purge_failure_stats.py --db <快照> --provider qoder`
    3. 人工确认预览结论后，才在快照副本上加 `--apply` 执行
本机空库（或仅含 log_events 的备份）预览出「各分组 0 行」只是基线证据，
不能作为「无需清理」的结论。
无法覆盖整小时的小时不会被重算（汇总保持原值，只打 warning）；已删掉的明细
无法还原，这些小时的历史偏差需运维自行评估。

用法：
    python3 scripts/purge_failure_stats.py --provider qoder       # 预览
    python3 scripts/purge_failure_stats.py --provider qoder --apply
    python3 scripts/purge_failure_stats.py --all --apply --yes   # 全部失败明细
    python3 scripts/purge_failure_stats.py --db PATH ...
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._common import backup, hour_range, sync_hourly  # noqa: E402
from src.db.conn import Database  # noqa: E402

# 汇总表：孤儿清理与残缺校验都要两张表同口径（dim 表是失败趋势的唯一数据源）。
_HOUR_TABLES = ("usage_hourly", "usage_hourly_dim")


def aligned_cutoff(raw_ts: int) -> int:
    """把切点向上对齐到整点（与 `StatsCollector.purge_expired` 同口径）。

    不对齐就会在一小时内只删掉后半段明细，随后 rollup 的整行 REPLACE 把该
    小时汇总覆盖成「剩下的那一半」，被删部分永久丢失（明细已删无法还原）。
    切点本身就落在整点时再上取一小时：宁可多留一小时明细，也不切分任何小时。
    """
    return (raw_ts // 3600 + 1) * 3600


def _filters(*, provider: str | None, error_type: str | None,
             days: int | None, now: int | None) -> tuple[str, list[object]]:
    """构造 `ok=0` 之外的过滤条件（只允许 AND 收窄）。"""
    clauses = ["ok = 0"]
    params: list[object] = []
    if provider is not None:
        clauses.append("provider = ?")
        params.append(provider)
    if error_type is not None:
        clauses.append("error_type = ?")
        params.append(error_type)
    if days is not None:
        raw = (now if now is not None else int(time.time())) - days * 86400
        clauses.append("ts >= ?")
        params.append(aligned_cutoff(raw))
    return " AND ".join(clauses), params


def failure_groups(conn, *, provider: str | None = None,
                   error_type: str | None = None, days: int | None = None,
                   now: int | None = None,
                   ) -> list[tuple[str, str, str | None, int, int, int]]:
    """待删分组：`(provider, model, error_type, 条数, 最早时刻, 最晚时刻)`，按条数降序。"""
    where, params = _filters(provider=provider, error_type=error_type,
                             days=days, now=now)
    rows = conn.execute(
        f"SELECT provider, model, error_type, COUNT(*) AS n, "
        f"MIN(ts) AS first_ts, MAX(ts) AS last_ts "
        f"FROM usage_events WHERE {where} "
        f"GROUP BY provider, model, error_type ORDER BY n DESC, provider, model",
        params).fetchall()
    return [(row[0], row[1], row[2], int(row[3]), int(row[4]), int(row[5]))
            for row in rows]


def delete_groups(conn, *, provider: str | None = None,
                  error_type: str | None = None, days: int | None = None,
                  now: int | None = None) -> int:
    """按同一组条件删除失败明细，返回删除条数。"""
    where, params = _filters(provider=provider, error_type=error_type,
                             days=days, now=now)
    return conn.execute(f"DELETE FROM usage_events WHERE {where}", params).rowcount


def doomed_hours(conn, where: str, params: list[object]) -> dict[int, int]:
    """`where` 命中行按小时（整点）计数：本次删除会动到每个小时多少条。

    `sync_hourly_guarded` 用它把「本脚本删掉的」与「别处早就删掉的」分开：
    只有 `现存明细 + 本次删除 == 汇总里的 requests` 时，该小时的缺额才有解释。
    """
    rows = conn.execute(
        f"SELECT (ts / 3600) * 3600 AS hour_utc, COUNT(*) "
        f"FROM usage_events WHERE {where} GROUP BY hour_utc", params).fetchall()
    return {int(row[0]): int(row[1]) for row in rows}


def partial_hours(conn, hours: tuple[int, int] | None,
                  doomed: dict[int, int] | None = None) -> list[int]:
    """区间内「明细不能覆盖整小时」的小时（升序），即汇总已不可信的小时。

    口径（两张汇总表取更大的 requests，与 `sync_hourly` 同口径）：
    `现存明细 + 本次删除 < 汇总里的 requests` → 该小时还有明细在本脚本之外
    消失了（保留期裁剪、或旧版秒级切点的部分删除），重算只能用剩下的一半
    REPLACE 出残缺值，必须跳过。相等即「缺额全部由本次删除解释」，可安全重算。

    无明细的小时不算：那是纯孤儿行，归 `sync_hourly` 的区间孤儿清理。
    """
    if hours is None:
        return []
    doomed = doomed or {}
    recorded: dict[int, int] = {}
    for table in _HOUR_TABLES:
        for hour, total in conn.execute(
                f"SELECT hour_utc, SUM(requests) FROM {table} "
                f"WHERE hour_utc BETWEEN ? AND ? GROUP BY hour_utc", hours):
            recorded[int(hour)] = max(recorded.get(int(hour), 0), int(total))
    live = {int(hour): int(count) for hour, count in conn.execute(
        "SELECT (ts / 3600) * 3600 AS hour_utc, COUNT(*) FROM usage_events "
        "WHERE ts >= ? AND ts < ? GROUP BY hour_utc",
        (hours[0], hours[1] + 3600))}
    partial = []
    for hour in sorted(set(recorded) | set(live)):
        if live.get(hour, 0) == 0:
            continue
        if live[hour] + doomed.get(hour, 0) < recorded.get(hour, 0):
            partial.append(hour)
    return partial


def sync_hourly_guarded(conn, hours: tuple[int, int] | None,
                        doomed: dict[int, int] | None = None) -> list[int]:
    """重算前先校验受影响小时，返回被跳过的小时（升序）。

    明细不能覆盖整小时的区间**不重算也不清孤儿**：重算会用剩下的明细 REPLACE
    出残缺汇总（秒级切点部分删的老毛病），清孤儿又会把永久保留的汇总整行删掉。
    只打 warning 不动数据，让运维自己评估（日志同时列出被跳过的小时）。
    其余小时照旧全量重算 + 清本次区间的孤儿（`sync_hourly`）。
    """
    unsafe = partial_hours(conn, hours, doomed)
    if not unsafe:
        sync_hourly(conn, hours)
        return []
    for hour in unsafe:
        print(f"warning: {time.strftime('%Y-%m-%d %H', time.localtime(hour))} "
              f"的明细已不全（有明细在本脚本之外被删），"
              f"跳过该小时重算以免汇总被覆盖成残缺值")
    stamps = [time.strftime("%Y-%m-%d %H", time.localtime(hour)) for hour in unsafe]
    print(f"跳过的 {len(unsafe)} 个小时: " + ", ".join(stamps))
    skipped = set(unsafe)
    safe = [hour for hour in range(hours[0], hours[1] + 1, 3600)
            if hour not in skipped]
    if safe:
        sync_hourly(conn, (safe[0], safe[-1]))
    return unsafe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理失败明细（失败归因数据源）")
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--provider", help="只删该渠道的失败明细")
    parser.add_argument("--error-type", dest="error_type",
                        help="只删该错误类型的失败明细")
    parser.add_argument("--days", type=int,
                        help="只删最近 N 天的失败明细；切点按整点向上对齐、"
                             "按整天删除（不切分任何小时）")
    parser.add_argument("--all", action="store_true",
                        help="删除全部失败明细（必须再叠加 --yes）")
    parser.add_argument("--yes", action="store_true",
                        help="确认执行 --all（没有它只预览/拒绝）")
    parser.add_argument("--apply", action="store_true", help="实际删除（默认只预览）")
    args = parser.parse_args(argv)

    if not (args.all or args.provider or args.error_type or args.days):
        parser.error("必须给出 --provider / --error-type / --days / --all 之一")
    if args.days is not None and args.days <= 0:
        parser.error("--days 必须为正整数")
    if args.all and (args.provider or args.error_type or args.days):
        # --all 写着「无条件删全部」，叠加收窄条件会静默只删一部分
        parser.error("--all 不能与 --provider / --error-type / --days 叠加")
    if args.all and args.apply and not args.yes:
        parser.error("--all --apply 需要 --yes 二次确认")

    from src.config import load_settings

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")

    # 预览只读：mode=ro URI，不建 WAL/SHM、不 chmod、不写库，快照文件校验和不变。
    database = Database(db_path, read_only=not args.apply)
    conn = database.connect()
    groups = failure_groups(conn, provider=args.provider,
                            error_type=args.error_type, days=args.days)
    print(f"目标库: {db_path}")
    if not groups:
        # 空结果不是「无需清理」的结论：本机空库/仅 log_events 的备份只是基线证据。
        print("各分组 0 行：usage_events 中没有 ok=0 的失败明细")
        print("注意：本机空库不能作为「无需清理」的依据；"
              "请先用 scripts/backup_db.py 取生产一致性快照，再用 --db <快照> 预览")
        return 0
    for provider, model, error_type, count, first_ts, last_ts in groups:
        first = time.strftime("%Y-%m-%d %H:%M", time.localtime(first_ts))
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(last_ts))
        print(f"  {provider:<14} {model:<24} {error_type or '(未上报)':<22} "
              f"x{count:<4} {first} ~ {last}")
    total = sum(group[3] for group in groups)
    print(f"共 {total} 条失败明细（{len(groups)} 组）")

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return 0

    target = backup(db_path)
    # 先取区间再删：删完就查不出自己动过哪些小时了
    where, params = _filters(provider=args.provider, error_type=args.error_type,
                             days=args.days, now=None)
    hours = hour_range(conn, where, params)
    doomed = doomed_hours(conn, where, params)
    deleted = delete_groups(conn, provider=args.provider,
                            error_type=args.error_type, days=args.days)
    sync_hourly_guarded(conn, hours, doomed)
    conn.commit()
    print(f"已删除 {deleted} 条明细，小时汇总已同步（备份: {target}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
