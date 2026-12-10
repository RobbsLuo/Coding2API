"""领取侧车 HTTP 契约：失败必须显式且带 kind，不得返回假结果。"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from bridge.raccoon_captcha import server

CLAIMED = {
    "status": "claimed",
    "already": False,
    "granted_points": 300,
    "available_points": 600,
    "expire_at": "2026-12-17T23:59:59+08:00",
}


@pytest.fixture
def client():
    return TestClient(server.app)


def test_healthz_reports_missing_playwright(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: False)
    response = client.get("/healthz")
    assert response.status_code == 503


def test_healthz_ok(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: True)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.text == "ok"


def test_claim_validates_payload(client):
    for payload in ({}, {"phone": "139"},
                    {"phone": "", "password": "pw"},
                    {"phone": "139", "password": ""}):
        response = client.post("/claim", json=payload)
        assert response.status_code == 400
        assert response.json()["ok"] is False
        assert response.json()["kind"] == "bad_request"


def test_claim_without_playwright_is_unavailable(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: False)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 502
    assert response.json()["kind"] == "unavailable"


def test_claim_returns_result(monkeypatch, client):
    async def fake_claim(phone, password):
        assert (phone, password) == ("139", "pw")
        return CLAIMED

    monkeypatch.setattr(server, "_playwright_available", lambda: True)
    monkeypatch.setattr(server, "claim_daily_points", fake_claim)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 200
    assert response.json() == {"ok": True, **CLAIMED}


def test_claim_timeout_and_errors(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: True)

    async def slow(_phone, _password):
        await asyncio.sleep(0.2)

    monkeypatch.setattr(server, "DEFAULT_TIMEOUT", 0.05)
    monkeypatch.setattr(server, "claim_daily_points", slow)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 504
    assert response.json()["kind"] == "timeout"

    async def login_rejected(_phone, _password):
        raise server.LoginRejected("bad password")

    monkeypatch.setattr(server, "claim_daily_points", login_rejected)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 502
    assert response.json()["kind"] == "login_rejected"

    async def claim_rejected(_phone, _password):
        raise server.ClaimRejected("busy", 1000208, "busy")

    monkeypatch.setattr(server, "claim_daily_points", claim_rejected)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 502
    assert response.json() == {"ok": False, "kind": "busy",
                               "error": "busy", "code": 1000208}

    async def unavailable(_phone, _password):
        raise server.CaptchaUnavailable("blocked")

    monkeypatch.setattr(server, "claim_daily_points", unavailable)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 502
    assert response.json()["kind"] == "unavailable"

    async def broken(_phone, _password):
        raise server.SolverError("boom")

    monkeypatch.setattr(server, "claim_daily_points", broken)
    response = client.post("/claim", json={"phone": "139", "password": "pw"})
    assert response.status_code == 502
    assert response.json()["kind"] == "internal"


def test_timeout_clamping(monkeypatch):
    assert server._timeout_of({}) == server.DEFAULT_TIMEOUT
    assert server._timeout_of({"timeout": 1}) == 5.0
    assert server._timeout_of({"timeout": 999}) == server.MAX_TIMEOUT
    assert server._timeout_of({"timeout": True}) == server.DEFAULT_TIMEOUT


def test_concurrency_env_falls_back_on_bad_value(monkeypatch):
    monkeypatch.setenv("RACCOON_CAPTCHA_CONCURRENCY", "not-a-number")
    assert server._max_concurrency() == 1
