"""v45 老库升级后 `usage_hourly_dim` 的自动回填（COD-55 回归）。

背景：v45 只靠 `CREATE TABLE IF NOT EXISTS` 建表，周期 rollup 只重算最近 2 小时
（`tasks.retention.ROLLUP_OVERLAP_SECONDS`），升级前的历史小时永远不会自己进新
表，「按凭证统计 / 按 Key 账单」的历史部分整段为空。这里覆盖三条路径：

1. 老库升级后**自动回填**，行数与直接对明细做全量 rollup 一致；
2. **幂等**：连续两次启动 / 重复调用行数与数值不变；
3. 明细为空的新库**不触发**回填（`skipped='not_needed'`，不报错）。
"""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.main import build_app
from src.stats.rollup import (
    ROLLUP_BACKFILL_LOCK,
    HourlyDimBackfill,
    hourly_dim_pending,
)
from tests.helpers.constants import SECRET
from tests.helpers.startup import wait_for_startup


def _insert_event(conn, *, event_id: str, ts: int, credential_id: str | None,
                  api_key_id: str | None, error_type: str | None = None,
                  ok: int = 1) -> None:
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model,"
        " ok, error_type, input_tokens, output_tokens, api_key_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, ts, "alice", "codebuddy", credential_id, "m1", ok, error_type,
         10, 20, api_key_id))
    conn.commit()


class _FakeAudit:
    def __init__(self, error: Exception | None = None) -> None:
        self.events: list[dict] = []
        self.error = error

    def record(self, **kwargs) -> str:
        if self.error is not None:
            raise self.error
        self.events.append(kwargs)
        return "audit_fake"


@pytest.fixture()
def legacy_db(tmp_path):
    """v45 老库形态：表已建（已升级），明细有历史，`usage_hourly_dim` 为空。"""
    database = Database(tmp_path / "legacy.sqlite3")
    conn = database.connect()
    apply_schema(conn)
    _insert_event(conn, event_id="e1", ts=1_700_000_000, credential_id="c1",
                  api_key_id="k1")
    _insert_event(conn, event_id="e2", ts=1_700_000_100, credential_id="c1",
                  api_key_id="k1")
    _insert_event(conn, event_id="e3", ts=1_700_003_600, credential_id="c2",
                  api_key_id=None, error_type="rate_limit", ok=0)
    yield database
    database.close()


def _dim_state(conn) -> tuple[int, int]:
    row = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(requests), 0) s FROM usage_hourly_dim"
    ).fetchone()
    return (row["n"], row["s"])


def test_pending_detects_upgraded_old_db_only(legacy_db):
    """判定条件：表空 + 明细有行；明细为空（新库）时必须判「不需要」。"""
    conn = legacy_db.connect()
    assert hourly_dim_pending(conn) is True
    assert _dim_state(conn) == (0, 0)

    empty = Database(legacy_db.path + ".empty")
    apply_schema(empty.connect())
    assert hourly_dim_pending(empty.connect()) is False
    empty.close()


def test_run_backfills_history_matching_full_rollup(legacy_db):
    """老库升级后回填行数与直接对明细做全量 rollup 的结果一致。"""
    from src.stats.collector import StatsCollector

    backfill = HourlyDimBackfill(legacy_db, _FakeAudit())

    # 期望值：另一份同数据的库上直接全量 rollup
    reference = Database(legacy_db.path + ".ref")
    ref_conn = reference.connect()
    apply_schema(ref_conn)
    for row in legacy_db.connect().execute("SELECT * FROM usage_events"):
        columns = ", ".join(row.keys())
        placeholders = ",".join("?" * len(row.keys()))
        ref_conn.execute(f"INSERT INTO usage_events ({columns}) VALUES ({placeholders})",
                         tuple(row))
    ref_conn.commit()
    StatsCollector(reference).rollup_hourly()
    expected_rows = _dim_state(ref_conn)
    expected_hourly = reference.connect().execute(
        "SELECT COUNT(*) n, COALESCE(SUM(requests), 0) s FROM usage_hourly").fetchone()
    reference.close()

    result = backfill.run(actor="root")
    assert result["skipped"] is None
    # `rows` 是本次重写的汇总行数（两张表都写，故 >= 全维度行数）
    assert result["rows"] >= expected_rows[0] > 0
    conn = legacy_db.connect()
    assert _dim_state(conn) == expected_rows
    hourly = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(requests), 0) s FROM usage_hourly").fetchone()
    assert (hourly["n"], hourly["s"]) == (expected_hourly["n"], expected_hourly["s"])
    # 回填后判定立即变为 False（哨兵就是数据本身），不需要额外的标记行
    assert hourly_dim_pending(conn) is False


def test_run_is_idempotent_across_restarts(legacy_db):
    """连续两次回填：行数与数值不变，第二次直接跳过（不重复累加）。"""
    audit = _FakeAudit()
    first = HourlyDimBackfill(legacy_db, audit)
    initial = first.run(actor="root")
    assert initial["skipped"] is None and initial["rows"] > 0
    state = _dim_state(legacy_db.connect())

    # 新实例 = 下一次启动
    second = HourlyDimBackfill(legacy_db, audit)
    again = second.run(actor="root")
    assert again == {"skipped": "not_needed", "rows": 0}
    assert _dim_state(legacy_db.connect()) == state
    # 只有真跑的那次留痕
    assert len(audit.events) == 1
    assert audit.events[0]["action"] == "stats.hourly_backfill"
    assert audit.events[0]["actor"] == "root"


def test_run_skips_when_already_running(legacy_db):
    """另一轮在跑时直接跳过（不排队、不叠第二个全量重算）。"""
    backfill = HourlyDimBackfill(legacy_db, _FakeAudit())
    assert ROLLUP_BACKFILL_LOCK.acquire(blocking=False)
    try:
        assert backfill.run(actor="root") == {"skipped": "running", "rows": 0}
        assert backfill.status()["running"] is False
    finally:
        ROLLUP_BACKFILL_LOCK.release()


def test_audit_failure_does_not_undo_backfill(legacy_db, caplog):
    """审计写失败只记 WARNING：回填已落库，不该因此报错。"""
    backfill = HourlyDimBackfill(legacy_db, _FakeAudit(error=RuntimeError("disk full")))
    with caplog.at_level("WARNING"):
        result = backfill.run(actor="root")
    assert result["skipped"] is None and result["rows"] > 0
    assert "小时汇总回填审计写入失败" in caplog.text
    assert _dim_state(legacy_db.connect())[0] > 0


def test_status_and_dismiss(legacy_db):
    """状态快照：pending / running / last_result / dismissed / 保留期文案 / 孤儿数。"""
    backfill = HourlyDimBackfill(legacy_db, _FakeAudit(), retention_days=7)
    assert backfill.status() == {
        "pending": True, "running": False, "last_result": "idle",
        "dismissed": False, "retention_days": 7,
        "dim_orphans": 0, "hourly_orphans": 0,
    }
    backfill.dismiss()
    assert backfill.dismissed() is True
    assert backfill.status()["dismissed"] is True
    backfill.run(actor="root")
    assert backfill.status()["pending"] is False
    assert backfill.status()["last_result"].startswith("done rows=")


def test_status_reports_orphans(legacy_db):
    """汇总有、明细已无的孤儿数进状态快照，且不影响 pending 判定。"""
    backfill = HourlyDimBackfill(legacy_db, _FakeAudit(), retention_days=3650)
    backfill.run(actor="root")
    status = backfill.status()
    assert status["pending"] is False
    assert status["dim_orphans"] == 0 and status["hourly_orphans"] == 0
    with legacy_db.transaction() as conn:   # 明细全删 → 汇总行全成孤儿
        conn.execute("DELETE FROM usage_events")
    status = backfill.status()
    assert status["dim_orphans"] > 0 and status["hourly_orphans"] > 0
    assert status["pending"] is False


@pytest.mark.parametrize("failure", [RuntimeError("boom")])
def test_startup_task_logs_and_swallows(tmp_path, caplog, failure):
    """启动回填失败只记 WARNING、不抛（统计接口照常可用）。"""
    import asyncio

    from src.main import _backfill_hourly_dim

    class _Boom:
        def run(self, **_kwargs):
            raise failure

    with caplog.at_level("WARNING"):
        asyncio.run(_backfill_hourly_dim(_Boom()))
    assert "启动回填小时汇总（usage_hourly_dim）失败" in caplog.text


def test_startup_task_logs_row_count(legacy_db, caplog):
    """成功时记一条 INFO（便于事后对齐「这段统计是怎么来的」）。"""
    import asyncio

    from src.main import _backfill_hourly_dim

    backfill = HourlyDimBackfill(legacy_db, _FakeAudit())
    with caplog.at_level("INFO"):
        asyncio.run(_backfill_hourly_dim(backfill))
    assert "已回填小时汇总（usage_hourly_dim）" in caplog.text


def _settings(tmp_path) -> Settings:
    return Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                    ADMIN_USERNAMES="root")


def test_startup_backfills_old_db_end_to_end(tmp_path):
    """真起一次服务：无需人工命令，`usage_hourly_dim` 被回填，且按凭证统计有数。"""
    from src.auth.session import create_session_token

    settings = _settings(tmp_path)
    # 先建库 + 造历史明细，再让 build_app 在同一个库上启动
    seed = Database(settings.db_path)
    conn = seed.connect()
    apply_schema(conn)
    _insert_event(conn, event_id="e1", ts=1_700_000_000, credential_id="c1",
                  api_key_id="k1")
    _insert_event(conn, event_id="e2", ts=1_700_000_100, credential_id="c1",
                  api_key_id="k1")
    seed.close()

    app = build_app(settings)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("root", SECRET))
        wait_for_startup(app, client)
        # 启动的后台回填任务：等它收尾（幂等，不会因等待而重复执行）
        task = app.state.hourly_backfill_task
        while not task.done():
            threading.Event().wait(0.01)

        verify = Database(settings.db_path)
        rows = verify.connect().execute(
            "SELECT COUNT(*) n, SUM(requests) s FROM usage_hourly_dim").fetchone()
        assert rows["n"] > 0 and rows["s"] == 2
        verify.close()

        status = client.get("/api/stats/hourly-backfill")
        assert status.status_code == 200
        body = status.json()
        assert body["pending"] is False
        assert body["running"] is False
        assert body["retention_days"] == 45


def test_manual_rerun_and_dismiss_endpoints(tmp_path):
    """管理台入口：重复调用返回成功且结果不变；提示可关闭。"""
    from src.auth.session import create_session_token

    settings = _settings(tmp_path)
    seed = Database(settings.db_path)
    conn = seed.connect()
    apply_schema(conn)
    _insert_event(conn, event_id="e1", ts=1_700_000_000, credential_id="c1",
                  api_key_id="k1")
    seed.close()

    app = build_app(settings)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("root", SECRET))
        wait_for_startup(app, client)
        task = app.state.hourly_backfill_task
        while not task.done():
            threading.Event().wait(0.01)

        verify = Database(settings.db_path)
        before = _dim_state(verify.connect())
        verify.close()

        first = client.post("/api/stats/hourly-backfill")
        assert first.status_code == 200
        assert first.json()["pending"] is False
        second = client.post("/api/stats/hourly-backfill")
        assert second.status_code == 200
        # 已回填 → 直接跳过，行数不变（幂等，不重复累加）
        assert second.json()["skipped"] == "not_needed"
        verify = Database(settings.db_path)
        assert _dim_state(verify.connect()) == before
        verify.close()

        dismissed = client.post("/api/stats/hourly-backfill/dismiss")
        assert dismissed.status_code == 200
        assert dismissed.json()["dismissed"] is True


def test_endpoints_require_operator(tmp_path):
    """viewer 看不到也点不了（含凭证维度的历史数据属运维视图）。"""
    from src.auth.session import create_session_token

    settings = _settings(tmp_path)
    app = build_app(settings)
    with TestClient(app) as client:
        wait_for_startup(app, client)
        client.cookies.set("coding2api_session",
                           create_session_token("guest", SECRET))
        for response in (client.get("/api/stats/hourly-backfill"),
                         client.post("/api/stats/hourly-backfill")):
            assert response.status_code == 403


def test_startup_skips_backfill_on_empty_db(tmp_path):
    """明细为空的新库：不触发回填，也不产生错误日志。"""
    from src.auth.session import create_session_token

    settings = _settings(tmp_path)
    app = build_app(settings)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("root", SECRET))
        wait_for_startup(app, client)
        task = app.state.hourly_backfill_task
        while not task.done():
            threading.Event().wait(0.01)
        assert task.exception() is None
        status = client.get("/api/stats/hourly-backfill")
        assert status.json()["pending"] is False
        verify = Database(settings.db_path)
        assert _dim_state(verify.connect()) == (0, 0)
        verify.close()


def test_shutdown_cancels_pending_backfill(tmp_path, monkeypatch):
    """关停时取消还没跑完的回填任务：别把写事务带出事件循环（关库后写会报错）。"""
    from src.stats import rollup as rollup_module

    started = threading.Event()

    def slow_run(self, *, actor="system"):
        started.set()
        # 故意比关停慢：让 lifespan 的 finally 走到「任务未完成 → cancel」这条分支。
        # 只等 3 秒而不是等事件置位——`to_thread` 的线程要在事件循环关闭前自然
        # 收尾，否则测试会一直等 executor join。
        time.sleep(3)
        return {"skipped": "not_needed", "rows": 0}

    monkeypatch.setattr(rollup_module.HourlyDimBackfill, "run", slow_run)
    app = build_app(_settings(tmp_path))
    with TestClient(app):
        # 启动任务已经走到阻塞点（否则关停时它可能已完成，覆盖不到取消分支）
        assert started.wait(10)
    # 任务被取消（线程随后自行收尾），不是异常退出
    assert app.state.hourly_backfill_task.cancelled()
