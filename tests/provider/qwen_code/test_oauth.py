"""Qwen Code 设备码登录轨：待授权 / 降频 / 结束 / 成功 与账号补全。"""

from __future__ import annotations

import httpx

from src.provider.base import AuthFlow, UpstreamProtocolViolation
from src.provider.qwen_code.client import EP_ME, EP_TOKEN
from src.provider.qwen_code.oauth import (
    EP_DEVICE_CODE,
    MAX_INTERVAL,
    QwenCodeOAuth,
    _credential_from_token,
)


def _oauth(handler) -> QwenCodeOAuth:
    return QwenCodeOAuth(host="https://qwen.test",
                         client=httpx.AsyncClient(
                             transport=httpx.MockTransport(handler), timeout=None))


def _device_code_response(**overrides) -> httpx.Response:
    payload = {"device_code": "dc", "user_code": "WXYZ-9876",
               "verification_uri": "https://chat.qwen.ai/device", "interval": 5}
    payload.update(overrides)
    return httpx.Response(200, json=payload)


async def test_start_registers_pending_and_hides_device_code():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_DEVICE_CODE
        return _device_code_response()

    session = await _oauth(handler).start("admin")
    assert session.flow is AuthFlow.POLL
    assert session.auth_url == "https://chat.qwen.ai/device?user_code=WXYZ-9876"
    assert session.user_code == "WXYZ-9876"
    assert session.interval == 5
    assert session.state != "dc"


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


async def test_start_rejects_failed_or_incomplete_responses():
    for response, message in (
        (httpx.Response(500, json={}), "rejected"),
        (httpx.Response(200, json=["x"]), "not an object"),
        (httpx.Response(200, json={"device_code": "dc"}), "incomplete"),
    ):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            return response

        try:
            await _oauth(handler).start("admin")
        except UpstreamProtocolViolation as error:
            assert message in str(error)
        else:  # pragma: no cover
            raise AssertionError("expected UpstreamProtocolViolation")


async def test_start_defaults_interval_when_absent_or_invalid():
    for interval in (None, "5", True, -1):
        def handler(request: httpx.Request, interval=interval) -> httpx.Response:
            body = {"device_code": "dc", "user_code": "U",
                    "verification_uri": "https://chat.qwen.ai/device"}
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
        if request.url.path == EP_TOKEN:
            token_calls.append(1)
            if len(token_calls) == 1:
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "at1", "refresh_token": "rt1",
                                             "expires_in": 3600,
                                             "resource_url": "https://portal.qwen.ai/",
                                             "email": "a@b.c"})
        raise AssertionError(f"unexpected path {request.url.path}")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["access_token"] == "at1"
    assert result.credential_data["refresh_token"] == "rt1"
    assert result.credential_data["resource_url"] == "https://portal.qwen.ai"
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
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"error": "slow_down"})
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
        if request.url.path == EP_TOKEN:
            return httpx.Response(503, text="upstream down")
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    # 链路瞬态不是登录失败：保持 pending 让前端下一轮再试
    assert await oauth.poll(session.state, "admin") is None
    assert oauth.store.payload(session.state, "admin") is not None


async def test_poll_terminal_error_ends_login():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"error": "expired_token"})
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "expired_token" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    assert oauth.store.payload(session.state, "admin") is None


async def test_poll_rejects_non_object_token_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json=["nope"])
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "not an object" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_probes_account_when_token_response_has_no_identity():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"access_token": "at1"})
        if request.url.path == EP_ME:
            return httpx.Response(200, json={"email": "probe@b.c"})
        raise AssertionError(f"unexpected path {request.url.path}")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["account"] == "probe@b.c"
    assert result.nickname == "probe@b.c"


async def test_poll_survives_account_probe_failures():
    """补账号失败（非 200 / 非对象 / 传输错误）不算登录失败，昵称回落。"""
    for response in (httpx.Response(404, text="nope"), httpx.Response(200, json=["x"])):
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            if request.url.path == EP_DEVICE_CODE:
                return _device_code_response()
            if request.url.path == EP_TOKEN:
                return httpx.Response(200, json={"access_token": "at1"})
            return response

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
    assert await oauth._probe_account(_credential_from_token({}, "at")) == ""


async def test_aclose_is_safe_without_pool():
    oauth = QwenCodeOAuth()
    assert oauth.host == "https://chat.qwen.ai"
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
        if request.url.path == EP_TOKEN:
            return httpx.Response(200, json={"access_token": "at1", "email": "a@b.c"})
        raise AssertionError(f"unexpected path {request.url.path}")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    oauth.store.consume = lambda *args, **kwargs: False   # 模拟已被别的轮询消费
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "consumed concurrently" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
