"""CodeBuddy 出站指纹清洗规则：结构化规则表 + 渠道策略解析 / 合并。

为什么单独成模块：规则以前是 `client.py` 里的模块常量，加一条新指纹必须发版
（issue #327）。这里把规则整理成结构化表，并给出一条**可在管理台热更新**的
自定义覆盖路径：

- `BUILTIN_RULES` 是内置默认表（代码常量，随版本发布）；
- 自定义规则存 `provider_settings` 的渠道作用域项 `codebuddy_sanitize_policy` /
  `codebuddy_intl_sanitize_policy`（JSON 文本），读取优先级
  **渠道覆盖 > 全局 runtime_settings 覆盖 > env**；
- `effective_rules(custom)` 把两者合并成「本次出站生效的规则表」。

三态语义（与 #327 的主张一致，逐条而非整体替换）：

| 自定义条目 | 语义 |
|---|---|
| `to` 为字符串 | 覆盖同名内置规则，或追加一条新规则 |
| `to` 为 `""` | 剥离：把指纹原文替换成空串（直接删掉） |
| `to` 为 `null` | 停用同名内置规则（从生效表移除，原句透传） |

DSH 工具指导段的「整段摘除」不藏在代码里：用 `action="strip_paragraph"` 显式
建模，`from` / `match` 是必须同现的短语对，`strong=True` 的条目同时充当闸门
（文本里至少命中一条强特征才动手，避免误伤普通系统提示词）。

刻意**不**支持管理员写正则：每请求执行任意正则既有 ReDoS 面，也让 100% 分支
覆盖失去意义。DeepSeek Harness 身份声明的大小写 / 连字符变体仍由内置
`IDENTITY_PATTERN` 处理（大小写不敏感，无法用字面量规则等价表达）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

#: 指纹命中后的占位符（内置规则的默认 `to`）。
STANDIN = "[external-client-identity]"

#: 上游内容风控（11128）已确认的指纹串：出现在 system/assistant 正文
#: （含行中）即整单拒绝。清单来自 2026-09 对真实上游的确定性复现实验。
_CHANNEL_MARKER_SOURCES: tuple[str, ...] = (
    "You are Claude Code, Anthropic's official CLI for Claude.",
    "x-anthropic-billing-header",
    "Main branch (you will usually use this for PRs):",
    # `@路径` 指纹族（2026-10-31 `mmqz/cpa-multi-plugins` 真机复现）：
    # 这两句各自单独出站不会触发，只有**同时**出现在同一个 system/assistant
    # 字段块里才被 11128 拒绝。本仓是逐串独立替换，天然把配对拆散，故单串
    # 入表即可；`9Ashwin/flow-one` e8aa939 用「同现」判据做 A/B 也证实了这点。
    "Tokens prefixed with @ are paths the user explicitly referenced",
    "Relative paths resolve from the workspace root",
)

#: 国内站 11128 还会按「指令文本指纹」识别第三方 agent 框架（2026-12-15/16
#: DeepSeek Harness / DSH 真机复现）：系统提示里的 DSH 文件工具指导段会被整单拒。
#: 强特征用于判定「整段是 DSH 部署指令」；空行分段后把命中强/弱特征的指导段
#: 整段摘掉，保留 persona 与其余段落，避免误伤普通系统提示词。上游按原文措辞
#: （不区分大小写）匹配，这里按 (anchor, extra) 短语对判断。
_DSH_TOOL_STRONG_MARKERS: tuple[tuple[str, str], ...] = (
    ("tokens prefixed with", "are paths the user explicitly referenced"),
    ("non-zero exits are reported as", "[exit code: n]"),
    ("use the read tool", "not shell commands like cat"),
    ("prefer apply_patch over separate edit calls", ""),
    ("use the glob tool", "not shell find"),
    ("use the grep tool", "not shell grep"),
)
_DSH_TOOL_WEAK_MARKERS: tuple[tuple[str, str], ...] = (
    ("read an existing file before overwriting it with write", ""),
    ("read a file before editing it unless you just created", ""),
)

#: DSH 身份声明：大小写 / 连字符变体都会触发（DeepSeek Harness、deepseek-harness）。
#: 内置专属：字面量规则表达不了大小写不敏感与可变分隔符。
IDENTITY_PATTERN = re.compile(r"deepseek[-\s]+harness", re.IGNORECASE)

#: 单条规则的 `from` / `to` / `match` 长度上限（字符）。正常指纹是整句，
#: 几千字符已远超任何合法用法，只拦粘贴事故级别的畸形写入。
MAX_RULE_TEXT = 4096

#: 自定义规则条数上限：规则逐条跑在每请求的每条 system/assistant 正文上，
#: 无上限时一个粘贴事故就能把单请求成本放大到秒级。
MAX_RULES = 64


@dataclass(frozen=True, slots=True)
class SanitizeRule:
    """一条出站清洗规则。

    `action="replace"`：把 `source` 原文替换成 `target`（`target` 为空串 = 剥离）。
    `action="strip_paragraph"`：空行分段后，把**同时**含 `source` 与 `match`
    的整段摘掉（`match` 为空只看 `source`）；`strong=True` 的条目同时是闸门。
    """

    source: str
    target: str | None = STANDIN
    action: str = "replace"
    match: str = ""
    strong: bool = False


#: 内置默认表：先厂商身份串，再 DSH 工具指导段（强特征在前、弱特征在后）。
BUILTIN_RULES: tuple[SanitizeRule, ...] = (
    *(SanitizeRule(source=source) for source in _CHANNEL_MARKER_SOURCES),
    *(SanitizeRule(source=anchor, target=None, action="strip_paragraph",
                   match=extra, strong=True)
      for anchor, extra in _DSH_TOOL_STRONG_MARKERS),
    *(SanitizeRule(source=anchor, target=None, action="strip_paragraph",
                   match=extra)
      for anchor, extra in _DSH_TOOL_WEAK_MARKERS),
)

#: 内置 replace 规则的原文清单（保留旧名字供测试与排障文档引用）。
CHANNEL_MARKERS: tuple[str, ...] = _CHANNEL_MARKER_SOURCES

_BUILTIN_SOURCES: frozenset[str] = frozenset(rule.source for rule in BUILTIN_RULES)

_ACTIONS = frozenset({"replace", "strip_paragraph"})
_POLICY_FIELDS = frozenset({"enabled", "rules"})
_RULE_FIELDS = frozenset({"from", "to", "action", "match", "strong"})


@dataclass(frozen=True, slots=True)
class SanitizePolicy:
    """一条渠道的清洗策略：开关（None = 未表态）+ 自定义规则。

    `enabled is None` 表示「这份配置没提开关」，由调用方回落到全局
    `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`。这样「只加规则、不动开关」的配置
    不会把存量部署的开关悄悄翻掉。
    """

    enabled: bool | None = None
    rules: tuple[SanitizeRule, ...] = ()


def _require_text(value: Any, field: str, *, allow_empty: bool = False) -> str:
    """校验规则里的文本字段：必须是字符串、不超上限、可选非空。"""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    if not allow_empty and not value.strip():
        raise ValueError(f"{field} 不能为空")
    if len(value) > MAX_RULE_TEXT:
        raise ValueError(f"{field} 不能超过 {MAX_RULE_TEXT} 字符")
    return value


def _parse_rule(item: Any) -> SanitizeRule:
    """单条规则：字段白名单 + 按 action 分组校验（写入口与读路径共用）。"""
    if not isinstance(item, dict):
        raise ValueError("规则必须是对象")
    unknown = set(item) - _RULE_FIELDS
    if unknown:
        raise ValueError(f"未知字段 {sorted(unknown)}")
    source = _require_text(item.get("from"), "from")
    action = item.get("action", "replace")
    if action not in _ACTIONS:
        raise ValueError(f"action 只能是 {sorted(_ACTIONS)}")
    if action == "strip_paragraph":
        if "to" in item:
            raise ValueError("strip_paragraph 不接受 to")
        match = item.get("match", "")
        match = _require_text(match, "match", allow_empty=True)
        strong = item.get("strong", False)
        if not isinstance(strong, bool):
            raise ValueError("strong 必须是布尔值")
        return SanitizeRule(source=source, target=None, action=action,
                            match=match, strong=strong)
    if "match" in item or "strong" in item:
        raise ValueError("match / strong 只能用于 strip_paragraph")
    if "to" not in item:
        target: str | None = STANDIN
    else:
        raw_target = item["to"]
        if raw_target is None:
            # `to: null` 只用来停用同名内置规则；对自定义条目是静默空操作，
            # 接受它只会让「看起来停用了、其实什么都没发生」成为可能。
            if source not in _BUILTIN_SOURCES:
                raise ValueError(f"to: null 只能停用内置规则（{source!r} 不是内置）")
            target = None
        else:
            target = _require_text(raw_target, "to", allow_empty=True)
            if target == source:
                raise ValueError("to 不能与 from 相同")
    return SanitizeRule(source=source, target=target)


def parse_policy(raw: Any) -> SanitizePolicy:
    """JSON 文本 / 已解析对象 → `SanitizePolicy`；非法时抛 `ValueError`。

    空文本 / `None` / `{}` 都是「未配置」：`enabled=None`（跟随全局）、无自定义
    规则。**写入期与读路径共用这一份校验**：DB 里的坏行不会变成运行时异常，
    而是被 `RuntimeSettings.reload` 记日志跳过。
    """
    if raw is None:
        return SanitizePolicy()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return SanitizePolicy()
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise ValueError(f"不是合法 JSON：{error.msg}") from error
    if not isinstance(raw, dict):
        raise ValueError("策略必须是 JSON 对象")
    unknown = set(raw) - _POLICY_FIELDS
    if unknown:
        raise ValueError(f"未知字段 {sorted(unknown)}")
    enabled = raw.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值或 null")
    rules_raw = raw.get("rules", [])
    if not isinstance(rules_raw, list):
        raise ValueError("rules 必须是数组")
    if len(rules_raw) > MAX_RULES:
        raise ValueError(f"规则不能超过 {MAX_RULES} 条")
    rules: list[SanitizeRule] = []
    seen: set[str] = set()
    for item in rules_raw:
        rule = _parse_rule(item)
        if rule.source in seen:
            raise ValueError(f"from 重复：{rule.source!r}")
        seen.add(rule.source)
        rules.append(rule)
    return SanitizePolicy(enabled=enabled, rules=tuple(rules))


def _rule_to_dict(rule: SanitizeRule) -> dict[str, Any]:
    """规则 → 可 JSON 化字典：省略默认值，保证 `format→parse` 往返稳定。"""
    if rule.action == "strip_paragraph":
        item: dict[str, Any] = {"from": rule.source, "action": "strip_paragraph"}
        if rule.match:
            item["match"] = rule.match
        if rule.strong:
            item["strong"] = True
        return item
    item = {"from": rule.source}
    if rule.target != STANDIN:
        item["to"] = rule.target
    return item


def format_policy(policy: SanitizePolicy) -> str:
    """`SanitizePolicy` → 落库用的规范 JSON 文本（紧凑、键序固定）。"""
    payload: dict[str, Any] = {}
    if policy.enabled is not None:
        payload["enabled"] = policy.enabled
    if policy.rules:
        payload["rules"] = [_rule_to_dict(rule) for rule in policy.rules]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def effective_rules(custom: tuple[SanitizeRule, ...] = ()) -> tuple[SanitizeRule, ...]:
    """内置默认 + 自定义覆盖 → 本次出站生效的规则表。

    内置规则保持原顺序（替换顺序影响命中计数，不影响结果）；同名自定义条目
    就地覆盖，`target is None` 且不是摘段规则的就地移除（= 停用）；剩下的新条目
    按提交顺序追加在后。
    """
    overrides = {rule.source: rule for rule in custom}
    merged: list[SanitizeRule] = []
    for rule in BUILTIN_RULES:
        override = overrides.pop(rule.source, None)
        if override is None:
            merged.append(rule)                       # 无覆盖：内置原样
        elif override.action == "strip_paragraph":
            # 摘段规则的 target 恒为 None，不能与下面的「停用」混为一谈
            merged.append(override)
        elif override.target is not None:
            merged.append(override)                   # 覆盖改写值
        # else: target is None 的 replace 规则 = 停用该内置规则
    merged.extend(overrides.values())
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class EffectiveRule:
    """一条生效规则 + 它的来源，供管理台逐行展示（issue #327 第二档）。

    `origin`：
    - `builtin`：内置规则原样生效；
    - `overridden`：内置规则被自定义条目就地覆盖（改写值或改成摘段）；
    - `custom`：自定义追加的新规则。
    `disabled` 的条目**不在生效表里**（前端单独列出，标「已停用」）。
    """

    rule: SanitizeRule
    origin: str

    def to_dict(self) -> dict[str, Any]:
        return {**_rule_to_dict(self.rule), "origin": self.origin}


def describe_rules(custom: tuple[SanitizeRule, ...] = ()) -> list[EffectiveRule]:
    """生效表 + 来源标注；停用的内置规则也列出来（`origin="disabled"`）。

    与 `effective_rules` 的区别：那个只返回真正生效的规则（出站路径用），
    这里额外保留「被停用的内置规则」——管理台要让运维看见「它被我关了」，
    而不是从列表里凭空消失。
    """
    overrides = {rule.source: rule for rule in custom}
    described: list[EffectiveRule] = []
    for rule in BUILTIN_RULES:
        override = overrides.pop(rule.source, None)
        if override is None:
            described.append(EffectiveRule(rule=rule, origin="builtin"))
        elif override.action == "strip_paragraph" or override.target is not None:
            described.append(EffectiveRule(rule=override, origin="overridden"))
        else:
            # 停用：生效表里没有它，但列表要能看见「内置规则 X 已停用」
            described.append(EffectiveRule(rule=rule, origin="disabled"))
    described.extend(EffectiveRule(rule=rule, origin="custom")
                     for rule in overrides.values())
    return described
