"""`src/nickname.py`：备注名称校验纯函数（添加与修改共用同一口径）。"""

from __future__ import annotations

import pytest

from src.nickname import MAX_NICKNAME_LENGTH, normalize_nickname


def test_normalize_nickname_trims_and_allows_empty():
    assert normalize_nickname("  主账号  ") == "主账号"
    assert normalize_nickname("") == ""
    assert normalize_nickname("   ") == ""
    assert normalize_nickname("x" * MAX_NICKNAME_LENGTH) == "x" * MAX_NICKNAME_LENGTH


def test_normalize_nickname_rejects_non_string():
    for raw in (123, None, ["a"], {"a": 1}, True):
        with pytest.raises(ValueError, match="must be a string"):
            normalize_nickname(raw)


def test_normalize_nickname_rejects_control_characters():
    for raw in ("a\nb", "a\tb", "a\x00b", "a\r\nb", "a\x7fb"):
        with pytest.raises(ValueError, match="control characters"):
            normalize_nickname(raw)


def test_normalize_nickname_rejects_too_long():
    with pytest.raises(ValueError, match=f"max {MAX_NICKNAME_LENGTH}"):
        normalize_nickname("x" * (MAX_NICKNAME_LENGTH + 1))
