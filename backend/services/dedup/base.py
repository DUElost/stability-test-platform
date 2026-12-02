"""DedupMergeEngine：控制面 merge 的 vendor-CLI 薄接缝（ADR-0033 D4）。

接口只包 argv 构造与能力探测；round / 水位线 / 发布 / 登记仍在
``dedup_scan.run_merge_sync``。按平台分工（ADR-0032 v1.3 D11）：

- MTK：``StartLogScanMergeEngine`` 包现态 ``start_log_scan -merge_files_list``；
- UNISOC：``ScanResultGtMergeEngine`` 包已发布 Scan-Result-GT 的
  ``scan_result.py -merge_files_list``（含 ``CURRENT`` 分区，ADR-0062 v2.2 D6A）。

UNISOC 不得调用 MTK ``start_log_scan -merge_files_list``，也不得把 MTK 产出登记为其问题终表。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional


class MergeArgv(NamedTuple):
    """``build_merge_argv`` 的结构化返回（与历史 ``Tuple[List[str], Optional[Path]]`` 等价）。

    ``listfile`` 是 ``-merge_files_list`` 的临时清单（调用方在 ``finally`` 负责 unlink）；
    ``staging_dir`` 是 UNISOC GT 的 ``-o`` 输出目录（调用方在发布成功后负责清理，
    中心未配置时保留作交付物）。
    """

    argv: List[str]
    listfile: Optional[Path]
    staging_dir: Optional[Path] = None


class DedupMergeEngine(ABC):
    """控制面多 host merge 的防腐适配器（按平台分引擎，见模块 docstring）。

    不负责编排；子类只对本平台的 vendor CLI 负责。
    """

    @abstractmethod
    def supports_merge_files_list(self, tool: Dict[str, str]) -> bool:
        """探测或声明 vendor CLI 是否支持 ``-merge_files_list``。"""
        ...

    @abstractmethod
    def build_merge_argv(
        self,
        tool: Dict[str, str],
        org_files: List[str],
        side_argv: List[str],
    ) -> MergeArgv:
        """构造单次 merge 子进程 argv；临时产物清理责任见 ``MergeArgv``。"""
        ...
