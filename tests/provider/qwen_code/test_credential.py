"""Qwen Code 凭证归一：导入、落库形状、预刷新判定与稳定身份。"""

from __future__ import annotations

import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.qwen_code.credential import QwenCredential, credential_from_token


def test_from_dict_reads_aliases_and_defaults():
    credential = QwenCredential.from_dict({
        "token": "at", "refresh_token": "rt", "expires_at": 100,
        "resource_url": "https://portal.qwen.ai/", "email": "a@b.c"})
    assert credential.access_token == "at"
    assert credential.refresh_token == "rt"
    assert credential.expires_at == 100
    # resource_url 归一去掉尾斜杠（拼端点时不出现 `//api`）
    assert credential.resource_url == "https://portal.qwen.ai"
    assert credential.account == "a@b.c"
    assert QwenCredential.from_dict(None).access_token == ""
    assert QwenCredential.from_dict({"expires_at": False}).expires_at == 0


def test_from_import_rejects_missing_or_bad_shape():
    with pytest.raises(UpstreamProtocolViolation, match="not an object"):
        QwenCredential.from_import(["at"])
    with pytest.raises(UpstreamProtocolViolation, match="missing access_token"):
        QwenCredential.from_import({"refresh_token": "rt"})


def test_to_dict_keeps_only_non_empty_fields():
    full = QwenCredential(access_token="at", refresh_token="rt", expires_at=5,
                          resource_url="https://x", account="a@b.c")
    assert full.to_dict() == {"access_token": "at", "refresh_token": "rt",
                             "expires_at": 5, "resource_url": "https://x",
                             "account": "a@b.c"}
    assert QwenCredential(access_token="at").to_dict() == {"access_token": "at"}


def test_needs_refresh_requires_refresh_token_and_expiry():
    credential = QwenCredential(access_token="at", refresh_token="rt", expires_at=1_000)
    assert credential.needs_refresh(now=100) is False
    assert credential.needs_refresh(now=800) is True
    # 没有 refresh token 或到期时间：判不了，不能每小时白跑一次刷新
    assert QwenCredential(access_token="at", expires_at=1).needs_refresh(now=10) is False
    assert QwenCredential(access_token="at", refresh_token="rt").needs_refresh(
        now=10) is False


def test_identity_prefers_account_and_hashes_tokens():
    assert QwenCredential(access_token="at", account="a@b.c").identity() == "a@b.c"
    hashed = QwenCredential(access_token="at", refresh_token="rt").identity()
    assert hashed.startswith("qw-")
    assert hashed != "at" and "rt" not in hashed
    # 只有 refresh token 时也用它（重新登录后 access token 会变）
    assert QwenCredential(access_token="", refresh_token="rt").identity().startswith("qw-")
    assert QwenCredential(access_token="").identity() == ""


def test_sanitized_strips_header_breaking_bytes():
    credential = QwenCredential(access_token="at\n_x", refresh_token="rt\r",
                                resource_url="https://x\x00", account="a@b.c\x01"
                                ).sanitized()
    assert credential.access_token == "at_x"
    assert credential.refresh_token == "rt"
    assert credential.resource_url == "https://x"
    assert credential.account == "a@b.c"


@pytest.mark.parametrize("case, body_url, expected_url", [
    ("login", "https://gw.qwen.ai/", "https://gw.qwen.ai"),  # 有值：去尾斜杠
    ("login", "", ""),                                       # 缺失：空串不报错
    ("refresh", "https://gw.qwen.ai/", "https://gw.qwen.ai"),  # 有值：覆盖旧值
    ("refresh", "", "https://old.qwen.ai"),                  # 缺失：回落旧值
])
def test_credential_from_token_inherits_only_when_refreshing(
        case, body_url, expected_url):
    """登录（old=None）与刷新（传旧凭证）共用同一份映射，不再各自分叉。"""
    old = None if case == "login" else QwenCredential(
        access_token="at0", refresh_token="rt0",
        resource_url="https://old.qwen.ai", account="a@b.c")
    body = {"expires_in": 60, "refresh_token": "rt1"}
    if body_url:
        body["resource_url"] = body_url
    credential = credential_from_token(body, "at1", old)
    assert credential.access_token == "at1"
    assert credential.refresh_token == "rt1"
    assert credential.resource_url == expected_url
    # 刷新沿用旧账号（登录路径响应没有账号字段时为空）
    assert credential.account == ("" if case == "login" else "a@b.c")


def test_credential_from_token_edge_cases():
    old = QwenCredential(access_token="at0", refresh_token="rt0", account="a@b.c")
    # 非整数 / 非正 expires_in 不猜 TTL
    assert credential_from_token({"expires_in": "3600"}, "at", old).expires_at == 0
    assert credential_from_token({"expires_in": True}, "at", old).expires_at == 0
    # 刷新响应缺 refresh_token 时沿用旧值（否则下一次刷新拿废票）
    assert credential_from_token({}, "at", old).refresh_token == "rt0"
    assert credential_from_token({}, "at", None).refresh_token == ""
    login = credential_from_token({"email": "n@b.c", "expires_in": 60}, "at")
    assert login.account == "n@b.c" and login.resource_url == ""
    assert login.expires_at > 0
