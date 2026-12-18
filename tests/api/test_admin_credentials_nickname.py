"""凭证备注名称修改端点：设置/清空、校验、权限、CSRF、审计、编辑版本号不变。"""

from __future__ import annotations

from src.audit.actions import (
    ACTION_CREDENTIAL_NICKNAME,
    ACTION_LABELS,
    ACTIONS,
)
from src.auth.rbac import ROLE_VIEWER
from src.nickname import MAX_NICKNAME_LENGTH


def _add_credential(app, nickname: str = "旧备注") -> str:
    return app.state.credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t-1"},
        nickname=nickname)


def _row(client, credential_id: str) -> dict:
    rows = client.get("/api/credentials").json()["credentials"]
    return next(row for row in rows if row["id"] == credential_id)


def test_set_nickname_round_trip_audit_and_returns_body(admin_client):
    app, client = admin_client
    credential_id = _add_credential(app)
    url = f"/api/credentials/{credential_id}/nickname"

    response = client.put(url, json={"nickname": "  主账号  "})
    assert response.status_code == 200
    assert response.json() == {"nickname": "主账号"}
    assert _row(client, credential_id)["nickname"] == "主账号"

    events = app.state.audit.query(action=ACTION_CREDENTIAL_NICKNAME)
    assert len(events) == 1
    assert events[0]["actor"] == "root"
    assert events[0]["target"] == credential_id
    assert events[0]["detail"] == "主账号"

    # 空串 = 清空，审计写明「（清空）」
    cleared = client.put(url, json={"nickname": "   "})
    assert cleared.status_code == 200
    assert cleared.json() == {"nickname": ""}
    assert _row(client, credential_id)["nickname"] == ""
    details = [event["detail"] for event in
               app.state.audit.query(action=ACTION_CREDENTIAL_NICKNAME)]
    assert "（清空）" in details


def test_set_nickname_does_not_bump_updated_at(admin_client):
    app, client = admin_client
    credential_id = _add_credential(app)
    before = _row(client, credential_id)["updated_at"]
    assert client.put(f"/api/credentials/{credential_id}/nickname",
                      json={"nickname": "新备注"}).status_code == 200
    assert _row(client, credential_id)["updated_at"] == before


def test_set_nickname_validation_and_missing_credential(admin_client):
    app, client = admin_client
    credential_id = _add_credential(app)
    url = f"/api/credentials/{credential_id}/nickname"

    # 非字符串（含缺失 / null / 数字 / 数组）→ 400
    for payload in ({}, {"nickname": None}, {"nickname": 123},
                    {"nickname": ["a"]}):
        assert client.put(url, json=payload).status_code == 400
    # 超长 → 400
    assert client.put(url, json={
        "nickname": "x" * (MAX_NICKNAME_LENGTH + 1)}).status_code == 400
    # 控制字符 → 400
    assert client.put(url, json={"nickname": "a\nb"}).status_code == 400
    # 未知凭证 → 400（与 tags / weight 端点同口径）
    assert client.put("/api/credentials/ghost/nickname",
                      json={"nickname": "x"}).status_code == 400
    # 失败的请求不改库、不写审计
    assert _row(client, credential_id)["nickname"] == "旧备注"
    assert app.state.audit.query(action=ACTION_CREDENTIAL_NICKNAME) == []


def test_set_nickname_requires_operator(admin_client):
    """viewer（非 operator）不能改备注名称：403。"""
    from tests.helpers.auth import set_session_cookie

    app, client = admin_client
    credential_id = _add_credential(app)
    app.state.user_repo.create("viewer", "x", role=ROLE_VIEWER)
    set_session_cookie(client, "viewer")
    response = client.put(f"/api/credentials/{credential_id}/nickname",
                          json={"nickname": "越权"})
    assert response.status_code == 403
    # viewer 的列表响应本来就不带 nickname（include_nickname=False），直接查仓储
    assert app.state.credentials.nickname_of(credential_id) == "旧备注"


def test_set_nickname_requires_csrf(admin_client):
    app, client = admin_client
    credential_id = _add_credential(app)
    response = client.put(
        f"/api/credentials/{credential_id}/nickname",
        json={"nickname": "跨站"},
        headers={"Origin": "http://evil.example.com"},
    )
    assert response.status_code == 403
    # viewer 的列表响应本来就不带 nickname（include_nickname=False），直接查仓储
    assert app.state.credentials.nickname_of(credential_id) == "旧备注"


def test_import_uses_same_nickname_validation(admin_client):
    """添加路径与修改端点复用同一份校验：非字符串 / 超长 / 控制字符都 400。"""
    _app, client = admin_client
    for nickname in (123, "x" * (MAX_NICKNAME_LENGTH + 1), "a\nb"):
        response = client.post("/api/credentials", json={
            "provider": "codebuddy",
            "credential": {"bearer_token": "t-import"},
            "nickname": nickname,
        })
        assert response.status_code == 400
    # 批量导入：坏条目进 failed，不连累其他条目
    batch = client.post("/api/credentials/batch-import", json={"items": [
        {"provider": "codebuddy", "credential": {"bearer_token": "t-bad"},
         "nickname": "a\nb"},
        {"provider": "codebuddy", "credential": {"bearer_token": "t-ok"},
         "nickname": "  好名字  "},
    ]})
    body = batch.json()
    assert [row["index"] for row in body["failed"]] == [0]
    assert "control characters" in body["failed"][0]["reason"]
    assert [row["index"] for row in body["created"]] == [1]


def test_audit_action_registered():
    assert ACTION_CREDENTIAL_NICKNAME in ACTIONS
    assert ACTION_LABELS[ACTION_CREDENTIAL_NICKNAME] == "设置备注名称"
