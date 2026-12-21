"""统一升级门禁：活跃 Job 拒绝 / abort 排空 / 维护窗口持有（#1249）。

Why: ADR-0021 D7/D8 的「先排空再升级」协议此前只完整实现在 UI 热更新路由里；
Ansible `update_agent.yml` 直接 rsync + 重启（无门禁、无 abort、不持窗口），
`batch_hot_update.py --direct` 也没有 abort 能力。维护窗口
（`host.maintenance_until`）是唯一能同时挡住派发与 claim 的互斥面（#960），
本模块把门禁与窗口收敛成一处实现，各入口共用：

    gate = begin_host_upgrade(db, host_id, holder=..., abort_running_jobs=...)
    try:
        ... rsync / restart ...
    finally:
        end_host_upgrade(db, host_id, gate["holder"])

异常只表达拒绝原因（不掺 HTTP 语义），由路由 / CLI / playbook 各自映射；
窗口释放失败靠 TTL 过期兜底（host_maintenance 既有设计）。
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.core import database as _core_database
from backend.models.enums import JobStatus
from backend.models.host import Host
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan_run import PlanRun
from backend.services.plan_run_context import abort_pending_job_ids
from backend.services.host_maintenance import (
    HostMaintenanceConflict,
    acquire_maintenance_window,
    release_maintenance_window,
    renew_maintenance_window,
    start_maintenance_lease_keeper,
)
from backend.services.plan_run_abort import abort_jobs_for_host
from backend.services.plan_run_devices import project_job_finishing
from backend.services.plan_run_read_common import aware, iso as _iso_utc
from backend.services.run_console import RunConsole

logger = logging.getLogger(__name__)

# 与 plan_dispatcher_sync.ACTIVE_JOB_STATUSES 保持一致：UNKNOWN grace 期内
# 作业仍可能恢复（UNKNOWN→RUNNING），升级门禁视为活跃（#134）。
ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.RUNNING.value,
    JobStatus.UNKNOWN.value,
)

# 排空轮询参数沿用既有 UI 热更新 env 名，迁移期不改行为（#1249）。
ABORT_POLL_TIMEOUT_SECONDS = float(
    os.getenv("HOT_UPDATE_ABORT_POLL_TIMEOUT_SECONDS", "45")
)
ABORT_POLL_INTERVAL_SECONDS = float(
    os.getenv("HOT_UPDATE_ABORT_POLL_INTERVAL_SECONDS", "1.0")
)


class HostUpgradeGateError(RuntimeError):
    """升级门禁拒绝基类；``code`` 供各入口映射状态码/退出原因。"""

    code = "UPGRADE_GATE_ERROR"

    def __init__(self, message: str, *, detail: Optional[dict] = None) -> None:
        super().__init__(message)
        self.detail = detail or {}


class HostNotFoundError(HostUpgradeGateError):
    code = "HOST_NOT_FOUND"


class HostRetiredError(HostUpgradeGateError):
    """ADR-0038 D5：退役主机拒绝执行/配置类动作（热更新/升级门禁/安装/批量）。

    UI 热更新、批量脚本 --direct、Agent 升级门禁三条入口共用本门禁，
    因此在这里收口即三处同时生效；拒绝不占用维护窗口（在拿窗口之前抛出）。
    """

    code = "HOST_RETIRED"


class HostHasActiveJobsError(HostUpgradeGateError):
    code = "HOST_HAS_ACTIVE_JOBS"

    def __init__(self, active_jobs: list[dict]) -> None:
        super().__init__(
            f"Host has {len(active_jobs)} active job(s) and abort was not requested",
            detail={"active_jobs": active_jobs},
        )
        self.active_jobs = active_jobs


class HostHasActiveManualNetworkSessionError(HostUpgradeGateError):
    """未释放 source="manual"/"device" 设备供网会话阻塞改写配置或重启 Agent（ADR-0071 §4.2）。"""

    code = "HOST_HAS_ACTIVE_NETWORK_SESSIONS"

    def __init__(self, active_sessions: list[dict]) -> None:
        super().__init__(
            f"Host has {len(active_sessions)} unreleased manual/device network session(s)",
            detail={"active_sessions": active_sessions},
        )
        self.active_sessions = active_sessions


class HostAbortPendingError(HostUpgradeGateError):
    """所有活跃 Job 都已在 abort 收口中，等 reaper 收割完再重试。"""

    code = "HOST_ABORT_PENDING"

    def __init__(
        self,
        active_jobs: list[dict],
        retry_after_seconds: int,
        *,
        finishing_kind: Optional[str] = None,
        finishing_deadline_at: Optional[str] = None,
        suggested_retry_window_seconds: Optional[int] = None,
    ) -> None:
        detail = {
            "active_jobs": active_jobs,
            "retry_after_seconds": retry_after_seconds,
        }
        if finishing_kind is not None:
            detail["finishing_kind"] = finishing_kind
        if finishing_deadline_at is not None:
            detail["finishing_deadline_at"] = finishing_deadline_at
        if suggested_retry_window_seconds is not None:
            detail["suggested_retry_window_seconds"] = suggested_retry_window_seconds
        super().__init__(
            f"Abort is still draining for {len(active_jobs)} job(s)",
            detail=detail,
        )
        self.active_jobs = active_jobs
        self.retry_after_seconds = retry_after_seconds
        self.finishing_kind = finishing_kind
        self.finishing_deadline_at = finishing_deadline_at
        self.suggested_retry_window_seconds = suggested_retry_window_seconds


class HostAbortDrainTimeoutError(HostUpgradeGateError):
    code = "ABORT_DRAIN_TIMEOUT"

    def __init__(
        self,
        lingering_jobs: list[int],
        abort_summary: Optional[dict],
        *,
        finishing_kind: Optional[str] = None,
        finishing_deadline_at: Optional[str] = None,
        suggested_retry_window_seconds: Optional[int] = None,
    ) -> None:
        # abort_summary 携带 finishing_*，以便既有 HTTP 映射（只转发
        # lingering_jobs + abort_summary）仍能透出 D4.16 字段。
        enriched_summary = dict(abort_summary or {})
        if finishing_kind is not None:
            enriched_summary["finishing_kind"] = finishing_kind
        if finishing_deadline_at is not None:
            enriched_summary["finishing_deadline_at"] = finishing_deadline_at
        if suggested_retry_window_seconds is not None:
            enriched_summary["suggested_retry_window_seconds"] = (
                suggested_retry_window_seconds
            )
        detail = {
            "lingering_jobs": lingering_jobs,
            "abort_summary": enriched_summary,
            "finishing_kind": finishing_kind,
            "finishing_deadline_at": finishing_deadline_at,
            "suggested_retry_window_seconds": suggested_retry_window_seconds,
        }
        super().__init__(
            f"{len(lingering_jobs)} job(s) did not reach a terminal state "
            "after abort",
            detail=detail,
        )
        self.lingering_jobs = lingering_jobs
        self.abort_summary = enriched_summary
        self.finishing_kind = finishing_kind
        self.finishing_deadline_at = finishing_deadline_at
        self.suggested_retry_window_seconds = suggested_retry_window_seconds


def _drain_timeout_finishing_hint(
    db: Session,
    host_id: str,
    lingering_job_ids: list[int],
) -> dict[str, Any]:
    """汇总排空超时主体的 finishing_kind / 最近 deadline / 建议重试窗（D4.16）。"""
    if not lingering_job_ids:
        return {
            "finishing_kind": None,
            "finishing_deadline_at": None,
            "suggested_retry_window_seconds": int(ABORT_POLL_TIMEOUT_SECONDS),
        }
    rows = (
        db.query(JobInstance)
        .filter(JobInstance.id.in_(lingering_job_ids))
        .all()
    )
    pr_ids = {j.plan_run_id for j in rows if j.plan_run_id is not None}
    pr_map = {
        pr.id: pr
        for pr in db.query(PlanRun).filter(PlanRun.id.in_(pr_ids)).all()
    } if pr_ids else {}
    now = datetime.now(timezone.utc)
    host_row = db.get(Host, host_id) if host_id else None
    host_status = host_row.status if host_row is not None else None
    host_hb = aware(host_row.last_heartbeat) if host_row is not None else None
    projections: list[Any] = []
    for job in rows:
        pr = pr_map.get(job.plan_run_id)
        proj = project_job_finishing(
            job,
            now=now,
            db=db,
            run_context=pr.run_context if pr is not None else None,
            host_status=host_status,
            host_last_heartbeat=host_hb,
        )
        if proj is None:
            continue
        projections.append(proj)
    # B4：finishing_kind 必须与所报 finishing_deadline_at 来自同一最紧截止 Job。
    with_deadline = [p for p in projections if p.deadline_at is not None]
    if with_deadline:
        chosen = min(with_deadline, key=lambda p: p.deadline_at)
        nearest = chosen.deadline_at
        kind = chosen.kind
    elif projections:
        nearest = None
        kind = projections[0].kind
    else:
        nearest = None
        kind = None
    if nearest is not None:
        retry_after = max(
            1,
            int((nearest - now).total_seconds()) + 1,
        )
    else:
        retry_after = int(ABORT_POLL_TIMEOUT_SECONDS)
    return {
        "finishing_kind": kind,
        "finishing_deadline_at": (
            _iso_utc(nearest) if nearest is not None else None
        ),
        "suggested_retry_window_seconds": retry_after,
    }


UNRELEASED_NETWORK_SESSION_STATUSES = (
    "RESERVED",
    "PROVISIONING",
    "ACTIVE",
    "RELEASING",
    "RELEASE_FAILED",
)
MANUAL_BLOCKING_SESSION_SOURCES = ("manual", "device")
_UNRELEASED_NETWORK_SESSION_STATUSES = UNRELEASED_NETWORK_SESSION_STATUSES
_MANUAL_BLOCKING_SESSION_SOURCES = MANUAL_BLOCKING_SESSION_SOURCES


def active_manual_network_sessions_for_host(
    db: Session,
    host_id: str,
) -> list[dict[str, Any]]:
    """查询主机上未释放的手动/设备级供网会话（ADR-0071 §4.2）。"""
    rows = (
        db.query(DeviceNetworkSession)
        .filter(
            DeviceNetworkSession.host_id == host_id,
            DeviceNetworkSession.source.in_(_MANUAL_BLOCKING_SESSION_SOURCES),
            DeviceNetworkSession.status.in_(_UNRELEASED_NETWORK_SESSION_STATUSES),
        )
        .order_by(DeviceNetworkSession.id)
        .all()
    )
    return [
        {
            "id": sess.id,
            "device_id": sess.device_id,
            "resource_type": sess.resource_type,
            "source": sess.source,
            "status": sess.status,
            "egress": sess.egress,
        }
        for sess in rows
    ]


def active_unreleased_network_sessions_for_host(
    db: Session,
    host_id: str,
) -> list[dict[str, Any]]:
    """查询主机上全部未释放的受管供网会话（含任务源残留 RELEASING/RELEASE_FAILED，ADR-0071 v1.1 §4.2）。"""
    rows = (
        db.query(DeviceNetworkSession)
        .filter(
            DeviceNetworkSession.host_id == host_id,
            DeviceNetworkSession.status.in_(_UNRELEASED_NETWORK_SESSION_STATUSES),
        )
        .order_by(DeviceNetworkSession.id)
        .all()
    )
    return [
        {
            "id": sess.id,
            "device_id": sess.device_id,
            "resource_type": sess.resource_type,
            "source": sess.source,
            "status": sess.status,
            "egress": sess.egress,
        }
        for sess in rows
    ]


def renew_host_upgrade_window(
    db: Session,
    host_id: str,
    holder: str,
    ttl_seconds: Optional[int] = None,
) -> bool:
    """续期当前 holder 持有的升级维护窗口（B17-U1 / ADR-0071 §2.2）。"""
    return renew_maintenance_window(db, host_id, holder, ttl_seconds=ttl_seconds)


def session_factory_for_db(db: Session) -> Callable[[], Session]:
    """返回与当前请求/会话同源的独立 ``Session`` 工厂，供后台 keeper 线程安全续期。

    兼容缺少 ``get_bind`` 方法的轻量测试替身（如 ``_FakeDB``），回退到当前模块 ``SessionLocal``。
    """
    get_bind = getattr(db, "get_bind", None)
    bind = get_bind() if callable(get_bind) else None
    if isinstance(bind, Engine):
        return lambda: Session(bind, expire_on_commit=False)
    return lambda: _core_database.SessionLocal()


@contextmanager
def hold_upgrade_gate_lease(
    db: Session,
    host_id: str,
    holder: str,
    *,
    session_factory: Optional[Callable[[], Session]] = None,
    ttl_seconds: Optional[int] = None,
    interval_seconds: Optional[float] = None,
) -> Iterator[Any]:
    """在同步远端升级/脚本热更新期间持续续期并在结束时释放维护窗口（B17-U1 / ADR-0071 §2.2）。

    若运行期间续期确认失锁（``lease_lost``）或达到续期上限（``limit_reached``），
    退出上下文时 fail-closed 抛出 ``HostMaintenanceConflict``，禁止同步入口上报成功。
    """
    factory = session_factory or session_factory_for_db(db)
    keeper = start_maintenance_lease_keeper(
        host_id=host_id,
        holder=holder,
        session_factory=factory,
        ttl_seconds=ttl_seconds,
        interval_seconds=interval_seconds,
    )
    body_exc: Optional[BaseException] = None
    try:
        yield keeper
    except BaseException as exc:
        body_exc = exc
        raise
    finally:
        try:
            keeper.stop()
        finally:
            try:
                db.expire_all()
            except Exception:
                pass
            end_host_upgrade(db, host_id, holder)
    if body_exc is None and (keeper.lease_lost or keeper.limit_reached):
        raise HostMaintenanceConflict(
            f"host {host_id} maintenance window lease lost during operation "
            f"(holder={holder}, lease_lost={keeper.lease_lost}, "
            f"limit_reached={keeper.limit_reached})"
        )


def _sync_run_terminal_status(run: Any, exc: Optional[BaseException]) -> None:
    """在 ``on_after_release`` 落库审计前合并异常降级与清理期迟到的 ``cancel_requested``。"""
    if run is None or not hasattr(run, "status"):
        return
    err_msg = f"on_complete_failed: {type(exc).__name__}: {exc}"[:500] if exc is not None else None

    def _apply() -> None:
        if exc is not None:
            if getattr(run, "status", None) == "SUCCESS":
                run.status = "FAILED"
            if err_msg and not getattr(run, "error", None):
                try:
                    run.error = err_msg
                except Exception:
                    pass
        elif getattr(run, "cancel_requested", False) and getattr(run, "status", None) == "SUCCESS":
            run.status = "CANCELED"

    lock = getattr(run, "_lock", None)
    if lock is not None:
        with lock:
            _apply()
    else:
        _apply()


def wrap_runconsole_with_upgrade_gate(
    host_id: str,
    gate_holder: Optional[str],
    on_complete: Callable[[Any], None],
    *,
    session_factory: Callable[[], Session],
    ttl_seconds: Optional[int] = None,
    interval_seconds: Optional[float] = None,
    max_duration_seconds: Optional[float] = None,
    on_limit: Optional[Callable[[], None]] = None,
    on_after_release: Optional[Callable[[Any], None]] = None,
) -> tuple[Callable[[Any], None], Callable[[], None]]:
    """绑定异步 RunConsole 回调与维护窗口续期/终态释锁（B17-U1 / ADR-0071 §2.2）。

    返回 ``(wrapped_on_complete, abort_on_start_failure)``：
    - 运行期间与 ``on_complete``（清理/回滚）期间均由 ``MaintenanceWindowLeaseKeeper`` 周期续期
      （即使触及软上限通知 ``on_limit`` 仍持续保活至清理结束）；
    - 仅在 ``on_complete`` 完成后才停 keeper 并释放同一 ``holder``；
    - 释锁后先合并清理期 ``cancel_requested`` 与释锁/失锁/回调异常到 ``run.status``，再执行
      ``on_after_release`` 持久化审计与清活跃记录，最后向上传播给 ``RunConsole._finalize``；
    - 启动失败时停止续期并尽力释放同一 ``holder``。
    """
    if not gate_holder:
        def _plain_complete(run: Any) -> None:
            on_complete_exc: Optional[BaseException] = None
            try:
                on_complete(run)
            except BaseException as exc:
                on_complete_exc = exc
            _sync_run_terminal_status(run, on_complete_exc)
            if on_after_release is not None:
                on_after_release(run)
            if on_complete_exc is not None:
                raise on_complete_exc

        return _plain_complete, (lambda: None)

    keeper_kwargs: dict[str, Any] = {
        "host_id": host_id,
        "holder": gate_holder,
        "session_factory": session_factory,
        "ttl_seconds": ttl_seconds,
        "interval_seconds": interval_seconds,
        "on_limit": on_limit,
    }
    if max_duration_seconds is not None:
        keeper_kwargs["max_duration_seconds"] = max_duration_seconds
    keeper = start_maintenance_lease_keeper(**keeper_kwargs)

    def _release_holder(*, raise_on_error: bool) -> None:
        close_db: Optional[Session] = None
        try:
            close_db = session_factory()
            end_host_upgrade(close_db, host_id, gate_holder)
        except Exception:
            logger.warning(
                "runconsole_upgrade_gate_release_failed host=%s holder=%s",
                host_id,
                gate_holder,
                exc_info=True,
            )
            if close_db is not None:
                try:
                    close_db.rollback()
                except Exception:
                    pass
            if raise_on_error:
                raise
        finally:
            if close_db is not None:
                try:
                    close_db.close()
                except Exception:
                    pass

    def _wrapped_on_complete(run: Any) -> None:
        on_complete_exc: Optional[BaseException] = None
        release_exc: Optional[BaseException] = None
        try:
            try:
                on_complete(run)
            except BaseException as exc:
                on_complete_exc = exc
        finally:
            try:
                keeper.stop()
            finally:
                try:
                    _release_holder(raise_on_error=True)
                except BaseException as exc:
                    release_exc = exc

        lease_exc: Optional[BaseException] = None
        if keeper.limit_reached or keeper.lease_lost:
            lease_exc = RuntimeError(
                f"maintenance window lease interrupted host={host_id} holder={gate_holder}"
            )
        combined_exc = on_complete_exc or release_exc or lease_exc
        _sync_run_terminal_status(run, combined_exc)
        if on_after_release is not None:
            on_after_release(run)
        if combined_exc is not None:
            raise combined_exc

    def _abort_on_start_failure() -> None:
        keeper.stop()
        _release_holder(raise_on_error=False)

    return _wrapped_on_complete, _abort_on_start_failure


def active_runconsole_id(
    lock: Any,
    mapping: dict[str, str],
    host_id: str,
) -> Optional[str]:
    """返回宿主机当前活动 ``console_run_id``，并在读取时剔除已终态记录。"""
    with lock:
        cid = mapping.get(host_id)
        if cid is not None:
            st = RunConsole.instance().status(cid)
            if st is not None and st.get("status") in ("SUCCESS", "FAILED", "CANCELED"):
                mapping.pop(host_id, None)
                return None
        return cid


def register_active_runconsole_if_running(
    lock: Any,
    mapping: dict[str, str],
    host_id: str,
    console_run_id: str,
    completed_event: Any,
) -> None:
    """仅在任务尚未进入完成回调或终态时登记活跃运行，防快速退出反序滞留 409。"""
    with lock:
        if completed_event.is_set():
            return
        st = RunConsole.instance().status(console_run_id)
        if st is not None and st.get("status") in ("SUCCESS", "FAILED", "CANCELED"):
            return
        mapping[host_id] = console_run_id


def active_jobs_for_host(db: Session, host_id: str) -> list[JobInstance]:
    return (
        db.query(JobInstance)
        .filter(
            JobInstance.host_id == host_id,
            JobInstance.status.in_(ACTIVE_JOB_STATUSES),
        )
        .order_by(JobInstance.id)
        .all()
    )


def _abort_pending_ids(db: Session, rows: list[JobInstance]) -> set[int]:
    """返回**在窗**的 abort 请求覆盖到的 Job id 集合（主体感知，#2270）。

    旧判据是「run_context 里存在 ``abort_requested`` 键」——host 级 abort 不写 run 级
    时钟（ADR-0043 D1），于是同 run 的**旁主机**也被算作待中止：热更新门禁对它们永久
    409，而 reaper 按主体语义永远不会回收那些 job（不是变慢，是永不收敛）。
    """
    pr_ids = {j.plan_run_id for j in rows if j.plan_run_id is not None}
    if not pr_ids:
        return set()
    pr_map = {
        pr.id: pr
        for pr in db.query(PlanRun).filter(PlanRun.id.in_(pr_ids)).all()
    }
    pending: set[int] = set()
    for job in rows:
        pr = pr_map.get(job.plan_run_id)
        if pr is None:
            continue
        pending |= abort_pending_job_ids(pr.run_context, [(job.id, job.host_id)])
    return pending


def _abort_pending_retry_after(
    db: Session, rows: list[JobInstance], pending_ids: set[int]
) -> int:
    """按最晚 abort 的 Job 剩余 grace 估算重试秒数（与 UI 热更新一致）。"""
    from backend.core.settings.scheduler import get_scheduler_settings
    from backend.scheduler.device_lease_reconciler import (
        _ABORT_REAPER_GRACE_SECONDS,
        _host_abort_clock_at,
    )

    pr_ids = {j.plan_run_id for j in rows if j.id in pending_ids and j.plan_run_id}
    pr_map = (
        {pr.id: pr for pr in db.query(PlanRun).filter(PlanRun.id.in_(pr_ids)).all()}
        if pr_ids
        else {}
    )
    max_remaining = 0.0
    now = datetime.now(timezone.utc)
    for job in rows:
        if job.id not in pending_ids:
            continue
        pr = pr_map.get(job.plan_run_id)
        if pr is None or not isinstance(pr.run_context, dict):
            continue
        # ADR-0043 D1：host 级 abort 的时钟在 `abort_requested_hosts[host_id]`，
        # run 级 `at` 只由 run 级 abort 写入——按 host 取才反映**该主机**的剩余
        # grace；取不到（纯 run 级 abort / 历史数据）再退回 run 级 `at`（D4）。
        at_str = (
            _host_abort_clock_at(pr, job.host_id)
            or pr.run_context.get("abort_requested", {}).get("at", "")
        )
        if not at_str:
            continue
        try:
            at_dt = datetime.fromisoformat(str(at_str).replace("Z", "+00:00"))
            elapsed = (now - at_dt).total_seconds()
        except (ValueError, TypeError):
            continue
        max_remaining = max(
            max_remaining, max(0.0, _ABORT_REAPER_GRACE_SECONDS - elapsed)
        )
    return int(max_remaining + get_scheduler_settings().reconciler_interval_seconds)


def wait_until_no_active_jobs(
    db: Session,
    host_id: str,
    *,
    timeout_seconds: Optional[float] = None,
    poll_interval_seconds: Optional[float] = None,
) -> tuple[bool, list[int]]:
    """轮询到该主机零活跃 Job 或超时；返回 (ok, lingering_job_ids)。"""
    timeout = (
        ABORT_POLL_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    )
    interval = (
        ABORT_POLL_INTERVAL_SECONDS
        if poll_interval_seconds is None
        else poll_interval_seconds
    )
    deadline = time.monotonic() + timeout
    while True:
        db.expire_all()
        lingering = [
            j.id for j in active_jobs_for_host(db, host_id)
        ]
        if not lingering:
            return True, []
        if time.monotonic() >= deadline:
            return False, lingering
        time.sleep(interval)


def begin_host_upgrade(
    db: Session,
    host_id: str,
    *,
    holder: str,
    abort_running_jobs: bool = False,
    abort_reason: str = "aborted_for_host_update",
    triggered_by: str = "upgrade_gate",
    audit_user_id: Optional[int] = None,
    audit_username: Optional[str] = None,
    drain_timeout_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """通过门禁并持有维护窗口；拒绝原因以异常抛出。

    成功返回：host_id / holder / expires_at / active_jobs（升级前快照）/
    aborted_summary（未走 abort 时为 None）。
    """
    host = db.get(Host, host_id)
    if host is None:
        raise HostNotFoundError(f"host {host_id} not found")

    # ADR-0038 D5：退役主机拒绝执行/配置类动作（含热更新/安装/升级门禁/批量）。
    # 放在持有维护窗口之前——拒绝路径不得占用窗口（与活跃 Job 拒绝同一约定）。
    if host.retired_at is not None:
        raise HostRetiredError(f"host {host_id} is retired")

    if not acquire_maintenance_window(db, host_id, holder, verify_stale_holder=True):
        db.rollback()
        raise HostMaintenanceConflict(
            f"host {host_id} already in maintenance window"
        )

    try:
        rows = active_jobs_for_host(db, host_id)
        pending_ids = _abort_pending_ids(db, rows)
        active_summary = [
            {
                "id": job.id,
                "plan_run_id": job.plan_run_id,
                "plan_id": job.plan_id,
                "device_id": job.device_id,
                "status": job.status,
                "abort_pending": job.id in pending_ids,
            }
            for job in rows
        ]
        aborted_summary: Optional[dict] = None

        # ADR-0071 §4.2–§4.3：先核查阻塞性 source="manual"/"device" 未释放供网会话，
        # 存在即直接拒绝（包括 abort_running_jobs=True 时也不得无谓中止在跑 Job）。
        active_manual_sessions = active_manual_network_sessions_for_host(db, host_id)
        if active_manual_sessions:
            raise HostHasActiveManualNetworkSessionError(active_manual_sessions)

        if active_summary:
            if not abort_running_jobs:
                if len(pending_ids) == len(active_summary):
                    pending_hint = _drain_timeout_finishing_hint(
                        db, host_id, [int(j["id"]) for j in active_summary],
                    )
                    raise HostAbortPendingError(
                        active_summary,
                        _abort_pending_retry_after(db, rows, pending_ids),
                        finishing_kind=pending_hint.get("finishing_kind"),
                        finishing_deadline_at=pending_hint.get(
                            "finishing_deadline_at",
                        ),
                        suggested_retry_window_seconds=pending_hint.get(
                            "suggested_retry_window_seconds",
                        ),
                    )
                raise HostHasActiveJobsError(active_summary)

            aborted_summary = abort_jobs_for_host(
                host_id,
                db=db,
                reason=abort_reason,
                triggered_by=triggered_by,
                audit_user_id=audit_user_id,
                audit_username=audit_username,
            )
            logger.info(
                "upgrade_gate_abort_initiated host=%s holder=%s plan_runs=%s jobs=%s",
                host_id,
                holder,
                aborted_summary["plan_runs"],
                aborted_summary["aborted_jobs"],
            )
            ok_drained, lingering = wait_until_no_active_jobs(
                db, host_id, timeout_seconds=drain_timeout_seconds
            )
            if not ok_drained:
                hint = _drain_timeout_finishing_hint(db, host_id, lingering)
                raise HostAbortDrainTimeoutError(
                    lingering,
                    aborted_summary,
                    finishing_kind=hint.get("finishing_kind"),
                    finishing_deadline_at=hint.get("finishing_deadline_at"),
                    suggested_retry_window_seconds=hint.get(
                        "suggested_retry_window_seconds"
                    ),
                )

        # 活跃 Job 已确认归零（或已排空）后，再复核控制面全源未释放供网会话（含 source="job"
        # 尚未收口的 ACTIVE/RELEASING/RELEASE_FAILED 会话），禁止在控制面未结清时改写主机配置或停桥。
        unreleased_sessions = active_unreleased_network_sessions_for_host(db, host_id)
        if unreleased_sessions:
            raise HostHasActiveManualNetworkSessionError(unreleased_sessions)

        expires_at = host.maintenance_until
        logger.info(
            "upgrade_gate_acquired host=%s holder=%s abort_running_jobs=%s "
            "active_before=%d aborted_jobs=%s expires_at=%s",
            host_id,
            holder,
            abort_running_jobs,
            len(active_summary),
            aborted_summary["aborted_jobs"] if aborted_summary else [],
            expires_at.isoformat() if expires_at else None,
        )
        return {
            "host_id": host_id,
            "holder": holder,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "active_jobs": active_summary,
            "aborted_summary": aborted_summary,
        }
    except BaseException:
        try:
            db.rollback()
            release_maintenance_window(db, host_id, holder)
        except Exception:
            logger.exception("upgrade_gate_rejection_release_failed host=%s holder=%s", host_id, holder)
        raise


def end_host_upgrade(db: Session, host_id: str, holder: str) -> None:
    """释放维护窗口（只在 holder 匹配时生效，见 host_maintenance）。"""
    release_maintenance_window(db, host_id, holder)
    logger.info("upgrade_gate_released host=%s holder=%s", host_id, holder)
