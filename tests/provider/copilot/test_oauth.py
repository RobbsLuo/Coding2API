"""Copilot 设备码登录轨：待授权 / 降频 / 结束 / 成功 与身份补全。"""

from __future__ import annotations

import httpx

from src.provider.base import AuthFlow, UpstreamProtocolViolation
from src.provider.copilot.oauth import (
    DEFAULT_CLIENT_ID,
    DEVICE_CODE_ATTEMPTS,
    EP_ACCESS_TOKEN,
    EP_DEVICE_CODE,
    MAX_CONSECUTIVE_FAILURES,
    CopilotOAuth,
)
from tests.provider.copilot._support import client as _token_client


def _oauth(handler, **kw) -> CopilotOAuth:
    transport = httpx.MockTransport(handler)
    return CopilotOAuth(
        client=httpx.AsyncClient(transport=transport, timeout=None),
        token_client=_token_client(handler), **kw)


def _device_code_response(**overrides) -> httpx.Response:
    payload = {"device_code": "dc", "user_code": "ABCD-1234",
               "verification_uri": "https://github.com/login/device", "interval": 5}
    payload.update(overrides)
    return httpx.Response(200, json=payload)


async def test_start_registers_pending_and_hides_device_code():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_DEVICE_CODE
        seen.update(dict(request.headers))
        body = request.content.decode()
        assert "client_id=" in body and "scope=" in body
        return _device_code_response()

    session = await _oauth(handler).start("admin")
    assert session.flow is AuthFlow.POLL
    assert session.auth_url == "https://github.com/login/device?user_code=ABCD-1234"
    assert session.user_code == "ABCD-1234"
    assert session.interval == 5
    assert session.callback_url is None
    # 本地 reservation 不是上游 device_code
    assert session.state != "dc"
    assert seen["accept"] == "application/json"


async def test_start_rejects_incomplete_or_failed_responses():
    for response, message in (
        (httpx.Response(500, json={}), "rejected"),
        (httpx.Response(200, text="not json"), "not JSON"),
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
    for interval in (None, "5", True, 0):
        def handler(request: httpx.Request, interval=interval) -> httpx.Response:
            body = {"device_code": "dc", "user_code": "U",
                    "verification_uri": "https://github.com/login/device"}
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
        if request.url.path == EP_ACCESS_TOKEN:
            token_calls.append(1)
            if len(token_calls) == 1:
                return httpx.Response(200, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "gho_1"})
        if request.url.path == "/copilot_internal/v2/token":
            return httpx.Response(200, json={"token": "cp1", "expires_at": 1_800_000_000})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "octocat"})
        raise AssertionError(f"unexpected path {request.url.path}")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None      # 还在等
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["github_token"] == "gho_1"
    assert result.credential_data["copilot_token"] == "cp1"
    assert result.credential_data["username"] == "octocat"
    assert result.nickname == "octocat"
    # state 已消费，不能重放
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
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"error": "slow_down"})
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    pending = oauth.store.payload(session.state, "admin")
    assert pending.interval == 5
    assert await oauth.poll(session.state, "admin") is None
    assert pending.interval == 10
    # 反复降频封顶 MAX_INTERVAL
    for _ in range(10):
        await oauth.poll(session.state, "admin")
    assert pending.interval == 30


async def test_start_reuses_pending_so_displayed_code_stays_pollable():
    """重复点登录不能换码：否则用户按旧码授权，服务端轮询的是新码，永远登不上。"""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return _device_code_response(user_code=f"CODE-{len(calls)}")

    oauth = _oauth(handler)
    first = await oauth.start("admin")
    second = await oauth.start("admin")
    assert len(calls) == 1                      # 没再打上游
    assert second.state == first.state
    assert second.user_code == first.user_code
    assert second.auth_url == first.auth_url


async def test_start_retries_transient_transport_errors():
    """GitHub 直连常「连上但首包不回」：链路错误重试，业务错误不重试。"""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ReadTimeout("first byte never came", request=request)
        return _device_code_response()

    session = await _oauth(handler).start("admin")
    assert len(calls) == 3
    assert session.user_code == "ABCD-1234"


async def test_start_gives_up_after_all_attempts():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("boom", request=request)

    try:
        await _oauth(handler).start("admin")
    except httpx.ConnectError:
        assert len(calls) == DEVICE_CODE_ATTEMPTS
    else:  # pragma: no cover
        raise AssertionError("expected ConnectError")


async def test_poll_tolerates_transient_failures_then_errors_when_persistent():
    """单次读超时按「在等」处理，连续失败到上限才结束登录。"""
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        calls.append(1)
        if len(calls) == 1:                   # 第一次先成功一次，验证失败计数会归零
            return httpx.Response(200, json={"error": "authorization_pending"})
        raise httpx.ReadTimeout("no first byte", request=request)

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None
    for _ in range(MAX_CONSECUTIVE_FAILURES - 1):
        assert await oauth.poll(session.state, "admin") is None
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "unreachable" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")


async def test_poll_terminal_error_ends_login():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"error": "access_denied"})
        return _device_code_response()

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "access_denied" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    # 已消费：不再无限转圈
    assert oauth.store.payload(session.state, "admin") is None


async def test_poll_rejects_non_object_token_response():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_ACCESS_TOKEN:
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


async def test_poll_returns_pending_on_empty_or_form_encoded_body():
    """GitHub 默认回表单编码：不是 JSON 时按「还没授权」处理，不能报协议损坏。"""
    bodies = (httpx.Response(200, text=""),
              httpx.Response(200, text="access_token=&token_type=bearer",
                             headers={"content-type": "application/x-www-form-urlencoded"}))
    for response in bodies:
        def handler(request: httpx.Request, response=response) -> httpx.Response:
            if request.url.path == EP_DEVICE_CODE:
                return _device_code_response()
            return response

        oauth = _oauth(handler)
        session = await oauth.start("admin")
        assert await oauth.poll(session.state, "admin") is None


async def test_poll_falls_back_to_github_token_when_exchange_is_forbidden():
    """换票端点 403（GitHub 防爬策略）时用 GitHub token 当 Bearer，登录不失败。

    `api.githubcopilot.com` 实测仍接受 GitHub OAuth token，只是没有 30 分钟
    的短期票；此时把 GitHub token 本身存成 copilot_token 并给有限有效期，
    预刷新会按常规节奏再试换票。
    """
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"access_token": "gho_1"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "octocat"})
        return httpx.Response(403, text="403 Forbidden. For more on scraping GitHub")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.credential_data["github_token"] == "gho_1"
    assert result.credential_data["copilot_token"] == "gho_1"
    assert result.credential_data["expires_at"] > 0
    assert result.nickname == "octocat"


async def test_poll_reports_actionable_error_when_copilot_token_exchange_is_rejected():
    """401（token 无效 / 账号无权限）不是防爬策略，必须给出可行动原因并消费会话。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"access_token": "gho_1"})
        return httpx.Response(401, json={"message": "Bad credentials"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "未开通" in error.public_message
        assert "401" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    assert oauth.store.payload(session.state, "admin") is None


async def test_poll_survives_identity_lookup_failures():
    """补用户名失败（网络 / 非 200 / 非 JSON）不算登录失败，昵称回落。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return _device_code_response()
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"access_token": "gho_1"})
        if request.url.path == "/copilot_internal/v2/token":
            return httpx.Response(200, json={"token": "cp1", "expires_at": 9_999_999_999})
        return httpx.Response(403, text="nope")

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert result.nickname == "GitHub Copilot"
    assert "username" not in result.credential_data


async def test_identity_lookup_handles_transport_error_and_non_object():
    oauth = _oauth(lambda request: httpx.Response(200, json={}))

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    transport = httpx.MockTransport(boom)
    oauth._client = httpx.AsyncClient(transport=transport, timeout=None)
    assert await oauth._fetch_login("gho") == ""

    oauth._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=["x"])),
        timeout=None)
    assert await oauth._fetch_login("gho") == ""


async def test_identity_lookup_rejects_non_json_body():
    oauth = _oauth(lambda request: httpx.Response(200, text="not json"))
    assert await oauth._fetch_login("gho") == ""


async def test_default_client_id_and_aclose():
    oauth = CopilotOAuth()
    assert oauth.client_id == DEFAULT_CLIENT_ID
    # 未建过连接池时 aclose 不抛
    await oauth.aclose()


async def test_lazy_pool_is_built_and_closed():
    """未注入 client 时按需建池，aclose 后释放（lifespan 关闭阶段会调）。"""
    oauth = CopilotOAuth()
    pool = oauth._http
    assert pool is oauth._http                    # 复用同一份池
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
        if request.url.path == EP_ACCESS_TOKEN:
            return httpx.Response(200, json={"access_token": "gho_1"})
        if request.url.path == "/copilot_internal/v2/token":
            return httpx.Response(200, json={"token": "cp1", "expires_at": 9_999_999_999})
        return httpx.Response(200, json={"login": "octocat"})

    oauth = _oauth(handler)
    session = await oauth.start("admin")
    original = oauth.store.consume
    oauth.store.consume = lambda *args, **kwargs: False   # 模拟已被别的轮询消费
    try:
        await oauth.poll(session.state, "admin")
    except UpstreamProtocolViolation as error:
        assert "consumed concurrently" in str(error)
    else:  # pragma: no cover
        raise AssertionError("expected UpstreamProtocolViolation")
    oauth.store.consume = original
