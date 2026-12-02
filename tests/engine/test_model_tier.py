"""分档规则解析与请求特征判定（纯函数）。"""

from __future__ import annotations

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.model_tier import (
    TierRule,
    TierRuleError,
    estimate_prompt_tokens,
    match_tier,
    parse_tier_rules,
)


def _request(model: str = "glm-5.2", **extra):
    body = {"messages": [{"role": "user", "content": "hi"}], "model": model}
    body.update(extra)
    return parse_chat_request(body)


def test_parse_tier_rules_all_tiers():
    rules = parse_tier_rules(
        "background:512=cheap; think=reasoner; long_context:64000=big@trae")
    assert rules["background"] == TierRule("background", "cheap", max_tokens=512)
    assert rules["think"] == TierRule("think", "reasoner")
    assert rules["long_context"] == TierRule("long_context", "big@trae",
                                             min_prompt_tokens=64000)


def test_parse_tier_rules_empty_means_disabled():
    assert parse_tier_rules("") == {}
    assert parse_tier_rules("   ") == {}
    assert parse_tier_rules(None) == {}


def test_parse_tier_rules_duplicate_tier_last_wins():
    rules = parse_tier_rules("think=a;think=b")
    assert rules["think"].model == "b"


def test_parse_tier_rules_lenient_skips_bad_segments():
    """读路径宽容：坏段跳过，不影响别的合法档位（与 fallback 组同方针）。"""
    rules = parse_tier_rules("broken;unknown=model;think;=x;think=ok")
    assert set(rules) == {"think"}
    assert rules["think"].model == "ok"


@pytest.mark.parametrize("raw,message", [
    ("think", "缺少 `=`"),
    ("unknown=model", "未知档位"),
    ("background=cheap", "max_tokens"),
    ("background:0=cheap", "大于 0"),
    ("background:abc=cheap", "正整数"),
    ("long_context=big", "prompt token 下限"),
    ("think:8=reasoner", "不接受参数"),
    ("think=", "缺少目标模型"),
])
def test_parse_tier_rules_strict_rejects(raw, message):
    """写入路径严格：非法配置明确报错，而不是静默不生效。"""
    with pytest.raises(TierRuleError) as caught:
        parse_tier_rules(raw, strict=True)
    assert message in str(caught.value)


def test_background_matches_small_max_tokens():
    rules = parse_tier_rules("background:512=cheap")
    assert match_tier(_request(max_tokens=256), rules).model == "cheap"
    assert match_tier(_request(max_tokens=512), rules).model == "cheap"


class _Stub:
    """只有 raw / messages 的请求替身：`match_tier` 是纯函数，用它可以构造
    入站校验挡掉的畸形 `max_tokens`（0 / 字符串 / bool），验证判定仍不误命中。"""

    def __init__(self, raw, messages=None):
        self.raw = raw
        self.messages = messages if messages is not None else []


def test_background_ignores_main_reasoning_request():
    """主推理请求（无 max_tokens / 大 max_tokens）不受影响。"""
    rules = parse_tier_rules("background:512=cheap")
    assert match_tier(_request(), rules) is None
    assert match_tier(_request(max_tokens=4096), rules) is None


def test_background_ignores_malformed_max_tokens():
    """畸形 max_tokens（0 / 字符串 / bool）不命中：分档不猜客户端意图。"""
    rules = parse_tier_rules("background:512=cheap")
    assert match_tier(_Stub({"max_tokens": 0}), rules) is None
    assert match_tier(_Stub({"max_tokens": "512"}), rules) is None
    assert match_tier(_Stub({"max_tokens": True}), rules) is None


def test_think_matches_explicit_effort_or_thinking_budget():
    rules = parse_tier_rules("think=reasoner")
    assert match_tier(_request(reasoning_effort="high"), rules).model == "reasoner"
    assert match_tier(_request(thinking={"budget_tokens": 2048}), rules).model == "reasoner"
    assert match_tier(_request(thinking={"type": "enabled"}), rules).model == "reasoner"
    assert match_tier(_request(thinking={"type": "adaptive"}), rules).model == "reasoner"


def test_think_ignores_absent_or_disabled_thinking():
    rules = parse_tier_rules("think=reasoner")
    assert match_tier(_request(), rules) is None
    assert match_tier(_request(reasoning_effort="none"), rules) is None
    assert match_tier(_request(reasoning_effort="  "), rules) is None
    assert match_tier(_request(thinking={"type": "disabled"}), rules) is None
    assert match_tier(_request(thinking={"budget_tokens": 0}), rules) is None
    assert match_tier(_request(thinking="enabled"), rules) is None


def test_long_context_matches_estimated_prompt_tokens():
    rules = parse_tier_rules("long_context:100=big")
    small = _request()
    assert match_tier(small, rules) is None
    big = parse_chat_request({"model": "glm-5.2", "messages": [
        {"role": "user", "content": "x" * 800}]})
    assert match_tier(big, rules).model == "big"


def test_long_context_counts_block_content():
    """块列表里的 text 与其它块都参与估算，字符串 content 直接计入。"""
    assert estimate_prompt_tokens([{"content": "abcd"}]) == pytest.approx(1.0)
    assert estimate_prompt_tokens([{"content": [
        {"type": "text", "text": "abcd"}, "ef", {"type": "image_url", "url": "u"},
        42]}]) > 1
    assert estimate_prompt_tokens([{"content": None}, {"content": 42}]) == 0


def test_background_wins_over_think():
    """两个档位同时命中时按固定顺序：background 优先（最便宜、特征最确定）。"""
    rules = parse_tier_rules("background:512=cheap;think=reasoner")
    request = _request(max_tokens=100, reasoning_effort="high")
    assert match_tier(request, rules).model == "cheap"


def test_no_rules_never_matches():
    assert match_tier(_request(max_tokens=8, reasoning_effort="high"), {}) is None
