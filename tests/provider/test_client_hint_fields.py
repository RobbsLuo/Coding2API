"""出站 chat 体剥离客户端侧提示字段（COD-273）。

`store` / `prompt_cache_retention` 是客户端侧提示键，上游 WorkBuddy 等渠道不认，
留着会被当未知参数拒收。口径：只剥顶层两个键，嵌套对象内同名不动；不含这两个
键的请求出站体逐字段一致；不加开关，仅 debug 记录被剥键名（不记值）。
"""

from __future__ import annotations

import copy
import logging

from src.provider.base import CLIENT_HINT_FIELDS, strip_client_hint_fields


def test_strip_removes_top_level_keys_and_keeps_rest():
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "store": True,
        "prompt_cache_retention": "24h",
        "stream": True,
    }
    before = copy.deepcopy(payload)

    out = strip_client_hint_fields(payload, channel="codebuddy")

    assert out == {"model": "m",
                   "messages": [{"role": "user", "content": "hi"}],
                   "stream": True}
    assert payload == before


def test_strip_only_removes_present_keys():
    payload = {"model": "m", "store": False}
    out = strip_client_hint_fields(payload)
    assert out == {"model": "m"}
    assert payload == {"model": "m", "store": False}


def test_strip_noop_returns_same_object():
    payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    assert strip_client_hint_fields(payload) is payload


def test_strip_leaves_nested_same_name_fields():
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": {"store": True, "prompt_cache_retention": "24h"},
        "tools": [{"type": "function", "function": {"name": "t", "store": 1}}],
    }
    out = strip_client_hint_fields(payload)
    assert out is payload
    assert out["metadata"] == {"store": True, "prompt_cache_retention": "24h"}
    assert out["tools"][0]["function"]["store"] == 1


def test_strip_logs_key_names_only_at_debug(caplog):
    caplog.set_level(logging.DEBUG, logger="src.provider.base")
    payload = {"store": "secret-value", "prompt_cache_retention": "24h"}
    out = strip_client_hint_fields(payload, channel="trae")
    assert out == {}
    records = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(records) == 1
    message = records[0].getMessage()
    for key in CLIENT_HINT_FIELDS:
        assert key in message
    assert "secret-value" not in message and "24h" not in message
    assert "trae" in message
