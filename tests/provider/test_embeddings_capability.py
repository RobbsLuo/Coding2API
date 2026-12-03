"""向量能力是**显式声明**：`supports_embeddings` 标记，不是方法存在性探测。

本仓只有真正实现了上游 `POST /embeddings` 的渠道该置 True。这条测试是那条约
束的守护：给某渠道补个 `create_embeddings` 桩不再静默变成可路由（必须同时改
显式标记），反过来声明了 True 就必须真有实现（否则调用一打就 400）。
"""

from __future__ import annotations

import pytest

from src.provider import base
from src.provider.codearts import CodeArtsProvider
from src.provider.codebuddy.client import CodeBuddyProvider
from src.provider.codebuddy.intl import CodeBuddyIntlProvider
from src.provider.generic.client import GenericProvider
from src.provider.kilo.client import KiloProvider
from src.provider.lingxi import LingxiProvider
from src.provider.officeace import OfficeAceProvider
from src.provider.qoder import QoderProvider
from src.provider.raccoon.client import RaccoonProvider
from src.provider.trae.client import TraeProvider
from src.provider.zen.client import ZenProvider

# 本仓全部渠道实现（含 CodeBuddy 国际站这份子类；`generic` 的多实例与内置那条
# 同构，故按类覆盖即可）。值是渠道 id 的**默认值**（dataclass `slots=True` 后类属性
# 是 slot 描述符，取不到字符串），多实例的自定义 id 由构造参数给，与能力无关。
PROVIDERS = {
    CodeArtsProvider: "codearts",
    CodeBuddyIntlProvider: "codebuddy-intl",
    CodeBuddyProvider: "codebuddy",
    GenericProvider: "generic",
    KiloProvider: "kilo",
    LingxiProvider: "lingxi",
    OfficeAceProvider: "officeace",
    QoderProvider: "qoder",
    RaccoonProvider: "raccoon",
    TraeProvider: "trae",
    ZenProvider: "zen",
}

# 声明向量能力的渠道集合：zen（`/inference/openai/v1/embeddings` 透传）与
# generic（标准 OpenAI `{base}/embeddings`，含全部多实例）。
# 新增渠道要进这个集合，必须同时真的实现 `create_embeddings`。
DECLARED = {"zen", "generic"}


def _declaring() -> set[str]:
    return {pid for cls, pid in PROVIDERS.items()
            if base.supports_embeddings(cls)}


def test_only_zen_and_generic_declare_embeddings() -> None:
    assert _declaring() == DECLARED


@pytest.mark.parametrize("cls", PROVIDERS, ids=lambda cls: cls.__name__)
def test_declared_capability_matches_real_implementation(cls) -> None:
    """声明与实现必须同时成立，堵住「补个桩就静默可路由」/「声明了却没实现」。"""
    implements = callable(getattr(cls, "create_embeddings", None))
    assert base.supports_embeddings(cls) is implements


def test_supports_embeddings_defaults_to_false() -> None:
    """未声明该属性的渠道 / 替身 / None 一律视为不支持（声明式默认）。"""
    assert base.supports_embeddings(object()) is False
    assert base.supports_embeddings(None) is False

    class Stub:
        async def create_embeddings(self, *_args, **_kwargs):
            return {}

    # 有桩不算数：能力是声明出来的。
    assert base.supports_embeddings(Stub()) is False


def test_protocol_declares_the_marker() -> None:
    """`Provider` 协议上必须有这个可选能力标记（文档锚点，非 `create_embeddings` 方法）。"""
    assert "supports_embeddings" in base.Provider.__annotations__
    assert not hasattr(base.Provider, "create_embeddings")