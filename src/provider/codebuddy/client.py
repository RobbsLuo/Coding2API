"""CodeBuddy 上游客户端：聊天流、额度探测、凭证规范化。

范围：bearer-only 手动凭证 + 聊天 + 个人版额度；OAuth 轮询、企业额度、
多账号切换未接入。
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import json
import logging
import time
import weakref
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from .activity import ActivityResult
    from .checkin import CheckinResult

import httpx

from ...engine.affinity import resolve_explicit
from ...engine.sse import iter_frames
from ...error_text import error_text
from ...provider import base
from ...provider.base import ErrKind, Event, EventKind, GrowthResult, Model, Quota
from ...tasks.pacer import paced
from ..lazy_clients import LazyClients
from . import events as cb_events
from .after_tools import (
    apply_remembered_after_tools,
    is_after_tools_refusal,
    remember_after_tools,
    repair_after_tools,
)
from .credential import CodeBuddyCredential, parse_credential
from .events import MODEL_BLOCKED_CODES, UpstreamProtocolViolation
from .headers import (
    CN_ENDPOINT,
    EP_CHAT,
    EP_ENTERPRISE_USAGE,
    EP_USER_RESOURCE,
    QUOTA_RANGE_END,
    generate_headers,
    host_of,
)
from .model_access_store import ModelAccessStore
from .sanitize import (
    BUILTIN_RULES,
    CHANNEL_MARKERS,  # noqa: F401 - 旧公开名字，测试/排障按它取内置清单
    SanitizePolicy,
    SanitizeRule,
    effective_rules,
)
from .sanitize import IDENTITY_PATTERN as _DSH_IDENTITY_RE
from .sanitize import STANDIN as SANITIZE_STANDIN
from .tools import CodeBuddyTools

# 写超时覆盖的是上传请求体阶段，不是首字等待：大上下文请求体可达数 MB，
# 经代理链路 10s 会稳定超时；首字等待由 read=None +
# stream_first_event_timeout_seconds 负责，两者不要混为一谈。


DEFAULT_MODELS: tuple[str, ...] = ("glm-5.2", "deepseek-v4-pro")
EP_CONFIG = "/v3/config"
# 模型清单缓存 TTL：**只在服务层 TTL 之内做请求去重**，不是第二层生命周期。
# 服务层 `api/models.MODEL_LIST_TTL_SECONDS`（300s）到期会重新调 `list_models`；
# 这里若比它长（历史值 600s），服务层「到期重拉」拿到的还是这份旧缓存，列表
# 实际刷新周期被拖到 10 分钟且与服务层口径倒挂（P2-18）。取 60s：并发 / 紧邻
# 的多次调用不重复打上游，同时恒小于服务层 TTL，刷新周期由服务层说了算。
MODEL_CACHE_TTL_SECONDS = 60
# 模型缓存条目上限（LOW）：key 含 token 前缀，凭证轮换后旧条目永不命中。
MODEL_CACHE_MAX_ENTRIES = 256

# ---------------------------------------------------------------- 模型可用性
# 国际站 `/v3/config` 返回**全部**模型，但账号套餐决定能否真正调用：
# 免费号请求 gpt-5.5 / gpt-5.6-luna 等模型时上游回 400 / 11158
# `model [...] is not allowed for user type [personal_free_user]`。
# 与 Zen 的免费层一样，列表只保留**实际探活通过**的模型；差异是这里没有
# 「免费/付费」后缀可收窄，必须逐个真发一次请求。
#
# 判活只认模型不可用业务码：11158（套餐不允许）、11102（后端无此模型）、
# 14401（模型不存在，出图/视频场景实测）。429 /
# 5xx / 超时 / 认证失败一律视为 **inconclusive** 并保留模型——把限流误判成
# 「模型不存在」会让列表随上游抖动闪没，代价比多显示一个模型大得多。
MODEL_ACCESS_CACHE_TTL_SECONDS = 6 * 3600
MODEL_ACCESS_CACHE_MAX_ENTRIES = 256
MODEL_ACCESS_PROBE_TIMEOUT = 5.0
MODEL_ACCESS_PROBE_CONCURRENCY = 4
# 判活与错误分类共用同一个业务码集合（`events.MODEL_BLOCKED_CODES`）：两边
# 各写一份曾让 11158 在探活里算「不可用」、在请求里算「请求无效」。
MODEL_ACCESS_DENIED_CODES = MODEL_BLOCKED_CODES
_MODEL_ACCESS_CACHE: dict[tuple[str, str], tuple[float, dict[str, bool | None]]] = {}
_PROBE_PROMPT = "hi"

logger = logging.getLogger(__name__)

# 指纹规则表与渠道策略解析已独立成 `sanitize` 模块（issue #327：加新指纹不再
# 需要发版，规则可在管理台「渠道配置」页热更新）。这里只保留本模块既有的公开
# 名字，供 stream_chat / 测试与排障文档引用。
_CHANNEL_MARKER_STANDIN = SANITIZE_STANDIN

# 缺省首条 system 的占位正文。国际站网关**硬性要求** messages[0] 是
# system prompt，否则整单 400 / 11128 `first message is not system prompt`
# （2026-10-12 用真实国际站凭证实测：无 system → 400，同请求前置下面这句
# → 200）。国内站（copilot.tencent.com）无此要求，存量凭证不带 system 也能
# 正常出站，所以只在 `require_leading_system=True` 时注入。
# 正文刻意取中性最小句：不带任何厂商指纹（否则撞 11128 内容风控），
# 不覆盖客户端自带的 system（已有则不注入，见 `_ensure_leading_system`）。
DEFAULT_LEADING_SYSTEM = "You are a helpful assistant."

# 客户端未给 `reasoning_effort` 时出站补的默认档（见 CodeBuddyProvider
# `.default_reasoning_effort`：executor 据此对齐 `model|effort` 超时键，
# 两处必须同源，否则键与实际出站档位再次脱节）。
DEFAULT_REASONING_EFFORT = "medium"


def ensure_leading_system(body: dict[str, Any]) -> bool:
    """messages[0] 非 system 时补一条占位 system，返回是否真的补了。

    只在 messages 是非空列表、且首条确实是 dict 时补；首条已是 system
    （客户端自带）则原样返回 False——不覆盖、不合并、不重排，原有 system
    正文与位置都是客户端的意图。
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") == "system":
        return False
    messages.insert(0, {"role": "system", "content": DEFAULT_LEADING_SYSTEM})
    return True



def _clean_history_tool_calls(body: dict[str, Any]) -> None:
    """清理历史消息中的脏 tool_call（如 PI 会话里残留的空名调用）：
    剔除无 function/name 的条目；清空后 content 为空的 assistant 占位
    整条丢弃；悬空的 role=tool 结果消息成对清理。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    rewritten = []
    orphan_ids: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            rewritten.append(message)
            continue
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            kept = []
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    orphan_ids.add(str(tc.get("id")))
                    continue
                if not str(fn.get("name") or "").strip():
                    orphan_ids.add(str(tc.get("id")))
                    continue
                kept.append(tc)
            if kept:
                message["tool_calls"] = kept
            else:
                message.pop("tool_calls", None)
                if message.get("content") is None:
                    continue
        rewritten.append(message)
    body["messages"] = [
        m for m in rewritten
        if not (isinstance(m, dict) and m.get("role") == "tool"
                and str(m.get("tool_call_id")) in orphan_ids)
    ]


def _matches_rule(paragraph_lower: str, rule: SanitizeRule) -> bool:
    """段落（已小写）是否命中短语对；`match` 为空只看 `source`。"""
    return (rule.source.lower() in paragraph_lower
            and (not rule.match or rule.match.lower() in paragraph_lower))


def _strip_paragraphs(text: str, rules: tuple[SanitizeRule, ...]) -> tuple[str, int]:
    """按 `strip_paragraph` 规则摘段：返回（新文本, 摘掉段数）。

    仅当同一文本至少命中一条**强特征**规则时才动手（整条 system 即 DSH 部署
    指令）；命中后把全部 `strip_paragraph` 规则（强/弱）命中的段落都摘掉，保留
    persona 与其余段落。摘完成空则不动，避免把 system prompt 整条清空。
    """
    paragraphs = text.replace("\r\n", "\n").split("\n\n")
    if not any(rule.strong and _matches_rule(p.lower(), rule)
               for rule in rules for p in paragraphs):
        return text, 0
    kept = [paragraph for paragraph in paragraphs
            if not any(_matches_rule(paragraph.lower(), rule) for rule in rules)]
    cleaned = "\n\n".join(kept).strip()
    if not cleaned:
        return text, 0
    return cleaned, len(paragraphs) - len(kept)


def _neutralize_text(text: str, rules: tuple[SanitizeRule, ...] | None = None
                     ) -> tuple[str, int]:
    """单段正文的中和：返回（替换后文本, 命中处数）。`rules=None` 用内置默认表。

    DeepSeek Harness 身份声明是**内置专属**（大小写 / 分隔符不敏感的变体无法用
    字面量规则表达），无论规则表内容如何都替换；要停用整类清洗请关开关。
    """
    effective = BUILTIN_RULES if rules is None else rules
    strip_rules = tuple(rule for rule in effective if rule.action == "strip_paragraph")
    text, hits = _strip_paragraphs(text, strip_rules)
    text, identity_hits = _DSH_IDENTITY_RE.subn(_CHANNEL_MARKER_STANDIN, text)
    hits += identity_hits
    for rule in effective:
        if rule.action != "replace" or rule.target is None:
            continue
        if rule.source in text:
            hits += text.count(rule.source)
            text = text.replace(rule.source, rule.target)
    return text, hits


def sanitize_channel_markers(
    body: dict[str, Any], rules: tuple[SanitizeRule, ...] | None = None,
) -> int:
    """中和出站 system/assistant 正文里的「伪装其他厂商官方客户端」指纹。

    上游内容风控（11128 Illegal API invocation）对该类指纹整单拒绝：
    与凭证无关（换号无效）、确定性复现、user/tool 角色 / tool_calls 参数 /
    reasoning 均不触发，仅 system/assistant 的 content 命中（2026-09 实测，
    见 TECHNICAL.md §3.2）。content 为文本块列表（{"type": "text", ...}）
    时逐块处理——块形态指纹同样触发（2026-09-21 直证）。只改写出站副本，
    客户端会话历史保持原样。返回替换处数（用于日志与测试）。

    除厂商身份串，国内站还会拦第三方 agent 的身份声明（DeepSeek Harness）
    与文件工具指导段（2026-12-16 DSH 真机复现）：前者大小写不敏感替换，
    后者按空行整段摘掉。

    除 message 正文，`tools[].function.description` 也是同一类指纹的高发区
    （客户端把「你是 Claude Code…」写进工具说明）：不洗的话，只要客户端带
    自定义工具就会被上游整单拒。**只洗 description**，不碰 `parameters`
    schema——那是模型调用契约，逐串替换会把枚举/示例值改坏。

    `rules` 是本次出站生效的规则表（`sanitize.effective_rules` 的产物）；
    `None` 用内置默认表，行为与加规则参数前逐字节一致。
    """
    effective = BUILTIN_RULES if rules is None else rules
    replaced_total = _sanitize_tool_descriptions(body.get("tools"), effective)
    messages = body.get("messages")
    if not isinstance(messages, list):
        return replaced_total
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") not in ("system", "assistant"):
            continue
        content = message.get("content")
        if isinstance(content, str):
            replaced, hits = _neutralize_text(content, effective)
            if hits:
                replaced_total += hits
                message["content"] = replaced
        elif isinstance(content, list):
            for block in content:
                if not (isinstance(block, dict) and block.get("type") == "text"
                        and isinstance(block.get("text"), str)):
                    continue
                replaced, hits = _neutralize_text(block["text"], effective)
                if hits:
                    replaced_total += hits
                    block["text"] = replaced
    return replaced_total


def _sanitize_tool_descriptions(
    tools: Any, rules: tuple[SanitizeRule, ...] | None = None,
) -> int:
    """洗工具说明里的厂商指纹；返回命中处数。

    只处理 OpenAI 形状（`{"type":"function","function":{...,"description":…}}`），
    不碰 `parameters`：JSON Schema 里的逐串替换会改坏枚举与示例值。
    """
    if not isinstance(tools, list):
        return 0
    hits_total = 0
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        description = function.get("description")
        if not isinstance(description, str):
            continue
        replaced, hits = _neutralize_text(description, rules)
        if hits:
            hits_total += hits
            function["description"] = replaced
    return hits_total


def build_headers(credential: CodeBuddyCredential, endpoint: str, *,
                  quota_only: bool = False, intl: bool = False,
                  conversation_seed: str | None = None,
                  model: str | None = None,
                  cli_version: str | None = None) -> dict[str, str]:
    """头构造统一入口：X-Domain 与 Host 由同一 endpoint 派生。

    intl=True 走国际站指纹（版本常量、稳定会话 id、官方会话/模型头、JWT uid
    回退），国内站默认参数下逐字节不变。
    """
    return generate_headers(
        endpoint=endpoint, bearer_token=credential.bearer_token,
        user_id=credential.user_id or None, account_uid=credential.account_uid or None,
        domain=credential.domain or None, enterprise_id=credential.enterprise_id or None,
        department_full_name=credential.department_full_name or None,
        quota_only=quota_only, intl=intl,
        conversation_seed=conversation_seed, model=model,
        cli_version=cli_version,
        device_id=credential.device_id or None,
    )


def conversation_seed(payload: dict[str, Any]) -> str | None:
    """请求体 → 会话种子（用于国际站稳定的 `X-Conversation-ID`）。

    优先级：显式会话键 / 会话头（`engine.affinity.resolve_explicit`）→
    首条非 system 消息的哈希。多轮对话每轮都会重发完整历史，首条用户消息
    不变，故两者都能让同一对话在重试、换号、重启后仍得到同一个 id；都没有
    （空 messages）时返回 None，调用方回落随机 id。

    与 `retry`/换号无关：conversation id 属于**对话**，不属于某次请求或某个
    凭证，换号重试必须沿用同一个。
    """
    explicit = resolve_explicit(payload)
    if explicit is not None:
        return explicit
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") in ("system", "developer"):
            continue
        canonical = json.dumps(message, ensure_ascii=False, sort_keys=True)
        return "first:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return None


class CodeBuddyClient(LazyClients):
    def __init__(
        self,
        *,
        endpoint: str = CN_ENDPOINT,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        sanitize_markers: bool | Callable[[], bool] = True,
        sanitize_policy: Callable[[], SanitizePolicy] | None = None,
        require_leading_system: bool = False,
        proxy: str | None = None,
        intl: bool = False,
        gzip_body: bool = False,
        access_cache_path: str | None = None,
        cli_version: str | None = None,
    ) -> None:
        self.endpoint = endpoint
        self._stream_client = stream_client
        self._short_client = short_client
        self.sanitize_markers = sanitize_markers
        # 渠道级清洗策略的零参取值器（热更：每次请求现读，无需重启）。
        # None = 只用内置默认表、开关只认 `sanitize_markers`，行为与加策略前一致。
        self._sanitize_policy = sanitize_policy
        self.require_leading_system = require_leading_system
        self._proxy = proxy
        # 国际站指纹开关：版本常量、稳定会话 id、官方会话/模型头、uid 回退
        self.intl = intl
        # 官方 CLI 用 Content-Encoding: gzip 发请求；只在显式开启时压缩
        self.gzip_body = gzip_body
        # 出站自称的 CLI 版本：None = 用 headers 模块默认（国际站/国内站各一套）。
        # 部署侧可用 CODEBUDDY_CLI_VERSION 灰度或回退到旧版本号。
        self.cli_version = cli_version
        # 探活结果落盘缓存（None = 纯进程内，行为与历史一致）
        self._access_store = (
            ModelAccessStore(access_cache_path, MODEL_ACCESS_CACHE_TTL_SECONDS)
            if access_cache_path else None)

    @property
    def tools(self) -> Any:
        """内置检索工具（search / webfetch）。懒建一次，共用 `_short` 连接池。"""
        cached = getattr(self, "_tools", None)
        if cached is None:
            cached = CodeBuddyTools(self)
            self._tools = cached
        return cached

    def _headers(self, credential: CodeBuddyCredential, *,
                 conversation_seed: str | None = None,
                 model: str | None = None) -> dict[str, str]:
        """按渠道指纹构造请求头；intl 通道补稳定会话 id 与当前模型。"""
        return build_headers(
            credential, self.endpoint, intl=self.intl,
            conversation_seed=conversation_seed, model=model,
            cli_version=self.cli_version)

    # ------------------------------------------------------------- 聊天流

    async def stream_chat(self, credential: CodeBuddyCredential, payload: dict[str, Any],
                          model: str, *,
                          sanitize_markers: bool | None = None) -> AsyncIterator[Event]:
        """上游只支持流式；非流式由调用方聚合。

        `sanitize_markers` 是凭证级覆盖（三态）：None = 回落渠道策略的 `enabled`，
        再回落实例级 `self.sanitize_markers`（全局默认）；True / False = 显式开 / 关。
        生效规则表每次请求现读渠道策略（热更，无需重启）。
        """
        policy = self._sanitize_policy() if self._sanitize_policy is not None else None
        if sanitize_markers is not None:
            effective_sanitize = sanitize_markers
        elif policy is not None and policy.enabled is not None:
            effective_sanitize = policy.enabled
        else:
            default = self.sanitize_markers
            effective_sanitize = default() if callable(default) else default
        body = dict(payload)
        # 出站改写只作用于副本：浅拷贝与请求原文共享 messages 内层 dict，
        # 下面的原地改写（developer→system / 指纹中和 / 脏 tool_call 清理）
        # 会穿透回 request.raw；而会话粘性在改写前后都用请求原文算指纹
        # （pin_for / remember），穿透会让指纹链失配、粘性静默失效
        # （目标场景恰是带 developer 角色的对话）
        body["messages"] = copy.deepcopy(body.get("messages"))
        body["model"] = model
        body["stream"] = True
        _clean_history_tool_calls(body)
        # PI 等客户端对 reasoning 模型会把 system 转成 OpenAI 的 developer
        # 角色；腾讯后端不认 developer，实测直接判 11128 渠道风控 → 归一为 system
        messages = body.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and message.get("role") == "developer":
                    message["role"] = "system"
        # 必须在 developer→system 归一**之后**判首条：客户端带 developer 时
        # 归一已把它变成 system，再注入就成了重复首条。国际站网关硬性要求
        # 首条为 system（见 DEFAULT_LEADING_SYSTEM 注释），国内站不注入。
        if self.require_leading_system:
            ensure_leading_system(body)
        # 会话正文里的伪装客户端指纹同样触发 11128 内容风控（换号无效），
        # 出站前中和；只指出现在 system/assistant 的 content
        if effective_sanitize:
            rules = (effective_rules(policy.rules) if policy is not None
                     and policy.rules else None)
            sanitized = sanitize_channel_markers(body, rules)
            if sanitized:
                # 正常自愈（出站前中和已完成、请求照常发上游），不是异常或
                # 失败：每轮对话都会重发历史、持续命中，WARNING 会刷屏淹没真正
                # 的告警（issue #351）。真正被 11128 拒绝由错误分类/冻结链路处理。
                logging.getLogger(__name__).info(
                    "出站消息命中伪装客户端指纹，已中和 %s 处并继续出站"
                    "（上游 11128 内容风控）", sanitized)
        # 官方 CLI 请求的标准特征字段；缺失会被渠道风控判定非官方调用（11128）
        body.setdefault("enable_thinking", True)
        # 缺 reasoning_effort 时上游退化成「可见推演」：思考整段写进
        # delta.content、reasoning_content 恒空、usage 的 reasoning_tokens 恒 0
        # （非官方 CLI 客户端不发该字段，官方 CLI 69/71 份真实 dump 都带）。
        # 补缺省即恢复独立思考通道；客户端显式值不覆盖——与参考实现
        # codebuddy2api「白名单模型强制 max」不同，那是改写客户端意图。
        body.setdefault("reasoning_effort", DEFAULT_REASONING_EFFORT)
        stream_options = body.get("stream_options")
        body["stream_options"] = {
            **(stream_options if isinstance(stream_options, dict) else {}),
            "include_usage": True,
        }
        url = f"{self.endpoint}{EP_CHAT}"
        headers = self._headers(credential,
                                conversation_seed=conversation_seed(payload),
                                model=model)
        if self.gzip_body:
            # 官方 CLI 发 gzip 体；只在 intl 通道开启（见 main.py 装配）
            headers["Content-Encoding"] = "gzip"
            content = gzip.compress(
                json.dumps(body, ensure_ascii=False).encode("utf-8"))
            request = self._stream.stream(
                "POST", url, content=content, headers=headers)
        else:
            request = self._stream.stream(
                "POST", url, json=body, headers=headers)
        async with request as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                # body 兜底：国际站 429+6004 只把重置时刻写在正文（`reset at
                # … UTC+8`），不给 Retry-After 头；不传 body 就只能回落 600s
                # 基数，到期重试再撞一次 429（实测同一号一天被爆 42 次）。
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers,
                                                           body=raw),
                                        www_authenticate=response.headers.get(
                                            "www-authenticate"))
            async for frame in iter_frames(response.aiter_bytes()):
                for event in cb_events.parse_all_events(frame):
                    yield event

    # ------------------------------------------------------------- 额度

    async def fetch_quota(self, credential: CodeBuddyCredential) -> Quota:
        """个人版 /v2/billing/meter/get-user-resource；企业版另走一个接口。"""
        if credential.quota_probe_mode == "enterprise" and credential.is_oauth:
            return await self._fetch_enterprise_quota(credential)
        return await self._fetch_personal_quota(credential)

    async def _fetch_personal_quota(self, credential: CodeBuddyCredential) -> Quota:
        # 不带 ProductCode：上游对部分账号已拒绝 "codebuddy" 产品码
        # （InvalidParameterValue: productCode:param format error），而缺省时
        # 会返回该账号全部套餐（实测与官方后台口径一致）。
        now = time.localtime()
        payload = {
            "PageNumber": 1,
            "PageSize": 200,
            "Status": [0, 3],
            "PackageEndTimeRangeBegin": time.strftime("%Y-%m-%d %H:%M:%S", now),
            "PackageEndTimeRangeEnd": QUOTA_RANGE_END,
        }
        body = await self._post_json(f"{self.endpoint}{EP_USER_RESOURCE}", payload,
                                     credential, quota_only=True)
        accounts = _extract_accounts(body)
        now_epoch = time.time()
        total = 0.0
        remaining = 0.0
        cycle_end: int | None = None
        ladder: list[tuple[int, float]] = []
        packages: list[dict[str, Any]] = []
        for account in accounts:
            if not isinstance(account, dict) or account.get("Status") != 0:
                continue
            package_total = _cycle_capacity(account, "CycleCapacitySize")
            if package_total <= 0:
                continue
            package_remaining = _cycle_capacity(account, "CycleCapacityRemain")
            total += package_total
            remaining += package_remaining
            end = _cycle_end_epoch(account.get("CycleEndTime"))
            # 展示明细：比调度阶梯（下面的 ladder）宽——已用完但仍有效的包
            # 也会下发（前端按「剩余 0」再过滤掉，只保留还有余额的）。但
            # 「已过期且已用完」的包既不携带积分也不可能再被消耗，只是上游
            # 的历史残留，连数据都不留。
            if package_remaining > 0 or (end is not None and end > now_epoch):
                packages.append({
                    "name": str(account.get("PackageName") or ""),
                    "total": package_total,
                    "used": max(0.0, package_total - package_remaining),
                    "end": end,
                })
            # 一个账号常有几十个套餐各自独立到期（每日 100 积分 × N）。
            # 上游会把已过期套餐一起返回，所以 end > now 才有效；已用完的包
            # （剩余 0）不携带积分。两类都不进入到期排序。
            if end is None or end <= now_epoch or package_remaining <= 0:
                continue
            cycle_end = end if cycle_end is None else min(cycle_end, end)
            ladder.append((end, package_remaining))
        # remaining 一律取逐包 `CycleCapacityRemain`（Precise 优先）之和，**不**
        # 用响应顶层的 `TotalDosage`。实测（2026-09-28，三个真实账号）：
        #   TotalDosage = Σ(size − CapacityUsed)，而 CapacityUsed 是「上周期」
        #   口径——本周期消耗记在 CycleCapacityUsed/CycleCapacityRemain，故
        #   TotalDosage 在一整个周期内不变，无法反映实时余额（曾出现
        #   remaining == total、健康度恒 100、credit_events 不再记录）。
        #   它与本函数已算出的逐包 remaining 基准不同，会与 expiry_ladder /
        #   quota_packages / 管理台明细自相矛盾。PROPOSAL §3.3 的口径也是
        #   CycleCapacityRemainPrecise。
        return Quota(remaining=remaining, total=total, cycle_end=cycle_end,
                     expiry_ladder=ladder, packages=packages or None,
                     probed_at=int(time.time()))

    async def _fetch_enterprise_quota(self, credential: CodeBuddyCredential) -> Quota:
        data = await self._post_json(f"{self.endpoint}{EP_ENTERPRISE_USAGE}", {}, credential)
        used = _number(data.get("credit"))
        total = _number(data.get("limitNum"))
        if total is None:
            raise UpstreamProtocolViolation("enterprise quota missing limitNum")
        return Quota(remaining=max(0.0, total - (used or 0.0)), total=total,
                     probed_at=int(time.time()))

    async def fetch_models(self, credential: CodeBuddyCredential) -> list[Model]:
        """动态拉取模型列表（/v3/config），带 60s 请求去重缓存。

        缓存只做「同一账号的并发/紧邻调用不重复打上游」，恒短于服务层的
        列表 TTL（300s）——否则服务层到期重拉拿到的仍是旧值（P2-18）。
        失败抛错由调用方兜底。
        """
        cache_key = (credential.bearer_token[:64], self.endpoint)
        cached = _MODEL_CACHE.get(cache_key)
        now = time.time()
        if cached and now - cached[0] < MODEL_CACHE_TTL_SECONDS:
            return cached[1]

        headers = self._headers(credential)
        host = host_of(self.endpoint)
        headers.update({
            "Host": host,
            "X-Domain": host,
            "Accept": "application/json",
            "X-IDE-Type": "CodeBuddyIDE",
            "X-IDE-Name": "CodeBuddyIDE",
            "X-IDE-Version": CODEBUDDY_IDE_VERSION,
            "X-Product-Version": CODEBUDDY_IDE_VERSION,
        })
        response = await self._short.get(f"{self.endpoint}{EP_CONFIG}", headers=headers)
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response),
                                    www_authenticate=response.headers.get(
                                        "www-authenticate"))
        try:
            body = response.json()
        except ValueError as error:
            raise UpstreamProtocolViolation("config response is not JSON") from error
        if not isinstance(body, dict):
            raise UpstreamProtocolViolation("config response is not an object")
        if body.get("code") != 0:
            raise UpstreamProtocolViolation(
                f"config rejected with code {body.get('code')!r}")

        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise UpstreamProtocolViolation("config response missing models list")
        models: list[Model] = []
        seen: set[str] = set()
        for item in data["models"]:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id", "")).strip()
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            models.append(Model(
                id=model_id,
                name=str(item.get("name") or ""),
                credit_rate=_parse_credit_rate(item.get("credits")),
                max_input_tokens=_int_field(item.get("maxInputTokens")),
                max_output_tokens=_int_field(item.get("maxOutputTokens")),
                supports_images=_bool_field(item.get("supportsImages")),
                supports_tool_call=_bool_field(item.get("supportsToolCall")),
                supports_reasoning=_bool_field(item.get("supportsReasoning")),
                default_effort=_effort_field(item.get("reasoning")),
            ))
        if not models:
            raise UpstreamProtocolViolation("config returned no valid model ids")
        # 容量上限（LOW）：key 含 token 前缀，凭证轮换/删除后旧条目永不命中，
        # 无界增长会长期占内存。超过上限时先清掉过期条目，仍超再整体清空
        # （模型表是可重建的缓存，宁可多拉一次也不留无界字典）。
        if len(_MODEL_CACHE) >= MODEL_CACHE_MAX_ENTRIES:
            cutoff = now - MODEL_CACHE_TTL_SECONDS
            for key in [k for k, v in _MODEL_CACHE.items() if v[0] < cutoff]:
                del _MODEL_CACHE[key]
            if len(_MODEL_CACHE) >= MODEL_CACHE_MAX_ENTRIES:
                _MODEL_CACHE.clear()
        _MODEL_CACHE[cache_key] = (now, models)
        return models

    async def filter_available_models(
            self, credential: CodeBuddyCredential,
            models: list[Model]) -> list[Model]:
        """只保留当前账号**实际可用**的模型（国际站套餐门禁）。

        上游 `/v3/config` 返回全量模型，套餐限制只在真正调用时以
        400 / 11158 暴露。这里像 Zen 免费层一样逐个探活，但判据更保守：
        只有 11158 / 11102 / 14401 才判不可用，限流 / 超时 / 5xx 都保留模型。
        探活结果按账号缓存 6 小时——套餐变化很慢，而每轮 20 个模型全探
        一次，不值得按 5 分钟的列表 TTL 重跑。
        """
        if not models or not credential.bearer_token:
            return models
        cache_key = self._model_access_cache_key(credential)
        now = time.time()
        cached = _MODEL_ACCESS_CACHE.get(cache_key)
        if cached is None and self._access_store is not None:
            # 重启后从落盘缓存恢复：进程内缓存清空即重打 20 连发探活，而那一刻
            # 的「同 IP + 秒级窗口 + 并发 4」正是上游风控的自动化特征
            stored = self._access_store.get(cache_key)
            if stored is not None:
                cached = stored
                _MODEL_ACCESS_CACHE[cache_key] = stored
        if cached and now - cached[0] < MODEL_ACCESS_CACHE_TTL_SECONDS:
            access = cached[1]
        else:
            access = await self._probe_model_accesses(
                credential, [model.id for model in models])
            self._remember_model_access(cache_key, now, access)
            if self._access_store is not None:
                self._access_store.put(cache_key, now, access)
        kept = [model for model in models if access.get(model.id) is not False]
        if not kept:
            # 全被拒绝多半是探活整体异常或账号刚降级：保留全量，避免渠道
            # 从列表里凭空消失（调用时仍会由上游给出准确错误）。
            logger.warning("CodeBuddy 模型可用性探活全部失败，回退全量列表")
            return models
        return kept

    def _model_access_cache_key(
            self, credential: CodeBuddyCredential) -> tuple[str, str]:
        """可用性缓存按**账号**隔离，不能按 token 前缀。

        同一 realm 签发的 access token 前 64 字符完全相同（JWT 头 + payload
        开头），按前缀取 key 会让付费号与免费号共享同一份探活结果——正是
        最需要区分套餐的场景。OAuth 凭证有稳定 nickname，直接用它；手动
        凭证无昵称时回退到整 token 的 SHA-256，既不碰撞也不把明文 token
        当 key 长期挂在模块字典里。
        """
        identity = credential.nickname or hashlib.sha256(
            credential.bearer_token.encode("utf-8")).hexdigest()
        return identity, self.endpoint

    async def _probe_model_accesses(
            self, credential: CodeBuddyCredential,
            model_ids: list[str]) -> dict[str, bool | None]:
        """并发探活一批模型；返回值 None 表示不确定（保留该模型）。"""
        semaphore = asyncio.Semaphore(MODEL_ACCESS_PROBE_CONCURRENCY)

        async def one(model_id: str) -> tuple[str, bool | None]:
            async with semaphore:
                return model_id, await self._probe_model_access(credential, model_id)

        return dict(await asyncio.gather(*(one(model_id) for model_id in model_ids)))

    async def _probe_model_access(
            self, credential: CodeBuddyCredential, model_id: str) -> bool | None:
        """发一次最小流式请求，只看响应状态行就断开。

        200 说明套餐允许；11158 / 11102 / 14401 说明模型不可用。其余状态码与网络
        异常一律返回 None——不能把限流或上游故障当成「模型不存在」。
        """
        body = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": DEFAULT_LEADING_SYSTEM},
                {"role": "user", "content": _PROBE_PROMPT},
            ],
            "max_tokens": 1,
            "stream": True,
            "enable_thinking": True,
            "reasoning_effort": DEFAULT_REASONING_EFFORT,
            "stream_options": {"include_usage": True},
        }
        try:
            async with asyncio.timeout(MODEL_ACCESS_PROBE_TIMEOUT):
                async with self._short.stream(
                        "POST", f"{self.endpoint}{EP_CHAT}", json=body,
                        headers=self._headers(credential, model=model_id)) as response:
                    if response.status_code < 400:
                        return True
                    raw = await base.read_body_bounded(response)
        except (httpx.HTTPError, TimeoutError):
            return None
        codes = base.business_codes(raw.decode("utf-8", errors="replace"))
        return False if codes & MODEL_ACCESS_DENIED_CODES else None

    @staticmethod
    def _remember_model_access(cache_key: tuple[str, str], now: float,
                               access: dict[str, bool | None]) -> None:
        """写入探活缓存，并按模型缓存同样的策略限制条目数。"""
        if len(_MODEL_ACCESS_CACHE) >= MODEL_ACCESS_CACHE_MAX_ENTRIES:
            cutoff = now - MODEL_ACCESS_CACHE_TTL_SECONDS
            for key in [k for k, value in _MODEL_ACCESS_CACHE.items()
                        if value[0] < cutoff]:
                del _MODEL_ACCESS_CACHE[key]
            if len(_MODEL_ACCESS_CACHE) >= MODEL_ACCESS_CACHE_MAX_ENTRIES:
                _MODEL_ACCESS_CACHE.clear()
        _MODEL_ACCESS_CACHE[cache_key] = (now, access)

    async def _post_json(self, url: str, payload: dict[str, Any],
                         credential: CodeBuddyCredential, *,
                         quota_only: bool = False) -> dict[str, Any]:
        headers = build_headers(credential, self.endpoint, quota_only=quota_only,
                                intl=self.intl, cli_version=self.cli_version)
        response = await self._short.post(url, json=payload, headers=headers)
        if response.status_code >= 400:
            raise UpstreamHTTPError(response.status_code,
                                    await base.read_body_bounded(response),
                                    www_authenticate=response.headers.get(
                                        "www-authenticate"))
        try:
            data = response.json()
        except ValueError as error:
            raise UpstreamProtocolViolation(
                f"non-JSON response from {url}",
                public="upstream returned a non-JSON response") from error
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation(
                f"unexpected response shape from {url}",
                public="upstream returned an unexpected response shape")
        return data


def _parse_credit_rate(value: object) -> float | None:
    """"credits": "x0.29 credits" → 0.29；格式不符返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("x"):
        return None
    try:
        return float(text[1:].split()[0])
    except (ValueError, IndexError):
        return None


def _int_field(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _bool_field(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _effort_field(value: object) -> str | None:
    """CB 模型条目的 `reasoning` 对象 → 默认档位（实测只有 effort 字段）。

    上游给 `{"effort": "high"|"medium", "summary": "auto"}`；缺失或类型不符
    返回 None（透传 None 比编造档位诚实）。
    """
    if not isinstance(value, dict):
        return None
    effort = value.get("effort")
    return effort if isinstance(effort, str) and effort else None


def _extract_accounts(body: dict[str, Any]) -> list[Any]:
    """从上游响应里取出账户列表。

    真实结构是三层嵌套：``data.Response.Data.Accounts``。
    只读 ``data.Accounts`` 会把有效凭证误判成「未探测到额度」。
    上游历史上出现过不同层级，因此按已知路径依次尝试，最后才失败。
    """
    data = body.get("data")
    if not isinstance(data, dict):
        raise UpstreamProtocolViolation("quota response missing data")
    # 业务层错误（如参数被上游拒绝）与「没有额度」必须区分：前者抛探测
    # 失败，否则会被当成 total=0，把还有积分的凭证误标成「已耗尽」。
    response = data.get("Response")
    error = response.get("Error") if isinstance(response, dict) else None
    if isinstance(error, dict) and error.get("Code"):
        raise UpstreamProtocolViolation(
            f"quota response error {error.get('Code')}: "
            f"{str(error.get('Message') or '').strip()}")
    for path in (
        ("Response", "Data", "Accounts"),   # 实测结构
        ("Response", "Accounts"),
        ("Data", "Accounts"),
        ("Accounts",),                       # 兼容更早的扁平结构
    ):
        node: Any = data
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, list):
            return node
        if node is None and path == ("Response", "Data", "Accounts"):
            # 该路径存在但值为 null → 探测成功但无个人版额度
            holder: Any = data
            for key in path[:-1]:
                holder = holder.get(key) if isinstance(holder, dict) else None
            if isinstance(holder, dict) and path[-1] in holder:
                return []
    raise UpstreamProtocolViolation("quota response missing Accounts")


def _cycle_capacity(account: dict[str, Any], field: str) -> float:
    """优先 *Precise 字段（AGENTS.md：额度以 Precise 为准）。

    上游把 Precise 值返回成**字符串**（"500"），因此必须能解析数字字符串，
    否则整批额度都会被算成 0。
    """
    precise = account.get(f"{field}Precise")
    value = precise if precise is not None else account.get(field)
    return _number(value) or 0.0


def _number(value: Any) -> float | None:
    """接受 int/float 以及上游返回的数字字符串（Precise 字段是字符串）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _cycle_end_epoch(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(time.mktime(time.strptime(value, fmt)))
        except ValueError:
            continue
    return None


# 任务客户端缓存：弱引用挂 client——用 id(client) 作键时，client 被 GC 后
# id 复用会让新实例命中旧缓存对象（旧连接池/endpoint），且未走 aclose 的
# client 会在缓存里永远驻留
_CHECKIN_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_REFRESH_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_GROWTH_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_ACTIVITY_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _cached_checkin(client: CodeBuddyClient):
    from .checkin import CodeBuddyCheckin

    cached = _CHECKIN_CACHE.get(client)
    if cached is None:
        cached = CodeBuddyCheckin(client.endpoint, client=client._short,
                                     proxy=client._proxy)
        _CHECKIN_CACHE[client] = cached
    return cached


def _cached_growth(client: CodeBuddyClient):
    from .growth import CodeBuddyGrowth

    cached = _GROWTH_CACHE.get(client)
    if cached is None:
        cached = CodeBuddyGrowth(client.endpoint, client=client._short,
                                     proxy=client._proxy)
        _GROWTH_CACHE[client] = cached
    return cached


def _cached_activity(client: CodeBuddyClient):
    from .activity import CodeBuddyActivity

    cached = _ACTIVITY_CACHE.get(client)
    if cached is None:
        cached = CodeBuddyActivity(client.endpoint, client=client._short,
                                     proxy=client._proxy)
        _ACTIVITY_CACHE[client] = cached
    return cached


def _cached_refresh(client: CodeBuddyClient):
    from .refresh import CodeBuddyRefresh

    cached = _REFRESH_CACHE.get(client)
    if cached is None:
        cached = CodeBuddyRefresh(client.endpoint, client=client._short,
                                     proxy=client._proxy,
                                     intl=client.intl,
                                     cli_version=client.cli_version)
        _REFRESH_CACHE[client] = cached
    return cached


_MODEL_CACHE: dict[tuple[str, str], tuple[float, list[Model]]] = {}
CODEBUDDY_IDE_VERSION = "1.42.0"


def _pacer_key(provider_id: str, credential: CodeBuddyCredential) -> str:
    """聊天节流桶键：账号身份优先，取不到时退到 token（同账号多凭证共桶）。

    provider_id 参与键构造：国内站与国际站是两条独立渠道，各自持有独立
    节流器，但仍按渠道 id 分桶，避免将来共用 Pacer 时两站账号互相占位。
    """
    from ...tasks.pacer import stable_key

    return stable_key(provider_id, credential.account_uid or credential.user_id
                      or credential.bearer_token)


class UpstreamHTTPError(base.UpstreamHTTPError):
    """CodeBuddy 上游非 2xx；kind() 走 CB 的 1005/400 规则。"""

    classify_status = staticmethod(cb_events.classify_status)


@dataclass(slots=True)
class CodeBuddyProvider:
    """Provider 协议实现（bearer-only + 聊天 + 个人额度）。

    pacer：聊天请求节流器（腾讯频率风控对策）；None 表示不限速。
    """

    client: CodeBuddyClient = field(default_factory=CodeBuddyClient)
    pacer: Any | None = None

    id: str = "codebuddy"

    # 出站补的默认档（客户端未显式给 `reasoning_effort` 时，见
    # `DEFAULT_REASONING_EFFORT` 的 setdefault）。executor 读这个声明来对齐
    # `model|effort` 空闲超时键，不解析渠道内部请求体。
    default_reasoning_effort: ClassVar[str] = DEFAULT_REASONING_EFFORT

    # 上游接受的图片 mime（出站前拦截，见 `events.IMAGE_MIME_WHITELIST`）。
    # 声明为渠道能力而不是写死在 executor：国际站与本渠道共用同一份上游协议，
    # 别的渠道（接受 gif 等）不声明就等于不拦。
    image_mime_whitelist = cb_events.IMAGE_MIME_WHITELIST

    # 上次动态拉取失败的原因（一行文本）；成功即清空。供 `model_list_source`
    # 把「本次回的是静态表」申报给服务层（与 TRAE 同口径）。
    _last_dynamic_error: str = field(default="", init=False)
    # 最近一次成功拉取的动态模型列表：失败时沿用该快照，避免把服务层旧缓存
    # 覆盖成静态表（上游短暂抖动不应让 /v1/models 的模型表整段消失）。
    _last_good_models: list[Model] | None = field(default=None, init=False)

    def import_credential(self, raw: dict) -> dict:
        return parse_credential(raw, auth_source="manual").to_dict()

    def classify(self, status: int, body: bytes) -> ErrKind:
        return cb_events.classify_status(status, body)

    def disabled_reason(self, body: bytes,
                        www_authenticate: str | None = None) -> str:
        """401/403 的账号级可操作原因（管理台 `disabled_reason` 用）。"""
        return cb_events.disabled_reason(body, www_authenticate)

    async def probe_quota(self, credential_data: dict) -> Quota:
        return await self.client.fetch_quota(CodeBuddyCredential.from_dict(credential_data))

    async def list_models(self, credential_data: dict) -> list[Model]:
        """动态拉取上游模型；失败时优先沿用上次成功快照，没有快照才回退静态表。

        失败时记下原因，`model_list_source` 会把它申报给服务层——否则服务层
        以为拉取成功，管理台与 `/metrics` 看不出渠道一直在降级。沿用旧快照
        避免上游短暂抖动把服务层旧缓存覆盖成静态表（模型表整段消失）。
        """
        try:
            models = await self.client.fetch_models(
                CodeBuddyCredential.from_dict(credential_data))
        except Exception as error:  # noqa: BLE001 - 兜底不是静默：错误会带上抛路径
            self._last_dynamic_error = error_text(error)
            if self._last_good_models is not None:
                logger.warning("动态模型拉取失败，沿用上次成功快照: %s",
                               error_text(error))
                return list(self._last_good_models)
            logger.warning("动态模型拉取失败，回退静态表: %s", error_text(error))
            return [Model(id=mid) for mid in DEFAULT_MODELS]
        self._last_dynamic_error = ""
        self._last_good_models = list(models)
        return models

    def model_list_source(self) -> tuple[bool, str]:
        """最近一次 `list_models` 的表来源：`(是否静态兜底, 失败原因)`。"""
        error = self._last_dynamic_error
        return (bool(error), error)

    def set_sanitize(self, credential_data: dict, value: bool | None) -> dict:
        """写入/清除凭证级指纹清洗开关（三态：True / False 覆盖，None 跟随全局）。

        只改这一个键，不重走 `from_dict` 归一（与 Qoder / CodeArts 的
        `set_web_cookie` 同纪律）：避免把老凭证里未识别的字段丢掉，导出/
        再导入的可逆性靠这条保证。`None` 落库为 JSON null，与「缺失」同为
        跟随全局，但显式写 null 便于导出件一眼看出用户清过覆盖。
        """
        data = dict(credential_data)
        data["sanitize_markers"] = value
        return data

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        credential = CodeBuddyCredential.from_dict(credential_data)
        key = _pacer_key(self.id, credential)
        # 该模型确认过 11153 形态问题 → 出站前直接补空 assistant（不改调用方 payload）
        current = apply_remembered_after_tools(model, payload, key)
        retried = False
        # 一次请求只占一次轮转预算：11153 是同请求的形态抢救（不罚号），
        # 重试必须复用这层 paced 上下文，再次进入会多扣一次渠道配额
        # （与 after_tools 模块 docstring「不占轮转预算」同口径）。
        async with paced(self.pacer, key):
            while True:
                retry_payload: dict[str, Any] | None = None
                # 已向客户端 yield 过非 ERROR 的可见事件后不再整段重试：
                # 重试会从头上游再 stream 一遍，重复片段会被客户端看到。
                visible = False
                try:
                    stream = self.client.stream_chat(
                        credential, current, model,
                        sanitize_markers=credential.sanitize_markers)
                    try:
                        async for event in stream:
                            if (not retried and not visible
                                    and event.kind is EventKind.ERROR
                                    and is_after_tools_refusal(event)):
                                fixed = repair_after_tools(current)
                                if fixed is not None:
                                    # 与 HTTP 路径 / apply_remembered_after_tools
                                    # 同口径：按凭证桶记忆，勿落默认桶。
                                    remember_after_tools(model, key)
                                    retry_payload = fixed
                                    break
                            if event.kind is not EventKind.ERROR:
                                visible = True
                            yield event
                    finally:
                        await base.aclose_stream(stream)
                except UpstreamHTTPError as error:
                    if not retried and not visible and is_after_tools_refusal(error):
                        fixed = repair_after_tools(current)
                        if fixed is not None:
                            remember_after_tools(model, key)
                            current = fixed
                            retried = True
                            continue
                    raise
                if retry_payload is not None:
                    # 流内 ERROR 事件（11153）：关闭上游流后同号修复重试一次
                    current = retry_payload
                    retried = True
                    continue
                return

    # ------------------------------------------------------- 内置检索工具

    async def search_web(self, credential_data: dict, *, query: str,
                         max_results: int = 5,
                         allowed_domains: list[str] | None = None,
                         blocked_domains: list[str] | None = None,
                         freshness: str | None = None) -> dict[str, Any]:
        """上游内置 web search（`/agenttool/v1/search`）。

        放在 provider 上而不是 API 层直连：只有渠道知道怎么拼自己的头族与凭证。
        与聊天共用 `paced` 节流桶——搜索同样打同一个上游网关。
        """
        credential = CodeBuddyCredential.from_dict(credential_data)
        async with paced(self.pacer, _pacer_key(self.id, credential)):
            return await self.client.tools.search(
                credential, query=query, max_results=max_results,
                allowed_domains=allowed_domains, blocked_domains=blocked_domains,
                freshness=freshness)

    async def fetch_url(self, credential_data: dict, *, url: str,
                        prompt: str = "", max_length: int | None = None,
                        timeout: float | None = None) -> dict[str, Any]:
        """上游内置网页抓取（`/agenttool/v1/webfetch`，只接受文本页）。"""
        credential = CodeBuddyCredential.from_dict(credential_data)
        async with paced(self.pacer, _pacer_key(self.id, credential)):
            return await self.client.tools.fetch(
                credential, url=url, prompt=prompt, max_length=max_length,
                timeout=timeout)

    def host(self) -> str:
        return host_of(self.client.endpoint)

    # --------------------------------------------------------------

    async def aclose(self) -> None:
        """释放内部 HTTP 连接池与 OAuth 客户端。"""
        await self.client.aclose()
        for cached in (_CHECKIN_CACHE.pop(self.client, None),
                       _REFRESH_CACHE.pop(self.client, None),
                       _GROWTH_CACHE.pop(self.client, None),
                       _ACTIVITY_CACHE.pop(self.client, None)):
            closer = getattr(cached, "aclose", None)
            if callable(closer):
                await closer()

    def credential_from(self, credential_data: dict) -> CodeBuddyCredential:
        return CodeBuddyCredential.from_dict(credential_data)

    async def checkin(self, credential_data: dict) -> CheckinResult:  # noqa: F821

        client = _cached_checkin(self.client)
        credential = CodeBuddyCredential.from_dict(credential_data)
        result = await client.claim(credential)
        # status 是 provider 私有 dict（CheckinStatus.to_dict）；中立层只透传
        if result.status is not None:
            result.status = result.status.to_dict()
        return result

    async def checkin_status(self, credential_data: dict) -> dict:
        """仅查签到状态（管理台展示连续天数，不产生任何写入）。"""
        client = _cached_checkin(self.client)
        credential = CodeBuddyCredential.from_dict(credential_data)
        status = await client.fetch_status(credential)
        return status.to_dict()

    async def growth(self, credential_data: dict, *,
                     allow_irreversible: bool = True) -> GrowthResult:
        """成长中心一轮：领礼物 / 派 Buddy / 任务 / 补登 / 连登兑换 / 抽奖 / Buddy 盲盒。

        allow_irreversible=False 时跳过不可逆动作（抽奖/兑换/开盲盒/补登卡消耗），
        只做可逆的查询与领取（礼物、任务奖）——给「只想保守跑」的部署留开关。
        """
        from .growth_runner import GrowthRunner

        credential = CodeBuddyCredential.from_dict(credential_data)
        runner = GrowthRunner(_cached_growth(self.client),
                              allow_irreversible=allow_irreversible)
        return await runner.run(credential)

    async def activity(self, credential_data: dict) -> ActivityResult:
        """活跃上报一条 chat_request_send（可选，默认关闭）。

        只发一条：与官方「单日一次对话」等价。userId 必填，缺失直接判失败。
        """
        from .activity import resolve_user_id

        credential = CodeBuddyCredential.from_dict(credential_data)
        if not resolve_user_id(credential):
            from .activity import ActivityResult

            return ActivityResult(ok=False,
                                  message="无法确定账号 userId（凭证与 token 均无）")
        client = _cached_activity(self.client)
        return await client.report_chat(credential)

    def activity_scope(self, credential_data: dict) -> str:
        """活跃上报隔离键：endpoint + userId（回落 JWT sub）。

        与 checkin_scope 不同：签到用 account_uid/user_id（本网关实测为空，
        会回落到 credential_id），而上报的 userId 可从 JWT sub 取到，故同账号
        多凭证能正确共享「每天一次」。身份都取不到时返回空串，由调用方回落到
        credential_id（最坏多报一次，上游按天去重）。
        """
        from .activity import resolve_user_id

        credential = CodeBuddyCredential.from_dict(credential_data)
        user_id = resolve_user_id(credential)
        if not user_id:
            return ""
        return f"{self.client.endpoint.rstrip('/')}|{user_id}"

    def checkin_scope(self, credential_data: dict) -> str:
        """签到隔离键：endpoint + X-User-Id；身份未知时返回空串（调用方回落到凭证 ID）。

        OAuth 路径拿不到 account_uid / user_id 时（上游账号接口未回填，实测发生），
        返回空串比返回 "endpoint|" 安全：后者会让所有 CB 凭证算出同一个 scope，
        签到任务的 seen 集合只跑第一个账号。
        """
        from .checkin import checkin_scope_key

        credential = CodeBuddyCredential.from_dict(credential_data)
        return checkin_scope_key(self.client.endpoint,
                                 credential.account_uid or credential.user_id)

    async def refresh(self, credential_data: dict) -> dict:
        """OAuth 凭证刷新；bearer-only 手动凭证直接返回原值（AGENTS.md）。"""

        credential = CodeBuddyCredential.from_dict(credential_data)
        if not credential.needs_refresh(0, now=2**31 - 1) and not credential.is_oauth:
            return credential_data
        client = _cached_refresh(self.client)
        outcome = await client.refresh(credential)
        return outcome.credential.to_dict()

    async def list_accounts(self, credential_data: dict) -> list:

        client = _cached_refresh(self.client)
        return await client.list_accounts(CodeBuddyCredential.from_dict(credential_data))

    async def switch_account(self, credential_data: dict, account_id: str) -> dict:

        client = _cached_refresh(self.client)
        switched = await client.switch_account(
            CodeBuddyCredential.from_dict(credential_data), account_id)
        return switched.to_dict()
