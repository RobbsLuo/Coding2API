"""后端提示/错误文案的中英切换（COD-43）。

接口在错误/提示响应里返回稳定错误码 + 中文兜底文案；本模块按请求的
`Accept-Language`（缺省中文）决定下发文案的语言，保证英文模式下响应体
不含 CJK。只做中英两语，且**只翻译受控文案**——上游原始错误体、用户自定义
名称（用户名/凭证名/模型名）不经过这里，保持原文。
"""

from __future__ import annotations

import re

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

#: 稳定错误码 → 英文文案（OpenAI 兼容口径）。词典缺键时回落到泛化英文。
_EN_BY_CODE: dict[str, str] = {
    "invalid_request": "invalid request",
    "invalid_api_key": "invalid authentication credentials",
    "forbidden": "forbidden",
    "last_admin": "cannot remove the last active admin",
    "self_target": "cannot target your own account",
    "service_paused": "service paused",
    "provider_access_frozen": "provider access frozen",
    "no_healthy_credential": "all credentials unavailable",
    "invalid_credential": "credential unavailable",
    "model_not_found": "model not found",
    # 签到（管理台「签到」按钮的提示，COD-43）：失败原因本身是稳定枚举，
    # 拼进文案后仍是受控中文，故按码给出整句英文。
    "checkin_failed": "check-in failed",
    "checkin_not_supported": "check-in not supported for this credential",
    "checkin_unsupported": "check-in not supported for this credential",
}

#: 未知错误码在英文模式下的最后兜底：务必是纯英文，绝不把中文透出去。
_FALLBACK_EN = "request failed"

#: 受控整句文案（渠道签到结果等）→ 英文。这些串由后端/渠道自己拼出，
#: 不含错误码，只能按原文精确匹配。
_EN_PHRASES: dict[str, str] = {
    "签到成功": "checked in",
    "今天已签到": "already checked in today",
    "已补确认签到": "check-in confirmed",
    "凭证缺少 token": "credential is missing a token",
    "凭证缺少 wps_sid": "credential is missing wps_sid",
    "官方签到活动已结束": "the check-in campaign has ended",
    "官方签到活动未开放": "the check-in campaign is not open yet",
    "当前不可领取": "nothing to claim right now",
    "当前账号不可签到": "this account cannot check in",
    "上游任务中心里没有每日签到": "the upstream task center has no daily check-in",
    "登录态已失效，请重新粘贴 Cookie": "session expired, paste the cookie again",
    "流水响应格式异常": "unexpected credit-history response",
    "签到响应格式异常": "unexpected check-in response",
    "签到确认失败，稍后重试": "check-in confirmation failed, try again later",
}

#: 带变量的受控文案：整句匹配后用捕获组回填（捕获组内保持原文）。
_EN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^签到失败（HTTP (\d+)）$"), r"check-in failed (HTTP \1)"),
    (re.compile(r"^流水查询失败（HTTP (\d+)）$"), r"credit query failed (HTTP \1)"),
    (re.compile(r"^签到失败：(.*)$"), r"check-in failed: \1"),
    (re.compile(r"^领取被拒（(.*)）$"), r"claim rejected (\1)"),
]


def resolve_language(accept_language: str | None) -> str:
    """按 `Accept-Language` 首个可识别语言返回 `"zh"` 或 `"en"`。

    只区分中英：`en*` 判英文，`zh*` 判中文；其它/缺失一律中文（缺省中文）。
    """
    if not accept_language:
        return "zh"
    for part in accept_language.split(","):
        tag = part.split(";", 1)[0].strip().lower()
        if not tag:
            continue
        if tag.startswith("en"):
            return "en"
        if tag.startswith("zh"):
            return "zh"
    return "zh"


def localize(message: str, code: str, language: str) -> str:
    """把受控中文文案按语言换成对应文案。

    - 中文模式原样返回；
    - 英文模式下若文案已是纯英文（不含 CJK）原样返回，避免误改上游英文；
    - 含 CJK 时按错误码取英文词典，缺键回落泛化英文（保证无中文）。
    """
    if language != "en" or not _CJK.search(message):
        return message
    phrase = _EN_PHRASES.get(message)
    if phrase is not None:
        return phrase
    for pattern, replacement in _EN_PATTERNS:
        matched = pattern.match(message)
        if matched:
            return matched.expand(replacement)
    return _EN_BY_CODE.get(code, _FALLBACK_EN)
