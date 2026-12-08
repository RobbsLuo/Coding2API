"""MiniMax Code 接线：Settings 字段、模型表解析、端点/区域校验、登录身份与注册表。

与「M Plan 订阅 Key」（走 `GENERIC_CHANNELS` 的公开端点）是两条通道，这里的
断言只覆盖本渠道（桌面端 OAuth 档）的接线。
"""

from __future__ import annotations

import pytest

from src.config import (
    _int_or_zero,
    validate_minimax_code_endpoint_allowed,
)
from src.engine.model_resolver import KNOWN_PROVIDERS
from src.provider.login_identity import (
    minimax_code_login_identities,
    minimax_code_login_identity,
)
from src.provider.tos import tos_for
from src.runtime_settings import HOT_BY_KEY, RuntimeSettings
from tests.helpers.auth import settings_with as _settings
from tests.helpers.stores import MemoryStore as _MemoryStore

# --------------------------------------------------------------- Settings 字段


def test_defaults_and_allowed_parsing():
    settings = _settings()
    assert settings.minimax_code_api_endpoint == "https://agent.minimax.cn"
    assert settings.minimax_code_oauth_endpoint == "https://account.minimax.cn"
    assert settings.minimax_code_region == "cn"
    assert settings.minimax_code_models == ""
    # 白名单去空白、去尾斜杠
    assert settings.minimax_code_allowed == (
        "https://agent.minimax.cn",
        "https://account.minimax.cn",
        "https://agent.minimaxi.com",
        "https://www.minimaxi.com",
    )
    blank = _settings(minimax_code_allowed_endpoints=" https://a.example.com/ , , ")
    assert blank.minimax_code_allowed == ("https://a.example.com",)


def test_endpoint_whitelist():
    settings = _settings()
    assert validate_minimax_code_endpoint_allowed("https://agent.minimax.cn", settings)
    # 尾斜杠归一后同等通过
    assert validate_minimax_code_endpoint_allowed(
        "https://account.minimax.cn/", settings)
    assert not validate_minimax_code_endpoint_allowed(
        "https://evil.example.com", settings)


# --------------------------------------------------------------- 静态模型表


def test_model_table_parses_full_and_partial_segments():
    settings = _settings(
        minimax_code_models=" MiniMax-M2:旗舰:200000:32000 , M1,,, , :无id:1:2, M0")
    # 空段与无 id 段跳过；名称/数字可省略（回落 id 与 0）
    assert settings.minimax_code_model_table == (
        ("MiniMax-M2", "旗舰", 200000, 32000),
        ("M1", "M1", 0, 0),
        ("M0", "M0", 0, 0),
    )


def test_model_table_empty_config_is_empty_tuple():
    assert _settings(minimax_code_models=" , , ").minimax_code_model_table == ()


def test_int_or_zero_accepts_positive_rejects_rest():
    assert _int_or_zero("512000") == 512000
    assert _int_or_zero("0") == 0
    assert _int_or_zero("-1") == 0
    assert _int_or_zero("abc") == 0


# --------------------------------------------------------------- 端点解析 / 区域


def test_endpoint_resolver_returns_both_host_families():
    from src.main import _minimax_code_endpoints

    mavis, oauth = _minimax_code_endpoints(_settings())
    assert mavis == "https://agent.minimax.cn"
    assert oauth == "https://account.minimax.cn"


def test_endpoint_resolver_rejects_evil_hosts():
    from src.main import _minimax_code_endpoints

    bad_api = _settings(minimax_code_api_endpoint="https://evil.example.com")
    with pytest.raises(ValueError, match="MINIMAX_CODE_ALLOWED_ENDPOINTS"):
        _minimax_code_endpoints(bad_api)
    bad_oauth = _settings(minimax_code_oauth_endpoint="https://evil.example.com")
    with pytest.raises(ValueError, match="MINIMAX_CODE_ALLOWED_ENDPOINTS"):
        _minimax_code_endpoints(bad_oauth)


def test_endpoint_resolver_rejects_unknown_region():
    """区域写错会把 token 发往另一套账号体系 → 装配期直接报错。"""
    from src.main import _minimax_code_endpoints

    with pytest.raises(ValueError, match="MINIMAX_CODE_REGION"):
        _minimax_code_endpoints(_settings(minimax_code_region="eu"))
    # 大小写与空白不影响合法值
    assert _minimax_code_endpoints(
        _settings(minimax_code_region=" CN "))[0] == "https://agent.minimax.cn"


# --------------------------------------------------------------- 热更节流


def test_chat_min_interval_is_hot():
    assert "minimax_code_chat_min_interval" in HOT_BY_KEY
    runtime = RuntimeSettings(_settings(), _MemoryStore())
    assert runtime.minimax_code_chat_min_interval == 0
    runtime.set("minimax_code_chat_min_interval", 2)
    assert runtime.minimax_code_chat_min_interval == 2


# --------------------------------------------------------------- 注册表


def test_registered_everywhere():
    assert "minimax_code" in KNOWN_PROVIDERS
    assert tos_for("minimax_code").level == "gray"


# --------------------------------------------------------------- 登录身份


def test_login_identity_prefers_account_id_then_email():
    assert minimax_code_login_identity({"account_id": "u1", "account": "a@b.c"}) == "u1"
    assert minimax_code_login_identity({"real_user_id": "u2"}) == "u2"
    assert minimax_code_login_identity({"userId": "u3"}) == "u3"
    assert minimax_code_login_identity({"account": "a@b.c"}) == "a@b.c"
    assert minimax_code_login_identity({"email": "e@f.g"}) == "e@f.g"
    assert minimax_code_login_identity({}) == ""


def test_login_identities_collects_all_aliases():
    assert minimax_code_login_identities(
        {"account_id": "u1", "account": "a@b.c"}) == {"u1", "a@b.c"}
    assert minimax_code_login_identities({"account_id": "u1"}) == {"u1"}
    assert minimax_code_login_identities({}) == frozenset()
