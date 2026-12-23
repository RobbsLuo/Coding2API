"""CodeBuddy 11153 请求级抢救：识别 / 修复 / 模型级记忆。"""

from __future__ import annotations

import pytest

from src.provider.base import ErrKind, Event, EventKind
from src.provider.codebuddy import events as cb_events
from src.provider.codebuddy.after_tools import (
    _AFTER_TOOLS_MODELS,
    AFTER_TOOLS_MODEL_LIMIT,
    _reset_after_tools_memory,
    apply_remembered_after_tools,
    is_after_tools_refusal,
    remember_after_tools,
    repair_after_tools,
)
from src.provider.codebuddy.client import UpstreamHTTPError


@pytest.fixture(autouse=True)
def _clean_memory():
    _reset_after_tools_memory()
    yield
    _reset_after_tools_memory()


def test_is_after_tools_refusal_matches_code_and_phrase():
    assert is_after_tools_refusal(
        UpstreamHTTPError(400, b'{"code":11153,"msg":"bad"}'))
    assert is_after_tools_refusal(b'{"code":"11153"}')
    assert is_after_tools_refusal(b'{"code":"11-153"}')
    assert is_after_tools_refusal('{"msg":"the conversation must end with a user message"}')
    assert is_after_tools_refusal(b"The conversation MUST END WITH A USER MESSAGE")
    # 字符串错误文本 / 一般异常文本走 str(error)
    assert is_after_tools_refusal("must end with a user message")
    assert is_after_tools_refusal(RuntimeError("code 11153")) is False
    assert is_after_tools_refusal(RuntimeError('{"code":11153}'))


def test_is_after_tools_refusal_does_not_match_longer_code():
    assert not is_after_tools_refusal(b'{"code":111530}')
    assert not is_after_tools_refusal("plain error")
    assert not is_after_tools_refusal(UpstreamHTTPError(500, b"boom"))


def test_is_after_tools_refusal_accepts_event():
    assert is_after_tools_refusal(Event(kind=EventKind.ERROR, error_code=11153))
    assert is_after_tools_refusal(Event(
        kind=EventKind.ERROR, error_message="Must end with a user message"))
    assert not is_after_tools_refusal(Event(kind=EventKind.ERROR, error_code=11101))
    assert not is_after_tools_refusal(Event(kind=EventKind.ERROR))


def test_repair_after_tools_inserts_empty_assistant_after_tool():
    payload = {"model": "m", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
        {"role": "user", "content": "reminder"},
        {"role": "user", "content": "extra"},
    ]}
    fixed = repair_after_tools(payload)
    assert fixed is not None and fixed is not payload
    assert [m["role"] for m in fixed["messages"]] == [
        "user", "assistant", "tool", "assistant", "user", "user"]
    assert fixed["messages"][3] == {"role": "assistant", "content": ""}
    # 原 payload 不被修改
    assert len(payload["messages"]) == 5
    # 角色大小写/空白容忍
    spaced = {"messages": [
        {"role": "tool", "content": "r"}, {"role": " User ", "content": "u"}]}
    assert [m["role"] for m in repair_after_tools(spaced)["messages"]] == [
        "tool", "assistant", " User "]


@pytest.mark.parametrize("payload", [
    None, [], "x", {}, {"messages": "no"}, {"messages": []},
    {"messages": [{"role": "user", "content": "only user"}]},
    {"messages": [{"role": "user"}, {"role": "user"}]},
    {"messages": [{"role": "assistant", "content": "prefill"}]},
    {"messages": [{"role": "user"}, {"role": "assistant"}]},
    {"messages": [{"role": "assistant"}, {"role": "user"}]},
    {"messages": [{"role": "tool"}]},
    {"messages": [{"role": "user"}, 5, {"role": "user"}]},
    {"messages": [{"role": 7}, {"role": "user"}]},
])
def test_repair_after_tools_returns_none_for_unfixable_shape(payload):
    assert repair_after_tools(payload) is None


def test_remember_and_apply():
    payload = {"messages": [{"role": "tool"}, {"role": "user"}]}
    assert apply_remembered_after_tools("m", payload) is payload
    remember_after_tools("m")
    fixed = apply_remembered_after_tools("m", payload)
    assert fixed is not payload and len(fixed["messages"]) == 3
    # 空白/非字符串忽略；未记住的模型原样返回
    remember_after_tools("   ")
    remember_after_tools(None)
    assert apply_remembered_after_tools(" m ", payload) is not payload
    assert apply_remembered_after_tools(None, payload) is payload
    assert apply_remembered_after_tools("other", payload) is payload
    # 已记住但形态不符 → 原样返回
    bad = {"messages": [{"role": "assistant"}]}
    assert apply_remembered_after_tools("m", bad) is bad


def test_after_tools_model_limit_is_bounded_lru():
    assert AFTER_TOOLS_MODEL_LIMIT == 256
    payload = {"messages": [{"role": "tool"}, {"role": "user"}]}
    # 命中刷新顺序：先写 m0..m255，再访问 m0，随后写入新模型应淘汰 m1 而非 m0
    for i in range(AFTER_TOOLS_MODEL_LIMIT):
        remember_after_tools(f"m{i}", "cred")
    assert len(_AFTER_TOOLS_MODELS["cred"]) == AFTER_TOOLS_MODEL_LIMIT
    assert apply_remembered_after_tools("m0", payload, "cred") is not payload
    remember_after_tools("fresh", "cred")
    assert len(_AFTER_TOOLS_MODELS["cred"]) == AFTER_TOOLS_MODEL_LIMIT
    assert "m0" in _AFTER_TOOLS_MODELS["cred"]
    assert "m1" not in _AFTER_TOOLS_MODELS["cred"]
    assert "fresh" in _AFTER_TOOLS_MODELS["cred"]
    assert apply_remembered_after_tools("m1", payload, "cred") is payload


def test_after_tools_memory_isolated_per_credential():
    payload = {"messages": [{"role": "tool"}, {"role": "user"}]}
    remember_after_tools("m", "cred-a")
    assert apply_remembered_after_tools("m", payload, "cred-a") is not payload
    # 凭证 B 不受 A 的记忆影响
    assert apply_remembered_after_tools("m", payload, "cred-b") is payload
    assert "cred-b" not in _AFTER_TOOLS_MODELS
    # 非字符串/空白凭证键归入默认桶
    remember_after_tools("m2", None)
    assert apply_remembered_after_tools("m2", payload, None) is not payload
    assert apply_remembered_after_tools("m2", payload, 5) is not payload
    assert apply_remembered_after_tools("m2", payload, "  ") is not payload
    assert apply_remembered_after_tools("m2", payload, "cred-a") is payload
    assert apply_remembered_after_tools("m", payload) is payload
    assert set(_AFTER_TOOLS_MODELS) == {"cred-a", ""}
    # 空白模型名不建桶
    remember_after_tools("  ", "cred-empty")
    assert "cred-empty" not in _AFTER_TOOLS_MODELS


async def test_provider_stream_chat_memory_isolated_per_credential():
    import json

    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    seen: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        roles = [m["role"] for m in body["messages"]]
        seen.append(roles)
        if roles == ["user", "tool", "user"]:
            return httpx.Response(400, content=(
                b'{"code":11153,"msg":"the conversation must end with a user message"}'))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler))
    payload = _after_tools_payload()

    async def run(token: str) -> None:
        [e async for e in provider.stream_chat({"bearer_token": token}, payload, "glm-5.2")]

    await run("a")
    # 凭证 A 已记住 → 一步到位，首个请求即带空 assistant
    seen.clear()
    await run("a")
    assert seen == [["user", "tool", "assistant", "user"]]
    # 凭证 B 未记住 → 首次仍按原形态（不带空 assistant），命中后再修复
    seen.clear()
    await run("b")
    assert seen[0] == ["user", "tool", "user"]
    # 两个凭证各自独立成桶，互不共享记忆
    assert len(_AFTER_TOOLS_MODELS) == 2
    assert all(list(v) == ["glm-5.2"] for v in _AFTER_TOOLS_MODELS.values())


def test_events_classify_11153_as_invalid():
    body = b'{"code":11153,"msg":"the conversation must end with a user message"}'
    assert cb_events.classify_status(400, body) is ErrKind.INVALID
    assert cb_events.classify_status(400, b'{"msg":"Must end with a user message"}') \
        is ErrKind.INVALID
    assert cb_events.classify_error_code(11153) is ErrKind.INVALID
    assert cb_events.classify_error_code(
        400, "must end with a user message") is ErrKind.INVALID
    # 不遮蔽既有码
    assert cb_events.classify_error_code(11101) is ErrKind.REQUEST
    assert cb_events.classify_error_code(11128) is ErrKind.REQUEST
    assert cb_events.classify_error_code(11135) is ErrKind.REQUEST
    assert cb_events.classify_error_code(11133) is ErrKind.IMAGE_FORMAT


# --------------------------------------------- provider.stream_chat 同号抢救

def _sse(*payloads: object) -> str:
    import json

    return "".join(
        f"data: {p if isinstance(p, str) else json.dumps(p)}\n\n" for p in payloads
    ) + "data: [DONE]\n\n"


def _after_tools_payload() -> dict:
    return {"messages": [
        {"role": "user", "content": "q"},
        {"role": "tool", "tool_call_id": "1", "content": "r"},
        {"role": "user", "content": "reminder"},
    ]}


async def test_provider_stream_chat_repairs_http_11153_and_remembers():
    import json

    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(400, content=(
                b'{"code":11153,"msg":"the conversation must end with a user message"}'))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler))
    payload = _after_tools_payload()
    events = [e async for e in provider.stream_chat({"bearer_token": "t"}, payload, "glm-5.2")]
    assert any(e.content == "ok" for e in events)
    assert len(bodies) == 2
    assert [m["role"] for m in bodies[0]["messages"]] == ["user", "tool", "user"]
    assert [m["role"] for m in bodies[1]["messages"]] == [
        "user", "tool", "assistant", "user"]
    # 调用方 payload 不被修改
    assert [m["role"] for m in payload["messages"]] == ["user", "tool", "user"]

    # 记住后下一次请求一步到位
    events = [e async for e in provider.stream_chat({"bearer_token": "t"}, payload, "glm-5.2")]
    assert len(bodies) == 3
    assert [m["role"] for m in bodies[2]["messages"]] == [
        "user", "tool", "assistant", "user"]


async def test_provider_stream_chat_repairs_in_stream_error_event_once():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        calls["n"] += 1
        bodies.append(json.loads(request.content))
        if calls["n"] == 1:
            return httpx.Response(200, text=_sse({"error": {
                "code": 11153, "msg": "the conversation must end with a user message"}}))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 2
    assert any(e.content == "ok" for e in events)
    assert all(e.kind is not EventKind.ERROR for e in events)
    # 流内重试的记忆必须落当前凭证桶，默认桶不得命中（回归：曾漏传 key）
    assert "" not in _AFTER_TOOLS_MODELS
    assert len(_AFTER_TOOLS_MODELS) == 1
    (bucket,) = _AFTER_TOOLS_MODELS.values()
    assert list(bucket) == ["glm-5.2"]
    # 记忆生效：同凭证再次请求一步到位，只发一次上游
    calls["n"] = 0
    bodies.clear()
    [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 1
    assert [m["role"] for m in bodies[0]["messages"]] == [
        "user", "tool", "assistant", "user"]


async def test_provider_stream_chat_http_11153_unfixable_raises_without_retry():
    import httpx
    import pytest

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, content=b'{"code":11153}')

    provider = CodeBuddyProvider(client=_client(handler))
    payload = {"messages": [{"role": "assistant", "content": "prefill"}]}
    with pytest.raises(UpstreamHTTPError):
        [e async for e in provider.stream_chat({"bearer_token": "t"}, payload, "glm-5.2")]
    assert calls["n"] == 1


async def test_provider_stream_chat_http_11153_still_refused_raises_original():
    import httpx
    import pytest

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, content=b'{"code":11153}')

    provider = CodeBuddyProvider(client=_client(handler))
    with pytest.raises(UpstreamHTTPError):
        [e async for e in provider.stream_chat(
            {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 2
    # 记忆已写入（记住曾命中该模型）
    assert apply_remembered_after_tools("glm-5.2", _after_tools_payload()) is not None


async def test_provider_stream_chat_in_stream_11153_still_refused_yields_error():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text=_sse({"error": {
            "code": 11153, "msg": "the conversation must end with a user message"}}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 2
    assert len(events) == 1 and events[0].kind is EventKind.ERROR
    assert events[0].error_kind is ErrKind.INVALID


async def test_provider_stream_chat_in_stream_11153_unfixable_yields_error():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text=_sse({"error": {"code": 11153}}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, {"messages": [{"role": "assistant"}]}, "glm-5.2")]
    assert calls["n"] == 1
    assert len(events) == 1 and events[0].kind is EventKind.ERROR


async def test_provider_stream_chat_non_11153_http_error_passes_through():
    import httpx
    import pytest

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, content=b"boom")

    provider = CodeBuddyProvider(client=_client(handler))
    with pytest.raises(UpstreamHTTPError):
        [e async for e in provider.stream_chat(
            {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 1


async def test_provider_stream_chat_non_11153_stream_error_passes_through():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text=_sse({"error": {"code": 11101, "msg": "bad"}}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-5.2")]
    assert calls["n"] == 1
    assert events[0].error_code == 11101


async def test_provider_stream_chat_http_11153_remembered_shape_unfixable_raises():
    import httpx
    import pytest

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    remember_after_tools("glm-5.2")
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, content=b'{"code":11153}')

    provider = CodeBuddyProvider(client=_client(handler))
    with pytest.raises(UpstreamHTTPError):
        [e async for e in provider.stream_chat(
            {"bearer_token": "t"}, {"messages": [{"role": "assistant"}]}, "glm-5.2")]
    assert calls["n"] == 1


# ------------------------------- 11153 重试：轮转预算只扣一次 / 不重复产出

class _RecordingPacer:
    """只实现 wait_turn/release 的替身（与生产 paced 同接口）。"""

    def __init__(self) -> None:
        self.waits: list[str | None] = []
        self.releases: list[str | None] = []

    async def wait_turn(self, key: str | None = None) -> None:
        self.waits.append(key)

    def release(self, key: str | None = None) -> None:
        self.releases.append(key)


async def test_provider_stream_chat_11153_retry_reuses_single_paced_budget():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    pacer = _RecordingPacer()
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, text=_sse({"error": {
                "code": 11153, "msg": "the conversation must end with a user message"}}))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler), pacer=pacer)
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-7-no-pace")]
    assert calls["n"] == 2
    assert any(e.content == "ok" for e in events)
    # 一次用户请求只占一次轮转预算（重试复用外层 paced 上下文）
    assert len(pacer.waits) == 1
    assert len(pacer.releases) == 1


async def test_provider_stream_chat_in_stream_11153_after_visible_no_retry():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, text=_sse(
                {"choices": [{"delta": {"content": "半段"}, "finish_reason": "stop"}]},
                {"error": {"code": 11153,
                           "msg": "the conversation must end with a user message"}}))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-7-visible")]
    # 已 yield 可见内容 → 不再重发，ERROR 事件透出收尾
    assert calls["n"] == 1
    contents = [e.content for e in events if e.kind is EventKind.CONTENT]
    assert contents == ["半段"]
    assert events[-1].kind is EventKind.ERROR
    assert events[-1].error_kind is ErrKind.INVALID


async def test_provider_stream_chat_in_stream_11153_after_reasoning_no_retry():
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"reasoning_content": "想"}}]},
            {"error": {"code": 11153,
                       "msg": "the conversation must end with a user message"}}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-7-reason")]
    assert calls["n"] == 1
    assert [e.kind for e in events] == [EventKind.REASONING, EventKind.ERROR]


async def test_provider_stream_chat_http_11153_after_empty_answer_event_retries():
    """只收到空事件（无可见内容）：「空事件」不算已产出，HTTP 11153 仍可重试。"""
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import client as _client

    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(400, content=(
                b'{"code":11153,"msg":"the conversation must end with a user message"}'))
        return httpx.Response(200, text=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}))

    provider = CodeBuddyProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"bearer_token": "t"}, _after_tools_payload(), "glm-7-visible")]
    assert calls["n"] == 2
    assert any(e.content == "ok" for e in events)
