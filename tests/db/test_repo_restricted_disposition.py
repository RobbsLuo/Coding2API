"""受限凭证自动处置：48h 无成功且受限 ≥10 暂停；整渠道 72h 无成功升级告警。"""

from __future__ import annotations

import json

from src.provider.base import ErrKind

NOW = 10_000_000


def _event(db, *, cid: str, provider: str, ts: int, ok: int = 0,
           error_type: str | None = "account_restricted", suffix: str = "") -> None:
    db.connect().execute(
        "INSERT INTO usage_events (id, ts, username, provider, credential_id, model,"
        " ok, error_type) VALUES (?, ?, 'u', ?, ?, 'm', ?, ?)",
        (f"e-{cid}-{ts}-{suffix}", ts, provider, cid, ok, error_type))
    db.connect().commit()


def test_auto_restricted_disposition_pauses_silent_credential(repo):
    credentials, db = repo
    cid = credentials.add(provider="raccoon", credential_data={})
    for i in range(10):
        _event(db, cid=cid, provider="raccoon", ts=NOW - 47 * 3600 + i)
    paused = credentials.auto_restricted_disposition(NOW)
    assert paused == [cid]
    row = db.connect().execute(
        "SELECT cooling_until, cooling_kind, health, routing_weight "
        "FROM credentials WHERE id = ?", (cid,)).fetchone()
    assert row["cooling_until"] == NOW + 12 * 3600
    assert row["cooling_kind"] == ErrKind.RESTRICTED.value
    assert row["health"] == 0
    # REQ-67 要求自动暂停同时降低调度权重（同健康档内垫底的备用号）
    assert row["routing_weight"] == credentials.AUTO_RESTRICTED_WEIGHT
    events = db.connect().execute(
        "SELECT event, reason FROM credential_events WHERE credential_id = ?",
        (cid,)).fetchall()
    assert (events[0]["event"], events[0]["reason"]) == (
        "cooldown_start", ErrKind.RESTRICTED.value)
    # 处置留审计：执行人 / 时间 / 动作 / 受限次数 / 窗口 / 新冷却与权重
    audits = db.connect().execute(
        "SELECT actor, action, target, detail FROM audit_events").fetchall()
    assert len(audits) == 1
    assert audits[0]["actor"] == "system:task:alerting"
    assert audits[0]["action"] == "credential.auto_suspend"
    assert audits[0]["target"] == cid
    detail = json.loads(audits[0]["detail"])
    assert detail == {
        "credential_id": cid, "restricted": 10,
        "window_seconds": 48 * 3600,
        "cooling_until": NOW + 12 * 3600,
        "routing_weight": credentials.AUTO_RESTRICTED_WEIGHT,
    }


def test_auto_restricted_disposition_skips_success_recent_mixed_and_disabled(repo):
    credentials, db = repo
    young = credentials.add(provider="raccoon", credential_data={})
    succeeded = credentials.add(provider="raccoon", credential_data={})
    mixed = credentials.add(provider="raccoon", credential_data={})
    disabled = credentials.add(provider="raccoon", credential_data={})
    credentials.set_enabled(disabled, False, now=NOW)
    # 9 次受限：未达 ≥10 阈值
    for i in range(9):
        _event(db, cid=young, provider="raccoon", ts=NOW - 3000 + i)
    # 10 次受限 + 1 次成功：不是「只有受限」
    for i in range(10):
        _event(db, cid=succeeded, provider="raccoon", ts=NOW - 47 * 3600 + i)
    _event(db, cid=succeeded, provider="raccoon", ts=NOW - 60, ok=1,
           error_type=None)
    # 10 次受限 + 1 次其他失败：不是「只有受限」
    for i in range(10):
        _event(db, cid=mixed, provider="raccoon", ts=NOW - 47 * 3600 + i)
    _event(db, cid=mixed, provider="raccoon", ts=NOW - 60, error_type="network_error")
    # 满足阈值但已停用：UPDATE 命中 0 行也不报错
    for i in range(10):
        _event(db, cid=disabled, provider="raccoon", ts=NOW - 47 * 3600 + i)
    assert credentials.auto_restricted_disposition(NOW) == []


def test_restricted_provider_escalation_lists_only_dead_providers(repo):
    credentials, db = repo
    dead = credentials.add(provider="raccoon", credential_data={})
    alive = credentials.add(provider="raccoon_intl", credential_data={})
    quiet = credentials.add(provider="trae", credential_data={})
    for i in range(20):
        _event(db, cid=dead, provider="raccoon", ts=NOW - 70 * 3600 + i)
    for i in range(20):
        _event(db, cid=alive, provider="raccoon_intl", ts=NOW - 70 * 3600 + i)
    _event(db, cid=alive, provider="raccoon_intl", ts=NOW - 60, ok=1, error_type=None)
    for i in range(19):
        _event(db, cid=quiet, provider="trae", ts=NOW - 70 * 3600 + i)
    assert credentials.restricted_provider_escalations(NOW) == [{
        "provider": "raccoon", "error_type": "account_restricted",
        "restricted": 20}]


def test_auto_restricted_disposition_keeps_lower_existing_weight(repo):
    """已显式设成更低权重的凭证不被抬高（只压到垫底，不把更靠后的号提上来）。"""
    credentials, db = repo
    cid = credentials.add(provider="raccoon", credential_data={})
    credentials.set_routing_weight(cid, -500)
    for i in range(10):
        _event(db, cid=cid, provider="raccoon", ts=NOW - 47 * 3600 + i)
    assert credentials.auto_restricted_disposition(NOW) == [cid]
    row = db.connect().execute(
        "SELECT routing_weight FROM credentials WHERE id = ?", (cid,)).fetchone()
    assert row["routing_weight"] == -500
