"""KiroProvider 委托、预刷新、身份、静态模型与装配默认值。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import ErrKind, EventKind, UpstreamProtocolViolation
from src.provider.kiro import DEFAULT_MODELS, KiroProvider
from src.provider.kiro.client import DEFAULT_CHAT_HOST, EP_TOKEN
from src.provider.kiro.credential import KiroCredential
from tests.provider.kiro._support import client as _client
from tests.provider.kiro._support import event_frame


def test_default_id_host_and_models():
    provider = KiroProvider()
    assert provider.id == "kiro"
    assert provider.client.host == DEFAULT_CHAT_HOST
    assert DEFAULT_MODELS[0][0] == "claude-sonnet-4.5"


def test_import_credential_and_identity():
    provider = KiroProvider()
    assert provider.import_credential({"access_token": "at"}) == {
        "access_token": "at", "region": "us-east-1"}
    assert isinstance(provider.credential_from({"access_token": "at"}), KiroCredential)
    assert provider.login_identity({"access_token": "at", "account": "a@b.c"}) == "a@b.c"


def test_classify_delegates():
    provider = KiroProvider()
    assert provider.classify(429, b"") is ErrKind.SOFT
    assert provider.classify(401, b"") is ErrKind.DEAD


async def test_refresh_no_token_returns_input():
    provider = KiroProvider()
    assert await provider.refresh({"access_token": "at"}) == {"access_token": "at"}


async def test_refresh_uses_client():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        return httpx.Response(200, json={"accessToken": "at2", "expiresIn": 60})

    provider = KiroProvider(client=_client(handler))
    data = await provider.refresh({"access_token": "at", "refresh_token": "rt"})
    assert data["access_token"] == "at2"


async def test_probe_quota_is_unknown():
    quota = await KiroProvider().probe_quota({"access_token": "at"})
    assert quota.probe_failed is True


async def test_list_models_and_missing_credential():
    provider = KiroProvider()
    models = await provider.list_models({"access_token": "at"})
    assert [m.id for m in models] == [raw for raw, _ in DEFAULT_MODELS]
    with pytest.raises(UpstreamProtocolViolation):
        await provider.list_models({})


async def test_stream_chat_delegates_and_requires_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=event_frame(
            "assistantResponseEvent", {"content": "hi"}))

    provider = KiroProvider(client=_client(handler))
    events = [e async for e in provider.stream_chat(
        {"access_token": "at"}, {"messages": [{"content": "hi"}]}, "m")]
    assert [e.kind for e in events] == [EventKind.CONTENT, EventKind.FINISH]
    with pytest.raises(UpstreamProtocolViolation):
        [e async for e in provider.stream_chat(
            {}, {"messages": [{"content": "hi"}]}, "m")]


async def test_aclose_closes_client():
    provider = KiroProvider()
    await provider.aclose()
