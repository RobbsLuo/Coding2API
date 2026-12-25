"""`Database` 的启动期权限门禁（issue #45）。

数据目录是「凭证密文 + 明文审计」的信任边界：收紧失败**默认阻断启动**，
而不是像以前那样 `suppress(OSError)` 静默继续。
"""

from __future__ import annotations

import gc
import sqlite3
import stat
import threading
import weakref
from collections.abc import Mapping

import pytest

from src.db.conn import Database
from src.security.private_files import PrivateAccessError


def _registered_thread_refs(db: Database) -> list[weakref.ref]:
    """登记表里的线程弱引用。

    按**类型**扫描每个登记项，而不是取固定下标：`_conns` 的容器形态（列表 /
    dict）与字段顺序变了，这里仍然能取到弱引用，失败点只会落在真正的行为断言
    上。
    """
    refs: list[weakref.ref] = []
    for entry in db._conns:
        holders = entry.values() if isinstance(entry, Mapping) else entry
        refs.extend(item for item in holders if isinstance(item, weakref.ref))
    return refs


def _make_db(path):
    """建一个普通（非 WAL）库并写入一行，供只读用例使用。"""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('v')")
    conn.commit()
    conn.close()
    return path


def test_database_tightens_parent_dir(tmp_path):
    target = tmp_path / "data"
    target.mkdir()
    target.chmod(0o755)
    db = Database(target / "coding2api.sqlite3")
    try:
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
    finally:
        db.close()


def test_database_refuses_startup_when_not_private(tmp_path, monkeypatch):
    """收紧失败且目录本就不私有 → 启动失败，并给出可照做的提示。"""
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o755)

    def boom(_path, _mode):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr("src.security.private_files.os.chmod", boom)
    with pytest.raises(PrivateAccessError) as excinfo:
        Database(target / "coding2api.sqlite3")
    assert "无法收紧" in str(excinfo.value)


def test_database_can_opt_out_of_strict_permissions(tmp_path, monkeypatch, caplog):
    """`scripts/*` 这类运维入口可放宽为「告警但不阻断」。"""
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o755)

    def boom(_path, _mode):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr("src.security.private_files.os.chmod", boom)
    with caplog.at_level("WARNING"):
        db = Database(target / "coding2api.sqlite3", strict_permissions=False)
        db.close()
    assert "无法收紧" in caplog.text


def test_database_skips_relative_path(tmp_path, monkeypatch):
    """相对路径（parent 为空）不尝试收紧——没有目录可收，也不该抛。"""
    called: list[object] = []
    monkeypatch.setattr("src.security.private_files.secure_dir",
                        lambda path, **_kwargs: called.append(path))
    db = Database("plain.sqlite3")
    db.close()
    assert called == []

def test_database_tightens_db_file_and_sidecars(tmp_path):
    """库文件本身也要 0600：父目录 0700 只挡遍历，不挡直接读文件。

    sqlite3 建库按 umask（实测 0644），WAL/SHM 在首个写事务里才出现，
    所以必须在建连后收紧一次。
    """
    db = Database(tmp_path / "data" / "coding2api.sqlite3", strict_permissions=False)
    try:
        conn = db.connect()
        conn.execute("CREATE TABLE t(a INTEGER)")
        conn.commit()
        for name in ("coding2api.sqlite3", "coding2api.sqlite3-wal",
                     "coding2api.sqlite3-shm"):
            target = tmp_path / "data" / name
            if target.exists():
                assert stat.S_IMODE(target.stat().st_mode) == 0o600, name
    finally:
        db.close()


def test_database_secure_files_skips_missing_paths(tmp_path):
    """WAL/SHM 尚未创建时 `_secure_files` 不报错（首次建连的常态）。"""
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    try:
        db._secure_files()          # 三件套都还不存在
        db._secure_files()          # 幂等
    finally:
        db.close()


# ------------------------------------------------------------------ 只读连接


def test_read_only_connection_requires_existing_db(tmp_path):
    """预览/诊断入口打开不存在的库必须报错，且**不创建**任何文件。

    `cleanup_*` / `rollup_hourly` 的预览模式此前走普通连接：WAL pragma 会持久
    改写库头并建出 `-wal`/`-shm`，等于「预览」也在改库。
    """
    target = tmp_path / "missing.sqlite3"
    db = Database(target, read_only=True)
    try:
        with pytest.raises(sqlite3.Error):
            db.connect()
    finally:
        db.close()
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_read_only_connection_rejects_writes(tmp_path):
    """只读连接上的写操作由 SQLite 拒绝（不是靠调用方自觉）。"""
    target = _make_db(tmp_path / "coding2api.sqlite3")
    db = Database(target, read_only=True)
    try:
        conn = db.connect()
        assert conn.execute("SELECT x FROM t").fetchall()[0][0] == "v"
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO t VALUES ('w')")
    finally:
        db.close()


def test_read_only_connection_does_not_set_wal(tmp_path):
    """只读连接不执行 `PRAGMA journal_mode=WAL`：库头的 journal mode 不变。"""
    target = _make_db(tmp_path / "coding2api.sqlite3")
    db = Database(target, read_only=True)
    try:
        conn = db.connect()
        # delete 是 SQLite 默认（未启用 WAL）的 journal mode
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        # 等锁上限与主连接一致（30s，issue #305）：只读 pragma 子集同步放宽
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        db.close()
    # 也没有建出 WAL 边车
    assert not (tmp_path / "coding2api.sqlite3-wal").exists()


def test_read_only_connection_skips_permission_tightening(tmp_path, monkeypatch):
    """只读连接不 chmod 库与边车、不建目录——预览不该有副作用。"""
    called: list[object] = []
    monkeypatch.setattr("src.db.conn.secure_file",
                        lambda path, **_kwargs: called.append(path))
    monkeypatch.setattr("src.db.conn.secure_dir",
                        lambda path, **_kwargs: called.append(path))
    db = Database(tmp_path / "sub" / "dir" / "x.sqlite3", read_only=True,
                  strict_permissions=False)
    try:
        db._secure_files()
    finally:
        db.close()
    assert called == []
    assert not (tmp_path / "sub").exists()


def test_default_connection_still_enables_wal(tmp_path):
    """默认（读写）行为不变：WAL 仍然开启。"""
    target = _make_db(tmp_path / "coding2api.sqlite3")
    db = Database(target, strict_permissions=False)
    try:
        assert db.connect().execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        db.close()


def test_close_invalidates_cached_connection(tmp_path):
    """`close()` 后同线程再 `connect()` 拿到新句柄（代际失效，不复用死连接）。"""
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    try:
        first = db.connect()
        db.close()
        second = db.connect()
        assert second is not first
        # 新连接可用（旧句柄已关闭）
        assert second.execute("SELECT 1").fetchone()[0] == 1
        # 代际切换同时把事务深度归零：幂等，且让后续事务从最外层开始
        assert getattr(db._local, "tx_depth", 0) == 0
    finally:
        db.close()


def test_dead_thread_connection_is_reaped_on_next_connect(tmp_path):
    """线程退出后其连接要被回收，存活线程的连接不受影响。

    `log-persist` 消费者空闲 30s 就退出、下次写日志再拉起；每轮都在新线程里
    建一个线程本地连接（主库 + WAL 两个 fd）。登记表若只存强引用，这些连接
    永不关闭——实测 33h 累积 1000 个 fd 打满容器上限，`accept()` EMFILE。
    """
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    holder: dict[str, sqlite3.Connection] = {}

    def worker() -> None:
        holder["conn"] = db.connect()

    try:
        first = threading.Thread(target=worker)
        first.start()
        first.join()
        dead_conn = holder["conn"]
        assert dead_conn.execute("SELECT 1").fetchone()[0] == 1

        # 主线程先建连：回收时它必须被判定为「存活」而保留
        main_conn = db.connect()

        second = threading.Thread(target=worker)
        second.start()
        second.join()

        with pytest.raises(sqlite3.ProgrammingError):
            dead_conn.execute("SELECT 1")
        assert main_conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()


def test_dead_thread_connections_stay_bounded_without_new_connect(tmp_path):
    """多轮 log-persist 消费者退出后残留连接数不累积（稳态最多 1 个）。

    每轮新线程建连接、退出，下一轮建连时回收上一轮；即使最后一轮退出后
    **不再有任何新建连接**（消费者闲置不再写日志），登记表里也只有主线程 +
    最后 1 轮这 2 条，不随轮次增长。回收失效（登记表存强引用 / 不再回收）时
    N 个连接都会留在登记表里且仍可执行 SQL，本用例立即失败。
    """
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    rounds = 5
    conns: list[sqlite3.Connection] = []

    def worker() -> None:
        conns.append(db.connect())

    try:
        main_conn = db.connect()
        for _ in range(rounds):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()

        # 主线程 + 最后一轮退出线程的连接；不随 rounds 增长
        assert len(db._conns) == 2
        for dead_conn in conns[:-1]:
            with pytest.raises(sqlite3.ProgrammingError):
                dead_conn.execute("SELECT 1")
        assert main_conn.execute("SELECT 1").fetchone()[0] == 1
        # 最后一轮退出线程的那个连接是已知边界（设计选择，见 conn.py 注释）：
        # 它尚未被回收但仍然只有 1 个，不是泄漏。
        assert conns[-1].execute("SELECT 1").fetchone()[0] == 1
    finally:
        db.close()


def test_reap_treats_collected_thread_object_as_dead(tmp_path):
    """线程对象已被 GC（弱引用失效）同样按已退出处理，不能漏关。

    这里断言的是**回收行为**：线程对象没了之后，新连接触发回收必须把这个
    线程遗留的连接关掉。前半段（弱引用失效）只是前置条件，用来确保真的走到
    `ref() is None` 这一支，而不是「线程已退出、但对象还活着」的另一支；它靠
    `_registered_thread_refs` 与登记表解耦，不绑定元组布局。
    """
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    holder: dict[str, sqlite3.Connection] = {}

    def worker() -> None:
        holder["conn"] = db.connect()

    try:
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        conn = holder["conn"]
        refs = _registered_thread_refs(db)
        assert refs, "建过连接后登记表里应有线程弱引用"
        del thread
        gc.collect()
        assert all(ref() is None for ref in refs)

        db.connect()                # 主线程首次建连 → 触发回收
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    finally:
        db.close()


def test_transaction_rolls_back_and_propagates(tmp_path):
    """事务异常回滚并原样抛出（批量统计写失败依赖这个语义）。"""
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    try:
        conn = db.connect()
        conn.execute("CREATE TABLE t(x INTEGER)")
        conn.commit()
        with pytest.raises(RuntimeError), db.transaction() as tx:
            tx.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    finally:
        db.close()


def test_nested_transaction_only_outermost_commits(tmp_path):
    """嵌套事务只有最外层提交/回滚（内层异常不丢外层的未提交写入）。"""
    db = Database(tmp_path / "coding2api.sqlite3", strict_permissions=False)
    try:
        conn = db.connect()
        conn.execute("CREATE TABLE t(x INTEGER)")
        conn.commit()
        with db.transaction() as outer:
            outer.execute("INSERT INTO t VALUES (1)")
            with db.transaction() as inner:
                inner.execute("INSERT INTO t VALUES (2)")
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2
        # 内层异常不提交外层：外层自己决定回滚
        with pytest.raises(RuntimeError), db.transaction() as outer:
            outer.execute("INSERT INTO t VALUES (3)")
            with db.transaction():
                raise RuntimeError("inner boom")
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2
    finally:
        db.close()


# ---------------------------------------------------------------- COD-321
from src.db.conn import (  # noqa: E402
    DEFAULT_READ_ONLY_POOL_SIZE,
    DEFAULT_READ_ONLY_POOL_TIMEOUT,
    ReadOnlyPool,
    ReadOnlyPoolUnavailable,
)


def _seed(path):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()
    return path


def test_read_only_pool_defaults_and_env_override(monkeypatch, tmp_path):
    """默认池大小/超时可用环境变量覆盖；非法值回落默认（向后兼容）。"""
    path = _seed(tmp_path / "pool.sqlite3")
    monkeypatch.delenv("READ_ONLY_POOL_SIZE", raising=False)
    monkeypatch.delenv("READ_ONLY_POOL_TIMEOUT", raising=False)
    pool = ReadOnlyPool(path)
    try:
        assert pool.size == DEFAULT_READ_ONLY_POOL_SIZE
        assert pool.timeout == DEFAULT_READ_ONLY_POOL_TIMEOUT
    finally:
        pool.close()

    monkeypatch.setenv("READ_ONLY_POOL_SIZE", "2")
    monkeypatch.setenv("READ_ONLY_POOL_TIMEOUT", "7.5")
    pool = ReadOnlyPool(path)
    try:
        assert pool.size == 2
        assert pool.timeout == 7.5
    finally:
        pool.close()

    # 非法环境变量不炸启动，回落默认。
    monkeypatch.setenv("READ_ONLY_POOL_SIZE", "abc")
    monkeypatch.setenv("READ_ONLY_POOL_TIMEOUT", "")
    pool = ReadOnlyPool(path)
    try:
        assert pool.size == DEFAULT_READ_ONLY_POOL_SIZE
        assert pool.timeout == DEFAULT_READ_ONLY_POOL_TIMEOUT
    finally:
        pool.close()

    # 显式参数优先于环境变量。
    pool = ReadOnlyPool(path, size=1, acquire_timeout=0.5)
    try:
        assert pool.size == 1
        assert pool.timeout == 0.5
    finally:
        pool.close()


def test_read_only_pool_rejects_writes_and_returns_connection(tmp_path):
    """池内连接只读（写由 SQLite 拒绝），退出上下文后归还。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1)
    try:
        with pool.connection() as conn:
            assert conn.execute("SELECT x FROM t").fetchone()[0] == 1
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO t VALUES (2)")
        assert pool._pool.qsize() == 1
        # 归还后可再次借出（容量 1 不会耗尽）。
        with pool.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
    finally:
        pool.close()

    # 关闭后再次使用会重新装满（同一 app 重复进 lifespan 的向后兼容）。
    with pool.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_read_only_pool_exhausted_raises_unavailable(tmp_path):
    """池空且超过获取超时 → ReadOnlyPoolUnavailable（端点据此回 503）。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1, acquire_timeout=0.5)
    try:
        with pool.connection(), pytest.raises(ReadOnlyPoolUnavailable), \
                pool.connection():
            pass  # pragma: no cover - 借不到连接就会抛
    finally:
        pool.close()


def test_read_only_pool_close_during_checkout_closes_returned(tmp_path):
    """在途连接归还时池已关闭 → 该连接被关闭而不是塞回池里。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1)
    with pool.connection() as conn:
        pool.close()
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_log_repo_query_uses_read_pool_when_given(tmp_path):
    """LogRepository 给了只读池时 query 借池连接，主连接不被读查询占用。"""
    from src.db.log_repo import LogRepository

    path = _seed(tmp_path / "logs.sqlite3")
    db = Database(path, strict_permissions=False)
    db.connect().execute(
        "CREATE TABLE log_events (seq INTEGER PRIMARY KEY, ts INTEGER, level TEXT,"
        " logger TEXT, message TEXT, request_id TEXT, provider TEXT,"
        " credential_id TEXT)")
    db.connect().execute(
        "INSERT INTO log_events VALUES (1, 1, 'INFO', 'l', 'm', 'rid', 'p', 'c')")
    db.connect().commit()
    pool = ReadOnlyPool(path, size=2)
    repo = LogRepository(db, capacity=lambda: 10, read_pool=pool, autostart=False)
    try:
        rows = repo.query(limit=5, request_id="rid")
        assert [row["message"] for row in rows] == ["m"]
        assert pool._pool.qsize() == 2
    finally:
        repo.close()
        pool.close()
        db.close()


def test_stats_query_uses_read_pool_and_503_on_exhaustion(tmp_path):
    """StatsQuery 走只读池；池耗尽时抛 ReadOnlyPoolUnavailable → 503。"""
    from src.stats.query import StatsQuery

    path = _seed(tmp_path / "stats.sqlite3")
    db = Database(path, strict_permissions=False)
    pool = ReadOnlyPool(path, size=1, acquire_timeout=0.5)
    query = StatsQuery(db, read_pool=pool)
    try:
        with pool.connection(), pytest.raises(ReadOnlyPoolUnavailable):
            query.overview()
        assert pool._pool.qsize() == 1
    finally:
        pool.close()
        db.close()


def test_read_pool_unavailable_maps_to_503(tmp_path):
    """未捕获的 ReadOnlyPoolUnavailable 经异常处理器映射为 503 受控错误。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.webapp.handlers import register_exception_handlers

    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/busy")
    async def _busy():  # pragma: no cover - 由路由调用
        raise ReadOnlyPoolUnavailable("busy")

    response = TestClient(app, raise_server_exceptions=False).get("/busy")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "read_only_pool_unavailable"


def test_stats_query_without_pool_falls_back_to_main_connection(tmp_path):
    """不传只读池（旧调用方/测试）时查询仍走主连接，行为不变。"""
    from src.stats.query import StatsQuery

    path = _seed(tmp_path / "stats.sqlite3")
    db = Database(path, strict_permissions=False)
    try:
        query = StatsQuery(db)
        with query._connection() as conn:
            assert conn.execute("SELECT x FROM t").fetchone()[0] == 1
    finally:
        db.close()


def test_read_pool_not_blocked_by_write_transaction(tmp_path):
    """写事务持锁期间，只读池查询立即返回已提交数据（不等 busy_timeout）。"""
    from src.stats.query import StatsQuery

    path = tmp_path / "wal.sqlite3"
    db = Database(path, strict_permissions=False)
    conn = db.connect()
    conn.execute("CREATE TABLE log_events (seq INTEGER PRIMARY KEY, ts INTEGER,"
                 " level TEXT, logger TEXT, message TEXT, request_id TEXT,"
                 " provider TEXT, credential_id TEXT)")
    conn.execute("INSERT INTO log_events VALUES (1, 1, 'INFO', 'l', 'committed',"
                 " 'rid', NULL, NULL)")
    conn.commit()
    pool = ReadOnlyPool(path, size=2)
    query = StatsQuery(db, read_pool=pool)
    results: list[int] = []
    try:
        with db.transaction() as tx:
            tx.execute("INSERT INTO log_events VALUES (2, 2, 'INFO', 'l',"
                       " 'uncommitted', 'rid2', NULL, NULL)")
            # 写锁在握（BEGIN IMMEDIATE），读池查询必须能立即返回已提交行，
            # 而不是卡到 busy_timeout；不可见未提交行（WAL 快照）。
            pool_rows = query._all(
                "SELECT message FROM log_events ORDER BY seq")
            results.append(len(pool_rows))
            assert results[0] == 1
    finally:
        pool.close()
        db.close()


# ---------------------------------------------------------------- COD-329
def _start_checkout(pool):
    cm = pool.connection()
    conn = cm.__enter__()
    return cm, conn


def test_read_pool_stale_connection_returned_after_reopen_does_not_block(tmp_path):
    """close 后重开并补满队列，旧代在途连接归还立即返回并被关闭（不阻塞）。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1)
    try:
        old_cm, old_conn = _start_checkout(pool)
        pool.close()
        # 重开：connection() 发现 _closed 会补满队列（容量 1），再借出归还占满。
        cm, fresh = _start_checkout(pool)
        assert fresh.execute("SELECT x FROM t").fetchone()[0] == 1
        cm.__exit__(None, None, None)
        assert pool._pool.qsize() == 1
        # 归还旧代连接：若走阻塞 put，会永久挂起；带超时断言立即返回。
        done = threading.Event()

        def _return_old() -> None:
            old_cm.__exit__(None, None, None)
            done.set()

        t = threading.Thread(target=_return_old)
        t.start()
        assert done.wait(5), "旧代连接归还阻塞"
        t.join(5)
        assert not t.is_alive()
        with pytest.raises(sqlite3.ProgrammingError):
            old_conn.execute("SELECT 1")
        assert pool._pool.qsize() == 1
    finally:
        pool.close()


def test_read_pool_stale_return_when_not_reopened_closes_connection(tmp_path):
    """close 后未重开时归还旧连接：关闭连接、不阻塞、不复位关闭状态。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1)
    old_cm, old_conn = _start_checkout(pool)
    pool.close()
    done = threading.Event()

    def _return_old() -> None:
        old_cm.__exit__(None, None, None)
        done.set()

    t = threading.Thread(target=_return_old)
    t.start()
    assert done.wait(5), "关闭状态下归还旧连接阻塞"
    t.join(5)
    with pytest.raises(sqlite3.ProgrammingError):
        old_conn.execute("SELECT 1")
    assert pool._pool.qsize() == 0
    assert pool._closed is True


def test_read_pool_concurrent_close_reopen_and_return_does_not_hang(tmp_path):
    """close/重开/归还在多线程交错下不挂起、不抛错。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=2)
    errors: list[BaseException] = []

    def borrower() -> None:
        try:
            for _ in range(30):
                with pool.connection() as conn:
                    conn.execute("SELECT x FROM t").fetchone()
        except BaseException as exc:  # noqa: BLE001 - 线程内异常汇总到主线程
            errors.append(exc)

    def closer() -> None:
        try:
            for _ in range(30):
                pool.close()
        except BaseException as exc:  # noqa: BLE001 - 同上
            errors.append(exc)

    threads = [threading.Thread(target=borrower) for _ in range(4)]
    threads += [threading.Thread(target=closer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive(), "归还/关闭路径发生阻塞"
    assert not errors
    pool.close()
    # 幂等：重复 close 不炸且队列为空。
    pool.close()
    assert pool._pool.qsize() == 0


def test_read_pool_return_when_queue_full_closes_connection(tmp_path):
    """同代但队列已满（防御分支）：归还非阻塞关闭该连接，不等待。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1)
    try:
        cm, conn = _start_checkout(pool)
        # 人为再塞一条同代连接占满队列，模拟队列满的防御场景。
        extra = pool._new_conn()
        pool._pool.put_nowait(extra)
        cm.__exit__(None, None, None)
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        assert pool._pool.qsize() == 1
    finally:
        pool.close()


def test_read_only_pool_exhausted_raise_is_deterministic(monkeypatch, tmp_path):
    """池空且截止时刻已过 → ReadOnlyPoolUnavailable（不依赖真实等待）。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1, acquire_timeout=1)
    # 第一次借出只读一次 monotonic（deadline）；第二次借出读两次：
    # deadline = 0 + 1，随后 remaining = 10 - 1 > 0? 不行，要 > deadline。
    ticks = iter([0.0, 0.0, 10.0])
    monkeypatch.setattr("src.db.conn.time.monotonic", lambda: next(ticks))
    try:
        with pool.connection(), pytest.raises(ReadOnlyPoolUnavailable), pool.connection():
            pass  # pragma: no cover - 借不到连接就会抛
    finally:
        pool.close()


def test_read_pool_blocking_wait_gets_returned_connection(tmp_path):
    """池空时阻塞等待，另一借出方归还后拿到连接并记录代际（覆盖等待分支）。"""
    path = _seed(tmp_path / "pool.sqlite3")
    pool = ReadOnlyPool(path, size=1, acquire_timeout=5)
    try:
        first = pool.connection()
        first_conn = first.__enter__()
        got: list[int] = []
        started = threading.Event()

        def waiter() -> None:
            started.set()
            with pool.connection() as conn:
                got.append(conn.execute("SELECT x FROM t").fetchone()[0])

        t = threading.Thread(target=waiter)
        t.start()
        assert started.wait(5)
        first.__exit__(None, None, None)
        t.join(5)
        assert not t.is_alive()
        assert got == [1]
        assert pool._pool.qsize() == 1
        assert first_conn is not None
    finally:
        pool.close()
