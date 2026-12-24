"""Responses 出口：入站请求映射（Responses 请求体 → chat 载荷）。"""

from __future__ import annotations

import json

import pytest

from src.compat.openai.request import InvalidRequest
from src.compat.responses.request import parse_responses_request, web_search_query

# ------------------------------------------------------------- 入站映射


def test_maps_instructions_and_string_input():
    request = parse_responses_request({
        "model": "m", "instructions": "be brief", "input": "hi"})
    assert request.raw["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]
    assert request.raw["model"] == "m"
    assert request.raw["stream"] is False

def test_maps_message_items_and_developer_role():
    request = parse_responses_request({
        "input": [
            {"type": "message", "role": "developer",
             "content": [{"type": "input_text", "text": "rules"}]},
            {"role": "user", "content": "plain string content"},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "answer"}]},
        ]})
    assert request.raw["messages"] == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "plain string content"},
        {"role": "assistant", "content": "answer"},
    ]

def test_maps_function_call_and_output_history():
    """Codex 的 FunctionCallOutputPayload 线上是 {content} / {content_items}。"""
    request = parse_responses_request({"input": [
        {"type": "function_call", "name": "shell", "arguments": '{"a":1}',
         "call_id": "call_1"},
        {"type": "function_call_output", "call_id": "call_1",
         "output": {"content": "done"}},
        {"type": "function_call_output", "call_id": "call_2",
         "output": {"content_items": [{"type": "output_text", "text": "part"}]}},
        {"type": "function_call_output", "call_id": "call_3", "output": "raw"},
        {"type": "function_call_output", "call_id": "call_4"},
    ]})
    messages = request.raw["messages"]
    assert messages[0] == {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "shell", "arguments": '{"a":1}'}}],
    }
    assert messages[1] == {"role": "tool", "tool_call_id": "call_1", "content": "done"}
    assert messages[2] == {"role": "tool", "tool_call_id": "call_2", "content": "part"}
    assert messages[3] == {"role": "tool", "tool_call_id": "call_3", "content": "raw"}
    assert messages[4] == {"role": "tool", "tool_call_id": "call_4", "content": ""}

def test_function_call_falls_back_to_id_and_empty_arguments():
    request = parse_responses_request({"input": [
        {"type": "function_call", "name": "f", "id": "fc_9"}]})
    call = request.raw["messages"][0]["tool_calls"][0]
    assert call["id"] == "fc_9"
    assert call["function"]["arguments"] == ""

def test_function_call_explicit_empty_arguments_accepted():
    """显式 `arguments: ""`（本服务流对无参数调用的回传形状）不得判非法。

    与「省略键」同语义，此前会抛 InvalidRequest，导致带工具调用的对话续轮 400。
    """
    request = parse_responses_request({"input": [
        {"type": "function_call", "name": "f", "call_id": "c1", "arguments": ""}]})
    call = request.raw["messages"][0]["tool_calls"][0]
    assert call["function"]["arguments"] == ""

def test_reasoning_history_becomes_reasoning_content():
    request = parse_responses_request({"input": [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "a"}],
         "content": [{"type": "reasoning_text", "text": "b"}]},
        {"type": "message", "role": "user", "content": "go"},
    ]})
    assert request.raw["messages"][0] == {
        "role": "assistant", "content": "", "reasoning_content": "ab"}

def test_reasoning_and_compaction_without_text_are_dropped():
    """Codex 每轮回传 encrypted_content 的 reasoning/compaction：无声丢弃。"""
    request = parse_responses_request({"input": [
        {"type": "reasoning", "summary": [], "content": None,
         "encrypted_content": "gAAAA"},
        {"type": "compaction", "encrypted_content": "gAAAA"},
        {"type": "message", "role": "user", "content": "hi"},
    ]})
    assert request.raw["messages"] == [{"role": "user", "content": "hi"}]

def test_custom_tool_call_and_output_history():
    request = parse_responses_request({"input": [
        {"type": "custom_tool_call", "name": "apply_patch", "call_id": "call_1",
         "input": "*** Begin Patch\n*** End Patch"},
        {"type": "custom_tool_call_output", "call_id": "call_1",
         "output": {"content": "patched"}},
        {"type": "custom_tool_call_output", "call_id": "call_2", "output": "raw"},
        {"type": "custom_tool_call_output", "call_id": "call_3",
         "output": [{"type": "input_text", "text": "arr"}]},
    ]})
    message = request.raw["messages"][0]
    call = message["tool_calls"][0]
    assert message["role"] == "assistant"
    assert call["id"] == "call_1"
    assert call["function"]["name"] == "apply_patch"
    assert json.loads(call["function"]["arguments"]) == {
        "input": "*** Begin Patch\n*** End Patch"}
    assert request.raw["messages"][1] == {
        "role": "tool", "tool_call_id": "call_1", "content": "patched"}
    assert request.raw["messages"][2]["content"] == "raw"
    assert request.raw["messages"][3]["content"] == "arr"


def test_custom_tool_call_missing_input_uses_empty_and_id_fallback():
    request = parse_responses_request({"input": [
        {"type": "custom_tool_call", "name": "apply_patch", "id": "ctc_9"}]})
    call = request.raw["messages"][0]["tool_calls"][0]
    assert call["id"] == "ctc_9"
    assert json.loads(call["function"]["arguments"]) == {"input": ""}


def test_adjacent_function_calls_merge_into_single_assistant_turn():
    request = parse_responses_request({"input": [
        {"type": "function_call", "name": "f1", "call_id": "c1",
         "arguments": "{}"},
        {"type": "function_call", "name": "f2", "call_id": "c2",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "r1"},
        {"type": "function_call_output", "call_id": "c2", "output": "r2"},
    ]})
    messages = request.raw["messages"]
    assert len(messages) == 3
    assert [m["role"] for m in messages] == ["assistant", "tool", "tool"]
    assert [call["id"] for call in messages[0]["tool_calls"]] == ["c1", "c2"]


def test_reasoning_assistant_message_and_function_call_merge_into_one_turn():
    request = parse_responses_request({"input": [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "why"}]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "thinking"}]},
        {"type": "function_call", "name": "f", "call_id": "c1", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "done"},
        {"type": "message", "role": "user", "content": "next"},
    ]})
    messages = request.raw["messages"]
    assert [m["role"] for m in messages] == ["assistant", "tool", "user"]
    assert messages[0]["content"] == "thinking"
    assert messages[0]["reasoning_content"] == "why"
    assert messages[0]["tool_calls"][0]["id"] == "c1"
    assert messages[1]["content"] == "done"
    assert messages[2]["content"] == "next"


def test_adjacent_reasoning_and_custom_tool_call_merge():
    request = parse_responses_request({"input": [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "a"}]},
        {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "b"}]},
        {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p1",
         "input": "patch"},
        {"type": "custom_tool_call_output", "call_id": "p1", "output": "ok"},
        {"type": "custom_tool_call", "name": "apply_patch", "call_id": "p2",
         "input": "patch2"},
    ]})
    messages = request.raw["messages"]
    assert [m["role"] for m in messages] == ["assistant", "tool", "assistant"]
    assert messages[0]["reasoning_content"] == "ab"
    assert messages[0]["content"] == ""
    assert [json.loads(c["function"]["arguments"])["input"]
            for c in messages[0]["tool_calls"]] == ["patch"]
    assert messages[2]["tool_calls"][0]["id"] == "p2"


def test_adjacent_assistant_text_and_image_content_merge_in_order():
    request = parse_responses_request({"input": [
        {"type": "message", "role": "assistant", "content": "look "},
        {"type": "message", "role": "assistant", "content": [
            {"type": "input_text", "text": "at"},
            {"type": "input_image", "image_url": "https://x/y.png"}]},
        {"type": "message", "role": "assistant", "content": "done"},
        {"type": "function_call", "name": "f", "call_id": "c1", "arguments": "{}"},
    ]})
    message = request.raw["messages"][0]
    assert message["content"] == [
        {"type": "text", "text": "look "},
        {"type": "text", "text": "at"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
        {"type": "text", "text": "done"},
    ]
    assert message["tool_calls"][0]["id"] == "c1"


def test_custom_tool_choice_maps_to_chat_function():
    request = parse_responses_request({
        "input": "hi",
        "tool_choice": {"type": "custom", "name": "apply_patch"},
    })
    assert request.raw["tool_choice"] == {
        "type": "function", "function": {"name": "apply_patch"}}


def test_maps_tools_tool_choice_and_sampling():
    request = parse_responses_request({
        "input": "hi", "temperature": 0.3, "top_p": 0.9,
        "max_output_tokens": 128, "reasoning": {"effort": "high"},
        "prompt_cache_key": "k1", "text": {"verbosity": "low"},
        "parallel_tool_calls": False,
        "tools": [{"type": "function", "name": "f", "description": "d",
                   "parameters": {"type": "object"}}],
        "tool_choice": {"type": "function", "name": "f"},
    })
    raw = request.raw
    assert raw["temperature"] == 0.3 and raw["top_p"] == 0.9
    assert raw["max_tokens"] == 128
    assert raw["reasoning_effort"] == "high"
    assert raw["prompt_cache_key"] == "k1"
    assert raw["verbosity"] == "low"
    assert raw["parallel_tool_calls"] is False
    assert raw["tools"] == [{"type": "function",
                             "function": {"name": "f", "description": "d",
                                          "parameters": {"type": "object"}}}]
    assert raw["tool_choice"] == {"type": "function", "function": {"name": "f"}}

def test_tool_choice_strings_pass_through():
    for value in ("auto", "none", "required"):
        parsed = parse_responses_request({"input": "hi", "tool_choice": value})
        assert parsed.raw["tool_choice"] == value

def test_rejects_non_finite_sampling_and_bad_max_output_tokens():
    """NaN/Inf 采样参数与越界 max_output_tokens 在入站即 400。"""
    with pytest.raises(InvalidRequest, match="must be a finite number"):
        parse_responses_request({"input": "hi", "temperature": float("inf")})
    with pytest.raises(InvalidRequest, match="must be a number"):
        parse_responses_request({"input": "hi", "top_p": "x"})
    with pytest.raises(InvalidRequest, match="temperature must be <="):
        parse_responses_request({"input": "hi", "temperature": 99999})
    with pytest.raises(InvalidRequest, match="max_output_tokens"):
        parse_responses_request({"input": "hi", "max_output_tokens": 0})
    with pytest.raises(InvalidRequest, match="max_output_tokens"):
        parse_responses_request({"input": "hi", "max_output_tokens": 10**9})
    # bool 是 int 子类，不能当合法上限透传
    with pytest.raises(InvalidRequest, match="max_output_tokens"):
        parse_responses_request({"input": "hi", "max_output_tokens": True})

def test_empty_tools_are_omitted():
    request = parse_responses_request({"input": "hi", "tools": []})
    assert "tools" not in request.raw


# ------------------------------------------------- 托管 / 命名空间工具（Codex）


def test_namespace_tools_flatten_only_default_functions_group():
    """Codex 0.135+ 对自定义 responses provider 默认下发 `namespace` 工具组。

    实测 0.135→0.167 全版本必发；此前非 `function` 一律 400，整轮请求失败
    且客户端不降级（它只会重试同一请求两次）。

    **只展平默认命名空间 `functions`**：客户端按 `(namespace, name)` 查
    登记表（`codex-rs/core/src/tools/registry.rs`），chat 上游只回扁平名字、
    带不回 namespace——展平成 `{ns}__{name}` 会被客户端当成「默认命名空间
    里不存在的新工具」，模型调用即 `unsupported call`，比不提供更糟。
    """
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "function", "name": "exec_command"},
        {"type": "namespace", "name": "functions", "tools": [
            {"type": "function", "name": "write_stdin", "description": "d"},
            {"type": "custom", "name": "apply_patch"},
            {"type": "web_search"},
        ]},
        {"type": "namespace", "name": "multi_agent_v1", "tools": [
            {"type": "function", "name": "send_input",
             "parameters": {"type": "object"}},
            {"type": "custom", "name": "hidden_custom"},
        ]},
    ]})
    assert request.raw["tools"] == [
        {"type": "function", "function": {"name": "exec_command"}},
        {"type": "function", "function": {"name": "write_stdin",
                                          "description": "d"}},
        {"type": "function", "function": {
            "name": "apply_patch",
            "description": (
                "Freeform custom tool: put the complete raw text input in "
                "the `input` string argument."),
            "parameters": {"type": "object",
                           "properties": {"input": {"type": "string"}},
                           "required": ["input"]}}},
    ]
    # 非默认 namespace 内的 custom 仍丢弃（不登记为已桥接）
    assert request.custom_tools == frozenset({"apply_patch"})


def test_hosted_tools_skipped_while_custom_tool_is_bridged():
    """托管工具跳过；freeform `custom` 工具桥接成单 `input` 参数 function。"""
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "web_search"},
        {"type": "tool_search", "execution": "local", "description": "d",
         "parameters": {}},
        {"type": "custom", "name": "apply_patch",
         "description": "Apply a patch",
         "format": {"type": "grammar", "syntax": "lark", "definition": "x"},
         "strict": True},
        {"type": "function", "name": "keep"},
    ]})
    apply_patch, keep = request.raw["tools"]
    assert keep == {"type": "function", "function": {"name": "keep"}}
    function = apply_patch["function"]
    assert function["name"] == "apply_patch"
    assert function["description"].startswith("Apply a patch\n\nFreeform custom tool:")
    assert function["parameters"] == {
        "type": "object", "properties": {"input": {"type": "string"}},
        "required": ["input"]}
    assert function["strict"] is True
    assert request.custom_tools == frozenset({"apply_patch"})


def test_function_tool_strict_passes_through():
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "function", "name": "f", "strict": False},
        {"type": "function", "name": "g", "strict": "yes"},
    ]})
    assert request.raw["tools"][0]["function"]["strict"] is False
    assert "strict" not in request.raw["tools"][1]["function"]
    assert request.custom_tools == frozenset()


def test_malformed_custom_tool_rejected():
    with pytest.raises(InvalidRequest, match=r"tools\[0\]\.name"):
        parse_responses_request(
            {"input": "hi", "tools": [{"type": "custom"}]})


def test_only_hosted_tools_means_no_tools_key():
    """全是托管工具时不要塞空数组（上游对 `tools: []` 的处理不一致）。"""
    request = parse_responses_request(
        {"input": "hi", "tools": [{"type": "web_search"}]})
    assert "tools" not in request.raw


def test_duplicate_tool_names_keep_first():
    """命名空间展平后可能与顶层同名：保留先出现的，避免上游 schema 冲突。"""
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "function", "name": "dup", "description": "first"},
        {"type": "function", "name": "dup", "description": "second"},
        {"type": "namespace", "name": "functions",
         "tools": [{"type": "function", "name": "dup", "description": "third"}]},
    ]})
    assert request.raw["tools"] == [{"type": "function", "function": {
        "name": "dup", "description": "first"}}]


def test_namespace_without_members_is_empty():
    """`namespace` 没带 `tools` 键 → 空组（不报错、不产出空壳工具）。"""
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "namespace", "name": "empty"},
        {"type": "function", "name": "keep"},
    ]})
    assert request.raw["tools"] == [{"type": "function",
                                     "function": {"name": "keep"}}]


@pytest.mark.parametrize("tools, fragment", [
    ([{"type": "namespace"}], r"tools\[0\]\.name"),
    ([{"type": "namespace", "name": ""}], r"tools\[0\]\.name"),
    ([{"type": "namespace", "name": "functions", "tools": {}}],
     r"tools\[0\]\.tools"),
    ([{"type": "namespace", "name": "functions", "tools": [5]}],
     r"tools\[0\]\.tools\[0\]"),
    ([{"type": "namespace", "name": "functions",
       "tools": [{"type": "function"}]}], r"name must be a non-empty"),
])
def test_malformed_namespace_tools_rejected(tools, fragment):
    """结构性错误仍 400：放过它们会让上游看到畸形工具表。"""
    with pytest.raises(InvalidRequest, match=fragment):
        parse_responses_request({"input": "hi", "tools": tools})

def test_text_format_text_and_json_object_pass_through():
    for kind in ("text", "json_object"):
        request = parse_responses_request(
            {"input": "hi", "text": {"format": {"type": kind}}})
        assert request.raw["response_format"] == {"type": kind}

def test_text_format_json_schema_expands_to_chat_shape():
    request = parse_responses_request({"input": "hi", "text": {
        "verbosity": "low",
        "format": {"type": "json_schema", "name": "out",
                   "description": "d", "strict": True,
                   "schema": {"type": "object"}}}})
    assert request.raw["verbosity"] == "low"
    assert request.raw["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "out", "description": "d", "strict": True,
                        "schema": {"type": "object"}}}

def test_text_format_json_schema_omits_optional_fields():
    request = parse_responses_request({"input": "hi", "text": {
        "format": {"type": "json_schema", "name": "out", "schema": {}}}})
    assert request.raw["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "out", "schema": {}}}

def test_text_without_format_yields_no_response_format():
    request = parse_responses_request(
        {"input": "hi", "text": {"verbosity": "high"}})
    assert "response_format" not in request.raw
    assert request.raw["verbosity"] == "high"

def test_include_only_encrypted_reasoning_allowed():
    """Codex CLI 每轮都发 include=["reasoning.encrypted_content"]。"""
    request = parse_responses_request(
        {"input": "hi", "include": ["reasoning.encrypted_content"]})
    assert "include" not in request.raw

def test_previous_response_id_is_accepted_for_session_stitching():
    """带历史 id 不再 400：拼接由出口层的会话缓存做（不回传上游）。"""
    request = parse_responses_request(
        {"input": "hi", "previous_response_id": "resp_1"})
    assert request.messages == [{"role": "user", "content": "hi"}]
    assert "previous_response_id" not in request.raw


def test_stream_flag_flows_through():
    assert parse_responses_request({"input": "hi", "stream": True}).stream is True

@pytest.mark.parametrize(("body", "fragment"), [
    (None, "JSON object"),
    ({}, "input must be a string or an array"),
    ({"input": 5}, "input must be a string or an array"),
    ({"input": []}, "at least one message"),
    ({"input": [{"type": "reasoning"}]}, "at least one message"),
    ({"input": "hi", "store": True}, "store=true"),
    ({"input": "hi", "store": "true"}, "store must be a boolean"),
    ({"input": "hi", "previous_response_id": 5}, "must be a string"),
    ({"input": "hi", "background": True}, "background=true"),
    ({"input": "hi", "include": "x"}, "include must be an array"),
    ({"input": "hi", "include": ["other"]}, "include ['other']"),
    ({"input": "hi", "model": 5}, "model must be a string"),
    ({"input": "hi", "stream": "yes"}, "stream must be a boolean"),
    ({"input": "hi", "messages": "x", "tools": {}}, "tools must be an array"),
    ({"input": "hi", "tools": [5]}, "tools[0] must be an object"),
    ({"input": "hi", "tools": [{"type": "function"}]}, "name must be a non-empty"),
    ({"input": "hi", "tool_choice": {"type": "mcp"}}, "tool_choice form"),
    ({"input": "hi", "tool_choice": {"type": "function"}}, "tool_choice.name"),
    ({"input": [5]}, "input items must be objects"),
    ({"input": [{"type": "local_shell_call"}]}, "local_shell_call"),
    ({"input": [{"type": "custom_tool_call"}]}, "custom_tool_call"),
    ({"input": [{"type": "custom_tool_call", "name": "apply_patch",
                 "input": 5}]}, "input must be a string"),
    ({"input": [{"type": "custom_tool_call_output", "output": "x"}]},
     "call_id must be a non-empty"),
    ({"input": [{"type": "custom_tool_call_output", "call_id": "c",
                 "output": 5}]}, "output must be a string, object or array"),
    ({"input": "hi", "tool_choice": {"type": "custom"}}, "tool_choice.name"),
    ({"input": [{"type": "nope"}]}, "unknown input item type"),
    ({"input": [{"type": "message", "role": "tool", "content": "x"}]},
     "role 'tool'"),
    ({"input": [{"type": "message", "role": "user", "content": {"a": 1}}]},
     "content must be a string or an array"),
    ({"input": [{"type": "message", "role": "user", "content": [5]}]},
     "content[0] must be an object"),
    ({"input": [{"type": "message", "role": "user",
                 "content": [{"type": "input_image"}]}]}, "image_url must be a non-empty"),
    ({"input": [{"type": "message", "role": "user",
                 "content": [{"type": "input_image", "image_url": ""}]}]},
     "image_url must be a non-empty"),
    ({"input": [{"type": "message", "role": "user",
                 "content": [{"type": "input_file", "file_id": "f"}]}]},
     "input_file"),
    ({"input": [{"type": "message", "role": "user",
                 "content": [{"type": "image_url", "image_url": "x"}]}]},
     "image_url"),
    ({"input": [{"type": "message", "role": "user",
                 "content": [{"type": "input_text"}]}]}, "text must be a string"),
    ({"input": [{"type": "message", "role": "user", "content": [{"type": "z"}]}]},
     "unknown content part type"),
    ({"input": [{"type": "function_call", "arguments": "x"}]},
     "name must be a non-empty"),
    ({"input": [{"type": "function_call", "name": "f", "arguments": 5}]},
     "arguments must be a string"),
    ({"input": [{"type": "function_call_output", "output": "x"}]},
     "call_id must be a non-empty"),
    ({"input": [{"type": "function_call_output", "call_id": "c", "output": 5}]},
     "output must be a string, object or array"),
    ({"instructions": 5, "input": "hi"}, "content must be a string or an array"),
    ({"input": "hi", "text": {"format": 5}}, "text.format must be an object"),
    ({"input": "hi", "text": {"format": {"type": "nope"}}}, "text.format.type"),
    ({"input": "hi", "text": {"format": {"type": "json_schema", "schema": {}}}},
     "text.format.name"),
    ({"input": "hi", "text": {"format": {"type": "json_schema", "name": "o"}}},
     "text.format.schema"),
])
def test_rejected_bodies(body, fragment):
    with pytest.raises(InvalidRequest, match=fragment.replace("[", r"\[")):
        parse_responses_request(body)

def test_function_call_output_accepts_array_and_empty_object():
    request = parse_responses_request({"input": [
        {"type": "function_call_output", "call_id": "c1",
         "output": [{"type": "input_text", "text": "arr"}]},
        {"type": "function_call_output", "call_id": "c2", "output": {}},
    ]})
    assert request.raw["messages"][0]["content"] == "arr"
    assert request.raw["messages"][1]["content"] == ""

def test_reasoning_with_malformed_blocks_is_dropped():
    request = parse_responses_request({"input": [
        {"type": "reasoning", "summary": [5], "content": {"nope": 1}},
        {"type": "message", "role": "user", "content": "hi"},
    ]})
    assert request.raw["messages"] == [{"role": "user", "content": "hi"}]

def test_empty_instructions_are_omitted():
    request = parse_responses_request({"instructions": "", "input": "hi"})
    assert request.raw["messages"] == [{"role": "user", "content": "hi"}]

def test_tool_without_description_or_parameters():
    request = parse_responses_request({"input": "hi", "tools": [
        {"type": "function", "name": "bare", "description": 5, "parameters": "x"}]})
    assert request.raw["tools"] == [{"type": "function",
                                     "function": {"name": "bare"}}]

def test_ignore_unknown_extra_fields():
    """Responses 私有键（client_metadata 等）不进上游载荷，也不报错。"""
    request = parse_responses_request({
        "input": "hi", "client_metadata": {"a": "b"}, "service_tier": "auto",
        "stream_options": {"x": 1}})
    for key in ("client_metadata", "service_tier", "stream_options", "store",
                "include", "input", "instructions"):
        assert key not in request.raw


def test_input_image_maps_to_image_url():
    """`input_image` → chat 的 image_url（上游实测接受 data URL 与 http URL）。"""
    request = parse_responses_request({"input": [
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "看图"},
            {"type": "input_image", "image_url": "https://x/y.png", "detail": "high"},
        ]}]})
    assert request.raw["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]}]


def test_pure_text_content_still_folds_to_string():
    """纯文本 part 仍折成字符串：无图请求的映射结果与改动前逐字节一致。"""
    request = parse_responses_request({"input": [
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "a"}, {"type": "output_text", "text": "b"},
        ]}]})
    assert request.raw["messages"] == [{"role": "user", "content": "ab"}]


def test_image_in_instructions_is_rejected():
    """`instructions` 只能是文本：出现图片 part 说明调用方理解有误，直接 400。"""
    with pytest.raises(InvalidRequest, match="image content is not supported"):
        parse_responses_request({"instructions": [
            {"type": "input_image", "image_url": "https://x/y.png"}], "input": "hi"})


def test_function_call_output_with_image_array():
    """`function_call_output.output` 的 part 数组可含图片。"""
    request = parse_responses_request({"input": [
        {"type": "function_call_output", "call_id": "c1", "output": [
            {"type": "input_text", "text": "结果"},
            {"type": "input_image", "image_url": "https://x/y.png"},
        ]}]})
    assert request.raw["messages"] == [{"role": "tool", "tool_call_id": "c1",
                                        "content": [
        {"type": "text", "text": "结果"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
    ]}]


def test_function_call_output_content_items_with_image():
    """`{content_items: [...]}` 形态同样支持图片 part。"""
    request = parse_responses_request({"input": [
        {"type": "function_call_output", "call_id": "c1",
         "output": {"content_items": [
             {"type": "input_image", "image_url": "https://x/y.png"}]}}]})
    assert request.raw["messages"][0]["content"] == [
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}}]


# --------------------------------------------------- web_search 托管检索

def test_web_search_query_reads_last_user_text():
    """`web_search` 由网关执行：query 取最后一条 user 消息。"""
    assert web_search_query({
        "tools": [{"type": "web_search"}],
        "input": [
            {"type": "message", "role": "user", "content": "old"},
            {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "new "},
                {"type": "input_text", "text": "question"}]},
        ],
    }) == "new question"


def test_web_search_query_accepts_preview_variant_and_string_input():
    assert web_search_query({"tools": [{"type": "web_search_preview"}],
                             "input": "  hi  "}) == "hi"


def test_web_search_query_none_without_hosted_tool():
    """没有 `web_search`（或无 tools / 非对象体）→ None，不动请求。"""
    assert web_search_query({"input": "hi"}) is None
    assert web_search_query({"input": "hi", "tools": "x"}) is None
    assert web_search_query({"input": "hi", "tools": [{"type": "function"},
                                                      {"type": "custom"}]}) is None
    assert web_search_query(["not", "an", "object"]) is None


def test_web_search_query_rejects_missing_user_text():
    """带 `web_search` 却拿不到检索词 → 可读 400，而不是静默不检索。"""
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}],
                          "input": [{"role": "assistant", "content": "a"}]})
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}], "input": "   "})
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}], "input": [
            {"role": "user", "content": [
                {"type": "input_image", "image_url": "https://i"}]}]})


def test_web_search_query_skips_non_message_items():
    """历史里的 `reasoning` / `function_call` 不是检索词来源。"""
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "role": "user", "content": "q"},
    ]}) == "q"


def test_web_search_query_without_input_raises():
    """`input` 缺失 / 非字符串非数组 → 拿不到检索词 → 400。"""
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}]})


def test_web_search_query_skips_foreign_input_items():
    """非对象项与非 message 类型项都跳过，继续往前找 user 文本。"""
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"role": "user", "content": "real"},
        "junk", {"type": "function_call", "name": "f"},
    ]}) == "real"


def test_web_search_query_skips_assistant_message():
    """历史里的 assistant 消息不是检索词来源。"""
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "next"},
    ]}) == "next"


def test_web_search_query_skips_tool_continuation_round():
    """续接轮（input 末尾是工具输出项）不重复检索。

    Codex 同一 turn 内每次工具结果回传都是新请求且 tools 始终带
    `web_search`；末尾是工具输出时视为续接轮，返回 None，避免每轮重搜
    并回填 `web_search_call`（UI 刷屏、额度浪费）。
    """
    # Codex 实际形态：工具输出项省略 type，按 call_id + output 识别。
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"type": "message", "role": "user", "content": "帮我把破甲的删掉"},
        {"type": "function_call", "call_id": "c1", "name": "exec"},
        {"call_id": "c1", "output": [{"type": "input_text", "text": "done"}]},
    ]}) is None
    # 显式 type 的工具输出项同样跳过（含 web_search 自身类型的输出）。
    for item_type in ("function_call_output", "custom_tool_call_output",
                      "web_search_call_output", "local_shell_call_output"):
        assert web_search_query({"tools": [{"type": "web_search"}], "input": [
            {"type": "message", "role": "user", "content": "q"},
            {"type": item_type, "call_id": "c1", "output": "x"},
        ]}) is None
    # 续接轮里没有历史 user 文本也不报 400：本轮本就不检索。
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"type": "function_call_output", "call_id": "c1", "output": "x"},
    ]}) is None


def test_web_search_query_still_searches_on_new_user_turn():
    """历史里有旧工具输出、但末尾是新 user 消息时照常检索。"""
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"type": "message", "role": "user", "content": "old"},
        {"type": "function_call_output", "call_id": "c1", "output": "x"},
        {"type": "message", "role": "user", "content": "new question"},
    ]}) == "new question"


def test_web_search_query_tolerates_odd_input_tail():
    """非对象尾项 / 缺字段对象不误判为续接轮；异常 input 仍按原口径 400。"""
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"role": "user", "content": "q"}, "junk"]}) == "q"
    # 无 type 但缺 call_id / output 的对象不是工具输出项。
    assert web_search_query({"tools": [{"type": "web_search"}], "input": [
        {"role": "user", "content": "q"}, {"call_id": "c1"}]}) == "q"
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}], "input": []})
    with pytest.raises(InvalidRequest, match="web_search needs a text user message"):
        web_search_query({"tools": [{"type": "web_search"}], "input": {"not": "list"}})
