"""Executor 侧占位符往返开关：出站占位符 + 响应还原 + 缓存禁用。"""

from __future__ import annotations

import json

from src.compat.openai.request import parse_chat_request
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import ApiKeyRepository, CredentialRepository
from src.engine.executor import Executor, ExecutorDeps
from src.engine.response_cache import ResponseCache
from src.engine.scheduler import Scheduler
from src.provider.base import Event, EventKind
from tests.helpers.constants import SECRET


def _repo(tmp_path):
    db = Database(tmp_path / "e.sqlite3")
    apply_schema(db.connect())
    repo = CredentialRepository(db, CredentialCipher(SECRET))
    repo.add(provider="trae", credential_data={"accessToken": "a"})
    return repo, ApiKeyRepository(db), db


async def test_roundtrip_off_keeps_one_way_redaction(tmp_path):
    credentials, _keys, db = _repo(tmp_path)
    seen: list[dict] = []

    class Provider:
        id = "trae"

        async def stream_chat(self, _credential_data, payload, _model):
            seen.append(payload)
            yield Event(kind=EventKind.CONTENT, content="reply [email]")
            yield Event(kind=EventKind.FINISH, finish_reason="stop")

    executor = Executor(ExecutorDeps(
        providers={"trae": Provider()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2",
        privacy_rules=lambda: "email"))
    result = await executor.complete(parse_chat_request(
        {"messages": [{"role": "user", "content": "mail a@b.com"}]}))
    assert seen[0]["messages"][0]["content"] == "mail [email]"
    assert result["choices"][0]["message"]["content"] == "reply [email]"
    db.close()


async def test_roundtrip_on_restores_complete_and_stream(tmp_path):
    credentials, _keys, db = _repo(tmp_path)
    seen: list[dict] = []
    script = [
        Event(kind=EventKind.CONTENT, content="{{EMA"),
        Event(kind=EventKind.CONTENT, content="IL_0001}}"),
        Event(kind=EventKind.REASONING, content="想 {{EMAIL_0001}}"),
        Event(kind=EventKind.TOOL_CALLS, tool_calls=[
            {"index": 0, "function": {"name": "f",
                                      "arguments": '{"e":"{{EMAIL_0001}}"}'}}]),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ]

    class Provider:
        id = "trae"

        async def stream_chat(self, _credential_data, payload, _model):
            seen.append(payload)
            for event in script:
                yield event

    executor = Executor(ExecutorDeps(
        providers={"trae": Provider()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2",
        privacy_rules=lambda: "email",
        privacy_placeholder_roundtrip=lambda: True))
    result = await executor.complete(parse_chat_request(
        {"messages": [{"role": "user", "content": "mail a@b.com"}]}))
    assert seen[0]["messages"][0]["content"] == "mail {{EMAIL_0001}}"
    message = result["choices"][0]["message"]
    assert message["content"] == "a@b.com"
    assert message["reasoning_content"] == "想 a@b.com"
    assert message["tool_calls"][0]["function"]["arguments"] == '{"e":"a@b.com"}'

    # 流式路径同一映射表：跨 chunk 占位符拼齐后还原
    frames = [frame async for frame in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "mail a@b.com"}],
         "stream": True}))]
    text = b"".join(frames).decode()
    assert "a@b.com" in text
    assert "{{EMAIL_0001}}" not in text
    db.close()


async def test_roundtrip_disables_response_cache(tmp_path):
    credentials, _keys, db = _repo(tmp_path)
    cache = ResponseCache(enabled=True, ttl_seconds=60, max_entries=10)
    script = [
        Event(kind=EventKind.CONTENT, content="{{EMAIL_0001}}"),
        Event(kind=EventKind.FINISH, finish_reason="stop"),
    ]

    class Provider:
        id = "trae"
        calls = 0

        async def stream_chat(self, _credential_data, payload, _model):
            self.calls += 1
            for event in script:
                yield event

    provider = Provider()
    executor = Executor(ExecutorDeps(
        providers={"trae": provider}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2",
        privacy_rules=lambda: "email",
        privacy_placeholder_roundtrip=lambda: True,
        response_cache=cache))
    request = parse_chat_request({"messages": [{"role": "user", "content": "a@b.com"}]})
    await executor.complete(request)
    await executor.complete(request)
    assert provider.calls == 2
    assert cache.stats()["entries"] == 0
    assert json.dumps(cache.stats())
    db.close()
