"""Responses 出口：/v1/responses 端点契约（流式/非流式/400/鉴权）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from src.compat.openai.request import ChatRequest
from src.config import Settings
from src.main import build_app
from src.provider.base import ErrKind, Event, EventKind, Quota, Usage
from tests.compat._support import build_compat_app
from tests.helpers.constants import SECRET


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
        if self.scenario == "custom":
            yield Event(kind=EventKind.TOOL_CALLS, tool_calls=[
                {"index": 0, "id": "call_p", "type": "function",
                 "function": {"name": "apply_patch",
                              "arguments": json.dumps({"input": "*** Patch"})}}])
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

def _app(tmp_path, provider=None):
    return build_compat_app(tmp_path, provider or _Provider())

def _auth(app) -> dict:
    return {"Authorization": f"Bearer {app.state.api_keys.create('root')['api_key']}"}

def test_endpoint_stream_events(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "instructions": "sys", "input": "hi",
            "stream": True, "max_output_tokens": 32,
        })
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    names = [line[7:] for line in response.text.split("\n") if line.startswith("event: ")]
    assert names[0] == "response.created"
    assert names[-1] == "response.completed"
    assert "response.output_text.delta" in names

def test_endpoint_stream_keepalive_stays_comment(tmp_path, monkeypatch):
    """Responses 出口的心跳必须保持注释帧：该协议没有 ping 事件类型。"""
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
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi", "stream": True,
        })
    assert response.status_code == 200
    assert ": keepalive" in response.text
    assert "event: ping" not in response.text


def test_endpoint_non_stream(tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@codebuddy", "input": "hi"})
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "response"
    assert body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == "hi there"
    assert body["usage"]["total_tokens"] == 5
    assert provider.last_payload["messages"] == [{"role": "user", "content": "hi"}]

def test_endpoint_tool_call_stream(tmp_path):
    provider = _Provider("tools")
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi", "stream": True,
            "tools": [{"type": "function", "name": "f",
                       "parameters": {"type": "object"}}],
        })
    assert "response.function_call_arguments.done" in response.text
    item = json.loads([line[6:] for line in response.text.split("\n")
                       if line.startswith("data: ") and '"function_call"' in line][0])
    assert item["item"]["name"] == "f"

def test_endpoint_custom_tool_stream_round_trip(tmp_path):
    provider = _Provider("custom")
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "patch it", "stream": True,
            "tools": [{"type": "custom", "name": "apply_patch",
                       "description": "apply patch"}],
        })
    assert response.status_code == 200
    text = response.text
    assert "response.custom_tool_call_input.delta" in text
    assert "response.custom_tool_call_input.done" in text
    assert "response.function_call_arguments" not in text
    added = [json.loads(line[6:]) for line in text.split("\n")
             if line.startswith("data: ") and "output_item.added" in line][0]
    assert added["item"]["type"] == "custom_tool_call"
    assert added["item"]["input"] == ""
    completed = [json.loads(line[6:]) for line in text.split("\n")
                 if line.startswith("data: ") and "response.completed" in line][0]
    item = completed["response"]["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["call_id"] == "call_p"
    assert item["input"] == "*** Patch"
    bridged = provider.last_payload["tools"][0]["function"]
    assert bridged["name"] == "apply_patch"
    assert bridged["parameters"] == {
        "type": "object", "properties": {"input": {"type": "string"}},
        "required": ["input"]}


def test_endpoint_custom_tool_non_stream_round_trip(tmp_path):
    provider = _Provider("custom")
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "patch it",
            "tools": [{"type": "custom", "name": "apply_patch"}],
        })
    assert response.status_code == 200
    item = response.json()["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["call_id"] == "call_p"
    assert item["name"] == "apply_patch"
    assert item["input"] == "*** Patch"
    assert provider.last_payload["tools"][0]["function"]["name"] == "apply_patch"


def test_endpoint_replays_upstream_custom_history_and_merges_assistant_items(
        tmp_path):
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy",
            "input": [
                {"type": "reasoning",
                 "summary": [{"type": "summary_text", "text": "why"}]},
                {"type": "custom_tool_call", "name": "apply_patch",
                 "call_id": "call_p", "input": "*** Patch"},
                {"type": "custom_tool_call_output", "call_id": "call_p",
                 "output": "ok"},
                {"type": "message", "role": "user", "content": "next"},
            ],
            "tools": [{"type": "custom", "name": "apply_patch"}],
        })
    assert response.status_code == 200
    messages = provider.last_payload["messages"]
    assert [m["role"] for m in messages] == ["assistant", "tool", "user"]
    assert messages[0]["reasoning_content"] == "why"
    assert messages[0]["tool_calls"][0]["function"]["name"] == "apply_patch"
    assert json.loads(messages[0]["tool_calls"][0]["function"]["arguments"]) == {
        "input": "*** Patch"}
    assert messages[1] == {"role": "tool", "tool_call_id": "call_p",
                           "content": "ok"}


def test_endpoint_unsupported_param_400(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@codebuddy", "input": "hi",
                                     "store": True})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert "store=true" in response.json()["error"]["message"]

def test_endpoint_unknown_provider_400(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@nope", "input": "hi",
                                     "stream": True})
    assert response.status_code == 400
    assert "unknown provider" in response.json()["error"]["message"]

def test_endpoint_requires_api_key(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", json={"model": "m", "input": "hi"})
    assert response.status_code == 401

def test_endpoint_no_healthy_credential_returns_503(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"codebuddy": _Provider()})
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@codebuddy", "input": "hi"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_healthy_credential"

def test_stream_error_frame_prefers_translator_then_falls_back():
    """`_stream_error_frame`：translator 有 error_frame 就用它，否则 chat 兜底。"""
    from src.engine.executor import _stream_error_frame

    class _WithFrame:
        def error_frame(self, message, code):
            return f"custom:{code}".encode()

    class _WithoutFrame:
        pass

    assert _stream_error_frame(_WithFrame(), "m", "c") == b"custom:c"
    fallback = _stream_error_frame(_WithoutFrame(), "m", "c")
    assert b'"code": "c"' in fallback
    assert fallback.endswith(b"data: [DONE]\n\n")
    assert _stream_error_frame(None, "m", "c") == fallback

def test_endpoint_malformed_json_400(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               content=b"{not json",
                               headers_extra=None) if False else client.post(
            "/v1/responses", content=b"{not json",
            headers={**_auth(app), "Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"

def test_stream_request_level_rejection_returns_400_before_headers(tmp_path):
    """首帧就是请求级错误（4001）：现在直接在头阶段回 400 JSON。

    此前 200 头先发出，只能以 `response.failed` 事件收尾，Codex 会把「模型
    不属于该上游」当成成功响应继续重试。延迟发头后，未出帧的请求级错误
    可返回真正的 400。
    """

    class Rejecting(_Provider):
        async def stream_chat(self, credential_data, payload, model):
            yield Event(kind=EventKind.ERROR, error_code=4001,
                        error_message="model not available",
                        error_kind=ErrKind.INVALID)

    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"codebuddy": Rejecting()})
    app.state.credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@codebuddy", "input": "hi",
                                     "stream": True})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert "response.failed" not in response.text


def test_stream_midway_rejection_emits_failed_event(tmp_path):
    """已出帧后再遇请求级错误：半截输出不可回滚，仍以 response.failed 收尾。"""

    class MidwayRejecting(_Provider):
        async def stream_chat(self, credential_data, payload, model):
            yield Event(kind=EventKind.CONTENT, content="partial")
            yield Event(kind=EventKind.ERROR, error_code=4001,
                        error_message="model not available",
                        error_kind=ErrKind.INVALID)

    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"codebuddy": MidwayRejecting()})
    app.state.credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app),
                               json={"model": "glm-5.2@codebuddy", "input": "hi",
                                     "stream": True})
    assert response.status_code == 200
    assert "response.failed" in response.text
    assert '"invalid_request"' in response.text
    assert "partial" in response.text

def test_endpoint_model_alias_and_session_indicator(tmp_path):
    """prompt_cache_key 透传到上游，供会话粘性使用。"""
    provider = _Provider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi",
            "prompt_cache_key": "thread-1"})
    assert provider.last_payload["prompt_cache_key"] == "thread-1"


# -------------------------------------------------- web_search 托管检索接线

class _SearchProvider(_Provider):
    """额外的内置检索实现（`/agenttool/v1/search` 的渠道替身）。"""

    def __init__(self, status: int | None = None) -> None:
        super().__init__()
        self.status = status
        self.queries: list[str] = []

    async def search_web(self, credential_data, *, query, max_results=5,
                         allowed_domains=None, blocked_domains=None,
                         freshness=None):
        from src.provider.codebuddy.tools import ToolRejected

        self.queries.append(query)
        if self.status is not None:
            raise ToolRejected(self.status, "nope")
        return {"provider": "p", "total_results": 1, "response_time_ms": 5,
                "results": [{"title": "Doc", "url": "https://d", "snippet": "s",
                             "favicon": "ignored"}]}


def test_endpoint_web_search_is_executed_and_backfilled(tmp_path):
    """`web_search` 不再被丢弃：网关自己检索，命中作为 `web_search_call` 回填。"""
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "what is new?",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 200
    body = response.json()
    item = body["output"][0]
    assert item["type"] == "web_search_call"
    assert item["action"] == {"type": "search", "query": "what is new?"}
    assert item["results"] == [
        {"title": "Doc", "url": "https://d", "snippet": "s", "date": None}]
    assert body["output"][1]["type"] == "message"
    assert provider.queries == ["what is new?"]
    system = provider.last_payload["messages"][0]
    assert system["role"] == "system"
    assert "https://d" in system["content"]
    assert "tools" not in provider.last_payload


def test_endpoint_web_search_stream_prepends_item(tmp_path):
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "q", "stream": True,
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 200
    added = [json.loads(line[6:]) for line in response.text.split("\n")
             if line.startswith("data: ") and "output_item.added" in line]
    assert added[0]["item"]["type"] == "web_search_call"
    assert added[0]["output_index"] == 0
    completed = [json.loads(line[6:]) for line in response.text.split("\n")
                 if line.startswith("data: ") and "response.completed" in line][0]
    assert completed["response"]["output"][0]["type"] == "web_search_call"


def test_endpoint_web_search_no_healthy_credential_records_tool(tmp_path, monkeypatch):
    """内置检索无可用号：记录 no_healthy_credential 计量并原样上抛 NoHealthyCredential。"""
    from src.api import responses as api_responses
    from src.engine.executor import NoHealthyCredential

    async def boom(*_args, **_kwargs):
        raise NoHealthyCredential("no creds")

    monkeypatch.setattr(api_responses, "search_web", boom)
    app = _app(tmp_path, _SearchProvider())
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "q",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 503


def test_record_tool_skips_without_stats_and_swallows_errors(monkeypatch):
    """计量旁路：无 stats 直接跳过，写失败只告警不影响响应。"""
    from types import SimpleNamespace

    from src.api import responses as api_responses

    class _NoStats:
        stats = None

    api_responses._record_tool(
        _NoStats(), SimpleNamespace(username="u"), "m", {},
        ok=True, results=1, error_type=None, started=0.0)

    class _BadStats:
        def record(self, **_kwargs):
            raise RuntimeError("db down")

    warnings: list[object] = []
    monkeypatch.setattr(api_responses.logger, "warning",
                        lambda *args, **_kw: warnings.append(args))
    api_responses._record_tool(
        SimpleNamespace(stats=_BadStats()), SimpleNamespace(username="u"), "m",
        {"provider": "p", "credential_id": 7},
        ok=False, results=0, error_type="upstream_error", started=0.0)
    assert warnings


def test_endpoint_web_search_failure_is_readable_400(tmp_path):
    app = _app(tmp_path, _SearchProvider(status=429))
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "q",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 400
    assert "web_search failed" in response.json()["error"]["message"]


def test_search_sink_prelude_is_idempotent_and_delegates():
    """`_SearchSink`：只补一次前置条目，其余属性透给真正的翻译器。"""
    from src.api.responses import _SearchSink
    from src.compat.responses.response import ResponsesStreamTranslator

    class _Turn:
        def record_stream(self, _translator):
            return None

    delegate = ResponsesStreamTranslator("m")
    sink = _SearchSink(delegate, ("q", [{"title": "Doc", "url": "https://d",
                                         "snippet": ""}]), _Turn())
    frames = b"".join(sink.finish())
    assert frames.count(b"web_search_call") >= 2      # added + done
    # 第二次不再重复注入（`_prelude` 只发一次）
    assert b"".join(sink.translate(Event(kind=EventKind.FINISH,
                                          finish_reason="stop"))).count(
        b"web_search_call") == 0
    sink.usage = Usage(input_tokens=1, output_tokens=1)
    assert delegate.usage is sink.usage


def test_sources_keeps_string_date_and_skips_non_objects():
    """`_sources` 输出带 `date`（string 原样保留，缺失/非 string → null），跳过非对象。"""
    from src.api.responses import _sources

    assert _sources([{"title": "T", "url": "https://d", "date": "2026-01-02"},
                     "junk",
                     {"url": "https://e", "date": 1}]) == [
        {"title": "T", "url": "https://d", "snippet": "", "date": "2026-01-02"},
        {"title": "", "url": "https://e", "snippet": "", "date": None}]


def test_inject_instructions_skips_empty_snippet():
    """命中条目没有摘要时不写空行（`snippet` 可选）。"""
    from src.api.responses import _inject_instructions

    chat = ChatRequest(model="m", messages=[{"role": "user", "content": "q"}],
                       stream=False, raw={})
    _inject_instructions(chat, "q", [{"title": "T", "url": "https://d",
                                      "snippet": ""}])
    assert chat.messages[0]["role"] == "system"
    assert "1. T — https://d" in chat.messages[0]["content"]
    assert chat.messages[0]["content"].count("\n") == 2


def test_inject_instructions_merges_into_existing_system():
    """客户端自带的 `instructions` 已在首条 system 里：合并，不造两条。"""
    from src.api.responses import _inject_instructions

    chat = ChatRequest(model="m",
                       messages=[{"role": "system", "content": "you are codex"}],
                       stream=False, raw={})
    _inject_instructions(chat, "q", [{"title": "T", "url": "https://d",
                                      "snippet": "s"}])
    assert len(chat.messages) == 1
    assert chat.messages[0]["content"].endswith("\n\nyou are codex")


def test_endpoint_web_search_respects_quota_before_searching(tmp_path):
    """配额拒绝发生在检索**之前**：不多消耗一次凭证池检索额度。"""
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    app.state.user_repo.set_policy("root", allowed_models="",
                                   quota=json.dumps({"rpm": 1}))
    payload = {"model": "glm-5.2@codebuddy", "input": "q",
               "tools": [{"type": "web_search"}]}
    with TestClient(app) as client:
        assert client.post("/v1/responses", headers=_auth(app),
                           json=payload).status_code == 200
        blocked = client.post("/v1/responses", headers=_auth(app), json=payload)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["type"] == "quota_exceeded"
    assert provider.queries == ["q"]        # 第二次没发检索
    assert provider.calls == 1


def test_hosted_search_twice_reuses_created_event():
    """第二次 `hosted_search` 不再重发 `response.created`（同一响应一个）。"""
    from src.compat.responses.response import ResponsesStreamTranslator

    translator = ResponsesStreamTranslator("m")
    b"".join(translator.hosted_search("a", []))
    second = b"".join(translator.hosted_search("b", []))
    assert b"response.created" not in second
    assert b"web_search_call" in second


def _usage_events(app) -> int:
    """已落库的用量明细条数（副作用断言：压缩降级不该写统计）。"""
    return app.state.stats_collector._db.connect().execute(
        "SELECT COUNT(*) AS c FROM usage_events").fetchone()["c"]


def test_compact_endpoint_requires_api_key(tmp_path):
    """`/v1/responses/compact` 鉴权与 `/v1/responses` 一致：无 Key 即 401。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses/compact", json={"model": "m"})
    assert response.status_code == 401


def test_compact_endpoint_returns_readable_400_without_side_effects(tmp_path):
    """合法 Key → 400 可读错误（不是 404），且不选号 / 不写统计。"""
    provider = _Provider()
    app = _app(tmp_path, provider)
    before = _usage_events(app)
    with TestClient(app) as client:
        response = client.post("/v1/responses/compact", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy",
            "input": [{"type": "compaction", "encrypted_content": "x"}],
        })
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["type"] and error["message"]
    assert "/v1/responses/compact" in error["message"]
    assert "client side" in error["message"]
    assert provider.calls == 0
    assert _usage_events(app) == before


def test_compact_endpoint_malformed_json_is_same_400(tmp_path):
    """请求体非法 JSON 也归同一 400 形状，不 500、不 404。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses/compact", headers=_auth(app),
                               content=b"{not json")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert "not valid JSON" in response.json()["error"]["message"]


def test_endpoint_web_search_returns_tool_usage_and_records_event(tmp_path):
    """COD-335：检索响应 usage 带 tool_usage 计数，且落一条工具计量事件。"""
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 200
    body = response.json()
    assert body["usage"]["tool_usage"] == {"web_search": {"num_requests": 1}}
    conn = app.state.stats_collector._db.connect()
    rows = conn.execute(
        "SELECT tool_type, tool_calls, tool_results, ok, provider, credential_id, "
        "api_key_id, error_type FROM usage_events WHERE tool_type IS NOT NULL"
    ).fetchall()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["tool_type"] == "web_search" and row["tool_calls"] == 1
    assert row["tool_results"] == 1 and row["ok"] == 1
    assert row["provider"] == "codebuddy"
    assert row["credential_id"] and row["api_key_id"]
    assert row["error_type"] is None


def test_endpoint_web_search_stream_tool_usage_and_failure_event(tmp_path):
    """流式最终 usage 带 tool_usage；失败检索也落工具计量行并标失败。"""
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi", "stream": True,
            "tools": [{"type": "web_search"}],
        })
    completed = [json.loads(line[6:]) for line in response.text.split("\n")
                 if line.startswith("data: ") and "response.completed" in line][0]
    assert completed["response"]["usage"]["tool_usage"] == {
        "web_search": {"num_requests": 1}}

    failing = _app(tmp_path / "fail", _SearchProvider(status=429))
    with TestClient(failing) as client:
        response = client.post("/v1/responses", headers=_auth(failing), json={
            "model": "glm-5.2@codebuddy", "input": "hi",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 400
    conn = failing.state.stats_collector._db.connect()
    row = conn.execute(
        "SELECT tool_type, tool_calls, ok, error_type FROM usage_events "
        "WHERE tool_type IS NOT NULL").fetchone()
    assert (row["tool_type"], row["tool_calls"], row["ok"], row["error_type"]) == (
        "web_search", 1, 0, "upstream_error")


def test_endpoint_web_search_without_healthy_credential_records_failure(tmp_path):
    """COD-335：检索无可用凭证 → 503，并落一条 no_healthy_credential 工具计量。"""
    provider = _SearchProvider()
    app = _app(tmp_path, provider)
    for candidate in app.state.credentials.candidates(["codebuddy"]):
        app.state.credentials.delete(candidate.credential_id)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi",
            "tools": [{"type": "web_search"}],
        })
    assert response.status_code == 503
    conn = app.state.stats_collector._db.connect()
    row = conn.execute(
        "SELECT tool_type, tool_calls, tool_results, ok, error_type "
        "FROM usage_events WHERE tool_type IS NOT NULL").fetchone()
    assert (row["tool_type"], row["tool_calls"], row["tool_results"], row["ok"],
            row["error_type"]) == ("web_search", 1, 0, 0, "no_healthy_credential")
    assert provider.queries == []


def test_search_metric_is_noop_without_stats_and_swallows_write_errors(tmp_path):
    """`_record_tool`：未接统计时直接返回；统计写失败只告警不回滚检索。"""
    from src.api.responses import _record_tool

    class _Principal:
        username = "root"

    class _Stats:
        def __init__(self, boom: bool) -> None:
            self.boom = boom
            self.rows: list[dict] = []

        def record(self, **row):
            if self.boom:
                raise RuntimeError("disk full")
            self.rows.append(row)

    services = _app(tmp_path, _SearchProvider()).state.services

    # stats 为 None（测试替身/未接统计）：不做任何记账
    services.stats = None
    _record_tool(services, _Principal(), "glm-5.2@codebuddy",
                 {}, ok=True, results=0, error_type=None, started=0.0)
    # stats 写失败只告警，不把异常抛给检索链路
    services.stats = _Stats(True)
    _record_tool(services, _Principal(), "glm-5.2@codebuddy",
                 {}, ok=True, results=0, error_type=None, started=0.0)
    # 正常写入路径：ok / 计数落库
    stats = _Stats(False)
    services.stats = stats
    _record_tool(services, _Principal(), "glm-5.2@codebuddy",
                 {"provider": "codebuddy", "credential_id": "c1"},
                 ok=True, results=2, error_type=None, started=0.0)
    row = stats.rows[0]
    assert row["latency_ms"] >= 0
    assert {**row, "latency_ms": 0} == {
        "username": "root", "provider": "codebuddy", "credential_id": "c1",
        "model": "glm-5.2@codebuddy", "ok": True, "error_type": None,
        "latency_ms": 0, "tool_type": "web_search", "tool_calls": 1,
        "tool_results": 2}


def test_endpoint_without_web_search_has_no_tool_usage(tmp_path):
    """未触发 web_search 的请求：响应无 tool_usage，也不写工具计量行。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/v1/responses", headers=_auth(app), json={
            "model": "glm-5.2@codebuddy", "input": "hi",
        })
    assert "tool_usage" not in response.json()["usage"]
    conn = app.state.stats_collector._db.connect()
    assert conn.execute(
        "SELECT COUNT(*) c FROM usage_events WHERE tool_type IS NOT NULL"
    ).fetchone()["c"] == 0


def test_tool_usage_merges_upstream_count_without_double_counting():
    """上游已报 web_search 计数与网关执行次数取较大值，不叠加。"""
    from src.compat.responses.response import _usage_payload

    upstream = Usage(input_tokens=1, output_tokens=1, web_search_requests=3)
    payload = _usage_payload(upstream, web_search_requests=1)
    assert payload["tool_usage"] == {"web_search": {"num_requests": 3}}
    payload = _usage_payload(Usage(input_tokens=1, output_tokens=1),
                             web_search_requests=2)
    assert payload["tool_usage"] == {"web_search": {"num_requests": 2}}
    assert "tool_usage" not in _usage_payload(None)
