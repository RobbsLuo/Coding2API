"""scripts/cleanup_invalid_stats.py 的白打判定与汇总同步测试。

脚本此前只被 ruff 检查、无测试：`_DbAdapter` 在 Database.transaction()
重构后坏掉也没被发现（rollup 调用 transaction() → AttributeError）。
"""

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
from tests.helpers.paths import load_script, script_path

SCRIPT = script_path("cleanup_invalid_stats")


def _load():
    return load_script("cleanup_invalid_stats")


CLEANUP = _load()


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "t.sqlite3")
    apply_schema(database.connect())
    yield database, StatsCollector(database)
    database.close()


def test_stale_only_when_other_provider_succeeded(db):
    """白打 = 本上游对该模型从无成功 + 另一上游有成功；其余一律保留。"""
    _database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")          # trae 白打
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    collector.record(username="u", provider="trae", model="typo", ok=False,
                     error_type="invalid_request")          # 两边都没成功 → 保留
    collector.record(username="u", provider="trae", model="dual", ok=True)   # 本上游成功过 → 保留
    collector.record(username="u", provider="trae", model="dual", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="upstream_error")           # 非 invalid → 不删
    stale = CLEANUP.stale_groups(collector._db.connect())
    assert [(p, m, c) for p, m, c, _low, _high in stale] == [("trae", "solo", 1)]


def test_delete_and_sync_hourly_aligns_aggregate(db):
    """删除后 sync_hourly 让小时汇总与明细严格一致（transaction 可用）。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    conn = database.connect()
    stale = CLEANUP.stale_groups(conn)
    assert CLEANUP.delete_stale(conn, stale) == 1
    conn.commit()
    CLEANUP.sync_hourly(conn, CLEANUP._deleted_hours(stale))
    rows = [tuple(r) for r in conn.execute(
        "SELECT provider, model, requests FROM usage_hourly ORDER BY provider")]
    assert rows == [("codebuddy", "solo", 1)]
    # 全维度表同口径清孤儿：否则失败趋势（/api/stats/error-trend）还报白打的失败。
    # 断言按删除前回读到的分组键逐行比对，不硬编码字段猜测。
    assert _dim_keys(conn, "trae", "invalid_request") == []
    remaining = [tuple(r) for r in conn.execute(
        "SELECT provider, model, error_type, requests, ok_count FROM usage_hourly_dim"
        " ORDER BY provider")]
    assert remaining == [("codebuddy", "solo", "", 1, 1)]


_DIM_KEY = ("hour_utc", "username", "provider", "model",
            "credential_id", "api_key_id", "error_type")


def _dim_keys(conn, provider: str, error_type: str) -> list[tuple]:
    """回读该 (provider, error_type) 在 dim 表里的分组键，不硬编码猜字段。"""
    return [tuple(r) for r in conn.execute(
        "SELECT hour_utc, username, provider, model, credential_id, api_key_id, "
        "error_type FROM usage_hourly_dim WHERE provider = ? AND error_type = ?",
        (provider, error_type))]


def _dim_row(conn, key: tuple) -> tuple | None:
    where = " AND ".join(f"{column} = ?" for column in _DIM_KEY)
    row = conn.execute(
        f"SELECT requests, ok_count FROM usage_hourly_dim WHERE {where}", key).fetchone()
    return tuple(row) if row is not None else None


def test_sync_hourly_deletes_dim_row_when_failure_count_hits_zero(db):
    """白打明细删完后其失败计数归 0，dim 行必须整行删除（不留 count=0 残行）。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    conn = database.connect()
    keys = _dim_keys(conn, "trae", "invalid_request")
    assert len(keys) == 1, "fixture 的该分组应只有一行 dim 汇总"
    assert _dim_row(conn, keys[0]) == (1, 0)

    stale = CLEANUP.stale_groups(conn)
    assert CLEANUP.delete_stale(conn, stale) == 1
    conn.commit()
    CLEANUP.sync_hourly(conn, CLEANUP._deleted_hours(stale))

    assert _dim_row(conn, keys[0]) is None, "分组键已无明细 → dim 行必须整行删除"
    assert _dim_keys(conn, "trae", "invalid_request") == []


def test_sync_hourly_keeps_permanent_dim_hours_outside_deleted_range(db):
    """dim 表的孤儿清理同样只能碰被删区间：区间外的永久汇总行与计数都不许变。"""
    database, collector = db
    old = int(time.time()) - 200 * 86400
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request", now=old)
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    collector.rollup_hourly()
    conn = database.connect()
    collector.purge_expired(90)                     # 明细没了，dim 汇总还在
    old_hour = (old // 3600) * 3600
    snapshot = tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone())
    assert snapshot == (1, 0)

    stale = CLEANUP.stale_groups(conn)               # 只剩最近那组白打明细
    assert [group[:2] for group in stale] == [("trae", "solo")]
    assert CLEANUP.delete_stale(conn, stale) == 1
    conn.commit()
    CLEANUP.sync_hourly(conn, CLEANUP._deleted_hours(stale))
    assert tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone()) == snapshot


def test_main_preview_and_apply(db, tmp_path, capsys):
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 0        # 默认只预览
    assert "共 1 条白打明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 0
    assert "已删除 1 条明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 1
    assert list(tmp_path.glob("t-*.sqlite3")), "apply 前必须留下备份"


def test_preview_is_read_only(db, tmp_path, capsys):
    """COD-151：预览不得写库，连文件属性都不能动。

    与 `tests/scripts/test_purge_failure_stats.py` 的只读断言同形：`Database(...)`
    不带 read_only 会在构造期 secure_dir/_secure_files 把 0644 的库改成 0600 并
    刷新 mtime，对一个「只预览」入口就是持久副作用。
    """
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()
    db_path.chmod(0o644)                       # 让「被收紧成 0600」可被观测
    # 先取 stat 再取哈希：读文件只动 atime，反过来顺序会误报 mtime 变化。
    before_stat = db_path.stat()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert CLEANUP.main(["--db", str(db_path)]) == 0
    assert "预览模式" in capsys.readouterr().out
    after_stat = db_path.stat()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert stat.S_IMODE(after_stat.st_mode) == 0o644, "预览不得改库文件权限"
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    assert not list(tmp_path.glob("t-*.sqlite3")), "预览不得产生备份稿"


def test_main_reports_nothing_to_clean(db, capsys):
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    assert CLEANUP.main(["--db", str(db_path)]) == 0
    assert "没有需要清理的记录" in capsys.readouterr().out


def test_main_rejects_missing_db(tmp_path):
    with pytest.raises(SystemExit):
        CLEANUP.main(["--db", str(tmp_path / "nope.sqlite3")])


def test_freeze_hit_protects_group_from_deletion(db):
    """COD-144 兜底：内容拒绝的归因在 access_freezes，同窗口有命中就整组保留。"""
    database, collector = db
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request", now=now)
    collector.record(username="u", provider="codebuddy", model="solo", ok=True, now=now)
    conn = database.connect()
    # 无命中：按原条件认定白打（正向：清理范围没被兜底顺手扩大掉）
    assert [(group[0], group[1], group[2]) for group in CLEANUP.stale_groups(conn)] == [
        ("trae", "solo", 1)]

    # 同 provider、窗口内命中一次内容拒绝 → 这组不再算白打（反向：证据不被清除）
    conn.execute("INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by)"
                 " VALUES ('u', 'trae', 'code=11128', ?, 'auto')",
                 (now + CLEANUP.FREEZE_WINDOW_SECONDS,))
    conn.commit()
    assert CLEANUP.stale_groups(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE error_type ="
                        " 'invalid_request'").fetchone()[0] == 1


def test_freeze_hit_outside_window_or_other_provider_does_not_protect(db):
    """兜底只认「同 provider + 窗口内」：别的渠道 / 窗口外的命中不改变判定。"""
    database, collector = db
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request", now=now)
    collector.record(username="u", provider="codebuddy", model="solo", ok=True, now=now)
    conn = database.connect()
    window = CLEANUP.FREEZE_WINDOW_SECONDS
    for subject, provider, at in (("u", "codebuddy", now),         # 另一个渠道
                                  ("u", "trae", now + window + 1),  # 窗口外（之后）
                                  ("u", "trae", now - window - 1)):  # 窗口外（之前）
        conn.execute("INSERT INTO access_freezes"
                     " (subject, provider, reason, frozen_at, frozen_by)"
                     " VALUES (?, ?, 'code=11128', ?, 'auto')", (subject, provider, at))
    conn.commit()
    assert [(group[0], group[1]) for group in CLEANUP.stale_groups(conn)] == [("trae", "solo")]


def test_content_rejected_rows_are_never_cleanup_targets(db):
    """新口径本身不在清理范围：content_rejected 明细一条都不删。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="content_rejected")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    conn = database.connect()
    assert CLEANUP.stale_groups(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE error_type ="
                        " 'content_rejected'").fetchone()[0] == 1
