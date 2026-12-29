"""运维告警：规则判定（纯函数）与 TaskStatusStore 连续失败跟踪。"""

from __future__ import annotations

from src.tasks.alerting import SEVERITY_CRITICAL, SEVERITY_WARNING, evaluate_alerts
from src.tasks.status import TaskStatusStore


def _no_alerts(**overrides):
    """默认「一切正常」的 evaluate_alerts 入参，按用例覆盖单项。"""
    kwargs = dict(
        pool={"total": 3, "ready": 3, "cooling": 0, "paused": 0, "disabled": 0},
        pool_ready_min=1,
        failing_tasks=[],
        expiring=[],
        error_counts=(0, 0),
        error_rate_threshold=0.5,
        error_rate_min_requests=20,
    )
    kwargs.update(overrides)
    return evaluate_alerts(**kwargs)

# --------------------------------------------------------- evaluate_alerts


def test_evaluate_pool_empty_is_critical():
    alerts = _no_alerts(pool={"total": 2, "ready": 0, "cooling": 1,
                              "paused": 0, "disabled": 1})
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "pool_empty" and alert.severity == SEVERITY_CRITICAL
    assert alert.scope == "pool"
    assert "可用数为 0" in alert.message
    assert alert.detail["total"] == 2 and alert.detail["threshold"] == 1

def test_evaluate_pool_rule_off_and_zero_total():
    # 阈值 0 = 关闭规则
    assert _no_alerts(pool_ready_min=0,
                      pool={"total": 2, "ready": 0}) == []
    # 池里一个凭证都没有：不是「耗尽」而是「没配」，不告警
    assert _no_alerts(pool={"total": 0, "ready": 0}) == []

def test_evaluate_failing_tasks_warns():
    alerts = _no_alerts(failing_tasks=[("growth", "成长中心", 4)])
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "task_failed" and alert.severity == SEVERITY_WARNING
    assert alert.scope == "growth"
    assert "连续失败 4 次" in alert.message
    assert alert.detail["streak"] == 4

def test_evaluate_expiring_tokens_humanizes_remaining():
    expiring = [
        {"id": "c1", "provider": "codebuddy", "nickname": "甲",
         "token_expires_at": 1_000_000, "remaining": 7200},
        {"id": "c2", "provider": "trae", "nickname": "",
         "token_expires_at": 1_000_000, "remaining": 300},
        {"id": "c3", "provider": "trae", "nickname": "",
         "token_expires_at": 1_000_000, "remaining": 30},
    ]
    alerts = _no_alerts(expiring=expiring)
    assert [a.scope for a in alerts] == ["c1", "c2", "c3"]
    assert all(a.rule == "token_expiring" for a in alerts)
    assert "2.0 小时" in alerts[0].message
    assert "5 分钟" in alerts[1].message
    assert "30 秒" in alerts[2].message
    # 昵称为空时回落到 id，不让文案出现空引号
    assert "c2" in alerts[1].message

def test_evaluate_error_rate_guards():
    # 样本不足：不判
    assert _no_alerts(error_counts=(5, 5), error_rate_min_requests=20) == []
    # 阈值 0 = 关闭
    assert _no_alerts(error_counts=(100, 100), error_rate_threshold=0) == []
    # 请求数为 0：即使 min_requests=0 也不判
    assert _no_alerts(error_counts=(0, 0), error_rate_min_requests=0) == []

def test_evaluate_error_rate_fires_above_threshold():
    alerts = _no_alerts(error_counts=(20, 12))
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "error_rate" and alert.scope == "pool"
    assert "60%" in alert.message
    assert alert.detail["failed"] == 12

def test_evaluate_error_rate_below_threshold_silent():
    # 样本足够但失败占比未达阈值：不报
    assert _no_alerts(error_counts=(20, 5)) == []

def test_evaluate_multiple_rules_at_once():
    alerts = _no_alerts(
        pool={"total": 2, "ready": 0},
        failing_tasks=[("checkin", "每日签到", 3)],
        expiring=[{"id": "c1", "provider": "trae", "nickname": "x",
                   "token_expires_at": 1, "remaining": 60}],
        error_counts=(30, 30),
    )
    assert [a.rule for a in alerts] == [
        "pool_empty", "task_failed", "token_expiring", "error_rate"]

# --------------------------------------------------------- TaskStatusStore


def test_status_store_tracks_consecutive_failures():
    store = TaskStatusStore(now=lambda: 1.0)
    store.record("growth", started_at=0, ok=False, report=None, error="boom")
    store.record("growth", started_at=0, ok=False, report=None, error="boom")
    assert store.consecutive_failures("growth") == 2
    store.record("growth", started_at=0, ok=True, report={}, error=None)
    assert store.consecutive_failures("growth") == 0
    # 从未运行的任务不算连续失败
    assert store.consecutive_failures("checkin") == 0

def test_status_store_failing_threshold_and_sorting():
    store = TaskStatusStore(now=lambda: 1.0)
    for _ in range(3):
        store.record("growth", started_at=0, ok=False, report=None, error="x")
    store.record("checkin", started_at=0, ok=False, report=None, error="x")
    # 阈值 0 = 关闭规则
    assert store.failing(0) == []
    assert store.failing(2) == [("growth", 3)]
    assert store.failing(1) == [("checkin", 1), ("growth", 3)]

# -------------------------------------- 单 Key 用量暴涨 / 非工作时段请求


def test_evaluate_key_burst_fires_per_key():
    alerts = _no_alerts(
        key_usage=[{"api_key_id": "k1", "username": "alice",
                    "requests": 12, "tokens": 900_000},
                   {"api_key_id": "k2", "username": "bob",
                    "requests": 3, "tokens": 100}],
        key_burst_tokens=500_000,
    )
    assert [a.rule for a in alerts] == ["key_burst"]
    alert = alerts[0]
    assert alert.scope == "k1"
    assert alert.severity == SEVERITY_WARNING
    assert alert.detail["tokens"] == 900_000
    assert "alice" in alert.message


def test_evaluate_key_burst_threshold_disabled():
    assert _no_alerts(key_usage=[{"api_key_id": "k1", "username": "a",
                                  "requests": 1, "tokens": 10**9}],
                      key_burst_tokens=0) == []


def test_evaluate_key_burst_below_threshold_silent():
    assert _no_alerts(key_usage=[{"api_key_id": "k1", "username": "a",
                                  "requests": 1, "tokens": 499_999}],
                      key_burst_tokens=500_000) == []


def test_evaluate_key_burst_handles_missing_fields():
    """老行/异常行缺字段：按 0 处理，不抛异常。"""
    alerts = _no_alerts(key_usage=[{"api_key_id": "k1", "tokens": 600_000}],
                        key_burst_tokens=500_000)
    assert alerts[0].scope == "k1"
    assert alerts[0].detail["username"] is None
    assert alerts[0].detail["requests"] == 0


def test_evaluate_off_hours_fires_above_min_requests():
    alerts = _no_alerts(error_counts=(30, 0), off_hours=True,
                        off_hours_min_requests=20)
    assert [a.rule for a in alerts] == ["off_hours"]
    assert alerts[0].detail["requests"] == 30


def test_evaluate_off_hours_requires_min_requests():
    assert _no_alerts(error_counts=(19, 0), off_hours=True,
                      off_hours_min_requests=20) == []


def test_evaluate_off_hours_disabled_by_zero_threshold_or_flag():
    assert _no_alerts(error_counts=(999, 0), off_hours=True,
                      off_hours_min_requests=0) == []
    assert _no_alerts(error_counts=(999, 0), off_hours=False,
                      off_hours_min_requests=20) == []


def test_in_off_hours_window_semantics():
    from src.tasks.alerting import in_off_hours

    # 白天工作 9..19：区间半开 [9, 19)
    assert in_off_hours(8, 9, 19) is True
    assert in_off_hours(9, 9, 19) is False
    assert in_off_hours(18, 9, 19) is False
    assert in_off_hours(19, 9, 19) is True
    # 跨零点工作 22..7
    assert in_off_hours(23, 22, 7) is False
    assert in_off_hours(6, 22, 7) is False
    assert in_off_hours(7, 22, 7) is True
    assert in_off_hours(12, 22, 7) is True
    # 相等 = 关闭
    assert in_off_hours(3, 0, 0) is False

# ------------------------------------------------------------ 预算分层告警


def test_parse_levels_dedupes_sorts_and_filters():
    from src.tasks.alerting import parse_levels

    assert parse_levels("50,80,95,100") == (50, 80, 95, 100)
    assert parse_levels("100, 50,abc,0,101,50,") == (50, 100)
    assert parse_levels("") == ()
    assert parse_levels("  ,  ") == ()


def test_month_start_is_beijing_month_boundary():
    """预算自然月按**北京时间**结算，与签到 / 限额护栏同一口径。

    不能用 `time.localtime(start)` 断言：CI（UTC）下北京月初会落在上个月
    最后一天的 16:00，于是本地（Asia/Shanghai）绿、CI 红。
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from src.tasks.alerting import month_start

    moment = datetime.fromtimestamp(month_start(1_790_000_000),
                                     ZoneInfo("Asia/Shanghai"))
    assert (moment.day, moment.hour, moment.minute, moment.second) == (1, 0, 0, 0)
    assert moment.month == datetime.fromtimestamp(1_790_000_000,
                                                  ZoneInfo("Asia/Shanghai")).month


def test_evaluate_budget_reports_highest_reached_level():
    alerts = _no_alerts(budget_cny=100.0, budget_spent=85.0,
                        budget_levels=(50, 80, 95, 100))
    assert [a.rule for a in alerts] == ["budget"]
    assert alerts[0].scope == "budget_80"
    assert alerts[0].severity == SEVERITY_WARNING
    assert alerts[0].detail["percent"] == 85.0


def test_evaluate_budget_overrun_is_critical():
    alerts = _no_alerts(budget_cny=100.0, budget_spent=140.0,
                        budget_levels=(50, 80, 95, 100))
    assert alerts[0].scope == "budget_100"
    assert alerts[0].severity == SEVERITY_CRITICAL


def test_evaluate_budget_below_first_level_silent():
    assert _no_alerts(budget_cny=100.0, budget_spent=49.9,
                      budget_levels=(50, 80)) == []


def test_evaluate_budget_disabled_by_zero_budget_or_empty_levels():
    assert _no_alerts(budget_cny=0.0, budget_spent=999.0,
                      budget_levels=(50,)) == []
    assert _no_alerts(budget_cny=100.0, budget_spent=999.0,
                      budget_levels=()) == []
    assert _no_alerts(budget_cny=100.0, budget_spent=0.0,
                      budget_levels=(50,)) == []


def test_evaluate_channel_dead_fires_for_zero_success_channel():
    """渠道零成功 → critical；`last_ok` 进 detail 供「多久没成功」定位。"""
    alerts = _no_alerts(dead_channels=[
        {"provider": "officeace", "requests": 551, "last_ok": 1793000000}])
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "channel_dead" and alert.severity == SEVERITY_CRITICAL
    assert alert.scope == "officeace"
    assert alert.detail["requests"] == 551
    assert "551 次请求全部失败" in alert.message


def test_evaluate_channel_dead_never_succeeded_wording():
    alerts = _no_alerts(dead_channels=[
        {"provider": "zen", "requests": 40, "last_ok": None}])
    assert "从未成功过" in alerts[0].message


def test_evaluate_channel_dead_absent_when_no_rows():
    assert _no_alerts(dead_channels=[]) == []
    assert _no_alerts(dead_channels=None) == []


def test_evaluate_checkin_fails_above_streak_threshold():
    alerts = _no_alerts(
        checkin_failures=[{"credential_id": "cred_a", "nickname": "主账号",
                           "provider": "lingxi", "streak": 18,
                           "message": "上游今日每日积分尚未发放（稍后重试）"}],
        checkin_fail_min_streak=3)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "checkin_failing" and alert.severity == SEVERITY_WARNING
    assert alert.scope == "cred_a"
    assert "凭证「主账号」连续 18 轮签到失败" in alert.message
    assert alert.detail["streak"] == 18
    assert alert.detail["nickname"] == "主账号"
    assert alert.detail["provider"] == "lingxi"
    # 昵称外发要打码；凭证 id 留在 scope 供定位
    assert alert.public_message().count("主账号") == 0
    assert alert.pii == ("主账号",)


def test_evaluate_checkin_without_nickname_falls_back_to_id():
    """凭证已删 / 老数据无昵称：文案回落 credential_id，不显示空引号。"""
    alerts = _no_alerts(
        checkin_failures=[{"credential_id": "cred_a", "streak": 5, "message": "x"}],
        checkin_fail_min_streak=3)
    assert "凭证「cred_a」连续 5 轮签到失败" in alerts[0].message
    assert alerts[0].detail["nickname"] == ""
    assert alerts[0].pii == ()


def test_evaluate_checkin_fails_below_threshold_or_rule_off():
    rows = [{"credential_id": "cred_a", "streak": 2, "message": "x"}]
    assert _no_alerts(checkin_failures=rows, checkin_fail_min_streak=3) == []
    # 规则关闭（阈值 0）→ 即使调用方误传数据也不报
    assert _no_alerts(checkin_failures=rows, checkin_fail_min_streak=0) == []


# --------------------------------------------------------- credit_expiring
def test_evaluate_credit_expiring_aggregates_by_tier_and_payload():
    now = 1000
    ladder = [(now + 3600, 100.0), (now + 3600, 50.0), (now + 7200, 200.0)]
    alerts = _no_alerts(
        credit_expiries=[{"id": "cred_a", "provider": "codebuddy",
                          "nickname": "主账号", "quota_expiry_ladder": ladder}],
        credit_expiry_window_seconds=36 * 3600, now=now)
    assert [a.rule for a in alerts] == ["credit_expiring", "credit_expiring"]
    first, second = alerts
    assert first.severity == SEVERITY_WARNING
    assert first.scope == f"cred_a:{now + 3600}"
    assert first.detail["credential_id"] == "cred_a"
    assert first.detail["provider"] == "codebuddy"
    assert first.detail["expires_at"] == now + 3600
    assert first.detail["remaining"] == 150.0
    assert len(first.detail["entries"]) == 2
    assert "主账号" in first.message and "150" in first.message
    assert first.public_message().count("主账号") == 0
    assert first.pii == ("主账号",)
    assert second.scope == f"cred_a:{now + 7200}"
    assert second.detail["remaining"] == 200.0


def test_evaluate_credit_expiring_skips_expired_zero_and_empty_ladder():
    now = 1000
    rows = [
        {"id": "cred_a", "provider": "trae", "nickname": "",
         "quota_expiry_ladder": [
             (now - 10, 500.0),          # 已过期
             (now, 500.0),               # 恰在 now：不算窗口内
             (now + 3600, 0.0),          # 剩余为 0
             (now + 36 * 3600 + 1, 9.0), # 窗口外
         ]},
        {"id": "cred_b", "provider": "trae", "nickname": "",
         "quota_expiry_ladder": None},
        {"id": "cred_c", "provider": "trae", "nickname": "",
         "quota_expiry_ladder": []},
    ]
    assert _no_alerts(credit_expiries=rows,
                      credit_expiry_window_seconds=36 * 3600, now=now) == []


def test_evaluate_credit_expiring_window_boundary_and_disabled():
    now = 1000
    ladder = [(now + 3600, 10.0)]
    rows = [{"id": "cred_a", "provider": "trae", "nickname": "n",
             "quota_expiry_ladder": ladder}]
    # 恰在窗口上界：命中（now < expiring_at <= now + window）
    hit = _no_alerts(credit_expiries=rows,
                     credit_expiry_window_seconds=3600, now=now)
    assert len(hit) == 1 and hit[0].scope == f"cred_a:{now + 3600}"
    # 窗口 ≤ 0 或未传：规则关闭
    assert _no_alerts(credit_expiries=rows,
                      credit_expiry_window_seconds=0, now=now) == []
    assert _no_alerts(credit_expiries=rows, now=now) == []
    assert _no_alerts(credit_expiries=None,
                      credit_expiry_window_seconds=3600, now=now) == []

def test_evaluate_restricted_credentials_warns_one_per_provider_error():
    """账号被上游风控限制：同 provider 同错误码只落一条，凭证 id 全列在 detail。"""
    alerts = _no_alerts(restricted_credentials=[
        {"credential_id": "cred_a", "nickname": "主账号", "provider": "raccoon",
         "cooling_until": 1700000000, "err_count": 2},
        {"credential_id": "cred_b", "nickname": "", "provider": "raccoon",
         "cooling_until": 1700000100, "err_count": 1},
    ])
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "credential_restricted"
    assert alert.severity == SEVERITY_WARNING
    assert alert.scope == "raccoon:account_restricted"
    assert "主账号" in alert.message
    assert alert.detail["credential_ids"] == ["cred_a", "cred_b"]
    assert alert.detail["count"] == 2
    assert alert.detail["cooling_until"] == 1700000100


def test_evaluate_restricted_provider_escalation_is_manual_alert():
    """整渠道 72h 无成功：critical 告警待人工确认，scope 仍按 provider+error 去重。"""
    alerts = _no_alerts(restricted_providers=[{
        "provider": "raccoon", "error_type": "account_restricted",
        "restricted": 21}])
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.rule == "provider_restricted"
    assert alert.severity == SEVERITY_CRITICAL
    assert alert.scope == "raccoon:account_restricted"
    assert alert.detail["restricted"] == 21
