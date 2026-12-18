"""API Key 策略：IP / 模型白名单、仓储与绑定收窄。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.auth.access import (
    MAX_IP_ENTRIES,
    client_ip,
    ip_allowed,
    model_allowed,
    normalize_allowed_ips,
    normalize_allowed_models,
    split_entries,
)
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import ApiKeyRepository, CredentialRepository
from src.engine.executor import Executor, ExecutorDeps
from src.engine.scheduler import Scheduler
from src.main import build_app
from tests.helpers.auth import isolated_settings as _settings
from tests.helpers.constants import SECRET
from tests.helpers.events import GOOD


@pytest.fixture()
def keys(tmp_path):
    db = Database(tmp_path / "keys.sqlite3")
    apply_schema(db.connect())
    yield ApiKeyRepository(db)
    db.close()



def _create_key(client, **payload) -> dict:
    response = client.post("/api/api-keys", json={"name": "t", **payload})
    assert response.status_code == 200, response.text
    return response.json()

class _Provider:
    def __init__(self, provider_id: str) -> None:
        self.id = provider_id
        self.calls = 0

    async def stream_chat(self, _credential_data, _payload, _model):
        self.calls += 1
        for event in GOOD:
            yield event

@pytest.fixture()
def dual(tmp_path):
    db = Database(tmp_path / "dual.sqlite3")
    apply_schema(db.connect())
    repo = CredentialRepository(db, CredentialCipher(SECRET))
    repo.add(provider="codebuddy", credential_data={"bearer_token": "cb"})
    repo.add(provider="trae", credential_data={"accessToken": "trae"})
    yield repo
    db.close()

def _executor(repo, aliases):
    assert repo is not None
    cb, trae = _Provider("codebuddy"), _Provider("trae")
    return (Executor(ExecutorDeps(providers={"codebuddy": cb, "trae": trae},
                                  credentials=repo, scheduler=Scheduler(),
                                  default_model="glm-5.2", model_aliases=aliases)),
            cb, trae)

def _chat(model="glm-5.2"):
    from src.compat.openai.request import parse_chat_request

    return parse_chat_request({"model": model,
                               "messages": [{"role": "user", "content": "hi"}]})

def test_split_entries_trims_and_drops_blanks():
    assert split_entries(None) == []
    assert split_entries("") == []
    assert split_entries(" 10.0.0.1 , , 192.168.1.0/24 ") == [
        "10.0.0.1", "192.168.1.0/24"]

def test_normalize_allowed_ips_canonicalizes_and_dedupes():
    assert normalize_allowed_ips("10.0.0.1") == "10.0.0.1/32"
    assert normalize_allowed_ips("10.0.0.1/32,10.0.0.1") == "10.0.0.1/32"
    assert normalize_allowed_ips(" 192.168.1.5/24 ") == "192.168.1.0/24"
    assert normalize_allowed_ips("") == ""

def test_normalize_allowed_ips_rejects_garbage():
    with pytest.raises(ValueError, match="非法 IP/CIDR"):
        normalize_allowed_ips("not-an-ip")

def test_normalize_allowed_ips_enforces_entry_cap():
    many = ",".join(f"10.0.{i}.0/24" for i in range(MAX_IP_ENTRIES + 1))
    with pytest.raises(ValueError, match="最多"):
        normalize_allowed_ips(many)
    # 恰好在上限内可以通过
    assert normalize_allowed_ips(
        ",".join(f"10.0.{i}.0/24" for i in range(MAX_IP_ENTRIES))) != ""

def test_ip_allowed_empty_means_unrestricted():
    assert ip_allowed("1.2.3.4", "") is True
    assert ip_allowed("1.2.3.4", None) is True

def test_ip_allowed_matches_single_and_network():
    assert ip_allowed("10.0.0.1", "10.0.0.1/32") is True
    assert ip_allowed("10.0.0.2", "10.0.0.1/32") is False
    assert ip_allowed("10.1.2.3", "10.0.0.0/8") is True
    assert ip_allowed("2001:db8::1", "2001:db8::/32") is True

def test_ip_allowed_rejects_when_ip_or_entry_unusable():
    # 拿不到对端地址 → 拒绝（不能默认放行）
    assert ip_allowed("", "10.0.0.1/32") is False
    assert ip_allowed("not-an-ip", "10.0.0.1/32") is False
    # 脏条目在读取路径被丢弃，但合法条目仍然生效
    assert ip_allowed("10.0.0.1", "garbage,10.0.0.1/32") is True
    # 整份白名单不可解析 → 拒绝（fail closed，不因脏数据敞开）
    assert ip_allowed("10.0.0.1", "garbage") is False

def test_ip_allowed_never_crosses_address_families():
    assert ip_allowed("::1", "10.0.0.0/8") is False

def test_client_ip_ignores_xff_unless_trusted():
    assert client_ip("10.0.0.9", "1.2.3.4", trust_proxy=False) == "10.0.0.9"
    assert client_ip(None, None, trust_proxy=False) == ""
    # 受信反代：取最后一个条目（紧邻代理实际看到的地址）
    assert client_ip("127.0.0.1", "1.2.3.4, 10.0.0.9", trust_proxy=True) == "10.0.0.9"
    # 开了但头是空的 → 回落对端
    assert client_ip("127.0.0.1", " , ", trust_proxy=True) == "127.0.0.1"

def test_normalize_allowed_models_trims_and_dedupes():
    assert normalize_allowed_models(None) == ""
    assert normalize_allowed_models("") == ""
    assert normalize_allowed_models(" glm-* , kimi-k3 , GLM-* ") == "glm-*,kimi-k3"

def test_normalize_allowed_models_rejects_overlong_and_too_many():
    with pytest.raises(ValueError, match="过长"):
        normalize_allowed_models("x" * 129)
    many = ",".join(f"m{i}" for i in range(129))
    with pytest.raises(ValueError, match="最多"):
        normalize_allowed_models(many)
    assert normalize_allowed_models(",".join(f"m{i}" for i in range(128))) != ""

def test_model_allowed_empty_means_unrestricted():
    assert model_allowed("glm-5.2", "") is True
    assert model_allowed("glm-5.2", None) is True

def test_model_allowed_matches_glob_case_insensitively():
    assert model_allowed("glm-5.2", "glm-*") is True
    assert model_allowed("GLM-5.2", "glm-*") is True
    assert model_allowed("kimi-k3", "glm-*") is False
    assert model_allowed("kimi-k3", "glm-*,kimi-k3") is True

def test_model_allowed_treats_separator_variants_as_same_model():
    # 白名单与请求的分隔符写法不同（多 / 少 / 点 / 连字符）也放行：
    # 聚合层把两者并成一条。
    assert model_allowed("kimi-k3-1-pro", "kimi-k3.1-pro") is True
    assert model_allowed("kimi-k3.1-pro", "kimi-k3-1-pro") is True
    assert model_allowed("kimi-k3-1-pro@trae", "kimi-k3.1-pro") is True
    assert model_allowed("hy4-flash", "hy4flash") is True
    assert model_allowed("hy4flash", "hy4-flash") is True
    assert model_allowed("hy4-flash", "hy4-*") is True
    assert model_allowed("gpt-6-sol", "kimi-k3.1-pro") is False


def test_model_allowed_glob_does_not_use_separator_variants():
    """glob 只匹配真实请求名：变体不能被通配符放大成越权放行。"""
    # `deepseek-v4.1-flash` 的变体 `deepseek-v4-1-flash` 不能命中 `deepseek-v4-*`
    assert model_allowed("deepseek-v4.1-flash", "deepseek-v4-*") is False
    assert model_allowed("deepseek-v4-1-flash", "deepseek-v4-*") is True
    # 同一白名单里精确模式仍按变体命中
    assert model_allowed("deepseek-v4.1-flash",
                         "deepseek-v4-*,deepseek-v4-flash") is False
    assert model_allowed("kimi-k3-1-pro", "kimi-k3.1-*") is False
    assert model_allowed("kimi-k3.1-pro", "kimi-k3.1-*") is True


def test_model_allowed_handles_provider_suffix_and_default_model():
    # @provider 后缀不参与匹配，但整体写法也允许被 glob 命中
    assert model_allowed("glm-5.2@trae", "glm-5.2") is True
    assert model_allowed("glm-5.2@trae", "glm-*") is True
    # 省略模型名（空 / auto）时用默认模型判定，不能借空名绕过
    assert model_allowed("", "glm-*", default_model="glm-5.2") is True
    assert model_allowed("auto", "glm-*", default_model="kimi-k3") is False
    # 无法判定模型名（默认模型也是空/auto）：白名单非空时 fail closed
    assert model_allowed("", "glm-*", default_model="") is False
    assert model_allowed("auto", "glm-*") is False

def test_model_allowed_strips_anthropic_synthetic_prefix():
    """`/anthropic/v1/models` 拿到的合成 id 回填 `/v1/messages` 不能被白名单判 400。"""
    assert model_allowed("anthropic/trae/glm-5.3", "glm-5.3") is True
    assert model_allowed("Anthropic/TRAE/GLM-5.3", "glm-*") is True
    # 白名单也可以直接按合成写法/渠道钉死写
    assert model_allowed("anthropic/trae/glm-5.3", "glm-5.3@trae") is True
    # 模型自身带斜杠（kilo 原代号）仍整串保留
    assert model_allowed("anthropic/kilo/dots-studio/dots-3-note-preview:free",
                         "dots-studio/dots-3-note-preview:free") is True
    # 不在白名单内仍旧拒绝（剥前缀不等于放行一切）
    assert model_allowed("anthropic/trae/glm-5.3", "kimi-k3") is False
    # 形状不全（缺模型段 / 缺渠道段）不剥，按原有扁平名逻辑走
    assert model_allowed("anthropic/trae", "anthropic/trae") is True
    assert model_allowed("anthropic//glm-5.3", "glm-5.3") is False


def test_repository_round_trips_policy_columns(keys):
    created = keys.create("alice", "laptop", provider_binding="trae",
                          allowed_ips="10.0.0.0/8",
                          allowed_models="glm-*", expires_at=4_100_000_000,
                          model_aliases="fast=glm-5.3")
    assert created["provider_binding"] == "trae"
    assert created["allowed_ips"] == "10.0.0.0/8"
    assert created["allowed_models"] == "glm-*"
    assert created["expires_at"] == 4_100_000_000
    assert created["model_aliases"] == "fast=glm-5.3"

    row = keys.authenticate(created["api_key"])
    assert row == {"id": created["id"], "username": "alice",
                   "provider_binding": "trae", "allowed_ips": "10.0.0.0/8",
                   "allowed_models": "glm-*", "expires_at": 4_100_000_000,
                   "quota": "", "model_aliases": "fast=glm-5.3"}
    listed = keys.list_for("alice")[0]
    assert listed["provider_binding"] == "trae"
    assert listed["allowed_ips"] == "10.0.0.0/8"
    assert listed["allowed_models"] == "glm-*"
    assert listed["expires_at"] == 4_100_000_000
    assert listed["model_aliases"] == "fast=glm-5.3"

def test_repository_defaults_to_unrestricted(keys):
    created = keys.create("alice")
    row = keys.authenticate(created["api_key"])
    assert row["provider_binding"] == "" and row["allowed_ips"] == ""
    assert row["allowed_models"] == "" and row["expires_at"] is None
    # 未配置 Key 级别名 = ''（解析时只剩全局别名一层，与改造前一致）
    assert row["model_aliases"] == ""
    # verify 仍是「只回用户名」的薄封装（旧调用方契约）
    assert keys.verify(created["api_key"]) == "alice"
    assert keys.authenticate("sk-nope") is None
    assert keys.verify("sk-nope") is None

def test_authenticate_throttles_last_used_writes(keys):
    """last_used_at 写库节流到分钟级：热路径不每请求写一次（LOW）。"""
    created = keys.create("alice", now=1_000_000)
    db = keys._db  # noqa: SLF001
    assert db.connect().execute(
        "SELECT last_used_at FROM api_keys WHERE id = ?",
        (created["id"],)).fetchone()["last_used_at"] is None

    def last_used() -> int | None:
        return db.connect().execute(
            "SELECT last_used_at FROM api_keys WHERE id = ?",
            (created["id"],)).fetchone()["last_used_at"]

    # 首次鉴权写入（旧值为 NULL）
    keys.authenticate(created["api_key"])
    first = last_used()
    assert first is not None
    # 窗口内再鉴权不写库（模拟时间未推进）
    assert keys.authenticate(created["api_key"]) is not None
    assert last_used() == first
    # 超过窗口（把旧值改成很早）→ 重新写入
    db.connect().execute("UPDATE api_keys SET last_used_at = 0 WHERE id = ?",
                         (created["id"],))
    db.connect().commit()
    keys.authenticate(created["api_key"])
    assert last_used() not in (0, None)

def test_create_key_rejects_unknown_binding(client):
    response = client.post("/api/api-keys", json={"name": "t", "provider_binding": "ghost"})
    assert response.status_code == 400
    assert "provider_binding" in response.json()["error"]["message"]

def test_create_key_rejects_bad_allowed_ips(client):
    response = client.post("/api/api-keys", json={"name": "t", "allowed_ips": "nope"})
    assert response.status_code == 400
    assert "非法 IP/CIDR" in response.json()["error"]["message"]

def test_create_key_normalizes_and_lists_policy(client):
    created = _create_key(client, provider_binding=" TRAE ", allowed_ips="10.0.0.1",
                          allowed_models=" glm-* , kimi-k3 ", expires_at=4102444800)
    assert created["provider_binding"] == "trae"
    assert created["allowed_ips"] == "10.0.0.1/32"
    assert created["allowed_models"] == "glm-*,kimi-k3"
    assert created["expires_at"] == 4102444800
    listed = client.get("/api/api-keys").json()["api_keys"][0]
    assert listed["provider_binding"] == "trae"
    assert listed["allowed_ips"] == "10.0.0.1/32"
    assert listed["allowed_models"] == "glm-*,kimi-k3"
    assert listed["expires_at"] == 4102444800


def test_parse_binding_accepts_multiple_and_dedupes():
    """多渠道绑定：去空白、小写化、按首次出现去重；全空等同自动。"""
    from src.api.admin_keys import _parse_binding

    assert _parse_binding(" trae , CODEBUDDY , trae ") == "trae,codebuddy"
    assert _parse_binding(" ,  , ") == ""


def test_create_key_accepts_multiple_binding(client):
    """创建时多选渠道 → 规范化为逗号列表并原样回显。"""
    created = _create_key(client, provider_binding=" TRAE , codebuddy ")
    assert created["provider_binding"] == "trae,codebuddy"
    listed = client.get("/api/api-keys").json()["api_keys"][0]
    assert listed["provider_binding"] == "trae,codebuddy"

def test_binding_rejects_too_many_entries(client):
    """条数超限（与模型白名单同一 MAX_MODEL_ENTRIES）→ 400 中文错误，不落库。"""
    from src.auth.access import MAX_MODEL_ENTRIES

    too_many = ",".join(["trae"] * (MAX_MODEL_ENTRIES + 1))
    response = client.post("/api/api-keys", json={"name": "t",
                                                  "provider_binding": too_many})
    assert response.status_code == 400
    assert "最多" in response.json()["error"]["message"]
    assert client.get("/api/api-keys").json()["api_keys"] == []
    created = _create_key(client, provider_binding="trae,codebuddy")
    response = client.put(f"/api/api-keys/{created['id']}",
                          json={"provider_binding": too_many})
    assert response.status_code == 400
    assert "最多" in response.json()["error"]["message"]
    listed = client.get("/api/api-keys").json()["api_keys"][0]
    assert listed["provider_binding"] == "trae,codebuddy"
    # 恰好上限且全重复：去重后通过（沿用既有去重语义）。
    assert _create_key(
        client, name="max",
        provider_binding=",".join(["trae"] * MAX_MODEL_ENTRIES)
    )["provider_binding"] == "trae"


def test_binding_rejects_too_long_entry(client):
    """单条长度超限（与模型白名单同一 MAX_MODEL_NAME_LENGTH）→ 400 中文错误。"""
    from src.auth.access import MAX_MODEL_NAME_LENGTH

    for payload in (
        {"provider_binding": "x" * (MAX_MODEL_NAME_LENGTH + 1)},
        {"provider_binding": f"trae,{'x' * (MAX_MODEL_NAME_LENGTH + 1)}"},
    ):
        response = client.post("/api/api-keys", json={"name": "t", **payload})
        assert response.status_code == 400
        assert "过长" in response.json()["error"]["message"]
    assert client.get("/api/api-keys").json()["api_keys"] == []


def test_create_key_rejects_bad_allowed_models(client):
    response = client.post("/api/api-keys", json={"name": "t",
                                                  "allowed_models": "x" * 200})
    assert response.status_code == 400
    assert "过长" in response.json()["error"]["message"]

def test_create_key_rejects_bad_expires_at(client):
    for bad in ("soon", 0, -5, True):
        response = client.post("/api/api-keys", json={"name": "t", "expires_at": bad})
        assert response.status_code == 400, bad
        assert "expires_at" in response.json()["error"]["message"]

def test_create_key_accepts_float_and_empty_expiry(client):
    created = _create_key(client, expires_at=4102444800.9)
    assert created["expires_at"] == 4102444800
    assert _create_key(client, name="forever", expires_at="")["expires_at"] is None

def test_model_allowlist_blocks_chat_and_responses(client):
    key = _create_key(client, allowed_models="glm-*")["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    chat = client.post("/v1/chat/completions", headers=headers,
                       json={"model": "kimi-k3", "messages": [{"role": "user",
                                                               "content": "hi"}]})
    assert chat.status_code == 400
    assert "not allowed" in chat.json()["error"]["message"]
    responses = client.post("/v1/responses", headers=headers,
                            json={"model": "kimi-k3", "input": "hi"})
    assert responses.status_code == 400
    assert "not allowed" in responses.json()["error"]["message"]

def test_user_model_policy_bounds_chat_and_model_list(client):
    """管理员按人设的白名单在 /v1 也生效：自签空白名单的 Key 不能越权。

    用户策略（users.allowed_models）此前只在 Playground 判；/v1 只看 Key 自己的
    白名单，于是用户删掉 Key 白名单即可绕开管理员设的范围。
    """
    services = client.app.state.services
    services.user_repo.set_policy("root", allowed_models="glm-*", quota="")
    key = _create_key(client)["api_key"]            # Key 自己不设白名单
    headers = {"Authorization": f"Bearer {key}"}

    chat = client.post("/v1/chat/completions", headers=headers,
                       json={"model": "kimi-k3", "messages": [{"role": "user",
                                                               "content": "hi"}]})
    assert chat.status_code == 400
    assert chat.json()["error"]["message"].endswith("not allowed for this user")

    # 列表同口径：不放行的模型不该出现在 /v1/models（否则「看得到用不了」）
    listed = client.get("/v1/models", headers=headers).json()["data"]
    assert all(item["id"].startswith("glm-") for item in listed)


def test_user_model_policy_absent_keeps_key_scope(client):
    """没有用户策略行时按不限制放行（脏数据不该把出口锁死）。"""
    key = _create_key(client, allowed_models="glm-*")["api_key"]
    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200


def test_expired_key_is_rejected(client):
    key = _create_key(client, expires_at=1)["api_key"]
    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 401
    # 统一鉴权失败文案（不泄露「Key 存在但已过期」这类可枚举信息）
    assert response.json()["error"]["code"] == "invalid_api_key"

def test_key_expired_helper_boundaries():
    from src.auth.api_key import key_expired

    assert key_expired(None) is False
    assert key_expired(0) is False
    assert key_expired(100, now=99) is False
    assert key_expired(100, now=100) is True      # 到期时刻本身算过期
    assert key_expired(100, now=101) is True
    # 不传 now 时用当前时间（取一个远过去的到期点必然过期）
    assert key_expired(1) is True

def test_allowed_ips_blocks_foreign_source(client):
    key = _create_key(client, allowed_ips="10.0.0.1/32")["api_key"]
    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "source ip not allowed for this api key"

def test_allowed_ips_allows_matching_source(client):
    # TestClient 的对端是 "testclient"（非 IP）→ 用不加限制的 Key 才通得过；
    # 这里用 127.0.0.1 走「白名单为空即放行」的另一支。
    key = _create_key(client, allowed_ips="")["api_key"]
    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200

def test_trust_proxy_honors_forwarded_for(tmp_path):
    """TRUST_PROXY 开启时按 XFF 末条判定；关闭时忽略该头。"""
    settings = _settings(tmp_path, TRUST_PROXY=True)
    app = build_app(settings)
    key = app.state.api_keys.create("root", allowed_ips="203.0.113.0/24")["api_key"]
    with TestClient(app) as http:
        ok = http.get("/v1/models", headers={
            "Authorization": f"Bearer {key}",
            "X-Forwarded-For": "1.2.3.4, 203.0.113.9"})
        assert ok.status_code == 200
        blocked = http.get("/v1/models", headers={
            "Authorization": f"Bearer {key}",
            "X-Forwarded-For": "1.2.3.4"})
        assert blocked.status_code == 403

def test_forwarded_for_ignored_without_trust_proxy(tmp_path):
    app = build_app(_settings(tmp_path, TRUST_PROXY=False))
    key = app.state.api_keys.create("root", allowed_ips="203.0.113.0/24")["api_key"]
    with TestClient(app) as http:
        # XFF 说自己在白名单内，但默认不采信 → 403
        response = http.get("/v1/models", headers={
            "Authorization": f"Bearer {key}",
            "X-Forwarded-For": "203.0.113.9"})
    assert response.status_code == 403

def test_build_app_rejects_enforced_empty_trusted_proxies(tmp_path):
    """REQUIRE_TRUSTED_PROXIES=true + TRUST_PROXY=true + 空名单 → 启动期硬拒。

    错误要在建库/起线程之前抛出（否则进程处于「库已建、服务没起来」的半状态）。
    """
    with pytest.raises(RuntimeError) as caught:
        build_app(_settings(tmp_path, TRUST_PROXY=True, REQUIRE_TRUSTED_PROXIES=True))
    assert "TRUSTED_PROXIES" in str(caught.value)
    assert "修正 .env 后重启" in str(caught.value)
    assert not (tmp_path / "coding2api.sqlite3").exists()

def test_build_app_tolerates_empty_trusted_proxies_by_default(tmp_path):
    """默认未强制：同样「可疑」的配置照常构建——升级不打断存量部署是硬要求。"""
    app = build_app(_settings(tmp_path, TRUST_PROXY=True))
    assert app.state.settings.require_trusted_proxies is False

async def test_binding_narrows_to_bound_provider(dual):
    """绑定 TRAE：只打 TRAE，即使 CB 排序更优。"""
    executor, cb, trae = _executor(dual, {"codebuddy": {"glm-5.2": "glm-5.2"},
                                          "trae": {"glm-5.2": "glm-5.2"}})
    result = await executor.complete(_chat(), username="u", provider_binding="trae")
    assert result["choices"][0]["message"]["content"] == "ok"
    assert (trae.calls, cb.calls) == (1, 0)

async def test_binding_rejects_model_owned_by_other_provider(dual):
    """模型目录证明该模型只属于 CB，但 Key 绑定 TRAE → 400，零上游调用。"""
    from src.compat.openai.request import InvalidRequest

    executor, cb, trae = _executor(dual, {"codebuddy": {"cb-only": "cb-only"}})
    with pytest.raises(InvalidRequest) as exc_info:
        await executor.complete(_chat("cb-only"), username="u", provider_binding="trae")
    assert "not available on provider 'trae'" in str(exc_info.value)
    assert (cb.calls, trae.calls) == (0, 0)

async def test_binding_conflicts_with_forced_provider(dual):
    """@codebuddy 与绑定 trae 冲突 → 400（明确意图冲突，不静默改道）。

    用 `preflight` 而非 `complete`：这是「请求本身不可能成功」的失败，
    与流式头发出前的校验走同一条路径。
    """
    from src.compat.openai.request import InvalidRequest

    executor, cb, trae = _executor(dual, {})
    with pytest.raises(InvalidRequest) as exc_info:
        executor.preflight(_chat("glm-5.2@codebuddy"), provider_binding="trae")
    assert "restricted to 'trae'" in str(exc_info.value)
    assert (cb.calls, trae.calls) == (0, 0)

async def test_binding_defers_when_catalog_not_ready(dual):
    """目录未就绪（空映射）→ 不做归属判断，按绑定渠道直接放行。"""
    executor, cb, trae = _executor(dual, {})
    result = await executor.complete(_chat("whatever"), username="u",
                                     provider_binding="codebuddy")
    assert result["choices"][0]["message"]["content"] == "ok"
    assert (cb.calls, trae.calls) == (1, 0)

async def test_binding_keeps_forced_target_when_consistent(dual):
    """@trae 与绑定 trae 一致 → 正常执行（forced 分支的放行支）。"""
    executor, cb, trae = _executor(dual, {})
    await executor.complete(_chat("glm-5.2@trae"), username="u", provider_binding="trae")
    assert (trae.calls, cb.calls) == (1, 0)


def test_binding_providers_splits_and_trims():
    """绑定文本 → 渠道元组：去空白、丢空段，空 = 无人。"""
    from src.engine.executor import binding_providers

    assert binding_providers(None) == ()
    assert binding_providers("") == ()
    assert binding_providers(" trae , ,codebuddy ") == ("trae", "codebuddy")


async def test_binding_blank_segments_are_automatic(dual):
    """只含分隔符/空白的绑定文本等同于「自动」，不做任何收窄。"""
    executor, cb, trae = _executor(dual, {})
    result = await executor.complete(_chat(), username="u", provider_binding=" ,  , ")
    assert result["choices"][0]["message"]["content"] == "ok"
    assert cb.calls + trae.calls == 1


async def test_binding_accepts_multiple_providers(dual):
    """同时放行两家渠道：模型在两家都登记，只在这两家候选里选号并成功。"""
    executor, cb, trae = _executor(dual, {"codebuddy": {"glm-5.2": "glm-5.2"},
                                          "trae": {"glm-5.2": "glm-5.2"}})
    result = await executor.complete(_chat(), username="u",
                                     provider_binding="trae,codebuddy")
    assert result["choices"][0]["message"]["content"] == "ok"
    # 只真正打了一次上游，没有跨渠道回退（绑定=钉死渠道，不参与兼容组）
    assert cb.calls + trae.calls == 1


async def test_binding_passes_through_when_catalog_lacks_model(dual):
    """目录非空但压根没这个模型（known 为空）→ 不判归属，按绑定渠道直接放行。"""
    executor, cb, trae = _executor(dual, {"codebuddy": {"cb-only": "cb-only"}})
    result = await executor.complete(_chat("glm-5.2"), username="u",
                                     provider_binding="trae")
    assert result["choices"][0]["message"]["content"] == "ok"
    assert (trae.calls, cb.calls) == (1, 0)


async def test_binding_multi_narrows_to_serving_subset(dual):
    """多选绑定含不服务该模型的渠道：收窄到「允许 ∩ 实际提供」，不误打另一家。"""
    executor, cb, trae = _executor(dual, {"codebuddy": {"cb-only": "cb-only"}})
    result = await executor.complete(_chat("cb-only"), username="u",
                                     provider_binding="trae,codebuddy")
    assert result["choices"][0]["message"]["content"] == "ok"
    assert (cb.calls, trae.calls) == (1, 0)


async def test_binding_multi_rejects_when_no_allowed_provider_serves(dual):
    """允许的渠道里没有一家服务该模型 → 400（而非落到 503）。"""
    from src.compat.openai.request import InvalidRequest

    executor, cb, trae = _executor(dual, {"codebuddy": {"cb-only": "cb-only"}})
    with pytest.raises(InvalidRequest) as exc_info:
        await executor.complete(_chat("cb-only"), username="u",
                                provider_binding="trae,qoder")
    assert "not available on provider 'trae,qoder'" in str(exc_info.value)
    assert (cb.calls, trae.calls) == (0, 0)


async def test_preflight_applies_binding(dual):
    """流式前置校验同样生效：不能等 200 响应头发出后才报 400。"""
    from src.compat.openai.request import InvalidRequest

    executor, _cb, _trae = _executor(dual, {"codebuddy": {"cb-only": "cb-only"}})
    with pytest.raises(InvalidRequest):
        executor.preflight(_chat("cb-only"), provider_binding="trae")

def test_http_binding_end_to_end(tmp_path):
    """走完整 HTTP：绑定 Key 请求属别家渠道的模型 → 400 且提示绑定渠道。"""
    app = build_app(_settings(tmp_path), providers={"trae": _Provider("trae")})
    key = app.state.api_keys.create("root", provider_binding="trae")["api_key"]
    # `@codebuddy` 与绑定 trae 冲突：不经模型目录即可判定
    with TestClient(app) as http:
        response = http.post("/v1/chat/completions",
                             headers={"Authorization": f"Bearer {key}"},
                             json={"model": "glm-5.2@codebuddy",
                                   "messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 400
    assert "restricted to 'trae'" in response.json()["error"]["message"]
    # 展示面：列表把策略一并下发
    listed = app.state.api_keys.list_for("root")[0]
    assert listed["provider_binding"] == "trae"

def test_http_binding_rejects_foreign_model_via_catalog(tmp_path):
    """目录证明模型归属别家渠道时 400，文案给出实际归属。

    走 `preflight`（同 HTTP 路径）而不是真发请求：请求一旦进入选号，目录
    （`model_aliases`）会被上游拉取结果覆写，这里要在快照前完成判定。
    """
    from src.compat.openai.request import InvalidRequest

    app = build_app(_settings(tmp_path), providers={"trae": _Provider("trae")})
    app.state.model_aliases["codebuddy"] = {"cb-only": "cb-only"}
    ex = app.state.executor
    with pytest.raises(InvalidRequest) as exc_info:
        ex.preflight(_chat("cb-only"), "trae")
    assert "not available on provider 'trae'" in str(exc_info.value)

def test_http_binding_stream_preflight(tmp_path):
    """流式：绑定冲突必须在 200 SSE 头之前以 400 拒绝。"""
    app = build_app(_settings(tmp_path), providers={"trae": _Provider("trae")})
    key = app.state.api_keys.create("root", provider_binding="trae")["api_key"]
    with TestClient(app) as http:
        response = http.post("/v1/chat/completions",
                             headers={"Authorization": f"Bearer {key}"},
                             json={"model": "glm-5.2@codebuddy", "stream": True,
                                   "messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 400
    assert "restricted to 'trae'" in response.json()["error"]["message"]


def test_client_ip_only_trusts_xff_from_trusted_proxy_peers():
    """配了受信反代名单后，只有名单内的对端才能让 XFF 生效。

    堵的是「反代旁还有一条直连路径」：那种部署下任何人自带
    `X-Forwarded-For: <白名单IP>` 就能冒充来源。
    """
    packet = "1.2.3.4, 10.0.0.9"
    # 对端命中名单 → 采信 XFF
    assert client_ip("127.0.0.1", packet, trust_proxy=True,
                     trusted_proxies="127.0.0.1/32") == "10.0.0.9"
    # 对端不在名单（直连攻击者）→ 忽略 XFF，用真实对端
    assert client_ip("203.0.113.7", packet, trust_proxy=True,
                     trusted_proxies="127.0.0.1/32") == "203.0.113.7"
    # 名单为空 = 旧行为（不限制）
    assert client_ip("203.0.113.7", packet, trust_proxy=True) == "10.0.0.9"
    # trust_proxy 关闭时名单无用武之地
    assert client_ip("127.0.0.1", packet, trust_proxy=False,
                     trusted_proxies="127.0.0.1/32") == "127.0.0.1"


def test_client_ip_trusted_proxies_fails_closed_on_bad_input():
    """名单写坏 / 对端为空 / 对端不是 IP → 一律不采信 XFF。"""
    packet = "1.2.3.4"
    assert client_ip("127.0.0.1", packet, trust_proxy=True,
                     trusted_proxies="garbage") == "127.0.0.1"
    assert client_ip("", packet, trust_proxy=True,
                     trusted_proxies="127.0.0.1/32") == ""
    assert client_ip("not-an-ip", packet, trust_proxy=True,
                     trusted_proxies="127.0.0.1/32") == "not-an-ip"


# ---------------------------------------------------------- 全站 IP 黑名单


def test_ip_blocked_empty_means_no_match():
    """黑名单空 = 一条都不命中（与白名单空 = 放行方向相反）。"""
    from src.auth.access import ip_blocked

    assert ip_blocked("10.0.0.1", "") is False
    assert ip_blocked("10.0.0.1", None) is False
    assert ip_blocked("10.0.0.1", "  ,  ") is False


def test_ip_blocked_matches_single_address_and_cidr():
    from src.auth.access import ip_blocked

    assert ip_blocked("1.2.3.4", "1.2.3.4") is True
    assert ip_blocked("1.2.3.5", "1.2.3.0/24") is True
    assert ip_blocked("1.2.4.5", "1.2.3.0/24") is False
    # IPv6 同族匹配；跨族不匹配（不抛错）
    assert ip_blocked("::1", "::1/128") is True
    assert ip_blocked("1.2.3.4", "::1/128") is False


def test_ip_blocked_fails_open_on_unknown_or_dirty_input():
    """黑名单是运营工具不是安全边界：拿不到地址 / 脏数据都不能挡全站。"""
    from src.auth.access import ip_blocked

    assert ip_blocked("", "10.0.0.0/8") is False
    assert ip_blocked("not-an-ip", "10.0.0.0/8") is False
    # 一条能解析 + 一条脏数据：脏的丢弃，好的照常生效
    assert ip_blocked("10.1.2.3", "10.0.0.0/8, garbage") is True


def test_normalize_blocked_ips_validates_and_dedupes():
    from src.auth.access import normalize_blocked_ips

    assert normalize_blocked_ips(" 1.2.3.4 , 1.2.3.0/24 ") == "1.2.3.4/32,1.2.3.0/24"
    # 完全相同的重复项只留一条
    assert normalize_blocked_ips("10.0.0.0/8,10.0.0.0/8") == "10.0.0.0/8"
    assert normalize_blocked_ips("") == ""
    assert normalize_blocked_ips(None) == ""


def test_normalize_blocked_ips_rejects_bad_and_oversized():
    import pytest

    from src.auth.access import MAX_IP_ENTRIES, normalize_blocked_ips

    with pytest.raises(ValueError, match="非法 IP/CIDR"):
        normalize_blocked_ips("10.0.0.0/8, nope")
    with pytest.raises(ValueError, match="最多"):
        normalize_blocked_ips(",".join(f"10.0.0.{i}" for i in range(MAX_IP_ENTRIES + 1)))
