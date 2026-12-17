"""成本估算（OpenRouter 刊例价）与统计成本列。

覆盖：单请求估算（缓存夹取、缺 token / 缺模型降级、候选键匹配）、汇率换算
（非法汇率兜底）、采集器写入与查询聚合（overview / by_provider / timeline /
events）、汇率热更。

价表本身与「模型列表」目录的构建 / 落盘 / 抓取在 `src/benchmarks.py`（单一
OpenRouter 数据源，与能力分同一次抓取），由 `tests/provider/test_benchmarks.py` 覆盖；
这里只留纯计算与统计侧。
"""

from __future__ import annotations

import time

import pytest

from src.db.conn import Database
from src.db.migrate import apply_schema
from src.pricing import estimate_cost_usd, to_cny
from src.stats.collector import StatsCollector
from src.stats.query import StatsQuery

# ------------------------------------------------------------------ 估算与换算


def test_estimate_cost_usd_splits_cached_and_uncached():
    table = {"m": (1.0, 2.0, 0.1)}       # USD / 百万 token
    cost = estimate_cost_usd(table, "m", input_tokens=1_000_000,
                             output_tokens=1_000_000, cached_tokens=400_000)
    # 未命中 60 万 * 1 + 命中 40 万 * 0.1 + 输出 100 万 * 2 = 0.6+0.04+2 = 2.64
    assert cost == pytest.approx(2.64)


def test_estimate_cost_usd_clamps_cached_to_input():
    table = {"m": (1.0, 0.0, 0.0)}
    # 上报 100 万缓存但只有 10 万输入：未命中夹到 0，不出现负的未命中
    cost = estimate_cost_usd(table, "m", input_tokens=100_000, output_tokens=0,
                             cached_tokens=1_000_000)
    assert cost == pytest.approx(100_000 * 0.0 / 1_000_000)  # 10 万全按缓存价 0


def test_estimate_cost_usd_model_case_insensitive_and_stripped():
    table = {"glm-5.2": (1.0, 0.0, 1.0)}
    assert estimate_cost_usd(table, " GLM-5.2 ", input_tokens=1_000_000,
                             output_tokens=0, cached_tokens=0) == pytest.approx(1.0)


def test_estimate_cost_usd_unknown_returns_none():
    table = {"m": (1.0, 2.0, 0.1)}
    assert estimate_cost_usd(table, "other", input_tokens=10, output_tokens=1,
                             cached_tokens=None) is None
    assert estimate_cost_usd(None, "m", input_tokens=10, output_tokens=1,
                             cached_tokens=None) is None
    assert estimate_cost_usd(table, None, input_tokens=10, output_tokens=1,
                             cached_tokens=None) is None
    assert estimate_cost_usd(table, "", input_tokens=10, output_tokens=1,
                             cached_tokens=None) is None


def test_estimate_cost_usd_without_input_tokens_is_none():
    """拿不到输入 token 就无法估算——不能拿 0 冒充「免费」。"""
    table = {"m": (1.0, 2.0, 0.1)}
    assert estimate_cost_usd(table, "m", input_tokens=None, output_tokens=5,
                             cached_tokens=None) is None


def test_estimate_cost_usd_clamps_negative_counts():
    table = {"m": (1.0, 2.0, 1.0)}
    assert estimate_cost_usd(table, "m", input_tokens=-5, output_tokens=-5,
                             cached_tokens=-5) == 0.0


def test_estimate_cost_usd_missing_output_uses_zero():
    table = {"m": (1.0, 2.0, 1.0)}
    assert estimate_cost_usd(table, "m", input_tokens=1_000_000, output_tokens=None,
                             cached_tokens=None) == pytest.approx(1.0)


def test_estimate_cost_usd_channel_variants_use_base_model_price():
    """渠道分发代号（OfficeAce 的 `-0930`、CodeBuddy 国际站的 `-sg`）按同一个
    `deepseek-v4.1-flash` 刊例价算，不再显示 `—`。

    价表里没有这两个 id，靠 `model_match` 的显式等价规则命中基础模型；
    `-1017` 快照尾缀由 `MODEL_SYNONYMS` 统一收敛（与 `-1214` 同口径），故也
    按基础模型刊例价计费。
    """
    table = {"deepseek-v4.1-flash": (0.03552, 0.12, 0.03552)}
    base = estimate_cost_usd(table, "deepseek-v4.1-flash", input_tokens=1000,
                             output_tokens=100, cached_tokens=0)
    for model in ("deepseek-v4.1-flash-0930", "deepseek-v4.1-flash-sg"):
        assert estimate_cost_usd(table, model, input_tokens=1000, output_tokens=100,
                                 cached_tokens=0) == base
    assert estimate_cost_usd(table, "deepseek-v4.1-flash-1017", input_tokens=1000,
                             output_tokens=100, cached_tokens=0) == base


def test_to_cny_falls_back_on_invalid_rate():
    assert to_cny(1.0, 6.7) == pytest.approx(6.7)
    assert to_cny(1.0, 0) == 1.0          # 非正 → 1:1
    assert to_cny(1.0, -3) == 1.0
    assert to_cny(1.0, "abc") == 1.0      # 非数值 → 1:1
    assert to_cny(1.0, float("nan")) == 1.0


# ------------------------------------------------------------------ 采集与查询


@pytest.fixture()
def collector_query(tmp_path):
    db = Database(tmp_path / "p.sqlite3")
    apply_schema(db.connect())
    prices = {"glm-5.2": (1.0, 2.0, 0.1)}
    collector = StatsCollector(db, prices=lambda: prices, usd_cny_rate=lambda: 6.7)
    yield collector, StatsQuery(db), db
    db.close()


def test_collector_writes_cost_at_record_time(collector_query):
    collector, query, db = collector_query
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=1_000_000, cached_tokens=0)
    row = db.connect().execute(
        "SELECT cost_usd, cost_cny FROM usage_events").fetchone()
    assert row["cost_usd"] == pytest.approx(3.0)          # 1*1 + 1*2
    assert row["cost_cny"] == pytest.approx(3.0 * 6.7)


def test_collector_cost_none_when_model_unmatched(collector_query):
    collector, _query, db = collector_query
    collector.record(username="u", provider="trae", model="unknown-model", ok=True,
                     input_tokens=10, output_tokens=20)
    row = db.connect().execute(
        "SELECT cost_usd, cost_cny FROM usage_events").fetchone()
    assert row["cost_usd"] is None and row["cost_cny"] is None


def test_collector_without_prices_never_sets_cost(tmp_path):
    db = Database(tmp_path / "p2.sqlite3")
    apply_schema(db.connect())
    collector = StatsCollector(db)               # 老装配：不估算成本
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=100, output_tokens=100)
    row = db.connect().execute(
        "SELECT cost_usd FROM usage_events").fetchone()
    assert row["cost_usd"] is None
    db.close()


def test_collector_cost_failure_is_swallowed(tmp_path, caplog):
    """价表取值器抛异常只降级为无成本，绝不影响统计写入。"""
    db = Database(tmp_path / "p3.sqlite3")
    apply_schema(db.connect())

    def boom():
        raise RuntimeError("price source down")

    collector = StatsCollector(db, prices=boom, usd_cny_rate=lambda: 6.7)
    with caplog.at_level("WARNING"):
        collector.record(username="u", provider="trae", model="m", ok=True,
                         input_tokens=10, output_tokens=10)
    row = db.connect().execute(
        "SELECT cost_usd FROM usage_events").fetchone()
    assert row["cost_usd"] is None
    assert any("成本估算失败" in r.getMessage() for r in caplog.records)
    db.close()


def test_query_overview_and_provider_cost(collector_query):
    collector, query, _db = collector_query
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0)
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=1_000_000, output_tokens=0)
    overview = query.overview(username="u")
    assert overview["cost_usd"] == pytest.approx(1.0)     # 仅可定价那条计入
    assert overview["cost_cny"] == pytest.approx(6.7)
    rows = {row["provider"]: row for row in query.by_provider(username="u")}
    assert rows["trae"]["cost_usd"] == pytest.approx(1.0)


def test_overview_unpriced_requests_exposes_cost_unknown(collector_query):
    """总览的 `unpriced_requests` = 同窗口 `usage_hourly_dim.cost_unknown` 的聚合值。

    这是「成本为 0」与「真免费」的唯一区分点：拿 token 但价表无该模型的行算
    未定价，零 token 的失败行（成本按构造为 0）不算。
    """
    collector, query, _db = collector_query
    # 未定价且拿到 token → 计入
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=10, output_tokens=5)
    # 可定价 → 不计入
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=10, output_tokens=5)
    # 零 token 的失败行 → 成本按构造为 0，不算未定价
    collector.record(username="u", provider="trae", model="unpriced", ok=False,
                     error_type="upstream_blocked")
    expected = _db.connect().execute(
        "SELECT COALESCE(SUM(cost_unknown), 0) AS unknown "
        "FROM usage_hourly_dim WHERE username = 'u'").fetchone()["unknown"]
    assert expected == 1
    assert query.overview(username="u")["unpriced_requests"] == expected
    # 无未定价请求 → 0（不是 None：0 是「都定了价」这个事实）
    assert query.overview(username="nobody")["unpriced_requests"] == 0
    # 时间窗与成本同源：窗口内无未定价行即 0
    now = int(time.time())
    assert query.overview(username="u", since=now + 3600)["unpriced_requests"] == 0


def test_query_cost_none_when_nothing_priced(collector_query):
    collector, query, _db = collector_query
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=1_000_000, output_tokens=0)
    assert query.overview(username="u")["cost_usd"] is None
    assert query.overview(username="u")["cost_cny"] is None
    assert query.by_provider(username="u")[0]["cost_usd"] is None


def test_query_events_carry_cost(collector_query):
    collector, query, _db = collector_query
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0)
    event = query.events(username="u")["events"][0]
    assert event["cost_usd"] == pytest.approx(1.0)
    assert event["cost_cny"] == pytest.approx(6.7)


def test_query_timeline_cost_metric_none_for_unpriced(collector_query):
    collector, query, _db = collector_query
    hour = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=hour)
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=hour)
    points = query.timeline(username="u", metric="cost")
    assert points[0]["trae"] == pytest.approx(6.7)        # 仅可定价部分


def test_query_timeline_cost_none_when_hour_unpriced(collector_query):
    collector, query, _db = collector_query
    hour = 1_700_000_000
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=100, output_tokens=0, now=hour)
    assert query.timeline(username="u", metric="cost")[0]["trae"] is None


def test_query_model_timeline_cost_metric(collector_query):
    collector, query, _db = collector_query
    hour = 1_700_000_000
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=hour)
    result = query.model_timeline(username="u", metric="cost")
    assert result["models"] == ["glm-5.2"]
    assert result["points"][0]["glm-5.2"] == pytest.approx(6.7)


def test_query_model_timeline_cost_unpriced_is_none(collector_query):
    collector, query, _db = collector_query
    hour = 1_700_000_000
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=100, output_tokens=0, now=hour)
    result = query.model_timeline(username="u", metric="cost")
    assert result["points"][0]["unpriced"] is None


def test_query_timeline_cost_per_request(collector_query):
    """单请求成本 = 已定价成本 ÷ 请求数（先聚合后相除）；无可定价明细给 None。"""
    collector, query, _db = collector_query
    hour = 1_699_999_200                    # 整点，与小时桶对齐
    # 两条可定价（各 1M 输入 = 1 USD = 6.7 CNY）+ 一条不可定价
    for offset in (0, 1):
        collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                         input_tokens=1_000_000, output_tokens=0, now=hour + offset)
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=hour + 2)
    points = query.timeline(username="u", metric="cost_per_request")
    # 成本只算可定价部分（13.4 CNY），请求数 3 → 4.466667
    assert points[0]["trae"] == pytest.approx(13.4 / 3, rel=1e-4)

    # 全部不可定价 → None（不是 0 元）
    other_hour = hour + 3600
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=100, output_tokens=0, now=other_hour)
    points = query.timeline(username="u", metric="cost_per_request",
                            since=other_hour)
    assert points[0]["trae"] is None


def test_collector_rollup_preserves_cost(collector_query):
    collector, query, db = collector_query
    now = int(time.time())
    collector.record(username="u", provider="trae", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=now)
    collector.record(username="u", provider="trae", model="unpriced", ok=True,
                     input_tokens=1_000_000, output_tokens=0, now=now)
    collector.rollup_hourly(since=now - 10)
    row = db.connect().execute(
        "SELECT cost_usd_sum, cost_cny_sum, cost_known FROM usage_hourly").fetchone()
    assert row["cost_usd_sum"] == pytest.approx(1.0)
    assert row["cost_cny_sum"] == pytest.approx(6.7)
    assert row["cost_known"] == 1



# ------------------------------------------------- 缓存写入（cache_creation）


def test_estimate_cost_usd_prices_cache_creation_separately():
    """缓存写入按 cache_write 单价单独计价，且不重复计入全价 input。"""
    table = {"m": (1.0, 2.0, 0.1, 1.25)}   # USD / 百万 token
    cost = estimate_cost_usd(
        table, "m", input_tokens=1_000_000, output_tokens=0,
        cached_tokens=0, cache_creation_tokens=400_000)
    # 写入 40 万 * 1.25 + 未命中 60 万 * 1 = 0.5 + 0.6
    assert cost == pytest.approx(1.1)


def test_estimate_cost_usd_cache_creation_falls_back_to_input_price():
    """老三元组（无 cache_write 价）回落 input 单价，不编 1.25 倍系数。"""
    table = {"m": (1.0, 0.0, 0.1)}
    cost = estimate_cost_usd(
        table, "m", input_tokens=1_000_000, output_tokens=0,
        cached_tokens=0, cache_creation_tokens=400_000)
    assert cost == pytest.approx(1.0)   # 40 万 * 1 + 60 万 * 1


def test_estimate_cost_usd_clamps_cache_creation_to_remaining_input():
    """写入与命中夹到剩余输入：不出现负的未命中，也不重复计费同一批 token。"""
    table = {"m": (1.0, 0.0, 0.0, 2.0)}
    cost = estimate_cost_usd(
        table, "m", input_tokens=100_000, output_tokens=0,
        cached_tokens=80_000, cache_creation_tokens=50_000)
    # 命中 8 万 * 0 + 写入夹到剩余 2 万 * 2 = 0.04
    assert cost == pytest.approx(0.04)
    # cache_creation 为 None 与显式 0 同价（上游未上报 = 不额外计费）
    base = estimate_cost_usd(table, "m", input_tokens=100_000, output_tokens=0,
                             cached_tokens=None)
    assert estimate_cost_usd(table, "m", input_tokens=100_000, output_tokens=0,
                             cached_tokens=None, cache_creation_tokens=0) == base
    assert base == pytest.approx(0.1)


def test_collector_records_cache_creation_and_prices_it(tmp_path):
    """上游报缓存写入时：明细落库真值，成本按 cache_write 单价计。"""
    db = Database(tmp_path / "cc.sqlite3")
    apply_schema(db.connect())
    prices = {"glm-5.2": (1.0, 0.0, 0.1, 1.25)}
    collector = StatsCollector(db, prices=lambda: prices, usd_cny_rate=lambda: 1.0)
    collector.record(username="u", provider="claude", model="glm-5.2", ok=True,
                     input_tokens=1_000_000, output_tokens=0, cached_tokens=0,
                     cache_creation_tokens=400_000)
    row = db.connect().execute(
        "SELECT cache_creation_tokens, cost_usd FROM usage_events").fetchone()
    assert row["cache_creation_tokens"] == 400_000
    # 写入 40 万 * 1.25 + 未命中 60 万 * 1 = 1.1
    assert row["cost_usd"] == pytest.approx(1.1)
    # 小时汇总与查询侧同口径
    collector.rollup_hourly()
    query = StatsQuery(db)
    assert query.overview(username="u")["cache_creation_tokens"] == 400_000
    assert query.by_provider(username="u")[0]["cache_creation_tokens"] == 400_000
    db.close()


def test_collector_cache_creation_defaults_to_zero_when_upstream_silent(tmp_path):
    """上游不报缓存写入 → 列落 NULL、小时汇总累加 0，prompt/cached 不受影响。"""
    db = Database(tmp_path / "cc0.sqlite3")
    apply_schema(db.connect())
    collector = StatsCollector(db, prices=lambda: {"m": (1.0, 0.0, 0.5, 2.0)},
                               usd_cny_rate=lambda: 1.0)
    collector.record(username="u", provider="openai", model="m", ok=True,
                     input_tokens=1_000_000, output_tokens=0, cached_tokens=200_000)
    row = db.connect().execute(
        "SELECT input_tokens, cached_tokens, cache_creation_tokens, cost_usd"
        " FROM usage_events").fetchone()
    assert (row["input_tokens"], row["cached_tokens"]) == (1_000_000, 200_000)
    assert row["cache_creation_tokens"] is None       # 未上报 ≠ 0
    assert row["cost_usd"] == pytest.approx(0.9)      # 命中 20 万*0.5 + 未命中 80 万*1
    collector.rollup_hourly()
    query = StatsQuery(db)
    assert query.overview(username="u")["cache_creation_tokens"] == 0
    db.close()
