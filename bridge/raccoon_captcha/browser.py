"""Playwright 驱动小浣熊**官方网页**完成每日积分领取。

## 现行链路的唯一可行做法（2026-12-10 真号实测：045920 / 055920 / 6203 各 +300）

1. 打开 `/login?product_code=work&lang=zh`；2026-12-11 上游改版后默认是「微信扫码」
   页签且盖一层「同意并继续」协议弹窗，密码表单是 `inert + visibility:hidden`。
   须依次点「同意并继续」→「手机号登录」→「切换为密码登录」，密码框才可见，
   再填手机号 + 密码、点「登录」（见 `login()`）。
2. 进 `/work/home?lang=zh`，关掉「小浣熊有新变化」更新弹窗；
3. 点左侧卡片上的 **「领取积分」按钮**；
4. 阿里云「无痕验证」通过时官方前端**直接领取成功**（不弹滑块）；
5. 没通过时会先发一次**不带 `captcha_param`** 的 `daily-claim`（回 `1000201`）
   再弹滑块——这次失败不能当最终结果（`_run_claim` 只在确认已领取时收口，
   否则 reset 掉它、拖完滑块再以新的最终响应为准）；
6. 弹滑块就拖到最右端，SDK 回调再次触发领取。

## 为什么必须点页面上的按钮（反面教材，勿回退）

2026-12-09 的旧实现是「侧车自己注入 SDK、把 `captchaVerifyCallback` 固定返回
`{captchaResult:false}` 只为取参数，再让主服务拿参数去 `daily-claim`」。
该链路**永远领不到**：拿到的那段 `captcha_param` 提交后一律
`400 1000201 captcha_invalid`。原因是官方 `captchaVerifyCallback` 内部**直接**
调 `claimDailyPoints({claim_token, captcha_param})` —— 验证与领取在同一次回调里
完成；把它拆成「先取参数、再由别处领取」后，阿里云在本地就判轨迹不合格
（只发 `Log3` 设备日志、**根本不发验证请求**）。

同样无效的还有：只注入 `xhx_token`（或补 `user_id` / `raccoon_token`）cookie
进页面 —— 页面不会进入已登录态（`注册/登录` 仍在），也拿不到领取卡片。
**侧车必须用手机号 + 密码真登录**。

## 运行环境

必须跑在**有真实 GPU 渲染栈的宿主机**：容器里 Chromium 走 SwiftShader 软件
渲染（`ANGLE ... SwiftShader driver`），阿里云设备指纹会静默拒绝。默认有头
（`RACCOON_CAPTCHA_HEADLESS=0`）；实测有头 + 真实 UA 才能稳定过滑块。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
from typing import Any

#: 上游主机（可用环境变量覆盖，便于灰度）。
HOST = os.environ.get("RACCOON_HOST_URL", "https://xiaohuanxiong.com").rstrip("/")
#: 登录页与工作台（积分领取入口所在）。
LOGIN_URL = f"{HOST}/login?product_code=work&lang=zh"
HOME_URL = f"{HOST}/work/home?lang=zh"
#: 是否无头。**默认有头**：容器/无 GPU 环境下滑块必然不过（见模块文档）。
HEADLESS = os.environ.get("RACCOON_CAPTCHA_HEADLESS", "0") == "1"
#: 等滑块弹窗的上限（秒）。
POPUP_TIMEOUT = 20.0
#: 领取接口等待上限（秒）。
CLAIM_TIMEOUT = 30.0
#: 滑块轨道宽度兜底值（真实宽度优先读 DOM，这里只在上游改版读不到时用）。
TRACK_WIDTH = 320
#: 读取领取结果的接口（`prepare` 不算，只认最终领取那次）。
CLAIM_PATH = "/api/web/points/v2/daily-claim"
CLAIM_PREPARE_PATH = "/api/web/points/v2/daily-claim/prepare"

#: 「领取积分」按钮 / 弹窗关闭按钮的文案（上游 i18n 中文档）。
CLAIM_BUTTON_TEXT = "领取积分"
DISMISS_TEXTS = ("我知道了",)

_DRAG_STEPS = 55


class CaptchaUnavailable(RuntimeError):
    """上游明确拒绝 / 场景不可用（不是我们的 bug）。"""


class SolverError(RuntimeError):
    """求解过程出了别的错（元素找不到、登录失败等）。"""


class LoginRejected(RuntimeError):
    """账号密码登录被上游拒绝（错误密码 / 账号不可用；重试无意义）。"""


class ClaimRejected(RuntimeError):
    """领取接口按业务码拒绝；`kind` 决定主服务的退避。"""

    def __init__(self, kind: str, code: int | None, message: str) -> None:
        self.kind = kind
        self.code = code
        super().__init__(message)


def _new_browser_options() -> dict[str, Any]:
    """Chromium 启动参数：关掉自动化特征，否则轨迹再像也判机器。"""
    return {
        "headless": HEADLESS,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    }


async def _new_context(browser: Any) -> Any:
    """开一个接近真人的上下文。

    **不覆写 User-Agent**：2026-12-10 实测，覆写成固定 `Chrome/156` 与真实
    浏览器版本（158/159）对不上，指纹自相矛盾；用浏览器自带 UA 才能过。
    """
    context = await browser.new_context(
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        viewport={"width": 1440, "height": 900},
    )
    await context.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    )
    return context


async def _click_text(page: Any, text: str, *, timeout_ms: int = 6000) -> bool:
    """按可见文案点按钮；找不到返回 False（不抛异常，调用方自己判断）。"""
    try:
        locator = page.get_by_role("button", name=text, exact=True)
        if await locator.count():
            await locator.first.click(timeout=timeout_ms)
            return True
    except Exception:  # noqa: BLE001 - 文案/结构变化都按「没点到」处理
        return False
    return False


async def _click_text_any(page: Any, text: str, *, timeout_ms: int = 6000) -> bool:
    """按可见文案点任意元素（不限定 role）。

    登录页的页签 / 「切换为密码登录」是 `<a>` / `<span>` 而非 `<button>`，
    `get_by_role("button")` 抓不到（2026-12-11 上游改版后实测），故登录流程
    用这个更宽的匹配：先按 button，再退化为按可见文本。找不到返回 False。
    """
    for factory in (
        lambda: page.get_by_role("button", name=text, exact=True),
        lambda: page.get_by_text(text, exact=True),
    ):
        try:
            locator = factory()
            if await locator.count():
                await locator.first.click(timeout=timeout_ms)
                return True
        except Exception:  # noqa: BLE001 - 文案/结构变化都按「没点到」处理
            continue
    return False


async def _dismiss_modals(page: Any) -> None:
    """关掉更新公告之类的遮挡弹窗（点「我知道了」）。

    **不要点「关闭」**：首页那层「关闭」是领取卡片自己的关闭按钮，点了会把
    领取入口整块收起（2026-12-10 实测踩过）。
    """
    for text in DISMISS_TEXTS:
        if await _click_text(page, text, timeout_ms=4000):
            await asyncio.sleep(1.2)
            return


async def login(page: Any, phone: str, password: str) -> None:
    """密码登录。失败抛 `SolverError`（重试无意义，别空锤上游风控）。

    2026-12-11 上游改版后的登录页：默认停在「微信扫码」页签，密码表单是
    `inert + visibility:hidden`（直接 `fill` 会报 `element is not visible`，
    表现为侧车 `login form not found`）。必须按 **同意并继续 → 手机号登录 →
    切换为密码登录** 三步走，密码框才可见。每一步都「有就点、没有就跳过」：
    同一会话记住上次页签时相应入口会消失，硬等会把可登录的号挡在外面。
    """
    await page.goto(LOGIN_URL, wait_until="domcontentloaded")
    await asyncio.sleep(2.0)
    await _click_text_any(page, "同意并继续", timeout_ms=3000)   # 协议弹窗
    await asyncio.sleep(0.8)
    await _click_text_any(page, "手机号登录", timeout_ms=4000)   # 切到手机号页签
    await asyncio.sleep(1.0)
    await _click_text_any(page, "切换为密码登录", timeout_ms=5000)  # 验证码 → 密码
    await asyncio.sleep(1.0)
    try:
        # 兜底：等密码框真正可见再填，避免在隐藏表单上空转 8 秒。
        await page.wait_for_selector("#login-identifier", state="visible",
                                     timeout=8000)
        await page.fill("#login-identifier", phone, timeout=8000)
        await page.fill("#login-password", password, timeout=8000)
    except Exception as error:  # noqa: BLE001
        raise SolverError(f"login form not found: {error}") from error
    await asyncio.sleep(0.5)
    if not await _click_text(page, "登录", timeout_ms=8000):
        raise SolverError("login button not found")
    # 服务协议/隐私弹窗：必须点「同意」才继续（旧版页面的残留弹窗，可跳过）。
    await asyncio.sleep(2.5)
    await _click_text(page, "同意", timeout_ms=6000)
    await asyncio.sleep(4.0)


async def _auth_token(context: Any, page: Any) -> str:
    """取登录后的会话 JWT（`xhx_token`）；取不到返回空串。

    走 CDP `Network.getAllCookies`：上游的登录 cookie 不在
    `context.cookies()` 里（2026-12-10 实测该 API 返回空列表），CDP 才能看到。
    """
    try:
        session = await context.new_cdp_session(page)
        cookies = (await session.send("Network.getAllCookies")).get("cookies", [])
    except Exception:  # noqa: BLE001 - CDP 不可用时按取不到处理
        return ""
    for cookie in cookies:
        if cookie.get("name") == "xhx_token":
            value = cookie.get("value")
            if isinstance(value, str) and value:
                return value
    return ""


async def _claim_state(page: Any, token: str) -> str:
    """读上游 `daily_point_claim.status`：`claimed` / `claimable` / `unknown`。

    以**接口**为准而不是页面文案：今天领完之后首页那张卡片会整块消失
    （2026-12-10 实测），靠 DOM 判断会把「已领」误判成「找不到入口」。
    """
    if not token:
        return "unknown"
    try:
        state = await page.evaluate("""async (token) => {
            const r = await fetch('/api/web/office/v3/setting_info', {
                headers: {Accept: 'application/json',
                          Authorization: 'Bearer ' + token}});
            if (!r.ok) return null;
            const j = await r.json();
            return (j && j.data && j.data.daily_point_claim) || null;
        }""", token)
    except Exception:  # noqa: BLE001 - 页面上下文异常按未知处理
        return "unknown"
    if not isinstance(state, dict):
        return "unknown"
    status = state.get("status")
    if status == "claimed":
        return "claimed"
    if status == "claimable":
        return "claimable"
    return "unknown"


async def _wait_popup(page: Any, timeout: float) -> bool:
    """等滑块弹窗出现；超时返回 False（无痕验证直接放行的情形）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        visible = await page.evaluate(
            "() => { const e = document.getElementById('aliyunCaptcha-window-popup');"
            " return !!e && e.offsetWidth > 0"
            " && getComputedStyle(e).display !== 'none'; }")
        if visible:
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.2)


async def _warm_mouse(page: Any) -> None:
    """拖动前先在页面里随机移动几下鼠标。

    阿里云会看验证码出现**之前**的指针活动；一上来就精准按住滑块反而是机器
    特征（2026-12-10 实测：同样轨迹，加预热能过、不加会被判「验证失败」）。
    """
    for _ in range(8):
        await page.mouse.move(random.randint(300, 1200), random.randint(100, 650),
                              steps=random.randint(8, 18))
        await asyncio.sleep(random.uniform(0.04, 0.12))


async def _human_drag(page: Any) -> None:
    """按住滑块拖到最右端。

    轨迹要点（2026-12-10 实测能过）：先悬停再按下（带停顿）、smoothstep 变速
    （前快末慢）、每步带亚像素 y 抖动、松手前对齐终点。距离按**实际轨道宽度**
    算，不写死 —— `slideStyle.width` 只是声明值。
    """
    handle = page.locator("#aliyunCaptcha-sliding-slider")
    box = await handle.bounding_box()
    if box is None:
        raise SolverError("sliding handle not found")
    track = await page.evaluate(
        "() => { const b = document.getElementById('aliyunCaptcha-sliding-body');"
        " return b ? b.getBoundingClientRect().width : 0; }")
    distance = (float(track) or TRACK_WIDTH) - box["width"]
    x0 = box["x"] + box["width"] / 2
    y0 = box["y"] + box["height"] / 2
    await page.mouse.move(x0 - random.randint(20, 50), y0 + random.randint(-4, 4), steps=10)
    await asyncio.sleep(random.uniform(0.12, 0.25))
    await page.mouse.move(x0, y0, steps=5)
    await asyncio.sleep(random.uniform(0.08, 0.16))
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.05, 0.1))
    for index in range(1, _DRAG_STEPS + 1):
        ratio = index / _DRAG_STEPS
        eased = ratio * ratio * (3 - 2 * ratio)
        drift = (1.0 if index % 2 else -0.6) * random.uniform(0.4, 1.0)
        await page.mouse.move(x0 + distance * eased, y0 + drift, steps=1)
        await asyncio.sleep(random.uniform(0.012, 0.045) * (0.5 + 1.4 * ratio))
    await asyncio.sleep(random.uniform(0.05, 0.12))
    await page.mouse.move(x0 + distance, y0, steps=2)
    await asyncio.sleep(random.uniform(0.04, 0.1))
    await page.mouse.up()


class _ClaimWatcher:
    """捕获最终领取接口的响应（`prepare` 不算）。"""

    def __init__(self, page: Any) -> None:
        self.result: dict[str, Any] | None = None
        self._task: asyncio.Task[None] | None = None
        page.on("response", self._on_response)

    def _on_response(self, response: Any) -> None:
        if CLAIM_PATH not in response.url or CLAIM_PREPARE_PATH in response.url:
            return
        if self._task is None:
            self._task = asyncio.ensure_future(self._read(response))

    async def _read(self, response: Any) -> None:
        try:
            body = await response.json()
        except Exception:  # noqa: BLE001 - 非 JSON 按空体处理
            body = None
        self.result = {"status": response.status, "body": body}

    async def wait(self, timeout: float) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.result is None:
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.2)
        if self._task is not None:
            await self._task
        return self.result

    def reset(self) -> None:
        """丢弃已捕获的响应，准备接收下一次领取。

        上游改版后点「领取积分」会先发一次无痕验证的 `daily-claim`（无
        `captcha_param` 时多半 `1000201`），随后才弹滑块、拖完再发最终那次。
        无痕失败后必须 reset，否则 watcher 会永远返回第一次的失败响应。
        """
        self.result = None
        self._task = None


def _is_claimed(raw: dict[str, Any]) -> bool:
    """响应是否已代表领取成功（无痕直放时会在滑块出现前就成功）。"""
    try:
        _normalize(raw)
    except Exception:  # noqa: BLE001 - 任何失败形态都算「未成功」
        return False
    return True


async def _run_claim(page: Any, token: str) -> dict[str, Any]:
    """在已登录的首页上点「领取积分」并处理滑块，返回领取响应。"""
    state = await _claim_state(page, token)
    if state == "claimed":
        return {"status": 0, "body": {"data": {"status": "claimed"}}}
    # `claimable` 与 `unknown`（状态接口没读到）都往下走点击：卡片真在就直接领，
    # 不在就由「找不到按钮」兜住，不会把能领的账号误挡在外面。
    watcher = _ClaimWatcher(page)
    # 卡片是异步渲染的，首页刚到时可能还没出现按钮：最多等 15 秒再点，
    # 避免把「渲染慢」误报成「找不到领取入口」。
    if state == "claimable":
        with contextlib.suppress(Exception):
            await page.get_by_role("button", name=CLAIM_BUTTON_TEXT,
                                   exact=True).first.wait_for(
                                       state="visible", timeout=15000)
    if not await _click_text(page, CLAIM_BUTTON_TEXT, timeout_ms=10000):
        raise CaptchaUnavailable("claim button not found")
    # 无痕验证直接放行时，领取请求会在弹窗判断之前就发出——但**只有确实领取
    # 成功**才能据此收口。上游改版后这里会先出现一次「无 captcha_param」的
    # 1000201 失败再弹滑块；旧逻辑把它当最终结果直接返回，导致永远不拖滑块。
    early = await watcher.wait(timeout=6.0)
    if early is not None and _is_claimed(early):
        return early
    if await _wait_popup(page, timeout=POPUP_TIMEOUT):
        watcher.reset()          # 丢弃无痕失败那次，只认拖动后的最终响应
        await _warm_mouse(page)
        await _human_drag(page)
        result = await watcher.wait(timeout=CLAIM_TIMEOUT)
        if result is None:
            raise SolverError("claim request did not arrive after drag")
        return result
    if early is not None:
        # 没有滑块：把这次失败交回上层分类。1000201/1000202（无痕验证未通过）
        # 是「先失败再弹滑块」的中间态，这次偏偏没弹（渲染慢 / 弹窗被
        # `_dismiss_modals` 吞掉），绝不能当最终结果放行——一律按失败抛回，
        # 重试交给上层与人工。
        raise _early_failure(early)
    late = await watcher.wait(timeout=CLAIM_TIMEOUT)
    if late is not None:
        return late
    raise SolverError("claim request did not start after clicking")


async def claim_daily_points(phone: str, password: str) -> dict[str, Any]:
    """登录官方页面并领取每日积分，返回领取结果。

    返回 `{"status": "claimed", "already": bool, "granted_points": float,
    "available_points": float, "expire_at": str | None}`；任何失败抛
    `LoginRejected` / `ClaimRejected` / `CaptchaUnavailable` / `SolverError`，
    绝不把失败伪装成成功。
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as error:  # pragma: no cover - 环境缺依赖
        raise SolverError("playwright not installed") from error
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**_new_browser_options())
        context = await _new_context(browser)
        try:
            page = await browser.new_page()
            await login(page, phone, password)
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            await asyncio.sleep(5.0)
            if "/login" in page.url:
                # 密码错 / 协议未同意 / 账号被限制：上游会把 home 弹回登录页。
                raise LoginRejected("login failed: redirected to login page")
            await _dismiss_modals(page)
            token = await _auth_token(context, page)
            raw = await _run_claim(page, token)
            return _normalize(raw)
        finally:
            await context.close()
            await browser.close()


def _business_code(body: Any) -> int | None:
    """上游错误正文里的业务码；`code: "OK"` 之类非数字继续看 `biz_code`。"""
    if not isinstance(body, dict):
        return None
    for key in ("code", "biz_code"):
        value = body.get(key)
        if isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _claim_kind(code: int | None, status: int) -> str:
    """业务码 / HTTP 状态 → 主服务的重试分类。"""
    if code in (1000201, 1000202):
        return "captcha_failed"
    if code == 1000208:
        return "busy"
    if code in (1000203, 1000207):
        return "expired"
    if status >= 500:
        return "unavailable"
    return "rejected"


def _claim_failure_text(kind: str) -> str:
    """失败分类 → 可读文案（侧车错误体 `error` 字段，主服务直接展示）。"""
    return {
        "captcha_failed": "验证码未通过（无痕验证失败且未弹滑块），需重试或在网页端手动领取",
        "busy": "上游系统繁忙，稍后重试",
        "expired": "领取已过期，稍后重试",
        "unavailable": "上游服务不可用，稍后重试",
    }.get(kind, "每日积分领取被上游拒绝")


def _early_failure(raw: dict[str, Any]) -> ClaimRejected:
    """无滑块的 early 响应 → 结构化失败（绝不透传成成功结果）。"""
    body = raw.get("body")
    status = raw.get("status")
    code = _business_code(body)
    kind = _claim_kind(code, status if isinstance(status, int) else 0)
    if code in (None, 0):
        # 没有业务码 / 业务码 0 却没有成功体：不能猜成后续码，按通用拒绝。
        return ClaimRejected("rejected", code,
                             "领取无痕验证返回空结果，未确认成功，需重试")
    return ClaimRejected(kind, code, _claim_failure_text(kind))


def _normalize(raw: dict[str, Any]) -> dict[str, Any]:
    """领取响应 → 统一结果；业务失败按上游原文抛出。"""
    status = raw.get("status")
    body = raw.get("body")
    payload = body.get("data") if isinstance(body, dict) else None
    if status == 0:  # 卡片已是「积分已到账」
        return {"status": "claimed", "already": True, "granted_points": None,
                "available_points": None, "expire_at": None}
    code = _business_code(body)
    if code == 1000204:  # 幂等重放 / 手工领过：按已签收口
        return {"status": "claimed", "already": True, "granted_points": None,
                "available_points": None, "expire_at": None}
    if status != 200 or (code is not None and code != 0):
        detail = ""
        if isinstance(body, dict):
            detail = str(body.get("biz_code") or body.get("message") or "")
        raise ClaimRejected(
            _claim_kind(code, status), code,
            f"claim rejected: HTTP {status} {detail}".strip())
    if not isinstance(payload, dict) or payload.get("status") != "claimed":
        raise SolverError("unconfirmed claim result")
    return {
        "status": "claimed",
        "already": False,
        "granted_points": payload.get("granted_points"),
        "available_points": payload.get("available_points"),
        "expire_at": payload.get("expire_at"),
    }
