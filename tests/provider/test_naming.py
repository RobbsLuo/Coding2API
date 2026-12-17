"""`provider.naming`：六条渠道统一的模型命名归一。

覆盖两条对外规则（归一键 / 展示名）与它们的共同前置：剥掉上游的免费档
标记与命名空间前缀。分组按「行为」而非按函数切，便于看出归一规则的实际
效果：真实渠道 id（kilo 斜杠、zen 尾缀、各家驼峰）、退化 key（`-free`、
全 free 路径）、上游已给的可读名。
"""

import re

from src.provider.naming import (
    MODEL_SYNONYMS,
    aggregation_key,
    display_model_name,
    model_key_variants,
    name_matches,
    normalize_model_key,
    synonym_aliases_for,
)


class TestAggregationKey:
    """聚合身份键：合并时删掉多余的分隔符（`-` / `_` / `.` / 空白）。"""

    def test_collapses_version_separator(self):
        """`kimi-k3-1-pro` 与 `kimi-k3.1-pro` 是同一个模型，聚合键相同。"""
        assert aggregation_key("kimi-k3-1-pro") == "kimik31pro"
        assert aggregation_key("kimi-k3.1-pro") == "kimik31pro"
        assert aggregation_key("kimi-k3-1-pro") == aggregation_key("kimi-k3.1-pro")

    def test_collapses_missing_separator(self):
        """`hy4flash` 与 `hy4-flash` 只差一个分隔符，聚合键相同。"""
        assert aggregation_key("hy4flash") == "hy4flash"
        assert aggregation_key("hy4-flash") == "hy4flash"
        assert aggregation_key("hy4flash") == aggregation_key("hy4-flash")

    def test_collapses_word_separator(self):
        """词间分隔符也算多余：`kimi.k3` / `kimi_k3` / `Kimi K3` 同一个键。"""
        assert aggregation_key("kimi.k3") == "kimik3"
        assert aggregation_key("kimi.k3") == aggregation_key("kimi-k3")
        assert aggregation_key("kimi_k3") == aggregation_key("Kimi K3")

    def test_keeps_external_id_spelling(self):
        """聚合键不动归一对外 id：点号 / 连字符写法仍原样保留。"""
        assert normalize_model_key("kimi-k3.1-pro") == "kimi-k3.1-pro"
        assert normalize_model_key("kimi-k3-1-pro") == "kimi-k3-1-pro"

    def test_synonyms_still_converge(self):
        """异名规范表先生效，再删分隔符：`glm-5-3` 与 `glm-5.3` 同键。"""
        assert aggregation_key("glm-5-3") == "glm53"
        assert aggregation_key("glm-5.3") == "glm53"

    def test_variants_pair(self):
        """别名/单查用的等价写法：去分隔符 + 点 / 连字符互换都生成。"""
        assert model_key_variants("kimi-k3-1-pro") == frozenset(
            {"kimi-k3-1-pro", "kimik31pro", "kimi-k3.1-pro"})
        assert model_key_variants("gpt-6-sol") == frozenset(
            {"gpt-6-sol", "gpt6sol"})


class TestNameMatches:
    """黑名单 / 白名单的模式匹配：精确模式忽略分隔符，glob 模式保持原样。"""

    def test_exact_pattern_ignores_separators(self):
        assert name_matches("hy4-flash", "hy4flash") is True
        assert name_matches("hy4flash", "hy4-flash") is True
        assert name_matches("Kimi K3.1 Pro", "kimi-k3-1-pro") is True

    def test_glob_pattern_stays_literal(self):
        """带通配符的模式不做去分隔符比较，否则 `deepseek-v4-*` 会误命中
        `deepseek-v4.1-flash`（默认黑名单里就有这条）。"""
        assert name_matches("deepseek-v4.1-flash", "deepseek-v4-*") is False
        assert name_matches("deepseek-v4-pro", "deepseek-v4-*") is True
        assert name_matches("glm-5.2", "glm-*") is True

    def test_unrelated_names_do_not_match(self):
        assert name_matches("hy4-flash", "kimi-k3") is False


class TestNormalizeModelKey:
    """归一键：去 free / 去命名空间前缀 / slug 化。"""

    def test_keeps_plain_id(self):
        """已是干净 slug 的 id 原样返回（小写）。"""
        assert normalize_model_key("glm-5.2") == "glm-5.2"
        assert normalize_model_key("qwen3.8-max") == "qwen3.8-max"
        assert normalize_model_key("v2.6") == "v2.6"

    def test_strips_path_free_segment_and_namespace(self):
        """kilo：去掉命名空间路径段与其中的 free 段，取最后一段。"""
        assert normalize_model_key("kilo-auto/free") == "kilo-auto"
        assert normalize_model_key("openrouter/free") == "openrouter"
        assert normalize_model_key("kilo-offline/free") == "kilo-offline"
        assert normalize_model_key("stealth/space-bunny-alpha") == "space-bunny-alpha"

    def test_strips_colon_free_suffix_and_vendor_namespace(self):
        """kilo 现网形态：`厂商/模型:free` 一次削掉前缀与冒号尾缀。"""
        assert normalize_model_key(
            "poolside/laguna-s-2.1:free") == "laguna-s-2.1"
        assert normalize_model_key(
            "nvidia/nemotron-3-ultra-550b-a55b:free") == "nemotron-3-ultra-550b-a55b"
        assert normalize_model_key("stepfun/step-3.7-flash:free") == "step-3.7-flash"

    def test_strips_vendor_colon_prefix_from_readable_name(self):
        """kilo 展示名带厂商前缀 `Vendor: Model`，削掉后才能与 zen 对齐。"""
        assert normalize_model_key("NVIDIA: Nemotron 3 Ultra") == "nemotron-3-ultra"
        assert normalize_model_key("Qwen: Qwen3.8 27B") == "qwen3.8-27b"
        # 冒号后无空格的写法不算厂商前缀（冒号本身会被 slug 成连字符）
        assert normalize_model_key("qwen3.8:max") == "qwen3.8-max"

    def test_strips_free_suffix(self):
        """zen：免费档尾缀 `-free`（大小写不敏感）。"""
        assert normalize_model_key("longcat-2.5-preview-free") == "longcat-2.5-preview"
        assert normalize_model_key("GAMMA-FREE") == "gamma"

    def test_strips_underscore_free_suffix(self):
        """下划线尾缀同属免费标记（部分上游用 `_free`）。"""
        assert normalize_model_key("qmodel_vl_free") == "qmodel-vl"

    def test_keeps_free_embedded_in_model_name(self):
        """`freeplay` / `freeball` 这类内嵌形式不是免费标记，不能误伤。"""
        assert normalize_model_key("freeplay-2") == "freeplay-2"
        assert normalize_model_key("freeball") == "freeball"

    def test_strips_new_suffix(self):
        """新版标记只删整词尾缀，内嵌形式不动（`newest` 不是标记）。"""
        assert normalize_model_key("ling-3.1-flash-new") == "ling-3.1-flash"
        assert normalize_model_key("Ling 3.1 Flash (new)") == "ling-3.1-flash"
        assert normalize_model_key("Kilo New") == "kilo"
        assert normalize_model_key("gpt-newest") == "gpt-newest"
        assert normalize_model_key("newson-2") == "newson-2"

    def test_stacks_new_and_free_marks(self):
        """标记可叠加：剥到最后一个为止，不能只去最外层一个。"""
        assert normalize_model_key("model-new_free") == "model"
        assert normalize_model_key(
            "Ling 3.1 Flash (new) (free)") == "ling-3.1-flash"
        assert normalize_model_key("a-new-free-new") == "a"

    def test_falls_back_to_raw_when_cleaning_empties_the_key(self):
        """剥完只剩噪声标记时回退原串小写，不能产出空键。"""
        assert normalize_model_key("-free") == "-free"
        assert normalize_model_key("free") == "free"
        assert normalize_model_key("free/free") == "free/free"
        assert normalize_model_key("-new") == "-new"
        assert normalize_model_key("new") == "new"
        assert normalize_model_key("new/new") == "new/new"
        # 只剩一对括号时 slug 化后为空，同样回退原串（不是产出空键）
        assert normalize_model_key("(new)") == "(new)"

    def test_slugifies_whitespace_case_and_punctuation(self):
        """展示名转键：空格/下划线/括号压成连字符，全部小写。"""
        assert normalize_model_key("Kimi K3") == "kimi-k3"
        assert normalize_model_key("Qwen3.8 Max") == "qwen3.8-max"
        assert normalize_model_key("Kilo (offline)") == "kilo-offline"
        assert normalize_model_key("  spaced  out  ") == "spaced-out"
        assert normalize_model_key("UPPER_Snake") == "upper-snake"
        assert normalize_model_key("a--b") == "a-b"

    def test_blank_input_yields_blank_key(self):
        """空串是「拿不到干净名字」的信号，调用方据此回退原始 id。"""
        assert normalize_model_key("") == ""
        assert normalize_model_key("   ") == ""

    def test_keeps_non_ascii_alnum(self):
        """上游名可能有中文后缀：压掉会与短名撞成同一个键，必须保留。"""
        assert normalize_model_key("Kimi K3 长尾") == "kimi-k3-长尾"


class TestDisplayModelName:
    """展示名：首字母大写、品牌纠正大小写、去 free 与斜杠。"""

    def test_derives_name_from_raw_id(self):
        """没有上游名时直接从 id 派生（zen / kilo 多数如此）。"""
        assert display_model_name("longcat-2.5-preview-free") == "LongCat 2.5 Preview"
        assert display_model_name("kimi-k2.7-code-free") == "Kimi K2.7 Code"
        assert display_model_name("kilo-auto/free") == "Kilo Auto"
        assert display_model_name("big-pickle") == "Big Pickle"

    def test_cleans_upstream_readable_name(self):
        """上游已给的可读名走同一条清洗：分隔符转空格、大小写统一。"""
        assert display_model_name("Kimi-K3") == "Kimi K3"
        assert display_model_name("Hy4 preview") == "Hy4 Preview"
        assert display_model_name("Qwen3.8-Max") == "Qwen3.8 Max"
        assert display_model_name("Kilo (offline)") == "Kilo Offline"

    def test_fixes_brand_and_acronym_casing(self):
        """机械 title-case 会写错品牌与缩写，按表纠正。"""
        assert display_model_name("deepseek-v4.1-flash-free") == "DeepSeek V4.1 Flash"
        assert display_model_name("mimo-v2.6-flash-free") == "MiMo V2.6 Flash"
        assert display_model_name("glm-5-free") == "GLM 5"
        assert display_model_name("gpt-5") == "GPT 5"
        assert display_model_name("nemotron-3.5-lightning") == "Nemotron 3.5 Lightning"
        assert display_model_name("qwen3.8-max") == "Qwen3.8 Max"
        assert display_model_name("minimax-m3") == "MiniMax M3"
        assert display_model_name("doubao-seed-2.1-pro") == "Doubao Seed 2.1 Pro"
        # 缩写段全大写
        assert display_model_name("hy4-ocr") == "Hy4 OCR"
        assert display_model_name("k2-vl") == "K2 VL"

    def test_letter_digit_segment_stays_glued(self):
        """字母数字同段不拆（`qwen3.8` 拆开会变成 `Qwen 3.8`）。"""
        assert display_model_name("qwen3.8-max") == "Qwen3.8 Max"
        assert display_model_name("v2.6") == "V2.6"

    def test_keeps_letters_after_digits_in_segment(self):
        """数字后面的字母不能截断：`hy4flash` 是 `Hy4flash`，不是 `Hy4`。

        旧实现只保留「紧跟开头字母的非字母」，`hy4flash` 在 `4` 处断掉，
        展示名与归一键一起丢成 `Hy4` / `hy4`——同渠道的 `hy4flash` 与
        `hy4std` 会撞成同一个名字。
        """
        assert display_model_name("hy4flash") == "Hy4flash"
        assert display_model_name("hy4std") == "Hy4std"
        assert display_model_name("nemotron-3-ultra-550b-a55b") == \
            "Nemotron 3 Ultra 550b A55b"

    def test_idempotent(self):
        """幂等：各渠道 client 可能已自行派生过 name，中心层再洗一次无副作用。"""
        once = display_model_name("longcat-2.5-preview-free")
        assert display_model_name(once) == once
        assert display_model_name(display_model_name("Qwen3.8-Max")) == "Qwen3.8 Max"

    def test_cleans_kilo_vendor_prefix_and_free_marker(self):
        """kilo：削厂商前缀 + 去 free（尾缀 `:free` / 括号词 `(free)`）。"""
        assert display_model_name(
            "NVIDIA: Nemotron 3 Ultra (free)") == "Nemotron 3 Ultra"
        assert display_model_name(
            "Poolside: Laguna S 2.1 (free)") == "Laguna S 2.1"
        assert display_model_name(
            "poolside/laguna-s-2.1:free") == "Laguna S 2.1"
        # 模型名里本来就有 free 的内嵌形式不误伤
        assert display_model_name("freeplay-2") == "Freeplay 2"

    def test_strips_new_marker_from_display_name(self):
        """kilo 新版标记 `(new)` 与厂商前缀一起削（实测 2026-10-05 形态）。"""
        assert display_model_name(
            "inclusionAI: Ling 3.1 Flash (new)") == "Ling 3.1 Flash"
        assert display_model_name("ling-3.1-flash-new") == "Ling 3.1 Flash"
        assert display_model_name("Kilo (new)") == "Kilo"
        # 叠加 free 时仍要削干净
        assert display_model_name(
            "Ling 3.1 Flash (new) (free)") == "Ling 3.1 Flash"
        # 内嵌形式不误伤
        assert display_model_name("gpt-newest") == "GPT Newest"

    def test_pure_noise_yields_empty_name(self):
        """名字整体就是 free / new 之类时返回空串，由调用方回退原始 id。"""
        assert display_model_name("free") == ""
        assert display_model_name("-free") == ""
        assert display_model_name("free/free") == ""
        assert display_model_name("   ") == ""
        assert display_model_name("new") == ""
        assert display_model_name("(new)") == ""

    def test_keeps_non_ascii_alnum(self):
        """中文后缀保留（`长尾` 与短名是不同模型，不能撞键）。"""
        assert display_model_name("Kimi K3 长尾") == "Kimi K3 长尾"


class TestCrossChannelAlignment:
    """同一模型在不同渠道的形态不同，清洗后必须收敛到同一个键。"""

    def test_qoder_internal_id_aligns_by_upstream_name(self):
        """Qoder 内部代号（`kmodel_latest`）只能靠上游名对齐 TRAE/CB。

        归一吃不掉渠道自己的命名（`kimi-k3` vs `kmodel_latest` vs `kimi-k3-1`
        毫无共同字符），对齐靠的是三渠道上游名都是「Kimi-K3」，清洗后收敛到
        同一个键——这也是 `api.models._merge_key` 走展示名而非原 id 的原因。
        """
        assert display_model_name("Kimi-K3") == display_model_name("kimi-k3")
        assert normalize_model_key(display_model_name("Kimi-K3")) == "kimi-k3"
        # 原 id 归一后仍各不相同（内部代号无法靠规则对齐）
        assert normalize_model_key("kimi-k3") != normalize_model_key("kmodel_latest")

    def test_zen_free_variant_aligns_with_paid_variant(self):
        """zen 免费档尾缀只是可用性约定，与付费档同模型。"""
        assert normalize_model_key("deepseek-v4.1-flash-free") == "deepseek-v4.1-flash"
        assert display_model_name("deepseek-v4.1-flash-free") == "DeepSeek V4.1 Flash"

    def test_new_marked_variant_aligns_with_unmarked_variant(self):
        """新版标记与不带标记的写法对上是同一个键，不被拆成两条。

        上游给新版模型打 `(new)` 标记，若不削，同一模型在「带标记」与
        「不带标记」两个渠道写法下会归一成两个键、两条对外 id，用户得选对
        才路由得通。
        """
        marked = normalize_model_key("inclusionAI: Ling 3.1 Flash (new)")
        assert marked == normalize_model_key(display_model_name("Ling 3.1 Flash"))
        assert marked == normalize_model_key("ling-3.1-flash-new")

    def test_zen_and_kilo_nemotron_align(self):
        """zen 与 kilo 的同一 Nemotron 模型：靠**上游展示名**对齐到同一个键。

        两条免费渠道各用不同命名约定与不同 id 规格——zen 的 id 是
        `nemotron-3-ultra-free`，kilo 的是 `nvidia/nemotron-3-ultra-550b-a55b:free`
        （带厂商前缀与参数规格后缀），id 本身对不上；但两边上游名都清洗成
        「Nemotron 3 Ultra」，故 `_merge_key` 走展示名时能并成一条。
        """
        assert normalize_model_key("nemotron-3-ultra-free") == "nemotron-3-ultra"
        assert normalize_model_key("nvidia/nemotron-3-ultra-550b-a55b:free") == \
            "nemotron-3-ultra-550b-a55b"          # id 规格不同，对不上
        # 展示名才是对齐依据
        kilo_label = display_model_name("NVIDIA: Nemotron 3 Ultra (free)")
        assert kilo_label == "Nemotron 3 Ultra"
        assert normalize_model_key(kilo_label) == "nemotron-3-ultra"
        assert normalize_model_key(kilo_label) == \
            normalize_model_key(display_model_name("nemotron-3-ultra-free"))

    def test_synonym_table_collapses_upstream_aliases(self):
        """同模型异名（`MODEL_SYNONYMS`）：Qoder `DeepSeek-Flash` = DeepSeek V4.1 Flash。

        Qoder 的 `dfmodel` 上游名只叫 `DeepSeek-Flash`，不带版本号，单靠清洗
        规则归一键是 `deepseek-flash`，与别家的 `deepseek-v4.1-flash` 对不上，
        同一模型会被拆成两条（两个对外 id，用户得选对渠道才路由得通）。异名表
        把键与展示名一起收敛到规范写法，合并在 `_merge_key` 层自然发生。
        """
        assert normalize_model_key("DeepSeek-Flash") == "deepseek-v4.1-flash"
        assert normalize_model_key("dfmodel") == "dfmodel"      # 原代号未登记，不动
        assert normalize_model_key("DeepSeek-Flash") == \
            normalize_model_key("DeepSeek-V4.1-Flash")
        # 展示名同源：合并后前端只看到一个规范名，不会键收敛了名却没收敛
        assert display_model_name("DeepSeek-Flash") == "DeepSeek V4.1 Flash"
        assert display_model_name("DeepSeek-Flash") == \
            display_model_name("DeepSeek-V4.1-Flash")
        # 不含版本号的异名收敛后仍与真正的 V4（非 4.1）区分
        assert normalize_model_key("DeepSeek-Flash") != \
            normalize_model_key("DeepSeek-V4-Flash")

    def test_synonym_table_collapses_vendor_prefixed_cb_name(self):
        """CodeBuddy 的 `Xiaomi MiMo-V2.6-Pro` 与 TRAE 的 `MiMo-V2.6-Pro` 同一条。

        CB 的可读名带厂商前缀（空格式，不是 `Vendor: ` 冒号式，清洗削不到），
        归一键会多出 `xiaomi-`，同一模型被拆成两条、对外多出
        `xiaomi-mimo-v2.6-pro`。异名表把键与展示名收敛到 TRAE 的写法。
        """
        assert normalize_model_key("Xiaomi MiMo-V2.6-Pro") == "mimo-v2.6-pro"
        assert normalize_model_key("Xiaomi MiMo-V2.6-Pro") == \
            normalize_model_key("MiMo-V2.6-Pro")
        assert display_model_name("Xiaomi MiMo-V2.6-Pro") == "MiMo V2.6 Pro"
        assert display_model_name("Xiaomi MiMo-V2.6-Pro") == \
            display_model_name("MiMo-V2.6-Pro")
        # Flash 档不带前缀，不受影响
        assert normalize_model_key("MiMo-V2.6-Flash") == "mimo-v2.6-flash"

    def test_synonym_table_collapses_raccoon_sn_prefix(self):
        """小浣熊的连字符版本号 / 快照日期收敛到其余渠道的写法。

        `sn-` 前缀由 `_strip_noise` 通用剥掉（不依赖本表），这里验证剩下的
        「版本号用连字符（`5-3`）而非点号（`5.3`）」与快照日期两种异名。
        其中 `sn-deepseek-v4-1-flash-1017` 的 `1017` 是**快照日期**、不是模型
        身份——它就是 DeepSeek V4.1 Flash 本身（与 CodeArts 同倍率 0.18x），
        故收敛到 `deepseek-v4.1-flash` 而不是带 `-1017` 的键。
        """
        assert normalize_model_key("sn-glm-5-3") == "glm-5.3"
        assert normalize_model_key("sn-glm-5-3") == normalize_model_key("glm-5.3")
        assert display_model_name("sn-glm-5-3") == "GLM 5.3"
        assert normalize_model_key("sn-sensenova-6-8-flash") == "sensenova-6.8-flash"
        # 快照日期不是身份：1017 档收敛到不带日期的规范键。点号 / 连字符两种
        # 写法都收敛（1017 曾只登记连字符写法，带点写法会漏一条对外条目）。
        assert normalize_model_key("sn-deepseek-v4-1-flash-1017") == \
            "deepseek-v4.1-flash"
        assert normalize_model_key("deepseek-v4.1-flash-1017") == \
            normalize_model_key("deepseek-v4-1-flash-1017")
        assert normalize_model_key("sn-deepseek-v4.1-flash-1017") == \
            "deepseek-v4.1-flash"
        assert display_model_name("deepseek-v4.1-flash-1017") == \
            "DeepSeek V4.1 Flash"
        assert display_model_name("sn-deepseek-v4-1-flash-1017") == \
            "DeepSeek V4.1 Flash"
        # 收敛后与 CodeArts 的同名模型是同一键（合并成一条对外条目）
        assert normalize_model_key("sn-deepseek-v4-1-flash-1017") == \
            normalize_model_key("deepseek-v4.1-flash")

    def test_synonym_table_collapses_deepseek_1214_snapshot(self):
        """`1214` 与 `1017` 同属快照日尾缀：小浣熊 / Zen 的 1214 档就是 V4.1 Flash。

        上游目录（2026-12-16 快照）：小浣熊挂 `sn-deepseek-v4-1-flash-1214`，
        Zen 免费档名 `DeepSeek V4.1 Flash 1214 Free`。点号与连字符两种写法都
        登记，归一键与展示名都收敛到 `deepseek-v4.1-flash` / `DeepSeek V4.1 Flash`。
        """
        assert normalize_model_key("deepseek-v4.1-flash-1214") == \
            "deepseek-v4.1-flash"
        assert normalize_model_key("deepseek-v4-1-flash-1214") == \
            "deepseek-v4.1-flash"
        assert normalize_model_key("deepseek-v4.1-flash-1214") == \
            normalize_model_key("deepseek-v4-1-flash-1214")
        assert normalize_model_key("sn-deepseek-v4-1-flash-1214") == \
            "deepseek-v4.1-flash"
        assert normalize_model_key("DeepSeek V4.1 Flash 1214 Free") == \
            "deepseek-v4.1-flash"
        assert display_model_name("deepseek-v4.1-flash-1214") == \
            "DeepSeek V4.1 Flash"
        assert display_model_name("sn-deepseek-v4-1-flash-1214") == \
            "DeepSeek V4.1 Flash"
        # 聚合身份键也一致，跨渠道合并成同一条
        assert aggregation_key("deepseek-v4.1-flash-1214") == \
            aggregation_key("deepseek-v4.1-flash")

    def test_dated_synonym_entries_are_registered_in_both_spellings(self):
        """带快照日期的异名条目必须点号 / 连字符两种写法成对登记。

        `MODEL_SYNONYMS` 的注释声明「点号 / 连字符两种写法都登记」（上游两种
        拼法都在用）。只登记一种时另一种写法不会命中表，归一键带着快照日漏
        出去、对外多出一条同模型条目（`1017` 曾只登记连字符写法，`1214` 两种
        都全）。遍历全表防回归：任一带日期的条目缺对称写法，本用例即失败。
        """
        dated = [alias for alias in MODEL_SYNONYMS
                 if re.search(r"-\d{4}$", alias)]
        # 至少覆盖已知的 1017 / 1214 两个快照档，避免断言空转
        assert {"deepseek-v4-1-flash-1017", "deepseek-v4-1-flash-1214"} <= \
            set(dated)
        for alias in dated:
            version = re.search(r"\d+([.-])\d+", alias)
            assert version is not None, alias
            # 版本号分隔符取反：点号 ↔ 连字符，得到同一模型的另一写法
            swapped = (alias[:version.start()] + version.group(0).replace(
                version.group(1), "-" if version.group(1) == "." else ".")
                + alias[version.end():])
            assert swapped in MODEL_SYNONYMS, (alias, swapped)
            assert MODEL_SYNONYMS[swapped] == MODEL_SYNONYMS[alias]

    def test_raccoon_sn_prefix_is_stripped_generically(self):
        """小浣熊**所有**模型都去 `sn-` 前缀，未登记同义词的也去。

        商汤给托管模型统一加 `sn-`（`sn-kimi-k3`、`sn-qwen4-max`）。前缀是
        厂商命名空间、不是模型身份，故在清洗层通用剥掉——新上架的模型无需
        逐个登记就不会再对外多出 `sn-*` 条目 / 「Sn Xxx」展示名。
        """
        assert normalize_model_key("sn-qwen4-max") == "qwen4-max"
        assert normalize_model_key("sn-qwen4-max") == \
            normalize_model_key("Qwen4-Max")
        assert display_model_name("sn-qwen4-max") == "Qwen4 Max"
        # 未登记同义词的新模型同样剥前缀（大小写都算）
        assert normalize_model_key("sn-future-x-model") == "future-x-model"
        assert normalize_model_key("SN-Future-X-Model") == "future-x-model"
        assert display_model_name("sn-future-x-model") == "Future X Model"
        # 只剥开头的厂商前缀：模型名中间的 `sn-` 不动
        assert normalize_model_key("asn-glm-5-3") == "asn-glm-5-3"

    def test_synonym_display_is_idempotent(self):
        """规范展示名再洗一遍不变（幂等），否则中心层二次清洗会来回横跳。"""
        canonical = display_model_name("DeepSeek-Flash")
        assert display_model_name(canonical) == canonical
        # 规范表的值必须自洽：键与名都能从规范写法本身得出
        for alias, (key, display) in MODEL_SYNONYMS.items():
            assert normalize_model_key(display) == key
            assert normalize_model_key(alias) == key


def test_minimax_code_short_name_collapses_to_vendor_prefixed_key():
    """桌面端短名 `M3.1-Flash` 与其余渠道 `MiniMax-M3.1-Flash` 是同一模型。

    只收敛短名（m3.1-flash / m3 / m4），全名本身不动；旧短 id 仍要能路由，
    故 `synonym_aliases_for` 要能反查回去。
    """
    assert normalize_model_key("M3.1-Flash") == "minimax-m3.1-flash"
    assert normalize_model_key("M3.1-Flash") == \
        normalize_model_key("MiniMax-M3.1-Flash")
    assert normalize_model_key("M3") == "minimax-m3"
    assert normalize_model_key("M4") == "minimax-m4"
    assert display_model_name("M3.1-Flash") == "MiniMax M3.1 Flash"
    # 收敛前的对外 id 仍要登记为别名，否则存量客户端立刻 400
    assert synonym_aliases_for("minimax-m3.1-flash") == {"m3.1-flash"}
    assert synonym_aliases_for("minimax-m3") == {"m3"}
    assert synonym_aliases_for("minimax-m4") == {"m4"}
    assert synonym_aliases_for("deepseek-v4.1-flash") == {
        "deepseek-flash", "deepseek-v4-1-flash-1017",
        "deepseek-v4.1-flash-1017", "deepseek-v4-1-flash-1214",
        "deepseek-v4.1-flash-1214"}
    assert synonym_aliases_for("qwen3.8-max") == frozenset()
