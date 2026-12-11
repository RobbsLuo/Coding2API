"""共用缓存骨架（`engine/window_ranks.py`）：TTL 复用/过期、有界丢表、live 取参。"""

from __future__ import annotations

from collections.abc import Iterable

from src.engine.window_ranks import WindowRanking


class _SumRanking(WindowRanking):
    """测试替身：把每行折算成 1，按凭证累加（覆盖基类全部缓存逻辑）。"""

    max_models = 2

    def __init__(self, source, **kwargs):
        kwargs.setdefault("window", 1800)
        kwargs.setdefault("min_samples", 1)
        kwargs.setdefault("ttl", 30.0)
        super().__init__(source, **kwargs)

    def aggregate(self, rows: Iterable[object], min_samples: int) -> dict[str, float]:
        counts: dict[str, int] = {}
        for credential_id in rows:
            counts[credential_id] = counts.get(credential_id, 0) + 1
        return {key: float(value) for key, value in counts.items()
                if value >= min_samples}


def _fake(rows_by_model):
    calls: list[tuple[int, str]] = []

    def source(since, model):
        calls.append((since, model))
        return rows_by_model.get(model, [])

    return source, calls


def test_ranks_for_reuses_within_ttl_and_recomputes_after_expiry():
    clock = [1000.0]
    source, calls = _fake({"m": ["a", "a"]})
    ranking = _SumRanking(source, now_fn=lambda: clock[0])
    assert ranking.ranks_for("m") == {"a": 2.0}
    assert ranking.ranks_for("m") == {"a": 2.0}      # TTL 内复用，不再查源
    assert len(calls) == 1
    clock[0] += 31.0
    assert ranking.ranks_for("m") == {"a": 2.0}      # 过期重算
    assert len(calls) == 2


def test_invalidate_drops_cache():
    source, calls = _fake({"m": ["a"]})
    ranking = _SumRanking(source, now_fn=lambda: 1000.0)
    ranking.ranks_for("m")
    ranking.invalidate()
    ranking.ranks_for("m")
    assert len(calls) == 2


def test_cache_is_bounded_by_max_models():
    """模型名来自请求（数量不可信）：到上界整表丢，不在无界增长。"""
    source, _ = _fake({})
    ranking = _SumRanking(source, now_fn=lambda: 1000.0)
    ranking.ranks_for("m0")
    ranking.ranks_for("m1")
    assert list(ranking._cache) == ["m0", "m1"]       # noqa: SLF001
    ranking.ranks_for("m2")
    assert list(ranking._cache) == ["m2"]             # noqa: SLF001


def test_window_and_min_samples_accept_zero_arg_callables():
    """`window` / `min_samples` 热更：传零参 callable 时每次重算现取。"""
    clock = [10_000.0]
    source, calls = _fake({"m": ["a", "a"]})
    state = {"window": 600, "min_samples": 3}
    ranking = _SumRanking(source, window=lambda: state["window"],
                          min_samples=lambda: state["min_samples"],
                          now_fn=lambda: clock[0])
    assert ranking.ranks_for("m") == {}               # 2 条 < 阈值 3
    assert calls == [(9_400, "m")]
    state["window"] = 300
    state["min_samples"] = 1
    clock[0] += 31.0                                  # 跨过 TTL，强制重算
    assert ranking.ranks_for("m") == {"a": 2.0}       # 热更后现取新值
    assert calls[-1] == (int(clock[0]) - 300, "m")


def test_window_and_min_samples_clamped_to_sane_lower_bounds():
    """窗口负数钳到 now、样本阈值钳到 1，退化口径不崩。"""
    source, calls = _fake({"m": ["a"]})
    ranking = _SumRanking(source, window=lambda: -100, min_samples=0,
                          now_fn=lambda: 10_000.0)
    assert ranking.ranks_for("m") == {"a": 1.0}
    assert calls == [(10_000, "m")]
