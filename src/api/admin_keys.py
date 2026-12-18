"""API Key 管理：列出 / 创建 / 编辑策略 / 改配额 / 删除（明文只在创建时返回一次）。"""

from __future__ import annotations

import time
from collections.abc import Callable

from fastapi import APIRouter, Depends, Request

from ..audit.actions import (
    ACTION_API_KEY_CREATE,
    ACTION_API_KEY_DELETE,
    ACTION_API_KEY_QUOTA,
    ACTION_API_KEY_UPDATE,
)
from ..auth.access import (
    MAX_MODEL_ENTRIES,
    MAX_MODEL_NAME_LENGTH,
    normalize_allowed_ips,
    normalize_allowed_models,
)
from ..compat.openai.request import InvalidRequest
from ..db.key_update import EDITABLE_COLUMNS, update_api_key_fields
from ..engine.limits import day_start
from ..engine.model_resolver import ProviderCatalog
from ..key_quota import KeyQuota, parse_key_quota, quota_text
from ..model_alias import parse_model_aliases
from ..model_match import match_keys
from .deps import Services, csrf_protected, principal_from_request, request_ip
from .model_merge import _finalize
from .models import credential_providers, merged_entries

# 列表「窗口用量」：值是窗口覆盖的**自然日**数（含今天）。日界与配额判定同一
# 口径（北京时间 0 点，`day_start`）——`today` 只是 N=1 的退化情形，不引入
# 第二套边界（滚动 N×86400 会在「今天 00:30 查 7 天」时把 7 天前的半天算进来）。
USAGE_WINDOWS: dict[str, int] = {"today": 1, "7d": 7, "30d": 30}


def _parse_binding(raw: object, catalog: ProviderCatalog | None = None) -> str:
    """校验渠道绑定：显式放行列出的渠道；不限定请留空（空 = 自动/全部渠道）。

    纯白名单语义：逗号分隔列出要放行的渠道（`trae,codebuddy` 只放行这两家），
    不支持「排除某家、放行其余」的写法——要避开个别渠道就显式列出其余全部。
    每个渠道名都必须是本 app 已装配的渠道（内置 + 本部署的通用实例），
    重复项去重、顺序保留首次出现。
    """
    text = str(raw or "").strip()
    # 用所属 app 的 catalog 而非内置常量：`GENERIC_CHANNELS` 配的实例也是
    # 合法绑定目标，拿内置常量校验会把它们判成「未知渠道」；而进程级登记表
    # 会让先建的 app 认领后建 app 的实例。
    catalog = catalog if catalog is not None else ProviderCatalog()
    entries = [chunk.strip().lower() for chunk in text.split(",")]
    entries = [name for name in entries if name]
    if len(entries) > MAX_MODEL_ENTRIES:
        raise InvalidRequest(f"provider_binding 最多 {MAX_MODEL_ENTRIES} 条")
    names: list[str] = []
    for name in entries:
        if len(name) > MAX_MODEL_NAME_LENGTH:
            raise InvalidRequest(f"provider_binding 含过长的渠道名: {name!r}")
        if name in names:
            continue
        if name not in catalog:
            raise InvalidRequest(
                "provider_binding must be empty or a comma-separated list of "
                f"known providers: {', '.join(catalog.names)}")
        names.append(name)
    return ",".join(names)


def _parse_allowed_ips(raw: object) -> str:
    """校验并规范化来源 IP 白名单（写入时校验，读取路径只做匹配）。"""
    try:
        return normalize_allowed_ips(str(raw or ""))
    except ValueError as error:
        raise InvalidRequest(str(error)) from error


def _parse_allowed_models(raw: object) -> str:
    """校验并规范化模型白名单（fnmatch glob，逗号分隔，空 = 不限制）。"""
    try:
        return normalize_allowed_models(str(raw or ""))
    except ValueError as error:
        raise InvalidRequest(str(error)) from error


def _parse_model_aliases(raw: object, catalog: ProviderCatalog | None = None,
                         known: set[str] | None = None) -> str:
    """校验并规范化 Key 级模型别名（与全局 `MODEL_ALIASES` 同一语法与解析器）。

    保存时就拦下**写错的段**（缺 `=`、空目标、渠道不存在），而不是等请求到了
    出口才发现「别名不生效」——Key 级别名是给下游客户端固定的模型名，静默丢弃
    会让客户端一直打到旧名字上。

    目标模型名也在这里校验（`known` 非 None 时）：别名指向一个目录里没有的
    模型，存下来只会让客户端一直打到一个必然 404 的名字上。`known` 为 None
    表示调用方拿不到目录（冷启动一条都没拉到），此时只校验结构。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    for chunk in text.split(";"):
        if not chunk.strip():
            continue
        if "=" not in chunk:
            raise InvalidRequest(
                f"model_aliases 段 {chunk.strip()!r} 缺少 `=`（格式：对外名=模型@渠道）")
    catalog = catalog if catalog is not None else ProviderCatalog()
    try:
        aliases = parse_model_aliases(text, catalog)
    except Exception as error:  # noqa: BLE001 - 解析器刻意宽容，这里只是兜底
        raise InvalidRequest(f"model_aliases 无法解析：{error}") from error
    if not aliases:
        raise InvalidRequest(
            "model_aliases 没有可用的别名段（每段形如 `对外名=模型`，"
            f"渠道只能是 {', '.join(catalog.names)} 之一）")
    if known is not None:
        missing = [alias.name for alias in aliases.values()
                   if not match_keys(alias.model) & known]
        if missing:
            raise InvalidRequest(
                f"model_aliases 的目标模型不存在：{', '.join(sorted(missing))}"
                "（只能指向当前渠道能提供的模型名）")
    return text


def _known_model_keys(services: Services) -> set[str] | None:
    """当前渠道真能提供的模型 → 候选键集合；目录一条都没有时返回 None。

    口径与 `/v1/models` / 目录页的 `available` 一致（`match_keys` 候选键），
    故「别名目标存在」与「列表里看得到这个模型」是同一个判据。

    返回 None（而不是空集）是**冷启动豁免**：进程刚起、模型目录还没拉到任何
    一条时任何目标都会被判「不存在」，那会让管理台在启动窗口内无法保存别名。
    """
    keys: set[str] = set()
    for entry in merged_entries(services, credential_providers(services)):
        _finalize(entry)
        keys |= match_keys(entry["id"], entry["meta"].get("name"))
        for raw_id in entry["raw_ids"].values():
            keys |= match_keys(raw_id)
    return keys or None

def _parse_expires_at(raw: object) -> int | None:
    """校验到期时间：null/空 = 永不过期；否则必须是正的 epoch 秒。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise InvalidRequest("expires_at must be a unix timestamp in seconds or null")
    value = int(raw)
    if value <= 0:
        raise InvalidRequest("expires_at must be a positive unix timestamp")
    return value


def _parse_quota(raw: object) -> KeyQuota:
    """校验 Key 配额（dict 或 JSON 文本；空 = 不限制），错误归一为 400。"""
    try:
        return parse_key_quota(raw)
    except ValueError as error:
        raise InvalidRequest(str(error)) from error


def _quota_detail(quota: KeyQuota) -> str:
    """审计明细：一行可读短句（全关 = 清除配额）。"""
    labels = (("daily_requests", "每日请求"), ("daily_tokens", "每日 token"),
              ("daily_cost_usd", "每日成本 USD"), ("rpm", "RPM"),
              ("tpm", "TPM"), ("max_concurrency", "并发"))
    parts = [f"{label} {getattr(quota, name):g}"
             for name, label in labels if getattr(quota, name)]
    return "；".join(parts) or "清除配额"


def _policy_detail(name: str, binding: str, allowed_ips: str,
                   allowed_models: str, expires_at: int | None,
                   quota: KeyQuota, model_aliases: str = "") -> str:
    """创建审计明细：一行可读摘要，回答「这把 Key 是谁、能干什么」。

    Key 明文只在创建响应里返回一次，事后追责只能靠审计行——不含策略摘要的
    `api_key.create` 记录回答不了「这把能刷无限制模型的 Key 是谁建的」。
    """
    parts = [f"名称 {name or '(未命名)'}"]
    if binding:
        parts.append(f"绑定渠道 {binding}")
    if allowed_ips:
        parts.append(f"来源 IP {allowed_ips}")
    if allowed_models:
        parts.append(f"模型白名单 {allowed_models}")
    if model_aliases:
        parts.append(f"模型别名 {model_aliases}")
    parts.append(f"到期 {expires_at}" if expires_at else "永不过期")
    parts.append(_quota_detail(quota))
    return "；".join(parts)


# 编辑接口的字段解析器：与创建共用同一套校验/规范化（渠道绑定小写化、IP
# 网段收敛、模型名去重、到期时间正数化），两处口径不会漂移。
_KEY_FIELD_PARSERS: dict[str, Callable[[object], object]] = {
    "name": lambda raw: str(raw or ""),
    "provider_binding": _parse_binding,
    "allowed_ips": _parse_allowed_ips,
    "allowed_models": _parse_allowed_models,
    # 目标模型名要对着当前目录校验（`_known_model_keys`），故不是纯 lambda：
    # 目录在保存那一刻取快照，与 `/v1/models` 同口径。
    "model_aliases": _parse_model_aliases,
    "expires_at": _parse_expires_at,
}


def _parse_field(field: str, raw: object, catalog: ProviderCatalog,
                 known: set[str] | None) -> object:
    """编辑接口的单字段解析：两个字段要额外上下文（渠道目录 / 现有模型键）。"""
    if field == "provider_binding":
        return _parse_binding(raw, catalog)
    if field == "model_aliases":
        return _parse_model_aliases(raw, catalog, known)
    return _KEY_FIELD_PARSERS[field](raw)

# 审计 detail 里的字段名与「空值」文案：`''` 直接打印读不出含义
# （`来源 IP → ` 到底是不限制还是没改？）。
_FIELD_LABELS: dict[str, str] = {
    "name": "名称",
    "provider_binding": "绑定渠道",
    "allowed_ips": "来源 IP",
    "allowed_models": "模型白名单",
    "model_aliases": "模型别名",
    "expires_at": "到期",
}
_FIELD_EMPTY_TEXT: dict[str, str] = {
    "name": "(未命名)",
    "provider_binding": "自动",
    "allowed_ips": "不限制",
    "allowed_models": "不限制",
    "model_aliases": "未配置",
    "expires_at": "永不过期",
}


def _field_text(field: str, value: object) -> str:
    """审计 detail 的单字段展示形态（空值给语义化文案）。"""
    if field == "expires_at":
        return f"到期 {value}" if value else _FIELD_EMPTY_TEXT[field]
    return str(value or "") or _FIELD_EMPTY_TEXT[field]


def _change_detail(before: dict, changes: dict) -> list[tuple[str, str]]:
    """实际变化的字段 → `[(字段名, 一行可读 diff)]`。

    值没变的字段不算变化：「名称 laptop → laptop」这种记录只会把真实改动淹没。
    """
    detail: list[tuple[str, str]] = []
    for field in EDITABLE_COLUMNS:
        if field not in changes or changes[field] == before.get(field):
            continue
        detail.append((field, f"{_FIELD_LABELS[field]} "
                              f"{_field_text(field, before.get(field))} → "
                              f"{_field_text(field, changes[field])}"))
    return detail


def _usage_since(window: str, now: int) -> int:
    """窗口起点：含今天在内的最近 N 个自然日（北京时间 0 点起，`today` 即 N=1）。

    `day_start` 是 UTC+8 固定偏移（无夏令时），因此「前 N-1 天」直接减
    `(N-1) * 86400` 秒，不会跨时区算错。
    """
    days = USAGE_WINDOWS.get(window)
    if days is None:
        raise InvalidRequest(f"window must be one of {', '.join(USAGE_WINDOWS)}")
    return day_start(now) - (days - 1) * 86400



def create_router(services: Services) -> APIRouter:
    router = APIRouter()
    api_keys = services.api_keys

    catalog = services.provider_catalog

    @router.get("/api/api-keys")
    async def list_keys(sort: str | None = None, order: str | None = None,
                        limit: int = 50, offset: int = 0,
                        window: str = "today",
                        principal=Depends(principal_from_request)):
        # 分页：total 供前端算页数
        rows = api_keys.list_for(principal.username, sort=sort, order=order,
                                 limit=limit, offset=offset)
        # 列表「窗口用量」：一次批量聚合（不是逐行查库）。只算当前页的 Key，
        # 口径与配额判定同一自然日边界（北京时间 0 点起）；窗口只是把起点
        # 往前挪 N-1 天，明细保留期 ≥ 45 天，30d 完全在留存范围内。
        since = _usage_since(window, int(time.time()))
        usage_map = services.key_usage.map_for(
            [row["id"] for row in rows], since=since)
        for row in rows:
            used = usage_map.get(row["id"])
            row["usage"] = {
                "requests": used.requests if used else 0,
                "tokens": used.tokens if used else 0,
                "cost_usd": round(used.cost_usd, 6) if used else 0.0,
            }
        return {"api_keys": rows, "window": window,
                "total": api_keys.count_for(principal.username),
                # 渠道绑定的合法取值：与 `_parse_binding` 同一份目录（内置渠道 +
                # 本部署的通用上游实例）。前端不能穷举后者，故由后端下发。
                "providers": list(catalog.names)}

    @router.post("/api/api-keys")
    async def create_key(payload: dict, request: Request,
                         _csrf: None = Depends(csrf_protected),
                         principal=Depends(principal_from_request)):
        # 先解析再创建：写库前校验全部通过，避免半成品行（create 是一次 INSERT，
        # 但配额/白名单校验失败会让请求 400 而 Key 已经发出去）。
        binding = _parse_binding(payload.get("provider_binding"), catalog)
        allowed_ips = _parse_allowed_ips(payload.get("allowed_ips"))
        allowed_models = _parse_allowed_models(payload.get("allowed_models"))
        model_aliases = _parse_model_aliases(payload.get("model_aliases"), catalog,
                                             _known_model_keys(services))
        expires_at = _parse_expires_at(payload.get("expires_at"))
        quota = _parse_quota(payload.get("quota"))
        created = api_keys.create(
            principal.username, str(payload.get("name") or ""),
            provider_binding=binding, allowed_ips=allowed_ips,
            allowed_models=allowed_models, expires_at=expires_at,
            quota=quota_text(quota), model_aliases=model_aliases)
        # 发 Key 是「造了一把进网关的凭据」，必须留痕：明文只返回这一次，
        # 事后只能靠审计行回答「这把能刷全模型的 Key 是谁建的、什么时候」。
        services.audit.record(
            actor=principal.username, action=ACTION_API_KEY_CREATE,
            target=created["id"],
            detail=_policy_detail(str(payload.get("name") or ""), binding,
                                  allowed_ips, allowed_models, expires_at, quota,
                                  model_aliases),
            ip=request_ip(request, services.settings))
        return created          # 明文只在此返回一次

    @router.put("/api/api-keys/{key_id}")
    async def update_key(key_id: str, payload: dict, request: Request,
                         _csrf: None = Depends(csrf_protected),
                         principal=Depends(principal_from_request)):
        """按字段增量更新一把 Key 的策略（名称 / 渠道绑定 / 两个白名单 / 到期时间）。

        **「未提供」与「显式清空」**：字段不在请求体里 = 保持原值；在请求体里
        给空串（`expires_at` 给 `null`）= 清空该项（名称清空、绑定回到自动、
        白名单恢复不限制、永不过期）。刻意不用 `None` 当「未提供」的哨兵——
        `null` 本身就是 `expires_at` 的合法清空值，两者在 JSON 上无法区分，
        只能逐字段 `in payload` 判断。

        改的是鉴权路径**每次现读**的那几列，因此改完下一个请求即生效：鉴权
        (`ApiKeyRepository.authenticate`) 不缓存策略。若将来给鉴权加缓存，
        必须在这里同步失效，否则撤销白名单要等缓存过期。

        明文 Key 与 id 不可改：明文只在创建响应里返回一次，id 是审计归属；
        换策略不需要「删键重建」（重建会签发新明文并让旧 Key 立即失效）。
        """
        # 先取原值：既做存在性/归属校验，也是审计 diff 的 before 侧。
        row = next((item for item in api_keys.list_for(principal.username)
                    if item["id"] == key_id), None)
        if row is None:
            raise InvalidRequest("api key not found")
        unknown = sorted(set(payload) - set(EDITABLE_COLUMNS))
        if unknown:
            # 静默忽略会让「用 PUT 改配额」看起来成功了：明确指回专用端点。
            raise InvalidRequest(
                f"不可编辑的字段: {', '.join(unknown)}"
                f"（可编辑: {', '.join(EDITABLE_COLUMNS)}；"
                "配额请用 PUT /api/api-keys/{key_id}/quota）")
        known = _known_model_keys(services) if "model_aliases" in payload else None
        changes = {field: _parse_field(field, payload[field], catalog, known)
                   for field in EDITABLE_COLUMNS if field in payload}
        diffs = _change_detail(row, changes)
        if not diffs:
            # 没提供字段 / 提供了但值没变：不写库、不留审计（空改动记录只会
            # 把真实变更淹没在审计流水里）。
            return {"ok": True, "changed": []}
        # 并发删除的竞态兜底：上面的 SELECT 到 UPDATE 之间 Key 可能已被删。
        if not update_api_key_fields(api_keys, key_id, principal.username, changes):
            raise InvalidRequest("api key not found")
        services.audit.record(
            actor=principal.username, action=ACTION_API_KEY_UPDATE, target=key_id,
            detail="；".join(text for _, text in diffs),
            ip=request_ip(request, services.settings))
        return {"ok": True, "changed": [field for field, _ in diffs]}

    @router.put("/api/api-keys/{key_id}/quota")
    async def set_key_quota(key_id: str, payload: dict,
                            _csrf: None = Depends(csrf_protected),
                            principal=Depends(principal_from_request)):
        """整体替换一把 Key 的配额（空配置 / 全 0 = 清除配额）。

        只改 `api_keys.quota` 一列；鉴权读路径每次请求现读该列，因此改完
        **下一请求**即生效（速率类窗口计数不重置——已占用的名额仍按原样
        滑出窗口，这与「调高限额」的预期一致）。
        """
        quota = _parse_quota(payload.get("quota"))
        if not api_keys.set_quota(key_id, principal.username, quota_text(quota)):
            raise InvalidRequest("api key not found")
        services.audit.record(actor=principal.username, action=ACTION_API_KEY_QUOTA,
                              target=key_id, detail=_quota_detail(quota))
        return {"ok": True, "quota": quota.as_dict()}

    @router.delete("/api/api-keys/{key_id}")
    async def delete_key(key_id: str, request: Request,
                         _csrf: None = Depends(csrf_protected),
                         principal=Depends(principal_from_request)):
        # 先捞名字（删完就查不到了）：审计行只留 id，事后对不上「被删的是哪把」。
        deleted_name = ""
        for row in api_keys.list_for(principal.username):
            if row["id"] == key_id:
                deleted_name = row["name"]
                break
        if not api_keys.delete(key_id, principal.username):
            raise InvalidRequest("api key not found")
        services.audit.record(
            actor=principal.username, action=ACTION_API_KEY_DELETE, target=key_id,
            detail=f"名称 {deleted_name or '(未命名)'}",
            ip=request_ip(request, services.settings))
        return {"ok": True}

    return router
