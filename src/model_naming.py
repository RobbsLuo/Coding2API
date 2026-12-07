"""`anthropic/<渠道>/<模型>` 合成模型 id 的**单一来源**：前缀常量 + 剥前缀。

两个消费方曾各写一份，规则已经分叉（执行侧大小写不敏感且校验渠道，白名单
侧大小写敏感且不校验渠道），改一处漏一处就是「列表看得见、回传即 400」或
反向放行。故把「字符串怎么剥」收在这里，两侧只导入调用：

- `engine.model_resolver.strip_anthropic_prefix`：调用本模块剥完，**之后**再
  校验渠道在 catalog 里（渠道目录是装配期注入的值，不是命名规则的一部分）；
- `auth.access.model_allowed`：调用本模块剥完，只做白名单匹配（部署自己的
  通用实例不在内置常量的认知里，这里不该替执行层判路由合法性）。

本模块**零依赖**：不 import auth、engine 或 provider，避免两侧互相导入。
"""

from __future__ import annotations

#: Anthropic 出口合成模型 id 的命名空间前缀（`anthropic/<渠道>/<模型>`）。
ANTHROPIC_MODEL_PREFIX = "anthropic/"


def split_anthropic_prefix(raw: str) -> str | None:
    """`anthropic/<渠道>/<模型>` → `<模型>@<渠道>`；不是合成 id 时返回 None。

    剥法只有一种：去掉 `anthropic/`，剩下的 `渠道/模型` 按 `模型@渠道` 的等价
    写法命中（模型自身可带斜杠，如 kilo 的
    `dots-studio/dots-3-note-preview:free`）；缺渠道或缺模型段即返回 None，
    交给调用方原有的扁平名逻辑，绝不把「剥前缀」变成一条新的静默放行路径。

    大小写不敏感（客户端可能把 id 规整过），返回里保留模型名的原始大小写；
    渠道名归一为小写——它只是 `@` 后缀的身份键，不参与展示。
    """
    lowered = raw.lower()
    if not lowered.startswith(ANTHROPIC_MODEL_PREFIX):
        return None
    provider, separator, name = raw[len(ANTHROPIC_MODEL_PREFIX):].partition("/")
    if not separator or not provider.strip() or not name.strip():
        return None
    return f"{name.strip()}@{provider.strip().lower()}"
