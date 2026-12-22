"""运行时配置热更：覆盖层语义、仓储、管理台端点。

这一组测试守着三条容易退化的语义：
1. 生效值 = DB 覆盖 > env 默认；「恢复默认」必须真的把行删掉而不是写空串。
2. 非法值/未知 key 一律拒绝，且拒绝发生在**落库之前**（写坏组合无法追溯）。
3. 读取路径不吃库：覆盖值在内存缓存里，热更才有意义。
"""

from __future__ import annotations

import json

import pytest

from src.auth.session import create_session_token
from src.config import Settings
from src.db.conn import Database
from src.db.migrate import apply_schema
from src.db.repo import RuntimeSettingsRepository
from src.runtime_settings import (
    GATEWAY_GROUPS,
    HOT_BY_KEY,
    HOT_SETTINGS,
    InvalidSetting,
    RuntimeSettings,
    format_value,
    load_runtime_settings,
    now_seconds,
    parse_value,
    validate_group,
)
from tests.helpers.constants import SECRET


class MemoryStore:
    """最小 SettingsStore：只实现读写三动作，避免测试依赖数据库。"""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.rows: dict[str, str] = dict(initial or {})
        self.set_calls: list[tuple[str, str, int | None]] = []

    def load(self) -> dict[str, str]:
        return dict(self.rows)

    def set(self, key: str, value: str, now: int | None = None) -> None:
        self.rows[key] = value
        self.set_calls.append((key, value, now))

    def delete(self, key: str) -> None:
        self.rows.pop(key, None)


def _base(**overrides) -> Settings:
    defaults = {"_env_file": None, "APP_SECRET": SECRET, "DATA_DIR": "./data"}
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


@pytest.fixture()
def runtime() -> RuntimeSettings:
    return RuntimeSettings(_base(), MemoryStore())


# ------------------------------------------------------------------ 白名单

def test_hot_settings_keys_unique_and_env_names_derived():
    keys = [item.key for item in HOT_SETTINGS]
    assert len(keys) == len(set(keys))
    for item in HOT_SETTINGS:
        assert item.env_name == item.key.upper()
        assert item.label and item.description


def test_gateway_groups_are_named_and_unique():
    keys = [key for key, _ in GATEWAY_GROUPS]
    assert len(keys) == len(set(keys))
    for _key, label in GATEWAY_GROUPS:
        assert label


def test_grouping_is_partitioned_between_tasks_and_gateway_groups():
    """每项要么属于一个任务，要么落在一个网关卡组；两者互斥且都有归属。

    否则前端渲染时会把这道配置项整个漏掉（既不在任务 tab，也不在任何网关 tab）。
    """
    group_keys = {key for key, _ in GATEWAY_GROUPS}
    for item in HOT_SETTINGS:
        if item.task is not None:
            assert item.group is None, item.key
        else:
            assert item.group in group_keys, item.key


def test_sections_only_inside_task_cards():
    """卡片内分节只用于任务项；告警 21 项必须有节标题，否则又变回一长列。"""
    for item in HOT_SETTINGS:
        if item.section is not None:
            assert item.task is not None, item.key
            assert item.section.strip(), item.key
    alert_sections = [item.section for item in HOT_SETTINGS if item.task == "alert"]
    assert alert_sections == [
        "基础与迟滞"] * 8 + ["规则阈值"] * 6 + ["单 Key 与时段"] * 5 + \
        ["月度预算"] * 2 + ["渠道与签到"] * 4


# ------------------------------------------------------------ 值解析与校验

def test_parse_value_parses_each_supported_kind():
    assert parse_value("quota_probe_minutes", "15") == 15
    assert parse_value("pacer_min_seconds", "2.5") == 2.5


def test_floor_clamps_env_value_and_stale_override_is_dropped():
    """生效下限（floor）与写入下限（minimum）双保险：

    - env 值低于 floor（如旧部署 env=1）→ 读路径钳到 floor，UI 回显与
      实际运行是同一套数字；
    - 旧版（minimum 更宽时）写入的越界覆盖行 → reload 按非法行丢弃回落
      env 默认，并记警告日志；
    - 新写入越下限 → 直接拒绝。
    """
    runtime = RuntimeSettings(_base(growth_interval_minutes=1), MemoryStore())
    assert runtime.get("growth_interval_minutes") == 5
    assert runtime.growth_interval_minutes == 5
    stale = RuntimeSettings(_base(), MemoryStore({"growth_interval_minutes": "1"}))
    assert stale.get("growth_interval_minutes") == 60
    with pytest.raises(InvalidSetting):
        runtime.set("growth_interval_minutes", 1)
    with pytest.raises(InvalidSetting):
        runtime.set("quota_probe_minutes", 0)
    assert parse_value("activity_report_enabled", "yes") is True
    assert parse_value("activity_report_enabled", "off") is False
    assert parse_value("default_model", "glm-5.2") == "glm-5.2"


def test_model_tier_rules_roundtrip_and_strict_validation():
    """分档规则：合法值原样落地（写入即可生效），非法值写入即拒。"""
    runtime = RuntimeSettings(_base(), MemoryStore())
    assert runtime.model_tier_rules == ""
    runtime.set("model_tier_rules", "background:512=cheap;think=reasoner")
    assert runtime.model_tier_rules == "background:512=cheap;think=reasoner"
    for bad in ("think", "unknown=model", "background=cheap", "think="):
        with pytest.raises(InvalidSetting, match="model_tier_rules"):
            runtime.set("model_tier_rules", bad)
    # 空文本 = 恢复默认（分档关闭）
    runtime.set("model_tier_rules", "")
    assert runtime.model_tier_rules == ""


def test_parse_value_rejects_unknown_key():
    with pytest.raises(InvalidSetting, match="unknown setting"):
        parse_value("app_secret", "x")


# ------------------------------------------------------- 上游状态页聚合配置

def test_upstream_status_settings_parse_and_floor(runtime):
    """两个热更项的类型 / 范围：周期下限 1 分钟，开关是 bool。"""
    assert parse_value("upstream_status_minutes", "12") == 12
    assert parse_value("upstream_status_enabled", "off") is False
    assert runtime.upstream_status_minutes == 5           # 默认 5 分钟
    assert runtime.upstream_status_enabled is True        # 默认开启
    with pytest.raises(InvalidSetting, match="不能小于"):
        parse_value("upstream_status_minutes", "0")
    with pytest.raises(InvalidSetting, match="期望 int"):
        parse_value("upstream_status_minutes", "abc")
    assert HOT_BY_KEY["upstream_status_minutes"].task == "upstream_status"
    assert HOT_BY_KEY["upstream_status_enabled"].task == "upstream_status"


def test_upstream_status_minutes_floor_clamps_stale_override():
    """旧版写入的 0 被 reload 丢弃、env 值低于 floor 时钳到 floor。"""
    stale = RuntimeSettings(_base(), MemoryStore({"upstream_status_minutes": "0"}))
    assert stale.upstream_status_minutes == 5             # 回落 env 默认
    clamped = RuntimeSettings(_base(UPSTREAM_STATUS_MINUTES=0), MemoryStore())
    assert clamped.upstream_status_minutes == 1           # 钳到 floor


@pytest.mark.parametrize("raw", ["maybe", "", "2"])
def test_parse_value_rejects_non_boolean(raw):
    with pytest.raises(InvalidSetting):
        parse_value("activity_report_enabled", raw)


def test_parse_value_rejects_non_numeric_and_out_of_range():
    with pytest.raises(InvalidSetting, match="期望 int"):
        parse_value("quota_probe_minutes", "abc")
    with pytest.raises(InvalidSetting, match="不能小于"):
        parse_value("quota_probe_minutes", "-1")
    with pytest.raises(InvalidSetting, match="不能大于"):
        parse_value("activity_report_hour", "24")


def test_parse_value_rejects_blank_default_model():
    with pytest.raises(InvalidSetting, match="不能为空"):
        parse_value("default_model", "   ")


def test_parse_value_rejects_overlong_string_setting():
    """L7：字符串类热更项有长度上限，拦住粘贴事故级别的写入。"""
    from src.runtime_settings import MAX_STRING_SETTING_LENGTH

    with pytest.raises(InvalidSetting, match="不能超过"):
        parse_value("model_blocklist", "x" * (MAX_STRING_SETTING_LENGTH + 1))


def test_error_summary_controlled_identifiers():
    """对外错误标识取自受控字段（status / error_code / 类名），不含正文。"""
    from src.engine.executor import _error_summary

    class WithStatus(Exception):
        status = 502

    class WithCode(Exception):
        status = 0                    # 非正值不当作 status
        error_code = 11102

    assert _error_summary(None) == ""
    assert _error_summary(WithStatus()) == "upstream status 502"
    assert _error_summary(WithCode()) == "upstream code 11102"
    assert _error_summary(RuntimeError("body-secret")) == "RuntimeError"


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "Infinity", "NaN"])
def test_parse_value_rejects_non_finite_float(raw):
    """NaN 与任何数比较都为 False，会同时绕过 min/max；±inf 对未设 maximum 的
    float 项也直接通过。非有限值必须在写入前拒绝（H1）。
    """
    # pacer_min_seconds 无 upper bound，正是 nan/inf 原先能溜进去的一类
    with pytest.raises(InvalidSetting, match="有限数值"):
        parse_value("pacer_min_seconds", raw)
    # 有 upper bound 的项同样拦（nan 绕过 max）
    with pytest.raises(InvalidSetting, match="有限数值"):
        parse_value("context_compress_safety_ratio", raw)


def test_parse_value_rejects_non_finite_before_snapshot_reload(runtime):
    """坏行（历史写入的 inf）在 reload 时被忽略，不会污染生效值（H1）。"""
    runtime._store.set("pacer_min_seconds", "inf")
    runtime.reload()
    assert not runtime.is_overridden("pacer_min_seconds")


def test_format_value_is_inverse_of_parse_value():
    assert format_value(True) == "true"
    assert format_value(False) == "false"
    assert format_value(7) == "7"
    assert format_value(1.5) == "1.5"
    assert parse_value("activity_report_enabled", format_value(True)) is True


# ---------------------------------------------------------------- 跨字段校验

def test_validate_group_rejects_reversed_pacer_bounds():
    with pytest.raises(InvalidSetting, match="不能大于"):
        validate_group({"pacer_min_seconds": 30, "pacer_max_seconds": 5})


def test_validate_group_checks_single_sided_update_against_current():
    """只提交下限时，必须与「当前生效上限」比较，否则单字段就能绕过校验。"""
    with pytest.raises(InvalidSetting, match="不能大于"):
        validate_group({"pacer_min_seconds": 30}, current=lambda key: 5)


def test_validate_group_allows_unrelated_and_unknown_only_fields():
    validate_group({"pacer_min_seconds": 1})
    validate_group({"default_model": "x"}, current=lambda key: 0)
    with pytest.raises(InvalidSetting, match="unknown setting"):
        validate_group({"nope": 1})


# ------------------------------------------------------------ 覆盖层读取语义

def test_override_wins_over_env_and_reset_restores(runtime):
    base_default = runtime.get("quota_probe_minutes")
    runtime.set("quota_probe_minutes", 15)
    assert runtime.quota_probe_minutes == 15
    assert runtime.is_overridden("quota_probe_minutes") is True

    runtime.reset("quota_probe_minutes")
    assert runtime.quota_probe_minutes == base_default
    assert runtime.is_overridden("quota_probe_minutes") is False


def test_set_none_means_restore_default(runtime):
    runtime.set("pacer_min_seconds", 9)
    runtime.set("pacer_min_seconds", None)
    assert runtime.is_overridden("pacer_min_seconds") is False


def test_set_blank_string_also_means_restore_default(runtime):
    runtime.set("default_model", "glm-5.2")
    runtime.set("default_model", "   ")
    assert runtime.is_overridden("default_model") is False


# ------------------------------------------------------- blocked_ips 写入校验

def test_blocked_ips_rejects_invalid_entry_before_storing(runtime):
    runtime.set("blocked_ips", "10.0.0.0/8")
    before = runtime.blocked_ips
    with pytest.raises(InvalidSetting) as excinfo:
        runtime.set("blocked_ips", "10.0.0.0/8, 1.2.3.999")
    message = str(excinfo.value)
    assert "非法 IP/CIDR" in message
    assert "1.2.3.999" in message
    # 拒绝必须发生在落库之前：原有覆盖值保持不变，不写脏数据
    assert runtime.blocked_ips == before
    assert runtime._store.rows["blocked_ips"] == before       # noqa: SLF001


def test_blocked_ips_enforces_entry_limit(runtime):
    too_many = ",".join(f"10.0.{index // 256}.{index % 256}" for index in range(33))
    with pytest.raises(InvalidSetting, match="最多 32 条"):
        runtime.set("blocked_ips", too_many)
    assert runtime.is_overridden("blocked_ips") is False
    exactly = ",".join(f"10.0.{index // 256}.{index % 256}" for index in range(32))
    runtime.set("blocked_ips", exactly)
    assert len(runtime.blocked_ips.split(",")) == 32


def test_blocked_ips_is_normalized_on_write(runtime):
    runtime.set("blocked_ips", "10.0.0.1,10.0.0.1,192.168.0.0/16")
    assert runtime._store.rows["blocked_ips"] == "10.0.0.1/32,192.168.0.0/16"  # noqa: SLF001
    assert runtime.blocked_ips == "10.0.0.1/32,192.168.0.0/16"


def test_blocked_ips_blank_and_none_still_mean_restore_default(runtime):
    runtime.set("blocked_ips", "10.0.0.0/8")
    runtime.set("blocked_ips", "")
    assert runtime.is_overridden("blocked_ips") is False
    runtime.set("blocked_ips", "10.0.0.0/8")
    runtime.set("blocked_ips", None)
    assert runtime.is_overridden("blocked_ips") is False
    assert runtime.blocked_ips == ""


def test_set_many_validates_before_writing_anything(runtime):
    with pytest.raises(InvalidSetting):
        runtime.set_many({"pacer_min_seconds": 30, "pacer_max_seconds": 5})
    # 校验失败时一条都不该落库：半新半旧的组合比拒绝更糟
    assert runtime.is_overridden("pacer_min_seconds") is False
    assert runtime.is_overridden("pacer_max_seconds") is False


def test_set_many_applies_group_atomically(runtime):
    runtime.set_many({"pacer_min_seconds": 1, "pacer_max_seconds": 3})
    assert runtime.pacer_min_seconds == 1
    assert runtime.pacer_max_seconds == 3


def test_set_many_group_validates_against_post_commit_effective_values(runtime):
    """同批提交「重置 + 改对端」时，比较的必须是重置后的 env 默认值。"""
    # env 默认 pacer_min=5, max=20；先把 max 覆盖成 100
    runtime.set("pacer_max_seconds", 100)
    # 同一批：max 恢复默认（20），min 提到 50 → 50 > 20，必须拒绝
    with pytest.raises(InvalidSetting, match="不能大于"):
        runtime.set_many({"pacer_max_seconds": None, "pacer_min_seconds": 50})
    # 拒绝后旧覆盖仍在，没有半写状态
    assert runtime.pacer_max_seconds == 100
    # 反过来：max 恢复默认、min 保持不变则合法
    runtime.set_many({"pacer_max_seconds": None, "pacer_min_seconds": 1})
    assert runtime.pacer_max_seconds == 20


def test_effective_after_falls_back_to_base_for_untouched_keys(runtime):
    """未提交的对端回落 env：env 默认 max=20，提交 min=30 必须被拒。"""
    with pytest.raises(InvalidSetting, match="不能大于"):
        runtime.set_many({"pacer_min_seconds": 30})


def test_set_and_reset_reject_unknown_key(runtime):
    with pytest.raises(InvalidSetting):
        runtime.set("nope", 1)
    with pytest.raises(InvalidSetting):
        runtime.reset("nope")


def test_every_hot_key_exposes_a_matching_property(runtime):
    """每个白名单 key 必须有同名热更属性；否则消费方读到的还是 env 旧值。"""
    for item in HOT_SETTINGS:
        assert isinstance(getattr(runtime, item.key), (int, float, bool, str))


def test_blocklist_patterns_recomputed_from_effective_value(runtime):
    runtime.set("model_blocklist", "a*, b ,,c")
    assert runtime.blocklist_patterns == ("a*", "b", "c")
    runtime.reset("model_blocklist")
    assert runtime.blocklist_patterns == _base().blocklist_patterns


def test_base_settings_blocklist_patterns_still_available():
    """覆盖层自己算黑名单，但 Settings 的同名字段仍是公开契约（不能被删）。"""
    assert _base(MODEL_BLOCKLIST="x*, y").blocklist_patterns == ("x*", "y")


def test_reload_skips_unknown_and_malformed_rows():
    store = MemoryStore({"quota_probe_minutes": "abc",
                         "app_secret": "should-not-load",
                         "pacer_min_seconds": "2.5"})
    runtime = RuntimeSettings(_base(), store)
    assert runtime.pacer_min_seconds == 2.5
    assert runtime.is_overridden("quota_probe_minutes") is False
    assert runtime.is_overridden("app_secret") is False


def test_env_value_reports_default_even_when_overridden(runtime):
    runtime.set("quota_probe_minutes", 15)
    assert runtime.env_value("quota_probe_minutes") == _base().quota_probe_minutes


def test_snapshot_shape(runtime):
    runtime.set("quota_probe_minutes", 15)
    rows = runtime.snapshot()
    assert [row["key"] for row in rows] == [item.key for item in HOT_SETTINGS]
    row = next(item for item in rows if item["key"] == "quota_probe_minutes")
    assert row["value"] == 15 and row["default"] == _base().quota_probe_minutes
    assert row["overridden"] is True and row["env_name"] == "QUOTA_PROBE_MINUTES"
    assert row["kind"] == "int" and row["label"] and row["description"]


def test_unknown_attributes_delegate_to_base(runtime):
    assert runtime.app_secret == SECRET
    assert runtime.db_path == _base().db_path


def test_dunder_attributes_do_not_delegate(runtime):
    """内部名必须直接 AttributeError，否则 reload/copy 会踩到无限递归。"""
    with pytest.raises(AttributeError):
        _ = runtime.__deepcopy__  # noqa: B018


def test_current_exposes_effective_value_for_group_validation(runtime):
    runtime.set("pacer_max_seconds", 7)
    assert runtime.current("pacer_max_seconds") == 7


def test_load_runtime_settings_and_now_seconds():
    store = MemoryStore({"quota_probe_minutes": "9"})
    runtime = load_runtime_settings(_base(), store)
    assert isinstance(runtime, RuntimeSettings)
    assert runtime.quota_probe_minutes == 9
    assert now_seconds() > 0


# ---------------------------------------------------------------- 仓储层

def test_repository_round_trip(tmp_path):
    db = Database(tmp_path / "settings.sqlite3")
    apply_schema(db.connect())
    repo = RuntimeSettingsRepository(db)

    assert repo.load() == {}
    repo.set("quota_probe_minutes", "15", now=100)
    assert repo.load() == {"quota_probe_minutes": "15"}
    assert repo.updated_at()["quota_probe_minutes"] == 100

    # 覆盖同一 key：upsert 而不是插入第二行
    repo.set("quota_probe_minutes", "30", now=200)
    assert repo.load() == {"quota_probe_minutes": "30"}
    assert repo.updated_at()["quota_probe_minutes"] == 200

    repo.set("default_model", "glm-5.2")
    assert repo.updated_at()["default_model"] > 0      # now 省略时取当前时间

    repo.delete("quota_probe_minutes")
    assert repo.load() == {"default_model": "glm-5.2"}
    db.close()


# ------------------------------------------------------------ 管理台端点

@pytest.fixture()
def admin_app(tmp_path):
    from fastapi.testclient import TestClient

    from src.main import build_app

    settings = _base(DATA_DIR=str(tmp_path), ADMIN_USERNAMES="root",
                     QUOTA_PROBE_MINUTES="10")
    app = build_app(settings)
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("root", SECRET))
    with client:
        yield app, client


def test_list_settings_requires_admin(admin_app):
    _app, client = admin_app
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    assert client.get("/api/settings").status_code == 403


def test_get_settings_returns_snapshot_with_defaults(admin_app):
    _app, client = admin_app
    body = client.get("/api/settings").json()
    assert body["overridden"] == 0
    row = next(item for item in body["settings"] if item["key"] == "quota_probe_minutes")
    assert row["value"] == 10 and row["default"] == 10 and row["overridden"] is False


def test_put_settings_persists_override_and_reports_it(admin_app):
    app, client = admin_app
    response = client.put("/api/settings", json={"values": {"quota_probe_minutes": 25}})
    assert response.status_code == 200
    body = response.json()
    row = next(item for item in body["settings"] if item["key"] == "quota_probe_minutes")
    assert row["value"] == 25 and row["overridden"] is True

    # 覆盖必须落到 DB（重启后仍生效）并且立刻反映在 Services 上
    assert app.state.runtime_settings.quota_probe_minutes == 25
    assert RuntimeSettingsRepository(Database(app.state.settings.db_path)).load() == {
        "quota_probe_minutes": "25"}


def test_put_settings_null_restores_default(admin_app):
    _app, client = admin_app
    client.put("/api/settings", json={"values": {"quota_probe_minutes": 25}})
    body = client.put("/api/settings", json={"values": {"quota_probe_minutes": None}}).json()
    row = next(item for item in body["settings"] if item["key"] == "quota_probe_minutes")
    assert row["overridden"] is False and row["value"] == 10


def test_put_settings_requires_admin(admin_app):
    _app, client = admin_app
    client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
    assert client.put("/api/settings",
                      json={"values": {"quota_probe_minutes": 1}}).status_code == 403


def test_put_settings_requires_csrf_header(admin_app):
    _app, client = admin_app
    response = client.put("/api/settings", json={"values": {"quota_probe_minutes": 1}},
                          headers={"Origin": "http://evil.example.com"})
    assert response.status_code == 403


def test_put_settings_rejects_non_object_values(admin_app):
    _app, client = admin_app
    assert client.put("/api/settings", json={"values": []}).status_code == 400
    assert client.put("/api/settings", json={}).status_code == 400


def test_put_settings_is_audited(admin_app):
    """配置写入留痕：谁在什么时候把哪几个键改成了什么。

    模型黑名单（「加入黑名单」按钮）与告警 webhook 都走这条接口，改掉却不进
    审计，事后无法回答「是谁把它关的」。失败的写入（非法值 / 非 admin）不留痕。
    """
    app, client = admin_app
    client.put("/api/settings", json={"values": {"model_blocklist": "glm-*"}})
    events = app.state.audit.query(action="settings.update")
    assert len(events) == 1
    assert events[0]["actor"] == "root"
    assert events[0]["detail"] == "model_blocklist"

    # 多键一次提交：detail 是排序后的键名清单（不记录值，避免把密钥写进审计）
    client.put("/api/settings", json={"values": {
        "model_blocklist": "", "quota_probe_minutes": 5}})
    details = sorted(event["detail"] for event in
                     app.state.audit.query(action="settings.update"))
    assert details == ["model_blocklist", "model_blocklist, quota_probe_minutes"]

    # 非法值在落库前就被拒，不该产生审计
    assert client.put("/api/settings",
                      json={"values": {"activity_report_hour": 99}}).status_code == 400
    assert len(app.state.audit.query(action="settings.update")) == 2


def test_put_settings_rejects_invalid_value_with_actionable_message(admin_app):
    _app, client = admin_app
    response = client.put("/api/settings",
                          json={"values": {"activity_report_hour": 99}})
    assert response.status_code == 400
    assert "不能大于" in response.json()["error"]["message"]


def test_put_settings_rejects_unknown_key(admin_app):
    _app, client = admin_app
    assert client.put("/api/settings",
                      json={"values": {"app_secret": "x"}}).status_code == 400


def test_hot_settings_are_wired_into_running_services(admin_app):
    """热更的意义在于「改完立刻生效」：调度窗口与后台周期必须读覆盖层。"""
    app, client = admin_app
    client.put("/api/settings", json={"values": {
        "quota_expiry_window_seconds": 0,
        "quota_expiry_secondary_window_seconds": 123,
        "growth_interval_minutes": 7,
    }})
    runtime = app.state.runtime_settings
    scheduler = app.state.services.executor._deps.scheduler  # noqa: SLF001
    assert scheduler.expiry_window == 0
    assert scheduler.secondary_expiry_window == 0        # 主窗口 ≤0 时次窗口一并失效
    assert runtime.growth_interval_minutes == 7
    assert HOT_BY_KEY["growth_interval_minutes"].kind is int


def test_every_hot_setting_is_read_lazily_not_baked_at_startup(admin_app):
    """回归：`live(config.x)` 会当场求值再包成常量，等于没热更。

    装配必须传 `lambda: runtime.x`。这里对每个「已接线的热更点」在运行时
    改值，断言消费方拿到的是**新值**——只断言 snapshot 会漏掉烘焙 bug。
    """
    app, client = admin_app
    runtime = app.state.runtime_settings
    deps = app.state.services.executor._deps  # noqa: SLF001
    runner = app.state.task_runner

    client.put("/api/settings", json={"values": {
        "default_model": "kimi-k3",
        "codebuddy_chat_min_interval": 12.5,
        "zen_chat_min_interval": 7.5,
        "kilo_chat_min_interval": 4.5,
        "pacer_min_seconds": 3,
        "pacer_max_seconds": 8,
        "quota_probe_minutes": 33,
        "refresh_interval_minutes": 21,
        "growth_interval_minutes": 9,
        "activity_report_enabled": True,
        "activity_report_hour": 5,
        "conversation_sticky_seconds": 99,
        "model_blocklist": "foo*",
        "privacy_rules": "email,cn_mobile",
        "privacy_placeholder_roundtrip": True,
    }})

    # Executor 侧：默认模型每次请求现读
    assert runtime.default_model == "kimi-k3"
    assert deps.default_model() == "kimi-k3"
    # 调度器与粘性 TTL
    assert deps.affinity.ttl_seconds == 99
    # 聊天节流器：CB/TRAE 共享同一个 Pacer 实例，但按凭证分桶、桶内允许并发
    assert app.state.services.registry["codebuddy"].pacer.min_seconds == 12.5
    assert app.state.services.registry["codebuddy"].pacer.max_seconds == 12.5
    assert app.state.services.registry["codebuddy"].pacer.allow_concurrent is True
    assert app.state.services.registry["trae"].pacer is \
        app.state.services.registry["codebuddy"].pacer
    # zen 独立 pacer：默认不节流，也不与 CB/TRAE 共享（共享会让 zen 空等）
    zen_pacer = app.state.services.registry["zen"].pacer
    assert zen_pacer is not app.state.services.registry["codebuddy"].pacer
    assert zen_pacer.min_seconds == 7.5
    assert zen_pacer.max_seconds == 7.5
    assert zen_pacer.allow_concurrent is True
    # kilo 同样独立 pacer：与 zen / CB / TRAE 互不共享
    kilo_pacer = app.state.services.registry["kilo"].pacer
    assert kilo_pacer is not app.state.services.registry["codebuddy"].pacer
    assert kilo_pacer is not zen_pacer
    assert kilo_pacer.min_seconds == 4.5
    assert kilo_pacer.max_seconds == 4.5
    assert kilo_pacer.allow_concurrent is True
    # 后台任务周期与开关
    assert runner._quota_interval == 33 * 60        # noqa: SLF001
    assert runner._refresh_interval == 21 * 60      # noqa: SLF001
    assert runner._growth_interval == 9 * 60        # noqa: SLF001
    assert runner._activity_enabled() is True       # noqa: SLF001
    assert runner._activity._hour == 5              # noqa: SLF001
    # 上游状态页周期同样现读（装配时传的是 lambda，不是 live() 快照）
    assert runner._upstream_status_interval == 5 * 60   # noqa: SLF001
    client.put("/api/settings", json={"values": {"upstream_status_minutes": 11}})
    assert runner._upstream_status_interval == 11 * 60  # noqa: SLF001
    # 出站隐私脱敏：装配传的是 lambda，改完下一请求即生效
    assert deps.privacy_rules() == "email,cn_mobile"
    # 占位符往返开关同样走 lambda 热更
    assert runtime.privacy_placeholder_roundtrip is True
    assert deps.privacy_placeholder_roundtrip() is True
    # 模型黑名单基于生效值重算（不是 Settings 的 cached_property）
    assert runtime.blocklist_patterns == ("foo*",)
    assert app.state.services.settings.blocklist_patterns == ("foo*",)


def test_zen_pacer_is_independent_and_disabled_by_default(admin_app):
    """回归：zen 曾与 CB/TRAE 共用 pacer，默认 5s。

    后果是 zen 请求排在 CB/TRAE 之后要空等满最小间隔（连发/并发时每个 +5s），
    而 zen 是匿名免费层、没有账号级频率风控，节流纯属自伤。
    """
    app, client = admin_app
    registry = app.state.services.registry  # type: ignore[attr-defined]
    zen = registry["zen"].pacer
    cb = registry["codebuddy"].pacer
    assert zen is not cb                                  # 不共享
    assert zen is not registry["trae"].pacer
    assert zen.disabled is True                           # 默认 0 → 不节流
    assert app.state.runtime_settings.zen_chat_min_interval == 0

    client.put("/api/settings", json={"values": {"zen_chat_min_interval": 2}})
    assert zen.min_seconds == 2 and zen.max_seconds == 2   # 热更不烘焙
    assert cb.min_seconds == 5                             # 改 zen 不影响 CB/TRAE


def test_kilo_pacer_is_independent_and_disabled_by_default(admin_app):
    """kilo 与 zen 一样是匿名免费层：独立 pacer、默认不节流，不与 CB/TRAE 共享。"""
    app, client = admin_app
    registry = app.state.services.registry  # type: ignore[attr-defined]
    kilo = registry["kilo"].pacer
    cb = registry["codebuddy"].pacer
    assert kilo is not cb                                 # 不共享
    assert kilo is not registry["trae"].pacer
    assert kilo is not registry["zen"].pacer
    assert kilo.disabled is True                          # 默认 0 → 不节流
    assert app.state.runtime_settings.kilo_chat_min_interval == 0

    client.put("/api/settings", json={"values": {"kilo_chat_min_interval": 3}})
    assert kilo.min_seconds == 3 and kilo.max_seconds == 3  # 热更不烘焙
    assert cb.min_seconds == 5                              # 改 kilo 不影响 CB/TRAE
    assert registry["zen"].pacer.disabled is True           # 也不影响 zen


# ------------------------------------------------ TRAE 账号身份（issue #56）

def test_base_settings_trae_identities_parses_numbers():
    """默认 `0`（免费档）；留空 = 不过滤（None）。"""
    assert _base().trae_identities == frozenset({0})
    assert _base(TRAE_ACCOUNT_IDENTITIES="").trae_identities is None
    assert _base(TRAE_ACCOUNT_IDENTITIES="0,1,2,3,5").trae_identities == \
        frozenset({0, 1, 2, 3, 5})


def test_base_settings_trae_identities_tolerates_typos():
    """手写逗号串的笔误不该让整条渠道的清单拉取失败；全非法等价于没配。"""
    assert _base(TRAE_ACCOUNT_IDENTITIES="0, 1 , x").trae_identities == frozenset({0, 1})
    assert _base(TRAE_ACCOUNT_IDENTITIES="免费").trae_identities is None


def test_trae_identities_recomputed_from_effective_value(runtime):
    """热更：改完身份下一次拉取即生效（不能缓存 env 值）。"""
    assert runtime.trae_identities == frozenset({0})
    runtime.set("trae_account_identities", "0, 2")
    assert runtime.trae_identities == frozenset({0, 2})
    runtime.reset("trae_account_identities")
    assert runtime.trae_identities == frozenset({0})


# ------------------------------------------------------ TRAE 缓存命中率校准

def test_cache_ratio_settings_defaults_and_parse(runtime):
    """两项的类型 / 范围 / 分组：比例 [0,1]、周期下限 60 分钟。"""
    assert runtime.trae_assumed_cache_ratio == 0.95
    assert runtime.cache_ratio_interval_minutes == 360
    assert parse_value("trae_assumed_cache_ratio", "0.8") == 0.8
    assert parse_value("cache_ratio_interval_minutes", "120") == 120
    with pytest.raises(InvalidSetting, match="不能大于"):
        parse_value("trae_assumed_cache_ratio", "1.2")
    with pytest.raises(InvalidSetting, match="不能小于"):
        parse_value("trae_assumed_cache_ratio", "-0.1")
    with pytest.raises(InvalidSetting, match="不能小于"):
        parse_value("cache_ratio_interval_minutes", "30")
    # 比例是网关计费项，周期归到校准任务卡片
    assert HOT_BY_KEY["trae_assumed_cache_ratio"].group == "gateway_control"
    assert HOT_BY_KEY["trae_assumed_cache_ratio"].task is None
    assert HOT_BY_KEY["cache_ratio_interval_minutes"].task == "cache_ratio"


def test_cache_ratio_override_round_trip():
    """覆盖值生效、恢复默认后回落 env。"""
    store = MemoryStore()
    runtime = RuntimeSettings(_base(), store)
    runtime.set("trae_assumed_cache_ratio", 0.72)
    assert runtime.trae_assumed_cache_ratio == 0.72
    assert runtime.is_overridden("trae_assumed_cache_ratio")
    runtime.reset("trae_assumed_cache_ratio")
    assert runtime.trae_assumed_cache_ratio == 0.95


def test_cache_ratio_interval_floor_clamps_stale_override():
    stale = RuntimeSettings(_base(), MemoryStore({"cache_ratio_interval_minutes": "5"}))
    assert stale.cache_ratio_interval_minutes == 360     # 非法行被丢弃回落默认
    clamped = RuntimeSettings(_base(CACHE_RATIO_INTERVAL_MINUTES=1), MemoryStore())
    assert clamped.cache_ratio_interval_minutes == 60    # 钳到 floor


def test_trae_assumed_cache_ratio_reaches_client_and_runner(admin_app):
    """比例必须热更到 TRAE 客户端与校准任务周期（装配传 lambda，不是快照）。"""
    app, client = admin_app
    runner = app.state.task_runner
    trae_client = app.state.services.registry["trae"].client

    client.put("/api/settings", json={"values": {
        "trae_assumed_cache_ratio": 0.61,
        "cache_ratio_interval_minutes": 90,
    }})

    # 客户端每帧现读取值器（不重建连接）
    assert trae_client._assumed_cache_ratio() == 0.61       # noqa: SLF001
    assert runner._cache_ratio_interval == 90 * 60           # noqa: SLF001
    assert "cache_ratio" in {item["key"] for item in runner.task_status()}


def test_cost_routing_enabled_defaults_off_and_hot_reloads():
    """成本档开关：默认关闭，写入后运行态立即生效（无需重启）。"""
    runtime = RuntimeSettings(_base(), MemoryStore())
    assert runtime.cost_routing_enabled is False
    runtime.set("cost_routing_enabled", True)
    assert runtime.cost_routing_enabled is True
    runtime.set("cost_routing_enabled", False)
    assert runtime.cost_routing_enabled is False


# ------------------------------------------------ 渠道作用域（provider_settings）

class MemoryProviderStore:
    """最小 ProviderSettingsStore：provider → {key: value}。"""

    def __init__(self, initial: dict[str, dict[str, str]] | None = None) -> None:
        self.rows: dict[str, dict[str, str]] = {
            provider: dict(values) for provider, values in (initial or {}).items()}
        self.set_calls: list[tuple[str, str, str, int | None]] = []
        self.delete_calls: list[tuple[str, str]] = []

    def load_provider(self) -> dict[str, dict[str, str]]:
        return {provider: dict(values) for provider, values in self.rows.items()}

    def set_provider(self, provider: str, key: str, value: str,
                     now: int | None = None) -> None:
        self.rows.setdefault(provider, {})[key] = value
        self.set_calls.append((provider, key, value, now))

    def delete_provider(self, provider: str, key: str) -> None:
        self.rows.get(provider, {}).pop(key, None)
        self.delete_calls.append((provider, key))


def _scoped_runtime(provider_rows=None) -> tuple[RuntimeSettings, MemoryProviderStore]:
    store = MemoryProviderStore(provider_rows)
    return RuntimeSettings(_base(), MemoryStore(), store), store


def test_provider_scoped_keys_derived_from_hot_settings():
    from src.runtime_settings import PROVIDER_SCOPED_KEYS

    assert set(PROVIDER_SCOPED_KEYS) == {"raccoon", "codebuddy", "codebuddy_intl"}
    assert set(PROVIDER_SCOPED_KEYS["raccoon"]) == {
        "raccoon_chat_min_interval", "raccoon_max_concurrency", "raccoon_auto_login"}
    # 指纹清洗规则表（issue #327）：两站各一份，互不串味
    assert set(PROVIDER_SCOPED_KEYS["codebuddy"]) == {"codebuddy_sanitize_policy"}
    assert set(PROVIDER_SCOPED_KEYS["codebuddy_intl"]) == {
        "codebuddy_intl_sanitize_policy"}


def test_checkin_global_keys_are_not_provider_scoped():
    from src.runtime_settings import PROVIDER_SCOPED_KEYS

    flat = {key for values in PROVIDER_SCOPED_KEYS.values() for key in values}
    assert "checkin_times" not in flat
    assert "checkin_skip_providers" not in flat


def test_scoped_three_layer_priority_env_global_scoped():
    runtime, store = _scoped_runtime()
    # 1) 只有 env 默认
    assert runtime.get_scoped("raccoon_max_concurrency", "raccoon") == 2
    # 2) 全局覆盖压过 env
    runtime.set("raccoon_max_concurrency", 4)
    assert runtime.get_scoped("raccoon_max_concurrency", "raccoon") == 4
    # 3) 渠道覆盖压过全局
    store.rows = {"raccoon": {"raccoon_max_concurrency": "7"}}
    runtime.reload()
    assert runtime.get_scoped("raccoon_max_concurrency", "raccoon") == 7
    # 属性入口同样走 scoped
    assert runtime.raccoon_max_concurrency == 7
    # 删除渠道覆盖回落全局
    store.rows = {}
    runtime.reload()
    assert runtime.get_scoped("raccoon_max_concurrency", "raccoon") == 4


def test_scoped_floor_clamps_stale_override(monkeypatch):
    from dataclasses import replace

    from src.runtime_settings import PROVIDER_SCOPED_KEYS

    scoped = dict(PROVIDER_SCOPED_KEYS["raccoon"])
    scoped["raccoon_chat_min_interval"] = replace(
        scoped["raccoon_chat_min_interval"], floor=5.0)
    monkeypatch.setitem(PROVIDER_SCOPED_KEYS, "raccoon", scoped)
    runtime, _store = _scoped_runtime({"raccoon": {"raccoon_chat_min_interval": "1.0"}})
    assert runtime.get_scoped("raccoon_chat_min_interval", "raccoon") == 5.0


def test_set_scoped_writes_coerced_value_and_null_deletes():
    runtime, store = _scoped_runtime()
    runtime.set_scoped("raccoon", "raccoon_auto_login", "true", now=100)
    assert store.rows["raccoon"]["raccoon_auto_login"] == "true"
    assert store.set_calls == [("raccoon", "raccoon_auto_login", "true", 100)]
    assert runtime.raccoon_auto_login is True
    # null / 空文本 = 删除该渠道覆盖
    runtime.set_scoped("raccoon", "raccoon_auto_login", None)
    assert store.delete_calls == [("raccoon", "raccoon_auto_login")]
    assert runtime.raccoon_auto_login is False


def test_set_scoped_rejects_unknown_provider_and_key():
    runtime, _store = _scoped_runtime()
    with pytest.raises(InvalidSetting):
        runtime.set_scoped("zen", "raccoon_auto_login", True)
    with pytest.raises(InvalidSetting):
        runtime.set_scoped("raccoon", "default_model", "x")
    with pytest.raises(InvalidSetting):
        runtime.get_scoped("default_model", "raccoon")
    with pytest.raises(InvalidSetting):
        runtime.get_scoped("raccoon_auto_login", "zen")


def test_set_scoped_without_provider_store_is_rejected():
    runtime = RuntimeSettings(_base(), MemoryStore())
    with pytest.raises(InvalidSetting):
        runtime.set_scoped("raccoon", "raccoon_auto_login", True)
    # 没有 provider_store：全回落全局语义，不报错
    assert runtime.get_scoped("raccoon_auto_login", "raccoon") is False


def test_reload_skips_unknown_and_invalid_provider_rows(caplog):
    runtime, _store = _scoped_runtime({
        "raccoon": {
            "raccoon_max_concurrency": "3",
            "unknown_key": "1",
            "raccoon_auto_login": "notabool",
        },
        "zen": {"raccoon_auto_login": "true"},
    })
    assert runtime.get_scoped("raccoon_max_concurrency", "raccoon") == 3
    assert runtime.get_scoped("raccoon_auto_login", "raccoon") is False
    assert any("未知 key" in record.getMessage() for record in caplog.records)
    assert any("notabool" in record.getMessage() for record in caplog.records)


def test_snapshot_provider_fields_and_layer_flags():
    runtime, _store = _scoped_runtime({"raccoon": {"raccoon_max_concurrency": "6"}})
    runtime.set("raccoon_max_concurrency", 4)
    rows = {row["key"]: row for row in runtime.snapshot_provider("raccoon")}
    row = rows["raccoon_max_concurrency"]
    assert row["value"] == 6                # 渠道覆盖
    assert row["global_value"] == 4         # 全局覆盖
    assert row["default"] == 2              # env 基础值
    assert row["global_overridden"] is True
    assert row["scoped_overridden"] is True
    assert row["env_name"] == "RACCOON_MAX_CONCURRENCY"
    assert row["kind"] == "int"
    assert row["minimum"] == 0 and row["maximum"] is None
    assert set(rows) == {"raccoon_chat_min_interval", "raccoon_max_concurrency",
                         "raccoon_auto_login"}
    # 未配置的渠道返回空列表（不抛异常）
    assert runtime.snapshot_provider("zen") == []


def test_snapshot_global_semantics_unaffected_by_provider_scope():
    runtime, _store = _scoped_runtime({"raccoon": {"raccoon_max_concurrency": "9"}})
    row = next(item for item in runtime.snapshot() if item["key"] == "raccoon_max_concurrency")
    # snapshot() 仍是全局语义：渠道覆盖不渗入全局快照
    assert row["value"] == 2 and row["overridden"] is False


# ------------------------------------------------ 指纹清洗策略（issue #327）

def test_sanitize_policy_three_layer_priority_and_isolation():
    """渠道覆盖 > 全局覆盖 > env；两站自定义规则互不串味。"""
    runtime, store = _scoped_runtime()
    # env 默认：空策略（只用内置规则表）
    assert runtime.sanitize_policy("codebuddy").rules == ()
    # 全局覆盖生效
    runtime.set("codebuddy_sanitize_policy",
                '{"rules": [{"from": "GLOBAL-FP", "to": ""}]}')
    assert [rule.source for rule in runtime.sanitize_policy("codebuddy").rules] == [
        "GLOBAL-FP"]
    # 国际站读的是另一个 key：全局国内站覆盖不渗入
    assert runtime.sanitize_policy("codebuddy_intl").rules == ()
    # 渠道覆盖压过全局
    store.rows = {"codebuddy": {
        "codebuddy_sanitize_policy": '{"enabled": false, "rules": [{"from": "SCOPED-FP"}]}'}}
    runtime.reload()
    policy = runtime.sanitize_policy("codebuddy")
    assert policy.enabled is False
    assert [rule.source for rule in policy.rules] == ["SCOPED-FP"]
    # 删掉渠道覆盖回落全局
    store.rows = {}
    runtime.reload()
    assert [rule.source for rule in runtime.sanitize_policy("codebuddy").rules] == [
        "GLOBAL-FP"]


def test_sanitize_policy_rejects_unknown_provider():
    runtime, _store = _scoped_runtime()
    with pytest.raises(InvalidSetting):
        runtime.sanitize_policy("raccoon")


def test_sanitize_policy_survives_invalid_db_row(caplog):
    """手改库写坏一行：读路径记日志并回落空策略，不让坏行拖垮每个请求。"""
    runtime, _store = _scoped_runtime({"codebuddy": {
        "codebuddy_sanitize_policy": "{not json"}})
    assert runtime.sanitize_policy("codebuddy").rules == ()
    assert any("codebuddy_sanitize_policy" in record.getMessage()
               for record in caplog.records)


def test_set_scoped_rejects_invalid_sanitize_policy_before_persisting():
    """写入期校验：坏规则拒在落库前，库与生效值都不变。"""
    runtime, store = _scoped_runtime()
    with pytest.raises(InvalidSetting, match="codebuddy_sanitize_policy 非法"):
        runtime.set_scoped("codebuddy", "codebuddy_sanitize_policy",
                           '{"rules": [{"from": "a", "to": "a"}]}')
    assert store.set_calls == []
    assert runtime.sanitize_policy("codebuddy").rules == ()


def test_set_scoped_normalizes_sanitize_policy_text():
    """落库文本是规范形式（紧凑、省略默认值）：格式差异不会反复覆盖。"""
    runtime, store = _scoped_runtime()
    runtime.set_scoped(
        "codebuddy", "codebuddy_sanitize_policy",
        '{ "rules": [ { "from": "FP" } ] }', now=100)
    assert store.set_calls == [
        ("codebuddy", "codebuddy_sanitize_policy", '{"rules":[{"from":"FP"}]}', 100)]
    assert runtime.sanitize_policy("codebuddy").rules[0].source == "FP"


def test_sanitize_policy_snapshot_exposes_raw_json():
    """渠道页快照下发规范 JSON 文本，前端用 textarea 编辑。"""
    runtime, _store = _scoped_runtime({"codebuddy": {
        "codebuddy_sanitize_policy": '{"enabled":true}'}})
    row = next(item for item in runtime.snapshot_provider("codebuddy")
               if item["key"] == "codebuddy_sanitize_policy")
    assert row["value"] == '{"enabled":true}'
    assert row["kind"] == "str"
    assert row["env_name"] == "CODEBUDDY_SANITIZE_POLICY"


def test_codebuddy_sanitize_enabled_follows_env_default():
    """全局默认开关走 `Settings`（env 注入，非热更项）。"""
    runtime, _store = _scoped_runtime()
    assert runtime.codebuddy_sanitize_enabled is True
    runtime_off = RuntimeSettings(_base(CODEBUDDY_SANITIZE_CHANNEL_MARKERS="false"),
                                  MemoryStore())
    assert runtime_off.codebuddy_sanitize_enabled is False


def test_sanitize_policy_reparses_bad_row_injected_after_reload(caplog):
    """热更路径的兜底：绕过 reload 写入的非法值（多进程 / 手改内存）也要兜住。

    `reload` 已过滤坏行，这里是第二道防线——否则一个坏值会让每个 CodeBuddy
    请求都抛异常，而不是降级成「只用内置规则」。
    """
    runtime, _store = _scoped_runtime()
    runtime._provider_overrides[("codebuddy", "codebuddy_sanitize_policy")] = "{bad"
    assert runtime.sanitize_policy("codebuddy").rules == ()
    assert any("codebuddy_sanitize_policy" in record.getMessage()
               for record in caplog.records)


def test_sanitize_rule_rows_marks_origins_and_ignores_other_providers():
    """渠道页逐行数据：来源标注齐全；不支持清洗策略的渠道返回空数组。"""
    runtime, _store = _scoped_runtime({"codebuddy": {
        "codebuddy_sanitize_policy":
            '{"rules": [{"from": "NEW-FP", "to": ""}]}'}})
    rows = runtime.sanitize_rule_rows("codebuddy")
    origins = {row["from"]: row["origin"] for row in rows}
    assert origins["NEW-FP"] == "custom"
    assert any(origin == "builtin" for origin in origins.values())
    # 小浣熊没有清洗策略：空数组（前端据此不渲染该区块）
    assert runtime.sanitize_rule_rows("raccoon") == []


def test_sanitize_rule_rows_lists_disabled_builtin_rule():
    """被停用的内置规则仍出现在列表里（标 disabled），不是凭空消失。"""
    from src.provider.codebuddy.sanitize import BUILTIN_RULES

    builtin = BUILTIN_RULES[0].source
    runtime, _store = _scoped_runtime({"codebuddy": {
        "codebuddy_sanitize_policy": json.dumps(
            {"rules": [{"from": builtin, "to": None}]}, ensure_ascii=False)}})
    rows = {row["from"]: row for row in runtime.sanitize_rule_rows("codebuddy")}
    assert rows[builtin]["origin"] == "disabled"
    # 停用行没有自定义改写值：`to` 缺省（前端按 origin 渲染「原句透传」）
    assert "to" not in rows[builtin]
