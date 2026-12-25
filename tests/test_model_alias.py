"""自定义模型别名（`MODEL_ALIASES`）的宽容解析。

格式 `对外名=模型@渠道;对外名2=模型`：坏段忽略并记 warning，一条笔误不能
让整个网关起不来，也不能因此丢掉其它合法段。撞车 / 目标不存在属注入期错误
（要等模型目录到齐才判定），见 `tests/api/test_models_alias.py`。
"""

from __future__ import annotations

import logging

from src.model_alias import ModelAlias, parse_model_aliases


def test_empty_config_yields_no_aliases():
    assert parse_model_aliases("") == {}
    assert parse_model_aliases("   ") == {}
    # 只有分隔符的退化输入同样不产生条目
    assert parse_model_aliases("; ;") == {}


def test_parses_alias_without_provider():
    parsed = parse_model_aliases("team-fast=glm-5.2")
    assert parsed == {"team-fast": ModelAlias(name="team-fast", model="glm-5.2")}


def test_parses_alias_with_known_provider_and_trims_whitespace():
    parsed = parse_model_aliases("  fast = kimi-k3 @ TRAE ")
    assert parsed["fast"] == ModelAlias(name="fast", model="kimi-k3", provider="trae")


def test_multiple_segments_keep_configuration_order():
    parsed = parse_model_aliases("a=glm-5.2;b=kimi-k3@qoder;c=longcat-2.5-preview")
    assert list(parsed) == ["a", "b", "c"]
    assert parsed["b"].provider == "qoder"
    assert parsed["c"].provider is None


def test_duplicate_alias_name_last_wins():
    """重复对外名后者覆盖前者（与 `parse_fallback_groups` 的重复组名同口径）。"""
    parsed = parse_model_aliases("fast=glm-5.2;fast=kimi-k3")
    assert parsed == {"fast": ModelAlias(name="fast", model="kimi-k3")}


def test_unknown_provider_segment_is_skipped_with_warning(caplog):
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("bad=kimi-k3@nope;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("未知" in record.getMessage() for record in caplog.records)


def test_provider_is_case_insensitive():
    assert parse_model_aliases("fast=kimi-k3@CodeBuddy")["fast"].provider == "codebuddy"


def test_empty_provider_after_at_is_skipped(caplog):
    """`model@`（渠道为空）是坏段——不能当成「不钉渠道」静默放行。"""
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("bad=kimi-k3@;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("未知" in record.getMessage() for record in caplog.records)


def test_missing_equals_segment_is_skipped_with_warning(caplog):
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("just-a-name;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("缺少 `=`" in record.getMessage() for record in caplog.records)


def test_empty_alias_name_is_skipped(caplog):
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("=glm-5.2;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("对外名为空" in record.getMessage() for record in caplog.records)


def test_empty_target_is_skipped_with_warning(caplog):
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("fast=   ;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("目标模型为空" in record.getMessage() for record in caplog.records)


def test_empty_model_before_at_is_skipped(caplog):
    """`@trae`（模型为空）同样是坏段：没有可路由的目标。"""
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_aliases("bad=@trae;good=glm-5.2")
    assert list(parsed) == ["good"]
    assert any("未知" in record.getMessage() for record in caplog.records)


def test_model_name_may_contain_at_when_provider_is_known():
    """`rpartition("@")` 语义：最后一个 `@` 才是渠道分隔符。"""
    parsed = parse_model_aliases("odd=weird@name@trae")
    assert parsed["odd"] == ModelAlias(name="odd", model="weird@name", provider="trae")


# ------------------------------------------- 黑名单匹配（model_matched）


def test_model_matched_empty_patterns_never_matches():
    """黑名单语义：空列表 = 一条都不命中（与白名单 `model_allowed` 相反）。"""
    from src.auth.access import model_matched

    assert model_matched("glm-5", "") is False
    assert model_matched("glm-5", None) is False
    assert model_matched("glm-5", "  ,  ") is False


def test_model_matched_globs_case_insensitive_and_variants():
    from src.auth.access import model_matched

    assert model_matched("glm-5.3", "GLM-*") is True
    assert model_matched("glm-4.6", "glm-5.3") is False
    # 分隔符变体：kimi-k3.1-pro 与 kimi-k3-1-pro 视为同一模型
    assert model_matched("kimi-k3-1-pro", "kimi-k3.1-pro") is True
    # `@渠道` 后缀不参与匹配
    assert model_matched("glm-5.3@trae", "glm-5.3") is True


def test_model_matched_uses_default_model_when_omitted():
    from src.auth.access import model_matched

    assert model_matched("", "glm-5", default_model="glm-5") is True
    assert model_matched("auto", "glm-5", default_model="glm-5") is True


def test_model_matched_fails_open_when_model_unknown():
    """无法归因（请求省略且默认模型也是 auto/空）→ 黑名单不摘号。

    与白名单 fail closed 方向相反：白名单是安全边界，黑名单是「省一次必失败
    的请求」，摘错号会直接减少可用容量。
    """
    from src.auth.access import model_matched

    assert model_matched("", "*", default_model="") is False
    assert model_matched("auto", "*", default_model="auto") is False


# ------------------------------------------- re: 正则 scope（model_matched）


def test_model_matched_regex_fullmatch():
    """`re:` 条目按整串正则匹配，默认区分大小写。"""
    from src.auth.access import model_matched

    assert model_matched("gpt-4o", r"re:^gpt-4(o|1)$") is True
    assert model_matched("gpt-41", r"re:^gpt-4(o|1)$") is True
    assert model_matched("gpt-4-turbo", r"re:^gpt-4(o|1)$") is False
    assert model_matched("gpt-4o", r"re:gpt-4") is False      # 整串，非前缀
    assert model_matched("GPT-4o", r"re:^gpt-4o$") is False    # 区分大小写
    assert model_matched("GPT-4o", r"re:(?i)^gpt-4o$") is True
    assert model_matched("gpt-4o@trae", r"re:^gpt-4o$") is True  # `@渠道` 剥离


def test_model_matched_regex_invalid_pattern_is_ignored(caplog):
    """非法正则按不命中处理并记 warning，不抛异常。"""
    import logging

    from src.auth.access import model_matched

    with caplog.at_level(logging.WARNING):
        assert model_matched("gpt-4o", "re:[") is False
    assert any("非法正则" in record.getMessage() for record in caplog.records)


def test_model_matched_only_regex_not_matching_returns_false():
    """只有 re: 条目且未命中：不落入 glob 空列表路径。"""
    from src.auth.access import model_matched

    assert model_matched("glm-5", r"re:^gpt-4o$") is False


def test_model_matched_mixed_regex_and_glob_order_independent():
    """re: 与 glob 混排、顺序不同时判定一致。"""
    from src.auth.access import model_matched

    first = "re:^gpt-4(o|1)$, glm-*"
    second = "glm-*,re:^gpt-4(o|1)$"
    for patterns in (first, second):
        assert model_matched("gpt-4o", patterns) is True
        assert model_matched("glm-5.3", patterns) is True
        assert model_matched("kimi-k3", patterns) is False
