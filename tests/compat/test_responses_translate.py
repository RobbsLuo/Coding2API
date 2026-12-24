"""Responses 出口：Event → Responses SSE 帧翻译与 completion_to_response。"""

from __future__ import annotations

import json

from src.compat.responses.response import ResponsesStreamTranslator, completion_to_response
from src.provider.base import Event, EventKind, Usage


def _frames(chunks: list[bytes]) -> list[tuple[str, dict]]:
    """把若干字节块里的**全部** SSE 帧摊平（一个块可能含多帧）。"""
    parsed: list[tuple[str, dict]] = []
    for chunk in chunks:
        lines = chunk.decode().split("\n")
        for index, line in enumerate(lines):
            if line.startswith("event: "):
                parsed.append((line[7:], json.loads(lines[index + 1][6:])))
    return parsed

def _translate(events: list[Event], *, custom_tools: frozenset[str] = frozenset()
               ) -> list[tuple[str, dict]]:
    translator = ResponsesStreamTranslator("m", custom_tools=custom_tools)
    chunks: list[bytes] = []
    for event in events:
        chunks.extend(translator.translate(event))
    chunks.extend(translator.finish())
    return _frames(chunks)

def test_translate_text_lifecycle():
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="he"),
        Event(kind=EventKind.CONTENT, content="llo"),
        Event(kind=EventKind.USAGE, usage=Usage(input_tokens=3, output_tokens=2)),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    types = [name for name, _ in frames]
    assert types == [
        "response.created", "response.in_progress", "response.output_item.added",
        "response.content_part.added", "response.output_text.delta",
        "response.output_text.delta", "response.output_text.done",
        "response.content_part.done", "response.output_item.done",
        "response.completed",
    ]
    in_progress = frames[1][1]["response"]
    assert in_progress["status"] == "in_progress"
    assert in_progress["id"] == frames[0][1]["response"]["id"]
    assert [p["sequence_number"] for _, p in frames] == list(range(len(frames)))
    deltas = [p["delta"] for name, p in frames
              if name == "response.output_text.delta"]
    assert deltas == ["he", "llo"]
    completed = frames[-1][1]["response"]
    assert completed["status"] == "completed"
    assert completed["usage"]["total_tokens"] == 5
    assert completed["output"][0]["content"][0]["text"] == "hello"
    assert completed["output"][0]["phase"] == "final_answer"
    assert completed["object"] == "response"
    for key in ("id", "created_at", "model", "output", "parallel_tool_calls",
                "tool_choice", "tools"):
        assert key in completed

def test_translate_reasoning_summary():
    frames = _translate([
        Event(kind=EventKind.REASONING, content="think"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    types = [name for name, _ in frames]
    assert "response.reasoning_summary_text.delta" in types
    assert "response.reasoning_summary_part.added" in types
    assert "response.reasoning_summary_text.done" in types
    assert "response.reasoning_summary_part.done" in types
    item = frames[-1][1]["response"]["output"][0]
    assert item["type"] == "reasoning"
    assert item["summary"][0]["text"] == "think"

def test_translate_tool_calls_accumulate_arguments():
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "call_1", "type": "function",
             "function": {"name": "f", "arguments": ""}}]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": '{"a"'}}]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": ":1}"}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ])
    deltas = [p["delta"] for name, p in frames
              if name == "response.function_call_arguments.delta"]
    assert deltas == ['{"a"', ":1}"]
    done = [p for name, p in frames
            if name == "response.function_call_arguments.done"]
    assert done[0]["arguments"] == '{"a":1}'
    item = frames[-1][1]["response"]["output"][0]
    assert item["type"] == "function_call"
    assert item["call_id"] == "call_1"
    assert item["name"] == "f"
    assert item["arguments"] == '{"a":1}'
    assert item["status"] == "completed"


def test_translate_message_phase_commentary_when_tool_calls():
    """先出正文再出工具调用：message 的 added 不写 phase，done/completed 回填 commentary。"""
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="Checking"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "call_1", "function": {
                "name": "f", "arguments": ""}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ])
    added = [p for name, p in frames
             if name == "response.output_item.added"
             and p["item"]["type"] == "message"][0]
    assert "phase" not in added["item"]
    done = [p for name, p in frames
            if name == "response.output_item.done"
            and p["item"]["type"] == "message"][0]
    assert done["item"]["phase"] == "commentary"
    completed = frames[-1][1]["response"]
    msg = [item for item in completed["output"] if item["type"] == "message"][0]
    assert msg["phase"] == "commentary"
    tool = [item for item in completed["output"]
            if item["type"] == "function_call"][0]
    assert "phase" not in tool


def test_translate_reasoning_only_has_no_phase():
    """reasoning item 不带 phase。"""
    frames = _translate([
        Event(kind=EventKind.REASONING, content="think"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    for name, payload in frames:
        if name in ("response.output_item.added", "response.output_item.done"):
            assert "phase" not in payload["item"]
    completed = frames[-1][1]["response"]
    assert "phase" not in completed["output"][0]


def test_translate_item_ids_unique_with_index_suffix():
    """流式多 item（reasoning + message + tool）：id 带输出下标且互不重复。"""
    frames = _translate([
        Event(kind=EventKind.REASONING, content="hmm"),
        Event(kind=EventKind.CONTENT, content="Checking"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"name": "f", "arguments": ""}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ])
    output = frames[-1][1]["response"]["output"]
    ids = [item["id"] for item in output]
    assert len(ids) == len(set(ids)) == 3
    assert ids[0].startswith("rs_") and ids[0].endswith("_0")
    assert ids[1].startswith("msg_") and ids[1].endswith("_1")
    assert ids[2].startswith("fc_") and ids[2].endswith("_2")
    assert output[2]["call_id"].startswith("call_")
    assert output[2]["call_id"].endswith("_2")


def test_translate_empty_tool_call_id_falls_back_unique():
    """tool call 的 id 为空串 / null 时生成唯一 call_<...> 兜底。"""
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "", "function": {"name": "f", "arguments": ""}},
            {"index": 1, "id": None, "function": {"name": "g", "arguments": ""}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ])
    output = frames[-1][1]["response"]["output"]
    call_ids = [item["call_id"] for item in output]
    assert all(cid.startswith("call_") for cid in call_ids)
    assert len(call_ids) == len(set(call_ids)) == 2
    assert all(item["id"] != item["call_id"] for item in output)


def test_translate_created_response_id_fallback_when_empty():
    """首 chunk 缺 id：response_id 用 resp_<...> 兜底且 created/in_progress 一致。"""
    translator = ResponsesStreamTranslator("m", response_id="")
    frames = _frames(list(translator.translate(
        Event(kind=EventKind.CONTENT, content="x"))) + list(translator.finish()))
    created = frames[0][1]["response"]
    in_progress = frames[1][1]["response"]
    assert created["id"].startswith("resp_")
    assert in_progress["id"] == created["id"] == frames[-1][1]["response"]["id"]


def test_translate_in_progress_emitted_once_before_output():
    """response.in_progress 只在首个输出前发一次，不重复。"""
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="a"),
        Event(kind=EventKind.CONTENT, content="b"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "c1", "function": {"name": "f", "arguments": ""}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ])
    names = [name for name, _ in frames]
    assert names[:3] == ["response.created", "response.in_progress",
                         "response.output_item.added"]
    assert names.count("response.in_progress") == 1

def test_translate_custom_tool_call_restores_input_events():
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "call_p", "type": "function",
             "function": {"name": "apply_patch",
                          "arguments": '{"input": "*** Begin'}}]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": ' Patch"}'}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ], custom_tools=frozenset({"apply_patch"}))
    names = [name for name, _ in frames]
    assert "response.custom_tool_call_input.delta" in names
    assert "response.custom_tool_call_input.done" in names
    assert "response.function_call_arguments.delta" not in names
    assert "response.function_call_arguments.done" not in names
    added = [payload for name, payload in frames
             if name == "response.output_item.added"][0]
    assert added["item"]["type"] == "custom_tool_call"
    assert added["item"]["input"] == ""
    assert added["item"]["name"] == "apply_patch"
    delta = [payload for name, payload in frames
             if name == "response.custom_tool_call_input.delta"][0]
    assert delta["delta"] == "*** Begin Patch"
    done = [payload for name, payload in frames
            if name == "response.custom_tool_call_input.done"][0]
    assert done["input"] == "*** Begin Patch"
    item_done = [payload for name, payload in frames
                 if name == "response.output_item.done"][0]
    assert item_done["item"]["type"] == "custom_tool_call"
    assert item_done["item"]["input"] == "*** Begin Patch"
    assert item_done["item"]["status"] == "completed"
    final_item = frames[-1][1]["response"]["output"][0]
    assert final_item["type"] == "custom_tool_call"
    assert final_item["call_id"] == "call_p"
    assert final_item["input"] == "*** Begin Patch"


def test_translate_custom_tool_invalid_arguments_keeps_raw_input():
    """流式已发 custom added；参数畸形时把原文当 input，不丢模型输出。"""
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "call_p", "function": {
                "name": "apply_patch", "arguments": "not json"}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ], custom_tools=frozenset({"apply_patch"}))
    done = [payload for name, payload in frames
            if name == "response.custom_tool_call_input.done"][0]
    assert done["input"] == "not json"


def test_translate_non_custom_tool_stays_function_call_with_custom_set():
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "call_1", "function": {
                "name": "f", "arguments": "{}"}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ], custom_tools=frozenset({"apply_patch"}))
    names = [name for name, _ in frames]
    assert "response.function_call_arguments.done" in names
    assert "response.custom_tool_call_input.done" not in names
    assert frames[-1][1]["response"]["output"][0]["type"] == "function_call"


def test_translate_reasoning_after_text_reuses_single_item():
    """先正文后思考：created 只发一次，reasoning item 只建一个、逐片累积。"""
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="answer"),
        Event(kind=EventKind.REASONING, content="a"),
        Event(kind=EventKind.REASONING, content="b"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    assert [name for name, _ in frames].count("response.created") == 1
    assert [name for name, _ in frames].count("response.output_item.added") == 2
    reasoning = frames[-1][1]["response"]["output"][1]
    assert reasoning["summary"][0]["text"] == "ab"

def test_stale_events_after_terminate_are_ignored():
    """终止事件之后再来 FINISH / ERROR：不重复发终止事件。"""
    translator = ResponsesStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    list(translator.translate(Event(kind=EventKind.FINISH, finish_reason="stop")))
    list(translator.finish())
    assert translator.done_sent is True
    assert list(translator.translate(Event(kind=EventKind.FINISH,
                                           finish_reason="stop"))) == []
    assert list(translator.translate(Event(kind=EventKind.ERROR,
                                           error_message="late"))) == []
    assert translator.error_frame("late", "invalid_request") == b""

def test_finish_event_defers_terminal_event_until_finish():
    translator = ResponsesStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    assert list(translator.translate(
        Event(kind=EventKind.FINISH, finish_reason="stop"))) == []
    assert translator.done_sent is False
    frames = _frames(list(translator.finish()))
    assert frames[-1][0] == "response.completed"
    assert translator.done_sent is True

def test_usage_after_finish_reaches_completed_response():
    """FINISH 后的 usage-only chunk 必须进入最终 response.completed。"""
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
        Event(kind=EventKind.USAGE, usage=Usage(input_tokens=4, output_tokens=6)),
    ])
    assert frames[-1][0] == "response.completed"
    assert frames[-1][1]["response"]["usage"]["input_tokens"] == 4
    assert frames[-1][1]["response"]["usage"]["output_tokens"] == 6

def test_finish_event_without_usage_still_completes():
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    assert frames[-1][0] == "response.completed"
    assert frames[-1][1]["response"]["output"][0]["content"][0]["text"] == "hi"

def test_error_after_pending_finish_emits_failed():
    translator = ResponsesStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    assert list(translator.translate(
        Event(kind=EventKind.FINISH, finish_reason="stop"))) == []
    frames = _frames(list(translator.translate(
        Event(kind=EventKind.ERROR, error_message="boom"))))
    assert [name for name, _ in frames] == ["response.failed"]
    assert translator.done_sent is True
    assert list(translator.finish()) == []

def test_fail_after_content_keeps_created_single():
    translator = ResponsesStreamTranslator("m")
    list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    frames = _frames(list(translator.translate(
        Event(kind=EventKind.ERROR, error_message="boom"))))
    assert [name for name, _ in frames] == ["response.failed"]

def test_translate_tool_call_without_index_or_id():
    """上游偶发不给 index/id：补稳定位置与合成 id，不能崩。"""
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"function": {"name": "f", "arguments": ""}}]),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    item = frames[-1][1]["response"]["output"][0]
    assert item["type"] == "function_call"
    assert item["call_id"].startswith("call_")
    assert item["name"] == "f"

def test_translate_late_function_name_backfilled():
    frames = _translate([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "id": "c1", "function": {"arguments": '{"a"'}}]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"name": "late", "arguments": ":1}"}}]),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ])
    item = frames[-1][1]["response"]["output"][0]
    assert item["name"] == "late"          # 首个分片没给函数名，后续分片补齐
    assert item["arguments"] == '{"a":1}'  # 两片参数照常拼接

def test_translate_length_is_incomplete():
    frames = _translate([
        Event(kind=EventKind.CONTENT, content="cut"),
        Event(kind=EventKind.FINISH, finish_reason="length"),
    ])
    assert frames[-1][0] == "response.incomplete"
    response = frames[-1][1]["response"]
    assert response["status"] == "incomplete"
    assert response["incomplete_details"] == {"reason": "max_output_tokens"}

def test_translate_content_filter_is_incomplete():
    frames = _translate([Event(kind=EventKind.FINISH, finish_reason="content_filter")])
    assert frames[-1][0] == "response.incomplete"
    assert frames[-1][1]["response"]["incomplete_details"] == {"reason": "content_filter"}

def test_finish_without_upstream_finish_event():
    """上游断流：finish() 补终止事件，客户端不会挂住。"""
    translator = ResponsesStreamTranslator("m")
    chunks = list(translator.translate(Event(kind=EventKind.CONTENT, content="x")))
    chunks.extend(translator.finish())
    frames = _frames(chunks)
    assert frames[-1][0] == "response.completed"
    assert translator.done_sent is True
    # 二次 finish 不重复发
    assert list(translator.finish()) == []

def test_finish_with_no_output_still_terminates():
    frames = _translate([Event(kind=EventKind.FINISH, finish_reason="stop")])
    assert frames[0][0] == "response.created"
    assert frames[-1][0] == "response.completed"
    assert frames[-1][1]["response"]["output"] == []

def test_translate_error_event_becomes_failed():
    frames = _translate([Event(kind=EventKind.ERROR, error_message="boom")])
    assert frames[-1][0] == "response.failed"
    response = frames[-1][1]["response"]
    assert response["status"] == "failed"
    assert response["error"] == {"code": "upstream_error", "message": "boom"}

def test_error_frame_maps_codes_for_codex():
    translator = ResponsesStreamTranslator("m")
    frames = _frames([translator.error_frame("all credentials unavailable",
                                             "no_healthy_credential")])
    assert frames[-1][0] == "response.failed"
    assert frames[-1][1]["response"]["error"]["code"] == "server_is_overloaded"

    other = ResponsesStreamTranslator("m")
    frames = _frames([other.error_frame("nope", "invalid_request")])
    assert frames[-1][1]["response"]["error"]["code"] == "invalid_request"

def test_empty_events_do_not_create_items():
    """空 content 事件不产生任何项；只有 FINISH 时补一个空 completed。"""
    frames = _translate([Event(kind=EventKind.CONTENT)])
    assert [name for name, _ in frames] == [
        "response.created", "response.in_progress", "response.completed"]
    assert frames[-1][1]["response"]["output"] == []

    frames = _translate([Event(kind=EventKind.USAGE, usage=Usage(input_tokens=1,
                                                                 output_tokens=1)),
                         Event(kind=EventKind.FINISH, finish_reason="stop")])
    assert frames[-1][1]["response"]["usage"]["input_tokens"] == 1

def test_keepalive_is_sse_comment():
    """Responses 出口必须用注释帧：该协议没有 ping 事件类型。"""
    from src.engine.sse import SSE_COMMENT

    assert ResponsesStreamTranslator("m").keepalive() is SSE_COMMENT

def test_usage_missing_fields_default_to_zero():
    """usage 必填计数缺省 0；可选明细缺失时不写 key（不伪装成 0 命中）。"""
    frames = _translate([Event(kind=EventKind.USAGE, usage=Usage()),
                         Event(kind=EventKind.FINISH, finish_reason="stop")])
    usage = frames[-1][1]["response"]["usage"]
    assert usage == {"input_tokens": 0, "input_tokens_details": {},
                     "output_tokens": 0, "output_tokens_details": {},
                     "total_tokens": 0}
    # usage 事件完全没有时同样按 0 兜底
    frames = _translate([Event(kind=EventKind.FINISH, finish_reason="stop")])
    assert frames[-1][1]["response"]["usage"] == usage


def test_usage_payload_reported_details_and_cache_creation():
    frames = _translate([Event(kind=EventKind.USAGE, usage=Usage(
        input_tokens=10, output_tokens=4, cached_tokens=0,
        cache_creation_tokens=3, reasoning_tokens=2)),
        Event(kind=EventKind.FINISH, finish_reason="stop")])
    usage = frames[-1][1]["response"]["usage"]
    assert usage == {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 0,
                                 "cache_creation_tokens": 3},
        "output_tokens": 4,
        "output_tokens_details": {"reasoning_tokens": 2},
        "total_tokens": 14,
    }
    # cache_creation_tokens=0 不写该 key
    frames = _translate([Event(kind=EventKind.USAGE, usage=Usage(
        input_tokens=1, output_tokens=1, cache_creation_tokens=0)),
        Event(kind=EventKind.FINISH, finish_reason="stop")])
    assert "cache_creation_tokens" not in frames[-1][1]["response"][
        "usage"]["input_tokens_details"]

def test_completion_to_response_full_message():
    payload = completion_to_response({
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1,
        "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "hi",
            "reasoning_content": "why",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "f", "arguments": ""}}]}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6,
                  "prompt_tokens_details": {"cached_tokens": 1},
                  "completion_tokens_details": {"reasoning_tokens": 1}},
    }, response_id="resp_x", created_at=99)
    assert (payload["id"], payload["created_at"]) == ("resp_x", 99)
    assert payload["status"] == "completed"
    assert payload["incomplete_details"] is None
    assert [item["type"] for item in payload["output"]] == [
        "reasoning", "message", "function_call"]
    assert payload["output"][1]["phase"] == "commentary"
    assert "phase" not in payload["output"][0]
    assert "phase" not in payload["output"][2]
    ids = [item["id"] for item in payload["output"]]
    assert len(ids) == len(set(ids)) == 3
    assert ids[0].startswith("rs_") and ids[0].endswith("_0")
    assert ids[1].startswith("msg_") and ids[1].endswith("_1")
    assert ids[2].startswith("fc_") and ids[2].endswith("_2")
    assert payload["usage"] == {
        "input_tokens": 4, "input_tokens_details": {"cached_tokens": 1},
        "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 1},
        "total_tokens": 6}


def test_completion_to_response_message_phase_final_answer_without_tools():
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"role": "assistant", "content": "done"}}],
    })
    assert payload["output"][0]["phase"] == "final_answer"
    assert payload["output"][0]["id"].startswith("msg_")
    assert payload["output"][0]["id"].endswith("_0")


def test_completion_to_response_usage_omits_missing_details():
    """缺失 / null 的明细不写 key；cache_creation 与顶层别名照常收集。"""
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                  "prompt_tokens_details": {"cached_tokens": None},
                  "completion_tokens_details": {"reasoning_tokens": None}},
    })
    usage = payload["usage"]
    assert usage["input_tokens_details"] == {}
    assert usage["output_tokens_details"] == {}
    assert usage["total_tokens"] == 7

    # 顶层别名 + cache_creation_tokens（details 优先）
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                  "prompt_cache_hit_tokens": 3,
                  "prompt_tokens_details": {"cache_creation_tokens": 2}},
    })
    assert payload["usage"]["input_tokens_details"] == {
        "cached_tokens": 3, "cache_creation_tokens": 2}

    # 顶层 cache_creation_input_tokens 别名，details 缺失时回落
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                  "cache_read_input_tokens": 4,
                  "cache_creation_input_tokens": 1},
    })
    assert payload["usage"]["input_tokens_details"] == {
        "cached_tokens": 4, "cache_creation_tokens": 1}

    # cache_creation_tokens=0 / null 不写；非 int 值忽略
    for created in (0, None, "2", True):
        payload = completion_to_response({
            "model": "m",
            "choices": [{"message": {"content": "x"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "prompt_tokens_details": {"cache_creation_tokens": created,
                                                "cached_tokens": "1"},
                      "completion_tokens_details": {"reasoning_tokens": True}},
        })
        assert payload["usage"]["input_tokens_details"] == {}
        assert payload["usage"]["output_tokens_details"] == {}


def test_completion_to_response_bool_usage_counts_treated_as_missing():
    """bool 型 usage 计数视为缺失，不写成 1/0，也不参与 total。"""
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": True, "completion_tokens": False,
                  "total_tokens": True},
    })
    assert payload["usage"] == {
        "input_tokens": 0, "input_tokens_details": {},
        "output_tokens": 0, "output_tokens_details": {},
        "total_tokens": 0,
    }

    # 正常整数仍保留，bool 项被忽略，total 回退到 prompt+completion
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": False,
                  "total_tokens": True},
    })
    assert payload["usage"]["input_tokens"] == 3
    assert payload["usage"]["output_tokens"] == 0
    assert payload["usage"]["total_tokens"] == 3

    # 显式正常 total_tokens 优先
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                  "total_tokens": 9},
    })
    assert payload["usage"]["total_tokens"] == 9


def test_completion_to_response_tool_call_ids_unique_and_fallback():
    """空 id/call_id：call_id 生成唯一 call_<...>，item id 按输出下标唯一。"""
    payload = completion_to_response({
        "model": "m",
        "choices": [{"message": {"role": "assistant", "content": "c",
                                 "tool_calls": [
                                     {"id": "", "function": {
                                         "name": "f", "arguments": ""}},
                                     {"id": None, "function": {
                                         "name": "g", "arguments": ""}}]}}],
    })
    output = payload["output"]
    ids = [item["id"] for item in output]
    assert len(ids) == len(set(ids)) == 3
    assert ids[0].startswith("msg_") and ids[0].endswith("_0")
    assert ids[1].startswith("fc_") and ids[1].endswith("_1")
    assert ids[2].startswith("fc_") and ids[2].endswith("_2")
    call_ids = [output[1]["call_id"], output[2]["call_id"]]
    assert all(cid.startswith("call_") for cid in call_ids)
    assert len(call_ids) == len(set(call_ids)) == 2
    assert output[0]["phase"] == "commentary"

def test_completion_to_response_length_and_missing_usage():
    payload = completion_to_response({
        "model": "m",
        "choices": [{"finish_reason": "length", "message": {"content": None}}],
    })
    assert payload["status"] == "incomplete"
    assert payload["incomplete_details"] == {"reason": "max_output_tokens"}
    assert payload["output"] == []
    assert payload["usage"]["total_tokens"] == 0

def test_completion_to_response_content_filter():
    payload = completion_to_response({
        "choices": [{"finish_reason": "content_filter", "message": {}}]})
    assert payload["incomplete_details"] == {"reason": "content_filter"}

def test_completion_to_response_tolerates_bad_tool_call_entries():
    payload = completion_to_response({"choices": [{"message": {
        "tool_calls": [None, {"id": "c1"}]}}]})
    item = payload["output"][0]
    assert item["call_id"] == "c1"
    assert item["name"] == "" and item["arguments"] == ""


def test_completion_to_response_restores_custom_tool_call():
    payload = completion_to_response({
        "choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_p", "type": "function",
                            "function": {"name": "apply_patch",
                                         "arguments": '{"input": "*** Patch"}'}}]}}],
    }, custom_tools=frozenset({"apply_patch"}))
    item = payload["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["call_id"] == "call_p"
    assert item["name"] == "apply_patch"
    assert item["input"] == "*** Patch"
    assert item["status"] == "completed"
    assert "arguments" not in item


def test_completion_to_response_custom_bad_arguments_falls_back_to_function():
    """非流式参数非法 / 缺 input / 非字符串：回落 function_call 保住原文。"""
    for arguments in ("not json", "{}", '{"input": 5}', ""):
        payload = completion_to_response({
            "choices": [{"message": {"tool_calls": [{
                "id": "call_p", "function": {"name": "apply_patch",
                                             "arguments": arguments}}]}}],
        }, custom_tools=frozenset({"apply_patch"}))
        item = payload["output"][0]
        assert item["type"] == "function_call"
        assert item["arguments"] == arguments


def test_completion_to_response_custom_non_string_arguments_fallback():
    payload = completion_to_response({
        "choices": [{"message": {"tool_calls": [
            {"id": "call_p", "function": {"name": "apply_patch",
                                          "arguments": 5}}]}}],
    }, custom_tools=frozenset({"apply_patch"}))
    assert payload["output"][0]["type"] == "function_call"
    assert payload["output"][0]["arguments"] == 5
