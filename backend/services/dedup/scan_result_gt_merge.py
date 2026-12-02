"""UNISOC 控制面 merge：已发布 Scan-Result-GT 的 ``scan_result.py -merge_files_list``（ADR-0032 v1.3 D11 / ADR-0062 v2.2 D6A）。

与 MTK 的 ``StartLogScanMergeEngine`` 分工：

- 本引擎**不得**调用 ``start_log_scan -merge_files_list``，也不得把 MTK 工具的
  ``Result_MergeFiles*.xls`` 登记为 UNISOC 问题终表（PlanRun 1750 实证：MTK 归并
  会丢 Assert 行——跨机回放 Assert 1 条 / Count 572 / DeviceCount 9，MTK 终表
  Assert 0 条）；
- UNISOC 输入是 B1 分区后的本轮 ``*_org.xls`` 中心路径清单：写进 UTF-8 临时
  listfile 后调用 ``scan_result.py -merge_files_list <listfile> -o <output_dir>``
  （不得再调用 ``scan_result.py -d``，该入口要求 ``{version}/{device}/`` 问题包
  目录树，在控制面平铺 ``*_org.xls`` 副本上退化退出码 1；输入 ``*_org.xls`` 原件
  由工具只读打开、不得改写），收割 ``<output_dir>/Result_MergeFiles.xls`` 交回
  ``dedup_scan`` 走既有发布 → 登记管线；
- 工具只认已发布且校验通过的包：``STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF``
  （``Scan-Result-GT/<version>``）→ ``tool_manifest.json`` 登记条目 →
  站点 ``packages/`` tarball 整包 sha256 与登记值一致 → 解到本机
  ``tools_cache`` 并落 ``.stp-verified`` 标记。任一环缺失即解析失败（返回
  ``None``），**不得**回落 MTK 工具或未登记的工作区源码（D11 第 5 条）。
  本模块在控制面内自校验，不 import ``backend.agent.tool_cache``（importlinter
  C3：控制面不得直连 Agent 包）；校验口径与之对齐（整包 sha + 安全成员 +
  包内相对入口）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

from backend.core.storage_root import resolve_control_plane_storage_root
from backend.services.dedup.base import DedupMergeEngine, MergeArgv

logger = logging.getLogger(__name__)

#: UNISOC merge 工具包引用键（控制面专用；与 Agent 侧
#: ``STP_UNISOC_SCAN_RESULT_PACKAGE_REF`` 分键，沿 #295/#518 的 Backend/Agent
#: 分键先例——控制面只认本键，不回落 Agent 源键）。
UNISOC_MERGE_PACKAGE_REF_ENV = "STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF"

#: ADR-0062 v2.1 D6A 钉死的工具族；引用指向其它族视为配置错误。
UNISOC_MERGE_PACKAGE_FAMILY = "Scan-Result-GT"

#: 校验通过标记（与 Agent ``tool_cache`` 同名同义：内容 = 登记的整包 sha）。
_VERIFIED_MARKER = ".stp-verified"

_DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parents[3] / "tool_manifest.json"


def _manifest_path(env: Mapping[str, str]) -> Path:
    explicit = (env.get("STP_TOOL_MANIFEST") or "").strip()
    return Path(explicit) if explicit else _DEFAULT_MANIFEST_PATH


def _load_manifest(env: Mapping[str, str]) -> dict:
    path = _manifest_path(env)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("unisoc_merge_manifest_unreadable path=%s", path)
        return {}
    return doc if isinstance(doc, dict) and isinstance(doc.get("tools"), dict) else {}


def _find_tool_entry(doc: dict, name: str, version: str) -> Optional[dict]:
    family = (doc.get("tools") or {}).get(name)
    if not isinstance(family, dict) or family.get("kind") != "tool":
        return None
    for entry in family.get("versions") or []:
        if isinstance(entry, dict) and str(entry.get("version")) == version:
            return entry
    return None


def _packages_root(env: Mapping[str, str]) -> Optional[Path]:
    raw = (env.get("STP_PACKAGES_ROOT") or "").strip()
    if raw:
        return Path(raw)
    center = resolve_control_plane_storage_root()
    return Path(center) / "packages" if center else None


def _tools_cache_root(env: Mapping[str, str]) -> Path:
    raw = (env.get("STP_TOOLS_CACHE_ROOT") or "").strip()
    if raw:
        return Path(raw)
    # 与 Agent 侧 ``{install}/tools_cache`` 同名：控制面缺省落在 manifest
    # （仓根 / bundle 根）旁，保证解压结果不进站点 packages/ 发布区。
    return _manifest_path(env).parent / "tools_cache"


def _safe_member(ti: tarfile.TarInfo) -> bool:
    """包成员安全判据（与 ``script_catalog._member_ok`` 同口径）。

    任一成员不安全即整包拒收：可执行工具的解压面不得借符号链接/设备文件
    逃出包目录。
    """
    name = ti.name
    if name.startswith("/") or ".." in Path(name).parts:
        return False
    if ti.issym() or ti.islnk() or ti.isdev():
        return False
    return ti.isfile() or ti.isdir()


def _ensure_verified_package(
    entry: dict, *, name: str, version: str, env: Mapping[str, str],
) -> Optional[Path]:
    """校验站点 tarball 并解到本机 tools_cache；返回包根目录，失败返回 None。"""
    expected_sha = str(entry.get("package_sha256") or "")
    if len(expected_sha) != 64:
        logger.warning(
            "unisoc_merge_package_unregistered_sha name=%s version=%s", name, version,
        )
        return None
    script_rel = str(entry.get("script") or "")
    script_path = Path(script_rel)
    if not script_rel or script_path.is_absolute() or ".." in script_path.parts:
        logger.warning(
            "unisoc_merge_package_bad_script name=%s version=%s script=%r",
            name, version, script_rel,
        )
        return None

    cache_root = _tools_cache_root(env)
    dest = cache_root / name / version
    marker = dest / _VERIFIED_MARKER
    if (
        marker.is_file()
        and marker.read_text(encoding="utf-8", errors="replace").strip() == expected_sha
        and (dest / script_path).is_file()
    ):
        return dest

    packages_root = _packages_root(env)
    if packages_root is None:
        logger.warning("unisoc_merge_packages_root_not_configured")
        return None
    tarball = packages_root / name / f"{version}.tar.gz"
    try:
        blob = tarball.read_bytes()
    except OSError:
        logger.warning("unisoc_merge_package_missing path=%s", tarball)
        return None
    actual_sha = hashlib.sha256(blob).hexdigest()
    if actual_sha != expected_sha:
        logger.warning(
            "unisoc_merge_package_sha_mismatch name=%s version=%s expected=%s actual=%s",
            name, version, expected_sha, actual_sha,
        )
        return None

    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".stp-unisoc-pkg-", dir=str(dest.parent)))
    try:
        with tarfile.open(tarball, "r:gz") as tar:
            members = tar.getmembers()
            if not all(_safe_member(m) for m in members):
                logger.warning(
                    "unisoc_merge_package_unsafe_member name=%s version=%s", name, version,
                )
                return None
            tar.extractall(path=staging, members=members)
        if not (staging / script_path).is_file():
            logger.warning(
                "unisoc_merge_package_entry_missing name=%s version=%s script=%s",
                name, version, script_rel,
            )
            return None
        # 旧解压结果先清后换，避免半新半旧的包树被执行。
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)
    except (tarfile.TarError, OSError):
        logger.warning(
            "unisoc_merge_package_unreadable name=%s version=%s", name, version,
            exc_info=True,
        )
        return None
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    marker.write_text(expected_sha + "\n", encoding="utf-8")
    logger.info(
        "unisoc_merge_package_verified name=%s version=%s root=%s", name, version, dest,
    )
    return dest


def resolve_unisoc_merge_tool(
    env: Mapping[str, str] | None = None,
) -> Optional[Dict[str, str]]:
    """解析控制面 UNISOC merge 工具（已发布 Scan-Result-GT 包）。

    返回 ``{"python", "script", "name", "version"}``；未配置、未登记、已退役
    或校验失败一律返回 ``None``（调用方按「工具未配置」跳过，**不得**改走
    MTK 工具）。
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    if env is None:
        # 字面量读取：env 清单扫描（env_inventory）只认字面量键名。
        ref = (os.getenv("STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF") or "").strip()
    else:
        ref = (environ.get(UNISOC_MERGE_PACKAGE_REF_ENV) or "").strip()
    if not ref:
        return None
    name, sep, version = ref.partition("/")
    name, version = name.strip(), version.strip()
    if not sep or not name or not version:
        logger.warning("unisoc_merge_package_ref_malformed ref=%r", ref)
        return None
    if name != UNISOC_MERGE_PACKAGE_FAMILY:
        logger.warning(
            "unisoc_merge_package_ref_wrong_family ref=%r expected=%s",
            ref, UNISOC_MERGE_PACKAGE_FAMILY,
        )
        return None

    entry = _find_tool_entry(_load_manifest(environ), name, version)
    if entry is None:
        logger.warning(
            "unisoc_merge_package_unregistered name=%s version=%s", name, version,
        )
        return None
    if entry.get("retired"):
        logger.warning("unisoc_merge_package_retired name=%s version=%s", name, version)
        return None

    root = _ensure_verified_package(entry, name=name, version=version, env=environ)
    if root is None:
        return None

    python_rel = entry.get("python")
    if python_rel:
        python_path = Path(str(python_rel))
        if python_path.is_absolute() or ".." in python_path.parts:
            logger.warning(
                "unisoc_merge_package_bad_python name=%s version=%s python=%r",
                name, version, python_rel,
            )
            return None
        python = str(root / python_path)
        if not Path(python).exists():
            logger.warning("unisoc_merge_package_python_missing path=%s", python)
            return None
    else:
        # manifest ``python: null`` = 用宿主解释器（与 Agent 包模式同义）。
        python = sys.executable
    return {
        "python": python,
        "script": str(root / str(entry["script"])),
        "name": name,
        "version": version,
    }


class ScanResultGtMergeEngine(DedupMergeEngine):
    """控制面 UNISOC merge：已发布 Scan-Result-GT ``scan_result.py -merge_files_list``。"""

    #: 终表文件名（``scan_result.py -merge_files_list -o`` 产出，与 MTK 链及下游登记 glob 同名）。
    OUTPUT_FILENAME = "Result_MergeFiles.xls"

    def supports_merge_files_list(self, tool: Dict[str, str]) -> bool:
        """Scan-Result-GT（2026.12.01+）提供 ``-merge_files_list``，不与 MTK 共用缓存。"""
        del tool
        return True

    def build_merge_argv(
        self,
        tool: Dict[str, str],
        org_files: List[str],
        side_argv: List[str],
    ) -> MergeArgv:
        """写 UTF-8 临时清单并构造 ``scan_result.py -merge_files_list <listfile> -o <output_dir>``。

        ``side_argv`` 是 MTK 工具的 ``-side`` 概念，GT 无此参数，显式丢弃；
        输入 ``*_org.xls`` 由 GT 只读打开，不拷贝、不改写原件。``listfile``
        由调用方在子进程结束后 ``finally`` 删除；``staging_dir`` 为本次隔离的
        ``-o`` 输出目录，发布到中心后清理、中心未配置时保留作交付物。
        """
        del side_argv
        output_dir = Path(tempfile.mkdtemp(prefix="stp_unisoc_merge_"))
        with tempfile.NamedTemporaryFile(
            "w",
            suffix=".txt",
            prefix="unisoc_merge_list_",
            dir=str(Path(tempfile.gettempdir())),
            delete=False,
            encoding="utf-8",
        ) as f:
            f.write("\n".join(org_files))
            listfile = Path(f.name)
        argv = [
            tool["python"],
            tool["script"],
            "-merge_files_list",
            str(listfile),
            "-o",
            str(output_dir),
        ]
        return MergeArgv(argv=argv, listfile=listfile, staging_dir=output_dir)

    def harvest_output(
        self,
        output_dir: Path,
        org_files: Sequence[str] = (),
        *,
        since: float = 0.0,
    ) -> Path:
        """校验并收割 ``-o <output_dir>`` 产出的 ``Result_MergeFiles.xls``。

        缺失或非文件时抛 ``RuntimeError``，由调用方按 merge 失败处理。
        """
        del org_files, since
        target = output_dir / self.OUTPUT_FILENAME
        if target.is_file():
            return target
        raise RuntimeError(
            f"scan_result.py -merge_files_list produced no {self.OUTPUT_FILENAME} "
            f"(output_dir={output_dir})"
        )