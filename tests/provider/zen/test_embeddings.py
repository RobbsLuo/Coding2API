"""`ZenClient.create_embeddings`：端点选择、透传形状、错误与协议违规。"""

from __future__ import annotations

import json

import httpx
import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.zen.client import EP_EMBEDDINGS, PAID_API_ROOT, UpstreamHTTPError
from tests.provider.zen._support import client as _client

pytestmark = pytest.mark.real_upstream("zen")

BODY = {"object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
        "usage": {"prompt_tokens": 2, "total_tokens": 2}}


async def test_create_embeddings_posts_normalized_input():
    """免费档打 `/zen/v1/embeddings`，`input` 原样数组、`stream` 不转发。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=BODY)

    result = await _client(handler).create_embeddings(
        {"input": ["a", "b"], "stream": True}, "text-embedding-3-small")
    assert result == BODY
    assert seen[0].url.path == EP_EMBEDDINGS
    assert json.loads(seen[0].content) == {"input": ["a", "b"],
                                          "model": "text-embedding-3-small"}
    # 匿名档不带自己的 Key（Authorization 只由测试替身的连接池默认头提供）
    assert seen[0].headers["authorization"] != "Bearer sk-x"


async def test_create_embeddings_paid_root_and_auth():
    """带 Key = 付费档：换到 `/inference/openai/v1` 并带 Bearer。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=BODY)

    await _client(handler).create_embeddings({"input": ["a"]}, "emb", "sk-1")
    assert seen[0].url.path == f"{PAID_API_ROOT}/embeddings"
    assert seen[0].headers["Authorization"] == "Bearer sk-1"


async def test_create_embeddings_maps_upstream_errors():
    """非 2xx 抛 `UpstreamHTTPError`（带 Retry-After 线索），由 executor 分类。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"},
                              json={"error": {"message": "slow down"}})

    with pytest.raises(UpstreamHTTPError) as caught:
        await _client(handler).create_embeddings({"input": ["a"]}, "emb")
    assert caught.value.status == 429
    assert caught.value.retry_after_seconds == 7


@pytest.mark.parametrize("payload", [
    {"not": "json"},
    {"data": "not-a-list"},
])
async def test_create_embeddings_rejects_bad_upstream_shape(payload):
    """上游形状不符（非 JSON / 缺 data 数组）：协议违规而不是 200 空响应。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        if payload == {"not": "json"}:
            return httpx.Response(200, text="not-json")
        return httpx.Response(200, json=payload)

    with pytest.raises(UpstreamProtocolViolation):
        await _client(handler).create_embeddings({"input": ["a"]}, "emb")
