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


class _Locator:
    def __init__(self, count: int) -> None:
        self._count = count
        self.clicks = 0

    @property
    def first(self):
        return self

    async def count(self) -> int:
        return self._count

    async def click(self, timeout=None) -> None:  # noqa: ANN001 - 测试替身
        self.clicks += 1


class _Page:
    """登录页替身：button / text 两类可选中的定位器。"""

    def __init__(self, button_count: int, text_count: int) -> None:
        self.button = _Locator(button_count)
        self.text = _Locator(text_count)

    def get_by_role(self, role, name=None, exact=False):  # noqa: ANN001 - 替身
        return self.button

    def get_by_text(self, text, exact=False):  # noqa: ANN001 - 替身
        return self.text


@pytest.mark.asyncio
async def test_click_text_any_prefers_button():
    page = _Page(button_count=1, text_count=1)
    assert await browser._click_text_any(page, "手机号登录") is True
    assert page.button.clicks == 1 and page.text.clicks == 0


@pytest.mark.asyncio
async def test_click_text_any_falls_back_to_text():
    """页签 / 「切换为密码登录」是 <a>/<span>，role=button 抓不到时退化为文本。"""
    page = _Page(button_count=0, text_count=1)
    assert await browser._click_text_any(page, "切换为密码登录") is True
    assert page.text.clicks == 1


@pytest.mark.asyncio
async def test_click_text_any_returns_false_when_absent():
    page = _Page(button_count=0, text_count=0)
    assert await browser._click_text_any(page, "同意并继续") is False


def test_is_claimed_only_true_on_confirmed_success():
    """只有确实领取成功才算「无痕直放」；上游改版先回的 1000201 失败不能收口。"""
    assert browser._is_claimed({"status": 0, "body": {"data": {"status": "claimed"}}})
    assert browser._is_claimed({"status": 200, "body": {
        "code": 0, "data": {"status": "claimed", "granted_points": 300}}})
    assert not browser._is_claimed({"status": 400, "body": {
        "code": 1000201, "biz_code": "POINTS_DAILY_CLAIM_CAPTCHA_INVALID"}})


@pytest.mark.asyncio
async def test_claim_watcher_reset_drops_early_failure():
    """无痕失败后 reset，watcher 才能捕获拖动滑块后的最终响应。"""
    class _Page2:
        def on(self, *a):
            pass

    watcher = browser._ClaimWatcher(_Page2())
    watcher.result = {"status": 400, "body": {"code": 1000201}}
    watcher.reset()
    assert watcher.result is None and watcher._task is None
