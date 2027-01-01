"""V2-S5 无前端触发 API 纯异步服务（catalog / devices / preview / dispatch，#4683 v1.3 / #4686 / #4687）。

设计边界：
- 全部 DB 访问仅经 ``AsyncSession``（ADR-0074 D2，零同步 DB / 零同步鉴权）；
- 不直接 import FastAPI / Starlette（.importlinter C2），领域异常由路由层翻译；
- ``STP_V2_*`` 未同时开启 V2 准入与 NATS 开关时：``catalog`` / ``devices`` 返回 HTTP 200
  ``v2_enabled=false`` 降级结构（零 NATS 连接/查询），``preview`` 返回 503 ``V2_TRIGGER_DISABLED``；
- 独立收窄脱敏白名单（严禁复用 ``resource_pool.py::PUBLIC_CONFIG_KEYS``），响应零
  ``router_ip`` / 明文 ``password`` / 内网 IP / ``nats://``；
- ``preview`` 零 DB 写入、零 NATS 发布，产出唯一规范 ``v2_steps``（与
  ``admission_v2.compile_v2_steps`` 完全同构）与不可变确认指纹
  ``stp-v2-trigger-v1:<64hex>``。
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any, Optional

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent.contracts.device_return import OBLIGATION_FAMILIES
from backend.agent.contracts.specialty_registry import (
    SPECIALTY_REGISTRY,
    SpecialtySpec,
    get_specialty_spec,
    parse_semver_tuple,
)
from backend.agent.contracts.vbus_flash import FLASH_LANE_ACTIONS, VBUS_TRIGGER_MODE
from backend.api.schemas.trigger_v2 import (
    TriggerBlockerOut,
    TriggerCatalogNetworkPoolOut,
    TriggerCatalogOut,
    TriggerCatalogProjectOut,
    TriggerCatalogScriptOut,
    TriggerCatalogScriptVersionOut,
    TriggerCatalogSpecialtyOut,
    TriggerCatalogStandardPrestepOut,
    TriggerCatalogSuiteOut,
    TriggerConfirmationItemOut,
    TriggerDeviceLeaseOut,
    TriggerDeviceOut,
    TriggerDevicesOut,
    TriggerDispatchIn,
    TriggerDispatchOut,
    TriggerExcludedDeviceOut,
    TriggerHostReadinessOut,
    TriggerResolvedDeviceOut,
    TriggerV2PreviewIn,
    TriggerV2PreviewOut,
    TriggerV2StepIn,
    TriggerV2StepOut,
)
from backend.core.nats_bus import NatsBusError, is_nats_enabled, is_nats_ready
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.project import Specialty, TestProject
from backend.models.resource_pool import ResourceAllocation, ResourcePool
from backend.models.script import Script
from backend.models.suite import TestCase, TestSuite
from backend.models.user import User
from backend.services.admission_v2 import (
    V2CompileError,
    compile_v2_steps,
    is_admission_v2_enabled,
)
from backend.services.audit_writer import record_audit_async
from backend.services.plan_contract import (
    V2_TRIGGER_ANCHOR_CREATED_BY,
    is_v2_trigger_anchor_plan,
)
from backend.services.telemetry_kv import read_host_capabilities

FINGERPRINT_PREFIX = "stp-v2-trigger-v1:"

_V2_STAGE_CANONICAL_BY_ENUM: dict[int, str] = {
    1: "WORKFLOW_STAGE_FLASH",
    2: "WORKFLOW_STAGE_PRE_TEST",
    3: "WORKFLOW_STAGE_TEST_LAUNCH",
    4: "WORKFLOW_STAGE_LOOP_4A_MONITOR",
    5: "WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL",
    6: "WORKFLOW_STAGE_LOOP_4C_CUSTOM",
    7: "WORKFLOW_STAGE_POST_5A_DISARM",
    8: "WORKFLOW_STAGE_POST_5B_COLLECT",
    9: "WORKFLOW_STAGE_POST_5C_CLEANUP",
}
_V2_STAGE_ENUM_BY_CANONICAL: dict[str, int] = {
    name: enum for enum, name in _V2_STAGE_CANONICAL_BY_ENUM.items()
}
_STAGE_RANK: dict[str, int] = {
    "WORKFLOW_STAGE_FLASH": 1,
    "WORKFLOW_STAGE_PRE_TEST": 2,
    "WORKFLOW_STAGE_TEST_LAUNCH": 3,
    "WORKFLOW_STAGE_LOOP_4A_MONITOR": 4,
    "WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL": 5,
    "WORKFLOW_STAGE_LOOP_4C_CUSTOM": 6,
    "WORKFLOW_STAGE_POST_5A_DISARM": 7,
    "WORKFLOW_STAGE_POST_5B_COLLECT": 8,
    "WORKFLOW_STAGE_POST_5C_CLEANUP": 9,
}

_ACTION_KIND_BUILTIN = "ACTION_KIND_BUILTIN"
_ACTION_KIND_SCRIPT = "ACTION_KIND_SCRIPT"
_BUILTIN_ACTIONS: tuple[str, ...] = (
    "sync_device_time",
    "check_data_free",
    "check_boot_completed",
    "probe_process",
    "stop_process",
    "noop",
)
_BUILTIN_ACTION_SET = frozenset(_BUILTIN_ACTIONS)
_NETWORK_CONSUMER_ACTIONS = frozenset({"setup_network", "connect_wifi", "monkey_setup"})
_FLASH_ACTION_NAMES = frozenset(
    action.split(":", 1)[1] for action in FLASH_LANE_ACTIONS if ":" in action
)
_ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VBUS_SLOT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_CREDENTIAL_KEY_MARKERS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "credential",
    "api_key",
    "private_key",
)
_OBJECT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+=-]{0,511}$")
_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_SENSITIVE_URL_RE = re.compile(
    r"(?i)\b(?:https?|nats|tls|ws|wss|tcp|amqp|redis)://"
)
_CIDR_RE = re.compile(r"(?<![\w.])[0-9a-fA-F:.]{2,}/[0-9]{1,3}(?![\w.])")
_V2_HOST_CAPABILITY_TOKENS = frozenset(
    {
        "v2_six_stage",
        "pkgcache_adr0051",
        "log_funnel_4b",
        "builtin_adb_wire",
        "durable_outbox",
        "execrunner",
        "pull_self_update",
        "readonly_topology",
    }
)
_FINGERPRINT_RE = re.compile(r"^stp-v2-trigger-v1:[0-9a-f]{64}$")
_IDEMPOTENCY_WINDOW_HOURS = 24
_CUSTOM_4C_STAGE = "WORKFLOW_STAGE_LOOP_4C_CUSTOM"
_CUSTOM_4C_MAX_STEPS = 8
_CUSTOM_4C_DEFAULT_INTERVAL_SECONDS = 60
_CUSTOM_4C_DEFAULT_TIMEOUT_SECONDS = 120
_DEFAULT_SYNC_DEVICE_TIME_VERSION = "1.0.1"
_DEFAULT_SYNC_DEVICE_TIME_TIMEZONE = "Asia/Shanghai"
_MONITOR_URL_TEMPLATE = "/execution/plan-runs/{plan_run_id}?section=monitoring"
_DELIVERY_URL_TEMPLATE = "/execution/plan-runs/{plan_run_id}?section=delivery"


class TriggerV2Error(Exception):
    """触发域语义异常（路由层翻译为 HTTP 状态码与结构化 detail）。"""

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


def is_trigger_v2_enabled() -> bool:
    """触发面启用判据：V2 准入与 NATS 开关必须同时开启（现网 V1 恒关闭）。"""
    return bool(is_admission_v2_enabled() and is_nats_enabled())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _sanitize_public_text(value: Any, *, max_len: int = 256) -> Optional[str]:
    """独立收窄白名单出口的文本脱敏：命中 IP/CIDR/URL 时替换为占位符。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if (
        _IPV4_RE.search(text)
        or _SENSITIVE_URL_RE.search(text)
        or _CIDR_RE.search(text)
    ):
        return "<redacted>"
    return text[:max_len]


def _canonical_json_bytes(document: Any) -> bytes:
    return json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _compute_confirmation_fingerprint(document: dict[str, Any]) -> str:
    return FINGERPRINT_PREFIX + hashlib.sha256(
        _canonical_json_bytes(document)
    ).hexdigest()


def _pool_egress(config: Any) -> str:
    if not isinstance(config, dict):
        return "direct"
    raw = config.get("egress")
    if raw is None or str(raw).strip() == "":
        return "direct"
    value = str(raw).strip()
    return value if value in ("direct", "vpn") else "direct"


def _pool_config_digest(config: Any) -> str:
    return hashlib.sha256(
        _canonical_json_bytes(config if isinstance(config, dict) else {})
    ).hexdigest()


def _host_v2_capable(host: Optional[Host], kv_caps: Any) -> bool:
    if host is not None:
        raw_caps = getattr(host, "agent_capabilities", None)
        if isinstance(raw_caps, (list, tuple, set)):
            tokens = {str(c) for c in raw_caps if isinstance(c, str)}
            if tokens & _V2_HOST_CAPABILITY_TOKENS:
                return True
    if kv_caps is not None:
        kv_tokens = {
            str(c) for c in (getattr(kv_caps, "capabilities", None) or [])
            if isinstance(c, str)
        }
        if kv_tokens & _V2_HOST_CAPABILITY_TOKENS:
            return True
        agent_version = str(getattr(kv_caps, "agent_version", "") or "")
        if agent_version.startswith("2."):
            return True
    return False


async def _load_kv_host_capabilities(
    host_ids: list[str],
) -> tuple[dict[str, Any], bool]:
    """NATS 就绪时有界读取主机能力 KV；未就绪/读取失败时降级为不可用。"""
    ids = sorted({h for h in host_ids if h})
    if not ids or not is_nats_ready():
        return {}, False
    if not is_trigger_v2_enabled():
        return {}, False
    try:
        snaps = await asyncio.gather(*(read_host_capabilities(hid) for hid in ids))
    except NatsBusError:
        return {}, False
    out: dict[str, Any] = {}
    for hid, snap in zip(ids, snaps, strict=True):
        if snap is not None and not getattr(snap, "stale", False):
            out[hid] = snap
    return out, True


async def _pool_active_device_counts(
    db: AsyncSession,
    pool_ids: list[int],
) -> dict[int, int]:
    """``DeviceNetworkSession ∪ ResourceAllocation`` 联合去重活跃设备数。"""
    if not pool_ids:
        return {}
    devices_by_pool: dict[int, set[int]] = {pid: set() for pid in pool_ids}
    session_rows = (
        await db.execute(
            select(
                DeviceNetworkSession.resource_pool_id,
                DeviceNetworkSession.device_id,
            ).where(
                DeviceNetworkSession.resource_pool_id.in_(pool_ids),
                DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
            )
        )
    ).all()
    for pool_id, device_id in session_rows:
        devices_by_pool.setdefault(int(pool_id), set()).add(int(device_id))
    alloc_rows = (
        await db.execute(
            select(
                ResourceAllocation.resource_pool_id,
                ResourceAllocation.device_id,
            )
            .join(JobInstance, JobInstance.id == ResourceAllocation.job_instance_id)
            .where(
                ResourceAllocation.resource_pool_id.in_(pool_ids),
                JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
            )
        )
    ).all()
    for pool_id, device_id in alloc_rows:
        devices_by_pool.setdefault(int(pool_id), set()).add(int(device_id))
    return {pid: len(devs) for pid, devs in devices_by_pool.items()}


# ── catalog ─────────────────────────────────────────────────────────────────


def _catalog_specialty(
    specialty_id: Optional[int],
    key: str,
    display_name: str,
    sort_order: int,
    spec: Optional[SpecialtySpec],
) -> TriggerCatalogSpecialtyOut:
    presteps: list[TriggerCatalogStandardPrestepOut] = []
    if spec is not None:
        for pre in spec.standard_presteps:
            presteps.append(
                TriggerCatalogStandardPrestepOut(
                    stage=pre.stage,
                    script_name=pre.script_name,
                    recommended_min_version=pre.recommended_min_version,
                    default_timeout_seconds=int(pre.default_timeout_seconds),
                    default_retry=int(pre.default_retry),
                    default_params=deepcopy(dict(pre.default_params)),
                )
            )
    return TriggerCatalogSpecialtyOut(
        id=specialty_id,
        key=key,
        display_name=display_name,
        sort_order=sort_order,
        requires_standard_presteps=bool(
            spec.requires_standard_presteps if spec is not None else False
        ),
        offline_expected=bool(spec.offline_expected if spec is not None else False),
        default_template=spec.default_template if spec is not None else None,
        standard_presteps=presteps,
    )


async def build_trigger_catalog_async(db: AsyncSession) -> TriggerCatalogOut:
    """``GET /api/v2/triggers/catalog``：可用项目/专项/脚本/网络池/MTBF 套件（脱敏）。"""
    generated_at = _iso(_utcnow())
    if not is_trigger_v2_enabled():
        return TriggerCatalogOut(
            v2_enabled=False,
            degraded=True,
            degraded_code="V2_DISABLED",
            generated_at=generated_at,
        )

    project_rows = (
        await db.execute(
            select(TestProject)
            .where(TestProject.status == "ACTIVE")
            .order_by(TestProject.id)
        )
    ).scalars().all()
    projects = [
        TriggerCatalogProjectOut(
            id=int(row.id),
            project_key=str(row.project_key),
            display_name=_sanitize_public_text(row.display_name) or str(row.project_key),
            jira_project_key=_sanitize_public_text(row.jira_project_key),
            customer=_sanitize_public_text(row.customer),
            source=str(row.source or "USER"),
            status=str(row.status or "ACTIVE"),
            log_profile_version=int(row.log_profile_version or 0),
        )
        for row in project_rows
    ]

    specialty_rows = (
        await db.execute(
            select(Specialty).order_by(Specialty.sort_order, Specialty.id)
        )
    ).scalars().all()
    seen_specialties: set[str] = set()
    specialties: list[TriggerCatalogSpecialtyOut] = []
    for row in specialty_rows:
        key = str(row.key)
        seen_specialties.add(key.strip().lower())
        specialties.append(
            _catalog_specialty(
                int(row.id),
                key,
                str(row.display_name),
                int(row.sort_order or 0),
                get_specialty_spec(key),
            )
        )
    for key, spec in SPECIALTY_REGISTRY.items():
        if key not in seen_specialties:
            specialties.append(
                _catalog_specialty(None, spec.key, spec.display_name, spec.sort_order, spec)
            )
    specialties.sort(key=lambda item: (item.sort_order, item.key))

    script_rows = (
        await db.execute(
            select(Script)
            .where(Script.is_active.is_(True))
            .order_by(Script.name, Script.version)
        )
    ).scalars().all()
    scripts_by_name: dict[str, list[Script]] = {}
    for row in script_rows:
        scripts_by_name.setdefault(str(row.name), []).append(row)
    scripts: list[TriggerCatalogScriptOut] = []
    for name in sorted(scripts_by_name):
        rows = sorted(
            scripts_by_name[name],
            key=lambda r: (
                parse_semver_tuple(r.version) is not None,
                parse_semver_tuple(r.version) or (),
                str(r.version),
            ),
            reverse=True,
        )
        first = rows[0]
        versions = []
        for row in rows:
            cap_list = (
                row.capabilities if isinstance(row.capabilities, list) else []
            )
            versions.append(
                TriggerCatalogScriptVersionOut(
                    version=str(row.version),
                    script_type=str(row.script_type or "python"),
                    content_sha256=str(row.content_sha256 or ""),
                    package_sha256=(
                        str(row.package_sha256)
                        if row.package_sha256 is not None
                        else None
                    ),
                    capabilities=[str(c) for c in cap_list if isinstance(c, str)],
                    is_active=True,
                )
            )
        scripts.append(
            TriggerCatalogScriptOut(
                name=name,
                display_name=_sanitize_public_text(first.display_name),
                category=_sanitize_public_text(first.category),
                active_versions=versions,
            )
        )

    pool_rows = (
        await db.execute(
            select(ResourcePool)
            .where(
                ResourcePool.is_active.is_(True),
                ResourcePool.resource_type == "wifi",
            )
            .order_by(ResourcePool.id)
        )
    ).scalars().all()
    pool_loads = await _pool_active_device_counts(
        db, [int(pool.id) for pool in pool_rows]
    )
    network_pools: list[TriggerCatalogNetworkPoolOut] = []
    for pool in pool_rows:
        config = pool.config if isinstance(pool.config, dict) else {}
        max_dph_raw = config.get("max_devices_per_host")
        max_dph = (
            int(max_dph_raw)
            if isinstance(max_dph_raw, int)
            and not isinstance(max_dph_raw, bool)
            and max_dph_raw > 0
            else None
        )
        max_concurrent = int(pool.max_concurrent_devices or 0)
        active_devices = int(pool_loads.get(int(pool.id), 0))
        network_pools.append(
            TriggerCatalogNetworkPoolOut(
                id=int(pool.id),
                name=_sanitize_public_text(pool.name) or f"pool-{pool.id}",
                resource_type="wifi",
                egress=_pool_egress(config),
                ssid=_sanitize_public_text(config.get("ssid")),
                band=_sanitize_public_text(config.get("band")),
                max_devices_per_host=max_dph,
                max_concurrent_devices=max_concurrent,
                active_devices=active_devices,
                available_capacity=max(0, max_concurrent - active_devices),
            )
        )

    suite_rows = (
        await db.execute(
            select(TestSuite)
            .where(TestSuite.is_active.is_(True))
            .order_by(TestSuite.id)
        )
    ).scalars().all()
    suite_ids = [int(suite.id) for suite in suite_rows]
    case_counts: dict[int, int] = {}
    if suite_ids:
        count_rows = (
            await db.execute(
                select(TestCase.suite_id, func.count(TestCase.id))
                .where(TestCase.suite_id.in_(suite_ids))
                .group_by(TestCase.suite_id)
            )
        ).all()
        case_counts = {int(sid): int(cnt) for sid, cnt in count_rows}
    mtbf_suites = [
        TriggerCatalogSuiteOut(
            id=int(suite.id),
            name=str(suite.name),
            display_name=_sanitize_public_text(suite.display_name),
            project_id=int(suite.project_id) if suite.project_id is not None else None,
            is_active=bool(suite.is_active),
            case_count=int(case_counts.get(int(suite.id), 0)),
        )
        for suite in suite_rows
    ]

    return TriggerCatalogOut(
        v2_enabled=True,
        degraded=False,
        generated_at=generated_at,
        projects=projects,
        specialties=specialties,
        scripts=scripts,
        network_pools=network_pools,
        mtbf_suites=mtbf_suites,
        builtin_actions=list(_BUILTIN_ACTIONS),
    )


# ── devices ─────────────────────────────────────────────────────────────────


def _device_state(
    device: Device,
    host: Optional[Host],
    lease: Optional[DeviceLease],
    debt_families: list[str],
    queued_ids: list[int],
    kv_caps: Any,
    *,
    is_vbus: bool,
) -> dict[str, Any]:
    host_id = str(device.host_id) if device.host_id else None
    host_retired = bool(host is not None and getattr(host, "retired_at", None) is not None)
    host_online = bool(
        host is not None and host.status == "ONLINE" and not host_retired
    )
    host_v2_capable = _host_v2_capable(host, kv_caps)
    device_online = device.status == "ONLINE"
    debt_families_sorted = sorted({str(f) for f in debt_families if str(f)})
    maintenance_lease = bool(
        lease is not None and lease.lease_type == LeaseType.MAINTENANCE.value
    )
    debt_open = bool(
        debt_families_sorted
        or maintenance_lease
        or device.status == "MAINTENANCE"
    )
    active_lease = (
        TriggerDeviceLeaseOut(
            lease_id=int(lease.id),
            lease_type=str(lease.lease_type),
            status=str(lease.status),
            job_id=int(lease.job_id) if lease.job_id is not None else None,
            lease_generation=int(lease.lease_generation or 0),
        )
        if lease is not None
        else None
    )
    queued_sorted = sorted({int(rid) for rid in queued_ids})
    reasons: list[str] = []
    if debt_open:
        reasons.append("device_return_debt_open")
    if host is None:
        reasons.append("host_missing")
    elif host_retired:
        reasons.append("host_retired")
    else:
        if not host_online:
            reasons.append("host_offline")
        if not host_v2_capable:
            reasons.append("host_not_v2_capable")
    if not device_online and not debt_open and not is_vbus:
        reasons.append("device_offline")
    if lease is not None and not maintenance_lease:
        reasons.append("device_busy")
    if queued_sorted:
        reasons.append("device_queued")
    if debt_open or host is None or host_retired:
        availability = "blocked"
    elif (lease is not None and not maintenance_lease) or queued_sorted:
        availability = "busy"
    elif not host_online or (not device_online and not is_vbus):
        availability = "offline"
    elif not host_v2_capable:
        availability = "blocked"
    elif reasons:
        availability = "blocked"
    else:
        availability = "available"
    return {
        "host_id": host_id,
        "host_online": host_online,
        "host_v2_capable": host_v2_capable,
        "device_online": device_online,
        "available": availability == "available",
        "availability": availability,
        "blocking_reasons": reasons,
        "device_return_debt_open": debt_open,
        "open_debt_families": debt_families_sorted,
        "maintenance_lease": maintenance_lease,
        "active_lease": active_lease,
        "queued_plan_runs": queued_sorted,
        "vbus_slot_count": (
            int(getattr(kv_caps, "vbus_slot_count", 0))
            if kv_caps is not None
            else None
        ),
    }


async def _load_device_relations(
    db: AsyncSession,
    devices: list[Device],
    *,
    kv_preload: Optional[tuple[dict[str, Any], bool]] = None,
) -> tuple[
    dict[str, Host],
    dict[str, Any],
    bool,
    dict[int, DeviceLease],
    dict[int, list[str]],
    dict[int, list[int]],
]:
    device_ids = [int(d.id) for d in devices]
    host_ids = sorted({str(d.host_id) for d in devices if d.host_id})
    hosts: dict[str, Host] = {}
    if host_ids:
        host_rows = (
            await db.execute(select(Host).where(Host.id.in_(host_ids)))
        ).scalars().all()
        hosts = {str(h.id): h for h in host_rows}
    if kv_preload is not None:
        preloaded_caps, kv_available = kv_preload
        kv_caps_by_host = {
            hid: preloaded_caps[hid]
            for hid in host_ids
            if hid in preloaded_caps
        }
    else:
        kv_caps_by_host, kv_available = await _load_kv_host_capabilities(host_ids)

    lease_by_device: dict[int, DeviceLease] = {}
    debt_by_device: dict[int, list[str]] = {}
    queued_by_device: dict[int, list[int]] = {}
    if device_ids:
        lease_rows = (
            await db.execute(
                select(DeviceLease).where(
                    DeviceLease.device_id.in_(device_ids),
                    DeviceLease.status == LeaseStatus.ACTIVE.value,
                )
            )
        ).scalars().all()
        for lease in lease_rows:
            lease_by_device[int(lease.device_id)] = lease
        debt_rows = (
            await db.execute(
                select(DeviceReturnDebt.device_id, DeviceReturnDebt.family).where(
                    DeviceReturnDebt.device_id.in_(device_ids),
                    DeviceReturnDebt.state == "open",
                )
            )
        ).all()
        for did, family in debt_rows:
            debt_by_device.setdefault(int(did), []).append(str(family))
        queued_rows = (
            await db.execute(
                select(PlanRunTargetDevice.device_id, PlanRun.id)
                .join(PlanRun, PlanRun.id == PlanRunTargetDevice.plan_run_id)
                .where(
                    PlanRunTargetDevice.device_id.in_(device_ids),
                    PlanRun.status.in_(
                        (
                            PlanRunStatus.QUEUED.value,
                            PlanRunStatus.PRECHECK.value,
                        )
                    ),
                )
            )
        ).all()
        for did, run_id in queued_rows:
            queued_by_device.setdefault(int(did), []).append(int(run_id))
    return (
        hosts,
        kv_caps_by_host,
        kv_available,
        lease_by_device,
        debt_by_device,
        queued_by_device,
    )


async def build_trigger_devices_async(
    db: AsyncSession,
    *,
    limit: int = 100,
    device_ids: Optional[list[int]] = None,
    serials: Optional[list[str]] = None,
    platform: Optional[str] = None,
) -> TriggerDevicesOut:
    """``GET /api/v2/triggers/devices``：候选设备实时可用性与占用状态（脱敏）。"""
    generated_at = _iso(_utcnow())
    if not is_trigger_v2_enabled():
        return TriggerDevicesOut(
            v2_enabled=False,
            kv_available=False,
            degraded=True,
            degraded_code="V2_DISABLED",
            generated_at=generated_at,
        )

    capped_limit = max(1, min(200, int(limit)))
    clauses = []
    if device_ids:
        clauses.append(Device.id.in_([int(x) for x in device_ids]))
    if serials:
        clauses.append(Device.serial.in_([str(x) for x in serials]))
    if platform:
        clauses.append(Device.platform == str(platform))

    query = select(Device).order_by(Device.id).limit(capped_limit)
    count_query = select(func.count()).select_from(Device)
    if clauses:
        query = query.where(*clauses)
        count_query = count_query.where(*clauses)
    device_rows = (await db.execute(query)).scalars().all()
    total = int((await db.execute(count_query)).scalar() or 0)

    (
        hosts,
        kv_caps_by_host,
        kv_available,
        lease_by_device,
        debt_by_device,
        queued_by_device,
    ) = await _load_device_relations(db, list(device_rows))

    items: list[TriggerDeviceOut] = []
    for device in device_rows:
        did = int(device.id)
        host_id = str(device.host_id) if device.host_id else None
        host = hosts.get(host_id) if host_id else None
        kv_caps = kv_caps_by_host.get(host_id) if host_id else None
        state = _device_state(
            device,
            host,
            lease_by_device.get(did),
            debt_by_device.get(did, []),
            queued_by_device.get(did, []),
            kv_caps,
            is_vbus=False,
        )
        items.append(
            TriggerDeviceOut(
                device_id=did,
                serial=str(device.serial),
                model=_sanitize_public_text(device.model),
                platform=_sanitize_public_text(device.platform),
                build_display_id=_sanitize_public_text(device.build_display_id),
                status=str(device.status or ""),
                device_online=state["device_online"],
                host_id=state["host_id"],
                host_online=state["host_online"],
                host_v2_capable=state["host_v2_capable"],
                available=state["available"],
                availability=state["availability"],
                blocking_reasons=state["blocking_reasons"],
                device_return_debt_open=state["device_return_debt_open"],
                open_debt_families=state["open_debt_families"],
                maintenance_lease=state["maintenance_lease"],
                active_lease=state["active_lease"],
                queued_plan_runs=state["queued_plan_runs"],
                lease_generation=int(device.lease_generation or 0),
                vbus_slot_count=state["vbus_slot_count"],
                adb_state=_sanitize_public_text(device.adb_state),
                adb_connected=(
                    bool(device.adb_connected)
                    if device.adb_connected is not None
                    else None
                ),
                last_seen=_iso(device.last_seen),
            )
        )

    return TriggerDevicesOut(
        v2_enabled=True,
        kv_available=kv_available,
        degraded=False,
        generated_at=generated_at,
        total=total,
        devices=items,
    )


# ── preview：步骤规范化与硬门禁 ─────────────────────────────────────────────


def _parse_stage_name(raw: Any, *, step_id: str) -> str:
    if isinstance(raw, bool):
        raise TriggerV2Error(
            422,
            "INVALID_STEP_STAGE",
            f"step {step_id} has invalid stage",
            {"step_id": step_id},
        )
    if isinstance(raw, int):
        canonical = _V2_STAGE_CANONICAL_BY_ENUM.get(raw)
        if canonical is not None:
            return canonical
        raise TriggerV2Error(
            422,
            "INVALID_STEP_STAGE",
            f"step {step_id} has invalid stage",
            {"step_id": step_id},
        )
    if isinstance(raw, str) and raw.strip():
        token = raw.strip().upper()
        if token in _V2_STAGE_ENUM_BY_CANONICAL:
            return token
        candidate = token if token.startswith("WORKFLOW_STAGE_") else f"WORKFLOW_STAGE_{token}"
        if candidate in _V2_STAGE_ENUM_BY_CANONICAL:
            return candidate
    raise TriggerV2Error(
        422,
        "INVALID_STEP_STAGE",
        f"step {step_id} has invalid stage",
        {"step_id": step_id},
    )


def _normalize_action_kind_token(raw: Any) -> str:
    if isinstance(raw, bool) or raw is None:
        return ""
    if isinstance(raw, int):
        if raw == 1:
            return "builtin"
        if raw == 2:
            return "script"
        return ""
    token = str(raw).strip().upper()
    if token in ("ACTION_KIND_BUILTIN", "BUILTIN", "1"):
        return "builtin"
    if token in ("ACTION_KIND_SCRIPT", "SCRIPT", "2"):
        return "script"
    return ""


def _split_action_spec(raw: Any) -> tuple[str, str, str]:
    if not isinstance(raw, str):
        return "", "", ""
    text = raw.strip()
    if not text:
        return "", "", ""
    kind = ""
    prefix, sep, rest = text.partition(":")
    if sep and prefix.strip().lower() in ("builtin", "script"):
        kind = prefix.strip().lower()
        text = rest.strip()
    name = text
    version = ""
    if "@" in text:
        name, _, version = text.partition("@")
        name = name.strip()
        version = version.strip()
    return kind, name.strip(), version


def _check_forbidden_params(value: Any, *, step_id: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key).strip()
            low = key_text.lower()
            if low == "skip_disarm":
                raise TriggerV2Error(
                    422,
                    "SKIP_DISARM_FORBIDDEN",
                    "skip_disarm is not accepted for V2 triggers; Stage 5A disarm is mandatory",
                    {"step_id": step_id},
                )
            if low == "params_json":
                raise TriggerV2Error(
                    422,
                    "PARAMS_JSON_FORBIDDEN",
                    f"step {step_id} params must not carry nested params_json",
                    {"step_id": step_id},
                )
            if any(marker in low for marker in _CREDENTIAL_KEY_MARKERS):
                raise TriggerV2Error(
                    422,
                    "CREDENTIAL_IN_STEP_PARAMS_FORBIDDEN",
                    f"step {step_id} params must not carry credentials",
                    {"step_id": step_id},
                )
            if low in ("network_pool_id", "wifi_pool_id"):
                raise TriggerV2Error(
                    422,
                    "NETWORK_POOL_ID_LOCATION_INVALID",
                    "network_pool_id must be provided only at the top-level request field",
                    {"step_id": step_id},
                )
            _check_forbidden_params(child, step_id=step_id)
    elif isinstance(value, list):
        for item in value:
            _check_forbidden_params(item, step_id=step_id)


def _normalize_action_fields(
    raw: dict[str, Any],
    *,
    step_id: str,
    allow_default_sync_version: bool,
) -> tuple[str, str, str]:
    kind_token = _normalize_action_kind_token(raw.get("action_kind"))
    at_kind, at_name, at_version = _split_action_spec(raw.get("action"))
    pair_kind = ""
    pair_name = ""
    pair_version = ""
    raw_name = raw.get("action_name")
    if isinstance(raw_name, str) and raw_name.strip():
        pair_kind, pair_name, pair_version = _split_action_spec(raw_name)
    kind = kind_token or at_kind or pair_kind
    name = at_name or pair_name
    if name and not kind:
        kind = "script"
    raw_version = raw.get("action_version")
    version = (
        raw_version.strip()
        if isinstance(raw_version, str) and raw_version.strip()
        else ""
    )
    version = version or at_version or pair_version
    if kind == "builtin":
        version = ""
    if kind not in ("builtin", "script") or not name:
        raise TriggerV2Error(
            422,
            "INVALID_V2_STEP_ACTION",
            f"step {step_id} has invalid action specification",
            {"step_id": step_id},
        )
    if kind == "builtin" and name not in _BUILTIN_ACTION_SET:
        raise TriggerV2Error(
            422,
            "UNSUPPORTED_BUILTIN_ACTION",
            f"step {step_id} references an unsupported builtin action",
            {"step_id": step_id, "action_name": name},
        )
    if kind == "script" and not version:
        if allow_default_sync_version and name == "sync_device_time":
            version = _DEFAULT_SYNC_DEVICE_TIME_VERSION
        else:
            raise TriggerV2Error(
                422,
                "SCRIPT_VERSION_REQUIRED",
                f"step {step_id} script action requires action_version",
                {"step_id": step_id, "action_name": name},
            )
    return kind, name, version


def _assemble_step(
    *,
    step_id: str,
    stage: str,
    sort_order: Optional[int],
    enabled: bool,
    kind: str,
    name: str,
    version: str,
    params: dict[str, Any],
    timeout_seconds: Optional[int] = None,
    interval_seconds: Optional[int] = None,
    non_fatal: Optional[bool] = None,
    requires_agent_capabilities: Optional[list[str]] = None,
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": step_id,
        "stage": stage,
        "sort_order": int(sort_order) if sort_order is not None else 0,
        "enabled": bool(enabled),
        "action_kind": (
            _ACTION_KIND_BUILTIN if kind == "builtin" else _ACTION_KIND_SCRIPT
        ),
        "action_name": name,
        "action_version": version if kind == "script" else "",
        "action": f"{kind}:{name}",
        "params": deepcopy(params),
    }
    if timeout_seconds is not None:
        step["timeout_seconds"] = int(timeout_seconds)
    if interval_seconds is not None:
        step["interval_seconds"] = int(interval_seconds)
    if non_fatal is not None:
        step["non_fatal"] = bool(non_fatal)
    if requires_agent_capabilities is not None:
        step["requires_agent_capabilities"] = [
            str(c) for c in requires_agent_capabilities
        ]
    return step


def _unique_step_id(base: str, used: set[str]) -> str:
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base}-{index}"
        index += 1
    used.add(candidate)
    return candidate


def _steps_from_declarative(
    payload: TriggerV2PreviewIn,
    *,
    specialty_spec: Optional[SpecialtySpec],
) -> tuple[list[tuple[tuple[int, int, int], dict[str, Any]]], set[str]]:
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    used_ids: set[str] = set()
    explicit_ids: set[str] = set()
    allow_sync_default = bool(
        specialty_spec is not None and specialty_spec.requires_standard_presteps
    )
    for idx, raw_step in enumerate(payload.steps):
        if not isinstance(raw_step, TriggerV2StepIn):
            continue
        raw_explicit_id = (raw_step.step_id or "").strip()
        if raw_explicit_id:
            if raw_explicit_id in explicit_ids:
                raise TriggerV2Error(
                    422,
                    "DUPLICATE_STEP_ID",
                    f"duplicate step_id {raw_explicit_id!r}",
                    {"step_id": raw_explicit_id},
                )
            explicit_ids.add(raw_explicit_id)
            step_id = raw_explicit_id
            used_ids.add(step_id)
        else:
            step_id = _unique_step_id(f"v2-step-{idx + 1}", used_ids)
        stage = _parse_stage_name(raw_step.stage, step_id=step_id)
        params = deepcopy(raw_step.params) if isinstance(raw_step.params, dict) else {}
        _check_forbidden_params(params, step_id=step_id)
        raw_action = {
            "action_kind": raw_step.action_kind,
            "action_name": raw_step.action_name,
            "action_version": raw_step.action_version,
            "action": raw_step.action,
        }
        kind, name, version = _normalize_action_fields(
            raw_action,
            step_id=step_id,
            allow_default_sync_version=(
                allow_sync_default and stage != _CUSTOM_4C_STAGE
            ),
        )
        if (
            kind == "script"
            and name == "sync_device_time"
            and allow_sync_default
            and "timezone" not in params
        ):
            params["timezone"] = _DEFAULT_SYNC_DEVICE_TIME_TIMEZONE
        enabled = True if raw_step.enabled is None else bool(raw_step.enabled)
        step = _assemble_step(
            step_id=step_id,
            stage=stage,
            sort_order=raw_step.sort_order,
            enabled=enabled,
            kind=kind,
            name=name,
            version=version,
            params=params,
            timeout_seconds=raw_step.timeout_seconds,
            interval_seconds=raw_step.interval_seconds,
            non_fatal=raw_step.non_fatal,
            requires_agent_capabilities=raw_step.requires_agent_capabilities,
        )
        order = (
            _STAGE_RANK[stage],
            raw_step.sort_order if raw_step.sort_order is not None else idx,
            idx,
        )
        entries.append((order, step))
    return entries, used_ids


async def _steps_from_plan(
    db: AsyncSession,
    plan_steps: list[PlanStep],
    *,
    specialty_spec: Optional[SpecialtySpec],
) -> tuple[list[tuple[tuple[int, int, int], dict[str, Any]]], set[str]]:
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
    used_ids: set[str] = set()
    allow_sync_default = bool(
        specialty_spec is not None and specialty_spec.requires_standard_presteps
    )
    for idx, plan_step in enumerate(plan_steps):
        raw_stage = str(plan_step.stage or "").strip()
        lower_stage = raw_stage.lower()
        script_name = str(plan_step.script_name or "").strip()
        if lower_stage == "init":
            stage = (
                "WORKFLOW_STAGE_FLASH"
                if script_name.startswith("flash_")
                else "WORKFLOW_STAGE_PRE_TEST"
            )
        elif lower_stage == "patrol":
            stage = "WORKFLOW_STAGE_LOOP_4A_MONITOR"
        elif lower_stage == "teardown":
            stage = "WORKFLOW_STAGE_POST_5A_DISARM"
        else:
            stage = _parse_stage_name(raw_stage, step_id=str(plan_step.step_key or idx))
        base_id = str(plan_step.step_key or "").strip() or f"v2-step-{idx + 1}"
        step_id = _unique_step_id(base_id, used_ids)
        params = (
            deepcopy(plan_step.params)
            if isinstance(plan_step.params, dict)
            else {}
        )
        _check_forbidden_params(params, step_id=step_id)
        version = str(plan_step.script_version or "").strip()
        if not version:
            if (
                allow_sync_default
                and script_name == "sync_device_time"
                and stage != _CUSTOM_4C_STAGE
            ):
                version = _DEFAULT_SYNC_DEVICE_TIME_VERSION
            else:
                raise TriggerV2Error(
                    422,
                    "SCRIPT_VERSION_REQUIRED",
                    f"step {step_id} script action requires action_version",
                    {"step_id": step_id, "action_name": script_name},
                )
        if (
            script_name == "sync_device_time"
            and allow_sync_default
            and "timezone" not in params
        ):
            params["timezone"] = _DEFAULT_SYNC_DEVICE_TIME_TIMEZONE
        step = _assemble_step(
            step_id=step_id,
            stage=stage,
            sort_order=plan_step.sort_order,
            enabled=bool(plan_step.enabled if plan_step.enabled is not None else True),
            kind="script",
            name=script_name,
            version=version,
            params=params,
            timeout_seconds=plan_step.timeout_seconds,
        )
        order = (
            _STAGE_RANK[stage],
            int(plan_step.sort_order or 0),
            idx,
        )
        entries.append((order, step))
    return entries, used_ids


def _enforce_custom_4c_gates(
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]],
) -> None:
    """WORKFLOW_STAGE_LOOP_4C_CUSTOM 4C 红/绿门禁与规范默认值固化（#4767 §2.4）。"""
    custom_steps = [
        step
        for _order, step in entries
        if step.get("stage") == _CUSTOM_4C_STAGE
    ]
    if not custom_steps:
        return
    if len(custom_steps) > _CUSTOM_4C_MAX_STEPS:
        raise TriggerV2Error(
            422,
            "CUSTOM_4C_STEP_LIMIT_EXCEEDED",
            f"at most {_CUSTOM_4C_MAX_STEPS} custom 4C steps are allowed per trigger",
            {"step_count": len(custom_steps), "max_steps": _CUSTOM_4C_MAX_STEPS},
        )
    for step in custom_steps:
        step_id = str(step.get("step_id") or "")
        if (
            step.get("action_kind") == _ACTION_KIND_SCRIPT
            and not str(step.get("action_version") or "").strip()
        ):
            raise TriggerV2Error(
                422,
                "SCRIPT_VERSION_REQUIRED",
                f"custom 4C step {step_id} script action requires explicit action_version",
                {"step_id": step_id, "action_name": step.get("action_name")},
            )

        raw_non_fatal = step.get("non_fatal")
        if raw_non_fatal is None:
            step["non_fatal"] = True
        elif raw_non_fatal is not True:
            raise TriggerV2Error(
                422,
                "CUSTOM_4C_MUST_BE_NON_FATAL",
                f"custom 4C step {step_id} must be non_fatal=true",
                {"step_id": step_id},
            )

        raw_interval = step.get("interval_seconds")
        if raw_interval is None:
            step["interval_seconds"] = _CUSTOM_4C_DEFAULT_INTERVAL_SECONDS
        elif (
            isinstance(raw_interval, bool)
            or not isinstance(raw_interval, int)
            or not (10 <= raw_interval <= 86400)
        ):
            raise TriggerV2Error(
                422,
                "INVALID_CUSTOM_4C_INTERVAL",
                f"custom 4C step {step_id} interval_seconds must be within 10..86400",
                {"step_id": step_id, "min": 10, "max": 86400},
            )

        raw_timeout = step.get("timeout_seconds")
        if raw_timeout is None:
            step["timeout_seconds"] = _CUSTOM_4C_DEFAULT_TIMEOUT_SECONDS
        elif (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, int)
            or not (5 <= raw_timeout <= 1800)
        ):
            raise TriggerV2Error(
                422,
                "INVALID_CUSTOM_4C_TIMEOUT",
                f"custom 4C step {step_id} timeout_seconds must be within 5..1800",
                {"step_id": step_id, "min": 5, "max": 1800},
            )


def _inject_stability_default_step(
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]],
    *,
    specialty_spec: Optional[SpecialtySpec],
    used_ids: set[str],
) -> None:
    if specialty_spec is None or not specialty_spec.requires_standard_presteps:
        return
    for _order, step in entries:
        if (
            step.get("enabled") is not False
            and step.get("stage") == "WORKFLOW_STAGE_PRE_TEST"
            and step.get("action_name") == "sync_device_time"
        ):
            return
    step_id = _unique_step_id("v2-pre-sync-device-time", used_ids)
    step = _assemble_step(
        step_id=step_id,
        stage="WORKFLOW_STAGE_PRE_TEST",
        sort_order=0,
        enabled=True,
        kind="script",
        name="sync_device_time",
        version=_DEFAULT_SYNC_DEVICE_TIME_VERSION,
        params={"timezone": _DEFAULT_SYNC_DEVICE_TIME_TIMEZONE},
    )
    entries.append(((2, -1, -1), step))


def _apply_firmware_gates(
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]],
    payload: TriggerV2PreviewIn,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    request_key = (
        payload.firmware_object_key.strip()
        if isinstance(payload.firmware_object_key, str)
        and payload.firmware_object_key.strip()
        else None
    )
    request_sha = (
        payload.firmware_manifest_sha256.strip()
        if isinstance(payload.firmware_manifest_sha256, str)
        and payload.firmware_manifest_sha256.strip()
        else None
    )
    request_slot = (
        payload.vbus_slot.strip()
        if isinstance(payload.vbus_slot, str) and payload.vbus_slot.strip()
        else None
    )

    def _validate_sha(raw: str) -> str:
        if not _SHA256_RE.fullmatch(raw):
            raise TriggerV2Error(
                422,
                "FIRMWARE_SHA256_INVALID",
                "firmware_manifest_sha256 must be a 64-hex SHA-256 digest",
            )
        return raw.lower()

    def _validate_key(raw: str) -> str:
        if not _OBJECT_KEY_RE.fullmatch(raw) or ".." in raw:
            raise TriggerV2Error(
                422,
                "FIRMWARE_OBJECT_KEY_INVALID",
                "firmware_object_key is not a valid object key",
            )
        return raw

    def _validate_slot(raw: Any) -> str:
        if isinstance(raw, bool) or raw is None:
            raise TriggerV2Error(
                422,
                "VBUS_SLOT_REQUIRED",
                "vbus_slot is required for VBUS flash steps",
            )
        text = str(raw).strip()
        if not text:
            raise TriggerV2Error(
                422,
                "VBUS_SLOT_REQUIRED",
                "vbus_slot is required for VBUS flash steps",
            )
        if not _VBUS_SLOT_RE.fullmatch(text):
            raise TriggerV2Error(
                422,
                "VBUS_SLOT_INVALID",
                "vbus_slot contains invalid characters",
            )
        return text

    firmware_meta: Optional[dict[str, Any]] = None
    vbus_slot_meta: Optional[str] = None
    validated_request_key = _validate_key(request_key) if request_key else None
    validated_request_sha = _validate_sha(request_sha) if request_sha else None
    validated_request_slot = (
        _validate_slot(request_slot) if request_slot is not None else None
    )

    for _order, step in entries:
        if step.get("action_kind") != _ACTION_KIND_SCRIPT:
            continue
        if step.get("action_name") not in _FLASH_ACTION_NAMES:
            continue
        if step.get("enabled") is False:
            continue
        params = step.setdefault("params", {})
        if not isinstance(params, dict):
            raise TriggerV2Error(
                422,
                "INVALID_V2_STEP_PARAMS",
                f"step {step.get('step_id')} params must be an object",
                {"step_id": step.get("step_id")},
            )
        step_id = str(step.get("step_id") or "")

        raw_key = params.get("firmware_object_key")
        step_key = (
            raw_key.strip()
            if isinstance(raw_key, str) and raw_key.strip()
            else None
        )
        if validated_request_key and step_key and validated_request_key != step_key:
            raise TriggerV2Error(
                422,
                "FIRMWARE_SPEC_CONFLICT",
                f"step {step_id} firmware_object_key conflicts with request field",
                {"step_id": step_id},
            )
        object_key = step_key or validated_request_key
        if not object_key:
            raise TriggerV2Error(
                422,
                "FIRMWARE_OBJECT_KEY_REQUIRED",
                f"step {step_id} requires firmware_object_key",
                {"step_id": step_id},
            )
        object_key = _validate_key(object_key)

        raw_sha = params.get("firmware_manifest_sha256")
        if raw_sha is None:
            raw_sha = params.get("firmware_sha256")
        step_sha = (
            raw_sha.strip()
            if isinstance(raw_sha, str) and raw_sha.strip()
            else None
        )
        if validated_request_sha and step_sha:
            if _validate_sha(step_sha) != validated_request_sha:
                raise TriggerV2Error(
                    422,
                    "FIRMWARE_SPEC_CONFLICT",
                    f"step {step_id} firmware_manifest_sha256 conflicts with request field",
                    {"step_id": step_id},
                )
        sha_value = step_sha or validated_request_sha
        if not sha_value:
            raise TriggerV2Error(
                422,
                "FIRMWARE_SHA256_REQUIRED",
                f"step {step_id} requires firmware_manifest_sha256",
                {"step_id": step_id},
            )
        sha_value = _validate_sha(sha_value)

        trigger_mode = str(params.get("trigger_mode") or "").strip().lower()
        if not trigger_mode and step.get("action_name") == "flash_firmware_unisoc_bsl_vbus":
            trigger_mode = VBUS_TRIGGER_MODE
            params["trigger_mode"] = VBUS_TRIGGER_MODE
        is_vbus = (
            step.get("action_name") == "flash_firmware_unisoc_bsl_vbus"
            or trigger_mode == VBUS_TRIGGER_MODE
        )
        step_slot: Optional[str] = None
        if is_vbus:
            raw_slot = params.get("vbus_slot")
            if raw_slot is not None and (
                not isinstance(raw_slot, str) or raw_slot.strip()
            ):
                step_slot = _validate_slot(raw_slot)
            if validated_request_slot and step_slot and validated_request_slot != step_slot:
                raise TriggerV2Error(
                    422,
                    "VBUS_SLOT_CONFLICT",
                    f"step {step_id} vbus_slot conflicts with request field",
                    {"step_id": step_id},
                )
            slot_value = step_slot or validated_request_slot
            if not slot_value:
                raise TriggerV2Error(
                    422,
                    "VBUS_SLOT_REQUIRED",
                    f"step {step_id} requires vbus_slot for VBUS flash",
                    {"step_id": step_id},
                )
            params["vbus_slot"] = slot_value
            if vbus_slot_meta is None:
                vbus_slot_meta = slot_value
            elif vbus_slot_meta != slot_value:
                raise TriggerV2Error(
                    422,
                    "VBUS_SLOT_CONFLICT",
                    "conflicting vbus_slot values across flash steps",
                )

        params["firmware_object_key"] = object_key
        params["firmware_manifest_sha256"] = sha_value
        if firmware_meta is None:
            firmware_meta = {
                "object_key": object_key,
                "manifest_sha256": sha_value,
            }
        elif (
            firmware_meta["object_key"] != object_key
            or firmware_meta["manifest_sha256"] != sha_value
        ):
            raise TriggerV2Error(
                422,
                "FIRMWARE_SPEC_CONFLICT",
                "conflicting firmware specifications across flash steps",
            )

    if firmware_meta is None and (
        validated_request_key or validated_request_sha
    ):
        firmware_meta = {
            "object_key": validated_request_key,
            "manifest_sha256": validated_request_sha,
        }
    if vbus_slot_meta is None:
        vbus_slot_meta = validated_request_slot
    return firmware_meta, vbus_slot_meta


async def _resolve_latest_active_script_version(
    db: AsyncSession,
    name: str,
) -> Optional[str]:
    rows = (
        await db.execute(
            select(Script).where(Script.name == name, Script.is_active.is_(True))
        )
    ).scalars().all()
    if not rows:
        return None

    def _key(row: Script) -> tuple[Any, ...]:
        parsed = parse_semver_tuple(row.version)
        return (
            1 if parsed is not None else 0,
            parsed or (),
            str(row.version),
        )

    return str(max(rows, key=_key).version)


async def _enforce_network_pairing(
    db: AsyncSession,
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]],
    *,
    pool: Optional[ResourcePool],
    used_ids: set[str],
) -> None:
    consumer_steps = [
        step
        for _order, step in entries
        if step.get("enabled") is not False
        and step.get("action_kind") == _ACTION_KIND_SCRIPT
        and step.get("action_name") in _NETWORK_CONSUMER_ACTIONS
    ]
    if pool is None:
        if consumer_steps:
            raise TriggerV2Error(
                422,
                "NETWORK_POOL_REQUIRED",
                "network_pool_id is required when network-consuming steps are enabled",
            )
        return
    if not consumer_steps:
        raise TriggerV2Error(
            422,
            "NETWORK_POOL_REQUIRES_NETWORK_STEP",
            "network_pool_id requires at least one enabled network-consuming step",
        )
    has_teardown = any(
        step.get("enabled") is not False
        and step.get("action_kind") == _ACTION_KIND_SCRIPT
        and step.get("action_name") == "teardown_network"
        and step.get("stage") == "WORKFLOW_STAGE_POST_5A_DISARM"
        for _order, step in entries
    )
    if has_teardown:
        return
    version = await _resolve_latest_active_script_version(db, "teardown_network")
    if not version:
        raise TriggerV2Error(
            422,
            "TEARDOWN_NETWORK_SCRIPT_UNAVAILABLE",
            "no active teardown_network script version is available",
        )
    step_id = _unique_step_id("v2-auto-teardown-network", used_ids)
    step = _assemble_step(
        step_id=step_id,
        stage="WORKFLOW_STAGE_POST_5A_DISARM",
        sort_order=0,
        enabled=True,
        kind="script",
        name="teardown_network",
        version=version,
        params={},
    )
    entries.append(((7, 10**9, 10**9), step))


async def _validate_scripts_and_collect_meta(
    db: AsyncSession,
    steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    names = sorted(
        {
            str(step.get("action_name") or "")
            for step in steps
            if step.get("action_kind") == _ACTION_KIND_SCRIPT
        }
    )
    rows: list[Script] = []
    if names:
        rows = (
            await db.execute(
                select(Script).where(Script.name.in_(names)).order_by(Script.id)
            )
        ).scalars().all()
    active: dict[tuple[str, str], Script] = {}
    for row in rows:
        if row.is_active:
            active[(str(row.name), str(row.version))] = row
    referenced: set[tuple[str, str]] = set()
    for step in steps:
        if step.get("action_kind") != _ACTION_KIND_SCRIPT:
            continue
        name = str(step.get("action_name") or "")
        version = str(step.get("action_version") or "")
        pair = (name, version)
        referenced.add(pair)
        if pair not in active:
            raise TriggerV2Error(
                422,
                "SCRIPT_VERSION_UNAVAILABLE",
                f"script {name}@{version} is not an active script version",
                {
                    "step_id": step.get("step_id"),
                    "action_name": name,
                    "action_version": version,
                },
            )
    script_meta = [
        {
            "name": row.name,
            "version": row.version,
            "content_sha256": str(row.content_sha256 or ""),
            "package_sha256": (
                str(row.package_sha256) if row.package_sha256 is not None else None
            ),
        }
        for pair, row in sorted(active.items())
        if pair in referenced
    ]
    return script_meta


def _assert_canonical_steps(steps: list[dict[str, Any]]) -> None:
    seen_ids: set[str] = set()
    for step in steps:
        step_id = str(step.get("step_id") or "")
        if not step_id or step_id in seen_ids:
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_INVALID_V2_STEPS",
                "compiled v2_steps contain missing or duplicate step_id",
            )
        seen_ids.add(step_id)
        if step.get("stage") not in _V2_STAGE_ENUM_BY_CANONICAL:
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_INVALID_V2_STEPS",
                f"step {step_id} has non-canonical stage",
                {"step_id": step_id},
            )
        action = str(step.get("action") or "")
        if "@" in action:
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_INVALID_V2_STEPS",
                f"step {step_id} action must not embed @version",
                {"step_id": step_id},
            )
        if step.get("action_kind") not in (_ACTION_KIND_BUILTIN, _ACTION_KIND_SCRIPT):
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_INVALID_V2_STEPS",
                f"step {step_id} has invalid action_kind",
                {"step_id": step_id},
            )
        params = step.get("params")
        if not isinstance(params, dict):
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_INVALID_V2_STEPS",
                f"step {step_id} params must be an object",
                {"step_id": step_id},
            )
        if (
            step.get("action_kind") == _ACTION_KIND_BUILTIN
            and step.get("action_name") == "stop_process"
        ):
            family = params.get("obligation_family")
            if not isinstance(family, str) or family not in OBLIGATION_FAMILIES:
                raise TriggerV2Error(
                    422,
                    "OBLIGATION_FAMILY_REQUIRED",
                    f"step {step_id} builtin:stop_process requires a valid obligation_family",
                    {"step_id": step_id},
                )


def _compile_canonical_steps(
    entries: list[tuple[tuple[int, int, int], dict[str, Any]]],
    *,
    specialty_key: str,
) -> list[dict[str, Any]]:
    ordered = sorted(entries, key=lambda item: item[0])
    raw_steps: list[dict[str, Any]] = []
    for index, (_order, step) in enumerate(ordered):
        step_copy = deepcopy(step)
        step_copy["sort_order"] = index
        raw_steps.append(step_copy)
    snapshot = {
        "workflow_version": 2,
        "plan": {"specialty_key": specialty_key},
        "v2_steps": raw_steps,
    }
    try:
        canonical = compile_v2_steps(snapshot)
    except V2CompileError as exc:
        if exc.code == "stop_process_missing_obligation_family":
            raise TriggerV2Error(
                422,
                "OBLIGATION_FAMILY_REQUIRED",
                "builtin:stop_process requires an explicit obligation_family for this specialty",
                dict(exc.detail),
            ) from exc
        if exc.code == "invalid_obligation_family":
            raise TriggerV2Error(
                422,
                "INVALID_OBLIGATION_FAMILY",
                "builtin:stop_process carries an invalid obligation_family",
                dict(exc.detail),
            ) from exc
        raise TriggerV2Error(
            422,
            "V2_TRIGGER_INVALID_V2_STEPS",
            f"compiled v2_steps rejected: {exc.code}",
            {"compiler_code": exc.code, **dict(exc.detail)},
        ) from exc
    _assert_canonical_steps(canonical)
    return canonical


# ── preview：设备解析 ───────────────────────────────────────────────────────


async def _resolve_preview_devices(
    db: AsyncSession,
    *,
    device_ids: list[int],
    serials: list[str],
    is_vbus: bool,
    kv_preload: Optional[tuple[dict[str, Any], bool]] = None,
) -> dict[str, Any]:
    request_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw in device_ids:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in seen_ids:
            seen_ids.add(value)
            request_ids.append(value)
    request_serials: list[str] = []
    seen_serials: set[str] = set()
    for raw in serials:
        text = str(raw).strip()
        if text and text not in seen_serials:
            seen_serials.add(text)
            request_serials.append(text)

    excluded: list[TriggerExcludedDeviceOut] = []
    fatal: list[TriggerBlockerOut] = []
    queueable: list[TriggerBlockerOut] = []
    warnings: list[TriggerBlockerOut] = []

    clauses = []
    if request_ids:
        clauses.append(Device.id.in_(request_ids))
    if request_serials:
        clauses.append(Device.serial.in_(request_serials))
    device_rows: list[Device] = []
    if clauses:
        device_rows = (
            await db.execute(
                select(Device).where(or_(*clauses)).order_by(Device.id)
            )
        ).scalars().all()
    by_id = {int(d.id): d for d in device_rows}
    by_serial = {str(d.serial): d for d in device_rows}

    resolved_map: dict[int, Device] = {}
    for did in request_ids:
        device = by_id.get(did)
        if device is None:
            excluded.append(
                TriggerExcludedDeviceOut(device_id=did, reason="device_not_found")
            )
            fatal.append(
                TriggerBlockerOut(
                    code="device_not_found",
                    message=f"device id {did} was not found",
                    device_id=did,
                )
            )
        else:
            resolved_map[int(device.id)] = device
    for serial in request_serials:
        device = by_serial.get(serial)
        if device is None:
            excluded.append(
                TriggerExcludedDeviceOut(serial=serial, reason="device_not_found")
            )
            fatal.append(
                TriggerBlockerOut(
                    code="device_not_found",
                    message="requested device serial was not found",
                    serial=serial,
                )
            )
        else:
            resolved_map[int(device.id)] = device

    devices = [resolved_map[key] for key in sorted(resolved_map)]
    (
        hosts,
        kv_caps_by_host,
        kv_available,
        lease_by_device,
        debt_by_device,
        queued_by_device,
    ) = await _load_device_relations(db, devices, kv_preload=kv_preload)

    resolved_out: list[TriggerResolvedDeviceOut] = []
    host_meta: dict[str, dict[str, Any]] = {}
    for device in devices:
        did = int(device.id)
        serial = str(device.serial)
        host_id = str(device.host_id) if device.host_id else None
        host = hosts.get(host_id) if host_id else None
        kv_caps = kv_caps_by_host.get(host_id) if host_id else None
        state = _device_state(
            device,
            host,
            lease_by_device.get(did),
            debt_by_device.get(did, []),
            queued_by_device.get(did, []),
            kv_caps,
            is_vbus=is_vbus,
        )
        reasons = list(state["blocking_reasons"])
        vbus_slot_unavailable = False
        if is_vbus and host is not None and host_id:
            if kv_caps is None:
                warnings.append(
                    TriggerBlockerOut(
                        code="vbus_slot_capability_unverified",
                        message="host capabilities KV unavailable; vbus slot capability unverified",
                        device_id=did,
                        serial=serial,
                        host_id=host_id,
                    )
                )
            elif int(getattr(kv_caps, "vbus_slot_count", 0) or 0) <= 0:
                vbus_slot_unavailable = True
                reasons.append("vbus_slot_unavailable")
        if is_vbus and not state["device_online"] and not state["device_return_debt_open"]:
            warnings.append(
                TriggerBlockerOut(
                    code="device_offline_expected_vbus",
                    message="device is offline; VBUS flash explicitly supports powered-off devices",
                    device_id=did,
                    serial=serial,
                    host_id=host_id,
                )
            )
        if vbus_slot_unavailable:
            fatal.append(
                TriggerBlockerOut(
                    code="vbus_slot_unavailable",
                    message="target host reports no available VBUS slot",
                    device_id=did,
                    serial=serial,
                    host_id=host_id,
                )
            )
        if "device_return_debt_open" in reasons:
            fatal.append(
                TriggerBlockerOut(
                    code="device_return_debt_open",
                    message=(
                        "target device has an active MAINTENANCE lease or open "
                        "DeviceReturnDebt; discharge debt before triggering"
                    ),
                    device_id=did,
                    serial=serial,
                    host_id=host_id,
                )
            )
        elif "host_missing" in reasons:
            fatal.append(
                TriggerBlockerOut(
                    code="host_missing",
                    message="target device has no host record",
                    device_id=did,
                    serial=serial,
                    host_id=host_id,
                )
            )
        elif "host_retired" in reasons:
            fatal.append(
                TriggerBlockerOut(
                    code="host_retired",
                    message="target device belongs to a retired host",
                    device_id=did,
                    serial=serial,
                    host_id=host_id,
                )
            )
        queueable_messages = {
            "host_offline": "host is offline; V2 admission will wait",
            "host_not_v2_capable": "host has not reported V2 agent capabilities",
            "device_offline": "device is offline; V2 admission will wait",
            "device_busy": "device holds an active lease",
            "device_queued": (
                "device is already targeted by an in-flight QUEUED/PRECHECK PlanRun"
            ),
        }
        for reason in reasons:
            if reason in queueable_messages:
                queueable.append(
                    TriggerBlockerOut(
                        code=reason,
                        message=queueable_messages[reason],
                        device_id=did,
                        serial=serial,
                        host_id=host_id,
                    )
                )
        resolved_out.append(
            TriggerResolvedDeviceOut(
                device_id=did,
                serial=serial,
                host_id=host_id,
                host_online=state["host_online"],
                host_v2_capable=state["host_v2_capable"],
                device_online=state["device_online"],
                lease_generation=int(device.lease_generation or 0),
                available=bool(state["available"]) and not vbus_slot_unavailable,
                availability=(
                    "blocked"
                    if vbus_slot_unavailable
                    else state["availability"]
                ),
                blocking_reasons=reasons,
                device_return_debt_open=state["device_return_debt_open"],
                open_debt_families=state["open_debt_families"],
                maintenance_lease=state["maintenance_lease"],
                active_lease=state["active_lease"],
                queued_plan_runs=state["queued_plan_runs"],
            )
        )
        if host_id:
            entry = host_meta.setdefault(
                host_id,
                {
                    "host_id": host_id,
                    "host_online": state["host_online"],
                    "host_v2_capable": state["host_v2_capable"],
                    "device_count": 0,
                    "blocking_reasons": set(),
                },
            )
            entry["device_count"] += 1
            for reason in (
                "host_missing",
                "host_retired",
                "host_offline",
                "host_not_v2_capable",
                "vbus_slot_unavailable",
            ):
                if reason in reasons:
                    entry["blocking_reasons"].add(reason)

    host_readiness = [
        TriggerHostReadinessOut(
            host_id=entry["host_id"],
            host_online=entry["host_online"],
            host_v2_capable=entry["host_v2_capable"],
            device_count=int(entry["device_count"]),
            blocking_reasons=sorted(entry["blocking_reasons"]),
        )
        for _host_id, entry in sorted(host_meta.items())
    ]
    return {
        "resolved_devices": resolved_out,
        "excluded_devices": excluded,
        "host_readiness": host_readiness,
        "fatal_blockers": fatal,
        "queueable_blockers": queueable,
        "warnings": warnings,
        "kv_available": kv_available,
    }


# ── preview：主入口 ─────────────────────────────────────────────────────────


def _step_confirmation_text(step: dict[str, Any]) -> str:
    action = str(step.get("action") or "")
    version = str(step.get("action_version") or "")
    suffix = f"@{version}" if version else ""
    return f"{step.get('step_id')}={action}{suffix} [{step.get('stage')}]"


def _build_confirmation_items(
    *,
    specialty_key: str,
    specialty_display_name: str,
    project_key: Optional[str],
    project_id: Optional[int],
    suite_id: Optional[int],
    suite_name: Optional[str],
    network_pool: Optional[ResourcePool],
    firmware_meta: Optional[dict[str, Any]],
    vbus_slot: Optional[str],
    timeout_seconds: int,
    steps: list[dict[str, Any]],
    resolved_devices: list[TriggerResolvedDeviceOut],
    fatal_blockers: list[TriggerBlockerOut],
    queueable_blockers: list[TriggerBlockerOut],
    warnings: list[TriggerBlockerOut],
) -> list[TriggerConfirmationItemOut]:
    items: list[TriggerConfirmationItemOut] = [
        TriggerConfirmationItemOut(
            code="specialty",
            title="专项",
            detail=f"{specialty_display_name} ({specialty_key})",
            severity="info",
        )
    ]
    if project_id is not None:
        items.append(
            TriggerConfirmationItemOut(
                code="project",
                title="项目",
                detail=f"#{project_id} {project_key or ''}".strip(),
                severity="info",
            )
        )
    items.append(
        TriggerConfirmationItemOut(
            code="steps",
            title="六阶段步骤",
            detail="; ".join(_step_confirmation_text(step) for step in steps),
            severity="info",
        )
    )
    custom_4c_steps = [
        step for step in steps if step.get("stage") == _CUSTOM_4C_STAGE
    ]
    if custom_4c_steps:
        summary_parts = [
            (
                f"{step.get('step_id')}={step.get('action')}@{step.get('action_version')} "
                f"interval={step.get('interval_seconds')}s "
                f"timeout={step.get('timeout_seconds')}s non_fatal=true"
            )
            for step in custom_4c_steps
        ]
        items.append(
            TriggerConfirmationItemOut(
                code="custom_4c",
                title="4C 自定义脚本循环",
                detail=f"{len(custom_4c_steps)} 个 4C 步骤：" + "; ".join(summary_parts),
                severity="info",
            )
        )
    if timeout_seconds > 0:
        items.append(
            TriggerConfirmationItemOut(
                code="timeout",
                title="运行时长上限（秒）",
                detail=str(timeout_seconds),
                severity="info",
            )
        )
    if firmware_meta:
        items.append(
            TriggerConfirmationItemOut(
                code="firmware",
                title="固件",
                detail=(
                    f"object_key={firmware_meta.get('object_key') or ''}, "
                    f"sha256={firmware_meta.get('manifest_sha256') or ''}"
                ),
                severity="risk",
            )
        )
    if vbus_slot:
        items.append(
            TriggerConfirmationItemOut(
                code="vbus_slot",
                title="VBUS 槽位",
                detail=str(vbus_slot),
                severity="risk",
            )
        )
    if network_pool is not None:
        config = network_pool.config if isinstance(network_pool.config, dict) else {}
        ssid = _sanitize_public_text(config.get("ssid")) or ""
        items.append(
            TriggerConfirmationItemOut(
                code="network_pool",
                title="网络池",
                detail=(
                    f"#{network_pool.id} "
                    f"{_sanitize_public_text(network_pool.name) or ''} "
                    f"ssid={ssid} egress={_pool_egress(config)}"
                ).strip(),
                severity="risk",
            )
        )
    if suite_id is not None:
        items.append(
            TriggerConfirmationItemOut(
                code="mtbf_suite",
                title="MTBF 套件",
                detail=f"#{suite_id} {suite_name or ''}".strip(),
                severity="info",
            )
        )
    if resolved_devices:
        items.append(
            TriggerConfirmationItemOut(
                code="target_devices",
                title="目标设备",
                detail=", ".join(
                    f"{dev.serial}(device={dev.device_id},host={dev.host_id or '-'})"
                    for dev in resolved_devices
                ),
                severity="info",
            )
        )
    items.append(
        TriggerConfirmationItemOut(
            code="stage_5a_disarm",
            title="Stage 5A 解除",
            detail="Stage 5A disarm obligations are mandatory; skip_disarm is not accepted",
            severity="risk",
        )
    )
    for blocker in fatal_blockers:
        items.append(
            TriggerConfirmationItemOut(
                code=blocker.code,
                title="致命阻断",
                detail=blocker.message,
                severity="blocking",
            )
        )
    for blocker in queueable_blockers:
        items.append(
            TriggerConfirmationItemOut(
                code=blocker.code,
                title="排队阻塞",
                detail=blocker.message,
                severity="warning",
            )
        )
    for warning in warnings:
        items.append(
            TriggerConfirmationItemOut(
                code=warning.code,
                title="提示",
                detail=warning.message,
                severity="warning",
            )
        )
    return items


def _build_fingerprint_document(
    *,
    mode: str,
    plan_id: Optional[int],
    specialty_key: str,
    project_id: Optional[int],
    project_key: Optional[str],
    project_log_profile_version: Optional[int],
    timeout_seconds: int,
    steps: list[dict[str, Any]],
    resolved_devices: list[TriggerResolvedDeviceOut],
    network_pool: Optional[ResourcePool],
    suite_id: Optional[int],
    firmware_meta: Optional[dict[str, Any]],
    vbus_slot: Optional[str],
    script_meta: list[dict[str, Any]],
) -> dict[str, Any]:
    pool_doc: Optional[dict[str, Any]] = None
    if network_pool is not None:
        config = (
            network_pool.config
            if isinstance(network_pool.config, dict)
            else {}
        )
        pool_doc = {
            "id": int(network_pool.id),
            "name": str(network_pool.name),
            "resource_type": str(network_pool.resource_type),
            "egress": _pool_egress(config),
            "ssid": _sanitize_public_text(config.get("ssid")),
            "band": _sanitize_public_text(config.get("band")),
            "max_concurrent_devices": int(network_pool.max_concurrent_devices or 0),
            "is_active": bool(network_pool.is_active),
            "config_digest": _pool_config_digest(config),
        }
    device_docs = [
        {
            "device_id": dev.device_id,
            "serial": dev.serial,
            "host_id": dev.host_id,
            "lease_generation": dev.lease_generation,
            "host_online": dev.host_online,
            "host_v2_capable": dev.host_v2_capable,
            "device_online": dev.device_online,
            "availability": dev.availability,
            "open_debt_families": sorted(dev.open_debt_families),
            "maintenance_lease": dev.maintenance_lease,
            "active_lease_id": (
                dev.active_lease.lease_id if dev.active_lease is not None else None
            ),
            "queued_plan_run_ids": sorted(dev.queued_plan_runs),
        }
        for dev in sorted(resolved_devices, key=lambda item: item.device_id)
    ]
    return {
        "workflow_version": 2,
        "mode": mode,
        "plan_id": plan_id,
        "specialty_key": specialty_key,
        "project_id": project_id,
        "project_key": project_key,
        "project_log_profile_version": project_log_profile_version,
        "timeout_seconds": timeout_seconds,
        "v2_steps": steps,
        "device_ids": sorted(dev.device_id for dev in resolved_devices),
        "devices": device_docs,
        "network_pool": pool_doc,
        "suite_id": suite_id,
        "firmware": (
            {
                "object_key": firmware_meta.get("object_key"),
                "manifest_sha256": firmware_meta.get("manifest_sha256"),
            }
            if firmware_meta
            else None
        ),
        "vbus_slot": vbus_slot,
        "scripts": script_meta,
    }


async def build_trigger_preview_async(
    db: AsyncSession,
    payload: TriggerV2PreviewIn,
    *,
    kv_preload: Optional[tuple[dict[str, Any], bool]] = None,
) -> TriggerV2PreviewOut:
    """``POST /api/v2/triggers/preview``：零副作用编译、硬门禁与不可变确认指纹。"""
    generated_at = _iso(_utcnow())
    if not is_trigger_v2_enabled():
        raise TriggerV2Error(
            503,
            "V2_TRIGGER_DISABLED",
            "V2 trigger API is disabled (set STP_V2_ADMISSION_ENABLED=1 and STP_V2_NATS_ENABLED=1)",
        )
    if payload.skip_disarm is not None:
        raise TriggerV2Error(
            422,
            "SKIP_DISARM_FORBIDDEN",
            "skip_disarm is not accepted for V2 triggers; Stage 5A disarm is mandatory",
        )

    mode = payload.mode
    plan: Optional[Plan] = None
    plan_steps: list[PlanStep] = []
    plan_id: Optional[int] = None
    specialty_key = ""
    specialty_spec: Optional[SpecialtySpec] = None
    project_id: Optional[int] = payload.project_id
    project_key: Optional[str] = None
    project_log_profile_version: Optional[int] = None
    suite_id: Optional[int] = payload.suite_id
    timeout_seconds = int(payload.timeout_seconds or 0)

    if mode == "plan_id":
        if payload.plan_id is None:
            raise TriggerV2Error(
                422,
                "PLAN_ID_REQUIRED",
                "plan_id is required when mode='plan_id'",
            )
        if payload.steps:
            raise TriggerV2Error(
                422,
                "PLAN_ID_MODE_FORBIDS_STEPS",
                "steps must not be provided when mode='plan_id'",
            )
        plan_id = int(payload.plan_id)
        plan = await db.get(Plan, plan_id)
        if plan is None:
            raise TriggerV2Error(
                404,
                "PLAN_NOT_FOUND",
                f"plan {plan_id} was not found",
            )
        # H3：系统锚点 Plan 全旁路封堵（先于步骤读取/任何配置校验）。
        if is_v2_trigger_anchor_plan(plan):
            raise TriggerV2Error(
                422,
                "SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN",
                "system v2 trigger anchor plan cannot be used as a trigger source",
            )
        plan_specialty_key: Optional[str] = None
        if plan.specialty_id is not None:
            specialty_row = await db.get(Specialty, int(plan.specialty_id))
            if specialty_row is not None:
                plan_specialty_key = str(specialty_row.key).strip().lower()
        request_specialty = (
            payload.specialty_key.strip().lower()
            if isinstance(payload.specialty_key, str)
            and payload.specialty_key.strip()
            else None
        )
        if (
            plan_specialty_key
            and request_specialty
            and plan_specialty_key != request_specialty
        ):
            raise TriggerV2Error(
                422,
                "SPECIALTY_MISMATCH",
                "request specialty_key conflicts with the plan specialty",
            )
        specialty_key = plan_specialty_key or request_specialty or ""
        if not specialty_key:
            raise TriggerV2Error(
                422,
                "SPECIALTY_REQUIRED",
                "specialty_key is required (plan has no specialty)",
            )
        specialty_spec = get_specialty_spec(specialty_key)
        if specialty_spec is None:
            raise TriggerV2Error(
                422,
                "SPECIALTY_UNKNOWN",
                f"unknown specialty_key {specialty_key!r}",
            )
        if (
            plan.project_id is not None
            and payload.project_id is not None
            and int(plan.project_id) != int(payload.project_id)
        ):
            raise TriggerV2Error(
                422,
                "PROJECT_MISMATCH",
                "request project_id conflicts with the plan project",
            )
        project_id = (
            int(plan.project_id)
            if plan.project_id is not None
            else payload.project_id
        )
        if plan.suite_id is not None:
            if payload.suite_id is not None and int(payload.suite_id) != int(plan.suite_id):
                raise TriggerV2Error(
                    422,
                    "SUITE_MISMATCH",
                    "request suite_id conflicts with the plan suite",
                )
            suite_id = int(plan.suite_id)
        if payload.timeout_seconds is None and plan.timeout_seconds is not None:
            timeout_seconds = int(plan.timeout_seconds)
        else:
            timeout_seconds = int(payload.timeout_seconds or 0)
        plan_steps = list(
            (
                await db.execute(
                    select(PlanStep)
                    .where(PlanStep.plan_id == plan_id)
                    .order_by(PlanStep.sort_order, PlanStep.step_key, PlanStep.id)
                )
            ).scalars().all()
        )
        if not plan_steps:
            raise TriggerV2Error(
                422,
                "PLAN_STEPS_EMPTY",
                "plan has no configured steps to derive a V2 trigger from",
            )
    else:
        if payload.plan_id is not None:
            raise TriggerV2Error(
                422,
                "PLAN_ID_NOT_ALLOWED_IN_DECLARATIVE",
                "plan_id is only allowed when mode='plan_id'",
            )
        request_specialty = (
            payload.specialty_key.strip().lower()
            if isinstance(payload.specialty_key, str)
            and payload.specialty_key.strip()
            else ""
        )
        if not request_specialty:
            raise TriggerV2Error(
                422,
                "SPECIALTY_REQUIRED",
                "specialty_key is required for declarative mode",
            )
        specialty_key = request_specialty
        specialty_spec = get_specialty_spec(specialty_key)
        if specialty_spec is None:
            raise TriggerV2Error(
                422,
                "SPECIALTY_UNKNOWN",
                f"unknown specialty_key {specialty_key!r}",
            )
        if not payload.steps:
            raise TriggerV2Error(
                422,
                "V2_STEPS_REQUIRED",
                "steps are required for declarative mode",
            )

    if not payload.device_ids and not payload.serials:
        raise TriggerV2Error(
            422,
            "TARGET_DEVICES_REQUIRED",
            "at least one device_id or serial must be provided",
        )

    # 项目校验
    if project_id is not None:
        project = await db.get(TestProject, int(project_id))
        if project is None or str(project.status or "") != "ACTIVE":
            raise TriggerV2Error(
                422,
                "PROJECT_UNAVAILABLE",
                f"project {project_id} is not an active project",
            )
        project_key = str(project.project_key)
        project_log_profile_version = int(project.log_profile_version or 0)

    # 网络池校验（在步骤配对前拒绝 usb_net / 非活跃池）
    network_pool: Optional[ResourcePool] = None
    if payload.network_pool_id is not None:
        network_pool = await db.get(ResourcePool, int(payload.network_pool_id))
        if network_pool is None:
            raise TriggerV2Error(
                422,
                "NETWORK_POOL_NOT_FOUND",
                f"network pool {payload.network_pool_id} was not found",
            )
        if not bool(network_pool.is_active):
            raise TriggerV2Error(
                422,
                "NETWORK_POOL_INACTIVE",
                f"network pool {payload.network_pool_id} is not active",
            )
        if str(network_pool.resource_type or "") == "usb_net":
            raise TriggerV2Error(
                422,
                "V2_TRIGGER_USBNET_POOL_UNSUPPORTED",
                "usb_net resource pools are not supported for V2 triggers yet",
            )
        if str(network_pool.resource_type or "") != "wifi":
            raise TriggerV2Error(
                422,
                "NETWORK_POOL_TYPE_UNSUPPORTED",
                "only wifi resource pools are supported for V2 triggers",
            )
        config = network_pool.config if isinstance(network_pool.config, dict) else {}
        raw_egress = config.get("egress")
        if raw_egress is not None and str(raw_egress).strip() not in ("", "direct", "vpn"):
            raise TriggerV2Error(
                422,
                "NETWORK_POOL_EGRESS_INVALID",
                f"network pool {payload.network_pool_id} has invalid egress",
            )

    # 步骤构建
    if mode == "plan_id":
        entries, used_ids = await _steps_from_plan(
            db, plan_steps, specialty_spec=specialty_spec
        )
    else:
        entries, used_ids = _steps_from_declarative(
            payload, specialty_spec=specialty_spec
        )
    _inject_stability_default_step(
        entries, specialty_spec=specialty_spec, used_ids=used_ids
    )
    firmware_meta, vbus_slot = _apply_firmware_gates(entries, payload)
    await _enforce_network_pairing(
        db, entries, pool=network_pool, used_ids=used_ids
    )
    _enforce_custom_4c_gates(entries)

    # 排序并先做脚本/套件校验（在 compile 前确定 script_meta 与套件门禁）
    ordered = sorted(entries, key=lambda item: item[0])
    raw_steps_for_validation: list[dict[str, Any]] = []
    for index, (_order, step) in enumerate(ordered):
        step_copy = deepcopy(step)
        step_copy["sort_order"] = index
        raw_steps_for_validation.append(step_copy)
    script_meta = await _validate_scripts_and_collect_meta(
        db, raw_steps_for_validation
    )

    steps_require_mtbf = specialty_key == "mtbf" or any(
        step.get("enabled") is not False
        and step.get("action_kind") == _ACTION_KIND_SCRIPT
        and str(step.get("action_name") or "").startswith("mtbf_")
        for step in raw_steps_for_validation
    )
    if steps_require_mtbf and suite_id is None:
        raise TriggerV2Error(
            422,
            "MTBF_SUITE_REQUIRED",
            "MTBF triggers require an explicit suite_id",
        )
    suite_name: Optional[str] = None
    if suite_id is not None:
        suite = await db.get(TestSuite, int(suite_id))
        if suite is None or not bool(suite.is_active):
            raise TriggerV2Error(
                422,
                "MTBF_SUITE_UNAVAILABLE"
                if steps_require_mtbf
                else "SUITE_UNAVAILABLE",
                f"suite {suite_id} is not an active test suite",
            )
        if (
            suite.project_id is not None
            and project_id is not None
            and int(suite.project_id) != int(project_id)
        ):
            raise TriggerV2Error(
                422,
                "MTBF_SUITE_PROJECT_MISMATCH",
                "suite project does not match trigger project",
            )
        suite_name = str(suite.name)

    canonical_steps = _compile_canonical_steps(
        entries, specialty_key=specialty_key
    )

    # 设备解析与阻塞分类
    is_vbus = any(
        step.get("action_kind") == _ACTION_KIND_SCRIPT
        and step.get("action_name") in _FLASH_ACTION_NAMES
        and (
            step.get("action_name") == "flash_firmware_unisoc_bsl_vbus"
            or str((step.get("params") or {}).get("trigger_mode") or "").strip().lower()
            == VBUS_TRIGGER_MODE
        )
        for step in canonical_steps
        if step.get("enabled") is not False
    )
    device_result = await _resolve_preview_devices(
        db,
        device_ids=[int(x) for x in payload.device_ids],
        serials=[str(x) for x in payload.serials],
        is_vbus=is_vbus,
        kv_preload=kv_preload,
    )
    resolved_devices: list[TriggerResolvedDeviceOut] = device_result["resolved_devices"]
    excluded_devices: list[TriggerExcludedDeviceOut] = device_result["excluded_devices"]
    host_readiness: list[TriggerHostReadinessOut] = device_result["host_readiness"]
    fatal_blockers: list[TriggerBlockerOut] = device_result["fatal_blockers"]
    queueable_blockers: list[TriggerBlockerOut] = device_result["queueable_blockers"]
    warnings: list[TriggerBlockerOut] = device_result["warnings"]

    if not resolved_devices and not any(
        blocker.code == "device_not_found" for blocker in fatal_blockers
    ):
        fatal_blockers.append(
            TriggerBlockerOut(
                code="no_target_devices",
                message="no target devices resolved for preview",
            )
        )

    # 规范化快照（网络池单一落位：plan_snapshot 顶层，绝不重复写入步骤参数或 run_context）
    snapshot_plan: dict[str, Any] = {
        "specialty_key": specialty_key,
        "timeout_seconds": int(timeout_seconds),
    }
    if project_id is not None:
        snapshot_plan["project_id"] = int(project_id)
    plan_snapshot: dict[str, Any] = {
        "workflow_version": 2,
        "plan": snapshot_plan,
        "v2_steps": deepcopy(canonical_steps),
    }
    if payload.network_pool_id is not None:
        plan_snapshot["network_pool_id"] = int(payload.network_pool_id)
    if suite_id is not None:
        plan_snapshot["suite_id"] = int(suite_id)
    if firmware_meta:
        plan_snapshot["firmware_object_key"] = firmware_meta["object_key"]
        plan_snapshot["firmware_manifest_sha256"] = firmware_meta["manifest_sha256"]
    if vbus_slot:
        plan_snapshot["vbus_slot"] = vbus_slot
    run_context: dict[str, Any] = {"execution_engine": "v2"}

    fingerprint: Optional[str] = None
    if not fatal_blockers:
        fingerprint_doc = _build_fingerprint_document(
            mode=mode,
            plan_id=plan_id,
            specialty_key=specialty_key,
            project_id=project_id,
            project_key=project_key,
            project_log_profile_version=project_log_profile_version,
            timeout_seconds=int(timeout_seconds),
            steps=canonical_steps,
            resolved_devices=resolved_devices,
            network_pool=network_pool,
            suite_id=suite_id,
            firmware_meta=firmware_meta,
            vbus_slot=vbus_slot,
            script_meta=script_meta,
        )
        fingerprint = _compute_confirmation_fingerprint(fingerprint_doc)

    confirmation_items = _build_confirmation_items(
        specialty_key=specialty_key,
        specialty_display_name=(
            specialty_spec.display_name if specialty_spec is not None else specialty_key
        ),
        project_key=project_key,
        project_id=project_id,
        suite_id=suite_id,
        suite_name=suite_name,
        network_pool=network_pool,
        firmware_meta=firmware_meta,
        vbus_slot=vbus_slot,
        timeout_seconds=int(timeout_seconds),
        steps=canonical_steps,
        resolved_devices=resolved_devices,
        fatal_blockers=fatal_blockers,
        queueable_blockers=queueable_blockers,
        warnings=warnings,
    )

    return TriggerV2PreviewOut(
        v2_enabled=True,
        mode=mode,
        workflow_version=2,
        generated_at=generated_at,
        specialty_key=specialty_key,
        specialty_display_name=(
            specialty_spec.display_name if specialty_spec is not None else specialty_key
        ),
        project_id=project_id,
        project_key=project_key,
        project_log_profile_version=project_log_profile_version,
        plan_id=plan_id,
        network_pool_id=(
            int(payload.network_pool_id)
            if payload.network_pool_id is not None
            else None
        ),
        network_pool_name=(
            _sanitize_public_text(network_pool.name)
            if network_pool is not None
            else None
        ),
        suite_id=suite_id,
        suite_name=suite_name,
        firmware_object_key=(
            firmware_meta.get("object_key") if firmware_meta else None
        ),
        firmware_manifest_sha256=(
            firmware_meta.get("manifest_sha256") if firmware_meta else None
        ),
        vbus_slot=vbus_slot,
        timeout_seconds=int(timeout_seconds),
        v2_steps=[TriggerV2StepOut.model_validate(step) for step in canonical_steps],
        plan_snapshot=plan_snapshot,
        run_context=run_context,
        resolved_devices=resolved_devices,
        excluded_devices=excluded_devices,
        host_readiness=host_readiness,
        fatal_blockers=fatal_blockers,
        queueable_blockers=queueable_blockers,
        warnings=warnings,
        confirmation_items=confirmation_items,
        confirmation_fingerprint=fingerprint,
        monitor_url_template=_MONITOR_URL_TEMPLATE,
        delivery_url_template=_DELIVERY_URL_TEMPLATE,
    )


# ── dispatch：原子入队派发（#4687 / #4683 v1.3 H1/H3/H4）────────────────────


def _confirmation_drift_error() -> TriggerV2Error:
    """409 确认漂移（严禁在 detail/响应中回吐新指纹）。"""
    return TriggerV2Error(
        409,
        "V2_TRIGGER_CONFIRMATION_DRIFT",
        (
            "confirmation_fingerprint no longer matches current preview state; "
            "re-run preview and confirm again"
        ),
        {"requires_preview": True},
    )


def _idempotency_lock_keys(user_id: int, idempotency_key: str) -> tuple[int, int]:
    """将 ``(user.id, idempotency_key)`` 哈希为两个有符号 int4 供 PG advisory lock 使用。"""
    digest = hashlib.sha256(
        f"stp-v2-trigger-idempotency:{int(user_id)}:{idempotency_key}".encode("utf-8")
    ).digest()
    return (
        int.from_bytes(digest[:4], "big", signed=True),
        int.from_bytes(digest[4:8], "big", signed=True),
    )


async def _acquire_idempotency_advisory_lock(
    db: AsyncSession,
    *,
    user_id: int,
    idempotency_key: str,
) -> None:
    key1, key2 = _idempotency_lock_keys(user_id, idempotency_key)
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key1, :key2)"),
        {"key1": key1, "key2": key2},
    )


def _stored_v2_trigger_fingerprint(plan_run: PlanRun) -> Optional[str]:
    run_ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}
    trigger = (
        run_ctx.get("v2_trigger")
        if isinstance(run_ctx.get("v2_trigger"), dict)
        else {}
    )
    raw = trigger.get("confirmation_fingerprint")  # type: ignore[union-attr]
    return str(raw) if raw else None


async def _find_recent_idempotent_run_async(
    db: AsyncSession,
    *,
    user_id: int,
    username: str,
    idempotency_key: str,
    now: datetime,
) -> Optional[PlanRun]:
    """按用户作用域 + 24h 有界窗查找既有幂等派发记录。

    ``PlanRun`` 无 ``created_at`` 列，以 ``enqueued_at``（缺省回落 ``started_at``）作为
    派发创建时刻；谓词同时绑定 ``triggered_by`` 与 ``v2_trigger.triggered_by_user_id``，
    杜绝跨用户碰撞或越权回放。
    """
    cutoff = now - timedelta(hours=_IDEMPOTENCY_WINDOW_HOURS)
    stmt = (
        select(PlanRun)
        .where(
            PlanRun.triggered_by == username,
            PlanRun.run_context["v2_trigger"]["triggered_by_user_id"].astext
            == str(int(user_id)),
            PlanRun.run_context["v2_trigger"]["idempotency_key"].astext
            == idempotency_key,
            func.coalesce(PlanRun.enqueued_at, PlanRun.started_at) >= cutoff,
        )
        .order_by(PlanRun.id.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def _dispatch_out_from_run(plan_run: PlanRun) -> TriggerDispatchOut:
    run_ctx = plan_run.run_context if isinstance(plan_run.run_context, dict) else {}
    v2_trigger = (
        run_ctx.get("v2_trigger")
        if isinstance(run_ctx.get("v2_trigger"), dict)
        else {}
    )
    snapshot = (
        plan_run.plan_snapshot if isinstance(plan_run.plan_snapshot, dict) else {}
    )
    plan_meta = snapshot.get("plan") if isinstance(snapshot.get("plan"), dict) else {}
    specialty_raw = plan_meta.get("specialty_key") or snapshot.get("specialty_key")
    plan_run_id = int(plan_run.id)
    root_id = int(plan_run.root_plan_run_id or plan_run.id)
    fingerprint = v2_trigger.get("confirmation_fingerprint")
    idem_key = v2_trigger.get("idempotency_key")
    return TriggerDispatchOut(
        v2_enabled=True,
        workflow_version=2,
        specialty_key=str(specialty_raw) if specialty_raw else None,
        plan_id=int(plan_run.plan_id) if plan_run.plan_id is not None else None,
        plan_run_id=plan_run_id,
        root_plan_run_id=root_id,
        status=str(plan_run.status),
        idempotent_replay=True,
        confirmation_fingerprint=str(fingerprint) if fingerprint else None,
        idempotency_key=str(idem_key) if idem_key else None,
        enqueued_at=_iso(plan_run.enqueued_at),
        monitor_url=_MONITOR_URL_TEMPLATE.format(plan_run_id=plan_run_id),
        delivery_url=_DELIVERY_URL_TEMPLATE.format(plan_run_id=plan_run_id),
    )


async def _preload_kv_for_target_payload(
    db: AsyncSession,
    payload: TriggerV2PreviewIn,
) -> tuple[dict[str, Any], bool]:
    """行锁前预读目标主机能力 KV，避免在持锁事务内执行 NATS 网络 I/O。"""
    ids = sorted(
        {
            int(x)
            for x in payload.device_ids
            if isinstance(x, int) and not isinstance(x, bool) and int(x) > 0
        }
    )
    serials = sorted({str(x).strip() for x in payload.serials if str(x).strip()})
    clauses = []
    if ids:
        clauses.append(Device.id.in_(ids))
    if serials:
        clauses.append(Device.serial.in_(serials))
    if not clauses:
        return {}, False
    rows = (
        await db.execute(
            select(Device.host_id).where(or_(*clauses), Device.host_id.is_not(None))
        )
    ).scalars().all()
    host_ids = sorted({str(h) for h in rows if h})
    return await _load_kv_host_capabilities(host_ids)


async def _find_v2_anchor_plan_async(
    db: AsyncSession,
    *,
    specialty_id: int,
    for_update: bool = False,
) -> Optional[Plan]:
    stmt = (
        select(Plan)
        .where(
            Plan.created_by == V2_TRIGGER_ANCHOR_CREATED_BY,
            Plan.specialty_id == int(specialty_id),
        )
        .order_by(Plan.id.asc())
        .limit(1)
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _resolve_dispatch_plan_row_async(
    db: AsyncSession,
    *,
    preview_payload: TriggerV2PreviewIn,
    preflight: TriggerV2PreviewOut,
) -> Plan:
    """按锁序 ``Specialty(仅首次建锚点) → Plan`` 解析/锁定目标 Plan。"""
    if preview_payload.mode == "plan_id":
        plan_id = int(preflight.plan_id or preview_payload.plan_id or 0)
        if plan_id <= 0:
            raise TriggerV2Error(
                422, "PLAN_ID_REQUIRED", "plan_id is required when mode='plan_id'"
            )
        plan_row = (
            await db.execute(
                select(Plan)
                .where(Plan.id == plan_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if plan_row is None:
            raise TriggerV2Error(
                404, "PLAN_NOT_FOUND", f"plan {plan_id} was not found"
            )
        if is_v2_trigger_anchor_plan(plan_row):
            raise TriggerV2Error(
                422,
                "SYSTEM_V2_ANCHOR_PLAN_FORBIDDEN",
                "system v2 trigger anchor plan cannot be used as a trigger source",
            )
        return plan_row

    specialty_key = str(preflight.specialty_key or "").strip().lower()
    specialty_row = (
        await db.execute(
            select(Specialty)
            .where(Specialty.key == specialty_key)
            .limit(1)
        )
    ).scalar_one_or_none()
    if specialty_row is None:
        raise TriggerV2Error(
            422,
            "SPECIALTY_NOT_FOUND",
            f"specialty {specialty_key!r} is not configured",
        )
    specialty_id = int(specialty_row.id)
    anchor_id = (
        await db.execute(
            select(Plan.id)
            .where(
                Plan.created_by == V2_TRIGGER_ANCHOR_CREATED_BY,
                Plan.specialty_id == specialty_id,
            )
            .order_by(Plan.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if anchor_id is not None:
        anchor_row = (
            await db.execute(
                select(Plan)
                .where(Plan.id == int(anchor_id))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if anchor_row is not None:
            return anchor_row

    # H3：首次建锚点前锁 Specialty FOR UPDATE，二次复查后创建 0 步骤系统锚点 Plan。
    locked_specialty = (
        await db.execute(
            select(Specialty)
            .where(Specialty.id == specialty_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_specialty is None:
        raise TriggerV2Error(
            422,
            "SPECIALTY_NOT_FOUND",
            f"specialty {specialty_key!r} is not configured",
        )
    anchor_row = await _find_v2_anchor_plan_async(
        db, specialty_id=specialty_id, for_update=True
    )
    if anchor_row is not None:
        return anchor_row
    anchor_row = Plan(
        name=f"V2 Trigger Anchor ({specialty_key})",
        description=(
            "system anchor plan for V2 trigger PlanRuns (zero steps; "
            "not user editable and not executable via V1 API)"
        ),
        specialty_id=specialty_id,
        created_by=V2_TRIGGER_ANCHOR_CREATED_BY,
    )
    db.add(anchor_row)
    await db.flush()
    return anchor_row


async def _lock_dispatch_project_row_async(
    db: AsyncSession,
    project_id: Optional[int],
) -> Optional[TestProject]:
    if project_id is None:
        return None
    project_row = (
        await db.execute(
            select(TestProject)
            .where(TestProject.id == int(project_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if project_row is None or str(project_row.status or "") != "ACTIVE":
        raise TriggerV2Error(
            422,
            "PROJECT_UNAVAILABLE",
            f"project {project_id} is not an active project",
        )
    return project_row


async def _lock_dispatch_hosts_and_devices_async(
    db: AsyncSession,
    preflight: TriggerV2PreviewOut,
) -> tuple[list[str], list[int], dict[int, Device]]:
    """按锁序 ``Host (ORDER BY id) → Device (ORDER BY id)`` 锁定目标主机与设备。"""
    host_ids = sorted(
        {str(dev.host_id) for dev in preflight.resolved_devices if dev.host_id}
    )
    target_ids = sorted({int(dev.device_id) for dev in preflight.resolved_devices})
    if host_ids:
        host_rows = (
            await db.execute(
                select(Host)
                .where(Host.id.in_(host_ids))
                .order_by(Host.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        locked_host_ids = {str(row.id) for row in host_rows}
        if locked_host_ids != set(host_ids):
            raise _confirmation_drift_error()
    devices: list[Device] = []
    if target_ids:
        devices = list(
            (
                await db.execute(
                    select(Device)
                    .where(Device.id.in_(target_ids))
                    .order_by(Device.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
        )
    devices_by_id = {int(row.id): row for row in devices}
    if len(devices_by_id) != len(target_ids):
        raise _confirmation_drift_error()
    allowed_host_ids = set(host_ids)
    if any(str(dev.host_id or "") not in allowed_host_ids for dev in devices):
        raise _confirmation_drift_error()
    return host_ids, target_ids, devices_by_id


async def _assert_devices_dispatchable_under_lock(
    db: AsyncSession,
    *,
    target_ids: list[int],
    devices_by_id: dict[int, Device],
) -> None:
    """Device FOR UPDATE 持锁状态下复查零活跃占用（防并发双单 TOCTOU）。"""
    if not target_ids:
        raise _confirmation_drift_error()
    queued_hit = (
        await db.execute(
            select(PlanRunTargetDevice.plan_run_id)
            .join(PlanRun, PlanRun.id == PlanRunTargetDevice.plan_run_id)
            .where(
                PlanRunTargetDevice.device_id.in_(target_ids),
                PlanRun.status.in_(
                    (
                        PlanRunStatus.QUEUED.value,
                        PlanRunStatus.PRECHECK.value,
                    )
                ),
            )
            .limit(1)
        )
    ).first()
    if queued_hit is not None:
        raise _confirmation_drift_error()
    lease_hit = (
        await db.execute(
            select(DeviceLease.id)
            .where(
                DeviceLease.device_id.in_(target_ids),
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
            .limit(1)
        )
    ).first()
    if lease_hit is not None:
        raise _confirmation_drift_error()
    job_hit = (
        await db.execute(
            select(JobInstance.id)
            .where(
                JobInstance.device_id.in_(target_ids),
                JobInstance.status.in_(_ACTIVE_JOB_STATUSES),
            )
            .limit(1)
        )
    ).first()
    if job_hit is not None:
        raise _confirmation_drift_error()
    debt_hit = (
        await db.execute(
            select(DeviceReturnDebt.id)
            .where(
                DeviceReturnDebt.device_id.in_(target_ids),
                DeviceReturnDebt.state == "open",
            )
            .limit(1)
        )
    ).first()
    if debt_hit is not None:
        raise _confirmation_drift_error()
    if any(
        str((devices_by_id.get(tid)).status or "") == "MAINTENANCE"
        for tid in target_ids
        if devices_by_id.get(tid) is not None
    ):
        raise _confirmation_drift_error()


async def dispatch_trigger_v2_async(
    db: AsyncSession,
    payload: TriggerDispatchIn,
    *,
    user: User,
    request: Optional[Any] = None,
) -> TriggerDispatchOut:
    """``POST /api/v2/triggers/dispatch``：原子入队派发、确认指纹复算与按用户幂等。

    锁序（全仓共偏序）：
    ``Specialty(仅首次建系统锚点 Plan 时 FOR UPDATE) → Plan → TestProject →
    Host (ORDER BY id) → Device (ORDER BY id)``。
    确认指纹漂移或幂等冲突的 409 detail 绝不回吐新指纹或他人 ``plan_run_id``。
    """
    if not is_trigger_v2_enabled():
        raise TriggerV2Error(
            503,
            "V2_TRIGGER_DISABLED",
            "V2 trigger API is disabled (set STP_V2_ADMISSION_ENABLED=1 and STP_V2_NATS_ENABLED=1)",
        )
    if payload.skip_disarm is not None:
        raise TriggerV2Error(
            422,
            "SKIP_DISARM_FORBIDDEN",
            "skip_disarm is not accepted for V2 triggers; Stage 5A disarm is mandatory",
        )
    requested_fp = str(payload.confirmation_fingerprint or "").strip()
    if not _FINGERPRINT_RE.fullmatch(requested_fp):
        raise TriggerV2Error(
            422,
            "INVALID_CONFIRMATION_FINGERPRINT",
            "confirmation_fingerprint must match stp-v2-trigger-v1:<64-hex>",
        )
    idem_key = (
        payload.idempotency_key.strip()
        if isinstance(payload.idempotency_key, str)
        and payload.idempotency_key.strip()
        else None
    )
    preview_payload = TriggerV2PreviewIn.model_validate(
        payload.model_dump(
            exclude={"confirmation_fingerprint", "idempotency_key"}
        )
    )
    user_id = int(user.id)
    username = str(user.username)
    now = _utcnow()

    try:
        if idem_key:
            await _acquire_idempotency_advisory_lock(
                db, user_id=user_id, idempotency_key=idem_key
            )
            existing = await _find_recent_idempotent_run_async(
                db,
                user_id=user_id,
                username=username,
                idempotency_key=idem_key,
                now=now,
            )
            if existing is not None:
                if _stored_v2_trigger_fingerprint(existing) == requested_fp:
                    out = _dispatch_out_from_run(existing)
                    await db.commit()
                    return out
                await db.rollback()
                raise TriggerV2Error(
                    409,
                    "V2_TRIGGER_IDEMPOTENCY_CONFLICT",
                    (
                        "idempotency_key was already used with a different "
                        "confirmation_fingerprint; use a new key after re-preview"
                    ),
                )

        kv_preload = await _preload_kv_for_target_payload(db, preview_payload)
        preflight = await build_trigger_preview_async(
            db, preview_payload, kv_preload=kv_preload
        )
        if (
            preflight.fatal_blockers
            or not preflight.confirmation_fingerprint
            or preflight.confirmation_fingerprint != requested_fp
        ):
            await db.rollback()
            raise _confirmation_drift_error()

        plan_row = await _resolve_dispatch_plan_row_async(
            db, preview_payload=preview_payload, preflight=preflight
        )
        plan_id_value = int(plan_row.id)
        project_id = preflight.project_id
        await _lock_dispatch_project_row_async(db, project_id)
        host_ids, target_ids, devices_by_id = (
            await _lock_dispatch_hosts_and_devices_async(db, preflight)
        )
        await _assert_devices_dispatchable_under_lock(
            db, target_ids=target_ids, devices_by_id=devices_by_id
        )

        # 锁内重算：清空 identity map 后重新读取全部指纹输入（ResourcePool/Script/
        # TestSuite/Project/Device 等），确保与 preview 100% 同源且不读 preflight 缓存。
        db.expire_all()
        locked_preview = await build_trigger_preview_async(
            db, preview_payload, kv_preload=kv_preload
        )
        if (
            locked_preview.fatal_blockers
            or not locked_preview.confirmation_fingerprint
            or locked_preview.confirmation_fingerprint != requested_fp
        ):
            raise _confirmation_drift_error()
        locked_target_ids = sorted(
            {int(dev.device_id) for dev in locked_preview.resolved_devices}
        )
        if locked_target_ids != target_ids:
            raise _confirmation_drift_error()
        locked_devices = list(
            (
                await db.execute(
                    select(Device)
                    .where(Device.id.in_(target_ids))
                    .order_by(Device.id.asc())
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalars().all()
        )
        devices_by_id = {int(dev.id): dev for dev in locked_devices}
        target_set = set(target_ids)
        if set(devices_by_id) != target_set:
            raise _confirmation_drift_error()
        if sorted({str(dev.host_id or "") for dev in locked_devices}) != host_ids:
            raise _confirmation_drift_error()
        await _assert_devices_dispatchable_under_lock(
            db, target_ids=target_ids, devices_by_id=devices_by_id
        )
        builds = {
            str(dev.build_display_id)
            for dev in locked_devices
            if dev.build_display_id
        }
        build_version = next(iter(builds)) if len(builds) == 1 else None

        plan_snapshot = deepcopy(locked_preview.plan_snapshot)
        run_context = deepcopy(locked_preview.run_context)
        now_iso = _iso(now)
        run_context["execution_engine"] = "v2"
        run_context["dispatch_state"] = {
            "enqueue_key": None,
            "requeue_attempts": 0,
            "status": "queued",
            "enqueued_at": now_iso,
            "started_at": None,
            "completed_at": None,
            "last_error": None,
        }
        run_context["v2_trigger"] = {
            "confirmation_fingerprint": requested_fp,
            "idempotency_key": idem_key,
            "triggered_by_user_id": user_id,
        }
        run_context["dispatch_device_ids"] = list(target_ids)

        plan_run = PlanRun(
            plan_id=plan_id_value,
            project_id=(
                int(project_id) if project_id is not None else None
            ),
            build_version=build_version,
            status=PlanRunStatus.QUEUED.value,
            plan_snapshot=plan_snapshot,
            run_type="MANUAL",
            run_context=run_context,
            triggered_by=username,
            parent_plan_run_id=None,
            root_plan_run_id=None,
            chain_index=0,
            started_at=now,
            enqueued_at=now,
            precheck_started_at=None,
            admission_attempt_id=None,
            queue_reason=(
                "DEVICE_BUSY" if locked_preview.queueable_blockers else None
            ),
        )
        db.add(plan_run)
        await db.flush()
        plan_run_id = int(plan_run.id)
        plan_run.root_plan_run_id = plan_run_id

        host_counts: dict[str, int] = {hid: 0 for hid in host_ids}
        for dev in locked_devices:
            hid = str(dev.host_id)
            host_counts[hid] = host_counts.get(hid, 0) + 1
        host_rows: dict[str, PlanRunHost] = {}
        for hid in sorted(host_counts):
            row = PlanRunHost(
                plan_run_id=plan_run_id,
                host_id=hid,
                device_count=int(host_counts[hid]),
            )
            db.add(row)
            host_rows[hid] = row
        await db.flush()
        for index, did in enumerate(target_ids):
            dev = devices_by_id[did]
            db.add(
                PlanRunTargetDevice(
                    plan_run_id=plan_run_id,
                    plan_run_host_id=int(host_rows[str(dev.host_id)].id),
                    device_id=did,
                    host_id_snapshot=str(dev.host_id),
                    sort_order=index,
                )
            )

        await record_audit_async(
            db,
            action="v2_trigger_plan_run_dispatched",
            resource_type="plan_run",
            resource_id=plan_run_id,
            details={
                "plan_run_id": plan_run_id,
                "root_plan_run_id": plan_run_id,
                "plan_id": plan_id_value,
                "mode": preview_payload.mode,
                "specialty_key": locked_preview.specialty_key,
                "project_id": project_id,
                "network_pool_id": locked_preview.network_pool_id,
                "target_device_ids": list(target_ids),
                "step_count": len(locked_preview.v2_steps),
                "workflow_version": 2,
                "confirmation_fingerprint": requested_fp,
                "idempotency_key_present": bool(idem_key),
                "execution_engine": "v2",
            },
            user_id=user_id,
            username=username,
            request=request,
        )
        out = TriggerDispatchOut(
            v2_enabled=True,
            workflow_version=2,
            specialty_key=locked_preview.specialty_key,
            plan_id=plan_id_value,
            plan_run_id=plan_run_id,
            root_plan_run_id=plan_run_id,
            status=PlanRunStatus.QUEUED.value,
            idempotent_replay=False,
            confirmation_fingerprint=requested_fp,
            idempotency_key=idem_key,
            enqueued_at=now_iso,
            monitor_url=_MONITOR_URL_TEMPLATE.format(plan_run_id=plan_run_id),
            delivery_url=_DELIVERY_URL_TEMPLATE.format(plan_run_id=plan_run_id),
        )
        await db.commit()
        return out
    except TriggerV2Error:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise
