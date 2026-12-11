"""渠道计数的单一真源：README.md 的数字必须等于 len(KNOWN_PROVIDERS) - 1。

generic 是可选的通用上游，不计入内置渠道数，故减 1。
"""

from __future__ import annotations

import re
from pathlib import Path

from src.engine.model_resolver import KNOWN_PROVIDERS

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_readme_builtin_channel_count_matches_known_providers() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    matches = re.findall(r"(\d+)\s*个内置渠道", readme)
    assert matches, "README.md 缺少「N 个内置渠道」的计数表述"
    assert len(matches) == 1, f"README.md 应只保留一处渠道计数，实际 {matches}"
    expected = len(KNOWN_PROVIDERS) - 1
    assert int(matches[0]) == expected, (
        f"README.md 写的是 {matches[0]} 个内置渠道，代码为 {expected} 个"
        f"（KNOWN_PROVIDERS {len(KNOWN_PROVIDERS)} 项 - generic）"
        "；新增/移除内置渠道请同步更新 README.md 的渠道计数"
    )


def test_other_docs_have_no_driftable_channel_count() -> None:
    proposal = (REPO_ROOT / "PROPOSAL.md").read_text(encoding="utf-8")
    assert not re.search(r"\d+\s*个内置渠道", proposal), (
        "PROPOSAL.md 不应再写渠道计数，改为枚举渠道名"
    )
    readme_en = (REPO_ROOT / "README.en.md").read_text(encoding="utf-8")
    assert not re.search(r"\b(Fourteen|Fifteen|\d+)\s+built-in channels", readme_en), (
        "README.en.md 不应再写渠道计数，改为枚举渠道名"
    )


def test_schema_comments_have_no_channel_count() -> None:
    schema = (REPO_ROOT / "src" / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "十一" not in schema
    assert schema.count("见 KNOWN_PROVIDERS") == 2
