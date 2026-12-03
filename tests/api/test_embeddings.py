"""`POST /v1/embeddings` 端到端：鉴权、形状、错误口径、统计与模型目录。

上游替身（`EmbeddingProvider`）只实现向量接口；chat 替身照旧只有
`stream_chat`——用来验证「没声明 create_embeddings 的渠道不当候选」。
"""

from __future__ import annotations

import base64
import struct

import pytest
from fastapi.testclient import TestClient

from src.config import Settings
from src.main import build_app
from src.provider.base import ErrKind, Model
from src.provider.trae.events import UpstreamProtocolViolation
from tests.helpers.constants import SECRET

VECTOR = [0.1, -0.2, 0.3]


class RejectedModel(Exception):
    """上游「不认识这个模型」的替身：`kind()` → INVALID（与真渠道同口径）。"""

    def kind(self):
        return ErrKind.INVALID


class EmbeddingProvider:
    """向量替身：`fail_with` 非空时抛它，否则按 `input` 条数回等长向量。"""

    id = "zen"
    # 可选能力标记：路由只看它（不看 `create_embeddings` 存不存在）。
    supports_embeddings = True

    def __init__(self) -> None:
        self.calls: list[tuple[dict, dict, str]] = []
        self.fail_with: Exception | None = None
        self.payload: list[dict] | None = None

    async def create_embeddings(self, credential_data, payload, model):
        self.calls.append((credential_data, payload, model))
        if self.fail_with is not None:
            raise self.fail_with
        self.payload = payload
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": index, "embedding": VECTOR}
                     for index, _ in enumerate(payload["input"])],
            "model": model,
            "usage": {"prompt_tokens": 3, "total_tokens": 3},
        }

    async def list_models(self, _credential_data):
        return [Model(id="emb", name="Emb", model_type="embedding"),
                Model(id="glm-5.3", name="GLM 5.3")]

    def import_credential(self, raw):
        if not raw.get("accessToken"):
            raise UpstreamProtocolViolation("credential missing accessToken")
        return dict(raw)

    def classify(self, status, body=b""):
        return ErrKind.OTHER


@pytest.fixture()
def client(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root")
    provider = EmbeddingProvider()
    app = build_app(settings, providers={"zen": provider})
    with TestClient(app) as test_client:
        test_client.provider = provider
        yield test_client


def _key(app, *, quota: str = "") -> dict[str, str]:
    app.state.credentials.add(provider="zen", credential_data={"accessToken": "a"})
    created = app.state.api_keys.create("root", "test", quota=quota)
    return {"Authorization": f"Bearer {created['api_key']}"}


def _events(app) -> list[dict]:
    """直接读明细表（绕开 StatsQuery 的聚合口径，只断言落库的行）。"""
    rows = app.state.services.key_usage._db.connect().execute(  # noqa: SLF001
        "SELECT model, ok, error_type, input_tokens, output_tokens FROM usage_events "
        "ORDER BY ts, rowid").fetchall()
    return [dict(row) for row in rows]


def _body(**overrides):
    payload = {"model": "emb", "input": ["a", "b"]}
    payload.update(overrides)
    return payload


def test_embeddings_requires_key(client):
    response = client.post("/v1/embeddings", json=_body())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_embeddings_returns_vectors(client):
    headers = _key(client.app)
    response = client.post("/v1/embeddings", headers=headers, json=_body())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "list"
    assert len(body["data"]) == 2
    for index, item in enumerate(body["data"]):
        assert item["index"] == index
        assert isinstance(item["embedding"], list)
        assert all(isinstance(value, float) for value in item["embedding"])
    assert body["usage"]["prompt_tokens"] > 0


def test_embeddings_base64_encoding_matches_float(client):
    """`encoding_format=base64` → 200，向量为 base64 字符串，可无损还原。"""
    headers = _key(client.app)
    floats = client.post("/v1/embeddings", headers=headers, json=_body())
    assert floats.status_code == 200, floats.text
    expected = [item["embedding"] for item in floats.json()["data"]]
    upstream_float_payload = dict(client.provider.payload)

    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(encoding_format="base64"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["object"] == "list" and body["model"] == "emb"
    for index, item in enumerate(body["data"]):
        assert item["index"] == index and item["object"] == "embedding"
        raw = base64.b64decode(item["embedding"])
        assert len(raw) == len(expected[index]) * 4
        assert list(struct.unpack(f"<{len(expected[index])}f", raw)) \
            == list(struct.unpack(f"<{len(expected[index])}f",
                                  struct.pack(f"<{len(expected[index])}f",
                                              *expected[index])))
    # 上游请求体不含 base64：始终按 float 取回，网关侧才编码
    assert client.provider.payload["encoding_format"] == "float"
    assert client.provider.payload == upstream_float_payload


def test_embeddings_rejects_unknown_encoding_with_actionable_message(client):
    """非法 encoding_format → 400，且 error.message 列出 float 与 base64。"""
    headers = _key(client.app)
    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(encoding_format="pyshort"))
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "float" in error["message"] and "base64" in error["message"]


def test_embeddings_single_string_input(client):
    headers = _key(client.app)
    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(input="solo"))
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]) == 1
    # 上游收到的已归一成数组（单字符串在入口就归一，不让各渠道各写一份）
    assert client.provider.payload["input"] == ["solo"]


def test_embeddings_records_usage_once(client):
    headers = _key(client.app)
    assert client.post("/v1/embeddings", headers=headers,
                       json=_body()).status_code == 200
    rows = [row for row in _events(client.app) if row["model"] == "emb"]
    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 3
    assert rows[0]["ok"] == 1
    assert rows[0]["error_type"] is None


@pytest.mark.parametrize(("payload", "fragment"), [
    ({"input": ["a"]}, "model is required"),
    ({"model": "emb"}, "input must be a string"),
    ({"model": "emb", "input": []}, "must not be an empty array"),
    ({"model": "emb", "input": ["a", ""]}, "must not be an empty string"),
    ({"model": "emb", "input": [1]}, "input[0] must be a string"),
    ({"model": "emb", "input": "a", "stream": True}, "stream is not supported"),
    ({"model": "emb", "input": "a", "encoding_format": "pyshort"},
     "encoding_format"),
    ({"model": "emb", "input": "a", "encoding_format": 1},
     "encoding_format"),
    ({"model": "emb", "input": "a", "dimensions": 0}, "positive integer"),
    ({"model": "emb", "input": "a", "dimensions": "8"}, "positive integer"),
    ({"model": "  ", "input": "a"}, "model is required"),
])
def test_embeddings_rejects_bad_shape(client, payload, fragment):
    headers = _key(client.app)
    response = client.post("/v1/embeddings", headers=headers, json=payload)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert fragment in error["message"]
    assert client.provider.calls == []


def test_embeddings_rejects_uncovered_model(client):
    """渠道没声明向量能力 → 404 `model_not_found`（不是 500，也不是白打一轮上游）。

    替身故意实现了 `create_embeddings` 但不声明 `supports_embeddings`：证明
    能力判据是显式标记，不是方法存在性（否则补个桩就静默变成可路由）。
    与 `GET /v1/models/{id}` 同口径：同一个模型在两个出口不能一个 404 一个 400，
    否则 RAG 客户端的 SDK 会去改请求体而不是换模型。
    """
    headers = _key(client.app)

    class ChatOnly:
        id = "kilo"

        async def stream_chat(self, *_args, **_kwargs):
            yield None

        async def create_embeddings(self, *_args, **_kwargs):
            """有桩但未声明能力 → 仍不当候选（不再靠方法存在性猜）。"""
            raise AssertionError("should never be called")

    client.app.state.services.executor._deps.providers["kilo"] = ChatOnly()
    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(model="emb@kilo"))
    assert response.status_code == 404, response.text
    error = response.json()["error"]
    assert error["code"] == "model_not_found" and error["status"] == 404
    assert "not available for embeddings" in error["message"]
    assert client.provider.calls == []


def test_embeddings_unknown_model_is_404(client):
    """不存在的渠道 → 404 `model_not_found`（与 `GET /v1/models/{id}` 同口径）。"""
    headers = _key(client.app)
    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(model="emb@nope"))
    assert response.status_code == 404, response.text
    error = response.json()["error"]
    assert error["code"] == "model_not_found" and error["status"] == 404
    assert "emb@nope" in error["message"]
    assert client.provider.calls == []


def test_embeddings_model_absent_from_catalog_is_404(client):
    """目录已就绪但没有任何渠道登记它 → 404（不白打一轮上游）。"""
    headers = _key(client.app)
    client.app.state.services.model_aliases["zen"] = {"emb": "emb"}
    response = client.post("/v1/embeddings", headers=headers,
                           json=_body(model="no-such-model"))
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "model_not_found"
    assert client.provider.calls == []


def test_embeddings_upstream_rejection_maps_to_404(client):
    """上游拒绝该模型（INVALID）→ 404 `model_not_found`，且不冷却凭证。"""
    headers = _key(client.app)
    client.provider.fail_with = RejectedModel("model not found")
    response = client.post("/v1/embeddings", headers=headers, json=_body())
    assert response.status_code == 404, response.text
    error = response.json()["error"]
    assert error["code"] == "model_not_found" and error["status"] == 404
    # 只给受控标识（异常类名），上游正文绝不回显
    assert error["message"].startswith("model not found: emb")
    assert "boom" not in error["message"]
    rows = _events(client.app)
    assert [row["error_type"] for row in rows] == ["invalid_request"]


def test_embeddings_exhausted_credentials_is_503(client):
    """不可分类的上游故障 → 轮换耗尽后 503（不出现裸 500 栈）。"""
    headers = _key(client.app)
    client.provider.fail_with = RuntimeError("boom")
    response = client.post("/v1/embeddings", headers=headers, json=_body())
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "no_healthy_credential"


def test_embeddings_quota_exceeded_is_429(client):
    """Key 配额超限 → 429，且不消耗任何上游调用。"""
    headers = _key(client.app, quota='{"daily_requests": 1}')
    assert client.post("/v1/embeddings", headers=headers,
                       json=_body()).status_code == 200
    client.provider.calls.clear()
    response = client.post("/v1/embeddings", headers=headers, json=_body())
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "quota_exceeded"
    assert client.provider.calls == []


def test_models_marks_embedding_type(client):
    """`/v1/models` 给 embedding 条目带 `type`，chat 条目不带（保持原形状）。"""
    headers = _key(client.app)
    client.app.state.model_list_cache["zen"] = {
        "emb": Model(id="emb", name="Emb", model_type="embedding"),
        "glm-5.3": Model(id="glm-5.3", name="GLM 5.3"),
    }
    response = client.get("/v1/models", headers=headers)
    assert response.status_code == 200, response.text
    entries = {item["id"]: item for item in response.json()["data"]}
    assert entries["emb"]["type"] == "embedding"
    chat_entry = next(item for item in entries.values() if item["id"] != "emb")
    assert "type" not in chat_entry


def test_models_hides_embedding_of_channel_without_credentials(client):
    """幽灵模型 0 条：没可用凭证的渠道不出现它的 embedding 模型。"""
    headers = _key(client.app)
    client.app.state.model_list_cache["ghost"] = {
        "ghost-emb": Model(id="ghost-emb", name="Ghost Emb",
                           model_type="embedding"),
    }
    response = client.get("/v1/models", headers=headers)
    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["data"]]
    assert "ghost-emb" not in ids
