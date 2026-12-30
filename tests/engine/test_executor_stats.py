"""执行引擎：统计埋点、用量记账与错误类型映射。"""

from __future__ import annotations

import time

import pytest

from src.engine.executor import NoHealthyCredential
from src.provider.base import ErrKind, Event, EventKind, Quota, Usage
from tests.helpers.events import GOOD_EVENTS


def _disabled_outcome():
    from src.engine.scheduler import Candidate, Scheduler

    return Scheduler().note_error(Candidate(credential_id="c", provider="codebuddy"),
                                  ErrKind.DEAD, 0)

class RecordingCollector:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.boom = False

    def record(self, **fields) -> None:
        if self.boom:
            raise RuntimeError("stats backend down")
        self.events.append(fields)

def _exec_with_stats(repo_tuple, script, collector, **kw):
    credentials, _db = repo_tuple
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    provider_id = kw.pop("provider_id", "codebuddy")

    class Streaming:
        id = provider_id

        def __init__(self) -> None:
            self.calls = 0
            # DEAD 现场复探的注入点：默认不提供 `probe_quota`（= 无探测能力），
            # 需要的用例通过 `probe` 参数挂一个假实现。
            self.probe = kw.pop("probe", None)

        async def stream_chat(self, _data, _payload, _model):
            index = min(self.calls, len(script) - 1)
            self.calls += 1
            for item in script[index]:
                if isinstance(item, Exception):
                    raise item
                yield item

        def list_models(self, _data):  # pragma: no cover
            return []

    streaming = Streaming()
    if streaming.probe is not None:
        streaming.probe_quota = streaming.probe
    executor = Executor(ExecutorDeps(
        providers={provider_id: streaming}, credentials=credentials,
        scheduler=Scheduler(**kw), default_model="glm-5.2", stats=collector))
    return executor

async def test_stream_records_success_with_usage_and_username(repo):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass

    event = collector.events[-1]
    assert event["ok"] is True and event["username"] == "alice"
    assert event["provider"] == "codebuddy" and event["model"] == "glm-5.2"
    assert event["input_tokens"] == 11 and event["output_tokens"] == 22
    assert event["reasoning_tokens"] == 3
    assert event["latency_ms"] is not None
    assert event["ttfb_ms"] is not None

async def test_client_disconnect_records_full_usage_fields(repo):
    """断连记账必须与成功路径同款字段（修复：额度护栏可绕过）。

    `daily_credits` 护栏取 `SUM(credit)`：只记 token 会让频繁中断的客户端
    实扣积分被系统性低估，限额形同虚设；reasoning/cached 漏记则让缓存命中率
    与推理 token 统计偏低。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    usage = Usage(11, 22, 3, 5, credit=1.5, credit_estimated=True)
    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="hi"),
                Event(kind=EventKind.USAGE, usage=usage),
                Event(kind=EventKind.CONTENT, content="more")]], collector)

    from src.compat.openai.request import parse_chat_request

    stream = executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
        username="alice")
    await anext(stream)          # content
    await anext(stream)          # usage 已缓冲后的 content
    await stream.aclose()

    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "client_disconnect"
    assert event["input_tokens"] == 11 and event["output_tokens"] == 22
    assert event["reasoning_tokens"] == 3
    assert event["cached_tokens"] == 5
    assert event["credit"] == 1.5
    assert event["credit_estimated"] is True


async def test_post_frame_failure_records_full_usage_fields(repo):
    """已出帧后收尾（半途失败）同样补齐 credit/reasoning/cached。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Soft(Exception):
        def kind(self):
            return ErrKind.SOFT

    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="part"),
                Event(kind=EventKind.USAGE, usage=Usage(
                    7, 4, 2, 1, credit=0.75, credit_estimated=False)),
                Soft()]], collector, max_rotate=1)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass

    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "rate_limit"
    assert event["input_tokens"] == 7 and event["output_tokens"] == 4
    assert event["reasoning_tokens"] == 2
    assert event["cached_tokens"] == 1
    assert event["credit"] == 0.75
    assert event["credit_estimated"] is False


async def test_stream_without_finish_frame_records_truncated_stream(repo):
    """上游正常关闭但没走到终态：不冷却凭证，但按 truncated_stream 留痕。

    口径（2026-10-28）：连接正常结束 ≠ 响应完整。凭证照常 save_success
    （上游没报错，冷却只会误伤健康号），统计里记 ok=False + truncated_stream，
    客户端仍收到收尾帧。
    """
    credentials, _db = repo
    credential_id = credentials.add(provider="codebuddy",
                                    credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="hi"),
                Event(kind=EventKind.USAGE, usage=Usage(11, 22, 3))]], collector)

    from src.compat.openai.request import parse_chat_request

    frames = [frame async for frame in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
        username="alice")]

    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "truncated_stream"
    # tokens 如实记录（已收到的用量仍要计费）
    assert event["input_tokens"] == 11 and event["output_tokens"] == 22
    # 凭证健康不受影响：不计错、不冷却
    candidate = next(c for c in credentials.candidates()
                     if c.credential_id == credential_id)
    assert candidate.err_count == 0 and candidate.cooling_until is None
    # 客户端仍收到 [DONE] 收尾帧
    assert b"[DONE]" in b"".join(frames)

@pytest.mark.parametrize("reason", ["error", "network_error", " Network_Error "])
async def test_stream_abnormal_finish_reason_records_failure_zero_cooldown(repo, reason):
    """COD-272：finish_reason 命中异常名单 → 失败记账、零冷却（成本 S）。"""
    credentials, _db = repo
    credential_id = credentials.add(provider="codebuddy",
                                    credential_data={"bearer_token": "t"})
    # 请求前带健康度档位，断言异常结束后与请求前一致
    credentials.save_quota(credential_id, Quota(
        remaining=80, total=100, probed_at=int(time.time())))
    before = next(c for c in credentials.candidates()
                  if c.credential_id == credential_id)
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [[
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.USAGE, usage=Usage(11, 22, 3)),
        Event(kind=EventKind.FINISH, finish_reason=reason),
    ]], collector)

    from src.compat.openai.request import parse_chat_request

    frames = [frame async for frame in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
        username="alice")]

    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "upstream_error"
    # tokens 照记（上游可能已真实计费）
    assert event["input_tokens"] == 11 and event["output_tokens"] == 22
    after = next(c for c in credentials.candidates()
                 if c.credential_id == credential_id)
    assert after.cooling_until == before.cooling_until
    assert after.health == before.health
    assert b"[DONE]" in b"".join(frames)


async def test_stream_abnormal_finish_counts_as_failure_in_stats(repo):
    """COD-272：异常 finish_reason 计入失败统计（ok=False 进成功率分母）。"""
    credentials, db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler
    from src.stats.collector import StatsCollector
    from src.stats.query import StatsQuery

    class Streaming:
        id = "codebuddy"

        async def stream_chat(self, _data, _payload, _model):
            yield Event(kind=EventKind.CONTENT, content="hi")
            yield Event(kind=EventKind.FINISH, finish_reason="error")

        def list_models(self, _data):  # pragma: no cover
            return []

    collector = StatsCollector(db)
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Streaming()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass
    overview = StatsQuery(db).overview(username="alice")
    assert overview["requests"] == 1 and overview["ok_count"] == 0
    row = db.connect().execute(
        "SELECT ok, error_type FROM usage_events").fetchone()
    assert (row["ok"], row["error_type"]) == (0, "upstream_error")


@pytest.mark.parametrize("reason", ["stop", "tool_calls", "length", None])
async def test_stream_regular_or_unknown_finish_reason_stays_success(repo, reason):
    """回归：常规 / 未知 finish_reason 落账与改动前一致（ok=True）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [[
        Event(kind=EventKind.CONTENT, content="hi"),
        Event(kind=EventKind.USAGE, usage=Usage(11, 22, 3)),
        Event(kind=EventKind.FINISH, finish_reason=reason),
    ]], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})):
        pass
    event = collector.events[-1]
    assert event["ok"] is True and "error_type" not in event


async def test_stream_without_usage_frame_records_null_tokens(repo):
    """上游没给 usage 时统计字段为 None，不能崩也不能写 0。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="hi"),
                Event(kind=EventKind.FINISH, finish_reason="stop")]], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})):
        pass
    assert collector.events[-1]["input_tokens"] is None

async def test_stream_prefers_credential_expiring_soon(repo):
    """到期积分指标贯通到真实选号：低健康度但快过期积分多的号先被选中。"""
    credentials, _db = repo
    steady_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "s"})
    burn_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "b"})
    now = int(time.time())
    credentials.save_quota(steady_id, Quota(remaining=95, total=100,
                                            cycle_end=now + 48 * 3600, probed_at=now))
    credentials.save_quota(burn_id, Quota(remaining=10, total=100, cycle_end=now + 600,
                                           expiry_ladder=[(now + 600, 100.0),
                                                          (now + 700, 50.0)],
                                           probed_at=now))
    cands = {c.credential_id: c for c in credentials.candidates()}
    assert cands[burn_id].expiry_ladder == [(now + 600, 100.0), (now + 700, 50.0)]
    assert cands[steady_id].expiry_ladder is None
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass

    assert collector.events[-1]["credential_id"] == burn_id

async def test_stream_expiry_window_zero_keeps_health_order(repo):
    """窗口关闭后退回健康度排序（到期指标全员 0 分）。"""
    credentials, _db = repo
    steady_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "s"})
    burn_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "b"})
    now = int(time.time())
    credentials.save_quota(steady_id, Quota(remaining=95, total=100, probed_at=now))
    credentials.save_quota(burn_id, Quota(remaining=10, total=100,
                                           expiry_ladder=[(now + 600, 100.0)],
                                           probed_at=now))
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector, expiry_window=0)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass

    assert collector.events[-1]["credential_id"] == steady_id

async def test_stream_secondary_expiry_breaks_tie(repo):
    """两级窗口贯通到真实选号：36h 内都没到期积分时，7 天内会过期者优先。"""
    credentials, _db = repo
    steady_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "s"})
    week_id = credentials.add(provider="codebuddy", credential_data={"bearer_token": "w"})
    now = int(time.time())
    credentials.save_quota(steady_id, Quota(remaining=95, total=100, probed_at=now))
    credentials.save_quota(week_id, Quota(remaining=50, total=100,
                                          expiry_ladder=[(now + 3 * 86400, 140.0)],
                                          probed_at=now))
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="alice"):
        pass

    assert collector.events[-1]["credential_id"] == week_id

async def test_stream_records_failure_when_credentials_exhausted(repo):
    credentials, _db = repo
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="bob"):
        pass
    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "no_healthy_credential"
    assert event["username"] == "bob"

async def test_stream_skips_undecryptable_credential_and_uses_another(repo):
    """一条凭证解不开 → 跳过它换下一个号，**不让整个请求 500**。

    实测 2026-10-26 14:48：解密失败（APP_SECRET 换过 / 密文损坏）早先直接
    冒泡 → 整条聊天请求回 500，栈顶「凭证解密失败：APP_SECRET 是否被更换
    过？」，其余好凭证白白连坐。
    """
    from src.compat.openai.request import parse_chat_request
    from src.db.crypto import CredentialCipher

    credentials, db = repo
    broken = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    good = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t2"})
    # 换密钥加密 → 当前 APP_SECRET 解不开
    other = CredentialCipher("a-completely-different-secret")
    with db.transaction() as conn:
        conn.execute("UPDATE credentials SET data_enc = ? WHERE id = ?",
                     (other.encrypt(b'{"bearer_token": "t"}'), broken))
    # **pin 住坏的那条**：选号必须先试它，否则「跳过解不开的凭证」这条分支
    # 根本不会执行——而选号顺序取决于健康度 / 在途数 / 到期额度等一堆
    # 动态因素，测试不能靠它们碰巧（CI 上曾因此漏测）。
    assert credentials.set_pinned(broken) is True

    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)
    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    assert chunks
    event = collector.events[-1]
    assert event["ok"] is True
    # 实际用的是那个好凭证（解不开的被跳过）
    assert event["credential_id"] == good

def _model_cool_one(credentials, model):
    """给唯一凭证写一条未过期的模型级冷却（耗尽轮换的前置条件）。"""
    from src.engine.scheduler import ErrorOutcome, ModelCooldown

    credential_id = credentials.candidates()[0].credential_id
    credentials.save_error(credential_id, ErrorOutcome(model_cooldowns={
        model: ModelCooldown(cooling_until=int(time.time()) + 600,
                             hits=1, reason="model")}))

async def test_stream_all_model_cooled_records_model_unavailable(repo):
    """候选全部只因该模型的模型级冷却不可用 → 统计记 model_unavailable。

    与「无可用凭证」区分：账号本身是好的、换个模型立即可用（2026-10-13
    `ling-3.1-flash`：kilo 唯一凭证被上游 429 写模型级冷却，明细此前一律
    标「无可用凭证」，读起来像整池凭证挂了）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    _model_cool_one(credentials, "glm-5.2")
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="bob"):
        pass
    event = collector.events[-1]
    assert event["ok"] is False and event["error_type"] == "model_unavailable"
    # 对外错误码不变：兼容层（Anthropic/Responses）按 no_healthy_credential 映射
    # （本用例不直接断言错误码，见 test_coverage_edge_executor 的终帧断言）

async def test_complete_all_model_cooled_records_model_unavailable(repo):
    """非流式路径同口径：模型级冷却耗尽记 model_unavailable。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    _model_cool_one(credentials, "glm-5.2")
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "model_unavailable"

async def test_stream_exhaustion_without_any_pick_records_candidate_provider(repo):
    """一次都没选中凭证（候选全在冷却 / 池子为空）时，明细要落**候选渠道**。

    `_pick` 首轮返回 None 时渠道名还停在占位 `"-"`：归因面板只剩一个横杠，
    看不出是哪个渠道挂的（实测 2026-10-29 10:18 `deepseek-v4.1-flash-sg`
    落成 `provider="-"`，而它只在 codebuddy_intl 上有）。
    """
    credentials, _db = repo
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})):
        pass
    event = collector.events[-1]
    assert event["ok"] is False and event["provider"] == "codebuddy"
    assert event["credential_id"] is None

async def test_complete_exhaustion_without_any_pick_records_candidate_provider(repo):
    """非流式同口径：没有选中凭证时明细仍能指出是哪个渠道。"""
    credentials, _db = repo
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["provider"] == "codebuddy"

async def test_exhaustion_after_a_tried_credential_keeps_actual_provider(repo):
    """真打过上游时明细记**实际**渠道，不被候选渠道顶掉。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Soft(Exception):
        def kind(self):
            return ErrKind.SOFT

    executor = _exec_with_stats(repo, [[Soft()]], collector, max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["provider"] == "codebuddy"
    assert collector.events[-1]["credential_id"] is not None

async def test_complete_records_success_and_failure(repo):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    await executor.complete(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}]}), username="alice")
    assert collector.events[-1]["ok"] is True
    assert collector.events[-1]["input_tokens"] == 11
    # 非流式也记首字延迟（上游首个事件时刻）
    assert collector.events[-1]["ttfb_ms"] is not None

    credentials.save_error(credentials.candidates()[0].credential_id, _disabled_outcome())
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "no_healthy_credential"

async def test_stats_failure_never_breaks_chat(repo, caplog):
    """统计后端不可用时聊天必须照常返回；告警带凭证与异常类型可观测（#305）。"""
    credentials, _db = repo
    credential_id = credentials.add(provider="codebuddy",
                                    credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    collector.boom = True
    executor = _exec_with_stats(repo, [GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    with caplog.at_level("WARNING", logger="src.engine.executor"):
        result = await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert result["choices"][0]["message"]["content"] == "hi"
    warning = next(r for r in caplog.records if "usage stats write failed" in r.message)
    assert credential_id in warning.getMessage()
    assert "RuntimeError" in warning.getMessage()

def test_executor_without_stats_collector_is_noop(repo):
    credentials, _db = repo
    executor = _exec_with_stats(repo, [GOOD_EVENTS], None)
    assert executor._deps.stats is None
    executor._deps.record(username="x", provider="y", model="z", ok=True)  # 不崩

async def test_upstream_http_failure_records_error_type(repo):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Dead(Exception):
        def __init__(self) -> None:
            super().__init__("session dead")

        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    # 会话失效 → 硬禁用；尝试行已给出真实归因（凭证失效），轮换耗尽的收尾行
    # 不再重复落（否则一次请求两行，requests 与 Key 日额度双计）
    assert collector.events[-1]["error_type"] == "credential_unavailable"
    assert credentials.candidates()[0].disabled is True

def test_error_type_mapping_covers_all_kinds():
    from src.engine.executor import _error_type_for
    from src.provider.base import ErrKind

    assert _error_type_for(ErrKind.PLAN) == "rate_limit"
    assert _error_type_for(ErrKind.MODEL) == "rate_limit"
    assert _error_type_for(ErrKind.CONCURRENCY) == "rate_limit"
    assert _error_type_for(ErrKind.DEAD) == "credential_unavailable"
    assert _error_type_for(ErrKind.RESTRICTED) == "account_restricted"
    # SOFT 是上游限流/软限流（429 等）：记 rate_limit 而不是笼统的 upstream_error，
    # 运维一眼能看出是「等额度」而不是「查渠道配置」。链路层瞬态由 `_failure_type`
    # 按异常类型先判成 upstream_timeout，不会落到这里。
    assert _error_type_for(ErrKind.SOFT) == "rate_limit"
    assert _error_type_for(ErrKind.OTHER) == "upstream_error"
    # 端点级限流（TRAE 4011）单列：不是账号额度，换号/重登都无效
    assert _error_type_for(ErrKind.ENDPOINT) == "endpoint_rate_limited"
    # 「上游没这个模型」独立成类：与「请求无效」分开（2026-10-26）
    assert _error_type_for(ErrKind.BLOCKED) == "model_not_found"
    assert _error_type_for(ErrKind.INVALID) == "invalid_request"
    assert _error_type_for(ErrKind.REQUEST) == "invalid_request"
    # 上下文超限 / 模型能力不匹配（2026-11-03 从 invalid_request 里独立出来）
    assert _error_type_for(ErrKind.CONTEXT) == "context_overflow"
    assert _error_type_for(ErrKind.CAPABILITY) == "model_capability"
    # 带图/带 tools 的请求形态被拒（11133）：处置同请求级，统计独立成类
    assert _error_type_for(ErrKind.IMAGE_FORMAT) == "image_format"
    # 本机 DNS/连接失败独立成类；否则归因面板会把它读成「上游超时」。
    assert _error_type_for(ErrKind.NETWORK) == "network_error"


def test_blocked_error_type_is_controlled():
    """新枚举必须在受控白名单里，否则 `record` 会把它置 None（统计里看不到）。"""
    from src.stats.collector import CONTROLLED_ERROR_TYPES

    assert "model_not_found" in CONTROLLED_ERROR_TYPES
    assert "account_restricted" in CONTROLLED_ERROR_TYPES
    assert "truncated_stream" in CONTROLLED_ERROR_TYPES
    assert "network_error" in CONTROLLED_ERROR_TYPES
    assert "image_format" in CONTROLLED_ERROR_TYPES
    assert "endpoint_rate_limited" in CONTROLLED_ERROR_TYPES


def test_network_connect_error_is_classified_and_not_penalized():
    """DNS/建连失败 → NETWORK/network_error；包成 UpstreamTransportError 也认。"""
    import httpx

    from src.engine.executor import _classify, _failure_type
    from src.provider.base import UpstreamTransportError

    error = httpx.ConnectError("[Errno 8] nodename nor servname provided")
    assert _classify(error) is ErrKind.NETWORK
    assert _failure_type(ErrKind.NETWORK, error) == "network_error"
    wrapped = UpstreamTransportError("connect failed")
    wrapped.__cause__ = error
    assert _classify(wrapped) is ErrKind.NETWORK
    assert _failure_type(ErrKind.NETWORK, wrapped) == "network_error"
    # ConnectTimeout 不是建连失败：可能是上游慢，沿用 upstream_timeout。
    assert _classify(httpx.ConnectTimeout("boom")) is ErrKind.SOFT


async def test_dead_credential_also_records_attribution_row(repo):
    """DEAD 除硬禁用外必须落一条 `credential_unavailable` 明细。

    硬禁用只写 `credentials.disabled`，归因卡片读的是 `usage_events`——不落
    明细就完全看不到（实测 2026-10-23 officeace 两次 401 `AppKey or
    AppSecret is invalid` 在统计页零痕迹）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    kinds = [event["error_type"] for event in collector.events]
    # 只落尝试级（DEAD 归因）：轮换耗尽的收尾行不再重复落，否则同一请求
    # 在 requests 里算两次、成功率虚低，按 Key 计的日额度也会被扣两次。
    assert kinds == ["credential_unavailable"]
    dead_row = collector.events[0]
    assert dead_row["ok"] is False
    assert dead_row["provider"] == "codebuddy"
    assert dead_row["latency_ms"] is not None


async def test_stream_dead_error_does_not_duplicate_terminal_row(repo):
    """流式同理：DEAD 已落尝试行，选号耗尽时不再落收尾行（一次请求一行）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector)
    from src.compat.openai.request import parse_chat_request

    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    assert chunks                       # 以错误帧收尾，不是静默断开
    assert [event["error_type"] for event in collector.events] == [
        "credential_unavailable"]


def test_dead_as_credit_switches_only_when_quota_proven_exhausted():
    """判据只有两条分支：探明耗尽 → CREDIT，其余 → DEAD（不猜）。"""
    from src.engine.executor import _dead_as_credit

    assert _dead_as_credit(quota_exhausted=True) is ErrKind.CREDIT
    assert _dead_as_credit(quota_exhausted=False) is ErrKind.DEAD


def test_quota_exhausted_is_three_state_and_tolerates_deleted_credential(repo):
    """`_quota_exhausted` 三态：未探测 ≠ 耗尽；探到 0 / health=-1 才算。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    executor = _exec_with_stats(repo, [], None)

    # 没探测过：未知，不能当「用完了」的证据（否则真坏的 AppKey 会被静默成等签到）
    assert executor._quota_exhausted(cid, "codebuddy") is False
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))
    assert executor._quota_exhausted(cid, "codebuddy") is False
    credentials.save_quota(cid, Quota(remaining=0, total=4100, probed_at=2))
    assert executor._quota_exhausted(cid, "codebuddy") is True
    # 总量缺失（上游没给分母）＝ `health == -1` 已耗尽
    credentials.save_quota(cid, Quota(remaining=None, total=None, probed_at=3))
    assert executor._quota_exhausted(cid, "codebuddy") is True
    # 凭证被并发删除（请求途中）：占位候选额度未知 → 不降级
    assert executor._quota_exhausted("cred_gone", "codebuddy") is False


async def test_dead_with_exhausted_quota_cools_instead_of_hard_disabling(repo):
    """额度已探明耗尽的 401 按 CREDIT 处理：不硬禁用，冷却到次日 04:00。

    回归 2026-11-02 officeace：三条凭证 `quota_remaining = 0 / quota_total =
    4100`，上游回 `401 APIG.1009 AppKey or AppSecret is invalid`（同一条错误
    也出现在模型列表接口上）。旧口径判 DEAD → 硬禁用 + 落
    `credential_unavailable`，面板读成「凭证不可用」→ 运维 revive 5 次 +
    OAuth 重登 1 次，401 照旧（积分是 0，重登无解）。判 CREDIT 后冷却到次日
    04:00 等签到恢复，凭证留在池子里。
    """
    from src.engine.scheduler import next_credit_reset

    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=0, total=4100,
                                      probed_at=int(time.time())))
    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    row = credentials.candidates()[0]
    assert row.disabled is False                      # 没被硬禁用
    assert row.cooling_until == next_credit_reset(int(time.time()))
    # 收尾行按**最后一次错误的真实归因**落：改判 CREDIT（额度耗尽）→ rate_limit，
    # 不再笼统 `no_healthy_credential`（见 `_exhaust_error_type`）。
    kinds = [event["error_type"] for event in collector.events]
    assert kinds == ["rate_limit"]
    assert "credential_unavailable" not in kinds


async def test_stream_dead_with_exhausted_quota_records_rate_limit(repo):
    """流式同样不因「额度耗尽的 401」硬禁用凭证（与尝试行同一判据）。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=0, total=4100,
                                      probed_at=int(time.time())))
    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector)
    from src.compat.openai.request import parse_chat_request

    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    assert chunks
    kinds = [event["error_type"] for event in collector.events]
    assert kinds == ["rate_limit"]
    assert credentials.candidates()[0].disabled is False


async def test_dead_probes_quota_now_when_local_evidence_is_stale(repo):
    """DEAD 且本地额度还是正数（证据陈旧）→ 现场复探一次再判。

    回归 2026-11-03 officeace：三条凭证 07:39/08:00/08:25 收到
    `401 APIG.1009`，401 前最后一次探额分别是 56.66 / 100 / 51.37（周期探额
    60 分钟一轮，重负载几分钟就烧光），`_dead_as_credit` 因证据为「正数」
    收不了口 → 硬禁用 + `credential_unavailable`，只能人工 revive。
    现场复探得 0 → 改判 CREDIT，凭证留在池子里等次日签到。
    """
    from src.engine.scheduler import next_credit_reset
    from src.request_context import get_credential_id

    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=56.66, total=4100, probed_at=1))
    seen: list[str | None] = []

    async def probe(_data):
        # 复探必须走该凭证自己的出口（一号一出口）
        seen.append(get_credential_id())
        return Quota(remaining=0, total=4100, probed_at=int(time.time()))

    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector, probe=probe)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    assert seen == [cid]                       # 复探在凭证作用域内执行
    row = credentials.candidates()[0]
    assert row.disabled is False
    assert row.cooling_until == next_credit_reset(int(time.time()))
    assert row.quota_remaining == 0            # 新鲜证据已写回
    assert "credential_unavailable" not in [
        event["error_type"] for event in collector.events]


async def test_dead_probe_keeps_dead_when_quota_still_positive(repo):
    """复探仍是正数 → AppKey 真坏了，保持 DEAD（不静默成「等签到」）。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))

    async def probe(_data):
        return Quota(remaining=100, total=4100, probed_at=int(time.time()))

    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector, probe=probe)
    from src.compat.openai.request import parse_chat_request

    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    assert chunks
    assert credentials.candidates()[0].disabled is True
    assert "credential_unavailable" in [
        event["error_type"] for event in collector.events]


async def test_dead_probe_failure_keeps_dead_and_keeps_known_quota(repo):
    """复探抛错 / 探测失败 / 无探测能力 / 凭证已删 → 一律保持 DEAD。

    未知不等于耗尽：宁可硬禁用一条额度不明的凭证，也不能把「AppKey 真坏了」
    静默成「等签到」。探测失败也不写库——一次网络抖动不该把已探明的正数抹成未知。
    """
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))

    async def boom(_data):
        raise RuntimeError("upstream down")

    async def failed(_data):
        return Quota(probe_failed=True, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=boom)
    assert await executor._credit_if_exhausted(ErrKind.DEAD, cid,
                                               "codebuddy") is ErrKind.DEAD
    # 探测失败：额度保持上次已知值（不被抹成未知）
    executor = _exec_with_stats(repo, [], None, probe=failed)
    assert await executor._credit_if_exhausted(ErrKind.DEAD, cid,
                                               "codebuddy") is ErrKind.DEAD
    assert credentials.candidates()[0].quota_remaining == 100
    # provider 没有 probe_quota（zen / kilo 之外的自定义装配）
    executor = _exec_with_stats(repo, [], None)
    assert await executor._credit_if_exhausted(ErrKind.DEAD, cid,
                                               "codebuddy") is ErrKind.DEAD
    # 凭证在请求途中被并发删除：取不到明文，不能凭空探一个不存在的号
    executor = _exec_with_stats(repo, [], None, probe=failed)
    assert await executor._credit_if_exhausted(
        ErrKind.DEAD, "cred_gone", "codebuddy") is ErrKind.DEAD


async def test_dead_session_revoked_skips_quota_probe(repo):
    """上游明确说会话已撤销时，不再现场复探额度（只会再撞一次 401）。"""
    from src.provider.base import UpstreamHTTPError

    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))
    calls: list[int] = []

    async def probe(_data):
        calls.append(1)
        return Quota(remaining=100, total=4100, probed_at=int(time.time()))

    error = UpstreamHTTPError(
        401, b"<html/>",
        www_authenticate=(
            'Bearer realm="copilot", error="invalid_token", '
            'error_description="Session has been revoked, please login again"'))
    executor = _exec_with_stats(repo, [], None, probe=probe)
    assert await executor._credit_if_exhausted(
        ErrKind.DEAD, cid, "codebuddy", error=error) is ErrKind.DEAD
    assert calls == []


async def test_dead_probe_is_deduplicated_per_credential(repo):
    """同号并发 401 共用一次复探：积分烧光时同一账号会同时收到多个 401。

    不去重就是对着同一账号并发打 N 次订阅接口——正是最容易触发上游风控的形态。
    复探结论为 DEAD 时也必须去重（结论相同，重复探测毫无收益）。
    """
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))
    calls: list[dict] = []

    async def probe(_data):
        calls.append({})
        return Quota(remaining=100, total=4100, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=probe)
    for _ in range(3):
        assert await executor._credit_if_exhausted(
            ErrKind.DEAD, cid, "codebuddy") is ErrKind.DEAD
    assert len(calls) == 1                   # 三次 401 只探一次


async def test_dead_probe_cache_expires(repo):
    """去重窗口过后重新探测：额度会随签到恢复，结论不能永久缓存。"""
    from src.engine import executor as executor_module

    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=100, total=4100, probed_at=1))
    calls: list[dict] = []

    async def probe(_data):
        calls.append({})
        return Quota(remaining=100, total=4100, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=probe)
    await executor._credit_if_exhausted(ErrKind.DEAD, cid, "codebuddy")
    # 把缓存时刻拨到窗口之外（等价于「上一次复探已过 TTL」）
    executor._dead_quota_probes[cid] = (
        time.monotonic() - executor_module.DEAD_QUOTA_PROBE_TTL_SECONDS - 1, False)
    await executor._credit_if_exhausted(ErrKind.DEAD, cid, "codebuddy")
    assert len(calls) == 2


async def test_credit_if_exhausted_short_circuits_non_dead_and_known_exhaustion(repo):
    """非 DEAD 与「本地已探明耗尽」都不出网：复探只为补陈旧的额度证据。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    calls: list[dict] = []

    async def probe(_data):
        calls.append({})
        return Quota(remaining=0, total=4100, probed_at=1)

    executor = _exec_with_stats(repo, [], None, probe=probe)
    # 非 DEAD：原样返回，连候选都不查（其它分类的冷却口径不受影响）
    assert await executor._credit_if_exhausted(ErrKind.SOFT, cid,
                                               "codebuddy") is ErrKind.SOFT
    assert await executor._credit_if_exhausted(None, cid, "codebuddy") is None
    assert calls == []
    # 本地已探明耗尽：直接降级，不再出网
    credentials.save_quota(cid, Quota(remaining=0, total=4100, probed_at=1))
    assert await executor._credit_if_exhausted(ErrKind.DEAD, cid,
                                               "codebuddy") is ErrKind.CREDIT
    assert calls == []


async def test_codearts_invalid_probes_quota_and_turns_credit_when_drained(repo):
    """#352：codearts 无余额字段，400/INVALID 可能就是积分耗尽 → 现场复探。

    复探为 0 → 升级 CREDIT（冷却到次日 04:00，写回 quota_remaining=0），
    不再当作「请求无效」跳过上游后反复撞。
    """
    credentials, _db = repo
    cid = credentials.add(provider="codearts",
                          credential_data={"ak": "a", "sk": "b"})
    credentials.save_quota(cid, Quota(remaining=1000, total=1000, probed_at=1))
    calls: list[int] = []

    async def probe(_data):
        calls.append(1)
        return Quota(remaining=0, total=1000, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=probe, provider_id="codearts")
    assert await executor._credit_if_exhausted(
        ErrKind.INVALID, cid, "codearts") is ErrKind.CREDIT
    assert len(calls) == 1
    assert credentials.candidates()[0].quota_remaining == 0


async def test_codearts_invalid_keeps_invalid_when_quota_still_positive(repo):
    """复探仍是正数 → 真的只是请求无效，保持 INVALID（不误冷却）。"""
    credentials, _db = repo
    cid = credentials.add(provider="codearts",
                          credential_data={"ak": "a", "sk": "b"})
    credentials.save_quota(cid, Quota(remaining=1000, total=1000, probed_at=1))

    async def probe(_data):
        return Quota(remaining=1000, total=1000, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=probe, provider_id="codearts")
    assert await executor._credit_if_exhausted(
        ErrKind.INVALID, cid, "codearts") is ErrKind.INVALID


async def test_other_provider_invalid_does_not_probe(repo):
    """非「无余额字段」渠道的 INVALID 不出网探额（只 codearts 需要，#352）。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    calls: list[int] = []

    async def probe(_data):
        calls.append(1)
        return Quota(remaining=0, total=0, probed_at=int(time.time()))

    executor = _exec_with_stats(repo, [], None, probe=probe)
    assert await executor._credit_if_exhausted(
        ErrKind.INVALID, cid, "codebuddy") is ErrKind.INVALID
    assert calls == []


def test_live_quota_probe_applies_scope():
    """只有 codearts 的 INVALID/PLAN/CREDIT 触发现场复探。"""
    from src.engine.executor import _live_quota_probe_applies

    assert _live_quota_probe_applies("codearts", ErrKind.INVALID)
    assert _live_quota_probe_applies("codearts", ErrKind.PLAN)
    assert _live_quota_probe_applies("codearts", ErrKind.CREDIT)
    assert not _live_quota_probe_applies("codearts", ErrKind.SOFT)
    assert not _live_quota_probe_applies("codearts", ErrKind.BLOCKED)
    assert not _live_quota_probe_applies("codearts", None)
    assert not _live_quota_probe_applies("codebuddy", ErrKind.INVALID)


async def test_stream_dead_with_stale_quota_probes_and_records_rate_limit(repo):
    """流式同判据：证据陈旧时先复探，收尾行按复探结果记 rate_limit。"""
    credentials, _db = repo
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": "t"})
    credentials.save_quota(cid, Quota(remaining=51.37, total=4100, probed_at=1))

    async def probe(_data):
        return Quota(remaining=0, total=4100, probed_at=int(time.time()))

    collector = RecordingCollector()

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    executor = _exec_with_stats(repo, [[Dead()]], collector, probe=probe)
    from src.compat.openai.request import parse_chat_request

    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    assert chunks
    kinds = [event["error_type"] for event in collector.events]
    assert kinds == ["rate_limit"]
    assert credentials.candidates()[0].disabled is False


def test_stream_error_type_follows_quota_evidence_on_dead():
    """收尾行与尝试行同判据：额度耗尽的 DEAD 记 rate_limit，否则 credential_unavailable。

    两侧不一致会让同一次请求出现「尝试行说凭证失效、收尾行说额度耗尽」的矛盾
    （见 `_dead_as_credit`）。
    """
    from src.engine.executor import _stream_error_type

    class Dead(Exception):
        def kind(self):
            return ErrKind.DEAD

    assert _stream_error_type(Dead(), quota_exhausted=True) == "rate_limit"
    assert _stream_error_type(Dead(), quota_exhausted=False) == "credential_unavailable"


async def test_soft_error_does_not_record_attribution_row(repo):
    """SOFT 等其它分类不落尝试级明细：一次请求可能触发多次，落行会灌满噪声。

    它们的失败仍由轮换耗尽时的收尾行覆盖（见上一个用例的末尾断言）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Soft(Exception):
        def kind(self):
            return ErrKind.SOFT

    executor = _exec_with_stats(repo, [[Soft()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    kinds = [event["error_type"] for event in collector.events]
    assert "upstream_error" not in kinds       # 尝试级不落行
    # 收尾行按最后一次错误类型落：SOFT（限流）→ rate_limit
    assert kinds[-1] == "rate_limit"


def test_error_detail_includes_exception_class_for_empty_message():
    """日志要能分辨传输异常的种类：httpx 的读超时 / 写超时 `str()` 常为空串。

    实测 2026-10-23 codebuddy_intl 两次 158s/162s 的 SOFT 错误日志只剩
    「kind=soft）: 」，分不清读断、写超时还是连接重置。
    """
    from src.engine.executor import _error_detail

    class Blank(Exception):
        pass

    assert _error_detail(Blank()) == "Blank"          # 空消息只给类名
    assert _error_detail(ValueError("boom")) == "ValueError: boom"
    assert _error_detail(None) == "-"


def test_payload_input_estimate_counts_messages_only():
    """估算只数 messages：空 / 非 list / 零估算返回 None，不把 0 当分母。"""
    from src.engine.executor import _payload_input_estimate

    assert _payload_input_estimate(None) is None
    assert _payload_input_estimate({}) is None
    assert _payload_input_estimate({"messages": "x"}) is None
    assert _payload_input_estimate({"messages": []}) is None
    assert _payload_input_estimate({"messages": [{"role": "user", "content": ""}]}) is None
    value = _payload_input_estimate(
        {"messages": [{"role": "user", "content": "中" * 10}]})
    assert value == pytest.approx(10.0)


async def test_success_rows_record_input_estimate_for_calibration(repo):
    """成功 / 空输出 / 断开三条落库路径都带出站输入估算（issue #331 数据源）。"""
    from src.compat.openai.request import parse_chat_request
    from src.provider.base import Event, EventKind, Usage

    messages = [{"role": "user", "content": "中" * 10}]
    request = parse_chat_request({"messages": messages, "stream": True})
    expected = pytest.approx(10.0)

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="hi"),
                Event(kind=EventKind.USAGE, usage=Usage(11, 22, 3)),
                Event(kind=EventKind.FINISH, finish_reason="stop")]], collector)
    chunks = [frame async for frame in executor.stream(request, username="alice")]
    assert chunks
    assert collector.events[-1]["input_tokens_estimate"] == expected

    # 非流式成功路径同样带出
    collector.events.clear()
    executor = _exec_with_stats(
        repo, [[Event(kind=EventKind.CONTENT, content="hi"),
                Event(kind=EventKind.USAGE, usage=Usage(11, 22, 3)),
                Event(kind=EventKind.FINISH, finish_reason="stop")]], collector)
    nonstream = parse_chat_request({"messages": messages})
    await executor.complete(nonstream, username="alice")
    assert collector.events[-1]["input_tokens_estimate"] == expected


def test_usage_field_tolerates_missing_usage():
    from src.engine.executor import _usage_field

    assert _usage_field(None, "input_tokens") is None
    assert _usage_field(Usage(5, 6, 7), "output_tokens") == 6
    assert _usage_field(Usage(), "credit") is None

async def test_plan_error_records_rate_limit_error_type(repo):
    """权益耗尽 → 统计记为 rate_limit（受控错误类型白名单内）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Plan(Exception):
        def __init__(self) -> None:
            super().__init__("plan exhausted")

        def kind(self):
            return ErrKind.PLAN

    executor = _exec_with_stats(repo, [[Plan()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "rate_limit"
    assert credentials.candidates()[0].cooling_until is not None


async def test_blocked_error_records_model_not_found(repo):
    """上游说「没这个模型」→ 统计记 `model_not_found`（不是「请求无效」）。

    实测 2026-10-26 officeAce `deepseek-v4.1-flash-1017` 404
    `ModelArts.81009`：归到 `invalid_request` 时归因面板显示「请求无效」，
    读起来像客户端参数写错了，实际是上游把该模型下架了。

    走流式路径且轮换预算用尽（`max_rotate=1`）：那一行是**尝试级**归因，
    类型取自最后一次上游错误的分类（`_stream_error_type`）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Blocked(Exception):
        def __init__(self) -> None:
            super().__init__("model not registered")

        def kind(self):
            return ErrKind.BLOCKED

    executor = _exec_with_stats(repo, [[Blocked()]], collector, max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True})):
        pass
    kinds = [event["error_type"] for event in collector.events]
    assert "model_not_found" in kinds
    assert "invalid_request" not in kinds
    # 模型级负缓存照写（只锁这一个模型，不牵连整条凭证）
    assert _db.connect().execute(
        "SELECT COUNT(*) FROM credential_model_cooldowns").fetchone()[0] == 1


async def test_blocked_exhaustion_still_records_model_unavailable(repo):
    """轮换耗尽时的收尾行仍是 `model_unavailable`（口径不变）。

    「上游没这个模型」与「这个模型现在全都不可用」是两件事：前者是尝试级
    归因（`model_not_found`），后者是收尾行（`model_unavailable`）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Blocked(Exception):
        def kind(self):
            return ErrKind.BLOCKED

    executor = _exec_with_stats(repo, [[Blocked()]], collector)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "model_unavailable"

async def test_context_overflow_exhaustion_records_context_overflow(repo):
    """上下文超限（11115 / ErrKind.CONTEXT）轮换耗尽 → 归因记 context_overflow。

    处置同请求级错误（不冷却、只换号），但统计不能混进「请求无效」——否则
    运维会去查参数写法，实际动作是「精简上下文 / 换长窗口模型」。收尾行取
    最后一次错误的真实归因（`_exhaust_error_type`）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Context(Exception):
        def kind(self):
            return ErrKind.CONTEXT

    executor = _exec_with_stats(repo, [[Context()]], collector, max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "context_overflow"
    # 零动作：不冷却凭证
    assert credentials.candidates()[0].cooling_until is None


async def test_capability_rejection_skips_provider_and_records_model_capability(repo):
    """模型能力不匹配（001001020 / ErrKind.CAPABILITY）→ 跳过整个上游 + 400。

    换号无用（同渠道每个号都回同一条），所以走 REJECT_KINDS 分支：记一条
    `model_capability` 尝试行后 `_skip_provider`，全部拒绝时抛 400。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Capability(Exception):
        def kind(self):
            return ErrKind.CAPABILITY

    executor = _exec_with_stats(repo, [[Capability()]], collector)
    from src.compat.openai.request import InvalidRequest as OpenAIInvalidRequest
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(OpenAIInvalidRequest):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert [event["error_type"] for event in collector.events] == ["model_capability"]
    assert credentials.candidates()[0].cooling_until is None


async def test_transport_timeout_exhaustion_records_upstream_timeout(repo):
    """链路层瞬态（httpx.TransportError）耗尽 → upstream_timeout，不是 rate_limit。

    SOFT 同时承载「上游限流」与「链路超时」，两者动作相反（等额度 vs 查代理）：
    `_failure_type` 先按异常类型兜住传输异常，不能落成「额度耗尽」。
    """
    import httpx

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    executor = _exec_with_stats(repo, [[httpx.ConnectTimeout("boom")]], collector,
                                max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "upstream_timeout"


async def test_dns_connect_error_records_network_error_and_does_not_cool(repo):
    """DNS 解析失败（ConnectError）→ network_error，且不冷却凭证。

    这是本机代理/DNS 的问题，不是账号额度或上游限流。若按 SOFT 冷却，一次
    睡眠唤醒后的解析失败会把同渠道所有健康号短冷却成「无可用凭证」。
    """
    import httpx

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    executor = _exec_with_stats(
        repo, [[httpx.ConnectError("[Errno 8] nodename nor servname provided")]],
        collector, max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert collector.events[-1]["error_type"] == "network_error"
    assert credentials.candidates()[0].cooling_until is None


async def test_stream_plan_error_records_failure(repo):
    """流式路径的权益耗尽同样要落统计。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class Plan(Exception):
        def __init__(self) -> None:
            super().__init__("plan exhausted")

        def kind(self):
            return ErrKind.PLAN

    executor = _exec_with_stats(repo, [[Plan()]], collector, max_rotate=1)
    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="carol"):
        pass
    assert collector.events[-1]["ok"] is False
    assert collector.events[-1]["username"] == "carol"

async def test_stream_inline_request_error_records_real_type(repo):
    """流内业务错误（HTTP 200 内嵌 error 帧）要落**真实**类型而非 upstream_protocol。

    回归 CodeArts「渠道响应异常」：业务错误内嵌在 200 的 SSE 里，
    executor 存成 `UpstreamStreamError`，而该异常此前没有 `.kind()`，
    分类器兜底成 `upstream_protocol`。REQUEST 类还不应冷却/累计凭证。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [[
        Event(kind=EventKind.ERROR, error_code=406,
              error_message="The request model is not multimodal",
              error_kind=ErrKind.REQUEST)]], collector, max_rotate=1)

    from src.compat.openai.request import parse_chat_request

    async for _ in executor.stream(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True}),
            username="dave"):
        pass
    assert collector.events[-1]["error_type"] == "invalid_request"
    assert collector.events[-1]["error_type"] != "upstream_protocol"
    # 请求侧错误不是凭证的错：不冷却、不累计
    assert credentials.candidates()[0].cooling_until is None

async def test_complete_inline_request_error_records_real_type(repo):
    """非流式路径同口径：`aggregate()` 抛出的流内错误也带真实分类。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    executor = _exec_with_stats(repo, [[
        Event(kind=EventKind.ERROR, error_code=406,
              error_message="The request model is not multimodal",
              error_kind=ErrKind.REQUEST)]], collector, max_rotate=1)

    from src.compat.openai.request import parse_chat_request

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}), username="erin")
    assert collector.events[-1]["error_type"] == "invalid_request"
    assert credentials.candidates()[0].cooling_until is None

async def test_stream_inband_endpoint_skips_channel_without_cooling(repo):
    """流内 4011（端点级限流）：跳过整个渠道、零账号惩罚、错误单列 endpoint。

    issue #205 的实际形态：一条请求把 6 个号挨个撞一遍、全 4011，按 OTHER 累计
    3 次就把整池锁 10min。正确处置是「命中即跳过该渠道」且不写任何冷却。
    """
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="trae", credential_data={"accessToken": "b"})
    collector = RecordingCollector()
    limited = Event(kind=EventKind.ERROR, error_kind=ErrKind.ENDPOINT,
                    error_code=4011,
                    error_message="We're sorry, your requests have exceeded the rate limit.")

    class Inband:
        id = "trae"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Inband.calls += 1
            yield limited

    executor = Executor(ExecutorDeps(
        providers={"trae": Inband()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))

    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]

    assert Inband.calls == 1                  # 同渠道第二个号没有被拿去撞
    assert b"endpoint is rate limiting" in chunks[-1]
    # 零惩罚：两个号都没有冷却
    assert [c.cooling_until for c in credentials.candidates()] == [None, None]
    assert [event["error_type"] for event in collector.events] == [
        "endpoint_rate_limited"]


async def test_stream_http_endpoint_skips_channel_without_cooling(repo):
    """HTTP 形态的端点级限流：与流内事件同一处置（跳过渠道 + 零惩罚）。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="trae", credential_data={"accessToken": "b"})
    collector = RecordingCollector()

    class HttpLimited(Exception):
        status = 429
        error_code = 4011

        def kind(self):
            return ErrKind.ENDPOINT

    class Boom:
        id = "trae"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Boom.calls += 1
            raise HttpLimited("rate limit")
            yield  # pragma: no cover - 抛错后不可达，保持异步生成器形态

    executor = Executor(ExecutorDeps(
        providers={"trae": Boom()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]

    assert chunks
    assert Boom.calls == 1
    assert [c.cooling_until for c in credentials.candidates()] == [None, None]
    assert [event["error_type"] for event in collector.events] == [
        "endpoint_rate_limited"]


async def test_complete_inband_endpoint_skips_channel_without_cooling(repo):
    """非流式聚合遇到流内 4011：同样跳过渠道、零惩罚、单列 endpoint。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="trae", credential_data={"accessToken": "b"})
    collector = RecordingCollector()
    limited = Event(kind=EventKind.ERROR, error_kind=ErrKind.ENDPOINT,
                    error_code=4011, error_message="rate limit")

    class Inband:
        id = "trae"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Inband.calls += 1
            yield limited

    executor = Executor(ExecutorDeps(
        providers={"trae": Inband()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))

    with pytest.raises(NoHealthyCredential) as caught:
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    assert Inband.calls == 1
    assert "endpoint is rate limiting" in str(caught.value)
    assert [c.cooling_until for c in credentials.candidates()] == [None, None]
    assert [event["error_type"] for event in collector.events] == [
        "endpoint_rate_limited"]


async def test_complete_http_endpoint_skips_channel_without_cooling(repo):
    """非流式 HTTP 形态的端点级限流：同样跳过渠道、零惩罚。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="trae", credential_data={"accessToken": "b"})
    collector = RecordingCollector()

    class HttpLimited(Exception):
        status = 429
        error_code = 4011

        def kind(self):
            return ErrKind.ENDPOINT

    class Boom:
        id = "trae"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Boom.calls += 1
            raise HttpLimited("rate limit")
            yield  # pragma: no cover - 抛错后不可达，保持异步生成器形态

    executor = Executor(ExecutorDeps(
        providers={"trae": Boom()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))

    with pytest.raises(NoHealthyCredential) as caught:
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    assert Boom.calls == 1
    assert "endpoint is rate limiting" in str(caught.value)
    assert [c.cooling_until for c in credentials.candidates()] == [None, None]
    assert [event["error_type"] for event in collector.events] == [
        "endpoint_rate_limited"]


_ROUTE_SITES = ("stream-inband", "stream-http", "complete-inband", "complete-http")


class _KindHTTPError(Exception):
    """带 `kind()` 的上游异常替身：引擎按它分类，不需要真 HTTP 响应。"""

    status = 429

    def __init__(self, kind: ErrKind, message: str) -> None:
        super().__init__(message)
        self._kind = kind

    def kind(self) -> ErrKind:
        return self._kind


@pytest.mark.parametrize("site", _ROUTE_SITES)
@pytest.mark.parametrize("kind,error_type,cooled", [
    (ErrKind.ENDPOINT, "endpoint_rate_limited", 0),
    (ErrKind.RESTRICTED, "account_restricted", 1),
])
async def test_every_routing_site_shares_one_kind_disposition(
        repo, monkeypatch, site, kind, error_type, cooled):
    """四个调用点（流式/非流式 × 流内事件/HTTP 异常）必须共用 `_route_kind`。

    这段处置曾经逐字抄了四份：改端点限流口径（落 usage_events、改跳过粒度）
    时很容易只改一处，其余三处静默沿用旧口径且原用例全绿。本用例对每个
    调用点断言同一组可观察结果（入口被调用一次、渠道内第二个号没被打、
    错误类型、冷却条数），任一处漏改即红灯。

    `cooled` = 触发号被冷却的条数：RESTRICTED 罚号 1 条，ENDPOINT 零惩罚。
    """
    from src.compat.openai.request import parse_chat_request
    from src.engine import executor as executor_module
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="trae", credential_data={"accessToken": "b"})
    collector = RecordingCollector()
    provider_calls: list[int] = []
    failure: Event | Exception = (
        Event(kind=EventKind.ERROR, error_kind=kind, error_code=4011,
              error_message="rate limit")
        if site.endswith("inband") else _KindHTTPError(kind, "rate limit"))

    class Provider:
        id = "trae"

        async def stream_chat(self, _data, _payload, _model):
            provider_calls.append(1)
            if isinstance(failure, Exception):
                raise failure
            yield failure
            # 抛错路径不可达，这里只为保持异步生成器形态
            yield failure  # pragma: no cover

    # 入口探针：钉住「四个调用点都只经由这一份实现」，顺带记录返回的
    # last_kind / last_error——调用方必须原样读 `routing.last_error`，
    # 不得就地重建（流式信封路径曾经自己 `UpstreamStreamError(event)`）
    routed: list[tuple[ErrKind, ErrKind]] = []
    routed_errors: list[Exception] = []
    original = executor_module._route_kind

    def spy(kind_arg: ErrKind, **kwargs):
        outcome = original(kind_arg, **kwargs)
        assert outcome is not None
        routed.append((kind_arg, outcome.last_kind))
        routed_errors.append(outcome.last_error)
        return outcome

    monkeypatch.setattr(executor_module, "_route_kind", spy)

    executor = Executor(ExecutorDeps(
        providers={"trae": Provider()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    request = {"messages": [{"role": "user", "content": "hi"}]}
    if site.startswith("stream"):
        chunks = [chunk async for chunk in executor.stream(parse_chat_request(
            {**request, "stream": True}))]
        assert chunks                    # 以错误帧收尾，不是静默断开
    else:
        with pytest.raises(NoHealthyCredential):
            await executor.complete(parse_chat_request(request))

    assert routed == [(kind, kind)]      # 单入口处置，last_kind 原样透出
    assert len(provider_calls) == 1      # 跳过整个渠道：第二个号没被拿去撞
    assert [e["error_type"] for e in collector.events] == [error_type]
    cooling = [c for c in credentials.candidates() if c.cooling_until is not None]
    assert len(cooling) == cooled

    # 包装职责在 `_route_kind`：流式信封在这里变成 `UpstreamStreamError`，
    # 异常原样透出；调用点直接读 `routing.last_error`，两处必须同源。
    from src.compat.openai.errors import UpstreamStreamError

    assert len(routed_errors) == 1
    latest = routed_errors[0]
    if isinstance(failure, Event):
        assert isinstance(latest, UpstreamStreamError)
        assert latest.event is failure
        assert str(latest) == str(UpstreamStreamError(failure))
    else:
        assert latest is failure      # 异常不包第二层


def test_route_kind_wraps_stream_event_and_passes_exception_through(repo):
    """`_route_kind` 的 error 形参同时接受异常与流式事件，包装结果唯一。

    流式事件不是 `Exception`：注解写实为 `Exception | Event`，包装由本函数
    负责（`UpstreamStreamError(event)`，构造方式与原调用点就地重建一致，
    `last_error` 与交给 `_handle_*` 的是同一个对象）。
    """
    from src.compat.openai.errors import UpstreamStreamError
    from src.engine.executor import Executor, ExecutorDeps, _route_kind
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    event = Event(kind=EventKind.ERROR, error_kind=ErrKind.RESTRICTED,
                  error_code=11140, error_message="restricted")
    executor = Executor(ExecutorDeps(
        providers={}, credentials=credentials, scheduler=Scheduler(),
        default_model="glm-5.2"))
    kwargs = {
        "executor": executor, "provider_id": "trae",
        "credential_id": credentials.candidates()[0].credential_id,
        "model": "glm-5.2", "username": "u", "started": 0.0,
        "attributed": False, "tried": set(),
    }

    by_event = _route_kind(ErrKind.ENDPOINT, error=event, **kwargs)
    by_exception = _route_kind(ErrKind.ENDPOINT,
                               error=RuntimeError("boom"), **kwargs)

    assert by_event is not None and by_exception is not None
    # 流式事件 → 统一包装；异常 → 原样透出（不包第二层）
    assert isinstance(by_event.last_error, UpstreamStreamError)
    assert by_event.last_error.event is event
    assert str(by_event.last_error) == str(UpstreamStreamError(event))
    assert type(by_exception.last_error) is RuntimeError


def test_endpoint_limited_helpers_ignore_errors_without_kind():
    """`_endpoint_limited` 走可选 `kind()` 协议：不实现 / 自己抛错都当「不是」。

    `_unavailable_text` 会在任何耗尽请求上调用它，不能让一个坏 `kind()` 把
    收尾文案变成异常。
    """
    from src.engine.executor import _endpoint_limited, _endpoint_limited_message

    assert _endpoint_limited(None) is False
    assert _endpoint_limited(RuntimeError("boom")) is False

    class BadKind(Exception):
        def kind(self):
            raise RuntimeError("bad kind")

    assert _endpoint_limited(BadKind()) is False
    # 无 last_error 时文案不带冒号细节（与 `_unavailable_message` 同口径）
    assert _endpoint_limited_message(None).endswith("another provider)")
    # 受控标识：只给业务码，不回显上游正文
    assert "upstream code 4011" in _endpoint_limited_message(
        type("WithCode", (Exception,), {"error_code": 4011})("body-secret"))
    assert "body-secret" not in _endpoint_limited_message(
        type("WithCode", (Exception,), {"error_code": 4011})("body-secret"))


async def test_restricted_11140_cools_account_and_skips_channel(repo):
    """403/11140（账号被上游限制）：2h 账号级冷却 + 跳过该渠道，不换号去撞。

    与 DEAD 的关键差别：**不写 disabled**——禁用是不可逆的人工状态，而这类限制
    由上游自行解除（maiphucgiang/codebuddy2api、magpie、10router 的处理一致：
    本地无解，等恢复或换号）；且同渠道其余凭证一次都不打，逐个号换着撞只会
    在上游多留风控记录（实测一次请求连打 3 个号全 403，新号 3 分钟就被封）。
    """
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import RESTRICTED_COOLDOWN_SECONDS, Scheduler
    from src.provider.codebuddy import events as cb_events
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})
    collector = RecordingCollector()
    body = (b'{"code":11140,"msg":"request illegal",'
            b'"displayMsg":{"en":"Your account has been restricted due to unusual activity"}}')

    class Restricted:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Restricted.calls += 1
            raise UpstreamHTTPError(403, body)
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

        def disabled_reason(self, raw: bytes,
                            www_authenticate: str | None = None) -> str:
            # `www_authenticate` 由 executor 统一传入；本用例只看 body
            return cb_events.disabled_reason(raw)

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Restricted()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))

    started = int(time.time())
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    assert Restricted.calls == 1            # 同渠道其余号没有被拿去撞
    assert [event["error_type"] for event in collector.events] == ["account_restricted"]
    rows = db.connect().execute(
        "SELECT disabled, cooling_until FROM credentials").fetchall()
    assert all(row["disabled"] == 0 for row in rows)     # 不禁用，等上游解除
    cooled = [row["cooling_until"] for row in rows if row["cooling_until"] is not None]
    # 第一次命中只冷却触发的那个号（渠道级暂停要窗口内第二次命中才升级）
    assert len(cooled) == 1
    assert started + RESTRICTED_COOLDOWN_SECONDS - 60 <= cooled[0] \
        <= started + RESTRICTED_COOLDOWN_SECONDS + 60


async def test_restricted_burst_pauses_whole_provider(repo):
    """窗口内第二次命中受限 → 整渠道暂停 24h，剩余号不再被逐个拿去撞。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import (
        RESTRICTED_PROVIDER_PAUSE_SECONDS,
        Executor,
        ExecutorDeps,
    )
    from src.engine.scheduler import Scheduler
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})

    class Restricted:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Restricted.calls += 1
            raise UpstreamHTTPError(403, b'{"code":11140}')
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Restricted()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=RecordingCollector()))
    request = {"messages": [{"role": "user", "content": "hi"}]}

    started = int(time.time())
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(request))
    assert Restricted.calls == 1            # 第一次：只冷却触发的号
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(request))
    assert Restricted.calls == 2            # 第二次命中另一个号 → 触发升级

    rows = db.connect().execute(
        "SELECT cooling_until FROM credentials").fetchall()
    assert all(row["cooling_until"] is not None for row in rows)
    for row in rows:
        assert started + RESTRICTED_PROVIDER_PAUSE_SECONDS - 60 \
            <= row["cooling_until"] <= started + RESTRICTED_PROVIDER_PAUSE_SECONDS + 60


async def test_dead_unrecognised_403_keeps_session_dead(repo):
    """provider 认不出的 403（没有可操作话术）回落 "session dead"，不写空串。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler
    from src.provider.codebuddy import events as cb_events
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, db = repo
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})

    class PlainDenied:
        id = "codebuddy"

        async def stream_chat(self, _data, _payload, _model):
            raise UpstreamHTTPError(403, b'{"code":403,"msg":"forbidden"}')
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

        def disabled_reason(self, raw: bytes,
                            www_authenticate: str | None = None) -> str:
            # `www_authenticate` 由 executor 统一传入；本用例只看 body
            return cb_events.disabled_reason(raw)

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": PlainDenied()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=RecordingCollector()))

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    row = db.connect().execute(
        "SELECT disabled_reason FROM credentials WHERE id = ?", (cid,)).fetchone()
    assert row["disabled_reason"] == "session dead"

async def test_dead_session_revoked_writes_header_reason(repo):
    """401 会话被撤销：落库原因取 WWW-Authenticate，而不是笼统 session dead。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler
    from src.provider.codebuddy import events as cb_events
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, db = repo
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    header = ('Bearer realm="copilot", error="invalid_token", '
              'error_description="Session has been revoked, please login again"')

    class Revoked:
        id = "codebuddy"

        async def stream_chat(self, _data, _payload, _model):
            raise UpstreamHTTPError(401, b"<html/>", www_authenticate=header)
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

        def disabled_reason(self, raw: bytes,
                            www_authenticate: str | None = None) -> str:
            return cb_events.disabled_reason(raw, www_authenticate)

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Revoked()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=RecordingCollector()))

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    row = db.connect().execute(
        "SELECT disabled_reason FROM credentials WHERE id = ?", (cid,)).fetchone()
    assert "Session has been revoked" in row["disabled_reason"]
    assert "反复重登无效" in row["disabled_reason"]


async def test_dead_http_error_without_provider_hint_keeps_session_dead(repo):
    """provider 没实现 disabled_reason 时：即使 HTTP 有 body 也回落默认文案。"""
    from src.compat.openai.request import parse_chat_request
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, db = repo
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    executor = _exec_with_stats(
        repo, [[UpstreamHTTPError(403, b'{"code":403,"msg":"forbidden"}')]],
        RecordingCollector())

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    row = db.connect().execute(
        "SELECT disabled_reason FROM credentials WHERE id = ?", (cid,)).fetchone()
    assert row["disabled_reason"] == "session dead"

async def test_stream_inband_restricted_skips_channel(repo):
    """流内 error 事件标了 RESTRICTED：同样跳过该渠道，不逐个号撞。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})
    collector = RecordingCollector()
    restricted = Event(kind=EventKind.ERROR, error_kind=ErrKind.RESTRICTED,
                       error_code=11140, error_message="request illegal")

    class Inband:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Inband.calls += 1
            yield restricted

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Inband()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]

    assert chunks                     # 以错误帧收尾，不是静默断开
    assert Inband.calls == 1          # 同渠道第二个号没有被拿去撞
    assert [event["error_type"] for event in collector.events] == ["account_restricted"]


async def test_stream_http_restricted_skips_channel(repo):
    """流式 HTTP 403/11140：与流内事件同一处置（跳过渠道 + account_restricted）。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler
    from src.provider.codebuddy.client import UpstreamHTTPError

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})
    collector = RecordingCollector()

    class HttpRestricted:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            HttpRestricted.calls += 1
            raise UpstreamHTTPError(403, b'{"code":11140}')
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": HttpRestricted()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    chunks = [chunk async for chunk in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]

    assert chunks
    assert HttpRestricted.calls == 1
    assert [event["error_type"] for event in collector.events] == ["account_restricted"]


async def test_complete_inband_restricted_skips_channel(repo):
    """非流式聚合遇到流内 RESTRICTED：同样跳过渠道，不重复落收尾行。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})
    collector = RecordingCollector()
    restricted = Event(kind=EventKind.ERROR, error_kind=ErrKind.RESTRICTED,
                       error_code=11140, error_message="request illegal")

    class Inband:
        id = "codebuddy"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Inband.calls += 1
            yield restricted

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Inband()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))

    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    assert Inband.calls == 1
    # 尝试行已归因，收尾行不再重复落（否则 requests 与 Key 日额度双计）
    assert [event["error_type"] for event in collector.events] == ["account_restricted"]


async def test_raccoon_200109_is_account_level_not_model_cooldown(repo):
    """小浣熊 200109（HTTP 429）必须走账号级风控，不是模型级 30min 限流。

    回归 2026-11-30 线上误判：报错体带 `"type":"rate_limit_error"`，旧的宽匹配
    `rate_limit` 把它判成 `CONCURRENCY` → 只锁那个模型 30min，冷却到期后同一
    账号又被连撞两次。正确处置是：跳过整个渠道、账号级冷却 3h 起（200109 档），
    且**不写 disabled**（上游会自行解除）。
    """
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import (
        RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS,
        Scheduler,
    )
    from src.provider.raccoon.client import UpstreamHTTPError

    credentials, db = repo
    credentials.add(provider="raccoon", credential_data={"access_token": "t"})
    credentials.add(provider="raccoon", credential_data={"access_token": "u"})
    collector = RecordingCollector()
    body = ('{"error":{"code":200109,"message":"检测到异常调用或非官方客户端访问，'
            '账号已临时限制使用","type":"rate_limit_error"}}').encode()

    class Blocked:
        id = "raccoon"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Blocked.calls += 1
            raise UpstreamHTTPError(429, body)
            yield  # pragma: no cover - 抛错后的不可达分支，只为保持异步生成器形态

    executor = Executor(ExecutorDeps(
        providers={"raccoon": Blocked()}, credentials=credentials,
        scheduler=Scheduler(), default_model="sn-glm-5-3", stats=collector))

    started = int(time.time())
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))

    # 跳过整个渠道：同渠道第二个号一次都没被打
    assert Blocked.calls == 1
    assert [event["error_type"] for event in collector.events] == ["account_restricted"]
    rows = db.connect().execute(
        "SELECT disabled, cooling_until, cooling_kind FROM credentials").fetchall()
    assert all(row["disabled"] == 0 for row in rows)     # 不禁用，等上游解除
    cooled = [row for row in rows if row["cooling_until"] is not None]
    assert len(cooled) == 1                              # 账号级，只锁触发那个号
    assert cooled[0]["cooling_kind"] == "restricted"
    assert started + RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS - 60 \
        <= cooled[0]["cooling_until"] \
        <= started + RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS + 60


def test_restricted_summary_never_echoes_upstream_body():
    """受限日志只打受控标识：业务码 → 状态码 → 异常类名，绝不含 body。

    上游 body 可能回显用户内容（`body_hint` 还会截取正文），打进日志等于把
    用户数据落到服务端日志里。
    """
    from src.engine.executor import _restricted_summary
    from src.provider.codebuddy.client import UpstreamHTTPError

    class NoCode(Exception):
        pass

    assert _restricted_summary(Event(kind=EventKind.ERROR, error_code=11140,
                                      error_message="secret user text")) == "code=11140"
    assert _restricted_summary(UpstreamHTTPError(403, b'{"code":11140}')) == "status=403"
    assert _restricted_summary(NoCode("secret")) == "kind=NoCode"
    # UpstreamStreamError 经 `.event` 取码（不是把异常描述打进日志）
    from src.compat.openai.errors import UpstreamStreamError
    wrapped = UpstreamStreamError(Event(kind=EventKind.ERROR, error_code=11140,
                                        error_message="secret user text"))
    assert _restricted_summary(wrapped) == "code=11140"


def test_restricted_burst_needs_two_distinct_credentials(repo):
    """同一个凭证重复中招不升级整渠道暂停：判据是「窗口内不同凭证数」。

    单号长冷却已经挡住重复撞，按命中次数升级等于让单一租户/单一凭证的两个
    连续请求把整渠道停掉（跨用户停服）。窗口过期后重新开窗，不累计上一轮。
    """
    from src.engine.executor import (
        RESTRICTED_BURST_WINDOW_SECONDS,
        Executor,
        ExecutorDeps,
    )
    from src.engine.scheduler import Scheduler

    credentials, db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "u"})

    executor = Executor(ExecutorDeps(
        providers={}, credentials=credentials, scheduler=Scheduler(),
        default_model="glm-5.2", stats=RecordingCollector()))

    def cooled():
        rows = db.connect().execute(
            "SELECT cooling_until FROM credentials").fetchall()
        return any(row["cooling_until"] is not None for row in rows)

    now = int(time.time())
    executor._pause_provider_on_burst("codebuddy", "c1")   # noqa: SLF001
    executor._pause_provider_on_burst("codebuddy", "c1")   # noqa: SLF001
    assert not cooled()                                    # 同号两次不升级

    # 窗口过期：上一轮的凭证集合清零，同号再来一次也不升级
    executor._restricted_hits["codebuddy"] = (            # noqa: SLF001
        now - RESTRICTED_BURST_WINDOW_SECONDS - 1, {"c1"})
    executor._pause_provider_on_burst("codebuddy", "c1")   # noqa: SLF001
    assert not cooled()

    # 第二个**不同**凭证在窗口内中招、且池里就这两个号 → 整渠道暂停，但不禁用
    executor._pause_provider_on_burst("codebuddy", "c2")   # noqa: SLF001
    rows = db.connect().execute(
        "SELECT disabled, cooling_until FROM credentials").fetchall()
    assert all(row["disabled"] == 0 for row in rows)       # 只冷却，不禁用
    assert all(now + 3600 <= row["cooling_until"] <= now + 24 * 3600 + 60
               for row in rows)


def test_restricted_burst_requires_whole_pool(repo):
    """3 个号只中 2 个不升级整渠道：还有健康号可用，停了等于一起闲置。

    2026-12-01 20:30/20:36 实测正是这种形态（3 个号中 2 个先后 200108，
    第三个号 3 秒后照常 200），旧规则（中 2 个即升级）把整渠道停了 24h。
    """
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, db = repo
    for token in ("t", "u", "v"):
        credentials.add(provider="raccoon", credential_data={"access_token": token})

    executor = Executor(ExecutorDeps(
        providers={}, credentials=credentials, scheduler=Scheduler(),
        default_model="glm-5.2", stats=RecordingCollector()))

    def cooled():
        rows = db.connect().execute(
            "SELECT cooling_until FROM credentials").fetchall()
        return any(row["cooling_until"] is not None for row in rows)

    executor._pause_provider_on_burst("raccoon", "c1")     # noqa: SLF001
    executor._pause_provider_on_burst("raccoon", "c2")     # noqa: SLF001
    assert not cooled()                                    # 2/3 不升级

    # 第三个号也中招（池内全中）→ 升级，且 raccoon 只停 1h
    executor._pause_provider_on_burst("raccoon", "c3")     # noqa: SLF001
    now = int(time.time())
    rows = db.connect().execute(
        "SELECT cooling_until FROM credentials").fetchall()
    assert all(now + 3500 <= row["cooling_until"] <= now + 3660 for row in rows)


def test_restricted_burst_skips_when_pool_unreadable(repo):
    """读不到池子时不升级：误停整渠道比少停一次的代价大得多。"""
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})

    class BrokenCredentials:
        """本用例只用到 `candidates`；其余方法由 ExecutorDeps 类型约束占位。"""

        def candidates(self, *args, **kwargs):
            raise RuntimeError("db gone")

        def __getattr__(self, name):
            raise AssertionError(f"unexpected attribute {name}")

    executor = Executor(ExecutorDeps(
        providers={}, credentials=BrokenCredentials(), scheduler=Scheduler(),
        default_model="glm-5.2", stats=RecordingCollector()))

    executor._pause_provider_on_burst("codebuddy", "c1")   # noqa: SLF001
    executor._pause_provider_on_burst("codebuddy", "c2")   # noqa: SLF001
    rows = db.connect().execute(
        "SELECT cooling_until FROM credentials").fetchall()
    assert all(row["cooling_until"] is None for row in rows)


# ---------------------------------------------------- 零输出假成功（empty_output）


async def test_stream_empty_output_retries_then_records_failure(repo):
    """上游收下请求、走到 FINISH 却零输出：同号重试一次，仍空则记失败。

    修复前这类响应落成 `ok=True`：健康度不降、成功率虚高，客户端只看到空
    回复却没有任何可观测痕迹（`10router` `861c6660` 同一现象）。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, empty], collector)

    from src.compat.openai.request import parse_chat_request

    chunks = [c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))]
    # 客户端仍拿到合法收尾帧（不改响应形状），但统计必须记失败
    assert b"[DONE]" in b"".join(chunks)
    recorded = [e for e in collector.events if e["error_type"] == "empty_output"]
    assert len(recorded) == 1
    assert recorded[0]["ok"] is False
    # 同号重试一次（不是换号，也不是直接放弃）
    assert executor._deps.providers["codebuddy"].calls == 2


async def test_stream_empty_then_content_is_success(repo):
    """首次零输出、重试拿到正文：按成功记账（偶发不污染成功率）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    body = b"".join([c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))])
    assert b"hi" in body
    assert not [e for e in collector.events
                if e.get("error_type") == "empty_output"]
    assert collector.events[-1]["ok"] is True


async def test_stream_tool_calls_only_is_not_empty(repo):
    """只有工具调用、没有正文：不算零输出（否则正常工具回合被判失败）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    tool_only = [
        Event(kind=EventKind.TOOL_CALLS,
              tool_calls=[{"id": "call_1", "type": "function",
                           "function": {"name": "read", "arguments": "{}"}}]),
        Event(kind=EventKind.FINISH, finish_reason="tool_calls"),
    ]
    executor = _exec_with_stats(repo, [tool_only], collector)

    from src.compat.openai.request import parse_chat_request

    body = b"".join([c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))])
    assert b"call_1" in body
    assert not [e for e in collector.events
                if e.get("error_type") == "empty_output"]
    assert executor._deps.providers["codebuddy"].calls == 1


async def test_complete_empty_output_retries_then_records_failure(repo):
    """非流式同一口径：重试一次，仍空则 `ok=False` + `empty_output`。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, empty], collector)

    from src.compat.openai.request import parse_chat_request

    await executor.complete(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}]}))
    recorded = [e for e in collector.events if e["error_type"] == "empty_output"]
    assert len(recorded) == 1 and recorded[0]["ok"] is False
    assert executor._deps.providers["codebuddy"].calls == 2


async def test_complete_empty_then_content_is_success(repo):
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, GOOD_EVENTS], collector)

    from src.compat.openai.request import parse_chat_request

    result = await executor.complete(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}]}))
    assert result["choices"][0]["message"]["content"] == "hi"
    assert collector.events[-1]["ok"] is True


async def test_stream_empty_output_after_retry_emits_finish_frames(repo):
    """重试后仍零输出：仍要补 finish 帧（否则客户端挂住等 [DONE]）。

    这条分支在 `_record_empty_output` 之后单独发帧，容易只记账不发帧。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, empty], collector)

    from src.compat.openai.request import parse_chat_request

    body = b"".join([c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))])
    assert b'"finish_reason": "stop"' in body
    assert b"data: [DONE]" in body


async def test_model_rate_failure_does_not_break_request(repo):
    """按模型节流抛异常：只告警，请求照常走（节流不是正确性依赖）。"""
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()

    class BrokenLimiter:
        async def wait(self, provider, model):
            raise RuntimeError("limiter down")

    credentials_pkg, db = repo
    from src.engine.executor import Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler
    from tests.helpers.providers import ScriptedProvider

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": ScriptedProvider([GOOD_EVENTS])},
        credentials=credentials_pkg, scheduler=Scheduler(), default_model="glm-5.2",
        stats=collector, model_rate=BrokenLimiter()))
    from src.compat.openai.request import parse_chat_request

    body = b"".join([c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))])
    assert b"hi" in body
    assert collector.events[-1]["ok"] is True


async def test_stream_empty_output_retry_does_not_duplicate_done(repo):
    """重试不得让客户端收到第二次 `[DONE]`。

    FINISH 只记录挂起的收尾原因，真正成帧在 `finish()`；若把首次零输出的
    FINISH 交给 translator 再重试，终态状态可能混入重试。判据必须在转发
    FINISH **之前**，所以这条用例直接数 `[DONE]` 出现次数。
    """
    credentials, _db = repo
    credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"})
    collector = RecordingCollector()
    empty = [Event(kind=EventKind.FINISH, finish_reason="stop")]
    executor = _exec_with_stats(repo, [empty, empty], collector)

    from src.compat.openai.request import parse_chat_request

    body = b"".join([c async for c in executor.stream(parse_chat_request(
        {"messages": [{"role": "user", "content": "hi"}], "stream": True}))])
    assert body.count(b"data: [DONE]") == 1
    # 收尾帧也只应出现一次
    assert body.count(b'"finish_reason": "stop"') == 1

async def test_endpoint_backpressure_skips_provider_until_cooldown_expires(repo):
    """TRAE 端点限流后按端点背压：窗口内后续请求不再打该渠道，不罚号。"""
    from src.compat.openai.request import parse_chat_request
    from src.engine.executor import ENDPOINT_BACKOFF_MAX_SECONDS, Executor, ExecutorDeps
    from src.engine.scheduler import Scheduler

    credentials, _db = repo
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    collector = RecordingCollector()
    limited = Event(kind=EventKind.ERROR, error_kind=ErrKind.ENDPOINT,
                    error_code=4011, error_message="rate limit")

    class Inband:
        id = "trae"
        calls = 0

        async def stream_chat(self, _data, _payload, _model):
            Inband.calls += 1
            yield limited

    executor = Executor(ExecutorDeps(
        providers={"trae": Inband()}, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2", stats=collector))
    request = parse_chat_request({"messages": [{"role": "user", "content": "hi"}]})

    with pytest.raises(NoHealthyCredential):
        await executor.complete(request)
    assert Inband.calls == 1
    while (await_until := executor._endpoint_blocked["trae"][0]) > int(time.time()):
        break
    assert await_until > int(time.time())

    # 背压窗口内：直接判无可用，不把同一条拒绝再复制一次
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert Inband.calls == 1
    # 未冷却凭证：只跳过渠道，不写账号冷却
    assert [c.cooling_until for c in credentials.candidates()] == [None]

    # 连续命中翻倍（直接调处置入口覆盖命中链分支），并封顶 5 分钟
    executor._endpoint_blocked.clear()
    for _ in range(10):
        executor._handle_endpoint(provider_id="trae", credential_id="c",
                                  error=RuntimeError("x"), tried=set())
    _until, hits = executor._endpoint_blocked["trae"]
    assert hits == 10
    assert _until - int(time.time()) <= ENDPOINT_BACKOFF_MAX_SECONDS + 2

    # 窗口过期后允许重新尝试（再撞一次说明确实回到调度了）
    executor._endpoint_blocked["trae"] = (int(time.time()) - 1, hits)
    with pytest.raises(NoHealthyCredential):
        await executor.complete(parse_chat_request(
            {"messages": [{"role": "user", "content": "hi"}]}))
    assert Inband.calls == 2
