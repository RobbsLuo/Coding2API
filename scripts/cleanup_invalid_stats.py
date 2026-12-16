#!/usr/bin/env python3
"""清理跨上游白打产生的 invalid_request 统计记录。

背景：executor 旧版对扁平模型名（不带 @provider）会让双上游都真实打一次
请求；请求独有模型时非归属上游会拒绝，留下 ok=0 / error_type=invalid_request
的脏明细（上游侧留请求记录、统计多一条无效行）。

判定（保守）：一组 (provider, model) 的 invalid_request 明细，仅当
  - 该上游对该模型（按小写归一）从无成功记录，且
  - 另一上游对该模型有成功记录
时认定为白打，整组删除。两边都没成功过的模型名（如手滑输错的请求）保留；
本上游有成功记录的（偶发拒绝）保留；非 invalid_request 的错误保留。

兜底（COD-144）：内容安全拒绝的归因在 `access_freezes`，脚本看不见它，故只要
该组 [最早 ts - FREEZE_WINDOW_SECONDS, 最晚 ts + FREEZE_WINDOW_SECONDS] 内
有同 provider 的冻结命中，就**整组保留**——内容拒绝与参数写错的 invalid_request
在明细里同形，宁可少删也不清除申诉凭证。`content_rejected` 本身不在清理范围。

汇总同步（`scripts._common.sync_hourly_guarded`）：`usage_hourly` 与
`usage_hourly_dim` 都由明细重算
（`StatsCollector.rollup_hourly` 幂等），删除后再清掉**本次删除覆盖的小时**里
不再有明细对应的孤儿行（两张表同口径），保证明细与汇总严格一致。只清这些
小时：小时汇总永久保留，超出保留期的明细已被 `purge_expired` 删掉，无条件清
孤儿会把历史汇总一起删掉。重算前的兜底校验与 `purge_failure_stats.py` 同一
口径（`_common.partial_hours`）：区间内「现存明细 + 本次删除 < 汇总 requests」
的小时明细已在本脚本之外被部分删掉，该小时整行快照后原样还原、打印 warning，
并写进审计 `detail.skipped_hours`——不再把汇总改写成残缺值。

用法：
    python3 scripts/cleanup_invalid_stats.py                 # 预览，不写库
    python3 scripts/cleanup_invalid_stats.py --apply         # 备份后删除
    python3 scripts/cleanup_invalid_stats.py --db PATH ...   # 指定数据库

结论三态与退出码（三个清理脚本共用，见 `scripts/_common.py`）：
    empty_dataset  无数据·无法判定  exit 3   三表（usage_events / usage_hourly /
                                            usage_hourly_dim）全空
    no_matches     有数据·无需清理  exit 0   有数据，但无白打组
    matches        有待清理行      exit 4   有数据且有白打组（预览与执行均如此）
每次运行先做只读取证：打印所连库绝对路径、文件大小、mtime 与三表行数，再给
结论行；空库与无匹配路径一律不写 `audit_events`。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._common import (  # noqa: E402
    HOUR_TABLES,
    audit_detail,
    backup,
    conclusion_state,
    doomed_groups,
    empty_dataset_note,
    evidence,
    insert_audit_event,
    iso_hours,
    partial_hours,
    print_conclusion,
    sync_hourly_guarded,
    ts_window,
    validate_state,
)
from src.audit.actions import ACTION_STATS_CLEANUP_INVALID  # noqa: E402
from src.db.conn import Database  # noqa: E402

#: 内容拒绝兜底窗口（秒）：usage 行与 `access_freezes` 命中是同一段代码先后写入，
#: 只差毫秒级顺序；按整组 usage 的 [最早 ts - Δ, 最晚 ts + Δ] 判定「这组尝试期间
#: 该渠道确实命中过内容拒绝」，命中就整组保留。取 60 秒足够覆盖写入顺序与同请求
#: 重试，又不至于把几小时后的无关命中当成保护。
FREEZE_WINDOW_SECONDS = 60


def _freeze_protected(conn, provider: str, low: int, high: int) -> bool:
    """该组 [low, high] 窗口内是否有同 provider 的冻结命中。

    下推成 EXISTS 点查（走 `idx_access_freezes_provider_frozen_at`）：冻结行只增
    不删，全表载进内存再逐组线性扫描会随表增长越来越慢。
    """
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM access_freezes"
        " WHERE provider = ? AND frozen_at BETWEEN ? AND ?)",
        (provider, low - FREEZE_WINDOW_SECONDS,
         high + FREEZE_WINDOW_SECONDS)).fetchone()[0] == 1


def stale_groups(conn) -> list[tuple[str, str, int, int, int]]:
    """白打组列表：(provider, model 原样, 待删条数, 最早 ts, 最晚 ts)。"""
    success: dict[tuple[str, str], int] = {}
    for provider, model, count in conn.execute(
            "SELECT provider, LOWER(model), COUNT(*) FROM usage_events "
            "WHERE ok = 1 GROUP BY provider, LOWER(model)"):
        success[(provider, model)] = count
    stale: list[tuple[str, str, int, int, int]] = []
    for provider, model, count, low, high in conn.execute(
            "SELECT provider, model, COUNT(*), MIN(ts), MAX(ts) FROM usage_events "
            "WHERE ok = 0 AND error_type = 'invalid_request' "
            "GROUP BY provider, model"):
        if success.get((provider, model.lower()), 0) == 0 and any(
                ok_count for (pid, lower), ok_count in success.items()
                if pid != provider and lower == model.lower()) and not _freeze_protected(
                conn, provider, int(low), int(high)):
            stale.append((provider, model, count, low, high))
    return stale


def delete_stale(conn, stale: list[tuple[str, str, int, int, int]]) -> int:
    """删除白打明细，返回总条数。"""
    total = 0
    for provider, model, _count, _low, _high in stale:
        cursor = conn.execute(
            "DELETE FROM usage_events WHERE provider = ? AND model = ? "
            "AND ok = 0 AND error_type = 'invalid_request'", (provider, model))
        total += cursor.rowcount
    return total


def _deleted_hours(stale: list[tuple[str, str, int, int, int]]) -> tuple[int, int]:
    """待删白打行覆盖的小时区间（整点对齐）；只让这些小时参与孤儿清理。"""
    return (min(group[3] for group in stale) // 3600 * 3600,
            max(group[4] for group in stale) // 3600 * 3600)


def _doomed_groups(conn, stale: list[tuple[str, str, int, int, int]],
                   table: str) -> dict[tuple, int]:
    """本次待删白打行按 rollup 的「小时 + 冲突键」分组统计 requests。"""
    merged: dict[tuple, int] = {}
    for provider, model, _count, _low, _high in stale:
        groups = doomed_groups(
            conn,
            "ok = 0 AND error_type = 'invalid_request' AND provider = ? AND model = ?",
            [provider, model], table)
        for key, requests in groups.items():
            merged[key] = merged.get(key, 0) + requests
    return merged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理跨上游白打的 invalid_request 统计",
        # 执行顺序写进 --help：运维现场先取快照、再只读预览，禁止直连生产库。
        epilog=(
            "执行顺序（先取快照，再只读预览；禁止直连生产库预览或删除）：\n"
            "  1. 取生产一致性快照：uv run python scripts/backup_db.py\n"
            "  2. 只用快照只读列出无效统计行：--db <快照>（默认只预览，不删除）\n"
            "  3. 人工确认后，才在快照副本上加 --apply 执行。\n"
            "结论三态与退出码：empty_dataset exit 3 / no_matches exit 0 /\n"
            "matches exit 4（预览与 --apply 均如此）；invalid_arg exit 2 由 --state 校验触发。\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--apply", action="store_true",
                        help="实际删除（默认只预览）")
    parser.add_argument("--state",
                        help="仅用于 CI/巡检自检结论态映射（四脚本同口径，含 invalid_arg），"
                             "不参与数据筛选，也不触发开库")
    args = parser.parse_args(argv)
    if args.state is not None:
        state_code = validate_state(args.state)
        if state_code is not None:
            return state_code

    from src.config import load_settings

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")

    # 预览走 SQLite mode=ro：不建库、不改权限/mtime、不落备份。
    database = Database(db_path, read_only=not args.apply)
    conn = database.connect()
    # 先取证再看命中：空库与「已清干净」必须能被一句话分开。
    counts = evidence(conn, db_path)
    stale = stale_groups(conn)
    if not stale:
        print("没有命中白打判定（本上游对该模型无成功、另一上游有成功）的明细")
        return print_conclusion(
            conclusion_state(counts, matched=False),
            empty_dataset_note(conn, counts),
        )
    exit_code = print_conclusion(conclusion_state(counts, matched=True))
    for provider, model, count, _low, _high in sorted(stale):
        print(f"  {provider:<10} {model:<24} x{count}")
    total = sum(group[2] for group in stale)
    print(f"共 {total} 条白打明细（{len(stale)} 组）")

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return exit_code

    target = backup(db_path)
    hours = _deleted_hours(stale)
    # 本次删除掉的请求数（按 rollup 的「小时 + 冲突键」分组）：`partial_hours`
    # 用它把「本脚本删的」与「别处早删残的」分开，缺额才有解释。
    doomed = {table: _doomed_groups(conn, stale, table) for table in HOUR_TABLES}
    delete_stale(conn, stale)
    # 审计必须在汇总同步之前写：rollup 走 `DbAdapter.transaction`，退出时会
    # commit，之后再插审计就落在删除事务之外——审计写失败将无法回滚删除。
    skipped = partial_hours(conn, hours, doomed)
    insert_audit_event(
        conn, script="cleanup_invalid_stats", action=ACTION_STATS_CLEANUP_INVALID,
        detail=audit_detail(
            script="cleanup_invalid_stats", db_path=db_path, backup_path=target,
            now=int(time.time()), deleted=total,
            # 判定无 CLI 参数，过滤条件是「白打」规则本身：删掉的组清单即证据。
            filter={"rule": "invalid_request 且本上游对该模型无成功、"
                            "另一上游有成功，且窗口内无冻结命中",
                    "groups": [[p, m] for p, m, _n, _low, _high in sorted(stale)]},
            groups=[{"key": [p, m], "deleted": n}
                    for p, m, n, _low, _high in sorted(stale)],
            # 白打判定没有时间筛选：下界取命中行自己覆盖的最早整点小时。
            window=ts_window(days=None, since=hours[0],
                             first_ts=min(group[3] for group in stale),
                             last_ts=max(group[4] for group in stale)),
            # 区间内明细已不全的小时：汇总保持删除前的值，留痕。
            skipped_hours=iso_hours(skipped)))
    sync_hourly_guarded(conn, hours, doomed, skipped)
    conn.commit()
    print(f"已删除 {total} 条明细，小时汇总已同步（备份: {target}；审计已写入）")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
