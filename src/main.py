"""FastAPI 组装：基础设施装配 + 生命周期，横切逻辑委托 src/webapp/ 与 src/api/。

这里只做「把零件接起来」：数据库/加密/仓储 → provider 注册表 → 执行引擎 →
Services 容器 → 路由挂载 → 生命周期。中间件、异常处理器、静态资源分别在
src/webapp/ 的 limits / security / handlers / static 模块里。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import (
    activate,
    admin_access_freezes,
    admin_alerts,
    admin_audit,
    admin_auth,
    admin_backups,
    admin_badges,
    admin_billing,
    admin_credentials,
    admin_keys,
    admin_model_availability,
    admin_model_catalog,
    admin_settings,
    admin_stats,
    admin_upstream,
    admin_users,
    authorize,
    balance,
    chat,
    codex_models,
    completions,
    embeddings,
    gemini,
    logs,
    messages,
    metrics,
    models,
    playground,
    responses,
    tools,
    usage,
)
from .api.context import (
    CompressStats,
    build_context_compressor,
    build_prefix_observer,
)
from .api.deps import Services
from .audit.actions import ACTION_CREDENTIAL_TOKEN_BACKFILL
from .auth.throttle import LoginThrottle
from .benchmarks import (
    BenchmarkTable,
    build_benchmark_table,
    build_model_catalog,
    build_price_table,
    fetch_openrouter_models,
    load_catalog_snapshot,
    save_catalog,
)
from .config import (
    Settings,
    load_settings,
    trusted_proxies_problem,
    validate_codearts_endpoint_allowed,
    validate_codebuddy_intl_endpoint_allowed,
    validate_copilot_endpoint_allowed,
    validate_endpoint_allowed,
    validate_generic_endpoint_allowed,
    validate_kilo_endpoint_allowed,
    validate_lingxi_endpoint_allowed,
    validate_minimax_code_endpoint_allowed,
    validate_officeace_endpoint_allowed,
    validate_opencode_go_endpoint_allowed,
    validate_qoder_endpoint_allowed,
    validate_qwen_code_endpoint_allowed,
    validate_raccoon_endpoint_allowed,
    validate_zen_endpoint_allowed,
)
from .db.backup import apply_pending_restore
from .db.conn import Database, ReadOnlyPool
from .db.crypto import CredentialCipher, CredentialDecryptError
from .db.key_usage import KeyUsageRepository
from .db.limits import LimitsRepository, day_usage
from .db.log_repo import LogRepository
from .db.migrate import apply_schema, backfill_refreshable
from .db.paid_models import PaidModelRepository
from .db.repo import (
    AccessFreezeRepository,
    AlertRepository,
    ApiKeyRepository,
    AuditRepository,
    CheckinEventRepository,
    CredentialEventRepository,
    CredentialRepository,
    CreditEventRepository,
    GrowthRepository,
    ModelProbeRepository,
    ProviderSettingsRepository,
    RuntimeSettingsRepository,
    UserRepository,
)
from .db.response_session_repo import ResponseSessionRepository
from .db.token_calibration import TokenCalibrationRepository
from .engine.affinity import ConversationAffinity
from .engine.cost import CostRanking, cost_rows
from .engine.executor import Executor, ExecutorDeps
from .engine.half_open import HalfOpenGuard
from .engine.inflight import InflightGuard
from .engine.latency import LatencyRanking, latency_rows
from .engine.limits import LimitGuard
from .engine.model_rate import ModelRateLimiter
from .engine.model_resolver import (
    ProviderCatalog,
    parse_fallback_groups,
)
from .engine.model_tier import parse_tier_rules
from .engine.response_cache import ResponseCache
from .engine.scheduler import Scheduler
from .instance_lock import AlreadyRunning, hold_instance_lock
from .key_quota import KeyQuotaGuard
from .observability.otlp import OtlpExporter, metrics_snapshot
from .observability.zen_bridge import ZenBridgeMonitor
from .persistence.compress_buckets import snapshot_path as compress_buckets_path
from .platform_support import require_supported_platform
from .provider.codearts import CodeArtsProvider
from .provider.codearts.client import CodeArtsClient
from .provider.codearts.oauth import CodeArtsOAuth
from .provider.codebuddy.client import CodeBuddyClient, CodeBuddyProvider
from .provider.codebuddy.intl import CodeBuddyIntlProvider
from .provider.codebuddy.model_access_store import (
    cache_path as model_access_cache_path,
)
from .provider.codebuddy.oauth import CodeBuddyOAuth
from .provider.copilot import CopilotProvider
from .provider.copilot.client import CopilotClient
from .provider.copilot.oauth import DEFAULT_CLIENT_ID, CopilotOAuth
from .provider.generic.client import GenericClient, GenericProvider, split_models
from .provider.kilo.client import KiloClient, KiloProvider
from .provider.kiro import KiroProvider
from .provider.kiro.client import KiroClient
from .provider.kiro.oauth import KiroOAuth
from .provider.lingxi import LingxiProvider
from .provider.lingxi.client import LingxiClient
from .provider.minimax_code import MiniMaxCodeProvider
from .provider.minimax_code.client import MiniMaxCodeClient
from .provider.minimax_code.oauth import MiniMaxCodeOAuth
from .provider.officeace import OfficeAceProvider
from .provider.officeace.client import OfficeAceClient
from .provider.officeace.oauth import OfficeAceOAuth
from .provider.opencode_go import OpenCodeGoClient, OpenCodeGoProvider
from .provider.probe_failure import relogin_reason
from .provider.proxy import (
    CredentialProxyPool,
    parse_provider_proxies,
    parse_proxy_pool,
    set_proxy_pool,
)
from .provider.qoder import QoderProvider
from .provider.qoder.auth import QoderOAuth
from .provider.qoder.client import QoderClient
from .provider.qoder.events import detect_realm_from_domain
from .provider.qwen_code import QwenCodeProvider
from .provider.qwen_code.client import QwenClient
from .provider.qwen_code.oauth import QwenCodeOAuth
from .provider.raccoon.client import RaccoonClient, RaccoonProvider
from .provider.trae.client import TraeClient, TraeProvider
from .provider.zen.client import ZenClient, ZenProvider
from .runtime_settings import load_runtime_settings
from .stats.collector import StatsCollector
from .stats.live import LiveEventHub
from .stats.query import StatsQuery
from .stats.rollup import HourlyDimBackfill
from .tasks.account_probe import AccountModelProbe
from .tasks.backup import BackupTask
from .tasks.cache_ratio import CacheRatioTask
from .tasks.failure_ledger import BackgroundFailureLedger
from .tasks.model_probe import ModelProbeTask
from .tasks.otlp_export import OtlpExportTask
from .tasks.pacer import Pacer
from .tasks.runner import build_runner
from .tasks.upstream_status import UpstreamStatusTask
from .upstream_status import UpstreamStatusStore
from .version import app_version
from .webapp import limits as _limits
from .webapp import static as _static
from .webapp.access_log import RequestLogMiddleware
from .webapp.handlers import register_exception_handlers
from .webapp.limits import BodySizeLimitMiddleware
from .webapp.log_buffer import LogBuffer, detach_root_handler, sync_root_handler
from .webapp.logging import configure_logging
from .webapp.rate_limit_headers import RateLimitHeadersMiddleware
from .webapp.request_id import RequestIdMiddleware
from .webapp.security import cors_middleware, host_allowed, security_middleware
from .webapp.upstream_headers import UpstreamHeadersMiddleware

logger = logging.getLogger(__name__)

# SIGTERM 后允许在途请求（含长流）收尾的最长秒数。四处必须一致：
# 本常量、deploy/launchd 的 ExitTimeOut、deploy/systemd 的 TimeoutStopSec、
# docker-compose 的 stop_grace_period（后三者是「平台给进程的停机窗口」，
# 必须 >= 本值，否则 SIGKILL 会打断排空）。
#
# 30s 的来历已不成立：实测 p99 延迟 57.7s、7 天内 27 次请求超过 120s
# （`usage_events.latency_ms`），30s 窗口下日志留下 38 次
# `Cancel N running task(s), timeout graceful shutdown exceeded` —— 每次重启
# 都在硬砍长流请求，统计也落不下来。90s 覆盖到 p99 以上，超过这个量级的
# 只剩「客户端本来就会断开」的极长会话。
GRACEFUL_SHUTDOWN_SECONDS = 90

# --------------------------------------------------------------- 向后兼容再导出
# 这些名字历史上住在 main.py，测试与外部脚本直接 import。真实定义已移到
# src/webapp/ 下，保留别名以免 import 失败。
#
# 注意：**打补丁必须打到真实定义处**（`src.webapp.static.frontend_dist` /
# `src.webapp.static._PROJECT_ROOT`）。patch 这里的别名只是改了 main 的模块
# 属性，webapp 内部调用读的是自己的全局，不会生效（会静默失效）。
_frontend_dist = _static.frontend_dist
_api_not_found = _static.api_not_found
_API_PREFIXES = _static._API_PREFIXES
LOGIN_BODY_LIMIT = _limits.LOGIN_BODY_LIMIT
DEFAULT_BODY_LIMIT = _limits.DEFAULT_BODY_LIMIT


def _host_allowed(host_header: str, settings: Settings) -> bool:
    return host_allowed(host_header, settings)


def _body_limit(path: str) -> int:
    return _limits._body_limit(path)


def _resolve_endpoint(config: Settings, *, attr: str, validator, env_name: str,
                      allowed_name: str, strip_slash: bool = False) -> str:
    """解析并白名单校验一个上游端点（7 个渠道共用一套逻辑）。

    端点走白名单是安全约束而非风格问题：这些值决定真实 Token 发往哪个主机，
    配错即泄露。此前 7 份几乎逐字相同的实现，改一处（如错误文案）要改七遍。

    `env_name` 是配置项名（报错前缀），`allowed_name` 是对应白名单名；
    两者不总是同前缀（如 QODER_GATEWAY_ENDPOINT 属于 QODER_ALLOWED_ENDPOINTS）。
    """
    endpoint = getattr(config, attr).strip()
    if strip_slash:
        endpoint = endpoint.rstrip("/")
    if not validator(endpoint, config):
        raise ValueError(f"{env_name} {endpoint!r} is not in {allowed_name}")
    return endpoint


def _codebuddy_endpoint(config: Settings) -> str:
    """解析 CodeBuddy 上游地址，并强制白名单校验。

    CODEBUDDY_API_ENDPOINT 是文档化的配置项，但之前从未被接线——
    改这个值对实际请求无效，属于隐蔽的配置陷阱。白名单校验确保
    真实 Token 不会被发往未授权主机。
    """
    return _resolve_endpoint(config, attr="codebuddy_api_endpoint",
                             validator=validate_endpoint_allowed,
                             env_name="CODEBUDDY_API_ENDPOINT",
                             allowed_name="CODEBUDDY_ALLOWED_ENDPOINTS")


def _codebuddy_intl_endpoint(config: Settings) -> str:
    """解析 CodeBuddy 国际站地址，并强制**独立**白名单校验。

    与国内站的白名单刻意互不包含：两站 Token 由不同网关签发，混发即泄露。
    """
    return _resolve_endpoint(config, attr="codebuddy_intl_api_endpoint",
                             validator=validate_codebuddy_intl_endpoint_allowed,
                             env_name="CODEBUDDY_INTL_API_ENDPOINT",
                             allowed_name="CODEBUDDY_INTL_ALLOWED_ENDPOINTS",
                             strip_slash=True)


def _zen_endpoint(config: Settings) -> str:
    """解析 Zen 端点并强制白名单校验（防把请求发往未授权主机）。"""
    return _resolve_endpoint(config, attr="zen_api_endpoint",
                             validator=validate_zen_endpoint_allowed,
                             env_name="ZEN_API_ENDPOINT",
                             allowed_name="ZEN_ALLOWED_ENDPOINTS")


def _opencode_go_endpoint(config: Settings) -> str:
    """解析 OpenCode Go 端点并强制白名单校验（Go key 是真实订阅凭证）。"""
    return _resolve_endpoint(config, attr="opencode_go_api_endpoint",
                             validator=validate_opencode_go_endpoint_allowed,
                             env_name="OPENCODE_GO_API_ENDPOINT",
                             allowed_name="OPENCODE_GO_ALLOWED_ENDPOINTS")


def _kilo_endpoint(config: Settings) -> str:
    """解析 Kilo 端点并强制白名单校验（防把请求发往未授权主机）。"""
    return _resolve_endpoint(config, attr="kilo_api_endpoint",
                             validator=validate_kilo_endpoint_allowed,
                             env_name="KILO_API_ENDPOINT",
                             allowed_name="KILO_ALLOWED_ENDPOINTS")


def _generic_endpoint(config: Settings) -> str:
    """解析通用上游端点；未配置（或全空白）时返回空串 = 不注册该渠道。

    与其他渠道不同，这里**不强制必填**：留空 = 这个部署不启用通用上游。
    调用方用返回值判空决定是否注册，不再自己重复判一次（两处判空会漂移，
    且会让这里的空值分支变成不可达代码）。
    """
    if not config.generic_api_endpoint.strip():
        return ""
    return _resolve_endpoint(config, attr="generic_api_endpoint",
                             validator=validate_generic_endpoint_allowed,
                             env_name="GENERIC_API_ENDPOINT",
                             allowed_name="GENERIC_ALLOWED_ENDPOINTS",
                             strip_slash=True)


def _generic_channel_endpoints(config: Settings) -> list[tuple[str, str, str]]:
    """解析 `GENERIC_CHANNELS` 的额外通用上游实例 → `[(名字, 端点, 协议), …]`。

    与内置那条同一套端点校验（`validate_generic_endpoint_allowed`，白名单
    `GENERIC_ALLOWED_ENDPOINTS` 对全部实例生效）：凭证同样是真 key，发错主机
    等于泄密，没有理由因为「名字不同」放宽。解析（形状/重名/协议后缀）在
    `Settings.generic_channel_endpoints`，这里只做端点合法性校验（协议后缀已
    剥离，白名单看到的是纯端点）。
    """
    resolved: list[tuple[str, str, str]] = []
    for name, endpoint, protocol in config.generic_channel_endpoints:
        validated = endpoint.strip().rstrip("/")
        if not validate_generic_endpoint_allowed(validated, config):
            raise ValueError(
                f"GENERIC_CHANNELS {name!r} 的端点 {validated!r} 不合法"
                f"（需 http(s)，非回环强制 https，且须在 GENERIC_ALLOWED_ENDPOINTS 内）")
        resolved.append((name, validated, protocol))
    return resolved


def _raccoon_endpoint(config: Settings) -> str:
    """解析小浣熊端点并强制白名单校验（防把用户会话 JWT 发往未授权主机）。"""
    return _resolve_endpoint(config, attr="raccoon_api_endpoint",
                             validator=validate_raccoon_endpoint_allowed,
                             env_name="RACCOON_API_ENDPOINT",
                             allowed_name="RACCOON_ALLOWED_ENDPOINTS")


def _lingxi_endpoint(config: Settings) -> str:
    """解析灵犀端点并强制白名单校验（防把 WPS 登录态发往未授权主机）。

    回落域（`lingxi.kdocs.cn`）不在这里解析：它由客户端的 `bases()` 固定追加，
    同一份白名单校验（漏收会让回落直接 404）。
    """
    return _resolve_endpoint(config, attr="lingxi_api_endpoint",
                             validator=validate_lingxi_endpoint_allowed,
                             env_name="LINGXI_API_ENDPOINT",
                             allowed_name="LINGXI_ALLOWED_ENDPOINTS",
                             strip_slash=True)


def _copilot_endpoints(config: Settings) -> tuple[str, str]:
    """解析 Copilot 的 (聊天主机, GitHub API 主机)，两者都强制白名单校验。"""
    host = _resolve_endpoint(config, attr="copilot_api_endpoint",
                             validator=validate_copilot_endpoint_allowed,
                             env_name="COPILOT_API_ENDPOINT",
                             allowed_name="COPILOT_ALLOWED_ENDPOINTS",
                             strip_slash=True)
    github = _resolve_endpoint(config, attr="copilot_github_endpoint",
                               validator=validate_copilot_endpoint_allowed,
                               env_name="COPILOT_GITHUB_ENDPOINT",
                               allowed_name="COPILOT_ALLOWED_ENDPOINTS",
                               strip_slash=True)
    return host, github


def _qwen_code_endpoint(config: Settings) -> str:
    """解析 Qwen Code 端点并强制白名单校验（防把 token 发往未授权主机）。"""
    return _resolve_endpoint(config, attr="qwen_code_api_endpoint",
                             validator=validate_qwen_code_endpoint_allowed,
                             env_name="QWEN_CODE_API_ENDPOINT",
                             allowed_name="QWEN_CODE_ALLOWED_ENDPOINTS",
                             strip_slash=True)


def _minimax_code_endpoints(config: Settings) -> tuple[str, str]:
    """解析 MiniMax Code 的两条主机族（聊天 / OAuth）并各自白名单校验。

    两族不同主机（`agent.minimax.cn` 对 `account.minimax.cn`），且 region 写错
    会把 token 发往另一站；故分别校验而不是只看一个前缀。
    """
    region = config.minimax_code_region.strip().lower()
    if region not in ("cn", "en"):
        raise ValueError(
            f"MINIMAX_CODE_REGION {config.minimax_code_region!r} 非法（可选：cn / en）")
    mavis = _resolve_endpoint(config, attr="minimax_code_api_endpoint",
                              validator=validate_minimax_code_endpoint_allowed,
                              env_name="MINIMAX_CODE_API_ENDPOINT",
                              allowed_name="MINIMAX_CODE_ALLOWED_ENDPOINTS",
                              strip_slash=True)
    oauth = _resolve_endpoint(config, attr="minimax_code_oauth_endpoint",
                              validator=validate_minimax_code_endpoint_allowed,
                              env_name="MINIMAX_CODE_OAUTH_ENDPOINT",
                              allowed_name="MINIMAX_CODE_ALLOWED_ENDPOINTS",
                              strip_slash=True)
    return mavis, oauth


def _qoder_host(config: Settings) -> str:
    """解析 Qoder openapi 端点并强制白名单校验。"""
    return _resolve_endpoint(config, attr="qoder_api_endpoint",
                             validator=validate_qoder_endpoint_allowed,
                             env_name="QODER_API_ENDPOINT",
                             allowed_name="QODER_ALLOWED_ENDPOINTS")


def _qoder_gateway(config: Settings) -> str:
    """解析 Qoder 推理网关端点并强制白名单校验。"""
    return _resolve_endpoint(config, attr="qoder_gateway_endpoint",
                             validator=validate_qoder_endpoint_allowed,
                             env_name="QODER_GATEWAY_ENDPOINT",
                             allowed_name="QODER_ALLOWED_ENDPOINTS")


def _codearts_endpoint(config: Settings) -> str:
    """解析 CodeArts 端点并强制白名单校验。"""
    return _resolve_endpoint(config, attr="codearts_api_endpoint",
                             validator=validate_codearts_endpoint_allowed,
                             env_name="CODEARTS_API_ENDPOINT",
                             allowed_name="CODEARTS_ALLOWED_ENDPOINTS")


def _officeace_endpoint(config: Settings) -> str:
    """解析 officeAce 控制面端点并强制白名单校验。

    模型网关（每账号一个 `modelgw-*.officeace.*`）不在这里：它是上游
    `client-permission-validate` 下发的、存在凭证里的值，改不了也写不错。
    """
    return _resolve_endpoint(config, attr="officeace_api_endpoint",
                             validator=validate_officeace_endpoint_allowed,
                             env_name="OFFICEACE_API_ENDPOINT",
                             allowed_name="OFFICEACE_ALLOWED_ENDPOINTS",
                             strip_slash=True)


def _seed_free_credential(credentials: CredentialRepository, *, provider: str,
                          nickname: str) -> None:
    """确保池里有一条无凭证渠道的虚拟凭证（幂等）。

    无凭证渠道（Zen / Kilo）没有凭证概念，但调度/冷却/统计全部按
    credentials 行工作；没有这条占位行，该渠道永远不会被选为候选。启动时
    若发现没有会补上；用户在凭证页删除后，也可点「添加 …」立即补回（走通用
    导入端点）。要永久停用请用「暂停」而不是删除。
    """
    if credentials.candidates([provider]):
        return
    credentials.add(provider=provider, credential_data={}, nickname=nickname,
                    added_by="system")


def _seed_zen_credential(credentials: CredentialRepository) -> None:
    """确保池里有一条 zen 虚拟凭证（幂等）。"""
    _seed_free_credential(credentials, provider="zen", nickname="OpenCode Zen")


def _seed_kilo_credential(credentials: CredentialRepository) -> None:
    """确保池里有一条 kilo 虚拟凭证（幂等）。"""
    _seed_free_credential(credentials, provider="kilo", nickname="Kilo")


def _similar_models(name: str, aliases: dict[str, dict[str, str]],
                    limit: int = 4) -> list[str]:
    """从全部上游的已知模型里找与 name 相近的（400 报错时给用户指路）。"""
    import difflib

    known = sorted({original for per in aliases.values() for original in per.values()})
    close = difflib.get_close_matches(name, known, n=limit, cutoff=0.3)
    if not close:
        prefix = name.lower().split("-")[0]
        close = [m for m in known if m.lower().startswith(prefix)][:limit]
    return [m for m in close if m.lower() != name.lower()][:limit]


def _forget_task(task: asyncio.Task, pending: list) -> None:
    """从 pending_probes 摘除已完成的探测任务（幂等，关机清理后不报错）。"""
    with contextlib.suppress(ValueError):
        pending.remove(task)


async def _warm_model_list(services) -> None:
    """后台预热模型列表 / 别名表：失败仅记日志，绝不影响启动与聊天。

    不强制刷新：`restore_model_catalog` 已按快照年龄播种 TTL，这里只补「没有
    快照 / 快照已超 TTL」的渠道。刚恢复的表被立刻重拉一遍纯属白花（kilo 实测
    10–22s、zen 探活 12–15s），而预热本来就是后台跑的，不抢这个时间。
    """
    try:
        await models.list_models(services)
    except Exception as error:  # noqa: BLE001 - 预热失败不阻断服务
        logger.warning("启动预热模型列表失败: %s", error)


async def _warm_model_catalog(refresh, table: dict) -> None:
    """后台补 OpenRouter 模型目录：仅在**没有落盘快照**时立即拉一次。

    与原先 `_warm_price_table` / `_warm_benchmark_table` 同一口径：有快照就交给
    周期任务（上游变动少，24 小时一次足够），没有快照（首次部署 / 快照损坏 /
    升级后新引入的文件缺失）时若不补，成本与能力分要等到下一轮
    `OPENROUTER_CATALOG_MINUTES` 才可用。放后台跑不阻塞启动；失败仅记日志
    （成本与分数显示 — 而已，不影响聊天）。
    """
    if table:
        return
    try:
        await refresh()
    except Exception as error:  # noqa: BLE001 - 预热失败不阻断服务
        logger.warning("启动预热模型目录失败: %s", error)


async def _warm_upstream_status(task: UpstreamStatusTask) -> None:
    """启动时后台补抓一轮上游状态页。

    与 `_warm_model_catalog` 同一口径：循环体是先睡后跑，不预热的话页面在
    重启后要空等一个周期（默认 5 分钟）才第一次有数据——运维页刚部署完就是
    空白最容易被当成坏了。放后台跑不阻塞启动；失败仅记日志（下一轮循环会
    重试，且单源失败本来就被 `fetch_source` 兜成 unknown 条目）。
    """
    try:
        await task.run_once()
    except Exception as error:  # noqa: BLE001 - 预热失败不阻断服务
        logger.warning("启动预热上游状态页失败: %s", error)


async def _backfill_credential_tokens(credentials, audit) -> None:
    """启动后一次性回填老库行的 token 三列（幂等，完成后写一条汇总审计）。

    以前这些 UPDATE 发生在读路径上（`GET /api/credentials` → `list_all`）：SQLite
    写锁竞争 / BUSY 或只读副本部署会直接 500，而且后台改列没有审计。放到后台跑：
    - 不阻塞启动（写锁被占也能起，下次启动重试）；
    - 失败只记 WARNING，不抛——读路径仍按需派生，服务正常；
    - `to_thread`：解密全池是 CPU 密集，别占事件循环；
    - 写审计失败同样只记日志：审计是账，不该让已幂等完成的回填报错。
    """
    started = time.monotonic()
    try:
        filled = await asyncio.to_thread(credentials.backfill_token_columns)
    except Exception as error:  # noqa: BLE001 - 回填失败不阻断启动
        logger.warning("启动回填凭证 token 列失败，读路径按需派生: %s", error)
        return
    if not filled:
        return
    elapsed_ms = int((time.monotonic() - started) * 1000)
    detail = f"filled={filled} elapsed_ms={elapsed_ms}"
    try:
        await asyncio.to_thread(
            lambda: audit.record(actor="system", target="credentials",
                                 action=ACTION_CREDENTIAL_TOKEN_BACKFILL,
                                 detail=detail))
    except Exception as error:  # noqa: BLE001 - 审计失败不回滚已完成的回填
        logger.warning("回填凭证 token 列审计写入失败: %s", error)


async def _backfill_hourly_dim(backfill: HourlyDimBackfill) -> None:
    """启动后一次性回填老库缺失的 `usage_hourly_dim`（幂等，见 `stats.rollup`）。

    v45 只建表不迁移历史，而周期 rollup 只重算最近 2 小时：升级前的历史小时
    永远不会自己进新表，按凭证统计 / 按 Key 账单的历史部分整段为空，且一旦
    明细过保留期就永久缺失。这里在**判定成立时**自动跑一次全量 rollup：

    - 放后台（`to_thread`）：全量 GROUP BY 是 CPU/IO 密集，不能占事件循环，
      也不能让启动等它（uvicorn 还没 accept 就被健康探针判死）；
    - 判定写在 `HourlyDimBackfill.pending()`（表空 + 明细非空），回填后表里
      就有行，下次启动直接跳过，不会每次全量扫；
    - 失败只记 WARNING：统计接口照常返回现有数据，管理台有「历史重算」入口
      兜底，下次启动自动重试。
    """
    try:
        result = await asyncio.to_thread(backfill.run, actor="system")
    except Exception as error:  # noqa: BLE001 - 回填失败不阻断启动
        logger.warning("启动回填小时汇总（usage_hourly_dim）失败，管理台可手动重算: %s",
                       error)
        return
    if result["skipped"] is None:
        logger.info("已回填小时汇总（usage_hourly_dim）: %s 行", result["rows"])


def _restore_model_list(services) -> None:
    """启动时同步回灌落盘模型目录：失败仅记日志（缓存是加速手段，不是必需项）。"""
    try:
        models.restore_model_catalog(services)
    except Exception as error:  # noqa: BLE001 - 恢复失败不阻断服务
        logger.warning("恢复落盘模型目录失败: %s", error)


def build_app(settings: Settings | None = None, *, providers: dict | None = None,
              users: object | None = None) -> FastAPI:
    config = settings or load_settings()
    # 受信反代的**可选**硬拒（默认关，见 Settings.require_trusted_proxies）：
    # 放在建 DB / 起线程之前——配置不合法时不该先写库、再在 lifespan 里半启动。
    proxy_problem = trusted_proxies_problem(
        trust_proxy=config.trust_proxy,
        trusted_proxies=config.trusted_proxies,
        require_trusted_proxies=config.require_trusted_proxies)
    if proxy_problem is not None:
        raise RuntimeError(f"{proxy_problem}；请修正 .env 后重启")
    # 与 `run()` 同一道门禁，覆盖 `uvicorn src.main:build_app --factory` 这条
    # 生产路径：它不经过 run()，若不拦，Windows 上会绕过单实例锁直接起服务
    # ——正是 issue #46 说的「升级到保护静默失效」。
    require_supported_platform()
    # 这里必须配：生产路径是 `uvicorn src.main:build_app --factory`（launchd /
    # 容器 / systemd 均如此），不经过 run()，否则审计等 INFO 日志仍被丢弃。
    # 幂等，测试反复调用 build_app 不会叠加 handler。
    configure_logging(config.log_level)
    # 管理台上传的待恢复备份在**建连接之前**应用；坏文件只留档、不阻断启动
    apply_pending_restore(config.db_path)
    db = Database(config.db_path)
    apply_schema(db.connect())
    # 运行时配置覆盖层：热更键读 DB 覆盖值，其余透明委托给 env 快照。
    # 必须在 apply_schema 之后构造——新库的 runtime_settings 表由上面建好。
    runtime = load_runtime_settings(config, RuntimeSettingsRepository(db),
                                    ProviderSettingsRepository(db))
    cipher = CredentialCipher(config.app_secret)
    # v42 老库 refreshable 回填：需要解密判定，故放在 cipher 建好之后、
    # 首次读凭证之前（幂等，每次启动重试解不开的行）。
    backfill_refreshable(db.connect(), cipher)
    credentials = CredentialRepository(db, cipher)
    growth_events = GrowthRepository(db)
    credit_events = CreditEventRepository(db)
    checkin_events = CheckinEventRepository(db)
    credential_events = CredentialEventRepository(db)
    api_keys = ApiKeyRepository(db)
    user_repo = UserRepository(db)
    audit = AuditRepository(db)
    access_freezes = AccessFreezeRepository(db)
    alerts = AlertRepository(db)
    # 后台任务失败的运维可见性账本（COD-145）：quota_probe / refresh / model_probe
    # 与 `/api/tasks` 摘要共用同一实例（同一个进程内聚合视图）。放这里而不是
    # build_runner 内部：模型探活任务在 build_runner 之前构造。
    failure_ledger = BackgroundFailureLedger(alerts)
    # 上游状态页快照：纯内存、不落盘（状态分钟级易变，旧快照比没有更危险）。
    # 装配在这里、路由层每请求现读 app.state，任务就地替换整批。
    upstream_status_store = UpstreamStatusStore()
    store = users if users is not None else _load_users(
        settings=config, user_repo=user_repo)
    # 聊天节流器存「取值器」而不是快照：管理台改最小间隔后立即生效。
    # 必须传 lambda 而不是 live(runtime.x)——后者会当场求值一次再包成常量，
    # 对 RuntimeSettings 就等于没热更。0 表示关闭，由 Pacer.disabled 处理。
    # allow_concurrent：按凭证分桶并在桶内放行并发（同渠道同模型并发不再被
    # 逐级 +interval 串行化，实测 3 并发 TTFB 1.5/6.7/11.5s → 齐平）。
    chat_pacer = Pacer(lambda: runtime.codebuddy_chat_min_interval,
                       lambda: runtime.codebuddy_chat_min_interval,
                       allow_concurrent=True)
    # CB 国际站独立 pacer：另一套账号体系与另一条网关，共享会让两站请求排进
    # 同一条队列（国内站请求排队时国际站请求白等满间隔，反之亦然）。
    codebuddy_intl_pacer = Pacer(lambda: runtime.codebuddy_intl_chat_min_interval,
                                 lambda: runtime.codebuddy_intl_chat_min_interval,
                                 allow_concurrent=True)
    # TRAE/CB 共享同一 pacer 实例，但桶键带渠道前缀 + 凭证身份，彼此不互堵。
    # zen 单独一个 pacer：zen 是匿名免费层，没有账号级频率风控，共享只会让
    # zen 请求排在 CB/TRAE 之后空等满最小间隔（连发/并发时每个 +5s，实测）。
    zen_pacer = Pacer(lambda: runtime.zen_chat_min_interval,
                      lambda: runtime.zen_chat_min_interval,
                      allow_concurrent=True)
    # kilo 同样独立一个 pacer：同为匿名免费层，与 zen / CB / TRAE 互不排队。
    kilo_pacer = Pacer(lambda: runtime.kilo_chat_min_interval,
                       lambda: runtime.kilo_chat_min_interval,
                       allow_concurrent=True)
    # OpenCode Go 独立 pacer：真实订阅渠道，与 zen 同厂但不同账号体系，
    # 共桶会让 Go 请求排在免费层后面空等。
    opencode_go_pacer = Pacer(lambda: runtime.opencode_go_chat_min_interval,
                              lambda: runtime.opencode_go_chat_min_interval,
                              allow_concurrent=True)
    # 小浣熊独立 pacer：真实账号渠道，上游并发上限约 5（实测第 6 个 429），
    # 用 max_concurrency 兜住；与其余渠道互不排队。
    raccoon_pacer = Pacer(lambda: runtime.raccoon_chat_min_interval,
                          lambda: runtime.raccoon_chat_min_interval,
                          allow_concurrent=True,
                          max_concurrency=lambda: runtime.raccoon_max_concurrency)
    # 灵犀独立 pacer：真实账号渠道（按 run 计费），默认不节流；与其余渠道互不排队。
    lingxi_pacer = Pacer(lambda: runtime.lingxi_chat_min_interval,
                         lambda: runtime.lingxi_chat_min_interval,
                         allow_concurrent=True)
    # Copilot / Qwen Code 各独立一个 pacer：前者按订阅席位、后者按账号 + IP
    # 风控，与其余渠道互不排队（共享只会让一条渠道的间隔拖住另一条）。
    copilot_pacer = Pacer(lambda: runtime.copilot_chat_min_interval,
                          lambda: runtime.copilot_chat_min_interval,
                          allow_concurrent=True)
    qwen_code_pacer = Pacer(lambda: runtime.qwen_code_chat_min_interval,
                            lambda: runtime.qwen_code_chat_min_interval,
                            allow_concurrent=True)
    # MiniMax Code 独立 pacer：真实订阅渠道（签到积分按日发），与其余渠道互不排队。
    minimax_code_pacer = Pacer(lambda: runtime.minimax_code_chat_min_interval,
                               lambda: runtime.minimax_code_chat_min_interval,
                               allow_concurrent=True)
    # Qoder / CodeArts 是真实账号渠道，上游按账号频控；各自独立 pacer，
    # 与其余渠道互不排队（同渠道同凭证共桶、桶内允许并发）。
    qoder_pacer = Pacer(lambda: runtime.qoder_chat_min_interval,
                        lambda: runtime.qoder_chat_min_interval,
                        allow_concurrent=True)
    codearts_pacer = Pacer(lambda: runtime.codearts_chat_min_interval,
                           lambda: runtime.codearts_chat_min_interval,
                           allow_concurrent=True,
                           max_concurrency=lambda: runtime.codearts_max_concurrency,
                           window_seconds=lambda: runtime.codearts_request_window_seconds)
    # officeAce 独立 pacer：真实账号渠道（单账号单用户），上游没有 CodeArts
    # 那种硬并发限，默认不节流；与其余渠道互不排队。
    officeace_pacer = Pacer(lambda: runtime.officeace_chat_min_interval,
                            lambda: runtime.officeace_chat_min_interval,
                            allow_concurrent=True)
    # 通用上游端点：解析一次，既决定是否注册，也作为客户端 base_url。
    # 空串 = 本部署不启用该渠道（见 `_generic_endpoint`）。
    generic_endpoint = _generic_endpoint(config)
    # 通用上游：用户自行配置的标准端点，默认不节流（上游限流由它自己的 429 表达，
    # 引擎按 SOFT 冷却凭证）。内置那条一个部署一条；额外实例见下面的
    # `GENERIC_CHANNELS`，各自独立节流器。
    generic_pacer = Pacer(lambda: runtime.generic_chat_min_interval,
                          lambda: runtime.generic_chat_min_interval,
                          allow_concurrent=True)
    # `GENERIC_CHANNELS` 的额外实例：同一套端点校验与静态模型表，各自一条渠道
    # （独立统计键、独立节流桶、独立 `@名字`）。装配期一次解析，改配置要重启
    # ——与端点/代理同类，连接池已经建好。
    extra_generics = _generic_channel_endpoints(config)
    # 本 app 的渠道目录（内置 + 本次装配的通用实例）：**app 作用域**的不可变
    # 值，随装配结果构造一次，注入 executor / 管理台 / 别名解析。刻意不做
    # 进程级登记：同一进程里第二次 build_app 会整体覆盖那份全局表，先建的
    # app 就会把后建 app 的渠道当成自家合法渠道（串味）。
    # 重名校验在构造里做（先校验后返回，不留下半污染状态）。
    provider_catalog = ProviderCatalog(
        tuple(name for name, _, _ in extra_generics))
    # 按渠道出站代理：启动期解析一次，装配时注入到各 provider 的
    # httpx client；运行中改值需重启（连接池已建立，见 provider/proxy.py）。
    # 用本 app 的 catalog 而非内置常量：否则给 `GENERIC_CHANNELS` 里配的
    # 实例写代理会整段启动失败（提示「未知渠道」），配置项形同不存在。
    proxies = parse_provider_proxies(config.provider_proxies, provider_catalog.names)
    # 出口 IP 粘性：池按凭证 id 稳定分配，装配期一次设定（连接池已建，改值需重启）
    set_proxy_pool(CredentialProxyPool(parse_proxy_pool(config.credential_proxy_pool)))
    registry = providers if providers is not None else {
        "trae": TraeProvider(
            client=TraeClient(proxy=proxies.get("trae"),
                              # 上游不报缓存命中时按假定比例推算有效命中（只影响
                              # 积分/成本估算，报表仍记 NULL）；取热更值，校准
                              # 任务回写后下一帧即生效。
                              assumed_cache_ratio=(
                                  lambda: runtime.trae_assumed_cache_ratio),
                              # 对话通道：默认 llm_utils_chat，可配 create_agent_task
                              chat_transport=lambda: runtime.trae_chat_transport),
            pacer=chat_pacer,
            # 身份取热更值：会员开通后改配置即生效，不必重启（issue #56）
            identities=lambda: runtime.trae_identities),
        "codebuddy": CodeBuddyProvider(
            client=CodeBuddyClient(
                endpoint=_codebuddy_endpoint(config),
                sanitize_markers=lambda: runtime.codebuddy_sanitize_enabled,
                # 渠道级清洗策略（issue #327）：规则表与开关都可热更，下一请求生效
                sanitize_policy=lambda: runtime.sanitize_policy("codebuddy"),
                cli_version=config.codebuddy_cli_version,
                proxy=proxies.get("codebuddy"),
            ), pacer=chat_pacer),
        "codebuddy_intl": CodeBuddyIntlProvider(
            client=CodeBuddyClient(
                endpoint=_codebuddy_intl_endpoint(config),
                sanitize_markers=lambda: runtime.codebuddy_sanitize_enabled,
                sanitize_policy=lambda: runtime.sanitize_policy("codebuddy_intl"),
                # 国际站网关硬性要求首条 system（实测 400/11128），国内站无此要求
                require_leading_system=True,
                proxy=proxies.get("codebuddy_intl"),
                # 国际站指纹：稳定会话 id + 官方版本常量 + 会话/模型头 + JWT uid；
                # 体走 gzip（官方 CLI 形态）；探活结果落盘，避免重启后 20 连发
                intl=True,
                gzip_body=True,
                access_cache_path=model_access_cache_path(config.data_dir),
                cli_version=config.codebuddy_intl_cli_version,
            ), pacer=codebuddy_intl_pacer),
        "zen": ZenProvider(
            client=ZenClient(host=_zen_endpoint(config),
                             version=config.zen_opencode_version,
                             api_root=config.zen_api_root,
                             models_root=config.zen_models_root,
                             profile=config.zen_client_profile,
                             gate_tools=tuple(
                                 t.strip() for t in config.zen_gate_tools.split(",")
                                 if t.strip()) or ("bash", "read"),
                             user_agent=config.zen_user_agent,
                             probe_enabled=config.zen_probe_enabled,
                             bridge_url=config.zen_bridge_url,
                             proxy=proxies.get("zen")),
            pacer=zen_pacer),
        "kilo": KiloProvider(
            client=KiloClient(host=_kilo_endpoint(config),
                              proxy=proxies.get("kilo")),
            pacer=kilo_pacer),
        "opencode_go": OpenCodeGoProvider(
            client=OpenCodeGoClient(host=_opencode_go_endpoint(config),
                                    protocol=config.opencode_go_protocol,
                                    user_agent=config.opencode_go_user_agent,
                                    proxy=proxies.get("opencode_go")),
            pacer=opencode_go_pacer),
        "copilot": CopilotProvider(
            client=CopilotClient(host=_copilot_endpoints(config)[0],
                                 github_host=_copilot_endpoints(config)[1],
                                 proxy=proxies.get("copilot")),
            pacer=copilot_pacer),
        "qwen_code": QwenCodeProvider(
            client=QwenClient(host=_qwen_code_endpoint(config),
                              proxy=proxies.get("qwen_code")),
            pacer=qwen_code_pacer),
        "minimax_code": MiniMaxCodeProvider(
            client=MiniMaxCodeClient(
                region=config.minimax_code_region.strip().lower(),
                mavis=_minimax_code_endpoints(config)[0],
                oauth=_minimax_code_endpoints(config)[1],
                proxy=proxies.get("minimax_code")),
            pacer=minimax_code_pacer,
            models=(config.minimax_code_model_table or None)),
        "kiro": KiroProvider(client=KiroClient(proxy=proxies.get("kiro"))),
        "qoder": QoderProvider(
            client=QoderClient(host=_qoder_host(config),
                               gateway=_qoder_gateway(config),
                               proxy=proxies.get("qoder")),
            pacer=qoder_pacer),
        "codearts": CodeArtsProvider(
            client=CodeArtsClient(endpoint=_codearts_endpoint(config),
                                  proxy=proxies.get("codearts")),
            pacer=codearts_pacer),
        "raccoon": RaccoonProvider(
            client=RaccoonClient(host=_raccoon_endpoint(config),
                                 proxy=proxies.get("raccoon")),
            pacer=raccoon_pacer,
            captcha_bridge_url=config.raccoon_captcha_url),
        "lingxi": LingxiProvider(
            client=LingxiClient(host=_lingxi_endpoint(config),
                                proxy=proxies.get("lingxi")),
            pacer=lingxi_pacer),
        "officeace": OfficeAceProvider(
            client=OfficeAceClient(cloud_base=_officeace_endpoint(config),
                                   proxy=proxies.get("officeace")),
            pacer=officeace_pacer),
        **(
            {"generic": GenericProvider(
                client=GenericClient(
                    endpoint=generic_endpoint,
                    user_agent=config.generic_user_agent,
                    proxy=proxies.get("generic")),
                static_models=split_models(config.generic_models),
                pacer=generic_pacer)}
            if generic_endpoint else {}
        ),
        # 额外通用实例：与内置那条同构，仅渠道 id / 端点 / 代理 / 协议不同。
        # 节流器各建一个（同渠道同凭证共桶，跨渠道不排队）。
        **{
            name: GenericProvider(
                client=GenericClient(
                    endpoint=endpoint,
                    protocol=protocol,
                    user_agent=config.generic_user_agent,
                    proxy=proxies.get(name)),
                static_models=split_models(config.generic_models),
                pacer=Pacer(lambda: runtime.generic_chat_min_interval,
                            lambda: runtime.generic_chat_min_interval,
                            allow_concurrent=True),
                id=name,
            )
            for name, endpoint, protocol in extra_generics
        },
    }
    # 默认装配路径（生产）才种子无凭证渠道的虚拟凭证：测试注入自定义 registry
    # 时不应凭空多出一条无对应 provider 的凭证行。
    if providers is None:
        _seed_zen_credential(credentials)
        _seed_kilo_credential(credentials)
    # provider → {小写模型名: 上游原始 id}；api/models.list_models 拉取后就地更新，
    # executor 发请求前把归一名映射回各上游的原始大小写
    model_aliases: dict[str, dict[str, str]] = {}
    # 逐请求事件广播：StatsCollector 写入明细后 publish，SSE 实时流订阅。
    # 进程内即可——明细写入与订阅都在同一个进程（单进程 SQLite 部署）。
    live_events = LiveEventHub()
    # 日志环形缓冲（E3）：容量现读热更项 `log_buffer_lines`（0 = 关闭整页）。
    # 这里只建对象；handler 在 lifespan 里按当前值挂/摘，避免每个 build_app
    # 都往 root 上叠一个（测试会反复建 app）。
    # 日志落库（E3 持久化）：与内存环共用容量热更项之外的另一条上限。
    # `LOG_PERSIST_LINES=0` 时只保留内存环（页面照常，重启即清空）。
    # 日志/统计只读查询专用连接池（COD-321）：与主写连接隔离，避免高并发下
    # 只读分析查询与写事务争同一把 SQLite 写锁。池大小/获取超时可用
    # `READ_ONLY_POOL_SIZE` / `READ_ONLY_POOL_TIMEOUT` 覆盖（有默认值）。
    read_pool = ReadOnlyPool(db.path)
    log_repo = LogRepository(db, capacity=lambda: runtime.log_persist_lines,
                             read_pool=read_pool)
    log_buffer = LogBuffer(capacity=lambda: runtime.log_buffer_lines,
                           persist=log_repo)
    # 模型目录原始表的**同一引用**交给 executor（credit_rate 查询）与 Services
    # （list_models 缓存）——这里先建空 dict，Services 装配时直接挂它
    model_cache: dict[str, dict[str, Any]] = {}
    # 成本价表（OpenRouter 刊例价，USD/百万 token）：启动时同步读回落盘快照
    # （零上游请求），后台 model_catalog 循环再周期刷新。同一份 dict 引用交给
    # StatsCollector，刷新时就地替换后新写入的明细立即用上新价。
    price_table: dict[str, tuple[float, float, float]] = {}
    # 模型目录明细（管理台「模型列表」页）：与价表同一次抓取的更多元数据，
    # 同样启动读回、后台就地刷新。命名避开 main 里既有的「模型目录」缓存
    # （那是网关的 model_cache）。
    models_dev_catalog: dict[str, dict[str, Any]] = {}
    # 能力排行（Artificial Analysis 指数）：与价表同一次抓取（同一份 OpenRouter
    # 响应），同一节奏刷新。同一份 dict 引用交给路由层（每请求现读
    # app.state），刷新时就地替换后新请求立即用上新分数。
    model_benchmarks: BenchmarkTable = {}
    # 快照保存时刻（供管理台展示「这份数据何时拉取」）：启动读回，每轮后台
    # 刷新后更新。三个表同一次抓取，故只有一个时刻。
    price_saved_at: float | None = None
    try:
        price_table, model_benchmarks, models_dev_catalog, price_saved_at = (
            load_catalog_snapshot(config.data_dir))
    except Exception as error:  # noqa: BLE001 - 价表是加速手段，失败不阻断服务
        logger.warning("恢复落盘模型目录失败: %s", error)
    # 目录 x0 的实测校准：上游改计费不改目录时，用 `usage_events` 里
    # `credit_estimated=0` 的真实扣费把「免费」纠正成实际倍率，否则免费档
    # 会一直压过到期积分（见 `db/paid_models.py` 的模块 docstring）。
    # 先于 StatsCollector 创建：写入回调要 `invalidate()` 它，让「刚观测到的
    # 真扣费」立刻参与选号，而不是等 600s 快照 TTL。
    paid_models = PaidModelRepository(db)
    # 压缩预算的 usage 校准（issue #331）：按 (渠道, 模型) 聚合真实
    # `input_tokens / input_tokens_estimate` 中位数；写入回调同时让它失效，
    # 新样本不必等 600s TTL 才参与（与 paid_models 同一节奏）。
    # 只读池与 stats/log 同口径（COD-330）：校准扫描走只读连接，不占主写连接。
    token_calibration = TokenCalibrationRepository(db, read_pool=read_pool)
    stats_collector = StatsCollector(
        db, prices=lambda: price_table, usd_cny_rate=lambda: runtime.usd_cny_rate,
        on_record=live_events.publish,
        on_write=lambda: (paid_models.invalidate(), token_calibration.invalidate()))
    # 凭证级限额护栏：配置表 + 当日用量聚合注入 LimitGuard（快照缓存），
    # executor 选号前用它过滤触顶候选；管理台改完 invalidate() 立即生效。
    limits_repo = LimitsRepository(db)
    # 主动探活结论表（只供管理台展示 + 探活成功清负缓存）：与调度状态严格分开，
    # 见 src/tasks/model_probe.py 的模块 docstring。
    model_probes = ModelProbeRepository(db)
    limit_guard = LimitGuard(limits_repo,
                             lambda since: day_usage(db, since=since))
    # 成本档（默认关闭）：聚合最近窗口内 usage_events 已有列的实测单位价，
    # 供调度器在同一健康档同分凭证之间做「便宜者优先」。窗口/阈值是成本档
    # 自有默认值（与延迟档数值相同但互不绑定），带 30s 短 TTL 缓存。
    cost_ranking = CostRanking(
        lambda since, model: cost_rows(db, since, model))
    # 延迟档（默认关闭）：聚合最近窗口内 usage_events 已有列的 p50 延迟，
    # 供调度器在同一健康档同分凭证之间做「快者优先」。窗口/阈值/开关全部
    # 现读运行态覆盖层，管理台改完下一请求即生效；带 30s 短 TTL 缓存。
    latency_ranking = LatencyRanking(
        lambda since, model: latency_rows(db, since, model),
        window=lambda: runtime.latency_window_seconds,
        min_samples=lambda: runtime.latency_min_samples)
    # Key 级配额：当日用量按 api_key_id 聚合（明细表），RPM/TPM/并发走进程内
    # 滑动窗口——不落库、重启清零，单进程部署下即精确。
    key_usage = KeyUsageRepository(db)
    key_quota = KeyQuotaGuard(key_usage.for_key)
    # 用户级配额（Playground 会话直连）：按用户名聚合当日用量——该用户经任何
    # 入口的流量都计入，否则「你自己 Key 刷爆了但仍能用 Playground 无限调」。
    user_quota = KeyQuotaGuard(key_usage.for_user)
    # 凭证在途租约：跨渠道的「单账号并发上限」，选号前过滤 + 请求结束释放。
    # 上限现读运行态覆盖层，管理台改完下一请求即生效（无快照，无需 invalidate）。
    inflight_guard = InflightGuard(lambda: runtime.max_inflight_per_credential)
    # 冷却到期半开探测：到期先放 1 个请求，成功再全量回池（进程内状态，
    # 重启丢失只会让每个号多探一次）。
    half_open_guard = HalfOpenGuard()
    # 压缩收益计数器：与 `/metrics`、`/api/stats/compression` 共用同一个实例
    # （统计页要「省下的 token」与「同期命中率」并排读）。启动从
    # `DATA_DIR/compress_buckets.json` 读回小时桶，重启不再清空窗口差异；
    # 挂到 app.state 是为了测试可以注入独立实例，不影响进程级单例。
    # 保留期传零参 lambda 现读运行态覆盖层：管理台改 retention_days 后，
    # 下一次跨小时裁剪即按新值丢桶（与 StatsQuery/RetentionTask 同口径）。
    compress_stats = CompressStats.load(
        compress_buckets_path(config.data_dir),
        retention_days=lambda: runtime.retention_days)
    executor = Executor(ExecutorDeps(providers=registry, credentials=credentials,
                                     scheduler=Scheduler(
                                         expiry_window=lambda: runtime.quota_expiry_window_seconds,
                                         secondary_expiry_window=lambda: (
                                             runtime.quota_expiry_secondary_window_seconds)),
                                     default_model=lambda: runtime.default_model,
                                     stats=stats_collector,
                                     max_auto_continues=config.auto_continue_max,
                                     # 流式 usage 注入（默认开、可热更）：每次请求现读
                                     stream_usage_include=lambda: (
                                         runtime.stream_usage_include),
                                     complete_timeout_seconds=(
                                         config.upstream_complete_timeout_seconds),
                                     # A1 流式计时（默认 0=关，管理台可热更）：每次取
                                     # 下一个上游事件时现读，改完下一帧即生效
                                     first_event_timeout_seconds=lambda: (
                                         runtime.stream_first_event_timeout_seconds),
                                     stream_idle_timeout_seconds=lambda: (
                                         runtime.stream_idle_timeout_seconds),
                                     model_idle_timeout_overrides=lambda: (
                                         runtime.model_idle_timeout_overrides),
                                     # A4 短冷却「等待续上」（默认 0=关）：全池都在
                                     # 短冷却时等最近的一个到期，而不是直接 503
                                     short_cooldown_wait_seconds=lambda: (
                                         runtime.short_cooldown_wait_seconds),
                                     affinity=ConversationAffinity(
                                         ttl_seconds=lambda: runtime.conversation_sticky_seconds),
                                     upstream_model_name=lambda provider_id, model_name: (
                                         model_aliases.get(provider_id, {}).get(
                                             model_name.lower(), model_name)
                                     ),
                                     model_suggestions=lambda name: _similar_models(
                                         name, model_aliases),
                                     fallback_groups=lambda: parse_fallback_groups(
                                         runtime.model_fallback_groups),
                                     # reasoning 控制（默认全关）：剥离出站思考内容
                                     # + 按渠道改写客户端显式给的档位。两者都现读
                                     # 运行态覆盖层，管理台改完下一请求即生效
                                     force_disable_thinking=lambda: runtime.force_disable_thinking,
                                     reasoning_effort_map=lambda: runtime.reasoning_effort_map,
                                     privacy_rules=lambda: runtime.privacy_rules,
                                     privacy_placeholder_roundtrip=lambda: (
                                         runtime.privacy_placeholder_roundtrip),
                                     # 精确响应缓存（默认关）：三个参数都是零参
                                     # callable，管理台改完下一个请求即生效
                                     response_cache=ResponseCache(
                                         enabled=lambda: runtime.response_cache_enabled,
                                         ttl_seconds=lambda: runtime.response_cache_ttl_seconds,
                                         max_entries=lambda: (
                                             runtime.response_cache_max_entries)),
                                     provider_catalog=provider_catalog,
                                     model_aliases=model_aliases,
                                     # 同一份 dict 的引用：模型目录恢复 / 拉取后
                                     # executor 立即可见（倍率查询走它）
                                     model_list_cache=model_cache,
                                     # 实测扣费校准：目录写 x0 但最近 24h 有真实
                                     # 扣费的 (渠道, 模型) 按实测均值覆盖，见
                                     # `Executor._observed_paid_rate`
                                     paid_models=paid_models.observed_rates,
                                     # 上下文压缩（修订）：选号后按实际服务
                                     # 渠道的窗口裁剪；settings 传运行态覆盖层，
                                     # 开关与四个参数每请求现读（热更）
                                     context_compress=build_context_compressor(
                                         model_cache, model_aliases, runtime,
                                         stats=compress_stats,
                                         calibration=token_calibration.factor),
                                     # 前缀缓存诊断（默认关）：命中率异常时
                                     # 在管理台打开，日志里就能看到前缀在哪条
                                     # 消息分叉、压缩是否每轮都在裁
                                     prefix_debug=build_prefix_observer(runtime),
                                     limits=limit_guard,
                                     inflight=inflight_guard,
                                     half_open=half_open_guard,
                                     # 成本档：聚合层常驻注入，开关每次选号现读
                                     # （管理台热更后下一个请求即生效）；关闭时
                                     # 排序键不变
                                     cost=cost_ranking,
                                     cost_enabled=lambda: (
                                         runtime.cost_routing_enabled),
                                     # 延迟档：聚合层常驻注入，开关每次选号现读
                                     # （管理台热更后下一个请求即生效）；关闭时
                                     # 排序键不变
                                     latency=latency_ranking,
                                     latency_enabled=lambda: (
                                         runtime.latency_routing_enabled),
                                     # 内容拒绝归因：按 (发起者, 渠道) 计数；
                                     # 阈值 0（默认）只记录不拦截
                                     access_freezes=access_freezes,
                                     access_freeze_threshold=lambda: (
                                         runtime.access_freeze_threshold),
                                     # 按 (渠道, 模型) 的事前节流：配置留空时
                                     # wait() 立即返回（零开销），见
                                     # `engine/model_rate.py`
                                     model_rate=ModelRateLimiter(
                                         lambda: runtime.model_chat_min_intervals),
                                     # 按请求特征分档选模型（`MODEL_TIER_RULES`）：
                                     # 命中就把小请求 / 思考 / 长上下文解析到
                                     # 档位指定的模型，再走原选号。留空 = 不分档，
                                     # 见 `engine/model_tier.py`
                                     tier_rules=lambda: parse_tier_rules(
                                         runtime.model_tier_rules)))

    # 即时额度探测：新增凭证 / OAuth 保存 / 账号切换 / 签到成功后重探测。
    # 定义在 lifespan 之前：签到任务要在装配时拿到它（签到=积分变化的那一刻，
    # 等下一轮周期探测会让「套餐明细」和额度合计最多旧一小时）。
    def schedule_probe(credential_id: str) -> None:
        """新增凭证 / OAuth 保存 / 账号切换 / 签到后立即重探测（不阻塞响应）。

        周期扫描是 60 分钟一轮，若不等这一轮，刚加进来的凭证在界面上会一直
        显示「未探测到额度」，调度器也只能把它排在 known 之后。
        """
        provider_id = credentials.provider_of(credential_id)
        provider = registry.get(provider_id or "")
        # 解不开（APP_SECRET 换过 / 密文损坏）→ 跳过这条凭证，不让后台任务
        # 因一条坏凭证整轮失败
        try:
            data = credentials.credential_data(credential_id)
        except CredentialDecryptError:
            return
        if provider is None or data is None:
            return

        async def probe() -> None:
            try:
                quota = await provider.probe_quota(data)
            except Exception as error:  # noqa: BLE001 - 探测失败标记为未探测
                logger.warning("即时额度探测失败 %s: %s", credential_id, error)
                reason = relogin_reason(provider_id or "", error, provider)
                if reason:
                    # 刚导入 / 刚签到的号若已 401，立即停用：否则下一轮调度
                    # 还会挑中它再撞一次，管理台也要等聊天失败才知道要重贴。
                    credentials.mark_relogin_required(credential_id, reason)
                else:
                    credentials.mark_probe_failed(credential_id)
                return
            credentials.save_quota(credential_id, quota)

        # 完成后从列表里摘除：否则长时间运行会无限累积已完成的 Task 对象
        task = asyncio.create_task(probe())
        app.state.pending_probes.append(task)
        task.add_done_callback(lambda done: _forget_task(done, app.state.pending_probes))

    @asynccontextmanager
    async def lifespan(app_: FastAPI):
        services_ = app_.state.services
        # 落盘目录回灌（同步、零上游请求）：别名表立刻可用，扁平名请求马上就能
        # 把候选收窄到真正持有该模型的渠道。放在最前面（runner 与预热之前）——
        # 否则启动到预热跑完这段时间里别名表是空的，请求会按全部渠道扇出，
        # 真实打一轮不认该模型的上游（CodeBuddy 11102 / TRAE 4001）。
        # 读取失败只丢缓存，见 model_catalog。
        _restore_model_list(services_)

        async def _refresh_channel_models() -> dict[str, int]:
            """后台兜底刷新渠道模型列表一轮。

            只回报条目数：整份列表有几百条，塞进任务运行态会被管理台原样渲染。
            没有这条循环时，模型表只在有人调 `/v1/models` / Playground 时按 TTL
            刷新——纯 API 用法的部署（客户端自己缓存了列表）会让归属表与落盘
            快照一起变陈旧：上游新增的模型不认识 → 扁平名请求扇出，各渠道回
            11102/4001 并写上 6 小时起步的 (凭证, 模型) 负缓存。
            """
            result = await models.list_models(services_)
            return {"models": len(result.get("data") or [])}

        async def _refresh_model_catalog() -> dict[str, int]:
            """后台刷新模型目录一轮：拉 OpenRouter → 建三张表 → 落盘 → 就地换入。

            价格（成本估算）、明细（「模型列表」页）与能力分（Playground /
            `/v1/models`）来自同一次抓取，故一个任务、一个快照文件、一个
            `saved_at`。

            就地替换（clear + update）而不是重新绑定变量：StatsCollector 持有
            价表 dict 的引用、路由层每请求现读 `app.state` 里那两个，换引用会
            让它们读到旧表。返回条目数供运行态展示（整张表几百条，不透传原始
            数据）。
            """
            raw = await fetch_openrouter_models(config.openrouter_models_url)
            table = build_price_table(raw)
            if not table:
                raise RuntimeError("OpenRouter 返回空价表")
            benchmarks = build_benchmark_table(raw)
            catalog = build_model_catalog(raw)
            price_table.clear()
            price_table.update(table)
            model_benchmarks.clear()
            model_benchmarks.update(benchmarks)
            models_dev_catalog.clear()
            models_dev_catalog.update(catalog)
            save_catalog(config.data_dir, price_table, model_benchmarks,
                         models_dev_catalog)
            app_.state.price_saved_at = time.time()
            return {"models": len(price_table)}

        # 传 runtime（而非 env 快照）：后台循环的热更值每轮现读覆盖层。
        upstream_status_task = UpstreamStatusTask(
            upstream_status_store,
            timeout=config.upstream_status_timeout_seconds,
            enabled=lambda: runtime.upstream_status_enabled)
        model_probe_task = ModelProbeTask(
            credentials, registry, model_probes,
            upstream_model=lambda provider_id, name: (
                model_aliases.get(provider_id, {}).get(name.lower(), name)),
            ledger=failure_ledger)
        app_.state.model_probe_task = model_probe_task
        # 按账号单测一个模型（`POST /api/models/availability/probe`）：只读模型列表
        # 缓存做「不在目录」判定，写一行 `username='system'` 的 usage_events。
        app_.state.account_model_probe = AccountModelProbe(
            credentials, registry, stats_collector,
            catalog=lambda provider_id: (app_.state.services.model_list_cache
                                         .get(provider_id) or {}))
        # OTLP/HTTP JSON 指标出口（默认关）：端点为空时导出器 `enabled=False`，
        # 循环每轮 no-op、一个连接都不建。数据源与 `/metrics` 完全同源。
        services_ = app_.state.services
        otlp_exporter = OtlpExporter(config.otlp_endpoint,
                                     headers=config.otlp_headers,
                                     snapshot=lambda: metrics_snapshot(
                                         services_.stats_query,
                                         app_.state.stats_collector))
        app_.state.otlp_exporter = otlp_exporter
        otlp_task = OtlpExportTask(otlp_exporter)
        runner = build_runner(credentials, registry, app_.state.stats_collector, runtime,
                              growth_events=app_.state.growth_events,
                              credit_events=credit_events,
                              checkin_events=checkin_events,
                              credential_events=credential_events,
                              access_freezes=app_.state.access_freezes,
                              audit=audit,
                              alerts=alerts,
                              logs=app_.state.services.log_repo,
                              backup=BackupTask(config.db_path,
                                                keep=lambda: runtime.backup_keep),
                              upstream_status=upstream_status_task,
                              cache_ratio=CacheRatioTask(db, runtime),
                              model_probe=model_probe_task,
                              model_probe_minutes=lambda: runtime.model_probe_minutes,
                              otlp_export=otlp_task,
                              otlp_export_seconds=lambda: config.otlp_export_seconds,
                              otlp_export_enabled=lambda: otlp_exporter.enabled,
                              model_catalog=_refresh_channel_models,
                              openrouter_catalog=_refresh_model_catalog,
                              failure_ledger=failure_ledger,
                              on_checkin_success=schedule_probe,
                              openrouter_catalog_minutes=(
                                  lambda: runtime.openrouter_catalog_minutes))
        app_.state.task_runner = runner
        # **首轮探测/刷新放后台**：`start()` 内联 await 的是两个真实的上游网络
        # 调用（quota_probe 每凭证一个请求、token 预刷新同样出网），最慢十几秒；
        # 内联会让 lifespan startup 一直不结束 → uvicorn 还没开始 accept，
        # 容器/launchd 的健康探针在窗口内判 unhealthy（重启循环）。这也与上面
        # 预热三兄弟「不内联 await」的口径一致。
        # 关闭期先收尾这个 task 再停循环（见 finally）：否则 stop 先跑，
        # start 又把周期循环建出来，那些循环没人 cancel。
        app_.state.task_runner_start_task = asyncio.create_task(runner.start())
        # 预热模型别名表：放后台跑（force 绕过 TTL）。
        # 不内联 await 的原因：zen 免费层探活最慢的模型可占十几秒，内联会让应用
        # 在这段时间里不响应 /health，容器存活探针可能误判；动态拉取失败仅记日志。
        app_.state.model_warmup_task = asyncio.create_task(_warm_model_list(services_))
        # 价表 / 能力分 / 模型明细同理：仅在无落盘快照时后台补拉一次，避免首次
        # 部署的成本与分数空窗到下一轮（默认 24 小时后）。
        app_.state.catalog_warmup_task = asyncio.create_task(
            _warm_model_catalog(_refresh_model_catalog, price_table))
        # 上游状态页同理：不预热的话运维页在重启后要空等一个周期（默认 5 分钟）
        # 才第一次有数据。放在后台跑（8 个外部端点，不抢启动时间）。
        app_.state.upstream_warmup_task = asyncio.create_task(
            _warm_upstream_status(upstream_status_task))
        # 老库 token 列回填：一次性、幂等，放后台（读路径已不再写库）。
        app_.state.token_backfill_task = asyncio.create_task(
            _backfill_credential_tokens(credentials, audit))
        # v45 老库小时汇总回填：一次性、幂等（条件不成立时立刻返回），放后台。
        app_.state.hourly_backfill_task = asyncio.create_task(
            _backfill_hourly_dim(app_.state.hourly_backfill))
        # 让预热任务先跑一步：失败时日志立即落盘（成功与否都不阻塞下面 yield）。
        await asyncio.sleep(0)
        try:
            yield
        finally:
            # **先等 start 收尾**：start 未完成时周期循环多半还没建出来，
            # 先 stop 是 no-op，随后 start 把循环建出来 → 无人 cancel 的孤儿
            # 任务带着事件循环跑。start 里的两个 run_once 均在 `_guarded`
            # 内（异常已吞），这里即使抛 CancelledError 也要继续 stop。
            start_task = getattr(app_.state, "task_runner_start_task", None)
            if start_task is not None and not start_task.done():
                with contextlib.suppress(Exception):
                    await start_task
            await runner.stop()
            warmup = getattr(app_.state, "model_warmup_task", None)
            if warmup is not None and not warmup.done():
                warmup.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await warmup
            catalog_warmup = getattr(app_.state, "catalog_warmup_task", None)
            if catalog_warmup is not None and not catalog_warmup.done():
                catalog_warmup.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await catalog_warmup
            # 上游状态页预热同理：它在等 8 个外部端点，不取消会把 in-flight
            # 的 httpx 请求带出事件循环。
            upstream_warmup = getattr(app_.state, "upstream_warmup_task", None)
            if upstream_warmup is not None and not upstream_warmup.done():
                upstream_warmup.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await upstream_warmup
            # token 列回填：同属预热类后台任务，关闭时收尾，别把写带出事件循环
            # （关库后写会报错）。
            backfill_task = getattr(app_.state, "token_backfill_task", None)
            if backfill_task is not None and not backfill_task.done():
                backfill_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await backfill_task
            # 小时汇总回填同为预热类后台任务：不取消会把写事务带出事件循环
            # （关库后写会报错）。
            hourly_backfill_task = getattr(app_.state, "hourly_backfill_task", None)
            if hourly_backfill_task is not None and not hourly_backfill_task.done():
                hourly_backfill_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hourly_backfill_task
            # stale-while-revalidate 的后台刷新任务：不取消会把 in-flight 的
            # 上游请求（zen 探活可占十几秒）带出事件循环，关闭变慢且报错。
            for task in list(services_.model_refresh_tasks):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            services_.model_refresh_tasks.clear()
            services_.pending_model_refreshes.clear()
            for task in app_.state.pending_probes:
                task.cancel()
            app_.state.pending_probes.clear()
            for provider in registry.values():
                closer = getattr(provider, "aclose", None)
                if callable(closer):
                    await closer()
            for oauth in getattr(app_.state, "upstream_auth", {}).values():
                closer = getattr(oauth, "aclose", None)
                if callable(closer):
                    await closer()
            # 摘掉日志缓冲处理器：否则已关闭的 app 实例仍被 root 引用，
            # 反复建 app 的测试里每条日志会写进多个死实例。
            detach_root_handler(log_buffer)
            # 日志落库队列排空后再关库：消费者线程持自己的连接，先关库会让
            # 最后几批日志写不进去（排障最需要的恰恰是崩溃/停机前的几条）。
            log_repo.close()
            # 统计批量缓冲也要在关库前排空：`record()` 现在先入队再等本行提交，
            # 正常稳态队列为空，但停机瞬间仍在途的行必须落库，否则「最后几个
            # 请求」的用量永久丢失。`atexit` 钩子是兜底（那时库已关，写不进去
            # 只会计一次 `write_failures`），所以这里先排一次。
            stats_collector.flush()
            # 压缩收益的小时桶同理：正常路径有 60s 节流落盘，停机补一次，
            # 否则最后一次落盘到停机之间的收益会丢。
            compress_stats.flush()
            read_pool.close()
            db.close()

    app = FastAPI(title="Coding2API", version=app_version(), lifespan=lifespan,
                  # API 结构不对外暴露：匿名可拉全量端点清单等于送侦察图。
                  # 本地调试需要 Swagger 时 ENABLE_DOCS=true 显式打开。
                  redoc_url=None,
                  docs_url="/docs" if config.enable_docs else None,
                  openapi_url="/openapi.json" if config.enable_docs else None)
    # BodySizeLimitMiddleware 必须在最外层：FastAPI.add_middleware 会把后加
    # 的包在更外层，所以它在最后添加（见 build_app 末尾）。
    app.state.settings = config
    # 热更覆盖层单独挂一份：管理台写完后要能立刻拿到新的 snapshot，
    # 同时避免把「进程启动时的 env 快照」和「当前生效值」混为一谈。
    app.state.runtime_settings = runtime
    app.state.users = store
    app.state.user_repo = user_repo
    app.state.audit = audit
    app.state.access_freezes = access_freezes
    app.state.credentials = credentials
    app.state.api_keys = api_keys
    app.state.executor = executor
    app.state.stats_collector = stats_collector
    # 压缩收益计数器（`/metrics` 与 `/api/stats/compression` 读它）
    app.state.compress_stats = compress_stats
    app.state.growth_events = growth_events
    app.state.checkin_events = checkin_events
    app.state.credential_events = credential_events
    app.state.stats_query = StatsQuery(
        db,
        read_pool=read_pool,
        # TRAE 上游不再上报缓存命中：展示层按校准后的假定命中率给 ≈ 值
        # （只影响显示，不改变 cached_tokens / 聚合口径）
        cache_assumption=lambda provider: (
            runtime.trae_assumed_cache_ratio if provider == "trae" else None),
        # 明细保留期：前端「分位只覆盖 N 天」等文案与清理任务共用同一配置，
        # 改运行时覆盖后新请求即反映，避免界面承诺与实际裁剪静默分叉。
        retention_days=lambda: runtime.retention_days)
    # SSE 实时流的订阅中心（与 StatsCollector 的 on_record 同源）
    app.state.live_events = live_events
    # v45 老库回填：判定 / 执行 / 状态都在这一个实例上，启动任务与管理台入口
    # 共用它（同一把锁 → 「正在跑」对两边都可见，不会叠两轮全量重算）。
    app.state.hourly_backfill = HourlyDimBackfill(
        db, audit, retention_days=lambda: runtime.retention_days)
    app.state.log_buffer = log_buffer
    app.state.upstream_auth = _upstream_auth(registry, config,
                                             provider_catalog)
    app.state.pending_probes = []
    app.state.model_aliases = model_aliases
    app.state.model_list_cache = model_cache
    app.state.price_table = price_table
    app.state.models_dev_catalog = models_dev_catalog
    app.state.price_saved_at = price_saved_at
    # 能力排行表：与 models_dev_catalog 同一形态挂在 app.state（运行数据，不是
    # 仓储/引擎依赖），刷新时就地换值，路由层每请求现读。
    app.state.model_benchmarks = model_benchmarks
    # 待完成的 TRAE 回调登录：{用户名: (started_at_monotonic, state)}。
    # 按发起人分键：单槽全局态会被两个管理员的并发登录互相覆盖，
    # 把 A 的凭证记到 B 名下。回调不带 state，故用会话 Cookie 认发起人。
    app.state.pending_callbacks = {}
    app.state.login_throttle = LoginThrottle()
    # 上游状态页快照（纯内存）：任务就地替换，路由每请求现读。
    app.state.upstream_status = upstream_status_store
    # zen 免费档 Bun 侧车存活探测（`/health`、`/metrics` 共用同一个实例，
    # 内部 TTL 缓存；重启由镜像 CMD 的看守循环负责，见 Dockerfile）。
    app.state.zen_bridge = ZenBridgeMonitor(config.zen_bridge_url)

    # 路由层共享依赖容器（TECHNICAL §2 deps.py）
    services = Services(
        settings=runtime,
        credentials=credentials,
        growth_events=growth_events,
        credit_events=credit_events,
        checkin_events=checkin_events,
        credential_events=credential_events,
        api_keys=api_keys,
        executor=executor,
        registry=registry,
        users=store,
        user_repo=user_repo,
        audit=audit,
        access_freezes=access_freezes,
        alerts=alerts,
        limits=limits_repo,
        response_sessions=ResponseSessionRepository(db),
        model_probes=model_probes,
        limit_guard=limit_guard,
        key_quota=key_quota,
        key_usage=key_usage,
        user_quota=user_quota,
        stats_query=app.state.stats_query,
        hourly_backfill=app.state.hourly_backfill,
        login_throttle=app.state.login_throttle,
        live_events=live_events,
        stats=stats_collector,
        log_buffer=log_buffer,
        log_repo=log_repo,
        upstream_auth=app.state.upstream_auth,
        provider_catalog=provider_catalog,
        model_aliases=model_aliases,
        # executor 拿的就是这一份引用：目录恢复 / 拉取 / TTL 刷新写进来后，
        # 聊天路径的倍率查询立即看到新数据
        model_list_cache=model_cache,
        schedule_probe=schedule_probe,
        inflight=inflight_guard,
    )
    app.state.services = services

    # --------------------------------------------- 安全中间件（PROPOSAL §6）
    # Host 白名单（防 DNS rebinding）+ 安全响应头；请求体上限由 ASGI 中间件处理
    # （纯读 content-length 会被 chunked 请求绕过）。
    app.middleware("http")(security_middleware)
    # CORS 不在这里注册：它必须是**最外层**（连 BodySizeLimit 自造的 413 也要带
    # 头），所以放到下面所有 add_middleware 之后。

    register_exception_handlers(app)

    # ------------------------------------------------------------- 对外端点

    # 同时接受 GET 与 HEAD：FastAPI 的 APIRoute 不像 Starlette 那样自动给 GET
    # 补 HEAD，只注册 GET 时监控发 `curl -I /health` 会一直吃 405。HEAD 用单独
    # 装饰器挂同一个处理函数并排除出 schema——若写成 api_route(methods=[...])，
    # OpenAPI 里 GET/HEAD 会撞出重复 operationId。HEAD 的 body 由 ASGI 层按
    # 协议丢弃，处理函数照常返回同一份内容即可。
    @app.get("/health")
    @app.head("/health", include_in_schema=False)
    async def health(request: Request):
        """存活探针（HTTP 恒 200）+ zen 免费档侧车存活。

        HTTP 状态码不随侧车变化：容器 healthcheck 是**存活**语义，重启修不好
        一个死掉的侧车，而侧车只影响 zen 一条渠道（其余九条必须照常可用）。
        故障通过 `status="degraded"` 与 `zen_bridge.status="down"` 出进程，
        外部监控据此报警。
        """
        bridge = await request.app.state.zen_bridge.state()
        return {"status": "degraded" if bridge.status == "down" else "ok",
                "zen_bridge": {"status": bridge.status, "detail": bridge.detail}}

    @app.get("/healthz")
    @app.head("/healthz", include_in_schema=False)
    async def healthz():
        """就绪探针：可用凭证数为 0 时回 503（ready>0 回 200）。

        `/health` 只回答「进程还在吗」（恒 200，容器存活探针用）；`/healthz`
        额外暴露凭证池计数，并在 `ready == 0` 时回 503——那是「进程活着但没有
        任何可用凭证」的状态，对话请求必然 503，负载均衡/外部监控应据此摘流量。
        计数在两种状态下都返回，监控可读到「为什么不可用」。

        注意：容器 healthcheck 请继续用 `/health`（存活语义）。把探针指到
        `/healthz` 会在池子耗尽时把容器标成 unhealthy，而重启并不能修好一个
        没有可用凭证的池子。
        """
        counts = services.credentials.pool_counts()
        ready = counts["ready"] > 0
        payload = {"status": "ok" if ready else "unavailable",
                   "service": "coding2api", "version": app_version(),
                   "credentials": counts}
        return JSONResponse(status_code=200 if ready else 503, content=payload)

    # 路由挂载（src/api 各模块；静态资源最后注册，catch-all 会匹配所有路径）
    app.include_router(admin_auth.create_router(services))
    app.include_router(admin_credentials.create_router(services))
    app.include_router(admin_keys.create_router(services))
    app.include_router(admin_settings.create_router(services))
    app.include_router(admin_backups.create_router(services))
    app.include_router(admin_model_catalog.create_router(services))
    app.include_router(admin_model_availability.create_router(services))
    app.include_router(admin_alerts.create_router(services))
    app.include_router(admin_badges.create_router(services))
    app.include_router(admin_upstream.create_router(services))
    app.include_router(admin_access_freezes.create_router(services))
    app.include_router(admin_stats.create_router(services))
    app.include_router(admin_billing.create_router(services))
    app.include_router(admin_users.create_router(services))
    app.include_router(admin_audit.create_router(services))
    # 服务端日志页（E3）：admin-only 只读视图；`log_buffer_lines=0` 时回 404。
    app.include_router(logs.create_router(services))
    app.include_router(activate.create_router(services))
    app.include_router(chat.create_router(services))
    app.include_router(completions.create_router(services))
    app.include_router(embeddings.create_router(services))
    app.include_router(responses.create_router(services))
    app.include_router(messages.create_router(services))
    app.include_router(gemini.create_router(services))
    app.include_router(tools.create_router(services))
    app.include_router(models.create_router(services))
    app.include_router(codex_models.create_router(services))
    app.include_router(balance.create_router(services))
    app.include_router(playground.create_router(services))
    app.include_router(authorize.create_router(services))
    app.include_router(usage.create_router(services))
    # Prometheus 指标出口（无鉴权，与 /healthz 同口径）：必须注册在 SPA
    # catch-all 之前，否则会被通配路由吞掉返回 index.html。
    app.include_router(metrics.create_router(services))

    # ------------------------------------------------------- 前端静态资源
    _static.register_spa_routes(app)

    app.add_middleware(BodySizeLimitMiddleware)
    # 请求级结构化日志：在 RequestId 内侧（要用它生成的 ID）、在 BodySizeLimit
    # 外侧（413 也是请求结果，要记下来）。热更开关走取值器，改完下一请求生效。
    app.add_middleware(RequestLogMiddleware,
                       enabled=lambda: bool(runtime.request_log_enabled))
    # 上游尝试响应头（X-Upstream-Attempts / X-Upstream-Degraded）：在
    # RequestId 内侧、BodySizeLimit 外侧。热更开关关时不写且主动剥离同名头；
    # 未处理异常就地回 500 并带上这两个头（ServerErrorMiddleware 在本层之外）。
    app.add_middleware(UpstreamHeadersMiddleware,
                       enabled=lambda: bool(runtime.expose_upstream_headers))
    # Key 配额余量响应头（`x-ratelimit-limit/remaining/reset-requests`）：
    # 快照由 /v1 配额准入处写进请求上下文，这里只负责在成功响应上发头；
    # 无快照（Playground / 配额全关）不发，并剥离上游同名头。
    app.add_middleware(RateLimitHeadersMiddleware)
    # 请求 ID 必须比 BodySizeLimitMiddleware 更外层：请求体超限时后者自己造
    # 413 响应（不经过更内层的 security），只有比它更外层才能保证**任何**响应
    # （含 413 / Host 校验 400）都带上 X-Request-ID。
    app.add_middleware(RequestIdMiddleware)
    # CORS 必须是最外层（最后一个 add_middleware）：预检要在 Host / 黑名单 /
    # 鉴权之前应答，且 BodySizeLimit 自造的 413、security 造的 400/403 都要带上
    # CORS 头，前端才能读错误体（与 webapp/security.py 的承诺一致）。
    # 白名单为空时纯透传，行为与引入前一致。
    app.middleware("http")(cors_middleware)
    # 日志缓冲挂到 root（幂等）：只在 `log_buffer_lines > 0` 时挂，关闭时摘掉；
    # 与 `_RootHandler`（stdout/stderr）并存，不改变既有落盘行为。放在最后
    # 是为了让上面所有装配期的日志也能进缓冲（首个快照更有用）。
    sync_root_handler(log_buffer)
    return app


def _upstream_auth(registry: dict, settings: Settings,
                   catalog: ProviderCatalog | None = None) -> dict:
    """返回支持 poll 轨道的 provider 的 OAuth 实现。

    CodeBuddy 走设备码轮询（国内站与国际站各一套：endpoint 不同、登录域名不同）；
    Qoder 走设备码 PKCE（默认区域由 openapi 主机推导，登录时可被
    `realm`/`domain` 参数覆盖，见 `QoderOAuth.start`）；
    CodeArts 走门户 ticket 轮询（token 响应直接给临时 AK/SK，无本地回调）；
    officeAce 走云端授权码轮询（回调由云端承接，同样无本地回调）。
    """
    flows: dict = {}
    proxies = parse_provider_proxies(
        settings.provider_proxies,
        catalog.names if catalog is not None else ProviderCatalog().names)
    for channel in ("codebuddy", "codebuddy_intl"):
        provider = registry.get(channel)
        client = getattr(provider, "client", None)
        endpoint = getattr(client, "endpoint", None)
        if endpoint is not None:
            flows[channel] = CodeBuddyOAuth(
                endpoint, proxy=proxies.get(channel),
                intl=bool(getattr(client, "intl", False)),
                cli_version=getattr(client, "cli_version", None))
    copilot = registry.get("copilot")
    copilot_client = getattr(copilot, "client", None)
    if copilot_client is not None:
        flows["copilot"] = CopilotOAuth(
            client_id=getattr(settings, "copilot_github_client_id", "")
            or DEFAULT_CLIENT_ID,
            token_client=copilot_client, proxy=proxies.get("copilot"))
    if registry.get("qwen_code") is not None:
        # 登录/刷新固定在 auth.qwen.ai（`OAUTH_HOST`），聊天走 api.qwen.ai 的
        # OpenAI 兼容端点；两者不是同一主机，故不能像其它渠道那样复用
        # `client.host`。
        flows["qwen_code"] = QwenCodeOAuth(proxy=proxies.get("qwen_code"))
    if registry.get("minimax_code") is not None:
        # MiniMax Code 的设备码 + PKCE 轨：主机来自配置（region 决定），
        # 与聊天主机不同族，故同样显式传 host。
        flows["minimax_code"] = MiniMaxCodeOAuth(
            host=_minimax_code_endpoints(settings)[1],
            region=settings.minimax_code_region.strip().lower(),
            proxy=proxies.get("minimax_code"))
    if registry.get("kiro") is not None:
        flows["kiro"] = KiroOAuth(proxy=proxies.get("kiro"))
    qoder = registry.get("qoder")
    host = getattr(getattr(qoder, "client", None), "host", None)
    if host is not None:
        flows["qoder"] = QoderOAuth(detect_realm_from_domain(host),
                                    proxy=proxies.get("qoder"))
    officeace = registry.get("officeace")
    officeace_client = getattr(officeace, "client", None)
    officeace_login = getattr(officeace_client, "login", None)
    if officeace_login is not None:
        # officeAce 走 poll 轨道：授权回调由**云端**承接，服务端只轮询
        # `/v1/claw/auth/code`。登录流量（每次登录几十次短请求）与聊天流量
        # 的并发特征完全不同，故用独立连接池；但共用同一个出站代理设置。
        flows["officeace"] = OfficeAceOAuth(
            officeace_login, proxy=proxies.get("officeace"))
    codearts = registry.get("codearts")
    client = getattr(codearts, "client", None)
    login = getattr(client, "login", None)
    if login is not None:
        # 登录后补账号身份：token 响应不带用户名，不补则凭证昵称为空、
        # 统计明细的凭证列空白。复用 provider 的签名客户端，不另建连接池。
        flows["codearts"] = CodeArtsOAuth(login, identity_client=client,
                                          proxy=proxies.get("codearts"))
    return flows


def _load_users(*, settings: Settings, user_repo):
    """构造 DB 用户存储并完成引导。

    引导把 users.txt + ADMIN_USERNAMES 的职责交接给 SQLite（见
    auth/bootstrap.py）；文件缺失不再是致命错误——只要库里已有用户就能启动，
    这让「部署时忘了挂 users.txt」不再等于服务不可用。
    """
    from .auth.bootstrap import bootstrap_users
    from .auth.users import DbUserStore, UsersFileError, UsersFileStore

    store = DbUserStore(user_repo)
    file_store = None
    path = settings.users_file
    if Path(path).is_file():
        try:
            file_store = UsersFileStore(path)
            file_store.validate()
        except UsersFileError:
            # 文件存在但格式非法/无用户：当作「没有文件」，让库里的用户说了算；
            # 真正的死局（库也为空）由 bootstrap 第 3 步统一报错。
            file_store = None
    bootstrap_users(settings, user_repo, file_store=file_store,
                    log=lambda msg, *args: logger.info(msg, *args))
    store.validate()
    return store


def run() -> None:
    """本地启动入口：python -m src.main 或 coding2api 命令。"""
    import sys

    import uvicorn

    # 平台门禁放在最前：单实例锁依赖 flock（POSIX 专有）。放在 load_settings
    # 之前，是因为「平台不支持」比「APP_SECRET 没配」更根本——在 Windows 上
    # 应该先看到这一句，而不是被 .env 的必填校验挡住（见 issue #46）。
    # `SystemExit` 的文案直接进 stderr，不依赖 configure_logging。
    require_supported_platform()

    config = load_settings()
    # 应用日志（审计、上游错误等）在此之前无 handler 会被丢弃
    configure_logging(config.log_level)
    # 单实例保护必须在 build_app 之前：后者会建库、跑迁移、应用待恢复备份，
    # 这些写操作在第二个实例上重复执行就是双写（见 src/instance_lock.py）。
    try:
        instance_lock = hold_instance_lock(config.data_dir)
    except AlreadyRunning as error:
        # **退出码 0 而不是非零**：这是「已经有人在服务」，不是故障。
        # 三条启动路径的守护策略都是「非零退出才重拉」
        # （launchd KeepAlive.SuccessfulExit=false、systemd Restart=on-failure、
        #   compose restart），用非零退出会变回每 10s 一次的重启循环——
        # 实测 2026-09-19~10-17 刷了 2377 条 `[Errno 48]`，完整 traceback
        # 把真正的故障挤出视野。真崩溃仍然是非零退出，照样被拉起来。
        logger.error("%s", error)
        print(f"启动中止（这不是故障，已有实例在服务）：{error}", file=sys.stderr)
        return
    try:
        uvicorn.run(
            build_app(config), host=config.host, port=config.port,
            log_level=config.log_level.lower(),
            # 关掉 uvicorn 自带 access log：请求级留痕已由 RequestLogMiddleware
            # 覆盖（logfmt，带时间戳与 request_id，可与 usage_events 关联），而
            # uvicorn 的裸行无时间戳、含完整 query string，只是把同样的请求再写满
            # 另一个轮转文件。
            access_log=False,
            # 收到 SIGTERM 后先停止接受新连接，给在途请求（含长流）最多
            # GRACEFUL_SHUTDOWN_SECONDS 秒收尾，再强关。默认 None 是无限等，
            # 配合容器/launchd 的停机超时会变成「卡住直到被 SIGKILL」。
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            # **必须关**：uvicorn 自带的 proxy_headers=True 会把对端 ∈
            # forwarded_allow_ips（默认 127.0.0.1）请求的 `scope["client"]`
            # 改写成 `X-Forwarded-For` 尾条目——于是「采信不采信 XFF」就轮不到
            # 应用层的 `TRUST_PROXY` 判定了（nginx/frpc 回源、容器 healthcheck、
            # 本机 curl 全命中回环）。后果：`TRUST_PROXY=false` 部署下，能连进
            # 回环端口的调用方自带一个 XFF 头即可伪造来源 IP，绕过 api_keys 的
            # IP 白名单与登录限流桶。来源解析统一收归 `access.client_ip`：
            # `TRUST_PROXY` 决定一切，uvicorn 只做搬运。
            proxy_headers=False,
        )
    finally:
        instance_lock.release()


if __name__ == "__main__":  # pragma: no cover
    run()
