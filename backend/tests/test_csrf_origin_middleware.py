from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from backend.api.middleware.csrf import CSRFOriginMiddleware

ALLOWED = ("http://localhost:5173", "http://127.0.0.1:5173")


def _metric(reason: str) -> float:
    value = REGISTRY.get_sample_value(
        "stability_csrf_rejected_total",
        {"reason": reason},
    )
    return value or 0.0


def _build_app(enabled: bool = True) -> TestClient:
    app = FastAPI()
    app.add_middleware(
        CSRFOriginMiddleware,
        allowed_origins=ALLOWED,
        enabled=enabled,
    )

    @app.get("/api/v1/ping")
    def ping_get():
        return {"ok": True}

    @app.post("/api/v1/ping")
    def ping_post():
        return {"ok": True}

    @app.put("/api/v1/ping/{n}")
    def ping_put(n: int):
        return {"ok": True, "n": n}

    @app.delete("/api/v1/ping/{n}")
    def ping_delete(n: int):
        return {"ok": True}

    @app.post("/api/v1/auth/token")
    def auth_token():
        return {"ok": True}

    @app.post("/api/v1/auth/login")
    def auth_login():
        return {"ok": True}

    @app.post("/health/probe")
    def probe():
        return {"ok": True}

    return TestClient(app)


def test_safe_method_passes_without_origin():
    client = _build_app()
    r = client.get("/api/v1/ping")
    assert r.status_code == 200


def test_unsafe_method_with_allowed_origin_passes():
    client = _build_app()
    r = client.post("/api/v1/ping", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 200


def test_unsafe_method_with_disallowed_origin_blocked():
    client = _build_app()
    r = client.post("/api/v1/ping", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF check failed"


def test_referer_fallback_matches_allowed_origin():
    client = _build_app()
    r = client.put(
        "/api/v1/ping/7",
        headers={"Referer": "http://127.0.0.1:5173/plans/edit/3"},
    )
    assert r.status_code == 200


def test_referer_with_foreign_origin_blocked():
    client = _build_app()
    r = client.delete(
        "/api/v1/ping/7",
        headers={"Referer": "https://attacker.example.com/x"},
    )
    assert r.status_code == 403


def test_missing_origin_and_referer_blocked():
    client = _build_app()
    r = client.post("/api/v1/ping")
    assert r.status_code == 403


def test_bearer_authorization_bypasses_origin_check():
    client = _build_app()
    r = client.post(
        "/api/v1/ping",
        headers={
            "Origin": "https://anything-goes.example.com",
            "Authorization": "Bearer abc.def.ghi",
        },
    )
    assert r.status_code == 200


def test_agent_secret_header_bypasses_origin_check():
    client = _build_app()
    r = client.post(
        "/api/v1/ping",
        headers={
            "Origin": "https://anything-goes.example.com",
            "X-Agent-Secret": "shared-secret",
        },
    )
    assert r.status_code == 200


def test_null_origin_is_rejected():
    client = _build_app()
    r = client.post("/api/v1/ping", headers={"Origin": "null"})
    assert r.status_code == 403


def test_non_api_prefix_path_is_not_protected():
    client = _build_app()
    r = client.post("/health/probe", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 200


def test_disabled_middleware_bypasses_all_checks():
    client = _build_app(enabled=False)
    r = client.post("/api/v1/ping", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 200


def test_origin_match_is_strict_no_subdomain_relaxation():
    client = _build_app()
    r = client.post(
        "/api/v1/ping",
        headers={"Origin": "http://api.localhost:5173"},
    )
    assert r.status_code == 403


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
def test_other_safe_methods_pass(method):
    client = _build_app()
    r = client.request(method, "/api/v1/ping")
    assert r.status_code in (200, 405)


def test_metric_increments_on_origin_not_allowed():
    client = _build_app()
    before = _metric("origin_not_allowed")
    r = client.post("/api/v1/ping", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 403
    assert _metric("origin_not_allowed") == before + 1


def test_metric_increments_on_referer_not_allowed():
    client = _build_app()
    before = _metric("referer_not_allowed")
    r = client.post(
        "/api/v1/ping",
        headers={"Referer": "https://attacker.example.com/x"},
    )
    assert r.status_code == 403
    assert _metric("referer_not_allowed") == before + 1


def test_metric_increments_on_missing_origin_and_referer():
    client = _build_app()
    before = _metric("missing_origin_and_referer")
    r = client.post("/api/v1/ping")
    assert r.status_code == 403
    assert _metric("missing_origin_and_referer") == before + 1


def test_metric_does_not_increment_on_passes():
    client = _build_app()
    snapshot = {r: _metric(r) for r in (
        "origin_not_allowed", "referer_not_allowed", "missing_origin_and_referer"
    )}
    # 三类放行场景:Bearer / 合法 Origin / 安全方法
    assert client.post(
        "/api/v1/ping",
        headers={"Origin": "https://x.example.com", "Authorization": "Bearer abc"},
    ).status_code == 200
    assert client.post(
        "/api/v1/ping",
        headers={"Origin": "http://localhost:5173"},
    ).status_code == 200
    assert client.get("/api/v1/ping").status_code == 200

    for reason, value in snapshot.items():
        assert _metric(reason) == value, f"{reason} unexpectedly incremented"


def test_headless_auth_token_without_browser_headers_passes():
    client = _build_app()
    before = _metric("missing_origin_and_referer")
    r = client.post("/api/v1/auth/token")
    assert r.status_code == 200
    assert _metric("missing_origin_and_referer") == before


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example.com"},
        {"Origin": "null"},
        {"Origin": ""},
        {"Referer": "https://attacker.example.com/x"},
        {"Referer": ""},
    ],
)
def test_auth_token_with_disallowed_origin_or_referer_blocked(headers):
    client = _build_app()
    r = client.post("/api/v1/auth/token", headers=headers)
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF check failed"


@pytest.mark.parametrize(
    "headers",
    [
        {"Cookie": "access_token=dummy"},
        {"Cookie": ""},
        {"Cookie": "access_token=dummy", "Origin": "https://evil.example.com"},
        {"Cookie": "access_token=dummy", "Referer": "https://attacker.example.com/x"},
    ],
)
def test_auth_token_with_cookie_without_allowed_origin_blocked(headers):
    client = _build_app()
    r = client.post("/api/v1/auth/token", headers=headers)
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF check failed"


def test_headless_auth_login_without_browser_headers_blocked():
    client = _build_app()
    r = client.post("/api/v1/auth/login")
    assert r.status_code == 403
    assert r.json()["detail"] == "CSRF check failed"
