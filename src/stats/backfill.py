"""历史明细的成本回填 / 重算（一次性，见 `scripts/backfill_cost.py`）。

成本在**写入明细那一刻**按当时的价表与汇率定值落库（`usage_events.cost_usd` /
`cost_cny`，见 `pricing` / `collector`）；改动前已落库的历史明细两列是 NULL，
统计页显示 `—`。本模块用**当前**价表与汇率把历史明细一次性补齐 / 重算，让成本
覆盖全部时间范围；之后新请求走正常写入路径，不再需要回填。

与 credit 回填（`provider.trae.backfill`）同一心智：

- 只覆盖「能定价」的行（模型已收录且上报了输入 token）。不能定价的行**保持
  原样**（历史 NULL 仍是 NULL，展示层显示 `—`），绝不拿 0 冒充免费；
- 值未变化的行不重写，**幂等**——重复执行不产生更新（返回 0）；
- 本模块只管明细，不碰 `usage_hourly`；调用方在返回值 > 0 时重算小时汇总
  （`StatsCollector.rollup_hourly`）。

**口径提醒**：历史汇率与当时的价表已不可得，故这是「按今天口径重估」，不是
还原每笔请求发生时的真实花费。
"""

from __future__ import annotations

import time
from typing import Any

from ..pricing import PriceTable, estimate_cost_usd, to_cny


def _row_cost(table: PriceTable, rate: float, row: Any,
              *, trae_cache_ratio: float | None = None) -> tuple[float | None, float | None]:
    """单行 (cost_usd, cost_cny)；无法定价时 (None, None)。

    `trae_cache_ratio`：TRAE 行 `cached_tokens IS NULL`（上游不上报）时按
    `input × 比例` 折算有效命中，与实时写入路径同口径；None = 按 0 命中
    （宁可高估不低估）。其他渠道不受影响。
    """
    cached = row["cached_tokens"]
    if (cached is None and trae_cache_ratio is not None
            and row["provider"] == "trae"
            and isinstance(row["input_tokens"], int) and row["input_tokens"] >= 0
            and 0 < trae_cache_ratio <= 1):
        cached = min(int(row["input_tokens"] * trae_cache_ratio), row["input_tokens"])
    usd = estimate_cost_usd(
        table, row["model"], input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"], cached_tokens=cached,
        cache_creation_tokens=row["cache_creation_tokens"])
    if usd is None:
        return None, None
    return usd, to_cny(usd, rate)


def _changes(conn, table: PriceTable, rate: float,
             *, trae_cache_ratio: float | None = None,
             provider: str | None = None):
    """产出 (rowid, model, cost_usd, cost_cny)，只含会被改写的行（生成器）。

    不能定价的行跳过（保持原样）；已经是当前口径的行也跳过（保证幂等）。
    `provider` 非空时只处理该渠道——按「今天口径」重估会改写历史成本，
    只想修正某一个渠道（如 TRAE 缓存不再上报）时不该波及其他渠道。
    """
    sql = ("SELECT rowid, provider, model, input_tokens, output_tokens, cached_tokens, "
           "cache_creation_tokens, cost_usd, cost_cny FROM usage_events")
    params: tuple[Any, ...] = ()
    if provider is not None:
        sql += " WHERE provider = ?"
        params = (provider,)
    for row in conn.execute(sql, params):
        usd, cny = _row_cost(table, rate, row, trae_cache_ratio=trae_cache_ratio)
        if usd is None:
            continue
        if row["cost_usd"] == usd and row["cost_cny"] == cny:
            continue
        yield row["rowid"], row["model"], usd, cny


def pending_cost(conn, table: PriceTable, rate: float, *,
                 trae_cache_ratio: float | None = None,
                 provider: str | None = None) -> list[tuple[str, int, float]]:
    """预览：[(model, 条数, 合计人民币)]，只含会被改写的行。"""
    counts: dict[str, list[Any]] = {}
    for _rowid, model, _usd, cny in _changes(
            conn, table, rate, trae_cache_ratio=trae_cache_ratio, provider=provider):
        entry = counts.setdefault(model, [0, 0.0])
        entry[0] += 1
        entry[1] += cny
    return [(model, count, total)
            for model, (count, total) in sorted(counts.items())]


def recompute_costs(db, table: PriceTable, rate: float, *,
                    trae_cache_ratio: float | None = None,
                    provider: str | None = None) -> int:
    """按当前价表 / 汇率重算全部明细成本，返回改写条数（0 = 无需处理）。

    `db` 只用到 `Database` 的 `transaction()` 形态（鸭子类型），便于脚本注入
    裸连接适配器与测试。先整批物化再 `executemany`：不在遍历游标的同时改表。
    """
    with db.transaction() as conn:
        updates = [(usd, cny, rowid)
                   for rowid, _model, usd, cny in _changes(
                       conn, table, rate, trae_cache_ratio=trae_cache_ratio,
                       provider=provider)]
        if updates:
            conn.executemany(
                "UPDATE usage_events SET cost_usd = ?, cost_cny = ? WHERE rowid = ?",
                updates)
    return len(updates)


# ---------------------------------------------------------------- 小时汇总重算

# 判定「汇总行与明细不符」的列：请求数 / 成功数 / 四个 token 列。
# 不含 credit / cost：它们的 NULL 语义要按 known 计数展开比对，而重算走整行
# REPLACE（宁可多算），诊断只需回答「有没有行需要被重建」。
_GAP_MISMATCH_SQL = """
    h.requests IS NULL OR h.requests != ev.requests
    OR h.ok_count != ev.ok_count
    OR h.input_tokens != ev.input_tokens
    OR h.output_tokens != ev.output_tokens
    OR h.cached_tokens != ev.cached_tokens
    OR h.cached_input_tokens != ev.cached_input_tokens
"""

# 明细按 (小时, 用户, 渠道, 模型) 聚合——与 usage_hourly 的主键同粒度
_EVENT_HOURLY_SQL = """
    SELECT (ts / 3600) * 3600 AS hour_utc, username, provider, model,
           COUNT(*) AS requests, SUM(ok) AS ok_count,
           COALESCE(SUM(input_tokens), 0) AS input_tokens,
           COALESCE(SUM(output_tokens), 0) AS output_tokens,
           COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
           COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL
                             THEN input_tokens ELSE 0 END), 0) AS cached_input_tokens
    FROM usage_events GROUP BY 1, 2, 3, 4
"""

# 明细按 (小时, 用户, 渠道, 模型, 凭证, Key, 错误类型) 聚合——与 usage_hourly_dim
# 的主键同粒度。维度列用 `COALESCE(..., '')` 与写入路径的哨兵口径一致。
_EVENT_HOURLY_DIM_SQL = """
    SELECT (ts / 3600) * 3600 AS hour_utc, username, provider, model,
           COALESCE(credential_id, '') AS credential_id,
           COALESCE(api_key_id, '') AS api_key_id,
           COALESCE(error_type, '') AS error_type,
           COUNT(*) AS requests, SUM(ok) AS ok_count,
           COALESCE(SUM(input_tokens), 0) AS input_tokens,
           COALESCE(SUM(output_tokens), 0) AS output_tokens,
           COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
           COALESCE(SUM(CASE WHEN cached_tokens IS NOT NULL
                             THEN input_tokens ELSE 0 END), 0) AS cached_input_tokens
    FROM usage_events
    GROUP BY 1, 2, 3, 4, 5, 6, 7
"""

# 维度表比对同四列数值（维度列本身参与 JOIN 条件，不需要再比）
_GAP_MISMATCH_DIM_SQL = """
    h.requests IS NULL OR h.requests != ev.requests
    OR h.ok_count != ev.ok_count
    OR h.input_tokens != ev.input_tokens
    OR h.output_tokens != ev.output_tokens
    OR h.cached_tokens != ev.cached_tokens
    OR h.cached_input_tokens != ev.cached_input_tokens
"""


def _span(conn, table: str, column: str) -> tuple[int, int] | None:
    """表内 `column` 的 (最小, 最大)；空表返回 None。"""
    row = conn.execute(
        f"SELECT MIN({column}) AS lo, MAX({column}) AS hi FROM {table}").fetchone()
    return (row["lo"], row["hi"]) if row["lo"] is not None else None


def retention_cutoff(retention_days: int, now: int | None = None) -> int:
    """明细保留期切点（epoch 秒），与 `StatsCollector.purge_expired` 同口径。

    切点向上对齐到整小时边界：清理只删「整个小时都已过期」的明细，于是
    `hour_utc < 切点` 的小时明细必然已被整小时删除，其汇总行是永久历史。
    """
    base = int(now if now is not None else time.time())
    return ((base - retention_days * 86400) // 3600 + 1) * 3600


# 反向比对：以汇总表为驱动，找「明细侧聚合不出来的分组键」= 孤儿。
# 下界 `hour_utc >= 切点` 把已永久化的历史排除在外，避免误报。
_ORPHAN_HOURLY_SQL = f"""
    SELECT COUNT(*) AS c
    FROM usage_hourly h
    LEFT JOIN ({_EVENT_HOURLY_SQL}) ev
      ON h.hour_utc = ev.hour_utc AND h.username = ev.username
     AND h.provider = ev.provider AND h.model = ev.model
    WHERE ev.hour_utc IS NULL AND h.hour_utc >= ?
"""

_ORPHAN_DIM_SQL = f"""
    SELECT COUNT(*) AS c
    FROM usage_hourly_dim h
    LEFT JOIN ({_EVENT_HOURLY_DIM_SQL}) ev
      ON h.hour_utc = ev.hour_utc AND h.username = ev.username
     AND h.provider = ev.provider AND h.model = ev.model
     AND h.credential_id = ev.credential_id AND h.api_key_id = ev.api_key_id
     AND h.error_type = ev.error_type
    WHERE ev.hour_utc IS NULL AND h.hour_utc >= ?
"""


def orphan_counts(conn, *, retention_days: int = 45,
                  now: int | None = None) -> dict[str, int]:
    """汇总有、明细已无的孤儿行数：`{"dim_orphans": n, "hourly_orphans": n}`。

    只计明细仍在保留期内的小时（`retention_days`，默认与清理任务同为 45 天）；
    更早的汇总行视为已永久化的历史。单独成函数是因为管理台的状态轮询只需要
    这两个计数，不想付 `pending_hourly` 构造样例的代价。
    """
    cutoff = retention_cutoff(retention_days, now)
    return {
        "dim_orphans": conn.execute(_ORPHAN_DIM_SQL, (cutoff,)).fetchone()["c"],
        "hourly_orphans": conn.execute(_ORPHAN_HOURLY_SQL, (cutoff,)).fetchone()["c"],
    }


def pending_hourly(conn, limit: int = 10, *,
                   retention_days: int = 45,
                   now: int | None = None) -> dict[str, Any]:
    """诊断明细与小时汇总的缺口，供「历史重新汇总」脚本预览。

    返回：

    - `missing`：明细有、汇总里**没有该行**的分组键数；
    - `mismatched`：汇总行在，但请求数 / 令牌数与明细对不上的分组键数；
    - `dim_gaps`：全维度汇总（`usage_hourly_dim`）的缺口行数（缺行 + 不符），
      它服务按凭证 / 按 Key 统计，粒度是 7 元组，故单独计数；
    - `dim_orphans` / `hourly_orphans`：**反向**孤儿——汇总里有、明细已聚合不出的
      分组键数（全维度侧 / 小时侧）。只统计明细仍在保留期内的小时：更早的小时明细
      已被整小时清理，对应汇总行是已永久化的历史，不是脏汇总。它们不并进
      `missing` / `mismatched`，也不参与「需要重算」判定（重算走整行 REPLACE、
      不删行，消不掉孤儿）；
    - `samples`：前 `limit` 个缺口样例（便于人工确认是不是真缺）；
    - `events` / `hourly` / `hourly_dim`：明细条数与两张汇总表的行数；
    - `events_span` / `hourly_span`：两侧各自的时间跨度。

    `retention_days` / `now` 只影响孤儿计数的下界（默认 45 天 / 当前时间），
    生产调用方传运行时生效的保留期，避免与清理任务静默分叉。

    **口径**：明细只保留一个保留期，故「汇总起点晚于明细起点」意味着更早的小时既无
    明细也无汇总，无法还原（由调用方提示，不是本函数的缺口）。同理，老库升级到
    v45 之前的历史明细从未写进 `usage_hourly_dim`，需要跑一次 `rollup_hourly`
    回填（明细还在的范围内）。
    """
    gaps: list[tuple[int, str, str, str, int, bool]] = []
    for row in conn.execute(
            f"""
            SELECT ev.hour_utc, ev.username, ev.provider, ev.model, ev.requests,
                   (h.hour_utc IS NULL) AS missing
            FROM ({_EVENT_HOURLY_SQL}) ev
            LEFT JOIN usage_hourly h
              ON h.hour_utc = ev.hour_utc AND h.username = ev.username
             AND h.provider = ev.provider AND h.model = ev.model
            WHERE {_GAP_MISMATCH_SQL}
            ORDER BY ev.hour_utc, ev.username, ev.provider, ev.model
            """):
        gaps.append((row["hour_utc"], row["username"], row["provider"],
                     row["model"], row["requests"], bool(row["missing"])))
    # 全维度汇总同样比对：它服务按凭证 / 按 Key 统计，缺行会让那些页面少数据。
    # 单独计数而不是并进上面：两者粒度不同（这里是 7 元组），样例要能区分。
    dim_gaps = 0
    for _row in conn.execute(
            f"""
            SELECT ev.hour_utc, ev.username, ev.provider, ev.model,
                   ev.credential_id, ev.api_key_id, ev.error_type, ev.requests,
                   (h.hour_utc IS NULL) AS missing
            FROM ({_EVENT_HOURLY_DIM_SQL}) ev
            LEFT JOIN usage_hourly_dim h
              ON h.hour_utc = ev.hour_utc AND h.username = ev.username
             AND h.provider = ev.provider AND h.model = ev.model
             AND h.credential_id = ev.credential_id AND h.api_key_id = ev.api_key_id
             AND h.error_type = ev.error_type
            WHERE {_GAP_MISMATCH_DIM_SQL}
            """):
        dim_gaps += 1

    return {
        "missing": sum(1 for gap in gaps if gap[5]),
        "mismatched": sum(1 for gap in gaps if not gap[5]),
        "dim_gaps": dim_gaps,
        **orphan_counts(conn, retention_days=retention_days, now=now),
        "samples": gaps[:limit],
        "events": conn.execute("SELECT COUNT(*) c FROM usage_events").fetchone()["c"],
        "hourly": conn.execute("SELECT COUNT(*) c FROM usage_hourly").fetchone()["c"],
        "hourly_dim": conn.execute(
            "SELECT COUNT(*) c FROM usage_hourly_dim").fetchone()["c"],
        "events_span": _span(conn, "usage_events", "ts"),
        "hourly_span": _span(conn, "usage_hourly", "hour_utc"),
    }
