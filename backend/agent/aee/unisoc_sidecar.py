"""展锐无 tar.gz 节流 JE/ANR 的轻量诊断侧车采集（dropbox_detail.txt / crash_logcat.txt）。

背景：展锐系统在同目录（如 ``JE.103000004/``、``ANR.103000005/``）短时间高频复现时，
每次都会追加 ``unievent_info``，但按冷却节流不打 ``.tar.gz``；若不补抓堆栈，离线
``Scan-Result-GT`` 会因缺少堆栈落入 200 位随机兜底串导致同根因问题无法去重。

本模块仅在「JE/ANR 且本次发生未匹配到主 ``.tar.gz``」时运行，抓取体积极小（数 KB）：
1. ``/data/system/dropbox/`` 中与发生时刻匹配（±20s）且进程吻合的
   ``*crash*.txt[.gz]`` / ``*anr*.txt[.gz]`` 解压或直写为 ``dropbox_detail.txt``；
2. 对 JE 额外抓取实时 ``logcat -b crash -v threadtime -d -t 200``，按发生时刻（±30s）与
   ``pid``/``proc`` 精准切片后落盘为 ``crash_logcat.txt``，避免历史或其他应用崩溃串染。
两者均由 ``Scan-Result-GT >= 2.1.0`` 原生解析，绝不拉取 256MB 级 ``.ylog`` 文件。
"""

from __future__ import annotations

import gzip
import logging
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DROPBOX_FILE_RE = re.compile(r"^([^@/\s]+)@(\d{10,16})\.txt(\.gz)?$")
_DROPBOX_PROCESS_RE = re.compile(r"(?im)^Process:\s*([^\s,;(]+)")
_KICK_TS_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[_T ](\d{2})[:-](\d{2})[:-](\d{2})")
_LOGCAT_THREADTIME_RE = re.compile(
    r"^(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\s+(\d+)\s+(\d+)\s+[VDIWEFA]\s+"
)
_LOGCAT_PROCESS_RE = re.compile(r"Process:\s*([^\s,;(]+)")

DROPBOX_DETAIL_FILENAME = "dropbox_detail.txt"
CRASH_LOGCAT_FILENAME = "crash_logcat.txt"

_MAX_SIDECAR_BYTES = 2 * 1024 * 1024
_DROPBOX_WINDOW_SECONDS = 20.0
_MAX_DROPBOX_CANDIDATES = 4
_LOGCAT_WINDOW_SECONDS = 30.0
_LOGCAT_CRASH_TAIL_LINES = 200

ShellFn = Callable[[str, int], Optional[str]]
PullFn = Callable[[str, str, int], bool]


def _classify_throttled_kind(orig_dir: str, folded: Dict[str, Any]) -> Optional[str]:
    """识别需要补抓侧车的非致命应用异常类型：返回 ``'je'`` / ``'anr'`` 或 ``None``。"""
    tag = str(folded.get("tag") or "").strip().lower()
    event_name = str(folded.get("event_name") or "").strip().lower()
    orig_low = (orig_dir or "").strip().lower()
    if (
        orig_low.startswith("je.")
        or orig_low == "je"
        or "app_crash" in tag
        or "server_crash" in tag
        or "java crash" in event_name
    ):
        return "je"
    if (
        orig_low.startswith("anr.")
        or orig_low == "anr"
        or orig_low.startswith("anr_ws.")
        or "_anr" in tag
        or tag.endswith("anr")
    ):
        return "anr"
    return None


def _parse_occurrence_epoch(folded: Dict[str, Any]) -> Optional[float]:
    """提取发生时刻的 Unix epoch 秒（优先 UTC ``event_time``，缺失时回退本地 ``kick_datetime``）。"""
    raw_et = folded.get("event_time")
    if raw_et not in (None, ""):
        try:
            val = float(raw_et)
            if val > 1e12:
                val /= 1000.0
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    kick = str(folded.get("kick_datetime") or "").strip()
    m = _KICK_TS_RE.search(kick)
    if m:
        try:
            dt = datetime(
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5)),
                int(m.group(6)),
                tzinfo=_SHANGHAI,
            )
            return dt.timestamp()
        except ValueError:
            pass
    return None


def _parse_occurrence_local_dt(folded: Dict[str, Any]) -> Optional[datetime]:
    """提取与设备 ``logcat`` 同源的本地墙钟 ``datetime``（naive）。"""
    kick = str(folded.get("kick_datetime") or "").strip()
    m = _KICK_TS_RE.search(kick)
    if m:
        try:
            return datetime(
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5)),
                int(m.group(6)),
            )
        except ValueError:
            pass
    epoch = _parse_occurrence_epoch(folded)
    if epoch is not None:
        return datetime.fromtimestamp(epoch, tz=_SHANGHAI).replace(tzinfo=None)
    return None


def _base_package(proc: str) -> str:
    return (proc or "").strip().lower().split(":", 1)[0]


def _dropbox_matches_proc(text: str, expected_proc: str) -> bool:
    """当双方均有进程名时校验同包，防止同窗并发崩溃串染。"""
    exp_base = _base_package(expected_proc)
    if not exp_base:
        return True
    m = _DROPBOX_PROCESS_RE.search(text)
    if not m:
        return True
    actual_base = _base_package(m.group(1))
    if not actual_base:
        return True
    return actual_base == exp_base


def _rank_matching_dropbox_entries(
    listing_output: str,
    *,
    kind: str,
    anchor_epoch: Optional[float],
    expected_tag: str = "",
    window_seconds: float = _DROPBOX_WINDOW_SECONDS,
) -> List[Tuple[str, bool]]:
    """按 tag 吻合度与时间差排序返回时间窗内的 dropbox 候选列表（无锚点时 fail-closed 返回空）。"""
    if anchor_epoch is None:
        return []
    keyword = "crash" if kind == "je" else "anr"
    tag_low = (expected_tag or "").strip().lower()
    candidates: List[Tuple[int, float, str, bool]] = []
    for raw in (listing_output or "").splitlines():
        name = raw.strip()
        if not name or keyword not in name.lower():
            continue
        m = _DROPBOX_FILE_RE.match(name)
        if not m:
            continue
        entry_tag, ms_str, gz_ext = m.groups()
        try:
            file_epoch = int(ms_str) / 1000.0
        except ValueError:
            continue
        diff = abs(file_epoch - anchor_epoch)
        if diff > window_seconds:
            continue
        tag_mismatch = 0 if (tag_low and entry_tag.lower() == tag_low) else 1
        candidates.append((tag_mismatch, diff, name, bool(gz_ext)))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(name, is_gz) for _, _, name, is_gz in candidates[:_MAX_DROPBOX_CANDIDATES]]


def _select_matching_dropbox_entry(
    listing_output: str,
    *,
    kind: str,
    anchor_epoch: Optional[float],
    expected_tag: str = "",
    window_seconds: float = _DROPBOX_WINDOW_SECONDS,
) -> Optional[Tuple[str, bool]]:
    """从 ``ls -1t /data/system/dropbox/`` 输出中挑出最接近发生时刻的 crash/anr 文件。"""
    ranked = _rank_matching_dropbox_entries(
        listing_output,
        kind=kind,
        anchor_epoch=anchor_epoch,
        expected_tag=expected_tag,
        window_seconds=window_seconds,
    )
    return ranked[0] if ranked else None


def _logcat_line_delta_seconds(
    month: int, day: int, hour: int, minute: int, second: int, anchor: datetime,
) -> Optional[float]:
    best: Optional[float] = None
    for year in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            cand = datetime(year, month, day, hour, minute, second)
        except ValueError:
            continue
        diff = abs((cand - anchor).total_seconds())
        if best is None or diff < best:
            best = diff
    return best


def _filter_crash_logcat_lines(
    crash_output: str,
    *,
    folded: Dict[str, Any],
    window_seconds: float = _LOGCAT_WINDOW_SECONDS,
) -> str:
    """将 ``logcat -b crash -v threadtime`` 切片到当前发生的时间窗与 ``pid``/``proc``。"""
    anchor = _parse_occurrence_local_dt(folded)
    if anchor is None or not (crash_output or "").strip():
        return ""

    expected_pid = str(folded.get("pid") or "").strip()
    expected_proc = str(folded.get("proc") or "").strip()
    expected_base = _base_package(expected_proc)

    matched: List[Tuple[str, str]] = []  # (pid, raw_line)
    for raw in crash_output.splitlines():
        m = _LOGCAT_THREADTIME_RE.match(raw)
        if not m:
            continue
        month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 6))
        delta = _logcat_line_delta_seconds(month, day, hour, minute, second, anchor)
        if delta is None or delta > window_seconds:
            continue
        matched.append((m.group(6), raw))

    if not matched:
        return ""

    if expected_pid.isdigit():
        pid_lines = [line for pid, line in matched if pid == expected_pid]
        if pid_lines:
            return "\n".join(pid_lines) + "\n"

    if expected_base:
        by_pid: Dict[str, List[str]] = {}
        pid_order: List[str] = []
        for pid, line in matched:
            if pid not in by_pid:
                by_pid[pid] = []
                pid_order.append(pid)
            by_pid[pid].append(line)

        proc_matched_lines: List[str] = []
        saw_other_proc = False
        for pid in pid_order:
            block = by_pid[pid]
            joined = "\n".join(block)
            if expected_base in joined.lower():
                proc_matched_lines.extend(block)
                continue
            other = _LOGCAT_PROCESS_RE.search(joined)
            if other and _base_package(other.group(1)) != expected_base:
                saw_other_proc = True
        if proc_matched_lines:
            return "\n".join(proc_matched_lines) + "\n"
        if saw_other_proc:
            return ""

    return "\n".join(line for _, line in matched) + "\n"


def _format_crash_logcat_sidecar(sliced: str, *, expected_proc: str) -> str:
    """在 crash_logcat 顶部补齐标准 ``Process: <proc>`` 头行，避免 ``Process: pkg, PID: N`` 污染 Package 去重键。"""
    proc = (expected_proc or "").strip()
    if not proc:
        m = _LOGCAT_PROCESS_RE.search(sliced)
        if m:
            proc = m.group(1).strip()
    if not proc:
        return sliced
    return f"Process: {proc}\n{sliced}"


def capture_throttled_sidecars(
    *,
    occ_dir: Path,
    orig_dir: str,
    folded: Dict[str, Any],
    shell_fn: ShellFn,
    pull_fn: PullFn,
) -> Dict[str, bool]:
    """为无主 tar.gz 的节流 JE/ANR 发生补抓 ``dropbox_detail.txt`` 与 ``crash_logcat.txt``。

    纯尽力语义：任一 ADB 命令失败均吞错记 debug 日志，绝不阻断正常事件落盘与上报。
    """
    outcome = {"dropbox": False, "crash_logcat": False}
    kind = _classify_throttled_kind(orig_dir, folded)
    if kind is None:
        return outcome

    expected_proc = str(folded.get("proc") or "").strip()
    expected_tag = str(folded.get("tag") or "").strip()

    # 1) Dropbox 轻量文本（通常 2KB–150KB）
    dropbox_out = shell_fn(
        "ls -1t /data/system/dropbox/ 2>/dev/null | head -n 60",
        10,
    )
    if dropbox_out:
        anchor_epoch = _parse_occurrence_epoch(folded)
        ranked = _rank_matching_dropbox_entries(
            dropbox_out,
            kind=kind,
            anchor_epoch=anchor_epoch,
            expected_tag=expected_tag,
        )
        for fname, is_gz in ranked:
            stage = Path(tempfile.mkdtemp(prefix=".dbx_", dir=str(occ_dir.parent)))
            try:
                remote_path = f"/data/system/dropbox/{fname}"
                if not pull_fn(remote_path, str(stage), 15):
                    continue
                pulled = stage / fname
                if not pulled.is_file():
                    files = [p for p in stage.iterdir() if p.is_file()]
                    pulled = files[0] if files else pulled
                if not (pulled.is_file() and 0 < pulled.stat().st_size <= _MAX_SIDECAR_BYTES):
                    continue
                if is_gz:
                    with gzip.open(pulled, "rb") as gz_in:
                        data = gz_in.read(_MAX_SIDECAR_BYTES)
                else:
                    data = pulled.read_bytes()[:_MAX_SIDECAR_BYTES]
                if not data.strip():
                    continue
                preview = data[:8192].decode("utf-8", errors="ignore")
                if not _dropbox_matches_proc(preview, expected_proc):
                    continue
                (occ_dir / DROPBOX_DETAIL_FILENAME).write_bytes(data)
                outcome["dropbox"] = True
                break
            except Exception:
                logger.debug("unisoc_sidecar_dropbox_pull_failed file=%s", fname, exc_info=True)
            finally:
                shutil.rmtree(stage, ignore_errors=True)

    # 2) JE 实时 crash logcat 切片（毫秒级、数 KB；按时间窗 + pid/proc 隔离，防止串染）
    if kind == "je":
        crash_out = shell_fn(
            f"logcat -b crash -v threadtime -d -t {_LOGCAT_CRASH_TAIL_LINES} 2>/dev/null",
            10,
        )
        sliced = _filter_crash_logcat_lines(crash_out or "", folded=folded)
        if sliced:
            payload = _format_crash_logcat_sidecar(sliced, expected_proc=expected_proc)
            encoded = payload.encode("utf-8", errors="replace")[:_MAX_SIDECAR_BYTES]
            try:
                (occ_dir / CRASH_LOGCAT_FILENAME).write_bytes(encoded)
                outcome["crash_logcat"] = True
            except OSError:
                logger.debug("unisoc_sidecar_crash_logcat_write_failed", exc_info=True)

    return outcome
