"""scripts/cleanup_orphan_dim.py 的孤儿判定、删除与汇总同步测试。"""

from __future__ import annotations

import hashlib
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from src.db.conn import Database
from src.db.migrate import apply_schema
from src.stats.collector import StatsCollector
from tests.helpers.paths import load_script

CLEANUP = load_script("cleanup_orphan_dim")

HOUR = 3600


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "t.sqlite3")
    apply_schema(database.connect())
    yield database, StatsCollector(database)
    database.close()


def _seed(collector: StatsCollector, *, now: int | None = None) -> None:
    """一小时三行明细：两条成功（zen）+ 一条失败（trae），再删掉失败明细。

    删明细后 dim 里留下 trae/invalid_request 的孤儿失败分组（正是线上现象）。
    """
    collector.record(username="u", provider="zen", model="m", ok=True, now=now)
    collector.record(username="u", provider="zen", model="m", ok=True, now=now)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="invalid_request", now=now)
    conn = collector._db.connect()
    conn.execute("DELETE FROM usage_events WHERE ok = 0")
    conn.commit()


def test_orphan_groups_flags_dim_without_failure_rows(db):
    """汇总有失败、明细无 ok=0 → 孤儿；有明细支撑的分组不算。"""
    _database, collector = db
    old = 1_800_000_000
    _seed(collector, now=old)
    collector.record(username="u", provider="zen", model="m", ok=False,
                     error_type="upstream_error", now=old + HOUR)
    conn = collector._db.connect()
    groups = CLEANUP.orphan_groups(conn)
    assert groups == [(old // HOUR * HOUR, "u", "trae", "m", "invalid_request", 1)]


def test_orphan_groups_respects_retention_boundary(db):
    """明细最老小时之前的小时是永久历史，即使无明细支撑也不动。"""
    database, collector = db
    old = 1_800_000_000
    _seed(collector, now=old)
    conn = database.connect()
    # 人工造一条更早小时的孤儿汇总（模拟已过期明细留下的永久历史）
    conn.execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model,"
        " credential_id, api_key_id, error_type, requests, ok_count)"
        " VALUES (?, 'u', 'trae', 'm', '', '', 'invalid_request', 5, 0)",
        (old // HOUR * HOUR - HOUR,))
    conn.commit()
    groups = CLEANUP.orphan_groups(conn)
    assert [group[2] for group in groups] == ["trae"]
    assert groups[0][0] == old // HOUR * HOUR          # 区间外那条没进名单


def test_orphan_groups_checks_untyped_failure_bucket(db):
    """`error_type` 空桶（失败未上报类型）同样要有明细支撑，否则也算孤儿。"""
    database, collector = db
    now = 1_800_000_000
    collector.record(username="u", provider="zen", model="m", ok=True, now=now)
    conn = database.connect()
    conn.execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model,"
        " credential_id, api_key_id, error_type, requests, ok_count)"
        " VALUES (?, 'u', 'qoder', 'm', '', '', '', 3, 1)",
        (now // HOUR * HOUR + HOUR,))
    conn.commit()
    # 该小时明细只有 zen 的成功行：qoder 的空桶整组无明细支撑 → 孤儿
    assert CLEANUP.orphan_groups(conn) == [
        (now // HOUR * HOUR + HOUR, "u", "qoder", "m", "", 2)]


def test_orphan_groups_empty_when_no_events(db):
    """没有明细就无法判定（明细全过期）：返回空，不误删永久历史。"""
    database, _collector = db
    assert CLEANUP.oldest_detail_hour(database.connect()) is None
    assert CLEANUP.orphan_groups(database.connect()) == []


def test_delete_and_sync_realigns_dim_with_events(db):
    """删整组 + 重算后：汇总与明细一致，成功行的汇总行被重建。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    conn = database.connect()
    groups = CLEANUP.orphan_groups(conn)
    assert CLEANUP.delete_dim_groups(conn, groups) == 1
    conn.commit()
    CLEANUP.sync_hourly_guarded(conn, (groups[0][0], groups[-1][0]))
    rows = [tuple(r) for r in conn.execute(
        "SELECT provider, error_type, requests, ok_count FROM usage_hourly_dim")]
    assert rows == [("zen", "", 2, 2)]
    assert CLEANUP.failure_totals(conn, oldest=CLEANUP.oldest_detail_hour(conn)) == (0, 0)


def _apply_detail(db_path) -> dict:
    """回读 --apply 写下的那条审计 detail。"""
    import json

    rows = [json.loads(row[0]) for row in sqlite3.connect(str(db_path)).execute(
        "SELECT detail FROM audit_events")]
    assert len(rows) == 1
    return rows[0]


def test_apply_skips_hour_whose_detail_was_partially_deleted_elsewhere(db, capsys):
    """区间内有「别处删残」的小时：汇总保持清理前的值 + warning + 审计留痕。"""
    database, collector = db
    hour = (int(time.time()) // 3600) * 3600
    _seed(collector, now=hour)                     # 2 成功（zen）+ 1 失败（trae）
    collector.record(username="u", provider="zen", model="m", ok=True, now=hour + 5)
    collector.rollup_hourly()
    conn = database.connect()
    assert tuple(conn.execute(
        "SELECT SUM(requests) FROM usage_hourly WHERE hour_utc = ?",
        (hour,)).fetchone()) == (4,)
    conn.execute("DELETE FROM usage_events WHERE ok = 1 AND ts = ?", (hour,))
    conn.commit()                                  # 别处删残：明细 2 条，汇总仍 4
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "warning:" in out and "明细已不全" in out and "跳过的 1 个小时" in out
    conn = sqlite3.connect(str(db_path))
    assert tuple(conn.execute(
        "SELECT SUM(requests) FROM usage_hourly WHERE hour_utc = ?",
        (hour,)).fetchone()) == (4,)
    stamp = time.strftime("%Y-%m-%dT%H:00:00Z", time.gmtime(hour))
    assert _apply_detail(db_path)["skipped_hours"] == [stamp]


def test_apply_recomputes_hour_with_complete_detail(db, capsys):
    """区间内无残缺小时：汇总按正常 rollup 重算，无 warning、skipped_hours 为空。"""
    database, collector = db
    hour = (int(time.time()) // 3600) * 3600
    _seed(collector, now=hour)
    collector.rollup_hourly()                      # 明细删前要有一份汇总
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "warning:" not in out and "跳过的" not in out
    conn = sqlite3.connect(str(db_path))
    assert [tuple(row) for row in conn.execute(
        "SELECT provider, requests FROM usage_hourly WHERE hour_utc = ?",
        (hour,))] == [("zen", 2)]
    assert _apply_detail(db_path)["skipped_hours"] == []


def test_main_preview_apply_and_idempotent(db, capsys):
    """预览不写库；apply 备份并清理；第二次预览命中 0 组（幂等）。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 4
    out = capsys.readouterr().out
    assert "共 1 条孤儿失败数（1 组" in out
    assert "差 1" in out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0] == 2

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "已删除 1 条汇总行" in out
    assert "清理后：汇总失败合计 0，明细 ok=0 合计 0，差 0" in out
    assert list(db_path.parent.glob("t-*.sqlite3")), "apply 前必须留下备份"

    assert CLEANUP.main(["--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "共 0 条孤儿失败数（0 组" in out
    assert "结论：有数据·无需清理（no_matches，exit 0）" in out
    assert "没有需要清理的孤儿失败分组" not in out


def _downgrade_to_v54(conn) -> None:
    """把 v55 库改回 COD-335 前的 v54 形态：删掉 tool_* 列并回写版本号。

    模拟落后于当前代码的生产快照：老库没有 tool_type/tool_calls/tool_ok_count，
    而重算 SQL 由当前 collector 生成，会引用这些列——清理脚本若不在写路径先迁移
    就会 `no such column` 崩。
    """
    for column in ("tool_type", "tool_calls", "tool_results"):
        conn.execute(f"ALTER TABLE usage_events DROP COLUMN {column}")
    for table in ("usage_hourly", "usage_hourly_dim"):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN tool_calls")
        conn.execute(f"ALTER TABLE {table} DROP COLUMN tool_ok_count")
    conn.execute("PRAGMA user_version = 54")
    conn.commit()


def test_apply_migrates_legacy_snapshot_missing_tool_columns(db, capsys):
    """生产快照落后（缺 tool_* 列）时，apply 先迁移再清理，不能崩在 no such column。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    conn = database.connect()
    _downgrade_to_v54(conn)
    assert collector._db.connect().execute(
        "PRAGMA user_version").fetchone()[0] == 54
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    assert "已删除 1 条汇总行" in capsys.readouterr().out
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 55
    assert CLEANUP.failure_totals(
        conn, oldest=CLEANUP.oldest_detail_hour(conn)) == (0, 0)


def test_main_reports_empty_dataset_and_missing_db(db, tmp_path, capsys):
    """空库 → 只读取证 + 「无数据·无法判定」exit 3（明细为空时孤儿无从判定）。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    before = db_path.stat()
    assert CLEANUP.main(["--db", str(db_path)]) == 3
    out = capsys.readouterr().out
    assert f"取证：库 {db_path.resolve()}（{before.st_size} 字节" in out
    assert "usage_events=0 行 / usage_hourly=0 行 / usage_hourly_dim=0 行" in out
    assert "明细为空" in out
    assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
    with pytest.raises(SystemExit):
        CLEANUP.main(["--db", str(tmp_path / "nope.sqlite3")])


def _snapshot(tmp_path, *, journal: str) -> Path:
    """把 fixture 的库落成指定日志模式的「快照」并返回路径（模拟运维拷贝）。"""
    db_path = tmp_path / "t.sqlite3"
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(f"PRAGMA journal_mode = {journal}").fetchone()[0].lower() == (
        journal.lower())
    conn.close()
    return db_path


def test_preview_does_not_touch_rollback_snapshot(db, tmp_path, capsys):
    """COD-169：回滚日志模式的快照，预览零写入（不改权限/哈希、不建边车）。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()
    db_path = _snapshot(tmp_path, journal="DELETE")
    db_path.chmod(0o644)                       # 让「被收紧成 0600」可被观测
    # 先取 stat 再取哈希：读文件只动 atime，反过来顺序会误报 mtime 变化。
    before_stat = db_path.stat()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert CLEANUP.main(["--db", str(db_path)]) == 4
    out = capsys.readouterr().out
    assert "共 1 条孤儿失败数（1 组" in out
    assert "预览模式" in out
    after_stat = db_path.stat()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert stat.S_IMODE(after_stat.st_mode) == 0o644, "预览不得改库文件权限"
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert not list(tmp_path.glob("t.sqlite3-*")), "预览不得建 -wal/-shm"
    assert not list(tmp_path.glob("t-*.sqlite3")), "预览不得产生备份稿"
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0] == 2


def test_preview_does_not_touch_wal_snapshot(db, tmp_path, capsys):
    """COD-169：WAL 快照，预览同样不 chmod（边车若由 SQLite 自建也保持 0644）。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()
    db_path = _snapshot(tmp_path, journal="WAL")
    db_path.chmod(0o644)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert CLEANUP.main(["--db", str(db_path)]) == 4
    assert "预览模式" in capsys.readouterr().out
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    for path in tmp_path.glob("t.sqlite3*"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644, (
            f"预览不得改 {path.name} 权限")


def test_apply_keeps_write_mode_contract(db, tmp_path, capsys):
    """COD-169：`--apply` 仍走可写连接——库与边车收成 0600、journal_mode 为 WAL。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()
    db_path = _snapshot(tmp_path, journal="DELETE")
    db_path.chmod(0o644)

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    assert "已删除 1 条汇总行" in capsys.readouterr().out
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600, "apply 路径保持收紧 0600"
    assert sqlite3.connect(str(db_path)).execute(
        "PRAGMA journal_mode").fetchone()[0].lower() == "wal"
def test_apply_writes_one_audit_event_and_preview_does_not(db, capsys):
    """--apply 留一条审计（清理区间 + 分组清单 + 删除条数 + 备份）。"""
    import json

    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 4
    capsys.readouterr()
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    capsys.readouterr()
    rows = [tuple(row) for row in sqlite3.connect(str(db_path)).execute(
        "SELECT actor, action, detail FROM audit_events")]
    assert len(rows) == 1
    actor, action, detail = rows[0]
    assert (actor, action) == (
        "system:script:cleanup_orphan_dim", "stats.cleanup_orphan_dim")
    payload = json.loads(detail)
    assert set(payload) == {"filter", "deleted", "now", "backup",
                           "db", "groups", "range", "script", "skipped_hours"}
    assert payload["skipped_hours"] == []      # 明细完整 → 无跳过小时
    assert payload["deleted"] == 1
    assert payload["filter"]["oldest_hour"] == 1_800_000_000 // HOUR * HOUR
    assert payload["filter"]["hours"] == [1_800_000_000 // HOUR * HOUR] * 2
    assert payload["filter"]["groups"] == [
        [1_800_000_000 // HOUR * HOUR, "u", "trae", "m", "invalid_request"]]
    assert Path(payload["backup"]).is_file()
    # 库 / 备份绝对路径 + 脚本名：事后能定位「删的是哪个库」。
    assert payload["db"] == str(db_path.resolve())
    assert Path(payload["backup"]).parent == Path(payload["db"]).parent
    assert payload["script"] == "cleanup_orphan_dim"
    # 孤儿分组按整行删：groups[].deleted 即该组孤儿失败数（stdout 同值）。
    assert payload["groups"] == [{
        "key": [1_800_000_000 // HOUR * HOUR, "u", "trae", "m",
                "invalid_request"], "deleted": 1}]
    assert payload["range"] == {
        "days": None, "since": 1_800_000_000 // HOUR * HOUR,
        "first_ts": 1_800_000_000 // HOUR * HOUR,
        "last_ts": 1_800_000_000 // HOUR * HOUR}


def test_apply_rolls_back_audit_and_delete_together(db, monkeypatch):
    """审计写入失败 → 汇总删除整体回滚。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(CLEANUP, "insert_audit_event", boom)
    with pytest.raises(RuntimeError, match="audit insert failed"):
        CLEANUP.main(["--db", str(db_path), "--apply"])
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_main_state_flag_shares_common_validation(db, tmp_path, capsys):
    """`--state` 与另三脚本同口径：合法值继续，invalid_arg/未知值 exit 2 无 traceback。"""
    _database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(_database.path)
    _database.close()
    assert CLEANUP.main(["--db", str(db_path), "--state", "matches"]) == 4
    capsys.readouterr()
    for value in ("invalid_arg", "__no_such_state__"):
        assert CLEANUP.main(["--db", str(db_path), "--state", value]) == 2
        captured = capsys.readouterr()
        assert "结论：参数取值无效（invalid_arg，exit 2）" in captured.out
        assert "Traceback" not in captured.out + captured.err
        assert "IndexError" not in captured.out + captured.err


def test_help_documents_snapshot_then_preview_order(capsys):
    """--help 必须写明「先取快照，再只读预览」的顺序并点名 backup_db.py。"""
    with pytest.raises(SystemExit) as exc:
        CLEANUP.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "先取快照，再只读预览" in out
    assert "scripts/backup_db.py" in out
    assert "--apply" in out
    assert "empty_dataset exit 3" in out
    for phrase in ("仅用于 CI/巡检自检结论态映射", "不参与数据筛选", "不触发开库"):
        assert phrase in out
    # COD-340/COD-357：白名单与「压测/联调走独立库或独立 Key」提示写进 help。
    assert "does-not-exist" in out
    assert "glm-latest" in out
    assert "独立库或独立 Key" in out


def _seed_test_model(collector: StatsCollector, *, now: int) -> None:
    """线上现象：dim 里有一条 `does-not-exist` 测试模型失败行（无明细支撑）。"""
    conn = collector._db.connect()
    conn.execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model,"
        " credential_id, api_key_id, error_type, requests, ok_count)"
        " VALUES (?, 'admin', 'trae', 'does-not-exist', '', '', 'invalid_request', 1, 0)",
        (now // HOUR * HOUR,))
    conn.commit()


def test_test_model_rows_preview_and_apply(db, capsys):
    """COD-340：默认 dry-run 列出测试模型候选且库计数不变；--apply 删干净且不动其他模型。"""
    database, collector = db
    hour = 1_800_000_000 // HOUR * HOUR
    _seed(collector, now=hour)          # 真实模型 m 的孤儿 trae 分组（1 失败）
    _seed_test_model(collector, now=hour)
    db_path = Path(database.path)
    database.close()
    before = sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0]

    assert CLEANUP.main(["--db", str(db_path), "--dry-run"]) == 4
    out = capsys.readouterr().out
    assert "[测试模型]" in out and "does-not-exist" in out
    assert "测试模型白名单 does-not-exist 命中 1 组" in out
    assert "预览模式" in out
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0] == before, (
        "dry-run 不得改库")
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "其中测试模型白名单行 1 条" in out
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_hourly_dim WHERE model = 'does-not-exist'"
    ).fetchone()[0] == 0, "does-not-exist 分组必须清零"
    # 非白名单的真实业务模型行仍在（孤儿清理删的是 m 那条，zen 成功行保留）
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_hourly_dim WHERE model = 'm'").fetchone()[0] == 1
    detail = _apply_detail(db_path)
    assert detail["filter"]["test_model_names"] == ["does-not-exist"]
    assert detail["filter"]["test_model_groups"] == [
        [hour, "admin", "trae", "does-not-exist", "invalid_request"]]


def test_test_model_rows_apply_only_when_no_events(db, capsys):
    """明细全过期（oldest 为 None）时，仍按白名单清测试模型行，不动真实历史。"""
    database, collector = db
    hour = 1_800_000_000 // HOUR * HOUR
    _seed(collector, now=hour)
    _seed_test_model(collector, now=hour)
    conn = database.connect()
    conn.execute("DELETE FROM usage_events")
    conn.commit()
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "仅按测试模型白名单清理" in out
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_hourly_dim WHERE model = 'does-not-exist'"
    ).fetchone()[0] == 0
    # 真实模型的历史汇总行一行未动（明细已空，孤儿无法判定）
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_hourly_dim WHERE model = 'm'").fetchone()[0] == 2


def test_apply_and_dry_run_are_mutually_exclusive(db, capsys):
    """--apply 与 --dry-run 同时给 → argparse 用法错误（exit 2），一条不删。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    _seed_test_model(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    with pytest.raises(SystemExit) as exc:
        CLEANUP.main(["--db", str(db_path), "--apply", "--dry-run"])
    assert exc.value.code == 2
    assert "不能同时使用" in capsys.readouterr().err
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_hourly_dim WHERE model = 'does-not-exist'"
    ).fetchone()[0] == 1


def _seed_cod357(collector: StatsCollector, *, now: int) -> None:
    """COD-357 线上现象：三表都有 `does-not-exist`（含成功行），另有真实模型
    `glm-latest` 的成功明细与汇总，外加一条 trae 孤儿失败。"""
    collector.record(username="qoder-user", provider="qoder",
                     model="does-not-exist", ok=True, now=now)
    collector.record(username="qoder-user", provider="qoder",
                     model="does-not-exist", ok=True, now=now + 1)
    collector.record(username="kilo-user", provider="kilo",
                     model="glm-latest", ok=True, now=now + 2)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="invalid_request", now=now + 3)
    conn = collector._db.connect()
    conn.execute("DELETE FROM usage_events WHERE ok = 0")
    conn.execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model,"
        " credential_id, api_key_id, error_type, requests, ok_count)"
        " VALUES (?, 'admin', 'trae', 'does-not-exist', '', '',"
        " 'invalid_request', 1, 0)", (now,))
    conn.commit()


def _model_counts(db_path) -> dict[str, tuple[int, int, int]]:
    conn = sqlite3.connect(str(db_path))
    out = {}
    for model in ("does-not-exist", "glm-latest"):
        out[model] = tuple(
            conn.execute(f"SELECT COUNT(*) FROM {table} WHERE model = ?",
                         (model,)).fetchone()[0]
            for table in ("usage_events", "usage_hourly", "usage_hourly_dim"))
    return out


def test_cod357_cleans_does_not_exist_and_keeps_glm_latest(db, capsys):
    """COD-357：dry-run 只列 does-not-exist；--apply 三表清 does-not-exist，
    `glm-latest`（真实模型）成功行与汇总一概保留，并可从备份恢复。"""
    database, collector = db
    hour = 1_800_000_000 // HOUR * HOUR
    _seed_cod357(collector, now=hour)
    db_path = Path(database.path)
    database.close()
    before = _model_counts(db_path)
    assert before["does-not-exist"] == (2, 1, 2)
    assert before["glm-latest"] == (1, 1, 1)

    assert CLEANUP.main(["--db", str(db_path), "--dry-run"]) == 4
    out = capsys.readouterr().out
    assert "does-not-exist" in out
    assert "glm-latest" not in out, "真实模型 glm-latest 不得出现在待清理列表"
    assert _model_counts(db_path) == before, "dry-run 不得改库"

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    capsys.readouterr()
    after = _model_counts(db_path)
    assert after["does-not-exist"] == (0, 0, 0), "does-not-exist 三表必须清零"
    assert after["glm-latest"] == (1, 1, 1), "glm-latest 成功记录必须保留"
    backup_path = Path(_apply_detail(db_path)["backup"])
    assert backup_path.is_file(), "清理前应落本地备份"
    conn = sqlite3.connect(str(backup_path))
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_events WHERE model = 'does-not-exist'"
    ).fetchone()[0] == 2, "备份可用于恢复被清数据"
