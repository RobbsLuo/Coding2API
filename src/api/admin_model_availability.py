"""模型可用性视图与主动探活：`GET /api/models/availability` + 探活/接管端点。
**回答的问题**：「最近 N 天哪些 (渠道, 模型) 在真实请求里被判成『上游不认这个
模型』？」——此前只有首次请求才学到的 BLOCKED 负缓存（
`credential_model_cooldowns.reason='blocked'`），没有汇总视图，也就没有
「谁下线了」的看板与恢复入口。

口径：

* 数据源是 `usage_events` 的**明细**（小时汇总没有 error_type），窗口由
  `since` 绝对时刻限定，走 `idx_usage_ts`；`days` 默认 7、上限 30，`limit`
  上限 200——聚合必须限窗口与行数，否则一张跑了一年的库会被这一个只读端点
  拖垮。
* 口径由 `stats.query.FAILURE_ERROR_TYPES` **单一真源**给出（这里的 SQL 只是
  按它拼 `IN (?,?,…)`，接口响应也从同一个常量导出，两处不可能分叉）：
  `model_not_found` 是 executor 对「上游明确说没有这个模型」（`ErrKind.BLOCKED`，
  2026-10-26 从 `invalid_request` 里独立出来）的归类，`model_capability` 是
  「这个 (渠道, 模型) 服务不了这次请求形态」（CodeArts 001001020 not multimodal，
  2026-11-03 从 INVALID 里独立出来），`upstream_blocked` 是 provider 直接
  上报的「上游不认这个模型」（在 `stats.collector.CONTROLLED_ERROR_TYPES`
  白名单里，`record()` 原样落库）。
* 分列：前三条 = 「上游不认模型」（行 `class=upstream_model`，计入疑似下线）；
  `invalid_request`（`ErrKind.INVALID` / `ErrKind.REQUEST`，上游 400 拒绝也落
  这里）单独出现时是「请求被拒」（`class=request_rejected`）——客户端写错一个
  字段就能刷出来，不能拿来证明模型下线；它只在同一 (渠道, 模型) 里**同时**有
  上游不认模型的样本时才并入疑似下线。
* `blocked` 是**现算**的：拿 `MODEL_BLOCKLIST`（热更）与记录里的模型名
  做 glob 匹配，与 `/v1/models` 的过滤同口径（归一键 / 展示名任一命中即算）。
  不在服务端缓存，改完黑名单下一次请求立即反映。

主动探活（`model_probes` 表 + `ModelProbeTask`）：

* 真实请求的失败只能「证明我这次没打通」，不能区分「上游真没有这个模型」与
  「额度耗尽 / 限流 / 网络抖动」。探活用一条最小对话把这两类分开，因此三态
  判定里 `inconclusive` **绝不**触发禁用。
* 探活与生产完全隔离：直连 provider，不写 `usage_events`、不动冷却表、不改
  健康度，结论只进独立的 `model_probes` 表。唯一的出口影响是**列表展示**：
  判死（`failed`）的 (渠道, 模型) 从 `/v1/models` 里摘掉，探活成功即恢复
  （见 `api.models.merged_entries`）。判死行由后台周期一起复探——隐藏没有
  到期时间，复探是唯一的恢复入口。
* 探活**成功**才是恢复入口：它清掉该 (渠道, 模型) 的 blocked 负缓存，模型
  立即回到池子，不必等 6–24h 的 TTL 走完。
* 人工接管（`manual != ''`）优先于自动探活：管理员点过「恢复」之后不希望
  后台又把同一结论纠回去。

目录页（`admin_model_catalog`）复用同一份聚合结果给每行补 `suspected`
字段：两边都用 `model_match.match_keys` 的候选键求交集，OpenRouter 的
`z-ai/glm-5.3` 与网关侧的 `glm-5.3` 才能对上。
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from ..audit.actions import (
    ACTION_MODEL_PROBE,
    ACTION_MODEL_PROBE_ACCOUNT,
    ACTION_MODEL_PROBE_MANUAL,
)
from ..auth.rbac import require_operator
from ..auth.throttle import ThrottledError
from ..compat.openai.request import InvalidRequest
from ..model_match import match_keys
from ..provider.naming import name_matches, normalize_model_key

# 按**模块**取口径常量（不 `from ... import 名字`）：测试改 `stats.query` 里的
# 常量时，聚合 SQL 与这里下发的 `error_types` 必须同步变化，而不是各留一份快照。
from ..stats import query as stats_queries
from ..tasks.model_probe import ModelProbeTask
from .deps import Services, csrf_protected, principal_from_request

# 窗口：默认 7 天、上限 30 天（`usage_events` 只保留一个保留期，30 天足够判断
# 「最近是不是坏了」，再宽只是把早已恢复的历史失败翻出来）。
DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 30

# 返回行数上限：按失败次数降序，超出即截断并标记 `truncated`（前端提示
# 「只看前 N 条」，而不是静默给半份表）。
DEFAULT_LIMIT = 100
MAX_LIMIT = 200

# 计入「模型级失败」的 error_type（见模块 docstring）。
# 口径的唯一真源在 `stats.query`（`FAILURE_ERROR_TYPES` / `UPSTREAM_MODEL_ERROR_TYPES`
# / `REQUEST_REJECTED_ERROR_TYPES`），本模块只引用，不再自己写一份列表。
# `context_overflow` 是客户端上下文太长，与本视图的问题（上游不认这个模型）
# 无关，不在口径内。


def _blocked(model: str, patterns: tuple[str, ...]) -> bool:
    """模型名是否命中当前黑名单（与 `/v1/models` 的过滤同口径）。

    记录里的 `model` 是请求用的对外名（归一键 / 展示名 / 别名），故同时拿
    原样与归一键去比；两边都忽略大小写（用户照展示名写 `Kimi K3` 与照
    归一键写 `kimi-k3` 应等价命中）。
    """
    names = {model, normalize_model_key(model)} - {""}
    # 与 `api.model_merge._blocked` 同口径：精确模式再去分隔符比一次
    # （`hy4flash` 与 `hy4-flash` 聚合后是同一条）。
    return any(name_matches(name, pattern)
               for name in names for pattern in patterns)


def failure_rows(services: Services, *, days: int, limit: int = DEFAULT_LIMIT,
                 now: float | None = None) -> dict[str, Any]:
    """聚合窗口内的模型级失败；`days` / `limit` 已由调用方钳制。

    返回 `{rows, since, days, truncated}`。每行带 `keys`（`model_match` 候选键），
    供目录页求交集；对外端点会把 `keys` 去掉（内部匹配细节不外泄，也避免前端
    误把它当稳定契约）。
    """
    since = int((time.time() if now is None else now) - days * 86400)
    patterns = tuple(getattr(services.settings, "blocklist_patterns", ()) or ())
    raw = services.stats_query.model_failures(since=since, limit=limit + 1)
    truncated = len(raw) > limit
    rows: list[dict[str, Any]] = []
    for item in raw[:limit]:
        failure_class, upstream, rejected = services.stats_query.classify_failure(
            item["type_failures"])
        rows.append({
            "provider": item["provider"],
            "model": item["model"],
            "failures": item["failures"],
            "last_failed_at": item["last_failed_at"],
            # 分列：`class` 决定这行归「上游不认模型」还是「请求被拒」；
            # 两个计数互斥，相加等于 failures。
            "class": failure_class,
            "upstream_failures": upstream,
            "rejected_failures": rejected,
            "error_types": [name for name in stats_queries.FAILURE_ERROR_TYPES
                            if name in item["type_failures"]],
            "type_failures": item["type_failures"],
            "suspected": failure_class == stats_queries.FAILURE_CLASS_UPSTREAM,
            "blocked": _blocked(item["model"], patterns),
            "keys": sorted(match_keys(item["model"])),
        })
    return {"rows": rows, "since": since, "days": days, "truncated": truncated}


def suspected_index(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """聚合行 → `{候选键: 疑似下线信息}`（同一键多条时取失败次数最多的一条）。

    目录页用候选键求交集，因此这里把每行的 `keys` 摊平成索引。同一键对应多条
    (渠道, 模型) 时只保留失败最多的一条：页面只需要「这条 OpenRouter 模型有
    问题、最坏是哪个渠道」，逐渠道明细留给 `/api/models/availability`。

    只收 `class == upstream_model` 的行：「只剩 `invalid_request`」是客户端参数
    写错（上游 400 拒绝也落这里），把参数错误刷出来的健康模型标成疑似下线正是
    本视图要避免的误判。
    """
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["class"] != stats_queries.FAILURE_CLASS_UPSTREAM:
            continue
        info = {"provider": row["provider"], "model": row["model"],
                "failures": row["failures"], "last_failed_at": row["last_failed_at"],
                "blocked": row["blocked"]}
        for key in row["keys"]:
            existing = index.get(key)
            if existing is None or info["failures"] > existing["failures"]:
                index[key] = info
    return index


def create_router(services: Services) -> APIRouter:
    router = APIRouter()

    @router.get("/api/models/availability")
    async def get_model_availability(days: int = DEFAULT_WINDOW_DAYS,
                                     limit: int = DEFAULT_LIMIT,
                                     principal=Depends(principal_from_request)):
        """最近 N 天模型级失败聚合（只读，operator 门槛）。

        `days` 钳到 `[1, 30]`、`limit` 钳到 `[1, 200]`：越界值不报错而是收窄
        ——这是看板端点，前端缓存里的旧参数不该把它打成 400。
        """
        require_operator(principal)
        window = max(1, min(MAX_WINDOW_DAYS, int(days)))
        capped = max(1, min(MAX_LIMIT, int(limit)))
        result = failure_rows(services, days=window, limit=capped)
        # 「上游不认模型」与「请求被拒」分列：`error_groups` 给口径 + 计数（只
        # 统计本次返回的行，`truncated=true` 时页面应提示不是全量），每行再用
        # `class` / `upstream_failures` / `rejected_failures` 落到具体分组。
        rows = [{key: value for key, value in row.items() if key != "keys"}
                for row in result["rows"]]
        return {
            "window_days": result["days"],
            "since": result["since"],
            "rows": rows,
            "truncated": result["truncated"],
            "error_types": list(stats_queries.FAILURE_ERROR_TYPES),
            "error_groups": [
                {"class": stats_queries.FAILURE_CLASS_UPSTREAM,
                 "error_types": list(stats_queries.UPSTREAM_MODEL_ERROR_TYPES),
                 "failures": sum(row["upstream_failures"] for row in rows)},
                {"class": stats_queries.FAILURE_CLASS_REJECTED,
                 "error_types": list(stats_queries.REQUEST_REJECTED_ERROR_TYPES),
                 "failures": sum(row["rejected_failures"] for row in rows)},
            ],
        }

    @router.get("/api/models/probes")
    async def list_model_probes(principal=Depends(principal_from_request)):
        """探活结论 + 当前仍生效的 blocked 负缓存（operator 门槛）。

        一次返回两份数据是为了让页面不必自己拼：`probes` 回答「上次探活什么
        时候、结论如何」，`blocked` 回答「现在还被避让的是哪些」——只看前者
        会漏掉「从未探过但正被负缓存锁着」的模型（那才是该点探活的）。
        `blocked` 按 (渠道, 模型) 聚合，`credentials` 是该结论涉及的号数
        （负缓存是逐号的，结论是模型级的）。

        **命中黑名单的行整条不返回**（口径同 `/v1/models` 的过滤）：黑名单是
        管理员「这个模型我不要了」的显式决定，它已经把自己排除在模型列表之外，
        再在探活面板里冒出来只会诱导管理员反复去救一个已主动弃用的模型。
        黑名单现读热更值，故点掉黑名单后下一次请求立即重新露出。
        """
        require_operator(principal)
        patterns = tuple(getattr(services.settings, "blocklist_patterns", ()) or ())
        rows = services.credentials.blocked_cooldowns()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["provider"], row["model"])
            if _blocked(row["model"], patterns):
                continue
            item = grouped.setdefault(key, {
                "provider": row["provider"], "model": row["model"],
                "credentials": 0, "until": 0, "hits": 0,
            })
            item["credentials"] += 1
            item["until"] = max(item["until"], row["cooling_until"])
            item["hits"] = max(item["hits"], row["hits"])
        probes = services.model_probes.all()
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for key, item in grouped.items():
            merged[key] = {**item, **(probes.get(key) or {"state": "", "failures": 0,
                                                          "last_probe_at": 0,
                                                          "last_ok_at": 0,
                                                          "last_error": "", "manual": ""})}
        # 有人工接管标记但负缓存已被清掉的行也要露出（否则「恢复」之后那一行
        # 就从页面上消失了，用户无法把它交还给自动探活）。
        for key, probe in probes.items():
            if key in merged or _blocked(key[1], patterns):
                continue
            merged[key] = {"provider": key[0], "model": key[1], "credentials": 0,
                           "until": 0, "hits": 0, **probe}
        items = sorted(merged.values(), key=lambda item: (
            item["state"] != "failed", -int(item.get("until") or 0),
            item["provider"], item["model"]))
        # 模型表降级的渠道一并透出：静态兜底在 provider 内部是「正常返回」，
        # 不在这里露出来，用户只会看到「模型列表少了几个」却查不到原因
        # （issue #56：该渠道其实一直没拿到动态模型）。
        degraded = [
            {"provider": provider_id,
             "reason": services.model_list_failure_reason.get(provider_id, ""),
             "failures": services.model_list_failures.get(provider_id, 0)}
            for provider_id, flag in sorted(services.model_list_degraded.items())
            if flag
        ]
        return {"rows": items, "degraded": degraded}

    @router.post("/api/models/probes/probe")
    async def probe_model(payload: dict, request: Request,
                          _csrf: None = Depends(csrf_protected),
                          principal=Depends(principal_from_request)):
        """立即探活一个 (渠道, 模型)（operator + CSRF + 审计）。

        真发一次最小对话，成功即清该渠道的 blocked 负缓存。这是「人工恢复」
        的显式入口：模型已恢复但 TTL 还没到（最长 24h）时，用户不必干等。
        """
        require_operator(principal)
        provider, model = _probe_target(payload)
        task = _probe_task(request)
        state, error = await task.probe_now(provider, model)
        services.audit.record(
            actor=principal.username, action=ACTION_MODEL_PROBE,
            target=f"{provider}/{model}", detail=f"state={state} {error}".strip())
        return {"provider": provider, "model": model, "state": state, "error": error}

    @router.post("/api/models/probes/manual")
    async def take_over(payload: dict, request: Request,
                        _csrf: None = Depends(csrf_protected),
                        principal=Depends(principal_from_request)):
        """人工接管一个 (渠道, 模型)（operator + CSRF + 审计）。

        `manual` 取值：`on`（接管，自动探活永久跳过）或 `off`（交还自动探活）。
        接管**不**改负缓存：用户可能只是不想让后台反复探这个模型（比如它是
        确认下线的），而不是要立刻用它。要立刻恢复请走 `/probe`。
        """
        require_operator(principal)
        provider, model = _probe_target(payload)
        manual = str(payload.get("manual") or "").strip()
        if manual not in ("on", "off"):
            raise InvalidRequest("manual must be 'on' or 'off'")
        _probe_task(request)  # 装配校验：探活任务不存在时早失败
        services.model_probes.set_manual(provider=provider, model=model,
                                         manual="manual" if manual == "on" else "")
        services.audit.record(actor=principal.username,
                              action=ACTION_MODEL_PROBE_MANUAL,
                              target=f"{provider}/{model}", detail=f"manual={manual}")
        return {"provider": provider, "model": model, "manual": manual == "on"}

    @router.post("/api/models/availability/probe")
    async def probe_account_model(payload: dict, request: Request,
                                 _csrf: None = Depends(csrf_protected),
                                 principal=Depends(principal_from_request)):
        """按账号单测一个模型（operator + CSRF + 审计 + 节流）。

        入参 `credential_id` + `model`：用**这条凭证**真发一次单轮非流式请求
        （超时 20s、不重试），回答「这个号在这个模型上现在通不通」。`model`
        可以是目录 id（`z-ai/glm-5.3`）或网关侧名（`glm-5.3`），执行层按
        `model_match.match_keys` 解析成该渠道的上游 id。结果写一行
        `usage_events`（`username=PROBE_USERNAME` = 探测来源，统计与账单按它排除），
        `error_type` 与生产失败同口径（成功为空）。

        同一 (凭证, 模型) 30s 内重复请求回 429（文案指明是探测节流，不复用登录
        限流文案），不再出网。未知凭证 / 解密失败 → 400，模型不在该渠道目录 →
        404，都是结构化错误码而非 500。
        """
        require_operator(principal)
        credential_id = str(payload.get("credential_id") or "").strip()
        model = str(payload.get("model") or "").strip()
        if not credential_id or not model:
            raise InvalidRequest("credential_id and model are required")
        probe = _account_probe(request)
        if not probe.try_acquire(credential_id, model):
            # 自带文案：复用登录限流文案会让管理员以为自己被「登录爆破」限流。
            raise ThrottledError("这个账号 + 模型刚测过，请 30 秒后再试")
        result = await probe.probe(credential_id, model)
        services.audit.record(
            actor=principal.username, action=ACTION_MODEL_PROBE_ACCOUNT,
            target=f"{credential_id}/{model}",
            detail=f"ok={result.ok} {result.error_type} {result.latency_ms}ms".strip())
        return result.as_dict()

    return router


def _account_probe(request: Request):
    """取装配好的按账号单测执行器（与后端装配共用一份凭证/统计引用）。"""
    probe = getattr(request.app.state, "account_model_probe", None)
    if probe is None:  # pragma: no cover - 生产路径恒装配；测试注入空 registry 时才有
        raise InvalidRequest("account model probe not configured")
    return probe


def _probe_target(payload: dict) -> tuple[str, str]:
    """从请求体取 (渠道, 模型)；两者都是必填字符串。"""
    provider = str(payload.get("provider") or "").strip()
    model = str(payload.get("model") or "").strip()
    if not provider or not model:
        raise InvalidRequest("provider and model are required")
    return provider, model


def _probe_task(request: Request) -> ModelProbeTask:
    """取装配好的探活任务（与后台循环同一个实例，共用 provider 与仓储）。"""
    task = getattr(request.app.state, "model_probe_task", None)
    if task is None:  # pragma: no cover - 生产路径恒装配；测试注入空 registry 时才有
        raise InvalidRequest("model probe task not configured")
    return task
