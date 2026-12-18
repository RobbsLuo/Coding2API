"""管理台凭证运维：CRUD / toggle / pin / probe / checkin / 成长中心 / 账号切换 / 批量。

探测失败原因翻译（describe_probe_failure）在此，因为只有这里返回探测结果。

批量端点（`POST /api/credentials/batch`）与单条端点共用同一组动作实现
（`probe_credential_once` / `checkin_credential_once`），避免「批量版」与
「单条版」两套逻辑各自漂移——比如探测失败的 reason 翻译只在单条版修好。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..audit.actions import (
    ACTION_CREDENTIAL_BATCH_CHECKIN,
    ACTION_CREDENTIAL_DELETE,
    ACTION_CREDENTIAL_EXPORT,
    ACTION_CREDENTIAL_IMPORT,
    ACTION_CREDENTIAL_LIMITS,
    ACTION_CREDENTIAL_LOGIN_SECRET,
    ACTION_CREDENTIAL_NICKNAME,
    ACTION_CREDENTIAL_PIN,
    ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS,
    ACTION_CREDENTIAL_REVIVE,
    ACTION_CREDENTIAL_SANITIZE,
    ACTION_CREDENTIAL_SWITCH_ACCOUNT,
    ACTION_CREDENTIAL_TAGS,
    ACTION_CREDENTIAL_TOGGLE,
    ACTION_CREDENTIAL_WEB_COOKIE,
    ACTION_CREDENTIAL_WEIGHT,
)
from ..auth.access import normalize_allowed_models
from ..auth.rbac import require_operator
from ..compat.openai.errors import error_payload
from ..compat.openai.request import InvalidRequest
from ..db.crypto import CredentialDecryptError
from ..db.repo import AuditRepository
from ..engine.limits import day_start
from ..nickname import normalize_nickname
from ..provider.base import CheckinResult, GrowthResult, GrowthStep, StepStatus
from ..provider.login_identity import (
    MANUAL_MERGE_PROVIDERS,
    login_identities_for,
)
from ..provider.probe_failure import relogin_reason
from ..provider.tos import tos_for
from ..request_context import credential_scope
from ..sorting import sort_rows
from ..tags import parse_tags
from ..webapp.i18n import localize, localize_for, resolve_language
from .deps import Services, csrf_protected, principal_from_request

logger = logging.getLogger(__name__)


def generic_provider_ids(registry: dict) -> list[str]:
    """registry 里支持「贴 Bearer key」的渠道（内置 `generic` + 额外实例）。

    判据是 provider 上有没有 `import_credential` 且它只认 `api_key`——这条
    路径只有通用上游走（其余渠道是 token/cookie/AK-SK 等专有形状）。这里
    用「是不是 GenericProvider」而不是名字前缀：前缀匹配会把内置渠道之外的
    巧合名字也算进来，而类型判断是确定的。

    为什么不直接返回 app 的渠道目录：registry 才是「本次真的接入了什么」的
    唯一事实来源（渠道目录是「配置声明了什么」，两者在装配失败/跳过时会分叉）。
    """
    from ..provider.generic.client import GenericProvider

    return [pid for pid, provider in registry.items()
            if isinstance(provider, GenericProvider)]


# 账号切换列表排序：API 键 → 取值函数（昵称缺失排最后）。
ACCOUNT_SORT_KEYS = {
    "nickname": lambda row: row["nickname"] or None,
    "account_id": lambda row: row["account_id"],
    "type": lambda row: row["type"],
}

# 批量端点支持的动作。刻意只收「已有单条端点」的动作：
# - `refresh`（token 预刷新）没有单条入口，且一次性 refresh_token 由后台任务
#   按 skew 窗口驱动，批量强刷会白耗票据；
# - `delete` 破坏性太强，需要单独的二次确认流，不走通用批量通道。
# `growth`（成长中心）也算：它和 checkin 一样是「对每条凭证跑一遍既有单条
# 逻辑」，不是新的聚合语义（不替操作员挑子动作），且会出网 → 受同一信号量约束。
BATCH_ACTIONS = frozenset({"probe", "toggle", "checkin", "revive", "growth"})

# 单次批量的上限：一次点「全部探测」最多打多少个上游。上限存在的原因是
# 探测/签到都会真的出网，没有上限时前端一个「全选」就能把整池凭证的请求
# 同时排进事件循环。
BATCH_MAX_IDS = 200

# 批量导入上限：每条都要解密去重 + 写库 + 入队探测，允许无上限等于允许一次
# 请求里塞几千次数据库写。100 条覆盖正常「换号」场景，又不会把事件循环占死。
BATCH_IMPORT_MAX_ITEMS = 100

# 网页 Cookie 的最大长度：正常一条 Qoder 会话 Cookie 几百字符，1 万已远超；
# 上限只为拦住误粘贴整段请求头/文件内容，不做格式校验（Cookie 结构随上游变）。
WEB_COOKIE_MAX_LENGTH = 10_000

# 账号密码的长度上限：只为拦住误粘贴（整段 JSON / 文件），不做格式校验——
# 手机号形态由上游登录接口裁决（见 provider/raccoon/login.py 的归一）。
LOGIN_PHONE_MAX_LENGTH = 32
LOGIN_PASSWORD_MAX_LENGTH = 128

# 调度权重范围：正数越优先、负数越靠后，0 = 默认。上限只为拦住误输入，
# 不参与归一化（同档内按数值稳定排序）。
WEIGHT_MIN = -1000
WEIGHT_MAX = 1000

# 批量的在途并发上限。后台任务用 Pacer 严格串行化上游请求，但那是跨任务
# 节流；批量端点由操作员手动触发，若完全串行则 50 个号要等几分钟才返回。
# 折中：限制同时在途的凭证数，既不打爆上游，也不至于让请求长时间挂住。
BATCH_CONCURRENCY = 4

# 批量动作 → 审计动作。探测是只读语义（与单条端点一致，不写审计）；
# toggle / revive 落一条汇总流水表达「一次操作、一个意图」；checkin 的汇总
# 用独立动作（COD-228）：以前复用 `credential.reset_checkin_attempts`，审计页
# 把「批量签到了 50 个号」显示成「重置签到尝试计数」，还给没有重置钩子的
# 渠道（codebuddy / TRAE）凭空造出重置语义。真正执行重置的渠道仍由
# `checkin_credential_once` 逐条写该动作（COD-190 / COD-204）。
# 白名单与实现写入的 action 必须一致，否则批量路径的动作会被静默丢掉留痕。
# 写入本身有兜底：审计落库失败只记 warning，不让整批操作返回 500
# （逐条结果比留痕更重要，且变更此时已提交生效）。
BATCH_AUDIT_ACTIONS = {
    "toggle": ACTION_CREDENTIAL_TOGGLE,
    "revive": ACTION_CREDENTIAL_REVIVE,
    "checkin": ACTION_CREDENTIAL_BATCH_CHECKIN,
}


def _optional_limit(payload: dict, key: str, *, integer: bool = False):
    """限额字段解析：缺省 / null / ≤0 一律当「关闭」，非数值报 400。"""
    if payload.get(key) is None:
        return None
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(f"{key} must be a number")
    if not math.isfinite(value):
        raise InvalidRequest(f"{key} must be finite")
    number = int(value) if integer else float(value)
    return number if number > 0 else None


def _per_model_limits(payload: dict) -> dict[str, int]:
    """按模型 token 上限：{模型名: 上限}；空值 / ≤0 的项直接丢弃。"""
    raw = payload.get("per_model_tokens")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise InvalidRequest("per_model_tokens must be an object")
    out: dict[str, int] = {}
    for model, cap in raw.items():
        name = str(model).strip()
        if not name:
            continue
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) \
                or not math.isfinite(cap):
            raise InvalidRequest(f"per_model_tokens[{name}] must be a number")
        cap_int = int(cap)
        if cap_int > 0:
            out[name] = cap_int
    return out


def _limits_detail(limits: dict) -> str:
    """限额审计明细：一行可读短句（空配置=清除）。"""
    parts: list[str] = []
    if limits["keep_credits"]:
        parts.append(f"保留积分 {limits['keep_credits']:g}")
    if limits["daily_tokens"]:
        parts.append(f"每日 token {limits['daily_tokens']}")
    if limits["daily_credits"]:
        parts.append(f"每日积分 {limits['daily_credits']:g}")
    if limits["per_model_tokens"]:
        models = ", ".join(f"{m}:{c}" for m, c in sorted(limits["per_model_tokens"].items()))
        parts.append(f"按模型 {models}")
    return "；".join(parts) or "清除限额"


def _expected_version(payload: dict) -> int | None:
    """读取乐观并发版本号 `expected_updated_at`（不传 = 旧行为，见端点注释）。"""
    raw = payload.get("expected_updated_at")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise InvalidRequest("expected_updated_at must be a non-negative integer")
    return raw


def describe_probe_failure(error: Exception) -> str:
    """把探测异常翻译成用户能据以行动的原因。

    不能直接暴露 Python 类名（如 UpstreamProtocolViolation）——那是实现细节，
    用户看到它既判断不出问题，也不知道下一步该做什么。

    按**基类**分派：所有渠道的 `UpstreamHTTPError` 都继承
    `provider.base.UpstreamHTTPError`，`UpstreamProtocolViolation` 也已收归
    `provider.base`，故这里无需逐渠道 import——新增渠道自动被覆盖，不会像
    早先那样只因漏 import 某家就退化成 `unknown_error`。
    """
    from ..provider.base import UpstreamHTTPError, UpstreamProtocolViolation

    if isinstance(error, UpstreamHTTPError):
        status = getattr(error, "status", 0)
        if status in (401, 403):
            return "credential_rejected"      # 凭证失效，需要重新登录
        if status == 429:
            return "rate_limited"             # 上游限流，稍后再试
        if status >= 500:
            return "upstream_unavailable"     # 上游故障，与凭证无关
        return "upstream_rejected"            # 上游拒绝该请求
    if isinstance(error, UpstreamProtocolViolation):
        return "upstream_response_invalid"    # 响应结构不符，可能是上游改版
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        # 连接阶段失败：DNS 解析失败 / 连不上域名 / 连接被拒 / 建连超时。
        # 注意 `ConnectTimeout` 是 `TimeoutException` 而非 `ConnectError`
        # 子类，故两类都要在这里列出。这是「网络不可达」，与「连上了但
        # 读超时」的用户动作不同
        return "network_unreachable"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "upstream_timeout"             # 已连上但响应超时
    if isinstance(error, (httpx.TransportError, OSError)):
        return "network_unreachable"          # 其余传输层失败（读中断 / TLS 中止）
    return "unknown_error"


async def probe_credential_once(credentials, provider, data, credential_id: str) -> dict:
    """探测一条凭证并把结果写回额度 / 健康度，返回对外响应体。

    单条与批量端点共用这一份实现：探测失败是**正常结果**而不是异常——
    降级为 `{"probed": False, "reason": ...}`，调用方（单条端点）照旧回 200。
    两处各写一份时，`describe_probe_failure` 的修正只落在一处，另一处继续
    把 Python 类名当 reason 吐给用户。
    """
    try:
        with credential_scope(credential_id):
            quota = await provider.probe_quota(data)
    except Exception as error:  # noqa: BLE001 - 探测失败 → unknown，不当作 0
        # DEAD（401）已经是确定性结论：和聊天路径一样硬禁用，管理台直接显示
        #「重新粘贴 Cookie」，而不是停留在「未探测到额度」继续被调度。
        login_reason = relogin_reason(
            credentials.provider_of(credential_id) or "", error, provider)
        if login_reason:
            credentials.mark_relogin_required(credential_id, login_reason)
        else:
            credentials.mark_probe_failed(credential_id)
        reason = describe_probe_failure(error)
        logger.info("额度探测失败 %s: %s", credential_id, reason)
        # detail 只在**服务端日志**里带上游原文（可能是 2048 字的响应体摘要）；
        # 对外只回受控 reason，避免上游回显请求头/正文时泄露凭证片段。
        logger.info("额度探测失败详情 %s: %s", credential_id, str(error)[:200])
        return {"probed": False, "reason": reason}
    credentials.save_quota(credential_id, quota)
    return {"probed": True, "remaining": quota.remaining, "total": quota.total,
            "cycle_end": quota.cycle_end}


async def checkin_credential_once(credentials, provider, data, credential_id: str,
                                  schedule_probe, checkin_events,
                                  language: str = "zh",
                                  audit: AuditRepository | None = None,
                                  actor: str = "") -> dict:
    """签到一条凭证，返回对外响应体（单条与批量共用）。

    **上游失败是正常结果，不是异常**：账号被禁用 / 登录过期 / 限流都是上游
    对这条凭证的真实答复，直接抛出去会变成 ASGI 500 + 一整屏 traceback
    （实测 2026-10-26 14:47 管理台点「签到」回 500，前端只弹「签到失败」，
    看不出是账号被禁用）。这里把异常收成 `ok=False` + 可读 message：
    前端本来就按 `ok` / `message` 渲染（见 `CredentialsPage` 的 checkin 分支），
    批量端点也不必再单独兜一次。

    `checkin_events` 是签到审计日志仓储：成功/失败/已签都落一行（trigger=manual），
    逐次结果落库后，管理台「签到记录」才能回答「这个号上次签到是什么时候、
    领了多少、上游回了什么」。

    `language` 决定**对外 message** 的语言（COD-43）：响应体是正常结果、不走全局
    错误处理器，故本地化必须在这里做，单条与批量端点才口径一致。审计落库的
    message 仍存中文原文——审计日志不随界面语言变。

    `audit` / `actor` 给定时写一条 `credential.reset_checkin_attempts` 审计：
    detail 带被重置计数的前后值，事后可判断某个 worker 的计数是否根本没被
    清到（COD-190 跨进程问题只能靠留痕观测）。单条与批量端点都传（COD-204），
    批量因此每个成功重置的凭证各留一条，target 区分是哪条凭证。
    """
    # 重置作用域（COD-190/205）：签到计数是进程内 dict，多进程 / sidecar 部署下
    # 这里只清到本进程那一份，前端必须在成功提示里说明。**只在真调了重置钩子时
    # 才下发**——没有 `reset_checkin_attempts` 的渠道（codebuddy / TRAE）什么都
    # 没重置，下发 process_local 会让前端弹出「仅本进程生效」的假提示。
    reset_scope: str | None = None
    # COD-202：审计留痕挪到 provider.checkin 之后并单独兜住，重置的前后值先存在
    # 这里（`None` = 没调钩子 → 不写这条审计）。
    reset_before = None

    def record_reset_audit() -> None:
        """写「重置签到尝试计数」审计；单独兜住，绝不改写签到结果。

        COD-226：上游失败分支也要写——「计数已清空、上游签到失败」正是最需要
        核对留痕的场景，不能因为 checkin 抛异常就整条丢掉。
        """
        if reset_before is None or audit is None:
            return
        try:
            logger.info("重置签到计数 %s：%s（%s）", credential_id, reset_before, reset_scope)
            audit.record(
                actor=actor, action=ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS,
                target=credential_id,
                detail=f"重置签到尝试计数（{reset_scope}）："
                       f"attempts {reset_before[0]} → (\"\", 0)，"
                       f"login_rejected {reset_before[1] or '无'} → 无")
        except Exception as error:  # noqa: BLE001 - 留痕失败不该毁掉签到结果
            logger.warning("重置签到计数审计写入失败 %s: %s", credential_id, error)

    try:
        # 人工签到是显式意图：先清掉 provider 的当日自动尝试计数（如小浣熊侧车
        # 的每日试领上限），否则「自动试满 + 手动再点」会一直回「次数已用完」。
        # 可选钩子，按 `getattr` 约定跳过未实现的渠道（同 tasks/checkin 的 checkin_scope）。
        reset_attempts = getattr(provider, "reset_checkin_attempts", None)
        if callable(reset_attempts):
            reset_before = reset_attempts(data)
            # 调了钩子才确定作用域：声明了 `checkin_reset_scope` 的渠道按其枚举，
            # 未声明的仍按进程内存语义默认 process_local（钩子都是清进程内状态）。
            reset_scope = getattr(provider, "checkin_reset_scope", None) or "process_local"
        with credential_scope(credential_id):
            result = await provider.checkin(data)
    except Exception as error:  # noqa: BLE001 - 上游失败 → 失败结果，非 500
        reason = describe_probe_failure(error)
        logger.info("签到失败 %s: %s", credential_id, reason)
        # detail 只进服务端日志：上游原文可能回显凭证片段
        logger.info("签到失败详情 %s: %s", credential_id, str(error)[:200])
        checkin_events.record(
            credential_id=credential_id,
            result=CheckinResult(ok=False, message=f"签到失败：{reason}"),
            trigger="manual")
        # COD-226：上游失败前计数已被清空，这条留痕不能丢（README 口径）。
        record_reset_audit()
        return {"ok": False, "credit": None, "code": None,
                "message": localize(f"签到失败：{reason}", "checkin_failed", language),
                "already_checked_in": False, "manual_required": False, "status": None,
                # 响应结构稳定：失败分支同样带 scope。重置钩子已调用时就是
                # 本次真实作用域（process_local），未调钩子才是 None（#299）。
                "scope": reset_scope}
    # 审计留痕放到签到结果确定之后，并单独兜住（COD-202）：审计库抖动只该损失
    # 留痕，不能把「计数已清空、上游签到其实没发起」改判成「签到失败」——口径
    # 同批量端点（审计落库失败不吞掉操作结果，只 warning）。
    record_reset_audit()
    if result.ok:
        # 签到成功就会改变额度（领到积分 / 确认今日已发）：立刻重探测一次，
        # 套餐明细与额度合计不必等下一轮周期探测。`already_checked_in` 也照样
        # 重探——它同样意味着「上游那边有积分了」。
        schedule_probe(credential_id)
    checkin_events.record(credential_id=credential_id, result=result, trigger="manual")
    # 成功/已签分支的错误码必须与失败分支区分（COD-43）：两者共用
    # `checkin_failed` 时，词典里没有的新成功文案会落到 "check-in failed"，
    # 把成功报成失败。
    code = "checkin_succeeded" if result.ok else "checkin_failed"
    # already_checked_in 必须透传：前端靠它区分「刚签到」与「今天已签过」
    return {"ok": result.ok, "credit": result.credit, "code": result.code,
            "message": localize(result.message, code, language),
            "already_checked_in": result.already_checked_in,
            # 需网页端手动领取（非失败）：前端据此显示提示而非「签到未成功」，
            # 与审计日志 checkin_events.manual_required 同源（#298）。
            "manual_required": result.manual_required,
            # 重置作用域枚举：`process_local` = 本次真调了重置钩子且只清本进程；
            # 未调钩子为 None，前端据此不弹「仅对当前进程生效」提示。
            "scope": reset_scope,
            # 渠道可选的活动状态（连续天数/今日积分）；无此能力的渠道为 None
            "status": result.status}


async def growth_credential_once(credentials, provider, data, credential_id: str, *,
                                 allow_irreversible: bool, growth_events) -> dict:
    """跑一轮成长中心，返回对外响应体（单条与批量共用）。

    `allow_irreversible` 由调用方给：单条端点跟随配置开关，批量端点默认 False
    （多号一键领不能顺手把盲盒/兑换一起开掉），只有请求显式开启才执行。
    结果照旧落 growth_events（trigger=manual），批量与单条同口径。
    """
    result = await provider.growth(data, allow_irreversible=allow_irreversible)
    credentials.save_growth_result(credential_id, result.report)
    growth_events.record(credential_id=credential_id, result=result, trigger="manual")
    return {"ok": result.ok, "report": result.report, "credit": result.credit,
            "energy": result.energy, "streak_days": result.streak_days,
            "session_dead": result.session_dead,
            "steps": [{"name": step.name, "status": step.status, "detail": step.detail,
                       "credit": step.credit} for step in result.steps]}


def _growth_nothing_changed(steps: list[dict]) -> bool:
    """整轮一件没成（只剩 skipped/idle）→ 这批没改动任何额度。

    两种原因都落到这里：不可逆闸门关掉了全部子动作，或当天本来就没有可领的
    东西（名额用完 / 任务奖已领）。故只声明「未改动」，不断言是被闸门挡的。
    """
    return bool(steps) and all(step["status"] in ("skipped", "idle") for step in steps)


def _zen_slot_target(credentials) -> str | None:
    """挑出 zen 的单槽目标行：**最早创建**的那条（没有则 None）。

    zen 是单槽渠道，正常只有一行；一旦历史遗留/并发导入留下多行，原来的
    `candidates(["zen"])[0]` 取的是裸 `SELECT` 的第一行——顺序不确定，且
    多余旧行无人清理。这里按 `created_at`（并列再按 id）确定性取最早一条，
    与 `find_login_credential` 的「统计归属挂在最早 id」口径一致。
    """
    rows = sorted((row for row in credentials.list_all()
                   if row["provider"] == "zen"),
                  key=lambda row: (row["created_at"], row["id"]))
    if not rows:
        return None
    if len(rows) > 1:
        # 多行 zen 是异常状态（单槽渠道本该只有一条）：不擅自删数据，但必须
        # 留痕，否则「合并到了哪条、剩下几条僵尸行」事后完全无法追溯。
        logger.warning("检测到 zen 渠道有 %d 条凭证（单槽渠道应为 1 条），"
                       "合并到最早的一条 %s：%s",
                       len(rows), rows[0]["id"], [row["id"] for row in rows[1:]])
    return rows[0]["id"]


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    credentials = services.credentials
    registry = services.registry
    schedule_probe = services.schedule_probe
    # ToS 归类要按「本 app 装配的通用实例」判 green（见 provider/tos.py）：
    # 动态渠道属 app 作用域，不读进程级登记表。
    catalog = services.provider_catalog

    def provider_for(credential_id: str, capability: str | None = None,
                     error: str | None = None):
        """取凭证对应的上游 provider 与其凭证数据；缺失/不支持即 400。

        集中了 7 个 handler 共用的三行前导（provider_of → registry.get →
        credential_data）。以前逐份复写，漏掉任一判空就会把 None 传进上游
        调用，报错从「凭证不存在」退化成难以理解的 AttributeError。

        `capability` 为 None 时文案是 "credential not found"（探测端点），
        否则是 "credential does not support {capability}"；`error` 可覆盖后者，
        用于两处对外文案与能力名不一致的端点（"checkin status" / "growth center"
        / "activity report" / "account switching"）。这些串是既有对外契约。
        """
        provider = registry.get(credentials.provider_of(credential_id) or "")
        data = credentials.credential_data(credential_id)
        # 能力检查用 getattr(...) is None 而非 hasattr：CodeBuddy 国际站以
        # 类属性 `growth = None` 显式声明「不支持」，hasattr 会放它过去。
        if provider is None or data is None or (
                capability is not None and getattr(provider, capability, None) is None):
            raise InvalidRequest(
                error or ("credential not found" if capability is None
                          else f"credential does not support {capability}"))
        return provider, data

    @router.get("/api/credentials")
    async def list_credentials(sort: str | None = None, order: str | None = None,
                               principal=Depends(principal_from_request)):
        window = services.settings.quota_expiry_window_seconds
        secondary = services.settings.quota_expiry_secondary_window_seconds
        rows = credentials.list_all(
                    expiring_window=window, expiring_secondary_window=secondary,
                    sort=sort, order=order,
                    # 昵称来自共享池（常含邮箱/手机）：仅 admin/operator 可见
                    include_nickname=principal.is_operator)
        # 限额配置按凭证附带（缺行 = null = 不受限）：管理台据此显示护栏与
        # 编辑入口；吊销/未配置的渠道不额外占字段。
        limits_map = services.limits.map()
        # 今日签到：组头要「一眼确认签没签成功」，故按凭证附带本地审计日志里
        # **今天（北京时间）最近一条**结果。不发上游请求——30s 轮询不该为几十个
        # 号各打一次签到场，也不看 HTTP 200，只看落库的结论（与「签到记录」
        # 抽屉同一份数据）。今日无记录 = 缺席（任务未轮到 / 暂停 / 渠道不支持），
        # 不是失败。
        checkin_today = services.checkin_events.latest_since(
            day_start(int(time.time())))
        for row in rows:
            record = limits_map.get(row["id"])
            row["limits"] = record.as_dict() if record is not None else None
            row["checkin_today"] = checkin_today.get(row["id"])
        return {"credentials": rows,
                "expiry_window_seconds": window,
                "expiry_secondary_window_seconds": secondary,
                # 到期预警阈值：前端进度条与 <1h 红字同源，避免两处各写一个数
                "token_expiry_warning_seconds":
                    services.settings.token_expiry_warning_seconds,
                "viewer": principal.username,
                "is_admin": principal.is_admin,
                # 凭证写门槛（admin 或 operator）：前端据此决定是否显示
                # 导入/启停/删除等写操作，与后端 require_operator 同一口径。
                "is_operator": principal.is_operator,
                # 渠道 ToS 风险登记（green/gray/red + 理由）：导入对话框在管理员
                # 选渠道时直接展示，避免「加完号才发现是灰区」。只做提示与审计，
                # 不参与调度、不阻断导入（红线渠道本就没接）。
                "tos_risks": {pid: tos_for(pid, catalog).as_dict() for pid in registry},
                # 支持手工粘贴 Bearer key 的渠道（内置 `generic` + `GENERIC_CHANNELS`
                # 的额外实例）。名字随部署变化，前端无法穷举，故由后端下发；
                # 未配通用上游时是空列表。
                "generic_providers": generic_provider_ids(registry)}

    def prepare_import(item: dict) -> tuple[str, dict, list[str]]:
        """校验一条导入项 → (渠道, 标准化后的凭证, 标签)。

        单条与批量导入共用：映射失败（渠道不认识模型/字段）、标签非法都在这里
        收敛成 400 文案，批量端点只需带上下标即可。
        """
        provider_id = str(item.get("provider") or "")
        if provider_id not in registry:
            raise InvalidRequest(f"unknown provider {provider_id!r}")
        credential_data = registry[provider_id].import_credential(
            item.get("credential") or {})
        raw_nickname = item.get("nickname")
        try:
            # 导入时可选带标签（列表页「添加」对话框不填即为空）
            tags = parse_tags(item.get("tags"))
            # 备注名称与修改端点共用同一份校验（长度 / 控制字符 / 字符串类型）；
            # 省略或 null 视为空串，其余非字符串一律 400
            nickname = normalize_nickname(
                "" if raw_nickname is None else raw_nickname)
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        return provider_id, credential_data, tags, nickname

    async def register_import(provider_id: str, credential_data: dict, tags: list[str],
                              nickname: str, principal) -> dict:
        """落库 + 审计 + 探测入队；返回凭证 id、ToS 风险与是否就地合并。

        `MANUAL_MERGE_PROVIDERS`（灵犀 / 小浣熊）没有 OAuth 轨道，手工导入就是
        它们的「重新登录」：`uid` 相同的凭据必须更新既有行而不是新增。否则同
        一个账号重登一次就多一条重复凭证，旧行的会话已被新登录顶掉、只能等
        下一次 401 才被硬禁用；小浣熊还会把同一账号当两个号并发（额度/积分
        双份统计，且绕过节流器按账号算的并发上限）。

        `async` 是因为 zen 单槽合并要持凭证级 `edit_lock`（与账号登录
        `credential_login.save_login_credential` 同口径）。
        """
        merged = False
        credential_id = ""
        if provider_id in MANUAL_MERGE_PROVIDERS:
            target = login_identities_for(provider_id, credential_data)
            existing = credentials.find_login_credential(
                provider_id,
                lambda data: login_identities_for(provider_id, data),
                target) if target else None
            if existing is not None:
                # 重新导入 token 时，部分渠道（小浣熊）需要继承已存的手机号/
                # 密码：导入框只让贴新 token，整份覆盖会把按需登录凭据清空。
                preserve = getattr(registry[provider_id], "preserve_on_import", None)
                merged_data = (
                    preserve(credentials.credential_data(existing), credential_data)
                    if preserve is not None else credential_data)
                merged = credentials.merge_login_credential(
                    existing, merged_data, nickname)
                if merged:
                    credential_id = existing
        if not merged and provider_id == "zen" and credential_data.get("api_key"):
            # zen 是单槽渠道（一条虚拟凭证代表整条上游）：带 Key 导入不是
            # 「再加一条号」，而是把这条虚拟凭证从匿名档换成付费档。否则会
            # 并存两条，调度先选匿名行 → 撞 429 → 冷却 → 才轮到 Key 行，
            # 每次换档都白丢一次请求。
            target_id = _zen_slot_target(credentials)
            if target_id is not None:
                # 与账号登录同口径：「读 → 合并 → revive」整段持凭证级编辑锁，
                # 否则预刷新/账号切换的整份覆写会与本次合互相覆盖。
                async with credentials.edit_lock(target_id):
                    merged = credentials.merge_login_credential(
                        target_id, credential_data, nickname)
                    if merged:
                        credential_id = target_id
                        # 换认证方式后旧的 429/额度判定不再适用（新 Key 是另一份
                        # 配额）：不清掉会出现「刚导入 Key 却还在冷却」，被当成没生效。
                        credentials.revive(credential_id, force=True)
        if not merged:
            credential_id = credentials.add(provider=provider_id,
                                            credential_data=credential_data,
                                            nickname=nickname,
                                            added_by=principal.username, tags=tags)
        logger.info("管理员 %s %s凭证 %s（上游 %s）", principal.username,
                    "更新" if merged else "新增", credential_id, provider_id)
        risk = tos_for(provider_id, catalog)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_IMPORT,
                              target=credential_id,
                              detail=f"上游 {provider_id}；合规={risk.level}（{risk.reason}）")
        if risk.level != "green":
            # 灰区不是每次都能被管理员看到（列表页「添加」可能走批量脚本），
            # 日志留一条，事后能回答「这号当时知不知道是灰区」
            logger.warning("导入 %s 凭证 %s：ToS 评级 %s —— %s",
                           provider_id, credential_id, risk.level, risk.reason)
        schedule_probe(credential_id)
        # 灵犀：同一浏览器登录新账号会顶掉旧会话。新号导入后顺手复探其它
        # 灵犀凭证——只有探测确认 401 才硬禁用，不用「新登录＝旧号必死」
        # 的猜测误伤同时有效的多账号（例如各自独立浏览器配置导出的 Cookie）。
        if provider_id == "lingxi":
            for candidate in credentials.candidates(providers=["lingxi"]):
                if (candidate.credential_id != credential_id
                        and candidate.enabled and not candidate.disabled):
                    schedule_probe(candidate.credential_id)
        return {"id": credential_id, "tos": risk.as_dict(), "merged": merged}

    @router.post("/api/credentials")
    async def import_credential(payload: dict,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        provider_id, credential_data, tags, nickname = prepare_import(payload)
        return await register_import(provider_id, credential_data, tags,
                                     nickname, principal)

    @router.post("/api/credentials/batch-import")
    async def batch_import_credentials(payload: dict,
                                       _csrf: None = Depends(csrf_protected),
                                       principal=Depends(principal_from_request)):
        """批量导入：逐条校验，坏条目只进 failed、不连累其他条目。

        去重口径 = 同渠道且解密后内容完全一致（批内重复 + 与库里已有凭证
        重复都跳过）。返回带下标的 created/skipped/failed，前端据此原样
        保留失败行供重试。
        """
        require_operator(principal)
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise InvalidRequest("items must be a non-empty array")
        if len(items) > BATCH_IMPORT_MAX_ITEMS:
            raise InvalidRequest(f"一次最多导入 {BATCH_IMPORT_MAX_ITEMS} 条")
        created: list[dict] = []
        skipped: list[dict] = []
        failed: list[dict] = []
        seen: set[str] = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                failed.append({"index": index, "reason": "entry must be an object"})
                continue
            try:
                provider_id, credential_data, tags, nickname = prepare_import(item)
            except InvalidRequest as error:
                failed.append({"index": index, "reason": str(error)})
                continue
            fingerprint = (
                f"{provider_id}:"
                + json.dumps(credential_data, sort_keys=True, ensure_ascii=False)
            )
            if fingerprint in seen or credentials.has_same_credential(
                    provider_id, credential_data):
                skipped.append({"index": index, "reason": "duplicate"})
                continue
            seen.add(fingerprint)
            row = await register_import(provider_id, credential_data, tags,
                                        nickname, principal)
            created.append({"index": index, **row})
        logger.info("管理员 %s 批量导入：成功 %d，跳过 %d，失败 %d",
                    principal.username, len(created), len(skipped), len(failed))
        return {"created": created, "skipped": skipped, "failed": failed}

    @router.post("/api/credentials/{credential_id}/toggle")
    async def toggle_credential(credential_id: str, payload: dict,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        # 类型必须严格是布尔：`bool("false") is True`，收到字符串会把「停用」
        # 静默执行成「启用」（写操作语义反转），管理员看不到任何报错。
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise InvalidRequest("enabled must be a boolean")
        if not credentials.set_enabled(credential_id, enabled):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 开关凭证 %s -> %s", principal.username, credential_id,
                    enabled)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_TOGGLE,
                              target=credential_id,
                              detail=f"enabled={enabled}")
        return {"ok": True}

    @router.post("/api/credentials/{credential_id}/revive")
    async def revive_credential(credential_id: str, payload: dict | None = None,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        """解除硬禁用，让重新登录后的凭证回到池子。

        `force=True`（可选请求体字段）才连带清除**上游点名恢复时刻**的冷却
        （限流 / 余额 / 权益 / 风控）：默认保留，否则刚解除禁用就会立刻再撞一次
        上游同一个 429。默认清除只影响本地冷却（见 `repo.revive`）。
        """
        require_operator(principal)
        force = bool((payload or {}).get("force"))
        if not credentials.revive(credential_id, force=force):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 恢复了凭证 %s（force=%s）",
                    principal.username, credential_id, force)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_REVIVE,
                              target=credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/limits")
    async def set_credential_limits(credential_id: str, payload: dict, request: Request,
                                    _csrf: None = Depends(csrf_protected),
                                    principal=Depends(principal_from_request)):
        """设置/清除一条凭证的限额护栏 + 账号级模型白/黑名单（整体替换）。

        四个护栏全关时（提交空配置 / 全 0）删除配置行，凭证回到「不受限」；
        `allowed_models` / `blocked_models` 同一整表替换语义（与
        `api_keys.allowed_models` 同一 fnmatch glob 语法，`''` = 不限制）。
        **这两个字段缺省时不动它**——只看限额的老调用方不该把别人设的白/黑名单
        静默清掉；要清必须显式传空串。两者取**交集**、黑名单优先：一个号被某
        模型封了（11102 负缓存 / 6004 模型限流）时只摘掉那一个模型。

        **乐观并发**（P2-19）：请求可带 `expected_updated_at`（列表接口每行的
        `updated_at`）。与库里不一致 = 别人先保存了，回 409 + 当前快照
        （`current`），前端提示「已被他人修改」并刷新。不带该字段 = 保持
        「最后写入者赢」的旧行为——这是给既有脚本/调用方的**兼容口子**，
        管理台前端必须带，否则冲突检测形同虚设。

        写入后 `limit_guard.invalidate()` 让新值立即参与选号，不等快照 TTL。
        """
        require_operator(principal)
        if credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        expected = _expected_version(payload)
        # 白/黑名单缺省 = 不动这一列（只看限额的老调用方不该清掉它们）；
        # 显式传（含空串 = 清空）才写。
        allowed_models: str | None = None
        if "allowed_models" in payload:
            try:
                allowed_models = normalize_allowed_models(payload.get("allowed_models"))
            except ValueError as error:
                raise InvalidRequest(str(error)) from error
        blocked_models: str | None = None
        if "blocked_models" in payload:
            try:
                blocked_models = normalize_allowed_models(payload.get("blocked_models"))
            except ValueError as error:
                raise InvalidRequest(str(error)) from error
        limits = {
            "keep_credits": _optional_limit(payload, "keep_credits"),
            "daily_tokens": _optional_limit(payload, "daily_tokens", integer=True),
            "daily_credits": _optional_limit(payload, "daily_credits"),
            "per_model_tokens": _per_model_limits(payload),
        }
        # 先做版本比对写入（模型白/黑名单与凭证行同一条 UPDATE，天然原子）；
        # 冲突时一行都不改，直接把当前快照回给客户端。
        version = credentials.apply_credential_edit(
            credential_id, allowed_models=allowed_models,
            blocked_models=blocked_models, expected_updated_at=expected)
        if version is None:
            record = services.limits.get(credential_id)
            current = credentials.edit_snapshot(credential_id)
            # 409 也是对外提示，同样得随 Accept-Language 切换（COD-43）。
            content = error_payload(
                localize_for(request.headers, "凭证已被他人修改，请刷新后重试",
                             "credential_conflict"),
                "credential_conflict", 409)
            content["current"] = {
                "id": credential_id,
                "updated_at": current.get("updated_at", 0),
                "allowed_models": current.get("allowed_models", ""),
                "blocked_models": current.get("blocked_models", ""),
                "limits": record.as_dict() if record is not None else None,
            }
            return JSONResponse(status_code=409, content=content)
        services.limits.set(credential_id, updated_by=principal.username, **limits)
        services.limit_guard.invalidate()
        detail = _limits_detail(limits)
        if allowed_models is not None:
            detail = (f"{detail}；模型白名单 {allowed_models}" if allowed_models
                      else f"{detail}；清除模型白名单")
        if blocked_models is not None:
            detail = (f"{detail}；模型黑名单 {blocked_models}" if blocked_models
                      else f"{detail}；清除模型黑名单")
        logger.info("管理员 %s 设置凭证 %s 限额: %s", principal.username, credential_id,
                    detail)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_LIMITS,
                              target=credential_id, detail=detail)
        record = services.limits.get(credential_id)
        snapshot = credentials.edit_snapshot(credential_id)
        return {"limits": record.as_dict() if record is not None else None,
                "allowed_models": snapshot.get("allowed_models", ""),
                "blocked_models": snapshot.get("blocked_models", ""),
                "updated_at": version}

    @router.put("/api/credentials/{credential_id}/weight")
    async def set_credential_weight(credential_id: str, payload: dict,
                                    _csrf: None = Depends(csrf_protected),
                                    principal=Depends(principal_from_request)):
        """设置调度权重（`null` = 恢复默认）。

        只影响选号顺序，不改变可调度性：同一健康分档内权重高者优先，档外
        次序不变（exhausted / unknown 仍垫底）。改完立即生效——选号每轮都从
        库里读候选，没有需要失效的缓存。
        """
        require_operator(principal)
        weight = payload.get("weight")
        if weight is not None:
            if isinstance(weight, bool) or not isinstance(weight, int):
                raise InvalidRequest("weight must be an integer or null")
            if not WEIGHT_MIN <= weight <= WEIGHT_MAX:
                raise InvalidRequest(
                    f"weight must be within [{WEIGHT_MIN}, {WEIGHT_MAX}]")
        if not credentials.set_routing_weight(credential_id, weight):
            raise InvalidRequest("credential not found")
        label = "（默认）" if weight is None else str(weight)
        logger.info("管理员 %s 设置凭证 %s 调度权重: %s",
                    principal.username, credential_id, label)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_WEIGHT,
                              target=credential_id, detail=label)
        return {"routing_weight": weight}

    @router.put("/api/credentials/{credential_id}/tags")
    async def set_credential_tags(credential_id: str, payload: dict,
                                  _csrf: None = Depends(csrf_protected),
                                  principal=Depends(principal_from_request)):
        """整体替换一条凭证的标签（空列表 = 清空）。

        标签只影响列表展示与筛选，不参与调度/鉴权，因此不触发任何缓存失效
        （与限额护栏不同：那个要 `limit_guard.invalidate()`）。
        """
        require_operator(principal)
        try:
            tags = parse_tags(payload.get("tags"))
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        if not credentials.set_tags(credential_id, tags):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 设置凭证 %s 标签: %s", principal.username, credential_id,
                    ",".join(tags) or "（清空）")
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_TAGS,
                              target=credential_id, detail=",".join(tags) or "（清空）")
        return {"tags": tags}

    @router.put("/api/credentials/{credential_id}/nickname")
    async def set_credential_nickname(credential_id: str, payload: dict,
                                      _csrf: None = Depends(csrf_protected),
                                      principal=Depends(principal_from_request)):
        """修改一条凭证的备注名称（空串 = 清空）。

        备注名称只用于列表展示与搜索，不参与调度/鉴权、不涉及凭证密文，因此
        不触发任何缓存失效；也**不推进 `updated_at` 编辑版本号**，避免打断
        正在打开的编辑页（与 tags / weight 不同，见 `repo.set_nickname`）。
        """
        require_operator(principal)
        try:
            nickname = normalize_nickname(payload.get("nickname"))
        except ValueError as error:
            raise InvalidRequest(str(error)) from error
        if not credentials.set_nickname(credential_id, nickname):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 设置凭证 %s 备注名称: %s", principal.username, credential_id,
                    nickname or "（清空）")
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_NICKNAME,
                              target=credential_id, detail=nickname or "（清空）")
        return {"nickname": nickname}

    @router.put("/api/credentials/{credential_id}/web-cookie")
    async def set_web_cookie(credential_id: str, payload: dict,
                             _csrf: None = Depends(csrf_protected),
                             principal=Depends(principal_from_request)):
        """写入/清除网页 Cookie（逐包/逐笔到期数据源）。

        Qoder：device token 打不通网页额度接口；CodeArts：AK/SK 签名打不通
        控制台 portal。只有网页登录会话能拿到「哪笔积分什么时候过期」。
        Cookie 属于凭证数据（加密落库），不进返回体、不进审计 detail。空串 =
        清除，额度探测回退到汇总接口口径。
        """
        require_operator(principal)
        cookie = payload.get("cookie")
        if not isinstance(cookie, str):
            raise InvalidRequest("cookie must be a string")
        cookie = cookie.strip()
        if len(cookie) > WEB_COOKIE_MAX_LENGTH:
            raise InvalidRequest(
                f"cookie too long (max {WEB_COOKIE_MAX_LENGTH} characters)")
        # 与 RefreshTask / 签到自动登录的「读 → await → 整份覆写」互斥：
        # `save_credential_data` 是整份覆盖，不加锁时后写者会用旧快照把
        # 刚轮换的 token（或刚设置的 cookie）回滚掉；一次性 refresh_token
        # 场景下还会让凭证直接失效。锁内重读 data，别用锁外那份。
        async with credentials.edit_lock(credential_id):
            provider, data = provider_for(
                credential_id, "set_web_cookie",
                error="credential does not support web cookie")
            credentials.save_credential_data(
                credential_id, provider.set_web_cookie(data, cookie))
            # 新 Cookie 的有效性以下一轮探测为准：先清掉旧状态，避免「刚粘贴仍显示
            # 已失效」；清除 Cookie 时同样回到无状态。
            credentials.set_web_cookie_state(credential_id, None)
        logger.info("管理员 %s 设置凭证 %s 网页 Cookie: %s",
                    principal.username, credential_id,
                    "已设置" if cookie else "已清除")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_WEB_COOKIE,
                              target=credential_id,
                              detail="已设置" if cookie else "已清除")
        schedule_probe(credential_id)
        return {"ok": True}

    @router.put("/api/credentials/{credential_id}/sanitize")
    async def set_sanitize(credential_id: str, payload: dict,
                           _csrf: None = Depends(csrf_protected),
                           principal=Depends(principal_from_request)):
        """设置凭证级出站指纹清洗开关（三态：true / false / null）。

        null = 清除凭证级覆盖、回落到全局 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`
        （默认开）。只影响 CodeBuddy / 国际站：该开关在出站前改写正文与工具说明，
        是逐号灰度 11128 内容风控的手段，其余渠道不支持（provider 无
        `set_sanitize` → 400）。落库走 `save_credential_data`，同一事务里刷新
        `sanitize_markers` 派生列供列表页免解密回显；锁内重读 data 与刷新任务
        互斥（同 set_web_cookie）。
        """
        require_operator(principal)
        if "value" not in payload:
            raise InvalidRequest("value must be true, false or null")
        value = payload.get("value")
        if value is not None and not isinstance(value, bool):
            raise InvalidRequest("value must be true, false or null")
        async with credentials.edit_lock(credential_id):
            provider, data = provider_for(
                credential_id, "set_sanitize",
                error="credential does not support sanitize")
            credentials.save_credential_data(
                credential_id, provider.set_sanitize(data, value))
        label = "跟随全局" if value is None else ("开" if value else "关")
        logger.info("管理员 %s 设置凭证 %s 指纹清洗: %s",
                    principal.username, credential_id, label)
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_SANITIZE,
                              target=credential_id, detail=label)
        return {"ok": True, "sanitize_markers": value}

    @router.put("/api/credentials/{credential_id}/login-secret")
    async def set_login_secret(credential_id: str, payload: dict,
                               _csrf: None = Depends(csrf_protected),
                               principal=Depends(principal_from_request)):
        """写入/清除按需登录用的手机号与密码（小浣熊）。

        为什么需要入口：上游只在「当天第一次网页登录」时补发每日积分，而
        `refresh` 换不出新会话，所以服务要能自己登录一次（见
        `tasks/checkin.py` 的按需登录）。那种登录需要账号密码，光靠重新导入
        整条 token 才能带上它太笨重——这里让运营就地填写。

        账号密码属于凭证数据（加密落库），**绝不回显**、不进审计 detail；
        两个都留空 = 清除（按需登录随之停用，签到回落到「需人工重登」提示）。
        """
        require_operator(principal)
        phone = payload.get("phone")
        password = payload.get("password")
        if not isinstance(phone, str) or not isinstance(password, str):
            raise InvalidRequest("phone and password must be strings")
        phone = phone.strip()
        # 密码不 strip：尾部空格可能是密码的一部分（用户自己决定）
        if not phone and not password:
            cleared = True
        elif not phone or not password:
            raise InvalidRequest(
                "phone and password must be set together (or both empty to clear)")
        else:
            cleared = False
        if len(phone) > LOGIN_PHONE_MAX_LENGTH:
            raise InvalidRequest(
                f"phone too long (max {LOGIN_PHONE_MAX_LENGTH} characters)")
        if len(password) > LOGIN_PASSWORD_MAX_LENGTH:
            raise InvalidRequest(
                f"password too long (max {LOGIN_PASSWORD_MAX_LENGTH} characters)")
        # 同 set_web_cookie：整份覆写必须与刷新任务互斥，锁内重读 data。
        async with credentials.edit_lock(credential_id):
            provider, data = provider_for(
                credential_id, "set_login_secret",
                error="credential does not support login secret")
            # 走 `save_credential_data`：它同一事务里刷新 `login_secret` 派生标记
            # （清除时 phone/password 为空 → 标记回 NULL），不必单独维护一份状态。
            credentials.save_credential_data(
                credential_id, provider.set_login_secret(data, phone, password))
        logger.info("管理员 %s 设置凭证 %s 账号密码: %s",
                    principal.username, credential_id,
                    "已清除" if cleared else "已保存")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_LOGIN_SECRET,
                              target=credential_id,
                              detail="已清除" if cleared else "已保存")
        return {"ok": True, "login_secret": 0 if cleared else 1}

    @router.post("/api/credentials/pin")
    async def pin_credential(payload: dict,
                             _csrf: None = Depends(csrf_protected),
                             principal=Depends(principal_from_request)):
        require_operator(principal)
        pin = payload.get("credential_id")
        # 类型收口：非字符串直接 400。放任 dict/list 进 set_pinned 会走到
        # sqlite3 的参数绑定 → ProgrammingError → 500（客户端输入不该是 5xx）。
        # None = 取消指定（合法），其余必须是字符串。
        if pin is not None and not isinstance(pin, str):
            raise InvalidRequest("credential_id must be a string or null")
        # 存在性校验：不存在的 id 会被 set_pinned 的「先清全部 pin」顺带解除
        # 其它凭证的指定，而端点仍回 200——管理员以为已指定，实则把指定清空了。
        if not credentials.set_pinned(pin):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 固定凭证 %s", principal.username, pin)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_PIN,
                              target=pin,
                              detail=f"pinned={pin!r}")
        return {"ok": True}

    @router.delete("/api/credentials/{credential_id}")
    async def delete_credential(credential_id: str,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        require_operator(principal)
        if not credentials.delete(credential_id):
            raise InvalidRequest("credential not found")
        logger.info("管理员 %s 删除凭证 %s", principal.username, credential_id)
        services.audit.record(actor=principal.username, action=ACTION_CREDENTIAL_DELETE,
                              target=credential_id)
        return {"ok": True}

    @router.post("/api/credentials/{credential_id}/probe")
    async def probe_credential(credential_id: str,
                               _csrf: None = Depends(csrf_protected),
                               principal=Depends(principal_from_request)):
        require_operator(principal)
        provider, data = provider_for(credential_id)
        return await probe_credential_once(credentials, provider, data, credential_id)

    @router.post("/api/credentials/{credential_id}/checkin")
    async def checkin_credential(credential_id: str, request: Request,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        require_operator(principal)
        provider, data = provider_for(credential_id, "checkin")
        # 签到结果是**正常响应体**（不是异常），故不会走全局错误处理器：
        # 语言交给 checkin_credential_once 就地判定（单条与批量同一口径，COD-43）。
        return await checkin_credential_once(
            credentials, provider, data, credential_id, schedule_probe,
            services.checkin_events,
            language=resolve_language(request.headers.get("accept-language")),
            audit=services.audit, actor=principal.username)

    @router.post("/api/credentials/batch")
    async def batch_credentials(payload: dict, request: Request,
                                _csrf: None = Depends(csrf_protected),
                                principal=Depends(principal_from_request)):
        """批量运维：对多条凭证执行同一动作，返回逐条结果。

        与「前端循环调单条端点」的区别不只是省往返：单条端点任一条失败就
        中断整轮，批量端点**逐条隔离**——一条凭证失效（不存在 / 渠道不支持 /
        上游报错）不影响其余条，前端能一次性看到「成功 N / 失败 M」与失败原因。

        `toggle` 的 `enabled` 由请求体显式给出，不做「各自取反」：混选「已启用
        + 已暂停」时取反会让一半号走向相反方向，而操作员的意图只有一个。
        """
        require_operator(principal)
        action = str(payload.get("action") or "")
        if action not in BATCH_ACTIONS:
            raise InvalidRequest(f"unknown batch action {action!r}")
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise InvalidRequest("ids must be a non-empty list")
        # 去重保序：前端「先单选再全选」会带重复项，重复探测同一凭证纯属浪费
        ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            credential_id = str(item).strip()
            if credential_id and credential_id not in seen:
                seen.add(credential_id)
                ids.append(credential_id)
        if not ids:
            raise InvalidRequest("ids must be a non-empty list")
        if len(ids) > BATCH_MAX_IDS:
            raise InvalidRequest(f"too many credentials (max {BATCH_MAX_IDS})")
        enabled = bool(payload.get("enabled", True))
        # force 只对 revive 有效：清掉「上游点名恢复时刻」的冷却（见 repo.revive）
        force_revive = bool(payload.get("force"))
        # growth 的不可逆闸门：批量默认关（一键领不该顺手开盲盒/兑换），
        # 只有请求体显式 `allow_irreversible: true` 才执行；单条端点不受影响。
        allow_irreversible = payload.get("allow_irreversible") is True
        semaphore = asyncio.Semaphore(BATCH_CONCURRENCY)

        async def run_one(credential_id: str) -> dict:
            try:
                if action == "toggle":
                    if not credentials.set_enabled(credential_id, enabled):
                        return {"id": credential_id, "ok": False, "error": "credential not found"}
                    return {"id": credential_id, "ok": True}
                if action == "revive":
                    if not credentials.revive(credential_id, force=force_revive):
                        return {"id": credential_id, "ok": False, "error": "credential not found"}
                    return {"id": credential_id, "ok": True}
                # probe / checkin / growth 会真的出网：在途上限只约束这几类动作。
                # toggle / revive 是本地 DB 写，无上游压力，不受信号量限制。
                async with semaphore:
                    if action == "probe":
                        provider, data = provider_for(credential_id)
                        detail = await probe_credential_once(
                            credentials, provider, data, credential_id)
                        return {"id": credential_id, "ok": bool(detail["probed"]),
                                "detail": detail}
                    if action == "growth":
                        provider, data = provider_for(
                            credential_id, "growth",
                            error="credential does not support growth center")
                        detail = await growth_credential_once(
                            credentials, provider, data, credential_id,
                            allow_irreversible=allow_irreversible,
                            growth_events=services.growth_events)
                        return {"id": credential_id, "ok": bool(detail["ok"]),
                                "detail": detail,
                                # 一件没成且全是 skipped/idle = 本轮没改动任何额度，
                                # 与「跑了但上游失败」区分开，前端才能说清原因。
                                "skipped": _growth_nothing_changed(detail["steps"])}
                    provider, data = provider_for(credential_id, "checkin")
                    detail = await checkin_credential_once(
                        credentials, provider, data, credential_id, schedule_probe,
                        services.checkin_events, language=language,
                        # 逐条落重置审计（COD-190 / COD-204）：批量入口曾漏传
                        # audit/actor，计数没清到在流水里就完全不可观测。
                        audit=services.audit, actor=principal.username)
                    return {"id": credential_id, "ok": bool(detail["ok"]), "detail": detail}
            except InvalidRequest as error:
                # 凭证不存在 / 渠道不支持该能力：可预期的逐条失败，原因直接可读
                return {"id": credential_id, "ok": False, "error": str(error)}
            except Exception as error:  # noqa: BLE001 - 单条失败不拖垮整批
                # 上游异常文本可能含凭证片段，只记服务端日志，对外回受控原因
                logger.info("批量 %s 失败 %s: %s", action, credential_id, str(error)[:200])
                return {"id": credential_id, "ok": False, "error": "action_failed"}

        # 签到明细的 message 是受控提示：语言在这里定一次，逐条就地本地化（COD-43）
        language = resolve_language(request.headers.get("accept-language"))
        results = await asyncio.gather(*(run_one(credential_id) for credential_id in ids))
        succeeded = sum(1 for result in results if result["ok"])
        # toggle / revive 只记一条汇总，不逐条落库：批量暂停 50 个号是一次操作、
        # 一个意图，50 行流水会把噪声盖过信号。checkin 的重置审计由
        # `checkin_credential_once` 逐条写（计数没清到要逐个观测），这条汇总
        # 用独立动作只补「谁在什么时候批量签了到」，且**只在至少一个成功时才写**
        # （COD-228）：全批失败什么都没签到，再落一条「批量签到」就是伪造留痕。
        # toggle 带上方向：暂停与取消暂停是同一动作名，不写方向就看不出意图。
        direction = f"（{'启用' if enabled else '暂停'}）" if action == "toggle" else ""
        audit_action = BATCH_AUDIT_ACTIONS.get(action)
        if audit_action is not None and not (action == "checkin" and succeeded == 0):
            # 审计落库失败**不得**吞掉逐条结果：`results` 是操作员唯一的反馈
            # （成功 N / 失败 M 与失败原因），而写审计只是留痕。二者是两件事，
            # 且此时逐条变更已经提交生效，返回 500 会让操作员以为整批没跑。
            try:
                services.audit.record(
                    actor=principal.username, action=audit_action, target=None,
                    detail=f"批量 {action}{direction}：{succeeded}/{len(results)} 成功")
            except Exception as error:  # noqa: BLE001 - 留痕失败不该毁掉操作结果
                logger.warning("批量 %s 审计写入失败: %s", action, error)
        logger.info("管理员 %s 批量 %s %d 个凭证（成功 %d）", principal.username, action,
                    len(results), succeeded)
        return {"action": action, "total": len(results), "succeeded": succeeded,
                "failed": len(results) - succeeded, "results": results}

    @router.get("/api/credentials/{credential_id}/checkin")
    async def checkin_status(credential_id: str,
                             principal=Depends(principal_from_request)):
        """只读查询签到状态（连续天数 / 今日是否已签）；不产生任何写入。"""
        require_operator(principal)
        provider, data = provider_for(
            credential_id, "checkin_status",
            error="credential does not support checkin status")
        return {"status": await provider.checkin_status(data)}

    @router.get("/api/credentials/{credential_id}/checkin-events")
    async def checkin_events_history(credential_id: str, limit: int = 20,
                                     principal=Depends(principal_from_request)):
        """签到审计日志：最近几次签到的时间/结果/领取积分/上游业务码（倒序）。

        与 `GET .../checkin`（实时查上游活动状态）不同：这里读的是**本地落库的
        历史**，回答「这个号上次签到是什么时候、领了多少、上游回了什么」，
        不触发任何上游请求，故对已失效凭证也能查到过去记录。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.checkin_events.recent(credential_id, limit=limit)}

    @router.get("/api/credentials/{credential_id}/timeline")
    async def credential_timeline(credential_id: str, since: int | None = None,
                                  until: int | None = None, limit: int = 50,
                                  offset: int = 0,
                                  principal=Depends(principal_from_request)):
        """凭证可用性时间线：冷却开始/结束、硬禁用、人工恢复、启停（倒序）。

        `since` / `until` 是 epoch 秒**闭区间**（None = 不限），用于只看
        「昨天 14:00 前后」那一段；`limit` 收敛到 [1, 200]、`offset` 供翻页。
        `has_more` 为真表示还有更早的行（下一屏用 `offset + limit` 取）。

        读的是本地落库的历史，**不触发任何上游请求**：已禁用/失效的凭证也能
        查到它当初为什么不可用（回复体只有脱敏枚举与可读短句，不含凭证明文）。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        effective = max(1, min(200, limit))
        events = services.credential_events.recent(
            credential_id, since=since, until=until, limit=effective,
            offset=max(0, offset))
        return {"events": events, "limit": effective,
                "has_more": len(events) == effective}

    @router.post("/api/credentials/export")
    async def export_credentials(payload: dict,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        """批量导出（JSON 数组）：每项与「批量导入」的条目同形，可原样回灌。

        为什么需要它：单条 `/export` 一次一个号，换机 / 迁移几十个号只能手点；
        而整库备份（`/api/backups`）把用户、API Key、审计一起带走，用途完全
        不同——迁移凭证不该顺手复制一份全站密钥。

        **逐条隔离**：某条解密失败（APP_SECRET 换过 / 密文损坏）只进 `failed`，
        不影响其余条；与 `batch-import` 的 `failed[{index, reason}]` 对称。
        导出的是**明文凭证**，因此与单条端点同口径：仅 admin/operator、逐条
        落 `credential.export` 审计、`no-store` 禁缓存。
        """
        require_operator(principal)
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise InvalidRequest("ids must be a non-empty list")
        ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            credential_id = str(item).strip()
            if credential_id and credential_id not in seen:
                seen.add(credential_id)
                ids.append(credential_id)
        if not ids:
            raise InvalidRequest("ids must be a non-empty list")
        if len(ids) > BATCH_MAX_IDS:
            raise InvalidRequest(f"too many credentials (max {BATCH_MAX_IDS})")

        exported: list[dict] = []
        failed: list[dict] = []
        for credential_id in ids:
            try:
                entry = credentials.export_entry(credential_id)
            except CredentialDecryptError:
                # 坏凭证（密钥换过 / 密文损坏）：只报下标与受控原因，不回显密文
                failed.append({"id": credential_id, "reason": "credential undecryptable"})
                continue
            if entry is None:
                failed.append({"id": credential_id, "reason": "credential not found"})
                continue
            exported.append(entry)
            services.audit.record(actor=principal.username,
                                  action=ACTION_CREDENTIAL_EXPORT,
                                  target=credential_id,
                                  detail=f"批量导出（上游 {entry['provider']}）")
        logger.info("管理员 %s 批量导出凭证：成功 %d，失败 %d",
                    principal.username, len(exported), len(failed))
        return JSONResponse({"credentials": exported, "failed": failed}, headers={
            "Content-Disposition": 'attachment; filename="coding2api-credentials.json"',
            "Cache-Control": "no-store",
        })

    @router.get("/api/credentials/{credential_id}/export")
    async def export_credential(credential_id: str,
                                principal=Depends(principal_from_request)):
        """单条凭证导出（JSON）：与「批量导入」的条目同形，可原样再导入。

        导出**明文凭证**，因此只对 admin/operator 开放，并落一条
        `credential.export` 审计（谁把哪个号的令牌带出了系统）。响应带
        `Content-Disposition` 便于浏览器直接存文件，`no-store` 防中间层缓存。
        """
        require_operator(principal)
        entry = services.credentials.export_entry(credential_id)
        if entry is None:
            raise InvalidRequest("credential not found")
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_EXPORT,
                              target=credential_id,
                              detail=f"上游 {entry['provider']}")
        logger.info("管理员 %s 导出凭证 %s（上游 %s）", principal.username,
                    credential_id, entry["provider"])
        return JSONResponse(entry, headers={
            "Content-Disposition":
                f'attachment; filename="coding2api-credential-{credential_id}.json"',
            "Cache-Control": "no-store",
        })

    @router.get("/api/credentials/{credential_id}/growth")
    async def growth_history(credential_id: str, limit: int = 20,
                             principal=Depends(principal_from_request)):
        """成长中心历史：最近几轮的一行汇报（仅 CodeBuddy 有该活动）。"""
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.growth_events.recent(credential_id, limit=limit)}

    @router.get("/api/credentials/{credential_id}/credit-events")
    async def credit_events(credential_id: str, limit: int = 20, sort: str | None = None,
                            order: str | None = None, ledger: str = "pool",
                            principal=Depends(principal_from_request)):
        """变动流水：两次额度探测之间的净变化（倒序）。

        `ledger` 选账本：`pool`（默认）＝套餐/每日池余额，`credits`＝CodeArts 积分。
        两本账量级与语义都不同，必须分开读，混在一起会被当成同一本账的连续
        读数。未知取值由仓储回落 `pool`（与老库默认列值一致）。

        刻意不返回「来源」枚举：上游不打日志，diff 看到的只是区间净变化，
        写「签到 +5」就是把猜测当事实。source 只表达归因已知度
        （observed=常规区间 / sync=首次建立基线）。
        """
        require_operator(principal)
        if services.credentials.provider_of(credential_id) is None:
            raise InvalidRequest("credential not found")
        return {"events": services.credit_events.recent(
            credential_id, limit=limit, sort=sort, order=order, ledger=ledger)}

    @router.post("/api/credentials/{credential_id}/growth")
    async def run_growth(credential_id: str,
                         _csrf: None = Depends(csrf_protected),
                         principal=Depends(principal_from_request)):
        """手动跑一轮成长中心：与定时任务同一条路径，结果同样落库。

        不可逆动作（抽奖/兑换/开盲盒/补登卡）遵循与定时任务相同的配置开关：
        手动入口不另设开关，否则「保守部署」只挡得住定时任务。
        """
        require_operator(principal)
        provider, data = provider_for(
            credential_id, "growth",
            error="credential does not support growth center")
        body = await growth_credential_once(
            credentials, provider, data, credential_id,
            allow_irreversible=services.settings.growth_irreversible_actions,
            growth_events=services.growth_events)
        logger.info("管理员 %s 手动执行成长中心 %s（ok=%s）", principal.username,
                    credential_id, body["ok"])
        return body

    @router.post("/api/credentials/{credential_id}/activity")
    async def run_activity(credential_id: str, request: Request,
                           _csrf: None = Depends(csrf_protected),
                           principal=Depends(principal_from_request)):
        """手动补发一条活跃上报：与定时任务同一条路径。

        独立于 activity_report_enabled 开关：定时任务默认关闭不影响管理员在
        管理台手动补报一次（用途就是部署后验证闭环）。结果记一行 growth_events。
        """
        require_operator(principal)
        provider, data = provider_for(
            credential_id, "activity",
            error="credential does not support activity report")
        activity = provider.activity
        result = await activity(data)
        if result.ok:
            detail = result.message or "已上报一条对话事件"
            services.growth_events.record(
                credential_id=credential_id, trigger="manual",
                result=GrowthResult(
                    report=f"活跃上报：{detail}",
                    steps=[GrowthStep("活跃上报", StepStatus.DONE, detail)]))
        logger.info("管理员 %s 手动活跃上报 %s（ok=%s）", principal.username,
                    credential_id, result.ok)
        # 结果是**正常响应体**（不是异常），本地化得在这里做（COD-43）。
        # ok=True 时 message 是渠道拼的受控句子；ok=False 时是一句人话原因。
        message = localize_for(
            request.headers, result.message,
            "activity_succeeded" if result.ok else "activity_failed")
        return {"ok": result.ok, "message": message}

    @router.get("/api/credentials/{credential_id}/accounts")
    async def list_credential_accounts(credential_id: str, sort: str | None = None,
                                       order: str | None = None,
                                       principal=Depends(principal_from_request)):
        require_operator(principal)
        provider, data = provider_for(
            credential_id, "list_accounts",
            error="credential does not support account switching")
        accounts = await provider.list_accounts(data)
        rows = [{"account_id": a.account_id, "nickname": a.nickname,
                 "type": a.account_type} for a in accounts]
        # 默认按昵称升序（上游返回序无意义）；缺失昵称排最后（见 src/sorting.py）
        rows = sort_rows(rows, sort, order, ACCOUNT_SORT_KEYS,
                         default_key="nickname", default_desc=False)
        return {"accounts": rows}

    @router.post("/api/credentials/{credential_id}/accounts/select")
    async def select_credential_account(credential_id: str, payload: dict,
                                        _csrf: None = Depends(csrf_protected),
                                        principal=Depends(principal_from_request)):
        require_operator(principal)
        provider, _ = provider_for(
            credential_id, "switch_account",
            error="credential does not support account switching")
        # 编辑锁：与 RefreshTask 的「读 → await → 整份覆写」互斥，否则
        # 刷新会把刚切好的账号覆盖回旧值（反之亦然）。
        async with credentials.edit_lock(credential_id):
            data = credentials.credential_data(credential_id)
            if data is None:
                raise InvalidRequest("credential does not support account switching")
            switched = await provider.switch_account(
                data, str(payload.get("account_id") or ""))
            credentials.save_credential_data(credential_id, switched)
        logger.info("管理员 %s 切换凭证 %s 账号 -> %s", principal.username, credential_id,
                    payload.get("account_id"))
        services.audit.record(actor=principal.username,
                              action=ACTION_CREDENTIAL_SWITCH_ACCOUNT,
                              target=credential_id,
                              detail=f"账号 -> {payload.get('account_id')}")
        # 账号切换后额度对应的是新账号，必须重探测而不是沿用旧值
        schedule_probe(credential_id)
        return {"switched": True}

    return router
