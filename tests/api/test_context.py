"""上下文压缩（`src/engine/compress.py` + `src/api/context.py`）。

纯函数直测为主：估算口径、按上限裁剪、system 保留、tool_calls 成组、
单条超限截断。末尾两节覆盖「按渠道查窗口 + 压缩闭包」与 executor 选号后
接线（窗口按实际服务渠道取值，不再跨渠道取 min）。
"""

from __future__ import annotations

import json

import pytest

from src.api.context import (
    CALIBRATION_MAX,
    CALIBRATION_MIN,
    build_context_compressor,
    context_window_for,
)
from src.compat.openai.request import ChatRequest
from src.engine.compress import (
    _content_text,
    _content_tokens,
    _truncate_content,
    compress_messages,
    estimate_messages,
    estimate_tokens,
)
from src.provider.base import Model, Usage


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _system(text: str) -> dict:
    return {"role": "system", "content": text}


# --------------------------------------------------------------- token 估算

def test_estimate_tokens_weights_by_character_class():
    assert estimate_tokens("") == 0
    # 中文 1.0 / 数字 0.33 / 其他 0.25（issue #331：原 0.55 对中文低估近 2 倍）
    assert estimate_tokens("中") == 1.0
    assert estimate_tokens("1") == 0.33
    assert estimate_tokens("a") == 0.25
    assert estimate_tokens("中1a") == 1.0 + 0.33 + 0.25


def test_estimate_tokens_covers_fullwidth_and_cjk_punctuation():
    # 3000 段（CJK 标点）与 FF00 段（全角）同样按中文计权
    assert estimate_tokens("、") == 1.0
    assert estimate_tokens("Ａ") == 1.0


def test_estimate_tokens_chinese_and_json_no_longer_underestimate():
    """issue #331 回归：中文句子 / 中文 JSON 不再被系统性低估近 2 倍。"""
    sentence = estimate_tokens("你好，请帮我看一下这段代码有什么问题。")
    assert sentence >= 19.0            # 19 个中文字符，真实约 20 token
    data = estimate_tokens('{"name":"张三","age":30,"city":"北京"}')
    assert data >= 11.0                # 原 9.86 偏低；中文 4 字按 1.0 计


def test_content_text_handles_parts_and_placeholders():
    assert _content_text("x") == "x"
    assert _content_text(None) == ""
    assert _content_text(5) == "5"
    # 非文本 part 不再按固定 100 字符占位：只有能读出正文（text / image_url.url）
    # 的 part 才计入，其余记 0——固定占位会让图片会话永远不触发压缩。
    assert _content_text([{"text": "a"}, "b", {"image": 1}, {"text": 2}]) == "ab"
    # 既不是 dict 也不是 str 的条目直接跳过
    assert _content_text([1, "a"]) == "a"


def test_content_text_counts_image_url_bytes():
    """图片按 base64 正文长度计入，而不是被当成 0 / 固定占位。"""
    url = "data:image/png;base64," + "A" * 1000
    content = [{"type": "text", "text": "看图"},
               {"type": "image_url", "image_url": {"url": url}}]
    assert _content_text(content) == "看图" + url
    # 畸形 image_url（缺 url / url 非字符串）记 0，不抛异常
    assert _content_text([{"type": "image_url", "image_url": {"url": 5}}]) == ""
    assert _content_text([{"type": "image_url"}]) == ""


def test_content_tokens_counts_images_by_length_without_per_char_loop():
    """token 估算对图片按长度一次算完（逐字符会在大 base64 上阻塞事件循环）。

    权重取 `_OTHER_WEIGHT`（base64 只含字母数字 `+/=`），与逐字符加权的偏差
    在纯启发式估算里可忽略；口径仍是「图片计入、不按 0 / 固定占位」。
    """
    url = "data:image/png;base64," + "A" * 1000
    content = [{"type": "text", "text": "看图"},
               {"type": "image_url", "image_url": {"url": url}}]
    assert _content_tokens(content) == pytest.approx(estimate_tokens("看图") + 0.25 * len(url))
    # 与 _message_tokens 的接线：整条消息的估算口径一致
    assert estimate_messages([_user(content)]) == pytest.approx(
        estimate_tokens("看图") + 0.25 * len(url))
    # 畸形 part（缺 url / url 非字符串 / 非 dict / text 非字符串）记 0，不抛异常
    assert _content_tokens([{"type": "image_url", "image_url": {"url": 5}}]) == 0.0
    assert _content_tokens([{"type": "image_url"}]) == 0.0
    assert _content_tokens([{"text": 2}]) == 0.0
    assert _content_tokens([1]) == 0.0
    assert _content_tokens("x") == estimate_tokens("x")
    assert _content_tokens(None) == 0.0
    assert _content_tokens(5) == estimate_tokens("5")


def test_estimate_messages_counts_reasoning_tools_and_ids():
    messages = [{
        "role": "assistant", "content": "a", "reasoning_content": "bb",
        "tool_call_id": "t1",
        "tool_calls": [{"function": {"name": "f", "arguments": "x"}}]}]
    # content 'a' + reasoning 'bb' + name 'f' + args 'x' + tool_call_id 't1'(0.33+0.25)
    expected = 0.25 + 0.5 + 0.25 + 0.25 + 0.58
    assert estimate_messages(messages) == expected


def test_estimate_messages_tolerates_non_dict_tool_calls():
    assert estimate_messages([{"role": "assistant", "tool_calls": [None, 5]}]) == 0


def test_truncate_content_short_is_unchanged():
    assert _truncate_content("short") == "short"
    # part 数组即使总长很短也原样返回（不降级）
    parts = [{"type": "text", "text": "x"}]
    assert _truncate_content(parts) is parts


def test_truncate_content_omits_oversized_json_instead_of_half_json():
    """JSON 截成头+尾会变非法文本，改为整条省略 + 占位说明（含原长度）。"""
    payload = json.dumps({"key": "x" * 10_000})
    out = _truncate_content(payload)
    assert isinstance(out, str)
    assert out.startswith("[内容过长已截断")
    assert "JSON" in out and str(len(payload)) in out
    assert "x" * 100 not in out
    with pytest.raises(json.JSONDecodeError):
        # 占位不是 JSON，但语义明确；核心是不再产出「看起来像 JSON 却解析失败」的半截
        json.loads(out)


def test_truncate_content_omits_oversized_code_fence():
    """围栏代码块截断会断成两截函数体，改为整条省略并标明类型。"""
    code = "```python\n" + "def f():\n    pass\n" * 500 + "```"
    out = _truncate_content(code)
    assert out.startswith("[内容过长已截断")
    assert "代码块" in out and str(len(code)) in out
    assert "def f" not in out
    # `~~~` 围栏同样识别
    tilde = "~~~\n" + "x" * 10_000 + "\n~~~"
    assert "代码块" in _truncate_content(tilde)


def test_truncate_content_malformed_json_falls_back_to_head_tail():
    """本来就解析失败的 `{...` 长文本按普通文本截断，不误判为 JSON。"""
    bad = "{" + "x" * 10_000
    out = _truncate_content(bad)
    assert "内容过长已截断" in out
    assert "字符已省略" in out and "保留头 4000 + 尾 4000 字符" in out
    assert out.startswith("{" + "x" * 10)
    # 普通长文本同样保留头尾并写明省略字符数
    plain = "a" * 9000
    out_plain = _truncate_content(plain)
    assert "字符已省略" in out_plain
    assert str(9000 - 8000) in out_plain


def test_truncate_content_json_recursion_error_falls_back(monkeypatch):
    """深度嵌套 JSON 解析可能抛 RecursionError：不能冒泡成 500，按普通文本截。"""
    def boom(*_args, **_kwargs):
        raise RecursionError("too deep")

    monkeypatch.setattr("src.engine.compress.json.loads", boom)
    out = _truncate_content("[" + "1," * 5000 + "]")
    assert "字符已省略" in out


# --------------------------------------------------------------- 裁剪

def test_compress_messages_estimate_scale_shrinks_budget():
    """usage 校准系数 >1：等价于预算除以它，估算偏低的中文会话会触发裁剪。"""
    messages = [_user("中" * 40), _user("短")]
    assert compress_messages(messages, max_input_tokens=50, reserve_for_output=0,
                             min_keep_messages=1, safety_ratio=1.0) is messages
    trimmed = compress_messages(messages, max_input_tokens=50, reserve_for_output=0,
                                min_keep_messages=1, safety_ratio=1.0,
                                estimate_scale=2.0)
    assert trimmed == [_user("短")]


def test_compress_noop_when_under_limit():
    messages = [_user("hi")]
    assert compress_messages(messages, max_input_tokens=1000) is messages


def test_compress_noop_for_zero_or_negative_limit():
    messages = [_user("x" * 1000)]
    assert compress_messages(messages, max_input_tokens=0) is messages
    assert compress_messages(messages, max_input_tokens=-5) is messages


def test_compress_noop_when_budget_non_positive():
    # safety_ratio 极小 / reserve 很大都可能让预算 ≤ 0 → 不裁剪
    messages = [_user("x" * 100)]
    assert compress_messages(messages, max_input_tokens=10, reserve_for_output=100) is messages


def test_compress_keeps_system_and_recent_drops_oldest():
    messages = [
        _system("sys"),
        _user("old " * 200),
        _user("mid " * 200),
        _user("new"),
    ]
    result = compress_messages(messages, max_input_tokens=200, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    assert result[0] == _system("sys")          # system 永远保留
    assert result[-1] == _user("new")           # 最近一条永远保留
    assert len(result) < len(messages)          # 老消息被丢
    assert _user("old " * 200) not in result


def test_compress_backfill_keeps_older_small_message_when_it_fits():
    # 最近一条很大但不至于超限，前面有一条小消息也应能留下
    messages = [_user("small"), _user("x" * 40)]
    result = compress_messages(messages, max_input_tokens=20, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    assert result == messages                    # 两条都在预算内 → 原样
    tighter = compress_messages(messages, max_input_tokens=11, reserve_for_output=0,
                                min_keep_messages=1, safety_ratio=1.0)
    assert tighter == [_user("x" * 40)]          # 只能容下最近一条


def test_compress_keeps_only_contiguous_suffix():
    """保留集合不许带洞：跳过装不下的大消息去捞更老的小消息，前缀就复用不了。"""
    messages = [_user("small"), _user("b" * 400), _user("new")]
    result = compress_messages(messages, max_input_tokens=8, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    # 装不下 "b"*400 就停：更老的 "small" 不再被捞进来
    assert result == [_user("new")]


def test_compress_keeps_at_least_min_keep_messages_even_when_over_budget():
    messages = [_user("a" * 100), _user("b" * 100), _user("c" * 100)]
    result = compress_messages(messages, max_input_tokens=1, reserve_for_output=0,
                               min_keep_messages=2, safety_ratio=1.0)
    # 最近两条无条件保留（哪怕超预算），最老一条被丢
    assert result == messages[-2:]


def test_compress_keeps_tool_calls_and_results_together():
    messages = [
        _user("old " * 300),
        {"role": "assistant", "tool_calls": [
            {"id": "t1", "function": {"name": "f", "arguments": ""}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "res"},
        _user("new"),
    ]
    result = compress_messages(messages, max_input_tokens=60, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    # assistant(tool_calls) 与其 tool 结果要么都在、要么都不在
    has_call = any(m.get("tool_calls") for m in result)
    has_result = any(m.get("role") == "tool" for m in result)
    assert has_call == has_result


def test_compress_truncates_oversized_single_message():
    huge = "x" * 100_000
    result = compress_messages([_system("s"), _user(huge)],
                               max_input_tokens=200, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    # 单条自己就超限：内容被截断并带标记，而不是整条丢
    body = result[-1]["content"]
    assert len(body) < len(huge)
    assert "内容过长已截断" in body


def test_compress_truncates_part_array_content():
    huge_parts = [{"type": "text", "text": "x" * 100_000}]
    result = compress_messages([_user(huge_parts)],
                               max_input_tokens=200, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    assert isinstance(result[-1]["content"], str)
    assert "内容过长已截断" in result[-1]["content"]


def test_compress_never_truncates_image_parts():
    """含图片的 content 不截断：截 base64 只会得到无效 data URL，
    上游照样 400；原样保留交给上游裁决。"""
    url = "data:image/png;base64," + "A" * 100_000
    parts = [{"type": "text", "text": "看图"},
             {"type": "image_url", "image_url": {"url": url}}]
    result = compress_messages([_user(parts)],
                               max_input_tokens=200, reserve_for_output=0,
                               min_keep_messages=1, safety_ratio=1.0)
    assert result[-1]["content"] is parts


def test_image_part_counts_toward_budget():
    """图片按 base64 正文长度计入估算：大图必须能触发压缩，而不是被当成 0。"""
    url = "data:image/png;base64," + "A" * 100_000
    messages = [_system("s"), _user([{"type": "image_url",
                                      "image_url": {"url": url}}])]
    assert estimate_messages(messages) > estimate_messages([_system("s")])


# --------------------------------------------------------- 目录查上限 / 接线

class _CacheStub:
    """model_list_cache / model_aliases 的最小替身（与 Services 同形状）。"""

    def __init__(self, cache=None, aliases=None):
        self.model_list_cache = cache or {}
        self.model_aliases = aliases or {}


class _SettingsStub:
    def __init__(self, *, enabled=True, reserve=0, min_keep=4, ratio=1.0,
                 prefix_debug=False, sticky=True, tool_compress=False,
                 tool_max_chars=8000):
        self.context_compress_enabled = enabled
        self.context_compress_reserve_tokens = reserve
        self.context_compress_min_keep_messages = min_keep
        self.context_compress_safety_ratio = ratio
        self.context_compress_sticky_enabled = sticky
        self.prefix_debug_enabled = prefix_debug
        self.tool_output_compress_enabled = tool_compress
        self.tool_output_compress_max_chars = tool_max_chars


def test_context_window_looks_up_by_normalized_and_raw_name():
    cache = {"codebuddy": {"glm-5.2": Model(id="glm-5.2", max_input_tokens=8000)}}
    aliases = {"codebuddy": {"glm-5.2": "GLM-5.2-raw"}}
    assert context_window_for(cache, aliases, "codebuddy", "glm-5.2") == 8000
    assert context_window_for(cache, aliases, "codebuddy", "glm-5.2@codebuddy") == 8000


def test_context_window_looks_up_by_raw_id_when_alias_points_to_it():
    cache = {"codebuddy": {"glm-5.2-raw": Model(id="x", max_input_tokens=4096)}}
    aliases = {"codebuddy": {"glm-5.2": "glm-5.2-raw"}}
    assert context_window_for(cache, aliases, "codebuddy", "glm-5.2") == 4096


def test_context_window_is_per_provider_not_minimum():
    """B 修订核心：窗口按渠道各自取值，不再跨渠道取 min。

    回归场景：deepseek-v4.1-flash 挂 qoder（180K，经同义词归一并入）与
    codebuddy（1M）；min 口径会把 codebuddy 的会话按 180K 反复误裁，前缀
    不稳定击穿上游前缀缓存。
    """
    cache = {
        "codebuddy": {"m": Model(id="m", max_input_tokens=1000000)},
        "qoder": {"dfmodel": Model(id="dfmodel", max_input_tokens=180000)}}
    aliases = {"codebuddy": {"m": "m"}, "qoder": {"m": "dfmodel"}}
    assert context_window_for(cache, aliases, "codebuddy", "m") == 1000000
    assert context_window_for(cache, aliases, "qoder", "m") == 180000
    # 未登记该模型的渠道：未知，None（不压缩）
    assert context_window_for(cache, aliases, "trae", "m") is None


def test_context_window_ignores_unknown_and_invalid_values():
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=0),
                           "n": Model(id="n", max_input_tokens=None)}}
    aliases = {"codebuddy": {"m": "m", "n": "n"}}
    assert context_window_for(cache, aliases, "codebuddy", "m") is None
    assert context_window_for(cache, aliases, "codebuddy", "n") is None
    assert context_window_for(cache, aliases, "codebuddy", "missing") is None
    assert context_window_for(cache, aliases, "codebuddy", "") is None


def test_context_window_raises_trae_to_measured_floor():
    """TRAE 声明值严重低估（200K/232K，实测约 1M），压缩预算按实测下限抬。

    回归场景：用户发 30 万 token 上下文，上游本可处理，但按声明值算的压缩
    预算只有 217K → 本地静默压掉真实内容。
    """
    cache = {"trae": {"seed-code-pro-0430": Model(id="x", max_input_tokens=232768),
                      "glm-5.2": Model(id="y", max_input_tokens=200000)}}
    aliases = {"trae": {"seed-code-pro-0430": "seed-code-pro-0430",
                        "glm-5.2": "glm-5.2"}}
    assert context_window_for(cache, aliases, "trae", "seed-code-pro-0430") == 1_048_576
    assert context_window_for(cache, aliases, "trae", "glm-5.2") == 1_048_576


def test_context_window_floor_never_lowers_a_larger_declared_value():
    """下限只抬不压：声明值本来就比实测下限大时，保留声明值。"""
    cache = {"trae": {"big": Model(id="b", max_input_tokens=2_000_000)}}
    assert context_window_for(cache, {"trae": {"big": "big"}}, "trae", "big") == 2_000_000


def test_context_window_floor_is_channel_scoped():
    """抬升只对登记过的渠道生效，不污染其它渠道的预算。"""
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=232768)}}
    assert context_window_for(cache, {"codebuddy": {"m": "m"}},
                              "codebuddy", "m") == 232768


def test_context_window_floor_still_requires_known_model():
    """未知模型不因下限表而被凭空赋予窗口（否则会对未知模型乱压）。"""
    assert context_window_for({"trae": {}}, {"trae": {}}, "trae", "glm-5.2") is None
    assert context_window_for({}, {}, "trae", "glm-5.2") is None


def test_context_window_caps_lingxi_to_measured_ceiling():
    """灵犀声明 1M 但实测 ~14.2w 即 400，压缩预算压到 100K（issue #330）。

    回归场景：上下文 14.2w token 时按声明值算预算 ~992K 永不压缩，请求
    白撞 3 个账号后返回 InvalidArgument 再换渠道。
    """
    cache = {"lingxi": {
        "deepseek-v4.1-flash": Model(id="a", max_input_tokens=1_048_576),
        "doubao_seed_2_1_pro_260628": Model(id="b", max_input_tokens=262144)}}
    aliases = {"lingxi": {"deepseek-v4.1-flash": "deepseek-v4.1-flash",
                          "doubao_seed_2_1_pro_260628": "doubao_seed_2_1_pro_260628"}}
    assert context_window_for(cache, aliases, "lingxi", "deepseek-v4.1-flash") == 100_000
    assert context_window_for(cache, aliases, "lingxi",
                              "doubao_seed_2_1_pro_260628") == 100_000


def test_context_window_ceiling_never_raises_a_smaller_declared_value():
    """上限只压不抬：声明值本来就小于 100K 时保留声明值。"""
    cache = {"lingxi": {"small": Model(id="s", max_input_tokens=32_000)}}
    assert context_window_for(cache, {"lingxi": {"small": "small"}},
                              "lingxi", "small") == 32_000


def test_context_window_ceiling_is_channel_scoped():
    """压制只对登记过的渠道生效，不污染其它渠道的预算。"""
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=1_048_576)}}
    assert context_window_for(cache, {"codebuddy": {"m": "m"}},
                              "codebuddy", "m") == 1_048_576


def test_context_window_ceiling_still_requires_known_model():
    """未知模型不因上限表而被赋予窗口（保持 None → 不压缩）。"""
    assert context_window_for({"lingxi": {}}, {"lingxi": {}},
                              "lingxi", "deepseek-v4.1-flash") is None
    assert context_window_for({}, {}, "lingxi", "deepseek-v4.1-flash") is None
    assert context_window_for(
        {"lingxi": {"m": Model(id="m", max_input_tokens=None)}},
        {"lingxi": {"m": "m"}}, "lingxi", "m") is None


def test_context_window_floor_and_ceiling_together(monkeypatch):
    """同一渠道同时登记下限与上限时：先 min(声明值, 上限) 再 max(..., 下限)。

    构造一个同时出现两表的渠道（先用 ceilings 模拟）：声明 1M 被压到 100K，
    再被 floor 抬到 200K（下限 > 上限时以下限为准，保持「至少敢用下限」语义）。
    """
    from src.api import context as ctx
    monkeypatch.setitem(ctx._CHANNEL_WINDOW_FLOOR, "hybrid", 200_000)
    monkeypatch.setitem(ctx._CHANNEL_WINDOW_CEILING, "hybrid", 100_000)
    cache = {"hybrid": {"m": Model(id="m", max_input_tokens=1_048_576),
                        "low": Model(id="l", max_input_tokens=50_000)}}
    # 声明值 > ceiling：先压到 100K，再抬到 floor 200K
    assert context_window_for(cache, {}, "hybrid", "m") == 200_000
    # 声明值 < ceiling：保持 50K，再抬到 floor 200K
    assert context_window_for(cache, {}, "hybrid", "low") == 200_000


def test_compressor_disabled_is_noop():
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=1)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub(enabled=False))
    payload = {"messages": [_user("x" * 1000)]}
    assert compress("codebuddy", "m", payload) is payload


def test_compressor_skips_when_window_unknown_or_messages_missing():
    compress = build_context_compressor({}, {}, _SettingsStub())
    payload = {"messages": [_user("x")]}
    assert compress("codebuddy", "m", payload) is payload
    # 有上限但 raw 里没有 messages（非 chat 形状）：安全跳过
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=1)}}
    compress2 = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub())
    payload2 = {}
    assert compress2("codebuddy", "m", payload2) is payload2


def test_tool_compression_applies_even_when_context_compression_off():
    """tool 输出压缩与窗口无关：上下文压缩关闭时也要生效（省 token 不复用裁剪）。"""
    noisy = {"role": "tool", "content": "\x1b[31mfatal\x1b[0m\n" * 200}
    payload = {"messages": [_user("hi"), noisy]}
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True,
                              tool_max_chars=100))

    out = compress("codebuddy", "m", payload)

    assert out is not payload
    assert "\x1b[" not in out["messages"][1]["content"]
    assert "fatal" in out["messages"][1]["content"]
    # 入参不被修改
    assert "\x1b[" in noisy["content"]


def test_tool_compression_off_keeps_payload_identity():
    noisy = {"role": "tool", "content": "fatal\n" * 200}
    payload = {"messages": [noisy]}
    compress = build_context_compressor({}, {}, _SettingsStub())
    assert compress("codebuddy", "m", payload) is payload


def test_tool_compression_noop_when_under_threshold():
    """开关打开但 tool 结果没超阈值：零拷贝返回（不能为此重建 payload）。"""
    payload = {"messages": [{"role": "tool", "content": "ok"}]}
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True, tool_max_chars=100))
    assert compress("codebuddy", "m", payload) is payload


def test_tool_compression_ignores_non_list_messages():
    payload = {"messages": "not-a-list"}
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True))
    assert compress("codebuddy", "m", payload) is payload


def test_compressor_under_budget_is_noop():
    messages = [_user("short")]
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=100000)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub())
    payload = {"messages": messages}
    assert compress("codebuddy", "m", payload) is payload


def test_compressor_chinese_history_triggers_with_calibrated_window():
    """issue #331 场景：中文为主的长会话按校准后的预算被裁剪，而不是漏压。"""
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=200)}}
    settings = _SettingsStub(min_keep=1, ratio=1.0, reserve=0)
    base = build_context_compressor(cache, {"codebuddy": {"m": "m"}}, settings)
    # 旧权重 0.55 时 150 字仅 82.5 token，未超 200 → 漏压；按 1.0 后 150 token
    # 仍装得下，只有超出窗口的才触发：构造 250 字 → 触发并只留最新一条。
    messages = [_user("中" * 250), _user("最新问题")]
    out = base("codebuddy", "m", {"messages": messages})
    assert out["messages"] == [_user("最新问题")]
    # 刚好低于窗口的历史（150 token < 200）无校准原样发；校准 2.0 时预算
    # 减半（100）→ 触发裁剪。
    borderline = [_user("中" * 150), _user("短")]
    assert base("codebuddy", "m", {"messages": borderline}) is not None
    payload = {"messages": borderline}
    assert base("codebuddy", "m", payload) is payload
    calibrated = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, settings,
        calibration=lambda _p, _m: 2.0)
    assert calibrated("codebuddy", "m", payload)["messages"] == [_user("短")]


def test_compressor_calibration_failures_and_bounds_fall_back_to_one():
    """校准取值器异常 / 非正 / 非有限 → 1.0；越界 → 钳到 [0.8, 2.0]。"""
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=100)}}
    settings = _SettingsStub(min_keep=1, ratio=1.0, reserve=0)
    messages = [_user("中" * 90), _user("短")]
    baseline = build_context_compressor(cache, {"codebuddy": {"m": "m"}}, settings)

    def boom(_p, _m):
        raise RuntimeError("calibration down")

    for bad in (boom, lambda _p, _m: float("nan"),
                lambda _p, _m: float("inf"), lambda _p, _m: 0.0,
                lambda _p, _m: -1.0):
        compress = build_context_compressor(
            cache, {"codebuddy": {"m": "m"}}, settings, calibration=bad)
        assert compress("codebuddy", "m", {"messages": messages}) == baseline(
            "codebuddy", "m", {"messages": messages})

    # 钳制：>2 与 <0.8 被收进 [0.8, 2.0]，等价于按边界值计算
    for raw, bound in ((100.0, CALIBRATION_MAX), (0.01, CALIBRATION_MIN)):
        clamped = build_context_compressor(
            cache, {"codebuddy": {"m": "m"}}, settings,
            calibration=lambda _p, _m, b=bound: b)
        extreme = build_context_compressor(
            cache, {"codebuddy": {"m": "m"}}, settings,
            calibration=lambda _p, _m, v=raw: v)
        payload = {"messages": messages}
        assert extreme("codebuddy", "m", payload) == clamped(
            "codebuddy", "m", payload)


def test_compressor_uses_per_channel_window_and_returns_fresh_payload():
    """同一 payload 按渠道压出不同结果，且不原地改入参（换号重压契约）。"""
    messages = [_user("old " * 500), _user("new")]
    cache = {
        "codebuddy": {"m": Model(id="m", max_input_tokens=100000)},
        "qoder": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}, "qoder": {"m": "m"}},
        _SettingsStub(min_keep=1))
    payload = {"messages": messages, "model": "m"}
    # 大窗口渠道：未超限，原样
    assert compress("codebuddy", "m", payload) is payload
    # 小窗口渠道：裁剪；入参 payload/messages 均未被改（可再压一次）
    out = compress("qoder", "m", payload)
    assert out is not payload
    assert out["messages"] == [_user("new")]
    assert payload["messages"] is messages
    assert compress("qoder", "m", payload)["messages"] == [_user("new")]


# ------------------------------------------------------------- executor 接线

class _FakeCredentials:
    provider = "codebuddy"

    # `model` 由 `Executor._new_scope` 传入（账号级模型白名单收窄）；本替身不
    # 模拟白名单，一律返回同一条候选。
    def candidates(self, providers=None, *, selectable_only=False, model=None):
        from src.engine.scheduler import Candidate

        return [Candidate(credential_id="c1", provider=self.provider)]

    def provider_of(self, credential_id):
        return self.provider

    def credential_data(self, credential_id):
        return {"accessToken": "a"}

    def save_success(self, credential_id, *, model=None):
        pass


class _Scheduler:
    def select(self, candidates, tried, now, *, cost_ranks=None,
                 latency_ranks=None):
        # cost_ranks / latency_ranks：executor 的成本档/延迟档注入位，本用例不比较。
        for candidate in candidates:
            if candidate.credential_id not in tried:
                return candidate.credential_id
        return None

    def should_rotate(self, tried):
        return False


def _big_request():
    messages = [_user("old " * 500), _user("new")]
    return ChatRequest(model="m", messages=messages, stream=True,
                       raw={"messages": messages})


# --------------------------------------------------------- 粘性裁剪（默认开）

def test_sticky_compressor_keeps_prefix_across_turns():
    """追加消息后前缀不变——这才是上游缓存能命中的前提。"""
    cache = {"qoder": {"m": Model(id="m", max_input_tokens=400)}}
    compress = build_context_compressor(
        cache, {"qoder": {"m": "m"}}, _SettingsStub(min_keep=1, ratio=1.0, reserve=0))
    history = [_user(f"{index}-" + "x" * 400) for index in range(20)]
    first = compress("qoder", "m", {"messages": history})["messages"]
    second = compress("qoder", "m", {"messages": [*history, _user("next")]})["messages"]
    assert second[:len(first)] == first
    assert len(second) == len(first) + 1


def test_non_sticky_compressor_rewrites_prefix_every_turn():
    """对照：关掉粘性就是旧行为——每轮窗口边界都跟着新消息前移。"""
    cache = {"qoder": {"m": Model(id="m", max_input_tokens=400)}}
    compress = build_context_compressor(
        cache, {"qoder": {"m": "m"}},
        _SettingsStub(min_keep=1, ratio=1.0, reserve=0, sticky=False))
    history = [_user(f"{index}-" + "x" * 400) for index in range(20)]
    first = compress("qoder", "m", {"messages": history})["messages"]
    second = compress("qoder", "m",
                      {"messages": [*history, _user("y" * 400)]})["messages"]
    assert second[:len(first)] != first


# ------------------------------------------------------------- executor 接线


@pytest.mark.asyncio
async def test_executor_compresses_after_pick_with_provider_window():
    """executor 在选号后按该渠道窗口压缩，上游收到的是压缩后的载荷。"""
    from src.engine.executor import Executor, ExecutorDeps
    from src.provider.base import Event, EventKind

    seen = []

    class Provider:
        id = "codebuddy"

        async def stream_chat(self, credential_data, payload, model):
            seen.append(payload)
            yield Event(kind=EventKind.CONTENT, content="ok")

    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub(min_keep=1))
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Provider()}, credentials=_FakeCredentials(),
        scheduler=_Scheduler(), context_compress=compress))
    request = _big_request()
    async for _frame in executor.stream(request, username="alice"):
        pass
    assert len(seen) == 1
    assert seen[0]["messages"] == [_user("new")]
    # 请求原文未被改：affinity 指纹与后续换号重压都读它
    assert request.raw["messages"] == [_user("old " * 500), _user("new")]


@pytest.mark.asyncio
async def test_executor_without_compressor_sends_raw_payload():
    """未装配压缩（老调用方/测试）：原样转发。"""
    from src.engine.executor import Executor, ExecutorDeps
    from src.provider.base import Event, EventKind

    seen = []

    class Provider:
        id = "codebuddy"

        async def stream_chat(self, credential_data, payload, model):
            seen.append(payload)
            yield Event(kind=EventKind.CONTENT, content="ok")

    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Provider()}, credentials=_FakeCredentials(),
        scheduler=_Scheduler()))
    request = _big_request()
    async for _frame in executor.stream(request, username="alice"):
        pass
    # 未压缩时上游收到的就是原文 messages（_with_model 只补 model 键的浅拷）
    assert seen[0]["messages"] is request.raw["messages"]


# ------------------------------------------------------------ 前缀诊断接线

def test_compressor_logs_trim_when_prefix_debug_enabled(caplog):
    """压缩每轮裁一条 = 前缀边界每轮前移：诊断开启时必须留下证据。"""
    messages = [_user("old " * 500), _user("new")]
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub(min_keep=1, prefix_debug=True))
    with caplog.at_level("INFO"):
        compress("codebuddy", "m", {"messages": messages})
    lines = [line for line in caplog.text.splitlines() if "前缀诊断·压缩" in line]
    assert len(lines) == 1
    assert "provider=codebuddy" in lines[0]
    assert "window=50" in lines[0]
    assert "messages=2→1" in lines[0]


def test_compressor_logs_nothing_when_prefix_debug_disabled(caplog):
    messages = [_user("old " * 500), _user("new")]
    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub(min_keep=1))
    with caplog.at_level("INFO"):
        compress("codebuddy", "m", {"messages": messages})
    assert "前缀诊断" not in caplog.text


@pytest.mark.asyncio
async def test_executor_reports_prefix_after_compression():
    """诊断报告的是**发往上游**的那份载荷（压缩后），不是客户端原文。"""
    from src.engine.executor import Executor, ExecutorDeps
    from src.provider.base import Event, EventKind

    reports = []

    class Provider:
        id = "codebuddy"

        async def stream_chat(self, credential_data, payload, model):
            yield Event(kind=EventKind.CONTENT, content="ok")

    cache = {"codebuddy": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"codebuddy": {"m": "m"}}, _SettingsStub(min_keep=1))
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Provider()}, credentials=_FakeCredentials(),
        scheduler=_Scheduler(), context_compress=compress,
        prefix_debug=lambda *args: reports.append(args)))
    async for _frame in executor.stream(_big_request(), username="alice"):
        pass
    assert len(reports) == 1
    credential_id, provider_id, model, payload = reports[0]
    assert (credential_id, provider_id, model) == ("c1", "codebuddy", "m")
    assert payload["messages"] == [_user("new")]


@pytest.mark.asyncio
async def test_executor_reports_prefix_on_nonstream_path():
    """非流式聚合路径同样上报（两条主链各一次，不重复报同一轮）。"""
    from src.engine.executor import Executor, ExecutorDeps
    from src.provider.base import Event, EventKind

    reports = []

    class Provider:
        id = "codebuddy"

        async def stream_chat(self, credential_data, payload, model):
            yield Event(kind=EventKind.CONTENT, content="ok")
            yield Event(kind=EventKind.USAGE,
                        usage=Usage(input_tokens=1, output_tokens=1))

    messages = [_user("old " * 500), _user("new")]
    request = ChatRequest(model="m", messages=messages, stream=False,
                          raw={"messages": messages})
    executor = Executor(ExecutorDeps(
        providers={"codebuddy": Provider()}, credentials=_FakeCredentials(),
        scheduler=_Scheduler(), prefix_debug=lambda *args: reports.append(args)))
    await executor.complete(request, username="alice")
    assert len(reports) == 1
    assert reports[0][3]["messages"] is messages


# ------------------------------------------------- 压缩收益计数（P1-13）

def test_compress_counters_grow_when_tool_compression_triggers():
    """开关开 → 触发次数 / 省下的字符都增长（验收口径一）。"""
    from src.api.context import CompressStats

    stats = CompressStats()
    noisy = {"role": "tool", "content": "fatal\n" * 500}
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True, tool_max_chars=100),
        stats=stats)
    out = compress("codebuddy", "m", {"messages": [{"role": "user", "content": "hi"},
                                                   noisy]})

    assert stats.triggers == 1
    assert stats.tool_triggers == 1
    assert stats.context_trims == 0
    # 省下的字符 = 原文长度 − 压后长度（按整份 messages 的字符串 content 计）
    before = len("hi") + len(noisy["content"])
    after = sum(len(m["content"]) for m in out["messages"])
    assert stats.chars_saved == before - after
    assert stats.tokens_saved == int(stats.chars_saved * 0.25)


def test_compress_counters_record_context_trims_separately():
    from src.api.context import CompressStats

    stats = CompressStats()
    messages = [_user("old " * 500), _user("new")]
    cache = {"qoder": {"m": Model(id="m", max_input_tokens=50)}}
    compress = build_context_compressor(
        cache, {"qoder": {"m": "m"}}, _SettingsStub(min_keep=1), stats=stats)
    compress("qoder", "m", {"messages": messages})

    assert stats.context_trims == 1
    assert stats.triggers == 1
    assert stats.tool_triggers == 0
    assert stats.chars_saved == len("old " * 500)


def test_counters_unchanged_tracks_switch_on_without_savings():
    """开关开着但载荷未变（未超阈值 / 未知模型无窗口）→ 只记 unchanged。"""
    from src.api.context import CompressStats

    stats = CompressStats()
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True, tool_max_chars=100),
        stats=stats)
    payload = {"messages": [{"role": "tool", "content": "ok"}]}
    assert compress("codebuddy", "m", payload) is payload

    assert stats.triggers == 0
    assert stats.chars_saved == 0
    assert stats.unchanged == 1


def test_counters_stay_zero_when_both_switches_off():
    """两个开关都关 → 请求体**逐字节**不变且计数器恒 0（验收口径二）。"""
    import json

    from src.api.context import CompressStats

    stats = CompressStats()
    noisy = {"role": "tool", "content": "\x1b[31mfatal\x1b[0m\n" * 500}
    messages = [{"role": "system", "content": "s"}, _user("x" * 9000), noisy]
    payload = {"messages": messages, "model": "m", "stream": True}
    snapshot = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    cache = {"qoder": {"m": Model(id="m", max_input_tokens=50)}}

    compress = build_context_compressor(
        cache, {"qoder": {"m": "m"}}, _SettingsStub(enabled=False), stats=stats)
    out = compress("qoder", "m", payload)

    assert out is payload
    assert json.dumps(out, ensure_ascii=False, sort_keys=True) == snapshot
    assert stats.as_dict() == {"triggers": 0, "tool_triggers": 0, "context_trims": 0,
                               "chars_saved": 0, "tokens_saved": 0, "unchanged": 0}


def test_default_counter_is_the_process_singleton():
    """未显式传 stats 时写进程级单例（生产装配方式），且实例可被重置隔离。"""
    from src.api.context import COMPRESS_STATS

    before = COMPRESS_STATS.unchanged
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True, tool_max_chars=8000))
    compress("codebuddy", "m", {"messages": [{"role": "tool", "content": "ok"}]})
    assert COMPRESS_STATS.unchanged == before + 1


def test_compressor_messages_missing_still_counts_unchanged():
    """没有 messages 键（非 chat 形状）→ 不改载荷，记一次 unchanged。"""
    from src.api.context import CompressStats

    stats = CompressStats()
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True), stats=stats)
    payload: dict = {}
    assert compress("codebuddy", "m", payload) is payload
    assert stats.unchanged == 1


def test_compress_stats_as_dict_exposes_tokens_saved():
    from src.api.context import CompressStats

    stats = CompressStats(chars_saved=8000)
    assert stats.tokens_saved == 2000
    assert stats.as_dict()["tokens_saved"] == 2000


def test_compress_counters_are_bucketed_by_hour():
    """时间窗筛选读小时桶；终身标量仍供 `/metrics`（不被窗口裁剪影响）。"""
    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    stats = CompressStats(clock=lambda: now["t"])
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True, tool_max_chars=100),
        stats=stats)
    noisy = {"role": "tool", "content": "fatal\n" * 500}
    compress("codebuddy", "m", {"messages": [noisy]})
    first_hour = int(now["t"] // 3600) * 3600
    now["t"] += 3600
    compress("codebuddy", "m", {"messages": [noisy]})
    second_hour = first_hour + 3600

    # 两端都不给 → 终身累计
    assert stats.as_dict()["triggers"] == 2
    # [第一个小时, 第二个小时) → 只有第一小时的桶
    windowed = stats.as_dict(since=first_hour, until=second_hour)
    assert windowed["triggers"] == 1
    assert windowed["tool_triggers"] == 1
    assert windowed["chars_saved"] == stats.buckets[first_hour]["chars_saved"]
    assert windowed["tokens_saved"] == int(windowed["chars_saved"] * 0.25)
    # 只给下界（至今）→ 只有第二小时的桶；只给上界 → 只有第一小时
    assert stats.as_dict(since=second_hour)["triggers"] == 1
    assert stats.as_dict(until=second_hour)["triggers"] == 1
    # 半开区间：since 落在桶中间时该桶整桶不计（与 usage_hourly 的 hour_utc 同口径）
    assert stats.as_dict(since=first_hour + 1, until=second_hour)["triggers"] == 0


def test_compress_buckets_prune_beyond_retention_but_lifetime_keeps():
    """超出保留期的小时桶被丢弃；终身累计不倒退（Prometheus counter 语义）。"""
    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    stats = CompressStats(clock=lambda: now["t"])
    compress = build_context_compressor(
        {}, {}, _SettingsStub(enabled=False, tool_compress=True), stats=stats)
    payload = {"messages": [{"role": "tool", "content": "ok"}]}
    compress("codebuddy", "m", payload)
    old_hour = int(now["t"] // 3600) * 3600
    # 同一小时内再调：_pruned_hour 命中，不重复扫描（分支覆盖）
    compress("codebuddy", "m", payload)
    assert stats.buckets[old_hour]["unchanged"] == 2

    now["t"] += 91 * 86400
    compress("codebuddy", "m", payload)
    assert old_hour not in stats.buckets
    assert len(stats.buckets) == 1
    assert stats.as_dict()["unchanged"] == 3
    # 窗口落在被裁掉的小时上 → 0（桶已超出保留期）
    assert stats.as_dict(since=old_hour, until=old_hour + 3600)["unchanged"] == 0


def test_compress_stats_persist_throttles_then_flushes_on_shutdown(tmp_path):
    """落盘首次立即写、间隔内跳过；`flush()` 补写未落盘变化（关机路径）。"""
    import json

    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    path = str(tmp_path / "compress_buckets.json")
    stats = CompressStats(clock=lambda: now["t"], persist_path=path,
                          persist_interval=60.0)
    stats._bump(triggers=1)
    with open(path, encoding="utf-8") as handle:
        assert json.load(handle)["lifetime"]["triggers"] == 1

    now["t"] += 30
    stats._bump(triggers=1)
    with open(path, encoding="utf-8") as handle:
        # 未到间隔：内存是 2，盘上仍是 1
        assert json.load(handle)["lifetime"]["triggers"] == 1
    assert stats.triggers == 2

    stats.flush()
    with open(path, encoding="utf-8") as handle:
        saved = json.load(handle)
    assert saved["version"] == 1
    assert saved["lifetime"]["triggers"] == 2
    assert saved["buckets"][str(int(now["t"] // 3600) * 3600)]["triggers"] == 2
    assert stats._dirty is False

    stats.flush()  # 无变化：空操作，不重写
    assert stats._dirty is False


def test_compress_stats_persist_failure_keeps_dirty_for_retry(tmp_path):
    """写盘失败不抛、不更新节流时刻，下一次变化还会重试。"""
    from src.api.context import CompressStats

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    stats = CompressStats(clock=lambda: 1_700_000_000.0,
                          persist_path=str(blocker / "snap.json"))
    stats._bump(triggers=1)
    assert stats._dirty is True
    assert stats._last_persist_at is None


def test_compress_stats_load_restores_lifetime_and_buckets(tmp_path):
    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    path = str(tmp_path / "compress_buckets.json")
    stats = CompressStats(clock=lambda: now["t"], persist_path=path)
    stats._bump(triggers=2, tool_triggers=2, chars_saved=800)
    restored = CompressStats.load(path, clock=lambda: 1_700_000_100.0)
    assert restored.triggers == 2
    assert restored.chars_saved == 800
    assert restored.buckets == stats.buckets
    assert restored.persist_path == path


def test_compress_stats_retention_days_is_configurable():
    """小时桶保留期跟随配置：默认 45，注入更短的值时旧桶按新窗口裁剪。"""
    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    stats = CompressStats(clock=lambda: now["t"], retention_days=45)
    stats._bump(triggers=1)
    first_hour = int(now["t"] // 3600) * 3600
    now["t"] += 10 * 86400
    stats._bump(triggers=1)                 # 跨小时触发裁剪
    assert first_hour in stats.buckets

    tight = CompressStats(clock=lambda: now["t"], retention_days=5)
    tight.buckets = {first_hour: dict.fromkeys(("triggers",), 1)}
    tight._bump(triggers=1)
    assert first_hour not in tight.buckets


def test_compress_stats_retention_days_follows_hot_reload():
    """保留期现读热更值：管理台改完不必重启，下一次跨小时裁剪即按新值丢桶。"""
    from src.api.context import CompressStats

    now = {"t": 1_700_000_000.0}
    days = {"v": 90}
    stats = CompressStats(clock=lambda: now["t"], retention_days=lambda: days["v"])
    stats._bump(triggers=1)
    first_hour = int(now["t"] // 3600) * 3600

    now["t"] += 60 * 86400
    stats._bump(triggers=1)                # 跨小时触发裁剪；60 天 < 90 天
    assert first_hour in stats.buckets

    days["v"] = 45                         # 热更（45 天 ≤ 60 天）：无需重启
    now["t"] += 3600
    stats._bump(triggers=1)
    assert first_hour not in stats.buckets
