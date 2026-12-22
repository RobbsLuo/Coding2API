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
    # 渠道页顺序由 PROVIDER_SCOPED_KEYS 的插入顺序（= HOT_SETTINGS 声明序）
    # 决定：两个 CodeBuddy 站（指纹清洗规则表，issue #327）+ 小浣熊
    assert [page["provider"] for page in providers] == [
        "codebuddy", "codebuddy_intl", "raccoon"]
    page = next(item for item in providers if item["provider"] == "raccoon")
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
        pages = test_client.get("/api/settings/providers").json()["providers"]
        page = next(item for item in pages if item["provider"] == "raccoon")
    assert page["startup"][0]["configured"] is True
    # 启动期值（可能含凭据）不回显
    assert "bridge.local" not in json.dumps(page, ensure_ascii=False)


def test_settings_snapshot_advertises_provider_pages(client):
    body = client.get("/api/settings").json()
    assert body["provider_pages"] == ["codebuddy", "codebuddy_intl", "raccoon"]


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
    page = next(item for item in listed.json()["providers"]
                if item["provider"] == "raccoon")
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


# ------------------------------------------------- 指纹清洗规则表（issue #327）

def test_sanitize_policy_round_trip_through_endpoint(tmp_path):
    """渠道级规则表：保存后下一请求即生效（热更），两站互不影响。"""
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        response = test_client.put(
            "/api/settings/providers/codebuddy",
            json={"values": {"codebuddy_sanitize_policy": {
                "enabled": True,
                "rules": [{"from": "NEW-FP", "to": ""}],
            }}})
        assert response.status_code == 200, response.text
        runtime = app.state.runtime_settings
        policy = runtime.sanitize_policy("codebuddy")
        assert policy.enabled is True
        assert [rule.source for rule in policy.rules] == ["NEW-FP"]
        # 国际站读另一个 key：不受国内站规则影响
        assert runtime.sanitize_policy("codebuddy_intl").rules == ()

        # 落库文本是规范 JSON（紧凑、省略默认值）
        repo = ProviderSettingsRepository(Database(app.state.settings.db_path))
        assert repo.load_provider()["codebuddy"] == {
            "codebuddy_sanitize_policy": '{"enabled":true,"rules":[{"from":"NEW-FP","to":""}]}'}

        # 恢复默认：清掉渠道覆盖，回落 env 种子（空 = 只用内置规则）
        restored = test_client.put(
            "/api/settings/providers/codebuddy",
            json={"values": {"codebuddy_sanitize_policy": None}})
        assert restored.status_code == 200
        assert runtime.sanitize_policy("codebuddy").rules == ()
        assert repo.load_provider() == {}


def test_sanitize_policy_rejects_invalid_rules_before_persisting(client):
    """坏规则 400 且不落库：`to == from` / 未知字段 / 非对象一律拒。"""
    app = client.app
    for bad in (
        {"rules": [{"from": "a", "to": "a"}]},
        {"rules": [{"from": "a", "too": "b"}]},
        {"rules": [{"from": "自定义", "to": None}]},
        ["not", "an", "object"],
    ):
        response = client.put("/api/settings/providers/codebuddy",
                              json={"values": {"codebuddy_sanitize_policy": bad}})
        assert response.status_code == 400, response.text
    assert ProviderSettingsRepository(
        Database(app.state.settings.db_path)).load_provider() == {}
    assert app.state.runtime_settings.sanitize_policy("codebuddy").rules == ()


def test_sanitize_policy_cannot_cross_provider_scope(client):
    """渠道作用域白名单：国内站 key 不能写到国际站（反之亦然）。"""
    assert client.put("/api/settings/providers/codebuddy_intl",
                      json={"values": {"codebuddy_sanitize_policy": "{}"}}).status_code == 400
    assert client.put("/api/settings/providers/codebuddy",
                      json={"values": {"codebuddy_intl_sanitize_policy": "{}"}}).status_code == 400
    # 小浣熊页同样不认这两个 key
    assert client.put("/api/settings/providers/raccoon",
                      json={"values": {"codebuddy_sanitize_policy": "{}"}}).status_code == 400


def test_sanitize_policy_update_is_audited(client):
    app = client.app
    client.put("/api/settings/providers/codebuddy",
               json={"values": {"codebuddy_sanitize_policy": {"enabled": False}}})
    events = app.state.audit.query(action=ACTION_SETTINGS_UPDATE)
    assert len(events) == 1
    assert events[0]["detail"] == "provider:codebuddy:codebuddy_sanitize_policy"


def test_sanitize_policy_requires_admin_and_csrf(tmp_path):
    app = _build(tmp_path)
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "guest")
        assert test_client.put(
            "/api/settings/providers/codebuddy",
            json={"values": {"codebuddy_sanitize_policy": {"enabled": True}}}
        ).status_code == 403
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        assert test_client.put(
            "/api/settings/providers/codebuddy",
            json={"values": {"codebuddy_sanitize_policy": {"enabled": True}}},
            headers={"Origin": "http://evil.example.com"}).status_code == 403


def test_provider_page_exposes_sanitize_rule_rows(client):
    """渠道页下发逐行规则（含来源标注）；不支持清洗策略的渠道为空数组。"""
    app = client.app
    client.put("/api/settings/providers/codebuddy",
               json={"values": {"codebuddy_sanitize_policy": {
                   "rules": [{"from": "NEW-FP", "to": ""}]}}})
    pages = {page["provider"]: page
             for page in client.get("/api/settings/providers").json()["providers"]}

    rows = pages["codebuddy"]["sanitize_rules"]
    by_source = {row["from"]: row["origin"] for row in rows}
    assert by_source["NEW-FP"] == "custom"
    assert "builtin" in by_source.values()
    # 国际站未配置：只有内置规则
    assert {row["origin"] for row in pages["codebuddy_intl"]["sanitize_rules"]} == {
        "builtin"}
    # 小浣熊没有清洗策略：空数组（前端据此不渲染该区块）
    assert pages["raccoon"]["sanitize_rules"] == []
    assert app.state.runtime_settings.sanitize_rule_rows("raccoon") == []


def test_provider_page_sanitize_rows_survive_english_locale(client):
    """英文模式：规则原文是英文指纹，`origin` 由前端 tr() 渲染，响应里无中文。"""
    page = next(item for item in client.get(
        "/api/settings/providers", headers={"Accept-Language": "en-US"}
    ).json()["providers"] if item["provider"] == "codebuddy")
    assert page["sanitize_rules"]
    assert not CJK.search(json.dumps(page["sanitize_rules"], ensure_ascii=False))
