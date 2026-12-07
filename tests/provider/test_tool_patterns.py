"""出站 tools 非法 `pattern` 清洗（COD-110）。

一个含 NUL 码位或 `re.compile` 抛错的 `pattern` 会让上游把**整个 tools 数组**
否掉（11133/11129 同族），表现为该请求全渠道失败。口径：只删该 `pattern`
字段，工具与其余 schema 原样保留；未命中时出站体逐字段不变（返回原对象）。
"""

from __future__ import annotations

import copy
import logging

from src.provider.base import sanitize_tool_patterns


def _tool(name: str, parameters: object) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"{name} 说明",
            "parameters": parameters,
        },
    }


def _dropped(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.DEBUG
            and "丢弃非法 pattern" in r.getMessage()]


def test_nul_pattern_dropped_keeps_tool_and_rest_of_schema(caplog):
    """NUL 码位 → 只丢 pattern；工具名/描述/其余 schema 键逐字段不变。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    schema = {
        "type": "object",
        "properties": {
            "q": {"type": "string", "pattern": "a\u0000b", "description": "查询词"},
            "n": {"type": "integer"},
        },
        "required": ["q"],
    }
    payload = {"model": "m", "tools": [_tool("search", schema)]}
    before = copy.deepcopy(payload)

    out = sanitize_tool_patterns(payload, channel="codebuddy")

    function = out["tools"][0]["function"]
    assert function["name"] == "search"
    assert function["description"] == "search 说明"
    assert function["parameters"] == {
        "type": "object",
        "properties": {"q": {"type": "string", "description": "查询词"},
                       "n": {"type": "integer"}},
        "required": ["q"],
    }
    # 入参（可能是 request.raw）不被穿透改写
    assert payload == before
    # 日志：渠道 + 工具名 + 原因枚举，不含正则原文
    records = _dropped(caplog)
    assert len(records) == 1
    message = records[0].getMessage()
    assert "codebuddy" in message and "search" in message and "nul" in message
    assert "a\u0000b" not in message


def test_uncompilable_pattern_dropped(caplog):
    """`(` 这类 `re.compile` 抛错的 pattern 同样只丢字段。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    payload = {"tools": [_tool("re", {"properties": {"x": {"pattern": "("}}})]}

    out = sanitize_tool_patterns(payload, channel="zen")

    assert out["tools"][0]["function"]["parameters"] == {"properties": {"x": {}}}
    records = _dropped(caplog)
    assert len(records) == 1 and "compile_error" in records[0].getMessage()
    assert "zen" in records[0].getMessage() and "re" in records[0].getMessage()


def test_non_string_pattern_treated_as_invalid(caplog):
    """非字符串 pattern（含 None / 数字）视为非法，不猜类型转换。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    schema = {"properties": {"a": {"pattern": 123}, "b": {"pattern": None}}}
    payload = {"tools": [_tool("t", schema)]}

    out = sanitize_tool_patterns(payload)

    assert out["tools"][0]["function"]["parameters"] == {"properties": {"a": {}, "b": {}}}
    records = _dropped(caplog)
    assert len(records) == 2
    assert all("type" in r.getMessage() for r in records)
    # 缺省 channel 也要能记日志（"-"）
    assert all("-" in r.getMessage() for r in records)


def test_valid_or_absent_pattern_returns_original_object():
    """合法 pattern / 无 pattern → 返回原对象（零拷贝，出站体不变）。"""
    schema = {"properties": {"ok": {"pattern": "^[a-z]+$"}, "n": {"type": "integer"}}}
    payload = {"tools": [_tool("t", schema)]}

    assert sanitize_tool_patterns(payload, channel="x") is payload
    assert payload["tools"][0]["function"]["parameters"] == schema


def test_missing_or_empty_tools_returns_original_object():
    """tools 缺失 / 非数组 / 空数组：原样返回。"""
    assert sanitize_tool_patterns({"model": "m"}) == {"model": "m"}
    payload = {"tools": "bad"}
    assert sanitize_tool_patterns(payload) is payload
    empty = {"tools": []}
    assert sanitize_tool_patterns(empty) is empty


def test_non_function_tools_and_odd_parameters_untouched():
    """非 dict 工具 / 无 function / 无 parameters / 非法 parameters 类型都不动。"""
    payload = {"tools": [
        "not-a-dict",
        {"type": "function"},
        {"function": {"name": "no-params"}},
        {"function": {"name": "str-params", "parameters": "bad"}},
    ]}
    before = copy.deepcopy(payload)

    assert sanitize_tool_patterns(payload) is payload
    assert payload == before


def test_list_shaped_parameters_cleaned():
    """parameters 顶层是数组（少见但合法）也要按同一规则洗。"""
    payload = {"tools": [_tool("t", [{"pattern": "("}, {"pattern": "^a$"}])]}

    out = sanitize_tool_patterns(payload)

    assert out["tools"][0]["function"]["parameters"] == [{}, {"pattern": "^a$"}]


def test_nested_schema_containers_cleaned_with_structural_sharing(caplog):
    """properties/items/anyOf/$defs 等嵌套层级都洗；干净子树保持同一对象。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    clean_leaf = {"type": "string", "pattern": "\\d+"}
    schema = {
        "type": "object",
        "properties": {
            "ok": clean_leaf,
            "bad": {"type": "string", "pattern": "x\u0000"},
        },
        "items": {"pattern": "("},
        "anyOf": [{"pattern": "ok"}],
        "oneOf": [{"pattern": "["}],
        "allOf": [{"pattern": "a{2}"}],
        "$defs": {"d": {"pattern": ")"}},
    }
    payload = {"tools": [_tool("nested", schema)]}

    out = sanitize_tool_patterns(payload, channel="lingxi")

    params = out["tools"][0]["function"]["parameters"]
    assert params["properties"]["ok"] is clean_leaf
    assert params["properties"]["bad"] == {"type": "string"}
    assert params["items"] == {}
    assert params["anyOf"] == [{"pattern": "ok"}]
    assert params["oneOf"] == [{}]
    assert params["allOf"] == [{"pattern": "a{2}"}]
    assert params["$defs"] == {"d": {}}
    assert len(_dropped(caplog)) == 4


def test_multiple_tools_cleaned_independently():
    """一坏一好：只改坏的那个，好的工具对象保持同一引用。"""
    good = _tool("good", {"properties": {"p": {"pattern": "^ok$"}}})
    bad = _tool("bad", {"properties": {"p": {"pattern": "\u0000"}}})
    payload = {"tools": [good, bad]}

    out = sanitize_tool_patterns(payload)

    assert out is not payload
    assert out["tools"][0] is good
    assert out["tools"][1] is not bad
    assert out["tools"][1]["function"]["parameters"] == {"properties": {"p": {}}}


def test_property_named_pattern_is_data_not_keyword(caplog):
    """名为 `pattern` 的属性是数据键：grep 类工具的 properties.pattern 不能被洗掉。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    # grep 工具：用户要搜的正则就是名为 pattern 的属性，属性名不是关键字
    grep = {"type": "string", "description": "要搜索的正则"}
    schema = {
        "type": "object",
        "properties": {
            "pattern": grep,
            "file": {"type": "string", "pattern": "^/tmp/"},
        },
        "required": ["pattern"],
    }
    payload = {"tools": [_tool("grep", schema)]}

    out = sanitize_tool_patterns(payload, channel="zen")

    params = out["tools"][0]["function"]["parameters"]
    assert params["properties"]["pattern"] is grep
    assert params["properties"]["file"] == {"type": "string", "pattern": "^/tmp/"}
    assert params["required"] == ["pattern"]
    # 一个字段都没动 → 原对象返回，日志里也不该有丢弃记录
    assert out is payload
    assert _dropped(caplog) == []


def test_definition_named_pattern_kept():
    """`$defs`/`definitions` 里的定义名同样是数据键，不能整个删掉。"""
    schema = {"$defs": {"pattern": {"type": "string"}},
              "definitions": {"pattern": {"type": "integer"}},
              "type": "object"}
    payload = {"tools": [_tool("d", schema)]}

    assert sanitize_tool_patterns(payload, channel="x") is payload


def test_pattern_keyword_inside_named_pattern_property_still_cleaned(caplog):
    """属性名 pattern 里的嵌套 schema 关键字仍要洗：只放行外层数据键。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    schema = {"properties": {"pattern": {"type": "object", "properties": {
        "re": {"type": "string", "pattern": "\u0000"}}}}}
    payload = {"tools": [_tool("grep", schema)]}

    out = sanitize_tool_patterns(payload)

    assert out["tools"][0]["function"]["parameters"] == {
        "properties": {"pattern": {"type": "object", "properties": {"re": {"type": "string"}}}}}
    assert len(_dropped(caplog)) == 1


def test_list_shaped_data_map_cleaned_and_unchanged():
    """properties 写成数组（非常规但可解析）时键仍当数据、值仍洗。"""
    params = {"properties": [{"pattern": {"pattern": "("}},
                             {"q": {"type": "string"}}]}
    payload = {"tools": [_tool("t", params)]}

    out = sanitize_tool_patterns(payload)

    assert out["tools"][0]["function"]["parameters"] == {
        "properties": [{"pattern": {}}, {"q": {"type": "string"}}]}
    # 数组里的值全干净 → 原对象返回（零拷贝）
    clean = {"tools": [_tool("t", {"properties": [{"q": {"type": "string"}}]})]}
    assert sanitize_tool_patterns(clean) is clean


def test_non_container_data_map_untouched():
    """properties 写成标量（脏 schema）：原样返回，不报错也不改。"""
    payload = {"tools": [_tool("t", {"properties": "bad", "type": "object"})]}

    assert sanitize_tool_patterns(payload) is payload


def test_overflow_and_recursion_patterns_dropped_not_raised(caplog):
    """`re.compile` 抛 OverflowError/RecursionError 的 pattern 同样只丢字段，不冒泡。"""
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    schema = {"properties": {
        "big": {"type": "string", "pattern": "a{99999999999999999999}"},
        "deep": {"type": "string", "pattern": "(" * 40000 + ")" * 40000},
    }}
    payload = {"tools": [_tool("re", schema)]}

    out = sanitize_tool_patterns(payload, channel="zen")

    assert out["tools"][0]["function"]["parameters"] == {
        "properties": {"big": {"type": "string"}, "deep": {"type": "string"}}}
    records = _dropped(caplog)
    assert len(records) == 2
    assert all("compile_error" in r.getMessage() for r in records)


def test_enum_const_default_values_kept_verbatim():
    """enum/const/default/examples 是字面数据值：里面的 pattern 键不是 schema 关键字。"""
    enum_value = {"pattern": "(", "type": "string"}
    const_value = {"pattern": "\u0000"}
    default_value = {"pattern": 123}
    examples = [{"pattern": "("}]
    schema = {"type": "object",
              "properties": {"a": {"enum": [enum_value], "const": const_value,
                                   "default": default_value, "examples": examples}}}
    payload = {"tools": [_tool("t", schema)]}

    assert sanitize_tool_patterns(payload, channel="x") is payload
