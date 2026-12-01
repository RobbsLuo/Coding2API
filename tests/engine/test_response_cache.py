"""精确响应缓存：键构造、LRU/TTL 行为与执行器集成的命中/不命中口径。"""

from __future__ import annotations

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import CACHE_HIT_ERROR_TYPE, Executor, ExecutorDeps
from src.engine.response_cache import ResponseCache, cache_key, is_cacheable
from src.engine.scheduler import Scheduler
from src.provider.base import ErrKind, Event, EventKind
from src.request_context import set_api_key_id
from tests.helpers.events import GOOD_EVENTS

GOOD = GOOD_EVENTS


def _request(**extra):
    body = {"messages": [{"role": "user", "content": "hi"}], "model": "glm-5.2"}
    body.update(extra)
    return parse_chat_request(body)


# ------------------------------------------------------------------ 键构造

def test_cache_key_requires_api_key():
    assert cache_key(_request(), None) is None
    assert cache_key(_request(), "") is None


def test_cache_key_ignores_stream_and_key_order():
    plain = parse_chat_request({"model": "glm-5.2", "stream": False,
                                "temperature": 0.2,
                                "messages": [{"role": "user", "content": "hi"}]})
    stream = parse_chat_request({"temperature": 0.2, "model": "glm-5.2",
                                 "messages": [{"role": "user", "content": "hi"}],
                                 "stream": True})
    assert cache_key(plain, "k1") == cache_key(stream, "k1")


def test_cache_key_separates_key_model_and_sampling_fields():
    base = _request()
    assert cache_key(base, "k1") != cache_key(base, "k2")
    assert cache_key(base, "k1") != cache_key(_request(temperature=0.9), "k1")
    assert cache_key(base, "k1") != cache_key(_request(model="glm-5"), "k1")
    assert cache_key(base, "k1") != cache_key(
        _request(tools=[{"type": "function"}]), "k1")


def test_is_cacheable_rejects_tool_calls_and_errors():
    assert is_cacheable(GOOD) is True
    assert is_cacheable([Event(kind=EventKind.CONTENT, content="x")]) is False
    assert is_cacheable([Event(kind=EventKind.ERROR, error_message="boom"),
                         Event(kind=EventKind.FINISH)]) is False
    assert is_cacheable([Event(kind=EventKind.TOOL_CALLS, tool_calls=[]),
                         Event(kind=EventKind.FINISH)]) is False


# ---------------------------------------------------------------- 缓存本体

def test_cache_disabled_by_default_does_nothing():
    cache = ResponseCache()
    cache.put("k", GOOD, 0.0)
    assert cache.get("k", 0.0) is None
    assert cache.stats()["entries"] == 0


def test_cache_hit_expiry_and_clear():
    cache = ResponseCache(enabled=True, ttl_seconds=60, max_entries=4)
    cache.put("k", GOOD, 100.0)
    assert [e.content for e in cache.get("k", 110.0)] == [e.content for e in GOOD]
    assert cache.stats()["hits"] == 1
    # TTL 到期：删除并计未命中
    assert cache.get("k", 160.0) is None
    assert cache.stats()["entries"] == 0
    cache.put("k", GOOD, 0.0)
    cache.clear()
    assert cache.stats()["entries"] == 0


def test_cache_lru_eviction_and_zero_capacity():
    cache = ResponseCache(enabled=True, ttl_seconds=60, max_entries=2)
    cache.put("a", GOOD, 0.0)
    cache.put("b", GOOD, 0.0)
    # 命中 a 把它挪到队尾 → 再放 c 淘汰 b
    assert cache.get("a", 1.0) is not None
    cache.put("c", GOOD, 1.0)
    assert cache.get("b", 2.0) is None
    assert cache.get("a", 2.0) is not None
    assert cache.stats()["entries"] == 2

    # 容量 0 / TTL 0 = 不缓存
    none_cache = ResponseCache(enabled=True, ttl_seconds=60, max_entries=0)
    none_cache.put("a", GOOD, 0.0)
    assert none_cache.get("a", 0.0) is None
    ttl_zero = ResponseCache(enabled=True, ttl_seconds=0, max_entries=5)
    ttl_zero.put("a", GOOD, 0.0)
    assert ttl_zero.get("a", 0.0) is None


def test_cache_put_skips_uncacheable_and_none_key():
    cache = ResponseCache(enabled=True, ttl_seconds=60, max_entries=5)
    cache.put(None, GOOD, 0.0)
    cache.put("k", [Event(kind=EventKind.CONTENT, content="x")], 0.0)
    assert cache.stats()["entries"] == 0


def test_cache_reads_hot_settings_per_call():
    state = {"enabled": False}
    cache = ResponseCache(enabled=lambda: state["enabled"], ttl_seconds=lambda: 60,
                          max_entries=lambda: 5)
    cache.put("k", GOOD, 0.0)
    assert cache.get("k", 0.0) is None
    state["enabled"] = True
    cache.put("k", GOOD, 0.0)
    assert [e.content for e in cache.get("k", 0.0)] == [e.content for e in GOOD]


# --------------------------------------------------------------- 执行器集成

class _Collector:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def record(self, **fields) -> None:
        self.events.append(fields)


class _Streaming:
    id = "codebuddy"

    def __init__(self) -> None:
        self.calls = 0

    async def stream_chat(self, _data, _payload, _model):
        self.calls += 1
        for item in GOOD:
            yield item

    def list_models(self, _data):  # pragma: no cover - 本用例不调用
        return []


def _executor(repo, cache, collector):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    streaming = _Streaming()
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": streaming}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector,
        response_cache=cache))
    return executor, streaming


@pytest.fixture()
def key_ctx():
    """模拟鉴权层写下的 Key 归属（缓存作用域按 Key 隔离）。"""
    set_api_key_id("key-1")
    yield
    set_api_key_id(None)


async def test_complete_hits_cache_without_second_upstream_call(repo, key_ctx):
    collector = _Collector()
    executor, streaming = _executor(
        repo, ResponseCache(enabled=True, ttl_seconds=60, max_entries=8), collector)

    first = await executor.complete(_request(), username="alice")
    second = await executor.complete(_request(), username="alice")

    assert streaming.calls == 1
    assert second["choices"][0]["message"]["content"] == \
        first["choices"][0]["message"]["content"]
    hit = collector.events[-1]
    assert hit["error_type"] == CACHE_HIT_ERROR_TYPE
    assert hit["cache_hit"] is True
    # 计费口径：命中不落 token / credit / 成本（上游未被调用）
    assert hit.get("input_tokens") is None and hit.get("output_tokens") is None
    assert hit.get("credit") is None
    assert not collector.events[0].get("cache_hit")


async def test_stream_hit_replays_sse_before_touching_upstream(repo, key_ctx):
    collector = _Collector()
    executor, streaming = _executor(
        repo, ResponseCache(enabled=True, ttl_seconds=60, max_entries=8), collector)

    async for _frame in executor.stream(_request(stream=True), username="alice"):
        pass
    frames = [frame async for frame in executor.stream(_request(stream=True),
                                                       username="alice")]

    assert streaming.calls == 1
    assert b"[DONE]" in frames[-1]
    assert any(b'"content"' in frame for frame in frames)
    assert collector.events[-1]["error_type"] == CACHE_HIT_ERROR_TYPE


async def test_stream_and_complete_share_the_same_cache(repo, key_ctx):
    executor, streaming = _executor(
        repo, ResponseCache(enabled=True, ttl_seconds=60, max_entries=8), _Collector())

    await executor.complete(_request(), username="alice")
    frames = [frame async for frame in executor.stream(_request(stream=True),
                                                       username="alice")]
    assert streaming.calls == 1
    assert b"[DONE]" in frames[-1]


async def test_disabled_cache_keeps_upstream_calls_and_no_writes(repo, key_ctx):
    collector = _Collector()
    executor, streaming = _executor(repo, ResponseCache(), collector)

    await executor.complete(_request(), username="alice")
    await executor.complete(_request(), username="alice")

    assert streaming.calls == 2
    assert all(not event.get("cache_hit") for event in collector.events)
    assert all(event.get("error_type") != CACHE_HIT_ERROR_TYPE
               for event in collector.events)


async def test_no_api_key_never_uses_cache(repo):
    set_api_key_id(None)
    executor, streaming = _executor(
        repo, ResponseCache(enabled=True, ttl_seconds=60, max_entries=8), _Collector())

    await executor.complete(_request(), username="alice")
    await executor.complete(_request(), username="alice")
    assert streaming.calls == 2


async def test_failed_and_tool_call_responses_are_not_cached(repo, key_ctx):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})

    class Tools:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Tools.calls += 1
            yield Event(kind=EventKind.TOOL_CALLS,
                        tool_calls=[{"index": 0, "id": "c1", "type": "function",
                                     "function": {"name": "f", "arguments": ""}}])
            yield Event(kind=EventKind.FINISH, finish_reason="tool_calls")

        def list_models(self, _data):  # pragma: no cover - 本用例不调用
            return []

    tools = Tools()
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": tools}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=_Collector(),
        response_cache=ResponseCache(enabled=True, ttl_seconds=60, max_entries=8)))

    await executor.complete(_request(), username="alice")
    await executor.complete(_request(), username="alice")
    assert tools.calls == 2


async def test_stream_error_response_is_not_cached(repo, key_ctx):
    credentials, _db = repo

    class Boom:
        id = "codebuddy"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, _data, _payload, _model):
            self.calls += 1
            yield Event(kind=EventKind.ERROR, error_message="boom",
                        error_kind=ErrKind.SOFT)
            if self.calls == 1:
                raise RuntimeError("upstream refused")

        def list_models(self, _data):  # pragma: no cover - 本用例不调用
            return []

    boom = Boom()
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": boom}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=_Collector(),
        response_cache=ResponseCache(enabled=True, ttl_seconds=60, max_entries=8)))
    with pytest.raises(RuntimeError):
        await executor.complete(_request(), username="alice")
    # 失败尝试不写缓存（is_cacheable 拒掉错误事件）
    assert executor._cache_get(
        executor._cache_key(_request())) is None


async def test_stream_hit_finishes_a_sink_that_does_not_close_on_finish(repo, key_ctx):
    """命中重放时，若出口的 translate(FINISH) 不自带收尾，`finish()` 必须补上。

    默认 chat 出口的 `translate(FINISH)` 会顺手写 `[DONE]`（`finish()` 空转），
    但 `/v1/responses` 这类注入的 sink 由调用方持有、可能只在 `finish()` 收尾；
    命中重放若漏掉这一层，客户端会一直等终帧。
    """
    executor, streaming = _executor(
        repo, ResponseCache(enabled=True, ttl_seconds=60, max_entries=8), _Collector())
    async for _frame in executor.stream(_request(stream=True), username="alice"):
        pass

    class Sink:
        usage = None
        done_sent = False

        def translate(self, _event):
            return iter(())

        def finish(self):
            yield b"finished\n\n"

        def error_frame(self, message, code):  # pragma: no cover - 本用例不调用
            return b""

        def keepalive(self):  # pragma: no cover - 本用例不调用
            return b""

    frames = [frame async for frame in executor.stream(
        _request(stream=True), username="alice", translator=Sink())]
    assert frames == [b"finished\n\n"]
    assert streaming.calls == 1
