#!/usr/bin/env python3
"""scripts/ 下一次性运维脚本的共享基建。

此前每个脚本各自复制一份 `backup()`（6 份）与 `_DbAdapter`（4 份），副本已经
分叉：适配器的 `transaction()` 丢了 `Database` 的 `BEGIN IMMEDIATE`，写库前
不取写锁 → 读改写之间存在丢更新窗口。集中在这里，只有一份实现。

这些脚本不是包内模块，靠 `sys.path` 插入仓库根后被 `import scripts._common`
（隐式命名空间包）或测试的 `load_script` 加载。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

#: 脚本没有登录用户，审计的 actor 用固定前缀 + 脚本名，不伪造身份。
SCRIPT_ACTOR_PREFIX = "system:script:"

#: 只读取证要看的三张表（明细 + 两张小时汇总）。
EVIDENCE_TABLES = ("usage_events", "usage_hourly", "usage_hourly_dim")

#: 空库时用来判断「这份库到底是不是生产数据」的对照表。
#: `log_events` 只有生产服务真正跑过才会写；它不为 0 而三表全空，说明拿到的是
#: 「只跑过日志、没写过用量」的库（本机空库 / 只含日志的备份），必须有别于
#: 一个从没启动过的空文件库。表可能不存在（老库），缺失按 0 处理。
CONTRAST_TABLE = "log_events"

# 结论三态（三个清理脚本共用一份口径，避免漂移）：
#   empty_dataset  三表全空 / 无从判定——本机空库不能证明「已经清理干净」
#   no_matches     有数据，但本次条件一行都没命中
#   matches        有数据且有待清理行
STATE_EMPTY = "empty_dataset"
STATE_NO_MATCHES = "no_matches"
STATE_MATCHES = "matches"

#: 中文结论行（禁用「无需清理」指代空库）。
CONCLUSION_LABELS = {
    STATE_EMPTY: "无数据·无法判定",
    STATE_NO_MATCHES: "有数据·无需清理",
    STATE_MATCHES: "有待清理行",
}

#: 三态对应的进程退出码：三态互相可区分，又不会与 argparse 的参数错误（2）混淆。
#: 空库单独一个非 0 值，让巡检立刻看出「没取到数据」而不是脚本故障。
EXIT_CODES = {STATE_EMPTY: 3, STATE_NO_MATCHES: 0, STATE_MATCHES: 4}


def evidence(conn, db_path: Path, *,
             tables: tuple[str, ...] = EVIDENCE_TABLES) -> dict[str, int]:
    """只读取证：打印所连库的绝对路径 / 大小 / mtime 与 `tables` 各表行数。

    巡检最大的坑是把「本机空库」读成「生产上已经清理干净」：两者此前的输出
    一模一样。先把「看的是哪个库、库有多大、表各几行」摊在结论行前面，
    空库就再也冒充不了「已清理」。纯 `SELECT COUNT(*)`，不写库、不建审计。

    `tables` 默认是失败明细三表；删其它表的脚本传自己的目标表（如
    `cleanup_stale_blocked.py` 传 `credential_model_cooldowns`），三态口径不变。
    """
    resolved = db_path.resolve()
    info = resolved.stat()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.st_mtime))
    print(f"取证：库 {resolved}（{info.st_size} 字节，mtime {stamp}）")
    counts = {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
              for table in tables}
    print("取证：" + " / ".join(f"{table}={counts[table]} 行"
                               for table in tables))
    return counts


def empty_dataset_note(conn, counts: dict[str, int]) -> str:
    """空库时补一句「这份库是什么」：只跑过日志 vs 从没写过任何数据。

    COD-215 现场是靠手工 `sqlite3` 查 `log_events` 才看出「本机三份库都只有日志、
    没有用量」的。这个判断本脚本自己就能做：三表全空时顺带报 `log_events` 行数，
    把「拿到的是只含日志的快照」与「从没启动过的空文件」分开——前者说明生产数据
    没进这份库，需要重新取快照；后者连服务都没跑起来。
    """
    note = ("三表全空时本机空库不能作为「已清理」的依据，请先取生产一致性快照"
            "（scripts/backup_db.py）再用 --db <快照> 复核")
    if any(counts.values()):
        return note
    try:
        logs = int(conn.execute(
            f"SELECT COUNT(*) FROM {CONTRAST_TABLE}").fetchone()[0])
    except sqlite3.Error:
        return note
    if logs:
        note += (f"；本次库内 {CONTRAST_TABLE}={logs} 行而三表全空，"
                 f"说明这份库只写过日志、没写过用量（本机库或只含日志的备份），"
                 f"不是生产数据——请由部署方在生产上重新取快照")
    return note


def conclusion_state(counts: dict[str, int], *, matched: bool) -> str:
    """三表全空 → `empty_dataset`；否则按是否命中分 `matches` / `no_matches`。"""
    if not any(counts.values()):
        return STATE_EMPTY
    return STATE_MATCHES if matched else STATE_NO_MATCHES


def print_conclusion(state: str, note: str = "") -> int:
    """打印三态结论行（`note` 为附加说明），返回该态的退出码。"""
    print(f"结论：{CONCLUSION_LABELS[state]}（{state}，exit {EXIT_CODES[state]}）")
    if note:
        print(f"说明：{note}")
    return EXIT_CODES[state]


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


def ts_window(*, first_ts: int | None, last_ts: int | None,
              days: int | None = None,
              since: int | None = None) -> dict[str, object]:
    """审计 `detail.range`：本次实际筛选的下界与命中行覆盖的时间范围。

    `days` / `since` 是筛选口径（`--days N` 与其整点对齐后的切点，没有就是 None），
    `first_ts` / `last_ts` 是命中行自己的最早 / 最晚时刻。二者与 stdout 的
    「分组 + 时间范围」同源同值，事后核对不会出现两套口径。
    """
    return {"days": days, "since": since,
            "first_ts": first_ts, "last_ts": last_ts}


def audit_detail(*, script: str, db_path: Path, backup_path: Path, now: int,
                 deleted: int, filter: dict[str, object],
                 groups: list[dict[str, object]],
                 window: dict[str, object],
                 skipped_hours: list[str] | None = None) -> dict[str, object]:
    """`--apply` 的审计 `detail` 唯一构造点：单条记录即可复原一次删除。

    除原有的 `filter` / `deleted` / `now` / `backup` 外，补齐事后核对缺的证据：

    - `db`：解析后的库绝对路径（相对路径 / 默认路径都归一），与 `backup` 的
      所在目录互为印证——「删的是哪个库」不再只能靠 shell 历史猜。
    - `backup`：备份文件绝对路径（可回滚的那份）。
    - `groups`：`[{"key": [...分组键], "deleted": 行数}]`，命中分组与各分组
      删除数，与 stdout 逐行打印的内容同源。
    - `range`：见 `ts_window`。
    - `script`：执行脚本名，与 `actor` 的后缀同值，便于按脚本筛选。
    - `skipped_hours`：本次**跳过了汇总重算**的小时（ISO8601 UTC 小时串、升序），
      由调用方给出；不给则不写这个键（不需要该口径的脚本保持原结构）。
      小时汇总没跟着明细变的那批小时必须留痕，否则事后看审计会以为汇总已完全同步。

    不新增表、不改 schema：沿用 `audit_events.detail` 的 JSON 扩展键。
    """
    detail: dict[str, object] = {
        "filter": filter, "deleted": deleted, "now": now,
        "backup": str(Path(backup_path).resolve()),
        "db": str(Path(db_path).resolve()),
        "groups": groups, "range": dict(window), "script": script,
    }
    if skipped_hours is not None:
        detail["skipped_hours"] = list(skipped_hours)
    return detail


def insert_audit_event(conn: sqlite3.Connection, *, script: str, action: str,
                       detail: dict[str, object],
                       now: int | None = None) -> str:
    """在**调用方的事务**里插一条 `audit_events`，返回事件 id。

    与解冻 `access_freezes` / 复活凭证同口径：动作名、被动方、操作者、时间都留痕。
    但脚本没有登录用户，所以 `actor` 固定为 `system:script:<脚本名>`，`ip` 留空。

    **不自己开事务、不自己 commit**：三个清理脚本的删除与这里必须原子——
    `conn` 是脚本已持有的同一连接，`commit()` 由调用方做：删除与审计一起提交，
    提交之后才重算汇总（rollup 自己的事务失败只回滚它自己，不会把已提交的
    删除与审计一起抹掉）。任一步抛异常都不留半条审计（脚本进程以非 0 退出）。
    id 形状与 `src.db.repo._new_id("audit")` 一致，避免两套生成器。
    """
    event_id = f"audit_{uuid.uuid4().hex[:16]}"
    conn.execute(
        "INSERT INTO audit_events (id, ts, actor, action, target, detail, ip, ok) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (event_id, int(now if now is not None else time.time()),
         f"{SCRIPT_ACTOR_PREFIX}{script}", action, None,
         json.dumps(detail, ensure_ascii=False), None, 1),
    )
    return event_id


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


def _rollup_spec(table: str):
    """`collector.hourly_rollup_spec(table)` 的薄封装（公开接口，不碰下划线常量）。

    脚本侧一律按字段名取值，不按位置解包：collector 内部改常量名/调元组顺序
    不会静默传到运维脚本。
    """
    from src.stats.collector import hourly_rollup_spec

    return hourly_rollup_spec(table)


def hourly_columns(table: str) -> tuple[str, ...]:
    """`table` 的列清单（取自 collector 的公开 rollup 描述，不硬编码）。"""
    return _rollup_spec(table).columns


def hourly_conflict_keys(table: str) -> tuple[str, ...]:
    """`table` 的冲突键清单（rollup 的 GROUP BY / 孤儿判定共用同一份）。"""
    return _rollup_spec(table).conflict_key


def hourly_key_sql(table: str) -> str:
    """冲突键在**明细侧**的取值表达式（逗号分隔），用作 rollup 的分组键。

    键列在两张表里的取值口径不同（`usage_events` 存裸值、汇总表用哨兵 `''`），
    所以明细侧必须走 rollup 的逐列表达式，不能直接写列名。
    """
    spec = _rollup_spec(table)
    return ", ".join(spec.expressions[column] for column in spec.conflict_key)


def requests_expr(table: str = "usage_hourly") -> str:
    """`requests` 的逐组聚合表达式（不是 `COUNT(*)`：内容拒绝不进成功率分母）。"""
    return _rollup_spec(table).expressions["requests"]


def _hourly_orphan_sql(table: str) -> str:
    """`table` 的孤儿行清理 SQL（`hours` 两个参数占位）。

    分组键与明细侧的取值表达式都取自 `src.stats.collector` 的公开
    `hourly_rollup_spec(table)`（rollup 用的同一份常量）：
    「重算时按什么分组」与「判定谁成了孤儿」必须同源，否则两套口径会静默分叉
    （`usage_hourly_dim` 就因为少这一步，删完明细后旧行永远留着重算前的数值）。
    """
    from src.stats.collector import hourly_rollup_spec

    spec = hourly_rollup_spec(table)
    matches = "\n    AND ".join(
        f"{spec.expressions[column]} = {table}.{column}" for column in spec.conflict_key)
    return (f"DELETE FROM {table} WHERE hour_utc BETWEEN ? AND ? AND NOT EXISTS ("
            f"\n  SELECT 1 FROM usage_events\n  WHERE {matches})")


def sync_hourly(conn, hours: tuple[int, int] | None) -> None:
    """重算 `hours` 区间内的小时汇总，并清掉该区间内已无明细对应的孤儿行。

    `hours` 必须是**本次删除覆盖**的小时区间（见 `hour_range`）；None = 没有
    待删行，只重算不清孤儿。

    重算范围收窄成 `[hours[0], hours[1] + 3600)`（`rollup_hourly(until=...)`）：
    区间外的汇总行一行都不碰。否则整行 REPLACE 会把「明细已被保留期裁剪或旧版
    秒级切点删残」的历史小时覆盖成残缺值，而 `partial_hours` 只看本次删除区间，
    根本不会去保护它们。

    两张小时表都要清：rollup 是 REPLACE 语义的 upsert，已消失的分组不会出现在
    SELECT 里，不清就永远留着删明细前的数值（`usage_hourly_dim` 是失败趋势
    `/api/stats/error-trend` 的唯一数据源，漏清等于失败数永久虚高）。
    """
    from src.stats.collector import StatsCollector

    if hours is None:
        StatsCollector(DbAdapter(conn)).rollup_hourly()
        return
    StatsCollector(DbAdapter(conn)).rollup_hourly(
        since=hours[0], until=hours[1] + 3600)
    for table in ("usage_hourly", "usage_hourly_dim"):
        conn.execute(_hourly_orphan_sql(table), hours)
