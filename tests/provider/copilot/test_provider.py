"""CopilotProvider 委托、预刷新、身份与装配默认值。"""

from __future__ import annotations

import httpx

from src.provider.base import ErrKind, EventKind, Quota
from src.provider.copilot import CopilotProvider
from src.provider.copilot.client import COPILOT_HOST, EP_CHAT, EP_MODELS, EP_TOKEN
from src.provider.copilot.credential import CopilotCredential
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_text_done as _sse
from tests.provider.copilot._support import client as _client


def test_default_id_and_client_hosts():
    provider = CopilotProvider()
    assert provider.id == "copilot"
    assert provider.client.host == COPILOT_HOST


def test_import_credential_normalizes_shape():
    provider = CopilotProvider()
    assert provider.import_credential({"github_token": "gho_x"}) == {"github_token": "gho_x"}


def test_credential_from_and_login_identity():
    provider = CopilotProvider()
    credential = provider.credential_from({"github_token": "gho", "username": "octocat"})
    assert isinstance(credential, CopilotCredential)
    assert provider.login_identity({"github_token": "gho", "username": "octocat"}) == (
        "octocat")
    hashed = provider.login_identity({"github_token": "gho"})
    assert hashed.startswith("gh-") and "gho" not in hashed


def test_classify_delegates():
    provider = CopilotProvider()
    assert provider.classify(429, b"") is ErrKind.SOFT
    assert provider.classify(401, b"") is ErrKind.DEAD


async def test_refresh_exchanges_and_keeps_extra_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        return httpx.Response(200, json={"token": "cp2", "expires_at": 1_800_000_000})

    provider = CopilotProvider(client=_client(handler))
    data = {"github_token": "gho", "username": "octocat", "custom": "keep"}
    refreshed = await provider.refresh(data)
    assert refreshed["copilot_token"] == "cp2"
    assert refreshed["expires_at"] == 1_800_000_000
    assert refreshed["custom"] == "keep"


async def test_refresh_without_github_token_is_noop():
    provider = CopilotProvider()
    data = {"copilot_token": "cp"}
    assert await provider.refresh(data) is data


async def test_probe_quota_delegates_and_guards_missing_token():
    provider = CopilotProvider()
    quota = await provider.probe_quota({})
    assert isinstance(quota, Quota)
    assert quota.probe_failed is True


async def test_list_models_requires_token():
    provider = CopilotProvider()
    try:
        await provider.list_models({})
    except Exception as error:  # noqa: BLE001
        assert "missing token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_list_models_refreshes_expired_token():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"token": "cp2", "expires_at": 9_999_999_999})
        assert request.url.path == EP_MODELS
        assert request.headers["authorization"] == "Bearer cp2"
        return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

    provider = CopilotProvider(client=_client(handler))
    models = await provider.list_models({"github_token": "gho", "copilot_token": "cp1",
                                        "expires_at": 1})
    assert [m.id for m in models] == ["gpt-4o"]


async def test_stream_chat_requires_token():
    provider = CopilotProvider()
    try:
        [event async for event in provider.stream_chat({}, {"messages": []}, "gpt-4o")]
    except Exception as error:  # noqa: BLE001
        assert "missing token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_stream_chat_delegates_with_pacer_bucket():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_CHAT
        return httpx.Response(200, text=_sse(chunk({"content": "hi"})))

    provider = CopilotProvider(client=_client(handler))
    events = [event async for event in provider.stream_chat(
        {"github_token": "gho", "copilot_token": "cp", "expires_at": 9_999_999_999},
        {"messages": []}, "gpt-4o")]
    assert events[0].kind is EventKind.CONTENT


async def test_aclose_releases_pool():
    provider = CopilotProvider(client=_client(lambda request: httpx.Response(200)))
    await provider.aclose()
