"""CodeArts 上游客户端：聊天流、模型目录、额度与请求错误。"""

from __future__ import annotations

import datetime
import json
import time

import httpx
import pytest

from src.compat.openai.request import InvalidRequest
from src.provider.base import ErrKind, EventKind, UpstreamReloginRequired
from src.provider.codearts import auth as codearts_auth
from src.provider.codearts import events as codearts_events
from src.provider.codearts.client import (
    CREDIT_EXPIRING_WINDOW_SECONDS,
    MAX_IMAGE_BASE64_BYTES,
    CodeArtsClient,
    UpstreamHTTPError,
    _credit_rate,
    _flatten_content,
    _iso_epoch,
    _legacy_blocks,
    _models_from_items,
    _parse_ratio,
    chat_headers,
    derive_chat_id,
    image_base64_bytes,
    new_chat_id,
    parse_credits,
    parse_web_credits,
    prepare_body,
    request_path,
    sdk_date,
    short_headers,
    validate_image_size,
)
from tests.helpers.http import sse_text as _sse
from tests.provider.codearts._support import client as _client
from tests.provider.codearts._support import cred as _cred
from tests.provider.codearts._support import jwk as _jwk
from tests.provider.codearts._support import token_response as _token_response


def test_client_sdk_date_and_chat_id():
    assert sdk_date(0) == "19700101T000000Z"
    assert len(sdk_date()) == 16 and sdk_date().endswith("Z")
    assert len(new_chat_id()) == 32
    int(new_chat_id(), 16)

def test_client_derive_chat_id_stable_and_fallback():
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    assert derive_chat_id(payload) == derive_chat_id(payload)
    assert len(derive_chat_id(payload)) == 32
    cyclic: list = []
    cyclic.append(cyclic)                              # 不可序列化 → 退回随机
    assert len(derive_chat_id({"messages": cyclic})) == 32

def test_client_request_path_and_headers():
    assert request_path("https://h/v1/model/builtin?b=2&a=1") == (
        "/v1/model/builtin", "b=2&a=1")
    assert request_path("") == ("/", "")
    assert chat_headers(_cred(), trace_id="t")["x-auth-token"] == "TOK"
    assert short_headers("PromptCenter")["Agent-Type"] == "PromptCenter"
    assert "Agent-Type" not in short_headers()

def test_client_prepare_body_v2_and_legacy():
    messages = [{"role": "user", "content": "hi"}]
    body = prepare_body({"messages": messages, "stream": False, "temperature": 0.5,
                         "unknown": 1}, "m", chat_id="c")
    assert body["stream"] is True and body["model"] == "m"
    assert body["chat_id"] == "c" and body["prompt_cache_key"] == "c"
    assert body["tool_stream"] is True and body["temperature"] == 0.5
    # 透传为默认：只有必须改写的键被拦，未知键也照发（上游是 OpenAI 形状，
    # 白名单会把上游支持的字段静默丢掉）
    assert body["unknown"] == 1
    body["messages"][0]["content"] = "changed"          # 深拷贝
    assert messages[0]["content"] == "hi"

    legacy = prepare_body({"messages": messages}, "m", chat_id="c", legacy=True,
                          user_id="u")
    assert legacy["task"] == "chat" and legacy["user_id"] == "u"
    assert legacy["messages"][0] == {"type": "text", "text": "hi"}
    assert "user_id" not in prepare_body({"messages": []}, "m", chat_id="c",
                                         legacy=True)


def test_client_prepare_body_normalizes_developer_role():
    """`developer` 角色归一为 `system`：上游只认 system/user/assistant/tool。

    不归一的话上游 400 `InferHub.001001044.400 Message role cannot empty`
    （实测 2026-11-17 同一报文在三条凭证上各拒一次，请求整条失败）。归一必须
    作用在深拷贝上：引擎持有的原始 payload 可能还要复用。
    """
    payload = {"messages": [{"role": "developer", "content": "sys"},
                            {"role": "user", "content": "hi"}]}
    body = prepare_body(payload, "m", chat_id="c")
    assert body["messages"][0]["role"] == "system"
    assert payload["messages"][0]["role"] == "developer"
    # legacy 是内容块形状（无 role 字段），角色只作为文本前缀保留
    legacy = prepare_body({"messages": [{"role": "developer", "content": "sys"}]},
                          "m", chat_id="c", legacy=True)
    assert legacy["messages"] == [{"type": "text", "text": "developer: sys"}]


def test_client_prepare_body_forwards_sampling_and_usage_fields():
    """v2 不再用白名单：采样 / 工具 / 用量相关字段必须原样到达上游。"""
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "max_completion_tokens": 64,
        "top_p": 0.9,
        "top_k": 20,
        "seed": 7,
        "parallel_tool_calls": False,
        "stream_options": {"include_usage": True},
        "model": "被解析后的模型名",
        "chat_id": "不应透传",
    }
    body = prepare_body(payload, "resolved", chat_id="derived")
    assert body["max_completion_tokens"] == 64
    assert body["top_p"] == 0.9
    assert body["top_k"] == 20 and body["seed"] == 7
    assert body["parallel_tool_calls"] is False
    assert body["stream_options"] == {"include_usage": True}
    # 必须改写的键由本渠道决定，下游同名字段不得覆盖
    assert body["model"] == "resolved"
    assert body["chat_id"] == "derived" and body["prompt_cache_key"] == "derived"

def test_client_prepare_body_clamps_output_tokens():
    """输出上限按渠道夹取到 65536（目录里 11 个模型全是这个上限）。

    下游只校验全局 `MAX_OUTPUT_TOKENS = 4_000_000`，原样透传会让客户端给
    384000 的请求被上游确定性拒收，进而被判「参数无效」跳过整条渠道。
    """
    from src.provider.codearts.client import MAX_OUTPUT_TOKENS

    assert MAX_OUTPUT_TOKENS == 65536
    body = prepare_body({"messages": [], "max_tokens": 384_000,
                         "max_completion_tokens": 1_000_000}, "m", chat_id="c")
    assert body["max_tokens"] == 65536
    assert body["max_completion_tokens"] == 65536
    # 上限以下原样保留
    body = prepare_body({"messages": [], "max_tokens": 4096,
                         "max_completion_tokens": 512}, "m", chat_id="c")
    assert body["max_tokens"] == 4096
    assert body["max_completion_tokens"] == 512
    # 非 int（bool / str / None）不动：交给上游裁决，本层只挡已知上限
    body = prepare_body({"messages": [], "max_tokens": True,
                         "max_completion_tokens": "x"}, "m", chat_id="c")
    assert body["max_tokens"] is True
    assert body["max_completion_tokens"] == "x"
    # legacy 形状不夹取（不是 OpenAI 载荷，没有这两个键的语义）
    legacy = prepare_body({"messages": [], "max_tokens": 384_000}, "m",
                          chat_id="c", legacy=True)
    assert "max_tokens" not in legacy


def test_client_legacy_blocks_and_flatten():
    assert _legacy_blocks("nope") == []
    blocks = _legacy_blocks([
        "junk",
        {"role": "assistant", "content": [{"text": "a"}, {"text": "b"}, "x"]},
        {"role": "user", "content": ""},
        {"role": "user", "content": "hi"},
    ])
    assert blocks == [{"type": "text", "text": "assistant: ab"},
                      {"type": "text", "text": "hi"}]
    assert _flatten_content("s") == "s"
    assert _flatten_content(1) == ""
    assert _flatten_content([None, {"text": 2}, {"text": "z"}]) == "z"
    assert _flatten_content([{"text": ""}]) == ""
    assert _flatten_content(None) == ""

def test_client_models_from_items_and_helpers():
    assert _models_from_items("nope") == []
    # credit[].ratio_display → credit_rate；无 credit 的条目 → None（不猜）。
    models = _models_from_items([
        "junk", {},
        {"model_id": "a", "model_name": "A", "contextWindow": 8000, "maxTokens": 100,
         "credit": [{"ratio_display": "0.7x", "ratio": "0.05"}]},
        {"modelId": "b", "display_name": "B", "max_input_tokens": 900},
    ])
    assert [m.id for m in models] == ["a", "b"]
    assert models[0].credit_rate == 0.7 and models[0].max_input_tokens == 8000
    assert models[0].max_output_tokens == 100
    assert models[1].credit_rate is None          # 无 credit → 不猜
    none_models = _models_from_items([
        {"model_id": "c", "name": 5, "context_window": True, "max_tokens": -1}])
    assert none_models[0].name == "c" and none_models[0].credit_rate is None
    assert none_models[0].max_input_tokens is None
    assert none_models[0].max_output_tokens is None

def test_client_models_snapshot_id_maps_to_generic_display_name():
    """快照日 id（`-1017`）只改展示名，raw id 保持上游那条。

    实测 2026-11-30：CodeArts 内置目录只挂 `deepseek-v4.1-flash-1017`
    （`DeepSeek-V4.1-Flash-1017`），其余渠道都叫 `deepseek-v4.1-flash`。展示名
    是跨渠道合并键，不收就会对外多出一条、并把同一模型拆成两套统计；raw id
    是请求 key，改了上游 404，故必须原样保留。
    分隔符两种写法（`v4.1` / `v4-1`）都命中同一条。
    """
    models = _models_from_items([
        {"model_id": "deepseek-v4.1-flash-1017",
         "model_name": "DeepSeek-V4.1-Flash-1017"},
        {"id": "deepseek-v4-1-flash-1017"},
        # 未登记的 id 原样透传上游名
        {"model_id": "glm-5.3", "model_name": "GLM-5.3"},
    ])
    assert [m.id for m in models] == ["deepseek-v4.1-flash-1017",
                                      "deepseek-v4-1-flash-1017", "glm-5.3"]
    assert [m.name for m in models] == ["DeepSeek V4.1 Flash",
                                        "DeepSeek V4.1 Flash", "GLM-5.3"]

def test_client_credit_rate_and_ratio_parsing():
    # 多档取首条；缺 ratio_display 时继续找下一个可解析项
    assert _credit_rate([{"ratio": "0.05"}, {"ratio_display": "0.32x"}]) == 0.32
    assert _credit_rate([{"ratio_display": "0.7x"}]) == 0.7
    assert _credit_rate([1]) is None              # 非 dict 档位跳过
    assert _credit_rate("nope") is None
    assert _credit_rate([]) is None
    # 时段档（off_peak）是折扣价，不是模型常规价：即使排在前面也必须跳过。
    # 实测形状来自 2026-11-04 codearts 模型目录（0.18x 常规 / 0.09x 错峰）。
    assert _credit_rate([
        {"time_slot_id": "off_peak", "ratio_display": "0.09x",
         "before_display_ratio": "0.18x"},
        {"time_slot_id": "default", "ratio_display": "0.18x"},
    ]) == 0.18
    # 只有时段档 → 不猜（错峰若出现 x0，绝不能当成永久免费）
    assert _credit_rate([{"time_slot_id": "off_peak", "ratio_display": "0x"}]) is None
    # 常规档的三种写法（缺字段 / 空串 / "default"）都认
    assert _credit_rate([{"time_slot_id": "", "ratio_display": "0.7x"}]) == 0.7
    assert _credit_rate([{"time_slot_id": None, "ratio_display": "0.7x"}]) == 0.7
    # 畸形 time_slot_id（非字符串）同样按「非默认档」丢弃，不落回猜值
    assert _credit_rate([{"time_slot_id": {"x": 1}, "ratio_display": "0.7x"},
                         {"time_slot_id": "default", "ratio_display": "0.5x"}]) == 0.5
    # 纯数字 / 无 x 后缀 / 布尔 / 非数字串 / 非法小数
    assert _parse_ratio("0.7") == 0.7
    assert _parse_ratio(0.5) == 0.5
    assert _parse_ratio("1.25x") == 1.25
    assert _parse_ratio(True) is None
    assert _parse_ratio("x0.7") is None
    assert _parse_ratio("0.7.1") is None
    assert _parse_ratio(None) is None

def test_client_parse_credits_real_shape():
    """积分账解析（2026-10-15 实测形状）：合计项进 remaining/total，分项进 packages。

    单位是积分本身，**不做 token 折算**——上游数值已是积分，套错单位会把
    13500 积分显示成 1.35。这是本渠道唯一的额度来源。
    """
    noon = 1_780_300_800
    data = {
        "metrics": [
            {"name": "usageDataChatMessages", "value": -1, "show": False},
            {"name": "usageTokenChatMessages", "value": 0,
             "usage_token_num": 3109, "package_token_amount": 1, "show": True},
            {"name": "usageTotalPackageCredit", "value": 0,
             "package_credit_amount": 13500.0, "package_credit_used": 1.28,
             "package_credit_remain": 13498.72, "show": True},
            {"name": "usageBasicPackageCredit", "value": 0,
             "package_credit_amount": 500.0, "package_credit_used": 0.0,
             "package_credit_remain": 500.0, "show": True},
            {"name": "usageOnDemandPackageCredit", "value": 0,
             "package_credit_amount": 0.0, "package_credit_used": 0.0,
             "package_credit_remain": 0.0, "show": True},
            {"name": "usageBonusPackageCredit", "value": 0,
             "package_credit_amount": 13000.0, "package_credit_used": 1.28,
             "package_credit_remain": 12998.72,
             "package_credit_expiring_amount": 496.9, "show": True},
        ],
        "start_date": "2026-10-01", "end_date": "2026-11-02",
        "package": {"package_name_cn": "体验版", "is_credit_package": True},
    }
    quota = parse_credits(data, now=noon)
    assert quota.probe_failed is False
    assert quota.remaining == pytest.approx(13498.72)   # 积分原值，不折 token
    assert quota.total == pytest.approx(13500.0)
    assert quota.probed_at == noon
    # 到期日只作套餐展示（cycle_end）；**不进阶梯**——上游自己给的「7 天内
    # 到期量」远小于余额，证明 end_date 不是逐笔积分的作废时刻。
    end = time.localtime(quota.cycle_end)
    assert (end.tm_year, end.tm_mon, end.tm_mday, end.tm_hour) == (2026, 11, 2, 0)
    assert quota.expiry_ladder == [
        (noon + CREDIT_EXPIRING_WINDOW_SECONDS, pytest.approx(496.9))]
    # 分项包带中文名与共用到期日；合计项本身不进 packages（否则重复计数）
    assert [p["name"] for p in quota.packages] == ["基础积分", "按需积分", "福利积分"]
    assert quota.packages[0] == {"name": "基础积分", "total": 500.0, "used": 0.0,
                                 "end": quota.cycle_end, "expiring": None}
    # 福利积分的「7 天内到期量」原样透传：它证明 end_date 不是每一笔的到期日
    assert quota.packages[2]["expiring"] == pytest.approx(496.9)
    assert quota.packages[2]["end"] == quota.cycle_end
    # token 量级的 metric（usageTokenChatMessages）没有 credit 字段 → 不进 packages
    assert all(p["name"] != "usageTokenChatMessages" for p in quota.packages)


def test_client_parse_credits_unknown_and_edge_shapes():
    """缺失 / 畸形一律「未知」，绝不返回 remaining=0 被判已耗尽。"""
    assert parse_credits({}).probe_failed is True
    assert parse_credits({"metrics": "x"}).probe_failed is True
    assert parse_credits({"metrics": [{"name": "other"}]}).probe_failed is True
    # 合计项存在但数值全是 bool / 字符串 → 视为未提供
    assert parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": True,
         "package_credit_remain": "x"}]}).probe_failed is True
    # 只有 amount 没有 remain：不猜剩余，但总量可用，且不判失败
    partial = parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 100.0}]})
    assert partial.probe_failed is False
    assert partial.remaining is None and partial.total == pytest.approx(100.0)
    # 无 end_date：可解析但无到期信息 → 不登记阶梯、cycle_end 为 None
    no_date = parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 10.0,
         "package_credit_remain": 3.0}]})
    assert no_date.cycle_end is None and no_date.expiry_ladder is None
    # 有到期日、有余额，但上游没给「7 天内到期量」→ 仍不登记阶梯：end_date 不是
    # 逐笔积分的作废时刻，拿它记阶梯会虚构「36 小时内全部作废」的告警
    no_expiring = parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 10.0,
         "package_credit_remain": 3.0}], "end_date": "2026-11-02"})
    assert no_expiring.cycle_end is not None and no_expiring.expiry_ladder is None
    # 到期量按分项求和（布尔/负数不参与），挂到「探测时刻 + 7 天」这一个桶
    summed = parse_credits({"metrics": [
        {"name": "usageBonusPackageCredit", "package_credit_amount": 9.0,
         "package_credit_used": 1.0, "package_credit_expiring_amount": 4.0},
        {"name": "usageBasicPackageCredit", "package_credit_amount": 5.0,
         "package_credit_used": 0.0, "package_credit_expiring_amount": 2.0},
        {"name": "usageOnDemandPackageCredit", "package_credit_amount": 1.0,
         "package_credit_used": 0.0, "package_credit_expiring_amount": -3.0},
        {"name": "usageTotalPackageCredit", "package_credit_amount": 15.0,
         "package_credit_remain": 14.0}]}, now=1000)
    assert summed.expiry_ladder == [
        (1000 + CREDIT_EXPIRING_WINDOW_SECONDS, pytest.approx(6.0))]
    # 只有到期量、剩余未知（合计项缺 remain）→ 无可消耗额度，不登记阶梯
    no_remain = parse_credits({"metrics": [
        {"name": "usageBonusPackageCredit", "package_credit_amount": 9.0,
         "package_credit_used": 0.0, "package_credit_expiring_amount": 4.0},
        {"name": "usageTotalPackageCredit", "package_credit_amount": 9.0}]}, now=1000)
    assert no_remain.remaining is None and no_remain.expiry_ladder is None
    # 剩余为 0：不携带可消耗额度 → 不进到期排序（与每日池同口径）
    drained = parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 10.0,
         "package_credit_remain": 0.0}], "end_date": "2026-11-02"})
    assert drained.expiry_ladder is None and drained.cycle_end is not None
    # 畸形分项条目被跳过（非 dict / 名称非字符串 / 无任何数值）
    messy = parse_credits({"metrics": [
        "junk", {"name": 3, "package_credit_amount": 1.0},
        {"name": "usageBonusPackageCredit"},
        {"name": "usageTotalPackageCredit", "package_credit_amount": 5.0,
         "package_credit_remain": 4.0}]})
    assert messy.packages is None
    # 非法日期（月份 13）不崩、当无到期信息；未知 metric 名回落到原名
    bad_date = parse_credits({"metrics": [
        {"name": "usageNewPackageCredit", "package_credit_amount": 1.0,
         "package_credit_used": 0.0},
        {"name": "usageTotalPackageCredit", "package_credit_amount": 5.0,
         "package_credit_remain": 4.0}], "end_date": "2026-13-45"})
    assert bad_date.cycle_end is None
    # `expiring` 畸形（布尔/字符串）按「未提供」处理，不混进展示数字
    bad_expiring = parse_credits({"metrics": [
        {"name": "usageBonusPackageCredit", "package_credit_amount": 9.0,
         "package_credit_used": 1.0, "package_credit_expiring_amount": True},
        {"name": "usageTotalPackageCredit", "package_credit_amount": 9.0,
         "package_credit_remain": 8.0}]})
    assert bad_expiring.packages == [
        {"name": "福利积分", "total": 9.0, "used": 1.0, "end": None, "expiring": None}]
    assert [p["name"] for p in bad_date.packages] == ["usageNewPackageCredit"]
    # end_date 非字符串（上游换形状）同样当无到期信息
    assert parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 5.0}],
        "end_date": 20261102}).cycle_end is None
    # end_date 是字符串但非日期形状（正则不匹配）→ 当无到期信息
    assert parse_credits({"metrics": [
        {"name": "usageTotalPackageCredit", "package_credit_amount": 5.0}],
        "end_date": "长期有效"}).cycle_end is None


def test_client_upstream_error_kind():
    error = UpstreamHTTPError(401, b"")
    assert error.kind() is ErrKind.DEAD

def test_client_defaults_and_chat_url():
    client = CodeArtsClient(endpoint="https://snap.test/", sts_host="https://sts.test/")
    assert client.endpoint == "https://snap.test"
    assert client.sts_host == "https://sts.test"
    assert client.chat_url() == "https://snap.test" + codearts_events.EP_CHAT_V2
    legacy = CodeArtsClient(endpoint="https://snap.test", legacy=True,
                            login=codearts_auth.LoginConfig())
    assert legacy.chat_url() == "https://snap.test" + codearts_events.EP_CHAT
    assert legacy.login.client_id == codearts_events.CLIENT_ID

async def test_client_lazy_pools_and_aclose():
    client = CodeArtsClient(endpoint="https://snap.test")
    assert client._stream is client._stream          # noqa: SLF001
    assert client._short is client._short            # noqa: SLF001
    await client.aclose()
    await CodeArtsClient().aclose()                      # 两侧都没创建 → 不报错

async def test_client_stream_chat_openai_chunks_and_done():
    """v2 实测形状：标准 OpenAI chunk + `data:[DONE]`。"""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == codearts_events.EP_CHAT_V2
        assert request.url.host == "snap.test"
        body = json.loads(request.content)
        assert body["stream"] is True and body["messages"][0]["content"] == "x"
        assert body["tool_stream"] is True
        assert request.headers["Authorization"].startswith("SDK-HMAC-SHA256 ")
        return httpx.Response(200, text=_sse(
            {"choices": [{"index": 0, "delta": {"role": "assistant",
                                                "reasoning_content": ""},
                           "finish_reason": None}], "usage": None},
            {"choices": [{"index": 0, "delta": {"content": "",
                                                "reasoning_content": "想"},
                           "finish_reason": None}], "usage": None},
            {"choices": [{"index": 0, "delta": {"content": "好"},
                           "finish_reason": None}], "usage": None},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": None},
            {"choices": [], "usage": {"prompt_tokens": 35, "completion_tokens": 45}},
        ) + "data:[DONE]\n")

    events = [e async for e in _client(handler).stream_chat(
        _cred(), {"messages": [{"role": "user", "content": "x"}]}, "m")]
    assert [e.content for e in events if e.kind is EventKind.CONTENT] == ["好"]
    assert [e.content for e in events if e.kind is EventKind.REASONING] == ["想"]
    assert events[-2].kind is EventKind.USAGE
    assert events[-2].usage.input_tokens == 35
    assert events[-2].usage.output_tokens == 45

async def test_client_stream_chat_snapshot_semantics_and_done():
    """旧形状（累计 `text`）仍兼容：快照做差 + `{"text":"[DONE]"}` 结束。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse(
            {"text": "He"},                                  # 增量 He
            {"text": "Hello"},                               # 前缀 → 增量 llo
            {"text": "Hello"},                               # 无新内容 → 不产事件
            {"text": "Hi"},                                  # 非前缀 → 整段重发
            {"text": "[DONE]", "error_code": "0"},           # 正常结束
        ))

    events = [e async for e in _client(handler).stream_chat(
        _cred(), {"messages": [{"role": "user", "content": "x"}]}, "m")]
    assert [e.content for e in events if e.kind is EventKind.CONTENT] == [
        "He", "llo", "Hi"]
    assert [e.kind for e in events][-1] is EventKind.FINISH

async def test_client_stream_chat_embedded_error():
    """错误内嵌在 HTTP 200 流里：原始业务码进 error_message，分类进 error_kind。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse(
            {"text": "[DONE]", "error_code": "ChatAgent.00001001",
             "error_msg": "busy"}))

    events = [e async for e in _client(handler).stream_chat(
        _cred(), {"messages": []}, "m")]
    assert len(events) == 1 and events[0].kind is EventKind.ERROR
    assert events[0].error_message == "ChatAgent.00001001 busy"
    assert events[0].error_kind is ErrKind.OTHER

async def test_client_stream_chat_legacy_and_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == codearts_events.EP_CHAT
        body = json.loads(request.content)
        assert body["task"] == "chat"
        assert body["user_id"] == "alice"
        return httpx.Response(200, text=_sse({"text": "[DONE]"}))

    events = [e async for e in _client(handler, legacy=True).stream_chat(
        _cred(), {"messages": [{"role": "user", "content": "x"}]}, "m")]
    assert events[-1].kind is EventKind.FINISH

    def error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    with pytest.raises(UpstreamHTTPError) as caught:
        [e async for e in _client(error_handler).stream_chat(_cred(), {}, "m")]
    assert caught.value.kind() is ErrKind.OTHER

async def test_client_fetch_models_builtin_only():
    """模型发现只走内置接口 `GET {endpoint}/v1/model/builtin`（Agent-Type）。"""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host + request.url.path,
                      request.headers.get("Agent-Type", "")))
        assert request.method == "GET"
        return httpx.Response(200, json={"builtinModels": [
            "junk",
            {"model_id": "m1", "model_name": "M1",
             "credit": [{"ratio": "0.05"}, {"ratio_display": "0.7x"}]},
            {"name": "m2"},
            {"id": 7},                                             # 坏条目跳过
        ]})

    client = _client(handler)
    models = await client.fetch_models(_cred())
    assert [m.id for m in models] == ["m1", "m2"]
    assert models[0].credit_rate == 0.7
    assert calls == [("snap.test" + codearts_events.EP_MODEL_BUILTIN, "PromptCenter")]
    await client.aclose()

async def test_client_fetch_models_empty_raises_violation():
    """空列表（含 `builtinModels` 缺失/非列表）→ 协议违规，交由调用方退避。"""
    for body in ({}, {"builtinModels": []}, {"builtinModels": "nope"}):
        with pytest.raises(codearts_events.UpstreamProtocolViolation, match="empty list"):
            await _client(lambda _r, _b=body: httpx.Response(200, json=_b)).fetch_models(
                _cred())

async def test_client_fetch_models_propagates_upstream_failure():
    """内置接口失败直接上抛（不再吞掉后合并福利目录兜底）。"""
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"builtin down")

    with pytest.raises(UpstreamHTTPError):
        await _client(handler).fetch_models(_cred())

async def test_client_identity_paths():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == codearts_events.EP_CALLER_IDENTITY:
            return httpx.Response(200, json={
                "principal_id": "pid", "account_id": "acc",
                "principal_urn": "urn:...:user:carol"})
        if request.url.path == "/snap-manager" + codearts_events.EP_CURRENT_USER:
            return httpx.Response(200, json={
                "user_id": "u", "user_name": "n", "domain_id": "d"})
        return httpx.Response(500, content=b"unexpected")

    client = _client(handler)
    assert await client.caller_identity(_cred()) == ("pid", "carol", "acc")
    assert await client.current_user(_cred()) == ("u", "n", "d")

    def urnless(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"principal_id": "p", "account_id": "a"})

    assert await _client(urnless).caller_identity(_cred()) == ("p", "", "a")

async def test_client_probe_quota_hits_only_statistics_endpoint():
    """额度只读一个端点：`/snap-manager/v1/statistics/plugin`，带 PromptCenter 头。"""
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("Agent-Type", "")))
        return httpx.Response(200, json={
            "metrics": [{"name": "usageTotalPackageCredit",
                         "package_credit_amount": 13500.0,
                         "package_credit_remain": 13498.72},
                        {"name": "usageBonusPackageCredit",
                         "package_credit_amount": 13000.0,
                         "package_credit_used": 1.28}],
            "end_date": "2026-11-02"})

    quota = await _client(handler).probe_quota(_cred())
    assert quota.remaining == pytest.approx(13498.72)
    assert quota.total == pytest.approx(13500.0)
    assert [p["name"] for p in quota.packages] == ["福利积分"]
    assert calls == [(codearts_events.EP_STATISTICS_PLUGIN, "PromptCenter")]

async def test_client_probe_quota_propagates_upstream_failure():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"down")

    with pytest.raises(UpstreamHTTPError):
        await _client(handler).probe_quota(_cred())

async def test_client_probe_quota_never_refreshes_even_in_window():
    """额度探测只读余额：即使凭证已在刷新窗口，也不得消费一次性 refresh_token。

    刷新唯一归 `RefreshTask`（先落库再同步）。这里若刷新，会与 RefreshTask 抢
    同一个一次性 token，后到的报 `the refresh token has been used` 且本处结果
    不落库——实测由此把渠道打成硬失效。
    """
    jwk = _jwk()
    sts_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sts_calls
        if request.url.host == "sts.test":
            sts_calls += 1
            return httpx.Response(200, json=_token_response())
        return httpx.Response(200, json={
            "metrics": [{"name": "usageTotalPackageCredit",
                         "package_credit_amount": 100.0,
                         "package_credit_remain": 7.0}]})

    client = _client(handler)
    expiring = _cred(refresh_token="rt", dpop_private_jwk=jwk,
                     expiration=int(time.time()) + 5)
    quota = await client.probe_quota(expiring)
    assert sts_calls == 0 and quota.remaining == pytest.approx(7.0)

async def test_client_refresh_token_rotates_via_sts():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "sts.test"
        assert request.headers["DPoP"]
        form = httpx.QueryParams(request.content.decode())
        assert form["grant_type"] == "refresh_token"
        assert form["refresh_token"] == "rt-old"
        return httpx.Response(200, json={
            "credentials": {"access_key_id": "AKN", "secret_access_key": "SKN",
                            "security_token": "TOKN"},
            "refresh_token": "rt-new", "user_id": "u1"})

    refreshed = await _client(handler).refresh_token(
        _cred(refresh_token="rt-old", dpop_private_jwk=_jwk()))
    assert refreshed.refresh_token == "rt-new"              # 必须轮转回写
    assert refreshed.access_key_id == "AKN"

async def test_client_refresh_token_spent_raises_relogin_required():
    """一次性票被消费 → 终态异常（不是可重试失败，RefreshTask 据此停手）。"""
    def burned(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=(
            b'{"error_code":"STS5.1806","error_msg":"invalid refresh token: '
            b"\'the refresh token has been used\'\"}"))

    with pytest.raises(UpstreamReloginRequired, match="需重新登录"):
        await _client(burned).refresh_token(
            _cred(refresh_token="rt-old", dpop_private_jwk=_jwk()))

async def test_client_refresh_token_retryable_failure_not_terminal():
    """5xx / 普通 4xx 是可重试的失败：原样上抛，不能升级成终态。"""
    def server_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"upstream busy")

    with pytest.raises(codearts_auth.TokenEndpointError):
        await _client(server_error).refresh_token(
            _cred(refresh_token="rt-old", dpop_private_jwk=_jwk()))

async def test_client_request_json_error_paths():
    def http_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"bad gateway")

    with pytest.raises(UpstreamHTTPError):
        await _client(http_error).caller_identity(_cred())

    def non_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="nope")

    with pytest.raises(codearts_events.UpstreamProtocolViolation, match="non-JSON"):
        await _client(non_json).caller_identity(_cred())

    # 对外文案不得带上游端点 URL（PROPOSAL §6「错误响应不回流上游正文」）：
    # 异常文本只进日志，public_message 才是回客户端的受控标识。
    def non_json_capture(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="nope")

    with pytest.raises(codearts_events.UpstreamProtocolViolation) as caught:
        await _client(non_json_capture).caller_identity(_cred())
    assert caught.value.public_message == "upstream returned a non-JSON response"
    assert "http" not in caught.value.public_message

    def non_object(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2])

    with pytest.raises(codearts_events.UpstreamProtocolViolation, match="shape"):
        await _client(non_object).caller_identity(_cred())


# ---------------------------------------------------------------- 网页额度明细

def _web_stats(*, expiring: float | None = None) -> dict:
    bonus: dict = {"name": "usageBonusPackageCredit",
                   "package_credit_amount": 15000.0,
                   "package_credit_used": 100.0}
    if expiring is not None:
        bonus["package_credit_expiring_amount"] = expiring
    return {
        "metrics": [
            {"name": "usageTotalPackageCredit",
             "package_credit_amount": 15500.0,
             "package_credit_remain": 15400.0},
            {"name": "usageBasicPackageCredit",
             "package_credit_amount": 500.0,
             "package_credit_used": 0.0},
            bonus,
        ],
        "end_date": "2030-12-01",
    }


def _iso(epoch: int) -> str:
    return datetime.datetime.fromtimestamp(
        epoch, datetime.UTC).isoformat().replace("+00:00", "Z")


def _web_client(*, overview: dict, campaigns: dict, stats: dict | None = None,
                on_overview=None):
    """portal 明细路由；campaign 值可以是单页 dict 或按页排列的 list。"""
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == codearts_events.EP_STATISTICS_PLUGIN:
            return httpx.Response(200, json=stats or _web_stats())
        assert request.headers["Cookie"] == "DEVCLOUD=abc"
        assert request.headers["X-Requested-With"] == "XMLHttpRequest"
        assert request.headers["User-Agent"] == codearts_events.WEB_PORTAL_UA
        # 网页控制台只认会话 Cookie：绝不能带 AK/SK 签名头
        assert "Authorization" not in request.headers
        assert "X-Security-Token" not in request.headers
        if path.endswith(codearts_events.EP_CREDIT_OVERVIEW):
            if on_overview is not None:
                return on_overview(request)
            return httpx.Response(200, json={"code": 0, "data": overview})
        for campaign_id, pages in campaigns.items():
            if path.endswith(f"{codearts_events.EP_CREDIT_CAMPAIGN}/{campaign_id}"):
                page = int(request.url.params["pageNum"])
                payload = pages[page - 1] if isinstance(pages, list) else pages
                return httpx.Response(200, json={"code": 0, "data": payload})
        return httpx.Response(404)
    return _client(handler)


def _web_cred():
    return _cred(web_cookie="DEVCLOUD=abc")


async def test_probe_quota_uses_web_credits_when_cookie_present():
    """有 Cookie：福利包换成逐笔明细，阶梯用真实 expireAt（余额仍走汇总）。"""
    active = _iso(int(time.time()) + 30 * 86400)
    older = _iso(int(time.time()) + 60 * 86400)
    expired = _iso(int(time.time()) - 86400)
    overview = {"items": [
        {"campaignId": 34}, {"campaignId": 1},
        {"campaignId": "bad"}, "junk", {"campaignId": True}, {"campaignId": 1},
    ]}
    campaigns = {
        34: {"campaignTitle": "每日签到领100积分", "total": 2, "benefits": [
            {"benefitId": 1, "claimedAmount": 100.0, "consumedAmount": 40.0,
             "expiredAmount": 0.0, "expireAt": active,
             "benefitText": "每日签到领100积分"},
            {"benefitId": 2, "claimedAmount": 100.0, "consumedAmount": 100.0,
             "expiredAmount": 0.0, "expireAt": expired,
             "benefitText": "已用尽"},
        ]},
        # 没有 benefitText：回落 campaignTitle
        1: {"campaignTitle": "每日签到领积分", "total": 1, "benefits": [
            {"benefitId": 3, "claimedAmount": 1000.0, "consumedAmount": 0.0,
             "expiredAmount": 0.0, "expireAt": older},
        ]},
    }
    quota = await _web_client(overview=overview, campaigns=campaigns
                              ).probe_quota(_web_cred())

    assert quota.remaining == pytest.approx(15400.0)
    assert quota.total == pytest.approx(15500.0)
    names = [item["name"] for item in quota.packages]
    # 已过期（benefitId=2，expireAt 在昨天）整条丢弃：
    assert names == ["基础积分", "每日签到领100积分", "每日签到领积分"]
    assert "福利积分" not in names
    assert quota.expiry_ladder == [(_iso_epoch(active), 60.0),
                                   (_iso_epoch(older), 1000.0)]
    assert quota.web_cookie_state == "ok"


async def test_probe_quota_web_credits_paginates_until_total():
    """按 total 翻页；total 非 int 时靠「不满一页」收尾。"""
    requested_pages: list[int] = []
    first = [{"claimedAmount": 1.0, "expireAt": "2030-01-01T00:00:00Z"}
             for _ in range(100)]
    second = [{"claimedAmount": 1.0, "expireAt": "2030-01-02T00:00:00Z"}
              for _ in range(50)]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == codearts_events.EP_STATISTICS_PLUGIN:
            return httpx.Response(200, json=_web_stats())
        if path.endswith(codearts_events.EP_CREDIT_OVERVIEW):
            return httpx.Response(200, json={"code": 0,
                                             "data": {"items": [{"campaignId": 7}]}})
        page = int(request.url.params["pageNum"])
        assert request.url.params["pageSize"] == str(
            codearts_events.WEB_CREDIT_PAGE_SIZE)
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(200, json={"code": 0, "data": {
                "campaignTitle": "活动", "total": 150, "benefits": first}})
        return httpx.Response(200, json={"code": 0, "data": {
            "campaignTitle": "活动", "total": 150, "benefits": second}})

    quota = await _client(handler).probe_quota(_web_cred())
    assert requested_pages == [1, 2]
    assert len(quota.packages) == 1 + 150  # 基础积分 + 两页逐笔
    assert quota.expiry_ladder and len(quota.expiry_ladder) == 150  # 逐笔各一档


async def test_web_campaign_rows_pagination_edges(monkeypatch):
    """空页、非数值 total 的短页、翻页上限都要能收尾（不死循环）。"""
    def handler_factory(pages):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == codearts_events.EP_STATISTICS_PLUGIN:
                return httpx.Response(200, json=_web_stats(expiring=500.0))
            if request.url.path.endswith(codearts_events.EP_CREDIT_OVERVIEW):
                return httpx.Response(200, json={"code": 0,
                                                 "data": {"items": [{"campaignId": 7}]}})
            page = int(request.url.params["pageNum"])
            return httpx.Response(200, json={"code": 0, "data": pages[page - 1]})
        return handler

    # 空页：立即收尾，整体回退（没有可用明细）
    empty = await _client(handler_factory([
        {"campaignTitle": "空", "total": 0, "benefits": []},
    ])).probe_quota(_web_cred())
    assert "福利积分" in [item["name"] for item in empty.packages]

    # total 不是整数：满页继续，靠「不满一页」收尾
    full = [{"claimedAmount": 1.0, "expireAt": "2030-01-01T00:00:00Z"}
            for _ in range(codearts_events.WEB_CREDIT_PAGE_SIZE)]
    short = await _client(handler_factory([
        {"campaignTitle": "短页", "total": "bad", "benefits": full},
        {"campaignTitle": "短页", "total": "bad",
         "benefits": [{"claimedAmount": 1.0, "expireAt": "2030-01-01T00:00:00Z"}]},
    ])).probe_quota(_web_cred())
    assert len(short.packages) == 1 + codearts_events.WEB_CREDIT_PAGE_SIZE + 1

    # 翻页上限：total 远大于实际，仍会在 MAX 页后停
    monkeypatch.setattr("src.provider.codearts.client.MAX_WEB_CREDIT_PAGES", 1)
    capped = await _client(handler_factory([
        {"campaignTitle": "长", "total": 999,
         "benefits": [{"claimedAmount": 1.0, "expireAt": "2030-01-01T00:00:00Z"}
                      for _ in range(codearts_events.WEB_CREDIT_PAGE_SIZE)]},
        {"campaignTitle": "长", "total": 999, "benefits": []},
    ])).probe_quota(_web_cred())
    assert len(capped.packages) == 1 + codearts_events.WEB_CREDIT_PAGE_SIZE


async def test_probe_quota_web_credits_fall_back_on_any_failure():
    """Cookie 失效 / 形状变化 / 网络错误都只丢明细，额度仍走汇总口径。"""
    def status_401(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b'{"code":401}')

    def non_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="nope")

    def bad_code(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1, "message": "denied"})

    def missing_data(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0})

    def network_boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    def non_object(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[1, 2])

    def server_error(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"down")

    for overview_handler, state in (
            (status_401, "expired"),
            (non_json, None),
            (non_object, None),
            (server_error, None),
            (bad_code, None),
            (missing_data, None),
            (network_boom, None)):
        before = int(time.time())
        quota = await _web_client(overview={}, campaigns={},
                                  stats=_web_stats(expiring=500.0),
                                  on_overview=overview_handler
                                  ).probe_quota(_web_cred())
        assert quota.remaining == pytest.approx(15400.0)
        assert [item["name"] for item in quota.packages] == ["基础积分", "福利积分"]
        assert len(quota.expiry_ladder) == 1
        assert quota.expiry_ladder[0][1] == pytest.approx(500.0)
        assert before + CREDIT_EXPIRING_WINDOW_SECONDS <= quota.expiry_ladder[0][0]
        assert quota.web_cookie_state == state

    # 活动页形状坏了也整体回退（不能在缺数据时拼出半份明细）
    def no_benefits(request: httpx.Request) -> httpx.Response:
        if request.url.path == codearts_events.EP_STATISTICS_PLUGIN:
            return httpx.Response(200, json=_web_stats(expiring=500.0))
        if request.url.path.endswith(codearts_events.EP_CREDIT_OVERVIEW):
            return httpx.Response(200, json={"code": 0,
                                             "data": {"items": [{"campaignId": 34}]}})
        return httpx.Response(200, json={"code": 0, "data": {"benefits": "bad"}})

    quota = await _client(no_benefits).probe_quota(_web_cred())
    assert quota.expiry_ladder and quota.expiry_ladder[0][1] == pytest.approx(500.0)


async def test_probe_quota_web_credits_empty_overview_falls_back():
    """overview 没有任何 campaign（或 items 形状不对）→ 汇总口径。"""
    for overview in ({"items": []}, {"items": "bad"}, {}):
        quota = await _web_client(overview=overview, campaigns={}
                                  ).probe_quota(_web_cred())
        assert quota.remaining == pytest.approx(15400.0)
        assert "福利积分" in [item["name"] for item in quota.packages]
        # 会话本身可用（只是没有活动）→ 不应误报失效
        assert quota.web_cookie_state == "ok"


def test_parse_web_credits_edges_and_clamps():
    """逐笔解析：过滤脏条目、消耗夹紧、过期剔除、命名回落。"""
    now = 1_000_000
    within = _iso(now + 86400)
    rows = [
        ("标题", {"claimedAmount": 10.0, "consumedAmount": 4.0,
                  "expiredAmount": 2.0, "expireAt": within}),
        ("用完", {"claimedAmount": 5.0, "consumedAmount": 99.0}),
        (None, {"claimedAmount": 7.0, "benefitText": "  "}),
        ("only-title", {"claimedAmount": 3.0, "benefitText": 123}),
        ("零", {"claimedAmount": 0.0}),
        ("布尔", {"claimedAmount": True}),
        ("坏条目", "bad"),
        ("坏日期", {"claimedAmount": 1.0, "expireAt": "not-a-date"}),
        ("已过期", {"claimedAmount": 9.0, "consumedAmount": 1.0,
                    "expireAt": _iso(now - 1)}),
        ("负消耗", {"claimedAmount": 1.0, "consumedAmount": -5.0}),
        ("远期", {"claimedAmount": 2.0, "benefitText": "远期",
                  "expireAt": "2030-01-01T00:00:00"}),
    ]
    packages, ladder = parse_web_credits(rows, now=now)
    assert [item["name"] for item in packages] == [
        "标题", "用完", "", "only-title", "坏日期", "负消耗", "远期"]
    assert "已过期" not in [item["name"] for item in packages]
    assert packages[0]["used"] == pytest.approx(6.0)
    assert packages[0]["expiring"] == pytest.approx(4.0)
    assert packages[1]["used"] == pytest.approx(5.0)
    assert packages[2]["end"] is None and packages[2]["expiring"] is None
    assert packages[6]["end"] == _iso_epoch("2030-01-01T00:00:00Z")
    assert ladder == [(now + 86400, 4.0),
                      (_iso_epoch("2030-01-01T00:00:00Z"), 2.0)]
    # 空输入 / 全是无效条目 → None（调用方回退）
    assert parse_web_credits([], now=now) is None
    assert parse_web_credits([("x", {"claimedAmount": 0})], now=now) is None


async def test_probe_quota_web_detail_keeps_probe_failed_flag():
    """汇总接口判「未知」时，网页明细不能把它洗成「成功但余额空」。"""
    stats = {"metrics": [{"name": "usageUnknown", "x": 1}]}
    quota = await _web_client(
        overview={"items": [{"campaignId": 34}]},
        campaigns={34: {"campaignTitle": "x", "total": 1, "benefits": [
            {"claimedAmount": 10.0, "expireAt": "2030-01-01T00:00:00Z"}]}},
        stats=stats,
    ).probe_quota(_web_cred())
    assert quota.probe_failed is True and quota.remaining is None
    assert quota.web_cookie_state == "ok"
    assert quota.packages and quota.packages[-1]["total"] == pytest.approx(10.0)


async def test_probe_quota_marks_web_cookie_expired_on_login_shapes():
    """portal 未登录的四种形态都打「已失效」，其余失败保持未知。"""
    def empty(_request):
        return httpx.Response(200, content=b"")

    def html(_request):
        return httpx.Response(200, text="<!DOCTYPE html><html></html>")

    def redirect(_request):
        return httpx.Response(302, headers={"Location": "https://auth.huaweicloud.com/authui/login"})

    def business_401(_request):
        return httpx.Response(200, json={"code": 401, "message": "login"})

    def business_403(_request):
        return httpx.Response(200, json={"code": 403, "message": "forbidden"})

    def forbidden(_request):
        return httpx.Response(403, content=b"no")

    for handler in (empty, html, redirect, business_401, business_403, forbidden):
        quota = await _web_client(overview={}, campaigns={},
                                  on_overview=handler).probe_quota(_web_cred())
        assert quota.web_cookie_state == "expired"
        assert "福利积分" in [item["name"] for item in quota.packages]
        assert quota.remaining == pytest.approx(15400.0)


def test_image_base64_bytes_counts_supported_shapes_and_skips_noise():
    """只计 data URL 的 base64 段；http URL/非 base64/畸形块一律跳过。"""
    payload = {"messages": [
        None,
        {"role": "user", "content": "text"},
        {"role": "user", "content": [
            None,
            {"type": "text", "text": "hi"},
            {"type": "image_url", "image_url": "not-a-dict"},
            {"type": "image_url", "image_url": {"url": 3}},
            {"type": "image_url", "image_url": {"url": "https://x/a.png"}},
            {"type": "image_url", "image_url": {"url": "data:image/png,raw"}},
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64,QUJD"}},
            {"type": "input_image",
             "image_url": "data:image/jpeg;base64,REVG"},
            {"type": "input_image", "image_url": 123},
        ]},
    ]}
    assert image_base64_bytes(payload) == len("QUJD") + len("REVG")
    assert image_base64_bytes({}) == 0
    one = {"messages": [{"content": [{
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,WA"}}]}]}
    assert image_base64_bytes(one) == 2


def test_prepare_body_rejects_images_over_9_5_mib_locally():
    """图片 base64 总量 > 9.5 MiB 在本地 400，不发上游、文案可行动。"""
    def payload_with(size: int) -> dict:
        return {"messages": [{"role": "user", "content": [
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64," + "A" * size}}]}]}

    at_limit = payload_with(MAX_IMAGE_BASE64_BYTES)
    assert image_base64_bytes(at_limit) == MAX_IMAGE_BASE64_BYTES
    validate_image_size(at_limit)                     # 边界允许

    too_large = payload_with(MAX_IMAGE_BASE64_BYTES + 1)
    with pytest.raises(InvalidRequest) as caught:
        prepare_body(too_large, "m", chat_id="c")
    message = str(caught.value)
    assert "compress images" in message and "reduce the number of images" in message
    assert str(MAX_IMAGE_BASE64_BYTES) in message


async def test_stream_chat_rejects_oversized_images_without_http_request():
    """超限图片在 prepare_body 本地 400：不创建/发送任何上游 HTTP 请求。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text=_sse({"text": "[DONE]"}))

    payload = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + "A" * (MAX_IMAGE_BASE64_BYTES + 1)}}]}]}
    with pytest.raises(InvalidRequest, match="compress images"):
        [event async for event in _client(handler).stream_chat(
            _cred(), payload, "m")]
    assert calls == []


def test_prepare_body_validates_top_p():
    """top_p 本地校验：非 None 必须是 (0, 1] 数值，否则本地 400（不冷却凭证）。

    上游对 top_p=0 回 `InferHub.001001028 top_p cannot be zero`；提前拦下避免
    把客户端参数错误发到上游。`top_k` / `seed` 等其它透传字段不受影响。
    """
    # 合法值：缺失 / None 放行；边界 1 与小数透传
    assert "top_p" not in prepare_body({"messages": []}, "m", chat_id="c")
    assert prepare_body({"messages": [], "top_p": None}, "m", chat_id="c")["top_p"] is None
    body = prepare_body({"messages": [], "top_p": 1}, "m", chat_id="c")
    assert body["top_p"] == 1
    body = prepare_body({"messages": [], "top_p": 0.5, "top_k": 20, "seed": 7},
                        "m", chat_id="c")
    assert body["top_p"] == 0.5 and body["top_k"] == 20 and body["seed"] == 7

    # 非法类型：bool / 字符串
    for bad in (True, False, "0.9"):
        with pytest.raises(InvalidRequest, match="top_p must be a number"):
            prepare_body({"messages": [], "top_p": bad}, "m", chat_id="c")
    # 非法范围：<= 0 或 > 1
    for bad in (0, 0.0, -0.1, 1.01):
        with pytest.raises(InvalidRequest, match=r"top_p must be > 0 and <= 1"):
            prepare_body({"messages": [], "top_p": bad}, "m", chat_id="c")


async def test_stream_chat_top_p_invalid_is_local_400_without_http_request():
    """非法 top_p 在 prepare_body 本地 400：不发送任何上游 HTTP 请求。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, text=_sse({"text": "[DONE]"}))

    with pytest.raises(InvalidRequest, match="top_p"):
        [e async for e in _client(handler).stream_chat(
            _cred(), {"messages": [], "top_p": 0}, "m")]
    assert calls == []


async def test_client_stream_chat_waf_and_param_errors_http_and_envelope():
    """HTTP 403/502 WAF 与流内信封错误分类在客户端路径同样生效。"""
    def waf_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={
            "error_code": "InferHub.MaaS.003002002.502",
            "error_msg": "请求被 CloudWAF 访问被拦截"})

    with pytest.raises(UpstreamHTTPError) as caught:
        [e async for e in _client(waf_handler).stream_chat(_cred(), {}, "m")]
    assert caught.value.kind() is ErrKind.UPSTREAM_SERVER

    def waf_502_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={
            "error_code": "InferHub.MaaS.003002002.502",
            "error_msg": "请求被 CloudWAF 访问被拦截"})

    with pytest.raises(UpstreamHTTPError) as caught:
        [e async for e in _client(waf_502_handler).stream_chat(_cred(), {}, "m")]
    assert caught.value.kind() is ErrKind.UPSTREAM_SERVER

    def forbidden_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"forbidden")

    with pytest.raises(UpstreamHTTPError) as caught:
        [e async for e in _client(forbidden_handler).stream_chat(_cred(), {}, "m")]
    assert caught.value.kind() is ErrKind.DEAD

    def waf_stream_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse({
            "error_code": "InferHub.MaaS.003002002.502",
            "error_msg": "请求被 CloudWAF 访问被拦截"}))

    events = [e async for e in _client(waf_stream_handler).stream_chat(_cred(), {}, "m")]
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_kind is ErrKind.UPSTREAM_SERVER

    def param_stream_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse({
            "error_code": "InferHub.001001028.400",
            "error_msg": "top_p cannot be zero"}))

    events = [e async for e in _client(param_stream_handler).stream_chat(_cred(), {}, "m")]
    assert events[0].error_kind is ErrKind.INVALID
