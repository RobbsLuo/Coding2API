"""scripts/purge_failure_stats.py 的过滤、删除与汇总同步测试。"""

from __future__ import annotations

import hashlib
import itertools
import os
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
COMMON = load_script("_common")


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
    groups = PURGE.failure_groups(collector._db.connect(), now=int(time.time()))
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
    now = int(time.time())
    assert [g[3] for g in PURGE.failure_groups(conn, provider="qoder", now=now)] == [2]
    assert [g[3] for g in PURGE.failure_groups(
        conn, error_type="upstream_error", now=now)] == [1]
    assert PURGE.failure_groups(conn, provider="trae", now=now) == []


def test_days_filter_uses_window(db):
    """`--days` 只覆盖窗口内的失败明细。"""
    _database, collector = db
    conn = collector._db.connect()
    old = int(time.time()) - 3 * 86400
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type) "
        "VALUES ('old', ?, 'u', 'qoder', 'm', 0, 'invalid_request')", (old,))
    conn.commit()
    now = int(time.time())
    assert PURGE.failure_groups(conn, days=1, now=now) == []
    assert [g[3] for g in PURGE.failure_groups(conn, days=7, now=now)] == [1]


def test_before_filter_uses_exclusive_upper_bound(db):
    """`--before` 是严格小于的秒级上界：切点整点行保留，之后的行也保留。"""
    database, _collector = db
    conn = database.connect()
    cutoff = 1_800_000_000
    rows = (("old", cutoff - 1), ("edge", cutoff), ("new", cutoff + 1))
    for row_id, ts in rows:
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
            "error_type) VALUES (?, ?, 'u', 'qoder', 'm', 0, 'invalid_request')",
            (row_id, ts))
    conn.commit()
    groups = PURGE.failure_groups(conn, provider="qoder", before=cutoff, now=cutoff)
    assert [(group[0], group[2], group[3]) for group in groups] == [
        ("qoder", "invalid_request", 1)]
    assert PURGE.delete_groups(conn, provider="qoder", before=cutoff,
                               now=cutoff) == 1
    conn.commit()
    assert [row[0] for row in conn.execute(
        "SELECT id FROM usage_events ORDER BY id")] == ["edge", "new"]


def test_before_is_parsed_as_local_time(db):
    """CLI 的 `--before` 按本地时间解析，与 failure_baseline / 面板同口径。"""
    expected = int(time.mktime(
        time.strptime("2026-12-25 12:57:00", "%Y-%m-%d %H:%M:%S")))
    assert PURGE._parse_before_ts("2026-12-25 12:57:00") == expected


def test_main_before_preview_and_apply_with_provider_and_error_type(db, capsys):
    """按修复上线时点隔离：只删该时点之前的 zen invalid_request。"""
    import json

    database, _collector = db
    conn = database.connect()
    cutoff = 1_800_000_000
    for row_id, ts, provider, error_type in (
            ("old", cutoff - 1, "zen", "invalid_request"),
            ("edge", cutoff, "zen", "invalid_request"),
            ("upstream", cutoff - 1, "zen", "upstream_error")):
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
            "error_type) VALUES (?, ?, 'u', ?, 'm', 0, ?)",
            (row_id, ts, provider, error_type))
    conn.commit()
    db_path = Path(database.path)
    database.close()
    before_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cutoff))
    assert PURGE.main(["--db", str(db_path), "--provider", "zen",
                       "--error-type", "invalid_request",
                       "--before", before_text, "--apply"]) == 4
    out = capsys.readouterr().out
    assert "共 1 条失败明细" in out
    rows = [row[0] for row in sqlite3.connect(str(db_path)).execute(
        "SELECT id FROM usage_events ORDER BY id")]
    assert rows == ["edge", "upstream"]
    payload = json.loads(_audit_rows(db_path)[0][3])
    assert payload["filter"]["before"] == cutoff
    assert payload["deleted"] == 1


def test_main_rejects_bad_before_and_all_combination(db, capsys):
    """`--before` 格式错 / 与 `--all` 叠加都在开库前拒绝（exit 2）。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--provider", "qoder",
                    "--before", "2026/12/25"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--all",
                    "--before", "2026-12-25 12:57:00"])
    assert excinfo.value.code == 2
    assert "不能与" in capsys.readouterr().err


def test_failure_groups_cutoff_uses_given_now_aligned_up(db):
    """`days` 的切点用调用方给的 now，且向上对齐到整点：边界小时不半删。"""
    _database, collector = db
    conn = collector._db.connect()
    now = 1_800_000_000
    raw = now - 7 * 86400                              # 恰好整点
    assert raw % 3600 == 0
    for row_id, ts in (("edge", raw), ("inside", raw + 3600)):
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
            "error_type) VALUES (?, ?, 'u', 'qoder', 'm', 0, 'invalid_request')",
            (row_id, ts))
    conn.commit()
    # 切点落在整点上 → 上取一小时，`now - 7*86400` 那一小时整小时保留
    assert [g[3] for g in PURGE.failure_groups(conn, days=7, now=now)] == [1]
    # now 往后走一点，切点仍对齐同一小时：命中集合不变（不切分边界小时）
    assert [g[3] for g in PURGE.failure_groups(conn, days=7, now=now + 1)] == [1]


def test_delete_groups_keeps_success_rows(db):
    """删除只命中 ok=0，成功明细与其它渠道保持原样。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    assert PURGE.delete_groups(conn, provider="qoder", now=int(time.time())) == 2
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
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request",
                        now=int(time.time()))
    conn.commit()
    COMMON._sync_hourly(conn, hours)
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
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request",
                        now=int(time.time()))
    conn.commit()
    COMMON._sync_hourly(conn, hours)

    assert _dim_row(conn, keys[0]) is None, "分组键已无明细 → dim 行必须整行删除"
    assert _dim_keys(conn, "qoder", "invalid_request") == []


def test_sync_hourly_clears_dim_orphans(db):
    """`usage_hourly_dim`（失败趋势数据源）也要清孤儿：失败明细删掉后
    `/api/stats/error-trend` 不能再报那条已删的失败。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    hours = PURGE.hour_range(conn, "ok = 0", [])
    PURGE.delete_groups(conn, provider="qoder", error_type="invalid_request",
                        now=int(time.time()))
    conn.commit()
    COMMON._sync_hourly(conn, hours)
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
    PURGE.delete_groups(conn, provider="qoder", now=int(time.time()))
    conn.commit()
    COMMON._sync_hourly(conn, hours)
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
    PURGE.delete_groups(conn, provider="qoder", now=int(time.time()))
    conn.commit()
    COMMON._sync_hourly(conn, hours)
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
    PURGE.delete_groups(conn, provider="qoder", now=int(time.time()))  # 同组键，只差小时
    conn.commit()
    COMMON._sync_hourly(conn, hours)
    assert tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone()) == snapshot


def test_main_preview_and_apply(db, tmp_path, capsys):
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder"]) == 4
    assert "共 2 条失败明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 4

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"]) == 4
    assert "已删除 2 条明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    assert list(tmp_path.glob("t-*.sqlite3")), "apply 前必须留下备份"


MONO = itertools.count(1_000_000_000)


def _monotonic_time() -> int:
    """模拟真实时钟：每次调用都往后走一秒（跨秒边界正是漂移的成因）。"""
    return next(MONO)


def test_main_preview_and_apply_share_one_now(db, capsys, monkeypatch):
    """`main()` 只采一次 now：同一次 --apply 的预览与删除用同一时间基准。

    边界行（`ts == now - 7*86400`）在第二次采样下会落到窗口外：若删除侧再取一次
    时间，预览列出的行就不会被删。这里让 `time.time()` 每次调用都递增，断言删除
    条数与预览命中条数一致，且窗口外的行既不列出也不删。
    """
    database, collector = db
    db_path = Path(database.path)
    now = 1_000_000_000
    raw = now - 7 * 86400
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request", now=PURGE.aligned_cutoff(raw) + 60)
    collector.record(username="u", provider="zen", model="m", ok=False,
                     error_type="upstream_error", now=raw - 1)
    database.close()

    monkeypatch.setattr(PURGE.time, "time", _monotonic_time)
    assert PURGE.main(["--db", str(db_path), "--days", "7", "--apply"]) == 4
    out = capsys.readouterr().out
    assert "时间基准 now=1000000000" in out
    assert "共 1 条失败明细" in out                       # 边界行列出，窗口外不列
    assert "已删除 1 条明细（时间基准 now=1000000000，预览命中 1 条）" in out
    conn = sqlite3.connect(str(db_path))
    assert [r[0] for r in conn.execute(
        "SELECT provider FROM usage_events ORDER BY provider")] == ["zen"]


def test_main_all_is_preview_only_and_never_deletes(db, capsys):
    """`--all` 只允许预览：即使叠 `--apply --yes` 也拒绝，必须先指定渠道+错误码。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--all"]) == 4
    out = capsys.readouterr().out
    assert "共 3 条失败明细" in out
    assert "预览模式" in out
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--all", "--apply", "--yes"])
    assert excinfo.value.code == 2
    assert "必须显式指定 --provider 和 --error-type" in capsys.readouterr().err
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events WHERE ok = 0").fetchone()[0] == 3


def test_main_reports_empty_dataset(db, capsys):
    """空库：先只读取证（路径/大小/mtime/三表行数），结论是「无数据·无法判定」exit 3。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    before = db_path.stat()
    assert PURGE.main(["--db", str(db_path), "--all"]) == 3
    out = capsys.readouterr().out
    assert f"取证：库 {db_path.resolve()}（{before.st_size} 字节" in out
    assert "usage_events=0 行 / usage_hourly=0 行 / usage_hourly_dim=0 行" in out
    assert "各分组 0 行" in out
    assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
    assert "无需清理" not in out
    assert "backup_db.py" in out
    assert not list(db_path.parent.glob(f"{db_path.stem}-*.sqlite3")), "空库不落备份"


def test_main_flags_log_only_db_as_not_production(tmp_path, capsys):
    """只写过日志的库（COD-215 现场）：空库结论要附带「这份库不是生产数据」。"""
    database = Database(tmp_path / "logonly.sqlite3")
    apply_schema(database.connect())
    conn = database.connect()
    conn.execute("INSERT INTO log_events (ts, level, logger, message) "
                 "VALUES (1, 'INFO', 'x', 'y')")
    conn.commit()
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--all"]) == 3
    out = capsys.readouterr().out
    assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
    assert "log_events=1 行而三表全空" in out
    assert "不是生产数据" in out
    assert "backup_db.py" in out


def test_main_reports_no_matches_on_non_empty_db(db, capsys):
    """有数据但条件未命中 → 「有数据·无需清理」exit 0，与空库可区分。

    取值必须**合法**（COD-238）：`zen` 库内有行（成功行），只是没有失败行；
    取值打错走 `invalid_arg`，不再落这条分支。
    """
    database, collector = db
    _seed(collector)                                  # 只有 qoder 失败 + qoder 成功
    collector.record(username="u", provider="zen", model="m", ok=True)
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--provider", "zen",
                       "--error-type", "invalid_request"]) == 0
    out = capsys.readouterr().out
    assert "usage_events=5 行" in out
    # 非空库的 no_matches 只输出取证行，不带空库说明（COD-239）。
    assert "三表全空时本机空库不能作为「已清理」的依据" not in out
    assert "结论：有数据·无需清理（no_matches，exit 0）" in out


def test_main_rejects_misspelled_provider(db, capsys):
    """`--provider qoderr` → 参数取值无效 exit 2，结论行里不得出现 no_matches。

    巡检按退出码/结论行判断，拼错若落 no_matches(exit 0) 就会被读成「已清理干净」。
    """
    database, collector = db
    _seed(collector)                                  # 库内确有 qoder 失败行
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--provider", "qoderr"]) == 2
    captured = capsys.readouterr()
    assert "结论：参数取值无效（invalid_arg，exit 2）" in captured.out
    assert "--provider 'qoderr' 不在库内现有渠道里" in captured.out
    assert "qoder" in captured.out                    # 告警里列出库内现有渠道
    assert "no_matches" not in captured.out
    assert "各分组" not in captured.out                # 未进入清理判定
    assert "预览模式" not in captured.out


def test_main_rejects_misspelled_error_type(db, capsys):
    """`--error-type rate_limt` → 参数取值无效 exit 2，且报出白名单。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--error-type", "rate_limt"]) == 2
    out = capsys.readouterr().out
    assert "结论：参数取值无效（invalid_arg，exit 2）" in out
    assert "--error-type 'rate_limt' 不在白名单里" in out
    assert "invalid_request" in out                    # 白名单列出来便于核对拼写
    assert "no_matches" not in out


def test_main_reports_all_invalid_args_at_once(db, capsys):
    """两个参数都非法时一次列全，不早退到第一个。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    assert PURGE.main(["--db", str(db_path), "--provider", "qoderr",
                       "--error-type", "rate_limt"]) == 2
    out = capsys.readouterr().out
    assert "--provider 'qoderr'" in out and "--error-type 'rate_limt'" in out


def test_main_empty_db_prefers_empty_dataset_over_invalid_arg(tmp_path, capsys):
    """空库 + `--provider` → 优先 empty_dataset（exit 3），取值问题降级为说明行（COD-247）。"""
    database = Database(tmp_path / "empty.sqlite3")
    apply_schema(database.connect())
    db_path = Path(database.path)
    database.close()
    for provider in ("qoder", "qoderr"):
        assert PURGE.main(["--db", str(db_path), "--provider", provider]) == 3
        out = capsys.readouterr().out
        assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
        assert "invalid_arg" not in out
        assert "参数取值无效" not in out
        assert "usage_events 无任何数据" in out
        assert f"--provider '{provider}' 不在库内现有渠道里" in out
        assert "各分组 0 行" in out
        assert "backup_db.py" in out


def test_invalid_arg_note_accepts_valid_values_and_ignores_unset(db, capsys):
    """合法取值 / 不给参数 → 说明为空（`--days`、`--all` 不受本校验影响）。"""
    known = {"qoder"}
    assert PURGE.invalid_arg_note(provider=None, error_type=None,
                                  known_providers=known) == ""
    assert PURGE.invalid_arg_note(provider="qoder", error_type="invalid_request",
                                  known_providers=known) == ""
    assert PURGE.invalid_arg_note(provider="QODER", error_type=None,
                                  known_providers=known) != ""   # 严格全等，不折叠大小写


def test_main_state_flag_accepts_legal_and_rejects_bad_values(db, capsys):
    """`--state` 校验（_common.validate_state）：合法三态继续，invalid_arg/未知值
    走同一条路径 exit 2，无 traceback。筛选参数齐全，故校验能执行到。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    # 合法三态：不改变默认清理判定
    assert PURGE.main(["--db", str(db_path), "--provider", "qoder",
                       "--state", "matches"]) == 4
    capsys.readouterr()
    # invalid_arg 与未知取值走同一条路径（只有单一实现）
    for value in ("invalid_arg", "__no_such_state__"):
        assert PURGE.main(["--db", str(db_path), "--provider", "qoder",
                           "--state", value]) == 2
        out = capsys.readouterr()
        assert "结论：参数取值无效（invalid_arg，exit 2）" in out.out
        assert "Traceback" not in out.out + out.err
        assert "IndexError" not in out.out + out.err


def test_main_missing_filter_reported_before_state_validation(db, capsys):
    """COD-260：缺筛选参数的结论不得被 `--state` 的 invalid_arg 盖掉。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    # ① 缺筛选参数 + `--state` 合法：报缺参数，不是 invalid_arg 结论行
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--state", "matches"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "必须给出 --provider / --error-type / --days / --before / --all 之一" in err
    assert "invalid_arg" not in err
    # ② 缺筛选参数 + `--state` 也非法：错误优先指向缺失的筛选参数
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--state", "__bad__"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "必须给出 --provider / --error-type / --days / --before / --all 之一" in err
    assert "__bad__" not in err
    # ③ 筛选参数齐全 + `--state` 非法：此时才落 invalid_arg 结论（exit 2）
    assert PURGE.main(["--db", str(db_path), "--provider", "qoder",
                       "--state", "__bad__"]) == 2
    out = capsys.readouterr().out
    assert "结论：参数取值无效（invalid_arg，exit 2）" in out
    assert "__bad__" in out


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

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder"]) == 4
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
    秒级切点或保留期裁剪都会留下这种偏差。`sync_hourly_guarded` 的 rollup 虽然是
    收窄到删除区间的（不是全表），但整行 REPLACE 没有按小时跳过的开关，所以它必须
    把不安全小时的汇总行原样放回，而不是把它覆盖成 3。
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
    skipped = COMMON.sync_hourly_guarded(conn, hours, {})
    conn.commit()
    assert skipped == [hour]
    assert tuple(conn.execute(
        "SELECT requests FROM usage_hourly WHERE hour_utc = ?", (hour,)).fetchone()) == (4,)
    assert tuple(conn.execute(
        "SELECT provider, error_type, requests FROM usage_hourly_dim "
        "WHERE hour_utc = ?", (hour,)).fetchone()) == ("qoder", "invalid_request", 4)
    out = capsys.readouterr().out
    assert "warning:" in out
    assert "跳过的 1 个小时" in out
    assert "明细已不全" in out


def test_guarded_rollup_covers_all_hours_next_to_unsafe_one(db, capsys):
    """兜底必须是「跳过不安全小时」而非「只重算安全小时」。

    安全小时若在删完后仍有明细行，收窄后的重算会把它更新成新值；不安全（半删）
    小时保持原值。反例：把 safe 的区间当参数传给 rollup 时，不安全小时
    照样被整行 REPLACE 成残缺值（本轮评审打回的那个 bug）。
    """
    database, collector = db
    conn = database.connect()
    base = (int(time.time()) // 3600) * 3600
    unsafe, safe = base, base + 3600
    for hour, count in ((unsafe, 4), (safe, 2)):
        for i in range(count):
            collector.record(username="u", provider="qoder", model="m", ok=False,
                             error_type="invalid_request", now=hour + i)
    collector.rollup_hourly()
    # 不安全小时半删（别处删的）；安全小时明细保持完整（本次一条没删）
    conn.execute("DELETE FROM usage_events WHERE ts = ?", (unsafe,))
    conn.commit()

    skipped = PURGE.sync_hourly_guarded(conn, (unsafe, safe), {})
    conn.commit()
    assert skipped == [unsafe]
    assert conn.execute("SELECT requests FROM usage_hourly WHERE hour_utc = ?",
                        (unsafe,)).fetchone()[0] == 4
    assert conn.execute("SELECT requests FROM usage_hourly WHERE hour_utc = ?",
                        (safe,)).fetchone()[0] == 2
    assert "跳过的 1 个小时" in capsys.readouterr().out


def test_partial_hours_compares_content_rejected_requests(db):
    """残缺判定与 rollup 同口径：`requests` 扣掉内容拒绝，不是 COUNT(*)。

    内容拒绝的明细进库但 `requests` 记 0；拿 COUNT(*) 去比 SUM(requests) 会把
    「4 条明细里 2 条内容拒绝」误判成残缺。
    """
    database, collector = db
    conn = database.connect()
    hour = (int(time.time()) // 3600) * 3600
    for i in range(2):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=hour + i)
    for i in range(2):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="content_rejected", now=hour + 10 + i)
    collector.rollup_hourly()
    assert conn.execute("SELECT requests FROM usage_hourly WHERE hour_utc = ?",
                        (hour,)).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE ok = 0"
                        ).fetchone()[0] == 4
    assert COMMON.partial_hours(conn, (hour, hour), {}) == []

    # 真的少了明细才判残缺：删掉一条计数的 invalid_request
    conn.execute("DELETE FROM usage_events WHERE ts = ?", (hour,))
    conn.commit()
    assert COMMON.partial_hours(conn, (hour, hour), {}) == [hour]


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
    doomed = {table: COMMON.doomed_groups(conn, where, params, table)
              for table in PURGE._HOUR_TABLES}
    PURGE.delete_groups(conn, now=0)
    conn.commit()
    assert COMMON.partial_hours(conn, hours, doomed) == []
    assert COMMON.sync_hourly_guarded(conn, hours, doomed) == []
    conn.commit()
    # 明细全删 → 孤儿行清理掉，而不是留下 requests=3 的残缺汇总
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly WHERE hour_utc = ?",
                        (hour,)).fetchone()[0] == 0


def test_sync_hourly_guarded_noop_without_hours(db, capsys):
    """没有待删行（hours=None / 空区间）时只重算，不报残缺也不清孤儿。"""
    database, collector = db
    _seed(collector)
    conn = database.connect()
    assert COMMON.partial_hours(conn, None) == []
    assert PURGE.sync_hourly_guarded(conn, None) == []
    assert "warning:" not in capsys.readouterr().out


_HOUR = 3600


def _all_columns(conn, table: str, hour: int) -> list[tuple]:
    """回读某小时的所有汇总行（整行原值），用于「逐字段不变」断言。"""
    return [tuple(row) for row in conn.execute(
        f"SELECT * FROM {table} WHERE hour_utc = ? ORDER BY rowid", (hour,))]


def test_rollup_scope_excludes_hours_outside_deleted_range(db, capsys):
    """删除区间外、明细已被裁剪的小时：汇总整行逐字段不变。

    旧实现调用 `rollup_hourly()`（since=None）做全表重算，把这些小时的汇总
    整行 REPLACE 成残缺值（明细早就被保留期删了，重算只会交出空结果/残值）。
    现在重算范围收窄到本次删除区间，区间外一行都不碰。
    """
    database, collector = db
    conn = database.connect()
    base = (int(time.time()) // _HOUR) * _HOUR
    stale, doomed_hour = base - 2 * _HOUR, base
    # 区间外：明细稍后被保留期裁掉，汇总行保留（永久汇总）
    for i in range(3):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=stale + i)
    # 区间内：本次要删的一条失败明细
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request", now=doomed_hour)
    collector.rollup_hourly()
    # 模拟保留期裁剪：只删 stale 那小时的明细，汇总行永久保留
    conn.execute("DELETE FROM usage_events WHERE ts < ?", (doomed_hour,))
    conn.commit()
    before = {table: _all_columns(conn, table, stale) for table in PURGE._HOUR_TABLES}
    assert before["usage_hourly"] and before["usage_hourly_dim"]
    assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE ts < ?",
                        (doomed_hour,)).fetchone()[0] == 0

    where, params = "ok = 0 AND ts >= ?", [doomed_hour]
    hours = PURGE.hour_range(conn, where, params)
    assert hours == (doomed_hour, doomed_hour)
    doomed = {table: COMMON.doomed_groups(conn, where, params, table)
              for table in PURGE._HOUR_TABLES}
    PURGE.delete_groups(conn, now=0)
    conn.commit()
    assert COMMON.sync_hourly_guarded(conn, hours, doomed) == []
    conn.commit()
    for table in PURGE._HOUR_TABLES:
        assert _all_columns(conn, table, stale) == before[table], table
    assert "warning:" not in capsys.readouterr().out


def test_rollup_scope_is_subset_of_partial_hours_range(db, monkeypatch):
    """不变量：rollup 的重算范围 ⊆ partial_hours 的扫描范围（不再有 since=None）。"""
    database, collector = db
    conn = database.connect()
    base = (int(time.time()) // _HOUR) * _HOUR
    for i in range(2):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=base + i)
    collector.rollup_hourly()

    calls: list[dict[str, object]] = []
    original = StatsCollector.rollup_hourly

    def spy(self, since=None, until=None):
        calls.append({"since": since, "until": until})
        return original(self, since=since, until=until)

    monkeypatch.setattr(StatsCollector, "rollup_hourly", spy)
    hours = PURGE.hour_range(conn, "ok = 0", [])
    COMMON._sync_hourly(conn, hours)
    conn.commit()

    assert calls == [{"since": hours[0], "until": hours[1] + _HOUR}]
    assert calls[0]["since"] is not None, "不允许再出现 since=None 的全表重算"


def test_rollup_scope_keeps_unsafe_hour_inside_range(db, capsys):
    """区间内被判不安全的小时仍走快照-还原：收窄范围后这条路径照旧生效。"""
    database, collector = db
    conn = database.connect()
    base = (int(time.time()) // _HOUR) * _HOUR
    unsafe, doomed_hour = base, base + _HOUR
    for i in range(3):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=unsafe + i)
    collector.record(username="u", provider="zen", model="m", ok=False,
                     error_type="upstream_error", now=doomed_hour)
    collector.rollup_hourly()
    conn.execute("DELETE FROM usage_events WHERE ts = ?", (unsafe,))  # 别处删的
    conn.commit()
    before = _all_columns(conn, "usage_hourly_dim", unsafe)

    where, params = "ok = 0 AND ts >= ?", [doomed_hour]
    hours = (unsafe, doomed_hour)
    doomed = {table: COMMON.doomed_groups(conn, where, params, table)
              for table in PURGE._HOUR_TABLES}
    assert PURGE.delete_groups(conn, provider="zen", now=0) == 1
    conn.commit()
    skipped = PURGE.sync_hourly_guarded(conn, hours, doomed)
    conn.commit()
    assert skipped == [unsafe]
    assert _all_columns(conn, "usage_hourly_dim", unsafe) == before
    assert "跳过的 1 个小时" in capsys.readouterr().out


def test_rollup_scope_recomputes_complete_hour_inside_range(db):
    """区间内明细完整的小时照常重算：失败计数按删除行数下降。"""
    database, collector = db
    conn = database.connect()
    base = (int(time.time()) // _HOUR) * _HOUR
    for i in range(4):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=base + i)
    collector.record(username="u", provider="zen", model="m", ok=True, now=base + 10)
    collector.rollup_hourly()
    assert conn.execute("SELECT SUM(requests) FROM usage_hourly WHERE hour_utc = ?",
                        (base,)).fetchone()[0] == 5

    where, params = "ok = 0", []
    hours = PURGE.hour_range(conn, where, params)
    doomed = {table: COMMON.doomed_groups(conn, where, params, table)
              for table in PURGE._HOUR_TABLES}
    assert PURGE.delete_groups(conn, provider="qoder", now=0) == 4
    conn.commit()
    assert COMMON.sync_hourly_guarded(conn, hours, doomed) == []
    conn.commit()
    assert conn.execute("SELECT SUM(requests), SUM(ok_count) FROM usage_hourly"
                        " WHERE hour_utc = ?", (base,)).fetchone()[0:2] == (1, 1)
    assert conn.execute("SELECT COUNT(*) FROM usage_hourly_dim"
                        " WHERE provider = 'qoder'").fetchone()[0] == 0


# --- 公开契约钉死（COD-164）：脚本只用 collector.hourly_rollup_spec ---------

def test_purge_does_not_import_collector_private_constants():
    """脚本源码不再出现 collector 的私有常量名（契约守门）。"""
    for name in ("_HOURLY_ROLLUP_EXPRESSIONS", "_HOURLY_TABLES"):
        assert name not in Path(PURGE.__file__).read_text(encoding="utf-8")
        assert name not in Path(load_script("_common").__file__).read_text(
            encoding="utf-8")


def test_generated_sql_bytes_match_public_spec(db):
    """脚本生成的 SQL 与改动前逐字节一致（列/键/表达式组合钉死）。"""
    from src.stats.collector import hourly_rollup_spec

    conn = db[0].connect()
    spec = hourly_rollup_spec("usage_hourly_dim")
    keys = ", ".join(spec.expressions[c] for c in spec.conflict_key)
    requests = spec.expressions["requests"]
    expected_events = (
        f"SELECT {keys}, {requests} AS requests FROM usage_events "
        f"WHERE ok = 0 GROUP BY {keys}")
    captured: list[str] = []
    conn.set_trace_callback(captured.append)
    COMMON.doomed_groups(conn, "ok = 0", [], "usage_hourly_dim")
    conn.set_trace_callback(None)
    assert captured[0] == expected_events
    # usage_hourly 与 dim 只差冲突键/表达式，同一份模板逐字节可复现
    assert keys != ", ".join(
        hourly_rollup_spec("usage_hourly").expressions[c]
        for c in hourly_rollup_spec("usage_hourly").conflict_key)


def test_rollup_spec_reads_fields_not_positions(monkeypatch):
    """collector 调整列顺序/冲突键后脚本跟着变：证明按字段取值、无位置耦合。"""
    from dataclasses import replace as dc_replace

    import src.stats.collector as collector_mod

    spec = collector_mod.hourly_rollup_spec("usage_hourly_dim")
    # 列顺序翻转 + 表达式改写 + 冲突键缩短：脚本生成的 SQL 必须逐字节跟着变，
    # 若哪一侧按位置解包（旧 `(columns, conflict)` 元组）就会读到错的东西。
    flipped = dc_replace(spec, columns=tuple(reversed(spec.columns)),
                         conflict_key=spec.conflict_key[:2],
                         expressions={**spec.expressions, "requests": "SUM(ok)"})
    monkeypatch.setattr(collector_mod, "hourly_rollup_spec",
                        lambda table: flipped)
    assert COMMON.hourly_columns("usage_hourly_dim") == flipped.columns
    assert COMMON.hourly_conflict_keys("usage_hourly_dim") == spec.conflict_key[:2]
    keys = ", ".join(flipped.expressions[c] for c in spec.conflict_key[:2])
    assert COMMON.events_hourly_sql("usage_hourly_dim", "ok = 0") == (
        f"SELECT {keys}, SUM(ok) AS requests FROM usage_events "
        f"WHERE ok = 0 GROUP BY {keys}")



@pytest.mark.parametrize("table", ["usage_hourly", "usage_hourly_dim"])
def test_doomed_groups_empty_table_returns_nothing(db, table):
    """口径 helper 的空表情形：没有命中行就是空 dict（不是 None / 报错）。"""
    database, _collector = db
    assert COMMON.doomed_groups(database.connect(), "ok = 0", [], table) == {}


def test_hour_groups_single_group_multiple_rows(db):
    """口径 helper 的单组多行情形：明细按小时+冲突键聚成一组，requests 求和不重复。"""
    database, collector = db
    conn = database.connect()
    hour = (int(time.time()) // 3600) * 3600
    for i in range(3):
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=hour + i)
    collector.rollup_hourly()
    recorded = COMMON._hour_groups(conn, (hour, hour), "usage_hourly",
                                   from_events=False)
    live = COMMON._hour_groups(conn, (hour, hour), "usage_hourly", from_events=True)
    assert recorded == live                      # 汇总行与明细聚合同值
    assert list(recorded.values()) == [3]        # 3 行明细 → 一组、requests=3
    # 键元组长度就是 collector 的冲突键个数（口径不在这里重推）
    assert len(next(iter(recorded))) == len(COMMON.hourly_conflict_keys("usage_hourly"))
def _audit_rows(db_path) -> list[tuple]:
    return [tuple(row) for row in sqlite3.connect(str(db_path)).execute(
        "SELECT actor, action, target, detail, ip, ok FROM audit_events")]


def test_apply_writes_one_audit_event_and_preview_does_not(db, capsys):
    """--apply 留一条可查的审计（过滤参数 / 删除条数 / now / 备份文件名）。"""
    import json

    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder"]) == 4
    capsys.readouterr()
    assert _audit_rows(db_path) == []                 # 预览不写库

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"]) == 4
    out = capsys.readouterr().out
    rows = _audit_rows(db_path)
    assert len(rows) == 1
    actor, action, target, detail, ip, ok = rows[0]
    assert (actor, action, target, ip, ok) == (
        "system:script:purge_failure_stats", "stats.purge_failure", None, None, 1)
    payload = json.loads(detail)
    assert set(payload) == {"filter", "deleted", "now", "backup",
                           "db", "groups", "range", "script",
                           "skipped_hours"}
    # 没有 unsafe 小时也写 []（detail 结构稳定，便于断言「汇总是否全同步」）。
    assert payload["skipped_hours"] == []
    assert payload["deleted"] == 2
    assert payload["filter"] == {"all": False, "provider": "qoder",
                                 "error_type": None, "days": None,
                                 "before": None}
    assert f"时间基准 now={payload['now']}" in out
    assert Path(payload["backup"]).is_file()          # 备份文件名对得上磁盘
    # 「删的是哪个库」不再靠猜：库与备份都是绝对路径、同目录，互相印证。
    assert payload["db"] == str(db_path.resolve())
    assert Path(payload["db"]).is_file()
    assert Path(payload["backup"]).parent == Path(payload["db"]).parent
    assert payload["script"] == "purge_failure_stats"
    # 命中分组与各分组删除数：与 stdout 逐行同源，事后可复原一次删除。
    assert payload["groups"] == [{"key": ["qoder", "m", "invalid_request"],
                                  "deleted": 2}]
    assert "qoder" in out and "x2" in out
    # range：无 --days 时筛选下界为空，命中行覆盖的真实时间范围仍有值。
    assert payload["range"]["days"] is None
    assert payload["range"]["since"] is None
    assert payload["range"]["first_ts"] <= payload["range"]["last_ts"]
    assert "已删除 2 条明细" in out and "已写入" in out


def test_apply_audit_records_days_cutoff_in_range(db, capsys):
    """`--days N` 的筛选下界（整点对齐切点）与相对路径都落进 detail。"""
    import json

    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()
    relative = os.path.relpath(db_path, Path.cwd())

    # 命中分组 → 结论 exit 4（COD-185 三态口径），与是否 --apply 无关。
    assert PURGE.main(["--db", relative, "--days", "36500", "--apply"]) == 4
    capsys.readouterr()
    payload = json.loads(_audit_rows(db_path)[0][3])
    # 相对路径入参 → 落盘的 db 仍是绝对路径（运维核对靠这一条）。
    assert payload["db"] == str(db_path.resolve())
    assert payload["range"]["days"] == 36500
    # 切点与删除用的是同一个（`_filters` 的最后一个参数）。
    expected = PURGE.aligned_cutoff(payload["now"] - 36500 * 86400)
    assert payload["range"]["since"] == expected
    assert payload["range"]["first_ts"] >= expected


def test_apply_rolls_back_audit_and_delete_together(db, monkeypatch, capsys):
    """审计写入失败 → 删除与审计同事务回滚，库里不留半条，进程以非 0 退出。"""
    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(PURGE, "insert_audit_event", boom)
    with pytest.raises(RuntimeError, match="audit insert failed"):
        PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"])
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(
        "SELECT COUNT(*) FROM usage_events WHERE ok = 0").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_apply_audit_records_skipped_hours(db, capsys):
    """命中 unsafe 小时：审计 `detail.skipped_hours` 与 stdout 同一份清单。

    这批小时的汇总没跟着明细变（保留原值），只写在 stdout 事后无从核对；
    detail 里必须是 ISO8601 UTC 小时串、升序。
    """
    import json

    database, collector = db
    conn = database.connect()
    hour = (int(time.time()) // 3600) * 3600
    for i in range(2):   # 本次删除的目标
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request", now=hour + i)
    for i in range(2, 5):  # 同小时里留下、与本次删除无关的明细
        collector.record(username="u", provider="zen", model="m", ok=False,
                         error_type="upstream_error", now=hour + i)
    collector.rollup_hourly()
    # 半删：绕过脚本直接删掉一条（模拟旧版秒级切点/保留期裁剪留下的偏差）
    conn.execute("DELETE FROM usage_events WHERE ts = ?", (hour + 4,))
    conn.commit()
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"]) == 4
    out = capsys.readouterr().out
    payload = json.loads(_audit_rows(db_path)[0][3])
    assert payload["skipped_hours"] == [
        time.strftime("%Y-%m-%dT%H:00:00Z", time.gmtime(hour))]
    # 既有字段口径不变：删的是 qoder 的 2 条，跳过的却是整小时。
    assert payload["deleted"] == 2
    assert payload["groups"] == [{"key": ["qoder", "m", "invalid_request"],
                                  "deleted": 2}]
    assert "跳过的 1 个小时" in out


def test_apply_audit_records_recompute_error(db, monkeypatch, capsys):
    """重算在 rollup 事务内抛错：审计与删除都还在（detail 带 recompute_error）。

    只 monkeypatch `_hourly_upsert_rollup`（真实 `DbAdapter.transaction` 内部），
    让异常从 rollup 的 `with` 里抛出——这才走真实回滚路径：rollup 的
    `transaction()` 深度 0、连接已在事务里时不重新 BEGIN，异常直接 `rollback()`
    整条连接。审计若还挂在那条事务里会被一起抹掉（实测 audit_events 0 行），
    所以删除 + 审计必须先 commit。
    """
    import json

    import src.stats.collector as collector_mod

    database, collector = db
    _seed(collector)
    db_path = Path(database.path)
    database.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("rollup failed")

    monkeypatch.setattr(collector_mod, "_hourly_upsert_rollup", boom)
    with pytest.raises(RuntimeError, match="rollup failed"):
        PURGE.main(["--db", str(db_path), "--provider", "qoder", "--apply"])

    rows = _audit_rows(db_path)
    assert len(rows) == 1
    payload = json.loads(rows[0][3])
    assert payload["recompute_error"] == "RuntimeError: rollup failed"
    # 失败不影响已算出的口径：删除数、skipped_hours 与删除本身都已落盘。
    assert payload["deleted"] == 2
    assert payload["skipped_hours"] == []
    assert _failed_rows(db_path) == 1   # 只剩 zen 那条；qoder 的 2 条真删了


def _seed_content_rejected(collector: StatsCollector) -> None:
    """一条 content_rejected（申诉凭证）+ 一条普通失败，用于验证保护级别。"""
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="content_rejected")
    collector.record(username="u", provider="qoder", model="m", ok=False,
                     error_type="invalid_request")


def _failed_rows(db_path: Path) -> int:
    return sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events WHERE ok = 0").fetchone()[0]


def _assert_warning_has_three_elements(text: str) -> None:
    """警示行三要素缺一不可：content_rejected / 明细不可恢复 / access_freezes 保留。"""
    assert "content_rejected" in text
    assert "不可恢复" in text
    assert "access_freezes" in text
    assert "保留" in text
    assert "先确认数据库备份" in text


def test_content_rejected_requires_yes_and_deletes_nothing(db, capsys):
    """显式 `--error-type content_rejected` 缺 `--yes`：参数级硬拒绝、退出码 2、0 删除。

    COD-219：这条拒绝在打开数据库之前就发生（与命中数据无关），所以不打印
    「本次删除覆盖 content_rejected 明细」——警示只跟随实际命中。
    """
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()
    before = _failed_rows(db_path)

    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), "--error-type", "content_rejected",
                    "--apply"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert "本次删除覆盖 content_rejected 明细" not in captured.err
    assert "需要 --yes" in captured.err
    assert "目标库" not in captured.out, "硬拒绝发生在打开数据库之前"
    assert _failed_rows(db_path) == before, "没有二次确认就一条都不能删"
    assert not list(db_path.parent.glob(f"{db_path.stem}-*.sqlite3")), \
        "拒绝执行前不得产生备份稿"


def test_content_rejected_with_yes_purges_and_reports_freezes_kept(db, capsys):
    """带 `--yes` 才删：删除后仍打印警示，并说明 access_freezes 计数未被清除。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--error-type", "content_rejected",
                       "--apply", "--yes"]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "已删除 1 条明细" in captured.out
    assert "access_freezes 计数仍保留" in captured.out
    assert _failed_rows(db_path) == 1                    # 只剩 invalid_request


def test_content_rejected_preview_with_yes_warns(db, capsys):
    """预览不写库：带 `--yes` 才放行，且仍先告知这批是申诉凭证。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--error-type", "content_rejected",
                       "--yes"]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "预览模式" in captured.out
    assert _failed_rows(db_path) == 2


def test_main_all_preview_warns_about_content_rejected(db, capsys):
    """`--all` 预览覆盖到 content_rejected：stderr 出现专项警示行，数据不动。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--all"]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert _failed_rows(db_path) == 2


@pytest.mark.parametrize("flags", [["--provider", "qoder"], ["--days", "7"]])
def test_provider_or_days_apply_hitting_content_rejected_requires_yes(
        db, capsys, flags):
    """`--provider` / `--days` 实际命中 content_rejected：警示 + 需 --yes + 0 删除。

    条件本身（`ok=0 AND provider=?` / `ok=0 AND ts>=?`）同样覆盖申诉凭证，
    只看命令行参数会静默删掉它（COD-199）。
    """
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()
    before = _failed_rows(db_path)

    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), *flags, "--apply"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "需要 --yes" in captured.err
    assert _failed_rows(db_path) == before, "没有二次确认就一条都不能删"
    assert not list(db_path.parent.glob(f"{db_path.stem}-*.sqlite3")), \
        "拒绝执行前不得产生备份稿"


@pytest.mark.parametrize("flags", [["--provider", "qoder"], ["--days", "7"]])
def test_provider_or_days_apply_with_yes_purges_hitting_rows(db, capsys, flags):
    """带 `--yes` 才执行删除，并说明 access_freezes 计数未被清除。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), *flags, "--apply", "--yes"]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "已删除 2 条明细" in captured.out
    assert "access_freezes 计数仍保留" in captured.out
    assert _failed_rows(db_path) == 0


@pytest.mark.parametrize("flags", [["--provider", "qoder"], ["--days", "7"]])
def test_provider_or_days_preview_hitting_content_rejected_warns(db, capsys, flags):
    """预览不写库但照样警示：命中申诉凭证必须先告知，删除与否另说。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), *flags]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "预览模式" in captured.out
    assert _failed_rows(db_path) == 2


def test_other_error_type_has_no_content_rejected_warning(db, capsys):
    """其他 error_type 行为与输出不变：不警示、不要求 `--yes`、无专项结尾行。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--error-type", "invalid_request",
                       "--apply"]) == 4
    captured = capsys.readouterr()
    assert "content_rejected" not in captured.err
    assert "content_rejected" not in captured.out
    assert "access_freezes" not in captured.out
    assert _failed_rows(db_path) == 1                    # content_rejected 留着


@pytest.mark.parametrize("argv_fn", [
    "empty_all", "empty_all_apply", "no_rejected_rows_all",
])
def test_all_without_content_rejected_hits_prints_no_warning(db, capsys, argv_fn):
    """空库 / 零命中 / 有命中但不含 content_rejected：都不打警示（COD-219）。

    空库先补一条非 content_rejected 数据是「零命中」以外的对照组：`--all` 真的
    有行可删，但这些行不是申诉凭证，警示同样不该出现。
    """
    database, collector = db
    if argv_fn == "no_rejected_rows_all":
        collector.record(username="u", provider="qoder", model="m", ok=False,
                         error_type="invalid_request")
    db_path = Path(database.path)
    database.close()
    argv = {
        "empty_all": ["--all"],
        "empty_all_apply": ["--provider", "qoder", "--error-type",
                            "invalid_request", "--apply", "--yes"],
        "no_rejected_rows_all": ["--provider", "qoder", "--error-type",
                                 "invalid_request", "--apply", "--yes"],
    }[argv_fn]

    PURGE.main(["--db", str(db_path), *argv])
    captured = capsys.readouterr()
    assert "本次删除覆盖 content_rejected 明细" not in captured.err
    assert "content_rejected" not in captured.err
    if argv_fn == "empty_all":
        assert "各分组 0 行" in captured.out
        assert "结论：无数据·无法判定" in captured.out
    else:
        assert "结论：" in captured.out


def test_warning_follows_hit_groups_not_params(db, capsys):
    """命中 groups 后才警示：`--all` 有 content_rejected 行 → stderr 出警示，
    且 stdout 的「共 N 条」已先算出（警示在预览分组之后、删除之前）。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    assert PURGE.main(["--db", str(db_path), "--all"]) == 4
    captured = capsys.readouterr()
    _assert_warning_has_three_elements(captured.err)
    assert "共 2 条失败明细（2 组）" in captured.out
    assert "预览模式" in captured.out


def test_help_documents_three_states_and_snapshot_only_path(capsys):
    """`--help` 必须自证巡检口径：三态（含 exit 码）+ 只走快照的排查路径。

    现场运维只读得到 help，读不到模块 docstring；口径写在 docstring 里等于没写。
    """
    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "empty_dataset" in out and "exit 3" in out
    assert "无数据·无法判定" in out
    assert "no_matches" in out and "有数据·无需清理" in out and "exit 0" in out
    assert "matches" in out and "有待清理行" in out and "exit 4" in out
    assert "invalid_arg" in out and "参数取值无效" in out and "exit 2" in out
    # 唯一排查路径：先取快照，只对快照 --db 只读预览。
    assert "scripts/backup_db.py" in out
    assert "--db" in out
    for group in ("provider", "model", "error_type"):
        assert group in out
    # 「0 行」不得被当成已清理的证据。
    assert "已清理" in out
    assert "不得当作" in out
    assert "直连生产库" in out
    # 不可逆副作用必须在预览阶段可见（清的是明细、改的是成功率历史）。
    assert "注意：删除会永久改写小时汇总与成功率历史" in out
    assert "救援数（failures−rescued）不可恢复" in out
    for phrase in ("仅用于 CI/巡检自检结论态映射", "empty_dataset",
                   "no_matches", "invalid_arg",
                   "取值校验排在筛选参数必填校验之后"):
        assert phrase in out
    # 本脚本有筛选参数必填校验，不再宣称与其余三个脚本完全同口径。
    assert "四脚本同口径" not in out


def test_readme_documents_snapshot_only_inspection_path():
    """README 巡检章节：快照 → --db 预览 → 按 provider/error_type 分组，且无「0 行即已清理」。"""
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(
        encoding="utf-8")
    start = readme.index("**清理失败明细（`usage_events.ok = 0`）**")
    section = readme[start:start + 2000]
    # 顺序固定：backup_db.py 取快照 → --db 只读预览 → 按分组判断。
    assert section.index("backup_db.py") < section.index("--db <快照>")
    assert "只读预览" in section
    for token in ("provider", "model", "error_type"):
        assert token in section
    assert "empty_dataset" in section and "exit 3" in section
    assert "不能当作「已清理」的依据" in section
    assert "`--state` 仅用于 CI/巡检自检结论态映射" in section
    assert "不参与数据筛选" in section and "不触发开库" in section
    # COD-260：不再声称「不触发参数校验」，明说取值校验排在必填校验之后。
    assert "取值校验排在筛选参数必填校验之后" in section
    # 该顺序仅 purge 成立：其余三脚本无筛选参数必填校验，措辞不得扩成四脚本同口径。
    assert "**仅 `purge_failure_stats.py`** 有筛选参数必填校验" in section
    assert "其余三脚本无此必填校验" in section
    assert "不触发参数校验" not in section
    # 明确禁止直连生产库。
    assert "不直连生产库" in section
    # 与 --help 同一口径措辞：删除的不可逆统计后果。
    assert "注意：删除会永久改写小时汇总与成功率历史" in section
    assert "救援数（failures−rescued）不可恢复" in section


@pytest.mark.parametrize("flags", [["--provider", "qoder"], ["--days", "7"]])
def test_apply_without_yes_never_constructs_writable_connection(
        db, capsys, monkeypatch, flags):
    """COD-225：拒绝路径只许构造只读连接，且目录里不留 -wal/-shm、不改权限。

    `--provider` / `--days` 是否命中 content_rejected 要读库才知道，判定放在
    建连之后；所以「打开时序」本身成了验收点：缺 `--yes` 被拒时，可写连接
    一次都不能被构造（否则 chmod 0600 + mtime 变化 + 边车文件）。
    """
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()
    before = _failed_rows(db_path)
    stat_before = db_path.stat()
    mode_before = stat_before.st_mode
    listing_before = sorted(p.name for p in db_path.parent.iterdir())

    opened: list[tuple[str, bool]] = []
    real_database = PURGE.Database

    class _Spy(real_database):  # type: ignore[misc, valid-type]
        def __init__(self, path, **kwargs):
            opened.append((str(path), bool(kwargs.get("read_only"))))
            super().__init__(path, **kwargs)

    monkeypatch.setattr(PURGE, "Database", _Spy)

    with pytest.raises(SystemExit) as excinfo:
        PURGE.main(["--db", str(db_path), *flags, "--apply"])
    assert excinfo.value.code == 2
    _assert_warning_has_three_elements(capsys.readouterr().err)
    assert opened, "判定仍要读库，至少要有一个只读连接"
    assert all(read_only for _path, read_only in opened), \
        f"拒绝路径不得构造可写连接：{opened}"
    assert _failed_rows(db_path) == before
    stat_after = db_path.stat()
    assert stat_after.st_mode == mode_before, "拒绝路径不得改库文件权限"
    assert stat_after.st_mtime_ns == stat_before.st_mtime_ns, "拒绝路径不得改 mtime"
    assert stat_after.st_size == stat_before.st_size
    assert sorted(p.name for p in db_path.parent.iterdir()) == listing_before, \
        "拒绝路径不得留下 -wal / -shm"


def test_apply_with_yes_reopens_writable_connection_for_backup_and_delete(
        db, capsys, monkeypatch):
    """确认 `--yes` 后才另开可写连接：先只读判定，再可写备份+删除。"""
    database, collector = db
    _seed_content_rejected(collector)
    db_path = Path(database.path)
    database.close()

    opened: list[bool] = []
    real_database = PURGE.Database

    class _Spy(real_database):  # type: ignore[misc, valid-type]
        def __init__(self, path, **kwargs):
            opened.append(bool(kwargs.get("read_only")))
            super().__init__(path, **kwargs)

    monkeypatch.setattr(PURGE, "Database", _Spy)

    assert PURGE.main(["--db", str(db_path), "--provider", "qoder",
                       "--apply", "--yes"]) == 4
    assert opened == [True, False], "先只读判定，确认后才开可写连接"
    assert _failed_rows(db_path) == 0
    capsys.readouterr()
