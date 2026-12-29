"""Kiro 渠道装配登记：KNOWN_PROVIDERS / ToS / 登录身份 / 上游登录轨。"""

from __future__ import annotations

from src.engine.model_resolver import KNOWN_PROVIDERS
from src.provider.login_identity import LOGIN_IDENTITIES, LOGIN_IDENTITY_SETS
from src.provider.tos import tos_for


def test_kiro_registered_everywhere():
    assert "kiro" in KNOWN_PROVIDERS
    assert tos_for("kiro").level == "gray"
    assert LOGIN_IDENTITIES["kiro"]({"account": "a@b.c"}) == "a@b.c"
    assert LOGIN_IDENTITY_SETS["kiro"]({"account": "a@b.c"}) == frozenset({"a@b.c"})
    assert LOGIN_IDENTITY_SETS["kiro"]({}) == frozenset()
