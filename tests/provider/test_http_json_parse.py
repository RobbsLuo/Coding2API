"""公共解析 `parse_json_object`：有界 body → JSON 对象（qwen_code 两处共用）。"""

from __future__ import annotations

import pytest

from src.provider.base import UpstreamProtocolViolation
from src.provider.http_json import parse_json_object


def test_bytes_body_returns_dict():
    assert parse_json_object(b'{"a": 1}', what="ep") == {"a": 1}


def test_str_body_returns_dict():
    assert parse_json_object('{"a": 1}', what="ep") == {"a": 1}


def test_non_json_branch_honours_public():
    with pytest.raises(UpstreamProtocolViolation) as excinfo:
        parse_json_object(b"<html>waf</html>", what="ep", public="对外文案")
    assert str(excinfo.value) == "non-JSON response from ep"
    assert excinfo.value.public_message == "对外文案"


def test_non_json_body_raises_protocol_violation():
    with pytest.raises(UpstreamProtocolViolation) as excinfo:
        parse_json_object(b"<html>waf</html>", what="Qwen token response")
    assert str(excinfo.value) == "non-JSON response from Qwen token response"


def test_non_utf8_body_raises_protocol_violation():
    with pytest.raises(UpstreamProtocolViolation):
        parse_json_object(b"\xff\xfe", what="ep")


@pytest.mark.parametrize("payload", [b"[1]", b'"str"', b"null", b"42"])
def test_json_but_not_object_raises_protocol_violation(payload):
    with pytest.raises(UpstreamProtocolViolation) as excinfo:
        parse_json_object(payload, what="ep", public="public text")
    assert str(excinfo.value) == "response from ep is not an object"
    # 非对象分支不套 public：对外文案仍与收口前一致（英文诊断文本）。
    assert excinfo.value.public_message == "response from ep is not an object"
