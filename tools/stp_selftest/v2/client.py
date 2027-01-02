"""Headless stdlib-only V2 control-plane API client for digital-twin runs."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class V2APIError(RuntimeError):
    """Structured error raised on non-2xx V2/V1 control-plane API responses."""

    def __init__(
        self,
        *,
        status_code: int,
        method: str,
        path: str,
        code: str = "",
        detail: str = "",
        body_preview: str = "",
    ) -> None:
        self.status_code = int(status_code)
        self.method = method
        self.path = path
        self.code = code
        self.detail = detail
        self.body_preview = body_preview
        msg = f"{method} {path} failed with HTTP {status_code}"
        if code:
            msg += f" ({code})"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


def _validate_base_url(base_url: str, *, allow_non_loopback: bool) -> tuple[str, str]:
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid control-plane base_url: {base_url!r}")
    host = (parsed.hostname or "").strip().lower()
    if not allow_non_loopback and host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"V2Client refuses non-loopback target {host!r} unless allow_non_loopback=True"
        )
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return cleaned, origin


def _unwrap_api_response(payload: Any) -> Any:
    if isinstance(payload, dict) and set(payload).issuperset({"data", "error"}):
        if payload.get("error") is not None:
            err = payload["error"]
            if isinstance(err, dict):
                raise V2APIError(
                    status_code=200,
                    method="API",
                    path="",
                    code=str(err.get("code") or ""),
                    detail=str(err.get("message") or err),
                )
            raise V2APIError(status_code=200, method="API", path="", detail=str(err))
        return payload["data"]
    return payload


class V2Client:
    """Zero-proxy loopback HTTP client carrying Bearer auth + same-origin Origin header."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 15.0,
        allow_non_loopback: bool = False,
        on_token: Callable[[str], None] | None = None,
    ) -> None:
        self.base_url, self.origin = _validate_base_url(
            base_url, allow_non_loopback=allow_non_loopback
        )
        self.timeout = float(timeout)
        self._access_token: str = ""
        self._refresh_token: str = ""
        self._on_token = on_token
        # Explicitly disable system HTTP proxies so 127.0.0.1 traffic never exits host.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def has_token(self) -> bool:
        return bool(self._access_token)

    def _headers(
        self,
        *,
        auth: bool = True,
        agent_secret: str | None = None,
        content_type: str | None = None,
        include_origin: bool = True,
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if include_origin:
            hdrs["Origin"] = self.origin
        if content_type:
            hdrs["Content-Type"] = content_type
        if agent_secret:
            hdrs["X-Agent-Secret"] = agent_secret
        elif auth and self._access_token:
            hdrs["Authorization"] = f"Bearer {self._access_token}"
        return hdrs

    def request_raw(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, str]] | None = None,
        json_body: Any = None,
        form_body: dict[str, str] | None = None,
        auth: bool = True,
        agent_secret: str | None = None,
        include_origin: bool = True,
        timeout: float | None = None,
    ) -> tuple[int, bytes, float]:
        """Execute an HTTP request and return (status_code, body_bytes, elapsed_ms)."""
        url = self.base_url + path
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            if query:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}{query}"

        data: bytes | None = None
        content_type: str | None = None
        if json_body is not None:
            data = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        elif form_body is not None:
            data = urllib.parse.urlencode(form_body).encode("utf-8")
            content_type = "application/x-www-form-urlencoded"

        headers = self._headers(
            auth=auth,
            agent_secret=agent_secret,
            content_type=content_type,
            include_origin=include_origin,
        )
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        t0 = time.perf_counter()
        try:
            with self._opener.open(req, timeout=self.timeout if timeout is None else timeout) as resp:
                body = resp.read()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return int(resp.status), body, elapsed_ms
        except urllib.error.HTTPError as exc:
            body = exc.read()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            code = ""
            detail = ""
            preview = body.decode("utf-8", errors="replace")[:400]
            try:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    raw_detail = parsed.get("detail") or parsed.get("error")
                    if isinstance(raw_detail, dict):
                        code = str(raw_detail.get("code") or "")
                        detail = str(raw_detail.get("message") or raw_detail)
                    elif raw_detail is not None:
                        detail = str(raw_detail)
            except Exception:
                detail = preview
            raise V2APIError(
                status_code=exc.code,
                method=method.upper(),
                path=path,
                code=code,
                detail=detail,
                body_preview=preview,
            ) from exc

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, str]] | None = None,
        json_body: Any = None,
        form_body: dict[str, str] | None = None,
        auth: bool = True,
        agent_secret: str | None = None,
        include_origin: bool = True,
        unwrap: bool = True,
        timeout: float | None = None,
    ) -> Any:
        _status, body, _elapsed = self.request_raw(
            method,
            path,
            params=params,
            json_body=json_body,
            form_body=form_body,
            auth=auth,
            agent_secret=agent_secret,
            include_origin=include_origin,
            timeout=timeout,
        )
        parsed = json.loads(body.decode("utf-8")) if body else {}
        return _unwrap_api_response(parsed) if unwrap else parsed

    # ── Auth & Infrastructure ────────────────────────────────────────────────

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Authenticate via POST /api/v1/auth/token and cache Bearer token."""
        data = self.request_json(
            "POST",
            "/api/v1/auth/token",
            form_body={"username": username, "password": password},
            auth=False,
            include_origin=True,
            unwrap=False,
        )
        access = str(data.get("access_token") or "")
        refresh = str(data.get("refresh_token") or "")
        if not access:
            raise V2APIError(
                status_code=200,
                method="POST",
                path="/api/v1/auth/token",
                detail="missing access_token in response",
            )
        self._access_token = access
        self._refresh_token = refresh
        if self._on_token is not None:
            self._on_token(access)
            if refresh:
                self._on_token(refresh)
        return {"token_type": str(data.get("token_type") or "bearer"), "authenticated": True}

    def get_health(self, *, timeout: float | None = None) -> tuple[dict[str, Any], float]:
        _status, body, elapsed_ms = self.request_raw(
            "GET", "/health", auth=False, timeout=timeout
        )
        parsed = _unwrap_api_response(json.loads(body.decode("utf-8")))
        return parsed, elapsed_ms

    def get_metrics(self, *, timeout: float | None = None) -> tuple[str, float]:
        _status, body, elapsed_ms = self.request_raw(
            "GET", "/metrics", auth=True, timeout=timeout
        )
        return body.decode("utf-8", errors="replace"), elapsed_ms

    def get_system_health(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v2/system/health")

    # ── V2 Triggers ──────────────────────────────────────────────────────────

    def get_trigger_catalog(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v2/triggers/catalog")

    def get_trigger_devices(
        self,
        *,
        limit: int = 200,
        device_ids: Sequence[int] | None = None,
        serials: Sequence[str] | None = None,
        platform: str | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = [("limit", str(max(1, min(200, int(limit)))))]
        if device_ids:
            params.append(("device_ids", ",".join(str(int(x)) for x in device_ids)))
        if serials:
            params.append(("serials", ",".join(str(s) for s in serials)))
        if platform:
            params.append(("platform", str(platform)))
        return self.request_json("GET", "/api/v2/triggers/devices", params=params)

    def get_all_trigger_devices(
        self,
        *,
        serials: Sequence[str] | None = None,
        platform: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query devices across batches of <=200 serials (supports scale50/scale100)."""
        if not serials:
            resp = self.get_trigger_devices(limit=200, platform=platform)
            return list(resp.get("devices") or [])
        all_items: list[dict[str, Any]] = []
        ordered = list(dict.fromkeys(str(s) for s in serials if str(s).strip()))
        for idx in range(0, len(ordered), 200):
            batch = ordered[idx : idx + 200]
            resp = self.get_trigger_devices(limit=200, serials=batch, platform=platform)
            all_items.extend(resp.get("devices") or [])
        return all_items

    def trigger_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v2/triggers/preview", json_body=payload)

    def trigger_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v2/triggers/dispatch", json_body=payload)

    # ── V2 Monitoring & Abort ────────────────────────────────────────────────

    def get_plan_run_live_state(self, plan_run_id: int) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v2/plan-runs/{int(plan_run_id)}/live-state")

    def get_plan_run_log_monitor(self, plan_run_id: int) -> dict[str, Any]:
        return self.request_json("GET", f"/api/v2/plan-runs/{int(plan_run_id)}/log-monitor")

    def abort_plan_run(
        self,
        plan_run_id: int,
        *,
        force: bool = False,
        skip_disarm: bool = False,
        disarm_timeout_seconds: int = 30,
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "force": bool(force),
            "skip_disarm": bool(skip_disarm),
            "disarm_timeout_seconds": int(disarm_timeout_seconds),
        }
        if reason is not None:
            body["reason"] = reason
        return self.request_json(
            "POST",
            f"/api/v2/plan-runs/{int(plan_run_id)}/abort",
            json_body=body,
        )

    def get_fleet_live_telemetry(
        self,
        *,
        host_ids: Sequence[str] | None = None,
        serials: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = []
        if host_ids:
            params.append(("host_ids", ",".join(str(h) for h in host_ids)))
        if serials:
            params.append(("serials", ",".join(str(s) for s in serials)))
        return self.request_json("GET", "/api/v2/fleet/live-telemetry", params=params)

    # ── V2 Delivery ──────────────────────────────────────────────────────────

    def get_delivery_projection(self, plan_run_id: int) -> dict[str, Any]:
        return self.request_json(
            "GET", f"/api/v2/delivery/plan-runs/{int(plan_run_id)}/projection"
        )

    def create_freeze_package(
        self,
        *,
        root_plan_run_id: int | None = None,
        plan_run_id: int | None = None,
        confirm_known_gaps: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"confirm_known_gaps": bool(confirm_known_gaps)}
        if root_plan_run_id is not None:
            body["root_plan_run_id"] = int(root_plan_run_id)
        if plan_run_id is not None:
            body["plan_run_id"] = int(plan_run_id)
        return self.request_json("POST", "/api/v2/delivery/freeze-packages", json_body=body)

    def get_freeze_package(self, package_id: str) -> dict[str, Any]:
        return self.request_json(
            "GET", f"/api/v2/delivery/freeze-packages/{urllib.parse.quote(package_id, safe='')}"
        )

    def list_freeze_packages(
        self, *, root_plan_run_id: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": int(limit)}
        if root_plan_run_id is not None:
            params["root_plan_run_id"] = int(root_plan_run_id)
        return list(
            self.request_json("GET", "/api/v2/delivery/freeze-packages", params=params) or []
        )

    def request_delivery_export(
        self,
        package_id: str,
        *,
        manifest_sha256: str,
        target_folder_name: str,
        merge_strategy: str = "create_new",
        vendor_path_prefix: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "manifest_sha256": manifest_sha256,
            "target_folder_name": target_folder_name,
            "merge_strategy": merge_strategy,
        }
        if vendor_path_prefix is not None:
            body["vendor_path_prefix"] = vendor_path_prefix
        return self.request_json(
            "POST",
            f"/api/v2/delivery/freeze-packages/{urllib.parse.quote(package_id, safe='')}/exports",
            json_body=body,
        )

    def list_delivery_exports(self, package_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return list(
            self.request_json(
                "GET",
                f"/api/v2/delivery/freeze-packages/{urllib.parse.quote(package_id, safe='')}/exports",
                params={"limit": int(limit)},
            )
            or []
        )

    # ── V1 Plan Runs (used by C4 heavy pagination load & general inspection) ─

    def list_plan_runs_v1(self, *, limit: int = 200, skip: int = 0) -> dict[str, Any]:
        return self.request_json(
            "GET",
            "/api/v1/plan-runs",
            params={"limit": int(limit), "skip": int(skip)},
        )

    def get_plan_run_v1(self, plan_run_id: int, *, include_jobs: bool = True) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v1/plan-runs/{int(plan_run_id)}",
            params={"include_jobs": "true" if include_jobs else "false"},
        )

    # ── Agent-Secret V2 Internal Helpers (for stack bring-up & health checks) ─

    def get_host_presence_v2(self, host_id: str, *, agent_secret: str) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/api/v2/telemetry/hosts/{urllib.parse.quote(host_id, safe='')}/presence",
            auth=False,
            agent_secret=agent_secret,
        )

    def post_telemetry_heartbeat_v2(
        self, payload: dict[str, Any], *, agent_secret: str
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/api/v2/telemetry/heartbeat",
            json_body=payload,
            auth=False,
            agent_secret=agent_secret,
        )

    def get_v2_infra_health(self, *, agent_secret: str) -> dict[str, Any]:
        return self.request_json(
            "GET",
            "/api/v2/artifacts/infra-health",
            auth=False,
            agent_secret=agent_secret,
        )
