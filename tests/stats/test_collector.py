"""统计采集、小时汇总与保留期回收。"""

from __future__ import annotations

import time

import pytest

from src.tasks.retention import RetentionTask


def test_stats_records_and_redacts(stats):
    collector, query = stats
    collector.record(username="alice", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=10, output_tokens=20, latency_ms=100, ttfb_ms=30)
    collector.record(username="alice", provider="codebuddy", model="glm-5.2", ok=False,
                     error_type="upstream_error", credit=0.5)
    overview = query.overview(username="alice")
    assert overview["requests"] == 2 and overview["ok_count"] == 1
    assert overview["success_rate"] == 0.5
    assert overview["input_tokens"] == 10
    assert overview["credit"] == 0.5
    assert overview["avg_latency_ms"] == 100
    assert overview["avg_ttfb_ms"] == 30
    by_provider = query.by_provider(username="alice")
    assert [row["provider"] for row in by_provider] == ["codebuddy", "trae"]

def test_stats_credit_is_null_when_never_known(stats):
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert query.overview(username="u")["credit"] is None
    assert query.overview(username="u")["credit_estimated"] is False

def test_stats_estimated_credit_flag_flows_through(stats):
    """推算积分：明细标 1、总览/按渠道标 ≈、events 带标记；无 credit 的推算标记被丢弃。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="deepseek-v4.1-flash", ok=True,
                     input_tokens=1000, output_tokens=200, credit=0.05,
                     credit_estimated=True)
    collector.record(username="u", provider="codebuddy", model="glm-5.2", ok=True,
                     input_tokens=10, output_tokens=5, credit=1.5)
    # credit 缺失时推算标记无意义，落库应为 0
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     credit_estimated=True)

    overview = query.overview(username="u")
    assert overview["credit"] == 1.55
    assert overview["credit_estimated"] is True

    rows = {row["provider"]: row for row in query.by_provider(username="u")}
    assert rows["trae"]["credit_estimated"] is True
    assert rows["codebuddy"]["credit_estimated"] is False

    events = query.events(username="u")["events"]
    by_model = {e["model"]: e for e in events}
    assert by_model["deepseek-v4.1-flash"]["credit_estimated"] == 1
    assert by_model["glm-5.2"]["credit_estimated"] == 0
    # 只有真值 credit 的渠道不标推算
    collector.record(username="v", provider="codebuddy", model="m", ok=True, credit=2.0)
    assert query.overview(username="v")["credit_estimated"] is False
    assert query.by_provider(username="v")[0]["credit_estimated"] is False

def test_stats_rollup_preserves_estimated_known(stats):
    """retention rollup 重算小时汇总时保留 credit_estimated_known。"""
    collector, query = stats
    now = int(time.time())
    collector.record(username="u", provider="trae", model="m", ok=True, credit=0.05,
                     credit_estimated=True, now=now)
    collector.record(username="u", provider="trae", model="m", ok=True, credit=0.10,
                     credit_estimated=True, now=now)
    collector.record(username="u", provider="trae", model="m", ok=True, credit=0.20,
                     now=now)
    collector.rollup_hourly(since=now - 10)
    row = query._db.connect().execute(
        "SELECT credit_estimated_known, credit_known FROM usage_hourly").fetchone()
    assert row["credit_estimated_known"] == 2
    assert row["credit_known"] == 3

def test_stats_hourly_cache_denominator_counts_reported_input_only(stats):
    """小时分母只累加上报过缓存的输入量；NULL（TRAE 未上报）不计入。

    增量写入（`_bump_hourly`）与全量重算（`rollup_hourly`）必须给出同一结果。
    """
    collector, query = stats
    now = int(time.time())
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=900, now=now)                     # 未上报（NULL）
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=100, cached_tokens=40, now=now)   # 上报命中
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=50, cached_tokens=0, now=now)     # 上报未命中

    def hourly():
        return query._db.connect().execute(
            "SELECT input_tokens, cached_tokens, cached_known, cached_input_tokens"
            " FROM usage_hourly").fetchone()

    expected = (1050, 40, 2, 150)       # 分母 = 100 + 50，不含未上报的 900
    row = hourly()
    assert (row["input_tokens"], row["cached_tokens"], row["cached_known"],
            row["cached_input_tokens"]) == expected
    # rollup 重算路径与增量路径等价
    collector.rollup_hourly()
    row = hourly()
    assert (row["input_tokens"], row["cached_tokens"], row["cached_known"],
            row["cached_input_tokens"]) == expected


def test_stats_normalizes_model_and_error_type(stats):
    collector, query = stats
    collector.record(username="u", provider="trae", model="x" * 100, ok=False,
                     error_type="not-a-controlled-value", credit=-5)
    rows = query.by_provider(username="u")
    assert rows[0]["requests"] == 1
    row = query._db.connect().execute(
        "SELECT model, error_type, credit FROM usage_events").fetchone()
    assert row["model"] == "unknown" and row["error_type"] is None and row["credit"] is None


def test_record_keeps_upstream_blocked(stats):
    """COD-103：`upstream_blocked` 在受控白名单里，走 record 不被置 NULL。

    该类型已写进 `stats.query.UPSTREAM_MODEL_ERROR_TYPES`（疑似下线视图口径），
    白名单少它就会“口径承诺了、库里永远没有”。
    """
    from src.stats import query as stats_query
    from src.stats.collector import CONTROLLED_ERROR_TYPES

    assert "upstream_blocked" in CONTROLLED_ERROR_TYPES
    assert "upstream_blocked" in stats_query.UPSTREAM_MODEL_ERROR_TYPES
    collector, query = stats
    collector.record(username="u", provider="trae", model="glm-5.3", ok=False,
                     error_type="upstream_blocked")
    row = query._db.connect().execute(
        "SELECT error_type FROM usage_events").fetchone()
    assert row["error_type"] == "upstream_blocked"


@pytest.mark.parametrize("model", [None, "", "has space", "bad\ncontrol", 5])
def test_safe_model_rejects_invalid(stats, model):
    collector, query = stats
    collector.record(username="u", provider="trae", model=model, ok=True)
    assert query._db.connect().execute(
        "SELECT model FROM usage_events").fetchone()["model"] == "unknown"


def test_purge_keeps_partially_populated_hour_intact(stats):
    """边界小时不得被删一半：否则下一轮 rollup 把汇总行覆盖成缩小值。

    rollup 对整行是 REPLACE 语义，purge 只删已完全过期的小时（切点向上
    对齐到小时边界），保证「仍有明细的小时保有全部明细」。
    """
    collector, _query = stats
    now = int(time.time())
    hour = (now // 3600) * 3600
    # 同一小时内两条明细：早的已过期（200 天前同一小时），晚的还在
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=100, now=hour - 200 * 86400 + 1)
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=10, now=hour + 1)
    RetentionTask(collector, retention_days=90).run_once()
    row = collector._db.connect().execute(
        "SELECT SUM(input_tokens) AS t, SUM(requests) AS r FROM usage_hourly").fetchone()
    assert (row["t"], row["r"]) == (110, 2)      # 两条都在，未被截断

def test_stats_retention_and_rollup(stats):
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True, input_tokens=5,
                     latency_ms=10, now=1000)
    collector.record(username="u", provider="trae", model="m", ok=True, input_tokens=5,
                     latency_ms=20, now=2000)
    task = RetentionTask(collector, retention_days=90)
    # 周期 rollup 只重算最近窗口（见 ROLLUP_OVERLAP_SECONDS）：本用例的时间戳
    # 是 1970 年，必须显式给 now，否则窗口外什么都扫不到。
    first = task.run_once(now=10_000)
    assert first["rolled_up"] >= 1
    rows = query._db.connect().execute(
        "SELECT requests, input_tokens FROM usage_hourly").fetchall()
    assert sum(r["requests"] for r in rows) == 2
    # 显式 now 同样传播给清理：run_once 不得用真实时间聪明地删掉 1970 年明细
    # （此前会），否则下面「再写一条再清」的计数是两段真实时刻的杂凑。
    assert collector.purge_expired(90, now=10_000 + 91 * 86400) == 2
    # 再写一条（同 ts=1000，尚未清理过的新明细）
    collector.record(username="u", provider="trae", model="m", ok=True, now=1000)
    assert collector.purge_expired(90, now=1000 + 91 * 86400) == 1
    # 小时汇总永久保留
    assert query._db.connect().execute(
        "SELECT COUNT(*) AS c FROM usage_hourly").fetchone()["c"] >= 1

def test_purge_expired_keeps_content_rejected_as_appeal_evidence(stats):
    """COD-358：content_rejected 明细默认永久保留；其他失败/成功行照常回收。"""
    collector, query = stats
    old = 1_700_000_000
    now = old + 90 * 86400
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="content_rejected", now=old)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="rate_limit", now=old)
    collector.record(username="u", provider="trae", model="m", ok=True, now=old)
    assert collector.purge_expired(45, now=now) == 2
    rows = query._db.connect().execute(
        "SELECT error_type FROM usage_events").fetchall()
    assert [row["error_type"] for row in rows] == ["content_rejected"]

def test_retention_task_run_keeps_content_rejected(stats):
    """默认保留期清理流程（RetentionTask）同样不删 content_rejected 行。"""
    collector, query = stats
    old = 1_700_000_000
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="content_rejected", now=old)
    collector.record(username="u", provider="trae", model="m", ok=True, now=old)
    RetentionTask(collector, retention_days=45).run_once(now=old + 90 * 86400)
    rows = query._db.connect().execute(
        "SELECT error_type FROM usage_events").fetchall()
    assert [row["error_type"] for row in rows] == ["content_rejected"]

def test_stats_rollup_is_idempotent(stats):
    collector, _query = stats
    collector.record(username="u", provider="trae", model="m", ok=True, now=10_000)
    collector.rollup_hourly()
    collector.rollup_hourly()
    total = collector._db.connect().execute(
        "SELECT SUM(requests) AS s FROM usage_hourly").fetchone()["s"]
    assert total == 1

def test_stats_record_handles_negative_and_bool_tokens(stats):
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=-1, output_tokens=True, reasoning_tokens=None,
                     latency_ms=-5, ttfb_ms=True, credit=-1.0)
    row = query._db.connect().execute(
        "SELECT input_tokens, output_tokens, latency_ms, credit FROM usage_events").fetchone()
    assert row["input_tokens"] is None and row["output_tokens"] is None
    assert row["latency_ms"] is None and row["credit"] is None

def test_stats_record_persists_input_estimate_for_calibration(stats):
    """`input_tokens_estimate` 落库：非法值（NaN / 负 / bool）存 NULL。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=20, input_tokens_estimate=10.5, now=1100)
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=20, input_tokens_estimate=float("nan"), now=1100)
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=20, input_tokens_estimate=True, now=1100)
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=20, input_tokens_estimate=-1.0, now=1100)
    rows = query._db.connect().execute(
        "SELECT input_tokens_estimate FROM usage_events ORDER BY rowid").fetchall()
    assert [row["input_tokens_estimate"] for row in rows] == [10.5, None, None, None]


def test_stats_record_rejects_non_finite_credit(stats):
    """L1：NaN/Inf 不进聚合（污染不可回滚），落库为 NULL。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True,
                     credit=float("inf"))
    collector.record(username="u", provider="trae", model="m", ok=True,
                     credit=float("nan"))
    rows = query._db.connect().execute(
        "SELECT credit FROM usage_events").fetchall()
    assert [r["credit"] for r in rows] == [None, None]

def test_stats_record_defaults_username_when_blank(stats):
    collector, query = stats
    collector.record(username="", provider="trae", model="m", ok=True)
    assert query.by_provider()[0]["requests"] == 1


def test_metrics_provider_model_and_tokens_aggregate_hourly(stats):
    """`/metrics` 的两个小时汇总查询：按 (渠道, 模型) / 渠道聚合、稳定排序。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=10, output_tokens=20, reasoning_tokens=1, cached_tokens=3)
    collector.record(username="u", provider="trae", model="m", ok=False)
    collector.record(username="v", provider="codebuddy", model="m", ok=True,
                     input_tokens=7)
    assert query.metrics_provider_model() == [
        ("codebuddy", "m", 1, 1), ("trae", "m", 2, 1)]
    assert query.metrics_provider_tokens() == [
        ("codebuddy", 7, 0, 0, 0), ("trae", 10, 20, 1, 3)]


def test_error_totals_counts_only_controlled_types(stats):
    """未知 error_type 归一为 None → 不计入 /metrics 的失败计数。"""
    collector, _query = stats
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="rate_limit")
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="not-controlled")
    collector.record(username="u", provider="codebuddy", model="m", ok=True)
    collector.record(username="u", provider="codebuddy", model="m", ok=False,
                     error_type="upstream_error")
    # 稳定排序：按 (provider, kind)
    assert collector.error_totals() == [("codebuddy", "upstream_error", 1),
                                        ("trae", "rate_limit", 1)]


# ------------------------------------------------------------ 实时流回调


def test_record_publishes_redacted_row_after_commit(stats):
    """落库后广播：拿到 rowid 与已脱敏字段（不含提示词/请求头）。"""
    _collector, _query = stats
    from src.stats.collector import StatsCollector

    published: list[dict] = []
    collector = StatsCollector(stats[0]._db, on_record=published.append)
    collector.record(username="alice", provider="trae", model="glm-5.2", ok=True,
                     credential_id="cred-1", input_tokens=10, output_tokens=20,
                     latency_ms=100, now=1234)
    assert len(published) == 1
    row = published[0]
    assert row["rowid"] > 0
    assert row["ts"] == 1234 and row["username"] == "alice"
    assert row["provider"] == "trae" and row["model"] == "glm-5.2"
    assert row["credential_id"] == "cred-1" and row["ok"] == 1
    assert row["input_tokens"] == 10 and row["output_tokens"] == 20
    assert row["latency_ms"] == 100
    # 广播的字段集与 /api/stats/events 一致：不含 credential_name（端点按角色补）
    assert "credential_name" not in row
    assert "prompt" not in row and "headers" not in row
    # 派生速度列也在广播里：本行未带首字数据 → 不可测
    assert row["tps"] is None and row["tps_visible"] is None


def test_record_publishes_per_request_speed(stats):
    """广播行自带逐请求速度（实时表那一列不查库）：规则与明细端点一致。"""
    from src.stats.collector import StatsCollector

    published: list[dict] = []
    collector = StatsCollector(stats[0]._db, on_record=published.append)
    collector.record(username="u", provider="trae", model="m", ok=True,
                     output_tokens=1000, reasoning_tokens=750,
                     latency_ms=6000, ttfb_ms=1000)      # 生成 5.0s：总 200 / 正文 50
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="upstream_error", output_tokens=900,
                     latency_ms=3000, ttfb_ms=1000)      # 失败请求不算
    assert (published[0]["tps"], published[0]["tps_visible"]) == (200.0, 50.0)
    assert (published[1]["tps"], published[1]["tps_visible"]) == (None, None)


def test_record_without_callback_is_silent(stats):
    """未装配实时流（脚本 / 老装配）：写入照常，不报错。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert query.overview(username="u")["requests"] == 1


def test_record_swallows_publish_failure(stats):
    """订阅者出问题不能让统计写入（进而让聊天响应）失败。"""
    from src.stats.collector import StatsCollector

    def boom(_row):
        raise RuntimeError("subscriber exploded")

    collector = StatsCollector(stats[0]._db, on_record=boom)
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert stats[1].overview(username="u")["requests"] == 1


def test_record_notifies_paid_snapshot_after_commit(stats):
    """每写一行明细就失效实测扣费快照：否则新观测要等 600s TTL 才生效。

    目录 x0 数据烧额度的窗口正是这段延迟——`invalidate()` 的 docstring 承诺
    「刚写完一条明细的调用方用」，装配点必须真的接上。
    """
    from src.stats.collector import StatsCollector

    calls: list[int] = []
    collector = StatsCollector(stats[0]._db, on_write=lambda: calls.append(1))
    collector.record(username="u", provider="trae", model="m", ok=True)
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert calls == [1, 1]


def test_record_swallows_paid_snapshot_failure(stats):
    """快照失效失败同样不能影响统计写入。"""
    from src.stats.collector import StatsCollector

    def boom():
        raise RuntimeError("invalidate exploded")

    collector = StatsCollector(stats[0]._db, on_write=boom)
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert stats[1].overview(username="u")["requests"] == 1


def test_record_notifies_paid_snapshot_writer_is_optional(stats):
    """未装配 `on_write`（脚本 / 老装配）：写入照常，不报错。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True)
    assert query.overview(username="u")["requests"] == 1


def test_record_publishes_normalized_model_and_error_type(stats):
    """广播的是**归一后**的值（与明细表一致），不是调用方原始入参。"""
    from src.stats.collector import StatsCollector

    published: list[dict] = []
    collector = StatsCollector(stats[0]._db, on_record=published.append)
    collector.record(username="u", provider="trae", model="x" * 100, ok=False,
                     error_type="not-controlled")
    assert published[0]["model"] == "unknown"
    assert published[0]["error_type"] is None


def test_window_key_usage_groups_by_key_and_orders_by_tokens(stats):
    """按 Key 告警的数据源：只统计带 Key 的明细，token 降序。"""
    from src.request_context import set_api_key_id

    collector, _query = stats
    for key_id, tokens in (("k1", 10), ("k1", 30), ("k2", 999), (None, 5000)):
        set_api_key_id(key_id)
        try:
            collector.record(username=f"u-{key_id}", provider="trae", model="m",
                             ok=True, input_tokens=tokens, output_tokens=0)
        finally:
            set_api_key_id(None)
    rows = collector.window_key_usage(since=0)
    assert [row["api_key_id"] for row in rows] == ["k2", "k1"]
    assert rows[1]["tokens"] == 40
    assert rows[1]["requests"] == 2
    # 窗口外不返回（since 取未来）
    assert collector.window_key_usage(since=int(time.time()) + 3600) == []


def test_window_cost_sums_known_hours(stats):
    """预算告警的数据源：窗口内成本求和 + 可定价小时数。"""
    collector, _query = stats
    collector.record(username="u", provider="trae", model="deepseek-v4.1-flash",
                     ok=True, input_tokens=100, output_tokens=10)
    collector.rollup_hourly()
    spent, known, hours = collector.window_cost(since=0)
    assert spent >= 0
    assert hours == 1
    assert known in (0, 1)          # 价表未装配时 cost 为 NULL → known=0
    # 窗口外（未来）→ 全 0，不是 None
    assert collector.window_cost(since=int(time.time()) + 3600) == (0.0, 0, 0)


# ---------------------------------------------------- 全维度汇总（v45）

def test_hourly_dim_incremental_write_splits_by_dimensions(stats):
    """全维度汇总按凭证/Key/错误类型分桶；成功行与失败行不混桶。

    维度列用哨兵 `''`（SQLite 主键里 NULL 不参与唯一性判定，用 NULL 会让
    `ON CONFLICT` 失效、退化成无限 INSERT）。
    """
    collector, query = stats
    now = int(time.time())
    collector.record(username="u", provider="trae", model="m", ok=True,
                     credential_id="c1", now=now)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     credential_id="c1", error_type="rate_limit", now=now)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     credential_id="c1", error_type="rate_limit", now=now)
    rows = query._db.connect().execute(
        "SELECT credential_id, api_key_id, error_type, requests, ok_count "
        "FROM usage_hourly_dim ORDER BY error_type").fetchall()
    assert [tuple(row) for row in rows] == [
        # 成功行：error_type 是哨兵 ''
        ("c1", "", "", 1, 1),
        ("c1", "", "rate_limit", 2, 0),
    ]


def test_hourly_dim_uses_sentinel_for_missing_dimensions(stats):
    """无凭证/无 Key 的行落哨兵 `''`，而不是 NULL——否则累加会失控。"""
    collector, query = stats
    now = int(time.time())
    for _ in range(5):
        collector.record(username="u", provider="trae", model="m", ok=True, now=now)
    rows = query._db.connect().execute(
        "SELECT COUNT(*) n, SUM(requests) total FROM usage_hourly_dim").fetchone()
    # 5 次同键请求必须合成 **1 行**，不是 5 行
    assert rows["n"] == 1
    assert rows["total"] == 5


def test_hourly_dim_rollup_matches_incremental(stats):
    """全量重算与增量写入给出同一结果（两条路径不能漂移）。"""
    collector, query = stats
    now = int(time.time())
    collector.record(username="u", provider="trae", model="m", ok=True,
                     credential_id="c1", input_tokens=100, now=now)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     credential_id="c1", error_type="network_error", now=now)
    before = [tuple(row) for row in query._db.connect().execute(
        "SELECT credential_id, error_type, requests, ok_count, input_tokens "
        "FROM usage_hourly_dim ORDER BY error_type")]
    collector.rollup_hourly()
    after = [tuple(row) for row in query._db.connect().execute(
        "SELECT credential_id, error_type, requests, ok_count, input_tokens "
        "FROM usage_hourly_dim ORDER BY error_type")]
    assert before == after


def test_hourly_columns_constants_match_schema_and_diff_by_four(stats):
    """两张表的列清单只差 4 列，且常量与真表结构逐列同名同序。

    列名只在 `src/stats/collector.py` 的模块常量里定义一次（`_HOURLY_COLUMNS` /
    `_HOURLY_DIM_COLUMNS`）；这条用例把常量钉在 schema 上——从常量里删一列或改
    一列，它立刻失败。
    """
    from src.stats.collector import _HOURLY_COLUMNS, _HOURLY_DIM_COLUMNS

    _collector, query = stats
    conn = query._db.connect()

    def columns_of(table):
        return tuple(row["name"] for row in conn.execute(f"PRAGMA table_info({table})"))

    assert columns_of("usage_hourly") == _HOURLY_COLUMNS
    assert columns_of("usage_hourly_dim") == _HOURLY_DIM_COLUMNS
    # 差异恰好是 3 个维度列 + cost_unknown
    assert set(_HOURLY_DIM_COLUMNS) - set(_HOURLY_COLUMNS) == {
        "credential_id", "api_key_id", "error_type", "cost_unknown"}
    assert set(_HOURLY_COLUMNS) <= set(_HOURLY_DIM_COLUMNS)


def test_hourly_dim_equals_hourly_on_shared_columns(stats):
    """同小时同明细：两张汇总表在共有列上逐列相等（增量与 rollup 两条路径都要成立）。

    全维度表按凭证/Key/错误类型分桶，把差异列按小时/人/渠道/模型再求和就应与
    汇总表逐列相等——这条断言兜住「有人改其中一张表的列或聚合表达式」。
    """
    from src.stats.collector import _HOURLY_COLUMNS

    collector, query = stats
    now = int(time.time())
    collector.record(username="u", provider="trae", model="deepseek-v4.1-flash", ok=True,
                     credential_id="c1", input_tokens=120,
                     output_tokens=30, cached_tokens=20, credit=0.5,
                     credit_estimated=True, latency_ms=90, ttfb_ms=12,
                     cache_hit=True, now=now)
    collector.record(username="u", provider="trae", model="deepseek-v4.1-flash", ok=False,
                     credential_id="c2", error_type="rate_limit",
                     latency_ms=800, now=now)

    keys = ", ".join(_HOURLY_COLUMNS[:4])
    sums = ", ".join(f"SUM({column})" for column in _HOURLY_COLUMNS[4:])
    hourly_sql = f"SELECT {', '.join(_HOURLY_COLUMNS)} FROM usage_hourly"
    dim_sql = f"SELECT {keys}, {sums} FROM usage_hourly_dim GROUP BY {keys}"

    def rows():
        conn = query._db.connect()
        return ([tuple(row) for row in conn.execute(hourly_sql)],
                [tuple(row) for row in conn.execute(dim_sql)])

    incremental = rows()
    assert incremental[0] == incremental[1] and len(incremental[0]) == 1
    # 逐列相等不是「都为空」：requests / ok_count 必须真的是 2 / 1
    assert incremental[0][0][4:6] == (2, 1)
    collector.rollup_hourly()
    assert rows() == incremental


def test_hourly_upsert_rejects_unknown_table(stats):
    """拼 SQL 的 helper 只认常量白名单里的两张表，其它表名直接拒绝。"""
    from src.stats.collector import _hourly_upsert_row

    _collector, query = stats
    with pytest.raises(ValueError, match="未知的小时汇总表"):
        _hourly_upsert_row(query._db.connect(), "usage_events", {})


def test_hourly_dim_tracks_cost_unknown(tmp_path):
    """`cost_unknown` 只数「拿到用量却定不了价」的行。

    零 token 的失败行（选号阶段就失败）成本按构造为 0，不能算进 cost_unknown，
    否则一条失败就会让 Key 成本配额整天 fail closed。
    """
    from src.db.conn import Database
    from src.db.migrate import apply_schema
    from src.stats.collector import StatsCollector
    from src.stats.query import StatsQuery

    db = Database(tmp_path / "dim.sqlite3")
    apply_schema(db.connect())
    # 只给 glm-5.2 定价：m 这个模型匹配不到价 → cost_usd 为 None
    prices = {"glm-5.2": (1.0, 2.0, 0.1)}
    collector = StatsCollector(db, prices=lambda: prices, usd_cny_rate=lambda: 6.7)
    query = StatsQuery(db)
    now = int(time.time())
    # 有 token 但 model 无价 → 算无价
    collector.record(username="u", provider="trae", model="m", ok=True,
                     input_tokens=10, output_tokens=5, now=now)
    # 有 token 且有价 → 不算
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=10, output_tokens=5, now=now)
    # 无 token 的失败行 → 不算
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="no_healthy_credential", now=now)
    row = query._db.connect().execute(
        "SELECT SUM(requests) requests, SUM(cost_known) known, "
        "SUM(cost_unknown) unknown FROM usage_hourly_dim").fetchone()
    assert row["requests"] == 3
    assert row["known"] == 1
    assert row["unknown"] == 1
    db.close()


# --------------------------------------------- 非白名单 error_type 护栏（COD-106）


def test_uncontrolled_error_type_warns_once_and_still_normalizes(stats, caplog):
    """白名单外的 error_type：仍归一为 None，但告警一次并带上 provider 与原值。"""
    collector, query = stats
    with caplog.at_level("WARNING", logger="src.stats.collector"):
        for _ in range(2):
            collector.record(username="u", provider="trae", model="m", ok=False,
                             error_type="rate_limt")  # 拼错：少一个 i
        # 换 provider 是另一个组合，单独告警
        collector.record(username="u", provider="codebuddy", model="m", ok=False,
                         error_type="rate_limt")
    warnings = [r for r in caplog.records if "非白名单 error_type" in r.getMessage()]
    assert len(warnings) == 2
    assert "trae" in warnings[0].getMessage()
    assert "rate_limt" in warnings[0].getMessage()
    rows = query._db.connect().execute(
        "SELECT provider, error_type FROM usage_events ORDER BY provider").fetchall()
    assert [(row["provider"], row["error_type"]) for row in rows] == [
        ("codebuddy", None), ("trae", None), ("trae", None)]


def test_controlled_and_none_error_type_never_warn(stats, caplog):
    """白名单取值与 None 走同一条快路径：不产生任何告警。"""
    collector, _query = stats
    with caplog.at_level("WARNING", logger="src.stats.collector"):
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="rate_limit")
        collector.record(username="u", provider="trae", model="m", ok=True)
        collector.record(username="u", provider="trae", model="m", ok=False)
    assert not [r for r in caplog.records if "非白名单 error_type" in r.getMessage()]


def test_src_error_type_literals_are_controlled():
    """扫描 src/ 下 `error_type=<字面量>`，断言 ⊆ CONTROLLED_ERROR_TYPES。

    与双向同步断言（web/src/api/__tests__/display.test.ts）互补：那边只比
    枚举与文案，拦不住调用点拼错的字符串，这里在 CI 阶段就失败。
    """
    import re
    from pathlib import Path

    from src.stats.collector import CONTROLLED_ERROR_TYPES

    pattern = re.compile(r"\berror_type\s*=\s*([\"'])(?P<value>[^\"'\n]*)\1")
    literals: set[str] = set()
    for path in Path(__file__).resolve().parents[2].joinpath("src").rglob("*.py"):
        literals.update(match.group("value")
                        for match in pattern.finditer(path.read_text(encoding="utf-8")))
    assert literals, "扫描没提取到任何 error_type 字面量，正则或目录可能已失效"
    assert literals <= CONTROLLED_ERROR_TYPES, sorted(literals - CONTROLLED_ERROR_TYPES)


def test_content_rejected_stays_out_of_success_rate(stats):
    """COD-144：混入 N 条 content_rejected 后成功率与不含时相等（不进分母）。

    内容拒绝是用户内容的问题，不是上游失败；复用 invalid_request 还会被
    `scripts/cleanup_invalid_stats.py` 当白打整组删掉（失败归因页显示 0 而
    `access_freezes` 计数还在）。增量写入与全量 rollup 两条路径同口径。
    """
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=True)
    collector.record(username="u", provider="trae", model="m", ok=False,
                     error_type="upstream_error")
    baseline = query.overview(username="u")
    assert baseline["requests"] == 2 and baseline["success_rate"] == 0.5

    for _ in range(3):
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="content_rejected")
    after = query.overview(username="u")
    assert (after["requests"], after["ok_count"]) == (2, 1)
    assert after["success_rate"] == baseline["success_rate"]
    # 图表口径（小时汇总上的 ratio_ok）同样不变
    collector.rollup_hourly()
    rebuilt = query.overview(username="u")
    assert rebuilt["requests"] == 2 and rebuilt["success_rate"] == 0.5
    assert query.timeline(username="u", metric="success_rate")[-1]["trae"] == 0.5


# --- 公开 rollup 契约（COD-164）：ops 脚本只依赖 hourly_rollup_spec ---------

def test_hourly_rollup_spec_exposes_named_fields_for_known_tables():
    """每张已知表都给出具名结构：表名、整行列、冲突键、逐列表达式齐备。"""
    from src.stats.collector import (
        _HOURLY_ROLLUP_EXPRESSIONS,
        _HOURLY_TABLES,
        hourly_rollup_spec,
    )

    for table, (columns, conflict) in _HOURLY_TABLES.items():
        spec = hourly_rollup_spec(table)
        assert spec.table == table
        assert spec.columns == columns
        assert spec.conflict_key == conflict
        # 表达式与内部常量同源；业务上每列都必须有取值表达式
        assert dict(spec.expressions) == _HOURLY_ROLLUP_EXPRESSIONS
        assert set(columns) <= set(spec.expressions)


def test_hourly_rollup_spec_is_immutable_and_cannot_be_positionally_unpacked():
    """不可变 + 不可迭代：调用方只能按字段取值，杜绝按位置解包。"""
    from dataclasses import FrozenInstanceError

    from src.stats.collector import hourly_rollup_spec

    spec = hourly_rollup_spec("usage_hourly")
    with pytest.raises(FrozenInstanceError):
        spec.columns = ()  # type: ignore[misc]
    with pytest.raises(TypeError):
        spec.expressions["arm"] = "1"  # type: ignore[index]
    with pytest.raises(TypeError):
        iter(spec)  # type: ignore[call-overload]


def test_hourly_rollup_spec_unknown_table_lists_supported():
    """未知表名抛 ValueError，消息里列出支持的表名（脚本侧不吞异常）。"""
    from src.stats.collector import hourly_rollup_spec

    with pytest.raises(ValueError) as exc:
        hourly_rollup_spec("usage_bogus")
    message = str(exc.value)
    assert "usage_bogus" in message
    assert "usage_hourly" in message and "usage_hourly_dim" in message


def test_tool_usage_event_counts_without_polluting_requests(stats):
    """COD-335：工具计量行按 tool_calls 汇总，不进入请求数 / 成功率 / 延迟。"""
    collector, query = stats
    collector.record(username="u", provider="codebuddy", model="glm-5.2", ok=True,
                     credential_id="c1", latency_ms=100, input_tokens=10)
    collector.record(username="u", provider="codebuddy", model="glm-5.2", ok=True,
                     credential_id="c1", error_type=None, latency_ms=40,
                     tool_type="web_search", tool_calls=1, tool_results=3)
    collector.record(username="u", provider="codebuddy", model="glm-5.2", ok=False,
                     credential_id="c1", error_type="upstream_error", latency_ms=20,
                     tool_type="web_search", tool_calls=1)
    overview = query.overview(username="u")
    assert overview["requests"] == 1 and overview["ok_count"] == 1
    assert overview["tool_calls"] == 2 and overview["tool_ok_count"] == 1
    assert overview["avg_latency_ms"] == 100
    rows = {r["provider"]: r for r in query.by_provider(username="u")}
    assert rows["codebuddy"]["tool_calls"] == 2
    assert rows["codebuddy"]["tool_ok_count"] == 1
    cred = query.by_credential(username="u")[0]
    assert cred["tool_calls"] == 2 and cred["tool_ok_count"] == 1
    events = query.events(username="u")["events"]
    assert [e["tool_type"] for e in events].count("web_search") == 2
    # rollup 重算后口径一致
    collector.rollup_hourly()
    assert query.overview(username="u")["tool_calls"] == 2
    assert query.overview(username="u")["requests"] == 1


def test_tool_event_rejects_bad_shapes_and_non_upstream_failures(stats):
    """工具行的边界：空 tool_type 归一为 NULL，负计数归零，不计入失败告警。"""
    collector, query = stats
    collector.record(username="u", provider="codebuddy", model="m", ok=True,
                     tool_type="", tool_calls=-1, tool_results=-2)
    row = query._db.connect().execute(
        "SELECT tool_type, tool_calls, tool_results FROM usage_events").fetchone()
    assert row["tool_type"] is None
    assert row["tool_calls"] == 0 and row["tool_results"] == 0
    assert query.overview(username="u")["tool_calls"] == 0
