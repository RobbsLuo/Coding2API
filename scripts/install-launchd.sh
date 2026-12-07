#!/usr/bin/env bash
# 安装 macOS launchd 服务（把仓库模板渲染成本机 plist，无需 sudo）。
#
#     ./scripts/install-launchd.sh                      # 渲染 + 安装 + 立即启动
#     ./scripts/install-launchd.sh --uninstall          # 停止并移除
#     ./scripts/install-launchd.sh watchdog             # 装可用性看门狗定时任务
#     ./scripts/install-launchd.sh watchdog --uninstall # 停用并移除看门狗
#
# watchdog 是不落 DB 的旁路巡检（scripts/watchdog.sh），不写 DATA_DIR：
# 它照常走双写防护的探测，但「查到真实写者」对它是放行（容器在跑正是它
# 的常态，也是它要兜底的场景）；「查不了」仍然 fail-closed——它本身就要调
# docker，装上也跑不起来。主服务的口径不变：查到写者一律拒装。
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
# 子命令：watchdog = 可用性看门狗（scripts/watchdog.sh）的定时任务，
# 其余（含无参数）= 主服务。只认这两个 label，其余参数直接报错，
# 免得 `install-launchd.sh wathdog` 这类笔误静默装成主服务。
WATCHDOG_MODE=0
UNINSTALL=0
case "${1:-}" in
    "") ;;
    --uninstall) UNINSTALL=1 ;;
    watchdog)
        WATCHDOG_MODE=1
        [[ "${2:-}" == "--uninstall" ]] && UNINSTALL=1
        ;;
    *)
        echo "未知参数: $1（用法：$0 | $0 --uninstall | $0 watchdog | $0 watchdog --uninstall）" >&2
        exit 2
        ;;
esac

if [[ "$WATCHDOG_MODE" -eq 1 ]]; then
    LABEL="com.coding2api.watchdog"
else
    LABEL="com.coding2api"
fi
# 容器名默认由 Compose 项目名推导（缺省 coding2api），INSTALL_LAUNCHD_CONTAINER
# 可显式覆盖「期望名」。匹配一律用精确等值（grep -xF / -xE），不做子串/前缀匹配。
PROJECT="${COMPOSE_PROJECT_NAME:-coding2api}"
SERVICE="${COMPOSE_SERVICE:-coding2api}"
CONTAINER="${INSTALL_LAUNCHD_CONTAINER:-$PROJECT}"
TEMPLATE="$ROOT/deploy/launchd/$LABEL.plist"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ "$UNINSTALL" -eq 1 ]]; then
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
#
# 探测目录必须与服务真实写入目录一致，否则防护静默 fail-open：服务按项目根 .env
# 的 DATA_DIR 落库（plist 的 WorkingDirectory 是项目根，相对路径按项目根绝对化），
# 而探测原先只看环境变量、缺省即 $ROOT/data。用户改了 .env 的 DATA_DIR 后，
# pgrep/lsof 查的仍是 $ROOT/data，真实写者查不到 → 又变成静默放行。所以先解析出唯一目录，
# 优先级：显式环境/命令行 DATA_DIR > plist EnvironmentVariables 的 DATA_DIR >
# 项目根 .env > 默认 $ROOT/data。.env 逐行读、只认 DATA_DIR 一行，去掉成对引号
# 与未加引号的行内注释（与 python-dotenv 同口径）——不 source 整个文件，
# 避免执行 .env 里的任意命令。
_dw_abs() {
    local p="$1"
    # `.` / `./` / `a/./b` 都归一化掉：路径比较是**字符串**比较，`$ROOT/.`
    # 与 `$ROOT` 不相等会让「同一目录」被误判成冲突（或反之漏判冲突）。
    while [[ "$p" == ./* ]]; do p="${p#./}"; done
    while [[ "$p" == */./* ]]; do p="${p//\/.\//\/}"; done
    while [[ "$p" == */ && "$p" != / ]]; do p="${p%/}"; done
    [[ "$p" == "." || "$p" == "./" ]] && p=""
    if [[ "$p" == /* ]]; then printf '%s' "$p"; elif [[ -z "$p" ]]; then printf '%s' "$ROOT"; else printf '%s' "$ROOT/$p"; fi
}

# 项目根 .env 里的 DATA_DIR（去成对引号）；没声明就输出空。
# 多行 DATA_DIR 取**最后一行**：服务端 pydantic-settings 走 python-dotenv，
# 后出现的键覆盖前面的。取第一行会让探测目录与服务真实写入目录再次脱节
# （fail-open 重生），所以必须与 dotenv 同口径。
_dw_from_dotenv() {
    local line val found=""
    [[ -f "$ROOT/.env" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?DATA_DIR[[:space:]]*=(.*)$ ]] || continue
        val="${BASH_REMATCH[2]}"
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        # 未加引号的行内注释：dotenv 只在 `#` 前有空白时剥注释（`./da#ta` 保留），
        # 不剥就会把 `./customdata # 说明` 整段当路径，探测目录再次与服务脱节。
        val="${val%%[[:space:]]#*}"
        val="${val%"${val##*[![:space:]]}"}"
        case "$val" in
            \"*\") val="${val#\"}"; val="${val%\"}" ;;
            \'*\') val="${val#\'}"; val="${val%\'}" ;;
        esac
        found="$val"
    done < "$ROOT/.env"
    printf '%s' "$found"
}

# 模板 plist 的 EnvironmentVariables 里的 DATA_DIR；没有该键 = 未声明，输出空。
_dw_from_plist() {
    [[ -f "$TEMPLATE" ]] || return 0
    awk '
        /<key>EnvironmentVariables<\/key>/ { inenv = 1; next }
        inenv && /<\/dict>/ { inenv = 0 }
        inenv && /<key>DATA_DIR<\/key>/ {
            if (getline > 0) {
                sub(/^[ \t]*<string>/, ""); sub(/<\/string>[ \t]*$/, ""); print; exit
            }
        }
    ' "$TEMPLATE"
}

# 解析出唯一目录；与 .env 声明冲突时立即报错退出（fail-closed，不静默取其一）。
_dw_resolve_data_dir() {
    local explicit="${DATA_DIR:-}" from_plist from_env chosen declared
    from_plist="$(_dw_from_plist)"
    from_env="$(_dw_from_dotenv)"
    chosen=""
    [[ -n "$explicit" ]] && chosen="$(_dw_abs "$explicit")"
    [[ -n "$chosen" || -z "$from_plist" ]] || chosen="$(_dw_abs "$from_plist")"
    [[ -n "$chosen" || -z "$from_env" ]] || chosen="$(_dw_abs "$from_env")"
    [[ -n "$chosen" ]] || chosen="$ROOT/data"
    if [[ -n "$from_env" ]]; then
        declared="$(_dw_abs "$from_env")"
        if [[ "$declared" != "$chosen" ]]; then
            echo "拒绝安装：DATA_DIR 不一致——显式/plist 解析出 $chosen，项目根 .env 声明 $declared。" >&2
            echo "服务按 .env 落库，探测按另一个目录会漏掉真实写者（双写防护 fail-open）。" >&2
            echo "修复：把两者改成同一目录，或删掉 .env 里的 DATA_DIR（默认 $ROOT/data），再重跑本脚本。" >&2
            exit 1
        fi
    fi
    printf '%s' "$chosen"
}

# pgrep -f 与 lsof +D 两处探测共用这一份已解析目录。
DATA_DIR_CHECKED="$(_dw_resolve_data_dir)"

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
    echo "修复：停掉写者——docker compose stop $CONTAINER，或停掉宿主进程（pgrep -fl '$DATA_DIR_CHECKED' / lsof +D '$DATA_DIR_CHECKED'）。" >&2
    echo "确认可承担风险后再绕过：ALLOW_DUAL_WRITE=1 $0" >&2
    exit 1
}

# 查到真实写者时调用。主服务拒装（宿主 + 容器同时写同一份 SQLite 会毁库），
# 但**看门狗不受限**：它只探容器状态、从不写 DATA_DIR，而「容器在跑」正是它
# 的常态——此时它要做的本来就是什么都不做。若把防护套到它头上，主服务在容器
# 里跑（部署常态）就等于永远装不上看门狗。
# 「查不了」的 fail-closed 仍然对所有分支生效（看门狗要调 docker，查不了也没法跑）。
_dw_writer_blocked() {
    [[ "$WATCHDOG_MODE" -eq 1 ]] && return 0
    _dw_blocked "$1"
}

# 精确等值命中判定：$1 是 `docker/podman ps` 的名字列表。
# 除显式/裸容器名外，还要认 Compose 不写 container_name 时生成的
# 「项目名-服务名-序号」/「项目名_服务名_序号」（docker-compose.yml 刻意去名，
# 实际容器名是 coding2api-coding2api-1）。只认裸名会漏掉真实容器，
# 双写防护照样静默放行——这正是要修的 fail-open。
# 命中时把实际命中的名字写进 _DW_MATCHED，好让报错带上真实容器名
# （真实名是 compose 生成名，只说期望名会让人找不到要停的容器）。
_DW_MATCHED=""
_dw_names_hit() {
    local pat
    _DW_MATCHED="$(printf '%s\n' "$1" | grep -xF -m1 -- "$CONTAINER" || true)"
    [[ -n "$_DW_MATCHED" ]] && return 0
    # compose 生成名**始终**要查：显式覆盖名只替换「期望名」，不能顺手关掉真实
    # 容器的识别——覆盖名与默认名相同时真容器在跑也必须拒装，否则又 fail-open。
    for pat in "${PROJECT//./\\.}-${SERVICE//./\\.}-[0-9]+" \
               "${PROJECT//./\\.}_${SERVICE//./\\.}_[0-9]+"; do
        _DW_MATCHED="$(printf '%s\n' "$1" | grep -xE -m1 -- "$pat" || true)"
        [[ -n "$_DW_MATCHED" ]] && return 0
    done
    return 1
}

if ! command -v docker >/dev/null; then
    _dw_blocked "无法确认写者：本机找不到 docker 命令（未安装或不在 PATH）"
elif ! _dw_names="$(docker ps --format '{{.Names}}')"; then
    _dw_blocked "无法确认写者：docker daemon 不可达（docker ps 执行失败）"
elif _dw_names_hit "$_dw_names"; then
    _dw_writer_blocked "已发现写者：docker 容器 $_DW_MATCHED 正在运行（期望名 $CONTAINER，含 compose 生成名）"
fi

# podman：装了就必须查得到。查询失败不能当成「没有写者」，否则改用 podman
# 写同一 DATA_DIR 时防护静默失效（fail-open）。
if command -v podman >/dev/null; then
    if ! _dw_names="$(podman ps --format '{{.Names}}')"; then
        _dw_blocked "无法确认写者：podman 不可用（podman ps 执行失败）"
    elif _dw_names_hit "$_dw_names"; then
        _dw_writer_blocked "已发现写者：podman 容器 $_DW_MATCHED 正在运行（期望名 $CONTAINER）"
    fi
fi

# 宿主直跑进程或换了运行时：按 DATA_DIR 兜底探测同一份数据的写者。
# 两路都要查，缺一路就会漏：
#   pgrep -f DATA_DIR → 命令行里带 DATA_DIR 的进程；
#   lsof +d/+D DATA_DIR → 持有该目录或目录下文件 fd 的进程（含 cwd）。
# 只查 argv 会漏掉 `DATA_DIR=... python -m src.main`（环境变量不进 argv，
# 正是要防的双写形态），所以 fd/cwd 这一路不能省。
# pgrep 退出 1 = 无命中（正常）；其余非 0 = 查不了，同样拒装。
# lsof 退出码不可靠（有输出时也可能返回 1），只以输出内容为准。
_DW_HOST_HINT=""
_dw_host_writer() {
    local rc=0 out=""
    if ! command -v pgrep >/dev/null && ! command -v lsof >/dev/null; then
        _dw_blocked "无法确认写者：本机找不到 pgrep/lsof，无法探测 $DATA_DIR_CHECKED 的宿主写者"
    fi
    if command -v pgrep >/dev/null; then
        pgrep -f -- "$DATA_DIR_CHECKED" >/dev/null || rc=$?
        if [[ "$rc" -eq 0 ]]; then
            _DW_HOST_HINT="pgrep -f 命中命令行含 $DATA_DIR_CHECKED 的宿主进程"
        elif [[ "$rc" -ne 1 ]]; then
            _dw_blocked "无法确认写者：pgrep 执行失败（退出码 $rc）"
        fi
    fi
    if [[ -z "$_DW_HOST_HINT" ]] && command -v lsof >/dev/null && [[ -d "$DATA_DIR_CHECKED" ]]; then
        out="$(lsof -nP +d "$DATA_DIR_CHECKED" +D "$DATA_DIR_CHECKED" 2>/dev/null || true)"
        if [[ -n "$out" ]]; then
            _DW_HOST_HINT="lsof 命中打开 $DATA_DIR_CHECKED 下文件/目录的宿主进程"
        fi
    fi
    [[ -n "$_DW_HOST_HINT" ]] || return 1
    _dw_writer_blocked "已发现写者：$_DW_HOST_HINT"
}

_dw_host_writer || true

# watchdog 分支：放在双写防护**之后**——容器在跑时主服务属于「查询成功且有写者」，
# 必须走到这里才不会被拒装；看门狗不写 DATA_DIR，防护对它没有意义。
# 只做渲染 + 加载，不重复上面的探测。
if [[ "$WATCHDOG_MODE" -eq 1 ]]; then
    if [[ ! -f "$TEMPLATE" ]]; then
        echo "找不到模板: $TEMPLATE" >&2
        exit 1
    fi
    mkdir -p "$(dirname "$DEST")"
    # LC_ALL=C：模板含中文注释，按字节替换占位符，避免 locale 改坏 UTF-8。
    LC_ALL=C sed "s|__PROJECT_ROOT__|$ROOT|g" "$TEMPLATE" > "$DEST"
    if ! plutil -lint "$DEST" >/dev/null; then
        echo "渲染后的 plist 非法，已保留现场: $DEST" >&2
        exit 1
    fi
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
    # RunAtLoad=false，bootstrap 不会立刻跑一轮；kickstart 一次便于当场验证
    # 渲染结果可用（未加载时 kickstart 失败不影响安装成功）。
    launchctl kickstart "$DOMAIN/$LABEL" 2>/dev/null || true
    echo "已安装并加载看门狗: $DEST（每 30s 跑一次 scripts/watchdog.sh）"
    echo "查看状态: launchctl print $DOMAIN/$LABEL | grep -E 'state|last exit'"
    echo "停用: launchctl bootout $DOMAIN/$LABEL（或 $0 watchdog --uninstall）"
    exit 0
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
