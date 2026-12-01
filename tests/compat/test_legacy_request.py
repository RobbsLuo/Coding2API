"""legacy `/v1/completions` 入站：prompt 映射与废弃参数的显式口径。"""

from __future__ import annotations

import pytest

from src.compat.legacy.request import parse_completion_request
from src.compat.openai.request import InvalidRequest


def test_string_prompt_becomes_single_user_message():
    parsed = parse_completion_request(
        {"model": "glm-5.2", "prompt": "写首诗", "max_tokens": 32})
    assert parsed.model == "glm-5.2"
    assert parsed.stream is False
    assert parsed.messages == [{"role": "user", "content": "写首诗"}]
    assert parsed.raw["max_tokens"] == 32
    # legacy 字段已摘掉，不会当未知参数透传给上游
    assert "prompt" not in parsed.raw


def test_string_prompt_strip_defaults():
    """默认值形式的废弃参数放行（老 SDK 会带 echo=false / logprobs=0 / best_of=1）。"""
    parsed = parse_completion_request({
        "prompt": "hi", "echo": False, "logprobs": 0, "best_of": 1,
        "suffix": "", "stream": True})
    assert parsed.stream is True
    for key in ("echo", "logprobs", "best_of", "suffix", "prompt"):
        assert key not in parsed.raw


def test_string_array_prompt_joined():
    """数组 prompt 按 `\\n` 拼成单条消息（出口只能产生一个 choice）。"""
    parsed = parse_completion_request({"prompt": ["a", "b"]})
    assert parsed.messages == [{"role": "user", "content": "a\nb"}]


@pytest.mark.parametrize("prompt", [[], [1, 2], 42, None, {"a": 1}])
def test_bad_prompt_shape_rejected(prompt):
    with pytest.raises(InvalidRequest, match="prompt must be"):
        parse_completion_request({"prompt": prompt})


def test_prompt_required():
    with pytest.raises(InvalidRequest, match="prompt is required"):
        parse_completion_request({})


def test_body_must_be_object():
    with pytest.raises(InvalidRequest, match="request body must be a JSON object"):
        parse_completion_request([])


@pytest.mark.parametrize("body, message", [
    ({"prompt": "x", "echo": True}, "echo is not supported"),
    ({"prompt": "x", "logprobs": 2}, "logprobs is not supported"),
    ({"prompt": "x", "best_of": 2}, "best_of is not supported"),
    ({"prompt": "x", "suffix": "tail"}, "suffix is not supported"),
    ({"prompt": "x", "n": 2}, "n must be 1"),
    ({"prompt": "x", "max_tokens": 0}, "max_tokens must be between"),
    ({"prompt": "x", "temperature": 1e9}, "temperature must be <="),
    ({"prompt": "x", "model": 1}, "model must be a string"),
    ({"prompt": "x", "stream": "yes"}, "stream must be a boolean"),
])
def test_rejected_fields(body, message):
    with pytest.raises(InvalidRequest, match=message):
        parse_completion_request(body)


def test_missing_model_defaults_to_empty_and_null_max_tokens_ok():
    parsed = parse_completion_request({"prompt": "x", "model": None,
                                       "max_tokens": None})
    assert parsed.model == ""
    assert "max_tokens" in parsed.raw
