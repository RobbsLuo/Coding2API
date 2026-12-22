"""出站指纹清洗规则表：解析 / 校验 / 三态合并 / 渠道策略（issue #327）。"""

from __future__ import annotations

import json

import pytest

from src.provider.codebuddy.sanitize import (
    BUILTIN_RULES,
    CHANNEL_MARKERS,
    IDENTITY_PATTERN,
    MAX_RULE_TEXT,
    MAX_RULES,
    STANDIN,
    SanitizePolicy,
    SanitizeRule,
    effective_rules,
    format_policy,
    parse_policy,
)


def _sources(rules) -> list[str]:
    return [rule.source for rule in rules]


# --------------------------------------------------------------- 内置规则表


def test_builtin_table_covers_markers_and_dsh_paragraphs():
    """内置表 = 5 条厂商指纹（replace）+ 6 强 / 2 弱 DSH 短语对（摘段）。"""
    replaces = [rule for rule in BUILTIN_RULES if rule.action == "replace"]
    strips = [rule for rule in BUILTIN_RULES if rule.action == "strip_paragraph"]
    assert [rule.source for rule in replaces] == list(CHANNEL_MARKERS)
    assert all(rule.target == STANDIN for rule in replaces)
    assert len(strips) == 8
    assert sum(1 for rule in strips if rule.strong) == 6
    # 摘段规则不接受 target（它们不做替换）
    assert all(rule.target is None for rule in strips)


def test_identity_pattern_is_case_and_separator_insensitive():
    """身份声明用正则（内置专属）：大小写 / 空格 / 连字符变体都要命中。"""
    assert IDENTITY_PATTERN.sub(STANDIN, "DeepSeek Harness") == STANDIN
    assert IDENTITY_PATTERN.sub(STANDIN, "deepseek-harness") == STANDIN
    assert IDENTITY_PATTERN.sub(STANDIN, "DEEPSEEK   HARNESS") == STANDIN


# ------------------------------------------------------------- parse_policy


def test_parse_policy_empty_inputs_mean_unconfigured():
    """空文本 / None / `{}` 都是「未配置」：不表态开关、无自定义规则。"""
    for raw in (None, "", "   ", "{}", {}):
        policy = parse_policy(raw)
        assert policy == SanitizePolicy(enabled=None, rules=())


def test_parse_policy_reads_enabled_and_rules():
    policy = parse_policy('{"enabled": false, "rules": [{"from": "a", "to": "b"}]}')
    assert policy.enabled is False
    assert policy.rules == (SanitizeRule(source="a", target="b"),)


def test_parse_policy_rejects_malformed_json_and_shapes():
    with pytest.raises(ValueError, match="不是合法 JSON"):
        parse_policy("{not json")
    with pytest.raises(ValueError, match="策略必须是 JSON 对象"):
        parse_policy("[1, 2]")
    with pytest.raises(ValueError, match="未知字段"):
        parse_policy({"enabld": True})
    with pytest.raises(ValueError, match="enabled 必须是布尔值"):
        parse_policy({"enabled": "yes"})
    with pytest.raises(ValueError, match="rules 必须是数组"):
        parse_policy({"rules": {"from": "a"}})


def test_parse_policy_caps_rule_count():
    rules = [{"from": f"指纹{i}", "to": ""} for i in range(MAX_RULES + 1)]
    with pytest.raises(ValueError, match=f"规则不能超过 {MAX_RULES} 条"):
        parse_policy({"rules": rules})


def test_parse_policy_accepts_exactly_max_rules():
    rules = [{"from": f"指纹{i}", "to": ""} for i in range(MAX_RULES)]
    assert len(parse_policy({"rules": rules}).rules) == MAX_RULES


def test_parse_rule_rejects_duplicate_and_empty_source():
    with pytest.raises(ValueError, match="from 重复"):
        parse_policy({"rules": [{"from": "a", "to": "b"},
                                {"from": "a", "to": "c"}]})
    with pytest.raises(ValueError, match="from 不能为空"):
        parse_policy({"rules": [{"from": "   "}]})
    with pytest.raises(ValueError, match="from 必须是字符串"):
        parse_policy({"rules": [{"from": 5}]})


def test_parse_rule_rejects_oversized_text():
    with pytest.raises(ValueError, match=f"不能超过 {MAX_RULE_TEXT} 字符"):
        parse_policy({"rules": [{"from": "a" * (MAX_RULE_TEXT + 1)}]})


def test_parse_rule_rejects_non_object_and_unknown_fields():
    with pytest.raises(ValueError, match="规则必须是对象"):
        parse_policy({"rules": ["a"]})
    with pytest.raises(ValueError, match="未知字段"):
        parse_policy({"rules": [{"from": "a", "too": "b"}]})


def test_parse_rule_defaults_to_standin_and_rejects_identity_rewrite():
    rule = parse_policy({"rules": [{"from": "指纹"}]}).rules[0]
    assert rule.target == STANDIN
    # to == from 会把内置改写抵消掉（看起来配了、实际原文透传）
    with pytest.raises(ValueError, match="to 不能与 from 相同"):
        parse_policy({"rules": [{"from": "a", "to": "a"}]})


def test_parse_rule_to_null_only_disables_builtin_rules():
    """`to: null` 的语义是「停用内置规则」；对自定义条目是空操作，必须拒。"""
    builtin = BUILTIN_RULES[0].source
    policy = parse_policy({"rules": [{"from": builtin, "to": None}]})
    assert policy.rules == (SanitizeRule(source=builtin, target=None),)
    with pytest.raises(ValueError, match="只能停用内置规则"):
        parse_policy({"rules": [{"from": "自定义指纹", "to": None}]})


def test_parse_rule_rejects_unknown_action():
    with pytest.raises(ValueError, match="action 只能是"):
        parse_policy({"rules": [{"from": "a", "action": "regex"}]})


def test_parse_strip_paragraph_rule_and_field_exclusivity():
    rule = parse_policy({"rules": [{
        "from": "use the read tool", "action": "strip_paragraph",
        "match": "not shell commands like cat", "strong": True}]}).rules[0]
    assert rule == SanitizeRule(source="use the read tool", target=None,
                                action="strip_paragraph",
                                match="not shell commands like cat", strong=True)
    with pytest.raises(ValueError, match="strip_paragraph 不接受 to"):
        parse_policy({"rules": [{"from": "a", "action": "strip_paragraph",
                                 "to": "b"}]})
    with pytest.raises(ValueError, match="strong 必须是布尔值"):
        parse_policy({"rules": [{"from": "a", "action": "strip_paragraph",
                                 "strong": "yes"}]})
    # replace 规则不接受 match / strong（避免「看起来是摘段、其实是替换」）
    with pytest.raises(ValueError, match="match / strong 只能用于 strip_paragraph"):
        parse_policy({"rules": [{"from": "a", "to": "b", "match": "c"}]})
    with pytest.raises(ValueError, match="match / strong 只能用于 strip_paragraph"):
        parse_policy({"rules": [{"from": "a", "strong": True}]})


def test_parse_strip_paragraph_match_must_be_string():
    with pytest.raises(ValueError, match="match 必须是字符串"):
        parse_policy({"rules": [{"from": "a", "action": "strip_paragraph",
                                 "match": 5}]})


# ----------------------------------------------------------- format_policy


def test_format_policy_round_trips_and_omits_defaults():
    """落库文本紧凑、省略默认值，且 `format → parse` 往返稳定。"""
    disabled = BUILTIN_RULES[2].source          # 停用只能针对内置规则
    policy = SanitizePolicy(enabled=True, rules=(
        SanitizeRule(source="a", target="b"),
        SanitizeRule(source="c", target=""),          # 剥离
        SanitizeRule(source=disabled, target=None),   # 停用内置
        SanitizeRule(source="e", target=None, action="strip_paragraph",
                     match="f", strong=True),
    ))
    text = format_policy(policy)
    assert text == ('{"enabled":true,"rules":[{"from":"a","to":"b"},'
                    '{"from":"c","to":""},{"from":' + json.dumps(disabled) + ',"to":null},'
                    '{"from":"e","action":"strip_paragraph","match":"f",'
                    '"strong":true}]}')
    assert parse_policy(text) == policy
    # 默认 target 不写进 JSON（默认即 STANDIN）
    assert format_policy(SanitizePolicy(rules=(SanitizeRule(source="a"),))) == (
        '{"rules":[{"from":"a"}]}')


def test_format_policy_empty_policy_is_empty_object():
    assert format_policy(SanitizePolicy()) == "{}"
    assert json.loads(format_policy(SanitizePolicy(enabled=False))) == {
        "enabled": False}


def test_format_policy_keeps_empty_match_out_of_strip_rule():
    rule = SanitizeRule(source="a", target=None, action="strip_paragraph")
    assert format_policy(SanitizePolicy(rules=(rule,))) == (
        '{"rules":[{"from":"a","action":"strip_paragraph"}]}')


# -------------------------------------------------------- effective_rules


def test_effective_rules_without_custom_is_builtin():
    assert effective_rules() == BUILTIN_RULES
    assert effective_rules(()) == BUILTIN_RULES


def test_effective_rules_overrides_builtin_in_place():
    """同名自定义条目就地覆盖：顺序不变（替换顺序影响命中计数）。"""
    builtin = BUILTIN_RULES[0].source
    merged = effective_rules((SanitizeRule(source=builtin, target="X"),))
    assert merged[0] == SanitizeRule(source=builtin, target="X")
    assert len(merged) == len(BUILTIN_RULES)


def test_effective_rules_removes_disabled_builtin():
    builtin = BUILTIN_RULES[1].source
    merged = effective_rules((SanitizeRule(source=builtin, target=None),))
    assert builtin not in _sources(merged)
    assert len(merged) == len(BUILTIN_RULES) - 1


def test_effective_rules_appends_new_custom_rules_in_order():
    merged = effective_rules((SanitizeRule(source="新指纹甲", target=""),
                              SanitizeRule(source="新指纹乙", target="Z")))
    assert _sources(merged[:len(BUILTIN_RULES)]) == _sources(BUILTIN_RULES)
    assert _sources(merged[len(BUILTIN_RULES):]) == ["新指纹甲", "新指纹乙"]


def test_effective_rules_override_strip_rule_keeps_custom_shape():
    """内置摘段规则可被自定义 replace 规则替换（风控改判时不必等发版）。"""
    strip_source = next(rule.source for rule in BUILTIN_RULES
                        if rule.action == "strip_paragraph")
    merged = effective_rules((SanitizeRule(source=strip_source, target=""),))
    replaced = next(rule for rule in merged if rule.source == strip_source)
    assert replaced.action == "replace" and replaced.target == ""


def test_effective_rules_strip_override_is_not_mistaken_for_disable():
    """自定义摘段规则的 `target` 本来就是 None：不能被当成「停用」丢掉。

    否则「把某条内置替换改成整段摘除」会静默失效（规则看起来配了、实际没了）。
    """
    builtin = BUILTIN_RULES[0].source
    override = SanitizeRule(source=builtin, target=None, action="strip_paragraph",
                            strong=True)
    merged = effective_rules((override,))
    assert next(rule for rule in merged if rule.source == builtin) == override
    assert len(merged) == len(BUILTIN_RULES)


# ----------------------------------------------------- describe_rules 来源标注

def test_describe_rules_marks_builtin_overridden_custom_and_disabled():
    """管理台逐行视图：四种来源都要能区分（含「被停用的内置规则」）。"""
    from src.provider.codebuddy.sanitize import describe_rules

    disabled = BUILTIN_RULES[0].source
    overridden = BUILTIN_RULES[1].source
    custom = (SanitizeRule(source=disabled, target=None),              # 停用内置
              SanitizeRule(source=overridden, target="[x]"),           # 覆盖内置
              SanitizeRule(source="NEW-FP", target=""),                # 自定义追加
              SanitizeRule(source="strip-fp", target=None,
                           action="strip_paragraph", strong=True))     # 摘段覆盖
    rows = describe_rules(custom)
    by_source = {row.rule.source: row.origin for row in rows}

    assert by_source[disabled] == "disabled"
    assert by_source[overridden] == "overridden"
    assert by_source["NEW-FP"] == "custom"
    assert by_source["strip-fp"] == "custom"
    # 未被覆盖的内置规则仍是 builtin，且一条不少（停用的也在列表里）
    assert by_source[BUILTIN_RULES[2].source] == "builtin"
    assert len(rows) == len(BUILTIN_RULES) + 2


def test_describe_rules_strip_override_is_overridden_not_disabled():
    """摘段覆盖的 target 恒为 None：来源要标 overridden，不能误标成 disabled。"""
    from src.provider.codebuddy.sanitize import describe_rules

    builtin = BUILTIN_RULES[0].source
    rows = describe_rules((SanitizeRule(source=builtin, target=None,
                                        action="strip_paragraph", strong=True),))
    row = next(item for item in rows if item.rule.source == builtin)
    assert row.origin == "overridden"


def test_describe_rules_without_custom_are_all_builtin():
    from src.provider.codebuddy.sanitize import describe_rules

    rows = describe_rules()
    assert {row.origin for row in rows} == {"builtin"}
    assert len(rows) == len(BUILTIN_RULES)


def test_effective_rule_to_dict_is_json_ready():
    """`to_dict` 的形态要能直接进 JSON 响应（含 origin，省略默认值）。"""
    from src.provider.codebuddy.sanitize import EffectiveRule, describe_rules

    row = describe_rules()[0]
    assert isinstance(row, EffectiveRule)
    payload = row.to_dict()
    assert payload["origin"] == "builtin"
    assert payload["from"] == BUILTIN_RULES[0].source
    assert "to" not in payload                    # 默认即占位符，不写
    json.dumps(payload)                           # 必须可 JSON 化
