"""`scripts/probe_image_video_export.py` 的请求构造 / 回包解析 / 三态判定。

只测脚本自己的逻辑（不发起任何出站、不读真库）：真发请求的入口是 `probe`，
全部用 `httpx.MockTransport` 打桩；凭证读取用假的 `Database` / `CredentialCipher`。
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.helpers.paths import load_script

PROBE = load_script("probe_image_video_export")


# --------------------------------------------------------------- 请求构造


def test_endpoint_url_uses_provider_root():
    assert (PROBE.endpoint_url("/zen/v1", "images")
            == "https://opencode.ai/zen/v1/images/generations")
    assert (PROBE.endpoint_url("/zen/v1", "videos")
            == "https://opencode.ai/zen/v1/videos/generations")


def test_build_payload_images_has_minimal_fields():
    payload = PROBE.build_payload("m", "images")
    assert payload == {"model": "m", "prompt": PROBE.PROMPT,
                       "n": 1, "size": "256x256", "response_format": "url"}


def test_build_payload_videos_only_prompt():
    """videos 只认 `prompt`：不带 size/n 这类 images 专属字段。"""
    assert PROBE.build_payload("m", "videos") == {"model": "m", "prompt": PROBE.PROMPT}


@pytest.mark.parametrize("data", [
    {"api_key": "k1"},
    {"apiKey": " k2 "},
    {"token": "t3"},
    {"access_token": "t4"},
])
def test_api_key_reads_each_alias(data):
    assert PROBE._api_key(data)


def test_api_key_missing_or_blank_returns_empty():
    assert PROBE._api_key({}) == ""
    assert PROBE._api_key({"api_key": "   "}) == ""
    assert PROBE._api_key({"api_key": 123}) == ""  # type: ignore[dict-item]
    assert PROBE._api_key({"api_key": "  x  "}) == "x"


# --------------------------------------------------------------- 凭证读取


class _Row(dict):
    """模拟 sqlite3.Row：支持 `row["data_enc"]`。"""


class _FakeDB:
    def __init__(self, row, *, boom=False):
        self._row = row
        self._boom = boom

    def connect(self):
        if self._boom:
            raise RuntimeError("no db")
        row = self._row

        class _C:
            def execute(self_inner, *_a, **_k):
                class _Cur:
                    def fetchone(self_cur):
                        return row

                return _Cur()

        return _C()


class _FakeCipher:
    def __init__(self, _secret, *, plain=b'{"api_key": "k"}', boom=False):
        self._plain = plain
        self._boom = boom

    def decrypt(self, _enc):
        if self._boom:
            raise ValueError("bad token")
        return self._plain


def test_load_credential_success(monkeypatch):
    monkeypatch.setattr(PROBE, "Database", lambda _p: _FakeDB(_Row(data_enc=b"x")))
    monkeypatch.setattr(PROBE, "CredentialCipher", _FakeCipher)
    assert PROBE.load_credential("db", "s", "zen") == {"api_key": "k"}


def test_load_credential_no_row(monkeypatch):
    monkeypatch.setattr(PROBE, "Database", lambda _p: _FakeDB(None))
    monkeypatch.setattr(PROBE, "CredentialCipher", _FakeCipher)
    assert PROBE.load_credential("db", "s") is None


def test_load_credential_connect_error(monkeypatch):
    monkeypatch.setattr(PROBE, "Database", lambda _p: _FakeDB(None, boom=True))
    monkeypatch.setattr(PROBE, "CredentialCipher", _FakeCipher)
    assert PROBE.load_credential("db", "s") is None


def test_load_credential_decrypt_error(monkeypatch):
    monkeypatch.setattr(PROBE, "Database", lambda _p: _FakeDB(_Row(data_enc=b"x")))
    monkeypatch.setattr(PROBE, "CredentialCipher", lambda _s: _FakeCipher(boom=True))
    assert PROBE.load_credential("db", "s") is None


# --------------------------------------------------------------- 回包解析


def test_parse_response_data_list_unions_item_fields():
    body = json.dumps({"created": 1, "data": [
        {"url": "u", "revised_prompt": "p"},
        {"b64_json": "b"},
    ]})
    parsed = PROBE.parse_response(200, body)
    assert parsed["top_fields"] == ["created", "data"]
    assert parsed["item_count"] == 2
    assert parsed["item_fields"] == ["b64_json", "revised_prompt", "url"]
    assert parsed["data_fields"] == []
    assert parsed["error"] == ""


def test_parse_response_data_dict_reports_data_fields():
    parsed = PROBE.parse_response(200, json.dumps({"data": {"id": 1, "status": "x"}}))
    assert parsed["data_fields"] == ["id", "status"]
    assert parsed["item_count"] == 0
    assert parsed["item_fields"] == []


def test_parse_response_invalid_json_keeps_body_snippet():
    parsed = PROBE.parse_response(502, "not-json-payload")
    assert parsed["top_fields"] == []
    assert parsed["item_count"] == 0
    assert parsed["error"] == "not-json-payload"


def test_parse_response_non_dict_json():
    parsed = PROBE.parse_response(200, "[1,2,3]")
    assert parsed["top_fields"] == []
    assert parsed["error"] == "[1,2,3]"


def test_parse_response_error_dict_with_message():
    parsed = PROBE.parse_response(400, json.dumps({"error": {"message": "bad"}}))
    assert parsed["error"] == "bad"


def test_parse_response_error_dict_without_message_is_dumped():
    parsed = PROBE.parse_response(400, json.dumps({"error": {"code": "x"}}))
    assert "code" in parsed["error"]


def test_parse_response_error_string_passthrough():
    parsed = PROBE.parse_response(400, json.dumps({"error": "nope"}))
    assert parsed["error"] == "nope"


# --------------------------------------------------------------- 三态判定


@pytest.mark.parametrize(("status", "count", "expected"), [
    (200, 1, ("allowed", "")),
    (200, 0, ("unknown", "")),
    (201, 2, ("allowed", "")),
    (400, 0, ("rejected", "")),
    (404, 0, ("rejected", "")),
    (500, 0, ("unknown", "")),
    (0, 0, ("unknown", "")),
])
def test_verdict_three_states(status, count, expected):
    parsed = {"top_fields": [], "data_fields": [], "item_fields": [],
              "item_count": count, "error": ""}
    result, error = PROBE.verdict(status, parsed)
    assert result == expected[0]
    # allowed/rejected 的错误串可能是兜底文案，只断言 verdict 与 error 是否为空同构
    assert bool(error) == (expected[0] != "allowed")


def test_verdict_empty_data_carries_reason():
    parsed = {"top_fields": [], "data_fields": [], "item_fields": [],
              "item_count": 0, "error": "no data"}
    assert PROBE.verdict(200, parsed) == ("unknown", "empty_data:no data")


@pytest.mark.parametrize(("result", "code"), [
    ("allowed", PROBE.EXIT_ALLOWED),
    ("rejected", PROBE.EXIT_REJECTED),
    ("unknown", PROBE.EXIT_UNKNOWN),
])
def test_exit_code_for(result, code):
    assert PROBE.exit_code_for(result) == code


# --------------------------------------------------------------- 真发请求入口


def _transport(handler):
    return httpx.MockTransport(handler)


async def test_probe_allowed_and_sends_gate_and_auth():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, json={"data": [{"url": "u"}]})

    row = await PROBE.probe("images", "m", "secret", "/zen/v1", transport=_transport(handler))
    assert row["verdict"] == "allowed"
    assert row["http_status"] == 200
    assert row["item_fields"] == ["url"]
    assert row["exit_code"] == PROBE.EXIT_ALLOWED
    assert seen["authorization"] == "Bearer secret"


async def test_probe_rejected_on_4xx():
    def handler(_request):
        return httpx.Response(404, text="")

    row = await PROBE.probe("videos", "m", "", "/zen/v1", transport=_transport(handler))
    assert row["verdict"] == "rejected"
    assert row["http_status"] == 404
    assert row["exit_code"] == PROBE.EXIT_REJECTED


async def test_probe_network_error_is_unknown():
    def handler(_request):
        raise httpx.ConnectError("blocked")

    row = await PROBE.probe("images", "m", "", "/zen/v1", transport=_transport(handler))
    assert row["verdict"] == "unknown"
    assert row["http_status"] == 0
    assert row["exit_code"] == PROBE.EXIT_UNKNOWN
    assert "ConnectError" in row["error"]


# --------------------------------------------------------------- 汇总 / 入口


def test_report_prints_json_and_takes_max_exit(capsys):
    rows = [
        {"kind": "images", "exit_code": PROBE.EXIT_ALLOWED},
        {"kind": "videos", "exit_code": PROBE.EXIT_REJECTED},
    ]
    assert PROBE.report(rows) == PROBE.EXIT_REJECTED
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["kind"] == "images"


def test_report_empty_defaults_to_unknown():
    assert PROBE.report([]) == PROBE.EXIT_UNKNOWN


async def test_main_dry_run_never_sends(monkeypatch, capsys):
    def _boom():
        raise RuntimeError("no .env")

    monkeypatch.setattr(PROBE, "load_settings", _boom)
    code = await PROBE.main(["--dry-run"])
    assert code == PROBE.EXIT_ALLOWED
    out = capsys.readouterr().out
    assert "干跑" in out
    # 两个端点都打印了将要发出的请求形状
    assert "/images/generations" in out
    assert "/videos/generations" in out


async def test_main_real_uses_stub_probe_and_credential_model(monkeypatch):
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x"})())
    monkeypatch.setattr(PROBE, "load_credential",
                        lambda *_a, **_k: {"api_key": "k", "default_model": "m-default"})
    captured: dict[str, object] = {}

    async def fake_probe(kind, model, api_key, root, transport=None):
        captured["model"] = model
        captured["api_key"] = api_key
        return {"kind": kind, "exit_code": PROBE.EXIT_ALLOWED, "verdict": "allowed"}

    monkeypatch.setattr(PROBE, "probe", fake_probe)
    code = await PROBE.main(["--real-upstream", "--kind", "images"])
    assert code == PROBE.EXIT_ALLOWED
    assert captured["model"] == "m-default"
    assert captured["api_key"] == "k"


async def test_main_real_model_override_and_fallback(monkeypatch):
    monkeypatch.setattr(PROBE, "load_settings",
                        lambda: type("S", (), {"app_secret": "x"})())
    seen: list[str] = []

    async def fake_probe(kind, model, api_key, root, transport=None):
        seen.append(model)
        return {"kind": kind, "exit_code": PROBE.EXIT_REJECTED}

    monkeypatch.setattr(PROBE, "probe", fake_probe)

    # 显式 --model 覆盖凭证
    monkeypatch.setattr(PROBE, "load_credential", lambda *_a, **_k: {"default_model": "d"})
    await PROBE.main(["--real-upstream", "--kind", "images", "--model", "override"])
    # 无凭证 → 回退到 gpt-image-1
    monkeypatch.setattr(PROBE, "load_credential", lambda *_a, **_k: None)
    await PROBE.main(["--real-upstream", "--kind", "images"])
    assert seen == ["override", "gpt-image-1"]


async def test_main_missing_secret_skips_credential(monkeypatch):
    """没有 `.env` / APP_SECRET 时不崩，也不去读凭证（secret 空 → credential=None）。"""

    def _boom():
        raise RuntimeError("no .env")

    called = {"n": 0}

    def _load(*_a, **_k):
        called["n"] += 1
        return {"api_key": "should-not-be-read"}

    async def fake_probe(kind, model, api_key, root, transport=None):
        return {"kind": kind, "exit_code": PROBE.EXIT_UNKNOWN}

    monkeypatch.setattr(PROBE, "load_settings", _boom)
    monkeypatch.setattr(PROBE, "load_credential", _load)
    monkeypatch.setattr(PROBE, "probe", fake_probe)
    code = await PROBE.main(["--real-upstream", "--kind", "all"])
    assert code == PROBE.EXIT_UNKNOWN
    assert called["n"] == 0
