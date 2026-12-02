#!/usr/bin/env bash
# 安装 macOS launchd 服务（把仓库模板渲染成本机 plist，无需 sudo）。
#
#     ./scripts/install-launchd.sh              # 渲染 + 安装 + 立即启动
#     ./scripts/install-launchd.sh --uninstall  # 停止并移除
#
# 为什么要有这一层，而不是直接 cp 模板：
#   deploy/launchd/com.coding2api.plist 是**模板**，绝对路径写成
#   __PROJECT_ROOT__ 占位符——否则仓库里会带上开发机的路径，克隆到别处
#   就不可用。launchd 不展开 $HOME / 环境变量，路径必须是绝对路径，
#   所以只能在安装时把占位符替换成实际项目根。
#
# 重装会先 bootout 再 bootstrap，改模板后重跑本脚本即可生效。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.coding2api"
# 容器名默认由 Compose 项目名推导（缺省 coding2api），INSTALL_LAUNCHD_CONTAINER
# 可显式覆盖。匹配一律用精确等值（grep -xF），不做子串/前缀匹配。
CONTAINER="${INSTALL_LAUNCHD_CONTAINER:-${COMPOSE_PROJECT_NAME:-coding2api}}"
TEMPLATE="$ROOT/deploy/launchd/$LABEL.plist"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$DEST"
    echo "已卸载 $LABEL 并移除 $DEST"
    exit 0
fi

# 双写防护：同一 DATA_DIR 只能有一个写者。容器还在跑就拒绝安装——宿主
# launchd 与容器会同时写同一份 SQLite，且 flock 不跨 virtiofs，单实例锁
# 挡不住（2026-12-01 实测两次 database disk image is malformed）。
# 卸载分支在上面，永远允许；切回 launchd 必须先停容器。
#
# 判定是 fail-closed 三态：明确查到写者 → 拒装；确认无写者 → 继续；
# **查不了**（docker 未安装 / daemon 未起）→ 也拒装。放行只在「查询成功且
# 未命中」之后发生，否则 daemon 停着或改用 podman/宿主直跑时防护会静默失效，
# 正是要防的双写场景。逃生阀 ALLOW_DUAL_WRITE=1 默认关闭，仅供确认风险后手工放行。
DATA_DIR_CHECKED="${DATA_DIR:-$ROOT/data}"

_dw_escape() {
    [[ "${ALLOW_DUAL_WRITE:-0}" == "1" ]] || return 1
    echo "警告：ALLOW_DUAL_WRITE=1 已跳过双写检查——同一 DATA_DIR 可能出现两个写者，请自行审计。" >&2
    return 0
}

# 命中写者或查不了时调用：逃生阀放行，否则拒装并给出可复制的修复/绕过命令。
_dw_blocked() {
    if _dw_escape; then
        return 0
    fi
    echo "拒绝安装：$1" >&2
    echo "被检查的容器名=$CONTAINER；DATA_DIR=$DATA_DIR_CHECKED" >&2
    echo "同一 DATA_DIR 不能双写（宿主与容器同时写 SQLite 会损坏库，flock 不跨 virtiofs）。" >&2
    echo "修复：停掉写者——docker compose stop $CONTAINER，或停掉宿主进程（pgrep -fl '$DATA_DIR_CHECKED'）。" >&2
    echo "确认可承担风险后再绕过：ALLOW_DUAL_WRITE=1 $0" >&2
    exit 1
}

if ! command -v docker >/dev/null; then
    _dw_blocked "无法确认写者：本机找不到 docker 命令（未安装或不在 PATH）"
elif ! _dw_names="$(docker ps --format '{{.Names}}')"; then
    _dw_blocked "无法确认写者：docker daemon 不可达（docker ps 执行失败）"
elif printf '%s\n' "$_dw_names" | grep -qxF "$CONTAINER"; then
    _dw_blocked "已发现写者：docker 容器 $CONTAINER 正在运行"
elif command -v podman >/dev/null && podman ps --format '{{.Names}}' | grep -qxF "$CONTAINER"; then
    _dw_blocked "已发现写者：podman 容器 $CONTAINER 正在运行"
elif command -v pgrep >/dev/null && pgrep -fl "$DATA_DIR_CHECKED" >/dev/null; then
    # 宿主直跑进程或换了运行时：按 DATA_DIR 兜底探测同一份数据的写者。
    _dw_blocked "已发现写者：有宿主进程在使用 $DATA_DIR_CHECKED（pgrep 命中）"
fi

if [[ ! -f "$TEMPLATE" ]]; then
    echo "找不到模板: $TEMPLATE" >&2
    exit 1
fi

mkdir -p "$(dirname "$DEST")"
# 用 | 作 sed 分隔符（路径里通常没有 |）；__PROJECT_ROOT__ 只出现在值里。
# LC_ALL=C：模板含中文注释，按字节替换占位符，避免 locale 改坏 UTF-8。
LC_ALL=C sed "s|__PROJECT_ROOT__|$ROOT|g" "$TEMPLATE" > "$DEST"

if ! plutil -lint "$DEST" >/dev/null; then
    echo "渲染后的 plist 非法，已保留现场: $DEST" >&2
    exit 1
fi

# 先卸载旧的（未加载时 bootout 会失败，忽略），再加载新定义。
# bootout 是异步的：立即 bootstrap 会撞上「Input/output error」（旧实例
# 状态还没清理完），小睡重试几次。
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
loaded=1
for _ in 1 2 3 4 5; do
    sleep 1
    if launchctl bootstrap "$DOMAIN" "$DEST" 2>/dev/null; then
        loaded=0
        break
    fi
done
if [[ "$loaded" -ne 0 ]]; then
    echo "bootstrap 失败：launchd 迟迟未释放旧实例，稍后手动重跑本脚本" >&2
    exit 1
fi
echo "已安装并启动: $DEST"
echo "查看状态: launchctl print $DOMAIN/$LABEL | grep -E 'state|pid'"
