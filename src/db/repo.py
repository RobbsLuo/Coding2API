"""凭证与 API Key 的持久化访问（手写 SQL）。

凭证内容以 Fernet 密文入库；解密只发生在引擎侧，provider 不接触数据库。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..audit.actions import ACTION_CREDENTIAL_AUTO_SUSPEND
from ..auth.access import model_allowed, model_matched
from ..auth.api_key import digest_api_key, generate_api_key, preview_api_key
from ..db.crypto import CredentialCipher, CredentialDecryptError
from ..engine.scheduler import (
    UPSTREAM_COOLDOWN_KINDS,
    Candidate,
    ErrorOutcome,
    ModelCooldown,
    expiring_credits,
    expiry_windows,
)
from ..provider.base import ErrKind, Quota, health_score
from ..provider.credential_fields import sanitize_credential_data
from ..provider.token_expiry import credential_token_times
from ..request_context import get_request_id
from ..sorting import sort_rows, sql_order
from ..tags import tags_text, tags_value

logger = logging.getLogger(__name__)


def _now(now: int | None) -> int:
    """调用方缺省时取当前 epoch 秒；显式传 0 时保留 0（不被当成缺省）。"""
    return int(now if now is not None else time.time())


def _clear_model_cooldowns(conn: Any, credential_id: str) -> None:
    """清掉该凭证的全部 (凭证, 模型) 冷却行。

    模型级冷却没有外键级联，所以删除凭证 / 硬禁用 / 账号级冷却 / 显式恢复
    都必须显式清理——否则重建同 id 凭证会继承旧的模型冷却，残留行还会拖慢
    留存清理。
    """
    conn.execute("DELETE FROM credential_model_cooldowns WHERE credential_id = ?",
                 (credential_id,))


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# 凭证可用性时间线（credential_events）的事件枚举。
#
# 只放**代码里真实存在**的状态迁移（写入点见 CredentialRepository 各函数），
# 不造上游从未告知的归因——和 credit_events 的 source 同一纪律。`revived`
# 同时覆盖普通/强制人工恢复，force 与否写在 detail 里（不拆成两个语义近似的
# 枚举值，否则按 event 过滤时要把两段历史拼起来才算「恢复过」）。
CREDENTIAL_EVENT_KINDS: frozenset[str] = frozenset({
    "cooldown_start",   # 账号级 / (凭证, 模型) 级冷却开始
    "cooldown_end",     # 冷却到期回收 / 负缓存被清除
    "hard_failure",     # 硬禁用（session 死亡 / 上游风控）
    "revived",          # 人工恢复（force 与否见 detail）
    "enabled",          # 管理台用户软开关：启用
    "disabled",         # 管理台用户软开关：停用
})

# 时间线保留期（天）。刻意**不**接 hot setting：保留期是运维口径的一致性
# 约定（与请求明细同一量级），改它要连带重算统计口径；走常量避免与
# runtime_settings 的其它改动面冲突。RetentionTask 每轮按它裁剪。
CREDENTIAL_EVENT_RETENTION_DAYS = 30


def _record_credential_event(
    conn: Any, credential_id: str, event: str, *, reason: str = "",
    model: str | None = None, detail: str = "", now: int | None = None,
) -> None:
    """在**同一事务**内落一行可用性时间线（调用方持有写连接）。

    为什么不另开事务：时间线必须与它所描述的状态 UPDATE 原子生效——否则
    出现「冷却写了、时间线没写」（解释不了）或「时间线写了、状态没写」
    （凭空多一条历史）都会让排障结论跑偏。

    `reason` 只放脱敏枚举（ErrKind / model / blocked / expired），**绝不写
    上游响应正文**（正文可能回显凭证片段）；`detail` 是可读短句，同样禁止
    凭证明文。`request_id` 取自请求上下文（后台任务为 None）。
    """
    conn.execute(
        "INSERT INTO credential_events "
        "(id, credential_id, ts, event, reason, model, detail, request_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (_new_id("cevt"), credential_id, _now(now), event, reason, model, detail,
         get_request_id()))


# API Key `last_used_at` 的写库节流窗口（秒）：见 `ApiKeyRepository.authenticate`。
_LAST_USED_THROTTLE_SECONDS = 60


def _model_glob_ok(allowed_models: str, model: str | None,
                   blocked_models: str = "") -> bool:
    """该凭证的账号级模型白名单 / 黑名单是否放行本次请求模型。

    为什么选在**候选生成层**（`candidates()`）而不是调度器：调度器只拿
    `Candidate` 快照排序，模型名要到 `executor` 才知道；而候选集是「本次请求
    有哪些号可选」的唯一出口——在这里按模型收窄，调度器/半开探测/限额护栏
    都自然只看到合规的号，且**不产生任何状态副作用**（不硬禁用、不写冷却），
    与「模型被封就整号停用」的旧做法正好相反。

    白名单与黑名单是**交集**、黑名单优先：一个号被某模型封了（11102 负缓存 /
    6004 模型限流）时只摘掉那一个模型，其余模型照常可用。

    `model` 为空或 `auto`（请求没点名具体模型）：无法归因，放行——模型名由
    引擎解析后再收窄，不能因为「暂时不知道」就把整个池子摘空。
    """
    if not model or model.strip().lower() == "auto":
        return True
    if not model_allowed(model, allowed_models):
        return False
    # 黑名单语义相反：**命中**才摘掉（`model_matched` 在空列表时恒 False）。
    return not model_matched(model, blocked_models)


def _ladder_text(ladder: list[tuple[int, float]] | None) -> str | None:
    """到期阶梯落库：[[epoch, 剩余积分], ...]；无到期信息的渠道写 NULL。"""
    if not ladder:
        return None
    return json.dumps([[end, remaining] for end, remaining in ladder])


def _refreshable_flag(credential_data: dict[str, Any]) -> int | None:
    """该凭证结构上**能不能续期**：None = 未知/可续期，1 = 结构性不可续期。

    判定只看凭证 JSON 里有没有刷新凭据，不看渠道 id——同一渠道两种形态并存
    （CodeBuddy 既有 OAuth 登录也有手工粘贴的 bearer-only token；灵犀 / 小浣熊
    是 Cookie 会话）。凭据字段名各渠道不同，这里用**任一出现即算有**的并集：

    - OAuth 系（CodeBuddy / TRAE / Qoder / CodeArts / OfficeAce / Qwen /
      MiniMax）：`refresh_token`；TRAE 落库用驼峰 `refreshToken`
      （`TraeCredential.to_dict()`），漏掉它会把带刷新凭据的 TRAE 号误标
    - 长期宿主凭据：Copilot 的 `github_token`（现换短期 Copilot token）、
      灵犀 `wps_sid`、小浣熊 `access_token`——三者本身就是长期会话凭据，
      由上游会话续命，不存在「续期」这一步 → 也算可续期
    - 无凭证渠道（zen / kilo 虚拟凭证）：结构上无到期概念

    **不认驼峰 `accessToken`**：bearer-only 的手工 token 也有它，加了会把真·
    不可续期的凭证误判成可续期，掩盖问题。

    因此**只在「有到期时间、却一个刷新凭据都没有」时**判不可续期。这样
    bearer-only 的手工 token（有 `exp` 但无 `refresh_token`）会被标出来，
    而「上游没给到期信息」（`token_expires_at` 为 0/未知）的行保持 NULL——
    没有到期时间就没有「到期后能不能续」的问题，标出来只会制造噪声。
    """
    issued_at, expires_at = credential_token_times(credential_data)
    if expires_at <= 0:
        return None
    for key in ("refresh_token", "refreshToken", "github_token",
                "wps_sid", "access_token"):
        value = credential_data.get(key)
        if isinstance(value, str) and value.strip():
            return None
    return 1


def _login_secret_flag(credential_data: dict[str, Any]) -> int | None:
    """账号密码齐不齐：两个都非空 → 1，否则 None（= 未配置）。

    存派生标记而不是让列表页逐行解密：管理台要显示「已保存」，为一列状态把
    十几条凭证全解一遍既慢又多一处明文面。
    """
    phone = credential_data.get("phone")
    password = credential_data.get("password")
    if isinstance(phone, str) and phone.strip() and isinstance(password, str) and password:
        return 1
    return None


def _sanitize_flag(credential_data: dict[str, Any]) -> int | None:
    """凭证级指纹清洗开关的三态派生标记：1=显式开，0=显式关，None=跟随全局。

    与 `CodeBuddyCredential.from_dict` 同口径：只认真正的 bool，字符串等脏值
    按未设置（None）处理。存派生列供列表页免解密回显，写入口随凭证 JSON
    同步更新（同 `login_secret`）。
    """
    value = credential_data.get("sanitize_markers")
    if isinstance(value, bool):
        return int(value)
    return None


def _ladder_value(text: str | None) -> list[tuple[int, float]] | None:
    """读回到期阶梯。缺失、迁移前的空值或历史脏数据一律当「无到期信息」，
    不能让一行坏数据把整个选号流程拖崩。"""
    if not text:
        return None
    try:
        items = json.loads(text)
    except ValueError:
        return None
    # 合法 JSON 但不合形状（`"5"` / `null` / `[["x",5]]`）同样当脏数据：
    # 迭代非列表会抛 TypeError、int(item[0]) 会抛 ValueError，两者都必须
    # 归一为 None，否则 candidates()/pool_counts()/list_all() 一起崩。
    if not isinstance(items, list):
        return None
    ladder: list[tuple[int, float]] = []
    for item in items:
        if not (isinstance(item, list) and len(item) == 2):
            continue
        try:
            ladder.append((int(item[0]), float(item[1])))
        except (TypeError, ValueError):
            continue
    return ladder


def _packages_text(packages: list[dict[str, Any]] | None) -> str | None:
    """额度包明细落库；无明细写 NULL。

    与 _ladder_text 分开：阶梯是选号指标，这里是纯展示数据（带包名）。
    """
    if not packages:
        return None
    return json.dumps(packages, ensure_ascii=False)


def _packages_value(text: str | None) -> list[dict[str, Any]] | None:
    """读回额度包明细。脏数据/历史空值一律当「无明细」，不让展示层崩掉。"""
    if not text:
        return None
    try:
        items = json.loads(text)
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


# 列表排序白名单：API 键 → 取值函数（`None` 值统一排最后，见 src/sorting.py）。
# 凭证列含派生字段（quota_expiring_credits 等），故在 Python 侧排序而非 SQL。
CREDENTIAL_SORT_KEYS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "nickname": lambda row: row["nickname"] or "",
    "provider": lambda row: row["provider"],
    "health": lambda row: row["health"],
    "enabled": lambda row: row["enabled"],
    "pinned": lambda row: row["pinned"],
    "quota_remaining": lambda row: row["quota_remaining"],
    "quota_total": lambda row: row["quota_total"],
    "quota_expiring_credits": lambda row: row["quota_expiring_credits"],
    # 0 = 上游未给到期信息，视为缺失（排最后），不当成「最早过期」
    "token_expires_at": lambda row: row["token_expires_at"] or None,
    "growth_last_run_at": lambda row: row["growth_last_run_at"] or None,
    "created_at": lambda row: row["created_at"],
}

# 纯 SQL 列表的白名单：API 键 → 列名（受控常量，用户输入永不进 SQL）。
API_KEY_SORT_COLUMNS: dict[str, str] = {
    "name": "name",
    "provider_binding": "provider_binding",
    "created_at": "created_at",
    "last_used_at": "last_used_at",
    "expires_at": "expires_at",
}

USER_SORT_COLUMNS: dict[str, str] = {
    "username": "username",
    "role": "role",
    "enabled": "enabled",
    "created_by": "created_by",
    "created_at": "created_at",
    "updated_at": "updated_at",
}

AUDIT_SORT_COLUMNS: dict[str, str] = {
    "ts": "ts",
    "actor": "actor",
    "action": "action",
    "target": "target",
    "detail": "detail",
    "ip": "ip",
    "ok": "ok",
}

ALERT_SORT_COLUMNS: dict[str, str] = {
    "ts": "ts",
    "severity": "severity",
    "rule": "rule",
    "scope": "scope",
    "message": "message",
    "delivered": "delivered",
}

CREDIT_EVENT_SORT_COLUMNS: dict[str, str] = {
    "ts": "ts",
    "window_start": "window_start",
    "delta": "delta",
    "source": "source",
}

# 变动流水的账本白名单：pool＝套餐/每日池余额（CodeArts 之外的渠道）/
# credits＝CodeArts 积分（该渠道唯一的额度来源，见 `quota_ledger`）。
# 查询侧只认这两个取值，其余回落 pool。
CREDIT_EVENT_LEDGERS: frozenset[str] = frozenset({"pool", "credits"})


def _legacy_token_facts(
    data_enc: bytes | None, cipher: CredentialCipher,
) -> tuple[int, int, int | None] | None:
    """老库行的一次性派生：`(签发, 到期, refreshable)`；解不开返回 None。

    老库升级后三列都为 NULL：读路径按需派生（只供本次响应），写回由启动时的一次
    性任务 `CredentialRepository.backfill_token_columns` 完成。**同一份密文只解
    一次**——token 时间与 refreshable 都从这一个明文对象出，不再为两列各付一次
    密码学开销。

    None = 密文损坏 / 明文非法：调用方只把展示值退化成 (0, 0, None) 且**不回写**，
    留着下次还能重试；否则一次坏密文会把这三列永久钉成「未知」。
    """
    if not data_enc:
        return None
    try:
        data = json.loads(cipher.decrypt(data_enc).decode("utf-8"))
    except (CredentialDecryptError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    issued_at, expires_at = credential_token_times(data)
    return issued_at, expires_at, _refreshable_flag(data)


def quota_ledger(provider: str) -> str:
    """该渠道的额度记在哪本账（`credit_events.ledger`）。

    CodeArts 的额度来自积分接口（`/snap-manager/v1/statistics/plugin`，内置模型
    按积分计费），小浣熊的额度来自积分余额（每请求扣 1 分），两家都记 `credits`；
    其余渠道是套餐 / 每日池口径的余额，记 `pool`。
    老库里 CodeArts 的 `pool` 行是已下线的每日 token 池口径，不再展示（量级与
    语义都和积分不同，混读会被当成同一本账的连续读数）。
    """
    return "credits" if provider in ("codearts", "raccoon", "lingxi") else "pool"


class CredentialRepository:
    def __init__(self, db, cipher: CredentialCipher) -> None:
        self._db = db
        self._cipher = cipher
        # 凭证级编辑锁：refresh / 账号切换都是「解密取整份 data → await
        # 上游 → 整份覆写 data_enc」，两个写者在 await 点交错时，后写的会用自己
        # 读到的旧快照覆盖先写的新值（典型：刷新把刚切好的账号覆盖回去）。
        # 锁只按凭证 id 分键，不同凭证互不阻塞。
        self._edit_locks: dict[str, asyncio.Lock] = {}

    def _token_facts(
        self, row, data_enc: bytes | None,
    ) -> tuple[int, int, int | None]:
        """列表页与到期告警共用：`(签发, 到期, refreshable)`，**纯读**。

        判定「需要按需派生」的口径统一为 **`token_expires_at IS NULL`**（老库未
        回填）。`refreshable` 列值为 NULL 只表示「可续期 / 未知」，**不做派生触发
        器**——否则派生结果本身为 NULL 的行会被误当成未判定，每刷新一次列表就
        白解一遍。`token_expires_at` 为 0 = 已回填但确实未知，同样不再解密。

        派生结果只用于本次响应，不再写库：写回由启动时的一次性任务
        `backfill_token_columns` 完成。读接口因此不做任何 UPDATE——SQLite 写锁
        竞争 / BUSY、只读副本部署都不会再让 GET /api/credentials 500。

        派生失败（密文坏、cipher 抛非预期异常）只记日志并退化成「未知」：读接口
        不该因为一行脏数据而整体失败。
        """
        if row["token_expires_at"] is not None:
            return row["token_issued_at"] or 0, row["token_expires_at"], row["refreshable"]
        try:
            facts = _legacy_token_facts(data_enc, self._cipher)
        except Exception as error:  # noqa: BLE001 - 读路径兜底，绝不让 GET 500
            logger.warning("凭证 %s token 时间派生失败: %s", row["id"], error)
            return 0, 0, None
        if facts is None:
            return 0, 0, None
        return facts

    def backfill_token_columns(self) -> int:
        """一次性幂等回填老库行的三列派生值；返回实际补齐的行数。

        由启动后的后台任务调用（`src/main.py`），**不在读路径上**：读接口只派生
        展示值、不写库。只碰这三列：`updated_at` 是编辑冲突检测的版本号，后台
        派生推进它会让打开中的编辑页误判「被别人改了」；`enabled/disabled/pinned`
        等运维状态同理不碰。

        `WHERE token_expires_at IS NULL` 让重复执行只处理尚未回填的行（幂等），
        也兜住并发：预刷新若在本任务读取之后刚写回真实值，这次派生不覆盖它。
        密文坏掉的行走 `_legacy_token_facts` 的 None 分支直接跳过，留着下次重试。
        """
        rows = self._db.connect().execute(
            "SELECT id, data_enc, token_expires_at, token_issued_at, refreshable "
            "FROM credentials WHERE token_expires_at IS NULL").fetchall()
        pending: list[tuple[str, int, int, int | None]] = []
        for row in rows:
            facts = _legacy_token_facts(row["data_enc"], self._cipher)
            if facts is None:
                continue
            pending.append((row["id"], *facts))
        if not pending:
            return 0
        filled = 0
        with self._db.transaction() as conn:
            for credential_id, issued_at, expires_at, refreshable in pending:
                cursor = conn.execute(
                    "UPDATE credentials SET token_expires_at = ?, token_issued_at = ?, "
                    "refreshable = ? WHERE id = ? AND token_expires_at IS NULL",
                    (expires_at, issued_at, refreshable, credential_id))
                filled += cursor.rowcount
        return filled

    def edit_lock(self, credential_id: str) -> asyncio.Lock:
        """取该凭证的编辑锁；调用方把「读 → await → 覆写」整段包在 `async with`。

        单进程事件循环内即可互斥；凭证数有限，锁表不回收（每个 id 一个空锁）。
        """
        lock = self._edit_locks.get(credential_id)
        if lock is None:
            lock = asyncio.Lock()
            self._edit_locks[credential_id] = lock
        return lock

    # ------------------------------------------------------------- 写入

    def add(self, *, provider: str, credential_data: dict, nickname: str = "",
            added_by: str = "", now: int | None = None,
            tags: list[str] | None = None) -> str:
        credential_id = _new_id("cred")
        # 落库前清掉裸控制字符：它们会进 `Authorization` 等上游请求头，
        # h11 抛 `LocalProtocolError`（httpx.TransportError 子类）→ 被判 SOFT
        # 冷却换号，表现为「这个号每次被选中都失败一次」而不是导入报错。
        credential_data = sanitize_credential_data(credential_data)
        payload = json.dumps(credential_data, ensure_ascii=False).encode("utf-8")
        created = _now(now)
        issued_at, expires_at = credential_token_times(credential_data)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO credentials (id, provider, nickname, data_enc, created_at, added_by, "
                "token_expires_at, token_issued_at, tags, login_secret, refreshable, "
                "sanitize_markers) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (credential_id, provider, nickname, self._cipher.encrypt(payload),
                 created, added_by, expires_at, issued_at, tags_text(tags or []),
                 _login_secret_flag(credential_data),
                 _refreshable_flag(credential_data),
                 _sanitize_flag(credential_data)),
            )
        return credential_id

    def set_tags(self, credential_id: str, tags: list[str],
                 *, now: int | None = None) -> bool:
        """整体替换一条凭证的标签（空列表 = 清空）。返回是否命中该凭证。

        人工编辑会推进 `updated_at`（编辑版本号）：正在编辑这条凭证的另一个
        管理页据此发现「已被他人修改」。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE credentials SET tags = ?, "
                "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                (tags_text(tags), _now(now), credential_id))
        return cursor.rowcount > 0

    def set_nickname(self, credential_id: str, nickname: str) -> bool:
        """设置凭证备注名称（空串 = 清空）。返回是否命中该凭证。

        与 tags / weight 不同，这里**不推进 `updated_at` 编辑版本号**：备注名
        只是列表展示与搜索用的别名，不是凭证编辑表单里的字段；推进版本号会
        让另一个正打开编辑页的管理员被误判「已被他人修改」（TECHNICAL.md 的
        乐观并发口径）。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE credentials SET nickname = ? WHERE id = ?",
                (nickname, credential_id))
        return cursor.rowcount > 0

    def set_routing_weight(self, credential_id: str, weight: int | None,
                           *, now: int | None = None) -> bool:
        """设置调度权重（None = 恢复默认）。返回是否命中该凭证。

        权重只影响**选号顺序**，不是准入条件：低于任一「可调度」前提（健康、
        冷却、启用）不产生任何效果，也不会把低健康度的号顶上去。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE credentials SET routing_weight = ?, "
                "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                (weight, _now(now), credential_id))
        return cursor.rowcount > 0

    def delete(self, credential_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM credentials WHERE id = ?", (credential_id,))
            # 模型级冷却没有外键级联，凭证删除后必须显式清理，
            # 否则重建同 id 凭证会继承旧的模型冷却（残留行还会拖慢留存清理）
            _clear_model_cooldowns(conn, credential_id)
        return cursor.rowcount > 0

    def set_enabled(self, credential_id: str, enabled: bool,
                    *, now: int | None = None) -> bool:
        """用户软开关。**启用会一并解除硬禁用**，停用不动硬禁用。

        为什么启用要清 `disabled`：硬禁用（`disabled=1` + `disabled_reason`）
        与软开关是两列，原先「启用」只翻 `enabled`，于是出现 `enabled=1` 且
        `disabled=1` 的僵尸态——管理台点「取消暂停」后凭证仍在池外，界面继续
        显示「已禁用 / session dead」，运维只会反复重登或反复点启用。启用是
        「我要它可用」的明确意图，必须让两列自洽。

        为什么启用还要清 `err_count`：它是连续失败计数，**不是硬禁用判据**。
        攒到 `ERR_THRESHOLD` 只让 `note_error` 给一次 OTHER 冷却（`err_count`
        随即归零），`RESTRICTED` 则拿它当指数退避的档位；硬禁用的唯一来源是
        `ErrKind.DEAD`（`note_error` 返回 `disabled=True`），而 `save_error` /
        `mark_relogin_required` 写 `disabled=1` 的那两条 UPDATE 自己就把
        `err_count` 清零了。因此这里清它不解任何禁用、也不是 revive，语义是
        「手动启用 = 这条凭证重新开始计失败」，免得一次人工复核之后还带着旧
        计数继续退避。它与上一段解 `disabled` 是两件事，只是恰好能合并进同一条
        UPDATE。

        除此以外一概不碰：账号级冷却（`cooling_*`）、模型级冷却与负缓存
        （`credential_model_cooldowns`）、`health`、用量统计都保持原值——它们
        各有专门入口（`revive` / `purge_expired_*` / `save_success`），在这里
        顺手清会绕过各自语义。新增清理前先回答：这是「启用的必要一步」吗？
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT disabled FROM credentials WHERE id = ?",
                (credential_id,)).fetchone()
            if row is None:
                return False
            if enabled:
                cleared = bool(row["disabled"])
                # err_count = 0 是「重新开始计失败」：阈值只换一次冷却，硬禁用只
                # 来自 DEAD（落库处自己已清零），与解 disabled 只是共用一条
                # UPDATE。冷却 / 模型负缓存 / health 不在此列，别往这里加清理。
                conn.execute(
                    "UPDATE credentials SET enabled = 1, disabled = 0, "
                    "disabled_reason = NULL, err_count = 0, "
                    "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                    (_now(now), credential_id))
                _record_credential_event(
                    conn, credential_id, "enabled",
                    detail=("管理台启用（同时解除硬禁用）" if cleared
                            else "管理台启用"))
            else:
                conn.execute(
                    "UPDATE credentials SET enabled = 0, "
                    "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                    (_now(now), credential_id))
                _record_credential_event(
                    conn, credential_id, "disabled", detail="管理台停用")
        return True

    def set_pinned(self, credential_id: str | None) -> bool:
        """指定唯一被 pin 的凭证（`None` = 取消指定）。

        全库至多一条 pinned：先清全部再置目标行。

        返回值 = 指定是否生效。`credential_id` 非空但库里没有这一行时返回
        False，**且不改动任何既有 pin**：否则管理员会以为「已指定」生效了，
        实际把别人的指定解除了，界面却显示成功。

        查存在性与两次写入放在同一事务里：`BEGIN IMMEDIATE` 的写锁保证
        「查到存在」到「清 pin + 置 pin」之间不被并发删除打断（否则目标行
        在清完之后被删，pin 就落空了）。
        """
        with self._db.transaction() as conn:
            if credential_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM credentials WHERE id = ?",
                    (credential_id,)).fetchone()
                if exists is None:
                    return False
            conn.execute("UPDATE credentials SET pinned = 0")
            if credential_id is not None:
                conn.execute(
                    "UPDATE credentials SET pinned = 1 WHERE id = ?",
                    (credential_id,))
            return True

    def revive(self, credential_id: str, *, force: bool = False,
               now: int | None = None) -> bool:
        """解除硬禁用（session 死亡）；冷却按来源决定是否一并清除。

        没有这个入口时，凭证一旦因 session 失效被硬禁用就只能删除重建，
        重新登录后也无法复用同一条记录。模型级冷却一并清空：管理员显式
        「恢复」的意图包含该凭证的全部模型级冷却状态。

        **账号级冷却不再无条件清除**：`cooling_kind` 属于上游点名恢复时刻的
        那几类（`UPSTREAM_COOLDOWN_KINDS`：限流/余额/权益/风控）时保留——
        实测 2026-11-03 12:22–12:23 管理员连续三次批量恢复 zen 凭证，每次都
        顺手解掉刚写入的 429 冷却（上游已点名到次日 08:00），下一次请求立刻
        再撞一次同一个 429。要强制清除走 `force=True`（前端「强制恢复」）。
        `cooling_kind` 为 NULL（老库 / 本地 OTHER 冷却）时照旧清除，与补列前一致。
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT cooling_kind FROM credentials WHERE id = ?",
                (credential_id,)).fetchone()
            if row is None:
                return False
            keep_cooldown = (not force) and row["cooling_kind"] in UPSTREAM_COOLDOWN_KINDS
            if keep_cooldown:
                conn.execute(
                    "UPDATE credentials SET disabled = 0, disabled_reason = NULL, "
                    "err_count = 0, updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                    (_now(now), credential_id))
            else:
                conn.execute(
                    "UPDATE credentials SET disabled = 0, disabled_reason = NULL, "
                    "cooling_until = NULL, cooling_kind = NULL, err_count = 0, "
                    "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                    (_now(now), credential_id))
            _clear_model_cooldowns(conn, credential_id)
            # 时间线：`revived` 同时覆盖普通/强制恢复，force 与否写在 detail；
            # reason 记「当时为什么在冷却」（上游点名的 kind 最有解释力）。
            _record_credential_event(
                conn, credential_id, "revived",
                reason="forced" if force else (row["cooling_kind"] or ""),
                detail=("人工恢复（强制清除上游点名冷却）" if force
                        else "人工恢复（保留上游点名冷却）" if keep_cooldown
                        else "人工恢复（清除本地冷却与模型级冷却）"))
        return True

    def mark_relogin_required(self, credential_id: str, reason: str) -> None:
        """标记「需重新登录」：硬禁用 + 可操作原因，停止一切自动重试。

        与 `save_error` 的 `session dead` 分支分开：那条是聊天路径按
        ErrKind.DEAD 打的通用标记，而这里由预刷新任务在确认「续期凭据已被上游
        作废」后写入**可操作**的原因（管理台直接显示在 disabled_reason 上）。

        硬禁用是必需的：RefreshTask 会跳过 disabled 的凭证，调度选号与额度
        探测同样跳过（`candidates(selectable_only=True)`），否则一条已经死了的
        凭证会继续每轮被挑中并刷屏，而唯一能救它的刷新任务反倒不再尝试。
        """
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credentials SET disabled = 1, disabled_reason = ?, err_count = 0, "
                "cooling_until = NULL, cooling_kind = NULL WHERE id = ?", (reason, credential_id))
            _clear_model_cooldowns(conn, credential_id)
            _record_credential_event(
                conn, credential_id, "hard_failure", reason="relogin_required",
                detail=f"硬禁用：{reason}")

    def save_error(self, credential_id: str, outcome: ErrorOutcome) -> None:
        """落库一次错误结果。

        `outcome.model_cooldowns` 非空表示模型级冷却：只写 (凭证, 模型) 表，
        不动账号级 cooling_until；反之账号级冷却会清空该凭证的模型级条目
        （账号级限流不允许被「切模型」绕过）。

        hard禁用（DEAD）优先写 `outcome.disabled_reason`，为空才回落历史的
        "session dead"：401/403 里有「账号被风控限制」这类重登解决不了的原因，
        管理台直接显示该字段，写错会把人引向错误的修复动作。

        写账号级冷却时同步写 `cooling_kind`（ErrKind 值）：`revive` 据此保留
        「上游点名恢复时刻」的冷却（见 `UPSTREAM_COOLDOWN_KINDS`）。
        """
        with self._db.transaction() as conn:
            if outcome.model_cooldowns:
                for model, entry in outcome.model_cooldowns.items():
                    conn.execute(
                        "INSERT INTO credential_model_cooldowns "
                        "(credential_id, model, cooling_until, hits, reason) "
                        "VALUES (?,?,?,?,?) "
                        "ON CONFLICT(credential_id, model) DO UPDATE SET "
                        "cooling_until = excluded.cooling_until, hits = excluded.hits, "
                        "reason = excluded.reason",
                        (credential_id, model, entry.cooling_until, entry.hits,
                         entry.reason))
                    # 时间线：模型级冷却按模型各落一行（账号级不动）。
                    _record_credential_event(
                        conn, credential_id, "cooldown_start", reason=entry.reason,
                        model=model,
                        detail=f"模型级冷却至 {entry.cooling_until}（第 {entry.hits} 次）")
                return
            if outcome.disabled:
                disabled_reason = outcome.disabled_reason or "session dead"
                conn.execute(
                    "UPDATE credentials SET disabled = 1, disabled_reason = ?, err_count = 0, "
                    "cooling_until = NULL, cooling_kind = NULL WHERE id = ?",
                    (disabled_reason, credential_id))
                _record_credential_event(
                    conn, credential_id, "hard_failure", reason="dead",
                    detail=f"硬禁用：{disabled_reason}")
            else:
                # `cooling_until = NULL` 的语义是「本次不动冷却」，不是「清掉冷却」：
                # 低于阈值的 OTHER 类错误（`note_error` 返回 err_count=count、
                # cooling_until=None）原来会无条件覆盖，把并发请求刚写入的
                # RESTRICTED/SOFT 冷却（2h~7d）擦成 NULL，账号立刻回池继续撞。
                # 与 `executor._note_upstream_error` 里 REQUEST 分支的顾虑同源。
                # 要**主动解除**冷却走 `revive()` / `purge_expired_*`，不靠这里。
                # `cooling_kind` 同 COALESCE 语义：本次不动冷却时也不动来源标签。
                conn.execute(
                    "UPDATE credentials SET cooling_until = COALESCE(?, cooling_until), "
                    "cooling_kind = COALESCE(?, cooling_kind), "
                    "health = COALESCE(?, health), "
                    "err_count = ? WHERE id = ?",
                    (outcome.cooling_until, outcome.cooling_kind or None,
                     outcome.health, outcome.err_count, credential_id))
                # 只有真的**新写/推后**了账号级冷却才落时间线：
                # `cooling_until=None` 表示本次不动冷却，写一条会被读成
                # 「此刻刚进冷却」，与库里的旧值自相矛盾。
                if outcome.cooling_until is not None:
                    _record_credential_event(
                        conn, credential_id, "cooldown_start",
                        reason=outcome.cooling_kind or "",
                        detail=f"账号级冷却至 {outcome.cooling_until}")
            if outcome.cooling_until is not None:
                # 账号级冷却会清掉模型级条目（不允许切模型绕过）：那些条目
                # 的「结束」由上面这条账号级 cooldown_start 一并解释，不另记
                # 逐模型 cooldown_end（否则一次账号级冷却刷出 N 条噪声）。
                _clear_model_cooldowns(conn, credential_id)

    def cool_provider(self, provider: str, *, until: int) -> int:
        """渠道级冷却：把该渠道所有凭证的账号级冷却一起推后，返回受影响行数。

        用于「整批同源账号被上游风控限制」（CodeBuddy 11140）：逐个号冷却挡不住
        下一个请求换同渠道另一个号继续撞，每次都在上游多留一条风控记录。只写
        `cooling_until`，不动 `disabled`——禁用是不可逆的人工状态，而这类限制
        会由上游自行解除，到期必须能自动回到候选。

        只在比现有冷却更晚时覆盖（`cooling_until < until`）：渠道级暂停不该
        缩短某个号已经更晚的冷却。账号级冷却出现要清掉模型级条目，否则模型级
        豁免会泄漏成「换模型绕过账号级限制」。
        """
        with self._db.transaction() as conn:
            # 先取受影响的凭证 id 再 UPDATE：UPDATE 之后谓词已不成立
            # （cooling_until 刚被推后），再查就只剩「未受影响」的行。
            affected = [row["id"] for row in conn.execute(
                "SELECT id FROM credentials WHERE provider = ? "
                "AND (cooling_until IS NULL OR cooling_until < ?)",
                (provider, until)).fetchall()]
            cursor = conn.execute(
                "UPDATE credentials SET cooling_until = ?, cooling_kind = ?, err_count = 0 "
                "WHERE provider = ? AND (cooling_until IS NULL OR cooling_until < ?)",
                (until, ErrKind.RESTRICTED.value, provider, until))
            conn.execute(
                "DELETE FROM credential_model_cooldowns WHERE credential_id IN "
                "(SELECT id FROM credentials WHERE provider = ?)", (provider,))
            for credential_id in affected:
                _record_credential_event(
                    conn, credential_id, "cooldown_start",
                    reason=ErrKind.RESTRICTED.value,
                    detail=f"渠道级冷却至 {until}（整批同源账号被上游风控限制）")
        return cursor.rowcount

    def save_success(self, credential_id: str, *, model: str | None = None) -> None:
        """成功：清账号级错误累计；`model` 命中负缓存条目时一并清除。

        模型级**限流**（6004）冷却不清除——它对齐上游的重置墙钟，成功一次
        不代表限流已解除；只有 11102 负缓存（reason 以 blocked 标记）才清。
        """
        with self._db.transaction() as conn:
            conn.execute("UPDATE credentials SET err_count = 0 WHERE id = ?", (credential_id,))
            if model:
                cursor = conn.execute(
                    "DELETE FROM credential_model_cooldowns "
                    "WHERE credential_id = ? AND model = ? AND reason = ?",
                    (credential_id, model, "blocked"))
                if cursor.rowcount > 0:
                    # 只有真的删掉了负缓存才记「冷却结束」：没命中行说明该
                    # (凭证, 模型) 本来就不在负缓存里，凭空记一条会污染时间线。
                    _record_credential_event(
                        conn, credential_id, "cooldown_end", reason="blocked", model=model,
                        detail="负缓存被清除（该模型在成功响应里出现）")

    def purge_expired_model_cooldowns(self, now: int | None = None) -> int:
        """删除已过期的 (凭证, 模型) 冷却行（留存任务每轮调用）。"""
        with self._db.transaction() as conn:
            # 先取要删的行：DELETE 之后就没法按模型/凭证补时间线了。
            expired = conn.execute(
                "SELECT credential_id, model FROM credential_model_cooldowns "
                "WHERE cooling_until <= ?", (_now(now),)).fetchall()
            cursor = conn.execute(
                "DELETE FROM credential_model_cooldowns WHERE cooling_until <= ?",
                (_now(now),))
            for row in expired:
                _record_credential_event(
                    conn, row["credential_id"], "cooldown_end", reason="expired",
                    model=row["model"], detail="模型级冷却到期")
        return cursor.rowcount

    def purge_expired_account_cooldowns(self, now: int | None = None) -> int:
        """清掉已过期的账号级 `cooling_until`（留存任务每轮调用）。

        选号本身用 `cooling_until > now` 判断，过期值不会挡住凭证，但它会
        长期留在库里：管理台列表下发的是原始值，一条几周前的陈旧冷却会让
        该行在「冷却」维度上排序失真，也让「谁在冷却」这类人工排查看到
        幽灵记录。与模型级条目分开计数，便于区分两类回收。
        """
        with self._db.transaction() as conn:
            expired = [row["id"] for row in conn.execute(
                "SELECT id FROM credentials WHERE cooling_until IS NOT NULL "
                "AND cooling_until <= ?", (_now(now),)).fetchall()]
            cursor = conn.execute(
                "UPDATE credentials SET cooling_until = NULL, cooling_kind = NULL "
                "WHERE cooling_until IS NOT NULL AND cooling_until <= ?",
                (_now(now),))
            for credential_id in expired:
                _record_credential_event(
                    conn, credential_id, "cooldown_end", reason="expired",
                    detail="账号级冷却到期")
        return cursor.rowcount

    def model_cooldowns_for(self, credential_id: str,
                            now: int | None = None) -> dict[str, int]:
        """该凭证仍在生效的模型级冷却（model → 截止 epoch），供管理台展示。"""
        rows = self._db.connect().execute(
            "SELECT model, cooling_until FROM credential_model_cooldowns "
            "WHERE credential_id = ? AND cooling_until > ?",
            (credential_id, _now(now))).fetchall()
        return {row["model"]: row["cooling_until"] for row in rows}

    def blocked_cooldowns(self, now: int | None = None) -> list[dict[str, Any]]:
        """仍在生效的 `reason='blocked'` 负缓存行（附渠道），供主动探活。

        只取 blocked：`model`（6004 模型限流）有自己的重置墙钟，探活成功一次
        不代表限流解除——那是调度器与上游时钟的事，不该被探测提前解除。
        """
        rows = self._db.connect().execute(
            "SELECT c.credential_id, c.model, c.cooling_until, c.hits, "
            "       cred.provider AS provider "
            "FROM credential_model_cooldowns c "
            "JOIN credentials cred ON cred.id = c.credential_id "
            "WHERE c.reason = 'blocked' AND c.cooling_until > ? "
            "ORDER BY c.cooling_until", (_now(now),)
        ).fetchall()
        return [dict(row) for row in rows]

    def clear_blocked(self, *, provider: str, model: str) -> int:
        """清掉某 (渠道, 模型) 的全部 blocked 负缓存行（人工恢复 / 探活成功）。

        按渠道而不是按凭证清：11102「该后端无此模型」通常随上游模型表变化，
        只清探活用的那一个号，其余号会各等一个 6h 起步的 TTL 才恢复。
        """
        with self._db.transaction() as conn:
            affected = [row["credential_id"] for row in conn.execute(
                "SELECT DISTINCT credential_id FROM credential_model_cooldowns "
                "WHERE model = ? AND reason = 'blocked' AND credential_id IN "
                "(SELECT id FROM credentials WHERE provider = ?)",
                (model, provider)).fetchall()]
            cursor = conn.execute(
                "DELETE FROM credential_model_cooldowns WHERE model = ? "
                "AND reason = 'blocked' AND credential_id IN "
                "(SELECT id FROM credentials WHERE provider = ?)", (model, provider))
            for credential_id in affected:
                _record_credential_event(
                    conn, credential_id, "cooldown_end", reason="blocked", model=model,
                    detail="负缓存被清除（人工恢复 / 探活成功）")
        return cursor.rowcount

    def save_credential_data(self, credential_id: str, credential_data: dict) -> None:
        """写回凭证 JSON，并同步 access token 的签发/到期时间。

        两个值都由凭证 JSON 派生（显式 `expires_at` 优先，回落 JWT 的 `iat`/`exp`）：
        上游没给到期信息时写 0（未知），管理台据此隐藏进度条，而不是显示假到期。

        为什么必须同时给签发时间：剩余天数会被刷新拉满，单看「还剩几天」会把
        「刚续期」读成「永远不会过期」；而且进度条需要一个满量程，只有 token
        自己的寿命（`exp - iat`）才是对的量纲，拿固定值会把 50 天的 token 画成
        永远满格。签发时间取 JWT 的 `iat`（上游不会单独回传），拿不到就是 0。
        """
        payload = json.dumps(sanitize_credential_data(credential_data),
                             ensure_ascii=False).encode("utf-8")
        issued_at, expires_at = credential_token_times(credential_data)
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credentials SET data_enc = ?, token_expires_at = ?, "
                "token_issued_at = ?, login_secret = ?, refreshable = ?, "
                "sanitize_markers = ? WHERE id = ?",
                (self._cipher.encrypt(payload), expires_at, issued_at,
                 _login_secret_flag(credential_data),
                 _refreshable_flag(credential_data),
                 _sanitize_flag(credential_data), credential_id))

    def set_web_cookie_state(self, credential_id: str, state: str | None) -> None:
        """写入/清除网页 Cookie 状态（管理台提示用，不参与调度）。

        不算人工编辑：状态由探测结果回写（`expired` 是上游会话失效），不推进
        `updated_at`——否则一次后台探测就会让打开中的编辑页误判「被别人改了」。
        """
        with self._db.transaction() as conn:
            conn.execute("UPDATE credentials SET web_cookie_state = ? WHERE id = ?",
                         (state, credential_id))

    def apply_credential_edit(self, credential_id: str, *,
                              allowed_models: str | None = None,
                              blocked_models: str | None = None,
                              expected_updated_at: int | None = None,
                              now: int | None = None) -> int | None:
        """写入账号级模型白名单并推进编辑版本号（乐观并发）。

        返回**新版本号**；`expected_updated_at` 与库里不一致（别人先保存了）时
        返回 None，一行都不改——调用方据此回 409 + 当前快照。

        `allowed_models=None` = **不动这一列**（只推进版本号）：既有调用方
        （老版管理台/脚本）只改限额、不带该字段，不能因此把别人设的白名单
        静默清成「不限制」。清空要显式传 `""`。

        `expected_updated_at=None` 是**兼容口子**：既有脚本/调用方不传版本时
        保持「最后写入者赢」的旧行为。管理台前端必须传，否则冲突检测形同虚设。

        版本号用 `MAX(now, 旧值+1)`：epoch 秒在同一秒内的两次编辑会取到同一个
        值，只看时间戳就检测不出并发写；+1 保证严格单调，同时保留「最近一次
        编辑发生在何时」的可读性。

        为什么放在仓储层而不是端点：比对与写入必须在同一条 UPDATE 里完成
        （`WHERE updated_at = ?`），拆成「先读再写」会留出竞态窗口——两个并发
        请求都能读到旧版本、然后都写成功。SQLite 的单条 UPDATE 天然原子。
        """
        stamp = _now(now)
        with self._db.transaction() as conn:
            if expected_updated_at is None:
                cursor = conn.execute(
                    "UPDATE credentials SET "
                    "allowed_models = COALESCE(?, allowed_models), "
                    "blocked_models = COALESCE(?, blocked_models), "
                    "updated_at = MAX(?, updated_at + 1) WHERE id = ?",
                    (allowed_models, blocked_models, stamp, credential_id))
            else:
                cursor = conn.execute(
                    "UPDATE credentials SET "
                    "allowed_models = COALESCE(?, allowed_models), "
                    "blocked_models = COALESCE(?, blocked_models), "
                    "updated_at = MAX(?, updated_at + 1) "
                    "WHERE id = ? AND updated_at = ?",
                    (allowed_models, blocked_models, stamp, credential_id,
                     expected_updated_at))
            if cursor.rowcount == 0:
                return None
            row = conn.execute("SELECT updated_at FROM credentials WHERE id = ?",
                               (credential_id,)).fetchone()
            return int(row["updated_at"])

    def edit_snapshot(self, credential_id: str) -> dict[str, Any]:
        """编辑版本 + 当前模型白名单快照（409 响应体的 `current` 字段）。

        只读、不含任何凭证明文：客户端拿它就能显示「现在是哪个版本、白名单是
        什么」，然后让操作员刷新后重试。凭证已被并发删除时返回空 dict——
        调用方用 `.get(..., 默认值)` 读，不必再判 None。
        """
        row = self._db.connect().execute(
            "SELECT id, updated_at, allowed_models, blocked_models "
            "FROM credentials WHERE id = ?",
            (credential_id,)).fetchone()
        return dict(row) if row is not None else {}

    def find_login_credential(self, provider: str,
                              identity: Callable[[dict[str, Any]], frozenset[str]],
                              target: frozenset[str]) -> str | None:
        """同渠道里找出同一上游账号的既有凭证（重新登录时合并用）。

        `identity` 由 provider 提供（CodeArts 用 `uid` + `domain_id|user_name`，
        OfficeAce 用 `account_id` + `principal_id`）：**不能比对整份 JSON**，
        重新登录后 access token / refresh_token / DPoP 私钥都会变，整份比对
        永远不相等。两侧都给**别名集合**、按交集判定：身份补全接口偶发失败时
        新登录只能给出兜底键，单键比较会与老行的首选键错开从而新增重复行。

        多行命中（历史遗留的重复凭证）时的优先级：先挑 `disabled=1`（正是这次
        重新登录要救的那条），再挑 `pinned`，最后取最早创建的一条（统计流水与
        变量的归属都挂在最早的 id 上）。没有身份或没有命中返回 None，调用方
        退回新增，绝不猜。
        """
        if not target:
            return None
        rows = self._db.connect().execute(
            "SELECT id, disabled, pinned, data_enc FROM credentials "
            "WHERE provider = ? ORDER BY created_at ASC", (provider,)).fetchall()
        matches: list[Any] = []
        for row in rows:
            # 解密与身份解析放在同一个 try：两者都是「这一行坏了」，处置一致
            # ——跳过这一行，不能让一条坏数据挡住登录。
            try:
                existing = json.loads(self._cipher.decrypt(row["data_enc"]).decode("utf-8"))
                if identity(existing) & target:
                    matches.append(row)
            except Exception:  # noqa: BLE001 - 坏行跳过：一条坏数据不该挡住登录
                continue
        for row in matches:
            if row["disabled"]:
                return row["id"]
        for row in matches:
            if row["pinned"]:
                return row["id"]
        return matches[0]["id"] if matches else None

    def merge_login_credential(self, credential_id: str, credential_data: dict,
                               nickname: str = "") -> bool:
        """重新登录成功后就地更新既有凭证；返回是否命中该行。

        与 `save_credential_data` 的差别是语义：重新登录 = 上游重新签发了整份
        凭证，理所当然要**解除**「需重新登录」硬禁用并清掉本地失败计数
        （`disabled` / `err_count` / 模型级负缓存），否则新凭证落库了却仍选不中。
        `enabled`（用户主动暂停）/ `pinned` / `tags` / `added_by` /
        `created_at` 一概保留——合并只换凭证内容，不改运维状态。

        **账号级冷却不走 `force`**：与 `revive(force=False)` 同口径保留
        `UPSTREAM_COOLDOWN_KINDS`（限流/余额/权益/风控）那几类——那是上游点名
        的恢复时刻，重登换的是凭证不是配额。2026-11-03 的教训是「恢复顺手解掉
        刚写入的 429 冷却 → 下一个请求立刻再撞一次」，重登是同一个动作的
        另一种入口。其余来源（本地 OTHER 冷却 / `cooling_kind` 为 NULL 的老库）
        照旧清除，与 `revive` 保持一致。

        昵称为空时保留旧值（登录接口偶尔拿不到用户名，不能因此清空展示名）。
        """
        payload = json.dumps(sanitize_credential_data(credential_data),
                             ensure_ascii=False).encode("utf-8")
        issued_at, expires_at = credential_token_times(credential_data)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT cooling_kind FROM credentials WHERE id = ?",
                (credential_id,)).fetchone()
            if row is None:
                return False
            keep_cooldown = row["cooling_kind"] in UPSTREAM_COOLDOWN_KINDS
            cooling_sql = ("" if keep_cooldown
                           else "cooling_until = NULL, cooling_kind = NULL, ")
            conn.execute(
                "UPDATE credentials SET data_enc = ?, token_expires_at = ?, "
                "token_issued_at = ?, login_secret = ?, refreshable = ?, "
                "sanitize_markers = ?, "
                f"nickname = CASE WHEN ? = '' THEN nickname ELSE ? END, "
                f"disabled = 0, disabled_reason = NULL, {cooling_sql}"
                "err_count = 0 WHERE id = ?",
                (self._cipher.encrypt(payload), expires_at, issued_at,
                 _login_secret_flag(credential_data),
                 _refreshable_flag(credential_data),
                 _sanitize_flag(credential_data), nickname, nickname,
                 credential_id))
            _clear_model_cooldowns(conn, credential_id)
        return True

    def save_quota(self, credential_id: str, quota: Quota) -> None:
        """写回额度，并顺带记一条变动流水。

        流水必须在同一事务里与前值比较：分两次读改写会与并发探测交错，
        记出「before 是别人写过的值」的错行。因此这里先取旧余额，
        再在同一个事务里 UPDATE + INSERT。账本由凭证自己的渠道决定，见
        `quota_ledger`。
        """
        with self._db.transaction() as conn:
            previous = conn.execute(
                "SELECT provider, quota_remaining, quota_probed_at "
                "FROM credentials WHERE id = ?",
                (credential_id,)).fetchone()
            conn.execute(
                "UPDATE credentials SET quota_remaining = ?, quota_total = ?, "
                "quota_cycle_end = ?, quota_expiry_ladder = ?, quota_packages = ?, "
                "web_cookie_state = ?, "
                "quota_probed_at = ?, health = ? "
                "WHERE id = ?",
                (quota.remaining, quota.total, quota.cycle_end,
                 _ladder_text(quota.expiry_ladder), _packages_text(quota.packages),
                 quota.web_cookie_state,
                 quota.probed_at,
                 health_score(quota), credential_id),
            )
            if previous is not None:
                self._record_credit_event(
                    conn, credential_id, ledger=quota_ledger(previous["provider"]),
                    before=previous["quota_remaining"], after=quota.remaining,
                    probed_at=quota.probed_at, window_start=previous["quota_probed_at"])

    @staticmethod
    def _record_credit_event(conn, credential_id: str, *, ledger: str, before, after,
                             probed_at: int, window_start: int | None) -> None:
        """比对一本账的前后余额写一条 credit_events；无变化或无法量化时不写。

        `ledger` 标明这是哪本账（pool＝套餐/每日池余额 / credits＝CodeArts 积分，
见 `quota_ledger`），两本账的数值量级与语义都不同，混读会被当成同一本账的连续读数。

        只记「有信息量」的行：
        - 首次探测（没有对照基线）→ source=sync，只是建立基线；
          此时 delta 为空，因为「从无到有」不是一次真实的余额变动。
        - 余额未变 → 不写。否则每轮探测都落一行 0，表会被噪声淹没。
        - 任一端为 NULL（探测失败后的未知）→ delta 记空但**仍记行**：
          「余额从 100 变成未知」本身就是值得追的异常。

        绝不写「签到 +5」这类归因：上游不打日志，diff 看不到分数是谁加的
        （见 schema.sql 的表注释）。
        """
        if before is None:
            # 没有对照基线：只记「基线已建立」，不算积分数。
            # 连本次值都没有（两端皆未知）→ 什么也没学到，不写。
            if after is None:
                return
            conn.execute(
                "INSERT INTO credit_events (id, credential_id, ts, window_start, "
                "before, after, delta, source, ledger) VALUES (?,?,?,?,?,?,?,'sync',?)",
                (_new_id("credit"), credential_id, probed_at, None,
                 None, after, None, ledger))
            return
        if after is not None and float(before) == float(after):
            return
        # 浮点噪声护栏：余额来自上游 JSON 的浮点运算，两次「没变」也可能差
        # 1e-13 这种量级。不挡的话会记出一堆 delta≈0 的假变动行。
        epsilon = 1e-9
        if after is not None and abs(float(after) - float(before)) < epsilon:
            return
        # 落库前按 epsilon 量级收敛：7.229999999999563 这种值直接展示会给
        # 「这数怎么这么脏」的印象，而 1e-9 位上的差异本来就不是真变化。
        delta = None if after is None else round(float(after) - float(before), 6)
        conn.execute(
            "INSERT INTO credit_events (id, credential_id, ts, window_start, "
            "before, after, delta, source, ledger) VALUES (?,?,?,?,?,?,?,'observed',?)",
            (_new_id("credit"), credential_id, probed_at,
             window_start, before, after, delta, ledger))

    def mark_probe_failed(self, credential_id: str, now: int | None = None) -> None:
        with self._db.transaction() as conn:
            conn.execute("UPDATE credentials SET quota_probed_at = ?, health = NULL WHERE id = ?",
                         (_now(now), credential_id))

    def save_growth_result(self, credential_id: str, report: str,
                           now: int | None = None) -> None:
        """记下成长中心最近一轮的汇报（列表页直接显示，不查 events 表）。"""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credentials SET growth_last_run_at = ?, growth_last_result = ? "
                "WHERE id = ?",
                (_now(now), report, credential_id))

    # ------------------------------------------------------------- 读取

    def candidates(self, providers: Iterable[str] | None = None,
                   *, selectable_only: bool = False,
                   model: str | None = None) -> list[Candidate]:
        """列出候选凭证。

        selectable_only=True 时排除硬禁用（session 死亡）与用户软关闭的凭证：
        它们不会被调度器选中，用它们去拉模型列表/探测只会白白失败。
        默认 False：签到、刷新等任务需要看到全部凭证才能正确计数 skipped。

        `model` 非空时再按账号级模型白名单收窄（见 `_model_glob_ok`）：不匹配的
        凭证**不参与本次选号**，但库里的状态一点不动——不硬禁用、不写冷却，
        下一个别的模型请求照常能选它。不传 `model` 的调用方（签到/刷新/探活/
        额度探测等后台任务）看到的是全量候选，行为与补列前一致。
        """
        rows = self._db.connect().execute(
            "SELECT id, provider, health, cooling_until, disabled, enabled, err_count, pinned, "
            "quota_remaining, quota_cycle_end, quota_expiry_ladder, routing_weight, "
            "allowed_models, blocked_models "
            "FROM credentials").fetchall()
        allowed = set(providers) if providers is not None else None
        # 模型级冷却整表读一次（表很小：只在模型限流/负缓存时才有行），
        # 按凭证聚合后挂到 Candidate 上；每选一次号查一次库会抵消选号的开销优势。
        # reason 必须一起读：note_error 靠它判断「换了原因就重新计数」，
        # 漏读会让 blocked 的 hits 每次从 1 重来（6h 退避永远不升级）。
        cooling_rows = self._db.connect().execute(
            "SELECT credential_id, model, cooling_until, hits, reason "
            "FROM credential_model_cooldowns"
        ).fetchall()
        by_credential: dict[str, dict[str, ModelCooldown]] = {}
        for cooling in cooling_rows:
            by_credential.setdefault(cooling["credential_id"], {})[cooling["model"]] = (
                ModelCooldown(cooling_until=cooling["cooling_until"], hits=cooling["hits"],
                              reason=cooling["reason"]))
        result = [
            Candidate(
                credential_id=row["id"], provider=row["provider"], health=row["health"],
                cooling_until=row["cooling_until"], disabled=bool(row["disabled"]),
                enabled=bool(row["enabled"]), err_count=row["err_count"],
                pinned=bool(row["pinned"]), cycle_end=row["quota_cycle_end"],
                quota_remaining=row["quota_remaining"],
                expiry_ladder=_ladder_value(row["quota_expiry_ladder"]),
                routing_weight=row["routing_weight"],
                model_cooldowns=by_credential.get(row["id"]),
            )
            for row in rows
            if (allowed is None or row["provider"] in allowed)
            and _model_glob_ok(row["allowed_models"], model, row["blocked_models"])
        ]
        if selectable_only:
            result = [c for c in result if c.enabled and not c.disabled]
        return result

    def provider_of(self, credential_id: str) -> str | None:
        row = self._db.connect().execute(
            "SELECT provider FROM credentials WHERE id = ?", (credential_id,)).fetchone()
        return row["provider"] if row else None

    def has_same_credential(self, provider: str, credential_data: dict[str, Any]) -> bool:
        """同渠道是否已有内容完全相同的凭证（批量导入去重用）。

        逐行解密比对是 O(渠道内凭证数)：批量导入是低频操作，且只跑一次；
        为它加指纹列/索引不划算。某行密文损坏（换过 APP_SECRET 等）时跳过该行，
        不能让一条坏数据把整批导入挡住。
        """
        rows = self._db.connect().execute(
            "SELECT data_enc FROM credentials WHERE provider = ?", (provider,)).fetchall()
        for row in rows:
            try:
                existing = json.loads(self._cipher.decrypt(row["data_enc"]).decode("utf-8"))
            except Exception:  # noqa: BLE001 - 坏行跳过，见 docstring
                continue
            if existing == credential_data:
                return True
        return False

    def pool_counts(self, now: int | None = None) -> dict[str, int]:
        """池健康计数（/healthz）：四类互斥且合计等于 total。

        口径直接复用调度器的 `Candidate.is_selectable`（不带模型过滤 = 池级
        视角），而不是另写一份 SQL——两处口径一旦分叉，健康检查会报出与
        实际选号不一致的「可用数」。判定优先级：disabled → paused → cooling
        → ready，与调度器一致（禁用/暂停优先于冷却）。
        """
        moment = _now(now)
        counts = {"total": 0, "ready": 0, "cooling": 0, "paused": 0, "disabled": 0}
        for candidate in self.candidates():
            counts["total"] += 1
            if candidate.disabled:
                counts["disabled"] += 1
            elif not candidate.enabled:
                counts["paused"] += 1
            elif not candidate.is_selectable(moment):
                counts["cooling"] += 1
            else:
                counts["ready"] += 1
        return counts

    def attention_counts(self) -> dict[str, int]:
        """侧栏角标：**需人工介入**的凭证数（`disabled` + `exhausted`）。

        - `disabled` = session 死亡硬禁用，需**重新登录**（最硬的可行动信号）。
        - `exhausted` = `health < 0`（额度耗尽）。排除 `enabled=0`（用户有意
          暂停）与「只有冷却」的号——冷却到点自愈，计入就变成永远亮着的噪声。

        ⚠️ 与 `pool_counts()` 口径**不同**：那边复用
        `Candidate.is_selectable`，只看 disabled / enabled / cooling、**不看
        health**，所以额度耗尽的号在 `/healthz` 里仍算 `ready`。本方法是
        「待办角标」的信号，不是可用数的另一种算法，两者不一致是刻意的。
        """
        row = self._db.connect().execute(
            "SELECT COALESCE(SUM(disabled = 1), 0) AS disabled, "
            "COALESCE(SUM(disabled = 0 AND enabled = 1 AND health < 0), 0) AS exhausted "
            "FROM credentials").fetchone()
        return {"disabled": int(row["disabled"]), "exhausted": int(row["exhausted"])}

    def credential_data(self, credential_id: str) -> dict[str, Any] | None:
        """取凭证明文；不存在返回 None。

        解密失败**照旧抛** `CredentialDecryptError`：它表示 APP_SECRET 换过
        或密文损坏，是需要人处理的状态（见 `webapp.handlers` 的可行动 500
        映射）。「一条坏凭证不该连累整个请求」由**调用方**处理：引擎选号
        与模型列表会捕获它并跳过该凭证（见 `executor._safe_credential_data`
        / `api.models`），而单条探测端点把它如实报给管理员。
        """
        row = self._db.connect().execute(
            "SELECT data_enc FROM credentials WHERE id = ?", (credential_id,)).fetchone()
        if row is None:
            return None
        plaintext = self._cipher.decrypt(row["data_enc"])
        # 读路径也清一遍：老库里的行是在导入期过滤之前落盘的，不清就会继续
        # 拿坏值去拼上游请求头（见 `sanitize_credential_data`）。
        return sanitize_credential_data(json.loads(plaintext.decode("utf-8")))

    def export_entry(self, credential_id: str) -> dict[str, Any] | None:
        """单条凭证导出：与 `POST /api/credentials` 的导入项同形，可原样再导入。

        复用 `import_credential` 接受的结构（`provider` + `credential` +
        `nickname` + `tags`），因此导出的文件既能备份，也能直接粘进「批量导入」。
        解密失败照旧抛 `CredentialDecryptError`，与 `credential_data` 同一口径。
        """
        row = self._db.connect().execute(
            "SELECT provider, nickname, tags, data_enc FROM credentials WHERE id = ?",
            (credential_id,)).fetchone()
        if row is None:
            return None
        plaintext = self._cipher.decrypt(row["data_enc"])
        credential = sanitize_credential_data(json.loads(plaintext.decode("utf-8")))
        # 网页 Cookie 是浏览器会话凭据（能读账号页全部数据，权限比推理 token
        # 更宽），导出件默认不带：少一处明文泄漏面，重装后重新粘贴即可。
        if row["provider"] in ("qoder", "codearts"):
            credential.pop("web_cookie", None)
        # 账号密码能直接登网页（可改密、可读全部账号数据），比推理 token 权限更宽：
        # 导出件一律不带密码，重装后重新填一次。手机号保留——它是账号身份，
        # 便于核对，且单独存在无法登录。
        credential.pop("password", None)
        return {"provider": row["provider"], "nickname": row["nickname"],
                "tags": tags_value(row["tags"]), "credential": credential}

    def nickname_of(self, credential_id: str) -> str | None:
        """单条凭证昵称（供实时流按需补名字，避免每事件拉整份列表）。

        昵称来自全局共享池（常含邮箱/手机），调用方必须自己保证「只对
        admin/operator 解析」，与 `/api/stats/events` 同口径。凭证已删除 /
        无昵称时返回 None（前端回落到 ID 前缀）。
        """
        row = self._db.connect().execute(
            "SELECT nickname FROM credentials WHERE id = ?", (credential_id,)).fetchone()
        if row is None or not row["nickname"]:
            return None
        return str(row["nickname"])

    def restricted_credentials(self, now: int | None = None) -> list[dict[str, Any]]:
        """当前处于「账号被上游风控限制」冷却中的凭证（运维告警用）。

        只读 `cooling_kind = restricted` 且尚未到期的启用凭证：这类失败即使
        冷却会自动到期，也没有「自动登录恢复」动作（200108/200109 是账号级
        风控，重登无效），必须让人看到而不是在归因面板里持续刷数。
        """
        moment = _now(now)
        rows = self._db.connect().execute(
            "SELECT id AS credential_id, provider, nickname, cooling_until, err_count "
            "FROM credentials WHERE enabled = 1 AND disabled = 0 "
            "AND cooling_kind = ? AND cooling_until IS NOT NULL AND cooling_until > ? "
            "ORDER BY cooling_until DESC",
            (ErrKind.RESTRICTED.value, moment)).fetchall()
        return [dict(row) for row in rows]

    # 自动暂停受限凭证时的降权值（负数 = 同健康档内排最后）：冷却到期后
    # HalfOpenGuard 只放 1 个探测请求（低频试运行），即使探通也先垫底，
    # 不让刚解封的账号立刻回到默认权重继续被优先选中。
    AUTO_RESTRICTED_WEIGHT = -100

    def auto_restricted_disposition(
        self, now: int | None = None, *, window_seconds: int = 48 * 3600,
        min_restricted: int = 10,
    ) -> list[str]:
        """单凭证自动处置：连续 48h 只有受限、无成功且受限 ≥10 次时暂停调度。

        只按 `account_restricted` 明细与成功行判定：命中后给该凭证写 12h 冷却
        （`cooling_kind=restricted`，冷却期内不进入候选），同时把
        `routing_weight` 压到 `AUTO_RESTRICTED_WEIGHT`（同健康档内垫底的备用号）。
        冷却到期后由 `HalfOpenGuard` 半开探测只放 1 个请求（低频试运行），
        探测成功即回池、失败再由 `note_error` 重新冷却。每一步处置都在同一事务
        写 `audit_events`（actor=`system:task:alerting`，含受限次数/窗口/新冷却
        时刻/权重）与凭证时间线。不删除、不硬禁用凭证，人工 `revive` 即可恢复。
        """
        moment = _now(now)
        since = moment - window_seconds
        rows = self._db.connect().execute(
            "SELECT credential_id, COUNT(*) AS total, "
            "SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS successes, "
            "SUM(CASE WHEN error_type = 'account_restricted' THEN 1 ELSE 0 END) "
            "AS restricted "
            "FROM usage_events WHERE ts >= ? AND ts <= ? "
            "AND credential_id IS NOT NULL AND credential_id != '' "
            "GROUP BY credential_id "
            "HAVING successes = 0 AND restricted >= ? AND total = restricted "
            "ORDER BY restricted DESC",
            (since, moment, min_restricted)).fetchall()
        paused: list[str] = []
        with self._db.transaction() as conn:
            for row in rows:
                credential_id = str(row["credential_id"])
                restricted = int(row["restricted"] or 0)
                until = moment + 12 * 3600
                cursor = conn.execute(
                    "UPDATE credentials SET cooling_until = MAX(COALESCE(cooling_until, 0), ?), "
                    "cooling_kind = ?, health = 0, "
                    "routing_weight = CASE WHEN routing_weight IS NULL "
                    "OR routing_weight > ? THEN ? ELSE routing_weight END "
                    "WHERE id = ? AND enabled = 1 AND disabled = 0",
                    (until, ErrKind.RESTRICTED.value, self.AUTO_RESTRICTED_WEIGHT,
                     self.AUTO_RESTRICTED_WEIGHT, credential_id))
                if cursor.rowcount == 0:
                    continue
                paused.append(credential_id)
                _record_credential_event(
                    conn, credential_id, "cooldown_start",
                    reason=ErrKind.RESTRICTED.value, now=moment,
                    detail="自动暂停：48h 无成功且受限次数达阈值")
                conn.execute(
                    "INSERT INTO audit_events "
                    "(id, ts, actor, action, target, detail, ip, ok) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (_new_id("audit"), moment, "system:task:alerting",
                     ACTION_CREDENTIAL_AUTO_SUSPEND, credential_id,
                     json.dumps({
                         "credential_id": credential_id,
                         "restricted": restricted,
                         "window_seconds": window_seconds,
                         "cooling_until": until,
                         "routing_weight": self.AUTO_RESTRICTED_WEIGHT,
                     }, ensure_ascii=False),
                     None, 1))
        return paused

    def restricted_provider_escalations(
        self, now: int | None = None, *, window_seconds: int = 72 * 3600,
        min_restricted: int = 20,
    ) -> list[dict[str, Any]]:
        """整个 provider 连续 72h 无成功且受限 ≥20：返回待人工确认的渠道。

        只返回数据供告警，不自动下线渠道/不删除凭证——换号、提额或临时下线
        必须人工决定并留处置记录。
        """
        moment = _now(now)
        rows = self._db.connect().execute(
            "SELECT provider, "
            "SUM(CASE WHEN error_type = 'account_restricted' THEN 1 ELSE 0 END) "
            "AS restricted, "
            "SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS successes "
            "FROM usage_events WHERE ts >= ? AND ts <= ? GROUP BY provider "
            "HAVING successes = 0 AND restricted >= ? ORDER BY restricted DESC",
            (moment - window_seconds, moment, min_restricted)).fetchall()
        return [{"provider": str(row["provider"]),
                 "error_type": "account_restricted",
                 "restricted": int(row["restricted"] or 0)}
                for row in rows]

    def list_all(
        self, *, expiring_window: int = 0, expiring_secondary_window: int = 0,
        now: int | None = None, sort: str | None = None, order: str | None = None,
        include_nickname: bool = True,
    ) -> list[dict[str, Any]]:
        """管理台列表：绝不返回明文凭证。

        `sort` / `order`：列表排序（白名单见 `CREDENTIAL_SORT_KEYS`）；未知键 /
        非法方向回落 `created_at` 升序。派生字段（到期额度等）在此可见，故排序
        放在组装之后，而不是 SQL。

        `include_nickname=False`：昵称来自全局共享池（常含邮箱/手机），只对
        admin/operator 返回，与 `/api/stats/events`、`by-credential` 口径一致；
        viewer 只看得到自己的记录，昵称对它没有用途。

        附 `quota_expiring_credits`（窗口内即将到期的积分，与调度排序第一级同源）；
        附 `quota_expiring_credits_secondary`（次窗口，主窗口打平时才参与排序的第二级）；
        附 `quota_expiry_ladder`（套餐到期阶梯，[[epoch, 剩余积分]]，按包独立到期的渠道）；
        渠道无到期信息时为 None，展示层据此隐藏。
        附 `model_cooldowns`（model → 截止 epoch），只在模型级限流/负缓存时非空。
        附 `token_expires_at` / `token_issued_at`（token 到期展示）：只下发
        绝对 epoch，剩余时间与预警阈值判定交给展示层用同一个时钟现算——否则
        服务端算好的「剩余秒数」不会随页面 tick 更新，两处口径还会漂移。
        到期时间未知时为 0（展示层隐藏，绝不当成已过期）。
        """
        # 注意：这里用 `or` 而非 `is not None`——list_all 的调用方从不传 0，
        # 而 `now=0`（epoch 起点）对它等同于「取当前时刻」是可接受的。
        now = int(now or time.time())
        rows = self._db.connect().execute(
            "SELECT id, provider, nickname, enabled, disabled, disabled_reason, pinned, "
            "health, cooling_until, cooling_kind, err_count, quota_remaining, "
            "quota_total, quota_cycle_end, "
            "quota_probed_at, growth_last_run_at, growth_last_result, created_at, added_by, "
            "quota_expiry_ladder, quota_packages, data_enc, "
            "web_cookie_state, routing_weight, login_secret, sanitize_markers, "
            "token_expires_at, token_issued_at, "
            # 编辑版本号 + 账号级模型白名单：管理台编辑对话框据此带
            # `expected_updated_at`（冲突检测）并回显 glob 列表。
            "updated_at, allowed_models, blocked_models, refreshable, "
            "tags "
            "FROM credentials ORDER BY created_at").fetchall()
        cooling_rows = self._db.connect().execute(
            "SELECT credential_id, model, cooling_until, hits, reason "
            "FROM credential_model_cooldowns WHERE cooling_until > ?", (now,)).fetchall()
        cooling: dict[str, list[dict[str, Any]]] = {}
        for item in cooling_rows:
            cooling.setdefault(item["credential_id"], []).append(
                {"model": item["model"], "cooling_until": item["cooling_until"],
                 "hits": item["hits"], "reason": item["reason"]})
        out: list[dict[str, Any]] = []
        for row in rows:
            rec = dict(row)
            # data_enc 只用于派生 token 时间，绝不进响应
            data_enc = rec.pop("data_enc", None)
            if not include_nickname:
                rec["nickname"] = ""
            # 老库行（token_expires_at IS NULL）在这里派生一次供本次响应；
            # 写回由启动时的一次性任务完成，读路径不发 UPDATE。
            issued_at, expires_at, refreshable = self._token_facts(row, data_enc)
            rec["token_expires_at"] = expires_at
            rec["token_issued_at"] = issued_at
            rec["refreshable"] = refreshable
            ladder = _ladder_value(row["quota_expiry_ladder"])
            rec["quota_expiry_ladder"] = ladder
            rec["quota_packages"] = _packages_value(row["quota_packages"])
            # 标签以列表下发（库里是逗号分隔文本）：展示层不必知道存储形态，
            # 脏数据由 tags_value 读路径容错滤掉。
            rec["tags"] = tags_value(row["tags"])
            # 凭证级指纹清洗开关（三态）：列里 1/0 → True/False，NULL → None
            # （跟随全局）。列表页据此显示「开/关/跟随全局」，不必逐行解密。
            flag = row["sanitize_markers"]
            rec["sanitize_markers"] = None if flag is None else bool(flag)
            primary, secondary = expiry_windows(expiring_window, expiring_secondary_window)
            rec["quota_expiring_credits"] = (
                None if ladder is None else expiring_credits(ladder, primary, now))
            rec["quota_expiring_credits_secondary"] = (
                None if ladder is None else expiring_credits(ladder, secondary, now))
            rec["model_cooldowns"] = cooling.get(row["id"], [])
            out.append(rec)
        # 排序在组装后做：额度占比 / 到期额度是派生字段，SQL 排不了。
        # 默认 created_at 升序，与历史行为一致。
        return sort_rows(out, sort, order, CREDENTIAL_SORT_KEYS,
                         default_key="created_at", default_desc=False)

    def expiring_tokens(self, *, within_seconds: int, now: int | None = None,
                        ) -> list[dict[str, Any]]:
        """列出 access token 将在窗口内到期的凭证（告警）。

        只收「到期时间已知且落在 (moment, moment+within]」的行：
        - `token_expires_at` 列 NULL（老库未写回）→ 从密文按需派生，与列表页
          同源；派生不出（0）视为未知，不算「即将到期」；
        - 0 = 上游确实没给到期信息，不当成已过期；
        - 硬禁用（session 死亡）的凭证排除：它们本就要求重新登录，再报 token
          到期没有额外价值；
        - **寿命本就短于窗口**的凭证排除：CodeArts 的 STS 临时凭证只有 2h，
          而默认窗口 24h，于是无论续期成功与否它都永远「即将到期」，每个静默窗
          报一次——恒真的告警只会把真告警淹掉。这类凭证真出问题时预刷新任务会
          失败并把它标成需重新登录（进而触发池空告警），所以这里主动静音。
          签发时间未知（0）时不猜，按原语义照报。
        """
        if within_seconds <= 0:
            return []
        moment = _now(now)
        deadline = moment + within_seconds
        rows = self._db.connect().execute(
            "SELECT id, provider, nickname, data_enc, token_expires_at, token_issued_at, "
            "refreshable FROM credentials WHERE disabled = 0").fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            issued_at, expires_at, _refreshable = self._token_facts(
                row, row["data_enc"])
            lifetime = expires_at - issued_at if issued_at > 0 else 0
            if lifetime and lifetime <= within_seconds:
                continue
            if expires_at and moment < expires_at <= deadline:
                out.append({"id": row["id"], "provider": row["provider"],
                            "nickname": row["nickname"],
                            "token_expires_at": expires_at})
        return out

    def expiry_ladders(self) -> list[dict[str, Any]]:
        """列出未硬禁用凭证的到期阶梯（`credit_expiring` 告警数据源）。

        直接返回 `quota_expiry_ladder` 原文（`_ladder_value` 容错解析），
        窗口过滤与聚合交给纯函数 `evaluate_alerts`，便于测试边界。
        """
        rows = self._db.connect().execute(
            "SELECT id, provider, nickname, quota_expiry_ladder FROM credentials "
            "WHERE disabled = 0").fetchall()
        return [{"id": row["id"], "provider": row["provider"],
                 "nickname": row["nickname"] or "",
                 "quota_expiry_ladder": _ladder_value(row["quota_expiry_ladder"])}
                for row in rows]


class ApiKeyRepository:
    #: 管理台可增量编辑的列；顺序与审计 detail 的字段顺序一致（`db.key_update`）。
    EDITABLE_COLUMNS: tuple[str, ...] = (
        "name", "provider_binding", "allowed_ips", "allowed_models",
        "model_aliases", "expires_at")

    def __init__(self, db) -> None:
        self._db = db

    def create(self, username: str, name: str = "", now: int | None = None,
               *, provider_binding: str = "", allowed_ips: str = "",
               allowed_models: str = "", expires_at: int | None = None,
               quota: str = "", model_aliases: str = "") -> dict[str, Any]:
        plaintext = generate_api_key()
        key_id = _new_id("key")
        created_at = _now(now)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO api_keys (id, username, name, key_digest, preview, created_at, "
                "provider_binding, allowed_ips, allowed_models, expires_at, quota, "
                "model_aliases) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key_id, username, name, digest_api_key(plaintext), preview_api_key(plaintext),
                 created_at, provider_binding, allowed_ips, allowed_models, expires_at, quota,
                 model_aliases),
            )
        return {"id": key_id, "username": username, "name": name, "api_key": plaintext,
                "preview": preview_api_key(plaintext), "created_at": created_at,
                "provider_binding": provider_binding, "allowed_ips": allowed_ips,
                "allowed_models": allowed_models, "expires_at": expires_at,
                "quota": quota, "model_aliases": model_aliases}

    def update_editable_fields(self, key_id: str, username: str,
                               changes: Mapping[str, Any]) -> bool:
        """按字段增量更新一把 Key 的可编辑列；返回 False = 不存在或不属于该用户。

        列名**只允许** `EDITABLE_COLUMNS` 里的项（与用户输入无关），值一律走
        占位符。校验与「空 changes 不写库」由 `db.key_update` 负责，这里保持
        单一写路径，避免 API 层直接碰 `_db`。
        """
        unknown = set(changes) - set(self.EDITABLE_COLUMNS)
        if unknown:
            raise ValueError(f"不可编辑的列: {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{column} = ?" for column in changes)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE api_keys SET {assignments} WHERE id = ? AND username = ?",
                (*changes.values(), key_id, username))
        return cursor.rowcount > 0

    def set_quota(self, key_id: str, username: str, quota: str) -> bool:
        """整体替换一把 Key 的配额配置（空串 = 清除配额）。

        带上 username 条件：管理台只能改自己名下的 Key，否则任何登录用户都能
        改别人的配额（越权写）。返回 False 表示 Key 不存在或不属于该用户。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE api_keys SET quota = ? WHERE id = ? AND username = ?",
                (quota, key_id, username))
        return cursor.rowcount > 0

    def authenticate(self, api_key: str) -> dict[str, Any] | None:
        """校验 Key 并返回其策略行（含 provider_binding / allowed_ips / 策略）。

        命中即刷新 last_used_at：所有出口鉴权都走这里，避免再散落一处
        「用了 Key 但没记最后使用时间」。返回 None 表示 Key 不存在。

        last_used_at 写库节流到分钟级：每次请求都写会给热路径加一次写事务
        （`BEGIN IMMEDIATE` 后还会与留存汇总争写锁），而该字段展示精度只到
        分钟。距上次记录不足 `_LAST_USED_THROTTLE_SECONDS` 就不写。
        """
        digest = digest_api_key(api_key)
        row = self._db.connect().execute(
            "SELECT id, username, provider_binding, allowed_ips, allowed_models, "
            "expires_at, last_used_at, quota, model_aliases FROM api_keys "
            "WHERE key_digest = ?",
            (digest,)).fetchone()
        if row is None:
            return None
        now = int(time.time())
        last_used = row["last_used_at"]
        if last_used is None or now - last_used >= _LAST_USED_THROTTLE_SECONDS:
            with self._db.transaction() as conn:
                conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                             (now, row["id"]))
        # 返回值形状与旧实现一致：last_used_at 只用于上面的节流判定
        return {key: row[key] for key in
                ("id", "username", "provider_binding", "allowed_ips",
                 "allowed_models", "expires_at", "quota", "model_aliases")}

    def verify(self, api_key: str) -> str | None:
        row = self.authenticate(api_key)
        return row["username"] if row else None

    def list_for(self, username: str, sort: str | None = None,
                 order: str | None = None, limit: int | None = None,
                 offset: int = 0) -> list[dict[str, Any]]:
        """该用户名下的 Key；默认创建时间升序。

        `limit` / `offset`：分页。`limit=None`（默认）= 全量，与旧行为一致。
        """
        clause = sql_order(sort, order, API_KEY_SORT_COLUMNS,
                           default_key="created_at", default_desc=False, tiebreak="id")
        if limit is None:
            rows = self._db.connect().execute(
                "SELECT id, username, name, preview, created_at, last_used_at, "
                "provider_binding, allowed_ips, allowed_models, expires_at, quota, "
                "model_aliases "
                "FROM api_keys "
                f"WHERE username = ? ORDER BY {clause}", (username,)).fetchall()
        else:
            rows = self._db.connect().execute(
                "SELECT id, username, name, preview, created_at, last_used_at, "
                "provider_binding, allowed_ips, allowed_models, expires_at, quota, "
                "model_aliases "
                "FROM api_keys "
                f"WHERE username = ? ORDER BY {clause} LIMIT ? OFFSET ?",
                (username, max(1, min(500, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def count_for(self, username: str) -> int:
        """该用户名下的 Key 总数（分页端点算页数用）。"""
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM api_keys WHERE username = ?", (username,)).fetchone()
        return int(row["n"])

    def count_expiring(self, username: str, before: int) -> int:
        """该用户名下**已过期或即将过期**的 Key 数（`expires_at <= before`）。

        `expires_at IS NULL` = 永不过期，不计；`<=` 让已过期的也计入——那同样
        是「该续期或该删」的待办，不是「暂时没问题」。
        """
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM api_keys "
            "WHERE username = ? AND expires_at IS NOT NULL AND expires_at <= ?",
            (username, int(before))).fetchone()
        return int(row["n"])

    def delete(self, key_id: str, username: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM api_keys WHERE id = ? AND username = ?", (key_id, username))
        return cursor.rowcount > 0


class GrowthRepository:
    """成长中心运行记录（growth_events）。

    只存汇总行，不存对话/奖励明细：一轮一行 report 文本足够回答
    「这个号昨天领到了什么」，也避免把活动内部数据结构固化进 schema。
    """

    def __init__(self, db) -> None:
        self._db = db

    def record(self, *, credential_id: str, result, trigger: str = "auto",
               now: int | None = None) -> str:
        event_id = _new_id("growth")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO growth_events (id, credential_id, ts, ok, session_dead, "
                "report, credit, energy, streak_days, trigger) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, credential_id, _now(now),
                 1 if result.ok else 0, 1 if result.session_dead else 0,
                 result.report, result.credit, result.energy, result.streak_days, trigger),
            )
        return event_id

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        """删除超过保留期的运行记录（与 usage_events 同一保留策略入口）。

        每轮探测都可能落一行，不回收会无界增长（读侧有 LIMIT，但表本身会
        一直变大）；保留期与请求明细一致，避免「成长中心记录比请求明细还久」。
        """
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM growth_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount

    def latest_for(self, credential_id: str) -> dict[str, Any] | None:
        row = self._db.connect().execute(
            "SELECT * FROM growth_events WHERE credential_id = ? ORDER BY ts DESC LIMIT 1",
            (credential_id,)).fetchone()
        return dict(row) if row else None

    def recent(self, credential_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.connect().execute(
            "SELECT * FROM growth_events WHERE credential_id = ? ORDER BY ts DESC LIMIT ?",
            (credential_id, max(1, min(200, limit)))).fetchall()
        return [dict(row) for row in rows]


class CheckinEventRepository:
    """每日签到审计日志（checkin_events）。

    每轮对一条凭证执行签到就落一行（成功/失败/已签都记），供管理台回看
    「这个号昨天几点签的、领了多少、上游回了什么码」。

    与已删除的 `checkins` 去重表无关：去重仍由 `CheckinTask` 的当日作用域集合
    承担，本表只增不改、不参与任何判定。只存汇总，不落上游原始响应体。
    """

    def __init__(self, db) -> None:
        self._db = db

    def record(self, *, credential_id: str, result, trigger: str = "auto",
               now: int | None = None) -> str:
        """记一行签到结果（`result` 为 provider 的 CheckinResult）。"""
        event_id = _new_id("checkin")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO checkin_events (id, credential_id, ts, ok, already, "
                "manual_required, credit, code, message, trigger) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, credential_id, _now(now),
                 1 if result.ok else 0, 1 if result.already_checked_in else 0,
                 1 if result.manual_required else 0,
                 result.credit, result.code, result.message, trigger),
            )
        return event_id

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        """删除超过保留期的签到日志（与 usage_events 同一保留策略入口）。

        每次签到都可能落一行，不回收会无界增长（读侧有 LIMIT，但表本身会
        一直变大）；保留期与请求明细一致，避免「签到日志比请求明细还久」。
        """
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM checkin_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount

    def recent(self, credential_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """默认倒序返回最近记录；limit 收敛到 [1, 200] 防止一次拉爆前端。"""
        rows = self._db.connect().execute(
            "SELECT * FROM checkin_events WHERE credential_id = ? ORDER BY ts DESC LIMIT ?",
            (credential_id, max(1, min(200, limit)))).fetchall()
        return [dict(row) for row in rows]

    def latest_since(self, since: int) -> dict[str, dict[str, Any]]:
        """某时刻之后每条凭证**最新一条**记录，供管理台「今日签到」汇总。

        返回 `{credential_id: 行}`；没有记录的凭证**缺席**——缺席 ≠ 失败
        （今日任务还没轮到、凭证被暂停、渠道本就不支持签到都可能），调用方
        据此区分「未签」与「签挂」。跨渠道的「今日」口径由调用方给 `since`
        （北京时间 0 点，见 `engine.limits.day_start`），本方法不做时区判断。

        一次取全量再在内存里按凭证取首行（整体 `ts DESC`，首行即最新），
        而不是逐凭证一条 SQL：池子几十上百条时往返次数才是瓶颈，行数很小。
        """
        rows = self._db.connect().execute(
            "SELECT * FROM checkin_events WHERE ts >= ? ORDER BY ts DESC",
            (int(since),)).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            latest.setdefault(row["credential_id"], dict(row))
        return latest

    def consecutive_failures(self, *, min_streak: int,
                             since: int) -> list[dict[str, Any]]:
        """近窗口内**连续失败**达到阈值的凭证，供签到失败告警。

        只数**最近一段**连续 `ok=0`：中间只要成功过一次就清零（第二次成功
        即修复，不该继续挂着告警）。`since` 之外的行不参与，避免长期失败
        凭证在保留期边缘反复进出。返回 `[{credential_id, streak, last_ts,
        message, provider}]`，按失败次数降序（最严重的排前面）。

        **只统计仍在池里且启用的凭证**（JOIN credentials）：签到任务对
        `enabled=0` / 硬禁用的凭证直接跳过，事件表里最后那段失败会一直停着
        不动；不过滤的话规则每轮都命中，静默窗一到就再落一条、永不恢复。
        凭证已删除时 JOIN 无匹配行，同样自然退出告警。返回值额外带 `provider`
        （渠道），供管理台在昵称只是几位数字时区分同名凭证。

        `manual_required=1` 的行（按设计无法自动签到、需网页端手动领取）**不
        参与 streak**：不计入失败、也不清零已有 streak（后续真实成功行才清零）。
        只跳过不计、不打断，是为了让「配了侧车后真失败」与「未配侧车」能区分：
        若跳过同时清零，真失败 streak 会被每天一条 manual_required 行冲掉、
        告警永不触发；若计入失败，未配侧车的号会永久误触告警（#298）。
        """
        if min_streak <= 0:
            return []
        rows = self._db.connect().execute(
            "SELECT ce.credential_id, ce.ts, ce.ok, ce.manual_required, "
            "ce.message, c.provider "
            "FROM checkin_events ce "
            "JOIN credentials c ON c.id = ce.credential_id "
            "WHERE ce.ts >= ? AND c.enabled = 1 AND c.disabled = 0 "
            "ORDER BY ce.credential_id, ce.ts DESC", (since,)).fetchall()
        streaks: dict[str, dict[str, Any]] = {}
        for row in rows:
            credential_id = row["credential_id"]
            state = streaks.get(credential_id)
            if state is not None and state.get("done"):
                continue                      # 该凭证已遇到成功，后面更早的行无关
            if row["manual_required"]:
                continue                      # 需手动领取：非失败，也不打断 streak
            if row["ok"]:
                streaks[credential_id] = {"done": True}
                continue
            if state is None:
                state = streaks[credential_id] = {
                    "streak": 0, "last_ts": int(row["ts"]),
                    "message": row["message"] or "",
                    "provider": row["provider"] or ""}
            state["streak"] += 1
        result = [
            {"credential_id": credential_id, "streak": state["streak"],
             "last_ts": state["last_ts"], "message": state["message"],
             "provider": state["provider"]}
            for credential_id, state in streaks.items()
            if not state.get("done") and state["streak"] >= min_streak
        ]
        return sorted(result, key=lambda item: item["streak"], reverse=True)


class CredentialEventRepository:
    """凭证可用性时间线（credential_events）：只读查询 + 保留期裁剪。

    为什么读侧独立成仓储：写入必须在 `CredentialRepository` 的状态迁移函数里
    与状态 UPDATE 同事务完成（见 `_record_credential_event`），否则会出现
    「冷却写了、时间线没写」这类解释不了的历史。本类只负责回看与回收。

    与 `credential_model_cooldowns` 的分工：那张表是**当前态**（覆盖写，调度
    的权威来源），本表是**只增不改的历史**，回答「昨天 14:00 这个号为什么不可用」。
    """

    def __init__(self, db) -> None:
        self._db = db

    def recent(self, credential_id: str, *, since: int | None = None,
               until: int | None = None, limit: int = 50,
               offset: int = 0) -> list[dict[str, Any]]:
        """时间窗内的时间线（新 → 旧），供凭证详情抽屉回看。

        `since` / `until` 是 epoch 秒**闭区间**（None = 不限），用于「只看出问题
        的那一小时」；`limit` 收敛到 [1, 200]、`offset` 供翻页，防止一次拉爆
        前端。排序带 `id` 兜底：同一秒内的多条迁移必须给出稳定顺序，否则翻页
        会重复/漏行。
        """
        clauses = ["credential_id = ?"]
        params: list[Any] = [credential_id]
        if since is not None:
            clauses.append("ts >= ?")
            params.append(int(since))
        if until is not None:
            clauses.append("ts <= ?")
            params.append(int(until))
        params.extend([max(1, min(200, limit)), max(0, int(offset))])
        rows = self._db.connect().execute(
            f"SELECT * FROM credential_events WHERE {' AND '.join(clauses)} "
            f"ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?", params).fetchall()
        return [dict(row) for row in rows]

    def prune(self, *, keep_days: int = CREDENTIAL_EVENT_RETENTION_DAYS,
              now: int | None = None) -> int:
        """删除超过保留期的时间线（留存任务每轮调用）。

        每次状态迁移都可能落一行，不回收会无界增长（读侧有 LIMIT，但表本身
        会一直变大）。保留期默认 30 天：排障看的是「最近几周发生了什么」，
        比请求明细的保留期短是刻意的——时间线只解释状态，不承担合规审计。
        """
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM credential_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount


class CreditEventRepository:
    """积分变动流水（credit_events）：只读查询，写入在 save_quota 事务内完成。

    读侧独立成仓储（与 GrowthRepository 同形），写入刻意不放在这里：
    流水必须与额度 UPDATE 同事务才能拿到正确的 before（见
    CredentialRepository._record_credit_event）。
    """

    def __init__(self, db) -> None:
        self._db = db

    def recent(self, credential_id: str, limit: int = 20, sort: str | None = None,
               order: str | None = None, ledger: str = "pool",
               ) -> list[dict[str, Any]]:
        """默认倒序返回变动记录；limit 收敛到 [1, 200] 防止一次拉爆前端。

        `ledger`：读哪一本账的流水（pool＝套餐/每日池余额 / credits＝CodeArts 积分）。
        **必须按账本过滤**：两本账的数值量级与语义都不同，混读会被当成同一本
        账的连续读数（CodeArts 老库里 pool 行是已下线的每日池口径，与积分差一个
        数量级）。未知取值回落 `pool`——与老库默认列值一致，拼错也不会把两本账
        混在一起。

        `sort` / `order`：列头排序白名单见 `CREDIT_EVENT_SORT_COLUMNS`。
        """
        ledger = ledger if ledger in CREDIT_EVENT_LEDGERS else "pool"
        clause = sql_order(sort, order, CREDIT_EVENT_SORT_COLUMNS,
                           default_key="ts", default_desc=True, tiebreak="id")
        rows = self._db.connect().execute(
            f"SELECT * FROM credit_events WHERE credential_id = ? AND ledger = ? "
            f"ORDER BY {clause} LIMIT ?",
            (credential_id, ledger, max(1, min(200, limit)))).fetchall()
        return [dict(row) for row in rows]

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        """删除超过保留期的流水（与 usage_events 同一保留策略入口）。"""
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM credit_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount


class AlertRepository:
    """运维告警事件（alert_events）：落库 + 去重静默查询。

    为什么独立仓储：告警是「管理台要回看的历史」，与凭证/统计无关；写入与
    读取都由后台 AlertTask 与 /api/alerts 端点使用。静默去重靠
    `last_ts(rule, scope)`——同一条告警在静默窗内不重复落库，避免周期性
    评估把表刷屏。
    """

    def __init__(self, db) -> None:
        self._db = db

    def record(self, *, rule: str, severity: str, scope: str, message: str,
               detail: str = "", delivered: bool = False,
               delivery_error: str | None = None,
               now: int | None = None) -> str:
        alert_id = _new_id("alert")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO alert_events (id, ts, rule, severity, scope, message, "
                "detail, delivered, delivery_error) VALUES (?,?,?,?,?,?,?,?,?)",
                (alert_id, _now(now), rule,
                 severity, scope, message, detail, 1 if delivered else 0,
                 delivery_error),
            )
        return alert_id

    def recent(self, limit: int = 50, sort: str | None = None,
               order: str | None = None, offset: int = 0) -> list[dict[str, Any]]:
        """默认倒序返回最近告警；limit 收敛到 [1, 200] 防止一次拉爆前端。

        `sort` / `order`：列头排序白名单见 `ALERT_SORT_COLUMNS`。
        `offset`：分页偏移（非负）。

        额外带 `scope_nickname` / `scope_provider`：scope 等于凭证 id 时从
        credentials 现查昵称与渠道。历史行落库时 detail 未必带昵称（签到告警只
        存了 credential_id），管理台需要它把「对象」列显示成人能认出的账号名，
        而不是 cred_ 开头的内部 id；昵称常常只是几位数字（如 045920），带上渠道
        才不会与另一渠道的同名凭证混淆。凭证已删或 scope 不是凭证 id 时为 NULL。
        """
        clause = sql_order(sort, order, ALERT_SORT_COLUMNS,
                           default_key="ts", default_desc=True, tiebreak="id")
        rows = self._db.connect().execute(
            "SELECT e.*, "
            "(SELECT c.nickname FROM credentials c WHERE c.id = e.scope) "
            "AS scope_nickname, "
            "(SELECT c.provider FROM credentials c WHERE c.id = e.scope) "
            "AS scope_provider FROM alert_events e "
            f"ORDER BY {clause} LIMIT ? OFFSET ?",
            (max(1, min(200, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def count_all(self) -> int:
        """告警总数（分页端点算页数用）。"""
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM alert_events").fetchone()
        return int(row["n"])

    def count_unresolved(self) -> int:
        """**仍在告警中**的条数——侧栏角标用。

        按 `(rule, scope)` 去重计数，不是按行：同一个持续中的故障可能在恢复前
        落过多次提醒行（历史数据：`credit_expiring` 每 30 分钟一条），行数会
        把角标撑到几百；角标要回答的是「有几件事还没好」，不是「一共有几行」。
        """
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM (SELECT DISTINCT rule, scope FROM alert_events "
            "WHERE resolved_at IS NULL)").fetchone()
        return int(row["n"])

    def unresolved(self) -> list[dict[str, Any]]:
        """仍在告警中的记录（`resolved_at IS NULL`），按时间升序。

        供 `AlertTask` 首轮重建进程内「告警中」集合：迟滞状态机不落库、重启
        即失；不重建的话，重启前落库的告警永远等不到恢复——规则早已不再命中，
        却没有任何一轮评估会去写 `resolved_at`（恢复分支只遍历进程内的
        `_active`），角标与「已恢复」标记就永久卡住。

        同一 `(rule, scope)` 可能有多行（静默窗过后仍命中会再记一条提醒）：
        调用方按键去重、以最后一行为准。

        带上 `ts` / `delivered` / `delivery_error`：`AlertTask` 重建时据此判断
        该周期上次是否投递成功——失败行不写入抑制标记，并按其 `ts` 套用静默窗
        限速重试。
        """
        rows = self._db.connect().execute(
            "SELECT ts, rule, scope, severity, message, detail, delivered, "
            "delivery_error FROM alert_events "
            "WHERE resolved_at IS NULL ORDER BY ts, id").fetchall()
        return [dict(row) for row in rows]

    def last_ts(self, rule: str, scope: str) -> int | None:
        """该 (规则, 对象) 最近一次落库时刻（静默去重用）；无记录返回 None。"""
        row = self._db.connect().execute(
            "SELECT MAX(ts) AS ts FROM alert_events WHERE rule = ? AND scope = ?",
            (rule, scope)).fetchone()
        return row["ts"] if row and row["ts"] is not None else None

    def resolve_by_id(self, alert_id: str, now: int | None = None) -> int:
        """按 id 手动标记一条告警已恢复，返回受影响行数（0 = 不存在或已恢复）。

        给运维一个人工出口：规则已下线 / 误报 / 告警任务被关掉时，状态机不会
        再有机会写 `resolved_at`，那行就会一直挂在「未恢复」里、角标永远亮。
        只动这一行——不做「按 (rule, scope) 批量」，免得手滑一次把仍在告警的
        同组记录一起收掉。
        """
        resolved_at = _now(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE alert_events SET resolved_at = ? "
                "WHERE id = ? AND resolved_at IS NULL", (resolved_at, alert_id))
        return cursor.rowcount

    def resolve(self, rule: str, scope: str, now: int | None = None) -> int:
        """给该 (规则, 对象) **全部尚未恢复**的告警写 `resolved_at`，返回标记行数。

        一次故障期间可能落多条：静默窗过后仍命中会再记一条「提醒」，它们同属
        一次未恢复的故障，恢复时自然该一起标记。只标最近一条会让更早的提醒
        永远停在「未恢复」——角标数的是 `resolved_at IS NULL`，于是永远清不
        干净，看起来像「故障一直没好」。

        返回受影响行数（0 = 没有待恢复的行，例如告警已被清理）。
        """
        resolved_at = _now(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE alert_events SET resolved_at = ? "
                "WHERE rule = ? AND scope = ? AND resolved_at IS NULL",
                (resolved_at, rule, scope))
        return cursor.rowcount

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        """删除超过保留期的告警（与 usage_events / 审计同一保留策略入口）。"""
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM alert_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount


class RuntimeSettingsRepository:
    """运行时配置覆盖（runtime_settings）：只存管理台改过的 key。

    纯 key/value/updated_at 三列，不在这里做类型校验——白名单与取值范围
    属于 `src/runtime_settings.py`（配置语义），仓储只负责存取。这样新增一个
    可热更项不需要改 schema，与「表结构只加不改」的纪律一致。
    """

    def __init__(self, db) -> None:
        self._db = db

    def load(self) -> dict[str, str]:
        rows = self._db.connect().execute(
            "SELECT key, value FROM runtime_settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set(self, key: str, value: str, now: int | None = None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO runtime_settings (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, value, _now(now)),
            )

    def delete(self, key: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM runtime_settings WHERE key = ?", (key,))

    def updated_at(self) -> dict[str, int]:
        """key → 最近一次修改时间（界面显示「何时改的」）。"""
        rows = self._db.connect().execute(
            "SELECT key, updated_at FROM runtime_settings").fetchall()
        return {row["key"]: row["updated_at"] for row in rows}


class ProviderSettingsRepository:
    """渠道作用域配置覆盖（provider_settings）。

    与 `RuntimeSettingsRepository` 同一分工：只负责 (provider, key) → value 的
    存取，白名单 / 类型 / 归属校验都在 `src/runtime_settings.py`。主键
    (provider, key) 保证同一渠道同一 key 只有一行覆盖。
    """

    def __init__(self, db) -> None:
        self._db = db

    def load_provider(self) -> dict[str, dict[str, str]]:
        rows = self._db.connect().execute(
            "SELECT provider, key, value FROM provider_settings").fetchall()
        loaded: dict[str, dict[str, str]] = {}
        for row in rows:
            loaded.setdefault(row["provider"], {})[row["key"]] = row["value"]
        return loaded

    def set_provider(self, provider: str, key: str, value: str,
                     now: int | None = None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO provider_settings (provider, key, value, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(provider, key) DO UPDATE SET "
                "value = excluded.value, updated_at = excluded.updated_at",
                (provider, key, value, _now(now)),
            )

    def delete_provider(self, provider: str, key: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM provider_settings WHERE provider = ? AND key = ?",
                (provider, key))


class UserRepository:
    """管理台用户账号（users）。

    本仓储**返回整行**（含 password_hash / activation_digest），因为
    `DbUserStore` 需要它们做校验。对外 API 必须显式挑选字段——绝不要把这里的
    dict 直接塞进响应体（测试 `test_users_never_leak_hash` 守住这条）。

    角色取值不在这里校验：合法值属于 `src/auth/rbac.py`（权限语义），
    仓储只负责存取，与 RuntimeSettingsRepository 的分工一致。
    """

    def __init__(self, db) -> None:
        self._db = db

    def get(self, username: str) -> dict[str, Any] | None:
        row = self._db.connect().execute(
            "SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return dict(row) if row else None

    def list_all(self, sort: str | None = None,
                 order: str | None = None,
                 limit: int | None = None,
                 offset: int = 0) -> list[dict[str, Any]]:
        """按用户名排序的完整行；展示层负责剔除敏感列。

        `sort` / `order`：排序白名单见 `USER_SORT_COLUMNS`；默认用户名升序。

        `limit` / `offset`：分页。`limit=None`（默认）= 不分页返回全量，与旧行为
        一致（多处内部调用点依赖全量）。传入时收敛到 [1, 500]，`offset` 非负。
        """
        clause = sql_order(sort, order, USER_SORT_COLUMNS,
                           default_key="username", default_desc=False, tiebreak="username")
        if limit is None:
            rows = self._db.connect().execute(
                f"SELECT * FROM users ORDER BY {clause}").fetchall()
        else:
            rows = self._db.connect().execute(
                f"SELECT * FROM users ORDER BY {clause} LIMIT ? OFFSET ?",
                (max(1, min(500, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def count_all(self) -> int:
        """用户总数（分页端点算页数用）。"""
        row = self._db.connect().execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"])

    def count_pending_activation(self) -> int:
        """**待激活**账号数（`activation_digest IS NOT NULL`）——侧栏角标用。

        到期令牌也算在内：库里有令牌但已过期时用户其实激活不了，需要管理员
        重新签发（`src/api/activate.py` 会在过期时拒绝），所以它是待办而非噪声。
        """
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM users "
            "WHERE activation_digest IS NOT NULL").fetchone()
        return int(row["n"])

    def list_usernames(self) -> tuple[str, ...]:
        rows = self._db.connect().execute(
            "SELECT username FROM users ORDER BY username").fetchall()
        return tuple(row["username"] for row in rows)

    def create(self, username: str, password_hash: str, *, role: str = "viewer",
               enabled: bool = True, must_change_password: bool = False,
               created_by: str | None = None, activation_digest: str | None = None,
               activation_expires_at: int | None = None, now: int | None = None) -> None:
        timestamp = _now(now)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, enabled, "
                "must_change_password, session_epoch, activation_digest, "
                "activation_expires_at, created_at, updated_at, created_by) "
                "VALUES (?,?,?,?,?,0,?,?,?,?,?)",
                (username, password_hash, role, 1 if enabled else 0,
                 1 if must_change_password else 0, activation_digest,
                 activation_expires_at, timestamp, timestamp, created_by),
            )

    def upsert_imported(self, username: str, password_hash: str, *,
                        now: int | None = None) -> bool:
        """导入 users.txt 用：已存在的用户不动（不覆盖已改过的密码/角色）。

        返回 True 表示确实插入了新行。幂等——重复启动不会重复导入。
        """
        published = self.get(username)
        if published is not None:
            return False
        self.create(username, password_hash, role="viewer", created_by=None, now=now)
        return True

    def update_role(self, username: str, role: str, *, bump_epoch: bool = True,
                    now: int | None = None) -> bool:
        """改角色。默认 bump epoch：降级必须立刻踢掉旧会话。"""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET role = ?, session_epoch = session_epoch + ?, "
                "updated_at = ? WHERE username = ?",
                (role, 1 if bump_epoch else 0,
                 _now(now), username),
            )
        return cursor.rowcount > 0

    def set_enabled(self, username: str, enabled: bool, *,
                    now: int | None = None) -> bool:
        """启用/禁用。禁用必须 bump epoch，否则已登录会话还能用到 Cookie 过期。"""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET enabled = ?, session_epoch = session_epoch + 1, "
                "updated_at = ? WHERE username = ?",
                (1 if enabled else 0,
                 _now(now), username),
            )
        return cursor.rowcount > 0

    def set_password(self, username: str, password_hash: str, *,
                     must_change_password: bool = False, now: int | None = None) -> bool:
        """改密：bump epoch（踢掉其他会话）并清掉一次性激活令牌。"""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = ?, "
                "session_epoch = session_epoch + 1, activation_digest = NULL, "
                "activation_expires_at = NULL, updated_at = ? WHERE username = ?",
                (password_hash, 1 if must_change_password else 0,
                 _now(now), username),
            )
        return cursor.rowcount > 0

    def bump_session_epoch(self, username: str, *, now: int | None = None) -> bool:
        """作废该用户的全部会话（登出用）。

        会话 Cookie 是无状态 HMAC：只删浏览器里的那份，**被复制走的**仍能用到
        `max_age` 到期。只有 bump epoch 能让所有旧 Cookie 在下次校验时失配。
        返回 False 表示用户不存在（调用方仍应按登出成功处理）。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET session_epoch = session_epoch + 1, updated_at = ? "
                "WHERE username = ?",
                (_now(now), username),
            )
        return cursor.rowcount > 0

    def set_activation_token(self, username: str, digest: str, expires_at: int, *,
                             now: int | None = None) -> bool:
        """挂一次性激活令牌（登录前使用，故**不** bump epoch）。"""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET activation_digest = ?, activation_expires_at = ?, "
                "updated_at = ? WHERE username = ?",
                (digest, expires_at, _now(now), username),
            )
        return cursor.rowcount > 0

    def set_policy(self, username: str, *, allowed_models: str, quota: str,
                   now: int | None = None) -> bool:
        """整体替换用户级策略（模型白名单 + 配额），空串 = 不限制。

        只影响该用户在管理台 Playground 的会话直连；其 API Key 的策略在
        `api_keys` 行上，是另一套（Key 可单独设白名单/配额，两者互不覆盖）。
        返回 False 表示用户不存在。
        """
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE users SET allowed_models = ?, quota = ?, updated_at = ? "
                "WHERE username = ?",
                (allowed_models, quota, _now(now), username),
            )
        return cursor.rowcount > 0

    def find_by_activation(self, digest: str) -> dict[str, Any] | None:
        """按令牌摘要定位用户（/activate 用）。不校验过期——调用方比 now。"""
        row = self._db.connect().execute(
            "SELECT * FROM users WHERE activation_digest = ?", (digest,)).fetchone()
        return dict(row) if row else None

    def delete(self, username: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM users WHERE username = ?", (username,))
        return cursor.rowcount > 0

    def count_active_admins(self) -> int:
        """活跃 admin 数：防锁死判定（0 即无权可依）。"""
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND enabled = 1"
        ).fetchone()
        return int(row["n"])


class AccessFreezeRepository:
    """访问冻结（access_freezes）：内容拒绝的发起者归因计数。

    每一行是一次命中（不是「当前冻结态」）：阈值判定按 `(subject, provider)`
    的累计行数，阈值 0 只记录不拦截。解冻删除这两键下的全部行，删除动作由
    调用方写 `audit_events`——本仓储只负责计数与清理，不推断操作者意图。
    """

    def __init__(self, db) -> None:
        self._db = db

    def record_hit(self, *, subject: str, provider: str, reason: str,
                   frozen_by: str = "auto", now: int | None = None) -> None:
        """记一次内容拒绝命中（`reason` 只放脱敏标识，禁止上游正文）。"""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO access_freezes (subject, provider, reason, frozen_at, frozen_by) "
                "VALUES (?,?,?,?,?)",
                (subject, provider, reason, _now(now), frozen_by),
            )

    def count(self, *, subject: str, provider: str) -> int:
        """该 (发起者, 渠道) 的累计命中次数。"""
        row = self._db.connect().execute(
            "SELECT COUNT(*) AS n FROM access_freezes WHERE subject = ? AND provider = ?",
            (subject, provider)).fetchone()
        return int(row["n"])

    def is_frozen(self, *, subject: str, provider: str, threshold: int) -> bool:
        """累计命中是否已达冻结阈值；threshold ≤ 0 恒为 False（只记录）。"""
        return threshold > 0 and self.count(subject=subject, provider=provider) >= threshold

    def recent(self, *, limit: int = 100, offset: int = 0,
               subject: str | None = None, provider: str | None = None) -> list[dict[str, Any]]:
        """按时间倒序列出命中记录（管理台列表用）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.connect().execute(
            f"SELECT subject, provider, reason, frozen_at, frozen_by "
            f"FROM access_freezes {where} ORDER BY frozen_at DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(500, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def subjects(self, *, limit: int = 500, offset: int = 0,
                 subject: str | None = None,
                 provider: str | None = None) -> list[dict[str, Any]]:
        """按 (subject, provider) 聚合：命中次数 + 最近一次命中时刻。

        `limit`/`offset` 在 SQL 侧收敛（`limit` 上限 500）：命中行可能很多，
        不能每次打开运维页都把全表 `GROUP BY` 结果搬进内存再切片。
        """
        clauses: list[str] = []
        params: list[Any] = []
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.connect().execute(
            f"SELECT subject, provider, COUNT(*) AS hits, MAX(frozen_at) AS last_at "
            f"FROM access_freezes {where} GROUP BY subject, provider "
            f"ORDER BY last_at DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(500, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def count_subjects(self, *, subject: str | None = None,
                       provider: str | None = None) -> int:
        """符合条件的 (subject, provider) 聚合组数（分页总数）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if subject:
            clauses.append("subject = ?")
            params.append(subject)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._db.connect().execute(
            f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM access_freezes {where} "
            f"GROUP BY subject, provider)", params).fetchone()
        return int(row["n"])

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        """删除超过保留期的命中行（与 usage_events 同一保留策略入口）。

        阈值判定是「窗口内累计命中」：不回收会随内容拒绝长期无界增长，且
        运维页的聚合查询会越来越慢。保留期与请求明细一致（`RETENTION_DAYS`）。
        """
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM access_freezes WHERE frozen_at < ?", (cutoff,))
        return cursor.rowcount

    def unfreeze(self, *, subject: str, provider: str) -> int:
        """解冻：删除该 (发起者, 渠道) 的全部命中行，返回删除行数。"""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM access_freezes WHERE subject = ? AND provider = ?",
                (subject, provider))
        return cursor.rowcount


class AuditRepository:
    """审计流水（audit_events）。

    写入刻意不在这里做「业务校验」：调用方负责保证 detail 不含密码/令牌。
    `prune` 与 usage_events 同保留策略入口，由 RetentionTask 调用。
    """

    def __init__(self, db) -> None:
        self._db = db

    def record(self, *, actor: str, action: str, target: str | None = None,
               detail: str = "", ip: str | None = None, ok: bool = True,
               now: int | None = None) -> str:
        event_id = _new_id("audit")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_events (id, ts, actor, action, target, detail, ip, ok) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (event_id, _now(now), actor, action,
                 target, detail, ip, 1 if ok else 0),
            )
        return event_id

    def query(self, *, actor: str | None = None, action: str | None = None,
              since: int | None = None, before: int | None = None,
              limit: int = 100, offset: int = 0,
              sort: str | None = None, order: str | None = None) -> list[dict[str, Any]]:
        """默认按 ts 倒序；limit 收敛到 [1, 500]，offset 非负。

        `sort` / `order`：列头排序白名单见 `AUDIT_SORT_COLUMNS`。
        """
        where, params = self._filters(actor=actor, action=action, since=since, before=before)
        clause = sql_order(sort, order, AUDIT_SORT_COLUMNS,
                           default_key="ts", default_desc=True, tiebreak="id")
        rows = self._db.connect().execute(
            f"SELECT * FROM audit_events {where} ORDER BY {clause} LIMIT ? OFFSET ?",
            (*params, max(1, min(500, limit)), max(0, offset))).fetchall()
        return [dict(row) for row in rows]

    def count(self, *, actor: str | None = None, action: str | None = None,
              since: int | None = None, before: int | None = None) -> int:
        """与 `query` 同一套过滤条件下的总条数（分页端点算页数用）。

        过滤条件必须与 `query` 完全一致，否则页数会与实际结果对不上。
        """
        where, params = self._filters(actor=actor, action=action, since=since, before=before)
        row = self._db.connect().execute(
            f"SELECT COUNT(*) AS n FROM audit_events {where}", params).fetchone()
        return int(row["n"])

    @staticmethod
    def _filters(*, actor: str | None, action: str | None,
                 since: int | None, before: int | None) -> tuple[str, list[Any]]:
        """`query` / `count` 共用的 WHERE 片段与参数（两处口径必须同源）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if since is not None:
            clauses.append("ts >= ?")
            params.append(int(since))
        if before is not None:
            clauses.append("ts < ?")
            params.append(int(before))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def prune(self, *, keep_days: int, now: int | None = None) -> int:
        cutoff = _now(now) - keep_days * 86400
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM audit_events WHERE ts < ?", (cutoff,))
        return cursor.rowcount

class ModelProbeRepository:
    """主动探活结论（`model_probes`）：管理台展示 + 「探活成功清负缓存」+
    判死期间从模型列表摘除。

    与 `credential_model_cooldowns` 严格分工：那张表是调度**权威**状态（真实
    请求的失败驱动，直接决定选号），本表只是观测记录。把探测结论写进冷却表
    会让一次探测直接改变选号结果，而「探测失败」未必是模型本身的问题（额度
    耗尽、限流、网络抖动都会失败）。唯一的出口影响是 `failed()`：判死的
    (渠道, 模型) 从模型列表与别名表里整对抽掉，**不看负缓存是否仍在**——
    上游目录撒谎（officeAce 的 `/v2/models` 挂着推理端点 404 的模型）时，
    判死往往没有负缓存兜底，旧口径下这些模型会一直留在 Playground 里。

    隐藏**没有到期时间**：恢复入口只有「再探一次成功」（`failed()` 的行由
    `ModelProbeTask.run_once` 每轮复探，人工也可点「立即探活」）。到期口径
    若挂在负缓存上，负缓存过期后没人再探，隐藏就变成了永久隐藏——现在两者
    解耦：判死即隐藏，复探即恢复。
    """

    def __init__(self, db) -> None:
        self._db = db

    _COLUMNS = ("provider, model, state, failures, last_probe_at, last_ok_at, "
                "last_error, manual, updated_at")
    # `record` 不写 manual（接管标记只由 set_manual 改）：INSERT 的列必须与
    # 占位符一一对应，否则会撞「Incorrect number of bindings」。
    _RECORD_COLUMNS = ("provider, model, state, failures, last_probe_at, last_ok_at, "
                       "last_error, updated_at")

    def all(self) -> dict[tuple[str, str], dict[str, Any]]:
        """整表读回 `{(渠道, 模型): 行}`：表很小，只在探过的模型上才有行。"""
        rows = self._db.connect().execute(
            f"SELECT {self._COLUMNS} FROM model_probes").fetchall()
        return {(row["provider"], row["model"]): dict(row) for row in rows}

    def get(self, provider: str, model: str) -> dict[str, Any] | None:
        row = self._db.connect().execute(
            f"SELECT {self._COLUMNS} FROM model_probes "
            "WHERE provider = ? AND model = ?", (provider, model)).fetchone()
        return dict(row) if row is not None else None

    def record(self, *, provider: str, model: str, state: str,
               error: str = "", now: int | None = None) -> None:
        """落一条探活结论。

        `failures` 只在 `failed` 时累加、`ok`/`inconclusive` 时归零。归零是
        刻意的：额度耗尽、限流、网络抖动都不构成「模型本身有问题」的连续
        证据，继续累计会让一串无关故障凑成「连续失败」，把好模型判死。
        `last_ok_at` 只在 `ok` 时前移，其余状态保留上一次成功时刻。
        """
        stamp = _now(now)
        with self._db.transaction() as conn:
            conn.execute(
                f"INSERT INTO model_probes ({self._RECORD_COLUMNS}) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(provider, model) DO UPDATE SET "
                "state = excluded.state, "
                "failures = CASE WHEN excluded.state = 'failed' "
                "                THEN model_probes.failures + 1 ELSE 0 END, "
                "last_probe_at = excluded.last_probe_at, "
                "last_ok_at = CASE WHEN excluded.state = 'ok' "
                "                  THEN excluded.last_probe_at "
                "                  ELSE model_probes.last_ok_at END, "
                "last_error = excluded.last_error, "
                "updated_at = excluded.updated_at",
                (provider, model, state, 1 if state == "failed" else 0,
                 stamp, stamp if state == "ok" else 0, error, stamp))

    def set_manual(self, *, provider: str, model: str, manual: str,
                   now: int | None = None) -> None:
        """人工接管标记（`''` = 交还自动探活）。行不存在时先建一条空结论行。"""
        stamp = _now(now)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO model_probes (provider, model, manual, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(provider, model) DO UPDATE SET "
                "manual = excluded.manual, updated_at = excluded.updated_at",
                (provider, model, manual, stamp))

    def failed(self) -> set[tuple[str, str]]:
        """「探活判死」的 `(渠道, 模型小写原名)`：模型列表据此整对抽掉。

        判据只有 `state='failed'`（上游明确 `BLOCKED` / `INVALID`）。**不再**
        要求同时挂着 blocked 负缓存：人工「立即探活」判死时通常没有负缓存
        （负缓存只由真实请求写入），旧口径下这些模型会一直留在 Playground /
        `/v1/models` 里——上游目录撒谎（officeAce `ModelArts.81009`）时尤其
        明显。隐藏的到期由复探负责：`ModelProbeTask.run_once` 会把这些行一起
        探，探活成功（`state='ok'`）即恢复展示。

        模型名输出统一小写以匹配模型列表缓存的键（`model_probes.model` 存的是
        上游原名）。
        """
        rows = self._db.connect().execute(
            "SELECT DISTINCT provider, LOWER(model) AS model "
            "FROM model_probes WHERE state = 'failed'").fetchall()
        return {(row["provider"], row["model"]) for row in rows}

    def failed_rows(self) -> list[dict[str, Any]]:
        """判死行的 `(渠道, 模型原名)`：供探活任务复探（探活成功即恢复展示）。

        与 `failed()` 同一判据、不同用途：那个给小写集合做展示过滤，这个给
        探活任务回放上游原名（上游只认原名，小写可能打不通）。
        """
        rows = self._db.connect().execute(
            "SELECT provider, model FROM model_probes WHERE state = 'failed' "
            "ORDER BY provider, model").fetchall()
        return [dict(row) for row in rows]

    def manual_marked(self) -> set[tuple[str, str]]:
        """被人工接管的 (渠道, 模型)：自动探活整行跳过。"""
        rows = self._db.connect().execute(
            "SELECT provider, model FROM model_probes WHERE manual != ''").fetchall()
        return {(row["provider"], row["model"]) for row in rows}
