"""RetentionTask 的 rollup 窗口：只重算最近窗口，旧小时不得被改小。

全表 GROUP BY 每 5 分钟跑一次会长时间持有 SQLite 写锁，期间的 `record()`
撞 busy_timeout 后被上层吞掉 → 用量丢失。周期路径改成「最近 2 小时、整点
对齐」的增量重算；历史全量重算由 `scripts/rollup_hourly.py` 显式触发。
"""

from __future__ import annotations

from src.db.conn import Database
from src.db.migrate import apply_schema
from src.stats.collector import StatsCollector
from src.tasks.retention import ROLLUP_OVERLAP_SECONDS, RetentionTask


class _RecordingCollector:
    """只记录窗口起点（本用例不落库）。"""

    def __init__(self) -> None:
        self.since: int | None = -1
        self.purged_now: int | None = -1     # run_once 必须把 now 也传给清理
        self.purged_days: int | None = None

    def rollup_hourly(self, since: int | None = None) -> int:
        self.since = since
        return 0

    def purge_expired(self, days: int, now: int | None = None) -> int:
        self.purged_days, self.purged_now = days, now
        return 0


def test_rollup_since_aligns_down_to_whole_hour():
    now = 1_700_000_000
    since = RetentionTask.rollup_since(now)
    assert since % 3600 == 0
    # 必须覆盖完整窗口，且边界小时整小时参与重算（否则 REPLACE 会写小）
    assert since <= now - ROLLUP_OVERLAP_SECONDS
    assert since > now - ROLLUP_OVERLAP_SECONDS - 3600


def test_rollup_since_near_epoch_falls_back_to_full_scan():
    """时间戳极早（测试/时钟异常）时退回全量，宁可慢也不漏。"""
    assert RetentionTask.rollup_since(0) == 0
    assert RetentionTask.rollup_since(60) == 0


def test_run_once_passes_window_to_rollup():
    collector = _RecordingCollector()
    task = RetentionTask(collector)          # type: ignore[arg-type]
    report = task.run_once(now=1_700_000_000)
    assert collector.since == RetentionTask.rollup_since(1_700_000_000)
    # now 同样传播给清理：不传 on 就会用真实时间（测试输出依赖系统时钟）
    assert collector.purged_now == 1_700_000_000
    assert report["rolled_up"] == 0


def test_periodic_rollup_does_not_rewrite_old_hours(tmp_path):
    """窗口外的小时保持原值：证明周期任务不再全表重算。"""
    db = Database(tmp_path / "st.sqlite3")
    apply_schema(db.connect())
    collector = StatsCollector(db)
    now = 1_700_000_000
    old_hour = ((now - 10 * 86400) // 3600) * 3600
    recent_hour = ((now - 60) // 3600) * 3600

    collector.record(username="alice", provider="trae", model="m", ok=True,
                     input_tokens=1, now=old_hour + 10)
    collector.record(username="alice", provider="trae", model="m", ok=True,
                     input_tokens=5, now=recent_hour + 10)
    # 人工改掉旧小时（模拟「历史上已被对账过的汇总」）：窗口内重算不得碰它
    with db.transaction() as conn:
        conn.execute("UPDATE usage_hourly SET requests = 999 WHERE hour_utc = ?",
                     (old_hour,))

    report = RetentionTask(collector).run_once(now=now)
    assert report["rolled_up"] >= 1

    with db.transaction() as conn:
        old = conn.execute("SELECT requests FROM usage_hourly WHERE hour_utc = ?",
                           (old_hour,)).fetchone()
        recent = conn.execute(
            "SELECT requests, input_tokens FROM usage_hourly WHERE hour_utc = ?",
            (recent_hour,)).fetchone()
    assert old["requests"] == 999               # 窗口外：完全不参与重算
    assert recent["requests"] == 1 and recent["input_tokens"] == 5
    db.close()


def test_retention_prunes_checkin_events():
    """签到审计日志按保留期清理；未装配时不做任何清理。"""
    class _Events:
        def __init__(self) -> None:
            self.keep: int | None = None

        def prune(self, *, keep_days: int) -> int:
            self.keep = keep_days
            return 5

    events = _Events()
    report = RetentionTask(_RecordingCollector(), checkin_events=events,
                           retention_days=30).run_once(now=1_700_000_000)
    assert events.keep == 30 and report["purged_checkin_events"] == 5

    # 老调用方（不传 checkin_events）不清理，报告里计 0
    bare = RetentionTask(_RecordingCollector()).run_once(now=1_700_000_000)
    assert bare["purged_checkin_events"] == 0


def test_retention_prunes_access_freezes():
    """内容拒绝命中按保留期清理；未装配时计 0。"""
    class _Freezes:
        def __init__(self) -> None:
            self.keep: int | None = None
            self.now: int | None = None

        def prune(self, *, keep_days: int, now: int | None = None) -> int:
            self.keep, self.now = keep_days, now
            return 3

    freezes = _Freezes()
    report = RetentionTask(_RecordingCollector(), access_freezes=freezes,
                           retention_days=45).run_once(now=1_700_000_000)
    assert freezes.keep == 45 and freezes.now == 1_700_000_000
    assert report["purged_access_freezes"] == 3
    bare = RetentionTask(_RecordingCollector()).run_once(now=1_700_000_000)
    assert bare["purged_access_freezes"] == 0


def test_retention_days_defaults_to_45():
    """默认保留期与 `Settings.retention_days` 一致（8 类数据共用）。"""
    from src.config import Settings

    assert RetentionTask(_RecordingCollector())._retention_days() == 45
    # 显式传值：不得依赖本地 .env（CI 没有）
    assert Settings(APP_SECRET="x" * 32).retention_days == 45


def test_retention_days_callable_is_read_every_round():
    """生产装配传取值器：管理台改完下一轮即生效，无需重启。"""
    class _Events:
        def __init__(self) -> None:
            self.keeps: list[int] = []

        def prune(self, *, keep_days: int) -> int:
            self.keeps.append(keep_days)
            return 0

    current = {"days": 45}
    events = _Events()
    task = RetentionTask(_RecordingCollector(), checkin_events=events,
                         retention_days=lambda: current["days"])
    task.run_once(now=1_700_000_000)
    current["days"] = 30
    task.run_once(now=1_700_000_000)
    assert events.keeps == [45, 30]


def test_retention_days_reaches_all_eight_targets():
    """同一个值必须传到每一类数据的清理入口，不能有漏项。"""
    class _Sink:
        def __init__(self) -> None:
            self.keeps: list[int] = []

        def prune(self, *, keep_days: int) -> int:
            self.keeps.append(keep_days)
            return 0

    class _Logs:
        def __init__(self) -> None:
            self.keeps: list[int] = []

        def purge(self, *, keep_days: int, now: int | None = None) -> int:
            self.keeps.append(keep_days)
            return 0

    class _Freezes(_Sink):
        def prune(self, *, keep_days: int, now: int | None = None) -> int:
            self.keeps.append(keep_days)
            return 0

    sinks = {name: _Sink() for name in
             ("credit_events", "audit", "alerts", "growth_events", "checkin_events")}
    logs = _Logs()
    freezes = _Freezes()
    collector = _RecordingCollector()
    RetentionTask(collector, retention_days=45, logs=logs, access_freezes=freezes,
                  **sinks).run_once(now=1_700_000_000)
    assert collector.purged_days == 45
    assert logs.keeps == [45] and freezes.keeps == [45]
    assert [sink.keeps for sink in sinks.values()] == [[45]] * len(sinks)
