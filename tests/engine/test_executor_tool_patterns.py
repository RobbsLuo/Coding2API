"""执行引擎出站前清洗 tools 非法 `pattern`（COD-110）。

两个出站载荷装配点（流式 `_stream_loop` / 非流式）都要洗：坏 pattern 会让
上游把整个 tools 数组否掉，且这属于请求级问题——不许冷却凭证。
"""

from __future__ import annotations

import copy
import time

from src.compat.openai.request import parse_chat_request
from src.engine.executor import Executor, ExecutorDeps
from src.engine.scheduler import Scheduler
from src.engine.sse import SSE_DONE
from tests.helpers.events import TRAE_GOOD


class _CaptureProvider:
    """trae 替身：回放固定事件，并把实际发出的 payload 存下来。"""

    id = "trae"

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def stream_chat(self, _credential_data, payload, _model):
        self.payloads.append(copy.deepcopy(payload))
        for event in TRAE_GOOD:
            yield event

    async def list_models(self, _credential_data):
        return []


def _build(credentials):
    provider = _CaptureProvider()
    executor = Executor(ExecutorDeps(
        providers={"trae": provider}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2"))
    return executor, provider


def _request(tools: list[dict], *, stream: bool):
    body: dict = {"messages": [{"role": "user", "content": "hi"}], "tools": tools}
    if stream:
        body["stream"] = True
    return parse_chat_request(body)


def _tools() -> list[dict]:
    return [{
        "type": "function",
        "function": {
            "name": "search",
            "description": "搜索",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "pattern": "a\u0000b"},
                    "n": {"type": "integer"},
                },
                "required": ["q"],
            },
        },
    }]


def _cooled(credentials) -> set[str]:
    now = int(time.time())
    return {c.credential_id for c in credentials.candidates()
            if c.cooling_until is not None and c.cooling_until > now}


async def test_stream_payload_drops_bad_pattern(repo):
    """流式：出站体里坏 pattern 消失，工具与其余 schema 保留，且不冷却凭证。"""
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    frames = [frame async for frame in executor.stream(_request(_tools(), stream=True))]

    assert frames[-1] == SSE_DONE
    function = provider.payloads[0]["tools"][0]["function"]
    assert function["name"] == "search" and function["description"] == "搜索"
    assert function["parameters"] == {
        "type": "object",
        "properties": {"q": {"type": "string"}, "n": {"type": "integer"}},
        "required": ["q"],
    }
    assert _cooled(credentials) == set()


async def test_complete_payload_drops_bad_pattern(repo):
    """非流式分支同样洗（另一个载荷装配点）。"""
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    await executor.complete(_request(_tools(), stream=False))

    assert provider.payloads[0]["tools"][0]["function"]["parameters"]["properties"] == {
        "q": {"type": "string"}, "n": {"type": "integer"}}
    assert _cooled(credentials) == set()


# ---- COD-273：出站 chat 体剥离 store / prompt_cache_retention ----

def _hint_request(*, stream: bool, with_hints: bool):
    body: dict = {"messages": [{"role": "user", "content": "hi"}]}
    if stream:
        body["stream"] = True
    if with_hints:
        body["store"] = True
        body["prompt_cache_retention"] = "24h"
    return parse_chat_request(body)


async def test_stream_payload_strips_client_hint_fields(repo):
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    frames = [frame async for frame in executor.stream(
        _hint_request(stream=True, with_hints=True))]

    assert frames[-1] == SSE_DONE
    payload = provider.payloads[0]
    assert "store" not in payload
    assert "prompt_cache_retention" not in payload
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert payload["stream"] is True


async def test_complete_payload_strips_client_hint_fields(repo):
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    await executor.complete(_hint_request(stream=False, with_hints=True))

    payload = provider.payloads[0]
    assert "store" not in payload
    assert "prompt_cache_retention" not in payload
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


async def test_stream_payload_unchanged_without_hint_fields(repo):
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    frames = [frame async for frame in executor.stream(
        _hint_request(stream=True, with_hints=False))]

    assert frames[-1] == SSE_DONE
    assert provider.payloads[0] == {
        "model": "glm-5.2",
        "messages": [{"role": "user", "content": "hi"}], "stream": True}


async def test_complete_payload_unchanged_without_hint_fields(repo):
    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor, provider = _build(credentials)

    await executor.complete(_hint_request(stream=False, with_hints=False))

    assert provider.payloads[0] == {
        "model": "glm-5.2",
        "messages": [{"role": "user", "content": "hi"}]}
