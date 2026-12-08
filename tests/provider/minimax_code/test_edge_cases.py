"""MiniMax Code 边界分支：错误码、形状抖动、懒建连接、账号补全失败。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import EventKind, UpstreamProtocolViolation
from src.provider.minimax_code import events as mm_events
from src.provider.minimax_code.client import (
    EP_DEVICE_CODE,
    EP_MEMBERSHIP,
    EP_SIGNIN_STATUS,
    EP_USER_EXTRA,
    MiniMaxCodeClient,
    _business_code,
    _group_id_from,
    _num,
    _personal_workspace_id,
    _quota_from_remains,
)
from src.provider.minimax_code.credential import MiniMaxCodeCredential
from src.provider.minimax_code.events import error_event, new_parser
from src.provider.minimax_code.oauth import MiniMaxCodeOAuth
from tests.provider.minimax_code._support import client as _client

CRED = MiniMaxCodeCredential(access_token="at", account_id="u1")


# ---------------------------------------------------------------- events


def test_error_event_maps_need_login_code():
    event = error_event({"code": mm_events.NEED_LOGIN_ERROR_CODE})
    assert event.kind is EventKind.ERROR
    assert event.error_code == mm_events.NEED_LOGIN_ERROR_CODE
    assert "重新登录" in event.error_message


def test_error_event_keeps_upstream_message_and_ignores_bad_code():
    event = error_event({"code": True, "message": "boom"})
    assert event.error_code is None
    assert event.error_message == "boom"
    # 无 message 且非目标码 → 空文案（不编造）
    assert error_event({}).error_message == ""


def test_new_parser_is_fresh_instance():
    assert new_parser() is not new_parser()


# ---------------------------------------------------------------- 纯函数


def test_business_code_reads_both_envelopes():
    assert _business_code({"base_resp": {"status_code": 0}}) == 0
    assert _business_code({"statusInfo": {"code": 7}}) == 7
    assert _business_code({"base_resp": {"status_code": True}}) is None
    assert _business_code({}) is None


def test_num_rejects_bool_and_non_number():
    assert _num(True) is None
    assert _num("3") is None
    assert _num(3) == 3.0


def test_personal_workspace_handles_non_dict_items():
    body = {"data": {"workspaces": ["junk", {"id": "w", "workspace_type": 0}]}}
    assert _personal_workspace_id(body) == "w"


def test_group_id_from_nested_membership_and_non_dict_data():
    assert _group_id_from({"data": "junk", "group_id": "g0"}) == "g0"
    assert _group_id_from({"data": {"membership": {"op_group_id": "g3"}}}) == "g3"
    assert _group_id_from({"data": {"membership": {"nothing": 1}}}) == ""


def test_quota_ignores_junk_rows_and_bool_numbers():
    """`True` 不是数字：不能当成 1% 或 1 份额度（bool 是 int 的子类）。"""
    quota = _quota_from_remains({"data": {"model_remains": [
        "junk",
        {"model_name": "general", "current_interval_remaining_percent": True},
        {"model_name": "general", "current_interval_remaining_percent": 0},
    ]}})
    assert quota.probe_failed is False
    assert quota.remaining == 0.0
    assert quota.cycle_end is None


# ---------------------------------------------------------------- client


async def test_remains_http_error_propagates_as_unknown_quota():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_USER_EXTRA:
            return httpx.Response(200, json={"data": {"workspaces": [
                {"workspace_id": "w", "workspace_type": 0}]}})
        if request.url.path == EP_MEMBERSHIP:
            return httpx.Response(200, json={"data": {"op_group_id": "g"}})
        return httpx.Response(500, content=b"down")

    quota = await _client(handler).probe_quota(CRED)
    assert quota.probe_failed is True


async def test_remains_http_error_raises_directly():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"down")

    with pytest.raises(Exception) as info:
        await _client(handler)._remains(CRED, "g", 0)      # noqa: SLF001
    assert "503" in str(info.value)


async def test_checkin_status_without_days_is_empty_panel():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_SIGNIN_STATUS
        return httpx.Response(200, json={"data": "junk"})

    assert await _client(handler).checkin_status(CRED) == {}


async def test_client_uses_region_specific_hosts():
    client = MiniMaxCodeClient(region="en")
    assert client.matrix == "https://agent.minimax.io"
    assert client.open_platform == "https://platform.minimax.io"
    assert client.gateway == "https://agent.minimax.io"
    assert client.oauth == "https://account.minimax.io"


async def test_explicit_host_overrides_win():
    client = MiniMaxCodeClient(region="cn", mavis="https://m.test/",
                               oauth="https://o.test/", matrix="https://mx.test/",
                               open_platform="https://op.test/",
                               gateway="https://gw.test/")
    assert (client.mavis, client.oauth, client.matrix) == (
        "https://m.test", "https://o.test", "https://mx.test")
    assert (client.open_platform, client.gateway) == (
        "https://op.test", "https://gw.test")


async def test_lazy_pool_is_built_when_not_injected():
    """未注入 client 时按需建池（真实出网路径），aclose 能释放。"""
    client = MiniMaxCodeClient(region="cn")
    assert client._stream is not None                          # noqa: SLF001
    assert client._short is not None                           # noqa: SLF001
    await client.aclose()


# ---------------------------------------------------------------- credential


def test_credential_from_dict_rejects_non_dict():
    assert MiniMaxCodeCredential.from_dict("raw").access_token == ""
    assert MiniMaxCodeCredential.from_dict(None).access_token == ""


# ---------------------------------------------------------------- oauth


async def test_oauth_lazy_client_and_aclose():
    oauth = MiniMaxCodeOAuth(host="https://oauth.test")
    assert oauth._http is not None                             # noqa: SLF001
    await oauth.aclose()
    # 二次关闭不抛
    await oauth.aclose()


async def test_oauth_user_code_polling_sends_user_code():
    forms: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return httpx.Response(200, json={
                "user_code": "CODE-1", "expired_in": 900_000, "interval": 5_000,
                "verification_uri": "https://account.test/device"})
        from urllib.parse import parse_qs
        forms.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={
            "access_token": "at", "refresh_token": "rt",
            "token_type": "bearer", "expires_in": 60})

    oauth = MiniMaxCodeOAuth(host="https://oauth.test",
                             client=httpx.AsyncClient(
                                 transport=httpx.MockTransport(handler), timeout=None),
                             account_client=_client(lambda r: httpx.Response(200,
                                                                             json={})))
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None
    assert "user_code" in forms[0]
    assert "device_code" not in forms[0]


async def test_oauth_poll_non_dict_body_is_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return httpx.Response(200, json={
                "device_code": "dc", "user_code": "U", "verification_uri": "https://x",
                "expires_in": 60, "interval": 1})
        return httpx.Response(200, json=["not", "a", "dict"])

    oauth = MiniMaxCodeOAuth(host="https://oauth.test",
                             client=httpx.AsyncClient(
                                 transport=httpx.MockTransport(handler), timeout=None))
    session = await oauth.start("admin")
    assert await oauth.poll(session.state, "admin") is None


async def test_oauth_poll_accepts_missing_token_type():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return httpx.Response(200, json={
                "device_code": "dc", "user_code": "U", "verification_uri": "https://x",
                "expires_in": 60, "interval": 1})
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt",
                                         "expires_in": 60})

    oauth = MiniMaxCodeOAuth(
        host="https://oauth.test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        account_client=_client(lambda r: httpx.Response(200, json={})))
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result is not None and result.credential_data["access_token"] == "at"


async def test_oauth_poll_rejects_concurrently_consumed_state():
    """轮询成功但 state 已被别的请求消费：必须报错而不是静默落库重复凭证。"""

    from src.provider.auth_state import AuthStateStore

    store = AuthStateStore(900)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_DEVICE_CODE:
            return httpx.Response(200, json={
                "device_code": "dc", "user_code": "U", "verification_uri": "https://x",
                "expires_in": 60, "interval": 1})
        # 模拟另一个请求在我们拿 token 的同一时刻消费了 state
        for key in list(store._entries):                        # noqa: SLF001
            store.cancel(key, "admin")
        return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt",
                                         "token_type": "bearer", "expires_in": 60})

    oauth = MiniMaxCodeOAuth(
        host="https://oauth.test", store=store,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        account_client=_client(lambda r: httpx.Response(200, json={})))
    session = await oauth.start("admin")
    with pytest.raises(UpstreamProtocolViolation, match="consumed concurrently"):
        await oauth.poll(session.state, "admin")
    assert len(store) == 0


async def test_oauth_account_probe_swallows_transport_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    oauth = MiniMaxCodeOAuth(host="https://oauth.test",
                             account_client=_client(handler))
    assert await oauth._probe_account_id(CRED) == ""            # noqa: SLF001


async def test_oauth_start_rejects_non_json_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>")

    oauth = MiniMaxCodeOAuth(
        host="https://oauth.test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None))
    with pytest.raises(UpstreamProtocolViolation, match="non-JSON"):
        await oauth.start("admin")


async def test_probe_quota_unknown_when_user_id_missing():
    """拿不到 account_id（`user/info` 空）→ 未知，不能当成已耗尽。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at"))
    assert quota.probe_failed is True
    assert quota.total is None


async def test_oauth_aclose_closes_account_client():
    account = _client(lambda r: httpx.Response(200, json={}))
    oauth = MiniMaxCodeOAuth(host="https://oauth.test", account_client=account)
    await oauth.aclose()
    # 底层连接池已释放：再用会抛 RuntimeError("Cannot send a request, as the client
    # has been closed")，这是 httpx 的既定契约。
    with pytest.raises(RuntimeError, match="closed"):
        await account.user_id(MiniMaxCodeCredential(access_token="at"))


async def test_poll_keeps_account_id_from_token_response():
    """token 响应自带 account id 时不再补查 `user/info`。"""
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.path)
        if request.url.path == EP_DEVICE_CODE:
            return httpx.Response(200, json={
                "device_code": "dc", "user_code": "U", "verification_uri": "https://x",
                "expires_in": 60, "interval": 1})
        return httpx.Response(200, json={
            "access_token": "at", "refresh_token": "rt", "token_type": "bearer",
            "expires_in": 60, "account_id": "from-token"})

    account = _client(handler)
    oauth = MiniMaxCodeOAuth(
        host="https://oauth.test",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
        account_client=account)
    session = await oauth.start("admin")
    result = await oauth.poll(session.state, "admin")
    assert result.credential_data["account_id"] == "from-token"
    assert not any(path.endswith("/v1/api/user/info") for path in hits)


# ---------------------------------------------------------------- 平台 / 形状


def test_os_name_maps_each_platform(monkeypatch):
    """query 里的 `os_name` 对齐上游 `process.platform`；三个平台都要覆盖。"""
    from src.provider.minimax_code import client as mm_client

    for platform, expected in (("win32", "win32"), ("darwin", "darwin"),
                               ("linux", "linux"), ("freebsd13", "linux")):
        monkeypatch.setattr(mm_client.sys, "platform", platform)
        assert mm_client._os_name() == expected


def test_personal_workspace_skips_bool_and_team_workspaces():
    """`True` 是 int 的子类，不能当成 workspace_type=0 命中个人空间。"""
    assert _personal_workspace_id({"data": {"workspaces": [
        {"workspace_id": "bad", "workspace_type": True}]}}) == ""
    # 团队空间（type=1）不取；只有团队空间时返回空而不是猜
    assert _personal_workspace_id({"data": {"workspaces": [
        {"workspace_id": "team", "workspace_type": 1}]}}) == ""
    # 字符串口径仍兼容
    assert _personal_workspace_id({"data": {"workspaces": [
        {"workspace_id": "w", "workspace_type": "personal"}]}}) == "w"
