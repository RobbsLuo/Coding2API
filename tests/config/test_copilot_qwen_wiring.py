"""Copilot / Qwen Code 接线：Settings、白名单、热更节流、注册表、ToS、登录轨。

两个渠道同批落地，接线点逐条对齐（漏一处就是「渠道存在但选不到」）。
"""

from __future__ import annotations

import httpx

from src.config import (
    validate_copilot_endpoint_allowed,
    validate_qwen_code_endpoint_allowed,
)
from src.engine.model_resolver import KNOWN_PROVIDERS, ProviderCatalog
from src.provider.copilot import CopilotProvider
from src.provider.copilot.client import CopilotClient
from src.provider.copilot.oauth import CopilotOAuth
from src.provider.login_identity import (
    copilot_login_identities,
    copilot_login_identity,
    qwen_code_login_identities,
    qwen_code_login_identity,
)
from src.provider.qwen_code import QwenCodeProvider
from src.provider.qwen_code.client import QwenClient
from src.provider.qwen_code.oauth import QwenCodeOAuth
from src.provider.tos import tos_for
from src.runtime_settings import HOT_BY_KEY, RuntimeSettings
from tests.helpers.auth import settings_with as _settings
from tests.helpers.stores import MemoryStore as _MemoryStore


def test_endpoint_defaults_and_allowed_parsing():
    settings = _settings()
    assert settings.copilot_api_endpoint == "https://api.githubcopilot.com"
    assert settings.copilot_github_endpoint == "https://api.github.com"
    assert settings.copilot_allowed == ("https://api.githubcopilot.com",
                                       "https://api.github.com")
    assert settings.qwen_code_api_endpoint == (
        "https://api.qwen.ai/compatible-mode/v1")
    assert settings.qwen_code_allowed == (
        "https://api.qwen.ai/compatible-mode/v1",)
    blank = _settings(copilot_allowed_endpoints=" https://a.example.com/ , , ",
                      qwen_code_allowed_endpoints=" https://b.example.com/ ")
    assert blank.copilot_allowed == ("https://a.example.com",)
    assert blank.qwen_code_allowed == ("https://b.example.com",)


def test_endpoint_whitelists_reject_foreign_hosts():
    settings = _settings()
    assert validate_copilot_endpoint_allowed("https://api.github.com/", settings)
    assert not validate_copilot_endpoint_allowed("https://evil.example.com", settings)
    assert validate_qwen_code_endpoint_allowed(
        "https://api.qwen.ai/compatible-mode/v1", settings)
    assert not validate_qwen_code_endpoint_allowed("https://evil.example.com", settings)


def test_chat_min_intervals_are_hot():
    for key in ("copilot_chat_min_interval", "qwen_code_chat_min_interval"):
        assert key in HOT_BY_KEY
    runtime = RuntimeSettings(_settings(), _MemoryStore())
    assert runtime.copilot_chat_min_interval == 0
    assert runtime.qwen_code_chat_min_interval == 0
    runtime.set("copilot_chat_min_interval", 3)
    runtime.set("qwen_code_chat_min_interval", 4)
    assert runtime.copilot_chat_min_interval == 3
    assert runtime.qwen_code_chat_min_interval == 4


def test_registered_in_known_providers_and_tos():
    assert "copilot" in KNOWN_PROVIDERS
    assert "qwen_code" in KNOWN_PROVIDERS
    # 默认渠道目录里就能选中（`@copilot` 后缀可解析）
    catalog = ProviderCatalog()
    assert "copilot" in catalog and "qwen_code" in catalog
    # ToS 灰区登记（PROPOSAL §8.2 的高/中风险）
    assert tos_for("copilot").level == "gray"
    assert tos_for("qwen_code").level == "gray"
    assert "转售" in tos_for("copilot").reason


def test_login_identity_prefers_account_and_hashes_token():
    assert copilot_login_identity({"github_token": "gho", "username": "octocat"}) == (
        "octocat")
    hashed = copilot_login_identity({"github_token": "gho"})
    assert hashed.startswith("gh-") and "gho" not in hashed
    assert copilot_login_identities({"github_token": "gho", "username": "octocat"}) == {
        "octocat", hashed}
    assert copilot_login_identity({}) == ""
    assert copilot_login_identities({}) == frozenset()

    assert qwen_code_login_identity({"access_token": "at", "account": "a@b.c"}) == "a@b.c"
    qwen_hash = qwen_code_login_identity({"access_token": "at"})
    assert qwen_hash.startswith("qw-") and "at" not in qwen_hash
    assert qwen_code_login_identities({"access_token": "at", "account": "a@b.c"}) == {
        "a@b.c", qwen_hash}
    assert qwen_code_login_identity({}) == ""
    assert qwen_code_login_identities({}) == frozenset()


def test_provider_facades_are_registered_in_default_registry():
    """默认装配（生产路径）里两条渠道都能被选到，且 id 与 KNOWN_PROVIDERS 一致。"""
    from src.main import _copilot_endpoints, _qwen_code_endpoint

    settings = _settings()
    assert _copilot_endpoints(settings) == ("https://api.githubcopilot.com",
                                            "https://api.github.com")
    assert _qwen_code_endpoint(settings) == (
        "https://api.qwen.ai/compatible-mode/v1")
    assert CopilotProvider().id == "copilot"
    assert QwenCodeProvider().id == "qwen_code"


def test_upstream_auth_registers_poll_tracks():
    from src.main import _upstream_auth

    registry = {
        "copilot": CopilotProvider(client=CopilotClient(host="https://copilot.test",
                                                       github_host="https://gh.test")),
        "qwen_code": QwenCodeProvider(client=QwenClient(host="https://qwen.test")),
    }
    flows = _upstream_auth(registry, _settings())
    assert isinstance(flows["copilot"], CopilotOAuth)
    assert isinstance(flows["qwen_code"], QwenCodeOAuth)
    # Copilot 登录轨复用 provider 的客户端换短期 token（同一份连接池与代理）
    assert flows["copilot"]._tokens is registry["copilot"].client
    assert flows["qwen_code"].host == "https://auth.qwen.ai"


def test_upstream_auth_uses_configured_client_id():
    from src.main import _upstream_auth

    registry = {"copilot": CopilotProvider(client=CopilotClient())}
    flows = _upstream_auth(registry, _settings(copilot_github_client_id="Iv1.custom"))
    assert flows["copilot"].client_id == "Iv1.custom"
    # 未配置（空串）回落官方默认值
    flows = _upstream_auth(registry, _settings(copilot_github_client_id=""))
    assert flows["copilot"].client_id.startswith("Iv1.")


def test_registry_entry_instantiates_with_settings_endpoints():
    """装配期不得因为端点解析抛错（白名单默认值必须自洽）。"""
    from src.main import _copilot_endpoints, _qwen_code_endpoint

    settings = _settings()
    host, github = _copilot_endpoints(settings)
    client = CopilotClient(host=host, github_host=github)
    assert client.host == host and client.github_host == github
    assert QwenClient(host=_qwen_code_endpoint(settings)).host == (
        "https://api.qwen.ai/compatible-mode/v1")


async def test_copilot_oauth_closure_releases_pools():
    """登录轨的 aclose 同时释放自己的连接池与被复用的 token 客户端。"""
    oauth = CopilotOAuth(client=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)), timeout=None))
    await oauth.aclose()
    assert oauth._client.is_closed
