"""CORS（跨源）测试：默认不放开 / 白名单精确回显 / 预检不鉴权 / 错误响应带头。

每个测试独立 build_app，互不污染数据库与限流窗口。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

from src.config import Settings
from src.main import build_app
from src.webapp.security import apply_cors_headers
from tests.helpers.constants import SECRET

ALLOWED = "https://a.example"


def _client(tmp_path, cors: str = "") -> TestClient:
    settings = Settings(
        _env_file=None,
        APP_SECRET=SECRET,
        DATA_DIR=str(tmp_path),
        ADMIN_USERNAMES="root",
        CORS_ALLOW_ORIGINS=cors,
    )
    return TestClient(build_app(settings))


@pytest.fixture()
def no_cors(tmp_path):
    with _client(tmp_path) as client:
        yield client


@pytest.fixture()
def cors(tmp_path):
    with _client(tmp_path, ALLOWED) as client:
        yield client


# ------------------------------------------------------------ 默认不放开


def test_default_settings_have_no_cors():
    settings = Settings(_env_file=None, APP_SECRET=SECRET)
    assert settings.cors_allow_origins == ""
    assert settings.cors_origins == ()


def test_blank_list_does_not_emit_cors_headers(no_cors):
    response = no_cors.post(
        "/v1/chat/completions",
        headers={"Origin": ALLOWED},
        json={"model": "m", "messages": []},
    )
    assert "access-control-allow-origin" not in response.headers


def test_blank_list_preflight_is_not_answered(no_cors):
    """白名单为空时预检原样透传给路由（得 401/405，且无 CORS 头）。"""
    response = no_cors.options(
        "/v1/chat/completions",
        headers={
            "Origin": ALLOWED,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.status_code != 204
    assert "access-control-allow-origin" not in response.headers


# ------------------------------------------------------------ 白名单命中


def test_preflight_allowed_origin(cors):
    response = cors.options(
        "/v1/chat/completions",
        headers={
            "Origin": ALLOWED,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "POST" in response.headers["access-control-allow-methods"]
    allow_headers = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allow_headers
    assert "content-type" in allow_headers
    assert response.headers["access-control-max-age"] == "600"
    assert response.headers["vary"] == "Origin"
    # 不发 Allow-Credentials：跨源只支持 /v1/* 的 Bearer / X-Api-Key，
    # 管理台 Cookie 鉴权仅同源（见 config.py:138 口径）。
    assert "access-control-allow-credentials" not in response.headers


def test_preflight_needs_request_method_header(cors):
    """无 `Access-Control-Request-Method` 的 OPTIONS 不是预检，走原路由。"""
    response = cors.options("/v1/chat/completions", headers={"Origin": ALLOWED})
    assert response.status_code != 204


def test_actual_request_gets_origin_header(cors):
    """实际 POST 照常走鉴权（这里无 Key → 401），但 4xx 也带 CORS 头。"""
    response = cors.post(
        "/v1/chat/completions",
        headers={"Origin": ALLOWED},
        json={"model": "m", "messages": []},
    )
    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "access-control-allow-credentials" not in response.headers


def test_success_response_gets_origin_header(cors):
    """成功响应同样带头（用无需鉴权的 /health 覆盖 2xx 路径）。"""
    response = cors.get("/health", headers={"Origin": ALLOWED})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "access-control-allow-credentials" not in response.headers


def test_body_limit_413_gets_origin_header(cors):
    """BodySizeLimit 自造的 413 也要带 CORS 头（CORS 必须是最外层）。

    超限的 413 不经过更内层的 security / 路由，只有 CORS 在最外层才补得上头；
    否则浏览器读不到超限错误体。错误信封与状态码不变。
    """
    payload = b'{"username": "root", "password": "' + b"x" * (8 * 1024) + b'"}'
    response = cors.post(
        "/api/auth/login",
        content=payload,
        headers={"Origin": ALLOWED, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert response.headers["vary"] == "Origin"
    assert response.json()["error"]["message"] == (
        f"request body {len(payload)} bytes exceeds limit 8192 bytes")


# ------------------------------------------------------------ 白名单外


def test_unknown_origin_no_headers(cors):
    response = cors.post(
        "/v1/chat/completions",
        headers={"Origin": "https://evil.example"},
        json={"model": "m", "messages": []},
    )
    assert "access-control-allow-origin" not in response.headers


def test_unknown_origin_preflight_not_allowed(cors):
    response = cors.options(
        "/v1/chat/completions",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.status_code != 204
    assert "access-control-allow-origin" not in response.headers


def test_no_origin_header_no_cors_headers(cors):
    """非浏览器请求（无 Origin）不发 CORS 头，保持旧行为。"""
    response = cors.get("/health")
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


# ------------------------------------------------------------ 解析与边界


def test_origins_parsed_trimmed_and_deduped_shape():
    settings = Settings(
        _env_file=None,
        APP_SECRET=SECRET,
        CORS_ALLOW_ORIGINS=" https://a.example/ , ,https://b.example ",
    )
    assert settings.cors_origins == ("https://a.example", "https://b.example")


def test_origins_duplicates_dropped_keeping_first_order():
    settings = Settings(
        _env_file=None,
        APP_SECRET=SECRET,
        CORS_ALLOW_ORIGINS=(
            " https://a.example , ,https://a.example , https://b.example ,"
            " https://a.example/ ,   , https://b.example "
        ),
    )
    assert settings.cors_origins == ("https://a.example", "https://b.example")


def test_origins_blank_only_is_empty():
    settings = Settings(_env_file=None, APP_SECRET=SECRET, CORS_ALLOW_ORIGINS=" , ,   ,")
    assert settings.cors_origins == ()


def test_multi_origin_list_allows_each(tmp_path):
    with _client(tmp_path, "https://a.example,https://b.example") as client:
        for origin in ("https://a.example", "https://b.example"):
            response = client.get("/health", headers={"Origin": origin})
            assert response.headers["access-control-allow-origin"] == origin


def test_subdomain_is_not_wildcarded(tmp_path):
    """子域不自动放行：只精确匹配列出的来源。"""
    with _client(tmp_path, "https://example.com") as client:
        response = client.get("/health", headers={"Origin": "https://sub.example.com"})
    assert "access-control-allow-origin" not in response.headers


def test_scheme_and_port_must_match_exactly(tmp_path):
    with _client(tmp_path, "https://a.example") as client:
        for origin in ("http://a.example", "https://a.example:8443"):
            response = client.get("/health", headers={"Origin": origin})
            assert "access-control-allow-origin" not in response.headers


# ------------------------------------------------------------ Vary 追加（幂等）


def _resp(**headers) -> Response:
    return Response(content=b"", headers=headers)


def test_existing_acao_header_is_overwritten():
    """内层/上游残留的 ACAO 必须被受信 Origin 覆盖，只留单个值。"""
    response = apply_cors_headers(
        _resp(**{"access-control-allow-origin": "https://evil.example"}), ALLOWED)
    assert response.headers.getlist("access-control-allow-origin") == [ALLOWED]


def test_vary_written_when_absent():
    response = apply_cors_headers(_resp(), ALLOWED)
    assert response.headers["vary"] == "Origin"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_vary_treated_as_unset(blank):
    response = apply_cors_headers(_resp(vary=blank), ALLOWED)
    assert response.headers["vary"] == "Origin"


def test_vary_existing_value_appends_origin():
    response = apply_cors_headers(_resp(vary="Accept-Encoding"), ALLOWED)
    assert response.headers["vary"] == "Accept-Encoding, Origin"


@pytest.mark.parametrize("existing", ["Origin", "origin", "ORIGIN"])
def test_vary_already_has_origin_not_duplicated(existing):
    response = apply_cors_headers(_resp(vary=existing), ALLOWED)
    assert response.headers["vary"] == existing
    assert response.headers["vary"].lower().count("origin") == 1


def test_vary_origin_among_others_not_duplicated():
    response = apply_cors_headers(_resp(vary="Accept-Encoding, origin"), ALLOWED)
    assert response.headers["vary"] == "Accept-Encoding, origin"


def test_vary_star_kept_unchanged():
    response = apply_cors_headers(_resp(vary="*"), ALLOWED)
    assert response.headers["vary"] == "*"
