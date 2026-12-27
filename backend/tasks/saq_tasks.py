# -*- coding: utf-8 -*-
"""
SAQ task functions — async jobs processed by the in-process SAQ worker.

Each function receives a SAQ context dict as the first positional argument
and keyword arguments that were passed at enqueue time.
"""

import logging
import asyncio
import os
import threading
import time
from collections.abc import Collection
from datetime import datetime, timezone

from backend.core.database import SessionLocal
from backend.core.dedup_platform import DEDUP_PLATFORMS
from backend.core.task_queue import get_queue
from backend.models.plan_run import PlanRun
from backend.services import dedup_scan as _dedup_scan_service
from backend.services import shadow_scan_rounds
from backend.services import partition_mode_admission
from backend.services import issue_fact_store as facts
from saq import Job as SaqJob

logger = logging.getLogger(__name__)

asyncio_sleep = asyncio.sleep
asyncio_to_thread = asyncio.to_thread

# #1085：单平台 merge 工具 subprocess 上限（dedup_scan.run_merge_sync 内
# subprocess timeout=300）。merge 阶段按平台各跑一轮（run_merge_all_platforms_sync
# 遍历 DEDUP_PLATFORMS），旧公式只按单平台计——双平台链最长 2×300 工具调用 +
# 180 标记等待 + 660 DLE 等待，超出旧预算 1080s 时 merge_task 会被 SAQ 误杀，
# 留下与 #1123 同型的「线程残留 + 无终态」。
_MERGE_TOOL_TIMEOUT_PER_PLATFORM = 300
_MERGE_PLATFORM_COUNT = len(DEDUP_PLATFORMS)
_UPLOAD_WAIT_INTERVAL = 5
_UPLOAD_WAIT_MAX = 660  # DLE pending poll budget (merge_task waits on REMOTE/ARCHIVED)
# #381: merge_task 等 upload_task 标记水位线的预算（标记是快速 DB UPDATE，
# 只需覆盖 SAQ 并发调度下 merge 先于 upload 到达的乱序窗口）。
_UPLOAD_MARK_WAIT_MAX = 180
# #1085：预算 = 平台数 × 300（各平台工具）+ 180（标记水位线）+ 660（DLE pending）
# + 120（文件 I/O 与调度余量）= 双平台完整等待链。
_MERGE_TASK_SAQ_TIMEOUT = (
    _MERGE_PLATFORM_COUNT * _MERGE_TOOL_TIMEOUT_PER_PLATFORM
    + _UPLOAD_MARK_WAIT_MAX
    + _UPLOAD_WAIT_MAX
    + 120
)

# #381: scan xls 引用事件的标记范围 —— 排除已达「远端可提取」的终态
# （REMOTE/ARCHIVED/PRUNED，重复标记无意义）与 PULL_FAILED（本地无数据，
# 标记后只会被 Agent 打回）。DETECTED/LOCAL 都可标记：标记窗口内仍在拉取的
# 事件拉取完成后即待上送，不再依赖下一轮增量 scan 补标（最终轮没有下一轮）。
_MARKABLE_EVENT_STATES = ("DETECTED", "LOCAL", "UPLOAD_PENDING", "UPLOADING", "UPLOAD_FAILED")

_SCAN_POLL_INTERVAL_DEFAULT = 10
_SCAN_POLL_MAX_WAIT_DEFAULT = 300
_SCAN_POLL_PER_HOST_DEFAULT = 0
_SCAN_POLL_GRACE_SECONDS_DEFAULT = 120
_SCAN_POLL_GRACE_RATIO_DEFAULT = 0.9
_SCAN_POLL_GRACE_MAX_MISSING_DEFAULT = 3


# ── #1123：SAQ 超时后的线程残留互斥 ─────────────────────────────────────
# SAQ 超时只取消 coroutine；asyncio.to_thread 里的同步工作（NFS 拷贝等）无法
# 从外部终止，会继续跑完。重试若与残留线程同时写同一批目标文件，轻则重复
# 劳动，重则交错写坏产物。策略 = **互斥**：后到者在协程侧等待（sleep 不占
# 线程、可被正常取消），超预算才报错浮出；等待期间再被取消同样无副作用。


class _SyncOverlapGuard:
    """进程内 per-key 互斥：标记某 key 的同步段是否仍有线程在跑。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set[str] = set()

    def try_begin(self, key: str) -> bool:
        with self._lock:
            if key in self._busy:
                return False
            self._busy.add(key)
            return True

    def end(self, key: str) -> None:
        with self._lock:
            self._busy.discard(key)


_SYNC_OVERLAP_GUARDS = _SyncOverlapGuard()

# 等待预算默认覆盖 merge 的 SAQ 超时（最长任务），避免「预算小于正常工作量
# → 必然报错」；可用 STP_SAQ_SYNC_OVERLAP_WAIT_SECONDS 调整。
_SYNC_OVERLAP_WAIT_BUDGET_DEFAULT = float(_MERGE_TASK_SAQ_TIMEOUT)


def _overlap_wait_budget() -> float:
    return max(
        1.0,
        _env_float("STP_SAQ_SYNC_OVERLAP_WAIT_SECONDS", _SYNC_OVERLAP_WAIT_BUDGET_DEFAULT),
    )


async def _run_sync_exclusive(
    key: str,
    fn,
    *args,
    what: str = "",
    plan_run_id: int = 0,
    **fn_kwargs,
):
    """to_thread + per-key 互斥（#1123 / #1497）。

    上一轮的残留线程仍在跑时，本轮在协程侧等待（不占线程池、可被 SAQ 正常
    取消）；超预算说明残留线程异常顽固（NFS 挂死等），报错浮出而不是把新一轮
    副作用叠上去。

    释放权绑定「同步工作线程完成」而非协程生命周期（#1497）：取消
    ``await asyncio_to_thread`` 不会停止已在跑的线程；若在协程 ``finally``
    里 ``end(key)``，新一轮会与残留副作用重叠。所有权在 worker 入口移交，
    仅当 worker 从未取得所有权（提交失败）时才由协程侧释放。
    """
    deadline = time.monotonic() + _overlap_wait_budget()
    while not _SYNC_OVERLAP_GUARDS.try_begin(key):
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"saq_sync_overlap_timeout key={key} what={what} plan_run={plan_run_id}"
            )
        logger.warning(
            "saq_sync_overlap_wait key=%s what=%s plan_run=%d — 上轮线程仍在运行",
            key, what, plan_run_id,
        )
        await asyncio_sleep(1.0)

    # "async" | "worker" | "done" — 序列化移交，避免取消路径双释放/漏释放。
    owner = "async"
    owner_lock = threading.Lock()

    def _release(from_owner: str) -> None:
        nonlocal owner
        with owner_lock:
            if owner != from_owner:
                return
            owner = "done"
            _SYNC_OVERLAP_GUARDS.end(key)

    def _guarded_call():
        nonlocal owner
        with owner_lock:
            if owner == "done":
                # 协程在 worker 入口前因取消释放了 key；若仍被调度执行则收回。
                if not _SYNC_OVERLAP_GUARDS.try_begin(key):
                    raise RuntimeError(
                        f"saq_sync_overlap_reclaim_failed key={key} "
                        f"what={what} plan_run={plan_run_id}"
                    )
            owner = "worker"
        try:
            return fn(*args, **fn_kwargs)
        finally:
            _release("worker")

    try:
        return await asyncio_to_thread(_guarded_call)
    except BaseException:
        _release("async")
        raise


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards（#389）：目录名含 ``_``/``%`` 时防误配兄弟事件。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("saq_scan_poll_invalid_env name=%s value=%r — using %d", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("saq_scan_poll_invalid_env name=%s value=%r — using %s", name, raw, default)
        return default


def _scan_poll_interval_seconds() -> int:
    return max(1, _env_int("STP_SCAN_POLL_INTERVAL", _SCAN_POLL_INTERVAL_DEFAULT))


def _scan_poll_max_wait_seconds(n_triggered: int) -> int:
    """#732: base wait + optional per-host budget (fleet-scale slow nodes)."""
    base = max(1, _env_int("STP_SCAN_POLL_MAX_WAIT", _SCAN_POLL_MAX_WAIT_DEFAULT))
    per_host = max(0, _env_int("STP_SCAN_POLL_PER_HOST_SECONDS", _SCAN_POLL_PER_HOST_DEFAULT))
    n = max(0, int(n_triggered))
    return base + n * per_host


def _scan_poll_grace_seconds(done: int, total: int) -> int:
    """#732: one-shot grace when nearly complete at the primary deadline.

    ``done`` / ``total`` 传的是本报的完备性单位数（``units_satisfied`` /
    ``units_expected``，即 (host, platform) 对数），不是 host 数。
    """
    if total <= 0 or done >= total:
        return 0
    missing = total - done
    ratio = done / total
    floor = _env_float("STP_SCAN_POLL_GRACE_RATIO", _SCAN_POLL_GRACE_RATIO_DEFAULT)
    max_missing = max(1, _env_int("STP_SCAN_POLL_GRACE_MAX_MISSING", _SCAN_POLL_GRACE_MAX_MISSING_DEFAULT))
    grace = max(0, _env_int("STP_SCAN_POLL_GRACE_SECONDS", _SCAN_POLL_GRACE_SECONDS_DEFAULT))
    if ratio >= floor and missing <= max_missing:
        return grace
    return 0

def _saq_round_key(prefix: str, plan_run_id: int, scan_round_id: str | None) -> str:
    """SAQ dedup key scoped by PlanRun + scan round (#1111 / R11-F02).

    Incremental vs final ``scan_task`` use different keys, but upload/merge
    historically shared ``{prefix}:{plan_run_id}``. While an older merge is
    still queued/running, SAQ returns ``None`` for the same key and does not
    refresh kwargs — the final round is silently dropped.

    Round-scoped keys schedule both; ``#1072`` flock serializes the shared
    ``merge_result/`` tool directory so concurrent merges do not cross-claim
    outputs.
    """
    if not scan_round_id:
        return f"{prefix}:{plan_run_id}"
    # ISO timestamps contain ':' / '+' — keep key Redis-safe and readable.
    safe = (
        str(scan_round_id)
        .replace(":", "")
        .replace("+", "p")
        .replace(".", "")
    )
    return f"{prefix}:{plan_run_id}:{safe}"


async def _enqueue_or_raise(queue, job, *, plan_run_id: int, what: str):
    """Enqueue and fail loudly on SAQ key-dedup (``None``) (#1111)."""
    result = await queue.enqueue(job)
    if result is None:
        key = getattr(job, "key", None)
        logger.error(
            "saq_enqueue_deduped plan_run=%d what=%s key=%s",
            plan_run_id, what, key,
        )
        raise RuntimeError(
            f"saq enqueue deduped (None) plan_run={plan_run_id} what={what} key={key}"
        )
    return result


async def post_completion_task(ctx: dict, *, job_id: int) -> None:
    """Generate report + JIRA draft for a terminal JobInstance.

    Idempotent: skips if ``post_processed_at`` is already set.
    """
    from backend.services.post_completion import run_post_completion_async

    logger.info("saq_post_completion_start job_id=%d", job_id)
    try:
        await asyncio.to_thread(run_post_completion_async, job_id)
    except Exception:
        logger.exception("saq_post_completion_failed job_id=%d", job_id)
        raise
    logger.info("saq_post_completion_done job_id=%d", job_id)


async def aggregate_plan_run_task(
    ctx: dict, *, plan_run_id: int, tail: bool = False,
) -> None:
    """ADR-0052 D3（#3244）——合并聚合一 Run 的 pending 终态标记。

    唤醒按 ``agg:{plan_run_id}`` 去重 ⇒ 一次终态波通常一批收口；排空循环到
    无标记才退出（§7-1）。幂等由执行器保证（读 Job 事实重算 + 消费即删同事务
    + 终态/副作用守卫），异常上抛交 SAQ 重试（retries=3），最终兜底是
    counter_reconciler 的 pending 扫描。

    尾随唤醒（#3244 复核）：本任务「最后一轮空查」之后、SAQ ``_finish`` 之前仍在
    incomplete 集合里，此间同 key 入队被静默去重——落在这个窗口的标记没有唤醒者。
    故主任务结束时**无条件**补一个 ``agg-tail:{id}:{下一秒}`` 的延迟任务（尾随任务仅在
    确有消费时继续补），它在窗口关闭后启动并排空。key 取调度秒，与正在运行的尾随
    任务不同键，不会被其去重。正常唤醒路径不变（无攒批窗口，§7-1）。
    """
    from backend.services.plan_run_finalization import drain_plan_run_aggregation_sync

    logger.info(
        "saq_aggregate_plan_run_start plan_run=%d tail=%s", plan_run_id, tail,
    )
    try:
        consumed = await asyncio.to_thread(
            drain_plan_run_aggregation_sync, int(plan_run_id),
        )
    except Exception:
        logger.exception("saq_aggregate_plan_run_failed plan_run=%d", plan_run_id)
        raise
    if not tail or consumed:
        await _enqueue_aggregation_tail(int(plan_run_id))
    logger.info("saq_aggregate_plan_run_done plan_run=%d", plan_run_id)


async def _enqueue_aggregation_tail(plan_run_id: int) -> None:
    """补一个下一秒启动的尾随聚合任务（失败只告警：reconciler 仍兜底）。"""
    due = int(time.time()) + 1
    try:
        await get_queue().enqueue(
            SaqJob(
                function="aggregate_plan_run_task",
                kwargs={"plan_run_id": plan_run_id, "tail": True},
                key=f"agg-tail:{plan_run_id}:{due}",
                scheduled=due,
                timeout=120,
                retries=3,
                retry_delay=2.0,
            )
        )
    except Exception as exc:
        logger.warning(
            "aggregate_tail_enqueue_failed plan_run=%s err=%s", plan_run_id, exc,
        )


async def send_notification_task(
    ctx: dict, *, event_type: str, context: dict
) -> None:
    """Dispatch notification to configured channels (webhook, DingTalk, email).

    Runs synchronously inside the async task because the underlying
    ``dispatch_notification`` opens its own DB session and makes blocking
    HTTP calls — acceptable for a worker thread.

    Channel delivery failures raise ``NotificationDeliveryError`` (#1117) so
    SAQ retries; successful channels are skipped on retry via log context.
    """
    from backend.services.notification_service import dispatch_notification

    logger.info("saq_notification_start event_type=%s", event_type)
    try:
        await asyncio.to_thread(dispatch_notification, event_type, context)
    except Exception:
        logger.exception("saq_notification_failed event_type=%s", event_type)
        raise
    logger.info("saq_notification_done event_type=%s", event_type)


async def publish_control_command(
    ctx: dict, *, host_id: str, command: str, payload: dict | None = None
) -> None:
    """Publish a control command (abort / pause / backpressure) to an agent via SocketIO."""
    logger.info(
        "saq_control_command host_id=%s command=%s", host_id, command,
    )
    try:
        from backend.realtime.socketio_server import get_sio
        sio = get_sio()
        await sio.emit("control", {
            "command": command,
            "payload": payload or {},
        }, namespace="/agent", room=f"agent:{host_id}")
        logger.info("saq_control_command_sent host_id=%s command=%s", host_id, command)
    except Exception:
        logger.exception("saq_control_command_failed host_id=%s command=%s", host_id, command)
        raise


async def precheck_and_dispatch_task(ctx: dict, *, plan_run_id: int) -> None:
    """ADR-0021 — Run the dispatch gate for ``plan_run_id``.

    Defers to :func:`backend.services.plan_precheck.precheck_and_dispatch_task`
    to keep the heavy logic out of this module's import surface.
    """
    from backend.services.plan_precheck import (
        precheck_and_dispatch_task as _impl,
    )
    await _impl(ctx, plan_run_id=plan_run_id)


async def plan_admission_task(ctx: dict, *, plan_run_id: int, attempt_id: str) -> None:
    """ADR-0026 Step 4 — one V2 admission attempt (slow verify + short tx)."""
    from backend.services.admission_pump import plan_admission_task as _impl
    await _impl(ctx, plan_run_id=plan_run_id, attempt_id=attempt_id)


def _is_plan_run_terminal_window_ready(plan_run_id: int) -> bool:
    """检查 PlanRun 是否已达终态且存在 ended_at（#3935 扩窗合并前置条件）。"""
    db = SessionLocal()
    try:
        return _dedup_scan_service._manual_window_allowed(db.get(PlanRun, plan_run_id))
    finally:
        db.close()


def _query_hosts_for_scan(
    plan_run_id: int,
    is_final: bool = False,
    allow_retired: bool = False,
    target_host_ids: Collection[str] | None = None,
) -> tuple[list[tuple[str, dict]], list[str], list[str], dict[str, set[str]]]:
    """同步查询 scan_task 所需的 host + scan_now payload，由 asyncio.to_thread 调用。

    默认下发对象是本 PlanRun 涉及的全部 host；若传入 ``target_host_ids``（定向补扫），
    则仅保留该主机子集，其余 host 不下发 ``scan_now``，也不计入本轮完备性等待。
    每台目标主机仍收到同一份跨主机设备名单。
    ADR-0038 D5：退役主机仅在显式 admin 触发（``allow_retired=True``，由手动路由
    透传）时进入目标；否则计入 ``skipped_retired`` 如实返回，不静默丢弃。

    第四个返回值是完备性期望集 ``{host_id: {平台分区}}``——ADR-0032 B1
    「MTK/UNISOC **分区各自**完备性判定」：按各目标 host 在本 PlanRun 中持有的设备
    平台构成派生（见 ``load_expected_scan_platforms``），而不是「每个 host 都要所有
    平台」。
    """
    from backend.core.database import SessionLocal
    from backend.services.plan_run_scan_scope import (
        build_scan_now_payload,
        classify_recycle_targets,
        iter_plan_run_scan_hosts,
        load_expected_scan_platforms,
    )

    db = SessionLocal()
    try:
        host_rows = iter_plan_run_scan_hosts(db, plan_run_id)
        if target_host_ids:
            wanted = {str(h).strip() for h in target_host_ids if str(h).strip()}
            host_rows = [row for row in host_rows if row[0] in wanted]
        targets, skipped_offline_rows, skipped_retired_rows = classify_recycle_targets(
            host_rows, allow_retired=allow_retired,
        )
        triggered = [
            (
                host_id,
                build_scan_now_payload(db, plan_run_id, host_id, is_final=is_final),
            )
            for host_id in targets
        ]
        expected = load_expected_scan_platforms(db, plan_run_id, targets)
        return (
            triggered,
            [row["host_id"] for row in skipped_offline_rows],
            [row["host_id"] for row in skipped_retired_rows],
            expected,
        )
    finally:
        db.close()


async def scan_task(
    ctx: dict, *, plan_run_id: int, is_final: bool = False,
    allow_retired: bool = False,
    fact_round_id: int | None = None,
    target_host_ids: list[str] | None = None,
    skip_upload_mark: bool = False,
) -> None:
    """ADR-0025 Sprint 4: 归档-2 向各 ONLINE agent 下发 scan_now → 轮询 NFS → 注册 DB → enqueue upload_task → enqueue merge_task。

    1. emit scan_now to each ONLINE agent
    2. poll NFS dedup/{plan_run_id}/ for *_org.xls files (max 300s)
    3. call run_scan_sync to register artifacts in plan_run_artifact
    4. enqueue upload_task then merge_task (merge_task chains extract_task on
       success; events via EventUploader/DLE)
    """
    from backend.realtime.socketio_server import call_agent_control, call_shadow_scan_control

    if fact_round_id is not None:
        dispatches = await asyncio_to_thread(shadow_scan_rounds.prepare_shadow_scan, plan_run_id, fact_round_id)
        for dispatch in dispatches:
            required_instance_id = await asyncio_to_thread(
                shadow_scan_rounds.verify_shadow_scan_dispatch,
                plan_run_id, fact_round_id, dispatch,
            )
            if required_instance_id is None:
                await asyncio_to_thread(
                    shadow_scan_rounds.reject_shadow_scan_dispatch, plan_run_id, fact_round_id, dispatch,
                )
                continue
            acked = await call_shadow_scan_control(
                dispatch.host_id,
                payload=dispatch.payload,
                required_instance_id=required_instance_id,
            )
            if acked is None:
                await asyncio_to_thread(
                    shadow_scan_rounds.reject_shadow_scan_dispatch, plan_run_id, fact_round_id, dispatch,
                )
            elif not acked:
                logger.warning("shadow_scan_no_ack round=%d host=%s", fact_round_id, dispatch.host_id)
        return

    logger.info("saq_scan_start plan_run=%d final=%s", plan_run_id, is_final)

    # ADR-0062 D3 第 1 条（#4043）：旧链的第一个受模式影响的动作就是向 Agent 下发 scan_now
    # （随后才有报表、登记与分流）。模式决定必须在下发之前独立提交，不能等 merge/extract
    # 或影子轮再补写——否则旧链已经按「无记录=现行」分流过一次。
    #
    # 返回值必须被消费（规划裁决第 2、3 项）：只「写过一次模式」不构成放行，本入口接下来做
    # 什么由这次结论决定——
    #   · DEDUP_FIRST：本分区（MTK / UNISOC）的扫描由已登记的事实轮次下发（D3/D4），旧 scan_now
    #     不得再扫本分区；没有其它现行分区要照顾的运行直接不下发。
    #   · 候选等待能力证据：既不能进新链也不能进旧链，没有其它现行分区的运行同样不下发。
    #   · 混合运行还有其它现行分区要扫：旧 scan_now 必须照发（另一平台现行扫描不能被停），因此这次
    #     下发在发之前先落「旧链扫描已下发/在途」的库内痕迹——报表还没登记也要落，之后任何
    #     入场都只能固化 CURRENT（裁决第 1 项：一旦进入现行链就失去本次准入资格）。
    actions = await asyncio.to_thread(
        partition_mode_admission.partition_actions_at_entry,
        plan_run_id,
        entrypoint=partition_mode_admission.ENTRY_SCAN_TASK,
    )
    blocked_platforms = {
        plat for plat, act in actions.items()
        if act.mode == facts.PARTITION_MODE_DEDUP_FIRST or act.held
    }
    held_platforms = sorted(plat for plat, act in actions.items() if act.held)
    if blocked_platforms:
        # 本分区不能被旧链扫描：看这个运行还有没有**别的**现行分区必须靠这次 scan_now 交付。
        others = await asyncio.to_thread(
            partition_mode_admission.other_current_partitions,
            plan_run_id,
            exclude_platforms=blocked_platforms,
        )
        if not others:
            logger.info(
                "saq_scan_skip_legacy_for_partition plan_run=%d blocked_platforms=%s held_platforms=%s",
                plan_run_id,
                ",".join(sorted(blocked_platforms)),
                ",".join(held_platforms),
            )
            return
        for held_plat in held_platforms:
            # 混合运行：另一侧现行扫描不能停，而旧 scan_now 会触达本主机；因此在**下发之前**
            # 先落库内痕迹：此后该候选分区的任何入场都只能固化 CURRENT，不等报表登记。
            await asyncio.to_thread(
                partition_mode_admission.mark_legacy_scan_dispatched,
                plan_run_id,
                entrypoint=partition_mode_admission.ENTRY_SCAN_TASK,
                platform=held_plat,
            )
            logger.warning(
                "saq_scan_candidate_eligibility_forfeited plan_run=%d platform=%s reason=%s "
                "current_partitions=%s",
                plan_run_id, held_plat, actions[held_plat].reason, ",".join(sorted(others)),
            )

    # Watermark for this round's completeness check, taken before scan_now goes
    # out: artifacts registered earlier belong to a previous incremental round.
    round_started_at = datetime.now(timezone.utc)
    scan_round_id = round_started_at.isoformat()

    normalized_targets = sorted(
        {str(h).strip() for h in (target_host_ids or ()) if str(h).strip()}
    )

    try:
        if normalized_targets:
            triggered_rows, skipped, skipped_retired, expected = await asyncio.to_thread(
                _query_hosts_for_scan,
                plan_run_id,
                is_final,
                allow_retired,
                normalized_targets,
            )
        else:
            triggered_rows, skipped, skipped_retired, expected = await asyncio.to_thread(
                _query_hosts_for_scan, plan_run_id, is_final, allow_retired,
            )
        triggered = [host_id for host_id, _payload in triggered_rows]
        not_acked: list[str] = []
        for host_id, payload in triggered_rows:
            acked = await call_agent_control(host_id, "scan_now", payload=payload)
            if not acked:
                not_acked.append(host_id)

        logger.info(
            "saq_scan_dispatched plan_run=%d triggered=%d skipped=%d "
            "skipped_retired=%d not_acked=%d",
            plan_run_id, len(triggered), len(skipped),
            len(skipped_retired), len(not_acked),
        )
        if not_acked:
            logger.warning(
                "saq_scan_emit_no_ack plan_run=%d hosts=%s",
                plan_run_id, ",".join(sorted(not_acked)),
            )
    except Exception:
        logger.exception("saq_scan_failed plan_run=%d", plan_run_id)
        raise

    if triggered:
        from backend.services.dedup_scan import (
            record_scan_archive_state,
            run_scan_sync,
            scan_completeness,
        )

        poll_interval = _scan_poll_interval_seconds()
        poll_budget = _scan_poll_max_wait_seconds(len(triggered))
        elapsed = 0
        registered = 0
        completeness = None
        n_hosts = len(triggered)
        # Completeness is counted per (host, platform) pair (#1071 语义 + ADR-0032 B1
        # 「分区各自完备性判定」): MTK arriving first must not satisfy the barrier
        # before UNISOC uploads land, but a host that only owns MTK devices must not
        # be required to deliver a UNISOC report it can never produce.
        # Scoped to this round's triggered set and since watermark (reuse of
        # plan_run_id on incremental scans).
        n_units = sum(len(set(platforms)) for platforms in expected.values())
        logger.info(
            "saq_scan_poll_budget plan_run=%d hosts=%d budget=%ds interval=%ds units=%d",
            plan_run_id, n_hosts, poll_budget, poll_interval, n_units,
        )
        if n_units == 0:
            # 期望集为空：本 PlanRun 没有任何可产出 scan 产物的平台设备（例如只有
            # 尚无采集实现的 QCOM）。仍跑一次注册以登记已存在的产物，但不等。
            logger.info(
                "saq_scan_no_expected_platforms plan_run=%d hosts=%d",
                plan_run_id, n_hosts,
            )

        async def _refresh_completeness():
            return await asyncio_to_thread(
                scan_completeness, plan_run_id, expected, since=round_started_at,
            )

        async def _poll_until(deadline: int) -> None:
            nonlocal elapsed, registered, completeness
            while elapsed < deadline:
                await asyncio_sleep(poll_interval)
                elapsed += poll_interval
                n_new = await asyncio_to_thread(
                    run_scan_sync, plan_run_id, scan_round_id=scan_round_id,
                    expected_hosts=triggered,
                )
                if n_new:
                    registered += int(n_new)
                completeness = await _refresh_completeness()
                if completeness.complete:
                    return
                logger.info(
                    "saq_scan_poll plan_run=%d elapsed=%ds hosts=%d/%d artifacts=%d "
                    "units=%d/%d",
                    plan_run_id, elapsed, completeness.hosts_with_artifacts, n_hosts,
                    registered, completeness.units_satisfied, n_units,
                )

        await _poll_until(poll_budget)

        # #732: near-complete fleets get one grace window for stragglers.
        if completeness is not None and not completeness.complete:
            grace = _scan_poll_grace_seconds(
                completeness.units_satisfied, completeness.units_expected,
            )
            if grace > 0:
                logger.info(
                    "saq_scan_poll_grace plan_run=%d hosts=%d/%d grace=%ds units=%d/%d",
                    plan_run_id, completeness.hosts_with_artifacts, n_hosts, grace,
                    completeness.units_satisfied, completeness.units_expected,
                )
                await _poll_until(elapsed + grace)

        # Poll exhausted with some units still missing: retry once so an _org.xls
        # that landed inside the last interval still gets registered and merged.
        if completeness is not None and not completeness.complete:
            n_final = await asyncio_to_thread(
                run_scan_sync, plan_run_id, scan_round_id=scan_round_id,
                expected_hosts=triggered,
            )
            if n_final:
                registered += int(n_final)
                completeness = await _refresh_completeness()

        hosts_done = completeness.hosts_with_artifacts if completeness else 0
        units_done = completeness.units_satisfied if completeness else 0
        logger.info(
            "saq_scan_registered plan_run=%d hosts=%d/%d artifacts=%d waited=%ds units=%d/%d",
            plan_run_id, hosts_done, n_hosts, registered, elapsed, units_done, n_units,
        )

        # Agent-side scan failures only log locally, so a fleet-wide
        # misconfiguration otherwise ends as a SUCCESS run with no report at all.
        if n_units > 0 and units_done == 0:
            logger.error(
                "saq_scan_no_artifacts plan_run=%d hosts_triggered=%d waited=%ds",
                plan_run_id, n_hosts, elapsed,
            )
        elif units_done < n_units:
            # Deliberately still chained: a report covering the hosts that did
            # deliver beats no report at all, which is the failure mode this
            # whole path exists to remove. The shortfall has to be loud instead.
            logger.warning(
                "saq_scan_partial_artifacts plan_run=%d hosts=%d/%d waited=%ds units=%d/%d",
                plan_run_id, hosts_done, n_hosts, elapsed, units_done, n_units,
            )
        if normalized_targets:
            # 定向补扫不得覆盖全池 run_context.archive 或翻转 result_summary.scan_failed；
            # 单列 targeted_scan 段留痕，不破坏全池完备性展示。
            try:
                await asyncio_to_thread(
                    _write_run_context_sync,
                    plan_run_id,
                    "targeted_scan",
                    {
                        "scan_round_id": scan_round_id,
                        "target_host_ids": normalized_targets,
                        "hosts_triggered": n_hosts,
                        "scan_artifacts_registered": registered,
                        "hosts_with_artifacts": hosts_done,
                        "hosts_not_acked": len(not_acked),
                        "units_satisfied": units_done,
                        "units_expected": n_units,
                        "hosts_expected": (completeness.hosts_expected if completeness else 0),
                    },
                )
            except Exception:
                logger.exception(
                    "saq_scan_targeted_context_write_failed plan_run=%d", plan_run_id,
                )
        else:
            await asyncio_to_thread(
                record_scan_archive_state,
                plan_run_id,
                hosts_triggered=n_hosts,
                artifacts_registered=registered,
                hosts_with_artifacts=hosts_done,
                hosts_not_acked=len(not_acked),
                # #2271：unit 计数一并落库（前端阶段判定以它为准），并带上「期望 host 数」
                # ——hosts_triggered 是它的超集，拿 triggered 当分母会永远追不上。
                units_satisfied=units_done,
                units_expected=n_units,
                hosts_expected=(completeness.hosts_expected if completeness else 0),
            )

    from backend.core.task_queue import get_queue
    from saq import Job as SaqJob

    try:
        queue = get_queue()
        if skip_upload_mark:
            logger.info(
                "saq_scan_skip_upload_mark plan_run=%d targets=%s",
                plan_run_id, ",".join(normalized_targets),
            )
            await asyncio_to_thread(
                _write_run_context_sync,
                plan_run_id,
                "upload_mark",
                {
                    "scan_round_id": scan_round_id,
                    "marked": 0,
                    "skipped": True,
                    "marked_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        else:
            upload_kwargs: dict[str, object] = {
                "plan_run_id": plan_run_id,
                "scan_round_id": scan_round_id,
            }
            if normalized_targets:
                upload_kwargs["target_host_ids"] = normalized_targets
            await _enqueue_or_raise(
                queue,
                SaqJob(
                    function="upload_task",
                    kwargs=upload_kwargs,
                    key=_saq_round_key("upload", plan_run_id, scan_round_id),
                    timeout=600,
                    retries=2,
                    retry_delay=10.0,
                    retry_backoff=True,
                ),
                plan_run_id=plan_run_id,
                what="upload_task",
            )
        should_enqueue_merge = True
        merge_kwargs: dict[str, object] = {
            "plan_run_id": plan_run_id,
            "scan_round_id": scan_round_id,
            "round_started_at": round_started_at.isoformat(),
        }
        if normalized_targets:
            # 定向补扫只产出部分 host 的本轮报表：仅当 PlanRun 已达终态且有 ended_at 时
            # 启用 include_late_hosts=True 合并本轮新报表 + 其余主机终态窗内最新报表；
            # 运行中（无终态扩窗条件）禁止拿单机子集覆写全池增量 merge 报表。
            if await asyncio_to_thread(_is_plan_run_terminal_window_ready, plan_run_id):
                merge_kwargs["include_late_hosts"] = True
            else:
                should_enqueue_merge = False
                logger.warning(
                    "saq_scan_targeted_skip_merge_non_terminal plan_run=%d targets=%s",
                    plan_run_id, ",".join(normalized_targets),
                )
        if should_enqueue_merge:
            logger.info("saq_scan_enqueue_upload_and_merge plan_run=%d", plan_run_id)
            await _enqueue_or_raise(
                queue,
                SaqJob(
                    function="merge_task",
                    kwargs=merge_kwargs,
                    key=_saq_round_key("merge", plan_run_id, scan_round_id),
                    timeout=_MERGE_TASK_SAQ_TIMEOUT,
                    retries=2,
                    retry_delay=10.0,
                    retry_backoff=True,
                ),
                plan_run_id=plan_run_id,
                what="merge_task",
            )
    except Exception as e:
        logger.error("saq_scan_enqueue_followup_failed plan_run=%d: %s", plan_run_id, e)
        raise

    logger.info("saq_scan_done plan_run=%d", plan_run_id)


def _effective_platform_sql(column: str) -> str:
    """SQL 表达式：空/UNKNOWN 平台归入 ``mtk``，其余取小写去空白（#4601-4）。"""
    normalized = f"lower(trim(coalesce({column}, '')))"
    return (
        f"CASE WHEN {normalized} IN ('', 'unknown') "
        f"THEN 'mtk' ELSE {normalized} END"
    )


async def upload_task(
    ctx: dict,
    *,
    plan_run_id: int,
    scan_round_id: str | None = None,
    target_host_ids: list[str] | None = None,
) -> None:
    """ADR-0028 方案 A：scan 后标记有效事件为 UPLOAD_PENDING，由 Agent EventUploader 上送。

    只上送 scan xls Path 列引用的有效事件（过滤模型——CIFS 只收精选子集）。
    EventUploader 轮询 state=UPLOAD_PENDING 的事件并执行 copytree。

    #381: 标记完成后写 ``run_context.upload_mark``（round 级水位线）——
    merge_task 据此区分「标记前 pending==0」（乱序假就绪）与「标记后真的传完」。
    #4495: 定向补扫透传 ``target_host_ids`` 时，仅读取目标主机产物并只更新目标主机的 DLE，
    避免补扫单机意外触发全池 24 台主机的 UPLOAD_PENDING 洪峰。
    """
    from backend.core.database import SessionLocal
    from backend.services.dedup_extract import collect_upload_event_dir_names

    normalized_targets = sorted(
        {str(h).strip() for h in (target_host_ids or ()) if str(h).strip()}
    )
    logger.info(
        "saq_upload_start plan_run=%d targets=%s",
        plan_run_id, ",".join(normalized_targets),
    )

    # 同上：标记 UPLOAD_PENDING 就是旧链上传的分流点（D8 第 6 条），先去重分区不得被标记。
    # upload_task 也会被单独重试/重放，所以这里再判一次，不等 scan_task 的结果；结论同样要
    # 被消费：候选等待能力证据期间，候选分区也不能被标记（规划裁决第 2 项），其它现行分区照旧。
    upload_actions = await asyncio.to_thread(
        partition_mode_admission.partition_actions_at_entry,
        plan_run_id,
        entrypoint=partition_mode_admission.ENTRY_UPLOAD_TASK,
    )
    held_platforms = sorted(plat for plat, act in upload_actions.items() if act.held)
    if held_platforms:
        others = await asyncio.to_thread(
            partition_mode_admission.other_current_partitions,
            plan_run_id,
            exclude_platforms=held_platforms,
        )
        if not others:
            # 候选等待且没有别的现行分区：整段跳过，连「本轮标记了 0 个」的水位线都不写——
            # 写它就等于把还在等待的候选登记成已经走过旧链（裁决第 1 项的反向要求）。
            logger.info(
                "saq_upload_skip_candidate_partition plan_run=%d held_platforms=%s",
                plan_run_id, ",".join(held_platforms),
            )
            return

    try:
        def _mark() -> int:
            db = SessionLocal()
            try:
                if normalized_targets:
                    event_dir_names = collect_upload_event_dir_names(
                        db, plan_run_id, target_host_ids=normalized_targets,
                    )
                else:
                    event_dir_names = collect_upload_event_dir_names(db, plan_run_id)
                if not event_dir_names:
                    logger.info("saq_upload_no_event_dirs plan_run=%d", plan_run_id)
                    return 0

                # Build LIKE patterns from dir basenames (#389: escape wildcards)
                from sqlalchemy import text as sa_text
                patterns = [f"%/{_escape_like(d)}" for d in event_dir_names]
                clauses = " OR ".join(
                    ["device_log_event.local_path LIKE :p%d ESCAPE '\\'" % i for i in range(len(patterns))]
                )
                params: dict[str, object] = {"p%d" % i: p for i, p in enumerate(patterns)}
                state_list = ", ".join(f"'{s}'" for s in _MARKABLE_EVENT_STATES)

                host_clause = ""
                if normalized_targets:
                    host_placeholders = ", ".join(
                        f":h{i}" for i in range(len(normalized_targets))
                    )
                    for i, host_id in enumerate(normalized_targets):
                        params[f"h{i}"] = host_id
                    host_clause = f"AND device_log_event.host_id IN ({host_placeholders}) "

                hold_clause = ""
                if held_platforms:
                    safe_held = [
                        p for p in held_platforms
                        if p in partition_mode_admission.SUPPORTED_DEDUP_FIRST_PLATFORMS
                    ]
                    if safe_held:
                        held_literals = ", ".join(f"'{p}'" for p in safe_held)
                        hold_clause = (
                            f"AND {_effective_platform_sql('device_log_event.platform')} "
                            f"NOT IN ({held_literals}) "
                        )
                result = db.execute(
                    sa_text(
                        f"UPDATE device_log_event SET state = 'UPLOAD_PENDING', "
                        f"updated_at = now() "
                        f"WHERE state IN ({state_list}) AND plan_run_id = :pid "
                        f"{host_clause}{hold_clause}AND ({clauses}) "
                        f"AND NOT EXISTS ("
                        f"SELECT 1 FROM partition_mode pm "
                        f"WHERE pm.plan_run_id = device_log_event.plan_run_id "
                        f"AND {_effective_platform_sql('pm.platform')} = "
                        f"{_effective_platform_sql('device_log_event.platform')} "
                        f"AND pm.mode = 'DEDUP_FIRST')"
                    ),
                    {"pid": plan_run_id, **params},
                )
                db.commit()
                marked = result.rowcount
                logger.info(
                    "saq_upload_marked plan_run=%d marked=%d dirs=%d targets=%s held_platforms=%s",
                    plan_run_id, marked, len(event_dir_names),
                    ",".join(normalized_targets), ",".join(held_platforms),
                )
                return marked
            finally:
                db.close()

        marked = await asyncio_to_thread(_mark)

        def _write_mark() -> None:
            from backend.services.plan_run_context import write_run_context_section

            db = SessionLocal()
            try:
                write_run_context_section(db, plan_run_id, "upload_mark", {
                    "scan_round_id": scan_round_id,
                    "marked": marked,
                    "marked_at": datetime.now(timezone.utc).isoformat(),
                })
            finally:
                db.close()

        await asyncio_to_thread(_write_mark)
    except Exception:
        logger.exception("saq_upload_failed plan_run=%d", plan_run_id)
        raise

    logger.info("saq_upload_done plan_run=%d marked=%d", plan_run_id, marked)


async def _enqueue_extract_task(
    plan_run_id: int, scan_round_id: str | None = None,
) -> None:
    """enqueue extract_task（merge 成功后等待 DLE REMOTE，再链式 extract）。"""
    from backend.core.task_queue import get_queue
    from saq import Job as SaqJob

    queue = get_queue()
    await _enqueue_or_raise(
        queue,
        SaqJob(
            function="extract_task",
            kwargs={"plan_run_id": plan_run_id},
            key=_saq_round_key("extract", plan_run_id, scan_round_id),
            timeout=300,
            retries=2,
            retry_delay=10.0,
            retry_backoff=True,
        ),
        plan_run_id=plan_run_id,
        what="extract_task",
    )
    logger.info("saq_enqueued_extract plan_run=%d", plan_run_id)


async def _wait_for_upload_mark(plan_run_id: int, scan_round_id: str | None) -> bool:
    """#381: 等 upload_task 写入本轮 ``run_context.upload_mark`` 水位线。

    SAQ worker 并发 10，merge_task 可能先于 upload_task 的标记 UPDATE 到达；
    不等水位线的话 ``pending == 0`` 是「还没标」的假就绪（事件仍在 LOCAL，
    不计入 pending）→ 空 extract 的 SUCCESS 空报表。

    返回 False 表示本轮标记未确认（超时或读库失败）。调用方仍可 best-effort
    继续 merge/extract，但不得把 ``upload_summary.ready`` 写成 true（#1079）。
    """
    if scan_round_id is None:
        # 无 round 作用域（旧触发路径/测试）——没有可匹配的水位线，直接放行。
        return True

    from backend.core.database import SessionLocal
    from backend.models.plan_run import PlanRun

    def _mark_round_done() -> bool:
        db = SessionLocal()
        try:
            pr = db.get(PlanRun, plan_run_id)
            rc = pr.run_context if pr is not None else None
            if isinstance(rc, dict):
                mark = rc.get("upload_mark")
                if isinstance(mark, dict) and mark.get("scan_round_id") == scan_round_id:
                    return True
            return False
        finally:
            db.close()

    elapsed = 0
    while elapsed < _UPLOAD_MARK_WAIT_MAX:
        try:
            if await asyncio_to_thread(_mark_round_done):
                return True
        except Exception:
            # 水位线只是排序护栏：读库失败不得拖垮/拖住 merge_task。
            logger.exception("saq_merge_upload_mark_read_failed plan_run=%d", plan_run_id)
            return False
        await asyncio_sleep(_UPLOAD_WAIT_INTERVAL)
        elapsed += _UPLOAD_WAIT_INTERVAL
    return False


async def _wait_for_remote_device_log_events(plan_run_id: int) -> bool:
    """连续上送模式：轮询 plan_run 关联事件是否全部 REMOTE/ARCHIVED。"""
    from backend.core.database import SessionLocal
    from backend.services.device_log_event import count_pending_upload_events

    elapsed = 0
    while elapsed < _UPLOAD_WAIT_MAX:
        def _pending() -> int:
            db = SessionLocal()
            try:
                return count_pending_upload_events(db, plan_run_id)
            finally:
                db.close()

        pending = await asyncio_to_thread(_pending)
        if pending == 0:
            return True
        logger.info(
            "saq_upload_continuous_wait plan_run=%d pending=%d elapsed=%ds",
            plan_run_id, pending, elapsed,
        )
        await asyncio_sleep(_UPLOAD_WAIT_INTERVAL)
        elapsed += _UPLOAD_WAIT_INTERVAL
    return False


async def _count_remote_device_log_events(plan_run_id: int) -> int:
    from backend.core.database import SessionLocal
    from backend.services.device_log_event import count_remote_events

    def _count() -> int:
        db = SessionLocal()
        try:
            return count_remote_events(db, plan_run_id)
        finally:
            db.close()

    return await asyncio_to_thread(_count)


def _summarize_upload_sync(plan_run_id: int) -> dict:
    """同步统计 plan_run 事件上送进度（供 run_context.upload_summary）。"""
    from backend.core.database import SessionLocal
    from backend.services.device_log_event import summarize_upload_states

    db = SessionLocal()
    try:
        return summarize_upload_states(db, plan_run_id)
    finally:
        db.close()


def _write_run_context_sync(plan_run_id: int, section: str, value: dict) -> None:
    """同步写 PlanRun.run_context 分段（SAQ 线程池内执行）。"""
    from backend.core.database import SessionLocal
    from backend.services.plan_run_context import write_run_context_section

    db = SessionLocal()
    try:
        write_run_context_section(db, plan_run_id, section, value)
    finally:
        db.close()


async def merge_task(
    ctx: dict,
    *,
    plan_run_id: int,
    scan_round_id: str | None = None,
    round_started_at: str | None = None,
    include_late_hosts: bool = False,
) -> None:
    """ADR-0025 Sprint 4: 归档-2 集中合并（-merge_files 各 agent _org.xls）。

    #4296 U3 / ADR-0070 D5.2：``run_merge_for_partitions_sync`` → ``run_merge_sync``
    自动读取快照 ``auto_merge_on_fail``（非人工中止 FAILED 等价 ``allow_failed``）。
    定向补扫在终态 run 上透传 ``include_late_hosts=True``，合并补扫主机新报表与
    其余主机终态窗内最新报表。
    """
    from backend.services.dedup_scan import run_merge_for_partitions_sync

    round_dt = None
    if round_started_at:
        try:
            round_dt = datetime.fromisoformat(round_started_at.replace("Z", "+00:00"))
        except ValueError:
            logger.warning(
                "saq_merge_invalid_round_started_at plan_run=%d value=%r",
                plan_run_id, round_started_at,
            )

    logger.info("saq_merge_start plan_run=%d round=%s", plan_run_id, scan_round_id)
    try:
        # #1123：merge 是长跑同步段（工具子进程 + 汇总写盘）—— SAQ 超时取消
        # coroutine 后线程会继续跑完，重试必须等它结束而不是叠上去。
        # allow_failed 默认 False；auto_merge_on_fail 由 run_merge_sync 内解析。
        extra_merge_kwargs = {"include_late_hosts": True} if include_late_hosts else {}
        result = await _run_sync_exclusive(
            f"merge:{plan_run_id}",
            run_merge_for_partitions_sync,
            plan_run_id,
            scan_round_id=scan_round_id,
            round_started_at=round_dt,
            what="merge",
            plan_run_id=plan_run_id,
            **extra_merge_kwargs,
        )
    except Exception:
        logger.exception("saq_merge_failed plan_run=%d", plan_run_id)
        raise
    logger.info("saq_merge_done plan_run=%d", plan_run_id)

    # #697: FAILED 自动 skip 与工具真失败分离——前者写 upload_summary 后正常结束。
    if result == "skipped_failed":
        upload_summary = await asyncio_to_thread(_summarize_upload_sync, plan_run_id)
        upload_summary["ready"] = False
        upload_summary["incomplete_reason"] = "merge_skipped_failed_plan_run"
        await asyncio_to_thread(
            _write_run_context_sync,
            plan_run_id,
            "upload_summary",
            upload_summary,
        )
        logger.info(
            "saq_merge_skipped_failed_plan_run plan_run=%d — upload_summary written",
            plan_run_id,
        )
        return

    if result != "ok":
        # #1527: merge 全平台失败（result="" 非 "ok"）不得静默 return——
        # SAQ 视 job 成功、extract 永不入队、PlanRun 永久 RUNNING，且日志仅
        # INFO 监控无感（违反「失败必须收敛到 failed」）。对齐同函数异常
        # 路径：ERROR + raise，让 SAQ 标记失败并触发重试。
        logger.error(
            "saq_merge_all_platforms_failed plan_run=%d result=%r",
            plan_run_id, result,
        )
        raise RuntimeError(
            f"merge all platforms failed for plan_run {plan_run_id}: result={result!r}"
        )

    # #381 / #1079: 先等本轮标记水位线，再判定 pending——否则标记前的
    # pending==0（LOCAL 不计入 pending）会让 ready 假阳。
    mark_ready = await _wait_for_upload_mark(plan_run_id, scan_round_id)
    if not mark_ready:
        logger.warning(
            "saq_merge_upload_mark_timeout plan_run=%d round=%s — "
            "continuing best-effort but ready=false",
            plan_run_id, scan_round_id,
        )

    events_ready = await _wait_for_remote_device_log_events(plan_run_id)
    if not events_ready:
        logger.warning(
            "saq_merge_extract_best_effort plan_run=%d reason=upload_not_ready",
            plan_run_id,
        )

    # 就绪 = 本轮标记已确认 且 无 in-flight 上送。标记超时不得 ready=true。
    upload_ready = mark_ready and events_ready

    # 无论是否等齐，都把上送进度落到 run_context（#300 P3-2）：
    # 缺口（pending/failed/LOCAL/mark_timeout）在汇总页可见，不再只能翻日志。
    upload_summary = await asyncio_to_thread(_summarize_upload_sync, plan_run_id)
    upload_summary["ready"] = upload_ready
    upload_summary["mark_ready"] = mark_ready
    upload_summary["events_ready"] = events_ready
    if not mark_ready:
        upload_summary["incomplete_reason"] = "upload_mark_timeout"
        upload_summary["compensation"] = "best_effort_extract"
    elif not events_ready:
        upload_summary["incomplete_reason"] = "upload_events_pending"
        upload_summary["compensation"] = "best_effort_extract"
    await asyncio_to_thread(
        _write_run_context_sync,
        plan_run_id,
        "upload_summary",
        upload_summary,
    )

    n_devices = await _count_remote_device_log_events(plan_run_id)
    if n_devices == 0:
        logger.warning(
            "saq_merge_extract_best_effort plan_run=%d reason=devices_empty_or_timeout",
            plan_run_id,
        )

    try:
        await _enqueue_extract_task(plan_run_id, scan_round_id=scan_round_id)
    except Exception as e:
        logger.error(
            "saq_merge_enqueue_extract_failed plan_run=%d: %s",
            plan_run_id, e,
        )
        raise


def _run_extract_sync(plan_run_id: int) -> int:
    """同步执行 extract（NFS 文件拷贝），由 asyncio.to_thread 调用。"""
    from backend.services.dedup_extract import run_extract_sync

    return run_extract_sync(plan_run_id)


async def extract_task(ctx: dict, *, plan_run_id: int) -> None:
    """ADR-0025 Sprint 4 归档-3: copy devices/ + merge xls → jira/{plan_run_id}/

    所有同步文件 IO（NFS 拷贝、DB 查询）通过 asyncio.to_thread 在线程池中执行，
    不阻塞事件循环。NFS 挂载点超时/中断时事件循环保持响应。
    """
    logger.info("saq_extract_start plan_run=%d", plan_run_id)
    # #1123：extract 是 NFS 文件拷贝 —— 上一轮线程残留时重叠拷贝可能交错写坏
    # 目标文件，必须互斥而不是叠上去。
    await _run_sync_exclusive(
        f"extract:{plan_run_id}",
        _run_extract_sync,
        plan_run_id,
        what="extract",
        plan_run_id=plan_run_id,
    )


from backend.services.ai_assistant.orchestrator import ai_assistant_turn_task
from backend.services.evidence_publication import copy_spill_publication
from backend.services.shadow_merge import run_shadow_merge

async def shadow_merge_task(ctx: dict, *, plan_run_id: int, fact_round_id: int):
    await asyncio.to_thread(run_shadow_merge, plan_run_id, fact_round_id)


async def evidence_copy_task(ctx: dict, *, publication_id: int):
    """B8 G6：中心侧复制 HddSpill 代表证据（与 Agent 上送同一终态判据）。"""
    await asyncio.to_thread(copy_spill_publication, publication_id)


SAQ_FUNCTIONS = [
    shadow_merge_task,
    evidence_copy_task,
    post_completion_task,
    aggregate_plan_run_task,
    send_notification_task,
    publish_control_command,
    precheck_and_dispatch_task,
    plan_admission_task,
    scan_task,
    upload_task,
    merge_task,
    extract_task,
    ai_assistant_turn_task,
]
