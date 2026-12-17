"""COD-271：CodeBuddy 裸 HTTP 500/502/503（无业务码）只换号、不记账号健康。"""

from __future__ import annotations

import logging

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import (
    Executor,
    ExecutorDeps,
    _error_type_for,
)
from src.engine.scheduler import Candidate, Scheduler
from src.provider.base import NO_PENALTY_KINDS, ErrKind
from src.provider.codebuddy.client import UpstreamHTTPError
from src.stats.collector import CONTROLLED_ERROR_TYPES
from tests.helpers.events import GOOD_EVENTS


class _Scripted:
    id = "codebuddy"

    def __init__(self, script: list) -> None:
        self.script = script
        self.calls = 0
        self.tokens: list[str] = []

    async def stream_chat(self, credential_data, _payload, _model):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        self.tokens.append(credential_data.get("bearer_token", ""))
        for item in self.script[index]:
            if isinstance(item, Exception):
                raise item
            yield item

    def list_models(self, _credential_data):
        return []


class _Collector:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def record(self, **fields) -> None:
        self.events.append(fields)


def _executor(credentials, script, collector, **kw):
    provider = _Scripted(script)
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": provider}, credentials=credentials,
        scheduler=Scheduler(**kw), default_model="glm-5.2", stats=collector))
    return executor, provider


def _request():
    return parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True})


def _add(credentials, token: str) -> str:
    return credentials.add(provider="codebuddy",
                           credential_data={"bearer_token": token})


def _credential(credentials, credential_id: str):
    return next(c for c in credentials.candidates()
                if c.credential_id == credential_id)


def test_bare_5xx_kind_is_zero_penalty():
    """UPSTREAM_SERVER 在 NO_PENALTY_KINDS：调度器零动作，统计落 upstream_error。"""
    assert ErrKind.UPSTREAM_SERVER in NO_PENALTY_KINDS
    assert _error_type_for(ErrKind.UPSTREAM_SERVER) == "upstream_error"
    assert "upstream_error" in CONTROLLED_ERROR_TYPES
    outcome = Scheduler().note_error(
        Candidate(credential_id="c", provider="codebuddy", err_count=2),
        ErrKind.UPSTREAM_SERVER, 1_700_000_000)
    assert outcome.cooling_until is None
    assert outcome.err_count == 2


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_bare_5xx_rotates_without_penalty(repo, status, caplog):
    """裸 5xx：不调 note_error、凭证健康不变，直接换到下一个凭证。"""
    credentials, db = repo
    ids = [_add(credentials, "a"), _add(credentials, "b")]
    collector = _Collector()
    executor, provider = _executor(
        credentials,
        [[UpstreamHTTPError(status, b"Internal Server Error")], GOOD_EVENTS],
        collector)
    with caplog.at_level(logging.WARNING):
        frames = [f async for f in executor.stream(_request(), username="alice")]
    assert frames
    assert provider.calls == 2 and set(provider.tokens) == {"a", "b"}
    for credential_id in ids:
        failed = _credential(credentials, credential_id)
        assert failed.cooling_until is None
        assert failed.err_count == 0
    # 日志通道可观察（kind=upstream_server），成功记账落在第二个凭证上
    assert any("kind=upstream_server" in r.getMessage() for r in caplog.records)
    assert collector.events[-1]["ok"] is True
    db.close()


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_bare_5xx_exhausted_records_observable_error_type(repo, status):
    """换号耗尽：留一行可检索的统计（按渠道 + error_type），且不罚号。"""
    credentials, db = repo
    credential_id = _add(credentials, "a")
    collector = _Collector()
    executor, _provider = _executor(
        credentials, [[UpstreamHTTPError(status, b"boom")]], collector,
        max_rotate=1)
    frames = [f async for f in executor.stream(_request(), username="alice")]
    assert b"no_healthy_credential" in b"".join(frames)
    failed = _credential(credentials, credential_id)
    assert failed.cooling_until is None
    assert failed.err_count == 0
    last = collector.events[-1]
    assert last["provider"] == "codebuddy"
    assert last["error_type"] == "upstream_error"
    assert last["error_type"] in CONTROLLED_ERROR_TYPES
    db.close()


async def test_coded_5xx_keeps_existing_classification(repo):
    """回归：带业务码的 5xx 仍按 OTHER 累计并调用 note_error。"""
    credentials, db = repo
    credential_id = _add(credentials, "a")
    collector = _Collector()
    executor, _provider = _executor(
        credentials, [[UpstreamHTTPError(500, b'{"code": 9999}')]], collector,
        max_rotate=1)
    frames = [f async for f in executor.stream(_request(), username="alice")]
    assert b"no_healthy_credential" in b"".join(frames)
    failed = _credential(credentials, credential_id)
    assert failed.err_count == 1
    assert failed.cooling_until is None
    db.close()
