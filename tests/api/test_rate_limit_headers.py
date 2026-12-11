"""出口 `x-ratelimit-*` 三件套（COD-195）：真实装配下按 Key 配额发头。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from src.auth.session import create_session_token
from src.config import Settings
from src.main import build_app
from tests.helpers.constants import SECRET
from tests.helpers.events import GOOD_EVENTS
from tests.helpers.providers import ScriptedProvider

LIMIT = "x-ratelimit-limit-requests"
REMAINING = "x-ratelimit-remaining-requests"
RESET = "x-ratelimit-reset-requests"


def _app(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"trae": ScriptedProvider([GOOD_EVENTS])})
    app.state.credentials.add(provider="trae", credential_data={"accessToken": "a"})
    return app


def _key_headers(app, quota) -> dict:
    created = app.state.api_keys.create("root", quota=json.dumps(quota))
    return {"Authorization": f"Bearer {created['api_key']}"}


def _chat(client, headers, *, stream=False):
    return client.post("/v1/chat/completions", headers=headers,
                       json={"messages": [{"role": "user", "content": "hi"}],
                             **({"stream": True} if stream else {})})


def test_rpm_key_emits_same_window_headers_stream_and_nonstream(tmp_path):
    """非流式与流式同源同窗口：limit 固定、remaining 随每次请求递减、无负值。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        headers = _key_headers(app, {"rpm": 2})
        first = _chat(client, headers)
        second = _chat(client, headers, stream=True)
        blocked = _chat(client, headers)
    assert first.status_code == 200
    assert first.headers[LIMIT] == "2"
    assert first.headers[REMAINING] == "1"
    assert first.headers[RESET].endswith("s")
    assert second.status_code == 200
    assert second.headers[LIMIT] == "2"
    assert second.headers[REMAINING] == "0"
    # 超限的失败响应不带这三个头（Retry-After 语义不变）
    assert blocked.status_code == 429
    for name in (LIMIT, REMAINING, RESET):
        assert name not in blocked.headers
    assert int(blocked.headers["Retry-After"]) >= 1


def test_daily_quota_key_reports_daily_window(tmp_path):
    """只配当日请求数：limit 是当日上限，remaining 取同一份当日聚合。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        headers = _key_headers(app, {"daily_requests": 10})
        first = _chat(client, headers)
    assert first.status_code == 200
    assert first.headers[LIMIT] == "10"
    assert first.headers[REMAINING] == "10"     # 本次请求的用量行还没落库
    assert first.headers[RESET].endswith("s")


def test_unlimited_key_gets_no_headers(tmp_path):
    """配额全关（或只配 token/并发）：行为与改动前一致，不发这三个头。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        plain = _chat(client, _key_headers(app, {}))
        tpm_only = _chat(client, _key_headers(app, {"tpm": 100_000}))
    for response in (plain, tpm_only):
        assert response.status_code == 200
        for name in (LIMIT, REMAINING, RESET):
            assert name not in response.headers


def test_playground_session_gets_no_headers(tmp_path):
    """无 API Key 的 Playground 会话：即便配了用户配额也不发（避免假数字）。"""
    app = _app(tmp_path)
    app.state.user_repo.set_policy("root", allowed_models="",
                                   quota=json.dumps({"rpm": 5}))
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("root", SECRET))
        response = client.post("/api/playground/chat/completions",
                               json={"messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 200
    for name in (LIMIT, REMAINING, RESET):
        assert name not in response.headers
