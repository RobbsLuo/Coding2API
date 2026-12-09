"""Playwright 求解小浣熊领取所需的阿里云滑块 `captcha_param`。

2026-12-09 真号实测（`045920`）确认的完整链路：

1. 打开 `/work/home?lang=zh`，注入 `xhx_token` cookie；
2. 动态加载官方 SDK（`AliyunCaptchaConfig={region:'cn', prefix:'hk1r5l'}`）；
3. `initAliyunCaptcha({SceneId:'1pkmy0x3', mode:'popup', ...})` 并点击触发按钮；
4. SDK 先做「无痕验证」，回调给出一段包含 `certifyId/deviceToken` 的字符串；
   把它直接当 `captcha_param` 提交会被判 `1000201 captcha_invalid`；
5. 回调返回 `captchaResult:false` → SDK 弹出**拖到最右边**的滑块
   （`#aliyunCaptcha-window-popup` / `#aliyunCaptcha-sliding-slider`）；
6. 用真人形态轨迹把滑块拖到右端，SDK 再次回调，给出**真正可用**的
   `captcha_param`（实测用它领取成功 +300 分）。

本模块只保证「拿不到就显式失败」：任何一步超时/异常都抛
`CaptchaUnavailable` / `SolverError`，让主服务回落「需网页端手动领取」。

**必须跑在有真实 GPU/渲染栈的宿主机上**：容器里 Chromium 走 SwiftShader 软件
渲染（`ANGLE ... SwiftShader driver`），阿里云设备指纹会**静默拒绝**——既不弹
滑块也不回调，表现为 `captcha callback did not arrive (0/1)`。2026-12-09 在
playwright 1.48 / 1.55 / 1.65 + headless / xvfb 有头下都复现，故侧车改为宿主
原生运行（见 `README.md`），容器里的主服务经 `host.docker.internal` 调用。
"""

from __future__ import annotations

import asyncio
import math
import os
import random
from typing import Any

#: 上游主机（可用环境变量覆盖，便于灰度）。
HOST = os.environ.get("RACCOON_HOST_URL", "https://xiaohuanxiong.com").rstrip("/")
#: 阿里云滑块场景 id / SDK 前缀（官方前端 bundle，2026-12 抓包）。
SCENE_ID = "1pkmy0x3"
SDK_PREFIX = "hk1r5l"
#: SDK 地址（官方 CDN）。
SDK_URL = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"
#: 等滑块弹出的上限（秒）。
POPUP_TIMEOUT = 20.0
#: 拖动后等第二次回调的上限（秒）。
SOLVED_TIMEOUT = 20.0
#: 轨道宽度（`slideStyle.width`）与滑块宽度。
TRACK_WIDTH = 320
SLIDER_WIDTH = 40

_LOAD_SDK = """(opts) => new Promise((resolve, reject) => {
    window.AliyunCaptchaConfig = {region: 'cn', prefix: opts.prefix};
    if (window.initAliyunCaptcha) return resolve('already');
    const s = document.createElement('script');
    s.src = opts.url;
    s.onload = () => resolve('loaded');
    s.onerror = () => reject(new Error('captcha sdk load failed'));
    document.head.appendChild(s);
})"""

_INIT = """(opts) => {
    let container = document.getElementById('raccoon-captcha');
    if (!container) {
        container = document.createElement('div');
        container.id = 'raccoon-captcha';
        container.style.cssText =
            'position:fixed;left:0;top:0;width:400px;height:80px;z-index:2147483647';
        document.body.appendChild(container);
    }
    let button = document.getElementById('raccoon-captcha-btn');
    if (!button) {
        button = document.createElement('button');
        button.id = 'raccoon-captcha-btn';
        button.textContent = 'verify';
        button.style.cssText = 'position:fixed;left:0;top:100px;z-index:2147483647';
        document.body.appendChild(button);
    }
    window.__raccoonCaptcha = {params: []};
    window.initAliyunCaptcha({
        SceneId: opts.sceneId,
        prefix: opts.prefix,
        mode: 'popup',
        element: '#raccoon-captcha',
        button: '#raccoon-captcha-btn',
        language: 'cn',
        slideStyle: {width: opts.trackWidth, height: 40},
        getInstance: () => undefined,
        captchaVerifyCallback: (data) => {
            if (typeof data === 'string' && data) {
                window.__raccoonCaptcha.params.push(data);
            }
            // 永远返回 false：让 SDK 从「无痕」落到「拖滑块」，
            // 真正的领取由主服务在拿到最终参数后完成。
            return Promise.resolve({captchaResult: false, bizResult: false});
        },
        onBizResultCallback: () => undefined,
    });
}"""


class CaptchaUnavailable(RuntimeError):
    """上游明确拒绝 / 场景不可用（不是我们的 bug）。"""


class SolverError(RuntimeError):
    """求解过程出了别的错（元素找不到、SDK 没加载等）。"""


async def _open_page(playwright: Any, token: str) -> tuple[Any, Any, Any]:
    browser = await playwright.chromium.launch(
        headless=True,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    )
    context = await browser.new_context(
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 800},
    )
    # `navigator.webdriver` 为 true 时轨迹再像也判机器：先于任何页面脚本覆盖。
    await context.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    )
    await context.add_cookies([{
        "name": "xhx_token", "value": token,
        "domain": HOST.split("://", 1)[-1], "path": "/",
    }])
    page = await browser.new_page()
    await page.goto(f"{HOST}/work/home?lang=zh", wait_until="domcontentloaded")
    return browser, context, page


async def _human_drag(page: Any, box: dict[str, float]) -> None:
    """按住滑块拖到最右端，轨迹带缓入缓出与轻微 y 抖动。"""
    x0 = box["x"] + box["width"] / 2
    y0 = box["y"] + box["height"] / 2
    distance = TRACK_WIDTH - SLIDER_WIDTH
    await page.mouse.move(x0, y0)
    await page.mouse.down()
    steps = 26
    for index in range(1, steps + 1):
        ratio = index / steps
        eased = 1 - (1 - ratio) ** 3
        drift = math.sin(ratio * math.pi * 3) * 1.5 + random.uniform(-0.6, 0.6)
        await page.mouse.move(x0 + distance * eased, y0 + drift, steps=1)
        await asyncio.sleep(random.uniform(0.012, 0.03))
    # 松手前小幅回拉（真人特征），再对齐终点。
    await page.mouse.move(x0 + distance - 2, y0, steps=2)
    await asyncio.sleep(0.08)
    await page.mouse.move(x0 + distance, y0, steps=1)
    await page.mouse.up()


async def _params(page: Any) -> list[str]:
    values = await page.evaluate(
        "() => window.__raccoonCaptcha ? window.__raccoonCaptcha.params : []")
    return [item for item in values if isinstance(item, str) and item]


async def _wait_params(page: Any, *, at_least: int, timeout: float) -> list[str]:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        collected = await _params(page)
        if len(collected) >= at_least:
            return collected
        if asyncio.get_running_loop().time() >= deadline:
            raise SolverError(f"captcha callback did not arrive ({len(collected)}/{at_least})")
        await asyncio.sleep(0.2)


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


async def solve_claim_captcha(access_token: str, claim_token: str) -> str:
    """开浏览器过滑块，返回可用的 `captcha_param`；失败抛异常。

    `claim_token` 由主服务在 prepare 阶段拿到，本函数只负责验证码（不重复
    prepare，避免两次 prepare 抢同一个领取名额）。
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as error:  # pragma: no cover - 环境缺依赖
        raise SolverError("playwright not installed") from error
    async with async_playwright() as playwright:
        browser, context, page = await _open_page(playwright, access_token)
        try:
            await page.evaluate(_LOAD_SDK, {
                "prefix": SDK_PREFIX, "url": SDK_URL})
            await page.evaluate(_INIT, {
                "sceneId": SCENE_ID, "prefix": SDK_PREFIX,
                "trackWidth": TRACK_WIDTH})
            # SDK 初始化后要一个 tick 才把 click 事件绑到按钮上。
            await asyncio.sleep(1.0)
            await page.click("#raccoon-captcha-btn", timeout=int(POPUP_TIMEOUT * 1000) // 4)
            # 至少会先收到「无痕」回调；有滑块时还会再收到一次拖动结果。
            first = await _wait_params(page, at_least=1, timeout=POPUP_TIMEOUT)
            popup = await _wait_popup(page, timeout=8.0)
            if not popup:
                # 无痕验证直接放行：首段就是可用参数。
                return first[-1]
            handle = page.locator("#aliyunCaptcha-sliding-slider")
            box = await handle.bounding_box()
            if box is None:
                raise SolverError("sliding handle not found")
            await _human_drag(page, box)
            solved = await _wait_params(page, at_least=2, timeout=SOLVED_TIMEOUT)
            return solved[-1]
        finally:
            await context.close()
            await browser.close()
