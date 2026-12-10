"""小浣熊每日积分领取侧车（FastAPI + Playwright）。

主服务签到发现 `daily_point_claim.status=claimable` 时调这里，由侧车**用官方
网页**完成领取（登录 → 点「领取积分」→ 必要时拖滑块），再把上游的领取结果
原样交回。

失败必须显式且可分类：`kind=login_rejected` 让主服务当天停手，`busy` /
`captcha_failed` / `expired` 走上游业务码退避，`unavailable` / `internal` /
`timeout` 走本地指数退避。侧车永远不能把一次失败的领取伪装成成功。

必须传手机号 + 密码：2026-12-10 实测，只注入 cookie（`xhx_token` /
`raccoon_token` / `user_id`）页面不会进已登录态、看不到领取卡片；官方前端
把「滑块验证」和「领取」写死在同一个回调里，拆开就永远过不了（详见
`browser.py` 模块文档）。

依赖是可选的：本机/主镜像不装 Playwright 时进程照常起、`/healthz` 回 503，
`/claim` 回 502 并说明原因。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

try:  # 作为包导入（pytest）
    from .browser import (
        CaptchaUnavailable,
        ClaimRejected,
        LoginRejected,
        SolverError,
        claim_daily_points,
    )
except ImportError:  # 镜像里 `uvicorn server:app` 是顶层模块
    from browser import (  # type: ignore[no-redef]
        CaptchaUnavailable,
        ClaimRejected,
        LoginRejected,
        SolverError,
        claim_daily_points,
    )

#: 单次领取的默认上限（秒）：登录 + 加载首页 + 点按钮 + 拖滑块。
DEFAULT_TIMEOUT = 90.0
#: 硬上限：防止调用方传一个离谱的值把浏览器槽占住。
MAX_TIMEOUT = 180.0

app = FastAPI(title="raccoon-captcha-bridge")


def _playwright_available() -> bool:
    try:
        import playwright  # noqa: F401 - 仅探测能否导入
    except ImportError:
        return False
    return True


def _max_concurrency() -> int:
    try:
        return max(1, int(os.environ.get("RACCOON_CAPTCHA_CONCURRENCY", "1")))
    except ValueError:
        return 1


_SEMAPHORE: asyncio.Semaphore | None = None


def _semaphore() -> asyncio.Semaphore:
    """懒建并发闸：每次领取要开一个 Chromium，多账号同时签会打爆内存。"""
    global _SEMAPHORE
    if _SEMAPHORE is None:
        _SEMAPHORE = asyncio.Semaphore(_max_concurrency())
    return _SEMAPHORE


def _error(kind: str, message: str, *, code: int | None = None,
           status: int = 502) -> JSONResponse:
    """结构化失败：主服务按 `kind` 决定停手 / 退避，不再靠猜 HTTP 文本。"""
    return JSONResponse({"ok": False, "kind": kind, "error": message,
                         "code": code}, status_code=status)


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> Any:
    """存活探测：Playwright 未安装时回 503（主服务据此不发领取请求）。"""
    if not _playwright_available():
        return PlainTextResponse("playwright not installed", status_code=503)
    return PlainTextResponse("ok")


def _timeout_of(payload: dict[str, Any]) -> float:
    timeout = payload.get("timeout")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        return min(max(float(timeout), 5.0), MAX_TIMEOUT)
    return DEFAULT_TIMEOUT


@app.post("/claim")
async def claim(payload: dict[str, Any]) -> JSONResponse:
    """`{phone, password, timeout?}` → 领取结果。

    成功 200；失败 400/502/504 且带 `{ok:false, kind, code, error}`。
    """
    phone = payload.get("phone")
    password = payload.get("password")
    if not isinstance(phone, str) or not phone:
        return _error("bad_request", "phone required", status=400)
    if not isinstance(password, str) or not password:
        return _error("bad_request", "password required", status=400)
    if not _playwright_available():
        return _error("unavailable", "playwright not installed")
    async with _semaphore():
        try:
            result = await asyncio.wait_for(
                claim_daily_points(phone, password), timeout=_timeout_of(payload))
        except TimeoutError:
            return _error("timeout", "claim timeout", status=504)
        except LoginRejected as error:
            return _error("login_rejected", str(error))
        except ClaimRejected as error:
            return _error(error.kind, str(error), code=error.code)
        except CaptchaUnavailable as error:
            return _error("unavailable", f"captcha unavailable: {error}")
        except SolverError as error:
            return _error("internal", f"claim failed: {error}")
    return JSONResponse({"ok": True, **result})
