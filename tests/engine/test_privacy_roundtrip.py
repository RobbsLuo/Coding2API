"""出站脱敏占位符往返（`engine/privacy.py`）：映射表、还原、流式跨 chunk。"""

from __future__ import annotations

import pytest

from src.engine import privacy
from src.provider.base import Event, EventKind


async def _events(items):
    for item in items:
        yield item


async def _collect(stream):
    return [event async for event in stream]


def test_placeholder_table_reuses_and_suffixes_conflicts():
    table = privacy.PlaceholderTable()
    table.note("已有 {{EMAIL_0001}} 字面量")
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "a@b.com 和 a@b.com 手机 13800138000"},
    ]}]}
    out, hits = privacy.redact_payload(body, "email,cn_mobile", table=table)
    text = out["messages"][0]["content"][0]["text"]
    assert hits == 3
    # 原值冲突：追加序号后缀，避免误还原；同原值复用同一占位符
    assert text == "{{EMAIL_0001_2}} 和 {{EMAIL_0001_2}} 手机 {{CN_MOBILE_0002}}"
    assert privacy.restore_text(text, table) == (
        "a@b.com 和 a@b.com 手机 13800138000")
    # 未知占位符原样透传
    assert privacy.restore_text("{{EMAIL_9999}} {{OTHER}}", table) == (
        "{{EMAIL_9999}} {{OTHER}}")


def test_placeholder_table_limit_falls_back_to_one_way():
    table = privacy.PlaceholderTable(limit=1)
    out, hits = privacy.redact_payload(
        {"messages": [{"role": "user", "content": "a@b.com c@d.com"}]},
        "email", table=table)
    assert hits == 2
    assert out["messages"][0]["content"] == "{{EMAIL_0001}} [email]"


def test_redact_payload_with_table_handles_string_and_tools():
    table = privacy.PlaceholderTable()
    body = {
        "messages": [{"role": "user", "content": "a@b.com"},
                     {"role": "user", "content": None}],
        "tools": [{"function": {"description": "联系 a@b.com"}}],
    }
    out, hits = privacy.redact_payload(body, "email", table=table)
    assert hits == 2
    assert out["messages"][0]["content"] == "{{EMAIL_0001}}"
    assert out["tools"][0]["function"]["description"] == "联系 {{EMAIL_0001}}"


async def test_restorer_holds_partial_placeholders_across_chunks():
    table = privacy.PlaceholderTable()
    privacy.redact_payload(
        {"messages": [{"role": "user", "content": "a@b.com"}]},
        "email", table=table)
    restorer = privacy.Restorer(table)
    # 占位符未闭合：先缓冲，前缀照常放行
    assert restorer.feed("前缀 {{EMA") == "前缀 "
    assert restorer.feed("IL_0001}} 尾") == "a@b.com 尾"
    # 单个 "{" 也缓冲，等下一片确认是否占位符开头
    assert restorer.feed("孤立 {") == "孤立 "
    assert restorer.feed("不是占位符") == "{不是占位符"
    assert restorer.feed("普通文本") == "普通文本"
    # 未闭合的缓冲在 flush 时原样交出
    assert restorer.feed("{{EMAIL_0001") == ""
    assert restorer.flush() == "{{EMAIL_0001"


async def test_restore_stream_covers_content_reasoning_tool_calls_and_flush():
    table = privacy.PlaceholderTable()
    privacy.redact_payload(
        {"messages": [{"role": "user", "content": "a@b.com"}]},
        "email", table=table)
    events = [
        Event(kind=EventKind.CONTENT, content="{{EMA"),
        Event(kind=EventKind.CONTENT, content="IL_0001}} ok"),
        Event(kind=EventKind.REASONING, content="想 {{EMAIL_"),
        Event(kind=EventKind.REASONING, content="0001}}"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"name": "f", "arguments": '{"e":"{{EM'}},
            {"index": 1, "function": {"name": "g", "arguments": {}}},
            {"index": 2, "function": {"name": "h", "arguments": ""}},
        ]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": 'AIL_0001}}"}'}},
            {"id": "call_x", "function": {"arguments": "{{EMAIL_0001}}"}},
        ]),
        Event(kind=EventKind.USAGE),
    ]
    out = await _collect(privacy.restore_stream(_events(events), table))
    content = "".join(e.content for e in out
                      if e.kind is EventKind.CONTENT and e.content)
    reasoning = "".join(e.content for e in out
                        if e.kind is EventKind.REASONING and e.content)
    assert content == "a@b.com ok"
    assert reasoning == "想 a@b.com"
    joined_args: dict[int, str] = {}
    for event in out:
        if event.kind is not EventKind.TOOL_CALLS or not event.tool_calls:
            continue
        for tc in event.tool_calls:
            args = tc["function"].get("arguments")
            if isinstance(args, str):
                idx = tc.get("index", -1)
                joined_args[idx] = joined_args.get(idx, "") + args
    assert joined_args[0] == '{"e":"a@b.com"}'
    assert joined_args[2] == ""
    assert any(e.kind is EventKind.USAGE for e in out)
    # flush 未闭合占位符：不丢内容，原样交出（含按 id 归并的 tool_call 尾巴）
    tail = await _collect(privacy.restore_stream(_events([
        Event(kind=EventKind.CONTENT, content="{{EMAIL_0001"),
        Event(kind=EventKind.REASONING, content="想 {{EMAIL"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"id": "call_x", "function": {"arguments": '{"e":"{{EM'}},
        ]),
    ]), table))
    kinds = [e.kind for e in tail]
    assert EventKind.CONTENT in kinds and EventKind.REASONING in kinds
    tail_args = [tc["function"].get("arguments") for e in tail
                 if e.kind is EventKind.TOOL_CALLS and e.tool_calls
                 for tc in e.tool_calls]
    assert tail_args == ['{"e":"', "{{EM"]


@pytest.mark.parametrize("raw", ["{{EMAIL_0001", "孤立 {"])
async def test_restore_stream_flushes_buffered_fragment(raw):
    table = privacy.PlaceholderTable()
    out = await _collect(privacy.restore_stream(
        _events([Event(kind=EventKind.CONTENT, content=raw)]), table))
    assert "".join(e.content or "" for e in out) == raw


async def test_restore_stream_skips_tool_call_while_buffering():
    table = privacy.PlaceholderTable()
    privacy.redact_payload(
        {"messages": [{"role": "user", "content": "a@b.com"}]},
        "email", table=table)
    out = await _collect(privacy.restore_stream(_events([
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": "{{EMAIL_"}}]),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"arguments": "0001}}"}}]),
    ]), table))
    assert [tc["function"]["arguments"] for e in out
            if e.kind is EventKind.TOOL_CALLS and e.tool_calls
            for tc in e.tool_calls] == ["a@b.com"]
