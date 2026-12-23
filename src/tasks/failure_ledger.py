"""后台任务失败的运维可见性：三元组聚合 + 阈值升级成告警。

**为什么需要**（COD-145）：失败归因面板只聚合 `usage_events`（真实请求），
而后台任务（额度探测 / 预刷新 / 模型探活）里「凭证解不开」这类失败早先只落
一条 `logger.error`——两枚凭证解密失败 8 小时，面板一条都没有，只能翻日志。

口径（与需求一致，**不污染请求侧**）：
- 聚合键 = `(task, 脱敏凭证标识, 错误类别)`：同一 task+凭证在窗口内重复失败
  只累加次数，不新增记录（避免每轮刷一条）。
- 凭证标识只存 id 前 12 位（`cred_783779b`），不落明文异常消息。
- 告警升级：同一三元组累计 ≥ `escalate_after` 次，或同一 `(task, 类别)` 波及
  ≥ `escalate_credentials` 个凭证，才写 `alert_events`；前两次仅计数。
- 同一三元组**一整个告警周期只落一行**：升级后直到该任务跑成功一轮（`clear`）
  之前不再重复落库（`silence_seconds` 是额外下限，0 即停用静默）。此前按静默窗
  每 30 分钟补一行「提醒」，一个持续一整天的坏凭证会刷出二十多条未恢复行。
- **不写 `usage_events` / 不影响 `window_error_rate`**：那是按请求的口径，
  后台失败混进去会把失败率与告警阈值一起带偏。

落库复用 `AlertRepository`（`rule="task_failed"`，scope 为该三元组，与告警任务
自己按任务 key 落的行互不冲突），因此管理台「站内告警记录」与侧栏角标无需改动。
`entries()` 供 `/api/tasks` 的健康摘要下发。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from .alerting import SEVERITY_WARNING

# 落库使用的规则名：复用「后台任务连续失败」的展示名与筛选语义。
RULE = "task_failed"

# 错误类别（受控字符串，绝不写异常原文或上游响应）。
KIND_CREDENTIAL_DECRYPT = "credential_decrypt"
KIND_PROBE_FAILED = "probe_failed"

# 解密失败的诊断提示：只诊断，绝不自动轮换密钥、删改或重建凭证。
DECRYPT_HINT = "APP_SECRET 可能已轮换，需要重录凭证"

# 凭证标识截断长度：只存前缀，够定位又不落全量内部 id。
CREDENTIAL_PREFIX = 12


def short_credential(credential_id: str) -> str:
    """凭证 id → 前 12 位截断形式（落库与展示统一口径）。"""
    return credential_id[:CREDENTIAL_PREFIX]


class BackgroundFailureLedger:
    """进程内聚合（重启归零）+ 阈值升级写 `alert_events`。

    计数不落库：它描述「最近窗口内重复了几次」，与 `TaskStatusStore` 的连续
    失败计数同范式——重启后重新累积，不编造重启前的历史。已升级的告警本身
    落在 `alert_events` 里，重启不丢。
    """

    def __init__(self, alerts: Any = None, *,
                 window_seconds: int = 3600,
                 escalate_after: int = 3,
                 escalate_credentials: int = 2,
                 silence_seconds: int = 1800,
                 now: Callable[[], float] | None = None) -> None:
        # None = 不落库（老调用方 / 测试保持原行为），只做进程内聚合。
        self._alerts = alerts
        self._window = max(1, int(window_seconds))
        self._escalate_after = max(1, int(escalate_after))
        self._escalate_credentials = max(1, int(escalate_credentials))
        self._silence = max(0, int(silence_seconds))
        self._now = now or time.time
        # (task, 凭证前缀, 类别) → 聚合记录。
        self._entries: dict[tuple[str, str, str], dict[str, Any]] = {}

    def record(self, *, task: str, credential_id: str | None,
               kind: str, hint: str = "") -> None:
        """记一次后台失败并按阈值决定是否升级成告警。"""
        now = int(self._now())
        credential = short_credential(credential_id) if credential_id else ""
        key = (task, credential, kind)
        entry = self._entries.get(key)
        # 窗口外的旧计数不再累加：否则「一天前失败两次 + 今天一次」会被误判
        # 成「连续三次」直接升级告警。
        if entry is None or not self._in_window(entry, now):
            entry = {"task": task, "credential": credential, "kind": kind,
                     "count": 0, "first_ts": now, "last_ts": now,
                     "hint": hint, "alerting": False, "recorded": False}
            self._entries[key] = entry
        entry["count"] += 1
        entry["last_ts"] = now
        if hint:
            entry["hint"] = hint
        # 波及数只数**仍在窗口内**的兄弟条目：窗口外的旧条目既不该被累加，
        # 也不该被当成「多凭证波及」，否则一小时前的 A + 现在的 B 会误升级。
        spread = len({k[1] for k, other in self._entries.items()
                      if k[0] == task and k[2] == kind
                      and self._in_window(other, now)})
        if entry["count"] < self._escalate_after and spread < self._escalate_credentials:
            return
        # 已达阈值：`alerting` 先置真（摘要要说「在告警中」）。落库去重：
        # 同一告警周期（直到 `clear` 把条目删掉）只落一行——`recorded` 置真后
        # 不再重复刷；静默窗保留为额外下限（重启后进程内计数丢失，靠库里
        # `last_ts` 兜住）。此前按静默窗过期就再落一行「提醒」，一个持续一整天
        # 的坏凭证会刷出二十多条未恢复行，把告警页与侧栏角标打爆。
        # 「波及 ≥2 个凭证」是**类别级**判定：同 (task, 类别) 的兄弟条目一起
        # 标成告警中，否则摘要里只有一个凭证在响，看起来像单点故障。
        if spread >= self._escalate_credentials:
            for other_key, other in self._entries.items():
                if other_key[0] == task and other_key[2] == kind:
                    other["alerting"] = True
        entry["alerting"] = True
        if self._alerts is None:
            return
        if entry["recorded"]:
            return
        scope = f"{task}:{credential}:{kind}"
        last = self._alerts.last_ts(RULE, scope)
        if last is not None and now - last < self._silence:
            return
        self._alerts.record(
            rule=RULE, severity=SEVERITY_WARNING, scope=scope,
            message=self._message(entry), detail=json.dumps(
                # `name` 供管理台「对象」列直接展示（前端 task_failed 分支读它），
                # 否则会显示 `quota_probe:cred_783779b:credential_decrypt` 这种
                # 内部键串。三者仍各自单独保留，便于按字段筛。
                {"task": task, "credential": credential, "kind": kind,
                 "count": entry["count"], "hint": entry["hint"],
                 "name": self._label(entry)},
                ensure_ascii=False),
            now=now)
        entry["recorded"] = True

    def _in_window(self, entry: dict[str, Any], now: int) -> bool:
        """窗口判定（整秒）：重置计数与 spread 统计共用这一个条件。"""
        return now - entry["last_ts"] <= self._window

    def entries(self) -> list[dict[str, Any]]:
        """当前窗口内的聚合记录（供 `/api/tasks` 健康摘要），稳定排序。

        窗口外（`now - last_ts > window`，条件与 `record` 的累加判定完全
        一致）的条目直接隐藏：`record` / `clear` 只在任务再次失败或成功时
        才动记录，一次失败后再没跑过的任务会永久滞留，健康摘要就会长期
        显示早已不成立的失败（COD-165）。只过滤读取结果，不物理淘汰内部
        存储，`clear` 语义不变。
        """
        now = int(self._now())
        return [dict(entry) for _, entry in sorted(self._entries.items())
                if self._in_window(entry, now)]

    def clear(self, *, task: str, keep_since: float | None = None) -> int:
        """某任务跑成功一轮 → 丢掉它的**过期**聚合记录，返回清除条数。

        `keep_since` 是本轮开始时间：本轮内又记过失败的条目（`last_ts`
        不早于它）一律保留。原因见 COD-145 返工——凭证解不开**不是**任务
        异常：额度探测/预刷新/探活会跳过坏凭证、照常返回报告，`_guarded`
        看到的是「成功一轮」。无条件清掉会让 `count` 永远停在 1，第 3 次
        升级成告警永远不会发生（实测连续 4 轮解密失败 count 恒为 1）。

        「成功即恢复」仍然成立：本轮没再失败的旧记录照旧清掉，只是不再清
        掉本轮新产生的那批。比较用整秒（计数本身就是整秒精度），本轮同一
        秒内记的失败按「保留」处理——宁可晚一轮清，也不吞掉失败。

        恢复库里的告警行按 `(规则, 任务前缀)` 查 `unresolved()` 批量 resolve，
        不依赖内存 `recorded`：重启后进程内存清空，历史未恢复行照样能在本
        任务下一次成功时收尾（COD-307）。
        """
        keep_from = None if keep_since is None else int(keep_since)
        keys = [key for key, entry in self._entries.items()
                if key[0] == task
                and (keep_from is None or entry["last_ts"] < keep_from)]
        removed = [self._entries.pop(key) for key in keys]
        # 「成功即恢复」：按 (规则, 任务前缀) 直接查库批量恢复该任务的账本告警行，
        # 不再依赖内存里的 `entry['recorded']`。重启后 `_entries` 为空、`recorded`
        # 标志丢失，只靠内存永远收尾不了重启前留下的未恢复行（COD-307）；库里的
        # `resolved_at IS NULL` 才是跨重启的事实。
        # 排除本轮仍失败（`last_ts >= keep_since`）而被保留的条目对应的 scope：凭证
        # 解不开时任务照常「成功」返回报告，本轮刚落的告警行不能提前标恢复。
        # 用 `任务:` 前缀精确匹配，其它任务/其它规则的未恢复行概不误伤。
        if self._alerts is not None:
            now = int(self._now())
            prefix = f"{task}:"
            keep_scopes = {
                f"{entry['task']}:{entry['credential']}:{entry['kind']}"
                for entry in self._entries.values()
                if entry["task"] == task
            }
            for row in self._alerts.unresolved():
                scope = str(row.get("scope") or "")
                if (row.get("rule") == RULE and scope.startswith(prefix)
                        and scope not in keep_scopes):
                    self._alerts.resolve(RULE, scope, now=now)
        return len(removed)

    def _label(self, entry: dict[str, Any]) -> str:
        """对象列文案：任务 / 脱敏凭证 / 错误类别三元组，人能认出的那一份。"""
        who = f"凭证 {entry['credential']}" if entry["credential"] else "凭证池"
        return f"{entry['task']} · {who} · {entry['kind']}"

    def _message(self, entry: dict[str, Any]) -> str:
        """告警文案：任务 / 凭证前缀 / 类别 / 次数，解密失败带诊断提示。"""
        who = f"凭证 {entry['credential']}" if entry["credential"] else "凭证池"
        text = (f"后台任务「{entry['task']}」对 {who} 连续失败 {entry['count']} 次"
                f"（{entry['kind']}）")
        return f"{text}：{entry['hint']}" if entry["hint"] else text
