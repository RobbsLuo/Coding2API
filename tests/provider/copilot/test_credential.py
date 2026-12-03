"""Copilot 凭证归一：导入、落库形状、到期判定与稳定身份。"""

from __future__ import annotations

import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.copilot.credential import CopilotCredential


def test_from_dict_reads_aliases_and_defaults():
    credential = CopilotCredential.from_dict(
        {"token": "gho_a", "bearer_token": "cp_b", "expires_at": 100, "login": "octocat"})
    assert credential.github_token == "gho_a"
    assert credential.copilot_token == "cp_b"
    assert credential.expires_at == 100
    assert credential.username == "octocat"
    # 非对象 / 缺失一律空凭证，不抛
    assert CopilotCredential.from_dict(None).github_token == ""
    # 布尔是 int 的子类：`true` 不能被当成 epoch 1
    assert CopilotCredential.from_dict({"expires_at": True}).expires_at == 0


def test_from_import_rejects_missing_or_bad_shape():
    with pytest.raises(UpstreamProtocolViolation, match="not an object"):
        CopilotCredential.from_import("gho_x")
    with pytest.raises(UpstreamProtocolViolation, match="missing github_token"):
        CopilotCredential.from_import({"copilot_token": "x"})


def test_to_dict_keeps_only_non_empty_fields():
    full = CopilotCredential(github_token="gho", copilot_token="cp", expires_at=5,
                             username="octocat")
    assert full.to_dict() == {"github_token": "gho", "copilot_token": "cp",
                             "expires_at": 5, "username": "octocat"}
    # 空串不回写（界面会显示空 token 行）
    assert CopilotCredential(github_token="gho").to_dict() == {"github_token": "gho"}


def test_expired_and_needs_refresh():
    credential = CopilotCredential(github_token="gho", copilot_token="cp",
                                   expires_at=1_000)
    assert credential.expired(now=100) is False
    # 提前量内视为过期（提前 300s 换）
    assert credential.expired(now=800) is True
    assert credential.needs_refresh(now=800) is True
    # 没有短期票 = 该换
    assert CopilotCredential(github_token="gho").expired(now=0) is True
    # 没有 GitHub token 就无法自愈：不报「该刷新」，让上游 401 判 DEAD
    assert CopilotCredential(copilot_token="cp", expires_at=10).needs_refresh(
        now=10) is False


def test_identity_prefers_username_and_never_leaks_token():
    assert CopilotCredential(github_token="gho", username="octocat").identity() == "octocat"
    hashed = CopilotCredential(github_token="gho").identity()
    assert hashed.startswith("gh-")
    assert "gho" not in hashed
    assert CopilotCredential(github_token="").identity() == ""


def test_sanitized_strips_header_breaking_bytes():
    credential = CopilotCredential(github_token="gho\n_x", copilot_token="cp\r",
                                   username="octo\x00cat").sanitized()
    assert credential.github_token == "gho_x"
    assert credential.copilot_token == "cp"
    assert credential.username == "octocat"
