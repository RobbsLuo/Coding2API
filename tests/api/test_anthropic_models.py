"""`GET /anthropic/v1/models`：Anthropic 形状的 `anthropic/<渠道>/<模型>` 合成列表。

Claude Code 只能从 `GET {ANTHROPIC_BASE_URL}/v1/models` 自动发现模型，而归一
出口没有渠道信息；这条视图逐 (渠道, 模型) 展开，且 id 原样回填 `/v1/messages`
能命中所属渠道。`/v1/models` 的结构一字不改（本文件也有锁）。
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from src.config import Settings
from src.engine.model_resolver import (
    ProviderCatalog,
    resolve,
    strip_anthropic_prefix,
)
from src.main import build_app
from src.model_naming import ANTHROPIC_MODEL_PREFIX
from tests.helpers.constants import SECRET


class _Stub:
    """最小渠道替身：`list_models` 返回固定表。"""

    def __init__(self, pid: str, models: list[tuple[str, str]]) -> None:
        self.id = pid
        self._models = models

    async def list_models(self, _data):
        from src.provider.base import Model

        return [Model(id=model_id, name=name) for model_id, name in self._models]

    def import_credential(self, raw):  # pragma: no cover - 未使用
        return raw

    async def probe_quota(self, _credential_data):  # pragma: no cover - 探活任务用
        return None


class _Recording(_Stub):
    """记录实际转发出去的模型名（验证合成 id 路由回原渠道原模型）。"""

    def __init__(self, pid: str, models: list[tuple[str, str]]) -> None:
        super().__init__(pid, models)
        self.seen: list[str] = []

    async def stream_chat(self, _credential_data, _payload, model):
        from src.provider.base import Event, EventKind

        self.seen.append(model)
        yield Event(kind=EventKind.CONTENT, content="hi")
        yield Event(kind=EventKind.FINISH, finish_reason="stop")


def _app(tmp_path, providers: dict | None = None):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers=providers or {
        "trae": _Stub("trae", [("glm-5.3", "GLM 5.3"), ("kimi-k3-1", "Kimi-K3")]),
        "kilo": _Stub("kilo", [("dots-studio/dots-3-note-preview:free",
                                "Dots 3 Note Preview")]),
    })
    for provider in ("trae", "kilo"):
        app.state.credentials.add(provider=provider,
                                  credential_data={"accessToken": "a", "token": "t"})
    return app


def _key(app, allowed_models: str = "") -> dict[str, str]:
    created = app.state.api_keys.create("root", allowed_models=allowed_models)
    return {"Authorization": f"Bearer {created['api_key']}"}


def test_lists_anthropic_shaped_synthetic_ids(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.get("/anthropic/v1/models", headers=_key(app))
    assert response.status_code == 200
    body = response.json()
    ids = [item["id"] for item in body["data"]]
    assert ids == sorted(ids)
    assert body["has_more"] is False
    assert body["first_id"] == ids[0] and body["last_id"] == ids[-1]
    assert "anthropic/trae/glm-5.3" in ids
    # 带斜杠的上游原代号也整串进 id（回传时要能原样解析回来）
    assert "anthropic/kilo/dots-studio/dots-3-note-preview:free" in ids
    item = next(entry for entry in body["data"]
                if entry["id"] == "anthropic/trae/glm-5.3")
    assert item["type"] == "model" and item["display_name"] == "GLM 5.3"
    assert isinstance(item["created_at"], int)


def test_dedupes_same_channel_same_model(tmp_path):
    """同一渠道同一模型只出一条（多渠道模型的每条渠道各一条）。"""
    app = _app(tmp_path, providers={
        "trae": _Stub("trae", [("glm-5.3", "GLM 5.3"), ("glm-5.3", "GLM 5.3")]),
        "kilo": _Stub("kilo", [("glm-5.3", "GLM 5.3")]),
    })
    for provider in ("trae", "kilo"):
        app.state.credentials.add(provider=provider,
                                  credential_data={"accessToken": "a", "token": "t"})
    with TestClient(app) as client:
        ids = [item["id"] for item in
               client.get("/anthropic/v1/models", headers=_key(app)).json()["data"]]
    assert ids == ["anthropic/kilo/glm-5.3", "anthropic/trae/glm-5.3"]


def test_empty_pool_returns_empty_list(tmp_path):
    """无可用凭证 → 空列表（不是 404，也不产生幽灵模型）。"""
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={})
    with TestClient(app) as client:
        body = client.get("/anthropic/v1/models", headers=_key(app)).json()
    assert body == {"data": [], "has_more": False, "first_id": None, "last_id": None}


def test_requires_api_key(tmp_path):
    """无 Key / 无效 Key 与 `/v1/models` 同状态码，不泄漏渠道与模型清单。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/anthropic/v1/models").status_code == 401
        bad = client.get("/anthropic/v1/models", headers={"x-api-key": "nope"})
    assert bad.status_code == 401
    assert "data" not in bad.json()


def test_accepts_anthropic_style_x_api_key(tmp_path):
    """Anthropic SDK 把 Key 放 `x-api-key`（`client.models.list()` 固定如此）。"""
    app = _app(tmp_path)
    key = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        response = client.get("/anthropic/v1/models", headers={"x-api-key": key})
    assert response.status_code == 200
    assert response.json()["data"]


def test_respects_key_allowlist(tmp_path):
    """Key 白名单外的模型不出现（与原 /v1/models 同一套可见性判定）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        ids = [item["id"] for item in client.get(
            "/anthropic/v1/models",
            headers=_key(app, allowed_models="glm-5.3")).json()["data"]]
    assert ids == ["anthropic/trae/glm-5.3"]


def test_limit_caps_items_and_sets_has_more(tmp_path):
    """被 `limit` 截断时 `has_more=true`（官方语义：还有下一页）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = client.get("/anthropic/v1/models?limit=1", headers=_key(app)).json()
    assert len(body["data"]) == 1 and body["has_more"] is True
    assert body["first_id"] == body["last_id"] == body["data"][0]["id"]


def test_limit_not_truncating_keeps_has_more_false(tmp_path):
    """`limit` ≥ 总数时返回全量，`has_more=false`。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        full = client.get("/anthropic/v1/models", headers=_key(app)).json()
        body = client.get(f"/anthropic/v1/models?limit={len(full['data'])}",
                          headers=_key(app)).json()
    assert len(body["data"]) == len(full["data"]) and body["has_more"] is False
    # `created_at` 是请求时刻的 epoch 秒（从未拉过列表的渠道取当前时间），两次
    # 请求可能跨秒，故只比对稳定字段。
    def _stable(items):
        return [{k: v for k, v in item.items() if k != "created_at"} for item in items]
    assert _stable(body["data"]) == _stable(full["data"])


def test_no_limit_returns_all_with_has_more_false(tmp_path):
    """未传 `limit` = 全量，`has_more=false`；`after_id`/`before_id` 仍被忽略且不报错。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        full = client.get("/anthropic/v1/models", headers=_key(app)).json()
        body = client.get("/anthropic/v1/models?after_id=anthropic/trae/glm-5.3",
                          headers=_key(app)).json()
        backward = client.get("/anthropic/v1/models?before_id=anthropic/trae/glm-5.3",
                              headers=_key(app)).json()
    assert body["has_more"] is False

    # `created_at` 是请求时刻的 epoch 秒（从未拉过列表的渠道取当前时间），三次
    # 请求可能跨秒，故只比对稳定字段（与 test_limit_not_truncating 同口径）。
    def _stable(items):
        return [{k: v for k, v in item.items() if k != "created_at"} for item in items]

    assert _stable(body["data"]) == _stable(full["data"]) == _stable(backward["data"])
    assert body["data"]
    assert "anthropic/trae/glm-5.3" in [item["id"] for item in body["data"]]


def test_created_at_follows_channel_fetch_time(tmp_path):
    """`created_at` 取该渠道上次拉取时刻（有则换算成 epoch，无则当前时间）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        client.get("/v1/models", headers=_key(app))  # 触发拉取，写入 fetched_at
        services = app.state.services
        services.model_list_fetched_at["trae"] = time.monotonic() - 3600
        data = client.get("/anthropic/v1/models", headers=_key(app)).json()["data"]
    item = next(entry for entry in data if entry["id"] == "anthropic/trae/glm-5.3")
    assert abs(item["created_at"] - (int(time.time()) - 3600)) <= 5


def test_v1_models_stays_openai_shaped(tmp_path):
    """`/v1/models` 响应结构一字不改（只有 OpenAI 形状，无合成 id）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        body = client.get("/v1/models", headers=_key(app)).json()
    assert body["object"] == "list"
    assert not any(item["id"].startswith(ANTHROPIC_MODEL_PREFIX)
                   for item in body["data"])


def test_synthetic_id_routes_back_to_channel_model(tmp_path):
    """列表里拿到的 id 原样提交 `/v1/messages` → 命中该渠道的原始模型 id。"""
    trae = _Recording("trae", [("glm-5.3", "GLM 5.3")])
    app = _app(tmp_path, providers={"trae": trae})
    app.state.credentials.add(provider="trae", credential_data={"accessToken": "a"})
    key = app.state.api_keys.create("root")["api_key"]
    with TestClient(app) as client:
        model_id = client.get("/anthropic/v1/models",
                              headers={"x-api-key": key}).json()["data"][0]["id"]
        response = client.post("/v1/messages", headers={"x-api-key": key},
                               json={"model": model_id, "max_tokens": 16,
                                     "messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 200
    assert trae.seen == ["glm-5.3"]


def test_synthetic_id_passes_key_allowlist(tmp_path):
    """白名单 Key 拿到合成 id 后原样回传 → 不能被白名单判 400（列表与执行同口径）。"""
    trae = _Recording("trae", [("glm-5.3", "GLM 5.3")])
    app = _app(tmp_path, providers={"trae": trae})
    app.state.credentials.add(provider="trae", credential_data={"accessToken": "a"})
    key = app.state.api_keys.create("root", allowed_models="glm-*")["api_key"]
    with TestClient(app) as client:
        model_id = client.get("/anthropic/v1/models",
                              headers={"x-api-key": key}).json()["data"][0]["id"]
        response = client.post("/v1/messages", headers={"x-api-key": key},
                               json={"model": model_id, "max_tokens": 16,
                                     "messages": [{"role": "user", "content": "hi"}]})
    assert model_id == "anthropic/trae/glm-5.3"
    assert response.status_code == 200
    assert trae.seen == ["glm-5.3"]


def test_strip_anthropic_prefix_branches():
    catalog = ProviderCatalog()
    # 前缀剥离：`anthropic/<渠道>/<模型>` → `模型@渠道`
    assert strip_anthropic_prefix("anthropic/trae/glm-5.3", catalog) == "glm-5.3@trae"
    assert strip_anthropic_prefix("Anthropic/TRAE/glm-5.3", catalog) == "glm-5.3@trae"
    # 无前缀 / 未知渠道 / 缺模型段 → 原样返回（回落原有扁平名逻辑）
    assert strip_anthropic_prefix("glm-5.3", catalog) == "glm-5.3"
    assert strip_anthropic_prefix("anthropic/nope/glm-5.3", catalog) == \
        "anthropic/nope/glm-5.3"
    assert strip_anthropic_prefix("anthropic/trae", catalog) == "anthropic/trae"
    assert strip_anthropic_prefix("anthropic/trae/", catalog) == "anthropic/trae/"
    assert strip_anthropic_prefix("anthropic//glm-5.3", catalog) == "anthropic//glm-5.3"


def test_resolve_handles_synthetic_prefix():
    catalog = ProviderCatalog()
    target = resolve("anthropic/trae/glm-5.3", "auto", catalog)
    assert target.model == "glm-5.3" and target.providers == ("trae",)
    assert target.forced is True
    # 剥完对不上渠道 → 回落原串（不吞错，也不改扁平名行为）
    fallback = resolve("anthropic/no-such-channel/glm-5.3", "auto", catalog)
    assert fallback.model == "anthropic/no-such-channel/glm-5.3"
    flat = resolve("glm-5.3", "auto", catalog)
    assert flat.model == "glm-5.3" and flat.forced is False


def test_anthropic_items_skips_incomplete_and_duplicate_entries():
    """防御分支：条目缺该渠道原代号 / 两条条目撞同一 (渠道, 模型) 时跳过。

    正常管线里 `_merge_provider` 保证 `raw_ids` 覆盖 `providers`、条目按渠道内
    归一键去重，故这两支按构造不可达；这里直接喂手工条目锁住「宁可少一条也
    不出畸形 id」的兜底行为。
    """
    from types import SimpleNamespace

    from src.api.models import _anthropic_items

    services = SimpleNamespace(model_list_fetched_at={})
    entries = [
        {"id": "glm-5.3", "meta": {"name": "GLM 5.3"},
         "providers": {"trae", "kilo"}, "raw_ids": {"trae": "glm-5.3"}},
        {"id": "glm-5-3-dup", "meta": {}, "providers": {"trae"},
         "raw_ids": {"trae": "glm-5.3"}},
    ]
    items = _anthropic_items(services, entries)
    assert [item["id"] for item in items] == ["anthropic/trae/glm-5.3"]
    # display_name 缺展示名时回落对外 id
    assert items[0]["display_name"] == "GLM 5.3"
