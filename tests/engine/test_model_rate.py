"""按 (渠道, 模型) 的事前节流（`engine/model_rate.py`）。

三条不变量：
1. 配置为空 = 零行为变化（不建桶、不睡）。
2. 只「向上等待」：距上次请求不足间隔才睡，够了立即放行。
3. 解析宽容：坏段只丢自己，不连累同配置里的合法条目。
"""

from __future__ import annotations

import asyncio

import pytest

from src.engine.model_rate import (
    MAX_BUCKETS,
    ModelRateLimiter,
    interval_for,
    parse_model_intervals,
)


def test_parse_empty_and_blank():
    assert parse_model_intervals("") == ()
    assert parse_model_intervals("   ") == ()
    assert parse_model_intervals(None) == ()
    assert parse_model_intervals(123) == ()


def test_parse_provider_and_wildcard():
    parsed = parse_model_intervals("codebuddy:glm-*=6;*:kimi-k3=2")
    assert parsed == (("codebuddy", "glm-*", 6.0), ("*", "kimi-k3", 2.0))


def test_parse_bare_model_defaults_to_all_providers():
    assert parse_model_intervals("glm-5.3=3") == (("*", "glm-5.3", 3.0),)


def test_parse_tolerates_bad_segments():
    """空段 / 缺 `=` / 非数字 / 非正数 / 空模型 / 含方括号的 glob 都只丢自己。"""
    parsed = parse_model_intervals(
        " ; broken ; =x ; codebuddy:=5 ; m=0 ; m=-1 ; m=abc ; [a-z]=3 ; ok=1.5")
    assert parsed == (("*", "ok", 1.5),)


def test_interval_for_last_match_wins_and_is_case_insensitive():
    parsed = parse_model_intervals("codebuddy:GLM-*=6;codebuddy:glm-5.3=9")
    assert interval_for(parsed, "CodeBuddy", "glm-5.3") == 9.0
    assert interval_for(parsed, "codebuddy", "glm-4") == 6.0
    # 渠道不匹配 → 0（不跨渠道生效）
    assert interval_for(parsed, "trae", "glm-5.3") == 0.0


def test_interval_for_empty_rules_is_zero():
    assert interval_for((), "codebuddy", "glm-5") == 0.0


def test_wait_noop_when_unconfigured():
    """配置为空：一次都不睡，也不建桶。"""
    slept: list[float] = []
    limiter = ModelRateLimiter(lambda: "", sleep=_record(slept))
    asyncio.run(limiter.wait("codebuddy", "glm-5"))
    assert slept == []
    assert limiter._last == {}


def test_wait_sleeps_only_for_remaining_interval():
    """首次放行不睡；第二次补足差额；差额为负时立即放行。"""
    slept: list[float] = []
    clock = _Clock()
    limiter = ModelRateLimiter(lambda: "codebuddy:glm-*=6", sleep=_record(slept),
                               now=clock)

    async def run():
        await limiter.wait("codebuddy", "glm-5")     # 首次：无上次，不睡
        clock.advance(2.0)
        await limiter.wait("codebuddy", "glm-5")     # 距上次 2s，补 4s
        clock.advance(10.0)
        await limiter.wait("codebuddy", "glm-5")     # 已超间隔，不睡

    asyncio.run(run())
    assert slept == [4.0]


def test_wait_buckets_are_per_provider_and_model():
    """不同 (渠道, 模型) 各自独立，一个模型的限速不拖住别的模型。"""
    slept: list[float] = []
    clock = _Clock()
    limiter = ModelRateLimiter(lambda: "codebuddy:glm-*=6", sleep=_record(slept),
                               now=clock)

    async def run():
        await limiter.wait("codebuddy", "glm-5")
        await limiter.wait("codebuddy", "glm-4")     # 另一个模型：独立桶
        await limiter.wait("trae", "glm-5")          # 另一个渠道：规则不匹配

    asyncio.run(run())
    assert slept == []


def test_wait_evicts_oldest_bucket_beyond_cap():
    """桶数有上限：模型名来自客户端，不设上限等于允许无界内存增长。"""
    limiter = ModelRateLimiter(lambda: "*:*=1", sleep=_record([]), now=_Clock())

    async def run():
        for index in range(MAX_BUCKETS + 5):
            await limiter.wait("codebuddy", f"m{index}")

    asyncio.run(run())
    assert len(limiter._last) == MAX_BUCKETS
    # 最老的被淘汰，最新的还在
    assert ("codebuddy", "m0") not in limiter._last
    assert ("codebuddy", f"m{MAX_BUCKETS + 4}") in limiter._last


def test_wait_hot_reload_takes_effect_next_call():
    """规则取值器每次现读：改配置后下一次请求立即按新值算。"""
    slept: list[float] = []
    clock = _Clock()
    rules = {"text": ""}
    limiter = ModelRateLimiter(lambda: rules["text"], sleep=_record(slept), now=clock)

    async def run():
        await limiter.wait("codebuddy", "glm-5")     # 关：不睡、不建桶
        rules["text"] = "codebuddy:glm-5=6"
        clock.advance(0.5)
        await limiter.wait("codebuddy", "glm-5")     # 刚开：首次，不睡
        clock.advance(1.0)
        await limiter.wait("codebuddy", "glm-5")     # 补 5s

    asyncio.run(run())
    assert slept == [5.0]


def test_clear_resets_buckets():
    limiter = ModelRateLimiter(lambda: "*:*=1", sleep=_record([]), now=_Clock())

    async def run():
        await limiter.wait("codebuddy", "glm-5")

    asyncio.run(run())
    assert limiter._last
    limiter.clear()
    assert limiter._last == {}


def test_wait_uses_asyncio_sleep_by_default(monkeypatch):
    """未注入 sleep 时走 `asyncio.sleep`（生产路径）。"""
    calls: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        calls.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    clock = _Clock()
    limiter = ModelRateLimiter(lambda: "codebuddy:glm-5=6", now=clock)

    async def run():
        await limiter.wait("codebuddy", "glm-5")
        await limiter.wait("codebuddy", "glm-5")

    asyncio.run(run())
    assert calls == [6.0]


@pytest.mark.parametrize("raw", ["*=*=-1", "*=*=0"])
def test_non_positive_intervals_ignored(raw):
    assert parse_model_intervals(raw) == ()


class _Clock:
    """单调时钟替身：`wait()` 读它算剩余间隔，测试手动推进。"""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _record(sink: list[float]):
    async def sleep(seconds: float) -> None:
        sink.append(seconds)

    return sleep