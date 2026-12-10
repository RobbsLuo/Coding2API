"""调用可选的小浣熊领取侧车（`bridge/raccoon_captcha`）完成每日积分领取。

主服务对它是**软依赖**：未配置 / 不可达 / 领取失败都不能伪装成成功；但失败
必须带 `kind` 回来，让签到决定「次日再试 / 半小时后重试 / 手动领取 / 停手」，
而不是把一切失败都压成一个 `None`。

为什么由侧车领：上行 2026-12 起把「滑块验证」和「领取」写死在官方前端的同一个
回调里（见 `activity.py` 模块文档），主服务只有 token 拿不到滑块参数。侧车用
手机号 + 密码登录官方页面、点真实的「领取积分」按钮，才能走通。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

#: 侧车领取总超时（秒）。要小于签到任务单轮容忍时间，超时就当领取失败。
CLAIM_TIMEOUT = 120.0


@dataclass(slots=True)
class BridgeClaim:
    """侧车一次领取的结果。

    `ok=False` 时 `kind` 是主服务唯一的决策依据：

    * `login_rejected`：账号密码被拒，当天停手并提示重登；
    * `busy` / `captcha_failed` / `expired` / `rejected`：上游业务码明确，
      按签到原有的退避表处理；
    * `unavailable` / `internal` / `unreachable` / `timeout`：浏览器/网络
      侧的瞬时失败，交给签到任务的本地指数退避。
    """

    ok: bool
    kind: str = ""
    message: str = ""
    code: int | None = None
    already: bool = False
    granted_points: float | None = None
    expire_at: str | None = None


def _new_client() -> httpx.AsyncClient:
    """侧车 HTTP 客户端（测试可替换）。"""
    return httpx.AsyncClient(timeout=CLAIM_TIMEOUT)


def _number(value: Any) -> float | None:
    """积分字段 → float；bool / 字符串 / 缺失一律 None（不把 True 当 1）。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _integer(value: Any) -> int | None:
    """业务码 → int；bool / 非数字 / 缺失返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _kind_from_code(code: int | None) -> str | None:
    """业务码 → 重试分类；侧车漏带 kind 时由主服务补。"""
    if code in (1000201, 1000202):
        return "captcha_failed"
    if code == 1000208:
        return "busy"
    if code in (1000203, 1000207):
        return "expired"
    return None


def _failure(data: dict[str, Any], status: int) -> BridgeClaim:
    """侧车错误体 → `BridgeClaim(ok=False)`；缺 kind 时按业务码/HTTP 状态兜底。"""
    code = _integer(data.get("code"))
    kind = data.get("kind")
    if not isinstance(kind, str) or not kind:
        kind = _kind_from_code(code) or ("internal" if status >= 500 else "rejected")
    message = data.get("error") or data.get("message") or f"HTTP {status}"
    return BridgeClaim(ok=False, kind=kind, message=str(message), code=code)


async def claim_via_bridge(bridge_url: str, phone: str,
                           password: str) -> BridgeClaim:
    """调侧车 `/claim` 完成一次领取。

    返回值永远带 `ok/kind`，不再用 `None` 表达失败——调用方需要区分「登录被拒」
    与「浏览器临时失败」才能给出正确的重试时间。
    """
    base = (bridge_url or "").strip().rstrip("/")
    if not base:
        return BridgeClaim(ok=False, kind="unconfigured",
                           message="captcha bridge not configured")
    payload = {
        "phone": phone,
        "password": password,
        "timeout": CLAIM_TIMEOUT - 10,
    }
    try:
        async with _new_client() as client:
            response = await client.post(f"{base}/claim", json=payload)
    except httpx.HTTPError as error:
        logger.warning("领取侧车不可达：%s", error)
        return BridgeClaim(ok=False, kind="unreachable", message=str(error))
    try:
        data = response.json()
    except ValueError:
        logger.warning("领取侧车返回非 JSON")
        return BridgeClaim(ok=False, kind="internal",
                           message=f"HTTP {response.status_code} non-JSON")
    if not isinstance(data, dict):
        return BridgeClaim(ok=False, kind="internal",
                           message=f"HTTP {response.status_code} unexpected body")
    if response.status_code == 200 and data.get("status") == "claimed":
        expire = data.get("expire_at")
        return BridgeClaim(
            ok=True, kind="claimed", already=bool(data.get("already")),
            granted_points=_number(data.get("granted_points")),
            expire_at=expire if isinstance(expire, str) else None)
    if response.status_code != 200:
        logger.warning("领取侧车失败：HTTP %s %s",
                       response.status_code, response.text[:200])
    return _failure(data, response.status_code)
