"""executor 分档路由：命中 → 换模型，未命中 / 无凭证 → 原模型。"""

from __future__ import annotations

import logging

import pytest

from src.compat.openai.request import parse_chat_request
from src.engine.executor import Executor, ExecutorDeps
from src.engine.model_tier import parse_tier_rules
from src.engine.scheduler import ErrorOutcome, Scheduler
from tests.engine._fallback_support import GOOD, ScriptedProvider
from tests.engine._fallback_support import add_credential as _add
from tests.helpers.chat import chat_request as _request


def _executor(providers, credentials, rules, aliases=None):
    return Executor(ExecutorDeps(
        providers=providers, credentials=credentials,
        scheduler=Scheduler(), default_model="glm-5.2",
        model_aliases=aliases or {}, tier_rules=rules))


def _cheap_credential_id(credentials) -> str:
    """trae 渠道那条凭证的 id（`add` 不返回 id，从列表里挑）。"""
    return next(row["id"] for row in credentials.list_all()
                if row["provider"] == "trae")


def _small_request(model: str = "glm-5.2"):
    return parse_chat_request({"model": model, "max_tokens": 128,
                               "messages": [{"role": "user", "content": "title?"}]})


def test_tier_rules_none_keeps_flat_resolution(repo):
    """未配置分档（None）= 零行为变化。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy")},
                         credentials, None)
    assert executor.resolve_target(_small_request()).model == "glm-5.2"
    db.close()


def test_empty_tier_rules_keep_flat_resolution(repo):
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy")},
                         credentials, lambda: {})
    assert executor.resolve_target(_small_request()).model == "glm-5.2"
    db.close()


@pytest.mark.asyncio
async def test_small_request_routed_to_tier_model(repo, caplog):
    """命中 background 档：模型名切到廉价模型，凭证取自该模型的池。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    cb = ScriptedProvider("codebuddy", [GOOD])
    tr = ScriptedProvider("trae", [GOOD])
    aliases = {"codebuddy": {"glm-5.2": "glm-5.2"},
               "trae": {"glm-4.6-flash": "glm-4.6-flash"}}
    executor = _executor({"codebuddy": cb, "trae": tr},
                         credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         aliases)
    with caplog.at_level(logging.INFO, logger="src.engine.executor"):
        result = await executor.complete(_small_request())
    assert result["choices"][0]["message"]["content"] == "ok"
    # 只打了廉价模型所在的渠道，主模型渠道一次都没动
    assert cb.calls == 0 and tr.models_seen == ["glm-4.6-flash"]
    assert "background" in caplog.text and "glm-4.6-flash" in caplog.text
    db.close()


@pytest.mark.asyncio
async def test_main_request_still_resolves_original_model(repo):
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    cb = ScriptedProvider("codebuddy", [GOOD])
    tr = ScriptedProvider("trae", [GOOD])
    aliases = {"codebuddy": {"glm-5.2": "glm-5.2"},
               "trae": {"glm-4.6-flash": "glm-4.6-flash"}}
    executor = _executor({"codebuddy": cb, "trae": tr},
                         credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         aliases)
    await executor.complete(_request("glm-5.2"))
    assert cb.models_seen == ["glm-5.2"] and tr.calls == 0
    db.close()


def test_tier_model_without_credentials_falls_back_to_request_model(repo, caplog):
    """命中但目标模型无可用凭证：回落原模型 + 可观察日志，不 5xx。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    # 目录确认 ghost-model 不挂在任何候选渠道（无目录时按「未知」放行，见
    # `_fallback_allowed` 同方针）
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy")},
                         credentials,
                         lambda: parse_tier_rules("background:512=ghost-model"),
                         {"codebuddy": {"glm-5.2": "glm-5.2"}})
    with caplog.at_level(logging.WARNING, logger="src.engine.executor"):
        assert executor.resolve_target(_small_request()).model == "glm-5.2"
    assert "无可用上游凭证" in caplog.text and "ghost-model" in caplog.text
    db.close()


def test_tier_rule_with_unknown_provider_falls_back(repo, caplog):
    """档位目标写了未知 `@渠道`：同样回落原模型并记 warning。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy")},
                         credentials,
                         lambda: parse_tier_rules("background:512=cheap@nowhere"))
    with caplog.at_level(logging.WARNING, logger="src.engine.executor"):
        assert executor.resolve_target(_small_request()).model == "glm-5.2"
    assert "未知渠道" in caplog.text
    db.close()


def test_tier_target_respects_provider_binding(repo, caplog):
    """Key 钉了渠道、档位目标不在该渠道：回落原模型而不是抛 400。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    # 目录证明该廉价模型只挂在 codebuddy，而 Key 钉的是 trae
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy"),
                          "trae": ScriptedProvider("trae")},
                         credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         {"codebuddy": {"glm-4.6-flash": "glm-4.6-flash"},
                          "trae": {"glm-5.2": "glm-5.2"}})
    assert executor.resolve_target(_small_request(), "trae").model == "glm-5.2"
    assert "渠道绑定 trae" in caplog.text
    db.close()


def test_tier_target_keeps_tier_when_binding_matches(repo):
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy"),
                          "trae": ScriptedProvider("trae")},
                         credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash@trae"))
    target = executor.resolve_target(_small_request(), "trae")
    assert target.model == "glm-4.6-flash" and target.providers == ("trae",)
    db.close()


def test_tier_target_available_when_one_of_multi_binding_serves(repo, caplog):
    """多选绑定含档位目标所在渠道 → 保留档位并收窄到该渠道（allowed 过滤分支）。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    # 目录证明廉价模型挂在 codebuddy；Key 绑定 codebuddy,trae 覆盖了它
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy"),
                          "trae": ScriptedProvider("trae")},
                         credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         {"codebuddy": {"glm-4.6-flash": "glm-4.6-flash"},
                          "trae": {"glm-5.2": "glm-5.2"}})
    target = executor.resolve_target(_small_request(), "codebuddy,trae")
    assert target.model == "glm-4.6-flash"
    assert target.providers == ("codebuddy",)
    db.close()


def test_tier_rule_with_forced_provider_resolves_that_provider(repo):
    credentials, db = repo
    _add(credentials, "trae", "tr")
    executor = _executor({"trae": ScriptedProvider("trae")},
                         credentials,
                         lambda: parse_tier_rules("think=glm-4.6-flash@trae"))
    request = parse_chat_request({"model": "glm-5.2", "reasoning_effort": "high",
                                  "messages": [{"role": "user", "content": "hi"}]})
    target = executor.resolve_target(request)
    assert target.model == "glm-4.6-flash" and target.providers == ("trae",)
    db.close()


def test_malformed_rule_segment_ignored_at_read_time(repo):
    """读路径宽容：坏段跳过，合法档位照常生效（管理台写入已拦，这里是兜底）。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    executor = _executor({"codebuddy": ScriptedProvider("codebuddy"),
                          "trae": ScriptedProvider("trae")},
                         credentials,
                         lambda: parse_tier_rules("broken;think=i-am-bad"))
    # 坏段的 target 不在目录里 → 回落原模型，不抛异常
    assert executor.resolve_target(_small_request()).model == "glm-5.2"
    db.close()


@pytest.mark.asyncio
async def test_stream_routes_small_request_to_tier_model(repo):
    """流式出口同样走 resolve_target，分档对三个出口一致生效。"""
    credentials, db = repo
    _add(credentials, "trae", "tr")
    tr = ScriptedProvider("trae", [GOOD])
    executor = _executor({"trae": tr}, credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"))
    frames = [frame async for frame in executor.stream(_small_request())]
    assert frames and tr.models_seen == ["glm-4.6-flash"]
    db.close()


@pytest.mark.asyncio
async def test_stream_tier_falls_back_to_original_when_no_credentials(repo):
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    cb = ScriptedProvider("codebuddy", [GOOD])
    executor = _executor({"codebuddy": cb}, credentials,
                         lambda: parse_tier_rules("background:512=ghost-model"),
                         {"codebuddy": {"glm-5.2": "glm-5.2"}})
    frames = [frame async for frame in executor.stream(_small_request())]
    assert frames and cb.models_seen == ["glm-5.2"]
    db.close()



@pytest.mark.parametrize("blocked", ["disabled", "paused", "whitelist"])
def test_tier_falls_back_when_only_credential_is_unselectable(repo, caplog, blocked):
    """档位目标只有「选不了」的号（硬禁用 / 暂停 / 白名单排除）→ 回落原模型。

    判档位可用性必须与选号同口径：否则档位照切、选号 0 个候选，小请求从
    「降级失败」变成 503（回归：`all_rows(selectable_only=False)` 只看行数）。
    """
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    cheap_id = _cheap_credential_id(credentials)
    aliases = {"codebuddy": {"glm-5.2": "glm-5.2"},
               "trae": {"glm-4.6-flash": "glm-4.6-flash"}}
    if blocked == "paused":
        credentials.set_enabled(cheap_id, False)
    elif blocked == "whitelist":
        credentials.apply_credential_edit(cheap_id, allowed_models="other-*")
    else:
        credentials.save_error(cheap_id, ErrorOutcome(disabled=True))
    cb = ScriptedProvider("codebuddy", [GOOD])
    tr = ScriptedProvider("trae", [GOOD])
    executor = _executor({"codebuddy": cb, "trae": tr}, credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         aliases)
    with caplog.at_level(logging.WARNING, logger="src.engine.executor"):
        assert executor.resolve_target(_small_request()).model == "glm-5.2"
    assert "无可用上游凭证" in caplog.text
    db.close()


@pytest.mark.asyncio
async def test_stream_tier_skips_unselectable_credential(repo):
    """端到端：廉价号全不可选时小请求照原模型成功，不 503。"""
    credentials, db = repo
    _add(credentials, "codebuddy", "cb")
    _add(credentials, "trae", "tr")
    credentials.set_enabled(_cheap_credential_id(credentials), False)
    cb = ScriptedProvider("codebuddy", [GOOD])
    tr = ScriptedProvider("trae", [GOOD])
    executor = _executor({"codebuddy": cb, "trae": tr}, credentials,
                         lambda: parse_tier_rules("background:512=glm-4.6-flash"),
                         {"codebuddy": {"glm-5.2": "glm-5.2"},
                          "trae": {"glm-4.6-flash": "glm-4.6-flash"}})
    frames = [frame async for frame in executor.stream(_small_request())]
    assert frames and cb.models_seen == ["glm-5.2"] and tr.calls == 0
    db.close()
