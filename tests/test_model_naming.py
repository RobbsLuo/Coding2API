"""`src.model_naming`：`anthropic/` 前缀与剥前缀的单一来源，两侧等价性基线。

白名单侧（`auth.access.model_allowed`）与执行侧（`engine.model_resolver`）
都必须调用 `split_anthropic_prefix`：本文件的参数化用例把两侧对同一输入的
输出逐条钉死，任何一侧再自己写一份 `partition("/")` 就会立刻对不上。
"""

from __future__ import annotations

import pytest

from src.auth.access import model_allowed
from src.engine.model_resolver import (
    ProviderCatalog,
    resolve,
    strip_anthropic_prefix,
)
from src.model_naming import ANTHROPIC_MODEL_PREFIX, split_anthropic_prefix

# (输入, 期望的 `模型@渠道` 别名；None = 不是合成 id，调用方按原串处理)
ALIAS_CASES = [
    ("glm-5.3", None),                              # 扁平名：不认前缀
    ("anthropic/trae/glm-5.3", "glm-5.3@trae"),     # 标准合成 id
    ("anthropic/kilo/dots-studio/dots-3-note-preview:free",
     "dots-studio/dots-3-note-preview:free@kilo"),  # 模型自身带斜杠
    ("Anthropic/TRAE/glm-5.3", "glm-5.3@trae"),     # 大小写不敏感，渠道归一
    ("Anthropic/MODEL", None),                      # 只有一段，缺模型段
    ("anthropic/", None),                           # 只剩空壳
    ("anthropic", None),                            # 前缀不完整
    ("", None),                                     # 空串
    ("anthropic/trae", None),                       # 缺模型段
    ("anthropic/trae/", None),                      # 模型段为空
    ("anthropic//glm-5.3", None),                   # 渠道段为空
]


@pytest.mark.parametrize(("raw", "expected"), ALIAS_CASES)
def test_split_anthropic_prefix(raw: str, expected: str | None) -> None:
    assert split_anthropic_prefix(raw) == expected


def test_prefix_constant_is_lowercase_namespace() -> None:
    assert ANTHROPIC_MODEL_PREFIX == "anthropic/"


@pytest.mark.parametrize(("raw", "expected"), ALIAS_CASES)
def test_resolver_adds_only_catalog_check(raw: str, expected: str | None) -> None:
    """执行侧 = 纯函数 + 渠道在 catalog 里；剥不出来一律原样返回。"""
    catalog = ProviderCatalog()
    assert strip_anthropic_prefix(raw, catalog) == (expected or raw)


def test_resolver_rejects_channel_outside_catalog() -> None:
    """纯函数不校验渠道，执行侧的 catalog 校验留在调用之后。"""
    assert split_anthropic_prefix("anthropic/nope/glm-5.3") == "glm-5.3@nope"
    assert strip_anthropic_prefix("anthropic/nope/glm-5.3", ProviderCatalog()) == \
        "anthropic/nope/glm-5.3"


# (输入, 白名单条目, 是否放行)：白名单侧对所有输入都与纯函数同口径
ALLOW_CASES = [
    ("anthropic/trae/glm-5.3", "glm-5.3", True),
    ("Anthropic/TRAE/glm-5.3", "glm-5.3", True),      # 大小写不敏感（本次收敛）
    ("anthropic/trae/glm-5.3", "glm-5.3@trae", True),  # 按渠道钉死也放行
    ("anthropic/kilo/dots-studio/dots-3-note-preview:free",
     "dots-studio/dots-3-note-preview:free", True),
    ("anthropic/trae/glm-5.3", "kimi-k3", False),      # 别的模型仍拒绝
    ("Anthropic/MODEL", "anthropic/model", True),      # 形状不全：整串照旧匹配
    ("anthropic/", "anthropic/", True),                # 同上，不造新放行路径
    ("", "glm-5.3", False),                            # 空模型名：fail closed
]


@pytest.mark.parametrize(("raw", "allowed", "expected"), ALLOW_CASES)
def test_allowlist_matches_pure_function(raw: str, allowed: str,
                                         expected: bool) -> None:
    assert model_allowed(raw, allowed) is expected


@pytest.mark.parametrize(("raw", "expected"), ALIAS_CASES)
def test_both_sides_share_one_stripper(raw: str, expected: str | None) -> None:
    """两侧对同一输入的剥离结果一致：白名单放行的模型名正是执行侧解析的模型名。"""
    model_name = expected.split("@", 1)[0] if expected else None
    if model_name is None:
        return
    assert model_allowed(raw, model_name) is True
    assert resolve(raw, "auto", ProviderCatalog()).model == model_name
