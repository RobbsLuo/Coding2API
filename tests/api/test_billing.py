"""月度账单端点：按人 / 按 Key 聚合、CSV / JSONL 导出、权限与参数校验。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.api.admin_billing import month_range
from src.auth.session import create_session_token
from src.compat.openai.request import InvalidRequest
from src.config import Settings
from src.main import build_app
from src.request_context import set_api_key_id
from tests.helpers.constants import SECRET


@pytest.fixture()
def billing_env(admin_client):
    """admin 会话 + 一条 Key + 三条明细（含一个 Key 归属人）。"""
    app, client = admin_client
    key_id = app.state.api_keys.create(username="root", name="ci")["id"]
    # 9 月一条、当月两条：验证月份过滤
    app.state.stats_collector.record(
        username="root", provider="trae", model="m", ok=True,
        input_tokens=10, output_tokens=5, now=1_700_000_000)
    set_api_key_id(key_id)
    try:
        app.state.stats_collector.record(
            username="root", provider="trae", model="m", ok=True,
            input_tokens=100, output_tokens=50, now=1_790_000_000)
        app.state.stats_collector.record(
            username="bob", provider="kilo", model="m", ok=False,
            input_tokens=1, output_tokens=0, now=1_790_000_100)
    finally:
        set_api_key_id(None)
    app.state.stats_collector.rollup_hourly()
    return app, client, key_id


def _month_of(epoch: int) -> str:
    import time

    return time.strftime("%Y-%m", time.localtime(epoch))


def test_month_range_starts_local_month():
    start, end = month_range("2026-10")
    import time

    assert time.localtime(start).tm_mday == 1
    assert time.localtime(start).tm_hour == 0
    assert time.localtime(end).tm_mon == 11


@pytest.mark.parametrize("bad", ["2026-1", "2026-13", "2026-00", "abc",
                                 "20-10", "2026/10", "2026-10-01", "20a6-10"])
def test_month_range_rejects_bad_input(bad):
    with pytest.raises(InvalidRequest):
        month_range(bad)


def test_month_range_rejects_out_of_epoch_year():
    with pytest.raises(InvalidRequest):
        month_range("0000-01")


def test_billing_defaults_to_current_month_and_sums(billing_env):
    app, client, key_id = billing_env
    month = _month_of(1_790_000_000)
    body = client.get("/api/billing", params={"month": month}).json()
    assert body["month"] == month
    assert body["totals"]["requests"] == 2
    assert body["totals"]["input_tokens"] == 101
    assert body["totals"]["success_rate"] == 0.5
    users = {row["username"]: row for row in body["users"]}
    assert users["root"]["requests"] == 1
    assert users["bob"]["requests"] == 1
    # 9 月那条不在 10 月账单里
    assert body["totals"]["requests"] == 2

    keys = {row["api_key_id"]: row for row in body["keys"]}
    assert key_id in keys
    assert keys[key_id]["username"] == "root"
    assert keys[key_id]["key_name"] == "ci"


def test_billing_without_month_uses_current(billing_env):
    _app, client, _key = billing_env
    body = client.get("/api/billing").json()
    import time

    assert body["month"] == time.strftime("%Y-%m", time.localtime())


def test_billing_csv_escapes_formula_injection_in_username(billing_env):
    """用户名允许 `=` 开头（只禁了 `:` 与换行）：CSV 必须加前导单引号。

    否则 `=cmd|'/c calc'!A0` 这类用户名在 Excel / WPS 里会被当公式执行。
    数值列不受影响（`-` 开头的负数仍是可计算数字）。
    """
    app, client, _key = billing_env
    app.state.stats_collector.record(
        username="=1+1", provider="trae", model="m", ok=True,
        input_tokens=1, output_tokens=0, now=1_790_000_200)
    app.state.stats_collector.rollup_hourly()
    month = _month_of(1_790_000_000)
    text = client.get("/api/billing",
                      params={"month": month, "format": "csv"}).text
    assert "'=1+1" in text
    assert ",=1+1" not in text
    # 数值列保持原生渲染（不加引号），None 渲染为空单元格
    header, *rows = [line for line in text.splitlines() if line]
    columns = header.lstrip("\ufeff").split(",")
    row = next(line for line in rows if "'=1+1" in line).split(",")
    record = dict(zip(columns, row, strict=True))
    assert record["requests"] == "1"
    assert record["input_tokens"] == "1"
    assert record["cached_tokens"] == ""


def test_billing_includes_model_dimension_same_period(billing_env):
    """模型维度用同一账期 / 同一口径：各维度金额合计与整体一致。"""
    _app, client, _key = billing_env
    month = _month_of(1_790_000_000)
    body = client.get("/api/billing", params={"month": month}).json()
    models = {row["model"]: row for row in body["models"]}
    assert list(models) == ["m"]
    assert models["m"]["requests"] == body["totals"]["requests"] == 2
    assert models["m"]["input_tokens"] == body["totals"]["input_tokens"]
    # 跨维度恒等式：按人 / 按模型的请求数与金额合计必须相同
    assert (sum(row["requests"] for row in body["users"])
            == sum(row["requests"] for row in body["models"]))


def test_billing_groups_blank_model_as_unknown(billing_env):
    """无模型（选号阶段就失败）归入单行 unknown，不能被丢掉。"""
    app, client, _key = billing_env
    app.state.stats_collector.record(
        username="root", provider="trae", model="", ok=False,
        error_type="no_healthy_credential", now=1_790_000_300)
    app.state.stats_collector.rollup_hourly()
    month = _month_of(1_790_000_000)
    body = client.get("/api/billing", params={"month": month}).json()
    models = {row["model"]: row for row in body["models"]}
    assert models["unknown"]["requests"] == 1
    assert sum(row["requests"] for row in body["models"]) == body["totals"]["requests"] == 3


def test_report_rows_falls_back_to_key_id_slice():
    """Key 行没有昵称时用 ID 前 12 位；两者都没有时留空（不编造占位）。"""
    from src.api.admin_billing import _report_rows

    rows = _report_rows({
        "users": [{"username": "root"}],
        "keys": [{"api_key_id": "key_123456789abc", "key_name": ""},
                 {"api_key_id": "", "key_name": None}],
        "models": [{"model": "m"}],
    })
    assert [row["dimension"] for row in rows] == ["user", "key", "key", "model"]
    assert rows[1]["key"] == "key_12345678"
    assert rows[2]["key"] is None


def test_billing_csv_exports_users_and_audits(billing_env):
    app, client, _key = billing_env
    month = _month_of(1_790_000_000)
    response = client.get("/api/billing", params={"month": month, "format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    text = response.text
    assert text.startswith("\ufeff")            # Excel 中文表头不乱码
    assert "dimension,username,key,model,requests" in text
    # 列尾相邻追加「写入缓存」：既有列位不动，紧跟 cached_tokens 之后
    assert "cached_tokens,cache_creation_tokens,credit,cost_cny" in text
    assert "bob" in text
    # 三个维度共用一个文件：user / key / model 各一行（口径同页面）
    lines = [line for line in text.splitlines() if line]
    assert sum(1 for line in lines if line.startswith("user,")) == 2
    assert sum(1 for line in lines if line.startswith("key,")) == 1
    assert sum(1 for line in lines if line.startswith("model,")) == 1
    assert response.headers["X-Export-Row-Count"] == str(len(lines) - 1)
    audit = app.state.audit.query(limit=20)
    assert any("CSV 账单" in row["detail"] for row in audit)


def test_billing_jsonl_exports_same_rows_as_page(billing_env):
    """JSONL 与 CSV / 页面同一批聚合行：一行一个维度行，字段与 CSV 列一致。"""
    app, client, _key = billing_env
    month = _month_of(1_790_000_000)
    response = client.get("/api/billing", params={"month": month, "format": "jsonl"})
    assert response.status_code == 200
    rows = [json.loads(line) for line in response.text.splitlines() if line]
    assert [row["dimension"] for row in rows] == ["user", "user", "key", "model"]
    assert {row["model"] for row in rows if row["dimension"] == "model"} == {"m"}
    # 写入缓存的列与 CSV 表头一一对应（空值照样发字段，列结构固定）
    assert all("cache_creation_tokens" in row for row in rows)
    assert sum(row["requests"] for row in rows if row["dimension"] == "model") == 2
    assert response.headers["X-Export-Row-Count"] == "4"
    audit = app.state.audit.query(limit=20)
    assert any("JSONL 账单" in row["detail"] for row in audit)


def test_billing_rejects_unknown_format(billing_env):
    _app, client, _key = billing_env
    assert client.get("/api/billing", params={"format": "xml"}).status_code == 400


def test_billing_rejects_bad_month(billing_env):
    _app, client, _key = billing_env
    assert client.get("/api/billing", params={"month": "2026-13"}).status_code == 400


def test_billing_requires_operator(tmp_path):
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path))
    app = build_app(settings)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
        assert client.get("/api/billing").status_code == 403
