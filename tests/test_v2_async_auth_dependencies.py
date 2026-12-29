"""V2 纯异步鉴权依赖契约与零同步 DB 哨兵测试（#4608-8 / #4624 U1，ADR-0074 D2）。

覆盖 §4.2 U1：
1. 有效 Cookie、有效 Bearer、Cookie/Bearer 优先级；
2. 无效 / 过期 token、停用用户、``ver`` 纪元不匹配 → 401；
3. 非 admin 访问 ``require_admin_async`` → 403；
4. 与同步鉴权依赖在 HTTP 边界的状态码、detail 与 ``WWW-Authenticate`` 头等价；
5. 将同步 ``get_db`` override 为立即抛错哨兵，实测请求 ``delivery_v2`` /
   ``monitoring_v2`` / ``abort_v2`` / ``trigger_v2``（含 ``POST /dispatch``）全程零触发同步 ``get_db``。

纯逻辑单测（假 AsyncSession，不连接真实数据库），落根 ``tests/``。
"""

from __future__ import annotations

from datetime import timedelta
import os

# 根 tests/ 无 conftest：先给 backend 导入期所需的最小占位（CI 已设时不覆盖）。
os.environ.setdefault("TESTING", "1")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-v2-async-auth-32-bytes")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-v2-async-auth.db")

from fastapi import Depends, FastAPI
import httpx
import pytest

from backend.api.routes.abort_v2 import router as abort_v2_router
from backend.api.routes.auth import (
    get_current_active_user,
    get_current_active_user_async,
    get_current_user,
    get_current_user_async,
    require_admin,
    require_admin_async,
)
from backend.api.routes.delivery_v2 import router as delivery_v2_router
from backend.api.routes.monitoring_v2 import router as monitoring_v2_router
from backend.api.routes.trigger_v2 import router as trigger_v2_router
from backend.core.database import get_async_db, get_db
from backend.core.security import ACCESS_COOKIE_NAME, create_access_token
from backend.core.settings.v2_infra import reset_v2_infra_settings_cache
from backend.models.user import User


class _FakeScalars:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeResult:
    def __init__(self, value) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def one_or_none(self):
        return self._value

    def scalar(self):
        return self._value

    def scalars(self) -> _FakeScalars:
        return _FakeScalars([] if self._value is None else [self._value])

    def all(self) -> list:
        return [] if self._value is None else [self._value]


class _FakeAsyncSession:
    """仅满足 ``authenticate_token_async`` 的 ``select(User)`` 与空结果读路径。"""

    def __init__(self, user: User | None) -> None:
        self.user = user
        self.calls: list = []

    async def execute(self, stmt, *args, **kwargs) -> _FakeResult:
        self.calls.append(stmt)
        descriptions = getattr(stmt, "column_descriptions", None) or []
        if len(descriptions) == 1 and descriptions[0].get("entity") is User:
            return _FakeResult(self.user)
        return _FakeResult(None)

    async def get(self, model, ident, *args, **kwargs):
        self.calls.append(model)
        return None

    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def flush(self) -> None:
        return None


class _FakeSyncQuery:
    def __init__(self, user: User | None) -> None:
        self._user = user

    def filter(self, *args, **kwargs) -> "_FakeSyncQuery":
        return self

    def first(self):
        return self._user


class _FakeSyncSession:
    def __init__(self, user: User | None) -> None:
        self._user = user

    def query(self, model, *args, **kwargs) -> _FakeSyncQuery:
        return _FakeSyncQuery(self._user)


def _make_user(**overrides) -> User:
    defaults = {
        "id": 7,
        "username": "alice",
        "role": "user",
        "is_active": "Y",
        "token_version": 3,
    }
    return User(**{**defaults, **overrides})


def _access_token(
    user: User,
    *,
    ver: int | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    return create_access_token(
        {
            "sub": str(user.id),
            "username": user.username,
            "role": user.role,
            "ver": user.token_version if ver is None else ver,
        },
        expires_delta=expires_delta,
    )


def _async_auth_app(user: User | None) -> tuple[FastAPI, _FakeAsyncSession]:
    app = FastAPI()
    session = _FakeAsyncSession(user)

    async def _override_async_db():
        yield session

    app.dependency_overrides[get_async_db] = _override_async_db

    @app.get("/whoami")
    async def whoami(current_user=Depends(get_current_active_user_async)):
        return {"username": current_user.username}

    @app.get("/optional")
    async def optional(current_user=Depends(get_current_user_async)):
        return {"username": current_user.username if current_user else None}

    @app.get("/admin")
    async def admin(current_user=Depends(require_admin_async)):
        return {"username": current_user.username, "role": current_user.role}

    return app, session


def _sync_auth_app(user: User | None) -> FastAPI:
    app = FastAPI()
    session = _FakeSyncSession(user)

    def _override_sync_db():
        yield session

    app.dependency_overrides[get_db] = _override_sync_db

    @app.get("/whoami")
    def whoami(current_user=Depends(get_current_active_user)):
        return {"username": current_user.username}

    @app.get("/optional")
    def optional(current_user=Depends(get_current_user)):
        return {"username": current_user.username if current_user else None}

    @app.get("/admin")
    def admin(current_user=Depends(require_admin)):
        return {"username": current_user.username, "role": current_user.role}

    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    )


async def test_async_auth_accepts_bearer_and_cookie_with_bearer_precedence():
    user = _make_user()
    app, _ = _async_auth_app(user)
    token = _access_token(user)

    async with _client(app) as client:
        by_bearer = await client.get(
            "/whoami", headers={"Authorization": f"Bearer {token}"}
        )
        assert by_bearer.status_code == 200
        assert by_bearer.json() == {"username": "alice"}

        by_cookie = await client.get("/whoami", cookies={ACCESS_COOKIE_NAME: token})
        assert by_cookie.status_code == 200
        assert by_cookie.json() == {"username": "alice"}

        # Bearer 优先于 Cookie：无效 Bearer + 有效 Cookie 必须拒绝
        bad_bearer = await client.get(
            "/whoami",
            headers={"Authorization": "Bearer not-a-valid-token"},
            cookies={ACCESS_COOKIE_NAME: token},
        )
        assert bad_bearer.status_code == 401
        assert bad_bearer.headers.get("www-authenticate") == "Bearer"

        # 有效 Bearer + 无效 Cookie 仍按 Bearer 通过
        good_bearer = await client.get(
            "/whoami",
            headers={"Authorization": f"Bearer {token}"},
            cookies={ACCESS_COOKIE_NAME: "not-a-valid-token"},
        )
        assert good_bearer.status_code == 200


async def test_async_auth_rejects_invalid_expired_disabled_and_stale_ver():
    user = _make_user()
    app, _ = _async_auth_app(user)

    async with _client(app) as client:
        invalid = await client.get(
            "/whoami", headers={"Authorization": "Bearer not-a-jwt"}
        )
        expired_token = _access_token(user, expires_delta=timedelta(seconds=-5))
        expired = await client.get(
            "/whoami", headers={"Authorization": f"Bearer {expired_token}"}
        )
        stale_ver = await client.get(
            "/whoami",
            headers={"Authorization": f"Bearer {_access_token(user, ver=user.token_version + 1)}"},
        )
        for resp in (invalid, expired, stale_ver):
            assert resp.status_code == 401
            assert resp.json()["detail"] == "Invalid authentication credentials"
            assert resp.headers.get("www-authenticate") == "Bearer"

    disabled_user = _make_user(is_active="N")
    disabled_app, _ = _async_auth_app(disabled_user)
    async with _client(disabled_app) as client:
        disabled = await client.get(
            "/whoami", headers={"Authorization": f"Bearer {_access_token(disabled_user)}"}
        )
    assert disabled.status_code == 401
    assert disabled.json()["detail"] == "Invalid authentication credentials"
    assert disabled.headers.get("www-authenticate") == "Bearer"


async def test_async_auth_missing_credentials_and_admin_role_contract():
    user = _make_user()
    app, _ = _async_auth_app(user)
    async with _client(app) as client:
        optional = await client.get("/optional")
        assert optional.status_code == 200
        assert optional.json() == {"username": None}

        required = await client.get("/whoami")
        assert required.status_code == 401
        assert required.json()["detail"] == "Authentication required"
        assert required.headers.get("www-authenticate") == "Bearer"

        forbidden = await client.get(
            "/admin", headers={"Authorization": f"Bearer {_access_token(user)}"}
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"] == "Admin privileges required"
        assert forbidden.headers.get("www-authenticate") is None

    admin_user = _make_user(username="root", role="admin")
    admin_app, _ = _async_auth_app(admin_user)
    async with _client(admin_app) as client:
        allowed = await client.get(
            "/admin", headers={"Authorization": f"Bearer {_access_token(admin_user)}"}
        )
    assert allowed.status_code == 200
    assert allowed.json() == {"username": "root", "role": "admin"}


@pytest.mark.parametrize(
    "scenario",
    ["missing", "invalid", "disabled", "stale_ver", "valid", "non_admin", "admin"],
)
async def test_async_auth_http_contract_matches_sync_dependency(scenario):
    """401/403 状态码、detail 与 WWW-Authenticate 头与同步依赖完全等价。"""
    user = _make_user(
        is_active="N" if scenario == "disabled" else "Y",
        role="admin" if scenario == "admin" else "user",
    )
    path = "/admin" if scenario in ("non_admin", "admin") else "/whoami"
    headers: dict[str, str] = {}
    if scenario == "invalid":
        headers["Authorization"] = "Bearer not-a-jwt"
    elif scenario == "disabled":
        headers["Authorization"] = f"Bearer {_access_token(user)}"
    elif scenario == "stale_ver":
        headers["Authorization"] = (
            f"Bearer {_access_token(user, ver=user.token_version + 1)}"
        )
    elif scenario in ("valid", "non_admin", "admin"):
        headers["Authorization"] = f"Bearer {_access_token(user)}"

    async_app, _ = _async_auth_app(user)
    sync_app = _sync_auth_app(user)
    async with _client(async_app) as client:
        async_resp = await client.get(path, headers=headers)
    async with _client(sync_app) as client:
        sync_resp = await client.get(path, headers=headers)

    assert async_resp.status_code == sync_resp.status_code
    assert async_resp.json() == sync_resp.json()
    assert (
        async_resp.headers.get("www-authenticate")
        == sync_resp.headers.get("www-authenticate")
    )


def _dependency_calls(dependant) -> set:
    calls = set()
    for dep in getattr(dependant, "dependencies", ()) or ():
        if getattr(dep, "call", None) is not None:
            calls.add(dep.call)
        calls.update(_dependency_calls(dep))
    return calls


async def test_v2_routes_never_borrow_sync_get_db_sentinel(monkeypatch):
    """将同步 get_db 换成立即抛错哨兵，请求四组 V2 路由全程零触发。"""
    for key in (
        "STP_V2_NATS_ENABLED",
        "STP_V2_OBJECT_STORE_ENABLED",
        "STP_V2_TELEMETRY_KV_ENABLED",
        "STP_V2_ADMISSION_ENABLED",
        "STP_V2_WS_ENABLED",
        "STP_V2_LOG_FUNNEL_ENABLED",
    ):
        monkeypatch.setenv(key, "0")
    reset_v2_infra_settings_cache()

    user = _make_user(role="admin")
    session = _FakeAsyncSession(user)
    sentinel_calls: list[str] = []

    async def _override_async_db():
        yield session

    def _sync_get_db_sentinel():
        sentinel_calls.append("get_db")
        raise AssertionError("V2 async route must never resolve sync get_db")
        yield  # pragma: no cover

    app = FastAPI()
    app.include_router(delivery_v2_router)
    app.include_router(monitoring_v2_router)
    app.include_router(abort_v2_router)
    app.include_router(trigger_v2_router)
    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_db] = _sync_get_db_sentinel

    # 结构面：四组路由的全部端点依赖图中不得出现同步 DB / 同步鉴权依赖
    forbidden = {
        get_db,
        get_current_user,
        get_current_active_user,
        require_admin,
    }
    for router in (
        delivery_v2_router,
        monitoring_v2_router,
        abort_v2_router,
        trigger_v2_router,
    ):
        for route in router.routes:
            calls = _dependency_calls(route.dependant)
            assert not (calls & forbidden), f"{route.path} 仍依赖同步入口：{calls & forbidden}"

    headers = {"Authorization": f"Bearer {_access_token(user)}"}
    async with _client(app) as client:
        delivery_resp = await client.get("/api/v2/delivery/freeze-packages", headers=headers)
        monitoring_resp = await client.get("/api/v2/system/health", headers=headers)
        abort_resp = await client.post(
            "/api/v2/plan-runs/1/abort", json={}, headers=headers
        )
        catalog_resp = await client.get("/api/v2/triggers/catalog", headers=headers)
        devices_resp = await client.get("/api/v2/triggers/devices", headers=headers)
        preview_resp = await client.post(
            "/api/v2/triggers/preview", json={}, headers=headers
        )
        dispatch_resp = await client.post(
            "/api/v2/triggers/dispatch",
            json={
                "mode": "declarative",
                "specialty_key": "monkey",
                "device_ids": [1],
                "steps": [
                    {
                        "step_id": "noop-1",
                        "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
                        "action": "builtin:noop",
                        "params": {},
                    }
                ],
                "confirmation_fingerprint": "stp-v2-trigger-v1:" + "a" * 64,
            },
            headers=headers,
        )

    assert delivery_resp.status_code == 200, delivery_resp.text
    assert monitoring_resp.status_code == 200, monitoring_resp.text
    assert abort_resp.status_code == 404, abort_resp.text
    assert abort_resp.json()["detail"]["code"] == "PLAN_RUN_NOT_FOUND"
    assert catalog_resp.status_code == 200, catalog_resp.text
    assert catalog_resp.json()["data"]["v2_enabled"] is False
    assert devices_resp.status_code == 200, devices_resp.text
    assert devices_resp.json()["data"]["v2_enabled"] is False
    assert preview_resp.status_code == 503, preview_resp.text
    assert preview_resp.json()["detail"]["code"] == "V2_TRIGGER_DISABLED"
    assert dispatch_resp.status_code == 503, dispatch_resp.text
    assert dispatch_resp.json()["detail"]["code"] == "V2_TRIGGER_DISABLED"
    # 鉴权真的走了异步链路（每请求至少一次 select(User) 查询）
    assert len(session.calls) >= 7
    assert sentinel_calls == []
    reset_v2_infra_settings_cache()
