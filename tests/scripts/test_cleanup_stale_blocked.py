"""scripts/cleanup_stale_blocked.py 的判定与删除测试。

背景（2026-10-26 实测）：`deepseek-v4.1-flash-1017` 只有 officeAce 的
`/v2/models` 挂着，探活判死后请求扇出到 codebuddy / codearts /
codebuddy_intl，三家各回「无此模型」→ 8 条负缓存写在了**从没有该模型**的
渠道上。负缓存的语义是「该后端无此模型」，前提是该后端曾被问过这个模型；
目录里没有 → 这条缓存拦不到任何东西 → 是噪声。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from src.db.conn import Database
from src.db.migrate import apply_schema
from tests.helpers.paths import load_script

CLEAN = load_script("cleanup_stale_blocked")


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "t.sqlite3")
    apply_schema(database.connect())
    yield database
    database.close()


def _credential(conn, provider: str) -> str:
    conn.execute(
        "INSERT INTO credentials (id, provider, data_enc, enabled, disabled, created_at) "
        "VALUES (?, ?, ?, 1, 0, ?)", (f"cred_{provider}", provider, b"{}", int(time.time())))
    return f"cred_{provider}"


def _blocked(conn, credential_id: str, model: str, *,
             until: int | None = None, reason: str = "blocked") -> None:
    conn.execute(
        "INSERT INTO credential_model_cooldowns "
        "(credential_id, model, cooling_until, hits, reason) VALUES (?,?,?,?,?)",
        (credential_id, model, until if until is not None else int(time.time()) + 3600,
         1, reason))


def _catalog(data_dir: Path, tables: dict[str, list[str]]) -> None:
    payload = {"version": 1, "providers": {
        provider_id: {"saved_at": time.time(),
                      "models": [{"id": model_id} for model_id in models]}
        for provider_id, models in tables.items()}}
    (data_dir / "model_catalog.json").write_text(
        json.dumps(payload), encoding="utf-8")


def test_stale_rows_only_when_channel_never_had_the_model(db, tmp_path):
    """目录里没有该模型的渠道 → 负缓存是扇出噪声；目录里有的 → 保留。"""
    conn = db.connect()
    _credential(conn, "officeace")
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_officeace", "deepseek-v4.1-flash-1017")
    _blocked(conn, "cred_codebuddy", "deepseek-v4.1-flash-1017")
    conn.commit()
    _catalog(tmp_path, {"officeace": ["deepseek-v4.1-flash-1017"],
                        "codebuddy": ["deepseek-v4.1-flash"]})

    tables = CLEAN._catalog_models(tmp_path)
    stale = CLEAN.stale_rows(conn, tables)
    assert [(row[0], row[1]) for row in stale] == [
        ("codebuddy", "deepseek-v4.1-flash-1017")]


def test_expired_and_non_blocked_rows_are_ignored(db, tmp_path):
    """已过期的负缓存与其它 reason（模型限流）都不是本脚本的目标。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "gone", until=int(time.time()) - 1)
    _blocked(conn, "cred_codebuddy", "limited", reason="model")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})

    stale = CLEAN.stale_rows(conn, CLEAN._catalog_models(tmp_path))
    assert stale == []


def test_channels_absent_from_catalog_are_kept(db, tmp_path):
    """目录快照里没有该渠道 → 无从判断，保守保留（不删）。"""
    conn = db.connect()
    _credential(conn, "kilo")
    _blocked(conn, "cred_kilo", "m")
    conn.commit()
    _catalog(tmp_path, {"officeace": ["m"]})

    stale = CLEAN.stale_rows(conn, CLEAN._catalog_models(tmp_path))
    assert stale == []


def test_include_known_also_returns_catalogued_models(db, tmp_path):
    """`--all` 连「目录里登记过」的也返回（上游已恢复时强制清理）。"""
    conn = db.connect()
    _credential(conn, "officeace")
    _blocked(conn, "cred_officeace", "m")
    conn.commit()
    _catalog(tmp_path, {"officeace": ["m"]})

    tables = CLEAN._catalog_models(tmp_path)
    assert CLEAN.stale_rows(conn, tables) == []
    known = CLEAN.stale_rows(conn, tables, include_known=True)
    assert [(row[0], row[1]) for row in known] == [("officeace", "m")]


def test_delete_rows_removes_only_targeted_entries(db, tmp_path):
    """删除只命中待清理的行，其余负缓存原样保留。"""
    conn = db.connect()
    _credential(conn, "officeace")
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_officeace", "m-ok")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"officeace": ["m-ok"], "codebuddy": ["other"]})

    stale = CLEAN.stale_rows(conn, CLEAN._catalog_models(tmp_path))
    assert CLEAN.delete_rows(conn, stale) == 1
    conn.commit()
    remaining = [row[0] for row in conn.execute(
        "SELECT model FROM credential_model_cooldowns")]
    assert remaining == ["m-ok"]


def test_missing_or_broken_catalog_deletes_nothing(db, tmp_path, capsys):
    """没有可读目录快照 → 无判据，一律不删（绝不能把负缓存清空）。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m")
    conn.commit()
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 3
    assert "无判据，不删任何行" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1

    # 快照损坏：同样不删
    (tmp_path / "model_catalog.json").write_text("{broken", encoding="utf-8")
    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 3
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1


def test_main_preview_and_apply(db, tmp_path, capsys):
    """预览不动库；`--apply` 删除并留备份。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 4
    assert "共 1 条负缓存" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--apply"]) == 4
    assert "已删除 1 条负缓存" in capsys.readouterr().out
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 0
    assert list(tmp_path.glob("t-*.sqlite3")), "apply 前必须留下备份"


def test_main_reports_nothing_to_clean(db, tmp_path, capsys):
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["m"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "结论：有数据·无需清理（no_matches，exit 0）" in out
    assert "没有需要清理的负缓存" not in out


def test_empty_dataset_is_not_reported_as_clean(db, tmp_path, capsys):
    """空库 + 有目录快照 → `empty_dataset`（exit 3），不能冒充「已清理」。"""
    _catalog(tmp_path, {"codebuddy": ["m"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 3
    out = capsys.readouterr().out
    assert "credential_model_cooldowns=0 行" in out
    assert "结论：无数据·无法判定（empty_dataset，exit 3）" in out
    assert "没有需要清理的负缓存" not in out


def test_apply_writes_audit_event_and_dry_run_does_not(db, tmp_path, capsys):
    """预览不写审计；`--apply` 与删除同事务写一条本脚本专用动作的审计。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 4
    capsys.readouterr()
    probe = sqlite3.connect(str(db_path))
    assert probe.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
    probe.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--apply"]) == 4
    assert "审计已写入" in capsys.readouterr().out
    probe = sqlite3.connect(str(db_path))
    rows = probe.execute("SELECT actor, action, detail FROM audit_events").fetchall()
    probe.close()
    assert len(rows) == 1
    actor, action, detail = rows[0]
    assert (actor, action) == ("system:script:cleanup_stale_blocked",
                              "stats.cleanup_stale_blocked")
    payload = json.loads(detail)
    assert payload["deleted"] == 1
    assert payload["groups"] == [
        {"key": ["codebuddy", "m-stale", "cred_codebuddy"], "deleted": 1}]
    assert payload["filter"]["include_known"] is False
    assert payload["range"]["since"] > 0
    assert Path(payload["db"]) == db_path.resolve()
    assert Path(payload["backup"]).is_file()


def test_apply_all_records_force_scope_in_audit(db, tmp_path, capsys):
    """`--all` 的强制清理口径要进审计（否则事后分不清是不是强制删的）。"""
    conn = db.connect()
    _credential(conn, "officeace")
    _blocked(conn, "cred_officeace", "m")
    conn.commit()
    _catalog(tmp_path, {"officeace": ["m"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--apply", "--all"]) == 4
    capsys.readouterr()
    probe = sqlite3.connect(str(db_path))
    detail = probe.execute(
        "SELECT detail FROM audit_events").fetchone()[0]
    probe.close()
    payload = json.loads(detail)
    assert payload["filter"]["include_known"] is True
    assert "--all" in payload["filter"]["rule"]


def test_apply_without_actual_deletions_writes_no_audit(db, tmp_path, capsys,
                                                        monkeypatch):
    """行在删除前被别的进程删掉（实际 0 行）→ 不留空审计。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()
    monkeypatch.setattr(CLEAN, "delete_rows", lambda conn, stale: 0)

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--apply"]) == 4
    assert "未写审计" in capsys.readouterr().out
    probe = sqlite3.connect(str(db_path))
    assert probe.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
    probe.close()


def test_main_rejects_missing_db(db, tmp_path):
    db.close()
    with pytest.raises(SystemExit):
        CLEAN.main(["--db", str(tmp_path / "nope.sqlite3")])


def _snapshot(db, tmp_path, *, journal: str) -> Path:
    """把 fixture 的库落成指定日志模式的「快照」并返回路径（模拟运维拷贝）。"""
    db_path = Path(db.path)
    db.close()
    conn = sqlite3.connect(str(db_path))
    assert conn.execute(f"PRAGMA journal_mode = {journal}").fetchone()[0].lower() == (
        journal.lower())
    conn.close()
    return db_path


def test_preview_does_not_touch_rollback_snapshot(db, tmp_path, capsys):
    """COD-169：回滚日志模式的快照，预览零写入（不改权限/哈希、不建边车）。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = _snapshot(db, tmp_path, journal="DELETE")
    db_path.chmod(0o644)                       # 让「被收紧成 0600」可被观测
    # 先取 stat 再取哈希：读文件只动 atime，反过来顺序会误报 mtime 变化。
    before_stat = db_path.stat()
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 4
    out = capsys.readouterr().out
    assert "共 1 条负缓存" in out
    assert "预览模式" in out
    after_stat = db_path.stat()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert stat.S_IMODE(after_stat.st_mode) == 0o644, "预览不得改库文件权限"
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert not list(tmp_path.glob("t.sqlite3-*")), "预览不得建 -wal/-shm"
    assert not list(tmp_path.glob("t-*.sqlite3")), "预览不得产生备份稿"
    assert sqlite3.connect(str(db_path)).execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1


def test_preview_does_not_touch_wal_snapshot(db, tmp_path, capsys):
    """COD-169：WAL 快照，预览同样不 chmod（边车若由 SQLite 自建也保持 0644）。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = _snapshot(db, tmp_path, journal="WAL")
    db_path.chmod(0o644)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 4
    assert "预览模式" in capsys.readouterr().out
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    for path in tmp_path.glob("t.sqlite3*"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644, (
            f"预览不得改 {path.name} 权限")


def test_apply_keeps_write_mode_contract(db, tmp_path, capsys):
    """COD-169：`--apply` 仍走可写连接——库与边车收成 0600、journal_mode 为 WAL。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = _snapshot(db, tmp_path, journal="DELETE")
    db_path.chmod(0o644)

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--apply"]) == 4
    assert "已删除 1 条负缓存" in capsys.readouterr().out
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600, "apply 路径保持收紧 0600"
    assert sqlite3.connect(str(db_path)).execute(
        "PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_main_state_flag_shares_common_validation(db, tmp_path, capsys):
    """`--state` 与另三脚本同口径：合法值继续，invalid_arg/未知值 exit 2 无 traceback。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()
    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                       "--state", "matches"]) == 4
    capsys.readouterr()
    for value in ("invalid_arg", "__no_such_state__"):
        assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path),
                           "--state", value]) == 2
        captured = capsys.readouterr()
        assert "结论：参数取值无效（invalid_arg，exit 2）" in captured.out
        assert "Traceback" not in captured.out + captured.err
        assert "IndexError" not in captured.out + captured.err


def test_help_documents_snapshot_then_preview_order(capsys):
    """--help 必须写明「先取快照，再只读预览」的顺序并点名 backup_db.py。"""
    with pytest.raises(SystemExit) as exc:
        CLEAN.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "先取快照，再只读预览" in out
    assert "scripts/backup_db.py" in out
    assert "--apply" in out
    assert "empty_dataset exit 3" in out
    for phrase in ("仅用于 CI/巡检自检结论态映射", "不参与数据筛选", "不触发开库"):
        assert phrase in out


def test_effective_non_blocked_cooldowns_are_reported_not_deleted(db, tmp_path, capsys):
    """额度类（非 blocked）仍在生效的冷却只报告、不清理，并提示人工查凭证（COD-343）。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-limited", reason="model",
             until=int(time.time()) + 600)
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()

    # 只有非 blocked 冷却、无待清负缓存 → no_matches(exit 0)，但有效冷却要露出。
    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "另有 1 条仍在生效的非 blocked 模型冷却" in out
    assert "m-limited" in out and "reason=model" in out
    # 只报告不删除：那一行必须还在库里。
    with sqlite3.connect(str(db_path)) as raw:
        assert raw.execute(
            "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1


def test_preview_reports_zero_effective_cooldowns_when_none(db, tmp_path, capsys):
    """无有效非 blocked 冷却时也要给一行「0 条」，不误导成「库是空的」。"""
    conn = db.connect()
    _credential(conn, "codebuddy")
    _blocked(conn, "cred_codebuddy", "m-stale")  # blocked，不计入有效非 blocked
    conn.commit()
    _catalog(tmp_path, {"codebuddy": ["other"]})
    db_path = Path(db.path)
    db.close()

    assert CLEAN.main(["--db", str(db_path), "--data-dir", str(tmp_path)]) == 4
    assert "另有 0 条仍在生效的非 blocked 模型冷却" in capsys.readouterr().out
