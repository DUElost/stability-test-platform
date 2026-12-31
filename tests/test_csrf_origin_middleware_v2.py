"""#4596 / #4611 T1-1: CSRFOriginMiddleware 覆盖 ``/api/v2/*`` 的隔离、契约与端到端测试。

覆盖验收判据（#4611 v1.1-final T1-1）：
1. 隔离单测：``/api/v2/*`` 恶意/缺失 ``Origin`` 返 403；白名单 ``Origin``、
   ``X-STP-Exporter-Token`` 放行；单 ``str`` ``protected_prefix`` 向后兼容；
2. 离线全路由 CSRF 契约测试：遍历真实 ``fastapi_app`` 全部非安全方法
   （POST/PUT/PATCH/DELETE）的 ``/api/*`` 路由，断言路径前缀全部落在
   ``CSRFOriginMiddleware`` 保护集内（或显式豁免白名单），永久封死未来
   ``/api/v3/*`` 逃逸；
3. 至少 1 条走真实 ``backend.main`` 中间件栈对 ``/api/v2/`` 写端点
   （#4592 stale export cancel、#4613 abort）及 ``stp-exporter`` 回调的
   端到端测试。

全部为无 DB 纯逻辑/离线用例，落根 ``tests/`` 走 PR required ``pr-agent-tests``。
"""

from __future__ import annotations

import logging
import os

# 根 tests/ 无 conftest：先给 backend 导入期所需的最小占位（CI/已有 env 不覆盖）。
# 与 tests/test_v2_async_auth_dependencies.py 同形；sqlite 占位不会建立连接。
os.environ.setdefault("TESTING", "1")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-csrf-v2-32-bytes")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-csrf-origin-middleware-v2.db")

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
import pytest
from prometheus_client import REGISTRY

from backend.api.middleware.csrf import (
    CSRFOriginMiddleware,
    DEFAULT_PROTECTED_PREFIX,
    is_csrf_enabled,
)
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache

# backend.main 导入期会把 ``backend`` logger 的 propagate 置 False（logging_setup）；
# 单独跑 tests/ 时没有 backend/tests/conftest 的恢复步骤，这里保持原值。
_backend_logger_propagate = logging.getLogger("backend").propagate
from backend.main import fastapi_app  # noqa: E402

logging.getLogger("backend").propagate = _backend_logger_propagate

ALLOWED = ("http://localhost:5173", "http://127.0.0.1:5173")
EVIL_ORIGIN = "https://evil.example.com"
CSRF_DETAIL = {"detail": "CSRF check failed"}

UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 显式豁免白名单：仅允许精确 (method, path) 登记并写明理由。当前为空——
# /api/v1/* 与 /api/v2/* 写路由全部由 CSRFOriginMiddleware 默认保护。
# 新增豁免必须附理由，不得靠放宽 DEFAULT_PROTECTED_PREFIX 绕过。
EXEMPT_UNSAFE_API_ROUTES: dict[tuple[str, str], str] = {}

V2_UNSAFE_CASES = (
    ("POST", "/api/v2/write"),
    ("PUT", "/api/v2/write/1"),
    ("PATCH", "/api/v2/write/1"),
    ("DELETE", "/api/v2/write/1"),
)

# 真实 backend.main 栈上的 /api/v2/ 浏览器 Cookie 写端点：
# - /cancel 为 #4592（V2-S4 U1）stale export cancel；
# - /abort 为 #4613（V2-S4 U2）分级 force 中止。
V2_BROWSER_WRITE_ROUTES = (
    ("POST", "/api/v2/delivery/exports/export-e2e/cancel"),
    ("POST", "/api/v2/plan-runs/1/abort"),
)

# 真实 backend.main 栈上的 stp-exporter 回调（携带 X-STP-Exporter-Token）。
V2_EXPORTER_CALLBACKS = (
    (
        "/api/v2/delivery/exports/export-e2e/claim",
        {"exporter_host_id": "15.4"},
    ),
    (
        "/api/v2/delivery/exports/export-e2e/render-final-xls",
        {"attempt": 1, "exporter_host_id": "15.4", "slices": []},
    ),
    (
        "/api/v2/delivery/exports/export-e2e/complete",
        {
            "attempt": 1,
            "exporter_host_id": "15.4",
            "status": "failed",
            "manifest_sha256": "a" * 64,
        },
    ),
)


def _metric(reason: str) -> float:
    value = REGISTRY.get_sample_value(
        "stability_csrf_rejected_total",
        {"reason": reason},
    )
    return value or 0.0


def _build_app(
    *,
    enabled: bool = True,
    protected_prefix: str | tuple[str, ...] | None = None,
) -> TestClient:
    app = FastAPI()
    kwargs: dict[str, object] = {"allowed_origins": ALLOWED, "enabled": enabled}
    if protected_prefix is not None:
        kwargs["protected_prefix"] = protected_prefix
    app.add_middleware(CSRFOriginMiddleware, **kwargs)

    @app.get("/api/v2/write")
    def v2_get():
        return {"ok": True}

    @app.post("/api/v2/write")
    def v2_post():
        return {"ok": True}

    @app.put("/api/v2/write/{n}")
    def v2_put(n: int):
        return {"ok": True, "n": n}

    @app.patch("/api/v2/write/{n}")
    def v2_patch(n: int):
        return {"ok": True, "n": n}

    @app.delete("/api/v2/write/{n}")
    def v2_delete(n: int):
        return {"ok": True}

    @app.post("/api/v1/ping")
    def v1_post():
        return {"ok": True}

    @app.post("/api/v3/future-write")
    def v3_post():
        return {"ok": True}

    @app.post("/health/probe")
    def probe():
        return {"ok": True}

    return TestClient(app)


# ── 隔离单测：/api/v2/* 反例与放行 ───────────────────────────────────────────


def test_default_protected_prefix_covers_v1_and_v2():
    assert DEFAULT_PROTECTED_PREFIX == ("/api/v1/", "/api/v2/")


@pytest.mark.parametrize("method,path", V2_UNSAFE_CASES)
def test_v2_unsafe_method_with_disallowed_origin_blocked(method, path):
    client = _build_app()
    r = client.request(method, path, headers={"Origin": EVIL_ORIGIN})
    assert r.status_code == 403
    assert r.json() == CSRF_DETAIL


@pytest.mark.parametrize("method,path", V2_UNSAFE_CASES)
def test_v2_unsafe_method_with_missing_origin_and_referer_blocked(method, path):
    client = _build_app()
    r = client.request(method, path)
    assert r.status_code == 403
    assert r.json() == CSRF_DETAIL


@pytest.mark.parametrize("method,path", V2_UNSAFE_CASES)
def test_v2_unsafe_method_with_allowed_origin_passes(method, path):
    client = _build_app()
    r = client.request(method, path, headers={"Origin": ALLOWED[0]})
    assert r.status_code == 200


def test_v2_referer_fallback_matches_allowed_origin():
    client = _build_app()
    r = client.post(
        "/api/v2/write",
        headers={"Referer": "http://127.0.0.1:5173/plans/edit/3"},
    )
    assert r.status_code == 200


def test_v2_referer_with_foreign_origin_blocked():
    client = _build_app()
    r = client.post(
        "/api/v2/write",
        headers={"Referer": "https://attacker.example.com/x"},
    )
    assert r.status_code == 403
    assert r.json() == CSRF_DETAIL


def test_v2_null_origin_is_rejected():
    client = _build_app()
    r = client.post("/api/v2/write", headers={"Origin": "null"})
    assert r.status_code == 403
    assert r.json() == CSRF_DETAIL


@pytest.mark.parametrize("method,path", V2_UNSAFE_CASES)
def test_v2_exporter_token_header_bypasses_origin_check(method, path):
    client = _build_app()
    r = client.request(
        method,
        path,
        headers={
            "Origin": EVIL_ORIGIN,
            "X-STP-Exporter-Token": "exporter-shared-secret",
        },
    )
    assert r.status_code == 200
    # 无 Origin/Referer 的 server-to-server 回调同样放行
    r2 = client.request(
        method,
        path,
        headers={"X-STP-Exporter-Token": "exporter-shared-secret"},
    )
    assert r2.status_code == 200


def test_v2_empty_exporter_token_header_does_not_bypass():
    client = _build_app()
    r = client.post(
        "/api/v2/write",
        headers={"Origin": EVIL_ORIGIN, "X-STP-Exporter-Token": ""},
    )
    assert r.status_code == 403
    assert r.json() == CSRF_DETAIL


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer abc.def.ghi"},
        {"X-Agent-Secret": "shared-secret"},
    ],
)
def test_v2_other_non_browser_credentials_still_bypass(headers):
    client = _build_app()
    r = client.post(
        "/api/v2/write",
        headers={"Origin": EVIL_ORIGIN, **headers},
    )
    assert r.status_code == 200


def test_v2_safe_method_passes_without_origin():
    client = _build_app()
    assert client.get("/api/v2/write").status_code == 200
    assert client.request("OPTIONS", "/api/v2/write").status_code in (200, 405)


def test_v2_rejection_increments_metric():
    client = _build_app()
    before = _metric("origin_not_allowed")
    r = client.post("/api/v2/write", headers={"Origin": EVIL_ORIGIN})
    assert r.status_code == 403
    assert _metric("origin_not_allowed") == before + 1


def test_single_str_protected_prefix_backward_compatible():
    """旧调用方传单 str 时仍只保护该前缀，不因类型归一而报错或扩大范围。"""
    client = _build_app(protected_prefix="/api/v1/")
    assert (
        client.post("/api/v1/ping", headers={"Origin": EVIL_ORIGIN}).status_code
        == 403
    )
    assert (
        client.post("/api/v2/write", headers={"Origin": EVIL_ORIGIN}).status_code
        == 200
    )


def test_custom_tuple_protected_prefix_matches_any_prefix():
    client = _build_app(protected_prefix=("/api/v2/",))
    assert (
        client.post("/api/v1/ping", headers={"Origin": EVIL_ORIGIN}).status_code
        == 200
    )
    assert (
        client.post("/api/v2/write", headers={"Origin": EVIL_ORIGIN}).status_code
        == 403
    )


# ── 全路由契约：真实 fastapi_app 的全部非安全 /api/* 路由必须被保护 ───────────


def _iter_effective_routes(routes, prefix: str = ""):
    """展开 FastAPI/Starlette 路由树：兼容 0.14x 惰性 ``_IncludedRouter`` 与 Mount。"""
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:
            ctx = getattr(route, "include_context", None)
            extra = getattr(ctx, "prefix", "") or ""
            yield from _iter_effective_routes(original.routes, prefix + extra)
            continue
        nested = getattr(route, "routes", None)
        if nested is not None and not getattr(route, "methods", None):
            route_path = getattr(route, "path", "") or ""
            yield from _iter_effective_routes(nested, prefix + route_path)
            continue
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path is None or not methods:
            continue
        yield prefix + path, {str(m).upper() for m in methods}


def _unsafe_api_routes(app) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path, methods in _iter_effective_routes(app.routes):
        if not path.startswith("/api/"):
            continue
        for method in methods:
            if method in UNSAFE_HTTP_METHODS:
                found.add((method, path))
    return found


def _csrf_middleware(app):
    entries = [
        m
        for m in app.user_middleware
        if getattr(m, "cls", None) is CSRFOriginMiddleware
    ]
    assert len(entries) == 1, f"expected one CSRFOriginMiddleware, got {entries!r}"
    return entries[0]


def _configured_prefixes(mw) -> tuple[str, ...]:
    raw = mw.kwargs.get("protected_prefix", DEFAULT_PROTECTED_PREFIX)
    if isinstance(raw, str):
        return (raw,)
    return tuple(raw)


def _unprotected_routes(
    routes,
    prefixes: tuple[str, ...],
    exempt: frozenset[tuple[str, str]] = frozenset(),
) -> list[tuple[str, str]]:
    return sorted(
        (method, path)
        for method, path in routes
        if (method, path) not in exempt
        and not any(path.startswith(prefix) for prefix in prefixes)
    )


def test_contract_predicate_flags_future_api_version():
    """反例自证：判定器确实会把未登记版本的写路由判为逃逸。"""
    assert _unprotected_routes(
        {("POST", "/api/v3/future-write")},
        DEFAULT_PROTECTED_PREFIX,
    ) == [("POST", "/api/v3/future-write")]
    assert (
        _unprotected_routes(
            {("POST", "/api/v2/delivery/freeze-packages")},
            DEFAULT_PROTECTED_PREFIX,
        )
        == []
    )


def test_contract_flattening_sees_included_router_routes():
    """反例自证：真实路由树形态（include_router + prefix）可被展开并判逃逸。"""
    app = FastAPI()
    router = APIRouter(prefix="/api/v3")

    @router.post("/future-write")
    def future_write():
        return {"ok": True}

    app.include_router(router)
    routes = _unsafe_api_routes(app)
    assert routes == {("POST", "/api/v3/future-write")}
    assert _unprotected_routes(routes, DEFAULT_PROTECTED_PREFIX) == [
        ("POST", "/api/v3/future-write")
    ]


def test_real_app_registers_csrf_middleware_with_default_prefixes():
    mw = _csrf_middleware(fastapi_app)
    assert (
        mw.kwargs.get("protected_prefix", DEFAULT_PROTECTED_PREFIX)
        == DEFAULT_PROTECTED_PREFIX
    )
    assert mw.kwargs.get("enabled") == is_csrf_enabled()


def test_all_unsafe_api_routes_are_csrf_protected():
    routes = _unsafe_api_routes(fastapi_app)
    # 非空与锚点防止路由展开逻辑失效导致永真
    assert routes, "未展开出任何 /api/* 非安全路由"
    assert ("POST", "/api/v1/auth/login") in routes
    assert ("POST", "/api/v2/delivery/exports/{export_id}/cancel") in routes
    assert ("POST", "/api/v2/plan-runs/{plan_run_id}/abort") in routes

    exempt = frozenset(EXEMPT_UNSAFE_API_ROUTES)
    missing = _unprotected_routes(
        routes,
        _configured_prefixes(_csrf_middleware(fastapi_app)),
        exempt,
    )
    assert not missing, (
        "以下 /api/* 非安全路由未被 CSRFOriginMiddleware 保护，且不在显式豁免"
        f"白名单：{missing}。请扩展 DEFAULT_PROTECTED_PREFIX 或在"
        " EXEMPT_UNSAFE_API_ROUTES 登记理由。"
    )

    stale = sorted(set(EXEMPT_UNSAFE_API_ROUTES) - routes)
    assert not stale, f"豁免白名单存在已不存在的路由：{stale}"


# ── 端到端：真实 backend.main 中间件栈 ───────────────────────────────────────


def _real_stack():
    mw = _csrf_middleware(fastapi_app)
    allowed = tuple(mw.kwargs.get("allowed_origins") or ())
    assert allowed, "真实 app 未配置任何 CSRF 白名单 Origin"
    return TestClient(fastapi_app, raise_server_exceptions=False), allowed[0]


@pytest.fixture
def _exporter_token(monkeypatch):
    monkeypatch.setenv("STP_V2_DELIVERY_EXPORTER_TOKEN", "exporter-test-token")
    reset_v2_infra_settings_cache()
    try:
        yield "exporter-test-token"
    finally:
        reset_v2_infra_settings_cache()


@pytest.mark.parametrize("method,path", V2_BROWSER_WRITE_ROUTES)
def test_real_stack_v2_write_rejects_bad_or_missing_origin(method, path):
    client, _allowed = _real_stack()

    bad_origin = client.request(method, path, headers={"Origin": EVIL_ORIGIN})
    assert bad_origin.status_code == 403
    assert bad_origin.json() == CSRF_DETAIL

    missing = client.request(method, path)
    assert missing.status_code == 403
    assert missing.json() == CSRF_DETAIL

    bad_referer = client.request(
        method,
        path,
        headers={"Referer": "https://evil.example.com/x"},
    )
    assert bad_referer.status_code == 403
    assert bad_referer.json() == CSRF_DETAIL


@pytest.mark.parametrize("method,path", V2_BROWSER_WRITE_ROUTES)
def test_real_stack_v2_write_passes_csrf_with_allowed_origin(method, path):
    """白名单 Origin 通过 CSRF 后到达鉴权依赖（无凭据 → 401，而非 403）。"""
    client, allowed = _real_stack()
    resp = client.request(method, path, headers={"Origin": allowed})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Authentication required"}


@pytest.mark.parametrize("path,body", V2_EXPORTER_CALLBACKS)
def test_real_stack_exporter_token_bypasses_csrf_for_v2_callbacks(
    path, body, _exporter_token
):
    client, _allowed = _real_stack()

    blocked = client.post(
        path,
        json=body,
        headers={"Origin": EVIL_ORIGIN},
    )
    assert blocked.status_code == 403
    assert blocked.json() == CSRF_DETAIL

    passed = client.post(
        path,
        json=body,
        headers={
            "Origin": EVIL_ORIGIN,
            "X-STP-Exporter-Token": "wrong-token",
        },
    )
    assert passed.status_code == 401
    assert passed.json()["detail"]["code"] == "delivery_exporter_unauthorized"

    passed_no_origin = client.post(
        path,
        json=body,
        headers={"X-STP-Exporter-Token": "wrong-token"},
    )
    assert passed_no_origin.status_code == 401
    assert (
        passed_no_origin.json()["detail"]["code"]
        == "delivery_exporter_unauthorized"
    )


def test_real_stack_auth_token_headless_csrf_boundary():
    """#4747: 无头无 Cookie POST /api/v1/auth/token 通过 CSRF（缺表单体 → 422）；
    带恶意 Origin、恶意 Referer 或带 Cookie 缺 Origin 仍返 403 CSRF check failed。
    """
    client, _allowed = _real_stack()

    headless = client.post("/api/v1/auth/token")
    assert headless.status_code == 422
    assert headless.json() != CSRF_DETAIL

    bad_origin = client.post(
        "/api/v1/auth/token",
        headers={"Origin": EVIL_ORIGIN},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json() == CSRF_DETAIL

    bad_referer = client.post(
        "/api/v1/auth/token",
        headers={"Referer": "https://evil.example.com/x"},
    )
    assert bad_referer.status_code == 403
    assert bad_referer.json() == CSRF_DETAIL

    with_cookie = client.post(
        "/api/v1/auth/token",
        headers={"Cookie": "access_token=dummy"},
    )
    assert with_cookie.status_code == 403
    assert with_cookie.json() == CSRF_DETAIL

    login_headless = client.post("/api/v1/auth/login")
    assert login_headless.status_code == 403
    assert login_headless.json() == CSRF_DETAIL
