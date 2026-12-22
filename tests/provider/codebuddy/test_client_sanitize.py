"""CodeBuddy 客户端：渠道标记（prompt 角色/文本块）净化。"""

from __future__ import annotations


def test_sanitize_channel_markers_neutralizes_prompt_roles_only():
    """system/assistant 正文替换为占位符；user/tool 与非正文位置不动。"""
    from src.provider.codebuddy.client import CHANNEL_MARKERS, sanitize_channel_markers

    marker = CHANNEL_MARKERS[0]
    body = {"messages": [
        {"role": "system", "content": f"前缀 {marker} 后缀"},
        {"role": "assistant", "content": marker},
        {"role": "user", "content": marker},                      # user 不动
        {"role": "tool", "tool_call_id": "t", "content": marker},  # tool 不动
        {"role": "assistant", "tool_calls": [{"id": "c", "type": "function",
                                             "function": {"name": "f",
                                                          "arguments": f'"{marker}"'}}]},
    ]}
    hits = sanitize_channel_markers(body)
    assert hits == 2
    assert body["messages"][0]["content"] == "前缀 [external-client-identity] 后缀"
    assert body["messages"][1]["content"] == "[external-client-identity]"
    assert body["messages"][2]["content"] == marker
    assert body["messages"][3]["content"] == marker
    args = body["messages"][4]["tool_calls"][0]["function"]["arguments"]
    assert marker in args                          # tool_calls 参数不动

def test_sanitize_channel_markers_neutralizes_text_blocks():
    """content 为文本块列表时逐块中和（2026-09-21 实测块形态指纹同样 11128）。"""
    from src.provider.codebuddy.client import CHANNEL_MARKERS, sanitize_channel_markers

    marker = CHANNEL_MARKERS[0]
    body = {"messages": [
        {"role": "system", "content": [
            {"type": "text", "text": f"前缀 {marker} 后缀"},
            {"type": "text", "text": "无指纹"},
            {"type": "image_url", "image_url": {"url": marker}},  # 非文本块不动
            {"type": "text", "text": 123},                        # 非 str 不动
            "junk",                                               # 非 dict 不动
        ]},
        {"role": "assistant", "content": [
            {"type": "text", "text": marker},
            {"type": "text", "text": f"{marker} x{marker}"},
        ]},
        {"role": "user", "content": [{"type": "text", "text": marker}]},  # user 不动
    ]}
    assert sanitize_channel_markers(body) == 4
    blocks = body["messages"][0]["content"]
    assert blocks[0]["text"] == "前缀 [external-client-identity] 后缀"
    assert blocks[1]["text"] == "无指纹"
    assert blocks[2]["image_url"]["url"] == marker
    assert blocks[3]["text"] == 123
    assert blocks[4] == "junk"
    assistant_blocks = body["messages"][1]["content"]
    assert assistant_blocks[0]["text"] == "[external-client-identity]"
    assert assistant_blocks[1]["text"] == "[external-client-identity] x[external-client-identity]"
    assert body["messages"][2]["content"][0]["text"] == marker

def test_sanitize_covers_at_path_marker_pair():
    """`@路径` 指纹族：两句各自 200，同块同现才拦（2026-10-31 真机复现）。

    本仓逐串独立替换，天然拆散配对；这里只锁「两条都已入表且都会被洗」，
    防止后续有人把新增 marker 误删。
    """
    from src.provider.codebuddy.client import CHANNEL_MARKERS, sanitize_channel_markers

    first = "Tokens prefixed with @ are paths the user explicitly referenced"
    second = "Relative paths resolve from the workspace root"
    assert first in CHANNEL_MARKERS and second in CHANNEL_MARKERS

    body = {"messages": [{"role": "system", "content": f"{first}\n{second}"}]}
    assert sanitize_channel_markers(body) == 2
    assert body["messages"][0]["content"] == (
        "[external-client-identity]\n[external-client-identity]")


def test_sanitize_channel_markers_counts_repeats_and_skips_noise():
    """同条消息多指纹多出处计数；非 list/非 dict/非 str content 安全跳过。"""
    from src.provider.codebuddy.client import CHANNEL_MARKERS, sanitize_channel_markers

    a, b = CHANNEL_MARKERS[1], CHANNEL_MARKERS[2]
    body = {"messages": [
        "junk",
        {"role": "assistant", "content": None},
        {"role": "assistant"},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": {"list": "content"}},
        {"role": "assistant", "content": f"{a} 中间 {b} 结尾 {a}"},
    ]}
    assert sanitize_channel_markers(body) == 3
    assert body["messages"][5]["content"] == (
        "[external-client-identity] 中间 [external-client-identity] 结尾 "
        "[external-client-identity]")

    assert sanitize_channel_markers({}) == 0
    assert sanitize_channel_markers({"messages": "nope"}) == 0


def test_sanitize_channel_markers_covers_tool_descriptions():
    """`tools[].function.description` 是同一类指纹的高发区（客户端写进去的
    「你是 Claude Code…」），不洗会被上游整单 11128 拒。

    `parameters` 属模型调用契约，逐串替换会改坏枚举/示例值，故不动。
    """
    from src.provider.codebuddy.client import CHANNEL_MARKERS, sanitize_channel_markers

    marker = CHANNEL_MARKERS[0]
    body = {"messages": [], "tools": [
        {"type": "function", "function": {
            "name": "f", "description": f"说明 {marker} 结束",
            "parameters": {"type": "object", "description": marker}}},
        {"type": "function", "function": {"name": "bare"}},          # 无 description
        {"type": "function", "function": {"name": "g", "description": 5}},
        {"type": "function", "function": {"name": "clean",
                                          "description": "无指纹"}},
        {"type": "function", "function": "not-a-dict"},
        "junk",
        {"function": {"description": marker}},                       # 无 type 也洗
    ]}
    assert sanitize_channel_markers(body) == 2
    tools = body["tools"]
    assert tools[0]["function"]["description"] == "说明 [external-client-identity] 结束"
    assert tools[0]["function"]["parameters"]["description"] == marker
    assert tools[1]["function"] == {"name": "bare"}
    assert tools[2]["function"]["description"] == 5
    assert tools[3]["function"]["description"] == "无指纹"
    assert tools[4]["function"] == "not-a-dict"
    assert tools[5] == "junk"
    assert tools[6]["function"]["description"] == "[external-client-identity]"


def test_sanitize_channel_markers_tolerates_bad_tools_shape():
    """`tools` 非数组 / 元素非 dict 时不炸（出站载荷可能来自宽松客户端）。"""
    from src.provider.codebuddy.client import sanitize_channel_markers

    assert sanitize_channel_markers({"messages": [], "tools": "nope"}) == 0
    assert sanitize_channel_markers({"messages": [], "tools": [5, None]}) == 0


def test_sanitize_strips_dsh_tool_guidance_paragraphs():
    """DSH 部署指令里的文件工具指导段整段摘掉（2026-12-16 CN 11128 真机复现）。

    强特征命中才动手；强/弱特征段落一起摘，persona 与其余段落保留；
    缺 extra 的强特征短语（如单独一句 Use the read tool only.）不误判。
    """
    from src.provider.codebuddy.client import sanitize_channel_markers

    system = "\r\n\r\n".join([
        "You are a coding agent powered by the test model.",
        "Tokens prefixed with @ are paths the user explicitly referenced. "
        "Relative paths resolve from the workspace root.",
        "Use the read tool - not shell commands like cat, sed, head, or tail - "
        "to inspect text files. Use offset and limit.",
        "Read an existing file before overwriting it with write and prefer edit.",
        "Use the read tool only.",
        "Prefer apply_patch over separate edit calls for multi-file changes.",
        "Use the glob tool - not shell find - to discover files.",
        "Use the grep tool - not shell grep or rg - to search.",
        "Non-zero exits are reported as `[exit code: N]`; investigate first.",
        "Read a file before editing it unless you just created or edited it in this session.",
        "Track every background job id you start.",
    ])
    body = {"messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": "Use the read tool - not shell commands like cat"},
    ]}
    assert sanitize_channel_markers(body) == 8
    out = body["messages"][0]["content"]
    assert "You are a coding agent powered by the test model." in out
    assert "Use the read tool only." in out
    assert "Track every background job id you start." in out
    assert "Tokens prefixed with @" not in out
    assert "not shell commands like cat" not in out
    assert "Read an existing file" not in out
    assert "Prefer apply_patch" not in out
    assert "Use the glob tool" not in out
    assert "Use the grep tool" not in out
    assert "Non-zero exits" not in out
    assert "Read a file before editing" not in out
    assert body["messages"][1]["content"] == "Use the read tool - not shell commands like cat"


def test_sanitize_keeps_dsh_guidance_without_strong_marker():
    """只有弱特征、没有强特征时不当成 DSH 部署指令，原样放行。"""
    from src.provider.codebuddy.client import sanitize_channel_markers

    weak = "Read an existing file before overwriting it with write and prefer edit."
    body = {"messages": [{"role": "system", "content": weak}]}
    assert sanitize_channel_markers(body) == 0
    assert body["messages"][0]["content"] == weak


def test_sanitize_does_not_clear_system_prompt_when_all_guidance():
    """整条 system 都是 DSH 指导段时摘完成空 → 回落原文，不清空 system。"""
    from src.provider.codebuddy.client import sanitize_channel_markers

    only = "Prefer apply_patch over separate edit calls for multi-file changes."
    body = {"messages": [{"role": "system", "content": only}]}
    assert sanitize_channel_markers(body) == 0
    assert body["messages"][0]["content"] == only


def test_sanitize_neutralizes_deepseek_harness_identity():
    """DSH 身份声明大小写 / 空格 / 连字符变体都替换；user 与 parameters 不动。"""
    from src.provider.codebuddy.client import sanitize_channel_markers

    body = {
        "messages": [
            {"role": "system", "content": "You are powered by DeepSeek Harness."},
            {"role": "assistant", "content": [
                {"type": "text", "text": "DEEPSEEK HARNESS / deepseek-harness"},
            ]},
            {"role": "user", "content": "DeepSeek Harness"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "f", "description": "Follows deepseek harness rules",
            "parameters": {"type": "object", "description": "DeepSeek Harness"}}}],
    }
    assert sanitize_channel_markers(body) == 4
    assert body["messages"][0]["content"] == "You are powered by [external-client-identity]."
    assert body["messages"][1]["content"][0]["text"] == (
        "[external-client-identity] / [external-client-identity]")
    assert body["messages"][2]["content"] == "DeepSeek Harness"
    function = body["tools"][0]["function"]
    assert function["description"] == "Follows [external-client-identity] rules"
    assert function["parameters"]["description"] == "DeepSeek Harness"


async def test_stream_chat_credential_sanitize_three_state_priority(monkeypatch):
    """凭证级 > 全局：三态优先级 + 跳过时 sanitize_channel_markers 不被调用。

    - 凭证缺省（None）→ 跟随实例级全局 `self.sanitize_markers`；
    - 凭证 False → 覆盖全局开（出站正文逐字节不变，清洗函数不调）；
    - 凭证 True → 覆盖全局关（照样清洗）。
    """
    import httpx

    from src.provider.codebuddy.client import (
        CodeBuddyClient,
        CodeBuddyCredential,
        sanitize_channel_markers,
    )
    from tests.provider.codebuddy._support import fixture

    marker = "Main branch (you will usually use this for PRs):"

    def fresh_payload() -> dict:
        return {"messages": [
            {"role": "system", "content": "s"},
            {"role": "assistant", "content": f"见 {marker}"},
            {"role": "user", "content": "hi"},
        ]}

    def run(global_on: bool, credential_sanitize):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json as _json

            captured["body"] = _json.loads(request.read())
            return httpx.Response(200, text=fixture("chat-basic.sse"))

        client = CodeBuddyClient(
            stream_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
            short_client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=None),
            sanitize_markers=global_on)
        return client, captured

    async def send(client, captured, credential_sanitize):
        credential = CodeBuddyCredential(
            bearer_token="t", sanitize_markers=credential_sanitize)
        _ = [e async for e in client.stream_chat(
            credential, fresh_payload(), "m", sanitize_markers=credential_sanitize)]
        return captured["body"]

    # ① 全局开 + 凭证缺省 → 跟随全局 → 清洗
    client, captured = run(True, None)
    body = await send(client, captured, None)
    assert body["messages"][1]["content"] == "见 [external-client-identity]"

    # ② 全局开 + 凭证显式关 → 跳过清洗：正文逐字节不变，且不调清洗函数
    calls: list[dict] = []
    original = sanitize_channel_markers

    def spy(body: dict, rules=None) -> int:
        calls.append(body)
        return original(body, rules)

    monkeypatch.setattr(
        "src.provider.codebuddy.client.sanitize_channel_markers", spy)
    client, captured = run(True, False)
    body = await send(client, captured, False)
    assert body["messages"][1]["content"] == f"见 {marker}"
    assert calls == []

    # ③ 全局关 + 凭证显式开 → 覆盖强制清洗
    client, captured = run(False, True)
    body = await send(client, captured, True)
    assert body["messages"][1]["content"] == "见 [external-client-identity]"
    assert len(calls) == 1

    # ④ 全局关 + 凭证缺省 → 跟随全局关 → 跳过
    calls.clear()
    client, captured = run(False, None)
    body = await send(client, captured, None)
    assert body["messages"][1]["content"] == f"见 {marker}"
    assert calls == []


async def test_provider_stream_chat_passes_credential_sanitize(monkeypatch):
    """Provider 从 credential_data 解析三态并透传给 client.stream_chat。"""
    import httpx

    from src.provider.codebuddy.client import CodeBuddyProvider
    from tests.provider.codebuddy._support import fixture

    def make_provider():
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=fixture("chat-basic.sse"))

        from tests.provider.codebuddy._support import client as _client

        return CodeBuddyProvider(client=_client(handler), pacer=None)

    async def run(credential_data: dict) -> str:
        provider = make_provider()
        captured: dict = {}

        async def fake_stream(credential, payload, model, *, sanitize_markers=None):
            captured["sanitize"] = sanitize_markers
            yield GOOD_EVENT

        provider.client.stream_chat = fake_stream  # type: ignore[method-assign]
        _ = [e async for e in provider.stream_chat(credential_data, {}, "m")]
        return captured["sanitize"]

    from src.provider.base import Event, EventKind

    GOOD_EVENT = Event(kind=EventKind.FINISH)
    assert await run({"bearer_token": "t", "sanitize_markers": False}) is False
    assert await run({"bearer_token": "t", "sanitize_markers": True}) is True
    assert await run({"bearer_token": "t"}) is None
    assert await run({"bearer_token": "t", "sanitize_markers": "false"}) is None


def test_set_sanitize_only_touches_one_key():
    """set_sanitize 只改一键，保留未识别字段与其余字段（导出/再导入可逆）。"""
    from src.provider.codebuddy.client import CodeBuddyProvider

    provider = CodeBuddyProvider()
    original = {"bearer_token": "t", "unknown_field": {"nested": 1},
                "sanitize_markers": True}
    on = provider.set_sanitize(original, False)
    assert on == {"bearer_token": "t", "unknown_field": {"nested": 1},
                  "sanitize_markers": False}
    # 不改调用方传入的 dict
    assert original["sanitize_markers"] is True
    cleared = provider.set_sanitize(on, None)
    assert cleared["sanitize_markers"] is None
    assert cleared["unknown_field"] == {"nested": 1}
