"""`scripts/_common.py`：运维脚本共享的写库前备份与保留策略。

这些脚本不在 `--cov=src` 范围内，但备份保留策略曾让本机 `data/` 涨到
870MB（28 份 `.bak-*` 从不清），所以行为必须有测试兜住。现在备份实现统一
委托给 `src.db.backup.backup_database`，这里验证脚本侧契约（同目录、keep
语义、完整性校验失败清理）没有被委托改动打破。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from src.db.conn import Database
from src.db.migrate import apply_schema
from tests.helpers.paths import load_script

COMMON = load_script("_common")


def _make_db(path: Path, value: str = "v") -> Path:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (value,))
    conn.commit()
    conn.close()
    return path


def _age(path: Path, seconds: float) -> None:
    """把 mtime 固定到显式时刻，避免依赖创建顺序/`sleep` 的时序抖动。"""
    os.utime(path, (seconds, seconds))


def test_backup_creates_snapshot_with_rows(tmp_path):
    """备份落盘在主库同目录、可独立打开且含数据。"""
    db_path = _make_db(tmp_path / "coding2api.sqlite3", "hello")
    target = COMMON.backup(db_path)
    assert target.exists()
    assert target.parent == tmp_path
    assert target.name.startswith("coding2api-")
    conn = sqlite3.connect(str(target))
    try:
        assert conn.execute("SELECT x FROM t").fetchone() == ("hello",)
    finally:
        conn.close()


def test_backup_prunes_to_keep(tmp_path):
    """默认只留最近 5 份：一次性脚本每跑一次落 40MB+，不清会撑爆 data/。"""
    db_path = _make_db(tmp_path / "coding2api.sqlite3")
    stale = []
    for index in range(8):
        path = tmp_path / f"coding2api-2026010{index + 1}-000000.sqlite3"
        path.write_text("old", encoding="utf-8")
        # 显式 mtime 递增，「最近 5 份」完全确定
        _age(path, 1_000 + index)
        stale.append(path)
    target = COMMON.backup(db_path, keep=5)
    remaining = {p.name for p in tmp_path.glob("coding2api-*.sqlite3")}
    assert len(remaining) == 5
    assert target.name in remaining
    # 最旧 4 份被裁掉，最近 4 份旧快照留下
    assert not ({p.name for p in stale[:4]} & remaining)
    assert {p.name for p in stale[4:]} <= remaining


def test_backup_prune_excludes_non_backup_files(tmp_path):
    """sidecar / 人工留档不占用保留名额，也不被清理。

    备份文件旁可能出现 `…-wal` / `…-shm` 或手工拷贝；裁剪只认
    `{stem}-*.sqlite3` 真备份，算进份数会让 `keep=2` 名义留 2 份、实际更少。
    """
    db_path = _make_db(tmp_path / "coding2api.sqlite3")
    for index in range(3):
        path = tmp_path / f"coding2api-2026010{index + 1}-000000.sqlite3"
        path.write_text("old", encoding="utf-8")
        _age(path, 1_000 + index)
    shm = tmp_path / "coding2api-20260109-000000.sqlite3-shm"
    wal = tmp_path / "coding2api-20260109-000000.sqlite3-wal"
    shm.write_text("", encoding="utf-8")
    wal.write_text("", encoding="utf-8")
    _age(shm, 9_000)
    _age(wal, 9_000)

    target = COMMON.backup(db_path, keep=2)

    names = {p.name for p in tmp_path.glob("coding2api-*.sqlite3")}
    # 新备份（mtime 现在）+ 最新的一份旧快照
    assert names == {target.name, "coding2api-20260103-000000.sqlite3"}
    # sidecar 不归本函数清理：既不算份数，也不被删
    assert shm.exists() and wal.exists()


def test_backup_keep_zero_disables_pruning(tmp_path):
    """`keep <= 0` = 不清理（保留全部，给需要人工比对的场景）。"""
    db_path = _make_db(tmp_path / "coding2api.sqlite3")
    for index in range(3):
        (tmp_path / f"coding2api-2026010{index + 1}-000000.sqlite3").write_text(
            "old", encoding="utf-8")
    COMMON.backup(db_path, keep=0)
    assert len(list(tmp_path.glob("coding2api-*.sqlite3"))) == 4


def test_backup_prunes_legacy_bak_files(tmp_path):
    """旧命名的 `.bak-*` 也要逐步清掉，否则新实现永远不认它们。"""
    db_path = _make_db(tmp_path / "coding2api.sqlite3")
    for index in range(4):
        path = tmp_path / f"coding2api.sqlite3.bak-2026010{index + 1}-000000"
        path.write_text("old", encoding="utf-8")
        _age(path, 1_000 + index)
    sidecar = tmp_path / "coding2api.sqlite3.bak-20260101-000000-wal"
    sidecar.write_text("", encoding="utf-8")
    _age(sidecar, 9_000)

    COMMON.backup(db_path, keep=2)

    legacy = sorted(p.name for p in tmp_path.glob("coding2api.sqlite3.bak-*")
                    if not p.name.endswith(("-wal", "-shm")))
    assert len(legacy) == 2
    assert "coding2api.sqlite3.bak-20260103-000000" in legacy
    assert "coding2api.sqlite3.bak-20260104-000000" in legacy
    assert sidecar.exists()


def test_backup_verifies_integrity(tmp_path, monkeypatch):
    """备份落盘后必须校验完整性（备份的唯一用途就是回滚）。"""
    import src.db.backup as backup_module

    db_path = _make_db(tmp_path / "coding2api.sqlite3")
    seen: list[Path] = []
    real_verify = backup_module.verify_database

    def spy(path):
        seen.append(Path(path))
        return real_verify(path)

    monkeypatch.setattr(backup_module, "verify_database", spy)
    target = COMMON.backup(db_path)
    assert seen == [target]
    assert target.exists()


def test_backup_removes_half_written_file_when_verify_fails(tmp_path, monkeypatch):
    """校验失败要删掉半成品再抛：坏备份比没有更危险。"""
    import src.db.backup as backup_module

    db_path = _make_db(tmp_path / "coding2api.sqlite3")

    def boom(_path):
        raise RuntimeError("integrity_check 未通过")

    monkeypatch.setattr(backup_module, "verify_database", boom)
    with pytest.raises(RuntimeError, match="integrity_check"):
        COMMON.backup(db_path)
    assert not list(tmp_path.glob("coding2api-*.sqlite3"))

def test_hourly_helpers_come_from_public_rollup_spec():
    """rollup 同源口径只在 `_common` 里推导一次，两个脚本共用。

    `purge_failure_stats` 孤儿清理的分组键、`requests` 表达式、明细侧键表达式
    都必须取自 `src.stats.collector` 的**公开** `hourly_rollup_spec(table)`
    （COD-164：此前直接 import 下划线常量并按位置解包，collector 改名或调序
    会让运维脚本在真跑时炸）。改一处另一处静默分叉同样由本用例兜住
    （`requests` 从 `COUNT(*)` 变成扣掉内容拒绝后就对不上）。
    """
    from src.stats.collector import hourly_rollup_spec

    for table in ("usage_hourly", "usage_hourly_dim"):
        spec = hourly_rollup_spec(table)
        assert COMMON.hourly_columns(table) == spec.columns
        assert COMMON.hourly_conflict_keys(table) == spec.conflict_key
        assert COMMON.hourly_key_sql(table) == ", ".join(
            spec.expressions[column] for column in spec.conflict_key)
        assert COMMON.requests_expr(table) == spec.expressions["requests"]
    assert COMMON.requests_expr() == hourly_rollup_spec(
        "usage_hourly").expressions["requests"]
    assert COMMON.requests_expr() != "COUNT(*)"


def test_hourly_helpers_reject_unknown_table():
    """未知表名不静默返回空清单：公开接口的 ValueError 直接冒到脚本侧。"""
    with pytest.raises(ValueError, match="usage_bogus"):
        COMMON.hourly_columns("usage_bogus")


def test_purge_reuses_common_hourly_helpers():
    """purge 脚本不再自己推口径：入口都用 `_common` 的 helper。"""
    load_script("purge_failure_stats")          # 脚本可加载即说明只依赖 _common
    for table in ("usage_hourly", "usage_hourly_dim"):
        assert COMMON.hourly_key_sql(table) in COMMON.events_hourly_sql(table, "ok = 0")
        assert COMMON.requests_expr() in COMMON.events_hourly_sql(table, "ok = 0")


def test_insert_audit_event_uses_caller_transaction(tmp_path):
    """共享审计 helper 不自己 commit：删除与审计必须同事务。

    三个清理脚本「删明细 → 重算汇总 → 写审计」共用同一条连接，任一失败整体
    回滚。helper 若自己 commit（或 commit 掉别处未完成的写入），半条审计就会
    留在库里；这里断言：写入即在本连接可见、别的连接看不到、回滚后一行不留。
    """
    path = _make_db(tmp_path / "a.sqlite3")
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE audit_events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL,"
                 " actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT,"
                 " detail TEXT NOT NULL DEFAULT '', ip TEXT, ok INTEGER NOT NULL DEFAULT 1)")
    conn.commit()

    event_id = COMMON.insert_audit_event(conn, script="purge_failure_stats",
                                        action="stats.purge_failure",
                                        detail={"deleted": 2}, now=1234)
    assert event_id.startswith("audit_") and len(event_id) == len("audit_") + 16
    assert conn.execute(
        "SELECT ts, actor, action, target, detail, ip, ok FROM audit_events"
    ).fetchone() == (1234, "system:script:purge_failure_stats",
                     "stats.purge_failure", None, '{"deleted": 2}', None, 1)
    other = sqlite3.connect(str(path))
    assert other.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
    other.close()

    COMMON.insert_audit_event(conn, script="s", action="a.b", detail={})
    assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 2
    conn.rollback()
    assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
    conn.close()


def test_cleanup_scripts_audit_actions_are_registered():
    """三个脚本的动作名必须进 ACTIONS 与标签表（审计页筛选与查库同源）。"""
    from src.audit.actions import (
        ACTION_LABELS,
        ACTION_STATS_CLEANUP_INVALID,
        ACTION_STATS_CLEANUP_ORPHAN_DIM,
        ACTION_STATS_PURGE_FAILURE,
        ACTIONS,
    )

    for action in (ACTION_STATS_PURGE_FAILURE, ACTION_STATS_CLEANUP_INVALID,
                   ACTION_STATS_CLEANUP_ORPHAN_DIM):
        assert action in ACTIONS
        assert action.startswith("stats.")
        assert ACTION_LABELS[action]
    assert len({ACTION_STATS_PURGE_FAILURE, ACTION_STATS_CLEANUP_INVALID,
                ACTION_STATS_CLEANUP_ORPHAN_DIM}) == 3


def test_validate_state_and_print_conclusion_cover_unknown_state(capsys):
    """`validate_state` 与 `print_conclusion` 覆盖合法 / invalid_arg / 未知取值三分支。"""
    assert COMMON.invalid_arg_state(COMMON.STATE_INVALID_ARG) is True
    assert COMMON.invalid_arg_state(COMMON.STATE_MATCHES) is False
    for legal in (COMMON.STATE_EMPTY, COMMON.STATE_NO_MATCHES, COMMON.STATE_MATCHES):
        assert COMMON.validate_state(legal) is None
    assert COMMON.validate_state(COMMON.STATE_INVALID_ARG) == 2
    assert "invalid_arg" in capsys.readouterr().out
    assert COMMON.validate_state("__no_such_state__") == 2
    out = capsys.readouterr().out
    assert "__no_such_state__" in out and "Traceback" not in out
    # 未知结论状态不得抛 IndexError/KeyError：中文报错并落 invalid_arg(exit 2)。
    assert COMMON.print_conclusion("__no_such_state__") == 2
    out = capsys.readouterr().out
    assert "参数取值无效" in out and "invalid_arg，exit 2" in out
    assert COMMON.print_conclusion(COMMON.STATE_MATCHES) == 4
    assert "有待清理行" in capsys.readouterr().out


def test_empty_dataset_note_distinguishes_log_only_db(tmp_path):
    """空库说明要看 `log_events`：只写过日志的库 ≠ 从没写过任何数据的空文件。

    COD-215 现场靠手工 `sqlite3` 才看出「本机库只有日志、没有用量」；现在脚本
    自己报这个差异，省掉一轮人工排查。
    """
    database = Database(tmp_path / "t.sqlite3")
    apply_schema(database.connect())
    conn = database.connect()
    counts = {"usage_events": 0, "usage_hourly": 0, "usage_hourly_dim": 0}
    # log_events 为空：只说「取生产快照」，不编造「只写过日志」。
    note = COMMON.empty_dataset_note(conn, counts)
    assert "backup_db.py" in note
    assert COMMON.CONTRAST_TABLE not in note

    # 只写过日志：把「这份库不是生产数据」摆出来。
    conn.execute("INSERT INTO log_events (ts, level, logger, message) "
                 "VALUES (1, 'INFO', 'x', 'y')")
    note = COMMON.empty_dataset_note(conn, counts)
    assert "log_events=1 行而三表全空" in note
    assert "不是生产数据" in note
    assert "重新取快照" in note

    # 表存在且有数据 → 非空数据集不返回任何说明（否则与取证行互相打脸）。
    for counts_non_empty in (
        {"usage_events": 3, "usage_hourly": 0, "usage_hourly_dim": 0},
        {"usage_events": 0, "usage_hourly": 0, "usage_hourly_dim": 1},
    ):
        assert COMMON.empty_dataset_note(conn, counts_non_empty) == ""

    # 老库没有 log_events 表：吞掉 sqlite3.Error，退回基础说明。
    conn.execute("DROP TABLE log_events")
    note = COMMON.empty_dataset_note(conn, counts)
    assert "backup_db.py" in note and "log_events" not in note
    database.close()
