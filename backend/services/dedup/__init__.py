"""控制面 dedup merge 防腐层（ADR-0033 / ADR-0032 v1.3 D11）。

按平台分引擎：MTK 走 ``StartLogScanMergeEngine``（``start_log_scan -merge_files_list``），
UNISOC（含 ``CURRENT`` 分区）走 ``ScanResultGtMergeEngine``（已发布
Scan-Result-GT 的 ``scan_result.py -merge_files_list``）。
"""
from __future__ import annotations

from backend.services.dedup.base import DedupMergeEngine, MergeArgv
from backend.services.dedup.scan_result_gt_merge import (
    ScanResultGtMergeEngine,
    resolve_unisoc_merge_tool,
)
from backend.services.dedup.start_log_scan_merge import (
    StartLogScanMergeEngine,
    get_control_plane_merge_engine,
    reset_merge_capability_cache_for_tests,
)

__all__ = [
    "DedupMergeEngine",
    "MergeArgv",
    "ScanResultGtMergeEngine",
    "StartLogScanMergeEngine",
    "get_control_plane_merge_engine",
    "reset_merge_capability_cache_for_tests",
    "resolve_unisoc_merge_tool",
]
