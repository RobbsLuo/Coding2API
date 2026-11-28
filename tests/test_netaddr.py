"""`src.netaddr.is_loopback_host`：全站回环判定的唯一口径。"""

from __future__ import annotations

import pytest

from src.netaddr import is_loopback_host


@pytest.mark.parametrize(("host", "expected"), [
    ("localhost", True),
    ("LOCALHOST", True),
    ("  localhost  ", True),
    ("127.0.0.1", True),
    ("127.0.0.2", True),        # 整个 127.0.0.0/8 都是回环
    ("::1", True),
    ("[::1]", True),            # IPv6 字面量可能带方括号
    ("203.0.113.9", False),
    ("10.0.0.1", False),
    ("localhost.example.com", False),
    ("", False),
    ("   ", False),
    (None, False),
    ("not-an-ip", False),
])
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected