"""分组分位（P50/P90/P95/P99）与失败归因查询。

分位只从明细表算（小时汇总只有 sum/count），口径为 nearest-rank：
第 p 百分位 = 第 ⌈p·n/100⌉ 小的值，n 为该组**有值**样本数（NULL 不占名次）。
"""

from __future__ import annotations

import time

from src.stats.query import ERROR_TREND_MAX_HOURS, ERROR_TREND_WINDOW_SECONDS, PERCENTILES


def _record_latencies(collector, values, *, provider="trae", model="m", username="u",
                      now: int | None = None):
    """写一批成功请求：latency 取 `values`，ttfb 取 1/10（两列独立排名）。"""
    for index, value in enumerate(values):
        collector.record(username=username, provider=provider, model=model, ok=True,
                         latency_ms=value, ttfb_ms=value // 10,
                         now=None if now is None else now + index)


def test_group_rows_carry_every_percentile(stats):
    """一次查询下发全部四档分位（latency 与 ttfb 各一列）。"""
    collector, query = stats
    _record_latencies(collector, range(100, 2100, 100))       # n=20
    row = query.by_provider(username="u")[0]
    # n=20：P50 第 10 小、P90 第 18 小、P95 第 19 小、P99 第 20 小
    assert row["p50_latency_ms"] == 1000 and row["p50_ttfb_ms"] == 100
    assert row["p90_latency_ms"] == 1800 and row["p90_ttfb_ms"] == 180
    assert row["p95_latency_ms"] == 1900 and row["p95_ttfb_ms"] == 190
    assert row["p99_latency_ms"] == 2000 and row["p99_ttfb_ms"] == 200
    # 每档都在：加档只改 PERCENTILES，行结构自动跟上
    for pct in PERCENTILES:
        assert f"p{pct}_latency_ms" in row and f"p{pct}_ttfb_ms" in row


def test_percentile_rank_matches_nearest_rank_formula(stats):
    """小样本（n=7）逐档核对整数公式 `⌈p·n/100⌉`，含向上取整边界。"""
    collector, query = stats
    values = [value * 100 for value in range(1, 8)]            # 100..700，n=7
    _record_latencies(collector, values)
    row = query.by_provider(username="u")[0]
    for pct in PERCENTILES:
        rank = -(-pct * len(values) // 100)                    # ⌈p·n/100⌉
        expected = values[rank - 1]
        assert row[f"p{pct}_latency_ms"] == expected, pct
        assert row[f"p{pct}_ttfb_ms"] == expected // 10, pct


def test_percentiles_null_when_group_has_no_success(stats):
    """无成功样本：四档全 NULL（前端显示 —），不拿 0 冒充。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="m", ok=False, latency_ms=500)
    row = query.by_provider(username="u")[0]
    for pct in PERCENTILES:
        assert row[f"p{pct}_latency_ms"] is None
        assert row[f"p{pct}_ttfb_ms"] is None


def test_percentiles_available_on_every_dimension(stats):
    """四条分组路径（hourly × 3 + events）共用同一分位实现。"""
    collector, query = stats
    _record_latencies(collector, range(100, 1100, 100), now=1_700_000_000)
    for index in range(10):
        collector.record(username="u", provider="trae", model="m", ok=True,
                         credential_id="cred_a", latency_ms=(index + 1) * 100,
                         ttfb_ms=(index + 1) * 10, now=1_700_000_000 + index)
    for rows in (query.by_provider(username="u"), query.by_model(username="u"),
                 query.by_user(username="u"), query.by_credential(username="u")):
        assert rows[0]["p50_latency_ms"] == 500
        assert rows[0]["p99_latency_ms"] == 1000


def test_group_sort_by_each_percentile(stats):
    """p50/p90/p99 都是合法排序键（JOIN 列别名），与 p95 同一路径。"""
    collector, query = stats
    for provider, latency in (("trae", 100), ("codebuddy", 200), ("zen", 300)):
        collector.record(username="u", provider=provider, model="m", ok=True,
                         latency_ms=latency, ttfb_ms=latency // 10)
    for pct in PERCENTILES:
        for kind in ("latency_ms", "ttfb_ms"):
            rows = query.by_provider(username="u", sort=f"p{pct}_{kind}", order="desc")
            assert [row["provider"] for row in rows] == ["zen", "codebuddy", "trae"]


def test_events_filter_only_failed(stats):
    """`ok=0` 只看失败：失败归因卡片点行下钻时靠它对齐计数。"""
    collector, query = stats
    collector.record(username="u", provider="trae", model="ok-model", ok=True, now=1000)
    collector.record(username="u", provider="trae", model="bad-model", ok=False,
                     error_type="rate_limit", now=1001)
    failed = query.events(username="u", ok=0)
    assert [row["model"] for row in failed["events"]] == ["bad-model"]
    # offset 模式同样生效（total 跟着过滤）
    assert query.events(username="u", ok=0, sort="ts", order="asc")["total"] == 1
    assert [row["model"] for row in query.events(username="u", ok=1)["events"]] == ["ok-model"]
    # 不传 = 不限制（历史行为）
    assert len(query.events(username="u")["events"]) == 2


def test_export_events_filter_only_failed(stats):
    collector, query = stats
    collector.record(username="u", provider="trae", model="ok-model", ok=True, now=1000)
    collector.record(username="u", provider="trae", model="bad-model", ok=False, now=1001)
    assert [row["model"] for row in query.export_events(username="u", ok=0)] == ["bad-model"]


def test_errors_groups_by_provider_model_and_error_type(stats):
    """按 (provider, model, error_type) 分组计数，并按失败数降序。"""
    collector, query = stats
    now = 1_700_000_000
    for offset in range(3):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="rate_limit", now=now + offset)
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="upstream_error", now=now + 10)
    collector.record(username="v", provider="codebuddy", model="kimi", ok=False,
                     error_type="rate_limit", now=now + 20)
    # 成功请求不计入归因
    collector.record(username="u", provider="trae", model="glm", ok=True, now=now + 30)
    rows = query.errors(since=now - 100, now=now)
    assert rows == [
        {"provider": "trae", "model": "glm", "error_type": "rate_limit",
         "failures": 3, "rescued": 0, "last_ts": now + 2},
        {"provider": "codebuddy", "model": "kimi", "error_type": "rate_limit",
         "failures": 1, "rescued": 0, "last_ts": now + 20},
        {"provider": "trae", "model": "glm", "error_type": "upstream_error",
         "failures": 1, "rescued": 0, "last_ts": now + 10},
    ]


def test_errors_keeps_unknown_error_type_and_respects_scope(stats):
    """未上报错误类型（NULL）也是失败，单独成组；作用域按 username 收窄。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False, now=now)
    collector.record(username="v", provider="trae", model="glm", ok=False,
                     error_type="upstream_error", now=now)
    all_rows = query.errors(since=now - 10, now=now)
    assert {(row["error_type"]) for row in all_rows} == {None, "upstream_error"}
    scoped = query.errors(username="u", since=now - 10, now=now)
    assert len(scoped) == 1 and scoped[0]["error_type"] is None


def test_errors_default_window_is_last_24h(stats):
    """不给 since 时默认最近 24 小时（`now` 可注入，测试不依赖真实时钟）。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now - 60)
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now - 2 * 86400)
    assert len(query.errors(now=now)) == 1
    # 不给 now：走真实时钟。另写一条「此刻」的失败，证明该分支按真实时间开窗
    collector.record(username="u", provider="codebuddy", model="kimi", ok=False,
                     error_type="rate_limit")
    assert len(query.errors()) == 1


def test_errors_limit_is_floored_at_one(stats):
    """limit=0 仍返回一组（`max(1, limit)`）：空响应会被前端读成「没有失败」。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now)
    collector.record(username="u", provider="codebuddy", model="kimi", ok=False,
                     error_type="rate_limit", now=now)
    assert len(query.errors(since=now - 10, limit=0, now=now)) == 1
    assert len(query.errors(since=now - 10, limit=1, now=now)) == 1
    assert len(query.errors(since=now - 10, limit=5, now=now)) == 2


def test_errors_empty(stats):
    _collector, query = stats
    assert query.errors(now=int(time.time())) == []


def test_errors_counts_rescued_attempts_by_request_id(stats):
    """同 request_id 另有成功行 = 换号救回，单列下发（failures − rescued 才是受损数）。

    换号重试是常态：`invalid_request` 每次上游拒绝都落一行，随后换渠道成功
    也留着这条失败。不区分会把「已救回的尝试」读成「用户没拿到结果」。
    """
    from src.request_context import set_request_id

    collector, query = stats
    now = 1_700_000_000
    try:
        # req-a：先失败后成功（救回）
        set_request_id("req-a")
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="invalid_request", now=now)
        collector.record(username="u", provider="codebuddy", model="glm", ok=True,
                         now=now + 1)
        # req-b：只失败（未救回）
        set_request_id("req-b")
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="invalid_request", now=now + 2)
        # req-c：同一渠道两次失败 + 一次成功，两行都算救回
        set_request_id("req-c")
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="invalid_request", now=now + 3)
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="invalid_request", now=now + 4)
        collector.record(username="u", provider="trae", model="glm", ok=True, now=now + 5)
    finally:
        set_request_id(None)

    rows = query.errors(since=now - 10, now=now)
    assert len(rows) == 1
    row = rows[0]
    assert row["failures"] == 4          # req-a 1 + req-b 1 + req-c 2
    assert row["rescued"] == 3           # req-a 1 + req-c 2
    assert row["failures"] - row["rescued"] == 1   # 只有 req-b 真正受损


def test_errors_rescued_ignores_rows_without_request_id(stats):
    """老库历史行 request_id 为 NULL：无法关联成功行，恒算未救回（不误报救回）。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now)
    row = query.errors(since=now - 10, now=now)[0]
    assert row["failures"] == 1 and row["rescued"] == 0


def test_errors_rescued_is_scoped_to_same_user(stats):
    """request_id 来自入站 `X-Request-ID`（客户端可伪造）：跨用户不能互相「救回」。

    只按 ID 关联时，bob 的成功行会把 alice 的失败标成已救回（实测可复现），
    传了 `username=` 的查询同样会读到跨租户数据。
    """
    from src.request_context import set_request_id

    collector, query = stats
    now = 1_700_000_000
    try:
        set_request_id("shared-id")
        collector.record(username="alice", provider="trae", model="glm", ok=False,
                         error_type="rate_limit", now=now)
        collector.record(username="bob", provider="codebuddy", model="glm", ok=True,
                         now=now + 1)
    finally:
        set_request_id(None)

    alice = query.errors(username="alice", since=now - 10, now=now)
    assert alice[0]["failures"] == 1 and alice[0]["rescued"] == 0
    everyone = query.errors(since=now - 10, now=now)
    assert sum(row["rescued"] for row in everyone) == 0


def test_errors_rescued_sees_success_after_window_end(stats):
    """救援判定不叠加时间窗：成功行可能落在窗口右界之后（同一请求的重试）。"""
    from src.request_context import set_request_id

    collector, query = stats
    now = 1_700_000_000
    try:
        set_request_id("req-late")
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="invalid_request", now=now)
        collector.record(username="u", provider="codebuddy", model="glm", ok=True,
                         now=now + 500)
    finally:
        set_request_id(None)

    # 窗口 [now-10, now+100)：成功行在窗口外，仍应算救回
    rows = query.errors(since=now - 10, until=now + 100, now=now)
    assert rows[0]["failures"] == 1 and rows[0]["rescued"] == 1


# --------------------------------------------------- rescued 口径判据（P2-16）

#: `errors()` 的 rescued 口径参照实现（逐行相关子查询）。生产查询必须与它
#: 逐字段等价，否则「救回数」会悄悄漂移。任何改写都要同时复核这几条用例。
#:
#: P2-16 原本要求把这段改写成「先聚合成功集再 LEFT JOIN」，但实测该写法在
#: 所有场景下都更慢（见 `errors()` docstring 与 `tests/stats/test_query_percentiles.py`
#: 里的说明）：救援判定**不叠加时间窗**，聚合侧因此必须物化全表成功集
#: （保留期满时可近百万行），而逐行 `EXISTS` 是走索引的点查。
_REFERENCE_ERRORS_SQL = """
    SELECT e.provider, e.model, e.error_type, COUNT(*) AS failures,
           SUM(CASE WHEN EXISTS (
               SELECT 1 FROM usage_events s
               WHERE s.request_id = e.request_id
                 AND s.username = e.username AND s.ok = 1)
           THEN 1 ELSE 0 END) AS rescued,
           MAX(e.ts) AS last_ts
    FROM usage_events e
    WHERE e.ts >= ? AND e.ts < ? AND e.ok = 0
    GROUP BY e.provider, e.model, e.error_type
    ORDER BY failures DESC, e.provider, e.model, e.error_type
    LIMIT ?
"""


def _reference_errors(db, *, since, until, limit=50):
    rows = db.connect().execute(_REFERENCE_ERRORS_SQL, (since, until, limit)).fetchall()
    return [{"provider": row["provider"], "model": row["model"],
             "error_type": row["error_type"], "failures": int(row["failures"]),
             "rescued": int(row["rescued"]), "last_ts": int(row["last_ts"])}
            for row in rows]


def _seed_rescue_edge_cases(collector, *, base=1_700_000_000):
    """把「救回」判定的所有边界一次性铺进库，供新旧口径对拍。

    覆盖：窗口内/外成功、同 request_id 多行成功（不能放大 failures）、
    request_id 为 NULL、跨用户同 ID、窗口左界之前成功、窗口右界之后成功。
    """
    from src.request_context import set_request_id

    rows = [
        # (request_id, username, provider, ok, ts)
        ("r-dup", "u", "trae", 0, base + 1),        # 3 行成功（重复）仍只算 1 次救回
        ("r-dup", "u", "codebuddy", 1, base + 2),
        ("r-dup", "u", "trae", 1, base + 3),
        ("r-dup", "u", "trae", 1, base + 4),
        (None, "u", "trae", 0, base + 5),            # 无 request_id：不可救回
        (None, "u", "trae", 1, base + 6),
        ("r-cross", "alice", "trae", 0, base + 7),   # bob 的成功不能救 alice
        ("r-cross", "bob", "codebuddy", 1, base + 8),
        ("r-early", "u", "trae", 0, base + 10),      # 成功在窗口左界之前
        ("r-early", "u", "codebuddy", 1, base - 100),
        ("r-late", "u", "trae", 0, base + 11),       # 成功在窗口右界之后
        ("r-late", "u", "codebuddy", 1, base + 500),
        ("r-two", "u", "trae", 0, base + 12),        # 同一请求两次失败都算救回
        ("r-two", "u", "trae", 0, base + 13),
        ("r-two", "u", "codebuddy", 1, base + 14),
    ]
    try:
        for request_id, username, provider, ok, ts in rows:
            set_request_id(request_id)
            collector.record(username=username, provider=provider, model="glm",
                             ok=bool(ok), error_type=None if ok else "invalid_request",
                             now=ts)
    finally:
        set_request_id(None)


def test_errors_rescued_matches_reference_exits_query(stats):
    """`errors()` 与参照实现**逐字段等价**（rescued 口径的判据）。"""
    collector, query = stats
    base = 1_700_000_000
    _seed_rescue_edge_cases(collector, base=base)

    since, until = base, base + 100
    new = query.errors(since=since, until=until, now=base)
    reference = _reference_errors(collector._db, since=since, until=until)
    assert new == reference
    # 边界本身的期望值（防止两边一起错）
    by_type = {row["error_type"]: row for row in new}
    assert by_type["invalid_request"]["failures"] == 7
    # 救回：r-dup 1 + r-early 1 + r-late 1 + r-two 2（bob/alice 跨用户不通、NULL 不算）
    assert by_type["invalid_request"]["rescued"] == 5


def test_errors_rescued_counts_each_failure_row_once_with_duplicate_successes(stats):
    """同一 (request_id, username) 有多行成功：`DISTINCT` 保证每行失败只算一次救回。"""
    from src.request_context import set_request_id

    collector, query = stats
    base = 1_700_000_000
    try:
        set_request_id("r")
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="rate_limit", now=base)
        for _ in range(5):
            collector.record(username="u", provider="codebuddy", model="glm", ok=True,
                             now=base + 1)
    finally:
        set_request_id(None)
    row = query.errors(since=base - 10, now=base)[0]
    # 若成功集没去重，`LEFT JOIN` 会把 failures 放大成 5
    assert row["failures"] == 1 and row["rescued"] == 1


def test_errors_rescued_sees_success_before_window_start(stats):
    """成功行也可能在窗口**左界之前**（同 request 的早先尝试）：同样算救回。

    新写法若给成功集加上 `ts >= since` 就会漏掉这类行——这条用例专门钉住
    「救援判定不叠加时间窗」的两端。
    """
    from src.request_context import set_request_id

    collector, query = stats
    base = 1_700_000_000
    try:
        set_request_id("r-before")
        collector.record(username="u", provider="codebuddy", model="glm", ok=True,
                         now=base - 5_000)
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="upstream_error", now=base)
    finally:
        set_request_id(None)
    rows = query.errors(since=base, until=base + 10, now=base)
    assert rows[0]["failures"] == 1 and rows[0]["rescued"] == 1


# ===== 失败趋势（小时汇总聚合，无逐行救援判定）=====

def _seed_hourly_failures(collector, *, now: int):
    """两小时三组失败 + 一小时成功（成功不计入趋势）。"""
    for offset in range(3):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="rate_limit", now=now + offset)
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="upstream_error", now=now + 10)
    collector.record(username="v", provider="codebuddy", model="kimi", ok=False,
                     error_type="rate_limit", now=now + 3600)
    collector.record(username="u", provider="trae", model="glm", ok=True, now=now + 20)


def test_error_trend_groups_by_hour_and_error_type(stats):
    """按小时桶 + error_type 分组；成功行不进趋势，也没有 rescued 字段。"""
    collector, query = stats
    now = 1_700_000_000
    _seed_hourly_failures(collector, now=now)
    trend = query.error_trend(since=now - 60, now=now + 7200)
    hour = (now // 3600) * 3600
    assert trend["points"] == [
        {"hour": hour, "failures": 4, "error_types": [
            {"error_type": "rate_limit", "failures": 3, "non_upstream": False},
            {"error_type": "upstream_error", "failures": 1, "non_upstream": False}]},
        {"hour": hour + 3600, "failures": 1, "error_types": [
            {"error_type": "rate_limit", "failures": 1, "non_upstream": False}]},
    ]
    assert trend["failures"] == 5
    assert trend["error_types"] == [
        {"error_type": "rate_limit", "failures": 4, "non_upstream": False},
        {"error_type": "upstream_error", "failures": 1, "non_upstream": False}]
    # 窗口内无客户端断连 → 单列合计为 0（不是缺字段）
    assert trend["client_disconnect"] == 0
    assert all("rescued" not in item for point in trend["points"]
               for item in point["error_types"])
    assert trend["truncated"] is False


def test_error_trend_reaches_beyond_detail_retention(stats):
    """小时汇总永久保留：60 天前的失败仍能被趋势查到（明细早已清理）。"""
    collector, query = stats
    now = 1_700_000_000
    old = now - 60 * 86400
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=old)
    # 按明细保留期清理后：明细归因查不到它，趋势（小时汇总）照样查得到
    collector.purge_expired(45, now=now)
    assert query.errors(since=old - 60, until=old + 60, now=now) == []
    trend = query.error_trend(since=old - 60, until=old + 60, now=now)
    assert trend["failures"] == 1
    assert trend["points"][0]["error_types"] == [
        {"error_type": "rate_limit", "failures": 1, "non_upstream": False}]


def test_error_trend_sums_match_hourly_dim(stats):
    """同一窗口内各 error_type 计数之和 == 汇总表对应行的失败计数。"""
    collector, query = stats
    now = 1_700_000_000
    _seed_hourly_failures(collector, now=now)
    trend = query.error_trend(since=now - 60, until=now + 7200, now=now)
    expected = query._db.connect().execute(
        "SELECT SUM(requests - ok_count) AS c FROM usage_hourly_dim "
        "WHERE hour_utc >= ? AND hour_utc < ?",
        [(now // 3600) * 3600, ((now + 7200) // 3600) * 3600]).fetchone()["c"]
    assert sum(item["failures"] for item in trend["error_types"]) == expected == 5


def test_error_trend_scope_and_drilldown(stats):
    """按用户收窄，可选按渠道 / 模型下钻。"""
    collector, query = stats
    now = 1_700_000_000
    _seed_hourly_failures(collector, now=now)
    window = {"since": now - 60, "until": now + 7200, "now": now}
    assert query.error_trend(username="v", **window)["failures"] == 1
    assert query.error_trend(provider="codebuddy", **window)["failures"] == 1
    assert query.error_trend(model="glm", **window)["failures"] == 4
    assert query.error_trend(model="nope", **window)["failures"] == 0


def test_error_trend_unknown_error_type_grouped_as_none(stats):
    """`''` 哨兵（未上报）与 NULL 合并成一组 `None`，前端显示「失败」。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False, now=now)
    trend = query.error_trend(since=now - 60, now=now)
    assert trend["error_types"] == [
        {"error_type": None, "failures": 1, "non_upstream": False}]


def test_error_trend_default_window_is_7_days(stats):
    """缺省窗口最近 7 天；桶数超上限时从下界截断并标注。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now - 60)
    trend = query.error_trend(now=now)
    assert trend["failures"] == 1
    assert trend["until"] - trend["since"] == ERROR_TREND_WINDOW_SECONDS
    # 窗口只给 until：下界按 until 往前推 7 天
    only_until = query.error_trend(until=now, now=now)
    assert only_until["until"] == ((now // 3600) + 1) * 3600
    assert only_until["since"] == only_until["until"] - ERROR_TREND_WINDOW_SECONDS
    # 超上限：截断到 MAX_HOURS 个桶，truncated=True
    wide = query.error_trend(since=0, until=now, now=now)
    assert wide["truncated"] is True
    assert (wide["until"] - wide["since"]) // 3600 == ERROR_TREND_MAX_HOURS


def test_error_trend_keeps_client_disconnect_and_lists_it(
    stats,
):
    """失败趋势**不过滤**非上游失败（小时汇总永久保留），而是单列合计对账。

    COD-146：同一窗口下 `errors()` 剔除 `client_disconnect` 并单列，趋势曾完全
    不区分，运维按趋势失败数对排行会得到无解释的差值。这里断言：`failures`
    仍是全量（含断连）、`client_disconnect` 单列合计、`error_types` 带
    `non_upstream` 标记，行本身一行不少。
    """
    collector, query = stats
    now = 1_700_000_000
    _seed_hourly_failures(collector, now=now)
    for index in range(2):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="client_disconnect", now=now + index)

    window = {"since": now - 60, "until": now + 7200, "now": now}
    trend = query.error_trend(**window)
    assert trend["failures"] == 7                      # 5 真失败 + 2 断连，全在
    assert trend["client_disconnect"] == 2
    assert trend["error_types"][0] == {"error_type": "rate_limit", "failures": 4,
                                       "non_upstream": False}
    assert {"error_type": "client_disconnect", "failures": 2,
            "non_upstream": True} in trend["error_types"]
    assert all(item["non_upstream"] is (item["error_type"] == "client_disconnect")
               for point in trend["points"] for item in point["error_types"])
    # 与排行对账：排行（明细）+ 断连单列 == 同窗口趋势全量
    ranked = sum(row["failures"] for row in query.errors(
        since=window["since"], until=window["until"], now=now))
    assert ranked == 5
    assert ranked + query.client_disconnect_count(
        since=window["since"], until=window["until"], now=now) == trend["failures"]


def test_error_trend_and_ranking_agree_on_content_rejected(stats):
    """COD-158：内容拒绝在趋势里单列合计，数值与排行同一实测相等，且不入主序列。

    内容拒绝在小时汇总里 `requests` 记 0（不占成功率分母，COD-144），`requests >
    ok_count` 直接把它过滤——趋势主序列永远数不到它，而排行仍作为独立类型展示。
    故趋势附加 `content_rejected` 单列合计（从明细取），对账式：
    `排行合计 - content_rejected + client_disconnect == 趋势 failures`。
    计数为 0 / 非 0 两种数据都要成立。
    """
    collector, query = stats
    now = 1_700_000_000
    _seed_hourly_failures(collector, now=now)
    window = {"since": now - 60, "until": now + 7200, "now": now}

    def rejected_total() -> int:
        return sum(row["failures"] for row in query.errors(**window)
                   if row["error_type"] == "content_rejected")

    # 无内容拒绝：字段为 0（不是缺字段），主序列与排行口径一致
    empty = query.error_trend(**window)
    assert rejected_total() == 0
    assert empty["content_rejected"] == 0
    assert all(item["error_type"] != "content_rejected"
               for point in empty["points"] for item in point["error_types"])
    assert empty["failures"] == 5

    for index in range(3):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="content_rejected", now=now + index)

    trend = query.error_trend(**window)
    assert rejected_total() == 3
    assert trend["content_rejected"] == 3
    # 主序列（上游失败）不含该项：失败数与无内容拒绝时一致
    assert trend["failures"] == empty["failures"] == 5
    assert "content_rejected" not in {item["error_type"]
                                      for item in trend["error_types"]}
    # 三方对账：排行（含内容拒绝）+ 断连单列 - 内容拒绝 == 趋势上游失败
    ranked = sum(row["failures"] for row in query.errors(**window))
    assert ranked == 8
    assert (ranked - trend["content_rejected"] + trend["client_disconnect"]
            == trend["failures"])


def test_content_rejected_count_scope_and_window(stats):
    """单列合计与排行同源（明细）：下钻 / 窗口 / 缺省窗口都与 `errors()` 一致。"""
    collector, query = stats
    now = 1_700_000_000
    for index in range(2):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="content_rejected", now=now - 10 + index)
    collector.record(username="v", provider="codebuddy", model="kimi", ok=False,
                     error_type="content_rejected", now=now - 5)
    # 非内容拒绝的失败不计入
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="rate_limit", now=now - 3)
    assert query.content_rejected_count(since=now - 60, now=now) == 3
    assert query.content_rejected_count(username="u", since=now - 60, now=now) == 2
    assert query.content_rejected_count(until=now - 6, now=now) == 2   # 半开区间
    assert query.content_rejected_count(now=now) == 3                  # 缺省 24h
    assert query.content_rejected_count(provider="nope", now=now) == 0


def test_errors_excludes_client_disconnect_from_ranking(stats):
    """客户端断连不进失败归因排行（COD-102）：与 `window_error_rate` 同口径。

    「用户随手关页面」不是「谁最该修」，算进排行会让首个建议变成查上游/凭证而
    实际无问题。断连计数另由 `client_disconnect_count()` 单列下发。
    """
    collector, query = stats
    now = 1_700_000_000
    for index in range(5):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type="client_disconnect", now=now - 10 + index)
    collector.record(username="u", provider="codebuddy", model="kimi", ok=False,
                     error_type="upstream_error", now=now - 5)
    collector.record(username="u", provider="qoder", model="qwen", ok=False,
                     error_type="credential_unavailable", now=now - 4)

    rows = query.errors(since=now - 60, now=now)
    # 两组都只 1 次，同数时按渠道名排序；真实上游错误排在 5 次断连之上
    assert [row["error_type"] for row in rows] == ["upstream_error",
                                                  "credential_unavailable"]
    assert rows[0]["failures"] == 1  # 真实上游错误排第一，而不是 5 次断连
    # 断连单列计数：归因合计 + 本计数 = 窗口内全部失败
    assert query.client_disconnect_count(since=now - 60, now=now) == 5
    assert sum(row["failures"] for row in rows) + 5 == 7


def test_client_disconnect_count_scope_window_and_empty(stats):
    """单列计数与 `errors()` 同一窗口/用户名口径；无断连时返回 0（不是 NULL）。"""
    collector, query = stats
    now = 1_700_000_000
    assert query.client_disconnect_count(since=now - 60, now=now) == 0
    collector.record(username="alice", provider="trae", model="glm", ok=False,
                     error_type="client_disconnect", now=now - 30)
    collector.record(username="bob", provider="trae", model="glm", ok=False,
                     error_type="client_disconnect", now=now - 20)
    # 窗口外的好失败不算
    collector.record(username="alice", provider="trae", model="glm", ok=False,
                     error_type="client_disconnect", now=now - 600)
    assert query.client_disconnect_count(since=now - 60, now=now) == 2
    assert query.client_disconnect_count(username="alice", since=now - 60,
                                         now=now) == 1
    assert query.client_disconnect_count(username="alice", since=now - 60,
                                         until=now - 25, now=now) == 1
    # since 缺省 → 默认最近 24h（与 errors() 同一常量）：-600s 那行也进来了
    assert query.client_disconnect_count(now=now) == 3


def test_errors_keeps_null_and_empty_error_type_rows(stats):
    """`NULL` / `''` 不因口径调整被误排除：它们仍是失败（历史行不能凭空消失）。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False, now=now - 3)
    collector.record(username="u", provider="codebuddy", model="kimi", ok=False,
                     error_type="", now=now - 2)
    collector.record(username="u", provider="qoder", model="qwen", ok=False,
                     error_type="client_disconnect", now=now - 1)
    rows = query.errors(since=now - 60, now=now)
    assert sorted(row["error_type"] or "" for row in rows) == ["", ""]


def test_errors_and_window_error_rate_agree_on_failed_set(stats):
    """同一窗口下两处失败集合一致：断连之外的失败计数相等（口径不再漂移）。"""
    collector, query = stats
    now = 1_700_000_000
    window = {"since": now - 3600}
    collector.record(username="u", provider="trae", model="glm", ok=True, now=now - 50)
    for error_type in ("client_disconnect", "upstream_error", "rate_limit", None, ""):
        collector.record(username="u", provider="trae", model="glm", ok=False,
                         error_type=error_type, now=now - 40)
    rows = query.errors(now=now, **window)
    _requests, failed = collector.window_error_rate(**window)
    assert sum(row["failures"] for row in rows) == failed == 4
    assert query.client_disconnect_count(now=now, **window) == 1


def test_errors_lists_content_rejected_as_its_own_type(stats):
    """COD-144：内容拒绝在失败归因里单列一类，不并入 invalid_request。"""
    collector, query = stats
    now = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="content_rejected", now=now)
    collector.record(username="u", provider="trae", model="glm", ok=False,
                     error_type="invalid_request", now=now + 1)
    rows = {row["error_type"]: row["failures"] for row in
            query.errors(since=now - 100, now=now)}
    assert rows == {"content_rejected": 1, "invalid_request": 1}
