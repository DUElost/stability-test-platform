"""ADR-0033 Phase B（#3075）+ ADR-0051：Agent 侧包拉取与 ``tools_cache`` 校验（platform script 族与外部工具族共用）。

消费链路（C2 单向派生的终端）：Git ``tool_manifest.json`` → 发布工具生成站点派生
副本 ``packages/manifest.json`` + ``packages/{name}/{version}.tar.gz``（中心存储）
→ 本模块拉取到**本机** ``tools_cache/{name}/{version}/`` 并按整包 ``package_sha256``
核验 → 返回包内 ``python``/``script`` 绝对路径给 scan_runner。

纪律：

- **失败即 fail-closed**（#3075 收口，已撤 C3 env 回退窗口）——任何一步不满足
  都返回 ``None`` 并打一条 ``tool_cache_*`` 日志，ScanRunner 保持未配置、
  EvidenceUploader 按缺失可观测降级，不再回退 env 路径。
- **引用键即唯一通道**：``STP_DEDUP_SCAN_PACKAGE_REF`` 未设 = 本模块整体 no-op，
  ScanRunner 保持未配置。
- 核验不过（sha 不符 / manifest 无条目 / 已退役 / 包体越界成员）一律拒绝落缓存；
  校验通过的目录写 ``.stp-verified`` 标记，命中即免重拷（幂等，只信 sha 不信 mtime）。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import sys
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

_VERIFY_MARKER = ".stp-verified"


@dataclass(frozen=True)
class PackageTool:
    """解析成功的包：绝对路径的包内解释器与入口脚本（``root`` = 核验后的包解压根）。"""

    name: str
    version: str
    python: str
    script: str
    root: str = ""


def parse_package_ref(ref: str) -> Optional[tuple[str, str]]:
    """纯函数：``"Name/2026.09.22"`` → ``(name, version)``；非法返回 None。"""
    raw = (ref or "").strip()
    if "/" not in raw:
        return None
    name, _, version = raw.partition("/")
    if not name or not version or "/" in version or name in (".", "..") or version in (".", ".."):
        return None
    return name, version


def _entry_for(packages_root: Path, name: str, version: str) -> Optional[dict]:
    """从站点派生副本读登记条目；缺失/退役/坏文件 → None（上层负责回退）。"""
    mf = packages_root / "manifest.json"
    try:
        doc = json.loads(mf.read_text(encoding="utf-8"))
        entries = doc["tools"][name]["versions"]
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("tool_cache_manifest_unreadable path=%s", mf)
        return None
    for e in entries:
        if e.get("version") == version:
            if e.get("retired"):
                logger.warning("tool_cache_entry_retired %s@%s", name, version)
                return None
            return e
    logger.warning("tool_cache_entry_missing %s@%s", name, version)
    return None


def _sha256_of(archive: BinaryIO) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: archive.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def _member_rejection(ti: tarfile.TarInfo) -> Optional[str]:
    """纯函数：成员越界判据。返回拒绝原因或 None（放行）。

    只收普通文件/目录/软链（venv 依赖 ``python → python3`` 链）；硬链、设备、
    FIFO 一律拒。路径必须相对且不含 ``..``。
    """
    name = ti.name
    if name.startswith("/") or any(seg == ".." for seg in Path(name).parts):
        return f"越界路径 {name!r}"
    if ti.issym():
        target = ti.linkname
        if os.path.isabs(target):
            return None  # 指向系统路径（如 /usr/bin/python3）：站点基座约定，PRD 支持矩阵内成立
        if any(seg == ".." for seg in Path(target).parts):
            return f"软链逃逸 {name!r} → {target!r}"
        return None
    if ti.isdir() or ti.isfile():
        return None
    return f"不支持的成员类型 {ti.type!r} @ {name!r}"


def _archive_rejection(members: Sequence[tarfile.TarInfo]) -> Optional[str]:
    """纯函数：整包越界判据（#3169）。返回拒绝原因或 None（放行）。

    逐成员的字面检查挡不住跨成员的组合：``d → /elsewhere`` 加 ``d/x``，第二个成员名本身合法，
    写入却顺着第一个成员落到解包根外；同名的「先软链、后普通文件」会改写软链目标。所以另加两条：

    - 路径唯一：每条路径至多出现一次；
    - 不经软链落盘：除软链成员自身外，任何成员路径都不得以某个软链成员为前缀。

    判据只比成员路径、不做 realpath 解析，与链式软链、解包顺序无关。2026-09-25 扫描站点全部
    214 个已发布包，两种形态均为 0，本判据零误拒。
    """
    links: set[tuple[str, ...]] = set()
    seen: set[tuple[str, ...]] = set()
    for ti in members:
        bad = _member_rejection(ti)
        if bad:
            return bad
        parts = PurePosixPath(ti.name).parts
        if not parts and not ti.isdir():
            return f"空成员名 {ti.name!r}"
        if parts in seen:
            return f"重复成员 {ti.name!r}"
        seen.add(parts)
        if ti.issym():
            links.add(parts)
    for ti in members:
        parts = PurePosixPath(ti.name).parts
        for i in range(1, len(parts) + 1):
            if parts[:i] in links and not (i == len(parts) and ti.issym()):
                return f"成员经软链落盘 {ti.name!r}（软链 {'/'.join(parts[:i])!r}）"
    return None


def _extract_kwargs() -> dict:
    """第二道防线：解释器支持 PEP 706 时用 ``tar`` 过滤器（顺软链解析后越出解包根即拒）。

    不用 ``data``：它拒绝一切绝对软链，而 venv 解释器按约定指向系统 python（Start-Log-Scan 的
    ``venv/bin/python3 → /usr/bin/python3``）。显式指定也避免 Python 3.14 把缺省改为 ``data`` 后
    判坏现有包。Agent 只要求 3.10+，无回移的旧解释器（3.10.12 / 3.11.4 以前）只剩
    ``_archive_rejection`` 这一道——它是权威判据。
    """
    return {"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}


def _relative_member_error(value: object) -> Optional[str]:
    """manifest 的 ``python`` / ``script`` 字段判据：与登记侧 ``validate_relative_member`` 逐分支对齐。

    Agent 包不带 ``tools/``，故独立实现；三份实现的裁决由
    ``tests/test_adr0051_package_member_validator_parity_3197.py`` 同输入集对拍钉住。
    """
    if not isinstance(value, str) or not value:
        return "必须是包内相对路径（非空）"
    if value.startswith("/") or "\\" in value or ":" in value.split("/")[0]:
        return "不得绝对/含反斜杠/带盘符"
    if any(seg in ("", "..") for seg in value.split("/")):
        return "不得含 '..' 或空段"
    return None


def _verified_digest(dest: Path) -> Optional[str]:
    """Missing/malformed markers are repairable. An I/O error is not proof of a stale tree."""
    marker = dest / _VERIFY_MARKER
    try:
        if not stat.S_ISREG(marker.lstat().st_mode):
            return None
        raw = marker.read_bytes().strip()
    except FileNotFoundError:
        return None
    return raw.decode("ascii") if re.fullmatch(rb"[0-9a-f]{64}", raw) else None


def _publish_package(dest: Path, tarball: Path, package_sha256: str) -> Optional[Path]:
    """Called only by the lock holder, after rechecking the target."""
    name, version = dest.parent.name, dest.name
    if not tarball.is_file():
        logger.warning("tool_cache_tarball_missing %s", tarball)
        return None
    with tempfile.TemporaryDirectory(prefix=f".{version}.tmp-", dir=dest.parent, ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp) / "ready"
        with tarball.open("rb") as archive:
            actual = _sha256_of(archive)
            if actual != package_sha256:
                logger.error("tool_cache_sha_mismatch %s@%s expected=%s actual=%s",
                             name, version, package_sha256[:12], actual[:12])
                return None
            # Hash and unpack the same open file even if the source path changes.
            archive.seek(0)
            with tarfile.open(fileobj=archive, mode="r:gz") as tar:
                bad = _archive_rejection(tar.getmembers())
                if bad:
                    logger.error("tool_cache_unsafe_member %s@%s: %s——整包拒绝", name, version, bad)
                    return None
                stage.mkdir(mode=0o700)
                tar.extractall(path=stage, **_extract_kwargs())
        # Only the publisher may create this file, never an archive member.
        with (stage / _VERIFY_MARKER).open("x", encoding="ascii") as marker:
            marker.write(package_sha256 + "\n")
        if dest.exists():
            os.replace(dest, Path(tmp) / "stale")
        os.replace(stage, dest)
    logger.info("tool_cache_verified %s@%s → %s", name, version, dest)
    return dest


def ensure_package(
    name: str, version: str, package_sha256: str, packages_root: Path, cache_root: Path
) -> Optional[Path]:
    """Return a verified local package or None. Published versions are immutable (ADR-0051)."""
    if not package_sha256 or any(
        not part or part.startswith(".") or "/" in part or "\x00" in part for part in (name, version)
    ):
        return None
    dest = cache_root / name / version
    try:
        if dest.parent.is_symlink() or dest.is_symlink():
            return None
        if _verified_digest(dest) == package_sha256:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Linux flock is per open file description. Open separately on every miss
        # so threads and processes contend alike. Never unlink the lock inode.
        fd = os.open(dest.parent / f".{version}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = _verified_digest(dest)
            if current is not None:
                if current == package_sha256:
                    return dest
                # A reader may still be opening the previously returned script.
                logger.error("tool_cache_digest_conflict %s@%s", name, version)
                return None
            return _publish_package(dest, packages_root / name / f"{version}.tar.gz", package_sha256)
        finally:
            os.close(fd)
    except (OSError, tarfile.TarError, EOFError, zlib.error) as exc:
        logger.error("tool_cache_extract_failed %s@%s: %s", name, version, exc)
        return None


def _packages_root(env: Mapping[str, str]) -> Optional[Path]:
    raw = (env.get("STP_PACKAGES_ROOT") or "").strip()
    if raw:
        return Path(raw)
    aee_nfs = (env.get("STP_CONTROL_PLANE_STORAGE_ROOT") or "").strip() or (
        env.get("STP_AEE_NFS_ROOT") or ""
    ).strip()
    if aee_nfs:
        return Path(aee_nfs) / "packages"
    return None


def _cache_root(env: Mapping[str, str]) -> Optional[Path]:
    raw = (env.get("STP_TOOLS_CACHE_ROOT") or "").strip()
    if raw:
        return Path(raw)
    install = (env.get("AGENT_INSTALL_DIR") or "").strip()
    if install:
        return Path(install) / "tools_cache"
    return None


def resolve_packaged_tool(ref_env_key: str, env: Optional[Mapping[str, str]] = None) -> Optional[PackageTool]:
    """按 ``ref_env_key``（值为 ``"Name/version"``）解析包工具：拉取核验成功 → 包内路径，否则 None。

    每个族一个独立引用键（#3075 C6 同款唯一通道：键为空 = 整体 no-op）；
    ADR-0051 Phase 4a 起 scan_runner 与 UnisocScanRunner 共用本泛化入口。
    """
    environ = env if env is not None else os.environ
    parsed = parse_package_ref(environ.get(ref_env_key, ""))
    if not parsed:
        return None
    return resolve_packaged_tool_ref(parsed[0], parsed[1], environ)


def resolve_packaged_tool_ref(
    name: str, version: str, env: Optional[Mapping[str, str]] = None
) -> Optional[PackageTool]:
    """按 ``(name, version)`` 解析包工具：站点副本登记条目 → 整包 sha 核验拉取 → 入口字段包内校验。

    失败一律 None——调用方负责 fail-closed：env 引用键路径（展锐 / dedup）保持未配置，
    脚本包声明的工具依赖（ADR-0051 v1.7 D7，``script_packages.inject_required_tools``）同样拒绝执行。
    """
    environ = env if env is not None else os.environ
    packages_root = _packages_root(environ)
    cache_root = _cache_root(environ)
    if not packages_root or not cache_root:
        logger.warning("tool_cache_roots_undefined ref=%s——STP_PACKAGES_ROOT/AGENT_INSTALL_DIR 缺失，保持未配置", version)
        return None
    entry = _entry_for(packages_root, name, version)
    if not entry:
        return None
    sha = str(entry.get("package_sha256", ""))
    if not (len(sha) == 64 and all(c in "0123456789abcdef" for c in sha.lower())):
        logger.warning("tool_cache_bad_sha %s@%s=%r，拒绝使用", name, version, sha[:16])
        return None
    pkg_dir = ensure_package(name, version, sha, packages_root, cache_root)
    if not pkg_dir:
        return None
    # 字段在**消费时刻**再判一次（#3169）：`pkg_dir / "/abs"` 会丢掉左段，`".."` 会越出包目录——
    # 包身份核验通过后去执行包外文件。判据与登记侧同口径。
    raw_python, raw_script = entry.get("python"), entry.get("script")
    for field, value in (("python", raw_python), ("script", raw_script)):
        if field == "python" and not value:
            continue  # ADR-0051 D4：``python: null`` = 包内无解释器，用 Agent 自身解释器
        err = _relative_member_error(value)
        if err:
            logger.error("tool_cache_entry_path_invalid %s@%s %s=%r：%s——拒绝使用",
                         name, version, field, value, err)
            return None
    # 解释器只做字面 containment：venv 的 python 按约定是指向系统解释器的软链，解析后必在包外。
    python_abs = pkg_dir.joinpath(*str(raw_python).split("/")) if raw_python else Path(sys.executable)
    script_abs = pkg_dir.joinpath(*str(raw_script).split("/"))
    if not python_abs.is_file() or not script_abs.is_file():
        logger.error("tool_cache_entry_paths_missing %s@%s python=%s script=%s", name, version, python_abs, script_abs)
        return None
    # 脚本则须实体在包内：不得经包内软链指向包外文件。
    if not script_abs.resolve().is_relative_to(pkg_dir.resolve()):
        logger.error("tool_cache_entry_script_outside %s@%s script=%s", name, version, script_abs)
        return None
    return PackageTool(
        name=name, version=version, python=str(python_abs), script=str(script_abs), root=str(pkg_dir),
    )


def resolve_packaged_scan_tool(env: Optional[Mapping[str, str]] = None) -> Optional[PackageTool]:
    """scan_runner 的既有入口（#3075 C6）：委托泛化 resolver，行为不变。"""
    return resolve_packaged_tool("STP_DEDUP_SCAN_PACKAGE_REF", env)
