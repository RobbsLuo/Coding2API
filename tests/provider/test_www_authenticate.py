"""`WWW-Authenticate` 头解析与会话吊销判定。"""

from __future__ import annotations

from src.provider.base import (
    UpstreamHTTPError,
    session_revoked,
    www_authenticate_param,
)

REVOKED = (
    'Bearer realm="copilot", error="invalid_token", '
    'error_description="Session has been revoked, please login again"'
)


def test_param_parses_quoted_value_with_comma():
    assert www_authenticate_param(REVOKED) == (
        "Session has been revoked, please login again")


def test_param_parses_unquoted_value_and_custom_name():
    header = "Bearer error=invalid_token, error_description=expired"
    assert www_authenticate_param(header) == "expired"
    assert www_authenticate_param(header, "error") == "invalid_token"


def test_param_skips_scheme_token_without_equals():
    """`Bearer` 没有 '='：跳过它继续找后面的参数，不能直接收手。"""
    header = 'Bearer, realm = "copilot", error_description = "revoked"'
    assert www_authenticate_param(header) == "revoked"


def test_param_supports_backslash_escape_and_empty_value():
    assert www_authenticate_param(
        r'Bearer error_description="a\"b"') == 'a"b'
    assert www_authenticate_param('Bearer error_description=""') == ""


def test_param_returns_empty_when_missing_or_malformed():
    assert www_authenticate_param(None) == ""
    assert www_authenticate_param("") == ""
    # 没有目标参数
    assert www_authenticate_param('Bearer realm="copilot"') == ""
    # 只有名字、没有 '='：跳过名字后走到字符串末尾
    assert www_authenticate_param("Bearer error_description") == ""
    # 前导逗号 / 空参数
    assert www_authenticate_param(',, error_description="x"') == "x"
    # 空参数名（'=' 开头）跳过后继续解析
    assert www_authenticate_param('=junk, error_description="y"') == "y"
    # 尾部只剩分隔符：扫到字符串末尾后正常退出
    assert www_authenticate_param('realm="copilot", ') == ""
    # 引号后立即结束：未闭合的引号值按空串处理
    assert www_authenticate_param('error_description="') == ""


def test_session_revoked_only_when_header_says_revoked():
    error = UpstreamHTTPError(401, b"<html/>", www_authenticate=REVOKED)
    assert session_revoked(error) is True

    plain = UpstreamHTTPError(
        401, b"", www_authenticate='Bearer error="invalid_token"')
    assert session_revoked(plain) is False
    assert session_revoked(UpstreamHTTPError(401, b"")) is False
    assert session_revoked(None) is False
    # 非字符串头值（测试替身脏数据）不崩
    weird = UpstreamHTTPError(401, b"")
    weird.www_authenticate = object()  # type: ignore[assignment]
    assert session_revoked(weird) is False


def test_upstream_http_error_keeps_www_authenticate_optional():
    error = UpstreamHTTPError(401, b"")
    assert error.www_authenticate is None
