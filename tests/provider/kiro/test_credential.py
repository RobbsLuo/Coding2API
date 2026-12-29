"""Kiro 凭证解析 / 落库 / 刷新判定 / 身份。"""

from __future__ import annotations

import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.kiro.credential import (
    DEFAULT_REGION,
    KiroCredential,
    credential_from_token,
)


def test_from_dict_non_dict_is_empty():
    assert KiroCredential.from_dict("nope").access_token == ""


def test_from_dict_reads_aliases_and_region():
    cred = KiroCredential.from_dict({
        "accessToken": "at", "refreshToken": "rt", "expires_at": 99,
        "region": "eu-west-1", "email": "a@b.c", "profileArn": "arn:1"})
    assert cred.access_token == "at"
    assert cred.refresh_token == "rt"
    assert cred.expires_at == 99
    assert cred.region == "eu-west-1"
    assert cred.account == "a@b.c"
    assert cred.profile_arn == "arn:1"


def test_from_dict_default_region_and_bad_expiry():
    cred = KiroCredential.from_dict({"access_token": "at", "expires_at": True})
    assert cred.region == DEFAULT_REGION
    assert cred.expires_at == 0


def test_from_import_rejects_bad_shapes():
    with pytest.raises(UpstreamProtocolViolation):
        KiroCredential.from_import("x")
    with pytest.raises(UpstreamProtocolViolation):
        KiroCredential.from_import({"refresh_token": "rt"})


def test_from_import_ok_and_to_dict_drops_empties():
    cred = KiroCredential.from_import({"access_token": "at"})
    assert cred.to_dict() == {"access_token": "at", "region": DEFAULT_REGION}
    full = KiroCredential(access_token="at", refresh_token="rt", expires_at=5,
                          account="a", profile_arn="arn")
    assert full.to_dict() == {"access_token": "at", "region": DEFAULT_REGION,
                              "refresh_token": "rt", "expires_at": 5,
                              "account": "a", "profile_arn": "arn"}


def test_client_registration_fields_round_trip_and_token_fallback():
    raw = {"access_token": "at", "clientId": "cid-1", "clientSecret": "csec-1"}
    cred = KiroCredential.from_dict(raw)
    assert (cred.client_id, cred.client_secret) == ("cid-1", "csec-1")
    assert cred.to_dict()["client_id"] == "cid-1"
    assert cred.sanitized().client_secret == "csec-1"
    from src.provider.kiro.credential import credential_from_token
    old = KiroCredential(access_token="at", refresh_token="rt",
                         client_id="cid-1", client_secret="csec-1")
    fresh = credential_from_token({"clientId": "cid-2"}, "at2", old=old)
    assert fresh.client_id == "cid-2"
    assert fresh.client_secret == "csec-1"


def test_needs_refresh_paths():
    assert KiroCredential(access_token="at").needs_refresh() is False
    assert KiroCredential(access_token="at", expires_at=1000).needs_refresh() is False
    due = KiroCredential(access_token="at", refresh_token="rt", expires_at=1000)
    assert due.needs_refresh(now=1000) is True
    assert due.needs_refresh(skew_seconds=0, now=10) is False


def test_identity_account_hash_and_empty():
    assert KiroCredential(access_token="at", account="a@b.c").identity() == "a@b.c"
    hashed = KiroCredential(access_token="at").identity()
    assert hashed.startswith("kiro-") and "at" not in hashed
    assert KiroCredential(access_token="").identity() == ""


def test_sanitized_strips_control_chars():
    cred = KiroCredential(access_token="a\nb", account="c\r\nd").sanitized()
    assert "\n" not in cred.access_token
    assert "\r" not in cred.account and "\n" not in cred.account


def test_credential_from_token_login_ttl():
    cred = credential_from_token({"expiresIn": 3600, "refreshToken": "rt"}, "at")
    assert cred.access_token == "at"
    assert cred.refresh_token == "rt"
    assert cred.expires_at > 0
    assert cred.region == DEFAULT_REGION


def test_credential_from_token_without_ttl_and_old_fallback():
    old = KiroCredential(access_token="old", refresh_token="oldrt",
                         expires_at=1, region="eu-west-1", account="a@b.c",
                         profile_arn="arn")
    cred = credential_from_token({}, "new", old=old)
    assert cred.expires_at == 0
    assert cred.refresh_token == "oldrt"
    assert cred.region == "eu-west-1"
    assert cred.account == "a@b.c"
    assert cred.profile_arn == "arn"
