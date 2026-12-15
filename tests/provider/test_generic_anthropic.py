"""`generic` 的 Anthropic 原生出站（`GENERIC_CHANNELS=名字=端点#anthropic`）。

只给 Anthropic `/v1/messages` 的官方套餐（MiniMax M Plan 等）靠这条分支接入：
请求换成 Messages 形状（`system` / `max_tokens` 顶层、`x-api-key` +
`anthropic-version` 头），响应折回中立事件——出口仍是 OpenAI 形状，路由 /
统计 / 冷却一行都不用改。本文件锁住三件事：配置后缀解析、请求/响应转换、
非 2xx 的错误分类。
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from src.config import Settings
from src.engine.sse import SSEFrame
from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.generic.client import GenericClient, GenericProvider, UpstreamHTTPError
from src.provider.generic.protocol import (
    AnthropicStreamParser,
    anthropic_body,
    split_protocol,
)
from tests.helpers.constants import SECRET

BASE = "https://api.minimax.io/anthropic"


def _settings(**overrides) -> Settings:
    base = dict(_env_file=None, APP_SECRET=SECRET, DATA_DIR="/tmp/c2a-anthropic",
                ADMIN_USERNAMES="root")
    base.update(overrides)
    return Settings(**base)


def _client(**kwargs) -> GenericClient:
    return GenericClient(endpoint=BASE, protocol="anthropic", **kwargs)


def _events(*frames: str) -> list:
    parser = AnthropicStreamParser()
    return [event for frame in frames for event in parser.parse(SSEFrame(event="", data=frame))]


def _sse(*frames: str) -> str:
    return "".join(f"data: {frame}\n\n" for frame in frames)


# ---------------------------------------------------------------- 配置后缀

def test_split_protocol_defaults_to_openai():
    """存量配置（无后缀）逐字节不变。"""
    assert split_protocol("https://api.groq.com/openai/v1") == (
        "https://api.groq.com/openai/v1", "openai")


def test_split_protocol_anthropic():
    assert split_protocol("https://api.minimax.io/anthropic#anthropic") == (
        BASE, "anthropic")


def test_split_protocol_case_and_space_insensitive():
    assert split_protocol(" https://api.minimax.io/anthropic # Anthropic ") == (
        BASE, "anthropic")


def test_split_protocol_rejects_unknown_suffix():
    with pytest.raises(ValueError, match="协议后缀 'gemini' 不受支持"):
        split_protocol("https://api.example.com/v1#gemini")


def test_channels_parse_protocol_suffix():
    settings = _settings(
        GENERIC_CHANNELS="minimax=https://api.minimax.io/anthropic#anthropic;"
                         "groq=https://api.groq.com/openai/v1")
    assert settings.generic_channel_endpoints == (
        ("minimax", "https://api.minimax.io/anthropic", "anthropic"),
        ("groq", "https://api.groq.com/openai/v1", "openai"),
    )


@pytest.mark.parametrize(("raw", "match"), [
    ("minimax=https://api.minimax.io/anthropic#gemini", "不受支持"),
    ("minimax=#anthropic", "格式非法"),
])
def test_channels_reject_bad_protocol(raw, match):
    settings = _settings(GENERIC_CHANNELS=raw)
    with pytest.raises(ValueError, match=match):
        assert settings.generic_channel_endpoints == ()


def test_anthropic_channel_registered(tmp_path):
    """`#anthropic` 实例注册为该协议，端点已剥离后缀。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_CHANNELS="minimax=https://api.minimax.io/anthropic#anthropic;"
                         "groq=https://api.groq.com/openai/v1"))
    registry = app.state.services.registry
    assert registry["minimax"].client.protocol == "anthropic"
    assert registry["minimax"].client.endpoint == BASE
    assert registry["groq"].client.protocol == "openai"


async def test_anthropic_channel_has_no_embeddings_endpoint():
    """Messages API 没有向量端点：显式报协议违规，不让请求打一发必 404。"""
    with pytest.raises(UpstreamProtocolViolation, match="没有 /embeddings"):
        await _client().create_embeddings({"input": ["a"]}, "m", "sk-x")


def test_builtin_generic_stays_openai():
    assert GenericProvider().client.protocol == "openai"


def test_whitelist_sees_endpoint_without_suffix(tmp_path):
    """白名单校验拿的是纯端点（`#anthropic` 已剥离），否则合法配置会被判非法。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_ALLOWED_ENDPOINTS=BASE,
        GENERIC_CHANNELS=f"minimax={BASE}#anthropic"))
    assert "minimax" in app.state.services.registry


# ---------------------------------------------------------------- 请求转换

def test_body_hoists_system_and_fills_max_tokens():
    body = anthropic_body({"messages": [
        {"role": "system", "content": "S1"},
        {"role": "system", "content": [{"type": "text", "text": "S2"}]},
        {"role": "user", "content": "hi"},
    ]}, "mini")
    assert body["system"] == "S1\nS2"
    assert body["model"] == "mini"
    assert body["max_tokens"] == 8192
    assert body["stream"] is True
    # Anthropic 只在顶层认 system：messages 里出现 role=system 会被 400
    assert body["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]


@pytest.mark.parametrize(("payload", "expected"), [
    ({"max_tokens": 256}, 256),
    ({"max_completion_tokens": 512}, 512),
    ({"max_tokens": 0}, 8192),
    ({"max_tokens": True}, 8192),
    ({"max_tokens": "512"}, 8192),
])
def test_body_max_tokens(payload, expected):
    body = anthropic_body({**payload, "messages": []}, "m")
    assert body["max_tokens"] == expected


def test_body_skips_empty_and_malformed_messages():
    body = anthropic_body({"messages": [
        "junk",
        {"role": "system", "content": ""},
        {"role": "user", "content": ""},
        {"role": "assistant", "content": None},
    ]}, "m")
    # 空内容 / 非对象条目直接丢：Anthropic 拒收空 content
    assert body["messages"] == []
    assert "system" not in body


def test_body_maps_sampling_and_stop():
    body = anthropic_body({
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.3, "top_p": 0.9, "stop": ["a", "", 1],
    }, "m")
    assert body["temperature"] == 0.3
    assert body["top_p"] == 0.9
    assert body["stop_sequences"] == ["a"]


def test_body_accepts_single_stop_string():
    body = anthropic_body({"messages": [], "stop": "\n\n"}, "m")
    assert body["stop_sequences"] == ["\n\n"]


def test_body_ignores_non_numeric_sampling():
    body = anthropic_body({"messages": [], "temperature": "hot", "top_p": True}, "m")
    assert "temperature" not in body and "top_p" not in body


def test_body_maps_tools_and_tool_choice():
    body = anthropic_body({
        "messages": [],
        "tools": [
            {"type": "function", "function": {
                "name": "f", "description": "d",
                "parameters": {"type": "object", "properties": {}}}},
            # 无 name / 非对象条目丢弃，缺 schema 补空对象
            {"type": "function", "function": {"description": "no name"}},
            "junk", {"type": "function"},
        ],
        "tool_choice": {"type": "function", "function": {"name": "f"}},
    }, "m")
    assert body["tools"] == [
        {"name": "f", "description": "d",
         "input_schema": {"type": "object", "properties": {}}},
    ]
    assert body["tool_choice"] == {"type": "tool", "name": "f"}


@pytest.mark.parametrize(("raw", "expected"), [
    ("auto", {"type": "auto"}),
    ("required", {"type": "any"}),
    # Anthropic 不认 {"type": "none"}（必 400），禁用工具只能不下发 tools
    ("none", None),
    ("weird", None),
    ({"type": "function", "function": {"name": "f"}}, {"type": "tool", "name": "f"}),
    ({"type": "function", "function": {}}, None),
    ({"type": "auto"}, None),
])
def test_body_tool_choice(raw, expected):
    body = anthropic_body({"messages": [], "tool_choice": raw}, "m")
    assert body.get("tool_choice") == expected


def test_body_tool_choice_none_drops_tools():
    body = anthropic_body({
        "messages": [],
        "tools": [{"type": "function", "function": {
            "name": "f", "parameters": {"type": "object", "properties": {}}}}],
        "tool_choice": "none",
    }, "m")
    assert "tools" not in body
    assert "tool_choice" not in body


def test_body_merges_consecutive_tool_results():
    body = anthropic_body({"messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": '{"a":1}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c2", "content": [{"type": "text", "text": "r2"}]},
    ]}, "m")
    messages = body["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == [
        {"type": "tool_use", "id": "c1", "name": "f", "input": {"a": 1}}]
    # 两条 tool 结果必须挤在**同一条** user 里：Anthropic 要求 user/assistant 交替
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": "r1"},
        {"type": "tool_result", "tool_use_id": "c2", "content": "r2"},
    ]


@pytest.mark.parametrize(("arguments", "expected"), [
    ('{"a": 1}', {"a": 1}),
    ({}, {}),
    ("not json", {}),
    ("[1, 2]", {}),
    ("", {}),
    (None, {}),
])
def test_body_tool_input_normalisation(arguments, expected):
    body = anthropic_body({"messages": [
        {"role": "assistant", "tool_calls": [
            {"id": "c1", "function": {"name": "f", "arguments": arguments}}]},
    ]}, "m")
    assert body["messages"][0]["content"][0]["input"] == expected


def test_body_maps_images_and_skips_unknown_blocks():
    body = anthropic_body({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        {"type": "image_url", "image_url": {"url": "https://x.example/i.png"}},
        {"type": "image_url", "image_url": {}},
        {"type": "image_url", "image_url": "https://y.example/i.png"},
        {"type": "audio", "audio": {}},
        "junk",
    ]}]}, "m")
    assert body["messages"][0]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": "AAA"}},
        {"type": "image", "source": {"type": "url", "url": "https://x.example/i.png"}},
        {"type": "image", "source": {"type": "url", "url": "https://y.example/i.png"}},
    ]


def test_body_handles_non_list_messages():
    assert anthropic_body({"messages": "junk"}, "m")["messages"] == []


def test_body_system_text_handles_scalar_and_non_string_blocks():
    """system 内容不是字符串 / 块数组时折成空串（不写 `system` 字段）。"""
    body = anthropic_body({"messages": [
        {"role": "system", "content": 42},
        {"role": "system", "content": ["junk", {"text": 1}, {"text": "ok"}]},
    ]}, "m")
    assert body["system"] == "ok"
    assert anthropic_body({"messages": [
        {"role": "system", "content": 42}]}, "m").get("system") is None


def test_body_preserves_system_markers_and_mid_session_system():
    marker = {"type": "ephemeral", "ttl": "1h"}
    body = anthropic_body({"messages": [
        {"role": "system", "content": "lead"},
        {"role": "system", "content": [
            {"type": "text", "text": "cached", "cache_control": marker},
            {"type": "text", "text": ""},
        ]},
        {"role": "user", "content": "u1"},
        {"role": "system", "content": "mid"},
        {"role": "assistant", "content": "a1"},
        {"role": "system", "content": [
            {"type": "text", "text": "mid2", "cache_control": marker},
            {"type": "text", "text": ""},
            {"type": "text", "text": "", "cache_control": marker},
        ]},
        {"role": "system", "content": ""},
        {"role": "user", "content": "u2"},
    ]}, "m")
    assert body["system"] == [
        {"type": "text", "text": "lead"},
        {"type": "text", "text": "\n"},
        {"type": "text", "text": "cached", "cache_control": marker},
    ]
    # 只有开头连续 system 提到顶层；中途 system 保留原位置与原标记
    assert [m["role"] for m in body["messages"]] == [
        "user", "system", "assistant", "system", "user"]
    assert body["messages"][1]["content"] == "mid"
    assert body["messages"][3]["content"] == [
        {"type": "text", "text": "mid2", "cache_control": marker},
        {"type": "text", "text": "", "cache_control": marker},
    ]


def test_body_preserves_cache_control_and_tool_result_images():
    marker = {"type": "ephemeral", "ttl": "5m"}
    tool_marker = {"type": "ephemeral"}
    body = anthropic_body({"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "look", "cache_control": marker},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"},
             "cache_control": marker},
            {"type": "text", "text": "", "cache_control": marker},
            {"type": "text", "text": ""},
        ]},
        {"role": "assistant", "content": "", "reasoning_content": "think",
         "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"},
                         "cache_control": marker}]},
        {"role": "tool", "tool_call_id": "c1", "content": [
            {"type": "text", "text": "res", "cache_control": marker},
            {"type": "image_url", "image_url": {"url": "https://x.example/i.png"},
             "cache_control": marker},
        ], "cache_control": tool_marker},
        {"role": "tool", "tool_call_id": "c2", "content": ""},
    ], "tools": [{"type": "function", "function": {"name": "f"},
                  "cache_control": marker}]}, "m")
    assert body["tools"] == [{"name": "f", "input_schema":
                              {"type": "object", "properties": {}},
                              "cache_control": marker}]
    assert body["messages"][0]["content"] == [
        {"type": "text", "text": "look", "cache_control": marker},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": "AAA"}, "cache_control": marker},
        {"type": "text", "text": "", "cache_control": marker},
    ]
    assert body["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "think", "signature": "coding2api"},
        {"type": "tool_use", "id": "c1", "name": "f", "input": {},
         "cache_control": marker},
    ]
    assert body["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": [
            {"type": "text", "text": "res", "cache_control": marker},
            {"type": "image", "source": {"type": "url",
                                         "url": "https://x.example/i.png"},
             "cache_control": marker},
        ], "cache_control": tool_marker},
        {"type": "tool_result", "tool_use_id": "c2", "content": ""},
    ]


def test_stream_reads_thinking_tokens():
    events = _events(
        '{"type":"message_start","message":{"usage":{"output_tokens":4,'
        '"output_tokens_details":{"thinking_tokens":2}}}}',
        '{"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":9}}',
        '{"type":"message_stop"}')
    assert events[0].usage.reasoning_tokens == 2
    assert events[0].usage.output_tokens == 9
    # 非对象 details / 非整数值 → 未知（不推算）
    for details in ('"junk"', '{"thinking_tokens":"x"}'):
        bad = _events(
            '{"type":"message_start","message":{"usage":'
            '{"output_tokens_details":' + details + '}}}',
            '{"type":"message_stop"}')
        assert bad[0].usage.reasoning_tokens is None


def test_body_drops_blank_text_blocks():
    assert anthropic_body({"messages": [
        {"role": "user", "content": [{"type": "text", "text": ""}]},
    ]}, "m")["messages"] == []


def test_body_tool_calls_skip_junk_and_nameless():
    body = anthropic_body({"messages": [
        {"role": "assistant", "content": "x", "tool_calls": [
            "junk", {"id": "c", "function": {"name": ""}},
            {"function": {"name": "f"}}]},
    ]}, "m")
    assert body["messages"][0]["content"] == [
        {"type": "text", "text": "x"},
        # 无 id 的 tool_call 给占位 id（Anthropic 要求 tool_use.id 非空）
        {"type": "tool_use", "id": "call", "name": "f", "input": {}},
    ]


def test_body_tool_description_skipped_when_not_string():
    body = anthropic_body({"messages": [], "tools": [
        {"type": "function", "function": {"name": "f", "description": 1}}]}, "m")
    assert body["tools"] == [
        {"name": "f", "input_schema": {"type": "object", "properties": {}}}]


def test_body_skips_empty_stop_sequences():
    body = anthropic_body({"messages": [], "stop": ["", 1]}, "m")
    assert "stop_sequences" not in body


# ---------------------------------------------------------------- 流式解析

def test_stream_text_and_usage():
    events = _events(
        '{"type":"message_start","message":{"usage":{"input_tokens":11,'
        '"cache_read_input_tokens":3}}}',
        '{"type":"content_block_start","index":0,"content_block":{"type":"text"}}',
        '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"he"}}',
        '{"type":"content_block_delta","index":0,'
        '"delta":{"type":"thinking_delta","thinking":"hm"}}',
        '{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":""}}',
        '{"type":"content_block_stop","index":0}',
        '{"type":"message_delta","delta":{"stop_reason":"max_tokens"},'
        '"usage":{"output_tokens":7}}',
        '{"type":"message_stop"}',
    )
    assert [e.kind for e in events] == [
        EventKind.CONTENT, EventKind.REASONING, EventKind.USAGE, EventKind.FINISH]
    usage = events[2].usage
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (11, 7, 3)
    assert events[3].finish_reason == "length"


def test_stream_reads_cache_creation_input_tokens():
    """`cache_creation_input_tokens` → `Usage.cache_creation_tokens`（缺失记 None）。"""
    events = _events(
        '{"type":"message_start","message":{"usage":{"input_tokens":11,'
        '"cache_read_input_tokens":0,"cache_creation_input_tokens":9}}}',
        '{"type":"message_stop"}')
    usage = events[0].usage
    assert (usage.input_tokens, usage.cached_tokens,
            usage.cache_creation_tokens) == (11, 0, 9)
    # 上游没报该字段 → None（未上报，不推算）
    events = _events(
        '{"type":"message_start","message":{"usage":{"input_tokens":5}}}',
        '{"type":"message_stop"}')
    assert events[0].usage.cache_creation_tokens is None
    # 非整数值同样当未知
    events = _events(
        '{"type":"message_start","message":{"usage":'
        '{"input_tokens":5,"cache_creation_input_tokens":"x"}}}',
        '{"type":"message_stop"}')
    assert events[0].usage.cache_creation_tokens is None


@pytest.mark.parametrize(("reason", "expected"), [
    ("end_turn", "stop"),
    ("stop_sequence", "stop"),
    ("tool_use", "tool_calls"),
    ("pause_turn", "stop"),
])
def test_stream_stop_reason_mapping(reason, expected):
    events = _events(
        '{"type":"message_delta","delta":{"stop_reason":"' + reason + '"}}',
        '{"type":"message_stop"}')
    assert events[1].finish_reason == expected


def test_stream_without_stop_reason_or_usage_defaults():
    """`message_stop` 一定给一个收尾信号：缺 stop_reason 时按 `stop`。"""
    events = _events('{"type":"message_stop"}')
    assert events[0].kind is EventKind.USAGE
    usage = events[0].usage
    assert (usage.input_tokens, usage.output_tokens, usage.cached_tokens) == (
        None, None, None)
    assert events[1].finish_reason == "stop"


def test_stream_tool_use_accumulates_partial_json():
    events = _events(
        '{"type":"content_block_start","index":0,'
        '"content_block":{"type":"tool_use","id":"toolu_1","name":"f"}}',
        '{"type":"content_block_delta","index":0,'
        '"delta":{"type":"input_json_delta","partial_json":"{\\"a\\":"}}',
        '{"type":"content_block_delta","index":0,'
        '"delta":{"type":"input_json_delta","partial_json":"1}"}}',
        '{"type":"content_block_stop","index":0}',
    )
    assert len(events) == 1
    call = events[0].tool_calls[0]
    assert call["id"] == "toolu_1"
    assert call["function"] == {"name": "f", "arguments": '{"a":1}'}


def test_stream_tool_use_without_arguments_defaults_to_empty_object():
    events = _events(
        '{"type":"content_block_start","index":0,"content_block":{"type":"tool_use"}}',
        '{"type":"content_block_stop","index":0}',
    )
    assert events[0].tool_calls[0]["id"] == "call"
    assert events[0].tool_calls[0]["function"] == {"name": "", "arguments": '{}'}


def test_stream_parallel_tool_use_keeps_every_call():
    """并行工具调用交错下发：各块独立累积、各自 index，不能互相吞掉。"""
    events = _events(
        '{"type":"content_block_start","index":1,'
        '"content_block":{"type":"tool_use","id":"toolu_a","name":"a"}}',
        '{"type":"content_block_start","index":2,'
        '"content_block":{"type":"tool_use","id":"toolu_b","name":"b"}}',
        '{"type":"content_block_delta","index":1,'
        '"delta":{"type":"input_json_delta","partial_json":"{\\"x\\":"}}',
        '{"type":"content_block_delta","index":2,'
        '"delta":{"type":"input_json_delta","partial_json":"{\\"y\\":"}}',
        '{"type":"content_block_delta","index":1,'
        '"delta":{"type":"input_json_delta","partial_json":"1}"}}',
        '{"type":"content_block_delta","index":2,'
        '"delta":{"type":"input_json_delta","partial_json":"2}"}}',
        '{"type":"content_block_stop","index":1}',
        '{"type":"content_block_stop","index":2}',
    )
    assert len(events) == 2
    first, second = (event.tool_calls[0] for event in events)
    assert (first["index"], first["id"], first["function"]) == (
        0, "toolu_a", {"name": "a", "arguments": '{"x":1}'})
    assert (second["index"], second["id"], second["function"]) == (
        1, "toolu_b", {"name": "b", "arguments": '{"y":2}'})


def test_stream_tool_use_without_block_index_uses_shared_slot():
    """缺 `index` 的帧（非标准上游）仍能累积：落到同一个 `None` 槽。"""
    events = _events(
        '{"type":"content_block_start",'
        '"content_block":{"type":"tool_use","id":"toolu_1","name":"f"}}',
        '{"type":"content_block_delta",'
        '"delta":{"type":"input_json_delta","partial_json":"{}"}}',
        '{"type":"content_block_stop"}',
    )
    assert events[0].tool_calls[0]["function"] == {"name": "f", "arguments": "{}"}


def test_stream_partial_json_without_tool_is_dropped():
    """`input_json_delta` 出现在没有 tool_use 块的流里：丢掉而不是崩。"""
    assert _events(
        '{"type":"content_block_delta","index":0,'
        '"delta":{"type":"input_json_delta","partial_json":"{}"}}') == []


def test_stream_ignores_noise_frames():
    assert _events(
        "", "[DONE]", '{"type":"ping"}', '{"type":"content_block_stop"}',
        '{"type":"content_block_delta","index":0,"delta":{}}',
        '{"type":"message_start"}',
        '{"type":"content_block_start","index":0,"content_block":{"type":"text"}}',
    ) == []


def test_stream_message_delta_without_reason_or_usage():
    """`message_delta` 不带 stop_reason / usage：只记事，不影响收尾。"""
    events = _events('{"type":"message_delta"}',
                     '{"type":"message_delta","delta":"junk"}',
                     '{"type":"message_stop"}')
    assert events[1].finish_reason == "stop"


def test_stream_error_event():
    events = _events('{"type":"error","error":{"type":"overloaded_error",'
                     '"message":"busy"}}',
                     '{"type":"error","error":{}}')
    assert [e.kind for e in events] == [EventKind.ERROR, EventKind.ERROR]
    assert events[0].error_message == "busy"
    assert events[1].error_message == ""


# ---------------------------------------------------------------- 出站请求

@respx.mock
async def test_request_shape_and_errors():
    route = respx.post(f"{BASE}/v1/messages").mock(
        return_value=httpx.Response(200, text=_sse(
            '{"type":"content_block_delta","index":0,'
            '"delta":{"type":"text_delta","text":"ok"}}',
            '{"type":"message_stop"}')))

    events = [event async for event in _client().stream_chat(
        {"messages": [{"role": "system", "content": "sys"},
                      {"role": "user", "content": "hi"}],
         "max_tokens": 64, "stream": False}, "mini", "sk-x")]

    request = route.calls[0].request
    assert str(request.url) == f"{BASE}/v1/messages"
    assert request.headers["x-api-key"] == "sk-x"
    assert request.headers["anthropic-version"] == "2023-06-01"
    # Anthropic 端只认 x-api-key：多带的 Bearer 会进日志/代理
    assert "authorization" not in request.headers
    sent = json.loads(request.content)
    assert sent["system"] == "sys"
    assert sent["max_tokens"] == 64
    assert sent["stream"] is True
    assert [m["role"] for m in sent["messages"]] == ["user"]
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE,
                                        EventKind.FINISH]


@respx.mock
async def test_request_without_api_key_sends_no_auth_header():
    """无 key 时一个鉴权头都不发（`x-api-key` 只在有 key 时出现）。"""
    route = respx.post(f"{BASE}/v1/messages").mock(
        return_value=httpx.Response(200, text=_sse('{"type":"message_stop"}')))
    [event async for event in _client().stream_chat({"messages": []}, "m")]
    headers = route.calls[0].request.headers
    assert "x-api-key" not in headers and "authorization" not in headers
    assert headers["anthropic-version"] == "2023-06-01"


@pytest.mark.parametrize(("status", "expected"), [
    (401, ErrKind.DEAD),
    (429, ErrKind.SOFT),
    (500, ErrKind.OTHER),
])
@respx.mock
async def test_http_errors_use_shared_classification(status, expected):
    """错误分类复用 `classify_status`：不新增未捕获异常路径。"""
    respx.post(f"{BASE}/v1/messages").mock(
        return_value=httpx.Response(status, content=b'{"error":"x"}'))
    with pytest.raises(UpstreamHTTPError) as caught:
        [event async for event in _client().stream_chat(
            {"messages": []}, "m", "sk-x")]
    assert caught.value.status == status
    assert caught.value.kind() is expected
