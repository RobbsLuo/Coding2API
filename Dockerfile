# 多阶段构建：前端产物 + Python 运行时
# 基础镜像按 digest 固定：浮动 tag 会在上游重建时静默换掉运行时，构建不可复现。
FROM node:26-alpine@sha256:6bd9ab43c0ec0190ca7b2d193906cb8b7edf6e7f4afa43ddeccd6452710bffb5 AS web
WORKDIR /web
# pnpm-workspace.yaml 必须一起 COPY：pnpm 从这里读 allowBuilds（放行 esbuild
# 的 postinstall），缺失会以 ERR_PNPM_IGNORED_BUILDS 退出。
# .npmrc 同理必须带上：里面有 auto-install-peers=false，与 lockfile 的
# settings.autoInstallPeers 必须一致，否则 --frozen-lockfile 直接报
# ERR_PNPM_LOCKFILE_CONFIG_MISMATCH。
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml web/.npmrc ./
# Node 25 起不再内置 corepack，裸 `corepack enable` 会 exit 127（command not found）；
# 先用 npm 装一份再 enable。0.34.x 与 pnpm 11+ 不兼容，固定到 0.36.0。
#
# `corepack prepare` 要现去 registry.npmjs.org 取 pnpm 本体，该端点偶发 503
# （compose job 因此连续红过两次，同期 registry 拉普通包正常），而 corepack
# 自己不重试，所以这里显式重试。prepare 成功后 pnpm 已落在 corepack 缓存里，
# 后面的 install 不再需要联网取 pnpm 本体。
RUN npm install -g corepack@0.36.0 && corepack enable \
    && ( for i in 1 2 3 4 5; do \
           if corepack prepare pnpm@10.18.0 --activate; then exit 0; fi; \
           echo "corepack prepare 第 $i 次失败（registry 抖动？），10s 后重试"; \
           sleep 10; \
         done; exit 1 ) \
    && pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm exec vite build

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime

# tzdata 是 CHECKIN_HOUR / 额度周期正确性的前提：任务用 time.localtime() 判断
# "今天 9 点"，基础镜像不带 zoneinfo 时 TZ 会被静默忽略、退回 UTC。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata procps ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Bun：zen 免费档必须由 Bun 出站（上游按出站 TLS/HTTP 栈指纹分桶，Python 恒
# 429，见 bridge/zen/bridge.ts）。从官方镜像复制单个二进制，不引入包管理器。
# **必须用 slim(glibc) 而不是 alpine(musl)**：运行镜像是 debian，musl 版会
# `not found`（缺解释器），且 glibc 版才是与官方 CLI 一致的 TLS 栈。
COPY --from=oven/bun:1.4.5-slim /usr/local/bin/bun /usr/local/bin/bun
RUN chmod 755 /usr/local/bin/bun

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

# uv：从官方镜像复制，避免联网安装脚本。digest 是 latest 的多架构索引快照。
COPY --from=ghcr.io/astral-sh/uv:latest@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ ./src/
COPY scripts/ ./scripts/
# zen 免费档的出站桥（Bun 侧车）：preamble 是门禁指纹的一部分，必须随镜像走
COPY bridge/ ./bridge/
# 从构建阶段取前端产物：web/dist 是 gitignored，CI 检出后不存在
COPY --from=web /web/dist ./web/dist/
RUN uv sync --frozen --no-dev

# 运行数据与用户文件由挂载提供；非 root 运行
RUN useradd --create-home --uid 1001 appuser \
    && mkdir -p /app/data /app/secrets \
    && chown -R appuser:appuser /app/data /app/secrets
USER appuser

ENV DATA_DIR=/app/data \
    USERS_FILE=/app/secrets/users.txt \
    TZ=Asia/Shanghai \
    HOST=0.0.0.0 \
    PORT=8000 \
    ZEN_BRIDGE_PORT=18799

EXPOSE 8000
# 端口跟随上面的 PORT（默认 8000）：写死 8000 会让非默认 PORT 的
# `docker run` 部署永远不 healthy。用 python 读 os.environ 而非 shell 展开，
# 因为 HEALTHCHECK 的 exec 形式不做变量替换。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import os,urllib.request;urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT','8000')}/health\")"

# 一个容器两个进程：Python 服务 + zen 出站桥（Bun）。`exec` 让 Python 接管
# PID 1 并接收 docker stop 的 SIGTERM。桥外面套一层看守循环：侧车被 OOM kill
# 后 2s 内自动重启（后面有 `/health` 的 zen_bridge 状态与 `coding2api_zen_bridge_up`
# 指标，探测周期内能看到抖动）；不加看守时侧车一死，免费档 zen 会静默失效而
# 主服务仍然「健康」。桥失败不拖垮主服务——zen 只是其中一条渠道。
CMD ["sh", "-c", "while :; do bun /app/bridge/zen/bridge.ts; echo \"zen bridge exited ($?), restarting\" >&2; sleep 2; done & exec python -m src.main"]
