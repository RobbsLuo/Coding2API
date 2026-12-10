"""引擎出口的流式 usage 注入（`stream_options.include_usage`）。

上游多数只在该字段存在时才在末帧回 usage（raccoon `events.py` 模块注释明写
「没有就完全没有」）；缺了它 `estimate_cost_usd` 返回 None，成本列与 Key 日
额度判定全为 NULL。注入放在引擎出口统一做，各渠道只声明 `openai_stream_body`。
"""

from __future__ import annotations

import pytest

from src.compat.openai.request import parse_chat_request
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.executor import Executor, ExecutorDeps
from src.engine.scheduler import Scheduler
from src.provider.base import Event, EventKind, Usage, carries_openai_stream_options
from tests.helpers.chat import chat_request
from tests.helpers.constants import SECRET
from tests.helpers.events import GOOD

PROVIDERS = ("raccoon", "zen", "kilo", "qwen_code", "generic")

GOOD_WITH_USAGE = [
    *GOOD,
    Event(kind=EventKind.USAGE, usage=Usage(input_tokens=3, output_tokens=2)),
]


class CapturingProvider:
    """按渠道 id 抓下游 payload 的 provider 替身（可选声明 OpenAI 出口）。"""

    def __init__(self, provider_id: str, *, openai_body: bool | None) -> None:
        self.id = provider_id
        # None = 不声明该属性（模拟 Anthropic / Gemini 等非 OpenAI 形状出口）
        if openai_body is not None:
            self.openai_stream_body = openai_body
        self.payloads: list[dict] = []

    async def stream_chat(self, _credential_data, payload, _model):
        self.payloads.append(payload)
        for event in GOOD_WITH_USAGE:
            yield event

    def list_models(self, _credential_data):
        return []


@pytest.fixture()
def repo(tmp_path):
    db = Database(tmp_path / "stream_usage.sqlite3")
    apply_schema(db.connect())
    yield CredentialRepository(db, CredentialCipher(SECRET))
    db.close()


def _executor(repo, provider, **deps) -> Executor:
    repo.add(provider=provider.id, credential_data={"accessToken": "a"})
    return Executor(ExecutorDeps(providers={provider.id: provider}, credentials=repo,
                                 scheduler=Scheduler(), default_model="glm-5.2", **deps))


def _request(stream: bool, model: str = "glm-5.2", **extra):
    return parse_chat_request({"messages": [{"role": "user", "content": "hi"}],
                              "model": model, "stream": stream, **extra})


@pytest.mark.parametrize("provider_id", PROVIDERS)
async def test_stream_request_gets_include_usage(repo, provider_id):
    """五个 OpenAI 兼容渠道：流式请求出站载荷带 include_usage=true。"""
    provider = CapturingProvider(provider_id, openai_body=True)
    [_ async for _ in _executor(repo, provider).stream(_request(True), username="u")]
    assert provider.payloads[-1]["stream_options"] == {"include_usage": True}


async def test_injected_on_every_rotation_attempt(repo):
    """换号重试每轮都从原文重算，故每次尝试都带该字段（不漏第二次）。"""
    class Rotating(CapturingProvider):
        def __init__(self) -> None:
            super().__init__("raccoon", openai_body=True)

        async def stream_chat(self, credential_data, payload, model):
            if len(self.payloads) == 0:
                # 首轮记下载荷再抛 SOFT：换号后第二轮必须同样带该字段
                self.payloads.append(payload)
                raise _Boom()
            async for event in super().stream_chat(credential_data, payload, model):
                yield event

    provider = Rotating()
    executor = _executor(repo, provider)
    repo.add(provider=provider.id, credential_data={"accessToken": "b"})
    [_ async for _ in executor.stream(_request(True), username="u")]
    assert [p["stream_options"] for p in provider.payloads] == [
        {"include_usage": True}, {"include_usage": True}]


class _Boom(Exception):
    def kind(self):
        from src.provider.base import ErrKind
        return ErrKind.SOFT


async def test_client_false_is_respected(repo):
    """客户端显式 false：setdefault 语义，不覆盖客户端意图。"""
    provider = CapturingProvider("zen", openai_body=True)
    request = _request(True, stream_options={"include_usage": False})
    [_ async for _ in _executor(repo, provider).stream(request, username="u")]
    assert provider.payloads[-1]["stream_options"] == {"include_usage": False}


async def test_client_extra_stream_options_are_kept(repo):
    """客户端自带的其它 stream_options 键原样保留，只补缺失的那个。"""
    provider = CapturingProvider("kilo", openai_body=True)
    request = _request(True, stream_options={"chunk_size": 7})
    [_ async for _ in _executor(repo, provider).stream(request, username="u")]
    assert provider.payloads[-1]["stream_options"] == {"chunk_size": 7,
                                                      "include_usage": True}


async def test_non_stream_request_payload_untouched(repo):
    """stream=false：不新增 stream_options，载荷与改动前逐字节一致。"""
    provider = CapturingProvider("qwen_code", openai_body=True)
    await _executor(repo, provider).complete(_request(False), username="u")
    assert "stream_options" not in provider.payloads[-1]


async def test_default_stream_request_without_flag_gets_nothing(repo):
    """缺省 stream（= 非流式）同样不注入。"""
    provider = CapturingProvider("generic", openai_body=True)
    request = parse_chat_request({"messages": [{"role": "user", "content": "hi"}],
                                  "model": "glm-5.2"})
    await _executor(repo, provider).complete(request, username="u")
    assert "stream_options" not in provider.payloads[-1]


async def test_non_openai_channel_is_not_injected(repo):
    """未声明 openai_stream_body（Anthropic / Gemini 形状）的渠道不注入。"""
    provider = CapturingProvider("minimax_code", openai_body=None)
    [_ async for _ in _executor(repo, provider).stream(
        _request(True, "glm-5.2@minimax_code"), username="u")]
    assert "stream_options" not in provider.payloads[-1]


async def test_channel_declaring_false_is_not_injected(repo):
    """显式 False 与缺省等价（已自行注入的 codebuddy 走这条）。"""
    # codebuddy 在自己的 `prepare_body` 里已显式注入，故不声明、引擎不重复改写
    provider = CapturingProvider("codebuddy", openai_body=False)
    [_ async for _ in _executor(repo, provider).stream(
        _request(True, "glm-5.2@codebuddy"), username="u")]
    assert "stream_options" not in provider.payloads[-1]


async def test_hot_switch_off_disables_injection(repo):
    """热更开关关闭 → 不注入；开关是零参 callable，运行时切换即时生效。"""
    provider = CapturingProvider("raccoon", openai_body=True)
    enabled = {"value": True}
    executor = _executor(repo, provider, stream_usage_include=lambda: enabled["value"])
    [_ async for _ in executor.stream(_request(True), username="u")]
    assert provider.payloads[-1]["stream_options"] == {"include_usage": True}
    enabled["value"] = False
    [_ async for _ in executor.stream(_request(True), username="u")]
    assert "stream_options" not in provider.payloads[-1]
    enabled["value"] = True
    [_ async for _ in executor.stream(_request(True), username="u")]
    assert provider.payloads[-1]["stream_options"] == {"include_usage": True}


async def test_request_raw_is_not_mutated(repo):
    """出站副本：`request.raw` 是会话粘性指纹与续写的输入，不能被就地改写。"""
    provider = CapturingProvider("raccoon", openai_body=True)
    request = _request(True)
    [_ async for _ in _executor(repo, provider).stream(request, username="u")]
    assert "stream_options" in provider.payloads[-1]
    assert "stream_options" not in request.raw


async def test_non_dict_stream_options_shape_is_left_alone(repo):
    """坏形状（非 dict）交给上游裁决：本层不把畸形体改写成合法体。"""
    provider = CapturingProvider("zen", openai_body=True)
    executor = _executor(repo, provider)
    payload = {"messages": [], "stream": True, "stream_options": ["bad"]}
    assert executor._with_stream_usage(payload, "zen", True) == payload


def test_carries_openai_stream_options_only_accepts_true():
    """声明式默认：缺省 / 非 True 一律视为非 OpenAI 出口。"""
    class Nothing:
        pass

    class Declared:
        openai_stream_body = True

    class Falsy:
        openai_stream_body = "yes"

    assert carries_openai_stream_options(Declared()) is True
    assert carries_openai_stream_options(Nothing()) is False
    assert carries_openai_stream_options(Falsy()) is False


def test_unknown_provider_id_is_not_injected():
    """选号失败/未知渠道（provider 不在装配表里）时不炸，也不注入。"""
    executor = Executor(ExecutorDeps(providers={}, credentials=object(),
                                     scheduler=Scheduler(), default_model="m"))
    payload = {"messages": [], "stream": True}
    assert executor._with_stream_usage(payload, None, True) == payload
    assert executor._with_stream_usage(payload, "missing", True) == payload
    assert chat_request() is not None
