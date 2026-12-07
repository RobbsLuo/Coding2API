"""`scripts/install-launchd.sh watchdog` 分支与 watchdog plist 模板的路由契约。

CO D-132：文档已把 `com.coding2api.watchdog` 写成既有能力（停用命令是
`launchctl bootout gui/$(id -u)/com.coding2api.watchdog`），但模板与安装分支
都不存在，照文档装不了也停不了。这里把「文件在、label 对得上、能装能卸、
笔误不静默降级」固化成断言。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # noqa: PTH123 — 部署测试须自证仓库根
INSTALL = ROOT / "scripts" / "install-launchd.sh"
PLIST = ROOT / "deploy" / "launchd" / "com.coding2api.watchdog.plist"
WATCHDOG = ROOT / "scripts" / "watchdog.sh"
LABEL = "com.coding2api.watchdog"

# 脚本用到的外部命令：只把必要工具链软链进沙箱 bin，宿主的 docker /
# launchctl 一概不可见，避免 CI（ubuntu）与本机（macOS）行为分叉。
_TOOLS = ("grep", "sed", "awk", "mkdir", "dirname", "id", "sleep", "rm", "cat")


def _sandbox(
    tmp_path: Path,
    stub_script: str = "exit 0",
    docker: str | None = 'echo "other"\nexit 0',
) -> tuple[Path, Path, Path]:
    """建沙箱仓库，返回 (proj, bin_dir, launchctl 调用记录文件)。

    `docker` 缺省是一个「没查到 coding2api 容器」的替身（查询成功且无写者）；
    None = PATH 里没有 docker，模拟未安装。
    """
    proj = tmp_path / "proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "deploy").mkdir()
    shutil.copytree(ROOT / "deploy" / "launchd", proj / "deploy" / "launchd")
    shutil.copy2(INSTALL, proj / "scripts" / "install-launchd.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in _TOOLS:
        (bin_dir / tool).symlink_to(shutil.which(tool))
    calls = tmp_path / "launchctl.calls"
    calls.write_text("", encoding="utf-8")
    stubs = {
        # 记录每次调用的 argv，用于断言 bootout → bootstrap → kickstart 顺序。
        "launchctl": f'echo "$*" >>"{calls}"\n{stub_script}',
        "plutil": "exit 0",
        # 宿主写者探测两路「无命中」：pgrep 退出 1 = 没找到，lsof 无输出 = 没找到。
        "pgrep": "exit 1",
        "lsof": "exit 1",
    }
    if docker is not None:
        stubs["docker"] = docker
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)

    (tmp_path / "home").mkdir()
    return proj, bin_dir, calls


def _run(
    tmp_path: Path, *args: str, stub_script: str = "exit 0",
    docker: str | None = 'echo "other"\nexit 0',
) -> subprocess.CompletedProcess:
    proj, bin_dir, _ = _sandbox(tmp_path, stub_script, docker)
    env = {"HOME": str(tmp_path / "home"), "PATH": str(bin_dir)}
    return subprocess.run(
        ["/bin/bash", str(proj / "scripts" / "install-launchd.sh"), *args],
        capture_output=True, text=True, env=env, check=False,
    )


def test_watchdog_plist_template_is_valid_and_matches_docs():
    """Label / 间隔 / 日志落点必须与文档一致（文档写死的停用命令按 label 逐字匹配）。"""
    import plistlib

    assert PLIST.is_file(), "缺少 deploy/launchd/com.coding2api.watchdog.plist"
    with PLIST.open("rb") as handle:
        data = plistlib.load(handle)
    assert data["Label"] == LABEL
    assert data["ProgramArguments"][-1] == "__PROJECT_ROOT__/scripts/watchdog.sh"
    assert data["WorkingDirectory"] == "__PROJECT_ROOT__"
    # 与 scripts/watchdog.sh 的 GRACE_SECONDS=90 配套：间隔必须小于宽限期。
    assert data["StartInterval"] == 30
    assert data["RunAtLoad"] is False, "开机即触发一轮会打扰主服务冷启动"
    assert data["StandardOutPath"] == data["StandardErrorPath"]
    assert data["StandardOutPath"].endswith("logs/watchdog.log")
    assert str(ROOT) not in PLIST.read_text(encoding="utf-8"), "模板不许写死本机路径"


def test_watchdog_script_and_plist_agree_on_label_and_interval():
    """脚本顶部注释声称的调用方（label + StartInterval）不能与 plist 脱节。"""
    body = WATCHDOG.read_text(encoding="utf-8")
    assert LABEL in body
    assert "StartInterval=30" in body


def test_install_watchdog_renders_plist_and_loads(tmp_path):
    """沙箱里真跑：渲染占位符 → 落盘 → bootout 后 bootstrap → kickstart。"""
    result = _run(tmp_path, "watchdog")
    assert result.returncode == 0, result.stderr
    dest = tmp_path / "home" / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    assert dest.is_file(), "watchdog 分支必须把 plist 写到 LaunchAgents"
    rendered = dest.read_text(encoding="utf-8")
    assert "__PROJECT_ROOT__" not in rendered, "占位符必须被渲染"
    assert str(tmp_path / "proj") in rendered
    domain = f"gui/{os.getuid()}"
    calls = (tmp_path / "launchctl.calls").read_text(encoding="utf-8").splitlines()
    assert f"bootout {domain}/{LABEL}" in calls
    assert f"bootstrap {domain} {dest}" in calls
    assert f"kickstart {domain}/{LABEL}" in calls
    assert calls.index(f"bootout {domain}/{LABEL}") < calls.index(f"bootstrap {domain} {dest}")
    assert f"bootout {domain}/{LABEL}" in result.stdout


def test_install_watchdog_allowed_while_container_runs(tmp_path):
    """容器在跑 = 看门狗的常态：查到写者也不得拒装。

    看门狗只探容器状态、不写 DATA_DIR，把主服务的双写防护套上去等于
    让它在部署常态（容器在跑）下永远装不上。
    """
    result = _run(tmp_path, "watchdog", docker='echo "coding2api"\nexit 0')
    assert result.returncode == 0, result.stderr
    assert "已发现写者" not in result.stderr
    dest = tmp_path / "home" / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    assert dest.is_file()


def test_install_service_still_refuses_while_container_runs(tmp_path):
    """同一条件（容器在跑）下主服务仍必须拒装：分支放行不能扩散。"""
    result = _run(tmp_path, docker='echo "coding2api"\nexit 0')
    assert result.returncode != 0
    assert "已发现写者" in result.stderr
    assert not (tmp_path / "home" / "Library" / "LaunchAgents").exists()


def test_install_watchdog_still_fails_closed_without_docker(tmp_path):
    """「查不了」不因看门狗放行：它本身就要调 docker，装上也跑不起来。"""
    result = _run(tmp_path, "watchdog", docker=None)
    assert result.returncode != 0
    assert "无法确认写者" in result.stderr
    assert not (tmp_path / "home" / "Library" / "LaunchAgents").exists()


def test_install_watchdog_is_idempotent(tmp_path):
    """重复执行不报未知 label，且每次都先 bootout 再 bootstrap。"""
    proj, bin_dir, calls = _sandbox(tmp_path)
    env = {"HOME": str(tmp_path / "home"), "PATH": str(bin_dir)}
    argv = ["/bin/bash", str(proj / "scripts" / "install-launchd.sh"), "watchdog"]
    for _ in range(2):
        result = subprocess.run(argv, capture_output=True, text=True, env=env, check=False)
        assert result.returncode == 0, result.stderr
    calls_text = calls.read_text(encoding="utf-8")
    assert calls_text.count("bootstrap gui/") == 2
    assert calls_text.count(f"/{LABEL}") >= 2


def test_install_watchdog_uninstall_removes_plist(tmp_path):
    """`watchdog --uninstall` 与文档的 bootout 命令等价，且不移除主服务。"""
    proj, bin_dir, calls = _sandbox(tmp_path)
    env = {"HOME": str(tmp_path / "home"), "PATH": str(bin_dir)}
    dest = tmp_path / "home" / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    dest.parent.mkdir(parents=True)
    dest.write_text("x", encoding="utf-8")
    result = subprocess.run(
        ["/bin/bash", str(proj / "scripts" / "install-launchd.sh"), "watchdog", "--uninstall"],
        capture_output=True, text=True, env=env, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not dest.exists()
    assert "bootout gui/" in calls.read_text(encoding="utf-8")
    # 卸载只针对该 label：主服务 plist 不在这个分支的处理范围内
    assert f"bootout gui/{os.getuid()}/{LABEL}" in calls.read_text(encoding="utf-8")
    main_plist = tmp_path / "home" / "Library" / "LaunchAgents" / "com.coding2api.plist"
    assert not main_plist.exists()


def test_install_rejects_unknown_label(tmp_path):
    """笔误（如 wathdog）必须报错，不能静默装成主服务。"""
    result = _run(tmp_path, "wathdog")
    assert result.returncode == 2
    assert "未知参数" in result.stderr
    assert not (tmp_path / "home" / "Library" / "LaunchAgents").exists()


def test_install_watchdog_reports_bootstrap_failure(tmp_path):
    """launchd 迟迟不释放旧实例时报错退出，而不是假装装好了。"""
    result = _run(tmp_path, "watchdog", stub_script="exit 1")
    assert result.returncode != 0
    assert "bootstrap 失败" in result.stderr
