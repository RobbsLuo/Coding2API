"""MiniMax Code 凭证：解析、回落、身份、刷新判定。"""

from __future__ import annotations

import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.minimax_code.credential import (
    DEFAULT_REGION,
    MiniMaxCodeCredential,
    credential_from_token,
)


def test_from_dict_defaults_and_aliases():
    credential = MiniMaxCodeCredential.from_dict({})
    assert credential.access_token == ""
    assert credential.region == DEFAULT_REGION

    aliased = MiniMaxCodeCredential.from_dict({"token": " t "})
    assert aliased.access_token == "t"

    nested = MiniMaxCodeCredential.from_dict({
        "access_token": "at", "account_id": "u1", "nickname": "n",
        "expires_at": 123})
    assert (nested.account_id, nested.account, nested.expires_at) == ("u1", "n", 123)

    # 短 `userID` 与数字 `realUserID` 是两个字段，不能互相顶替
    both = MiniMaxCodeCredential.from_dict({
        "access_token": "at", "userId": "short", "real_user_id": "123456789"})
    assert (both.account_id, both.real_user_id) == ("short", "123456789")


def test_from_dict_rejects_unknown_region_and_bad_expires():
    credential = MiniMaxCodeCredential.from_dict(
        {"access_token": "at", "region": "jp", "expires_at": "soon"})
    assert credential.region == DEFAULT_REGION
    assert credential.expires_at == 0


def test_from_dict_accepts_en_region():
    assert MiniMaxCodeCredential.from_dict(
        {"access_token": "at", "region": "EN"}).region == "en"


def test_to_dict_drops_empty_fields():
    data = MiniMaxCodeCredential(access_token="at").to_dict()
    assert data == {"access_token": "at", "region": "cn"}

    full = MiniMaxCodeCredential(access_token="at", refresh_token="rt",
                                 expires_at=9, account="a@b", account_id="u1",
                                 real_user_id="123456789", region="en").to_dict()
    assert full["refresh_token"] == "rt"
    assert full["account_id"] == "u1"
    assert full["real_user_id"] == "123456789"
    assert full["region"] == "en"


def test_from_import_requires_object_and_token():
    with pytest.raises(UpstreamProtocolViolation, match="not an object"):
        MiniMaxCodeCredential.from_import("raw-string")
    with pytest.raises(UpstreamProtocolViolation, match="missing access_token"):
        MiniMaxCodeCredential.from_import({})


def test_from_import_sanitizes_control_characters():
    credential = MiniMaxCodeCredential.from_import({"access_token": "at\n"})
    assert credential.access_token == "at"


def test_needs_refresh_gates_on_refresh_token_and_expiry():
    now = 1_000
    assert not MiniMaxCodeCredential(access_token="at").needs_refresh(now=now)
    assert not MiniMaxCodeCredential(
        access_token="at", refresh_token="rt", expires_at=10_000).needs_refresh(now=now)
    assert MiniMaxCodeCredential(
        access_token="at", refresh_token="rt", expires_at=1_100).needs_refresh(now=now)


def test_identity_prefers_account_id_then_account_then_hash():
    assert MiniMaxCodeCredential(
        access_token="at", account_id="u1", account="a@b").identity() == "mm-u1"
    assert MiniMaxCodeCredential(
        access_token="at", account="a@b").identity() == "mm-a@b"
    hashed = MiniMaxCodeCredential(access_token="at").identity()
    assert hashed.startswith("mm-") and "at" not in hashed
    assert MiniMaxCodeCredential(access_token="").identity() == ""


def test_sanitized_strips_header_unsafe_bytes():
    dirty = MiniMaxCodeCredential(access_token="a\nb", refresh_token="r\tt",
                                  account="x\x00y", account_id="u\r1")
    clean = dirty.sanitized()
    assert clean.access_token == "ab"
    assert clean.refresh_token == "rt"
    assert clean.account == "xy"
    assert clean.account_id == "u1"


def test_credential_from_token_computes_expiry_and_keeps_old():
    old = MiniMaxCodeCredential(access_token="at1", refresh_token="rt1",
                                account="a@b", account_id="u1",
                                real_user_id="123456789", region="en")
    refreshed = credential_from_token(
        {"access_token": "at2", "expires_in": 60}, "at2", old=old)
    assert refreshed.refresh_token == "rt1"       # 上游没给新值就沿用
    assert refreshed.account_id == "u1"
    assert refreshed.real_user_id == "123456789"
    # token 响应直接带 realUserID 时用它，不回落旧值
    direct = credential_from_token(
        {"access_token": "at2", "real_user_id": "987654321"}, "at2", old=old)
    assert direct.real_user_id == "987654321"
    assert refreshed.region == "en"
    assert refreshed.expires_at > 0

    fresh = credential_from_token(
        {"refresh_token": "rt9", "region": "cn", "email": "z@q"}, "at")
    assert fresh.refresh_token == "rt9"
    assert fresh.account == "z@q"
    assert fresh.region == "cn"
    assert fresh.expires_at == 0                  # 没有 expires_in 就不猜
