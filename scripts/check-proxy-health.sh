#!/bin/bash
# 代理健康检查脚本
# 检查 Clash Verge 代理是否正常工作

set -e

# 配置
PROXY_HOST="${PROXY_HOST:-127.0.0.1}"
PROXY_PORT="${PROXY_PORT:-7897}"
TEST_URL="${TEST_URL:-https://www.google.com}"
TIMEOUT="${TIMEOUT:-5}"
LOG_FILE="${LOG_FILE:-/tmp/proxy-health.log}"

# 颜色输出
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

check_port() {
    if nc -z "$PROXY_HOST" "$PROXY_PORT" 2>/dev/null; then
        return 0
    else
        return 1
    fi
}

check_proxy() {
    local response
    local http_code
    local time_total

    response=$(curl -x "http://$PROXY_HOST:$PROXY_PORT" \
                    -sS \
                    -o /dev/null \
                    -w "%{http_code}|%{time_total}" \
                    --max-time "$TIMEOUT" \
                    "$TEST_URL" 2>&1) || return 1

    http_code=$(echo "$response" | cut -d'|' -f1)
    time_total=$(echo "$response" | cut -d'|' -f2)

    if [[ "$http_code" =~ ^[23] ]]; then
        echo "$time_total"
        return 0
    else
        echo "HTTP $http_code"
        return 1
    fi
}

main() {
    log "开始代理健康检查..."

    # 检查端口
    if ! check_port; then
        log "${RED}✗ 端口 $PROXY_HOST:$PROXY_PORT 未监听${NC}"
        exit 2
    fi
    log "${GREEN}✓ 端口 $PROXY_HOST:$PROXY_PORT 正常监听${NC}"

    # 检查代理连通性
    result=$(check_proxy)
    if [[ $? -eq 0 ]]; then
        log "${GREEN}✓ 代理工作正常${NC} (响应时间: ${result}s)"
        exit 0
    else
        log "${RED}✗ 代理请求失败: $result${NC}"
        exit 1
    fi
}

# 命令行参数
case "${1:-}" in
    --continuous)
        # 持续监控模式
        INTERVAL="${INTERVAL:-300}"  # 默认 5 分钟
        log "持续监控模式（每 ${INTERVAL}s 检查一次）"
        while true; do
            main || true
            sleep "$INTERVAL"
        done
        ;;
    --quiet)
        # 静默模式（只输出错误）
        exec 1>/dev/null
        main
        ;;
    --help|-h)
        cat << EOF
用法: $0 [选项]

检查代理健康状态

选项:
  --continuous    持续监控模式（默认间隔 300s）
  --quiet         静默模式（只输出错误）
  --help, -h      显示帮助

环境变量:
  PROXY_HOST      代理主机（默认: 127.0.0.1）
  PROXY_PORT      代理端口（默认: 7897）
  TEST_URL        测试 URL（默认: https://www.google.com）
  TIMEOUT         超时时间秒（默认: 5）
  LOG_FILE        日志文件路径（默认: /tmp/proxy-health.log）
  INTERVAL        持续监控间隔秒（默认: 300）

示例:
  $0                    # 单次检查
  $0 --continuous       # 持续监控
  PROXY_PORT=7898 $0   # 指定端口
EOF
        exit 0
        ;;
    *)
        main
        ;;
esac
