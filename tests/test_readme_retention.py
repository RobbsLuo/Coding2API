"""README 口径防回归：保留期必须是 45 天（`RETENTION_DAYS` 默认值），不得回退到 90 天。"""

from pathlib import Path

README_EN = Path(__file__).resolve().parents[1] / "README.en.md"


def test_readme_en_has_no_stale_90_day_retention() -> None:
    text = README_EN.read_text(encoding="utf-8")
    assert "90 days" not in text


def test_readme_en_states_45_day_retention_with_config_key() -> None:
    text = README_EN.read_text(encoding="utf-8")
    assert "45 days" in text
    assert "RETENTION_DAYS" in text
