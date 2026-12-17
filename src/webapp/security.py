"""Host 白名单与安全响应头（PROPOSAL §6）。

拆出来是为了让 build_app 只负责装配；这两个策略本身与业务无关，
改动理由也不同（安全策略调整 vs 服务组装）。
"""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from ..auth.access import client_ip, ip_blocked
from ..compat.anthropic.response import (
    anthropic_error_payload,
    is_anthropic_messages_path,
)
from ..compat.openai.errors import error_payload
from ..config import Settings

logger = logging.getLogger(__name__)


def _hostname(host_header: str) -> str:
    """从 Host/Origin 头取出主机名（小写，剥端口与 IPv6 方括号）。

    IPv6 字面量形如 `[::1]:8000`：先按 `]` 切开取括号内，否则 `split(":")`
    会在第一个冒号处截断成空串。`csrf._same_host` 用同一套规则（见
    `test_security.py` 的 IPv6 用例）。
    """
    text = host_header.strip()
    if text.startswith("["):
        name, _, _ = text.partition("]")
        return name.lstrip("[").strip().lower()
    return text.split(":", 1)[0].strip().lower()


def _public_base_host(settings: Settings) -> str:
    """PUBLIC_BASE_URL 的主机名（剥 scheme / path / 端口），解析不出返回空串。"""
    base = settings.public_base_url
    if base.startswith(("http://", "https://")):
        base = base.split("://", 1)[1]
    return _hostname(base.split("/", 1)[0])


def host_allowed(host_header: str, settings: Settings) -> bool:
    """Host 白名单（防 DNS rebinding）。

    ALLOWED_HOSTS 配置优先（逗号分隔）；未配置时放行本地回环与 PUBLIC_BASE_URL
    的主机。`testserver`（FastAPI TestClient 默认 Host）只在显式开启
    `ALLOW_TEST_HOST` 时放行——单标签主机名可能被本地 DNS 搜索域解析到本服务，
    生产默认放行等于给 DNS rebinding 留免校验入口。
    只比较主机名，忽略端口。
    """
    hostname = _hostname(host_header)
    if settings.allowed_hosts:
        allowed = {_hostname(h) for h in settings.allowed_hosts.split(",") if h.strip()}
        return hostname in allowed
    allowed = {"localhost", "127.0.0.1", "::1"}
    if settings.allow_test_host:
        allowed.add("testserver")
    path_host = _public_base_host(settings)
    if path_host:
        allowed.add(path_host)
    return hostname in allowed


def session_cookie_secure(request: Request, settings: Settings) -> bool:
    """会话 Cookie 是否加 `Secure`：按**请求的实际协议**判定。

    不能只看 PUBLIC_BASE_URL：同一实例可能同时有两条入口——LAN 直连
    （http://192.168.124.4:8000）与 Cloudflare Tunnel
    （https://ai-api.robbs.work）。`Secure` Cookie 会被浏览器在 http 上丢弃，
    所以「一律 Secure」会让 LAN 登录失败，「一律不 Secure」又让公网 https
    会话失去保护。

    应用自身不做 TLS 终止（uvicorn 跑明文 http），socket 层拿不到真实协议，
    只能靠 `X-Forwarded-Proto`：

    - 有该头 → 采信它的第一个条目（反代 / 隧道终止 TLS 后唯一的协议信号）。
      **故意不依赖 TRUST_PROXY**：伪造它只会让伪造者自己的浏览器丢掉 Cookie
      （判定 https 只会让 Cookie 更严），不构成对他人的降级；而耦合
      TRUST_PROXY 会与本机「LAN 直连必须关 TRUST_PROXY（否则 XFF 可伪造
      绕过 allowed_ips）」冲突，导致隧道请求永远拿不到 Secure。
    - 无该头 → 仅当请求 Host 正是 PUBLIC_BASE_URL 的主机、且后者是 https 时
      按 https 处理（覆盖「https 反代未转发 XFP」的部署）；直连其它地址
      （如 LAN IP）一律视为明文。
    """
    proto = request.headers.get("x-forwarded-proto", "")
    first = proto.split(",", 1)[0].strip().lower()
    if first in ("http", "https"):
        return first == "https"
    if not settings.public_base_url.startswith("https://"):
        return False
    base_host = _public_base_host(settings)
    return bool(base_host) and _hostname(request.headers.get("host", "")) == base_host


def content_security_policy(settings: Settings) -> str:
    """CSP：默认只允许同源资源，顺带堵住 object/base-uri/form-action（L8）。

    `script-src 'self'` 之所以能收这么紧：主题初始化已从内联脚本挪到
    `web/public/theme-init.js`（同步脚本，渲染阻塞、不会闪烁），页面里再无内联
    JS。`style-src` 保留 `'unsafe-inline'`——React 的 `style={}` 会写行内 style
    属性，去掉会直接打断渲染。

    `enable_docs` 打开时 Swagger UI 从 jsdelivr 拉资源，必须放行该 CDN，
    否则 /docs 白屏（默认关闭，不影响生产策略）。
    """
    script_src = "'self'"
    style_src = "'self' 'unsafe-inline'"
    if settings.enable_docs:
        script_src += " https://cdn.jsdelivr.net"
        style_src += " https://cdn.jsdelivr.net"
    return (
        "default-src 'self'; "
        f"script-src {script_src}; "
        f"style-src {style_src}; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; object-src 'none'; base-uri 'self'; "
        "form-action 'self'")


def blocked_ips_for(request: Request) -> str:
    """当前生效的全站 IP 黑名单：每请求现读热更层，读不到回落启动期快照。

    `app.state.settings` 是 build_app 时的 env 快照，管理台改完不重启不会变；
    `blocked_ips` 登记在 HOT_SETTINGS 里，所以判定必须在请求时现读覆盖层
    （`app.state.runtime_settings`，写入后由它自己 reload）。运行时设置没挂上
    或读取异常时退回快照，保持修复前的拦截行为不变——热更层的故障不该顺手
    把已配置的黑名单一起丢掉。
    """
    runtime = getattr(request.app.state, "runtime_settings", None)
    if runtime is not None:
        try:
            return str(getattr(runtime, "blocked_ips", "") or "")
        except Exception as error:  # noqa: BLE001 - 热更层故障不得让请求 500
            logger.warning("运行时设置读取失败，回退启动期 blocked_ips：%s", error)
    return str(getattr(request.app.state.settings, "blocked_ips", "") or "")


async def security_middleware(request: Request, call_next):
    """Host 校验 + 全站 IP 黑名单 + 安全响应头。请求体上限由 BodySizeLimitMiddleware 处理。

    注册方式（app.middleware("http") 装饰器）留在 build_app，因为那是
    FastAPI 的接线细节；返回什么由这里决定。
    """
    def _error_payload(message: str, code: str, status: int):
        if is_anthropic_messages_path(request.url.path):
            return anthropic_error_payload(message, code, status)
        return error_payload(message, code, status)

    host_header = request.headers.get("host", "")
    if not host_allowed(host_header, request.app.state.settings):
        return JSONResponse(status_code=400,
                            content=_error_payload("invalid host header",
                                                   "invalid_request", 400))
    # 全站 IP 黑名单：放在鉴权之前（所有路径、含静态资源），撞库 / 扫描来源
    # 连一次鉴权 / PBKDF2 都不该白耗。来源 IP 走与限流 / 审计同一解析口径
    # （受信反代取 XFF 最后条目），否则反代部署下黑名单会退化成「挡代理 IP」。
    settings = request.app.state.settings
    blocked = blocked_ips_for(request)
    if blocked:
        source = client_ip(request.client.host if request.client else None,
                           request.headers.get("x-forwarded-for"),
                           trust_proxy=bool(settings.trust_proxy),
                           trusted_proxies=str(
                               getattr(settings, "trusted_proxies", "") or ""))
        if ip_blocked(source, blocked):
            return JSONResponse(status_code=403,
                                content=_error_payload("source address is blocked",
                                                       "ip_blocked", 403))
    # 纯读 content-length 会被 chunked 请求绕过，因此上限在 ASGI 层做
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Content-Security-Policy",
        content_security_policy(request.app.state.settings))
    # 只跨源剥离 Referer，同源保留：CSRF 校验依赖同源 Referer（`same-origin`
    # 正好两者兼顾——`no-referrer` 会让同源写请求丢掉 Referer 而被误判跨源）。
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.app.state.settings.public_base_url.startswith("https://"):
        # 仅 https 部署下发 HSTS：明文部署发了无意义，还会预锁本地 http 访问
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
    return response


# ---------------------------------------------------------------- CORS

# 允许的请求方法：跨源用途只针对 `/v1/*`（POST/GET）；管理台 API 只同源访问。
CORS_ALLOW_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
# 允许的请求头：鉴权头 + JSON/多段 + OpenAI/Anthropic SDK 常见的可选头。
# 用显式清单而不是回显 `Access-Control-Request-Headers`：回显等于对白名单来源
# 放开任意自定义头。注意放行自定义头 **不等于** 防跨源写——头被白名单放行后请求
# 仍会到达服务端；跨源写防护靠同源 Cookie（SameSite）与 CSRF 校验承担，与 CORS
# 头无关。本白名单只服务 `/v1/*` 的 Bearer / X-Api-Key 调用。
CORS_ALLOW_HEADERS = (
    "Authorization, Content-Type, Accept, Accept-Language, Content-Language, "
    "X-Requested-With, X-Api-Key, X-Stainless-Lang, X-Stainless-Package-Version, "
    "X-Stainless-OS, X-Stainless-Arch, X-Stainless-Runtime, "
    "X-Stainless-Runtime-Version, X-Stainless-Retry-Count, X-Stainless-Timeout, "
    "OpenAI-Beta, Anthropic-Version, Anthropic-Beta, Anthropic-Dangerous-Direct-Browser-Access"
)
CORS_MAX_AGE = "600"


def cors_origin_for(request: Request) -> str:
    """请求 Origin 命中白名单 → 返回该 Origin（精确回显）；否则空串。

    只认完整来源的精确匹配（`https://a.example` 与 `https://a.example:443`
    视为不同来源，与浏览器的同源判定一致）；不做 `*`、不做子域通配。
    Origin 缺失（非浏览器客户端、同源 GET）时不发 CORS 头。
    """
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        return ""
    allowed = getattr(request.app.state.settings, "cors_origins", ())
    return origin if origin in allowed else ""


def apply_cors_headers(response, origin: str):
    """给响应补 CORS 头（调用方已保证 origin 非空）。成功的与 4xx/5xx 一视同仁，
    前端才能读到错误体。

    ``Access-Control-Allow-Origin`` 由本函数全权拥有：显式覆盖响应上已有的值
    （上游透传或内层中间件残留），保证单值；不做多值合并，调用方无需预先清理。
    """
    response.headers["Access-Control-Allow-Origin"] = origin
    # 响应随 Origin 变化：告诉缓存别把 A 站点的响应喂给 B 站点。
    # 已有 Vary（上游透传 / 压缩层加的 Accept-Encoding）时按逗号追加，不能整值覆盖。
    vary = (response.headers.get("vary") or "").strip()
    if not vary:
        response.headers["Vary"] = "Origin"
    elif vary != "*":
        items = [item.strip().lower() for item in vary.split(",")]
        if "origin" not in items:
            response.headers["Vary"] = f"{vary}, Origin"
    return response


async def cors_middleware(request: Request, call_next):
    """CORS：白名单来源的预检就地应答，实际请求照常走路由与鉴权。

    - 预检（`OPTIONS` + `Access-Control-Request-Method`）**不进入鉴权依赖**就直接
      204：浏览器不会在预检里带凭证，让它走鉴权必然 401，前端拿不到 CORS 头。
      白名单外的 Origin 原样透传给路由（最终 405 / 401），**不放行**。
    - 实际请求把 `Access-Control-Allow-Origin` 补在响应上；4xx/5xx 同样补。
    - `CORS_ALLOW_ORIGINS` 为空时本中间件是纯透传，行为与引入前完全一致。
    - 不发送 `Access-Control-Allow-Credentials`：跨源只支持 `/v1/*` 的
      Bearer / X-Api-Key 认证，管理台 API 的 Cookie 鉴权仅限同源。
    """
    origin = cors_origin_for(request)
    if not origin:
        return await call_next(request)
    if request.method == "OPTIONS" and request.headers.get(
            "access-control-request-method"):
        response = Response(status_code=204)
        response.headers["Access-Control-Allow-Methods"] = CORS_ALLOW_METHODS
        response.headers["Access-Control-Allow-Headers"] = CORS_ALLOW_HEADERS
        response.headers["Access-Control-Max-Age"] = CORS_MAX_AGE
        return apply_cors_headers(response, origin)
    return apply_cors_headers(await call_next(request), origin)
