#!/usr/bin/env python3
"""按明细一次性重算历史小时汇总（`usage_hourly`），补齐/修正历史分组数据。

背景：统计页的**按渠道 / 按模型 / 按用户**三个分组维度都读 `usage_hourly`
（永久保留），逐请求明细只留保留期。汇总缺失或过时刻意「重算一次历史」时，
分组数据就会偏小——例如老库升级前落库的明细没被 rollup 覆盖，或补明细
（成本 / credit 回填）后忘了重算汇总。**明细一旦被清理就不可逆**，所以本脚本
的价值在于「趁明细还在，赶紧补」。

行为：
  - **默认预览**：报告明细与汇总的缺口（缺行 / 数值不符）与两侧时间跨度，
    并提示「明细已过期、无法还原」的区间；不写库；
  - `--apply`：先自动备份主库文件，再全量重算（`rollup_hourly` 整行 REPLACE
    语义、幂等，重复执行无副作用）；
  - 重算是**全量**的：诊断只回答「有没有行需要重建」，credit / cost 等列一律
    按当前明细重算，不做增量。

注意：早于明细保留期（`RETENTION_DAYS`，默认 45 天）且汇总也没有的小时**无法还原**——明细已删。
这类缺口本脚本如实报告，不猜数。

用法：
    python3 scripts/rollup_hourly.py                  # 预览，不写库
    python3 scripts/rollup_hourly.py --apply          # 备份后写库
    python3 scripts/rollup_hourly.py --db PATH        # 指定数据库
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._common import backup  # noqa: E402
from src.config import Settings, load_settings  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.db.repo import RuntimeSettingsRepository  # noqa: E402
from src.runtime_settings import load_runtime_settings  # noqa: E402
from src.stats.backfill import pending_hourly  # noqa: E402
from src.stats.collector import StatsCollector  # noqa: E402


def _stamp(value: int | None) -> str:
    """epoch 秒 → 可读时间；None 显示为 —。"""
    if value is None:
        return "—"
    return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%d %H:%M")


def _span_text(span: tuple[int, int] | None) -> str:
    return "—" if span is None else f"{_stamp(span[0])} ~ {_stamp(span[1])}"


def effective_retention_days(database: Database, override: int | None = None) -> int:
    """孤儿计数的下界：显式 `--retention-days` > 运行时热更值 > env 默认。

    与清理任务（`RetentionTask` → `purge_expired`）同口径：管理台把保留期改成
    7 天而脚本仍按 45 天算，会把已永久化的历史误报成脏汇总。`--db` 显式指定时
    可能不在有 `.env` 的环境里跑，`load_settings()` 失败就退回默认值，不让脚本
    因为一个非必填配置整体失败。
    """
    if override is not None:
        return override
    try:
        base = load_settings()
    except Exception:  # noqa: BLE001 - 脚本容错：拿不到 env 就用默认值
        base = Settings(_env_file=None, app_secret="rollup-hourly-script")
    return int(load_runtime_settings(
        base, RuntimeSettingsRepository(database)).retention_days)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按明细重算历史小时汇总（补齐分组统计）")
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--apply", action="store_true", help="实际写库（默认只预览）")
    parser.add_argument("--retention-days", type=int, default=None,
                        help="明细保留期（天），孤儿行只统计保留期内的小时"
                             "（默认读配置 RETENTION_DAYS）")
    args = parser.parse_args(argv)

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")

    database = Database(db_path)
    retention_days = effective_retention_days(database, args.retention_days)
    conn = database.connect()
    report = pending_hourly(conn, retention_days=retention_days)
    print(f"明细 {report['events']} 条，时间 {_span_text(report['events_span'])}")
    print(f"汇总 {report['hourly']} 行 / 全维度 {report['hourly_dim']} 行，"
          f"时间 {_span_text(report['hourly_span'])}")
    # 孤儿（汇总有、明细已无）与缺口分开报：`--apply` 是整行 REPLACE、不删行，
    # 重算消不掉它们，误导成「重算即修好」比不报更糟。
    print(f"孤儿行（汇总有、明细已无，仅统计 {retention_days} 天保留期内）："
          f"小时汇总 {report['hourly_orphans']} 行，"
          f"全维度汇总 {report['dim_orphans']} 行")
    gaps = report["missing"] + report["mismatched"] + report["dim_gaps"]
    if gaps == 0:
        print("小时汇总与明细一致，无需重算")
        if report["hourly_orphans"] or report["dim_orphans"]:
            print("（上面的孤儿行不会被 --apply 清理：重算只整行 REPLACE，不删行）")
        return 0
    print(f"待重算：缺汇总行 {report['missing']} 个分组键，"
          f"数值不符 {report['mismatched']} 个，全维度缺口 {report['dim_gaps']} 行")
    for hour, username, provider, model, requests, missing in report["samples"]:
        kind = "缺汇总行" if missing else "数值不符"
        print(f"  {_stamp(hour)}  {username:<12} {provider:<12} {model:<24} "
              f"{requests:>6} 条（{kind}）")

    events_span, hourly_span = report["events_span"], report["hourly_span"]
    if events_span and hourly_span and hourly_span[0] > events_span[0]:
        # 明细起点早于汇总起点：这段既没汇总、也可能已过保留期被清理
        print(f"⚠️  汇总起点（{_stamp(hourly_span[0])}）晚于明细起点"
              f"（{_stamp(events_span[0])}）：这段明细可能已被清理，无法还原")

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return 0

    target = backup(db_path)
    rolled = StatsCollector(database).rollup_hourly()
    print(f"已重算 {rolled} 行小时汇总（备份: {target}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())