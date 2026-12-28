"""F3：排队语义（上游回 `isQueued` / `RESOURCE_LIMIT` + `retryAfterSeconds`）。

口径：

- **按提示冷却**：无 `retry_at` 提示时 `scheduler.note_error` 对 `ErrKind.QUEUE` 零动作；
  有提示时写 ≤ `QUEUE_MAX_WAIT_SECONDS`（单轮上限）的短冷却（`cooling_kind=queue`）；
- **不换号**：等 `retryAfterSeconds` 后在**原号**上重开；
- **不占轮换预算**：排队轮次不计入 `attempts`，否则三次排队就把请求打成 503；
- **有界**：轮次上限 `QUEUE_MAX_ROUNDS`、单轮封顶 `QUEUE_MAX_WAIT_SECONDS`；
- **已出帧不重开**：半截输出不可回滚，降级为 SOFT 收尾。

全部用假时钟（`asyncio.sleep` 换掉），文件毫秒级跑完。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import (
    QUEUE_MAX_ROUNDS,
    QUEUE_MAX_WAIT_SECONDS,
    Executor,
    ExecutorDeps,
    NoHealthyCredential,
)
from src.engine.model_resolver import resolve
from src.engine.scheduler import ErrorOutcome, Scheduler
from src.provider.base import (
    QUEUE_DEFAULT_WAIT_SECONDS,
    ErrKind,
    Event,
    EventKind,
    parse_queue_hint,
)
from tests.helpers.events import GOOD

_TARGET = resolve("glm-5.2@trae", "glm-5.2")

_REAL_SLEEP = asyncio.sleep


@pytest.fixture()
def sleeps(monkeypatch):
    """把 `asyncio.sleep` 换成记账版本（不真等）。"""
    recorded: list[float] = []

    async def fake(delay, result=None):
        recorded.append(delay)
        await _REAL_SLEEP(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", fake)
    return recorded


def _request(stream: bool = True):
    return parse_chat_request({"messages": [{"role": "user", "content": "hi"}],
                               "stream": stream})


def _executor(credentials, provider, **deps) -> Executor:
    return Executor(ExecutorDeps(providers={"trae": provider}, credentials=credentials,
                                 scheduler=deps.pop("scheduler", Scheduler()),
                                 default_model="glm-5.2", **deps))


class _QueuedProvider:
    """前 N 次上游回排队事件，之后正常吐 GOOD。"""

    id = "trae"

    def __init__(self, queue_times: int, retry_after: float | None = 0) -> None:
        self.queue_times = queue_times
        self.retry_after = retry_after
        self.calls = 0

    async def stream_chat(self, _credential_data, _payload, _model):
        self.calls += 1
        if self.calls <= self.queue_times:
            yield Event(kind=EventKind.ERROR, error_code=403,
                        error_message='{"isQueued":true}',
                        error_kind=ErrKind.QUEUE,
                        retry_after_seconds=self.retry_after)
            return
        for event in GOOD:
            yield event


# --------------------------------------------------------------- 协议解析


def test_parse_queue_hint_is_queued_flag():
    assert parse_queue_hint(json.dumps({"isQueued": True,
                                        "retryAfterSeconds": 7})) == 7.0


def test_parse_queue_hint_sub_code():
    assert parse_queue_hint(json.dumps({"subCode": "RESOURCE_LIMIT",
                                        "retryAfterSeconds": 3})) == 3.0


def test_parse_queue_hint_nested_envelope():
    body = json.dumps({"data": {"error": {"isQueued": True,
                                          "retryAfterSeconds": 11}}})
    assert parse_queue_hint(body) == 11.0


def test_parse_queue_hint_list_node():
    body = json.dumps([{"ok": 1}, {"isQueued": True, "retryAfterSeconds": 2}])
    assert parse_queue_hint(body) == 2.0


def test_parse_queue_hint_list_without_queue():
    assert parse_queue_hint(json.dumps([1, "x", {"ok": 1}])) is None


def test_parse_queue_hint_list_without_flag():
    """列表节点整体没有排队标记：遍历完返回 None（而不是把列表本身当队列）。"""
    assert parse_queue_hint(json.dumps([{"ok": 1}, {"code": 0}])) is None


def test_parse_queue_hint_depth_limit():
    """超过 3 层就不再下钻：再深是业务正文，继续递归只白烧 CPU。"""
    node: dict = {"isQueued": True}
    for _ in range(6):
        node = {"wrap": node}
    assert parse_queue_hint(json.dumps(node)) is None


def test_parse_queue_hint_defaults_when_no_seconds():
    assert parse_queue_hint('{"isQueued": true}') == QUEUE_DEFAULT_WAIT_SECONDS


def test_parse_queue_hint_queue_count_zero_means_no_wait():
    """`queueCount: 0` = 已排到队首：不能再按 `retryAfterSeconds` 硬等 30s。

    本仓 10-30/11-03 日志里 92 次 30s 空等全是这一类（上游给 `isQueued` +
    `retryAfterSeconds:30`，同时 `queueCount:0`）。
    """
    body = json.dumps({"isQueued": True, "queueCount": 0, "retryAfterSeconds": 30})
    assert parse_queue_hint(body) == 0.0
    # 驼峰与下划线两种写法都认
    assert parse_queue_hint(json.dumps({"isQueued": True, "queue_count": 0,
                                        "retryAfterSeconds": 30})) == 0.0


def test_parse_queue_hint_queue_count_null_is_unreported():
    """`queueCount: null` 是「未上报」，不能当 0——照常采用上游秒数。"""
    assert parse_queue_hint(json.dumps({"isQueued": True, "queueCount": None,
                                        "retryAfterSeconds": 30})) == 30.0
    assert parse_queue_hint(json.dumps({"isQueued": True, "queueCount": 3,
                                        "retryAfterSeconds": 30})) == 30.0
    # 字符串/布尔不算数值
    assert parse_queue_hint(json.dumps({"isQueued": True, "queueCount": "0",
                                        "retryAfterSeconds": 30})) == 30.0
    assert parse_queue_hint(json.dumps({"isQueued": True, "queueCount": False,
                                        "retryAfterSeconds": 30})) == 30.0
    # 队列长度在但没给秒数：0 依然立即放行
    assert parse_queue_hint(json.dumps({"isQueued": True,
                                        "queueCount": 0})) == 0.0


def test_parse_queue_hint_ignores_bool_wait():
    """`retryAfterSeconds: true` 不是秒数，回落到兜底值。"""
    assert parse_queue_hint('{"isQueued": true, "retryAfterSeconds": true}') == (
        QUEUE_DEFAULT_WAIT_SECONDS)


def test_parse_queue_hint_descends_into_serialized_string():
    """上游常把内层报文**再序列化成字符串**：排队标记在字符串里也必须命中。

    实测（2026-10-26）：Qoder 的排队报文串了两层
    （`{"code":"403","message":"{\"code\":\"10605\",\"message\":\"{…isQueued…}\"}"}`）。
    早先只认 dict/list → 漏判排队 → 403 被当硬失败 → 好凭证被硬禁用。
    """
    inner = json.dumps({"isQueued": True, "retryAfterSeconds": 30,
                        "subCode": "RESOURCE_LIMIT"})
    body = json.dumps({"code": "403",
                       "message": json.dumps({"code": "10605", "message": inner})})
    assert parse_queue_hint(body) == 30.0


def test_parse_queue_hint_serialized_string_wait_is_not_budgeted_out():
    """串里套串**不额外消耗深度预算**：秒数在最内层也必须取到。

    深度只按 dict/list 的协议层级计——串里套串是同一层级的再序列化。
    """
    inner = json.dumps({"isQueued": True, "retryAfterSeconds": 12})
    body = json.dumps({"message": json.dumps({"message": inner})})
    assert parse_queue_hint(body) == 12.0


def test_parse_queue_hint_flag_without_seconds_still_defaults():
    """标记节点自身没有秒数：先往深处找，实在没有才用兜底值。"""
    body = json.dumps({"isQueued": True, "detail": json.dumps({"x": 1})})
    assert parse_queue_hint(body) == QUEUE_DEFAULT_WAIT_SECONDS


def test_parse_queue_hint_ignores_non_json_string_value():
    """普通文本（不是 JSON）不该被当成载荷解析。"""
    assert parse_queue_hint(json.dumps({"message": "plain text"})) is None


@pytest.mark.parametrize("body", [
    b"",
    b"   ",
    b"not json",
    b'"just a string"',
    b'{"isQueued": false}',
    b'{"code": 500}',
])
def test_parse_queue_hint_not_queued(body):
    assert parse_queue_hint(body) is None


def test_parse_queue_hint_accepts_bytes():
    assert parse_queue_hint(b'{"isQueued": true, "retryAfterSeconds": 4}') == 4.0


def test_parse_queue_hint_huge_integer_is_not_a_queue():
    """超 4300 位整数：`json.loads` 抛 ValueError（非 JSONDecodeError），必须吞掉。

    该函数在 Qoder `classify_status` 与 `client._decode_frame` 里调用，异常
    穿透会把一次普通的坏报文变成 500。
    """
    huge = '{"data":' + "1" * 5000 + "}"
    assert parse_queue_hint(huge) is None
    # 字符串载荷分支（再序列化报文）同样要吞
    assert parse_queue_hint(json.dumps({"message": huge})) is None


# ------------------------------------------------------- 调度器零动作


def test_scheduler_queue_writes_nothing_without_wait_hint(repo):
    """没有上游点名等待秒数时，排队仍是零动作：err_count 不变、不写冷却。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})
    scheduler = Scheduler()
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    outcome = scheduler.note_error(candidate, ErrKind.QUEUE, 1_700_000_000)
    assert outcome == ErrorOutcome(err_count=candidate.err_count)
    assert outcome.cooling_until is None
    db.close()


def test_scheduler_queue_with_wait_hint_writes_short_cooldown(repo):
    """上游点名等待 60s → 记 60s 凭证冷却（供并发请求避开），但不累计错误。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    now = 1_700_000_000
    outcome = Scheduler().note_error(
        candidate, ErrKind.QUEUE, now, retry_at=now + 60)
    assert outcome.cooling_until == now + 60
    assert outcome.cooling_kind == ErrKind.QUEUE.value
    assert outcome.err_count == candidate.err_count
    # 上游点名超过单轮等待上限：只锁本轮实际等待的一分钟，等待结束后重开。
    longer = Scheduler().note_error(
        candidate, ErrKind.QUEUE, now, retry_at=now + 7200)
    assert longer.cooling_until == now + QUEUE_MAX_WAIT_SECONDS
    # 过去时刻 / 0 秒不写冷却。
    assert Scheduler().note_error(
        candidate, ErrKind.QUEUE, now, retry_at=now).cooling_until is None
    db.close()


# ------------------------------------------------------------ 流式排队重开


async def test_stream_requeues_on_same_credential(repo, sleeps):
    """排队 1 次后成功：等 retryAfter 秒、用同一个号、只打 2 次上游。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=1, retry_after=2)
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"ok" in b"".join(frames)
    assert provider.calls == 2
    assert sleeps == [2.0]
    # 排队等待期间必须给凭证记短冷却：并发请求不能反复选中它撞上游。
    # 冷却截止 ≈ 本轮等待结束（测试的假 sleep 不推进真实时钟，故仍在未来）。
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    assert candidate.cooling_until is not None
    assert candidate.cooling_until <= int(time.time()) + 2
    db.close()


async def test_stream_queue_records_credential_cooldown_during_wait(repo, monkeypatch):
    """排队等待期间凭证必须已处于冷却：并发请求不会继续选中它撞上游。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=1, retry_after=30)
    observed: list[int | None] = []

    async def fake_sleep(delay, result=None):
        candidate = next(c for c in credentials.candidates(["trae"])
                         if c.credential_id == cid)
        observed.append(candidate.cooling_until)
        await _REAL_SLEEP(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"ok" in b"".join(frames)
    assert observed and observed[0] is not None
    assert observed[0] <= int(time.time()) + 30
    db.close()


async def test_stream_queue_rounds_are_bounded(repo, sleeps):
    """上游一直排队：最多重开 `QUEUE_MAX_ROUNDS` 轮，然后 503。"""
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=99, retry_after=0)
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"no_healthy_credential" in b"".join(frames)
    # 首次 + 3 轮重开 = 4 次上游调用
    assert provider.calls == QUEUE_MAX_ROUNDS + 1
    assert len(sleeps) == QUEUE_MAX_ROUNDS
    db.close()


async def test_stream_queue_wait_is_capped(repo, sleeps):
    """上游点名 2 小时：单轮等待封顶到 `QUEUE_MAX_WAIT_SECONDS`。"""
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=1, retry_after=7200)
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"ok" in b"".join(frames)
    assert sleeps == [QUEUE_MAX_WAIT_SECONDS]
    db.close()


async def test_stream_queue_without_seconds_uses_default(repo, sleeps):
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=1, retry_after=None)
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"ok" in b"".join(frames)
    assert sleeps == [QUEUE_DEFAULT_WAIT_SECONDS]
    db.close()


async def test_stream_queue_after_emit_degrades_to_soft(repo, sleeps):
    """已出帧后再排队：不能重开（半截输出），按 SOFT 收尾。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})

    class Provider:
        id = "trae"

        async def stream_chat(self, _credential_data, _payload, _model):
            yield Event(kind=EventKind.CONTENT, content="half")
            yield Event(kind=EventKind.ERROR, error_code=403,
                        error_kind=ErrKind.QUEUE, retry_after_seconds=1)

    executor = _executor(credentials, Provider())
    frames = [f async for f in executor.stream(_request())]
    body = b"".join(frames)
    assert b"half" in body
    assert b"no_healthy_credential" in body
    assert sleeps == []
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    assert candidate.cooling_until is not None      # SOFT 冷却已写
    db.close()


async def test_stream_queue_pinned_credential_deleted(repo, sleeps):
    """排队等待期间凭证被并发删除：退回正常选号，不崩。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})

    class Provider:
        id = "trae"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, _credential_data, _payload, _model):
            self.calls += 1
            if self.calls == 1:
                yield Event(kind=EventKind.ERROR, error_code=403,
                            error_kind=ErrKind.QUEUE, retry_after_seconds=0)
                return
            for event in GOOD:
                yield event

    provider = Provider()
    executor = _executor(credentials, provider)

    async def _drop_then_run():
        frames = []
        async for frame in executor.stream(_request()):
            frames.append(frame)
        return frames

    # 在第一次 sleep 里删掉凭证（假 sleep 会走到这里）
    original = asyncio.sleep
    fired = False

    async def deleting_sleep(delay, result=None):
        nonlocal fired
        if not fired:
            fired = True
            credentials.delete(cid)
        await original(0)

    import src.engine.executor as executor_module

    real = executor_module.asyncio.sleep
    executor_module.asyncio.sleep = deleting_sleep
    try:
        frames = await _drop_then_run()
    finally:
        executor_module.asyncio.sleep = real
    assert b"no_healthy_credential" in b"".join(frames)
    db.close()


async def test_stream_http_queue_error_requeues(repo, sleeps):
    """HTTP 级排队（403 + 排队 body 抛出的 UpstreamHTTPError）同样原号重开。"""
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})

    from src.provider.base import UpstreamHTTPError

    class QueuedHTTPError(UpstreamHTTPError):
        classify_status = staticmethod(lambda status, body: ErrKind.QUEUE)

    class Provider:
        id = "trae"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, _credential_data, _payload, _model):
            self.calls += 1
            if self.calls == 1:
                raise QueuedHTTPError(403, b'{"isQueued": true}',
                                      retry_after_seconds=4.0)
            for event in GOOD:
                yield event

    provider = Provider()
    executor = _executor(credentials, provider)
    frames = [f async for f in executor.stream(_request())]
    assert b"ok" in b"".join(frames)
    assert provider.calls == 2
    assert sleeps == [4.0]
    db.close()


async def test_stream_http_queue_exhausted_degrades_to_soft(repo, sleeps):
    """HTTP 级排队但轮次已用尽：按 SOFT 冷却换号，不无限等。"""
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})

    from src.provider.base import UpstreamHTTPError

    class QueuedHTTPError(UpstreamHTTPError):
        classify_status = staticmethod(lambda status, body: ErrKind.QUEUE)

    class Provider:
        id = "trae"

        async def stream_chat(self, _credential_data, _payload, _model):
            raise QueuedHTTPError(403, b'{"isQueued": true}')
            yield  # pragma: no cover - 让它成为 async generator

    executor = _executor(credentials, Provider())
    frames = [f async for f in executor.stream(_request())]
    assert b"no_healthy_credential" in b"".join(frames)
    assert len(sleeps) == QUEUE_MAX_ROUNDS
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    assert candidate.cooling_until is not None
    db.close()


# --------------------------------------------------------- 非流式排队重开


async def test_complete_requeues_on_same_credential(repo, sleeps):
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=1, retry_after=1)
    executor = _executor(credentials, provider)
    result = await executor.complete(_request(stream=False))
    assert result["choices"][0]["message"]["content"] == "ok"
    assert provider.calls == 2
    assert sleeps == [1.0]
    db.close()


async def test_complete_queue_rounds_bounded(repo, sleeps):
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    provider = _QueuedProvider(queue_times=99, retry_after=0)
    executor = _executor(credentials, provider)
    with pytest.raises(NoHealthyCredential):
        await executor.complete(_request(stream=False))
    assert provider.calls == QUEUE_MAX_ROUNDS + 1
    db.close()


async def test_complete_queue_pinned_credential_deleted(repo, sleeps):
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})

    class Provider:
        id = "trae"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, _credential_data, _payload, _model):
            self.calls += 1
            if self.calls == 1:
                yield Event(kind=EventKind.ERROR, error_code=403,
                            error_kind=ErrKind.QUEUE, retry_after_seconds=0)
                return
            for event in GOOD:
                yield event

    provider = Provider()
    executor = _executor(credentials, provider)

    import src.engine.executor as executor_module

    original = executor_module.asyncio.sleep
    fired = False

    async def deleting_sleep(delay, result=None):
        nonlocal fired
        if not fired:
            fired = True
            credentials.delete(cid)
        await _REAL_SLEEP(0)

    executor_module.asyncio.sleep = deleting_sleep
    try:
        with pytest.raises(NoHealthyCredential):
            await executor.complete(_request(stream=False))
    finally:
        executor_module.asyncio.sleep = original
    db.close()


async def test_complete_http_queue_requeues(repo, sleeps):
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})

    from src.provider.base import UpstreamHTTPError

    class QueuedHTTPError(UpstreamHTTPError):
        classify_status = staticmethod(lambda status, body: ErrKind.QUEUE)

    class Provider:
        id = "trae"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_chat(self, _credential_data, _payload, _model):
            self.calls += 1
            if self.calls == 1:
                raise QueuedHTTPError(403, b'{"isQueued": true}',
                                      retry_after_seconds=2.0)
            for event in GOOD:
                yield event

    provider = Provider()
    executor = _executor(credentials, provider)
    result = await executor.complete(_request(stream=False))
    assert result["choices"][0]["message"]["content"] == "ok"
    assert sleeps == [2.0]
    db.close()


async def test_complete_http_queue_exhausted_degrades_to_soft(repo, sleeps):
    credentials, db = repo
    cid = credentials.add(provider="trae", credential_data={"accessToken": "a"})

    from src.provider.base import UpstreamHTTPError

    class QueuedHTTPError(UpstreamHTTPError):
        classify_status = staticmethod(lambda status, body: ErrKind.QUEUE)

    class Provider:
        id = "trae"

        async def stream_chat(self, _credential_data, _payload, _model):
            raise QueuedHTTPError(403, b'{"isQueued": true}')
            yield  # pragma: no cover - 让它成为 async generator

    executor = _executor(credentials, Provider())
    with pytest.raises(NoHealthyCredential):
        await executor.complete(_request(stream=False))
    assert len(sleeps) == QUEUE_MAX_ROUNDS
    candidate = next(c for c in credentials.candidates(["trae"])
                     if c.credential_id == cid)
    assert candidate.cooling_until is not None
    db.close()


# ------------------------------------------------------------- _queue_wait


def test_queue_wait_disabled_when_emitted(repo):
    credentials, db = repo
    executor = _executor(credentials, object())
    assert executor._queue_wait(1.0, True, 0) is None
    db.close()


def test_queue_wait_disabled_when_rounds_exhausted(repo):
    credentials, db = repo
    executor = _executor(credentials, object())
    assert executor._queue_wait(1.0, False, QUEUE_MAX_ROUNDS) is None
    db.close()


def test_queue_wait_clamps_negative(repo):
    credentials, db = repo
    executor = _executor(credentials, object())
    assert executor._queue_wait(-5.0, False, 0) == 0.0
    db.close()


def test_queue_wait_uses_value(repo):
    credentials, db = repo
    executor = _executor(credentials, object())
    assert executor._queue_wait(12.5, False, 0) == 12.5
    db.close()


def test_plan_queue_restart_returns_budget_and_pin(repo):
    """四个入口共用同一份预算口径：轮次 +1、attempts -1、pin 原号。"""
    credentials, db = repo
    executor = _executor(credentials, object())
    data = {"access_token": "t"}

    plan = executor._plan_queue_restart(
        7.0, emitted=False, rounds=0, attempts=3,
        provider_id="trae", credential_id="cid-1", credential_data=data)

    assert plan is not None
    assert plan.wait == 7.0
    assert plan.rounds == 1
    # 排队不是换号尝试：不归还预算的话三次排队就把 max_rotate 吃满
    assert plan.attempts == 2
    # pin 原号：下一轮跳过 _pick，排队语义才不会丢
    assert plan.pinned == ("cid-1", data)
    db.close()


def test_plan_queue_restart_none_when_emitted_or_exhausted(repo):
    """不该重开的两种情形都返回 None，由调用方降级为 SOFT。"""
    credentials, db = repo
    executor = _executor(credentials, object())
    kwargs = dict(attempts=3, provider_id="trae", credential_id="cid-1",
                  credential_data={})

    assert executor._plan_queue_restart(1.0, emitted=True, rounds=0, **kwargs) is None
    assert executor._plan_queue_restart(
        1.0, emitted=False, rounds=QUEUE_MAX_ROUNDS, **kwargs) is None
    db.close()


def test_error_type_for_queue_is_rate_limit():
    from src.engine.executor import _error_type_for

    assert _error_type_for(ErrKind.QUEUE) == "rate_limit"


async def test_stream_terminal_hook_reports_invalid_request(repo):
    """整条链未出帧就用尽时，`on_terminal` 必须收到 (code, message)。

    出口靠这次回调把「首帧请求级错误」改判 400；回调若发生在 yield 之后，
    调用方已从流里拿到 200 错误帧，状态码就改不回来了。
    """
    credentials, db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})

    class RejectProvider:
        id = "trae"

        async def stream_chat(self, _credential_data, _payload, _model):
            yield Event(kind=EventKind.ERROR, error_code=11101,
                        error_kind=ErrKind.INVALID)

    executor = _executor(credentials, RejectProvider())
    seen: list[tuple[str, str]] = []

    frames = [frame async for frame in executor.stream(
        _request(), on_terminal=lambda code, message: seen.append((code, message)))]

    assert [code for code, _ in seen] == ["invalid_request"]
    assert "not available on any configured upstream" in seen[0][1]
    assert b"invalid_request" in b"".join(frames)
    db.close()
