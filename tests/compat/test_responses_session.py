"""`previous_response_id` 会话拼接：命中拼回前缀、未命中 400、开关与隔离。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.api.responses import _assistant_text, _SessionTurn
from src.compat.openai.request import ChatRequest, InvalidRequest
from src.config import Settings
from src.main import build_app
from src.provider.base import Event, EventKind, Quota, Usage
from tests.compat._support import build_compat_app
from tests.helpers.constants import SECRET

MODEL = "glm-5.2@codebuddy"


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
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "f", "arguments": "{}"}}])
            yield Event(kind=EventKind.FINISH, finish_reason="tool_calls")
            return
        yield Event(kind=EventKind.CONTENT, content="hi there")
        yield Event(kind=EventKind.USAGE,
                    usage=Usage(input_tokens=2, output_tokens=3))
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    async def probe_quota(self, credential_data):
        return Quota(remaining=10, total=10)

    async def list_models(self, credential_data):
        return []

    async def refresh(self, credential_data):
        return credential_data

    async def aclose(self):
        return None


def _app(tmp_path, provider=None, **overrides):
    if not overrides:
        return build_compat_app(tmp_path, provider or _Provider())
    application = build_app(
        Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                 ADMIN_USERNAMES="root", **overrides),
        providers={"codebuddy": provider or _Provider()})
    application.state.credentials.add(provider="codebuddy",
                                      credential_data={"bearer_token": "t"})
    return application


def _auth(app) -> dict:
    return {"Authorization": f"Bearer {app.state.api_keys.create('root')['api_key']}"}


def _ask(client, auth, payload: dict):
    return client.post("/v1/responses", headers=auth, json=payload)


def _stream_response_id(text: str) -> str:
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        data = json.loads(line[6:])
        if data["type"] == "response.completed":
            return data["response"]["id"]
    raise AssertionError("no response.completed frame")


def test_three_turns_only_send_the_delta(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one"})
        assert first.status_code == 200
        assert provider.last_payload["messages"] == [
            {"role": "user", "content": "turn one"}]

        second = _ask(client, auth, {"model": MODEL, "input": "turn two",
                                     "previous_response_id": first.json()["id"]})
        assert second.status_code == 200
        assert provider.last_payload["messages"] == [
            {"role": "user", "content": "turn one"},
            {"role": "assistant", "content": "hi there"},
            {"role": "user", "content": "turn two"}]

        third = _ask(client, auth, {"model": MODEL, "input": "turn three",
                                    "previous_response_id": second.json()["id"]})
    assert third.status_code == 200
    assert [m["content"] for m in provider.last_payload["messages"]] == [
        "turn one", "hi there", "turn two", "hi there", "turn three"]


def test_streamed_turn_can_be_continued(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one",
                                    "stream": True})
        response_id = _stream_response_id(first.text)
        second = _ask(client, auth, {"model": MODEL, "input": "turn two",
                                     "previous_response_id": response_id})
    assert second.status_code == 200
    assert provider.last_payload["messages"][0] == {
        "role": "user", "content": "turn one"}
    assert provider.last_payload["messages"][1]["role"] == "assistant"


def test_unknown_previous_response_id_400_without_upstream_call(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = _ask(client, _auth(app), {"model": MODEL, "input": "turn two",
                                             "previous_response_id": "resp_nope"})
    assert response.status_code == 400
    assert "send the full input" in response.json()["error"]["message"]
    assert provider.calls == 0


def test_other_api_key_is_a_miss(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one"})
        other = {"Authorization": "Bearer "
                 f"{app.state.api_keys.create('root')['api_key']}"}
        response = _ask(client, other, {"model": MODEL, "input": "turn two",
                                        "previous_response_id": first.json()["id"]})
    assert response.status_code == 400
    assert provider.calls == 1


def test_other_model_is_a_miss(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one"})
        response = _ask(client, auth, {"model": "glm-5@codebuddy", "input": "x",
                                       "previous_response_id": first.json()["id"]})
    assert response.status_code == 400
    assert provider.calls == 1


def test_text_response_is_cached_but_tool_call_turn_is_not(tmp_path):
    provider = _Provider("tools")
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one"})
        assert first.status_code == 200
        response = _ask(client, auth, {"model": MODEL, "input": "turn two",
                                       "previous_response_id": first.json()["id"]})
    assert response.status_code == 400


def test_streamed_tool_call_turn_is_not_cached(tmp_path):
    provider = _Provider("tools")
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        auth = _auth(app)
        first = _ask(client, auth, {"model": MODEL, "input": "turn one",
                                    "stream": True})
        response = _ask(client, auth, {
            "model": MODEL, "input": "turn two",
            "previous_response_id": _stream_response_id(first.text)})
    assert response.status_code == 400


def test_disabled_keeps_the_old_400_behaviour(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider, RESPONSES_SESSION_CACHE=False)
    with TestClient(app) as client:
        auth = _auth(app)
        # 不带历史 id 的请求照常成功（也覆盖「关闭时成功响应不写缓存」）
        ok = _ask(client, auth, {"model": MODEL, "input": "turn one"})
        assert ok.status_code == 200
        response = _ask(client, auth, {"model": MODEL, "input": "turn two",
                                       "previous_response_id": ok.json()["id"]})
    assert response.status_code == 400
    assert "RESPONSES_SESSION_CACHE=false" in response.json()["error"]["message"]


# ------------------------------------------------------------------ 单元分支

class _Repo:
    def __init__(self, entry=None) -> None:
        self.entry = entry
        self.puts: list[tuple[str, dict]] = []

    def get(self, _response_id, **_kwargs):
        return self.entry

    def put(self, response_id, **kwargs):
        self.puts.append((response_id, kwargs))


class _Settings:
    responses_session_cache = True
    responses_session_ttl_seconds = 86400
    responses_session_max_per_key = 200


class _Principal:
    key_id = "k1"


def _turn(repo, enabled=True) -> _SessionTurn:
    settings = _Settings()
    settings.responses_session_cache = enabled
    return _SessionTurn(repo, settings, _Principal())


def _request(messages) -> ChatRequest:
    return ChatRequest(model="m", messages=list(messages), stream=False, raw={})


def _text_output(text: str) -> list[dict]:
    return [{"type": "message", "content": [{"type": "output_text", "text": text}]}]


def test_attach_merges_history_after_system_and_records_prefix():
    repo = _Repo({"messages": [{"role": "user", "content": "old"}],
                  "output": "answer"})
    turn = _turn(repo)
    request = _request([{"role": "system", "content": "a"},
                        {"role": "system", "content": "b"},
                        {"role": "user", "content": "new"}])
    turn.attach(request, "resp_1")
    assert [m["content"] for m in request.messages] == ["a", "b", "old", "answer", "new"]
    assert request.raw["messages"] == request.messages
    turn.record_payload({"id": "resp_2", "output": _text_output("fresh")})
    response_id, kwargs = repo.puts[0]
    assert response_id == "resp_2"
    assert kwargs["messages"] == [{"role": "user", "content": "old"},
                                  {"role": "assistant", "content": "answer"},
                                  {"role": "user", "content": "new"}]
    assert kwargs["output"] == "fresh"
    assert kwargs["model"] == "m"


def test_attach_without_previous_id_does_not_touch_repo():
    repo = _Repo()
    turn = _turn(repo)
    request = _request([{"role": "user", "content": "hi"}])
    turn.attach(request, None)
    assert request.messages == [{"role": "user", "content": "hi"}]


def test_attach_disabled_raises():
    turn = _turn(_Repo(), enabled=False)
    with pytest.raises(InvalidRequest):
        turn.attach(_request([{"role": "user", "content": "hi"}]), "resp_1")


def test_attach_miss_raises():
    turn = _turn(_Repo(None))
    with pytest.raises(InvalidRequest):
        turn.attach(_request([{"role": "user", "content": "hi"}]), "resp_1")


def test_record_is_noop_without_request_id_or_output():
    repo = _Repo()
    turn = _turn(repo)
    # 还没 attach 过（没有请求上下文）
    turn.record_payload({"id": "resp_1", "output": _text_output("x")})
    turn.attach(_request([{"role": "user", "content": "hi"}]), None)
    turn.record_payload({"id": None, "output": _text_output("x")})
    turn.record_payload({"id": "resp_2", "output": _text_output("")})
    assert repo.puts == []


def test_record_payload_skips_tool_call_turns():
    repo = _Repo()
    turn = _turn(repo)
    turn.attach(_request([{"role": "user", "content": "hi"}]), None)
    turn.record_payload({"id": "resp_1", "output": [
        {"type": "function_call", "name": "f"}] + _text_output("x")})
    turn.record_payload({"id": "resp_2", "output": [
        {"type": "custom_tool_call", "name": "apply_patch"}] + _text_output("y")})
    assert repo.puts == []


def test_record_stream_requires_done_and_no_tool_calls():
    repo = _Repo()
    turn = _turn(repo)
    turn.attach(_request([{"role": "user", "content": "hi"}]), None)

    class _Translator:
        def __init__(self, *, done, tools, text="hi") -> None:
            self.done_sent = done
            self.has_tool_calls = tools
            self.output_text = text
            self.response_id = "resp_1"

    turn.record_stream(_Translator(done=False, tools=False))
    turn.record_stream(_Translator(done=True, tools=True))
    assert repo.puts == []
    turn.record_stream(_Translator(done=True, tools=False))
    assert repo.puts[0][0] == "resp_1"


def test_assistant_text_ignores_non_message_items():
    assert _assistant_text([{"type": "function_call"},
                            {"type": "message", "content": [
                                {"type": "output_text", "text": "a"},
                                {"type": "reasoning", "text": "b"}]}]) == "a"
