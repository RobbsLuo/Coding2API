"""凭证级指纹清洗开关端点（三态）：设置/清除、校验、权限、审计、编辑锁。"""

from __future__ import annotations

from src.audit.actions import (
    ACTION_CREDENTIAL_SANITIZE,
    ACTION_LABELS,
    ACTIONS,
)
from src.auth.rbac import ROLE_VIEWER


def _add_codebuddy(app, extra: dict | None = None) -> str:
    data = {"bearer_token": "t", "custom_unknown": "keep-me"}
    data.update(extra or {})
    return app.state.credentials.add(provider="codebuddy", credential_data=data)


def _add_trae(app) -> str:
    return app.state.credentials.add(provider="trae", credential_data={"accessToken": "t"})


def _row(client, credential_id: str) -> dict:
    rows = client.get("/api/credentials").json()["credentials"]
    return next(row for row in rows if row["id"] == credential_id)


def test_three_state_round_trip_list_and_audit(admin_client):
    app, client = admin_client
    credential_id = _add_codebuddy(app)
    url = f"/api/credentials/{credential_id}/sanitize"

    # 存量凭证缺键 = 跟随全局（None）
    assert _row(client, credential_id)["sanitize_markers"] is None

    # 显式开
    response = client.put(url, json={"value": True})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "sanitize_markers": True}
    assert _row(client, credential_id)["sanitize_markers"] is True
    stored = app.state.credentials.credential_data(credential_id)
    assert stored["sanitize_markers"] is True
    # 只改一键：其余字段（含未识别字段）原样保留
    assert stored["bearer_token"] == "t"
    assert stored["custom_unknown"] == "keep-me"

    # 显式关：false 必须能区分「未设置」
    response = client.put(url, json={"value": False})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "sanitize_markers": False}
    assert _row(client, credential_id)["sanitize_markers"] is False
    assert app.state.credentials.credential_data(credential_id)[
        "sanitize_markers"] is False

    # null = 清除覆盖、回到跟随全局
    response = client.put(url, json={"value": None})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "sanitize_markers": None}
    assert _row(client, credential_id)["sanitize_markers"] is None
    assert app.state.credentials.credential_data(credential_id)[
        "sanitize_markers"] is None

    events = app.state.audit.query(action=ACTION_CREDENTIAL_SANITIZE)
    # 同一秒内多次写入的时间戳相同，顺序不保证：按集合比对
    assert sorted(e["detail"] for e in events) == sorted(["开", "关", "跟随全局"])
    assert all(e["target"] == credential_id for e in events)
    assert all(e["actor"] == "root" for e in events)


def test_validation_and_capability(admin_client):
    app, client = admin_client
    codebuddy = _add_codebuddy(app)
    trae = _add_trae(app)
    url = f"/api/credentials/{codebuddy}/sanitize"

    # 缺 value / 非 bool 非 null → 400
    assert client.put(url, json={}).status_code == 400
    assert client.put(url, json={"value": "true"}).status_code == 400
    assert client.put(url, json={"value": 1}).status_code == 400
    assert client.put(url, json={"value": []}).status_code == 400
    # 凭证不存在 / 渠道不支持该能力 → 400
    assert client.put("/api/credentials/ghost/sanitize",
                      json={"value": True}).status_code == 400
    unsupported = client.put(f"/api/credentials/{trae}/sanitize",
                             json={"value": True})
    assert unsupported.status_code == 400
    assert "does not support sanitize" in unsupported.text
    # 失败的请求不写审计、不改库
    assert app.state.credentials.credential_data(codebuddy).get(
        "sanitize_markers") is None
    assert app.state.audit.query(action=ACTION_CREDENTIAL_SANITIZE) == []


def test_requires_operator(admin_client):
    """viewer（非 operator）不能改指纹清洗：403。"""
    from tests.helpers.auth import set_session_cookie

    app, client = admin_client
    credential_id = _add_codebuddy(app)
    app.state.user_repo.create("viewer", "x", role=ROLE_VIEWER)
    set_session_cookie(client, "viewer")
    response = client.put(f"/api/credentials/{credential_id}/sanitize",
                          json={"value": True})
    assert response.status_code == 403
    assert app.state.credentials.credential_data(credential_id).get(
        "sanitize_markers") is None


def test_holds_edit_lock(admin_client):
    """写入必须持凭证编辑锁：`save_credential_data` 是整份覆盖。"""
    app, client = admin_client
    credential_id = _add_codebuddy(app)
    lock = app.state.credentials.edit_lock(credential_id)

    seen: list[bool] = []
    original_save = app.state.credentials.save_credential_data

    def spy(*args, **kwargs):
        seen.append(lock.locked())
        return original_save(*args, **kwargs)

    app.state.credentials.save_credential_data = spy
    try:
        response = client.put(f"/api/credentials/{credential_id}/sanitize",
                              json={"value": False})
    finally:
        app.state.credentials.save_credential_data = original_save
    assert response.status_code == 200
    assert seen == [True]
    assert lock.locked() is False


def test_export_includes_sanitize_markers_and_reimport_roundtrip(admin_client):
    """sanitize_markers 不是机密：导出件保留它，再导入不丢三态。"""
    app, client = admin_client
    credential_id = _add_codebuddy(app)
    client.put(f"/api/credentials/{credential_id}/sanitize", json={"value": False})

    exported = client.get(f"/api/credentials/{credential_id}/export").json()
    assert exported["credential"]["sanitize_markers"] is False

    # 通过导入入口再进来：parse_credential 认这个键
    imported = client.post("/api/credentials", json={
        "provider": "codebuddy",
        "credential": {"token": "t2", "sanitize_markers": False},
    })
    assert imported.status_code == 200
    new_id = imported.json()["id"]
    assert _row(client, new_id)["sanitize_markers"] is False


def test_audit_action_registered():
    assert ACTION_CREDENTIAL_SANITIZE in ACTIONS
    assert ACTION_LABELS[ACTION_CREDENTIAL_SANITIZE] == "设置指纹清洗"
