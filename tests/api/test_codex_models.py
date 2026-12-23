"""`GET /codex/models`：Codex 原生 ModelsResponse 投影。

鉴权 / 白名单 / SWR 刷新与 `/v1/models` 同一套（复用 `serve_models`），本文件
锁定投影口径：必填字段、embedding 跳过、图片模态、context_window、思考档位
按 `client_version` 过滤与默认档规则。
"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from src.api.codex_models import codex_catalog
from src.config import Settings
from src.main import build_app
from src.provider.base import Model
from tests.helpers.constants import SECRET


class _Stub:
    """最小渠道替身：`list_models` 返回固定模型表。"""

    def __init__(self, pid: str, models: list[Model]) -> None:
        self.id = pid
        self._models = models

    async def list_models(self, _data):
        return list(self._models)

    def import_credential(self, raw):  # pragma: no cover - 未使用
        return raw


def _app(tmp_path, models: list[Model] | None = None,
         providers: dict | None = None):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    if providers is None:
        providers = {"trae": _Stub("trae", models or [Model(id="glm-5.3", name="GLM 5.3")])}
    app = build_app(settings, providers=providers)
    app.state.credentials.add(provider="trae",
                              credential_data={"accessToken": "a", "token": "t"})
    return app


def _key(app, allowed_models: str = "") -> dict[str, str]:
    created = app.state.api_keys.create("root", allowed_models=allowed_models)
    return {"Authorization": f"Bearer {created['api_key']}"}


def test_requires_api_key(tmp_path):
    """无 Key / 无效 Key 一律 401，不泄漏模型清单。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/codex/models").status_code == 401
        bad = client.get("/codex/models", headers={"x-api-key": "nope"})
    assert bad.status_code == 401
    assert "models" not in bad.json()


def test_accepts_x_api_key_and_bearer(tmp_path):
    """Bearer 与 Anthropic 风格的 x-api-key 都认（同一 dependency）。"""
    app = _app(tmp_path)
    key = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        via_header = client.get("/codex/models", headers={"x-api-key": key})
        via_bearer = client.get("/codex/models",
                                headers={"Authorization": f"Bearer {key}"})
    assert via_header.status_code == via_bearer.status_code == 200
    assert via_header.json() == via_bearer.json()


def test_returns_codex_models_response_shape(tmp_path):
    """返回 Codex 原生 `{"models": [...]}` 形状与全部必填字段。"""
    app = _app(tmp_path, models=[
        Model(id="glm-5.3", name="GLM 5.3", max_input_tokens=128000,
              supports_images=True, default_effort="high"),
        Model(id="kimi-k3-1", max_input_tokens=64000),
    ])
    with TestClient(app) as client:
        body = client.get("/codex/models", headers=_key(app)).json()
    assert list(body) == ["models"]
    items = body["models"]
    assert [item["slug"] for item in items] == ["glm-5.3", "kimi-k3-1"]
    assert [item["priority"] for item in items] == [0, 1]

    first = items[0]
    assert first == {
        "slug": "glm-5.3",
        "display_name": "GLM 5.3",
        "supported_reasoning_levels": [{
            "effort": "high",
            "description": "Sends reasoning_effort=high upstream",
        }],
        "shell_type": "shell_command",
        "visibility": "list",
        "supported_in_api": True,
        "priority": 0,
        "support_verbosity": False,
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "experimental_supported_tools": [],
        "input_modalities": ["text", "image"],
        "base_instructions": "Help the user with their coding tasks.",
        "supports_reasoning_summaries": False,
        "supports_parallel_tool_calls": False,
        "context_window": 128000,
        "default_reasoning_level": "high",
    }
    # 无 name → display_name 回退 slug；无 supports_images → 仅文本；无
    # default_effort / reasoning_efforts → 空档位且省略 default_reasoning_level。
    second = items[1]
    assert second["display_name"] == "Kimi K3 1"
    assert second["input_modalities"] == ["text"]
    assert second["supported_reasoning_levels"] == []
    assert second["context_window"] == 64000
    assert "default_reasoning_level" not in second
    assert "description" not in second


def test_respects_key_and_user_allowlists(tmp_path):
    """Key 白名单与用户白名单都生效（AND），白名单外模型不出现。"""
    app = _app(tmp_path, models=[
        Model(id="glm-5.3", name="GLM 5.3"),
        Model(id="deepseek-v4.1-flash", name="DeepSeek V4.1 Flash"),
    ])
    with TestClient(app) as client:
        only_glm = client.get("/codex/models",
                              headers=_key(app, allowed_models="glm-5.3")).json()
        assert [item["slug"] for item in only_glm["models"]] == ["glm-5.3"]

        app.state.user_repo.set_policy("root", allowed_models="deepseek-v4.1-flash",
                                       quota="")
        user_filtered = client.get("/codex/models", headers=_key(app)).json()
        assert [item["slug"] for item in user_filtered["models"]] == ["deepseek-v4.1-flash"]


def test_no_credential_channel_does_not_appear(tmp_path):
    """无凭证渠道的模型不出现（与 /v1/models 同口径）。"""
    app = _app(tmp_path, providers={
        "trae": _Stub("trae", [Model(id="glm-5.3")]),
        "codebuddy": _Stub("codebuddy", [Model(id="cb-only")]),
    })
    # 只给 trae 接凭证
    with TestClient(app) as client:
        body = client.get("/codex/models", headers=_key(app)).json()
    assert [item["slug"] for item in body["models"]] == ["glm-5.3"]


def test_skips_embedding_and_empty_slug_entries():
    """embedding 条目与空 slug 条目被跳过（纯投影函数直测）。"""
    entries: list[dict[str, Any]] = [
        {"id": "text-embedding-3", "type": "embedding"},
        {"id": ""},
        {"id": "glm-5.3", "name": "GLM 5.3"},
    ]
    out = codex_catalog(entries)
    assert [item["slug"] for item in out] == ["glm-5.3"]
    assert out[0]["priority"] == 0


def test_description_only_when_non_empty():
    """description 非空才写；空串 / 非字符串不写。"""
    out = codex_catalog([
        {"id": "a", "description": "Useful model"},
        {"id": "b", "description": ""},
        {"id": "c", "description": 123},
    ])
    assert out[0]["description"] == "Useful model"
    assert "description" not in out[1]
    assert "description" not in out[2]


def test_embedding_skipped_from_endpoint(tmp_path):
    """上游声明的 embedding 模型不出现在 Codex 目录里。"""
    app = _app(tmp_path, models=[
        Model(id="glm-5.3", name="GLM 5.3"),
        Model(id="embed-1", model_type="embedding"),
    ])
    with TestClient(app) as client:
        body = client.get("/codex/models", headers=_key(app)).json()
    assert [item["slug"] for item in body["models"]] == ["glm-5.3"]


def test_client_version_filters_custom_efforts(tmp_path):
    """< 0.138.0 只保留通用档位；>= 0.138.0 保留自定义档位（如 max）。"""
    app = _app(tmp_path, models=[Model(id="glm-5.3", default_effort="max")])
    with TestClient(app) as client:
        old = client.get("/codex/models?client_version=0.137.9",
                         headers=_key(app)).json()
        new = client.get("/codex/models?client_version=0.138.0",
                         headers=_key(app)).json()
    assert old["models"][0]["supported_reasoning_levels"] == []
    assert "default_reasoning_level" not in old["models"][0]
    assert new["models"][0]["supported_reasoning_levels"] == [{
        "effort": "max",
        "description": "Sends reasoning_effort=max upstream",
    }]
    assert new["models"][0]["default_reasoning_level"] == "max"


def test_client_version_parsing():
    """缺省 / 脏值 / 预发布后缀的版本解析口径。"""
    entries = [{"id": "m", "default_effort": "max"}]

    def has_custom(version: str) -> bool:
        return bool(codex_catalog(entries, version)[0]["supported_reasoning_levels"])

    # 缺省 / 脏值 / 段数不足 → 按最老版本，不允许自定义档位
    assert not has_custom("")
    assert not has_custom("garbage")
    assert not has_custom("0.13")
    assert not has_custom("0.x.0")
    assert not has_custom("0.137.0-rc1")
    # 多段含空 / 非数字片段都无法解析 → False
    assert not has_custom("0.138.0.garbage")
    assert not has_custom("v.138.0")
    # 预发布后缀剥掉后比较；两段式补 0（0.138 == 0.138.0）；三段式正常比较
    assert has_custom("0.138.0-alpha.1")
    assert has_custom("0.138.0+build.1")
    assert has_custom("0.138")
    assert has_custom("0.138.1")
    assert has_custom("0.139")
    assert has_custom("1.0.0")
    assert not has_custom("0.137.99")
    # 前导 v / V 与空白
    assert has_custom("v0.140.0")
    assert has_custom(" v0.138.0 ")
    assert has_custom("V0.138.0")
    assert not has_custom("v0.137.9")
    assert not has_custom("vv0.138.0")
    # 四段版本按数值逐段比较（缺失段补 0）
    assert has_custom("0.138.0.1")
    assert has_custom("v0.138.0.1")
    assert not has_custom("0.137.9.99")
    # 缺失段补 0：1 == 1.0.0
    assert has_custom("1")
    assert has_custom("1.0.0")
    assert has_custom("v1")
    assert has_custom("1.0.9")


def test_reasoning_efforts_normalization_and_default(tmp_path):
    """档位归一（off/disabled → none）、去重保序、默认档规则。"""
    entries = [
        {"id": "a", "reasoning_efforts": ["off", "low", "LOW", "disabled", "medium"]},
        {"id": "b", "reasoning_efforts": ["minimal", "high"], "default_effort": "high"},
        {"id": "c", "reasoning_efforts": ["minimal", "high"], "default_effort": "max"},
        {"id": "d", "reasoning_efforts": ["medium", "high"]},
        {"id": "e", "reasoning_efforts": []},
    ]
    out = codex_catalog(entries, "0.140.0")
    by_slug = {item["slug"]: item for item in out}

    # off/disabled 都折成 none 且去重；默认档有 none 时优先 none
    a = by_slug["a"]
    assert [lv["effort"] for lv in a["supported_reasoning_levels"]] == [
        "none", "low", "medium"]
    assert a["default_reasoning_level"] == "none"
    assert a["supported_reasoning_levels"][0]["description"] == (
        "Sends reasoning_effort=none upstream")

    # default_effort 在 levels 中 → 用它
    assert by_slug["b"]["default_reasoning_level"] == "high"
    # default_effort 不在 levels 中 → 回退规则（无 none 取 medium，无 medium 取首项）
    assert by_slug["c"]["default_reasoning_level"] == "minimal"
    assert by_slug["d"]["default_reasoning_level"] == "medium"
    # levels 为空 → 省略 default_reasoning_level
    assert by_slug["e"]["supported_reasoning_levels"] == []
    assert "default_reasoning_level" not in by_slug["e"]


def test_default_effort_used_as_candidate_when_no_efforts():
    """无 reasoning_efforts 时 default_effort 作为唯一候选档位。"""
    out = codex_catalog([
        {"id": "m", "default_effort": "off"},
        {"id": "n", "default_effort": None},
        {"id": "o", "reasoning_efforts": "not-a-list", "default_effort": "low"},
    ])
    assert [lv["effort"] for lv in out[0]["supported_reasoning_levels"]] == ["none"]
    assert out[0]["default_reasoning_level"] == "none"
    assert out[1]["supported_reasoning_levels"] == []
    assert "default_reasoning_level" not in out[1]
    # 非列表 reasoning_efforts 当缺失处理，退回 default_effort
    assert [lv["effort"] for lv in out[2]["supported_reasoning_levels"]] == ["low"]


def test_old_version_filters_custom_but_keeps_universal():
    """老版本过滤掉自定义档位，通用档位保留且默认档按过滤后的 levels 重算。"""
    out = codex_catalog([
        {"id": "m", "reasoning_efforts": ["max", "off", "low"]},
    ], "0.137.0")
    item = out[0]
    assert [lv["effort"] for lv in item["supported_reasoning_levels"]] == [
        "none", "low"]
    assert item["default_reasoning_level"] == "none"


def test_old_version_default_effort_custom_falls_back():
    """老版本 default_effort 是自定义档位（被过滤）→ 按剩余 levels 规则回退。"""
    out = codex_catalog([
        {"id": "m", "default_effort": "max"},
        {"id": "n", "reasoning_efforts": ["minimal", "high"],
         "default_effort": "max"},
    ], "0.137.0")
    assert "default_reasoning_level" not in out[0]
    assert out[1]["default_reasoning_level"] == "minimal"


def test_empty_pool_returns_empty_models(tmp_path):
    """无可用凭证 → `{"models": []}`（不是 404）。"""
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={})
    key = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        body = client.get("/codex/models",
                          headers={"Authorization": f"Bearer {key}"}).json()
    assert body == {"models": []}
