"""OpenAI Embeddings 入站解析（`POST /v1/embeddings`，非流式）。

只做**形状校验与归一**，不发请求：`input` 单字符串归一成单元素列表、显式
拒绝 `stream=true` 与 `encoding_format=base64`（上游本仓只透传 float 向量，
接了 base64 等于把「上游可能不支持」变成运行期 500）。与 chat 出口同一套
错误口径：任何不合规都抛 `InvalidRequest` → 400 `invalid_request`。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .request import ChatRequest, InvalidRequest

# 上游 embeddings 的 `encoding_format` 取值。只放通 float：本项目透传上游
# JSON，base64 需要额外的编解码契约，而上游是否支持并不统一（Zen 未声明）。
SUPPORTED_ENCODING_FORMATS = frozenset({"float"})


@dataclass(slots=True)
class EmbeddingRequest:
    """归一后的 embedding 请求（`inputs` 恒为非空字符串列表）。"""

    model: str
    inputs: list[str]
    encoding_format: str
    dimensions: int | None
    user: str | None
    # 转发给上游的原始体（已剔除本仓不支持的键，如 `stream`）
    raw: dict[str, Any]

    def as_chat_request(self) -> ChatRequest:
        """投影成 `ChatRequest`，复用白名单 / 配额 / 路由的既有判据。

        `messages` 只用来做 TPM 预估（embedding 的输入就是待向量化的文本），
        `stream` 恒 False——本出口不支持流式。
        """
        return ChatRequest(model=self.model,
                           messages=[{"role": "user", "content": text}
                                     for text in self.inputs],
                           stream=False, raw=self.raw)


def parse_embedding_request(body: Any) -> EmbeddingRequest:
    """校验并归一 `/v1/embeddings` 请求体。

    拒绝的形状与理由：
    - `model` 缺失 / 非字符串 / 空串：embedding 没有「默认模型」可回退
      （默认模型是对话模型，拿它打 embeddings 必 400），入口显式报错；
    - `input` 不是字符串或字符串数组、空数组、含空串：上游对空串的处置不
      统一（有的 400、有的返回零向量），入口统一拒绝；
    - `stream=true`：本出口非流式，接了也只能忽略，不如明确 400；
    - `encoding_format` 非 `float`：见模块 docstring。
    """
    if not isinstance(body, dict):
        raise InvalidRequest("request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        raise InvalidRequest("model is required and must be a non-empty string")
    inputs = _parse_input(body.get("input"))
    if body.get("stream"):
        raise InvalidRequest("stream is not supported for embeddings")
    encoding_format = body.get("encoding_format")
    if encoding_format is None:
        encoding_format = "float"
    if not isinstance(encoding_format, str) \
            or encoding_format not in SUPPORTED_ENCODING_FORMATS:
        raise InvalidRequest(
            f"encoding_format {encoding_format!r} is not supported "
            f"(only {', '.join(sorted(SUPPORTED_ENCODING_FORMATS))})")
    dimensions = _parse_dimensions(body.get("dimensions"))
    user = body.get("user")
    if user is not None and not isinstance(user, str):
        raise InvalidRequest("user must be a string")
    # 其余键原样透传（`user` / 厂商扩展），但丢掉本出口不支持的 `stream`。
    # NaN / ±Inf / `1e999` 已在 `read_json_body` 的 JSON 层拦下，这里不必重做。
    raw = {key: value for key, value in body.items() if key != "stream"}
    # `input` 一并归一成数组：上游按条数回等长向量，单个字符串原样转发时
    # 上游要么 400、要么把字符串当字符序列（一条一条算），两种都不能要。
    raw["input"] = inputs
    if dimensions is not None:
        raw["dimensions"] = dimensions
    raw["encoding_format"] = encoding_format
    return EmbeddingRequest(model=model.strip(), inputs=inputs,
                            encoding_format=encoding_format,
                            dimensions=dimensions, user=user, raw=raw)


def _parse_input(value: Any) -> list[str]:
    """`input` → 非空字符串列表（单字符串归一成单元素）。"""
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, list):
        if not value:
            raise InvalidRequest("input must not be an empty array")
        items = value
    else:
        raise InvalidRequest("input must be a string or an array of strings")
    texts: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise InvalidRequest(f"input[{index}] must be a string")
        if not item:
            raise InvalidRequest(f"input[{index}] must not be an empty string")
        texts.append(item)
    return texts


def _parse_dimensions(value: Any) -> int | None:
    """`dimensions` 可选；给了就必须是正整数（0 / 负数上游必拒）。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequest("dimensions must be a positive integer")
    if value <= 0:
        raise InvalidRequest("dimensions must be a positive integer")
    return value
