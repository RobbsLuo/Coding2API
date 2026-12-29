"""运维告警后台任务：四类规则 + webhook 推送 + 站内记录。

语义（与用户确认的范围一致）：

1. **凭证池耗尽**：池里有凭证但 `ready` 少于阈值——服务「活着但用不了」，
   `/health` 探针看不出来，只有池级视角能发现。severity=critical。
2. **后台任务连续失败**：某任务连续失败达到阈值（成功一轮清零）。
   severity=warning。
3. **token 临近到期**：某凭证的 access token 剩余时间落在窗口内。severity=warning。
4. **上游错误率骤升**：统计窗内失败占比超过阈值且样本数足够。severity=warning。
5. **单 Key 用量暴涨**：统计窗内某把 Key 的 token 总量越过阈值（泄露/共用信号）。
6. **非工作时段请求**：工作时间区间之外的请求数达到最小样本。
7. **预算分层**：当月成本达到预算的 50/80/95/100% 档；只报最高档，100% 为 critical。
8. **积分/额度包到期**：`quota_expiry_ladder` 中仍在 `quota_expiry_window_seconds`
   窗口内且剩余 > 0 的额度，按 `(凭证, 到期档位)` 聚合；已过期 / 剩余为 0 跳过。

投递（用户选的「Webhook + 站内」）：
- **站内**：每条命中落 `alert_events`，管理台「站内告警记录」回看（重启不丢）。
- **Webhook**：配置 `ALERT_WEBHOOK_URL` 时 POST JSON；留空只留站内记录。
  多个地址用逗号分隔，全部成功才算 delivered。

为什么要静默窗：评估每 N 分钟一轮，而池耗尽 / token 到期这类状态会持续存在。
没有静默窗就会每轮落一行、每轮推一次，把记录和群聊都刷屏。同一条
`(rule, scope)` **一整个告警周期只落库 / 推送一次**：确认恢复前，无论过多少轮、
过多久都只折算成 `suppressed`，不再重复落库或推送。要再次收到提醒，必须先确认
恢复（`resolved_at` 写入）后再次命中；`ALERT_SILENCE_MINUTES` 只是抑制判定
的额外下限（0 = 不抑制），不再产生周期性的「提醒行」。

之前的实现按静默窗（默认 30 分钟）放行提醒行：对盘货 / 到期额度这种
每轮都命中、在确认恢复前持续数小时甚至数天的告警，`credit_expiring` 每 30
分钟为每个 (凭证, 档位) 落一行、`task_failed` 每小时为每个坏凭证落一行，
不推 webhook 也会把 `/api/alerts` 刷满几百条未恢复行、侧栏角标按行数飙到
三位数——「大量警告」的根因。

为什么要迟滞（`for_ticks` / `clear_ticks`）：单轮采样可能只是毛刺（一次探测
超时、一轮统计窗口内的偶发 5xx）。**连续 N 轮命中**才认为真的出事、才告警；
**连续 M 轮不再命中**才认为恢复、才解除并推一条恢复通知。迟滞状态是**进程内**
的（与签到去重、静默窗同范式）：重启后需要重新累积命中轮数，不编造重启前的
连续计数。

恢复通知：确认恢复时给该 `(rule, scope)` 最近一条告警写上 `resolved_at`（同一
行，不新落一行——「告警 + 恢复」是一个事件的两端），并外推一条 webhook
（body 带 `status: "resolved"`）。未配置 webhook 时只写库。

签名：webhook 请求带 `X-Coding2API-Signature: sha256=<HMAC-SHA256(APP_SECRET, body)>`，
**恒开**（不设开关——收端要么校验要么忽略，服务端多一个开关只会多一种「以为
开了其实没开」的静默状态）。签名算在**实际发送的字节**上，收端可原样复算。

纯函数 `evaluate_alerts` 与任务 `AlertTask` 分离：规则判定不碰 IO，测试可直接
喂快照；任务的 IO（读池/统计/落库/webhook）全部可注入，便于用假实现覆盖分支。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from ..db.repo import AlertRepository, CredentialRepository
from ..runtime_settings import blocked_webhook_host
from ..stats.collector import StatsCollector
from .status import TASK_BY_KEY, TaskStatusStore

logger = logging.getLogger(__name__)

# 告警的「今天 / 非工作时段」固定北京时间：与签到（`tasks/checkin`）和活跃
# 上报（`tasks/activity`）同一口径。此前用 `time.localtime()`，容器/宿主
# TZ≠CN 时同一部署会出现两套日界——月初账单与预算告警错位、非工作时段
# 判据漂移，而签到那边仍按北京时间。
_CN_TZ = ZoneInfo("Asia/Shanghai")

# webhook 单次投递超时（秒）。远端挂掉时不能拖住后台循环。
_WEBHOOK_TIMEOUT = 10.0

# 一条告警的所有 webhook 地址共享的总投递预算（秒）：并发下最坏等单次超时，
# 这一层兜住「地址极多 / 自建 client 路径累积超时」把后台循环拖死的情况。
_WEBHOOK_TOTAL_BUDGET = 15.0

# 外发 webhook 的 detail 里需要脱敏的字段：`nickname` 是用户自定义标签，
# 实践中常填邮箱 / 手机号；`api_key_id` / `username` 是内部标识 + 账号名。
# 站内记录留原文，外发一律打码（同源问题）。
_PII_DETAIL_KEYS = ("nickname", "username", "api_key_id")
_PII_MASK = "***"

SEVERITY_CRITICAL = "critical"
SEVERITY_WARNING = "warning"

# 迟滞默认值：连续 1 轮命中即告警（等价于不做进入迟滞，保持向后兼容的默认），
# 连续 2 轮不命中才确认恢复（避免单轮抖动就把告警撤掉）。
DEFAULT_FOR_TICKS = 1
DEFAULT_CLEAR_TICKS = 2

# webhook 签名头：`sha256=<hex(HMAC-SHA256(APP_SECRET, body))>`。
SIGNATURE_HEADER = "X-Coding2API-Signature"


def sign_webhook_body(secret: str, body: bytes) -> str:
    """对**实际发送的字节**做 HMAC-SHA256，返回 `sha256=<hex>`。

    收端用同一 secret 复算即可验真。secret 为空（未配置 APP_SECRET，仅测试
    可能出现）时返回空串，调用方据此不加签名头。
    """
    if not secret:
        return ""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _redact_webhook_url(url: str) -> str:
    """webhook URL → 只留 scheme://host（Slack/飞书的 path 即密钥）。"""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return "<webhook>"
    return f"{parts.scheme}://{parts.netloc}"


def _redact_webhook_error(error: Exception) -> str:
    """httpx 异常文本里可能内嵌整条 URL（含密钥 path/query）：只留异常类名。

    httpx 的 `RequestError.__str__` 会带上请求 URL，落库后经 `GET /api/alerts`
    回显给管理台即等于把 webhook 密钥写进审计记录。
    """
    return f"{type(error).__name__}: webhook delivery failed"


def _public_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """外发 webhook 的 detail：把 PII/内部标识打码，站内记录不受影响。

    `nickname` 是用户自填标签（常是邮箱/手机号），`username` / `api_key_id`
    是账号名与内部标识。站内 `alert_events` 属本机管理面，保留原文便于定位；
    一旦外发到第三方（Slack/飞书群）就该最小化，非空值一律替换为掩码，
    空值保持空串以免多出噪声字段。
    """
    public = dict(detail)
    for key in _PII_DETAIL_KEYS:
        if public.get(key):
            public[key] = _PII_MASK
    return public


def _parse_detail(raw: Any) -> dict[str, Any]:
    """`alert_events.detail` 文本 → dict；非法或非对象一律当空（防御历史脏行）。"""
    try:
        detail = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return detail if isinstance(detail, dict) else {}


def _alert_from_row(row: dict[str, Any]) -> Alert:
    """`alert_events` 一行 → `Alert`（重启后重建「告警中」集合用）。

    `pii` 没落库：从 detail 里按 `_PII_DETAIL_KEYS` 反推。丢了这一步，恢复
    通知的 `public_message()` 就没有可打码的片段，会把昵称原文推给 webhook。
    """
    detail = _parse_detail(row["detail"])
    pii = tuple(str(detail[key]) for key in _PII_DETAIL_KEYS if detail.get(key))
    return Alert(rule=row["rule"], severity=row["severity"], scope=row["scope"],
                 message=row["message"], detail=detail, pii=pii)


@dataclass(frozen=True)
class Alert:
    """一条待投递的告警（规则判定结果，尚未落库/推送）。"""

    rule: str
    severity: str
    scope: str            # 具体对象：pool / 任务 key / 凭证 id
    message: str
    detail: dict[str, Any] = field(default_factory=dict)
    # 文案里内嵌的 PII 片段（如昵称）：站内记录留原文，外发 webhook 前打码。
    pii: tuple[str, ...] = ()

    @property
    def dedup_key(self) -> str:
        return f"{self.rule}:{self.scope}"

    def public_message(self) -> str:
        """外发文案：把 `pii` 里的片段替换为掩码。"""
        message = self.message
        for secret in self.pii:
            if secret:
                message = message.replace(secret, _PII_MASK)
        return message

    def public_scope(self) -> str:
        """外发 scope：同上打码。`key_burst` 的 scope 就是 api_key_id 原文。"""
        scope = self.scope
        for secret in self.pii:
            if secret:
                scope = scope.replace(secret, _PII_MASK)
        return scope


def _humanize(seconds: int) -> str:
    """剩余秒数 → 人类可读（小时/分钟），用于告警文案。"""
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} 小时"
    if seconds >= 60:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def month_start(now: int) -> int:
    """北京时间的当月起点（epoch 秒）：预算按自然月结算。

    固定 `Asia/Shanghai` 而非 `time.localtime()`：告警的「今天 / 非工作时段」
    必须与签到（`tasks/checkin`）和限额护栏（`engine/limits.day_start`）同一
    口径，否则 TZ≠CN 的部署里「本月已花」会在月初错算一段。（管理台账单页的
    `month_range` 仍按进程本地时区，属既有行为，不在本次口径统一范围内。）
    """
    moment = datetime.fromtimestamp(now, _CN_TZ)
    return int(moment.replace(day=1, hour=0, minute=0, second=0,
                              microsecond=0).timestamp())


def parse_levels(raw: str) -> tuple[int, ...]:
    """`"50,80,95,100"` → `(50, 80, 95, 100)`；非法项丢弃、去重、升序、限 1..100。

    预算分层是运营参数，写错不该让告警任务崩：解析失败按空处理（= 该规则
    不生效），由设置页的校验兜住正常入口。100 以上不设层（超支仍算 100%）。
    """
    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            level = int(part)
        except ValueError:
            continue
        if 1 <= level <= 100:
            values.add(level)
    return tuple(sorted(values))


def in_off_hours(hour: int, start: int, end: int) -> bool:
    """`hour` 是否落在「非工作时段」；`start == end` 表示该规则关闭。

    跨零点写法（如 22 → 7）合法：`hour >= start or hour < end`。区间是
    **半开** `[start, end)`，与项目里其他时间窗口径一致。
    """
    if start == end:
        return False
    if start < end:
        return not (start <= hour < end)
    return not (hour >= start or hour < end)


def evaluate_alerts(
    *,
    pool: dict[str, int],
    pool_ready_min: int,
    failing_tasks: list[tuple[str, str, int]],
    expiring: list[dict[str, Any]],
    error_counts: tuple[int, int],
    error_rate_threshold: float,
    error_rate_min_requests: int,
    key_usage: list[dict[str, Any]] | None = None,
    key_burst_tokens: int = 0,
    off_hours: bool = False,
    off_hours_min_requests: int = 0,
    budget_cny: float = 0.0,
    budget_spent: float = 0.0,
    budget_levels: tuple[int, ...] = (),
    dead_channels: list[dict[str, Any]] | None = None,
    checkin_failures: list[dict[str, Any]] | None = None,
    checkin_fail_min_streak: int = 0,
    restricted_credentials: list[dict[str, Any]] | None = None,
    restricted_providers: list[dict[str, Any]] | None = None,
    credit_expiries: list[dict[str, Any]] | None = None,
    credit_expiry_window_seconds: int = 0,
    now: int = 0,
) -> list[Alert]:
    """按四类规则把信号快照判成告警列表（纯函数，不碰 IO）。

    各规则的开关统一用「阈值 ≤ 0 即关闭」表达，不另设布尔开关：少一个字段
    就少一处「开关开着但阈值没配」的静默状态。

    - `failing_tasks`：`(key, name, streak)`，调用方已按阈值过滤。
    - `expiring`：`[{id, nickname, token_expires_at, ...}]`，已按窗口过滤。
    - `error_counts`：`(requests, failed)`，窗口口径由调用方给定。
    - `key_usage`：`[{api_key_id, username, requests, tokens}]`，按 Key 聚合。
    - `off_hours`：调用方按本地时钟算好的「当前是否非工作时段」；纯函数不碰
      时钟，测试可以任意构造。
    - `budget_*`：当月成本预算与已花费（调用方按月起点聚合）。只报**已达成的
      最高层**——低层在高一层触发时自然不再命中，由迟滞状态机写成「已恢复」，
      避免 50/80/95/100 四条同时挂着。
    - `dead_channels`：窗口内零成功的渠道（调用方已按最小样本过滤）。
    - `checkin_failures`：签到连续失败凭证（调用方已按最小连续轮数过滤，
      纯函数再按 `checkin_fail_min_streak` 兜一次，0 = 关闭）。
    - `credit_expiries`：`[{id, provider, nickname, quota_expiry_ladder}]`，
      直接读凭证的到期阶梯；窗口 ≤ 0 或阶梯为空时静默跳过该规则。
    """
    alerts: list[Alert] = []

    total = pool.get("total", 0)
    ready = pool.get("ready", 0)
    if pool_ready_min > 0 and total > 0 and ready < pool_ready_min:
        alerts.append(Alert(
            rule="pool_empty", severity=SEVERITY_CRITICAL, scope="pool",
            message=(f"凭证池可用数为 {ready}（少于阈值 {pool_ready_min}）："
                     f"共 {total} 个凭证，冷却 {pool.get('cooling', 0)}、"
                     f"暂停 {pool.get('paused', 0)}、禁用 {pool.get('disabled', 0)}"),
            detail={"total": total, "ready": ready, "cooling": pool.get("cooling", 0),
                    "paused": pool.get("paused", 0), "disabled": pool.get("disabled", 0),
                    "threshold": pool_ready_min},
        ))

    for key, name, streak in failing_tasks:
        alerts.append(Alert(
            rule="task_failed", severity=SEVERITY_WARNING, scope=key,
            message=f"后台任务「{name}」连续失败 {streak} 次",
            detail={"task": key, "name": name, "streak": streak},
        ))

    for row in expiring:
        expires_at = int(row["token_expires_at"])
        nickname = row.get("nickname") or ""
        label = nickname or row["id"]
        alerts.append(Alert(
            rule="token_expiring", severity=SEVERITY_WARNING, scope=row["id"],
            message=(f"凭证「{label}」的 token 将在 {_humanize(int(row['remaining']))} 后"
                     f"到期（{time.strftime('%Y-%m-%d %H:%M', time.localtime(expires_at))}）"),
            detail={"credential_id": row["id"], "provider": row.get("provider", ""),
                    "nickname": nickname, "token_expires_at": expires_at,
                    "remaining": int(row["remaining"])},
            # 文案里的昵称片段外发时打码（detail 由 _public_detail 处理）。
            pii=(nickname,) if nickname else (),
        ))

    requests, failed = error_counts
    if (error_rate_threshold > 0 and requests >= error_rate_min_requests
            and requests > 0):
        rate = failed / requests
        if rate >= error_rate_threshold:
            alerts.append(Alert(
                rule="error_rate", severity=SEVERITY_WARNING, scope="pool",
                message=(f"近窗口上游错误率 {rate * 100:.0f}%"
                         f"（{failed}/{requests} 失败，阈值 {error_rate_threshold * 100:.0f}%）"),
                detail={"requests": requests, "failed": failed,
                        "rate": round(rate, 4), "threshold": error_rate_threshold},
            ))

    # 单 Key 用量暴涨：窗口内总 token 越过阈值。**不是**错误，是滥用/泄露信号
    # （Key 被贴到公共仓库、多人共用一把 Key）。阈值 0 关闭。
    if key_burst_tokens > 0:
        for row in key_usage or ():
            tokens = int(row.get("tokens") or 0)
            if tokens < key_burst_tokens:
                continue
            alerts.append(Alert(
                rule="key_burst", severity=SEVERITY_WARNING,
                scope=row.get("api_key_id") or "unknown",
                message=(f"API Key 在统计窗内消耗 {tokens} token"
                         f"（{row.get('requests', 0)} 次请求，用户 "
                         f"{row.get('username') or '-'}，阈值 {key_burst_tokens}）"),
                detail={"api_key_id": row.get("api_key_id"),
                        "username": row.get("username"),
                        "tokens": tokens,
                        "requests": int(row.get("requests") or 0),
                        "threshold": key_burst_tokens},
                # message 里内嵌用户名、scope 就是 api_key_id：两处外发都要打码
                # （detail 由 `_public_detail` 按同一份键表处理）。
                pii=tuple(str(value) for value in
                          (row.get("username"), row.get("api_key_id")) if value),
            ))

    # 非工作时段仍有请求：可能是定时任务/自动化，也可能是 Key 被外部使用。
    # 只报「窗口内请求数达到最小样本」的次数，避免个别重试就报警。
    requests_total, _failed = error_counts
    if off_hours and off_hours_min_requests > 0 and requests_total >= off_hours_min_requests:
        alerts.append(Alert(
            rule="off_hours", severity=SEVERITY_WARNING, scope="pool",
            message=(f"非工作时段仍有 {requests_total} 次请求"
                     f"（阈值 {off_hours_min_requests}）"),
            detail={"requests": requests_total,
                    "threshold": off_hours_min_requests},
        ))

    # 预算分层：50/80/95/100%。只报当前达到的最高层；100%（含超支）为 critical。
    if budget_cny > 0 and budget_levels and budget_spent > 0:
        percent = budget_spent / budget_cny * 100
        reached = [level for level in budget_levels if percent >= level]
        if reached:
            level = max(reached)
            alerts.append(Alert(
                rule="budget",
                severity=SEVERITY_CRITICAL if level >= 100 else SEVERITY_WARNING,
                scope=f"budget_{level}",
                message=(f"当月成本已达预算的 {percent:.0f}%"
                         f"（¥{budget_spent:.2f} / ¥{budget_cny:.2f}，"
                         f"触发 {level}% 档）"),
                detail={"level": level, "percent": round(percent, 2),
                        "spent_cny": round(budget_spent, 4),
                        "budget_cny": budget_cny},
            ))

    # 渠道死亡：窗口内该渠道有流量但**一次都没成功**（零成功，不看错误率）。
    # 2026-11-08 officeace 积分耗尽后 8 小时无成功、raccoon 签到 5 天全失败，
    # 现有规则一条都没报——error_rate 被 fallback 稀释，task_failed 只看任务
    # 连续失败（签到「跑成功但业务失败」不算）。
    for row in dead_channels or ():
        provider = str(row.get("provider") or "")
        requests = int(row.get("requests") or 0)
        last_ok = row.get("last_ok")
        silence = ("从未成功过" if last_ok is None else
                   "最近一次成功是 "
                   f"{time.strftime('%m-%d %H:%M', time.localtime(int(last_ok)))}")
        alerts.append(Alert(
            rule="channel_dead", severity=SEVERITY_CRITICAL, scope=provider,
            message=(f"渠道 {provider} 在统计窗内 {requests} 次请求全部失败"
                     f"（{silence}）"),
            detail={"provider": provider, "requests": requests,
                    "last_ok": last_ok},
        ))

    # 签到连续失败：同一凭证最近连续 N 轮签到都是失败（中间成功一次即清零）。
    # 与 task_failed 的区别：签到任务本身「跑成功了」，是上游业务返回失败
    # （如 raccoon「今日积分尚未发放」），任务级计数永远看不见。
    for row in checkin_failures or ():
        streak = int(row.get("streak") or 0)
        if checkin_fail_min_streak <= 0 or streak < checkin_fail_min_streak:
            continue
        credential_id = str(row.get("credential_id") or "")
        nickname = str(row.get("nickname") or "")
        label = nickname or credential_id
        alerts.append(Alert(
            rule="checkin_failing", severity=SEVERITY_WARNING,
            scope=credential_id,
            message=(f"凭证「{label}」连续 {streak} 轮签到失败："
                     f"{row.get('message') or '未知原因'}"),
            detail={"credential_id": credential_id, "nickname": nickname,
                    "provider": str(row.get("provider") or ""),
                    "streak": streak,
                    "message": row.get("message") or "",
                    "threshold": checkin_fail_min_streak},
            pii=(nickname,) if nickname else (),
        ))

    # 账号被上游风控限制（RESTRICTED）：冷却只是一段等待，若没有自动登录
    # 恢复动作（raccoon 200108/200109 重登也无效），会持续「冷却到期→再撞」
    # 的循环。按 (provider, error_type) 聚合：同一渠道同一错误码只有一条未解决
    # 告警（AlertTask 的 (rule, scope) 去重），凭证 id 全列在 detail 里。
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in restricted_credentials or ():
        provider = str(row.get("provider") or "")
        error_type = str(row.get("error_type") or "account_restricted")
        grouped.setdefault((provider, error_type), []).append(row)
    for (provider, error_type), rows in grouped.items():
        ids = [str(row.get("credential_id") or "") for row in rows]
        names = [str(row.get("nickname") or "") for row in rows if row.get("nickname")]
        until = max(int(row.get("cooling_until") or 0) for row in rows)
        label = "、".join(names) if names else "、".join(ids)
        alerts.append(Alert(
            rule="credential_restricted", severity=SEVERITY_WARNING,
            scope=f"{provider}:{error_type}",
            message=(f"渠道 {provider} 的 {error_type} 风控限制 {len(rows)} 条凭证"
                     f"（{label}），已降级并冷却至 "
                     f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}"),
            detail={"provider": provider, "error_type": error_type,
                    "credential_ids": ids, "cooling_until": until,
                    "count": len(rows)},
            pii=tuple(names),
        ))

    # 整个 provider 连续 72h 无成功且受限 ≥20：只降级为告警待人工确认，不自动
    # 下线渠道。scope 同为 provider:error_type，恢复后由 AlertTask 自动 resolve。
    for row in restricted_providers or ():
        provider = str(row.get("provider") or "")
        error_type = str(row.get("error_type") or "account_restricted")
        restricted = int(row.get("restricted") or 0)
        alerts.append(Alert(
            rule="provider_restricted", severity=SEVERITY_CRITICAL,
            scope=f"{provider}:{error_type}",
            message=(f"渠道 {provider} 连续 72h 无成功、{error_type} 受限 "
                     f"{restricted} 次，需人工确认换号/提额或临时下线"),
            detail={"provider": provider, "error_type": error_type,
                    "restricted": restricted},
        ))

    # 积分/额度包到期：只报窗口内仍有效且剩余 > 0 的条目；按 (凭证, 到期档位)
    # 聚合成一条，scope 带到期 epoch，使持久化去重键随档位变化（进入下一档
    # 位才再次推送，重启后从 alert_events 重建同一键不重发）。
    if credit_expiry_window_seconds > 0:
        deadline = now + credit_expiry_window_seconds
        for row in credit_expiries or ():
            ladder = row.get("quota_expiry_ladder")
            if not ladder:
                continue
            credential_id = str(row.get("id") or "")
            nickname = str(row.get("nickname") or "")
            provider = str(row.get("provider") or "")
            tiers: dict[int, list[tuple[int, float]]] = {}
            for expiring_at, amount in ladder:
                if amount <= 0 or not (now < expiring_at <= deadline):
                    continue
                tiers.setdefault(int(expiring_at), []).append(
                    (int(expiring_at), float(amount)))
            for tier, entries in sorted(tiers.items()):
                remaining = sum(amount for _at, amount in entries)
                label = nickname or credential_id
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(tier))
                alerts.append(Alert(
                    rule="credit_expiring", severity=SEVERITY_WARNING,
                    scope=f"{credential_id}:{tier}",
                    message=(f"凭证「{label}」有 {remaining:g} 积分/额度"
                             f"将在 {when} 到期"),
                    detail={"credential_id": credential_id,
                            "provider": provider, "nickname": nickname,
                            "expires_at": tier, "expiring_at": tier,
                            "remaining": round(remaining, 6),
                            "entries": [{"expires_at": at, "remaining": amount}
                                        for at, amount in entries]},
                    pii=(nickname,) if nickname else (),
                ))

    return alerts


def _is_ledger_alert(alert: Alert) -> bool:
    """是不是后台失败账本（`BackgroundFailureLedger`）写入的 `task_failed` 行。

    账本复用 `rule="task_failed"`，但 scope 是 `任务:凭证:类别` 三元组，`detail`
    带 `credential` + `kind`。这类行由账本自己按「任务成功一轮」收尾（见
    `BackgroundFailureLedger.clear`），**不纳入 AlertTask 的恢复状态机**——否则
    重启后 `_active` 重建把它们当自己的告警，两轮没在 `evaluate_alerts` 里出现
    就写 `resolved_at` 并外推 resolved 通知，把仍在失败的账本告警误标成恢复。
    """
    return (alert.rule == "task_failed"
            and "credential" in alert.detail
            and "kind" in alert.detail)


class AlertTask:
    """运维告警一轮：收集信号 → 判规则 → 迟滞确认 → 静默去重 → 落库 + 推送。

    全部依赖可注入（取值器用零参 callable，热更配置每轮现读）。`now` 与
    `client` 供测试注入固定时钟与 httpx.MockTransport。

    迟滞**计数**（连续命中/连续未命中）进程内维护：重启归零、重新累积，与
    签到去重同范式（不落库、不编造重启前的计数）。

    但「当前哪些告警仍未恢复」是**已落库的事实**（`resolved_at IS NULL`），
    不能随进程消失：构造时从库重建 `_active`。否则重启后规则早已不再命中的
    历史告警永远等不到 `resolve()`——恢复分支只遍历 `_active`——角标与
    「已恢复」标记会永久卡住（见 `AlertRepository.unresolved`）。
    """

    def __init__(
        self,
        credentials: CredentialRepository,
        alerts: AlertRepository,
        stats: StatsCollector,
        *,
        task_status: TaskStatusStore,
        enabled: Callable[[], bool] = lambda: True,
        webhook_url: Callable[[], str] = lambda: "",
        feishu_url: Callable[[], str] = lambda: "",
        slack_url: Callable[[], str] = lambda: "",
        pool_ready_min: Callable[[], int] = lambda: 1,
        task_failures: Callable[[], int] = lambda: 3,
        token_expiry_hours: Callable[[], int] = lambda: 24,
        credit_expiry_window_seconds: Callable[[], int] = lambda: 36 * 3600,
        error_rate_threshold: Callable[[], float] = lambda: 0.5,
        error_rate_min_requests: Callable[[], int] = lambda: 20,
        error_rate_window_minutes: Callable[[], int] = lambda: 15,
        key_burst_tokens: Callable[[], int] = lambda: 0,
        key_burst_window_minutes: Callable[[], int] = lambda: 15,
        off_hours_start: Callable[[], int] = lambda: 0,
        off_hours_end: Callable[[], int] = lambda: 0,
        off_hours_min_requests: Callable[[], int] = lambda: 0,
        budget_cny: Callable[[], float] = lambda: 0.0,
        budget_levels: Callable[[], str] = lambda: "50,80,95,100",
        channel_dead_min_requests: Callable[[], int] = lambda: 0,
        channel_dead_window_minutes: Callable[[], int] = lambda: 60,
        checkin_fail_min_streak: Callable[[], int] = lambda: 0,
        checkin_fail_window_hours: Callable[[], int] = lambda: 24,
        checkins: Any = None,
        silence_minutes: Callable[[], int] = lambda: 30,
        for_ticks: Callable[[], int] = lambda: DEFAULT_FOR_TICKS,
        clear_ticks: Callable[[], int] = lambda: DEFAULT_CLEAR_TICKS,
        app_secret: Callable[[], str] = lambda: "",
        client: httpx.AsyncClient | None = None,
        now: Callable[[], int] | None = None,
    ) -> None:
        self._credentials = credentials
        self._alerts = alerts
        self._stats = stats
        self._task_status = task_status
        self._enabled = enabled
        self._webhook_url = webhook_url
        self._feishu_url = feishu_url
        self._slack_url = slack_url
        self._pool_ready_min = pool_ready_min
        self._task_failures = task_failures
        self._token_expiry_hours = token_expiry_hours
        self._credit_expiry_window_seconds = credit_expiry_window_seconds
        self._error_rate_threshold = error_rate_threshold
        self._error_rate_min_requests = error_rate_min_requests
        self._error_rate_window_minutes = error_rate_window_minutes
        self._key_burst_tokens = key_burst_tokens
        self._key_burst_window_minutes = key_burst_window_minutes
        self._off_hours_start = off_hours_start
        self._off_hours_end = off_hours_end
        self._off_hours_min_requests = off_hours_min_requests
        self._budget_cny = budget_cny
        self._budget_levels = budget_levels
        self._channel_dead_min_requests = channel_dead_min_requests
        self._channel_dead_window_minutes = channel_dead_window_minutes
        self._checkin_fail_min_streak = checkin_fail_min_streak
        self._checkin_fail_window_hours = checkin_fail_window_hours
        # 签到审计仓储（CheckinEventRepository）：只读取连续失败，None 时跳过该规则。
        self._checkins = checkins
        self._silence_minutes = silence_minutes
        self._for_ticks = for_ticks
        self._clear_ticks = clear_ticks
        self._app_secret = app_secret
        self._client = client
        self._now = now or (lambda: int(time.time()))
        # 迟滞状态机（进程内）：dedup_key → 连续命中轮数；
        # dedup_key → 连续未命中轮数（仅对「告警中」的 key 累积）；
        # dedup_key → 当前处于告警中的 Alert（含重建的历史行，供恢复通知取文案）。
        self._streak: dict[str, int] = {}
        self._clear_streak: dict[str, int] = {}
        # 从库重建「告警中」集合：同一 (rule, scope) 取最后一行为准（后写的
        # 提醒行文案更新），迟滞计数仍从 0 起——重启不编造连续计数。
        self._active: dict[str, Alert] = {
            row_alert.dedup_key: row_alert
            for row_alert in map(_alert_from_row, self._alerts.unresolved())
            if not _is_ledger_alert(row_alert)
        }
        # 已确认通知的告警周期（`dedup_key`）：投递成功或「未配置外推渠道、仅站内」
        # 才按「不重复落库/推送」抑制；投递失败（delivered=False 且
        # delivery_error 非空）不抑制，改为记下失败时刻并沿用静默窗作为重试间隔。
        # 重建只看当前未恢复行中同一 (rule, scope) 的**最后一行**（历史 resolve
        # 只代表上一周期已恢复，不能推断本周期已成功外推）。
        self._delivered: set[str] = set()
        self._failed_at: dict[str, int] = {}
        for row in self._alerts.unresolved():
            row_alert = _alert_from_row(row)
            if _is_ledger_alert(row_alert):
                continue
            key = row_alert.dedup_key
            if row.get("delivered") or row.get("delivery_error") is None:
                self._delivered.add(key)
                self._failed_at.pop(key, None)
            else:
                self._delivered.discard(key)
                self._failed_at[key] = int(row["ts"])


    async def run_once(self) -> dict[str, Any] | None:
        """评估一轮；返回运行态摘要，关闭时返回 None（no-op，不覆盖上次结果）。"""
        if not self._enabled():
            return None
        now = int(self._now())
        threshold = self._task_failures()
        failing = [
            (key, TASK_BY_KEY[key].name if key in TASK_BY_KEY else key, streak)
            for key, streak in self._task_status.failing(threshold)
        ]
        window_minutes = max(0, self._error_rate_window_minutes())
        expiring_seconds = max(0, self._token_expiry_hours()) * 3600
        # 渠道死亡窗口独立于错误率窗：渠道挂掉通常是小时级，15 分钟太短。
        dead_minutes = max(0, self._channel_dead_window_minutes())
        dead_min_requests = max(0, self._channel_dead_min_requests())
        dead_channels = (
            self._stats.window_dead_channels(
                since=now - dead_minutes * 60, min_requests=dead_min_requests)
            if dead_minutes > 0 and dead_min_requests > 0 else [])
        # 签到连续失败：窗口按小时（一天 24 轮自动重试已足够暴露问题）。
        fail_hours = max(0, self._checkin_fail_window_hours())
        fail_min_streak = max(0, self._checkin_fail_min_streak())
        checkin_failures = (
            self._checkins.consecutive_failures(
                min_streak=fail_min_streak, since=now - fail_hours * 3600)
            if self._checkins is not None and fail_min_streak > 0
            and fail_hours > 0 else [])
        # 补当前昵称：签到审计只存 credential_id，告警文案/对象列需要人能认出的
        # 账号名；凭证已删时 nickname_of 返回 None，文案回落 id。
        checkin_failures = [
            {**row, "nickname": self._credentials.nickname_of(
                str(row.get("credential_id") or "")) or ""}
            for row in checkin_failures
        ]
        # 单 Key 暴涨用**自己的**窗口（与错误率窗口解耦：错误率看几分钟，
        # 用量暴涨看十几分钟到一小时更合理）。
        burst_minutes = max(0, self._key_burst_window_minutes())
        key_usage = (self._stats.window_key_usage(since=now - burst_minutes * 60)
                     if self._key_burst_tokens() > 0 and burst_minutes > 0 else [])
        start, end = self._off_hours_start(), self._off_hours_end()
        # 小时取北京时间：非工作时段是运营按 CN 作息配置的，进程 TZ 无关。
        off_hours = in_off_hours(datetime.fromtimestamp(now, _CN_TZ).hour,
                                 start, end)
        # 预算按自然月（北京时间）：月初成本归零 → 上月的预算告警自然恢复
        budget_cny = max(0.0, self._budget_cny())
        budget_spent = (self._stats.window_cost(since=month_start(now))[0]
                        if budget_cny > 0 else 0.0)
        credit_window = max(0, self._credit_expiry_window_seconds())
        credit_expiries = (self._credentials.expiry_ladders()
                           if credit_window > 0 else [])
        # 单凭证自动处置（REQ-67）：连续 48h 只有受限且 ≥10 次自动暂停调度。
        # 真实仓库才有该方法；测试替身/老调用方没有时跳过，不改既有行为。
        auto_pause = getattr(self._credentials, "auto_restricted_disposition", None)
        if callable(auto_pause):
            auto_pause(now)
        alerts = evaluate_alerts(
            pool=self._credentials.pool_counts(now),
            pool_ready_min=self._pool_ready_min(),
            failing_tasks=failing,
            expiring=self._expiring(now, expiring_seconds),
            error_counts=self._stats.window_error_rate(
                since=now - window_minutes * 60),
            error_rate_threshold=self._error_rate_threshold(),
            error_rate_min_requests=self._error_rate_min_requests(),
            key_usage=key_usage,
            key_burst_tokens=self._key_burst_tokens(),
            off_hours=off_hours,
            off_hours_min_requests=self._off_hours_min_requests(),
            budget_cny=budget_cny,
            budget_spent=budget_spent,
            budget_levels=parse_levels(self._budget_levels()),
            dead_channels=dead_channels,
            checkin_failures=checkin_failures,
            checkin_fail_min_streak=fail_min_streak,
            restricted_credentials=(restricted_lookup(now)
                                if callable(restricted_lookup := getattr(
                                    self._credentials, "restricted_credentials", None)) else []),
            restricted_providers=(provider_lookup(now)
                                  if callable(provider_lookup := getattr(
                                      self._credentials, "restricted_provider_escalations", None))
                                  else []),
            credit_expiries=credit_expiries,
            credit_expiry_window_seconds=credit_window,
            now=now,
        )
        return await self._dispatch(alerts, now)

    def _expiring(self, now: int, within_seconds: int) -> list[dict[str, Any]]:
        """token 即将到期的凭证，补上 `remaining` 供文案与 detail 使用。"""
        if within_seconds <= 0:
            return []
        rows = self._credentials.expiring_tokens(within_seconds=within_seconds, now=now)
        return [{**row, "remaining": int(row["token_expires_at"]) - now} for row in rows]

    async def _dispatch(self, alerts: list[Alert], now: int) -> dict[str, Any]:
        """迟滞确认 → 静默去重 → 逐条落库 + 推送；返回本轮摘要。

        - **进入迟滞**：同一 `(rule, scope)` 连续命中 `for_ticks` 轮才真正告警，
          之前的轮次只累加计数（记 `pending`，不落库不推送）。
        - **静默窗**：已在告警中的条目（`_active`）在确认恢复前不重复落库/推送，
          不管静默窗过了多久；`silence == 0` 显式关闭抑制，每轮照常落库/推送
          （调试用）。
        - **恢复迟滞**：告警中的条目连续 `clear_ticks` 轮未再命中才确认恢复，
          写 `resolved_at` 并外推一条 `status="resolved"` 通知。
        """
        silence = max(0, self._silence_minutes()) * 60
        for_ticks = max(1, self._for_ticks())
        clear_ticks = max(1, self._clear_ticks())
        fired = suppressed = pending = resolved = delivered = 0

        seen: set[str] = set()
        for alert in alerts:
            key = alert.dedup_key
            seen.add(key)
            self._clear_streak.pop(key, None)
            self._streak[key] = self._streak.get(key, 0) + 1
            if self._streak[key] < for_ticks:
                pending += 1
                continue
            # 告警周期内只落一次 / 推一次：已在告警中的条目（`_active`）确认恢复前
            # 不重复落库，也不按静默窗产生提醒行（否则持续数小时的状态会按静默窗
            # 间隔刷出几十条未恢复行，把告警页与侧栏角标一起打爆）。投递失败的
            # 条目按静默窗限速重试：窗内抑制，窗过重投。`silence == 0` 是显式关闭
            # 抑制、每轮照常落库/推送（调试用）。
            if key in self._active and silence > 0:
                if key in self._delivered:
                    suppressed += 1
                    continue
                failed_at = self._failed_at.get(key)
                if failed_at is not None and now - failed_at < silence:
                    suppressed += 1
                    continue
            ok, error, attempted = await self._deliver(alert, now, status="firing")
            self._alerts.record(
                rule=alert.rule, severity=alert.severity, scope=alert.scope,
                message=alert.message,
                detail=json.dumps(alert.detail, ensure_ascii=False),
                delivered=ok, delivery_error=error, now=now,
            )
            self._active[key] = alert
            fired += 1
            if ok:
                delivered += 1
                self._delivered.add(key)
                self._failed_at.pop(key, None)
            elif attempted:
                # 投递失败：不写入抑制标记，记下失败时刻（静默窗限速重试）
                self._delivered.discard(key)
                self._failed_at[key] = now
            else:
                # 未配置外推渠道：站内已记录，视为已通知（不再每轮刷未恢复行）
                self._delivered.add(key)
                self._failed_at.pop(key, None)

        # 告警中但本轮未命中 → 累积恢复轮数，确认后解除并外推恢复通知
        for key in list(self._active):
            if key in seen:
                continue
            self._streak.pop(key, None)
            self._clear_streak[key] = self._clear_streak.get(key, 0) + 1
            if self._clear_streak[key] < clear_ticks:
                continue
            alert = self._active.pop(key)
            self._delivered.discard(key)
            self._failed_at.pop(key, None)
            self._clear_streak.pop(key, None)
            self._alerts.resolve(alert.rule, alert.scope, now)
            ok, _error, _attempted = await self._deliver(alert, now, status="resolved")
            resolved += 1
            if ok:
                delivered += 1

        # 尚未确认告警、本轮又不再命中的 key：连击清零（下次重新累积）
        for key in list(self._streak):
            if key not in seen:
                self._streak.pop(key, None)

        return {"evaluated": len(alerts), "fired": fired, "suppressed": suppressed,
                "pending": pending, "resolved": resolved, "delivered": delivered}

    async def _deliver(self, alert: Alert, now: int, *,
                       status: str = "firing") -> tuple[bool, str | None, bool]:
        """推送 webhook；返回 `(成功?, 脱敏错误, 是否配置了外推渠道)`。

        未配置地址时视为「仅站内」，返回 (False, None, False)（而非投递失败）。

        `status` 为 `firing`（命中）或 `resolved`（恢复）：收端据此区分。

        投递失败只告警不抛错：一条 webhook 不能把后台任务判失败，否则
        「webhook 挂了」会被误报成「告警任务连续失败」，制造假信号。

        多个地址**并发**投递并套一层总预算：串行时 N 个地址最坏要等
        N × 单次超时，地址一多就能把后台循环拖到「连续失败」。并发下最坏
        只等单次超时；总预算再兜一层，防止 `_post` 的自建 client 路径
        （其 timeout 是每请求的）在地址很多时累积超时。
        """
        targets = self._targets(alert, status, now)
        if not targets:
            return False, None, False
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(
                    self._deliver_one(url, body,
                                      sign_webhook_body(self._app_secret(), body))
                    for url, body in targets
                )),
                timeout=_WEBHOOK_TOTAL_BUDGET,
            )
        except TimeoutError:
            logger.warning("告警 webhook 投递超过总预算 %.0f 秒，本轮放弃",
                           _WEBHOOK_TOTAL_BUDGET)
            return False, "TimeoutError: webhook delivery budget exceeded", True
        errors = [error for error in results if error is not None]
        return (not errors), (errors[0] if errors else None), True

    def _targets(self, alert: Alert, status: str, now: int) -> list[tuple[str, bytes]]:
        """本轮全部投递目标 → [(地址, 预序列化 body)]。

        通用 webhook 发完整 JSON（带签名，收端可复算）；飞书 / Slack 各自只认
        自己的格式，故按渠道单独构造。不同渠道 body 不同、签名逐 body 计算，
        签名仍覆盖实际发送的字节。未配置任何渠道时返回空列表（仅站内记录）。
        """
        resolved = status == "resolved"
        message = (f"已恢复：{alert.public_message()}" if resolved
                   else alert.public_message())
        targets: list[tuple[str, bytes]] = []
        for url in (item.strip() for item in self._webhook_url().split(",")):
            if not url:
                continue
            payload = {
                "service": "coding2api", "rule": alert.rule,
                "severity": alert.severity, "scope": alert.public_scope(),
                "status": status,
                "message": message,
                "detail": _public_detail(alert.detail), "ts": now,
            }
            targets.append((url, json.dumps(payload, ensure_ascii=False).encode("utf-8")))
        feishu = self._feishu_url().strip()
        if feishu:
            # 飞书自定义机器人文本消息；不带 detail（可能含内部标识）
            targets.append((feishu, json.dumps(
                {"msg_type": "text", "content": {"text": f"Coding2API · {message}"}},
                ensure_ascii=False).encode("utf-8")))
        slack = self._slack_url().strip()
        if slack:
            targets.append((slack, json.dumps(
                {"text": f"Coding2API · {message}"}, ensure_ascii=False).encode("utf-8")))
        return targets

    async def _deliver_one(self, url: str, body: bytes, signature: str) -> str | None:
        """投递单个地址；失败只记日志并返回脱敏后的错误串，不抛出。

        webhook path/query 常即密钥（Slack/飞书），日志与落库都只留 host，
        绝不带上整条 URL 或 httpx 异常里内嵌的 URL。
        """
        if await asyncio.to_thread(blocked_webhook_host, url):
            # 写入期只能拦字面量 IP（域名当时解析不了），这里在**投递前**按
            # 实际解析结果复核一次，堵住「域名指向 127.0.0.1 / 169.254.169.254
            # / 内网 DNS 名」的 SSRF。解析失败按阻断处理（fail closed）。
            logger.warning("告警 webhook 解析到内网/保留地址，已跳过 %s",
                           _redact_webhook_url(url))
            return "BlockedWebhookHost: resolves to a private address"
        try:
            await self._post(url, body, signature)
        except Exception as exc:  # noqa: BLE001 - 单点失败不影响其余地址
            error = _redact_webhook_error(exc)
            logger.warning("告警 webhook 投递失败 %s: %s",
                           _redact_webhook_url(url), error)
            return error
        return None

    async def _post(self, url: str, body: bytes, signature: str) -> None:
        # 发送**预序列化字节**而不是 `json=`：签名必须覆盖实际发送的字节，
        # 收端才能原样复算验真（`json=` 会让 httpx 二次序列化，无法对账）。
        headers = {"Content-Type": "application/json"}
        if signature:
            headers[SIGNATURE_HEADER] = signature
        if self._client is not None:
            response = await self._client.post(url, content=body, headers=headers)
        else:
            # trust_env=False 与 provider/proxy.build_client 同口径：告警 JSON
            # 带池子健康详情，不能被宿主环境代理静默转手。
            async with httpx.AsyncClient(timeout=_WEBHOOK_TIMEOUT,
                                         trust_env=False) as client:
                response = await client.post(url, content=body, headers=headers)
        response.raise_for_status()
