"""ADR-0025 归档-3 / ADR-0028 Track B: DLE-backed extract (+ merge xls copy)."""

from __future__ import annotations

import logging
import shutil
from collections import defaultdict
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
import xlrd

from backend.agent.contracts.aee_event_dirs import event_dir_basename_from_path
from backend.core.dedup_platform import scan_artifact_uri_platform
from backend.models.plan_run_artifact import PlanRunArtifact
from backend.services import issue_fact_store as facts
from backend.services import partition_mode_admission
from backend.services.partition_scope import partition_rows

logger = logging.getLogger(__name__)

# #1070: jira 事件目录内完成凭据；缺此文件视为半成品，不得跳过重拷。
_EXTRACT_COMPLETE_MARKER = ".stp_extract_complete"

# ADR-0033 / #3013：extract 成功后登记的 PlanRunArtifact 类型（目录 → 下载侧 zip）。
ARTIFACT_TYPE_EXTRACT = "extract_bundle"

#: ``run_context.extract.missing_items`` 的留存上限（#2186）：缺口要能下钻，但不能把**无界**
#: 列表写进 run_context（行数随 fleet 规模线性增长）。超出只记总数，前端显示"还有 N 条"。
_MISSING_ITEMS_MAX = 20


def _remember_missing(items: list[str], raw: str) -> None:
    """有界记录缺失条目：保持首次出现顺序，重复路径不重复记（#2186）。"""
    if len(items) >= _MISSING_ITEMS_MAX or raw in items:
        return
    items.append(raw)


def _merge_uri_is_platform_partitioned(uri: str) -> bool:
    norm = uri.replace("\\", "/").lower()
    return "/merge/mtk/" in norm or "/merge/unisoc/" in norm


def _resolve_merge_xls_jira_dest(jira_dir: Path, merge_xls: Path) -> Path:
    """jira bundle 落点：分区 URI 进 ``merge/{platform}/``，避免同 basename 静默丢弃（#766）。"""
    from backend.core.artifact_paths import path_under_root
    from backend.core.dedup_platform import scan_artifact_uri_platform

    uri = str(merge_xls)
    if _merge_uri_is_platform_partitioned(uri):
        platform = scan_artifact_uri_platform(uri)
        return path_under_root(jira_dir, "merge", platform, merge_xls.name)
    return path_under_root(jira_dir, merge_xls.name)


def _alt_merge_xls_dest_on_collision(jira_dir: Path, merge_xls: Path) -> Path | None:
    """Legacy flat URI 撞名时用 ``_{platform}`` 后缀；仍冲突则返回 None。"""
    from backend.core.artifact_paths import path_under_root
    from backend.core.dedup_platform import scan_artifact_uri_platform

    platform = scan_artifact_uri_platform(str(merge_xls))
    alt_name = f"{merge_xls.stem}_{platform}{merge_xls.suffix}"
    if alt_name == merge_xls.name:
        return None
    try:
        alt = path_under_root(jira_dir, alt_name)
    except Exception:
        return None
    if alt.exists():
        return None
    return alt


def parse_event_dir_names_from_xls(
    xls_path: Path,
    *,
    allowed_serials: list[str] | None = None,
) -> set[str]:
    """Read merge/scan xls Path column → event directory basenames.

    Kept for scan-scope / tooling; extract no longer uses this (#213 B2).

    ``allowed_serials=None`` keeps every row. A provided list (including empty)
    keeps only matching PlanRun devices; empty means no xls rows.
    """
    names: set[str] = set()
    if not xls_path.is_file():
        return names
    try:
        import xlrd
    except ImportError:
        logger.warning("dedup_xls_parse_skip_no_xlrd path=%s", xls_path)
        return names

    try:
        from backend.services.plan_run_scan_scope import xls_row_matches_serials

        book = xlrd.open_workbook(str(xls_path))
        sheet = book.sheet_by_index(0)
        if sheet.nrows < 2 or sheet.ncols < 1:
            return names
        headers = [
            str(sheet.cell_value(0, col)).strip() for col in range(sheet.ncols)
        ]
        lower = [h.lower() for h in headers]
        path_col = next(
            (idx for idx, header in enumerate(lower) if header == "path"),
            None,
        )
        detail_col = next(
            (idx for idx, header in enumerate(lower) if header == "detail"),
            None,
        )
        if path_col is None:
            # #2256：按名依赖（表头契约）取不到 Path 列时**不再静默返回空集**——调用方把
            # 空集读作「本轮无事件」，表头漂移必须能从日志里分辨出来；带上实际读到的表头
            # 便于定位漂移形态（如 BOM 这类 `strip()` 不剥的不可见字符）。
            logger.warning(
                "dedup_xls_path_column_missing path=%s headers=%s",
                xls_path, headers[:32],
            )
            return names
        if allowed_serials is None:
            serials: list[str] | None = None
        else:
            serials = [s for s in allowed_serials if s]
            if not serials:
                return names
        for row in range(1, sheet.nrows):
            raw = sheet.cell_value(row, path_col)
            if raw is None or str(raw).strip() == "":
                continue
            path = str(raw)
            detail = ""
            if detail_col is not None:
                detail = str(sheet.cell_value(row, detail_col) or "")
            if serials is not None and not xls_row_matches_serials(path, detail, serials):
                continue
            name = event_dir_basename_from_path(path)
            if name:
                names.add(name)
    except Exception:
        logger.exception("dedup_xls_parse_failed path=%s", xls_path)
    return names


def _log_same_basename_left(plan_run_id: int, dest_name: str, skipped_paths: list[str]) -> None:
    """#386: 同 basename 但未进 jira 的行 —— WARNING 显性化，内容差异时人工复核。"""
    if skipped_paths:
        logger.warning(
            "dedup_extract_same_basename_left plan_run=%d dest=%s left_remote=%s "
            "— only the first row was archived; others stay REMOTE for manual re-extract",
            plan_run_id, dest_name, skipped_paths,
        )


def _extract_dest_is_complete(dest: Path) -> bool:
    """True only when dest exists and carries the #1070 completion marker."""
    return dest.is_dir() and (dest / _EXTRACT_COMPLETE_MARKER).is_file()


def _remove_incomplete_extract_dest(dest: Path, *, plan_run_id: int) -> None:
    if not dest.exists():
        return
    logger.warning(
        "dedup_extract_removing_incomplete_dest plan_run=%d dest=%s",
        plan_run_id, dest,
    )
    shutil.rmtree(dest, ignore_errors=True)


def _copy_event_dir_atomically(
    src: Path,
    dest: Path,
    *,
    devices_root: Path,
    jira_dir: Path,
    plan_run_id: int,
) -> None:
    """Copy into a staging dir, write completion marker, then rename onto *dest*.

    Mid-copy failures must not leave a *dest* that later passes ``exists()``
    and gets falsely ARCHIVED (#1070 / R10-F01).
    """
    from uuid import uuid4

    from backend.core.artifact_paths import copytree_under_root, path_under_root

    staging_name = f".extracting.{dest.name}.{uuid4().hex[:8]}"
    staging = path_under_root(jira_dir, staging_name)
    try:
        copytree_under_root(src, staging, root=devices_root, dest_root=jira_dir)
        (staging / _EXTRACT_COMPLETE_MARKER).write_text("ok\n", encoding="utf-8")
        if dest.exists():
            _remove_incomplete_extract_dest(dest, plan_run_id=plan_run_id)
        staging.rename(dest)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def run_extract_sync(plan_run_id: int) -> int:
    """Copy DLE REMOTE/ARCHIVED event dirs + merge xls → jira/{plan_run_id}/.

    Event discovery is **only** ``list_remote_paths_for_extract`` (#213 B1).
    Merge xls Path columns are not used to find event directories.

    Returns:
      >= 0  number of items copied
      -1    no merge artifact
      -2    NFS root not configured
      -3    no CURRENT partition (dedup-first only) -- ADR-0062 D13 第 4 条
      -4    存在候选分区（MTK / UNISOC）等待能力证据、模式尚未固化，且没有其它现行
            分区 —— 本次不提取（#4043 规划裁决第 2 项、#4533）；混合运行仍照常提取
            其余现行分区。
    """
    # CodeQL py/path-injection (#70): all callers pass an int (FastAPI path
    # param / SAQ task), but normalize defensively before any DB query or path
    # construction so a stray string can never reach jira/ as a traversal.
    from backend.core.artifact_paths import ArtifactPathError

    try:
        plan_run_id = int(plan_run_id)
    except (TypeError, ValueError) as exc:
        raise ArtifactPathError(f"invalid plan_run_id: {plan_run_id!r}") from exc

    from backend.core.storage_root import resolve_shared_storage_root
    from backend.core.database import SessionLocal

    db = SessionLocal()
    try:
        from backend.services.device_log_event import (
            adopt_unassigned_event_dirs,
            associate_unassigned_events_to_plan_run,
            list_remote_paths_for_extract,
            mark_events_archived,
        )

        # ADR-0062 D3 第 1 条 / D14 第 1 条（#4043）：下面的平台范围就是 extract 的分流点
        # （先去重分区不提取，只由 D9 交付物出口交付），所以模式必须先于它独立提交，
        # 并且本函数必须**消费**那个结论。自动 extract_task 与手动 extract 路由共用本函数。
        extract_actions = partition_mode_admission.partition_actions_at_entry(
            plan_run_id, entrypoint=partition_mode_admission.ENTRY_EXTRACT,
        )
        recorded_modes = facts.list_partition_modes(db, plan_run_id=plan_run_id)
        held_platforms = {plat for plat, act in extract_actions.items() if act.held}
        if held_platforms:
            others = [
                row["platform"] for row in partition_rows(db, plan_run_id)
                if row["platform"] not in held_platforms
                and row["mode"] == facts.PARTITION_MODE_CURRENT
            ]
            if not others:
                logger.info(
                    "dedup_extract_hold_candidate plan_run=%d held_platforms=%s",
                    plan_run_id, ",".join(sorted(held_platforms)),
                )
                return -4
            extract_platforms = others
            logger.warning(
                "dedup_extract_skip_candidate_partition plan_run=%d held_platforms=%s "
                "extract_platforms=%s",
                plan_run_id, ",".join(sorted(held_platforms)), ",".join(others),
            )
        elif not recorded_modes:
            # 没有模式记录的存量运行：不加平台过滤，行为与改动前逐字一致
            # （设备平台的推断只用于展示，不能反过来收窄历史 extract）。
            extract_platforms = None
        else:
            partitions = partition_rows(db, plan_run_id)
            current_platforms_in_run = [
                row["platform"] for row in partitions
                if row["mode"] == facts.PARTITION_MODE_CURRENT
            ]
            if not current_platforms_in_run:
                logger.info(
                    "dedup_extract_skip_no_current_partition plan_run=%d",
                    plan_run_id,
                )
                return -3
            extract_platforms = current_platforms_in_run

        associate_unassigned_events_to_plan_run(db, plan_run_id)
        # #2316（方案 C）：已归属且**已上送完**（extractable 态）的事件目录搬进本 run
        # 作用域——此后由 run 级 purge 统一回收；必须早于下面的路径列举（列举读的就是
        # remote_path）。方案 A 的回收路径保留，兜底未关联/搬移失败/历史残留。
        # G7：先去重分区的溢出副本是 I4 保护源，不得在 extract 里搬动。
        adopt_unassigned_event_dirs(db, plan_run_id, platforms=extract_platforms)

        merge_rows = [
            row for row in db.execute(
                select(PlanRunArtifact).where(
                    PlanRunArtifact.plan_run_id == plan_run_id,
                    PlanRunArtifact.artifact_type == "merge_result_xls",
                )
            ).scalars().all()
            if extract_platforms is None
            or scan_artifact_uri_platform(row.storage_uri) in extract_platforms
        ]
        if not merge_rows:
            logger.warning("dedup_extract_skip_no_merge plan_run=%d", plan_run_id)
            return -1

        nfs_root = resolve_shared_storage_root()
        if not nfs_root:
            logger.warning("dedup_extract_skip_no_nfs plan_run=%d", plan_run_id)
            return -2

        from backend.core.artifact_paths import (
            path_under_root,
            resolve_extract_event_src,
        )

        remote_path_rows: list[tuple[str, Path, Path]] = []
        missing_remote_paths = 0
        # #2186：缺口不能只留计数——"缺失 3"说不出缺的是哪 3 个，现场只能回中心存储手工比对。
        missing_items: list[str] = []
        for raw in list_remote_paths_for_extract(
            db, plan_run_id, platforms=extract_platforms,
        ):
            try:
                located = resolve_extract_event_src(
                    raw,
                    nfs_root=nfs_root,
                    plan_run_id=plan_run_id,
                )
            except ArtifactPathError:
                logger.warning(
                    "dedup_extract_skip_bad_remote plan_run=%d path=%s",
                    plan_run_id, raw,
                )
                missing_remote_paths += 1
                _remember_missing(missing_items, raw)
                continue
            if located is None:
                logger.debug(
                    "dedup_extract_skip_missing_remote plan_run=%d path=%s",
                    plan_run_id, raw,
                )
                missing_remote_paths += 1
                _remember_missing(missing_items, raw)
                continue
            src, devices_root = located
            remote_path_rows.append((raw, src, devices_root))

        jira_dir = path_under_root(Path(nfs_root) / "jira", str(plan_run_id))
        jira_dir.mkdir(parents=True, exist_ok=True)

        extracted = 0
        event_dirs_copied = 0
        existing_dirs = 0
        merge_xls_copied = 0
        merge_xls_skipped_same_name = 0
        same_basename_left_remote = 0
        archived_remote_paths: list[str] = []
        extracted_dest_names: set[str] = set()

        by_dest: dict[str, list[tuple[str, Path, Path]]] = defaultdict(list)
        for raw, src, devices_root in remote_path_rows:
            by_dest[src.name].append((raw, src, devices_root))

        for dest_name, rows in by_dest.items():
            raw_paths = [item[0] for item in rows]
            src, devices_root = rows[0][1], rows[0][2]
            # #386: 只把「真正落进 jira 的那一行」标 ARCHIVED。同 basename 的
            # 其余行保持 REMOTE —— 一旦内容确有差异（理论上才可能同名），
            # 盲目标 ARCHIVED 会让它们的目录永远进不了 jira 且无法重跑恢复。
            markable_paths = [rows[0][0]]
            if dest_name in extracted_dest_names:
                archived_remote_paths.extend(markable_paths)
                same_basename_left_remote += len(raw_paths) - len(markable_paths)
                continue
            dest = path_under_root(jira_dir, dest_name)
            if dest.exists():
                if _extract_dest_is_complete(dest):
                    existing_dirs += 1
                    extracted_dest_names.add(dest_name)
                    archived_remote_paths.extend(markable_paths)
                    same_basename_left_remote += len(raw_paths) - len(markable_paths)
                    _log_same_basename_left(plan_run_id, dest_name, raw_paths[1:])
                    continue
                # #1070: 半成品（无完成标记）不得跳过；清掉后重拷。
                _remove_incomplete_extract_dest(dest, plan_run_id=plan_run_id)
            try:
                _copy_event_dir_atomically(
                    src, dest,
                    devices_root=devices_root,
                    jira_dir=jira_dir,
                    plan_run_id=plan_run_id,
                )
                extracted += 1
                event_dirs_copied += 1
                extracted_dest_names.add(dest_name)
                archived_remote_paths.extend(markable_paths)
                same_basename_left_remote += len(raw_paths) - len(markable_paths)
                _log_same_basename_left(plan_run_id, dest_name, raw_paths[1:])
            except ArtifactPathError:
                logger.warning(
                    "dedup_extract_skip_unsafe_remote plan_run=%d paths=%s",
                    plan_run_id, raw_paths,
                )
            except Exception:
                logger.exception(
                    "dedup_extract_remote_dir_failed plan_run=%d dir=%s",
                    plan_run_id, src,
                )

        if archived_remote_paths:
            mark_events_archived(db, plan_run_id, archived_remote_paths)

        for row in merge_rows:
            merge_xls = Path(row.storage_uri)
            if not merge_xls.is_file():
                continue
            try:
                dest = _resolve_merge_xls_jira_dest(jira_dir, merge_xls)
            except ArtifactPathError:
                logger.warning(
                    "dedup_extract_skip_unsafe_merge_name plan_run=%d name=%r",
                    plan_run_id, merge_xls.name,
                )
                continue
            if dest.exists():
                # Partitioned dest already unique per platform — treat as prior copy.
                if _merge_uri_is_platform_partitioned(str(merge_xls)):
                    logger.info(
                        "dedup_extract_merge_xls_exists plan_run=%d dest=%s",
                        plan_run_id, dest,
                    )
                    continue
                alt = _alt_merge_xls_dest_on_collision(jira_dir, merge_xls)
                if alt is None:
                    merge_xls_skipped_same_name += 1
                    logger.warning(
                        "dedup_extract_merge_xls_skipped_same_name plan_run=%d "
                        "src=%s dest=%s",
                        plan_run_id, merge_xls, dest,
                    )
                    continue
                logger.warning(
                    "dedup_extract_merge_xls_renamed_same_name plan_run=%d "
                    "src=%s from=%s to=%s",
                    plan_run_id, merge_xls, dest.name, alt.name,
                )
                dest = alt
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(merge_xls), str(dest))
                extracted += 1
                merge_xls_copied += 1
            except Exception:
                logger.exception(
                    "dedup_extract_merge_xls_failed plan_run=%d path=%s",
                    plan_run_id, merge_xls,
                )

        from backend.services.plan_run_context import write_run_context_section

        write_run_context_section(db, plan_run_id, "extract", {
            # 含 missing/bad 路径：targets 是发现的总数，缺口单列。
            "targets": len(remote_path_rows) + missing_remote_paths,
            "copied": event_dirs_copied,
            "missing": missing_remote_paths,
            # #2186: 缺口清单（有界，前 _MISSING_ITEMS_MAX 条）+ 总数。
            #   两者与 "missing" 同源（同一处累加），不会互相矛盾。
            "missing_items": missing_items,
            "missing_total": missing_remote_paths,
            "existing": existing_dirs,
            "merge_xls_copied": merge_xls_copied,
            "merge_xls_skipped_same_name": merge_xls_skipped_same_name,
            "archived": len(archived_remote_paths),
            # #386: 同 basename 未进 jira、保持 REMOTE 的行数（内容差异时人工复核）。
            "same_basename_left_remote": same_basename_left_remote,
        })
        _register_extract_bundle(db, plan_run_id=plan_run_id, jira_dir=jira_dir)
        logger.info(
            "dedup_extract_done plan_run=%d extracted=%d remote_paths=%d",
            plan_run_id, extracted, len(remote_path_rows),
        )
        return extracted
    finally:
        db.close()


def _dir_size_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _register_extract_bundle(
    db: Session,
    *,
    plan_run_id: int,
    jira_dir: Path,
) -> None:
    """幂等登记 ``extract_bundle``（键 ``(plan_run_id, storage_uri)``，与 scan 同形）。"""
    storage_uri = str(jira_dir)
    size = _dir_size_bytes(jira_dir) if jira_dir.is_dir() else 0
    existing = db.execute(
        select(PlanRunArtifact).where(
            PlanRunArtifact.plan_run_id == plan_run_id,
            PlanRunArtifact.storage_uri == storage_uri,
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.artifact_type = ARTIFACT_TYPE_EXTRACT
        existing.size_bytes = size
        db.commit()
        return
    db.add(PlanRunArtifact(
        plan_run_id=plan_run_id,
        host_id=None,
        storage_uri=storage_uri,
        artifact_type=ARTIFACT_TYPE_EXTRACT,
        size_bytes=size,
    ))
    db.commit()


def _is_dedup_org_scan_xls(storage_uri: str) -> bool:
    """True when *storage_uri* is a per-host deduplicated ``*_dedup_org_*.xls`` artifact."""
    name = Path(storage_uri).name.lower()
    return name.endswith(".xls") and "_dedup_org_" in name


def _is_raw_org_scan_xls(storage_uri: str) -> bool:
    """True when *storage_uri* is an undeduplicated raw ``*_org.xls`` artifact."""
    name = Path(storage_uri).name.lower()
    return name.endswith("_org.xls") and "_dedup_org_" not in name


def _scan_artifact_partition_key(row: PlanRunArtifact) -> tuple[str, str]:
    """Group scan_result_xls artifacts by ``(host_id_or_dir_bucket, platform)``."""
    uri = row.storage_uri or ""
    host_key = (row.host_id or "").strip()
    if not host_key:
        # Legacy rows without host_id: infer leading host token before `_Result_` if present
        name = Path(uri).name
        if "_Result_" in name:
            host_key = name.split("_Result_", 1)[0]
        else:
            host_key = str(Path(uri).parent)
    platform = scan_artifact_uri_platform(uri)
    return host_key, platform


def _scan_artifact_round_key(row: PlanRunArtifact) -> str:
    """轮次隔离键；``scan_round_id IS NULL`` 存量行自成一桶（#4601-3）。"""
    return str(row.scan_round_id or "").strip()


def _xls_is_readable(path: Path) -> bool:
    """``path`` 可被 xlrd 打开且首表头可读（#4601-3 防损坏去重表屏蔽原始表）。"""
    try:
        book = xlrd.open_workbook(str(path), on_demand=True)
    except Exception:
        return False
    try:
        if book.nsheets < 1:
            return False
        sheet = book.sheet_by_index(0)
        if sheet.nrows < 1:
            return False
        sheet.row_values(0)
        return True
    except Exception:
        return False
    finally:
        book.release_resources()


def _select_upload_scan_artifacts(
    scan_rows: list[PlanRunArtifact],
) -> list[PlanRunArtifact]:
    """Prefer per-host ``*_dedup_org_*.xls`` over raw ``*_org.xls`` (#4495).

    MTK agents register both the raw event list (``*_org.xls``) and the
    deduplicated representative table (``*_org_dedup_org_*.xls``) under
    ``artifact_type='scan_result_xls'``. Unioning raw ``*_org.xls`` cancels
    out per-host deduplication and can inflate ``UPLOAD_PENDING`` by ~80x.

    For each ``(host, platform, scan_round_id)`` partition (#4601-3):
    - If one or more usable (existing, non-empty, readable) ``*_dedup_org_*.xls``
      files exist, consume only those deduplicated artifacts (plus any non-raw
      artifacts) and exclude raw ``*_org.xls`` for that partition.
    - Otherwise (e.g. UNISOC ``Scan-Result-GT``, legacy hosts that only emit
      ``*_org.xls``, or corrupt/truncated dedup tables), fall back to the
      partition's existing rows unchanged.

    ``scan_round_id`` keeps rounds isolated so a prior round's dedup table cannot
    mask a later round's raw table; legacy rows with ``scan_round_id IS NULL``
    form their own round bucket (never raise, never dropped).
    """
    grouped: dict[tuple[str, str, str], list[PlanRunArtifact]] = defaultdict(list)
    for row in scan_rows:
        if not row.storage_uri:
            continue
        host_key, platform = _scan_artifact_partition_key(row)
        grouped[(host_key, platform, _scan_artifact_round_key(row))].append(row)

    selected: list[PlanRunArtifact] = []
    skipped_raw = 0
    for rows in grouped.values():
        usable_dedup = []
        for row in rows:
            if not _is_dedup_org_scan_xls(row.storage_uri):
                continue
            path = Path(row.storage_uri)
            try:
                if not (path.is_file() and path.stat().st_size > 0):
                    continue
                if _xls_is_readable(path):
                    usable_dedup.append(row)
                else:
                    logger.warning(
                        "dedup_upload_dedup_org_unreadable path=%s", path,
                    )
            except OSError:
                continue
        if usable_dedup:
            for row in rows:
                if _is_raw_org_scan_xls(row.storage_uri):
                    skipped_raw += 1
                    continue
                selected.append(row)
        else:
            selected.extend(rows)

    if skipped_raw:
        logger.info(
            "dedup_upload_prefer_dedup_org selected=%d skipped_raw_org=%d",
            len(selected), skipped_raw,
        )
    return selected


def collect_upload_event_dir_names(
    db: Session,
    plan_run_id: int,
    *,
    target_host_ids: list[str] | tuple[str, ...] | set[str] | None = None,
) -> list[str]:
    """ADR-0028 方案 A：从 scan xls Path 列提取事件目录名（过滤模型——只上送 scan 引用的有效事件）。

    不再 union JobLogSignal 路径（#213 Track B 已废弃 basename union）。
    #4495：同 ``(host, platform)`` 已产出非空 ``*_dedup_org_*.xls`` 时，仅消费去重代表表，
    不再把未去重 ``*_org.xls`` 并入上送集；可选 ``target_host_ids`` 仅扫描指定主机产物。
    """
    from backend.services.plan_run_scan_scope import load_plan_run_device_serials

    serials = load_plan_run_device_serials(db, plan_run_id)
    names: set[str] = set()

    stmt = select(PlanRunArtifact).where(
        PlanRunArtifact.plan_run_id == plan_run_id,
        PlanRunArtifact.artifact_type == "scan_result_xls",
    )
    normalized_hosts = sorted(
        {str(h).strip() for h in (target_host_ids or ()) if str(h).strip()}
    )
    if normalized_hosts:
        stmt = stmt.where(
            or_(
                PlanRunArtifact.host_id.in_(normalized_hosts),
                PlanRunArtifact.host_id.is_(None),
                PlanRunArtifact.host_id == "",
            )
        )

    scan_rows = list(db.execute(stmt).scalars().all())
    if normalized_hosts:
        allowed = set(normalized_hosts)
        # #4601-3：host_id IS NULL（或空串）的历史行按文件名推导主机键参与定向过滤，
        # 与 _scan_artifact_partition_key 同一口径。
        scan_rows = [
            row for row in scan_rows
            if (row.host_id or "").strip() in allowed
            or (
                not (row.host_id or "").strip()
                and _scan_artifact_partition_key(row)[0] in allowed
            )
        ]
    for row in _select_upload_scan_artifacts(scan_rows):
        if not row.storage_uri:
            continue
        names |= parse_event_dir_names_from_xls(
            Path(row.storage_uri), allowed_serials=serials,
        )

    return sorted(names)


__all__ = [
    "ARTIFACT_TYPE_EXTRACT",
    "collect_upload_event_dir_names",
    "parse_event_dir_names_from_xls",
    "run_extract_sync",
]
