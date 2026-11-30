"""华为云系渠道（CodeArts / OfficeAce）共用的凭证字段解析。

两家凭证落盘形状一致（STS 临时 AK/SK + DPoP 私钥 + ISO8601 到期时间），
解析规则曾各写一份且字节级相同，统一到这里。协议私有部分（字段名清单、
client_id 默认值、刷新绑定字段）仍留在各渠道，本模块只做「取值/归一」。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .token_expiry import normalize_epoch

# 会破坏 HTTP 头的裸控制字符（含 CR / LF / NUL / DEL）。
#
# 为什么必须在**导入期**清掉：这些字符会一路进到 `Authorization` /
# `x-model-key` 之类的上游请求头。h11 对非法头值抛 `LocalProtocolError`，
# 而它是 `httpx.TransportError` 的子类 → 被 `executor._classify` 归成 SOFT
# （冷却 60s + 换号），表现为「这个号每次被选中都失败一次」而不是「导入时
# 报错」。上游 401/403 的分类差异还会让它看起来像账号失效。
#
# 只清控制字符，不动其余字节：`strip()` 只处理首尾，中间的 `\n` / `\x00`
# 是真实踩过的坑（`dsh-providers-hub` issue #182：凭据含裸控制字符时整个
# 账号被静默跳过）。非 ASCII 不受影响（httpx 会按 UTF-8 编码，h11 只拒控制字符）。
_HEADER_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_header_value(value: str) -> str:
    """去掉会破坏 HTTP 头的裸控制字符（CR / LF / NUL / TAB / DEL 等）。

    幂等、无损（除控制字符外逐字节保留）。非 ASCII 不受影响：httpx 按 UTF-8
    编码，h11 只拒控制字符。
    """
    return _HEADER_UNSAFE.sub("", value)


def sanitize_credential_data(raw: Any) -> Any:
    """递归清理凭证 JSON 里所有字符串值的裸控制字符（落库前统一走这里）。

    为什么放在**落库**这一层而不是各渠道的 `import_credential`：11 个渠道
    各自解析凭证、字段名各不相同（`access_token` / `bearer_token` / `api_key` /
    `refresh_token` / Cookie 串…），逐渠道补一遍必然漏；而写库只有三个入口
    （`add` / `merge_login_credential` / `save_credential_data`），收在那里
    一次覆盖全部渠道与全部字段（含嵌套的 DPoP JWK、标签外的任意自定义键）。

    非字符串/字典/列表原样返回；键名不动（键名不进 HTTP 头）。
    """
    if isinstance(raw, str):
        return sanitize_header_value(raw)
    if isinstance(raw, dict):
        return {key: sanitize_credential_data(value) for key, value in raw.items()}
    if isinstance(raw, list):
        return [sanitize_credential_data(item) for item in raw]
    return raw


def text_field(raw: dict[str, Any], *keys: str) -> str:
    """按优先级取第一个非空字符串字段。"""
    for key in keys:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return sanitize_header_value(value.strip())
    return ""


def epoch_from_iso(value: Any) -> int:
    """ISO8601（带 `Z` 或偏移）→ epoch 秒；坏值 / 缺失返回 0。"""
    if not isinstance(value, str) or not value.strip():
        return 0
    from datetime import datetime

    text = value.strip().replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        return 0


def expiration_from_raw(raw: Any) -> int:
    """到期时间归一：数字（epoch，可为毫秒）/ ISO8601 / 数字字符串 → 秒。"""
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return normalize_epoch(int(raw))
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            return normalize_epoch(int(text))
        except ValueError:
            pass
        return epoch_from_iso(text)
    return 0


def jwk_from_raw(raw: Any) -> dict[str, str]:
    """DPoP 私钥 JWK：只收字符串字段，畸形输入返回空（由刷新时报错兜底）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items() if isinstance(value, str)}


def relogin_required(body: bytes, markers: tuple[str, ...]) -> str:
    """令牌端点响应体 → 该凭证是否已**不可自愈**，需要重新登录。

    返回可直接展示的原因（不含上游正文，符合不回显上游响应的约束）；
    可重试的失败（网络、5xx、限流、绑定项齐全的普通 4xx）返回空串。

    为什么必须在这里判终态而不是让 RefreshTask 重试：refresh_token 一次性，
    被消费/失配之后每次重试都是同一张废票。判错的代价是「一次偶发故障永久
    废掉一条好凭证」，所以只认各渠道 `_RELOGIN_MARKERS` 里上游点名的那几类。
    """
    text = body.decode("utf-8", errors="replace").lower()
    if any(marker in text for marker in markers):
        return "刷新令牌已失效，需重新登录"
    return ""
