"""CodeBuddy SSE → 中立事件映射。

上游是 OpenAI 风格 SSE（data: {...choices[].delta...}），以 data: [DONE] 结束。
宽松解析：不在事件层做完整协议校验（AGENTS.md 约束），
但结构非法（JSON 坏、非对象、choices 非数组）必须显式失败而非静默。
"""

from __future__ import annotations

from typing import Any

from ...engine.sse import SSEFrame
from ...provider.base import (
    ErrKind,
    Event,
    EventKind,
    UpstreamProtocolViolation,  # noqa: F401 - credential/client 经本模块导入
    Usage,
    body_hint,
    business_codes,
    www_authenticate_param,
)
from ..openai_chunk import openai_event, openai_events, payload_of, usage_from_openai
from .after_tools import is_after_tools_refusal


def parse_frame(frame: SSEFrame) -> Event | None:
    """单帧 → 中立事件；[DONE] 与无 delta 的帧返回 None。"""
    payload = payload_of(frame, "CodeBuddy")
    if payload is None:
        return None
    return openai_event(payload, error_event=_error_event, usage=_usage)


def parse_all_events(frame: SSEFrame) -> list[Event]:
    """一帧拆成多个事件：带 usage 的收尾帧同时给出 finish_reason 与 usage。"""
    return openai_events(frame, "CodeBuddy", error_event=_error_event, usage=_usage)


def _usage(raw: dict[str, Any]) -> Usage:
    return usage_from_openai(
        raw, credit=True,
        cached_fallbacks=("prompt_cache_hit_tokens",
                          "cache_read_input_tokens", "cached_tokens"))


_MODEL_RATE_LIMIT_CODE = 6004       # 该模型用量超限 → 模型级软冷却
# 该模型当前饱和 → 模型级软冷却（与 6004 同类，同样只罚 (凭证, 模型)）。
# 国际版实测原文：displayMsg「Model busy. Please switch models or retry later」
# （zh「模型繁忙，请换模型或稍后重试」）、displayTips「This model is currently
# saturated」。上游明确要求「switch models」，说明同凭证其他模型可用，
# 落账号级 SOFT 会让整张凭证 60s 内全部模型一起不可用。
_MODEL_SATURATED_CODE = 14003
# 「这个号用不了这个模型」→ (账号, 模型) 负缓存。两个业务码同义：
#   11102 该后端无此模型（上游根本没部署）
#   11158 套餐不允许：`model [gpt-6-luna] is not allowed for user type
#         [personal_free_user]`（国际站免费号实测 2026-10-29 10:36 / 10:37）
#   14401 模型不存在（上游 workbuddy2api-panel 12-16 实测出图/视频场景
#         ErrModelMissing，与 11102 同义，同样落 MarkModelGone 负缓存）
# 三者对**当前凭证**的结论完全一样——重试多少次都失败，换号才有意义，且与
# 账号健康无关（不能落账号级冷却）。此前只认 11102，11158 掉进 `400 其他`
# 被归成 `invalid_request`，归因面板显示「请求无效」，读起来像客户端参数
# 写错了（与 2026-10-26 officeAce 81009 同一类误判）。
# 列表探活（client.filter_available_models）共用本集合，口径不会再漂。
MODEL_BLOCKED_CODES = frozenset({11102, 11158, 14401})
_CREDITS_EXHAUSTED_CODE = 14018     # 积分耗尽 → 冷却到次日签到
_PLAN_EXHAUSTED_CODE = 1005         # 权益/套餐耗尽
# 请求级错误（不是账号的问题）：请求体坏 / 上下文超限 / 图片无效 / 渠道风控。
# 11128「Illegal API invocation from an unapproved channel」实测是窗口型瞬时
# 拦截：同凭证同时刻换模型即可成功、同 (凭证, 模型) 秒级交替成功/失败、窗口
# 内自愈，绝不是凭证或模型的问题。归请求级 → 零动作、仅换号重试。
# （若归 INVALID，executor 会跳过该上游全部凭证、零重试直接 400）
_REQUEST_LEVEL_CODES = frozenset({11101, 11128, 11135})
# 11133「带图 / 带 tools 的请求形态被拒」：上游 2026-12-05/12-06 两个提交
# （`misakano7545/workbuddy2api-panel` b329a01、585185c）确认该码与**图片格式**
# 和 tools schema 强相关，先试 tiff→png 转码、实测后又 revert。拒收的是这次
# 请求的形态，不是凭证或模型：判 INVALID 会 `_skip_provider` 跳过整家上游并以
# 400 收尾——一次坏图请求就能把整条 CodeBuddy 判成不可用。故归请求级（零冷却、
# 仍换号），统计单独成 `image_format`（见 `_IMAGE_FORMAT_CODE`）。
_IMAGE_FORMAT_CODE = 11133
# 11129「工具 schema 不合规」：上游拒收的是**客户端带来的 JSON Schema**，
# 与凭证/模型无关。400 形态落 INVALID（跳过整家上游、对外 400、绝不冷却），
# 403 形态也必须拦在 DEAD 之前——一次 schema 错误不该把整池号硬禁用。
# 2026-11-17 `misakano7545/workbuddy2api-panel` PR #269 实测该码存在，
# 且紧凑子串 `111290` 会误判，故走 `business_codes` 的完整码比对。
_TOOL_SCHEMA_CODES = frozenset({11129})

# 403 上也是**请求级**的业务码：渠道/内容风控的另一种 HTTP 形态。
# 11128 在上游同时存在 400 与 403 两种包装（2026-11-02 抓到的正是
# `403 {"code":"11-128","msg":"request illegal"}`），而 403 在 CodeBuddy 里
# 一律判 DEAD——一次命中就把整池好号硬禁用。这里把它拦在 DEAD 之前。
_FORBIDDEN_REQUEST_CODES = frozenset({11128})
# 上下文超限（`prompt is too long: 1056943 tokens > 1048576 maximum`）：
# 处置与请求级错误一致（不罚号、仍换号），但**统计单独成类**——归进
# `invalid_request` 时归因面板显示「请求无效」，运维会去查参数写法，实际
# 动作是「精简上下文 / 换长窗口模型」（实测 2026-11-02 23:32 国际站）。
_CONTEXT_OVERFLOW_CODE = 11115
_BAD_PARAMS_PHRASE = "unmarshal chat params failed"
# 11101 混合两种语义：畸形请求体（`Unmarshal chat params failed`）与
# 「不支持的内容 part」（`Parse message failed: unsupported content type at
# index N: input_audio`）。后者由请求内容决定，同 body 换任意账号都得到同一个
# 400，必须首遇即判 INVALID（跳过整家上游、不冷却、不重试换号）；普通 11101
# 仍保持 REQUEST 轮转语义。
_UNSUPPORTED_CONTENT_CODE = 11101
_UNSUPPORTED_CONTENT_PHRASE = "unsupported content type"
# 供应商过载（`"code":11134`）：整家上游暂时吃不下请求，与**账号**无关。
# 2026-11-07 `misakano7545/workbuddy2api-panel` 实测：15 分钟内 6 个不同账号
# 同时命中，且上游同时回 `retry_after`/`retry_policy.retry_after` 引导晚点再来。
# 判账号级 SOFT 会冷却健康凭证并换号——换到别的号照样 11134（同一家上游），
# 白烧轮换预算；换号成功后粘性还会漂到新号，上游前缀缓存按账号隔离
# （实测命中率 97–99% → 0–12%）。故复用排队语义：不罚号、原号等一轮再开。
_UPSTREAM_BUSY_CODE = 11134

# 账号级风控限制（403 + `"code":11140`「request illegal」）：displayMsg 是
# `Your account has been restricted due to unusual activity` /
# 「账号存在异常行为，已被限制使用」，displayTips 引导 SUBMIT_FEEDBACK。
# 与 session 过期不同：重新登录无效，只能申诉或换号。
#
# 业务码与文案分开存：`"11140"` **不做整段正文子串匹配**——request id、时间戳、
# 用户回显内容里出现这五个数字就会把普通错误判成 RESTRICTED（2h 冷却、两次即
# 升级整渠道 24h 暂停）。正文只认三语文案（上游点名人类可读文案时给的兜底）。
_ACCOUNT_RESTRICTED_CODE = 11140
_ACCOUNT_RESTRICTED_PHRASES: tuple[str, ...] = (
    "account has been restricted",
    "账号存在异常行为",
    "帳號存在異常行為",
)


# 上游接受的图片 mime（`image_url` 的 data URL 前缀）。白名单外一律在出站前
# 拦下并回 400：11133 实测与图片格式强相关（tiff 转码方案上游试过又 revert），
# 发出去只会换来一次请求级拒绝 + 一次换号——多打一次上游、多一条失败统计。
# 拦截点由 executor 按渠道声明执行（见 `Executor._reject_unsupported_images`），
# 白名单只在这里定义一次，避免校验与分类两处漂移。
IMAGE_MIME_WHITELIST = frozenset(
    {"image/png", "image/jpeg", "image/jpg", "image/webp"})


def classify_status(status: int, body: bytes = b"") -> ErrKind:
    """HTTP 状态码 + body 业务码分类。

    判定顺序即优先级，改动前先确认没把更具体的一类遮住（6004 与 429
    的先后就是一处：6004 只冷却触发模型，落进 SOFT 会误伤整个账号）：

    * 402 / 14018 → 余额不足（冷却到次日 04:00，等签到恢复）
    * 1005 → 权益耗尽（12h 长冷却）
    * 11102/11158/14401「该号用不了这个模型」→ (账号, 模型) 负缓存（400/404 形态）
    * 11134「供应商过载」→ 排队语义：不罚号、原号等一轮再开
    * 11140「账号被风控限制」→ 账号级长冷却，**当前请求不再换号**
    * 401/403 → session 失效（硬禁用）
    * 404 → 软冷却，不累计错误数
    * 429 + 6004/14003 → 模型级限流（用量超限 / 模型饱和）；429 其他 → 账号级软限流
    * 400 + 11115 → 上下文超限（统计单独成 CONTEXT）
    * 400 + 11133 → 带图请求被拒（统计单独成 IMAGE_FORMAT，处置同请求级）
    * 400 + 11101/11128/11135 → 请求级错误：不罚号，但仍换号
    * 400 + 11153「must end with a user message」→ 请求形态错误（INVALID）
    * 400 其他 → 请求无效（模型不存在等），不冷却凭证
    * 500/502/503 且无业务码 → 上游裸 5xx（仅换号，不记账号健康）
    """
    text = body.decode("utf-8", errors="replace")
    codes = business_codes(text)
    if status == 402 or _CREDITS_EXHAUSTED_CODE in codes:
        return ErrKind.CREDIT
    if _PLAN_EXHAUSTED_CODE in codes:
        return ErrKind.PLAN
    if _UPSTREAM_BUSY_CODE in codes:
        # 供应商过载：整家上游吃不下，不是这个号的问题。复用排队语义
        # （不罚号、原号等一轮再开），理由见 `_UPSTREAM_BUSY_CODE`。
        return ErrKind.QUEUE
    if status in (400, 404) and codes & MODEL_BLOCKED_CODES:
        return ErrKind.BLOCKED
    if status in (400, 403) and codes & _TOOL_SCHEMA_CODES:
        # 请求形态错误：换号解决不了，但也不能当 DEAD 硬禁用。INVALID 的处置
        # 是「跳过整家上游 → 全部拒绝才 400」，与本类错误的作用域一致。
        return ErrKind.INVALID
    if status >= 400 and _is_account_restricted(body):
        # 必须拦在 401/403 → DEAD 之前：11140 是上游按账号/IP 拉黑，不是凭据
        # 失效——判 DEAD 会永久硬禁用并让 executor 逐个号换着撞（实测一次
        # 请求连打 3 个号全 403，新号 3 分钟后也被封）。
        return ErrKind.RESTRICTED
    if status == 403 and codes & _FORBIDDEN_REQUEST_CODES:
        # 11128 是**渠道/内容风控**（"Illegal API invocation from an unapproved
        # channel"），同池换号同样被拒，但不是凭据失效。当 DEAD 会硬禁用整池
        # 好号；2026-11-02 上游把该码改成字符串形态 `{"code":"11-128"}`，漏认
        # 就是整池阵亡——故这一条与正则放宽配套。
        return ErrKind.REQUEST
    if status in (401, 403):
        return ErrKind.DEAD
    if status == 404:
        return ErrKind.SOFT
    if status == 429:
        return (ErrKind.MODEL
                if _MODEL_RATE_LIMIT_CODE in codes or _MODEL_SATURATED_CODE in codes
                else ErrKind.SOFT)
    if status == 400:
        if _IMAGE_FORMAT_CODE in codes:
            # 带图/带 tools 的请求形态被拒：不罚号、仍换号，统计单独成类
            # （归 invalid_request 会让运维去查参数写法，实际是图片格式/工具
            # schema 的形态问题）。
            return ErrKind.IMAGE_FORMAT
        if _CONTEXT_OVERFLOW_CODE in codes:
            # 上下文超限：处置同请求级错误（不罚号、仍换号），统计单独成类
            # （见 `_CONTEXT_OVERFLOW_CODE`）。
            return ErrKind.CONTEXT
        if (_UNSUPPORTED_CONTENT_CODE in codes
                and _UNSUPPORTED_CONTENT_PHRASE in text.lower()):
            # 不支持的内容 part：同 body 换任何账号都会回同一条 400，
            # 跳过整家上游、不冷却、不重试换号。
            return ErrKind.INVALID
        if is_after_tools_refusal(body):
            # 11153「对话必须以 user 结尾」：请求形态问题（provider 已在同号
            # 抢救过空 assistant），修过仍被拒就跳过该上游以 400 收尾，不罚号。
            return ErrKind.INVALID
        if (codes & _REQUEST_LEVEL_CODES
                or _BAD_PARAMS_PHRASE in body_hint(body).lower()):
            # 发给上游的 body 有问题：换号也大概率一样，但不罚号（仍轮转试一次）
            return ErrKind.REQUEST
        # 请求无效（如模型不存在）是客户端错误，冷却凭证只会误伤健康凭证
        return ErrKind.INVALID
    if status in (500, 502, 503) and not codes:
        # 裸 5xx（响应无业务码）：上游服务端瞬时故障，只换号不记账号健康
        # （归 OTHER 会连续 3 次把健康号冷却 10m）；带业务码的 5xx 与流内
        # ErrServer 信封仍走既有分类，不在此列。
        return ErrKind.UPSTREAM_SERVER
    return ErrKind.OTHER


def _is_account_restricted(body: bytes) -> bool:
    """响应体是不是 CodeBuddy 的「账号被风控限制」（11140 / 三语文案）。

    业务码走 `business_codes`（只认 `"code": N` 键值形态）而不是整段正文子串：
    正文里任何位置出现 `11140` 都算的话，一次普通 400/5xx（body 回显用户内容
    或带 request id）就会误判 RESTRICTED → 该凭证 2h 冷却、两次即整渠道 24h
    暂停。文案匹配是上游只给人类可读文案时的兜底，同样不认裸数字。
    """
    text = body.decode("utf-8", errors="replace")
    if _ACCOUNT_RESTRICTED_CODE in business_codes(text):
        return True
    lowered = text.lower()
    return any(phrase in lowered for phrase in _ACCOUNT_RESTRICTED_PHRASES)


def classify_error_code(code: int | None, message: str = "") -> ErrKind:
    """流内错误信封的码 + 文案分类（与 HTTP 400 路径同口径）。

    11101 + `unsupported content type` 是请求内容不支持 → INVALID（首遇 400）；
    11153「must end with a user message」同判 INVALID（请求形态问题）；
    其余请求级码（11101 畸形参数 / 11128 风控 / 11135 坏图）保持 REQUEST 轮转。
    图片格式（11133）与上下文超限（11115）维持各自的独立统计类别。
    """
    if code == _UNSUPPORTED_CONTENT_CODE and _UNSUPPORTED_CONTENT_PHRASE in message.lower():
        return ErrKind.INVALID
    if is_after_tools_refusal(Event(kind=EventKind.ERROR, error_code=code,
                                     error_message=message)):
        # 11153「must end with a user message」：请求形态问题，修过仍被拒
        # 按 INVALID 跳过该上游以 400 收尾（与 HTTP 400 路径同口径）。
        return ErrKind.INVALID
    if code is None:
        return ErrKind.OTHER
    if code in MODEL_BLOCKED_CODES:
        return ErrKind.BLOCKED
    if code in _REQUEST_LEVEL_CODES:
        return ErrKind.REQUEST
    if code == _IMAGE_FORMAT_CODE:
        return ErrKind.IMAGE_FORMAT
    if code == _CONTEXT_OVERFLOW_CODE:
        return ErrKind.CONTEXT
    return ErrKind.OTHER


def _error_event(error: dict[str, Any]) -> Event:
    """流内 `{"error": {...}}` 信封 → 中立 ERROR 事件。"""
    raw_code = error.get("code")
    code = (raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool)
            else None)
    message = " ".join(
        str(error.get(key)) for key in ("message", "msg")
        if isinstance(error.get(key), str) and error.get(key)).strip()
    return Event(kind=EventKind.ERROR, error_code=code, error_message=message,
                 error_kind=classify_error_code(code, message))


def disabled_reason(body: bytes = b"", www_authenticate: str | None = None) -> str:
    """401/403 响应体 / 响应头 → 硬禁用时展示的可操作原因；识别不到返回空串。

    为什么需要它：`disabled_reason` 原先一律写 "session dead"，而 11140 的
    真实含义是「账号被上游风控限制」——管理台按 "session dead" 去重新登录
    只会白折腾，实际动作是提交申诉或换号。这里只回**受控文案**，不拼接上游
    正文（与 `relogin_required` 同口径）。

    `www_authenticate` 是网关级 401 的真实原因载体：会话被上游撤销时响应体
    只有 openresty/APISIX 的 HTML 错误页，`error_description` 里的
    "Session has been revoked, please login again" 只在响应头。识别到 revoked
    就明确告诉运维「重登也可能被再次撤销」，而不是笼统的 "session dead"。
    """
    if _is_account_restricted(body):
        return "账号被上游限制（账号异常行为），需提交申诉；重新登录无效"
    description = www_authenticate_param(
        www_authenticate if isinstance(www_authenticate, str) else None)
    if "revoked" in description.lower():
        return (
            "会话已被上游撤销（Session has been revoked），请稍后重新登录；"
            "若重登后首条消息仍失效，说明账号已被上游风控标记，反复重登无效"
        )
    return ""
