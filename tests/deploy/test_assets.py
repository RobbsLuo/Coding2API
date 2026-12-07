"""部署产物静态校验。

本机没有 docker（只有 Apple container，且构建需要 Rosetta），镜像无法本地构建，
因此把「构建必然会失败」的条件固化成静态断言，避免同类问题再次溜过去。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]  # noqa: PTH123 — 部署测试须自证仓库根，勿依赖 helpers
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"
DOCKERIGNORE = ROOT / ".dockerignore"


def _copy_sources(stage: str) -> list[str]:
    """取出某个构建阶段里所有 COPY 的宿主机侧路径。"""
    sources: list[str] = []
    for line in stage.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("COPY "):
            continue
        parts = [p for p in stripped.split()[1:] if not p.startswith("--")]
        if "--from=" in stripped or len(parts) < 2:
            continue
        sources.extend(parts[:-1])
    return sources


def test_dockerfile_is_multi_stage_with_frontend_build():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert text.count("FROM ") >= 2, "前端需要独立构建阶段"
    assert "pnpm exec vite build" in text
    # 前端产物必须从构建阶段取，不能从构建上下文取：
    # web/dist 在 .gitignore 与 .dockerignore 里，CI 全新检出后不存在。
    assert "COPY --from=web /web/dist ./web/dist/" in text
    assert "COPY web/dist/" not in text, "从上下文复制 web/dist 在 CI 必然失败"


def test_web_stage_installs_corepack_before_enabling():
    """Node 25 起不再内置 corepack，必须先 npm 安装再 enable。

    裸 `corepack enable` 在 node:26-alpine 里是 exit 127（command not found），
    compose job 的镜像构建会直接失败。corepack 0.34.x 与 pnpm 11+ 不兼容，
    因此版本固定，不能退化成不带版本号的 `npm install -g corepack`。
    """
    text = DOCKERFILE.read_text(encoding="utf-8")
    stage = text.split("FROM ", 1)[1].split("FROM ", 1)[0]
    # 只看 RUN 指令：注释里也会出现 corepack enable 字样
    runs = [line for line in stage.splitlines() if line.startswith("RUN ")]
    enable_runs = [line for line in runs if "corepack enable" in line]
    assert enable_runs, "web 阶段必须有启用 corepack 的 RUN"
    for line in enable_runs:
        assert "npm install -g corepack@" in line, "必须先 npm 安装 corepack 再 enable"
        assert line.index("npm install -g corepack@") < line.index("corepack enable"), \
            "安装必须在 enable 之前"


@pytest.mark.parametrize("source", [
    "web/package.json", "web/pnpm-lock.yaml", "web/", "pyproject.toml",
    "uv.lock", "README.md", "src/", "scripts/",
])
def test_all_copy_sources_exist_in_repository(source):
    """Dockerfile 的 COPY 源必须真的在仓库里（不是在 .gitignore 里）。"""
    assert (ROOT / source).exists(), f"{source} 不在仓库中，CI 构建会失败"


def test_dockerfile_copy_sources_match_repository():
    """解析 Dockerfile 实际声明的 COPY 源，逐个校验存在性。"""
    runtime = DOCKERFILE.read_text(encoding="utf-8").split("AS runtime", 1)[1]
    for source in _copy_sources(runtime):
        if source.startswith("/"):
            continue
        assert (ROOT / source).exists(), f"COPY {source} 找不到"


def test_dockerignore_keeps_runtime_venv_and_node_modules_out():
    """.venv 与 node_modules 必须排除，否则宿主机产物会覆盖容器内安装。"""
    rules = [line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.strip().startswith("#")]
    assert ".venv/" in rules
    assert "web/node_modules/" in rules
    assert "web/dist/" in rules
    assert "secrets/" in rules and "data/" in rules


def test_dockerignore_keeps_readme_for_uv_sync():
    """pyproject 的 readme 指向 README.md，被排除会让 uv sync 失败。"""
    rules = [line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.strip().startswith("#")]
    assert "*.md" in rules
    assert "!README.md" in rules
    # 排除（negation）必须在通配之后才生效
    assert rules.index("!README.md") > rules.index("*.md")


def test_dockerfile_runs_as_non_root():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^USER (?!root)\S+", text, re.MULTILINE), "必须以非 root 用户运行"


def test_dockerfile_declares_healthcheck():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "HEALTHCHECK" in text and "/health" in text


def test_compose_requires_app_secret():
    text = COMPOSE.read_text(encoding="utf-8")
    # 缺 APP_SECRET 时必须直接失败，而不是用默认值静默启动
    assert "${APP_SECRET:?" in text


def test_compose_mounts_secrets_read_only():
    text = COMPOSE.read_text(encoding="utf-8")
    assert "./secrets:/app/secrets:ro" in text


def test_compose_hardens_container_privileges():
    """最小权限：丢全部 capability、禁提权、限 PID/内存、只读根文件系统。

    应用以非 root（uid 1001）运行、只监听一个端口、不起子进程，不需要任何
    capability；read_only 的前提是**所有可写点都不是根文件系统**：
    data/ 与 secrets/ 是 bind mount，/tmp 由 tmpfs 提供。
    """
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+cap_drop:\s*$", text, re.M)
    assert re.search(r"^\s+- ALL\s*$", text, re.M), "必须 cap_drop: [ALL]"
    assert '"no-new-privileges:true"' in text
    assert re.search(r"^\s+pids_limit: \d+", text, re.M)
    assert re.search(r"^\s+mem_limit: \d+[gm]", text, re.M)
    assert re.search(r"^\s+read_only: true\s*$", text, re.M)
    # read_only 下唯一还需要可写的非挂载点就是 /tmp
    assert re.search(r"^\s+- /tmp:rw", text, re.M), "read_only 必须给 /tmp 一个 tmpfs"
    assert "noexec" in text and "nosuid" in text


def test_compose_publishes_same_port_as_dockerfile():
    dockerfile_port = re.search(r"^EXPOSE (\d+)", DOCKERFILE.read_text(encoding="utf-8"),
                                re.MULTILINE)
    assert dockerfile_port is not None
    assert f":{dockerfile_port.group(1)}" in COMPOSE.read_text(encoding="utf-8")


def test_compose_forwards_every_settings_field():
    """compose 必须透传 config.py 的每个可配置字段。

    compose 的 .env 只用于 ${VAR} 插值，**不会**注入容器：没写进
    environment 的变量在 .env 里设了也无效，而且完全无报错（静默失效）。
    所以这里把两边对一遍，漏一个就抦住。
    """
    config_text = (ROOT / "src" / "config.py").read_text(encoding="utf-8")
    fields = set(re.findall(r"^    ([a-z_]+):[^=\n]*=", config_text, re.MULTILINE))
    # pydantic-settings 默认大小写不敏感，惯例上 env 全大写
    expected = {name.upper() for name in fields}
    compose_text = COMPOSE.read_text(encoding="utf-8")
    forwarded = set(re.findall(r"^\s+([A-Z_]+):", compose_text, re.MULTILINE))
    missing = expected - forwarded
    assert not missing, f"compose 未透传（.env 里设了也不会生效）: {sorted(missing)}"


def test_compose_forwards_port_used_by_entrypoint():
    """HOST/PORT 必须既透传又在入口生效（CMD 不得硬编码地址）。"""
    compose_text = COMPOSE.read_text(encoding="utf-8")
    assert "${PORT" in compose_text
    cmd = re.search(r"^CMD (.+)$", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)
    assert cmd is not None
    # 硬编码 --host/--port 会让 config.py 里的 HOST/PORT 在容器里静默失效
    assert "--host" not in cmd.group(1) and "--port" not in cmd.group(1)


def test_compose_port_follows_through_mapping_and_healthcheck():
    """PORT 同时是「容器内监听端口」与「宿主机映射端口」，三处必须同源。

    曾踩过：`ports` 写成 `"${PORT:-8000}:8000"`（target 写死 8000）而
    `PORT` 又透传进容器当监听端口。设 `PORT=9000` 时应用监听 9000、映射却
    指向 8000、健康检查也打 8000 —— 容器永远不 healthy，且无任何报错线索。
    CI 只跑默认 PORT，所以这个 bug 对 CI 不可见，必须静态盯住。
    """
    text = COMPOSE.read_text(encoding="utf-8")
    # 端口映射两侧都引用 PORT（target 不得写死）
    assert re.search(r"\$\{PORT:-8000\}:\$\{PORT:-8000\}", text), \
        "ports 的 target 必须跟随 PORT，否则非默认 PORT 的部署永远不 healthy"
    # 健康检查必须读容器内的 PORT，而不是写死 8000
    healthcheck = re.search(r"healthcheck:\n(?:.*\n)*?\s+retries: \d+", text)
    assert healthcheck, "compose 缺 healthcheck 段"
    assert "os.environ.get('PORT'" in healthcheck.group(0), \
        "healthcheck 端口必须跟随 PORT"


def test_dockerfile_healthcheck_follows_port_variable():
    """Dockerfile 的 HEALTHCHECK 同样不得写死 8000（`docker run` 路线）。

    compose 会覆盖 healthcheck，但直接用 `docker run` 时用的是镜像里这条；
    写死端口会让 `docker run -e PORT=9000` 的容器永远不 healthy。
    """
    text = DOCKERFILE.read_text(encoding="utf-8")
    healthcheck = re.search(r"HEALTHCHECK[^\n]*\n\s+CMD (.+)", text)
    assert healthcheck, "Dockerfile 缺 HEALTHCHECK 的 CMD"
    command = healthcheck.group(1)
    assert "127.0.0.1:8000" not in command, "Dockerfile 健康检查写死了 8000"
    assert "os.environ.get('PORT'" in command, "Dockerfile 健康检查端口必须跟随 PORT"


def test_compose_forwards_tz():
    """TZ 必须在 compose 透传，否则 .env 里设了也被静默忽略。

    compose 的 .env 只用于 `${}` 插值、**不自动注入容器**；镜像里虽有
    `TZ=Asia/Shanghai` 兜底，但用户改成别的时区时不透传就等于没改。
    """
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+TZ:", text, re.MULTILINE), \
        ".env 里的 TZ 不会被注入容器（compose 未声明该 env）"


def test_compose_declares_host_gateway_for_host_side_proxy():
    """容器内 127.0.0.1 指容器自身，代理跑在宿主时必须能走 host.docker.internal。

    `PROVIDER_PROXIES` 只校验格式、不校验可达，地址写错不会启动失败，只会
    让该渠道全部请求连不上。compose 必须声明 extra_hosts 把宿主暴露进来。
    """
    text = COMPOSE.read_text(encoding="utf-8")
    assert "extra_hosts:" in text, "compose 缺 extra_hosts"
    assert "host.docker.internal:host-gateway" in text, \
        "缺 host.docker.internal 映射，容器无法访问宿主代理"


def test_ci_workflow_paths_match_repository():
    """CI 里用到的路径必须存在，否则 workflow 必然失败。"""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for path in ("src", "tests", "scripts", "web/pnpm-lock.yaml"):
        assert path in workflow
        assert (ROOT / path).exists(), f"CI 引用 {path} 但它不存在"
    # 覆盖率门槛必须保留
    assert "--cov-fail-under=100" in workflow


def test_ci_compose_job_builds_fresh_image_with_admin_user():
    """compose job 必须真跑本次构建的镜像，且用户文件里要有 admin。

    两个坑都曾静默通过：
    * compose 同时写了 `build:` 与 `image:`，`up` 不带 `--build` 时会去
      registry 拉 `image:` 指向的已发布镜像 —— 测的不是本次代码；
    * 引导要求至少一个活跃 admin，而 compose 的 ADMIN_USERNAMES 默认
      `admin`，users.txt 建 `ci` 会直接启动失败。
    """
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "docker compose up -d --build" in workflow, "compose up 必须 --build"
    assert "printf 'admin:" in workflow, "users.txt 必须建 admin 用户"
    assert "printf 'ci:" not in workflow


# -------------------------------------------------─ macOS launchd 部署产物

LAUNCHD_TEMPLATE = ROOT / "deploy" / "launchd" / "com.coding2api.plist"
FRPC_PLIST_TEMPLATE = ROOT / "deploy" / "launchd" / "com.coding2api.frpc.plist"
# 日志路径来自任一个 launchd 模板（本体 / frpc 隧道），由轮转脚本覆盖
LAUNCHD_TEMPLATES = (LAUNCHD_TEMPLATE, FRPC_PLIST_TEMPLATE)
LAUNCHD_AGENTS = Path.home() / "Library" / "LaunchAgents"
BUILD_WEB = ROOT / "scripts" / "build-web.sh"
LAUNCHD_SERVER = ROOT / "scripts" / "launchd-server.sh"


def test_launchd_template_exists_and_is_valid_plist():
    """仓库必须留一份 plist 模板：只放在 ~/Library/LaunchAgents 里不可复现。"""
    import plistlib

    assert LAUNCHD_TEMPLATE.is_file(), "缺少 deploy/launchd 下的 plist 模板"
    with LAUNCHD_TEMPLATE.open("rb") as handle:
        data = plistlib.load(handle)
    assert data["Label"] == "com.coding2api"
    assert data["RunAtLoad"] is True
    # KeepAlive 必须是条件式：SuccessfulExit=false = 只在非零退出时重拉。
    # 无条件 true 会让「另一个实例占用 DATA_DIR」（退出码 2）每 10s 重拉一次。
    keep_alive = data["KeepAlive"]
    assert isinstance(keep_alive, dict), "KeepAlive 应为条件字典，不能无条件重拉"
    assert keep_alive["SuccessfulExit"] is False
    # 日志路径必须与轮转脚本覆盖的一致（改一处漏一处最难查）
    assert data["StandardOutPath"].endswith("logs/launchd.out.log")
    assert data["StandardErrorPath"].endswith("logs/launchd.err.log")


def test_launchd_template_uses_portable_placeholder_not_local_path():
    """部署模板不得写死开发机绝对路径，否则克隆到别处不可用。"""
    text = LAUNCHD_TEMPLATE.read_text(encoding="utf-8")
    assert PROJECT_ROOT_TOKEN in text, "plist 模板应用 __PROJECT_ROOT__ 占位符"
    home_marker = "/" + "Users" + "/"
    assert home_marker not in text, "plist 模板混入了开发机家目录路径"


def test_deploy_templates_contain_no_personal_absolute_paths():
    """全仓库不得混入开发机的个人家目录路径（macOS 的 Users、Linux 的 home）。

    这类路径只在开发机成立，进仓库后别人无法复现；需要绝对路径的场景
    （launchd 不展开环境变量）改用 __PROJECT_ROOT__ 占位符，
    由 scripts/install-*.sh 在安装时渲染。
    """
    import subprocess

    personal_markers = ("/" + "Users" + "/", "/" + "home" + "/")
    try:
        listed = subprocess.run(
            ["git", "ls-files"],
            cwd=ROOT, check=True, capture_output=True, text=True,
        ).stdout.split()
    except (OSError, subprocess.CalledProcessError):  # pragma: no cover - 非 git 检出
        pytest.skip("非 git 检出，跳过")

    offenders = []
    for rel in listed:
        try:
            text = (ROOT / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for marker in personal_markers:
            if marker in text:
                offenders.append(rel)
                break
    assert not offenders, f"仓库混入开发机绝对路径: {offenders}"


def test_launchd_install_script_renders_placeholder():
    """安装脚本必须渲染占位符并写到 LaunchAgents。"""
    script = ROOT / "scripts" / "install-launchd.sh"
    assert script.is_file()
    assert script.stat().st_mode & 0o111, "安装脚本没有执行位"
    body = script.read_text(encoding="utf-8")
    assert PROJECT_ROOT_TOKEN in body, "脚本必须替换 __PROJECT_ROOT__"
    assert "Library/LaunchAgents" in body
    assert "--uninstall" in body


INSTALL_LAUNCHD = ROOT / "scripts" / "install-launchd.sh"
# 安装脚本用到的外部命令：假 docker 用例要精确控制 PATH（CI 的 /usr/bin 有真
# docker），所以只把必要工具链软链进沙箱 bin，其余一概不可见。
_INSTALL_TOOLS = ("grep", "sed", "awk", "mkdir", "dirname", "id", "sleep")


def _run_install_launchd(tmp_path, *, docker=None, env_extra=None, extra_stubs=None,
                         env_file=None, data_dir="__default__", plist_env_dir=None):
    """在沙箱里真跑安装脚本，返回 (CompletedProcess, 目标 plist 路径)。

    `docker=None` 表示 PATH 里没有 docker（模拟未安装）；`docker` 是替身脚本文本。
    launchctl / plutil 也必须用替身：CI 的 ubuntu 没有 launchctl，真跑会 127，
    那样测到的就不是防护分支了。
    """
    import shutil
    import subprocess

    proj = tmp_path / "proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "deploy").mkdir()
    shutil.copytree(ROOT / "deploy" / "launchd", proj / "deploy" / "launchd")
    shutil.copy2(INSTALL_LAUNCHD, proj / "scripts" / "install-launchd.sh")
    if env_file is not None:
        (proj / ".env").write_text(env_file, encoding="utf-8")
    if plist_env_dir is not None:
        # 往模板的 EnvironmentVariables 字典里插一个 DATA_DIR，模拟部署方在 plist 里写死。
        plist = proj / "deploy" / "launchd" / "com.coding2api.plist"
        text = plist.read_text(encoding="utf-8")
        anchor = "    <key>EnvironmentVariables</key>\n    <dict>\n"
        assert anchor in text, "模板结构变了，测试需同步"
        plist.write_text(
            text.replace(
                anchor,
                anchor + "        <key>DATA_DIR</key>\n"
                         f"        <string>{plist_env_dir}</string>\n",
            ),
            encoding="utf-8",
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in _INSTALL_TOOLS:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    stubs = {
        "launchctl": "exit 0",
        "plutil": "exit 0",
        # 宿主写者探测的两路默认「无命中」：pgrep 退出 1 = 没找到，lsof 无输出 = 没找到。
        "pgrep": "exit 1",
        "lsof": "exit 1",
        **(extra_stubs or {}),
    }
    if docker is not None:
        stubs["docker"] = docker
    for name, body in stubs.items():
        if body is None:
            # None = 该命令在 PATH 里不存在（模拟未安装）。
            continue
        stub = bin_dir / name
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": str(bin_dir), **(env_extra or {})}
    # 默认显式传 DATA_DIR（多数用例只关心「探测到哪」）；None = 不设（模拟普通用户，
    # 让脚本去读 .env / plist / 默认值）。
    if data_dir == "__default__":
        env["DATA_DIR"] = str(tmp_path / "data")
    elif data_dir is not None:
        env["DATA_DIR"] = data_dir
    result = subprocess.run(
        ["/bin/bash", str(proj / "scripts" / "install-launchd.sh")],
        capture_output=True, text=True, env=env,
    )
    return result, home / "Library" / "LaunchAgents" / "com.coding2api.plist"


def test_launchd_guard_has_no_swallowed_docker_query():
    """docker 查询失败不得被 2>/dev/null 吞掉（正是 fail-open 的来源）。"""
    body = INSTALL_LAUNCHD.read_text(encoding="utf-8")
    assert "docker ps" in body
    # 逐行检查查询行：任何一行带了 2>/dev/null 都会把「查不了」伪装成「没写者」。
    for line in body.splitlines():
        if "docker ps" in line or "podman ps" in line:
            assert "2>/dev/null" not in line, f"docker/podman 查询吞掉了错误: {line}"
    assert "grep -qxF" in body or "grep -xF" in body, "容器名必须精确等值匹配，不能子串命中"
    # 卸载分支必须先于防护（卸载永远允许），防护必须先于 bootstrap。
    assert body.index("--uninstall") < body.index("docker ps")
    # 主服务（无参数分支）的 bootstrap 在防护之后；文件里更靠前的 bootstrap 属于
    # watchdog 分支，它不写 DATA_DIR，不走这条防护（见下面 _dw_writer_blocked 用例）。
    service_bootstrap = body.rindex("launchctl bootstrap")
    assert body.index("docker ps") < service_bootstrap
    assert body.index("WATCHDOG_MODE") < body.index("docker ps")
    assert INSTALL_LAUNCHD.stat().st_mode & 0o111, "安装脚本没有执行位"


def test_watchdog_branch_bypasses_writer_hit_but_not_fail_closed():
    """查到写者时主服务拒装、看门狗放行；「查不了」两者都 fail-closed。

    看门狗只探容器状态、不写 DATA_DIR，且「容器在跑」是它的常态——
    把写者防护套上去等于让它在部署常态下永远装不上。
    """
    body = INSTALL_LAUNCHD.read_text(encoding="utf-8")
    assert "_dw_writer_blocked()" in body
    assert '[[ "$WATCHDOG_MODE" -eq 1 ]] && return 0' in body
    # 每一个「已发现写者」都必须走可放行的包装，否则看门狗又被拦死。
    for line in body.splitlines():
        if "已发现写者" in line and "_dw_writer_blocked" not in line and "修复" not in line:
            raise AssertionError(f"写者命中未走 _dw_writer_blocked: {line}")
    # 「查不了」的文案全部直连 _dw_blocked，不允许被看门狗分支放行。
    for line in body.splitlines():
        if "无法确认写者" in line:
            assert "_dw_writer_blocked" not in line, f"查不了必须 fail-closed: {line}"


def test_launchd_install_fails_closed_when_docker_missing(tmp_path):
    """查不了（未装 docker）必须拒装，文案与「未发现同名容器」可区分。"""
    result, plist = _run_install_launchd(tmp_path)
    assert result.returncode != 0
    assert "无法确认写者" in result.stderr
    assert "docker 命令" in result.stderr
    assert "已发现写者" not in result.stderr
    assert "未发现写者" not in result.stderr
    assert not plist.exists(), "拒装时不得落盘 plist"


def test_launchd_install_fails_closed_when_daemon_down(tmp_path):
    """docker ps 非 0（daemon 未起）同样 fail-closed，且原因文案不同。"""
    stub = 'echo "Cannot connect to the Docker daemon" >&2\nexit 1'
    result, plist = _run_install_launchd(tmp_path, docker=stub)
    assert result.returncode != 0
    assert "daemon 不可达" in result.stderr
    assert "docker 命令" not in result.stderr, "必须与「命令不存在」分支区分开"
    assert "已发现写者" not in result.stderr
    assert not plist.exists()


def test_launchd_install_refuses_while_container_writer_runs(tmp_path):
    """docker 查到同名容器：拒装，且提示里带容器名与 DATA_DIR。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "coding2api"\necho "other"\nexit 0')
    assert result.returncode != 0
    assert "已发现写者" in result.stderr
    assert "coding2api" in result.stderr
    assert str(tmp_path / "data") in result.stderr
    assert not plist.exists()


def test_launchd_install_proceeds_when_no_writer(tmp_path):
    """查询成功且未命中 → 继续安装，plist really 落盘。"""
    result, plist = _run_install_launchd(tmp_path, docker='echo "other"\nexit 0')
    assert result.returncode == 0, result.stderr
    assert plist.is_file()
    assert str(tmp_path / "proj") in plist.read_text(encoding="utf-8"), \
        "占位符应被渲染成沙箱项目根"


@pytest.mark.parametrize(
    ("env_extra", "names", "refused"),
    [
        # 默认名 coding2api：精确命中才拒装，coding2api-foo 不得误判。
        ({}, "coding2api", True),
        ({}, "coding2api-foo", False),
        # 默认名由 COMPOSE_PROJECT_NAME 推导。
        ({"COMPOSE_PROJECT_NAME": "proj"}, "proj", True),
        ({"COMPOSE_PROJECT_NAME": "proj"}, "coding2api", False),
        # 显式覆盖优先于 COMPOSE_PROJECT_NAME。
        ({"COMPOSE_PROJECT_NAME": "proj", "INSTALL_LAUNCHD_CONTAINER": "my-svc"},
         "my-svc", True),
        ({"COMPOSE_PROJECT_NAME": "proj", "INSTALL_LAUNCHD_CONTAINER": "my-svc"},
         "proj", False),
    ],
)
def test_launchd_install_container_name_matching(tmp_path, env_extra, names, refused):
    """容器名来源与精确等值匹配：名字对不上就装，对得上就拒。"""
    result, plist = _run_install_launchd(
        tmp_path, docker=f'echo "{names}"\nexit 0', env_extra=env_extra)
    if refused:
        assert result.returncode != 0
        assert "已发现写者" in result.stderr
        assert not plist.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert plist.is_file()


@pytest.mark.parametrize(
    "name",
    [
        # docker-compose.yml 刻意不写 container_name，Compose 用「项目名-服务名-序号」。
        "coding2api-coding2api-1",
        "coding2api_coding2api_1",
        "coding2api-other-1",
        "coding2api-coding2api-x",
    ],
)
def test_launchd_install_detects_compose_generated_name(tmp_path, name):
    """真实容器名是 compose 生成名，只认裸名会漏掉写者（fail-open）。"""
    result, plist = _run_install_launchd(
        tmp_path, docker=f'echo "{name}"\nexit 0')
    if name in ("coding2api-coding2api-1", "coding2api_coding2api_1"):
        assert result.returncode != 0, result.stderr
        assert "已发现写者" in result.stderr
        assert name in result.stderr, "报错要带上实际命中的容器名，否则不知道停哪个"
        assert not plist.exists()
    else:
        # 服务名或序号对不上就不算命中（避免误拒别的服务）。
        assert result.returncode == 0, result.stderr
        assert plist.is_file()


def test_launchd_install_detects_compose_name_from_project_env(tmp_path):
    """COMPOSE_PROJECT_NAME 变了，compose 生成名也跟着变。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "proj-coding2api-1"\nexit 0',
        env_extra={"COMPOSE_PROJECT_NAME": "proj"})
    assert result.returncode != 0, result.stderr
    assert "已发现写者" in result.stderr
    assert not plist.exists()


def test_launchd_install_explicit_container_still_detects_compose_name(tmp_path):
    """显式覆盖名只替换「期望名」，不得关掉 compose 生成名识别。

    回归：曾经 `[[ -n "${INSTALL_LAUNCHD_CONTAINER:-}" ]] && return 1` 在覆盖名
    等于默认名时整体关掉生成名匹配，真容器在跑也放行（fail-open）。
    """
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "coding2api-coding2api-1"\nexit 0',
        env_extra={"INSTALL_LAUNCHD_CONTAINER": "coding2api"})
    assert result.returncode != 0, result.stderr
    assert "已发现写者" in result.stderr
    assert "coding2api-coding2api-1" in result.stderr
    assert not plist.exists()

    # 换成别的名字也一样：真实容器在跑就拒装，与期望名叫什么无关。
    result, plist = _run_install_launchd(
        tmp_path / "other", docker='echo "coding2api-coding2api-1"\nexit 0',
        env_extra={"INSTALL_LAUNCHD_CONTAINER": "my-svc"})
    assert result.returncode != 0, result.stderr
    assert "已发现写者" in result.stderr
    assert not plist.exists()


def test_launchd_install_fails_closed_when_podman_query_fails(tmp_path):
    """装了 podman 却查不了 → 拒装，不得当作「没有写者」。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={"podman": 'echo "Cannot connect to Podman" >&2\nexit 125'})
    assert result.returncode != 0, result.stderr
    assert "podman" in result.stderr
    assert "无法确认写者" in result.stderr
    assert "已发现写者" not in result.stderr
    assert not plist.exists()


def test_launchd_install_refuses_when_podman_runs_writer(tmp_path):
    """podman 查到写者（含 compose 生成名）：拒装。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={"podman": 'echo "coding2api-coding2api-1"\nexit 0'})
    assert result.returncode != 0, result.stderr
    assert "podman 容器" in result.stderr
    assert not plist.exists()


def test_launchd_install_refuses_when_host_process_writes_data_dir(tmp_path):
    """docker 无同名容器但宿主进程命令行带 DATA_DIR：同样拒装。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={"pgrep": "exit 0"})
    assert result.returncode != 0
    assert "宿主进程" in result.stderr
    assert not plist.exists()


def test_launchd_install_refuses_when_host_process_holds_data_dir_fd(tmp_path):
    """`DATA_DIR=... python -m src.main` 的 DATA_DIR 不在 argv 里。

    pgrep -f 只匹配命令行，这种形态永远命中不了；必须靠 lsof 看谁打开着
    DATA_DIR 下的文件（含 cwd），否则双写防护仍然 fail-open。
    """
    (tmp_path / "data").mkdir()
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={
            "pgrep": "exit 1",
            "lsof": 'echo "COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF "\n'
                    'echo "Python  1234 user    3w   REG  1,14  4096 0 db"',
        })
    assert result.returncode != 0, result.stderr
    assert "宿主进程" in result.stderr
    assert "lsof" in result.stderr
    assert not plist.exists()


def _probed_dir(tmp_path, **kwargs):
    """真跑脚本，用 lsof 替身把「被探测的目录」写进文件，返回 (结果, 探测到的目录)。"""
    probe = tmp_path / "probed.txt"
    kwargs.setdefault("docker", 'echo "other"\nexit 0')
    kwargs.setdefault("extra_stubs", {"lsof": f'echo "$@" > {probe}\nexit 1'})
    result, plist = _run_install_launchd(tmp_path, **kwargs)
    assert result.returncode == 0, result.stderr
    return result, probe.read_text(encoding="utf-8").split()


def test_launchd_probe_dir_follows_dotenv_data_dir(tmp_path):
    """`.env` 改了 DATA_DIR 时探测必须跟着走，否则双写防护 fail-open（COD-58）。"""
    (tmp_path / "proj" / "customdata").mkdir(parents=True, exist_ok=True)
    _, args = _probed_dir(tmp_path, data_dir=None, env_file="DATA_DIR=./customdata\n")
    assert str(tmp_path / "proj" / "customdata") in args
    assert str(tmp_path / "proj" / "data") not in args


def test_launchd_probe_dir_uses_last_dotenv_data_dir(tmp_path):
    """`.env` 里有多行 DATA_DIR 时取最后一行（服务端 python-dotenv 后行覆盖前行）。

    取第一行会让探测目录与服务真实写入目录脱节，同上一个用例一样是 fail-open。
    """
    (tmp_path / "proj" / "customdata").mkdir(parents=True)
    (tmp_path / "proj" / "stale").mkdir(parents=True)
    _, args = _probed_dir(
        tmp_path, data_dir=None,
        env_file="DATA_DIR=./stale\nDATA_DIR=./customdata\n",
    )
    assert str(tmp_path / "proj" / "customdata") in args
    assert str(tmp_path / "proj" / "stale") not in args


def test_launchd_probe_dir_strips_unquoted_inline_comment(tmp_path):
    """`.env` 未加引号的行内注释必须剥掉（与 python-dotenv 同口径）。

    不剥会把 `./customdata # 说明` 整段当路径，探测目录与服务脱节 → fail-open 重生。
    """
    (tmp_path / "proj" / "customdata").mkdir(parents=True)
    _, args = _probed_dir(
        tmp_path, data_dir=None,
        env_file="DATA_DIR=./customdata   # 说明文字\n",
    )
    assert str(tmp_path / "proj" / "customdata") in args


def test_launchd_probe_dir_keeps_hash_inside_unquoted_value(tmp_path):
    """`#` 前没空白时 dotenv 不剥注释，脚本也不能剥（`./da#ta` 是合法目录名）。"""
    (tmp_path / "proj" / "da#ta").mkdir(parents=True)
    _, args = _probed_dir(tmp_path, data_dir=None, env_file="DATA_DIR=./da#ta\n")
    assert str(tmp_path / "proj" / "da#ta") in args


def test_launchd_probe_dir_normalizes_dot_segments(tmp_path):
    """`DATA_DIR=.` 归一化到项目根，不能变成 `$ROOT/.`（与服务端落盘目录脱节）。"""
    _, args = _probed_dir(tmp_path, data_dir=None, env_file="DATA_DIR=.\n")
    assert str(tmp_path / "proj") in args
    assert all(not a.endswith("/.") for a in args), f"路径里残留了 `.`：{args}"
    assert str(tmp_path / "proj" / "data") not in args


def test_launchd_probe_dir_prefers_explicit_env_over_dotenv(tmp_path):
    """显式 DATA_DIR 与 .env 一致时以显式值为准（同一目录，不报冲突）。"""
    (tmp_path / "proj" / "x").mkdir(parents=True)
    _, args = _probed_dir(
        tmp_path, data_dir=str(tmp_path / "proj" / "x"),
        env_file="DATA_DIR=./x\n",
    )
    assert str(tmp_path / "proj" / "x") in args


def test_launchd_probe_dir_falls_back_to_plist_env(tmp_path):
    """没有 .env / 显式值时读 plist 的 EnvironmentVariables。"""
    (tmp_path / "proj" / "plistdata").mkdir(parents=True)
    _, args = _probed_dir(tmp_path, data_dir=None, plist_env_dir="./plistdata")
    assert str(tmp_path / "proj" / "plistdata") in args


def test_launchd_probe_dir_defaults_to_project_data(tmp_path):
    """三处都没声明才回落到 $ROOT/data。"""
    (tmp_path / "proj" / "data").mkdir(parents=True)
    _, args = _probed_dir(tmp_path, data_dir=None)
    assert str(tmp_path / "proj" / "data") in args


def test_launchd_install_refuses_when_data_dir_conflicts_with_dotenv(tmp_path):
    """显式 DATA_DIR 与 .env 不一致：报错退出（同时带两个路径），不落盘 plist。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        data_dir=str(tmp_path / "x"), env_file="DATA_DIR=./customdata\n")
    assert result.returncode != 0
    assert "DATA_DIR 不一致" in result.stderr
    assert str(tmp_path / "x") in result.stderr
    assert str(tmp_path / "proj" / "customdata") in result.stderr
    assert not plist.exists(), "冲突时不得安装 plist"


def test_launchd_install_refuses_when_explicit_conflicts_with_last_dotenv_line(tmp_path):
    """冲突判定也按 .env 的最后一行 DATA_DIR（与探测同一口径）。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        data_dir=str(tmp_path / "x"),
        env_file="DATA_DIR=./x\nDATA_DIR=./customdata\n")
    assert result.returncode != 0
    assert "DATA_DIR 不一致" in result.stderr
    assert str(tmp_path / "proj" / "customdata") in result.stderr
    assert not plist.exists(), "冲突时不得安装 plist"


def test_launchd_install_refuses_when_plist_conflicts_with_dotenv(tmp_path):
    """plist 声明的 DATA_DIR 与 .env 不一致同样拒装，不静默取其一。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        data_dir=None, env_file="DATA_DIR=./customdata\n",
        plist_env_dir="./plistdata")
    assert result.returncode != 0
    assert "DATA_DIR 不一致" in result.stderr
    assert not plist.exists()


def test_launchd_guard_shares_one_resolved_data_dir():
    """两处探测（pgrep / lsof）必须共用已解析目录，不再有内联默认值。"""
    body = INSTALL_LAUNCHD.read_text(encoding="utf-8")
    assert "${DATA_DIR:-$ROOT/data}" not in body, "硬编码默认值会让探测与实际写入目录脱节"
    assert body.count('"$DATA_DIR_CHECKED"') >= 2, "pgrep 与 lsof 必须引用同一变量"
    assert ".env" in body, "必须读项目根 .env 的 DATA_DIR"


def test_launchd_install_fails_closed_when_no_host_probe_tool(tmp_path):
    """pgrep 与 lsof 都没有 = 查不了宿主写者 → 拒装（不能当作无写者）。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={"pgrep": None, "lsof": None})
    assert result.returncode != 0, result.stderr
    assert "无法确认写者" in result.stderr
    assert "pgrep/lsof" in result.stderr
    assert not plist.exists()


def test_launchd_install_fails_closed_when_pgrep_errors(tmp_path):
    """pgrep 非 0/1（执行失败）同样拒装，与「无命中」区分。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "other"\nexit 0',
        extra_stubs={"pgrep": "exit 3"})
    assert result.returncode != 0, result.stderr
    assert "pgrep 执行失败" in result.stderr
    assert not plist.exists()


def test_launchd_install_allow_dual_write_escape_hatch(tmp_path):
    """ALLOW_DUAL_WRITE=1 是唯一放行口，必须留醒目警告。"""
    result, plist = _run_install_launchd(
        tmp_path, docker='echo "coding2api"\nexit 0',
        env_extra={"ALLOW_DUAL_WRITE": "1"})
    assert result.returncode == 0, result.stderr
    assert "ALLOW_DUAL_WRITE" in result.stderr
    assert "跳过双写检查" in result.stderr
    assert plist.is_file()


def test_launchd_template_starts_via_wrapper_not_bare_uvicorn():
    """入口必须是 wrapper：它负责先构建前端产物。

    后端在 / 直接服务 web/dist，裸 uvicorn 会让首次部署拿到 503
    「管理台前端尚未构建」。
    """
    import plistlib

    with LAUNCHD_TEMPLATE.open("rb") as handle:
        args = plistlib.load(handle)["ProgramArguments"]
    assert args[-1].endswith("scripts/launchd-server.sh"), args
    assert "uvicorn" not in args, "uvicorn 应写在 wrapper 里，便于构建失败时不阻断"


def _shell_code_lines(path: Path) -> str:
    """剥掉 shell 注释行，只留可执行代码。

    断言「脚本里不得出现 uvicorn / --host」时不能连解释性注释一起算：
    注释恰恰要写清「为什么不再用 uvicorn CLI」，那是给后人看的。
    """
    return "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#"))


def test_launchd_server_does_not_hardcode_listen_address():
    """脚本不得硬编码 --host/--port：HOST/PORT 是文档化配置项。

    CLI 参数优先级高于环境变量，写死 --host 127.0.0.1 会让 .env 里的
    HOST 静默失效——本地表现为「局域网 IP 访问不了、只有回环能通」，
    且 curl 本地永远成功，极难定位。走 src.main:run 才是唯一读 .env 的路径。
    """
    code = _shell_code_lines(LAUNCHD_SERVER)
    assert "--host" not in code, "监听地址必须由 src.main:run 从 .env 读取"
    assert "--port" not in code, "监听端口必须由 src.main:run 从 .env 读取"
    assert "python -m src.main" in code, "应走 src.main:run（唯一读 .env 的启动路径）"
    assert "uvicorn" not in code, "改走 src.main:run 后不应再出现 uvicorn CLI"


def test_launchd_server_uses_exec_so_keepalive_tracks_the_real_process():
    """服务进程必须用 exec 替换脚本进程。

    否则 launchd 监管的是 bash，kickstart -k 的 SIGTERM 打到 bash，
    真正的服务进程会变成孤儿继续占着 8000 端口。
    """
    text = LAUNCHD_SERVER.read_text(encoding="utf-8")
    assert re.search(r"^exec ", text, re.MULTILINE), "缺少 exec，信号无法直达服务进程"


def test_launchd_server_does_not_abort_when_build_fails():
    """构建失败不得阻断启动。

    plist 是 KeepAlive + ThrottleInterval=10：若脚本在构建失败时退出，
    launchd 会每 10 秒重拉一次 → 无限循环刷日志、烧 CPU。这里锁定
    「build 结果被判断后继续，而不是 set -e 直接退出」。
    """
    text = LAUNCHD_SERVER.read_text(encoding="utf-8")
    # 不能用 set -e：会让 build-web 的非零退出码直接终止脚本
    assert "set -e" not in text, "wrapper 不能开 set -e，构建失败会中断启动"
    assert "if ! " in text and "build-web.sh" in text


def test_build_web_resolves_pnpm_outside_login_shell():
    """build-web 必须自己解析 node/pnpm 路径。

    launchd 不读 shell rc，PATH 只有 plist 里的系统目录；本机 pnpm 装在
    nvm 下，直接调 `pnpm` 会 command not found。
    """
    text = BUILD_WEB.read_text(encoding="utf-8")
    assert ".nvm" in text, "未处理 nvm：launchd 环境下会找不到 pnpm"
    assert "--frozen-lockfile" in text, "依赖安装必须按 lockfile，与 CI 一致"


def test_build_web_is_executable():
    """两个脚本都必须有执行位，否则 plist 启动会 permission denied。"""
    for script in (BUILD_WEB, LAUNCHD_SERVER):
        assert script.is_file()
        assert script.stat().st_mode & 0o111, f"{script.name} 没有执行位"


# ------------------------------------------------- 探测失败原因的分类

def test_describe_probe_failure_maps_http_status_to_actionable_reason():
    """探测失败原因必须可操作，不能是 Python 类名。

    按基类分派，故 CB / TRAE / Qoder 的 `UpstreamHTTPError` 走同一分支
    （Qoder 此前未被覆盖，401/403 会被误报成 unknown_error）。
    """
    from src.api.admin_credentials import describe_probe_failure
    from src.provider.codebuddy.client import UpstreamHTTPError as CBHTTP
    from src.provider.qoder.client import UpstreamHTTPError as QoderHTTP
    from src.provider.trae.client import UpstreamHTTPError as TraeHTTP

    assert describe_probe_failure(CBHTTP(401, b"")) == "credential_rejected"
    assert describe_probe_failure(CBHTTP(403, b"")) == "credential_rejected"
    assert describe_probe_failure(TraeHTTP(429, b"")) == "rate_limited"
    assert describe_probe_failure(TraeHTTP(503, b"")) == "upstream_unavailable"
    assert describe_probe_failure(TraeHTTP(400, b"")) == "upstream_rejected"
    assert describe_probe_failure(QoderHTTP(401, b"")) == "credential_rejected"
    assert describe_probe_failure(QoderHTTP(400, b"")) == "upstream_rejected"


def test_describe_probe_failure_maps_protocol_violation():
    from src.api.admin_credentials import describe_probe_failure
    from src.provider.base import UpstreamProtocolViolation
    from src.provider.codebuddy.events import (
        UpstreamProtocolViolation as CBViolation,
    )
    from src.provider.qoder.events import (
        UpstreamProtocolViolation as QoderViolation,
    )
    from src.provider.trae.events import UpstreamProtocolViolation as TraeViolation

    assert describe_probe_failure(CBViolation("x")) == "upstream_response_invalid"
    assert describe_probe_failure(TraeViolation("x")) == "upstream_response_invalid"
    assert describe_probe_failure(QoderViolation("x")) == "upstream_response_invalid"
    # 全渠道共用同一基类：新增渠道自动被覆盖
    assert isinstance(QoderViolation("x"), UpstreamProtocolViolation)


def test_describe_probe_failure_maps_transport_errors_to_network_unreachable():
    """连不上渠道（DNS / 连接被拒 / 建连超时）必须区别于「响应超时」。"""
    import httpx

    from src.api.admin_credentials import describe_probe_failure
    from src.provider.base import UpstreamTransportError

    assert describe_probe_failure(httpx.ConnectError("boom")) == "network_unreachable"
    assert describe_probe_failure(httpx.ConnectTimeout("boom")) == "network_unreachable"
    assert describe_probe_failure(UpstreamTransportError("boom")) == "network_unreachable"
    # 已连上但读超时 → 超时（不是「网络不可达」）
    assert describe_probe_failure(httpx.ReadTimeout("boom")) == "upstream_timeout"


def test_describe_probe_failure_handles_timeout_and_unknown():
    from src.api.admin_credentials import describe_probe_failure

    assert describe_probe_failure(TimeoutError()) == "upstream_timeout"
    assert describe_probe_failure(RuntimeError("boom")) == "unknown_error"
    # 任何情况下都不得把类名当 reason
    for error in (RuntimeError("x"), ValueError("y"), KeyError("z")):
        reason = describe_probe_failure(error)
        assert type(error).__name__ not in reason


# ------------------------------------------------------------ 日志轮转

NEWSYSLOG = ROOT / "deploy" / "newsyslog" / "coding2api.conf"
LOGROTATE = ROOT / "deploy" / "logrotate" / "coding2api"
SYSTEMD_UNIT = ROOT / "deploy" / "systemd" / "coding2api.service"
# macOS 截断式轮转：newsyslog 只做 rename，会丢日志（见 scripts/rotate-logs.sh）
ROTATE_SCRIPT = ROOT / "scripts" / "rotate-logs.sh"
INSTALL_ROTATE = ROOT / "scripts" / "install-logrotate.sh"
ROTATE_PLIST = ROOT / "deploy" / "launchd" / "com.coding2api.logrotate.plist"

# 部署模板里的占位符（安装脚本渲染成实际值，见 scripts/install-*.sh）。
# 模板不得写死开发机路径，否则克隆到别处就不可用。
PROJECT_ROOT_TOKEN = "__PROJECT_ROOT__"
LOG_OWNER_TOKEN = "__LOG_OWNER__"


def _render_template(text: str) -> str:
    """按安装脚本的口径替换占位符，供测试还原「安装后」的文件内容。"""
    import grp
    import os
    import pwd

    owner = f"{pwd.getpwuid(os.getuid()).pw_name}:{grp.getgrgid(os.getgid()).gr_name}"
    return text.replace(PROJECT_ROOT_TOKEN, str(ROOT)).replace(LOG_OWNER_TOKEN, owner)



def test_compose_limits_docker_log_growth():
    """json-file 驱动默认无上限，会把宿主磁盘写满——必须显式限额。"""
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+logging:", text, re.M), "compose 缺 logging 段"
    assert "max-size" in text and "max-file" in text
    assert "json-file" in text


def _plist_label(template: Path) -> str:
    """读模板里的 Label（渲染前后不变，无需替换占位符）。"""
    import plistlib

    with template.open("rb") as handle:
        return str(plistlib.load(handle)["Label"])


def test_rotate_script_covers_every_launchd_log_path():
    """轮转脚本必须覆盖 launchd 实际写的每个日志，否则那个文件会无限涨。

    口径：从 launchd 模板取 StandardOutPath / StandardErrorPath，逐个断言
    scripts/rotate-logs.sh 里有对应的文件名。改名一处漏一处是最难查的坑。
    """
    import plistlib

    script = ROTATE_SCRIPT.read_text(encoding="utf-8")
    covered = 0
    for template in LAUNCHD_TEMPLATES:
        with template.open("rb") as handle:
            data = plistlib.load(handle)
        for key in ("StandardOutPath", "StandardErrorPath"):
            path = data.get(key)
            if not path:
                continue
            name = path.rsplit("/", 1)[-1]
            assert name in script, f"rotate-logs.sh 未覆盖 {name}（来自 {template.name}）"
            covered += 1
    assert covered >= 2, "launchd 模板里没有找到日志路径"


def test_rotate_script_uses_truncate_not_rename():
    """macOS 只能截断式轮转：rename 会让进程继续写旧 inode，日志直接丢。

    实测（2026-10-30）：mv app.log app.log.old 后进程仍写 app.log.old，
    新路径文件不存在；newsyslog 的 flags 只有 B C D G J N U Z，没有
    copytruncate。所以本项目自建脚本，必须看到「拷贝 → 压缩 → 截断」的顺序。
    """
    script = ROTATE_SCRIPT.read_text(encoding="utf-8")
    code = _shell_code_lines(ROTATE_SCRIPT)
    # 必须截断当前文件（: > file），不能只 mv/rename
    assert ": > " in code, "缺少截断步骤（rename 会丢日志）"
    assert "cp -p" in code, "缺少拷贝步骤（先归档再截断）"
    assert "bzip2" in code, "缺少压缩步骤"
    # 截断必须晚于压缩成功：否则压缩失败就把未归档的日志清掉了
    assert code.index("bzip2 -f") < code.index(": > "), "截断早于压缩成功"
    # 不得出现 rename 式轮转
    assert "mv " not in code, "不得使用 mv/rename 轮转"
    # 轮转目标目录可覆盖：否则测试会把真实 logs/ 轮转掉
    assert "ROTATE_LOGS_DIR" in script, "缺少 ROTATE_LOGS_DIR 覆盖（测试隔离用）"


def test_rotate_script_avoids_platform_specific_stat():
    """不能依赖 `stat -f %z`：GNU 的 `stat -f` 会**成功**返回文件系统信息。

    CI 在 ubuntu 上真跑本脚本（上面的行为用例），BSD/GNU 差异会直接红。
    这条与 bash 3.2 兼容性同理：脚本本体只服务 macOS，测试却跨平台。
    """
    code = _shell_code_lines(ROTATE_SCRIPT)
    assert "stat -f" not in code, "BSD 专用的 stat -f 在 GNU 上不报错但结果错"
    assert "wc -c" in code, "文件大小用 wc -c（两边行为一致）"


def test_rotate_script_is_bash32_compatible():
    """launchd 用 /bin/bash（macOS 自带 3.2），不能用 mapfile / readarray。"""
    code = _shell_code_lines(ROTATE_SCRIPT)
    assert "mapfile" not in code, "bash 3.2 没有 mapfile"
    assert "readarray" not in code, "bash 3.2 没有 readarray"
    assert "${archives[@]}" not in code, "数组切片在 3.2 上行为不同，用 while read"


def test_rotate_plist_schedules_without_keepalive():
    """定时任务必须跑完即退：KeepAlive 会让它被立刻反复重拉。"""
    import plistlib

    with ROTATE_PLIST.open("rb") as handle:
        data = plistlib.load(handle)
    assert data["Label"] == "com.coding2api.logrotate"
    assert not data.get("KeepAlive"), "轮转是一次性任务，不能 KeepAlive"
    assert data.get("RunAtLoad") is False, "登录时不必立刻轮转（阈值未到）"
    intervals = data.get("StartCalendarInterval")
    assert intervals, "缺少定时触发"
    assert len(intervals) >= 2, "至少两个时点，避免只在一个时段轮转"
    # 走 /bin/bash 而不是 exec 脚本本身：脚本 shebang 用 bash，但显式声明更稳
    assert data["ProgramArguments"][0] == "/bin/bash"
    assert data["ProgramArguments"][-1].endswith("scripts/rotate-logs.sh")


def test_rotate_install_script_renders_placeholder():
    """安装脚本必须渲染 __PROJECT_ROOT__ 并写进 LaunchAgents。"""
    assert INSTALL_ROTATE.is_file()
    assert INSTALL_ROTATE.stat().st_mode & 0o111, "安装脚本没有执行位"
    body = INSTALL_ROTATE.read_text(encoding="utf-8")
    assert PROJECT_ROOT_TOKEN in body
    assert "Library/LaunchAgents" in body
    assert "--uninstall" in body
    assert "launchctl bootstrap" in body and "launchctl bootout" in body


def test_newsyslog_rules_removed():
    """macOS 不再用 newsyslog：它只做 rename，会让服务继续写旧 inode。

    回归护栏——如果有人把 newsyslog 规则加回来，说明又踩回丢日志的坑。
    """
    assert not NEWSYSLOG.exists(), "macOS 侧已改用 scripts/rotate-logs.sh，不应再有 newsyslog 规则"
    assert not (ROOT / "scripts" / "install-newsyslog.sh").exists()


def test_launchd_wrapper_warns_about_installed_newsyslog_copy():
    """本机 /etc 下的残留规则仓库删不掉，启动时必须吼一声。

    仓库侧删干净了（上一用例），但用老脚本装到 /etc 的副本会一直留在本机：
    它继续 rename 轮转 → 日志静默丢失且无任何报错（2026-11-09 扫日志发现
    11-07 15:30~11-08 10:29 整整 19h 空白）。只在启动 stderr 提醒，不阻断启动。
    """
    code = _shell_code_lines(ROOT / "scripts" / "launchd-server.sh")
    assert "/etc/newsyslog.d/coding2api.conf" in code
    assert "sudo rm" in code


def test_rotate_script_actually_rotates_in_isolation(tmp_path):
    """真跑一次：内容归档、当前文件被截断、超额归档被清理。

    **必须用 ROTATE_LOGS_DIR 指到临时目录**：脚本按自身位置解析仓库根，
    在别的 cwd 里跑也照样作用于真实 logs/（这条坑是 2026-10-30 实际踩过的，
    当场轮转掉本机日志并误删了 4 份历史归档）。
    """
    import subprocess

    logs = tmp_path / "logs"
    logs.mkdir()
    payload = "x" * 4096
    (logs / "launchd.err.log").write_text(payload, encoding="utf-8")
    env = {
        **__import__("os").environ,
        "ROTATE_LOGS_DIR": str(logs),
        "ROTATE_MAX_KB": "1",
        "ROTATE_KEEP": "2",
    }
    result = subprocess.run(["bash", str(ROTATE_SCRIPT)], env=env,
                            capture_output=True, text=True, check=True)
    assert "已轮转" in result.stdout
    # 当前文件被截断为空，归档里有完整内容
    assert (logs / "launchd.err.log").read_text(encoding="utf-8") == ""
    archives = list(logs.glob("launchd.err.log.*.bz2"))
    assert len(archives) == 1
    import bz2

    assert bz2.decompress(archives[0].read_bytes()).decode() == payload


def test_rotate_script_dry_run_leaves_files_untouched(tmp_path):
    """--dry-run 只报告，不归档也不截断。"""
    import subprocess

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "launchd.err.log").write_text("y" * 4096, encoding="utf-8")
    env = {
        **__import__("os").environ,
        "ROTATE_LOGS_DIR": str(logs),
        "ROTATE_MAX_KB": "1",
    }
    result = subprocess.run(["bash", str(ROTATE_SCRIPT), "--dry-run"], env=env,
                            capture_output=True, text=True, check=True)
    assert "[dry-run]" in result.stdout
    assert (logs / "launchd.err.log").read_text(encoding="utf-8") == "y" * 4096
    assert not list(logs.glob("*.bz2"))


def test_rotate_script_skips_empty_and_small_files(tmp_path):
    """空文件与未超阈值的文件都不轮转（notifempty / size 语义）。"""
    import subprocess

    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "launchd.err.log").write_text("", encoding="utf-8")
    (logs / "launchd.out.log").write_text("z" * 512, encoding="utf-8")
    env = {
        **__import__("os").environ,
        "ROTATE_LOGS_DIR": str(logs),
        "ROTATE_MAX_KB": "10240",
    }
    subprocess.run(["bash", str(ROTATE_SCRIPT)], env=env,
                   capture_output=True, text=True, check=True)
    assert not list(logs.glob("*.bz2"))


def test_rotate_script_prunes_old_archives(tmp_path):
    """超过 KEEP 的归档按 mtime 倒序清理，只留最近 KEEP 份。"""
    import subprocess
    import time

    logs = tmp_path / "logs"
    logs.mkdir()
    # 先造 3 份旧归档，再触发一次轮转（KEEP=2 → 最后应剩 2 份）
    for index in range(3):
        archive = logs / f"launchd.err.log.2026010{index + 1}-000000.bz2"
        archive.write_bytes(b"old")
        time.sleep(0.01)
    (logs / "launchd.err.log").write_text("w" * 4096, encoding="utf-8")
    env = {
        **__import__("os").environ,
        "ROTATE_LOGS_DIR": str(logs),
        "ROTATE_MAX_KB": "1",
        "ROTATE_KEEP": "2",
    }
    subprocess.run(["bash", str(ROTATE_SCRIPT)], env=env,
                   capture_output=True, text=True, check=True)
    assert len(list(logs.glob("launchd.err.log.*.bz2"))) == 2


def test_rotate_script_rejects_unknown_flag():
    """未知参数直接退 2，避免拼错的 --dryrun 被当成真跑。"""
    import subprocess

    result = subprocess.run(["bash", str(ROTATE_SCRIPT), "--nope"],
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert "未知参数" in result.stderr


def test_systemd_restart_policy_always_restarts_but_is_rate_limited():
    """干净退出也要被拉起（Restart=always），但重启风暴必须被封顶。

    历史上 `KeepAlive=true` / 无条件重拉在「另一实例持锁」时刷了 2377 条
    traceback（2026-09-19~10-17）。所以 always 必须配 StartLimit*：
    超限后进入 failed 停下，而不是每 5s 无限重试。
    """
    text = SYSTEMD_UNIT.read_text(encoding="utf-8")
    assert "Restart=always" in text, "干净退出也应被拉起（launchd 侧 KeepAlive 同口径）"
    assert re.search(r"^StartLimitBurst=\d+$", text, re.M), "always 必须配重启次数上限"
    assert re.search(r"^StartLimitIntervalSec=\d+$", text, re.M)


def test_logrotate_rule_uses_copytruncate():
    """Linux 侧：进程持有 fd（>> 重定向）时 rename 不会让它换文件，必须 copytruncate。"""
    text = LOGROTATE.read_text(encoding="utf-8")
    assert "copytruncate" in text
    assert "rotate " in text and "maxsize" in text
    assert "compress" in text


def test_systemd_unit_sends_logs_to_journal():
    """systemd 路线靠 journald 自带轮转，不需要额外 logrotate 配置。"""
    text = SYSTEMD_UNIT.read_text(encoding="utf-8")
    assert "StandardOutput=journal" in text
    assert "StandardError=journal" in text
    assert "ExecStart=" in text and "src.main" in text
    # 密钥不得写进 unit（systemctl cat 会暴露给所有用户）
    assert "APP_SECRET=" not in text


def test_graceful_shutdown_timeout_consistent_across_entrypoints():
    """停机排空时长必须处处一致，且容器/systemd 窗口 >= 应用侧排空窗口。

    三条启动路径（Docker CMD / launchd → src.main:run、systemd → uvicorn CLI）
    各写一遍同一个数字，最容易漂移；漂移的后果是「本地排空 30s、生产无限等」
    或「应用还在排空就被 SIGKILL、长流统计丢失」。这里把它们对一遍。
    """
    import re as _re

    from src.main import GRACEFUL_SHUTDOWN_SECONDS

    assert GRACEFUL_SHUTDOWN_SECONDS > 0
    # 三条路径（Docker CMD / launchd wrapper / systemd ExecStart）现在统一走
    # src.main:run，排空时长由 run() 内部传入，任何一处再出现 uvicorn CLI
    # 就会让数字分裂，且绕过单实例锁。
    text = SYSTEMD_UNIT.read_text(encoding="utf-8")
    assert "uvicorn" not in text, "systemd 应走 src.main:run（含单实例锁）"
    assert "-m src.main" in text, SYSTEMD_UNIT.name
    launchd = _shell_code_lines(ROOT / "scripts" / "launchd-server.sh")
    assert "uvicorn" not in launchd, "launchd 改走 src.main:run 后不应再出现 uvicorn CLI"
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "src.main" in dockerfile and "uvicorn src.main" not in dockerfile
    # Docker：stop_grace_period 是容器给进程的停机窗口，必须 >= 应用排空窗口
    compose = COMPOSE.read_text(encoding="utf-8")
    grace = _re.search(r"stop_grace_period: (\d+)s", compose)
    assert grace, "compose 缺 stop_grace_period"
    assert int(grace.group(1)) >= GRACEFUL_SHUTDOWN_SECONDS
    # systemd 的 TimeoutStopSec 同理（>= 排空窗口，否则提前 SIGKILL）
    unit = SYSTEMD_UNIT.read_text(encoding="utf-8")
    stop = _re.search(r"TimeoutStopSec=(\d+)", unit)
    assert stop and int(stop.group(1)) >= GRACEFUL_SHUTDOWN_SECONDS
    # launchd 的 ExitTimeOut 同理：默认约 20s，短于排空窗口就会 SIGKILL 长流
    plist = LAUNCHD_TEMPLATE.read_text(encoding="utf-8")
    exit_timeout = _re.search(r"<key>ExitTimeOut</key>\s*<integer>(\d+)</integer>", plist)
    assert exit_timeout, f"{LAUNCHD_TEMPLATE.name} 缺 ExitTimeOut"
    assert int(exit_timeout.group(1)) >= GRACEFUL_SHUTDOWN_SECONDS


def test_rotate_script_preserves_file_owner():
    """截断式轮转用 cp -p：属主/权限跟着归档走，不因轮转变成 root 或丢权限。"""
    code = _shell_code_lines(ROTATE_SCRIPT)
    assert "cp -p" in code, "必须保留属主与权限（cp -p），否则归档属主错乱"


def test_webapp_logging_module_does_not_open_files():
    """应用只写 stderr：不得引入 RotatingFileHandler / FileHandler。

    文件与轮转交给平台（launchd+rotate-logs.sh / systemd+journald / docker json-file）。
    应用自己写文件会与平台轮转争抢同一文件，容器里还会写进镜像层重启即丢。
    """
    src = (ROOT / "src" / "webapp" / "logging.py").read_text(encoding="utf-8")
    assert "RotatingFileHandler" not in src
    assert "FileHandler" not in src
    assert "StreamHandler" in src


def test_version_is_single_sourced_everywhere():
    """版本号必须处处一致：pyproject（真源）/ 前端 / 回落常量 / README / publish 示例。

    此前这些位置各写一遍，升版必漏——`/openapi.json` 会报出与镜像 tag 不同的
    版本，排查问题时误导。这条测试就是防止再漂移。
    """
    import json
    import re
    import tomllib
    from pathlib import Path

    from src.version import FALLBACK_VERSION, app_version

    root = Path(__file__).resolve().parents[2]
    with (root / "pyproject.toml").open("rb") as handle:
        canonical = tomllib.load(handle)["project"]["version"]
    assert app_version() == canonical

    package_json = json.loads((root / "web" / "package.json").read_text(encoding="utf-8"))
    assert package_json["version"] == canonical, "web/package.json 版本未同步"

    assert canonical == FALLBACK_VERSION, "src/version.py 回落值未同步"

    readme = (root / "README.md").read_text(encoding="utf-8")
    pulls = re.findall(r"coding2api:v(\d+\.\d+\.\d+)", readme)
    assert pulls, "README 里找不到带版本的 docker pull 示例"
    assert set(pulls) == {canonical}, "README 的 docker pull 示例版本未同步"

    publish = (root / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    examples = re.findall(r"如 v(\d+\.\d+\.\d+)", publish)
    assert set(examples) == {canonical}, "publish.yml 的示例版本未同步"

    # 源码里不得再出现硬编码的版本号（除了单一版本源自己的回落常量）
    for path in (root / "src").rglob("*.py"):
        if path.name == "version.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert f'version="{canonical}"' not in text, f"{path} 硬编码了版本号"


# ------------------------------------------------- 公网入口（VPS + frp 反向隧道）
#
# 家宽在 CGNAT 后没有可入站地址，公网入口只能由内网侧主动连出建隧道。
# 这组产物把「客户端 --443/TLS--> VPS(nginx) --frp 隧道--> Mac:8000」固化下来，
# 关键不变量在这里锁死：frp 映射端口不得对公网暴露、token 不得内联进配置、
# nginx 必须透传 Host 与 X-Forwarded-Proto、SSE 必须关缓冲。

FRP_DIR = ROOT / "deploy" / "frp"
FRPS_TOML = FRP_DIR / "frps.toml"
FRPC_TOML = FRP_DIR / "frpc.toml"
NGINX_CONF = ROOT / "deploy" / "nginx" / "coding2api.conf"
FRPS_UNIT = ROOT / "deploy" / "systemd" / "frps.service"
FRPC_RUN = ROOT / "scripts" / "frpc-run.sh"
INSTALL_FRPC = ROOT / "scripts" / "install-frpc.sh"

# nginx 的 proxy_read_timeout 必须盖过应用侧非流式聚合上限（config.py 默认 600s），
# 否则长对话会被 nginx 先掐断，表现为客户端 504 而不是应用的超时错误。
MIN_PROXY_READ_TIMEOUT_SECONDS = 600


def _toml_int(text: str, key: str) -> int:
    """取出形如 `key = 123` 的整数值（frp 配置是 TOML，值可能带下划线）。"""
    match = re.search(rf"^\s*{re.escape(key)}\s*=\s*(\d+)\s*$", text, re.M)
    assert match, f"找不到整数配置项 {key}"
    return int(match.group(1))


def test_frps_binds_mapped_port_to_loopback():
    """映射端口必须只监听回环：公网入口是 nginx，明文 8000 不能直接开在公网。

    不设 proxyBindAddr 时 frps 按 bindAddr(0.0.0.0) 绑定，等于绕开 nginx 的
    TLS 与应用自身的 Host 校验，把回源流量摊成明文。
    """
    text = FRPS_TOML.read_text(encoding="utf-8")
    assert re.search(r'^\s*proxyBindAddr\s*=\s*"127\.0\.0\.1"', text, re.M), \
        "frps 的 proxyBindAddr 必须锁到回环"


def test_frps_and_frpc_read_token_from_file_not_inline():
    """token 必须走独立文件：配置文件会被 cp / 备份 / 贴进工单，内联等于随处分发。"""
    for path in (FRPS_TOML, FRPC_TOML):
        text = path.read_text(encoding="utf-8")
        assert re.search(r'^\s*auth\.tokenSource\.type\s*=\s*"file"', text, re.M), \
            f"{path.name} 的 token 必须从文件读"
        assert re.search(r"^\s*auth\.tokenSource\.file\.path\s*=", text, re.M), \
            f"{path.name} 缺少 tokenSource 文件路径"
        # 内联形式 `auth.token = "..."` 一律禁止（tokenSource 不会被误伤：
        # 等号紧跟 token 才是内联）
        assert not re.search(r'^\s*auth\.token\s*=', text, re.M), \
            f"{path.name} 内联了 token"


def test_frps_forces_tls_and_restricts_allowed_remote_ports():
    """隧道跨公网：必须强制 TLS；且只放行约定的那一个远程端口。"""
    text = FRPS_TOML.read_text(encoding="utf-8")
    assert re.search(r"^\s*transport\.tls\.force\s*=\s*true", text, re.M), \
        "frps 必须强制客户端启用 TLS"
    assert re.search(r"^\s*allowPorts\s*=\s*\[", text, re.M), "frps 必须限制可申请的远程端口"
    assert "single = 8000" in text, "allowPorts 应只放行 8000"


def test_frps_dashboard_stays_on_loopback():
    """dashboard 不对公网暴露，也就不需要把密码写进配置文件。"""
    text = FRPS_TOML.read_text(encoding="utf-8")
    assert re.search(r'^\s*webServer\.addr\s*=\s*"127\.0\.0\.1"', text, re.M), \
        "frps dashboard 必须只听回环"
    assert "password" not in text, "dashboard 只听回环时不该在配置里放密码"


def test_frpc_has_no_machine_specific_values():
    """客户端配置必须可直接克隆使用：地址走环境变量模板，token 走文件。"""
    text = FRPC_TOML.read_text(encoding="utf-8")
    assert '{{ .Envs.FRP_SERVER_ADDR }}' in text, "serverAddr 必须用环境变量模板"
    assert '{{ .Envs.FRP_TOKEN_FILE }}' in text, "token 路径必须用环境变量模板"
    # 不得出现写死的地址 / 家目录（拼接以免本文件自身被
    # test_deploy_templates_contain_no_personal_absolute_paths 误伤）
    assert ("/" + "Users" + "/") not in text
    assert ("/" + "home" + "/") not in text


def test_frpc_maps_local_8000_to_remote_8000():
    """回源目标就是本机后端（127.0.0.1:8000），映射端口与 nginx 反代目标一致。"""
    text = FRPC_TOML.read_text(encoding="utf-8")
    assert _toml_int(text, "localPort") == 8000
    assert _toml_int(text, "remotePort") == 8000
    assert re.search(r'^\s*localIP\s*=\s*"127\.0\.0\.1"', text, re.M), \
        "回源必须走回环，不能是 0.0.0.0"
    assert re.search(r'^\s*type\s*=\s*"tcp"', text, re.M), "应使用 tcp 代理"
    # 健康检查打本机存活探针，服务没起来时不在 frps 上挂死映射
    assert "healthCheck" in text and 'path = "/health"' in text


def test_nginx_proxy_target_matches_frp_remote_port():
    """nginx 反代目标必须与 frp 映射端口一致，否则整条链路断在第一跳。"""
    nginx = NGINX_CONF.read_text(encoding="utf-8")
    remote_port = _toml_int(FRPC_TOML.read_text(encoding="utf-8"), "remotePort")
    assert f"proxy_pass http://127.0.0.1:{remote_port};" in nginx, \
        f"nginx 应反代到 127.0.0.1:{remote_port}"


def test_nginx_passes_host_and_forwarded_proto():
    """Host 原样透传（ALLOWED_HOSTS 校验）；XFP 决定会话 Cookie 的 Secure。"""
    text = NGINX_CONF.read_text(encoding="utf-8")
    assert "proxy_set_header Host $host;" in text, "Host 必须原样透传"
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in text, \
        "缺 X-Forwarded-Proto 会让 https 入口下发不带 Secure 的会话 Cookie"
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in text


def test_nginx_disables_buffering_for_sse():
    """聊天是 SSE 长流：不关缓冲会把 token 攒起来一次性吐出。"""
    text = NGINX_CONF.read_text(encoding="utf-8")
    assert "proxy_buffering off;" in text, "SSE 必须关 proxy_buffering"
    assert "proxy_cache off;" in text


def test_nginx_read_timeout_covers_longest_conversation():
    """读超时要盖过应用侧非流式聚合上限，否则长对话被 nginx 先掐断。"""
    text = NGINX_CONF.read_text(encoding="utf-8")
    match = re.search(r"^\s*proxy_read_timeout\s+(\d+)s;", text, re.M)
    assert match, "缺少 proxy_read_timeout"
    assert int(match.group(1)) >= MIN_PROXY_READ_TIMEOUT_SECONDS, \
        f"proxy_read_timeout 需 >= {MIN_PROXY_READ_TIMEOUT_SECONDS}s"


def test_nginx_body_limit_aligns_with_app_middleware():
    """两侧同值才能让超限统一由应用裁决（否则 nginx 先返回 HTML 形状的 413）。"""
    from src.webapp.limits import BACKUP_UPLOAD_LIMIT, DEFAULT_BODY_LIMIT

    text = NGINX_CONF.read_text(encoding="utf-8")
    expected = f"client_max_body_size {DEFAULT_BODY_LIMIT // (1024 * 1024)}m;"
    assert expected in text, f"nginx 上传上限应与应用对齐（{expected}）"
    # 备份恢复是例外：端点 512MB，nginx 必须单独放宽，否则公网入口下永远 413
    backup = f"client_max_body_size {BACKUP_UPLOAD_LIMIT // (1024 * 1024)}m;"
    assert backup in text, f"备份恢复路径的上传上限应与应用对齐（{backup}）"


def test_backup_upload_limit_matches_middleware():
    """端点声明的上限必须真的可达：中间件先裁决，不同值即静默失效。"""
    from src.api.admin_backups import MAX_UPLOAD_BYTES
    from src.webapp.limits import BACKUP_UPLOAD_LIMIT, _body_limit

    assert MAX_UPLOAD_BYTES == BACKUP_UPLOAD_LIMIT
    assert _body_limit("/api/backups/restore") == BACKUP_UPLOAD_LIMIT
    assert _body_limit("/api/backups/restore/") == BACKUP_UPLOAD_LIMIT
    # 其余端点不受影响
    assert _body_limit("/v1/chat/completions") != BACKUP_UPLOAD_LIMIT


def test_nginx_uses_domain_placeholder_not_hardcoded_host():
    """域名是部署期值：模板用占位符，安装时替换，仓库里不留具体域名。"""
    text = NGINX_CONF.read_text(encoding="utf-8")
    assert "__TUNNEL_DOMAIN__" in text, "缺少域名占位符"
    assert text.count("server_name __TUNNEL_DOMAIN__;") == 2, "两个 server 块都要用占位符"


def test_frps_unit_runs_unprivileged_and_hardened():
    """frps 不需要 root（端口都 > 1024）：专用账号 + 只读文件系统。"""
    text = FRPS_UNIT.read_text(encoding="utf-8")
    assert re.search(r"^User=frps$", text, re.M), "frps 应以专用非 root 账号运行"
    assert re.search(r"^ExecStart=/usr/local/bin/frps -c /etc/frp/frps\.toml$", text, re.M)
    assert re.search(r"^NoNewPrivileges=true$", text, re.M)
    assert re.search(r"^ProtectSystem=strict$", text, re.M)
    assert re.search(r"^StandardOutput=journal$", text, re.M), "日志交给 journald"
    # unit 里不放任何密钥：token 走 /etc/frp/frps-token（600，属主 frps），
    # 否则 `systemctl cat frps` 会把密钥暴露给任何用户
    assert not re.search(r"^Environment", text, re.M), "unit 里不得内联环境变量/密钥"


def test_frpc_plist_template_is_valid_and_renders():
    """plist 模板必须合法，且占位符渲染后路径落到项目根内。"""
    import plistlib

    text = FRPC_PLIST_TEMPLATE.read_text(encoding="utf-8")
    assert PROJECT_ROOT_TOKEN in text, "plist 模板必须用 __PROJECT_ROOT__ 占位符"
    assert "__FRP_SERVER_ADDR__" in text, "服务器地址应是占位符"
    assert ("/" + "Users" + "/") not in text, "模板不得写死开发机路径"

    rendered = _render_template(text).replace("__FRP_SERVER_ADDR__", "vps.example.com")
    data = plistlib.loads(rendered.encode("utf-8"))
    assert data["Label"] == "com.coding2api.frpc"
    assert data["EnvironmentVariables"]["FRP_SERVER_ADDR"] == "vps.example.com"
    # token 文件落在项目根的 secrets/ 下（该目录已在 .gitignore 中）
    assert data["EnvironmentVariables"]["FRP_TOKEN_FILE"] == f"{ROOT}/secrets/frpc-token"
    # plist 里只出现 token 的**文件路径**，不出现 token 值本身：launchctl print
    # 会把 plist 原样打印出来，任何内联密钥都等于对同机用户公开。
    env_keys = set(data["EnvironmentVariables"])
    assert not [k for k in env_keys if "TOKEN" in k and k != "FRP_TOKEN_FILE"], \
        "plist 只应注入 token 文件路径，不得注入 token 值"


def test_frpc_plist_writes_logs_covered_by_rotate_script():
    """launchd 写的 frpc 日志必须被轮转脚本覆盖，否则日志无限增长。"""
    plist_text = _render_template(FRPC_PLIST_TEMPLATE.read_text(encoding="utf-8"))
    rotate = ROTATE_SCRIPT.read_text(encoding="utf-8")
    for suffix in ("frpc.out.log", "frpc.err.log"):
        assert f"logs/{suffix}" in plist_text, f"plist 未把日志写到 logs/{suffix}"
        assert suffix in rotate, f"rotate-logs.sh 缺少 logs/{suffix} 的轮转"


def test_frpc_run_resolves_binary_and_execs():
    """wrapper 解析 frpc 位置后 exec（PID 即 frpc），并指向仓库内配置。"""
    text = FRPC_RUN.read_text(encoding="utf-8")
    assert "command -v frpc" in text, "应按 PATH 解析 frpc"
    assert "/opt/homebrew/bin/frpc" in text, "应兜底 Homebrew 前缀"
    assert 'exec "$FRPC_BIN" -c "$CONFIG"' in text, "必须 exec 替换进程"
    assert 'CONFIG="$ROOT/deploy/frp/frpc.toml"' in text
    assert FRPC_RUN.stat().st_mode & 0o111, "wrapper 必须可执行"


def test_install_frpc_renders_placeholders_and_installs_agent():
    """安装脚本：渲染两个占位符 → 写 LaunchAgents → 加载；token 落在 secrets/。"""
    text = INSTALL_FRPC.read_text(encoding="utf-8")
    assert 'LABEL="com.coding2api.frpc"' in text
    assert "__PROJECT_ROOT__" in text and "__FRP_SERVER_ADDR__" in text
    assert 'DEST="$HOME/Library/LaunchAgents/$LABEL.plist"' in text
    assert "launchctl bootstrap" in text and "launchctl bootout" in text
    assert "--uninstall" in text
    assert 'TOKEN_FILE="$ROOT/secrets/frpc-token"' in text
    assert "umask 077" in text, "token 文件必须按 600 落盘"
    assert INSTALL_FRPC.stat().st_mode & 0o111, "安装脚本必须可执行"
    # argv 会进 ps / shell history：--token-stdin 与 FRP_TOKEN 才是推荐路径，
    # --token 保留但必须打弃用警告。
    assert "--token-stdin" in text
    assert "FRP_TOKEN" in text
    assert "已弃用" in text, "--token 必须打弃用警告（argv 泄露）"
    assert "chmod 700" in text, "logs/ 含隧道细节与上游错误正文，必须 0700"


def _run_install_frpc(tmp_path, args, *, stdin="", env_extra=None):
    """在沙箱里跑 install-frpc.sh：假 launchctl/plutil + 私有 HOME。

    脚本会写 secrets/ 与 logs/ 到**仓库根**（= 脚本上一级），所以这里把
    scripts/ 与 deploy/launchd/ 复制进 tmp 沙箱再跑，绝不碰真实仓库。
    """
    import os
    import shutil
    import subprocess

    sandbox = tmp_path / "repo"
    shutil.copytree(ROOT / "scripts", sandbox / "scripts")
    (sandbox / "deploy").mkdir()
    shutil.copytree(ROOT / "deploy" / "launchd", sandbox / "deploy" / "launchd")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name in ("launchctl", "plutil"):
        stub = fake_bin / name
        stub.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)

    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
    }
    env.pop("FRP_TOKEN", None)
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(sandbox / "scripts" / "install-frpc.sh"), *args],
        input=stdin, capture_output=True, text=True, env=env,
    ), sandbox


def test_install_frpc_reads_token_from_stdin(tmp_path):
    """--token-stdin：token 不进 argv，落盘 600。"""
    result, sandbox = _run_install_frpc(
        tmp_path, ["--server", "vps.example.com", "--token-stdin"],
        stdin="tok-from-stdin\n")
    assert result.returncode == 0, result.stderr
    assert "已弃用" not in result.stderr, "--token-stdin 不该触发弃用警告"
    token_file = sandbox / "secrets" / "frpc-token"
    assert token_file.read_text(encoding="utf-8") == "tok-from-stdin"
    assert token_file.stat().st_mode & 0o777 == 0o600


def test_install_frpc_reads_token_from_environment(tmp_path):
    """FRP_TOKEN 环境变量：同样不进 argv。"""
    result, sandbox = _run_install_frpc(
        tmp_path, ["--server", "vps.example.com"],
        env_extra={"FRP_TOKEN": "tok-from-env"})
    assert result.returncode == 0, result.stderr
    assert "已弃用" not in result.stderr
    assert (sandbox / "secrets" / "frpc-token").read_text(encoding="utf-8") == "tok-from-env"


def test_install_frpc_warns_on_argv_token(tmp_path):
    """--token 仍可用，但必须警告 argv 泄露；且不把 token 回显到 stderr。"""
    result, sandbox = _run_install_frpc(
        tmp_path, ["--server", "vps.example.com", "--token", "argv-secret"])
    assert result.returncode == 0, result.stderr
    assert "已弃用" in result.stderr
    assert "argv-secret" not in result.stderr, "警告里不得回显 token 本身"
    assert (sandbox / "secrets" / "frpc-token").read_text(encoding="utf-8") == "argv-secret"


# ------------------------------------------------- 公网部署（Docker + Caddy 自动 HTTPS）
#
# 有公网 IP 的 VPS 用覆盖文件在基础 compose 上叠一个 Caddy 入口：Caddy 终止 TLS、
# 应用端口只绑回环、证书长期落具名卷。这里锁死的是「改了就出事且 CI 不一定报」
# 的不变量：回环绑定（不给明文旁路）、ALLOWED_HOSTS 补回环（否则 healthcheck
# 永远 400 → 应用永远 unhealthy → Caddy 永远不启动）、XFF 覆盖式写入（否则
# 客户端可伪造来源 IP 绕过 Key 的 allowed_ips）、default_sni（否则 IP 字面量
# 客户端握手直接失败）。

PUBLIC_COMPOSE = ROOT / "docker-compose.public.yml"
CADDY_DIR = ROOT / "deploy" / "caddy"
CADDYFILE = CADDY_DIR / "Caddyfile"
CADDYFILE_ACME = CADDY_DIR / "tls_acme.caddyfile"
CADDYFILE_INTERNAL = CADDY_DIR / "tls_internal.caddyfile"


def test_public_compose_needs_compose_tls_override_tag():
    """`!override` 需要 Compose ≥ 2.24；老版本读不懂会直接报错。"""
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert "ports: !override" in text, "替换基础 compose 的端口映射必须用 !override"
    assert "2.24" in text, "依赖的 Compose 最低版本要写在文件头注释里"


def test_public_compose_binds_app_port_to_loopback_only():
    """应用端口只绑 127.0.0.1：绑 0.0.0.0 会留一条明文 http 旁路。

    TRUST_PROXY=true 后直连还能自带伪造的 X-Forwarded-For 绕过 Key 的
    allowed_ips，所以这条旁路必须彻底关掉。
    """
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    # 默认值必须是回环；APP_BIND_ADDR 只给「回源进程不在本机」的场景开口子。
    # 取 `:-` 后的字面量做等值断言：只查子串拦不住「回退值被改成 0.0.0.0」。
    fallbacks = re.findall(r"APP_BIND_ADDR:-([^}\"]+)", text)
    assert fallbacks, "端口映射必须用 ${APP_BIND_ADDR:-<默认地址>} 注入绑定地址"
    assert set(fallbacks) == {"127.0.0.1"}, \
        f"APP_BIND_ADDR 默认回退值必须仍是回环（否则明文 http 旁路回归）: {fallbacks}"
    assert '"${APP_BIND_ADDR:-127.0.0.1}:${PORT:-8000}:${PORT:-8000}"' in text
    assert "${APP_BIND_ADDR:-0.0.0.0}" not in text, "APP_BIND_ADDR 默认值不得是 0.0.0.0"
    bindings = re.findall(r'^\s+-\s+"?([^"\n]*\$\{PORT[^"\n]*)"?$', text, re.MULTILINE)
    assert bindings, "覆盖文件里应有应用端口映射"
    assert not [b for b in bindings if b.startswith("0.0.0.0:")], \
        f"应用端口不得绑 0.0.0.0（明文旁路）: {bindings}"
    # 注释必须把「容器内监听」与「宿主侧暴露」拆成两层写，否则又会出现
    # 「填 LAN IP / 不许 0.0.0.0」与「容器内必须 0.0.0.0」两套互斥口径。
    assert "容器内" in text and "宿主" in text, "注释要点明容器内 / 宿主侧两层"
    assert "cannot assign requested address" in text, "保留 VM 里绑宿主 LAN IP 的实测提醒"


def test_public_compose_trusts_proxy_and_pins_allowed_hosts():
    """HOST/PORT 重心、ALLOWED_HOSTS 必须显式补域名与回环。

    非空即「完全替换」语义：漏掉域名 → 全站 400 invalid host header；
    漏掉 127.0.0.1 → 容器 healthcheck 判 400 → 永远 unhealthy，
    而 Caddy `depends_on: service_healthy` 也就永远不启动。
    """
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert 'TRUST_PROXY: "true"' in text
    assert "HOST: 0.0.0.0" in text
    allowed = re.search(r"^\s+ALLOWED_HOSTS: (.+)$", text, re.MULTILINE)
    assert allowed, "覆盖文件必须显式覆盖 ALLOWED_HOSTS"
    value = allowed.group(1)
    assert "${PUBLIC_DOMAIN:?" in value and "127.0.0.1" in value, value


def test_public_compose_does_not_require_acme_email_for_self_signed_mode():
    """ACME_EMAIL 只在域名模式必填：自签模式（公网 IP）用不到它。

    要求写成 `${ACME_EMAIL:-}`（可空）——写成 `${ACME_EMAIL:?}` 会让「没有域名」
    的部署也必须编一个邮箱，而 tls_internal 片段根本不引用它。
    """
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert "${ACME_EMAIL:-}" in text
    assert "${ACME_EMAIL:?" not in text, "自签模式不该被 ACME_EMAIL 卡住"
    assert "TLS_MODE: ${TLS_MODE:-acme}" in text, "TLS_MODE 默认必须是 acme"


def test_public_compose_requires_public_domain():
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert "${PUBLIC_DOMAIN:?" in text, "缺 PUBLIC_DOMAIN 必须直接失败，不能静默用默认值"


def test_public_compose_pins_trusted_proxies_to_dedicated_subnet():
    """TRUSTED_PROXIES 必须精确到专用子网，不能写 RFC1918 全域。

    写 172.16/12、10/8、192.168/16 等于「任何同网段容器」都被采信：
    src/auth/access.py 对命中白名单的对端直接取 XFF 尾条目，于是谁加入该
    网段就能伪造来源 IP，绕过 Key 的 allowed_ips 与登录限流桶。
    """
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    trusted = re.search(r"^\s+TRUSTED_PROXIES: (.+)$", text, re.MULTILINE)
    assert trusted, "覆盖文件必须显式设置 TRUSTED_PROXIES"
    value = trusted.group(1).strip().strip('"')
    for broad in ("172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8"):
        assert broad not in value, f"TRUSTED_PROXIES 不得含 RFC1918 全域: {broad}"
    assert value.endswith("/24"), f"应精确到单个 /24，实际 {value!r}"
    # 子网必须在 networks.ipam 里钉死，否则 compose 默认网络由 Docker 随机分配
    subnet = re.search(r"^\s+- subnet: ([\d.]+/\d+)$", text, re.MULTILINE)
    assert subnet, "必须用 networks.backend.ipam 固定子网"
    assert subnet.group(1) == value, f"TRUSTED_PROXIES 与 ipam 子网必须一致: {value}"
    # 两个 service 都要接到该网络（否则拿不到该子网内的地址）
    assert text.count("- backend") >= 2


def test_public_compose_hardens_caddy():
    """Caddy 以 root 起但只需绑特权端口：只补 NET_BIND_SERVICE，其余全丢。"""
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+cap_add:\s*$", text, re.M)
    assert "NET_BIND_SERVICE" in text, "绑 80/443 需要该 capability"
    assert re.search(r"^\s+cap_drop:\s*$", text, re.M)
    assert '"no-new-privileges:true"' in text
    assert re.search(r"^\s+mem_limit: \d+[gm]", text, re.M)


def test_public_compose_pins_caddy_image_by_digest():
    """基础镜像必须按 digest 固定（与 Dockerfile 三个 FROM 同口径）。

    只写 tag 时上游重建会静默换掉运行时，构建不可复现。
    """
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    image = re.search(r"^\s+image: (caddy:\S+)$", text, re.MULTILINE)
    assert image, "找不到 caddy 镜像行"
    assert re.search(r"@sha256:[0-9a-f]{64}$", image.group(1)), \
        f"caddy 镜像必须带 digest: {image.group(1)}"


def test_public_compose_mounts_whole_caddy_dir_and_cert_volumes():
    """整个 deploy/caddy 必须挂进去（站点块要按 TLS_MODE import 片段）。"""
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert "./deploy/caddy:/etc/caddy:ro" in text
    assert "caddy_data:/data" in text and "caddy_config:/config" in text
    # 证书落具名卷才不随重建重新签发（撞 Let's Encrypt 每周 5 次限额）
    assert re.search(r"^volumes:\s*$", text, re.MULTILINE)


def test_public_compose_waits_for_healthy_app_and_rotates_caddy_logs():
    text = PUBLIC_COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"coding2api:\s*\n\s+condition: service_healthy", text), \
        "Caddy 必须等应用 healthy，否则预热期持续 502"
    assert 'max-size: "10m"' in text, "Caddy 也要有 json-file 日志上限（默认无上限）"
    assert 'max-file: "5"' in text


def test_caddyfile_hides_metrics_and_streams_sse():
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "@metrics path /metrics" in text and "respond @metrics 404" in text
    assert "flush_interval -1" in text, "不关响应缓冲会让流式首字等到缓冲区满"
    assert "encode zstd gzip" in text


def test_caddyfile_overwrites_forwarded_for_and_proto():
    """客户端可自带伪造的 X-Forwarded-For：必须覆盖式写入单值。"""
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "header_up X-Forwarded-For {http.request.remote.host}" in text
    assert "header_up X-Forwarded-Proto {scheme}" in text


def test_caddyfile_sets_default_sni_for_ip_literal_clients():
    """浏览器 / curl 对 IP 字面量不发 SNI（RFC 6066 只允许主机名）。

    自签模式（站点是公网 IP）没有 default_sni 就选不出证书，客户端只看到
    `tlsv1 alert internal error` ——握手直接失败，不是「证书不受信任」。
    """
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "default_sni {$PUBLIC_DOMAIN}" in text


def test_caddyfile_selects_tls_snippet_by_mode():
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "import /etc/caddy/tls_{$TLS_MODE}.caddyfile" in text


def test_caddy_tls_snippets_cover_both_modes():
    """acme 走 Let's Encrypt、internal 自签；两个片段都要在，且互不越界。"""
    acme = CADDYFILE_ACME.read_text(encoding="utf-8")
    internal = CADDYFILE_INTERNAL.read_text(encoding="utf-8")
    assert "issuer acme" in acme and "email {$ACME_EMAIL}" in acme
    assert "tls internal" in internal
    # 片段只该管 TLS，别把站点级指令也塞进来（两处配置必须同源）
    assert "reverse_proxy" not in acme + internal
    # internal 片段不得引用 ACME_EMAIL：自签模式没配它，引用就会解析失败
    assert "{$ACME_EMAIL}" not in internal


def test_env_example_documents_public_deploy_knobs():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("PUBLIC_DOMAIN=", "ACME_EMAIL=", "TLS_MODE=", "APP_BIND_ADDR=",
                 "PUBLIC_BASE_URL="):
        assert name in text, f".env.example 缺少 {name}"
    # APP_BIND_ADDR 是宿主侧发布地址，示例得能直接抄，且与 README / compose 同口径
    assert "APP_BIND_ADDR=192.168.31.20" in text, ".env.example 应给出宿主网卡 IP 示例"
    assert "APP_BIND_ADDR=0.0.0.0" not in text, "别把宿主侧映射教成 0.0.0.0（明文旁路）"
    assert "容器内" in text, ".env.example 要点明容器内 HOST 由覆盖文件钉成 0.0.0.0"


def test_env_example_app_bind_addr_defaults_to_loopback():
    """`.env.example` 的 APP_BIND_ADDR 示例值必须与部署产物回退值同口径。

    照抄成 0.0.0.0 的话，照着示例填的人就直接开了明文 http 旁路。
    """
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    found = re.findall(r"^APP_BIND_ADDR=(.*)$", text, re.MULTILINE)
    assert found, ".env.example 缺少 APP_BIND_ADDR= 示例"
    assert set(found) == {"127.0.0.1"}, \
        f"APP_BIND_ADDR 示例值必须仍是回环（与 compose 默认值同口径）: {found}"


def test_ci_validates_public_deploy_in_both_tls_modes():
    """CI 必须把两种 TLS 模式都 validate 一遍，否则改了片段 CI 也不会报。"""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "for mode in acme internal" in workflow
    assert 'TLS_MODE="$mode"' in workflow
    assert "-v \"$PWD/deploy/caddy:/etc/caddy:ro\"" in workflow
    assert "TLS_MODE=internal" in workflow, "compose 覆盖文件也要按自签模式拼一遍"


# -------------------------------------------------─ 发布 workflow（publish.yml）
#
# 两个曾经可被利用的口子：dispatch 输入直插 shell（有 dispatch 权限即可注入
# 命令，本 job 带 packages:write）、checkout 不带 ref（可把所选分支 HEAD 打成
# 任意 tag 并覆盖 :latest）。这里锁死修法，防止被「顺手简化」回去。

PUBLISH_WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"


def test_publish_workflow_does_not_interpolate_inputs_into_shell():
    """`${{ inputs.* }}` 不得出现在 run: 脚本里（只允许经 env 传递）。"""
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    assert "${{ inputs.tag }}" in text, "输入仍应经 env 注入"
    assert not re.search(r'^\s*TAG="\$\{\{ inputs\.tag \}\}"', text, re.MULTILINE), \
        "dispatch 输入不得直插 shell 赋值（命令注入）"
    # env 传递 + 引号引用
    assert re.search(r"^\s+TAG: \$\{\{ inputs\.tag \}\}$", text, re.MULTILINE)
    assert '"$TAG"' in text

def test_publish_workflow_validates_tag_format():
    """只接受 vX.Y.Z；白名单校验顺带堵住注入与畸形镜像 tag。"""
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"=~ \^v\[0-9\]\+\\\.\[0-9\]\+\\\.\[0-9\]\+\$", text), \
        "必须用锚定的 vX.Y.Z 正则校验（不能用逐行匹配的 grep）"


def test_publish_workflow_builds_both_architectures():
    """发布镜像必须是多架构 manifest：Apple Silicon 拉 arm64，不走 Rosetta。

    单个 tag 下要同时有 amd64 与 arm64，所以只能一次 buildx 构建 + 一次 push
    （拆两个 job 会让后完成的单架构 push 覆盖 :latest）。arm64 靠 QEMU 模拟，
    因此 setup-qemu 必须排在 buildx 之前，否则 `exec format error`。
    """
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"^\s+platforms: linux/amd64,linux/arm64$", text, re.MULTILINE), \
        "platforms 必须是 linux/amd64,linux/arm64（只有 amd64 会让 M 系机器走 Rosetta）"
    assert re.search(r"^\s+push: true$", text, re.MULTILINE), \
        "必须仍是单次 push（产出 manifest list）"

    qemu = text.find("docker/setup-qemu-action@")
    buildx = text.find("docker/setup-buildx-action@")
    assert qemu != -1, "缺少 setup-qemu-action（arm64 靠 binfmt 模拟构建）"
    assert qemu < buildx, "setup-qemu 必须排在 setup-buildx 之前"
    # 本 job 不申请原生 arm runner
    assert re.search(r"^\s+runs-on: ubuntu-latest$", text, re.MULTILINE)
    assert "runs-on: ubuntu-latest-arm" not in text


def test_publish_workflow_verifies_manifest_has_both_architectures():
    """推完自查 manifest：缺 arm64 会导致静默回落 Rosetta，本地很难发现。"""
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    assert "docker buildx imagetools inspect" in text, "推完必须校验 manifest 列表"
    check = text[text.find("docker buildx imagetools inspect"):]
    assert "linux/$arch" in check and "amd64 arm64" in check, \
        "manifest 校验必须对 amd64 与 arm64 逐项断言"


def test_publish_workflow_checks_out_the_tag_itself():
    """checkout 必须显式 ref 到 tag，否则 dispatch 会检出所选分支的 HEAD。"""
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    start = text.find("- uses: actions/checkout@")
    assert start != -1, "找不到 checkout 步骤"
    # 到下一个步骤（同缩进的 `- uses:` / `- name:`）为止
    following = re.search(r"\n\s{6}- (?:uses|name|run):", text[start + 10:])
    block = text[start:start + 10 + following.start()] if following else text[start:]
    assert "ref: ${{ steps.meta.outputs.tag }}" in block, \
        "checkout 必须检出该 tag 指向的 commit"


def test_ci_audits_dev_dependencies_too():
    """Dockerfile 构建阶段真的执行 devDeps（vite/esbuild），只扫 --prod 有盲区。"""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pnpm audit --prod --audit-level=high" in text, "prod 审计仍须阻断"
    assert "pnpm audit --audit-level=critical" in text, "必须补一步全量审计"
    # 全量审计不阻断：三次失败后告警退出 0
    full = re.search(r"- name: 依赖漏洞（全量含 devDependencies.*?(?=\n\s+- (?:name|run|uses):|\Z)",
                     text, re.DOTALL)
    assert full, "找不到全量审计步骤"
    assert "exit 0" in full.group(0), "devDeps 审计失败只告警，不全红"


def test_logrotate_rule_sets_owner_and_mode():
    """日志含凭证 id 与上游错误正文：轮转后新建的文件必须 0600。"""
    text = LOGROTATE.read_text(encoding="utf-8")
    assert re.search(r"^\s+create 0[67]00 \S+ \S+$", text, re.MULTILINE), \
        "必须 create 0600（否则轮转后回到 0644）"
    assert re.search(r"^\s+su \S+ \S+$", text, re.MULTILINE), "必须 su 指定轮转身份"
    # 与 copytruncate 共存：前者负责拷贝+截断，create 负责重建
    assert "copytruncate" in text


WATCHDOG = ROOT / "scripts" / "watchdog.sh"


def test_watchdog_self_truncates_its_log():
    """logs/ 在 .gitignore 内、不进 /var/log 轮转：脚本必须自己兜底截断。"""
    text = WATCHDOG.read_text(encoding="utf-8")
    assert "WATCHDOG_MAX_LOG_BYTES" in text, "阈值必须可由环境变量覆盖"
    assert "WATCHDOG_KEEP_LOG_LINES" in text, "保留行数必须可由环境变量覆盖"
    assert "5242880" in text, "默认阈值 5 MiB，与 logrotate 的 size 5M 同口径"
    assert "trim_log" in text, "写日志前必须先 trim_log"
    assert "tail -n" in text, "截断只保留末尾若干行"
    assert re.search(r"\bmv -f\b", text), "写临时文件再 mv：原子替换，不丢行不留半行"


def test_logrotate_covers_repo_watchdog_log():
    """logs/watchdog.log 不在 /var/log/coding2api 下，必须单列一段才有人轮转。"""
    text = LOGROTATE.read_text(encoding="utf-8")
    stanza = re.search(
        r"^/\S*/logs/watchdog\.log \{(.*?)^\}", text, re.M | re.S
    )
    assert stanza, "缺少 logs/watchdog.log 的轮转段"
    body = stanza.group(1)
    for keyword in ("copytruncate", "size 5M", "rotate 3", "missingok", "notifempty"):
        assert keyword in body, f"watchdog 段缺 {keyword}"
    # /var/log/coding2api 现有段不受影响
    assert "/var/log/coding2api/*.log {" in text
    assert "daily" in text and "maxsize 10M" in text


def test_nginx_hardening_directives():
    """版本号不泄露、票据关闭、显式现代套件、登录限流。"""
    text = NGINX_CONF.read_text(encoding="utf-8")
    assert "server_tokens off;" in text
    assert "ssl_session_tickets off;" in text
    assert re.search(r"^\s+ssl_ciphers [A-Z0-9:+\-]+;", text, re.MULTILINE), "必须显式 ssl_ciphers"
    # 现代套件：只要 AEAD + PFS，不得留 CBC / RSA 密钥交换
    ciphers = re.search(r"^\s+ssl_ciphers (\S+);", text, re.MULTILINE).group(1)
    assert "ECDHE" in ciphers and "GCM" in ciphers
    assert "CBC" not in ciphers and "3DES" not in ciphers and "AES128-SHA" not in ciphers
    # 登录端点限流 + http 段 zone 的安装说明
    assert "limit_req zone=login burst=5 nodelay;" in text
    assert "limit_req_zone $binary_remote_addr zone=login" in text, \
        "必须在注释里给出 http 段的 zone 声明片段"
    # HSTS 由应用下发（src/webapp/security.py），nginx 不得重复加
    assert "Strict-Transport-Security" not in text


def test_systemd_unit_hardening():
    """umask / 设备 / 地址族 / 内存上限；且不得与 ReadWritePaths 冲突。"""
    text = SYSTEMD_UNIT.read_text(encoding="utf-8")
    assert re.search(r"^UMask=0077$", text, re.M)
    assert re.search(r"^PrivateDevices=true$", text, re.M)
    assert re.search(r"^RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX$", text, re.M)
    assert re.search(r"^MemoryMax=\d+[GM]$", text, re.M)
    # PrivateDevices 不影响文件路径；写权限仍只有 data/
    assert re.search(r"^ReadWritePaths=/opt/coding2api/data$", text, re.M)
    assert re.search(r"^ReadOnlyPaths=/opt/coding2api/secrets$", text, re.M)
