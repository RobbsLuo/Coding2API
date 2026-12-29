"""渠道 ToS 风险登记（运营判断，非上游条款原文）。

目的是把「合规灰区」从散落的 `docs/` 搬到**导入凭证的必经路径**上：管理员加号
时能看到这个渠道的评级与理由，审计流水里也留一条。评级不参与调度、不阻断导入
（红线渠道根本没接，不需要运行时拦）。

**评级口径**（本项目自己的运营判断，依据见 `docs/channel-integration-recommendation-*`
与各渠道条款；不是律师意见，也不引用条款原文）：

- `green`：上游公开提供 API / 免费层，正常调用不依赖逆向客户端协议；
- `gray`：靠复用订阅制客户端的私有协议/会话，条款未明确允许第三方转发或多用户
  共享——实践中普遍存在，但存在被收紧/封号的可能；
- `red`：条款明文禁止中转或脚本直调。**当前没有接入任何 red 渠道**（Freebuff
  之类在评估阶段即被排除），保留该档位给未来的登记。

新增渠道必须同时登记；漏登记会在导入时回落 `gray` 并注明「未登记」，宁可
保守也不默认标成 green。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..engine.model_resolver import KNOWN_PROVIDERS, ProviderCatalog

__all__ = ["CHANNEL_TOS", "TosRisk", "tos_for"]

TosLevel = Literal["green", "gray", "red"]


@dataclass(frozen=True)
class TosRisk:
    level: TosLevel
    reason: str
    # 依据来源（文档路径或「运营判断」），审计/界面用来说明这行不是条款原文
    basis: str = "运营判断"

    def as_dict(self) -> dict[str, str]:
        return {"level": self.level, "reason": self.reason, "basis": self.basis}


CHANNEL_TOS: dict[str, TosRisk] = {
    "zen": TosRisk(
        "green",
        "官方公开 AI 网关（/zen/v1 是 /inference 的别名根），免费层免鉴权，"
        "另有官方 Console 按量/订阅档位可走 API Key",
        basis="docs/zen-console-scan-2026-12-01.md"),
    "opencode_go": TosRisk(
        "green",
        "官方 Go 订阅档（/inference/go），文档明列“designed for OpenCode and "
        "other coding agents”并列出 Claude Code / Codex 等已验证客户端：第三方 "
        "agent 明确允许；共享范围按个人订阅自用",
        basis="docs/oss-feature-migration-scan-2026-11-30.md / "
              "docs/zen-console-scan-2026-12-01.md"),
    "kilo": TosRisk(
        "green",
        "标准 OpenAI 兼容网关，官方 /models 带 isFree 标记",
        basis="docs/competitor-scan-2026-10-22.md"),
    "codebuddy": TosRisk(
        "gray",
        "复用个人版客户端私有协议（/v2/plugin/*）；条款未明确允许多用户共享或第三方转发",
        basis="运营判断"),
    "codebuddy_intl": TosRisk(
        "gray",
        "同国内站协议、独立账号体系；条款未明确允许多用户共享或第三方转发",
        basis="运营判断"),
    "trae": TosRisk(
        "gray",
        "复用 IDE 客户端协议与登录态；条款未明确允许脚本直调与多用户共享",
        basis="运营判断"),
    "qoder": TosRisk(
        "gray",
        "COSY 私有签名协议 + 设备指纹；条款未明确允许第三方转发",
        basis="运营判断"),
    "codearts": TosRisk(
        "gray",
        "华为云 CodeArts 订阅的 OAuth/积分接口，按账号并发受限；共享范围条款未明确",
        basis="运营判断"),
    "officeace": TosRisk(
        "gray",
        "AgentArts 控制面开通的应用凭据，按账号下发；条款未明确允许中转",
        basis="运营判断"),
    "raccoon": TosRisk(
        "gray",
        "复用网页端登录态（xhx_token 会话 JWT）调官方托管模型网关；条款未明确"
        "允许第三方转发与多用户共享，且凭据约 30 天到期需重取",
        basis="运营判断"),
    # 通用上游是用户自己在配置里填的**标准 OpenAI 端点**（官方 API / 自建
    # vLLM）：没有逆向、没有共享他人订阅，故登记 green。配置写错主机是运维
    # 问题，不是条款风险。
    "generic": TosRisk(
        "green",
        "标准 OpenAI 兼容端点，端点由部署者自行配置（官方 API 或自建网关），"
        "凭证是本部署自己持有的 API key",
        basis="运营判断"),
    "copilot": TosRisk(
        "gray",
        "复用 GitHub Copilot 个人订阅：GitHub token 换短期 Copilot token 后调"
        "官方补全网关，并伪装 VS Code 插件头；条款明确禁止转售与共享订阅席位",
        basis="PROPOSAL §8.2 / 运营判断"),
    "qwen_code": TosRisk(
        "gray",
        "Qwen Code 订阅档：设备码换 token 后直调 api.qwen.ai 兼容端点；"
        "条款禁止自动化与共享，风控按账号 + IP",
        basis="PROPOSAL §8.2 / 运营判断"),
    "minimax_code": TosRisk(
        "gray",
        "复用 MiniMax Code 桌面端 OAuth（设备码 + PKCE）调 mavis 私有通路，"
        "并伪装官方桌面端头族（`X-Mavis-*` / `MiniMaxAgent` UA）；官方 M Plan "
        "FAQ 只说「可在多个工具中同时使用、额度共享」，未明确允许第三方中转或"
        "多用户共享。每日签到积分官方限「仅限 MiniMax Code 使用」",
        basis="platform.minimaxi.com/docs/m-plan/faq / 运营判断"),
    "lingxi": TosRisk(
        "gray",
        "复用 WPS 灵犀桌面/网页登录态（wps_sid Cookie）调 agent-runtime 私有"
        "通路，并伪装桌面客户端请求头；条款未明确允许第三方转发与多用户共享，"
        "无刷新接口（cookie 约一年，失效只能重贴）",
        basis="运营判断"),
}

CHANNEL_TOS["kiro"] = TosRisk(
    "gray",
    "复用 Kiro（AWS CodeWhisperer 血统）设备码 + PKCE 调 runtime.*.kiro.dev "
    "私有 JSON 事件流；AWS 条款禁止共享 / 转售，本渠道仅接入部署方自有账号，"
    "不对外共享或分发",
    basis="运营判断 / AWS 服务条款")

_UNKNOWN = TosRisk("gray", "渠道未登记 ToS 风险（按保守档处理）", basis="未登记")


def tos_for(provider_id: str,
            catalog: ProviderCatalog | None = None) -> TosRisk:
    """渠道 → 风险登记；未知渠道回落 gray（绝不默认 green）。

    通用上游的**额外实例**（`GENERIC_CHANNELS` 里配的 `generic_xxx`）沿用
    `generic` 的登记：同一类东西（部署者自己持有 API key 的标准 OpenAI 端点），
    没有理由因为名字不同就降级成灰区。这里按「是不是**这个 app** 装配的动态
    渠道」判定，而不是前缀匹配——前缀匹配会把一个叫 `genericrisk` 的内置渠道
    也放进来；而进程级登记表会让先建的 app 认领后建 app 的渠道。

    不传 `catalog` 时只有内置渠道（纯函数式的保守默认，动态实例须显式注入）。
    """
    risk = CHANNEL_TOS.get(provider_id)
    if risk is not None:
        return risk
    dynamic = catalog.dynamic if catalog is not None else ()
    if provider_id in dynamic:
        return CHANNEL_TOS["generic"]
    return _UNKNOWN


# KNOWN_PROVIDERS 新增渠道时强制同步登记：模块导入即校验，漏登记直接起不来。
# 只校验**内置**渠道：动态通用实例沿用 `generic` 登记，不逐条进 CHANNEL_TOS。
_MISSING = sorted(set(KNOWN_PROVIDERS) - set(CHANNEL_TOS))
if _MISSING:  # pragma: no cover - 配置错误，正常代码路径不会触发
    raise RuntimeError(f"渠道缺少 ToS 风险登记: {_MISSING}")
