"""启动前自检（doctor）的纯函数实现。

**为什么需要**（issue #47）：能回答「起没起来」的只有 `/healthz`，而真正把部署
卡死的场景全都发生在服务起来之前，报错点离病根很远：

- 端口落在系统保留段 → uvicorn 绑定失败，launchd / 计划任务把它变成刷屏循环
  （见 `src/instance_lock.py` 记的 2377 次 `[Errno 48]`）；
- `APP_SECRET` 缺失或被换过 → 凭证解密失败，对外表现是「所有凭证都不可用」；
- `web/dist` 未构建或落后一个 release → 管理台白屏，而 `/healthz` 仍是 200；
- 库的 `user_version` 落后 `SCHEMA_VERSION` → 迁移在 lifespan 里跑，起不来时
  看不出卡在哪一列。

本模块只做**只读**检查：不启服务、不迁移、不写 `runtime_settings`、不落凭证
明文。`scripts/doctor.py` 负责排版与退出码，这里保持可被 lifespan 复用的纯函数
形态（每项返回 `Check`，不抛异常）。
"""

from __future__ import annotations

import errno
import ipaddress
import os
import re
import socket
import sqlite3
import ssl
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import httpx

from .auth.access import split_entries
from .config import Settings, public_base_url_problem, trusted_proxies_problem
from .db.crypto import CredentialCipher
from .db.migrate import (
    _MIGRATION_COLUMN_DROPS,
    _MIGRATION_COLUMNS,
    _MIGRATION_DROPS,
    _MIGRATION_INDEX_DROPS,
    _MIGRATION_INDEXES,
    SCHEMA_VERSION,
)
from .netaddr import is_loopback_host
from .security.private_files import check_private
from .webapp.security import host_allowed

#: 结果状态。PASS/WARN/FAIL 三态：WARN 是「能跑但该看一眼」，FAIL 才该拦门禁。
PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"

#: 前端入口文件里需要校验存在的资源后缀（Vite 产物只有 js/css 走 hash 命名）。
_ASSET_SUFFIXES = (".js", ".css")

#: 上游连通性探测的超时（秒）。部署自检不该因为一条慢上游卡住整体。
PROBE_TIMEOUT = 5.0


@dataclass(frozen=True)
class Check:
    """单项检查结果。`name` 只用于展示，`detail` 说清「怎么了 + 怎么修」。"""

    name: str
    status: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        """是否没有 FAIL（WARN 不影响门禁）。"""
        return self.status != FAIL


def check_python(version: tuple[int, int, int]) -> Check:
    """Python >= 3.12（`pyproject` 的 requires-python 与 CI 一致）。"""
    if version >= (3, 12):
        return Check("Python 版本", PASS, f"{version[0]}.{version[1]}.{version[2]}")
    return Check("Python 版本", FAIL,
                 f"{version[0]}.{version[1]}.{version[2]} 过低，需要 >= 3.12")


def check_dependencies(
    importer: Callable[[str], object] | None = None,
) -> Check:
    """关键依赖可 import（fastapi / httpx / cryptography）。

    只 import 不初始化：不建连接、不读配置，保证「依赖坏了」与「配置坏了」
    两个问题不会被混成一条。
    """
    import importlib

    load = importer or importlib.import_module
    missing: list[str] = []
    for name in ("fastapi", "httpx", "cryptography"):
        try:
            load(name)
        except Exception:  # noqa: BLE001 - 任何导入失败都算依赖不可用
            missing.append(name)
    if missing:
        return Check("关键依赖", FAIL,
                     f"导入失败: {', '.join(missing)}（重新执行 `uv sync`）")
    return Check("关键依赖", PASS, "fastapi / httpx / cryptography 可用")


def check_app_secret(settings: Settings) -> Check:
    """`APP_SECRET` 存在且能通过真实的弱密钥口径（复用 `CredentialCipher`）。

    不复制判定逻辑：长度 / 低熵 / 已知占位值的规则只有一份，doctor 报「过」
    必须等于服务启动时也「过」，否则自检会给出虚假的安全感。
    """
    secret = settings.app_secret
    if not secret:
        return Check("APP_SECRET", FAIL,
                     "未配置；凭证加密与会话签名都依赖它（生成："
                     "python -c \"import secrets; print(secrets.token_urlsafe(32))\"）")
    try:
        CredentialCipher(secret)
    except ValueError as error:
        return Check("APP_SECRET", FAIL, str(error))
    return Check("APP_SECRET", PASS, f"已配置（{len(secret)} 字符）")


def check_generic_channels(settings: Settings) -> Check:
    """`GENERIC_CHANNELS` 能否解析成额外通用上游实例。

    解析在 `Settings.generic_channel_endpoints` 里是**严格**的（非法段直接
    `ValueError`，见 `src/config.py`），服务启动时照旧失败——doctor 只负责把
    它转成一条 FAIL 并让其余检查跑完，而不是让 traceback 吞掉全部结论。
    """
    try:
        instances = settings.generic_channel_endpoints
    except ValueError as error:
        return Check("GENERIC_CHANNELS", FAIL,
                     f"{error}（改成 名字=端点 的形式或清空该变量）")
    if not instances:
        return Check("GENERIC_CHANNELS", PASS, "未配置额外通用渠道")
    return Check("GENERIC_CHANNELS", PASS, f"{len(instances)} 条额外通用渠道")


def check_data_dir(settings: Settings) -> Check:
    """`DATA_DIR` 存在且可写。

    不存在不算失败（首次启动会自己建），但要说清「会自动创建」而不是让人以为
    忽略了配置写错；存在但不可写才是 FAIL——那种情况建库必然失败。
    """
    target = Path(settings.data_dir)
    if not target.exists():
        return Check("DATA_DIR", WARN, f"{target} 不存在（首次启动会自动创建）")
    if not target.is_dir():
        return Check("DATA_DIR", FAIL, f"{target} 不是目录")
    if not os.access(target, os.W_OK):
        return Check("DATA_DIR", FAIL, f"{target} 不可写（检查属主与挂载权限）")
    return Check("DATA_DIR", PASS, str(target))


def check_data_permissions(settings: Settings) -> Check:
    """`DATA_DIR` 权限口径：POSIX 看 `mode & 0o077`，Windows 看 ACL。

    与运行时收紧共用 `check_private`：**只读**判定，不做任何 chmod/icacls。
    Windows 上出现继承 ACE 或多余主体即 WARN——运行时已会尝试收紧，但运维
    仍需知道这条信任边界此前是否成立（issue #45）。
    """
    target = Path(settings.data_dir)
    if not target.exists():
        return Check("DATA_DIR 权限", WARN, "目录不存在，跳过权限检查")
    problem = check_private(target, directory=True)
    if problem is None:
        return Check("DATA_DIR 权限", PASS, "仅属主可访问")
    # 与启动口径一致：服务会因为这个状态**拒绝启动**，所以这里必须是 FAIL，
    # 不能降成 WARN——否则 doctor 说「警告」而服务直接退出，门禁就自相矛盾。
    return Check("DATA_DIR 权限", FAIL, f"{problem}（服务会拒绝启动，先修权限）")


#: 已实测会写坏 SQLite 的共享文件系统（macOS Docker bind mount 的 virtiofs/FUSE）。
#: SQLite 依赖的 flock/POSIX 锁、mmap、fsync、原子 rename 在这些 fs 上跨 VM 边界
#: 不成立，WAL 会被写坏（2026-12-01 实测反复 `database disk image is malformed`，
#: 最严重时主库文件头被整段清零）。named volume 落在 VM 本地 ext4，无此问题。
_FS_CORRUPT_SQLITE = frozenset({"fuse", "fuseblk", "virtiofs", "9p"})
#: 有风险、需自证锁可靠：只 WARN，不拦门禁（配好锁的 NFS/CIFS 可以稳跑）。
_FS_RISKY = frozenset({"nfs", "nfs4", "cifs", "smbfs", "smb2", "smb3", "sshfs"})


def _proc_mounts() -> list[tuple[str, str]]:
    """解析 `/proc/mounts` → `[(挂载点, 文件系统类型)]`，挂载点长者在前。

    只在 Linux 上有 `/proc/mounts`；读不到（macOS 宿主）返回空，调用方据此跳过
    ——损坏只发生在「容器 bind mount 宿主 virtiofs 目录」这一形态，而容器是
    Linux、必能读到 `/proc/mounts`，故宿主侧跳过不会漏判真正会出事的部署。
    """
    try:
        raw = Path("/proc/mounts").read_text(encoding="utf-8")
    except OSError:
        return []
    entries: list[tuple[str, str]] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        entries.append((parts[1], parts[2]))
    entries.sort(key=lambda item: len(item[0]), reverse=True)
    return entries


def _mount_fs_of(path: Path, entries: list[tuple[str, str]]) -> str | None:
    """`path` 所在挂载点的文件系统类型；没匹配到挂载点返回 `None`。

    用「最长前缀」匹配：`/app/data` 应命中 `/app/data` 那条而不是 `/`。
    """
    resolved = str(path)
    for mount_point, fstype in entries:
        prefix = mount_point.rstrip("/")
        if resolved == mount_point or resolved.startswith(prefix + "/"):
            return fstype
    return None


def check_data_dir_filesystem(settings: Settings) -> Check:
    """`DATA_DIR` 是否落在会损坏 SQLite 的共享文件系统上。

    macOS 上 Docker（Docker Desktop / Colima，`vmType: vz` + `mountType:
    virtiofs`）把宿主目录 bind mount 进容器后，容器看到的是 virtiofs/FUSE——
    SQLite 的锁与 fsync 语义跨 VM 边界不成立，库会被写坏。`fuse*` / `virtiofs`
    / `9p` 直接 FAIL 拦门禁（实测必坏）；NFS/CIFS 只 WARN（配好锁可用）。
    """
    target = Path(settings.data_dir)
    if not target.exists() or not target.is_dir():
        return Check("DATA_DIR 文件系统", WARN, "目录不存在，跳过文件系统检查")
    entries = _proc_mounts()
    if not entries:
        return Check("DATA_DIR 文件系统", PASS, "非 Linux（无 /proc/mounts），跳过")
    fstype = _mount_fs_of(target, entries)
    if fstype is None:
        return Check("DATA_DIR 文件系统", PASS, "未匹配到挂载点，跳过")
    key = fstype.split(".")[0].lower()
    lowered = fstype.lower()
    if key in _FS_CORRUPT_SQLITE or lowered in _FS_CORRUPT_SQLITE:
        return Check(
            "DATA_DIR 文件系统", FAIL,
            f"{target} 落在 {fstype}（共享文件系统）——SQLite 在此会写坏库，"
            f"改用 named volume（见 README 部署注意）")
    if lowered in _FS_RISKY or key in _FS_RISKY:
        return Check("DATA_DIR 文件系统", WARN,
                     f"{target} 落在 {fstype}（网络文件系统）——需确保锁语义可靠")
    return Check("DATA_DIR 文件系统", PASS, fstype)


def _is_loopback_host(host: str) -> bool:
    """主机是不是本机回环（`localhost` / `127.0.0.0/8` / `::1`）。"""
    return is_loopback_host(host)


def _is_wildcard_host(host: str) -> bool:
    """监听地址是不是通配（`0.0.0.0` / `::` / 空）——远端一定打不开。

    用 `ipaddress` 的 `is_unspecified` 判定而不是字符串比对：既覆盖 `0.0.0.0`
    与 `::` 两种写法，也不会让静态扫描把这里的**字面量比较**误判成真的在绑定
    全网卡（bandit B104）。非 IP 的普通主机名一律不是通配。
    """
    text = host.strip().strip("[]")
    if not text:
        return True
    try:
        return ipaddress.ip_address(text).is_unspecified
    except ValueError:
        return False


def _host_of(url: str) -> str:
    """URL 的主机名（剥 scheme / path / 端口），没有主机时返回空串。

    调用前必过 `public_base_url_problem`：能解析的地址这里不会再抛 ValueError，
    所以不需要 try/except（那会变成不可达的防御分支）。
    """
    from urllib.parse import urlsplit

    return urlsplit(url.strip()).hostname or ""


def check_host_config(settings: Settings) -> Check:
    """`PUBLIC_BASE_URL` 与 `ALLOWED_HOSTS` 一致（`SECURITY.md` 的部署须知项）。

    不一致的后果不是报错而是**静默**：管理台打不开（Host 校验拒掉）、TRAE
    回调地址指向一个不被放行的主机。所以能在启动前报出来就报出来。

    三条判定：
    - `PUBLIC_BASE_URL` 不是 `http(s)://host` 形态（漏写 `://`、没有主机）→ FAIL：
      漏写 scheme 会让回调变成相对路径，登录静默失败（config 的校验只是兜底，
      老 `.env` / 运行期改写仍可能落到这里）。
    - `HOST` 是通配（`0.0.0.0` / `::` / 空）而 `PUBLIC_BASE_URL` 主机是回环 →
      FAIL：远端 Host 全被拒、管理台打不开，而 doctor 却说「通过」。
    - 配了 `ALLOWED_HOSTS` 却不含 `PUBLIC_BASE_URL` 主机 → FAIL：这是最容易踩的
      静默故障（忘了把自己的域名加进去），服务实际拒绝该 Host，不是「能跑」。
    """
    public_host = settings.public_base_url
    problem = public_base_url_problem(public_host)
    if problem is not None:
        # 配置层已挡（config.Settings 的 field_validator）；这里覆盖「老 .env /
        # 运行期改写 / 直接构造的对象」这些绕过校验的路径。
        return Check("PUBLIC_BASE_URL / ALLOWED_HOSTS", FAIL, problem)
    public_host = public_host.strip()
    host = _host_of(public_host)
    if _is_wildcard_host(settings.host) and _is_loopback_host(host):
        return Check("PUBLIC_BASE_URL / ALLOWED_HOSTS", FAIL,
                     f"HOST={settings.host!r} 监听所有网卡，但 "
                     f"PUBLIC_BASE_URL 仍是回环 {settings.public_base_url}——"
                     "远端管理台与回调都打不开；请设成浏览器可达的地址"
                     "（如 https://ai.example.com），或配 ALLOWED_HOSTS 放行远端 Host")
    if not settings.allowed_hosts:
        # 空 = 本地回环 + PUBLIC_BASE_URL 主机，天然一致
        return Check("PUBLIC_BASE_URL / ALLOWED_HOSTS", PASS,
                     f"{public_host}（ALLOWED_HOSTS 留空，按默认口径放行）")
    # 只留主机名：`host_allowed` 比的是纯主机（剥 scheme / 端口），
    # 但 PUBLIC_BASE_URL 可能带 path（`https://host/callback`），不剥会误判。
    plain = public_host.split("://", 1)[-1].split("/", 1)[0]
    if host_allowed(plain, settings):
        return Check("PUBLIC_BASE_URL / ALLOWED_HOSTS", PASS, public_host)
    return Check("PUBLIC_BASE_URL / ALLOWED_HOSTS", FAIL,
                 f"{public_host} 不在 ALLOWED_HOSTS 里，管理台与回调会打不开"
                 f"（在 ALLOWED_HOSTS 加上 {host}）")


def check_trusted_proxies(settings: Settings) -> Check:
    """`TRUST_PROXY` / `TRUSTED_PROXIES` 组合（`SECURITY.md` 的部署须知项）。

    与 `Settings.require_trusted_proxies` 同口径：那条默认 false 的开关决定
    「不合法组合」是启动失败还是只提示，故这里的严重度跟着它走——

    - 强制开启且组合不合法（空名单 / 名单全写坏）→ FAIL：服务会拒绝启动。
    - 未强制，但 `TRUST_PROXY=true` 且名单为空 → WARN：这正是遗留风险，
      运行期采信任意对端的 XFF（`allowed_ips` 与登录限流失效），主动提示
      但不拦门禁（存量部署的合法形态）。
    - 其余（未开 TRUST_PROXY，或名单已配好）→ PASS。
    """
    trust = "true" if settings.trust_proxy else "false"
    raw = settings.trusted_proxies.strip()
    listed = repr(raw) if raw else "空"
    problem = trusted_proxies_problem(
        trust_proxy=settings.trust_proxy,
        trusted_proxies=settings.trusted_proxies,
        require_trusted_proxies=settings.require_trusted_proxies)
    if problem is not None:
        return Check("受信反代", FAIL, f"{problem}（服务会拒绝启动，先修配置）")
    if settings.trust_proxy and not split_entries(raw):
        return Check("受信反代", WARN,
                     "TRUST_PROXY=true 但 TRUSTED_PROXIES 为空：X-Forwarded-For "
                     "可被任意客户端伪造，allowed_ips 与登录限流失效；"
                     "配好名单后可按需置 REQUIRE_TRUSTED_PROXIES=true")
    return Check("受信反代", PASS,
                 f"TRUST_PROXY={trust} TRUSTED_PROXIES={listed}"
                 f"（REQUIRE_TRUSTED_PROXIES="
                 f"{'true' if settings.require_trusted_proxies else 'false'}）")


def pending_migration_count(conn: sqlite3.Connection) -> int:
    """统计**尚未应用**的迁移条目数（只读，绝不执行）。

    口径与 `apply_schema` 一致：缺列、缺索引、该删的遗留索引/表/列各算一条。
    只用于展示「差多少」，具体怎么补由服务启动时的 `apply_schema` 负责。
    """
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    count = 0
    for table, column in _MIGRATION_COLUMNS:
        if table not in tables:
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column.split()[0] not in columns:
            count += 1
    indexes = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    count += sum(1 for name, _table, _column in _MIGRATION_INDEXES if name not in indexes)
    count += sum(1 for name in _MIGRATION_INDEX_DROPS if name in indexes)
    count += sum(1 for table in _MIGRATION_DROPS if table in tables)
    for table, column in _MIGRATION_COLUMN_DROPS:
        if table not in tables:
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column in columns:
            count += 1
    return count


def check_database(settings: Settings) -> Check:
    """SQLite 只读检查：`integrity_check` + `user_version` 与 `SCHEMA_VERSION` 的差值。

    以 `mode=ro` 打开：doctor 绝不能顺手 checkpoint / 建表 / 补列，否则它自己
    就变成第二个故障源。库不存在时 WARN（首次启动会建）。
    """
    path = Path(settings.db_path)
    if not path.is_file():
        return Check("数据库", WARN, f"{path} 不存在（首次启动会创建并建表）")
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            integrity = row[0] if row else None
            if integrity != "ok":
                # 完整性都不过就不要再读版本号：坏库的 PRAGMA 结果不可信
                return Check("数据库", FAIL, f"integrity_check 未通过: {integrity!r}")
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            pending = pending_migration_count(conn)
    except (sqlite3.Error, ValueError) as error:
        return Check("数据库", FAIL, f"无法读取 {path}: {error}")
    if version > SCHEMA_VERSION:
        return Check("数据库", FAIL,
                     f"schema 版本 {version} 高于本程序支持的 {SCHEMA_VERSION}；"
                     f"请升级程序，否则启动会拒绝")
    if pending:
        return Check("数据库", WARN,
                     f"版本 {version}/{SCHEMA_VERSION}，有 {pending} 条迁移待启动时执行")
    return Check("数据库", PASS, f"完整性 ok，版本 {version}/{SCHEMA_VERSION}")


def check_port(host: str, port: int,
               binder: Callable[..., object] | None = None) -> Check:
    """端口可用性：`bind` 一次并释放。

    只探测不监听：探测与真正 uvicorn 绑定之间仍有 TOCTOU 窗口，这里不假装
    能消除它（`src/instance_lock.py` 已说明为何不靠端口探测做单实例保护）。
    价值在于把「保留端口段 / 无权限绑定低端口」这类**确定性**失败提前说出来。
    """
    maker = binder or socket.socket
    try:
        sock = maker(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        finally:
            sock.close()
    except OSError as error:
        return Check("端口", FAIL,
                     f"{host}:{port} 无法绑定: {error}{_port_hint(error)}")
    return Check("端口", PASS, f"{host}:{port} 可绑定")


def _port_hint(error: OSError) -> str:
    """按错误码/平台补一句排查提示：占用、无权限、保留段是三件不同的事。"""
    if error.errno == errno.EADDRINUSE:
        return "（已有进程占用；若确信没在跑，检查残留进程或另一个实例）"
    if error.errno in (errno.EACCES, errno.EPERM):
        if os.name == "nt":
            return ("（Windows 上常见原因是端口落在系统保留段，检查："
                    "netsh interface ipv4 show excludedportrange protocol=tcp）")
        return "（Linux 上绑定 1024 以下端口需要 CAP_NET_BIND_SERVICE）"
    if os.name == "nt":
        return ("（Windows 上常见原因是端口落在系统保留段，检查："
                "netsh interface ipv4 show excludedportrange protocol=tcp）")
    return ""


def check_frontend(dist: str | Path | None) -> Check:
    """`web/dist` 存在，且 `index.html` 引用的 js/css 真的在磁盘上。

    专治「落后一个 release 的白屏」：只检查目录存在是不够的——换过构建产物后
    旧 `index.html` 仍可能引用已被删掉的 hash 文件名，后端 `/healthz` 照样 200。
    """
    if dist is None:
        return Check("前端产物", FAIL, "找不到 web/dist（执行 ./scripts/build-web.sh）")
    root = Path(dist)
    index = root / "index.html"
    if not index.is_file():
        return Check("前端产物", FAIL, f"{index} 不存在（执行 ./scripts/build-web.sh）")
    missing: list[str] = []
    for reference in _index_assets(index.read_text(encoding="utf-8")):
        if not (root / reference).is_file():
            missing.append(reference)
    if missing:
        return Check("前端产物", FAIL,
                     f"index.html 引用了不存在的资源: {', '.join(missing)}"
                     f"（重新构建：./scripts/build-web.sh --force）")
    return Check("前端产物", PASS, str(root))


def _index_assets(html: str) -> list[str]:
    """从 index.html 抽出本地 js/css 引用（跳过绝对 URL 与内联 data:）。

    用正则而非 HTML 解析：只需要 `<script src>` / `<link href>` 两类，引入
    解析器会让「构建产物格式正常」这个前提变得不值钱。
    """
    pattern = re.compile(r"""(?:src|href)\s*=\s*["']([^"']+)["']""")
    found: list[str] = []
    for reference in pattern.findall(html):
        if reference.startswith(("http://", "https://", "//", "data:")):
            continue
        if not reference.endswith(_ASSET_SUFFIXES):
            continue
        found.append(reference.lstrip("/"))
    return found


def classify_upstream_error(error: BaseException) -> str:
    """把上游探测异常归成「TLS / DNS / 其它」——只需要能指向哪一层出问题。

    不输出任何地址细节以外的信息：doctor 的结果可能贴到 issue 里。
    """
    if isinstance(error, httpx.ConnectTimeout | httpx.ReadTimeout):
        return "超时"
    if isinstance(error, ssl.SSLError):
        return "TLS 失败"
    if isinstance(error, socket.gaierror):
        return "DNS 失败"
    if isinstance(error, httpx.ConnectError):
        cause = error.__cause__
        if isinstance(cause, ssl.SSLError):
            return "TLS 失败"
        if isinstance(cause, socket.gaierror):
            return "DNS 失败"
        return "连接失败"
    return "未知错误"


def probe_upstream(url: str, client: object | None = None) -> tuple[str, str]:
    """对某个渠道端点做一次最小请求，返回 `(状态, 说明)`。

    只报「可达 / TLS 失败 / DNS 失败 / 4xx」这四个结论：不带凭证的探测拿到
    401/403 恰恰说明**链路是通的**，把它当成失败会让每一次真实部署都亮红灯。
    """
    try:
        if client is None:
            with httpx.Client(timeout=PROBE_TIMEOUT, follow_redirects=True) as owned:
                response = owned.head(url)
        else:
            response = client.head(url)  # type: ignore[attr-defined]
    except Exception as error:  # noqa: BLE001 - 探测失败只影响这一条结论
        return FAIL, classify_upstream_error(error)
    if response.status_code >= 500:
        return WARN, f"HTTP {response.status_code}（上游异常，与本机部署无关）"
    if response.status_code >= 400:
        return PASS, f"HTTP {response.status_code}（链路可达，鉴权由服务承担）"
    return PASS, f"HTTP {response.status_code}"


def check_zen_bridge(
    settings: Settings,
    prober: Callable[[str], tuple[str, str]] = probe_upstream,
) -> Check:
    """zen 免费档 Bun 侧车（`bridge/zen/bridge.ts`）是否还活着。

    侧车与 Python 同容器启动，被 OOM kill 后没人重启：免费档 zen 从此静默
    失效，而其余九条渠道照常、`/healthz` 也照常——doctor 不探这里就等于
    宣称「全绿」。用 WARN 而不是 FAIL：zen 只是一条渠道，把它判死会挡住整个
    部署（其余渠道与付费档都还可用）。`ZEN_BRIDGE_URL` 未配置 = 免费档本就
    关着，按 PASS 处理，不制造噪声。
    """
    url = settings.zen_bridge_url.strip()
    if not url:
        return Check("zen 侧车", PASS, "未配置 ZEN_BRIDGE_URL（免费档关闭）")
    status, detail = prober(url.rstrip("/") + "/healthz")
    if status == PASS:
        return Check("zen 侧车", PASS, f"{url} {detail}")
    return Check("zen 侧车", WARN,
                 f"{url} {detail}；免费档 zen 将失效（其余渠道与付费档不受影响）")


def check_upstreams(
    endpoints: list[tuple[str, str]],
    prober: Callable[[str], tuple[str, str]] = probe_upstream,
) -> list[Check]:
    """逐个渠道探测，一个渠道一条结果。

    `endpoints` 是 `(渠道名, 端点 URL)`；`prober` 可注入，便于测试与
    「离线部署也跑 doctor」的场景（传 `lambda _: (PASS, "已跳过")`）。
    """
    checks: list[Check] = []
    for name, url in endpoints:
        status, detail = prober(url)
        checks.append(Check(f"上游 {name}", status, f"{url} {detail}"))
    return checks
