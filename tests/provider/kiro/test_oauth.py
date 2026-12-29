"""Kiro 设备码 + PKCE 登录轨（AWS SSO OIDC）：注册 / 待授权 / 降频 / 结束 / 成功。"""

from __future__ import annotations

import base64
import hashlib
import json

import httpx
import pytest

from src.provider.base import AuthFlow, UpstreamProtocolViolation
from src.provider.kiro.oauth import (
    EP_DEVICE_CODE,
    EP_REGISTER,
    ISSUER_URL,
    OAUTH_CLIENT_NAME,
    OAUTH_SCOPES,
    START_URL,
    KiroOAuth,
    pkce_pair,
)
from tests.provider.kiro._support import device_code_response, register_response
from tests.provider.kiro._support import oauth as _oauth


def test_pkce_pair_challenge_matches_verifier():
    verifier, challenge = pkce_pair()
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def test_start_registers_client_and_requests_device_code():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.path, body))
        if request.url.path == EP_REGISTER:
            return register_response()
        return device_code_response()

    o = _oauth(handler)
    session = await o.start("admin")
    assert session.flow is AuthFlow.POLL
    assert session.user_code == "uc-1"
    assert session.auth_url == "https://oidc.test/device?user_code=uc-1"
    assert session.interval == 5
    again = await o.start("admin")
    assert again.state == session.state
    assert len(calls) == 2
    register_path, register_body = calls[0]
    assert register_path == EP_REGISTER
    assert register_body["clientName"] == OAUTH_CLIENT_NAME
    assert register_body["scopes"] == list(OAUTH_SCOPES)
    assert register_body["issuerUrl"] == ISSUER_URL
    device_path, device_body = calls[1]
    assert device_path == EP_DEVICE_CODE
    assert device_body["clientId"] == "cid-1"
    assert device_body["startUrl"] == START_URL
    assert device_body["codeChallengeMethod"] == "S256"
    assert device_body["codeChallenge"]


async def test_start_rejects_failed_incomplete_and_non_json():
    def rejected(request):
        return httpx.Response(500, text="boom")

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(rejected).start("admin")

    def bad_register(request):
        return httpx.Response(200, json={"clientId": "cid-1"})

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(bad_register).start("admin")

    def bad_register_html(request):
        return httpx.Response(200, text="<html>waf</html>")

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(bad_register_html).start("admin")

    def device_fail(request):
        if request.url.path == EP_REGISTER:
            return register_response()
        return httpx.Response(400, json={"error": "invalid_request"})

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(device_fail).start("admin")

    def incomplete(request):
        if request.url.path == EP_REGISTER:
            return register_response()
        return httpx.Response(200, json={"deviceCode": "dc"})

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(incomplete).start("admin")

    def html(request):
        if request.url.path == EP_REGISTER:
            return register_response()
        return httpx.Response(200, text="<html>waf</html>")

    with pytest.raises(UpstreamProtocolViolation):
        await _oauth(html).start("admin")


async def test_poll_pending_and_slow_down_and_interval_default():
    responses = {"status": 400, "json": {"error": "authorization_pending"}}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response(interval=0)
        seen.append(json.loads(request.content))
        return httpx.Response(responses["status"], json=responses["json"])

    o = _oauth(handler)
    session = await o.start("admin")
    assert session.interval == 5
    assert await o.poll(session.state, "admin") is None
    responses["json"] = {"error": "slow_down"}
    assert await o.poll(session.state, "admin") is None
    assert seen[-1] == {
        "clientId": "cid-1", "clientSecret": "csec-1", "deviceCode": "dc-1",
        "grantType": "urn:ietf:params:oauth:grant-type:device_code",
        "codeVerifier": seen[-1]["codeVerifier"]}
    assert seen[-1]["codeVerifier"]


async def test_poll_server_error_and_missing_token_stay_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response()
        return httpx.Response(503, text="down")

    o = _oauth(handler)
    session = await o.start("admin")
    assert await o.poll(session.state, "admin") is None

    def empty_token(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response()
        return httpx.Response(200, json={"tokenType": "bearer"})

    o2 = _oauth(empty_token)
    session2 = await o2.start("admin")
    assert await o2.poll(session2.state, "admin") is None


async def test_poll_terminal_error_ends_login():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response()
        return httpx.Response(400, json={"error": "expired_token",
                                         "error_description": "expired"})

    o = _oauth(handler)
    session = await o.start("admin")
    with pytest.raises(UpstreamProtocolViolation) as error:
        await o.poll(session.state, "admin")
    assert "expired_token" in str(error.value)


async def test_poll_unknown_state_and_concurrent_consume():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response()
        return httpx.Response(200, json={"accessToken": "at", "email": "a@b.c"})

    o = _oauth(handler)
    with pytest.raises(UpstreamProtocolViolation):
        await o.poll("missing", "admin")

    session = await o.start("admin")
    o.store.consume = lambda *args, **kwargs: False   # 模拟已被别的轮询消费
    with pytest.raises(UpstreamProtocolViolation):
        await o.poll(session.state, "admin")


async def test_poll_success_returns_auth_result_with_client_registration():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_REGISTER:
            return register_response()
        if request.url.path == EP_DEVICE_CODE:
            return device_code_response()
        return httpx.Response(200, json={"accessToken": "at", "refreshToken": "rt",
                                         "expiresIn": 3600, "email": "a@b.c"})

    o = _oauth(handler)
    session = await o.start("admin")
    result = await o.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["access_token"] == "at"
    assert result.credential_data["refresh_token"] == "rt"
    assert result.credential_data["client_id"] == "cid-1"
    assert result.credential_data["client_secret"] == "csec-1"
    assert result.credential_data["expires_at"] > 0
    assert result.nickname == "a@b.c"


async def test_aclose_and_lazy_pool():
    bare = KiroOAuth()
    await bare.aclose()
    assert bare.host.endswith("amazonaws.com")

    lazy = KiroOAuth()
    pool = lazy._http
    assert pool is lazy._http
    await lazy.aclose()
    assert pool.is_closed
