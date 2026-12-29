"""运维告警：AlertTask 静默去重、webhook 投递与脱敏。"""

from __future__ import annotations

import asyncio
import json
import time

import httpx

from src.tasks.alerting import SEVERITY_CRITICAL, SEVERITY_WARNING, Alert
from src.tasks.status import TASK_BY_KEY
from tests.tasks._alerting_support import StubCredentials as _StubCredentials
from tests.tasks._alerting_support import make_alert_task as _task


async def test_alert_task_disabled_returns_none(tmp_path):
    task, alerts, db = _task(tmp_path, enabled=lambda: False)
    assert await task.run_once() is None
    assert alerts.recent() == []
    db.close()

async def test_alert_task_fires_and_records_without_webhook(tmp_path):
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        now=lambda: 1000)
    report = await task.run_once()
    assert report == {"evaluated": 1, "fired": 1, "suppressed": 0, "pending": 0,
                      "resolved": 0, "delivered": 0}
    row = alerts.recent()[0]
    assert row["rule"] == "pool_empty" and row["delivered"] == 0
    assert row["delivery_error"] is None
    assert json.loads(row["detail"])["ready"] == 0
    db.close()

async def test_alert_task_silences_repeats_until_resolved(tmp_path):
    """投递成功的周期内只落一次：静默窗过了也仍是 suppressed，不再产生提醒行。

    旧实现按静默窗（默认 30 分钟）放行提醒行：持续数小时的状态（`credit_expiring`
    每 30 分钟一条、`task_failed` 每小时一条）会把 `/api/alerts` 刷出几百条未恢复
    行、侧栏角标飙到三位数。现在确认恢复前不重复落库 / 推送。

    抑制的前提是「上一次投递成功」——未配 webhook、投递失败不抑制（见
    `test_alert_task_retries_after_delivery_failure`），故这里配一个成功 webhook。
    """
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    creds = _StubCredentials(counts={"total": 1, "ready": 0})
    task, alerts, db = _task(
        tmp_path, credentials=creds,
        webhook_url=lambda: "https://hook.example/a", client=client,
        silence_minutes=lambda: 30, clear_ticks=lambda: 1, now=lambda: 1000)
    first = await task.run_once()
    assert first["fired"] == 1 and first["delivered"] == 1
    # 静默窗内：命中但被抑制，不再落库
    second = await task.run_once()
    assert second == {"evaluated": 1, "fired": 0, "suppressed": 1, "pending": 0,
                      "resolved": 0, "delivered": 0}
    assert len(alerts.recent()) == 1
    # 静默窗过了仍命中 → 仍是 suppressed，不产生第二条未恢复行
    task._now = lambda: 1000 + 30 * 60
    third = await task.run_once()
    assert third["fired"] == 0 and third["suppressed"] == 1
    assert len(alerts.recent()) == 1
    # 确认恢复
    creds._counts = {"total": 1, "ready": 1}
    assert (await task.run_once())["resolved"] == 1
    assert alerts.recent()[0]["resolved_at"] == 1000 + 30 * 60
    # 恢复后再次命中 → 新周期重新落一行
    creds._counts = {"total": 1, "ready": 0}
    task._now = lambda: 1000 + 60 * 60
    assert (await task.run_once())["fired"] == 1
    assert len(alerts.recent()) == 2
    await client.aclose()
    db.close()

async def test_alert_task_silence_zero_always_fires(tmp_path):
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        silence_minutes=lambda: 0, now=lambda: 1000)
    await task.run_once()
    await task.run_once()
    assert len(alerts.recent()) == 2
    db.close()


async def test_alert_task_delivery_failure_retries_after_silence_until_success(tmp_path):
    """投递失败（delivered=False, delivery_error 非空）不写入抑制标记：

    失败后按既有静默窗限速重试：窗内不重投（避免每轮刷未恢复行），窗过继续
    重投直到投递成功；成功后按原逻辑在静默窗内/过期后都不再重复落库/推送。
    """
    state = {"fail": True}
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(500 if state["fail"] else 200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", client=client,
        silence_minutes=lambda: 30, clear_ticks=lambda: 1, now=lambda: 1000)
    # 第一轮：投递失败 → 落库一行（delivered=0 + delivery_error），不写入抑制标记
    first = await task.run_once()
    assert first == {"evaluated": 1, "fired": 1, "suppressed": 0, "pending": 0,
                     "resolved": 0, "delivered": 0}
    row = alerts.recent()[0]
    assert row["delivered"] == 0 and row["delivery_error"] is not None
    # 静默窗内（10 分钟 < 30 分钟）：限速抑制，不重复落库/投递
    task._now = lambda: 1000 + 10 * 60
    within = await task.run_once()
    assert within["fired"] == 0 and within["suppressed"] == 1
    assert len(alerts.recent()) == 1 and len(calls) == 1
    # 静默窗过后仍在故障中 → 重投（仍失败），继续不写入抑制标记
    task._now = lambda: 1000 + 30 * 60
    second = await task.run_once()
    assert second["fired"] == 1 and second["suppressed"] == 0
    assert second["delivered"] == 0
    assert len(alerts.recent()) == 2
    # webhook 恢复 → 再投一次成功，此后才进入抑制
    state["fail"] = False
    task._now = lambda: 1000 + 60 * 60
    third = await task.run_once()
    assert third["fired"] == 1 and third["delivered"] == 1 and third["suppressed"] == 0
    assert alerts.recent()[0]["delivered"] == 1
    assert alerts.recent()[0]["delivery_error"] is None
    # 投递成功后的抑制行为：静默窗内、静默窗过期后都不再重复落库/推送
    task._now = lambda: 1000 + 90 * 60
    fourth = await task.run_once()
    assert fourth["fired"] == 0 and fourth["suppressed"] == 1
    assert len(alerts.recent()) == 3
    assert len(calls) == 3               # 2 次失败 + 1 次成功；被抑制的轮次没再发
    # 确认恢复 → 恢复通知外推，抑制标记解除
    creds = task._credentials
    creds._counts = {"total": 1, "ready": 1}
    done = await task.run_once()
    assert done["resolved"] == 1
    assert alerts.recent()[0]["resolved_at"] == 1000 + 90 * 60
    assert task._delivered == set() and task._failed_at == {}
    await client.aclose()
    db.close()


async def test_alert_task_no_webhook_counts_as_notified_not_failure(tmp_path):
    """未配置任何外推渠道（仅站内）：不算投递失败，周期内只落一行不刷未恢复行。"""
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        silence_minutes=lambda: 30, clear_ticks=lambda: 1, now=lambda: 1000)
    first = await task.run_once()
    assert first["fired"] == 1 and first["suppressed"] == 0
    assert alerts.recent()[0]["delivery_error"] is None
    # 静默窗内、静默窗过期后都抑制：未恢复行始终只有一条
    assert (await task.run_once())["suppressed"] == 1
    task._now = lambda: 1000 + 30 * 60
    later = await task.run_once()
    assert later["fired"] == 0 and later["suppressed"] == 1
    assert len(alerts.recent()) == 1
    assert task._delivered == {"pool_empty:pool"} and task._failed_at == {}
    db.close()

async def test_alert_task_delivers_to_webhook(tmp_path):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", client=client, now=lambda: 5)
    report = await task.run_once()
    assert report["delivered"] == 1
    assert alerts.recent()[0]["delivered"] == 1
    assert seen[0]["rule"] == "pool_empty" and seen[0]["severity"] == SEVERITY_CRITICAL
    await client.aclose()
    db.close()

async def test_alert_task_webhook_failure_does_not_raise(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", client=client, now=lambda: 5)
    report = await task.run_once()
    assert report["fired"] == 1 and report["delivered"] == 0
    row = alerts.recent()[0]
    assert row["delivered"] == 0 and row["delivery_error"] is not None
    await client.aclose()
    db.close()

async def test_alert_task_multiple_webhooks_one_fails(tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(500 if request.url.path.endswith("/bad") else 200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/ok, https://hook.example/bad",
        client=client, now=lambda: 5)
    report = await task.run_once()
    assert len(calls) == 2
    assert report["delivered"] == 0          # 有一个失败即整体不算投递成功
    assert alerts.recent()[0]["delivery_error"] is not None
    await client.aclose()
    db.close()

async def test_alert_task_two_webhooks_both_fail_keeps_first_error(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a, https://hook.example/b",
        client=client, now=lambda: 5)
    await task.run_once()
    # 两个都失败时只保留首个错误，不互相覆盖
    assert alerts.recent()[0]["delivery_error"] is not None
    await client.aclose()
    db.close()

async def test_alert_task_redacts_webhook_secret_from_log_and_db(tmp_path, caplog):
    """webhook URL 的 path/query 常即密钥，日志与落库都不得带上整条 URL。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    secret_url = "https://hooks.example/T000/B000/super-secret-token"
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: secret_url, client=client, now=lambda: 5)
    with caplog.at_level("WARNING"):
        await task.run_once()
    # 日志只留 host，不带密钥 path
    assert "super-secret-token" not in caplog.text
    assert "hooks.example" in caplog.text
    # 落库的 delivery_error 同样不含密钥（httpx 异常文本会内嵌整条 URL）
    error = alerts.recent()[0]["delivery_error"]
    assert "super-secret-token" not in error
    await client.aclose()
    db.close()

def test_redact_webhook_url_falls_back_for_opaque_value():
    """非 URL 的 webhook 值（如误配成裸主机名）也一律脱敏为占位串。"""
    from src.tasks.alerting import _redact_webhook_url

    assert _redact_webhook_url("not-a-url") == "<webhook>"
    assert _redact_webhook_url("https://hook.example/x") == "https://hook.example"

async def test_alert_task_blocks_webhook_resolving_to_private_host(tmp_path, monkeypatch):
    """投递前 DNS 复核命中内网 → 跳过投递并记脱敏错误（SSRF 兜底）。"""
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(str(request.url))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # 覆盖 tests/tasks/conftest.py 的放行桩，走真实复核逻辑
    monkeypatch.setattr("src.tasks.alerting.blocked_webhook_host", lambda url: True)
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hooks.example/super-secret-token",
        client=client, now=lambda: 5)
    report = await task.run_once()
    assert report["delivered"] == 0
    assert posted == []                      # 根本没发出去
    row = alerts.recent()[0]
    assert row["delivered"] == 0
    assert "BlockedWebhookHost" in row["delivery_error"]
    assert "super-secret-token" not in row["delivery_error"]
    await client.aclose()
    db.close()


async def test_alert_task_default_client_path(tmp_path, monkeypatch):
    """未注入 client 时走自建 httpx.AsyncClient（生产路径）。"""
    captured: list[dict] = []

    class _FakeResponse:
        def raise_for_status(self):
            return None

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, content=None, headers=None):
            captured.append({"url": url, "json": json.loads(content),
                             "headers": headers})
            return _FakeResponse()

    monkeypatch.setattr("src.tasks.alerting.httpx.AsyncClient", _FakeClient)
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", now=lambda: 5)
    report = await task.run_once()
    assert report["delivered"] == 1
    assert captured[1]["url"] == "https://hook.example/a"
    db.close()

async def test_alert_task_expiring_uses_remaining(tmp_path):
    expiring = [{"id": "c1", "provider": "trae", "nickname": "x",
                 "token_expires_at": 1300}]
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(expiring=expiring),
        token_expiry_hours=lambda: 1, now=lambda: 1000)
    report = await task.run_once()
    assert report["fired"] == 1
    assert json.loads(alerts.recent()[0]["detail"])["remaining"] == 300
    db.close()

async def test_alert_task_expiring_off_skips_lookup(tmp_path):
    class _Exploding(_StubCredentials):
        def expiring_tokens(self, **_kwargs):  # pragma: no cover - 不应被调用
            raise AssertionError("窗口为 0 时不应查库")

    task, _alerts, db = _task(tmp_path, credentials=_Exploding(),
                              token_expiry_hours=lambda: 0, now=lambda: 1000)
    assert (await task.run_once())["evaluated"] == 0
    db.close()

async def test_alert_task_webhook_redacts_pii_nickname(tmp_path):
    """nickname 常被填成邮箱/手机号：站内留原文，外发 webhook 必须打码。"""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    expiring = [{"id": "c1", "provider": "trae", "nickname": "user@example.com",
                 "token_expires_at": 1300}]
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(expiring=expiring),
        token_expiry_hours=lambda: 1,
        webhook_url=lambda: "https://hook.example/a", client=client, now=lambda: 1000)
    report = await task.run_once()
    assert report["delivered"] == 1
    # 站内记录保留原文，便于定位
    assert "user@example.com" in json.loads(alerts.recent()[0]["detail"])["nickname"]
    # 外发 payload 的 message / detail 都不得含 PII
    assert "user@example.com" not in json.dumps(seen[0], ensure_ascii=False)
    assert seen[0]["detail"]["nickname"] == "***"
    await client.aclose()
    db.close()


async def test_alert_task_empty_nickname_not_masked_in_payload(tmp_path):
    """昵称为空时不产生 `***` 噪声（保持空串）。"""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    expiring = [{"id": "c1", "provider": "trae", "nickname": "",
                 "token_expires_at": 1300}]
    task, _alerts, db = _task(
        tmp_path, credentials=_StubCredentials(expiring=expiring),
        token_expiry_hours=lambda: 1,
        webhook_url=lambda: "https://hook.example/a", client=client, now=lambda: 1000)
    await task.run_once()
    assert seen[0]["detail"]["nickname"] == ""
    await client.aclose()
    db.close()


async def test_alert_task_webhook_total_budget_exceeded(tmp_path, monkeypatch):
    """多地址总投递超预算：本轮判失败，不把后台循环拖死。"""
    monkeypatch.setattr("src.tasks.alerting._WEBHOOK_TOTAL_BUDGET", 0.01)

    class _SlowClient:
        async def post(self, url, content=None, headers=None):
            await asyncio.sleep(1)
            return httpx.Response(200)

    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", client=_SlowClient(),
        now=lambda: 5)
    report = await task.run_once()
    assert report["delivered"] == 0
    assert alerts.recent()[0]["delivery_error"] is not None
    db.close()


def test_public_detail_masks_only_present_pii():
    from src.tasks.alerting import _public_detail

    assert _public_detail({"nickname": "a@b.c", "provider": "trae"}) == {
        "nickname": "***", "provider": "trae"}
    assert _public_detail({"nickname": "", "provider": "trae"}) == {
        "nickname": "", "provider": "trae"}


def test_public_detail_masks_username_and_api_key_id():
    """`username` / `api_key_id` 也是内部标识 + PII：外发打码，站内留原文。"""
    from src.tasks.alerting import _public_detail

    assert _public_detail({"api_key_id": "k1", "username": "alice",
                           "tokens": 9}) == {
        "api_key_id": "***", "username": "***", "tokens": 9}
    # 空值不打码（不制造多余 `***` 噪声）
    assert _public_detail({"api_key_id": None, "username": ""}) == {
        "api_key_id": None, "username": ""}


async def test_alert_task_key_burst_webhook_redacts_identity(tmp_path):
    """key_burst 外发 payload 不含 Key id / 账号名原文，站内记录仍保留。"""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    stats = _KeyStats([{"api_key_id": "key-internal-1", "username": "alice@corp",
                        "requests": 5, "tokens": 900_000}])
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 10_000,
        key_burst_tokens=lambda: 500_000,
        key_burst_window_minutes=lambda: 10,
        webhook_url=lambda: "https://hook.example/a", client=client)
    await task.run_once()

    row = alerts.recent()[0]
    assert json.loads(row["detail"])["api_key_id"] == "key-internal-1"
    assert json.loads(row["detail"])["username"] == "alice@corp"
    payload = seen[0]
    assert payload["detail"]["api_key_id"] == "***"
    assert payload["detail"]["username"] == "***"
    assert "key-internal-1" not in json.dumps(payload, ensure_ascii=False)
    assert "alice@corp" not in json.dumps(payload, ensure_ascii=False)
    await client.aclose()
    db.close()


def test_alert_public_message_masks_pii_fragments():
    from src.tasks.alerting import Alert

    alert = Alert(rule="token_expiring", severity=SEVERITY_WARNING, scope="c1",
                  message="凭证「a@b.c」即将到期", pii=("a@b.c",))
    assert alert.public_message() == "凭证「***」即将到期"
    # 空片段不参与替换（避免把整条文案打散）
    assert Alert(rule="r", severity=SEVERITY_WARNING, scope="s",
                 message="x", pii=("",)).public_message() == "x"


def test_alert_public_scope_masks_pii_and_keeps_clean_scopes():
    from src.tasks.alerting import Alert

    alert = Alert(rule="key_burst", severity=SEVERITY_WARNING,
                  scope="key-internal-1", message="x", pii=("key-internal-1",))
    assert alert.public_scope() == "***"
    # 无 PII 的告警 scope 原样外发
    assert Alert(rule="pool_empty", severity=SEVERITY_CRITICAL,
                 scope="pool", message="x").public_scope() == "pool"
    # 空片段跳过（与 public_message 同口径）
    assert Alert(rule="r", severity=SEVERITY_WARNING, scope="pool",
                 message="x", pii=("",)).public_scope() == "pool"


def test_alert_task_spec_registered():
    assert TASK_BY_KEY["alert"].name == "运维告警"

def test_alert_humanize_boundaries():
    """_humanize 三段分支都要走到（小时 / 分钟 / 秒）。"""
    from src.tasks.alerting import _humanize

    assert _humanize(3600) == "1.0 小时"
    assert _humanize(3599) == "59 分钟"
    assert _humanize(59) == "59 秒"

def test_alert_dataclass_dedup_key():
    alert = Alert(rule="pool_empty", severity="critical", scope="pool", message="x")
    assert alert.dedup_key == "pool_empty:pool"

# ------------------------------------------------------------------ 迟滞 / 恢复


async def test_alert_task_for_ticks_defers_until_streak(tmp_path):
    """连续命中 for_ticks 轮才真正告警；之前只累计（pending，不落库）。"""
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        for_ticks=lambda: 2, silence_minutes=lambda: 0, now=lambda: 1000)
    first = await task.run_once()
    assert first["pending"] == 1 and first["fired"] == 0
    assert alerts.recent() == []
    second = await task.run_once()
    assert second["pending"] == 0 and second["fired"] == 1
    assert len(alerts.recent()) == 1
    db.close()


async def test_alert_task_streak_resets_when_signal_clears(tmp_path):
    """未达阈值前信号消失 → 连击清零，下次重新从 1 开始累积。"""
    creds = _StubCredentials(counts={"total": 1, "ready": 0})
    task, alerts, db = _task(
        tmp_path, credentials=creds, for_ticks=lambda: 2,
        silence_minutes=lambda: 0, now=lambda: 1000)
    assert (await task.run_once())["pending"] == 1
    creds._counts = {"total": 1, "ready": 1}          # 恢复
    assert (await task.run_once())["evaluated"] == 0
    creds._counts = {"total": 1, "ready": 0}          # 再次命中
    assert (await task.run_once())["pending"] == 1    # 重新累积，而非立即报
    assert alerts.recent() == []
    db.close()


async def test_alert_task_clear_ticks_resolves_and_notifies(tmp_path):
    """告警中连续 clear_ticks 轮未命中 → 写 resolved_at 并外推恢复通知。"""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    creds = _StubCredentials(counts={"total": 1, "ready": 0})
    task, alerts, db = _task(
        tmp_path, credentials=creds, clear_ticks=lambda: 2,
        webhook_url=lambda: "https://hook.example/a", client=client,
        silence_minutes=lambda: 0, now=lambda: 1000)
    assert (await task.run_once())["fired"] == 1
    creds._counts = {"total": 1, "ready": 1}          # 恢复
    # 第 1 轮未命中：还没到 clear_ticks，不算恢复
    first = await task.run_once()
    assert first["resolved"] == 0
    assert alerts.recent()[0]["resolved_at"] is None
    # 第 2 轮未命中：确认恢复
    second = await task.run_once()
    assert second["resolved"] == 1 and second["delivered"] == 1
    assert alerts.recent()[0]["resolved_at"] == 1000
    # 外推的恢复通知带 status=resolved
    assert seen[-1]["status"] == "resolved"
    assert seen[-1]["rule"] == "pool_empty"
    assert "已恢复" in seen[-1]["message"]
    await client.aclose()
    db.close()


async def test_alert_task_clear_streak_resets_on_rehit(tmp_path):
    """恢复迟滞中又重新命中 → 恢复连击清零，告警保持有效、不误撤。"""
    creds = _StubCredentials(counts={"total": 1, "ready": 0})
    task, alerts, db = _task(
        tmp_path, credentials=creds, clear_ticks=lambda: 3,
        silence_minutes=lambda: 0, now=lambda: 1000)
    assert (await task.run_once())["fired"] == 1
    creds._counts = {"total": 1, "ready": 1}
    assert (await task.run_once())["resolved"] == 0
    creds._counts = {"total": 1, "ready": 0}          # 又命中
    assert (await task.run_once())["fired"] == 1      # 静默窗 0 → 再报一次
    creds._counts = {"total": 1, "ready": 1}
    # 之前的 1 轮恢复连击已清零，需重新攒满 3 轮
    assert (await task.run_once())["resolved"] == 0
    assert (await task.run_once())["resolved"] == 0
    assert (await task.run_once())["resolved"] == 1
    db.close()


async def test_alert_task_resolve_without_webhook_writes_only(tmp_path):
    """未配置 webhook：恢复只写库，delivered 保持 0。"""
    creds = _StubCredentials(counts={"total": 1, "ready": 0})
    task, alerts, db = _task(
        tmp_path, credentials=creds, clear_ticks=lambda: 1,
        silence_minutes=lambda: 0, now=lambda: 1000)
    await task.run_once()
    creds._counts = {"total": 1, "ready": 1}
    report = await task.run_once()
    assert report["resolved"] == 1 and report["delivered"] == 0
    assert alerts.recent()[0]["resolved_at"] == 1000
    db.close()


# ------------------------------------------------- 重启后重建「告警中」集合


def _task_after_restart(tmp_path, rows, **kwargs):
    """先落库若干告警行、再构造任务：模拟「重启后进程内状态为空、库里仍有未恢复行」。"""
    from src.db.conn import Database
    from src.db.migrate import apply_schema
    from src.db.repo import AlertRepository
    from src.tasks.alerting import AlertTask
    from src.tasks.status import TaskStatusStore
    from tests.tasks._alerting_support import StubStats

    db = Database(tmp_path / "alert.sqlite3")
    apply_schema(db.connect())
    alerts = AlertRepository(db)
    for row in rows:
        alerts.record(**row)
    task = AlertTask(
        kwargs.pop("credentials", _StubCredentials()),
        alerts, kwargs.pop("stats", StubStats()),
        task_status=kwargs.pop("status", TaskStatusStore()), **kwargs)
    return task, alerts, db


async def test_alert_task_rehydrates_and_resolves_after_restart(tmp_path):
    """重启后重建「告警中」：条件已消失的历史未恢复行被正常标记恢复。

    不重建的话恢复分支只遍历空的 `_active`，那行永远等不到 `resolved_at`
    ——角标（数 `resolved_at IS NULL`）与「已恢复」标记就永久卡住。
    """
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="池空", detail='{"ready": 0}', now=100)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 1}),  # 已恢复
        clear_ticks=lambda: 1, silence_minutes=lambda: 0, now=lambda: 1000)
    report = await task.run_once()
    assert report["resolved"] == 1
    assert alerts.recent()[0]["resolved_at"] == 1000
    assert alerts.count_unresolved() == 0
    db.close()


async def test_alert_task_rehydrated_entries_keep_latest_row_per_key(tmp_path):
    """同一 (rule, scope) 的多次提醒：重建按键去重、以最后一行为准，恢复时一起收尾。"""
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="第一次", now=100),
         dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="第二次", now=200)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 1}),
        clear_ticks=lambda: 1, silence_minutes=lambda: 0, now=lambda: 1000)
    assert list(task._active) == ["pool_empty:pool"]
    assert task._active["pool_empty:pool"].message == "第二次"
    assert (await task.run_once())["resolved"] == 1
    assert alerts.count_unresolved() == 0
    db.close()


async def test_alert_task_rehydrate_skips_background_failure_ledger_rows(tmp_path):
    """账本（BackgroundFailureLedger）落的 `task_failed` 行不纳入 AlertTask 的
    恢复状态机：它由账本自己按「任务成功一轮」收尾，重启后若被 AlertTask 当成
    自己的告警，两轮不在 `evaluate_alerts` 里出现就会把仍在失败的账本告警误标恢复。
    """
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="task_failed", severity=SEVERITY_WARNING,
              scope="quota_probe:cred_aaa:probe_failed",
              message="后台任务「quota_probe」对 凭证 cred_aaa 连续失败 3 次（probe_failed）",
              detail=json.dumps({"task": "quota_probe", "credential": "cred_aaa",
                                 "kind": "probe_failed", "count": 3, "hint": "",
                                 "name": "quota_probe · 凭证 cred_aaa · probe_failed"}),
              now=100),
         dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="池空", detail='{"ready": 0}', now=110)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 1}),
        clear_ticks=lambda: 1, silence_minutes=lambda: 0, now=lambda: 1000)
    assert list(task._active) == ["pool_empty:pool"]
    report = await task.run_once()
    assert report["resolved"] == 1          # 只收尾 pool_empty
    rows = {row["scope"]: row for row in alerts.recent()}
    assert rows["pool"]["resolved_at"] == 1000
    # 账本行未被 AlertTask 误标恢复
    assert rows["quota_probe:cred_aaa:probe_failed"]["resolved_at"] is None
    db.close()


async def test_alert_task_rehydrated_entry_respects_silence_window(tmp_path):
    """重建的「告警中」条目仍受静默窗约束：窗口内再次命中不重复落库。

    重建的抑制条件同样要求「上次投递成功」，故这里落库时带 `delivered=True`。
    """
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="旧", delivered=True, now=1000)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 0}),  # 仍命中
        silence_minutes=lambda: 30, now=lambda: 1000)
    report = await task.run_once()
    assert report == {"evaluated": 1, "fired": 0, "suppressed": 1, "pending": 0,
                      "resolved": 0, "delivered": 0}
    assert len(alerts.recent()) == 1
    db.close()


async def test_alert_task_rehydrated_failed_delivery_retries_after_silence(tmp_path):
    """重启重建：上次投递失败的未恢复行不写入抑制标记，按失败时刻套静默窗限速重投。"""
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="旧", delivered=False, delivery_error="HTTPStatusError",
              now=1000)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 0}),  # 仍命中
        silence_minutes=lambda: 30, clear_ticks=lambda: 1, now=lambda: 1000)
    assert list(task._active) == ["pool_empty:pool"]
    assert task._delivered == set()
    assert task._failed_at == {"pool_empty:pool": 1000}
    # 仍在静默窗内：限速抑制，不重复落库
    assert (await task.run_once())["suppressed"] == 1
    assert len(alerts.recent()) == 1
    # 静默窗过后：允许重投
    task._now = lambda: 1000 + 30 * 60
    report = await task.run_once()
    assert report["fired"] == 1 and report["suppressed"] == 0
    assert len(alerts.recent()) == 2
    db.close()


async def test_alert_task_rehydrated_history_resolve_does_not_imply_delivered(tmp_path):
    """重启重建：历史 resolved 只代表上一周期，不能把本周期失败行当成已成功投递。

    本周期最后一行 `delivered=False` 且 `delivery_error` 非空 → 不写入抑制标记，
    按该行 `ts` 套静默窗限速重试。
    """
    from src.db.conn import Database
    from src.db.migrate import apply_schema
    from src.db.repo import AlertRepository

    db = Database(tmp_path / "alert.sqlite3")
    apply_schema(db.connect())
    seed = AlertRepository(db)
    seed.record(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
                message="旧周期", delivered=False,
                delivery_error="HTTPStatusError", now=100)
    seed.resolve("pool_empty", "pool", now=200)
    seed.record(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
                message="新周期", delivered=False,
                delivery_error="HTTPStatusError", now=300)
    from src.tasks.alerting import AlertTask
    from src.tasks.status import TaskStatusStore
    from tests.tasks._alerting_support import StubStats

    task = AlertTask(
        _StubCredentials(counts={"total": 1, "ready": 0}), seed, StubStats(),
        task_status=TaskStatusStore(), silence_minutes=lambda: 30, now=lambda: 1000)
    assert list(task._active) == ["pool_empty:pool"]
    assert task._delivered == set()
    assert task._failed_at == {"pool_empty:pool": 300}
    # 静默窗内（1000 - 300 < 1800）限速抑制
    assert (await task.run_once())["suppressed"] == 1
    # 静默窗过后允许重投
    task._now = lambda: 300 + 30 * 60
    report = await task.run_once()
    assert report["fired"] == 1 and report["suppressed"] == 0
    db.close()


async def test_alert_task_rehydrated_delivered_row_is_suppressed(tmp_path):
    """重启重建：当前未恢复行 `delivered=True` → 写入抑制标记。"""
    task, alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
              message="已投递", delivered=True, now=1000)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        silence_minutes=lambda: 30, now=lambda: 1000)
    assert task._delivered == {"pool_empty:pool"}
    db.close()


async def test_alert_task_rehydrated_resolve_masks_pii(tmp_path):
    """重建的历史行仍带 PII 片段：恢复通知外发时昵称要打码，不泄露原文。"""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, _alerts, db = _task_after_restart(
        tmp_path,
        [dict(rule="token_expiring", severity=SEVERITY_WARNING, scope="cred_1",
              message="凭证「a@b.c」即将到期",
              detail=json.dumps({"nickname": "a@b.c"}), now=100)],
        credentials=_StubCredentials(counts={"total": 1, "ready": 1}),
        clear_ticks=lambda: 1, silence_minutes=lambda: 0,
        webhook_url=lambda: "https://hook.example/a", client=client,
        now=lambda: 1000)
    await task.run_once()
    assert seen[-1]["status"] == "resolved"
    assert "a@b.c" not in seen[-1]["message"] and "***" in seen[-1]["message"]
    assert seen[-1]["detail"]["nickname"] == "***"
    await client.aclose()
    db.close()


def test_alert_from_row_tolerates_dirty_detail():
    """重建时 detail 可能是空串 / 非法 JSON / 非对象（历史脏行）——一律归空。"""
    from src.tasks.alerting import _alert_from_row

    base = {"rule": "pool_empty", "severity": SEVERITY_CRITICAL, "scope": "pool",
            "message": "池空"}
    for dirty in ("", "not-json", "[1, 2]", '"text"', None):
        rebuilt = _alert_from_row({**base, "detail": dirty})
        assert rebuilt.detail == {} and rebuilt.pii == ()
    # 有 nickname 则反推出 PII 片段（恢复通知据此打码）
    rebuilt = _alert_from_row({**base, "detail": json.dumps({"nickname": "a@b.c"})})
    assert rebuilt.pii == ("a@b.c",)


def test_sign_webhook_body_is_stable_hmac():
    from src.tasks.alerting import sign_webhook_body

    body = b'{"a":1}'
    first = sign_webhook_body("secret", body)
    assert first == sign_webhook_body("secret", body)      # 确定性
    assert first.startswith("sha256=")
    assert first != sign_webhook_body("other", body)       # 换密钥即变
    assert sign_webhook_body("", body) == ""               # 无密钥不加签名头


async def test_alert_task_signs_webhook_body(tmp_path):
    """webhook 带 HMAC 签名，且签名覆盖实际发送的字节。"""
    import hashlib
    import hmac

    seen: list[tuple[bytes, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.content, request.headers.get("X-Coding2API-Signature", "")))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, _alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        webhook_url=lambda: "https://hook.example/a", client=client,
        app_secret=lambda: "top-secret", now=lambda: 5)
    report = await task.run_once()
    assert report["delivered"] == 1
    body, signature = seen[0]
    expected = "sha256=" + hmac.new(b"top-secret", body, hashlib.sha256).hexdigest()
    assert signature == expected
    await client.aclose()
    db.close()

def test_alert_severity_warning_constant():
    assert SEVERITY_WARNING == "warning"
    assert SEVERITY_CRITICAL == "critical"
    assert isinstance(time.time(), float)

class _KeyStats:
    """统计替身：错误率固定 0，按 Key 用量可注入并记录调用窗口。"""

    def __init__(self, key_usage=None):
        self.calls: list[int] = []
        self._key_usage = key_usage or []

    def window_error_rate(self, *, since):
        return (0, 0)

    def window_key_usage(self, *, since, limit=50):
        self.calls.append(since)
        return self._key_usage


async def test_alert_task_key_burst_rule_uses_its_own_window(tmp_path):
    stats = _KeyStats([{"api_key_id": "k1", "username": "alice",
                        "requests": 5, "tokens": 900_000}])
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 10_000,
        key_burst_tokens=lambda: 500_000,
        key_burst_window_minutes=lambda: 10,
    )
    await task.run_once()
    row = alerts.recent()[0]
    assert row["rule"] == "key_burst"
    # 窗口用 key_burst_window_minutes（10 分钟），不是错误率窗口
    assert stats.calls == [10_000 - 600]


async def test_alert_task_key_burst_skipped_when_window_closed(tmp_path):
    stats = _KeyStats([{"api_key_id": "k1", "username": "a",
                        "requests": 5, "tokens": 900_000}])
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 10_000,
        key_burst_tokens=lambda: 500_000,
        key_burst_window_minutes=lambda: 0,
    )
    await task.run_once()
    assert stats.calls == []
    assert alerts.recent() == []


async def test_alert_task_off_hours_uses_beijing_hour_not_utc(tmp_path, monkeypatch):
    """反证：同一时刻在 UTC 下是 19 点（工作时段内）、在北京时间是 03 点。

    只按 `time.localtime()` 判会漏报；按北京时间判才是运营配置的本意。
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    # 北京时间 2026-11-18 03:00 = UTC 2026-11-17 19:00
    early = int(datetime(2026, 11, 18, 3, 0,
                         tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    # 工作时段 19–23：UTC 小时 19 落在区间内，北京小时 3 不在
    class _BusyStats:
        def window_error_rate(self, *, since):
            return (30, 0)

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        task, alerts, db = _task(
            tmp_path, stats=_BusyStats(), now=lambda: early,
            off_hours_start=lambda: 19, off_hours_end=lambda: 23,
            off_hours_min_requests=lambda: 20,
        )
        await task.run_once()
        assert [row["rule"] for row in alerts.recent()] == ["off_hours"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_month_start_is_beijing_month_start(monkeypatch):
    """预算月起点固定北京时间：TZ=UTC 也不得偏移（与签到日界同口径）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.tasks.alerting import month_start

    # 北京时间 2026-11-01 00:30（UTC 2026-10-31 16:30）：必须是 11 月起点
    early = int(datetime(2026, 11, 1, 0, 30,
                         tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    expected = int(datetime(2026, 11, 1, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        assert month_start(early) == expected
    finally:
        monkeypatch.undo()
        time.tzset()


async def test_alert_task_error_rate_ignores_client_disconnect(tmp_path):
    """端到端：窗口内只有客户端断开时不报「上游错误率」。"""
    from src.db.conn import Database
    from src.db.migrate import apply_schema
    from src.stats.collector import StatsCollector

    db = Database(tmp_path / "disconnect.sqlite3")
    apply_schema(db.connect())
    for index in range(30):
        StatsCollector(db).record(username="u", provider="trae", model="m",
                                  ok=False, error_type="client_disconnect",
                                  now=10_000 + index)
    task, alerts, _db = _task(
        tmp_path, stats=StatsCollector(db), now=lambda: 10_100,
        error_rate_threshold=lambda: 0.5, error_rate_min_requests=lambda: 20,
        error_rate_window_minutes=lambda: 15,
    )
    await task.run_once()
    assert [row["rule"] for row in alerts.recent()] == []
    db.close()


async def test_alert_task_error_rate_fires_with_real_upstream_failures(tmp_path):
    """反证：同一窗口混入真实上游错误时照常告警（排除断连不能把规则弄哑）。"""
    from src.db.conn import Database
    from src.db.migrate import apply_schema
    from src.stats.collector import StatsCollector

    db = Database(tmp_path / "mixed.sqlite3")
    apply_schema(db.connect())
    collector = StatsCollector(db)
    for index in range(10):
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="client_disconnect", now=10_000 + index)
    for index in range(20):
        collector.record(username="u", provider="trae", model="m", ok=False,
                         error_type="upstream_error", now=10_020 + index)
    task, alerts, _db = _task(
        tmp_path, stats=collector, now=lambda: 10_100,
        error_rate_threshold=lambda: 0.5, error_rate_min_requests=lambda: 20,
        error_rate_window_minutes=lambda: 15,
    )
    await task.run_once()
    row = alerts.recent()[0]
    assert row["rule"] == "error_rate"
    # 分母是全部请求（30），分子只算上游错误（20）
    assert "20/30" in row["message"]
    db.close()


class _CostStats:
    """统计替身：成本按月起点聚合，记录调用窗口。"""

    def __init__(self, spent=0.0):
        self.calls: list[int] = []
        self._spent = spent

    def window_error_rate(self, *, since):
        return (0, 0)

    def window_cost(self, *, since):
        self.calls.append(since)
        return (self._spent, 1, 1)


async def test_alert_task_budget_uses_month_start(tmp_path):
    from src.tasks.alerting import month_start

    stats = _CostStats(85.0)
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 1_790_000_000,
        budget_cny=lambda: 100.0, budget_levels=lambda: "50,80,95,100",
    )
    await task.run_once()
    assert stats.calls == [month_start(1_790_000_000)]
    row = alerts.recent()[0]
    assert row["rule"] == "budget"
    assert row["scope"] == "budget_80"


async def test_alert_task_budget_disabled_skips_query(tmp_path):
    stats = _CostStats(999.0)
    task, alerts, db = _task(tmp_path, stats=stats, now=lambda: 1_790_000_000,
                             budget_cny=lambda: 0.0)
    await task.run_once()
    assert stats.calls == []
    assert alerts.recent() == []


async def test_alert_task_budget_level_upgrade_resolves_old_level(tmp_path):
    """50% 档告警后升到 80%：旧档不再命中，一轮迟滞后写成已恢复。"""
    stats = _CostStats(60.0)
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 1_790_000_000,
        budget_cny=lambda: 100.0, budget_levels=lambda: "50,80,100",
        clear_ticks=lambda: 1, silence_minutes=lambda: 0,
    )
    await task.run_once()
    assert [row["scope"] for row in alerts.recent()] == ["budget_50"]

    stats._spent = 85.0
    await task.run_once()
    scopes = [row["scope"] for row in alerts.recent()]
    assert "budget_80" in scopes
    # 50% 档已被写成恢复（resolved_at 非空），不再算未恢复
    unresolved = [row["scope"] for row in alerts.unresolved()]
    assert unresolved == ["budget_80"]

async def test_alert_task_delivers_feishu_and_slack_shapes(tmp_path):
    """飞书 / Slack 各按自己的消息格式发送，仍带签名头。"""
    seen: list[tuple[str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, json.loads(request.content),
                     request.headers.get("X-Coding2API-Signature")))
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        feishu_url=lambda: "https://open.feishu.cn/hook/f",
        slack_url=lambda: "https://hooks.slack.example/s",
        client=client, now=lambda: 5, app_secret=lambda: "secret")
    report = await task.run_once()
    assert report["delivered"] == 1
    assert alerts.recent()[0]["delivered"] == 1

    by_host = {host: body for host, body, _ in seen}
    feishu = by_host["open.feishu.cn"]
    assert feishu["msg_type"] == "text"
    assert "Coding2API" in feishu["content"]["text"]
    slack = by_host["hooks.slack.example"]
    assert set(slack) == {"text"} and "Coding2API" in slack["text"]
    assert all(signature for _, _, signature in seen)
    await client.aclose()
    db.close()

async def test_alert_task_channel_failure_isolated(tmp_path):
    """一个渠道失败不影响其它渠道发送，但整体不算投递成功。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(500 if request.url.host.endswith("feishu.cn") else 200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task, alerts, db = _task(
        tmp_path, credentials=_StubCredentials(counts={"total": 1, "ready": 0}),
        feishu_url=lambda: "https://open.feishu.cn/hook/f",
        slack_url=lambda: "https://hooks.slack.example/s",
        client=client, now=lambda: 5)
    report = await task.run_once()
    assert sorted(calls) == ["hooks.slack.example", "open.feishu.cn"]
    assert report["delivered"] == 0
    assert alerts.recent()[0]["delivery_error"] is not None
    await client.aclose()
    db.close()


class _DeadChannelStats:
    """统计替身：只提供新规则需要的 `window_dead_channels`。"""

    def __init__(self, rows):
        self._rows = rows
        self.calls: list[dict] = []

    def window_dead_channels(self, *, since, min_requests):
        self.calls.append({"since": since, "min_requests": min_requests})
        return list(self._rows)

    def window_error_rate(self, *, since):
        return (0, 0)


async def test_alert_task_reports_dead_channel(tmp_path):
    """渠道零成功进入告警；静默窗内不重复落库。"""
    stats = _DeadChannelStats([
        {"provider": "officeace", "requests": 551, "last_ok": 1793000000}])
    # 抑制只对「上次投递成功」生效：用成功 webhook 让第一轮进入抑制态
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 1794000000,
        webhook_url=lambda: "https://hook.example/a", client=client,
        channel_dead_min_requests=lambda: 20,
        channel_dead_window_minutes=lambda: 60)
    report = await task.run_once()
    assert report["fired"] == 1
    assert alerts.recent()[0]["rule"] == "channel_dead"
    assert stats.calls == [{"since": 1794000000 - 60 * 60, "min_requests": 20}]
    # 第二轮仍在静默窗内 → 抑制
    assert (await task.run_once())["suppressed"] == 1
    await client.aclose()
    db.close()


async def test_alert_task_dead_channel_rule_off_skips_query(tmp_path):
    """阈值 0 = 关闭：连查询都不发（避免无谓扫表）。"""
    stats = _DeadChannelStats([{"provider": "x", "requests": 99, "last_ok": None}])
    task, alerts, db = _task(
        tmp_path, stats=stats, now=lambda: 1794000000,
        channel_dead_min_requests=lambda: 0)
    assert (await task.run_once())["evaluated"] == 0
    assert stats.calls == []
    assert alerts.recent() == []
    db.close()


async def test_alert_task_reports_checkin_failure_streak(tmp_path):
    """签到连续失败走独立规则；仓储为 None 时安静跳过。"""
    class _Checkins:
        def __init__(self, rows):
            self._rows = rows
            self.calls: list[dict] = []

        def consecutive_failures(self, *, min_streak, since):
            self.calls.append({"min_streak": min_streak, "since": since})
            return list(self._rows)

    checkins = _Checkins([{"credential_id": "cred_a", "streak": 18,
                           "last_ts": 1794000000, "message": "上游未发放"}])
    task, alerts, db = _task(
        tmp_path, now=lambda: 1794000000, checkins=checkins,
        credentials=_StubCredentials(nicknames={"cred_a": "主账号"}),
        checkin_fail_min_streak=lambda: 3,
        checkin_fail_window_hours=lambda: 24)
    report = await task.run_once()
    assert report["fired"] == 1
    row = alerts.recent()[0]
    assert row["rule"] == "checkin_failing" and row["scope"] == "cred_a"
    # 昵称由凭证仓储补上：文案与 detail 都不再是裸 credential_id
    assert "主账号" in row["message"]
    assert json.loads(row["detail"])["nickname"] == "主账号"
    assert checkins.calls == [{"min_streak": 3,
                               "since": 1794000000 - 24 * 3600}]
    db.close()

    # 未注入仓储：规则不生效，也不崩（共用同一个库，只断言本轮无新增评估）
    off, off_alerts, off_db = _task(
        tmp_path, now=lambda: 1794000000, checkins=None,
        checkin_fail_min_streak=lambda: 3)
    assert (await off.run_once())["evaluated"] == 0
    off_db.close()


def test_alert_public_scope_leaves_non_matching_parts_untouched():
    """scope 里不含该 PII 片段时原样返回（`replace` 未命中的分支）。"""
    from src.tasks.alerting import Alert

    alert = Alert(rule="r", severity=SEVERITY_WARNING, scope="pool",
                  message="x", pii=("someone@example.com",))
    assert alert.public_scope() == "pool"


async def test_alert_task_credit_expiring_dedups_and_advances_tier(tmp_path):
    """同一档位重复评估 / 重启不重发；进入下一档位（新到期 epoch）再推一次。"""
    now = 1000
    ladder = [(now + 3600, 100.0), (now + 7200, 50.0)]
    creds = _StubCredentials(ladders=[
        {"id": "cred_a", "provider": "codebuddy", "nickname": "主账号",
         "quota_expiry_ladder": ladder}])
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    task, alerts, db = _task(
        tmp_path, credentials=creds, now=lambda: now,
        webhook_url=lambda: "https://hook.example/a", client=client,
        credit_expiry_window_seconds=lambda: 36 * 3600,
        silence_minutes=lambda: 30)
    report = await task.run_once()
    assert report["fired"] == 2 and report["delivered"] == 2
    rows = alerts.recent()
    assert {r["scope"] for r in rows} == {f"cred_a:{now + 3600}",
                                          f"cred_a:{now + 7200}"}
    # 同一档位再评估：静默窗内抑制，不重复落库
    again = await task.run_once()
    assert again["fired"] == 0 and again["suppressed"] == 2
    assert len(alerts.recent()) == 2

    # 模拟重启：新 AlertTask 从 alert_events 重建 _active，同档位不再重发
    restarted, alerts2, db2 = _task(
        tmp_path, credentials=creds, now=lambda: now,
        webhook_url=lambda: "https://hook.example/a", client=client,
        credit_expiry_window_seconds=lambda: 36 * 3600,
        silence_minutes=lambda: 30)
    report2 = await restarted.run_once()
    assert report2["fired"] == 0 and report2["suppressed"] == 2
    assert len(alerts2.recent()) == 2

    # 进入下一档位：原档位过期、新档位落入窗口 → 新 scope 触发一次
    later = now + 3600
    creds._ladders = [
        {"id": "cred_a", "provider": "codebuddy", "nickname": "主账号",
         "quota_expiry_ladder": [(later + 7200, 50.0)]}]
    restarted._now = lambda: later
    report3 = await restarted.run_once()
    assert report3["fired"] == 1
    assert alerts2.recent()[0]["scope"] == f"cred_a:{later + 7200}"
    await client.aclose()
    db.close()
    db2.close()


async def test_alert_task_credit_expiring_window_off_skips_lookup(tmp_path):
    class _Exploding(_StubCredentials):
        def expiry_ladders(self):  # pragma: no cover - 不应被调用
            raise AssertionError("窗口为 0 时不应查库")

    task, _alerts, db = _task(
        tmp_path, credentials=_Exploding(),
        credit_expiry_window_seconds=lambda: 0, now=lambda: 1000)
    assert (await task.run_once())["evaluated"] == 0
    db.close()


async def test_alert_task_runs_restricted_auto_pause_and_provider_escalation(
        tmp_path):
    """受限凭证自动处置被调用；告警按 provider+错误码落一条未解决记录。"""
    class _RestrictedCreds(_StubCredentials):
        def __init__(self):
            super().__init__(counts={"total": 1, "ready": 1})
            self.paused_at = None

        def auto_restricted_disposition(self, now=None):
            self.paused_at = now
            return []

        def restricted_credentials(self, now=None):
            return [{"credential_id": "cred_a", "nickname": "主号",
                     "provider": "raccoon", "cooling_until": 2000,
                     "err_count": 2}]

        def restricted_provider_escalations(self, now=None):
            return [{"provider": "raccoon", "error_type": "account_restricted",
                     "restricted": 22}]

    creds = _RestrictedCreds()
    task, alerts, adb = _task(
        tmp_path, credentials=creds, now=lambda: 1000,
        for_ticks=lambda: 1, clear_ticks=lambda: 1)
    report = await task.run_once()
    assert creds.paused_at == 1000
    assert report["fired"] == 2
    rows = alerts.recent()
    assert {(row["rule"], row["scope"]) for row in rows} == {
        ("credential_restricted", "raccoon:account_restricted"),
        ("provider_restricted", "raccoon:account_restricted"),
    }
    adb.close()
