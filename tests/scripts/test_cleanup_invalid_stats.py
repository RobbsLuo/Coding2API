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
    CLEANUP.sync_hourly_guarded(conn, CLEANUP._deleted_hours(stale))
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
    CLEANUP.sync_hourly_guarded(conn, CLEANUP._deleted_hours(stale))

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
    CLEANUP.sync_hourly_guarded(conn, CLEANUP._deleted_hours(stale))
    assert tuple(conn.execute(
        "SELECT requests, ok_count FROM usage_hourly_dim WHERE hour_utc = ?",
        (old_hour,)).fetchone()) == snapshot


def _apply_detail(db_path) -> dict:
    """回读 --apply 写下的那条审计 detail。"""
    import json

    rows = [json.loads(row[0]) for row in sqlite3.connect(str(db_path)).execute(
        "SELECT detail FROM audit_events")]
    assert len(rows) == 1
    return rows[0]


def test_apply_skips_hour_whose_detail_was_partially_deleted_elsewhere(db, capsys):
    """区间内有「别处删残」的小时：汇总保持删除前的值 + warning + 审计留痕。"""
    database, collector = db
    stale_now = (int(time.time()) // 3600) * 3600
    # 同一小时两组：白打组（本脚本要删）+ 正常组（承担「别处删残」的缺额）。
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request", now=stale_now)
    for i in range(3):
        collector.record(username="u", provider="codebuddy", model="solo", ok=True,
                         now=stale_now + i)
    collector.rollup_hourly()
    conn = database.connect()
    before = tuple(conn.execute(
        "SELECT SUM(requests) FROM usage_hourly WHERE hour_utc = ?",
        (stale_now,)).fetchone())
    assert before == (4,)
    # 别处删掉一条成功明细（模拟旧版秒级切点 / 保留期裁剪）：汇总仍是 4。
    conn.execute("DELETE FROM usage_events WHERE ok = 1 AND ts = ?", (stale_now,))
    conn.commit()
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "warning:" in out and "明细已不全" in out and "跳过的 1 个小时" in out
    conn = sqlite3.connect(str(db_path))
    # 注意事项：白打组已被本脚本删掉，但整小时汇总被原样放回（含其 requests）。
    assert conn.execute("SELECT SUM(requests) FROM usage_hourly WHERE hour_utc = ?",
                        (stale_now,)).fetchone() == (4,)
    assert conn.execute("SELECT COUNT(*) FROM usage_events WHERE provider = 'trae'"
                        ).fetchone()[0] == 0
    detail = _apply_detail(db_path)
    hour = time.strftime("%Y-%m-%dT%H:00:00Z", time.gmtime(stale_now))
    assert detail["skipped_hours"] == [hour]


def test_apply_recomputes_hour_with_complete_detail(db, capsys):
    """区间内无残缺小时：汇总按正常 rollup 收窄，无 warning、skipped_hours 为空。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
    out = capsys.readouterr().out
    assert "warning:" not in out and "跳过的" not in out
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT SUM(requests) FROM usage_hourly").fetchone() == (1,)
    assert _apply_detail(db_path)["skipped_hours"] == []


def test_main_preview_and_apply(db, tmp_path, capsys):
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()

    assert CLEANUP.main(["--db", str(db_path)]) == 4        # 默认只预览
    assert "共 1 条白打明细" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2

    assert CLEANUP.main(["--db", str(db_path), "--apply"]) == 4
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

    assert CLEANUP.main(["--db", str(db_path)]) == 4
    assert "预览模式" in capsys.readouterr().out
    after_stat = db_path.stat()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert stat.S_IMODE(after_stat.st_mode) == 0o644, "预览不得改库文件权限"
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    assert not list(tmp_path.glob("t-*.sqlite3")), "预览不得产生备份稿"


def test_main_reports_empty_dataset(db, capsys):
    """空库 → 只读取证 + 「无数据·无法判定」exit 3，不再说「没有需要清理的记录」。"""
    database, _collector = db
    db_path = Path(database.path)
    database.close()
    before = db_path.stat()
    assert CLEANUP.main(["--db", str(db_path)]) == 3
    out = capsys.readouterr().out
    assert f"取证：库 {db_path.resolve()}（{before.st_size} 字节" in out
    assert "usage_events=0 行 / usage_hourly=0 行 / usage_hourly_dim=0 行" in out
    assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
    assert "没有需要清理的记录" not in out


def test_main_reports_no_matches_on_non_empty_db(db, capsys):
    """有数据但无白打组 → 「有数据·无需清理」exit 0。"""
    database, collector = db
    # 本上游成功过的偶发拒绝：判定保留，故「有数据·无需清理」
    collector.record(username="u", provider="trae", model="solo", ok=True)
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    db_path = Path(database.path)
    database.close()
    assert CLEANUP.main(["--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "usage_events=2 行" in out
    # 非空库的 no_matches 只输出取证行，不带空库说明（COD-239）。
    assert "三表全空时本机空库不能作为「已清理」的依据" not in out
    assert "结论：有数据·无需清理（no_matches，exit 0）" in out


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


def test_freeze_protection_is_prefiltered_point_query(db):
    """冻结点查下推：同 provider 窗口内命中即保护，且查询计划吃到 provider 索引。

    COD-162：脚本此前把整张 `access_freezes` 读进内存再逐组线性扫描，冻结行
    只增不删会让一次性清理越来越慢；现在随组走 EXISTS 点查。
    """
    database, collector = db
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request", now=now)
    collector.record(username="u", provider="codebuddy", model="solo", ok=True, now=now)
    conn = database.connect()
    window = CLEANUP.FREEZE_WINDOW_SECONDS
    assert CLEANUP._freeze_protected(conn, "trae", now, now) is False

    # 边界：窗口两端各差 1 秒 → 不保护；恰好落在窗口边界 → 保护。
    conn.execute("INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by)"
                 " VALUES ('u', 'trae', 'code=11128', ?, 'auto')", (now + window + 1,))
    conn.commit()
    assert CLEANUP._freeze_protected(conn, "trae", now, now) is False

    conn.execute("UPDATE access_freezes SET frozen_at = ?", (now + window,))
    conn.commit()
    assert CLEANUP._freeze_protected(conn, "trae", now, now) is True

    # 计划里出现 provider 索引：证明点查不再全表扫（不是靠内存过滤）。
    plan = " ".join(row[3] for row in conn.execute(
        "EXPLAIN QUERY PLAN SELECT EXISTS (SELECT 1 FROM access_freezes"
        " WHERE provider = ? AND frozen_at BETWEEN ? AND ?)",
        ("trae", now - window, now + window)))
    assert "idx_access_freezes_provider_frozen_at" in plan


def test_stale_groups_matches_legacy_scan(tmp_path):
    """改造前后逐组判定一致：EXISTS 版与旧内存扫描在同一份数据上结果相同。"""
    database = Database(tmp_path / "legacy_compare.sqlite3")
    apply_schema(database.connect())
    collector = StatsCollector(database)
    conn = database.connect()
    now = 1_700_000_000
    window = CLEANUP.FREEZE_WINDOW_SECONDS
    for provider, model, ok, error_type, at in (
            ("trae", "solo", False, "invalid_request", now),
            ("codebuddy", "solo", True, None, now),
            ("trae", "flash", False, "invalid_request", now),
            ("codebuddy", "flash", True, None, now),
            ("qoder", "pro", False, "invalid_request", now),
            ("codebuddy", "pro", True, None, now)):
        collector.record(username="u", provider=provider, model=model, ok=ok,
                         error_type=error_type, now=at)
    conn.execute("INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by)"
                 " VALUES ('u', 'trae', 'code=11128', ?, 'auto')", (now + window,))
    conn.commit()

    def legacy_stale() -> list[tuple[str, str, int, int, int]]:
        """改造前的实现原样保留：全表载入 + 逐组线性扫描。"""
        success = {(pid, model): count for pid, model, count in conn.execute(
            "SELECT provider, LOWER(model), COUNT(*) FROM usage_events"
            " WHERE ok = 1 GROUP BY provider, LOWER(model)")}
        hits = [(row[0], int(row[1])) for row in conn.execute(
            "SELECT provider, frozen_at FROM access_freezes")]
        stale = []
        for provider, model, count, low, high in conn.execute(
                "SELECT provider, model, COUNT(*), MIN(ts), MAX(ts) FROM usage_events"
                " WHERE ok = 0 AND error_type = 'invalid_request' GROUP BY provider, model"):
            protected = any(pid == provider and low - window <= at <= high + window
                            for pid, at in hits)
            if success.get((provider, model.lower()), 0) == 0 and any(
                    c for (pid, lower), c in success.items()
                    if pid != provider and lower == model.lower()) and not protected:
                stale.append((provider, model, count, low, high))
        return stale

    assert CLEANUP.stale_groups(conn) == legacy_stale()
    # 样本确实同时覆盖了「命中冻结被保留」与「未命中被删」两条路径。
    # trae 那两组都落在同 provider 的冻结窗口内 → 保留（命中路径）；qoder/pro
    # 无同 provider 冻结 → 仍算白打（未命中路径）。
    assert [group[1] for group in CLEANUP.stale_groups(conn)] == ["pro"]
    database.close()


def test_apply_writes_one_audit_event_and_preview_does_not(db, capsys):
    """--apply 留一条审计；预览（不带 --apply）不产生库内痕迹。"""
    import json

    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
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
        "system:script:cleanup_invalid_stats", "stats.cleanup_invalid")
    payload = json.loads(detail)
    assert set(payload) == {"filter", "deleted", "now", "backup",
                           "db", "groups", "range", "script", "skipped_hours"}
    assert payload["skipped_hours"] == []          # 明细完整 → 无跳过小时
    assert payload["deleted"] == 1
    assert payload["filter"]["groups"] == [["trae", "solo"]]
    assert Path(payload["backup"]).is_file()
    # 库 / 备份绝对路径与脚本名：单条记录就能定位「删的是哪个库」。
    assert payload["db"] == str(db_path.resolve())
    assert Path(payload["backup"]).parent == Path(payload["db"]).parent
    assert payload["script"] == "cleanup_invalid_stats"
    # 命中分组与各分组删除数，与 stdout 的「trae solo x1」同源。
    assert payload["groups"] == [{"key": ["trae", "solo"], "deleted": 1}]
    # 白打判定无时间筛选：range 只记命中行覆盖范围与清理下界小时。
    assert payload["range"]["days"] is None
    hour = payload["range"]["first_ts"] // 3600 * 3600
    assert payload["range"]["since"] == hour
    assert payload["range"]["last_ts"] >= payload["range"]["first_ts"]


def test_apply_rolls_back_audit_and_delete_together(db, monkeypatch):
    """审计写入失败 → 删除整体回滚（同连接同事务），不留改过的库。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(CLEANUP, "insert_audit_event", boom)
    with pytest.raises(RuntimeError, match="audit insert failed"):
        CLEANUP.main(["--db", str(db_path), "--apply"])
    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0


def test_main_state_flag_shares_common_validation(db, tmp_path, capsys):
    """`--state` 与另三脚本同口径：合法值继续，invalid_arg/未知值 exit 2 无 traceback。"""
    database, collector = db
    collector.record(username="u", provider="trae", model="solo", ok=False,
                     error_type="invalid_request")
    collector.record(username="u", provider="codebuddy", model="solo", ok=True)
    db_path = Path(database.path)
    database.close()
    assert CLEANUP.main(["--db", str(db_path), "--state", "matches"]) == 4
    capsys.readouterr()
    for value in ("invalid_arg", "__no_such_state__"):
        assert CLEANUP.main(["--db", str(db_path), "--state", value]) == 2
        captured = capsys.readouterr()
        assert "结论：参数取值无效（invalid_arg，exit 2）" in captured.out
        assert "Traceback" not in captured.out + captured.err
        assert "IndexError" not in captured.out + captured.err


def test_help_documents_snapshot_then_preview_order(capsys):
    """--help 必须写明「先取快照，再只读预览」的顺序与三态退出码。"""
    with pytest.raises(SystemExit) as exc:
        CLEANUP.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "先取快照，再只读预览" in out
    assert "backup_db.py" in out
    assert "empty_dataset exit 3" in out
    for phrase in ("仅用于 CI/巡检自检结论态映射", "不参与数据筛选", "不触发开库"):
        assert phrase in out
