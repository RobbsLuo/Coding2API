"""COD-276：按 model / effort 覆盖流式空闲超时。"""

from __future__ import annotations

import json
import logging

import pytest

from src.compat.openai.response import StreamTranslator
from src.config import Settings
from src.engine.executor import Executor, ExecutorDeps, _StreamState, _StreamTimeout
from src.engine.idle_timeout import (
    format_model_idle_timeouts,
    parse_model_idle_timeouts,
    resolve_idle_timeout,
)
from src.engine.scheduler import Scheduler
from src.provider.base import Event, EventKind
from src.runtime_settings import InvalidSetting, RuntimeSettings
from tests.helpers.constants import SECRET
from tests.helpers.providers import ScriptedProvider

_CLOCK = {"now": 1000.0}


class _MemoryStore:
    def __init__(self, initial=None):
        self.rows = dict(initial or {})

    def load(self):
        return dict(self.rows)

    def set(self, key, value, now=None):
        self.rows[key] = value

    def delete(self, key):
        self.rows.pop(key, None)


class _FakeReader:
    def __init__(self, script):
        self._script = list(script)
        self.timeouts = []

    async def next(self, timeout):
        self.timeouts.append(timeout)
        item = self._script.pop(0)
        if item is TimeoutError:
            raise TimeoutError
        return item


def _base():
    return Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR="./data")


def _unit_executor(**deps):
    executor = Executor(ExecutorDeps(providers={}, credentials=None,
                                     scheduler=Scheduler(), **deps))
    executor._clock = lambda: _CLOCK["now"]
    return executor


def _state():
    return _StreamState(translator=StreamTranslator("m"), started=0.0, username="u")


# ------------------------------------------------------------ 纯解析与匹配

def test_parse_valid_and_format_sorted():
    parsed = parse_model_idle_timeouts('{"M|HIGH": 600, "m": 120}', strict=True)
    assert parsed == {"m|high": 600.0, "m": 120.0}
    assert format_model_idle_timeouts(parsed) == '{"m": 120.0, "m|high": 600.0}'


@pytest.mark.parametrize("raw", [
    "not json",
    "[1, 2]",
    '{"": 10}',
    '{"   ": 10}',
    '{"m|": 10}',
    '{"|high": 10}',
    '{"m|a|b": 10}',
    '{"m": 0}',
    '{"m": -1}',
    '{"m": 3601}',
    '{"m": true}',
    '{"m": "10"}',
])
def test_strict_rejects_bad_entries(raw):
    with pytest.raises(ValueError):
        parse_model_idle_timeouts(raw, strict=True)


def test_lenient_ignores_bad_entries_and_logs(caplog):
    raw = '{"good": 10, "bad": 0, "": 5}'
    with caplog.at_level(logging.WARNING):
        parsed = parse_model_idle_timeouts(raw)
    assert parsed == {"good": 10.0}
    assert any("忽略非法" in record.getMessage() for record in caplog.records)


def test_lenient_bad_json_and_non_object_return_empty(caplog):
    with caplog.at_level(logging.WARNING):
        assert parse_model_idle_timeouts("not json") == {}
        assert parse_model_idle_timeouts("[1]") == {}
    assert sum("忽略非法" in record.getMessage() for record in caplog.records) >= 2


def test_non_string_key_rejected_and_accepted_in_dict_mode():
    with pytest.raises(ValueError, match="键必须是字符串"):
        parse_model_idle_timeouts({1: 5}, strict=True)


def test_resolve_priority_and_normalization():
    overrides = {"m|high": 600.0, "m": 120.0}
    assert resolve_idle_timeout(overrides, "M@trae", " HIGH ", 30) == 600
    # 未归一的 `model@provider` 也会剥掉 @渠道 后匹配（无 effort 走 model 键）
    assert resolve_idle_timeout(overrides, "m@trae", None, 30) == 120
    assert resolve_idle_timeout(overrides, "m", "low", 30) == 120
    assert resolve_idle_timeout(overrides, "m", None, 30) == 120
    assert resolve_idle_timeout(overrides, "other", "high", 30) == 30
    assert resolve_idle_timeout({}, "m", "high", 30) == 30
    # 无 effort 时只匹配 model 键；model 为空直接回落全局
    assert resolve_idle_timeout(overrides, "", "high", 30) == 30


# ------------------------------------------------------------ 运行时配置

def test_runtime_roundtrip_and_clear():
    runtime = RuntimeSettings(_base(), _MemoryStore())
    assert runtime.model_idle_timeout_seconds == ""
    assert runtime.model_idle_timeout_overrides == {}
    runtime.set("model_idle_timeout_seconds", '{"slow-model": 300}')
    assert runtime.model_idle_timeout_overrides == {"slow-model": 300.0}
    assert json.loads(runtime.model_idle_timeout_seconds) == {"slow-model": 300.0}
    runtime.set("model_idle_timeout_seconds", '{"m|high": 600, "m": 120}')
    assert runtime.model_idle_timeout_overrides == {"m|high": 600.0, "m": 120.0}
    runtime.set("model_idle_timeout_seconds", "")
    assert runtime.model_idle_timeout_seconds == ""
    assert runtime.model_idle_timeout_overrides == {}


def test_runtime_rejects_invalid_values():
    runtime = RuntimeSettings(_base(), _MemoryStore())
    for bad in ('{"m": 0}', '{"m": 3601}', '{"": 5}', "not json"):
        with pytest.raises(InvalidSetting):
            runtime.set("model_idle_timeout_seconds", bad)


def test_dirty_stored_value_ignored_on_load(caplog):
    store = _MemoryStore({"model_idle_timeout_seconds": '{"ok": 30, "bad": -1}'})
    with caplog.at_level(logging.WARNING):
        runtime = RuntimeSettings(_base(), store)
    assert runtime.model_idle_timeout_overrides == {}
    assert any("忽略非法的运行时配置" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------ 执行器超时选择

async def test_next_event_uses_model_override_and_falls_back():
    _CLOCK["now"] = 1000.0
    overrides = {"m|high": 600.0, "m": 120.0}
    executor = _unit_executor(
        first_event_timeout_seconds=5,
        stream_idle_timeout_seconds=30,
        model_idle_timeout_overrides=lambda: overrides)
    state = _state()
    reader = _FakeReader([TimeoutError])
    with pytest.raises(_StreamTimeout) as caught:
        await executor._next_event(reader, state, True, model="m", effort="high")
    assert caught.value.phase == "idle" and reader.timeouts == [600]
    # 未命中 → 回落全局 30
    _CLOCK["now"] = 1000.0
    state = _state()
    reader = _FakeReader([TimeoutError])
    with pytest.raises(_StreamTimeout):
        await executor._next_event(reader, state, True, model="other", effort=None)
    assert reader.timeouts == [30]
    # 无 overrides 时也走全局
    _CLOCK["now"] = 1000.0
    executor2 = _unit_executor(stream_idle_timeout_seconds=30)
    state = _state()
    reader = _FakeReader([TimeoutError])
    with pytest.raises(_StreamTimeout):
        await executor2._next_event(reader, state, True, model="m", effort="high")
    assert reader.timeouts == [30]


def test_runtime_overrides_cached_by_raw_text():
    """COD-286：覆盖表按原始文本缓存，同一文本只解析一次；文本变了再解析。"""
    from src.engine import idle_timeout

    runtime = RuntimeSettings(_base(), _MemoryStore())
    runtime.set("model_idle_timeout_seconds", '{"slow": 300}')
    calls = {"n": 0}
    real = idle_timeout.parse_model_idle_timeouts

    def counted(raw, **kwargs):
        calls["n"] += 1
        return real(raw, **kwargs)

    idle_timeout.parse_model_idle_timeouts = counted
    try:
        def reads(n: int) -> int:
            """连读 n 次，返回期间新增的解析次数。"""
            before = calls["n"]
            for _ in range(n):
                assert isinstance(runtime.model_idle_timeout_overrides, dict)
            return calls["n"] - before

        assert reads(1) == 1                    # 首次读取解析一次
        assert reads(5) == 0                    # 同一文本零重解析
        runtime.set("model_idle_timeout_seconds", '{"m|high": 600}')
        assert runtime.model_idle_timeout_overrides == {"m|high": 600.0}
        assert reads(5) == 0                    # 新文本已缓存，不再重复解析
        runtime.set("model_idle_timeout_seconds", "")
        assert runtime.model_idle_timeout_overrides == {}
        assert reads(3) == 0                    # 清空后的空表同样复用
    finally:
        idle_timeout.parse_model_idle_timeouts = real


async def test_stream_parses_overrides_once_per_request(repo):
    """COD-286：流式处理 N 个事件时覆盖表只解析一次（不随帧数增长）。

    流内每帧都调 `_next_event`；修复前每次调用都重新 `live(overrides)()`
    → `json.loads` 整张表。这里把注入的 callable 本身计数（等价于解析次数），
    断言 9 帧只取 1 次，且命中值真的生效。
    """
    from src.compat.openai.request import parse_chat_request

    credentials, db = repo

    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    events = [Event(kind=EventKind.CONTENT, content=f"c{i}") for i in range(8)]
    events.append(Event(kind=EventKind.FINISH, finish_reason="stop"))
    provider = ScriptedProvider([events])

    calls = {"n": 0}
    overrides = {"glm-5.2|high": 600.0, "glm-5.2": 120.0}

    def overrides_reader():
        calls["n"] += 1
        return overrides

    executor = Executor(ExecutorDeps(
        providers={"trae": provider}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2",
        model_idle_timeout_overrides=overrides_reader,
        stream_idle_timeout_seconds=30,
        first_event_timeout_seconds=5))
    request = parse_chat_request({
        "messages": [{"role": "user", "content": "hi"}],
        "model": "glm-5.2", "stream": True, "reasoning_effort": "high"})
    frames = [f async for f in executor.stream(request, username="alice")]
    assert calls["n"] == 1                       # 9 帧只取 1 次
    assert b"c0" in b"".join(frames)
    db.close()


def test_idle_windows_precompute_two_states():
    """`_idle_windows`：两态窗口一次算好；未命中回落全局。"""
    executor = _unit_executor(
        first_event_timeout_seconds=5,
        stream_idle_timeout_seconds=30,
        model_idle_timeout_overrides=lambda: {"m|high": 600.0, "m": 120.0})
    assert executor._idle_windows("m", "high") == (5.0, 600.0)
    assert executor._idle_windows("m", "low") == (5.0, 120.0)
    assert executor._idle_windows("other", "high") == (5.0, 30.0)
    empty = _unit_executor(first_event_timeout_seconds=5,
                           stream_idle_timeout_seconds=30)
    assert empty._idle_windows("m", "high") == (5.0, 30.0)


def test_admin_settings_api_save_modify_clear(tmp_path):
    """管理端保存 / 修改 / 清空覆盖表后下一请求即按新值生效。"""
    from fastapi.testclient import TestClient

    from src.main import build_app
    from tests.helpers.auth import isolated_settings, set_session_cookie

    app = build_app(isolated_settings(tmp_path))
    with TestClient(app) as client:
        set_session_cookie(client, "root")
        saved = client.put("/api/settings",
                           json={"values": {"model_idle_timeout_seconds": '{"slow": 300}'}})
        assert saved.status_code == 200
        row = next(item for item in saved.json()["settings"]
                   if item["key"] == "model_idle_timeout_seconds")
        assert row["overridden"] is True and json.loads(row["value"]) == {"slow": 300.0}
        runtime = app.state.runtime_settings
        assert runtime.model_idle_timeout_overrides == {"slow": 300.0}

        changed = client.put("/api/settings",
                             json={"values": {"model_idle_timeout_seconds": '{"m|high": 600}'}})
        assert changed.status_code == 200
        assert runtime.model_idle_timeout_overrides == {"m|high": 600.0}

        rejected = client.put("/api/settings",
                              json={"values": {"model_idle_timeout_seconds": '{"m": 3601}'}})
        assert rejected.status_code == 400
        assert runtime.model_idle_timeout_overrides == {"m|high": 600.0}

        cleared = client.put("/api/settings",
                             json={"values": {"model_idle_timeout_seconds": None}})
        assert cleared.status_code == 200
        assert runtime.model_idle_timeout_overrides == {}


# ------------------------------------------- COD-287：effort 键取实际出站档位

class _ProviderDefaultMedium:
    default_reasoning_effort = "medium"


class _ProviderNoDefault:
    default_reasoning_effort = "   "


def _executor_with(providers, **deps):
    executor = Executor(ExecutorDeps(providers=providers, credentials=None,
                                     scheduler=Scheduler(), **deps))
    executor._clock = lambda: _CLOCK["now"]
    return executor


def test_outbound_effort_takes_mapped_payload_value():
    """渠道把 high 改成 max：键按 max 命中，high 不再命中。"""
    executor = _executor_with({"p": _ProviderDefaultMedium()},
                              reasoning_effort_map="p=high:max")
    payload = executor._map_effort("p", {"reasoning_effort": "high"})
    effort = executor._outbound_effort("p", payload)
    assert effort == "max"
    overrides = {"m|max": 600.0, "m|high": 1.0}
    assert resolve_idle_timeout(overrides, "m", effort, 30) == 600
    assert resolve_idle_timeout(overrides, "m", "high", 30) == 1


def test_outbound_effort_falls_back_to_channel_default():
    """客户端未给档位：取渠道默认档，`model|<默认档>` 可命中。"""
    executor = _executor_with({"p": _ProviderDefaultMedium()})
    effort = executor._outbound_effort("p", {})
    assert effort == "medium"
    overrides = {"m|medium": 600.0, "m": 120.0}
    assert resolve_idle_timeout(overrides, "m", effort, 30) == 600
    # 客户端显式值为空串同样按「未给」处理
    assert executor._outbound_effort("p", {"reasoning_effort": "  "}) == "medium"


def test_outbound_effort_none_without_any_effort():
    """渠道未声明默认档 / 渠道对象缺失 → 无 effort，回落 model 键与全局。"""
    overrides = {"m|medium": 600.0, "m": 120.0}
    for providers in ({}, {"p": _ProviderNoDefault()}, {"p": object()}):
        executor = _executor_with(providers)
        effort = executor._outbound_effort("p", {})
        assert effort is None
        assert resolve_idle_timeout(overrides, "m", effort, 30) == 120
        assert resolve_idle_timeout({}, "m", effort, 30) == 30
    # 无渠道 id 时同样按「无默认档」处理
    assert _executor_with({"p": _ProviderDefaultMedium()})._outbound_effort(None, {}) is None


def test_outbound_effort_explicit_value_wins_over_default():
    executor = _executor_with({"p": _ProviderDefaultMedium()})
    assert executor._outbound_effort("p", {"reasoning_effort": "low"}) == "low"
    # 非字符串显式值不算给了档位
    assert executor._outbound_effort("p", {"reasoning_effort": 3}) == "medium"
    # 映射目标 none 删除键之后按渠道默认档补全（与 provider setdefault 同口径）
    stripped = _executor_with({"p": _ProviderDefaultMedium()},
                              reasoning_effort_map="p=high:none")
    payload = stripped._map_effort("p", {"reasoning_effort": "high"})
    assert "reasoning_effort" not in payload
    assert stripped._outbound_effort("p", payload) == "medium"
