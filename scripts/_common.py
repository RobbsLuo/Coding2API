#!/usr/bin/env python3
"""scripts/ 下一次性运维脚本的共享基建。

此前每个脚本各自复制一份 `backup()`（6 份）与 `_DbAdapter`（4 份），副本已经
分叉：适配器的 `transaction()` 丢了 `Database` 的 `BEGIN IMMEDIATE`，写库前
不取写锁 → 读改写之间存在丢更新窗口。集中在这里，只有一份实现。

这些脚本不是包内模块，靠 `sys.path` 插入仓库根后被 `import scripts._common`
（隐式命名空间包）或测试的 `load_script` 加载。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


def backup(db_path: Path, *, keep: int = 5) -> Path:
    """写库前备份主库文件到同目录，失败即中止；返回备份路径。

    复用 `src.db.backup.backup_database`（`VACUUM INTO` 一致性快照 +
    `verify_database` 完整性校验 + 0600 + 按 `keep` 清理旧备份），不再在脚本
    侧维护第二套「快照 + 校验 + 权限 + 裁剪」实现。

    `keep` 默认 5（脚本是一次性运维工具，保留份数比服务里的 7 略少）；`keep <= 0`
    表示不清理。目录固定为 `db_path.parent`——脚本的备份曾与主库同目录，保留
    这个位置便于人工回滚。
    """
    from src.db.backup import backup_database

    target = backup_database(db_path, keep=keep, directory=db_path.parent)
    # 过渡清理：旧实现落的是 `<db>.bak-<stamp>`，新实现只裁 `{stem}-*.sqlite3`。
    # 不清的话历史备份会永久占盘（本机实测 data/ 1.3G）。
    _prune_legacy(db_path, keep=keep)
    return target


def _prune_legacy(db_path: Path, *, keep: int) -> None:
    """删掉旧命名（`.bak-*`）的超额备份；`keep <= 0` 不清理。

    sidecar（`-wal` / `-shm`）不归这里：它们由 SQLite 管理，算进份数会让
    `keep` 名义留 5 份、实际只留 3 份真备份。
    """
    if keep <= 0:
        return
    try:
        legacy = sorted(
            (path for path in db_path.parent.glob(f"{db_path.name}.bak-*")
             if not path.name.endswith(("-shm", "-wal"))),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in legacy[keep:]:
        try:
            stale.unlink()
        except OSError:
            continue


class DbAdapter:
    """把裸连接包装成 `Database` 的形态（回填 / rollup 只用 connect、transaction）。

    与 `Database.transaction()` 保持同一语义，尤其 `BEGIN IMMEDIATE`：脚本的
    读改写（如 `save_quota` 的 before/after）必须立即取写锁，否则两个写者会
    基于同一旧快照更新（丢更新）。此前 4 份副本都漏了这一步。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._depth = 0

    def connect(self) -> sqlite3.Connection:
        return self._conn

    @contextmanager
    def transaction(self):
        """嵌套只有最外层提交/回滚，与 `Database.transaction` 同语义。"""
        depth = self._depth
        if depth == 0 and not self._conn.in_transaction:
            self._conn.execute("BEGIN IMMEDIATE")
        self._depth = depth + 1
        try:
            yield self._conn
        except BaseException:
            if depth == 0:
                self._conn.rollback()
            raise
        finally:
            self._depth = depth
        if depth == 0:
            self._conn.commit()


def hour_range(conn, where: str, params: list[object]) -> tuple[int, int] | None:
    """`where` 命中行覆盖的小时区间（整点对齐、闭区间）；无行返回 None。

    删除失败明细前先取这个区间，`sync_hourly` 只在该区间清孤儿行：区间外的
    小时**本来就没有明细**（`purge_expired` 按保留期删明细，小时汇总永久保留），
    无条件清会把历史汇总一起删掉。
    """
    row = conn.execute(
        f"SELECT MIN(ts), MAX(ts) FROM usage_events WHERE {where}", params).fetchone()
    if row[0] is None:
        return None
    return (int(row[0]) // 3600) * 3600, (int(row[1]) // 3600) * 3600


def sync_hourly(conn, hours: tuple[int, int] | None) -> None:
    """全量重算两张小时汇总，并清掉 `hours` 区间内已无明细对应的孤儿行。

    `usage_hourly` 与 `usage_hourly_dim` 由同一条明细重算，删明细后**两张表**
    都必须清孤儿：只清窄表会留下「dim 表还有该分组失败行、明细已经没了」的
    不一致（凭证/Key 维度统计与失败趋势都读 dim 表）。

    `hours` 必须是**本次删除覆盖**的小时区间（见 `hour_range`）；None = 没有
    待删行，只重算不清孤儿。
    """
    from src.stats.collector import StatsCollector

    StatsCollector(DbAdapter(conn)).rollup_hourly()
    if hours is None:
        return
    conn.execute(
        "DELETE FROM usage_hourly WHERE hour_utc BETWEEN ? AND ? AND NOT EXISTS ("
        "  SELECT 1 FROM usage_events e"
        "  WHERE (e.ts / 3600) * 3600 = usage_hourly.hour_utc"
        "    AND e.username = usage_hourly.username"
        "    AND e.provider = usage_hourly.provider"
        "    AND e.model = usage_hourly.model)", hours)
    # dim 表多 3 个维度列，明细里的 NULL 在汇总表是 '' 哨兵（schema 注释），
    # 匹配时用 COALESCE 归一，否则 NULL 维度行的孤儿永远清不掉。
    conn.execute(
        "DELETE FROM usage_hourly_dim WHERE hour_utc BETWEEN ? AND ? AND NOT EXISTS ("
        "  SELECT 1 FROM usage_events e"
        "  WHERE (e.ts / 3600) * 3600 = usage_hourly_dim.hour_utc"
        "    AND e.username = usage_hourly_dim.username"
        "    AND e.provider = usage_hourly_dim.provider"
        "    AND e.model = usage_hourly_dim.model"
        "    AND COALESCE(e.credential_id, '') = usage_hourly_dim.credential_id"
        "    AND COALESCE(e.api_key_id, '') = usage_hourly_dim.api_key_id"
        "    AND COALESCE(e.error_type, '') = usage_hourly_dim.error_type)", hours)
