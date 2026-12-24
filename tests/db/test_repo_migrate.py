"""凭证仓储：schema 迁移声明与老库升级（列/表补齐）。"""

from __future__ import annotations

import json
import sqlite3

from src.db.conn import Database
from src.db.migrate import apply_schema


def test_migration_declarations_match_schema_sql():
    """防漂移：迁移声明的列必须在 schema.sql 里存在，删表清单不得重建。

    `_MIGRATION_COLUMNS` 里的列名写错、或 schema.sql 删掉了对应的新库列定义，
    都会让两边静默分叉（新库/老库结构不一致），这里在测试期就抦住。
    """
    from src.db.migrate import (
        _MIGRATION_COLUMN_DROPS,
        _MIGRATION_COLUMNS,
        _MIGRATION_DROPS,
        _read_schema,
    )

    schema = _read_schema()
    for table, column_def in _MIGRATION_COLUMNS:
        column = column_def.split()[0]
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema, table
        # 取该表定义段落，断言列在其中
        segment = schema.split(f"CREATE TABLE IF NOT EXISTS {table}", 1)[1]
        segment = segment.split(");", 1)[0]
        assert column in segment, f"{table}.{column} 不在 schema.sql"
    for table in _MIGRATION_DROPS:
        # 删掉的表不得在 schema.sql 里重建，否则每次启动都会建了又删
        assert f"CREATE TABLE IF NOT EXISTS {table}" not in schema, table

    for table, column in _MIGRATION_COLUMN_DROPS:
        # 已删列不得再出现在 schema.sql，否则新库每次建表都带着它、
        # 紧接着又被删列步骤删掉（每次启动都在建了又删）
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema, table
        segment = schema.split(f"CREATE TABLE IF NOT EXISTS {table}", 1)[1]
        segment = segment.split(");", 1)[0]
        assert column not in segment, f"{table}.{column} 不该出现在 schema.sql"
        # 补列清单里也不得残留同名列（补了又删）
        assert all(col_def.split()[0] != column for t, col_def in _MIGRATION_COLUMNS), column


def test_migration_indexes_not_in_schema_sql():
    """补列后建的索引不得写进 schema.sql。

    写进去会让老库在 `executescript` 阶段就撞上「索引引用的列还没补」而启动
    失败——这条测试就是防有人图省事把它挪回 schema.sql。
    """
    from src.db.migrate import _MIGRATION_INDEX_DROPS, _MIGRATION_INDEXES, _read_schema

    schema = _read_schema()
    for name, table, column in _MIGRATION_INDEXES:
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in schema, name
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema, table
        assert column            # 列名非空（真正由迁移循环补）
    # 已废弃索引不得同时出现在「建」清单里（否则每次启动都建了又删）
    built = {name for name, _t, _c in _MIGRATION_INDEXES}
    for name in _MIGRATION_INDEX_DROPS:
        assert name not in built, name
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in schema, name

def test_migrate_adds_cached_tokens_to_legacy_db(tmp_path):
    """老库升级：usage_events 无 cached_tokens 列时幂等补齐，且可写入。"""
    import sqlite3

    from src.db.migrate import SCHEMA_VERSION, apply_schema

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE usage_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, credential_id TEXT, model TEXT NOT NULL,
            ok INTEGER NOT NULL, error_type TEXT, input_tokens INTEGER,
            output_tokens INTEGER, reasoning_tokens INTEGER, credit REAL,
            latency_ms INTEGER, ttfb_ms INTEGER)
    """)
    # 旧版 usage_hourly：无 ttfb_sum 列（图表指标升级前的结构）
    conn.execute("""
        CREATE TABLE usage_hourly (
            hour_utc INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0, ok_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
            credit_sum REAL, credit_known INTEGER NOT NULL DEFAULT 0,
            latency_sum INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour_utc, username, provider, model))
    """)
    # 该表内已有一行历史汇总：补列后必须保留，新列取默认 0
    conn.execute("INSERT INTO usage_hourly (hour_utc, username, provider, model, requests) "
                 "VALUES (1, 'u', 'trae', 'm', 5)")
    # 旧版 credentials：无 quota_expiry_ladder 列（到期排序指标升级前的结构）
    conn.execute("""
        CREATE TABLE credentials (
            id TEXT PRIMARY KEY, provider TEXT NOT NULL, data_enc TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, disabled INTEGER NOT NULL DEFAULT 0,
            disabled_reason TEXT, pinned INTEGER NOT NULL DEFAULT 0,
            health INTEGER, cooling_until INTEGER, err_count INTEGER NOT NULL DEFAULT 0,
            quota_remaining REAL, quota_total REAL, quota_cycle_end INTEGER,
            quota_probed_at INTEGER, created_at INTEGER NOT NULL, added_by TEXT)
    """)
    conn.commit()
    # 老库遗留的废弃表（schema.sql 已删定义，但老库里还在）
    conn.execute("CREATE TABLE checkins (provider TEXT, account_key TEXT)")
    conn.execute("CREATE TABLE model_cache (provider TEXT, model_id TEXT)")
    # 旧版 alert_events：无 resolved_at 列（告警迟滞/恢复升级前的结构）
    conn.execute("""
        CREATE TABLE alert_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, rule TEXT NOT NULL,
            severity TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '', message TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '', delivered INTEGER NOT NULL DEFAULT 0,
            delivery_error TEXT)
    """)
    conn.execute("INSERT INTO alert_events (id, ts, rule, severity, scope, message) "
                 "VALUES ('alert_old', 5, 'pool_empty', 'critical', 'pool', '旧记录')")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    events_columns = {row[1] for row in db.connect().execute("PRAGMA table_info(usage_events)")}
    assert "cached_tokens" in events_columns
    # 积分推算标记（TRAE 无上游积分）：老库补 0=历史行全按非推算处理
    assert "credit_estimated" in events_columns
    # 成本估算两列（OpenRouter 刊例价 × 当时汇率）：老库补列后历史行为 NULL
    assert {"cost_usd", "cost_cny"} <= events_columns
    # 请求 ID（响应头 X-Request-ID 同值）：老库补列后历史行为 NULL
    assert "request_id" in events_columns
    # 发起请求的 API Key：老库补列后历史行 NULL＝未归属，读路径按未归属处理
    assert "api_key_id" in events_columns
    legacy_event = db.connect().execute(
        "SELECT api_key_id FROM usage_events LIMIT 1").fetchone()
    assert legacy_event is None                  # 老库无明细行，仅确认列可读
    # 按 Key 计量的索引建在补列之后（api_key_id 是第 26 版才补的列）
    event_indexes = {row[1] for row in db.connect().execute(
        "PRAGMA index_list(usage_events)")}
    assert "idx_usage_key" in event_indexes
    # 失败归因的「换号救回」按 request_id 关联（request_id 是第 19 版补的列）：
    # 只保留覆盖三列的 rescue 索引，单独的 (request_id) 索引第 44 版已删
    assert "idx_usage_request_rescue" in event_indexes
    assert "idx_usage_request" not in event_indexes
    alert_columns = {row[1] for row in db.connect().execute("PRAGMA table_info(alert_events)")}
    # 告警恢复时刻：老库补列后历史行 NULL（视为未恢复，不影响既有记录展示）
    assert "resolved_at" in alert_columns
    legacy_alert = db.connect().execute(
        "SELECT message, resolved_at FROM alert_events WHERE id = 'alert_old'").fetchone()
    assert tuple(legacy_alert) == ("旧记录", None)   # 历史记录保留，新列取默认
    # 补列后建的索引（resolved_at 是第 21 版才补的列，索引必须建在补列之后）
    indexes = {row[1] for row in db.connect().execute("PRAGMA index_list(alert_events)")}
    assert "idx_alert_unresolved" in indexes
    hourly_columns = {row[1] for row in db.connect().execute("PRAGMA table_info(usage_hourly)")}
    assert "ttfb_sum" in hourly_columns
    assert "credit_estimated_known" in hourly_columns
    # 成本聚合三列：老库补列后历史小时 cost_known=0（聚合值不可信）
    assert {"cost_usd_sum", "cost_cny_sum", "cost_known"} <= hourly_columns
    # 总览改读小时汇总后新增的三列（老库历史行补 0，数值无法回填）
    assert {"reasoning_tokens", "cached_tokens", "cached_known"} <= hourly_columns
    # 命中率分母（v40）：老库补 0 = 未采集，查询侧回落 input_tokens
    assert "cached_input_tokens" in hourly_columns
    legacy_hourly = db.connect().execute(
        "SELECT requests, reasoning_tokens, cached_known FROM usage_hourly "
        "WHERE hour_utc = 1").fetchone()
    assert tuple(legacy_hourly) == (5, 0, 0)      # 历史汇总保留，新列取默认
    legacy_est = db.connect().execute(
        "SELECT credit_estimated_known FROM usage_hourly WHERE hour_utc = 1").fetchone()
    assert legacy_est[0] == 0                     # 老库历史行按非推算
    legacy_cost = db.connect().execute(
        "SELECT cost_known, cost_usd_sum FROM usage_hourly WHERE hour_utc = 1").fetchone()
    assert tuple(legacy_cost) == (0, None)        # 老库历史行无成本（cost_known=0）
    cred_columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "quota_expiry_ladder" in cred_columns
    # 运维标签列（仅展示筛选，不参与调度）：老库补 '' 后全部凭证无标签
    assert "tags" in cred_columns
    # 额度包明细（展示用）也是本次新增列
    assert "quota_packages" in cred_columns
    # 废弃表被 _MIGRATION_DROPS 清理（schema.sql 删定义对老库无效）
    tables = {row[0] for row in db.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "checkins" not in tables and "model_cache" not in tables
    # 新增表（(凭证, 模型) 冷却）也由启动时的 schema.sql 全量补建
    assert "credential_model_cooldowns" in tables
    # 凭证可用性时间线（第 37 版新增表）：老库升级后必须建好且可写——
    # 它是「只加表」，没有补列动作，漏了建表等于时间线静默失效。
    assert "credential_events" in tables
    db.connect().execute(
        "INSERT INTO credential_events "
        "(id, credential_id, ts, event, reason, model, detail, request_id) "
        "VALUES ('cevt_old', 'cred_1', 10, 'cooldown_start', 'soft', 'm', '旧冷却', NULL)")
    db.connect().commit()
    legacy_timeline = db.connect().execute(
        "SELECT event, reason, model FROM credential_events WHERE id = 'cevt_old'"
    ).fetchone()
    assert tuple(legacy_timeline) == ("cooldown_start", "soft", "m")
    # 枚举受 CHECK 约束：拼错的 event 必须被拒（写入点都是常量，这条防手滑）
    try:
        db.connect().execute(
            "INSERT INTO credential_events (id, credential_id, ts, event) "
            "VALUES ('cevt_bad', 'cred_1', 11, 'not_a_kind')")
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("非法 event 未被 CHECK 拒绝")
    # 时间线两个索引：按 (凭证, 时间窗) 翻页 + 按 ts 保留期裁剪
    timeline_indexes = {row[1] for row in db.connect().execute(
        "PRAGMA index_list(credential_events)")}
    assert {"idx_credential_events_cred_ts", "idx_credential_events_ts"} <= timeline_indexes
    # 运行时配置覆盖表同样是「只加表、不加列」，老库升级后必须存在且可写
    assert "runtime_settings" in tables
    # 凭证级限额护栏表（缺行 = 不受限）也是「只加表」，老库升级后必须建好
    assert "credential_limits" in tables
    db.connect().execute(
        "INSERT INTO credential_limits (credential_id, daily_tokens, updated_at) "
        "VALUES ('cred_1', 100, 1)")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT daily_tokens FROM credential_limits WHERE credential_id = 'cred_1'"
    ).fetchone()[0] == 100
    # 账号体系：users / audit_events 也是「只加表」，老库升级后必须建好
    assert "users" in tables and "audit_events" in tables
    # 补列后可写入、可读出
    db.connect().execute(
        "INSERT INTO credentials (id, provider, data_enc, quota_expiry_ladder, quota_packages,"
        " created_at) VALUES ('cred_1', 'codebuddy', 'x', '[[123, 100.0]]',"
        " '[{\"name\": \"福利积分\"}]', 1)")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT quota_expiry_ladder FROM credentials WHERE id = 'cred_1'").fetchone()[0] == \
        "[[123, 100.0]]"
    assert json.loads(db.connect().execute(
        "SELECT quota_packages FROM credentials WHERE id = 'cred_1'").fetchone()[0]) == \
        [{"name": "福利积分"}]
    # 运行时配置覆盖表：补建后可写入读出（老库升级后管理台立刻可用）
    db.connect().execute(
        "INSERT INTO runtime_settings (key, value, updated_at) "
        "VALUES ('quota_probe_minutes', '15', 1)")
    db.connect().commit()
    stored = db.connect().execute(
        "SELECT value FROM runtime_settings WHERE key = 'quota_probe_minutes'").fetchone()[0]
    assert stored == "15"
    # schema 版本推进到位；补列后新聚合可写
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.connect().execute(
        "INSERT INTO usage_hourly (hour_utc, username, provider, model, requests,"
        " ok_count, ttfb_sum) VALUES (2, 'u', 'trae', 'm', 1, 1, 120)")
    db.connect().commit()
    apply_schema(db.connect())                          # 二次执行不抛错
    db.close()

def test_migrate_reraises_non_duplicate_errors():
    """迁移中非 duplicate column 的 OperationalError 必须重新抛出。"""
    import pytest as _pytest

    class _FakeConn:
        OperationalError = sqlite3.OperationalError

        def executescript(self, _script):
            pass

        def execute(self, sql):
            if sql.startswith("PRAGMA user_version"):
                return _FakeRow()
            raise sqlite3.OperationalError("no such table")

        def commit(self):
            pass

    class _FakeRow:
        def fetchone(self):
            return (0,)

    with _pytest.raises(sqlite3.OperationalError):
        apply_schema(_FakeConn())

def test_apply_schema_rejects_newer_db(tmp_path):
    """版本回退护栏：库版本高于本程序时拒绝执行，且不改动版本号/数据。"""
    import pytest as _pytest

    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "future.sqlite3")
    db.connect().execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    db.connect().commit()
    with _pytest.raises(RuntimeError, match="高于本程序支持的"):
        apply_schema(db.connect())
    # 拒绝时不得把版本号写回本代
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
    db.close()

def test_legacy_db_upgrade_adds_token_columns(tmp_path):
    """老库升级：credentials 无 token 两列时幂等补列。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE credentials (
            id TEXT PRIMARY KEY, provider TEXT NOT NULL, data_enc BLOB NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, disabled INTEGER NOT NULL DEFAULT 0,
            disabled_reason TEXT, pinned INTEGER NOT NULL DEFAULT 0,
            health INTEGER, cooling_until INTEGER, err_count INTEGER NOT NULL DEFAULT 0,
            quota_remaining REAL, quota_total REAL, quota_cycle_end INTEGER,
            quota_probed_at INTEGER, created_at INTEGER NOT NULL, added_by TEXT)
    """)
    conn.commit()
    conn.close()
    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert {"token_expires_at", "token_issued_at"} <= columns
    # 补列后可写可读，ver 推进
    db.connect().execute(
        "INSERT INTO credentials (id, provider, data_enc, token_expires_at,"
        " token_issued_at, created_at) VALUES ('cred_x', 'codebuddy', 'x', 123, 100, 1)")
    db.connect().commit()
    assert tuple(db.connect().execute(
        "SELECT token_expires_at, token_issued_at FROM credentials WHERE id = 'cred_x'"
    ).fetchone()) == (123, 100)
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()

def test_legacy_db_upgrade_adds_cache_creation_tokens(tmp_path):
    """老库升级：usage_events / 两张工时表幂等补 cache_creation_tokens，旧行记 0。"""
    db = Database(tmp_path / "legacy-cc.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.executescript("""
        CREATE TABLE usage_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, ok INTEGER NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER);
        CREATE TABLE usage_hourly (
            hour_utc INTEGER NOT NULL, username TEXT NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour_utc, username, provider, model));
        CREATE TABLE usage_hourly_dim (
            hour_utc INTEGER NOT NULL, username TEXT NOT NULL, provider TEXT NOT NULL,
            model TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour_utc, username, provider, model));
        INSERT INTO usage_events (id, ts, username, provider, model, ok, input_tokens)
            VALUES ('old', 1, 'u', 'trae', 'm', 1, 100);
        INSERT INTO usage_hourly (hour_utc, username, provider, model, requests)
            VALUES (0, 'u', 'trae', 'm', 1);
        INSERT INTO usage_hourly_dim (hour_utc, username, provider, model, requests)
            VALUES (0, 'u', 'trae', 'm', 1);
    """)
    conn.commit()
    conn.close()
    for _ in range(2):                     # 重复启动不报错
        apply_schema(db.connect())
    for table in ("usage_events", "usage_hourly", "usage_hourly_dim"):
        columns = {row[1] for row in
                   db.connect().execute(f"PRAGMA table_info({table})")}
        assert "cache_creation_tokens" in columns, table
    # 旧行补列后为 NULL / 0（不回溯重算）
    assert db.connect().execute(
        "SELECT cache_creation_tokens FROM usage_events WHERE id = 'old'"
    ).fetchone()[0] is None
    assert db.connect().execute(
        "SELECT cache_creation_tokens FROM usage_hourly").fetchone()[0] == 0
    assert db.connect().execute(
        "SELECT cache_creation_tokens FROM usage_hourly_dim").fetchone()[0] == 0
    db.close()


def test_legacy_db_upgrade_adds_credit_events_table(tmp_path):
    """老库升级：apply_schema 建出 credit_events（CREATE IF NOT EXISTS 生效）。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
                 " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.commit()
    conn.close()
    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credit_events)")}
    assert columns == {"id", "credential_id", "ts", "window_start",
                       "before", "after", "delta", "source", "ledger"}
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()

def test_legacy_db_upgrade_adds_credit_events_ledger(tmp_path):
    """老库升级：credit_events 无 ledger 时补列，历史流水归入 pool。

    历史行全部由主账（每日池）的探测 diff 产生，`DEFAULT 'pool'` 即为事实，
    不需要回填；积分账流水从补列后的下一轮探测才开始记。
    """
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE credit_events (
            id TEXT PRIMARY KEY, credential_id TEXT NOT NULL, ts INTEGER NOT NULL,
            window_start INTEGER, before REAL, after REAL, delta REAL,
            source TEXT NOT NULL DEFAULT 'observed')
    """)
    # 老库里已有一条每日池流水：补列后必须保留且取默认 'pool'
    conn.execute("INSERT INTO credit_events (id, credential_id, ts, before, after, delta)"
                 " VALUES ('cre_old', 'cred_1', 1, 100.0, 95.0, -5.0)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credit_events)")}
    assert "ledger" in columns
    legacy = db.connect().execute(
        "SELECT ledger, delta FROM credit_events WHERE id = 'cre_old'").fetchone()
    assert tuple(legacy) == ("pool", -5.0)
    # 补列后可写可读：两本账各自成行
    db.connect().execute(
        "INSERT INTO credit_events (id, credential_id, ts, ledger, before, after, delta)"
        " VALUES ('cre_new', 'cred_1', 2, 'credits', 13500.0, 13498.0, -2.0)")
    db.connect().commit()
    rows = db.connect().execute(
        "SELECT ledger FROM credit_events ORDER BY ts").fetchall()
    assert [row[0] for row in rows] == ["pool", "credits"]
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_credential_tags(tmp_path):
    """老库升级：credentials 无 tags 列时幂等补列，历史行取默认空串。

    `NOT NULL DEFAULT ''`：补列后全部凭证「无标签」，列表筛选默认「全部标签」
    下行为与补列前完全一致，不需要回填。
    """
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at)"
                 " VALUES ('cred_old', 'trae', x'00', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "tags" in columns
    # 历史行保留且取默认空串（读路径 tags_value('') == []）
    from src.tags import tags_value

    assert tags_value(db.connect().execute(
        "SELECT tags FROM credentials WHERE id = 'cred_old'").fetchone()[0]) == []
    # 补列后可写可读
    db.connect().execute("UPDATE credentials SET tags = '生产,备用' WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT tags FROM credentials WHERE id = 'cred_old'").fetchone()[0] == "生产,备用"
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_cooling_kind(tmp_path):
    """老库升级：credentials 无 cooling_kind 列时幂等补列，历史行为 NULL。

    NULL = 冷却来源未知（老库 / 本地 OTHER），`revive` 照旧清除该冷却，与补列前
    完全一致；新写入的冷却带上 ErrKind 来源，`revive` 才会保留「上游点名恢复
    时刻」的那些（见 `UPSTREAM_COOLDOWN_KINDS`）。
    """
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL,"
        " cooling_until INTEGER)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at,"
                 " cooling_until) VALUES ('cred_old', 'trae', x'00', 1, 9999)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "cooling_kind" in columns
    row = db.connect().execute(
        "SELECT cooling_kind, cooling_until FROM credentials WHERE id = 'cred_old'"
    ).fetchone()
    assert row[0] is None and row[1] == 9999
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_drops_credits_columns(tmp_path):
    """老库升级：credentials 上遗留的三列积分账被删列，版本推进到 29。

    福利链路下线后积分账成为 CodeArts 唯一的额度来源，直接落在通用列上，
    故老库里这三列必须显式 `ALTER TABLE ... DROP COLUMN`（schema.sql 删定义
    对老库无效）。历史数据（同表其余列）不受影响。
    """
    from src.db.migrate import _MIGRATION_COLUMN_DROPS, SCHEMA_VERSION

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE credentials (
            id TEXT PRIMARY KEY, provider TEXT NOT NULL, data_enc BLOB NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, disabled INTEGER NOT NULL DEFAULT 0,
            disabled_reason TEXT, pinned INTEGER NOT NULL DEFAULT 0,
            health INTEGER, cooling_until INTEGER, err_count INTEGER NOT NULL DEFAULT 0,
            quota_remaining REAL, quota_total REAL, quota_cycle_end INTEGER,
            quota_probed_at INTEGER, created_at INTEGER NOT NULL, added_by TEXT,
            quota_credits_remaining REAL, quota_credits_total REAL,
            quota_credits_expiry_ladder TEXT)
    """)
    # 老库里已有一条带积分账的凭证：删列后必须保留（其余列不动）
    conn.execute(
        "INSERT INTO credentials (id, provider, data_enc, quota_remaining,"
        " quota_credits_remaining, quota_credits_total, quota_credits_expiry_ladder,"
        " created_at) VALUES ('cred_old', 'codearts', x'00', 42.0, 13498.72, 13500.0,"
        " '[[123, 40.0]]', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    for _, column in _MIGRATION_COLUMN_DROPS:
        assert column not in columns, column
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    # 历史行保留，同表其余列取原值（删列不动数据）
    legacy = db.connect().execute(
        "SELECT provider, quota_remaining FROM credentials WHERE id = 'cred_old'").fetchone()
    assert tuple(legacy) == ("codearts", 42.0)
    # 二次执行幂等：列已不存在 → `no such column` 被忽略，不抛错
    apply_schema(db.connect())
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_new_db_has_no_credits_columns(tmp_path):
    """新库路径：schema.sql 本就没有三列，删列步骤「列不存在」被静默忽略。"""
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "fresh.sqlite3")
    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "quota_credits_remaining" not in columns
    assert "quota_credits_total" not in columns
    assert "quota_credits_expiry_ladder" not in columns
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_migrate_reraises_drop_column_errors():
    """删列时的其他 OperationalError（非「no such column」）必须上抛。

    只有列不存在才是预期内的——数据库不可重试之外的任何失败（例如表被锁、
    磁盘错误）都必须让启动失败，不能静默吞掉留下一个「半迁」的库。
    """
    import pytest as _pytest

    class _FakeConn:
        OperationalError = sqlite3.OperationalError

        def executescript(self, _script):
            pass

        def execute(self, sql):
            if sql.startswith("PRAGMA user_version"):
                return _FakeRow()
            if "ADD COLUMN" in sql:      # 补列已存在 → 忽略，继续往下走
                raise sqlite3.OperationalError("duplicate column name: tags")
            if "DROP COLUMN" in sql:     # 删列遇到非「列不存在」的失败 → 上抛
                raise sqlite3.OperationalError("database is locked")
            return None                  # DROP TABLE 等其余语句放行

        def commit(self):  # pragma: no cover - 本用例在 commit 前就抛错
            pass

    class _FakeRow:
        def fetchone(self):
            return (0,)

    with _pytest.raises(sqlite3.OperationalError, match="database is locked"):
        apply_schema(_FakeConn())


def test_legacy_db_upgrade_adds_api_key_policy_columns(tmp_path):
    """老库升级：api_keys 无 provider_binding / allowed_ips 时幂等补列。

    两列都是 `NOT NULL DEFAULT ''`：补列后老 Key 立刻恢复「不限定渠道、
    不限制来源 IP」的原行为，不需要回填。
    """
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE api_keys (
            id TEXT PRIMARY KEY, username TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
            key_digest TEXT NOT NULL UNIQUE, preview TEXT NOT NULL,
            created_at INTEGER NOT NULL, last_used_at INTEGER)
    """)
    # 老库里已有一条 Key：补列后必须保留且取默认空串
    conn.execute("INSERT INTO api_keys (id, username, key_digest, preview, created_at) "
                 "VALUES ('key_old', 'root', 'digest', 'sk-…old', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(api_keys)")}
    assert {"provider_binding", "allowed_ips"} <= columns
    legacy = db.connect().execute(
        "SELECT provider_binding, allowed_ips FROM api_keys WHERE id = 'key_old'").fetchone()
    assert tuple(legacy) == ("", "")
    # 补列后可写可读；ver 推进
    db.connect().execute(
        "UPDATE api_keys SET provider_binding = 'trae', allowed_ips = '10.0.0.0/8' "
        "WHERE id = 'key_old'")
    db.connect().commit()
    assert tuple(db.connect().execute(
        "SELECT provider_binding, allowed_ips FROM api_keys WHERE id = 'key_old'").fetchone()
    ) == ("trae", "10.0.0.0/8")
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_user_policy_columns(tmp_path):
    """老库升级：users 无 allowed_models / quota 时幂等补列（Playground 按人判定用）。

    两列都是 `NOT NULL DEFAULT ''`：补列后老用户立刻回到「不限制」的原行为——
    Playground 的按人判定读的就是它们，缺列会让启动直接失败。
    """
    db = Database(tmp_path / "legacy_users.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE users (
            username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'viewer', enabled INTEGER NOT NULL DEFAULT 1,
            must_change_password INTEGER NOT NULL DEFAULT 0,
            session_epoch INTEGER NOT NULL DEFAULT 0,
            activation_digest TEXT, activation_expires_at INTEGER,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, created_by TEXT)
    """)
    conn.execute("INSERT INTO users (username, password_hash, created_at, updated_at) "
                 "VALUES ('alice', 'pbkdf2$old', 1, 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(users)")}
    assert {"allowed_models", "quota"} <= columns
    legacy = db.connect().execute(
        "SELECT allowed_models, quota FROM users WHERE username = 'alice'").fetchone()
    assert tuple(legacy) == ("", "")
    # 补列后可写可读
    db.connect().execute(
        "UPDATE users SET allowed_models = 'glm-*', quota = '{\"rpm\": 3}' "
        "WHERE username = 'alice'")
    db.connect().commit()
    assert tuple(db.connect().execute(
        "SELECT allowed_models, quota FROM users WHERE username = 'alice'").fetchone()) \
        == ("glm-*", '{"rpm": 3}')
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_creates_checkin_events(tmp_path):
    """老库升级：缺 checkin_events 表时补齐（新表走 CREATE TABLE IF NOT EXISTS）。

    该表是「每次签到一行」的审计日志：升级后表为空 =「升级前没有日志」，
    不影响签到本身（去重仍是 CheckinTask 的当日作用域集合）。二次执行幂等。
    """
    db = Database(tmp_path / "legacy_checkin.sqlite3")
    # 先建到当前形状，再把新表与版本号退回到第 30 版，模拟升级前的老库
    apply_schema(db.connect())
    db.connect().execute("DROP TABLE checkin_events")
    db.connect().execute("PRAGMA user_version = 30")
    db.connect().commit()

    apply_schema(db.connect())
    tables = {row[0] for row in db.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "checkin_events" in tables
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(checkin_events)")}
    assert {"id", "credential_id", "ts", "ok", "already", "credit", "code",
            "message", "trigger"} <= columns
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    apply_schema(db.connect())                        # 二次执行不抛错
    db.close()


def test_legacy_db_upgrade_adds_web_cookie_state(tmp_path):
    """老库升级：credentials 无 web_cookie_state 时补列，历史行为 NULL（未知）。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at)"
                 " VALUES ('cred_old', 'codearts', x'00', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "web_cookie_state" in columns
    assert db.connect().execute(
        "SELECT web_cookie_state FROM credentials WHERE id = 'cred_old'").fetchone()[0] is None
    db.connect().execute(
        "UPDATE credentials SET web_cookie_state = 'expired' WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT web_cookie_state FROM credentials WHERE id = 'cred_old'").fetchone()[0] == "expired"
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_routing_weight(tmp_path):
    """老库升级：credentials 无 routing_weight 时补列，历史行 NULL = 默认权重。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at)"
                 " VALUES ('cred_old', 'trae', x'00', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "routing_weight" in columns
    assert db.connect().execute(
        "SELECT routing_weight FROM credentials WHERE id = 'cred_old'").fetchone()[0] is None
    db.close()


def test_legacy_db_upgrade_adds_login_secret(tmp_path):
    """老库升级：credentials 无 login_secret 时补列，历史行 NULL = 未配置。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at)"
                 " VALUES ('cred_old', 'raccoon', x'00', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "login_secret" in columns
    assert db.connect().execute(
        "SELECT login_secret FROM credentials WHERE id = 'cred_old'").fetchone()[0] is None
    db.connect().execute(
        "UPDATE credentials SET login_secret = 1 WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT login_secret FROM credentials WHERE id = 'cred_old'").fetchone()[0] == 1
    db.close()


def test_legacy_db_upgrade_adds_sanitize_markers(tmp_path):
    """老库升级：credentials 无 sanitize_markers 时补列，历史行 NULL = 跟随全局。"""
    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
        " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("INSERT INTO credentials (id, provider, data_enc, created_at)"
                 " VALUES ('cred_old', 'codebuddy', x'00', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute("PRAGMA table_info(credentials)")}
    assert "sanitize_markers" in columns
    assert db.connect().execute(
        "SELECT sanitize_markers FROM credentials WHERE id = 'cred_old'").fetchone()[0] is None
    # 三态都可写：1=显式开、0=显式关
    db.connect().execute(
        "UPDATE credentials SET sanitize_markers = 0 WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT sanitize_markers FROM credentials WHERE id = 'cred_old'").fetchone()[0] == 0
    db.connect().execute(
        "UPDATE credentials SET sanitize_markers = 1 WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT sanitize_markers FROM credentials WHERE id = 'cred_old'").fetchone()[0] == 1
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_schema_v38_adds_access_freezes_on_old_db(tmp_path):
    """老库（v37）升级：补建 access_freezes，版本推进到当前代，行为可写。"""
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy38.sqlite3")
    apply_schema(db.connect())
    # 模拟「升级前没有这张表」的 v37 库
    db.connect().execute("DROP TABLE access_freezes")
    db.connect().execute("PRAGMA user_version = 37")
    db.connect().commit()

    apply_schema(db.connect())
    tables = {row[0] for row in db.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "access_freezes" in tables
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(access_freezes)")}
    assert {"subject", "provider", "reason", "frozen_at", "frozen_by"} <= columns
    db.connect().execute(
        "INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by)"
        " VALUES ('alice', 'trae', 'code=11128', 1, 'auto')")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT COUNT(*) FROM access_freezes").fetchone()[0] == 1
    db.close()


def test_migrate_adds_access_freezes_provider_index_idempotently(tmp_path):
    """老库升级：补建 (provider, frozen_at) 索引，重复迁移两遍均不报错且只有一份。"""
    from src.db.migrate import apply_schema

    db = Database(tmp_path / "legacy_freeze_idx.sqlite3")
    apply_schema(db.connect())
    # 模拟「升级前没有这张索引」的老库
    db.connect().execute("DROP INDEX idx_access_freezes_provider_frozen_at")
    db.connect().commit()
    assert "idx_access_freezes_provider_frozen_at" not in {
        row[0] for row in db.connect().execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}

    for _ in range(2):
        apply_schema(db.connect())
        assert "idx_access_freezes_provider_frozen_at" in {
            row[0] for row in db.connect().execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
    db.connect().execute(
        "INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by)"
        " VALUES ('alice', 'trae', 'code=11128', 1, 'auto')")
    db.connect().commit()
    plan = " ".join(row[3] for row in db.connect().execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM access_freezes"
        " WHERE provider = 'trae' AND frozen_at BETWEEN 0 AND 2"))
    assert "idx_access_freezes_provider_frozen_at" in plan
    db.close()


def test_schema_v39_adds_edit_version_and_model_whitelist_on_old_db(tmp_path):
    """老库（v38）升级：credentials 补 updated_at / allowed_models。

    - `updated_at` 补 0 =「从未编辑」：编辑端点不带版本仍可写（兼容口子），
      首次带版本 0 的写入也应当成功。
    - `allowed_models` 补 '' = 不限制：该凭证继续参与**全部**模型的选号，
      与补列前完全一致。
    """
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy39.sqlite3")
    apply_schema(db.connect())
    # 模拟「升级前没有这两列」的 v38 库：先删列再回退版本号
    db.connect().execute("ALTER TABLE credentials DROP COLUMN updated_at")
    db.connect().execute("ALTER TABLE credentials DROP COLUMN allowed_models")
    db.connect().execute("PRAGMA user_version = 38")
    db.connect().commit()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(credentials)")}
    assert {"updated_at", "allowed_models"} <= columns
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    defaults = {row[1]: row[4] for row in db.connect().execute(
        "PRAGMA table_info(credentials)")}
    assert defaults["updated_at"] in ("0", 0)
    assert defaults["allowed_models"] in ("''", "")

    # 老行补列后的取值：0 / 空串，且可正常写入新版本与新白名单
    db.connect().execute(
        "INSERT INTO credentials (id, provider, data_enc, created_at) "
        "VALUES ('cred_old', 'trae', X'00', 1)")
    db.connect().commit()
    row = db.connect().execute(
        "SELECT updated_at, allowed_models FROM credentials WHERE id = 'cred_old'"
    ).fetchone()
    assert (row["updated_at"], row["allowed_models"]) == (0, "")
    db.connect().execute(
        "UPDATE credentials SET updated_at = 7, allowed_models = 'glm-*' "
        "WHERE id = 'cred_old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT updated_at, allowed_models FROM credentials WHERE id = 'cred_old'"
    ).fetchone()[:] == (7, "glm-*")
    db.close()


def test_schema_v40_adds_cached_input_tokens_on_old_db(tmp_path):
    """老库（v39）升级：usage_hourly 补 cached_input_tokens，既有值保留。

    NULL 语义（`usage_events.cached_tokens` NULL=未上报 / 0=真实未命中）要求
    命中率分母只含上报过的输入量；迁移**不回填**，老行补 0 后由查询侧对
    「cached_input_tokens=0 且 cached_known>0」回退用 input_tokens。
    """
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy40.sqlite3")
    apply_schema(db.connect())
    # 模拟「升级前没有这列」的 v39 库：先删列再回退版本号，同时留一行历史汇总
    db.connect().execute(
        "INSERT INTO usage_hourly (hour_utc, username, provider, model, requests,"
        " ok_count, input_tokens, output_tokens, cached_tokens, cached_known)"
        " VALUES (1, 'u', 'trae', 'm', 5, 4, 900, 100, 30, 2)")
    db.connect().execute("ALTER TABLE usage_hourly DROP COLUMN cached_input_tokens")
    db.connect().execute("PRAGMA user_version = 39")
    db.connect().commit()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(usage_hourly)")}
    assert "cached_input_tokens" in columns
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    # 既有值原样保留；新列取默认 0（不做数据回填）
    row = db.connect().execute(
        "SELECT requests, ok_count, input_tokens, output_tokens, cached_tokens,"
        " cached_known, cached_input_tokens FROM usage_hourly WHERE hour_utc = 1"
    ).fetchone()
    assert tuple(row[:]) == (5, 4, 900, 100, 30, 2, 0)
    # 幂等：再跑一次不报错
    apply_schema(db.connect())
    db.close()


def test_migrate_creates_rescue_covering_index(tmp_path):
    """救援判定要按 (request_id, username, ok) 三列定位：只带 request_id 的
    旧索引取到候选后还要回表比对两列，热数据下是几万次回表。"""
    db = Database(tmp_path / "t.db")
    try:
        apply_schema(db.connect())
        names = {row["name"] for row in db.connect().execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='usage_events'")}
        assert "idx_usage_request_rescue" in names
        # 幂等：再跑一次不报错
        apply_schema(db.connect())
    finally:
        db.close()


def test_migrate_drops_redundant_request_index(tmp_path):
    """v44：老库上的 `idx_usage_request (request_id)` 被删掉。

    它是最左前缀与 rescue 覆盖索引相同，点查 request_id 时优化器本来就用
    后者（实测删除前后同一查询计划），留着纯占空间。`CREATE INDEX IF NOT
    EXISTS` 只建不删，所以必须靠 `_MIGRATION_INDEX_DROPS` 显式清。
    """
    from src.db.migrate import _MIGRATION_INDEX_DROPS, SCHEMA_VERSION

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    # 模拟老库：两张索引都在（rescue 是后来补的）
    conn.execute("""
        CREATE TABLE usage_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, credential_id TEXT, model TEXT NOT NULL,
            ok INTEGER NOT NULL, error_type TEXT, request_id TEXT)
    """)
    conn.execute("CREATE INDEX idx_usage_request ON usage_events(request_id)")
    conn.execute("CREATE INDEX idx_usage_request_rescue "
                 "ON usage_events(request_id, username, ok)")
    conn.execute("INSERT INTO usage_events (id, ts, username, provider, model, ok,"
                 " request_id) VALUES ('e1', 1, 'u', 'trae', 'm', 1, 'req-1')")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    names = {row[1] for row in db.connect().execute(
        "PRAGMA index_list(usage_events)")}
    for dropped in _MIGRATION_INDEX_DROPS:
        assert dropped not in names, dropped
    assert "idx_usage_request_rescue" in names
    # 明细行不受影响
    assert db.connect().execute(
        "SELECT request_id FROM usage_events WHERE id = 'e1'").fetchone()[0] == "req-1"
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    # 二次执行幂等：索引已不存在 → `DROP INDEX IF EXISTS` 不抛错
    apply_schema(db.connect())
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_schema_v42_adds_refreshable_on_old_db(tmp_path):
    """v42：老库补 `refreshable` 列，且**补 NULL 而不是 0**。

    0 会被读成「确认可续期」，而升级前的行并没有这个判定；NULL 才是
    「未判定、不展示」。补成 0 的后果是管理台对全部老凭证都声称可续期。
    """
    from src.db.conn import Database
    from src.db.migrate import SCHEMA_VERSION, apply_schema

    db = Database(tmp_path / "legacy41.sqlite3")
    apply_schema(db.connect())
    db.connect().execute(
        "INSERT INTO credentials (id, provider, data_enc, created_at)"
        " VALUES ('c1', 'codebuddy', X'00', 1)")
    db.connect().execute("ALTER TABLE credentials DROP COLUMN refreshable")
    db.connect().execute("PRAGMA user_version = 41")
    db.connect().commit()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(credentials)")}
    assert "refreshable" in columns
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert db.connect().execute(
        "SELECT refreshable FROM credentials WHERE id = 'c1'").fetchone()[0] is None
    # 幂等
    apply_schema(db.connect())
    db.close()


def test_schema_v45_creates_hourly_dim_on_old_db(tmp_path):
    """v45：老库升级后建出 `usage_hourly_dim`，且维度列是 NOT NULL 哨兵。

    三个维度列必须是 `NOT NULL DEFAULT ''`——可空主键会让 `ON CONFLICT` 失效
    （SQLite 里 NULL ≠ NULL），增量累加退化成无限 INSERT。
    """
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("CREATE TABLE credentials (id TEXT PRIMARY KEY, provider TEXT NOT NULL,"
                 " data_enc BLOB NOT NULL, created_at INTEGER NOT NULL)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1]: row for row in db.connect().execute(
        "PRAGMA table_info(usage_hourly_dim)")}
    assert columns, "usage_hourly_dim 未建立"
    for name in ("credential_id", "api_key_id", "error_type"):
        # notnull 在下标 3，dflt_value 在 4
        assert columns[name][3] == 1, f"{name} 必须 NOT NULL"
        assert columns[name][4] == "''", f"{name} 默认值必须是空串哨兵"
    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    # 同键 upsert 真的合并（真实跑一次累加，确认主键生效）
    db.connect().execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model, requests) "
        "VALUES (1, 'u', 'trae', 'm', 1)")
    db.connect().execute(
        "INSERT INTO usage_hourly_dim (hour_utc, username, provider, model, requests) "
        "VALUES (1, 'u', 'trae', 'm', 1) "
        "ON CONFLICT(hour_utc, username, provider, model, credential_id, api_key_id,"
        " error_type) DO UPDATE SET requests = requests + excluded.requests")
    db.connect().commit()
    total = db.connect().execute(
        "SELECT COUNT(*) n, SUM(requests) s FROM usage_hourly_dim").fetchone()
    assert tuple(total) == (1, 2)
    # 幂等：再跑一次不报错
    apply_schema(db.connect())
    db.close()


def test_migrate_adds_log_attribution_columns_to_legacy_db(tmp_path):
    """老库升级：log_events 补 provider / credential_id，历史行为 NULL，重复启动不报错。

    日志归因（v46）：多账号池下「这条错误来自哪个渠道 / 哪个凭证」是最高频的
    排障问题。补列前写入的行没有这两个事实，只能为 NULL（不回溯），NULL 不
    匹配任何筛选条件——读路径按「未标注」处理。
    """
    from src.db.migrate import SCHEMA_VERSION

    db = Database(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute(
        "CREATE TABLE log_events ("
        " seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
        " level TEXT NOT NULL, logger TEXT NOT NULL, message TEXT NOT NULL,"
        " request_id TEXT)")
    conn.execute(
        "INSERT INTO log_events (ts, level, logger, message, request_id)"
        " VALUES (1, 'INFO', 'src.x', '升级前写入', 'req-old')")
    conn.commit()

    for _ in range(2):                    # 幂等：重复启动不报错
        with sqlite3.connect(db.path) as raw:
            apply_schema(raw)

    with sqlite3.connect(db.path) as raw:
        columns = {row[1] for row in raw.execute("PRAGMA table_info(log_events)")}
        names = {row[1] for row in raw.execute("PRAGMA index_list(log_events)")}
        row = raw.execute(
            "SELECT provider, credential_id FROM log_events").fetchone()
        version = raw.execute("PRAGMA user_version").fetchone()[0]
    assert {"provider", "credential_id"} <= columns
    # 历史行两列为 NULL（不回溯），读路径按「未标注」处理
    assert row == (None, None)
    # 筛选索引由迁移循环在补列之后建（schema.sql 里没有，否则老库会 no such column）
    assert {"idx_log_events_provider", "idx_log_events_credential"} <= names
    assert version == SCHEMA_VERSION


def test_legacy_db_upgrade_adds_checkin_manual_required(tmp_path):
    """老库升级：checkin_events 无 manual_required 时补列，历史行取默认 0。

    历史行无法区分「未配侧车」与真失败，一律按原口径（0=普通失败/成功），
    只有升级后的新记录才会被标 manual_required。
    """
    db = Database(tmp_path / "legacy-manual.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE checkin_events (
            id TEXT PRIMARY KEY, credential_id TEXT NOT NULL, ts INTEGER NOT NULL,
            ok INTEGER NOT NULL, already INTEGER NOT NULL DEFAULT 0,
            credit REAL, code INTEGER, message TEXT NOT NULL DEFAULT '',
            trigger TEXT NOT NULL DEFAULT 'auto')
    """)
    conn.execute("INSERT INTO checkin_events (id, credential_id, ts, ok)"
                 " VALUES ('chk_old', 'cred_1', 1, 0)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(checkin_events)")}
    assert "manual_required" in columns
    legacy = db.connect().execute(
        "SELECT manual_required FROM checkin_events WHERE id = 'chk_old'").fetchone()
    assert legacy[0] == 0
    # 补列后可写 1 并读回
    db.connect().execute(
        "INSERT INTO checkin_events (id, credential_id, ts, ok, manual_required)"
        " VALUES ('chk_new', 'cred_1', 2, 0, 1)")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT manual_required FROM checkin_events WHERE id = 'chk_new'"
    ).fetchone()[0] == 1
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_provider_settings_table(tmp_path):
    """老库升级（v53）：无 provider_settings 表时补建，旧全局覆盖不受影响。

    provider_settings 是**新增表**，不需要 _MIGRATION_COLUMNS；schema.sql 的
    CREATE TABLE IF NOT EXISTS 对老库同样生效。升级后表为空 = 无渠道覆盖，
    全部回落全局/环境变量，行为与升级前一致。
    """
    db = Database(tmp_path / "legacy-provider.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE runtime_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL)
    """)
    conn.execute("INSERT INTO runtime_settings VALUES ('default_model', 'glm-5.2', 1)")
    conn.commit()
    conn.close()

    apply_schema(db.connect())
    tables = {row[0] for row in db.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "provider_settings" in tables
    # 老库既有全局覆盖保留
    assert db.connect().execute(
        "SELECT value FROM runtime_settings WHERE key = 'default_model'").fetchone()[0] == "glm-5.2"
    # 新表为空，且可写可读
    from src.db.repo import ProviderSettingsRepository

    repo = ProviderSettingsRepository(db)
    assert repo.load_provider() == {}
    repo.set_provider("raccoon", "raccoon_auto_login", "true")
    assert repo.load_provider() == {"raccoon": {"raccoon_auto_login": "true"}}

    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_legacy_db_upgrade_adds_input_tokens_estimate(tmp_path):
    """老库升级（v54）：usage_events 补 input_tokens_estimate，历史行为 NULL。"""
    db = Database(tmp_path / "legacy-calib.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE usage_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, ok INTEGER NOT NULL,
            input_tokens INTEGER)
    """)
    conn.execute("INSERT INTO usage_events (id, ts, username, provider, model, ok,"
                 " input_tokens) VALUES ('old', 1, 'u', 'trae', 'm', 1, 100)")
    conn.commit()
    conn.close()
    apply_schema(db.connect())
    columns = {row[1] for row in db.connect().execute(
        "PRAGMA table_info(usage_events)")}
    assert "input_tokens_estimate" in columns
    assert db.connect().execute(
        "SELECT input_tokens_estimate FROM usage_events WHERE id = 'old'"
    ).fetchone()[0] is None
    # 补列后可写可读
    db.connect().execute(
        "UPDATE usage_events SET input_tokens_estimate = 50.5 WHERE id = 'old'")
    db.connect().commit()
    assert db.connect().execute(
        "SELECT input_tokens_estimate FROM usage_events WHERE id = 'old'"
    ).fetchone()[0] == 50.5
    from src.db.migrate import SCHEMA_VERSION

    assert db.connect().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    db.close()


def test_migrate_adds_tool_usage_columns_to_legacy_db(tmp_path):
    """COD-335：老库补工具计量列（events / hourly / hourly_dim），幂等且可写。"""
    from src.db.migrate import apply_schema

    db = Database(tmp_path / "legacy_tool.sqlite3")
    conn = sqlite3.connect(db.path)
    conn.execute("""
        CREATE TABLE usage_events (
            id TEXT PRIMARY KEY, ts INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, credential_id TEXT, model TEXT NOT NULL,
            ok INTEGER NOT NULL, error_type TEXT, input_tokens INTEGER,
            output_tokens INTEGER, reasoning_tokens INTEGER, credit REAL)
    """)
    conn.execute("""
        CREATE TABLE usage_hourly (
            hour_utc INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0, ok_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour_utc, username, provider, model))
    """)
    conn.execute("""
        CREATE TABLE usage_hourly_dim (
            hour_utc INTEGER NOT NULL, username TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL,
            credential_id TEXT NOT NULL DEFAULT '',
            api_key_id TEXT NOT NULL DEFAULT '',
            error_type TEXT NOT NULL DEFAULT '',
            requests INTEGER NOT NULL DEFAULT 0, ok_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (hour_utc, username, provider, model,
                         credential_id, api_key_id, error_type))
    """)
    conn.commit()
    conn.close()

    apply_schema(db.connect())

    event_cols = {r[1] for r in db.connect().execute(
        "PRAGMA table_info(usage_events)")}
    assert {"tool_type", "tool_calls", "tool_results"} <= event_cols
    for table in ("usage_hourly", "usage_hourly_dim"):
        cols = {r[1] for r in db.connect().execute(f"PRAGMA table_info({table})")}
        assert {"tool_calls", "tool_ok_count"} <= cols, table
    apply_schema(db.connect())                      # 二次执行幂等
