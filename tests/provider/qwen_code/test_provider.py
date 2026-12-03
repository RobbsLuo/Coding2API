"""QwenCodeProvider 委托、预刷新、身份与装配默认值。"""

from __future__ import annotations

import httpx

from src.provider.base import ErrKind, EventKind, Quota, UpstreamReloginRequired
from src.provider.qwen_code import QwenCodeProvider
from src.provider.qwen_code.client import DEFAULT_HOST, EP_CHAT, EP_MODELS, EP_TOKEN
from src.provider.qwen_code.credential import QwenCredential
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_text_done as _sse
from tests.provider.qwen_code._support import client as _client


def test_default_id_and_client_host():
    provider = QwenCodeProvider()
    assert provider.id == "qwen_code"
    assert provider.client.host == DEFAULT_HOST


def test_import_credential_and_identity():
    provider = QwenCodeProvider()
    assert provider.import_credential({"access_token": "at"}) == {"access_token": "at"}
    assert isinstance(provider.credential_from({"access_token": "at"}), QwenCredential)
    assert provider.login_identity({"access_token": "at", "account": "a@b.c"}) == "a@b.c"
    hashed = provider.login_identity({"access_token": "at"})
    assert hashed.startswith("qw-") and "at" not in hashed


def test_classify_delegates():
    provider = QwenCodeProvider()
    assert provider.classify(429, b"") is ErrKind.SOFT
    assert provider.classify(401, b"") is ErrKind.DEAD


async def test_refresh_rotates_and_keeps_extra_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_TOKEN
        return httpx.Response(200, json={"access_token": "at2", "refresh_token": "rt2",
                                         "expires_in": 60})

    provider = QwenCodeProvider(client=_client(handler))
    data = {"access_token": "at1", "refresh_token": "rt1", "custom": "keep"}
    refreshed = await provider.refresh(data)
    assert refreshed["access_token"] == "at2"
    assert refreshed["refresh_token"] == "rt2"
    assert refreshed["custom"] == "keep"


async def test_refresh_without_refresh_token_is_noop():
    provider = QwenCodeProvider()
    data = {"access_token": "at"}
    assert await provider.refresh(data) is data


async def test_refresh_propagates_relogin_required():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    provider = QwenCodeProvider(client=_client(handler))
    try:
        await provider.refresh({"access_token": "at", "refresh_token": "rt"})
    except UpstreamReloginRequired:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamReloginRequired")


async def test_probe_quota_guards_missing_token_and_delegates():
    provider = QwenCodeProvider()
    quota = await provider.probe_quota({})
    assert isinstance(quota, Quota)
    assert quota.probe_failed is True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"quota": {"remaining": 5, "total": 10}})

    provider = QwenCodeProvider(client=_client(handler))
    quota = await provider.probe_quota({"access_token": "at"})
    assert quota.remaining == 5.0


async def test_list_models_requires_token_and_uses_resource_url():
    provider = QwenCodeProvider()
    try:
        await provider.list_models({})
    except Exception as error:  # noqa: BLE001
        assert "missing access_token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.url.path == EP_MODELS
        return httpx.Response(200, json={"data": [{"id": "qwen3-max"}]})

    provider = QwenCodeProvider(client=_client(handler))
    models = await provider.list_models({"access_token": "at",
                                        "resource_url": "https://portal.qwen.ai"})
    assert [m.id for m in models] == ["qwen3-max"]
    assert seen == ["https://portal.qwen.ai/api/v2/models"]


async def test_stream_chat_requires_token_and_delegates():
    provider = QwenCodeProvider()
    try:
        [event async for event in provider.stream_chat({}, {"messages": []}, "qwen3")]
    except Exception as error:  # noqa: BLE001
        assert "missing access_token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_CHAT
        return httpx.Response(200, text=_sse(chunk({"content": "hi"})))

    provider = QwenCodeProvider(client=_client(handler))
    events = [event async for event in provider.stream_chat(
        {"access_token": "at"}, {"messages": []}, "qwen3")]
    assert events[0].kind is EventKind.CONTENT


async def test_aclose_releases_pool():
    provider = QwenCodeProvider(client=_client(lambda request: httpx.Response(200)))
    await provider.aclose()
