"""离线回放：内置渠道（qoder / codearts / raccoon / opencode_go / minimax_code 等）的样本。

本轮把 MockTransport 已覆盖的 opencode_go（OpenAI / Anthropic / Gemini 三协议）、
minimax_code（Anthropic Messages）以及 zen / kilo / lingxi / qwen_code /
codebuddy_intl 的成功流按既有模板落盘，PENDING 相应收窄。

`src/provider/fixtures/` 长期只有 codebuddy(6) / trae(4)，其余渠道上游一改
信封形状或把业务码换成字符串形态（`{"code":"11-128"}`，`base.py` 的
business_codes 已为此放宽）就只有线上 500 能发现。这里把补上的三家样本
钉成契约：

* `<渠道>/chat-basic.sse`：成功流（含增量帧、结束语义）；
* `<渠道>/error-*.json`：业务码错误体 → 期望的中立错误分类。

样本是**脱敏后的线上结构样本**：字段名、帧形状、错误码与文案保真，正文只
留最小可复现句子，id / request_id 一律占位，无凭证与个人信息。改动
`src/provider/base.py` 的帧解析或任一渠道的错误分类，这些断言就会挡下。

同时有一条清单测试：谁删掉样本、或把已覆盖渠道回退成「没有样本」，测试红；
尚未覆盖的渠道以显式 skip 注明待补原因（P2-8 的其余几条按同一模板后续补）。
"""

from __future__ import annotations

import json

import pytest

from src.engine.model_resolver import KNOWN_PROVIDERS
from src.provider.base import ErrKind, EventKind, business_codes
from src.provider.codearts import events as codearts_events
from src.provider.codebuddy import events as codebuddy_events
from src.provider.kilo import events as kilo_events
from src.provider.lingxi import events as lingxi_events
from src.provider.minimax_code import events as minimax_events
from src.provider.opencode_go import client as go_client
from src.provider.qoder import events as qoder_events
from src.provider.qwen_code import events as qwen_code_events
from src.provider.raccoon import events as raccoon_events
from src.provider.zen import events as zen_events
from tests.helpers.paths import PROVIDER_FIXTURES, provider_fixture
from tests.helpers.sse import parse_frames

#: 本轮已补样本的渠道 → 该渠道的错误预期（样本文件, 期望分类, 说明）。
#: 说明进断言消息，失败时能直接指认是哪个渠道的哪份样本。
ERROR_CASES: dict[str, tuple[tuple[str, ErrKind, str], ...]] = {
    "qoder": (("error-billing-daily.json", ErrKind.CREDIT,
               "403 + Billing daily count exceeded 应判次日自愈的 CREDIT，不能硬禁用"),),
    "codearts": (("error-param.json", ErrKind.INVALID,
                  "InferHub.001001005 参数无效属请求侧错误：判 INVALID 跳过上游"),),
    "raccoon": (("error-rate-limited.json", ErrKind.CONCURRENCY,
                 "429 + user_model_rate_limited 是账号×模型频率窗口，判 CONCURRENCY"),),
    "opencode_go": (("error-rate-limited.json", ErrKind.SOFT,
                     "429 限流，短冷却后换号重试"),
                    ("error-unauth.json", ErrKind.DEAD,
                     "Go 有真实 API key，401/403 说明 key 废了"),),
    "minimax_code": (("error-rate-limited.json", ErrKind.SOFT,
                      "429 限流（约 1 分钟恢复）"),
                     ("error-unauth.json", ErrKind.DEAD,
                      "401/403 access token 失效或被收回"),),
}

#: 三家成功流共同的期望：增量文本与结束原因。
EXPECTED_TEXT = "中国的首都是北京。"
EXPECTED_FINISH = "stop"

#: 早于本任务就有样本、由各自 `test_events.py` 回放的渠道（不在本文件重复断言）。
#: gemini_cli 未被 `KNOWN_PROVIDERS` 收录但已有完整 fixtures，同样计入已覆盖。
LEGACY = ("codebuddy", "trae", "gemini_cli")

#: 尚未补样本的渠道 → 待补原因（P2-8 的剩余部分，后续轮次按同一模板补）。
PENDING: dict[str, str] = {
    "officeace": "P2-8 剩余渠道：签名控制面/模型网关双域，待真号抓包",
    "copilot": "P2-8 剩余渠道：待真号抓包",
}


def _codebuddy_intl_events(text: str) -> list:
    """CodeBuddy Intl（与 codebuddy 同帧：OpenAI chunk）→ 中立事件。

    一帧可同时带正文与 finish_reason，走 `parse_all_events` 才能拆全。
    """
    events: list = []
    for frame in parse_frames(text):
        events.extend(codebuddy_events.parse_all_events(frame))
    return events


def _qoder_events(text: str) -> list:
    """Qoder 信封流 → 中立事件（跳过保活帧与结束哨兵，与 client 同序）。"""
    events: list = []
    for frame in parse_frames(text):
        envelope = qoder_events.decode_envelope(frame)
        if envelope is None or envelope.body == "[DONE]":
            continue
        if qoder_events.is_keepalive_body(envelope.body):
            continue
        events.extend(qoder_events.parse_inner_chunk(envelope.body))
    return events


def _codearts_events(text: str) -> list:
    """CodeArts 逐行 `data:` 流 → 中立事件（走生产侧同一 `parse_line`）。"""
    snapshot = codearts_events.TextSnapshot()
    events: list = []
    for line in text.split("\n"):
        payload = codearts_events._data_payload(line)
        if payload:
            events.extend(codearts_events.parse_line(payload, snapshot))
    return events


def _raccoon_events(text: str) -> list:
    """小浣熊标准 OpenAI 流 → 中立事件。"""
    events: list = []
    for frame in parse_frames(text):
        events.extend(raccoon_events.parse_frame(frame))
    return events


def _zen_events(text: str) -> list:
    """OpenCode Zen 标准 OpenAI 流 → 中立事件（一帧可拆多事件）。"""
    events: list = []
    for frame in parse_frames(text):
        events.extend(zen_events.parse_all_events(frame))
    return events


def _kilo_events(text: str) -> list:
    """Kilo Gateway OpenAI 流 → 中立事件（思考在 `delta.reasoning`）。"""
    events: list = []
    for frame in parse_frames(text):
        events.extend(kilo_events.parse_all_events(frame))
    return events


def _lingxi_events(text: str) -> list:
    """WPS 灵犀帧（无 `[DONE]`，收尾靠 finish_reason）→ 中立事件。

    `parse_frame` 收的是**解出来的 dict 负载**而非 `SSEFrame`（上游帧不是
    OpenAI chunk），这里按 `json.loads(frame.data)` 喂进去。
    """
    events: list = []
    for frame in parse_frames(text):
        if not frame.data:
            continue
        events.extend(lingxi_events.parse_frame(json.loads(frame.data)))
    return events


def _qwen_code_events(text: str) -> list:
    """Qwen Code 标准 OpenAI 流 → 中立事件。"""
    events: list = []
    for frame in parse_frames(text):
        events.extend(qwen_code_events.parse_events(frame))
    return events


def _minimax_events(text: str) -> list:
    """MiniMax Code Anthropic Messages 流 → 中立事件。"""
    parser = minimax_events.new_parser()
    events: list = []
    for frame in parse_frames(text):
        events.extend(parser.parse(frame))
    return events


def _opencode_go_stream(text: str, protocol: str) -> list:
    """OpenCode Go 某一协议族的 SSE 文本 → 中立事件（与 client 同一分派）。

    Gemini 族不是 SSE 而是裸 JSON 数组，由 `_opencode_go_gemini` 单独处理。
    """
    events: list = []
    for frame in parse_frames(text):
        events.extend(go_client._parse_events(protocol, frame))
    return events


def _opencode_go_gemini(text: str) -> list:
    """Gemini 裸 JSON 数组分片 → 中立事件（每个顶层对象一帧）。"""
    from src.engine.sse import SSEFrame

    events: list = []
    for item in json.loads(text):
        frame = SSEFrame(event=None, data=json.dumps(item))
        events.extend(go_client._parse_events("gemini", frame))
    return events


#: 渠道 → 成功流的解析入口（每个渠道各自的帧形状）。
STREAMS = {
    "qoder": _qoder_events,
    "codearts": _codearts_events,
    "raccoon": _raccoon_events,
    "zen": _zen_events,
    "kilo": _kilo_events,
    "lingxi": _lingxi_events,
    "qwen_code": _qwen_code_events,
    "minimax_code": _minimax_events,
    "codebuddy_intl": _codebuddy_intl_events,
}


def _builtin_providers() -> list[str]:
    """内置渠道（排除部署自配的 `generic`），分子/分母的单一真源。"""
    return [name for name in KNOWN_PROVIDERS if name != "generic"]


#: 视为真实协议报文的白名单后缀；README.md 等文档与缓存文件不算样本。
SAMPLE_SUFFIXES = frozenset({".sse", ".json"})


def _has_real_samples(directory) -> bool:
    """目录内至少有一个非空、后缀为 `.sse` / `.json` 的报文文件才算「有真实样本」。

    只判 `is_dir()` 会让空目录、0 字节占位、`.gitkeep` / `.DS_Store` 类文件都抬高
    覆盖计数；文档（如 `gemini_cli/README.md`）与 `__pycache__` 等缓存目录里的
    非报文文件同样不是抓包样本，与 P2-8「真实协议样本」的目标相悖。
    """
    for path in directory.iterdir():
        if path.name.startswith(".") or path.name == "__pycache__":
            continue
        if path.is_dir():
            if _has_real_samples(path):
                return True
            continue
        if path.suffix not in SAMPLE_SUFFIXES:
            continue
        if path.stat().st_size > 0:
            return True
    return False


def _fixture_providers(root=None) -> set[str]:
    """`src/provider/fixtures/` 下含 ≥1 个真实样本文件的渠道目录名。"""
    base = PROVIDER_FIXTURES if root is None else root
    return {path.name for path in base.iterdir()
            if path.is_dir() and _has_real_samples(path)}


def _covered_providers(fixtures: set[str], pending: set[str]) -> set[str]:
    """已覆盖渠道 = (fixtures 目录 ∩ 内置渠道) − PENDING。

    分子必须先与内置渠道集合取交集：`src/provider/fixtures/` 下还有非内置渠道
    （如 gemini_cli），若直接算 `fixtures - pending`，分子会出现分母之外的渠道，
    比值可超 100%（如 15/14），语义也不再是「内置渠道覆盖数」。
    """
    return (fixtures & set(_builtin_providers())) - pending


def coverage_summary(fixtures: set[str], pending: set[str]) -> tuple[int, int]:
    """返回 (已覆盖数, 分母)：已覆盖 = 内置渠道 ∩ fixtures − PENDING；分母 = 内置渠道数。

    两者均从代码/目录派生，不硬编码数字：内置渠道新增样本目录自动计入已覆盖，
    新增内置渠道自动撑大分母，无需再手改此处；分子恒为分母子集。
    """
    return len(_covered_providers(fixtures, pending)), len(_builtin_providers())


def test_coverage_denominator_and_count_are_derived():
    """分母取内置渠道数、已覆盖数取「内置 ∩ fixtures − PENDING」，均由内置渠道派生。"""
    builtin = set(_builtin_providers())
    fixtures, pending = _fixture_providers(), set(PENDING)
    covered_set = _covered_providers(fixtures, pending)
    covered, total = coverage_summary(fixtures, pending)
    assert total == len(builtin), f"分母应为内置渠道（排除 generic）数 {len(builtin)}，实为 {total}"
    assert covered_set <= builtin, (
        f"分子含非内置渠道: {sorted(covered_set - builtin)}")
    assert covered == len(builtin & fixtures - pending), (
        f"已覆盖数应为内置渠道 ∩ fixtures − PENDING，实为 {covered}")
    assert f"{covered}/{total}" == f"{len(builtin & fixtures - pending)}/{len(builtin)}"
    assert not (fixtures - builtin) & covered_set, "非内置样本目录不得计入分子"
    assert covered <= total


def test_non_builtin_fixture_never_exceeds_denominator():
    """内置渠道全有样本 + 存在非内置样本目录时，比值仍为 total/total 而非超 100%。"""
    builtin = set(_builtin_providers())
    covered, total = coverage_summary(builtin | {"gemini_cli"} | {"sample_new"}, set())
    assert (covered, total) == (len(builtin), len(builtin)), (
        f"分子须为分母子集，实为 {covered}/{total}")
    assert covered / total <= 1.0


def test_pending_is_excluded_from_numerator():
    """pending 内的内置渠道即使有样本目录也不计入分子。"""
    builtin = _builtin_providers()
    fixtures = {"codearts", "qoder", "raccoon", "zen"}
    assert _covered_providers(fixtures, set()) == {"codearts", "qoder", "raccoon", "zen"}
    assert _covered_providers(fixtures, {"zen"}) == {"codearts", "qoder", "raccoon"}
    assert coverage_summary(fixtures, {"zen"}) == (3, len(builtin))


def test_new_fixture_dir_raises_coverage_without_editing_test(tmp_path):
    """给缺样本的内置渠道补带内容的样本后，覆盖数自动 +1（分母不变）。"""
    builtin = _builtin_providers()
    total = len(builtin)
    root = tmp_path / "fixtures"
    root.mkdir()
    base = ("codearts", "codebuddy", "qoder", "raccoon", "trae")
    for name in base:
        (root / name).mkdir()
        (root / name / "chat-basic.sse").write_text("data: {}\n", encoding="utf-8")
    (root / "gemini_cli").mkdir()  # 非内置样本：不涨分子，删了也不影响
    (root / "gemini_cli" / "chat-basic.sse").write_text("data: {}\n", encoding="utf-8")
    covered, got_total = coverage_summary(_fixture_providers(root), set(PENDING))
    assert (covered, got_total) == (len(set(base) & set(builtin)), total)
    (root / "zen").mkdir()  # 只建空目录：还不算有真实样本
    assert coverage_summary(_fixture_providers(root), set(PENDING) - {"zen"}) == (
        len(set(base) & set(builtin)), total)
    # 放入带内容的样本文件（zen 是内置渠道），本测试不改
    (root / "zen" / "chat-basic.sse").write_text("data: {}\n", encoding="utf-8")
    covered, got_total = coverage_summary(_fixture_providers(root), set(PENDING) - {"zen"})
    assert (covered, got_total) == (len(set(base) & set(builtin)) + 1, total)
    assert f"{covered}/{got_total}" == f"{len(set(base) & set(builtin)) + 1}/{total}"
    (root / "sample_new").mkdir()  # 非内置渠道的目录不涨分子
    assert coverage_summary(_fixture_providers(root), set(PENDING) - {"zen"}) == (
        covered, total)


def test_empty_or_placeholder_fixture_dir_does_not_count(tmp_path):
    """只建目录 / 0 字节文件 / `.gitkeep` 占位都不算已覆盖。"""
    root = tmp_path / "fixtures"
    empty = root / "empty"
    empty.mkdir(parents=True)
    assert not _has_real_samples(empty)

    zero = root / "zero"
    zero.mkdir()
    (zero / "chat-basic.sse").write_bytes(b"")
    assert not _has_real_samples(zero)

    placeholder = root / "placeholder"
    placeholder.mkdir()
    (placeholder / ".gitkeep").write_text("", encoding="utf-8")
    (placeholder / ".DS_Store").write_bytes(b"\x00\x01")
    assert not _has_real_samples(placeholder)

    cached = root / "cached"
    cached.mkdir()
    (cached / "__pycache__").mkdir()
    (cached / "__pycache__" / "sample.pyc").write_bytes(b"x")
    assert not _has_real_samples(cached), "__pycache__ 下的缓存文件不是样本"

    zero_json = root / "zero_json"
    zero_json.mkdir()
    (zero_json / "error-empty.json").write_bytes(b"")
    assert not _has_real_samples(zero_json), "0 字节 .json 不算样本"

    assert _fixture_providers(root) == set(), "占位目录一律不构成覆盖"
    assert coverage_summary(_fixture_providers(root), set(PENDING)) == (
        0, len(_builtin_providers()))


def test_docs_and_cache_do_not_count_as_samples(tmp_path):
    """README-only / 嵌套缓存 / 非白名单后缀都不算样本，非空 .sse / .json 才算。"""
    root = tmp_path / "fixtures"

    docs_only = root / "docs_only"
    (docs_only / "__pycache__").mkdir(parents=True)
    (docs_only / "README.md").write_text("# 只有文档\n", encoding="utf-8")
    (docs_only / "__pycache__" / "sample.pyc").write_bytes(b"x")
    (docs_only / "__pycache__" / "sample.sse").write_bytes(b"data: {}\n")
    (docs_only / "notes.txt").write_text("not a sample", encoding="utf-8")
    (docs_only / "sub").mkdir()
    (docs_only / "sub" / "README.md").write_text("nested doc", encoding="utf-8")
    assert not _has_real_samples(docs_only), "README.md 与非白名单/缓存文件不算样本"

    with_json = root / "with_json"
    with_json.mkdir()
    (with_json / "error-param.json").write_text("{\"code\":1}", encoding="utf-8")
    assert _has_real_samples(with_json), "非空 .json 算样本"

    with_nested_sse = root / "with_nested_sse"
    (with_nested_sse / "nested").mkdir(parents=True)
    (with_nested_sse / "nested" / "chat-basic.sse").write_text("data: {}\n", encoding="utf-8")
    assert _has_real_samples(with_nested_sse), "嵌套目录里的非空 .sse 算样本"


def test_every_builtin_provider_is_covered_or_explicitly_pending():
    """内置渠道要么有非空样本目录，要么在 PENDING 里写明待补原因（删样本即红）。"""
    builtin = set(_builtin_providers())
    fixtures = _fixture_providers()
    pending = set(PENDING)
    assert not pending - builtin, f"PENDING 含未知渠道: {sorted(pending - builtin)}"
    assert not fixtures & pending, "同一渠道不能既在 PENDING 又留样本目录"
    undecided = builtin - fixtures - pending
    assert not undecided, f"这些内置渠道既无样本也未在 PENDING 写原因: {sorted(undecided)}"
    # 口径对所有内置渠道统一生效（不再只对 STREAMS|LEGACY 生效）。
    for provider in fixtures:
        directory = PROVIDER_FIXTURES / provider
        assert directory.is_dir(), f"{provider}: 缺样本目录 {directory}"
        files = sorted(path for path in directory.iterdir() if path.is_file())
        assert files, f"{provider}: 样本目录为空 {directory}"
        for path in files:
            assert path.stat().st_size > 0, f"{provider}: 样本为空文件 {path.name}"


#: 各渠道成功流样本清单（名称, 解析器调用）。opencode_go 三协议各一份。
SUCCESS_SAMPLES: dict[str, tuple[tuple[str, tuple[object, ...]], ...]] = {
    "qoder": (("chat-basic.sse", ()),),
    "codearts": (("chat-basic.sse", ()),),
    "raccoon": (("chat-basic.sse", ()),),
    "zen": (("chat-basic.sse", ()),),
    "kilo": (("chat-basic.sse", ()),),
    "lingxi": (("chat-basic.sse", ()),),
    "qwen_code": (("chat-basic.sse", ()),),
    "minimax_code": (("chat-basic.sse", ()),),
    "codebuddy_intl": (("chat-basic.sse", ()),),
    "opencode_go": (("chat-openai.sse", ("openai",)),
                    ("chat-anthropic.sse", ("anthropic",)),
                    ("chat-gemini.json", ("gemini",))),
}


def _replay(provider: str, text: str, args: tuple[object, ...]) -> list:
    if provider == "opencode_go":
        protocol = args[0]
        if protocol == "gemini":
            return _opencode_go_gemini(text)
        return _opencode_go_stream(text, str(protocol))
    return STREAMS[provider](text)


@pytest.mark.parametrize(
    ("provider", "name", "args"),
    [(provider, name, args)
     for provider, cases in SUCCESS_SAMPLES.items()
     for name, args in cases],
)
def test_success_sample_replays_to_text_and_finish(provider: str, name: str,
                                                  args: tuple[object, ...]):
    text = provider_fixture(provider, name)
    events = _replay(provider, text, args)
    contents = "".join(e.content or "" for e in events if e.kind is EventKind.CONTENT)
    assert contents == EXPECTED_TEXT, f"{provider}/{name}: 增量文本被改坏"
    finishes = [e.finish_reason for e in events if e.kind is EventKind.FINISH]
    assert EXPECTED_FINISH in finishes, f"{provider}/{name}: 结束语义丢失 {finishes}"


@pytest.mark.parametrize(
    ("provider", "name", "expected", "reason"),
    [(provider, *case) for provider, cases in ERROR_CASES.items() for case in cases],
)
def test_error_sample_classifies_as_expected(provider: str, name: str, expected: ErrKind,
                                             reason: str):
    raw = provider_fixture(provider, name)
    body = raw.encode()
    # codearts 的错误体是流内 `data:` 行（HTTP 仍是 200），样本保持线上原样。
    payload = json.loads(raw[5:].strip() if raw.startswith("data:") else raw)
    if provider == "qoder":
        # 「每日计费次数用尽」实测走流内信封 403（HTTP 可能仍是 200）。
        kind = qoder_events.classify_status(403, body)
    elif provider == "codearts":
        # 业务码是流内字符串形态，与 HTTP 400 路径必须同判。
        kind = codearts_events.classify_error_code(payload["error_code"])
        assert codearts_events.classify_status(400, body) is kind
    elif provider == "opencode_go":
        kind = go_client.classify_status(429 if "rate" in name else 401)
    elif provider == "minimax_code":
        kind = minimax_events.classify_status(429 if "rate" in name else 401)
    else:
        kind = raccoon_events.classify_status(429, body)
    assert kind is expected, f"{provider}/{name}: 期望 {expected}，实得 {kind}——{reason}"


def test_hyphen_string_business_code_is_recognized():
    """`{"code":"11-128"}`（字符串 + 连字符分组）必须还原成 11128。

    `base.business_codes` 为它放宽过引号与连字符；漏认的后果不对称：403 会被
    会话失效判据误判成 DEAD 而硬禁用整池好号。qoder 这里无会话失效标记，
    正确分类是可自愈的 SOFT。
    """
    text = provider_fixture("qoder", "error-code-hyphen.json")
    assert business_codes(text) == {11128}, "qoder/error-code-hyphen.json: 连字符码未还原"
    assert qoder_events.classify_status(403, text.encode()) is ErrKind.SOFT
