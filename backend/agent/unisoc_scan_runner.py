"""UnisocScanRunner — UNISOC archive chain (ADR-0032 D4c) & offline S4 DEDUP_FIRST (ADR-0062 Stage C)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, List, Optional, Sequence

from .aee.paths import get_aee_local_root, resolve_shared_storage_root
from .aee.scan_scope import (
    build_unisoc_scoped_scan_root,
    load_scan_events,
    report_mapping,
    scan_sources,
    stage_spill_inputs,
)
from .aee.unisoc_reconciler import read_unisoc_collection_health
from .device_platform import detect_device_platform
from .tool_cache import resolve_packaged_tool

try:
    from backend.agent.scan_runner import (
        ScanRunner,
        _SCAN_SUBPROCESS_TIMEOUT,
        _fresh_zero_result_evidence,
        reclaim_scan_staging,
    )
except ImportError:
    from agent.scan_runner import (
        ScanRunner,
        _SCAN_SUBPROCESS_TIMEOUT,
        _fresh_zero_result_evidence,
        reclaim_scan_staging,
    )

logger = logging.getLogger(__name__)


def _read_verified_result_release(script_path: str) -> Optional[dict[str, Any]]:
    """核验 Scan-Result-GT 同级 release.json（ADR-0062 D4.8–D4.9，缺省或脏树一律拒）。"""
    if not script_path:
        return None
    script = Path(script_path)
    if not script.is_file():
        return None
    release_file = script.with_name("release.json")
    if not release_file.is_file():
        return None
    try:
        data = json.loads(release_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("tool") != "scan-result-gt":
        return None
    if not data.get("version") or not data.get("git_commit"):
        return None
    if data.get("git_dirty") is not False:
        return None
    return data


def _fresh_unisoc_zero_result_proof(scan_root: Path, scan_start: float) -> tuple[bool, str]:
    """核验 Scan-Result-GT --allow-empty 产出的结构化零结果证明（ADR-0062 D4.9）。"""
    evidence, vetoes = _fresh_zero_result_evidence(scan_root, scan_start)
    if vetoes:
        return False, f"veto:{','.join(vetoes)}"
    if not evidence:
        return False, "missing_structured_proof"
    if any(count != 0 for _, count in evidence):
        return False, "nonzero_result_count"
    # 核验 summary.json 无 parse_errors 且同时存在 *_members.json 与 *_summary.json
    has_members = any(name.endswith("_members.json") for name, _ in evidence)
    has_summary = any(name.endswith("_summary.json") for name, _ in evidence)
    if not (has_members and has_summary):
        return False, "incomplete_proof_pair"
    for path in sorted(scan_root.glob("*_summary.json")):
        try:
            if path.stat().st_mtime < scan_start - 1:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        counts = data.get("counts") if isinstance(data, dict) else None
        if isinstance(counts, dict):
            pe = counts.get("parse_errors")
            if isinstance(pe, int) and pe > 0:
                return False, f"parse_errors:{pe}"
    return True, "ok"


class UnisocScanRunner:
    """Agent-side legacy scan_log_gt→scan_result.py AND ADR-0062 offline S4 scan_result.py."""

    _instance: Optional["UnisocScanRunner"] = None

    def __init__(self) -> None:
        self._scan_python = ""
        self._scan_script = ""
        self._result_python = ""
        self._result_script = ""
        self._hdd_root = ""
        self._configured = False
        self._last_scan_timed_out = False
        self._last_scan_result_rc = 0

    @classmethod
    def instance(cls) -> "UnisocScanRunner":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def _reset_for_tests(cls) -> None:
        cls._instance = None

    def configure(
        self,
        *,
        scan_tool_python: str = "",
        scan_tool_script: str = "",
        result_python: str = "",
        result_script: str = "",
        hdd_root: str = "",
        side: Optional[str] = None,
        force: bool = False,
    ) -> None:
        del side
        if self._configured and not force:
            return
        log_pkg = script_packages = None
        if not scan_tool_python and not scan_tool_script:
            log_pkg = resolve_packaged_tool("STP_UNISOC_LOG_SCAN_PACKAGE_REF")
        if not result_python and not result_script:
            script_packages = resolve_packaged_tool("STP_UNISOC_SCAN_RESULT_PACKAGE_REF")
        self._scan_python = scan_tool_python or (log_pkg.python if log_pkg else "")
        self._scan_script = scan_tool_script or (log_pkg.script if log_pkg else "")
        self._result_python = result_python or (script_packages.python if script_packages else "")
        self._result_script = result_script or (script_packages.script if script_packages else "")
        self._hdd_root = (hdd_root or "").strip()
        if log_pkg:
            logger.info("unisoc_scan_runner_package_active scan=%s@%s", log_pkg.name, log_pkg.version)
        if script_packages:
            logger.info("unisoc_scan_runner_package_active result=%s@%s", script_packages.name, script_packages.version)
        self._configured = bool(
            self._scan_python and self._scan_script
            and self._result_python and self._result_script
        )

    def is_configured(self) -> bool:
        return self._configured

    def has_verified_dedup_first_result_tool(self) -> bool:
        """Scan-Result-GT v2.0+（含有效 release.json）是否已配置且可核验。"""
        if not self._result_python or not self._result_script:
            return False
        return _read_verified_result_release(self._result_script) is not None

    def is_offline_s4_configured(self) -> bool:
        """离线 S4 仅需 Scan-Result-GT（不依赖 scan_log_gt.py）。"""
        return self._configured or bool(self._result_python and self._result_script)

    def _effective_hdd_root(self) -> Path:
        if self._hdd_root:
            return Path(self._hdd_root)
        mtk_hdd = getattr(ScanRunner.instance(), "_hdd_root", "")
        if mtk_hdd:
            return Path(mtk_hdd)
        return get_aee_local_root()

    def _collection_health_verified(
        self, hdd_root: Path, plan_run_id: int, device_serials: Sequence[str],
        *, host_device_serials: Sequence[str] | None = None,
    ) -> tuple[bool, str]:
        """ADR-0062 场景 15：零事件空回执前必须证明本机每台预期展锐设备采集健康。

        ``host_device_serials``（#4600-1）是控制面按本机实际启动过 JobSession 的
        设备计算的本机预期集；未提供时回退到 ``device_serials``（旧控制面兼容，
        多主机下仍保持原 fail-closed 行为）。
        """
        health = read_unisoc_collection_health(hdd_root, plan_run_id)
        expected_serials = (
            device_serials if host_device_serials is None else host_device_serials
        )
        if not expected_serials:
            if host_device_serials is None and not health:
                return False, "collection_health_missing"
            for serial, entry in sorted(health.items()):
                if not entry.get("healthy"):
                    return False, f"unhealthy:{serial}:{entry.get('last_error') or 'unknown'}"
            return True, "ok"
        for serial in expected_serials:
            entry = health.get(serial)
            if not isinstance(entry, dict):
                return False, f"collection_health_missing:{serial}"
            if not entry.get("healthy"):
                return False, f"unhealthy:{serial}:{entry.get('last_error') or 'unknown'}"
            if entry.get("baseline_freeze_enabled") and not entry.get("baseline_frozen"):
                return False, f"baseline_not_frozen:{serial}"
            if int(entry.get("ticks_succeeded") or 0) < 1:
                return False, f"no_healthy_tick:{serial}"
        return True, "ok"

    @staticmethod
    def _upload_manager_instance():
        try:
            from backend.agent.upload_manager import UploadManager
        except ImportError:
            from agent.upload_manager import UploadManager
        return UploadManager.instance()

    def _run_offline_round_scan_and_upload(
        self,
        plan_run_id: int,
        host_id: str,
        *,
        device_serials: Sequence[str],
        fact_round_id: int,
        spill_inputs: Sequence[dict] = (),
        host_device_serials: Sequence[str] | None = None,
    ) -> None:
        """ADR-0062 阶段 C 离线 S4：零 ADB，只扫本地不可变发生目录 + I2 溢出副本。"""
        uploader = self._upload_manager_instance()
        if not uploader.is_configured():
            logger.warning(
                "unisoc_shadow_scan_skip_uploader_not_configured plan_run=%d round=%d",
                plan_run_id, fact_round_id,
            )
            return

        hdd_root = self._effective_hdd_root()
        stage_dir = (
            hdd_root
            / ".stp-scan"
            / f"pr{plan_run_id}-unisoc-r{fact_round_id}-{uuid.uuid4().hex[:8]}"
        )
        events = load_scan_events(host_id, plan_run_id)
        unisoc_events = [
            ev for ev in (events or [])
            if str(ev.get("platform") or "").strip().lower() == "unisoc"
        ]
        spill_unstaged: list[str] = []
        if events is None:
            spill_unstaged = [str(item.get("dle_id")) for item in spill_inputs if item.get("dle_id")]

        try:
            build_unisoc_scoped_scan_root(hdd_root, stage_dir, plan_run_id, device_serials)
            local_sources = scan_sources(
                hdd_root, stage_dir, unisoc_events, platform="unisoc", plan_run_id=plan_run_id,
            )
            spill_sources: list[dict] = []
            if spill_inputs and events is not None:
                nfs_root = Path(resolve_shared_storage_root() or getattr(uploader, "_nfs_root", ""))
                spill_sources = stage_spill_inputs(
                    hdd_root, stage_dir, nfs_root, plan_run_id,
                    device_serials, spill_inputs, unisoc_events, platform="unisoc",
                )
            all_sources = [*local_sources, *spill_sources]

            scan_start = time.time()
            self._last_scan_result_rc = 0
            org_xls = self.run_scan_result(
                str(stage_dir),
                plan_run_id,
                host_id,
                scan_start=scan_start,
                allow_empty=True,
            )
            tool_rc = self._last_scan_result_rc
            if org_xls is None:
                # 三条件空回执门禁（ADR-0062 D4.9 / 场景 15）
                if tool_rc != 0:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=tool_rc_%s",
                        plan_run_id, fact_round_id, tool_rc,
                    )
                    return
                if events is None:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=events_unavailable",
                        plan_run_id, fact_round_id,
                    )
                    return
                if spill_unstaged:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=spill_unstaged",
                        plan_run_id, fact_round_id,
                    )
                    return
                if unisoc_events:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=events_present count=%d",
                        plan_run_id, fact_round_id, len(unisoc_events),
                    )
                    return
                proof_ok, proof_reason = _fresh_unisoc_zero_result_proof(stage_dir, scan_start)
                if not proof_ok:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=tool_proof_%s",
                        plan_run_id, fact_round_id, proof_reason,
                    )
                    return
                health_ok, health_reason = self._collection_health_verified(
                    hdd_root, plan_run_id, device_serials,
                    host_device_serials=host_device_serials,
                )
                if not health_ok:
                    logger.warning(
                        "unisoc_shadow_empty_receipt_refused plan_run=%d round=%d reason=%s",
                        plan_run_id, fact_round_id, health_reason,
                    )
                    return
                uploader.register_empty_receipt(
                    plan_run_id, host_id, fact_round_id=fact_round_id, platform="unisoc",
                )
                return

            mapping = report_mapping(
                org_xls,
                serials=device_serials,
                sources=all_sources,
                scan_root=str(stage_dir),
                plan_run_id=plan_run_id,
                host_id=host_id,
                platform="unisoc",
                fact_round_id=fact_round_id,
                events_unavailable=events is None,
            )
            if spill_unstaged:
                mapping["spill_unstaged"] = spill_unstaged
            uploader.upload_scan_report(
                plan_run_id,
                host_id,
                org_xls,
                platform_subdir="unisoc",
                fact_round_id=fact_round_id,
                mapping=mapping,
            )
        finally:
            reclaim_scan_staging(stage_dir)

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
        host_device_serials: Sequence[str] | None = None,
    ) -> None:
        del is_final
        if fact_round_id is not None:
            if not self.is_offline_s4_configured():
                return
            self._run_offline_round_scan_and_upload(
                plan_run_id,
                host_id,
                device_serials=device_serials,
                fact_round_id=fact_round_id,
                spill_inputs=spill_inputs,
                host_device_serials=host_device_serials,
            )
            return

        if not self.is_configured():
            return
        if device_serials:
            device_serials = tuple(
                s for s in device_serials
                if detect_device_platform(os.getenv("ADB_PATH", "adb"), s) == "UNISOC"
            )
            if not device_serials:
                logger.info("unisoc_scan_skip_no_unisoc_devices plan_run=%d", plan_run_id)
                return
        mtk_runner = ScanRunner.instance()
        events = load_scan_events(host_id, plan_run_id)
        mtk_runner._scan_events = events or []
        scan_root = mtk_runner._prepare_scan_root(
            plan_run_id, device_serials, run_date_stamps,
        )
        if scan_root is None:
            logger.warning("unisoc_scan_skip_bad_scan_root plan_run=%d", plan_run_id)
            return
        scan_start = time.time()
        if not self._run_log_scan_gt(scan_root, plan_run_id, host_id):
            return
        org_xls = self.run_scan_result(
            scan_root, plan_run_id, host_id, scan_start=scan_start,
        )
        if not org_xls:
            return
        uploader = self._upload_manager_instance()
        if not uploader.is_configured():
            return
        mapping = report_mapping(
            org_xls, serials=device_serials, sources=getattr(mtk_runner, "_scan_sources", []),
            scan_root=scan_root, plan_run_id=plan_run_id, host_id=host_id, platform="unisoc",
            fact_round_id=fact_round_id, require_serial_evidence=self._last_scan_timed_out,
            events_unavailable=events is None,
        )
        uploader.upload_scan_report(
            plan_run_id, host_id, org_xls, platform_subdir="unisoc", fact_round_id=fact_round_id,
            mapping=mapping,
        )
        if self._last_scan_timed_out:
            logger.warning(
                "unisoc_scan_dedup_upload_skipped_after_timeout plan_run=%d", plan_run_id,
            )
            return
        dedup_candidates = [
            p for p in Path(scan_root).glob("**/*.xls")
            if (
                p.name.endswith(".xls")
                and "_org.xls" not in p.name
                and "Result_" in p.name
                and p.stat().st_mtime >= scan_start - 1
            )
        ]
        if dedup_candidates:
            dedup_xls = max(dedup_candidates, key=lambda p: p.stat().st_mtime)
            report_mapping(
                str(dedup_xls), serials=device_serials, sources=getattr(mtk_runner, "_scan_sources", []),
                scan_root=scan_root, plan_run_id=plan_run_id, host_id=host_id, platform="unisoc",
                fact_round_id=fact_round_id,
            )
            uploader.upload_scan_report(
                plan_run_id, host_id, str(dedup_xls), platform_subdir="unisoc", fact_round_id=fact_round_id,
            )

    _DEFAULT_POLL_SECONDS = 60

    @classmethod
    def _poll_seconds(cls) -> int:
        raw = (os.getenv("STP_UNISOC_LOG_SCAN_POLL_SECONDS") or "").strip()
        if not raw:
            return cls._DEFAULT_POLL_SECONDS
        try:
            value = int(raw)
        except ValueError:
            logger.warning(
                "unisoc_scan_poll_seconds_invalid value=%r falling back to %ds",
                raw, cls._DEFAULT_POLL_SECONDS,
            )
            return cls._DEFAULT_POLL_SECONDS
        if value <= 0:
            logger.warning(
                "unisoc_scan_poll_seconds_non_positive value=%r falling back to %ds",
                raw, cls._DEFAULT_POLL_SECONDS,
            )
            return cls._DEFAULT_POLL_SECONDS
        return value

    def _build_argv(self, *, scan_root: str) -> List[str]:
        poll_s = self._poll_seconds()
        return [
            self._scan_python,
            self._scan_script,
            "-p", scan_root,
            "-m", "sprd",
            "-i", str(poll_s),
        ]

    def _run_log_scan_gt(self, scan_root: str, plan_run_id: int, host_id: str) -> bool:
        self._last_scan_timed_out = False
        argv = self._build_argv(scan_root=scan_root)
        cwd = str(Path(self._scan_script).parent)
        poll_s = self._poll_seconds()
        timeout = max(poll_s + 90, 120)
        logger.info(
            "unisoc_scan_gt_start plan_run=%d host=%s timeout=%ds argv=%s",
            plan_run_id, host_id, timeout, argv,
        )
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self._last_scan_timed_out = True
            logger.info(
                "unisoc_scan_gt_timeout plan_run=%d host=%s after=%ds (expected)",
                plan_run_id, host_id, timeout,
            )
            return True
        except Exception:
            logger.exception("unisoc_scan_gt_exception plan_run=%d host=%s", plan_run_id, host_id)
            return False
        if result.returncode != 0:
            logger.warning(
                "unisoc_scan_gt_failed plan_run=%d host=%s rc=%d stderr=%s",
                plan_run_id, host_id, result.returncode, (result.stderr or "")[:500],
            )
            return False
        return True

    def run_local_scan(
        self,
        plan_run_id: int,
        host_id: str,
        *,
        is_final: bool = False,
        device_serials: Sequence[str] = (),
        run_date_stamps: Sequence[str] = (),
    ) -> Optional[str]:
        del is_final
        scan_root = ScanRunner.instance()._prepare_scan_root(
            plan_run_id, device_serials, run_date_stamps,
        )
        if scan_root is None:
            return None
        scan_start = time.time()
        if not self._run_log_scan_gt(scan_root, plan_run_id, host_id):
            return None
        return self.run_scan_result(
            scan_root, plan_run_id, host_id, scan_start=scan_start,
        )

    @staticmethod
    def _artifact_looks_complete(path: Path) -> bool:
        import time as _time

        try:
            first = path.stat().st_size
            if first <= 0:
                return False
            _time.sleep(0.2)
            second = path.stat().st_size
        except OSError:
            return False
        return first == second

    def run_scan_result(
        self,
        scan_root: str,
        plan_run_id: int,
        host_id: str,
        *,
        scan_start: float,
        allow_empty: bool = False,
    ) -> Optional[str]:
        del host_id
        argv = [self._result_python, self._result_script, "-d", scan_root]
        if allow_empty:
            argv.append("--allow-empty")
        cwd = str(Path(self._result_script).parent)
        logger.info("unisoc_scan_result_start plan_run=%d dir=%s allow_empty=%s", plan_run_id, scan_root, allow_empty)
        try:
            result = subprocess.run(
                argv, cwd=cwd, capture_output=True, text=True, timeout=_SCAN_SUBPROCESS_TIMEOUT,
            )
        except Exception:
            self._last_scan_result_rc = -1
            logger.exception("unisoc_scan_result_exception plan_run=%d", plan_run_id)
            return None
        self._last_scan_result_rc = int(result.returncode)
        if result.returncode != 0:
            logger.warning(
                "unisoc_scan_result_failed plan_run=%d rc=%d stderr=%s",
                plan_run_id, result.returncode, (result.stderr or "")[:500],
            )
            return None
        all_org = list(Path(scan_root).glob("**/*_org.xls"))
        org_files = [
            p for p in all_org
            if p.stat().st_mtime >= scan_start - 1
        ]
        if not org_files:
            if not allow_empty:
                logger.warning(
                    "unisoc_scan_result_no_fresh_org_xls plan_run=%d dir=%s total_candidates=%d",
                    plan_run_id, scan_root, len(all_org),
                )
            return None
        chosen = max(org_files, key=lambda p: p.stat().st_mtime).resolve()
        if not allow_empty and self._last_scan_timed_out and not self._artifact_looks_complete(chosen):
            logger.warning(
                "unisoc_scan_result_incomplete_after_timeout plan_run=%d path=%s",
                plan_run_id, chosen,
            )
            return None
        return str(chosen)


def probe_unisoc_dedup_first_host_status(
    *,
    runner: Optional[UnisocScanRunner] = None,
    shared_root: Optional[str] = None,
) -> dict[str, Any]:
    """ADR-0062 D2.4 + D4.9 动态探针：Scan-Result-GT v2.0+（含 release.json）且共享存储可写才上报能力。"""
    target = runner if runner is not None else UnisocScanRunner.instance()
    if not target.has_verified_dedup_first_result_tool():
        return {"ready": False, "capability": False, "reason": "result_tool_unverified"}
    root_str = (shared_root if shared_root is not None else resolve_shared_storage_root()).strip()
    if not root_str:
        return {"ready": False, "capability": False, "reason": "shared_storage_unconfigured"}
    root_path = Path(root_str)
    if root_path.is_symlink() or not root_path.is_dir() or not os.access(root_path, os.W_OK):
        return {"ready": False, "capability": False, "reason": "shared_storage_unwritable"}
    return {"ready": True, "capability": True, "reason": None}


__all__ = ["UnisocScanRunner", "probe_unisoc_dedup_first_host_status"]
