"""TRAE SOLO 上游客户端：payload 改写、SSE 流、凭证解析、模型/额度查询。

双 httpx 客户端：流式无总超时防长流截断；短请求 30s 总超时防悬挂。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...engine.sse import iter_frames
from ...error_text import error_text
from ...provider import base
from ...provider.base import (
    AuthFlow,
    AuthSession,
    CheckinResult,
    ErrKind,
    Event,
    EventKind,
    Model,
    Quota,
)
from ...provider.token_expiry import normalize_epoch
from ...tasks.pacer import paced
from ..http_json import json_or_raise
from ..lazy_clients import LazyClients
from . import events as trae_events
from . import pricing
from .callback import (
    CallbackInfo,
    build_login_url,
    credential_from_callback,
    new_machine_identity,
    parse_callback_url,
)
from .credential import (
    TRAE_DEVICE_ID_MAX,
    TraeCredential,
    new_checkin_device_id,
    parse_credential,
)
from .events import (
    AGENT_HOST,
    AGENT_TASK_CLIENT_VERSION,
    AGENT_TASK_CLIENT_VERSION_CODE,
    AGENT_TASK_DEVICE_BRAND,
    APP_ID,
    CLIENT_ID,
    DEVICE_BRAND,
    EP_CHAT,
    EP_CHAT_AGENT_TASK,
    EP_EXCHANGE,
    EP_MODELS,
    EP_USER_INFO,
    FUNCTION,
    IDE_VERSION,
    IDE_VERSION_CODE,
    OAUTH_HOST,
    OS_VERSION,
    UG_HOST,
    UpstreamProtocolViolation,
)

# 9074 时一轮内的尝试次数（每次换一个全新设备号）。不做更多：9074 无法在本轮内
# 穷尽解决，而后台任务每 10 分钟一轮，与上游的分钟级退避窗口自然错开。
CHECKIN_ATTEMPTS = 2
# 写超时覆盖的是上传请求体阶段，不是首字等待：大上下文请求体可达数 MB，
# 经代理链路 10s 会稳定超时；首字等待由 read=None +
# stream_first_event_timeout_seconds 负责，两者不要混为一谈。

logger = logging.getLogger(__name__)


# `get_detail_param` 成功路径的 body 上限：**独立于错误体的 256KB**。
# 该端点一次返回全部模型配置（2026-11-24 实测 54 条 / 535,796 字节，且不带
# `content-length`、分块传输），是正常业务数据而不是诊断用的错误信封。复用
# `base.BOUNDED_BODY_LIMIT` 会让动态模型拉取 100% 失败并静默回退静态表
# （issue #56）。8MB 仍是有界的：模型数翻十倍也够，同时挡住被控上游灌内存。
MODELS_BODY_LIMIT = 8 * 1024 * 1024

# SOLO 静态模型表（动态拉取失败时回退）。
#
# **只收客户端可见的模型**（上游 `is_invisible_to_user=false`，2026-11-24 实测），
# 且不得与默认 `MODEL_BLOCKLIST` 冲突（冲突条目会在合并层被滤掉，兜底表白写）。
# 回退表是「上游拿不到时至少还能用」的兜底，收进内部模型（`*_subagent`、
# `summary`、`custom_model_*` 槽位、已隐藏的旧型号）等于把内部代号暴露给客户端，
# 而且是靠可热更的黑名单兜——用户精简黑名单（默认值误杀太多真实模型时很常见）
# 就会漏出去。可见性由上游权威字段判定（见 `fetch_models`），静态表跟它对齐。
STATIC_MODELS: tuple[str, ...] = (
    # 豆包（Seed 2.1 族在售）
    "Doubao-Seed-2.1-Pro", "Doubao-Seed-2.1-Turbo", "Doubao-Seed-Evolving",
    # 智谱
    "glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx",
    # DeepSeek
    "deepseek-v4.1-flash",
    # Kimi
    "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed",
    # 小米 / MiniMax / StepFun / Qwen
    "mimo-v2.6-flash", "mimo-v2.6-pro", "minimax-m3.1-flash",
    "step-5-preview", "qwen4-max", "qwen3.8-max",
)


def prepare_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """OpenAI 请求体 → SOLO llm_utils_chat 请求体。

    - messages.content 字符串 → [{"type":"text","text":...}]
    - stream 强制 true（非流式由本服务聚合）
    - model → config_name + model；function 固定 solo_work_lite
    - tools/tool_choice 归一化
    """
    body: dict[str, Any] = dict(payload)
    # 出站改写只作用于副本：浅拷贝与请求原文共享 messages 内层 dict，
    # developer→system 的原地改写会穿透回 request.raw；会话粘性（pin_for /
    # remember）两侧都必须看同一份原文，穿透会让指纹链失配、粘性静默失效
    body["messages"] = copy.deepcopy(body.get("messages"))
    body["stream"] = True
    body["function"] = FUNCTION
    body["config_name"] = model
    body["model"] = model

    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            # OpenAI developer 角色（PI 等客户端对 reasoning 模型使用）
            # TRAE 上游不认：静默返回空流（3003）→ 归一为 system
            if isinstance(message, dict) and message.get("role") == "developer":
                message["role"] = "system"
    if isinstance(messages, list):
        rewritten: list[Any] = []
        for message in messages:
            if not isinstance(message, dict):
                rewritten.append(message)
                continue
            item = dict(message)
            content = item.get("content")
            if isinstance(content, str):
                item["content"] = [{"type": "text", "text": content}]
            elif isinstance(content, list):
                pass  # 已是数组 → 透传
            tool_calls = item.get("tool_calls")
            if isinstance(tool_calls, list):
                kept = []
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        continue
                    # OpenAI function{name,arguments} → SOLO function_call；
                    # 上游要求 FunctionCall.Name 必填，无 name 的剔除
                    if not str(fn.get("name") or "").strip():
                        continue
                    tc = dict(tc)
                    tc["function_call"] = fn
                    del tc["function"]
                    kept.append(tc)
                if kept:
                    item["tool_calls"] = kept
                else:
                    item.pop("tool_calls", None)
                    # 全部 tool_call 被剔（如历史中的空 name 脏数据）：
                    # content 为空的 assistant 占位消息也一并丢弃
                    if item.get("content") is None:
                        continue
            rewritten.append(item)
        body["messages"] = rewritten

    _normalize_tools(body)
    _drop_orphan_tool_results(body)
    return body


def _drop_orphan_tool_results(body: dict[str, Any]) -> None:
    """删除引用了已剔除 tool_call 的悬空 role=tool 消息（TRAE 空流对策）。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return
    known_call_ids = {
        tc.get("id")
        for m in messages if isinstance(m, dict) and m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)
    }
    body["messages"] = [
        m for m in messages
        if not (isinstance(m, dict) and m.get("role") == "tool"
                and m.get("tool_call_id") not in known_call_ids)
    ]


def _normalize_tools(body: dict[str, Any]) -> None:
    """tool_choice: "none" 删 tools；function 对象 → name 字符串。"""
    choice = body.get("tool_choice")
    if choice == "none" or (isinstance(choice, dict) and choice.get("type") == "none"):
        body.pop("tool_choice", None)
        body.pop("tools", None)
        body.pop("functions", None)
        return
    if isinstance(choice, dict):
        function = choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if choice.get("type") == "function" and isinstance(name, str) and name:
            body["tool_choice"] = name
        else:
            # 结构无法无损映射（缺 name 的 function、未知 type）→ 删除而非透传
            body.pop("tool_choice", None)
    if body.get("tools") is None:
        body.pop("tools", None)
        return
    _stringify_tool_parameters(body)


def _stringify_tool_parameters(body: dict[str, Any]) -> None:
    """OpenAI 的 function.parameters 是 object，TRAE（Go）要求 JSON 字符串。

    实测不转换 → 400 code=4001 "cannot unmarshal object into Go struct
    field FunctionDefinition.tools.function.parameters of type string"。
    """
    tools = body.get("tools")
    if not isinstance(tools, list):
        return
    normalized: list[Any] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool = dict(tool)
        function = tool.get("function")
        if isinstance(function, dict):
            function = dict(function)
            params = function.get("parameters")
            if isinstance(params, (dict, list)):
                function["parameters"] = json.dumps(params, ensure_ascii=False)
            elif params is None:
                function["parameters"] = "{}"
            tool["function"] = function
        normalized.append(tool)
    body["tools"] = normalized


def _assumed_cache_tokens(input_tokens: object, ratio: object) -> int | None:
    """按假定命中比例推算缓存命中 token；参数不成立时返回 None。

    只在 `input_tokens` 是**非负 int**（bool 不算）且 `ratio` 是正的有限数时
    推算，比例 >1 先钳到 1，结果再钳到 `[0, input_tokens]`：上游不报缓存时
    给定价一个合理的命中假设，但绝不能推出比输入总量还大的命中数。
    ratio 来自运行期热更配置，NaN / inf / 字符串都可能传进来，一律不推算
    ——宁可少估，也不能让一次流请求因为坏配置崩掉。
    """
    if not isinstance(input_tokens, int) or isinstance(input_tokens, bool):
        return None
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        return None
    if not math.isfinite(ratio) or ratio <= 0 or input_tokens < 0:
        return None
    effective_ratio = min(float(ratio), 1.0)
    return max(0, min(int(input_tokens * effective_ratio), input_tokens))


def _fill_estimated_credit(event: Event, model: str) -> None:
    """USAGE 事件补推算积分：上游不给单请求积分，按官方单价折算并标 estimated。

    只在该事件确实带 token 且未携带上游 credit 时补（上游将来若返回真值，
    不覆盖）。模型未收录时 pricing 返回 None，保持 credit 为 None。
    缓存命中优先用 `cached_tokens_effective`（上游不报时由 provider 按假定
    比例推算，只影响定价），缺省才回落到上游真值 `cached_tokens`。
    """
    usage = event.usage
    if event.kind is not EventKind.USAGE or usage is None or usage.credit is not None:
        return
    cached = (usage.cached_tokens_effective if usage.cached_tokens_effective is not None
              else usage.cached_tokens)
    credit = pricing.estimate_credit(
        model, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
        cached_tokens=cached)
    if credit is not None:
        usage.credit = credit
        usage.credit_estimated = True


def _is_legal_device_id(raw: str | None) -> bool:
    """设备号合法性单一真源：纯 ASCII 十进制、int() 可解析且 <= 2^52-2。

    聊天（_normalized_device_id）与签到（ug_headers）共用，避免口径漂移：
    全角/阿拉伯数字等 isdigit() 为 True 的字符透传进请求头会抛 UnicodeEncodeError。
    """
    if not raw or not raw.isascii() or not raw.isdigit():
        return False
    try:
        value = int(raw)
    except ValueError:  # 超长数字串（如 5000 位）int() 拒绝，按非法处理
        return False
    return 0 < value <= TRAE_DEVICE_ID_MAX


def _normalized_device_id(credential: TraeCredential) -> str:
    """X-Device-Id 必须是纯十进制且 <= 2^52-2，否则 Trae CN 聊天恒回 4011。

    旧凭证（hex32）与空值按凭证自带的稳定种子派生，保证同一凭证设备号不变。
    """
    raw = (credential.device_id or "").strip()
    if _is_legal_device_id(raw):
        return raw
    seed = (credential.uid or raw or credential.access_token[:32] or "").strip()
    if not seed:
        return ""
    digest = hashlib.sha256(f"trae-device:{seed}".encode()).hexdigest()
    return str(int(digest[:13], 16) % TRAE_DEVICE_ID_MAX + 1)


def solo_headers(credential: TraeCredential, *, stream: bool = True) -> dict[str, str]:
    """聊天/模型端点头（agent host）。逐项对照原实现 SOLOHeaders（实测必须）。"""
    token = credential.access_token
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": f"Trae/{IDE_VERSION}",
        "Authorization": f"Cloud-IDE-JWT {token}",
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-App-Id": APP_ID,
        "X-App-Version": "default",
        "X-Ide-Version": IDE_VERSION,
        "X-Ide-Version-Code": IDE_VERSION_CODE,
        "X-App-Version-Code": IDE_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": "windows",
        "X-OS-Version": OS_VERSION,
        "X-Device-Brand": DEVICE_BRAND,
        "Request-Traffic-Type": "prod",
    }
    if credential.uid:
        headers["X-Uid"] = credential.uid
    if credential.machine_id:
        headers["X-Machine-Id"] = credential.machine_id
    device_id = _normalized_device_id(credential)
    if device_id:
        headers["X-Device-Id"] = device_id
    return headers


def agent_task_headers(
    credential: TraeCredential, *, pin: str, at: str,
    now_ms: int | None = None, trace: str | None = None,
) -> dict[str, str]:
    """create_agent_task 请求头（对齐参考 f3f2fb47 buildAgentTaskHeaders）。

    沿用 SOLO 身份头，覆盖 3.4.x 桌面版本、平台/渠道头、链路追踪与加密字段。
    """
    headers = solo_headers(credential)
    trace_id = trace or secrets.token_hex(16)
    span = secrets.token_hex(8)
    requested_ms = int(time.time() * 1000) if now_ms is None else now_ms
    headers.update({
        "Content-Type": "application/json",
        "Accept": "*/*",
        "User-Agent": "TraeClient/TTNet",
        "App-Version": AGENT_TASK_CLIENT_VERSION,
        "X-App-Version": AGENT_TASK_CLIENT_VERSION,
        "X-Ide-Version": AGENT_TASK_CLIENT_VERSION,
        "X-Ide-Version-Code": AGENT_TASK_CLIENT_VERSION_CODE,
        "X-App-Version-Code": AGENT_TASK_CLIENT_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": "stable_cn",
        "Package-Type": "stable_cn",
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": OS_VERSION,
        "X-Device-Brand": AGENT_TASK_DEVICE_BRAND,
        "Request-Traffic-Type": "prod",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace_id,
        # 网关准入头（任一缺失即 403 access_rejected [U002]），值非空即可
        "X-Helios": f"1:{trace_id}:{span}",
        "X-Medusa": "m" + span,
        "Traceparent": f"00-{trace_id}-{span}-01",
        "X-Flow-Traceparent": f"04-{trace_id}-{span}-01",
        "X-Request-Id": f"req_{uuid.uuid4()}",
        "X-Trae-Request-Id": str(uuid.uuid4()),
        "X-Request-Pin": pin,
        "X-Requested-At": at,
        "X-Requested-At-Ms": str(requested_ms),
    })
    return headers


def _is_access_rejected(error: UpstreamHTTPError) -> bool:
    """403 且 body 含 access_rejected（官方新端点对旧账号的拒绝标记）。"""
    if error.status != 403:
        return False
    return "access_rejected" in error.body.decode("utf-8", errors="replace")


def ug_headers(credential: TraeCredential, *, device_id: str = "") -> dict[str, str]:
    """签到/积分端点头（api.trae.cn）。

    设备头是签到 API 的隐藏必填项（论坛实测 topic/180147）：缺 X-Device-Id 时
    status 直接返回 9004（参数错误）。取值需要是数字串，且**不宜复用**——两者
    的观测依据见 credential.new_checkin_device_id 的注释。上限与聊天侧统一
    （TRAE_DEVICE_ID_MAX），签到号同样不越过 2^52-2。

    未显式传入时每次生成一个新的数字串；调用方需要同一设备号跨请求一致时
    （如 9074 后原样重试）才自行传入。传入非数字串时回落为新生成值：
    凭证自带的 deviceId 是登录 URL 用的 hex32，拿它调 claim 会得到 9074。
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"Trae/{IDE_VERSION}",
        "Authorization": f"Cloud-IDE-JWT {credential.access_token}",
        "X-User-Region": "CN",
    }
    # machine_id 保持登录时那一对（它不是签到的校验项，换掉反而可能与登录态不匹配）
    if credential.machine_id:
        headers["X-Machine-Id"] = credential.machine_id
    effective = device_id if _is_legal_device_id(device_id) else new_checkin_device_id()
    headers["X-Device-Id"] = effective
    if credential.uid:
        headers["X-Uid"] = credential.uid
    return headers


def oauth_headers() -> dict[str, str]:
    """兑换/用户信息头：无签名，仅 UA（对照原实现 OAuthHeaders）。"""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"Trae/{IDE_VERSION}",
    }


class TraeClient(LazyClients):
    """上游 HTTP 客户端。host 可覆盖，便于测试。"""

    # 上游「最近一次报过缓存命中」距今超过这个窗口，就把随后的 0 当**未上报**
    # 而不是真 0：TRAE 自 2026-10-24 起 `cache_read_input_tokens` 恒为 0、
    # `prompt_cache_pool_record` 恒为 null，但计费仍按缓存折扣（用本账号
    # credit_events 余额差反解确认）。窗口内保留 0 是给「同一会话偶发未命中」
    # 留余地，避免把真 0 误判成未上报。
    CACHE_REPORT_STALE_SECONDS = 6 * 3600

    def __init__(
        self,
        *,
        agent_host: str = AGENT_HOST,
        ug_host: str = UG_HOST,
        oauth_host: str = OAUTH_HOST,
        stream_client: httpx.AsyncClient | None = None,
        short_client: httpx.AsyncClient | None = None,
        proxy: str | None = None,
        assumed_cache_ratio: Callable[[], float] | None = None,
        chat_transport: Callable[[], str] | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.agent_host = agent_host
        self.ug_host = ug_host
        self.oauth_host = oauth_host
        self._stream_client = stream_client
        self._short_client = short_client
        self._proxy = proxy
        # 热读回调：运行期改配置立刻生效，不必重建客户端。缺省 0 表示
        # 「不推算」，此时未上报的缓存只落 NULL，定价按 0 命中算。
        self._assumed_cache_ratio = assumed_cache_ratio or (lambda: 0.0)
        # 对话通道热读：生产由 main 注入 runtime.trae_chat_transport（默认
        # create_agent_task）；直连构造（如单测）不传时仍为 llm_utils_chat。
        self._chat_transport = chat_transport or (lambda: "llm_utils_chat")
        self._now = now
        self._last_cache_hit_at: float | None = None
        self._cache_unreported_logged = False

    # ------------------------------------------------------------- 聊天流

    async def stream_chat(
        self, credential: TraeCredential, payload: dict[str, Any], model: str,
    ) -> AsyncIterator[Event]:
        """选通道 POST 聊天；create_agent_task 遇 403 access_rejected 自动回退旧通道。"""
        if self._chat_transport() == "create_agent_task":
            try:
                async for event in self._stream_agent_task(credential, payload, model):
                    yield event
                return
            except UpstreamHTTPError as error:
                if not _is_access_rejected(error):
                    raise
                logger.warning(
                    "TRAE create_agent_task 通道 403 access_rejected，回退 llm_utils_chat")
        async for event in self._stream_legacy(credential, payload, model):
            yield event

    async def _stream_legacy(
        self, credential: TraeCredential, payload: dict[str, Any], model: str,
    ) -> AsyncIterator[Event]:
        """POST llm_utils_chat 并逐事件产出中立 Event。非 2xx 抛 UpstreamHTTPError。"""
        body = prepare_body(payload, model)
        url = f"{self.agent_host}{EP_CHAT}"
        async with self._stream.stream(
            "POST", url, json=body, headers=solo_headers(credential),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            model_hint: str | None = None
            async for frame in iter_frames(response.aiter_bytes()):
                # 元数据帧（extra_info 等）回显的真实模型名：贴到后续事件上，
                # 供 executor 做「静默替换」观测（帧本身无下游语义，不产出事件）
                hint = trae_events.frame_model(frame)
                if hint is not None:
                    model_hint = hint
                for event in trae_events.parse_all_events(frame):
                    if event.model is None and model_hint is not None:
                        event.model = model_hint
                    self._normalize_cache_reporting(event)
                    _fill_estimated_credit(event, model)
                    yield event

    async def _stream_agent_task(
        self, credential: TraeCredential, payload: dict[str, Any], model: str,
    ) -> AsyncIterator[Event]:
        """POST create_agent_task 并逐事件产出中立 Event（复用 SOLO 事件解析）。"""
        body = trae_events.build_agent_task_body(
            payload, model, uid=credential.uid or "",
            device_id=_normalized_device_id(credential),
            token=credential.access_token or "")
        if body is None:
            raise UpstreamProtocolViolation("create_agent_task: messages 无可对话内容")
        sealed, pin, at = trae_events.seal_agent_task_body(
            json.dumps(body, ensure_ascii=False))
        url = f"{self.agent_host}{EP_CHAT_AGENT_TASK}"
        async with self._stream.stream(
            "POST", url, content=sealed.encode("ascii"),
            headers=agent_task_headers(credential, pin=pin, at=at),
        ) as response:
            if response.status_code >= 400:
                raw = await base.read_body_bounded(response)
                raise UpstreamHTTPError(response.status_code, raw,
                                        **base.retry_hints(response.headers))
            async for frame in iter_frames(response.aiter_bytes()):
                translated = trae_events.translate_agent_task_frame(frame)
                if translated is None:
                    continue
                for event in trae_events.parse_all_events(translated):
                    self._normalize_cache_reporting(event)
                    _fill_estimated_credit(event, model)
                    yield event

    # ---------------------------------------------------------- 缓存命中归一

    def _normalize_cache_reporting(self, event: Event) -> None:
        """USAGE 事件的缓存上报归一：把「上游不报」与「真 0」区分开。

        TRAE 自 2026-10-24 起不再报缓存命中（恒 0 / null），但计费仍按缓存
        折扣。直接信 0 会让成本估算系统性偏高，所以：

        - `>0`：上游确实报了命中 → 记时刻，`cached_tokens_effective` 取真值。
        - `==0`：仅当最近 `CACHE_REPORT_STALE_SECONDS` 内见过 `>0` 才当真 0；
          否则视为「上游不再上报」。
        - `None`：上游从未给该字段 → 未上报。

        未上报时把 `usage.cached_tokens` 置 None（DB 落 NULL = 未上报，报表
        不撒谎），再按 `assumed_cache_ratio` 推算 `cached_tokens_effective`
        供定价使用。比例是热读回调，每次事件都重新取。
        """
        usage = event.usage
        if event.kind is not EventKind.USAGE or usage is None:
            return
        cached = usage.cached_tokens
        if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
            self._last_cache_hit_at = self._now()
            usage.cached_tokens_effective = cached
            if self._cache_unreported_logged:
                # 恢复上报：只打一次，重置标记好让下一次中断能再报一次
                self._cache_unreported_logged = False
                logger.info("TRAE 恢复上报缓存命中，停止按假定比例推算")
            return
        if isinstance(cached, int) and not isinstance(cached, bool):
            # == 0：窗口内见过命中就当真 0（effective=0），否则按未上报处理
            hit_at = self._last_cache_hit_at
            if hit_at is not None and self._now() - hit_at < self.CACHE_REPORT_STALE_SECONDS:
                usage.cached_tokens_effective = 0
                return
        # 未上报（0 且已过窗口 / None）：清空真值，按比例推算有效命中
        usage.cached_tokens = None
        ratio = self._assumed_cache_ratio()
        usage.cached_tokens_effective = _assumed_cache_tokens(usage.input_tokens, ratio)
        if not self._cache_unreported_logged:
            self._cache_unreported_logged = True
            # 比例来自热更配置，可能是坏值（字符串/NaN）：日志只做安全格式化，
            # 绝不让一条 INFO 把流请求带崩（logging 内部也只吞掉格式化异常）
            shown = (f"{ratio:.2f}"
                     if isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
                     else repr(ratio))
            logger.info(
                "TRAE 未上报缓存命中，按假定比例 %s 推算有效命中用于定价"
                "（报表仍记为未上报）", shown)

    # ---------------------------------------------------------- 短请求接口

    async def fetch_models(self, credential: TraeCredential,
                           *, identities: frozenset[int] | None = None,
                           excluded: set[str] | None = None) -> list[Model]:
        """拉取模型清单，按上游权威字段过滤**客户端看不到 / 本账号用不了**的条目。

        两道过滤都基于上游字段，不依赖命名约定（黑名单是用户可热更的，且它
        是**全局**的——用它兜内部模型会误伤其他渠道的同名模型）：

        1. `is_invisible_to_user is True`：内部模型（`*_subagent` / `summary` /
           `custom_model_*` 槽位 / 已隐藏的旧型号），Trae 客户端根本不展示。
        2. `display_contact_config.access.data.identity_list` 不含本账号拥有的
           身份：免费档（`0`）看不到会员模型，选中必回 1005。`identities=None`
           表示不按身份过滤（老调用方 / 不做身份判定的场景）。

        `excluded` 是**输出参数**：被过滤掉的 config_name（小写）会写进去。
        调用方（`TraeProvider.list_models`）用它把静态兜底表里同样的条目也摘掉
        ——否则「动态拉取成功但该模型被身份过滤」时，静态骨架又把它补回来，
        客户端照样看到一个一调用就 1005 的模型。

        过滤后为空仍抛协议违规：那说明上游形状变了，回退静态表比返回空表好。
        """
        body = {
            "function": FUNCTION, "config_names": None, "need_prompt": False,
            "current_config_info": None, "poly_prompt": True,
            "mode_type": None, "agent_type": None,
        }
        data = await self._post_json(
            f"{self.agent_host}{EP_MODELS}", body, solo_headers(credential, stream=False),
            limit=MODELS_BODY_LIMIT,
        )
        configs = data.get("config_info_list")
        if not isinstance(configs, list):
            raise UpstreamProtocolViolation("models response missing config_info_list")
        hidden: list[str] = []
        unavailable: list[str] = []
        models: list[Model] = []
        for config in configs:
            if not isinstance(config, dict) or not config.get("config_name"):
                continue
            name = str(config["config_name"])
            if config.get("is_invisible_to_user") is True:
                hidden.append(name)
                continue
            if identities is not None:
                allowed = _identity_list(config)
                if allowed and not (allowed & identities):
                    unavailable.append(name)
                    continue
            models.append(self._to_model(config))
        if excluded is not None:
            excluded.update(name.lower() for name in hidden + unavailable)
        if hidden or unavailable:
            logger.info(
                "TRAE 模型清单过滤：隐藏 %d 条（is_invisible_to_user），"
                "本账号身份无权 %d 条（identity_list）: %s",
                len(hidden), len(unavailable),
                ",".join(unavailable) or "-")
        if not models:
            raise UpstreamProtocolViolation("models api returned empty list")
        return models

    @staticmethod
    def _to_model(config: dict) -> Model:
        """config 条目 → Model：解析消耗倍率与上下文窗口（缺失留空）。

        倍率在 display_contact_config（JSON 字符串）里：
        consumption_rate.enable 且有 data.rate 时才可信。
        """
        display = config.get("display_config")
        if not isinstance(display, dict):
            display = {}
        credit_rate: float | None = None
        contact = config.get("display_contact_config")
        if isinstance(contact, str) and contact:
            try:
                parsed = json.loads(contact)
            except ValueError:
                parsed = None
            rate_info = (parsed or {}).get("consumption_rate") or {}
            if rate_info.get("enable") and isinstance(rate_info.get("data"), dict):
                rate = rate_info["data"].get("rate")
                if isinstance(rate, (int, float)) and not isinstance(rate, bool):
                    credit_rate = float(rate)
        max_input = _context_window(config)
        return Model(
            id=str(config["config_name"]),
            name=str(display.get("display_name") or ""),
            credit_rate=credit_rate,
            max_input_tokens=max_input,
            supports_reasoning=_trae_supports_reasoning(config),
            # TRAE 的 reasoning_effort_config 只有 support_thinking 布尔，
            # 无档位信息 → default_effort 保持 None（透传 None 优于编造）
            default_effort=None,
        )

    async def fetch_quota(self, credential: TraeCredential) -> Quota:
        """ide_user_ent_usage：remain = limit - used；多权益包求和。

        同时保留每个权益包的名称/额度/已用/到期，供管理台展示奖励积分明细
        （它们各自独立到期，汇总数字看不出是哪些包、什么时候过期）。

        `expiry_ladder` 也一并填充：实测 TRAE 的权益包**确实各自独立到期**
        （每月登录积分按月、签到奖励各有到期日），不是「无周期概念」。只填
        展示用的 packages 会让「到期积分」行恒为空，快过期的积分拿不到优先
        消耗——这正是调度该避免的白丢。口径与 CodeBuddy 一致：阶梯只收
        「未过期 + 有余额」的包（已过期积分作废、已用完的包不携带积分）。
        """
        data = await self._post_json(
            f"{self.ug_host}/trae/api/v2/pay/ide_user_ent_usage", {},
            ug_headers(credential),
        )
        packs = data.get("user_entitlement_pack_list")
        if not isinstance(packs, list):
            raise UpstreamProtocolViolation("quota response missing pack list")
        now_epoch = time.time()
        limit = 0.0
        used = 0.0
        ladder: list[tuple[int, float]] = []
        packages: list[dict[str, Any]] = []
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            base = (pack.get("entitlement_base_info") or {}).get("quota") or {}
            pack_limit = base.get("credits_limit")
            if not isinstance(pack_limit, (int, float)) or pack_limit <= 0:
                continue
            pack_used = (pack.get("usage") or {}).get("credits_amount")
            used_value = float(pack_used) if isinstance(pack_used, (int, float)) else 0.0
            balance = max(0.0, float(pack_limit) - used_value)
            end = _pack_end(pack)
            limit += float(pack_limit)
            used += used_value
            packages.append({
                "name": _pack_name(pack),
                "total": float(pack_limit),
                "used": used_value,
                "end": end,
            })
            # 到期阶梯（选号指标）：上游会把已过期/已用完的包一起返回，
            # 不排除则「最早到期」永远指向过去、指标恒为 0。
            if end is None or end <= now_epoch or balance <= 0:
                continue
            ladder.append((end, balance))
        return Quota(remaining=max(0.0, limit - used), total=limit,
                     expiry_ladder=ladder, packages=packages or None,
                     probed_at=int(now_epoch))

    async def fetch_checkin_status(self, credential: TraeCredential,
                                   *, device_id: str = "") -> dict[str, Any]:
        """checkin_credits/status：checked_in / credits / enable。"""
        data = await self._post_json(
            f"{self.ug_host}{trae_events.EP_CHECKIN_STATUS}", {},
            ug_headers(credential, device_id=device_id))
        return {
            "checked_in": bool(data.get("checked_in")),
            "credits": data.get("credits"),
            "enable": bool(data.get("enable")),
        }

    async def claim_checkin(self, credential: TraeCredential,
                            *, device_id: str = "") -> dict[str, Any] | None:
        """checkin_credits/claim：领取当日积分。"""
        return await self._post_json(
            f"{self.ug_host}{trae_events.EP_CHECKIN_CLAIM}", {},
            ug_headers(credential, device_id=device_id))

    async def refresh_token(self, credential: TraeCredential) -> TraeCredential:
        """ExchangeToken；失败不改写原凭证字段。"""
        host = resolve_oauth_host(credential, self.oauth_host)
        body = {"ClientID": CLIENT_ID, "RefreshToken": credential.refresh_token,
                "ClientSecret": "-", "UserID": ""}
        data = await self._post_json(f"{host}{EP_EXCHANGE}", body, oauth_headers())
        result = data.get("Result")
        if not isinstance(result, dict) or not result.get("Token"):
            raise UpstreamProtocolViolation("refresh_failed: no token in response")
        expires_raw = result.get("TokenExpireAt")
        expires_at = credential.expires_at
        if isinstance(expires_raw, (int, float)) and expires_raw > 0:
            expires_at = normalize_epoch(int(expires_raw))
        elif isinstance(result.get("TokenExpireDuration"), (int, float)):
            expires_at = int(time.time()) + int(result["TokenExpireDuration"])
        return TraeCredential(
            uid=credential.uid, access_token=str(result["Token"]),
            refresh_token=str(result.get("RefreshToken") or credential.refresh_token),
            expires_at=expires_at, domain=credential.domain, api_host=credential.api_host,
            machine_id=credential.machine_id, device_id=credential.device_id,
            enterprise_id=credential.enterprise_id, nickname=credential.nickname,
        )

    async def get_user_info(self, credential: TraeCredential) -> tuple[str, str]:
        """返回 (uid, nickname)；失败不影响主流程。"""
        host = resolve_oauth_host(credential, self.oauth_host)
        data = await self._post_json(
            f"{host}{EP_USER_INFO}", {"ReqSource": "IDE"},
            oauth_headers() | {"X-Cloudide-Token": credential.access_token},
        )
        result = data.get("Result")
        if not isinstance(result, dict):
            raise UpstreamProtocolViolation("userinfo response missing Result")
        return str(result.get("UserID") or ""), str(result.get("ScreenName") or "")

    async def _post_json(self, url: str, body: dict[str, Any],
                         headers: dict[str, str], *,
                         limit: int = base.BOUNDED_BODY_LIMIT) -> dict[str, Any]:
        """短请求 → JSON。成功路径同样有界（被控上游回超大 body 不能撑爆内存）。

        `limit` 默认沿用错误体那档 256KB：绝大多数短接口（refresh / quota /
        checkin / userinfo）的响应只有几百字节，用小上限是对的。**模型清单
        例外**——它一次返回全部配置（实测 535KB，且不带 content-length），
        必须由调用点传 `MODELS_BODY_LIMIT`，否则动态拉取恒失败（issue #56）。
        """
        response = await self._short.post(url, json=body, headers=headers)
        data = await json_or_raise(
            response, UpstreamHTTPError, url,
            public="upstream returned a non-JSON response",
            limit=limit)
        if not isinstance(data, dict):
            raise UpstreamProtocolViolation(
                f"unexpected response shape from {url}",
                public="upstream returned an unexpected response shape")
        return data


def _trae_supports_reasoning(config: dict[str, Any]) -> bool | None:
    """TRAE 侧推理能力判定（实测两处上游字段）。

    优先 `display_config.model_capability == "reasoning_model"`；缺失时回落
    `reasoning_effort_config.support_thinking`。两者都不可信时返回 None。
    """
    display = config.get("display_config")
    if isinstance(display, dict):
        capability = display.get("model_capability")
        if isinstance(capability, str) and capability:
            return capability == "reasoning_model"
    effort = config.get("reasoning_effort_config")
    if isinstance(effort, dict) and isinstance(effort.get("support_thinking"), bool):
        return effort["support_thinking"]
    return None


def _context_window(config: dict[str, Any]) -> int | None:
    """上下文窗口：取 `max`，缺失或非法时回落 `dev`。

    上游 `context_window_tokens` 是 `{dev, max}` 两档：`max` 是模型真实上限
    （如 glm-5.3 的 1M、mimo 的 981504），`dev` 是保守档（200k 量级）。
    只读 `dev` 会让列表里 1M 上下文的模型报 200k，客户端的上下文压缩提前
    触发，把本可以装下的对话截断。`max` 不大于 `dev` 时没有信息量，按 `dev`。
    """
    window = config.get("context_window_tokens")
    if not isinstance(window, dict):
        return None
    dev = _positive_int(window.get("dev"))
    top = _positive_int(window.get("max"))
    if top is not None and (dev is None or top > dev):
        return top
    return dev


def _positive_int(value: Any) -> int | None:
    """严格正整数：bool / 非 int / ≤0 一律视为缺失。"""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


def _identity_list(config: dict[str, Any]) -> frozenset[int]:
    """上游给该模型配置的访问身份白名单（空集 = 未声明，不过滤）。

    `display_contact_config` 是 **JSON 字符串**（不是 dict），需要二次解析；
    里面 `access.data.identity_list` 是身份编号数组：`0` 免费档，`1/2/3/5/100`
    是各档付费会员 / 团队 / 内部身份。白名单不含 `0` 的模型对免费账号一律回
    1005（权益不足），选中必失败——比看不到更糟，故在拉取时按本账号身份过滤。

    任何一层形状不符都返回空集（**不过滤**）：宁可按老行为全部展示，也不要
    因为上游加字段/改结构把整个清单误滤空。
    """
    contact = config.get("display_contact_config")
    if isinstance(contact, str) and contact:
        try:
            parsed = json.loads(contact)
        except ValueError:
            return frozenset()
    elif isinstance(contact, dict):
        parsed = contact
    else:
        return frozenset()
    if not isinstance(parsed, dict):
        return frozenset()
    access = parsed.get("access")
    if not isinstance(access, dict):
        return frozenset()
    data = access.get("data")
    if not isinstance(data, dict):
        return frozenset()
    raw = data.get("identity_list")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(item for item in raw
                     if isinstance(item, int) and not isinstance(item, bool))


def _pack_name(pack: dict[str, Any]) -> str:
    """权益包名称：优先 package_extra 的具体包名，逐级回落到描述。

    实测三种都有：福利积分（package_name）/ 每月登录积分（group_name）/
    老用户福利（display_desc）。全部缺失时给空串，展示层会跳过名称列。
    """
    base = pack.get("entitlement_base_info") or {}
    extra = (base.get("product_extra") or {}).get("package_extra") or {}
    for candidate in (extra.get("package_name"), pack.get("group_name"),
                      pack.get("display_desc")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def _pack_end(pack: dict[str, Any]) -> int | None:
    """权益包到期时间（epoch）。取不到返回 None，展示层显示「—」。"""
    base = pack.get("entitlement_base_info") or {}
    for candidate in (base.get("end_time"), pack.get("expire_time")):
        if isinstance(candidate, (int, float)) and candidate > 0:
            return normalize_epoch(int(candidate))
    return None


class UpstreamHTTPError(base.UpstreamHTTPError):
    """TRAE 上游非 2xx；kind() 走 TRAE 的 1005/400 规则。"""

    classify_status = staticmethod(trae_events.classify_status)


# 上游 OAuth 地址白名单：凭证 JSON 里的 apiHost 是用户可控输入，
# 一旦被伪造，ExchangeToken 会把真实 refreshToken 发往任意主机
# （PROPOSAL §6「真实 Token 绝不转发到未授权站点」）。
ALLOWED_OAUTH_HOSTS: frozenset[str] = frozenset(
    {AGENT_HOST, UG_HOST, OAUTH_HOST, "https://api.trae.cn", "https://api.trae.com.cn"}
)


def resolve_oauth_host(credential: TraeCredential, oauth_host: str) -> str:
    """校验凭证自带 apiHost；不在白名单时退回已核实的官方地址。

    只做一次校验、不抛异常：落库的旧凭证可能带任意 apiHost，
    抛错会让这些凭证永远无法刷新，退回官方地址既保住可用性又不泄 Token。
    """
    host = (credential.api_host or "").strip().rstrip("/")
    return host if host in ALLOWED_OAUTH_HOSTS else oauth_host


def _pacer_key(credential: TraeCredential) -> str:
    """聊天节流桶键：uid 优先，取不到时退到 access token。"""
    from ...tasks.pacer import stable_key

    return stable_key("trae", credential.uid or credential.access_token)


@dataclass(slots=True)
class TraeProvider:
    """Provider 协议实现（细接口）。"""

    client: TraeClient = field(default_factory=TraeClient)
    pacer: Any | None = None
    # 本账号拥有的身份集合（`display_contact_config.access.data.identity_list`
    # 里的编号，`0` = 免费档）。取值为 None 表示**不做身份过滤**——老调用方与
    # 不关心身份的场景保持「上游给什么就展示什么」的行为。
    # 传取值器而不是快照：这是热更项，改完下一次拉取立即生效。
    identities: Callable[[], frozenset[int] | None] | None = None

    id: str = "trae"

    # 动态模型拉取失败负缓存：失败后 N 秒内不再打上游（静态表兜底）。
    # 上游 /v1/models 每次都要拉取，故障期会反复失败；
    # 负缓存把无效请求压到 5 分钟一次（PROPOSAL §3.4 约定）。
    _dynamic_models_blocked_until: float | None = field(default=None, init=False)
    # 上次成功动态拉取的元数据（lower 名 → 字段表），静态表兜底时填倍率不丢
    _last_dynamic_meta: dict[str, dict] = field(default_factory=dict, init=False)
    # 上次成功拉取时被上游判为「隐藏 / 本账号无权」的模型（小写 config_name）。
    # 与 `_last_dynamic_meta` 同生命周期：负缓存期间沿用上次结论，静态骨架不会
    # 把它们补回来；改身份（会员开通）后下一次成功拉取即刷新。
    _last_excluded: set[str] = field(default_factory=set, init=False)
    # 上次动态拉取失败的原因（一行文本）；成功即清空。供 `model_list_source`
    # 把「本次回的是静态表」申报给服务层（issue #56：provider 内部吞掉异常后，
    # 服务层以为拉取成功，管理台完全看不出渠道一直在降级）。
    _last_dynamic_error: str = field(default="", init=False)

    def import_credential(self, raw: dict) -> dict:
        credential = parse_credential(raw)
        if not credential.uid:
            raise UpstreamProtocolViolation("credential missing uid")
        host = credential.api_host.strip().rstrip("/")
        if host and host not in ALLOWED_OAUTH_HOSTS:
            # 导入即拒绝：让用户立刻看到，而不是等下一次刷新时静默走官方地址
            raise UpstreamProtocolViolation(
                f"apiHost {host!r} is not in the TRAE allowed upstream hosts")
        return credential.to_dict()

    def credential_from(self, credential_data: dict) -> TraeCredential:
        """供 RefreshTask 判断是否进入刷新窗口（预刷新）。

        缺少这个方法时 `_needs_refresh` 对 TRAE 恒返回 False，
        凭证只能等 access token 过期后被动失效，永远不预刷新。
        """
        return TraeCredential.from_dict(credential_data)

    def classify(self, status: int, body: bytes) -> ErrKind:
        return trae_events.classify_status(status, body)

    async def probe_quota(self, credential_data: dict) -> Quota:
        return await self.client.fetch_quota(TraeCredential.from_dict(credential_data))

    async def list_models(self, credential_data: dict) -> list[Model]:
        """动态拉取 + 静态表合并：静态表的实测大小写优先，元数据继承动态结果。

        TRAE 上游列表数据与实际行为不一致（实测小写名 4001、驼峰名成功），
        因此重名条目的 id 用静态表的实测大小写，但保留动态条目的
        倍率 / token 上限等元数据。动态拉取失败（负缓存期）时，
        静态表条目用上次成功动态拉取的元数据填充，倍率不丢。

        动态结果已按 `is_invisible_to_user` 与本账号身份过滤过（见
        `TraeClient.fetch_models`），静态表也只收可见模型，两边口径一致——
        兜底不会把内部模型或会员专属模型漏给客户端。
        """
        by_lower: dict[str, Model] = {}
        excluded: set[str] = set(self._last_excluded)
        credential = TraeCredential.from_dict(credential_data)
        blocked_until = self._dynamic_models_blocked_until
        if not credential.access_token:
            # 无 token 时压根打不了上游：如实申报降级，别让服务层以为这是真值
            self._last_dynamic_error = "凭证缺少 accessToken，未拉取动态模型"
            logger.warning("TRAE 凭证缺少 accessToken，模型列表直接使用静态表")
        if credential.access_token and (blocked_until is None
                                        or time.monotonic() >= blocked_until):
            try:
                identities = self.identities() if self.identities is not None else None
                for model in await self.client.fetch_models(
                        credential, identities=identities, excluded=excluded):
                    by_lower.setdefault(model.id.lower(), model)
                self._dynamic_models_blocked_until = None   # 成功即清除负缓存
                self._last_dynamic_error = ""
                self._last_excluded = excluded
                self._last_dynamic_meta = {
                    lower: {"name": m.name, "credit_rate": m.credit_rate,
                            "max_input_tokens": m.max_input_tokens,
                            "max_output_tokens": m.max_output_tokens,
                            "supports_images": m.supports_images,
                            "supports_tool_call": m.supports_tool_call}
                    for lower, m in by_lower.items()}
            except Exception as error:  # noqa: BLE001 - 回退不是静默：错误带上日志
                self._dynamic_models_blocked_until = time.monotonic() + 300
                self._last_dynamic_error = error_text(error)
                logger.warning(
                    "TRAE 动态模型拉取失败，回退静态表 5 分钟: %s", error_text(error))
        # 静态表：重名时 id 用实测大小写，元数据优先取动态结果，
        # 其次取上次成功的动态拉取（负缓存期倍率不丢）
        merged: list[Model] = []
        for mid in STATIC_MODELS:
            lower = mid.lower()
            if lower in excluded:
                # 上游已明确把它标成隐藏 / 本账号无权：静态骨架不能再把它补回来
                # （否则「修好动态拉取」反而多出几个一调用就 1005 的模型）
                continue
            existing = by_lower.get(lower)
            if existing is not None:
                merged.append(Model(id=mid, name=existing.name,
                                    credit_rate=existing.credit_rate,
                                    max_input_tokens=existing.max_input_tokens,
                                    max_output_tokens=existing.max_output_tokens,
                                    supports_images=existing.supports_images,
                                    supports_tool_call=existing.supports_tool_call))
                continue
            meta = self._last_dynamic_meta.get(lower)
            if meta is not None and any(value is not None for value in meta.values()):
                merged.append(Model(id=mid, **meta))
            else:
                merged.append(Model(id=mid))
        # 动态独有的模型（静态表没有的新模型）附在后面
        known = {m.id.lower() for m in merged}
        for lower, model in by_lower.items():
            if lower not in known:
                merged.append(model)
        return merged

    async def stream_chat(self, credential_data: dict, payload: dict,
                          model: str) -> AsyncIterator[Event]:
        """引擎调用入口：dict 凭证 → 上游流 → 中立事件。"""
        credential = TraeCredential.from_dict(credential_data)
        key = _pacer_key(credential)
        async with paced(self.pacer, key):
            async for event in self.client.stream_chat(credential, payload, model):
                yield event

    def model_list_source(self) -> tuple[bool, str]:
        """最近一次 `list_models` 的表来源：`(是否静态兜底, 失败原因)`。

        服务层用它在「拉取成功」时识别降级（issue #56 第三条）：TRAE 在内部把
        动态拉取失败转成静态表并照常返回，服务层否则会把这次当成功，管理台与
        `/metrics` 都看不出渠道一直在降级。
        """
        error = self._last_dynamic_error
        return (bool(error), error)

    async def refresh(self, credential_data: dict) -> dict:
        refreshed = await self.client.refresh_token(TraeCredential.from_dict(credential_data))
        return refreshed.to_dict()

    async def aclose(self) -> None:
        """释放内部 HTTP 连接池。"""
        await self.client.aclose()

    def checkin_scope(self, credential_data: dict) -> str:
        """同上游账号的多凭证共享一次签到。"""
        return f"trae|{credential_data.get('uid', '')}"

    async def checkin(self, credential_data: dict) -> CheckinResult:
        """TRAE 签到：查状态 → 未签才领 → **回查确认积分到账**。

        判定纪律（吃过亏，勿简化）：claim 返回 `code:0` **不能**当作领取成功。
        当天已签过的账号，任何 device_id 的 claim 都返回 `code:0`（幂等），
        仅凭它判断会把「什么都没发生」报成成功。唯一可信的确认方式是回查
        `status.credits`：它来自上游的余额字段，只有它变了才发现得了。

        因此成功的判定分两种，都很明确：
        - 调用前就 `checked_in=True` → 今日已签（`already_checked_in`）
        - claim 后回查 `checked_in=True` 且 **`credits` 比 claim 前增加**
          → 真正领到（`credit` 为本次增量）
        claim 说成功但回查没有增量、也没有 `checked_in` → 如实报失败，不伪装。

        9074「当前参与用户太多」按限流处理（观测数据见 credential 模块注释）；
        一轮内最多试 `CHECKIN_ATTEMPTS` 次，每次换一个全新设备号（设备号复用是
        9074 的可疑诱因），仍失败则返回软失败——后台任务 10 分钟一轮，
        与上游的分钟级退避窗口自然错开。
        """
        credential = TraeCredential.from_dict(credential_data)
        last: CheckinResult | None = None
        for _ in range(CHECKIN_ATTEMPTS):
            # 同一个设备号贯穿本轮的 status 与 claim：两者是配对的校验参数
            device_id = new_checkin_device_id()
            before = await self.client.fetch_checkin_status(credential, device_id=device_id)
            if before["checked_in"]:
                return CheckinResult(ok=True, credit=None, message="今天已签到",
                                     already_checked_in=True)
            if not before["enable"]:
                return CheckinResult(ok=False, message="当前账号不可签到")
            claim = await self.client.claim_checkin(credential, device_id=device_id)
            code = claim.get("code")
            if code not in (0, None):
                # 软失败：不抛异常（后台任务按失败计数，当日不封账，下轮重试）
                last = CheckinResult(ok=False, code=int(code),
                                     message=str(claim.get("message") or "claim 失败"))
                continue
            # claim 说成功 → 必须回查确认，不能直接采信
            after = await self.client.fetch_checkin_status(credential, device_id=device_id)
            gained = _credit_delta(before["credits"], after["credits"])
            if after["checked_in"] and gained is not None:
                return CheckinResult(ok=True, credit=after["credits"], code=0,
                                     message=f"签到成功 +{gained}")
            last = CheckinResult(
                ok=False, code=0,
                message=("领取接口返回成功，但回查未确认积分到账"
                         f"（{before['credits']} → {after['credits']}）"))
        # 所有尝试都失败：返回最后一次的真实原因（不伪装成功）
        # 按构造不可达的兜底：进入本函数即至少有一次 checkin 尝试，循环体每次
        # 失败都会写 last，故 last 恒非 None（AGENTS 允许的「前置 return 已排除
        # 的死分支」例外）。
        return last if last is not None else CheckinResult(  # pragma: no cover
            ok=False, message="签到未完成")

    # ------------------------------------------------- callback 轨道

    def parse_login_url(self, raw_url: str) -> CallbackInfo:
        """解析 TRAE 登录回调链接。"""
        return parse_callback_url(raw_url)

    def build_login_url(self, callback_url: str, *, machine_id: str,
                        device_id: str) -> str:
        return build_login_url(callback_url, machine_id=machine_id, device_id=device_id)

    def start_auth(self, callback_url: str) -> AuthSession:
        """生成登录 URL。machine/device id 由调用方保管，落盘凭证必须复用同一对。"""
        machine_id, device_id = new_machine_identity()
        return AuthSession(
            flow=AuthFlow.CALLBACK, state=f"{machine_id}:{device_id}",
            callback_url=callback_url,
            auth_url=build_login_url(callback_url, machine_id=machine_id,
                                     device_id=device_id),
        )

    async def complete_callback(self, raw_url: str, state: str) -> dict:
        """回调链接 → ExchangeToken → 归一化凭证。

        state 形如 ``machine_id:device_id``，用于保证落盘凭证与登录时用的
        设备标识一致（原实现里这两者不一致会导致登录态与凭证不匹配）。
        """
        info = parse_callback_url(raw_url)
        machine_id, _, device_id = state.partition(":")
        if not machine_id or not device_id:
            raise UpstreamProtocolViolation("auth state missing machine/device id")

        # 回调只给 refreshToken，accessToken 必须由 ExchangeToken 换出来。
        # 换失败就没有可用凭证，绝不能用 refreshToken 充当 accessToken 混进池子。
        credential = credential_from_callback(
            info, "", machine_id=machine_id, device_id=device_id)
        try:
            credential = await self.client.refresh_token(credential)
        except UpstreamHTTPError as error:
            # 上游拒绝兑换（refreshToken 过期/失效）→ 归一为协议违规，
            # 让调用方按「凭证无效」处理，而不是把 HTTP 细节漏到 API 层
            raise UpstreamProtocolViolation(
                f"token exchange rejected: {error.status}") from error
        if not credential.uid:
            uid, nickname = await self.client.get_user_info(credential)
            credential = TraeCredential(
                uid=uid or credential.uid, access_token=credential.access_token,
                refresh_token=credential.refresh_token, expires_at=credential.expires_at,
                domain=credential.domain, api_host=credential.api_host,
                machine_id=credential.machine_id, device_id=credential.device_id,
                enterprise_id=credential.enterprise_id,
                nickname=nickname or credential.nickname)
        return credential.to_dict()

def _credit_delta(before: Any, after: Any) -> float | None:
    """积分增量：两个值都是有限数字时返回 after - before，否则 None。

    上游这两种情况都会出现：字段缺失、以及用 0 表示「不知道」。任一侧不可用就
    返回 None，由调用方按「未确认到账」处理——宁可报需要人看一眼，也不要把
    不确定当成成功。
    """
    if not isinstance(before, (int, float)) or not isinstance(after, (int, float)):
        return None
    if isinstance(before, bool) or isinstance(after, bool):
        return None
    left, right = float(before), float(after)
    if not (math.isfinite(left) and math.isfinite(right)):
        return None
    return right - left

