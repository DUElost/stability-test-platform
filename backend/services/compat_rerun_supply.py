"""#4080：受控兼容补跑的 Agent 本地原件异步供给（Owner 签字 2026-11-30）。

显式供给端点登记 ``compat_rerun_supply`` 行；Agent 按 G6 姿势轮询待办并以
纯字节等价复制（``published == src_before``，不调用 ``aee_extract``）写入
``compat_reruns/{run}/{platform}/r{id}/events/``；控制面回执重读哈希后才
置 VERIFIED。全部供给终态后，同 ``request_key`` 首次 COMPLETED 装配。

安全红线：仅 Owner/admin；五元组绑定；禁 evidence 主链与通用 pull；不改写
DLE / DeliveryVersion / 证据台账。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.agent.contracts.evidence_layout import (
    EvidenceLayoutError,
    assert_no_symlinks,
    collection_folder_from_event_path,
    dir_sha256_and_size,
)
from backend.core.storage_root import resolve_shared_storage_root
from backend.models.device_log_event import DeviceLogEvent
from backend.models.issue_fact import CompatRerunSupply, EvidencePublication
from backend.models.plan_run import PlanRun
from backend.services import issue_fact_store as facts

logger = logging.getLogger(__name__)

_ADMIN_ROLES = frozenset({"admin", "owner"})
_COMPAT_ROOT_DIR = "compat_reruns"
MAX_ATTEMPTS = 5
_RETRY_BACKOFF_SECONDS = (60, 120, 240, 480)
_POLL_LIMIT_DEFAULT = 50

_REASON_SUPPLY_TIMEOUT = "supply_timeout"
_REASON_PRUNED = "pruned"
_REASON_OUTSIDE_I4 = "outside_i4_protection"
_REASON_HASH_MISMATCH = "hash_mismatch"
_REASON_SOURCE_UNAVAILABLE = "source_unavailable"
_REASON_OVERSIZE = "event_oversize"
_TERMINAL_REASONS = frozenset({
    _REASON_PRUNED,
    _REASON_OUTSIDE_I4,
    "source_mismatch",
    "symlink_rejected",
    "path_outside_root",
})


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return int(raw)


def _supply_under(root: Path, *parts: str) -> str:
    """同文件 PathSanitizer：分量拒穿越后 realpath + startswith，返回安全字符串。"""
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or ".." in part
            or "/" in part
            or "\\" in part
            or "\0" in part
        ):
            raise CompatRerunSupplyError(
                400, f"unsafe path component: {part!r}", code="SUPPLY_PATH_INVALID",
            )
    joined = os.path.join(str(root), *parts)
    root_real = os.path.realpath(str(root))
    dest_real = os.path.realpath(joined)
    prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    if dest_real != root_real and not dest_real.startswith(prefix):
        raise CompatRerunSupplyError(
            400, f"{joined} is not under {root}", code="SUPPLY_PATH_INVALID",
        )
    return dest_real


def max_events() -> int:
    return max(1, _env_int("COMPAT_RERUN_SUPPLY_MAX_EVENTS", 200))


def max_batch_bytes() -> int:
    return max(1, _env_int("COMPAT_RERUN_SUPPLY_MAX_BATCH_BYTES", 20 * 1024 ** 3))


def max_event_bytes() -> int:
    return max(1, _env_int("COMPAT_RERUN_SUPPLY_MAX_EVENT_BYTES", 2 * 1024 ** 3))


def supply_timeout_seconds() -> int:
    return max(1, _env_int("COMPAT_RERUN_SUPPLY_TIMEOUT_SECONDS", 30 * 60))


@dataclass
class CompatRerunSupplyError(Exception):
    status_code: int
    detail: str
    code: str = "COMPAT_SUPPLY_ERROR"

    def __str__(self) -> str:
        return self.detail


class CompatSupplyReceiptIn(BaseModel):
    host_id: str
    dle_id: str
    destination_rel_path: str
    state: str
    checksum: Optional[str] = None
    size_bytes: Optional[int] = Field(default=None, ge=0)
    attempts: int = Field(default=0, ge=0)
    reason: Optional[str] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _retry_at(now: datetime, attempts: int) -> datetime:
    index = min(max(attempts - 1, 0), len(_RETRY_BACKOFF_SECONDS) - 1)
    return now + timedelta(seconds=_RETRY_BACKOFF_SECONDS[index])


def supply_destination_rel_path(
    *,
    plan_run_id: int,
    platform: str,
    compat_rerun_id: int,
    collection_folder: Optional[str],
    serial: str,
    event_dir: str,
    aee_subdir: str = "aee_exp",
) -> str:
    """构造隔离副本相对路径（相对共享存储根）；不得以 ``evidence/`` 开头。"""
    base = PurePosixPath(
        _COMPAT_ROOT_DIR,
        str(plan_run_id),
        platform.lower(),
        f"r{int(compat_rerun_id)}",
        "events",
    )
    if collection_folder:
        rel = base / collection_folder / serial / aee_subdir / event_dir
    else:
        rel = base / serial / event_dir
    return rel.as_posix()


def resolve_supply_destination(
    destination_rel_path: str,
    *,
    nfs_root: str,
    plan_run_id: int,
    platform: str,
    compat_rerun_id: int,
    must_exist: bool = True,
) -> Path:
    """解析并校验目的目录严格落在本次 ``compat_reruns/.../events/`` 下。"""
    root = Path(nfs_root).resolve(strict=False)
    rel = PurePosixPath(destination_rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise CompatRerunSupplyError(400, "destination path escapes root", code="SUPPLY_PATH_INVALID")
    if rel.parts[:1] != (_COMPAT_ROOT_DIR,):
        raise CompatRerunSupplyError(400, "destination must be under compat_reruns/", code="SUPPLY_PATH_INVALID")
    expected_prefix = (
        _COMPAT_ROOT_DIR,
        str(plan_run_id),
        platform.lower(),
        f"r{int(compat_rerun_id)}",
        "events",
    )
    if rel.parts[:5] != expected_prefix:
        raise CompatRerunSupplyError(
            400,
            "destination does not match this compat rerun events root",
            code="SUPPLY_PATH_INVALID",
        )
    candidate = (root / Path(*rel.parts)).resolve(strict=False)
    events_root = (root / Path(*expected_prefix)).resolve(strict=False)
    if not candidate.is_relative_to(events_root):
        raise CompatRerunSupplyError(400, "destination escapes events root", code="SUPPLY_PATH_INVALID")
    if candidate.is_symlink():
        raise CompatRerunSupplyError(400, "destination must not be a symlink", code="SUPPLY_PATH_INVALID")
    if must_exist and not candidate.is_dir():
        raise CompatRerunSupplyError(404, "destination directory missing", code="SUPPLY_PATH_MISSING")
    if candidate.exists():
        try:
            assert_no_symlinks(candidate)
        except EvidenceLayoutError as exc:
            raise CompatRerunSupplyError(400, str(exc), code="SUPPLY_SYMLINK") from exc
    return candidate


def _has_center_copy(
    db: Session, *, dle: DeviceLogEvent, plan_run_id: int, platform: str,
) -> bool:
    """中心是否已持有可用副本（remote_path / spill 台账 / 已 VERIFIED 代表证据）。"""
    if dle.remote_path:
        return True
    if facts.get_spill_ledger(db, dle_id=dle.id) is not None:
        return True
    pub = facts.find_verified_publication_for_dle(
        db, plan_run_id=plan_run_id, dle_id=dle.id, platform=platform,
    )
    return pub is not None


def _is_agent_local_only(db: Session, *, dle: DeviceLogEvent, plan_run_id: int, platform: str) -> bool:
    """仅 Agent 持有：非 PRUNED，且中心无 remote_path / spill / VERIFIED 证据。"""
    if str(dle.state or "").upper() == "PRUNED":
        return False
    return not _has_center_copy(db, dle=dle, plan_run_id=plan_run_id, platform=platform)


def request_compat_rerun_supply(
    db: Session,
    *,
    plan_run_id: int,
    platform: str,
    requested_by: str,
    requester_role: str,
    request_key: str,
    delivery_version_no: Optional[int] = None,
    compat_rerun_id: Optional[int] = None,
    dle_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Owner 显式发起供给：预登记 CompatRerun（AWAITING_SUPPLY）并写入供给行。"""
    if (requester_role or "").strip().lower() not in _ADMIN_ROLES:
        raise CompatRerunSupplyError(403, "owner/admin role required", code="SUPPLY_FORBIDDEN")
    plat = (platform or "").strip().lower()
    key = (request_key or "").strip()
    if not plat or not key:
        raise CompatRerunSupplyError(400, "platform and request_key are required", code="SUPPLY_BAD_REQUEST")

    plan_run = db.get(PlanRun, plan_run_id)
    if plan_run is None:
        raise CompatRerunSupplyError(404, f"plan run {plan_run_id} not found", code="SUPPLY_RUN_NOT_FOUND")
    partition = facts.get_partition_mode(db, plan_run_id=plan_run_id, platform=plat)
    if partition is None or partition.mode != facts.PARTITION_MODE_DEDUP_FIRST:
        raise CompatRerunSupplyError(409, "supply requires a DEDUP_FIRST partition", code="SUPPLY_PARTITION")

    nfs_root = resolve_shared_storage_root()
    if not nfs_root:
        raise CompatRerunSupplyError(503, "shared storage root is not configured", code="SUPPLY_NO_STORAGE")

    if delivery_version_no is not None:
        delivery = facts.get_delivery_version(
            db, plan_run_id=plan_run_id, platform=plat, version_no=int(delivery_version_no),
        )
    else:
        delivery = facts.get_latest_delivery_version(db, plan_run_id=plan_run_id, platform=plat)
    if delivery is None:
        raise CompatRerunSupplyError(404, "delivery version not found", code="SUPPLY_VERSION_NOT_FOUND")

    locked = facts.get_compat_rerun_for_update(
        db, plan_run_id=plan_run_id, platform=plat, request_key=key,
    )
    if locked is not None:
        if locked.status == facts.COMPAT_RERUN_STATUS_COMPLETED:
            raise CompatRerunSupplyError(
                409,
                "compat rerun already COMPLETED; supply immutable",
                code="SUPPLY_COMPLETED_IMMUTABLE",
            )
        if (
            compat_rerun_id is not None
            and int(locked.id) != int(compat_rerun_id)
        ):
            raise CompatRerunSupplyError(
                409,
                "compat_rerun_id does not match request_key binding",
                code="SUPPLY_RERUN_MISMATCH",
            )
        if (
            locked.source_delivery_version_id is not None
            and int(locked.source_delivery_version_id) != int(delivery.id)
        ):
            raise CompatRerunSupplyError(
                409,
                "request_key bound to another delivery version",
                code="SUPPLY_VERSION_BOUND",
            )
        if locked.status not in {
            facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY,
            facts.COMPAT_RERUN_STATUS_FAILED,
            facts.COMPAT_RERUN_STATUS_PENDING,
        }:
            if locked.status == facts.COMPAT_RERUN_STATUS_RUNNING:
                raise CompatRerunSupplyError(
                    409, "compat rerun is currently running", code="SUPPLY_RERUN_BUSY",
                )
            raise CompatRerunSupplyError(
                409, f"compat rerun status {locked.status} refuses supply", code="SUPPLY_RERUN_STATE",
            )
        existing_supplies = facts.list_compat_rerun_supplies(
            db, compat_rerun_id=int(locked.id),
        )
    else:
        if compat_rerun_id is not None:
            raise CompatRerunSupplyError(
                404, "compat_rerun_id not found for request_key", code="SUPPLY_RERUN_NOT_FOUND",
            )
        existing_supplies = []

    # ADR-0070 D3.4：供给台账上的物理锚点优先沿用已发布 EvidencePublication
    # 冻结值；无发布记录时才回落逻辑根。
    frozen_root = db.execute(
        select(EvidencePublication.root_plan_run_id)
        .where(EvidencePublication.plan_run_id == plan_run_id)
        .limit(1)
    ).scalar_one_or_none()
    root_plan_run_id = (
        int(frozen_root)
        if frozen_root is not None
        else int(plan_run.root_plan_run_id or plan_run.id)
    )
    issue_ids = [int(i) for i in (delivery.issue_ids or [])]
    event_ids = [str(e) for e in (delivery.event_ids or [])]
    pairs = facts.list_partition_occurrences_for_scope(
        db,
        plan_run_id=plan_run_id,
        platform=plat,
        signature_ids=issue_ids if issue_ids else None,
        event_ids=event_ids if event_ids else None,
    )
    wanted = {str(x) for x in (dle_ids or [])} if dle_ids is not None else None
    candidates: list[DeviceLogEvent] = []
    saw_pruned_missing = False
    seen: set[str] = set()
    for _occ, dle in pairs:
        key_id = str(dle.id)
        if key_id in seen:
            continue
        seen.add(key_id)
        if wanted is not None and key_id not in wanted:
            continue
        if _has_center_copy(db, dle=dle, plan_run_id=plan_run_id, platform=plat):
            continue
        if str(dle.state or "").upper() == "PRUNED":
            saw_pruned_missing = True
            continue
        if not dle.host_id or not dle.local_path:
            continue
        candidates.append(dle)

    # 稳态 run 的 FINAL 轮已关闭且 G6 代表已全部 VERIFIED，首次发起前在途保护集为空；
    # 本地原件仍受 D11/I4 保护的事实由 PlanRun 未清理 + 候选 DLE.state != PRUNED 表达，
    # 写入 PENDING 供给行后自动加入 list_material_protected_run_ids 阻止回收。
    # 若缺中心副本的发生已全部 PRUNED（且非既有供给重放），则确属超出本地保护期，拒绝建单。
    if not candidates and not existing_supplies and saw_pruned_missing:
        raise CompatRerunSupplyError(
            409,
            "all missing agent-local originals are PRUNED; outside I4 local protection",
            code="SUPPLY_OUTSIDE_I4",
        )

    if len(candidates) > max_events():
        raise CompatRerunSupplyError(
            409,
            f"supply exceeds max events ({len(candidates)} > {max_events()})",
            code="SUPPLY_TOO_MANY_EVENTS",
        )

    batch_bytes = 0
    for dle in candidates:
        size = int(dle.size_bytes or 0)
        if size > max_event_bytes():
            raise CompatRerunSupplyError(
                409,
                f"event {dle.id} exceeds max event bytes ({size} > {max_event_bytes()})",
                code="SUPPLY_EVENT_TOO_LARGE",
            )
        batch_bytes += size
    if batch_bytes > max_batch_bytes():
        raise CompatRerunSupplyError(
            409,
            f"supply exceeds max batch bytes ({batch_bytes} > {max_batch_bytes()})",
            code="SUPPLY_BATCH_TOO_LARGE",
        )

    if locked is not None:
        rerun = locked
        if rerun.status != facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY:
            facts.update_compat_rerun(
                db, row=rerun, status=facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY, error=None,
            )
    else:
        rerun = facts.record_compat_rerun(
            db,
            plan_run_id=plan_run_id,
            platform=plat,
            request_key=key,
            requested_by=requested_by,
            source_delivery_version_id=delivery.id,
            source_delivery_version_no=delivery.version_no,
        )
        facts.update_compat_rerun(
            db,
            row=rerun,
            status=facts.COMPAT_RERUN_STATUS_AWAITING_SUPPLY,
            source_delivery_version_id=delivery.id,
            source_delivery_version_no=delivery.version_no,
        )

    created: list[CompatRerunSupply] = []
    for dle in candidates:
        collection_folder = None
        aee_subdir = "aee_exp"
        event_dir = Path(dle.local_path or "").name
        try:
            collection_folder, event_dir = collection_folder_from_event_path(
                dle.local_path or "", serial=dle.serial, platform=dle.platform,
            )
            candidate_subdir = Path(dle.local_path).parts[-2]
            if candidate_subdir in ("aee_exp", "vendor_aee_exp"):
                aee_subdir = candidate_subdir
            else:
                collection_folder = None
        except EvidenceLayoutError:
            collection_folder = None
        dest_rel = supply_destination_rel_path(
            plan_run_id=plan_run_id,
            platform=plat,
            compat_rerun_id=int(rerun.id),
            collection_folder=collection_folder,
            serial=str(dle.serial or "UNKNOWN"),
            event_dir=event_dir,
            aee_subdir=aee_subdir,
        )
        row = facts.record_compat_rerun_supply(
            db,
            compat_rerun_id=int(rerun.id),
            plan_run_id=plan_run_id,
            platform=plat,
            request_key=key,
            delivery_version_id=int(delivery.id),
            dle_id=dle.id,
            root_plan_run_id=root_plan_run_id,
            executor_host_id=str(dle.host_id),
            source_path=dle.local_path,
            collection_folder=collection_folder,
            destination_rel_path=dest_rel,
            size_bytes=int(dle.size_bytes) if dle.size_bytes is not None else None,
        )
        created.append(row)

    # 预创建隔离 events 根，便于 Agent 原子 rename。
    # CodeQL py/path-injection：同文件 _supply_under（realpath + startswith）后再 makedirs。
    events_root_s = _supply_under(
        Path(nfs_root),
        _COMPAT_ROOT_DIR,
        str(int(plan_run_id)),
        plat,
        f"r{int(rerun.id)}",
        "events",
    )
    os.makedirs(events_root_s, exist_ok=True)

    return {
        "compat_rerun_id": int(rerun.id),
        "request_key": key,
        "delivery_version_id": int(delivery.id),
        "delivery_version_no": int(delivery.version_no),
        "status": rerun.status,
        "supplies": [_supply_public(row) for row in facts.list_compat_rerun_supplies(
            db, compat_rerun_id=int(rerun.id),
        )],
        "created_count": len(created),
    }


def _supply_public(row: CompatRerunSupply) -> dict[str, Any]:
    return {
        "supply_id": int(row.id),
        "compat_rerun_id": int(row.compat_rerun_id),
        "plan_run_id": int(row.plan_run_id),
        "platform": row.platform,
        "request_key": row.request_key,
        "delivery_version_id": row.delivery_version_id,
        "dle_id": str(row.dle_id),
        "state": row.state,
        "attempts": int(row.attempts or 0),
        "destination_rel_path": row.destination_rel_path,
        "executor_host_id": row.executor_host_id,
        "checksum": row.checksum,
        "size_bytes": row.size_bytes,
        "failure_reason": row.failure_reason,
    }


def sweep_supply_timeouts(db: Session, *, now: Optional[datetime] = None) -> int:
    """整批供给窗口超时：未 VERIFIED 的在途条目收敛为 FAILED(supply_timeout)。"""
    stamp = now or _utcnow()
    timeout = timedelta(seconds=supply_timeout_seconds())
    marked = 0
    # 按 rerun 聚合：以该 rerun 最早供给 created_at 起算窗口。
    earliest = db.execute(
        select(
            CompatRerunSupply.compat_rerun_id,
            func.min(CompatRerunSupply.created_at),
        ).group_by(CompatRerunSupply.compat_rerun_id)
    ).all()
    for rerun_id, created_at in earliest:
        if created_at is None:
            continue
        created = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
        if stamp - created < timeout:
            continue
        for row in facts.list_compat_rerun_supplies(db, compat_rerun_id=int(rerun_id)):
            if row.state not in {
                facts.SUPPLY_STATE_PENDING, facts.SUPPLY_STATE_RETRYING,
            }:
                continue
            locked = facts.get_compat_rerun_supply(db, supply_id=int(row.id), for_update=True)
            if locked is None or locked.state not in {
                facts.SUPPLY_STATE_PENDING, facts.SUPPLY_STATE_RETRYING,
            }:
                continue
            facts.update_compat_rerun_supply_state(
                db,
                row=locked,
                state=facts.SUPPLY_STATE_FAILED,
                attempts=max(int(locked.attempts or 0), 1),
                failure_reason=_REASON_SUPPLY_TIMEOUT,
                now=stamp,
            )
            marked += 1
    return marked


def list_agent_supply_tasks(
    db: Session, *, host_id: str, limit: int = _POLL_LIMIT_DEFAULT,
) -> list[dict[str, Any]]:
    """Agent 待办；先扫超时再返回本机未到期条目。"""
    sweep_supply_timeouts(db)
    tasks: list[dict[str, Any]] = []
    for row in facts.list_agent_compat_rerun_supplies(
        db, host_id=host_id, limit=min(max(1, int(limit)), _POLL_LIMIT_DEFAULT),
    ):
        dle = facts.get_device_log_event(db, dle_id=row.dle_id)
        if dle is None or not row.destination_rel_path:
            continue
        if str(dle.state or "").upper() == "PRUNED":
            locked = facts.get_compat_rerun_supply(db, supply_id=int(row.id), for_update=True)
            if locked is not None and locked.state in {
                facts.SUPPLY_STATE_PENDING, facts.SUPPLY_STATE_RETRYING,
            }:
                facts.update_compat_rerun_supply_state(
                    db, row=locked, state=facts.SUPPLY_STATE_FAILED,
                    attempts=max(int(locked.attempts or 0), 1),
                    failure_reason=_REASON_PRUNED,
                )
            continue
        protected = facts.list_material_protected_run_ids(db, run_ids=[int(row.plan_run_id)])
        if int(row.plan_run_id) not in protected:
            locked = facts.get_compat_rerun_supply(db, supply_id=int(row.id), for_update=True)
            if locked is not None and locked.state in {
                facts.SUPPLY_STATE_PENDING, facts.SUPPLY_STATE_RETRYING,
            }:
                facts.update_compat_rerun_supply_state(
                    db, row=locked, state=facts.SUPPLY_STATE_FAILED,
                    attempts=max(int(locked.attempts or 0), 1),
                    failure_reason=_REASON_OUTSIDE_I4,
                )
            continue
        tasks.append({
            "supply_id": int(row.id),
            "compat_rerun_id": int(row.compat_rerun_id),
            "plan_run_id": int(row.plan_run_id),
            "platform": row.platform,
            "dle_id": str(row.dle_id),
            "local_path": dle.local_path,
            "destination_rel_path": row.destination_rel_path,
            "root_plan_run_id": int(row.root_plan_run_id),
            "serial": dle.serial,
            "event_dir": Path(dle.local_path or "").name,
            "attempts": int(row.attempts or 0),
            "max_event_bytes": max_event_bytes(),
        })
    return tasks


def record_agent_supply_receipt(
    db: Session,
    *,
    supply_id: int,
    host_id: str,
    dle_id: str,
    destination_rel_path: str,
    state: str,
    checksum: Optional[str],
    size_bytes: Optional[int],
    attempts: int,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """控制面重读目的目录哈希后才置 VERIFIED；禁改写终态。"""
    sweep_supply_timeouts(db)
    row = facts.get_compat_rerun_supply(db, supply_id=supply_id, for_update=True)
    if row is None:
        raise CompatRerunSupplyError(404, "supply not found", code="SUPPLY_NOT_FOUND")
    if row.executor_host_id != host_id:
        raise CompatRerunSupplyError(409, "receipt host mismatch", code="SUPPLY_HOST_MISMATCH")
    if str(row.dle_id) != str(dle_id):
        raise CompatRerunSupplyError(409, "receipt dle mismatch", code="SUPPLY_DLE_MISMATCH")
    if row.destination_rel_path != destination_rel_path:
        raise CompatRerunSupplyError(409, "receipt path mismatch", code="SUPPLY_PATH_MISMATCH")

    if row.state == facts.SUPPLY_STATE_VERIFIED:
        if state == facts.SUPPLY_STATE_VERIFIED and checksum == row.checksum:
            return _supply_public(row)
        raise CompatRerunSupplyError(409, "supply already verified", code="SUPPLY_TERMINAL_VERIFIED")
    if row.state == facts.SUPPLY_STATE_FAILED:
        if state == facts.SUPPLY_STATE_FAILED:
            return _supply_public(row)
        raise CompatRerunSupplyError(409, "supply already failed", code="SUPPLY_TERMINAL_FAILED")

    rerun = facts.get_compat_rerun(db, rerun_id=int(row.compat_rerun_id))
    if rerun is None:
        raise CompatRerunSupplyError(404, "compat rerun missing", code="SUPPLY_RERUN_NOT_FOUND")
    if rerun.status == facts.COMPAT_RERUN_STATUS_COMPLETED:
        raise CompatRerunSupplyError(
            409, "compat rerun COMPLETED; supply immutable", code="SUPPLY_COMPLETED_IMMUTABLE",
        )

    dle = facts.get_device_log_event(db, dle_id=row.dle_id)
    if dle is None:
        raise CompatRerunSupplyError(404, "dle missing", code="SUPPLY_DLE_MISSING")
    if str(dle.state or "").upper() == "PRUNED":
        facts.update_compat_rerun_supply_state(
            db, row=row, state=facts.SUPPLY_STATE_FAILED,
            attempts=max(int(attempts), 1), failure_reason=_REASON_PRUNED,
        )
        return {**_supply_public(row), "error": "SUPPLY_PRUNED"}

    protected = facts.list_material_protected_run_ids(db, run_ids=[int(row.plan_run_id)])
    if int(row.plan_run_id) not in protected:
        facts.update_compat_rerun_supply_state(
            db, row=row, state=facts.SUPPLY_STATE_FAILED,
            attempts=max(int(attempts), 1), failure_reason=_REASON_OUTSIDE_I4,
        )
        return {**_supply_public(row), "error": "SUPPLY_OUTSIDE_I4"}

    now = _utcnow()
    if state == facts.SUPPLY_STATE_RETRYING:
        facts.update_compat_rerun_supply_state(
            db, row=row, state=facts.SUPPLY_STATE_RETRYING,
            attempts=max(int(attempts), 0),
            next_attempt_at=_retry_at(now, max(int(attempts), 1)),
            now=now,
        )
        return _supply_public(row)
    if state == facts.SUPPLY_STATE_FAILED:
        if int(attempts) < MAX_ATTEMPTS and (reason or "") not in _TERMINAL_REASONS:
            raise CompatRerunSupplyError(
                409, "terminal failure requires exhausted attempts", code="SUPPLY_TERMINAL_TOO_EARLY",
            )
        facts.update_compat_rerun_supply_state(
            db, row=row, state=facts.SUPPLY_STATE_FAILED,
            attempts=max(int(attempts), 1),
            failure_reason=(reason or "agent_failed")[:64],
            now=now,
        )
        return _supply_public(row)
    if state != facts.SUPPLY_STATE_VERIFIED:
        raise CompatRerunSupplyError(400, f"invalid receipt state: {state!r}", code="SUPPLY_STATE_INVALID")

    nfs_root = resolve_shared_storage_root()
    if not nfs_root:
        raise CompatRerunSupplyError(503, "shared storage root is not configured", code="SUPPLY_NO_STORAGE")
    try:
        destination = resolve_supply_destination(
            row.destination_rel_path or "",
            nfs_root=nfs_root,
            plan_run_id=int(row.plan_run_id),
            platform=row.platform,
            compat_rerun_id=int(row.compat_rerun_id),
            must_exist=True,
        )
    except CompatRerunSupplyError:
        next_attempts = max(int(row.attempts or 0), int(attempts or 0), 1)
        if next_attempts >= MAX_ATTEMPTS:
            facts.update_compat_rerun_supply_state(
                db, row=row, state=facts.SUPPLY_STATE_FAILED,
                attempts=next_attempts, failure_reason="path_invalid", now=now,
            )
        else:
            facts.update_compat_rerun_supply_state(
                db, row=row, state=facts.SUPPLY_STATE_RETRYING,
                attempts=next_attempts,
                next_attempt_at=_retry_at(now, next_attempts),
                now=now,
            )
        return {**_supply_public(row), "error": "SUPPLY_PATH_INVALID"}

    actual_checksum, actual_size = dir_sha256_and_size(destination)
    if actual_size > max_event_bytes():
        facts.update_compat_rerun_supply_state(
            db, row=row, state=facts.SUPPLY_STATE_FAILED,
            attempts=max(int(attempts), 1), failure_reason=_REASON_OVERSIZE, now=now,
        )
        return {**_supply_public(row), "error": "SUPPLY_EVENT_TOO_LARGE"}
    if checksum != actual_checksum or size_bytes is None or int(size_bytes) != actual_size:
        next_attempts = max(int(row.attempts or 0), int(attempts or 0), 1)
        if next_attempts >= MAX_ATTEMPTS:
            facts.update_compat_rerun_supply_state(
                db, row=row, state=facts.SUPPLY_STATE_FAILED,
                attempts=next_attempts, failure_reason=_REASON_HASH_MISMATCH, now=now,
            )
        else:
            facts.update_compat_rerun_supply_state(
                db, row=row, state=facts.SUPPLY_STATE_RETRYING,
                attempts=next_attempts,
                next_attempt_at=_retry_at(now, next_attempts),
                now=now,
            )
        return {
            **_supply_public(row),
            "error": "SUPPLY_HASH_MISMATCH",
            "message": f"claimed={checksum} actual={actual_checksum}",
        }

    facts.update_compat_rerun_supply_state(
        db, row=row, state=facts.SUPPLY_STATE_VERIFIED,
        attempts=max(int(attempts or 0), 1),
        checksum=actual_checksum, size_bytes=actual_size, now=now,
    )
    return _supply_public(row)
