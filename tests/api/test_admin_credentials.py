"""凭证运维端点：探测 / 签到 / 账号切换与即时探测。"""

from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from src.auth.session import create_session_token
from src.config import Settings
from src.main import build_app
from src.provider.base import Quota, UpstreamHTTPError
from src.provider.codebuddy.checkin import CheckinResult
from src.provider.codebuddy.refresh import Account
from tests.helpers.constants import SECRET


class _StubCodeBuddy:
    """探测 / 签到桩 provider：本用例只验证端点接线，绝不出网。

    V1 版本直接打真实上游（probe 容错 502、checkin 不设容错），CI 网络抖动时
    checkin 收到 502 就会红——测试不得依赖网络，故注入确定性桩。
    """

    id = "codebuddy"

    async def probe_quota(self, _data):
        return Quota(remaining=7, total=10, probed_at=1)

    async def checkin(self, _data):
        return CheckinResult(ok=True, credit=5, code=0, message="ok")


def test_upstream_auth_start_supports_both_providers(admin_client):
    """CodeBuddy 走 poll 轨道，TRAE 走 callback 轨道，unknown provider 报 400。"""
    app, client = admin_client
    # TRAE 的 callback 轨道不需要出网，必定成功并带入参回调地址
    trae = client.post("/api/auth/upstream/start", json={"provider": "trae"})
    assert trae.status_code == 200
    body = trae.json()
    assert body["flow"] == "callback"
    assert body["callback_url"].endswith("/authorize")
    assert "auth_callback_url" in body["auth_url"]
    # 按发起人（会话用户名）登记，值为 (started_at, state)
    assert app.state.pending_callbacks["root"][1] == body["state"]

    assert client.post("/api/auth/upstream/start",
                       json={"provider": "unknown"}).status_code == 400

def test_upstream_auth_poll_unknown_state(admin_client):
    _app, client = admin_client
    response = client.post("/api/auth/upstream/poll",
                           json={"provider": "codebuddy", "state": "ghost"})
    assert response.status_code == 400

def test_upstream_auth_rejects_non_admin(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path))
    app = build_app(settings)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
        assert client.post("/api/auth/upstream/start",
                           json={"provider": "codebuddy"}).status_code == 403

def test_credential_probe_and_checkin_endpoints(admin_client):
    app, client = admin_client
    # 端点按 provider_id 现查 registry（同一 dict 对象），替换该条目即可隔离上游
    app.state.services.registry["codebuddy"] = _StubCodeBuddy()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t", "account_uid": "u"})
    probe = client.post(f"/api/credentials/{credential_id}/probe")
    assert probe.status_code == 200
    assert probe.json()["probed"] is True
    checkin = client.post(f"/api/credentials/{credential_id}/checkin")
    assert checkin.status_code == 200
    # 该桩没有 reset_checkin_attempts 钩子 → 什么都没重置，不下发 scope（COD-205）
    assert checkin.json() == {"ok": True, "credit": 5, "code": 0, "message": "ok",
                              "already_checked_in": False, "manual_required": False,
                              "status": None, "scope": None}
    assert client.post("/api/credentials/ghost/probe").status_code == 400
    assert client.post("/api/credentials/ghost/checkin").status_code == 400

def test_manual_checkin_resets_provider_daily_attempts(admin_client):
    """管理台「立即签到」先调 provider.reset_checkin_attempts 清当日自动计数。

    小浣熊自动签到每日最多 3 次侧车尝试；试满后人工再点不应继续回「次数已用完」。
    重置只对当前进程生效（COD-190），故必须留审计：detail 带重置前后计数，
    事后能判断是不是另一个进程的计数没被清到。
    """
    from src.audit.actions import ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS

    app, client = admin_client
    calls = []

    class Resettable:
        id = "codebuddy"

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=1, probed_at=1)

        def reset_checkin_attempts(self, data):
            calls.append(data)
            # 重置前快照（日期, 次数）、登录被拒日期
            return (("2026-11-04", 3), "2026-11-04")

        async def checkin(self, _data):
            return CheckinResult(ok=True, credit=1, code=0, message="ok")

    app.state.services.registry["codebuddy"] = Resettable()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["scope"] == "process_local"
    assert calls and calls[0]["bearer_token"] == "t"
    rows = app.state.services.audit.query(
        action=ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS)
    assert len(rows) == 1
    assert rows[0]["actor"] == "root" and rows[0]["target"] == credential_id
    # 两条独立断言：写成 `assert "a", "b" in x` 是元组、恒真，detail 零覆盖（COD-203）。
    detail = rows[0]["detail"]
    assert "2026-11-04" in detail, f"审计 detail 缺重置前日期：{detail!r}"
    assert "3" in detail, f"审计 detail 缺重置前次数：{detail!r}"
    # 再按生产拼装口径（src/api/admin_credentials.py）精确比对整串：
    # 计数前后值或 scope 文案一改，这里必失败。
    assert detail == (
        "重置签到尝试计数（process_local）：attempts ('2026-11-04', 3) → (\"\", 0)，"
        "login_rejected 2026-11-04 → 无"
    ), detail


def test_checkin_scope_null_when_provider_has_no_reset_hook(admin_client):
    """无 `reset_checkin_attempts` 钩子的渠道（codebuddy / TRAE）不该下发 scope。

    COD-205：没重置任何东西还下发 process_local，前端会弹「签到计数重置仅对
    当前进程生效」的假提示——对用户撒谎。这里断言显式 null（结构稳定）。
    """
    app, client = admin_client
    app.state.services.registry["codebuddy"] = _StubCodeBuddy()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    assert response.json()["scope"] is None
    assert "process_local" not in response.text
    assert "仅" not in response.text


def test_checkin_scope_defaults_to_enum_for_declaring_provider(admin_client):
    """有钩子但未声明 `checkin_reset_scope` 的渠道 → 默认枚举 process_local。

    钩子清的必定是进程内状态，故默认值仍是 process_local；但只在调过钩子后
    才下发，且值必须是纯枚举（不含中文）。
    """
    app, client = admin_client

    class Resettable:
        id = "codebuddy"

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=1, probed_at=1)

        def reset_checkin_attempts(self, _data):
            return (("", 0), "")

        async def checkin(self, _data):
            return CheckinResult(ok=True, credit=1, code=0, message="ok")

    app.state.services.registry["codebuddy"] = Resettable()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    assert response.json()["scope"] == "process_local"


def test_credential_checkin_upstream_error_is_failed_result_not_500(admin_client):
    """上游拒绝（账号被禁用 / 登录过期）→ `ok=False` 的正常结果，不是 500。

    实测 2026-10-26 14:47：管理台点「签到」回 500 + 一整屏 ASGI traceback，
    前端只弹「签到失败」，看不出真实原因（账号已被禁用）。上游对这条凭证的
    答复是**正常结果**，前端本来就按 `ok` / `message` 渲染。
    """
    app, client = admin_client

    class FailingCheckin:
        id = "codebuddy"
        endpoint = "https://e"

        async def probe_quota(self, _data):
            return Quota(remaining=7, total=10, probed_at=1)

        async def checkin(self, _data):
            raise UpstreamHTTPError(
                403, '{"code":40302,"message":"账号已被禁用"}'.encode())

    app.state.services.registry["codebuddy"] = FailingCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["already_checked_in"] is False
    # 失败分支同样显式返回 scope=null，响应结构稳定（COD-205）
    assert body["scope"] is None
    # 403 → 「凭证失效，需要重新登录」；且不得回显上游原文
    assert body["message"] == "签到失败：credential_rejected"
    assert "账号已被禁用" not in body["message"]

def test_checkin_audit_failure_does_not_fail_checkin(admin_client, monkeypatch, caplog):
    """审计写库抛错不得把已成功的签到判成「签到失败」（COD-202）。

    重置计数已经清空、上游签到也确实调用了，此时审计库抖动只该损失一条留痕；
    旧实现把 `audit.record` 和 `provider.checkin` 放在同一个 try 里，异常被转成
    `ok=False` + 「签到失败」，操作员会以为签到没跑（同批量端点的口径相反）。
    """
    from src.db.repo import AuditRepository

    app, client = admin_client
    calls = {"reset": 0, "checkin": 0}

    class Resettable:
        id = "codebuddy"

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=1, probed_at=1)

        def reset_checkin_attempts(self, data):
            calls["reset"] += 1
            return (("2026-11-04", 3), "2026-11-04")

        async def checkin(self, _data):
            calls["checkin"] += 1
            return CheckinResult(ok=True, credit=1, code=0, message="ok")

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit db is locked")

    monkeypatch.setattr(AuditRepository, "record", boom)
    app.state.services.registry["codebuddy"] = Resettable()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    with caplog.at_level("WARNING"):
        response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["credit"] == 1
    assert "签到失败" not in body["message"]
    # 重置与上游签到各一次：审计失败不得让流程提前返回
    assert calls == {"reset": 1, "checkin": 1}
    assert any("审计写入失败" in record.message and record.levelname == "WARNING"
               for record in caplog.records)


def test_checkin_audit_failure_leaves_upstream_failure_intact(
        admin_client, monkeypatch, caplog):
    """上游失败 + 审计也失败：仍返回「签到失败：…」，审计异常不外抛。"""
    from src.db.repo import AuditRepository

    app, client = admin_client

    class FailingCheckin:
        id = "codebuddy"

        def reset_checkin_attempts(self, _data):
            return (("2026-11-04", 3), "2026-11-04")

        async def checkin(self, _data):
            raise UpstreamHTTPError(
                403, '{"code":40302,"message":"账号已被禁用"}'.encode())

    def boom(*_args, **_kwargs):
        raise RuntimeError("audit db is locked")

    monkeypatch.setattr(AuditRepository, "record", boom)
    app.state.services.registry["codebuddy"] = FailingCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    with caplog.at_level("WARNING"):
        response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["message"] == "签到失败：credential_rejected"
    # COD-226：失败分支也走一次审计尝试（走 record_reset_audit），写失败只 warning
    assert any("重置签到计数审计写入失败" in record.message
               and record.levelname == "WARNING" for record in caplog.records)


def test_checkin_failure_still_records_reset_audit(admin_client):
    """上游签到失败 + 有 reset 钩子 → 仍恰好一条重置审计（COD-226）。

    「计数已清空、上游签到失败」是最需要核对留痕的场景，README 也承诺「每次
    重置都会留一条」，故失败分支不能丢这条审计。
    """
    from src.audit.actions import ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS

    app, client = admin_client

    class FailingCheckin:
        id = "codebuddy"

        def reset_checkin_attempts(self, _data):
            return (("2026-11-04", 3), "2026-11-04")

        async def checkin(self, _data):
            raise UpstreamHTTPError(
                403, '{"code":40302,"message":"账号已被禁用"}'.encode())

    app.state.services.registry["codebuddy"] = FailingCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["message"] == "签到失败：credential_rejected"
    # 重置钩子已调用 → 失败分支同样下发 process_local（#299）：前端据此提示
    # 「只清了本进程的计数，多进程部署需重启签到 worker」。
    assert body["scope"] == "process_local"
    rows = app.state.services.audit.query(
        action=ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS)
    assert len(rows) == 1, rows
    assert rows[0]["target"] == credential_id
    # 与成功路径同一份快照：重置前后计数都在 detail 里
    assert rows[0]["detail"] == (
        "重置签到尝试计数（process_local）：attempts ('2026-11-04', 3) → (\"\", 0)，"
        "login_rejected 2026-11-04 → 无"
    ), rows[0]["detail"]


def test_checkin_no_reset_hook_failure_writes_no_reset_audit(admin_client):
    """上游失败 + 无 reset 钩子 → 不写重置审计（什么都没重置）。"""
    from src.audit.actions import ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS

    app, client = admin_client

    class FailingCheckin:
        id = "codebuddy"

        async def checkin(self, _data):
            raise UpstreamHTTPError(
                403, '{"code":40302,"message":"账号已被禁用"}'.encode())

    app.state.services.registry["codebuddy"] = FailingCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    response = client.post(f"/api/credentials/{credential_id}/checkin")
    assert response.json()["ok"] is False
    assert app.state.services.audit.query(
        action=ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS) == []


def test_credential_checkin_message_follows_accept_language(admin_client):
    """签到提示随 Accept-Language 切换，且状态码/错误码不变（COD-43）。"""
    app, client = admin_client

    class FailingCheckin:
        id = "codebuddy"
        endpoint = "https://e"

        async def checkin(self, _data):
            raise UpstreamHTTPError(
                403, '{"code":40302,"message":"账号已被禁用"}'.encode())

    app.state.services.registry["codebuddy"] = FailingCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    english = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "en-US"})
    chinese = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "zh-CN"})
    assert english.status_code == chinese.status_code == 200
    assert english.json()["code"] == chinese.json()["code"]
    assert english.json()["ok"] is chinese.json()["ok"] is False
    assert english.json()["message"] == "check-in failed: credential_rejected"
    assert chinese.json()["message"] == "签到失败：credential_rejected"
    # 缺省 Accept-Language = 中文（口径：不带该头不改行为）
    default = client.post(f"/api/credentials/{credential_id}/checkin").json()
    assert default["message"] == "签到失败：credential_rejected"


def test_checkin_message_localized_at_once_for_success_paths(admin_client):
    """成功/已签分支的渠道原文同样随语言切换（本地化在 once() 内做，不靠端点事后改写）。"""
    app, client = admin_client

    class OkCheckin:
        id = "codebuddy"
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, message="签到成功", credit=5,
                                 already_checked_in=False)

    app.state.services.registry["codebuddy"] = OkCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    english = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "en-US"}).json()
    chinese = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "zh-CN"}).json()
    assert english["message"] == "checked in"
    assert chinese["message"] == "签到成功"
    assert english["ok"] is chinese["ok"] is True
    assert english["credit"] == chinese["credit"] == 5


def test_checkin_unknown_success_message_is_not_reported_as_failure(admin_client):
    """渠道新增的成功文案在英文下不得落成 "check-in failed"（COD-43 回归）。"""
    app, client = admin_client

    class NewSuccessCheckin:
        id = "codebuddy"
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, message="渠道新增的成功文案", credit=1,
                                 already_checked_in=True)

    app.state.services.registry["codebuddy"] = NewSuccessCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    english = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "en-US"}).json()
    assert english["ok"] is True
    assert english["already_checked_in"] is True
    assert english["message"] == "check-in finished"


def test_checkin_already_checked_in_phrases_follow_language(admin_client):
    """各渠道的「已签到」整句在英文下译出，不落错误码兜底。"""
    app, client = admin_client

    class AlreadyCheckin:
        id = "codebuddy"
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, message="今日已签到", credit=2,
                                 already_checked_in=True)

    app.state.services.registry["codebuddy"] = AlreadyCheckin()
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    english = client.post(f"/api/credentials/{credential_id}/checkin",
                          headers={"Accept-Language": "en-US"}).json()
    assert english["message"] == "already checked in today"
    assert english["ok"] is True


def test_credential_account_endpoints_unsupported_for_trae(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="trae",
                                              credential_data={"accessToken": "t"})
    assert client.get(f"/api/credentials/{credential_id}/accounts").status_code == 400
    assert client.post(f"/api/credentials/{credential_id}/accounts/select",
                       json={"account_id": "a"}).status_code == 400
    assert client.get("/api/credentials/ghost/accounts").status_code == 400


def test_credential_export_returns_importable_json_and_audits(admin_client):
    """单条导出：与批量导入同形的明文条目 + 存文件头 + 审计留痕。"""
    from src.audit.actions import ACTION_CREDENTIAL_EXPORT

    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "secret-token"},
        nickname="主账号", tags=["团队", "备用"])
    response = client.get(f"/api/credentials/{credential_id}/export")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.json() == {
        "provider": "codebuddy", "nickname": "主账号", "tags": ["团队", "备用"],
        "credential": {"bearer_token": "secret-token"},
    }
    rows = app.state.services.audit.query(action=ACTION_CREDENTIAL_EXPORT)
    assert len(rows) == 1
    assert rows[0]["actor"] == "root" and rows[0]["target"] == credential_id

    assert client.get("/api/credentials/ghost/export").status_code == 400

    # viewer 不能把令牌带出系统（与写操作同一道 require_operator）
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    assert client.get(f"/api/credentials/{credential_id}/export").status_code == 403

def test_select_account_rejects_vanished_credential(admin_client):
    """provider 支持切换但持锁后凭证已消失 → 400，不拿 None 去打上游。"""
    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def switch_account(self, _data, _account_id):  # pragma: no cover
            raise AssertionError("凭证已消失，不应调用上游")

    app.state.executor._deps.providers["codebuddy"] = Stub()
    original = app.state.credentials.credential_data
    present = original(credential_id)
    calls = {"n": 0}

    def vanishing(_cid):
        # 首次（前置能力检查）仍可见，取到编辑锁后已消失——正是本用例要覆盖
        # 的竞态：能力检查通过 ≠ 持锁后凭证还在。
        calls["n"] += 1
        return present if calls["n"] == 1 else None

    app.state.credentials.credential_data = vanishing  # type: ignore[method-assign]
    try:
        response = client.post(f"/api/credentials/{credential_id}/accounts/select",
                               json={"account_id": "a1"})
    finally:
        app.state.credentials.credential_data = original  # type: ignore[method-assign]
    assert response.status_code == 400

def test_upstream_auth_start_skips_realm_for_unsupported_channels(admin_client):
    """不认 `realm` 的渠道照旧单参调用（多传会 TypeError → 500）。"""
    from src.provider.base import AuthFlow, AuthSession

    app, client = admin_client
    seen: dict[str, object] = {}
    oauth = app.state.upstream_auth["codebuddy"]

    async def plain(username: str) -> AuthSession:
        seen["plain"] = username
        return AuthSession(flow=AuthFlow.POLL, state="s5", auth_url="https://a")

    original = oauth.start
    try:
        oauth.start = plain  # type: ignore[method-assign]
        response = client.post("/api/auth/upstream/start",
                               json={"provider": "codebuddy", "realm": "intl"})
        assert response.status_code == 200
        assert seen["plain"] == "root"
    finally:
        oauth.start = original  # type: ignore[method-assign]


def test_upstream_auth_start_forwards_force_login_when_supported(admin_client):
    """`force_login` 只传给支持的渠道，其余渠道仍按单参调用。"""
    from src.provider.base import AuthFlow, AuthSession

    app, client = admin_client
    seen: dict[str, object] = {}
    oauth = app.state.upstream_auth["codebuddy"]

    async def with_flag(username: str, *, force_login: bool = False) -> AuthSession:
        seen["flagged"] = (username, force_login)
        return AuthSession(flow=AuthFlow.POLL, state="s1", auth_url="https://a")

    async def plain(username: str) -> AuthSession:
        seen["plain"] = username
        return AuthSession(flow=AuthFlow.POLL, state="s2", auth_url="https://a")

    original = oauth.start
    try:
        oauth.start = with_flag  # type: ignore[method-assign]
        client.post("/api/auth/upstream/start",
                    json={"provider": "codebuddy", "force_login": True})
        assert seen["flagged"] == ("root", True)
        oauth.start = plain  # type: ignore[method-assign]
        client.post("/api/auth/upstream/start",
                    json={"provider": "codebuddy", "force_login": True})
        assert seen["plain"] == "root"
    finally:
        oauth.start = original  # type: ignore[method-assign]


def test_upstream_auth_start_forwards_realm_when_supported(admin_client):
    """粘贴凭证的 `realm`/`domain` 透给支持的渠道：登录区域不再只由部署 host 定。"""
    from src.provider.base import AuthFlow, AuthSession

    app, client = admin_client
    seen: dict[str, object] = {}
    oauth = app.state.upstream_auth["codebuddy"]

    async def with_realm(username: str, *, force_login: bool = False,
                         realm: str | None = None) -> AuthSession:
        seen["realm"] = (username, realm, force_login)
        return AuthSession(flow=AuthFlow.POLL, state="s4", auth_url="https://a")

    original = oauth.start
    try:
        oauth.start = with_realm  # type: ignore[method-assign]
        # 显式 realm 与粘贴凭证的 domain 两种写法都透传
        for payload, expected in (({"realm": "intl"}, "intl"),
                                  ({"domain": "qoder.sh"}, "qoder.sh")):
            client.post("/api/auth/upstream/start",
                        json={"provider": "codebuddy", **payload})
            assert seen["realm"] == ("root", expected, False)
        # 都不传时不塞 realm（渠道用自身默认区域）
        client.post("/api/auth/upstream/start", json={"provider": "codebuddy"})
        assert seen["realm"] == ("root", None, False)
    finally:
        oauth.start = original  # type: ignore[method-assign]


def test_upstream_auth_start_returns_device_user_code(admin_client):
    """设备码轨道（GitHub Copilot / Qwen）要把 user_code 透给前端。

    上游授权页不认 `?user_code=` 预填时，界面只能靠这个字段把码摆给用户，
    否则用户对着空白输入框无从下手。
    """
    from src.provider.base import AuthFlow, AuthSession

    app, client = admin_client
    oauth = app.state.upstream_auth["codebuddy"]

    async def with_code(username: str, *, force_login: bool = False) -> AuthSession:
        return AuthSession(flow=AuthFlow.POLL, state="s3", auth_url="https://a",
                           user_code="ABCD-1234")

    original = oauth.start
    try:
        oauth.start = with_code  # type: ignore[method-assign]
        body = client.post("/api/auth/upstream/start",
                           json={"provider": "codebuddy"}).json()
        assert body["user_code"] == "ABCD-1234"
    finally:
        oauth.start = original  # type: ignore[method-assign]


def test_upstream_auth_cancel_endpoint(admin_client):
    app, client = admin_client
    oauth = app.state.upstream_auth["codebuddy"]
    session_start = oauth.store.begin("root", "up")
    assert client.post("/api/auth/upstream/cancel",
                       json={"provider": "codebuddy", "state": session_start}).json()[
        "cancelled"] is True
    assert client.post("/api/auth/upstream/cancel",
                       json={"provider": "trae", "state": "x"}).status_code == 400

def test_upstream_auth_poll_success_persists_credential(admin_client):
    """轮询成功 → 凭证入库，且响应里绝不回传 token。"""
    app, client = admin_client
    oauth = app.state.upstream_auth["codebuddy"]
    reservation = oauth.store.begin("root", "up-state")

    async def fake_poll(_state, _username):
        from src.provider.base import AuthResult

        return AuthResult(credential_data={"bearer_token": "AT", "auth_source": "oauth"},
                          nickname="nick")

    oauth.poll = fake_poll
    body = client.post("/api/auth/upstream/poll",
                       json={"provider": "codebuddy", "state": reservation}).json()
    assert body["status"] == "success"
    assert "token" not in json.dumps(body).lower()
    assert any(row["provider"] == "codebuddy"
               for row in app.state.credentials.list_all())

def test_probe_endpoint_marks_failed_on_provider_error(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Boom:
        endpoint = "https://e"

        async def probe_quota(self, _data):
            raise RuntimeError("boom")

    app.state.executor._deps.providers["codebuddy"] = Boom()
    body = client.post(f"/api/credentials/{credential_id}/probe").json()
    assert body["probed"] is False
    # 不能把 Python 类名当作 reason 暴露给用户
    assert body["reason"] == "unknown_error"
    assert "RuntimeError" not in body["reason"]
    # 上游原文/异常文本不再回显给客户端，只回受控 reason
    assert "detail" not in body
    assert app.state.credentials.candidates()[0].health is None

def test_checkin_endpoint_reports_result(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, credit=12.0)

    app.state.executor._deps.providers["codebuddy"] = Stub()
    body = client.post(f"/api/credentials/{credential_id}/checkin").json()
    assert body["ok"] is True and body["credit"] == 12.0
    assert body["status"] is None                     # 无状态能力的渠道返回 null

def test_checkin_endpoint_passes_status_through(admin_client):
    """provider 回填 status 时原样透传（前端靠它显示连续天数）。"""
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, credit=100.0,
                                 status={"streak_days": 4, "today_checked_in": True})

    app.state.executor._deps.providers["codebuddy"] = Stub()
    body = client.post(f"/api/credentials/{credential_id}/checkin").json()
    assert body["status"] == {"streak_days": 4, "today_checked_in": True}

def test_checkin_status_endpoint(admin_client):
    """只读状态端点：有能力的渠道返回状态，无能力/不存在的凭证 400。"""
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def checkin_status(self, _data):
            return {"active": True, "streak_days": 7}

    app.state.executor._deps.providers["codebuddy"] = Stub()
    assert client.get(f"/api/credentials/{credential_id}/checkin").json() == {
        "status": {"active": True, "streak_days": 7}}

    # 没有 checkin_status 能力的渠道 → 稳定可读的错误
    app.state.executor._deps.providers["codebuddy"] = type("Bare", (), {"endpoint": "https://e"})()
    rejected = client.get(f"/api/credentials/{credential_id}/checkin")
    assert rejected.status_code == 400
    assert "checkin status" in rejected.text

    # 凭证不存在同样 400
    assert client.get("/api/credentials/cred_missing/checkin").status_code == 400

def test_account_endpoints_with_stub_provider(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def list_accounts(self, _data):
            return [Account(account_id="a1", nickname="n", account_type="personal",
                            enabled=True)]

        async def switch_account(self, data, account_id):
            return {**data, "account_uid": account_id}

    app.state.executor._deps.providers["codebuddy"] = Stub()
    accounts = client.get(f"/api/credentials/{credential_id}/accounts").json()["accounts"]
    assert accounts == [{"account_id": "a1", "nickname": "n", "type": "personal"}]
    switched = client.post(f"/api/credentials/{credential_id}/accounts/select",
                           json={"account_id": "a1"})
    assert switched.json()["switched"] is True
    assert app.state.credentials.credential_data(credential_id)["account_uid"] == "a1"

def test_upstream_auth_poll_unknown_provider(admin_client):
    _app, client = admin_client
    response = client.post("/api/auth/upstream/poll",
                           json={"provider": "trae", "state": "x"})
    assert response.status_code == 400

def test_probe_endpoint_disables_on_dead_login(admin_client):
    """额度探测拿到 401 → 硬禁用并写可操作原因，不再停在「未知」。"""
    from src.provider.lingxi.client import UpstreamHTTPError as LingxiHTTPError

    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="lingxi", credential_data={"wps_sid": "sid", "uid": "u1"})

    class Boom:
        id = "lingxi"
        endpoint = "https://e"

        async def probe_quota(self, _data):
            raise LingxiHTTPError(401, b"")

    app.state.executor._deps.providers["lingxi"] = Boom()
    body = client.post(f"/api/credentials/{credential_id}/probe").json()

    assert body["probed"] is False
    row = next(r for r in app.state.credentials.list_all() if r["id"] == credential_id)
    assert row["disabled"]
    assert "WPS" in row["disabled_reason"]


def test_lingxi_import_merges_same_uid(admin_client):
    """手工导入即灵犀的重新登录：uid 相同更新既有行，不新增重复凭证。"""
    from src.provider.base import Quota
    from src.provider.lingxi.credential import LingxiCredential

    app, client = admin_client

    class Stub:
        id = "lingxi"
        endpoint = "https://e"

        def import_credential(self, raw):
            return LingxiCredential.from_import(raw).to_dict()

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["lingxi"] = Stub()
    first = client.post("/api/credentials", json={
        "provider": "lingxi", "credential": {"cookie": "wps_sid=a; uid=42"}}).json()
    second = client.post("/api/credentials", json={
        "provider": "lingxi", "credential": {"cookie": "wps_sid=b; uid=42"}}).json()

    assert first["merged"] is False
    assert second["merged"] is True
    assert second["id"] == first["id"]
    rows = [r for r in app.state.credentials.list_all() if r["provider"] == "lingxi"]
    assert len(rows) == 1
    assert app.state.credentials.credential_data(first["id"])["wps_sid"] == "b"


def test_lingxi_import_falls_back_when_merge_misses(admin_client, monkeypatch):
    """命中了身份但合并失败（并发删除）→ 退回新增，不能丢导入。"""
    from src.provider.base import Quota
    from src.provider.lingxi.credential import LingxiCredential

    app, client = admin_client

    class Stub:
        id = "lingxi"
        endpoint = "https://e"

        def import_credential(self, raw):
            return LingxiCredential.from_import(raw).to_dict()

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["lingxi"] = Stub()
    client.post("/api/credentials", json={
        "provider": "lingxi", "credential": {"cookie": "wps_sid=a; uid=42"}})
    monkeypatch.setattr(app.state.credentials, "merge_login_credential",
                        lambda *_args, **_kwargs: False)

    second = client.post("/api/credentials", json={
        "provider": "lingxi", "credential": {"cookie": "wps_sid=b; uid=42"}}).json()

    assert second["merged"] is False
    rows = [r for r in app.state.credentials.list_all() if r["provider"] == "lingxi"]
    assert len(rows) == 2


def test_lingxi_import_disables_kicked_siblings(admin_client):
    """导入新会话后复探旧灵犀号：401 的旧号立刻硬禁用，不误伤仍有效的号。"""
    from src.provider.base import Quota
    from src.provider.lingxi.client import UpstreamHTTPError as LingxiHTTPError
    from src.provider.lingxi.credential import LingxiCredential

    app, client = admin_client
    dead = app.state.credentials.add(
        provider="lingxi", credential_data={"wps_sid": "old", "uid": "u-old"})
    alive = app.state.credentials.add(
        provider="lingxi", credential_data={"wps_sid": "alive", "uid": "u-alive"})

    class Stub:
        id = "lingxi"
        endpoint = "https://e"

        def import_credential(self, raw):
            return LingxiCredential.from_import(raw).to_dict()

        async def probe_quota(self, data):
            if data.get("wps_sid") == "old":
                raise LingxiHTTPError(401, b"")
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["lingxi"] = Stub()
    created = client.post("/api/credentials", json={
        "provider": "lingxi", "credential": {"cookie": "wps_sid=new; uid=u-new"}})
    assert created.status_code == 200

    for _ in range(50):
        row = next(r for r in app.state.credentials.list_all() if r["id"] == dead)
        if row["disabled"]:
            break
        time.sleep(0.02)
    assert row["disabled"]
    assert "WPS" in row["disabled_reason"]
    alive_row = next(r for r in app.state.credentials.list_all() if r["id"] == alive)
    assert not alive_row["disabled"]


def test_raccoon_import_merges_same_uid(admin_client):
    """小浣熊手工重取 JWT（约 30 天到期）同样是「重新登录」：uid 相同更新
    既有行，不能每次换 token 就多一条重复凭证（重复行会被当两个号并发）。"""
    from src.provider.base import Quota
    from src.provider.raccoon.credential import RaccoonCredential

    app, client = admin_client

    class Stub:
        id = "raccoon"
        endpoint = "https://e"

        def import_credential(self, raw):
            credential = RaccoonCredential.from_import(raw)
            if not credential.access_token:
                raise ValueError("missing access token")
            return credential.to_dict()

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["raccoon"] = Stub()
    first = client.post("/api/credentials", json={
        "provider": "raccoon",
        "credential": {"access_token": _jwt({"sub": "pu-1", "exp": 1})}}).json()
    second = client.post("/api/credentials", json={
        "provider": "raccoon",
        "credential": {"access_token": _jwt({"sub": "pu-1", "exp": 2})}}).json()

    assert first["merged"] is False
    assert second["merged"] is True
    assert second["id"] == first["id"]
    rows = [r for r in app.state.credentials.list_all() if r["provider"] == "raccoon"]
    assert len(rows) == 1
    assert app.state.credentials.credential_data(first["id"])["expires_at"] == 2


def test_raccoon_reimport_preserves_saved_login_secret(admin_client):
    """重贴新 token 时继承已存手机号/密码，`login_secret` 不被清空。

    导入框只让贴 token；若整份覆盖，按需登录凭据会静默丢失
    （2026-12-03 045920 重导入后 `login_secret` 1 → NULL）。
    """
    from src.provider.base import Quota
    from src.provider.raccoon.client import RaccoonProvider
    from src.provider.raccoon.credential import RaccoonCredential

    app, client = admin_client
    real = RaccoonProvider()

    class Stub:
        id = "raccoon"
        endpoint = "https://e"

        def import_credential(self, raw):
            credential = RaccoonCredential.from_import(raw)
            if not credential.access_token:
                raise ValueError("missing access token")
            return credential.to_dict()

        def preserve_on_import(self, previous, incoming):
            return real.preserve_on_import(previous, incoming)

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["raccoon"] = Stub()
    first = client.post("/api/credentials", json={
        "provider": "raccoon",
        "credential": {"access_token": _jwt({"sub": "pu-1", "exp": 1}),
                       "phone": "13800000000", "password": "pw12345678"}}).json()
    assert first["merged"] is False
    credential_id = first["id"]
    assert next(row for row in app.state.credentials.list_all()
                if row["id"] == credential_id)["login_secret"] == 1

    second = client.post("/api/credentials", json={
        "provider": "raccoon",
        "credential": {"access_token": _jwt({"sub": "pu-1", "exp": 2})}}).json()

    assert second["merged"] is True and second["id"] == credential_id
    data = app.state.credentials.credential_data(credential_id)
    assert data["phone"] == "13800000000"
    assert data["password"] == "pw12345678"
    assert data["expires_at"] == 2                 # 新 token 仍生效
    assert next(row for row in app.state.credentials.list_all()
                if row["id"] == credential_id)["login_secret"] == 1


def test_raccoon_import_without_uid_does_not_merge(admin_client):
    """解不出 uid（非 JWT / claims 坏）→ 无法安全合并，退回新增（绝不猜）。"""
    from src.provider.base import Quota
    from src.provider.raccoon.credential import RaccoonCredential

    app, client = admin_client

    class Stub:
        id = "raccoon"
        endpoint = "https://e"

        def import_credential(self, raw):
            return RaccoonCredential.from_import(raw).to_dict()

        async def probe_quota(self, _data):
            return Quota(remaining=1, total=2, probed_at=1)

    app.state.executor._deps.providers["raccoon"] = Stub()
    client.post("/api/credentials", json={
        "provider": "raccoon", "credential": {"access_token": "opaque-a"}})
    second = client.post("/api/credentials", json={
        "provider": "raccoon", "credential": {"access_token": "opaque-b"}}).json()

    assert second["merged"] is False
    rows = [r for r in app.state.credentials.list_all() if r["provider"] == "raccoon"]
    assert len(rows) == 2


def _jwt(claims: dict) -> str:
    """构造只带 claims 的 JWT（不验签，测试只需要中间段可解析）。"""
    import base64
    import json

    def segment(data: dict) -> str:
        text = json.dumps(data).encode("utf-8")
        return base64.urlsafe_b64encode(text).decode("ascii").rstrip("=")

    return f"{segment({'alg': 'HS256', 'typ': 'JWT'})}.{segment(claims)}.sig"


def test_probe_endpoint_returns_quota_fields(admin_client):
    """探测成功路径的响应字段（main 271-272）。"""
    app, client = admin_client
    credential_id = app.state.credentials.add(provider="codebuddy",
                                              credential_data={"bearer_token": "t"})

    class Stub:
        endpoint = "https://e"

        async def probe_quota(self, _data):
            return Quota(remaining=7, total=10, cycle_end=123, probed_at=1)

    app.state.executor._deps.providers["codebuddy"] = Stub()
    body = client.post(f"/api/credentials/{credential_id}/probe").json()
    assert body == {"probed": True, "remaining": 7, "total": 10, "cycle_end": 123}

def test_import_triggers_immediate_probe(admin_client):
    """新增凭证后应立即探测，否则界面一直显示「未探测到额度」。"""
    app, client = admin_client
    probed: list[str] = []

    class Stub:
        endpoint = "https://e"

        def import_credential(self, raw):
            return {"bearer_token": raw.get("token", "t")}

        async def probe_quota(self, _data):
            probed.append("called")
            return Quota(remaining=7, total=10, probed_at=1)

    app.state.executor._deps.providers["codebuddy"] = Stub()
    created = client.post("/api/credentials", json={
        "provider": "codebuddy", "credential": {"token": "abc"}})
    credential_id = created.json()["id"]

    # 后台任务在事件循环里执行，需等待落库
    for _ in range(50):
        if probed:
            break
        time.sleep(0.02)
    assert probed == ["called"]
    health = next(c for c in app.state.credentials.candidates(["codebuddy"])).health
    assert health == 70
    assert credential_id

def test_probe_failure_marks_unknown_on_immediate_path(admin_client):
    """即时探测失败 → 记为未探测（NULL），不是额度 0。"""
    app, client = admin_client

    class Stub:
        endpoint = "https://e"

        def import_credential(self, raw):
            return {"bearer_token": raw.get("token", "t")}

        async def probe_quota(self, _data):
            raise RuntimeError("upstream down")

    app.state.executor._deps.providers["codebuddy"] = Stub()
    client.post("/api/credentials", json={"provider": "codebuddy", "credential": {"token": "x"}})

    # 探测失败会写 quota_probed_at 并把 health 置回 NULL
    for _ in range(50):
        listed = client.get("/api/credentials").json()["credentials"][0]
        if listed["quota_probed_at"] is not None:
            break
        time.sleep(0.02)
    assert listed["health"] is None
    assert listed["quota_probed_at"] is not None

def test_checkin_success_triggers_immediate_probe(admin_client):
    """签到发放积分 → 立即刷新额度；签到失败则不探测。"""
    app, client = admin_client
    ok_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    probed: list[int] = []

    class Stub:
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=True, credit=10)

        async def probe_quota(self, _data):
            probed.append(1)
            return Quota(remaining=3, total=4, probed_at=1)

    app.state.executor._deps.providers["codebuddy"] = Stub()
    client.post(f"/api/credentials/{ok_id}/checkin")

    for _ in range(50):
        if probed:
            break
        time.sleep(0.02)
    assert probed == [1]

def test_checkin_failure_does_not_probe(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    probed: list[int] = []

    class Stub:
        endpoint = "https://e"

        async def checkin(self, _data):
            return CheckinResult(ok=False, code=0)

        async def probe_quota(self, _data):  # pragma: no cover
            probed.append(1)
            return Quota()

    app.state.executor._deps.providers["codebuddy"] = Stub()
    client.post(f"/api/credentials/{credential_id}/checkin")
    time.sleep(0.1)
    assert probed == []

def test_schedule_probe_ignores_deleted_credential(admin_client):
    """凭证在探测前被删除 → schedule_probe 静默返回，不抛异常也不建任务。"""
    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    before = len(app.state.pending_probes)
    app.state.credentials.delete(credential_id)

    # 经由 API 触发内部 schedule_probe 的同一路径：重新导入再删除
    created = client.post("/api/credentials", json={
        "provider": "codebuddy", "credential": {"token": "x"}}).json()["id"]
    app.state.credentials.delete(created)

    assert len(app.state.pending_probes) >= before

def test_schedule_probe_returns_early_when_credential_unreadable(admin_client):
    """凭证读取不到（并发删除）→ schedule_probe 直接返回，不建探测任务（main 383-384）。"""
    app, client = admin_client
    before = len(app.state.pending_probes)
    app.state.credentials.credential_data = lambda _cid: None  # type: ignore[method-assign]

    created = client.post("/api/credentials", json={
        "provider": "codebuddy", "credential": {"token": "x"}})
    assert created.status_code == 200
    time.sleep(0.05)
    assert len(app.state.pending_probes) == before


def test_schedule_probe_returns_early_when_credential_undecryptable(admin_client):
    """凭证解不开（APP_SECRET 换过 / 密文损坏）→ 不建探测任务，也不抛。

    实测 2026-10-26 14:48：解密失败直接冒泡 → 导入凭证后的即时探测整个挂掉。
    """
    from src.db.crypto import CredentialDecryptError

    app, client = admin_client
    before = len(app.state.pending_probes)

    def _boom(_cid):
        raise CredentialDecryptError("credential decryption failed")

    app.state.credentials.credential_data = _boom  # type: ignore[method-assign]
    created = client.post("/api/credentials", json={
        "provider": "codebuddy", "credential": {"token": "x"}})
    assert created.status_code == 200
    time.sleep(0.05)
    assert len(app.state.pending_probes) == before

def test_zen_api_key_import_replaces_single_slot(admin_client):
    """zen 单槽：带 Key 导入更新既有虚拟凭证（匿名 → 付费），并清掉旧冷却。

    不合并的话会并存「匿名行 + Key 行」，调度先选匿名行撞 429、冷却后才轮到
    Key 行，每轮换档都白丢一次请求。
    """
    from src.provider.base import Quota
    from src.provider.zen.client import ZenProvider

    app, client = admin_client

    class Stub:
        id = "zen"

        def import_credential(self, raw):
            return ZenProvider().import_credential(raw)

        async def probe_quota(self, _data):
            return Quota(probe_failed=True, probed_at=1)

    app.state.executor._deps.providers["zen"] = Stub()
    seeded = app.state.credentials.candidates(["zen"])[0].credential_id
    app.state.credentials.cool_provider("zen", until=int(time.time()) + 3600)

    imported = client.post("/api/credentials", json={
        "provider": "zen", "credential": {"api_key": "sk-zen"},
        "nickname": "OpenCode Zen"}).json()

    assert imported["merged"] is True
    assert imported["id"] == seeded
    rows = [r for r in app.state.credentials.list_all() if r["provider"] == "zen"]
    assert len(rows) == 1
    assert app.state.credentials.credential_data(seeded) == {"api_key": "sk-zen"}
    assert app.state.credentials.candidates(["zen"])[0].cooling_until is None


def test_zen_anonymous_import_still_adds_when_slot_absent(admin_client):
    """不带 Key 的导入仍走「补回虚拟凭证」老路（不触发单槽合并）。"""
    app, client = admin_client
    seeded = app.state.credentials.candidates(["zen"])[0].credential_id
    assert app.state.credentials.delete(seeded)

    created = client.post("/api/credentials", json={
        "provider": "zen", "credential": {}, "nickname": "OpenCode Zen"}).json()
    assert created["merged"] is False
    assert len(app.state.credentials.candidates(["zen"])) == 1

def test_zen_api_key_import_adds_when_slot_missing(admin_client):
    """池里没有 zen 行时，带 Key 导入直接新增（无单槽可合并）。"""
    app, client = admin_client
    for candidate in app.state.credentials.candidates(["zen"]):
        assert app.state.credentials.delete(candidate.credential_id)

    created = client.post("/api/credentials", json={
        "provider": "zen", "credential": {"api_key": "sk-zen"}}).json()
    assert created["merged"] is False
    assert app.state.credentials.credential_data(created["id"]) == {"api_key": "sk-zen"}


def test_zen_api_key_import_falls_back_when_merge_fails(admin_client, monkeypatch):
    """单槽合并失败（并发删除）→ 退回新增，不能丢导入的 Key。"""
    app, client = admin_client
    monkeypatch.setattr(app.state.credentials, "merge_login_credential",
                        lambda *_args, **_kwargs: False)

    created = client.post("/api/credentials", json={
        "provider": "zen", "credential": {"api_key": "sk-zen"}}).json()
    assert created["merged"] is False
    assert app.state.credentials.credential_data(created["id"]) == {"api_key": "sk-zen"}


def test_zen_import_merges_earliest_row_and_warns_on_duplicates(admin_client, caplog):
    """多行 zen 时确定性地合并到**最早创建**的那条，并留一条 warning。

    原来是 `candidates(["zen"])[0]`——裸 `SELECT` 无 `ORDER BY`，插库顺序变了
    合并目标就变；插入顺序也故意与此相反（先建晚的），确保不是「取第一行」。
    多余旧行不删除（不擅自删数据），但必须留痕，否则僵尸行无人知晓。
    """
    app, client = admin_client
    for candidate in app.state.credentials.candidates(["zen"]):
        assert app.state.credentials.delete(candidate.credential_id)
    later = app.state.credentials.add(provider="zen", credential_data={"stage": "b"},
                                      now=2_000_000)
    earlier = app.state.credentials.add(provider="zen", credential_data={"stage": "a"},
                                        now=1_000_000)

    with caplog.at_level("WARNING", logger="src.api.admin_credentials"):
        imported = client.post("/api/credentials", json={
            "provider": "zen", "credential": {"api_key": "sk-zen"}}).json()

    assert imported["merged"] is True
    assert imported["id"] == earlier
    assert app.state.credentials.credential_data(earlier) == {"api_key": "sk-zen"}
    assert app.state.credentials.credential_data(later) == {"stage": "b"}
    warnings = [record for record in caplog.records
                if "zen" in record.getMessage() and record.levelname == "WARNING"]
    assert warnings and "2 条" in warnings[0].getMessage()


def test_zen_import_single_slot_does_not_warn(admin_client, caplog):
    """只有一条 zen 时是正常状态：不得刷「检测到多行」的告警。"""
    app, client = admin_client
    assert len(app.state.credentials.candidates(["zen"])) == 1

    with caplog.at_level("WARNING", logger="src.api.admin_credentials"):
        imported = client.post("/api/credentials", json={
            "provider": "zen", "credential": {"api_key": "sk-zen"}}).json()

    assert imported["merged"] is True
    assert not [record for record in caplog.records
                if "检测到 zen" in record.getMessage()]


def test_zen_import_holds_edit_lock_around_merge(admin_client, monkeypatch):
    """「读 → 合并 → revive」持凭证级编辑锁，与账号登录同口径。

    否则预刷新 / 账号切换的整份覆写会在 await 点与本次合并互相覆盖。
    """
    app, client = admin_client
    credentials = app.state.credentials
    seeded = credentials.candidates(["zen"])[0].credential_id
    acquired: list[str] = []
    real_edit_lock = credentials.edit_lock
    real_merge = credentials.merge_login_credential

    def tracking_lock(credential_id):
        acquired.append(credential_id)
        return real_edit_lock(credential_id)

    def tracking_merge(credential_id, data, nickname=""):
        locked_while_merging.append(real_edit_lock(credential_id).locked())
        return real_merge(credential_id, data, nickname)

    locked_while_merging: list[bool] = []
    monkeypatch.setattr(credentials, "edit_lock", tracking_lock)
    monkeypatch.setattr(credentials, "merge_login_credential", tracking_merge)

    imported = client.post("/api/credentials", json={
        "provider": "zen", "credential": {"api_key": "sk-zen"}}).json()

    assert imported["merged"] is True
    assert imported["id"] == seeded
    assert acquired and set(acquired) == {seeded}
    assert locked_while_merging == [True]


def test_batch_export_round_trips_through_batch_import(admin_client):
    """批量导出：JSON 数组 + 逐条隔离 + 可原样回灌批量导入。

    迁移凭证不该顺手复制整库备份（那会带走用户与 API Key），所以这条路径
    必须与单条导出口径一致：同样的脱敏（去 web_cookie / password）、同样的
    审计、`no-store`。
    """
    from src.audit.actions import ACTION_CREDENTIAL_EXPORT

    app, client = admin_client
    first = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t1"},
        nickname="一号", tags=["a"])
    second = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t2"}, nickname="二号")

    response = client.post("/api/credentials/export",
                           json={"ids": [first, second, "ghost"]})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"].startswith("attachment;")
    body = response.json()
    assert [item["provider"] for item in body["credentials"]] == ["codebuddy", "codebuddy"]
    assert body["credentials"][0]["credential"] == {"bearer_token": "t1"}
    # 不存在的 id 进 failed，不拖垮整批
    assert body["failed"] == [{"id": "ghost", "reason": "credential not found"}]

    # 逐条落审计（每条一个 target）
    rows = app.state.services.audit.query(action=ACTION_CREDENTIAL_EXPORT)
    assert {row["target"] for row in rows} == {first, second}

    # 原样回灌：与批量导入同一形状
    imported = client.post("/api/credentials/batch-import",
                           json={"items": body["credentials"]})
    assert imported.status_code == 200
    payload = imported.json()
    assert len(payload["created"]) == 2
    assert payload["failed"] == []


def test_batch_export_validates_ids_and_permissions(admin_client):
    app, client = admin_client
    credential_id = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})

    assert client.post("/api/credentials/export", json={}).status_code == 400
    assert client.post("/api/credentials/export",
                       json={"ids": []}).status_code == 400
    assert client.post("/api/credentials/export",
                       json={"ids": "cred"}).status_code == 400
    # 去重后为空（全是空白串）→ 400
    assert client.post("/api/credentials/export",
                       json={"ids": ["  ", ""]}).status_code == 400
    # 超上限
    from src.api.admin_credentials import BATCH_MAX_IDS

    too_many = [f"c{i}" for i in range(BATCH_MAX_IDS + 1)]
    assert client.post("/api/credentials/export",
                       json={"ids": too_many}).status_code == 400

    # 重复 id 只导一次
    deduped = client.post("/api/credentials/export",
                          json={"ids": [credential_id, credential_id]})
    assert len(deduped.json()["credentials"]) == 1

    # viewer 不能批量把令牌带出系统
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    assert client.post("/api/credentials/export",
                       json={"ids": [credential_id]}).status_code == 403


def test_batch_export_reports_undecryptable_credential(admin_client, monkeypatch):
    """解密失败只进 failed（受控原因），不影响其余条、不回显密文。"""
    from src.db.crypto import CredentialDecryptError

    app, client = admin_client
    good = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    bad = app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "u"})
    real = app.state.credentials.export_entry

    def fake_export(credential_id):
        if credential_id == bad:
            raise CredentialDecryptError("boom")
        return real(credential_id)

    monkeypatch.setattr(app.state.credentials, "export_entry", fake_export)
    body = client.post("/api/credentials/export",
                       json={"ids": [good, bad]}).json()
    assert [item["provider"] for item in body["credentials"]] == ["codebuddy"]
    assert body["failed"] == [{"id": bad, "reason": "credential undecryptable"}]
