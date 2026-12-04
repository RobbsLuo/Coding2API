"""Qwen Code 设备码登录轨：待授权 / 降频 / 结束 / 成功 与账号补全。"""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx

from src.provider.base import AuthFlow, UpstreamProtocolViolation
from src.provider.qwen_code.client import OAUTH_CLIENT_ID, OAUTH_SCOPE, USER_AGENT
from src.provider.qwen_code.credential import credential_from_token
from src.provider.qwen_code.oauth import (
    EP_DEVICE_CODE,
    EP_USERINFO,
    MAX_INTERVAL,
    QwenCodeOAuth,
)


def _oauth(handler) -> QwenCodeOAuth:
    return QwenCodeOAuth(host="https://qwen.test",
                         client=httpx.AsyncClient(
                             transport=httpx.MockTransport(handler), timeout=None))


def _form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode())


def _device_code_response(**overrides) -> httpx.Response:
    payload = {"device_code": "dc", "user_code": "WXYZ-9876",
               "verification_uri": "https://auth.qwen.ai/device",
               "verification_uri_complete":
                   "https://auth.qwen.ai/device?user_code=WXYZ-9876",
               "expires_in": 600, "interval": 5}
    payload.update(overrides)
    return httpx.Response(200, json=payload)


async def test_start_registers_pending_and_hides_device_code():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert session.flow is AuthFlow.POLL
    assert session.auth_url == (
        "https://auth.qwen.ai/authorize?user_code=WXYZ-9876&client=cli")
    assert session.user_code == "WXYZ-9876"
    assert session.interval == 5
    assert session.state != "dc"

    request = seen[0]
    assert request.url.path == EP_DEVICE_CODE
    assert request.headers["user-agent"] == USER_AGENT
    form = _form(request)
    assert form["client_id"] == [OAUTH_CLIENT_ID]
    assert form["scope"] == [OAUTH_SCOPE]


async def test_start_falls_back_to_user_code_url_without_complete_uri():
    def handler(request: httpx.Request) -> httpx.Response:
        return _device_code_response(verification_uri_complete="")

    session = await _oauth(handler).start("admin")
    assert session.auth_url == (
        "https://auth.qwen.ai/authorize?user_code=WXYZ-9876&client=cli")


async def test_start_reuses_pending_so_displayed_code_stays_pollable():
    """重复点登录不能换码：否则用户按旧码授权，服务端轮询的是新码。"""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return _device_code_response(user_code=f"Q-{len(calls)}")

    oauth = _oauth(handler)
    first = await oauth.start("admin")
    second = await oauth.start("admin")
    assert len(calls) == 1
    assert second.state == first.state
    assert second.user_code == first.user_code


async def test_start_rejects_failed_or_waf_html_responses():
    """旧路径已下线：WAF 回 200 + HTML，必须翻译成可读错误而不是 500。"""
    non_json_public = "Qwen 登录接口返回了非 JSON 响应，请稍后重试"
    for response, message, public in (
        (httpx.Response(500, json={}), "rejected", None),
        (httpx.Response(200, text="<html>waf</html>"), "non-JSON", non_json_public),
        (httpx.Response(200, json=["x"]), "not an object", None),
        (httpx.Response(200, json={"device_code": "dc"}), "incomplete", None),
    ):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            return response

        try:
            await _oauth(handler).start("admin")
        except UpstreamProtocolViolation as error:
            assert message in str(error)
            if public is not None:
                assert error.public_message == public
        else:  # pragma: no cover
            raise AssertionError("expected UpstreamProtocolViolation")


async def test_start_defaults_interval_when_absent_or_invalid():
    for interval in (None, "5", True, -1):
        def handler(request: httpx.Request, interval=interval) -> httpx.Response:
            body = {"device_code": "dc", "user_code": "U",
                    "verification_uri": "https://auth.qwen.ai/device"}
            if interval is not None:
                body["interval"] = interval
            return httpx.Response(200, json=body)

        session = await _oauth(handler).start("admin")
        assert session.interval == 5


async def test_poll_pending_then_success_builds_credential():
    token_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_USERINFO:
            return httpx.Response(404, json={})
        if request.url.path != "/api/oauth/token":
            raise AssertionError(f"unexpected path {request.url.path}")
        token_calls.append(1)
        form = _form(request)
        assert form["client_id"] == [OAUTH_CLIENT_ID]
        if len(token_calls) == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json={"access_token": "at1", "refresh_token": "rt1",
                                         "expires_in": 3600, "token_type": "Bearer",
                                         "scope": "model:invoke profile:read",
                                         "email": "a@b.c"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["access_token"] == "at1"
    assert result.credential_data["refresh_token"] == "rt1"
    assert result.credential_data["expires_at"] > 0
    assert result.nickname == "a@b.c"
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "unknown or consumed" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_unknown_state_is_rejected():
    oauth = _oauth(lambda request: httpx.Response(200, json={}))
    try:
        await oauth.poll("nope", "admin")
    except UpstreamProtocolViolation as error:
        assert "unknown or consumed" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_slow_down_extends_interval_and_stays_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            return httpx.Response(400, json={"error": "slow_down"})
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    pending = oauth.store.payload(session.state, "admin")
    assert await oauth.poll(session.state, "admin") is None
    assert pending.interval == 10
    for _ in range(10):
        await oauth.poll(session.state, "admin")
    assert pending.interval == MAX_INTERVAL


async def test_poll_5xx_keeps_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            return httpx.Response(503, text="upstream down")
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    # 链路瞬态不是登录失败：保持 pending 让前端下一轮再试
    assert await oauth.poll(session.state, "admin") is None
    assert oauth.store.payload(session.state, "admin") is not None


async def test_poll_terminal_error_ends_login():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            return httpx.Response(400, json={
                "error": "expired_token",
                "error_description": "The device_code has expired"})
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "expired_token" in str(error)
        assert "expired" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    assert oauth.store.payload(session.state, "admin") is None


async def test_poll_rejects_non_object_token_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            return httpx.Response(200, json=["nope"])
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "not an object" in str(error)
        # 非对象分支的对外文案与收口前一致（英文），不被非 JSON 的中文文案覆盖。
        assert error.public_message == "response from Qwen token response is not an object"
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_non_json_token_response_keeps_public_message():
    """非 JSON 的对外文案与收口前一致（不回显内部英文文本）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/oauth/token":
            return httpx.Response(200, text="<html>waf</html>")
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "non-JSON" in str(error)
        assert error.public_message == "Qwen 登录接口返回了非 JSON 响应，请稍后重试"
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_probes_account_when_token_response_has_no_identity():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_USERINFO:
            assert request.headers["user-agent"] == USER_AGENT
            return httpx.Response(200, json={"sub": "user-1", "name": "N",
                                             "email": "probe@b.c",
                                             "member_type": "plus"})
        return httpx.Response(200, json={"access_token": "at1"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["account"] == "probe@b.c"


async def test_poll_survives_account_probe_failures():
    """补账号失败（非 200 / 非对象 / 非 JSON / 传输错误）不算登录失败。"""
    for response in (
        httpx.Response(404, json={}),
        httpx.Response(200, json=["x"]),
        httpx.Response(200, text="nope"),
        httpx.Response(200, json={"member_type": "plus"}),
    ):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            if request.url.path == EP_DEVICE_CODE:
                return _device_code_response()
            if request.url.path == EP_USERINFO:
                return response
            return httpx.Response(200, json={"access_token": "at1"})

        oauth = _oauth(handler)
        session = await oauth.start("admin")
        result = await oauth.poll(session.state, "admin")
        assert result is not None
        assert result.nickname == "Qwen Code"
        assert "account" not in result.credential_data


async def test_account_probe_handles_transport_error():
    oauth = _oauth(lambda request: httpx.Response(200, json={}))

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    oauth._client = httpx.AsyncClient(transport=httpx.MockTransport(boom), timeout=None)
    assert await oauth._probe_account(credential_from_token({}, "at")) == ""


async def test_aclose_is_safe_without_pool():
    oauth = QwenCodeOAuth()
    assert oauth.host == "https://auth.qwen.ai"
    await oauth.aclose()


async def test_lazy_pool_is_built_and_closed():
    """未注入 client 时按需建池，aclose 后释放（lifespan 关闭阶段会调）。"""
    oauth = QwenCodeOAuth()
    pool = oauth._http
    assert pool is oauth._http
    await oauth.aclose()
    assert pool.is_closed


async def test_poll_missing_access_token_stays_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        return httpx.Response(200, json={"token_type": "bearer"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None


async def test_poll_concurrent_consume_is_rejected():
    """两次轮询并发拿到同一 state：后完成的那次必须失败（不能双落库）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        return httpx.Response(200, json={"access_token": "at1", "email": "a@b.c"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    oauth.store.consume = lambda *args, **kwargs: False   # 模拟已被别的轮询消费
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "consumed concurrently" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
