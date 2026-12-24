"""统计端点鉴权与作用域。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from src.auth.session import create_session_token
from src.config import Settings
from src.main import build_app
from tests.helpers.constants import SECRET


def test_stats_endpoints_scope_by_principal(admin_client):
    app, client = admin_client
    app.state.stats_collector.record(username="root", provider="trae", model="m", ok=True)
    app.state.stats_collector.record(username="other", provider="trae", model="m", ok=True)
    app.state.stats_collector.rollup_hourly()
    overview = client.get("/api/stats/overview").json()
    assert overview["requests"] == 2                     # admin 看全局
    scoped = client.get("/api/stats/overview", params={"username": "other"}).json()
    assert scoped["requests"] == 1
    assert client.get("/api/stats/by-provider").json()["providers"][0]["requests"] == 2
    assert client.get("/api/stats/by-model").json()["models"][0]["requests"] == 2
    assert client.get("/api/stats/by-user").json()["users"] == [
        {"username": "other", "requests": 1, "ok_count": 1, "input_tokens": 0,
         "output_tokens": 0, "cached_tokens": None, "cache_creation_tokens": 0,
         "cached_input_tokens": 0,
         "cache_rate_assumed": None, "credit": None,
         "credit_estimated": False, "cost_usd": None, "cost_cny": None,
         "tool_calls": 0, "tool_ok_count": 0,
         "avg_latency_ms": 0, "avg_ttfb_ms": 0,
         "tps": None, "tps_visible": None, "tps_estimated": False,
         "p50_latency_ms": None, "p50_ttfb_ms": None,
         "p90_latency_ms": None, "p90_ttfb_ms": None,
         "p95_latency_ms": None, "p95_ttfb_ms": None,
         "p99_latency_ms": None, "p99_ttfb_ms": None},
        {"username": "root", "requests": 1, "ok_count": 1, "input_tokens": 0,
         "output_tokens": 0, "cached_tokens": None, "cache_creation_tokens": 0,
         "cached_input_tokens": 0,
         "cache_rate_assumed": None, "credit": None,
         "credit_estimated": False, "cost_usd": None, "cost_cny": None,
         "tool_calls": 0, "tool_ok_count": 0,
         "avg_latency_ms": 0, "avg_ttfb_ms": 0,
         "tps": None, "tps_visible": None, "tps_estimated": False,
         "p50_latency_ms": None, "p50_ttfb_ms": None,
         "p90_latency_ms": None, "p90_ttfb_ms": None,
         "p95_latency_ms": None, "p95_ttfb_ms": None,
         "p99_latency_ms": None, "p99_ttfb_ms": None},
    ]
    # 凭证分组读全维度小时汇总（`usage_hourly_dim`）：本用例两条记录都没带
    # credential_id（哨兵 ''），故为空
    assert client.get("/api/stats/by-credential").json() == {"credentials": []}
    timeline = client.get("/api/stats/timeline").json()
    assert timeline["points"]
    # 渠道列动态取自数据（本用例只写了 trae），不再固定为两渠道；
    # `__total` 是全渠道合计（均值/比率必须按同一小时的 sum/count 重新相除，
    # 前端不能把各渠道的值相加）
    assert list(timeline["points"][0].keys()) == ["hour", "__total", "trae"]

def test_stats_endpoints_restrict_non_admin(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path))
    app = build_app(settings)
    app.state.stats_collector.record(username="alice", provider="trae", model="m", ok=True)
    app.state.stats_collector.record(username="bob", provider="trae", model="m", ok=True)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("alice", SECRET))
        assert client.get("/api/stats/overview").json()["requests"] == 1
        # 非 admin 指定他人用户名无效，仍只看自己
        assert client.get("/api/stats/overview",
                          params={"username": "bob"}).json()["requests"] == 1

def test_stats_requires_session(admin_client):
    _app, client = admin_client
    client.cookies.clear()
    assert client.get("/api/stats/overview").status_code == 401

def test_stats_endpoints_accept_custom_window(admin_client):
    """自定义窗口：`since` / `until` 透传到查询层（半开区间）。

    用两个相邻整点写两条；`until` 只留前一条，`since` 只留后一条。
    **必须用近期时间**：服务启动时 retention 会抢先跑一轮（`TaskRunner.start`），
    超出保留期的明细会在 lifespan 里被清掉，拿 1970 的 ts 写数据等于自己删自己。
    """
    import time as _time

    app, client = admin_client
    collector = app.state.stats_collector
    base = int(_time.time()) // 3600 * 3600
    collector.record(username="root", provider="trae", model="m", ok=True,
                     now=base - 7200)
    collector.record(username="root", provider="trae", model="m", ok=True, now=base)
    boundary = base - 3600
    assert client.get("/api/stats/overview",
                      params={"until": boundary}).json()["requests"] == 1
    assert client.get("/api/stats/overview",
                      params={"since": boundary}).json()["requests"] == 1
    assert client.get("/api/stats/by-provider",
                      params={"until": boundary}).json()["providers"][0]["requests"] == 1
    assert client.get("/api/stats/timeline",
                      params={"until": boundary}).json()["points"][0]["trae"] == 1
    assert len(client.get("/api/stats/events",
                          params={"until": boundary}).json()["events"]) == 1
    # 逐请求明细带本条速度：本用例未上报输出 → 生成窗口不可测，两列都是 None
    row = client.get("/api/stats/events", params={"until": boundary}).json()["events"][0]
    assert row["tps"] is None and row["tps_visible"] is None
    response = client.get("/api/stats/events",
                          params={"until": boundary, "format": "csv"})
    assert response.status_code == 200
    assert response.headers["x-export-row-count"] == "1"


def test_stats_meta_follows_runtime_retention(admin_client):
    """`/api/stats/meta` 下发**当前生效**的明细保留期：热更后不重启即变。

    界面上的「明细保留 N 天」与清理任务共用这一个配置项，所以这里断言的是
    「同一进程内改运行时覆盖层 → 下一次请求就返回新值」，不落库、不加缓存。
    """
    app, client = admin_client
    default_days = app.state.settings.retention_days
    assert client.get("/api/stats/meta").json() == {"retention_days": default_days}

    app.state.runtime_settings.set("retention_days", 30)
    try:
        assert client.get("/api/stats/meta").json() == {"retention_days": 30}
    finally:
        app.state.runtime_settings.reset("retention_days")
    assert client.get("/api/stats/meta").json() == {"retention_days": default_days}


def test_stats_meta_requires_session(admin_client):
    _app, client = admin_client
    client.cookies.clear()
    assert client.get("/api/stats/meta").status_code == 401
