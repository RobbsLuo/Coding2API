"""MiniMax Code 边界分支：错误码、形状抖动、懒建连接、账号补全失败。"""

from __future__ import annotations

import httpx
import pytest

from src.provider.base import EventKind, UpstreamProtocolViolation
from src.provider.minimax_code import events as mm_events
from src.provider.minimax_code.client import (
    EP_DEVICE_CODE,
    EP_MEMBERSHIP,
    EP_SIGNIN_CLAIM,
    EP_SIGNIN_STATUS,
    EP_TOKEN_PLAN_CREDIT,
    EP_TOKEN_PLAN_REMAINS,
    EP_USER_EXTRA,
    MiniMaxCodeClient,
    _business_code,
    _group_id_from,
    _num,
    _number,
    _percent,
    _personal_workspace_group_id,
    _personal_workspace_id,
    _quota_from_credits,
    _quota_from_remains,
)
from src.provider.minimax_code.credential import MiniMaxCodeCredential
from src.provider.minimax_code.events import error_event, new_parser
from src.provider.minimax_code.oauth import MiniMaxCodeOAuth
from tests.provider.minimax_code._support import client as _client

CRED = MiniMaxCodeCredential(
    access_token="at", account_id="u1", real_user_id="586717524587319299")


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


async def test_user_id_reads_nested_and_flat_shapes():
    async def uid_for(body, status=200):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/api/user/info"
            return httpx.Response(status, json=body)
        return await _client(handler)._user_id(CRED, 1)  # noqa: SLF001

    assert await uid_for({"data": {"userInfo": {"userID": "u1"}}}) == "u1"
    assert await uid_for({"data": {"userInfo": {"user_id": "u2"}}}) == "u2"
    assert await uid_for({"data": {"userInfo": {"real_user_id": "u3"}}}) == "u3"
    assert await uid_for({"real_user_id": "u4"}) == "u4"
    assert await uid_for({"user_id": "u5"}) == "u5"
    assert await uid_for({"data": "junk", "userInfo": "junk"}) == ""
    assert await uid_for({}, status=404) == ""


async def test_account_profile_reads_name_and_masks_phone():
    async def profile_for(user_info):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": {"userInfo": user_info}})
        return await _client(handler).account_profile(CRED)

    assert await profile_for({"userID": "u1", "name": "MiniMax586289"}) == {
        "id": "u1", "name": "MiniMax586289", "real_id": ""}
    assert (await profile_for({"userID": "u1", "nickname": "nick"}))["name"] == "nick"
    assert await profile_for({"userID": "u1", "phone": "18627546203"}) == {
        "id": "u1", "name": "186****6203", "real_id": ""}
    # 手机号太短 / 没有姓名 → 不猜
    assert await profile_for({"userID": "u1", "phone": "123"}) == {
        "id": "u1", "name": "", "real_id": ""}
    # 数字 realUserID 单独成字段（签到网关用），不顶替短 userID
    assert await profile_for({
        "userID": "u1", "name": "n", "realUserID": "586717524587319299"}) == {
        "id": "u1", "name": "n", "real_id": "586717524587319299"}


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
        assert request.url.params["user_id"] == "586717524587319299"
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
    assert await oauth._probe_profile(CRED) == {}               # noqa: SLF001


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
            "expires_in": 60, "account_id": "from-token",
            "account": "from-token", "real_user_id": "123456789"})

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


def test_desktop_user_agent_matches_platform(monkeypatch):
    """签到/积分 UA 必须是桌面端浏览器 UA，且按平台选 Windows / macOS 两套。"""
    from src.provider.minimax_code import client as mm_client

    monkeypatch.setattr(mm_client.sys, "platform", "win32")
    assert mm_client._desktop_user_agent() == mm_client.DESKTOP_USER_AGENT_WINDOWS
    monkeypatch.setattr(mm_client.sys, "platform", "darwin")
    assert mm_client._desktop_user_agent() == mm_client.DESKTOP_USER_AGENT_MAC
    for ua in (mm_client.DESKTOP_USER_AGENT_WINDOWS, mm_client.DESKTOP_USER_AGENT_MAC):
        assert ua.startswith("MiniMaxAgent Mozilla/5.0 ") and "MiniMax/3.1.27" in ua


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


def test_percent_accepts_number_and_percent_string():
    assert _percent(19) == 19.0
    assert _percent("90%") == 90.0
    assert _percent(" 12.5 % ") == 12.5
    assert _percent("junk") is None
    assert _percent(True) is None
    assert _percent(None) is None


def test_number_accepts_plain_numeric_strings():
    assert _number("4000") == 4000.0
    assert _number("junk") is None
    assert _number(True) is None


def test_personal_workspace_group_id_prefers_nested_membership():
    body = {"data": {"workspaces": [
        {"workspace_id": "team", "workspace_type": 1,
         "membership": {"op_group_id": "team-g"}},
        {"workspace_id": "personal", "workspace_type": 0,
         "membership": {"op_group_id": "personal-g"}},
    ]}}
    assert _personal_workspace_group_id(body) == "personal-g"
    assert _personal_workspace_group_id({"data": {}}) == ""
    # 个人 workspace 没有内嵌 membership → 空串，不误取团队组
    assert _personal_workspace_group_id({"data": {"workspaces": [
        {"workspace_id": "p", "workspace_type": 0}]}}) == ""


def test_quota_from_credits_requires_a_real_total():
    assert _quota_from_credits({}) is None
    assert _quota_from_credits({"total_credits": 0, "remaining_credits": 5}) is None
    assert _quota_from_credits({"total_credits": 100}) is None
    quota = _quota_from_credits({"total_credits": 4000,
                                 "remaining_credits": 1600})
    assert quota is not None
    assert (quota.remaining, quota.total) == (1600.0, 4000.0)
    assert quota.probe_failed is False
    # 上游部分字段是字符串
    stringy = _quota_from_credits({"total_credits": "4000",
                                   "remaining_credits": "1600"})
    assert stringy is not None
    assert (stringy.remaining, stringy.total) == (1600.0, 4000.0)


def test_window_percent_reads_legacy_used_percent():
    quota = _quota_from_remains({"data": {"model_remains": [{
        "model_name": "general",
        "current_interval_used_percent": "25%",
        "current_weekly_used_percent": 40,
    }]}})
    assert quota.probe_failed is False
    # 取最紧的窗口：5h 剩 75%，周窗剩 60%
    assert quota.remaining == 60.0


async def test_probe_quota_prefers_token_plan_key_path():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            assert request.headers["Authorization"] == "Bearer at"
            return httpx.Response(200, json={"api_key": "sk-cp-1"})
        if request.url.path == EP_TOKEN_PLAN_REMAINS:
            assert request.headers["Authorization"] == "Bearer sk-cp-1"
            return httpx.Response(200, json={"model_remains": [{
                "model_name": "general",
                "current_interval_remaining_percent": 90,
                "current_weekly_remaining_percent": 70,
            }]})
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(CRED)
    assert quota.probe_failed is False
    assert quota.remaining == 70.0
    assert calls == [EP_TOKEN_PLAN_CREDIT, EP_TOKEN_PLAN_REMAINS]


async def test_probe_quota_falls_back_to_credits_without_plan():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={
                "api_key": "sk-cp-1",
                "total_credits": 4000,
                "remaining_credits": 1200,
            })
        if request.url.path == EP_TOKEN_PLAN_REMAINS:
            # 2062 = 没有 M Plan 订阅，不是读取失败
            return httpx.Response(200, json={
                "base_resp": {"status_code": 2062}})
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(CRED)
    assert quota.probe_failed is False
    assert (quota.remaining, quota.total) == (1200.0, 4000.0)


async def test_probe_quota_skips_identity_when_account_id_missing():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={
                "total_credits": 100, "remaining_credits": 50})
        # user/info 也拿不到账号 id → 跳过 workspace 两跳
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(
        MiniMaxCodeCredential(access_token="at"))
    assert quota.probe_failed is False
    assert "/v1/api/user/info" in calls
    assert not any(path.endswith("/get_user_extra_info") for path in calls)
    assert (quota.remaining, quota.total) == (50.0, 100.0)


async def test_probe_quota_unknown_when_legacy_windows_unreadable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={})
        if request.url.path == EP_USER_EXTRA:
            return httpx.Response(200, json={"data": {"workspaces": [
                {"workspace_id": "w", "workspace_type": 0}]}})
        if request.url.path == EP_MEMBERSHIP:
            return httpx.Response(200, json={"data": {"op_group_id": "g"}})
        return httpx.Response(200, json={"data": {"model_remains": []}})

    quota = await _client(handler).probe_quota(CRED)
    assert quota.probe_failed is True


async def test_probe_quota_survives_credit_pool_failure_and_key_http_error():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(500, content=b"down")
        if request.url.path.endswith("/get_user_extra_info"):
            return httpx.Response(200, json={"data": {"workspaces": [
                {"workspace_id": "w", "workspace_type": 0}]}})
        if request.url.path.endswith("/get_membership_info"):
            return httpx.Response(200, json={"data": {"op_group_id": "g"}})
        if request.url.path == "/v1/api/openplatform/coding_plan/remains":
            return httpx.Response(200, json={"data": {"model_remains": [{
                "model_name": "general",
                "current_interval_remaining_percent": 30}]}})
        return httpx.Response(404)

    quota = await _client(handler).probe_quota(CRED)
    assert quota.probe_failed is False
    assert quota.remaining == 30.0
    assert EP_TOKEN_PLAN_CREDIT in calls


async def test_token_plan_windows_unreadable_shapes_return_none():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == EP_TOKEN_PLAN_CREDIT:
            return httpx.Response(200, json={"api_key": "k"})
        return httpx.Response(404)

    client = _client(handler)
    assert await client._token_plan_windows(CRED, {}) is None   # noqa: SLF001
    assert await client._token_plan_windows(  # noqa: SLF001
        CRED, {"api_key": "k"}) is None
    # HTTP 200 但业务码非 0
    assert await _client(lambda request: httpx.Response(
        200, json={"base_resp": {"status_code": 1004}}
    ))._token_plan_windows(CRED, {"api_key": "k"}) is None  # noqa: SLF001
    # HTTP 200 但窗口不可读
    assert await _client(lambda request: httpx.Response(
        200, json={"data": {"model_remains": []}}
    ))._token_plan_windows(CRED, {"api_key": "k"}) is None  # noqa: SLF001


async def test_token_plan_windows_http_and_transport_errors_return_none():
    assert await _client(lambda request: httpx.Response(
        500))._token_plan_windows(CRED, {"api_key": "k"}) is None  # noqa: SLF001

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert await _client(boom)._token_plan_windows(  # noqa: SLF001
        CRED, {"api_key": "k"}) is None


async def test_credit_pool_rejects_http_and_business_errors():
    def http_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"down")

    with pytest.raises(Exception, match="500"):
        await _client(http_error)._credit_pool(CRED, 0)   # noqa: SLF001

    def business_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"base_resp": {"status_code": 1004}})

    with pytest.raises(UpstreamProtocolViolation, match="1004"):
        await _client(business_error)._credit_pool(CRED, 0)  # noqa: SLF001


async def test_profile_falls_back_to_numeric_top_level_real_user_id():
    """老响应把数字 id 放在顶层 `real_user_id`：没有 userInfo 时仍能取到 real_id。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"real_user_id": "586717524587319299"})

    profile = await _client(handler).account_profile(CRED)
    assert profile == {"id": "586717524587319299", "name": "",
                       "real_id": "586717524587319299"}

    # 非数字的顶层 real_user_id 不当成 realUserID（签到网关只认数字）
    def opaque(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"real_user_id": "L5KEvv3JJRN2"})

    assert (await _client(opaque).account_profile(CRED))["real_id"] == ""


async def test_checkin_rejects_missing_claim_result():
    """上游只回 panel 没有 claim_result 时不能当成功（否则按成功封账）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == EP_SIGNIN_CLAIM
        return httpx.Response(200, json={"data": {"panel": {"scene": 2, "days": []}}})

    with pytest.raises(UpstreamProtocolViolation, match="claim_result"):
        await _client(handler).checkin(CRED)


async def test_signin_user_id_uses_stored_real_id_without_extra_profile_call():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.url.params["user_id"] == "586717524587319299"
        return httpx.Response(200, json={"data": {"claim_result": 1, "points": 400}})

    client = _client(handler)
    result = await client.checkin(CRED)
    assert result.ok is True
    assert result.already_checked_in is False
    # 落库已有 real_user_id 时不再查 user/info
    assert "/v1/api/user/info" not in calls
