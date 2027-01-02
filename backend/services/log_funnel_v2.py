"""V2 控制面实时日志漏斗消费器、PG 原生去重与代表证据顺位切换（ADR-0076 D2/D3）。

架构与合规边界：
1. 位于 ``backend.services`` 层（遵循 ``.importlinter`` C1/C2，绝不导入 fastapi/starlette）；
2. 纯异步数据库访问（仅经 ``AsyncSessionLocal`` / ``AsyncSession``，零同步 ``SessionLocal``，
   遵循 ADR-0074 D2 与 ``check_sync_db_ratchet.py``）；
3. 消费 NATS JetStream ``STP_EVENTS`` 持久化拉取流，处理六类 V2 权威事件：
   - ``LaunchReceipt``（Stage 3 点火回执）；
   - ``CollectorHealthReport``（Stage 4B 显性采集健康与代次围栏，杜绝静默致盲 ``#3786``）；
   - ``JobResumeRequest``（``UNKNOWN → RUNNING`` 围栏恢复握手：原子升代次 + 续租 + 回发
     ``JobResumeResponse``，ADR-0074 D5.2 / ``07-execution-protocol`` §1）；
   - ``LogOccurrenceSummary``（Stage 4B/5B 实时异常摘要：幂等落入 ``issue_signature`` /
     ``issue_occurrence`` / ``v2_log_occurrence``，缺失版本标 ``build_version_missing=True``
     不伪造 ``"unknown"`` ``#4417``，并按问题组选定 1 份代表签发预签名 PUT 授权）；
   - ``RepresentativeUploadReceipt``（先在无锁态经对象存储 ``stat_object`` + 大小/SHA-256 核验
     真实落盘，校验通过标 ``VERIFIED``；失败或缺失立即标 ``FAILED`` 并顺位切换至下一候选发生）；
   - ``JobCompletionReport``（唯一终态边界：摘要幂等/冲突检测、代次/租约围栏、ADR-0061 逐专项
     解除欠账清算、``on_job_terminal`` 异步聚合唤醒，以及带单次唯一 ``Nats-Msg-Id`` 的
     ``JobCompletionAck`` 防止 JetStream 2 分钟去重窗误吞重发 ACK）。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, is_dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any, Callable, Optional
import uuid

from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy
from nats.js.errors import NotFoundError
from sqlalchemy import case, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.agent.contracts.device_return import (
    DEBT_STATE_OPEN,
    DISARM_RESULT_CONFIRMED,
    DISARM_RESULT_EXECUTED_UNVERIFIED,
    DISARM_RESULT_FAILED,
    DISARM_RESULT_INCOMPLETE,
    DISARM_RESULT_NOT_EXECUTED,
    DISARM_RESULT_READBACK_FAILED,
)
from backend.core.database import AsyncSessionLocal
from backend.core.nats_bus import (
    STREAM_EVENTS,
    NatsBus,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.object_store import (
    InvalidDigestError,
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    get_object_store,
    is_object_store_ready,
    validate_object_key,
    validate_sha256,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    LogFunnelV2Settings,
    get_log_funnel_v2_settings,
)
from backend.models.device_lease import DeviceLease
from backend.models.host import Device
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan_run import PlanRun
from backend.realtime.event_hub import ROOM_GLOBAL, get_event_hub, is_ws_v2_enabled
from backend.services.device_return import handle_job_lease_release
from backend.services.issue_fact_store import (
    FIRST_SEEN_LOCAL,
    ImmutableIssueFactError,
    record_issue_occurrence_async,
    record_issue_signature_async,
)
from backend.services.job_terminalization import on_job_terminal
from backend.services.state_machine import InvalidTransitionError, JobStateMachine
from backend.services.telemetry_kv import _derive_device_business_status, encode_kv_segment
from backend.services.v2_lease_renewer import DEFAULT_LEASE_TTL_SECONDS

logger = logging.getLogger(__name__)


async def _reset_device_status_if_no_active_lease(
    session: AsyncSession,
    device: Device | None,
) -> None:
    """非欠账释租后，在没有残留 ACTIVE 租约时按心跳三态复位 BUSY 设备。

    仅改 ``BUSY``：``MAINTENANCE`` 欠账或其它既有状态不得被覆盖。
    """
    if device is None or device.status != "BUSY":
        return
    residual_active = (
        await session.execute(
            select(DeviceLease.id)
            .where(
                DeviceLease.device_id == device.id,
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
            .limit(1)
        )
    ).first()
    if residual_active is not None:
        return
    device.status = _derive_device_business_status(
        adb_state=device.adb_state or "",
        adb_connected=bool(device.adb_connected),
        has_active_lease=False,
    )


# ── 代表证据上传状态机常量 ────────────────────────────────────────────────────

UPLOAD_STATE_NONE = "NONE"
UPLOAD_STATE_GRANTED = "GRANTED"
UPLOAD_STATE_VERIFIED = "VERIFIED"
UPLOAD_STATE_FAILED = "FAILED"

# 到期回收代表授权时在 TTL 之外追加的 grace 缓冲（秒），避免与刚完成的
# complete-upload 在边界时刻竞态误回收在途 GRANTED；仅函数参数 + 常量默认表达，
# 零新增 STP_* 环境变量。
DEFAULT_GRANT_RECLAIM_GRACE_SECONDS = 30

# ── NATS JetStream 过滤主题（仅订阅漏斗相关事件，避开 presence/progress 噪声）──

FUNNEL_FILTER_SUBJECTS: tuple[str, ...] = (
    "stp.events.job.*.launch",
    "stp.events.job.*.collector_health",
    "stp.events.job.*.log_occurrence",
    "stp.events.job.*.complete",
    "stp.events.job.*.resume_request",
    "stp.events.host.upload_receipt.*",
)

_TERMINAL_JOB_STATUSES = frozenset(
    {
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.ABORTED.value,
    }
)

_PROTO_PLATFORM_MAP: dict[int, str] = {
    agent_v2_pb2.DEVICE_PLATFORM_MTK: "MTK",
    agent_v2_pb2.DEVICE_PLATFORM_UNISOC: "UNISOC",
    agent_v2_pb2.DEVICE_PLATFORM_OTHER: "OTHER",
}

_PROTO_HEALTH_MAP: dict[int, str] = {
    agent_v2_pb2.COLLECTOR_HEALTH_UNSPECIFIED: "UNSPECIFIED",
    agent_v2_pb2.COLLECTOR_HEALTH_OK: "OK",
    agent_v2_pb2.COLLECTOR_HEALTH_PERMISSION_DENIED: "PERMISSION_DENIED",
    agent_v2_pb2.COLLECTOR_HEALTH_STORAGE_FULL: "STORAGE_FULL",
    agent_v2_pb2.COLLECTOR_HEALTH_TOOL_MISSING: "TOOL_MISSING",
    agent_v2_pb2.COLLECTOR_HEALTH_ERROR: "ERROR",
}

_PROTO_RISK_MAP: dict[int, str] = {
    agent_v2_pb2.RISK_LEVEL_S: "S",
    agent_v2_pb2.RISK_LEVEL_A: "A",
    agent_v2_pb2.RISK_LEVEL_B: "B",
    agent_v2_pb2.RISK_LEVEL_UNKNOWN: "UNKNOWN",
    agent_v2_pb2.RISK_LEVEL_UNSPECIFIED: "UNKNOWN",
}

_PROTO_TERMINAL_MAP: dict[int, JobStatus] = {
    agent_v2_pb2.JOB_TERMINAL_COMPLETED: JobStatus.COMPLETED,
    agent_v2_pb2.JOB_TERMINAL_FAILED: JobStatus.FAILED,
    agent_v2_pb2.JOB_TERMINAL_ABORTED: JobStatus.ABORTED,
}

_PROTO_DISARM_MAP: dict[int, str] = {
    agent_v2_pb2.DISARM_RESULT_CONFIRMED: DISARM_RESULT_CONFIRMED,
    agent_v2_pb2.DISARM_RESULT_EXECUTED_UNVERIFIED: DISARM_RESULT_EXECUTED_UNVERIFIED,
    agent_v2_pb2.DISARM_RESULT_FAILED: DISARM_RESULT_FAILED,
    agent_v2_pb2.DISARM_RESULT_READBACK_FAILED: DISARM_RESULT_READBACK_FAILED,
    agent_v2_pb2.DISARM_RESULT_NOT_EXECUTED: DISARM_RESULT_NOT_EXECUTED,
    agent_v2_pb2.DISARM_RESULT_INCOMPLETE: DISARM_RESULT_INCOMPLETE,
}

_SAFE_OBJ_SEG_RE = re.compile(r"[^A-Za-z0-9._:@+=-]+")


# ── 结果数据对象 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LaunchIngestResult:
    accepted: bool
    job_id: int
    reason: str = ""


@dataclass(frozen=True)
class CollectorHealthIngestResult:
    accepted: bool
    job_id: int
    status: str = ""
    alert_emitted: bool = False
    reason: str = ""


@dataclass(frozen=True)
class OccurrenceIngestResult:
    accepted: bool
    occurrence_key: str
    deduplicated: bool = False
    issue_signature_id: Optional[int] = None
    issue_occurrence_id: Optional[int] = None
    grant_issued: bool = False
    grant_id: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class UploadReceiptResult:
    handled: bool
    grant_id: str
    verified: bool = False
    idempotent: bool = False
    failover_triggered: bool = False
    failover_grant_id: Optional[str] = None
    exhausted: bool = False
    reason: str = ""


@dataclass(frozen=True)
class JobCompletionResult:
    ack_status: int
    completion_id: str
    job_id: int
    lease_disposition: str
    opened_debt_families: tuple[str, ...] = ()
    detail: str = ""


@dataclass(frozen=True)
class JobResumeResult:
    granted: bool
    request_id: str
    job_id: int
    granted_execution_epoch: int
    lease_fencing_token: int
    reject_reason: str = ""
    idempotent_replay: bool = False


@dataclass(frozen=True)
class _PendingGrantDispatch:
    occurrence_row_id: int
    grant_id: str
    occurrence_key: str
    issue_signature: str
    host_id: str
    device_serial: str
    bucket: str
    object_key: str
    execution_epoch: int
    lease_fencing_token: int


class PoisonPayloadError(ValueError):
    """不可恢复的毒丸消息（消费者应立即 ``term()`` 避免无限重投）。"""


# ── 纯函数工具 ───────────────────────────────────────────────────────────────


def is_log_funnel_v2_enabled() -> bool:
    return bool(get_log_funnel_v2_settings().stp_v2_log_funnel_enabled)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _unix_ms_to_dt(ms: int, fallback: Optional[datetime] = None) -> datetime:
    if ms and ms > 0:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return fallback or _utcnow()


def normalize_platform(proto_val: int) -> str:
    return _PROTO_PLATFORM_MAP.get(int(proto_val), "UNKNOWN")


def normalize_collector_health(proto_val: int) -> str:
    return _PROTO_HEALTH_MAP.get(int(proto_val), "ERROR")


def normalize_risk_level(proto_val: int) -> str:
    return _PROTO_RISK_MAP.get(int(proto_val), "UNKNOWN")


def normalize_build_version(raw: str) -> tuple[str, bool]:
    """规范化 ``build_version``：缺失或 ``unknown`` 显性标记缺口，绝不伪造 ``"unknown"``（#4417）。"""
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() == "unknown":
        return "", True
    return cleaned[:256], False


def parse_issue_signature_parts(issue_signature: str) -> tuple[str, str]:
    """解析 Go 端 ``platform|subtype|process[|detail]`` 签名，提取 ``(event_subtype, process_name)``。"""
    parts = [p.strip() for p in (issue_signature or "").split("|")]
    subtype = parts[1] if len(parts) >= 2 and parts[1] else "UNKNOWN"
    process = parts[2] if len(parts) >= 3 and parts[2] else "PROCESS_UNKNOWN"
    return subtype[:64], process[:256]


def build_representative_object_key(
    root_plan_run_id: int,
    platform: str,
    occurrence_key: str,
    grant_id: str,
) -> str:
    """构造同时满足 Python/Go 双端对象键白名单与 ``ObjectRole.EVIDENCE`` ``runs/`` 前缀的键。"""
    plat_seg = _SAFE_OBJ_SEG_RE.sub("_", (platform or "unknown").lower()).strip("_") or "unknown"
    occ_seg = _SAFE_OBJ_SEG_RE.sub("", (occurrence_key or "").lower())[:64] or "occ"
    grant_tail = _SAFE_OBJ_SEG_RE.sub("", grant_id)[-12:] or uuid.uuid4().hex[:8]
    raw_key = f"runs/{int(root_plan_run_id)}/evidence/{plat_seg}/{occ_seg}_{grant_tail}.tar.zst"
    return validate_object_key(raw_key)


def host_command_subject(host_id: str, action: str) -> str:
    """与 Go 侧 ``natsclient.HostCommandSubject`` 逐字节一致。"""
    return f"stp.commands.host.{encode_kv_segment(host_id)}.{encode_kv_segment(action)}"


def normalize_representative_grant_host_id(host_id: Optional[str]) -> str:
    """归一化代表授权目标 host_id；空/全空白必须在发布前 fail-closed 拒绝。"""
    normalized = str(host_id or "").strip()
    if not normalized:
        raise ValueError("representative upload grant requires non-empty host_id")
    return normalized


def representative_grant_reclaim_cutoff(
    now: datetime,
    *,
    grant_ttl_seconds: int,
    grace_seconds: int = DEFAULT_GRANT_RECLAIM_GRACE_SECONDS,
) -> datetime:
    """计算 ``GRANTED`` 代表授权的到期回收 cutoff：``now - (ttl + grace)``。"""
    ttl = int(grant_ttl_seconds)
    grace = int(grace_seconds)
    if ttl <= 0:
        raise ValueError("grant_ttl_seconds must be > 0")
    if grace < 0:
        raise ValueError("grace_seconds must be >= 0")
    return now - timedelta(seconds=ttl + grace)


def _resolve_optional_nats(bus: Optional[NatsBus]) -> Optional[NatsBus]:
    if bus is not None:
        return bus
    if is_nats_enabled() and is_nats_ready():
        return get_nats_bus()
    return None


def _resolve_optional_store(store: Optional[ObjectStoreClient]) -> Optional[ObjectStoreClient]:
    if store is not None:
        return store
    if is_object_store_ready():
        return get_object_store()
    return None


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_stale_epoch_or_lease(
    state: V2JobStreamState,
    execution_epoch: int,
    lease_fencing_token: int,
) -> Optional[str]:
    if execution_epoch <= 0:
        return "invalid_epoch"
    if state.execution_epoch > 0 and execution_epoch < state.execution_epoch:
        return "stale_epoch"
    if (
        state.execution_epoch == execution_epoch
        and state.lease_fencing_token > 0
        and lease_fencing_token < state.lease_fencing_token
    ):
        return "stale_lease"
    return None


def _upload_receipt_fence_error(
    receipt: agent_v2_pb2.RepresentativeUploadReceipt,
    *,
    expected_epoch: int,
    expected_lease: int,
) -> Optional[str]:
    """校验代表回执的 ``(execution_epoch, lease_fencing_token)`` 与授权发生代次一致（ADR-0074 D5.1）。"""
    rec_epoch = int(receipt.execution_epoch or 0)
    rec_lease = int(receipt.lease_fencing_token or 0)
    if expected_epoch > 0 and rec_epoch != expected_epoch:
        return "stale_epoch_or_lease"
    if expected_lease > 0 and rec_lease != expected_lease:
        return "stale_epoch_or_lease"
    return None


def _disarm_results_proto_to_dict(
    disarm_results: Any,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for item in disarm_results or ():
        family = (item.obligation_family or "").strip()
        if not family:
            continue
        out[family] = {
            "result": _PROTO_DISARM_MAP.get(int(item.result), DISARM_RESULT_INCOMPLETE),
            "probe_evidence": str(item.probe_evidence or ""),
            "disarm_action_name": str(item.disarm_action_name or ""),
            "disarm_action_version": str(item.disarm_action_version or ""),
            "skipped_by_operator": bool(item.skipped_by_operator),
            "verified_at_unix_ms": int(item.verified_at_unix_ms or 0),
        }
    return out


def _compute_completion_digest(
    report: agent_v2_pb2.JobCompletionReport,
    disarm_dict: dict[str, dict[str, Any]],
) -> str:
    body = {
        "job_id": int(report.job_id),
        "completion_id": (report.completion_id or "").strip(),
        "execution_epoch": int(report.execution_epoch),
        "terminal_status": int(report.terminal_status),
        "teardown_status": str(report.teardown_status or ""),
        "log_stream_final_seq": int(report.log_stream_final_seq),
        "log_occurrence_count": int(report.log_occurrence_count),
        "log_stream_complete": bool(report.log_stream_complete),
        "disarm_results": disarm_dict,
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def _emit_ui_event_best_effort(
    room: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    if not is_ws_v2_enabled():
        return
    try:
        await get_event_hub().publish(room, event_type, payload)
    except Exception:
        logger.debug("v2_log_funnel_ui_emit_failed room=%s type=%s", room, event_type, exc_info=True)


async def _resolve_job_metadata(
    session: AsyncSession,
    *,
    job_id: int,
    plan_run_id: int = 0,
    root_plan_run_id: int = 0,
    host_id: str = "",
    device_serial: str = "",
) -> tuple[int, int, str, str]:
    """用库内 ``JobInstance`` / ``PlanRun`` 补齐缺失的 ``(plan_run_id, root_plan_run_id, host_id, serial)``。"""
    resolved_pr = int(plan_run_id or 0)
    resolved_root = int(root_plan_run_id or 0)
    resolved_host = (host_id or "").strip()
    resolved_serial = (device_serial or "").strip()

    if resolved_pr <= 0 or not resolved_host:
        job = await session.get(JobInstance, int(job_id))
        if job is not None:
            if resolved_pr <= 0:
                resolved_pr = int(job.plan_run_id)
            if not resolved_host and job.host_id:
                resolved_host = str(job.host_id)

    if resolved_pr > 0 and resolved_root <= 0:
        pr = await session.get(PlanRun, resolved_pr)
        if pr is not None:
            resolved_root = int(pr.root_plan_run_id or pr.id)
        else:
            resolved_root = resolved_pr

    return resolved_pr, resolved_root, resolved_host, resolved_serial


async def _lock_or_create_job_state(
    session: AsyncSession,
    *,
    job_id: int,
    plan_run_id: int = 0,
    root_plan_run_id: int = 0,
    host_id: str = "",
    device_serial: str = "",
    platform: str = "",
    now: Optional[datetime] = None,
) -> V2JobStreamState:
    """并发安全幂等创建并 ``FOR UPDATE`` 锁定单作业 ``V2JobStreamState``。"""
    ts = now or _utcnow()
    pr_id, root_id, hid, serial = await _resolve_job_metadata(
        session,
        job_id=job_id,
        plan_run_id=plan_run_id,
        root_plan_run_id=root_plan_run_id,
        host_id=host_id,
        device_serial=device_serial,
    )
    stmt = (
        pg_insert(V2JobStreamState)
        .values(
            job_id=int(job_id),
            plan_run_id=pr_id,
            root_plan_run_id=root_id,
            host_id=hid,
            device_serial=serial,
            platform=platform,
            created_at=ts,
            updated_at=ts,
        )
        .on_conflict_do_nothing(constraint="uq_v2_job_stream_state_job_id")
    )
    await session.execute(stmt)
    state = (
        await session.execute(
            select(V2JobStreamState)
            .where(V2JobStreamState.job_id == int(job_id))
            .with_for_update()
        )
    ).scalar_one()

    if pr_id > 0 and state.plan_run_id <= 0:
        state.plan_run_id = pr_id
    if root_id > 0 and state.root_plan_run_id <= 0:
        state.root_plan_run_id = root_id
    if hid and not state.host_id:
        state.host_id = hid
    if serial and not state.device_serial:
        state.device_serial = serial
    if platform and platform != "UNKNOWN" and not state.platform:
        state.platform = platform
    return state


async def _publish_representative_grant_or_rollback(
    dispatch: _PendingGrantDispatch,
    *,
    store: ObjectStoreClient,
    bus: NatsBus,
    session_factory: Callable[[], Any],
    grant_ttl_seconds: int,
) -> None:
    """签发离线预签名 PUT URL 并发布至 ``STP_COMMANDS``；任何异常时回滚占位防孤儿。"""
    now = _utcnow()
    try:
        host_id = normalize_representative_grant_host_id(dispatch.host_id)
        signed = store.presign_put(
            role=ObjectRole.EVIDENCE,
            object_key=dispatch.object_key,
            ttl_seconds=grant_ttl_seconds,
        )
        max_bytes = int(store.settings.stp_v2_object_store_max_upload_bytes)
        grant_proto = agent_v2_pb2.RepresentativeUploadGrant(
            grant_id=dispatch.grant_id,
            occurrence_key=dispatch.occurrence_key,
            issue_signature=dispatch.issue_signature,
            host_id=host_id,
            device_serial=dispatch.device_serial,
            bucket=signed.bucket,
            object_key=signed.object_key,
            presigned_put_url=signed.url,
            expires_at_unix_ms=int(signed.expires_at.timestamp() * 1000),
            max_bytes=max_bytes,
            execution_epoch=dispatch.execution_epoch,
            lease_fencing_token=dispatch.lease_fencing_token,
        )
        env = agent_v2_pb2.Envelope(
            schema_version=2,
            trace_id=f"upload-grant:{dispatch.grant_id}",
            emitted_at_unix_ms=int(now.timestamp() * 1000),
            representative_upload_grant=grant_proto,
        )
        subject = host_command_subject(host_id, "upload_grant")
        await bus.publish_jetstream(
            subject,
            env.SerializeToString(),
            msg_id=f"upload_grant:{dispatch.grant_id}",
        )
    except Exception:
        # 补偿回退刚落库的 GRANTED 占位，让 JetStream 重投或后续候选可重新申领。
        try:
            async with session_factory() as rollback_session:
                row = (
                    await rollback_session.execute(
                        select(V2LogOccurrence)
                        .where(
                            V2LogOccurrence.id == dispatch.occurrence_row_id,
                            V2LogOccurrence.upload_grant_id == dispatch.grant_id,
                            V2LogOccurrence.upload_state == UPLOAD_STATE_GRANTED,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.is_representative = False
                    row.upload_state = UPLOAD_STATE_NONE
                    row.upload_grant_id = None
                    row.upload_bucket = None
                    row.upload_object_key = None
                    row.upload_granted_at = None
                    row.updated_at = _utcnow()
                    await rollback_session.commit()
        except Exception:
            logger.warning(
                "v2_grant_publish_rollback_failed grant_id=%s",
                dispatch.grant_id,
                exc_info=True,
            )
        raise


async def _try_claim_representative_in_tx(
    session: AsyncSession,
    *,
    root_plan_run_id: int,
    platform: str,
    build_version: str,
    issue_signature_id: int,
    bucket: str,
    prefer_different_host: Optional[str] = None,
    prefer_different_serial: Optional[str] = None,
    exclude_row_id: Optional[int] = None,
    now: datetime,
) -> Optional[_PendingGrantDispatch]:
    """在当前事务内为问题组原子抢占 1 个代表候选（由部分唯一索引防并发双选）。"""
    active_exists = (
        await session.execute(
            select(V2LogOccurrence.id)
            .where(
                V2LogOccurrence.root_plan_run_id == root_plan_run_id,
                V2LogOccurrence.platform == platform,
                V2LogOccurrence.build_version == build_version,
                V2LogOccurrence.issue_signature_id == issue_signature_id,
                V2LogOccurrence.is_representative.is_(True),
                V2LogOccurrence.upload_state.in_(
                    (UPLOAD_STATE_GRANTED, UPLOAD_STATE_VERIFIED)
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if active_exists is not None:
        return None

    order_clauses: list[Any] = []
    if prefer_different_host:
        order_clauses.append(
            case((V2LogOccurrence.host_id != prefer_different_host, 0), else_=1)
        )
    if prefer_different_serial:
        order_clauses.append(
            case((V2LogOccurrence.device_serial != prefer_different_serial, 0), else_=1)
        )
    order_clauses.append(V2LogOccurrence.id.asc())

    filters = [
        V2LogOccurrence.root_plan_run_id == root_plan_run_id,
        V2LogOccurrence.platform == platform,
        V2LogOccurrence.build_version == build_version,
        V2LogOccurrence.issue_signature_id == issue_signature_id,
        V2LogOccurrence.upload_state == UPLOAD_STATE_NONE,
        # 过滤空/全空白 host_id 候选行，防止反复选中不可投递行形成回滚活锁。
        func.btrim(V2LogOccurrence.host_id, " \t\r\n\f\v") != "",
    ]
    if exclude_row_id is not None:
        filters.append(V2LogOccurrence.id != exclude_row_id)

    candidate = (
        await session.execute(
            select(V2LogOccurrence)
            .where(*filters)
            .order_by(*order_clauses)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if candidate is None:
        return None

    grant_id = f"grant-{root_plan_run_id}-{candidate.id}-{uuid.uuid4().hex[:8]}"
    object_key = build_representative_object_key(
        root_plan_run_id,
        platform,
        candidate.occurrence_key,
        grant_id,
    )
    try:
        async with session.begin_nested():
            candidate.is_representative = True
            candidate.upload_state = UPLOAD_STATE_GRANTED
            candidate.upload_grant_id = grant_id
            candidate.upload_bucket = bucket
            candidate.upload_object_key = object_key
            candidate.upload_error = None
            candidate.upload_attempts = int(candidate.upload_attempts or 0) + 1
            candidate.upload_granted_at = now
            candidate.updated_at = now
            await session.flush()
    except IntegrityError as exc:
        err_text = str(exc.orig or exc)
        if "uq_v2_log_occ_active_representative" in err_text:
            return None
        raise

    return _PendingGrantDispatch(
        occurrence_row_id=int(candidate.id),
        grant_id=grant_id,
        occurrence_key=str(candidate.occurrence_key),
        issue_signature=str(candidate.issue_signature),
        host_id=str(candidate.host_id).strip(),
        device_serial=str(candidate.device_serial),
        bucket=bucket,
        object_key=object_key,
        execution_epoch=int(candidate.execution_epoch),
        lease_fencing_token=int(candidate.lease_fencing_token),
    )


# ── 五类权威事件纯异步处理器 ─────────────────────────────────────────────────


async def ingest_launch_receipt(
    receipt: agent_v2_pb2.LaunchReceipt,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    now: Optional[datetime] = None,
) -> LaunchIngestResult:
    """持久化 Stage 3 点火回执（代次围栏；合法且在 PENDING 时推进作业至 RUNNING）。"""
    job_id = int(receipt.job_id)
    epoch = int(receipt.execution_epoch)
    lease_token = int(receipt.lease_fencing_token)
    if job_id <= 0 or epoch <= 0:
        raise PoisonPayloadError(
            f"LaunchReceipt missing valid job_id/execution_epoch (job={job_id}, epoch={epoch})"
        )

    ts = now or _utcnow()
    launched_dt = _unix_ms_to_dt(int(receipt.launched_at_unix_ms), fallback=ts)

    async with session_factory() as session:
        state = await _lock_or_create_job_state(
            session,
            job_id=job_id,
            device_serial=receipt.device_serial,
            now=ts,
        )
        stale = _is_stale_epoch_or_lease(state, epoch, lease_token)
        if stale is not None:
            await session.rollback()
            return LaunchIngestResult(accepted=False, job_id=job_id, reason=stale)
        if state.terminal_status is not None:
            await session.rollback()
            return LaunchIngestResult(accepted=False, job_id=job_id, reason="already_settled")

        if epoch > state.execution_epoch:
            state.execution_epoch = epoch
            state.collector_health_seq = 0
        if lease_token > state.lease_fencing_token:
            state.lease_fencing_token = lease_token

        state.has_launch_receipt = True
        state.specialty_key = (receipt.specialty_key or "").strip()[:64] or state.specialty_key
        state.active_pid = int(receipt.active_pid) if receipt.active_pid else None
        state.launch_segment_id = (receipt.segment_id or "").strip()[:128] or None
        state.launch_probe_evidence = (receipt.process_probe_evidence or "")[:2048] or None
        state.launch_verified = bool(receipt.verified)
        state.launched_at = launched_dt
        state.updated_at = ts

        # N3: 与 ingest_job_completion 统一锁序（先 V2JobStreamState 后 JobInstance FOR UPDATE）
        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.id == job_id).with_for_update()
            )
        ).scalar_one_or_none()
        if job is not None and job.status == JobStatus.PENDING.value:
            JobStateMachine.transition(job, JobStatus.RUNNING, reason="v2_launch_receipt")
            if job.started_at is None:
                job.started_at = launched_dt
            job.last_progress_at = ts
        elif job is not None and job.status == JobStatus.RUNNING.value:
            job.last_progress_at = ts

        plan_run_id = int(state.plan_run_id)
        await session.commit()

    if plan_run_id > 0:
        await _emit_ui_event_best_effort(
            f"plan_run:{plan_run_id}",
            "v2.job.launch_receipt",
            {
                "job_id": job_id,
                "plan_run_id": plan_run_id,
                "device_serial": receipt.device_serial,
                "specialty_key": receipt.specialty_key,
                "active_pid": int(receipt.active_pid),
                "verified": bool(receipt.verified),
                "execution_epoch": epoch,
            },
        )
    return LaunchIngestResult(accepted=True, job_id=job_id)


async def ingest_collector_health(
    report: agent_v2_pb2.CollectorHealthReport,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    now: Optional[datetime] = None,
) -> CollectorHealthIngestResult:
    """持久化 Stage 4B 显性采集健康（严格拒绝旧代次，非 OK 立即显性告警，根治 #3786）。"""
    job_id = int(report.job_id)
    epoch = int(report.execution_epoch)
    lease_token = int(report.lease_fencing_token)
    if job_id <= 0 or epoch <= 0:
        raise PoisonPayloadError(
            f"CollectorHealthReport missing valid job_id/execution_epoch (job={job_id}, epoch={epoch})"
        )

    ts = now or _utcnow()
    status_str = normalize_collector_health(int(report.status))
    platform_str = normalize_platform(int(report.platform))
    stream_seq = int(report.stream_seq or 0)
    baseline_dt = (
        _unix_ms_to_dt(int(report.baseline_frozen_at_unix_ms))
        if report.baseline_frozen_at_unix_ms > 0
        else None
    )
    last_poll_dt = (
        _unix_ms_to_dt(int(report.last_poll_ok_unix_ms))
        if report.last_poll_ok_unix_ms > 0
        else None
    )

    async with session_factory() as session:
        state = await _lock_or_create_job_state(
            session,
            job_id=job_id,
            host_id=report.host_id,
            device_serial=report.device_serial,
            platform=platform_str if platform_str != "UNKNOWN" else "",
            now=ts,
        )
        stale = _is_stale_epoch_or_lease(state, epoch, lease_token)
        if stale is not None:
            await session.rollback()
            return CollectorHealthIngestResult(
                accepted=False, job_id=job_id, status=status_str, reason=stale,
            )
        if state.terminal_status is not None and epoch > state.execution_epoch:
            await session.rollback()
            return CollectorHealthIngestResult(
                accepted=False, job_id=job_id, status=status_str, reason="already_settled",
            )

        if epoch > state.execution_epoch:
            state.execution_epoch = epoch
            state.collector_health_seq = 0
        elif stream_seq < state.collector_health_seq:
            await session.rollback()
            return CollectorHealthIngestResult(
                accepted=False, job_id=job_id, status=status_str, reason="stale_stream_seq",
            )
        elif stream_seq == state.collector_health_seq and status_str == "OK":
            # R3（#3786）：当前存在活跃告警时，同代次同 stream_seq 的 OK 必须携带严格晚于
            # 已记录 last_poll_ok_at 的新轮询时间戳，防止乱序/重投旧 OK 静默熄灭告警。
            if state.health_alert_active or state.collector_health_status not in ("OK", "UNSPECIFIED"):
                if last_poll_dt is None or (
                    state.last_poll_ok_at is not None
                    and last_poll_dt <= state.last_poll_ok_at
                ):
                    await session.rollback()
                    return CollectorHealthIngestResult(
                        accepted=False,
                        job_id=job_id,
                        status=status_str,
                        reason="stale_poll_timestamp",
                    )
            elif (
                state.last_poll_ok_at is not None
                and last_poll_dt is not None
                and last_poll_dt < state.last_poll_ok_at
            ):
                await session.rollback()
                return CollectorHealthIngestResult(
                    accepted=False,
                    job_id=job_id,
                    status=status_str,
                    reason="stale_poll_timestamp",
                )

        if lease_token > state.lease_fencing_token:
            state.lease_fencing_token = lease_token

        state.collector_health_status = status_str
        state.collector_health_detail = (report.detail or "")[:1024] or None
        state.collector_health_seq = max(int(state.collector_health_seq), stream_seq)
        if baseline_dt is not None and (
            state.baseline_frozen_at is None or baseline_dt > state.baseline_frozen_at
        ):
            state.baseline_frozen_at = baseline_dt
        if last_poll_dt is not None and (
            state.last_poll_ok_at is None or last_poll_dt > state.last_poll_ok_at
        ):
            state.last_poll_ok_at = last_poll_dt

        alert_active = status_str not in ("OK", "UNSPECIFIED")
        state.health_alert_active = alert_active
        state.updated_at = ts

        plan_run_id = int(state.plan_run_id)
        root_plan_run_id = int(state.root_plan_run_id)
        await session.commit()

    if alert_active:
        logger.warning(
            "v2_collector_health_alert job=%d plan_run=%d host=%s serial=%s status=%s detail=%s",
            job_id,
            plan_run_id,
            report.host_id,
            report.device_serial,
            status_str,
            (report.detail or "")[:200],
        )
        alert_payload = {
            "job_id": job_id,
            "plan_run_id": plan_run_id,
            "root_plan_run_id": root_plan_run_id,
            "host_id": report.host_id,
            "device_serial": report.device_serial,
            "platform": platform_str,
            "status": status_str,
            "detail": (report.detail or "")[:512],
            "execution_epoch": epoch,
            "stream_seq": stream_seq,
        }
        if plan_run_id > 0:
            await _emit_ui_event_best_effort(
                f"plan_run:{plan_run_id}", "v2.collector.health_alert", alert_payload,
            )
        await _emit_ui_event_best_effort(ROOM_GLOBAL, "v2.collector.health_alert", alert_payload)

    return CollectorHealthIngestResult(
        accepted=True,
        job_id=job_id,
        status=status_str,
        alert_emitted=alert_active,
    )


async def ingest_log_occurrence(
    summary: agent_v2_pb2.LogOccurrenceSummary,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    store: Optional[ObjectStoreClient] = None,
    settings: Optional[LogFunnelV2Settings] = None,
    now: Optional[datetime] = None,
) -> OccurrenceIngestResult:
    """幂等落库实时异常摘要（PG 原生去重 + 缺失 build 显性标缺口 + 首个代表直传授权）。"""
    job_id = int(summary.job_id)
    epoch = int(summary.execution_epoch)
    lease_token = int(summary.lease_fencing_token)
    occ_key = (summary.occurrence_key or "").strip()
    issue_sig = (summary.issue_signature or "").strip()
    serial = (summary.device_serial or "").strip()

    if job_id <= 0 or epoch <= 0 or not occ_key or not issue_sig or not serial:
        raise PoisonPayloadError(
            f"LogOccurrenceSummary missing required fields "
            f"(job={job_id}, epoch={epoch}, occ_key={bool(occ_key)}, sig={bool(issue_sig)}, serial={bool(serial)})"
        )
    if len(occ_key) > 64:
        raise PoisonPayloadError(
            f"LogOccurrenceSummary occurrence_key exceeds 64 chars (len={len(occ_key)})"
        )

    ts = now or _utcnow()
    cfg = settings or get_log_funnel_v2_settings()
    active_store = _resolve_optional_store(store)
    active_bus = _resolve_optional_nats(bus)

    platform_str = normalize_platform(int(summary.platform))
    clean_build, build_missing = normalize_build_version(summary.build_version)
    risk_str = normalize_risk_level(int(summary.risk_level))
    health_str = normalize_collector_health(int(summary.collector_health))
    subtype, process_name = parse_issue_signature_parts(issue_sig)
    occurred_dt = _unix_ms_to_dt(int(summary.occurred_at_unix_ms), fallback=ts)
    stream_seq = int(summary.stream_seq or 0)

    pending_grant: Optional[_PendingGrantDispatch] = None

    async with session_factory() as session:
        state = await _lock_or_create_job_state(
            session,
            job_id=job_id,
            plan_run_id=int(summary.plan_run_id or 0),
            root_plan_run_id=int(summary.root_plan_run_id or 0),
            host_id=summary.host_id,
            device_serial=serial,
            platform=platform_str,
            now=ts,
        )
        stale = _is_stale_epoch_or_lease(state, epoch, lease_token)
        if stale is not None:
            await session.rollback()
            return OccurrenceIngestResult(
                accepted=False, occurrence_key=occ_key, reason=stale,
            )
        # 已终态作业只允许吸收同代次迟到摘要（ADR-0076 D3.2），拒绝伪造更高代次
        if state.terminal_status is not None and epoch > state.execution_epoch:
            await session.rollback()
            return OccurrenceIngestResult(
                accepted=False, occurrence_key=occ_key, reason="already_settled",
            )

        if epoch > state.execution_epoch:
            state.execution_epoch = epoch
            state.collector_health_seq = 0
        if lease_token > state.lease_fencing_token:
            state.lease_fencing_token = lease_token

        plan_run_id = int(summary.plan_run_id or state.plan_run_id or 0)
        root_plan_run_id = int(
            summary.root_plan_run_id or state.root_plan_run_id or plan_run_id
        )
        host_id = (summary.host_id or state.host_id or "").strip()

        # 1) 写入长期事实底座（ADR-0056 + ADR-0062 I1，经 issue_fact_store 统一入口）
        sig_row = await record_issue_signature_async(
            session,
            signature_raw=issue_sig,
            normalized_key=issue_sig[:512],
            platform=platform_str,
            event_type=subtype[:32],
            seen_at=occurred_dt,
        )
        try:
            occ_row = await record_issue_occurrence_async(
                session,
                signature_id=int(sig_row.id),
                occurrence_key=occ_key[:64],
                serial=serial[:128],
                observed_at=occurred_dt,
                first_seen_source=FIRST_SEEN_LOCAL,
                build_version=clean_build or None,
                risk_level=risk_str[:8],
                first_seen_plan_run_id=plan_run_id if plan_run_id > 0 else None,
            )
        except ImmutableIssueFactError as exc:
            await session.rollback()
            raise PoisonPayloadError(str(exc)) from exc

        # 2) 幂等写入 V2 实时发生表（occurrence_key 唯一冲突静默吸收）
        ins_stmt = (
            pg_insert(V2LogOccurrence)
            .values(
                occurrence_key=occ_key[:64],
                event_id=(summary.event_id or "").strip()[:160] or None,
                plan_run_id=plan_run_id,
                root_plan_run_id=root_plan_run_id,
                job_id=job_id,
                host_id=host_id[:64],
                device_serial=serial[:128],
                platform=platform_str[:16],
                build_version=clean_build,
                build_version_missing=build_missing,
                issue_signature_id=int(sig_row.id),
                issue_occurrence_id=int(occ_row.id),
                issue_signature=issue_sig[:512],
                event_subtype=subtype,
                process_name=process_name,
                risk_level=risk_str,
                event_dir_name=(summary.event_dir_name or "").strip()[:256],
                summary_excerpt=(summary.summary_excerpt or "")[:2048],
                occurred_at=occurred_dt,
                collector_health=health_str,
                execution_epoch=epoch,
                lease_fencing_token=lease_token,
                stream_seq=stream_seq,
                is_representative=False,
                upload_state=UPLOAD_STATE_NONE,
                zstd_verified=False,
                upload_attempts=0,
                created_at=ts,
                updated_at=ts,
            )
            .on_conflict_do_nothing(constraint="uq_v2_log_occurrence_key")
            .returning(V2LogOccurrence.id)
        )
        inserted_id = (await session.execute(ins_stmt)).scalar_one_or_none()
        deduplicated = inserted_id is None

        if stream_seq > int(state.max_received_seq):
            state.max_received_seq = stream_seq
        if not deduplicated:
            state.received_occurrence_count = int(state.received_occurrence_count or 0) + 1
        state.updated_at = ts

        # 3) 若该问题组尚无活跃/已核验代表且对象存储+NATS 就绪，则原子申领代表直传授权
        if active_store is not None and active_bus is not None and host_id:
            pending_grant = await _try_claim_representative_in_tx(
                session,
                root_plan_run_id=root_plan_run_id,
                platform=platform_str,
                build_version=clean_build,
                issue_signature_id=int(sig_row.id),
                bucket=active_store.bucket_for_role(ObjectRole.EVIDENCE),
                now=ts,
            )

        sig_id_val = int(sig_row.id)
        occ_id_val = int(occ_row.id)
        await session.commit()

    # 4) 事务提交后再签发预签名 URL 并下发 NATS 指令（瞬态失败自动回滚占位）
    grant_id_val: Optional[str] = None
    if pending_grant is not None and active_store is not None and active_bus is not None:
        await _publish_representative_grant_or_rollback(
            pending_grant,
            store=active_store,
            bus=active_bus,
            session_factory=session_factory,
            grant_ttl_seconds=cfg.stp_v2_log_funnel_grant_ttl_seconds,
        )
        grant_id_val = pending_grant.grant_id

    if not deduplicated and plan_run_id > 0:
        await _emit_ui_event_best_effort(
            f"plan_run:{plan_run_id}",
            "v2.log.occurrence",
            {
                "plan_run_id": plan_run_id,
                "root_plan_run_id": root_plan_run_id,
                "job_id": job_id,
                "device_serial": serial,
                "platform": platform_str,
                "build_version": clean_build,
                "build_version_missing": build_missing,
                "occurrence_key": occ_key,
                "issue_signature": issue_sig,
                "risk_level": risk_str,
                "grant_issued": grant_id_val is not None,
            },
        )

    return OccurrenceIngestResult(
        accepted=True,
        occurrence_key=occ_key,
        deduplicated=deduplicated,
        issue_signature_id=sig_id_val,
        issue_occurrence_id=occ_id_val,
        grant_issued=grant_id_val is not None,
        grant_id=grant_id_val,
    )


async def ingest_upload_receipt(
    receipt: agent_v2_pb2.RepresentativeUploadReceipt,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    store: Optional[ObjectStoreClient] = None,
    settings: Optional[LogFunnelV2Settings] = None,
    now: Optional[datetime] = None,
) -> UploadReceiptResult:
    """核验代表直传回执（``stat_object`` + 大小/SHA-256 校验；失败自动顺位切换候选发生）。"""
    grant_id = (receipt.grant_id or "").strip()
    if not grant_id:
        raise PoisonPayloadError("RepresentativeUploadReceipt missing grant_id")

    ts = now or _utcnow()
    cfg = settings or get_log_funnel_v2_settings()
    active_store = _resolve_optional_store(store)
    active_bus = _resolve_optional_nats(bus)

    # Phase 1: 无锁快查（绝不在持有 PG 行锁期间发起网络 stat_object I/O）
    async with session_factory() as read_session:
        snapshot = (
            await read_session.execute(
                select(
                    V2LogOccurrence.id,
                    V2LogOccurrence.occurrence_key,
                    V2LogOccurrence.upload_state,
                    V2LogOccurrence.upload_object_key,
                    V2LogOccurrence.root_plan_run_id,
                    V2LogOccurrence.plan_run_id,
                    V2LogOccurrence.platform,
                    V2LogOccurrence.build_version,
                    V2LogOccurrence.issue_signature_id,
                    V2LogOccurrence.host_id,
                    V2LogOccurrence.device_serial,
                    V2LogOccurrence.execution_epoch,
                    V2LogOccurrence.lease_fencing_token,
                ).where(V2LogOccurrence.upload_grant_id == grant_id)
            )
        ).first()

    if snapshot is None:
        return UploadReceiptResult(handled=False, grant_id=grant_id, reason="unknown_grant")
    # R2.1（ADR-0074 D5.1）：校验代表回执的 (execution_epoch, lease_fencing_token) 围栏
    fence_err = _upload_receipt_fence_error(
        receipt,
        expected_epoch=int(snapshot.execution_epoch or 0),
        expected_lease=int(snapshot.lease_fencing_token or 0),
    )
    if fence_err is not None:
        return UploadReceiptResult(handled=False, grant_id=grant_id, reason=fence_err)
    if snapshot.upload_state == UPLOAD_STATE_VERIFIED:
        return UploadReceiptResult(
            handled=True, grant_id=grant_id, verified=True, idempotent=True,
        )
    if snapshot.upload_state == UPLOAD_STATE_FAILED:
        # 自愈守卫：若前一次失败顺位切换在 NATS 发布阶段瞬态失败并回滚了下一候选占位，
        # 重投该失败回执时自动补发该问题组的下一候选授权，确保永不卡死在全 NONE。
        healed_dispatch: Optional[_PendingGrantDispatch] = None
        if active_store is not None and active_bus is not None:
            async with session_factory() as heal_session:
                healed_dispatch = await _try_claim_representative_in_tx(
                    heal_session,
                    root_plan_run_id=int(snapshot.root_plan_run_id),
                    platform=str(snapshot.platform),
                    build_version=str(snapshot.build_version),
                    issue_signature_id=int(snapshot.issue_signature_id),
                    bucket=active_store.bucket_for_role(ObjectRole.EVIDENCE),
                    prefer_different_host=str(snapshot.host_id),
                    prefer_different_serial=str(snapshot.device_serial),
                    exclude_row_id=int(snapshot.id),
                    now=ts,
                )
                await heal_session.commit()
            if healed_dispatch is not None:
                await _publish_representative_grant_or_rollback(
                    healed_dispatch,
                    store=active_store,
                    bus=active_bus,
                    session_factory=session_factory,
                    grant_ttl_seconds=cfg.stp_v2_log_funnel_grant_ttl_seconds,
                )
                return UploadReceiptResult(
                    handled=True,
                    grant_id=grant_id,
                    verified=False,
                    idempotent=True,
                    failover_triggered=True,
                    failover_grant_id=healed_dispatch.grant_id,
                )
        return UploadReceiptResult(
            handled=True, grant_id=grant_id, verified=False, idempotent=True,
        )

    # Phase 1.5: 判定确定性失败或向对象存储 stat_object 核验真实落盘
    failure_reason: Optional[str] = None
    normalized_sha = ""
    verified_size = 0

    err_msg = (receipt.error_message or "").strip()
    if err_msg:
        failure_reason = f"agent_error:{err_msg}"
    elif (
        (receipt.occurrence_key or "").strip()
        and (receipt.occurrence_key or "").strip() != str(snapshot.occurrence_key or "")
    ):
        failure_reason = "occurrence_key_mismatch"
    elif not receipt.zstd_verified:
        failure_reason = "zstd_not_verified"
    elif int(receipt.size_bytes or 0) <= 0:
        failure_reason = "empty_upload_size"
    elif (receipt.object_key or "").strip() != str(snapshot.upload_object_key or ""):
        failure_reason = "object_key_mismatch"
    else:
        try:
            normalized_sha = validate_sha256(receipt.sha256)
        except InvalidDigestError as exc:
            failure_reason = f"invalid_sha256:{exc}"

    if failure_reason is None:
        if active_store is None:
            raise ObjectStoreError(
                "V2 object store unavailable to stat_object verify RepresentativeUploadReceipt"
            )
        # 瞬态 ObjectStoreError 直接上抛供 JetStream nak 重试，不误判代表失败
        meta = await active_store.stat_object(
            role=ObjectRole.EVIDENCE,
            object_key=str(snapshot.upload_object_key),
        )
        if meta is None:
            failure_reason = "object_not_found_in_store"
        elif int(meta.size_bytes) != int(receipt.size_bytes):
            failure_reason = (
                f"object_size_mismatch:stored={meta.size_bytes},reported={receipt.size_bytes}"
            )
        else:
            verified_size = int(meta.size_bytes)

    # Phase 2: 短事务 CAS 更新当前代表态；若失败则立即释放槽位并原子顺位切换至下一候选
    failover_dispatch: Optional[_PendingGrantDispatch] = None
    exhausted = False

    async with session_factory() as session:
        row = (
            await session.execute(
                select(V2LogOccurrence)
                .where(V2LogOccurrence.id == int(snapshot.id))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.upload_grant_id != grant_id:
            await session.rollback()
            return UploadReceiptResult(handled=False, grant_id=grant_id, reason="unknown_grant")
        row_fence_err = _upload_receipt_fence_error(
            receipt,
            expected_epoch=int(row.execution_epoch or 0),
            expected_lease=int(row.lease_fencing_token or 0),
        )
        if row_fence_err is not None:
            await session.rollback()
            return UploadReceiptResult(handled=False, grant_id=grant_id, reason=row_fence_err)
        if row.upload_state == UPLOAD_STATE_VERIFIED:
            await session.rollback()
            return UploadReceiptResult(
                handled=True, grant_id=grant_id, verified=True, idempotent=True,
            )
        if row.upload_state == UPLOAD_STATE_FAILED:
            await session.rollback()
            return UploadReceiptResult(
                handled=True, grant_id=grant_id, verified=False, idempotent=True,
            )

        if failure_reason is None:
            row.upload_state = UPLOAD_STATE_VERIFIED
            row.upload_sha256 = normalized_sha
            row.upload_size_bytes = verified_size
            row.zstd_verified = True
            row.upload_error = None
            row.upload_verified_at = ts
            row.updated_at = ts
            await session.commit()
            await _emit_ui_event_best_effort(
                f"plan_run:{int(snapshot.plan_run_id)}",
                "v2.log.representative_verified",
                {
                    "plan_run_id": int(snapshot.plan_run_id),
                    "root_plan_run_id": int(snapshot.root_plan_run_id),
                    "grant_id": grant_id,
                    "object_key": str(snapshot.upload_object_key),
                    "sha256": normalized_sha,
                    "size_bytes": verified_size,
                },
            )
            return UploadReceiptResult(handled=True, grant_id=grant_id, verified=True)

        # 确定性失败：释放部分唯一索引槽位并尝试顺位切换
        row.is_representative = False
        row.upload_state = UPLOAD_STATE_FAILED
        row.upload_error = failure_reason[:512]
        row.zstd_verified = False
        row.updated_at = ts
        await session.flush()

        if active_store is not None and active_bus is not None:
            failover_dispatch = await _try_claim_representative_in_tx(
                session,
                root_plan_run_id=int(row.root_plan_run_id),
                platform=str(row.platform),
                build_version=str(row.build_version),
                issue_signature_id=int(row.issue_signature_id),
                bucket=active_store.bucket_for_role(ObjectRole.EVIDENCE),
                prefer_different_host=str(row.host_id),
                prefer_different_serial=str(row.device_serial),
                exclude_row_id=int(row.id),
                now=ts,
            )
            exhausted = failover_dispatch is None
        await session.commit()

    failover_grant_id: Optional[str] = None
    if failover_dispatch is not None and active_store is not None and active_bus is not None:
        await _publish_representative_grant_or_rollback(
            failover_dispatch,
            store=active_store,
            bus=active_bus,
            session_factory=session_factory,
            grant_ttl_seconds=cfg.stp_v2_log_funnel_grant_ttl_seconds,
        )
        failover_grant_id = failover_dispatch.grant_id
        logger.info(
            "v2_representative_failover old_grant=%s new_grant=%s old_host=%s new_host=%s reason=%s",
            grant_id,
            failover_grant_id,
            snapshot.host_id,
            failover_dispatch.host_id,
            failure_reason[:120],
        )
    elif exhausted:
        logger.warning(
            "v2_representative_candidates_exhausted root_run=%d platform=%s sig_id=%d grant=%s reason=%s",
            int(snapshot.root_plan_run_id),
            snapshot.platform,
            int(snapshot.issue_signature_id),
            grant_id,
            failure_reason[:200],
        )

    return UploadReceiptResult(
        handled=True,
        grant_id=grant_id,
        verified=False,
        failover_triggered=failover_grant_id is not None,
        failover_grant_id=failover_grant_id,
        exhausted=exhausted,
        reason=failure_reason,
    )


async def reconcile_expired_representative_grants(
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    store: Optional[ObjectStoreClient] = None,
    settings: Optional[LogFunnelV2Settings] = None,
    now: Optional[datetime] = None,
    limit: int = 50,
    root_plan_run_id: Optional[int] = None,
    grace_seconds: int = DEFAULT_GRANT_RECLAIM_GRACE_SECONDS,
) -> tuple[int, int]:
    """扫描已超期未回执的 ``GRANTED`` 代表与无活跃代表的 ``NONE`` 遗留组并补发顺位授权。

    R4 保障：
    1. 逐条独立发布 NATS 并在异常时隔离捕获，单条失败仅回滚该条（``GRANTED → NONE``），
       绝不中断循环把同批其余候选遗留为未发指令的孤儿 ``GRANTED``；
    2. 同步扫查无 ``GRANTED``/``VERIFIED`` 活跃代表但仍存在 ``NONE`` 候选的问题组
       （例如先前因 NATS 瞬态故障被回滚至 ``NONE`` 的组），确保下轮自动补选永不卡死；
    3. 到期回收 cutoff 追加 ``grace_seconds`` 缓冲窗口（默认
       ``DEFAULT_GRANT_RECLAIM_GRACE_SECONDS``），避免与刚完成的 complete-upload 在
       ``ttl`` 边界时刻竞态误回收在途授权；超过 ``ttl + grace`` 后正常回收并补选。

    返回 ``(expired_count, failover_count)``。
    """
    ts = now or _utcnow()
    cfg = settings or get_log_funnel_v2_settings()
    active_store = _resolve_optional_store(store)
    active_bus = _resolve_optional_nats(bus)
    cutoff = representative_grant_reclaim_cutoff(
        ts,
        grant_ttl_seconds=int(cfg.stp_v2_log_funnel_grant_ttl_seconds),
        grace_seconds=grace_seconds,
    )

    expired_count = 0
    pending_dispatches: list[_PendingGrantDispatch] = []

    async with session_factory() as session:
        expired_filters = [
            V2LogOccurrence.upload_state == UPLOAD_STATE_GRANTED,
            V2LogOccurrence.upload_granted_at.is_not(None),
            V2LogOccurrence.upload_granted_at < cutoff,
        ]
        if root_plan_run_id is not None:
            expired_filters.append(V2LogOccurrence.root_plan_run_id == int(root_plan_run_id))

        expired_rows = (
            await session.execute(
                select(V2LogOccurrence)
                .where(*expired_filters)
                .order_by(V2LogOccurrence.upload_granted_at.asc(), V2LogOccurrence.id.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()

        for row in expired_rows:
            row.is_representative = False
            row.upload_state = UPLOAD_STATE_FAILED
            row.upload_error = "grant_expired"
            row.updated_at = ts
            expired_count += 1
            await session.flush()

            if active_store is not None and active_bus is not None:
                dispatch = await _try_claim_representative_in_tx(
                    session,
                    root_plan_run_id=int(row.root_plan_run_id),
                    platform=str(row.platform),
                    build_version=str(row.build_version),
                    issue_signature_id=int(row.issue_signature_id),
                    bucket=active_store.bucket_for_role(ObjectRole.EVIDENCE),
                    prefer_different_host=str(row.host_id),
                    prefer_different_serial=str(row.device_serial),
                    exclude_row_id=int(row.id),
                    now=ts,
                )
                if dispatch is not None:
                    pending_dispatches.append(dispatch)

        # R4 兜底：补选存在 NONE 候选但同组无活跃 GRANTED/VERIFIED 代表的问题组
        # （例如上一轮 NATS 发布瞬态失败被回滚至 NONE 的组）。
        if active_store is not None and active_bus is not None:
            active_alias = aliased(V2LogOccurrence)
            has_active_rep = exists(
                select(active_alias.id).where(
                    active_alias.root_plan_run_id == V2LogOccurrence.root_plan_run_id,
                    active_alias.platform == V2LogOccurrence.platform,
                    active_alias.build_version == V2LogOccurrence.build_version,
                    active_alias.issue_signature_id == V2LogOccurrence.issue_signature_id,
                    active_alias.is_representative.is_(True),
                    active_alias.upload_state.in_(
                        (UPLOAD_STATE_GRANTED, UPLOAD_STATE_VERIFIED)
                    ),
                )
            )
            group_filters = [
                V2LogOccurrence.upload_state == UPLOAD_STATE_NONE,
                # 仅有空/全空白 host_id 候选的问题组不可投递，不进入补选扫描，
                # 避免占用 limit 名额形成饥饿或回滚活锁。
                func.btrim(V2LogOccurrence.host_id, " \t\r\n\f\v") != "",
                ~has_active_rep,
            ]
            if root_plan_run_id is not None:
                group_filters.append(
                    V2LogOccurrence.root_plan_run_id == int(root_plan_run_id)
                )
            unrepresented_groups = (
                await session.execute(
                    select(
                        V2LogOccurrence.root_plan_run_id,
                        V2LogOccurrence.platform,
                        V2LogOccurrence.build_version,
                        V2LogOccurrence.issue_signature_id,
                    )
                    .where(*group_filters)
                    .distinct()
                    .order_by(
                        V2LogOccurrence.root_plan_run_id.asc(),
                        V2LogOccurrence.platform.asc(),
                        V2LogOccurrence.build_version.asc(),
                        V2LogOccurrence.issue_signature_id.asc(),
                    )
                    .limit(limit)
                )
            ).all()

            for grp in unrepresented_groups:
                dispatch = await _try_claim_representative_in_tx(
                    session,
                    root_plan_run_id=int(grp.root_plan_run_id),
                    platform=str(grp.platform),
                    build_version=str(grp.build_version),
                    issue_signature_id=int(grp.issue_signature_id),
                    bucket=active_store.bucket_for_role(ObjectRole.EVIDENCE),
                    now=ts,
                )
                if dispatch is not None:
                    pending_dispatches.append(dispatch)

        await session.commit()

    failover_count = 0
    if active_store is not None and active_bus is not None:
        for dispatch in sorted(
            pending_dispatches, key=lambda item: item.occurrence_row_id
        ):
            try:
                await _publish_representative_grant_or_rollback(
                    dispatch,
                    store=active_store,
                    bus=active_bus,
                    session_factory=session_factory,
                    grant_ttl_seconds=cfg.stp_v2_log_funnel_grant_ttl_seconds,
                )
                failover_count += 1
            except Exception:
                logger.warning(
                    "v2_reconcile_grant_publish_failed_rolled_back grant_id=%s row_id=%d",
                    dispatch.grant_id,
                    dispatch.occurrence_row_id,
                    exc_info=True,
                )

    return expired_count, failover_count


async def _publish_job_completion_ack(
    bus: Optional[NatsBus],
    *,
    host_id: str,
    completion_id: str,
    job_id: int,
    execution_epoch: int,
    lease_fencing_token: int,
    ack_status: int,
    lease_disposition: str,
    opened_debt_families: tuple[str, ...],
    detail: str,
    now: datetime,
) -> None:
    if bus is None or not host_id:
        return
    now_ms = int(now.timestamp() * 1000)
    ack = agent_v2_pb2.JobCompletionAck(
        completion_id=completion_id,
        job_id=job_id,
        execution_epoch=execution_epoch,
        lease_fencing_token=lease_fencing_token,
        ack_status=ack_status,
        lease_disposition=lease_disposition,
        opened_debt_families=list(opened_debt_families),
        detail=detail[:512],
        acked_at_unix_ms=now_ms,
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id=f"ack:{job_id}:{completion_id}",
        emitted_at_unix_ms=now_ms,
        job_completion_ack=ack,
    )
    # 每次重发使用唯一 msg_id，规避 STP_COMMANDS 2 分钟去重窗吞掉丢失后的补发 ACK！
    msg_id = f"ack:{completion_id}:{now_ms}:{uuid.uuid4().hex[:6]}"
    await bus.publish_jetstream(
        host_command_subject(host_id, "ack"),
        env.SerializeToString(),
        msg_id=msg_id,
    )


async def ingest_job_completion(
    report: agent_v2_pb2.JobCompletionReport,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
) -> JobCompletionResult:
    """处理唯一权威 V2 作业终态上报（幂等/冲突校验、围栏、欠账清算、水印落库并回发 ACK）。"""
    job_id = int(report.job_id)
    completion_id = (report.completion_id or "").strip()
    target_status = _PROTO_TERMINAL_MAP.get(int(report.terminal_status))
    if job_id <= 0 or not completion_id or target_status is None:
        raise PoisonPayloadError(
            f"JobCompletionReport invalid header (job={job_id}, cid={completion_id!r}, status={report.terminal_status})"
        )

    ts = now or _utcnow()
    active_bus = _resolve_optional_nats(bus)
    epoch = int(report.execution_epoch)
    lease_token = int(report.lease_fencing_token)
    disarm_dict = _disarm_results_proto_to_dict(report.disarm_results)
    digest = (report.terminal_payload_digest or "").strip() or _compute_completion_digest(
        report, disarm_dict
    )
    completed_dt = _unix_ms_to_dt(int(report.completed_at_unix_ms), fallback=ts)

    parsed_metrics: Optional[dict[str, Any]] = None
    if (report.metrics_json or "").strip():
        try:
            loaded = json.loads(report.metrics_json)
            if isinstance(loaded, dict):
                parsed_metrics = loaded
        except json.JSONDecodeError:
            parsed_metrics = None

    ack_status = agent_v2_pb2.TERMINAL_ACK_ACCEPTED
    lease_disposition = "already_settled"
    opened_debt_families: tuple[str, ...] = ()
    detail = ""
    host_id = (report.host_id or "").strip()
    plan_run_id = int(report.plan_run_id or 0)

    async with session_factory() as session:
        state = await _lock_or_create_job_state(
            session,
            job_id=job_id,
            plan_run_id=plan_run_id,
            root_plan_run_id=int(report.root_plan_run_id or 0),
            host_id=host_id,
            device_serial=report.device_serial,
            now=ts,
        )
        host_id = host_id or str(state.host_id or "")
        plan_run_id = plan_run_id or int(state.plan_run_id or 0)

        job = (
            await session.execute(
                select(JobInstance).where(JobInstance.id == job_id).with_for_update()
            )
        ).scalar_one_or_none()
        if job is not None and not host_id and job.host_id:
            host_id = str(job.host_id)
        if job is not None and plan_run_id <= 0:
            plan_run_id = int(job.plan_run_id)

        # 1) 已终态分支：先校验旧代次/租约围栏（R2.2 / ADR-0074 D5.1），再判幂等重放与载荷冲突
        if state.terminal_status is not None:
            stale_settled = _is_stale_epoch_or_lease(state, epoch, lease_token)
            if stale_settled is not None:
                ack_status = agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
                lease_disposition = str(state.lease_disposition or "already_settled")
                detail = stale_settled
            elif (
                epoch == int(state.execution_epoch)
                and state.terminal_payload_digest == digest
            ):
                ack_status = agent_v2_pb2.TERMINAL_ACK_IDEMPOTENT_DUPLICATE
                lease_disposition = str(state.lease_disposition or "already_settled")
                detail = "idempotent_duplicate"
            else:
                ack_status = agent_v2_pb2.TERMINAL_ACK_PAYLOAD_CONFLICT
                lease_disposition = str(state.lease_disposition or "already_settled")
                detail = (
                    f"payload_conflict:existing={state.terminal_payload_digest},"
                    f"incoming={digest}"
                )
            await session.rollback()
        elif job is not None and job.status in _TERMINAL_JOB_STATUSES:
            stale_settled = _is_stale_epoch_or_lease(state, epoch, lease_token)
            if stale_settled is not None:
                ack_status = agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
                lease_disposition = "already_settled"
                detail = stale_settled
            elif job.terminal_payload_digest and job.terminal_payload_digest == digest:
                ack_status = agent_v2_pb2.TERMINAL_ACK_IDEMPOTENT_DUPLICATE
                lease_disposition = "already_settled"
                detail = "idempotent_duplicate_from_job"
            else:
                ack_status = agent_v2_pb2.TERMINAL_ACK_PAYLOAD_CONFLICT
                lease_disposition = "already_settled"
                detail = f"job_already_terminal:{job.status}"
            await session.rollback()
        else:
            # 2) 代次与租约围栏校验（ADR-0019 / ADR-0074 D5.1 & D5.2 / 07-execution-protocol §1）
            stale = _is_stale_epoch_or_lease(state, epoch, lease_token)
            if stale is None and job is not None:
                if job.status == JobStatus.UNKNOWN.value:
                    # R1（ADR-0074 D5.2）：围栏态 UNKNOWN 必须先经 JobResumeRequest/Response
                    # 完成代次提升与租约续签恢复为 RUNNING，严禁隐式 UNKNOWN → RUNNING → 终态。
                    stale = "unknown_job_requires_resume_handshake"
                else:
                    active_lease = (
                        await session.execute(
                            select(DeviceLease).where(
                                DeviceLease.device_id == job.device_id,
                                DeviceLease.status == LeaseStatus.ACTIVE.value,
                            )
                        )
                    ).scalars().first()
                    if active_lease is not None:
                        expires_at = _as_utc(active_lease.expires_at)
                        if (
                            active_lease.lease_type != LeaseType.JOB.value
                            or active_lease.job_id != job.id
                        ):
                            stale = "lease_owned_by_other"
                        elif (
                            int(active_lease.lease_generation or 0) > 0
                            and lease_token != int(active_lease.lease_generation)
                        ):
                            stale = "lease_fencing_token_mismatch"
                        elif expires_at is None or expires_at <= ts:
                            stale = "lease_expired"
                    else:
                        prior_job_lease_id = (
                            await session.execute(
                                select(DeviceLease.id)
                                .where(DeviceLease.job_id == job.id)
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                        if prior_job_lease_id is not None:
                            stale = "lease_expired_or_released"

            if stale is not None:
                ack_status = agent_v2_pb2.TERMINAL_ACK_STALE_EPOCH_OR_LEASE
                lease_disposition = "already_settled"
                detail = stale
                await session.rollback()
            else:
                # 3) 原子写入 V2 水印 + JobInstance 终态 + ADR-0061 欠账/租约释放 + 父 Run 聚合标记
                if epoch > state.execution_epoch:
                    state.execution_epoch = epoch
                if lease_token > state.lease_fencing_token:
                    state.lease_fencing_token = lease_token

                state.completion_id = completion_id
                state.terminal_status = target_status.value
                state.termination_reason = (report.termination_reason or "")[:1024] or None
                state.terminal_payload_digest = digest
                state.teardown_status = (report.teardown_status or "").strip()[:64] or None
                state.disarm_results_json = disarm_dict or None
                state.log_stream_final_seq = int(report.log_stream_final_seq)
                state.log_occurrence_count = int(report.log_occurrence_count)
                state.log_stream_complete = bool(report.log_stream_complete)
                state.has_launch_receipt = state.has_launch_receipt or bool(
                    report.has_launch_receipt
                )
                state.metrics_json = parsed_metrics
                state.completed_at = completed_dt
                state.ack_status = "ACCEPTED"
                state.acked_at = ts
                state.updated_at = ts

                if job is not None:
                    try:
                        if job.status == JobStatus.PENDING.value and target_status == JobStatus.COMPLETED:
                            JobStateMachine.transition(job, JobStatus.RUNNING, reason="v2_complete_implicit_run")
                        JobStateMachine.transition(
                            job, target_status, reason=(report.termination_reason or "v2_complete"),
                        )
                    except InvalidTransitionError as exc:
                        await session.rollback()
                        ack_status = agent_v2_pb2.TERMINAL_ACK_PAYLOAD_CONFLICT
                        lease_disposition = "already_settled"
                        detail = str(exc)
                        await _publish_job_completion_ack(
                            active_bus,
                            host_id=host_id,
                            completion_id=completion_id,
                            job_id=job_id,
                            execution_epoch=epoch,
                            lease_fencing_token=lease_token,
                            ack_status=ack_status,
                            lease_disposition=lease_disposition,
                            opened_debt_families=(),
                            detail=detail,
                            now=ts,
                        )
                        return JobCompletionResult(
                            ack_status=ack_status,
                            completion_id=completion_id,
                            job_id=job_id,
                            lease_disposition=lease_disposition,
                            detail=detail,
                        )

                    job.ended_at = completed_dt
                    job.terminal_payload_digest = digest[:64]
                    if disarm_dict:
                        job.disarm_results = disarm_dict

                    lease_outcome = await handle_job_lease_release(
                        session, device_id=job.device_id, job_id=job.id, job=job,
                    )
                    if lease_outcome.converted_to_debt:
                        lease_disposition = "converted_to_maintenance_debt"
                        debt_rows = (
                            await session.execute(
                                select(DeviceReturnDebt.family).where(
                                    DeviceReturnDebt.device_id == job.device_id,
                                    DeviceReturnDebt.state == DEBT_STATE_OPEN,
                                )
                            )
                        ).scalars().all()
                        opened_debt_families = tuple(sorted({str(f) for f in debt_rows}))
                    elif lease_outcome.released:
                        lease_disposition = "released"
                        device = (
                            await session.execute(
                                select(Device)
                                .where(Device.id == job.device_id)
                                .with_for_update()
                                .execution_options(populate_existing=True)
                            )
                        ).scalars().first()
                        await _reset_device_status_if_no_active_lease(session, device)
                    else:
                        lease_disposition = "already_settled"

                    state.lease_disposition = lease_disposition
                    # on_job_terminal 在同一事务插入 pending 聚合标记并提交
                    await on_job_terminal(job, session)
                else:
                    state.lease_disposition = "already_settled"
                    await session.commit()

    # 4) 提交成功后再发 ACK（失败上抛由 JetStream 重投，下次按 IDEMPOTENT_DUPLICATE 补发 ACK）
    await _publish_job_completion_ack(
        active_bus,
        host_id=host_id,
        completion_id=completion_id,
        job_id=job_id,
        execution_epoch=epoch,
        lease_fencing_token=lease_token,
        ack_status=ack_status,
        lease_disposition=lease_disposition,
        opened_debt_families=opened_debt_families,
        detail=detail,
        now=ts,
    )

    if ack_status == agent_v2_pb2.TERMINAL_ACK_ACCEPTED and plan_run_id > 0:
        await _emit_ui_event_best_effort(
            f"plan_run:{plan_run_id}",
            "v2.job.completed",
            {
                "job_id": job_id,
                "plan_run_id": plan_run_id,
                "terminal_status": target_status.value,
                "lease_disposition": lease_disposition,
                "log_stream_final_seq": int(report.log_stream_final_seq),
                "log_occurrence_count": int(report.log_occurrence_count),
                "log_stream_complete": bool(report.log_stream_complete),
            },
        )

    return JobCompletionResult(
        ack_status=ack_status,
        completion_id=completion_id,
        job_id=job_id,
        lease_disposition=lease_disposition,
        opened_debt_families=opened_debt_families,
        detail=detail,
    )


_LAST_RESUME_METRICS_KEY = "_last_resume"


def _parse_last_resume_ledger(metrics: Any) -> Optional[dict[str, Any]]:
    """解析 ``V2JobStreamState.metrics_json`` 中的 ``_last_resume`` 幂等账本。"""
    if not isinstance(metrics, dict):
        return None
    raw = metrics.get(_LAST_RESUME_METRICS_KEY)
    if not isinstance(raw, dict):
        return None
    request_id = raw.get("request_id")
    from_epoch = raw.get("from_epoch")
    granted_epoch = raw.get("granted_epoch")
    if not isinstance(request_id, str) or not request_id:
        return None
    if (
        isinstance(from_epoch, bool)
        or isinstance(granted_epoch, bool)
        or not isinstance(from_epoch, int)
        or not isinstance(granted_epoch, int)
    ):
        return None
    return {
        "request_id": request_id,
        "from_epoch": int(from_epoch),
        "granted_epoch": int(granted_epoch),
    }


def _last_resume_matches(
    ledger: Optional[dict[str, Any]],
    *,
    request_id: str,
    current_epoch: int,
    state_epoch: int,
) -> bool:
    """``_last_resume`` 精确匹配 ``(request_id, from_epoch=current_epoch, granted_epoch=state_epoch)``。"""
    if ledger is None:
        return False
    return (
        ledger.get("request_id") == request_id
        and int(ledger.get("from_epoch", 0)) == int(current_epoch)
        and int(ledger.get("granted_epoch", 0)) == int(state_epoch)
    )


def _with_last_resume_ledger(
    metrics: Any,
    *,
    request_id: str,
    from_epoch: int,
    granted_epoch: int,
) -> dict[str, Any]:
    """构造携带最新 ``_last_resume`` 的新 dict 副本（保证 SQLAlchemy JSONB 脏检测落库）。"""
    metrics_copy = dict(metrics) if isinstance(metrics, dict) else {}
    metrics_copy[_LAST_RESUME_METRICS_KEY] = {
        "request_id": request_id,
        "from_epoch": int(from_epoch),
        "granted_epoch": int(granted_epoch),
    }
    return metrics_copy


async def _publish_job_resume_response(
    bus: Optional[NatsBus],
    *,
    host_id: str,
    request_id: str,
    job_id: int,
    granted: bool,
    granted_execution_epoch: int,
    lease_fencing_token: int,
    reject_reason: str,
    now: datetime,
) -> None:
    if bus is None or not host_id:
        return
    now_ms = int(now.timestamp() * 1000)
    response = agent_v2_pb2.JobResumeResponse(
        request_id=request_id,
        job_id=job_id,
        granted=granted,
        granted_execution_epoch=granted_execution_epoch,
        lease_fencing_token=lease_fencing_token,
        reject_reason=reject_reason,
        responded_at_unix_ms=now_ms,
    )
    env = agent_v2_pb2.Envelope(
        schema_version=2,
        trace_id=f"resume-resp:{job_id}:{request_id}",
        emitted_at_unix_ms=now_ms,
        job_resume_response=response,
    )
    # 每次重发使用唯一 msg_id，规避 STP_COMMANDS 2 分钟去重窗吞掉重投补发的响应。
    msg_id = f"resume_resp:{job_id}:{request_id}:{now_ms}:{uuid.uuid4().hex[:6]}"
    await bus.publish_jetstream(
        host_command_subject(host_id, "resume_response"),
        env.SerializeToString(),
        msg_id=msg_id,
    )


async def ingest_job_resume_request(
    request: agent_v2_pb2.JobResumeRequest,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
) -> JobResumeResult:
    """处理 V2 围栏恢复握手（ADR-0074 D5.2 / 07-execution-protocol §1）。

    单一短异步事务内按 ``V2JobStreamState → JobInstance → DeviceLease``（与
    ``ingest_job_completion`` 一致的全局锁序）校验并原子完成：

    - ``UNKNOWN → RUNNING``：递增 ``execution_epoch``、清 ``ended_at``、续租，写入
      ``v2_resume_granted:<request_id>:e<old>-><new>`` 恢复标记，并持久化
      ``metrics_json._last_resume`` 幂等账本（``{"request_id","from_epoch","granted_epoch"}``，
      终态结算时由 ``ingest_job_completion`` 覆盖）；
    - 同 ``request_id`` 丢回包幂等重放（恢复标记或持久账本任一匹配）：幂等续租，
      不二次升代次；
    - 极端双重超时同一 ``request_id`` 重试（``UNKNOWN`` + 持久账本匹配）：严格单调
      递增代次恢复（A2，ADR-0074 D5.2）；不同 ``request_id`` 携带不匹配代次仍严格
      拒绝 ``stale_execution_epoch``（防脑裂围栏零放宽）；
    - ``RUNNING`` / ``PENDING`` 健康探活：仅续租，不改状态与代次；
    - 其余按确定性 ``reject_reason`` 拒绝且 DB 零变更。

    事务提交/回滚后（行锁之外）才发布 ``JobResumeResponse``；NATS 瞬态失败向上抛出，
    由 JetStream ``nak(delay=backoff)`` 重投（下次命中幂等分支补发响应），绝不伪造拒绝。
    """
    job_id = int(request.job_id)
    request_id = (request.request_id or "").strip()
    current_epoch = int(request.current_execution_epoch)
    lease_token = int(request.lease_fencing_token)
    if job_id <= 0 or not request_id or current_epoch <= 0 or lease_token <= 0:
        raise PoisonPayloadError(
            f"JobResumeRequest invalid header (job={job_id}, request_id={request_id!r}, "
            f"epoch={current_epoch}, token={lease_token})"
        )

    ts = now or _utcnow()
    active_bus = _resolve_optional_nats(bus)
    req_host = (request.host_id or "").strip()
    req_serial = (request.device_serial or "").strip()

    granted = False
    granted_epoch = 0
    reject_reason = ""
    idempotent_replay = False
    host_id = req_host

    async with session_factory() as session:
        state = (
            await session.execute(
                select(V2JobStreamState)
                .where(V2JobStreamState.job_id == job_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if state is None:
            # 绝不用 _lock_or_create_job_state 自动建脏行：恢复对象必须已存在。
            reject_reason = "stream_state_missing"
            await session.rollback()
        else:
            state_host = str(state.host_id or "").strip()
            job = (
                await session.execute(
                    select(JobInstance).where(JobInstance.id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                host_id = req_host or state_host
                reject_reason = "job_not_found"
                await session.rollback()
            else:
                job_host = str(job.host_id or "").strip()
                state_serial = str(state.device_serial or "").strip()
                host_id = req_host or state_host or job_host
                active_lease = (
                    await session.execute(
                        select(DeviceLease)
                        .where(
                            DeviceLease.device_id == job.device_id,
                            DeviceLease.status == LeaseStatus.ACTIVE.value,
                        )
                        .order_by(DeviceLease.id)
                        .with_for_update()
                    )
                ).scalars().first()
                state_epoch = int(state.execution_epoch or 0)

                # 1) 终态检查
                if state.terminal_status is not None or job.status in _TERMINAL_JOB_STATUSES:
                    reject_reason = f"job_already_terminal:{job.status}"
                    await session.rollback()
                # 2) 主机 / 设备一致性
                elif req_host and (
                    (state_host and req_host != state_host)
                    or (job_host and req_host != job_host)
                ):
                    reject_reason = "host_mismatch"
                    await session.rollback()
                elif req_serial and state_serial and req_serial != state_serial:
                    reject_reason = "device_serial_mismatch"
                    await session.rollback()
                # 3) ACTIVE 租约与围栏令牌
                elif active_lease is None:
                    reject_reason = "lease_missing"
                    await session.rollback()
                elif (
                    active_lease.lease_type != LeaseType.JOB.value
                    or active_lease.job_id != job.id
                ):
                    reject_reason = "lease_owned_by_other"
                    await session.rollback()
                elif int(active_lease.lease_generation or 0) != lease_token:
                    reject_reason = "lease_fencing_token_mismatch"
                    await session.rollback()
                elif (
                    int(state.lease_fencing_token or 0) > 0
                    and lease_token != int(state.lease_fencing_token)
                ):
                    reject_reason = "stream_lease_token_mismatch"
                    await session.rollback()
                else:
                    resume_marker = (
                        f"v2_resume_granted:{request_id}:e{current_epoch}->{state_epoch}"
                    )
                    last_resume_ledger = _parse_last_resume_ledger(state.metrics_json)
                    status_reason_matches = (
                        str(job.status_reason or "") == resume_marker
                    )
                    ledger_matches = _last_resume_matches(
                        last_resume_ledger,
                        request_id=request_id,
                        current_epoch=current_epoch,
                        state_epoch=state_epoch,
                    )
                    lease_expiry = ts + timedelta(seconds=DEFAULT_LEASE_TTL_SECONDS)
                    if (
                        job.status == JobStatus.RUNNING.value
                        and state_epoch > current_epoch
                        and (status_reason_matches or ledger_matches)
                    ):
                        # A) 同 request_id 丢回包幂等重放：绝不二次升代次。
                        #    若仅 marker 命中（升级前已恢复的在途作业尚无账本），顺手回填
                        #    账本以覆盖二次超时后 marker 被 reconciler 覆写的场景。
                        if not ledger_matches:
                            state.metrics_json = _with_last_resume_ledger(
                                state.metrics_json,
                                request_id=request_id,
                                from_epoch=current_epoch,
                                granted_epoch=state_epoch,
                            )
                        active_lease.renewed_at = ts
                        current_expiry = _as_utc(active_lease.expires_at) or ts
                        active_lease.expires_at = max(current_expiry, lease_expiry)
                        await session.commit()
                        granted = True
                        granted_epoch = state_epoch
                        idempotent_replay = True
                    elif (
                        job.status == JobStatus.UNKNOWN.value
                        and state_epoch > current_epoch
                        and ledger_matches
                    ):
                        # A2) 极端双重超时：首次授权回包丢失超过 300s，reconciler 将
                        #     RUNNING(e2) 再次翻回 UNKNOWN(e2) 并覆写 status_reason；
                        #     同一合法 worker 复用同一 (request_id, current_epoch) 重试，
                        #     凭持久账本严格单调递增代次恢复（ADR-0074 D5.2）。
                        new_epoch = state_epoch + 1
                        state.execution_epoch = new_epoch
                        state.collector_health_seq = 0
                        state.updated_at = ts
                        state.metrics_json = _with_last_resume_ledger(
                            state.metrics_json,
                            request_id=request_id,
                            from_epoch=current_epoch,
                            granted_epoch=new_epoch,
                        )
                        JobStateMachine.transition(
                            job,
                            JobStatus.RUNNING,
                            f"v2_resume_granted:{request_id}:e{current_epoch}->{new_epoch}",
                        )
                        job.ended_at = None
                        active_lease.renewed_at = ts
                        active_lease.expires_at = lease_expiry
                        await session.commit()
                        granted = True
                        granted_epoch = new_epoch
                    elif current_epoch != state_epoch:
                        # B) 代次不匹配防脑裂（#4253）：不同 request_id 携带不匹配代次
                        #    （无论 RUNNING 还是 UNKNOWN）一律严格拒绝，零放宽。
                        reject_reason = "stale_execution_epoch"
                        await session.rollback()
                    elif job.status == JobStatus.UNKNOWN.value:
                        # C) 核心 UNKNOWN → RUNNING 恢复（即使租约已过期也允许）
                        new_epoch = state_epoch + 1
                        state.execution_epoch = new_epoch
                        # 与 ingest_launch_receipt 同口径：升代次后健康流序号重新起算，
                        # 避免 ingest_collector_health 按旧代次 seq 误拒新代次事件。
                        state.collector_health_seq = 0
                        state.updated_at = ts
                        state.metrics_json = _with_last_resume_ledger(
                            state.metrics_json,
                            request_id=request_id,
                            from_epoch=current_epoch,
                            granted_epoch=new_epoch,
                        )
                        JobStateMachine.transition(
                            job,
                            JobStatus.RUNNING,
                            f"v2_resume_granted:{request_id}:e{current_epoch}->{new_epoch}",
                        )
                        job.ended_at = None
                        active_lease.renewed_at = ts
                        active_lease.expires_at = lease_expiry
                        await session.commit()
                        granted = True
                        granted_epoch = new_epoch
                    elif job.status in (JobStatus.RUNNING.value, JobStatus.PENDING.value):
                        # D) 健康作业重连探活幂等：仅续租，不改状态与代次
                        active_lease.renewed_at = ts
                        active_lease.expires_at = lease_expiry
                        await session.commit()
                        granted = True
                        granted_epoch = state_epoch
                    else:
                        reject_reason = f"job_already_terminal:{job.status}"
                        await session.rollback()

    # 锁外发布：瞬态发布失败直接上抛，由 JetStream 重投走幂等分支补发响应。
    await _publish_job_resume_response(
        active_bus,
        host_id=host_id,
        request_id=request_id,
        job_id=job_id,
        granted=granted,
        granted_execution_epoch=granted_epoch,
        lease_fencing_token=lease_token,
        reject_reason=reject_reason,
        now=ts,
    )

    return JobResumeResult(
        granted=granted,
        request_id=request_id,
        job_id=job_id,
        granted_execution_epoch=granted_epoch,
        lease_fencing_token=lease_token,
        reject_reason=reject_reason,
        idempotent_replay=idempotent_replay,
    )


# ── Envelope 统一分派与 JetStream 持久化拉取消费器 ───────────────────────────


async def dispatch_funnel_envelope_bytes(
    raw_bytes: bytes,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    store: Optional[ObjectStoreClient] = None,
    settings: Optional[LogFunnelV2Settings] = None,
    now: Optional[datetime] = None,
) -> tuple[str, Any]:
    """解析 Protobuf ``Envelope`` 并路由至对应 V2 实时日志漏斗处理器。"""
    if not raw_bytes:
        raise PoisonPayloadError("empty Envelope bytes")

    env = agent_v2_pb2.Envelope()
    try:
        env.ParseFromString(raw_bytes)
    except Exception as exc:
        raise PoisonPayloadError(f"failed to decode Envelope protobuf: {exc}") from exc

    kind = env.WhichOneof("payload")
    if kind == "launch_receipt":
        return kind, await ingest_launch_receipt(
            env.launch_receipt, session_factory=session_factory, now=now,
        )
    if kind == "collector_health":
        return kind, await ingest_collector_health(
            env.collector_health, session_factory=session_factory, now=now,
        )
    if kind == "log_occurrence_summary":
        return kind, await ingest_log_occurrence(
            env.log_occurrence_summary,
            session_factory=session_factory,
            bus=bus,
            store=store,
            settings=settings,
            now=now,
        )
    if kind == "representative_upload_receipt":
        return kind, await ingest_upload_receipt(
            env.representative_upload_receipt,
            session_factory=session_factory,
            bus=bus,
            store=store,
            settings=settings,
            now=now,
        )
    if kind == "job_completion_report":
        return kind, await ingest_job_completion(
            env.job_completion_report,
            session_factory=session_factory,
            bus=bus,
            now=now,
        )
    if kind == "job_resume_request":
        return kind, await ingest_job_resume_request(
            env.job_resume_request,
            session_factory=session_factory,
            bus=bus,
            now=now,
        )
    return kind or "ignored", None


async def _ensure_durable_consumer_filter_subjects(
    js: Any,
    *,
    stream: str,
    durable: str,
    consumer_cfg: ConsumerConfig,
) -> None:
    """将存量 durable consumer 的 ``filter_subjects`` 原地热升级到当前配置。

    实测 ``nats-py==2.17.0`` 的 ``pull_subscribe`` 在 durable 已存在时会跳过
    ``add_consumer`` 并静默绑定旧配置——新增订阅主题（如 ``resume_request``）若不先
    原地更新，生产既有 ``v2-cp-log-funnel`` 永远收不到新主题事件。此处先读
    ``consumer_info`` 比对，缺失主题时基于 ``existing.config`` 保留不可变字段并仅更新
    ``filter_subjects`` / ``ack_wait`` / ``max_deliver`` 后 ``add_consumer`` 原地更新。
    """
    consumer_info = getattr(js, "consumer_info", None)
    add_consumer = getattr(js, "add_consumer", None)
    if not callable(consumer_info) or not callable(add_consumer):
        return
    try:
        existing = await consumer_info(stream, durable)
    except NotFoundError:
        # 首次创建：交由后续 pull_subscribe 正常建 consumer。
        return

    existing_cfg = getattr(existing, "config", None)
    if existing_cfg is None or not is_dataclass(existing_cfg):
        return
    desired_subjects = set(consumer_cfg.filter_subjects or ())
    existing_subjects = set(getattr(existing_cfg, "filter_subjects", None) or ())
    if existing_subjects == desired_subjects:
        return

    try:
        updated_cfg = replace(
            existing_cfg,
            filter_subjects=list(consumer_cfg.filter_subjects or ()),
            ack_wait=consumer_cfg.ack_wait,
            max_deliver=consumer_cfg.max_deliver,
            filter_subject=None,
        )
        await add_consumer(stream, config=updated_cfg)
    except Exception:
        logger.error(
            "v2_log_funnel_consumer_filter_subjects_update_failed stream=%s durable=%s",
            stream,
            durable,
            exc_info=True,
        )
        raise
    logger.info(
        "v2_log_funnel_consumer_filter_subjects_updated stream=%s durable=%s old=%s new=%s",
        stream,
        durable,
        sorted(existing_subjects),
        sorted(desired_subjects),
    )


class V2LogFunnelConsumer:
    """持久化拉取 NATS JetStream ``STP_EVENTS`` 的纯异步控制面后台消费器。"""

    def __init__(
        self,
        *,
        bus: Optional[NatsBus] = None,
        store: Optional[ObjectStoreClient] = None,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        settings: Optional[LogFunnelV2Settings] = None,
        fetch_timeout: float = 1.0,
        reconcile_interval_seconds: float = 60.0,
    ) -> None:
        self._bus = bus
        self._store = store
        self._session_factory = session_factory
        self._settings = settings or get_log_funnel_v2_settings()
        self._fetch_timeout = fetch_timeout
        self._reconcile_interval = reconcile_interval_seconds
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._task = asyncio.create_task(self._consume_loop(), name="v2-log-funnel-consumer")

    async def wait_ready(self, *, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            # N2: 先给在途单条 _handle_message 有界排空窗口完成 commit + ack，超时再 cancel
            drain_timeout = min(max(self._fetch_timeout + 1.5, 2.0), 5.0)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=drain_timeout)
                return
            except asyncio.TimeoutError:
                task.cancel()
            except asyncio.CancelledError:
                return
            try:
                await task
            except asyncio.CancelledError:
                pass

    @staticmethod
    def _nak_backoff_seconds(msg: Any) -> float:
        meta = getattr(msg, "metadata", None)
        delivered = int(getattr(meta, "num_delivered", 1) or 1)
        exp = max(0, min(delivered - 1, 5))
        return float(min(2.0 * (2**exp), 60.0))

    async def _handle_message(self, msg: Any, bus: NatsBus) -> None:
        try:
            await dispatch_funnel_envelope_bytes(
                msg.data,
                session_factory=self._session_factory,
                bus=bus,
                store=self._store,
                settings=self._settings,
            )
            await msg.ack()
        except PoisonPayloadError as exc:
            logger.warning(
                "v2_log_funnel_poison_message_termed subject=%s err=%s",
                getattr(msg, "subject", "?"),
                exc,
            )
            try:
                await msg.term()
            except Exception:
                logger.debug("v2_log_funnel_term_failed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = self._nak_backoff_seconds(msg)
            logger.warning(
                "v2_log_funnel_transient_error_naking subject=%s delay=%.1fs",
                getattr(msg, "subject", "?"),
                delay,
                exc_info=True,
            )
            try:
                await msg.nak(delay=delay)
            except Exception:
                logger.debug("v2_log_funnel_nak_failed", exc_info=True)

    async def _consume_loop(self) -> None:
        backoff = 0.5
        last_reconcile = asyncio.get_running_loop().time()

        while not self._stop_event.is_set():
            try:
                bus = self._bus or get_nats_bus()
                consumer_cfg = ConsumerConfig(
                    durable_name=self._settings.stp_v2_log_funnel_consumer_name,
                    ack_policy=AckPolicy.EXPLICIT,
                    deliver_policy=DeliverPolicy.ALL,
                    ack_wait=float(self._settings.stp_v2_log_funnel_ack_wait_seconds),
                    # N2: 瞬态存储/DB 抖动无限重试（配指数退避 nak 2s→60s），毒丸仍由 PoisonPayloadError 立即 term()
                    max_deliver=-1,
                    filter_subjects=list(FUNNEL_FILTER_SUBJECTS),
                )
                await _ensure_durable_consumer_filter_subjects(
                    bus.jetstream,
                    stream=STREAM_EVENTS,
                    durable=self._settings.stp_v2_log_funnel_consumer_name,
                    consumer_cfg=consumer_cfg,
                )
                sub = await bus.jetstream.pull_subscribe(
                    subject="",
                    durable=self._settings.stp_v2_log_funnel_consumer_name,
                    stream=STREAM_EVENTS,
                    config=consumer_cfg,
                )
                self._ready_event.set()
                backoff = 0.5

                try:
                    while not self._stop_event.is_set():
                        try:
                            msgs = await sub.fetch(
                                batch=int(self._settings.stp_v2_log_funnel_batch_size),
                                timeout=self._fetch_timeout,
                            )
                        except NatsTimeoutError:
                            msgs = []

                        for msg in msgs:
                            if self._stop_event.is_set():
                                break
                            await self._handle_message(msg, bus)

                        now_mono = asyncio.get_running_loop().time()
                        if now_mono - last_reconcile >= self._reconcile_interval:
                            last_reconcile = now_mono
                            try:
                                await reconcile_expired_representative_grants(
                                    session_factory=self._session_factory,
                                    bus=bus,
                                    store=self._store,
                                    settings=self._settings,
                                )
                            except Exception:
                                logger.warning(
                                    "v2_log_funnel_expired_grant_reconcile_failed",
                                    exc_info=True,
                                )
                finally:
                    try:
                        await sub.unsubscribe()
                    except Exception:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "v2_log_funnel_consumer_loop_error_retrying backoff=%.1fs",
                    backoff,
                    exc_info=True,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 5.0)


# ── 模块级单例管理（由 backend/main.py lifespan 装配与收尾）─────────────────────

_log_funnel_consumer: Optional[V2LogFunnelConsumer] = None


async def start_log_funnel_consumer() -> Optional[V2LogFunnelConsumer]:
    global _log_funnel_consumer
    if not is_log_funnel_v2_enabled() or not is_nats_ready():
        return None
    if _log_funnel_consumer is None:
        _log_funnel_consumer = V2LogFunnelConsumer()
    await _log_funnel_consumer.start()
    logger.info(
        "v2_log_funnel_consumer_started durable=%s",
        get_log_funnel_v2_settings().stp_v2_log_funnel_consumer_name,
    )
    return _log_funnel_consumer


async def stop_log_funnel_consumer() -> None:
    global _log_funnel_consumer
    consumer = _log_funnel_consumer
    _log_funnel_consumer = None
    if consumer is not None:
        await consumer.stop()
        logger.info("v2_log_funnel_consumer_stopped")


def get_log_funnel_consumer() -> Optional[V2LogFunnelConsumer]:
    """只读返回模块级 V2LogFunnelConsumer 单例（供监控健康聚合）。"""
    return _log_funnel_consumer


def get_log_funnel_consumer_status() -> dict[str, Any]:
    consumer = _log_funnel_consumer
    return {
        "enabled": bool(is_log_funnel_v2_enabled()),
        "running": bool(consumer is not None and consumer.is_running),
        "durable_name": get_log_funnel_v2_settings().stp_v2_log_funnel_consumer_name,
    }
