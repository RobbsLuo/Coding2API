"""OpenAI Embeddings 入站解析（`POST /v1/embeddings`，非流式）。

只做**形状校验与归一**，不发请求：`input` 单字符串归一成单元素列表、显式
拒绝 `stream=true`。与 chat 出口同一套错误口径：任何不合规都抛
`InvalidRequest` → 400 `invalid_request`。

`encoding_format` 收 `float` 与 `base64`（OpenAI 官方 SDK 的
`Literal["float", "base64"]`）：**两种都以 float 向上游取回**，base64 由网关
侧编码（见 `encode_embeddings_base64`）——上游是否支持 base64 并不统一（Zen
未声明），透传等于把「上游不支持」变成运行期 500。
"""

from __future__ import annotations

import base64
import struct
from dataclasses import dataclass
from typing import Any

from .request import ChatRequest, InvalidRequest

# 客户端可选的响应编码（OpenAI 官方口径）。注意：**上游请求恒发 float**，
# base64 只是响应编码，转换在网关侧完成，不依赖上游支持。
SUPPORTED_ENCODING_FORMATS = frozenset({"float", "base64"})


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
    - `encoding_format` 不在 {float, base64}：见模块 docstring。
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
            f"(supported: {', '.join(sorted(SUPPORTED_ENCODING_FORMATS))}; "
            f"use encoding_format=float or encoding_format=base64)")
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
    # 上游**恒要 float**：base64 是网关侧响应编码，上游不一定认这个值。
    raw["encoding_format"] = "float"
    return EmbeddingRequest(model=model.strip(), inputs=inputs,
                            encoding_format=encoding_format,
                            dimensions=dimensions, user=user, raw=raw)


def encode_embeddings_base64(result: dict[str, Any]) -> dict[str, Any]:
    """把 float 向量响应改写成 `encoding_format=base64` 形状（不修改入参）。

    每个向量编码为 little-endian float32 的 base64 字符串——与 OpenAI 官方
    一致（`numpy.float32(v).tobytes()` 同字节序）。用标准库 `struct` +
    `base64`，不引入 numpy / pybase64 依赖。

    `data[i].embedding` 由上游保证是数值数组（非数值已在
    `create_embeddings` 判过响应形状），故不重复做逐元素类型校验。
    """
    encoded = dict(result)
    encoded["data"] = [{
        **item, "embedding": base64.b64encode(
            struct.pack(f"<{len(item['embedding'])}f",
                        *item["embedding"])).decode("ascii")
    } for item in result["data"]]
    return encoded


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
