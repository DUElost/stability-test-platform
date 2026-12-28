"""ScanRunner — Agent 本地 scan 执行器（ADR-0025 Sprint 4 Task 1）。

主扫描包装 start_log_scan.py -m 0（AEE_TNE，扫 hdd_root，同步 subprocess.run），
产物 _org.xls 在 hdd_root 下；UploadManager（Task 2）负责上送到控制面 NFS。
`-dedup_org` 仅在 `run_dedup_org()` 中作为对已产出 _org.xls 的二次去重调用，非主扫描模式。

有 ``device_serials`` 时只扫这些 serial 的 `{folder}/{serial}/`（可选
``run_date_stamps`` 再收口到 job 启动日的 MonkeyAEEinfo 目录）。名单是**整个
PlanRun 的设备集合**（可跨多 host）；本 Agent 只在本地 HDD 上找命中的目录，
其它 host 的设备由对应 Agent 扫，控制面 Merge 再汇总。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from .aee.paths import get_aee_local_root, get_aee_nfs_root
from .aee.scan_scope import (
    ScanReportMappingError, dedup_partition_for_platform, load_scan_events,
    report_mapping, scan_sources, stage_spill_inputs,
)
from .contracts.round_report_layout import round_report_dir
from .device_platform import detect_device_platform

try:
    from backend.agent.upload_manager import ShardRegistrationError, UploadManager
except ImportError:  # Agent install layout (no ``backend.`` package)
    from agent.upload_manager import ShardRegistrationError, UploadManager

try:
    from backend.agent.tool_cache import resolve_packaged_scan_tool
except ImportError:  # Agent install layout
    from agent.tool_cache import resolve_packaged_scan_tool

logger = logging.getLogger(__name__)

# 单次 scan/dedup_org 子进程上限。600s 只够小输入：run 1124 的
# 172-21-15-xx（156M AEE 输入、813 个 dbg、73G staging）第二轮在 595s
# 仍停在解压 90%，被 600s 连杀两轮，MTK 报告整机缺失（#3834）。
# 1800s 给大输入留 3 倍余量；超时仍是兜底，避免挂死永久占住 host 扫描槽。
_SCAN_SUBPROCESS_TIMEOUT = 1800

# #1078：staging 根目录名（`.stp-scan/pr{plan_run_id}-<mkdtemp随机>`）。
_STAGING_PARENT_NAME = ".stp-scan"


def reclaim_scan_staging(scan_root: "str | Path | None") -> None:
    """删除一轮扫描的 staging 根（best-effort，永不 raise）。

    Why: staging 里的文件是 HDD 事件目录的**硬链接** —— staging 不清，原事件
         目录被 prune 后磁盘空间仍释放不掉，HDD spill 被架空（#1078）。
    How to apply: 只删 `.stp-scan/` 下 `pr<plan_run_id>-*` 目录；scan_root 指向
                 HDD 根本身（serials 为空走全盘扫描）时**拒绝动手** —— 这是
                 防误删的硬闸，不靠调用方自觉。
    """
    if not scan_root:
        return
    try:
        root = Path(scan_root).resolve()
        if root.parent.name != _STAGING_PARENT_NAME:
            return
        if not (root.name.startswith("pr") and "-" in root.name):
            logger.warning(
                "scan_staging_reclaim_refused path=%s", root,
            )
            return
        if root.is_symlink() or not root.is_dir():
            return
        shutil.rmtree(root)
        logger.info("scan_staging_reclaimed path=%s", root)
    except OSError:
        logger.warning("scan_staging_reclaim_failed root=%s", scan_root, exc_info=True)


def _fresh_zero_result_evidence(
    scan_root: Path, scan_start: float,
) -> tuple[list[tuple[str, int]], list[str]]:
    """Return (result counts, vetoes) from fresh structured files.

    Tool v2.1.1 writes ``Result_*_members.json`` (``rows == []``) and
    ``Result_*_summary.json`` (``counts.aee_result_*_count == 0``) even when it
    produces no ``_org.xls``. Only result-count fields may prove an empty scan:
    ``dbg_count`` is not a result count and only vetoes the proof when it is
    int > 0 (review 6766083327). Logs, stdout and "no xls" are never evidence.
    """
    evidence: list[tuple[str, int]] = []
    vetoes: list[str] = []
    for path in sorted(scan_root.glob("*_members.json")):
        try:
            fresh = path.stat().st_mtime >= scan_start - 1
            data = json.loads(path.read_text(encoding="utf-8")) if fresh else None
        except (OSError, ValueError):
            continue
        if (
            isinstance(data, dict)
            and data.get("schema") == "stp.scan_membership"
            and isinstance(data.get("rows"), list)
        ):
            evidence.append((path.name, len(data["rows"])))
    for path in sorted(scan_root.glob("*_summary.json")):
        try:
            fresh = path.stat().st_mtime >= scan_start - 1
            data = json.loads(path.read_text(encoding="utf-8")) if fresh else None
        except (OSError, ValueError):
            continue
        counts = data.get("counts") if isinstance(data, dict) else None
        if not isinstance(counts, dict):
            continue
        for field in ("aee_result_org_count", "aee_result_final_count"):
            value = counts.get(field)
            if type(value) is int:
                evidence.append((path.name, value))
        # dbg present but zero parsed rows is a tool/extract failure shape, not
        # proof that the host had nothing to scan. It vetoes, never proves.
        dbg_count = counts.get("dbg_count")
        if type(dbg_count) is int and dbg_count > 0:
            vetoes.append(f"{path.name}#dbg_count:{dbg_count}")
    return evidence, vetoes


@dataclass(frozen=True)
class _ScanJob:
    plan_run_id: int
    host_id: str
    is_final: bool
    device_serials: tuple[str, ...] = ()
    run_date_stamps: tuple[str, ...] = ()
    fact_round_id: int | None = None
    spill_inputs: tuple[dict, ...] = ()
    platform: str | None = None
    host_device_serials: tuple[str, ...] | None = None


class ScanRunner:
    """进程级单例；Agent 启动时 configure，scan 任务到来时 run_local_scan。"""

    _instance: Optional["ScanRunner"] = None
    _instance_lock = threading.Lock()
    _SUBPROCESS_TIMEOUT = _SCAN_SUBPROCESS_TIMEOUT
    # One start_log_scan pipeline per host at a time (scan + dedup_org subprocesses).
    _host_scan_semaphore = threading.Semaphore(1)
    _queue_lock = threading.Lock()
    _worker_lock = threading.Lock()
    _pending: OrderedDict[tuple[int, int | None], _ScanJob] = OrderedDict()
    _worker_started = False
    # #739 面② / #2188 D 步：分片登记失败计数（进程级累计，重启清零）——
    # 「文件已落 dedup/、清单未写 _meta」的半交付此前只混在 scan_queue_job_failed
    # 日志里；经心跳上报（main.get_outbox_counts → scan_shard_register_failure_total）
    # 后可按 host 告警。下轮 scan_now 幂等重写自愈，无需 worker 自动重试。
    _shard_register_failures = 0
    _shard_failure_lock = threading.Lock()
    # #3879：伴随映射拒绝计数（进程级累计，重启清零）。被拒报表不上送，
    # 此前平台侧只能看到报表缺失；经心跳上报后可按 host 告警。
    _report_mapping_rejections = 0
    _report_mapping_lock = threading.Lock()

    def __init__(self) -> None:
        self._scan_tool_python: str = ""
        self._scan_tool_script: str = ""
        self._hdd_root: str = ""
        self._side: str = "shanghai"
        self._configured: bool = False
        # 上一轮 run_local_scan 是否发现了本轮工具产出的 0 结果机器可读证明。
        # 只供 run_scan_and_upload 在影子轮登记空回执；现行扫描不消费。
        self._last_empty_result_proof: bool = False

    @classmethod
    def instance(cls) -> "ScanRunner":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def _reset_for_tests(cls) -> None:
        with cls._instance_lock:
            cls._instance = None
        with cls._queue_lock:
            cls._pending.clear()
        with cls._worker_lock:
            cls._worker_started = False
        with cls._shard_failure_lock:
            cls._shard_register_failures = 0
        with cls._report_mapping_lock:
            cls._report_mapping_rejections = 0
        cls._host_scan_semaphore = threading.Semaphore(1)

    @classmethod
    def shard_register_failure_total(cls) -> int:
        """进程级分片登记失败累计（心跳上报口径，重启清零）。"""
        with cls._shard_failure_lock:
            return cls._shard_register_failures

    @classmethod
    def _record_shard_failure(cls) -> None:
        with cls._shard_failure_lock:
            cls._shard_register_failures += 1

    @classmethod
    def report_mapping_rejected_total(cls) -> int:
        """进程级伴随映射拒绝累计（心跳上报口径，重启清零）。"""
        with cls._report_mapping_lock:
            return cls._report_mapping_rejections

    @classmethod
    def _record_report_mapping_rejection(
        cls, *, plan_run_id: int, host_id: str, platform: str,
        error: ScanReportMappingError,
    ) -> None:
        with cls._report_mapping_lock:
            cls._report_mapping_rejections += 1
        logger.error(
            "scan_report_mapping_rejected plan_run=%d host=%s platform=%s "
            "row=%s reason=%s detail=%s",
            plan_run_id, host_id, platform,
            error.row if error.row is not None else 0, error.reason, error,
        )

    @classmethod
    def enqueue_scan_now(
        cls,
        plan_run_id: int,
        host_id: str,
        *,
        is_final: bool,
        device_serials: Sequence[str] | None = None,
        run_date_stamps: Sequence[str] | None = None,
        fact_round_id: int | None = None,
        spill_inputs: Sequence[dict] | None = None,
        platform: str | None = None,
        host_device_serials: Sequence[str] | None = None,
    ) -> None:
        """Coalesce within one (run, fact round); legacy and shadow never replace each other."""
        norm_platform = str(platform).strip().lower() if platform else None
        if norm_platform not in (None, "mtk", "unisoc"):
            norm_platform = None
        if fact_round_id is not None:
            round_report_dir(".", plan_run_id, fact_round_id, norm_platform or "mtk")
        try:
            from backend.agent.aee.scan_scope import normalize_str_list
        except ImportError:
            from agent.aee.scan_scope import normalize_str_list
        job = _ScanJob(
            plan_run_id=plan_run_id,
            host_id=host_id,
            is_final=is_final,
            device_serials=tuple(normalize_str_list(device_serials)),
            run_date_stamps=tuple(normalize_str_list(run_date_stamps)),
            fact_round_id=fact_round_id,
            spill_inputs=tuple(dict(item) for item in (spill_inputs or ())) if fact_round_id is not None else (),
            platform=norm_platform,
            host_device_serials=(
                tuple(normalize_str_list(host_device_serials))
                if host_device_serials is not None else None
            ),
        )
        key = (plan_run_id, fact_round_id, norm_platform)
        with cls._queue_lock:
            if key in cls._pending:
                cls._pending[key] = job
                logger.info(
                    "control_scan_now_coalesced plan_run=%d final=%s platform=%s queue_depth=%d",
                    plan_run_id, is_final, norm_platform, len(cls._pending),
                )
            else:
                cls._pending[key] = job
                logger.info(
                    "control_scan_now_queued plan_run=%d final=%s platform=%s queue_depth=%d",
                    plan_run_id, is_final, norm_platform, len(cls._pending),
                )
        cls._ensure_worker()

    @classmethod
    def _ensure_worker(cls) -> None:
        with cls._worker_lock:
            if cls._worker_started:
                return
            cls._worker_started = True
            threading.Thread(
                target=cls._worker_loop,
                name="scan-queue-worker",
                daemon=True,
            ).start()

    @classmethod
    def _dequeue_next(cls) -> Optional[_ScanJob]:
        with cls._queue_lock:
            if not cls._pending:
                return None
            _, job = cls._pending.popitem(last=False)
            return job

    @classmethod
    def pending_count(cls) -> int:
        with cls._queue_lock:
            return len(cls._pending)

    @classmethod
    def _worker_loop(cls) -> None:
        # #754：`_worker_started` 的复位必须发生在**任何**退出路径上。原先只在
        # 队列排空的正常 return 前复位，一旦 `_execute_job` 抛出（例如环境变量
        # 误配把 int() 打穿），线程死亡而标志仍为 True → `_ensure_worker` 永远
        # 认为 worker 还活着 → scan 队列永久停摆直到进程重启。
        # try/finally 让标志复位成为结构性保证；逐单异常在此吞掉并记 ERROR
        # （单个 job 失败不得带走整个队列），异常不再终止工作线程。
        #
        # #1706：排空判定与复位必须在**同一临界区**内完成。旧实现先释放两把锁再
        # return、由 finally 复位；入队线程可恰好落在「判定空 → 复位」之间：
        # 它写入 `_pending` 后 `_ensure_worker` 见到仍为 True 的标志直接返回，
        # worker 随即复位退出——job 有入无出，直到下一次 scan_now 才被拾起。
        # 复位移入临界区后，入队侧要么被本次 `_pending` 检查看到（continue），
        # 要么见到 False 并拉起新 worker，不存在中间态。
        # `stopped` 标记正常排空已在锁内复位：此时可能已有新 worker 被拉起，
        # finally 不得再写，否则会覆盖新 worker 的标志（下一次入队重复拉起线程）。
        stopped = False
        try:
            while True:
                job = cls._dequeue_next()
                if job is None:
                    with cls._worker_lock:
                        with cls._queue_lock:
                            if cls._pending:
                                continue
                            cls._worker_started = False
                            stopped = True
                            return
                if not cls._any_scan_runner_configured():
                    # P2-2b / #1071：启动窗口内 scan_now 入队等待 configure；
                    # 仅当 MTK 与 UNISOC 都未配置时才 defer，避免「只配 UNISOC」饿死。
                    with cls._queue_lock:
                        cls._pending[(job.plan_run_id, job.fact_round_id, job.platform)] = job
                    logger.warning(
                        "scan_queue_defer_not_configured plan_run=%d host=%s",
                        job.plan_run_id, job.host_id,
                    )
                    time.sleep(2.0)
                    continue
                try:
                    cls._execute_job(job)
                except ShardRegistrationError:
                    # #739 面② / #2188 D 步（#2474 残余）：文件已落 dedup/、清单
                    # 未写 _meta＝半交付——专用标记 + 计数器（经心跳上报），不再与
                    # 普通 scan 失败混同一日志；worker 存活语义与下方分支一致。
                    cls._record_shard_failure()
                    logger.exception(
                        "scan_shard_register_failed plan_run=%d host=%s "
                        "(file copied, manifest missing; next scan_now rewrites)",
                        job.plan_run_id, job.host_id,
                    )
                except Exception:
                    logger.exception(
                        "scan_queue_job_failed plan_run=%d host=%s",
                        job.plan_run_id, job.host_id,
                    )
        finally:
            if not stopped:
                with cls._worker_lock:
                    cls._worker_started = False

    @classmethod
    def _any_scan_runner_configured(cls) -> bool:
        if cls.instance().is_configured():
            return True
        try:
            from backend.agent.unisoc_scan_runner import UnisocScanRunner
        except ImportError:
            from agent.unisoc_scan_runner import UnisocScanRunner
        unisoc = UnisocScanRunner.instance()
        return unisoc.is_configured() or unisoc.is_offline_s4_configured()

    @classmethod
    def _execute_job(cls, job: _ScanJob) -> None:
        cls._host_scan_semaphore.acquire(blocking=True)
        try:
            runner = cls.instance()
            round_args = {}
            if job.fact_round_id is not None:
                round_args = {"fact_round_id": job.fact_round_id, "spill_inputs": job.spill_inputs}
            job_platform = getattr(job, "platform", None)
            if job.fact_round_id is not None and job_platform is None:
                # 事实轮次按 ADR-0062 契约必属单一平台（缺省 platform 仅历史 MTK 轮次），
                # 严禁穿透到另一平台执行无谓 ADB 平台探测或混扫。
                job_platform = "mtk"
            run_mtk = job_platform in (None, "mtk")
            run_unisoc = job_platform in (None, "unisoc")
            if run_mtk:
                if runner.is_configured():
                    try:
                        runner.run_scan_and_upload(
                            job.plan_run_id,
                            job.host_id,
                            is_final=job.is_final,
                            device_serials=job.device_serials,
                            run_date_stamps=job.run_date_stamps,
                            **round_args,
                        )
                    except ScanReportMappingError as error:
                        # #3879：映射拒绝只废掉本平台报表；同一 job 的 Unisoc
                        # 扫描仍须执行，不能被 MTK 的拒绝连带跳过。
                        cls._record_report_mapping_rejection(
                            plan_run_id=job.plan_run_id, host_id=job.host_id,
                            platform="mtk", error=error,
                        )
                else:
                    logger.info(
                        "control_scan_now_skip_mtk_not_configured plan_run=%d",
                        job.plan_run_id,
                    )
            if not run_unisoc:
                return
            try:
                from backend.agent.unisoc_scan_runner import UnisocScanRunner
            except ImportError:
                from agent.unisoc_scan_runner import UnisocScanRunner
            unisoc = UnisocScanRunner.instance()
            unisoc_ready = (
                unisoc.is_offline_s4_configured()
                if job.fact_round_id is not None
                else unisoc.is_configured()
            )
            if not unisoc_ready:
                logger.info(
                    "control_scan_now_skip_unisoc_not_configured plan_run=%d",
                    job.plan_run_id,
                )
                return
            if job_platform == "unisoc" and job.fact_round_id is not None:
                # ADR-0062 阶段 C：展锐离线 S4 轮次由控制面精确传入展锐设备列表，不触碰 ADB。
                unisoc_serials = tuple(job.device_serials)
            else:
                unisoc_serials = tuple(
                    serial for serial in job.device_serials
                    if detect_device_platform(os.getenv("ADB_PATH", "adb"), serial) == "UNISOC"
                )
            if not job.device_serials or unisoc_serials:
                unisoc_round_args = dict(round_args)
                host_device_serials = getattr(job, "host_device_serials", None)
                if host_device_serials is not None:
                    unisoc_round_args["host_device_serials"] = host_device_serials
                try:
                    unisoc.run_scan_and_upload(
                        job.plan_run_id,
                        job.host_id,
                        is_final=job.is_final,
                        device_serials=unisoc_serials,
                        run_date_stamps=job.run_date_stamps,
                        **unisoc_round_args,
                    )
                except ScanReportMappingError as error:
                    # 反向同理：展锐拒绝不得影响已经完成的 MTK 上传。
                    cls._record_report_mapping_rejection(
                        plan_run_id=job.plan_run_id, host_id=job.host_id,
                        platform="unisoc", error=error,
                    )
            else:
                logger.info(
                    "control_scan_now_skip_unisoc_no_devices plan_run=%d",
                    job.plan_run_id,
                )
        finally:
            cls._host_scan_semaphore.release()

    def run_scan_and_upload(
        self,
        plan_run_id: int,
        host_id: str,
        *,
        is_final: bool,
        device_serials: Sequence[str] = (),
        run_date_stamps: Sequence[str] = (),
        fact_round_id: int | None = None,
        spill_inputs: Sequence[dict] = (),
    ) -> None:
        if not self.is_configured():
            logger.warning("control_scan_now_skip_runner_not_configured")
            return
        raw_events = load_scan_events(host_id, plan_run_id)
        events = (
            [
                e for e in raw_events
                if dedup_partition_for_platform(e.get("platform")) == "mtk"
            ]
            if raw_events is not None
            else None
        )
        self._scan_events = events or []
        round_args = {}
        spill_unstaged = []
        if fact_round_id is not None:
            # Staging needs the DLE's serial and original local layout. A failed
            # query must not suppress the report from the remaining local inputs.
            round_args = {"spill_inputs": spill_inputs if events is not None else ()}
            if events is None:
                spill_unstaged = [str(item["dle_id"]) for item in spill_inputs]
        proof_blocked = None
        if fact_round_id is not None:
            if spill_unstaged:
                proof_blocked = "spill_unstaged"
            elif events:
                # DLE events exist for this host/run but the tool found zero
                # rows; do not claim the host is empty (review 6766165762).
                proof_blocked = "events_present"
        org_xls = self.run_local_scan(
            plan_run_id=plan_run_id,
            host_id=host_id,
            is_final=is_final,
            device_serials=device_serials,
            run_date_stamps=run_date_stamps,
            fact_round_id=fact_round_id,
            empty_result_proof_blocked=proof_blocked,
            **round_args,
        )
        if not org_xls:
            if fact_round_id is not None and self._last_empty_result_proof:
                self._register_empty_receipt(plan_run_id, host_id, fact_round_id)
                return
            logger.warning("control_scan_now_scan_failed plan_run=%d", plan_run_id)
            return
        uploader = UploadManager.instance()
        if not uploader.is_configured():
            logger.warning("control_scan_now_skip_uploader_not_configured")
            reclaim_scan_staging(getattr(self, "_last_scan_root", None))
            return
        try:
            mapping = report_mapping(
                org_xls, serials=device_serials, sources=getattr(self, "_scan_sources", []),
                scan_root=getattr(self, "_last_scan_root", None) or self._hdd_root,
                plan_run_id=plan_run_id, host_id=host_id, platform="mtk", fact_round_id=fact_round_id,
                events_unavailable=events is None,
            )
            if spill_unstaged:
                mapping["spill_unstaged"] = spill_unstaged
            dedup_xls = self.run_dedup_org(org_xls, plan_run_id, host_id)
            uploader.upload_scan_report(
                plan_run_id, host_id, org_xls, platform_subdir="mtk",
                fact_round_id=fact_round_id, mapping=mapping,
            )
            if dedup_xls:
                report_mapping(
                    dedup_xls, serials=device_serials, sources=getattr(self, "_scan_sources", []),
                    scan_root=getattr(self, "_last_scan_root", None) or self._hdd_root,
                    plan_run_id=plan_run_id, host_id=host_id, platform="mtk", fact_round_id=fact_round_id,
                )
                uploader.upload_scan_report(
                    plan_run_id, host_id, dedup_xls, platform_subdir="mtk", fact_round_id=fact_round_id,
                )
        finally:
            # #1078/#1277：本轮产物已复制进 dedup/ 目录 —— staging（HDD 事件文件的
            # 硬链接）即可回收，prune 原事件目录后磁盘才能真正释放。upload 抛异常
            # 也必须回收，否则占盘到该 plan_run 下一轮 scan 的 prepare 才释放。
            reclaim_scan_staging(getattr(self, "_last_scan_root", None))
        logger.info("control_scan_now_done plan_run=%d host=%s", plan_run_id, host_id)

    def _register_empty_receipt(
        self, plan_run_id: int, host_id: str, fact_round_id: int,
    ) -> None:
        """登记影子轮 0 结果空回执；登记失败按分片失败语义上抛。"""
        uploader = UploadManager.instance()
        if not uploader.is_configured():
            logger.warning(
                "shadow_round_empty_receipt_skip_uploader_not_configured "
                "plan_run=%d host=%s fact_round=%d",
                plan_run_id, host_id, fact_round_id,
            )
            return
        uploader.register_empty_receipt(
            plan_run_id, host_id, fact_round_id=fact_round_id,
        )

    @classmethod
    def try_begin_host_scan(cls) -> bool:
        """Acquire host-wide scan slot (non-blocking). Returns False if busy."""
        return cls._host_scan_semaphore.acquire(blocking=False)

    @classmethod
    def end_host_scan(cls) -> None:
        cls._host_scan_semaphore.release()

    def configure(
        self,
        *,
        scan_tool_python: str = "",
        scan_tool_script: str = "",
        hdd_root: str = "",
        side: Optional[str] = None,
        force: bool = False,
    ) -> None:
        if self._configured and not force:
            logger.warning("scan_runner_reconfigure_ignored")
            return
        # ADR-0033 Phase B（#3075 收口）：显式传参优先（测试/受控调用）；否则
        # 经包引用 STP_DEDUP_SCAN_PACKAGE_REF + tools_cache 解析包内入口。
        # 包未配置或核验失败保持未配置（fail-closed），已撤 env 路径回退。
        pkg = None
        if not scan_tool_python and not scan_tool_script:
            pkg = resolve_packaged_scan_tool()
        self._scan_tool_python = scan_tool_python or (pkg.python if pkg else "")
        self._scan_tool_script = scan_tool_script or (pkg.script if pkg else "")
        if pkg:
            logger.info("scan_runner_package_active tool=%s@%s", pkg.name, pkg.version)
        self._hdd_root = hdd_root or str(get_aee_local_root())
        # P1-2：与控制面 run_merge_sync 同逻辑读 STP_DEDUP_SCAN_TAG
        #（含 factory 大小写不敏感 → factory，否则 shanghai）；显式传 side 时优先。
        if not side:
            tag = os.getenv("STP_DEDUP_SCAN_TAG", "").strip().lower()
            side = "factory" if "factory" in tag else "shanghai"
        self._side = side
        self._configured = bool(self._scan_tool_python and self._scan_tool_script)
        # #1078：最近一轮成功扫描的 staging 根 —— 上传完成后由 run_scan_and_upload 回收
        self._last_scan_root: Optional[str] = None
        logger.info(
            "scan_runner_configured python=%s script=%s hdd_root=%s side=%s configured=%s",
            self._scan_tool_python, self._scan_tool_script, self._hdd_root,
            self._side, self._configured,
        )

    def is_configured(self) -> bool:
        return self._configured

    def _build_argv(
        self, *, is_final: bool = False, scan_root: str | None = None,
    ) -> List[str]:
        argv = [
            self._scan_tool_python,
            self._scan_tool_script,
            "-m", "0",
            "-d", scan_root or self._hdd_root,
            "-side",
            self._side,
        ]
        if is_final:
            argv.append("-end")
        return argv

    def _prepare_scan_root(
        self,
        plan_run_id: int,
        device_serials: Sequence[str],
        run_date_stamps: Sequence[str],
        *, spill_inputs: Sequence[dict] = (),
    ) -> Optional[str]:
        if not device_serials and not spill_inputs:
            self._scan_sources = scan_sources(
                Path(self._hdd_root), Path(self._hdd_root), getattr(self, "_scan_events", []),
            )
            return self._hdd_root
        try:
            from backend.agent.aee.scan_scope import build_scoped_scan_root, normalize_str_list
        except ImportError:
            from agent.aee.scan_scope import build_scoped_scan_root, normalize_str_list
        serials = normalize_str_list(device_serials)
        stamps = normalize_str_list(run_date_stamps)
        if not serials:
            logger.warning(
                "scan_runner_unsafe_serials plan_run=%d raw=%s",
                plan_run_id, list(device_serials),
            )
            return None
        hdd = Path(self._hdd_root)
        try:
            if hdd.is_symlink() or not hdd.is_dir():
                logger.warning("scan_runner_hdd_unsafe plan_run=%d hdd=%s", plan_run_id, hdd)
                return None
            parent = hdd / _STAGING_PARENT_NAME
            if parent.exists() and (parent.is_symlink() or not parent.is_dir()):
                logger.warning(
                    "scan_runner_staging_parent_unsafe plan_run=%d parent=%s",
                    plan_run_id, parent,
                )
                return None
            parent.mkdir(parents=True, exist_ok=True)
            prefix = f"pr{plan_run_id}-"
            for old in parent.glob(f"{prefix}*"):
                if old.is_symlink() or not old.is_dir():
                    logger.warning(
                        "scan_runner_staging_stale_unsafe plan_run=%d path=%s",
                        plan_run_id, old,
                    )
                    return None
                shutil.rmtree(old)
            staging = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
            try:
                staging.resolve().relative_to(parent.resolve())
                build_scoped_scan_root(hdd, staging, serials, stamps)
                self._scan_sources = scan_sources(hdd, staging, getattr(self, "_scan_events", []))
                if spill_inputs:
                    self._scan_sources.extend(stage_spill_inputs(
                        hdd, staging, get_aee_nfs_root(), plan_run_id, serials,
                        spill_inputs, getattr(self, "_scan_events", []),
                    ))
            except (OSError, ValueError):
                shutil.rmtree(staging, ignore_errors=True)
                raise
            return str(staging)
        except (OSError, ValueError):
            logger.warning(
                "scan_runner_prepare_failed plan_run=%d hdd=%s",
                plan_run_id, hdd, exc_info=True,
            )
            return None

    def run_local_scan(
        self,
        plan_run_id: int,
        host_id: str,
        *,
        is_final: bool = False,
        device_serials: Sequence[str] = (),
        run_date_stamps: Sequence[str] = (),
        spill_inputs: Sequence[dict] = (),
        fact_round_id: int | None = None,
        empty_result_proof_blocked: str | None = None,
    ) -> Optional[str]:
        self._last_empty_result_proof = False
        if not self._configured:
            logger.warning(
                "scan_runner_skip_not_configured plan_run=%d host=%s",
                plan_run_id, host_id,
            )
            return None

        args = {"spill_inputs": spill_inputs} if spill_inputs else {}
        scan_root = self._prepare_scan_root(plan_run_id, device_serials, run_date_stamps, **args)
        if scan_root is None:
            logger.warning(
                "scan_runner_skip_bad_scan_root plan_run=%d host=%s",
                plan_run_id, host_id,
            )
            return None
        scan_start = time.time()
        argv = self._build_argv(is_final=is_final, scan_root=scan_root)
        cwd = str(Path(self._scan_tool_script).parent)
        logger.info(
            "scan_runner_start plan_run=%d host=%s final=%s serials=%s stamps=%s argv=%s",
            plan_run_id, host_id, is_final, list(device_serials),
            list(run_date_stamps), argv,
        )
        org_xls: Optional[str] = None
        try:
            try:
                result = subprocess.run(
                    argv,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=self._SUBPROCESS_TIMEOUT,
                )
            except Exception as exc:
                logger.exception(
                    "scan_runner_exception plan_run=%d host=%s err=%s",
                    plan_run_id, host_id, exc,
                )
                return None

            if result.returncode != 0:
                logger.warning(
                    "scan_runner_failed plan_run=%d host=%s rc=%d stderr=%s",
                    plan_run_id, host_id, result.returncode,
                    (result.stderr or "")[:500],
                )
                return None

            search_root = Path(scan_root)
            all_candidates = list(search_root.glob("**/Result_*_org.xls"))
            fresh = [
                c for c in all_candidates
                if c.stat().st_mtime >= scan_start - 1
            ]
            if not fresh:
                if empty_result_proof_blocked:
                    # A veto (unstaged spill inputs, or DLE events already
                    # present) means the local 0-result proof does not cover
                    # the host; leave coverage MISSING for a retry
                    # (reviews 6762617060 / 6766165762).
                    logger.warning(
                        "scan_runner_empty_result_unproven plan_run=%d host=%s "
                        "fact_round=%d scan_root=%s evidence=%s",
                        plan_run_id, host_id, fact_round_id, scan_root,
                        empty_result_proof_blocked,
                    )
                else:
                    evidence, vetoes = (
                        _fresh_zero_result_evidence(search_root, scan_start)
                        if fact_round_id is not None else ([], [])
                    )
                    if (
                        evidence
                        and all(count == 0 for _, count in evidence)
                        and not vetoes
                    ):
                        self._last_empty_result_proof = True
                        logger.info(
                            "scan_runner_empty_result_proven plan_run=%d host=%s "
                            "fact_round=%d scan_root=%s evidence=%s",
                            plan_run_id, host_id, fact_round_id, scan_root,
                            ";".join(f"{name}:{count}" for name, count in evidence),
                        )
                        return None
                    if fact_round_id is not None:
                        detail = ";".join(
                            f"{name}:{count}" for name, count in evidence
                        ) or "none"
                        if vetoes:
                            detail += ";veto=" + ",".join(vetoes)
                        logger.warning(
                            "scan_runner_empty_result_unproven plan_run=%d host=%s "
                            "fact_round=%d scan_root=%s evidence=%s",
                            plan_run_id, host_id, fact_round_id, scan_root, detail,
                        )
                logger.warning(
                    "scan_runner_no_fresh_org_xls plan_run=%d host=%s scan_root=%s total_candidates=%d",
                    plan_run_id, host_id, scan_root, len(all_candidates),
                )
                return None

            latest = max(fresh, key=lambda p: p.stat().st_mtime)
            org_xls = str(latest.resolve())
            logger.info(
                "scan_runner_success plan_run=%d host=%s org_xls=%s fresh=%d total=%d",
                plan_run_id, host_id, org_xls, len(fresh), len(all_candidates),
            )
            return org_xls
        finally:
            # #1078：失败路径立即回收 staging（硬链接占着 HDD 空间）；成功路径
            # 记下 staging 根，留给 run_scan_and_upload 上传完再收。
            if org_xls is None:
                reclaim_scan_staging(scan_root)
            else:
                self._last_scan_root = scan_root

    def run_dedup_org(
        self, org_xls_path: str, plan_run_id: int, host_id: str,
    ) -> Optional[str]:
        if not self._configured:
            return None
        argv = [
            self._scan_tool_python,
            self._scan_tool_script,
            "-dedup_org", org_xls_path,
            "-side", self._side,
        ]
        cwd = str(Path(self._scan_tool_script).parent)
        logger.info(
            "dedup_runner_start plan_run=%d host=%s argv=%s",
            plan_run_id, host_id, argv,
        )
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self._SUBPROCESS_TIMEOUT,
            )
        except Exception as exc:
            logger.exception(
                "dedup_runner_exception plan_run=%d host=%s err=%s",
                plan_run_id, host_id, exc,
            )
            return None

        if result.returncode != 0:
            logger.warning(
                "dedup_runner_failed plan_run=%d host=%s rc=%d stderr=%s",
                plan_run_id, host_id, result.returncode,
                (result.stderr or "")[:500],
            )
            return None

        output_path = (result.stdout or "").strip()
        if output_path and Path(output_path).exists():
            dedup_xls = str(Path(output_path).resolve())
            logger.info(
                "dedup_runner_success plan_run=%d host=%s dedup_xls=%s",
                plan_run_id, host_id, dedup_xls,
            )
            return dedup_xls

        logger.warning(
            "dedup_runner_no_output plan_run=%d host=%s stdout=%s",
            plan_run_id, host_id, (result.stdout or "")[:200],
        )
        return None


__all__ = ["ScanRunner"]
