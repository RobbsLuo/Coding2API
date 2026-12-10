"""OpenAI 兼容渠道的 `openai_stream_body` 声明（COD-173 回归护栏）。

注入点统一在引擎出口（`executor._with_stream_usage`），渠道只声明自己是原生
OpenAI 形状。这里钉死五条必须声明的渠道，以及三条**不得**声明的例外：

* codebuddy：`prepare_body` 已显式注入，引擎再补属于重复改写；
* minimax_code：Anthropic Messages 形状；
* generic 的 `#anthropic` 实例：同一类形状，按实例的 `client.protocol` 判定。
"""

from __future__ import annotations

import pytest

from src.provider.base import carries_openai_stream_options
from src.provider.codebuddy.client import CodeBuddyProvider
from src.provider.generic.client import GenericClient, GenericProvider
from src.provider.kilo.client import KiloProvider
from src.provider.minimax_code import MiniMaxCodeProvider
from src.provider.qwen_code import QwenCodeProvider
from src.provider.raccoon.client import RaccoonProvider
from src.provider.zen.client import ZenProvider

OPENAI_CHANNELS = {
    "raccoon": RaccoonProvider,
    "zen": ZenProvider,
    "kilo": KiloProvider,
    "qwen_code": QwenCodeProvider,
}


@pytest.mark.parametrize("provider_id", sorted(OPENAI_CHANNELS))
def test_openai_channel_declares_stream_body(provider_id):
    """五个 provider：声明 OpenAI 出口，引擎才会补 include_usage。

    （generic 单独一条：它是实例级判定，见下。）
    """
    assert carries_openai_stream_options(OPENAI_CHANNELS[provider_id]()) is True


def test_generic_declares_stream_body_for_openai_protocol():
    provider = GenericProvider(client=GenericClient(endpoint="https://x/v1"))
    assert carries_openai_stream_options(provider) is True


def test_generic_anthropic_instance_does_not_declare():
    """`#anthropic` 实例出口是 Messages 形状，不认 stream_options。"""
    provider = GenericProvider(
        client=GenericClient(endpoint="https://x/anthropic", protocol="anthropic"))
    assert carries_openai_stream_options(provider) is False


def test_codebuddy_is_excluded_because_it_injects_itself():
    """codebuddy 的 `prepare_body` 已显式注入，引擎不再重复改写。"""
    assert carries_openai_stream_options(CodeBuddyProvider()) is False


def test_minimax_code_is_excluded_anthropic_shaped():
    assert carries_openai_stream_options(MiniMaxCodeProvider()) is False
