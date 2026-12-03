"""`/v1/embeddings` 入站解析：归一与拒绝口径（纯函数，不建 app）。"""

from __future__ import annotations

import base64
import struct

import pytest

from src.compat.openai.embeddings import encode_embeddings_base64, parse_embedding_request
from src.compat.openai.request import InvalidRequest


def _parse(**overrides):
    body = {"model": "text-embedding-3-small", "input": ["a"]}
    body.update(overrides)
    return parse_embedding_request(body)


def test_single_string_input_is_normalized_to_array():
    """单字符串在入口就归一成数组（上游按条数回收，不能让它逐字符算）。"""
    parsed = _parse(input="solo")
    assert parsed.inputs == ["solo"]
    assert parsed.raw["input"] == ["solo"]
    assert parsed.encoding_format == "float"
    assert parsed.raw["encoding_format"] == "float"
    assert parsed.dimensions is None and parsed.user is None


def test_optional_fields_pass_through():
    parsed = _parse(dimensions=8, user="u1")
    assert parsed.dimensions == 8
    assert parsed.raw["dimensions"] == 8
    assert parsed.raw["user"] == "u1"


def test_stream_is_rejected():
    with pytest.raises(InvalidRequest, match="stream is not supported"):
        _parse(stream=True)


def test_base64_is_accepted_but_upstream_still_gets_float():
    """base64 是网关侧响应编码：入参收下，但转发上游的永远是 float。"""
    parsed = _parse(encoding_format="base64")
    assert parsed.encoding_format == "base64"
    assert parsed.raw["encoding_format"] == "float"


def test_unknown_encoding_format_lists_both_supported_values():
    """报错文案必须可行动：点名 float 与 base64 两个可用值。"""
    for value in ("pyshort", "FLOAT", 1, True):
        with pytest.raises(InvalidRequest) as info:
            _parse(encoding_format=value)
        message = str(info.value)
        assert "float" in message and "base64" in message


def test_encode_embeddings_base64_round_trips_float32():
    """编码结果 = little-endian float32 的 base64（与 OpenAI 官方同字节序）。"""
    result = {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, -0.2]},
                 {"object": "embedding", "index": 1, "embedding": []}],
        "usage": {"prompt_tokens": 3, "total_tokens": 3},
    }
    encoded = encode_embeddings_base64(result)
    assert result["data"][0]["embedding"] == [0.1, -0.2]  # 入参不被修改
    raw = base64.b64decode(encoded["data"][0]["embedding"])
    assert len(raw) == 2 * 4
    assert struct.unpack("<2f", raw) == struct.unpack("<2f", struct.pack("<2f", 0.1, -0.2))
    assert encoded["data"][0]["index"] == 0
    assert encoded["data"][1]["embedding"] == ""  # 空向量：零字节
    assert encoded["usage"] == result["usage"]


def test_user_must_be_string():
    with pytest.raises(InvalidRequest, match="user must be a string"):
        _parse(user=3)


def test_dimensions_must_be_positive_int():
    with pytest.raises(InvalidRequest, match="positive integer"):
        _parse(dimensions=True)
    with pytest.raises(InvalidRequest, match="positive integer"):
        _parse(dimensions=-3)


@pytest.mark.parametrize(("value", "fragment"), [
    (None, "must be a string or an array of strings"),
    ([], "must not be an empty array"),
    ([1], r"input\[0\] must be a string"),
    ([""], r"input\[0\] must not be an empty string"),
])
def test_input_shape_errors(value, fragment):
    with pytest.raises(InvalidRequest, match=fragment):
        _parse(input=value)


@pytest.mark.parametrize("model", [None, "", "   ", 7])
def test_model_is_required(model):
    with pytest.raises(InvalidRequest, match="model is required"):
        _parse(model=model)


def test_body_must_be_object():
    with pytest.raises(InvalidRequest, match="JSON object"):
        parse_embedding_request(["nope"])


def test_chat_projection_uses_inputs_as_user_turns():
    """投影成 ChatRequest 只为复用白名单与 TPM 预估。"""
    chat = _parse(input=["a", "b"]).as_chat_request()
    assert chat.stream is False
    assert [m["content"] for m in chat.messages] == ["a", "b"]
