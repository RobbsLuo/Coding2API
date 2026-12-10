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
    "credential_conflict": "credential was modified by someone else, refresh and retry",
    # 签到（管理台「签到」按钮的提示，COD-43）：失败原因本身是稳定枚举，
    # 拼进文案后仍是受控中文，故按码给出整句英文。
    "checkin_failed": "check-in failed",
    # 成功分支的兜底：**不能**回 "check-in failed"（语义反了）。未知的成功文案
    # 说明渠道加了新句子，此时宁可给中性结论，也不把成功报成失败。
    "checkin_succeeded": "check-in finished",
    "checkin_not_supported": "check-in not supported for this credential",
    "checkin_unsupported": "check-in not supported for this credential",
    # 活跃上报（`/api/credentials/{id}/activity`）：与签到同理，结果是正常响应体。
    "activity_succeeded": "activity reported",
    "activity_failed": "activity report failed",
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
    # 各渠道的签到**成功**文案（COD-43）：漏翻会落到错误码兜底，把成功报成失败。
    "今日已签到": "already checked in today",
    "今日已签到（上游幂等，余额未变化）":
        "already checked in today (upstream is idempotent, balance unchanged)",
    "今日已签到（每日积分已领取）":
        "already checked in today (daily credits claimed)",
    "需在网页端手动领取每日积分（自动领取被安全验证拦截）":
        "claim today's daily credits manually on the web portal "
        "(automatic claim is blocked by verification)",
    "需在网页端手动领取每日积分（未配置自动领取侧车或凭证未存手机号/密码）":
        "claim today's daily credits manually on the web portal "
        "(no sidecar or no phone/password stored)",
    "侧车登录被上游拒绝，今日不再自动尝试；请在网页端重新登录后再试":
        "the sidecar login was rejected upstream; no more automatic attempts today. "
        "Sign in on the web portal again and retry",
    "侧车登录被上游拒绝，今日不再自动尝试":
        "the sidecar login was rejected upstream; no more automatic attempts today",
    "请在网页端重新登录后再试": "sign in on the web portal again and retry",
    "侧车登录被上游拒绝，需在网页端重新登录后再试":
        "the sidecar login was rejected upstream; sign in on the web portal again "
        "and retry",
    "今日自动领取尝试次数已用完，需在网页端手动领取":
        "automatic claim attempts for today are used up; claim manually on the "
        "web portal",
    "领取准备响应格式异常，稍后重试":
        "unexpected daily-claim preparation response, try again later",
    "领取响应格式异常，稍后重试":
        "unexpected daily-claim response, try again later",
    "每日积分领取繁忙（上游系统繁忙），稍后重试":
        "daily credit claim is busy upstream, try again later",
    "每日积分领取失败，稍后重试": "daily credit claim failed, try again later",
    "签到成功（活动响应异常）": "checked in (unexpected campaign response)",
    "今日暂无可领取的签到奖励": "no check-in reward to claim today",
    "上游未返回签到活动 campaignId，稍后重试":
        "upstream returned no check-in campaignId, try again later",
    "签到响应里没有奖励活动，稍后重试":
        "the check-in response has no reward campaign, try again later",
    "该凭证只有聊天凭据（无临时 AK/SK），无法签到。请用「登录渠道账号」重新添加该账号。":
        "this credential only has chat credentials (no temporary AK/SK) and cannot "
        "check in; add the account again with \"sign in to the provider account\"",
    "今日每日积分尚未发放": "no daily credits granted yet today",
    "上游今日每日积分尚未发放（需当天登录网页端；稍后重试）":
        "upstream has not granted today's daily credits yet (sign in to the web portal "
        "today, then retry later)",
    # 活跃上报（raccoon / codebuddy）：渠道自己拼的受控句子。
    "需在网页端重新登录后重新导入凭据":
        "sign in on the web portal again and re-import the credential",
    "设备心跳已上报": "device heartbeat reported",
    "页面访问已上报": "page visit reported",
    "页面访问响应格式异常": "unexpected page-visit response",
    "心跳响应格式异常": "unexpected heartbeat response",
    "已上报一条对话事件": "one conversation event reported",
    "无法确定账号 userId（凭证与 token 均无）":
        "cannot determine the account userId (neither credential nor token)",
}

#: 带变量的受控文案：整句匹配后用捕获组回填（捕获组内保持原文）。
_EN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^签到失败（HTTP (\d+)）$"), r"check-in failed (HTTP \1)"),
    (re.compile(r"^流水查询失败（HTTP (\d+)）$"), r"credit query failed (HTTP \1)"),
    (re.compile(r"^签到失败：(.*)$"), r"check-in failed: \1"),
    (re.compile(r"^领取被拒（(.*)）$"), r"claim rejected (\1)"),
    (re.compile(r"^今日每日积分不可领取（(.*)）$"),
     r"today's daily credits cannot be claimed (\1)"),
    (re.compile(r"^每日积分领取失败：(.*)，稍后重试$"),
     r"daily credit claim failed: \1, try again later"),
    (re.compile(r"^每日积分领取失败（(.*)），稍后重试$"),
     r"daily credit claim failed (\1), try again later"),
    (re.compile(r"^领取侧车失败（(.*)），稍后重试$"),
     r"claim sidecar failed (\1), try again later"),
    # 带变量的成功/上报文案：长模式在前，避免被短模式先吃掉后半截。
    (re.compile(r"^签到成功，领到 (.*) 积分$"), r"checked in, earned \1 credits"),
    (re.compile(r"^签到成功 \+(.*)$"), r"checked in +\1"),
    (re.compile(r"^每日积分 \+(.*)（(.*) 到期）$"), r"daily credits +\1 (expires \2)"),
    (re.compile(r"^每日积分 \+(.*)$"), r"daily credits +\1"),
    (re.compile(r"^今日已发放 (.*)（不是本次触发）（(.*) 到期）$"),
     r"granted today \1 (not this run, expires \2)"),
    (re.compile(r"^今日已发放 (.*)（不是本次触发）$"), r"granted today \1 (not this run)"),
    (re.compile(r"^设备心跳已上报（上游 last_seen_at=(.*)）$"),
     r"device heartbeat reported (upstream last_seen_at=\1)"),
    (re.compile(r"^页面访问失败（HTTP (\d+)）$"), r"page visit failed (HTTP \1)"),
    (re.compile(r"^心跳失败（HTTP (\d+)）$"), r"heartbeat failed (HTTP \1)"),
    # 长句在前：短模式先匹配会把后半截（上游原因）当成纯变量吃掉。
    (re.compile(r"^需在网页端重新登录后重新导入凭据（上游 (.*)）$"),
     r"sign in on the web portal again and re-import the credential (upstream \1)"),
    (re.compile(r"^会话已不被上游信任，需在网页端重新登录后重新导入凭据（上游 (.*)）$"),
     r"session no longer trusted upstream, sign in on the web portal again and "
     r"re-import the credential (upstream \1)"),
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
    return _localize_en(message, code)


def localize_for(headers, message: str, code: str) -> str:
    """按请求头 `Accept-Language` 本地化（端点内自己拼响应体时用）。"""
    return localize(message, code, resolve_language(headers.get("accept-language")))


def _localize_en(message: str, code: str) -> str:
    """英文模式：整句词典 → 带变量模式 → 分句（`；` 拼接的复合文案）→ 码兜底。

    渠道会把受控短句用 `；` 拼成一句（心跳失败 + 重登提示 + 访问失败），整句
    匹配不到时逐段翻再拼回，否则复合句只能落到泛化兜底、丢掉全部信息。
    """
    phrase = _EN_PHRASES.get(message)
    if phrase is not None:
        return phrase
    for pattern, replacement in _EN_PATTERNS:
        matched = pattern.match(message)
        if matched:
            return matched.expand(replacement)
    if "；" in message:
        parts = [part.strip() for part in message.split("；") if part.strip()]
        return "; ".join(_localize_en(part, code) for part in parts)
    return _EN_BY_CODE.get(code, _FALLBACK_EN)
