"""`/v1/embeddings` 入站解析：归一与拒绝口径（纯函数，不建 app）。"""

from __future__ import annotations

import pytest

from src.compat.openai.embeddings import parse_embedding_request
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


def test_stream_and_base64_are_rejected():
    with pytest.raises(InvalidRequest, match="stream is not supported"):
        _parse(stream=True)
    with pytest.raises(InvalidRequest, match="encoding_format"):
        _parse(encoding_format="base64")
    with pytest.raises(InvalidRequest, match="encoding_format"):
        _parse(encoding_format=1)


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
