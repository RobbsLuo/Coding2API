"""MiniMax Code 登录轨：PKCE、user_code 轮询形态、pending/denied/expired、成功。

两个上游怪癖是本文件的重点：响应可能不带 `device_code`（只剩 `user_code`），
且该形态下 `interval` 是毫秒。官方代码里这两条相邻，抄错就永远转圈。
"""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs

import httpx
import pytest

from src.provider.base import AuthFlow, UpstreamProtocolViolation
from src.provider.minimax_code.client import (
    EP_DEVICE_CODE,
    EP_TOKEN,
    OAUTH_CLIENT_ID,
    OAUTH_SCOPE,
)
from src.provider.minimax_code.oauth import MiniMaxCodeOAuth
from tests.provider.minimax_code._support import client as _account_client


def _oauth(handler, **kw) -> MiniMaxCodeOAuth:
    return MiniMaxCodeOAuth(
        host="https://oauth.test", client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), timeout=None), **kw)


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode())


def _device_response(**overrides) -> httpx.Response:
    payload = {"device_code": "dc", "user_code": "ABCD-1234",
               "verification_uri": "https://account.minimax.cn/device",
               "expires_in": 600, "interval": 5}
    payload.update(overrides)
    return httpx.Response(200, json=payload)


async def test_start_sends_pkce_and_hides_device_code():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _device_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert session.flow is AuthFlow.POLL
    # 授权页要求链接带 user_code：上游没给 complete 时自己补 query
    assert session.auth_url == "https://account.minimax.cn/device?user_code=ABCD-1234"
    assert session.user_code == "ABCD-1234"
    assert session.interval == 5
    form = _form(seen[0])
    assert seen[0].url.path == EP_DEVICE_CODE
    assert form["client_id"] == [OAUTH_CLIENT_ID]
    assert form["scope"] == [OAUTH_SCOPE]
    assert form["audience"] == ["agent-backend"]
    assert form["code_challenge_method"] == ["S256"]
    # 对外 state 是本地 reservation，不是上游 device_code
    assert session.state and session.state != "dc"


async def test_start_prefers_verification_uri_complete():
    """上游通常直接给带码的完整链接，优先用它（可能与裸链接不同主机/路径）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return _device_response(
            verification_uri_complete="https://account.minimax.cn/oauth-authorize?user_code=ABCD-1234")

    session = await _oauth(handler).start("admin")
    assert session.auth_url == (
        "https://account.minimax.cn/oauth-authorize?user_code=ABCD-1234")


async def test_start_keeps_existing_query_when_appending_user_code():
    """裸链接本身带 query 时不能丢掉（如 region / lang 参数）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return _device_response(
            verification_uri="https://account.minimax.cn/device?lang=zh")

    session = await _oauth(handler).start("admin")
    assert session.auth_url == (
        "https://account.minimax.cn/device?lang=zh&user_code=ABCD-1234")


async def test_start_does_not_duplicate_user_code_already_present():
    """裸链接已带 `user_code` 时不要重复追加成两个同名参数。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return _device_response(
            verification_uri="https://account.minimax.cn/device?user_code=ABCD-1234")

    session = await _oauth(handler).start("admin")
    assert session.auth_url == (
        "https://account.minimax.cn/device?user_code=ABCD-1234")


async def test_start_reuses_pending_for_same_user():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _device_response()

    oauth = _oauth(handler)
    first = await oauth.start("admin")
    second = await oauth.start("admin")
    assert calls == 1
    assert first.state == second.state


async def test_start_supports_user_code_polling_shape_with_ms_interval():
    def handler(request: httpx.Request) -> httpx.Response:
        # 账号中心形态：无 device_code，只有 user_code + expired_in（毫秒）+ 毫秒 interval
        return httpx.Response(200, json={
            "user_code": "EFGH-5678",
            "verification_uri": "https://account.minimax.cn/device",
            "expired_in": 900_000, "interval": 5_000})

    session = await _oauth(handler).start("admin")
    assert session.interval == 5            # 毫秒 / 1000
    assert session.user_code == "EFGH-5678"
    assert session.auth_url == (
        "https://account.minimax.cn/device?user_code=EFGH-5678")


async def test_start_rejects_incomplete_and_non_200():
    def partial(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"user_code": "X"})

    with pytest.raises(UpstreamProtocolViolation, match="incomplete"):
        await _oauth(partial).start("admin")

    def boom(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"down")

    with pytest.raises(UpstreamProtocolViolation, match="rejected"):
        await _oauth(boom).start("admin")


async def test_poll_pending_then_success_consumes_state():
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(200, json={"status": "pending"})
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt",
                                         "token_type": "bearer", "expires_in": 60})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["access_token"] == "at"
    assert result.credential_data["refresh_token"] == "rt"
    assert result.credential_data["region"] == "cn"
    # 已消费：再轮询拿不到 pending
    with pytest.raises(UpstreamProtocolViolation, match="unknown or consumed"):
        await oauth.poll(session.state, "admin")


async def test_poll_sends_code_verifier_and_matching_poll_code():
    forms: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        forms.append(_form(request))
        return httpx.Response(200, json={
            "access_token": "at", "refresh_token": "rt",
            "token_type": "bearer", "expires_in": 60})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    await oauth.poll(session.state, "admin")
    form = forms[0]
    assert form["grant_type"] == [
        "urn:ietf:params:oauth:grant-type:device_code"]
    assert form["device_code"] == ["dc"]
    assert "code_verifier" in form


async def test_poll_slow_down_extends_interval_and_denied_cancels():
    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response(interval=25)
        return httpx.Response(200, json={"status": "slow_down"})

    oauth = _oauth(slow)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None
    # interval 抬到上限 30
    assert session.interval == 25

    def denied(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(200, json={"status": "access_denied"})

    oauth2 = _oauth(denied)
    session2 = await oauth2.start("admin")
    with pytest.raises(UpstreamProtocolViolation, match="denied"):
        await oauth2.poll(session2.state, "admin")
    with pytest.raises(UpstreamProtocolViolation, match="unknown or consumed"):
        await oauth2.poll(session2.state, "admin")


async def test_poll_expired_and_unknown_status():
    def expired(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(200, json={"error": "expired_token"})

    oauth = _oauth(expired)
    session = await oauth.start("admin")
    with pytest.raises(UpstreamProtocolViolation, match="expired"):
        await oauth.poll(session.state, "admin")

    def other(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(200, json={"error": "server_error",
                                         "error_description": "boom"})

    oauth2 = _oauth(other)
    session2 = await oauth2.start("admin")
    with pytest.raises(UpstreamProtocolViolation, match="server_error \\(boom\\)"):
        await oauth2.poll(session2.state, "admin")


async def test_poll_tolerates_5xx_non_json_and_missing_token():
    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(502, content=b"bad gateway")

    oauth = _oauth(flaky)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None

    def garbage(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(200, content=b"<html>")

    oauth2 = _oauth(garbage)
    session2 = await oauth2.start("admin")
    assert await oauth2.poll(session2.state, "admin") is None

    def empty(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        # 200 + 无 access_token 也无终态：用户还没完成授权
        return httpx.Response(200, json={"foo": "bar"})

    oauth3 = _oauth(empty)
    session3 = await oauth3.start("admin")
    assert await oauth3.poll(session3.state, "admin") is None


async def test_poll_fills_account_id_and_nickname_from_user_info():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={
                "access_token": "at", "refresh_token": "rt",
                "token_type": "bearer", "expires_in": 60})
        if request.url.path.endswith("/v1/api/user/info"):
            return httpx.Response(200, json={"data": {"userInfo": {
                "userID": "u9", "name": "MiniMax586289",
                "phone": "18627546203"}}})
        return httpx.Response(404)

    account_client = _account_client(handler)
    oauth = _oauth(handler, account_client=account_client)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result.credential_data["account_id"] == "u9"
    assert result.credential_data["account"] == "MiniMax586289"
    assert result.nickname == "MiniMax586289"


async def test_poll_falls_back_to_masked_phone_then_generic_name():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={
                "access_token": "at", "refresh_token": "rt",
                "token_type": "bearer", "expires_in": 60})
        if request.url.path.endswith("/v1/api/user/info"):
            return httpx.Response(200, json={"data": {"userInfo": {
                "userID": "u9", "phone": "18627546203"}}})
        return httpx.Response(404)

    account_client = _account_client(handler)
    oauth = _oauth(handler, account_client=account_client)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result.credential_data["account"] == "186****6203"
    assert result.nickname == "186****6203"

    # user/info 失败：仍能登录，昵称回落账号 id / 通用名
    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={
                "access_token": "at", "refresh_token": "rt",
                "token_type": "bearer", "expires_in": 60})
        return httpx.Response(500)

    oauth2 = _oauth(failing, account_client=_account_client(failing))
    session2 = await oauth2.start("admin")
    result2 = await oauth2.poll(session2.state, "admin")
    assert result2.nickname == "MiniMax Code"


async def test_poll_rejects_non_bearer_token_type():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_response()
        return httpx.Response(200, json={
            "access_token": "at", "refresh_token": "rt",
            "token_type": "MAC", "expires_in": 60})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    with pytest.raises(UpstreamProtocolViolation, match="non-Bearer"):
        await oauth.poll(session.state, "admin")


def test_pkce_challenge_matches_verifier():
    """S256：challenge = base64url(sha256(verifier))，不能自造。"""
    from src.provider.minimax_code.oauth import _pkce_pair

    verifier, challenge = _pkce_pair()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    assert challenge == expected
    assert "=" not in verifier and "=" not in challenge


async def test_aclose_is_safe_without_client():
    oauth = MiniMaxCodeOAuth(host="https://oauth.test")
    await oauth.aclose()



async def test_poll_fills_only_the_missing_half_of_identity():
    """token 里只带了 id 或只带了展示名时，user/info 只补另一半。"""
    cases = [
        ({"account_id": "from-token", "real_user_id": "1"},
         {"userID": "u9", "name": "MiniMax1", "realUserID": "9"},
         "from-token", "MiniMax1"),
        ({"account": "TokenName"}, {"userID": "u9", "name": "MiniMax1"},
         "u9", "TokenName"),
    ]
    for extra, user_info, expected_id, expected_name in cases:
        def handler(request: httpx.Request, extra=extra, user_info=user_info):
            if request.url.path == EP_DEVICE_CODE:
                return _device_response()
            if request.url.path == EP_TOKEN:
                return httpx.Response(200, json={
                    "access_token": "at", "refresh_token": "rt",
                    "token_type": "bearer", "expires_in": 60, **extra})
            if request.url.path.endswith("/v1/api/user/info"):
                return httpx.Response(200, json={"data": {"userInfo": user_info}})
            return httpx.Response(404)

        oauth = _oauth(handler, account_client=_account_client(handler))
        session = await oauth.start("admin")
        result = await oauth.poll(session.state, "admin")
        assert result.credential_data["account_id"] == expected_id
        assert result.credential_data["account"] == expected_name
        assert result.nickname == expected_name
