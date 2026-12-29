"""调度器：选号 + 冷却状态机 + pin（三态健康度）。

纯逻辑：操作 Candidate 数据类，不碰数据库；持久化由调用方完成。
这样 100% 覆盖可以用假数据达成。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import live
from ..provider.base import (
    MODEL_SCOPED_KINDS,
    NO_PENALTY_KINDS,
    QUEUE_MAX_WAIT_SECONDS,
    ErrKind,
)

logger = logging.getLogger(__name__)

# 与签到、限额护栏同一时区：上游的「每日」按北京时间切（见 tasks/checkin）。
_CN_TZ = ZoneInfo("Asia/Shanghai")

PLAN_COOLDOWN_SECONDS = 12 * 3600
SOFT_COOLDOWN_SECONDS = 60
OTHER_COOLDOWN_SECONDS = 10 * 60
# 账号被上游风控限制：REQ-67 统一取现有冷却分级的最长档 12 小时起步。上游解除
# 时间不可控、也不会通知，永久 disabled 只能人工 revive，反而逼着人去反复撞；
# 但 2h/3h 的短冷却会在「还封着」时反复探路（每次探路都是新的异常调用）。12h
# 到期后由半开探测只放 1 个请求试运行：成功恢复、失败重新冷却。
RESTRICTED_COOLDOWN_SECONDS = 12 * 3600
# 11140 是「账号被上游定性」而不是定时冷却：同一账号反复被限说明整批账号同源，
# 每次到期原样再撞正是上游点名的自动化重试模式（2026-10-27 实测一天撞了 4 轮）。
# 按命中次数指数退避，封顶 7 天；上游真的给了更晚的 Retry-After 仍按 24h 上限采纳。
RESTRICTED_COOLDOWN_MAX_SECONDS = 7 * 86400
# 小浣熊的账号级风控（200108 / 200109）自成一档：它的封禁时长有实测分布，与
# CodeBuddy 11140 的「定性封号」不是一回事，套用 2h/7d 两边都错。
#
# 200109「检测到异常调用或非官方客户端访问…限制将在几小时后自动解除」：取下界
# 3h（本档的 base）。2026-12-07 实测：055920 命中后 2h33m 仍回 200109
# （23:57:25 再撞、冷却重计），6203 命中后 3h21m 已恢复（20:33:38 → 23:54:36）。
# 4h 偏保守，2h33m 又不够，故取 3h；提前探测会重置冷却并再记一次「异常调用」。
#
# 200108「检测到当前账号存在异常调用」的封禁有实测标定（2026-11-30 用
# 11-23~11-29 数据重算，n=36 次命中，量「命中到该账号下一次真正成功」的间隔）：
# min=0min、p25=248min、中位=388min、p75=731min、max=870min；≤480min 覆盖
# 24/36，≤1440min 覆盖 36/36——**没有超过 24h 的**。它由 provider 在 raise 时
# 带上 12h 的 `retry_at` 抬高下界（见 `provider/raccoon/events.py`），不在这里
# 写死：两个码共用 `ErrKind.RESTRICTED`，调度器分不出来。
#
# 天花板取 24h：200108 的实测上界就是 1440min，再长没有依据、只会白闲置。
RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS = 12 * 3600
RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS = 24 * 3600
# 灵犀的「对话通路权限被收回」（`PermissionDenied`）自成一档。
#
# 与上面两档的区别是**不会自己好**：CodeBuddy 11140 / 小浣熊 200108 都是上游
# 按账号/IP 的临时限制，到期自动解除；灵犀这一条是账号的**通路权限**没了
# （cookie 完全有效、账号面 profile/balance/tasks/plans 全 200、额度也在），
# 2026-12-01 实测三个账号 × 四条通路（agent-runtime HTTP / cowork_web WS /
# cowork_client WS / ai-gateway）× 10 个 X-Client-Type 枚举值全 403。
#
# 故：首枪 6h 起步（比 2h 保守——反复重撞是上游判「自动化」的证据，而这次
# 已经不是临时限制），按命中次数翻倍、封顶 3 天（不是 7 天：若上游只是灰度
# 回滚，一周的静默代价太大；3 天后半开撞一次的成本可以接受）。
LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS = 6 * 3600
LINGXI_PERMISSION_DENIED_MAX_SECONDS = 3 * 86400
ERR_THRESHOLD = 3
MAX_ROTATE = 3

# 冷却来源属于「上游点名恢复时刻」的分类：人工 `revive` **保留**这些冷却
# （清掉只会立刻再撞一次上游），要强制清除须显式 `force=True`。
# 不含 MODEL/BLOCKED/CONCURRENCY（模型级条目，revive 一律清）、REQUEST/CONTEXT/
# NETWORK/UPSTREAM_PROTOCOL/CAPABILITY/ENDPOINT（零冷却）、OTHER（本地累计冷却，清掉无害）。
# QUEUE 在**上游点名等待秒数**时会写一段短冷却（见 `note_error` 的 QUEUE 分支），
# 恢复时也保留——它同样是上游点名的恢复时刻，清掉会让并发请求立刻再撞一次。
# 与 `note_error` 里写 `cooling_kind` 的分支必须同步：漏一处，该类的冷却
# 就会被 revive 静默解掉。
UPSTREAM_COOLDOWN_KINDS = frozenset({
    ErrKind.SOFT.value, ErrKind.CREDIT.value,
    ErrKind.PLAN.value, ErrKind.RESTRICTED.value, ErrKind.QUEUE.value,
})
# 模型级限流（6004）软冷却基数与封顶（有界指数退避）
MODEL_COOLDOWN_SECONDS = 600
MODEL_COOLDOWN_MAX_SECONDS = 2 * 3600
# 并发会话打满（CodeArts TM.00001041）：它是「在途满了」的瞬态信号，不是额度
# 耗尽——在途请求排空即恢复（实测 CodeArts 平均 9s、最大 38s），首枪 60s 覆盖
# 排空加余量，**不套 MODEL 的 600s 起步**（会把一次瞬态打满变成 10min 起不可用）。
CONCURRENCY_COOLDOWN_SECONDS = 60
# 但「冷却到期后不久又被打满」不是瞬态：上游的窗口还没恢复，继续 60s 重 armed
# 只是白撞。raccoon 实测（logs/launchd.err.log，2026-11-15）：125 次
# `user_model_rate_limited` 分布在 3 个凭证上，相邻命中间隔 122 个——≤150s 38 个、
# 151–300s 41 个、>300s 43 个。间隔 >300s 才算新的一轮（该号空闲足够久，偶发
# 打满不该被永久抬到封顶）。
# 因此同一命中链按 2 倍升级；封顶按渠道分档（默认 5min，长窗口渠道见下）。
# 链判定用「到期后 240s 内再次命中」：首枪冷却 60s，等价于相邻间隔 ≤300s，
# 实测覆盖 79/122 个间隔（原 90s 门槛只覆盖 38 个）。
CONCURRENCY_COOLDOWN_MAX_SECONDS = 300
CONCURRENCY_CHAIN_GAP_SECONDS = 240
# 上游窗口长度按渠道分档：CodeArts 的「并发会话数」在排空后数十秒内恢复，5min 封顶
# 足够；小浣熊的 429 `user_model_rate_limited` 不是「在途满了」而是**账号×模型的
# 频率窗口**——2026-11-15 实测：三个凭证闲置 28 分钟后首个请求仍全部 429，且
# 156 次 429 到同凭证下次成功的间隔中位数 1522s（10% 分位 231s、75% 分位 2530s），
# 只有 22/156 在 5 分钟内恢复。按 5min 封顶等于每 5 分钟白撞一次（一波三号 = 3 次）。
# 故该渠道封顶抬到 30min：首枪仍 60s（快速试错），链式翻倍收敛到实测恢复量级。
CONCURRENCY_LONG_WINDOW_PROVIDERS = frozenset({"raccoon"})
CONCURRENCY_LONG_WINDOW_MAX_SECONDS = 30 * 60
# 同一 (provider, model) 的并发打满在短窗口内被**第二个不同凭证**再命中：
# 是上游对整组限流（raccoon 实测 2026-11-15：14 波三凭证同秒 429），单凭证链式
# 冷却治不了——升到封顶档，别让剩余号逐个白撞。窗口用 90s：burst 三号常在同秒
# 触发，90s 足够捕获整波又不至于把后续偶发打满误判成整组限流。
CONCURRENCY_BURST_WINDOW_SECONDS = 90
# 「该后端无此模型」（11102）负缓存：6h 起，翻倍封顶 24h
BLOCKED_BASE_SECONDS = 6 * 3600
BLOCKED_MAX_SECONDS = 24 * 3600
BLOCKED_SHIFT_MAX = 2
# 「余额不足」（402 / 14018）硬冷却的目标时刻：次日 04:00（签到任务全天恢复）
CREDIT_RESET_HOUR = 4
# 402 也按**模型级**处理的渠道：账号明明还有余额，402 只可能是「这个模型要
# 额外购买 / M Plan」，锁整个账号会让同号其余模型一起不可用。实测 MiniMax
# Code 免费号的 M4 直接回 402 `insufficient_balance_error`，而 M3.1-Flash
# 同一时刻正常——按账号级冷却等于把 799 积分锁到次日 04:00。
CREDIT_MODEL_SCOPED_PROVIDERS = frozenset({"minimax_code"})
# 主到期排序窗口：把「距到期 ≤ 该时长」的额度加总，作为选号第一排序指标（多者先用）
# CodeBuddy 是每日 100 积分 × N 的小包，36h 覆盖今天与后天的到期点；
# CodeArts 的每日积分池（1000 万 token 折 1000 积分）0 点清零，到期点始终落在该窗口内
# （故只要有额度就先烧它）
EXPIRY_WINDOW_SECONDS = 36 * 3600
# 次要到期排序窗口：仅当主指标打平（最常见的是都为 0）时才启用，避免只看 36h
# 而漏掉一周内仍会过期的额度。7 天覆盖 CodeBuddy 一个完整的小包到期周期
SECONDARY_EXPIRY_WINDOW_SECONDS = 7 * 86400
# 采用上游 `Retry-After` 时刻时的上界：再长也最多冷却到 24h 后。上游给的
# 恢复时刻可能是「本月配额用完」那类远期值，照单全收等于把号永久移出池子
# （还会让统计里的「冷却剩余」显示成几个月）。
RETRY_AT_MAX_SECONDS = 24 * 3600


def expiring_credits(
    ladder: list[tuple[int, float]] | None,
    window_seconds: int,
    now: int,
) -> float:
    """窗口内即将到期的额度：`now < 到期 <= now + window` 的各包剩余之和。

    窗口 ≤0 或无阶梯（渠道无到期信息）为 0。调度排序与管理台展示共用此口径。
    单位统一为积分（CodeArts 的上游 token 已在解析层折成积分），排序只比数值。
    """
    if not ladder or window_seconds <= 0:
        return 0
    return sum(
        amount for expiring_at, amount in ladder
        if now < expiring_at <= now + window_seconds
    )


def expiry_windows(primary: int, secondary: int) -> tuple[int, int]:
    """生效的主/次到期窗口：主窗口 ≤0 视为关闭整套到期排序，次窗口一并归零。

    两级是同一条排序链的两档，主窗口是总开关；若不联动，只关主窗口时
    次窗口仍会单独排序，「关闭到期指标」的既有语义就被悄悄改掉了。
    选号（Scheduler）与管理台展示（list_all）共用此函数，界面数字与
    选号顺序不会漂移。
    """
    if primary <= 0:
        return 0, 0
    return primary, secondary


@dataclass(frozen=True)
class ModelCooldown:
    """一条 (凭证, 模型) 冷却记录（含退避次数，供指数升级）。

    `reason` 区分「模型级限流」与「该后端无此模型」负缓存：两者冷却时长
    与清除条件不同——限流对齐上游重置墙钟（成功后也不解除），负缓存
    一旦该模型在成功响应里出现就说明该账号其实有这个模型，立即清掉。
    """

    cooling_until: int = 0
    hits: int = 0
    reason: str = "model"


def next_credit_reset(now: int) -> int:
    """距现在最近的下一个**北京时间** 04:00（余额耗尽等签到恢复）。

    凌晨 00:00–04:00 之间返回当天 04:00（此时签到尚未跑，等当天签到即可恢复）；
    04:00 及之后返回次日 04:00。

    时区固定 Asia/Shanghai，**不看进程本地时区**：签到任务的日界是北京时间
    （见 `tasks/checkin`），两者必须同源。此前用 `time.localtime/mktime`，
    容器 TZ≠CN 时冷却会比签到早或晚几小时解除，出现「刚重置又撞额度」或
    「签到已恢复但号还在冷却」。
    """
    local = datetime.fromtimestamp(now, _CN_TZ)
    reset = local.replace(hour=CREDIT_RESET_HOUR, minute=0, second=0, microsecond=0)
    if local.hour >= CREDIT_RESET_HOUR:
        reset += timedelta(days=1)
    return int(reset.timestamp())


def model_cooldown_duration(hits: int) -> int:
    """模型级软冷却时长：基数起按命中次数翻倍，封顶 MODEL_COOLDOWN_MAX_SECONDS。"""
    if hits <= 1:
        return MODEL_COOLDOWN_SECONDS
    return min(MODEL_COOLDOWN_SECONDS << (hits - 1), MODEL_COOLDOWN_MAX_SECONDS)


def blocked_backoff_duration(hits: int) -> int:
    """负缓存 TTL：BLOCKED_BASE 起按 `1 << min(hits-1, BLOCKED_SHIFT_MAX)` 放大，封顶。"""
    shift = min(max(hits - 1, 0), BLOCKED_SHIFT_MAX)
    return min(BLOCKED_BASE_SECONDS << shift, BLOCKED_MAX_SECONDS)


def restricted_backoff(provider: str | None = None) -> tuple[int, int]:
    """账号级风控的 (首枪时长, 天花板)：按渠道分档。

    两档差异是**实测分布**决定的，不能共用一个常量：

    * 小浣熊（`raccoon`）：`200108` 的封禁全部落在 24h 内（n=36，中位 388min），
      故天花板取 24h——7 天会让一次误判把号闲置一周，而 2h 起步又会让大多数
      命中在「还封着」的时候就去探一次，那次探路本身就是新的「异常调用」。
      下界按 `200109` 的实测取 3h（2h33m 仍封、3h21m 已恢复）；`200108` 由 provider 附带的 12h
      `retry_at` 抬上去（见 `clamp_retry_at`），两者才能同一分类不同时长。
    * 灵犀（`lingxi`）：`PermissionDenied` 是**账号对话通路权限被收回**，
      cookie 与额度都还在（见 `LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS`）。
      6h 起步、3 天封顶：它不像临时风控那样会自己好，但也不能锁一周。
    * 其余渠道（CodeBuddy 11140 一类「账号被定性」）：2h 起步、7 天封顶，保持
      历史口径不变。
    """
    if provider == "raccoon":
        return (RACCOON_CLIENT_BLOCKED_COOLDOWN_SECONDS,
                RACCOON_RESTRICTED_COOLDOWN_MAX_SECONDS)
    if provider == "lingxi":
        return (LINGXI_PERMISSION_DENIED_COOLDOWN_SECONDS,
                LINGXI_PERMISSION_DENIED_MAX_SECONDS)
    return RESTRICTED_COOLDOWN_SECONDS, RESTRICTED_COOLDOWN_MAX_SECONDS


def concurrency_cooldown_cap(provider: str | None = None) -> int:
    """并发/频率打满的冷却封顶：长窗口渠道 30min，其余 5min（见常量注释）。"""
    return (CONCURRENCY_LONG_WINDOW_MAX_SECONDS
            if provider in CONCURRENCY_LONG_WINDOW_PROVIDERS
            else CONCURRENCY_COOLDOWN_MAX_SECONDS)


def concurrency_cooldown_duration(hits: int, provider: str | None = None) -> int:
    """并发/频率打满的冷却时长：首枪 60s，同一命中链按 2 倍升级，按渠道封顶。

    `hits` 是该 (凭证, 模型) 命中链内的第几次（链的界定见
    `CONCURRENCY_CHAIN_GAP_SECONDS`）。封顶分两档：默认 5min（CodeArts 一类
    「在途排空即恢复」的并发上限）；`CONCURRENCY_LONG_WINDOW_PROVIDERS`
    里的渠道是账号×模型的分钟级频率窗口（小浣熊实测恢复中位数 25min），
    封顶 30min——继续 5min 重 armed 只是白撞。两档都低于 MODEL 的 2h：
    这仍是窗口限流，不是额度或账号故障。
    """
    cap = concurrency_cooldown_cap(provider)
    return min(CONCURRENCY_COOLDOWN_SECONDS << max(hits - 1, 0), cap)


def clamp_retry_at(retry_at: int | None, now: int, fallback: int) -> tuple[int, bool]:
    """上游恢复时刻 → 实际冷却截止时刻；返回 (截止时刻, 是否采用了上游值)。

    双端钳制（计划 A2）：

    - **下界**：该 ErrKind 的现有常量冷却。上游给 0 / 过去时刻 / 比本地策略
      还短的时刻都回落常量——`Retry-After: 0` 会让同一个号在冷却刚写下的
      瞬间又变可选，被反复打爆（上游越是限流越容易被轮询放大）。
    - **上界**：`RETRY_AT_MAX_SECONDS`（24h）。上游报「下个月恢复」也不该
      把一个号移出池子整整一个月。

    返回值第二项供日志打「采用上游时刻 X（原常量 Y）」——只有真的采用了
    上游值才值得记一行，否则日志会被每个普通错误刷满。
    """
    constant = now + fallback
    if retry_at is None:
        return constant, False
    upper = now + RETRY_AT_MAX_SECONDS
    if retry_at <= constant:
        # 缺省 / 过去时刻 / 比本地常量还短：一律按常量（含 clamp 下界语义）
        return constant, False
    if retry_at >= upper:
        return upper, True
    return retry_at, True


@dataclass(frozen=True)
class Candidate:
    """一条可调度凭证的调度相关快照。"""

    credential_id: str
    provider: str
    health: int | None = None          # None=unknown；0-100=known；-1=exhausted
    cooling_until: int | None = None
    disabled: bool = False
    enabled: bool = True
    err_count: int = 0
    pinned: bool = False
    quota_remaining: float | None = None   # 账户剩余积分；同健康度平级时多者优先
    cycle_end: int | None = None       # 额度最早到期（epoch）；无到期信息的渠道为 None
    expiry_ladder: list[tuple[int, float]] | None = None  # [(到期 epoch, 该包剩余额度)]
    # 本凭证请求**当前模型**的消耗倍率（credit_rate）：executor 按模型目录现查
    # 注入。0 = 免费渠道，参与「免费优先」排序档（见 Scheduler.select）；
    # None = 未知 / 该模型无倍率数据，不参与。
    credit_rate: float | None = None
    # 本凭证**当前在途请求数**（InflightGuard 现查注入）。用作「最少连接」负载
    # 键：并发请求摊到空闲号，避免全部压在同一凭证上（见 Scheduler.select）。
    # 0 = 空闲（含未装配在途护栏的部署，此时恒 0，排序退回原链）。
    inflight: int = 0
    # 管理员的显式调度权重（credentials.routing_weight）：NULL/0 = 默认，
    # 正数越优先、负数越靠后。排在健康分档之后、其余偏好之前（见 select），
    # 因此能压过免费优先 / 在途分摊 / 到期额度，但永远不能把 exhausted（-1）
    # 或 unknown 的号顶到 known 前面。
    routing_weight: int | None = None
    # (凭证, 模型) 冷却表：model → ModelCooldown。模型级限流只写这里，
    # 不写 cooling_until，因此同账号的其他模型仍然可选
    model_cooldowns: Mapping[str, ModelCooldown] | None = None

    def expiry_credits(self, now: int, window: int) -> float:
        """窗口内即将到期的积分总量（不含已过期与已用完的包）。

        窗口 ≤ 0 或渠道无到期信息时恒为 0，选号退回健康度排序。
        """
        return expiring_credits(self.expiry_ladder, window, now)

    def model_cooling_until(self, model: str | None) -> int | None:
        """该模型在本凭证上的冷却截止时刻；无模型级冷却返回 None。"""
        if not model or not self.model_cooldowns:
            return None
        entry = self.model_cooldowns.get(model)
        return entry.cooling_until if entry is not None else None

    def is_selectable(self, now: int, model: str | None = None) -> bool:
        if self.disabled or not self.enabled:
            return False
        if self.cooling_until is not None and self.cooling_until > now:
            return False
        model_until = self.model_cooling_until(model)
        return not (model_until is not None and model_until > now)

    @property
    def exhausted(self) -> bool:
        """已探明额度耗尽（余额确认为 0）。

        只认**有具体数值**的 `quota_remaining <= 0`：`health == -1` 还包括
        「总量缺失」这一支（如 copilot 无限额度返回 `remaining=None,total=None`
        时 `health_score` 也判 -1），那并不是「用完了」，拿它当不可选会误杀
        无限量号。未探测（None）同样不算——未知不等于用完了（与 `health_score`
        三态口径一致）。
        """
        return self.quota_remaining is not None and self.quota_remaining <= 0


@dataclass(frozen=True)
class ErrorOutcome:
    """note_error 的结果：调用方据此持久化。"""

    disabled: bool = False
    # 硬禁用时写进 `credentials.disabled_reason` 的**可操作原因**；空串表示
    # 调用方没有更精确的说法，落库回落到历史的 "session dead"。由 executor
    # 在 DEAD 时按 provider 识别（如 CodeBuddy 11140 = 账号被风控限制，需申诉）。
    disabled_reason: str = ""
    cooling_until: int | None = None
    # 冷却来源（ErrKind 值），写入 `credentials.cooling_kind`：`revive` 据此
    # 区分「上游点名恢复时刻」的冷却（soft/credit/plan/restricted，保留）与
    # 其余本地冷却（清除）。空串 = 本次不写该列。
    cooling_kind: str = ""
    err_count: int = 0
    # 凭证健康度降级（None = 本次不改）：账号级 RESTRICTED 置 0，让调度排序
    # 把它排到同档最后；额度探测写回时会恢复真实比值，不是永久禁用。
    health: int | None = None
    # 模型级条目：model → ModelCooldown（仅 MODEL/BLOCKED 产生），
    # 由调用方按该映射写库；账号级冷却出现时这里恒为空（互斥）
    model_cooldowns: Mapping[str, ModelCooldown] | None = None


class Scheduler:
    def __init__(
        self,
        *,
        max_rotate: int = MAX_ROTATE,
        err_threshold: int = ERR_THRESHOLD,
        plan_cooldown: int = PLAN_COOLDOWN_SECONDS,
        soft_cooldown: int = SOFT_COOLDOWN_SECONDS,
        other_cooldown: int = OTHER_COOLDOWN_SECONDS,
        expiry_window: int = EXPIRY_WINDOW_SECONDS,
        secondary_expiry_window: int = SECONDARY_EXPIRY_WINDOW_SECONDS,
    ) -> None:
        self.max_rotate = max_rotate
        self.err_threshold = err_threshold
        # 到期窗口可热更：存「取值器」而不是快照，每次选号读当前值。
        # expiry_windows 的归一化（主窗口 ≤0 → 次窗口一并归零）必须同步在
        # 读取时做，否则热更把主窗口改成 0、次窗口仍会单独参与排序。
        self._expiry_window = live(expiry_window)
        self._secondary_expiry_window = live(secondary_expiry_window)
        self._cooldowns = {
            ErrKind.PLAN: plan_cooldown,
            ErrKind.SOFT: soft_cooldown,
            ErrKind.OTHER: other_cooldown,
        }
        # 整组并发打满的检测状态（进程内，重启即清——429 是瞬态，丢了无害）：
        # (provider, model) → (首中时刻, 已命中的凭证集合)。只在 CONCURRENCY
        # 命中时写，见 `_concurrency_burst`。
        self._concurrency_bursts: dict[tuple[str, str], tuple[int, set[str]]] = {}

    @property
    def expiry_window(self) -> int:
        """生效的主窗口（含归一化）；只读，供展示与测试断言。"""
        return expiry_windows(self._expiry_window(), self._secondary_expiry_window())[0]

    @property
    def secondary_expiry_window(self) -> int:
        """生效的次窗口；主窗口 ≤0 时恒为 0（与 expiry_windows 同口径）。"""
        return expiry_windows(self._expiry_window(), self._secondary_expiry_window())[1]

    # ---------------------------------------------------------------- 选号

    def select(self, candidates: Iterable[Candidate], tried: set[str],
               now: int, *,
               cost_ranks: Mapping[str, float] | None = None,
               latency_ranks: Mapping[str, float] | None = None) -> str | None:
        """返回应使用的 credential_id；无可用的返回 None。

        排序规则：**免费优先**（候选中存在 x0 免费渠道时，免费渠道整体排前；
        仅当本次候选带有倍率数据——executor 注入的 credit_rate——才生效）→
        pin 优先 → **在途最少优先**（最少连接负载均衡）→ 主窗口（36h）内即将
        到期额度多者优先 → 次窗口（7 天）内即将到期额度多者优先 → known 降序
        → unknown → exhausted 垫底 → 健康度打平时**账户剩余积分多者优先**。

        **为什么在途插在到期额度之前**：到期/健康度是**静态**指标，按它们排出的
        次序是确定的——所有并发请求会算出同一个最优号并全部压上去（实测
        codebuddy_intl 六个号健康度同为 100、余额 440~470，排序退化到最后一键
        「余额多者」，2 小时里一个号吃了 180+ 次、其余基本闲置；上游把它按
        账号限流时整池跟着不可用）。在途数把「正在被占用的号」排到后面，并发
        自动摊到空闲号（满载后仍按原链选，等价于 round-robin）；而**顺序**请求
        在途恒为 0，不受影响，仍按到期/健康度选。免费档压过在途：省下的真金
        白银优先于分摊负载。

        到期额度优先于健康度：快过期的先用掉，避免白丢；但免费优先又压过
        到期额度——省下的真金白银比「几百积分快过期先用」值钱（CodeBuddy 36h
        窗口到期积分实测峰值 ~400，而免费渠道跑一条中等回复就省几十积分、
        长会话累计破百）。两级窗口按字典序比较，主窗口打平（含都为 0）时才轮到
        次窗口，再打平才比健康度。剩余积分只作健康度的**打平键**，不会越级把低
        健康度的高余额号顶上去（健康度是「剩余/总量」比例，101% 也只是 100，
        同比例下多留些余额以备后用）。主窗口 ≤0 视为关闭整套到期排序（次窗口
        一并归零，见 `expiry_windows`），此时退回「在途 + 健康度」排序。

        模型级冷却的过滤由调用方在候选集上完成（executor._select）：
        每个候选要按**自己所属上游**的原始模型名查冷却表，选号器不掌握
        provider→模型名 的映射，硬塞进来只会造成两处各查一半。

        **管理员权重**（`Candidate.routing_weight`）：只在**同一健康分档内**做
        稳定重排（权重高者优先），再接回其余档。因此高权重能压过免费优先 /
        在途分摊 / 到期额度，但永远不能让 exhausted 或 unknown 的号越过 known
        档——权重是偏好，不是准入条件。全 0（默认）时排序与无该字段时一致。

        **成本档**（`cost_ranks`，默认 None = 关闭）：`{credential_id: 实测单价}`，
        由调用方按**当前模型**聚合后注入（数据源见 `engine/cost.py`）。插在延迟
        档之前——即同健康档同分内先比便宜，再比快；样本不足/无数据的凭证排在
        有数据的之后，credential_id 仍是最终兜底。None 或空表时该键恒为同一值，
        排序与关闭时逐字节一致。

        **延迟档**（`latency_ranks`，默认 None = 关闭）：`{credential_id: p50 毫秒}`,
        由调用方按**当前模型**聚合后注入（数据源见 `engine/latency.py`）。插在
        剩余积分之后、credential_id 之前——即同健康档同分内先比延迟，样本不足/
        无数据的凭证排在有样本的之后，credential_id 仍是最终兜底。None 或空表
        时该键恒为同一值，排序与关闭时逐字节一致。
        """
        pool = [
            c for c in candidates
            if c.is_selectable(now) and c.credential_id not in tried
        ]
        # 已探明额度耗尽（`quota_remaining <= 0`）的号：只要池里还有**没耗尽**的
        # 候选，就不选它（issue #352）——否则 CodeArts 这类「余额按天重置、到期
        # 积分排序靠前」的渠道会在积分烧光后仍被优先挑中，反复撞上游 400。
        # 池里**全是**耗尽号时保留原行为（照常可选）：此时选一个去试，让本次
        # 请求以 400/额度错误收口并冷却到次日 04:00（`_credit_if_exhausted` 会
        # 把本地已探明耗尽的 kind 升为 CREDIT），比直接 503 更能保留「也许刚好
        # 恢复」的机会，且不会把「无可用」变成没有 Retry-After 的裸 503。
        healthy = [c for c in pool if not c.exhausted]
        if healthy:
            pool = healthy
        if not pool:
            return None
        pinned = [c for c in pool if c.pinned]
        free_present = any(c.credit_rate == 0 for c in pool)
        primary, secondary = expiry_windows(
            self._expiry_window(), self._secondary_expiry_window())
        chosen = sorted(
            pinned or pool,
            key=lambda c: (_free_first_rank(c, free_present),
                           c.inflight,
                           -c.expiry_credits(now, primary),
                           -c.expiry_credits(now, secondary),
                           _rank(c.health), -(_health_value(c.health)),
                           -_remaining_value(c.quota_remaining),
                           _cost_rank(c.credential_id, cost_ranks),
                           _latency_rank(c.credential_id, latency_ranks),
                           c.credential_id),
        )
        # 管理员权重只调整**同一健康分档内**的次序：先把该档按权重稳定重排，
        # 再接回其余档。这样默认（全 0）时排序与补该列前逐字节一致，也永远
        # 不会让 exhausted / unknown 的号借权重越过 known 档（权重是偏好，
        # 不是准入条件，见 Candidate.routing_weight）。
        if any(c.routing_weight for c in chosen):
            lead = _rank(chosen[0].health)
            same = [c for c in chosen if _rank(c.health) == lead]
            same.sort(key=lambda c: -_weight_value(c.routing_weight))
            chosen = same + [c for c in chosen if _rank(c.health) != lead]
        return chosen[0].credential_id

    def should_rotate(self, attempts: int) -> bool:
        """还能继续换号吗（已真正尝试 < max_rotate 次）。

        入参是**实际打过的凭证数**，不是 `tried` 集合大小：INVALID 时
        `_skip_provider` 会把该上游全部凭证塞进 `tried`（只用于排除候选），
        用集合大小当预算会让「一个不认模型的上游占满 3 个名额」，从而永远
        试不到真正持有该模型的上游（H2）。
        """
        return attempts < self.max_rotate

    # ------------------------------------------------------------ 结果反馈

    def _concurrency_burst(self, provider: str, model: str, credential_id: str,
                           now: int) -> bool:
        """(provider, model) 在窗口内已被**另一个不同凭证**打满 → 整组限流。

        返回 True 时调用方应把本次冷却升到封顶档。首个命中只登记（False）；
        窗口过期或未见过则作为新一轮起点（False）。同一凭证重复命中不算
        整组信号（那是它自己的命中链，走 `concurrency_cooldown_duration`）。
        """
        key = (provider, model)
        state = self._concurrency_bursts.get(key)
        if state is None or now - state[0] > CONCURRENCY_BURST_WINDOW_SECONDS:
            self._concurrency_bursts[key] = (now, {credential_id})
            return False
        seen = state[1]
        if credential_id in seen:
            return False
        seen.add(credential_id)
        return True

    def note_error(self, candidate: Candidate, kind: ErrKind, now: int, *,
                   model: str | None = None,
                   retry_at: int | None = None) -> ErrorOutcome:
        """按错误分类更新冷却/禁用状态。

        DEAD    → 硬禁用（额度耗尽的 DEAD 由 executor 先降级为 CREDIT，
                   见 `executor._credit_if_exhausted`——被积分耗尽误判成凭据失效时，
                   重登/换号都救不回来，硬禁用只会逼运维做无效动作）
        RESTRICTED → 账号级指数冷却（2h 起按命中次数翻倍，封顶 7 天；
                    executor 另外跳过该渠道其余凭证，不逐个号去撞）
        PLAN    → 12h 长冷却，清空 err_count（权益耗尽）
        CREDIT  → 冷却到次日 04:00（余额不足，等签到恢复）；对
                   `CREDIT_MODEL_SCOPED_PROVIDERS` 且账号仍有余额（`quota_remaining
                   > 0`）时降级为模型级 BLOCKED——那种 402 只说明该模型要额外购买
        SOFT    → 短冷却，不累计 err_count（防雪崩）
        OTHER   → 累计，达到阈值 → 中冷却
        ENDPOINT → 零动作：端点级限流（TRAE 4011）不是账号的问题，不冷却、
                    不累计，由 executor 跳过整个渠道（见 `_handle_endpoint`）
        MODEL / BLOCKED / CONCURRENCY → 只写 (凭证, 模型) 条目，不动账号级状态；
                           其中 CONCURRENCY 首枪 60s，**冷却到期后又被立刻打满**
                           才按命中链翻倍（封顶按渠道分档：默认 5min、长窗口渠道 30min，
                           见 `concurrency_cooldown_duration`）
                          账号级冷却出现时清空模型级条目（防豁免泄漏）
        REQUEST → 零动作：不是账号的问题，换号但绝不惩罚凭证
        UPSTREAM_PROTOCOL → 零动作：上游响应不符合协议（非 JSON / 形状不符 /
                            SSE 帧超限 / 会话票据失效），坏的是这一路响应而不是
                            账号，换号重试；留痕由 executor 落 `usage_events`
        UPSTREAM_SERVER → 零动作：裸上游 5xx（无业务码，CodeBuddy 500/502/503），
                            不是账号的问题，只换号、不冷却、不累计
        QUEUE   → 上游排队：不累计 err_count；若上游点名了等待秒数（`retry_at`），
                           把凭证记一段短冷却（≤ `QUEUE_MAX_WAIT_SECONDS`），
                           让同渠道其它请求在等待期内不要反复选中它。当前请求
                           仍由 executor `pin` 原号等待后重开，不受这条冷却影响。

        `retry_at` 是上游 `Retry-After` 解析出的恢复时刻（epoch 秒，见
        `provider.base.parse_retry_after`）。命中时用 `clamp_retry_at` 双端
        钳制后**覆盖**本次冷却时长（作用域仍是该 ErrKind 自己的：模型级错误
        只影响该模型）；缺省 / 过去时刻 / 比本地常量还短一律回落常量，行为与
        历史版本逐字节一致。DEAD / REQUEST 不看它：硬禁用与请求级错误都不是
        「等一会就恢复」。
        """
        if kind in NO_PENALTY_KINDS:
            # REQUEST / CONTEXT 不是账号的问题：不冷却、不累计、只换号重试。
            # NETWORK（本机 DNS/连接失败）同理，见 NO_PENALTY_KINDS。
            return ErrorOutcome(err_count=candidate.err_count)
        if kind is ErrKind.QUEUE:
            # 排队不是失败：不累计 err_count。上游点名了等待时长时，写一段
            # **短冷却**（不超过本轮等待上限）：同渠道其它请求在等待期内不要
            # 反复选中它撞上游。当前请求由 executor pin 原号等待重开，不受
            # 这条冷却约束，所以不会把「等 5 秒」变成「锁 60 秒并换号」。
            if retry_at is None or retry_at <= now:
                return ErrorOutcome(err_count=candidate.err_count)
            until = min(retry_at, now + int(QUEUE_MAX_WAIT_SECONDS))
            return ErrorOutcome(cooling_until=until, cooling_kind=kind.value,
                                err_count=candidate.err_count)
        if kind is ErrKind.DEAD:
            return ErrorOutcome(disabled=True, err_count=0)
        if kind is ErrKind.RESTRICTED:
            # 账号级风控限制：只冷却、不禁用。禁用是不可逆的人工状态，而这类
            # 限制会由上游自行解除；但**冷却时长按命中次数指数退避**（基数起，
            # 翻倍封顶）：固定时长会让整批同源账号到期就被重试一遍，而重复撞击
            # 已经被封的账号正是上游判「自动化」的证据。
            # 上游给 `Retry-After` 时仍夹在 [本次时长, 24h]。
            level = max(candidate.err_count, 0)
            base, ceiling = restricted_backoff(candidate.provider)
            duration = min(base * (2 ** min(level, 8)), ceiling)
            if (candidate.cooling_until is not None
                    and candidate.cooling_until > now):
                # 冷却期内的重复命中不是新一轮探测：最典型的是同一批**在途
                # 请求的迟到响应**（实测 2026-12-08 21:08:52 首撞写入 3h，
                # 一个 61s 后才回来的并发请求再记一次 200109，err_count 从 1
                # 抬到 2 → 6h），或人工强制恢复后的重放。重复计数会把一次
                # 命中链越拖越长，冷却反而比实测恢复时长更久；保持命中次数
                # 与现有冷却不变，只有上游点名更晚的恢复时刻才延长它。
                until = candidate.cooling_until
                if retry_at is not None:
                    until = max(until, min(retry_at, now + RETRY_AT_MAX_SECONDS))
                return ErrorOutcome(
                    cooling_until=until,
                    cooling_kind=kind.value,
                    health=0,
                    err_count=candidate.err_count)
            return ErrorOutcome(
                cooling_until=self._cooling_until(
                    candidate, kind, now, retry_at, duration, None),
                cooling_kind=kind.value,
                health=0,
                err_count=level + 1)
        if kind is ErrKind.CREDIT:
            # 「账号还有余额却收到 402」只可能是这个模型单独不够（要购买 /
            # M Plan），按账号级冷却会误伤同号的其他模型（MiniMax Code 实测：
            # M4 回 402 时 M3.1-Flash 同一时刻可用）。降级为模型级负缓存。
            if (model and candidate.provider in CREDIT_MODEL_SCOPED_PROVIDERS
                    and (candidate.quota_remaining or 0) > 0):
                kind = ErrKind.BLOCKED
            else:
                return ErrorOutcome(
                    cooling_until=self._cooling_until(
                        candidate, kind, now, retry_at,
                        max(next_credit_reset(now) - now, 0), model),
                    cooling_kind=kind.value,
                    err_count=0)
        if kind is ErrKind.PLAN:
            return ErrorOutcome(
                cooling_until=self._cooling_until(
                    candidate, kind, now, retry_at, self._cooldowns[ErrKind.PLAN], model),
                cooling_kind=kind.value,
                err_count=0)
        if kind in MODEL_SCOPED_KINDS:
            if not model:
                # 无模型名可归因（流内错误事件未带 model 等）：退化为账号级软冷却，
                # 宁可保守也不要写一条影响不到任何选号的孤儿记录
                return ErrorOutcome(
                    cooling_until=self._cooling_until(
                        candidate, kind, now, retry_at,
                        self._cooldowns[ErrKind.SOFT], None),
                    cooling_kind=kind.value,
                    err_count=candidate.err_count)
            if kind is ErrKind.BLOCKED:
                reason = "blocked"
            elif kind is ErrKind.CONCURRENCY:
                reason = "concurrency"
            else:
                reason = "model"
            existing = (candidate.model_cooldowns or {}).get(model)
            # 换了原因就重新计数：限流与「无此模型」的退避基数/封顶完全不同，
            # 沿用对方的 hits 会得到既非 600s 也非 6h 的第三种时长
            same_reason = existing is not None and existing.reason == reason
            if kind is ErrKind.CONCURRENCY:
                # 命中链判定：上一次并发冷却到期后 240s 内又被打满 = 上游窗口
                # 还没排空，沿用并升级 hits；否则是新的一轮，从 1 起算。
                # 不能用 `same_reason` 单独判：hits 只增不减，任何一次偶发
                # 打满都会把该凭证永久抬到封顶时长。
                chained = (same_reason and existing is not None
                           and now - existing.cooling_until
                           <= CONCURRENCY_CHAIN_GAP_SECONDS)
                if self._concurrency_burst(candidate.provider, model,
                                           candidate.credential_id, now):
                    # 同一 (provider, model) 已被另一个不同凭证打满：整组限流，
                    # 直接升封顶档，避免剩余号逐个白撞（小浣熊整组同秒 429 实测）
                    hits = 3
                    duration = concurrency_cooldown_cap(candidate.provider)
                else:
                    hits = existing.hits + 1 if chained else 1
                    duration = concurrency_cooldown_duration(
                        hits, candidate.provider)
            else:
                hits = existing.hits + 1 if same_reason else 1
                duration = (blocked_backoff_duration(hits) if kind is ErrKind.BLOCKED
                            else model_cooldown_duration(hits))
            return ErrorOutcome(err_count=candidate.err_count,
                                model_cooldowns={model: ModelCooldown(
                                    cooling_until=self._cooling_until(
                                        candidate, kind, now, retry_at, duration, model),
                                    hits=hits, reason=reason)})
        if kind is ErrKind.SOFT:
            return ErrorOutcome(
                cooling_until=self._cooling_until(
                    candidate, kind, now, retry_at,
                    self._cooldowns[ErrKind.SOFT], model),
                cooling_kind=kind.value,
                err_count=candidate.err_count)
        count = candidate.err_count + 1
        if count >= self.err_threshold:
            return ErrorOutcome(
                cooling_until=self._cooling_until(
                    candidate, kind, now, retry_at,
                    self._cooldowns[ErrKind.OTHER], model),
                cooling_kind=kind.value,
                err_count=0)
        return ErrorOutcome(err_count=count)

    @staticmethod
    def _cooling_until(candidate: Candidate, kind: ErrKind, now: int,
                       retry_at: int | None, duration: int,
                       model: str | None) -> int:
        """本次冷却截止时刻：本地常量与上游恢复时刻按双端钳制取一。"""
        until, adopted = clamp_retry_at(retry_at, now, duration)
        if adopted:
            # 只在真的采用上游时刻时打一行：普通错误每个都打会把日志刷满
            logger.info(
                "采用上游时刻 %s（原常量 %s）：凭证 %s %s 分类 %s 冷却 %ss",
                _format_moment(until), _format_moment(now + duration),
                candidate.credential_id, _scope_label(kind, model), kind.value,
                until - now)
        return until


def _scope_label(kind: ErrKind, model: str | None) -> str:
    """日志里的冷却作用域：模型级写模型名，账号级明确写「账号」。

    不能一律打 `model`：账号级分类（SOFT / PLAN / CREDIT / OTHER）的调用方
    同样把请求模型名传进来，日志于是读成「只锁了这个模型」，与
    `credential_model_cooldowns` 的实际写入位置矛盾——实测 zen 免费层 429
    落的是账号级 `cooling_until`，日志却写「模型 glm-5.3-flash-free」，排查时
    极易误判成模型级限流。`MODEL` 缺模型名时已退化为账号级软冷却
    （见 `note_error`），故无模型的模型级分类也按账号打。
    """
    if kind in MODEL_SCOPED_KINDS and model:
        return f"模型 {model}"
    return "作用域 账号"


def _format_moment(moment: int) -> str:
    """日志里的时刻：本地时间可读串（epoch 只适合机读，排查时难对表）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(moment))


def _rank(health: int | None) -> int:
    """known=0，unknown=1，exhausted=2（升序，越小越优先）。"""
    if health is None:
        return 1
    if health < 0:
        return 2
    return 0


def _health_value(health: int | None) -> int:
    """用于降序排：unknown/exhausted 归一为最低（0）。"""
    if health is None or health < 0:
        return 0
    return health


def _remaining_value(remaining: float | None) -> float:
    """健康度打平键：账户剩余积分，未知（None）归零排最后。

    只比数值不比单位——到期排序已把 CodeArts 的 token 折成积分
    （见 `expiring_credits`），此处沿用同一口径。
    """
    return remaining if remaining is not None else 0.0


def _cost_rank(credential_id: str,
               ranks: Mapping[str, float] | None) -> tuple[int, float]:
    """成本档排序键：(无数据=1, 0.0) 恒排在有数据的 (0, 单价) 之后。

    `ranks` 为 None（未装配 / 开关关闭）时全部返回同一值——排序退回到
    `credential_id` 兜底，与加成本档之前逐字节一致。单价升序即便宜者优先。
    """
    if not ranks:
        return (1, 0.0)
    value = ranks.get(credential_id)
    if value is None:
        return (1, 0.0)
    return (0, float(value))


def _latency_rank(credential_id: str,
                  ranks: Mapping[str, float] | None) -> tuple[int, float]:
    """延迟档排序键：(无样本=1, 0.0) 恒排在有样本的 (0, p50) 之后。

    `ranks` 为 None（未装配 / 开关关闭）时全部返回同一值——排序退回到
    `credential_id` 兜底，与加延迟档之前逐字节一致。p50 升序即快者优先。
    """
    if not ranks:
        return (1, 0.0)
    value = ranks.get(credential_id)
    if value is None:
        return (1, 0.0)
    return (0, float(value))


def _weight_value(weight: int | None) -> int:
    """管理员权重：NULL/0 = 默认。只用于同健康档内的稳定重排。"""
    return weight or 0


def _free_first_rank(candidate: Candidate, free_present: bool) -> int:
    """免费优先档：0 = 免费渠道，1 = 其余。

    候选里存在 x0 渠道（credit_rate == 0.0）时，免费渠道整体排到所有付费渠道
    之前——省下的真金白银优先于「快过期先用」（到期积分排序）。0.08 与 0.29
    这类付费倍率不参与此档的内部先后（那仍交给到期/健康度排序）；模型倍率
    未知（None）的渠道与付费渠道同档，不因数据缺失免费优先。
    """
    if not free_present:
        return 0
    return 0 if candidate.credit_rate == 0 else 1
