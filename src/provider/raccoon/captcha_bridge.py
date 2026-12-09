"""调用可选的小浣熊验证码侧车（`bridge/raccoon_captcha`）拿 `captcha_param`。

主服务对它是**软依赖**：未配置 / 不可达 / 求解失败一律返回 None，签到按原
流程回落「需网页端手动领取」。侧车永远不能把失败伪装成成功。
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

#: 侧车求解总超时（秒）。要小于签到任务单轮容忍时间，超时就当求解失败。
SOLVE_TIMEOUT = 60.0


def _new_client() -> httpx.AsyncClient:
    """侧车 HTTP 客户端（测试可替换）。"""
    return httpx.AsyncClient(timeout=SOLVE_TIMEOUT)


async def solve_captcha(bridge_url: str, access_token: str,
                        claim_token: str) -> str | None:
    """调侧车 `/solve`；返回可用的 `captcha_param`，任何失败返回 None。"""
    base = (bridge_url or "").strip().rstrip("/")
    if not base:
        return None
    payload = {
        "access_token": access_token,
        "claim_token": claim_token,
        "timeout": SOLVE_TIMEOUT - 5,
    }
    try:
        async with _new_client() as client:
            response = await client.post(f"{base}/solve", json=payload)
    except httpx.HTTPError as error:
        logger.warning("验证码侧车不可达：%s", error)
        return None
    if response.status_code != 200:
        logger.warning("验证码侧车求解失败：HTTP %s %s",
                       response.status_code, response.text[:200])
        return None
    try:
        data = response.json()
    except ValueError:
        logger.warning("验证码侧车返回非 JSON")
        return None
    param = data.get("captcha_param") if isinstance(data, dict) else None
    if not isinstance(param, str) or not param:
        return None
    return param
