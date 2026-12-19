"""CodeArts 逐行 SSE 事件解析与错误分类。"""

from __future__ import annotations

import json

import pytest

from src.provider.base import ErrKind, EventKind, Usage
from src.provider.codearts import events as codearts_events


async def _lines(chunks: list[bytes]):
    async def gen():
        for chunk in chunks:
            yield chunk
    async for line in codearts_events.iter_data_lines(gen()):
        yield line

def _v2_usage(usage: dict) -> Usage:
    """喂一帧标准 OpenAI usage 对象（v2 路径），取回解析结果。"""
    snapshot = codearts_events.TextSnapshot()
    payload = {"choices": [], "usage": usage}
    return codearts_events.parse_line(json.dumps(payload), snapshot)[0].usage

def test_events_text_snapshot_replace_semantics():
    snapshot = codearts_events.TextSnapshot()
    assert snapshot.delta("He") == "He"
    assert snapshot.delta("Hello") == "llo"
    assert snapshot.delta("Hello") == ""            # 无变化
    assert snapshot.delta("Hi") == "Hi"             # 修正/回退 → 整段重发

async def test_events_iter_data_lines_handles_prefixes_and_tail():
    chunks = [
        b"event: message\n",            # 无 data 语义 → 跳过
        b"data: {\"a\": 1}\n",
        b"\n",
        b"{\"b\": 2}\n",                # 实测部分行没有 data: 前缀
        b"data: ",                      # 空载荷 → 跳过
        b'{"c":3}',                     # 末行无换行
    ]
    lines = [line async for line in _lines(chunks)]
    assert lines == ['{"a": 1}', '{"b": 2}', '{"c":3}']

async def test_events_iter_data_lines_multibyte_split_across_chunks():
    """UTF-8 多字节字符被块边界切断不能变替换字符。"""
    raw = "data: {\"text\": \"中文\"}\n".encode()
    lines = [line async for line in _lines([raw[:12], raw[12:]])]
    assert lines == ['{"text": "中文"}']

async def test_events_iter_data_lines_rejects_oversized_line(monkeypatch):
    """CodeArts 行缓冲同样有上限，上游不吐换行时中止该流。"""
    from src.engine import sse

    monkeypatch.setattr(codearts_events, "MAX_DATA_LINE_CHARS", 8)

    async def gen():
        yield b"data: " + b"x" * 100

    with pytest.raises(sse.SSEFrameTooLarge, match="CodeArts data line"):
        [line async for line in codearts_events.iter_data_lines(gen())]

def test_events_parse_line_content_finish_reasoning_usage():
    snapshot = codearts_events.TextSnapshot()
    assert codearts_events.parse_line('{"text": "Hi"}', snapshot)[0].content == "Hi"
    done = codearts_events.parse_line('{"text": "[DONE]"}', snapshot)
    assert done[0].kind is EventKind.FINISH
    delta = codearts_events.parse_line(
        '{"delta": {"content": "c", "reasoning_content": "r"}}', snapshot)
    assert [e.kind for e in delta] == [EventKind.CONTENT, EventKind.REASONING]
    # delta 里空串 / 非字符串：不产事件
    assert codearts_events.parse_line(
        '{"delta": {"content": "", "reasoning_content": 5}}', snapshot) == []
    usage = codearts_events.parse_line(
        '{"prompt_tokens": 3, "completion_tokens": 4}', snapshot)
    assert usage[0].kind is EventKind.USAGE and usage[0].usage.input_tokens == 3

def test_events_parse_line_openai_chunk_shape():
    """v2 端点实测：标准 OpenAI chunk（delta + finish_reason + usage）。"""
    snapshot = codearts_events.TextSnapshot()
    delta = codearts_events.parse_line(
        '{"choices":[{"index":0,"delta":{"reasoning_content":"r"},'
        '"finish_reason":null}],"usage":null}', snapshot)
    assert [e.kind for e in delta] == [EventKind.REASONING]
    assert delta[0].content == "r"

    merged = codearts_events.parse_line(
        '{"choices":[{"delta":{"content":"好"},"finish_reason":"stop"}]}', snapshot)
    assert [e.kind for e in merged] == [EventKind.CONTENT, EventKind.FINISH]
    assert merged[0].content == "好" and merged[1].finish_reason == "stop"

    # 收尾帧 choices 为空、usage 单独给出 → 仍要保留 usage
    tail = codearts_events.parse_line(
        '{"choices":[],"usage":{"prompt_tokens":35,"completion_tokens":45}}', snapshot)
    assert [e.kind for e in tail] == [EventKind.USAGE]
    assert tail[0].usage.input_tokens == 35 and tail[0].usage.output_tokens == 45

    # 空 delta / 非对象 choice / 空 tool_calls：不产内容事件
    assert codearts_events.parse_line(
        '{"choices":[{"delta":{"content":""}}]}', snapshot) == []
    assert codearts_events.parse_line(
        '{"choices":[5,{"delta":null}]}', snapshot) == []
    assert codearts_events.parse_line(
        '{"choices":[{"delta":{"tool_calls":[]}}]}', snapshot) == []
    tool = codearts_events.parse_line(
        '{"choices":[{"delta":{"tool_calls":[{"id":"t"}]}}]}', snapshot)
    assert tool[0].kind is EventKind.TOOL_CALLS and tool[0].tool_calls == [{"id": "t"}]

def test_events_parse_line_done_sentinel():
    """`data:[DONE]` 是流结束哨兵（非 JSON），必须识别而不是当坏 JSON 抛错。"""
    snapshot = codearts_events.TextSnapshot()
    events = codearts_events.parse_line("[DONE]", snapshot)
    assert len(events) == 1
    assert events[0].kind is EventKind.FINISH and events[0].finish_reason == "stop"
    # `iter_data_lines` 要原样把它吐出来（不能被当成无载荷行丢掉）
    assert codearts_events._data_payload("data:[DONE]") == "[DONE]"  # noqa: SLF001

def test_events_parse_line_embedded_error_code():
    snapshot = codearts_events.TextSnapshot()
    events = codearts_events.parse_line(
        '{"text": "[DONE]", "error_code": "ChatAgent.00001001", "error_msg": "busy"}',
        snapshot)
    assert len(events) == 1 and events[0].kind is EventKind.ERROR
    assert events[0].error_message == "ChatAgent.00001001 busy"
    # 无 error_msg：只留原始码
    only_code = codearts_events.parse_line(
        '{"error_code": "ChatAgent.00001001"}', snapshot)
    assert only_code[0].error_message == "ChatAgent.00001001"

def test_events_parse_line_bad_payload_raises():
    snapshot = codearts_events.TextSnapshot()
    with pytest.raises(codearts_events.UpstreamProtocolViolation, match="unparsable"):
        codearts_events.parse_line("{not json", snapshot)
    with pytest.raises(codearts_events.UpstreamProtocolViolation, match="not an object"):
        codearts_events.parse_line("[1, 2]", snapshot)

def test_events_usage_tolerates_bad_types():
    snapshot = codearts_events.TextSnapshot()
    assert codearts_events.parse_line('{"prompt_tokens": true}', snapshot) == []
    usage = codearts_events.parse_line('{"prompt_tokens": 1}', snapshot)[0]
    assert usage.usage.input_tokens == 1 and usage.usage.output_tokens is None

def test_usage_object_reads_details_fields():
    """上游实测把 cached/reasoning 放在 details 里（TECHNICAL §5.4）。"""
    usage = _v2_usage({
        "prompt_tokens": 35, "completion_tokens": 45,
        "prompt_tokens_details": {"cached_tokens": 12},
        "completion_tokens_details": {"reasoning_tokens": 30},
    })
    assert (usage.input_tokens, usage.output_tokens) == (35, 45)
    assert usage.cached_tokens == 12
    assert usage.reasoning_tokens == 30

def test_usage_object_details_zero_is_a_reported_value():
    """未命中时上游报 0：0 是有效值，必须与「未上报」区分开。"""
    usage = _v2_usage({
        "prompt_tokens": 35,
        "prompt_tokens_details": {"cached_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 0},
    })
    assert usage.cached_tokens == 0
    assert usage.reasoning_tokens == 0

def test_usage_object_invalid_details_falls_back_to_top_level():
    """details 值非法（bool / 字符串）时回落顶层同名字段。"""
    usage = _v2_usage({
        "prompt_tokens": 35,
        "cached_tokens": 7,
        "reasoning_tokens": True,              # bool 非法且顶层无 → None
        "prompt_tokens_details": {"cached_tokens": "12"},
        "completion_tokens_details": {"reasoning_tokens": False},
    })
    assert usage.cached_tokens == 7              # 字符串非法 → 顶层 7
    assert usage.reasoning_tokens is None

def test_usage_object_missing_details_keeps_none():
    """details 整缺：无上报就诚实为 None，不拿 0 冒充。"""
    usage = _v2_usage({"prompt_tokens": 35, "completion_tokens": 45,
                       "prompt_tokens_details": "not-an-object"})
    assert usage.cached_tokens is None
    assert usage.reasoning_tokens is None

def test_events_classify_error_code_branches():
    classify = codearts_events.classify_error_code
    assert classify(None) is ErrKind.OTHER
    assert classify("0") is ErrKind.OTHER
    assert classify("   ") is ErrKind.OTHER
    assert classify("InferHub.002002009.404") is ErrKind.BLOCKED
    assert classify("InferHub.4004.200 benefit not found") is ErrKind.BLOCKED
    assert classify("TM.00001041") is ErrKind.CONCURRENCY
    assert classify("tpm limit") is ErrKind.MODEL
    assert classify("1005 quota") is ErrKind.PLAN
    assert classify("APIG.0301 decrypt token fail") is ErrKind.DEAD
    assert classify("ChatAgent.99999999") is ErrKind.OTHER

def test_events_classify_request_marker_is_not_credential_fault():
    """`InferHub.001001020.406 not multimodal` 是模型能力拒绝 → CAPABILITY。

    判成 OTHER 会让正常用户带图请求 3 次后把整条渠道拉进 10min 冷却；判成
    REQUEST 则会**逐个号去撞**（2026-11-01 22:18–22:20 实测：4 个带图请求在
    codearts 的 3 条凭证上各失败一次，`MAX_ROTATE = 3` 被同一渠道吃满，请求
    永远轮不到支持图片的 codebuddy）。正确语义是「这个模型收不了图片」——
    同渠道换号无用，跳过整个上游继续试其它渠道。

    处置与 INVALID 相同（`REJECT_KINDS` 一起进「跳过上游」分支）；统计口径
    独立成 `model_capability`，归因面板才不会把「模型能力不支持」写成
    「请求写错了」（2026-11-03 从 INVALID 里独立出来）。
    """
    classify = codearts_events.classify_error_code
    assert classify("InferHub.001001020.406") is ErrKind.CAPABILITY
    assert classify(
        "InferHub.001001020.406 The request model is not multimodal"
    ) is ErrKind.CAPABILITY
    assert classify("The request model is not multimodal") is ErrKind.CAPABILITY


def test_events_param_invalid_is_not_plan():
    """`InferHub.001001005.400 param is invalid` 是请求侧错误 → INVALID，不是 PLAN。

    `001001005` 是点分错误码前缀，子串里含 `1005`；此前靠
    `"1005" in text` 判据直接落到「权益耗尽」→ **12h 账号级冷却**。实测
    2026-11-03 14:41–14:55 三条 codearts 凭证相继命中，整条渠道静默下线 12h
    （见 docs/oss-feature-migration-scan-2026-11-03.md §0.1）。

    判 INVALID 的处置是「换号无用、跳过整个上游、以 400 收尾」，与「等额度」
    完全相反；同时真正的业务码 1005（权益耗尽）必须仍然判 PLAN。
    """
    classify = codearts_events.classify_error_code
    assert classify(
        "InferHub.001001005.400 The request param is invalid, Please check it"
    ) is ErrKind.INVALID
    assert classify("001001005") is ErrKind.INVALID
    assert classify("The request param is invalid") is ErrKind.INVALID
    # 防回归：真 PLAN 不能被放宽的 marker 抢走（`00001005` 只含 1005 子串）
    assert classify("1005") is ErrKind.PLAN
    assert classify("1005 quota exceeded") is ErrKind.PLAN
    assert classify("insufficient balance") is ErrKind.PLAN


def test_events_model_forbidden_is_model_scoped_not_plan():
    """`TM.000010051 无权调用该模型` 必须是 (账号,模型) 负缓存，不是 PLAN。

    错误码 `TM.000010051` 的子串里含 `1005`，此前走裸子串 `"1005" in text`
    被判成「权益耗尽」→ **12h 账号级冷却**。2026-12-02 实测三条 codearts
    凭证同时命中：账号额度 600/600 全满，`glm-5.3-flash` /
    `kimi-k3.1-pro` 都能正常出字，却因一个模型被整条账号冻结 12 小时。

    该码的真实语义是「上游不认这个 model id 字符串」：同一账号发快照日 id
    `deepseek-v4.1-flash-1017` 全通、发裸名 `deepseek-v4.1-flash` 全拒
    （生产链路经别名表已自动映射，探针直连才会踩到）。

    判 BLOCKED 才是正确作用域（`MODEL_SCOPED_KINDS`）：只挡这一格模型，
    同账号其它模型照常可用；同时真 PLAN 不受影响。
    """
    classify = codearts_events.classify_error_code
    forbidden = "TM.000010051 您当前无权调用该模型，请联系企业管理员开通。"
    assert classify(forbidden) is ErrKind.BLOCKED
    assert classify("TM.000010051") is ErrKind.BLOCKED
    assert classify("no right to call this model") is ErrKind.BLOCKED
    # 防回归：同一串数字不含点分前缀时不再被当成额度耗尽
    assert classify("000010051") is ErrKind.OTHER
    # 防回归：真额度码的各种形态必须仍然判 PLAN（上游形态无一手证据，不能收紧）
    assert classify("ChatAgent.00001005") is ErrKind.PLAN
    assert classify("00001005") is ErrKind.PLAN
    assert classify("TM.00001005") is ErrKind.PLAN
    # 真 PLan 判据保持
    assert classify("1005") is ErrKind.PLAN


def test_events_model_forbidden_status_path_is_blocked():
    """HTTP 路径同口径：无模型权限 → BLOCKED（不是 400 → INVALID 也不是 PLAN）。"""
    body = ('{"error_code":"TM.000010051",'
            '"error_msg":"您当前无权调用该模型，请联系企业管理员开通。"}').encode()
    assert codearts_events.classify_status(400, body) is ErrKind.BLOCKED
    # 真业务码 1005 走 status 路径仍判 PLAN
    assert codearts_events.classify_status(200, b'{"code":1005}') is ErrKind.PLAN


def test_events_role_invalid_is_request_side_not_other():
    """`InferHub.001001044.400 Message role cannot empty` → INVALID，不是 OTHER。

    触发源是 OpenAI 的 `developer` 角色（上游只认 system/user/assistant/tool）。
    实测 2026-11-17 20:00–20:51 同一报文在 codearts 三条凭证上相继命中：判
    OTHER 会每次请求干掉 3 个号、累计 3 次把整条渠道冷却 10min，而归因面板
    还会把它读成「上游渠道错误」。判 INVALID 的处置是「跳过上游 + 400 收尾」。
    """
    classify = codearts_events.classify_error_code
    assert classify(
        "InferHub.001001044.400 Message role cannot empty") is ErrKind.INVALID
    assert classify("001001044") is ErrKind.INVALID
    assert classify("Message role cannot empty") is ErrKind.INVALID


def test_events_param_invalid_status_path_is_invalid():
    """HTTP 400 形态的同一错误也判 INVALID（`classify_status` 与流内同口径）。"""
    body = (b'{"error_code":"InferHub.001001005.400",'
            b'"error_msg":"The request param is invalid, Please check it"}')
    assert codearts_events.classify_status(400, body) is ErrKind.INVALID


def test_events_multimodal_rejection_skips_provider_instead_of_rotating():
    """HTTP 400 与流内两条路径对同一错误给出同一分类（都跳过该上游）。"""
    body = (b'{"error_code":"InferHub.001001020.406",'
            b'"error_msg":"The request model is not multimodal"}')
    assert codearts_events.classify_status(400, body) is ErrKind.CAPABILITY
    assert codearts_events.classify_error_code(
        "InferHub.001001020.406 The request model is not multimodal") is ErrKind.CAPABILITY

def test_events_relogin_required_markers():
    """令牌端点终态判定：只有点名的一次性票据失效类错误才算不可自愈。"""
    burned = codearts_events.relogin_required(
        b'{"error_code":"STS5.1806","error_msg":"invalid refresh token: '
        b"\'the refresh token has been used\'\"}")
    assert burned == "刷新令牌已失效，需重新登录"
    for body in (b"invalid client id", b"InvalidDPoPHeader", b"invalid_grant"):
        assert codearts_events.relogin_required(body)
    # 可重试的失败不得判终态：否则一次偶发 5xx 会永久废掉一条好凭证
    for body in (b"", b"internal server error", b"too many requests"):
        assert codearts_events.relogin_required(body) == ""

def test_events_classify_status_sts_expired_is_soft():
    """`APIG.0602`（STS 临时凭证过期）走短冷却，不落 INVALID 也不硬禁用。

    INVALID 会让客户端收到 `model not available on any configured upstream`
    （实测 84 条 APIG.0602 全走这条），DEAD 会硬禁用从而断掉 RefreshTask
    唯一的自愈路径——只有短冷却才对：既挡住对废凭证的连续打，又保留接管权。
    """
    classify = codearts_events.classify_status
    body = b'{"error_msg":"Bad request: the security token has expired","error_code":"APIG.0602"}'
    assert classify(400, body) is ErrKind.SOFT
    assert classify(400, b"the security token has expired") is ErrKind.SOFT
    # 普通 400 仍是 INVALID（不回归原有语义）
    assert classify(400, b"bad model param") is ErrKind.INVALID

def test_events_classify_status_branches():
    classify = codearts_events.classify_status
    assert classify(402, b"") is ErrKind.CREDIT
    assert classify(200, b'{"code": 14018}') is ErrKind.CREDIT
    assert classify(200, b'{"code": 1005}') is ErrKind.PLAN
    assert classify(400, b'{"code": 11102}') is ErrKind.BLOCKED
    assert classify(404, b"model is not registered") is ErrKind.BLOCKED
    assert classify(401, b"") is ErrKind.DEAD
    assert classify(404, b"") is ErrKind.SOFT
    assert classify(429, b"00001041") is ErrKind.CONCURRENCY
    assert classify(429, b"slow down") is ErrKind.SOFT
    # 并发会话超限实测走 HTTP 400（不是 429）：必须判成可重试的 CONCURRENCY，
    # 否则落 INVALID → 换号也没用、还不冷却（77% 失败率主因之一）；
    # 且不能套 MODEL 的翻倍退避（一次打满锁 10min 太久，在途排空即恢复）。
    throttle_body = ('{"error_code":"TM.00001041",'
                     '"error_msg":"并发会话数已达上限(3个)，请关闭部分会话后重试。"}'
                     ).encode()
    assert classify(400, throttle_body) is ErrKind.CONCURRENCY
    assert classify(400, b"rate limit exceeded") is ErrKind.MODEL
    assert classify(400, b"bad request") is ErrKind.INVALID
    assert classify(500, b"boom") is ErrKind.OTHER

def test_events_parse_line_skips_structural_noise():
    """心跳 / 被截断的裸括号行跳过，而不是让整条响应以 unparsable 失败。"""
    snapshot = codearts_events.TextSnapshot()
    assert codearts_events.parse_line("{", snapshot) == []
    assert codearts_events.parse_line("  [  ", snapshot) == []
    assert codearts_events.parse_line("", snapshot) == []
    # 噪声跳过不吞真载荷
    assert codearts_events.parse_line('{"text": "hi"}', snapshot)[0].content == "hi"

async def test_events_iter_data_lines_skips_non_data_lines_only():
    async def gen():
        yield b"event: ping\n"
        yield b": comment\n"
    assert [line async for line in codearts_events.iter_data_lines(gen())] == []


def test_parse_line_attaches_upstream_reported_model():
    """CodeArts 载荷带 model 时挂到事件上（观测用，不改语义）。"""
    snapshot = codearts_events.TextSnapshot()
    events = codearts_events.parse_line(json.dumps({
        "model": "DeepSeek-V4.1",
        "choices": [{"delta": {"content": "hi"}}],
    }), snapshot)
    assert events[0].content == "hi"
    assert events[0].model == "DeepSeek-V4.1"
    # 不报模型时保持 None
    plain = codearts_events.parse_line('{"text": "hi"}', snapshot)
    assert plain[0].model is None


def test_events_content_rejection_81011_is_invalid_not_dead():
    """ModelArts.81011 内容安全拒答：流内/HTTP 都判 INVALID，不落 403 DEAD。"""
    body = (b'{"error_code":"InferHub.ModelArts.81011.403",'
            b'"error_msg":"content rejected by safety policy"}')
    assert codearts_events.classify_error_code(
        "InferHub.ModelArts.81011.403") is ErrKind.INVALID
    assert codearts_events.classify_status(403, body) is ErrKind.INVALID
    events = codearts_events.parse_line(
        json.dumps({"error_code": "InferHub.ModelArts.81011.403",
                    "error_msg": "content rejected by safety policy"}),
        codearts_events.TextSnapshot())
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_kind is ErrKind.INVALID
    assert events[0].error_message.startswith("InferHub.ModelArts.81011.403")


def test_events_waf_block_is_upstream_server_not_dead():
    """CloudWAF 拦截：HTTP 403/502 与流内信封都判 UPSTREAM_SERVER（零冷却仅换号）。

    上游回 `{"error_code":"InferHub.MaaS.003002002.502",
    "error_msg":"请求被 CloudWAF 访问被拦截"}`，HTTP 状态可能是 403 或 502。
    此前 403 会落 401/403 → DEAD 硬禁用整池号，502 落 OTHER 累计冷却。
    """
    classify = codearts_events.classify_status
    msg = "请求被 CloudWAF 访问被拦截"
    body = json.dumps({
        "error_code": "InferHub.MaaS.003002002.502", "error_msg": msg,
    }).encode()
    assert classify(403, body) is ErrKind.UPSTREAM_SERVER
    assert classify(502, body) is ErrKind.UPSTREAM_SERVER
    # 大小写不敏感：cloudwaf 小写 / 仅含「访问被拦截」也命中
    assert classify(403, b'{"error_code":"inferhub.maas.003002002.502","error_msg":"cloudwaf"}'
                    ) is ErrKind.UPSTREAM_SERVER
    assert classify(502, '{"error_code":"InferHub.MaaS.003002002.502","error_msg":"访问被拦截"}'
                    .encode()) is ErrKind.UPSTREAM_SERVER
    # 对照：非 WAF 的 403 仍 DEAD；缺 WAF 文案的 502 仍 OTHER
    assert classify(403, b'{"error_code":"APIG.0301","error_msg":"decrypt token fail"}'
                    ) is ErrKind.DEAD
    assert classify(403, b"forbidden") is ErrKind.DEAD
    assert classify(502, b'{"error_code":"InferHub.MaaS.003002002.502"}'
                    ) is ErrKind.OTHER

    # 流内信封：error_code 单看只有码，分类必须看 code + error_msg 合并文本
    events = codearts_events.parse_line(json.dumps({
        "error_code": "InferHub.MaaS.003002002.502", "error_msg": msg,
    }), codearts_events.TextSnapshot())
    assert events[0].kind is EventKind.ERROR
    assert events[0].error_kind is ErrKind.UPSTREAM_SERVER
    assert codearts_events.classify_error_code(
        "InferHub.MaaS.003002002.502 请求被 CloudWAF 访问被拦截"
    ) is ErrKind.UPSTREAM_SERVER
    # 对照：普通 403 业务码流内仍按原分类
    assert codearts_events.classify_error_code("InferHub.ModelArts.403") is ErrKind.OTHER


def test_events_param_error_codes_are_invalid_http_and_stream():
    """参数类业务码（001001028/001001014/001001017/001001005）→ INVALID。

    HTTP 400 与流内信封同口径：请求侧错误，跳过上游且不冷却凭证，不落 OTHER。
    """
    classify_code = codearts_events.classify_error_code
    classify_status = codearts_events.classify_status
    cases = [
        ("InferHub.001001028.400 top_p cannot be zero", "top_p cannot be zero"),
        ("InferHub.001001014.400 tool type is invalid", "tool type is invalid"),
        ("InferHub.001001017.400 length over limit", "length over limit"),
        ("InferHub.001001005.400 param is invalid", "request param is invalid"),
    ]
    for full, msg in cases:
        assert classify_code(full) is ErrKind.INVALID
        body = json.dumps({"error_code": full, "error_msg": msg}).encode()
        assert classify_status(400, body) is ErrKind.INVALID
        events = codearts_events.parse_line(
            json.dumps({"error_code": full, "error_msg": msg}),
            codearts_events.TextSnapshot())
        assert events[0].error_kind is ErrKind.INVALID
    # 纯文案（无码）也认
    assert classify_code("top_p cannot be zero") is ErrKind.INVALID
    assert classify_code("tool type is invalid") is ErrKind.INVALID
    assert classify_code("length over limit") is ErrKind.INVALID
    # 非 400 状态不抢：403 带参数文案仍按 401/403 → DEAD
    assert classify_status(403, b'{"error_msg":"top_p cannot be zero"}') is ErrKind.DEAD
    # 既有高优先级分类不受影响
    assert classify_code("InferHub.ModelArts.81011.403") is ErrKind.INVALID
    assert classify_code("InferHub.001001020.406 not multimodal") is ErrKind.CAPABILITY
    assert classify_code("InferHub.002002009.404 model is not registered") is ErrKind.BLOCKED
