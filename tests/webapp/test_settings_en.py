"""管理台「任务与配置」页文案的中英切换（COD-65）。

守两条：
1. **词典完整性**：103 项运行时配置、14 个后台任务、网关/任务分组的英文文案
   必须与中文源（`HOT_SETTINGS` / `TASK_SPECS` / `*_GROUPS`）一一对应，且英文
   串本身不含中日韩字符——漏翻会被这里挡住，而不是漏到英文界面。
2. **端点按 locale 下发**：`/api/settings` 与 `/api/tasks` 带 `Accept-Language:
   en-US` 时响应体无中文，缺省（中文模式）仍是原中文文案。
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from src.main import build_app
from src.runtime_settings import GATEWAY_GROUPS, HOT_SETTINGS
from src.tasks.status import TASK_GROUPS, TASK_SPECS
from src.webapp.settings_en import (
    EN_DESCRIPTIONS,
    EN_GROUP_LABELS,
    EN_LABELS,
    EN_SECTIONS,
    EN_TASK_DESCRIPTIONS,
    EN_TASK_LABELS,
    localize_setting,
    localize_settings_payload,
    localize_task,
    localize_tasks_payload,
)
from tests.helpers.auth import isolated_settings, set_session_cookie

CJK = re.compile(r"[\u4e00-\u9fff]")


@pytest.fixture()
def client(tmp_path):
    app = build_app(isolated_settings(tmp_path))
    with TestClient(app) as test_client:
        set_session_cookie(test_client, "root")
        yield test_client


def test_every_setting_has_english_label_and_description():
    """配置项漏翻会直接在英文界面露出中文，故按 key 全量对账。"""
    assert sorted(EN_LABELS) == sorted(spec.key for spec in HOT_SETTINGS)
    assert sorted(EN_DESCRIPTIONS) == sorted(spec.key for spec in HOT_SETTINGS)


def test_every_group_and_task_has_english_text():
    groups = [key for key, _ in GATEWAY_GROUPS] + [key for key, _ in TASK_GROUPS]
    assert sorted(EN_GROUP_LABELS) == sorted(groups)
    assert sorted(EN_TASK_LABELS) == sorted(spec.key for spec in TASK_SPECS)
    assert sorted(EN_TASK_DESCRIPTIONS) == sorted(spec.key for spec in TASK_SPECS)
    sections = {spec.section for spec in HOT_SETTINGS if spec.section is not None}
    assert set(EN_SECTIONS) == sections


def test_english_tables_contain_no_cjk():
    """英文词典本身必须是纯英文（抄错中文串会在这里炸）。"""
    for table in (EN_LABELS, EN_DESCRIPTIONS, EN_GROUP_LABELS, EN_SECTIONS,
                  EN_TASK_LABELS, EN_TASK_DESCRIPTIONS):
        for key, text in table.items():
            assert not CJK.search(text), f"{key}: {text}"


def test_localize_setting_keeps_chinese_in_zh_mode():
    item = {"key": "default_model", "label": "默认模型", "description": "中文说明", "value": "x"}
    assert localize_setting(item, "zh") == item
    # 不改入参：调用方（snapshot 缓存）复用同一份原始 dict
    assert item["label"] == "默认模型"


def test_localize_setting_falls_back_to_key_then_empty():
    """英文缺项：标签露 key（便于定位漏翻），描述/分节标题留空——绝不回落中文。"""
    item = {"key": "brand_new_setting", "label": "新配置", "description": "还没翻译",
            "section": "新分节"}
    localized = localize_setting(item, "en")
    assert localized["label"] == "brand_new_setting"
    assert localized["description"] == ""
    assert localized["section"] == ""


def test_localize_setting_translates_section():
    item = {"key": "alert_enabled", "label": "运维告警开关", "description": "中文",
            "section": "基础与迟滞"}
    assert localize_setting(item, "en")["section"] == "Basics and hysteresis"
    # 无分节的项不带 section 字段，不会凭空多出来
    assert "section" not in localize_setting({"key": "alert_enabled", "label": "x"}, "en")


def test_localize_settings_payload_translates_groups():
    payload = {
        "settings": [{"key": "default_model", "label": "默认模型", "description": "中文说明"}],
        "overridden": 0,
        "groups": [{"value": "model_routing", "label": "模型与回退"},
                   {"value": "brand_new_group", "label": "新分组"}],
    }
    localized = localize_settings_payload(payload, "en")
    assert localized["overridden"] == 0
    assert localized["settings"] == [{"key": "default_model", "label": "Default model",
                                      "description": EN_DESCRIPTIONS["default_model"]}]
    assert [group["label"] for group in localized["groups"]] == [
        "Models and fallback", "brand_new_group"]


def test_localize_task_handles_missing_fields_and_unknown_key():
    """手动运行响应的任务形状不保证带 name/description，缺字段时原样透传。"""
    assert localize_task({"key": "checkin", "runs": 1}, "en") == {"key": "checkin", "runs": 1}
    translated = localize_task({"key": "checkin", "name": "每日签到", "description": "中文"},
                               "en")
    assert translated["name"] == "Daily check-in"
    assert translated["description"] == EN_TASK_DESCRIPTIONS["checkin"]
    assert localize_task({"key": "brand_new_task", "name": "新任务", "description": "中文"},
                         "en") == {"key": "brand_new_task", "name": "brand_new_task",
                                   "description": ""}
    assert localize_task({"key": "checkin", "name": "每日签到"}, "zh")["name"] == "每日签到"


def test_localize_tasks_payload_translates_tasks_and_groups():
    payload = {
        "tasks": [{"key": "backup", "name": "数据库备份", "description": "中文", "runs": 2}],
        "groups": [{"value": "ops", "label": "运维与数据"}],
        "server_time": 1700000000,
    }
    localized = localize_tasks_payload(payload, "en")
    assert localized["server_time"] == 1700000000
    assert localized["tasks"][0]["name"] == "Database backup"
    assert localized["tasks"][0]["runs"] == 2
    assert localized["groups"] == [{"value": "ops", "label": "Operations and data"}]


def test_settings_endpoint_speaks_english_for_en_clients(client):
    english = client.get("/api/settings", headers={"Accept-Language": "en-US"})
    assert english.status_code == 200
    assert not CJK.search(json.dumps(english.json(), ensure_ascii=False))
    assert english.json()["settings"][0]["label"] == EN_LABELS[
        english.json()["settings"][0]["key"]]

    chinese = client.get("/api/settings")
    assert chinese.status_code == 200
    assert any(CJK.search(item["label"]) for item in chinese.json()["settings"])


def test_tasks_endpoint_speaks_english_for_en_clients(client):
    english = client.get("/api/tasks", headers={"Accept-Language": "en-US"})
    assert english.status_code == 200
    assert not CJK.search(json.dumps(english.json(), ensure_ascii=False))

    chinese = client.get("/api/tasks")
    assert chinese.status_code == 200
    assert any(CJK.search(group["label"]) for group in chinese.json()["groups"])
