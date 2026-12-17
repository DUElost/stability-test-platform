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
from typing import Any, Callable, Iterator, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.ssh_security import (
    SshSecurityConfigError,
    create_ssh_client,
    resolve_host_ssh_credentials,
)
from backend.models.host import Host, HostCapabilityPolicy
from backend.services.host_updater import _resolve_ssh_creds
from backend.services.usbnet_host_probe import (
    build_remote_usbnet_probe_cmd,
    get_remote_usbnet_probe_source,
)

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


def _unverified_policies_for_host(db: Session, host_id: str) -> list[HostCapabilityPolicy]:
    return (
        db.execute(
            select(HostCapabilityPolicy)
            .where(
                HostCapabilityPolicy.host_id == host_id,
                HostCapabilityPolicy.convergence_stage.in_(("in_progress", "pending_verify")),
            )
            .with_for_update()
        )
        .scalars()
        .all()
    )


def _mark_in_progress_policies_pending_verify(
    db: Session,
    host_id: str,
    *,
    reason: str,
) -> None:
    """将因崩溃/重启/异常退出遗留的 ``in_progress`` 策略标为待核验（B17-U1 / ADR-0071 §2.2）。"""
    in_progress_policies = [
        pol
        for pol in _unverified_policies_for_host(db, host_id)
        if pol.convergence_stage == "in_progress"
    ]
    if not in_progress_policies:
        return
    now_utc = datetime.now(timezone.utc)
    truncated_reason = reason[:500]
    for pol in in_progress_policies:
        pol.convergence_stage = "pending_verify"
        pol.last_error = truncated_reason
        pol.updated_at = now_utc


_REMOTE_USBNET_PROBE_SCRIPT = get_remote_usbnet_probe_source()


def _build_remote_readonly_probe_cmd() -> str:
    """构造远端只读核验命令：与 host_capabilities / Ansible 共用统一受管状态探针（ADR-0071 v1.1）。"""
    return build_remote_usbnet_probe_cmd(mode="exit-code")


def _verify_host_remote_state_readonly(row: Host) -> tuple[bool, str]:
    """接管孤儿窗口或核销待核验状态前先只读核验远端主机绑定/网桥实态（fail-closed）。"""
    if not row.ip:
        return False, "missing_host_ip"
    try:
        creds, _migrated = resolve_host_ssh_credentials(
            row, inventory_lookup=_resolve_ssh_creds,
        )
    except SshSecurityConfigError as exc:
        return False, f"ssh_security_config_error:{exc}"
    if not creds.password and not creds.key_path:
        return False, "missing_ssh_credentials"

    probe_cmd = _build_remote_readonly_probe_cmd()
    client = None
    try:
        client = create_ssh_client(
            hostname=row.ip,
            port=row.ssh_port or 22,
            username=creds.user,
            password=creds.password,
            key_path=creds.key_path,
            known_hosts_path=creds.known_hosts_path,
            timeout=5,
        )
        _stdin, stdout, _stderr = client.exec_command(probe_cmd, timeout=5)
        rc = stdout.channel.recv_exit_status()
        if rc == 0:
            return True, "verified_remote_idle"
        return False, f"remote_unclean_or_busy:rc={rc}"
    except Exception as exc:
        return False, f"remote_verify_error:{type(exc).__name__}"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _verify_orphan_host_state(
    row: Host,
    remote_verifier: Optional[Callable[[Host], Any]] = None,
) -> tuple[bool, str]:
    if remote_verifier is None:
        return _verify_host_remote_state_readonly(row)
    result = remote_verifier(row)
    if isinstance(result, tuple) and len(result) >= 2:
        return bool(result[0]), str(result[1])
    return bool(result), "verified_by_hook" if result else "remote_verifier_rejected"


def _transition_verified_policies(
    db: Session,
    host_id: str,
    *,
    reason: str,
) -> None:
    policies = _unverified_policies_for_host(db, host_id)
    if not policies:
        return
    now_utc = datetime.now(timezone.utc)
    truncated = reason[:500]
    for pol in policies:
        pol.convergence_stage = "failed"
        pol.last_error = truncated
        pol.updated_at = now_utc


def acquire_maintenance_window(
    db: Session,
    host_id: str,
    holder: str,
    ttl_seconds: Optional[int] = None,
    *,
    remote_verifier: Optional[Callable[[Host], Any]] = None,
    verify_stale_holder: bool = False,
) -> bool:
    """占用窗口；已被占用（未过期）或存在未核实孤儿状态时返回 False。

    若前任 holder 窗口已过期且存在 ``in_progress``/``pending_verify`` 能力策略，
    或调用方要求对任意过期非空 ``maintenance_holder`` 执行核验（``verify_stale_holder=True``，
    含缺行/``ready``/``converged``/``unconfigured``），必须先将 ``in_progress`` 标为
    ``pending_verify`` 落库，再经远端只读核验；远端未能证实干净前绝不覆盖原 ``holder``
    或放行新窗口（ADR-0071 §2.2 / #4392 v1.2）。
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
    stale_holder = row.maintenance_holder or ""
    unverified_policies = _unverified_policies_for_host(db, host_id)
    needs_remote_verify = bool(unverified_policies) or (
        verify_stale_holder and bool(stale_holder)
    )
    if needs_remote_verify:
        if unverified_policies:
            _mark_in_progress_policies_pending_verify(
                db,
                host_id,
                reason=f"stale_maintenance_holder:{stale_holder or 'unverified'}",
            )
            db.commit()
        verified, verify_reason = _verify_orphan_host_state(
            row, remote_verifier=remote_verifier,
        )
        if not verified:
            logger.warning(
                "host_maintenance_orphan_takeover_blocked host=%s stale_holder=%s "
                "new_holder=%s reason=%s",
                host_id, stale_holder, holder, verify_reason,
            )
            return False
        # Re-lock row after remote I/O and commit before granting new holder
        row = db.execute(
            select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
        ).scalars().first()
        if row is None or in_maintenance_window(row.maintenance_until):
            return False
        _transition_verified_policies(
            db,
            host_id,
            reason=f"orphan_verified:{stale_holder or 'orphan'}:{verify_reason}",
        )
    elif stale_holder:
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
    remote_verifier: Optional[Callable[[Host], Any]] = None,
) -> bool:
    """控制面崩溃恢复或孤儿清扫：遇任意匹配非空 ``expected_holder`` 均先落库 ``pending_verify``（若有）并先核实远端实态再释锁。"""
    if not expected_holder:
        return False
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None or row.maintenance_holder != expected_holder:
        return False

    unverified = _unverified_policies_for_host(db, host_id)
    if unverified:
        _mark_in_progress_policies_pending_verify(db, host_id, reason=reason)
        db.commit()
    verified, verify_reason = _verify_orphan_host_state(
        row, remote_verifier=remote_verifier,
    )
    if not verified:
        logger.warning(
            "host_maintenance_orphan_reconcile_blocked host=%s holder=%s reason=%s",
            host_id, expected_holder, verify_reason,
        )
        return False
    row = db.execute(
        select(Host).where(Host.id == host_id).with_for_update().execution_options(populate_existing=True)
    ).scalars().first()
    if row is None or row.maintenance_holder != expected_holder:
        return False
    _transition_verified_policies(
        db, host_id, reason=f"{reason}:{verify_reason}",
    )
    row.maintenance_until = None
    row.maintenance_holder = ""
    db.commit()
    return True


class MaintenanceWindowLeaseKeeper:
    """后台按低于 TTL 的周期为 RunConsole / 同步长耗时操作续期维护窗口（B17-U1）。"""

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
        keep_alive_during_cleanup: bool = True,
    ) -> None:
        self.host_id = host_id
        self.holder = holder
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds or _ttl()
        default_interval = max(0.05, min(60.0, float(self._ttl_seconds) / 3.0))
        self._interval_seconds = max(0.05, float(interval_seconds or default_interval))
        self._max_duration_seconds = max(self._interval_seconds, float(max_duration_seconds))
        self._max_renewals = max(1, int(max_renewals))
        self._on_limit = on_limit
        self._keep_alive_during_cleanup = bool(keep_alive_during_cleanup)
        self._stop_event = threading.Event()
        self._started_at: Optional[float] = None
        self._thread: Optional[threading.Thread] = None
        self.limit_reached = False
        self.lease_lost = False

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

    def _renew_once(self) -> bool:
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
                self.lease_lost = True
            return renewed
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
            return True
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass

    def _run_loop(self) -> None:
        renewals = 0
        while True:
            if self._stop_event.wait(self._interval_seconds):
                return
            if not self.limit_reached and (
                renewals >= self._max_renewals
                or (
                    self._started_at is not None
                    and (time.monotonic() - self._started_at) >= self._max_duration_seconds
                )
            ):
                logger.warning(
                    "host_maintenance_lease_max_duration_reached host=%s holder=%s",
                    self.host_id,
                    self.holder,
                )
                self.limit_reached = True
                self._handoff_on_limit()
                if not self._keep_alive_during_cleanup:
                    return
            renewals += 1
            if not self._renew_once():
                return


def start_maintenance_lease_keeper(
    *,
    host_id: str,
    holder: str,
    session_factory: Callable[[], Session],
    ttl_seconds: Optional[int] = None,
    interval_seconds: Optional[float] = None,
    max_duration_seconds: float = float(_MAX_TTL_SECONDS),
    on_limit: Optional[Callable[[], None]] = None,
    keep_alive_during_cleanup: bool = True,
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
        keep_alive_during_cleanup=keep_alive_during_cleanup,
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
