"""issue #305：进程内 `transaction()` 写锁串行化（不撞 SQLite `database is locked`）。

场景：同进程两个线程各自 `with db.transaction()` 写同一张表。没有进程内
写锁时，线程 B 在 SQLite 层 `BEGIN IMMEDIATE` 等线程 A 的写锁；A 提交后 B
才拿到，但若 A 事务较长或中间插队，B 仍可能撞 `busy_timeout`。有
`_write_lock` 后两者在进入 SQLite 前就排队，不会出现 `database is locked`。
"""

from __future__ import annotations

import threading
import time

from src.db.conn import Database


def test_concurrent_transactions_serialize_without_locked(tmp_path):
    db = Database(tmp_path / "addr.db", strict_permissions=False)
    try:
        conn = db.connect()
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def writer(n: int) -> None:
            try:
                barrier.wait()
                for i in range(10):
                    with db.transaction() as tx:
                        tx.execute("INSERT INTO t VALUES (?)", (n * 100 + i,))
                        # 持锁一会儿，制造写锁竞争（旧实现这里会撞 busy_timeout）
                        time.sleep(0.002)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 40
    finally:
        db.close()


def test_nested_transaction_reuses_write_lock(tmp_path):
    """同线程嵌套 transaction 不能自锁（RLock 可重入）。"""
    db = Database(tmp_path / "nested.db", strict_permissions=False)
    try:
        conn = db.connect()
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
        with db.transaction() as outer:
            outer.execute("INSERT INTO t VALUES (1)")
            with db.transaction() as inner:
                inner.execute("INSERT INTO t VALUES (2)")
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2
    finally:
        db.close()
