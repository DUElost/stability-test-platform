"""Jira handoff B 段导出域 Settings（ADR-0042 / B11-U3 #4199 v1.1）。

覆盖 15.4 本机导出根、厂商 Path 前缀、过渡期代表补解全局并发上限与锁目录。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import Field, field_validator

from backend.core.settings.base import DomainSettings


class JiraHandoffExportSettings(DomainSettings):
    """控制面 B 段导出旋钮（env 名 = 字段名大写）。"""

    stp_jira_handoff_export_root: str = Field(default="/mnt/jxtinno-sonic")
    stp_jira_handoff_vendor_path_prefix: str = Field(default="/home/jxtinno/sonic_tinno")
    # 硬上限 = 1（#4199 v1.1 §3 B11-U3 / #4174 §5.3）：任何 >1 在 Settings 层即拒。
    stp_jira_handoff_dec_extract_max_concurrent: int = Field(default=1, ge=1, le=1)
    stp_jira_handoff_dec_extract_lock_dir: str = Field(
        default="/tmp/stp-jira-handoff-dec-extract"
    )
    # 过渡期 .DEC 补解临时工作目录：建议指向与根盘/PG 物理隔离的独立盘（如 /mnt/stp-aee/tmp-handoff-dec）；
    # 未设置时回落系统临时目录。
    stp_jira_handoff_dec_extract_work_dir: Optional[str] = Field(default=None)
    # 补解子进程 CPU nice 值（0 表示不包 nice；默认 15，与 ionice -c 3 联用；NVMe 调度器为 none 时 ionice 不生效）。
    stp_jira_handoff_dec_extract_nice: int = Field(default=15, ge=0, le=19)
    # 补解前对工作目录所在文件系统的可用空间硬底线（MiB；0 表示关闭检查；默认 512 MiB）。
    stp_jira_handoff_dec_extract_min_free_mb: int = Field(default=512, ge=0)

    @field_validator(
        "stp_jira_handoff_export_root",
        "stp_jira_handoff_vendor_path_prefix",
        "stp_jira_handoff_dec_extract_lock_dir",
        "stp_jira_handoff_dec_extract_work_dir",
        mode="before",
    )
    @classmethod
    def _strip_paths(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


@lru_cache(maxsize=1)
def get_jira_handoff_export_settings() -> JiraHandoffExportSettings:
    return JiraHandoffExportSettings()


def reset_jira_handoff_export_settings_cache() -> None:
    get_jira_handoff_export_settings.cache_clear()
