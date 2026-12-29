"""scripts/failure_baseline.py 的分组、窗口与点名基线合计测试（只读）。"""

from __future__ import annotations

import sqlite3

from src.db.conn import Database
from src.db.migrate import apply_schema
from tests.helpers.paths import load_script

BASELINE = load_script("failure_baseline")


def _seed(path) -> None:
    """三条点名基线各跨多个 model/user，复现 302 / 184 / 68 的合计口径。"""
    database = Database(path)
    apply_schema(database.connect())
    conn = database.connect()
    ts = 1_700_000_000

    def add(provider: str, error_type: str, user: str, model: str, n: int) -> None:
        for i in range(n):
            conn.execute(
                "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
                " VALUES (?, ?, ?, ?, ?, 0, ?)",
                (f"{provider}-{error_type}-{user}-{model}-{i}", ts + i, user, provider,
                 model, error_type),
            )

    add("zen", "invalid_request", "admin", "glm-4", 2)
    add("zen", "invalid_request", "admin", "glm-5", 300)
    add("raccoon", "account_restricted", "admin", "m1", 84)
    add("raccoon", "account_restricted", "bob", "m2", 100)
    add("trae", "endpoint_rate_limited", "bob", "m1", 60)
    add("trae", "endpoint_rate_limited", "bob", "m2", 8)
    # 成功行与非点名错误不得计入
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
        " VALUES (?, ?, ?, ?, ?, 1, NULL)",
        ("ok-row", ts, "admin", "zen", "glm-4"),
    )
    add("qoder", "invalid_request", "admin", "m1", 5)
    conn.commit()
    database.close()


def test_named_baselines_sum_across_models_and_users(tmp_path, capsys):
    """点名基线按 (provider, error_type) 合计，不因跨 model/user 或 Top N 截断。"""
    path = tmp_path / "base.sqlite3"
    _seed(path)
    rc = BASELINE.main([
        "--db", str(path), "--since", "2023-11-01 00:00:00",
        "--until", "2023-12-01 00:00:00", "--top", "1",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "zen" in out and "302" in out
    assert "184" in out
    assert "68" in out
    # 非点名错误不进入基线核对
    tail = out.split("点名基线核对", 1)[1]
    assert "qoder" not in tail


def test_missing_db_and_empty_window(tmp_path, capsys):
    """库不存在返回 2；窗口内无失败时基线打印 0 且不带时间范围。"""
    assert BASELINE.main(["--db", str(tmp_path / "nope.sqlite3")]) == 2
    assert "库不存在" in capsys.readouterr().err

    path = tmp_path / "empty.sqlite3"
    _seed(path)
    rc = BASELINE.main([
        "--db", str(path), "--since", "2020-01-01 00:00:00",
        "--until", "2020-01-02 00:00:00",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    tail = out.split("点名基线核对", 1)[1]
    assert tail.count("0") >= 3


def test_named_baseline_breakdown_credential_bucket_model(tmp_path, capsys):
    """点名基线附凭证 / 5 分钟桶 / 上游目标归因（COD-353 复现口径）。"""
    path = tmp_path / "breakdown.sqlite3"
    database = Database(path)
    apply_schema(database.connect())
    conn = database.connect()
    ts = 1_700_000_000
    for i in range(3):
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, credential_id,"
            " model, ok, error_type) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
            (f"n{i}", ts + i * 300, "admin", "codebuddy_intl",
             "cred_abcdef0123456789", "deepseek-v4.1-flash", "network_error"),
        )
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
        " VALUES (?, ?, ?, ?, ?, 0, ?)",
        ("legacy", ts + 600, "bob", "codebuddy_intl", "m2", "network_error"),
    )
    # 非点名渠道 / 错误类型不进归因明细
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
        " VALUES (?, ?, ?, ?, ?, 0, ?)",
        ("other", ts, "bob", "zen", "glm-4", "network_error"),
    )
    conn.commit()
    database.close()

    rc = BASELINE.main([
        "--db", str(path), "--since", "2023-11-01 00:00:00",
        "--until", "2023-12-01 00:00:00",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    detail = out.split("归因明细 codebuddy_intl / network_error", 1)[1]
    assert "codebuddy_intl" in out and "      4" in out
    # 凭证维：同一凭证 3 条排在前面，缺凭证的归 '-' 单列
    assert "cred_abcde" in detail and "      3" in detail
    assert "legacy" not in detail
    # 5 分钟桶与上游目标
    assert "deepseek-v4.1-flash" in detail and "m2" in detail
    assert "glm-4" not in detail


def test_last_hours_anchor_and_read_only(tmp_path, capsys):
    """--last-hours 以库内最新明细为锚点，且脚本以只读模式打开库。"""
    path = tmp_path / "anchor.sqlite3"
    _seed(path)
    # 只读打开时无法写入：脚本跑完库仍不含额外行
    conn = sqlite3.connect(path)
    before = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
    conn.close()

    rc = BASELINE.main(["--db", str(path), "--last-hours", "24"])
    assert rc == 0
    assert "点名基线核对" in capsys.readouterr().out
    conn = sqlite3.connect(path)
    after = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
    conn.close()
    assert after == before


def test_credential_diagnostics_single_vs_account_level(tmp_path):
    """按凭证数区分单凭证受限 / 账号级上游风控，并带控制组成功数。"""
    path = tmp_path / "diag.sqlite3"
    database = Database(path)
    apply_schema(database.connect())
    conn = database.connect()
    ts = 1_700_000_000
    for cid in ("cred_a", "cred_b"):
        conn.execute(
            "INSERT INTO credentials (id, provider, nickname, data_enc, created_at)"
            " VALUES (?, 'raccoon', '', 'x', ?)", (cid, ts))
    conn.execute(
        "INSERT INTO credentials (id, provider, nickname, data_enc, created_at)"
        " VALUES ('cred_c', 'raccoon', '', 'x', ?)", (ts,))
    for i in range(3):
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, credential_id,"
            " model, ok, error_type) VALUES (?, ?, 'u', 'raccoon', 'cred_a', 'm', 0,"
            " 'account_restricted')", (f"a{i}", ts + i))
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model,"
        " ok, error_type) VALUES ('s1', ?, 'u', 'raccoon', 'cred_c', 'm', 1, NULL)",
        (ts,))
    conn.commit()

    single = BASELINE.credential_diagnostics(
        conn, "raccoon", "account_restricted", ts - 1, ts + 10)
    assert single["verdict"] == "单凭证受限"
    assert single["ids"] == ["cred_a"]
    assert [tuple(row) for row in single["successes"]] == [("cred_c", 1)]
    assert single["total"] == 3

    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model,"
        " ok, error_type) VALUES ('b1', ?, 'u', 'raccoon', 'cred_b', 'm', 0,"
        " 'account_restricted')", (ts,))
    conn.commit()
    account = BASELINE.credential_diagnostics(
        conn, "raccoon", "account_restricted", ts - 1, ts + 10)
    assert account["verdict"] == "部分凭证受限（2/3）"
    # 两个凭证全部受限 → 账号级（把第三个也补上）
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model,"
        " ok, error_type) VALUES ('c1', ?, 'u', 'raccoon', 'cred_c', 'm', 0,"
        " 'account_restricted')", (ts,))
    conn.commit()
    account = BASELINE.credential_diagnostics(
        conn, "raccoon", "account_restricted", ts - 1, ts + 10)
    assert account["verdict"] == "账号级上游风控"
    database.close()


def test_credential_diagnostics_handles_missing_credential_ids(tmp_path):
    """历史行没有 credential_id 时不猜结论，单独标「无法按凭证归因」。"""
    path = tmp_path / "legacy.sqlite3"
    database = Database(path)
    apply_schema(database.connect())
    conn = database.connect()
    conn.execute(
        "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
        " VALUES ('x', 1, 'u', 'raccoon', 'm', 0, 'account_restricted')")
    conn.commit()
    diag = BASELINE.credential_diagnostics(conn, "raccoon",
                                           "account_restricted", 0, 10)
    assert diag["verdict"] == "无法按凭证归因（历史行无 credential_id）"
    assert diag["ids"] == []
    database.close()
