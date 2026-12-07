"""老库升级后 `usage_hourly_dim` 的一次性回填（v45，见 `db/migrate.py`）。
v45 只靠 `CREATE TABLE IF NOT EXISTS` 建表，而周期 rollup 只重算最近 2 小时
（`tasks.retention.ROLLUP_OVERLAP_SECONDS`）：升级前的历史小时永远不会自己进
新表，「按凭证统计 / 按 Key 账单」的历史部分因此整段为空，且一旦明细过保留期
就永久缺失。

本模块把这件事做成**可重入的一次性任务**，而不是迁移里的大事务：

- **判定**：`usage_hourly_dim` 无行且 `usage_events` 有行 = 老库升级后还没回填。
  回填完表里就有行了，条件自然不再成立（哨兵即数据本身，不必另写标记行）；
- **幂等**：复用 `StatsCollector.rollup_hourly()` 的全量 upsert（整行 REPLACE
  语义），重复执行不累加、不产生重复行，第二次直接判「无需回填」；
- **串行**：回填与周期 rollup 共用模块级 `ROLLUP_BACKFILL_LOCK`，同一时刻只有
  一个写者在重算两张汇总表；并发调用直接返回 `skipped='running'` 而不是排队
  等（管理台重复点击不该叠一堆后台任务）；
- **不阻塞**：调用方（`main.lifespan` 的启动任务、管理台的显式入口）负责放到
  线程池，失败只记日志、状态留在 `idle`，下次启动重试。

**口径提醒**：只回填仍在明细保留期内的部分。更早的小时既无明细也无汇总，无法
还原，界面文案如实说明，绝不伪造数据。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from ..audit.actions import ACTION_STATS_HOURLY_BACKFILL
from ..config import live
from .backfill import orphan_counts

logger = logging.getLogger(__name__)

#: 回填 / 周期 rollup 的进程内互斥（同一时刻只有一个写者在重算汇总表）。
ROLLUP_BACKFILL_LOCK = threading.Lock()

#: 回填状态的初值：`idle` = 从未在本进程跑过（判定仍看表，不看它）。
_STATUS_IDLE = "idle"


def hourly_dim_pending(conn) -> bool:
    """`usage_hourly_dim` 空、`usage_events` 有行 → 老库升级后还没回填。

    新库（明细为空）与已回填过的库都不满足，故周期启动不会反复全量扫。
    """
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM usage_hourly_dim) AS dim,"
        " (SELECT COUNT(*) FROM usage_events) AS events").fetchone()
    return not row["dim"] and bool(row["events"])


class HourlyDimBackfill:
    """`usage_hourly_dim` 的回填入口：判定 / 执行 / 状态 / 提示关闭。

    一个进程一个实例（`main.build_app`），管理台入口与启动任务共用它——于是
    「正在跑」对两边都可见，不会出现启动回填与管理台点击同时全量重算。
    """

    def __init__(self, db, audit, *,
                 retention_days: int | Callable[[], int] = 45) -> None:
        """`retention_days` 只用于界面提示（「早于保留期的历史不可恢复」）。

        可传零参取值器（生产装配读运行时覆盖层）：管理台改完保留期，提示文案
        立刻跟随，不与实际清理周期静默分叉。`live` 也接受标量。
        """
        self._db = db
        self._audit = audit
        self._retention_days = live(retention_days)
        # `_running` 由 `_lock` 保护：没有独立的状态锁，状态就是「锁被谁拿着」。
        self._lock = ROLLUP_BACKFILL_LOCK
        self._running = False
        self._last = _STATUS_IDLE
        # 提示关闭是**进程内**的易失状态：它只回答「这个运维人员已经看过了」，
        # 不改变「是否需要回填」的判定，所以不落库（重启后如果仍未回填，提示
        # 重新出现是期望行为——真的还有历史没进表）。
        self._dismissed = False

    # ------------------------------------------------------------- 判定 / 状态
    def pending(self) -> bool:
        return hourly_dim_pending(self._db.connect())

    def dismissed(self) -> bool:
        return self._dismissed

    def dismiss(self) -> None:
        """关掉管理台的未回填提示（不影响回填判定与显式重算）。"""
        self._dismissed = True

    def status(self) -> dict[str, Any]:
        """管理台读的一份快照：是否还缺、是否在跑、上次结果、提示是否已关、孤儿数。

        `dim_orphans` / `hourly_orphans`：汇总有、明细已无的孤儿行数（只算明细
        仍在保留期内的小时）。它们**不参与** `pending` 判定（重算消不掉），只供
        运维判断脏汇总规模，后端不在本单做自动清理。
        """
        conn = self._db.connect()
        return {
            "pending": hourly_dim_pending(conn),
            "running": self._running,
            "last_result": self._last,
            "dismissed": self._dismissed,
            "retention_days": int(self._retention_days()),
            **orphan_counts(conn, retention_days=int(self._retention_days())),
        }

    # ----------------------------------------------------------------- 执行
    def run(self, *, actor: str = "system") -> dict[str, Any]:
        """执行一次全量回填；返回本次结果（调用方负责放线程池）。

        - `skipped`：`not_needed`（表已就绪 / 无明细）、`running`（另一轮在跑）、
          None（真的跑了）；
        - `rows`：本次重算的汇总行数（跳过的调用恒为 0）。

        写审计只在真的跑了之后（人工点击 = 运维操作必须留痕；启动自动回填也
        记一条 `system` 的，便于事后对齐「这段时间的统计是怎么来的」）。
        重算异常不吞：调用方负责记日志 / 回 500，状态留在 `idle` 表示未完成。
        """
        # 延迟导入：collector 依赖统计/成本链路，本模块只做编排（迁移后钩子
        # 与脚本不该因为多一层导入就在启动早期被拖慢或循环引用）。
        from .collector import StatsCollector

        if not self._lock.acquire(blocking=False):
            return {"skipped": "running", "rows": 0}
        self._running = True
        started = time.monotonic()
        try:
            if not self.pending():
                return {"skipped": "not_needed", "rows": 0}
            rows = StatsCollector(self._db).rollup_hourly()
            self._last = f"done rows={rows}"
            self._record_audit(actor, rows=rows,
                               elapsed_ms=int((time.monotonic() - started) * 1000))
            return {"skipped": None, "rows": rows}
        finally:
            self._running = False
            self._lock.release()

    def _record_audit(self, actor: str, *, rows: int, elapsed_ms: int) -> None:
        """写一条汇总审计；审计失败只记 WARNING（回填本身已经落库成功）。"""
        try:
            self._audit.record(actor=actor, target="usage_hourly_dim",
                               action=ACTION_STATS_HOURLY_BACKFILL,
                               detail=f"rows={rows} elapsed_ms={elapsed_ms}")
        except Exception as error:  # noqa: BLE001 - 审计失败不回滚已完成的回填
            logger.warning("小时汇总回填审计写入失败: %s", error)
