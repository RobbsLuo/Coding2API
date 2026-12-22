"""运行时配置覆盖层。

分层原则（这是本模块存在的理由，不是实现细节）：

- **启动期不可变项**（`APP_SECRET` / `DATA_DIR` / `HOST` / `PORT` /
  `USERS_FILE` / 上游端点白名单 …）留在 `config.Settings`，改了必须重启，
  且**不允许**从管理台改——它们决定进程如何启动（监听地址、加密密钥、
  上游白名单）。运行期变更只会让「当前进程」与「磁盘配置」静默分叉，而
  分叉后的行为无法从任一处推断。
- **运行时可覆盖项**（下方 `HOT_SETTINGS` 白名单）经 `RuntimeSettings`
  读取：DB 里有值就用 DB，否则回落 env。**env 是默认值来源，不是被替代
  的权威**；管理台改的是「覆盖意图」，可以在界面上「恢复默认」清掉。

读取语义：`RuntimeSettings` 对非热更属性透明委托给 `Settings`，对热更
属性返回 DB 覆盖值。调用方仍写 `settings.default_model`，无需感知覆盖层
——这样才不会为了热更把每个读配置的地方都改成「先问覆盖层」。

存储：`runtime_settings(key, value, updated_at)`，value 统一为文本，类型
与范围由白名单校验。表里的坏行（白名单外 / 类型非法）在读取时被忽略并记
警告日志：一行坏数据不能让整个服务起不来。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlparse

from .auth.access import normalize_blocked_ips
from .config import Settings

if TYPE_CHECKING:
    # 只为返回类型注解：运行期由 `sanitize_policy` 惰性 import（避免
    # runtime_settings ↔ provider 层的 import 环）。
    from .provider.codebuddy.sanitize import SanitizePolicy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HotSetting:
    """一条可热更配置：类型、取值范围与界面文案。"""

    key: str                            # Settings 属性名，也是 env 变量名（大写）
    kind: type                          # int | float | bool | str
    label: str
    description: str
    minimum: float | None = None        # 写入校验下限（管理台/env 写入时拦截）
    maximum: float | None = None
    task: str | None = None             # 所属后台任务 key（见 tasks/status.py）；None=网关/调度配置
    group: str | None = None            # task 为 None 时的分组 key（见 GATEWAY_GROUPS）
    # 任务卡片内的分节标题（同一任务内聚合，如运维告警的「规则阈值」）：
    # 19 项平铺一列太长；None = 不分组。只对 task 非空的项有意义。
    section: str | None = None
    # 生效下限（读时钳制）：存量覆盖值可能低于现行下限（旧版 minimum 更宽时
    # 写入），读路径直接钳到 floor 自愈——否则 UI 回显写入值、实际跑钳制值，
    # 两者静默分叉。floor ≥ minimum 恒成立。
    floor: float | None = None
    # 归属渠道 id（见 `engine/model_resolver.KNOWN_PROVIDERS`）。非 None = 该
    # 项可被「渠道作用域」覆盖：渠道页写 provider_settings 表，读取优先级
    # provider 覆盖 > 全局 runtime_settings 覆盖 > env。None = 纯全局项。
    provider: str | None = None

    @property
    def env_name(self) -> str:
        return self.key.upper()


# 无任务归属的配置项（`task is None`）在管理台里的分组：key → 「网关配置」下的
# 二级 tab 名。顺序即前端展示顺序；分组归属与标签由后端定义，前端不硬编码 key
# 列表，后端加项/改归属不用动前端。留空的分组不渲染。
GATEWAY_GROUPS: tuple[tuple[str, str], ...] = (
    ("model_routing", "模型与回退"),
    ("compress", "上下文压缩"),
    ("stream_thinking", "流式与思考"),
    ("gateway_control", "网关与计费"),
    ("affinity", "选号与会话"),
    ("privacy", "出站隐私"),
    ("chat_throttle", "聊天节流"),
    ("codearts_throttle", "CodeArts 节流"),
    ("pacer", "后台任务节流"),
    ("observability", "可观测性"),
)


# 首批可热更清单。刻意不含上游端点、端口、密钥这类启动期项（见模块 docstring）。
HOT_SETTINGS: tuple[HotSetting, ...] = (
    HotSetting("default_model", str, "默认模型",
               "请求未指定 model（或为 auto/空）时使用的模型名。",
               group="model_routing"),
    HotSetting("model_blocklist", str, "模型黑名单",
               "fnmatch glob，逗号分隔；只影响 /v1/models 与 Playground 列表，"
               "直连指定不受影响。留空表示不过滤。",
               group="model_routing"),
    HotSetting("blocked_ips", str, "全站 IP 黑名单",
               "逗号分隔的 IP/CIDR；命中即 403（拦在鉴权之前，所有路径生效）。"
               "与 API Key 的 allowed_ips 是两层独立策略：那个按 Key 配、空 = 放行；"
               "这个全站一层、空 = 不拦。用于撞库 / 扫描来源在应用层先挡，"
               "不替代反代 / 防火墙——读路径 **fail open**（解析不出来就当没配）。",
               group="gateway_control"),
    HotSetting("trae_account_identities", str, "TRAE 账号身份",
               "本账号拥有的访问身份编号（逗号分隔，`0`=免费档，`1/2/3/5/100` 为"
               "付费会员/团队/内部档）。上游按身份授权模型：白名单不含本账号身份的"
               "模型选中必回 1005，故拉取时直接过滤。默认 `0`；留空 = 不按身份过滤"
               "（上游给什么就展示什么）。开通会员后填 `0,1,2,3,5` 即可放出会员模型。",
               group="model_routing"),
    HotSetting("context_compress_enabled", bool, "上下文压缩",
               "按模型目录里的输入上限裁剪过长对话，避免撞上游硬限制"
               "（CodeBuddy 11115 prompt is too long）。目录里查不到上限的模型"
               "不受影响。", group="compress"),
    HotSetting("context_compress_reserve_tokens", int, "上下文压缩：预留输出 token",
               "压缩预算里为模型回复预留的输出 token 数。", minimum=0,
               group="compress"),
    HotSetting("context_compress_min_keep_messages", int, "上下文压缩：至少保留消息数",
               "无论多长都保留的最近消息条数（保证当前这轮对话完整）。",
               minimum=0, group="compress"),
    HotSetting("context_compress_safety_ratio", float, "上下文压缩：安全系数",
               "按模型上限的百分比计算压缩预算，给 token 估算误差留余量。",
               minimum=0.0, maximum=1.0, group="compress"),
    HotSetting("context_compress_sticky_enabled", bool, "上下文压缩：粘性裁剪",
               "开启后一次裁到预算的 60% 并记住保留窗口的起点，跨轮前缀不变，"
               "上游前缀缓存才能命中（客户端每轮重发完整历史时，不粘性就只有 "
               "system 段可复用，命中率会掉到个位数）。关闭 = 每轮按当轮预算"
               "重算，只有前缀本来就单调增长时才划算。",
               group="compress"),
    HotSetting("tool_output_compress_enabled", bool, "tool 输出压缩",
               "开启后只压缩 `role=tool` 且超过阈值（下一项）的纯文本结果："
               "去掉 ANSI 转义、折叠连续重复行、保留命中错误关键字的行。"
               "确定性压缩（同输入同输出），不破坏上游前缀缓存；"
               "默认关，关闭时载荷逐字节不变。",
               group="compress"),
    HotSetting("tool_output_compress_max_chars", int, "tool 输出压缩：字符阈值",
               "单条 tool 结果超过该字符数才压缩（≤0 视为关闭）。"
               "默认 8000（约 2K token 纯 ASCII）。",
               minimum=0, group="compress"),
    HotSetting("model_fallback_groups", str, "跨渠道 fallback 兼容组",
               "请求模型在主渠道全部不可用时，按兼容组依次回退到组内其他模型。"
               "格式 `组名=成员1,成员2;组名2=成员3`；成员可带 `@渠道` 固定回退渠道。"
               "留空 = 不启用。回退会用尽该组（×3 轮换预算）后正常 503。",
               group="model_routing"),
    HotSetting("model_aliases", str, "自定义模型别名",
               "给客户端一个稳定的对外模型名（上游改 id 时只改这里）。格式 "
               "`对外名=模型@渠道;对外名2=模型`；列表与请求解析用同一份。"
               "与真实模型 id 或自动别名撞车视为配置错误，不静默覆盖。"
               "留空 = 不启用。", group="model_routing"),
    HotSetting("model_tier_rules", str, "按请求特征分档选模型",
               "按请求自身特征把廉价小请求摘到便宜模型上，避免一次会话里的"
               "标题 / 摘要与主推理吃同一档额度。格式 `档位[:参数]=模型;…`\n"
               "`background:512=小模型`：max_tokens ≤ 512 的请求；\n"
               "`think=推理模型`：客户端显式要求思考的请求；\n"
               "`long_context:64000=长上下文模型`：prompt 估算 token 达阈值的请求。\n"
               "目标可写 `@渠道` 钉渠道；命中后照常走原选号流程。目标模型在本部署"
               "无可用凭证时回落原模型并记 warning。留空 = 不分档（行为不变）。",
               group="model_routing"),
    HotSetting("model_chat_min_intervals", str, "按模型最小间隔（秒）",
               "按 (渠道, 模型) 的事前节流：`渠道:模型=秒`，渠道可省（= 所有渠道），"
               "模型支持 glob，条目用 `;` 或 `,` 分隔（如 `codebuddy:glm-*=6`）。"
               "与「聊天节流」的渠道/凭证桶正交：上游按模型限速时，只拖慢命中的"
               "模型，不连累同号其它模型。留空 = 关闭（零开销、行为不变）。",
               group="chat_throttle"),
    HotSetting("stream_first_event_timeout_seconds", float, "流式首事件超时（秒）",
               "上游接了连接却长时间不吐第一个数据帧时，在**出帧前**换号重试"
               "（此时切换安全）。注释帧/心跳不重置计时。0 = 关闭；实测慢上下文"
               "首字可达 40–71s，内置默认必须保持关闭，用时按部署实际填（推荐 60）。",
               minimum=0.0, group="stream_thinking"),
    HotSetting("stream_usage_include", bool, "流式 usage 注入",
               "对 OpenAI 兼容渠道在出站前补 `stream_options.include_usage=true`，"
               "让上游在流式末帧稳定回 usage（缺了它多数渠道完全不上报，成本列与"
               "Key 日额度判定全为 NULL）。客户端显式传了就尊重客户端；Anthropic / "
               "Gemini 等非 OpenAI 形状的出口不注入。个别上游对未知字段报错时关掉。",
               group="gateway_control"),
    HotSetting("stream_idle_timeout_seconds", float, "流式空闲超时（秒）",
               "**已出帧**后上游长时间不再吐数据时断流并以错误帧收尾——半截输出"
               "不可回滚，换号会把两个账号的内容拼给客户端。0 = 关闭（推荐 300）。",
               minimum=0.0, group="stream_thinking"),
    HotSetting("model_idle_timeout_seconds", str, "按模型覆盖流式空闲超时",
               "JSON 对象文本，键为 `model` 或 `model|effort`，值为正数秒（≤ 3600）；"
               "`model|effort` 优先于 `model`，都未命中回落全局流式空闲超时。"
               "effort 维度取**上游实际出站档位**（渠道档位映射改写后、客户端未给时"
               "为渠道默认档），不是客户端原始值。"
               "默认空（不启用），行为与全局单值一致。",
               group="stream_thinking"),
    HotSetting("short_cooldown_wait_seconds", float, "短冷却等待上限（秒）",
               "全池都在短冷却、没有任何立即可用候选时，最短剩余冷却不超过该值"
               "则等待后续上（而非直接 503）。本轮轮换试过的号同样参与，等到的"
               "号会解禁重取一次。等待期间不占在途租约。默认 60；0 = 关闭"
               "（快速失败）。", minimum=0.0, group="affinity"),
    HotSetting("nonstream_keepalive_seconds", float, "非流式保活（秒）",
               "`stream=false` 的请求在聚合完成前不发任何字节，CDN / 反代的空闲"
               "超时会切连接。设为 N>0 时，N 秒内没完成就转 chunked，先吐空白"
               "再补 JSON 正文——空白是合法 JSON 前导（RFC 8259），解析器照常"
               "工作。0 = 关闭（本部署 nginx 3600s + frp TCP 无此问题）；"
               "只在 CDN 后面需要，推荐 15。", minimum=0.0, group="stream_thinking"),
    HotSetting("quota_expiry_window_seconds", int, "到期积分主窗口（秒）",
               "把「距到期 ≤ 该秒数」的积分加总作为选号第一排序指标；"
               "≤0 关闭整套到期排序（次窗口一并失效）。", minimum=0,
               group="affinity"),
    # 次窗口是主窗口的配对项：选号按 (主, 次) 字典序比较，只热更主窗口而
    # 次窗口留在 env，会让管理台展示与调度器用两套数字。一并对齐。
    HotSetting("quota_expiry_secondary_window_seconds", int, "到期积分次窗口（秒）",
               "主窗口打平（含都为 0）时才参与比较；主窗口 ≤0 时本项自动失效。",
               minimum=0, group="affinity"),
    HotSetting("cost_routing_enabled", bool, "成本优先选号",
               "开启后在同一健康档同分凭证之间按最近窗口内的实测单位价升序选号"
               "（便宜者优先，样本不足的排在有数据之后，credential_id 仍为兜底）；"
               "默认关闭 = 排序键与改动前逐字节一致。数据源是 usage_events 已有的"
               " cost_usd 与 token 列，不加表不加列、不做积分换算。", group="affinity"),
    HotSetting("latency_routing_enabled", bool, "延迟优先选号",
               "开启后在同一健康档同分凭证之间按最近窗口内的 p50 延迟升序选号"
               "（快者优先，样本不足的排在有样本之后，credential_id 仍为兜底）；"
               "默认关闭 = 排序键与改动前逐字节一致。数据源是 usage_events 已有的"
               " latency_ms（只算成功请求），不加表不加列。", group="affinity"),
    HotSetting("latency_window_seconds", int, "延迟聚合窗口（秒）",
               "延迟档只看该时间窗内的成功请求；≤0 = 空窗口（视为无延迟数据，"
               "排序回落到原链）。默认 1800（30 分钟）。", minimum=0,
               group="affinity"),
    HotSetting("latency_min_samples", int, "延迟样本阈值",
               "窗口内成功样本少于该值的凭证视为无数据，排在有样本的之后；"
               "默认 5。", minimum=1, group="affinity"),
    HotSetting("conversation_sticky_seconds", int, "会话粘性 TTL（秒）",
               "同一对话的多轮请求固定用同一凭证；≤0 关闭粘性。",
               group="affinity"),
    HotSetting("max_inflight_per_credential", int, "单账号在途上限",
               "同一凭证的并发请求达到该值后不再参与选号，避免把单账号打进上游"
               "限流/封号（跨渠道全局生效）。0 = 不限。租约在请求结束后释放，"
               "另有 600s TTL 兜底漏释放。在途数同时是选号的负载键：并发请求"
               "按「在途最少优先」摊到空闲号（0 = 不限时也照常计数）。",
               minimum=0, group="affinity"),
    HotSetting("growth_irreversible_actions", bool, "成长中心不可逆动作",
               "是否允许抽奖 / 连登兑换 / 开盲盒 / 消耗补登卡。关闭后仍会领取"
               "旅行礼物与任务奖励。", task="growth"),
    HotSetting("growth_interval_minutes", int, "成长中心周期（分钟）",
               "成长中心后台任务的一轮间隔；下限 5 分钟（更密只会撞上游风控）。",
               minimum=5, task="growth", floor=5),
    HotSetting("refresh_interval_minutes", int, "token 预刷新周期（分钟）",
               "后台 token 预刷新任务的一轮间隔；下限 5 分钟。短寿命渠道"
               "（CodeArts STS 2h）会把预刷新窗口封顶，此时该周期必须窄于窗口，"
               "否则窗口整轮漏过、凭证拖到到期才刷（上游 401 + 管理台标红）。",
               minimum=5, task="refresh", floor=5),
    HotSetting("quota_probe_minutes", int, "额度探测周期（分钟）",
               "后台额度探测的一轮间隔；下限 1 分钟。", minimum=1,
               task="quota_probe", floor=1),
    HotSetting("model_catalog_minutes", int, "渠道模型列表刷新周期（分钟）",
               "后台兜底刷新各渠道模型表的间隔；没有它，模型列表只在有人调 "
               "/v1/models 或 Playground 时才刷新，纯 API 用法的部署会让"
               "「模型→渠道」归属表与落盘快照一起变陈旧。下限 5 分钟。",
               minimum=5, task="model_catalog", floor=5),
    HotSetting("model_probe_minutes", int, "模型探活周期（分钟）",
               "对仍被负缓存（上游「无此模型」）与已判死的 (渠道, 模型) 发一次"
               "最小对话的间隔：探活成功立即恢复展示并解除避让，额度/限流类"
               "失败只记「不确定」不禁用。判死即从模型列表摘掉且无到期时间，"
               "复探是唯一的恢复入口。"
               "0 = 关闭（默认）：探活会真发上游请求、消耗额度，是否开启按余量"
               "决定；负缓存本身 6 小时起步，开启后建议 ≥60 分钟。",
               minimum=0, task="model_probe"),
    HotSetting("cache_ratio_interval_minutes", int, "缓存命中率校准周期（分钟）",
               "用 `credit_events` 余额差对 `usage_events` token 反推 TRAE 上游"
               "实际缓存命中率、回写「TRAE 假定缓存命中率」的一轮间隔。样本以"
               "(凭证, 天) 为单位，默认 6 小时足够。下限 60 分钟。",
               minimum=60, task="cache_ratio", floor=60),
    HotSetting("openrouter_catalog_minutes", int, "模型目录刷新周期（分钟）",
               "后台拉取 OpenRouter 公开模型列表的间隔：一次抓取代刊例价（成本"
               "估算）、明细元数据（「模型列表」页）与 Artificial Analysis 能力"
               "指数（Playground / /v1/models 的 benchmarks）三份数据。上游变动"
               "很少，默认每日一次；拉取失败只是成本与分数显示 —。下限 60 分钟。",
               minimum=60, task="openrouter_catalog", floor=60),
    HotSetting("usd_cny_rate", float, "美元兑人民币汇率",
               "成本估算里把 OpenRouter 的美元刊例价折成人民币的汇率"
               "（1 USD = 该值 CNY）；改后只影响之后写入的请求，历史成本不重算。",
               minimum=0.000001, group="gateway_control"),
    HotSetting("codebuddy_chat_min_interval", float, "CodeBuddy 聊天最小间隔（秒）",
               "同渠道同凭证顺序连发的最小请求间隔（0 关闭）；按凭证分桶、桶内"
               "允许并发，故同渠道同模型的并发请求不会被串行化。",
               minimum=0.0, group="chat_throttle"),
    HotSetting("codebuddy_intl_chat_min_interval", float,
               "CodeBuddy 国际聊天最小间隔（秒）",
               "国际站（www.codebuddy.ai）专用节流（默认 5s，0 关闭）。与国内站"
               "各自独立、不共享——共用会让两站请求排进同一条队列互相空等。",
               minimum=0.0, group="chat_throttle"),
    # 出站指纹清洗规则（issue #327）：规则表可在管理台热更新，加新指纹不必发版。
    # 两个渠道各一份（国内站 / 国际站的上游风控节奏不同），语义见
    # `provider/codebuddy/sanitize.py` 的三态合并表。
    HotSetting("codebuddy_sanitize_policy", str, "CodeBuddy 指纹清洗规则",
               "JSON 对象：`{\"enabled\": true|false|null, \"rules\": [...]}`。"
               "`enabled` 缺省/null = 跟随 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`；"
               "`rules` 每条 `{\"from\": 原文, \"to\": 改写值}`，`to` 为 `\"\"` 表示"
               "剥离、`null` 表示停用同名内置规则（仅限内置）；"
               "`{\"from\": 短语, \"action\": \"strip_paragraph\", \"match\": 同现短语,"
               " \"strong\": true}` 表示整段摘除。内置规则始终生效，此处只做覆盖/追加。",
               group="privacy", provider="codebuddy"),
    HotSetting("codebuddy_intl_sanitize_policy", str, "CodeBuddy 国际指纹清洗规则",
               "同上，仅作用于国际站（www.codebuddy.ai）的出站请求；两站规则互不"
               "影响——国际站风控节奏通常落后国内站，规则需要分别灰度。",
               group="privacy", provider="codebuddy_intl"),
    HotSetting("zen_chat_min_interval", float, "Zen 聊天最小间隔（秒）",
               "zen 匿名免费层专用节流（0 关闭，默认）。与 CodeBuddy/TRAE 各自"
               "独立、不共享——共享会让 zen 请求排在 CB/TRAE 之后空等最小间隔。",
               minimum=0.0, group="chat_throttle"),
    HotSetting("kilo_chat_min_interval", float, "Kilo 聊天最小间隔（秒）",
               "Kilo 匿名免费层专用节流（0 关闭，默认）。与 zen / CodeBuddy / TRAE"
               "各自独立，不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("opencode_go_chat_min_interval", float, "OpenCode Go 聊天最小间隔（秒）",
               "OpenCode Go 订阅渠道专用节流（0 关闭，默认）。与 zen 各自独立，"
               "不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("minimax_code_chat_min_interval", float,
               "MiniMax Code 聊天最小间隔（秒）",
               "MiniMax Code 订阅渠道专用节流（0 关闭，默认）。签到积分按日发放，"
               "与其余渠道各自独立、不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("raccoon_chat_min_interval", float, "小浣熊聊天最小间隔（秒）",
               "小浣熊真实账号渠道专用节流（0 关闭，默认）。与其余渠道各自独立，"
               "不共享。", minimum=0.0, group="chat_throttle", provider="raccoon"),
    HotSetting("lingxi_chat_min_interval", float, "灵犀聊天最小间隔（秒）",
               "灵犀真实账号渠道专用节流（0 关闭，默认）。上游按 run 计费，"
               "run 缓存与单飞已避免重复计费；与其余渠道各自独立，不共享。",
               minimum=0.0, group="chat_throttle"),
    HotSetting("copilot_chat_min_interval", float, "Copilot 聊天最小间隔（秒）",
               "Copilot 真实订阅渠道专用节流（0 关闭，默认）。与其余渠道各自独立，"
               "不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("qwen_code_chat_min_interval", float, "Qwen Code 聊天最小间隔（秒）",
               "Qwen Code 免费 OAuth 档专用节流（0 关闭，默认）。风控按账号 + IP，"
               "与其余渠道各自独立，不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("raccoon_max_concurrency", int, "小浣熊每账号并发上限",
               "上游按请求频率限流（实测 5 并发放行、第 6 个 429 "
               "user_model_rate_limited）。默认 2 留余量；0 关闭上限。",
               minimum=0, group="codearts_throttle", provider="raccoon"),
    HotSetting("qoder_chat_min_interval", float, "Qoder 聊天最小间隔（秒）",
               "Qoder 真实账号渠道专用节流（默认 5s，0 关闭）。与其余渠道各自"
               "独立，不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("codearts_chat_min_interval", float, "CodeArts 聊天最小间隔（秒）",
               "CodeArts 真实账号渠道专用节流（默认 5s，0 关闭）。与其余渠道各自"
               "独立，不共享。", minimum=0.0, group="codearts_throttle"),
    HotSetting("officeace_chat_min_interval", float,
               "OfficeAce 聊天最小间隔（秒）",
               "OfficeAce 真实账号渠道专用节流（默认 0 关闭）。上游没有 CodeArts "
               "那种硬并发限，被限流时走伪 200 的模型级短冷却；与其余渠道各自"
               "独立，不共享。", minimum=0.0, group="chat_throttle"),
    HotSetting("generic_chat_min_interval", float,
               "通用上游聊天最小间隔（秒）",
               "标准 OpenAI 兼容端点专用节流（默认 0 关闭）。只用于压低自建网关 / "
               "官方 API 的 RPM；限流本身由上游 429 表达。可热更。",
               minimum=0.0, group="chat_throttle"),
    HotSetting("codearts_max_concurrency", int, "CodeArts 每账号并发上限",
               "CodeArts 上游硬限每账号并发会话数 3，超限请求直接 400 "
               "TM.00001041（实测 77% 失败率主因）。默认 3 对齐上游；0 关闭上限"
               "（回到「有在途即放行」，会再次击穿）。", minimum=0,
               group="codearts_throttle"),
    HotSetting("codearts_request_window_seconds", float, "CodeArts 账号节流窗口（秒）",
               "与「每账号并发上限」组合成滑动窗口：最近这么多秒内最多启动 N 次。"
               "上游口径是「每账号每约 60s 最多 3 个会话」（会话在流结束后仍滞留"
               "数十秒），纯在途上限挡不住突发，故默认 60s；0 关闭窗口口径。",
               minimum=0.0, group="codearts_throttle"),
    HotSetting("pacer_min_seconds", float, "后台任务节流下限（秒）",
               "后台任务相邻上游请求的最小间隔；0 关闭节流。", minimum=0.0,
               group="pacer"),
    HotSetting("pacer_max_seconds", float, "后台任务节流上限（秒）",
               "后台任务相邻上游请求的最大间隔，必须不小于下限。", minimum=0.0,
               group="pacer"),
    HotSetting("activity_report_enabled", bool, "活跃上报",
               "是否为 CodeBuddy（含国际）账号补发对话事件以续连连登天数。官方"
               "条款禁止脚本篡改活动数据，开启前请自行评估账号风险。", task="activity"),
    # 与开关配对：开着但时点不对等于没开，只热更开关会让用户以为改坏了。
    HotSetting("activity_report_hour", int, "活跃上报时点（0-23）",
               "本地（北京）时间整点窗口；该小时内每 10 分钟检查一次，每号每天"
               "最多补发一条。", minimum=0, maximum=23, task="activity"),
    HotSetting("checkin_times", str, "签到时点",
               "本地时间 HH:MM，逗号分隔（如 `09:37,21:10`）。命中时点才跑一轮"
               "签到；留空 = 全天每 10 分钟检查一次（旧行为）。上游签到幂等，"
               "多设几个时点只是多几次重试机会。", task="checkin"),
    HotSetting("checkin_jitter_minutes", int, "签到抖动（分钟）",
               "在时点**之前**提前一个 0..N 分钟的随机偏移执行，避免多部署"
               "同一分钟齐打上游。按「日期 + 时点」去重，抖动不会让同一时点"
               "跑两次。0 = 不抖。", minimum=0, maximum=1440, task="checkin"),
    HotSetting("checkin_skip_providers", str, "跳过签到的渠道",
               "逗号分隔的渠道名（如 `raccoon`）。上游长期停发每日积分时用它"
               "止损：只跳过这些渠道的签到，聊天与其它渠道不受影响。留空 = 全签。",
               task="checkin"),
    HotSetting("raccoon_auto_login", bool, "小浣熊按需登录",
               "当日没拿到每日积分时，用凭证里的 `phone` / `password` 登录一次换"
               "新会话（上游只在登录时补发当天 300；`refresh` 换不出新会话）。"
               "每天每凭证最多一次；密码被拒会把凭证标成「需重新登录」并停手。"
               "开启等于把账号密码纳入 APP_SECRET 的信任面，按需再开。",
               task="checkin", provider="raccoon"),
    HotSetting("log_persist_lines", int, "日志落库行数",
               "日志环形表（`log_events`）保留的最近行数：重启后仍可回看，也支持按 "
               "`request_id` 回溯一次请求。0 = 不落库（只保留内存环）。调小后旧行"
               "在下一次写入时被裁掉。", minimum=0, group="observability"),
    HotSetting("log_buffer_lines", int, "日志页保留行数",
               "「任务与配置」→ 日志页的进程内环形缓冲行数（只收本进程日志，"
               "不读文件）。0 = 关闭该页（端点返回 404）。日志行发出前经脱敏"
               "白名单过滤，含 token / secret / authorization / cookie 的行整行丢弃。",
               minimum=0, group="observability"),
    # 运维告警：全部归到「运维告警」任务卡片下——改阈值时人就在看
    # 这个任务最近报了什么。webhook 留空 = 只留站内记录、不外推。
    HotSetting("alert_enabled", bool, "运维告警开关",
               "是否启用后台告警评估。关闭后不落站内记录也不推送 webhook。",
               task="alert", section="基础与迟滞"),
    HotSetting("alert_webhook_url", str, "告警 Webhook 地址",
               "命中告警时 POST JSON 的地址，多个用逗号分隔；留空 = 只在管理台"
               "留站内记录、不外推。", task="alert", section="基础与迟滞"),
    HotSetting("alert_feishu_webhook_url", str, "飞书机器人 Webhook",
               "飞书群自定义机器人的入站地址；留空 = 不推飞书。消息按飞书"
               "文本卡片格式发送（msg_type=text）。",
               task="alert", section="基础与迟滞"),
    HotSetting("alert_slack_webhook_url", str, "Slack Incoming Webhook",
               "Slack 入站 Webhook 地址；留空 = 不推 Slack。消息体为 {text}。",
               task="alert", section="基础与迟滞"),
    HotSetting("alert_interval_minutes", int, "运维告警周期（分钟）",
               "后台评估十类规则的一轮间隔；下限 1 分钟。", minimum=1,
               task="alert", section="基础与迟滞", floor=1),
    HotSetting("alert_silence_minutes", int, "告警静默窗（分钟）",
               "同一条告警（规则 + 对象）一整个告警周期只落库/推送一次（确认恢复前"
               "不再补提醒行）；该值是额外下限，0 显式关闭抑制、每轮都报（调试用）。",
               minimum=0, task="alert",
               section="基础与迟滞"),
    HotSetting("alert_for_ticks", int, "告警进入迟滞（连续命中轮数）",
               "同一条告警连续命中这么多轮才真正告警（滤掉单轮毛刺）；"
               "1 = 不迟滞、首轮即报。", minimum=1, task="alert", section="基础与迟滞", floor=1),
    HotSetting("alert_clear_ticks", int, "告警恢复迟滞（连续未命中轮数）",
               "告警中的条目连续这么多轮不再命中才确认恢复（写 resolved_at "
               "并外推恢复通知），避免单轮抖动误撤。", minimum=1,
               task="alert", section="基础与迟滞", floor=1),
    HotSetting("alert_pool_ready_min", int, "池耗尽阈值（可用数）",
               "凭证池可用数少于该值时告警（服务活着但用不了）；0 关闭该规则。",
               minimum=0, task="alert", section="规则阈值"),
    HotSetting("alert_task_failures", int, "任务连续失败阈值",
               "某后台任务连续失败达到该次数时告警（成功一轮清零）；0 关闭该规则。",
               minimum=0, task="alert", section="规则阈值"),
    HotSetting("alert_token_expiry_hours", int, "token 到期预警窗口（小时）",
               "凭证 token 剩余时间少于该小时数时告警；0 关闭该规则。",
               minimum=0, task="alert", section="规则阈值"),
    HotSetting("alert_error_rate_threshold", float, "上游错误率阈值",
               "统计窗内失败占比达到该值时告警；0 关闭该规则。", minimum=0.0,
               maximum=1.0, task="alert", section="规则阈值"),
    HotSetting("alert_error_rate_min_requests", int, "错误率最小样本数",
               "统计窗内请求数少于该值时不判错误率（样本太小无意义）。",
               minimum=1, task="alert", section="规则阈值"),
    HotSetting("alert_error_rate_window_minutes", int, "错误率统计窗（分钟）",
               "计算上游错误率的时间窗；0 表示只看当前瞬间（无样本，不触发）。",
               minimum=0, task="alert", section="规则阈值"),
    HotSetting("alert_key_burst_tokens", int, "单 Key 用量暴涨阈值（token）",
               "统计窗内某把 API Key 的 token 总量达到该值即告警（Key 泄露/"
               "多人共用的信号）；0 关闭该规则。", minimum=0, task="alert",
               section="单 Key 与时段"),
    HotSetting("alert_key_burst_window_minutes", int, "单 Key 用量统计窗（分钟）",
               "按 Key 聚合 token 的时间窗；0 关闭该规则。", minimum=0, task="alert",
               section="单 Key 与时段"),
    HotSetting("alert_off_hours_start", int, "非工作时段起点（时）",
               "与「终点」一起定义工作时间 `[start, end)`（本地时区，可跨零点，"
               "如 9 → 19）。起点与终点相等 = 关闭该规则。", minimum=0,
               maximum=23, task="alert", section="单 Key 与时段"),
    HotSetting("alert_off_hours_end", int, "非工作时段终点（时）",
               "工作时间区间的右端（不含）。与起点相等 = 关闭该规则。",
               minimum=0, maximum=23, task="alert", section="单 Key 与时段"),
    HotSetting("alert_off_hours_min_requests", int, "非工作时段请求数阈值",
               "非工作时段内请求数达到该值才告警（避免个别重试误报）；0 关闭。",
               minimum=0, task="alert", section="单 Key 与时段"),
    HotSetting("alert_budget_cny", float, "月度成本预算（元）",
               "按本地自然月累计可定价成本，达到分层阈值时告警；0 关闭该规则。"
               "只统计匹配到价表与汇率的明细，未定价模型不计入。", minimum=0.0,
               task="alert", section="月度预算"),
    HotSetting("alert_budget_levels", str, "预算分层（%）",
               "逗号分隔的百分比档位，默认 50,80,95,100；只报当前达到的最高档，"
               "100% 为 critical。留空 = 不分层（规则不生效）。", task="alert", section="月度预算"),
    HotSetting("alert_channel_dead_min_requests", int, "渠道零成功最小样本数",
               "统计窗内某渠道请求数达到该值且**一次都没成功**才告警；"
               "0 = 关闭该规则。用于抓「渠道整体挂了」——积分耗尽整批 401 这类"
               "故障会被错误率阈值稀释。", minimum=0,
               task="alert", section="渠道与签到"),
    HotSetting("alert_channel_dead_window_minutes", int, "渠道零成功统计窗（分钟）",
               "判定「渠道死亡」的回看窗口。渠道故障通常是小时级，比错误率窗长。",
               minimum=1, task="alert", section="渠道与签到", floor=1),
    HotSetting("alert_checkin_fail_min_streak", int, "签到连续失败轮数阈值",
               "同一凭证最近连续这么多轮签到都失败才告警（中间成功一次即清零）；"
               "0 = 关闭该规则。补「任务跑成功但上游业务返回失败」的盲区。",
               minimum=0, task="alert", section="渠道与签到"),
    HotSetting("alert_checkin_fail_window_hours", int, "签到失败回看窗（小时）",
               "只统计该窗口内的签到记录，避免长期失败凭证在保留期边缘反复进出。",
               minimum=1, task="alert", section="渠道与签到", floor=1),
    # SQLite 备份：改周期时人就在看这个任务最近备份了什么。
    HotSetting("backup_interval_minutes", int, "备份周期（分钟）",
               "后台把主库一致性快照（VACUUM INTO）写进 DATA_DIR/backups/ 的"
               "一轮间隔；默认每日一次。库不大，更密只是白占磁盘。下限 60 分钟。",
               minimum=60, task="backup", floor=60),
    HotSetting("backup_keep", int, "备份保留份数",
               "只保留最近这么多份备份，更旧的按时间删除；0 表示不清理（只备份）。",
               minimum=0, task="backup"),
    # 明细保留期：8 类数据共用同一个值，所以文案必须写清作用范围。
    HotSetting("retention_days", int, "明细与流水保留期（天）",
               "用量明细、审计、签到、积分流水、告警、成长记录、日志、内容冻结"
               "共用这一个保留期；小时汇总永久保留。改小只影响之后的清理，"
               "已被删的明细找不回来——要缩短先备份。",
               minimum=1, task="retention", floor=1),
    # 上游状态页聚合：改周期时人就在看这个任务最近抓到了什么。
    HotSetting("upstream_status_enabled", bool, "上游状态页抓取",
               "是否抓取各模型 / 网关提供方的官方状态接口并在「上游状态」页展示。"
               "关闭后页面保留上一次快照并标注已关闭。", task="upstream_status"),
    HotSetting("upstream_status_minutes", int, "上游状态页周期（分钟）",
               "并发抓取全部状态源的一轮间隔；官方状态页本身是分钟级更新，抓得"
               "更密只是白打别人的接口。下限 1 分钟。", minimum=1,
               task="upstream_status", floor=1),
    HotSetting("prefix_debug_enabled", bool, "前缀缓存诊断",
               "每次请求往日志写一行载荷指纹：消息数、system/tools 摘要、与同凭证"
               "同模型上一条请求的最长公共前缀消息序号、分叉处消息摘要（全部是"
               "sha256 前 16 位，不含正文）。用来定位命中率异常时前缀在哪条消息"
               "分叉、压缩是否每轮都在裁剪。默认关。",
               group="observability"),
    HotSetting("gateway_paused", bool, "网关暂停（kill switch）",
               "开启后所有 API Key 鉴权的 `/v1` 端点（chat / messages / responses /"
               " models / usage / balance）立即返 503（`type=service_paused`），"
               "管理台与登录照常可用——异常消耗或上游事故时一键止血。暂停原因"
               "写进日志与审计，不回显给调用方。默认关。",
               group="gateway_control"),
    HotSetting("gateway_pause_reason", str, "暂停原因",
               "配合「网关暂停」使用：写清为什么停（事故编号 / 上游状态页链接），"
               "只进服务端日志与审计。留空按「未填原因」记录。",
               group="gateway_control"),
    HotSetting("trae_assumed_cache_ratio", float, "TRAE 假定缓存命中率",
               "上游自 2026-10 起不再上报缓存命中（`cache_read_input_tokens` 恒 0、"
               "`prompt_cache_pool_record` 恒 null），但计费仍按缓存折扣。未上报时"
               "用该比例推算有效命中，供积分 / 成本估算（报表仍记 NULL）。默认 0.95"
               " 来自生产 `credit_events` 余额差实测；「缓存命中率校准」任务会用新"
               "数据自动回写此值。只在未上报缓存时生效。",
               minimum=0.0, maximum=1.0, group="gateway_control"),
    HotSetting("dump_request_bodies", bool, "请求体诊断落盘",
               "把每次 `/v1/chat/completions` 的**原始请求体**（含完整对话内容）"
               "写到 `DATA_DIR/dumps/`，目录 0700、文件 0600、保留 200 个且不超过 "
               "24 小时。只用于排查客户端差异，**排查完立刻关**：这是本服务唯一"
               "把用户对话落盘的开关。改动会进审计。默认关。",
               group="observability"),
    HotSetting("response_cache_enabled", bool, "精确响应缓存",
               "同一 API Key + 同模型 + 同请求体（忽略 `stream` 开关）在首帧前"
               "直接返回上次的响应，不再打上游。只做**精确匹配**（不做语义/"
               "跨 Key 共享）：带工具调用、流内错误、已出首帧的响应都不缓存"
               "也不命中。命中记 `cache_hit`，token/credit/成本列留空——上游"
               "未被调用即零额度消耗、零扣费。**默认关**：开启后同一 prompt 的"
               "重复调用不再消耗额度，但用户会把缓存当新回答（多轮对话若原样"
               "重发同一 messages 也会命中）。",
               group="gateway_control"),
    HotSetting("response_cache_ttl_seconds", int, "响应缓存 TTL（秒）",
               "缓存条目存活时长；到期即视为未命中并删除。0 = 等价于关闭缓存。",
               minimum=0, maximum=7 * 24 * 3600, group="gateway_control"),
    HotSetting("response_cache_max_entries", int, "响应缓存容量（条）",
               "进程内最多保留的缓存条目数（LRU 淘汰最久未用的）。0 = 不缓存。",
               minimum=0, maximum=100000, group="gateway_control"),
    HotSetting("privacy_placeholder_roundtrip", bool, "占位符往返还原",
               "配合出站隐私脱敏规则使用：开启后命中片段替换为 `{{KIND_xxxx}}` "
               "占位符再发上游，响应 content / reasoning / tool_calls.arguments "
               "（含流式跨 chunk）按请求级映射表还原原值。映射表每请求独立、上限 "
               "8192 条，超限回落单向脱敏文案。默认关；规则为空时不生效。",
               group="privacy"),
    HotSetting("privacy_rules", str, "出站隐私脱敏规则",
               "逗号/空格分隔：`url_credentials` / `email` / `cn_mobile` / "
               "`private_ip`。只改**出站副本**（messages 正文与 tools 描述），"
               "不改 request.raw、不做还原；`tool_calls` 参数与 JSON schema 不动。"
               "留空 = 关闭（默认，逐字节不变）。开启后上游与客户端看到的是占位符。",
               group="privacy"),
    HotSetting("metrics_enabled", bool, "Prometheus 指标出口",
               "是否暴露 `GET /metrics`（Prometheus text 格式：请求/token/凭证池/"
               "失败计数）。**不鉴权**，与 /healthz 同口径；指标已禁用高基数标签"
               "（不含凭证 ID / 用户名）。关闭后端点返回 404。",
               group="observability"),
    HotSetting("request_log_enabled", bool, "请求级结构化日志",
               "每个业务请求（`/api/*`、`/v1/*`、`/authorize`）写一行 logfmt："
               "`event=request request_id=… method=… route=… status=… duration_ms=…`。"
               "路由用模板（`/api/credentials/{credential_id}`）而不是实际 ID；"
               "**不写 query string、请求体、用户名**。5xx 记 WARNING、其余记 INFO。"
               "关闭后只剩 uvicorn 的裸 access log。",
               group="observability"),
    HotSetting("expose_upstream_headers", bool, "上游尝试响应头",
               "在响应上写 `X-Upstream-Attempts` / `X-Upstream-Degraded`，让调用方"
               "看到本次请求换过几个号、是否走了 fallback 组。**默认关**：这两个头"
               "会泄露账号池规模、成本与路由指纹；关闭时中间件还会主动剥离同名响应"
               "头，防上游/中间盒回传伪造值。只建议自建、可信客户端时打开。",
               group="observability"),
    HotSetting("access_freeze_threshold", int, "内容拒绝冻结阈值",
               "同一 (发起者, 渠道) 累计内容拒绝次数达到该值后，该发起者请求该渠道"
               "在 preflight 直接 403 `provider_access_frozen`。**默认 0 = 只记录"
               "不冻结**：一次内容拒绝可能是误判，第一次就冻结会很吵，且冻结需人工"
               "解冻。达到阈值后只拦该发起者，不影响同渠道的其他凭证/用户。",
               minimum=0, group="gateway_control"),
    # reasoning 控制：只给机制、不给策略（不内置默认矩阵——未核实就是编造）
    HotSetting("force_disable_thinking", bool, "剥离思考内容",
               "开启后出站响应不再包含模型的思考内容（chat 的 reasoning_content / "
               "Anthropic 的 thinking 块 / Responses 的 reasoning item 一并过滤）。"
               "**只过滤响应、不改写请求体**：上游仍照常思考，只是不交给客户端。",
               group="stream_thinking"),
    HotSetting("reasoning_effort_map", str, "档位映射（出站）",
               "把客户端显式给的 `reasoning_effort` 改写成渠道期望的档位。格式 "
               "`渠道=from:to,from:to;*=from:to`（渠道取 KNOWN_PROVIDERS，`*` 兜底）；"
               "目标写 `none` 表示删除该键、走渠道默认。留空 = 原样透传。只改写"
               "客户端显式值，渠道自身补的默认档不受影响。",
               group="stream_thinking"),
    HotSetting("anthropic_thinking_efforts", str, "Anthropic thinking→档位",
               "把 Anthropic 入站的 `thinking.budget_tokens` 翻成上游 "
               "`reasoning_effort`。格式 `预算:档位,预算:档位,disabled:档位`："
               "`disabled` 匹配 `thinking.type==\"disabled\"`，其余取「阈值 ≤ "
               "budget_tokens 中最大的那一档」，低于最小阈值则不映射。留空 = "
               "完全不映射（`thinking` 照旧忽略）。Anthropic 未给档位对应表，"
               "阈值由使用者自行决定。",
               group="stream_thinking"),
)

HOT_BY_KEY: dict[str, HotSetting] = {item.key: item for item in HOT_SETTINGS}

# 渠道作用域可覆盖项：provider id → {key: HotSetting}。由 HOT_SETTINGS 的
# `provider` 字段派生，避免另维护一份易漂移的清单。只有出现在这里的渠道才会
# 在管理台「渠道配置」页出现（小浣熊 3 项 + 两个 CodeBuddy 站的指纹清洗规则）。
PROVIDER_SCOPED_KEYS: dict[str, dict[str, HotSetting]] = {}
for _spec in HOT_SETTINGS:
    if _spec.provider is not None:
        PROVIDER_SCOPED_KEYS.setdefault(_spec.provider, {})[_spec.key] = _spec

# 指纹清洗策略的渠道 → 配置 key。runtime_settings 是这些 key 的唯一真源
# （provider/codebuddy/sanitize.py 只消费，不反向 import 配置层）。
SANITIZE_POLICY_KEYS: dict[str, str] = {
    "codebuddy": "codebuddy_sanitize_policy",
    "codebuddy_intl": "codebuddy_intl_sanitize_policy",
}


class InvalidSetting(ValueError):
    """配置值非法（未知 key / 类型错误 / 越界 / 组合非法）。"""


def parse_value(key: str, raw: str) -> Any:
    """文本 → 有类型的值；非法时抛 InvalidSetting（消息可直接回给用户）。"""
    spec = HOT_BY_KEY.get(key)
    if spec is None:
        raise InvalidSetting(f"unknown setting {key!r}")
    return _coerce(spec, raw)


# 字符串类热更项的字符上限（L7）：模型名/黑名单/webhook 地址都是短文本。
# 取 64 KiB：远超任何合法配置，只拦粘贴事故级别的畸形写入。
MAX_STRING_SETTING_LENGTH = 64 * 1024


def _coerce(spec: HotSetting, raw: Any) -> Any:
    """按白名单类型解析并做范围校验（bool 必须先于 int 判断）。"""
    # JSON 类配置项（指纹清洗规则表）允许直接提交结构化对象：管理台/脚本提交
    # dict 时不必自己序列化，与提交 JSON 文本等价。其余 str 项仍走 str() 强转
    # （保持既有语义，如数字被强转成文本）。
    if spec.key in SANITIZE_POLICY_KEYS.values() and isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    text = raw if isinstance(raw, str) else str(raw)
    try:
        if spec.kind is bool:
            value: Any = _parse_bool(text)
        elif spec.kind is int:
            value = int(text)
        elif spec.kind is float:
            value = float(text)
        else:
            value = text
    except (TypeError, ValueError) as error:
        raise InvalidSetting(
            f"{spec.key} 期望 {spec.kind.__name__}，收到 {raw!r}") from error
    # NaN 与任何数比较都为 False，会同时绕过下面的 minimum / maximum；±inf 对
    # 未设 maximum 的 float 项（各 *_chat_min_interval、pacer_min/max_seconds、
    # codearts_request_window_seconds）也直接通过。非有限值一律拒——例如
    # pacer_min_seconds=inf 会让 Pacer 持锁永久挂起、后台任务全卡死，
    # *_chat_min_interval=nan 会静默关闭节流（见 tasks/pacer.py）。
    if spec.kind is float and not math.isfinite(value):
        raise InvalidSetting(f"{spec.key} 必须是有限数值，收到 {raw!r}")
    if spec.kind is str and not value.strip() and spec.key == "default_model":
        raise InvalidSetting("default_model 不能为空")
    # 字符串类热更项设长度上限（L7）：模型名/黑名单/地址都是短文本，无上限时
    # 一个粘贴事故就能把 MB 级文本写进 DB 并每请求读取。非字符串输入经 str()
    # 强转（如 dict → "{'a': 1}"），上限同时也拦住这类畸形写入。
    if spec.kind is str and len(value) > MAX_STRING_SETTING_LENGTH:
        raise InvalidSetting(
            f"{spec.key} 不能超过 {MAX_STRING_SETTING_LENGTH} 字符")
    # 全站 IP 黑名单是鉴权前生效的拦截规则：写入期必须逐条解析（否则
    # `1.2.3.999` 这种脏条目照原样入库，读路径 fail open 静默丢弃，黑名单
    # 看起来配了实际没生效）。规范化后落库：单地址补 `/32`、去重、保序。
    if spec.key == "blocked_ips":
        try:
            value = normalize_blocked_ips(text)
        except ValueError as error:
            raise InvalidSetting(str(error)) from error
    if spec.minimum is not None and value < spec.minimum:
        raise InvalidSetting(f"{spec.key} 不能小于 {spec.minimum}")
    if spec.maximum is not None and value > spec.maximum:
        raise InvalidSetting(f"{spec.key} 不能大于 {spec.maximum}")
    if spec.key in ("alert_webhook_url", "alert_feishu_webhook_url",
                    "alert_slack_webhook_url"):
        _validate_webhook_urls(value)
    # 分档规则必须写入即可生效：读路径宽容，写入路径严格（坏段 / 未知档位 /
    # 缺阈值的 background 一律拒）。否则「看起来配了、实际静默没生效」比拒绝
    # 写入更难排查。
    if spec.key == "model_tier_rules":
        _validate_tier_rules(value)
    if spec.key == "model_idle_timeout_seconds":
        from .engine.idle_timeout import format_model_idle_timeouts, parse_model_idle_timeouts

        try:
            value = format_model_idle_timeouts(parse_model_idle_timeouts(value, strict=True))
        except ValueError as error:
            raise InvalidSetting(str(error)) from error
    # 指纹清洗策略同样「写入即校验」：规则表逐条跑在每请求正文上，写坏一条
    # 就等于给所有 CodeBuddy 请求加了一次无效改写，必须拒在落库前。
    if spec.key in SANITIZE_POLICY_KEYS.values():
        from .provider.codebuddy.sanitize import format_policy, parse_policy

        try:
            value = format_policy(parse_policy(value))
        except ValueError as error:
            raise InvalidSetting(f"{spec.key} 非法：{error}") from error
    return value


def _validate_tier_rules(raw: str) -> None:
    """严格解析分档规则；非法转成 `InvalidSetting`（消息可直接回给用户）。"""
    from .engine.model_tier import TierRuleError, parse_tier_rules

    try:
        parse_tier_rules(raw, strict=True)
    except TierRuleError as error:
        raise InvalidSetting(f"model_tier_rules 非法：{error}") from error


# 告警 webhook 只允许 http/https：地址由 admin 配置（受信边界），但仍不能是
# `file:` / `javascript:` 等 scheme——它会被后台任务直接 httpx POST。
WEBHOOK_SCHEMES = ("http", "https")
MAX_WEBHOOK_ENTRIES = 16


def _validate_webhook_urls(raw: str) -> None:
    entries = [item.strip() for item in raw.split(",") if item.strip()]
    if len(entries) > MAX_WEBHOOK_ENTRIES:
        raise InvalidSetting(
            f"alert_webhook_url 最多 {MAX_WEBHOOK_ENTRIES} 个地址")
    for entry in entries:
        parsed = urlparse(entry)
        scheme = parsed.scheme.lower()
        if scheme not in WEBHOOK_SCHEMES:
            raise InvalidSetting(
                f"alert_webhook_url 只支持 http/https，收到 {entry!r}")
        # SSRF 防护：地址由 admin 配置（受信边界），但热更成一个内网/回环/
        # 链路本地（云元数据 169.254.169.254）地址后，后台任务会带 JSON
        # POST 打内网。解析不出主机名或落在私网/保留段一律拒绝。
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise InvalidSetting(f"alert_webhook_url 缺少主机名: {entry!r}")
        if _is_blocked_webhook_host(host):
            raise InvalidSetting(
                f"alert_webhook_url 不允许指向内网/回环/保留地址: {entry!r}")


def _is_blocked_webhook_host(host: str) -> bool:
    """主机名是否指向内网/回环/链路本地/保留地址（SSRF 黑名单）。"""
    if host in ("localhost",) or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False                    # 域名：写入期解析不了，交给投递前复核
    return (address.is_private or address.is_loopback
            or address.is_link_local or address.is_reserved
            or address.is_multicast or address.is_unspecified
            # `is_private` 不覆盖 CGNAT 共享地址段 100.64.0.0/10（RFC 6598）：
            # `ipaddress` 只对 10/8、172.16/12、192.168/16 等回 True。该段在
            # 部分云厂商内是可达的内网地址（实测 100.100.100.200 能通），
            # 不补这条就是 SSRF 绕过的现成口子。
            or address in _CGNAT_SHARED
            # 非 global 的地址一律拦：覆盖 198.18.0.0/15（基准测试段）、
            # 203.0.113.0/24（文档段）等「保留但 is_private=False」的段。
            or not address.is_global)


#: RFC 6598 运营商级 NAT 共享地址段。单独列出是因为 `ipaddress` 的
#: `is_private` / `is_global` 对它的判定随 Python 版本有过变化，写死更稳。
_CGNAT_SHARED = ipaddress.ip_network("100.64.0.0/10")


def blocked_webhook_host(url: str) -> bool:
    """webhook URL 在**投递前**是否指向内网/保留地址（含 DNS 解析）。

    写入期 `_is_blocked_webhook_host` 只能判字面量 IP（域名当时解析不了）。
    这里补上解析：`getaddrinfo` 的每个结果都必须过 IP 黑名单，堵住「域名指向
    127.0.0.1 / 169.254.169.254（云元数据）/ 内网 DNS 名」的 SSRF。解析失败
    按阻断处理——宁可漏报一条告警，也不把池子健康详情 POST 进内网。
    """
    host = (urlparse(url).hostname or "").strip().lower()
    if not host or _is_blocked_webhook_host(host):
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    # IPv6 链路本地地址会带 `%en0` 作用域后缀，先剥掉再判
    return any(_is_blocked_webhook_host(info[4][0].split("%", 1)[0])
               for info in infos)


def _parse_bool(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise InvalidSetting(f"布尔值应为 true/false，收到 {text!r}")


def _is_reset(raw: Any) -> bool:
    """null / 空串 = 「恢复默认」（删除覆盖行），不是「设为空值」。"""
    if raw is None:
        return True
    return isinstance(raw, str) and not raw.strip()


def format_value(value: Any) -> str:
    """有类型的值 → 存储文本（与 parse_value 互逆）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def validate_group(values: dict[str, Any], current: Callable[[str], Any] | None = None) -> None:
    """跨字段校验：单字段各自合法、组合起来仍可能非法。

    目前只有节流上下限一处（min ≤ max），但校验必须发生在**写入前**——
    持久化一个下限大于上限的组合会让下一个读它的请求抛异常，而那时已无从
    追溯是谁写坏的。

    `current` 用于补全「本次没提交、但已在生效」的对端值：只改下限时也要
    与现存上限比较，否则单字段提交就能绕过校验。调用方（`set_many`）传入
    的是「这次提交落地之后」的对端值，因此对端被恢复默认时比较的是 env
    默认值，而不是马上要被删掉的旧覆盖值。
    """
    parsed: dict[str, Any] = {}
    for key, raw in values.items():
        spec = HOT_BY_KEY.get(key)
        if spec is None:
            raise InvalidSetting(f"unknown setting {key!r}")
        if _is_reset(raw):
            continue                      # 恢复默认：值由 current 给出
        parsed[key] = _coerce(spec, raw)
    pairs = (("pacer_min_seconds", "pacer_max_seconds"),)
    for low_key, high_key in pairs:
        if low_key not in parsed and high_key not in parsed:
            continue
        low = parsed.get(low_key, current(low_key) if current else None)
        high = parsed.get(high_key, current(high_key) if current else None)
        if low is None or high is None:
            continue
        if low > high:
            raise InvalidSetting(f"{low_key} 不能大于 {high_key}")


class SettingsStore(Protocol):
    """只依赖读写四个动作，避免从本模块反向 import 仓储层（会成环）。"""

    def load(self) -> dict[str, str]: ...
    def set(self, key: str, value: str, now: int | None = None) -> None: ...
    def delete(self, key: str) -> None: ...


class ProviderSettingsStore(Protocol):
    """渠道作用域覆盖的存取（provider_settings 表），同样只依赖三个动作。"""

    def load_provider(self) -> dict[str, dict[str, str]]: ...
    def set_provider(self, provider: str, key: str, value: str,
                     now: int | None = None) -> None: ...
    def delete_provider(self, provider: str, key: str) -> None: ...


class RuntimeSettings:
    """`Settings` 的热更覆盖层：热更键读覆盖值，其余透明委托。

    覆盖值在内存里缓一份，写入后由本类负责刷新；读取路径不走数据库，
    否则每次选号/建请求都要查一次库，热更省下的重启根本不值得这个开销。
    """

    def __init__(self, base: Settings, store: SettingsStore,
                 provider_store: ProviderSettingsStore | None = None) -> None:
        self._base = base
        self._store = store
        self._provider_store = provider_store
        self._overrides: dict[str, str] = {}
        # 渠道作用域覆盖：(provider, key) → 文本。provider_store 为 None 时恒空，
        # 兼容所有「只有全局覆盖」的现有调用方。
        self._provider_overrides: dict[tuple[str, str], str] = {}
        # 覆盖表解析缓存：键是 MODEL_IDLE_TIMEOUT_SECONDS 的原始文本、值是
        # 解析结果。文本变了就重解析（热更立即生效），没变则零开销复用。
        self._idle_overrides_raw: str | None = None
        self._idle_overrides_cache: dict[str, float] = {}
        self.reload()
        # env 提供的 webhook 地址同样要过校验：否则 .env 里的
        # `ALERT_WEBHOOK_URL=file:///etc/passwd`（或内网地址）会绕过
        # `_coerce`/`_validate_webhook_urls`，只靠 httpx 运行时失败兜底。
        _validate_webhook_urls(str(getattr(base, "alert_webhook_url", "") or ""))

    # ------------------------------------------------------------- 覆盖层

    def reload(self) -> None:
        """从 DB 重读覆盖值；非法/未知行跳过并记日志（不让坏行拖垮服务）。"""
        loaded: dict[str, str] = {}
        for key, raw in self._store.load().items():
            try:
                parse_value(key, raw)
            except InvalidSetting as error:
                logger.warning("忽略非法的运行时配置 %s=%r: %s", key, raw, error)
                continue
            loaded[key] = raw
        self._overrides = loaded
        self._provider_overrides = self._load_provider_overrides()

    def _load_provider_overrides(self) -> dict[tuple[str, str], str]:
        """读取渠道作用域覆盖；provider_store 缺失 / 空白名单 / 坏行一律跳过。"""
        if self._provider_store is None:
            return {}
        loaded: dict[tuple[str, str], str] = {}
        for provider, rows in self._provider_store.load_provider().items():
            scoped = PROVIDER_SCOPED_KEYS.get(provider, {})
            for key, raw in rows.items():
                if key not in scoped:
                    logger.warning("忽略非法的渠道配置 %s/%s=%r: 未知 key",
                                   provider, key, raw)
                    continue
                try:
                    parse_value(key, raw)
                except InvalidSetting as error:
                    logger.warning("忽略非法的渠道配置 %s/%s=%r: %s",
                                   provider, key, raw, error)
                    continue
                loaded[(provider, key)] = raw
        return loaded

    def get(self, key: str) -> Any:
        """生效值：DB 覆盖 > env 默认；低于生效下限的存量值钳到 floor。"""
        raw = self._overrides.get(key)
        value = parse_value(key, raw) if raw is not None else getattr(self._base, key)
        spec = HOT_BY_KEY.get(key)
        if spec is not None and spec.floor is not None and value < spec.floor:
            return spec.floor
        return value

    def is_overridden(self, key: str) -> bool:
        return key in self._overrides

    def env_value(self, key: str) -> Any:
        """env/默认值（不论是否被覆盖），供界面展示「默认是什么」。"""
        return getattr(self._base, key)

    def current(self, key: str) -> Any:
        """当前生效值，供跨字段校验补全「本次没提交」的对端。"""
        return self.get(key)

    def set_many(self, values: dict[str, Any], now: int | None = None) -> None:
        """批量写入（先整组校验再落库）。

        整组校验的意义：一条条写、写到一半失败，库里就留下「一半新一半旧」
        的组合，而校验恰好看的是组合。先把这一批全部校验过，再逐条写。

        组合校验按「这一批写完之后的样子」做：同批里被重置的对端，比较的
        是它回落到的 env 默认值，而不是马上要被删掉的旧覆盖值。
        """
        wanted = list(values.items())
        prospective = dict(self._overrides)
        for key, raw in wanted:
            if HOT_BY_KEY.get(key) is None:
                raise InvalidSetting(f"unknown setting {key!r}")
            if _is_reset(raw):
                prospective.pop(key, None)
            else:
                prospective[key] = format_value(_coerce(HOT_BY_KEY[key], raw))

        def effective_after(key: str):
            if key in prospective:
                return parse_value(key, prospective[key])
            return getattr(self._base, key)

        validate_group(values, current=effective_after)
        for key, raw in wanted:
            self.set(key, raw, now)

    def set(self, key: str, raw: Any, now: int | None = None) -> None:
        """写入覆盖值（已校验）；null / 空文本表示「恢复默认」= 删除该行。"""
        if HOT_BY_KEY.get(key) is None:
            raise InvalidSetting(f"unknown setting {key!r}")
        if _is_reset(raw):
            self.reset(key)
            return
        text = format_value(_coerce(HOT_BY_KEY[key], raw))
        self._store.set(key, text, now)
        self.reload()

    def reset(self, key: str, now: int | None = None) -> None:
        if HOT_BY_KEY.get(key) is None:
            raise InvalidSetting(f"unknown setting {key!r}")
        self._store.delete(key)
        self.reload()

    def snapshot(self) -> list[dict[str, Any]]:
        """管理台列表：每条含生效值、默认值、来源与文案。"""
        return [
            {
                "key": spec.key,
                "env_name": spec.env_name,
                "label": spec.label,
                "description": spec.description,
                "kind": spec.kind.__name__,
                "value": self.get(spec.key),
                "default": self.env_value(spec.key),
                "overridden": self.is_overridden(spec.key),
                # 所属后台任务（管理台据此把配置归到任务卡片下）；None = 网关/调度项
                "task": spec.task,
                # task 为 None 时的分组 key（见 GATEWAY_GROUPS）；前端据此分组展示
                "group": spec.group,
                # 任务卡片内的分节标题；None = 不分组
                "section": spec.section,
            }
            for spec in HOT_SETTINGS
        ]

    # -------------------------------------------------- 渠道作用域覆盖

    @staticmethod
    def _require_scoped(provider: str, key: str) -> HotSetting:
        """校验 key 属于该渠道作用域，返回 spec；否则抛 InvalidSetting。"""
        spec = PROVIDER_SCOPED_KEYS.get(provider, {}).get(key)
        if spec is None:
            raise InvalidSetting(
                f"渠道 {provider!r} 不存在可配置项 {key!r}")
        return spec

    def get_scoped(self, key: str, provider: str) -> Any:
        """渠道作用域生效值：provider 覆盖 > 全局覆盖 > env；低于 floor 钳到 floor。"""
        spec = self._require_scoped(provider, key)
        raw = self._provider_overrides.get((provider, key))
        value = parse_value(key, raw) if raw is not None else self.get(key)
        if spec.floor is not None and value < spec.floor:
            return spec.floor
        return value

    def set_scoped(self, provider: str, key: str, raw: Any,
                   now: int | None = None) -> None:
        """写入渠道覆盖；null / 空文本 = 删除该渠道覆盖（回落全局 → env）。"""
        spec = self._require_scoped(provider, key)
        if self._provider_store is None:
            raise InvalidSetting("当前部署未启用渠道作用域配置")
        if _is_reset(raw):
            self._provider_store.delete_provider(provider, key)
            self.reload()
            return
        text = format_value(_coerce(spec, raw))
        self._provider_store.set_provider(provider, key, text, now)
        self.reload()

    def snapshot_provider(self, provider: str) -> list[dict[str, Any]]:
        """渠道页列表：作用域生效值 + 全局生效值 + 两层是否覆盖。"""
        return [
            {
                "key": spec.key,
                "env_name": spec.env_name,
                "label": spec.label,
                "description": spec.description,
                "kind": spec.kind.__name__,
                "value": self.get_scoped(spec.key, provider),
                "default": self.env_value(spec.key),
                "global_value": self.get(spec.key),
                "global_overridden": self.is_overridden(spec.key),
                "scoped_overridden": (provider, spec.key) in self._provider_overrides,
                "minimum": spec.minimum,
                "maximum": spec.maximum,
            }
            for spec in PROVIDER_SCOPED_KEYS.get(provider, {}).values()
        ]

    def sanitize_policy(self, provider: str) -> SanitizePolicy:
        """该渠道生效的指纹清洗策略（渠道覆盖 > 全局覆盖 > env）。

        DB 里的坏行不会在这里抛异常：`reload` 已经跳过它们，`parse_policy`
        再兜一层（写入期与读路径同一份校验，手改库也只丢那一条配置）。
        """
        from .provider.codebuddy.sanitize import parse_policy

        key = SANITIZE_POLICY_KEYS.get(provider)
        if key is None:
            raise InvalidSetting(f"渠道 {provider!r} 不支持指纹清洗策略")
        try:
            return parse_policy(self.get_scoped(key, provider))
        except ValueError as error:
            logger.warning("忽略非法的渠道配置 %s/%s: %s", provider, key, error)
            return parse_policy(None)

    def sanitize_rule_rows(self, provider: str) -> list[dict[str, Any]]:
        """管理台「指纹清洗」区块的逐行数据：生效规则 + 来源标注。

        只对支持清洗策略的渠道返回非空；`origin` 取值见
        `sanitize.describe_rules`（`builtin` / `overridden` / `custom` /
        `disabled`），前端据此标「内置 / 自定义 / 已停用」。
        """
        from .provider.codebuddy.sanitize import describe_rules

        if provider not in SANITIZE_POLICY_KEYS:
            return []
        policy = self.sanitize_policy(provider)
        return [item.to_dict() for item in describe_rules(policy.rules)]

    # ------------------------------------------------------ 热更属性入口

    @property
    def default_model(self) -> str:
        return str(self.get("default_model"))

    @property
    def model_blocklist(self) -> str:
        return str(self.get("model_blocklist"))

    @property
    def blocked_ips(self) -> str:
        return str(self.get("blocked_ips"))

    @property
    def trae_account_identities(self) -> str:
        return str(self.get("trae_account_identities"))

    @property
    def trae_assumed_cache_ratio(self) -> float:
        return float(self.get("trae_assumed_cache_ratio"))

    @property
    def trae_identities(self):
        """TRAE 身份集合：与 `Settings.trae_identities` 同口径，但基于生效值重算。

        不能委托 `Settings` 的 `cached_property`（那会把 env 值永久缓存，管理台
        改完身份，模型列表仍按旧身份过滤）。
        """
        from .config import parse_identity_set

        return parse_identity_set(self.trae_account_identities)

    @property
    def model_fallback_groups(self) -> str:
        return str(self.get("model_fallback_groups"))

    @property
    def model_aliases(self) -> str:
        return str(self.get("model_aliases"))

    @property
    def model_tier_rules(self) -> str:
        return str(self.get("model_tier_rules"))

    @property
    def model_chat_min_intervals(self) -> str:
        return str(self.get("model_chat_min_intervals"))

    @property
    def stream_first_event_timeout_seconds(self) -> float:
        return float(self.get("stream_first_event_timeout_seconds"))

    @property
    def stream_usage_include(self) -> bool:
        return bool(self.get("stream_usage_include"))

    @property
    def stream_idle_timeout_seconds(self) -> float:
        return float(self.get("stream_idle_timeout_seconds"))

    @property
    def model_idle_timeout_seconds(self) -> str:
        return str(self.get("model_idle_timeout_seconds"))

    @property
    def model_idle_timeout_overrides(self) -> dict[str, float]:
        """按模型覆盖表（宽容解析，脏项已忽略并记 warning）。

        结果按原始 JSON 文本缓存：同一份文本只解析一次；热更改文本后下一次
        读取立刻重解析（不按时间 TTL，不做请求中途的额外刷新）。
        """
        raw = self._overrides.get("model_idle_timeout_seconds")
        if raw is None:
            raw = str(getattr(self._base, "model_idle_timeout_seconds", "") or "")
        if raw != self._idle_overrides_raw:
            from .engine.idle_timeout import parse_model_idle_timeouts

            self._idle_overrides_cache = parse_model_idle_timeouts(raw)
            self._idle_overrides_raw = raw
        return self._idle_overrides_cache

    @property
    def short_cooldown_wait_seconds(self) -> float:
        return float(self.get("short_cooldown_wait_seconds"))

    @property
    def nonstream_keepalive_seconds(self) -> float:
        return float(self.get("nonstream_keepalive_seconds"))

    @property
    def blocklist_patterns(self) -> tuple[str, ...]:
        """与 `Settings.blocklist_patterns` 同口径，但基于生效值重算。

        不能直接委托给 Settings 的同名 `cached_property`：那会把 env 值永久
        缓存，覆盖层改了黑名单，模型列表仍是旧规则。
        """
        return tuple(p.strip() for p in self.model_blocklist.split(",") if p.strip())

    @property
    def quota_expiry_window_seconds(self) -> int:
        return int(self.get("quota_expiry_window_seconds"))

    @property
    def quota_expiry_secondary_window_seconds(self) -> int:
        return int(self.get("quota_expiry_secondary_window_seconds"))

    @property
    def cost_routing_enabled(self) -> bool:
        return bool(self.get("cost_routing_enabled"))

    @property
    def latency_routing_enabled(self) -> bool:
        return bool(self.get("latency_routing_enabled"))

    @property
    def latency_window_seconds(self) -> int:
        return int(self.get("latency_window_seconds"))

    @property
    def latency_min_samples(self) -> int:
        return int(self.get("latency_min_samples"))

    @property
    def context_compress_enabled(self) -> bool:
        return bool(self.get("context_compress_enabled"))

    @property
    def prefix_debug_enabled(self) -> bool:
        return bool(self.get("prefix_debug_enabled"))

    @property
    def dump_request_bodies(self) -> bool:
        return bool(self.get("dump_request_bodies"))

    @property
    def gateway_paused(self) -> bool:
        return bool(self.get("gateway_paused"))

    @property
    def gateway_pause_reason(self) -> str:
        return str(self.get("gateway_pause_reason") or "")

    @property
    def context_compress_reserve_tokens(self) -> int:
        return int(self.get("context_compress_reserve_tokens"))

    @property
    def context_compress_min_keep_messages(self) -> int:
        return int(self.get("context_compress_min_keep_messages"))

    @property
    def context_compress_safety_ratio(self) -> float:
        return float(self.get("context_compress_safety_ratio"))

    @property
    def context_compress_sticky_enabled(self) -> bool:
        return bool(self.get("context_compress_sticky_enabled"))

    @property
    def tool_output_compress_enabled(self) -> bool:
        return bool(self.get("tool_output_compress_enabled"))

    @property
    def tool_output_compress_max_chars(self) -> int:
        return int(self.get("tool_output_compress_max_chars"))

    @property
    def conversation_sticky_seconds(self) -> int:
        return int(self.get("conversation_sticky_seconds"))

    @property
    def max_inflight_per_credential(self) -> int:
        return int(self.get("max_inflight_per_credential"))

    @property
    def growth_irreversible_actions(self) -> bool:
        return bool(self.get("growth_irreversible_actions"))

    @property
    def growth_interval_minutes(self) -> int:
        return int(self.get("growth_interval_minutes"))

    @property
    def refresh_interval_minutes(self) -> int:
        return int(self.get("refresh_interval_minutes"))

    @property
    def quota_probe_minutes(self) -> int:
        return int(self.get("quota_probe_minutes"))

    @property
    def model_catalog_minutes(self) -> int:
        return int(self.get("model_catalog_minutes"))

    @property
    def model_probe_minutes(self) -> int:
        return int(self.get("model_probe_minutes"))

    @property
    def cache_ratio_interval_minutes(self) -> int:
        return int(self.get("cache_ratio_interval_minutes"))

    @property
    def openrouter_catalog_minutes(self) -> int:
        return int(self.get("openrouter_catalog_minutes"))

    @property
    def usd_cny_rate(self) -> float:
        return float(self.get("usd_cny_rate"))

    @property
    def codebuddy_chat_min_interval(self) -> float:
        return float(self.get("codebuddy_chat_min_interval"))

    @property
    def codebuddy_intl_chat_min_interval(self) -> float:
        return float(self.get("codebuddy_intl_chat_min_interval"))

    @property
    def codebuddy_sanitize_enabled(self) -> bool:
        """全局默认开关（渠道策略 `enabled` 未表态时用它）。

        `CODEBUDDY_SANITIZE_CHANNEL_MARKERS` 不是热更项（`Settings` 字段，
        env 注入），这里只做属性委托；热更入口是渠道策略里的 `enabled`。
        """
        return bool(self._base.codebuddy_sanitize_channel_markers)

    @property
    def codebuddy_sanitize_policy(self) -> str:
        return str(self.get("codebuddy_sanitize_policy"))

    @property
    def codebuddy_intl_sanitize_policy(self) -> str:
        return str(self.get("codebuddy_intl_sanitize_policy"))

    @property
    def zen_chat_min_interval(self) -> float:
        return float(self.get("zen_chat_min_interval"))

    @property
    def kilo_chat_min_interval(self) -> float:
        return float(self.get("kilo_chat_min_interval"))

    @property
    def opencode_go_chat_min_interval(self) -> float:
        return float(self.get("opencode_go_chat_min_interval"))

    @property
    def raccoon_chat_min_interval(self) -> float:
        return float(self.get_scoped("raccoon_chat_min_interval", "raccoon"))

    @property
    def lingxi_chat_min_interval(self) -> float:
        return float(self.get("lingxi_chat_min_interval"))

    @property
    def copilot_chat_min_interval(self) -> float:
        return float(self.get("copilot_chat_min_interval"))

    @property
    def qwen_code_chat_min_interval(self) -> float:
        return float(self.get("qwen_code_chat_min_interval"))

    @property
    def minimax_code_chat_min_interval(self) -> float:
        return float(self.get("minimax_code_chat_min_interval"))

    @property
    def raccoon_max_concurrency(self) -> int:
        return int(self.get_scoped("raccoon_max_concurrency", "raccoon"))

    @property
    def qoder_chat_min_interval(self) -> float:
        return float(self.get("qoder_chat_min_interval"))

    @property
    def officeace_chat_min_interval(self) -> float:
        return float(self.get("officeace_chat_min_interval"))

    @property
    def generic_chat_min_interval(self) -> float:
        return float(self.get("generic_chat_min_interval"))

    @property
    def codearts_chat_min_interval(self) -> float:
        return float(self.get("codearts_chat_min_interval"))

    @property
    def codearts_max_concurrency(self) -> int:
        return int(self.get("codearts_max_concurrency"))

    @property
    def codearts_request_window_seconds(self) -> float:
        return float(self.get("codearts_request_window_seconds"))

    @property
    def pacer_min_seconds(self) -> float:
        return float(self.get("pacer_min_seconds"))

    @property
    def pacer_max_seconds(self) -> float:
        return float(self.get("pacer_max_seconds"))

    @property
    def activity_report_enabled(self) -> bool:
        return bool(self.get("activity_report_enabled"))

    @property
    def activity_report_hour(self) -> int:
        return int(self.get("activity_report_hour"))

    @property
    def checkin_times(self) -> str:
        return str(self.get("checkin_times"))

    @property
    def checkin_jitter_minutes(self) -> int:
        return int(self.get("checkin_jitter_minutes"))

    @property
    def checkin_skip_providers(self) -> str:
        return str(self.get("checkin_skip_providers"))

    @property
    def raccoon_auto_login(self) -> bool:
        return bool(self.get_scoped("raccoon_auto_login", "raccoon"))

    @property
    def log_buffer_lines(self) -> int:
        return int(self.get("log_buffer_lines"))

    @property
    def log_persist_lines(self) -> int:
        return int(self.get("log_persist_lines"))

    # ---------------------------------------------------------- 运维告警

    @property
    def alert_enabled(self) -> bool:
        return bool(self.get("alert_enabled"))

    @property
    def alert_webhook_url(self) -> str:
        return str(self.get("alert_webhook_url"))

    @property
    def alert_feishu_webhook_url(self) -> str:
        return str(self.get("alert_feishu_webhook_url"))

    @property
    def alert_slack_webhook_url(self) -> str:
        return str(self.get("alert_slack_webhook_url"))

    @property
    def alert_interval_minutes(self) -> int:
        return int(self.get("alert_interval_minutes"))

    @property
    def alert_silence_minutes(self) -> int:
        return int(self.get("alert_silence_minutes"))

    @property
    def alert_for_ticks(self) -> int:
        return int(self.get("alert_for_ticks"))

    @property
    def alert_clear_ticks(self) -> int:
        return int(self.get("alert_clear_ticks"))

    @property
    def alert_pool_ready_min(self) -> int:
        return int(self.get("alert_pool_ready_min"))

    @property
    def alert_task_failures(self) -> int:
        return int(self.get("alert_task_failures"))

    @property
    def alert_token_expiry_hours(self) -> int:
        return int(self.get("alert_token_expiry_hours"))

    @property
    def alert_error_rate_threshold(self) -> float:
        return float(self.get("alert_error_rate_threshold"))

    @property
    def alert_error_rate_min_requests(self) -> int:
        return int(self.get("alert_error_rate_min_requests"))

    @property
    def alert_error_rate_window_minutes(self) -> int:
        return int(self.get("alert_error_rate_window_minutes"))

    @property
    def alert_key_burst_tokens(self) -> int:
        return int(self.get("alert_key_burst_tokens"))

    @property
    def alert_key_burst_window_minutes(self) -> int:
        return int(self.get("alert_key_burst_window_minutes"))

    @property
    def alert_off_hours_start(self) -> int:
        return int(self.get("alert_off_hours_start"))

    @property
    def alert_off_hours_end(self) -> int:
        return int(self.get("alert_off_hours_end"))

    @property
    def alert_off_hours_min_requests(self) -> int:
        return int(self.get("alert_off_hours_min_requests"))

    @property
    def alert_budget_cny(self) -> float:
        return float(self.get("alert_budget_cny"))

    @property
    def alert_budget_levels(self) -> str:
        return str(self.get("alert_budget_levels"))

    @property
    def alert_channel_dead_min_requests(self) -> int:
        return int(self.get("alert_channel_dead_min_requests"))

    @property
    def alert_channel_dead_window_minutes(self) -> int:
        return int(self.get("alert_channel_dead_window_minutes"))

    @property
    def alert_checkin_fail_min_streak(self) -> int:
        return int(self.get("alert_checkin_fail_min_streak"))

    @property
    def alert_checkin_fail_window_hours(self) -> int:
        return int(self.get("alert_checkin_fail_window_hours"))

    # ---------------------------------------------------------- SQLite 备份

    @property
    def backup_interval_minutes(self) -> int:
        return int(self.get("backup_interval_minutes"))

    @property
    def backup_keep(self) -> int:
        return int(self.get("backup_keep"))

    # ------------------------------------------------------ 明细与流水保留期

    @property
    def retention_days(self) -> int:
        return int(self.get("retention_days"))

    # ------------------------------------------------------ 上游状态页聚合

    @property
    def upstream_status_enabled(self) -> bool:
        return bool(self.get("upstream_status_enabled"))

    @property
    def upstream_status_minutes(self) -> int:
        return int(self.get("upstream_status_minutes"))

    @property
    def metrics_enabled(self) -> bool:
        return bool(self.get("metrics_enabled"))

    @property
    def response_cache_enabled(self) -> bool:
        return bool(self.get("response_cache_enabled"))

    @property
    def response_cache_ttl_seconds(self) -> int:
        return int(self.get("response_cache_ttl_seconds"))

    @property
    def response_cache_max_entries(self) -> int:
        return int(self.get("response_cache_max_entries"))

    @property
    def privacy_rules(self) -> str:
        return str(self.get("privacy_rules"))

    @property
    def privacy_placeholder_roundtrip(self) -> bool:
        return bool(self.get("privacy_placeholder_roundtrip"))

    @property
    def request_log_enabled(self) -> bool:
        return bool(self.get("request_log_enabled"))

    @property
    def expose_upstream_headers(self) -> bool:
        return bool(self.get("expose_upstream_headers"))

    @property
    def access_freeze_threshold(self) -> int:
        return int(self.get("access_freeze_threshold"))

    # ------------------------------------------------------ reasoning 控制

    @property
    def force_disable_thinking(self) -> bool:
        return bool(self.get("force_disable_thinking"))

    @property
    def reasoning_effort_map(self) -> str:
        return str(self.get("reasoning_effort_map"))

    @property
    def anthropic_thinking_efforts(self) -> str:
        return str(self.get("anthropic_thinking_efforts"))

    # ---------------------------------------------------------- 透明委托

    def __getattr__(self, name: str) -> Any:
        """非热更属性（app_secret / is_admin / db_path …）全部回落 Settings。

        只处理「正常查找失败」的属性，热更属性有显式 property，优先命中；
        下划线开头的内部名直接抛 AttributeError，避免 reload 期间被
        copy/pickle 之类触发无限递归。
        """
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._base, name)


def load_runtime_settings(base: Settings, store: SettingsStore,
                          provider_store: ProviderSettingsStore | None = None) -> RuntimeSettings:
    """构造并加载覆盖层（进程内单例，挂在 app.state / Services 上）。"""
    return RuntimeSettings(base, store, provider_store)


def now_seconds() -> int:
    return int(time.time())
