"""`captcha_bridge.claim_via_bridge`：失败必须带 kind，不能伪装成 None。"""

from __future__ import annotations

import json

import httpx
import pytest

from src.provider.raccoon import captcha_bridge

CLAIMED = {
    "status": "claimed",
    "already": False,
    "granted_points": 300,
    "available_points": 600,
    "expire_at": "2026-12-17T23:59:59+08:00",
}


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None)


async def test_new_client_is_async_client():
    client = captcha_bridge._new_client()
    assert isinstance(client, httpx.AsyncClient)
    await client.aclose()


async def test_claim_not_configured_is_explicit_failure():
    for url in ("", "   "):
        result = await captcha_bridge.claim_via_bridge(url, "139", "pw")
        assert not result.ok and result.kind == "unconfigured"


async def test_claim_posts_and_returns_result(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=CLAIMED)

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge(
        "http://bridge/", "13900000000", "pw")
    assert result.ok and result.granted_points == 300
    assert result.expire_at == CLAIMED["expire_at"]
    assert seen["url"] == "http://bridge/claim"
    assert seen["body"]["phone"] == "13900000000"
    assert seen["body"]["password"] == "pw"
    # 超时必须比总超时短，否则侧车内部还没放弃，外层先断了。
    assert seen["body"]["timeout"] < captcha_bridge.CLAIM_TIMEOUT


async def test_claim_success_ignores_bad_fields(monkeypatch):
    """bool / 字符串积分与迟到到期时间都不能被当成有效值。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "status": "claimed", "granted_points": True,
            "expire_at": 123})

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge("http://bridge", "139", "pw")
    assert result.ok and result.granted_points is None
    assert result.expire_at is None


@pytest.mark.parametrize(("status", "body", "kind"), [
    (502, {"ok": False, "kind": "login_rejected", "error": "bad"}, "login_rejected"),
    (502, {"ok": False, "kind": "busy", "error": "busy", "code": 1000208}, "busy"),
    (400, {"ok": False, "error": "bad request"}, "rejected"),
    (503, {"ok": False, "error": "down"}, "internal"),
    (200, {"ok": False, "kind": "unavailable", "error": "no slider"}, "unavailable"),
])
async def test_claim_failures_carry_kind(monkeypatch, status, body, kind):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge("http://bridge", "139", "pw")
    assert not result.ok and result.kind == kind
    assert result.message


async def test_claim_business_code_is_preserved(monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"code": 1000208, "message": "busy"})

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge("http://bridge", "139", "pw")
    assert not result.ok and result.kind == "busy" and result.code == 1000208


@pytest.mark.parametrize("handler", [
    lambda _request: httpx.Response(200, json={"status": "failed"}),
    lambda _request: httpx.Response(200, json=[]),
    lambda _request: httpx.Response(200, text="not json"),
])
async def test_claim_malformed_success_or_body(monkeypatch, handler):
    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge(
        "http://bridge", "13900000000", "pw")
    assert not result.ok and result.kind in {"internal", "rejected"}


async def test_claim_network_error_carries_unreachable(monkeypatch):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(captcha_bridge, "_new_client", lambda: _client(handler))
    result = await captcha_bridge.claim_via_bridge(
        "http://bridge", "13900000000", "pw")
    assert not result.ok and result.kind == "unreachable"


def test_number_and_integer_reject_bool_and_garbage():
    assert captcha_bridge._number(3) == 3.0
    assert captcha_bridge._number(True) is None
    assert captcha_bridge._number("3") is None
    assert captcha_bridge._integer("1000201") == 1000201
    assert captcha_bridge._integer(True) is None
    assert captcha_bridge._integer("x") is None


def test_failure_defaults_by_status():
    rejected = captcha_bridge._failure({}, 400)
    internal = captcha_bridge._failure({}, 503)
    assert rejected.kind == "rejected" and rejected.message == "HTTP 400"
    assert internal.kind == "internal" and internal.code is None
    assert captcha_bridge._failure({"code": 1000201}, 400).kind == "captcha_failed"
    assert captcha_bridge._failure({"code": 1000207}, 400).kind == "expired"
