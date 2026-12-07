"""Responses 多轮会话前缀缓存的持久化（`previous_response_id` 命中拼接）。

表 `response_sessions` 一行 = 一次成功响应的「下一轮拼接最小前缀」：所属
api key / 模型 / chat messages（不含每轮重发的 instructions system 消息）/
输出正文。`get` 要求 `response_id + api_key_id + model` 三者一致，跨 Key 或
跨模型一律按未命中处理（不泄露内容、不做跨租户复用）。

**淘汰就地做**（写入时）：先删该 Key 下超过 TTL 的行，再按 `created_at` 从旧
到新删到条数上限。TTL 与上限由调用方从 `Settings` 传入（本模块只存取，不做
配置判定）——同一份配置在管理台热更后立即生效，不必重建仓储。

工具调用轮次不落缓存（无法只用正文无损还原 assistant 的工具调用结构）：那是
出口层的语义判断，这里不做；本模块对「存了什么」保持中立。
"""

from __future__ import annotations

import json
import time
from typing import Any

from .conn import Database


class ResponseSessionRepository:
    """`response_sessions` 表的读写（存前缀、按三键取、写入时淘汰）。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    def put(self, response_id: str, *, api_key_id: str, model: str,
            messages: list[dict[str, Any]], output: str, ttl_seconds: int,
            max_per_key: int, now: int | None = None) -> None:
        """落一条前缀并就地淘汰。

        `response_id` / `api_key_id` 为空时不写：没有 Key 上下文（内部调用 /
        测试替身）的行永远不可能被命中，写进去只是垃圾。
        """
        if not response_id or not api_key_id:
            return
        stamp = int(now if now is not None else time.time())
        key = str(api_key_id)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO response_sessions"
                " (response_id, api_key_id, model, prefix, output, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (response_id, key, model,
                 json.dumps(messages, ensure_ascii=False), output, stamp))
            # TTL：`<=` 让 ttl=0 时不留下任何行（语义 = 立即失效）
            conn.execute(
                "DELETE FROM response_sessions WHERE api_key_id = ? AND created_at <= ?",
                (key, stamp - int(ttl_seconds)))
            # 条数上限：只留该 Key 最近的 N 条；上限 <=0 时子查询为空 → 全删
            conn.execute(
                "DELETE FROM response_sessions WHERE api_key_id = ? AND response_id"
                " NOT IN (SELECT response_id FROM response_sessions"
                "         WHERE api_key_id = ?"
                "         ORDER BY created_at DESC, response_id DESC LIMIT ?)",
                (key, key, max(0, int(max_per_key))))

    def get(self, response_id: str, *, api_key_id: str, model: str,
            ttl_seconds: int, now: int | None = None) -> dict[str, Any] | None:
        """按三键取未过期前缀；未命中 / 数据损坏一律返回 None（按未命中 400）。

        坏行不能把 400 变成 500：`prefix` 是 JSON 文本，写坏就当这条缓存不存在。
        """
        stamp = int(now if now is not None else time.time())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT prefix, output FROM response_sessions"
                " WHERE response_id = ? AND api_key_id = ? AND model = ?"
                " AND created_at > ?",
                (response_id, str(api_key_id), model, stamp - int(ttl_seconds)),
            ).fetchone()
        if row is None:
            return None
        try:
            messages = json.loads(row["prefix"])
        except (TypeError, ValueError):
            return None
        if not isinstance(messages, list):
            return None
        return {"messages": messages, "output": row["output"]}
