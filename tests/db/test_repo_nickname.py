"""`CredentialRepository.set_nickname`：命中 / 未命中 / 清空 / 不推进编辑版本号。"""

from __future__ import annotations


def _add(credentials, nickname: str = "") -> str:
    return credentials.add(provider="trae", credential_data={"accessToken": "a"},
                           nickname=nickname)


def test_set_nickname_updates_and_clears(repo):
    credentials, _db = repo
    credential_id = _add(credentials, nickname="旧名字")
    assert credentials.nickname_of(credential_id) == "旧名字"

    assert credentials.set_nickname(credential_id, "新名字") is True
    assert credentials.nickname_of(credential_id) == "新名字"

    # 空串 = 清空
    assert credentials.set_nickname(credential_id, "") is True
    assert credentials.nickname_of(credential_id) is None


def test_set_nickname_missing_credential_returns_false(repo):
    credentials, _db = repo
    assert credentials.set_nickname("ghost", "x") is False


def test_set_nickname_does_not_advance_edit_version(repo):
    """备注名称不是编辑表单字段：不推进 `updated_at`，不打断正在打开的编辑页。"""
    credentials, _db = repo
    credential_id = _add(credentials, nickname="旧")
    credentials.set_tags(credential_id, ["a"], now=10)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 10

    assert credentials.set_nickname(credential_id, "新") is True
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 10
