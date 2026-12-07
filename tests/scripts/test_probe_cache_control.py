"""`scripts/probe_cache_control.py` 的载荷与结论口径。

只测脚本自己的逻辑（不发起任何出站、不读真库）：`run_once` 是唯一碰上游的
入口，这里全部 monkeypatch 成 stub。
"""

from __future__ import annotations

import json

import pytest

from src.provider.base import Event, EventKind
from tests.helpers.paths import load_script

PROBE = load_script("probe_cache_control")


# --------------------------------------------------------------- 载荷形状


def test_cache_payload_covers_all_passthrough_landings():
    """标记必须同时落在 tools / system / 内容块 / tool_result / tool_calls。"""
    payload = PROBE.cache_payload("m")

    assert payload["model"] == "m"
    assert payload["tools"][0]["cache_control"] == PROBE.CACHE_CONTROL
    roles = [message["role"] for message in payload["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    for message in payload["messages"]:
        assert message["content"][0]["cache_control"] == PROBE.CACHE_CONTROL
    assistant = payload["messages"][2]
    assert assistant["cache_control"] == PROBE.CACHE_CONTROL
    assert assistant["tool_calls"][0]["cache_control"] == PROBE.CACHE_CONTROL


def test_cache_payload_plain_drops_every_marker():
    """`--plain` 对照：载荷形状不变，只去掉全部 cache_control。"""
    payload = PROBE.cache_payload("m", plain=True)
    text = json.dumps(payload, ensure_ascii=False)

    assert "cache_control" not in text
    assert [m["role"] for m in payload["messages"]] == [
        "system", "user", "assistant", "tool", "user"]


# --------------------------------------------------------------- 三态判定


@pytest.mark.parametrize(("result", "baseline", "expected"), [
    # 有正文 → 标记被接受
    ({"content": "pong"}, None, ("true", "")),
    # 带标记失败 + plain 成功 → 就是标记被拒（唯一的 false 来源）
    ({"content": "", "error": "code=400"},
     {"content": "pong", "error": ""}, ("false", "marker_rejected:code=400")),
    # 带标记失败 + plain 也失败 → 渠道本身不可用，不是透传能力问题
    ({"content": "", "error": "code=403"},
     {"content": "", "error": "code=403"}, ("unknown", "channel_unavailable:code=403")),
    # 没有对照 → 无法归因，不硬判 false
    ({"content": "", "error": "code=403"}, None,
     ("unknown", "unclassified:code=403")),
    # 空流同样无法判定
    ({"content": ""}, None, ("unknown", "empty_stream")),
])
def test_verdict_three_states(result, baseline, expected):
    assert PROBE.verdict(result, baseline) == expected


# --------------------------------------------------------------- 退出码语义


def test_report_keeps_exit_code_in_sync_with_result(monkeypatch):
    """`exit_code` 字段必须与结论一致：拒 = 2，无法判定 = 1。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials",
                        lambda *a, **k: [("c1", {"token": "t"})])

    async def rejected(*_args, **_kwargs):
        return {"content": "", "error": "code=400"}

    async def ok(*_args, **_kwargs):
        return {"content": "pong", "error": ""}

    monkeypatch.setattr(PROBE, "run_once", rejected)
    report = PROBE.asyncio.run(PROBE.probe("officeace", "glm-5", ":memory:", "x"))
    assert report["passthrough"] == "unknown"  # 对照也失败
    assert report["exit_code"] == PROBE.EXIT_UNKNOWN
    assert "baseline" in report

    monkeypatch.setattr(PROBE, "run_once", ok)
    report = PROBE.asyncio.run(PROBE.probe("officeace", "glm-5", ":memory:", "x"))
    assert report["passthrough"] == "true"
    assert report["exit_code"] == PROBE.EXIT_OK


def test_probe_marker_rejection_sets_exit_code_2(monkeypatch):
    """plain 成功而带标记失败 → passthrough=false，退出码 2（唯一来源）。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials",
                        lambda *a, **k: [("c1", {"token": "t"})])
    calls = {"n": 0}

    async def first_rejected(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"content": "", "error": "code=400 unsupported field"}
        return {"content": "pong", "error": ""}

    monkeypatch.setattr(PROBE, "run_once", first_rejected)
    report = PROBE.asyncio.run(PROBE.probe("raccoon", "sn-glm-5-3", ":memory:", "x"))

    assert report["passthrough"] == "false"
    assert report["failure"].startswith("marker_rejected:")
    assert report["exit_code"] == PROBE.EXIT_REJECTED


def test_probe_dry_run_skips_config_and_credentials(monkeypatch, capsys):
    """干跑不看配置 / 凭证：缺 APP_SECRET 也要能打印载荷摘要。"""
    def boom(*_a, **_k):
        raise AssertionError("干跑不应读取配置或凭证")

    monkeypatch.setattr(PROBE, "load_settings", boom)
    monkeypatch.setattr(PROBE, "load_credentials", boom)
    report = PROBE.asyncio.run(
        PROBE.probe("raccoon", "sn-glm-5-3", ":memory:", "", dry_run=True))

    assert report["dry_run"] is True
    assert report["exit_code"] == PROBE.EXIT_OK
    assert "未发起任何出站" in capsys.readouterr().out


def test_probe_without_credential_reports_readable_reason(monkeypatch):
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials", lambda *a, **k: [])
    report = PROBE.asyncio.run(PROBE.probe("lingxi", "kimi-k3", ":memory:", "x"))

    assert report["passthrough"] == "unknown"
    assert report["failure"].startswith("no_credential:")
    assert report["exit_code"] == PROBE.EXIT_UNKNOWN


def test_probe_virtual_credentials_for_kilo_and_zen(monkeypatch):
    """kilo / zen 的凭证由网关侧持有，库里无行也要继续探。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials", lambda *a, **k: [])
    seen: list[tuple] = []

    async def fake(provider, data, payload, model, proxies):
        seen.append((provider, data))
        return {"content": "pong", "error": ""}

    monkeypatch.setattr(PROBE, "run_once", fake)
    report = PROBE.asyncio.run(PROBE.probe("kilo", "free-model", ":memory:", "x"))

    assert seen == [("kilo", {})]
    assert report["passthrough"] == "true"


def test_probe_wraps_exception_without_traceback(monkeypatch):
    """探针自身抛错（如凭证解不开）→ 一行 `exception:` 原因 + 退出码 1。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials",
                        lambda *a, **k: [("c1", {})])

    async def boom(*_a, **_k):
        raise RuntimeError("凭据格式不对")

    monkeypatch.setattr(PROBE, "run_once", boom)
    report = PROBE.asyncio.run(PROBE.probe("raccoon", "sn-glm-5-3", ":memory:", "x"))

    assert report["failure"] == "exception:RuntimeError:凭据格式不对"
    assert report["exit_code"] == PROBE.EXIT_UNKNOWN


def test_probe_baseline_failure_is_recorded_not_fatal(monkeypatch):
    """对照本身抛错只留痕，不覆盖主结论。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x",
                                               "provider_proxies": ""})())
    monkeypatch.setattr(PROBE, "load_credentials",
                        lambda *a, **k: [("c1", {})])
    calls = {"n": 0}

    async def flaky(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"content": "", "error": "code=400"}
        raise RuntimeError("对照炸了")

    monkeypatch.setattr(PROBE, "run_once", flaky)
    report = PROBE.asyncio.run(PROBE.probe("lingxi", "kimi-k3", ":memory:", "x"))

    assert report["baseline_error"] == "RuntimeError:对照炸了"
    assert report["passthrough"] == "unknown"


# --------------------------------------------------------------- 三家 Provider 装配


@pytest.mark.parametrize("provider", ["officeace", "raccoon", "lingxi"])
def test_provider_impl_imports_submodule(provider):
    """raccoon 的 `__init__` 不 re-export，装配走子模块（回归 AttributeError）。"""
    impl = PROBE._provider_impl(provider, None)
    assert impl.id == provider
    assert impl.client is not None
    assert impl.client._proxy is None


def test_run_once_dispatches_provider_channel(monkeypatch):
    """`run_once` 对三家走 Provider.stream_chat（不是 client），并 aclose。"""
    closed: list[str] = []

    class FakeProvider:
        id = "raccoon"

        async def stream_chat(self, data, payload, model):
            assert data == {"access_token": "t"}
            assert model == "sn-glm-5-3"
            yield Event(kind=EventKind.CONTENT, content="pong")

        async def aclose(self):
            closed.append("raccoon")

    monkeypatch.setattr(PROBE, "_provider_impl",
                        lambda provider, proxy: FakeProvider())
    result = PROBE.asyncio.run(PROBE.run_once(
        "raccoon", {"access_token": "t"}, PROBE.cache_payload("sn-glm-5-3"),
        "sn-glm-5-3", {}))

    assert result["content"] == "pong"
    assert closed == ["raccoon"]


# --------------------------------------------------------------- CLI 入口


def _run_main(monkeypatch, argv):
    monkeypatch.setattr(PROBE.sys, "argv", ["probe", *argv])
    with pytest.raises(SystemExit) as caught:
        PROBE.main()
    return caught.value.code


def test_main_rejects_unknown_provider(monkeypatch, capsys):
    assert _run_main(monkeypatch, ["--provider", "nope"]) == PROBE.EXIT_UNKNOWN_PROVIDER
    assert "未知渠道 nope" in capsys.readouterr().out


def test_main_reports_missing_config_in_one_line(monkeypatch, capsys):
    """缺 APP_SECRET → 一行可读原因 + 退出码 1，不是 pydantic 整栈。"""
    def boom():
        raise ValueError("app_secret\n  Field required")

    monkeypatch.setattr(PROBE, "load_settings", boom)
    assert _run_main(monkeypatch, ["--provider", "officeace",
                                   "--real-upstream"]) == PROBE.EXIT_UNKNOWN
    out = capsys.readouterr().out
    assert "配置不可用（ValueError）" in out
    assert "app_secret Field required" in out


def test_main_wraps_per_provider_environment_error(monkeypatch, capsys):
    """单家探针的环境异常（库未建表等）不中断其余渠道。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x"})())

    def boom(coro, *_a, **_k):
        coro.close()  # 别留未 await 的协程（pytest 会当 ResourceWarning 报）
        raise Exception("no such table: credentials")  # noqa: TRY002

    monkeypatch.setattr(PROBE, "asyncio", type("A", (), {
        "run": staticmethod(boom)})())
    code = _run_main(monkeypatch, ["--provider", "officeace", "--real-upstream"])

    assert code == PROBE.EXIT_UNKNOWN
    assert "环境不可用（Exception）" in capsys.readouterr().err


def test_main_dry_run_needs_no_config(monkeypatch, capsys):
    """默认（干跑）不读配置：`--provider all` 也能给出 10 条载荷摘要。"""
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: (_ for _ in ()).throw(AssertionError("不应读配置")))
    assert _run_main(monkeypatch, ["--provider", "all"]) == PROBE.EXIT_OK
    out = capsys.readouterr().out
    assert out.count("dry-run") == len(PROBE.DEFAULT_MODELS)
