"""周期额度探测：写回 credentials.quota_* 与 health。"""

from __future__ import annotations

import logging

import httpx

from ..db.crypto import CredentialDecryptError
from ..db.repo import CredentialRepository
from ..error_text import error_text
from ..provider.base import Quota
from ..provider.probe_failure import relogin_reason
from ..request_context import credential_scope
from . import TaskReport
from .failure_ledger import (
    DECRYPT_HINT,
    KIND_CREDENTIAL_DECRYPT,
    KIND_PROBE_FAILED,
    BackgroundFailureLedger,
)
from .pacer import Pacer

logger = logging.getLogger(__name__)


class QuotaProbeTask:
    """周期额度探测 → 写回 credentials.quota_* 与 health。"""

    def __init__(self, credentials: CredentialRepository, providers: dict,
                 pacer: Pacer | None = None,
                 ledger: BackgroundFailureLedger | None = None) -> None:
        self._credentials = credentials
        self._providers = providers
        self._pacer = pacer
        # 失败可见性（COD-145）：解不开 / 探测失败按三元组聚合进告警与健康摘要。
        # None = 不落库（老调用方与测试保持原行为）。
        self._ledger = ledger

    async def run_once(self, *, apply_pacing: bool = True) -> TaskReport:
        report = TaskReport()
        for candidate in self._credentials.candidates():
            # 硬禁用与用户软暂停（enabled=0）都跳过，口径与 refresh / checkin /
            # growth / activity 一致：这些号一定探测失败，只会白打上游并把
            # 每小时一条 WARNING 灌进日志（实测容器实例对一条 10-15 就过期的
            # 号探了 160 次）。探测价值在「活号还有多少额度」，死号没有。
            if candidate.disabled or not candidate.enabled:
                report.skipped += 1
                continue
            provider = self._providers.get(candidate.provider)
            if provider is None:
                report.skipped += 1
                continue
            # 解不开（APP_SECRET 换过 / 密文损坏）→ 跳过这条凭证：一条坏凭证
            # 不该让整轮额度探测失败（早先直接冒泡 → 整轮任务挂掉）。
            try:
                data = self._credentials.credential_data(candidate.credential_id)
            except CredentialDecryptError:
                logger.error("额度探测跳过 %s：凭证解密失败（%s）",
                             candidate.credential_id, DECRYPT_HINT)
                if self._ledger is not None:
                    self._ledger.record(task="quota_probe",
                                        credential_id=candidate.credential_id,
                                        kind=KIND_CREDENTIAL_DECRYPT,
                                        hint=DECRYPT_HINT)
                report.skipped += 1
                continue
            if data is None:
                report.skipped += 1
                continue
            report.attempted += 1
            if apply_pacing and self._pacer is not None:
                await self._pacer.wait_turn()
            try:
                # 出口 IP 粘性：探活与推理必须走同一出口（见 provider/proxy.py）
                with credential_scope(candidate.credential_id):
                    quota = await provider.probe_quota(data)
            except Exception as error:  # noqa: BLE001 - 探测失败不能中断整批
                if _is_egress_error(error):
                    logger.debug("quota probe skipped (egress unavailable) for %s: %s",
                                 candidate.credential_id, error_text(error))
                else:
                    logger.warning("quota probe failed for %s: %s", candidate.credential_id,
                                   error_text(error))
                if self._ledger is not None and not _is_egress_error(error):
                    # 只落错误类别，不落异常原文（可能含上游响应 / 请求 URL）。
                    # 出口代理不可用（EgressUnavailable / 代理连接错）是本机
                    # 出口的问题，不是凭证坏了，也不是上游故障——把它记到凭证
                    # 头上会让 `task_failed` 按凭证 × 小时刷告警，把真故障淹掉。
                    self._ledger.record(task="quota_probe",
                                        credential_id=candidate.credential_id,
                                        kind=KIND_PROBE_FAILED)
                reason = relogin_reason(candidate.provider, error, provider)
                if reason:
                    # DEAD 是确定性的登录态死亡：端口探测已经证实，留着它
                    # 只会每小时再撞一次。硬禁用后管理台显示可操作原因。
                    self._credentials.mark_relogin_required(
                        candidate.credential_id, reason)
                else:
                    # 其余探测失败 → health 置 NULL（unknown），绝不当作 0 分
                    self._credentials.mark_probe_failed(candidate.credential_id)
                report.failed += 1
                continue
            self._apply(candidate.credential_id, quota)
            report.succeeded += 1
        return report

    def _apply(self, credential_id: str, quota: Quota) -> None:
        self._credentials.save_quota(credential_id, quota)


def _is_egress_error(error: BaseException) -> bool:
    """出口代理不可用（本地链路问题）的异常 → True。

    `EgressUnavailable` 继承 `httpx.ProxyError`，代理连不上/连超时是
    `httpx.ConnectError` / `httpx.ConnectTimeout`，代理拒绝是 407（已在
    `_EgressGuardedClient` 转为 `EgressUnavailable`）。这些都不是凭证或上游
    的问题：`quota_probe` 不应该把它们写进失败账本（`task_failed` 告警）。
    `__cause__` 也看一层：provider 包成 `UpstreamTransportError` 时仍要认出来。
    """
    kinds = (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)
    if isinstance(error, kinds):
        return True
    return isinstance(error.__cause__, kinds)
