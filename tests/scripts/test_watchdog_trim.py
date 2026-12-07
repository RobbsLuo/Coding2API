"""`scripts/watchdog.sh` 的日志自截断（`trim_log`）体积与内容断言。

脚本本身是 bash，这里直接 `bash -c 'source ...; trim_log'` 调用真实实现，
避免测试里再复制一份截断逻辑导致两边漂移。核心断言是**字节封顶**：
少量超长行时按行保留末 2000 行仍可能远超阈值，截断后体积必须 <= 阈值。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.helpers.paths import SCRIPTS

WATCHDOG = SCRIPTS / "watchdog.sh"
LIMIT = 100_000


def _trim(repo: Path, *, keep_lines: int = 2000) -> None:
    """在临时仓库根里跑真实的 `trim_log`（覆盖 LOG_FILE / 阈值变量）。"""
    script = f"""
    set -uo pipefail
    LOG_FILE="$PWD/logs/watchdog.log"
    MAX_LOG_BYTES={LIMIT}
    KEEP_LOG_LINES={keep_lines}
    eval "$(sed -n '/^trim_log()/,/^}}/p' {WATCHDOG})"
    trim_log
    """
    proc = subprocess.run(
        ["bash", "-c", script], cwd=repo, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "logs").mkdir()
    return tmp_path, tmp_path / "logs" / "watchdog.log"


def test_under_limit_is_untouched(tmp_path: Path) -> None:
    repo, log = _make_repo(tmp_path)
    body = "a" * (LIMIT - 1) + "\n"
    log.write_text(body)

    _trim(repo)

    assert log.read_text() == body


def test_few_huge_lines_capped_by_bytes(tmp_path: Path) -> None:
    """回归：3 行各 4 KB 行 → 按行截断不触发，字节封顶必须生效。"""
    repo, log = _make_repo(tmp_path)
    lines = [f"{i:02d}" + "x" * (LIMIT // 2) + "\n" for i in range(3)]
    log.write_text("".join(lines))

    _trim(repo)

    data = log.read_bytes()
    assert len(data) <= LIMIT
    assert data.endswith(lines[-1].encode())
    assert b"\x00" not in data


def test_many_normal_lines_keep_tail_context(tmp_path: Path) -> None:
    repo, log = _make_repo(tmp_path)
    log.write_text("".join(f"line-{i:06d}\n" for i in range(20000)))

    _trim(repo)

    kept = log.read_text().splitlines()
    assert len(kept) == 2000
    assert kept[-1] == "line-019999"
    assert len(log.read_bytes()) <= LIMIT


def test_first_partial_line_dropped(tmp_path: Path) -> None:
    """字节截尾会切开首行，残片必须丢弃，不能留下半行。"""
    repo, log = _make_repo(tmp_path)
    log.write_text("".join(f"{'y' * 99}\n" for _ in range(3000)))

    _trim(repo)

    lines = log.read_text().splitlines()
    assert lines and all(len(line) == 99 for line in lines)
    assert len(log.read_bytes()) <= LIMIT


def test_missing_log_file_is_noop(tmp_path: Path) -> None:
    repo, log = _make_repo(tmp_path)

    _trim(repo)

    assert not log.exists()


def test_empty_log_file_is_noop(tmp_path: Path) -> None:
    repo, log = _make_repo(tmp_path)
    log.write_text("")

    _trim(repo)

    assert log.read_text() == ""