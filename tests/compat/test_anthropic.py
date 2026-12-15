"""Anthropic 出口：/v1/messages 端点契约（流式/非流式/工具/鉴权/400）。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.main import build_app
from src.provider.base import Event, EventKind, Quota, Usage
from tests.compat._support import build_compat_app
from tests.helpers.constants import SECRET


def _events(text: str) -> list[tuple[str, dict]]:
    """SSE 文本 → [(event_name, data_dict), ...]。"""
    out: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        lines = [line for line in block.split("\n") if line]
        name = ""
        data = ""
        for line in lines:
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if name and data:
            out.append((name, json.loads(data)))
    return out

class _Provider:
    id = "codebuddy"

    def __init__(self, scenario: str = "text") -> None:
        self.scenario = scenario
        self.last_payload: dict = {}
        self.calls = 0

    async def stream_chat(self, credential_data, payload, model):
        self.calls += 1
        self.last_payload = payload
        if self.scenario == "tools":
            yield Event(kind=EventKind.TOOL_CALLS, tool_calls=[
                {"index": 0, "id": "call_9", "type": "function",
                 "function": {"name": "f", "arguments": '{"a":1}'}}])
            yield Event(kind=EventKind.FINISH, finish_reason="tool_calls")
            return
        if self.scenario == "cache":
            yield Event(kind=EventKind.CONTENT, content="cached")
            yield Event(kind=EventKind.USAGE, usage=Usage(
                input_tokens=10, output_tokens=3, cached_tokens=8))
            yield Event(kind=EventKind.FINISH, finish_reason="stop")
            return
        yield Event(kind=EventKind.CONTENT, content="hi there")
        yield Event(kind=EventKind.USAGE, usage=Usage(input_tokens=2, output_tokens=3))
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    async def probe_quota(self, credential_data):
        return Quota(remaining=10, total=10)

    async def list_models(self, credential_data):
        return []

    async def refresh(self, credential_data):
        return credential_data

    async def aclose(self):
        return None

def _app(tmp_path, provider=None):
    return build_compat_app(tmp_path, provider or _Provider())

def _auth(app) -> dict:
    return {"x-api-key": app.state.api_keys.create("root")["api_key"]}

def _messages(**overrides) -> dict:
    body = {"model": "glm-5.2@codebuddy", "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}]}
    body.update(overrides)
    return body

def test_endpoint_stream_events(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app),
                               json=_messages(stream=True))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _events(response.text)
    names = [name for name, _ in events]
    assert names[0] == "message_start"
    assert names[-1] == "message_stop"
    assert any(delta["delta"]["type"] == "text_delta"
               for name, delta in events if name == "content_block_delta")

def test_endpoint_stream_tool_use(tmp_path):
    app = _app(tmp_path, _Provider("tools"))
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app),
                               json=_messages(stream=True, tools=[
                                   {"name": "f", "input_schema": {"type": "object"}}]))
    assert "tool_use" in response.text
    assert "input_json_delta" in response.text
    assert '"stop_reason": "tool_use"' in response.text

def test_endpoint_non_stream(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app), json=_messages())
    assert response.status_code == 200
    body = response.json()
    assert body["type"] == "message"
    assert body["content"] == [{"type": "text", "text": "hi there"}]
    assert body["usage"] == {"input_tokens": 2, "output_tokens": 3}
    assert provider.last_payload["messages"][0] == {"role": "user", "content": "hi"}

def test_endpoint_stream_keepalive_uses_ping_event(tmp_path, monkeypatch):
    """空闲心跳走 `event: ping`（不是注释帧）：只解析 event 行的客户端才收得到。

    这是端到端契约：`dispatch_compat` 必须把 translator 的心跳帧交给
    `with_keepalive`，否则翻译器上的 `keepalive()` 永远不会被调用。
    """
    import asyncio

    from src.api import streaming

    monkeypatch.setattr(streaming, "KEEPALIVE_SECONDS", 0.01)

    class SlowProvider(_Provider):
        async def stream_chat(self, credential_data, payload, model):
            await asyncio.sleep(0.08)
            async for event in super().stream_chat(credential_data, payload, model):
                yield event

    app = _app(tmp_path, SlowProvider())
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app),
                               json=_messages(stream=True))
    assert response.status_code == 200
    assert "event: ping" in response.text
    assert ": keepalive" not in response.text
    # ping 必须是合法 JSON 事件，不能只有事件名
    assert any(name == "ping" and data == {"type": "ping"}
               for name, data in _events(response.text))


def test_endpoint_stream_reports_cache_read(tmp_path):
    app = _app(tmp_path, _Provider("cache"))
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app),
                               json=_messages(stream=True))
    events = _events(response.text)
    usage = [data["usage"] for name, data in events if name == "message_delta"][0]
    assert usage == {"input_tokens": 2, "output_tokens": 3,
                     "cache_read_input_tokens": 8}

def test_endpoint_non_stream_reports_cache_read(tmp_path):
    app = _app(tmp_path, _Provider("cache"))
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app), json=_messages())
    assert response.json()["usage"] == {"input_tokens": 2, "output_tokens": 3,
                                        "cache_read_input_tokens": 8}

def test_endpoint_accepts_bearer_fallback(tmp_path):
    app = _app(tmp_path)
    token = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        response = client.post("/v1/messages",
                               headers={"Authorization": f"Bearer {token}"},
                               json=_messages())
    assert response.status_code == 200

def test_endpoint_requires_api_key(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/v1/messages", json=_messages()).status_code == 401

def test_endpoint_rejects_unsupported_block(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app), json=_messages(
            messages=[{"role": "user", "content": [{"type": "image"}]}]))
    assert response.status_code == 400
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "invalid_request_error"
    assert "code" not in body["error"]

def test_endpoint_unknown_provider_400(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app),
                               json=_messages(model="glm-5.2@nope", stream=True))
    assert response.status_code == 400
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "invalid_request_error"
    assert "unknown provider" in body["error"]["message"]

def test_endpoint_no_healthy_credential_503(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"codebuddy": _Provider()})
    with TestClient(app) as client:
        response = client.post("/v1/messages", headers=_auth(app), json=_messages())
    assert response.status_code == 503
    body = response.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "overloaded_error"
    assert "code" not in body["error"]

def test_endpoint_model_allowlist_blocks(tmp_path):
    app = _app(tmp_path)
    token = app.state.api_keys.create("root", allowed_models="glm-*")["api_key"]
    headers = {"x-api-key": token}
    with TestClient(app) as client:
        blocked = client.post("/v1/messages", headers=headers,
                              json=_messages(model="kimi-k3@codebuddy"))
        allowed = client.post("/v1/messages", headers=headers, json=_messages())
    assert blocked.status_code == 400
    assert "not allowed" in blocked.json()["error"]["message"]
    assert allowed.status_code == 200

def test_endpoint_count_tokens(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/messages/count_tokens", headers=_auth(app),
                               json=_messages())
    assert response.status_code == 200
    assert response.json()["input_tokens"] > 0

def test_endpoint_count_tokens_respects_allowlist(tmp_path):
    app = _app(tmp_path)
    token = app.state.api_keys.create("root", allowed_models="glm-*")["api_key"]
    with TestClient(app) as client:
        response = client.post("/v1/messages/count_tokens", headers={"x-api-key": token},
                               json=_messages(model="kimi-k3@codebuddy"))
    assert response.status_code == 400

def test_anthropic_prefix_alias_messages_matches_root(tmp_path):
    """`/anthropic/v1/messages` = `/v1/messages`（base 指 .../anthropic 时用）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        aliased = client.post("/anthropic/v1/messages", headers=_auth(app),
                              json=_messages())
        plain = client.post("/v1/messages", headers=_auth(app), json=_messages())
    assert aliased.status_code == 200
    assert aliased.json()["content"][0]["text"] == "hi there"
    assert aliased.json().keys() == plain.json().keys()
    assert aliased.json()["type"] == plain.json()["type"] == "message"

def test_anthropic_prefix_alias_messages_streams(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/anthropic/v1/messages", headers=_auth(app),
                               json=_messages(stream=True))
    names = [name for name, _ in _events(response.text)]
    assert names[0] == "message_start"
    assert names[-1] == "message_stop"

def test_anthropic_prefix_alias_count_tokens(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        aliased = client.post("/anthropic/v1/messages/count_tokens",
                              headers=_auth(app), json=_messages())
        plain = client.post("/v1/messages/count_tokens", headers=_auth(app),
                            json=_messages())
    assert aliased.status_code == 200
    assert isinstance(aliased.json()["input_tokens"], int)
    assert aliased.json() == plain.json()

def test_anthropic_prefix_alias_requires_api_key(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        for path in ("/anthropic/v1/messages",
                     "/anthropic/v1/messages/count_tokens"):
            response = client.post(path, json=_messages())
            assert response.status_code == 401
            assert response.json()["type"] == "error"
            assert response.json()["error"]["type"] == "authentication_error"


_ANTHROPIC_MESSAGE_PATHS = ("/v1/messages", "/anthropic/v1/messages")
_COUNT_TOKEN_PATHS = ("/v1/messages/count_tokens",
                      "/anthropic/v1/messages/count_tokens")


def _assert_anthropic_error(response, status: int, error_type: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert body["type"] == "error"
    assert set(body) == {"type", "error"}
    assert body["error"]["type"] == error_type
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert set(body["error"]) == {"type", "message"}


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS + _COUNT_TOKEN_PATHS)
def test_anthropic_http_401_uses_anthropic_envelope(tmp_path, path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers={"x-api-key": "invalid-key"},
                               json=_messages())
    _assert_anthropic_error(response, 401, "authentication_error")


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_400_uses_anthropic_envelope(tmp_path, path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers=_auth(app), json=_messages(
            messages=[{"role": "user", "content": [{"type": "image"}]}]))
    _assert_anthropic_error(response, 400, "invalid_request_error")


@pytest.mark.parametrize("path", _COUNT_TOKEN_PATHS)
def test_anthropic_count_tokens_400_uses_anthropic_envelope(tmp_path, path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers=_auth(app), json=_messages(
            messages=[{"role": "user", "content": [{"type": "image"}]}]))
    _assert_anthropic_error(response, 400, "invalid_request_error")


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_404_uses_anthropic_envelope(tmp_path, path, monkeypatch):
    from src.compat.openai.request import ModelNotFound
    from src.engine.executor import Executor

    async def _missing(_self, *_args, **_kwargs):
        raise ModelNotFound("model not found: glm-5.2")

    monkeypatch.setattr(Executor, "complete", _missing)
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers=_auth(app), json=_messages())
    _assert_anthropic_error(response, 404, "not_found_error")


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_429_uses_anthropic_envelope(tmp_path, path):
    from src.key_quota import KeyQuota

    app = _app(tmp_path)
    created = app.state.api_keys.create(
        "root", quota=json.dumps({"max_concurrency": 1}))
    # 手工占满并发名额，模拟同 Key 的另一在途请求
    app.state.services.key_quota.admit(created["id"],
                                       KeyQuota(max_concurrency=1))
    with TestClient(app) as client:
        response = client.post(path, headers={"x-api-key": created["api_key"]},
                               json=_messages())
    _assert_anthropic_error(response, 429, "rate_limit_error")
    assert int(response.headers["Retry-After"]) >= 1


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_503_uses_anthropic_envelope(tmp_path, path, monkeypatch):
    from src.engine.executor import Executor, NoHealthyCredential

    async def _exhausted(_self, *_args, **_kwargs):
        raise NoHealthyCredential("all credentials unavailable", retry_after=42)

    monkeypatch.setattr(Executor, "complete", _exhausted)
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers=_auth(app), json=_messages())
    _assert_anthropic_error(response, 503, "overloaded_error")
    assert response.headers["Retry-After"] == "42"


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_500_uses_anthropic_envelope(tmp_path, path, monkeypatch):
    from src.db.crypto import CredentialDecryptError

    async def _boom(_request):
        raise CredentialDecryptError("credential decryption failed")

    monkeypatch.setattr("src.api.endpoints.read_json_body", _boom)
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(path, headers=_auth(app), json=_messages())
    _assert_anthropic_error(response, 500, "api_error")


@pytest.mark.parametrize("path", _ANTHROPIC_MESSAGE_PATHS)
def test_anthropic_http_401_with_query_string_uses_envelope(tmp_path, path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post(f"{path}?beta=true", json=_messages())
    _assert_anthropic_error(response, 401, "authentication_error")


def test_chat_completions_keeps_openai_error_envelope(tmp_path):
    app = _app(tmp_path)
    token = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        unauth = client.post("/v1/chat/completions",
                             json={"messages": [{"role": "user", "content": "hi"}]})
        invalid = client.post("/v1/chat/completions",
                              headers={"Authorization": f"Bearer {token}"}, json={})
    assert unauth.status_code == 401
    assert unauth.json()["error"] == {
        "message": "invalid authentication credentials",
        "type": "api_error", "code": "invalid_api_key", "status": 401}
    assert invalid.status_code == 400
    invalid_body = invalid.json()["error"]
    assert invalid_body["type"] == "api_error"
    assert invalid_body["code"] == "invalid_request"
    assert invalid_body["status"] == 400
    assert "type" not in invalid.json()
