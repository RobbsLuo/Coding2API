"""`GET /api/logs[/stream]`（E3）：鉴权、关闭即 404、首帧回放 + 实时推送、订阅上限。

SSE 生成器的逐帧行为在这里用替身 `Request` 直接驱动（与 `tests/stats/test_live.py`
同一手法）；端点层只验「谁能读、关闭怎么回、响应头」。

**日志行先过脱敏**：端点没有二次过滤，故这里同时断言敏感行根本进不了缓冲。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from src.api.logs import (
    DEFAULT_LOG_LIMIT,
    EXPORT_HEADERS,
    EXPORT_MAX_ROWS,
    _export_filename,
    _sse_frame,
    _stream_logs,
)
from src.audit.actions import ACTION_LABELS, ACTION_LOGS_EXPORT, ACTIONS
from src.auth.session import create_session_token
from src.config import Settings
from src.main import build_app
from src.stats.live import LiveEventHub
from src.webapp.log_buffer import LogBuffer
from tests.helpers.constants import SECRET


class FakeRequest:
    """最小 `Request` 替身：生成器只调 `is_disconnected`。"""

    def __init__(self, disconnect_after: int) -> None:
        self.calls = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self.calls > self.disconnect_after


def _app(tmp_path, *, buffer_lines: int | None = None, persist_lines: int = 0):
    """建 app；`persist_lines=0` 让端点走**内存环**（这些用例验的是旧口径）。

    持久化路径的用例显式传 `persist_lines>0`，见文件末尾 `LogRepository` 一节——
    两条数据路径的断言不混在一起，避免「到底读了哪一份」说不清。
    """
    extra = {} if buffer_lines is None else {"LOG_BUFFER_LINES": str(buffer_lines)}
    extra["LOG_PERSIST_LINES"] = str(persist_lines)
    settings = Settings(_env_file=None, APP_SECRET=SECRET, DATA_DIR=str(tmp_path),
                        ADMIN_USERNAMES="root", **extra)
    return build_app(settings)


def _admin(client: TestClient) -> None:
    client.cookies.set("coding2api_session", create_session_token("root", SECRET))


# ------------------------------------------------------------------ 非流式


def test_logs_returns_recent_lines(tmp_path):
    app = _app(tmp_path)
    # 启动期自己也会进缓冲（引导/预热/access log）：用唯一文案定位自己的两条
    app.state.log_buffer.append(level="INFO", logger_name="src.x", message="测试第一条")
    app.state.log_buffer.append(level="WARNING", logger_name="src.y", message="测试第二条")
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs", params={"limit": 50})
    assert response.status_code == 200
    body = response.json()
    messages = [line["message"] for line in body["lines"]]
    # 启动期自己也会进缓冲（引导/预热）：只看本用例写入的两条与其次序
    assert [m for m in messages if m.startswith("测试第")] == ["测试第一条", "测试第二条"]
    assert body["capacity"] == 500
    assert body["limit"] == 50


def test_logs_limit_defaults_and_clamped_to_capacity(tmp_path):
    """默认 200 与「上限 = 缓冲容量」都要夹住；limit 下限是 1（不是 0）。"""
    app = _app(tmp_path, buffer_lines=20)
    for index in range(5):
        app.state.log_buffer.append(level="INFO", logger_name="src.x",
                                    message=f"标记{index}")
    with TestClient(app) as client:
        _admin(client)
        default = client.get("/api/logs").json()
        oversized = client.get("/api/logs", params={"limit": 10_000}).json()
        # 热更调小容量：端点上限跟着变（无需重启），limit 下限仍是 1
        app.state.runtime_settings.set("log_buffer_lines", 3)
        shrunk = client.get("/api/logs", params={"limit": 10_000}).json()
        tiny = client.get("/api/logs", params={"limit": 0}).json()
    assert DEFAULT_LOG_LIMIT == 200
    marked = [m for m in (line["message"] for line in default["lines"])
              if m.startswith("标记")]
    assert marked == [f"标记{index}" for index in range(5)]
    assert default["limit"] == 20           # 容量 20 < 默认 200：上限取容量
    assert oversized["limit"] == 20
    assert shrunk["limit"] == 3
    assert tiny["limit"] == 1


def test_logs_streams_buffered_lines_and_new_ones(tmp_path, monkeypatch):
    """端点层接线：回放上限与订阅都交给生成器（真实逐帧断言见下方）。"""
    app = _app(tmp_path)
    captured: dict = {}

    async def fake_stream(request, buffer, subscription, *, limit, heartbeat=15.0):
        captured.update({"limit": limit, "subscribers": buffer.hub.subscriber_count,
                         "buffer": buffer})
        yield ": connected\n\n"
        yield _sse_frame({"seq": 1, "message": "回放"})

    monkeypatch.setattr("src.api.logs._stream_logs", fake_stream)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs/stream", params={"limit": 7})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    frames = [line for line in response.text.splitlines() if line]
    assert frames[0] == ": connected"
    assert json.loads(frames[1].removeprefix("data: "))["message"] == "回放"
    assert captured["limit"] == 7
    assert captured["subscribers"] == 1
    assert captured["buffer"] is app.state.log_buffer


def test_logs_stream_limit_clamped_to_capacity(tmp_path, monkeypatch):
    app = _app(tmp_path, buffer_lines=2)
    captured: dict = {}

    async def fake_stream(request, buffer, subscription, *, limit, heartbeat=15.0):
        captured["limit"] = limit
        yield ": connected\n\n"

    monkeypatch.setattr("src.api.logs._stream_logs", fake_stream)
    with TestClient(app) as client:
        _admin(client)
        client.get("/api/logs/stream", params={"limit": 999})
    assert captured["limit"] == 2


# ------------------------------------------------------------------ 关闭 / 鉴权


def test_logs_disabled_returns_404(tmp_path):
    app = _app(tmp_path, buffer_lines=0)
    with TestClient(app) as client:
        _admin(client)
        assert client.get("/api/logs").status_code == 404
        assert client.get("/api/logs/stream").status_code == 404
        body = client.get("/api/logs").json()
    assert body["error"]["code"] == "not_found"
    # 关闭时 root 上不应挂着缓冲处理器（不产生任何开销）
    import logging

    from src.webapp.log_buffer import LogBufferHandler
    assert not any(isinstance(h, LogBufferHandler)
                   for h in logging.getLogger().handlers)


def test_logs_hot_enable_attaches_handler_without_restart(tmp_path):
    """热更从 0 打开：端点访问时自动挂上 handler（否则页面永远空白）。"""
    import logging

    from src.webapp.log_buffer import LogBufferHandler

    app = _app(tmp_path, buffer_lines=0)
    runtime = app.state.runtime_settings
    with TestClient(app) as client:
        _admin(client)
        runtime.set("log_buffer_lines", 5)
        assert client.get("/api/logs").status_code == 200
        assert any(isinstance(h, LogBufferHandler)
                   for h in logging.getLogger().handlers)
        logging.getLogger("src.hot").info("热更后的日志")
        assert any(line["message"] == "热更后的日志"
                   for line in client.get("/api/logs").json()["lines"])
        runtime.set("log_buffer_lines", 0)


def test_logs_requires_admin_session(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/logs").status_code == 401
        assert client.get("/api/logs/stream").status_code == 401


def test_logs_forbidden_for_non_admin(tmp_path):
    """viewer 能登录但读不到日志（页面上也不该出现入口）。"""
    app = _app(tmp_path)
    with TestClient(app) as client:
        client.cookies.set("coding2api_session", create_session_token("guest", SECRET))
        assert client.get("/api/logs").status_code == 403
        assert client.get("/api/logs/stream").status_code == 403


def test_logs_rejects_when_subscriber_slots_full(tmp_path):
    app = _app(tmp_path)
    buffer = app.state.log_buffer
    buffer.hub = LiveEventHub(max_subscribers=0)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs/stream")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "10"
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert buffer.hub.subscriber_count == 0


# ------------------------------------------------------------------ 生成器


def _buffer(capacity: int = 50) -> LogBuffer:
    return LogBuffer(capacity=lambda: capacity)


def test_sse_frame_is_single_data_line():
    assert _sse_frame({"seq": 1}) == 'data: {"seq":1}\n\n'


async def test_stream_replays_snapshot_then_pushes_live():
    buffer = _buffer()
    buffer.append(level="INFO", logger_name="src.x", message="旧一")
    buffer.append(level="INFO", logger_name="src.x", message="旧二")
    subscription = buffer.hub.subscribe()
    buffer.bind_loop(asyncio.get_running_loop())
    # 订阅之后、快照之前写入的行：既在快照里也会被 push，必须按 seq 去重
    buffer.append(level="INFO", logger_name="src.x", message="旧三")
    buffer.append(level="INFO", logger_name="src.x", message="新行")

    frames = [frame async for frame in _stream_logs(
        FakeRequest(disconnect_after=1), buffer, subscription, limit=10)]
    assert frames[0] == ": connected\n\n"
    messages = [json.loads(frame.removeprefix("data: "))["message"]
                for frame in frames[1:]]
    assert messages == ["旧一", "旧二", "旧三", "新行"]
    assert buffer.hub.subscriber_count == 0        # 断开即注销


async def test_stream_limit_only_replays_recent():
    buffer = _buffer()
    for index in range(5):
        buffer.append(level="INFO", logger_name="src.x", message=f"m{index}")
    subscription = buffer.hub.subscribe()
    frames = [frame async for frame in _stream_logs(
        FakeRequest(disconnect_after=0), buffer, subscription, limit=2)]
    assert [json.loads(frame.removeprefix("data: "))["message"] for frame in frames[1:]] \
        == ["m3", "m4"]


async def test_stream_sends_heartbeat_when_idle():
    buffer = _buffer()
    subscription = buffer.hub.subscribe()
    frames = [frame async for frame in _stream_logs(
        FakeRequest(disconnect_after=1), buffer, subscription, limit=1,
        heartbeat=0.01)]
    assert frames[0] == ": connected\n\n"
    assert ": heartbeat\n\n" in frames


async def test_stream_stops_when_log_page_closed():
    """热更关闭：流结束（浏览器随后重连拿到 404，页面显示已关闭）。"""
    capacity = {"value": 5}
    buffer = LogBuffer(capacity=lambda: capacity["value"])
    buffer.append(level="INFO", logger_name="src.x", message="关前")
    subscription = buffer.hub.subscribe()
    capacity["value"] = 0
    frames = [frame async for frame in _stream_logs(
        FakeRequest(disconnect_after=99), buffer, subscription, limit=5)]
    assert frames == [": connected\n\n"]
    assert buffer.hub.subscriber_count == 0


async def test_stream_unsubscribes_when_client_closes_early():
    buffer = _buffer()
    subscription = buffer.hub.subscribe()
    generator = _stream_logs(FakeRequest(disconnect_after=0), buffer, subscription, limit=5)
    assert await anext(generator) == ": connected\n\n"
    await generator.aclose()
    assert buffer.hub.subscriber_count == 0


@pytest.mark.parametrize("capacity", [1])
async def test_stream_dedups_by_seq_not_counts(capacity):
    """同一 seq 出现两次（快照 + 早到的 push）只发一帧。"""
    buffer = _buffer(capacity)
    subscription = buffer.hub.subscribe()
    payload = {"seq": 9, "message": "只发一次"}
    buffer.hub.publish(payload)
    buffer.hub.publish(payload)
    frames = [frame async for frame in _stream_logs(
        FakeRequest(disconnect_after=1), buffer, subscription, limit=1)]
    assert [frame for frame in frames if frame.startswith("data: ")] \
        == [_sse_frame(payload)]


# ------------------------------------------------------------------ 过滤：since / level


class _TS:
    """固定基准时间戳：远大于真实时钟，便于把启动期日志排除在断言外。"""

    BASE = 1_900_000_000


def test_logs_memory_ring_filters_by_since_inclusive(tmp_path):
    """落库关闭时 `since` 生效且含边界（`ts >= since`，与落库 SQL 同口径）。"""
    app = _app(tmp_path)
    buffer = app.state.log_buffer
    buffer.append(level="INFO", logger_name="src.x", message="早",
                  ts=_TS.BASE)
    buffer.append(level="INFO", logger_name="src.x", message="边界",
                  ts=_TS.BASE + 100)
    buffer.append(level="INFO", logger_name="src.x", message="晚",
                  ts=_TS.BASE + 200)
    with TestClient(app) as client:
        _admin(client)
        body = client.get("/api/logs", params={"since": _TS.BASE + 100}).json()
        # 空串按「没给」处理（前端清空筛选框），不是 400
        unfiltered = client.get("/api/logs", params={"since": ""}).json()
    assert body["persisted"] is False
    assert [line["message"] for line in body["lines"]] == ["边界", "晚"]
    assert [line["message"] for line in unfiltered["lines"]
            if line["ts"] >= _TS.BASE] == ["早", "边界", "晚"]


def test_logs_memory_ring_filters_by_level_and_unknown_level(tmp_path):
    """`level` 严格等值（两侧折大写）；未知取值返回空列表而非全部记录。"""
    app = _app(tmp_path)
    buffer = app.state.log_buffer
    buffer.append(level="ERROR", logger_name="src.x", message="错误行",
                  ts=_TS.BASE)
    buffer.append(level="INFO", logger_name="src.x", message="信息行",
                  ts=_TS.BASE + 1)
    with TestClient(app) as client:
        _admin(client)
        errors = client.get("/api/logs", params={"level": "error"}).json()
        unknown = client.get("/api/logs", params={"level": "TRACE"}).json()
    assert [line["message"] for line in errors["lines"]] == ["错误行"]
    assert unknown["lines"] == []


def test_logs_memory_ring_filters_combine_with_and(tmp_path):
    """since + level + request_id + provider + credential_id 同时生效。"""
    app = _app(tmp_path)
    buffer = app.state.log_buffer
    common = {"logger_name": "src.x", "provider": "trae",
              "credential_id": "cred_a", "request_id": "req-1"}
    buffer.append(level="ERROR", message="命中", ts=_TS.BASE + 50, **common)
    buffer.append(level="INFO", message="级别不符", ts=_TS.BASE + 60, **common)
    buffer.append(level="ERROR", message="太早", ts=_TS.BASE - 50, **common)
    buffer.append(level="ERROR", message="别的号", ts=_TS.BASE + 70,
                  **{**common, "credential_id": "cred_b"})
    with TestClient(app) as client:
        _admin(client)
        body = client.get("/api/logs", params={
            "since": _TS.BASE, "level": "ERROR", "request_id": "req-1",
            "provider": "trae", "credential_id": "cred_a"}).json()
    assert [line["message"] for line in body["lines"]] == ["命中"]


@pytest.mark.parametrize("persist_lines", [0, 50])
def test_logs_invalid_since_returns_400_on_both_paths(tmp_path, persist_lines):
    """`since` 无法解析：两条数据路径统一 400 且带可读错误，不静默忽略。"""
    app = _app(tmp_path, persist_lines=persist_lines)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs", params={"since": "昨天"})
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "invalid_request"
    assert "epoch" in body["error"]["message"]


def test_logs_memory_and_persisted_paths_return_same_set(tmp_path):
    """同一固定数据集：落库开/关两条路径对 `since` + `level` 返回同一集合。"""
    rows = [(level, f"第{index}行", _TS.BASE + index * 10)
            for index, level in enumerate(["INFO", "ERROR", "WARNING", "ERROR"])]

    def _app_with(persist_lines: int):
        app = _app(tmp_path / f"p{persist_lines}", persist_lines=persist_lines)
        if persist_lines:
            repo = app.state.services.log_repo
            for level, message, ts in rows:
                repo.append(ts=ts, level=level, logger_name="src.x",
                            message=message)
            assert repo.flush(10)
        else:
            for level, message, ts in rows:
                app.state.log_buffer.append(level=level, logger_name="src.x",
                                            message=message, ts=ts)
        return app

    params = {"since": _TS.BASE + 10, "level": "ERROR", "limit": 50}
    bodies = []
    for persist_lines in (0, 50):
        with TestClient(_app_with(persist_lines)) as client:
            _admin(client)
            bodies.append(client.get("/api/logs", params=params).json())
    memory, persisted = bodies
    assert memory["persisted"] is False
    assert persisted["persisted"] is True
    assert [line["message"] for line in memory["lines"]] == ["第1行", "第3行"]
    assert [line["message"] for line in persisted["lines"]] \
        == [line["message"] for line in memory["lines"]]


# ------------------------------------------------------------------ 导出
#
# `GET /api/logs/export`：与列表同一份查询与筛选语义，不分页、上限 5000 行，
# 逐行过 `redact_or_drop`，成功后写 `logs.export` 审计。


def _operator_client(tmp_path, role: str = "operator", *,
                     buffer_lines: int | None = None):
    """operator（或指定角色）会话的 app + client；日志页走内存环。"""
    app = _app(tmp_path, buffer_lines=buffer_lines)
    app.state.user_repo.create("ops", "hash", role=role)
    client = TestClient(app)
    client.cookies.set("coding2api_session", create_session_token("ops", SECRET))
    return app, client


def _seed(buffer, count: int, *, start: int = 0, **extra) -> None:
    for index in range(count):
        buffer.append(level="INFO", logger_name="src.x",
                      message=f"导出第{index}行", ts=_TS.BASE + start + index,
                      **extra)


def test_logs_export_csv_headers_and_disposition(tmp_path):
    """CSV：BOM + 固定表头 + attachment 且文件名带时间戳。"""
    app = _app(tmp_path)
    _seed(app.state.log_buffer, 2)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs/export", params={"format": "csv",
                                                          "since": _TS.BASE})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert disposition.endswith('.csv"')
    # 文件名 `logs-YYYYmmdd-HHMMSS.csv`：时间戳段必须是 8+1+6 位数字
    stamp = disposition.split("logs-")[1].split(".")[0]
    assert len(stamp) == 15 and stamp[8] == "-"
    assert response.text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert tuple(rows[0]) == EXPORT_HEADERS
    assert [row[3] for row in rows[1:]] == ["导出第0行", "导出第1行"]
    assert response.headers["x-export-row-count"] == "2"
    assert response.headers["x-export-truncated"] == "0"


def test_logs_export_jsonl_lines_parse(tmp_path):
    """JSONL：一行一个对象，逐行 `json.loads` 可解析，行数等于命中行数。"""
    app = _app(tmp_path)
    _seed(app.state.log_buffer, 3)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs/export", params={"format": "jsonl",
                                                          "since": _TS.BASE})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["content-disposition"].endswith('.jsonl"')
    parsed = [json.loads(line) for line in response.text.splitlines()]
    assert [item["message"] for item in parsed] == ["导出第0行", "导出第1行", "导出第2行"]
    assert response.headers["x-export-row-count"] == "3"


def test_logs_export_format_defaults_to_csv_and_rejects_unknown(tmp_path):
    """缺省按 csv；非法 format 返回 422（不自动猜测）。"""
    app = _app(tmp_path)
    _seed(app.state.log_buffer, 1)
    with TestClient(app) as client:
        _admin(client)
        default = client.get("/api/logs/export", params={"since": _TS.BASE})
        bad = client.get("/api/logs/export", params={"format": "xlsx"})
    assert default.status_code == 200
    assert default.headers["content-type"].startswith("text/csv")
    assert bad.status_code == 422
    assert "format" in bad.json()["error"]["message"]


def test_logs_export_matches_list_filters(tmp_path):
    """同参数下导出行集合与 `GET /api/logs` 一致（筛选语义只有一份）。"""
    app = _app(tmp_path)
    buffer = app.state.log_buffer
    common = {"logger_name": "src.x", "provider": "trae", "credential_id": "cred_a"}
    buffer.append(level="ERROR", message="命中", ts=_TS.BASE + 50,
                  request_id="req-1", **common)
    buffer.append(level="INFO", message="级别不符", ts=_TS.BASE + 60,
                  request_id="req-1", **common)
    buffer.append(level="ERROR", message="太早", ts=_TS.BASE - 50,
                  request_id="req-1", **common)
    buffer.append(level="ERROR", message="别的号", ts=_TS.BASE + 70,
                  request_id="req-1",
                  **{**common, "credential_id": "cred_b"})
    params = {"format": "jsonl", "since": _TS.BASE, "level": "ERROR",
              "request_id": "req-1", "provider": "trae", "credential_id": "cred_a"}
    with TestClient(app) as client:
        _admin(client)
        exported = [json.loads(line) for line in
                    client.get("/api/logs/export", params=params).text.splitlines()]
        listed = client.get("/api/logs",
                            params={k: v for k, v in params.items()
                                    if k != "format"}).json()["lines"]
    assert [line["message"] for line in exported] == ["命中"]
    assert [line["seq"] for line in exported] == [line["seq"] for line in listed]


def test_logs_export_truncates_at_limit(tmp_path):
    """命中超过上限：恰好返回 EXPORT_MAX_ROWS 行，响应头标注截断。"""
    # 容量留足余量；行在启动之后写（启动期自己也会写几行，混进来会让
    # 「命中 5000+1 行」这个前提不成立）。
    app = _app(tmp_path, buffer_lines=EXPORT_MAX_ROWS * 2)
    with TestClient(app) as client:
        _admin(client)
        _seed(app.state.log_buffer, EXPORT_MAX_ROWS + 20)
        response = client.get("/api/logs/export",
                              params={"format": "jsonl", "since": _TS.BASE})
    assert response.headers["x-export-truncated"] == "1"
    assert response.headers["x-export-row-count"] == str(EXPORT_MAX_ROWS)
    lines = response.text.splitlines()
    assert len(lines) == EXPORT_MAX_ROWS
    # 截断保留**最近的** N 行（旧→新）：最末行是最后写入的那条，最早的行被丢掉
    assert json.loads(lines[-1])["message"] == f"导出第{EXPORT_MAX_ROWS + 19}行"
    assert json.loads(lines[0])["message"] != "导出第0行"


def test_logs_export_redacts_sensitive_rows(tmp_path):
    """落库表里的敏感行（老版本/手工导入）导出时整行丢弃，原文不进响应体。"""
    app = _app(tmp_path, persist_lines=50)
    repo = app.state.services.log_repo
    repo.append(ts=_TS.BASE, level="INFO", logger_name="src.x", message="正常行")
    repo.append(ts=_TS.BASE + 1, level="INFO", logger_name="src.x",
                message="authorization: Bearer sk-live-abcdef123456")
    assert repo.flush(10)
    with TestClient(app) as client:
        _admin(client)
        body = client.get("/api/logs/export",
                          params={"format": "jsonl", "since": _TS.BASE}).text
    assert "sk-live-abcdef123456" not in body
    assert "Bearer" not in body
    assert [json.loads(line)["message"] for line in body.splitlines()] == ["正常行"]


def test_logs_export_forbidden_for_viewer_without_audit(tmp_path):
    """viewer 一律 403，且不产生审计记录。"""
    app, client = _operator_client(tmp_path, role="viewer")
    with client:
        response = client.get("/api/logs/export", params={"format": "csv"})
        events = app.state.audit.query(action=ACTION_LOGS_EXPORT)
    assert response.status_code == 403
    assert events == []


def test_logs_export_writes_audit(tmp_path):
    """operator 成功后写一条 `logs.export`：操作者 / format / 筛选 / 行数。"""
    app, client = _operator_client(tmp_path)
    with client:
        app.state.log_buffer.append(level="ERROR", logger_name="src.x",
                                    message="审计行", ts=_TS.BASE,
                                    request_id="req-9", provider="trae",
                                    credential_id="cred_a")
        response = client.get("/api/logs/export",
                              params={"format": "csv", "since": _TS.BASE,
                                      "level": "ERROR", "provider": "trae",
                                      "credential_id": "cred_a",
                                      "request_id": "req-9"})
        events = app.state.audit.query(action=ACTION_LOGS_EXPORT)
        # `/api/audit` 是 admin-only：换成 root 会话再查，验证审计页确实看得到
        _admin(client)
        admin_audit = client.get("/api/audit",
                                 params={"action": ACTION_LOGS_EXPORT})
    assert response.status_code == 200
    assert len(events) == 1
    detail = events[0]["detail"]
    assert events[0]["actor"] == "ops"
    assert "CSV 日志 1 行" in detail
    assert '"level": "ERROR"' in detail
    assert '"provider": "trae"' in detail
    assert '"credential_id": "cred_a"' in detail
    assert '"request_id": "req-9"' in detail
    assert admin_audit.status_code == 200
    assert admin_audit.json()["events"][0]["action"] == ACTION_LOGS_EXPORT


def test_logs_export_audit_marks_truncated(tmp_path):
    """截断时审计里记实际返回行数与截断标记。"""
    app, client = _operator_client(tmp_path, buffer_lines=EXPORT_MAX_ROWS * 2)
    with client:
        _seed(app.state.log_buffer, EXPORT_MAX_ROWS + 1)  # 启动日志已先入环
        client.get("/api/logs/export", params={"format": "jsonl", "since": _TS.BASE})
        events = app.state.audit.query(action=ACTION_LOGS_EXPORT)
    assert f"JSONL 日志 {EXPORT_MAX_ROWS} 行（已截断）" in events[0]["detail"]


def test_logs_export_404_when_disabled(tmp_path):
    """日志页关闭（log_buffer_lines=0 且未落库）→ 404，与列表同口径。"""
    app = _app(tmp_path, buffer_lines=0)
    with TestClient(app) as client:
        _admin(client)
        assert client.get("/api/logs/export").status_code == 404


def test_logs_export_requires_session(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/logs/export").status_code == 401


def test_logs_export_rejects_bad_since(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as client:
        _admin(client)
        response = client.get("/api/logs/export", params={"since": "昨天"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_export_filename_and_action_registration():
    """文件名形状 + 新动作必须进 ACTIONS 与标签表（审计页下拉才查得到）。"""
    assert _export_filename("csv", 1_700_000_000).startswith("logs-")
    assert _export_filename("jsonl", 1_700_000_000).endswith(".jsonl")
    assert ACTION_LOGS_EXPORT in ACTIONS
    assert ACTION_LABELS[ACTION_LOGS_EXPORT] == "导出日志"
