"""Copilot 客户端：短期 token 预刷新、聊天流、模型表、额度与分类。"""

from __future__ import annotations

import json

import httpx

from src.provider.base import ErrKind, EventKind
from src.provider.copilot import events as copilot_events
from src.provider.copilot.client import (
    EP_CHAT,
    EP_MODELS,
    EP_TOKEN,
    EP_USER,
    CopilotClient,
    UpstreamHTTPError,
    _model_from_item,
    _num,
    _quota_snapshot,
    chat_headers,
    github_headers,
    prepare_body,
)
from src.provider.copilot.credential import CopilotCredential
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_text_done as _sse
from tests.provider.copilot._support import client as _client


def test_prepare_body_forces_stream_and_deepcopies_messages():
    messages = [{"role": "developer", "content": "hi"}]
    body = prepare_body({"messages": messages, "stream": False, "temperature": 0.5},
                        "gpt-4o")
    assert body["stream"] is True
    assert body["model"] == "gpt-4o"
    assert body["temperature"] == 0.5
    # developer → system 归一（上游只认 system）
    assert body["messages"][0]["role"] == "system"
    body["messages"][0]["content"] = "changed"
    assert messages[0]["content"] == "hi"


def test_headers_carry_token_and_plugin_disguise():
    chat = chat_headers("cp")
    assert chat["Authorization"] == "Bearer cp"
    assert chat["Copilot-Integration-Id"]
    assert chat["Editor-Version"]
    gh = github_headers("gho")
    assert gh["Authorization"] == "Bearer gho"
    assert gh["Accept"] == "application/json"


async def test_exchange_returns_credential_with_expiry():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        assert request.headers["authorization"] == "Bearer gho"
        return httpx.Response(200, json={"token": "cp1", "expires_at": 1_700_000_000})

    credential = await _client(handler).exchange("gho", username="octocat")
    assert credential.copilot_token == "cp1"
    assert credential.expires_at == 1_700_000_000
    assert credential.username == "octocat"


async def test_exchange_rejects_malformed_responses():
    for payload, message in (
        (["not", "an", "object"], "not an object"),
        ({"expires_at": 1}, "missing token"),
    ):
        def handler(request: httpx.Request, payload=payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        try:
            await _client(handler).exchange("gho")
        except Exception as error:  # noqa: BLE001 - 断言类型与文案
            assert "UpstreamProtocolViolation" in type(error).__name__
            assert message in str(error)
        else:  # pragma: no cover - 失败即说明没抛
            raise AssertionError("expected UpstreamProtocolViolation")


async def test_exchange_propagates_http_error_with_classification():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "bad credentials"})

    try:
        await _client(handler).exchange("gho")
    except UpstreamHTTPError as error:
        assert error.status == 401
        assert error.kind() is ErrKind.DEAD
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")


async def test_ensure_token_reuses_valid_and_refreshes_expired():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"token": "fresh", "expires_at": 9_999_999_999})

    client = _client(handler)
    valid = CopilotCredential(github_token="gho", copilot_token="cp",
                              expires_at=9_999_999_999)
    assert await client.ensure_token(valid) is valid
    assert calls == []

    expired = CopilotCredential(github_token="gho", copilot_token="cp", expires_at=1)
    refreshed = await client.ensure_token(expired)
    assert refreshed.copilot_token == "fresh"
    assert calls == [EP_TOKEN]

    # 没有 GitHub token：换不出来，原样返回（上游 401 → DEAD）
    manual = CopilotCredential(copilot_token="cp", expires_at=1)
    assert await client.ensure_token(manual) is manual


async def test_stream_chat_yields_events_and_sends_headers():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_CHAT
        seen["auth"] = request.headers["authorization"]
        body = json.loads(request.content)
        assert body["stream"] is True
        return httpx.Response(200, text=_sse(
            chunk({"content": "hi"}),
            chunk({}, finish="stop", usage={"prompt_tokens": 3, "completion_tokens": 1})))

    credential = CopilotCredential(github_token="gho", copilot_token="cp",
                                   expires_at=9_999_999_999)
    events = [event async for event in _client(handler).stream_chat(
        credential, {"messages": [{"role": "user", "content": "hi"}]}, "gpt-4o")]
    assert seen["auth"] == "Bearer cp"
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE,
                                        EventKind.FINISH]
    assert events[0].content == "hi"


async def test_stream_chat_retries_once_after_401_with_new_token():
    tokens: list[str] = []
    refreshed: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN:
            refreshed.append(True)
            return httpx.Response(200, json={"token": "cp2", "expires_at": 9_999_999_999})
        tokens.append(request.headers["authorization"])
        if len(tokens) == 1:
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, text=_sse(chunk({"content": "ok"})))

    credential = CopilotCredential(github_token="gho", copilot_token="cp1",
                                   expires_at=9_999_999_999)
    events = [event async for event in _client(handler).stream_chat(
        credential, {"messages": []}, "gpt-4o")]
    assert refreshed == [True]
    assert tokens == ["Bearer cp1", "Bearer cp2"]
    assert events[0].content == "ok"


async def test_stream_chat_does_not_retry_without_github_token():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "expired"})

    credential = CopilotCredential(copilot_token="cp", expires_at=9_999_999_999)
    try:
        [event async for event in _client(handler).stream_chat(
            credential, {"messages": []}, "gpt-4o")]
    except UpstreamHTTPError as error:
        assert error.status == 401
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")
    assert calls == [EP_CHAT]


async def test_stream_chat_gives_up_after_second_401():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"token": "cp2", "expires_at": 9_999_999_999})
        return httpx.Response(401, json={"error": "expired"})

    credential = CopilotCredential(github_token="gho", copilot_token="cp1",
                                   expires_at=9_999_999_999)
    try:
        [event async for event in _client(handler).stream_chat(
            credential, {"messages": []}, "gpt-4o")]
    except UpstreamHTTPError as error:
        assert error.status == 401
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")
    assert calls == [EP_CHAT, EP_TOKEN, EP_CHAT]


async def test_fetch_models_maps_capabilities():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_MODELS
        return httpx.Response(200, json={"data": [
            {"id": "gpt-4o", "name": "GPT-4o",
             "capabilities": {"supports_vision": True, "supports_tool_calls": True},
             "limits": {"max_context_window_tokens": 128000,
                        "max_output_tokens": 4096}},
            {"id": "", "name": "skip"},
            "junk",
            {"id": "claude"},
        ]})

    models = await _client(handler).fetch_models("cp")
    assert [m.id for m in models] == ["gpt-4o", "claude"]
    assert models[0].max_input_tokens == 128000
    assert models[0].supports_images is True
    assert models[1].supports_images is None


async def test_fetch_models_rejects_missing_data_list():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"nope": 1})

    try:
        await _client(handler).fetch_models("cp")
    except Exception as error:  # noqa: BLE001
        assert "missing data list" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_probe_quota_reads_premium_snapshot():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_USER
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"remaining": 12, "entitlement": 300}}})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 12.0
    assert quota.total == 300.0
    assert quota.probe_failed is False


async def test_probe_quota_falls_back_to_chat_snapshot_on_free_plan():
    """免费档 premium_interactions 恒为 0/0（没有该权益），不能判成耗尽。

    实测 `free_limited_copilot` 的账号面：premium 0/0 且
    `has_quota=false`，真正约束聊天的是 `chat`（200 条）。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {
                "remaining": 0, "entitlement": 0, "has_quota": False},
            "chat": {"remaining": 200, "entitlement": 200},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 200.0
    assert quota.total == 200.0
    assert quota.probe_failed is False


async def test_probe_quota_falls_back_to_completions_when_chat_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"remaining": 0, "entitlement": 0},
            "completions": {"remaining": 1999, "entitlement": 2000},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.remaining == 1999.0
    assert quota.total == 2000.0


async def test_probe_quota_unlimited_snapshot_is_unknown_not_exhausted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota_snapshots": {
            "premium_interactions": {"unlimited": True, "remaining": 0,
                                     "entitlement": 0},
        }})

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is False
    assert quota.remaining is None
    assert quota.total is None


async def test_probe_quota_is_unknown_when_snapshot_missing_or_broken():
    for payload in ({"quota_snapshots": {"chat": {"remaining": 1}}},
                    {"quota_snapshots": "junk"}, []):
        def handler(request: httpx.Request, payload=payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        quota = await _client(handler).probe_quota(
            CopilotCredential(github_token="gho"))
        assert quota.probe_failed is True
        assert quota.remaining is None


async def test_probe_quota_degrades_on_http_error_and_missing_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is True
    # 手工只贴了短期票：读不到额度面（判未知而非耗尽）
    quota = await _client(handler).probe_quota(CopilotCredential(copilot_token="cp"))
    assert quota.probe_failed is True


async def test_probe_quota_degrades_on_protocol_violation():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    quota = await _client(handler).probe_quota(CopilotCredential(github_token="gho"))
    assert quota.probe_failed is True


def test_classify_status_table():
    assert copilot_events.classify_status(401) is ErrKind.DEAD
    assert copilot_events.classify_status(403) is ErrKind.DEAD
    assert copilot_events.classify_status(402) is ErrKind.CREDIT
    assert copilot_events.classify_status(400) is ErrKind.INVALID
    assert copilot_events.classify_status(404) is ErrKind.INVALID
    assert copilot_events.classify_status(422) is ErrKind.INVALID
    assert copilot_events.classify_status(429) is ErrKind.SOFT
    assert copilot_events.classify_status(500) is ErrKind.OTHER
    assert copilot_events.classify_status(418) is ErrKind.OTHER


def test_error_event_keeps_code_and_message():
    event = copilot_events.error_event({"code": 7, "message": "denied"})
    assert event.kind is EventKind.ERROR
    assert event.error_code == 7
    assert event.error_message == "denied"
    # 非整数码（含 bool）留空；缺 message 也留空串
    assert copilot_events.error_event({"code": True}).error_code is None
    assert copilot_events.error_event({}).error_message == ""


def test_parse_events_flags_error_envelope():
    from tests.helpers.http import sse_frame

    events = copilot_events.parse_events(
        sse_frame({"error": {"code": 1, "message": "nope"}}))
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_message == "nope"


def test_model_and_number_helpers():
    model = _model_from_item({"id": "x", "name": "X", "limits": "junk",
                              "capabilities": {"supports_vision": "yes"}}, "x")
    assert model.name == "X"
    assert model.max_input_tokens is None
    assert model.supports_images is None
    assert _num(True) is None
    assert _num("3") is None
    assert _num(3) == 3.0
    assert _quota_snapshot(None) == {}
    # 没有任何「有权益」的快照 → 空 dict（调用方据此判未知）
    assert _quota_snapshot({"quota_snapshots": {
        "premium_interactions": {"remaining": 0, "entitlement": 0}}}) == {}
    assert _quota_snapshot({"quota_snapshots": "junk"}) == {}


def test_default_client_hosts():
    client = CopilotClient()
    assert client.host == "https://api.githubcopilot.com"
    assert client.github_host == "https://api.github.com"
