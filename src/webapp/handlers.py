"""异常 → HTTP 响应映射（TECHNICAL §11.2：稳定的机器可读错误码）。

管理端点返回的失败原因必须是稳定枚举，不能是 Python 异常类名——
类名是实现细节，用户既判断不出问题也不知道下一步做什么，重构时还会漂移。
"""

from __future__ import annotations

import logging

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from ..api.deps import ServicePaused
from ..auth.csrf import CsrfRejectedError
from ..auth.rbac import (
    ForbiddenError,
    LastAdminError,
    PasswordChangeRequiredError,
    SelfTargetError,
    UnauthorizedError,
)
from ..auth.throttle import ThrottledError
from ..compat.anthropic.response import (
    anthropic_error_payload,
    is_anthropic_messages_path,
)
from ..compat.openai.errors import error_payload
from ..compat.openai.request import InvalidRequest, ModelNotFound
from ..db.conn import ReadOnlyPoolUnavailable
from ..db.crypto import CredentialDecryptError
from ..engine.executor import (
    NoHealthyCredential,
    NoProviderForModel,
    ProviderAccessFrozen,
)
from ..engine.model_resolver import UnknownModelError
from ..provider.base import UpstreamProtocolViolation
from ..provider.proxy import EgressUnavailable
from .i18n import localize, resolve_language

logger = logging.getLogger(__name__)

# 上游连接/超时失败：502（调用方可重试），与凭证健康度无关。
UPSTREAM_ERROR_STATUS = 502


def _is_anthropic_messages(request) -> bool:
    """当前请求是否走 Anthropic Messages 端点（含别名 / count_tokens）。"""
    return is_anthropic_messages_path(request.url.path)


def register_exception_handlers(app: FastAPI) -> None:
    """把全部异常处理器注册到 app（顺序无关，FastAPI 按类型匹配）。"""

    def _localized(request, message: str, code: str, status: int):
        """按请求语言本地化受控文案后构造错误体（COD-43）。

        Anthropic Messages 端点用 Anthropic 信封（`{"type":"error", ...}`），
        其余路径（管理端点 / chat / responses）保持 OpenAI 形状不变。
        """
        language = resolve_language(request.headers.get("accept-language"))
        localized = localize(message, code, language)
        if _is_anthropic_messages(request):
            return anthropic_error_payload(localized, code, status)
        return error_payload(localized, code, status)

    @app.exception_handler(UnauthorizedError)
    async def _unauthorized(request, _error: UnauthorizedError):
        return JSONResponse(status_code=401,
                            content=_localized(request, "invalid authentication credentials",
                                                  "invalid_api_key", 401))

    @app.exception_handler(InvalidRequest)
    async def _invalid(request, error: InvalidRequest):
        return JSONResponse(status_code=400,
                            content=_localized(request, str(error), "invalid_request", 400))

    @app.exception_handler(ModelNotFound)
    async def _model_not_found(request, error: ModelNotFound):
        """未知模型 → 404 `model_not_found`（与 `GET /v1/models/{id}` 同口径）。

        `InvalidRequest` 的 400 是「请求本身不合规」，而模型不存在属于资源
        不存在：RAG / SDK 客户端据此区分「换个模型名」与「改请求体」。
        """
        return JSONResponse(status_code=404,
                            content=_localized(request, str(error), "model_not_found", 404))

    @app.exception_handler(UnknownModelError)
    async def _unknown_model(request, error: UnknownModelError):
        return JSONResponse(status_code=400,
                            content=_localized(request, str(error), "invalid_request", 400))

    @app.exception_handler(UpstreamProtocolViolation)
    async def _bad_credential(request, error: UpstreamProtocolViolation):
        # 用受控文案，绝不回显 str(error)：异常文本可能带上游原文或内部端点 URL
        return JSONResponse(status_code=400,
                            content=_localized(request, error.public_message,
                                                  "invalid_credential", 400))

    @app.exception_handler(NoHealthyCredential)
    async def _no_health(request, error: NoHealthyCredential):
        # str(error) 由 executor 用受控文案构造（_unavailable_message /
        # _model_cooled_message），只带最后一次错误的受控标识，不含上游正文。
        response = JSONResponse(
            status_code=503,
            content=_localized(request, str(error), "no_healthy_credential", 503))
        # 池内还有会自行恢复的候选时给出最早恢复秒数：缺这个头，OpenAI SDK /
        # Claude Code 会立即重试，把一次限流放大成请求风暴。
        if getattr(error, "retry_after", None) is not None:
            response.headers["Retry-After"] = str(error.retry_after)
        return response

    @app.exception_handler(ServicePaused)
    async def _paused(request, error: ServicePaused):
        """kill switch：503 + 受控文案。原因只进日志（见 deps._ensure_not_paused），
        不回显——运维备注可能含事故编号或内部链接。"""
        return JSONResponse(status_code=503,
                            content=_localized(request, str(error), "service_paused", 503))

    @app.exception_handler(NoProviderForModel)
    async def _no_provider(request, error: NoProviderForModel):
        return JSONResponse(status_code=400,
                            content=_localized(request, str(error), "invalid_request", 400))

    @app.exception_handler(ProviderAccessFrozen)
    async def _access_frozen(request, error: ProviderAccessFrozen):
        """内容拒绝累计达阈值：403 + `provider_access_frozen`。

        冻结是 `(发起者, 渠道)` 级：同渠道的其他用户/凭证不受影响；解冻是
        管理端动作（见 /api/access-freezes/unfreeze）。
        """
        return JSONResponse(
            status_code=403,
            content=_localized(request, str(error), "provider_access_frozen", 403))

    @app.exception_handler(ForbiddenError)
    async def _forbidden(request, error: ForbiddenError):
        # 沿用异常自带文案：除了 rbac 的 "admin only"，/v1 出口还会因 API Key
        # 的 IP 白名单拒绝请求，统一回 "admin only" 会误导调用方。
        return JSONResponse(status_code=403,
                            content=_localized(request, str(error) or "admin only",
                                                  "forbidden", 403))

    @app.exception_handler(LastAdminError)
    async def _last_admin(request, error: LastAdminError):
        """防锁死：不能移除最后一个活跃 admin（400 而非 403，「请求本身非法」）。"""
        return JSONResponse(status_code=400,
                            content=_localized(request, str(error), "last_admin", 400))

    @app.exception_handler(SelfTargetError)
    async def _self_target(request, error: SelfTargetError):
        """防自锁：不能对自己降级/禁用。"""
        return JSONResponse(status_code=400,
                            content=_localized(request, str(error), "self_target", 400))

    @app.exception_handler(PasswordChangeRequiredError)
    async def _password_change_required(request, _error: PasswordChangeRequiredError):
        """首登未改密：前端据此弹不可关闭的改密对话框。"""
        return JSONResponse(status_code=403,
                            content=_localized(request, "password change required",
                                                  "password_change_required", 403))

    @app.exception_handler(CsrfRejectedError)
    async def _csrf_rejected(request, _error: CsrfRejectedError):
        return JSONResponse(status_code=403,
                            content=_localized(request, "cross-origin write rejected",
                                                  "forbidden", 403))

    @app.exception_handler(CredentialDecryptError)
    async def _decrypt_failed(request, _error: CredentialDecryptError):
        """APP_SECRET 变更或密文损坏：必须给出可行动提示，而不是 500。"""
        logger.error("凭证解密失败：APP_SECRET 是否被更换过？")
        return JSONResponse(status_code=500,
                            content=_localized(request,
                                "credential decryption failed; APP_SECRET may have changed",
                                "credential_decrypt_failed", 500))

    @app.exception_handler(httpx.TransportError)
    async def _transport_error(request, error: httpx.TransportError):
        """上游连接/超时失败：502 而不是 500（调用方可重试）。

        httpx 的 TimeoutException/ConnectError 在引擎里不被 _classify 认识
        （没有 kind()），会直接冒泡——以前表现成 500，语义错误。
        """
        logger.warning("上游传输层失败: %s: %s", type(error).__name__, error)
        return JSONResponse(
            status_code=UPSTREAM_ERROR_STATUS,
            content=_localized(request, "upstream transport failed",
                                  "upstream_unavailable", UPSTREAM_ERROR_STATUS))

    @app.exception_handler(EgressUnavailable)
    async def _egress_unavailable(request, error: EgressUnavailable):
        """出口代理熔断：503 + `egress_unavailable` + `Retry-After`。

        必须在 `httpx.TransportError` 的 502 兜底之前被 MRO 命中（继承链是
        `EgressUnavailable -> ProxyError -> TransportError`，Starlette 按
        `__mro__` 查处理器，更具体的本类优先）。这不是「上游 502」，而是
        本机出口通道已被熔断、请求根本没发出去——给 503 + 退避秒数才能让
        客户端等熔断冷却，而不是立刻重试继续撞。
        """
        response = JSONResponse(
            status_code=503,
            content=_localized(request, "upstream egress proxy unavailable",
                                  "egress_unavailable", 503))
        response.headers["Retry-After"] = str(error.retry_after)
        return response

    @app.exception_handler(ClientDisconnect)
    async def _client_disconnected(request, _error: ClientDisconnect):
        """读请求体时客户端已断开：不是服务端错误，499 收尾。

        以前 `request.body()` 抛 `ClientDisconnect` 会一路冒泡到
        ServerErrorMiddleware——落一条 500 + 全量 ASGI Traceback，既刷屏日志，
        又让「客户端自己取消」混进服务错误统计。499 是网关惯例
        （nginx「client closed request」），调用方已不在，响应体只为把
        access log 的状态码记对。
        """
        return JSONResponse(status_code=499,
                            content=_localized(request, "client disconnected",
                                                  "client_disconnected", 499))

    @app.exception_handler(ReadOnlyPoolUnavailable)
    async def _read_pool_unavailable(request, _error: ReadOnlyPoolUnavailable):
        """只读连接池拿不到连接（超时/关闭）：明确 503，不回退主连接。

        静默回退主连接会把并发隔离失效掩盖成「偶尔慢」，运维看不到池
        容量不足；这里给受控 503 + `read_only_pool_unavailable` 稳定码。
        """
        return JSONResponse(
            status_code=503,
            content=_localized(request, "read-only analytics query pool is busy",
                               "read_only_pool_unavailable", 503))

    @app.exception_handler(ThrottledError)
    async def _throttled(request, _error: ThrottledError):
        # 自带文案优先：登录限流用它自己的「慢一点」，而探测节流不能复用登录
        # 文案（管理员看到的应是「这个号 + 模型刚测过」）。裸抛时 str() 为空，
        # 仍落到登录口径，行为不变。
        message = str(_error) or "too many login attempts, slow down"
        response = JSONResponse(status_code=429,
                                content=_localized(request, message,
                                                  "rate_limited", 429))
        # OpenAI 客户端按 Retry-After 退避；缺失会立即重试加剧限流
        response.headers.setdefault("Retry-After", "60")
        return response
