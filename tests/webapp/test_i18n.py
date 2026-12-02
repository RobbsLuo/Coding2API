"""后端提示文案中英切换（`src/webapp/i18n.py` + 异常处理器）的测试。"""

from __future__ import annotations

import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.compat.openai.request import InvalidRequest
from src.webapp.handlers import register_exception_handlers
from src.webapp.i18n import localize, resolve_language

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
