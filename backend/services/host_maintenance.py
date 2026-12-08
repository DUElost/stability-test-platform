"""主机维护窗口（#960 · R04-F17）。

Why: 热更新只做「发起前一次」的活跃 Job 检查（409 / abort drain / 前端预检），
     检查结束到上传、rsync、重启之间是**无互斥的窗口** —— 期间仍可新派发或
     claim 到该主机，重启会打断刚派下去的作业；并发热更新还共用固定远端 tar
     路径会互相覆盖。本模块给这个窗口一个持久互斥：窗口内派发与 claim 都跳过
     该主机（plan_dispatcher_sync / agent_api claim 两侧都查）。

How to apply: 窗口只存「截止时刻 + 持有者」（host.maintenance_until /
     maintenance_holder）—— 持有进程崩溃时窗口到点自然失效，不需要对账清扫，
     也不会把主机永久钉在维护态；持有者用于并发热更新互相识别（已有非过期
     窗口即拒绝，无论持有者是谁）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.host import Host, HostCapabilityPolicy

logger = logging.getLogger(__name__)

# 窗口上限：热更新（建包 + 上传 + rsync + 重启 + 依赖安装）实测分钟级，15 min
# 是宽松上限 —— 只用于给崩溃进程兜底，正常路径由 finally 主动释放。
DEFAULT_TTL_SECONDS = 900
_MAX_TTL_SECONDS = 3600
_LIMIT_HANDOFF_GRACE_SECONDS = 15


class HostMaintenanceConflict(RuntimeError):
    """该主机已在维护窗口中（并发热更新 / 上一次窗口未释放）。"""


def _ttl() -> int:
    raw = os.getenv("STP_HOST_MAINTENANCE_TTL_SECONDS", "")
    try:
        value = int(raw) if raw else DEFAULT_TTL_SECONDS
    except ValueError:
        value = DEFAULT_TTL_SECONDS
    return max(1, min(value, _MAX_TTL_SECONDS))


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def in_maintenance_window(
    maintenance_until: Optional[datetime], now: Optional[datetime] = None,
) -> bool:
    """截止时刻是否仍在未来（NULL 或已过期 = 无窗口）。

    派发与 claim 侧共用这一个判据：过期窗口等同无窗口，进程崩溃无需清扫。
    """
    until = _as_utc(maintenance_until)
    if until is None:
        return False
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    return until > now_utc


def _mark_in_progress_policies_pending_verify(
    db: Session,
    host_id: str,
    *,
    reason: str,
) -> None:
    """将因崩溃/重启/异常退出遗留的 ``in_progress`` 策略标为待核验（B17-U1 / ADR-0071 §2.2）。"""
    in_progress_policies = (
        db.execute(
            select(HostCapabilityPolicy)
            .where(
                HostCapabilityPolicy.host_id == host_id,
                HostCapabilityPolicy.convergence_stage == "in_progress",
            )
            .with_for_update()
        )
        .scalars()
        .all()
    )
    if not in_progress_policies:
        return
    now_utc = datetime.now(timezone.utc)
    truncated_reason = reason[:500]
    for pol in in_progress_policies:
        pol.convergence_stage = "pending_verify"
        pol.last_error = truncated_reason
        pol.updated_at = now_utc


def acquire_maintenance_window(
    db: Session, host_id: str, holder: str, ttl_seconds: Optional[int] = None,
) -> bool:
    """占用窗口；已被占用（未过期）返回 False。占用成功后立即提交。

    提交是必须的：热更新本身是分钟级同步操作，未提交的窗口对其他进程不可见，
    等于没有互斥。若前任 holder 窗口已过期仍残留未清理标识，先将其未收敛的
    ``in_progress`` 策略标为 ``pending_verify`` 后再接管（ADR-0071 §2.2）。
    """
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None:
        return False
    if in_maintenance_window(row.maintenance_until):
        logger.warning(
            "host_maintenance_conflict host=%s holder=%s existing_holder=%s",
            host_id, holder, row.maintenance_holder,
        )
        return False
    if row.maintenance_holder:
        stale_holder = row.maintenance_holder
        _mark_in_progress_policies_pending_verify(
            db,
            host_id,
            reason=f"stale_maintenance_holder:{stale_holder}",
        )
        logger.warning(
            "host_maintenance_orphan_holder_recovered host=%s stale_holder=%s new_holder=%s",
            host_id, stale_holder, holder,
        )
    row.maintenance_until = datetime.now(timezone.utc) + timedelta(
        seconds=ttl_seconds or _ttl(),
    )
    row.maintenance_holder = holder
    db.commit()
    return True


def release_maintenance_window(db: Session, host_id: str, holder: str) -> None:
    """只在持有者匹配时清窗口 —— 避免迟到的释放擦掉别人新开的窗口。"""
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None:
        return
    if row.maintenance_holder != holder:
        logger.warning(
            "host_maintenance_release_skipped host=%s holder=%s actual=%s",
            host_id, holder, row.maintenance_holder,
        )
        return
    row.maintenance_until = None
    row.maintenance_holder = ""
    db.commit()


def renew_maintenance_window(
    db: Session,
    host_id: str,
    holder: str,
    ttl_seconds: Optional[int] = None,
    *,
    now: Optional[datetime] = None,
) -> bool:
    """延长当前 holder 持有的维护窗口截止时间（B17-U1 / ADR-0071 §2.2）。

    仅在 ``row.maintenance_holder == holder`` 且当前窗口尚未被清空/接管时续期，
    防止异步长耗时安装/清理/回退跨过静态 900s TTL 提前恢复任务认领。
    """
    if not holder:
        return False
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None or row.maintenance_holder != holder or row.maintenance_until is None:
        return False
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    if not in_maintenance_window(row.maintenance_until, now=now_utc):
        return False
    effective_ttl = max(1, min(int(ttl_seconds or _ttl()), _MAX_TTL_SECONDS))
    candidate_until = now_utc + timedelta(seconds=effective_ttl)
    existing_until = _as_utc(row.maintenance_until)
    if existing_until is not None and existing_until > candidate_until:
        candidate_until = existing_until
    row.maintenance_until = candidate_until
    db.commit()
    return True


def reconcile_orphan_maintenance_window(
    db: Session,
    host_id: str,
    expected_holder: str,
    *,
    reason: str = "control_plane_restart_orphan",
) -> bool:
    """控制面崩溃恢复或孤儿清扫路径在释放前先标记待核验（本单元尚无 U2 远端探针）再凭 matching holder 释放。"""
    if not expected_holder:
        return False
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None or row.maintenance_holder != expected_holder:
        return False

    _mark_in_progress_policies_pending_verify(db, host_id, reason=reason)
    row.maintenance_until = None
    row.maintenance_holder = ""
    db.commit()
    return True


class MaintenanceWindowLeaseKeeper:
    """后台按低于 TTL 的周期为 RunConsole / 长耗时收敛续期维护窗口（B17-U1）。"""

    def __init__(
        self,
        *,
        host_id: str,
        holder: str,
        session_factory: Callable[[], Session],
        ttl_seconds: Optional[int] = None,
        interval_seconds: Optional[float] = None,
        max_duration_seconds: float = float(_MAX_TTL_SECONDS),
        max_renewals: int = 200,
        on_limit: Optional[Callable[[], None]] = None,
    ) -> None:
        self.host_id = host_id
        self.holder = holder
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds or _ttl()
        default_interval = max(5.0, min(60.0, float(self._ttl_seconds) / 3.0))
        self._interval_seconds = max(0.05, float(interval_seconds or default_interval))
        self._max_duration_seconds = max(self._interval_seconds, float(max_duration_seconds))
        self._max_renewals = max(1, int(max_renewals))
        self._on_limit = on_limit
        self._stop_event = threading.Event()
        self._started_at: Optional[float] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "MaintenanceWindowLeaseKeeper":
        self._started_at = time.monotonic()
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"maint-renew-{self.host_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _handoff_on_limit(self) -> None:
        """到达最大续期时长/次数前先续出有界取消清理宽限并通知执行侧取消，防止在跑任务失保。"""
        handoff_ttl = min(
            max(int(self._ttl_seconds), _LIMIT_HANDOFF_GRACE_SECONDS),
            _MAX_TTL_SECONDS,
        )
        db: Optional[Session] = None
        try:
            db = self._session_factory()
            renew_maintenance_window(
                db,
                self.host_id,
                self.holder,
                ttl_seconds=handoff_ttl,
            )
        except Exception:
            logger.warning(
                "host_maintenance_limit_handoff_renew_failed host=%s holder=%s",
                self.host_id,
                self.holder,
                exc_info=True,
            )
            if db is not None:
                try:
                    db.rollback()
                except Exception:
                    pass
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
        if self._on_limit is not None:
            try:
                self._on_limit()
            except Exception:
                logger.warning(
                    "host_maintenance_limit_callback_failed host=%s holder=%s",
                    self.host_id,
                    self.holder,
                    exc_info=True,
                )

    def _run_loop(self) -> None:
        renewals = 0
        while renewals < self._max_renewals:
            if self._stop_event.wait(self._interval_seconds):
                return
            if (
                self._started_at is not None
                and (time.monotonic() - self._started_at) >= self._max_duration_seconds
            ):
                logger.warning(
                    "host_maintenance_lease_max_duration_reached host=%s holder=%s",
                    self.host_id,
                    self.holder,
                )
                self._handoff_on_limit()
                return
            renewals += 1
            db: Optional[Session] = None
            try:
                db = self._session_factory()
                renewed = renew_maintenance_window(
                    db,
                    self.host_id,
                    self.holder,
                    ttl_seconds=self._ttl_seconds,
                )
                if not renewed:
                    return
            except Exception:
                logger.warning(
                    "host_maintenance_renew_failed host=%s holder=%s",
                    self.host_id,
                    self.holder,
                    exc_info=True,
                )
                if db is not None:
                    try:
                        db.rollback()
                    except Exception:
                        pass
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass
        self._handoff_on_limit()


def start_maintenance_lease_keeper(
    *,
    host_id: str,
    holder: str,
    session_factory: Callable[[], Session],
    ttl_seconds: Optional[int] = None,
    interval_seconds: Optional[float] = None,
    max_duration_seconds: float = float(_MAX_TTL_SECONDS),
    on_limit: Optional[Callable[[], None]] = None,
) -> MaintenanceWindowLeaseKeeper:
    """Create and start a periodic maintenance window lease keeper."""
    return MaintenanceWindowLeaseKeeper(
        host_id=host_id,
        holder=holder,
        session_factory=session_factory,
        ttl_seconds=ttl_seconds,
        interval_seconds=interval_seconds,
        max_duration_seconds=max_duration_seconds,
        on_limit=on_limit,
    ).start()


@contextmanager
def maintenance_window(
    db: Session, host_id: str, holder: str, ttl_seconds: Optional[int] = None,
) -> Iterator[None]:
    """热更新专用：占用窗口 → 执行 → finally 释放（异常路径也释放）。"""
    if not acquire_maintenance_window(db, host_id, holder, ttl_seconds):
        raise HostMaintenanceConflict(f"host {host_id} already in maintenance window")
    try:
        yield
    finally:
        try:
            release_maintenance_window(db, host_id, holder)
        except Exception:
            logger.exception("host_maintenance_release_failed host=%s", host_id)
