"""调度器：健康度、选号、轮换与（凭证,模型）级冷却。"""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.engine.scheduler import (
    BLOCKED_BASE_SECONDS,
    BLOCKED_MAX_SECONDS,
    CONCURRENCY_BURST_WINDOW_SECONDS,
    CONCURRENCY_CHAIN_GAP_SECONDS,
    CONCURRENCY_COOLDOWN_MAX_SECONDS,
    CONCURRENCY_COOLDOWN_SECONDS,
    CONCURRENCY_LONG_WINDOW_MAX_SECONDS,
    EXPIRY_WINDOW_SECONDS,
    MODEL_COOLDOWN_MAX_SECONDS,
    MODEL_COOLDOWN_SECONDS,
    PLAN_COOLDOWN_SECONDS,
    SECONDARY_EXPIRY_WINDOW_SECONDS,
    SOFT_COOLDOWN_SECONDS,
    Candidate,
    ModelCooldown,
    Scheduler,
    concurrency_cooldown_duration,
    next_credit_reset,
)
from src.provider.base import (
    EXHAUSTED,
    ErrKind,
    Event,
    EventKind,
    Quota,
    health_score,
)

NOW = 1_000_000

def cand(cid="c1", **kw):
    base = dict(credential_id=cid, provider="trae")
    base.update(kw)
    return Candidate(**base)

def _with_model_cooldown(candidate, model, *, cooling_until, hits=1, reason="model"):
    return Candidate(**{**candidate.__dict__,
                        "model_cooldowns": {model: ModelCooldown(
                            cooling_until=cooling_until, hits=hits, reason=reason)}})

def test_health_three_states():
    assert health_score(None) is None                                   # 未探测
    assert health_score(Quota(probe_failed=True)) is None               # 探测失败 ≠ 耗尽
    assert health_score(Quota(remaining=0.0, total=0.0)) == EXHAUSTED
    assert health_score(Quota(remaining=50.0, total=100.0)) == 50
    assert health_score(Quota(remaining=150.0, total=100.0)) == 100     # 夹紧


def test_event_defaults():
    e = Event(kind=EventKind.CONTENT, content="hi")
    assert e.usage is None and e.tool_calls is None

def test_select_prefers_pinned():
    s = Scheduler()
    pool = [cand("a", health=90), cand("b", health=10, pinned=True)]
    assert s.select(pool, set(), NOW) == "b"

def test_select_skips_pinned_when_not_selectable():
    s = Scheduler()
    pool = [cand("a", health=90), cand("b", health=10, pinned=True, disabled=True)]
    assert s.select(pool, set(), NOW) == "a"

def test_select_known_desc_then_unknown_then_exhausted():
    s = Scheduler()
    pool = [cand("unknown", health=None), cand("dead", health=EXHAUSTED),
            cand("low", health=10), cand("high", health=80)]
    assert s.select(pool, set(), NOW) == "high"
    assert s.select([c for c in pool if c.credential_id != "high"], set(), NOW) == "low"
    assert s.select([c for c in pool if c.credential_id not in ("high", "low")], set(),
                    NOW) == "unknown"
    # 池里全是耗尽号时仍可选（保留「也许刚恢复」的尝试机会，并让请求以额度
    # 错误收口、冷却到次日 04:00），所以这里恢复旧断言。
    assert s.select([cand("dead", health=EXHAUSTED)], set(), NOW) == "dead"


def test_select_skips_exhausted_when_a_healthy_candidate_exists():
    """已探明耗尽（余额 0）的号在池里还有健康号时不再被选中（#352）。

    修复前 exhausted 只排在排序末尾，池里只剩耗尽的 CodeArts 时仍会被反复
    选中撞 400；修复后只要有非耗尽候选就把它挡在外面。
    """
    s = Scheduler()
    pool = [cand("drained", quota_remaining=0.0),
            cand("healthy", quota_remaining=500.0)]
    assert s.select(pool, set(), NOW) == "healthy"
    # 余额未知（None）不算耗尽：仍参与排序，不会被当成「用完」排除
    pool = [cand("drained", quota_remaining=0.0), cand("unknown", health=None)]
    assert s.select(pool, set(), NOW) == "unknown"
    # 全池耗尽：保留最后一个作为「去试一次」的候选（随后按额度错误冷却）
    pool = [cand("a", quota_remaining=0.0), cand("b", quota_remaining=0.0)]
    assert s.select(pool, set(), NOW) in {"a", "b"}

def test_select_health_tie_prefers_more_remaining():
    """健康度一致时，账户剩余积分多者优先。"""
    pool = [cand("low", health=95, quota_remaining=10.0),
            cand("high", health=95, quota_remaining=90.0)]
    assert Scheduler().select(pool, set(), NOW) == "high"
    # 未知剩余（None）视为 0，排在已知余额之后
    pool = [cand("unknown", health=95), cand("some", health=95, quota_remaining=1.0)]
    assert Scheduler().select(pool, set(), NOW) == "some"
    # 余额只作健康度的打平键，不越级压过低健康度
    pool = [cand("healthier", health=90, quota_remaining=10.0),
            cand("wealthier", health=80, quota_remaining=1000.0)]
    assert Scheduler().select(pool, set(), NOW) == "healthier"
    # 余额为 0 = 已探明耗尽：池里还有健康号时被排除（#352），哪怕健康度更高
    pool = [cand("drained", health=90, quota_remaining=0.0),
            cand("poorer", health=80, quota_remaining=1000.0)]
    assert Scheduler().select(pool, set(), NOW) == "poorer"

def test_select_excludes_tried_and_disabled_and_cooling():
    s = Scheduler()
    pool = [cand("a", health=5), cand("b", health=9),
            cand("c", health=99, cooling_until=NOW + 10),
            cand("d", health=98, enabled=False), cand("e", health=97, disabled=True)]
    assert s.select(pool, set(), NOW) == "b"
    assert s.select(pool, {"b"}, NOW) == "a"
    assert s.select(pool, {"a", "b"}, NOW) is None

def test_select_prefers_more_expiring_credits_over_health():
    """到期积分多者优先：低健康度但快过期的号，胜过健康的高健康度号。"""
    steady = cand("steady", health=95)
    burning = cand("burn", health=10, expiry_ladder=[(NOW + 600, 100.0)])
    assert Scheduler().select([steady, burning], set(), NOW) == "burn"

def test_select_expiry_credits_desc_then_health():
    """到期积分降序；相同的再按健康度降序。"""
    pool = [cand("few", health=90, expiry_ladder=[(NOW + 1000, 50.0)]),
            cand("many", health=20, expiry_ladder=[(NOW + 1000, 100.0),
                                                    (NOW + 2000, 100.0)]),
            cand("tied", health=80, expiry_ladder=[(NOW + 2000, 150.0)])]
    assert Scheduler().select(pool, set(), NOW) == "many"
    assert Scheduler().select([p for p in pool if p.credential_id != "many"],
                              set(), NOW) == "tied"

def test_select_expiry_window_boundaries():
    """恰好窗口内算到期；超过窗口或已过期（探测滞后）都不计入。"""
    steady = cand("steady", health=95)
    at_edge = cand("at_edge", health=5, expiry_ladder=[(NOW + EXPIRY_WINDOW_SECONDS, 100.0)])
    # 「超过主窗口」在 36h 外仍落在次窗口（7 天）内，所以按次窗口计分优先于健康度
    beyond = cand("beyond", health=5,
                  expiry_ladder=[(NOW + EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    past_secondary = cand("far", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    stale = cand("stale", health=5, expiry_ladder=[(NOW - 1, 100.0)])
    assert Scheduler().select([steady, at_edge], set(), NOW) == "at_edge"
    assert Scheduler().select([steady, beyond], set(), NOW) == "beyond"
    assert Scheduler().select([steady, past_secondary], set(), NOW) == "steady"
    assert Scheduler().select([steady, stale], set(), NOW) == "steady"
    # 只按落在窗口内的包累加，窗口外的包不计
    mixed = cand("mixed", health=5, expiry_ladder=[(NOW + 600, 100.0),
                                                    (NOW + 2 * EXPIRY_WINDOW_SECONDS, 900.0)])
    assert mixed.expiry_credits(NOW, EXPIRY_WINDOW_SECONDS) == 100.0

def test_select_without_expiry_ladder_keeps_health_order():
    """无周期信息（TRAE、企业版）计 0 分，退回健康度排序。"""
    assert Scheduler().select([cand("a", health=10), cand("b", health=90)],
                              set(), NOW) == "b"
    assert cand("empty", expiry_ladder=[]).expiry_credits(NOW, EXPIRY_WINDOW_SECONDS) == 0.0

def test_select_free_tier_beats_paid_despite_expiring_credits():
    """免费优先档：候选中存在 x0 渠道时，即使付费号带着 36h 内到期积分、
    健康度更高，也排到免费号之后（space-bunny 实测故障：zen 免费 vs CB 付费）。"""
    paid = cand("paid", provider="codebuddy", health=100,
                expiry_ladder=[(NOW + 600, 400.0)], credit_rate=0.08)
    free = cand("free", provider="zen", credit_rate=0.0)
    assert Scheduler().select([paid, free], set(), NOW) == "free"

def test_select_free_tier_inactive_without_free_candidate():
    """候选里没有免费渠道 → credit_rate 不参与排序（倍率高低不影响选号）。"""
    pool = [cand("cheap", health=50, credit_rate=0.08),
            cand("rich", health=90, credit_rate=0.79)]
    assert Scheduler().select(pool, set(), NOW) == "rich"
    # 免费渠道候选中已过期/被试过：不构成 free_present，其余照旧
    cooling = cand("free", provider="zen", credit_rate=0.0,
                   cooling_until=NOW + 100)
    assert Scheduler().select([*pool, cooling], set(), NOW) == "rich"

def test_select_free_tier_unknown_rate_is_not_free():
    """倍率未知（None，目录未就绪 / CodeArts 福利模型）不算免费，与付费同档。"""
    unknown = cand("unknown", health=10, credit_rate=None)
    paid = cand("paid", health=90, credit_rate=0.29)
    assert Scheduler().select([unknown, paid], set(), NOW) == "paid"

def test_select_free_tier_ties_fall_through_to_expiry_order():
    """两个免费号之间免费档打平 → 落回到期/健康度既有排序链。"""
    low = cand("low", provider="zen", health=10, credit_rate=0.0)
    high = cand("high", provider="kilo", health=90, credit_rate=0.0)
    assert Scheduler().select([low, high], set(), NOW) == "high"

def test_select_expiry_window_zero_disables_metric():
    s = Scheduler(expiry_window=0)
    assert s.select([cand("steady", health=95),
                     cand("burn", health=5,
                          expiry_ladder=[(NOW + 600, 100.0)])], set(), NOW) == "steady"
    assert cand("burn", expiry_ladder=[(NOW + 600, 100.0)]).expiry_credits(NOW, 0) == 0.0
    # 主窗口是总开关：关掉它时次窗口一并失效，不能偷偷用 7 天窗口排序
    assert s.secondary_expiry_window == 0
    week = cand("week", health=5, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert s.select([cand("steady", health=95), week], set(), NOW) == "steady"

def test_select_secondary_expiry_breaks_primary_tie():
    """两级字典序：36h 打平（都为 0）时，比 7 天内会过期的积分，多者优先。"""
    week = cand("week", health=50,
                expiry_ladder=[(NOW + 3 * 86400, 200.0)])       # 36h 外、7 天内
    steady = cand("steady", health=95)
    assert Scheduler().select([steady, week], set(), NOW) == "week"

def test_select_primary_expiry_wins_over_secondary():
    """主窗口优先于次窗口：36h 内有 1 分也胜过 7 天内 1000 分。"""
    soon = cand("soon", health=5, expiry_ladder=[(NOW + 600, 1.0)])
    week = cand("week", health=95, expiry_ladder=[(NOW + 3 * 86400, 1000.0)])
    assert Scheduler().select([week, soon], set(), NOW) == "soon"

def test_select_secondary_window_boundaries_and_zero_disables():
    """次窗口边界：恰好 7 天计入，超过不计入，已过期不计入。"""
    steady = cand("steady", health=95)
    at_edge = cand("at_edge", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS, 100.0)])
    beyond = cand("beyond", health=5, expiry_ladder=[
        (NOW + SECONDARY_EXPIRY_WINDOW_SECONDS + 1, 100.0)])
    stale = cand("stale", health=5, expiry_ladder=[(NOW - 1, 100.0)])
    assert Scheduler().select([steady, at_edge], set(), NOW) == "at_edge"
    assert Scheduler().select([steady, beyond], set(), NOW) == "steady"
    assert Scheduler().select([steady, stale], set(), NOW) == "steady"
    # 二级窗口同样可关闭（≤0）：关闭后退回健康度排序
    s = Scheduler(secondary_expiry_window=0)
    burning_week = cand("week", health=5, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert s.select([steady, burning_week], set(), NOW) == "steady"

def test_select_secondary_tie_falls_back_to_health():
    """两级都打平才比健康度，再过才按 credential_id 稳定。"""
    week_a = cand("a", health=10, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    week_b = cand("b", health=90, expiry_ladder=[(NOW + 3 * 86400, 100.0)])
    assert Scheduler().select([week_a, week_b], set(), NOW) == "b"

def test_select_pinned_still_wins_over_expiry_metric():
    """pin 是显式指定，优先级高于到期积分。"""
    pinned = cand("pinned", health=90, pinned=True)
    burning = cand("burn", health=5, expiry_ladder=[(NOW + 600, 100.0)])
    assert Scheduler().select([burning, pinned], set(), NOW) == "pinned"

def test_select_returns_none_when_empty():
    assert Scheduler().select([], set(), NOW) is None

def test_select_prefers_least_inflight():
    """最少连接：并发请求摊到空闲号，而不是全部压到排序确定的同一个号上。

    两个号健康度/余额/到期完全相同（真实场景：codebuddy_intl 六个号全打平），
    只有负载不同——在途多的排后，故并发请求会轮流命中空闲号。
    """
    s = Scheduler()
    busy = cand("busy", health=100, quota_remaining=500.0, inflight=1)
    idle = cand("idle", health=100, quota_remaining=500.0, inflight=0)
    assert s.select([busy, idle], set(), NOW) == "idle"
    # 打平（都为 0）时退回原链：余额多者优先
    rich = cand("rich", health=100, quota_remaining=900.0)
    assert s.select([idle, rich], set(), NOW) == "rich"

def test_select_inflight_beats_expiring_credits():
    """在途是负载指标，优先于到期额度：一个正在被占用的号，即便额度更紧迫，
    也让位给空闲号——否则并发仍会全部压到「额度最紧迫」的那一个。"""
    s = Scheduler()
    busy_burning = cand("busy_burn", health=100,
                        expiry_ladder=[(NOW + 600, 400.0)], inflight=2)
    idle = cand("idle", health=100, inflight=0)
    assert s.select([busy_burning, idle], set(), NOW) == "idle"
    # 顺序请求（在途都为 0）不受影响，仍按到期额度选
    burning = cand("burn", health=5, expiry_ladder=[(NOW + 600, 400.0)])
    assert s.select([burning, idle], set(), NOW) == "burn"

def test_select_free_tier_beats_inflight():
    """免费档压过在途：省下的真金白银优先于分摊负载。"""
    s = Scheduler()
    idle_paid = cand("paid", provider="codebuddy", health=100, inflight=0,
                     credit_rate=0.08)
    busy_free = cand("free", provider="zen", credit_rate=0.0, inflight=3)
    assert s.select([idle_paid, busy_free], set(), NOW) == "free"

def test_select_inflight_tie_falls_back_to_expiry_then_health():
    """在途打平时，后续排序链（到期 → 健康度）照常生效。"""
    s = Scheduler()
    soon = cand("soon", health=100, expiry_ladder=[(NOW + 600, 100.0)], inflight=1)
    later = cand("later", health=100, expiry_ladder=[(NOW + 600, 10.0)], inflight=1)
    assert s.select([soon, later], set(), NOW) == "soon"
    healthy = cand("healthy", health=90, inflight=1)
    weak = cand("weak", health=10, inflight=1)
    assert s.select([healthy, weak], set(), NOW) == "healthy"

def test_should_rotate_respects_max():
    # 入参是「实际尝试次数」而非 tried 集合大小：被 _skip_provider 排除、
    # 从未打过的上游不能占满轮换预算（H2）。
    s = Scheduler(max_rotate=3)
    assert s.should_rotate(0)
    assert s.should_rotate(2)
    assert not s.should_rotate(3)

def test_note_error_dead_disables():
    out = Scheduler().note_error(cand(), ErrKind.DEAD, NOW)
    assert out.disabled and out.cooling_until is None and out.err_count == 0

def test_note_error_restricted_cools_without_disabling():
    """账号被上游风控限制（11140）：指数冷却 2h 起、绝不 disabled。

    禁用是不可逆的人工状态，而这类限制由上游自行解除；写成 disabled 就变成
    「必须有人去点恢复」，还会诱使运维反复 revive 去撞（每次都可能再留记录）。
    冷却时长按命中次数退避：固定 2h 会让整批同源账号每 2h 被重试一遍，而
    重复撞击已被封的账号正是上游判「自动化」的证据。
    """
    from src.engine.scheduler import RESTRICTED_COOLDOWN_MAX_SECONDS, RESTRICTED_COOLDOWN_SECONDS

    out = Scheduler().note_error(cand(), ErrKind.RESTRICTED, NOW)
    assert not out.disabled
    assert out.cooling_until == NOW + RESTRICTED_COOLDOWN_SECONDS
    assert out.err_count == 1
    assert out.model_cooldowns is None      # 账号级作用域，不写模型级条目

    # 第二次命中翻倍，逐次翻倍直到 7 天上限
    second = Scheduler().note_error(cand(err_count=1), ErrKind.RESTRICTED, NOW)
    assert second.cooling_until == NOW + 2 * RESTRICTED_COOLDOWN_SECONDS
    assert second.err_count == 2
    long_hit = Scheduler().note_error(cand(err_count=30), ErrKind.RESTRICTED, NOW)
    assert long_hit.cooling_until == NOW + RESTRICTED_COOLDOWN_MAX_SECONDS

def test_note_error_restricted_raccoon_uses_measured_backoff():
    """小浣熊风控自成一档：12h 下界、24h 封顶，不套默认的 7d。

    它的封禁有实测分布（200108 n=36，中位 388min，最长 870min，**无一超过
    24h**）。2h 起步会让大多数命中在「还封着」的时候就去探一次，那次探路本身
    就是新的「异常调用」；7 天封顶则会让一次误判把号闲置一周。
    """
    from src.engine.scheduler import (
        RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS,
        RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS,
        RESTRICTED_COOLDOWN_MAX_SECONDS,
        RESTRICTED_COOLDOWN_SECONDS,
        restricted_backoff,
    )

    raccoon = cand(provider="raccoon")
    out = Scheduler().note_error(raccoon, ErrKind.RESTRICTED, NOW)
    assert out.cooling_until == NOW + RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS
    assert out.err_count == 1

    second = Scheduler().note_error(
        cand(provider="raccoon", err_count=1), ErrKind.RESTRICTED, NOW)
    assert second.cooling_until == \
        NOW + 2 * RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS

    long_hit = Scheduler().note_error(
        cand(provider="raccoon", err_count=30), ErrKind.RESTRICTED, NOW)
    assert long_hit.cooling_until == \
        NOW + RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS

    # 200108 由 provider 附带的 12h 恢复时刻抬高下界（同分类不同时长）
    hinted = Scheduler().note_error(
        cand(provider="raccoon"), ErrKind.RESTRICTED, NOW,
        retry_at=NOW + 12 * 3600)
    assert hinted.cooling_until == NOW + 12 * 3600
    # 其它渠道保持历史口径
    assert restricted_backoff("codebuddy") == (
        RESTRICTED_COOLDOWN_SECONDS, RESTRICTED_COOLDOWN_MAX_SECONDS)
    assert restricted_backoff(None) == (
        RESTRICTED_COOLDOWN_SECONDS, RESTRICTED_COOLDOWN_MAX_SECONDS)


def test_note_error_restricted_in_cooldown_is_idempotent():
    """冷却期内的重复命中不升级：在途迟到响应 / 重放不该把一次命中链翻倍。

    实测 2026-12-08 21:08:52 055920 首撞 200109 写入 3h；一个 61s 后才回来的
    并发请求再记一次同类错误，旧逻辑把 err_count 从 1 抬到 2 → 6h，界面上
    表现为「还是 4 小时冷却」（6h 冷却已过 2h 的剩余）。只有冷却到期后的
    再次命中才是真正的新一轮探测，才该按命中次数翻倍。
    """
    from src.engine.scheduler import (
        RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS,
        RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS,
    )

    existing = NOW + RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS
    out = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=existing),
        ErrKind.RESTRICTED, NOW)
    assert out.cooling_until == existing       # 不重置、不延长
    assert out.err_count == 1                  # 不升级
    assert out.cooling_kind == "restricted"

    # 冷却只剩 5min 时同样保持（迟到响应不该把短冷却重置回 3h）
    short = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=NOW + 300),
        ErrKind.RESTRICTED, NOW)
    assert short.cooling_until == NOW + 300 and short.err_count == 1

    # 上游点名更晚的恢复时刻（200108 的 12h）仍能延长，但仍不升级
    hinted = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=existing),
        ErrKind.RESTRICTED, NOW, retry_at=NOW + 12 * 3600)
    assert hinted.cooling_until == NOW + 12 * 3600
    assert hinted.err_count == 1

    # 过去时刻 / 早于现有冷却的点名不缩短
    stale = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=existing),
        ErrKind.RESTRICTED, NOW, retry_at=NOW - 1)
    assert stale.cooling_until == existing and stale.err_count == 1

    # 冷却已到期（含恰好到点）：真正的新一轮探测，照常翻倍
    expired = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=NOW),
        ErrKind.RESTRICTED, NOW)
    assert expired.err_count == 2
    assert expired.cooling_until == \
        NOW + 2 * RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS

    # 24h 上界仍夹住上游点名
    capped = Scheduler().note_error(
        cand(provider="raccoon", err_count=1, cooling_until=existing),
        ErrKind.RESTRICTED, NOW, retry_at=NOW + 7 * 24 * 3600)
    assert capped.cooling_until == NOW + RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS
    assert capped.err_count == 1


def test_restricted_backoff_lingxi_permission_denied_is_its_own_tier():
    """灵犀「对话通路权限被收回」自成一档：6h 起步、3 天封顶。

    与 CodeBuddy 11140 / 小浣熊 200108 的区别是**不会自己好**（cookie 与额度
    都还在），所以起步比 2h 保守；但也不能像「定性封号」那样锁 7 天——万一上游
    只是灰度回滚，静默一周的代价太大。
    """
    from src.engine.scheduler import (
        LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS,
        LINGXI_PERMISSION_DENIED_MAX_SECONDS,
        restricted_backoff,
    )

    assert restricted_backoff("lingxi") == (
        LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS,
        LINGXI_PERMISSION_DENIED_MAX_SECONDS)

    first = Scheduler().note_error(cand(provider="lingxi"), ErrKind.RESTRICTED, NOW)
    assert first.cooling_until == NOW + LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS
    assert first.cooling_kind == "restricted"
    assert first.err_count == 1

    # 命中次数翻倍（错误重复撞同一账号正是上游判「自动化」的证据）
    second = Scheduler().note_error(
        cand(provider="lingxi", err_count=1), ErrKind.RESTRICTED, NOW)
    assert second.cooling_until == \
        NOW + 2 * LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS

    # 封顶 3 天，不是 7 天
    long_hit = Scheduler().note_error(
        cand(provider="lingxi", err_count=30), ErrKind.RESTRICTED, NOW)
    assert long_hit.cooling_until == NOW + LINGXI_PERMISSION_DENIED_MAX_SECONDS



def test_note_error_restricted_honours_upstream_retry_at_within_cap():
    """上游给了更晚的恢复时刻就用它，但仍夹在 24h 上界内。"""
    out = Scheduler().note_error(
        cand(), ErrKind.RESTRICTED, NOW, retry_at=NOW + 20 * 3600)
    assert out.cooling_until == NOW + 20 * 3600
    capped = Scheduler().note_error(
        cand(), ErrKind.RESTRICTED, NOW, retry_at=NOW + 7 * 24 * 3600)
    assert capped.cooling_until == NOW + 24 * 3600

def test_note_error_plan_long_cooldown():
    out = Scheduler().note_error(cand(), ErrKind.PLAN, NOW)
    assert out.cooling_until == NOW + PLAN_COOLDOWN_SECONDS and not out.disabled

def test_note_error_soft_short_cooldown_no_accumulate():
    s = Scheduler()
    out = s.note_error(cand(err_count=2), ErrKind.SOFT, NOW)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.err_count == 2          # 不累计（防雪崩）

def test_note_error_other_accumulates_then_cools():
    s = Scheduler(err_threshold=3)
    out1 = s.note_error(cand(err_count=0), ErrKind.OTHER, NOW)
    out2 = s.note_error(cand(err_count=1), ErrKind.OTHER, NOW)
    assert out1.err_count == 1 and out1.cooling_until is None
    assert out2.err_count == 2 and out2.cooling_until is None
    out3 = s.note_error(cand(err_count=2), ErrKind.OTHER, NOW)
    assert out3.err_count == 0 and out3.cooling_until == NOW + 10 * 60

def test_scheduler_end_to_end_rotation():
    """一次请求内：换号 → 冷却 → 再选不中已冷却的号。"""
    s = Scheduler()
    a, b = cand("a", health=80), cand("b", health=20)
    tried: set[str] = set()
    first = s.select([a, b], tried, NOW)
    tried.add(first)
    out = s.note_error(a if first == "a" else b, ErrKind.PLAN, NOW)
    cooled = a if first == "a" else b
    cooled = Candidate(**{**cooled.__dict__, "cooling_until": out.cooling_until})
    others = [c for c in (a, b) if c.credential_id != first]
    assert s.select(others, tried, NOW) == others[0].credential_id
    assert not cooled.is_selectable(NOW + 60)
    assert cooled.is_selectable(NOW + PLAN_COOLDOWN_SECONDS + 1)

def test_candidate_is_selectable_boundaries():
    c = cand(cooling_until=NOW + 1)
    assert not c.is_selectable(NOW)
    assert c.is_selectable(NOW + 2)

def test_model_cooldown_only_blocks_that_model():
    """模型级冷却不影响同凭证的其他模型（6004 的核心语义）。"""
    cooled = _with_model_cooldown(cand(), "glm-5.2", cooling_until=NOW + 100)
    assert not cooled.is_selectable(NOW, "glm-5.2")
    assert cooled.is_selectable(NOW, "kimi-k2")
    assert cooled.is_selectable(NOW, None)          # 不传模型：只校验账号级
    # 冷却到期后可再用
    assert cooled.is_selectable(NOW + 101, "glm-5.2")

def test_model_cooling_until_lookup_edges():
    assert cand().model_cooling_until("glm-5.2") is None      # 无冷却表
    assert cand().model_cooling_until(None) is None           # 无模型名
    cooled = _with_model_cooldown(cand(), "glm-5.2", cooling_until=NOW + 5)
    assert cooled.model_cooling_until("glm-5.2") == NOW + 5
    assert cooled.model_cooling_until("other") is None        # 表里没有该模型

def test_model_cooldown_first_hit_uses_base_duration():
    s = Scheduler()
    out = s.note_error(cand(), ErrKind.MODEL, NOW, model="glm-5.2")
    entry = out.model_cooldowns["glm-5.2"]
    assert (entry.cooling_until, entry.hits, entry.reason) == (
        NOW + MODEL_COOLDOWN_SECONDS, 1, "model")
    # 模型级条目不得顺带写账号级冷却
    assert out.cooling_until is None and not out.disabled

def test_model_cooldown_escalates_and_caps():
    s = Scheduler()
    existing = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=1)
    out = s.note_error(existing, ErrKind.MODEL, NOW, model="m")
    assert out.model_cooldowns["m"].cooling_until == NOW + 2 * MODEL_COOLDOWN_SECONDS
    # hits 很大时封顶，不能无限翻倍
    huge = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=99)
    capped = s.note_error(huge, ErrKind.MODEL, NOW, model="m")
    assert capped.model_cooldowns["m"].cooling_until == NOW + MODEL_COOLDOWN_MAX_SECONDS

def test_model_cooldown_without_model_degrades_to_soft():
    """流内错误没带模型名时不能写孤儿记录，退化为账号级软冷却。"""
    out = Scheduler().note_error(cand(), ErrKind.MODEL, NOW, model=None)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.model_cooldowns is None

def test_concurrency_cooldown_starts_short_and_escalates_on_chain():
    """并发打满：首枪 60s，同一条命中链翻倍，封顶 5min。

    首枪不套 MODEL 的 600s 基数（在途排空实测 9–38s，一次打满锁 10min 太久）；
    「冷却到期后立刻又被立刻打满」说明上游窗口还没恢复，继续 60s 白撞。
    """
    s = Scheduler()
    out = s.note_error(cand(), ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    entry = out.model_cooldowns["deepseek-v4.1-flash"]
    assert (entry.cooling_until, entry.hits, entry.reason) == (
        NOW + CONCURRENCY_COOLDOWN_SECONDS, 1, "concurrency")
    assert CONCURRENCY_COOLDOWN_SECONDS == 60
    # 模型级条目不得顺带写账号级冷却
    assert out.cooling_until is None and not out.disabled
    # 到期后立刻又被打满（gap 0 ≤ 240s）：命中链延续，时长翻倍
    again = s.note_error(
        _with_model_cooldown(cand(), "deepseek-v4.1-flash", cooling_until=NOW,
                             hits=1, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    entry = again.model_cooldowns["deepseek-v4.1-flash"]
    assert (entry.cooling_until, entry.hits) == (NOW + 2 * CONCURRENCY_COOLDOWN_SECONDS, 2)
    # hits 很大时封顶，不能无限翻倍
    huge = s.note_error(
        _with_model_cooldown(cand(), "deepseek-v4.1-flash", cooling_until=NOW,
                             hits=99, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="deepseek-v4.1-flash")
    assert huge.model_cooldowns["deepseek-v4.1-flash"].cooling_until == (
        NOW + CONCURRENCY_COOLDOWN_MAX_SECONDS)

def test_concurrency_chain_covers_five_minute_gaps():
    """间隔 5min 内仍算同一条链：raccoon 实测 151–300s 的 41 个间隔要能被覆盖。

    首枪冷却 60s，`CONCURRENCY_CHAIN_GAP_SECONDS=240` 等价于「相邻命中间隔
    ≤300s」。用 90s 门槛时这批全部漏掉（122 个间隔只覆盖 38 个）。
    """
    s = Scheduler()
    assert CONCURRENCY_CHAIN_GAP_SECONDS == 240
    stale = _with_model_cooldown(
        cand(), "m", cooling_until=NOW - CONCURRENCY_CHAIN_GAP_SECONDS,
        hits=1, reason="concurrency")
    out = s.note_error(stale, ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        2, NOW + 2 * CONCURRENCY_COOLDOWN_SECONDS)

def test_concurrency_burst_second_credential_escalates_to_cap():
    """整组打满：同 (provider, model) 第二个不同凭证在窗口内再命中 → 封顶档。

    raccoon 实测 14 波三凭证同秒 429：第一个号按首枪 60s 冷却，第二、三个号
    若也各自 60s，会在一分钟内再被选上、逐个白撞。爆出 burst 后直接升封顶
    （raccoon 是长窗口渠道，封顶 30min；其余渠道 5min）。
    """
    s = Scheduler()
    first = s.note_error(
        cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    assert (first.model_cooldowns["m"].cooling_until
            == NOW + CONCURRENCY_COOLDOWN_SECONDS)
    # 第二个不同凭证：整组信号 → 封顶
    second = s.note_error(
        cand("b", provider="raccoon"), ErrKind.CONCURRENCY, NOW + 5, model="m")
    entry = second.model_cooldowns["m"]
    assert (entry.cooling_until, entry.hits) == (
        NOW + 5 + CONCURRENCY_LONG_WINDOW_MAX_SECONDS, 3)
    # 第三个不同凭证同样升封顶
    third = s.note_error(
        cand("c", provider="raccoon"), ErrKind.CONCURRENCY, NOW + 6, model="m")
    assert (third.model_cooldowns["m"].cooling_until
            == NOW + 6 + CONCURRENCY_LONG_WINDOW_MAX_SECONDS)
    # 不同 provider 不构成整组信号，走首枪（且按该渠道自己的封顶：默认 5min）
    other = s.note_error(
        cand("d", provider="trae"), ErrKind.CONCURRENCY, NOW + 5, model="m")
    assert (other.model_cooldowns["m"].cooling_until
            == NOW + 5 + CONCURRENCY_COOLDOWN_SECONDS)


def test_concurrency_long_window_provider_caps_at_thirty_minutes():
    """长窗口渠道（raccoon）的封顶是 30min：实测恢复中位数 1522s。

    156 次 `user_model_rate_limited` 到同凭证下次成功的间隔：10% 分位 231s、
    中位数 1522s、75% 分位 2530s，只有 22/156 在 5min 内恢复。5min 封顶会每
    5 分钟白撞一波；30min 才落在实测恢复量级内。
    """
    s = Scheduler()
    assert CONCURRENCY_LONG_WINDOW_MAX_SECONDS == 1800
    # hits=5 → 60s<<4 = 960s，还没到顶
    mid = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW, hits=4, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="m")
    assert mid.model_cooldowns["m"].cooling_until == NOW + 960
    # hits=6 → 1920s，封顶 1800s
    capped = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW, hits=5, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW, model="m")
    assert capped.model_cooldowns["m"].cooling_until == NOW + (30 * 60)
    # 默认渠道仍是 5min 封顶
    assert (concurrency_cooldown_duration(6) == CONCURRENCY_COOLDOWN_MAX_SECONDS
            == 300)
    assert concurrency_cooldown_duration(6, "raccoon") == 1800


def test_concurrency_burst_same_credential_stays_chain():
    """同一凭证重复命中不是整组信号：走命中链，不升封顶。"""
    s = Scheduler()
    s.note_error(cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    again = s.note_error(
        _with_model_cooldown(cand("a", provider="raccoon"), "m",
                             cooling_until=NOW + CONCURRENCY_COOLDOWN_SECONDS,
                             hits=1, reason="concurrency"),
        ErrKind.CONCURRENCY, NOW + 5, model="m")
    entry = again.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        2, NOW + 5 + 2 * CONCURRENCY_COOLDOWN_SECONDS)


def test_concurrency_burst_window_expiry_starts_new_round():
    """窗口过去后再被第二个凭证打满 = 新一轮，不算整组，走首枪。"""
    s = Scheduler()
    s.note_error(cand("a", provider="raccoon"), ErrKind.CONCURRENCY, NOW, model="m")
    late = s.note_error(
        cand("b", provider="raccoon"),
        ErrKind.CONCURRENCY, NOW + CONCURRENCY_BURST_WINDOW_SECONDS + 1, model="m")
    assert (late.model_cooldowns["m"].cooling_until
            == NOW + CONCURRENCY_BURST_WINDOW_SECONDS + 1
            + CONCURRENCY_COOLDOWN_SECONDS)


def test_concurrency_chain_breaks_after_idle_gap():
    """冷却过去久了再打满算新的一轮：hits 归 1，时长回落到 60s。

    `hits` 只增不减，若不做链判定，任何一次偶发打满都会把该凭证永久
    抬到封顶 5 分钟。
    """
    s = Scheduler()
    stale = _with_model_cooldown(
        cand(), "m", cooling_until=NOW - CONCURRENCY_CHAIN_GAP_SECONDS - 1,
        hits=7, reason="concurrency")
    out = s.note_error(stale, ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.cooling_until) == (
        1, NOW + CONCURRENCY_COOLDOWN_SECONDS)

def test_concurrency_cooldown_reason_switch_resets_hits():
    """原因切换重新计数：MODEL 6004 的 hits 不能带到并发短冷却里。"""
    s = Scheduler()
    out = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=5, reason="model"),
        ErrKind.CONCURRENCY, NOW, model="m")
    entry = out.model_cooldowns["m"]
    assert (entry.hits, entry.reason) == (1, "concurrency")
    assert entry.cooling_until == NOW + CONCURRENCY_COOLDOWN_SECONDS

def test_concurrency_cooldown_without_model_degrades_to_soft():
    """并发错误没带模型名时同样退化为账号级软冷却。"""
    out = Scheduler().note_error(cand(), ErrKind.CONCURRENCY, NOW, model=None)
    assert out.cooling_until == NOW + SOFT_COOLDOWN_SECONDS
    assert out.model_cooldowns is None

def test_blocked_backoff_escalates_and_caps():
    s = Scheduler()
    first = s.note_error(cand(), ErrKind.BLOCKED, NOW, model="m")
    assert first.model_cooldowns["m"].cooling_until == NOW + BLOCKED_BASE_SECONDS
    assert first.model_cooldowns["m"].reason == "blocked"
    second = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=1, reason="blocked"),
        ErrKind.BLOCKED, NOW, model="m")
    assert second.model_cooldowns["m"].cooling_until == NOW + 2 * BLOCKED_BASE_SECONDS
    huge = s.note_error(
        _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=99, reason="blocked"),
        ErrKind.BLOCKED, NOW, model="m")
    assert huge.model_cooldowns["m"].cooling_until == NOW + BLOCKED_MAX_SECONDS

def test_model_cooldown_switching_reason_restarts_hits():
    """限流 与 negative cache 的退避基数不同：换原因必须重新计数。"""
    s = Scheduler()
    limited = _with_model_cooldown(cand(), "m", cooling_until=NOW, hits=3, reason="model")
    out = s.note_error(limited, ErrKind.BLOCKED, NOW, model="m")
    assert out.model_cooldowns["m"] == ModelCooldown(
        cooling_until=NOW + BLOCKED_BASE_SECONDS, hits=1, reason="blocked")

def test_note_error_request_kind_is_zero_action():
    """请求级错误不冷却、不累计（累计到阈值同样会冷却，等于变相惩罚）。"""
    out = Scheduler().note_error(cand(err_count=2), ErrKind.REQUEST, NOW)
    assert (out.cooling_until, out.err_count, out.disabled) == (None, 2, False)
    assert out.model_cooldowns is None

def test_note_error_network_kind_is_zero_action():
    """本机 DNS/连接失败不是凭证的问题：不能冷却，否则网络抖动会清空整池。"""
    out = Scheduler().note_error(cand(err_count=2), ErrKind.NETWORK, NOW)
    assert (out.cooling_until, out.err_count, out.disabled) == (None, 2, False)
    assert out.model_cooldowns is None

def test_note_error_endpoint_kind_is_zero_action():
    """端点级限流（TRAE 4011）不是账号的问题：不冷却、不累计。

    按 OTHER 累计会「一条请求轮换 3 个号 × 3 轮 = 整池锁 10min」（issue #205），
    而换号/重登对通路级拒绝全部无效。
    """
    from src.provider.base import NO_PENALTY_KINDS

    assert ErrKind.ENDPOINT in NO_PENALTY_KINDS
    out = Scheduler().note_error(cand(err_count=2), ErrKind.ENDPOINT, NOW)
    assert (out.cooling_until, out.err_count, out.disabled) == (None, 2, False)
    assert out.model_cooldowns is None

def test_note_error_credit_cools_until_next_4am():
    """余额不足：冷却到次日签到时刻，而不是固定 12h。"""
    out = Scheduler().note_error(cand(), ErrKind.CREDIT, NOW)
    assert out.cooling_until == next_credit_reset(NOW)
    assert out.cooling_until > NOW and out.err_count == 0

@pytest.mark.parametrize(("hour", "expected_offset_days"), [
    (0, 0),     # 凌晨 00:00：等当天签到，不必跨天
    (3, 0),
    (4, 1),     # 04:00 起算次日
    (23, 1),
])
def test_next_credit_reset_boundaries(hour, expected_offset_days):
    # 04:00 是**北京时间**（与签到日界同源），断言也必须按北京时区算：
    # 用 time.localtime/mktime 在 TZ≠CN 的机器上会整体偏 8 小时。
    local = datetime.fromtimestamp(NOW, ZoneInfo("Asia/Shanghai"))
    today_4am = int(local.replace(hour=4, minute=0, second=0,
                                  microsecond=0).timestamp())
    now_at_hour = today_4am + (hour - 4) * 3600
    expected = today_4am + expected_offset_days * 86400
    assert next_credit_reset(now_at_hour) == expected


def test_next_credit_reset_ignores_process_timezone(monkeypatch):
    """进程 TZ 改成 UTC 也不偏移：上游按北京时间重置。"""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        # 北京时间 2026-09-21 03:00 = UTC 2026-09-20 19:00
        moment = int(datetime(2026, 9, 21, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
        assert next_credit_reset(moment) == int(
            datetime(2026, 9, 21, 4, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    finally:
        monkeypatch.undo()
        time.tzset()

def test_select_skips_model_cooled_credential_when_filtered():
    """端到端：调用方按模型过滤后，被冷却的凭证不再被选中，换模型仍最优。"""
    s = Scheduler()
    a, b = cand("a", health=90), cand("b", health=10)
    cooled_a = _with_model_cooldown(a, "glm-5.2", cooling_until=NOW + 100)
    usable = [c for c in (cooled_a, b) if c.is_selectable(NOW, "glm-5.2")]
    assert [c.credential_id for c in usable] == ["b"]
    assert s.select(usable, set(), NOW) == "b"
    # 同一份候选换模型：a 的模型级冷却不生效，健康度更高者胜出
    usable = [c for c in (cooled_a, b) if c.is_selectable(NOW, "kimi-k2")]
    assert s.select(usable, set(), NOW) == "a"


# ---------------------------------------------------------------- 管理员权重


def test_select_weight_reorders_within_health_tier():
    """同健康档内高权重优先：压过到期积分与在途分摊。"""
    pool = [
        cand("hot", health=90, routing_weight=50),
        cand("expiring", health=90, expiry_ladder=[(NOW + 600, 500.0)]),
        cand("busy", health=90, routing_weight=50, inflight=3),
    ]
    # hot 与 busy 同权重，退到原链按在途少者（hot 0 < busy 3）
    assert Scheduler().select(pool, set(), NOW) == "hot"
    # 高权重仍然压过「到期积分多」：busy(50) > expiring(0)
    assert Scheduler().select([c for c in pool if c.credential_id != "hot"],
                              set(), NOW) == "busy"
    # 权重打平才退回原链：到期积分多者优先
    tied = [cand("a", health=90, routing_weight=5),
            cand("b", health=90, routing_weight=5,
                 expiry_ladder=[(NOW + 600, 500.0)])]
    assert Scheduler().select(tied, set(), NOW) == "b"


def test_select_negative_weight_ranks_last_in_tier():
    """负权重 = 备用号：同档内排最后，哪怕它到期积分最多。"""
    pool = [cand("normal", health=90),
            cand("standby", health=90, routing_weight=-10,
                 expiry_ladder=[(NOW + 600, 999.0)])]
    assert Scheduler().select(pool, set(), NOW) == "normal"


def test_select_weight_never_crosses_health_tier():
    """权重不是准入条件：exhausted / unknown 号即使权重拉满也不能越过 known。"""
    pool = [cand("known", health=60),
            cand("dead", health=EXHAUSTED, routing_weight=1000),
            cand("unknown", health=None, routing_weight=1000)]
    assert Scheduler().select(pool, set(), NOW) == "known"
    assert Scheduler().select([pool[1], pool[2]], set(), NOW) == "unknown"


def test_select_without_weight_keeps_existing_order():
    """全默认（None/0）时排序与补该列前一致：到期积分仍压过健康度。"""
    pool = [cand("steady", health=95),
            cand("burn", health=10, expiry_ladder=[(NOW + 600, 100.0)]),
            cand("zero", health=99, routing_weight=0)]
    assert Scheduler().select(pool, set(), NOW) == "burn"


def test_credit_with_balance_left_cools_only_the_model_for_minimax():
    """余额还在却 402：只锁这个模型（M4 要购买），不能把同号其他模型一起锁到次日。"""
    s = Scheduler()
    out = s.note_error(cand(provider="minimax_code", quota_remaining=799.51),
                       ErrKind.CREDIT, NOW, model="MiniMax-M4")
    assert out.cooling_until is None            # 账号级冷却不写
    assert out.cooling_kind == ""               # 模型级条目不带账号级来源
    assert out.model_cooldowns["MiniMax-M4"].reason == "blocked"
    assert out.model_cooldowns["MiniMax-M4"].cooling_until == NOW + BLOCKED_BASE_SECONDS


def test_credit_with_zero_balance_still_cools_account_for_minimax():
    """账号真的没积分（账本 0）时仍按账号级冷却到次日 04:00，别每轮空撞。"""
    out = Scheduler().note_error(
        cand(provider="minimax_code", quota_remaining=0.0),
        ErrKind.CREDIT, NOW, model="MiniMax-M3.1-Flash")
    assert out.cooling_until == next_credit_reset(NOW)
    assert out.model_cooldowns is None


def test_credit_with_balance_left_is_account_level_for_other_providers():
    """其它渠道的 402 语义仍是「整账号余额不足」，不能顺带改成模型级。"""
    out = Scheduler().note_error(cand(provider="trae", quota_remaining=10),
                                 ErrKind.CREDIT, NOW, model="m")
    assert out.cooling_until == next_credit_reset(NOW)


# ------------------------------------------------------------------ 延迟档


def test_select_latency_ranks_reorder_within_same_score():
    """延迟档：同健康档同分内按 p50 升序（快者优先），credential_id 仍是兜底。"""
    pool = [cand("slow", health=90), cand("fast", health=90)]
    # 无延迟数据（None / 空表）：退回 credential_id 兜底，顺序与关闭时一致
    assert Scheduler().select(pool, set(), NOW) == "fast"
    assert Scheduler().select(pool, set(), NOW, latency_ranks={}) == "fast"
    # 有数据：p50 小者优先，压过 id 字典序
    assert Scheduler().select(pool, set(), NOW,
                              latency_ranks={"slow": 900.0, "fast": 120.0}) == "fast"
    assert Scheduler().select(pool, set(), NOW,
                              latency_ranks={"slow": 90.0, "fast": 800.0}) == "slow"


def test_select_latency_without_samples_sorts_after_sampled():
    """样本不足（聚合层不返回该键）排在有样本的之后，即使它 id 更靠前。"""
    pool = [cand("aaa", health=90), cand("zzz", health=90)]
    assert Scheduler().select(pool, set(), NOW,
                              latency_ranks={"zzz": 500.0}) == "zzz"


def test_select_latency_never_crosses_health_tier_or_expiry():
    """延迟是偏好不是准入：健康度更差、到期积分更多的号不能靠延迟越过。"""
    pool = [cand("known", health=90), cand("unknown", health=None)]
    assert Scheduler().select(pool, set(), NOW,
                              latency_ranks={"known": 5000.0, "unknown": 1.0}) == "known"
    expiring = [cand("steady", health=90),
                cand("burn", health=90, expiry_ladder=[(NOW + 600, 100.0)])]
    assert Scheduler().select(expiring, set(), NOW,
                              latency_ranks={"steady": 1.0, "burn": 900.0}) == "burn"


def test_select_latency_default_off_is_byte_identical():
    """开关关闭（latency_ranks=None）时排序键与改动前逐字节一致。"""
    pool = [cand("b", health=90, quota_remaining=5.0),
            cand("a", health=90, quota_remaining=5.0),
            cand("c", health=90, quota_remaining=9.0)]
    assert Scheduler().select(pool, set(), NOW) == "c"
    assert Scheduler().select(pool, set(), NOW, latency_ranks=None) == "c"


# ------------------------------------------------------------------ 成本档


def test_select_cost_ranks_cheapest_first_within_same_score():
    """成本档：同健康档同分内按实测单价升序（便宜者优先），credential_id 兜底。"""
    pool = [cand("dear", health=90), cand("cheap", health=90)]
    # 无成本数据（None / 空表）：退回 credential_id 兜底，顺序与关闭时一致
    assert Scheduler().select(pool, set(), NOW) == "cheap"
    assert Scheduler().select(pool, set(), NOW, cost_ranks={}) == "cheap"
    # 有数据：单价小者优先，压过 id 字典序
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={"dear": 0.002, "cheap": 0.001}) == "cheap"
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={"dear": 0.001, "cheap": 0.002}) == "dear"


def test_select_cost_without_samples_sorts_after_sampled():
    """样本不足（聚合层不返回该键）排在有数据的之后，即使它 id 更靠前。"""
    pool = [cand("aaa", health=90), cand("zzz", health=90)]
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={"zzz": 0.001}) == "zzz"


def test_select_cost_never_crosses_health_tier_or_expiry():
    """成本是偏好不是准入：健康度更差、到期积分更多的号不能靠便宜越过。"""
    pool = [cand("known", health=90), cand("unknown", health=None)]
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={"known": 0.9, "unknown": 0.001}) == "known"
    expiring = [cand("steady", health=90),
                cand("burn", health=90, expiry_ladder=[(NOW + 600, 100.0)])]
    assert Scheduler().select(expiring, set(), NOW,
                              cost_ranks={"steady": 0.001, "burn": 0.9}) == "burn"


def test_select_cost_ranks_precede_latency_ranks():
    """两档同开：先比便宜，再比快（成本键插在延迟键之前）。"""
    pool = [cand("fast", health=90), cand("cheap", health=90)]
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={"fast": 0.002, "cheap": 0.001},
                              latency_ranks={"fast": 10.0, "cheap": 900.0}) == "cheap"
    # 成本打平（都无数据）时仍由延迟决出
    assert Scheduler().select(pool, set(), NOW,
                              cost_ranks={},
                              latency_ranks={"fast": 10.0, "cheap": 900.0}) == "fast"


def test_select_cost_default_off_is_byte_identical():
    """开关关闭（cost_ranks=None）时排序键与改动前逐字节一致。"""
    pool = [cand("b", health=90, quota_remaining=5.0),
            cand("a", health=90, quota_remaining=5.0),
            cand("c", health=90, quota_remaining=9.0)]
    assert Scheduler().select(pool, set(), NOW) == "c"
    assert Scheduler().select(pool, set(), NOW, cost_ranks=None) == "c"

def test_note_error_restricted_degrades_health():
    """RESTRICTED 是凭证级不可用：冷却同时把 health 降到 0（不是禁用）。"""
    out = Scheduler().note_error(cand(), ErrKind.RESTRICTED, NOW)
    assert out.health == 0 and not out.disabled
