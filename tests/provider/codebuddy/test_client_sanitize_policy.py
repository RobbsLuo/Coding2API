"""出站清洗在客户端里的接入：自定义规则生效、渠道策略热更、渠道隔离。

规则表本身的解析 / 校验见 `test_sanitize_rules.py`；这里只守「客户端怎么用
它」——出站正文按生效表改写、开关优先级、以及未配置时逐字节不变。
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from src.provider.codebuddy.client import (
    CHANNEL_MARKERS,
    CodeBuddyClient,
    CodeBuddyCredential,
    sanitize_channel_markers,
)
from src.provider.codebuddy.sanitize import SanitizePolicy, SanitizeRule
from tests.provider.codebuddy._support import fixture


def _fresh_payload(text: str) -> dict:
    return {"messages": [
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": text},
        {"role": "user", "content": "hi"},
    ]}


def _capture_client(policy=None, *, sanitize_markers=True, captured=None):
    """造一个把出站体记进 `captured` 的 client（策略按调用时现读）。"""
    box = captured if captured is not None else {}

    def handler(request: httpx.Request) -> httpx.Response:
        box["body"] = json.loads(request.read())
        return httpx.Response(200, text=fixture("chat-basic.sse"))

    client = CodeBuddyClient(
        stream_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        short_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        sanitize_markers=sanitize_markers,
        sanitize_policy=policy,
    )
    return client, box


async def _send(client, payload: dict, *, sanitize=None):
    credential = CodeBuddyCredential(bearer_token="t", sanitize_markers=sanitize)
    _ = [e async for e in client.stream_chat(
        credential, payload, "m", sanitize_markers=sanitize)]


# ------------------------------------------------------- 自定义规则生效


async def test_custom_rule_replaces_new_fingerprint_without_release():
    """新增指纹由自定义规则覆盖：不必发版，下一请求即生效（issue #327）。"""
    def policy():
        return SanitizePolicy(rules=(SanitizeRule(source="NEW-FP", target=""),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload("带 NEW-FP 与内置 " + CHANNEL_MARKERS[0]))
    out = captured["body"]["messages"][1]["content"]
    assert "NEW-FP" not in out
    assert "内置 [external-client-identity]" in out


async def test_custom_rule_overrides_builtin_target():
    """同名覆盖内置规则：改写值可换（如上游改判时改成别的占位）。"""
    builtin = CHANNEL_MARKERS[1]
    def policy():
        return SanitizePolicy(rules=(SanitizeRule(source=builtin, target="[x]"),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload(f"前 {builtin} 后"))
    assert captured["body"]["messages"][1]["content"] == "前 [x] 后"


async def test_custom_rule_can_disable_builtin_rule():
    """`to: null` 停用内置规则：原句透传（逐字节不变）。"""
    builtin = CHANNEL_MARKERS[2]
    def policy():
        return SanitizePolicy(
        rules=(SanitizeRule(source=builtin, target=None),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload(builtin))
    assert captured["body"]["messages"][1]["content"] == builtin


async def test_custom_strip_paragraph_rule_drops_matching_paragraph():
    """自定义摘段规则同样生效（`action=strip_paragraph` 可热加）。"""
    def policy():
        return SanitizePolicy(rules=(
        SanitizeRule(source="agent-x guide", target=None, action="strip_paragraph",
                     match="always use the wrapper", strong=True),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload(
        "keep this persona\n\nthe agent-x guide says always use the wrapper\n\ntail"))
    out = captured["body"]["messages"][1]["content"]
    assert "agent-x guide" not in out
    assert "keep this persona" in out and "tail" in out


# ------------------------------------------------------------ 开关优先级


async def test_policy_enabled_overrides_global_default():
    """渠道策略 `enabled` 压过全局 env 默认；凭证级显式值仍压过渠道策略。"""
    def off():
        return SanitizePolicy(enabled=False)
    client, captured = _capture_client(off, sanitize_markers=True)
    await _send(client, _fresh_payload(CHANNEL_MARKERS[0]))
    assert captured["body"]["messages"][1]["content"] == CHANNEL_MARKERS[0]

    def on():
        return SanitizePolicy(enabled=True)
    client, captured = _capture_client(on, sanitize_markers=False)
    await _send(client, _fresh_payload(CHANNEL_MARKERS[0]))
    assert captured["body"]["messages"][1]["content"] == "[external-client-identity]"

    # 凭证级 True 压过渠道策略的关闭
    client, captured = _capture_client(off, sanitize_markers=False)
    await _send(client, _fresh_payload(CHANNEL_MARKERS[0]), sanitize=True)
    assert captured["body"]["messages"][1]["content"] == "[external-client-identity]"


async def test_policy_enabled_none_falls_back_to_global_default():
    """`enabled` 缺省（None）= 跟随全局；规则照常生效。"""
    def policy():
        return SanitizePolicy(rules=(SanitizeRule(source="NEW-FP", target=""),))
    client, captured = _capture_client(policy, sanitize_markers=True)
    await _send(client, _fresh_payload("NEW-FP"))
    assert captured["body"]["messages"][1]["content"] == ""

    client, captured = _capture_client(policy, sanitize_markers=False)
    await _send(client, _fresh_payload("NEW-FP"))
    assert captured["body"]["messages"][1]["content"] == "NEW-FP"


async def test_callable_global_default_is_read_per_request():
    """全局默认可以是取值器（热更 env 之外的来源）：每次请求现读。"""
    state = {"on": True}
    client, captured = _capture_client(
        lambda: SanitizePolicy(), sanitize_markers=lambda: state["on"])
    await _send(client, _fresh_payload(CHANNEL_MARKERS[0]))
    assert captured["body"]["messages"][1]["content"] == "[external-client-identity]"
    state["on"] = False
    await _send(client, _fresh_payload(CHANNEL_MARKERS[0]))
    assert captured["body"]["messages"][1]["content"] == CHANNEL_MARKERS[0]


async def test_disabled_policy_skips_sanitize_function_entirely(monkeypatch):
    """关闭时清洗函数不被调用：出站正文逐字节不变（零开销、零改写）。"""
    calls: list = []
    original = sanitize_channel_markers

    def spy(body, rules=None):
        calls.append(body)
        return original(body, rules)

    monkeypatch.setattr(
        "src.provider.codebuddy.client.sanitize_channel_markers", spy)
    client, captured = _capture_client(lambda: SanitizePolicy(enabled=False))
    payload = _fresh_payload(CHANNEL_MARKERS[0])
    await _send(client, payload)
    assert calls == []
    assert captured["body"]["messages"][1]["content"] == CHANNEL_MARKERS[0]


async def test_policy_rules_read_per_request_for_hot_reload():
    """策略取值器每请求现读：管理台保存后下一请求即生效，无需重启。"""
    state = {"policy": SanitizePolicy(rules=(SanitizeRule(source="FP1", target=""),))}
    client, captured = _capture_client(lambda: state["policy"])
    await _send(client, _fresh_payload("FP1 FP2"))
    assert captured["body"]["messages"][1]["content"] == " FP2"
    state["policy"] = SanitizePolicy(rules=(SanitizeRule(source="FP2", target=""),))
    await _send(client, _fresh_payload("FP1 FP2"))
    assert captured["body"]["messages"][1]["content"] == "FP1 "


async def test_no_policy_keeps_legacy_behaviour():
    """不传策略：只用内置表，行为与加策略参数前逐字节一致。"""
    client, captured = _capture_client(None)
    await _send(client, _fresh_payload(f"见 {CHANNEL_MARKERS[0]}"))
    assert captured["body"]["messages"][1]["content"] == (
        "见 [external-client-identity]")


async def test_custom_rules_do_not_touch_user_or_parameters():
    """安全边界不变：自定义规则同样只改 system/assistant 正文与工具 description。"""
    def policy():
        return SanitizePolicy(rules=(SanitizeRule(source="FP", target="X"),))
    client, captured = _capture_client(policy)
    payload = {
        "messages": [
            {"role": "system", "content": "FP"},
            {"role": "user", "content": "FP"},
            {"role": "tool", "tool_call_id": "c1", "content": "FP"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "f", "description": "FP",
            "parameters": {"type": "object", "description": "FP"}}}],
    }
    await _send(client, payload)
    body = captured["body"]
    assert body["messages"][0]["content"] == "X"
    assert body["messages"][1]["content"] == "FP"
    assert body["messages"][2]["content"] == "FP"
    function = body["tools"][0]["function"]
    assert function["description"] == "X"
    assert function["parameters"]["description"] == "FP"


async def test_custom_strip_rule_without_strong_marker_is_inert():
    """自定义摘段规则不标 strong 时不单独构成闸门：没有强特征命中就原样放行。

    这是刻意的：摘段会整段删掉 system prompt 的内容，只有管理员显式标
    `strong`（或内置强特征已命中）才动手，避免一条弱短语误伤普通系统提示。
    """
    def policy():
        return SanitizePolicy(rules=(
        SanitizeRule(source="weak anchor", target=None, action="strip_paragraph"),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload("keep\n\nweak anchor here\n\ntail"))
    out = captured["body"]["messages"][1]["content"]
    assert "weak anchor" in out and "keep" in out and "tail" in out


async def test_custom_strip_rule_with_strong_marker_fires():
    """标 `strong` 的自定义摘段规则可独立开门（管理员显式声明的强特征）。"""
    def policy():
        return SanitizePolicy(rules=(
        SanitizeRule(source="strong anchor", target=None, action="strip_paragraph",
                     strong=True),))
    client, captured = _capture_client(policy)
    await _send(client, _fresh_payload("keep\n\nstrong anchor here\n\ntail"))
    out = captured["body"]["messages"][1]["content"]
    assert "strong anchor" not in out and "keep" in out and "tail" in out


async def test_sanitize_info_logs_hit_count(caplog):
    """命中仍要留痕（排障信号），但按 INFO 而非 WARNING（#351）：自定义规则同样计数。"""
    def policy():
        return SanitizePolicy(rules=(SanitizeRule(source="FP", target=""),))
    client, captured = _capture_client(policy)
    with caplog.at_level(logging.INFO):
        await _send(client, _fresh_payload("FP FP"))
    hits = [r for r in caplog.records if "已中和 2 处" in r.getMessage()]
    assert hits and all(r.levelno == logging.INFO for r in hits)


# --------------------------------------------------------------- 规则入口


def test_sanitize_channel_markers_accepts_explicit_rules():
    """`rules=` 直接传生效表（`effective_rules` 的产物）时按它改写。"""
    body = _fresh_payload("A B")
    hits = sanitize_channel_markers(
        body, (SanitizeRule(source="A", target="1"), SanitizeRule(source="B", target="2")))
    assert hits == 2
    assert body["messages"][1]["content"] == "1 2"


def test_sanitize_channel_markers_none_rules_uses_builtin():
    body = _fresh_payload(CHANNEL_MARKERS[0])
    assert sanitize_channel_markers(body, None) == 1
    assert body["messages"][1]["content"] == "[external-client-identity]"


def test_sanitize_with_empty_rules_table_is_noop():
    """空规则表 = 什么都不改（与 `None` 的「用内置」语义刻意区分）。"""
    body = _fresh_payload(CHANNEL_MARKERS[0])
    assert sanitize_channel_markers(body, ()) == 0
    assert body["messages"][1]["content"] == CHANNEL_MARKERS[0]


@pytest.mark.parametrize("target", ["", "[x]"])
def test_replace_rule_with_empty_and_custom_target(target):
    body = _fresh_payload("前 FP 后")
    assert sanitize_channel_markers(
        body, (SanitizeRule(source="FP", target=target),)) == 1
    assert body["messages"][1]["content"] == f"前 {target} 后"
