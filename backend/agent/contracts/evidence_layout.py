"""证据区目录契约——命名、相对路径与无损复制（ADR-0062 D9 第 6 条，B8 G6）。

**为什么是契约模块**：证据区由 Agent 写入、控制面校验与消费，两侧必须对
“同一身份对应哪个相对路径”给出逐字相同的答案。Agent 侧经同包相对导入
（from .contracts.evidence_layout import ...），控制面侧绝对导入
（backend.agent.contracts.evidence_layout）。模块体只依赖标准库，import 期无 I/O。

**命名输入的来源**：D9 第 6 条要求 {项目名}_{软件版本缩写}_{测试开始时间戳}
取自设备属性。G6 不重读当前设备属性（设备可能已刷机、离线或 Agent 重启），
而是使用 DLE 在**采集登记时固化的** local_path：Agent 的 AEE 采集器当时用
get_aee_log_folder_name（离线工具 _get_aee_log_folder_name 规则）把 getprop
结果固化成目录名，local_path 作为 DLE 的不可变字段保留该派生结果。本模块只
校验该目录名的形状并原样复用；属性来源缺失（路径不含该分量）由上层记为
显式失败，不猜测、不回落到设备当前状态。

目录布局（D9 第 6 条）::

    {证据区根}/
    └── {主PlanRun编号}_{采集时目录名}/{SN}/{事件目录名}

采集时目录名形如 {product}_{version}_{timestamp}[_SU][_MMDD]_MonkeyAEEinfo，
由 get_aee_log_folder_name 产出。本模块不重新实现该规则，只校验已固化的结果。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path, PurePosixPath
from typing import Optional

from .aee_event_dirs import is_event_dir_basename

#: 证据区顶层族名；与 backend.storage_families.EVIDENCE_FAMILY 同字面量。
EVIDENCE_ROOT = "evidence"

#: 命名规则版本。规则实现是 backend.agent.aee.folder_name.get_aee_log_folder_name
#: （对齐 automation-toolkit 的 _get_aee_log_folder_name）。
#: 发布记录把该版本与固化目录名一起持久化；规则演进只能新增版本，不改已有规则。
NAMING_RULE_VERSION = "aee-folder-name/v1"

# 产品名允许点号（如 MLD.NX3，历史命名）；禁止空名、路径分隔符与 ..。
_FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*_MonkeyAEEinfo$")
_UNISOC_FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*_MonkeyYloginfo$")
_UNISOC_EVENT_DIR_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*-\d{4}-\d{2}-\d{2}-\d{6}(?:_s\d+)?$"
)
_SAFE_COMPONENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_EVENT_SUBDIRS = frozenset({"aee_exp", "vendor_aee_exp"})
_UNISOC_EVENTS_ROOT_DIR = "uniview_events"

#: 稳态代表证据中解析产物叶子名（#4199 B11-U4 / #4174 §5.3）。
EXP_MAIN_NAME = "__exp_main.txt"


class EvidenceLayoutError(ValueError):
    """证据区路径或目录名不符合 D9 契约。"""


def is_dec_dir_name(name: str) -> bool:
    """事件树内解析产物目录名（``*.DEC`` / ``*.dbg.DEC``）。"""
    return bool(name) and name.endswith(".DEC")


def list_dec_exp_mains(root: Path | str) -> list[Path]:
    """返回 ``root`` 下全部 ``*.DEC/__exp_main.txt``（忽略 symlink）。"""
    base = Path(root)
    found: list[Path] = []
    if not base.is_dir() or base.is_symlink():
        return found
    for path in sorted(base.rglob(EXP_MAIN_NAME)):
        if path.is_symlink() or not path.is_file():
            continue
        if is_dec_dir_name(path.parent.name):
            found.append(path)
    return found


def list_dbg_files(root: Path | str) -> list[Path]:
    """返回 ``root`` 下不在 ``*.DEC`` 内的普通 ``*.dbg`` 文件。"""
    base = Path(root)
    found: list[Path] = []
    if not base.is_dir() or base.is_symlink():
        return found
    for path in sorted(base.rglob("*.dbg")):
        if path.is_symlink() or not path.is_file():
            continue
        rel_parts = path.relative_to(base).parts
        if any(is_dec_dir_name(part) for part in rel_parts[:-1]):
            continue
        found.append(path)
    return found


def safe_rmtree_no_follow(root: Path | str) -> None:
    """删除目录树：不跟随 symlink；必要时仅对真实目录/文件恢复权限以便删除。

    用于清理 ``chmod 000`` 半成品临时目录（#4199 v1.3 B11-U6）。对 symlink 只
    ``unlink`` 链接本身，绝不 ``chmod`` / 删除其外部目标。自实现深度优先删除，
    避免 ``shutil.rmtree`` 的 ``onexc`` 重试在 Python 3.12+ 对 ``os.open`` 签名不兼容。
    """
    base = str(root)
    if not os.path.lexists(base):
        return

    def _chmod_real(path: str) -> None:
        try:
            st = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            return
        try:
            os.chmod(path, 0o700 if stat.S_ISDIR(st.st_mode) else 0o600)
        except OSError:
            return

    def _rm(path: str) -> None:
        try:
            st = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            try:
                os.unlink(path)
            except OSError:
                pass
            return
        _chmod_real(path)
        entries: list[str] = []
        try:
            with os.scandir(path) as it:
                entries = [entry.path for entry in it]
        except OSError:
            _chmod_real(path)
            try:
                with os.scandir(path) as it:
                    entries = [entry.path for entry in it]
            except OSError:
                return
        for child in entries:
            _rm(child)
        try:
            os.rmdir(path)
        except OSError:
            _chmod_real(path)
            try:
                os.rmdir(path)
            except OSError:
                return

    _rm(base)


def resolve_valid_aee_extract_exp_main(
    work_dir: Path | str,
    *,
    dbg_name: str,
) -> Path:
    """四重产出实证：唯一合法 ``*.DEC`` + 全树零 symlink + 非空可读 ``__exp_main.txt``。

    供控制面补解与 Agent 代表解包共用（#4199 v1.2 B11-U5 / ADR-0054）。
    优先 ``{dbg_name}.DEC``；否则要求 ``work_dir`` 下恰有唯一普通 ``*.DEC`` 目录。
    任一核验失败抛 ``EvidenceLayoutError``（fail-closed）。
    目录发现 / ``assert_no_symlinks`` / 路径探测 / 文件读取中的任何 ``OSError``
    （含不可进入的 ``chmod 000`` 目录）统一收口为 ``EvidenceLayoutError``
    （#4199 v1.3 B11-U6）。
    """
    try:
        return _resolve_valid_aee_extract_exp_main_inner(work_dir, dbg_name=dbg_name)
    except EvidenceLayoutError:
        raise
    except OSError as exc:
        raise EvidenceLayoutError(
            f"aee_extract output inaccessible for {dbg_name!r}: {exc}"
        ) from exc


def _resolve_valid_aee_extract_exp_main_inner(
    work_dir: Path | str,
    *,
    dbg_name: str,
) -> Path:
    base = Path(work_dir)
    if not dbg_name or base.is_symlink() or not base.is_dir():
        raise EvidenceLayoutError(
            f"aee_extract work dir invalid for {dbg_name!r}: {base}"
        )

    preferred = base / f"{dbg_name}.DEC"
    if preferred.exists() or preferred.is_symlink():
        if preferred.is_symlink() or not preferred.is_dir():
            raise EvidenceLayoutError(
                f"aee_extract .DEC is not a plain directory: {preferred}"
            )
        dec_dir = preferred
    else:
        found = [
            path
            for path in sorted(base.glob("*.DEC"))
            if path.is_dir() and not path.is_symlink()
        ]
        symlink_hits = [path for path in base.glob("*.DEC") if path.is_symlink()]
        if symlink_hits:
            raise EvidenceLayoutError(
                f"aee_extract .DEC must not be a symlink: {symlink_hits[0]}"
            )
        if not found:
            raise EvidenceLayoutError(
                f"aee_extract produced no .DEC directory for {dbg_name}"
            )
        if len(found) > 1:
            raise EvidenceLayoutError(
                f"aee_extract produced ambiguous .DEC directories for {dbg_name}: "
                f"{[path.name for path in found]}"
            )
        dec_dir = found[0]

    assert_no_symlinks(dec_dir)

    exp_main = dec_dir / EXP_MAIN_NAME
    if exp_main.is_symlink() or not exp_main.is_file():
        raise EvidenceLayoutError(
            f"aee_extract missing plain {EXP_MAIN_NAME}: {exp_main}"
        )
    try:
        size = exp_main.stat().st_size
    except OSError as exc:
        raise EvidenceLayoutError(
            f"aee_extract {EXP_MAIN_NAME} unstatable: {exp_main}"
        ) from exc
    if size <= 0:
        raise EvidenceLayoutError(
            f"aee_extract {EXP_MAIN_NAME} is empty: {exp_main}"
        )
    try:
        text = exp_main.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EvidenceLayoutError(
            f"aee_extract {EXP_MAIN_NAME} not UTF-8 readable: {exp_main}"
        ) from exc
    if not text.strip():
        raise EvidenceLayoutError(
            f"aee_extract {EXP_MAIN_NAME} is blank: {exp_main}"
        )
    return exp_main


def _require_component(value: str, field: str) -> str:
    if not value or value in (".", "..") or not _SAFE_COMPONENT_RE.match(value):
        raise EvidenceLayoutError(f"{field} is not a safe path component: {value!r}")
    return value


def is_unisoc_event_dir_basename(name: str) -> bool:
    """展锐不可变单次发生目录名（形如 ``{orig_dir}-{YYYY-MM-DD-HHMMSS}[_s{seq}]``）。"""
    return bool(name) and bool(_UNISOC_EVENT_DIR_RE.match(name))


def validate_collection_folder(name: str, *, platform: Optional[str] = None) -> str:
    """校验采集时固化的目录名（MTK ``*_MonkeyAEEinfo`` 或展锐 ``*_MonkeyYloginfo``）。"""
    norm = (platform or "").strip().lower()
    if norm == "mtk":
        if not name or not _FOLDER_RE.match(name):
            raise EvidenceLayoutError(
                f"collection folder is not an AEE folder name: {name!r}"
            )
        return name
    if norm == "unisoc":
        if not name or not _UNISOC_FOLDER_RE.match(name):
            raise EvidenceLayoutError(
                f"collection folder is not a UNISOC Yloginfo folder name: {name!r}"
            )
        return name
    if not name or not (_FOLDER_RE.match(name) or _UNISOC_FOLDER_RE.match(name)):
        raise EvidenceLayoutError(
            f"collection folder is not a valid evidence folder name: {name!r}"
        )
    return name


def validate_event_dir(name: str, *, platform: Optional[str] = None) -> str:
    """校验事件目录名（MTK ``{ts}_db.{XX}`` 或展锐 ``{orig_dir}-{YYYY-MM-DD-HHMMSS}[_s{seq}]``）。"""
    norm = (platform or "").strip().lower()
    if norm == "mtk":
        if not name or not is_event_dir_basename(name):
            raise EvidenceLayoutError(f"event dir name is not an AEE event dir: {name!r}")
        return name
    if norm == "unisoc":
        if not name or not is_unisoc_event_dir_basename(name):
            raise EvidenceLayoutError(
                f"event dir name is not a UNISOC immutable event dir: {name!r}"
            )
        return name
    if not name or not (is_event_dir_basename(name) or is_unisoc_event_dir_basename(name)):
        raise EvidenceLayoutError(f"event dir name is not a valid event dir: {name!r}")
    return name


def collection_folder_from_event_path(
    local_path: str,
    *,
    serial: str,
    event_dir: Optional[str] = None,
    platform: Optional[str] = None,
) -> tuple[str, str]:
    """从采集时固化的 DLE.local_path 取 (采集目录名, 事件目录名)。

    - MTK 布局：``{local_root}/{采集目录名_MonkeyAEEinfo}/{serial}/{aee_exp|vendor_aee_exp}/{事件目录名}``
    - UNISOC 布局：``{local_root}/uniview_events/{scope}/{采集目录名_MonkeyYloginfo}/{serial}/{不可变发生目录名}``
    """
    _require_component(serial, "serial")
    raw = str(local_path or "")
    if not raw or not Path(raw).is_absolute():
        raise EvidenceLayoutError(f"local_path must be absolute: {raw!r}")
    parts = Path(raw).parts
    if len(parts) < 5:
        raise EvidenceLayoutError(f"local_path has no valid collection layout: {raw!r}")
    leaf = parts[-1]
    norm = (platform or "").strip().lower()

    # 优先识别 UNISOC 不可变事件路径：.../uniview_events/{scope}/{folder_MonkeyYloginfo}/{serial}/{event_dir}
    is_unisoc_layout = (
        len(parts) >= 6
        and parts[-5] == _UNISOC_EVENTS_ROOT_DIR
        and parts[-2] == serial
        and bool(_UNISOC_FOLDER_RE.match(parts[-3]))
    )
    if norm == "unisoc" or (not norm and is_unisoc_layout):
        if not is_unisoc_layout:
            raise EvidenceLayoutError(f"local_path has no UNISOC uniview_events layout: {raw!r}")
        validated_event = validate_event_dir(event_dir or leaf, platform="unisoc")
        if leaf != validated_event:
            raise EvidenceLayoutError(
                f"local_path event dir mismatch: {leaf!r} != {validated_event!r}"
            )
        return validate_collection_folder(parts[-3], platform="unisoc"), validated_event

    validated_event = validate_event_dir(event_dir or leaf, platform="mtk")
    if leaf != validated_event:
        raise EvidenceLayoutError(
            f"local_path event dir mismatch: {leaf!r} != {validated_event!r}"
        )
    if parts[-2] not in _EVENT_SUBDIRS:
        raise EvidenceLayoutError(
            f"local_path is not under aee_exp/vendor_aee_exp: {raw!r}"
        )
    if parts[-3] != serial:
        raise EvidenceLayoutError(
            f"local_path serial mismatch: {parts[-3]!r} != {serial!r}"
        )
    return validate_collection_folder(parts[-4], platform="mtk"), validated_event


def primary_folder_name(root_plan_run_id: int, collection_folder: str) -> str:
    """主文件夹名：{主PlanRun编号}_{采集时目录名}（同一链根共享物理父目录）。"""
    if type(root_plan_run_id) is not int or root_plan_run_id <= 0:
        raise EvidenceLayoutError("root_plan_run_id must be a positive int")
    folder = f"{root_plan_run_id}_{validate_collection_folder(collection_folder)}"
    if len(folder) > 255:
        raise EvidenceLayoutError(f"primary folder too long: {len(folder)}")
    return folder


def _folder_platform(collection_folder: str) -> str:
    if _UNISOC_FOLDER_RE.match(collection_folder):
        return "unisoc"
    return "mtk"


def evidence_rel_path(
    *,
    root_plan_run_id: int,
    collection_folder: str,
    serial: str,
    event_dir: str,
) -> str:
    """构造相对日志根的完整证据路径（POSIX 分隔符，用于持久化与回执）。"""
    primary = primary_folder_name(root_plan_run_id, collection_folder)
    _require_component(serial, "serial")
    validate_event_dir(event_dir, platform=_folder_platform(collection_folder))
    return "/".join((EVIDENCE_ROOT, primary, serial, event_dir))


def parse_evidence_rel_path(
    rel_path: str,
    *,
    root_plan_run_id: Optional[int] = None,
    serial: Optional[str] = None,
    event_dir: Optional[str] = None,
) -> tuple[str, str, str, str]:
    """解析并校验证据相对路径；可选地把三段身份与期望值逐字比对。

    返回 (evidence, 主文件夹, SN, 事件目录名)。越根、缺段、多段、反斜杠、
    绝对路径、错误的链根前缀、错误 SN 与错误事件目录都在这里拒绝。
    """
    raw = str(rel_path or "")
    if not raw or "\\" in raw or raw.startswith("/"):
        raise EvidenceLayoutError(f"evidence path must be relative posix: {raw!r}")
    parts = PurePosixPath(raw).parts
    if len(parts) != 4 or parts[0] != EVIDENCE_ROOT:
        raise EvidenceLayoutError(f"evidence path must be evidence/<primary>/<SN>/<event>: {raw!r}")
    primary, sn, name = parts[1], parts[2], parts[3]
    prefix, _, folder = primary.partition("_")
    if not prefix.isdigit() or int(prefix) <= 0:
        raise EvidenceLayoutError(f"primary folder has no run prefix: {primary!r}")
    if root_plan_run_id is not None and int(prefix) != int(root_plan_run_id):
        raise EvidenceLayoutError(
            f"primary folder belongs to another chain root: {prefix} != {root_plan_run_id}"
        )
    validate_collection_folder(folder)
    _require_component(sn, "serial")
    if serial is not None and sn != serial:
        raise EvidenceLayoutError(f"evidence serial mismatch: {sn!r} != {serial!r}")
    validate_event_dir(name, platform=_folder_platform(folder))
    if event_dir is not None and name != event_dir:
        raise EvidenceLayoutError(f"evidence event dir mismatch: {name!r} != {event_dir!r}")
    return (parts[0], primary, sn, name)


def dir_sha256_and_size(root: Path | str) -> tuple[str, int]:
    """目录 sha256 与字节总量：相对路径 + 文件字节，按排序遍历（单遍）。

    与 EventUploader 的历史实现逐字一致（目录内容身份）。Agent 自校验与
    控制面复核必须使用同一算法，否则同一份证据会得到两个哈希。
    """
    base = Path(root)
    digest = hashlib.sha256()
    size = 0
    for path in sorted(base.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(base)).encode())
            with open(path, "rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
                    size += len(chunk)
    return digest.hexdigest(), size


def assert_no_symlinks(root: Path | str) -> None:
    """事件目录必须是普通目录树；任何 symlink 或不可进入/不可读项都拒绝。

    不用 ``Path.rglob``：它对 mode ``000`` 子目录静默跳过、不抛
    ``PermissionError``，会让顶层 ``__exp_main.txt`` 合法时的嵌套不可读子树
    误通过核验（#4199 v1.3 B11-U6 第 1 轮复核）。改用 ``os.walk`` +
    ``onerror`` fail-closed。
    """
    base = os.fspath(root)

    def _fail(path: str, exc: BaseException) -> None:
        raise EvidenceLayoutError(
            f"unreadable path under event dir (fail-closed): {path}: {exc}"
        ) from exc

    try:
        st = os.lstat(base)
    except OSError as exc:
        _fail(base, exc)
    if stat.S_ISLNK(st.st_mode):
        raise EvidenceLayoutError(f"symlink not allowed: {base}")

    def _onerror(err: OSError) -> None:
        _fail(getattr(err, "filename", None) or base, err)

    for dirpath, dirnames, filenames in os.walk(
        base, topdown=True, followlinks=False, onerror=_onerror
    ):
        for name in (*dirnames, *filenames):
            path = os.path.join(dirpath, name)
            try:
                entry_st = os.lstat(path)
            except OSError as exc:
                _fail(path, exc)
            if stat.S_ISLNK(entry_st.st_mode):
                raise EvidenceLayoutError(
                    f"symlink not allowed under event dir: {path}"
                )


def ensure_dir_under_root(root: Path | str, parts: tuple[str, ...] | list[str]) -> Path:
    """在 root 下逐段创建目录，拒绝任何已存在的 symlink 分量。"""
    base = Path(root)
    if not base.is_dir() or base.is_symlink():
        raise EvidenceLayoutError(f"root is not a plain directory: {base}")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(base, flags)
    try:
        for part in parts:
            _require_component(part, "path component")
            try:
                os.mkdir(part, mode=0o755, dir_fd=fd)
            except FileExistsError:
                pass
            try:
                next_fd = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise EvidenceLayoutError(
                    f"path component is not a plain directory: {part!r}"
                ) from exc
            os.close(fd)
            fd = next_fd
    finally:
        os.close(fd)
    return base.joinpath(*parts)


def copytree_no_symlinks(
    src: Path | str,
    dest: Path | str,
    *,
    dest_root: Path | str,
) -> None:
    """把事件目录复制到一个**新**叶子目录；源与目的都不接受 symlink。

    dest 必须尚不存在（O_EXCL 语义）：调用方先写同目录临时叶子，校验后
    rename 到正式目的路径，因此正式目的路径不会是“写到一半”的目录。
    父目录经 ensure_dir_under_root 逐段无 symlink 打开。
    """
    src_path = Path(src)
    dest_path = Path(dest)
    root_path = Path(dest_root)
    if src_path.is_symlink() or not src_path.is_dir():
        raise EvidenceLayoutError(f"source is not a plain directory: {src_path}")
    try:
        dest_rel = dest_path.relative_to(root_path)
    except ValueError as exc:
        raise EvidenceLayoutError(f"destination is not under {root_path}: {dest_path}") from exc
    if dest_rel.is_absolute() or ".." in dest_rel.parts or not dest_rel.parts:
        raise EvidenceLayoutError(f"destination escapes root: {dest_path}")
    ensure_dir_under_root(root_path, list(dest_rel.parts[:-1]))
    leaf = dest_rel.parts[-1]
    _require_component(leaf, "destination leaf")
    try:
        os.mkdir(dest_path, mode=0o755)
    except FileExistsError as exc:
        raise FileExistsError(f"destination already exists: {dest_path}") from exc

    try:
        for current, dirs, files in os.walk(src_path, topdown=True, followlinks=False):
            current_path = Path(current)
            rel = current_path.relative_to(src_path)
            for name in dirs:
                source_entry = current_path / name
                if source_entry.is_symlink():
                    raise EvidenceLayoutError(
                        f"symlink not allowed under event dir: {source_entry}"
                    )
                (dest_path / rel / name).mkdir(mode=0o755)
            for name in files:
                source_entry = current_path / name
                if source_entry.is_symlink() or not source_entry.is_file():
                    raise EvidenceLayoutError(
                        f"unsupported file type under event dir: {source_entry}"
                    )
                shutil.copyfile(source_entry, dest_path / rel / name)
    except BaseException:
        shutil.rmtree(dest_path, ignore_errors=True)
        raise
