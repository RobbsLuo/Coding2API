"""后台任务运行态：进程内 last-run 记录 + /api/tasks 端点。

这一组守着两条容易退化的语义：
1. **只记真实执行**：签到未到点 / 活跃上报未启用是 no-op，不能覆盖上一次
   结果——否则页面显示「签到刚刚跑过」，而当天其实一次都没签。
2. **周期与开关是当前生效值**：改完热更立刻反映在任务卡片上，不是装配快照。
"""

from __future__ import annotations

import pytest

from src.auth.session import create_session_token
from src.config import Settings
from src.provider.base import Quota
from src.stats.collector import StatsCollector
from src.tasks import TaskReport
from src.tasks.activity import ActivityTask
from src.tasks.checkin import CheckinTask
from src.tasks.quota_probe import QuotaProbeTask
from src.tasks.refresh import RefreshTask
from src.tasks.retention import RetentionTask
from src.tasks.runner import TaskRunner, build_runner
from src.tasks.status import TASK_BY_KEY, TASK_GROUPS, TASK_SPECS, TaskStatusStore
from tests.helpers.constants import SECRET


class StubProvider:
    id = "codebuddy"

    async def probe_quota(self, _data):
        return Quota(remaining=5, total=10, probed_at=1)

    async def checkin(self, _data):  # pragma: no cover - 不在本组触发
        raise AssertionError("不应触发签到")

    def checkin_scope(self, _data):  # pragma: no cover
        return "scope"

    def credential_from(self, data):  # pragma: no cover
        from src.provider.codebuddy.credential import CodeBuddyCredential

        return CodeBuddyCredential.from_dict(data)

    async def refresh(self, data):  # pragma: no cover
        return data


def _runner(repo_tuple, provider, *, status=None, quota_minutes=60):
    credentials, db = repo_tuple
    return TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": provider}, None),
        checkin=CheckinTask(credentials, {"codebuddy": provider}),
        refresh=RefreshTask(credentials, {"codebuddy": provider}, skew_seconds=3600),
        retention=RetentionTask(StatsCollector(db)),
        quota_probe_minutes=quota_minutes,
        status=status,
    )


async def _noop() -> None:
    return None


# ------------------------------------------------------------ TaskStatusStore

def test_store_records_only_last_run_and_counts():
    store = TaskStatusStore(now=lambda: 111.0)
    store.record("quota_probe", started_at=100.0, ok=True,
                 report={"attempted": 1}, error=None)
    store.record("quota_probe", started_at=105.0, ok=False,
                 report=None, error="boom")

    run = store.get("quota_probe")
    assert run is not None
    assert run.started_at == 105.0 and run.finished_at == 111.0
    assert run.ok is False and run.error == "boom" and run.report is None
    assert store.runs("quota_probe") == 2          # 只涨不重置
    assert store.get("never") is None and store.runs("never") == 0


def test_store_tracks_cumulative_failures():
    """累计失败数（/metrics 的 task_failures_total）：单调递增，成功不清零。"""
    store = TaskStatusStore(now=lambda: 1.0)
    store.record("quota_probe", started_at=0.0, ok=True, report=None, error=None)
    assert store.failures("quota_probe") == 0
    store.record("quota_probe", started_at=0.0, ok=False, report=None, error="x")
    store.record("quota_probe", started_at=0.0, ok=False, report=None, error="x")
    store.record("quota_probe", started_at=0.0, ok=True, report=None, error=None)
    # 连续失败被成功清零，但累计失败不受影响
    assert store.consecutive_failures("quota_probe") == 0
    assert store.failures("quota_probe") == 2
    assert store.failures("never") == 0


def test_store_defaults_to_wall_clock():
    """未注入时钟时用真实时间（否则页面的「距今多久」会退化成常量）。"""
    store = TaskStatusStore()
    store.record("quota_probe", started_at=1.0, ok=True, report=None, error=None)
    assert store.get("quota_probe").finished_at > 1_000_000_000


# --------------------------------------------------------- 记录语义（TaskRunner）

async def test_guarded_without_key_does_not_touch_status(repo):
    """未标 key 的调用不写运行态（一次性/测试路径）。"""
    runner = _runner(repo, StubProvider())
    assert await runner._guarded(_noop(), "无 key") is True
    assert runner.status.get("quota_probe") is None
    assert runner.status.runs("quota_probe") == 0


async def test_guarded_records_real_run_and_skips_noop(repo):
    """核心语义：真实执行入账，返回 None 的 no-op 不覆盖上一次结果。"""
    store = TaskStatusStore(now=lambda: 1000.0)
    runner = _runner(repo, StubProvider(), status=store)

    async def real():
        return TaskReport(attempted=2, succeeded=1, failed=1)

    assert await runner._guarded(real(), "额度探测", key="quota_probe") is True
    first = store.get("quota_probe")
    assert first is not None and first.ok is True
    assert first.report == {"attempted": 2, "succeeded": 1, "failed": 1, "skipped": 0, "manual": 0}
    assert store.runs("quota_probe") == 1

    # 第二轮是 no-op：不覆盖、不计数
    assert await runner._guarded(_noop(), "额度探测", key="quota_probe") is True
    assert store.get("quota_probe") == first
    assert store.runs("quota_probe") == 1


async def test_guarded_records_failure_and_dict_report(repo):
    """失败要记 error；清理任务返回 dict 也要能落成报告。"""
    store = TaskStatusStore(now=lambda: 5.0)
    runner = _runner(repo, StubProvider(), status=store)

    async def boom():
        raise RuntimeError("上游 500")

    assert await runner._guarded(boom(), "明细清理", key="retention") is False
    run = store.get("retention")
    assert run is not None and run.ok is False and run.error == "上游 500"

    async def dict_report():
        return {"rolled_up": 3, "purged": 1}

    assert await runner._guarded(dict_report(), "明细清理", key="retention") is True
    assert store.get("retention").report == {"rolled_up": 3, "purged": 1}


async def test_guarded_falls_back_for_opaque_result(repo):
    """既非 TaskReport 也非 dict 的返回值要兜成可 JSON 化的摘要。"""
    store = TaskStatusStore()
    runner = _runner(repo, StubProvider(), status=store)

    async def opaque():
        return object()

    await runner._guarded(opaque(), "额度探测", key="quota_probe")
    report = store.get("quota_probe").report
    assert report is not None and report["result"].startswith("<object object")


def test_as_report_prefers_dict_and_falls_back():
    """`as_dict()` 存在就用它；返回非 dict 时继续走 dict / repr 兜底。"""
    from src.tasks.runner import _as_report

    assert _as_report(TaskReport(attempted=1)) == {
        "attempted": 1, "succeeded": 0, "failed": 0, "skipped": 0, "manual": 0}
    assert _as_report({"custom": 1}) == {"custom": 1}

    class Lying:
        def as_dict(self):
            return ["not", "a", "dict"]

    assert _as_report(Lying())["result"].startswith("<")


# ------------------------------------------------------------ task_status 快照

def test_task_status_lists_assembled_tasks_with_intervals(repo):
    runner = _runner(repo, StubProvider())
    status = runner.task_status()

    # 未装配 growth / activity（构造时没传）→ 不出现在清单里
    assert [item["key"] for item in status] == [
        "quota_probe", "refresh", "checkin", "retention"]
    by_key = {item["key"]: item for item in status}
    assert by_key["quota_probe"]["interval_seconds"] == 3600.0
    assert by_key["quota_probe"]["group"] == "account"
    assert by_key["retention"]["group"] == "ops"
    assert by_key["checkin"]["interval_seconds"] == 600.0
    assert by_key["retention"]["interval_seconds"] == 300.0
    assert by_key["quota_probe"]["enabled"] is True
    assert by_key["quota_probe"]["last_started_at"] is None
    assert by_key["quota_probe"]["last_ok"] is None
    assert by_key["quota_probe"]["last_report"] is None
    assert by_key["quota_probe"]["last_error"] is None
    assert by_key["quota_probe"]["runs"] == 0


def test_task_status_reflects_hot_interval_changes(repo):
    """周期必须现读：热更后同一 runner 的 task_status 立刻反映新值。"""
    current = {"minutes": 60}

    def minutes() -> int:
        return current["minutes"]

    credentials, db = repo
    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": StubProvider()}, None),
        checkin=CheckinTask(credentials, {"codebuddy": StubProvider()}),
        refresh=RefreshTask(credentials, {"codebuddy": StubProvider()}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        quota_probe_minutes=minutes,
    )
    assert runner.task_status()[0]["interval_seconds"] == 3600.0
    current["minutes"] = 15
    assert runner.task_status()[0]["interval_seconds"] == 900.0


def test_task_status_reports_activity_interval_and_toggle(repo):
    """活跃上报：窗口周期固定 10 分钟，enabled 是开关的当前值。"""
    credentials, db = repo
    enabled = {"on": False}

    def is_on() -> bool:
        return enabled["on"]

    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": StubProvider()}, None),
        checkin=CheckinTask(credentials, {"codebuddy": StubProvider()}),
        refresh=RefreshTask(credentials, {"codebuddy": StubProvider()}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        activity=ActivityTask(credentials, {"codebuddy": StubProvider()}),
        activity_enabled=is_on,
    )

    def activity_item():
        return next(i for i in runner.task_status() if i["key"] == "activity")

    assert activity_item()["interval_seconds"] == 600.0
    assert activity_item()["enabled"] is False
    enabled["on"] = True
    assert activity_item()["enabled"] is True


def test_task_status_includes_growth_when_assembled(repo):
    credentials, db = repo
    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": StubProvider()}, None),
        checkin=CheckinTask(credentials, {"codebuddy": StubProvider()}),
        refresh=RefreshTask(credentials, {"codebuddy": StubProvider()}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        growth=object(),
        growth_interval_minutes=10,
    )
    growth = next(i for i in runner.task_status() if i["key"] == "growth")
    assert growth["interval_seconds"] == 600.0     # 下限 5 分钟，10 分钟生效


def test_task_status_includes_backup_when_assembled(repo, tmp_path):
    """装配 backup 后出现在清单里，周期/保留份数现读热更值。"""
    from src.tasks.backup import BackupTask

    credentials, db = repo
    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": StubProvider()}, None),
        checkin=CheckinTask(credentials, {"codebuddy": StubProvider()}),
        refresh=RefreshTask(credentials, {"codebuddy": StubProvider()}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        backup=BackupTask(tmp_path / "x.sqlite3"),
        backup_interval_minutes=120,
    )
    item = next(i for i in runner.task_status() if i["key"] == "backup")
    assert item["name"] == "数据库备份"
    assert item["interval_seconds"] == 7200.0
    assert item["enabled"] is True
    # 未装配时不出现
    runner_without = _runner(repo, StubProvider())
    assert "backup" not in [i["key"] for i in runner_without.task_status()]


def test_runner_reuses_injected_status_store(repo):
    store = TaskStatusStore()
    runner = _runner(repo, StubProvider(), status=store)
    assert runner.status is store


def test_task_specs_are_unique_and_named():
    assert len({spec.key for spec in TASK_SPECS}) == len(TASK_SPECS)
    group_keys = {key for key, _ in TASK_GROUPS}
    for spec in TASK_SPECS:
        assert spec.name and spec.description
        # 分组必须真实存在：否则管理台二级 tab 里会出现「无主」任务
        assert spec.group in group_keys, spec.key
        assert TASK_BY_KEY[spec.key] is spec


def test_every_hot_setting_task_owner_is_a_real_task():
    """配置项的 task 归属必须是真实任务 key，否则页面会归到不存在的卡片。"""
    from src.runtime_settings import HOT_SETTINGS

    for setting in HOT_SETTINGS:
        if setting.task is not None:
            assert setting.task in TASK_BY_KEY, setting.key


# ------------------------------------------------------------- /api/tasks 端点

def test_tasks_requires_admin(admin_client):
    _app, client = admin_client
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    assert client.get("/api/tasks").status_code == 403


def test_tasks_returns_runtime_snapshot(admin_client):
    """端点返回已装配任务的运行态 + server_time；启动首轮探测已入账。"""
    _app, client = admin_client
    body = client.get("/api/tasks").json()
    assert isinstance(body["server_time"], int) and body["server_time"] > 0
    assert body["groups"] == [
        {"value": "account", "label": "账号维护"},
        {"value": "model", "label": "模型与渠道"},
        {"value": "ops", "label": "运维与数据"},
    ]
    keys = [item["key"] for item in body["tasks"]]
    assert "quota_probe" in keys and "retention" in keys
    probe = next(item for item in body["tasks"] if item["key"] == "quota_probe")
    assert probe["name"] == "额度探测"
    assert probe["group"] == "account"
    assert probe["interval_seconds"] == 3600.0
    assert probe["last_ok"] is True            # 启动首轮探测（zen/kilo 虚拟凭证）也是真实执行
    assert probe["last_report"] == {
        "attempted": 2, "succeeded": 2, "failed": 0, "skipped": 0, "manual": 0}
    assert probe["runs"] == 1
    assert "description" in probe


def test_tasks_endpoint_without_runner_returns_empty_list(tmp_path):
    """app.state 上还没有 runner（未进 lifespan）时不能 500。"""
    from fastapi.testclient import TestClient

    from src.main import build_app

    app = build_app(Settings(_env_file=None, APP_SECRET=SECRET,
                             ADMIN_USERNAMES="root", DATA_DIR=str(tmp_path)))
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("root", SECRET))
    response = client.get("/api/tasks")   # 不进 with：lifespan 未运行
    assert response.status_code == 200
    assert response.json()["tasks"] == []


def test_settings_snapshot_carries_task_owner(tmp_path):
    """任务归属随 /api/settings 下发：前端据此把配置归到任务卡片。"""
    from fastapi.testclient import TestClient

    from src.main import build_app

    app = build_app(Settings(_env_file=None, APP_SECRET=SECRET,
                             ADMIN_USERNAMES="root", DATA_DIR=str(tmp_path)))
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("root", SECRET))
    by_key = {item["key"]: item for item in client.get("/api/settings").json()["settings"]}
    assert by_key["quota_probe_minutes"]["task"] == "quota_probe"
    assert by_key["growth_interval_minutes"]["task"] == "growth"
    assert by_key["activity_report_enabled"]["task"] == "activity"
    assert by_key["default_model"]["task"] is None
    # 无任务归属的项带网关卡组，供前端分一级 tab
    assert by_key["default_model"]["group"] == "model_routing"
    assert by_key["context_compress_enabled"]["group"] == "compress"
    assert by_key["stream_idle_timeout_seconds"]["group"] == "stream_thinking"
    assert by_key["gateway_paused"]["group"] == "gateway_control"
    assert by_key["codebuddy_chat_min_interval"]["group"] == "chat_throttle"
    assert by_key["codearts_chat_min_interval"]["group"] == "codearts_throttle"
    assert by_key["quota_probe_minutes"]["group"] is None
    # 卡片内分节只对任务项下发
    assert by_key["alert_for_ticks"]["section"] == "基础与迟滞"
    assert by_key["default_model"]["section"] is None


def test_build_runner_accepts_shared_status_store(repo):
    """生产装配传共享 store，端点才能读到 runner 写下的运行态。"""
    credentials, db = repo
    store = TaskStatusStore()
    config = Settings(_env_file=None, APP_SECRET=SECRET)
    runner = build_runner(credentials, {}, StatsCollector(db), config, status=store)
    assert runner.status is store


# ------------------------------------------------------- 手动触发（run_task）

async def test_run_task_executes_and_returns_fresh_status(repo):
    """手动触发跑真一轮并回最新运行态：ran=True、runs 递增、带 report。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    runner = _runner(repo, StubProvider())

    result = await runner.run_task("quota_probe")

    assert result["key"] == "quota_probe"
    assert result["ran"] is True and result["busy"] is False
    assert result["runs"] == 1
    assert result["last_ok"] is True
    assert result["last_report"] == {
        "attempted": 1, "succeeded": 1, "failed": 0, "skipped": 0, "manual": 0}
    # 回读的与 store 里的是同一份
    assert runner.status.runs("quota_probe") == 1


async def test_run_task_unknown_key_raises(repo):
    """未装配 / 不存在的 key 显式报错，由端点翻成 400。"""
    from src.tasks.runner import UnknownTaskError

    runner = _runner(repo, StubProvider())
    with pytest.raises(UnknownTaskError) as caught:
        await runner.run_task("ghost")
    assert caught.value.key == "ghost"
    # growth 未装配 → 同样不在清单里
    with pytest.raises(UnknownTaskError):
        await runner.run_task("growth")


async def test_run_task_reports_noop_as_not_ran(repo):
    """开关关着的任务手动触发记 ran=False：不把「关了」谎报成「跑过了」。"""
    credentials, db = repo
    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": StubProvider()}, None),
        checkin=CheckinTask(credentials, {"codebuddy": StubProvider()}),
        refresh=RefreshTask(credentials, {"codebuddy": StubProvider()}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        activity=ActivityTask(credentials, {"codebuddy": StubProvider()}),
        activity_enabled=lambda: False,
    )

    result = await runner.run_task("activity")

    assert result["ran"] is False and result["busy"] is False
    assert result["runs"] == 0
    assert runner.status.get("activity") is None


async def test_run_task_bypasses_activity_hour_window(repo):
    """手动触发绕过 due() 时点窗口：窗口外也真跑（开关开着）。"""
    credentials, db = repo
    provider = _ActivityProvider()
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    runner = TaskRunner(
        quota_probe=QuotaProbeTask(credentials, {"codebuddy": provider}, None),
        checkin=CheckinTask(credentials, {"codebuddy": provider}),
        refresh=RefreshTask(credentials, {"codebuddy": provider}, skew_seconds=1),
        retention=RetentionTask(StatsCollector(db)),
        activity=ActivityTask(credentials, {"codebuddy": provider}),
        activity_enabled=lambda: True,
    )
    # 构造一个恒不到点的 due（时点窗口外）
    runner._activity.due = lambda: False

    result = await runner.run_task("activity")

    assert result["ran"] is True
    assert provider.activity_calls == 1


async def test_run_task_bypasses_checkin_window(repo):
    """手动触发签到同样绕过 due() 时点窗口：窗口外也真跑。

    回归：此前只有 activity 特判 manual，签到恒走 `_sync_checkin`，
    管理台点「立即运行签到」在非时点窗口返回 ran=False（与文档契约不符）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    runner = _runner(repo, StubProvider())
    calls: list[str] = []

    async def fake_run_once(**kwargs):
        calls.append("ran")
        return {"succeeded": 1}

    runner._checkin.due = lambda: False
    runner._checkin.run_once = fake_run_once  # type: ignore[method-assign]

    result = await runner.run_task("checkin")

    assert result["ran"] is True
    assert calls == ["ran"]


async def test_run_task_skips_when_already_running(repo):
    """同一任务已在跑时立刻返回 busy，不排队、不并发打上游。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    runner = _runner(repo, StubProvider())
    runner._running.add("quota_probe")          # 模拟周期循环正在跑

    result = await runner.run_task("quota_probe")

    assert result["ran"] is False and result["busy"] is True
    assert runner.status.runs("quota_probe") == 0


async def test_run_task_records_failure_with_error(repo):
    """手动触发失败同样算「跑了一轮」：ran=True 但 last_ok=False 带 error。"""
    runner = _runner(repo, StubProvider())

    def boom() -> dict:
        raise RuntimeError("磁盘写满")

    runner._retention.run_once = boom  # type: ignore[method-assign]

    result = await runner.run_task("retention")

    assert result["ran"] is True and result["busy"] is False
    assert result["last_ok"] is False and result["last_error"] == "磁盘写满"
    assert result["runs"] == 1


async def test_run_task_releases_running_flag_after_run(repo):
    """跑完必须释放「运行中」标记，否则该任务再也触发不了。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    runner = _runner(repo, StubProvider())

    await runner.run_task("quota_probe")

    assert "quota_probe" not in runner._running


async def test_run_guarded_skips_when_key_busy(repo):
    """周期循环撞上手动触发（或反之）时跳过本轮，不并发跑同一任务。"""
    runner = _runner(repo, StubProvider())
    calls: list[int] = []

    async def body():
        calls.append(1)
        return TaskReport(attempted=1)

    runner._running.add("quota_probe")          # 该 key 正被占用

    ok, ran = await runner._run_guarded(body, "额度探测", key="quota_probe")

    assert (ok, ran) == (False, False)
    assert calls == []                          # 根本没跑
    assert runner.status.runs("quota_probe") == 0


async def test_run_guarded_without_key_runs_and_reports(repo):
    """无 key 的路径（测试 / 一次性任务）照跑，且 ran 跟随 ok。"""
    runner = _runner(repo, StubProvider())
    calls: list[int] = []

    async def body():
        calls.append(1)
        return None

    ok, ran = await runner._run_guarded(body, "一次性")

    assert (ok, ran) == (True, True)
    assert calls == [1]


def test_task_item_reports_running_flag(repo):
    """task_status 的 running 字段与内部集合一致：前端据此禁用按钮。"""
    runner = _runner(repo, StubProvider())
    assert runner.task_status()[0]["running"] is False
    runner._running.add("quota_probe")
    assert runner.task_status()[0]["running"] is True


class _ActivityProvider(StubProvider):
    """支持活跃上报的最小 provider 桩。"""

    def __init__(self) -> None:
        self.activity_calls = 0

    def activity_scope(self, _data):
        return "scope"

    async def activity(self, _data):
        from src.provider.codebuddy.activity import ActivityResult

        self.activity_calls += 1
        return ActivityResult(ok=True, message="")


async def test_run_task_is_exposed_by_the_endpoint(admin_client):
    """端点把 runner 的手动触发结果原样回给管理台。"""
    _app, client = admin_client
    response = client.post("/api/tasks/quota_probe/run",
                           headers={"x-requested-with": "XMLHttpRequest"})
    assert response.status_code == 200
    body = response.json()
    assert body["key"] == "quota_probe"
    assert body["ran"] is True and body["busy"] is False
    assert body["runs"] == 2      # 启动首轮 + 手动一轮


def test_run_task_endpoint_requires_admin(admin_client):
    _app, client = admin_client
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    response = client.post("/api/tasks/quota_probe/run",
                           headers={"x-requested-with": "XMLHttpRequest"})
    assert response.status_code == 403


def test_run_task_endpoint_rejects_unknown_key(admin_client):
    _app, client = admin_client
    response = client.post("/api/tasks/ghost/run",
                           headers={"x-requested-with": "XMLHttpRequest"})
    assert response.status_code == 400
    assert "unknown task" in response.json()["error"]["message"]


def test_run_task_endpoint_without_runner_returns_400(tmp_path):
    """lifespan 未运行时 app.state 上没有 runner，不能 500。"""
    from fastapi.testclient import TestClient

    from src.main import build_app

    app = build_app(Settings(_env_file=None, APP_SECRET=SECRET,
                             ADMIN_USERNAMES="root", DATA_DIR=str(tmp_path)))
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("root", SECRET))
    response = client.post("/api/tasks/quota_probe/run",
                           headers={"x-requested-with": "XMLHttpRequest"})
    assert response.status_code == 400
    assert "not available" in response.json()["error"]["message"]
