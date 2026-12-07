#!/usr/bin/env bash
# coding2api 可用性看门狗：容器缺失/停止超过 GRACE_SECONDS 就重新拉起。
#
# 背景：RL-Harness 的 ops 验收步会在主 checkout 跑
#   docker compose -f docker-compose.yml -f docker-compose.public.yml up -d --build
# 该步被超时杀掉时，compose 可能停在「容器已删、新容器未建」的中间态，
# 服务永久不可用（2026-12-07 三次：07:36 / 11:26 / 11:47）。`restart: unless-stopped`
# 救不了被 compose 删除的容器，只能靠外部拉起。
#
# 连续 GRACE_SECONDS（默认 90s）检测不到运行中的 coding2api 容器才动手（项目名/服务名
# 走 COMPOSE_PROJECT_NAME / COMPOSE_SERVICE，默认 coding2api）：
# 正常部署的 stop→create 窗口是秒级，不会被打断；被误杀的部署会在 90s 后自愈。
#
# 由 launchd（com.coding2api.watchdog，StartInterval=30）调用。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

GRACE_SECONDS="${WATCHDOG_GRACE_SECONDS:-90}"
#: 判活用的 compose 标签口径与 install-launchd.sh 同源同名：COMPOSE_PROJECT_NAME /
#: COMPOSE_SERVICE 未设置时均默认 coding2api（与 scripts/install-launchd.sh:20-24 一致，
#: 改一处必须同步另一处）。写死会导致部署方改了项目名后永远查不到容器，90s 后每 30s
#: 反复 up -d，制造重启风暴。匹配一律用精确等值标签过滤，不做子串/前缀匹配。
PROJECT="${COMPOSE_PROJECT_NAME:-coding2api}"
SERVICE="${COMPOSE_SERVICE:-coding2api}"
STATE_FILE="data/.watchdog-down-since"
LOG_FILE="logs/watchdog.log"

#: 日志自截断：本文件在 .gitignore 内，宿主上不一定有 logrotate 管它，
#: 反复 up -d 时日志会无限增长，所以脚本每次写日志前自己兜底截断。
#: 硬阈值 5 MiB（字节封顶，与 deploy/logrotate/coding2api 的 `size 5M` 同口径）；
#: 另保留末 KEEP_LOG_LINES 行做上下文——两者取更严的那个结果：先按行取尾部，
#: 仍超字节阈值就再按字节截尾并对齐到整行，保证截断后体积一定 <= 阈值。
MAX_LOG_BYTES="${WATCHDOG_MAX_LOG_BYTES:-5242880}"
KEEP_LOG_LINES="${WATCHDOG_KEEP_LOG_LINES:-2000}"

mkdir -p data logs
umask 077

# 超过阈值就截断再原子替换（写临时文件 + mv），避免边写边截断丢行或留下半行。
# 分两步：先 `tail -n` 保留末 KEEP_LOG_LINES 行拿上下文；结果仍超 MAX_LOG_BYTES
# （少量超长行时 2000 行也可能远超阈值）就 `tail -c` 到阈值，再去掉被切开的首行
# 残片，最终体积严格 <= MAX_LOG_BYTES。截断失败不阻断主流程：宁可日志继续涨，
# 也不能因为日志问题让看门狗不工作。
trim_log() {
    [[ -f "$LOG_FILE" ]] || return 0
    local bytes tmp
    bytes=$(wc -c <"$LOG_FILE" | tr -d ' ')
    [[ "$bytes" =~ ^[0-9]+$ ]] || return 0
    (( bytes > MAX_LOG_BYTES )) || return 0

    tmp="$LOG_FILE.tmp.$$"
    if ! tail -n "$KEEP_LOG_LINES" "$LOG_FILE" >"$tmp" 2>/dev/null; then
        rm -f "$tmp"
        return 0
    fi
    bytes=$(wc -c <"$tmp" | tr -d ' ')
    if [[ "$bytes" =~ ^[0-9]+$ ]] && (( bytes > MAX_LOG_BYTES )); then
        # `tail -c` 保留末尾 MAX_LOG_BYTES 字节；首行可能是被切开的半行，丢弃。
        if tail -c "$MAX_LOG_BYTES" "$tmp" | sed '1d' >"$tmp.2" 2>/dev/null; then
            mv -f "$tmp.2" "$tmp"
        else
            rm -f "$tmp.2" "$tmp"
            return 0
        fi
    fi
    mv -f "$tmp" "$LOG_FILE" 2>/dev/null || rm -f "$tmp"
}

log() {
    trim_log
    echo "$(date '+%F %T') $*" >>"$LOG_FILE"
}

# Docker 不可用（colima 没起）时不动手：否则「daemon 挂了」会被误判成容器缺失。
if ! docker info >/dev/null 2>&1; then
    exit 0
fi

running=$(docker ps \
    --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=$SERVICE" \
    --filter 'status=running' \
    --format '{{.Names}}' 2>/dev/null)

if [[ -n "$running" ]]; then
    rm -f "$STATE_FILE"
    exit 0
fi

now=$(date +%s)
if [[ ! -f "$STATE_FILE" ]]; then
    echo "$now" >"$STATE_FILE"
    log "容器缺失，开始计时 ${GRACE_SECONDS}s"
    exit 0
fi

since=$(cat "$STATE_FILE" 2>/dev/null || echo "")
[[ "$since" =~ ^[0-9]+$ ]] || since=$now
if (( now - since < GRACE_SECONDS )); then
    exit 0
fi

log "容器缺失超过 ${GRACE_SECONDS}s，执行 up -d"
if docker compose -f docker-compose.yml -f docker-compose.public.yml up -d >>"$LOG_FILE" 2>&1; then
    log "拉起成功"
    rm -f "$STATE_FILE"
else
    log "拉起失败，下一轮重试"
fi
