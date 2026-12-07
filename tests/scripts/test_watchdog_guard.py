"""`scripts/watchdog.sh` 的单实例锁、超时与失败分类。

脚本是 bash，测试直接跑真实脚本：把 `docker` 换成临时目录里的 stub（按环境变量
决定 `info`/`ps`/`config`/`image`/`up -d` 的行为），断言日志文案、docker 调用序列
与退出码，不依赖真实 docker daemon。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from tests.helpers.paths import SCRIPTS

WATCHDOG = SCRIPTS / "watchdog.sh"

# docker stub：记录每次调用（STUB_CALLS），其余行为由环境变量驱动。
STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$STUB_CALLS"
if [[ "$1" == "info" ]]; then exit "${STUB_INFO_RC:-0}"; fi
if [[ "$1" == "ps" ]]; then printf '%s' "${STUB_PS_OUT:-}"; exit 0; fi
if [[ "$1" == "image" ]]; then
    [[ "${STUB_IMAGE_MISSING:-0}" == "1" ]] && exit 1
    exit 0
fi
if [[ "$1" == "compose" ]]; then
    case "$*" in
        *" config --images"*) printf '%s\\n' "${STUB_IMAGES:-coding2api-coding2api}"; exit 0 ;;
        *" config -q"*) exit "${STUB_CONFIG_RC:-0}" ;;
        *" up -d --build"*)
            [[ -n "${STUB_BUILD_CMD:-}" ]] && eval "$STUB_BUILD_CMD"
            exit "${STUB_BUILD_RC:-0}"
            ;;
        *" up -d"*)
            [[ -n "${STUB_UP_CMD:-}" ]] && eval "$STUB_UP_CMD"
            exit "${STUB_UP_RC:-0}"
            ;;
    esac
fi
exit 0
"""


def _repo(tmp_path: Path) -> Path:
    """搭一个假仓库根：脚本 + compose 文件 + docker stub + 已过宽限期的计时文件。"""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "logs").mkdir()
    (root / "data").mkdir()
    (root / "scripts" / "watchdog.sh").write_text(WATCHDOG.read_text(encoding="utf-8"))
    (root / "docker-compose.yml").write_text("", encoding="utf-8")
    (root / "docker-compose.public.yml").write_text("", encoding="utf-8")
    (root / "bin").mkdir()
    stub = root / "bin" / "docker"
    stub.write_text(STUB, encoding="utf-8")
    stub.chmod(0o755)
    # 计时文件时间戳取远古，让脚本越过 GRACE_SECONDS 走到 up -d 分支
    (root / "data" / ".watchdog-down-since").write_text("1", encoding="utf-8")
    return root


def _env(root: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_CALLS": str(root / "calls.txt"),
        "WATCHDOG_UP_TIMEOUT": "10",
    }
    env.update(extra)
    return env


def _cmd(root: Path) -> list[str]:
    return ["bash", str(root / "scripts" / "watchdog.sh")]


def _run(root: Path, env: dict[str, str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _cmd(root), cwd=root, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )


def _log(root: Path) -> str:
    path = root / "logs" / "watchdog.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _calls(root: Path) -> list[str]:
    path = root / "calls.txt"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _no_flock_env(root: Path, **extra: str) -> dict[str, str]:
    """只暴露必要命令的 PATH：既没有 flock(1) 也没有 timeout(1)，走两处兜底实现。"""
    minbin = root / "minbin"
    minbin.mkdir(exist_ok=True)
    for name in (
        "bash",
        "cat",
        "date",
        "dirname",
        "env",
        "grep",
        "mkdir",
        "printf",
        "rm",
        "sed",
        "sleep",
        "tail",
        "tr",
        "wc",
    ):
        target = shutil.which(name)
        assert target is not None, name
        (minbin / name).symlink_to(target)
    # docker 用同一个 stub（不能落到真 docker：daemon 是否在跑不由本测试控制）
    (minbin / "docker").symlink_to(root / "bin" / "docker")
    env = _env(root, **extra)
    env["PATH"] = str(minbin)
    return env


def test_bash_syntax_ok(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    proc = subprocess.run(
        ["bash", "-n", str(root / "scripts" / "watchdog.sh")], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr


def test_second_instance_skips_while_first_holds_lock(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    first = subprocess.Popen(
        _cmd(root),
        cwd=root,
        env=_env(root, STUB_UP_CMD="sleep 3"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            if any("up -d" in call for call in _calls(root)):
                break
            time.sleep(0.05)
        started = time.time()
        second = _run(root, _env(root), timeout=10)
        elapsed = time.time() - started
    finally:
        first.wait(timeout=30)

    assert second.returncode == 0
    assert elapsed < 2.0
    assert "已有实例在运行，跳过本轮" in _log(root)
    assert sum("up -d" in call for call in _calls(root)) == 1


def test_up_timeout_aborts_round(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    started = time.time()
    proc = _run(
        root,
        _env(root, WATCHDOG_UP_TIMEOUT="1", STUB_UP_CMD="sleep 30"),
        timeout=30,
    )
    elapsed = time.time() - started

    assert proc.returncode != 0
    assert elapsed < 20
    assert "up -d 超时" in _log(root)
    assert not any("--build" in call for call in _calls(root))
    # 锁已释放：下一轮还能进来（flock 分支靠 fd 关闭，兜底分支靠 trap）
    assert _run(root, _env(root), timeout=30).returncode == 0


def test_missing_image_triggers_single_build_retry(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    proc = _run(root, _env(root, STUB_UP_RC="1", STUB_IMAGE_MISSING="1"))

    assert proc.returncode == 0
    log = _log(root)
    assert "镜像缺失" in log
    assert "拉起成功（--build 重试）" in log
    assert sum("up -d --build" in call for call in _calls(root)) == 1
    assert not (root / "data" / ".watchdog-down-since").exists()


def test_non_image_failure_does_not_build(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    proc = _run(root, _env(root, STUB_UP_RC="3", STUB_IMAGE_MISSING="0"))

    assert proc.returncode == 1
    log = _log(root)
    assert "拉起失败（退出码 3）" in log
    assert "非镜像缺失" in log
    assert not any("--build" in call for call in _calls(root))


def test_config_error_skips_up_and_build(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    proc = _run(root, _env(root, STUB_CONFIG_RC="1"))

    assert proc.returncode == 1
    assert "配置错误" in _log(root)
    assert not any("up -d" in call for call in _calls(root))


def test_healthy_rounds_never_build(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    for _ in range(3):
        proc = _run(root, _env(root, STUB_PS_OUT="coding2api-1"))
        assert proc.returncode == 0

    assert not any("up -d" in call for call in _calls(root))
    assert not any("--build" in call for call in _calls(root))
    # 容器在跑：计时文件被清掉
    assert not (root / "data" / ".watchdog-down-since").exists()


def test_fallback_lock_skips_when_holder_alive(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    lock_dir = root / "scripts" / ".watchdog.lock.d"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(os.getpid()), encoding="utf-8")

    proc = _run(root, _no_flock_env(root), timeout=30)

    assert proc.returncode == 0
    assert "已有实例在运行，跳过本轮" in _log(root)
    assert not any("up -d" in call for call in _calls(root))
    # 别人持有的锁不能被删
    assert lock_dir.exists()


def test_fallback_lock_reclaims_stale_holder(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    dead = subprocess.Popen(["true"])
    dead.wait()
    lock_dir = root / "scripts" / ".watchdog.lock.d"
    lock_dir.mkdir()
    (lock_dir / "pid").write_text(str(dead.pid), encoding="utf-8")

    proc = _run(root, _no_flock_env(root), timeout=30)

    assert proc.returncode == 0
    assert "拉起成功" in _log(root)
    assert any("up -d" in call for call in _calls(root))
    assert not lock_dir.exists()


def test_fallback_timeout_kills_process_group(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    started = time.time()
    proc = _run(
        root,
        _no_flock_env(root, WATCHDOG_UP_TIMEOUT="1", STUB_UP_CMD="sleep 30"),
        timeout=30,
    )
    elapsed = time.time() - started

    assert proc.returncode == 124
    assert elapsed < 20
    assert "up -d 超时" in _log(root)
