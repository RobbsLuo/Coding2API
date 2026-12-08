"""模型可用性只读视图 `GET /api/models/availability`。

口径（详见 `src/api/admin_model_availability.py`）：

* operator 门槛（admin / operator 可读，viewer 403，未登录 401）；
* 窗口默认 7 天、钳到 `[1, 30]`，`limit` 钳到 `[1, 200]`——看板端点不该被
  前端缓存里的越界参数打成 400；
* 口径只有一处真源（`stats.query.FAILURE_ERROR_TYPES`）：SQL 按它拼 `IN (?,…)`，
  接口下发的 `error_types` 也从同一个常量取——改常量后聚合与响应同步变化；
* 「上游不认模型」（`upstream_blocked` / `model_not_found` / `model_capability`）
  与「请求被拒」（`invalid_request`）分列。`invalid_request` 单独出现**不计入**
  疑似下线（客户端参数写错也会落这里），只有与上游不认模型的类型同时出现才并入；
* `blocked` 现算：拿当前 `MODEL_BLOCKLIST` 做 glob 匹配，热更后立即反映；
* 聚合走 `idx_usage_ts`（窗口是绝对时刻 `since`）并限行数，超出截断。
"""

from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from src.auth.session import create_session_token
from src.main import build_app
from src.provider.base import ErrKind, Event, EventKind
from src.stats import query as stats_query
from tests.helpers.constants import SECRET

PATH = "/api/models/availability"


def _insert(app, *, provider: str, model: str, error_type: str | None,
            ts: int | None = None, event_id: str | None = None) -> None:
    """直接写一条明细。

    不走 `StatsCollector.record`：本文件只验聚合 SQL / 响应口径，直接造明细
    最直白（走 record 的落库路径由 tests/stats/test_collector.py 与
    `test_upstream_blocked_lands_via_record` 覆盖）。
    """
    stamp = int(time.time()) if ts is None else ts
    with app.state.stats_collector._db.transaction() as conn:
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok, error_type)"
            " VALUES (?,?,?,?,?,?,?)",
            (event_id or f"evt_{provider}_{model}_{stamp}_{error_type}",
             stamp, "root", provider, model, 0, error_type))


def _rows(client, **params) -> dict:
    response = client.get(PATH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------ 鉴权

def test_requires_session(tmp_path):
    app = build_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get(PATH).status_code == 401


def test_viewer_is_forbidden(tmp_path):
    """viewer 能看自己的用量但看不了运维看板（与凭证页同一门槛）。"""
    app = build_app(_settings(tmp_path))
    app.state.user_repo.create("watcher", "hash", role="viewer")
    with TestClient(app) as client:
        client.cookies.set("coding2api_session",
                           create_session_token("watcher", SECRET))
        assert client.get(PATH).status_code == 403


def test_operator_can_read(tmp_path):
    app = build_app(_settings(tmp_path))
    app.state.user_repo.create("ops", "hash", role="operator")
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("ops", SECRET))
        body = _rows(client)
    assert body["rows"] == []


def _settings(tmp_path):
    from src.config import Settings

    return Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                    ADMIN_USERNAMES="root")


# ------------------------------------------------------------ 聚合与过滤

def test_aggregates_by_provider_and_model(admin_client):
    app, client = admin_client
    now = int(time.time())
    for offset in (10, 20, 30):
        _insert(app, provider="trae", model="glm-5.3", error_type="invalid_request",
                ts=now - offset)
    _insert(app, provider="kilo", model="space-bunny", error_type="upstream_blocked",
            ts=now - 5)
    rows = _rows(client)["rows"]
    assert [row["provider"] for row in rows] == ["trae", "kilo"]  # 失败次数降序
    first = rows[0]
    assert first["model"] == "glm-5.3"
    assert first["failures"] == 3
    assert first["last_failed_at"] == now - 10
    assert rows[1]["failures"] == 1


def test_ignores_other_error_types_and_successes(admin_client):
    """其它失败原因（限流 / 凭证失效 / 上游 5xx）与成功请求都不算「模型下线」。"""
    app, client = admin_client
    for error_type in ("rate_limit", "credential_unavailable",
                       "upstream_error", "model_unavailable", None):
        _insert(app, provider="trae", model="glm-5.3", error_type=error_type)
    with app.state.stats_collector._db.transaction() as conn:
        conn.execute(
            "INSERT INTO usage_events (id, ts, username, provider, model, ok)"
            " VALUES (?,?,?,?,?,?)",
            ("evt_ok", int(time.time()), "root", "trae", "glm-5.3", 1))
    assert _rows(client)["rows"] == []


def test_upstream_blocked_lands_via_record(admin_client):
    """provider 上报的 `upstream_blocked` 走 `record()` 落库后能被可用性视图统计。

    回归 COD-103：`upstream_blocked` 曾在模型级失败口径里、却不在
    `CONTROLLED_ERROR_TYPES` 白名单，`record()` 把它静默置 NULL，于是明细
    `error_type` 为空、疑似下线视图永远收不到——只有绕开 record 直写库的
    测试能命中。现在必须走真实写入路径。
    """
    app, client = admin_client
    app.state.stats_collector.record(
        username="root", provider="trae", model="glm-5.3", ok=False,
        error_type="upstream_blocked")
    stored = app.state.stats_collector._db.connect().execute(
        "SELECT error_type FROM usage_events").fetchone()["error_type"]
    assert stored == "upstream_blocked"
    rows = _rows(client)["rows"]
    assert len(rows) == 1
    assert rows[0]["class"] == "upstream_model"
    assert rows[0]["failures"] == 1


def test_model_not_found_counts_as_model_level_failure(admin_client):
    """「上游无此模型」（`model_not_found`）计入模型级失败。

    2026-10-26 起该类从 `invalid_request` 里独立出来（此前被读成「客户端
    参数写错了」），但**仍属**模型级失败，必须继续进可用性视图。
    """
    app, client = admin_client
    _insert(app, provider="officeace", model="deepseek-v4.1-flash-1017",
            error_type="model_not_found")
    rows = _rows(client)["rows"]
    assert len(rows) == 1
    assert rows[0]["provider"] == "officeace"
    assert rows[0]["failures"] == 1


def test_window_excludes_old_failures(admin_client):
    app, client = admin_client
    now = int(time.time())
    _insert(app, provider="trae", model="recent", error_type="invalid_request",
            ts=now - 3600)
    _insert(app, provider="trae", model="ancient", error_type="invalid_request",
            ts=now - 40 * 86400)
    assert [row["model"] for row in _rows(client)["rows"]] == ["recent"]
    # 放宽到 30 天也看不到 40 天前的那条（上限就是 30 天）
    assert [row["model"] for row in _rows(client, days=30)["rows"]] == ["recent"]


def test_days_is_clamped(admin_client):
    _app, client = admin_client
    assert _rows(client, days=0)["window_days"] == 1
    assert _rows(client, days=-5)["window_days"] == 1
    assert _rows(client, days=7)["window_days"] == 7
    assert _rows(client, days=999)["window_days"] == 30


def test_since_is_absolute_and_matches_window(admin_client):
    _app, client = admin_client
    before = int(time.time())
    body = _rows(client, days=3)
    after = int(time.time())
    assert before - 3 * 86400 <= body["since"] <= after - 3 * 86400


def test_limit_truncates_and_flags(admin_client):
    app, client = admin_client
    now = int(time.time())
    for index in range(5):
        _insert(app, provider="trae", model=f"m{index}", error_type="invalid_request",
                ts=now - index, event_id=f"evt_{index}")
    body = _rows(client, limit=3)
    assert len(body["rows"]) == 3
    assert body["truncated"] is True
    # 失败次数相同 → 按 (provider, model) 升序，截断结果稳定
    assert [row["model"] for row in body["rows"]] == ["m0", "m1", "m2"]
    full = _rows(client, limit=5)
    assert full["truncated"] is False
    assert len(full["rows"]) == 5


def test_limit_is_clamped(admin_client):
    _app, client = admin_client
    assert _rows(client, limit=0)["rows"] == []
    assert _rows(client, limit=-1)["rows"] == []
    # 上限 200：多写一条即触发截断（证明 limit 被钳到 200 而不是 9999）
    app, client = admin_client
    now = int(time.time())
    for index in range(201):
        _insert(app, provider="trae", model=f"m{index:03d}",
                error_type="invalid_request", ts=now, event_id=f"evt_{index}")
    body = _rows(client, limit=9999)
    assert len(body["rows"]) == 200 and body["truncated"] is True


# ------------------------------------------------------------- blocked 现算

def test_blocked_reflects_current_blocklist(admin_client):
    app, client = admin_client
    _insert(app, provider="trae", model="glm-5.3", error_type="invalid_request")
    _insert(app, provider="kilo", model="space-bunny", error_type="invalid_request")
    rows = {row["model"]: row for row in _rows(client)["rows"]}
    assert rows["glm-5.3"]["blocked"] is False

    app.state.runtime_settings.set("model_blocklist", "glm-*")
    rows = {row["model"]: row for row in _rows(client)["rows"]}
    assert rows["glm-5.3"]["blocked"] is True
    assert rows["space-bunny"]["blocked"] is False


def test_blocked_matches_normalized_key_and_display_name(admin_client):
    """记录里的模型名可能是展示名（`Kimi K3`）：与黑名单同口径归一再比。"""
    app, client = admin_client
    _insert(app, provider="trae", model="Kimi K3", error_type="invalid_request")
    app.state.runtime_settings.set("model_blocklist", "kimi-k3")
    row = _rows(client)["rows"][0]
    assert row["blocked"] is True


def test_error_types_and_aggregation_share_one_constant(admin_client, monkeypatch):
    """改 `FAILURE_ERROR_TYPES` 一处：聚合 SQL 与响应 `error_types` 同步变化。

    这是「唯一真源」的回归测试——SQL 若再写一份字面量列表，往常量里加一类
    错误后聚合不会变，这条用例立刻红。
    """
    app, client = admin_client
    _insert(app, provider="trae", model="glm-5.3", error_type="brand_new")
    assert _rows(client)["rows"] == []       # 不在口径内 → 不聚合

    monkeypatch.setattr(stats_query, "FAILURE_ERROR_TYPES",
                        stats_query.FAILURE_ERROR_TYPES + ("brand_new",))
    body = _rows(client)
    assert body["error_types"] == list(stats_query.FAILURE_ERROR_TYPES)
    assert [(row["model"], row["failures"]) for row in body["rows"]] == [("glm-5.3", 1)]
    # 未知类型保守归「请求被拒」，不推进疑似下线
    assert body["rows"][0]["class"] == "request_rejected"
    assert body["rows"][0]["suspected"] is False


def test_error_groups_split_upstream_and_rejected(admin_client):
    """响应把「上游不认模型」与「请求被拒」分两列返回（口径 + 计数）。"""
    app, client = admin_client
    _insert(app, provider="trae", model="gone", error_type="model_not_found")
    _insert(app, provider="trae", model="typo", error_type="invalid_request")
    body = _rows(client)
    assert body["error_groups"] == [
        {"class": "upstream_model",
         "error_types": ["upstream_blocked", "model_not_found", "model_capability"],
         "failures": 1},
        {"class": "request_rejected", "error_types": ["invalid_request"],
         "failures": 1},
    ]
    rows = {row["model"]: row for row in body["rows"]}
    assert rows["gone"]["class"] == "upstream_model"
    assert rows["gone"]["suspected"] is True
    assert (rows["gone"]["upstream_failures"], rows["gone"]["rejected_failures"]) == (1, 0)
    assert rows["typo"]["class"] == "request_rejected"
    assert rows["typo"]["suspected"] is False
    assert (rows["typo"]["upstream_failures"], rows["typo"]["rejected_failures"]) == (0, 1)


def test_suspected_index_keeps_worst_row_and_skips_rejected():
    """`suspected_index`：只收上游不认模型的行，同一候选键取失败最多的一条。"""
    from src.api.admin_model_availability import suspected_index

    def row(provider: str, model: str, failures: int, cls: str) -> dict:
        return {"provider": provider, "model": model, "failures": failures,
                "last_failed_at": 7, "blocked": False, "class": cls,
                "keys": ["glm-5.3"]}

    index = suspected_index([
        row("kilo", "glm-5.3", 2, "upstream_model"),
        row("trae", "glm-5.3", 5, "upstream_model"),    # 更多失败 → 顶掉
        row("zen", "glm-5.3", 3, "upstream_model"),     # 更少 → 保留（比较分支）
        row("typo", "glm-5.3", 99, "request_rejected"),  # 请求被拒 → 整行跳过
    ])
    assert list(index) == ["glm-5.3"]
    assert index["glm-5.3"]["provider"] == "trae"
    assert index["glm-5.3"]["failures"] == 5


def test_invalid_request_alone_does_not_mark_model_suspected(admin_client):
    """只有 `invalid_request` 的模型不算疑似下线（参数写错能刷出来的假信号）。"""
    app, client = admin_client
    for offset in (10, 20):
        _insert(app, provider="trae", model="glm-5.3", error_type="invalid_request",
                ts=int(time.time()) - offset)
    row = _rows(client)["rows"][0]
    assert row["failures"] == 2
    assert row["error_types"] == ["invalid_request"]
    assert row["type_failures"] == {"invalid_request": 2}
    assert row["suspected"] is False
    assert (row["upstream_failures"], row["rejected_failures"]) == (0, 2)


def test_invalid_request_counts_when_model_not_found_present(admin_client):
    """同组叠加 `model_not_found` 后，`invalid_request` 一并计入疑似下线。"""
    app, client = admin_client
    now = int(time.time())
    _insert(app, provider="trae", model="glm-5.3", error_type="model_not_found",
            ts=now - 5)
    for offset in (10, 20):
        _insert(app, provider="trae", model="glm-5.3", error_type="invalid_request",
                ts=now - offset)
    row = _rows(client)["rows"][0]
    assert row["class"] == "upstream_model"
    assert row["suspected"] is True
    assert row["error_types"] == ["model_not_found", "invalid_request"]
    assert (row["upstream_failures"], row["rejected_failures"]) == (3, 0)


# ------------------------------------------------------- 探活结论与人工接管

PROBES = "/api/models/probes"


def _block(app, *, provider: str, model: str, until: int | None = None,
           reason: str = "blocked") -> str:
    """给某渠道加一个凭证并写一条模型级冷却行，返回凭证 id。"""
    credentials = app.state.services.credentials
    credential_id = credentials.add(provider=provider,
                                    credential_data={"bearer_token": "t"})
    with app.state.services.credentials._db.transaction() as conn:
        conn.execute(
            "INSERT INTO credential_model_cooldowns "
            "(credential_id, model, cooling_until, hits, reason) VALUES (?,?,?,?,?)",
            (credential_id, model,
             until if until is not None else int(time.time()) + 3600, 2, reason))
    return credential_id


def _operator_client(tmp_path, role: str = "operator"):
    from src.config import Settings

    app = build_app(Settings(_env_file=None, APP_SECRET=SECRET,
                             DATA_DIR=str(tmp_path), ADMIN_USERNAMES="root"))
    app.state.user_repo.create("ops", "hash", role=role)
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("ops", SECRET))
    return app, client


def test_probes_requires_session(tmp_path):
    app = build_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get(PROBES).status_code == 401
        assert client.post(f"{PROBES}/probe", json={}).status_code == 401


def test_probes_viewer_is_forbidden(tmp_path):
    app = build_app(_settings(tmp_path))
    app.state.user_repo.create("watcher", "hash", role="viewer")
    with TestClient(app) as client:
        client.cookies.set("coding2api_session",
                           create_session_token("watcher", SECRET))
        assert client.get(PROBES).status_code == 403
        assert client.post(f"{PROBES}/probe",
                           json={"provider": "trae", "model": "m"}).status_code == 403


def test_probes_lists_blocked_rows(tmp_path):
    """仍被负缓存的 (渠道, 模型) 出现在列表里，带号数与最晚解除时刻。"""
    app, client = _operator_client(tmp_path)
    with client:
        _block(app, provider="trae", model="glm-5.3")
        body = client.get(PROBES).json()
    assert len(body["rows"]) == 1
    row = body["rows"][0]
    assert (row["provider"], row["model"]) == ("trae", "glm-5.3")
    assert row["credentials"] == 1
    assert row["state"] == ""          # 从未探过：没有结论，不是「健康」
    assert row["manual"] == ""


def test_probes_aggregates_credentials_and_ignores_other_reasons(tmp_path):
    """同模型多号合并成一行；`reason='model'`（限流）不进这张表。"""
    app, client = _operator_client(tmp_path)
    with client:
        _block(app, provider="trae", model="glm-5.3")
        _block(app, provider="trae", model="glm-5.3")
        _block(app, provider="trae", model="limited", reason="model")
        rows = client.get(PROBES).json()["rows"]
    assert [row["model"] for row in rows] == ["glm-5.3"]
    assert rows[0]["credentials"] == 2


def test_probes_ignores_expired_rows(tmp_path):
    """已过期的负缓存不在列表里（调度侧本来就会重试）。"""
    app, client = _operator_client(tmp_path)
    with client:
        _block(app, provider="trae", model="glm-5.3", until=1)
        assert client.get(PROBES).json()["rows"] == []


def test_probes_shows_manual_row_without_blocked(tmp_path):
    """人工接管但负缓存已清：那一行仍要露出，否则无法交还自动探活。"""
    app, client = _operator_client(tmp_path)
    with client:
        app.state.services.model_probes.set_manual(
            provider="trae", model="glm-5.3", manual="manual")
        rows = client.get(PROBES).json()["rows"]
    assert len(rows) == 1
    assert rows[0]["credentials"] == 0
    assert rows[0]["manual"] == "manual"


def test_probes_hides_blacklisted_models(tmp_path):
    """命中黑名单的行整条不返回：黑名单是「主动弃用」，不该再去救它。"""
    app, client = _operator_client(tmp_path)
    with client:
        app.state.runtime_settings.set("model_blocklist", "glm-*")
        _block(app, provider="trae", model="glm-5.3")
        _block(app, provider="trae", model="kimi-k3")
        rows = client.get(PROBES).json()["rows"]
    assert [row["model"] for row in rows] == ["kimi-k3"]


def test_probes_hides_blacklisted_manual_row(tmp_path):
    """只留人工标记、没有负缓存的黑名单行同样滤掉。"""
    app, client = _operator_client(tmp_path)
    with client:
        app.state.runtime_settings.set("model_blocklist", "glm-5.3")
        app.state.services.model_probes.set_manual(
            provider="trae", model="glm-5.3", manual="manual")
        app.state.services.model_probes.set_manual(
            provider="trae", model="kimi-k3", manual="manual")
        rows = client.get(PROBES).json()["rows"]
    assert [row["model"] for row in rows] == ["kimi-k3"]


def test_probes_sorted_failed_first_then_until(tmp_path):
    """排序：failed 结论优先，其后按最晚解除时刻降序（最该处理的排最前）。"""
    app, client = _operator_client(tmp_path)
    with client:
        _block(app, provider="trae", model="a")
        _block(app, provider="trae", model="b")
        probes = app.state.services.model_probes
        probes.record(provider="trae", model="b", state="failed", error="no model")
        rows = client.get(PROBES).json()["rows"]
    assert [row["model"] for row in rows] == ["b", "a"]
    assert rows[0]["state"] == "failed"


def test_probe_now_requires_target_fields(tmp_path):
    app, client = _operator_client(tmp_path)
    with client:
        response = client.post(f"{PROBES}/probe", json={"provider": "trae"})
    assert response.status_code == 400


def test_probe_now_clears_blocked_on_success(tmp_path):
    """立即探活成功 → 负缓存清空 + 审计留痕（恢复入口）。"""
    from src.provider.base import Event, EventKind

    class Provider:
        id = "trae"

        async def stream_chat(self, data, payload, model):
            yield Event(EventKind.CONTENT, content="pong")

    app, client = _operator_client(tmp_path)
    with client:
        # 探活任务在 lifespan 里装配，必须先进入上下文才能替换 provider。
        app.state.model_probe_task._providers["trae"] = Provider()
        _block(app, provider="trae", model="glm-5.3")
        body = client.post(f"{PROBES}/probe",
                           json={"provider": "trae", "model": "glm-5.3"}).json()
        rows = client.get(PROBES).json()["rows"]
    assert body == {"provider": "trae", "model": "glm-5.3",
                    "state": "ok", "error": ""}
    # 负缓存已清（`credentials`/`until` 归零），但结论行保留：页面要能显示
    # 「探过、已恢复」，而不是整行凭空消失。
    assert len(rows) == 1
    assert rows[0]["credentials"] == 0
    assert rows[0]["until"] == 0
    assert rows[0]["state"] == "ok"
    actions = [item["action"] for item in
               app.state.services.audit.query(limit=10)]
    assert "model.probe" in actions


def test_probe_now_records_failure_without_clearing(tmp_path):
    """探活失败（额度类）→ inconclusive，负缓存保留，页面能看到原因。"""
    from src.provider.base import ErrKind, Event, EventKind

    class Provider:
        id = "trae"

        async def stream_chat(self, data, payload, model):
            yield Event(EventKind.ERROR, error_message="rate limited",
                        error_kind=ErrKind.SOFT)

    app, client = _operator_client(tmp_path)
    with client:
        app.state.model_probe_task._providers["trae"] = Provider()
        _block(app, provider="trae", model="glm-5.3")
        body = client.post(f"{PROBES}/probe",
                           json={"provider": "trae", "model": "glm-5.3"}).json()
    assert body["state"] == "inconclusive"
    # 落库只留受控分类文案：该 Event 无 error_code，统一归到 "upstream error"；
    # 上游 error_message 原文只进服务端日志，不回显管理台。
    assert body["error"] == "upstream error"
    assert "rate limited" not in body["error"]
    assert len(app.state.services.credentials.blocked_cooldowns()) == 1


def test_manual_takeover_toggles(tmp_path):
    """人工接管 on/off：写标记 + 审计；off 后交还自动探活。"""
    app, client = _operator_client(tmp_path)
    with client:
        first = client.post(f"{PROBES}/manual",
                            json={"provider": "trae", "model": "glm-5.3",
                                  "manual": "on"}).json()
        assert first == {"provider": "trae", "model": "glm-5.3", "manual": True}
        assert app.state.services.model_probes.manual_marked() == {("trae", "glm-5.3")}
        second = client.post(f"{PROBES}/manual",
                             json={"provider": "trae", "model": "glm-5.3",
                                   "manual": "off"}).json()
    assert second["manual"] is False
    assert app.state.services.model_probes.manual_marked() == set()
    actions = [item["action"] for item in app.state.services.audit.query(limit=10)]
    assert actions.count("model.probe_manual") == 2


def test_manual_takeover_rejects_bad_value(tmp_path):
    app, client = _operator_client(tmp_path)
    with client:
        response = client.post(f"{PROBES}/manual",
                               json={"provider": "trae", "model": "m",
                                     "manual": "yes"})
    assert response.status_code == 400


def test_manual_takeover_requires_target(tmp_path):
    app, client = _operator_client(tmp_path)
    with client:
        response = client.post(f"{PROBES}/manual", json={"manual": "on"})
    assert response.status_code == 400


# ------------------------------------------------- 模型表降级（issue #56）

def test_probes_expose_degraded_model_list(admin_client):
    """静态兜底的渠道在探活面板透出原因与连续失败次数。

    provider 内部把动态拉取失败转成静态表是「正常返回」，不在这里露出来，
    用户只会看到「模型少了几个」却查不到原因。
    """
    app, client = admin_client
    services = app.state.services
    services.model_list_degraded["trae"] = True
    services.model_list_degraded["kilo"] = False
    services.model_list_failures["trae"] = 4
    services.model_list_failure_reason["trae"] = "response body exceeds 8388608 bytes"

    response = client.get("/api/models/probes")
    assert response.status_code == 200, response.text
    assert response.json()["degraded"] == [{
        "provider": "trae",
        "reason": "response body exceeds 8388608 bytes",
        "failures": 4,
    }]


def test_probes_degraded_is_empty_without_static_fallback(admin_client):
    """没有降级的渠道不出行（而不是出一串 `degraded=false`）。"""
    _app, client = admin_client
    response = client.get("/api/models/probes")
    assert response.status_code == 200, response.text
    assert response.json()["degraded"] == []


# ---------------------------------------------- 按账号单测一个模型（COD-112）

ACCOUNT_PROBE = "/api/models/availability/probe"


class _ProbeProvider:
    """`stream_chat` 替身：按脚本回事件 / 抛异常，并记录调用。"""

    id = "trae"

    def __init__(self, script=None, error=None):
        self.script = script
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    async def stream_chat(self, data, payload, model):
        self.calls.append((model, payload))
        if self.error is not None:
            raise self.error
        for event in (self.script or []):
            yield event


def _account_app(tmp_path, *, provider=None, catalog=None):
    """带一条凭证的 app + operator client（探活执行器替换成脚本替身）。"""
    from src.config import Settings
    from src.tasks.account_probe import AccountModelProbe

    app = build_app(Settings(_env_file=None, APP_SECRET=SECRET,
                             DATA_DIR=str(tmp_path), ADMIN_USERNAMES="root"))
    app.state.user_repo.create("ops", "hash", role="operator")
    credential_id = app.state.services.credentials.add(
        provider="trae", credential_data={"bearer_token": "t"})
    fake = provider or _ProbeProvider(script=[Event(EventKind.CONTENT, content="pong")])
    app.state.services.registry["trae"] = fake
    app.state.account_model_probe = AccountModelProbe(
        app.state.services.credentials, app.state.services.registry,
        app.state.stats_collector,
        catalog=(lambda pid: catalog) if catalog is not None else None,
        min_interval=0.0 if provider is not None else 30.0)
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("ops", SECRET))
    return app, client, credential_id, fake


def _events(app, model: str) -> list:
    return app.state.stats_collector._db.connect().execute(
        "SELECT username, ok, error_type, credential_id, latency_ms FROM usage_events "
        "WHERE model = ?", (model,)).fetchall()


def test_account_probe_requires_session_and_role(tmp_path):
    app = build_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.post(ACCOUNT_PROBE, json={"credential_id": "c",
                                                "model": "m"}).status_code == 401
    app.state.user_repo.create("watcher", "hash", role="viewer")
    with TestClient(app) as client:
        client.cookies.set("coding2api_session",
                           create_session_token("watcher", SECRET))
        response = client.post(ACCOUNT_PROBE,
                               json={"credential_id": "c", "model": "m"})
        assert response.status_code == 403


def test_account_probe_ok_writes_probe_event(tmp_path):
    """成功：回 200 + 五字段，落一行探测标记用户名的明细（error_type 空）。"""
    from src.stats.query import PROBE_USERNAME

    app, client, credential_id, fake = _account_app(tmp_path)
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "glm-5.3"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["error_type"] == ""
    assert body["upstream_status"] is None
    assert body["latency_ms"] >= 0
    assert set(body) == {"ok", "error_type", "latency_ms", "upstream_status", "message"}
    # 单轮、非流式、小 max_tokens
    model, payload = fake.calls[0]
    assert model == "glm-5.3"
    assert payload["stream"] is False
    assert payload["max_tokens"] == 16
    assert len(payload["messages"]) == 1
    rows = _events(app, "glm-5.3")
    assert len(rows) == 1
    assert rows[0]["username"] == PROBE_USERNAME
    assert rows[0]["ok"] == 1
    assert rows[0]["error_type"] is None
    assert rows[0]["credential_id"] == credential_id


def test_account_probe_blocked_upstream_maps_error_type(tmp_path):
    """上游明确「无此模型」（11102）→ ok=false + `model_not_found`，聚合同口径。"""
    from src.provider.base import UpstreamHTTPError

    class Blocked(UpstreamHTTPError):
        classify_status = staticmethod(lambda status, body: ErrKind.BLOCKED)

    app, client, credential_id, _ = _account_app(
        tmp_path, provider=_ProbeProvider(error=Blocked(403, b"11102 no such model")))
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "glm-5.3"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["error_type"] == "model_not_found"
    assert body["message"]
    rows = _events(app, "glm-5.3")
    assert rows[0]["error_type"] == "model_not_found"
    # 与失败聚合同口径：探测行出现在可用性视图里（system 行不参与按人统计）
    listed = _rows(client)["rows"]
    assert any(row["model"] == "glm-5.3" for row in listed)


def test_account_probe_resolves_catalog_alias(tmp_path):
    """按目录 id（`z-ai/glm-5.3`）传模型 → 解析成上游 id（`glm-5.3`）再出网。

    前端传的是目录 id，直接拿它当上游模型名会 404——这是本端点的主路径。
    """
    app, client, credential_id, fake = _account_app(
        tmp_path, catalog={"glm-5.3": {"id": "glm-5.3"}})
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id,
                                 "model": "z-ai/glm-5.3"})
    assert response.status_code == 200, response.text
    assert fake.calls[0][0] == "glm-5.3"
    # 落库用解析后的上游 id（与生产失败聚合同口径）
    assert _events(app, "glm-5.3")[0]["ok"] == 1


def test_account_probe_ambiguous_alias_is_404(tmp_path):
    """同一候选键在目录里指向两个不同 id → 404，不猜、不出网。"""
    class Two:
        def __init__(self, model_id):
            self.id = model_id

    app, client, credential_id, fake = _account_app(
        tmp_path, catalog={"glm-5.3": Two("glm-5.3"),
                           "glm-5-3": Two("glm-5-3-pro")})
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "glm-5.3"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert fake.calls == []


def test_account_probe_timeout_is_not_500(tmp_path):
    """上游无响应 → 20s 内（这里把超时调小）回 ok=false + `upstream_timeout`。"""
    from src.tasks.account_probe import AccountModelProbe

    async def slow(data, payload, model):
        await asyncio.sleep(5)
        yield Event(EventKind.CONTENT, content="late")

    app, client, credential_id, _ = _account_app(tmp_path)
    app.state.account_model_probe = AccountModelProbe(
        app.state.services.credentials, app.state.services.registry,
        app.state.stats_collector, timeout=0.01, min_interval=0.0)
    app.state.services.registry["trae"] = type(
        "Slow", (), {"id": "trae", "stream_chat": staticmethod(slow)})()
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "glm-5.3"})
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is False
    assert response.json()["error_type"] == "upstream_timeout"
    assert _events(app, "glm-5.3")[0]["error_type"] == "upstream_timeout"


def test_account_probe_unknown_credential_and_model(tmp_path):
    """未知凭证 → 400；模型不在目录 → 404（结构化错误码，不是 500）。"""
    app, client, credential_id, fake = _account_app(tmp_path, catalog={"other": 1})
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": "cred-missing", "model": "glm-5.3"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "nope"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert fake.calls == []  # 不在目录时不出网
    # 缺字段 → 400
    assert client.post(ACCOUNT_PROBE, json={"model": "m"}).status_code == 400


def test_account_probe_decrypt_failure_is_400(tmp_path):
    """密文解不开（APP_SECRET 换过）→ 400 而不是 500。"""
    from src.db.crypto import CredentialDecryptError

    app, client, credential_id, _ = _account_app(tmp_path)

    def boom(_credential_id):
        raise CredentialDecryptError("bad")

    app.state.services.credentials.credential_data = boom
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "glm-5.3"})
    assert response.status_code == 400
    assert "APP_SECRET" in response.json()["error"]["message"]


def test_account_probe_throttled_within_30s(tmp_path):
    """同一 (凭证, 模型) 30s 内第二次请求回 429 且不再出网。"""
    app, client, credential_id, fake = _account_app(tmp_path)
    payload = {"credential_id": credential_id, "model": "glm-5.3"}
    assert client.post(ACCOUNT_PROBE, json=payload).status_code == 200
    second = client.post(ACCOUNT_PROBE, json=payload)
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "rate_limited"
    # 节流文案说明是「刚测过」，不复用登录限流的爆破文案
    message = second.json()["error"]["message"]
    assert "30" in message
    assert "login" not in message
    assert len(fake.calls) == 1


def test_account_probe_stream_error_event_and_silent_stream(tmp_path):
    """流内 error 事件 → 受控标识；静默空流 → `upstream_protocol`（不算成功）。"""
    app, client, credential_id, _ = _account_app(
        tmp_path, provider=_ProbeProvider(script=[
            Event(EventKind.ERROR, error_code="11158", error_message="secret detail")]))
    body = client.post(ACCOUNT_PROBE,
                       json={"credential_id": credential_id, "model": "m1"}).json()
    assert body["ok"] is False
    assert body["message"] == "upstream code 11158"
    assert "secret detail" not in body["message"]
    app, client, credential_id, _ = _account_app(
        tmp_path / "silent", provider=_ProbeProvider(script=[]))
    body = client.post(ACCOUNT_PROBE,
                       json={"credential_id": credential_id, "model": "m2"}).json()
    assert body["ok"] is False
    assert body["error_type"] == "upstream_protocol"


def test_account_probe_generic_exception_and_unknown_provider(tmp_path):
    """未归类异常 → 结果行而非 500；渠道未注册 → 400。"""
    app, client, credential_id, _ = _account_app(
        tmp_path, provider=_ProbeProvider(error=RuntimeError("boom")))
    body = client.post(ACCOUNT_PROBE,
                       json={"credential_id": credential_id, "model": "m"}).json()
    assert body["ok"] is False
    assert body["error_type"] == "unclassified_error"
    app.state.services.registry.clear()
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "m"})
    assert response.status_code == 400


def test_account_probe_audit_and_stats_exclusion(tmp_path):
    """每次探测写一条审计；探测行不进按人统计与月度账单。"""
    app, client, credential_id, _ = _account_app(tmp_path)
    client.post(ACCOUNT_PROBE,
                json={"credential_id": credential_id, "model": "glm-5.3"})
    rows = app.state.services.audit.query(limit=10)
    assert any(row["action"] == "model.probe_account"
               and row["target"] == f"{credential_id}/glm-5.3" for row in rows)
    app.state.stats_collector.rollup_hourly()
    assert app.state.services.stats_query.overview()["requests"] == 0
    assert app.state.services.stats_query.billing(
        start=0, end=int(time.time()) + 60)["totals"]["requests"] == 0
    # 明细里仍然有这一行（失败聚合直接读 usage_events，排障对象就是它）
    assert len(_events(app, "glm-5.3")) == 1
    assert not any(row["model"] == "glm-5.3"
                   for row in app.state.services.stats_query.by_model())


def test_probe_marker_cannot_be_a_real_account(tmp_path):
    """真实账号名叫 `system` 也照常计入统计与账单（标记不会被撞用）。"""
    app, client, credential_id, _ = _account_app(tmp_path)
    app.state.user_repo.create("system", "hash", role="viewer")
    app.state.stats_collector.record(
        username="system", provider="trae", model="glm-5.3", ok=True,
        input_tokens=3, output_tokens=3)
    app.state.stats_collector.rollup_hourly()
    assert app.state.services.stats_query.overview()["requests"] == 1


def test_account_probe_only_usage_events_fall_through(tmp_path):
    """只有 USAGE 事件、没有 CONTENT/FINISH → 不算成功（协议异常）。"""
    app, client, credential_id, _ = _account_app(
        tmp_path, provider=_ProbeProvider(script=[Event(EventKind.USAGE, usage=None)]))
    body = client.post(ACCOUNT_PROBE,
                       json={"credential_id": credential_id, "model": "m"}).json()
    assert body["ok"] is False
    assert body["error_type"] == "upstream_protocol"


def test_account_probe_missing_row_and_write_failure(tmp_path):
    """凭证行已被删（解密返回 None）→ 400；统计写失败只告警，不影响结论。"""
    from src.tasks.account_probe import AccountModelProbe

    app, client, credential_id, _ = _account_app(tmp_path)
    app.state.services.credentials.credential_data = lambda _cid: None
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "m"})
    assert response.status_code == 400
    assert "已删除" in response.json()["error"]["message"]

    def boom(**_kwargs):
        raise RuntimeError("disk full")

    app, client, credential_id, _ = _account_app(tmp_path / "write")
    app.state.account_model_probe = AccountModelProbe(
        app.state.services.credentials, app.state.services.registry,
        type("Stats", (), {"record": staticmethod(boom)})(), min_interval=0.0)
    response = client.post(ACCOUNT_PROBE,
                           json={"credential_id": credential_id, "model": "m"})
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_account_probe_without_stats_writer(tmp_path):
    """未装配统计采集器（`stats=None`）时探测照常返回，不抛。"""
    from src.tasks.account_probe import AccountModelProbe

    app, client, credential_id, _ = _account_app(tmp_path)
    app.state.account_model_probe = AccountModelProbe(
        app.state.services.credentials, app.state.services.registry, None,
        min_interval=0.0)
    assert client.post(ACCOUNT_PROBE,
                       json={"credential_id": credential_id,
                             "model": "m"}).status_code == 200
    assert _events(app, "m") == []


def _clock_probe(monkeypatch, min_interval=30.0):
    """可控时钟的探活执行器：只测 `try_acquire` 的内存窗口，不出网。"""
    import types

    from src.tasks import account_probe as module

    probe = module.AccountModelProbe(None, None, min_interval=min_interval)
    clock = [0.0]
    monkeypatch.setattr(module, "time",
                        types.SimpleNamespace(monotonic=lambda: clock[0]))
    return probe, clock


def test_try_acquire_prunes_expired_entries(monkeypatch):
    """写入时淘汰过期项：历史 (凭证, 模型) 组合不随进程生命周期累积。"""
    probe, clock = _clock_probe(monkeypatch)
    for index in range(500):
        assert probe.try_acquire(f"cred_{index}", "glm-5.3") is True
    assert len(probe._last) == 500
    clock[0] = 100.0  # 全部超过 30s 窗口
    assert probe.try_acquire("cred_new", "glm-5.3") is True
    assert set(probe._last) == {("cred_new", "glm-5.3")}


def test_try_acquire_keeps_unexpired_entries_and_throttles(monkeypatch):
    """未过期项保留；窗口内重入仍拒，窗口过后放行（节流语义不变）。"""
    probe, clock = _clock_probe(monkeypatch)
    assert probe.try_acquire("cred_a", "glm-5.3") is True
    clock[0] = 10.0
    assert probe.try_acquire("cred_b", "glm-5.3") is True
    assert set(probe._last) == {("cred_a", "glm-5.3"), ("cred_b", "glm-5.3")}
    assert probe.try_acquire("cred_a", "glm-5.3") is False
    clock[0] = 30.0  # cred_a 过期、cred_b 仍在窗口内
    assert probe.try_acquire("cred_a", "glm-5.3") is True
    assert set(probe._last) == {("cred_a", "glm-5.3"), ("cred_b", "glm-5.3")}
