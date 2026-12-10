"""延迟档聚合（`engine/latency.py`）：窗口、样本阈值、缓存与容错。"""

from __future__ import annotations

import pytest

from src.db.conn import Database
from src.engine.latency import (
    LATENCY_MAX_MODELS,
    LatencyRanking,
    latency_rows,
    percentile_50,
)


def test_percentile_50_odd_even_and_empty():
    assert percentile_50([]) == 0.0
    assert percentile_50([7]) == 7.0
    assert percentile_50([300, 100, 200]) == 200.0        # 乱序也取中位
    assert percentile_50([100, 200, 300, 400]) == 250.0   # 偶数取中间两值均值


def _fake(rows_by_model):
    calls: list[tuple[int, str]] = []

    def source(since, model):
        calls.append((since, model))
        return rows_by_model.get(model, [])

    return source, calls


def test_p50_for_requires_min_samples_and_uses_median():
    source, _ = _fake({"m": [("a", 100), ("a", 300), ("a", 200),
                             ("b", 10), ("b", 20)]})
    ranks = LatencyRanking(source, window=1800, min_samples=3,
                           now_fn=lambda: 10_000.0).p50_for("m")
    assert ranks == {"a": 200.0}          # b 只有 2 条样本 → 视为无数据


def test_p50_for_skips_empty_credential_and_none_latency():
    source, _ = _fake({"m": [("", 10), ("a", None), ("a", 100), ("a", 100)]})
    ranks = LatencyRanking(source, window=1800, min_samples=2,
                           now_fn=lambda: 10_000.0).p50_for("m")
    assert ranks == {"a": 100.0}


def test_p50_for_window_zero_yields_since_now_and_empty_cache_on_no_rows():
    source, calls = _fake({})
    ranks = LatencyRanking(source, window=0, min_samples=5,
                           now_fn=lambda: 10_000.0).p50_for("m")
    assert ranks == {}
    assert calls == [(10_000, "m")]


def test_p50_for_window_negative_clamped_to_now():
    source, calls = _fake({})
    LatencyRanking(source, window=lambda: -100, min_samples=1,
                   now_fn=lambda: 10_000.0).p50_for("m")
    assert calls == [(10_000, "m")]


def test_p50_for_min_samples_floor_is_one():
    """阈值 0/负值被钳到 1：没有 0 条样本也能「够格」这种退化口径。"""
    source, _ = _fake({"m": [("a", 50)]})
    ranks = LatencyRanking(source, window=1800, min_samples=0,
                           now_fn=lambda: 10_000.0).p50_for("m")
    assert ranks == {"a": 50.0}


def test_cache_reuses_within_ttl_and_refreshes_after():
    clock = [1000.0]
    source, calls = _fake({"m": [("a", 100), ("a", 100)]})
    ranking = LatencyRanking(source, window=1800, min_samples=2, ttl=30.0,
                             now_fn=lambda: clock[0])
    assert ranking.p50_for("m") == {"a": 100.0}
    assert ranking.p50_for("m") == {"a": 100.0}
    assert len(calls) == 1                       # TTL 内复用
    clock[0] += 31.0
    ranking.p50_for("m")
    assert len(calls) == 2                       # 过期重算


def test_invalidate_drops_cache():
    source, calls = _fake({"m": [("a", 100), ("a", 100)]})
    ranking = LatencyRanking(source, window=1800, min_samples=2,
                             now_fn=lambda: 1000.0)
    ranking.p50_for("m")
    ranking.invalidate()
    ranking.p50_for("m")
    assert len(calls) == 2


def test_cache_is_bounded_by_model_count():
    """模型名来自请求：缓存必须有界，超了整表丢弃而不是无界增长。"""
    source, _ = _fake({})
    ranking = LatencyRanking(source, window=1800, min_samples=1,
                             now_fn=lambda: 1000.0)
    for index in range(LATENCY_MAX_MODELS):
        ranking.p50_for(f"m{index}")
    assert len(ranking._cache) == LATENCY_MAX_MODELS
    ranking.p50_for("overflow")
    assert list(ranking._cache) == ["overflow"]


def test_latency_rows_reads_only_successful_rows_of_that_model(tmp_path):
    """聚合只读 usage_events 已有列：成功 + 有 latency + 指定模型。"""
    db = Database(str(tmp_path / "latency.db"))
    db.connect().executescript(
        "CREATE TABLE usage_events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, "
        "username TEXT NOT NULL, provider TEXT NOT NULL, credential_id TEXT, "
        "model TEXT NOT NULL, ok INTEGER NOT NULL, latency_ms INTEGER);")
    insert = ("INSERT INTO usage_events (id, ts, username, provider, credential_id,"
              " model, ok, latency_ms) VALUES (?,?,?,?,?,?,?,?)")
    db.connect().execute(insert, ("1", 1000, "u", "p", "a", "m", 1, 120))
    db.connect().execute(insert, ("2", 1000, "u", "p", "a", "m", 0, 9999))
    db.connect().execute(insert, ("3", 1000, "u", "p", "a", "m", 1, None))
    db.connect().execute(insert, ("4", 1000, "u", "p", "a", "other", 1, 5))
    db.connect().execute(insert, ("5", 1000, "u", "p", None, "m", 1, 7))
    db.connect().execute(insert, ("6", 1, "u", "p", "a", "m", 1, 8))
    assert latency_rows(db, 1000, "m") == [("a", 120)]


def test_latency_ranking_with_real_repository(tmp_path):
    db = Database(str(tmp_path / "latency2.db"))
    db.connect().executescript(
        "CREATE TABLE usage_events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, "
        "username TEXT NOT NULL, provider TEXT NOT NULL, credential_id TEXT, "
        "model TEXT NOT NULL, ok INTEGER NOT NULL, latency_ms INTEGER);")
    insert = ("INSERT INTO usage_events (id, ts, username, provider, credential_id,"
              " model, ok, latency_ms) VALUES (?,?,?,?,?,?,?,?)")
    for index, value in enumerate([100, 200, 300]):
        db.connect().execute(insert, (str(index), 1000, "u", "p", "a", "m", 1, value))
    ranking = LatencyRanking(lambda since, model: latency_rows(db, since, model),
                             window=1800, min_samples=3, now_fn=lambda: 1000.0)
    assert ranking.p50_for("m") == {"a": 200.0}


@pytest.mark.parametrize("bad", [None, ""])
def test_p50_for_tolerates_missing_credential_ids(bad):
    source, _ = _fake({"m": [(bad, 10), ("a", 10), ("a", 20), ("a", 30)]})
    ranks = LatencyRanking(source, window=1800, min_samples=3,
                           now_fn=lambda: 1000.0).p50_for("m")
    assert ranks == {"a": 20.0}


# --------------------------------------------------- executor 注入（开关热更）


class _FakeLatency:
    """假聚合层：按模型给出 p50 表，并记录被查的模型名。"""

    def __init__(self, ranks):
        self.ranks = ranks
        self.asked: list[str] = []

    def p50_for(self, model):
        self.asked.append(model)
        return self.ranks


def _executor(latency, enabled=True):
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    return Executor(ExecutorDeps(
        providers={}, credentials=object(), scheduler=Scheduler(),
        default_model="m", latency=latency, latency_enabled=enabled))


def test_executor_latency_ranks_none_when_unassembled():
    assert _executor(None)._latency_ranks("m") is None


def test_executor_latency_ranks_delegates_with_normalized_model():
    fake = _FakeLatency({"m": 120.0})
    assert _executor(fake)._latency_ranks("m") == {"m": 120.0}
    assert fake.asked == ["m"]


def test_executor_latency_ranks_disabled_skips_aggregation():
    """开关关闭时连聚合层都不查（选号热路径零额外开销）。"""
    fake = _FakeLatency({"m": 120.0})
    assert _executor(fake, enabled=False)._latency_ranks("m") is None
    assert fake.asked == []


def test_executor_latency_switch_hot_reloads():
    """开关走零参 callable：翻转后下一个请求即生效（无需重启）。"""
    fake = _FakeLatency({"m": 120.0})
    state = {"on": False}
    executor = _executor(fake, enabled=lambda: state["on"])
    assert executor._latency_ranks("m") is None
    assert fake.asked == []
    state["on"] = True
    assert executor._latency_ranks("m") == {"m": 120.0}
    assert fake.asked == ["m"]
