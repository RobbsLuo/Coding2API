"""验证码侧车 HTTP 契约：求解成败必须显式，不得返回假参数。"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from bridge.raccoon_captcha import server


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


def test_solve_validates_payload(client):
    assert client.post("/solve", json={}).status_code == 400
    assert client.post("/solve", json={"access_token": "t"}).status_code == 400


def test_solve_without_playwright_is_502(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: False)
    response = client.post("/solve", json={"access_token": "t", "claim_token": "c"})
    assert response.status_code == 502


def test_solve_returns_captcha_param(monkeypatch, client):
    async def fake_solve(token, claim_token):
        assert (token, claim_token) == ("t", "c")
        return "SOLVED"

    monkeypatch.setattr(server, "_playwright_available", lambda: True)
    monkeypatch.setattr(server, "solve_claim_captcha", fake_solve)
    response = client.post("/solve", json={"access_token": "t", "claim_token": "c"})
    assert response.status_code == 200
    assert response.json() == {"captcha_param": "SOLVED"}


def test_solve_timeout_and_errors(monkeypatch, client):
    monkeypatch.setattr(server, "_playwright_available", lambda: True)

    async def slow(_token, _claim):
        await asyncio.sleep(0.2)

    monkeypatch.setattr(server, "DEFAULT_TIMEOUT", 0.05)
    monkeypatch.setattr(server, "solve_claim_captcha", slow)
    response = client.post("/solve", json={"access_token": "t", "claim_token": "c"})
    assert response.status_code == 504

    async def unavailable(_token, _claim):
        raise server.CaptchaUnavailable("blocked")

    monkeypatch.setattr(server, "solve_claim_captcha", unavailable)
    assert client.post("/solve", json={
        "access_token": "t", "claim_token": "c"}).status_code == 502

    async def broken(_token, _claim):
        raise server.SolverError("boom")

    monkeypatch.setattr(server, "solve_claim_captcha", broken)
    assert client.post("/solve", json={
        "access_token": "t", "claim_token": "c"}).status_code == 502


def test_concurrency_env_falls_back_on_bad_value(monkeypatch):
    monkeypatch.setenv("RACCOON_CAPTCHA_CONCURRENCY", "not-a-number")
    assert server._max_concurrency() == 1
