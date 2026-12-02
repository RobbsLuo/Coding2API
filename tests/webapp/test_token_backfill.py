"""启动一次性 token 列回填任务：不阻塞启动、失败只记日志、完成写一条汇总审计。

回归背景：这些 UPDATE 以前发生在读路径上（`GET /api/credentials` → `list_all`），
写锁竞争 / BUSY / 只读副本会让 GET 直接 500，且改列没有审计。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3

from fastapi.testclient import TestClient

from src.audit.actions import ACTION_CREDENTIAL_TOKEN_BACKFILL, ACTION_LABELS, ACTIONS
from src.config import Settings
from src.main import _backfill_credential_tokens, build_app
from tests.helpers.constants import SECRET


class _FakeCredentials:
    def __init__(self, filled: int = 0, error: Exception | None = None) -> None:
        self.filled = filled
        self.error = error
        self.calls = 0

    def backfill_token_columns(self) -> int:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.filled


class _FakeAudit:
    def __init__(self, error: Exception | None = None) -> None:
        self.events: list[dict] = []
        self.error = error

    def record(self, **kwargs) -> str:
        if self.error is not None:
            raise self.error
        self.events.append(kwargs)
        return "audit_fake"


def test_backfill_action_is_registered():
    """新动作必须进 ACTIONS 与标签表，否则审计页筛选下拉查不到它。"""
    assert ACTION_CREDENTIAL_TOKEN_BACKFILL in ACTIONS
    assert ACTION_LABELS[ACTION_CREDENTIAL_TOKEN_BACKFILL]


async def test_backfill_records_one_summary_audit_with_filled_count():
    credentials = _FakeCredentials(filled=3)
    audit = _FakeAudit()
    assert await _backfill_credential_tokens(credentials, audit) is None
    assert credentials.calls == 1
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event["action"] == ACTION_CREDENTIAL_TOKEN_BACKFILL
    assert event["actor"] == "system"
    assert "filled=3" in event["detail"]
    assert "elapsed_ms=" in event["detail"]


async def test_backfill_noop_does_not_write_audit():
    """没有待回填行时不留审计：每次重启一条空记录只会刷量。"""
    credentials = _FakeCredentials(filled=0)
    audit = _FakeAudit()
    await _backfill_credential_tokens(credentials, audit)
    assert audit.events == []


async def test_backfill_write_failure_only_logs_warning(caplog):
    """写锁竞争 / 只读库：记 WARNING 后返回，服务照常启动、下次启动重试。"""
    credentials = _FakeCredentials(error=sqlite3.OperationalError("database is locked"))
    audit = _FakeAudit()
    with caplog.at_level(logging.WARNING):
        await _backfill_credential_tokens(credentials, audit)
    assert audit.events == []
    assert "回填凭证 token 列失败" in caplog.text


async def test_audit_failure_only_logs_warning(caplog):
    """审计写失败不回滚已完成回填（幂等，下次启动 filled=0），也不抛。"""
    credentials = _FakeCredentials(filled=2)
    audit = _FakeAudit(error=sqlite3.OperationalError("database is locked"))
    with caplog.at_level(logging.WARNING):
        await _backfill_credential_tokens(credentials, audit)
    assert "审计写入失败" in caplog.text


def test_lifespan_awaits_pending_backfill_on_shutdown(tmp_path, monkeypatch):
    """关机时回填任务若还在跑（大库解密慢）要收尾，别把写带出事件循环。"""
    started = []

    async def _slow_backfill(credentials, audit):
        started.append(True)
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            started.append("cancelled")
            raise

    monkeypatch.setattr("src.main._backfill_credential_tokens", _slow_backfill)
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path))
    app = build_app(settings)
    with TestClient(app):
        assert started == [True]
    assert started == [True, "cancelled"]


def test_get_credentials_survives_write_failure(admin_client):
    """写锁 BUSY / 只读副本：GET /api/credentials 仍是 200 且 token 字段完整。"""
    app, client = admin_client
    credentials = app.state.services.credentials
    credential_id = credentials.add(provider="codebuddy",
                                    credential_data={"bearer_token": "plain"})
    # 模拟升级前的老库行 + 写路径全挂（等价 PRAGMA query_only=ON）
    db = credentials._db
    db.connect().execute(
        "UPDATE credentials SET token_expires_at = NULL, token_issued_at = NULL, "
        "refreshable = NULL WHERE id = ?", (credential_id,))
    db.connect().commit()

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    original = db.transaction
    db.transaction = _boom
    try:
        response = client.get("/api/credentials")
    finally:
        db.transaction = original
    assert response.status_code == 200
    row = next(item for item in response.json()["credentials"]
               if item["id"] == credential_id)
    assert row["token_expires_at"] == 0        # 派生值照常下发（未知 = 0）
    assert row["refreshable"] is None