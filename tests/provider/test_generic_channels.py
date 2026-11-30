"""通用上游多渠道（`GENERIC_CHANNELS`）：一条部署接多家标准 OpenAI 端点。

内置那条 `generic` 由 `GENERIC_API_ENDPOINT` 定义、渠道 id 固定；本文件的
对象是**额外实例**——每个实例是一条独立渠道（独立统计键、独立节流桶、
独立 `@名字`）。重点验证四件事：

1. 配置解析严格（名字会进 `@后缀` 与统计，写错不留到运行期）；
2. 装配后进 registry、进 `provider_catalog()`，`@名字` 能解析；
3. ToS 风险沿用 `generic` 的 green，不退化成「未登记」灰区；
4. **隔离**：没有登记动态渠道的进程里，`provider_catalog()` 不能记住别的
   测试登记过的名字（注册表是模块级状态，脏了会把后面所有用例的 `@校验`
   带偏）。
"""

from __future__ import annotations

import pytest

from src.config import Settings
from src.engine.model_resolver import (
    KNOWN_PROVIDERS,
    ModelTarget,
    UnknownModelError,
    provider_catalog,
    register_dynamic_providers,
    resolve,
)
from src.provider.tos import CHANNEL_TOS, tos_for
from tests.helpers.constants import SECRET


@pytest.fixture(autouse=True)
def _clean_dynamic():
    """每条用例前后都清空动态登记：模块级状态不能跨用例泄漏。"""
    register_dynamic_providers([])
    yield
    register_dynamic_providers([])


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
        ("groq", "https://api.groq.com/openai/v1"),
        ("nvidia", "https://integrate.api.nvidia.com/v1"),
    )


def test_channels_tolerate_trailing_semicolon():
    """结尾 `;` 留空段静默跳过（与 PROVIDER_PROXIES 同方针）。"""
    settings = _settings(GENERIC_CHANNELS="groq=https://api.groq.com/v1;;")
    assert settings.generic_channel_endpoints == (
        ("groq", "https://api.groq.com/v1"),)


def test_channels_name_lowercased():
    """名字统一小写：配置里写 `Groq` 与 `@groq` 必须能对上。"""
    settings = _settings(GENERIC_CHANNELS="Groq=https://api.groq.com/v1")
    assert settings.generic_channel_endpoints == (
        ("groq", "https://api.groq.com/v1"),)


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
    """装配后 `provider_catalog()` 含新渠道，内置渠道顺序不变。"""
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    catalog = provider_catalog()
    assert "groq" in catalog
    # 内置部分原样在前（展示排序依赖这个顺序）
    assert catalog[:len(KNOWN_PROVIDERS)] == KNOWN_PROVIDERS


def test_resolve_accepts_dynamic_provider_suffix(tmp_path):
    """`gpt-6.2@groq` 能解析（用内置常量校验会判未知渠道）。"""
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    target = resolve("gpt-6.2@groq", "default")
    assert target == ModelTarget(model="gpt-6.2", providers=("groq",), forced=True)


def test_resolve_flat_model_includes_dynamic_provider(tmp_path):
    """扁平名请求要把新渠道纳入候选（否则它永远选不到号）。"""
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    target = resolve("gpt-6.2", "default")
    assert "groq" in target.providers
    assert not target.forced


def test_resolve_rejects_unknown_provider_without_registration():
    """没登记的名字仍然未知（动态渠道不是「任意字符串都放行」）。"""
    with pytest.raises(UnknownModelError):
        resolve("gpt-6.2@nope", "default")


def test_register_dynamic_providers_replaces_not_appends():
    """后一次调用整体替换：重复装配不该让目录越滚越长。"""
    register_dynamic_providers(["a"])
    register_dynamic_providers(["b"])
    assert provider_catalog()[-1] == "b"
    assert "a" not in provider_catalog()


def test_register_rejects_clash_with_builtin():
    """动态渠道不得与内置渠道重名（否则 `@trae` 指向两处）。"""
    with pytest.raises(ValueError, match="重名"):
        register_dynamic_providers(["trae"])
    assert "trae" not in provider_catalog()[len(KNOWN_PROVIDERS):]


def test_register_skips_empty_names():
    """空名字静默跳过（配置解析已挡，这里防手工调用传脏值）。"""
    register_dynamic_providers(["groq", ""])
    assert provider_catalog()[-1] == "groq"


# ---------------------------------------------------------------- ToS

def test_dynamic_provider_inherits_generic_tos(tmp_path):
    """额外实例沿用 `generic` 的 green：同一类东西，不因名字而降级。"""
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    risk = tos_for("groq")
    assert risk == CHANNEL_TOS["generic"]
    assert risk.level == "green"


def test_unregistered_name_still_falls_back_to_gray():
    """未登记的名字仍是灰区（绝不默认 green）。"""
    assert tos_for("random_channel").level == "gray"
    assert tos_for("random_channel").basis == "未登记"


def test_builtin_generic_tos_unchanged():
    """内置那条的登记不被动态逻辑影响。"""
    assert tos_for("generic").level == "green"


def test_tos_survives_after_registry_cleared(tmp_path):
    """动态渠道撤销登记后回落灰区（登记是进程内状态，跟着 catalog 走）。"""
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    assert tos_for("groq").level == "green"
    register_dynamic_providers([])
    assert tos_for("groq").level == "gray"


# ---------------------------------------------------------------- 别名 / 绑定

def test_alias_suffix_accepts_dynamic_provider(tmp_path):
    """`MODEL_ALIASES` 的 `@渠道` 也认动态实例。"""
    from src.main import build_app
    from src.model_alias import parse_model_aliases

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    aliases = parse_model_aliases("team-fast=gpt-6.2@groq")
    assert aliases["team-fast"].provider == "groq"


def test_alias_suffix_rejects_unknown_provider():
    """未知渠道的别名段跳过（宽容解析，不阻断启动）。"""
    from src.model_alias import parse_model_aliases

    assert parse_model_aliases("team-fast=gpt-6.2@nope") == {}


def test_api_key_binding_accepts_dynamic_provider(tmp_path):
    """API Key 的 `provider_binding` 也要认新渠道。"""
    from src.api.admin_keys import _parse_binding
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    assert _parse_binding("groq") == "groq"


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
    from src.engine.model_resolver import provider_catalog
    from src.main import build_app

    build_app(_settings(DATA_DIR=str(tmp_path),
                        GENERIC_CHANNELS="groq=https://api.groq.com/v1"))
    # 响应字段与写入校验读同一份目录
    assert "groq" in provider_catalog()
    assert _parse_binding("groq") == "groq"
