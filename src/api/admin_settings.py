"""运行时配置热更：读取覆盖层快照 / 写入覆盖值。

语义约定：**DB 覆盖值优先于 .env**。管理台写下的值存进 runtime_settings 表，
进程重启后依然生效；要回到 .env 的默认值，把该项「恢复默认」（提交 null）。
界面与日志都必须明示这一点，否则用户会以为改 .env 就能改回来。

同一页还展示 `/api/tasks` 的**后台任务运行态**（进程内）：任务清单与周期来自
同一份 `HOT_SETTINGS.task` 归属，非任务项按 `HotSetting.group` 归入网关卡组
（`GATEWAY_GROUPS`）；页面把两者拼成「任务与配置」，一级 tab 分「后台任务 /
网关配置」，任务再按业务分组（`TASK_GROUPS`）二级切换、组内每个任务一个 tab——
看周期的人就在看这个任务最近跑得怎么样，分开两页反而要来回跳。
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, Request

from ..audit.actions import ACTION_SETTINGS_UPDATE
from ..auth.rbac import require_admin
from ..compat.openai.request import InvalidRequest
from ..runtime_settings import (
    GATEWAY_GROUPS,
    PROVIDER_SCOPED_KEYS,
    InvalidSetting,
)
from ..tasks.runner import UnknownTaskError
from ..tasks.status import TASK_GROUPS
from ..webapp.i18n import resolve_language
from ..webapp.settings_en import (
    localize_provider_page,
    localize_providers_payload,
    localize_settings_payload,
    localize_tasks_payload,
)
from .deps import Services, csrf_protected, principal_from_request, request_ip

logger = logging.getLogger(__name__)

# 渠道页的「启动期项」：只在渠道卡上显示「配没配」，不回显值、不允许管理台改
# （改 env 需重启，见 runtime_settings 模块分层原则）。当前只有小浣熊领取侧车。
# (env 名, 中文 label, Settings 属性名)
PROVIDER_STARTUP: dict[str, tuple[tuple[str, str, str], ...]] = {
    "raccoon": (
        ("RACCOON_CAPTCHA_URL", "小浣熊领取侧车地址", "raccoon_captcha_url"),
    ),
}


def request_language(request: Request) -> str:
    """当前请求的界面语言（`en` / `zh`），口径见 `webapp.i18n.resolve_language`。"""
    return resolve_language(request.headers.get("accept-language"))


def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    runtime = services.settings

    def snapshot_payload(language: str) -> dict:
        # 配置项的 label / description 与网关分组 tab 名由后端随 locale 下发
        # （COD-65）：英文模式下响应体不再含中文文案。
        return localize_settings_payload({
            "settings": runtime.snapshot(),
            "overridden": sum(1 for item in runtime.snapshot() if item["overridden"]),
            # 网关卡组随响应下发：前端据此把无任务归属的项拆成一级 tab，
            # 不在前端硬编码 key→分组映射（后端加项/改归属不用动前端）。
            "groups": [{"value": key, "label": label} for key, label in GATEWAY_GROUPS],
            # 有渠道作用域配置的渠道 id 清单：前端据此决定是否显示「渠道配置」
            # 一级 tab（小浣熊 + 两个 CodeBuddy 站），不在前端硬编码渠道列表。
            "provider_pages": list(PROVIDER_SCOPED_KEYS),
        }, language)

    def provider_page(provider: str) -> dict:
        """单个渠道页的数据：可热更 scoped 项 + 启动期项（只报配没配，不回显值）。

        `sanitize_rules` 是「指纹清洗」区块的逐行数据（生效规则 + 来源标注）；
        不支持清洗策略的渠道返回空数组，前端据此决定是否渲染该区块。
        """
        return {
            "provider": provider,
            "settings": runtime.snapshot_provider(provider),
            "sanitize_rules": runtime.sanitize_rule_rows(provider),
            "startup": [
                {
                    "env_name": env_name,
                    "label": label,
                    # 只下发布尔：侧车地址等启动期值不回显（可能含凭据）。
                    "configured": bool(getattr(runtime, attr, "")),
                }
                for env_name, label, attr in PROVIDER_STARTUP.get(provider, ())
            ],
        }

    def provider_ids() -> list[str]:
        # 有 scoped 项或有启动期项的渠道才出现（当前是小浣熊 + 两个 CodeBuddy 站）。
        return [*PROVIDER_SCOPED_KEYS, *(
            provider for provider in PROVIDER_STARTUP if provider not in PROVIDER_SCOPED_KEYS)]

    @router.get("/api/settings")
    async def list_settings(request: Request,
                            principal=Depends(principal_from_request)):
        require_admin(principal)
        return snapshot_payload(request_language(request))

    @router.put("/api/settings")
    async def update_settings(payload: dict, request: Request,
                              _csrf: None = Depends(csrf_protected),
                              principal=Depends(principal_from_request)):
        require_admin(principal)
        values = payload.get("values")
        if not isinstance(values, dict):
            raise InvalidRequest("values must be an object")
        try:
            runtime.set_many(values)
        except InvalidSetting as error:
            raise InvalidRequest(str(error)) from error
        keys = ", ".join(sorted(values)) or "(空)"
        logger.info("管理员 %s 更新运行时配置 %s（DB 覆盖 .env）", principal.username, keys)
        if "dump_request_bodies" in values:
            # 这是全服务唯一「把用户对话落盘」的开关：开关动作既进审计（下面那条
            # settings.update 带 keys），也在日志里单独喊一声——排查完没关是运维
            # 事故，日志里必须一眼可见。
            logger.warning("管理员 %s 把「请求体诊断落盘」改为 %s（DATA_DIR/dumps 将保存"
                           "完整请求体，含对话内容）",
                           principal.username, runtime.get("dump_request_bodies"))
        if "gateway_paused" in values:
            # kill switch 的两个方向都要留痕：开启是止血动作，关闭同样要能追到人。
            logger.warning("管理员 %s 把「网关暂停」改为 %s（原因：%s）",
                           principal.username, runtime.get("gateway_paused"),
                           runtime.get("gateway_pause_reason") or "未填原因")
        # 配置写入本身就是一次「谁能改网关行为」的变更，必须留痕：模型黑名单
        # （C3 的一键黑名单按钮也走这条接口）与告警 webhook 被改掉却不进审计，
        # 事后无法回答「是谁把它关的」。
        services.audit.record(
            actor=principal.username, action=ACTION_SETTINGS_UPDATE,
            detail=keys, ip=request_ip(request, services.settings))
        return snapshot_payload(request_language(request))

    @router.get("/api/settings/providers")
    async def list_providers(request: Request,
                             principal=Depends(principal_from_request)):
        require_admin(principal)
        return localize_providers_payload(
            {"providers": [provider_page(provider) for provider in provider_ids()]},
            request_language(request))

    @router.put("/api/settings/providers/{provider}")
    async def update_provider(provider: str, payload: dict, request: Request,
                              _csrf: None = Depends(csrf_protected),
                              principal=Depends(principal_from_request)):
        require_admin(principal)
        if provider not in provider_ids():
            raise InvalidRequest(f"unknown provider {provider!r}")
        values = payload.get("values")
        if not isinstance(values, dict):
            raise InvalidRequest("values must be an object")
        try:
            for key, raw in values.items():
                runtime.set_scoped(provider, key, raw)
        except InvalidSetting as error:
            raise InvalidRequest(str(error)) from error
        keys = ", ".join(f"provider:{provider}:{key}" for key in sorted(values)) or "(空)"
        logger.info("管理员 %s 更新渠道配置 %s（provider 覆盖 > 全局 > env）",
                    principal.username, keys)
        services.audit.record(
            actor=principal.username, action=ACTION_SETTINGS_UPDATE,
            detail=keys, ip=request_ip(request, services.settings))
        return localize_provider_page(provider_page(provider), request_language(request))

    @router.get("/api/tasks")
    async def list_tasks(request: Request,
                         principal=Depends(principal_from_request)):
        """后台任务运行态（进程内）：上次真跑于何时、结果如何、当前周期与开关。

        与「运行时配置」同页展示：改周期的入口和「这个任务最近跑得怎么样」
        必须在同一个视野里。`server_time` 供前端算「距今多久」，避免浏览器
        时钟偏移把刚跑完的任务显示成几小时前。
        """
        require_admin(principal)
        runner = getattr(request.app.state, "task_runner", None)
        return localize_tasks_payload({
            "tasks": runner.task_status() if runner is not None else [],
            # 后台任务失败聚合（凭证解不开 / 探测失败）：运行态只说明「哪一轮挂了」，
            # 这里说明「坏在哪个凭证的哪一类错误上」，且不含明文异常。
            "background_failures": (
                runner.background_failures() if runner is not None else []),
            # 任务业务分组随响应下发：前端据此把任务拆成二级 tab，
            # 不在前端硬编码 key→分组映射（后端加任务/改归属不用动前端）。
            "groups": [{"value": key, "label": label} for key, label in TASK_GROUPS],
            "server_time": int(time.time()),
        }, request_language(request))

    @router.post("/api/tasks/{key}/run")
    async def run_task(key: str, request: Request,
                       _csrf: None = Depends(csrf_protected),
                       principal=Depends(principal_from_request)):
        """手动运行一个后台任务一轮（管理台「立即运行」）。

        与定时循环同一条路径（`TaskRunner._loop_specs` 单一来源），只多两点：
        **不等间隔、不绕开关**。绕过时点窗口（`due()`）是因为手动就是
        「立刻跑」；`activity` / `alert` 关闭时不绕——其 `run_once` 自身返回
        None，响应里 `ran=false`，不把「关了」谎报成「跑过了」。

        同步等结果返回（与 per-credential 的 probe / checkin / growth 手动
        端点同口径）：管理台点完要能立刻看到 report / error，而不是先看到
        「已触发」再轮询。任务正在跑时立刻返回 `busy=true`，不排队。
        """
        require_admin(principal)
        runner = getattr(request.app.state, "task_runner", None)
        if runner is None:
            raise InvalidRequest("task runner not available")
        try:
            result = await runner.run_task(key)
        except UnknownTaskError as error:
            raise InvalidRequest(f"unknown task {error.key!r}") from error
        logger.info("管理员 %s 手动运行后台任务 %s（ran=%s busy=%s）",
                    principal.username, key, result["ran"], result["busy"])
        return result

    return router
