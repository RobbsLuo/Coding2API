"""模型命名归一：六条渠道统一的「三字段」口径。

每个模型对外只有三个字段，来源是同一条链：

1. **raw key**（`raw_id`）：渠道请求时真正发的 key，**永不改动**。
   各渠道内部代号互不相同（Qoder `kmodel_latest` = TRAE `kimi-k3-1`），
   常带厂商命名空间前缀（Kilo 的 `kilo-auto/free`、
   `nvidia/nemotron-3-ultra-550b-a55b:free`），对外一律保留，由别名表在
   转发时换回去。
2. **normalized key**（`normalize_model_key`）：同模型验证 / 合并键。
   剥掉上游的噪声标记（免费标记 `free`、新版标记 `new`）与厂商命名空间前缀
   （路径式 `vendor/`、冒号式 `Vendor: `、小浣熊的 `sn-`），
   slug 化成 `kilo-auto`、`longcat-2.5-preview`、`nemotron-3-ultra`。
3. **display name**（`display_model_name`）：展示名。首字母大写、分隔符
   转空格、`LongCat 2.5 Preview`；品牌与缩写按表纠正大小写
   （机械 title-case 会把 `DeepSeek` 写成 `Deepseek`）。

**为什么归一与清洗要分两步**：合并要的是稳定可比的键（`longcat-2.5-preview`），
展示要的是可读文本（`LongCat 2.5 Preview`）。同一函数只做一件事，键再由
展示名 slug 化得到，两者不会各自漂移。

清洗对上游已给的可读名同样适用（Qoder 的 `Qwen3.8-Max` → `Qwen3.8 Max`），
且**幂等**：对清洗结果再跑一次输出不变，故各渠道 client 自行派生过 name 的
情况下也不会出现二次清洗的副作用。

清洗之外还有一层**显式身份规范**（`MODEL_SYNONYMS`）：上游给同一模型起了不同
名字（Qoder 的 `dfmodel` 只叫 `DeepSeek-Flash`，别家叫 `DeepSeek-V4.1-Flash`）
时，规则对不上，须人工登记「异名 → 规范」，键与展示名一起收敛。
"""

from __future__ import annotations

import re
from fnmatch import fnmatch

# 免费档标记：上游用它标记免费模型，是**可用性命名约定**、不是模型名的一部分。
# 实测四种形态（2026-10-01，kilo 一家就占三种）：
#   zen：`longcat-2.5-preview-free`（连字符尾缀）
#   kilo：`kilo-auto/free`（路径段）、`poolside/laguna-s-2.1:free`（冒号尾缀）、
#         展示名 `NVIDIA: Nemotron 3 Ultra (free)`（括号词）
# 注：只删「整段 / 整词 free」，`freeplay` / `freeball` 这类内嵌形式不动。
FREE_MARK = "free"
# 新版标记：上游用它标记「这是新出的版本」（实测 2026-10-05，kilo 展示名
# `inclusionAI: Ling 3.1 Flash (new)`），与 free 同性质——**新旧标记**、不是
# 模型身份的一部分。不削的话归一键带 `-new` 尾缀，新旧两种写法（有的渠道带、
# 有的不带）互相对不上，同一模型被拆成两条。
NEW_MARK = "new"
# 需要整体剥掉的噪声标记集合。两者都**只删整段 / 整词**，`freeplay` / `newson`
# 这类内嵌形式不是标记，不能误伤。
NOISE_MARKS: frozenset[str] = frozenset({FREE_MARK, NEW_MARK})
_NOISE_MARK_ALT = "|".join(sorted(NOISE_MARKS))     # 正则用的 alternation

# 「同模型异名」规范表：上游对同一模型给出不同名字（`DeepSeek-Flash` 与
# `DeepSeek-V4.1-Flash` 是同一个 DeepSeek V4.1 Flash），仅靠清洗规则对不上，
# 合并会把同一模型拆成两条、用户得选对渠道才路由得通。本表把「异名 → 规范」，
# `normalize_model_key` 与 `display_model_name` 都过它，键与展示名一起收敛，
# 合并在 `_merge_key` 层自然发生（无需改 `api/model_merge.py`）。
# 上游给的名字常常不带版本号（Qoder 的 `dfmodel` 只叫 `DeepSeek-Flash`），
# 故映射是**身份声明**、由人工核实后登记；命中后一律走右侧的规范键与展示名。
# 只登记已确认的同模型异名，不做模糊匹配（避免把 v4-flash 误并进 v4.1-flash）。
MODEL_SYNONYMS: dict[str, tuple[str, str]] = {
    # 异名归一键 → (规范归一键, 规范展示名)
    "deepseek-flash": ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash"),
    # CodeBuddy 的可读名带厂商前缀（`Xiaomi MiMo-V2.6-Pro`），TRAE 只叫
    # `MiMo-V2.6-Pro`：`Vendor: Model` 的冒号式前缀削不到它，键会多出
    # `xiaomi-`，同一模型被拆成两条（对外多出 `xiaomi-mimo-v2.6-pro`）。
    "xiaomi-mimo-v2.6-pro": ("mimo-v2.6-pro", "MiMo V2.6 Pro"),
    # 小浣熊（商汤）的版本号用连字符（`5-3`）而非点号（`5.3`）：`sn-` 前缀由
    # `_strip_noise` 通用剥掉，但版本号写法仍需逐项登记才能与其余渠道合并，
    # 右侧取其余渠道已在用的写法（CodeArts 的 `glm-5.3` 等）。
    "glm-5-3": ("glm-5.3", "GLM 5.3"),
    "glm-5-3-flash": ("glm-5.3-flash", "GLM 5.3 Flash"),
    # `1214` 是快照日期、不是模型身份：小浣熊的这个档位就是 DeepSeek V4.1 Flash
    # 本身（与 CodeArts 的 `deepseek-v4.1-flash` 同倍率 0.18x）。不收敛会让同一
    # 模型多出一条 `deepseek-v4.1-flash-1214` 的对外条目（zen 免费档上游名
    # `DeepSeek V4.1 Flash 1214 Free` 也落在这里）。点号 / 连字符两种写法都登记
    # （上游两种拼法都在用），否则带点写法会漏一条对外条目。
    # **`1017` 刻意不登记**：OpenRouter 的 `deepseek-v4.1-flash-1017` 是另一个
    # 价位的快照（0.15 / 0.6 USD 对浮动别名的 0.035 / 0.12），登记会把它的价位
    # 混进基础刊例价（同口径见 `src/model_match.py` / `src/config.py`）；CodeArts
    # 的 `DeepSeek-V4.1-Flash-1017` 只在展示名上收敛（`provider/codearts/client.py`
    # 的 `_DISPLAY_NAME_ALIASES`），raw id / 价表 key 都保留带日期那条。
    "deepseek-v4-1-flash-1214": ("deepseek-v4.1-flash",
                                 "DeepSeek V4.1 Flash"),
    "deepseek-v4.1-flash-1214": ("deepseek-v4.1-flash",
                                 "DeepSeek V4.1 Flash"),
    "sensenova-6-8-flash": ("sensenova-6.8-flash", "Sensenova 6.8 Flash"),
    "sensenova-6-8-flash-lite": ("sensenova-6.8-flash-lite",
                                 "Sensenova 6.8 Flash Lite"),
    # MiniMax Code 桌面端只把展示名给成 `M3.1-Flash` / `M3` / `M4`（没有厂商
    # 前缀），其余渠道都叫 `MiniMax-M3.1-Flash` 一类。不收敛会让同一模型拆成
    # 两条（`m3.1-flash` 走 minimax_code、`minimax-m3.1-flash` 走 trae/qoder/
    # codebuddy），用户选错渠道就路由不通。
    "m3.1-flash": ("minimax-m3.1-flash", "MiniMax M3.1 Flash"),
    "m3": ("minimax-m3", "MiniMax M3"),
    "m4": ("minimax-m4", "MiniMax M4"),
}
_SYNONYM_DISPLAY: dict[str, str] = {
    key: display for key, (_, display) in MODEL_SYNONYMS.items()}
# 规范键 → 曾用异名键（供别名表保留旧写法路由，见 `synonym_aliases_for`）。
_SYNONYM_ALIASES: dict[str, frozenset[str]] = {}
for _alias, (_canonical, _display) in MODEL_SYNONYMS.items():
    _SYNONYM_ALIASES[_canonical] = (
        _SYNONYM_ALIASES.get(_canonical, frozenset()) | {_alias})


def synonym_aliases_for(canonical_key: str) -> frozenset[str]:
    """规范归一键 → 收敛前的异名键集合（空集合 = 没有旧写法要兼容）。

    别名表据此把 `m3.1-flash` 这类**曾用对外 id** 继续登记到新条目上：
    `MODEL_SYNONYMS` 把对外 id 收敛成 `minimax-m3.1-flash` 后，之前保存了
    `m3.1-flash` 的客户端不该立刻 400。
    """
    return _SYNONYM_ALIASES.get(canonical_key, frozenset())

# 命名空间前缀：上游两种写法都带厂商名——原代号的 `厂商/模型`（kilo 的
# `nvidia/nemotron-3-ultra:free`、`stealth/space-bunny-alpha`）与展示名的
# `厂商: 模型`（kilo 的 `NVIDIA: Nemotron 3 Ultra`）。厂商名不是模型身份的
# 一部分，归一与展示都要去掉，否则同一模型在不同渠道因厂商写法不同而对不上
# （kilo 的 `nvidia/...-ultra` vs zen 的 `nemotron-3-ultra`）。
_PATH_SEP = "/"
# 展示名的厂商前缀 `Vendor: `：冒号后**必须有空白**才算（`a:b` 不动，避免
# 误伤 `qwen3.8:max` 这类无空格写法）。
_NAMESPACE_PREFIX = re.compile(r"^[^:\s][^:]*:\s+")
# 小浣熊（商汤）给托管模型统一加 `sn-` 前缀（`sn-glm-5-3`），厂商命名空间
# 不是模型身份的一部分：**通用剥掉**，不必逐个登记同义词。大小写都算。
_VENDOR_PREFIX = re.compile(r"^sn-", re.IGNORECASE)
# 尾部的噪声标记：`-free`（zen）/ `_free` / `:free`（kilo）/ ` Free` /
# `(free)`（kilo 展示名）/ `(new)`。**必须有分隔符或括号**，故 `freeplay` 这类
# 内嵌形式不会被误伤。比较忽略大小写。
_TRAILING_MARK = re.compile(
    rf"(?:[\s\-_:]+(?:{_NOISE_MARK_ALT})|\s*[([]\s*(?:{_NOISE_MARK_ALT})"
    rf"\s*[)\]])$", re.IGNORECASE)
# 展示分段里独立的标记词（`(free)` 摘括号后成 `free`）：整段丢弃。
_NOISE_MARK_WORD = re.compile(rf"^(?:{_NOISE_MARK_ALT})$", re.IGNORECASE)

# 展示名与归一键之间的分隔符集合：连字符 / 下划线 / 空白。点号**不是**分隔
# ——`glm-5.2` / `qwen3.8` 的版本号靠它区分，归一键保留原始写法（否则对外 id
# 会从 `glm-5.2` 变成 `glm-5-2`，改动用户已保存的模型名）。
_SEGMENT_SEP = re.compile(r"[-_\s]+")
# 版本号分隔符的两种写法：`kimi-k3-1-pro` 与 `kimi-k3.1-pro`。
_VERSION_SEP = re.compile(r"(?<=\d)[.-](?=\d)")
# 聚合时**直接删掉**的分隔符：`-` / `_` / `.` / 空白。上游登记同一模型时常多
# 或少一段分隔符（`hy4flash` vs `hy4-flash`、`kimi-k3-1-pro` vs
# `kimi-k3.1-pro`），这些符号不构成模型身份；归一键本身保留原写法（对外 id
# 不变），只有聚合身份键与别名变体做去分隔符比较。glob 模式不经过这里。
_SEPARATORS = re.compile(r"[-_.\s]+")
# 归一键里剔除的杂字符：括号（kilo 的 `Kilo (offline)`）等包裹符号。点号与
# 加号保留（版本号 / `qwen3.8-max+`）；非 ASCII 字母数字保留（上游名可能有
# 中文后缀，如「Kimi K3 长尾」——压掉会与「Kimi K3」撞成同一个键）。归一键要
# 直接当 API 的 model 值，带括号会逼用户转义，故连同相邻分隔符一起去掉。
_JUNK_CHARS = re.compile(r"[^\w.+-]+", re.UNICODE)
# 展示分段外层的括号：`_pretty_segment` 只认字母打头，故先摘掉外层括号
# （`Kilo (offline)` → `Kilo Offline`），内部括号仍原样保留。
_WRAPPERS = "()[]{}"

# 品牌与缩写单独维护：id 是小写连字符，机械 title-case 会把 `DeepSeek` /
# `MiMo` / `GLM` / `GPT` 写成 `Deepseek` / `Mimo` / `Glm` / `Gpt`。
_DISPLAY_BRANDS: dict[str, str] = {
    "deepseek": "DeepSeek", "qwen": "Qwen", "kimi": "Kimi", "mimo": "MiMo",
    "longcat": "LongCat", "nemotron": "Nemotron", "glm": "GLM", "gpt": "GPT",
    "doubao": "Doubao", "minimax": "MiniMax", "seed": "Seed",
}
_DISPLAY_ACRONYMS: frozenset[str] = frozenset(
    {"ai", "vl", "vlm", "llm", "sft", "tts", "ocr", "moe", "oss"})
# 段内拆出**开头**的字母部分（`qwen3.8` → `qwen`、`v2.6` → `v`），
# 其余字符（数字 / 版本 / 后面的字母，如 `hy4flash` 的 `4flash`）原样保留，
# 只对开头字母做大小写处理。
_SEGMENT_WORD = re.compile(r"[A-Za-z]+")


def _pretty_segment(segment: str) -> str:
    """单个分段 → 展示用片段（`nemotron` → `Nemotron`、`2.6` → `2.6`）。"""
    # 外层括号不是词的一部分：`(offline)` → `offline`。只摘最外层，
    # `K2.7(code)` 这类内嵌写法内部括号原样保留。
    inner = segment.strip(_WRAPPERS).strip()
    match = _SEGMENT_WORD.match(inner)
    if match is None:
        return inner                        # 纯数字/符号段，去括号后原样
    word = match.group()
    lowered = word.lower()
    if lowered in _DISPLAY_BRANDS:
        head = _DISPLAY_BRANDS[lowered]
    elif lowered in _DISPLAY_ACRONYMS:
        head = lowered.upper()
    else:
        head = word[:1].upper() + word[1:].lower()
    # 开头字母之后的字符**整段保留**：旧写法只留「紧跟字母的非字母」，
    # `hy4flash` 会在 `4` 处截断成 `Hy4`，展示名与归一键一起丢掉 `flash`。
    return head + inner[match.end():]


def _is_noise_segment(segment: str) -> bool:
    """该分段是否只是噪声标记本身（`free` / `new`）。

    连外层括号一起看（`(free)` / `[new]` 都算），故 kilo 展示名里的「(free)」
    「(new)」在摘括号后能被整段丢掉；而 `freeplay` 不是整词，不算。
    """
    return _NOISE_MARK_WORD.match(segment.strip(_WRAPPERS).strip()) is not None


def _strip_noise(value: str) -> str:
    """去掉命名空间前缀与噪声标记（free / new），留下模型名本体。

    上游的噪声共三类、七种形态（实测 2026-10-01/05，kilo 一家就占四种）：

    * **命名空间前缀**，不是模型身份的一部分，留着会让同一模型在不同渠道
      因厂商写法不同而对不上：
        - 路径式 `厂商/模型`（kilo 原代号 `nvidia/nemotron-3-ultra:free`、
          `stealth/space-bunny-alpha`）→ 取**最后一段**；
        - 冒号式 `厂商: 模型`（kilo 展示名 `NVIDIA: Nemotron 3 Ultra`）→
          削掉前缀（要求冒号后有空白，`a:b` 不动）；
        - 连字符式 `厂商-模型`（小浣熊的 `sn-glm-5-3`）→ 削掉 `sn-`。
    * **免费标记**，只是可用性命名约定、不是模型名的一部分：
        - 路径段 `.../free`（kilo `kilo-auto/free`）→ 整段丢掉；
        - 尾缀 `-free` / `_free`（zen `longcat-2.5-preview-free`）/ `:free`
          （kilo `laguna-s-2.1:free`）/ ` Free` / `(free)`（kilo 展示名）
          → 尾部削掉。
    * **新版标记**，同样只是新旧标记、不是模型身份的一部分：
        - 尾缀 `-new`（kilo `ling-3.1-flash-new`）/ ` New` / `(new)`
          （kilo 展示名 `inclusionAI: Ling 3.1 Flash (new)`）→ 尾部削掉。
        - 不削则新旧两种写法对不上，同一模型在不同渠道会被拆成两条。

    比较一律忽略大小写（上游有 `GAMMA-FREE` 这类写法）。剥完只剩标记噪声
    （`-free` / `free` / `-new`）时返回空串，由调用方决定回退原 id —— 宁可显示
    原始 id，也不要给模型安一个叫「Free」的名字。
    """
    parts = [part for part in value.split(_PATH_SEP)
             if part.strip().lower() not in NOISE_MARKS]
    # 路径被标记段占满（`free` / `free/free`）时没有模型名可取
    stem = parts[-1] if parts else ""
    stem = _NAMESPACE_PREFIX.sub("", stem)
    stem = _VENDOR_PREFIX.sub("", stem)
    # 循环削：标记可能叠加（kilo 展示名 `Vendor: Model (new) (free)`），单次
    # sub 只去最外层一个，残留的那个会留在归一键里。
    while True:
        peeled = _TRAILING_MARK.sub("", stem)
        if peeled == stem:
            return stem
        stem = peeled


def _base_key(raw: str) -> str:
    """剥噪声 + slug 化，**不过**同模型异名表（异名表要拿到这一步的原始键）。

    清洗后为空（`-free`、`   ` 这类退化 key）时回退原串小写。
    """
    cleaned = _strip_noise(raw.strip())
    return _SEGMENT_SEP.sub("-", _JUNK_CHARS.sub("-", cleaned)).strip("-").lower()


def normalize_model_key(raw: str) -> str:
    """渠道原始 key → 归一键（去 free/new / 去命名空间前缀 / slug 化）。

    `kilo-auto/free` → `kilo-auto`，`stealth/space-bunny-alpha` →
    `space-bunny-alpha`，`longcat-2.5-preview-free` → `longcat-2.5-preview`，
    `Ling 3.1 Flash (new)` → `ling-3.1-flash`，`glm-5.2` → `glm-5.2`。
    多渠道合并后的对外 id 也由展示名经本函数得到，故输出一定是 slug
    （小写、无空格），可直接当 API 的 model 值。

    清洗后为空（`-free`、`   ` 这类退化 key）时回退原串小写，调用方据此判断
    「拿不到干净名字」并回退展示原始 id，而不是产出空 id。

    最后过「同模型异名」规范表（`MODEL_SYNONYMS`）：上游对同一模型给不同名
    （Qoder `dfmodel` 只叫 `DeepSeek-Flash`，别家叫 `DeepSeek-V4.1-Flash`）时
    收敛到同一个规范键，合并在 `api.model_merge._merge_key` 层自然发生。
    """
    slug = _base_key(raw)
    slug = slug or raw.strip().lower()
    canonical = MODEL_SYNONYMS.get(slug)
    return canonical[0] if canonical else slug


def separator_free(text: str) -> str:
    """去掉分隔符（`-` / `_` / `.` / 空白）后的比较形式；大小写不敏感。"""
    return _SEPARATORS.sub("", text.lower())


# glob 元字符：带这些字符的模式**只做原样匹配**（见 `name_matches`）。
_GLOB_CHARS = frozenset("*?[")


def name_matches(name: str, pattern: str) -> bool:
    """模型名是否命中一条黑名单 / 白名单模式（glob，大小写不敏感）。

    两级匹配：

    1. 原样 fnmatch——`glm-*`、`kimi-k3` 等既有写法语义不变；
    2. **无 glob 元字符的模式**再按去分隔符比较（`hy4flash` 命中
       `hy4-flash`）。带通配符的模式**不**做这一步：`deepseek-v4-*` 去掉
       分隔符会变成 `deepseekv4*`，把 `deepseek-v4.1-flash` 这种不同型号也
       一并命中（默认黑名单里就有这条）。
    """
    if fnmatch(name.lower(), pattern.lower()):
        return True
    if _GLOB_CHARS & set(pattern):
        return False
    return fnmatch(separator_free(name), separator_free(pattern))


def aggregation_key(raw: str) -> str:
    """聚合身份键：归一键删掉全部分隔符。

    仅用于**跨渠道合并去重**（`api.model_merge`），不参与对外 id：
    `hy4flash` 与 `hy4-flash`、`kimi-k3-1-pro` 与 `kimi-k3.1-pro` 都得到
    同一个键，但对外 id 仍是归一键的原始写法（用户已保存的模型名不变）。
    异名规范表照旧先生效，再删分隔符。
    """
    return separator_free(normalize_model_key(raw))


def model_key_variants(key: str, *,
                       include_separator_free: bool = True) -> frozenset[str]:
    """一个归一键的等价写法：版本号点 / 连字符互换 +（可选）去分隔符形式。

    供别名登记与单查命中：列表里看到 `hy4-flash`，手写 `hy4flash` 也应
    路由到同一模型；`kimi-k3.1-pro` 与 `kimi-k3-1-pro` 同理。

    `include_separator_free=False` 只保留版本号互换键，不生成去分隔符形式。
    `model_match` 的跨源匹配用这个口径：那里是**等值匹配**，把 `glm-5.3`
    与 `glm53` 并成同一个键会让不同写法互相命中（本模块的白名单匹配则
    正需要去分隔符形式）。
    """
    variants = {
        key,
        _VERSION_SEP.sub("-", key),
        _VERSION_SEP.sub(".", key),
    }
    if include_separator_free:
        variants.add(separator_free(key))
    return frozenset(variants)


def display_model_name(source: str) -> str:
    """原始 key 或上游可读名 → 展示名。

    `longcat-2.5-preview-free` → `LongCat 2.5 Preview`，`Qwen3.8-Max` →
    `Qwen3.8 Max`，`Hy4 preview` → `Hy4 Preview`，`Ling 3.1 Flash (new)` →
    `Ling 3.1 Flash`。上游没给名字时直接传 id，同一条路径产出可用名。

    同模型异名（`MODEL_SYNONYMS`）在清洗前先命中：上游把同一模型叫成
    `DeepSeek-Flash` 时展示名与归一键一起收敛到 `DeepSeek V4.1 Flash` /
    `deepseek-v4.1-flash`，否则归一键合并了、展示名却还是旧名，前端会显示
    两个名字不一致。

    清洗后为空（整个名字就是 `free` 之类）时返回 `""`，由调用方回退原始 id。
    """
    canonical = _SYNONYM_DISPLAY.get(_base_key(source))
    if canonical:
        return canonical
    # 括号里的标记在摘括号后变成独立的一段（kilo 的 `Nemotron 3 Ultra
    # (free)` / `Ling 3.1 Flash (new)`），此处按段剔掉。`(free)` / `[free]` /
    # ` Free` / `(new)` 都命中，而 `freeplay` / `newson` 这类内嵌形式不动。
    text = _strip_noise(source.strip())
    return " ".join(
        _pretty_segment(segment)
        for segment in _SEGMENT_SEP.split(text)
        if segment and not _is_noise_segment(segment))
