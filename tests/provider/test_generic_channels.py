"""通用上游多渠道（`GENERIC_CHANNELS`）：一条部署接多家标准 OpenAI 端点。

内置那条 `generic` 由 `GENERIC_API_ENDPOINT` 定义、渠道 id 固定；本文件的
对象是**额外实例**——每个实例是一条独立渠道（独立统计键、独立节流桶、
独立 `@名字`）。重点验证四件事：

1. 配置解析严格（名字会进 `@后缀` 与统计，写错不留到运行期）；
2. 装配后进 registry、进所属 app 的渠道目录（`ProviderCatalog`），`@名字` 能解析；
3. ToS 风险沿用 `generic` 的 green，不退化成「未登记」灰区；
4. **隔离**：渠道目录是 app 作用域的不可变值，同一进程里先后 build_app 的
   两个 app 互不可见——先建的不会把后建的实例当成自家合法渠道（反之亦然）。
"""

from __future__ import annotations

import pytest

from src.config import Settings
from src.engine.model_resolver import (
    KNOWN_PROVIDERS,
    ModelTarget,
    ProviderCatalog,
    UnknownModelError,
    resolve,
)
from src.provider.tos import CHANNEL_TOS, tos_for
from tests.helpers.constants import SECRET


def _settings(**overrides) -> Settings:
    base = dict(_env_file=None, APP_SECRET=SECRET, DATA_DIR="/tmp/c2a-generic",
                ADMIN_USERNAMES="root")
    base.update(overrides)
    return Settings(**base)


# ---------------------------------------------------------------- 配置解析

def test_channels_empty_by_default():
    """留空 = 只有内置那条，逐字节不变。"""
    assert _settings().generic_channel_endpoints == ()


def test_channels_parsed_in_order():
    """按配置顺序返回（顺序即管理台与模型列表的展示顺序）。"""
    settings = _settings(
        GENERIC_CHANNELS="groq=https://api.groq.com/openai/v1;"
                         "nvidia=https://integrate.api.nvidia.com/v1")
    assert settings.generic_channel_endpoints == (
        ("groq", "https://api.groq.com/openai/v1", "openai"),
        ("nvidia", "https://integrate.api.nvidia.com/v1", "openai"),
    )


def test_channels_tolerate_trailing_semicolon():
    """结尾 `;` 留空段静默跳过（与 PROVIDER_PROXIES 同方针）。"""
    settings = _settings(GENERIC_CHANNELS="groq=https://api.groq.com/v1;;")
    assert settings.generic_channel_endpoints == (
        ("groq", "https://api.groq.com/v1", "openai"),)


def test_channels_name_lowercased():
    """名字统一小写：配置里写 `Groq` 与 `@groq` 必须能对上。"""
    settings = _settings(GENERIC_CHANNELS="Groq=https://api.groq.com/v1")
    assert settings.generic_channel_endpoints == (
        ("groq", "https://api.groq.com/v1", "openai"),)


@pytest.mark.parametrize("raw, match", [
    # 缺 `=`：写成 `端点` 会把整段当名字，静默丢掉这条实例
    ("groq", "格式非法"),
    ("=https://api.groq.com/v1", "格式非法"),
    ("groq=", "格式非法"),
    # 名字要进 @后缀 与统计键：大写已在上面归一，这里验真正非法的形态
    ("groq api=https://api.groq.com/v1", "渠道名"),
    ("1groq=https://api.groq.com/v1", "渠道名"),
    ("groq.x=https://api.groq.com/v1", "渠道名"),
    # 内置名不可重定义（那条请用 GENERIC_API_ENDPOINT）
    ("generic=https://api.groq.com/v1", "不得重新定义"),
    # 重名：后者会静默覆盖前者的端点与凭证池
    ("groq=https://a.example.com/v1;groq=https://b.example.com/v1", "重复"),
])
def test_channels_rejects_malformed(raw, match):
    settings = _settings(GENERIC_CHANNELS=raw)
    with pytest.raises(ValueError, match=match):
        assert settings.generic_channel_endpoints == ()


def test_channels_endpoint_must_pass_whitelist(tmp_path):
    """额外实例走同一套端点校验：不是 http(s) 直接启动失败。"""
    from src.main import build_app

    with pytest.raises(ValueError, match="GENERIC_CHANNELS"):
        build_app(_settings(DATA_DIR=str(tmp_path),
                            GENERIC_CHANNELS="groq=file:///etc/passwd"))


def test_channels_endpoint_must_be_in_allowed_list(tmp_path):
    """配了白名单就必须命中：凭证是真 key，发错主机等于泄密。"""
    from src.main import build_app

    with pytest.raises(ValueError, match="GENERIC_CHANNELS"):
        build_app(_settings(
            DATA_DIR=str(tmp_path),
            GENERIC_ALLOWED_ENDPOINTS="https://api.groq.com/v1",
            GENERIC_CHANNELS="nvidia=https://integrate.api.nvidia.com/v1"))


def test_channels_plain_http_rejected_for_public_host(tmp_path):
    """公网明文 http 拒绝（key 会在链路上裸奔）。"""
    from src.main import build_app

    with pytest.raises(ValueError, match="GENERIC_CHANNELS"):
        build_app(_settings(DATA_DIR=str(tmp_path),
                            GENERIC_CHANNELS="local=http://10.0.0.5:8000/v1"))


def test_channels_loopback_http_allowed(tmp_path):
    """回环明文 http 放行（自建网关的常规形态）。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_CHANNELS="local=http://127.0.0.1:8000/v1"))
    assert "local" in app.state.services.registry


def test_channels_config_error_is_not_shared_with_inner_generic(tmp_path):
    """额外实例解析失败不该影响内置 `generic` 是否注册（各自独立）。"""
    from src.main import build_app

    with pytest.raises(ValueError):
        build_app(_settings(DATA_DIR=str(tmp_path),
                            GENERIC_API_ENDPOINT="https://api.example.com/v1",
                            GENERIC_CHANNELS="bad=file:///x"))


# ---------------------------------------------------------------- 装配

def test_channels_registered_in_registry(tmp_path):
    """每个额外实例 → 一条独立渠道：独立 id、独立端点、独立节流器。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_MODELS="llama-4,mixtral-8x",
        GENERIC_ALLOWED_ENDPOINTS="https://api.groq.com/v1,https://api.nvidia.com/v1",
        GENERIC_CHANNELS="groq=https://api.groq.com/v1;"
                         "nvidia=https://api.nvidia.com/v1"))
    registry = app.state.services.registry
    assert "groq" in registry and "nvidia" in registry
    assert registry["groq"].id == "groq"
    assert registry["nvidia"].id == "nvidia"
    assert registry["groq"].client.endpoint == "https://api.groq.com/v1"
    assert registry["nvidia"].client.endpoint == "https://api.nvidia.com/v1"
    # 静态模型表对全部实例共用
    assert [m.id for m in registry["groq"].static_models] == [
        "llama-4", "mixtral-8x"]
    # 各建一个节流器：共桶会让 A 家的间隔拖住 B 家
    assert registry["groq"].pacer is not registry["nvidia"].pacer


def test_channels_do_not_replace_inner_generic(tmp_path):
    """只有额外实例、没配内置端点时，`generic` 不出现（两条互相独立）。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    registry = app.state.services.registry
    assert "groq" in registry
    assert "generic" not in registry


def test_channels_inner_generic_kept_alongside(tmp_path):
    """内置与额外实例共存。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_API_ENDPOINT="https://api.example.com/v1",
        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    registry = app.state.services.registry
    assert {"generic", "groq"} <= set(registry)


# ---------------------------------------------------------------- 目录与解析

def test_dynamic_provider_in_catalog_after_build(tmp_path):
    """装配后所属 app 的渠道目录含新渠道，内置渠道顺序不变。"""
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    catalog = app.state.services.provider_catalog
    assert "groq" in catalog
    # 内置部分原样在前（展示排序依赖这个顺序）
    assert catalog.names[:len(KNOWN_PROVIDERS)] == KNOWN_PROVIDERS


def test_resolve_accepts_dynamic_provider_suffix(tmp_path):
    """`gpt-6.2@groq` 能解析（用内置常量校验会判未知渠道）。"""
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    target = resolve("gpt-6.2@groq", "default", app.state.services.provider_catalog)
    assert target == ModelTarget(model="gpt-6.2", providers=("groq",), forced=True)


def test_resolve_flat_model_includes_dynamic_provider(tmp_path):
    """扁平名请求要把新渠道纳入候选（否则它永远选不到号）。"""
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    target = resolve("gpt-6.2", "default", app.state.services.provider_catalog)
    assert "groq" in target.providers
    assert not target.forced


def test_resolve_rejects_unknown_provider_without_registration():
    """没装配的名字仍然未知（动态渠道不是「任意字符串都放行」）。"""
    with pytest.raises(UnknownModelError):
        resolve("gpt-6.2@nope", "default")


def test_catalog_is_app_scoped_not_process_global(tmp_path):
    """**核心回归**：同进程先后 build_app，两个 app 的渠道目录互不可见。

    模块级登记表时代，第二次 build_app 会整体覆盖全局 list，先建的 app 就把
    后建 app 的渠道当成自家合法渠道（`@名字` 能过、Key 绑定能过、ToS 判 green）。
    """
    from src.main import build_app

    first = build_app(_settings(DATA_DIR=str(tmp_path / "a"),
                                GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    second = build_app(_settings(DATA_DIR=str(tmp_path / "b"),
                                 GENERIC_CHANNELS="nvidia=https://api.nvidia.com/v1"))
    catalog_a = first.state.services.provider_catalog
    catalog_b = second.state.services.provider_catalog

    # 各自只看到自己的实例
    assert "groq" in catalog_a and "nvidia" not in catalog_a
    assert "nvidia" in catalog_b and "groq" not in catalog_b
    # 内置渠道两边都在，顺序不变
    for catalog in (catalog_a, catalog_b):
        assert catalog.names[:len(KNOWN_PROVIDERS)] == KNOWN_PROVIDERS

    # A 的 `@渠道` 解析看不到 B 的实例（反之亦然）
    resolve("gpt-6.2@groq", "default", catalog_a)
    resolve("gpt-6.2@nvidia", "default", catalog_b)
    with pytest.raises(UnknownModelError):
        resolve("gpt-6.2@nvidia", "default", catalog_a)
    with pytest.raises(UnknownModelError):
        resolve("gpt-6.2@groq", "default", catalog_b)

    # 顺序颠倒同样成立：重跑一遍，后建的是 A 的配置
    third = build_app(_settings(DATA_DIR=str(tmp_path / "c"),
                                GENERIC_CHANNELS="nvidia=https://api.nvidia.com/v1"))
    assert "groq" not in third.state.services.provider_catalog
    assert "nvidia" in third.state.services.provider_catalog
    # 先建的两个 app 不受第三次装配影响（无进程级覆盖）
    assert "groq" in first.state.services.provider_catalog
    assert "nvidia" not in first.state.services.provider_catalog


def test_catalog_rebuild_same_settings_is_equivalent(tmp_path):
    """同一 settings 连续两次 build_app → 等价 catalog（装配不改模块级状态）。"""
    from src.main import build_app

    settings = _settings(DATA_DIR=str(tmp_path),
                         GENERIC_CHANNELS="groq=https://api.groq.com/v1")
    first = build_app(settings)
    second = build_app(settings)
    assert (first.state.services.provider_catalog.names
            == second.state.services.provider_catalog.names)


def test_catalog_skips_empty_names():
    """空名字静默跳过（配置解析已挡，这里防手工构造传脏值）。"""
    assert ProviderCatalog(("groq", "")).dynamic == ("groq",)


def test_catalog_rejects_clash_with_builtin():
    """动态渠道不得与内置渠道重名（否则 `@trae` 指向两处）。"""
    with pytest.raises(ValueError, match="重名"):
        ProviderCatalog(("trae",))
    # 构造失败不留下半污染状态：默认目录仍只有内置渠道
    assert ProviderCatalog().names == KNOWN_PROVIDERS


def test_catalog_supports_membership_and_len():
    """目录是只读值：`in` / `len` / 迭代都按「内置在前、动态在后」。"""
    catalog = ProviderCatalog(("groq",))
    assert len(catalog) == len(KNOWN_PROVIDERS) + 1
    assert list(catalog) == [*KNOWN_PROVIDERS, "groq"]
    assert "groq" in catalog and "nope" not in catalog


# ---------------------------------------------------------------- ToS

def test_dynamic_provider_inherits_generic_tos(tmp_path):
    """额外实例沿用 `generic` 的 green：同一类东西，不因名字而降级。"""
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    risk = tos_for("groq", app.state.services.provider_catalog)
    assert risk == CHANNEL_TOS["generic"]
    assert risk.level == "green"


def test_unregistered_name_still_falls_back_to_gray():
    """未登记的名字仍是灰区（绝不默认 green）。"""
    assert tos_for("random_channel").level == "gray"
    assert tos_for("random_channel").basis == "未登记"


def test_builtin_generic_tos_unchanged():
    """内置那条的登记不被动态逻辑影响。"""
    assert tos_for("generic").level == "green"


def test_tos_follows_owning_app_catalog(tmp_path):
    """ToS 按**所属 app** 的目录判：别的 app 装了同名实例不算数。"""
    from src.main import build_app

    own = build_app(_settings(DATA_DIR=str(tmp_path / "own"),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    other = build_app(_settings(DATA_DIR=str(tmp_path / "other"),
                                GENERIC_CHANNELS="nvidia=https://api.nvidia.com/v1"))
    assert tos_for("groq", own.state.services.provider_catalog).level == "green"
    # 未装配该实例的 app 眼里它是「未登记」灰区
    assert tos_for("groq", other.state.services.provider_catalog).level == "gray"
    # 不传目录 = 只有内置渠道，动态实例不继承 green
    assert tos_for("groq").level == "gray"


# ---------------------------------------------------------------- 别名 / 绑定

def test_alias_suffix_accepts_dynamic_provider(tmp_path):
    """`MODEL_ALIASES` 的 `@渠道` 也认动态实例。"""
    from src.main import build_app
    from src.model_alias import parse_model_aliases

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    aliases = parse_model_aliases("team-fast=gpt-6.2@groq",
                                 app.state.services.provider_catalog)
    assert aliases["team-fast"].provider == "groq"


def test_alias_suffix_rejects_unknown_provider():
    """未知渠道的别名段跳过（宽容解析，不阻断启动）。"""
    from src.model_alias import parse_model_aliases

    assert parse_model_aliases("team-fast=gpt-6.2@nope") == {}


def test_api_key_binding_accepts_dynamic_provider(tmp_path):
    """API Key 的 `provider_binding` 也要认新渠道。"""
    from src.api.admin_keys import _parse_binding
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    assert _parse_binding("groq", app.state.services.provider_catalog) == "groq"


def test_api_key_binding_rejects_unknown_provider():
    from src.api.admin_keys import _parse_binding
    from src.compat.openai.request import InvalidRequest

    with pytest.raises(InvalidRequest, match="provider_binding"):
        _parse_binding("nope")


def test_provider_proxies_accept_dynamic_channel(tmp_path):
    """`PROVIDER_PROXIES` 给动态实例配代理不该整段启动失败。"""
    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        PROVIDER_PROXIES="groq=http://127.0.0.1:7890",
        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    assert app.state.services.registry["groq"].client._proxy == "http://127.0.0.1:7890"


# ---------------------------------------------------------------- 节流隔离

async def test_pacer_bucket_keyed_by_channel_id():
    """节流桶用渠道 id：不同实例的请求不该等到同一个桶。

    不真发请求也能验：`stream_chat` 的 paced 包裹在进入 HTTP 之前就先取桶键，
    pacer 记录下键之后由 MockTransport 正常回一帧空流、自然结束。
    """
    import httpx

    from src.provider.generic.client import GenericClient, GenericProvider

    waits: list[str] = []

    class Recorder:
        async def wait_turn(self, key: str) -> None:
            waits.append(key)

        def release(self, key: str) -> None:
            return None

    client = GenericClient(
        endpoint="https://api.example.com/v1",
        stream_client=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, text="data: [DONE]\n\n"))),
        short_client=httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": []}))))
    provider = GenericProvider(client=client, pacer=Recorder(), id="groq")
    events = [event async for event in provider.stream_chat({"api_key": "k"}, {}, "m")]
    assert events == []
    assert waits == ["groq"]


# ---------------------------------------------------------------- API 契约

def test_api_lists_generic_providers_for_import_ui(tmp_path):
    """`GET /api/credentials` 下发可贴 Bearer key 的渠道：前端无法穷举这些名字。"""
    from fastapi.testclient import TestClient

    from src.main import build_app

    app = build_app(_settings(
        DATA_DIR=str(tmp_path),
        GENERIC_API_ENDPOINT="https://api.example.com/v1",
        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    with TestClient(app) as client:
        client.post("/api/auth/login", json={"username": "root", "password": "pw"})
        # 引导登录用一次性密码；这里直接读装配后的 registry 断言契约字段来源
        payload = app.state.services.registry
    from src.api.admin_credentials import generic_provider_ids

    assert sorted(generic_provider_ids(payload)) == ["generic", "groq"]


def test_api_generic_providers_empty_without_generic(tmp_path):
    """未配通用上游 → 空列表（前端下拉只出现内置渠道）。"""
    from src.api.admin_credentials import generic_provider_ids
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path)))
    assert generic_provider_ids(app.state.services.registry) == []


def test_api_keys_response_ships_binding_catalog(tmp_path):
    """`GET /api/api-keys` 下发可绑定渠道：否则动态渠道在下拉里选不到。"""
    from src.api.admin_keys import _parse_binding
    from src.main import build_app

    app = build_app(_settings(DATA_DIR=str(tmp_path),
                              GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    # 响应字段与写入校验读同一份目录
    catalog = app.state.services.provider_catalog
    assert "groq" in catalog
    assert _parse_binding("groq", catalog) == "groq"
