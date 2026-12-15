"""前端静态资源：产物定位 + SPA catch-all 路由。

模块级状态（_PROJECT_ROOT / _CONTAINER_DIST / _frontend_dist）被测试直接
patch，因此这里保持为普通模块属性，不做成类或闭包。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..compat.anthropic.response import (
    anthropic_error_payload,
    is_anthropic_messages_path,
)
from ..compat.openai.errors import error_payload

# 每个路径前缀对应的 API 错误形状：/v1 走 OpenAI 兼容体，其余走管理台形状。
# `v1beta/` 是 Gemini 原生出口（`/v1beta/models/{m}:generateContent`）——漏掉它
# 会让拼错的 Gemini 端点落到 SPA 拿 200 + HTML，SDK 把 HTML 当成功响应解析。
# `anthropic/` 同理：`ANTHROPIC_BASE_URL` 指向 `.../anthropic` 后，Claude Code
# 拼出的 `{base}/v1/*` 拼错时同样不能在 SPA 拿到 200 + HTML。
_API_PREFIXES = ("api/", "v1/", "v1beta/", "anthropic/")

# index.html 必须每次回源校验：它引用**内容 hash 化**的 assets，重新构建后
# 文件名会变，但浏览器若缓存了旧 index.html，就会加载上一版的 bundle——表现是
# 「页面能打开、功能却是旧的」，与「新前端 + 旧后端」同属最难自查的一类假故障。
# assets 反过来可以永久缓存：内容变了文件名就变，命中不了就是没变。
# `web/public/` 下的文件（如 theme-init.js）是**原样拷贝、不带 hash**的，
# 同样不能 immutable，否则改了主题脚本浏览器还按旧版缓存。
_INDEX_CACHE_HEADERS = {"Cache-Control": "no-cache"}
_ASSET_CACHE_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable"}

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_CONTAINER_DIST = Path("/app/web/dist")

_FRONTEND_MISSING_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Coding2API</title>
<style>body{font-family:ui-sans-serif,system-ui,sans-serif;max-width:44rem;margin:4rem auto;
padding:0 1.5rem;line-height:1.7;color:#1f2937}
code{background:#f3f4f6;padding:.15rem .4rem;border-radius:.25rem;font-size:.9em}
pre{background:#f3f4f6;padding:1rem;border-radius:.5rem;overflow-x:auto}
h1{font-size:1.25rem}</style></head>
<body><h1>管理台前端尚未构建</h1>
<p>后端已经在运行，但找不到前端产物，因此无法显示管理界面。</p>
<p>在项目根目录执行：</p>
<pre>cd web &amp;&amp; pnpm install &amp;&amp; pnpm build</pre>
<p>构建完成后刷新本页即可。API 端点（<code>/v1/*</code>、<code>/api/*</code>）
不受影响，现在就可以用。</p>
</body></html>"""


def api_not_found(path: str) -> JSONResponse:
    """未匹配的 /api、/v1、/v1beta、/anthropic 路径返回 JSON 404。

    静态资源是 catch-all 路由（返回 index.html），不排除 API 前缀的话，
    客户端拼错端点会拿到 200 + HTML，看起来“调用成功”，极难排查。
    """
    message = f"no such endpoint: /{path}"
    content = (anthropic_error_payload(message, "invalid_request", 404)
               if is_anthropic_messages_path(f"/{path}")
               else error_payload(message, "invalid_request", 404))
    return JSONResponse(status_code=404, content=content)


def frontend_dist() -> Path | None:
    """定位前端产物目录；不存在时返回 None。"""
    candidates = (
        _PROJECT_ROOT / "web" / "dist",       # 源码运行
        _CONTAINER_DIST,                       # 容器内固定路径
        Path.cwd() / "web" / "dist",           # 兜底：从仓库根启动
    )
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


def register_spa_routes(app: FastAPI) -> None:
    """注册 SPA catch-all。

    必须在所有 API 路由之后注册——它是通配路由，先注册会吞掉一切。
    路径锚定到项目根（而不是当前工作目录），否则从其他目录启动服务时
    会找不到前端产物。找不到时给出可执行的下一步，而不是一句
    「frontend build not found」。
    """

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        """生产模式服务前端产物；开发模式由 Vite 代理，不经过此路由。"""
        if path.startswith(_API_PREFIXES) or path in ("api", "v1", "v1beta", "anthropic"):
            return api_not_found(path)
        dist = frontend_dist()
        if dist is None:
            return HTMLResponse(_FRONTEND_MISSING_HTML, status_code=503)
        # NUL 字节在 `Path.resolve` / `lstat` 里抛 ValueError（未鉴权请求即可
        # 触发 500，且该 500 由 ServerErrorMiddleware 直出、绕过安全头中间件）。
        if "\x00" in path:
            return api_not_found(path)
        candidate = (dist / path).resolve()
        if path and candidate.is_file() and dist.resolve() in candidate.parents:
            # 只有 `assets/` 下是 Vite 内容 hash 化的产物，可 immutable；入口
            # 文档（index.html）与 `web/public/` 原样拷贝的文件（theme-init.js
            # / favicon.svg）文件名不带 hash，必须每次回源校验。
            relative = candidate.relative_to(dist.resolve())
            headers = (_ASSET_CACHE_HEADERS if relative.parts[:1] == ("assets",)
                       else _INDEX_CACHE_HEADERS)
            return FileResponse(candidate, headers=headers)
        index = dist / "index.html"
        if not index.is_file():
            return HTMLResponse(_FRONTEND_MISSING_HTML, status_code=503)
        return FileResponse(index, headers=_INDEX_CACHE_HEADERS)

    # 写方法同样兜到 JSON 404：只注册 GET 时，未匹配的 POST /api/** 会落到
    # Starlette 的 405 `{"detail":"Method Not Allowed"}`（FastAPI 的默认
    # 路由匹配行为），与 PROPOSAL §6「未匹配的 /api、/v1 返回 JSON 404」不符：
    # 客户端拼错端点 + 错方法时拿到的是 HTML/裸 detail 形状，不是本服务的
    # 统一错误体（`error.code`），调用方按错误体解析会踩空。
    @app.api_route("/{path:path}", methods=["POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def spa_write(path: str):
        """写方法：/api、/v1、/v1beta 前缀回 JSON 404，其余按 SPA 处理。"""
        if path.startswith(_API_PREFIXES) or path in ("api", "v1", "v1beta", "anthropic"):
            return api_not_found(path)
        dist = frontend_dist()
        if dist is None:
            return HTMLResponse(_FRONTEND_MISSING_HTML, status_code=503)
        index = dist / "index.html"
        if not index.is_file():
            return HTMLResponse(_FRONTEND_MISSING_HTML, status_code=503)
        return FileResponse(index, headers=_INDEX_CACHE_HEADERS)
