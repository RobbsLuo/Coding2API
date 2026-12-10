"""侧车浏览器层：业务码分类与纯函数级辅助。"""

from __future__ import annotations

import pytest

from bridge.raccoon_captcha import browser


def test_normalize_success():
    result = browser._normalize({"status": 200, "body": {
        "code": 0, "data": {"status": "claimed", "granted_points": 300,
                            "available_points": 900,
                            "expire_at": "2026-12-17T23:59:59+08:00"}}})
    assert result == {
        "status": "claimed", "already": False, "granted_points": 300,
        "available_points": 900, "expire_at": "2026-12-17T23:59:59+08:00"}


def test_normalize_already_claimed():
    """卡片已是「积分已到账」（status=0 哨兵）→ 已领，不报失败。"""
    result = browser._normalize({"status": 0, "body": {"data": {"status": "claimed"}}})
    assert result["already"] is True and result["granted_points"] is None


def test_normalize_already_claimed_business_code():
    """并发重放 / 手工领过：1000204 按已签收口。"""
    result = browser._normalize({"status": 400, "body": {"code": 1000204}})
    assert result["already"] is True


@pytest.mark.parametrize(("raw", "kind", "code"), [
    ({"status": 400, "body": {"code": 1000201, "biz_code": "CAPTCHA_INVALID"}},
     "captcha_failed", 1000201),
    ({"status": 400, "body": {"code": 1000202}}, "captcha_failed", 1000202),
    ({"status": 503, "body": {"code": 1000208, "biz_code": "BUSY"}},
     "busy", 1000208),
    ({"status": 400, "body": {"code": 1000207}}, "expired", 1000207),
    ({"status": 400, "body": {"code": 1000206}}, "rejected", 1000206),
    ({"status": 500, "body": None}, "unavailable", None),
    ({"status": 400, "body": {"code": "OK", "biz_code": 1000201}},
     "captcha_failed", 1000201),
])
def test_normalize_business_failures(raw, kind, code):
    with pytest.raises(browser.ClaimRejected) as info:
        browser._normalize(raw)
    assert info.value.kind == kind
    assert info.value.code == code


@pytest.mark.parametrize("raw", [
    {"status": 200, "body": {"code": 0, "data": {"status": "pending"}}},
    {"status": 200, "body": {"code": 0}},
])
def test_normalize_unconfirmed_success_raises(raw):
    with pytest.raises(browser.SolverError):
        browser._normalize(raw)


def test_business_code_ignores_bool_and_bad_values():
    assert browser._business_code(None) is None
    assert browser._business_code({"code": True, "biz_code": "x"}) is None
    assert browser._business_code({"code": "OK", "biz_code": "1000208"}) == 1000208


def test_new_browser_options_follow_headless_env(monkeypatch):
    monkeypatch.setattr(browser, "HEADLESS", True)
    assert browser._new_browser_options()["headless"] is True
    assert "--disable-blink-features=AutomationControlled" in (
        browser._new_browser_options()["args"])
