"""Key 配额余量的出口响应头（`x-ratelimit-*` 三件套，纯 ASGI）。

OpenAI 生态客户端（openai-python 的 `max_retries` 退避、多数 IDE 插件的
「剩余额度」展示）读这两组头：请求数三件套 `limit-requests` /
`remaining-requests` / `reset-requests`，token 三件套 `limit-tokens` /
`remaining-tokens` / `reset-tokens`（`tpm` 分钟窗，未配置时回退
`daily_tokens` 当日窗）。reset 是距窗口重置的时长字符串（`45s` / `1m30s`）。
缺失时它们只能按固定间隔盲退避，池子接近耗尽时反而加剧撞墙。

快照由配额准入处（`api/endpoints._admit_quota` / `api/tools._admit_quota`）
按 `key_quota` 现读的口径写进 `request.scope`（见 `request_context`）；本中间件
只负责发头：

- **只发成功响应**（status < 400）：失败响应的 `Retry-After` 语义不变（429
  仍由 `handlers`/`quota_exceeded_response` 给），不混两种语义；
- 没快照就不发：无 Key 的 Playground 会话、Key 配额全关、只配成本/并发
  都不发，避免把假数字给客户端当真值；token 型配额未配置或当日聚合失败时
  只缺 token 那组，请求数那组照发；
- 上游/中间盒若回了同名头一并剥离：否则出现两个值，且值不可信。

流式的时点：响应头在首帧就绪时发出，快照在准入阶段就写好，所以流式与非
流式同源同窗口。

注册位置：与 `UpstreamHeadersMiddleware` 同层（`RequestIdMiddleware` 内侧），
只处理 `http` scope。
"""

from __future__ import annotations

import logging

from ..key_quota import RATE_LIMIT_UNITS, RateLimitUnit, format_reset
from ..request_context import RATE_LIMIT_SCOPE_KEY

logger = logging.getLogger(__name__)

LIMIT_HEADER = b"x-ratelimit-limit-requests"
REMAINING_HEADER = b"x-ratelimit-remaining-requests"
RESET_HEADER = b"x-ratelimit-reset-requests"
TOKEN_LIMIT_HEADER = b"x-ratelimit-limit-tokens"
TOKEN_REMAINING_HEADER = b"x-ratelimit-remaining-tokens"
TOKEN_RESET_HEADER = b"x-ratelimit-reset-tokens"
# 按快照的 `unit` 选组：请求数三件套与 token 三件套互不覆盖。
# 键复用 `key_quota.RATE_LIMIT_UNITS`，类型标注钉死两侧同步。
_HEADER_SETS: dict[RateLimitUnit, tuple[bytes, bytes, bytes]] = {
    "requests": (LIMIT_HEADER, REMAINING_HEADER, RESET_HEADER),
    "tokens": (TOKEN_LIMIT_HEADER, TOKEN_REMAINING_HEADER, TOKEN_RESET_HEADER),
}
_MANAGED_HEADERS = tuple(name for group in _HEADER_SETS.values() for name in group)
assert tuple(_HEADER_SETS) == RATE_LIMIT_UNITS, "头名分组与 key_quota 的取值漂移了"


def _quota_headers(windows) -> list[tuple[bytes, bytes]]:
    """快照 → 头列表；每组三件套各出一次（`requests` 组在前）。"""
    headers: list[tuple[bytes, bytes]] = []
    for window in windows:
        group = _HEADER_SETS.get(window.unit)
        if group is None:
            # 未登记的 unit（拼成 `token` / `Tokens` 等）只丢这一组头：猜错单位
            # 会让客户端按错误的量级退避，而抛 KeyError 会打断已就绪的响应。
            logger.warning("未知的配额窗口单位，跳过该组 x-ratelimit 头: unit=%r "
                           "limit=%s remaining=%s reset_seconds=%s",
                           window.unit, window.limit, window.remaining,
                           window.reset_seconds)
            continue
        limit, remaining, reset = group
        headers.extend([
            (limit, str(window.limit).encode("latin-1")),
            (remaining, str(window.remaining).encode("latin-1")),
            (reset, format_reset(window.reset_seconds).encode("latin-1")),
        ])
    return headers


class RateLimitHeadersMiddleware:
    """按请求上下文里的配额快照给成功响应补 `x-ratelimit-*` 三个头。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_rate_limit(message):
            if message["type"] == "http.response.start":
                windows = scope.get(RATE_LIMIT_SCOPE_KEY) or ()
                headers = [(key, value)
                           for key, value in message.get("headers", [])
                           if key.lower() not in _MANAGED_HEADERS]
                if windows and message["status"] < 400:
                    headers.extend(_quota_headers(windows))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_rate_limit)
