"""成本档聚合（`engine/cost.py`）：窗口、样本阈值、缓存与容错。"""

from __future__ import annotations

import pytest

from src.db.conn import Database
from src.engine.cost import (
    COST_MAX_MODELS,
    COST_MIN_SAMPLES,
    COST_SNAPSHOT_TTL_SECONDS,
    COST_WINDOW_SECONDS,
    CostRanking,
    cost_rows,
)


def _fake(rows_by_model):
    calls: list[tuple[int, str]] = []

    def source(since, model):
        calls.append((since, model))
        return rows_by_model.get(model, [])

    return source, calls


def test_cost_constants_are_independent_literals():
    """成本档默认值自家定义，不再跟延迟档绑在一起。"""
    assert (COST_WINDOW_SECONDS, COST_MIN_SAMPLES,
            COST_SNAPSHOT_TTL_SECONDS, COST_MAX_MODELS) == (1800, 5, 30.0, 64)


def test_cost_ranking_ignores_latency_constants(monkeypatch):
    """解耦回归：篡改延迟档常量后，成本档窗口 / 阈值 / TTL 行为不变。"""
    import src.engine.latency as latency

    monkeypatch.setattr(latency, "LATENCY_WINDOW_SECONDS", 1)
    monkeypatch.setattr(latency, "LATENCY_MIN_SAMPLES", 99)
    monkeypatch.setattr(latency, "LATENCY_SNAPSHOT_TTL_SECONDS", 0.0)
    monkeypatch.setattr(latency, "LATENCY_MAX_MODELS", 1)

    clock = [10_000.0]
    source, calls = _fake({"m": [("a", 0.001, 100), ("a", 0.001, 100),
                                  ("a", 0.001, 100), ("a", 0.001, 100),
                                  ("a", 0.001, 100)]})
    ranking = CostRanking(source, now_fn=lambda: clock[0])
    assert ranking.unit_cost_for("m") == {"a": pytest.approx(0.00001)}
    assert calls == [(10_000 - COST_WINDOW_SECONDS, "m")]   # 默认窗口未受影响
    ranking.unit_cost_for("m")
    assert len(calls) == 1                                   # 默认 TTL 30s 仍生效
    assert CostRanking.max_models == COST_MAX_MODELS          # 默认上界仍是 64

    # 默认样本阈值仍是 5：只有 4 条样本的凭证算无数据
    short, _ = _fake({"m": [("a", 0.001, 100)] * 4})
    assert CostRanking(short, now_fn=lambda: 10_000.0).unit_cost_for("m") == {}


def test_unit_cost_is_total_cost_over_total_tokens_with_min_samples():
    """单位价 = Σcost / Σ(input+output)，低于样本阈值的凭证视为无数据。"""
    source, _ = _fake({"m": [("a", 0.002, 100), ("a", 0.003, 100),
                             ("a", 0.004, 200),
                             ("b", 0.001, 100), ("b", 0.001, 100)]})
    ranks = CostRanking(source, window=1800, min_samples=3,
                        now_fn=lambda: 10_000.0).unit_cost_for("m")
    assert ranks == {"a": pytest.approx(0.0000225)}      # 0.009 / 400
    # b 只有 2 条样本 → 视为无数据


def test_unit_cost_skips_empty_credential_none_cost_and_zero_tokens():
    source, _ = _fake({"m": [("", 0.1, 100), ("a", None, 100),
                             ("a", 0.5, 0), ("a", 0.002, 100), ("a", 0.002, 100)]})
    ranks = CostRanking(source, window=1800, min_samples=1,
                        now_fn=lambda: 10_000.0).unit_cost_for("m")
    assert ranks == {"a": pytest.approx(0.00002)}        # 0 token 那条被丢掉，不造出免费单价


def test_unit_cost_treats_none_tokens_as_zero():
    """分母缺失按 0 记（`or 0`），该样本不参与聚合而不是冒充 0 token。"""
    source, _ = _fake({"m": [("a", 0.001, None), ("a", 0.002, 100)]})
    ranks = CostRanking(source, window=1800, min_samples=1,
                        now_fn=lambda: 10_000.0).unit_cost_for("m")
    assert ranks == {"a": pytest.approx(0.00002)}


def test_unit_cost_window_zero_and_negative_clamped():
    source, calls = _fake({})
    CostRanking(source, window=0, min_samples=5,
                now_fn=lambda: 10_000.0).unit_cost_for("m")
    CostRanking(source, window=lambda: -100, min_samples=1,
                now_fn=lambda: 10_000.0).unit_cost_for("m")
    assert calls == [(10_000, "m"), (10_000, "m")]


def test_unit_cost_min_samples_floor_is_one():
    source, _ = _fake({"m": [("a", 0.001, 100)]})
    ranks = CostRanking(source, window=1800, min_samples=0,
                        now_fn=lambda: 10_000.0).unit_cost_for("m")
    assert ranks == {"a": pytest.approx(0.00001)}


def test_cache_reuses_within_ttl_and_refreshes_after():
    clock = [1000.0]
    source, calls = _fake({"m": [("a", 0.001, 100), ("a", 0.001, 100)]})
    ranking = CostRanking(source, window=1800, min_samples=2, ttl=30.0,
                          now_fn=lambda: clock[0])
    assert ranking.unit_cost_for("m") == {"a": pytest.approx(0.00001)}
    assert ranking.unit_cost_for("m") == {"a": pytest.approx(0.00001)}
    assert len(calls) == 1                       # TTL 内复用
    clock[0] += 31.0
    ranking.unit_cost_for("m")
    assert len(calls) == 2                       # 过期重算


def test_invalidate_drops_cache():
    source, calls = _fake({"m": [("a", 0.001, 100)]})
    ranking = CostRanking(source, window=1800, min_samples=1,
                          now_fn=lambda: 1000.0)
    ranking.unit_cost_for("m")
    ranking.invalidate()
    ranking.unit_cost_for("m")
    assert len(calls) == 2


def test_cache_is_bounded_by_model_count():
    """模型名来自请求：缓存必须有界，超了整表丢弃而不是无界增长。"""
    source, _ = _fake({})
    ranking = CostRanking(source, window=1800, min_samples=1,
                          now_fn=lambda: 1000.0)
    for index in range(COST_MAX_MODELS):
        ranking.unit_cost_for(f"m{index}")
    assert len(ranking._cache) == COST_MAX_MODELS      # noqa: SLF001
    ranking.unit_cost_for("overflow")
    assert list(ranking._cache) == ["overflow"]        # noqa: SLF001


def test_cost_rows_reads_only_successful_priced_rows_of_that_model(tmp_path):
    """聚合只读 usage_events 已有列：成功 + 有成本 + 指定模型。"""
    db = Database(str(tmp_path / "cost.db"))
    db.connect().executescript(
        "CREATE TABLE usage_events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, "
        "username TEXT NOT NULL, provider TEXT NOT NULL, credential_id TEXT, "
        "model TEXT NOT NULL, ok INTEGER NOT NULL, cost_usd REAL, "
        "input_tokens INTEGER, output_tokens INTEGER);")
    insert = ("INSERT INTO usage_events (id, ts, username, provider, credential_id,"
              " model, ok, cost_usd, input_tokens, output_tokens)"
              " VALUES (?,?,?,?,?,?,?,?,?,?)")
    db.connect().execute(insert, ("1", 1000, "u", "p", "a", "m", 1, 0.01, 100, 50))
    db.connect().execute(insert, ("2", 1000, "u", "p", "a", "m", 0, 0.02, 100, 50))
    db.connect().execute(insert, ("3", 1000, "u", "p", "a", "m", 1, None, 100, 50))
    db.connect().execute(insert, ("4", 1000, "u", "p", "a", "other", 1, 0.03, 1, 1))
    db.connect().execute(insert, ("5", 1000, "u", "p", None, "m", 1, 0.04, 1, 1))
    db.connect().execute(insert, ("6", 1, "u", "p", "a", "m", 1, 0.05, 1, 1))
    assert cost_rows(db, 1000, "m") == [("a", 0.01, 150)]
    # token 未上报（NULL）按 0 计，交给聚合层剔除
    db.connect().execute(insert, ("7", 1000, "u", "p", "a", "m", 1, 0.06, None, None))
    assert cost_rows(db, 1000, "m")[-1] == ("a", 0.06, 0)


def test_cost_ranking_with_real_repository(tmp_path):
    db = Database(str(tmp_path / "cost2.db"))
    db.connect().executescript(
        "CREATE TABLE usage_events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, "
        "username TEXT NOT NULL, provider TEXT NOT NULL, credential_id TEXT, "
        "model TEXT NOT NULL, ok INTEGER NOT NULL, cost_usd REAL, "
        "input_tokens INTEGER, output_tokens INTEGER);")
    insert = ("INSERT INTO usage_events (id, ts, username, provider, credential_id,"
              " model, ok, cost_usd, input_tokens, output_tokens)"
              " VALUES (?,?,?,?,?,?,?,?,?,?)")
    for index in range(3):
        db.connect().execute(
            insert, (str(index), 1000, "u", "p", "a", "m", 1, 0.01, 100, 100))
    ranking = CostRanking(lambda since, model: cost_rows(db, since, model),
                          window=1800, min_samples=3, now_fn=lambda: 1000.0)
    assert ranking.unit_cost_for("m") == {"a": pytest.approx(0.00005)}


@pytest.mark.parametrize("bad", [None, ""])
def test_unit_cost_tolerates_missing_credential_ids(bad):
    source, _ = _fake({"m": [(bad, 0.1, 100), ("a", 0.001, 100)]})
    ranks = CostRanking(source, window=1800, min_samples=1,
                        now_fn=lambda: 1000.0).unit_cost_for("m")
    assert ranks == {"a": pytest.approx(0.00001)}


# --------------------------------------------------- executor 注入（开关热更）


class _FakeCost:
    """假聚合层：按模型给出单位价表，并记录被查的模型名。"""

    def __init__(self, ranks):
        self.ranks = ranks
        self.asked: list[str] = []

    def unit_cost_for(self, model):
        self.asked.append(model)
        return self.ranks


def _executor(cost, enabled=True):
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    return Executor(ExecutorDeps(
        providers={}, credentials=object(), scheduler=Scheduler(),
        default_model="m", cost=cost, cost_enabled=enabled))


def test_executor_cost_ranks_none_when_unassembled():
    assert _executor(None)._cost_ranks("m") is None


def test_executor_cost_ranks_delegates_with_normalized_model():
    fake = _FakeCost({"m": 0.001})
    assert _executor(fake)._cost_ranks("m") == {"m": 0.001}
    assert fake.asked == ["m"]


def test_executor_cost_ranks_disabled_skips_aggregation():
    """开关关闭时连聚合层都不查（选号热路径零额外开销）。"""
    fake = _FakeCost({"m": 0.001})
    assert _executor(fake, enabled=False)._cost_ranks("m") is None
    assert fake.asked == []


def test_executor_cost_switch_hot_reloads():
    """开关走零参 callable：翻转后下一个请求即生效（无需重启）。"""
    fake = _FakeCost({"m": 0.001})
    state = {"on": False}
    executor = _executor(fake, enabled=lambda: state["on"])
    assert executor._cost_ranks("m") is None
    assert fake.asked == []
    state["on"] = True
    assert executor._cost_ranks("m") == {"m": 0.001}
    assert fake.asked == ["m"]
