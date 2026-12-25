#!/usr/bin/env python3
"""清理「该渠道从来没有这个模型」的负缓存行（`reason='blocked'`）。

背景：负缓存是 (凭证, 模型) 粒度的「该后端无此模型」，由上游明确拒绝触发
（CodeBuddy 11102 / officeAce 81004·81009 / CodeArts InferHub.002002009）。
它本该只落在**真正提供过该模型**的渠道上。

但 2026-10-26 实测到一批被污染的负缓存：`deepseek-v4.1-flash-1017` 只有
officeAce 的 `/v2/models` 挂着（26 个模型之一），探活判死后别名表丢了归属，
请求扇出到 codebuddy / codearts / codebuddy_intl，三家各回「无此模型」，
于是 8 条负缓存写在了**从没有该模型**的渠道上——它们锁的是「上游没有这个
模型」，可这些上游本来就没有，无从谈起，纯粹是噪声。

判定（保守）：一条 blocked 负缓存行，若该**渠道的模型目录里根本没有这个
模型**（按小写原名比对），则是扇出留下的噪声 → 可删。

为什么这条判据是安全的：
  * 负缓存的语义是「该后端无此模型」，前提是**该后端曾被问过这个模型**。
    目录里没有 → 从没被问过（或问的是别的名字）→ 这条缓存拦不到任何东西。
  * 反过来，目录里**有**这个模型的行一律保留：那是上游真的把它下架了
    （officeAce 的 81009），负缓存正是应有的避让。
  * 目录是**缓存快照**（`data/model_catalog.json`），可能过期。只用它做
    「该渠道确实不认识这个名字」的判据，不做「上游已恢复」的判据。

用法：
    python3 scripts/cleanup_stale_blocked.py              # 预览，不写库
    python3 scripts/cleanup_stale_blocked.py --apply      # 备份后删除
    python3 scripts/cleanup_stale_blocked.py --db PATH    # 指定数据库
    python3 scripts/cleanup_stale_blocked.py --all        # 连「目录里有」的
                                                          # 也删（不推荐）

结论三态与退出码（与另三个清理脚本同一口径，见 `scripts/_common.py`）：
    empty_dataset  无数据·无法判定  exit 3   负缓存表为空 / 无目录快照（无判据）
    no_matches     有数据·无需清理  exit 0   有负缓存，但无「该渠道目录里没有」的行
    matches        有待清理行      exit 4   有待删行（预览与执行均如此）
每次运行先做只读取证：打印所连库绝对路径、文件大小、mtime 与
`credential_model_cooldowns` 行数，再给结论行；空库与无匹配路径一律不写
`audit_events`。`--apply` 真删时与删除同一事务写一条 `stats.cleanup_stale_blocked`。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._common import (  # noqa: E402
    STATE_EMPTY,
    audit_detail,
    backup,
    conclusion_state,
    evidence,
    insert_audit_event,
    print_conclusion,
    ts_window,
    validate_state,
)
from src.audit.actions import ACTION_STATS_CLEANUP_STALE_BLOCKED  # noqa: E402

# 落盘目录快照里的字段名（见 `src/api/model_catalog.py` 的格式说明）。
_CATALOG_PROVIDERS = "providers"
_CATALOG_MODELS = "models"

#: 取证只看这张表：本脚本真删的就是它，三态口径与另三个脚本共用。
_EVIDENCE_TABLES = ("credential_model_cooldowns",)


def _catalog_models(data_dir: Path) -> dict[str, set[str]]:
    """落盘目录快照 → {渠道: {小写原名}}。

    快照损坏 / 不存在 → 空 dict（本脚本据此**什么也不删**：没有目录就没有
    「该渠道不认识这个名字」的判据）。读取失败绝不静默成「目录为空」——
    那会把所有负缓存都当成噪声删掉。
    """
    path = data_dir / "model_catalog.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    providers = payload.get(_CATALOG_PROVIDERS)
    if not isinstance(providers, dict):
        return {}
    tables: dict[str, set[str]] = {}
    for provider_id, record in providers.items():
        models = record.get(_CATALOG_MODELS) if isinstance(record, dict) else None
        if not isinstance(models, list):
            continue
        tables[provider_id] = {
            str(item.get("id", "")).lower()
            for item in models if isinstance(item, dict) and item.get("id")
        }
    return tables


def stale_rows(conn, tables: dict[str, set[str]],
               *, include_known: bool = False,
               now: int | None = None) -> list[tuple[str, str, str, int]]:
    """待删的负缓存行：(渠道, 模型, 凭证 id, 到期时刻)。

    `include_known=False`（默认）只返回「该渠道的目录里没有这个模型」的行。
    `include_known=True` 时连「目录里有」的也返回——那是管理员确认上游已恢复
    后的强制清理。`now` 是筛选下界（`cooling_until > now`），与审计里的
    `range.since` 同源；不给则取当前时刻。
    """
    rows = conn.execute(
        "SELECT cred.provider AS provider, c.model AS model, "
        "       c.credential_id AS credential_id, c.cooling_until AS cooling_until "
        "FROM credential_model_cooldowns c "
        "JOIN credentials cred ON cred.id = c.credential_id "
        "WHERE c.reason = 'blocked' AND c.cooling_until > ? "
        "ORDER BY cred.provider, c.model, c.credential_id",
        (now if now is not None else int(time.time()),),
    ).fetchall()
    stale: list[tuple[str, str, str, int]] = []
    for row in rows:
        provider, model, credential_id, cooling_until = row
        known = tables.get(provider)
        if known is None:
            # 该渠道的目录快照没有它 → 无从判断，保守保留
            continue
        if model.lower() in known and not include_known:
            continue
        stale.append((provider, model, credential_id, int(cooling_until)))
    return stale


def delete_rows(conn, stale: list[tuple[str, str, str, int]]) -> int:
    """删除待清理的负缓存行，返回删除条数。"""
    total = 0
    for _provider, model, credential_id, _until in stale:
        cursor = conn.execute(
            "DELETE FROM credential_model_cooldowns "
            "WHERE credential_id = ? AND model = ? AND reason = 'blocked'",
            (credential_id, model))
        total += cursor.rowcount
    return total


def effective_rows(conn, now: int) -> list:
    """仍在生效、但本脚本按设计**不清理**的模型冷却（`reason` 非 `blocked`）。

    这类行来自额度探测 / 限流等真实失败，`cooling_until > now` 即调度器仍在
    避让；它们不是「该渠道没有这个模型」的扇出噪声，删了会让调度器重新撞同一
    批失败，故只报告、不删除。反复出现时由运维人工确认对应凭证的额度探测失败
    原因（COD-343）。
    """
    return conn.execute(
        "SELECT credential_id, model, reason, cooling_until "
        "FROM credential_model_cooldowns "
        "WHERE reason != 'blocked' AND cooling_until > ? "
        "ORDER BY cooling_until DESC", (now,)).fetchall()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理「该渠道从来没有这个模型」的负缓存行",
        # 执行顺序写进 --help：运维现场先取快照、再只读预览，禁止直连生产库。
        epilog=(
            "执行顺序（先取快照，再只读预览；禁止直连生产库预览或删除）：\n"
            "  1. 取生产一致性快照：uv run python scripts/backup_db.py\n"
            "  2. 只用快照只读列出待删负缓存行：--db <快照>（默认只预览，不删除）\n"
            "  3. 人工确认后，才在快照副本上加 --apply 执行。\n"
            "结论三态与退出码见模块 docstring（empty_dataset exit 3 /\n"
            "no_matches exit 0 / matches exit 4；invalid_arg exit 2 由 --state 校验触发）。\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", help="SQLite 路径（默认 DATA_DIR/coding2api.sqlite3）")
    parser.add_argument("--data-dir", help="数据目录（默认取数据库所在目录）")
    parser.add_argument("--apply", action="store_true",
                        help="实际删除（默认只预览）")
    parser.add_argument("--all", action="store_true",
                        help="连「目录里登记过」的负缓存也删（上游已恢复时用）")
    parser.add_argument("--state",
                        help="仅用于 CI/巡检自检结论态映射（四脚本同口径，含 invalid_arg），"
                             "不参与数据筛选，也不触发开库")
    args = parser.parse_args(argv)
    if args.state is not None:
        state_code = validate_state(args.state)
        if state_code is not None:
            return state_code

    from src.config import load_settings
    from src.db.conn import Database

    db_path = Path(args.db) if args.db else Path(load_settings().db_path)
    if not db_path.is_file():
        parser.error(f"数据库不存在: {db_path}")
    data_dir = Path(args.data_dir) if args.data_dir else db_path.parent

    tables = _catalog_models(data_dir)
    now = int(time.time())
    # 预览走 SQLite mode=ro：不建库、不改权限/mtime、不落备份（COD-169）。
    database = Database(db_path, read_only=not args.apply)
    conn = database.connect()
    # 先取证再看命中：空库与「已清干净」必须能被一句话分开。
    counts = evidence(conn, db_path, tables=_EVIDENCE_TABLES)
    # 预览/执行时把「仍在生效、但不归本脚本清理」的模型冷却一并列出来：这类行
    # 来自额度探测 / 限流，是 Ops 判断「cooldown 是否反复触发、要不要人工查凭证」
    # 的直接依据；只报告，绝不删除（删了调度器会重新撞同一批失败，见 COD-343）。
    effective = effective_rows(conn, now)
    print(f"另有 {len(effective)} 条仍在生效的非 blocked 模型冷却"
          "（本脚本按设计不清理；若反复触发请人工确认对应凭证的额度探测失败原因）：")
    for row in effective:
        print(f"  {row['model']:<28} {row['credential_id']} "
              f"reason={row['reason']} 剩余 {max(0, row['cooling_until'] - now)}s")
    if not tables:
        print("没有可用的模型目录快照（缺 model_catalog.json 或读取失败）："
              "无判据，不删任何行")
        return print_conclusion(
            STATE_EMPTY,
            "没有目录快照就没有「该渠道不认识这个名字」的判据："
            "空库不能作为「已清理」的依据，请先取生产一致性快照再用 --db <快照> 复核",
        )

    stale = stale_rows(conn, tables, include_known=args.all, now=now)
    if not stale:
        print("没有命中「该渠道的模型目录里没有这个模型」判定的负缓存行")
        return print_conclusion(
            conclusion_state(counts, matched=False),
            "负缓存表为空时本机空库不能作为「已清理」的依据，"
            "请先取生产一致性快照再用 --db <快照> 复核",
        )
    exit_code = print_conclusion(conclusion_state(counts, matched=True))
    for provider, model, credential_id, until in stale:
        print(f"  {provider:<14} {model:<28} {credential_id} "
              f"到期 {until}")
    total = len(stale)
    scope = "全部" if args.all else "该渠道目录里没有的"
    print(f"共 {total} 条负缓存（{scope}）")

    if not args.apply:
        print("预览模式，未修改数据库；确认无误后加 --apply 执行")
        return exit_code

    target = backup(db_path)
    deleted = delete_rows(conn, stale)
    if deleted:
        # 删除与审计在调用方同一事务里提交：审计写失败不能留半条删除。
        insert_audit_event(
            conn, script="cleanup_stale_blocked",
            action=ACTION_STATS_CLEANUP_STALE_BLOCKED,
            now=now,
            detail=audit_detail(
                script="cleanup_stale_blocked", db_path=db_path,
                backup_path=target, now=now, deleted=deleted,
                filter={
                    "rule": "reason='blocked' 且该渠道的模型目录里没有这个模型"
                            + ("（--all：含目录里登记过的）" if args.all else ""),
                    "include_known": bool(args.all),
                },
                groups=[{"key": [provider, model, credential_id], "deleted": 1}
                        for provider, model, credential_id, _until in stale],
                # 本脚本没有时间筛选：下界是 `cooling_until > now` 的 now，
                # 命中行本身没有「时刻」列，不给伪造的 first_ts / last_ts。
                window=ts_window(days=None, since=now,
                                 first_ts=None, last_ts=None)),
        )
    conn.commit()
    print(f"已删除 {deleted} 条负缓存（备份: {target}"
          + ("；审计已写入）" if deleted else "；无行可删，未写审计）"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
