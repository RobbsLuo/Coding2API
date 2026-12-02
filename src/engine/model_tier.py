"""按请求特征分档选模型（`MODEL_TIER_RULES`）。

**为什么需要它**：一次 Claude Code 会话里，标题生成 / 摘要这类小请求与主推理
请求带的是同一个扁平模型名，于是被同等消耗池子里稀缺的免费额度。现有选号只有
「一个扁平模型名 → 一堆凭证」和 `MODEL_FALLBACK_GROUPS` 降级链，无法按场景分批。

本模块只补**解析阶段的一层分档判定**：命中档位就把该请求解析到档位指定的廉价
模型，再照常走原有选号流程（pin / 免费优先 / 在途最少 / 到期额度 / 健康度）。
未配置或未命中任何档位时返回 None，调用方保持原模型——零行为变化。

档位与判定（都是**请求自身**的特征，不读客户端可控的头，也不做启发式猜测）：

- `background:512`：`max_tokens` 存在且 ≤ 512 的请求（标题 / 摘要 / 分类）。
  `:` 后的上限**必填**——不填的话「所有请求都是小请求」，等于把主推理也摘下来。
- `think`：客户端显式要求思考（`reasoning_effort` ≠ none，或 `thinking` 块要求
  思考）。无参数。
- `long_context:64000`：估算 prompt token ≥ 64000 的请求。阈值必填。

解析**宽容**（与 `parse_fallback_groups` / `parse_model_aliases` 同风格）：坏段
跳过并记 warning，一行笔误不能让整个网关起不来，也不能丢掉别的合法档位；管理
台写入路径用 `strict=True` 把同样的坏段变成明确报错（`TierRuleError`）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from .compress import estimate_tokens

logger = logging.getLogger(__name__)

TIER_BACKGROUND = "background"
TIER_THINK = "think"
TIER_LONG_CONTEXT = "long_context"

# 档位名（配置里写小写；`-` 与 `_` 等价）
KNOWN_TIERS = (TIER_BACKGROUND, TIER_THINK, TIER_LONG_CONTEXT)

# 分档只处理这三类**已知**特征：未知档位一律判非法，而不是静默当背景档
# （静默会把所有请求路由到廉价模型，是最坏的一种误配）。


@dataclass(frozen=True, slots=True)
class TierRule:
    """一条解析后的分档规则：`档位 → 目标模型`（可带 `@渠道`）。"""

    tier: str                        # KNOWN_TIERS 之一
    model: str                       # 命中后解析到的模型（原样保留大小写 / @渠道）
    max_tokens: int | None = None    # 仅 background：max_tokens 上限（必填）
    min_prompt_tokens: int | None = None   # 仅 long_context：prompt token 下限（必填）


class TierRuleError(ValueError):
    """分段非法（管理台写入时转成 `InvalidSetting`，消息可直接回给用户）。"""


def _positive_int(text: str, tier: str, field_name: str) -> int:
    try:
        value = int(text.strip())
    except ValueError as error:
        raise TierRuleError(
            f"档位 {tier} 的 {field_name} 必须是正整数，收到 {text!r}") from error
    if value <= 0:
        raise TierRuleError(f"档位 {tier} 的 {field_name} 必须大于 0，收到 {value}")
    return value


def _parse_segment(chunk: str) -> TierRule:
    """单段 `档位[:参数]=模型` → TierRule；非法抛 TierRuleError。"""
    head, separator, model = chunk.partition("=")
    if not separator:
        raise TierRuleError(f"分档规则缺少 `=`：{chunk!r}")
    model = model.strip()
    name, colon, parameter = head.partition(":")
    tier = name.strip().lower().replace("-", "_")
    if tier not in KNOWN_TIERS:
        raise TierRuleError(
            f"未知档位 {name.strip()!r}（可用：{' / '.join(KNOWN_TIERS)}）")
    if not model:
        raise TierRuleError(f"档位 {tier} 缺少目标模型：{chunk!r}")
    if tier == TIER_BACKGROUND:
        if not colon or not parameter.strip():
            raise TierRuleError(
                "档位 background 必须写 max_tokens 上限（如 `background:512=<模型>`），"
                "否则主推理请求也会被当成小请求")
        return TierRule(tier=tier, model=model,
                        max_tokens=_positive_int(parameter, tier, "max_tokens"))
    if tier == TIER_LONG_CONTEXT:
        if not colon or not parameter.strip():
            raise TierRuleError(
                "档位 long_context 必须写 prompt token 下限"
                "（如 `long_context:64000=<模型>`）")
        return TierRule(tier=tier, model=model,
                        min_prompt_tokens=_positive_int(parameter, tier,
                                                        "min_prompt_tokens"))
    if colon and parameter.strip():
        raise TierRuleError(f"档位 think 不接受参数，收到 {parameter.strip()!r}")
    return TierRule(tier=tier, model=model)


def parse_tier_rules(raw: object, *, strict: bool = False) -> dict[str, TierRule]:
    """配置文本 → `{档位: TierRule}`；留空 = 不分档（零行为变化）。

    格式：`档位[:参数]=模型;档位[:参数]=模型`。重复档位后者覆盖前者（与
    `parse_fallback_groups` 的重复组名同口径）。

    `strict=True`（管理台写入路径）下任何坏段都抛 `TierRuleError`：配置能写进去
    就必须能生效，否则「看起来配了、实际没生效」比拒绝写入更难排查。读路径
    （每请求现读）用宽容模式，历史坏行不该让在途请求失败。
    """
    text = raw if isinstance(raw, str) else str(raw or "")
    rules: dict[str, TierRule] = {}
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            rule = _parse_segment(chunk)
        except TierRuleError as error:
            if strict:
                raise
            logger.warning("忽略分档规则段 %r：%s", chunk, error)
            continue
        rules[rule.tier] = rule
    return rules


def _content_text(content: object) -> str:
    """消息 content → 参与估算的文本（字符串 / 文本块列表；其余忽略）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                parts.append(text if isinstance(text, str) else json.dumps(
                    part, ensure_ascii=False, separators=(",", ":")))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return ""


def estimate_prompt_tokens(messages: list[dict[str, Any]]) -> float:
    """整段 prompt 的 token 估算（与上下文压缩同一套权值，见 `compress`）。"""
    return sum(estimate_tokens(_content_text(message.get("content")))
               for message in messages)


def _asks_for_thinking(raw: dict[str, Any]) -> bool:
    """客户端是否显式要求思考（Anthropic 的 `thinking` 块 / OpenAI 的档位）。"""
    effort = raw.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip() and effort.strip().lower() != "none":
        return True
    thinking = raw.get("thinking")
    if isinstance(thinking, dict):
        budget = thinking.get("budget_tokens")
        if isinstance(budget, int) and not isinstance(budget, bool) and budget > 0:
            return True
        kind = thinking.get("type")
        if isinstance(kind, str) and kind.lower() in ("enabled", "adaptive"):
            return True
    return False


def match_tier(request: Any, rules: dict[str, TierRule]) -> TierRule | None:
    """请求特征 → 命中的档位规则；无命中返回 None。

    判定顺序固定：background（最便宜、特征最确定）→ think → long_context。
    同一请求同时像「小请求」又像「思考」时，先命中者生效——背景档只在小请求上
    触发，主推理即使带思考也仍走 think / 原模型。
    """
    if not rules:
        return None
    rule = rules.get(TIER_BACKGROUND)
    if rule is not None and rule.max_tokens is not None:
        max_tokens = request.raw.get("max_tokens")
        if (isinstance(max_tokens, int) and not isinstance(max_tokens, bool)
                and 0 < max_tokens <= rule.max_tokens):
            return rule
    rule = rules.get(TIER_THINK)
    if rule is not None and _asks_for_thinking(request.raw):
        return rule
    rule = rules.get(TIER_LONG_CONTEXT)
    if (rule is not None and rule.min_prompt_tokens is not None
            and estimate_prompt_tokens(request.messages) >= rule.min_prompt_tokens):
        return rule
    return None
