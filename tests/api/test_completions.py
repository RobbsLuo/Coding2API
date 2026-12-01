"""legacy 出口 `/v1/completions` 端到端：鉴权、形状、流式与校验。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.main import build_app
from tests.helpers.constants import SECRET
from tests.helpers.events import TRAE_GOOD
from tests.helpers.providers import ScriptedProvider


@pytest.fixture()
def client(tmp_path):
    """带脚本化 trae 上游的 app（记录指令复用 chat 出口的替身）。"""
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"trae": ScriptedProvider([TRAE_GOOD])})
    with TestClient(app) as test_client:
        yield test_client


def _key(app) -> dict[str, str]:
    app.state.credentials.add(provider="trae", credential_data={"accessToken": "a"})
    created = app.state.api_keys.create("root", "test")
    return {"Authorization": f"Bearer {created['api_key']}"}


def test_completions_requires_key(client):
    response = client.post("/v1/completions", json={"prompt": "hi"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_completions_returns_text_completion(client):
    headers = _key(client.app)
    response = client.post("/v1/completions", headers=headers,
                           json={"prompt": "hi", "max_tokens": 16, "model": "glm-5.2"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "text_completion"
    assert body["choices"][0]["text"] == "hi"
    assert "message" not in body["choices"][0]
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["choices"][0]["logprobs"] is None
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        assert key in body["usage"]


def test_completions_stream_frames(client):
    headers = _key(client.app)
    response = client.post("/v1/completions", headers=headers,
                           json={"prompt": "hi", "stream": True, "model": "glm-5.2"})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    text = response.text
    frames = [json.loads(line[6:]) for line in text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    assert frames
    assert {frame["object"] for frame in frames} == {"text_completion"}
    assert "".join(frame["choices"][0]["text"] for frame in frames
                   if frame["choices"]).startswith("hi")
    assert text.rstrip().endswith("data: [DONE]")


def test_completions_rejects_legacy_only_semantics(client):
    headers = _key(client.app)
    response = client.post("/v1/completions", headers=headers,
                           json={"prompt": "hi", "echo": True})
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_request"
    assert "echo is not supported" in response.json()["error"]["message"]


def test_completions_accepts_prompt_array(client):
    headers = _key(client.app)
    response = client.post("/v1/completions", headers=headers,
                           json={"prompt": ["hi", "there"], "model": "glm-5.2"})
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["text"] == "hi"
