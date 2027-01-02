"""V2 控制面围栏租约续期器（ADR-0074 D5 / #4682 RB-U1）。

运行期以 NATS KV ``job_progress/job.<job_id>`` 的服务端写入时间与四重围栏为唯一
新鲜度证据，周期性延长 V2 作业的 ACTIVE ``DeviceLease(JOB)`` TTL（300s）：

1. **读写分离**：Step 1 只读扫描候选并在关闭读事务后进入 Step 2；Step 2 读取
   NATS KV 期间不持有任何 DB 事务或行锁（避免 NATS I/O 拉长行锁窗口）；
2. **服务端时钟**：``nats-py 2.17.0`` 的 ``KeyValue.get()`` 丢弃服务端时间戳
   （``entry.created = None``），故直接经 JetStream ``get_msg(...,
   subject="$KV.job_progress.job.<id>")`` 读取 ``raw_msg.time``，并过滤
   ``KV-Operation: DEL/PURGE`` 删除标记；
3. **四重围栏 + 时间窗口**：``ev.job_id``、``ev.execution_epoch``、
   ``ev.lease_fencing_token`` 与 ``ev.outcome != STAGE_OUTCOME_ABORTED`` 全部匹配，
   ``0 <= now - server_ts <= 150`` 且 ``now - emitted_at_unix_ms >= -30_000``
   （容忍跨主机时钟正偏）；
4. **I5 锁序**：Step 3 写事务严格按 ``JobInstance (ORDER BY id) → Device
   (ORDER BY id) → DeviceLease (ORDER BY id)`` 加锁，且绝不对
   ``V2JobStreamState`` 加 ``FOR UPDATE``；``populate_existing=True`` 锁内二次复核
   作业仍为 ``PENDING/RUNNING``（绝不续期 ``UNKNOWN``）、租约仍 ACTIVE 且代次未变
   后续期 300s。若租约已过 ``expires_at``（如控制面停机/冻结超过 TTL），只要 Step 2
   KV 进度新鲜、流状态非终态且全部围栏匹配，允许**受控续租复活**（#4749）并单独
   计数 ``revived``。单候选异常回滚隔离、不中断整轮。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable, Optional

from nats.js.errors import NotFoundError
from sqlalchemy import select

from backend.core.database import AsyncSessionLocal
from backend.core.nats_bus import (
    KV_JOB_PROGRESS,
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_ready,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.models.device_lease import DeviceLease
from backend.models.enums import JobStatus, LeaseStatus, LeaseType
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState

logger = logging.getLogger(__name__)

DEFAULT_RENEW_INTERVAL_SECONDS = 30.0
DEFAULT_LEASE_TTL_SECONDS = 300
DEFAULT_PROGRESS_MAX_AGE_SECONDS = 150
DEFAULT_EMITTED_AT_SKEW_MS = 30_000

_KV_OP_HEADER = "KV-Operation"
_KV_OP_REJECT = frozenset({"DEL", "PURGE"})


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class RenewalStats:
    """单轮续租结果计数（供循环日志与测试观测）。"""

    scanned: int = 0
    renewed: int = 0
    rejected: int = 0
    errors: int = 0
    revived: int = 0


async def check_v2_job_progress_fresh(
    bus: NatsBus,
    *,
    job_id: int,
    expected_epoch: int,
    expected_lease_token: int,
    now_dt: Optional[datetime] = None,
    now_provider: Optional[Callable[[], datetime]] = None,
    progress_max_age_seconds: float = DEFAULT_PROGRESS_MAX_AGE_SECONDS,
    emitted_at_skew_ms: int = DEFAULT_EMITTED_AT_SKEW_MS,
    timeout_seconds: float = 2.0,
) -> bool:
    """校验 NATS KV ``job_progress/job.<id>`` 服务端新鲜度与四重围栏（零 DB 访问）。

    单次 ``get_msg`` 经 ``asyncio.wait_for`` 有界超时，防止 NATS 抖动无限挂起；
    超时/NotFound/解析失败/围栏不符均 fail-closed 返回 ``False``，唯
    ``asyncio.CancelledError`` 向上透传。

    观测时间 ``obs_now`` 在 ``get_msg`` 返回后才采样（#4777 R1）：显式传入
    ``now_dt`` 时固定使用该值；``now_dt=None`` 时调用 ``now_provider``（缺省取当前
    UTC），避免将读取/排队期间刚写入的真实新鲜 KV 误判为未来时间戳。
    """
    subject = f"$KV.{KV_JOB_PROGRESS}.job.{job_id}"
    try:
        raw_msg = await asyncio.wait_for(
            bus.jetstream.get_msg(f"KV_{KV_JOB_PROGRESS}", subject=subject),
            timeout=timeout_seconds,
        )
    except asyncio.CancelledError:
        raise
    except NotFoundError:
        return False
    except Exception:
        logger.debug(
            "v2_lease_renewer_progress_read_failed job=%s",
            job_id,
            exc_info=True,
        )
        return False

    obs_now = (
        _as_utc(now_dt)
        if now_dt is not None
        else _as_utc((now_provider or (lambda: datetime.now(timezone.utc)))())
    )
    if obs_now is None:
        return False

    headers = getattr(raw_msg, "headers", None) or {}
    for key, value in headers.items():
        if str(key).lower() == _KV_OP_HEADER.lower():
            op = str(value).strip().upper()
            if op in _KV_OP_REJECT:
                return False
            break

    server_ts = _as_utc(getattr(raw_msg, "time", None))
    if server_ts is None:
        return False
    age = (obs_now - server_ts).total_seconds()
    if not (0.0 <= age <= progress_max_age_seconds):
        return False

    data = getattr(raw_msg, "data", None) or b""
    ev = agent_v2_pb2.StageProgressEvent()
    try:
        ev.ParseFromString(data)
    except Exception:
        return False

    if int(ev.job_id) != int(job_id):
        return False
    if int(ev.execution_epoch) != int(expected_epoch):
        return False
    if int(ev.lease_fencing_token) != int(expected_lease_token):
        return False
    if int(ev.outcome) == agent_v2_pb2.STAGE_OUTCOME_ABORTED:
        return False
    now_ms = int(obs_now.timestamp() * 1000)
    if now_ms - int(ev.emitted_at_unix_ms) < -int(emitted_at_skew_ms):
        return False
    return True


@dataclass(frozen=True)
class _RenewalCandidate:
    job_id: int
    device_id: int
    lease_id: int
    lease_generation: int
    state_epoch: int
    state_token: int


class V2LeaseRenewer:
    """V2 围栏租约后台续期器（纯异步 AsyncSession，不依赖 FastAPI/Starlette）。"""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        bus: Optional[NatsBus] = None,
        interval_seconds: float = DEFAULT_RENEW_INTERVAL_SECONDS,
        lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
        progress_max_age_seconds: float = DEFAULT_PROGRESS_MAX_AGE_SECONDS,
        emitted_at_skew_ms: int = DEFAULT_EMITTED_AT_SKEW_MS,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._session_factory = session_factory
        self._bus = bus
        self.interval_seconds = max(float(interval_seconds), 0.01)
        self.lease_ttl_seconds = int(lease_ttl_seconds)
        self.progress_max_age_seconds = float(progress_max_age_seconds)
        self.emitted_at_skew_ms = int(emitted_at_skew_ms)
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self._task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.renew_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单轮异常隔离：任何一轮失败都不得结束后台任务。
                logger.exception("v2_lease_renewer_round_failed")
            await asyncio.sleep(self.interval_seconds)

    def _resolve_bus(self) -> Optional[NatsBus]:
        if self._bus is not None:
            return self._bus
        if not is_nats_ready():
            return None
        try:
            return get_nats_bus()
        except NatsBusError:
            return None

    async def _scan_candidates(self) -> list[_RenewalCandidate]:
        """Step 1: 只读扫描 ACTIVE JOB 租约，关闭读事务后返回纯值候选。"""
        stmt = (
            select(DeviceLease, V2JobStreamState, JobInstance)
            .join(V2JobStreamState, V2JobStreamState.job_id == DeviceLease.job_id)
            .join(JobInstance, JobInstance.id == DeviceLease.job_id)
            .where(
                DeviceLease.status == LeaseStatus.ACTIVE.value,
                DeviceLease.lease_type == LeaseType.JOB.value,
                JobInstance.status.in_(
                    (JobStatus.PENDING.value, JobStatus.RUNNING.value)
                ),
            )
            .order_by(DeviceLease.id)
        )
        candidates: list[_RenewalCandidate] = []
        async with self._session_factory() as session:
            try:
                rows = (await session.execute(stmt)).all()
                for lease, state, job in rows:
                    candidates.append(
                        _RenewalCandidate(
                            job_id=int(job.id),
                            device_id=int(lease.device_id),
                            lease_id=int(lease.id),
                            lease_generation=int(lease.lease_generation or 0),
                            state_epoch=int(state.execution_epoch or 0),
                            state_token=int(state.lease_fencing_token or 0),
                        )
                    )
            finally:
                # 显式结束只读事务：Step 2 的 NATS I/O 必须在零 DB 锁下进行。
                await session.rollback()
        return candidates

    async def _progress_is_fresh(
        self,
        bus: NatsBus,
        candidate: _RenewalCandidate,
        *,
        now_dt: Optional[datetime] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> bool:
        """Step 2: 零 DB 事务/行锁状态下校验 KV 进度快照的新鲜度与四重围栏。"""
        return await check_v2_job_progress_fresh(
            bus,
            job_id=candidate.job_id,
            expected_epoch=candidate.state_epoch,
            expected_lease_token=candidate.lease_generation,
            now_dt=now_dt,
            now_provider=now_provider,
            progress_max_age_seconds=self.progress_max_age_seconds,
            emitted_at_skew_ms=self.emitted_at_skew_ms,
        )

    async def _renew_candidate(
        self,
        candidate: _RenewalCandidate,
        *,
        now_dt: datetime,
    ) -> str:
        """Step 3: 单候选写事务。返回 ``renewed`` / ``revived`` / ``skipped`` / ``error``。"""
        async with self._session_factory() as session:
            try:
                # I5 锁序：JobInstance ORDER BY id → Device ORDER BY id → DeviceLease ORDER BY id
                job = (
                    await session.execute(
                        select(JobInstance)
                        .where(JobInstance.id == candidate.job_id)
                        .order_by(JobInstance.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalars().first()
                if job is None or job.status not in (
                    JobStatus.PENDING.value,
                    JobStatus.RUNNING.value,
                ):
                    await session.rollback()
                    return "skipped"

                device = (
                    await session.execute(
                        select(Device)
                        .where(Device.id == candidate.device_id)
                        .order_by(Device.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalars().first()
                if device is None:
                    await session.rollback()
                    return "skipped"

                lease = (
                    await session.execute(
                        select(DeviceLease)
                        .where(DeviceLease.id == candidate.lease_id)
                        .order_by(DeviceLease.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalars().first()
                if (
                    lease is None
                    or int(lease.device_id) != candidate.device_id
                    or lease.job_id is None
                    or int(lease.job_id) != candidate.job_id
                    or lease.lease_type != LeaseType.JOB.value
                    or lease.status != LeaseStatus.ACTIVE.value
                ):
                    await session.rollback()
                    return "skipped"

                expires_at = _as_utc(lease.expires_at)
                if expires_at is None:
                    await session.rollback()
                    return "skipped"
                expired = expires_at <= now_dt
                if int(lease.lease_generation or 0) != candidate.lease_generation:
                    await session.rollback()
                    return "skipped"

                # 严禁对 V2JobStreamState 加 FOR UPDATE：只读复核代次未变。
                state = (
                    await session.execute(
                        select(V2JobStreamState)
                        .where(V2JobStreamState.job_id == candidate.job_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalars().first()
                if (
                    state is None
                    or int(state.execution_epoch or 0) != candidate.state_epoch
                    or int(state.lease_fencing_token or 0) != candidate.state_token
                    or (expired and state.terminal_status is not None)
                ):
                    await session.rollback()
                    return "skipped"

                lease.renewed_at = now_dt
                lease.expires_at = now_dt + timedelta(seconds=self.lease_ttl_seconds)
                await session.commit()
                if expired:
                    # 受控复活（#4749）：仅在 Step 2 KV 新鲜且上述锁内复核全过后到达。
                    logger.info(
                        "v2_lease_renewer_revived_expired_lease "
                        "job=%s lease=%s expired_by_s=%.1f",
                        candidate.job_id,
                        candidate.lease_id,
                        (now_dt - expires_at).total_seconds(),
                    )
                    return "revived"
                return "renewed"
            except Exception:
                await session.rollback()
                logger.warning(
                    "v2_lease_renewer_candidate_failed job=%s lease=%s",
                    candidate.job_id,
                    candidate.lease_id,
                    exc_info=True,
                )
                return "error"

    async def renew_once(self, *, now: Optional[datetime] = None) -> RenewalStats:
        """执行一轮扫描-校验-续期；单候选异常隔离，返回本轮计数。"""
        # 显式传 now（确定性单测/回放）固定时钟；生产路径（now=None）在每条 KV
        # get_msg 返回后再采样观测时间（#4777 R1），防预检期间新写入 KV 被判未来。
        fixed_now_dt = _as_utc(now) if now is not None else None
        try:
            candidates = await self._scan_candidates()
        except Exception:
            logger.exception("v2_lease_renewer_scan_failed")
            return RenewalStats(errors=1)
        if not candidates:
            return RenewalStats()

        bus = self._resolve_bus()
        if bus is None:
            return RenewalStats(scanned=len(candidates))

        renewed = 0
        revived = 0
        rejected = 0
        errors = 0
        for candidate in candidates:
            try:
                fresh = await self._progress_is_fresh(
                    bus,
                    candidate,
                    now_dt=fixed_now_dt,
                    now_provider=None if fixed_now_dt is not None else self._now_provider,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "v2_lease_renewer_progress_check_failed job=%s",
                    candidate.job_id,
                    exc_info=True,
                )
                errors += 1
                continue
            if not fresh:
                rejected += 1
                continue
            renew_now_dt = (
                fixed_now_dt
                if fixed_now_dt is not None
                else _as_utc(self._now_provider())
            )
            assert renew_now_dt is not None
            outcome = await self._renew_candidate(candidate, now_dt=renew_now_dt)
            if outcome == "renewed":
                renewed += 1
            elif outcome == "revived":
                renewed += 1
                revived += 1
            elif outcome == "error":
                errors += 1
            else:
                rejected += 1
        return RenewalStats(
            scanned=len(candidates),
            renewed=renewed,
            rejected=rejected,
            errors=errors,
            revived=revived,
        )


# ── 模块级单例管理（由 backend/main.py lifespan 装配与收尾）──────────────────────

_v2_lease_renewer: Optional[V2LeaseRenewer] = None


def get_v2_lease_renewer() -> Optional[V2LeaseRenewer]:
    return _v2_lease_renewer


async def start_v2_lease_renewer(
    *,
    session_factory: Optional[Callable[[], Any]] = None,
) -> V2LeaseRenewer:
    global _v2_lease_renewer
    renewer = _v2_lease_renewer
    if renewer is None:
        kwargs: dict[str, Any] = {}
        if session_factory is not None:
            kwargs["session_factory"] = session_factory
        renewer = V2LeaseRenewer(**kwargs)
        _v2_lease_renewer = renewer
    await renewer.start()
    logger.info(
        "v2_lease_renewer_started interval_seconds=%s lease_ttl_seconds=%s",
        renewer.interval_seconds,
        renewer.lease_ttl_seconds,
    )
    return renewer


async def stop_v2_lease_renewer() -> None:
    global _v2_lease_renewer
    renewer = _v2_lease_renewer
    _v2_lease_renewer = None
    if renewer is None:
        return
    await renewer.stop()
    logger.info("v2_lease_renewer_stopped")


def reset_v2_lease_renewer_for_tests() -> None:
    global _v2_lease_renewer
    _v2_lease_renewer = None
