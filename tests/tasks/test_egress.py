"""出口错误判定共享实现的单测。"""

import httpx
import pytest

from src.tasks.egress import is_egress_error


class EgressUnavailable(httpx.ProxyError):
    """模拟 provider 抛出的出口不可用异常（同生产子类）。"""


@pytest.mark.parametrize("exc", [
    httpx.ProxyError("proxy"),
    EgressUnavailable("proxy"),
    httpx.ConnectError("connect"),
    httpx.ConnectTimeout("connect timeout"),
])
def test_direct_egress_errors(exc):
    assert is_egress_error(exc) is True


def test_nested_cause_one_level():
    outer = RuntimeError("wrapped")
    outer.__cause__ = httpx.ConnectError("connect")
    assert is_egress_error(outer) is True


def test_nested_cause_proxy_timeout():
    outer = ValueError("wrapped")
    outer.__cause__ = httpx.ConnectTimeout("timeout")
    assert is_egress_error(outer) is True


@pytest.mark.parametrize("exc", [
    RuntimeError("plain"),
    httpx.HTTPStatusError("407", request=httpx.Request("GET", "http://x"),
                          response=httpx.Response(407)),
    ValueError("wrapped"),
])
def test_non_egress_errors(exc):
    assert is_egress_error(exc) is False


def test_other_cause_not_egress():
    outer = RuntimeError("wrapped")
    outer.__cause__ = ValueError("inner")
    assert is_egress_error(outer) is False


def test_two_level_cause_not_followed():
    """只认一层 __cause__（与重构前口径一致）。"""
    inner = httpx.ConnectError("connect")
    middle = RuntimeError("middle")
    middle.__cause__ = inner
    outer = RuntimeError("outer")
    outer.__cause__ = middle
    assert is_egress_error(outer) is False
