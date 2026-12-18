"""渠道作用域配置端点：权限 / CSRF / 校验 / 审计 / 启动期项 / 英文本地化。"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from src.audit.actions import ACTION_SETTINGS_UPDATE
from src.db.conn import Database
from src.db.repo import ProviderSettingsRepository
from src.main import build_app
from tests.helpers.auth import isolated_settings, set_session_cookie

CJK = re.compile(r"[\u4e00-\u9fff]")


def _build(tmp_path, **overrides):
    app = build_app(isolated_settings(tmp_path, **overrides))
    return app


@pytest.fixture()
def client(tmp_path):
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        yield test_client


def test_list_providers_requires_admin(tmp_path):
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "guest")
        assert test_client.get("/api/settings/providers").status_code == 403


def test_list_providers_payload_shape(client):
    body = client.get("/api/settings/providers").json()
    providers = body["providers"]
    assert [page["provider"] for page in providers] == ["raccoon"]
    page = providers[0]
    keys = {row["key"] for row in page["settings"]}
    assert keys == {"raccoon_chat_min_interval", "raccoon_max_concurrency",
                    "raccoon_auto_login"}
    assert page["startup"] == [{
        "env_name": "RACCOON_CAPTCHA_URL",
        "label": "小浣熊领取侧车地址",
        "configured": False,
    }]


def test_list_providers_startup_configured_true(tmp_path):
    app = _build(tmp_path, RACCOON_CAPTCHA_URL="http://bridge.local:9000")
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        page = test_client.get("/api/settings/providers").json()["providers"][0]
    assert page["startup"][0]["configured"] is True
    # 启动期值（可能含凭据）不回显
    assert "bridge.local" not in json.dumps(page, ensure_ascii=False)


def test_settings_snapshot_advertises_provider_pages(client):
    body = client.get("/api/settings").json()
    assert body["provider_pages"] == ["raccoon"]


def test_put_provider_updates_scoped_value_and_returns_snapshot(client):
    response = client.put("/api/settings/providers/raccoon",
                          json={"values": {"raccoon_max_concurrency": 7}})
    assert response.status_code == 200, response.text
    page = response.json()
    row = next(item for item in page["settings"] if item["key"] == "raccoon_max_concurrency")
    assert row["value"] == 7
    assert row["scoped_overridden"] is True
    assert row["global_overridden"] is False


def test_put_provider_persists_and_live_reflects(tmp_path):
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        response = test_client.put("/api/settings/providers/raccoon",
                                   json={"values": {"raccoon_auto_login": "true"}})
        assert response.status_code == 200, response.text
        assert app.state.runtime_settings.raccoon_auto_login is True
        repo = ProviderSettingsRepository(Database(app.state.settings.db_path))
        assert repo.load_provider() == {"raccoon": {"raccoon_auto_login": "true"}}

        # null = 删除渠道覆盖，回落全局/env
        restored = test_client.put("/api/settings/providers/raccoon",
                                   json={"values": {"raccoon_auto_login": None}})
        assert restored.status_code == 200
        assert app.state.runtime_settings.raccoon_auto_login is False
        assert repo.load_provider() == {}


def test_put_provider_requires_admin(tmp_path):
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "guest")
        assert test_client.put("/api/settings/providers/raccoon",
                               json={"values": {"raccoon_auto_login": True}}).status_code == 403


def test_put_provider_requires_csrf(client):
    response = client.put("/api/settings/providers/raccoon",
                          json={"values": {"raccoon_auto_login": True}},
                          headers={"Origin": "http://evil.example.com"})
    assert response.status_code == 403


def test_put_provider_rejects_unknown_provider(client):
    assert client.put("/api/settings/providers/zen",
                      json={"values": {"raccoon_auto_login": True}}).status_code == 400


def test_put_provider_rejects_non_object_values(client):
    assert client.put("/api/settings/providers/raccoon",
                      json={"values": []}).status_code == 400
    assert client.put("/api/settings/providers/raccoon", json={}).status_code == 400


def test_put_provider_rejects_unknown_key_and_invalid_value(client):
    unknown = client.put("/api/settings/providers/raccoon",
                         json={"values": {"default_model": "x"}})
    assert unknown.status_code == 400
    invalid = client.put("/api/settings/providers/raccoon",
                         json={"values": {"raccoon_max_concurrency": -1}})
    assert invalid.status_code == 400
    assert "不能小于" in invalid.json()["error"]["message"]


def test_put_provider_is_audited(client):
    app = client.app
    client.put("/api/settings/providers/raccoon",
               json={"values": {"raccoon_chat_min_interval": 2.5,
                                "raccoon_auto_login": True}})
    events = app.state.audit.query(action=ACTION_SETTINGS_UPDATE)
    assert len(events) == 1
    assert events[0]["detail"] == (
        "provider:raccoon:raccoon_auto_login, "
        "provider:raccoon:raccoon_chat_min_interval")
    # 非法写入在落库前拒绝，不留审计
    client.put("/api/settings/providers/raccoon",
               json={"values": {"raccoon_max_concurrency": -1}})
    assert len(app.state.audit.query(action=ACTION_SETTINGS_UPDATE)) == 1


def test_provider_endpoints_speak_english_for_en_clients(client):
    listed = client.get("/api/settings/providers",
                        headers={"Accept-Language": "en-US"})
    assert listed.status_code == 200
    assert not CJK.search(json.dumps(listed.json(), ensure_ascii=False))
    page = listed.json()["providers"][0]
    assert page["startup"][0]["label"] == "Raccoon daily-credit bridge URL"
    assert page["settings"][0]["label"]

    updated = client.put("/api/settings/providers/raccoon",
                         json={"values": {"raccoon_auto_login": True}},
                         headers={"Accept-Language": "en-US"})
    assert updated.status_code == 200
    assert not CJK.search(json.dumps(updated.json(), ensure_ascii=False))

    # 中文模式仍回中文
    chinese = client.get("/api/settings/providers")
    assert any(CJK.search(item["label"]) for item in chinese.json()["providers"][0]["settings"])
