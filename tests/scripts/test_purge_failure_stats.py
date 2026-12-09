"""scripts/purge_failure_stats.py 的过滤、删除与汇总同步测试。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

import pytest

from src.db.conn import Database
from src.db.migrate import apply_schema
from src.stats.collector import StatsCollector
from src.stats.query import StatsQuery
from tests.helpers.paths import load_script

PURGE = load_script("purge_failure_stats")


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "t.sqlite3")
    apply_schema(database.connect())
    yield database, StatsCollector(database)
    database.close()


def _seed(collector: StatsCollector) -> None:
    """两条 qoder 失败 + 一条 zen 失败 + 一条成功（成功行永不被删）。"""
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="zen", model="m", ok=False,
                     error_type="upstream_error")
    collector.record(username="u", provider="qoder", model="m", ok=True)


def test_failure_groups_group_and_order(db):
    """分组口径：provider+model+error_type，按条数降序，并带最早/最晚时刻。"""
    _database, collector = db
    _seed(collector)
    groups = PURGE.failure_groups(collector._db.connect())
    assert [(g[0], g[2], g[3]) for g in groups] == [
        ("qoder", "invalid_request", 2), ("zen", "upstream_error", 1)]
    # 第 5/6 位是时间范围：单点数据下 first == last
    _p, _m, _e, _n, first_ts, last_ts = groups[0]
    assert first_ts == last_ts
    assert first_ts > 0


def test_filters_narrow_by_provider_and_error_type(db):
    """过滤条件只能收窄，成功行永不进入待删集合。"""
    _database, collector = db
    _seed(collector)
    conn = collector._db.connect()
    assert [g[3] for g in PURGE.failure_groups(conn, provider="qoder")] == [2]
    assert [g[3] for g in PURGE.failure_groups(conn, error_type="upstream_error")] == [1]
    assert PURGE.failure_groups(conn, provider="trae") == []


def test_days_filter_uses_window(db):
    """`--days` 只覆盖窗口内的失败明细。"""
    _database, collector = db
    conn = collector._db.connect()
    old = int(time.time()) - 3 * 86400
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type) "
        "VALUES ('old', ?, 'u', 'qoder', 'm', 0, 'invalid_request')", (old,))
    conn.commit()
    assert PURGE.failure_groups(conn, days=1) == []
    assert [g[3] for g in PURGE.failure_groups(conn, days=7)] == [1]


def test_delete_groups_keeps_success_rows(db):
    """删除只命中 ok=0，成功明细与其它渠道保持原样。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    assert PURGE.delete_groups(conn, provider="qoder") == 2
    conn.commit()
    remaining = [tuple(r) for r in conn.execute(
        "SELECT provider, ok FROM usage_events ORDER BY provider")]
    assert remaining == [("qoder", 1), ("zen", 0)]


def test_sync_hourly_aligns_aggregate(db):
    """删完重算：该小时 requests 下降，孤儿小时行被清掉。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request")
    conn.commit()
    PURGE.sync_hourly(conn, hours)
    rows = [tuple(r) for r in conn.execute(
        "SELECT provider, requests, ok_count FROM usage_hourly ORDER BY provider")]
    assert rows == [("qoder", 1, 1), ("zen", 1, 0)]
    # dim 表同步重算 + 孤儿清理：被删的 qoder/invalid_request 分组不得残留在 dim 里
    # （否则凭证/Key 维度统计与失败趋势会继续读到已删明细的失败行）。
    dim = [tuple(r) for r in conn.execute(
        "SELECT provider, error_type, requests, ok_count FROM usage_hourly_dim "
        "ORDER BY provider, error_type")]
    assert dim == [("qoder", "", 1, 1), ("zen", "upstream_error", 1, 0)]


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
    """失败分组计数归 0 后 dim 行整行删除：不留 requests=0 的残留行。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    keys = _dim_keys(conn, "qoder", "invalid_request")
    assert len(keys) == 1, "fixture 的该分组应只有一行 dim 汇总"
    assert _dim_row(conn, keys[0]) == (2, 0)

    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request")
    conn.commit()
    PURGE.sync_hourly(conn, hours)

    assert _dim_row(conn, keys[0]) is None, "分组键已无明细 → dim 行必须整行删除"
    assert _dim_keys(conn, "qoder", "invalid_request") == []


def test_sync_hourly_clears_dim_orphans(db):
    """`usage_hourly_dim`（失败趋势数据源）也要清孤儿：失败明细删掉后
    `/api/stats/error-trend` 不能再报那条已删的失败。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request")
    conn.commit()
    PURGE.sync_hourly(conn, hours)
    dim = [tuple(r) for r in conn.execute(
        "SELECT provider, error_type, requests, ok_count FROM usage_hourly_dim"
        " ORDER BY provider, error_type")]
    assert dim == [("qoder", "", 1, 1), ("zen", "upstream_error", 1, 0)]
    trend = StatsQuery(database).error_trend(
        since=hours[0], until=hours[1] + 3599, now=hours[1] + 3599)
    assert trend["failures"] == 1                      # 只剩 zen 那条
    assert trend["error_types"] == [
        {"error_type": "upstream_error", "failures": 1, "non_upstream": False}]


def test_sync_hourly_keeps_dim_rows_outside_range_and_matching(db):
    """孤儿清理只作用于本次区间且判定基于分组键：区间外的历史小时、以及键与
    明细完全对得上的行都不能误删。"""
    database, collector = db
    _seed(collector)
    old = int(time.time()) - 200 * 86400
    old_hour = (old // 3600) * 3600
    collector.record(username="u", provider="qoder", model="m", ok=True, now=old)
    collector.rollup_hourly()
    conn = database.connect()
    collector.purge_expired(90)                     # 明细没了，汇总还在
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly_dim WHERE hour_utc = ?",
                        (old_hour,)).fetchone()[0] == 1

    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder")
    conn.commit()
    PURGE.sync_hourly(conn, hours)
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly_dim WHERE hour_utc = ?",
                        (old_hour,)).fetchone()[0] == 1


def test_sync_hourly_keeps_permanent_hours_outside_deleted_range(db):
    """删除区间的孤儿清理不能碰历史小时：超出保留期的明细已被 retention 删掉，
    那些小时行是永久汇总（PROPOSAL §6），无条件清孤儿会整批删掉。"""
    database, collector = db
    _seed(collector)
    old = int(time.time()) - 200 * 86400
    collector.record(username="u", provider="qoder", model="m", ok=True, now=old)
    collector.rollup_hourly()
    conn = database.connect()
    collector.purge_expired(90)                     # 模拟保留期任务：明细没了，汇总还在
    old_hour = (old // 3600) * 3600
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly WHERE hour_utc = ?",
                        (old_hour,)).fetchone()[0] == 1

    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder")
    conn.commit()
    PURGE.sync_hourly(conn, hours)
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly WHERE hour_utc = ?",
                        (old_hour,)).fetchone()[0] == 1


def test_sync_hourly_keeps_permanent_dim_hours_outside_deleted_range(db):
    """dim 表的孤儿清理同样只能碰被删区间：区间外的永久汇总行与计数都不许变。"""
    database, collector = db
    _seed(collector)
    old = int(time.time()) - 200 * 86400
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request", now=old)
    collector.rollup_hourly()
    conn = database.connect()
    collector.purge_expired(90)                     # 明细没了，dim 汇总还在
    old_hour = (old // 3600) * 3600
    snapshot = tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone())
    assert snapshot == (1, 0)

    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder")      # 与旧行同分组键，只差小时
    conn.commit()
    PURGE.sync_hourly(conn, hours)
    assert tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone()) == snapshot


def test_main_preview_and_apply(db, tmp_path, capsys):
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder"]) == 0
    assert "共 2 条失败明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 4

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"]) == 0
    assert "已删除 2 条明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    assert list(tmp_path.glob("t-*.sqlite3")), "apply 前必须留下备份"


def test_main_all_flag_purges_every_failure(db, capsys):
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--all", "--apply", "--yes"]) == 0
    assert "已删除 3 条明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events WHERE ok = 0").fetchone()[0] == 0


def test_main_reports_zero_groups_baseline(db, capsys):
    """空库预览必须报「各分组 0 行」并提示先取生产快照，而不是「无需清理」。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--all"]) == 0
    out = capsys.readouterr().out
    assert "各分组 0 行" in out
    assert "不能作为「无需清理」的依据" in out
    assert "backup_db.py" in out


def test_main_preview_is_read_only(db, capsys):
    """预览只读：文件校验和不变、三张 usage 表行数不变、不落备份。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    counts = lambda: [sqlite3.connect(str(db_path)).execute(  # noqa: E731
        f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("usage_events", "usage_hourly", "usage_hourly_dim")]
    rows_before = counts()
    # 先计数再取哈希：开启的读写连接关闭时可能 checkpoint WAL，反过来会误报。
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder"]) == 0
    out = capsys.readouterr().out
    assert "目标库" in out
    assert " ~ " in out, "预览要给出每组的时间范围"
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert counts() == rows_before
    assert not list(db_path.parent.glob(f"{db_path.stem}-*.sqlite3")), \
        "预览不得产生备份稿"


def test_main_requires_filter_and_rejects_missing_db(db, tmp_path):
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    with pytest.raises(SystemExit):
        PURGE.main(["--db", str(db_path)])                    # 没给条件 → 拒绝
    with pytest.raises(SystemExit):
        PURGE.main(["--db", str(db_path), "--days", "0"])     # 非正窗口 → 拒绝
    with pytest.raises(SystemExit):
        PURGE.main(["--db", str(tmp_path / "nope.sqlite3"), "--all"])


def test_main_all_requires_yes_and_rejects_narrowing_flags(db):
    """`--all` 是「无条件删全部」：必须 --yes 二次确认，且不能叠加收窄条件。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    with pytest.raises(SystemExit):
        PURGE.main(["--db", str(db_path), "--all", "--apply"])       # 缺 --yes
    with pytest.raises(SystemExit):
        PURGE.main(["--db", str(db_path), "--all", "--days", "7"])   # 静默收窄


def test_days_cutoff_aligns_up_to_hour_boundary(db):
    """`--days` 切点按整点向上对齐：同一小时内只删掉切点之后的半段会被禁止。

    切点落在 10:30 时，实际删除起点是 11:00；10 点这一小时要么整小时都不删，
    要么整小时全删，绝不半删——否则 rollup 会把该小时汇总 REPLACE 成残缺值。
    """
    _database, collector = db
    conn = collector._db.connect()
    base = (int(time.time()) // 86400) * 86400 + 10 * 3600   # 某天 10:00
    assert PURGE.aligned_cutoff(base + 1800) == base + 3600    # 10:30 → 11:00
    assert PURGE.aligned_cutoff(base) == base + 3600, "整点切点也不切分该小时"
    for i in range(4):
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
            "error_type) VALUES (?, ?, 'u', 'qoder', 'm', 0, 'invalid_request')",
            (f"e{i}", base + i * 900))
    conn.commit()
    # 窗口截止 10:30（now - days*86400 = 10:30）→ 切点对齐到 11:00 → 一条都不删
    now = base + 1800 + 7 * 86400
    assert PURGE.failure_groups(conn, days=7, now=now) == []
    assert PURGE.delete_groups(conn, days=7, now=now) == 0
    # 窗口截止 09:30 → 切点 10:00 → 该小时四条全删
    now = base - 1800 + 7 * 86400
    assert PURGE.delete_groups(conn, days=7, now=now) == 4


def test_partial_delete_keeps_hourly_exact_and_warns(db, capsys):
    """同一小时内部分明细被删后：汇总不得被 REPLACE 成残缺值。

    构造「该小时汇总记了 4 条、明细只剩 3 条（别处删的）」的半删状态——旧版
    秒级切点或保留期裁剪都会留下这种偏差。脚本必须打 warning 且不重算该小时，
    而不是把它覆盖成 3。
    """
    database, collector = db
    conn = database.connect()
    hour = (int(time.time()) // 3600) * 3600
    for i in range(4):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=hour + i)
    collector.rollup_hourly()
    assert tuple(conn.execute(
        "SELECT requests FROM usage_hourly WHERE hour_utc = ?", (hour,)).fetchone()) == (4,)

    # 半删：绕过脚本直接删掉一条（模拟旧版秒级切点/保留期裁剪留下的偏差）
    conn.execute("DELETE FROM usage_events WHERE ts = ?", (hour,))
    conn.commit()

    hours = (hour, hour)
    PURGE.sync_hourly_guarded(conn, hours, {})
    conn.commit()
    assert tuple(conn.execute(
        "SELECT requests FROM usage_hourly WHERE hour_utc = ?", (hour,)).fetchone()) == (4,)
    assert tuple(conn.execute(
        "SELECT requests FROM usage_hourly_dim WHERE hour_utc = ?", (hour,)).fetchone()) == (4,)
    out = capsys.readouterr().out
    assert "warning:" in out
    assert "跳过的 1 个小时" in out
    assert "明细已不全" in out


def test_partial_hours_ignores_hours_fully_explained_by_this_run(db):
    """缺额全部由本次删除解释的小时不算残缺：整小时删除后汇总必须跟着归零。"""
    database, collector = db
    conn = database.connect()
    hour = (int(time.time()) // 3600) * 3600
    for i in range(3):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=hour + i)
    collector.rollup_hourly()
    where, params = "ok = 0", []
    hours = PURGE.hour_range(conn, where, params)
    doomed = PURGE.doomed_hours(conn, where, params)
    PURGE.delete_groups(conn)
    conn.commit()
    assert PURGE.partial_hours(conn, hours, doomed) == []
    assert PURGE.sync_hourly_guarded(conn, hours, doomed) == []
    conn.commit()
    # 明细全删 → 孤儿行清理掉，而不是留下 requests=3 的残缺汇总
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly WHERE hour_utc = ?",
                        (hour,)).fetchone()[0] == 0


def test_sync_hourly_guarded_noop_without_hours(db, capsys):
    """没有待删行（hours=None / 空区间）时只重算，不报残缺也不清孤儿。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    assert PURGE.partial_hours(conn, None) == []
    assert PURGE.sync_hourly_guarded(conn, None) == []
    assert "warning:" not in capsys.readouterr().out
