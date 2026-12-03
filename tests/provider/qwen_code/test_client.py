"""Qwen Code 客户端：聊天流、OAuth 刷新（含废票）、模型表、额度与分类。"""

from __future__ import annotations

import json

import httpx

from src.provider.base import ErrKind, EventKind, UpstreamReloginRequired
from src.provider.qwen_code import events as qwen_events
from src.provider.qwen_code.client import (
    EP_CHAT,
    EP_ME,
    EP_MODELS,
    EP_TOKEN,
    QwenClient,
    UpstreamHTTPError,
    _credential_from_token,
    _json_object,
    _model_from_item,
    _num,
    chat_headers,
    prepare_body,
)
from src.provider.qwen_code.credential import QwenCredential
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_text_done as _sse
from tests.provider.qwen_code._support import client as _client


def test_prepare_body_forces_stream_and_deepcopies_messages():
    messages = [{"role": "user", "content": "hi"}]
    body = prepare_body({"messages": messages, "stream": False, "top_p": 0.9}, "qwen3")
    assert body["stream"] is True
    assert body["model"] == "qwen3"
    assert body["top_p"] == 0.9
    body["messages"][0]["content"] = "changed"
    assert messages[0]["content"] == "hi"


def test_chat_headers_are_bearer():
    headers = chat_headers("at")
    assert headers["Authorization"] == "Bearer at"
    assert headers["Accept"] == "text/event-stream"


def test_base_of_prefers_resource_url():
    client = QwenClient(host="https://qwen.test")
    assert client.base_of(QwenCredential(access_token="at")) == "https://qwen.test"
    assert client.base_of(
        QwenCredential(access_token="at", resource_url="https://portal.qwen.ai")) == (
        "https://portal.qwen.ai")


async def test_stream_chat_yields_events():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_CHAT
        assert request.headers["authorization"] == "Bearer at"
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, text=_sse(
            chunk({"content": "hi"}),
            chunk({}, finish="stop", usage={"prompt_tokens": 2, "completion_tokens": 1})))

    events = [event async for event in _client(handler).stream_chat(
        QwenCredential(access_token="at"), {"messages": []}, "qwen3")]
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.USAGE,
                                        EventKind.FINISH]


async def test_stream_chat_uses_resource_url_and_raises_on_http_error():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(429, text="rate limited")

    try:
        [event async for event in _client(handler).stream_chat(
            QwenCredential(access_token="at", resource_url="https://portal.qwen.ai"),
            {"messages": []}, "qwen3")]
    except UpstreamHTTPError as error:
        assert error.status == 429
        assert error.kind() is ErrKind.SOFT
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamHTTPError")
    assert seen == ["https://portal.qwen.ai/api/v2/chat/completions"]


async def test_refresh_rotates_tokens_and_recomputes_expiry():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        body = json.loads(request.content)
        assert body["grant_type"] == "refresh_token"
        assert body["refresh_token"] == "rt1"
        return httpx.Response(200, json={"access_token": "at2", "refresh_token": "rt2",
                                         "expires_in": 3600})

    refreshed = await _client(handler).refresh(
        QwenCredential(access_token="at1", refresh_token="rt1", account="a@b.c"))
    assert refreshed.access_token == "at2"
    assert refreshed.refresh_token == "rt2"
    assert refreshed.expires_at > 0
    # 账号身份不在刷新响应里，必须保留（否则合并键丢失）
    assert refreshed.account == "a@b.c"


async def test_refresh_keeps_old_refresh_token_and_resource_url_when_absent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "at2"})

    refreshed = await _client(handler).refresh(QwenCredential(
        access_token="at1", refresh_token="rt1", resource_url="https://portal.qwen.ai"))
    assert refreshed.refresh_token == "rt1"
    assert refreshed.resource_url == "https://portal.qwen.ai"
    # 上游没给 expires_in：不猜 TTL，留 0（未知）
    assert refreshed.expires_at == 0


async def test_refresh_flags_dead_refresh_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    try:
        await _client(handler).refresh(QwenCredential(access_token="at",
                                                     refresh_token="rt"))
    except UpstreamReloginRequired:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamReloginRequired")


async def test_refresh_propagates_retryable_errors():
    for response in (httpx.Response(400, json={"error": "temporarily_unavailable"}),
                     httpx.Response(429, text="slow down")):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            return response

        try:
            await _client(handler).refresh(QwenCredential(access_token="at",
                                                         refresh_token="rt"))
        except UpstreamHTTPError as error:
            assert error.status == response.status_code
        else:  # pragma: no cover
            raise AssertionError("expected UpstreamHTTPError")


async def test_refresh_rejects_response_without_access_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"refresh_token": "rt2"})

    try:
        await _client(handler).refresh(QwenCredential(access_token="at",
                                                     refresh_token="rt"))
    except Exception as error:  # noqa: BLE001
        assert "missing access_token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_fetch_models_maps_capabilities():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_MODELS
        return httpx.Response(200, json={"data": [
            {"id": "qwen3-coder-plus", "name": "Qwen3 Coder Plus",
             "supports_vision": True, "supports_tool_calls": True,
             "limits": {"max_context_window_tokens": 1000000,
                        "max_output_tokens": 65536}},
            {"id": "", "name": "skip"},
            {"id": "qwen3-max"},
        ]})

    models = await _client(handler).fetch_models("at", "https://portal.qwen.ai")
    assert [m.id for m in models] == ["qwen3-coder-plus", "qwen3-max"]
    assert models[0].max_input_tokens == 1000000
    assert models[0].supports_tool_call is True
    assert models[1].supports_images is None


async def test_fetch_models_rejects_missing_data_list():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"nope": 1})

    try:
        await _client(handler).fetch_models("at")
    except Exception as error:  # noqa: BLE001
        assert "missing data list" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_probe_quota_reads_quota_block():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_ME
        return httpx.Response(200, json={"quota": {"remaining": 8, "total": 100}})

    quota = await _client(handler).probe_quota(QwenCredential(access_token="at"))
    assert quota.remaining == 8.0
    assert quota.total == 100.0
    assert quota.probe_failed is False


async def test_probe_quota_is_unknown_without_quota_block():
    for payload in ({"quota": {"used": 1}}, {"quota": "junk"}, ["x"]):
        def handler(request: httpx.Request, payload=payload) -> httpx.Response:
            return httpx.Response(200, json=payload)

        quota = await _client(handler).probe_quota(QwenCredential(access_token="at"))
        assert quota.probe_failed is True


async def test_probe_quota_degrades_on_http_error_and_bad_body():
    for response in (httpx.Response(500, text="boom"), httpx.Response(200, text="nope")):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            return response

        quota = await _client(handler).probe_quota(QwenCredential(access_token="at"))
        assert quota.probe_failed is True


def test_classify_status_table():
    assert qwen_events.classify_status(401) is ErrKind.DEAD
    assert qwen_events.classify_status(403) is ErrKind.DEAD
    assert qwen_events.classify_status(402) is ErrKind.CREDIT
    assert qwen_events.classify_status(400) is ErrKind.INVALID
    assert qwen_events.classify_status(404) is ErrKind.INVALID
    assert qwen_events.classify_status(422) is ErrKind.INVALID
    assert qwen_events.classify_status(429) is ErrKind.SOFT
    assert qwen_events.classify_status(503) is ErrKind.OTHER


def test_error_event_and_parse_events():
    from tests.helpers.http import sse_frame

    event = qwen_events.error_event({"code": 3, "message": "denied"})
    assert event.kind is EventKind.ERROR
    assert event.error_code == 3
    assert qwen_events.error_event({"code": False}).error_code is None
    assert qwen_events.error_event({}).error_message == ""
    events = qwen_events.parse_events(sse_frame({"error": {"message": "nope"}}))
    assert events[0].kind is EventKind.ERROR


def test_helpers_edge_cases():
    model = _model_from_item({"id": "x", "limits": "junk", "supports_vision": "yes"}, "x")
    assert model.name == ""
    assert model.max_input_tokens is None
    assert model.supports_images is None
    assert _num(True) is None
    assert _num("3") is None
    assert _num(3) == 3.0
    old = QwenCredential(access_token="at0", refresh_token="rt0", account="a@b.c")
    # 非整数 expires_in 不猜 TTL
    assert _credential_from_token({"expires_in": "3600"}, old, "at").expires_at == 0
    assert _credential_from_token({"expires_in": True}, old, "at").expires_at == 0
    rotated = _credential_from_token({"expires_in": 60, "refresh_token": "rt1"}, old, "at")
    assert rotated.refresh_token == "rt1" and rotated.account == "a@b.c"
    try:
        _json_object(b"not json", "x")
    except Exception as error:  # noqa: BLE001
        assert "non-JSON" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    try:
        _json_object(b"[1]", "x")
    except Exception as error:  # noqa: BLE001
        assert "not an object" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


def test_default_client_host():
    assert QwenClient().host == "https://chat.qwen.ai"


async def test_fetch_models_skips_non_string_ids():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": ["junk", {"id": 42},
                                                 {"id": "qwen3-max"}]})

    models = await _client(handler).fetch_models("at")
    assert [m.id for m in models] == ["qwen3-max"]
