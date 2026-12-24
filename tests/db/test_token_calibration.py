"""按 (渠道, 模型) 的 token 估算校准（issue #331）。"""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import contextmanager

import pytest

from src.db.token_calibration import (
    MAX_FACTOR,
    MIN_FACTOR,
    MIN_SAMPLES,
    TokenCalibrationRepository,
)


def _record(db, *, provider="trae", model="glm-5.2", real=100, estimate=50,
            ok=True, now=None):
    """直接写一行明细（绕过 StatsCollector 的成本/归一，只测校准口径）。"""
    ts = int(now if now is not None else time.time())
    db.connect().execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, "
        "input_tokens, input_tokens_estimate) VALUES (?,?,?,?,?,?,?,?)",
        (f"evt_{time.time_ns()}_{real}_{estimate}", ts, "u", provider, model,
         int(ok), real, estimate))
    db.connect().commit()


def test_factor_falls_back_to_one_without_samples(db):
    repo = TokenCalibrationRepository(db)
    assert repo.factor("trae", "glm-5.2") == 1.0


def test_factor_uses_median_and_normalizes_model_key(db):
    now = int(time.time())
    # 同一归一键的多种写法（大小写 / free 尾缀）合并后取中位数
    for _ in range(MIN_SAMPLES - 1):
        _record(db, model="glm-5.2", real=100, estimate=50, now=now)   # 2.0
    # 离群值：一条 10 倍比值不能把中位数带飞
    _record(db, model="GLM-5.2-free", real=1000, estimate=100, now=now)
    repo = TokenCalibrationRepository(db)
    assert repo.factor("trae", "glm-5.2") == pytest.approx(2.0)


def test_factor_clamps_to_range(db):
    now = int(time.time())
    for _ in range(MIN_SAMPLES):
        _record(db, real=10, estimate=100, now=now)        # 0.1 → 钳到 0.8
    assert TokenCalibrationRepository(db).factor("trae", "glm-5.2") == MIN_FACTOR

    db.connect().execute("DELETE FROM usage_events")
    for _ in range(MIN_SAMPLES):
        _record(db, provider="codebuddy", model="glm-5.2", real=500,
                estimate=100, now=now)                     # 5.0 → 钳到 2.0
    assert TokenCalibrationRepository(db).factor(
        "codebuddy", "glm-5.2") == MAX_FACTOR


def test_factor_filters_window_failed_and_zero_rows(db):
    now = int(time.time())
    old = now - TokenCalibrationRepository(db)._window - 60   # noqa: SLF001
    for _ in range(MIN_SAMPLES):
        _record(db, real=100, estimate=50, now=old)              # 窗口外
        _record(db, real=100, estimate=50, ok=False, now=now)    # 失败行
        _record(db, real=0, estimate=50, now=now)                # 真实 token 为 0
        _record(db, real=100, estimate=0, now=now)               # 估算为 0
    assert TokenCalibrationRepository(db).factor("trae", "glm-5.2") == 1.0


def test_factor_shares_snapshot_per_provider_and_ttl(db):
    clock = [1000.0]
    repo = TokenCalibrationRepository(db, now_fn=lambda: clock[0])
    now = int(time.time())
    for _ in range(MIN_SAMPLES):
        _record(db, model="glm-5.2", real=100, estimate=50, now=now)
    assert repo.factor("trae", "glm-5.2") == pytest.approx(2.0)
    # TTL 内新增样本看不到；过期后重查；invalidate 立即失效
    for _ in range(MIN_SAMPLES + 1):
        _record(db, model="glm-5.2", real=100, estimate=100, now=now - 1)
    assert repo.factor("trae", "glm-5.2") == pytest.approx(2.0)
    clock[0] += repo._ttl                                   # noqa: SLF001
    assert repo.factor("trae", "glm-5.2") == pytest.approx(1.0)
    repo.invalidate("trae")
    assert repo.factor("trae", "glm-5.2") == pytest.approx(1.0)
    repo.invalidate()                                       # 清全部
    assert repo.factor("trae", "glm-5.2") == pytest.approx(1.0)


def test_factor_returns_one_on_query_error(db, monkeypatch):
    repo = TokenCalibrationRepository(db)

    def boom(_provider):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repo, "_query", boom)
    assert repo.factor("trae", "m") == 1.0


def test_factor_returns_one_for_non_finite_or_non_positive_repo_value(db, monkeypatch):
    """取值器返回脏值（NaN / 0 / 负数）一律回退 1.0，不把预算打飞。"""
    repo = TokenCalibrationRepository(db)
    monkeypatch.setattr(repo, "_query", lambda _p: {
        ("trae", "nan"): float("nan"),
        ("trae", "zero"): 0.0,
        ("trae", "neg"): -1.0,
        ("trae", "inf"): math.inf})
    for model in ("nan", "zero", "neg", "inf"):
        assert repo.factor("trae", model) == 1.0


class _RecordingPool:
    """记录借出次数的只读池替身，连接直接复用测试库。"""

    def __init__(self, conn):
        self._conn = conn
        self.calls = 0

    @contextmanager
    def connection(self):
        self.calls += 1
        yield self._conn


def test_query_uses_injected_read_pool_not_main_connection(db, monkeypatch):
    """注入只读池后 _query() 只走池连接，不碰主写连接（COD-330）。"""
    now = int(time.time())
    for _ in range(MIN_SAMPLES):
        _record(db, model="glm-5.2", real=100, estimate=50, now=now)
    pool = _RecordingPool(db.connect())
    repo = TokenCalibrationRepository(db, read_pool=pool)

    def boom():
        raise AssertionError("主写连接不应被读取路径使用")

    monkeypatch.setattr(db, "connect", boom)
    assert repo.factor("trae", "glm-5.2") == pytest.approx(2.0)
    assert pool.calls == 1
