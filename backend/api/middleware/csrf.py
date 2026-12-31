"""Origin/Referer CSRF middleware for cookie-based browser sessions.

Why: 浏览器 cookie 会话切换后,所有 cookie-authed 写操作天然暴露在 CSRF 风险面。
     SameSite=lax 默认值是基础防御,但不阻止 same-site 跨子域 / 富文本编辑器 / 旧浏览器。
     用 Origin/Referer 同源白名单做第二层硬护栏,白名单复用 CORS_ORIGINS 不双维护。

保护范围默认覆盖 /api/v1/ 与 /api/v2/ 的全部非安全方法(#4596);protected_prefix
可传单个前缀字符串(向后兼容)或前缀元组。

判定顺序(任一命中放行,否则 403):
  1) method in {GET, HEAD, OPTIONS, TRACE}    → 只读 / preflight
  2) Authorization: Bearer ...                → 浏览器不会跨站自动重放 Bearer
  3) X-Agent-Secret header                    → Agent / server-to-server
  4) X-STP-Exporter-Token header              → stp-exporter 回调(端点自验密钥)
  5) POST /api/v1/auth/token 且同时不含 Origin、Referer、Cookie
                                              → 无头客户端表单换发 Bearer token
                                                (/api/v1/auth/token 不读/不写 Cookie;
                                                携带任意 Origin/Referer/Cookie 仍走 6/7)
  6) Origin header in allowed_origins         → 严格 string match
  7) Referer header → scheme://host[:port] in allowed_origins → 命中

降级:STP_CSRF_ENABLED=0 / false / no 关闭整体中间件,便于排障。

可观测:被拒请求按 reason 维度计数到 stability_csrf_rejected_total
(origin_not_allowed | referer_not_allowed | missing_origin_and_referer),
便于在 Prometheus 看攻击面/误配置面。
"""
from __future__ import annotations

import os
from typing import Iterable, Optional
from urllib.parse import urlparse

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.core.metrics import csrf_rejected_total

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
DEFAULT_PROTECTED_PREFIX: tuple[str, ...] = ("/api/v1/", "/api/v2/")
HEADLESS_AUTH_TOKEN_PATH = "/api/v1/auth/token"


def _normalize_protected_prefixes(
    protected_prefix: str | tuple[str, ...],
) -> tuple[str, ...]:
    """单 ``str`` 形态向后兼容（归一为单元素元组）；元组按前缀集合匹配。"""
    if isinstance(protected_prefix, str):
        return (protected_prefix,)
    return tuple(protected_prefix)


def is_csrf_enabled() -> bool:
    raw = os.getenv("STP_CSRF_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _origin_from_url(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


class CSRFOriginMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: Iterable[str],
        enabled: bool = True,
        protected_prefix: str | tuple[str, ...] = DEFAULT_PROTECTED_PREFIX,
    ) -> None:
        self.app = app
        self.allowed = frozenset(allowed_origins)
        self.enabled = enabled
        self.protected_prefixes = _normalize_protected_prefixes(protected_prefix)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.enabled:
            return await self.app(scope, receive, send)

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")

        if method in SAFE_METHODS or not path.startswith(self.protected_prefixes):
            return await self.app(scope, receive, send)

        headers = Headers(scope=scope)

        # 非浏览器凭据:Bearer / Agent secret / stp-exporter 共享密钥一律放行
        auth = headers.get("authorization", "")
        if auth.startswith("Bearer "):
            return await self.app(scope, receive, send)
        if headers.get("x-agent-secret"):
            return await self.app(scope, receive, send)
        # stp-exporter 回调(claim/render-final-xls/complete)携带专用共享密钥头,
        # 端点内 verify_exporter_token 常量时间核验;浏览器跨站无法预置自定义头。
        if headers.get("x-stp-exporter-token"):
            return await self.app(scope, receive, send)

        # 无头客户端表单换发 Bearer token(#4747):/api/v1/auth/token 不读/不写 Cookie,
        # 仅在请求头同时不含 Origin/Referer/Cookie 时放行;任何带浏览器来源头或 Cookie
        # (含恶意值、null 或空值)的请求仍走下方白名单校验并默认 403。
        if (
            method == "POST"
            and path == HEADLESS_AUTH_TOKEN_PATH
            and "origin" not in headers
            and "referer" not in headers
            and "cookie" not in headers
        ):
            return await self.app(scope, receive, send)

        origin = headers.get("origin")
        reason: str
        if origin and origin != "null":
            if origin in self.allowed:
                return await self.app(scope, receive, send)
            reason = "origin_not_allowed"
        else:
            referer = headers.get("referer")
            if referer:
                normalized = _origin_from_url(referer)
                if normalized and normalized in self.allowed:
                    return await self.app(scope, receive, send)
                reason = "referer_not_allowed"
            else:
                reason = "missing_origin_and_referer"

        csrf_rejected_total.labels(reason=reason).inc()
        response = JSONResponse(
            {"detail": "CSRF check failed"},
            status_code=403,
        )
        await response(scope, receive, send)
