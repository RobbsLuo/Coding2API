"""明细与运维流水按保留期清理 + 小时汇总（永久保留）。"""

from __future__ import annotations

import time
from collections.abc import Callable

from ..config import live
from ..stats.collector import StatsCollector
from ..stats.rollup import ROLLUP_BACKFILL_LOCK

# 周期 rollup 只重算最近窗口（秒）。
#
# `record()` 已经在同一事务里增量维护 `usage_hourly`，周期任务的重算只是
# 对账。此前每 5 分钟做一次**全表** GROUP BY（最多一个保留期的明细）：事务期间持有
# SQLite 写锁，期间的 `record()` 撞上 busy_timeout 后异常被上层吞掉 → 这段
# 时间的用量直接丢失。窗口取 2 小时且按整点对齐：边界小时必须整小时都进入
# 重算，否则 REPLACE 会把该小时覆盖成「只剩窗口内那部分」的偏小值。
# 历史全量重算走 `scripts/rollup_hourly.py`（诊断/修复用，不在周期路径上）。
ROLLUP_OVERLAP_SECONDS = 2 * 3600


class RetentionTask:
    """按保留期清理明细与运维流水 + 小时汇总（永久保留）。

    `retention_days` 可以是零参取值器（生产装配传 `lambda: config.retention_days`，
    管理台改完下一轮即生效），也可以是标量（测试 / 老调用方）。每轮只读一次，
    8 类数据共用同一个值——它们是同一份「留存承诺」，拆开只会让界面文案与
    实际行为静默分叉。

    `credentials` 非 None 时顺带清理已过期的冷却行——模型级
    `credential_model_cooldowns` 整行删除、账号级 `credentials.cooling_until`
    置 NULL。那些值只在限流/负缓存期间有意义，不回收到期值会无限累积
    （管理台每次列表都要整表扫一遍，且陈旧值会让「冷却」排序失真）。

    `credit_events` 非 None 时同样按保留期清理积分流水：它每轮探测都可能
    落一行，不回收会长期增长（读侧有 LIMIT，但表本身会一直变大）。

    `audit` 非 None 时按同一保留期清理审计流水：登录/写操作每笔一行，
    不回收同样会无界增长（README「审计」承诺保留期与请求明细一致）。

    `alerts` 非 None 时按同一保留期清理运维告警：告警是周期性评估的产物，
    长期无界增长会让「站内告警记录」越拉越慢。

    `growth_events` 非 None 时按同一保留期清理成长中心运行记录：每轮探测
    都可能落一行，不回收同样无界增长。

    `checkin_events` 非 None 时按同一保留期清理签到审计日志：每轮签到都可能
    落一行，不回收同样无界增长。

    `credential_events` 非 None 时清理凭证可用性时间线：它的保留期是**独立
    常量**（`CREDENTIAL_EVENT_RETENTION_DAYS` = 30 天），不跟随
    `retention_days`——时间线只解释状态迁移，比请求明细短是刻意的。

    `access_freezes` 非 None 时按同一保留期清理内容拒绝命中记录：每次拒绝
    一行，不回收会让表与运维页的聚合查询无界增长。
    """

    def __init__(self, collector: StatsCollector, *,
                 retention_days: int | Callable[[], int] = 45,
                 credentials=None, credit_events=None, audit=None,
                 alerts=None, growth_events=None, checkin_events=None,
                 logs=None, credential_events=None, access_freezes=None) -> None:
        self._collector = collector
        self._retention_days = live(retention_days)
        self._credentials = credentials
        self._credit_events = credit_events
        self._audit = audit
        self._alerts = alerts
        self._growth_events = growth_events
        self._checkin_events = checkin_events
        # 日志环形表同样按保留期兜底：容量只在**写入**时裁剪，一个不再产生日志
        # 的部署会一直留着很久以前的行。
        self._logs = logs
        self._credential_events = credential_events
        # 内容拒绝命中同样按保留期回收：每次拒绝一行，阈值判定只需要窗口内
        # 的累计；不回收会让表和运维页的 GROUP BY 无界增长。
        self._access_freezes = access_freezes

    @staticmethod
    def rollup_since(now: int | None = None) -> int:
        """本轮 rollup 的起点（整点对齐，见 `ROLLUP_OVERLAP_SECONDS`）。"""
        raw = int(now if now is not None else time.time()) - ROLLUP_OVERLAP_SECONDS
        if raw <= 0:
            # 早期时间戳（测试/时钟异常）：退回全量重算，绝不漏数据。
            return 0
        return (raw // 3600) * 3600

    def run_once(self, *, now: int | None = None) -> dict[str, int]:
        """同步执行一轮（CPU/IO 密集，调用方负责放到线程池，见）。"""
        # 与老库历史回填串行：两边都在重算两张汇总表，并发只会在 SQLite 写锁
        # 上排队（还可能撞 busy_timeout），串行更可预测，也不会出现「汇总表被
        # 周期窗口的行覆盖掉历史回填结果」这种半新半旧的中途态。
        with ROLLUP_BACKFILL_LOCK:
            rolled = self._collector.rollup_hourly(since=self.rollup_since(now))
        # now 同样传播给清理：调用方注入 now（测试/手动触发）时清理必须跟随，
        # 否则这里会用真实时间删掉测试里的早期明细——测试输出依赖系统时钟。
        # 每轮现读一次：8 类数据共用同一个值（见类 docstring）。
        retention_days = int(self._retention_days())
        purged = self._collector.purge_expired(retention_days, now=now)
        expired_coolings = (
            self._credentials.purge_expired_model_cooldowns()
            if self._credentials is not None else 0)
        expired_account_coolings = (
            self._credentials.purge_expired_account_cooldowns()
            if self._credentials is not None else 0)
        purged_credit_events = (
            self._credit_events.prune(keep_days=retention_days)
            if self._credit_events is not None else 0)
        purged_audit = (
            self._audit.prune(keep_days=retention_days)
            if self._audit is not None else 0)
        purged_alerts = (
            self._alerts.prune(keep_days=retention_days)
            if self._alerts is not None else 0)
        purged_growth = (
            self._growth_events.prune(keep_days=retention_days)
            if self._growth_events is not None else 0)
        purged_checkin_events = (
            self._checkin_events.prune(keep_days=retention_days)
            if self._checkin_events is not None else 0)
        purged_logs = (self._logs.purge(keep_days=retention_days, now=now)
                       if self._logs is not None else 0)
        purged_credential_events = (
            self._credential_events.prune(now=now)
            if self._credential_events is not None else 0)
        purged_access_freezes = (
            self._access_freezes.prune(keep_days=retention_days, now=now)
            if self._access_freezes is not None else 0)
        return {"rolled_up": rolled, "purged": purged,
                "expired_coolings": expired_coolings,
                "expired_account_coolings": expired_account_coolings,
                "purged_credit_events": purged_credit_events,
                "purged_audit": purged_audit,
                "purged_alerts": purged_alerts,
                "purged_growth_events": purged_growth,
                "purged_checkin_events": purged_checkin_events,
                "purged_logs": purged_logs,
                "purged_credential_events": purged_credential_events,
                "purged_access_freezes": purged_access_freezes}
