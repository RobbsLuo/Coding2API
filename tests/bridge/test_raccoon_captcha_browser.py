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


class _RunClaimPage:
    """`_run_claim` 替身页面：状态接口 claimable、点击成功、弹窗可控。"""

    def __init__(self, popup: bool) -> None:
        self.popup = popup
        self.button = _Locator(1)
        self.text = _Locator(1)

    def get_by_role(self, role, name=None, exact=False):  # noqa: ANN001 - 替身
        return self.button

    def get_by_text(self, text, exact=False):  # noqa: ANN001 - 替身
        return self.text

    def on(self, *a) -> None:  # 由 _ClaimWatcher.__init__ 调用
        pass

    async def evaluate(self, script, *arg):  # noqa: ANN001 - 替身
        if "aliyunCaptcha-window-popup" in script:
            return self.popup
        return None


def _patch_run_claim(monkeypatch, early, popup):
    async def _state(page, token):
        return "claimable"

    async def _popup(page, timeout):
        return popup

    async def _noop(*a, **kw):
        return None

    async def _wait(self, timeout):
        return early

    async def _click(page, text, timeout_ms=6000):
        return True

    monkeypatch.setattr(browser, "_claim_state", _state)
    monkeypatch.setattr(browser, "_wait_popup", _popup)
    monkeypatch.setattr(browser, "_warm_mouse", _noop)
    monkeypatch.setattr(browser, "_human_drag", _noop)
    monkeypatch.setattr(browser, "_click_text", _click)
    monkeypatch.setattr(browser._ClaimWatcher, "wait", _wait)
    return _RunClaimPage(popup)


@pytest.mark.asyncio
async def test_run_claim_captcha_failed_without_popup(monkeypatch):
    """1000201 且没弹滑块：必须按失败抛出，不能把中间态当最终结果返回。"""
    early = {"status": 400,
             "body": {"code": 1000201,
                      "biz_code": "POINTS_DAILY_CLAIM_CAPTCHA_INVALID"}}
    page = _patch_run_claim(monkeypatch, early, popup=False)
    with pytest.raises(browser.ClaimRejected) as info:
        await browser._run_claim(page, "token")
    assert info.value.kind == "captcha_failed"
    assert info.value.code == 1000201
    assert "验证码未通过" in str(info.value)
    assert info.value.args[0] != early


@pytest.mark.asyncio
async def test_run_claim_other_early_failure_without_popup(monkeypatch):
    """其它 early 失败码同样不得原样透传，按拒绝抛出且文案非空。"""
    early = {"status": 400, "body": {"code": 1000206}}
    page = _patch_run_claim(monkeypatch, early, popup=False)
    with pytest.raises(browser.ClaimRejected) as info:
        await browser._run_claim(page, "token")
    assert info.value.kind == "rejected" and info.value.code == 1000206
    assert str(info.value)


@pytest.mark.asyncio
async def test_run_claim_captcha_failed_with_popup_drags(monkeypatch):
    """弹窗出现时仍走滑块流程，early 失败被丢弃。"""
    early = {"status": 400, "body": {"code": 1000201}}
    page = _patch_run_claim(monkeypatch, early, popup=True)
    result = await browser._run_claim(page, "token")
    assert result is early  # 替身 wait 恒返回 early（代表拖动后的响应）


def test_normalize_captcha_invalid_is_failure():
    """_normalize 对 1000201 必然 ok=False（抛 ClaimRejected）+ 非空文案。"""
    with pytest.raises(browser.ClaimRejected) as info:
        browser._normalize({"status": 400, "body": {
            "code": 1000201, "biz_code": "POINTS_DAILY_CLAIM_CAPTCHA_INVALID"}})
    assert info.value.kind == "captcha_failed"
    assert info.value.code == 1000201
    assert str(info.value)
    assert not browser._is_claimed({"status": 400, "body": {"code": 1000201}})


@pytest.mark.parametrize(("code", "kind"), [
    (1000201, "captcha_failed"), (1000202, "captcha_failed"),
    (1000208, "busy"), (1000203, "expired"), (1000207, "expired"),
    (1000206, "rejected"),
])
def test_early_failure_classification(code, kind):
    """无滑块 early 失败 → 结构化失败，不同业务码分类不同、文案非空。"""
    error = browser._early_failure({"status": 400, "body": {"code": code}})
    assert error.kind == kind and error.code == code
    assert str(error)


@pytest.mark.parametrize("raw", [
    {"status": 200, "body": {"code": 0, "data": {"status": "pending"}}},
    {"status": 200, "body": None},
    {"status": "weird", "body": {"code": 0}},
])
def test_early_failure_without_code_is_rejected(raw):
    """没有明确业务码却无成功体：按拒绝处理，不猜成后续码、不漏网成成功。"""
    error = browser._early_failure(raw)
    assert error.kind == "rejected"
    assert str(error)


def test_claim_failure_text_covers_all_kinds():
    for kind in ("captcha_failed", "busy", "expired", "unavailable", "rejected"):
        assert browser._claim_failure_text(kind)
    assert "上游" in browser._claim_failure_text("unavailable")
