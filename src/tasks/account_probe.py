"""按账号单测一个模型：`POST /api/models/availability/probe` 的执行层。

**回答的问题**：「这个号在这个模型上现在到底通不通？」——`GET /api/models/availability`
只有失败聚合（最近 N 天谁失败过几次），遇到 11102（该后端无此模型）/ 11158 这类
**按号按模型**封禁时，聚合只能让人猜是哪个号被挡了。这里用指定凭证真发一次最简
非流式请求，把结论落成一行 `usage_events`（`error_type` 与生产失败同口径）。

与 `tasks.model_probe`（模型级探活）的分工：

* 模型级探活自己挑号、清负缓存、写独立的 `model_probes` 表，回答「这个 (渠道,
  模型) 还活着吗」；
* 本模块**只用调用方指定的凭证**，不碰负缓存、不改健康度、不动冷却，回答「这个
  号在这个模型上通不通」。两者结论都只影响展示，不影响调度。

与生产流量的隔离：

* 落库行的 `username` 固定为 `stats.query.PROBE_USERNAME`
  （`system:account_probe`）——这是来源标记：统计与账单查询按它排除探测行
  （见 `stats.query._probe_excluded`），而失败聚合（`stats.query.model_failures`）
  照常能看见它。不加列/不迁移老库即达成；名字里带 ":"（建号入口的禁用字符），
  故真实账号不可能撞用、不会让某人的真实用量被当成探测行排除。
* 模型名先按该渠道的模型目录**解析**（`model_match.match_keys`：目录 id
  `z-ai/glm-5.3` 与网关侧 `glm-5.3` 是同一个模型），出网用解析后的上游 id；
  解析不到 / 命中多个 → 404，不猜、不出网。
* 单轮、非流式、`max_tokens` 取小值、超时固定 20s、不重试：探测是排障动作，不能
  变成消耗额度的批量压测。
* 同一 (凭证, 模型) 30s 内只出网一次：`try_acquire` 由端点先调，命中则回 429，
  不会因为用户连点把上游打出限流。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from ..compat.openai.request import InvalidRequest, ModelNotFound
from ..db.crypto import CredentialDecryptError
from ..engine.executor import _error_type_for, _failure_type
from ..error_text import error_text
from ..model_match import match_keys
from ..provider.base import ErrKind, EventKind, UpstreamHTTPError, event_error_kind
from ..stats.query import PROBE_USERNAME

logger = logging.getLogger(__name__)

# 单次探测的整体超时（秒）：固定值、不做配置项。20s 足够覆盖最慢渠道的首字
# 等待，又不会让一次排障点击把管理台的请求挂到网关超时。
ACCOUNT_PROBE_TIMEOUT_SECONDS = 20.0
# 同一 (凭证, 模型) 的最小出网间隔（秒）。
ACCOUNT_PROBE_MIN_INTERVAL_SECONDS = 30.0
# 正文取最小：只要上游肯回一个 token 就证明「这个号认得这个模型」。给 16 而不是
# 1：部分渠道对 1 有校验下限，而 16 的额度代价可忽略。
ACCOUNT_PROBE_MAX_TOKENS = 16
ACCOUNT_PROBE_PROMPT = "ping"
# 探测行的来源标记（见模块 docstring；单一真源在 `stats.query.PROBE_USERNAME`，
# 统计/账单的排除口径与这里写库用同一个常量，两处不可能分叉）。
ACCOUNT_PROBE_USERNAME = PROBE_USERNAME

# 算「这个号认得这个模型」的事件：拿到内容或正常收尾。
_OK_EVENTS = (EventKind.CONTENT, EventKind.FINISH)


@dataclass(slots=True)
class AccountProbeResult:
    """一次探测的结论（对外只有这五个字段，见端点契约）。"""

    ok: bool
    # 与生产失败同口径的受控类型（成功为空串）。
    error_type: str
    latency_ms: int
    # 上游 HTTP 状态；流内错误 / 超时 / 连不上时为 None。
    upstream_status: int | None
    # 给管理员看的一行摘要（上游原文不进这里，只留受控标识）。
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "error_type": self.error_type,
                "latency_ms": self.latency_ms,
                "upstream_status": self.upstream_status,
                "message": self.message}


def probe_payload() -> dict[str, Any]:
    """最小对话载荷：单轮、**非流式**（`stream: False`）。

    与模型级探活（`stream: True`）不同：这里要的就是「一次普通请求能不能过」，
    非流式还顺带覆盖「上游对非流式请求的校验」这条路径。
    """
    return {
        "messages": [{"role": "user", "content": ACCOUNT_PROBE_PROMPT}],
        "max_tokens": ACCOUNT_PROBE_MAX_TOKENS,
        "stream": False,
    }


class AccountModelProbe:
    """用指定凭证单测一个模型：出网一次、落一行明细、不改任何调度状态。"""

    def __init__(self, credentials, providers: dict, stats=None, *,
                 catalog=None, timeout: float = ACCOUNT_PROBE_TIMEOUT_SECONDS,
                 min_interval: float = ACCOUNT_PROBE_MIN_INTERVAL_SECONDS) -> None:
        self._credentials = credentials
        self._providers = providers
        self._stats = stats
        # `catalog(provider_id) -> {小写模型名: 条目}`：装配期注入（读模型列表缓存），
        # 用于「模型不在目录」的 404 判定；缺省视为无缓存（不拦）。
        self._catalog = catalog
        self._timeout = timeout
        self._min_interval = min_interval
        # (凭证, 模型) → 上次出网时刻（monotonic）。进程内、单实例部署语义，
        # 与 `auth.throttle` 的内存窗口同口径：重启清零只让一次重复请求多出网。
        self._last: dict[tuple[str, str], float] = {}

    def try_acquire(self, credential_id: str, model: str) -> bool:
        """节流闸门：30s 内同一 (凭证, 模型) 只允许出网一次。

        由端点在**解密凭证之前**调用：命中就直接回 429，连密文都不碰。
        """
        key = (credential_id, model)
        now = time.monotonic()
        last = self._last.get(key)
        if last is not None and now - last < self._min_interval:
            return False
        # 写入时顺带淘汰过期条目：只写不删会让 `_last` 按历史
        # (凭证, 模型) 组合数无界增长（与 `auth.throttle` 写入时清理窗口同口径）。
        # 过期判定复用本类已有的节流窗口，不新增配置项。
        for stale in [k for k, seen in self._last.items()
                      if now - seen >= self._min_interval]:
            del self._last[stale]
        self._last[key] = now
        return True

    async def probe(self, credential_id: str, model: str) -> AccountProbeResult:
        """发一次最小请求并把结论写成一行 `usage_events`。

        `credential_id` 不存在 → `InvalidRequest`（400）；密文解不开 → 同样是
        400 但文案指出 APP_SECRET；模型不在目录 → `ModelNotFound`（404）。都是
        结构化错误码，不抛 500。
        """
        provider_id = self._credentials.provider_of(credential_id)
        if not provider_id:
            raise InvalidRequest(f"未知凭证: {credential_id}")
        provider = self._providers.get(provider_id)
        if provider is None:
            raise InvalidRequest(f"渠道未注册: {provider_id}")
        try:
            data = self._credentials.credential_data(credential_id)
        except CredentialDecryptError as error:
            raise InvalidRequest(
                "凭证解密失败（APP_SECRET 是否被更换过？）") from error
        if data is None:
            raise InvalidRequest(f"凭证不存在或已删除: {credential_id}")
        # 目录 id（`z-ai/glm-5.3`）→ 该渠道真实调用的上游 id（`glm-5.3`）；
        # 解析不到就是 404，不出网。
        upstream_model = self._resolve_model(provider_id, model)
        result = await self._probe_once(provider, data, upstream_model)
        self._record(provider_id, credential_id, upstream_model, result)
        return result

    def _resolve_model(self, provider_id: str, model: str) -> str:
        """把调用方给的名字解析成该渠道的上游模型 id；解析不到 → 404。

        前端传的是**目录 id**（OpenRouter 写法 `z-ai/glm-5.3`），而请求要发的是
        网关侧上游 id（`glm-5.3`）。两边靠 `model_match.match_keys` 的候选键
        求交集对齐（与价表 / 能力分 / 失败聚合同一套口径），否则按目录 id
        单测会一律 404——这正是本端点的主路径。

        目录为空（冷启动尚未拉到 / 该渠道无缓存）时**不做解析、原样转发**：
        那时「目录里没有」并不等于「上游没有」，拦下来反而挡住了排障。
        命中多个不同 id 时也不猜（与 `model_match.lookup` 同纪律）→ 404。
        """
        table = self._model_table(provider_id)
        if not table:
            return model
        resolved = {_entry_id(table[key], key)
                    for key in match_keys(model) if key in table}
        if not resolved:
            raise ModelNotFound(f"模型不在 {provider_id} 的目录中: {model}")
        if len(resolved) > 1:
            raise ModelNotFound(f"模型名在 {provider_id} 的目录中不唯一: {model}")
        return resolved.pop()
    def _model_table(self, provider_id: str) -> dict[str, Any]:
        """该渠道的模型目录（键为小写模型名）；未注入视为无缓存（不拦）。"""
        return (self._catalog(provider_id) if self._catalog is not None else {}) or {}

    async def _probe_once(self, provider, data: dict[str, Any],
                          model: str) -> AccountProbeResult:
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._timeout):
                async for event in provider.stream_chat(data, probe_payload(), model):
                    if event.kind is EventKind.ERROR:
                        kind = event_error_kind(event)
                        # 上游原文只进服务端日志：管理台只留受控标识与分类。
                        logger.info("账号单测返回上游错误（%s / %s）：%s", provider.id,
                                    model, event.error_message or event.error_code)
                        return self._result(started, False, _error_type_for(kind),
                                            None, _event_label(event))
                    if event.kind in _OK_EVENTS:
                        return self._result(started, True, "", None, "")
        except TimeoutError:
            return self._result(started, False, "upstream_timeout", None,
                                f"单测超时（{self._timeout:.0f}s）")
        except UpstreamHTTPError as error:
            status = getattr(error, "status", None)
            logger.info("账号单测 HTTP 失败（%s / %s）：%s", provider.id, model,
                        error_text(error))
            return self._result(started, False, _failure_type(error.kind(), error),
                                status, _trim(str(error)) or "上游拒绝该请求")
        except Exception as error:  # noqa: BLE001 - 探测失败是结果，不是 500
            logger.info("账号单测异常（%s / %s）：%s", provider.id, model,
                        error_text(error))
            return self._result(started, False, _failure_type(None, error), None,
                                _trim(str(error)) or "未知错误")
        # 流正常结束但一个有效事件都没出：上游静默失败，按协议异常归类（与
        # executor 的 `truncated_stream` 同族），不当成功。
        return self._result(started, False, "upstream_protocol", None,
                            "上游未返回任何内容")

    def _result(self, started: float, ok: bool, error_type: str,
                upstream_status: int | None, message: str) -> AccountProbeResult:
        return AccountProbeResult(
            ok=ok, error_type=error_type,
            latency_ms=max(0, int((time.monotonic() - started) * 1000)),
            upstream_status=upstream_status, message=message)

    def _record(self, provider_id: str, credential_id: str, model: str,
                result: AccountProbeResult) -> None:
        """落一行 `usage_events`（`username=PROBE_USERNAME` 即来源标记）。

        写失败只告警：探测结论已经拿到了，不该因为统计写不进去把 200 变成 500。
        """
        if self._stats is None:
            return
        try:
            self._stats.record(
                username=ACCOUNT_PROBE_USERNAME, provider=provider_id, model=model,
                ok=result.ok, credential_id=credential_id,
                error_type=result.error_type or None, latency_ms=result.latency_ms)
        except Exception as error:  # noqa: BLE001 - 统计写失败不影响探测结论
            logger.warning("账号单测结果写入 usage_events 失败: %s", error)


def _entry_id(entry: Any, key: str) -> str:
    """目录条目 → 上游模型 id（`Model.id`；测试替身允许给 dict / 裸 key）。"""
    if isinstance(entry, dict):
        return str(entry.get("id") or key)
    return str(getattr(entry, "id", None) or key)


def _trim(text: str, limit: int = 200) -> str:
    """错误摘要单行化并截断：进响应/DB 的文本不该带换行、也不该无界。"""
    return " ".join(text.split())[:limit]


def _event_label(event) -> str:
    """流内 error 事件 → 受控标识：只留上游业务码，不带 `error_message` 原文。"""
    code = event.error_code
    return _trim(f"upstream code {code}") if code is not None else "upstream error"


# 供测试与调用方直接引用（避免为了一个常量去 import 私有分类函数）。
__all__ = ["ACCOUNT_PROBE_MAX_TOKENS", "ACCOUNT_PROBE_MIN_INTERVAL_SECONDS",
           "ACCOUNT_PROBE_TIMEOUT_SECONDS", "ACCOUNT_PROBE_USERNAME",
           "AccountModelProbe", "AccountProbeResult", "ErrKind", "probe_payload"]
