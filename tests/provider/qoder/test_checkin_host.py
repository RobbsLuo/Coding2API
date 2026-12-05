"""签到端点的区域主机选择（国内 openapi.qoder.com.cn / 国际 openapi.qoder.sh）。

上游 `88lin/workbuddy-auto-signin` 2026-12-02 起按区域选 base，端点路径同形：
`/sash/api/v1/me/campaigns` 与 `.../{id}/claim`。打错主机等于把凭证发给另一
区域的网关，故用 respx 断言实际请求主机（未匹配请求直接失败，不出网）。
"""

from __future__ import annotations

import httpx
import pytest
import respx

from src.provider.qoder import events as qoder_events
from src.provider.qoder.client import QoderClient
from tests.provider.qoder._support import campaign as _campaign
from tests.provider.qoder._support import campaigns as _campaigns
from tests.provider.qoder._support import cred

CN_HOST = "openapi.qoder.com.cn"
INTL_HOST = "openapi.qoder.sh"
CN_BASE = "https://openapi.qoder.com.cn"
INTL_BASE = "https://openapi.qoder.sh"


def _campaign_routes(base: str) -> tuple[respx.Route, respx.Route]:
    """在 `base` 上挂 campaigns / claim 两条路由（其余主机一律未匹配）。"""
    claim_path = qoder_events.EP_CAMPAIGN_CLAIM.format(campaign_id="abc-123")
    campaigns_route = respx.get(f"{base}{qoder_events.EP_CAMPAIGNS}").mock(
        return_value=httpx.Response(200, json=_campaigns(_campaign("abc-123"))))
    claim_route = respx.post(f"{base}{claim_path}").mock(
        return_value=httpx.Response(200, json={
            "status": "CLAIMED", "replayed": False, "benefit": {"amount": 100}}))
    return campaigns_route, claim_route


def _client() -> QoderClient:
    """不带 host 覆盖：生产装配形态，base 由凭证区域决定。"""
    return QoderClient(gateway="https://gateway.test")


@respx.mock
async def test_checkin_intl_credential_hits_openapi_qoder_sh():
    """intl 凭证的 campaigns + claim 都打 openapi.qoder.sh（不回退 CN）。"""
    campaigns_route, claim_route = _campaign_routes(INTL_BASE)

    result = await _client().checkin(cred(realm="intl", domain="qoder.com"))

    assert result.ok is True and result.credit == 100.0
    assert campaigns_route.called and claim_route.called
    for route in (campaigns_route, claim_route):
        assert route.calls.last.request.url.host == INTL_HOST


@respx.mock
async def test_checkin_cn_credential_hits_openapi_qoder_com_cn():
    """CN 对照：同一份代码仍打国内 base（防回退成 intl）。"""
    campaigns_route, claim_route = _campaign_routes(CN_BASE)

    result = await _client().checkin(cred(realm="cn", domain="qoder.com.cn"))

    assert result.ok is True and result.credit == 100.0
    for route in (campaigns_route, claim_route):
        assert route.calls.last.request.url.host == CN_HOST


@respx.mock
@pytest.mark.parametrize("overrides", [
    {"realm": "", "domain": ""},            # 区域缺失
    {"realm": "unknown", "domain": ""},     # 区域未知
], ids=["missing", "unknown"])
async def test_checkin_unknown_realm_falls_back_to_cn_base(overrides):
    """区域缺失/未知默认走 CN base：不抛异常、不静默改路由。"""
    campaigns_route, claim_route = _campaign_routes(CN_BASE)

    result = await _client().checkin(cred(**overrides))

    assert result.ok is True
    for route in (campaigns_route, claim_route):
        assert route.calls.last.request.url.host == CN_HOST


@respx.mock
async def test_checkin_explicit_host_override_wins_over_realm():
    """显式 host 是全局覆盖（测试 / 灰度），不被凭证区域改回。"""
    campaigns_route, claim_route = _campaign_routes("https://openapi.test")

    result = await QoderClient(
        host="https://openapi.test/", gateway="https://gateway.test",
    ).checkin(cred(realm="intl"))

    assert result.ok is True
    for route in (campaigns_route, claim_route):
        assert route.calls.last.request.url.host == "openapi.test"


def test_openapi_base_for_realms():
    """base 常量单一来源：区域 → openapi base，未知区域回落 CN。"""
    assert qoder_events.openapi_base_for("cn") == CN_BASE
    assert qoder_events.openapi_base_for("intl") == INTL_BASE
    assert qoder_events.openapi_base_for("") == CN_BASE
    assert qoder_events.openapi_base_for("unknown") == CN_BASE
