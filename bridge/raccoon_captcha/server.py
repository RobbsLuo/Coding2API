"""小浣熊每日积分领取的验证码侧车（FastAPI + Playwright）。

主服务签到撞到 `1000201 captcha_invalid` 时会调这里拿一次 `captcha_param`，
拿到就重新领一次。**求解失败一律回 5xx**，主服务照样回落「需网页端手动
领取」——侧车永远不能把一次失败的领取伪装成成功。

依赖是可选的：本机/主镜像不装 Playwright 时进程照常起、`/healthz` 回 503，
`/solve` 回 502 并说明原因。需要时用 `docker-compose.captcha.yml` 单独跑。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

try:  # 作为包导入（pytest）
    from .browser import CaptchaUnavailable, SolverError, solve_claim_captcha
except ImportError:  # 镜像里 `uvicorn server:app` 是顶层模块
    from browser import CaptchaUnavailable, SolverError, solve_claim_captcha

#: 单次求解的默认上限（秒）。主服务签到一次最多等 60 秒，超时就回落手动。
DEFAULT_TIMEOUT = 60.0
#: 硬上限：防止调用方传一个离谱的值把浏览器槽占住。
MAX_TIMEOUT = 120.0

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
    """懒建并发闸：每次求解要开一个 Chromium，多账号同时签会打爆内存。"""
    global _SEMAPHORE
    if _SEMAPHORE is None:
        _SEMAPHORE = asyncio.Semaphore(_max_concurrency())
    return _SEMAPHORE


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> Any:
    """存活探测：Playwright 未安装时回 503（主服务据此不发求解请求）。"""
    if not _playwright_available():
        return PlainTextResponse("playwright not installed", status_code=503)
    return PlainTextResponse("ok")


@app.post("/solve")
async def solve(payload: dict[str, Any]) -> JSONResponse:
    """`{access_token, claim_token, timeout?}` → `{captcha_param}`。

    业务失败统一给 502 / 504：调用方只关心「拿到了吗」，失败原因进日志。
    """
    token = payload.get("access_token")
    claim_token = payload.get("claim_token")
    if not isinstance(token, str) or not token:
        return JSONResponse({"error": "access_token required"}, status_code=400)
    if not isinstance(claim_token, str) or not claim_token:
        return JSONResponse({"error": "claim_token required"}, status_code=400)
    if not _playwright_available():
        return JSONResponse({"error": "playwright not installed"}, status_code=502)
    timeout = payload.get("timeout")
    limit = DEFAULT_TIMEOUT
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        limit = min(max(float(timeout), 5.0), MAX_TIMEOUT)
    async with _semaphore():
        try:
            captcha = await asyncio.wait_for(
                solve_claim_captcha(token, claim_token), timeout=limit)
        except TimeoutError:
            return JSONResponse({"error": "solve timeout"}, status_code=504)
        except CaptchaUnavailable as error:
            return JSONResponse({"error": f"captcha unavailable: {error}"},
                                status_code=502)
        except SolverError as error:
            return JSONResponse({"error": f"solve failed: {error}"}, status_code=502)
    return JSONResponse({"captcha_param": captcha})
