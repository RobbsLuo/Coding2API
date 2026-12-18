"""COD-292 复核记录入库防回归。

本机 data/ 与三份 data/backups 快照的 usage_events / usage_hourly /
usage_hourly_dim 全空、只有 log_events，两个清理脚本预览均 `empty_dataset`
（exit 3）。空库只是基线证据，**不得**当作「已清理」的依据，结论必须写明
「无法判定、待部署方在生产快照上复跑」。

`docs/*` 默认不入库，这份复核结论靠 .gitignore 白名单才进得了仓库；白名单或
记录内容被删/被改回「已清理」时，本测试必须失败——否则下次打回又是「码件
未入仓」。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GITIGNORE = ROOT / ".gitignore"
REVIEW = ROOT / "docs" / "COD-292-snapshot-review-2026-12-18.md"

WHITELIST_LINE = "!docs/COD-292-snapshot-review-2026-12-18.md"


def test_gitignore_whitelists_cod292_review_record() -> None:
    """.gitignore 的 `docs/*` 会吞掉记录文件，白名单行必须在。"""
    lines = [line.strip() for line in GITIGNORE.read_text(encoding="utf-8").splitlines()]
    assert "docs/*" in lines
    assert WHITELIST_LINE in lines


def test_review_record_exists_and_states_absolute_snapshot_path() -> None:
    """记录必须给出快照的绝对路径——相对路径在 worktree 里根本不存在。"""
    text = REVIEW.read_text(encoding="utf-8")
    snapshot = (
        "$HOME/Develpment/PartTimeJob/coding2api/data/backups/"
        "coding2api-20261217-231047.sqlite3"
    )
    assert snapshot in text
    # 主仓绝对路径（worktree 的 data/ 没有 backups/，相对路径会跑空）
    assert "$HOME/" in text and "/data/backups/" in text


def test_review_record_never_calls_empty_dataset_cleaned() -> None:
    """空库口径：`empty_dataset` / exit 3 是「无数据·无法判定」，不是「已清理」。"""
    text = REVIEW.read_text(encoding="utf-8")
    assert "empty_dataset" in text
    assert "exit 3" in text
    assert "不视为「已清理」" in text
    assert "无法判定" in text
    # 禁止把空库读成「已清理 / 无需清理」的结论行
    assert "已清理。" not in text
