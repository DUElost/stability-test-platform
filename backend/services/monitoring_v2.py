"""V2-S4 U1 纯异步监控聚合、健康聚合与 JobProgressBridge 事件生产者（#4576 / #4572）。

架构边界：
- 位于 ``backend.services`` 层（遵循 `.importlinter` C1/C2，不导入 fastapi/starlette）；
- 全部 DB 访问仅经 ``AsyncSession``，零同步 DB 调用（ADR-0074 D2）；
- 零新建表/迁移，仅聚合既有事实表与 NATS KV 有界读取面；
- ``JobProgressBridge`` 仅消费 ``job_progress`` KV（``job.*``），跳过 ``None`` 哨兵前初始
  快照与 ``DEL/PURGE``，LRU 缓存 job→plan_run 映射并对单 job 做 ≥500ms 同阶段节流。
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from datetime import datetime, timezone
import json
import logging
import re
import time
from typing import Any, Callable, Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.schemas.artifacts_v2 import V2InfraHealthOut
from backend.api.schemas.monitoring_v2 import Custom4CJobSummaryOut
from backend.core.database import AsyncSessionLocal
from backend.core.nats_bus import (
    KV_JOB_PROGRESS,
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    get_object_store,
    is_object_store_enabled,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    get_log_funnel_v2_settings,
    get_nats_settings,
    get_object_store_settings,
    get_realtime_v2_settings,
    get_telemetry_admission_v2_settings,
)
from backend.models.delivery_v2 import V2DeliveryExport
from backend.models.enums import JobStatus
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.realtime import event_hub as event_hub_mod
from backend.realtime.event_hub import is_ws_v2_enabled, publish_ui_event
from backend.services.admission_v2 import classify_plan_run_engine
from backend.services.artifact_store_v2 import (
    _validate_role_scoped_key,
    collect_v2_infra_health,
    issue_presigned_download_detail,
)
from backend.services.errors import (
    BadRequest,
    Forbidden,
    NotFound,
    ServiceUnavailable,
)
from backend.services.log_funnel_v2 import get_log_funnel_consumer_status
from backend.services.telemetry_kv import (
    get_presence_watcher_status,
    is_telemetry_kv_enabled,
    read_fleet_live_telemetry_bounded,
)

logger = logging.getLogger(__name__)

SIX_STAGE_KEYS: tuple[str, ...] = (
    "FLASH",
    "PRE_TEST",
    "TEST_LAUNCH",
    "LOOP",
    "POST_TEST",
    "FINALIZATION",
)

_STAGE_PROTO_SPECS: dict[str, tuple[str, str, int]] = {
    "WORKFLOW_STAGE_FLASH": ("FLASH", "", 1),
    "WORKFLOW_STAGE_PRE_TEST": ("PRE_TEST", "", 2),
    "WORKFLOW_STAGE_TEST_LAUNCH": ("TEST_LAUNCH", "", 3),
    "WORKFLOW_STAGE_LOOP_4A_MONITOR": ("LOOP", "4A", 4),
    "WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL": ("LOOP", "4B", 4),
    "WORKFLOW_STAGE_LOOP_4C_CUSTOM": ("LOOP", "4C", 4),
    "WORKFLOW_STAGE_POST_5A_DISARM": ("POST_TEST", "5A", 5),
    "WORKFLOW_STAGE_POST_5B_COLLECT": ("POST_TEST", "5B", 5),
    "WORKFLOW_STAGE_POST_5C_CLEANUP": ("POST_TEST", "5C", 5),
}

_TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.ABORTED.value,
    }
)

_RISK_RANK: dict[str, int] = {"S": 3, "A": 2, "B": 1, "UNKNOWN": 0}
_RISK_BY_RANK: dict[int, str] = {3: "S", 2: "A", 1: "B", 0: "UNKNOWN"}
_UPLOAD_STATES_SNAPSHOT = ("VERIFIED", "GRANTED", "FAILED", "NONE")


class MonitoringV2Error(Exception):
    """监控域语义异常（路由层翻译为 HTTP 响应，不依赖 web 框架）。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.code = str(code)
        self.detail = str(detail)
        self.payload = payload


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    value = _as_utc(dt)
    return value.isoformat() if value is not None else None


def _unix_ms_to_iso(raw: Any) -> Optional[str]:
    try:
        ms = int(raw or 0)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat()


def is_monitoring_v2_enabled() -> bool:
    """``STP_V2_*`` 任一开关开启即视为 V2 监控面启用；全 0 时四读接口返回 200 + v2_enabled=false。"""
    admission = get_telemetry_admission_v2_settings()
    return bool(
        get_nats_settings().stp_v2_nats_enabled
        or get_object_store_settings().stp_v2_object_store_enabled
        or get_realtime_v2_settings().stp_v2_ws_enabled
        or admission.stp_v2_telemetry_kv_enabled
        or admission.stp_v2_admission_enabled
        or get_log_funnel_v2_settings().stp_v2_log_funnel_enabled
    )


def _proto_stage_name(stage_value: Any) -> str:
    try:
        return str(agent_v2_pb2.WorkflowStage.Name(int(stage_value)))
    except Exception:
        return "WORKFLOW_STAGE_UNSPECIFIED"


def _proto_outcome_name(outcome_value: Any) -> str:
    try:
        raw = str(agent_v2_pb2.StageExecutionOutcome.Name(int(outcome_value)))
    except Exception:
        return "UNSPECIFIED"
    return raw[len("STAGE_OUTCOME_"):] if raw.startswith("STAGE_OUTCOME_") else raw


def _stage_spec(stage_name: str) -> tuple[str, str, int]:
    return _STAGE_PROTO_SPECS.get(stage_name, ("UNSPECIFIED", "", 0))


# ── I1：JobProgressBridge（KV job_progress → EventHub v2.job.stage_progress）─────


class JobProgressBridge:
    """轻量异步 KV ``job_progress`` 监听桥，补齐真实 ``v2.job.stage_progress`` 生产者。"""

    def __init__(
        self,
        *,
        bus: Optional[NatsBus] = None,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        cache_size: int = 1024,
        throttle_state_size: int = 2048,
        throttle_seconds: float = 0.5,
        clock: Optional[Callable[[], float]] = None,
        progress_bucket: str = KV_JOB_PROGRESS,
    ) -> None:
        self._bus = bus
        self._session_factory = session_factory
        self._progress_bucket = progress_bucket
        self._cache_size = max(1, int(cache_size))
        self._throttle_state_size = max(1, int(throttle_state_size))
        self._throttle_seconds = max(0.0, float(throttle_seconds))
        self._clock = clock or time.monotonic
        self._plan_run_cache: "OrderedDict[int, int]" = OrderedDict()
        self._last_emit: "OrderedDict[int, tuple[tuple[str, str], float]]" = OrderedDict()
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._error_count = 0
        self._published_count = 0

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def cache_size(self) -> int:
        return len(self._plan_run_cache)

    @property
    def published_count(self) -> int:
        return self._published_count

    @property
    def error_count(self) -> int:
        return self._error_count

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._task = asyncio.create_task(self._watch_loop(), name="v2-job-progress-bridge")

    async def wait_ready(self, *, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                bus = self._bus or get_nats_bus()
                kv = await bus.get_kv(self._progress_bucket)
                watcher = await kv.watch("job.*")
                initial_sync_done = False
                try:
                    async for entry in watcher:
                        if self._stop_event.is_set():
                            break
                        if entry is None:
                            initial_sync_done = True
                            self._ready_event.set()
                            continue
                        if not initial_sync_done:
                            # 跳过 None 哨兵前的全部初始快照，避免重启后把历史快照重放成事件
                            continue
                        await self.handle_watch_entry(entry, initial_sync_done=True)
                finally:
                    try:
                        await watcher.stop()
                    except Exception:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                self._error_count += 1
                logger.warning("v2_job_progress_bridge_error_retrying", exc_info=True)
                await asyncio.sleep(2.0)

    async def handle_watch_entry(self, entry: Any, *, initial_sync_done: bool) -> bool:
        """处理单条 KV watch 条目；返回是否实际发布事件。"""
        if not initial_sync_done:
            return False
        operation = str(getattr(entry, "operation", "PUT") or "PUT").upper()
        if operation in ("DEL", "PURGE"):
            return False
        key = str(getattr(entry, "key", "") or "")
        if not key.startswith("job."):
            return False
        raw = getattr(entry, "value", None)
        if not raw:
            return False
        job_id_from_key: Optional[int] = None
        try:
            job_id_from_key = int(key[4:])
        except (TypeError, ValueError):
            job_id_from_key = None
        ev = agent_v2_pb2.StageProgressEvent()
        try:
            ev.ParseFromString(raw)
        except Exception:
            return False
        job_id = int(ev.job_id or 0) or int(job_id_from_key or 0)
        if job_id <= 0:
            return False
        stage_name = _proto_stage_name(ev.stage)
        stage_key, track, stage_order = _stage_spec(stage_name)
        if stage_order <= 0 or stage_key == "UNSPECIFIED":
            # 拒绝无有效六阶段枚举的畸形 Protobuf，避免广播 WORKFLOW_STAGE_UNSPECIFIED
            return False
        if not is_ws_v2_enabled():
            return False
        plan_run_id = await self._resolve_plan_run_id(job_id)
        if plan_run_id <= 0:
            return False
        outcome_name = _proto_outcome_name(ev.outcome)
        transition_key = (stage_name, str(ev.step_id or ""))
        now_mono = float(self._clock())
        last = self._last_emit.get(job_id)
        if last is not None and last[0] == transition_key:
            if now_mono - last[1] < self._throttle_seconds:
                return False
        self._last_emit[job_id] = (transition_key, now_mono)
        self._last_emit.move_to_end(job_id)
        while len(self._last_emit) > self._throttle_state_size:
            self._last_emit.popitem(last=False)

        payload = {
            "job_id": job_id,
            "plan_run_id": plan_run_id,
            "device_serial": str(ev.device_serial or ""),
            "execution_epoch": int(ev.execution_epoch or 0),
            "lease_fencing_token": int(ev.lease_fencing_token or 0),
            "stage": stage_name,
            "stage_key": stage_key,
            "track": track,
            "step_id": str(ev.step_id or ""),
            "outcome": outcome_name,
            "message": str(ev.message or "")[:512],
            "emitted_at_unix_ms": int(ev.emitted_at_unix_ms or 0),
        }
        try:
            await publish_ui_event(
                f"plan_run:{plan_run_id}",
                "v2.job.stage_progress",
                payload,
            )
        except Exception:
            self._error_count += 1
            logger.debug("v2_job_stage_progress_ui_emit_failed", exc_info=True)
            return False
        self._published_count += 1
        return True

    async def _resolve_plan_run_id(self, job_id: int) -> int:
        cached = self._plan_run_cache.get(job_id)
        if cached is not None:
            self._plan_run_cache.move_to_end(job_id)
            return cached
        plan_run_id = 0
        try:
            async with self._session_factory() as session:
                value = (
                    await session.execute(
                        select(JobInstance.plan_run_id)
                        .where(JobInstance.id == int(job_id))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if value is not None:
                    plan_run_id = int(value)
        except Exception:
            self._error_count += 1
            logger.debug("v2_job_progress_plan_run_lookup_failed job_id=%s", job_id, exc_info=True)
            return 0
        self._plan_run_cache[job_id] = plan_run_id
        self._plan_run_cache.move_to_end(job_id)
        while len(self._plan_run_cache) > self._cache_size:
            self._plan_run_cache.popitem(last=False)
        return plan_run_id


_job_progress_bridge: Optional[JobProgressBridge] = None


def get_job_progress_bridge() -> Optional[JobProgressBridge]:
    return _job_progress_bridge


def get_job_progress_bridge_status() -> dict[str, Any]:
    bridge = _job_progress_bridge
    return {
        "enabled": bool(is_nats_enabled() and is_ws_v2_enabled()),
        "running": bool(bridge is not None and bridge.is_running),
        "cached_jobs": int(bridge.cache_size) if bridge is not None else 0,
    }


async def start_job_progress_bridge() -> Optional[JobProgressBridge]:
    global _job_progress_bridge
    if not (is_nats_enabled() and is_ws_v2_enabled() and is_nats_ready()):
        return None
    if _job_progress_bridge is None:
        _job_progress_bridge = JobProgressBridge()
    await _job_progress_bridge.start()
    logger.info("v2_job_progress_bridge_started")
    return _job_progress_bridge


async def stop_job_progress_bridge() -> None:
    global _job_progress_bridge
    bridge = _job_progress_bridge
    _job_progress_bridge = None
    if bridge is not None:
        await bridge.stop()
        logger.info("v2_job_progress_bridge_stopped")


def reset_job_progress_bridge_for_tests() -> None:
    global _job_progress_bridge
    _job_progress_bridge = None


# ── I4：系统健康聚合（服务端按角色脱敏）────────────────────────────────────────


def _sanitize_infra_for_non_admin(infra: V2InfraHealthOut) -> dict[str, Any]:
    nats_raw = infra.nats if isinstance(infra.nats, dict) else {}
    store_raw = infra.object_store if isinstance(infra.object_store, dict) else {}

    def _as_int(raw: Any) -> int:
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    buckets = store_raw.get("buckets")
    missing_buckets = store_raw.get("missing_buckets")
    return {
        "nats": {
            "enabled": bool(infra.nats_enabled),
            "ready": bool(infra.nats_ready),
            "connected": bool(nats_raw.get("connected")),
            "jetstream_ready": bool(nats_raw.get("jetstream_ready")),
            "streams": _as_int(nats_raw.get("streams")),
            "consumers": _as_int(nats_raw.get("consumers")),
            "memory_bytes": _as_int(nats_raw.get("memory_bytes")),
            "storage_bytes": _as_int(nats_raw.get("storage_bytes")),
        },
        "object_store": {
            "enabled": bool(infra.object_store_enabled),
            "ready": bool(infra.object_store_ready),
            "bucket_count": len(buckets) if isinstance(buckets, list) else 0,
            "missing_bucket_count": len(missing_buckets) if isinstance(missing_buckets, list) else 0,
        },
    }


def _event_hub_runtime_state() -> dict[str, Any]:
    hub = getattr(event_hub_mod, "_event_hub", None)
    enabled = bool(is_ws_v2_enabled())
    return {
        "enabled": enabled,
        "running": bool(enabled and hub is not None),
        "nats_attached": bool(getattr(hub, "nats_attached", False)) if hub is not None else False,
        "subscriber_count": int(getattr(hub, "subscriber_count", 0)) if hub is not None else 0,
        "active_room_count": int(getattr(hub, "active_room_count", 0)) if hub is not None else 0,
    }


async def build_system_health(
    session: AsyncSession,
    *,
    is_admin: bool,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """聚合 V2 基础设施 + 后台消费器/桥运行态 + 导出在途/僵死计数，并对非 admin 脱敏。"""
    ts = now or _utcnow()
    infra_error: Optional[str] = None
    try:
        infra = await collect_v2_infra_health()
    except Exception as exc:  # pragma: no cover - 防御式兜底
        infra_error = str(exc)
        infra = V2InfraHealthOut(
            nats_enabled=bool(get_nats_settings().stp_v2_nats_enabled),
            nats_ready=False,
            object_store_enabled=bool(get_object_store_settings().stp_v2_object_store_enabled),
            object_store_ready=False,
            nats={"connected": False, "error": infra_error},
            object_store={"ready": False, "error": infra_error},
        )

    log_status = get_log_funnel_consumer_status()
    watcher_status = get_presence_watcher_status()
    bridge_status = get_job_progress_bridge_status()
    hub_status = _event_hub_runtime_state()

    pending_count = int(
        (
            await session.execute(
                select(func.count()).select_from(V2DeliveryExport).where(
                    V2DeliveryExport.status == "PENDING"
                )
            )
        ).scalar_one()
        or 0
    )
    running_count = int(
        (
            await session.execute(
                select(func.count()).select_from(V2DeliveryExport).where(
                    V2DeliveryExport.status == "RUNNING"
                )
            )
        ).scalar_one()
        or 0
    )
    stale_count = int(
        (
            await session.execute(
                select(func.count()).select_from(V2DeliveryExport).where(
                    V2DeliveryExport.status == "RUNNING",
                    or_(
                        V2DeliveryExport.claim_expires_at.is_(None),
                        V2DeliveryExport.claim_expires_at <= ts,
                    ),
                )
            )
        ).scalar_one()
        or 0
    )

    if is_admin:
        infrastructure = {
            "nats_enabled": bool(infra.nats_enabled),
            "nats_ready": bool(infra.nats_ready),
            "object_store_enabled": bool(infra.object_store_enabled),
            "object_store_ready": bool(infra.object_store_ready),
            "nats": infra.nats,
            "object_store": infra.object_store,
        }
        if infra_error:
            infrastructure["probe_error"] = infra_error
    else:
        infrastructure = _sanitize_infra_for_non_admin(infra)

    nats_detail = (
        {"nats": infra.nats}
        if is_admin
        else {
            "connected": bool((infra.nats or {}).get("connected"))
            if isinstance(infra.nats, dict)
            else False,
            "jetstream_ready": bool((infra.nats or {}).get("jetstream_ready"))
            if isinstance(infra.nats, dict)
            else False,
        }
    )
    store_detail = (
        {"object_store": infra.object_store}
        if is_admin
        else {
            "bucket_count": int(infrastructure["object_store"].get("bucket_count", 0)),
            "missing_bucket_count": int(infrastructure["object_store"].get("missing_bucket_count", 0)),
        }
    )
    components = {
        "nats": {
            "enabled": bool(infra.nats_enabled),
            "running": bool(infra.nats_ready),
            "detail": nats_detail,
        },
        "object_store": {
            "enabled": bool(infra.object_store_enabled),
            "running": bool(infra.object_store_ready),
            "detail": store_detail,
        },
        "log_funnel_consumer": {
            "enabled": bool(log_status.get("enabled")),
            "running": bool(log_status.get("running")),
            "detail": (
                {"durable_name": log_status.get("durable_name")}
                if is_admin
                else {}
            ),
        },
        "device_presence_watcher": {
            "enabled": bool(watcher_status.get("enabled")),
            "running": bool(watcher_status.get("running")),
            "detail": {},
        },
        "event_hub": {
            "enabled": bool(hub_status["enabled"]),
            "running": bool(hub_status["running"]),
            "detail": (
                {
                    "nats_attached": bool(hub_status["nats_attached"]),
                    "subscriber_count": int(hub_status["subscriber_count"]),
                    "active_room_count": int(hub_status["active_room_count"]),
                }
            ),
        },
        "job_progress_bridge": {
            "enabled": bool(bridge_status["enabled"]),
            "running": bool(bridge_status["running"]),
            "detail": {"cached_jobs": int(bridge_status["cached_jobs"])},
        },
    }
    return {
        "v2_enabled": True,
        "generated_at": _iso(ts),
        "sanitized": not is_admin,
        "infrastructure": infrastructure,
        "components": components,
        "delivery_exports": {
            "in_flight": pending_count + running_count,
            "pending": pending_count,
            "running": running_count,
            "stale": stale_count,
        },
    }


def fleet_degraded_payload(
    *,
    reason: str,
    now: Optional[datetime] = None,
    v2_enabled: bool = True,
) -> dict[str, Any]:
    """fleet/live-telemetry 统一 200 降级响应：空列表 + 脱敏固定状态码，严禁携带原始异常文本。"""
    return {
        "v2_enabled": bool(v2_enabled),
        "kv_available": False,
        "degraded": True,
        "degraded_code": str(reason),
        "generated_at": _iso(now or _utcnow()),
        "hosts": [],
        "devices": [],
        "missing_host_ids": [],
        "missing_serials": [],
    }


async def build_fleet_live_telemetry(
    *,
    host_ids: Sequence[str] = (),
    serials: Sequence[str] = (),
    bus: Optional[NatsBus] = None,
    max_items: int = 200,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """强校验有界过滤参数后读取机队 KV 实时遥测（拒绝无过滤全桶扫描）。

    部分开关关闭、TelemetryKV/NATS 未启用、NATS 未就绪或读取抛
    ``NatsBusError``/``ServiceUnavailable`` 时，一律返回可序列化降级结果（路由层
    恒 HTTP 200 + ``kv_available=False``），绝不返回 503 或透传原始异常文本。
    """
    unique_hosts = list(dict.fromkeys(str(h).strip() for h in host_ids if str(h).strip()))
    unique_serials = list(dict.fromkeys(str(s).strip() for s in serials if str(s).strip()))
    if not unique_hosts and not unique_serials:
        raise MonitoringV2Error(
            422,
            "V2_FLEET_FILTER_REQUIRED",
            "host_ids or serials filter is required; unbounded fleet bucket scans are forbidden",
        )
    total = len(unique_hosts) + len(unique_serials)
    if total > int(max_items):
        raise MonitoringV2Error(
            422,
            "V2_FLEET_FILTER_TOO_LARGE",
            f"filter selector count {total} exceeds hard limit {int(max_items)}",
        )
    if bus is None:
        if not is_telemetry_kv_enabled():
            return fleet_degraded_payload(reason="V2_TELEMETRY_KV_DISABLED", now=now)
        if not is_nats_enabled():
            return fleet_degraded_payload(reason="V2_NATS_DISABLED", now=now)
        if not is_nats_ready():
            return fleet_degraded_payload(reason="V2_NATS_NOT_READY", now=now)
    elif not getattr(bus, "is_connected", True):
        return fleet_degraded_payload(reason="V2_NATS_NOT_READY", now=now)
    try:
        data = await read_fleet_live_telemetry_bounded(
            host_ids=unique_hosts,
            serials=unique_serials,
            bus=bus,
            max_items=max_items,
        )
    except ValueError as exc:
        raise MonitoringV2Error(422, "V2_FLEET_FILTER_INVALID", str(exc)) from exc
    except (ServiceUnavailable, NatsBusError):
        return fleet_degraded_payload(reason="V2_KV_UNAVAILABLE", now=now)
    return {
        "v2_enabled": True,
        "kv_available": True,
        "degraded": False,
        "degraded_code": None,
        "generated_at": _iso(now or _utcnow()),
        "hosts": data["hosts"],
        "devices": data["devices"],
        "missing_host_ids": data["missing_host_ids"],
        "missing_serials": data["missing_serials"],
    }


# ── I4：PlanRun live-state 聚合 ─────────────────────────────────────────────────


def _resolve_progress_bus(bus: Optional[NatsBus]) -> Optional[NatsBus]:
    if bus is not None:
        return bus
    if is_nats_enabled() and is_nats_ready():
        try:
            return get_nats_bus()
        except Exception:
            return None
    return None


async def _read_job_progress_events(
    bus: NatsBus,
    job_ids: Sequence[int],
) -> dict[int, Any]:
    async def _read_one(job_id: int) -> tuple[int, Any]:
        try:
            raw = await bus.kv_get(KV_JOB_PROGRESS, f"job.{job_id}")
        except Exception:
            return job_id, None
        if not raw:
            return job_id, None
        ev = agent_v2_pb2.StageProgressEvent()
        try:
            ev.ParseFromString(raw)
        except Exception:
            return job_id, None
        return job_id, ev

    results = await asyncio.gather(*(_read_one(int(jid)) for jid in job_ids))
    return {jid: ev for jid, ev in results if ev is not None}


_CUSTOM_4C_KV_KEY_PREFIX = "job4c."


def _coerce_int_or_none(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _validate_custom_4c_summary(
    raw: Any,
    *,
    expected_job_id: int,
    expected_epoch: Optional[int],
) -> Optional[dict[str, Any]]:
    """强类型校验 KV / PG 的 custom_4c JSON；代次或 job_id 不符、结构非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    raw_job_id = _coerce_int_or_none(raw.get("job_id"))
    if raw_job_id is None or raw_job_id != int(expected_job_id):
        return None
    raw_epoch = _coerce_int_or_none(raw.get("execution_epoch"))
    if expected_epoch is not None and raw_epoch is not None and raw_epoch != int(expected_epoch):
        return None
    try:
        model = Custom4CJobSummaryOut.model_validate(raw)
    except Exception:
        return None
    dumped = model.model_dump()
    dumped["job_id"] = int(expected_job_id)
    return dumped


async def _read_custom_4c_kv_summaries(
    bus: NatsBus,
    job_ids: Sequence[int],
) -> dict[int, dict[str, Any]]:
    """从 job_progress KV 桶有界读取 job4c.<job_id> JSON；单键异常/坏 JSON 只降级不抛错。"""

    async def _read_one(job_id: int) -> tuple[int, Optional[dict[str, Any]]]:
        try:
            raw = await bus.kv_get(KV_JOB_PROGRESS, f"{_CUSTOM_4C_KV_KEY_PREFIX}{job_id}")
        except Exception:
            return job_id, None
        if not raw:
            return job_id, None
        try:
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
            parsed = json.loads(text)
        except Exception:
            return job_id, None
        if not isinstance(parsed, dict):
            return job_id, None
        return job_id, parsed

    results = await asyncio.gather(*(_read_one(int(jid)) for jid in job_ids))
    return {jid: data for jid, data in results if isinstance(data, dict)}


async def build_plan_run_live_state(
    session: AsyncSession,
    plan_run_id: int,
    *,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """聚合 KV job_progress + v2_job_stream_state 的六阶段进度、LaunchReceipt 与盲态。"""
    ts = now or _utcnow()
    run = await session.get(PlanRun, int(plan_run_id))
    if run is None:
        raise MonitoringV2Error(
            404, "V2_PLAN_RUN_NOT_FOUND", f"PlanRun {plan_run_id} not found",
        )
    root_id = int(run.root_plan_run_id or run.id)
    execution_engine = await classify_plan_run_engine(session, plan_run_id=int(run.id))

    job_rows = (
        await session.execute(
            select(
                JobInstance.id,
                JobInstance.host_id,
                JobInstance.status,
                JobInstance.started_at,
                Device.serial.label("serial"),
                Device.host_id.label("device_host_id"),
            )
            .outerjoin(Device, Device.id == JobInstance.device_id)
            .where(JobInstance.plan_run_id == int(run.id))
            .order_by(JobInstance.id.asc())
        )
    ).mappings().all()
    job_ids = [int(row["id"]) for row in job_rows]

    states_by_job: dict[int, V2JobStreamState] = {}
    if job_ids:
        state_rows = (
            await session.execute(
                select(V2JobStreamState).where(
                    or_(
                        V2JobStreamState.job_id.in_(job_ids),
                        V2JobStreamState.plan_run_id == int(run.id),
                    )
                )
            )
        ).scalars().all()
        for st in state_rows:
            jid = int(st.job_id)
            if jid in job_ids:
                states_by_job[jid] = st

    active_bus = _resolve_progress_bus(bus)
    kv_available = bool(active_bus is not None)
    progress_by_job: dict[int, Any] = {}
    if active_bus is not None and job_ids:
        progress_by_job = await _read_job_progress_events(active_bus, job_ids)

    non_terminal_job_ids = [
        int(row["id"])
        for row in job_rows
        if str(row["status"] or "") not in _TERMINAL_JOB_STATUSES
        and not (
            states_by_job.get(int(row["id"])) is not None
            and states_by_job[int(row["id"])].terminal_status is not None
        )
    ]
    kv_4c_by_job: dict[int, dict[str, Any]] = {}
    if active_bus is not None and non_terminal_job_ids:
        kv_4c_by_job = await _read_custom_4c_kv_summaries(active_bus, non_terminal_job_ids)

    jobs_out: list[dict[str, Any]] = []
    blind_job_count = 0
    launch_receipt_count = 0
    verified_launch_times: list[datetime] = []
    all_jobs_verified_launch = bool(job_rows)

    for row in job_rows:
        jid = int(row["id"])
        host_id = str(row["host_id"] or row["device_host_id"] or "").strip()
        serial = str(row["serial"] or "")
        job_status = str(row["status"] or "")
        st = states_by_job.get(jid)
        ev = progress_by_job.get(jid)
        terminal = bool(
            job_status in _TERMINAL_JOB_STATUSES
            or (st is not None and st.terminal_status is not None)
        )

        ev_stage_name = _proto_stage_name(ev.stage) if ev is not None else ""
        ev_stage_key, ev_track, ev_order = _stage_spec(ev_stage_name)
        ev_outcome = _proto_outcome_name(ev.outcome) if ev is not None else ""
        current_stage: Optional[dict[str, Any]] = None
        if ev is not None and ev_order > 0:
            current_status = ev_outcome if ev_outcome not in ("", "UNSPECIFIED") else "RUNNING"
            current_stage = {
                "stage": ev_stage_key,
                "status": current_status,
                "proto_stage": ev_stage_name,
                "track": ev_track,
                "step_id": str(ev.step_id or ""),
                "outcome": ev_outcome,
                "message": str(ev.message or "")[:512],
                "emitted_at_unix_ms": int(ev.emitted_at_unix_ms or 0),
                "execution_epoch": int(ev.execution_epoch or 0),
                "lease_fencing_token": int(ev.lease_fencing_token or 0),
                "observed": True,
            }

        exec_epoch = (
            int(st.execution_epoch or 0)
            if st is not None
            else int(ev.execution_epoch or 0) if ev is not None else 0
        )
        lease_token = (
            int(st.lease_fencing_token or 0)
            if st is not None
            else int(ev.lease_fencing_token or 0) if ev is not None else 0
        )

        ref_epoch: Optional[int] = None
        if st is not None and st.execution_epoch is not None:
            ref_epoch = int(st.execution_epoch)
        elif ev is not None and ev.execution_epoch is not None:
            ref_epoch = int(ev.execution_epoch)

        pg_4c: Optional[dict[str, Any]] = None
        if st is not None and isinstance(st.metrics_json, dict):
            pg_4c = _validate_custom_4c_summary(
                st.metrics_json.get("custom_4c"),
                expected_job_id=jid,
                expected_epoch=ref_epoch,
            )
        custom_4c: Optional[dict[str, Any]] = pg_4c
        if not terminal and jid in kv_4c_by_job:
            kv_4c = _validate_custom_4c_summary(
                kv_4c_by_job[jid],
                expected_job_id=jid,
                expected_epoch=ref_epoch,
            )
            if kv_4c is not None:
                if pg_4c is None or int(kv_4c["updated_at_unix_ms"]) >= int(
                    pg_4c["updated_at_unix_ms"]
                ):
                    custom_4c = kv_4c

        six_stage_progress: list[dict[str, Any]] = []
        for idx, stage_key in enumerate(SIX_STAGE_KEYS, start=1):
            status = "PENDING"
            if current_stage is not None:
                if idx < ev_order:
                    status = "SUCCEEDED"
                elif idx == ev_order:
                    status = current_stage["status"]
            if terminal and idx == len(SIX_STAGE_KEYS):
                if job_status == JobStatus.COMPLETED.value:
                    status = "SUCCEEDED"
                elif job_status == JobStatus.ABORTED.value:
                    status = "ABORTED"
                else:
                    status = "FAILED"
            is_current = bool(current_stage is not None and idx == ev_order)
            six_stage_progress.append(
                {
                    "stage": stage_key,
                    "status": status,
                    "proto_stage": current_stage["proto_stage"] if is_current else "",
                    "track": current_stage["track"] if is_current else "",
                    "step_id": current_stage["step_id"] if is_current else "",
                    "outcome": current_stage["outcome"] if is_current else "",
                    "message": current_stage["message"] if is_current else "",
                    "emitted_at_unix_ms": (
                        current_stage["emitted_at_unix_ms"] if is_current else 0
                    ),
                    "execution_epoch": exec_epoch,
                    "lease_fencing_token": lease_token,
                    "observed": bool(is_current or (current_stage is not None and idx < ev_order)),
                }
            )

        has_receipt = bool(st.has_launch_receipt) if st is not None else False
        launch_verified = bool(st.launch_verified) if st is not None else False
        launched_at = _as_utc(st.launched_at) if st is not None else None
        if has_receipt:
            launch_receipt_count += 1
        effective_timing_start = (
            _iso(launched_at) if (has_receipt and launch_verified and launched_at is not None) else None
        )
        if effective_timing_start is not None and launched_at is not None:
            verified_launch_times.append(launched_at)
        else:
            all_jobs_verified_launch = False

        health_status = (
            str(st.collector_health_status or "UNSPECIFIED").strip().upper()
            if st is not None
            else "UNSPECIFIED"
        )
        alert_active = bool(st.health_alert_active) if st is not None else False
        if execution_engine == "v1":
            # 纯 V1 Run 不存在 V2 日志流事实，不得把 V1 作业误标为盲态
            blind = False
        elif terminal:
            blind = bool(alert_active or health_status != "OK")
        else:
            blind = bool(alert_active or health_status not in ("", "OK", "UNSPECIFIED"))
        if blind:
            blind_job_count += 1

        jobs_out.append(
            {
                "job_id": jid,
                "host_id": host_id,
                "device_serial": serial,
                "status": job_status,
                "execution_epoch": exec_epoch,
                "lease_fencing_token": lease_token,
                "six_stage_progress": six_stage_progress,
                "current_stage": current_stage,
                "launch_receipt": {
                    "present": has_receipt,
                    "verified": launch_verified,
                    "specialty_key": st.specialty_key if st is not None else None,
                    "active_pid": (
                        int(st.active_pid)
                        if st is not None and st.active_pid is not None
                        else None
                    ),
                    "segment_id": st.launch_segment_id if st is not None else None,
                    "probe_evidence": (
                        str(st.launch_probe_evidence or "")[:512]
                        if st is not None and st.launch_probe_evidence
                        else None
                    ),
                    "launched_at": _iso(launched_at),
                },
                "effective_timing_start": effective_timing_start,
                "collector_health": {
                    "status": health_status,
                    "alert_active": alert_active,
                    "blind": blind,
                    "detail": (
                        str(st.collector_health_detail or "")[:512]
                        if st is not None and st.collector_health_detail
                        else None
                    ),
                    "baseline_frozen_at": (
                        _iso(st.baseline_frozen_at) if st is not None else None
                    ),
                    "last_poll_ok_at": (
                        _iso(st.last_poll_ok_at) if st is not None else None
                    ),
                },
                "custom_4c": custom_4c,
                "stream_state": {
                    "has_state": st is not None,
                    "collector_health_status": health_status,
                    "health_alert_active": alert_active,
                    "max_received_seq": int(st.max_received_seq or 0) if st is not None else 0,
                    "received_occurrence_count": (
                        int(st.received_occurrence_count or 0) if st is not None else 0
                    ),
                    "terminal_status": st.terminal_status if st is not None else None,
                    "log_stream_final_seq": (
                        int(st.log_stream_final_seq)
                        if st is not None and st.log_stream_final_seq is not None
                        else None
                    ),
                    "log_occurrence_count": (
                        int(st.log_occurrence_count)
                        if st is not None and st.log_occurrence_count is not None
                        else None
                    ),
                    "log_stream_complete": (
                        bool(st.log_stream_complete)
                        if st is not None and st.log_stream_complete is not None
                        else None
                    ),
                    "ack_status": st.ack_status if st is not None else None,
                    "baseline_frozen_at": (
                        _iso(st.baseline_frozen_at) if st is not None else None
                    ),
                    "last_poll_ok_at": (
                        _iso(st.last_poll_ok_at) if st is not None else None
                    ),
                },
            }
        )

    stage_summary: dict[str, str] = {}
    for idx, stage_key in enumerate(SIX_STAGE_KEYS):
        values = [job["six_stage_progress"][idx]["status"] for job in jobs_out]
        if not values:
            stage_summary[stage_key] = "PENDING"
            continue
        active = [
            v for v in values
            if v in ("RUNNING", "FAILED", "ABORTED", "TIMED_OUT", "SKIPPED", "UNSPECIFIED")
        ]
        if active:
            stage_summary[stage_key] = active[0] if len(set(active)) == 1 else "MIXED"
        elif all(v == "SUCCEEDED" for v in values):
            stage_summary[stage_key] = "SUCCEEDED"
        elif all(v == "PENDING" for v in values):
            stage_summary[stage_key] = "PENDING"
        else:
            stage_summary[stage_key] = "MIXED"

    effective_run_start = (
        _iso(max(verified_launch_times))
        if all_jobs_verified_launch and verified_launch_times
        else None
    )
    return {
        "v2_enabled": True,
        "plan_run_id": int(run.id),
        "root_plan_run_id": root_id,
        "status": str(run.status or ""),
        "execution_engine": execution_engine,
        "generated_at": _iso(ts),
        "kv_available": kv_available,
        "jobs": jobs_out,
        "stages": stage_summary,
        "blind_job_count": blind_job_count,
        "launch_receipt_count": launch_receipt_count,
        "effective_timing_start": effective_run_start,
        "collector_health_blind": blind_job_count > 0,
    }


# ── I4：PlanRun log-monitor 聚合 ────────────────────────────────────────────────


def _risk_rank(label: Any) -> int:
    return _RISK_RANK.get(str(label or "UNKNOWN").strip().upper(), 0)


def _upload_priority(row: V2LogOccurrence) -> int:
    if row.is_representative and str(row.upload_state or "").upper() in ("GRANTED", "VERIFIED"):
        return 4
    if row.is_representative:
        return 3
    state = str(row.upload_state or "").upper()
    if state == "VERIFIED":
        return 2
    if state == "GRANTED":
        return 1
    return 0


async def build_plan_run_log_monitor(
    session: AsyncSession,
    plan_run_id: int,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """聚合流状态主机盲态告警、实时去重 Count/DeviceCount、风险分级与代表证据直传状态。"""
    ts = now or _utcnow()
    run = await session.get(PlanRun, int(plan_run_id))
    if run is None:
        raise MonitoringV2Error(
            404, "V2_PLAN_RUN_NOT_FOUND", f"PlanRun {plan_run_id} not found",
        )
    root_id = int(run.root_plan_run_id or run.id)
    execution_engine = await classify_plan_run_engine(session, root_plan_run_id=root_id)

    run_rows = (
        await session.execute(
            select(PlanRun.id).where(
                or_(PlanRun.id == root_id, PlanRun.root_plan_run_id == root_id)
            )
        )
    ).scalars().all()
    run_ids = [int(x) for x in run_rows] or [int(run.id)]
    if int(run.id) not in run_ids:
        run_ids.append(int(run.id))

    job_rows = (
        await session.execute(
            select(
                JobInstance.id,
                JobInstance.plan_run_id,
                JobInstance.host_id,
                JobInstance.status,
                Device.serial.label("serial"),
                Device.host_id.label("device_host_id"),
            )
            .outerjoin(Device, Device.id == JobInstance.device_id)
            .where(JobInstance.plan_run_id.in_(run_ids))
            .order_by(JobInstance.id.asc())
        )
    ).mappings().all()
    job_ids = [int(row["id"]) for row in job_rows]
    job_by_id = {int(row["id"]): row for row in job_rows}

    expected_hosts: set[str] = set()
    for row in job_rows:
        host = str(row["host_id"] or row["device_host_id"] or "").strip()
        if host:
            expected_hosts.add(host)
    host_rows = (
        await session.execute(
            select(PlanRunHost.host_id).where(PlanRunHost.plan_run_id.in_(run_ids))
        )
    ).scalars().all()
    for host in host_rows:
        cleaned = str(host or "").strip()
        if cleaned:
            expected_hosts.add(cleaned)

    state_rows: list[V2JobStreamState] = []
    if job_ids:
        state_rows = list(
            (
                await session.execute(
                    select(V2JobStreamState).where(
                        or_(
                            V2JobStreamState.job_id.in_(job_ids),
                            V2JobStreamState.plan_run_id.in_(run_ids),
                        )
                    )
                )
            ).scalars().all()
        )
    occ_rows = (
        await session.execute(
            select(V2LogOccurrence)
            .where(
                or_(
                    V2LogOccurrence.root_plan_run_id == root_id,
                    V2LogOccurrence.plan_run_id.in_(run_ids),
                )
            )
            .order_by(V2LogOccurrence.occurred_at.asc(), V2LogOccurrence.id.asc())
        )
    ).scalars().all()

    # ── 流状态与主机盲态告警 ─────────────────────────────────────────────────────
    streams_out: list[dict[str, Any]] = []
    states_by_host: dict[str, list[V2JobStreamState]] = {}
    for st in state_rows:
        job = job_by_id.get(int(st.job_id))
        host_id = str(
            (job["host_id"] if job is not None else "") or st.host_id or ""
        ).strip()
        if host_id:
            states_by_host.setdefault(host_id, []).append(st)
        job_status = str(job["status"] or "") if job is not None else ""
        serial = (
            str(job["serial"] or "")
            if job is not None and job["serial"]
            else str(st.device_serial or "")
        )
        terminal = bool(
            job_status in _TERMINAL_JOB_STATUSES or st.terminal_status is not None
        )
        health_status = str(st.collector_health_status or "UNSPECIFIED").strip().upper()
        alert_active = bool(st.health_alert_active)
        if terminal:
            blind = bool(alert_active or health_status != "OK")
        else:
            blind = bool(alert_active or health_status not in ("", "OK", "UNSPECIFIED"))
        streams_out.append(
            {
                "job_id": int(st.job_id),
                "host_id": host_id,
                "device_serial": serial,
                "collector_health_status": health_status,
                "alert_active": alert_active,
                "blind": blind,
                "max_received_seq": int(st.max_received_seq or 0),
                "received_occurrence_count": int(st.received_occurrence_count or 0),
                "log_stream_final_seq": (
                    int(st.log_stream_final_seq) if st.log_stream_final_seq is not None else None
                ),
                "log_occurrence_count": (
                    int(st.log_occurrence_count) if st.log_occurrence_count is not None else None
                ),
                "log_stream_complete": (
                    bool(st.log_stream_complete) if st.log_stream_complete is not None else None
                ),
                "terminal_status": st.terminal_status or (job_status or None),
                "ack_status": st.ack_status,
            }
        )
    streams_out.sort(key=lambda item: item["job_id"])

    jobs_by_host: dict[str, list[int]] = {}
    for row in job_rows:
        host = str(row["host_id"] or row["device_host_id"] or "").strip()
        if host:
            jobs_by_host.setdefault(host, []).append(int(row["id"]))

    all_hosts = sorted(expected_hosts | set(jobs_by_host) | set(states_by_host))
    host_alerts: list[dict[str, Any]] = []
    blind_host_count = 0
    health_rank = {
        "ERROR": 5,
        "STORAGE_FULL": 4,
        "PERMISSION_DENIED": 3,
        "TOOL_MISSING": 3,
        "UNSPECIFIED": 2,
        "OK": 0,
        "": 0,
    }
    for host in all_hosts:
        host_states = states_by_host.get(host, [])
        host_job_ids = sorted(jobs_by_host.get(host, []))
        reasons: list[str] = []
        if execution_engine != "v1":
            if not host_states:
                reasons.append("no_stream_state")
            else:
                if any(bool(s.health_alert_active) for s in host_states):
                    reasons.append("collector_alert_active")
                unhealthy = False
                for s in host_states:
                    status = str(s.collector_health_status or "UNSPECIFIED").strip().upper()
                    job = job_by_id.get(int(s.job_id))
                    job_status = str(job["status"] or "") if job is not None else ""
                    terminal = bool(
                        job_status in _TERMINAL_JOB_STATUSES or s.terminal_status is not None
                    )
                    if terminal:
                        if status != "OK":
                            unhealthy = True
                    elif status not in ("", "OK", "UNSPECIFIED"):
                        unhealthy = True
                if unhealthy:
                    reasons.append("collector_health_unresolved")
        worst_health = "OK" if host_states else "UNSPECIFIED"
        detail: Optional[str] = None
        for s in host_states:
            status = str(s.collector_health_status or "UNSPECIFIED").strip().upper()
            if health_rank.get(status, 1) > health_rank.get(worst_health, 0):
                worst_health = status
            if detail is None and s.collector_health_detail:
                detail = str(s.collector_health_detail)[:512]
        blind = bool(reasons)
        if blind:
            blind_host_count += 1
        host_alerts.append(
            {
                "host_id": host,
                "state": "BLIND" if blind else "HEALTHY",
                "blind": blind,
                "alert_active": any(bool(s.health_alert_active) for s in host_states),
                "collector_health_status": worst_health,
                "collector_health_detail": detail,
                "job_ids": host_job_ids,
                "jobs_total": len(host_job_ids),
                "jobs_with_state": len(host_states),
                "reasons": reasons,
            }
        )

    # ── 实时去重 Count/DeviceCount、风险分级与代表证据直传状态 ──────────────────
    groups: dict[tuple[str, str, int], list[V2LogOccurrence]] = {}
    risk_counts: Counter[str] = Counter({label: 0 for label in ("S", "A", "B", "UNKNOWN")})
    all_devices: set[str] = set()
    for occ in occ_rows:
        platform = str(occ.platform or "").strip().lower() or "unspecified"
        build = str(occ.build_version or "")
        key = (platform, build, int(occ.issue_signature_id))
        groups.setdefault(key, []).append(occ)
        risk_label = _RISK_BY_RANK.get(_risk_rank(occ.risk_level), "UNKNOWN")
        risk_counts[risk_label] += 1
        if occ.device_serial:
            all_devices.add(str(occ.device_serial))

    issue_groups: list[dict[str, Any]] = []
    upload_counts: Counter[str] = Counter({state: 0 for state in _UPLOAD_STATES_SNAPSHOT})
    for (platform, build, signature_id), rows in sorted(groups.items()):
        devices = sorted({str(r.device_serial) for r in rows if r.device_serial})
        hosts = sorted({str(r.host_id) for r in rows if r.host_id})
        max_rank = max((_risk_rank(r.risk_level) for r in rows), default=0)
        risk_label = _RISK_BY_RANK.get(max_rank, "UNKNOWN")
        rep_row = max(rows, key=_upload_priority)
        rep_state = str(rep_row.upload_state or "NONE").upper()
        if rep_row.is_representative and rep_state == "NONE":
            rep_state = "NONE"
        upload_counts[rep_state if rep_state in upload_counts else "NONE"] += 1
        occurred_times = [t for t in (_as_utc(r.occurred_at) for r in rows) if t is not None]
        first_row = rows[0]
        issue_groups.append(
            {
                "platform": platform,
                "build_version": build,
                "build_version_missing": any(bool(r.build_version_missing) for r in rows),
                "issue_signature_id": signature_id,
                "issue_signature": str(first_row.issue_signature or ""),
                "event_subtype": str(first_row.event_subtype or ""),
                "process_name": str(first_row.process_name or ""),
                "risk_level": risk_label,
                "count": len(rows),
                "device_count": len(devices),
                "device_ids": devices,
                "host_ids": hosts,
                "occurred_first_at": _iso(min(occurred_times)) if occurred_times else None,
                "occurred_last_at": _iso(max(occurred_times)) if occurred_times else None,
                "representative": {
                    "upload_state": rep_state,
                    "occurrence_key": str(rep_row.occurrence_key or ""),
                    "device_serial": str(rep_row.device_serial or ""),
                    "host_id": str(rep_row.host_id or ""),
                    "zstd_verified": bool(rep_row.zstd_verified),
                    "is_representative": bool(rep_row.is_representative),
                    "upload_attempts": int(rep_row.upload_attempts or 0),
                    "upload_error": rep_row.upload_error,
                    "upload_verified_at": _iso(rep_row.upload_verified_at),
                },
            }
        )

    return {
        "v2_enabled": True,
        "plan_run_id": int(run.id),
        "root_plan_run_id": root_id,
        "execution_engine": execution_engine,
        "generated_at": _iso(ts),
        "host_alerts": host_alerts,
        "blind_host_count": blind_host_count,
        "streams": streams_out,
        "issue_groups": issue_groups,
        "occurrence_count": len(occ_rows),
        "device_count": len(all_devices),
        "risk_counts": dict(risk_counts),
        "representative_upload_counts": dict(upload_counts),
    }


# ── I5：4C 自定义产物用户态只读列举与预签名下载（#4769 / ADR-0076 v1.2 D6）──────────

_CUSTOM_ARTIFACT_RUN_PREFIX_FMT = "custom-artifacts/{plan_run_id}/"
_CUSTOM_4C_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def _custom_artifacts_disabled_list_payload(plan_run_id: int) -> dict[str, Any]:
    return {
        "v2_enabled": False,
        "plan_run_id": int(plan_run_id),
        "items": [],
        "truncated": False,
        "next_cursor": None,
        "degraded": False,
        "degraded_code": None,
    }


def _custom_artifacts_degraded_list_payload(plan_run_id: int) -> dict[str, Any]:
    return {
        "v2_enabled": True,
        "plan_run_id": int(plan_run_id),
        "items": [],
        "truncated": False,
        "next_cursor": None,
        "degraded": True,
        "degraded_code": "V2_OBJECT_STORE_UNAVAILABLE",
    }


def _build_custom_artifact_item(raw_key: str, meta: Any, *, plan_run_id: int) -> dict[str, Any]:
    run_prefix = _CUSTOM_ARTIFACT_RUN_PREFIX_FMT.format(plan_run_id=int(plan_run_id))
    rel_to_run = raw_key[len(run_prefix):] if raw_key.startswith(run_prefix) else raw_key
    item_job_id: Optional[int] = None
    item_step_key: Optional[str] = None
    rel_path = rel_to_run
    parts = rel_to_run.split("/")
    if len(parts) >= 2 and parts[0] == "jobs":
        item_job_id = _coerce_int_or_none(parts[1])
        if len(parts) >= 4 and parts[2] == "steps":
            item_step_key = parts[3] or None
            rel_path = "/".join(parts[4:])
    etag = str(getattr(meta, "etag", "") or "").strip('"') or None
    last_modified = _as_utc(getattr(meta, "last_modified", None))
    return {
        "object_key": raw_key,
        "filename": raw_key.rsplit("/", 1)[-1],
        "job_id": item_job_id,
        "step_key": item_step_key,
        "rel_path": rel_path,
        "size_bytes": int(getattr(meta, "size_bytes", 0) or 0),
        "last_modified": last_modified,
        "etag": etag,
    }


async def list_plan_run_custom_artifacts(
    session: AsyncSession,
    plan_run_id: int,
    *,
    job_id: Optional[int] = None,
    limit: int = 200,
    cursor: Optional[str] = None,
    store: Optional[ObjectStoreClient] = None,
) -> dict[str, Any]:
    """只读列举 custom-artifacts/{plan_run_id}/ 下对象；S3 异常返回 200 脱敏降级结构。"""
    pid = int(plan_run_id)
    if not is_monitoring_v2_enabled() or not is_object_store_enabled():
        return _custom_artifacts_disabled_list_payload(pid)

    run = await session.get(PlanRun, pid)
    if run is None:
        raise MonitoringV2Error(404, "V2_PLAN_RUN_NOT_FOUND", f"PlanRun {pid} not found")

    if job_id is not None:
        job_pk = (
            await session.execute(
                select(JobInstance.id).where(
                    JobInstance.id == int(job_id),
                    JobInstance.plan_run_id == pid,
                )
            )
        ).scalar_one_or_none()
        if job_pk is None:
            raise MonitoringV2Error(
                404,
                "V2_JOB_NOT_FOUND",
                f"Job {int(job_id)} not found in PlanRun {pid}",
            )

    prefix = _CUSTOM_ARTIFACT_RUN_PREFIX_FMT.format(plan_run_id=pid)
    if job_id is not None:
        prefix = f"{prefix}jobs/{int(job_id)}/"

    client: Optional[ObjectStoreClient] = store
    if client is None:
        try:
            client = get_object_store()
        except ObjectStoreError:
            client = None
    if client is None:
        logger.warning("v2_custom_artifacts_store_unavailable run=%s", pid)
        return _custom_artifacts_degraded_list_payload(pid)

    try:
        page = await client.list_objects(
            role=ObjectRole.CUSTOM_ARTIFACT,
            prefix=prefix,
            limit=int(limit),
            start_after=cursor,
        )
        run_prefix = _CUSTOM_ARTIFACT_RUN_PREFIX_FMT.format(plan_run_id=pid)
        items = [
            _build_custom_artifact_item(str(meta.object_key), meta, plan_run_id=pid)
            for meta in page.items
            if meta is not None
            and str(getattr(meta, "object_key", "") or "")
            and not str(meta.object_key).endswith("/")
            and str(meta.object_key).startswith(run_prefix)
        ]
        return {
            "v2_enabled": True,
            "plan_run_id": pid,
            "items": items,
            "truncated": bool(page.truncated),
            "next_cursor": page.next_cursor,
            "degraded": False,
            "degraded_code": None,
        }
    except Exception:
        logger.warning("v2_custom_artifacts_list_degraded run=%s", pid, exc_info=True)
        return _custom_artifacts_degraded_list_payload(pid)


async def issue_plan_run_custom_artifact_download_url(
    session: AsyncSession,
    plan_run_id: int,
    *,
    object_key: str,
    ttl_seconds: int = 300,
    store: Optional[ObjectStoreClient] = None,
) -> dict[str, Any]:
    """签发带 plan_run_id 围栏与 attachment 响应头的 4C 产物下载 URL（错误脱敏）。"""
    pid = int(plan_run_id)
    if not is_monitoring_v2_enabled() or not is_object_store_enabled():
        raise MonitoringV2Error(
            503, "V2_OBJECT_STORE_UNAVAILABLE", "object store is disabled or unavailable",
        )

    run = await session.get(PlanRun, pid)
    if run is None:
        raise MonitoringV2Error(404, "V2_PLAN_RUN_NOT_FOUND", f"PlanRun {pid} not found")

    try:
        safe_key = _validate_role_scoped_key(
            ObjectRole.CUSTOM_ARTIFACT,
            str(object_key or ""),
            plan_run_id=pid,
        )
    except BadRequest as exc:
        raise MonitoringV2Error(400, "INVALID_OBJECT_KEY", "object_key is invalid") from exc
    except Forbidden as exc:
        code = (
            str(exc.detail.get("code"))
            if isinstance(exc.detail, dict) and exc.detail.get("code")
            else "OBJECT_KEY_PREFIX_FORBIDDEN"
        )
        raise MonitoringV2Error(403, code, "object_key is outside allowed 4C scope") from exc

    raw_filename = safe_key.rsplit("/", 1)[-1]
    safe_filename = _CUSTOM_4C_FILENAME_SAFE_RE.sub("_", raw_filename).lstrip(".")[:200]
    if not safe_filename:
        safe_filename = "artifact"
    content_disposition = f'attachment; filename="{safe_filename}"'

    client: Optional[ObjectStoreClient] = store
    if client is None:
        try:
            client = get_object_store()
        except ObjectStoreError as exc:
            raise MonitoringV2Error(
                503, "V2_OBJECT_STORE_UNAVAILABLE", "object store is temporarily unavailable",
            ) from exc

    try:
        detail = await issue_presigned_download_detail(
            role=ObjectRole.CUSTOM_ARTIFACT,
            object_key=safe_key,
            ttl_seconds=int(ttl_seconds),
            require_exists=True,
            plan_run_id=pid,
            response_content_disposition=content_disposition,
            store=client,
        )
    except NotFound as exc:
        raise MonitoringV2Error(404, "OBJECT_NOT_FOUND", "object not found") from exc
    except Exception as exc:
        logger.warning("v2_custom_artifact_presign_download_failed run=%s", pid)
        raise MonitoringV2Error(
            503, "V2_OBJECT_STORE_UNAVAILABLE", "object store is temporarily unavailable",
        ) from exc

    return {
        "download_url": detail.download_url,
        "object_key": detail.object_key,
        "filename": safe_filename,
        "size_bytes": int(detail.size_bytes),
        "expires_at": detail.expires_at,
        "ttl_seconds": int(detail.ttl_seconds),
    }
