"""scripts/cleanup_orphan_dim.py 的孤儿判定、删除与汇总同步测试。"""

from __future__ import annotations

import sqlite3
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
    CLEANUP.sync_hourly(conn, (groups[0][0], groups[-1][0]))
    rows = [tuple(r) for r in conn.execute(
        "SELECT provider, error_type, requests, ok_count FROM usage_hourly_dim")]
    assert rows == [("zen", "", 2, 2)]
    assert CLEANUP.failure_totals(conn, oldest=CLEANUP.oldest_detail_hour(conn)) == (0, 0)


def test_main_preview_apply_and_idempotent(db, capsys):
    """预览不写库；apply 备份并清理；第二次预览命中 0 组（幂等）。"""
    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "共 1 条孤儿失败数（1 组" in out
    assert "差 1" in out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_hourly_dim").fetchone()[0] == 2

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "已删除 1 条汇总行" in out
    assert "清理后：汇总失败合计 0，明细 ok=0 合计 0，差 0" in out
    assert list(db_path.parent.glob("t-*.sqlite3")), "apply 前必须留下备份"

    assert CLEANUP.main(["--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "共 0 条孤儿失败数（0 组" in out
    assert "没有需要清理的孤儿失败分组" in out


def test_main_reports_empty_events_and_missing_db(db, tmp_path, capsys):
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    assert CLEANUP.main(["--db", str(db_path)]) == 0
    assert "明细为空" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        CLEANUP.main(["--db", str(tmp_path / "nope.sqlite3")])


def test_apply_writes_one_audit_event_and_preview_does_not(db, capsys):
    """--apply 留一条审计（清理区间 + 分组清单 + 删除条数 + 备份）。"""
    import json

    database, collector = db
    _seed(collector, now=1_800_000_000)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 0
    capsys.readouterr()
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 0
    capsys.readouterr()
    rows = [tuple(row) for row in sqlite3.connect(str(db_path)).execute(
        "SELECT actor, action, detail FROM audit_events")]
    assert len(rows) == 1
    actor, action, detail = rows[0]
    assert (actor, action) == (
        "system:script:cleanup_orphan_dim", "stats.cleanup_orphan_dim")
    payload = json.loads(detail)
    assert set(payload) == {"filter", "deleted", "now", "backup"}
    assert payload["deleted"] == 1
    assert payload["filter"]["oldest_hour"] == 1_800_000_000 // HOUR * HOUR
    assert payload["filter"]["hours"] == [1_800_000_000 // HOUR * HOUR] * 2
    assert payload["filter"]["groups"] == [
        [1_800_000_000 // HOUR * HOUR, "u", "trae", "m", "invalid_request"]]
    assert Path(payload["backup"]).is_file()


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
