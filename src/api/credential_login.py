"""上游 OAuth 登录结果的落库策略：同一账号再次登录时合并，而不是新增一行。

为什么单独抽一层：三条登录路径（轮询 / 粘贴回调 `/upstream/complete` /
浏览器回调 `/authorize`）原来各写一份 `credentials.add(...)`，重新登录一律
新增。CodeArts / OfficeAce 的凭证会因 refresh_token 一次性作废、STS 到期等
原因需要重新登录；按旧行为每登一次池子里就多一条同账号凭证，选号、额度、
统计都会被重复账号污染。

合并键由 `provider/login_identity.py` 统一给（只能比稳定身份——CodeArts
`uid`、OfficeAce `account_id`），不能比整份 JSON：重新登录后 token / DPoP
私钥必然全变。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from ..provider.login_identity import login_identities_for
from ..provider.probe_failure import relogin_reason
from ..request_context import credential_scope
from .deps import Services

logger = logging.getLogger(__name__)

#: 登录后需要额外校验「聊天凭据」的渠道。
#:
#: 这些渠道的控制面（额度/签到，用临时 AK/SK）与模型网关（用不过期的
#: Basic app_key）是**两套凭据**：额度探测走控制面永远通过，会掩盖网关侧
#: Basic key 已失效。officeAce 尤其如此——APIG.1009 既可能是 key 真坏，也
#: 可能是积分耗尽，而 OAuth 重登从 `client-permission-validate` 拿回的是
#: **同一把** key，于是「登录成功 → 下次聊天 session dead」反复发生（实测
#: 2026-12-01 robbsluo 连登三次仍 401）。其余渠道登录下发的就是聊天凭据
#: 本身，无须重复探测。
_CHAT_CREDENTIAL_PROBES = frozenset({"officeace"})

#: 登录后校验的本层超时上限（秒）。
#:
#: 校验要额外打一次上游 `list_models`。officeAce 网关慢 / 卡住时，没有本层
#: 超时的话校验协程会一直挂着；校验只是「这条新凭证能不能用」的补充结论，
#: 超时按「校验未完成」降级（凭证照常可用），不能反过来拖住登录。
LOGIN_VALIDATION_TIMEOUT_SECONDS = 5.0

#: 登录落库的渠道锁：单进程内同一渠道的「查 → 合并 → 新增」串行化。
#:
#: 为什么凭证级 `edit_lock` 不够：它按 `credential_id` 分键，而「第一次登录」
#: 还没有 id 可键。两个并发登录（两个标签页 / 轮询超时后重试）都查到 None →
#: 都走 `add()`，池子里就是两条同账号凭证，正是本模块要消除的重复。
#:
#: 为什么按渠道而不是按身份分键：同一次登录的别名集合可能不同（身份补全接口
#: 偶发失败时只有兜底键），按集合分键会让「{uid}」与「{uid, domain|user}」
#: 两把锁互不排斥，等于没锁。登录是低频人工动作（一天几次），渠道级串行
#: 完全够用；选号/聊天热路径不经过这里。
_login_locks: dict[str, asyncio.Lock] = {}


def _login_lock(provider_id: str) -> asyncio.Lock:
    lock = _login_locks.get(provider_id)
    if lock is None:
        lock = asyncio.Lock()
        _login_locks[provider_id] = lock
    return lock


async def save_login_credential(
        services: Services, *,
        provider_id: str,
        credential_data: dict[str, Any],
        nickname: str,
        added_by: str,
) -> tuple[str, bool]:
    """登录结果落库，返回 `(credential_id, 是否为合并更新)`。

    - 有稳定身份且命中同渠道既有凭证 → 就地更新（解除硬禁用/冷却），保留
      `enabled` / `pinned` / `tags` / `added_by` / `created_at`。
    - 没有身份、没有命中、或命中行在加锁前被删除 → 新增。

    **查 → 合并 → 新增整段持渠道登录锁**：`find_login_credential` 读库与
    `credentials.add` 写库之间若被并发登录插进来，两边都会查到「没有既有
    凭证」并各插一行。渠道级锁让同一渠道的并发登录串行化（登录是低频人工
    动作）；不同渠道互不阻塞。

    更新另走凭证级编辑锁：预刷新任务也是「解密 → await 上游 → 整份覆写」，
    不加锁时两边的快照会互相覆盖。
    """
    target = login_identities_for(provider_id, credential_data)
    if not target:
        # 没有稳定身份 = 不能安全合并，直接新增（不加锁也没人有东西可抢）。
        credential_id = services.credentials.add(
            provider=provider_id, credential_data=credential_data,
            nickname=nickname, added_by=added_by)
        return credential_id, False

    async with _login_lock(provider_id):
        existing_id = services.credentials.find_login_credential(
            provider_id, lambda data: login_identities_for(provider_id, data), target)
        if existing_id is not None:
            async with services.credentials.edit_lock(existing_id):
                if services.credentials.merge_login_credential(
                        existing_id, credential_data, nickname):
                    return existing_id, True
        credential_id = services.credentials.add(
            provider=provider_id, credential_data=credential_data,
            nickname=nickname, added_by=added_by)
        return credential_id, False


def _forget_pending(task: asyncio.Task, pending: list) -> None:
    """任务完成后从待办列表摘除（与 main 的 `_forget_task` 同口径）。"""
    with contextlib.suppress(ValueError):
        pending.remove(task)


def schedule_login_validation(services: Services, credential_id: str,
                              provider_id: str, pending: list) -> bool:
    """把登录后校验交给后台任务通道（`app.state.pending_probes`）。

    返回是否真的排队了校验：渠道不需要额外校验时返回 False，响应里也就不带
    `validation`。请求路径上不再 `await` 上游 `list_models`——officeAce 网关
    慢 / 卡住时，管理台的登录按钮会一直转圈，而校验结论本可以稍后落到凭证行
    （`disabled` / `disabled_reason`）与日志里。
    """
    if provider_id not in _CHAT_CREDENTIAL_PROBES:
        return False
    task = asyncio.create_task(
        validate_login_credential(services, credential_id, provider_id))
    pending.append(task)
    task.add_done_callback(lambda done: _forget_pending(done, pending))
    return True


async def validate_login_credential(services: Services, credential_id: str,
                                    provider_id: str) -> str:
    """登录落库后校验「聊天凭据」是否真被上游接受；返回空串=可用。

    与 `schedule_probe`（只读额度、走控制面）互补：额度健康不代表聊天网关
    认这把 key。仅对 `_CHAT_CREDENTIAL_PROBES` 里的渠道执行；用只读的
    `list_models` 做校验（各渠道都是 GET）。

    只在失败被上游明确判 **DEAD** 时写回「需重新登录」并返回原因；网络 /
    限流 / 协议异常等瞬时问题一律视为通过，绝不因一次抖动阻断登录，也绝不
    把登录本身弄失败（任何异常都吞掉）。上游超过
    `LOGIN_VALIDATION_TIMEOUT_SECONDS` 没响应 → 按「校验未完成」降级并留日志。
    """
    if provider_id not in _CHAT_CREDENTIAL_PROBES:
        return ""
    provider = services.registry.get(provider_id)
    lister = getattr(provider, "list_models", None)
    if not callable(lister):
        return ""
    try:
        data = services.credentials.credential_data(credential_id)
    except Exception:  # noqa: BLE001 - 解密失败等不阻断登录
        logger.warning("登录后校验跳过 %s：取不到凭证明文", credential_id)
        return ""
    if data is None:
        return ""
    try:
        with credential_scope(credential_id):
            await asyncio.wait_for(lister(data),
                                   timeout=LOGIN_VALIDATION_TIMEOUT_SECONDS)
    except TimeoutError:  # 3.11+ 起 asyncio.TimeoutError 即内置 TimeoutError
        logger.warning("登录后校验未完成 %s：上游 %.0fs 内没有响应",
                       credential_id, LOGIN_VALIDATION_TIMEOUT_SECONDS)
        return ""
    except Exception as error:  # noqa: BLE001 - 校验失败不影响登录结果
        reason = relogin_reason(provider_id, error, provider)
        if reason:
            services.credentials.mark_relogin_required(credential_id, reason)
            logger.warning("登录后校验失败 %s：%s", credential_id, reason)
            return reason
    return ""
