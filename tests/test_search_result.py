"""公共 `date` 归一（`src/search_result.py`）与三端点输出一致性。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.main import build_app
from src.provider.base import Event, EventKind, Usage
from src.search_result import normalize_result_date, normalize_results
from tests.helpers.constants import SECRET


@pytest.mark.parametrize("date,expected", [
    ("2026-01-02", "2026-01-02"),
    ("", ""),
    (None, None),
    (20260102, None),
    ({"y": 2026}, None),
    (["2026-01-02"], None),
    (True, None),
])
def test_normalize_result_date(date, expected):
    assert normalize_result_date({"date": date}) == expected


def test_normalize_result_date_missing_key():
    assert normalize_result_date({"title": "T"}) is None


def test_normalize_results_skips_non_objects_and_fills_date():
    assert normalize_results(None) == []
    assert normalize_results([]) == []
    assert normalize_results([
        {"title": "a", "date": "2026-01-02"},
        "junk",
        {"title": "b", "date": 20260102},
        {"title": "c"},
    ]) == [
        {"title": "a", "date": "2026-01-02"},
        {"title": "b", "date": None},
        {"title": "c", "date": None},
    ]


class _DateProvider:
    """三个出口共用的上游替身：按固定构造输入返回各类 `date` 条目。"""

    id = "codebuddy"

    RESULTS = [
        {"title": "s", "url": "https://a", "snippet": "sn", "date": "2026-01-02"},
        {"title": "n", "url": "https://b", "snippet": "sn", "date": 20260102},
        {"title": "z", "url": "https://c", "snippet": "sn", "date": None},
        {"title": "m", "url": "https://d", "snippet": "sn"},
    ]

    async def search_web(self, credential_data, *, query, max_results=5,
                         allowed_domains=None, blocked_domains=None,
                         freshness=None):
        return {"provider": "p", "total_results": 4, "response_time_ms": 1,
                "results": [dict(item) for item in self.RESULTS]}

    async def stream_chat(self, credential_data, payload, model):
        yield Event(kind=EventKind.CONTENT, content="hi")
        yield Event(kind=EventKind.USAGE, usage=Usage(input_tokens=1, output_tokens=1))
        yield Event(kind=EventKind.FINISH, finish_reason="stop")

    async def fetch_url(self, credential_data, **kwargs):
        return {"url": kwargs.get("url", ""), "content": "", "content_type": "text/html"}

    async def probe_quota(self, credential_data):
        return None

    async def list_models(self, credential_data):
        return []

    async def refresh(self, credential_data):
        return credential_data

    async def aclose(self):
        return None


def _app(tmp_path, provider):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    app = build_app(settings, providers={"codebuddy": provider})
    app.state.credentials.add(provider="codebuddy",
                              credential_data={"bearer_token": "t1"})
    return app


def test_three_endpoints_agree_on_date(tmp_path):
    app = _app(tmp_path, _DateProvider())
    headers = {"Authorization": f"Bearer {app.state.api_keys.create('root')['api_key']}"}
    with TestClient(app) as client:
        tools_body = client.post("/v1/tools/search", headers=headers,
                                 json={"query": "q"}).json()
        alpha_body = client.post("/v1/alpha/search", headers=headers,
                                 json={"query": "q"}).json()
        responses_body = client.post("/v1/responses", headers=headers, json={
            "model": "glm-5.2@codebuddy", "input": "q",
            "tools": [{"type": "web_search"}]}).json()

    expected = ["2026-01-02", None, None, None]
    assert [item["date"] for item in tools_body["results"]] == expected
    assert [item["date"] for item in alpha_body["results"]] == expected
    assert [item["date"] for item in responses_body["output"][0]["results"]] == expected
