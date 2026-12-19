"""Incremental AEE db_history pull — aligned with process_device_logs (without decrypt)."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ..contracts.aee_metadata import (
    infer_aee_subtype_from_paths,
    normalize_package_name,
    parse_exp_main_summary,
)
from ..contracts.aee_state_migration import WATCHER_AEE_STATE_PREFIX

from .bugreport import (
    export_bugreport_for_timestamp,
    resolve_bugreport_max_event_age_seconds,
)
from .db_history import (
    load_processed_lines,
    parse_effective_db_history_line,
    save_processed_lines,
    state_key,
)
from .folder_name import get_aee_log_folder_name, make_getprop_from_shell
from .mobilelog import export_correlated_mobilelogs, make_adb_pull_fn, make_adb_shell_fn
from .extraction_slot import host_bugreport_slot, host_extraction_slot
from .paths import (
    get_aee_local_root,
    get_or_create_run_date_stamp,
    resolve_bugreport_subdir,
    resolve_device_output_dir,
    resolve_mobilelog_subdir,
)
from .timestamp import (
    as_device_local_naive,
    format_timestamp_for_filename,
    parse_timestamp,
)

logger = logging.getLogger(__name__)

DEFAULT_AEE_PATHS = ["/data/aee_exp", "/data/vendor/aee_exp"]
PullFn = Callable[[str, str, int], bool]
ShellFn = Callable[[str, int], Optional[str]]


@dataclass
class ProcessConfig:
    aee_paths: List[str] = field(default_factory=lambda: list(DEFAULT_AEE_PATHS))
    remote_mobilelog_path: str = "/data/debuglogger/mobilelog/"
    filter_db_logs: bool = False
    whitelist: Optional[Set[str]] = None
    export_mobilelog: bool = True
    export_bugreport: bool = True
    bugreport_cooldown_seconds: int = 300
    bugreport_cooldown_event_types: Optional[set[str]] = None
    bugreport_max_event_age_seconds: Optional[int] = field(
        default_factory=resolve_bugreport_max_event_age_seconds,
    )
    bugreport_timeout_seconds: int = 600
    state_key_prefix: str = WATCHER_AEE_STATE_PREFIX
    pull_timeout_seconds: int = 300
    pull_retry_limit: int = 10
    max_entries_per_run: Optional[int] = None


@dataclass
class ProcessResult:
    scanned: int = 0
    pulled: int = 0
    skipped_known: int = 0
    new_timestamps: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    pending_remaining: int = 0


def process_device_logs(
    *,
    serial: str,
    job_id: int,
    state_store: Any,
    adb_path: str = "adb",
    config: Optional[ProcessConfig] = None,
    local_root: Optional[Path] = None,
    run_date_stamp: Optional[str] = None,
    on_new_entry: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_pull_failed: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_entry_intent: Optional[Callable[[Dict[str, Any]], None]] = None,
    shell_fn: Optional[ShellFn] = None,
    pull_fn: Optional[PullFn] = None,
    stop_event: Optional[threading.Event] = None,
) -> ProcessResult:
    """Diff db_history, pull new AEE dirs, correlate mobilelog + bugreport.

    on_entry_intent (#1719): optional callback invoked once per successfully
    finalized entry, **before** processed/pending 落盘。调用方据此先落一条
    emit 意图占位（payload 同 on_new_entry，另带 ``state_key_prefix``），
    让崩溃后能判断"该行本应 emit"并幂等重放。缺省 None（patrol 路径）→
    行为不变。

    on_new_entry (M0/PR #2): optional callback invoked once per successfully pulled
    new entry. Payload dict shape::
        {
            "line":          str  # original db_history line
            "parsed":        Dict[str, str]  # db_path / pkg_name / timestamp / event_type / raw_event_type / event_subtype
            "aee_type":      str  # "aee_exp" | "vendor_aee_exp"
            "output_subdir": Path  # NFS dir where AEE files were pulled to
        }
    Patrol path passes None → behavior unchanged. Reconciler path uses it to emit
    log_signal with extra={event_type, package_name, aee_ts, nfs_path, pull_source}.

    on_pull_failed (#1044): optional callback invoked **once per pending line** when
    adb pull / strict verify first fails (or retry budget is exhausted). Non-exhausted
    failures keep the line in pending for retry; exhausted (#829) marks processed.
    Payload::
        {
            "line":        str
            "parsed":      Dict[str, Any]
            "aee_type":    str
            "error":       str  # last_error / reason
            "retry_count": int
            "exhausted":   bool  # True when removed for pull_retry_limit
        }
    """
    cfg = config or ProcessConfig()
    result = ProcessResult()
    shell_fn = shell_fn or make_adb_shell_fn(serial, adb_path)
    pull_fn = pull_fn or make_adb_pull_fn(serial, adb_path)
    remaining_budget = (
        int(cfg.max_entries_per_run)
        if cfg.max_entries_per_run is not None and int(cfg.max_entries_per_run) > 0
        else None
    )

    # 权威 stamp（控制面 started_at 派生）也要持久化，避免后续 LogPuller /
    # 其他 job 路径读到 Agent 本地回退值导致 MMDD 漂移。
    stamp = get_or_create_run_date_stamp(
        state_store, job_id, run_date_stamp=run_date_stamp,
    )
    folder_name = get_aee_log_folder_name(
        getprop=make_getprop_from_shell(lambda cmd, timeout: shell_fn(cmd, timeout) or ""),
        run_date_stamp=stamp,
    )
    if not folder_name:
        result.errors.append("failed_to_resolve_aee_folder_name")
        return result

    root = local_root or get_aee_local_root()
    base_output_dir = resolve_device_output_dir(
        local_root=root,
        folder_name=folder_name,
        serial=serial,
    )
    # #78 子任务 3:不可写的 local_root 显式返回 errors 项,而非抛 PermissionError。
    # 避免 #72 现场(11M 行 PermissionError 日志 + tick 死循环)再次发生。
    # 上层 reconciler._run() 的 try/except + 连续错误上限会感知本 errors
    # 并自我关闭(不再每 tick 抛异常累计万条 ERROR)。
    try:
        base_output_dir.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as exc:
        result.errors.append(
            f"local_root_not_writable:{root}:{type(exc).__name__}:{exc}"
        )
        logger.warning(
            "process_device_logs_local_root_not_writable serial=%s job=%d root=%s err=%s",
            serial, job_id, root, exc,
        )
        return result

    whitelist = cfg.whitelist or set()
    pending_key_prefix = f"{cfg.state_key_prefix}:{serial}"
    stop_requested = False

    for remote_aee_path in cfg.aee_paths:
        if stop_event is not None and stop_event.is_set():
            stop_requested = True
            logger.info("process_device_logs_stop_requested_before_scan serial=%s job=%d", serial, job_id)
            break

        remote_aee_path = remote_aee_path.rstrip("/")
        aee_type = "vendor_aee_exp" if "vendor" in remote_aee_path else "aee_exp"
        output_subdir = base_output_dir / aee_type
        output_subdir.mkdir(parents=True, exist_ok=True)

        processed_key = state_key(serial, aee_type, prefix=cfg.state_key_prefix)
        processed_lines = load_processed_lines(state_store, processed_key)

        history_content = shell_fn(f"cat {remote_aee_path}/db_history", 30)
        if history_content is None:
            result.errors.append(f"db_history_unreadable:{remote_aee_path}")
            continue

        current_lines = [ln for ln in history_content.strip().splitlines() if ln.strip()]
        result.scanned += len(current_lines)

        pending_key = f"{pending_key_prefix}:{aee_type}:pending_pull"
        pending_tasks = _load_pending_tasks(state_store, pending_key)

        passed_filter_lines: List[str] = []
        for line in current_lines:
            parsed = parse_effective_db_history_line(line, aee_type)
            if not parsed:
                continue
            is_whitelisted = (
                aee_type != "aee_exp"
                or not cfg.filter_db_logs
                or parsed["pkg_name"] in whitelist
            )
            if not is_whitelisted:
                continue
            passed_filter_lines.append(line)
            if line not in processed_lines and line not in pending_tasks:
                pending_tasks[line] = {
                    "db_path": parsed["db_path"],
                    "pkg_name": parsed["pkg_name"],
                    "timestamp": parsed["timestamp"],
                    "event_type": parsed.get("event_type", ""),
                    "raw_event_type": parsed.get("raw_event_type", ""),
                    "event_subtype": parsed.get("event_subtype", ""),
                    "retry_count": 0,
                }

        _write_text(output_subdir / "db_save_org.txt", history_content)
        _write_text(output_subdir / "db_save.txt", "\n".join(passed_filter_lines))

        def _finalize_processed_entry(
            *,
            line: str,
            parsed: Dict[str, Any],
            local_target_dir: Path,
            aee_type=aee_type,
            processed_lines=processed_lines,
            processed_key=processed_key,
            pending_tasks=pending_tasks,
            pending_key=pending_key,
        ) -> bool:
            # #1719: 先落 emit 意图占位（仍在 processed 之前）——占位语义 =
            # 「已在本地 finalize，emit 必须发生」；崩溃后 sweep 据此重放，
            # 堵住 #803 折衷版（先 processed 再回调）的 emit 丢失窗口。
            # #2044: 占位写失败 ⇒ 该条目**不算 finalize**。推进 processed 会让该行
            # 此后不再被重拉，而 sweep 只遍历既有意图簿，两者叠加即静默永久丢失
            # ——正是 #1719 要堵的窗口。改判为「保留 pending + retry_count」，下一拍
            # 走「本地目录已存在 → verify → finalize」廉价重试；达 pull_retry_limit
            # 后由既有 on_pull_failed(exhausted) 通道带真因显式告警，不再静默。
            if on_entry_intent is not None:
                try:
                    on_entry_intent({
                        "line":             line,
                        "parsed":           dict(parsed),
                        "aee_type":         aee_type,
                        "output_subdir":    local_target_dir,
                        "state_key_prefix": cfg.state_key_prefix,
                    })
                except Exception as exc:
                    logger.exception(
                        "aee_on_entry_intent_callback_failed serial=%s db=%s",
                        serial, parsed.get("db_path"),
                    )
                    task = dict(parsed)
                    task["retry_count"] = int(task.get("retry_count", 0)) + 1
                    task["last_error"] = (
                        f"emit_intent_placeholder_failed: {type(exc).__name__}"
                    )
                    pending_tasks[line] = task
                    _save_pending_tasks(state_store, pending_key, pending_tasks)
                    result.errors.append(
                        f"emit_intent_placeholder_failed:{parsed.get('db_path')}"
                    )
                    return False

            pending_tasks.pop(line, None)
            result.pulled += 1
            result.new_timestamps.append(parsed["timestamp"])

            # #803: 先落 processed/pending，再 on_new_entry（emit + DLE）。
            # 回调成功、状态未落盘就崩溃会跨重启重拉重 emit；先落盘把窗口换成
            # 「已 processed 但 emit 未发生」的丢失风险（由 #1719 意图簿兜底）。
            processed_lines.add(line)
            save_processed_lines(state_store, processed_key, processed_lines)
            _save_pending_tasks(state_store, pending_key, pending_tasks)

            if on_new_entry is not None:
                try:
                    on_new_entry({
                        "line":             line,
                        "parsed":           dict(parsed),
                        "aee_type":         aee_type,
                        "output_subdir":    local_target_dir,
                        "state_key_prefix": cfg.state_key_prefix,
                    })
                except Exception:
                    logger.exception(
                        "aee_on_new_entry_callback_failed serial=%s db=%s",
                        serial, parsed.get("db_path"),
                    )

            return True

        for line, task in _iter_pending_tasks_newest_first(pending_tasks):
            if stop_event is not None and stop_event.is_set():
                stop_requested = True
                logger.info(
                    "process_device_logs_stop_requested_mid_tick serial=%s job=%d aee_type=%s",
                    serial, job_id, aee_type,
                )
                break

            if line in processed_lines:
                pending_tasks.pop(line, None)
                continue

            parsed = task
            if not parsed.get("db_path") or not parsed.get("timestamp"):
                pending_tasks.pop(line, None)
                continue

            if int(task.get("retry_count", 0)) >= cfg.pull_retry_limit:
                _notify_pull_failed(
                    on_pull_failed,
                    line=line,
                    parsed=parsed,
                    aee_type=aee_type,
                    task=task,
                    error=str(task.get("last_error") or "pull_retry_exceeded"),
                    exhausted=True,
                )
                pending_tasks.pop(line, None)
                # #829: 达到上限后记入 processed，避免下一轮 db_history tick 把同一行
                # 以 retry_count=0 复活并再次吃满 pull_retry_limit 重试墙。
                processed_lines.add(line)
                save_processed_lines(state_store, processed_key, processed_lines)
                result.errors.append(f"pull_retry_exceeded:{parsed['db_path']}")
                continue

            if remaining_budget is not None:
                if remaining_budget <= 0:
                    break
                remaining_budget -= 1

            dirname = (
                f"{format_timestamp_for_filename(parsed['timestamp'])}_"
                f"{os.path.basename(parsed['db_path'])}"
            )
            local_target_dir = output_subdir / dirname

            finalized_for_side_exports = False
            skip_pull = False
            # #740 / #4521: host_extraction_slot 只包 .dbg pull + verify + finalize，
            # 释放后再跑 side exports（先走独立 host_bugreport_slot 抓 bugreport，
            # 再按需重进 host_extraction_slot 拉 300-450 MiB mobilelog），避免
            # 60-120s 手机端 dumpstate 等待阻塞同主机其余设备的 .dbg 拉取。
            with host_extraction_slot(purpose=f"aee:{serial}"):
                if local_target_dir.exists():
                    verify_ok, verify_msg, _ = _verify_pulled_aee_log_strict(
                        local_target_dir,
                        remote_path=parsed["db_path"],
                        shell_fn=shell_fn,
                    )
                    if verify_ok:
                        parsed = _enrich_parsed_with_local_aee_metadata(
                            parsed, local_target_dir,
                        )
                        finalized_for_side_exports = _finalize_processed_entry(
                            line=line,
                            parsed=parsed,
                            local_target_dir=local_target_dir,
                        )
                        skip_pull = True
                    else:
                        logger.info(
                            "aee_pull_existing_dir_invalid serial=%s db=%s reason=%s",
                            serial, parsed["db_path"], verify_msg,
                        )
                        _cleanup_dir(local_target_dir)

                if not skip_pull:
                    if not pull_fn(
                        parsed["db_path"], str(local_target_dir), cfg.pull_timeout_seconds,
                    ):
                        task["retry_count"] = int(task.get("retry_count", 0)) + 1
                        task["last_error"] = "adb_pull_failed"
                        _cleanup_dir(local_target_dir)
                        result.errors.append(f"pull_failed:{parsed['db_path']}")
                        _notify_pull_failed(
                            on_pull_failed,
                            line=line,
                            parsed=parsed,
                            aee_type=aee_type,
                            task=task,
                            error="adb_pull_failed",
                        )
                        continue

                    verify_ok, verify_msg, _ = _verify_pulled_aee_log_strict(
                        local_target_dir,
                        remote_path=parsed["db_path"],
                        shell_fn=shell_fn,
                    )
                    if not verify_ok:
                        task["retry_count"] = int(task.get("retry_count", 0)) + 1
                        task["last_error"] = f"verify_failed: {verify_msg}"
                        _cleanup_dir(local_target_dir)
                        result.errors.append(
                            f"pull_verify_failed:{parsed['db_path']}:{verify_msg}"
                        )
                        _notify_pull_failed(
                            on_pull_failed,
                            line=line,
                            parsed=parsed,
                            aee_type=aee_type,
                            task=task,
                            error=f"verify_failed: {verify_msg}",
                        )
                        continue

                    parsed = _enrich_parsed_with_local_aee_metadata(parsed, local_target_dir)
                    finalized_for_side_exports = _finalize_processed_entry(
                        line=line,
                        parsed=parsed,
                        local_target_dir=local_target_dir,
                    )

            if (
                finalized_for_side_exports
                and not stop_requested
                and (stop_event is None or not stop_event.is_set())
            ):
                _run_side_exports_if_needed(
                    local_target_dir=local_target_dir,
                    parsed=parsed,
                    cfg=cfg,
                    serial=serial,
                    adb_path=adb_path,
                    shell_fn=shell_fn,
                    pull_fn=pull_fn,
                    stop_event=stop_event,
                )

        _save_pending_tasks(state_store, pending_key, pending_tasks)
        result.pending_remaining += len(pending_tasks)
        if stop_requested:
            break

    return result


def _notify_pull_failed(
    on_pull_failed: Optional[Callable[[Dict[str, Any]], None]],
    *,
    line: str,
    parsed: Dict[str, Any],
    aee_type: str,
    task: Dict[str, Any],
    error: str,
    exhausted: bool = False,
) -> None:
    """#1044: persist detection fact once per pending line (not on every retry)."""
    if on_pull_failed is None:
        return
    if task.get("failure_reported") and not exhausted:
        return
    try:
        on_pull_failed({
            "line": line,
            "parsed": dict(parsed),
            "aee_type": aee_type,
            "error": error,
            "retry_count": int(task.get("retry_count", 0)),
            "exhausted": bool(exhausted),
        })
    except Exception:
        logger.exception(
            "aee_on_pull_failed_callback_failed db=%s error=%s",
            parsed.get("db_path"), error,
        )
    task["failure_reported"] = True


def _subdir_has_nonempty_files(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        return any(p.is_file() and p.stat().st_size > 0 for p in path.iterdir())
    except OSError:
        return False


def _bugreport_already_exported(local_target_dir: Path, timestamp_str: str) -> bool:
    br_dir = local_target_dir / resolve_bugreport_subdir()
    if not br_dir.is_dir():
        return False
    formatted_ts = format_timestamp_for_filename(timestamp_str)
    final_path = br_dir / f"{formatted_ts}_bugreport.zip"
    if final_path.is_file() and final_path.stat().st_size > 0:
        return True
    try:
        for candidate in br_dir.iterdir():
            if not candidate.is_file():
                continue
            name = candidate.name
            if ".partial" in name:
                continue
            if name.endswith("_bugreport.zip") and candidate.stat().st_size > 0:
                return True
    except OSError:
        return False
    return False


def _event_side_exports_satisfied(
    local_target_dir: Path,
    *,
    timestamp_str: str,
    want_mobilelog: bool,
    want_bugreport: bool,
) -> bool:
    if want_mobilelog:
        ml_dir = local_target_dir / resolve_mobilelog_subdir()
        if not _subdir_has_nonempty_files(ml_dir):
            return False
    if want_bugreport and not _bugreport_already_exported(local_target_dir, timestamp_str):
        return False
    return True


def _run_side_exports_if_needed(
    *,
    local_target_dir: Path,
    parsed: Dict[str, Any],
    cfg: ProcessConfig,
    serial: str,
    adb_path: str,
    shell_fn: ShellFn,
    pull_fn: PullFn,
    stop_event: Optional[threading.Event],
) -> None:
    timestamp_str = str(parsed.get("timestamp") or "")
    if _event_side_exports_satisfied(
        local_target_dir,
        timestamp_str=timestamp_str,
        want_mobilelog=cfg.export_mobilelog,
        want_bugreport=cfg.export_bugreport,
    ):
        return

    # #4521: 先抓 bugreport 再拉 300-450 MiB mobilelog，缩短崩溃到 dumpstate 延迟；
    # 手机端 dumpstate 等待走独立 host_bugreport_slot，避免长时间占住 HDD pull 槽。
    if cfg.export_bugreport and not _bugreport_already_exported(
        local_target_dir, timestamp_str,
    ):
        with host_bugreport_slot(purpose=f"bugreport:{serial}"):
            export_bugreport_for_timestamp(
                serial=serial,
                timestamp_str=timestamp_str,
                output_dir=local_target_dir,
                adb_path=adb_path,
                event_type=parsed.get("event_type"),
                event_subtype=parsed.get("event_subtype"),
                pkg_name=parsed.get("pkg_name"),
                cooldown_seconds=cfg.bugreport_cooldown_seconds,
                cooldown_event_types=cfg.bugreport_cooldown_event_types,
                max_event_age_seconds=cfg.bugreport_max_event_age_seconds,
                timeout_seconds=cfg.bugreport_timeout_seconds,
                stop_event=stop_event,
            )

    if stop_event is not None and stop_event.is_set():
        return

    if cfg.export_mobilelog and not _subdir_has_nonempty_files(
        local_target_dir / resolve_mobilelog_subdir(),
    ):
        with host_extraction_slot(purpose=f"mobilelog:{serial}"):
            export_correlated_mobilelogs(
                aee_ts_str=timestamp_str,
                output_dir=local_target_dir,
                remote_mobilelog_path=cfg.remote_mobilelog_path,
                shell_fn=shell_fn,
                pull_fn=pull_fn,
            )


def _dir_has_content(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _iter_pending_tasks_newest_first(
    pending_tasks: Dict[str, Dict[str, Any]],
) -> List[Tuple[str, Dict[str, Any]]]:
    # Prefer newer AEE rows so fresh runtime crashes are not starved by old backlog.
    #
    # #88:parse_timestamp 对带时区的行返回 aware、对无时区/不认识的时区返回
    # naive。同一个 db_history 里两种混在一起时,直接拿返回值排序会抛
    # TypeError: can't compare offset-naive and offset-aware datetimes,
    # 冒出 process_device_logs 中断整轮 → runtime AEE 不 emit;叠加
    # reconciler 的连续 tick 错误上限,连续若干轮后还会让 reconciler 自关闭。
    #
    # 这里统一降到设备墙钟 naive:排序只需要「设备自己认为的先后」,而
    # db_history 同属一台设备,墙钟可比且与原行为一致。
    def _sort_key(item: Tuple[str, Dict[str, Any]]):
        parsed = as_device_local_naive(
            parse_timestamp(str(item[1].get("timestamp") or ""))
        )
        return (parsed is not None, parsed or datetime.min)

    return sorted(pending_tasks.items(), key=_sort_key, reverse=True)


def _cleanup_dir(path: Path) -> None:
    if not path.exists():
        return
    try:
        import shutil
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def _enrich_parsed_with_local_aee_metadata(
    parsed: Dict[str, Any],
    local_target_dir: Path,
) -> Dict[str, Any]:
    enriched = dict(parsed)
    exp_main_summary = parse_exp_main_summary(local_target_dir)

    subtype = str(enriched.get("event_subtype") or "").strip()
    if not subtype or subtype == "其他":
        inferred_subtype = (
            exp_main_summary.get("event_subtype")
            or infer_aee_subtype_from_paths(
                str(enriched.get("db_path") or ""),
                str(local_target_dir),
            )
        )
        if inferred_subtype:
            enriched["event_subtype"] = inferred_subtype
            enriched["event_type"] = "ANR" if inferred_subtype == "ANR" else "CRASH"

    package_name = normalize_package_name(str(enriched.get("pkg_name") or ""))
    if not package_name:
        package_name = normalize_package_name(exp_main_summary.get("package_name", ""))
    if not package_name:
        package_name = normalize_package_name(exp_main_summary.get("current_process", ""))
    if package_name:
        enriched["pkg_name"] = package_name

    return enriched


def _verify_pulled_aee_log_strict(
    local_dir: Path,
    *,
    remote_path: Optional[str] = None,
    shell_fn: Optional[ShellFn] = None,
) -> Tuple[bool, str, bool]:
    """Strict AEE pull verification — 对齐 monolith _verify_pulled_aee_log_strict。

    返回 (success, message, remote_verified):
      - 本地目录存在 + 非空 + 至少含一个 .dbg 关键文件 + 总大小 > 0
      - 远端可达时,做文件数 / 总大小 90% 比对(monolith 等价规则)
    """
    try:
        if not local_dir.is_dir():
            return False, "本地目录不存在", False
        try:
            entries = list(local_dir.iterdir())
        except OSError as exc:
            return False, f"读取本地目录失败: {exc}", False
        if not entries:
            return False, "目录为空", False

        dbg_files: List[Path] = []
        total_size = 0
        file_count = 0
        for root_dir, _, files in os.walk(local_dir):
            for filename in files:
                fp = Path(root_dir) / filename
                try:
                    size = fp.stat().st_size
                except OSError:
                    size = 0
                total_size += size
                file_count += 1
                if filename.endswith(".dbg"):
                    dbg_files.append(fp)

        if file_count == 0:
            return False, "目录中没有文件", False
        if not dbg_files:
            return False, "缺少 dbg 关键文件", False
        if total_size == 0:
            return False, "所有文件大小为 0", False

        if remote_path and shell_fn:
            remote_count, remote_size = _get_remote_aee_stats(shell_fn, remote_path)
            if remote_count is None:
                size_kb = total_size / 1024.0
                return True, f"本地数据存在但未能与设备端比对 (文件数:{file_count}, 大小:{size_kb:.1f}KB)", False
            if remote_count == 0:
                size_kb = total_size / 1024.0
                return True, f"设备端已清理,本地视为最终 (文件数:{file_count}, 大小:{size_kb:.1f}KB)", True
            if file_count < remote_count:
                return False, f"文件数量不完整 (本地:{file_count}, 远程:{remote_count})", True
            if remote_size is not None and remote_size > 0 and total_size < remote_size * 0.9:
                return False, f"文件总大小不匹配 (本地:{total_size}, 远程:{remote_size})", True
            size_kb = total_size / 1024.0
            return True, f"验证通过 (文件数:{file_count}/{remote_count}, 大小:{size_kb:.1f}KB, dbg:{len(dbg_files)})", True

        size_kb = total_size / 1024.0
        return True, f"本地校验通过 (文件数:{file_count}, 大小:{size_kb:.1f}KB, dbg:{len(dbg_files)})", False
    except Exception as exc:
        return False, f"验证过程异常: {exc}", False


def _get_remote_aee_stats(
    shell_fn: ShellFn, remote_path: str
) -> Tuple[Optional[int], Optional[int]]:
    """Return (file_count, total_size_bytes) via shell find+stat; 失败返回 (None, None)。"""
    awk_expr = "{c++;s+=$1}END{print c,s}"
    cmd = (
        "find " + remote_path + " -type f -exec stat -c '%s' {} \\; 2>/dev/null"
        " | awk '" + awk_expr + "'"
    )
    try:
        out = shell_fn(cmd, 15)
    except Exception:
        return None, None
    if not out:
        return None, None
    parts = out.strip().split()
    if not parts:
        return None, None
    count = int(parts[0]) if parts[0].isdigit() else None
    size = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else None
    return count, size


def _write_text(path: Path, content: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        logger.warning("write_text_failed path=%s err=%s", path, exc)


def _load_pending_tasks(state_store: Any, key: str) -> Dict[str, Dict[str, Any]]:
    import json
    raw = state_store.get_state(key, "{}")
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items()}
    except json.JSONDecodeError:
        pass
    return {}


def _save_pending_tasks(state_store: Any, key: str, tasks: Dict[str, Dict[str, Any]]) -> None:
    import json
    state_store.set_state(key, json.dumps(tasks))
