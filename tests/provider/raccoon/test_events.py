"""小浣熊 SSE → 事件映射与错误分类。"""

from __future__ import annotations

from src.provider.base import ErrKind, EventKind
from src.provider.raccoon import events as raccoon_events
from tests.helpers.http import chunk_payload as chunk
from tests.helpers.http import sse_frame


def test_parse_frame_maps_content_and_finish():
    """正文与 finish 同帧：finish 不能被正文吞掉（客户端否则永远收不到结束）。"""
    frame = sse_frame(chunk({"content": "hi"}, finish="stop"))
    kinds = [event.kind for event in raccoon_events.parse_frame(frame)]
    assert kinds == [EventKind.CONTENT, EventKind.FINISH]


def test_parse_frame_reasoning_content_is_separate_when_alone():
    frame = sse_frame(chunk({"reasoning_content": "why"}))
    kinds = [event.kind for event in raccoon_events.parse_frame(frame)]
    assert kinds == [EventKind.REASONING]


def test_parse_frame_accepts_reasoning_alias():
    frame = sse_frame(chunk({"reasoning": "why"}))
    kinds = [event.kind for event in raccoon_events.parse_frame(frame)]
    assert kinds == [EventKind.REASONING]


def test_parse_frame_done_and_empty_frames_are_ignored():
    assert raccoon_events.parse_frame(sse_frame("[DONE]")) == []
    assert raccoon_events.parse_frame(sse_frame("")) == []


def test_parse_frame_usage_and_model_echo():
    frame = sse_frame({"model": "sn-glm-5-3", "choices": [],
                       "usage": {"prompt_tokens": 3, "completion_tokens": 2}})
    events = raccoon_events.parse_frame(frame)
    assert events[0].kind is EventKind.USAGE
    assert events[0].model == "sn-glm-5-3"


def test_parse_frame_error_envelope_uses_string_code():
    frame = sse_frame({"error": {"code": "user_model_rate_limited",
                                 "message": "您的模型请求频率超限，请稍后重试"}})
    event = raccoon_events.parse_frame(frame)[0]
    assert event.kind is EventKind.ERROR
    assert event.error_kind is ErrKind.CONCURRENCY


def test_parse_frame_error_without_message():
    frame = sse_frame({"error": {"code": "some_new_error"}})
    event = raccoon_events.parse_frame(frame)[0]
    assert event.error_message == ""
    assert event.error_kind is ErrKind.OTHER


def test_classify_error_markers():
    assert raccoon_events.classify_error(b"user identity could not be verified") \
        is ErrKind.DEAD
    assert raccoon_events.classify_error("unauthorized") is ErrKind.DEAD
    assert raccoon_events.classify_error("user_model_rate_limited") \
        is ErrKind.CONCURRENCY
    assert raccoon_events.classify_error("积分不足") is ErrKind.CREDIT
    assert raccoon_events.classify_error("balance exhausted") is ErrKind.CREDIT
    assert raccoon_events.classify_error("weird") is ErrKind.OTHER


def test_classify_status_auth_and_identity():
    assert raccoon_events.classify_status(401) is ErrKind.DEAD
    assert raccoon_events.classify_status(
        403, b'{"message":"User identity could not be verified"}') is ErrKind.DEAD
    # 403 但没点到身份校验 → 请求级（不硬禁用一条好凭证）
    assert raccoon_events.classify_status(403, b'{"message":"forbidden"}') \
        is ErrKind.REQUEST


def test_classify_status_credit_and_rate_limit():
    assert raccoon_events.classify_status(402) is ErrKind.CREDIT
    assert raccoon_events.classify_status(
        429, b'{"error":{"code":"user_model_rate_limited"}}') is ErrKind.CONCURRENCY
    assert raccoon_events.classify_status(429, b'{"error":"slow down"}') \
        is ErrKind.SOFT


def test_classify_risk_control_codes_are_account_level():
    """`200108` / `200109` 是账号级风控，绝不能被 429 + `rate_limit_error` 吞掉。

    上游给的状态码就是 429，正文还带 `"type":"rate_limit_error"`；判成
    `CONCURRENCY` 会落成**模型级** 30min 冷却，换个模型立刻又能打同一个已被
    定性的账号（2026-11-30 线上实测的误判）。
    """
    for code in (200108, 200109):
        body = (f'{{"error":{{"code":{code},'
                f'"message":"检测到异常调用或非官方客户端访问","type":"rate_limit_error"}}}}')
        assert raccoon_events.classify_status(429, body.encode()) \
            is ErrKind.RESTRICTED
        # 流内信封（业务码是字符串形态）同一口径
        assert raccoon_events.classify_error(body) is ErrKind.RESTRICTED


def test_classify_risk_control_ignores_bare_digits():
    """裸数字不判风控：正文任意位置出现 200109（用户回显 / request id）不算。

    误判代价是账号级 12h 冷却，远大于漏判——这里必须只认 `"code": N` 键值，
    或上游点名的两句文案。
    """
    assert raccoon_events.classify_status(
        429, b'{"error":{"code":"user_model_rate_limited","message":"200109"}}') \
        is ErrKind.CONCURRENCY
    assert raccoon_events.classify_status(
        429, b'{"error":"plain slow down 200109"}') is ErrKind.SOFT
    assert raccoon_events.classify_status(
        400, b'{"error":"request id 200108 failed"}') is ErrKind.INVALID


def test_classify_risk_control_phrase_fallback():
    """上游只给人类可读文案时兜底；`存在异常调用` / `检测到异常调用` 两句分属两码。"""
    assert raccoon_events.classify_status(
        429, "系统检测到当前账号存在异常调用".encode()) is ErrKind.RESTRICTED
    assert raccoon_events.classify_status(
        429, "检测到异常调用或非官方客户端访问".encode()) is ErrKind.RESTRICTED
    # 不带那两个短语的普通 429 不升级成账号级
    assert raccoon_events.classify_status(429, b"too many requests") \
        is ErrKind.SOFT
    # 文案兜底只认风控实际出现的状态码：5xx 错误页写「非官方客户端」不算
    assert raccoon_events.classify_status(
        502, "非官方客户端".encode()) is ErrKind.OTHER
    # 大小写混排的英文文案也能命中（`_lower` 已统一转小写）
    assert raccoon_events.classify_status(
        429, "Non-Official 客户端".encode()) is ErrKind.SOFT
    # 403 上的文案仍算（风控可能以 403 形态出现）
    assert raccoon_events.classify_status(
        403, "账号存在异常行为".encode()) is ErrKind.REQUEST
    assert raccoon_events.classify_status(
        403, "非官方客户端".encode()) is ErrKind.RESTRICTED


def test_risk_control_retry_at_only_for_200108():
    """`200108` 补 12h 恢复时刻（调度器下界只有 3h）；`200109` 留给调度器。"""
    body = b'{"error":{"code":200108,"message":"x"}}'
    assert raccoon_events.risk_control_retry_at(body, 1000) == \
        1000 + raccoon_events.RISK_CONTROL_RETRY_HINT_SECONDS
    assert raccoon_events.risk_control_retry_at(
        b'{"error":{"code":200109,"message":"x"}}', 1000) is None
    assert raccoon_events.risk_control_retry_at(b'{"error":"slow"}', 1000) is None


def test_error_body_wraps_digit_codes_only():
    """流内信封：数字码包成 `{"code": N}` 再交给码解析，字符串码原样保留。"""
    assert raccoon_events.error_body("200109", "boom") == '{"code": 200109} boom'
    assert raccoon_events.error_body("200109", None) == '{"code": 200109} '
    assert raccoon_events.error_body("user_model_rate_limited", None) == \
        "user_model_rate_limited "
    assert raccoon_events.error_body("", "") == " "
    # 字符串码夹带数字也不能被当成业务码（用户回显含 200109）
    assert raccoon_events.classify_error(
        raccoon_events.error_body("user_model_rate_limited", "200109")) \
        is ErrKind.CONCURRENCY



def test_classify_status_other_statuses():
    for status in (400, 404, 422):
        assert raccoon_events.classify_status(status) is ErrKind.INVALID
    for status in (502, 503, 504, 500):
        assert raccoon_events.classify_status(status) is ErrKind.OTHER


def test_classify_200009_session_dead_http_and_stream():
    """`200009` 登录态/凭证失效归 DEAD，HTTP 与流内两条路径同源。

    不能被宽泛限流/OTHER 抢走；字符串数字码同样识别。
    """
    for body in (b'{"code":200009,"message":"x"}',
                 b'{"error":{"code":200009,"message":"rate_limit_error"}}',
                 b'{"code":"200009","message":"x"}',
                 b'{"error":{"code":"200009","message":"x"}}'):
        assert raccoon_events.classify_error(body) is ErrKind.DEAD
        # HTTP 路径：即便状态是 429 或 400，业务码优先于宽泛限流/请求错误
        assert raccoon_events.classify_status(429, body) is ErrKind.DEAD
        assert raccoon_events.classify_status(400, body) is ErrKind.DEAD
    # 流内信封：数字/字符串数字码经 error_body 包装后同样命中
    for code in ("200009", 200009):
        event = raccoon_events.parse_frame(
            sse_frame({"error": {"code": code, "message": "x"}}))[0]
        assert event.error_kind is ErrKind.DEAD


def test_classify_200009_ignores_bare_digits():
    """裸数字 200009 不判 DEAD（只认 `"code": N` 键值形态）。"""
    assert raccoon_events.classify_status(
        429, b'{"error":{"code":"user_model_rate_limited","message":"200009"}}') \
        is ErrKind.CONCURRENCY
    assert raccoon_events.classify_error(b"request id 200009 failed") \
        is ErrKind.OTHER


def test_identity_chinese_phrases_need_auth_context():
    """中文身份失效文案过宽：仅 401/403 鉴权上下文才算 DEAD。

    普通业务错误 / 用户回显命中同一句话不能硬禁用健康凭证（误判 DEAD 会
    影响同账号其他凭证），一律降级为临时错误。
    """
    for phrase in ("登录态已失效", "凭证已失效", "请重新登录"):
        # 有鉴权失败上下文（403）→ DEAD
        assert raccoon_events.classify_status(403, phrase.encode()) is ErrKind.DEAD
        # 无鉴权上下文：流内信封（status=None）不判 DEAD
        assert raccoon_events.classify_error(phrase.encode()) is not ErrKind.DEAD
        # 非 401/403 的 HTTP 状态一律不判 DEAD
        assert raccoon_events.classify_status(429, phrase.encode()) is not ErrKind.DEAD
        assert raccoon_events.classify_status(400, phrase.encode()) is not ErrKind.DEAD
    # 普通业务错误里夹带该文案也不能把凭证硬禁用
    assert raccoon_events.classify_status(
        400, "参数错误：请重新登录后再试".encode()) is ErrKind.INVALID
    assert raccoon_events.classify_error(
        "请求参数错误，用户回显：凭证已失效".encode()) is ErrKind.OTHER


def test_classify_1000007_credit_http_and_stream():
    """`1000007` 额度/积分耗尽归 CREDIT，HTTP 与流内两条路径同源。"""
    for body in (b'{"code":1000007,"message":"x"}',
                 b'{"error":{"code":1000007,"message":"rate_limit_error"}}',
                 b'{"code":"1000007","message":"x"}',
                 b'{"error":{"code":"1000007","message":"x"}}'):
        assert raccoon_events.classify_error(body) is ErrKind.CREDIT
        assert raccoon_events.classify_status(429, body) is ErrKind.CREDIT
        assert raccoon_events.classify_status(400, body) is ErrKind.CREDIT
    for code in ("1000007", 1000007):
        event = raccoon_events.parse_frame(
            sse_frame({"error": {"code": code, "message": "x"}}))[0]
        assert event.error_kind is ErrKind.CREDIT


def test_classify_1000007_ignores_bare_digits():
    """裸数字 1000007 不判 CREDIT：只认 `"code": N` 键值。"""
    assert raccoon_events.classify_status(
        429, b'{"error":{"code":"user_model_rate_limited","message":"1000007"}}') \
        is ErrKind.CONCURRENCY
    assert raccoon_events.classify_error(b"request id 1000007 failed") \
        is ErrKind.OTHER


def test_error_body_string_digit_code_reaches_business_codes():
    """字符串数字码经 error_body 包装成 `{"code": N}` 后可被 business_codes 识别。"""
    from src.provider.base import business_codes

    wrapped = raccoon_events.error_body("200009", "login expired")
    assert wrapped == '{"code": 200009} login expired'
    assert 200009 in business_codes(wrapped)
    assert raccoon_events.classify_error(wrapped) is ErrKind.DEAD
    assert raccoon_events.classify_error(
        raccoon_events.error_body("1000007", "points exhausted")) is ErrKind.CREDIT


def test_body_text_lowercases_and_isolates_invalid_utf8():
    """`body_text` = UTF-8 replace + lower：标记匹配口径与各渠道内联实现一致。"""
    from src.provider.base import body_text

    assert body_text(b'{"MESSAGE":"User Identity Could Not Be Verified"}') == \
        '{"message":"user identity could not be verified"}'
    assert body_text(b"bad \xff bytes") == "bad \ufffd bytes"   # 非法字节换 U+FFFD
    assert body_text(b"") == ""
