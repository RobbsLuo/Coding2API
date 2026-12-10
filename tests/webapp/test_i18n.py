"""后端提示文案中英切换（`src/webapp/i18n.py` + 异常处理器）的测试。"""

from __future__ import annotations

import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.compat.openai.request import InvalidRequest
from src.webapp.handlers import register_exception_handlers
from src.webapp.i18n import localize, localize_for, resolve_language

_CJK = re.compile(r"[\u4e00-\u9fff]")


def test_resolve_language_defaults_to_zh():
    assert resolve_language(None) == "zh"
    assert resolve_language("") == "zh"


def test_resolve_language_picks_first_known():
    assert resolve_language("en-US,en;q=0.9") == "en"
    assert resolve_language("zh-CN,zh;q=0.9") == "zh"
    # 前置空段/未知语言跳过，继续找下一个可识别项
    assert resolve_language(",fr-FR,en-GB") == "en"


def test_resolve_language_unknown_falls_back_to_zh():
    assert resolve_language("fr-FR") == "zh"


def test_localize_zh_passthrough():
    assert localize("一次最多导入 20 条", "invalid_request", "zh") == "一次最多导入 20 条"


def test_localize_en_keeps_ascii_message():
    assert localize("invalid request", "invalid_request", "en") == "invalid request"


def test_localize_en_translates_known_code():
    assert localize("一次最多导入 20 条", "invalid_request", "en") == "invalid request"
    assert localize("原因", "service_paused", "en") == "service paused"


def test_localize_en_translates_controlled_phrases():
    """渠道签到结果是受控整句（无错误码），按原文精确替换为英文。"""
    assert localize("签到成功", "checkin_failed", "en") == "checked in"
    assert localize("今天已签到", "checkin_failed", "en") == "already checked in today"
    assert localize("签到失败（HTTP 429）", "checkin_failed", "en") == "check-in failed (HTTP 429)"
    assert localize("签到失败：rate_limited", "checkin_failed", "en") == (
        "check-in failed: rate_limited")
    assert localize("流水查询失败（HTTP 502）", "checkin_failed", "en") == (
        "credit query failed (HTTP 502)")
    assert localize("领取被拒（daily_limit）", "checkin_failed", "en") == (
        "claim rejected (daily_limit)")
    # 中文模式与纯英文文案原样返回
    assert localize("签到成功", "checkin_failed", "zh") == "签到成功"
    assert localize("ok", "checkin_failed", "en") == "ok"


def test_localize_en_unknown_code_falls_back():
    assert localize("含中文的未知错误", "totally_unknown", "en") == "request failed"


def test_localize_en_success_code_does_not_report_failure():
    """成功分支的错误码不能回 "check-in failed"（语义反了）。"""
    assert localize("渠道新增的成功文案", "checkin_succeeded", "en") == (
        "check-in finished")
    assert localize("渠道新增的失败文案", "checkin_failed", "en") == "check-in failed"
    assert localize("渠道新增的上报文案", "activity_succeeded", "en") == (
        "activity reported")
    assert localize("渠道新增的上报失败", "activity_failed", "en") == (
        "activity report failed")
    assert localize("凭证已被他人修改", "credential_conflict", "en") == (
        "credential was modified by someone else, refresh and retry")


def test_localize_en_checkin_success_phrases():
    """各渠道的签到成功文案必须译出，不能落到错误码兜底。"""
    cases = {
        "今日已签到": "already checked in today",
        "今日已签到（上游幂等，余额未变化）":
            "already checked in today (upstream is idempotent, balance unchanged)",
        "今日已签到（每日积分已领取）":
            "already checked in today (daily credits claimed)",
        "签到成功（活动响应异常）": "checked in (unexpected campaign response)",
        "今日暂无可领取的签到奖励": "no check-in reward to claim today",
        "签到成功，领到 5 积分": "checked in, earned 5 credits",
        "签到成功 +5": "checked in +5",
        "每日积分 +3（2026-01-01 到期）": "daily credits +3 (expires 2026-01-01)",
        "每日积分 +3": "daily credits +3",
        "今日已发放 3（不是本次触发）": "granted today 3 (not this run)",
        "今日已发放 3（不是本次触发）（2026-01-01 到期）":
            "granted today 3 (not this run, expires 2026-01-01)",
    }
    for message, expected in cases.items():
        assert localize(message, "checkin_succeeded", "en") == expected


def test_localize_en_daily_claim_failure_phrases():
    """每日领取的新失败 / 手动提示必须译出，不能落到错误码兜底。"""
    cases = {
        "需在网页端手动领取每日积分（自动领取被安全验证拦截）":
            "claim today's daily credits manually on the web portal "
            "(automatic claim is blocked by verification)",
        "需在网页端手动领取每日积分（未配置自动领取侧车或凭证未存手机号/密码）":
            "claim today's daily credits manually on the web portal "
            "(no sidecar or no phone/password stored)",
        "侧车登录被上游拒绝，今日不再自动尝试；请在网页端重新登录后再试":
            "the sidecar login was rejected upstream; no more automatic attempts today. "
            "Sign in on the web portal again and retry",
        "侧车登录被上游拒绝，需在网页端重新登录后再试":
            "the sidecar login was rejected upstream; sign in on the web portal again "
            "and retry",
        "今日自动领取尝试次数已用完，需在网页端手动领取":
            "automatic claim attempts for today are used up; claim manually on the "
            "web portal",
        "今日每日积分不可领取（expired）":
            "today's daily credits cannot be claimed (expired)",
        "每日积分领取失败（HTTP 502），稍后重试":
            "daily credit claim failed (HTTP 502), try again later",
        "每日积分领取失败，稍后重试":
            "daily credit claim failed, try again later",
        "领取准备响应格式异常，稍后重试":
            "unexpected daily-claim preparation response, try again later",
        "领取响应格式异常，稍后重试":
            "unexpected daily-claim response, try again later",
    }
    for message, expected in cases.items():
        assert localize(message, "checkin_failed", "en") == expected
    assert localize("每日积分领取繁忙（上游系统繁忙），稍后重试",
                    "checkin_failed", "en") == (
        "daily credit claim is busy upstream, try again later")
    assert localize("领取侧车失败（browser down），稍后重试",
                    "checkin_failed", "en") == (
        "claim sidecar failed (browser down), try again later")
    # reason 是变量，按原文回填（与其它模式一致）
    assert localize("每日积分领取失败：领取凭证已失效，稍后重试",
                    "checkin_failed", "en") == (
        "daily credit claim failed: 领取凭证已失效, try again later")


def test_localize_en_activity_phrases():
    """活跃上报的渠道文案（含 `；` 拼接的复合句）逐段译出。"""
    assert localize("无法确定账号 userId（凭证与 token 均无）", "activity_failed", "en") == (
        "cannot determine the account userId (neither credential nor token)")
    assert localize("需在网页端重新登录后重新导入凭据", "activity_failed", "en") == (
        "sign in on the web portal again and re-import the credential")
    assert localize("会话已不被上游信任，需在网页端重新登录后重新导入凭据（上游 suspicious）",
                    "activity_failed", "en") == (
        "session no longer trusted upstream, sign in on the web portal again and "
        "re-import the credential (upstream suspicious)")
    assert localize("心跳失败（HTTP 400）；需在网页端重新登录后重新导入凭据",
                    "activity_failed", "en") == (
        "heartbeat failed (HTTP 400); "
        "sign in on the web portal again and re-import the credential")
    assert localize("页面访问已上报；设备心跳已上报", "activity_succeeded", "en") == (
        "page visit reported; device heartbeat reported")
    assert localize("设备心跳已上报（上游 last_seen_at=2026-01-01T00:00:00Z）",
                    "activity_succeeded", "en") == (
        "device heartbeat reported (upstream last_seen_at=2026-01-01T00:00:00Z)")
    assert localize("页面访问失败（HTTP 502）", "activity_failed", "en") == (
        "page visit failed (HTTP 502)")
    assert localize("心跳响应格式异常", "activity_failed", "en") == (
        "unexpected heartbeat response")
    assert localize("页面访问响应格式异常", "activity_failed", "en") == (
        "unexpected page-visit response")
    assert localize("已上报一条对话事件", "activity_succeeded", "en") == (
        "one conversation event reported")


def test_localize_for_uses_accept_language():
    """端点内自己拼响应体时按请求头定语言（缺省中文）。"""
    assert localize_for({"accept-language": "en-US"}, "凭证已被他人修改",
                        "credential_conflict") == (
        "credential was modified by someone else, refresh and retry")
    assert localize_for({}, "凭证已被他人修改", "credential_conflict") == (
        "凭证已被他人修改")


def _client_raising(message: str) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def _boom():  # pragma: no cover - 由路由调用
        raise InvalidRequest(message)

    return TestClient(app, raise_server_exceptions=False)


def test_handler_english_response_has_no_cjk():
    response = _client_raising("一次最多导入 20 条").get(
        "/boom", headers={"Accept-Language": "en-US"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert not _CJK.search(response.json()["error"]["message"])


def test_handler_chinese_response_keeps_chinese():
    response = _client_raising("一次最多导入 20 条").get(
        "/boom", headers={"Accept-Language": "zh-CN"})
    assert response.json()["error"]["message"] == "一次最多导入 20 条"
