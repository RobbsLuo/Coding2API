"""后台任务失败的运维可见性（COD-145）：三元组聚合 + 阈值升级 + 健康摘要。

**背景**：失败归因面板只聚合 `usage_events`（真实请求），两枚凭证解密失败
8 小时、额度探测/预刷新/探活全静默跳过，面板一条都没有。这里钉住：
1. 解不开的凭证按 `(task, 凭证前缀, 类别)` 聚合，脱敏且无异常原文；
2. 前两次仅计数，第 3 次起升级为 `alert_events`，同窗内不刷屏；
3. 同一类别波及 ≥2 个凭证也升级；
4. 波及 `/api/tasks` 摘要，且 `usage_events` / `window_error_rate` 口径不变。
"""

from __future__ import annotations

import json

from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import AlertRepository
from src.stats.collector import StatsCollector
from src.tasks.failure_ledger import (
    DECRYPT_HINT,
    KIND_CREDENTIAL_DECRYPT,
    KIND_PROBE_FAILED,
    RULE,
    BackgroundFailureLedger,
)
from src.tasks.model_probe import ModelProbeTask
from src.tasks.quota_probe import QuotaProbeTask
from src.tasks.refresh import RefreshTask
from tests.tasks._support import ProbeProvider
from tests.tasks.test_decrypt_failure import _break_ciphertext


class _Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _ledger(tmp_path, *, now=None, **kwargs):
    """建一个落库的账本（`now` 注入固定时钟）。"""
    db = Database(tmp_path / "ledger.sqlite3")
    apply_schema(db.connect())
    alerts = AlertRepository(db)
    return BackgroundFailureLedger(alerts, now=now, **kwargs), alerts, db


# ----------------------------------------------------------------- 账本本身


def test_first_two_failures_only_count(tmp_path):
    """首次与第二次失败只计数，不落告警（阈值 3 起）。"""
    ledger, alerts, _db = _ledger(tmp_path)
    for _ in range(2):
        ledger.record(task="quota_probe", credential_id="cred_783779b911f1474a",
                      kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    assert alerts.count_all() == 0
    entry = ledger.entries()[0]
    assert entry["count"] == 2 and entry["alerting"] is False
    # 脱敏：只留前 12 位，不落全量内部 id
    assert entry["credential"] == "cred_783779b"


def test_third_failure_escalates_and_detail_is_redacted(tmp_path):
    """第 3 次升级为告警：message 带任务/凭证前缀/类别，detail 无异常原文。"""
    ledger, alerts, _db = _ledger(tmp_path)
    for _ in range(3):
        ledger.record(task="refresh", credential_id="cred_5bc9ed3fd072419d",
                      kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    rows = alerts.recent()
    assert len(rows) == 1
    row = rows[0]
    assert row["rule"] == RULE and row["severity"] == "warning"
    assert row["scope"] == "refresh:cred_5bc9ed3:credential_decrypt"
    assert "refresh" in row["message"] and "cred_5bc9ed3" in row["message"]
    # 诊断提示入库：运维在面板上就能读到处置建议
    assert DECRYPT_HINT in row["message"]
    detail = json.loads(row["detail"])
    assert detail == {"task": "refresh", "credential": "cred_5bc9ed3",
                     "kind": KIND_CREDENTIAL_DECRYPT, "count": 3,
                     "hint": DECRYPT_HINT,
                     "name": "refresh · 凭证 cred_5bc9ed3 · credential_decrypt"}
    # 凭证记录条数与字段值不变（本需求绝不自动删改凭证）
    assert "Traceback" not in row["message"] and "Error" not in row["detail"]


def test_repeat_failures_inside_silence_window_do_not_flood(tmp_path):
    """同一三元组在静默窗内重复失败只留一条聚合记录。"""
    ledger, alerts, _db = _ledger(tmp_path, silence_seconds=1800)
    for _ in range(10):
        ledger.record(task="model_probe", credential_id="cred_abc",
                      kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    assert alerts.count_all() == 1
    assert ledger.entries()[0]["count"] == 10


def test_silence_window_expiry_records_again(tmp_path):
    """静默窗过后仍失败 → 再落一条提醒（不是永远不再报）。"""
    clock = _Clock()
    ledger, alerts, _db = _ledger(tmp_path, now=clock, silence_seconds=60)
    for _ in range(3):
        ledger.record(task="refresh", credential_id="cred_x",
                      kind=KIND_CREDENTIAL_DECRYPT)
    assert alerts.count_all() == 1
    clock.now += 120
    ledger.record(task="refresh", credential_id="cred_x",
                  kind=KIND_CREDENTIAL_DECRYPT)
    assert alerts.count_all() == 2


def test_spread_across_two_credentials_escalates(tmp_path):
    """同一 (task, 类别) 波及 2 个凭证即告警，无需各自满 3 次。"""
    ledger, alerts, _db = _ledger(tmp_path)
    # 同任务的**另一类**错误先占位：类别级升级只该波及同类的兄弟条目，
    # 别把 probe_failed 也标成告警中（否则摘要里全是红点）。
    ledger.record(task="quota_probe", credential_id="cred_aaa",
                  kind=KIND_PROBE_FAILED)
    ledger.record(task="quota_probe", credential_id="cred_aaa",
                  kind=KIND_CREDENTIAL_DECRYPT)
    assert alerts.count_all() == 0
    ledger.record(task="quota_probe", credential_id="cred_bbb",
                  kind=KIND_CREDENTIAL_DECRYPT)
    assert alerts.count_all() == 1  # 升级的那一条落库
    decrypts = [e for e in ledger.entries() if e["kind"] == KIND_CREDENTIAL_DECRYPT]
    assert all(entry["alerting"] for entry in decrypts)
    assert [e for e in ledger.entries() if e["kind"] == KIND_PROBE_FAILED][0][
        "alerting"] is False


def test_expired_entry_not_counted_in_spread(tmp_path):
    """窗口外的旧条目不算「波及凭证」：一小时前的 A + 现在的 B 不该升级。"""
    clock = _Clock()
    ledger, alerts, _db = _ledger(tmp_path, now=clock, window_seconds=60)
    ledger.record(task="quota_probe", credential_id="cred_aaaaaaaaaaaa",
                  kind=KIND_CREDENTIAL_DECRYPT)
    clock.now += 5000
    ledger.record(task="quota_probe", credential_id="cred_bbbbbbbbbbbb",
                  kind=KIND_CREDENTIAL_DECRYPT)
    # 过期条目留在 _entries 里（不清理），但不参与 spread、也不影响同 key 重置。
    stored = [e for e in ledger._entries.values()
              if e["kind"] == KIND_CREDENTIAL_DECRYPT]
    assert [e["count"] for e in stored] == [1, 1]
    assert all(entry["alerting"] is False for entry in stored)
    assert alerts.count_all() == 0
    # 但对外 `entries()` 只暴露窗口内那一条（COD-165：过期条目隐藏）。
    visible = [e for e in ledger.entries() if e["kind"] == KIND_CREDENTIAL_DECRYPT]
    assert [e["count"] for e in visible] == [1]


def test_window_expiry_resets_count(tmp_path):
    """窗口外的旧计数不累加：一天的失败 + 今天一次不该被当成连续三次。"""
    clock = _Clock()
    ledger, alerts, _db = _ledger(tmp_path, now=clock, window_seconds=60)
    for _ in range(2):
        ledger.record(task="refresh", credential_id="cred_w",
                      kind=KIND_PROBE_FAILED)
    clock.now += 3600
    ledger.record(task="refresh", credential_id="cred_w", kind=KIND_PROBE_FAILED)
    entry = ledger.entries()[0]
    assert entry["count"] == 1 and entry["alerting"] is False
    assert alerts.count_all() == 0


def test_entries_sort_stably_and_skip_blank_credential(tmp_path):
    """无凭证标识（凭证池级失败）也可记；entries 按 key 稳定排序。"""
    ledger, _alerts, _db = _ledger(tmp_path)
    ledger.record(task="refresh", credential_id=None, kind=KIND_PROBE_FAILED)
    ledger.record(task="quota_probe", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT)
    assert [(e["task"], e["credential"]) for e in ledger.entries()] == [
        ("quota_probe", "cred_1"), ("refresh", "")]


def test_clear_drops_entries_for_task(tmp_path):
    """整轮成功 → 清掉该任务的聚合（成功即恢复）。"""
    ledger, _alerts, _db = _ledger(tmp_path)
    ledger.record(task="refresh", credential_id="cred_1", kind=KIND_PROBE_FAILED)
    ledger.record(task="quota_probe", credential_id="cred_1", kind=KIND_PROBE_FAILED)
    assert ledger.clear(task="refresh") == 1
    assert [e["task"] for e in ledger.entries()] == ["quota_probe"]
    assert ledger.clear(task="refresh") == 0


def test_message_without_hint_has_no_trailing_colon(tmp_path):
    """非解密类失败没有诊断提示，文案不该多出悬空冒号。"""
    ledger, alerts, _db = _ledger(tmp_path)
    for _ in range(3):
        ledger.record(task="refresh", credential_id="cred_1", kind=KIND_PROBE_FAILED)
    assert alerts.recent()[0]["message"] == (
        "后台任务「refresh」对 凭证 cred_1 连续失败 3 次（probe_failed）")


def test_ledger_without_repository_only_aggregates(tmp_path):
    """未注入仓储（老调用方/测试）时只做进程内聚合，不落库也不抛。"""
    ledger = BackgroundFailureLedger(None)
    for _ in range(3):
        ledger.record(task="refresh", credential_id="cred_1", kind=KIND_PROBE_FAILED)
    assert ledger.entries()[0]["alerting"] is True


# ------------------------------------------------------- 三个任务的真实接线


async def test_quota_probe_decrypt_failure_reaches_ledger(repo, tmp_path, caplog):
    """额度探测：解不开 → 进账本（任务名/脱敏凭证/类别齐全），日志带诊断提示。"""
    credentials, db = repo
    bad = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    _break_ciphertext(credentials, db, bad)
    ledger, alerts, _db = _ledger(tmp_path)

    task = QuotaProbeTask(credentials, {"codebuddy": ProbeProvider()}, ledger=ledger)
    with caplog.at_level("ERROR", logger="src.tasks.quota_probe"):
        for _ in range(3):
            report = await task.run_once()

    assert report.skipped == 1
    assert any(DECRYPT_HINT in record.message for record in caplog.records)
    entry = ledger.entries()[0]
    assert entry["task"] == "quota_probe"
    assert entry["credential"] == bad[:12]
    assert entry["kind"] == KIND_CREDENTIAL_DECRYPT
    assert alerts.count_all() == 1


async def test_quota_probe_upstream_failure_reaches_ledger(repo, tmp_path):
    """额度探测：上游探测失败也进账本（类别 probe_failed）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    ledger, _alerts, _db2 = _ledger(tmp_path)
    task = QuotaProbeTask(
        credentials, {"codebuddy": ProbeProvider(error=RuntimeError("boom"))},
        ledger=ledger)
    await task.run_once()
    entry = ledger.entries()[0]
    assert entry["kind"] == KIND_PROBE_FAILED and entry["count"] == 1


async def test_refresh_decrypt_failure_reaches_ledger(repo, tmp_path):
    """预刷新：持锁后重读解不开 → 进账本（两次读点都覆盖）。"""
    credentials, db = repo
    bad = credentials.add(provider="codebuddy", credential_data={
        "bearer_token": "old", "refresh_token": "RT", "auth_source": "oauth",
        "expires_at": 1})
    _break_ciphertext(credentials, db, bad)
    ledger, _alerts, _db = _ledger(tmp_path)

    task = RefreshTask(credentials, {"codebuddy": ProbeProvider(refresh_new="NEW")},
                       skew_seconds=3600, now=lambda: 1000, ledger=ledger)
    await task.run_once()
    entry = ledger.entries()[0]
    assert (entry["task"], entry["kind"]) == ("refresh", KIND_CREDENTIAL_DECRYPT)


async def test_refresh_upstream_failure_reaches_ledger(repo, tmp_path):
    """预刷新：上游刷新失败也进账本（类别 probe_failed）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={
        "bearer_token": "old", "refresh_token": "RT", "auth_source": "oauth",
        "expires_at": 1})

    class _Boom(ProbeProvider):
        async def refresh(self, data):
            raise RuntimeError("upstream down")

    ledger, _alerts, _db2 = _ledger(tmp_path)
    task = RefreshTask(credentials, {"codebuddy": _Boom()}, skew_seconds=3600,
                       now=lambda: 1000, ledger=ledger)
    await task.run_once()
    assert ledger.entries()[0]["kind"] == KIND_PROBE_FAILED


async def test_model_probe_decrypt_failure_reaches_ledger(repo, tmp_path):
    """探活：凭证解不开 → 进账本（探活业务结论本身不记账）。"""
    from src.db.repo import ModelProbeRepository

    credentials, db = repo
    bad = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    _break_ciphertext(credentials, db, bad)
    ledger, _alerts, _db = _ledger(tmp_path)

    task = ModelProbeTask(credentials, {"codebuddy": ProbeProvider()},
                          ModelProbeRepository(db), ledger=ledger)
    # 探活的解密读点在 `_probe_data`（需要有探活目标才会被 run_once 调到）
    assert task._probe_data("codebuddy") is None
    entry = ledger.entries()[0]
    assert (entry["task"], entry["kind"]) == ("model_probe", KIND_CREDENTIAL_DECRYPT)


# --------------------------------------------------- 口径隔离 + 健康摘要下发


def test_background_failures_do_not_touch_request_stats(tmp_path):
    """口径隔离：后台失败不写 usage_events，window_error_rate 仍是 0。"""
    from src.stats.collector import StatsCollector as _Collector

    db = Database(tmp_path / "iso.sqlite3")
    apply_schema(db.connect())
    collector = _Collector(db)
    ledger = BackgroundFailureLedger(AlertRepository(db))
    for _ in range(5):
        ledger.record(task="refresh", credential_id="cred_1",
                      kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)

    assert collector.window_error_rate(since=0) == (0, 0)
    row = db.connect().execute("SELECT COUNT(*) AS n FROM usage_events").fetchone()
    assert row["n"] == 0
    assert isinstance(collector, StatsCollector)


def test_tasks_payload_exposes_background_failures(tmp_path):
    """`/api/tasks` 响应带 `background_failures`（健康摘要），未装配时为 []。"""
    from src.tasks.quota_probe import QuotaProbeTask as _Q
    from src.tasks.refresh import RefreshTask as _R
    from src.tasks.retention import RetentionTask as _Ret
    from src.tasks.runner import TaskRunner
    from src.tasks.status import TaskStatusStore
    from tests.tasks._support import ProbeProvider as _P

    ledger, _alerts, _db = _ledger(tmp_path)
    ledger.record(task="quota_probe", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)

    class _Creds:
        def candidates(self, providers=None, selectable_only=False):
            return []

    class _Stats:
        def purge(self, **_kwargs):
            return 0

    runner = TaskRunner(
        quota_probe=_Q(_Creds(), {"codebuddy": _P()}),
        checkin=None, refresh=_R(_Creds(), {}, skew_seconds=3600),
        retention=_Ret(_Stats()), failure_ledger=ledger)
    assert runner.background_failures()[0]["credential"] == "cred_1"

    bare = TaskRunner(
        quota_probe=_Q(_Creds(), {"codebuddy": _P()}),
        checkin=None, refresh=_R(_Creds(), {}, skew_seconds=3600),
        retention=_Ret(_Stats()), status=TaskStatusStore())
    assert bare.background_failures() == []


# ------------------------------- 返工：成功轮不得清掉本轮新记的失败（COD-145）


def test_clear_keeps_failures_recorded_in_the_same_round(tmp_path):
    """`keep_since` = 本轮开始：本轮内记过的失败不清，之前的不再重复计数才清。"""
    clock = _Clock()
    ledger, _alerts, _db = _ledger(tmp_path, now=clock)
    ledger.record(task="quota_probe", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    # 本轮成功（任务照常返回报告），但失败是本轮刚记的 → 保留，计数才累得起来
    assert ledger.clear(task="quota_probe", keep_since=clock.now) == 0
    assert ledger.entries()[0]["count"] == 1
    # 下一轮开始得晚一点、且没再失败 → 旧记录按「成功即恢复」清掉
    assert ledger.clear(task="quota_probe", keep_since=clock.now + 60) == 1
    assert ledger.entries() == []


async def test_runner_keeps_escalating_across_successful_rounds(repo):
    """端到端：坏凭证每轮都被跳过、任务每轮都「成功」，计数仍要累加并在第 3 轮升级。

    返工前的现场：`_guarded` 每轮成功都无条件 `clear(task=key)`，实测连续 4 轮
    解密失败 `count` 恒为 1，永远进不了 `alert_events`。
    """
    from src.tasks.quota_probe import QuotaProbeTask as _Q
    from src.tasks.refresh import RefreshTask as _R
    from src.tasks.retention import RetentionTask as _Ret
    from src.tasks.runner import TaskRunner
    from tests.tasks._support import ProbeProvider as _P
    from tests.tasks.test_decrypt_failure import _break_ciphertext

    credentials, db = repo
    bad = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    _break_ciphertext(credentials, db, bad)
    before = db.connect().execute(
        "SELECT COUNT(*) AS n FROM credentials").fetchone()["n"]

    ledger = BackgroundFailureLedger(AlertRepository(db))
    alerts = AlertRepository(db)
    probe = _Q(credentials, {"codebuddy": _P()}, ledger=ledger)

    class _Stats:
        def purge(self, **_kwargs):
            return 0

    runner = TaskRunner(
        quota_probe=probe, checkin=None,
        refresh=_R(credentials, {}, skew_seconds=3600),
        retention=_Ret(_Stats()), failure_ledger=ledger)

    for _ in range(4):
        # 每轮任务都「成功」（好凭证照常跑，坏凭证只是被跳过）
        assert await runner._guarded(probe.run_once(), "额度探测",
                                     key="quota_probe") is True

    entries = runner.background_failures()
    assert len(entries) == 1
    entry = entries[0]
    assert (entry["task"], entry["kind"]) == ("quota_probe", KIND_CREDENTIAL_DECRYPT)
    assert entry["credential"] == bad[:12]
    assert entry["count"] == 4          # 返工前恒为 1
    assert entry["alerting"] is True    # 第 3 轮起升级
    assert alerts.count_all() == 1      # 静默窗内只落一条，不刷屏
    # 只诊断不处置：凭证条数与字段值不变
    assert db.connect().execute(
        "SELECT COUNT(*) AS n FROM credentials").fetchone()["n"] == before


# ------------------- entries() 不淘汰过期条目（COD-165）：窗口外隐藏


def test_entries_hides_expired_failures(tmp_path):
    """窗口外条目不再出现在 `entries()`：任务没再跑过也不能一直红着。"""
    clock = _Clock()
    ledger, _alerts, _db = _ledger(tmp_path, now=clock, window_seconds=600)
    ledger.record(task="quota_probe", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    assert len(ledger.entries()) == 1           # 窗口内保留
    clock.now += 600
    assert len(ledger.entries()) == 1           # 边界：恰等于窗口仍保留
    clock.now += 1
    assert ledger.entries() == []               # 严格大于窗口 → 隐藏


def test_entries_shows_failure_again_after_window_record(tmp_path):
    """窗口外被隐藏后再次 record 会重新可见（count 从 1 重来，语义不变）。"""
    clock = _Clock()
    ledger, _alerts, _db = _ledger(tmp_path, now=clock, window_seconds=600)
    ledger.record(task="refresh", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    clock.now += 601
    assert ledger.entries() == []
    # 过滤只发生在读取：内部记录仍在，clear 照旧能清掉它
    ledger.record(task="refresh", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    entry = ledger.entries()[0]
    assert entry["count"] == 1 and entry["last_ts"] == int(clock.now)


def test_entries_filter_does_not_change_clear_semantics(tmp_path):
    """`entries()` 过滤不物理淘汰：窗口外条目仍由 `clear` 按原口径清除。"""
    clock = _Clock()
    ledger, _alerts, _db = _ledger(tmp_path, now=clock, window_seconds=600)
    ledger.record(task="quota_probe", credential_id="cred_1",
                  kind=KIND_CREDENTIAL_DECRYPT, hint=DECRYPT_HINT)
    clock.now += 601
    assert ledger.entries() == []
    assert ledger.clear(task="quota_probe", keep_since=clock.now) == 1
    assert ledger.entries() == []


def test_spread_ignores_credentials_expired_outside_window(tmp_path):
    """spread 与 entries 同一窗口条件：窗口外的兄弟凭证不再推动升级。"""
    clock = _Clock()
    ledger, alerts, _db = _ledger(tmp_path, now=clock, window_seconds=600)
    ledger.record(task="quota_probe", credential_id="cred_aaa",
                  kind=KIND_CREDENTIAL_DECRYPT)
    clock.now += 601
    ledger.record(task="quota_probe", credential_id="cred_bbb",
                  kind=KIND_CREDENTIAL_DECRYPT)
    assert alerts.count_all() == 0      # 只剩 1 个凭证在窗口内，不够波及 2 个
    assert len(ledger.entries()) == 1
