"""Key 级模型别名（`api_keys.model_aliases`）：解析优先级、保存校验与迁移补列。

守着五件事：

1. Key 级别名命中 → 请求模型被改写为该 Key 自己的目标（两把 Key 各解各的，
   互不影响）；
2. Key 级未配置 / 未命中 → 行为与改造前逐字节一致（回落全局别名 / 原名透传）；
3. `模型@渠道` 强制写法不被别名改写；
4. 管理台保存时拦下写错的段，可读提示；
5. 老库经 `_MIGRATION_COLUMNS` 幂等补列，版本号 +1、数据不丢。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from src.api.deps import ApiKeyPrincipal
from src.api.endpoints import apply_key_aliases
from src.compat.openai.request import ChatRequest
from src.db.conn import Database
from src.db.migrate import SCHEMA_VERSION, apply_schema
from src.engine.model_resolver import ProviderCatalog
from src.main import build_app
from src.model_alias import alias_target, key_aliases
from tests.helpers.auth import isolated_settings, set_session_cookie
from tests.helpers.chat import chat_request


def _request(model: str) -> ChatRequest:
    body = chat_request(model=model)
    return ChatRequest(model=model, messages=[{"role": "user", "content": "hi"}],
                       stream=False, raw={"model": model, **body.raw})


# --------------------------------------------------------------------------- 解析

def test_key_aliases_parses_same_syntax_as_global():
    """Key 级与全局别名同一份解析器：目标带不带 `@渠道` 都能落成映射。"""
    mapping = key_aliases("fast=glm-5.3; Smart = kimi-k3@trae ;坏段", None)
    assert mapping == {"fast": "glm-5.3", "smart": "kimi-k3@trae"}
    # 空配置 = 无 Key 级别名（读路径只剩全局一层）
    assert key_aliases("", None) == {}


def test_alias_target_priority_and_passthrough():
    """命中改写、未命中/空映射/`@渠道` 原样返回（后三条是「回落全局」的入口）。"""
    mapping = {"fast": "glm-5.3"}
    assert alias_target("FAST", mapping) == "glm-5.3"
    assert alias_target("other", mapping) == "other"
    assert alias_target("fast", {}) == "fast"
    # `模型@渠道` 是用户钉死的强制写法，别名不得改写
    assert alias_target("fast@trae", mapping) == "fast@trae"


def test_apply_key_aliases_rewrites_model_and_raw():
    principal = ApiKeyPrincipal(username="alice", model_aliases={"fast": "glm-5.3"})
    rewritten = apply_key_aliases(_request("fast"), principal)
    assert rewritten.model == "glm-5.3"
    assert rewritten.raw["model"] == "glm-5.3"


def test_apply_key_aliases_without_hit_keeps_same_object():
    """未配置 / 未命中：返回同一个对象，下游行为与改造前逐字节一致。"""
    request = _request("glm-5.2")
    assert apply_key_aliases(request, ApiKeyPrincipal(username="a")) is request
    assert apply_key_aliases(
        request, ApiKeyPrincipal(username="a", model_aliases={"fast": "x"})) is request


# ------------------------------------------------------------------- HTTP 端到端

class _Stub:
    def __init__(self, pid: str, models: list[tuple[str, str]]) -> None:
        self.id = pid
        self._models = models

    async def list_models(self, _data):
        from src.provider.base import Model
        return [Model(id=model_id, name=name, max_input_tokens=128000)
                for model_id, name in self._models]

    def import_credential(self, raw):  # pragma: no cover - 本用例不调用
        return raw


def _app(tmp_path, aliases: str = ""):
    settings = isolated_settings(tmp_path, MODEL_ALIASES=aliases)
    app = build_app(settings, providers={
        "trae": _Stub("trae", [("glm-5.3", "GLM 5.3"), ("kimi-k3.1-pro", "Kimi-K3.1-Pro")]),
    })
    app.state.credentials.add(provider="trae",
                              credential_data={"accessToken": "a", "token": "t"})
    return app


def _client(app) -> TestClient:
    client = TestClient(app)
    set_session_cookie(client, "root")
    return client


def test_two_keys_resolve_their_own_alias(tmp_path):
    """Key A / Key B 把同一别名配成不同目标：两把 Key 各解析到各自目标。"""
    app = _app(tmp_path)
    with _client(app) as client:
        keys = []
        for name, mapping in (("A", "fast=glm-5.3"), ("B", "fast=kimi-k3.1-pro")):
            created = client.post("/api/api-keys", json={
                "name": name, "model_aliases": mapping})
            assert created.status_code == 200, created.text
            assert created.json()["model_aliases"] == mapping
            keys.append(created.json()["api_key"])
        # 列表回显该列（管理端编辑对话框读它）
        rows = client.get("/api/api-keys").json()["api_keys"]
        assert {row["name"]: row["model_aliases"] for row in rows} == {
            "A": "fast=glm-5.3", "B": "fast=kimi-k3.1-pro"}
        principals = [app.state.api_keys.authenticate(key) for key in keys]
        assert [key_aliases(row["model_aliases"], ProviderCatalog())
                for row in principals] == [{"fast": "glm-5.3"},
                                           {"fast": "kimi-k3.1-pro"}]


def test_key_alias_unset_falls_back_to_global(tmp_path):
    """Key 未配置别名 = 只有全局一层；Key 级未命中也回落全局（不报错）。"""
    app = _app(tmp_path, aliases="team=glm-5.3")
    with _client(app) as client:
        created = client.post("/api/api-keys", json={"name": "plain"})
        assert created.json()["model_aliases"] == ""
        principal = ApiKeyPrincipal(
            username="root", model_aliases=key_aliases(
                app.state.api_keys.authenticate(created.json()["api_key"])["model_aliases"],
                ProviderCatalog()))
        assert principal.model_aliases == {}
        # 未命中原样返回，全局别名照旧由执行侧解析
        assert apply_key_aliases(_request("team"), principal).model == "team"


@pytest.mark.parametrize(("mapping", "hint"), [
    ("fast glm-5.3", "缺少 `=`"),
    ("fast=", "没有可用的别名段"),
    ("fast=glm-5.3@unknown", "没有可用的别名段"),
])
def test_saving_invalid_alias_is_rejected(tmp_path, mapping, hint):
    """非法写法在保存时被拒绝，并给出可读提示（不是静默丢弃）。"""
    app = _app(tmp_path)
    with _client(app) as client:
        created = client.post("/api/api-keys", json={
            "name": "bad", "model_aliases": mapping})
        assert created.status_code == 400, created.text
        assert hint in created.json()["error"]["message"]
        key_id = client.post("/api/api-keys", json={"name": "ok"}).json()["id"]
        updated = client.put(f"/api/api-keys/{key_id}", json={"model_aliases": mapping})
        assert updated.status_code == 400, updated.text
        assert hint in updated.json()["error"]["message"]


def test_editing_alias_takes_effect_and_clears(tmp_path):
    """管理台增删改：保存后下一次鉴权就按新映射解析（无需重启）；清空 = 回到未配置。"""
    app = _app(tmp_path)
    with _client(app) as client:
        created = client.post("/api/api-keys", json={"name": "k"}).json()
        key_id, plaintext = created["id"], created["api_key"]
        updated = client.put(f"/api/api-keys/{key_id}",
                             json={"model_aliases": "fast=glm-5.3"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["changed"] == ["model_aliases"]
        row = app.state.api_keys.authenticate(plaintext)
        assert key_aliases(row["model_aliases"], ProviderCatalog()) == {
            "fast": "glm-5.3"}
        cleared = client.put(f"/api/api-keys/{key_id}", json={"model_aliases": ""})
        assert cleared.json()["changed"] == ["model_aliases"]
        assert app.state.api_keys.authenticate(plaintext)["model_aliases"] == ""


# ------------------------------------------------------------------ 迁移补列

def test_legacy_db_gains_model_aliases_column(tmp_path):
    """老库（api_keys 无 model_aliases 列）经迁移幂等补列，版本 +1、数据不丢。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE api_keys (
            id TEXT PRIMARY KEY, username TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
            key_digest TEXT NOT NULL UNIQUE, preview TEXT NOT NULL,
            created_at INTEGER NOT NULL, last_used_at INTEGER,
            provider_binding TEXT NOT NULL DEFAULT '', allowed_ips TEXT NOT NULL DEFAULT '',
            allowed_models TEXT NOT NULL DEFAULT '', expires_at INTEGER,
            quota TEXT NOT NULL DEFAULT '')
    """)
    conn.execute("INSERT INTO api_keys (id, username, key_digest, preview, created_at) "
                 "VALUES ('key_1', 'alice', 'd', 'sk-…', 1)")
    conn.commit()
    conn.close()
    apply_schema(db.connect())
    # 重复执行（再次启动）不报错、不清数据
    apply_schema(db.connect())
    rows = db.connect().execute(
        "SELECT id, model_aliases FROM api_keys").fetchall()
    assert [tuple(row) for row in rows] == [("key_1", "")]
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_saving_alias_to_unknown_model_is_rejected(tmp_path):
    """目录已就绪时，别名目标必须真的存在（REQ-47 验收项），创建与编辑都拦。"""
    app = _app(tmp_path)
    with _client(app) as client:
        key = app.state.api_keys.create("root")["api_key"]
        # 先拉一次列表，把渠道模型灌进目录（真实流程：客户端先列模型）
        listed = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        assert listed.status_code == 200, listed.text
        created = client.post("/api/api-keys", json={
            "name": "bad", "model_aliases": "fast=no-such-model"})
        assert created.status_code == 400, created.text
        assert "目标模型不存在" in created.json()["error"]["message"]
        # 目录里的目标（含展示名写法）照常可存
        ok = client.post("/api/api-keys", json={
            "name": "ok", "model_aliases": "fast=GLM 5.3;pro=kimi-k3.1-pro"})
        assert ok.status_code == 200, ok.text
        # 编辑同样校验：改成不存在的目标被拒，原值不动
        key_id = ok.json()["id"]
        rejected = client.put(f"/api/api-keys/{key_id}",
                              json={"model_aliases": "fast=ghost-model"})
        assert rejected.status_code == 400, rejected.text
        assert "目标模型不存在" in rejected.json()["error"]["message"]
        row = next(item for item in client.get("/api/api-keys").json()["api_keys"]
                   if item["id"] == key_id)
        assert row["model_aliases"] == "fast=GLM 5.3;pro=kimi-k3.1-pro"


def test_unknown_alias_target_allowed_before_catalog_ready(tmp_path):
    """目录一条都没拉到（冷启动）时只校验结构：不能把管理台锁死。"""
    app = _app(tmp_path)
    with _client(app) as client:
        # 清空缓存 = 启动窗口内还没拉到任何渠道的模型表（lifespan 会先回灌快照，
        # 故必须在客户端起来之后清）
        app.state.services.model_list_cache.clear()
        created = client.post("/api/api-keys", json={
            "name": "early", "model_aliases": "fast=not-pulled-yet"})
        assert created.status_code == 200, created.text
        assert created.json()["model_aliases"] == "fast=not-pulled-yet"


def test_blank_segments_and_parser_crash_are_handled(tmp_path, monkeypatch):
    """空段被跳过、解析器意外抛错归一为 400（不让 500 冒到管理台）。"""
    app = _app(tmp_path)
    with _client(app) as client:
        spaced = client.post("/api/api-keys", json={
            "name": "spaced", "model_aliases": "fast=glm-5.3; ;"})
        assert spaced.status_code == 200, spaced.text
        monkeypatch.setattr("src.api.admin_keys.parse_model_aliases",
                            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
        crashed = client.post("/api/api-keys", json={
            "name": "crash", "model_aliases": "fast=glm-5.3"})
        assert crashed.status_code == 400, crashed.text
        assert "无法解析" in crashed.json()["error"]["message"]
