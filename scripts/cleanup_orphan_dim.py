#!/usr/bin/env python3
"""清理 `usage_hourly_dim` 里的孤儿失败分组（一次性，幂等）。

背景：删明细（`purge_failure_stats.py` / 旧版 `cleanup_invalid_stats.py`）只
重算小时汇总，**不删**「汇总记了失败、明细里已无 ok=0 行」的分组。这些分组
落在明细保留期内的小时里，而 `StatsCollector.rollup_hourly` 只 upsert 有明细
对应的行，永远覆盖不到 → 「失败趋势」（读 `usage_hourly_dim`）长期显示不存在
的失败，与「失败归因」（读明细）对不上。

判定（保守）：分组 `(hour_utc, username, provider, model, error_type)` 同时满足
  - `hour_utc >= 明细最老小时`（`usage_events` 的 `MIN(ts)` 向下取整到整点）。
    明细按**整小时**裁剪（`purge_expired`），故这些小时的明细是完整的；更早的
    小时明细已过期 = 永久历史，无法判定，一行不动；
  - `SUM(requests - ok_count) > 0`（汇总记过失败）；
  - 同小时同维度明细里没有 `ok = 0` 且 `COALESCE(error_type, '')` 相同的行；
时判为孤儿失败分组。`error_type = ''` 的桶一并检查：那是「失败但未上报类型」
（与「失败趋势」把 `''`/NULL 显示成失败同口径），否则差值归不了零。

修正：受影响 `(hour_utc, username, provider, model)` 的汇总行**整体删掉**，
再由明细全量重算（`scripts._common.sync_hourly_guarded` → `rollup_hourly` 幂等整行
覆盖）。汇总的正确性只能来自明细：孤儿的 `requests` / `ok_count` 同样是删明细
前的旧值，留着只会继续虚高；小时汇总比明细多出来的量只能靠明细重算消掉。

用法：
    python3 scripts/cleanup_orphan_dim.py                 # 预览，不写库
    python3 scripts/cleanup_orphan_dim.py --apply         # 备份后清理
    python3 scripts/cleanup_orphan_dim.py --db PATH ...

结论三态与退出码（三个清理脚本共用，见 `scripts/_common.py`）：
    empty_dataset  无数据·无法判定  exit 3   三表（usage_events / usage_hourly /
                                            usage_hourly_dim）全空，明细为空时
                                            孤儿无从判定
    no_matches     有数据·无需清理  exit 0   有数据，但无孤儿失败分组
    matches        有待清理行      exit 4   有数据且有孤儿失败分组（预览与执行均如此）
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
    audit_detail,
    backup,
    conclusion_state,
    evidence,
    insert_audit_event,
    iso_hours,
    partial_hours,
    print_conclusion,
    sync_hourly_guarded,
    ts_window,
    validate_state,
)
from src.audit.actions import ACTION_STATS_CLEANUP_ORPHAN_DIM  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.db.migrate import apply_schema  # noqa: E402

#: 孤儿分组：`(hour_utc, username, provider, model, error_type, 失败数)`。
Group = tuple[int, str, str, str, str, int]

#: 已知测试/压测模型白名单（**精确匹配**，不做模糊匹配）：历史联调/压测写进生产
#: 库的假模型（如 `does-not-exist`）。只删 model 精确等于白名单之一的行，避免误删
#: 真实业务模型与正常失败归因；`glm-latest` 是真实渠道模型（kilo 成功行），刻意
#: 不进白名单、保留其统计；后续压测/联调请用独立库或独立 Key（见 --help）。
TEST_MODEL_NAMES: tuple[str, ...] = ("does-not-exist",)


def oldest_detail_hour(conn) -> int | None:
    """明细最老小时（向下取整到整点）；没有明细返回 None。

    这是清理区间的下界：更早的小时明细已被保留期裁剪，汇总与明细的差额无法
    判定是「孤儿」还是「正常的永久历史」，一律不动。
    """
    row = conn.execute("SELECT MIN(ts) FROM usage_events").fetchone()
    if row[0] is None:
        return None
    return (int(row[0]) // 3600) * 3600


def orphan_groups(conn, *, oldest: int | None = None) -> list[Group]:
    """孤儿失败分组（按小时、维度排序）；`oldest` 缺省取明细最老小时。

    没有明细（`oldest` 为 None）时返回空：无从判定，全部保留。
    """
    if oldest is None:
        oldest = oldest_detail_hour(conn)
    if oldest is None:
        return []
    rows = conn.execute(
        """
        SELECT d.hour_utc, d.username, d.provider, d.model, d.error_type,
               SUM(d.requests - d.ok_count) AS failures
        FROM usage_hourly_dim d
        WHERE d.hour_utc >= ?
          AND d.requests > d.ok_count
          AND NOT EXISTS (
              SELECT 1 FROM usage_events e
              WHERE e.ok = 0
                AND (e.ts / 3600) * 3600 = d.hour_utc
                AND e.username = d.username
                AND e.provider = d.provider
                AND e.model = d.model
                AND COALESCE(e.error_type, '') = d.error_type)
        GROUP BY d.hour_utc, d.username, d.provider, d.model, d.error_type
        HAVING SUM(d.requests - d.ok_count) > 0
        ORDER BY d.hour_utc, d.username, d.provider, d.model, d.error_type
        """, (oldest,)).fetchall()
    return [(int(row[0]), row[1], row[2], row[3], row[4], int(row[5]))
            for row in rows]


def affected_keys(groups: list[Group]) -> list[tuple[int, str, str, str]]:
    """受影响的 `(hour_utc, username, provider, model)`，去重排序。"""
    return sorted({group[:4] for group in groups})


def delete_dim_groups(conn, groups: list[Group]) -> int:
    """删掉受影响 `(hour, 人, 渠道, 模型)` 的全部汇总行，返回删除行数。

    按整组删而不是逐条删孤儿行：这两张汇总表的整行值只有从明细重算才可信，
    调用方随后必须 `sync_hourly_guarded`（明细覆盖到的小时会立刻重建）。
    """
    total = 0
    for hour, username, provider, model in affected_keys(groups):
        total += conn.execute(
            "DELETE FROM usage_hourly_dim WHERE hour_utc = ? AND username = ?"
            " AND provider = ? AND model = ?",
            (hour, username, provider, model)).rowcount
    return total


def test_model_rows(conn) -> list[Group]:
    """白名单测试模型在 `usage_hourly_dim` 里的分组（精确匹配，按小时/维度排序）。

    不受 `oldest` 与孤儿判定限制：测试模型行无论明细是否还在都要清掉；
    失败数沿用孤儿分组同口径（`requests - ok_count`）。
    """
    marks = ", ".join("?" * len(TEST_MODEL_NAMES))
    rows = conn.execute(
        f"""
        SELECT hour_utc, username, provider, model, error_type,
               SUM(requests - ok_count) AS failures
        FROM usage_hourly_dim
        WHERE model IN ({marks})
        GROUP BY hour_utc, username, provider, model, error_type
        ORDER BY hour_utc, username, provider, model, error_type
        """, TEST_MODEL_NAMES).fetchall()
    return [(int(row[0]), row[1], row[2], row[3], row[4], int(row[5]))
            for row in rows]


def delete_test_model_rows(conn) -> tuple[int, int]:
    """删掉白名单测试模型在明细与两张小时汇总里的全部行。

    返回 `(汇总行数, 三表总行数)`。三张表一起删：只删汇总会在重算时被明细
    重新写回；只删明细会留下汇总虚高。其他模型的行一行不动。
    """
    marks = ", ".join("?" * len(TEST_MODEL_NAMES))
    summary = 0
    total = 0
    for table in ("usage_hourly_dim", "usage_hourly", "usage_events"):
        removed = conn.execute(
            f"DELETE FROM {table} WHERE model IN ({marks})",
            TEST_MODEL_NAMES).rowcount
        total += removed
        if table != "usage_events":
            summary += removed
    return summary, total


def failure_totals(conn, *, oldest: int | None) -> tuple[int, int]:
    """`(汇总失败合计, 明细失败合计)`，都限定在 `oldest` 之后；用来核对差值。"""
    if oldest is None:
        return 0, 0
    dim = conn.execute(
        "SELECT COALESCE(SUM(requests - ok_count), 0) FROM usage_hourly_dim"
        " WHERE hour_utc >= ?", (oldest,)).fetchone()[0]
    events = conn.execute(
        "SELECT COUNT(*) FROM usage_events WHERE ok = 0 AND ts >= ?",
        (oldest,)).fetchone()[0]
    return int(dim), int(events)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理 usage_hourly_dim 里的孤儿失败分组（汇总有失败、明细已无 ok=0 行）",
        # 执行顺序写进 --help：运维现场先取快照、再只读预览，禁止直连生产库。
        epilog=(
            "执行顺序（先取快照，再只读预览；禁止直连生产库预览或删除）：\n"
            "  1. 取生产一致性快照：uv run python scripts/backup_db.py\n"
            "  2. 只用快照只读列出孤儿失败分组：--db <快照>（默认只预览，不清理）\n"
            "  3. 人工确认后，才在快照副本上加 --apply 执行（删汇总并由明细重算）。\n"
            "除孤儿失败分组外，还会清理模型名精确命中白名单的测试行："
            f"{', '.join(TEST_MODEL_NAMES)}（不做模糊匹配，不动其他模型）。\n"
            "真实渠道模型如 glm-latest（kilo 成功行）不在白名单，统计保留。\n"
            "压测/联调请使用独立库或独立 Key，避免把测试流量写进生产库、\n"
            "污染失败归因面板。\n"
            "结论三态与退出码见模块 docstring（empty_dataset exit 3 /\n"
            "no_matches exit 0 / matches exit 4；invalid_arg exit 2 由 --state 校验触发）。\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--apply", action="store_true",
                        help="实际清理（默认只预览，先备份再删）")
    parser.add_argument("--dry-run", action="store_true",
                        help="显式预览（与默认行为一致；列出候选与计数、不写库）")
    parser.add_argument("--state",
                        help="仅用于 CI/巡检自检结论态映射（四脚本同口径，含 invalid_arg），"
                             "不参与数据筛选，也不触发开库")
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 不能同时使用")
    if args.state is not None:
        state_code = validate_state(args.state)
        if state_code is not None:
            return state_code

    from src.config import load_settings

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")

    # 预览走 SQLite mode=ro：不建库、不改权限/mtime、不落备份（COD-169）。
    database = Database(db_path, read_only=not args.apply)
    conn = database.connect()
    # 先取证再看命中：「明细为空」与「汇总干净」必须能被一句话分开。
    counts = evidence(conn, db_path)
    oldest = oldest_detail_hour(conn)
    groups = orphan_groups(conn, oldest=oldest)
    test_groups = test_model_rows(conn)
    dim_total, event_total = failure_totals(conn, oldest=oldest)
    if oldest is None and not test_groups:
        print("明细为空（可能已全部过期），孤儿无从判定，未做任何处理")
        return print_conclusion(
            conclusion_state(counts, matched=False),
            "明细为空时孤儿无法判定：三表全空请先取生产一致性快照；"
            "明细已全部过期则属历史数据，一行未动",
        )
    if oldest is not None:
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(oldest))
        print(f"清理区间：{since} 起（明细最老小时）至当前")
    else:
        print("明细为空：仅按测试模型白名单清理，孤儿不做判定")
    for hour, username, provider, model, error_type, failures in groups:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(hour))
        print(f"  {stamp} {username:<12} {provider:<14} {model:<24} "
              f"{error_type or '(未上报)':<22} x{failures}")
    total = sum(group[5] for group in groups)
    print(f"共 {total} 条孤儿失败数（{len(groups)} 组，"
          f"{len(affected_keys(groups))} 个 (小时,人,渠道,模型) 行）")
    if test_groups:
        print(f"测试模型白名单 {', '.join(TEST_MODEL_NAMES)} 命中 "
              f"{len(test_groups)} 组（{len(affected_keys(test_groups))} 个"
              f" (小时,人,渠道,模型) 行）：")
        for hour, username, provider, model, error_type, failures in test_groups:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(hour))
            print(f"  [测试模型] {stamp} {username:<12} {provider:<14} "
                  f"{model:<24} {error_type or '(未上报)':<22} x{failures}")
    print(f"清理前：汇总失败合计 {dim_total}，明细 ok=0 合计 {event_total}，"
          f"差 {dim_total - event_total}")
    if not groups and not test_groups:
        return print_conclusion(conclusion_state(counts, matched=False))
    exit_code = print_conclusion(conclusion_state(counts, matched=True))

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return exit_code

    target = backup(db_path)
    # 生产快照可能落后于当前代码（如 COD-335 前的 v54 库缺 tool_type/tool_calls/
    # tool_ok_count），而重算 SQL 由当前 collector 生成、会引用这些列——不先迁移
    # 就在 `partial_hours`/`sync_hourly_guarded` 里 `no such column` 崩。备份已落盘，
    # 对副本幂等补列到当前 schema 后再清理；只加空列、不改任何明细与汇总取值。
    apply_schema(conn)
    all_groups = groups + test_groups
    first_ts = min(group[0] for group in all_groups)
    last_ts = max(group[0] for group in all_groups)
    hours = (groups[0][0], groups[-1][0]) if groups else (first_ts, last_ts)
    test_summary, test_deleted = (
        delete_test_model_rows(conn) if test_groups else (0, 0))
    deleted = delete_dim_groups(conn, groups) + test_summary
    # 本脚本删的是**汇总行**，明细一条没动，故没有「本次删除」的明细量可抵：
    # `doomed` 留空，区间内汇总 requests 多于现存明细的小时一律判为不全并跳过。
    # 只命中测试模型时不需要重算汇总（三张表里该模型的行已一起删掉）。
    skipped = partial_hours(conn, hours, None) if groups else []
    # 先审计后重算：汇总同步的 rollup 会在退出时 commit，审计写在它之后
    # 就落在删除事务之外，写审计失败时删除已无法回滚。
    insert_audit_event(
        conn, script="cleanup_orphan_dim", action=ACTION_STATS_CLEANUP_ORPHAN_DIM,
        detail=audit_detail(
            script="cleanup_orphan_dim", db_path=db_path, backup_path=target,
            now=int(time.time()), deleted=deleted,
            filter={"oldest_hour": oldest, "hours": list(hours),
                    "groups": [[hour, username, provider, model, error_type]
                               for hour, username, provider, model,
                               error_type, _failures in groups],
                    "test_model_names": list(TEST_MODEL_NAMES),
                    "test_model_groups": [
                        [hour, username, provider, model, error_type]
                        for hour, username, provider, model,
                        error_type, _failures in test_groups]},
            # 孤儿分组按整行删，故「各分组删除数」即该组的孤儿失败数（stdout 同值）。
            groups=[{"key": [hour, username, provider, model, error_type],
                     "deleted": failures}
                    for hour, username, provider, model, error_type, failures
                    in all_groups],
            # 清理区间下界是明细最老小时，不是 CLI 筛选；天数为 None。
            window=ts_window(days=None, since=oldest,
                             first_ts=first_ts, last_ts=last_ts),
            skipped_hours=iso_hours(skipped)))
    if groups:
        sync_hourly_guarded(conn, hours, None, skipped)
    conn.commit()
    dim_total, event_total = failure_totals(conn, oldest=oldest)
    print(f"已删除 {deleted} 条汇总行并按明细重算（备份: {target}；审计已写入）")
    if test_deleted:
        print(f"其中测试模型白名单行 {test_deleted} 条"
              f"（模型 {', '.join(TEST_MODEL_NAMES)}，明细与两张汇总一并删除）")
    print(f"清理后：汇总失败合计 {dim_total}，明细 ok=0 合计 {event_total}，"
          f"差 {dim_total - event_total}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
