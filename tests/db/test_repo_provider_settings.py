"""渠道作用域配置覆盖仓储（provider_settings）：纯存取，校验在 runtime_settings。"""

from __future__ import annotations

from src.db.repo import ProviderSettingsRepository
from tests.helpers.db import new_database


def test_provider_settings_round_trip(tmp_path):
    db = new_database(tmp_path, "provider-settings.sqlite3")
    repo = ProviderSettingsRepository(db)

    assert repo.load_provider() == {}

    repo.set_provider("raccoon", "raccoon_max_concurrency", "4", now=100)
    assert repo.load_provider() == {"raccoon": {"raccoon_max_concurrency": "4"}}

    # 同 (provider, key) upsert，不插第二行
    repo.set_provider("raccoon", "raccoon_max_concurrency", "6", now=200)
    assert repo.load_provider() == {"raccoon": {"raccoon_max_concurrency": "6"}}
    assert db.connect().execute(
        "SELECT COUNT(*) FROM provider_settings").fetchone()[0] == 1

    # 多 key / 多渠道按 provider 分组
    repo.set_provider("raccoon", "raccoon_auto_login", "true", now=300)
    repo.set_provider("other", "raccoon_auto_login", "false", now=400)
    loaded = repo.load_provider()
    assert loaded["raccoon"] == {
        "raccoon_max_concurrency": "6", "raccoon_auto_login": "true"}
    assert loaded["other"] == {"raccoon_auto_login": "false"}

    # 删除只影响精确的 (provider, key)
    repo.delete_provider("raccoon", "raccoon_max_concurrency")
    loaded = repo.load_provider()
    assert loaded["raccoon"] == {"raccoon_auto_login": "true"}
    assert loaded["other"] == {"raccoon_auto_login": "false"}

    # updated_at 省略时取当前时间
    repo.set_provider("raccoon", "raccoon_chat_min_interval", "1.5")
    row = db.connect().execute(
        "SELECT value, updated_at FROM provider_settings "
        "WHERE provider = 'raccoon' AND key = 'raccoon_chat_min_interval'").fetchone()
    assert row["value"] == "1.5" and row["updated_at"] > 0

    # 删除不存在的行不报错
    repo.delete_provider("raccoon", "nope")
    db.close()
