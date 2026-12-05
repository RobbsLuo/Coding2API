"""模型名解析（扁平 + @provider 后缀）。

`KNOWN_PROVIDERS` 是**内置渠道**的静态顺序；通用上游（`generic:*`）是部署
自己配的多条实例，由 `ProviderCatalog` 在**装配期**一次性算好并注入到消费点。
两者分开的原因：

- 内置渠道的顺序参与展示排序与 `@渠道` 校验，必须是常量；
- 通用实例的数量与名字来自配置，每个部署不同，且**属于某个 app**——
  同一进程里可能有第二个 `build_app`（测试、多实例嵌载）。故不做进程级
  可变登记：`ProviderCatalog` 是不可变值，谁装配谁持有，构建顺序互不影响。

调用方一律用注入进来的 catalog，不要直接读 `KNOWN_PROVIDERS`——后者只是
内置部分，用它校验 `@generic:xxx` 会误判为未知渠道。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

KNOWN_PROVIDERS = ("codebuddy", "codebuddy_intl", "trae", "zen", "kilo", "qoder",
                   "codearts", "officeace", "raccoon", "lingxi", "copilot",
                   "qwen_code", "generic")


@dataclass(frozen=True, slots=True)
class ProviderCatalog:
    """一次装配的渠道目录：内置渠道在前，本 app 的通用实例按配置顺序在后。

    **不可变值**：由 `build_app` 装配期构造一次，注入 executor / 路由 / 别名
    解析。同一进程里第二个 app 拿到的是另一份实例，先建的 app 不会看到后建的
    渠道（进程级可变登记表正是这么串味的）。

    构造即做静态校验（动态渠道不得与内置渠道重名，否则「@trae」指向两处）；
    校验失败直接抛，不留下任何可被后续请求读到的半污染状态。
    """

    dynamic: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # 空名字静默跳过（配置解析已挡，这里防手工构造传脏值）。
        cleaned = tuple(name for name in self.dynamic if name)
        clash = [name for name in cleaned if name in KNOWN_PROVIDERS]
        if clash:
            raise ValueError(f"动态渠道与内置渠道重名: {clash}")
        object.__setattr__(self, "dynamic", cleaned)

    @property
    def names(self) -> tuple[str, ...]:
        return (*KNOWN_PROVIDERS, *self.dynamic)

    def __iter__(self) -> Iterator[str]:
        return iter(self.names)

    def __contains__(self, name: object) -> bool:
        return name in self.names

    def __len__(self) -> int:
        return len(KNOWN_PROVIDERS) + len(self.dynamic)


class UnknownModelError(ValueError):
    pass


def parse_fallback_groups(raw: str) -> dict[str, tuple[str, ...]]:
    """兼容组配置文本 → `{组名: (成员, …)}`。

    格式（`MODEL_FALLBACK_GROUPS`）：`组名=成员1,成员2;组名2=成员3`。
    分隔：`;` 分组、`=` 分「组名 / 成员列表」、`,` 分成员。留空 = 无组。

    宽容解析：忽略空段、缺 `=`、空组名 / 空成员的段（一行坏配置不能让整个
    网关起不来，也不能因一个笔误把别的组合法组丢掉）。重复组名后者覆盖前者。
    组名与成员都去首尾空白；成员按出现顺序保留（顺序即回退顺序）。
    """
    groups: dict[str, tuple[str, ...]] = {}
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, members_raw = chunk.partition("=")
        name = name.strip()
        members = tuple(m.strip() for m in members_raw.split(",") if m.strip())
        if not name or not members:
            continue
        groups[name] = members
    return groups


def ordered_fallback_chain(model: str, groups: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """请求模型 → 回退链（含请求模型本身，首项即它）；不在任何组则空元组。

    组名只是**入口别名**，不是可路由的模型：`fast=glm-4.6,glm-5` 表示
    「请求 `fast`，或请求成员 `glm-4.6` / `glm-5`，都在这个兼容组里」。

    * 请求组名 `fast`      → `(glm-4.6, glm-5)`（按配置顺序）
    * 请求成员 `glm-5`     → `(glm-5, glm-4.6)`（请求模型置首，其余保持顺序）

    组名不进链，避免把别名当模型发上游；成员按配置顺序即回退顺序。大小写不
    敏感匹配；返回里保留请求模型的原始大小写。只做映射、不校验成员是否存在
    于模型目录（那属执行层，见 `Executor._fallback_chain`）。
    """
    lower = model.lower()
    for name, members in groups.items():
        if lower == name.lower():
            return tuple(members)
        if any(lower == member.lower() for member in members):
            return (model, *(m for m in members if m.lower() != lower))
    return ()


#: Anthropic 出口合成模型 id 的命名空间前缀（`anthropic/<渠道>/<模型>`）。
#: 只作前缀命名空间，解析时剥掉，不参与渠道/模型匹配。
ANTHROPIC_MODEL_PREFIX = "anthropic/"


@dataclass(frozen=True, slots=True)
class ModelTarget:
    model: str                        # 归一化后的模型名（去掉 @provider）
    providers: tuple[str, ...]        # 候选 provider 顺序
    forced: bool = False              # 是否由 @provider 强制


def strip_anthropic_prefix(raw: str,
                          catalog: ProviderCatalog | None = None) -> str:
    """剥掉 `GET /anthropic/v1/models` 合成 id 的前导 `anthropic/` 命名空间。

    合成 id 形如 `anthropic/<渠道>/<模型原代号>`（见 `api.models`），客户端会把
    列表里拿到的那串**原样**回填到 `/v1/messages` 的 `model`，故解析入口必须
    认它。剥法只有一种：去掉 `anthropic/`，剩下的 `渠道/模型` 按 `模型@渠道`
    的等价写法（`/` 分隔）命中；剥完仍对不上渠道（模型 id 自己带斜杠，如 kilo
    的 `dots-studio/dots-3-note-preview:free`）则回落原串，交给原有扁平名逻辑
    与报错——绝不能把「剥前缀」变成一条新的静默失败路径。

    大小写不敏感（客户端可能把 id 规整过）；`anthropic/` 之外的前缀一律不认。
    """
    catalog = catalog if catalog is not None else ProviderCatalog()
    lowered = raw.lower()
    if not lowered.startswith(ANTHROPIC_MODEL_PREFIX):
        return raw
    rest = raw[len(ANTHROPIC_MODEL_PREFIX):]
    provider, separator, name = rest.partition("/")
    if not separator or not name or provider.strip().lower() not in catalog:
        return raw
    return f"{name.strip()}@{provider.strip().lower()}"


def resolve(model: str | None, default_model: str,
            catalog: ProviderCatalog | None = None) -> ModelTarget:
    """解析请求模型名。

    "" / "auto" / None → 默认模型，全部 provider 参与
    "glm-5.2"          → 扁平名，全部 provider 参与
    "glm-5.2@trae"     → 强制 trae；未知 provider → UnknownModelError
    "anthropic/trae/glm-5.3" → 剥掉前导 `anthropic/`，等价于 `trae/glm-5.3`
                        （见 `strip_anthropic_prefix`）；剥完不认得就按原样走

    `catalog` 是**所属 app** 的渠道目录（内置 + 本部署的通用实例）；不传时
    只有内置渠道——动态实例必须显式注入，绝不从进程全局状态里猜。
    """
    catalog = catalog if catalog is not None else ProviderCatalog()
    raw = strip_anthropic_prefix((model or "").strip(), catalog)
    if raw == "" or raw.lower() == "auto":
        raw = default_model
    if "@" in raw:
        name, _, provider = raw.rpartition("@")
        provider = provider.strip().lower()
        if provider not in catalog:
            raise UnknownModelError(f"unknown provider in model {raw!r}")
        if not name.strip():
            raise UnknownModelError(f"model name missing before @ in {raw!r}")
        return ModelTarget(model=name.strip(), providers=(provider,), forced=True)
    return ModelTarget(model=raw, providers=catalog.names, forced=False)
