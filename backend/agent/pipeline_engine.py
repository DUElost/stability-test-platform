"""Pipeline execution engine for the agent.



Parses lifecycle-format pipeline definitions and executes script steps:

init -> patrol loop -> teardown.

"""


from .device_discovery import discover_devices
from .device_platform import detect_device_platform
from .device_return import run_init_checks
from .patrol_recovery import PatrolStop
from .segment_evidence_runtime import SegmentEvidenceRuntime
from .contracts.vbus_flash import (
    FLASH_PREFLIGHT_ACTION,
    deferred_flash_init_prefix_len,
    flash_lane_permit_hold_span,
    is_deferred_flash_step,
    is_flash_lane_init,
)
from .critical_section import (
    ENV_CRITICAL_SECTION_REQUIRED,
    ENV_CRITICAL_SECTION_SOCK,
    CriticalSectionGate,
    FinishingGuardHttpClient,
    build_atomic_group_frozen,
    skipped_fails_atomic_delivery,
    step_identity,
)

# #4206 U10 / C15.1：引擎经 env 向脚本 enter 帧传递 plan step_key（精确匹配冻结成员）。
ENV_CRITICAL_SECTION_STEP_KEY = "STP_CRITICAL_SECTION_STEP_KEY"
from .contracts.capabilities import ATOMIC_COMMIT, AGENT_CAPABILITIES
from .identity import read_boot_id
from .powercycle_guard import finish_guard
from .contracts.device_return import (
    disarm_execution_budget, probe_result_policy, PLATFORM_INTERRUPTED_EXIT_CODES,
    DISARM_QUEUE_SECONDS, DISARM_JOB_MAX_SECONDS, PROBE_READBACK_VALUES,
)
import codecs
from contextlib import ExitStack

import hashlib

import json

import logging

import math

import os

import select

import signal

import subprocess

import sys

import threading

import time

from pathlib import Path

import requests

from dataclasses import dataclass, field

from datetime import datetime, timedelta, timezone

from typing import Any, Callable, Dict, List, Optional, Tuple

from .script_packages import PackageUnavailable, inject_required_tools, resolve_script_path
from .tool_requirements import _load_capabilities_doc

from .contracts.device_return import (
    DISARM_RESULT_CONFIRMED,
    DISARM_RESULT_EXECUTED_UNVERIFIED,
    DISARM_RESULT_FAILED,
    DISARM_RESULT_NOT_EXECUTED,
    DISARM_RESULT_READBACK_FAILED,
    EXECUTING_DISARM,
    LEASE_LOST_REASON,
    ONBOARDED,
    REASON_UNKNOWN_LEGACY_VERSION,
    STEP_ROLE_COLLECT,
    default_not_executed_for_families,
    family_for_disarm_script,
    is_disarm_script,
    make_disarm_result,
    map_step_outcome_to_disarm_result,
    note_footprint_started,
    script_name_from_step,
    select_disarm_steps,
    step_teardown_role,
    step_version_of,
)


logger = logging.getLogger(__name__)


_MAX_STEP_OUTPUT_CHARS = 64 * 1024


_IS_WINDOWS = sys.platform == "win32"

# Windows 上 signal.SIGKILL 不存在;只在 POSIX 分支会访问到,但模块在 Windows 上
# 也要能 import + 单测 monkeypatch。Fallback 到 SIGTERM 仅作占位,运行期不会走到。
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


# ── 两层钟（#115 阶段 1）─────────────────────────────────────────────
#
# 步骤墙钟(_resolve_step_wall_clock)：总时长上限，安全网。
# 停滞钟(_resolve_step_stall_seconds)：多久没有推进算卡死，**缺省关闭**。
#
# 为什么停滞钟必须默认关：全部 17 个脚本的 adb_shell / adb_push /
# subprocess.run 都用 capture_output=True，子进程输出被脚本吞掉、从不转发 ——
# 实测 14 个脚本从头到尾零输出，另 3 个的唯一 print 就是末尾的 output_result。
# 也就是说「任意输出=活」这条判据在当前脚本集上等价于「全体判死」：配一个
# 120s 停滞钟会把 push(预算 600s)、fill(预算 300s) 连同将来的刷机步骤
# 一起在 120s 杀掉，183 台同时。所以停滞钟只能**逐个 PlanStep 显式打开**，
# 且该步骤的脚本必须先接入 PROGRESS 打戳(阶段 2)。
#
# 连带结论：`timeout_seconds=0`(不限) 的开门条件是**按步骤**的 ——
# 只有「该步骤已接入打戳 且 显式开了停滞钟」时它才安全。没开停滞钟的步骤
# 配 0，依然等于"卡死永远占住一个 permit"。

# 步骤墙钟。这是**安全网**，不是完成判据：真正判断"还在不在推进"要靠进度信号
# （#115 阶段 2 的 PROGRESS 戳），在那之前它是唯一能回收卡死步骤的机制。
#
# 缺省**保持 300s 不变**。不把它抬成 12h 是有意的：那会让每个从未配过
# timeout_seconds 的步骤，在卡死后的回收时间从 5 分钟变成 12 小时 —— 直接加重
# permit 饿死（cap=5 时一个卡死步骤吃掉该 host 1/5 的容量）。需要长墙钟的步骤
# （自动刷机、结果收取）应当在 PlanStep 上**显式**配 12h，让代价可见。
#
# 0 = 不限。**在停滞判据落地前不要开**：执行心跳由 coordinator 独立线程发，
# 脚本 hang 住时照常上报，控制面不会回收 permit，只能人工干预。
_DEFAULT_STEP_WALL_CLOCK_SECONDS = 300

# 超时退出码（#141）：下游按 exit_code 区分两种超时。
# 124 = 总时长（wall_clock）到顶；125 = 无 PROGRESS 推进（stall）。
_EXIT_WALL_CLOCK_TIMEOUT = 124
_EXIT_STALL_TIMEOUT = 125


def _resolve_step_wall_clock(step: Dict[str, Any]) -> Optional[float]:
    """Outer wall-clock ceiling for one step, or ``None`` for unlimited.

    Precedence: PlanStep ``timeout_seconds`` → ``STP_STEP_WALL_CLOCK_SECONDS``
    (fleet-wide default) → 300s. Exactly ``0`` means no ceiling —
    ``communicate(timeout=None)`` then blocks until the child exits.

    Negatives fall back to the default rather than meaning "unlimited": a
    negative here is far more likely a typo than an intent to disable the only
    mechanism that can reclaim a wedged step.

    NOTE ``0`` is expressible per-step since the schema relaxed the step's
    ``timeout_seconds`` to ``minimum: 0`` (2026-08-04). It is gated on the stall
    criterion: ``pipeline_schema`` requires ``stall_seconds >= 1`` whenever
    ``timeout_seconds`` is exactly ``0``, so a step can only drop its wall clock
    if it has a working stall clock — which in turn needs ``PROGRESS`` markers
    in the script (#115 phase 2). ``STP_STEP_WALL_CLOCK_SECONDS`` remains the
    fleet-wide override.
    """
    raw = step.get("timeout_seconds", step.get("timeout"))
    if raw is None:
        env_raw = (os.getenv("STP_STEP_WALL_CLOCK_SECONDS") or "").strip()
        if env_raw:
            try:
                raw = float(env_raw)
            except ValueError:
                logger.warning(
                    "invalid_step_wall_clock raw=%r default=%d",
                    env_raw, _DEFAULT_STEP_WALL_CLOCK_SECONDS,
                )
                raw = _DEFAULT_STEP_WALL_CLOCK_SECONDS
        else:
            raw = _DEFAULT_STEP_WALL_CLOCK_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(_DEFAULT_STEP_WALL_CLOCK_SECONDS)
    if value == 0:
        return None
    if value < 0:
        logger.warning(
            "negative_step_wall_clock raw=%r default=%d (use 0 for unlimited)",
            raw, _DEFAULT_STEP_WALL_CLOCK_SECONDS,
        )
        return float(_DEFAULT_STEP_WALL_CLOCK_SECONDS)
    return value


# 进度戳前缀（#115 阶段 2 协议）。脚本在长耗时操作期间自愿往 **stderr** 打
#     PROGRESS {"seq": N, ...}
# stdout 不能用 —— 它整份要过 json.loads，是既有结果契约。
# 带 seq 的戳必须严格递增；不带 seq 的旧戳每条计入（#3723 v1.7.14）。
# 语义字段仅供人读诊断。重复打同一句话时 seq 不涨，
# 会被判停滞 —— 这是对的：那证明的是"进程还活着"，不是"还在推进"。
_PROGRESS_PREFIX = "PROGRESS "


def _parse_progress_seq(line: str) -> Optional[int]:
    """从 PROGRESS 行解析 seq（#804）；缺失或非法返回 None（旧戳兼容仅刷新）。"""
    try:
        payload = json.loads(line[len(_PROGRESS_PREFIX):].strip())
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(payload, dict):
        seq = payload.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            return seq
    return None


# 主线程轮询间隔。停滞检测的实际精度因此是 stall_seconds ± _POLL_INTERVAL。
_POLL_INTERVAL_SECONDS = 1.0

# 轮询 reader 每次 select 的等待上限。它决定 stop 事件被察觉的延迟（≤ 0.2s），
# 与 _POLL_INTERVAL_SECONDS（停滞/墙钟判定精度 ±1s）无关。
_READER_POLL_INTERVAL_SECONDS = 0.2

# 子进程退出后，主线程给 reader 排空管道缓冲的宽限。正常 EOF 是毫秒级；
# 超过宽限仍不退出 = 有孙进程（如 adb server）脱离进程组并持有管道写端 ——
# 此时用 stop 事件打断 POSIX 轮询 reader，而不是干等满 5s 再放弃
# （那样每步多花 5s，且留下一个永久阻塞的线程）。
_READER_DRAIN_GRACE_SECONDS = 1.0

# reader 线程 join 的上限（proc.wait 与 stop 后二次 join 共用）。POSIX 轮询
# reader 在 stop 后 ~0.2s 内退出，此值只是保险；Windows 阻塞 reader 无法被打
# 断，超时后只能放弃（daemon 线程，随进程退出而消亡），绝不能让它挂住主线程。
_READER_JOIN_TIMEOUT_SECONDS = 5.0

# #1003：等待进程组收敛时的轮询间隔。组级收敛要同时看「父已回收」与「整组已
# 散」两个条件，只能轮询；50ms 让取消路径的体感延迟可忽略，又不至于忙等。
_GROUP_EXIT_POLL_INTERVAL_SECONDS = 0.05

# #117/#872:EXECUTING_STEP 的 last_progress_at 新鲜度阈值——**现在只作诊断**
# （超时日志的 peer 快照），不再作为 barrier 续期的唯一判据：脚本打戳覆盖率
# 不齐（20+ 长步骤脚本 0 处打戳），旧的「戳陈旧 = 停滞」会误杀合法长步骤。
# 与 STP_STEP_STALL_SECONDS 的建议值一致。
# #1863：模块级 float(env) 必须 import-safe（同 #1710 口径）。
def _parse_peer_progress_stale_seconds(default: float = 120.0) -> float:
    raw = (os.getenv("STP_BARRIER_PROGRESS_STALE_SECONDS") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid STP_BARRIER_PROGRESS_STALE_SECONDS=%r; using default %.1f",
            raw,
            default,
        )
        return default
    if not math.isfinite(value):
        logger.warning(
            "non-finite STP_BARRIER_PROGRESS_STALE_SECONDS=%r; using default %.1f",
            raw,
            default,
        )
        return default
    if value <= 0:
        logger.warning(
            "non-positive STP_BARRIER_PROGRESS_STALE_SECONDS=%r; using default %.1f",
            raw,
            default,
        )
        return default
    return value


_PEER_PROGRESS_STALE_SECONDS = _parse_peer_progress_stale_seconds()


# #872: 「信任执行态」后的兜底绝对硬顶——Plan 未配 barrier_max_wait_seconds
# 时生效，防止真卡死的 EXECUTING_STEP peer 被无限续期。0/负值 = 显式不设上限
# （保留 #174 的无硬顶语义，调试用）；Plan 级配置始终优先。
def _default_barrier_max_wait_seconds() -> Optional[float]:
    raw = os.getenv("STP_BARRIER_MAX_WAIT_SECONDS", "1800")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("invalid_default_barrier_max_wait raw=%r default=1800", raw)
        return 1800.0
    return value if value > 0 else None


_DEFAULT_BARRIER_MAX_WAIT_SECONDS = _default_barrier_max_wait_seconds()

# 单流捕获上限：超过后丢弃后续输出（仍继续读取避免管道阻塞），防止异常/
# 失控输出把进程内存打爆（#123：MagicMock 流导致 reader 无限 append）。
_MAX_CAPTURED_CHARS = 8 * 1024 * 1024


# STP_STEP_STALL_SECONDS 是**全机开关**：一旦设置就作用于所有未在 PlanStep 上
# 显式配置 stall_seconds 的步骤，绕过"逐个 PlanStep 显式打开"的灰度闸门。若
# 脚本尚未接入 PROGRESS 打戳（阶段 2）就设置，等于 fleet 级误杀 —— 首次生效
# 时告警一次。
_env_stall_global_warned = False
_env_stall_global_warned_lock = threading.Lock()


def _warn_env_stall_global_once(raw: str) -> None:
    global _env_stall_global_warned
    with _env_stall_global_warned_lock:
        if _env_stall_global_warned:
            return
        _env_stall_global_warned = True
    logger.warning(
        "STP_STEP_STALL_SECONDS=%s 全局启用停滞钟（作用于所有未显式配置的步骤）。"
        "这是灰度后期开关：必须等全部相关脚本接入 PROGRESS 打戳（阶段 2）后才应"
        "设置，否则会在 fleet 规模上误杀健康步骤",
        raw,
    )


def _resolve_step_stall_seconds(step: Dict[str, Any]) -> Optional[float]:
    """How long a step may make no progress before being killed, or ``None``.

    Precedence: PlanStep ``stall_seconds`` → ``STP_STEP_STALL_SECONDS`` → ``0``.
    ``0`` (the default) means **disabled**, and that default is load-bearing:
    every script in the catalog swallows its children's output
    (``capture_output=True``), so "any output means alive" would kill all of
    them. Enable per PlanStep, and only once that step's script emits
    ``PROGRESS`` stamps.

    Negatives fall back to disabled rather than to some positive value — a
    negative here is a typo, and inventing a stall budget for a step nobody
    opted in would kill healthy work.
    """
    raw = step.get("stall_seconds")
    env_raw: Optional[str] = None
    if raw is None:
        env_raw = (os.getenv("STP_STEP_STALL_SECONDS") or "").strip()
        raw = env_raw if env_raw else 0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("invalid_step_stall_seconds raw=%r — stall detection disabled", raw)
        return None
    if value <= 0:
        return None
    if env_raw is not None:
        _warn_env_stall_global_once(env_raw)
    return value


class _PumpOutcome:
    """Result of :func:`_pump_process` — why it stopped, and what it collected."""

    __slots__ = ("stdout", "stderr", "reason", "elapsed")

    def __init__(self, stdout: str, stderr: str, reason: Optional[str], elapsed: float):
        self.stdout = stdout
        self.stderr = stderr
        self.reason = reason  # None | "wall_clock" | "stall"
        self.elapsed = elapsed


class _StepLogSink:
    """Per-step append sink for drained stdout/stderr lines (#731).

    ``_append_log_line`` reopened the file for *every* line — an ``openat`` +
    ``close`` pair per line. A host driving 10–14 devices through 72 h MTBF /
    Monkey runs emits millions of lines per day, so the cost lands in CPU sys
    time and SSD metadata churn (micro-benchmark in #731: a persistent buffered
    handle is 71.8× faster over 20 000 lines, removing 40 000 syscalls).

    One sink per stream: stdout and stderr are drained by two threads into two
    different files, so two readers never share a handle. The owning reader
    closes it in its ``finally``; CPython flushes buffered text there, so normal
    completion, abort and timeout all land the same content on disk.

    ``close()`` can also come from **another** thread: when a reader is
    abandoned (its join times out) the main thread reclaims its sink in
    ``_close_sinks_for_abandoned`` (#2061). That makes the lazy
    ``open()`` in :meth:`write` racy — an unlocked check-then-open could run
    *after* that close and leave a freshly opened, never-closed handle (plus an
    unflushed tail). ``_lock`` serializes ``write`` / ``close`` / ``_discard``
    so a close always wins and no handle survives it (#2285).
    """

    __slots__ = ("_path", "_fh", "_failed", "_closed", "_lock")

    def __init__(self, path: str) -> None:
        self._path = path
        self._fh: Optional[Any] = None
        self._failed = False
        self._closed = False
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        """Append one line, normalized to exactly one trailing newline (#805-3)."""
        if self._closed or self._failed:
            return
        with self._lock:
            # 复查：close() 可能在上面的无锁快检之后、取到锁之前发生（#2285）。
            if self._closed or self._failed:
                return
            try:
                if self._fh is None:
                    self._fh = open(self._path, "a", encoding="utf-8")
                self._fh.write(line if line.endswith("\n") else line + "\n")
            except OSError:
                # 与旧实现同语义：写失败只记 debug，不打断上报路径；此后不再重试
                # （否则每行一次失败的 open 会把 syscall 开销放大回去）。
                self._failed = True
                self._discard()
                logger.debug("step_log_file_write_failed path=%s", self._path)

    def close(self) -> None:
        """Flush + close. Idempotent, never raises, and blocks later writes.

        与在途 ``write`` 互斥：持锁前若 reader 正在写，本调用等它写完再关，
        故返回后 ``_fh`` 必为 ``None``（不会留下「重开的」句柄）。
        """
        with self._lock:
            self._closed = True
            self._discard()

    def _discard(self) -> None:
        """关闭当前句柄（调用方须持 ``_lock``）。"""
        handle, self._fh = self._fh, None
        if handle is None:
            return
        try:
            handle.flush()
            handle.close()
        except OSError:
            logger.debug("step_log_file_close_failed path=%s", self._path)


def _append_log_line(log_path: str, line: str) -> None:
    """Append one drained line to the step log, avoiding a doubled newline (#805-3).

    One-shot helper kept for callers/tests that want a single append; the step
    drain path instead holds a :class:`_StepLogSink` for the step's lifetime
    (#731).
    """
    sink = _StepLogSink(log_path)
    sink.write(line)
    sink.close()


def _drain_stream(
    stream: Any,
    stop: threading.Event,
    on_line: Callable[[str], None],
) -> None:
    """Line-drain *stream* until EOF, error, or *stop* is set.

    POSIX: switch the underlying fd to non-blocking and poll it with ``select``
    so *stop* can interrupt a reader whose pipe never reaches EOF (a grandchild
    such as an adb server holds the write end open). Without this, every stuck
    step would leave a daemon thread blocked in ``readline()`` forever, and a
    long-lived agent would accumulate one (or two) per step.

    Windows: pipes are not selectable, so fall back to blocking ``readline()``;
    the main thread's join timeout then abandons the reader rather than hang
    the step. That fallback thread lingers until process exit — the documented
    residual cost on Windows only.
    """
    if _IS_WINDOWS:
        _drain_blocking(stream, stop, on_line)
        return
    try:
        fd = stream.fileno()
        os.set_blocking(fd, False)
    except (AttributeError, OSError, TypeError, ValueError):
        # 不是真实 fd（如测试里的 io.StringIO / MagicMock 流）——走阻塞 readline。
        _drain_blocking(stream, stop, on_line)
        return
    _drain_polling(fd, stream, stop, on_line)


def _drain_blocking(
    stream: Any,
    stop: threading.Event,
    on_line: Callable[[str], None],
) -> None:
    while not stop.is_set():
        line = stream.readline()
        # 类型/EOF 护栏：非 str（如误配的 MagicMock 流）或空串即结束，
        # 避免 reader 无限循环把 sink 打到无界（#123）。
        if not isinstance(line, str) or not line:
            break
        on_line(line)


def _drain_polling(
    fd: int,
    stream: Any,
    stop: threading.Event,
    on_line: Callable[[str], None],
) -> None:
    """Non-blocking POSIX reader. Keeps ``readline()`` semantics:

    - lines include their trailing ``\\n``; a partial final line at EOF is
      handed over as-is
    - ``\\r\\n`` and lone ``\\r`` are normalised to ``\\n`` (the existing
      ``TextIOWrapper(newline=None)`` behaviour)
    - decode errors use ``replace``: a broken byte no longer kills the whole
      reader with ``UnicodeDecodeError`` (the old strict wrapper did)

    The loop checks *stop* at least every ``_READER_POLL_INTERVAL_SECONDS``, so
    the main thread can always reap it after ``stop.set()``.
    """
    decoder = codecs.getincrementaldecoder(stream.encoding or "utf-8")(errors="replace")
    pending = ""
    while not stop.is_set():
        try:
            ready, _, _ = select.select([fd], [], [], _READER_POLL_INTERVAL_SECONDS)
        except (ValueError, OSError):
            break  # fd 已被主线程关闭
        if not ready:
            continue
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            continue
        except OSError:
            break
        if not chunk:
            break  # EOF
        pending += decoder.decode(chunk).replace("\r\n", "\n").replace("\r", "\n")
        # #1011: 无换行流 / 超长单行不得让 pending 无界增长（内存 OOM）。
        # 达捕获预算即把前缀截断按完整行送出（sink 层预算随后丢弃剩余
        # 输出，与既有 8 MiB 语义一致），把每段 pending 压回 chunk 量级；
        # 超出的尾随部分续接下个 chunk，直到换行/EOF 自然排空。
        if len(pending) > _MAX_CAPTURED_CHARS:
            # MAX-1 + "\n" = 恰好预算：截断行本身不得再超上限。
            on_line(pending[:_MAX_CAPTURED_CHARS - 1] + "\n")
            pending = pending[_MAX_CAPTURED_CHARS - 1:]
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            on_line(line + "\n")
    if pending:
        on_line(pending)


def _pump_process(
    proc: subprocess.Popen,
    *,
    wall_clock: Optional[float],
    stall_seconds: Optional[float],
    on_progress: Optional[Callable[[], None]] = None,
    on_progress_seq: Optional[Callable[[Optional[int]], None]] = None,
    absolute_deadline: Optional[Callable[[], float]] = None,
    log_paths: Optional[Tuple[str, str]] = None,
    terminate_grace_seconds: float = 2.0,
    now: Callable[[], float] = time.monotonic,
) -> _PumpOutcome:
    """Drain both pipes on reader threads while the main thread watches two clocks.

    ``now`` 是**时钟接缝**（#2577）：默认墙钟（生产路径不变）；测试注入脚本化时钟，
    让「推进/停滞」的判定只由测试推进，不再依赖「某一拍恰好落在子进程退出前」这种
    真实时间窗（那正是 #2577 里 40ms 竞争窗口的成因）。

    Why threads and not ``communicate()``: ``communicate`` only returns when the
    child exits, so nothing can observe liveness while it runs. Why not
    ``selectors``: it does not support pipes on Windows, and this engine still
    ships a Windows branch (``_IS_WINDOWS``). Why not sequential ``readline()``
    on the two pipes: whichever one you are not reading fills its 64 KiB kernel
    buffer, the child blocks in ``write``, and both sides wait forever — which is
    precisely the deadlock ``communicate()`` exists to avoid.

    ``PROGRESS`` lines are recognised, used to reset the stall clock, and then
    **dropped**: a 12 h step stamping every 5 s would otherwise push the real
    error out of the 64 KiB display window.

    The pipe is not guaranteed to reach EOF when the child dies — scripts shell
    out to ``adb``, whose persistent server daemon can inherit the write end and
    hold it open. On POSIX the readers poll non-blockingly and are interrupted
    by a ``stop`` event, so a stuck pipe costs ~1 s and no lingering threads.
    Windows pipes are not selectable: the fallback reader blocks in
    ``readline()`` and is abandoned via join timeout — the step still returns
    on time, losing only a few trailing lines (and leaving a daemon thread
    until process exit).
    """
    stdout_lines: List[str] = []
    stderr_lines: List[str] = []
    # 单流已捕获字符数 / 是否已告警——分别只被对应 reader 线程写。
    sink_sizes = [0, 0]
    truncated = [False, False]
    # Written by reader threads, read by the main thread while the child runs.
    # Safe because it is a *single* attribute store (atomic under CPython) —
    # keep it that way, a read-modify-write here would need a lock.
    state = {"last_progress": now()}
    stop = threading.Event()

    def _handle_line(
        line: str,
        *,
        sink: List[str],
        sink_index: int,
        stream_name: str,
        progress_stream: bool,
        log_sink: Optional[_StepLogSink] = None,
    ) -> None:
        # 2026-08-31：运行日志唯一副本（SSD logs/runs/{job_id}/）——全量落盘
        # （含 PROGRESS 行——排障需要完整输出；缓冲只留非 PROGRESS 尾部）。
        # stdout/stderr 分开文件避免 reader 线程并发写同一句柄；句柄本身由该流的
        # reader 独占，并在其 finally 关闭（#731：不再逐行 open/close）。
        if log_sink is not None:
            log_sink.write(line)
        # #147: PROGRESS 允许前导空白（缩进/日志前缀场景）。用 lstrip 后匹配，
        # 避免脚本因一个前导空格而错过刷新停滞钟、在长静默段被误杀。
        stripped = line.lstrip()
        if progress_stream and stripped.startswith(_PROGRESS_PREFIX):
            # 只有 PROGRESS 行刷停滞钟 —— 普通输出不算"推进"。
            # 否则活锁(fastboot 无限重试、adb install 卡 90% 反复重连
            # 打印日志)会因持续输出而永远不被判停滞,停滞钟就形同虚设。
            # #804：带 seq 的戳仅单调递增才刷新——
            # 重复/回退的 seq 证明的是"进程还活着"，不是"还在推进"；
            # 无 seq 的旧戳每条刷新；执行阶段证据使用同一判据。
            seq = _parse_progress_seq(stripped)
            last_seq = state.get("last_progress_seq")
            if seq is None or last_seq is None or seq > last_seq:
                if seq is not None:
                    state["last_progress_seq"] = seq
                state["last_progress"] = now()
                if on_progress_seq is not None:
                    on_progress_seq(seq)
            if on_progress is not None:
                try:
                    on_progress()
                except Exception:
                    logger.debug("progress_callback_error", exc_info=True)
            return  # 不入缓冲
        if sink_sizes[sink_index] >= _MAX_CAPTURED_CHARS:
            if not truncated[sink_index]:
                truncated[sink_index] = True
                logger.warning(
                    "step_output_capture_limit_reached stream=%s — 已捕获 %d 字符，丢弃后续输出",
                    stream_name,
                    _MAX_CAPTURED_CHARS,
                )
            return
        sink.append(line)
        sink_sizes[sink_index] += len(line)

    def _reader(
        stream,
        sink: List[str],
        sink_index: int,
        stream_name: str,
        *,
        progress_stream: bool,
        log_sink: Optional[_StepLogSink] = None,
    ) -> None:
        try:
            _drain_stream(
                stream,
                stop,
                lambda line: _handle_line(
                    line,
                    sink=sink,
                    sink_index=sink_index,
                    stream_name=stream_name,
                    progress_stream=progress_stream,
                    log_sink=log_sink,
                ),
            )
        except (ValueError, OSError):
            pass  # 管道在 terminate 时被关闭
        finally:
            try:
                stream.close()
            except Exception:
                pass
            # #731：本读者独占该 sink —— 在此 flush+close；正常完成 / abort /
            # timeout 三条路径共用同一个收尾点，缓冲内容不会丢。
            if log_sink is not None:
                log_sink.close()

    # stdout 完全不识别 PROGRESS：stdout 整份要过 json.loads 是既有结果契约，
    # 任何出现在 stdout 的内容(哪怕是 PROGRESS 开头)都必须原样保留。
    # #731：每流一个持久句柄（stdout/stderr 各写各的文件，句柄不跨线程共享）。
    log_sinks = (
        (_StepLogSink(log_paths[0]), _StepLogSink(log_paths[1])) if log_paths else None
    )
    threads = [
        threading.Thread(
            target=_reader,
            args=(proc.stdout, stdout_lines, 0, "step-stdout"),
            kwargs={"progress_stream": False,
                    "log_sink": log_sinks[0] if log_sinks else None},
            daemon=True,
            name="step-stdout",
        ),
        threading.Thread(
            target=_reader,
            args=(proc.stderr, stderr_lines, 1, "step-stderr"),
            kwargs={"progress_stream": True,
                    "log_sink": log_sinks[1] if log_sinks else None},
            daemon=True,
            name="step-stderr",
        ),
    ]
    for th in threads:
        th.start()

    started = now()
    reason: Optional[str] = None
    while proc.poll() is None:
        tick = now()
        if absolute_deadline is not None and tick >= absolute_deadline():
            reason = "wall_clock"
            break
        if wall_clock is not None and (tick - started) >= wall_clock:
            reason = "wall_clock"
            break
        if stall_seconds is not None and (tick - state["last_progress"]) >= stall_seconds:
            reason = "stall"
            break
        time.sleep(_POLL_INTERVAL_SECONDS)

    if reason is not None:
        _terminate_process_tree(proc, grace_seconds=terminate_grace_seconds)
    try:
        proc.wait(timeout=_READER_JOIN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("step_process_did_not_exit pid=%s", proc.pid)
    for th in threads:
        th.join(timeout=_READER_DRAIN_GRACE_SECONDS)
    stuck = [th for th in threads if th.is_alive()]
    if stuck:
        # 管道不 EOF：有孙进程（adb server 等）脱离进程组并持有写端。
        # POSIX 轮询 reader 会在 ~0.2s 内响应 stop；Windows 阻塞 reader 无法
        # 被打断，只能放弃（daemon 线程随进程退出消亡）。
        stop.set()
        for th in stuck:
            th.join(timeout=_READER_JOIN_TIMEOUT_SECONDS)
            if th.is_alive():
                logger.warning(
                    "step_reader_stuck thread=%s — 放弃它，已收到的行照常返回",
                    th.name,
                )
        # #2061：被放弃的 reader 跑不到自己的 finally → 它的 sink（缓冲尾部日志 =
        # 该步骤排障的唯一副本）与 fd 会留到进程退出。这里替它收口。
        _close_sinks_for_abandoned(threads, log_sinks)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass

    return _PumpOutcome(
        "".join(stdout_lines), "".join(stderr_lines), reason, now() - started,
    )


def _close_sinks_for_abandoned(
    threads: List[threading.Thread],
    log_sinks: Optional[Tuple["_StepLogSink", "_StepLogSink"]],
) -> None:
    """关闭仍存活（被放弃）的 reader 所持有的 sink（#2061）。

    正常路径由 reader 自己的 ``finally`` 收口；被放弃的线程永远不会跑到那里，
    缓冲里的尾部日志与文件描述符都会留到进程退出。幂等：``close()`` 可重入。
    """
    if log_sinks is None:
        return
    for index, thread in enumerate(threads):
        if index >= len(log_sinks) or not thread.is_alive():
            continue
        try:
            log_sinks[index].close()
        except Exception:  # noqa: BLE001 — 收口失败不应影响返回值
            logger.debug(
                "step_log_sink_close_failed thread=%s", thread.name, exc_info=True,
            )


def _popen_isolation_kwargs() -> Dict[str, Any]:
    """#3: 跨平台 process group 隔离 — 让超时 kill 能覆盖孙进程。

    Why: 脚本(python/sh/bat) fork 出的 adb/monkey/uiautomator 等子进程,
         若不在自己的进程组内,父进程被 SIGKILL 后会变孤儿继续占用 Android 设备
         和 adb 端口,后续 patrol 步骤会因设备状态污染而连续失败。
    How to apply: POSIX 用 start_new_session=True (等价 preexec_fn=os.setsid);
                  Windows 用 CREATE_NEW_PROCESS_GROUP — 配合 taskkill /T 杀整树。
    """
    if _IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _trusted_posix_id(value: object) -> Optional[int]:
    """#3739: 信号目标只接受真实 int，且必须 > 1。

    Why: ``os.killpg(pgrp, sig)`` 在 libc 里变成 ``kill(-pgrp, sig)``。
         PGID 1 → ``kill(-1, SIGTERM)``，向调用者有权信号的大量进程广播，
         可强制注销桌面会话（本机事故见 #3739）。``killpg(0, …)`` 则打向
         调用者自身进程组。MagicMock 等非 int 对象的 ``__index__`` 常隐式
         变成 1，``isinstance(..., int)`` 拦不住。
    How to apply: 用 ``type(value) is int``（拒绝 bool / 假 int）；``<= 1``
                  一律视为不可信。拿不到可信身份就返回 None，由调用方放弃
                  killpg，而不是降级到危险默认值。
    """
    if type(value) is not int:
        return None
    if value <= 1:
        return None
    return value


def _trusted_pgid(pgid: object) -> Optional[int]:
    """#3739: 在 ``_trusted_posix_id`` 之上再拒绝「当前进程组」。

    子进程经 ``_popen_isolation_kwargs``（``start_new_session=True``）起在
    独立会话/进程组；合法收敛目标不应等于 Agent 自身 ``os.getpgrp()``。
    若命中，记录 warning 并返回 None，避免把 cancel/超时清理扩大到宿主会话。
    """
    trusted = _trusted_posix_id(pgid)
    if trusted is None:
        return None
    try:
        own_pgrp = os.getpgrp()
    except Exception:
        return trusted
    if type(own_pgrp) is int and trusted == own_pgrp:
        logger.warning(
            "refuse_killpg_own_process_group pgid=%d — cancel must not signal the Agent session",
            trusted,
        )
        return None
    return trusted


def _remember_process_group(proc: subprocess.Popen) -> None:
    """#1003: 在 Popen 之后立刻留存进程组身份（POSIX）。

    Why: 父进程一旦被 wait/poll 回收，os.getpgid(pid) 就 ESRCH，pid 还可能已被
         复用 —— 而 _terminate_process_tree 恰恰要在「父已退出」时仍能按组收敛
         残留子孙（R07-F02：父退出 ≠ 整组退出）。组身份只能在父存活时取一次。
    How to apply: 仅 POSIX 有意义（Windows 无 killpg 组语义）；取不到或身份
                 不可信（#3739）就静默放弃，退化到 _resolve_pgid 的现取路径。
    """
    if _IS_WINDOWS:
        return
    pid = _trusted_posix_id(getattr(proc, "pid", None))
    if pid is None:
        logger.debug(
            "pgid_capture_skipped_untrusted_pid pid=%r",
            getattr(proc, "pid", None),
        )
        return
    try:
        pgid = os.getpgid(pid)
    except Exception:
        logger.debug("pgid_capture_failed pid=%s", pid)
        return
    trusted = _trusted_pgid(pgid)
    if trusted is None:
        logger.debug("pgid_capture_rejected_untrusted pgid=%r pid=%s", pgid, pid)
        return
    proc._stp_pgid = trusted


def _resolve_pgid(proc: subprocess.Popen) -> Optional[int]:
    """#1003 / #3739: 取可信进程组身份 —— 优先 spawn 时留存的，否则趁父还活着现取。

    拿不到就返回 None（父已回收且无留存 → 无法可信地识别原组，宁可不动手，
    也不用可能已复用或危险的 pid/pgid 去 killpg）。缓存路径与实时解析路径
    都经过 ``_trusted_pgid``：拒绝非 int、``<= 1``、以及当前进程组。
    """
    saved = getattr(proc, "_stp_pgid", None)
    # 只有真实 int 缓存才算「已留存」。bool/MagicMock/str 一律忽略，改走现取。
    # 真实 int 但不可信（≤1 / 自身 pgrp）必须直接放弃，禁止回落 getpgid 旁路。
    if type(saved) is int:
        trusted_saved = _trusted_pgid(saved)
        if trusted_saved is not None:
            return trusted_saved
        logger.warning("refuse_cached_untrusted_pgid pgid=%r", saved)
        return None
    if proc.poll() is not None:
        return None
    pid = _trusted_posix_id(getattr(proc, "pid", None))
    if pid is None:
        logger.warning(
            "refuse_getpgid_untrusted_pid pid=%r",
            getattr(proc, "pid", None),
        )
        return None
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return None
    except Exception:
        logger.exception("getpgid_failed pid=%s", pid)
        return None
    trusted = _trusted_pgid(pgid)
    if trusted is None:
        logger.warning("refuse_resolved_untrusted_pgid pgid=%r pid=%s", pgid, pid)
    return trusted


def _process_group_alive(pgid: int) -> bool:
    """#1003: 进程组内是否还有存活成员（signal 0 探测）。

    ESRCH = 整组已散；其余（含 EPERM、探测本身失败）按「仍在」处理 —— 宁可多
    收敛一次，也不能把残留子孙当成已清理。#3739：不可信 pgid 视为「已散」，
    避免探测路径本身走到 ``killpg(1, 0)``。
    """
    trusted = _trusted_pgid(pgid)
    if trusted is None:
        return False
    try:
        os.killpg(trusted, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True
    return True


def _await_tree_exit(
    proc: subprocess.Popen, pgid: int, timeout: float
) -> bool:
    """#1003: 等到「父已回收 且 整组已散」，返回是否收敛。

    Why: proc.wait() 成功只说明父被回收 —— 同组子孙可能还在跑；只有组级判据才
         能代表进程树真的收敛了。循环里的 poll() 顺带回收僵尸父进程，否则父的
         僵尸项本身会让 killpg(0) 一直成功、永远探不到真实残留。
    """
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        if proc.poll() is not None and not _process_group_alive(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_GROUP_EXIT_POLL_INTERVAL_SECONDS)


def _script_terminate_grace_seconds(script_name: str | None) -> float:
    """#1591：flash_firmware 门控 settle 常需数秒；默认 2s 宽限会被 SIGKILL 打断。

    ADR-0051 D4：按脚本 **名** 判定（曾按 ``nfs_path`` 子串判定——路径形态被当契约；
    包路径 ``tools_cache/flash_firmware/<ver>/`` 恰好仍含该子串只是侥幸）。

    展锐 VBUS 刷机脚本（``flash_firmware_unisoc_bsl_vbus``）在 SIGTERM 路径必须先
    终止/回收 ``spd_dump_vbus`` 子进程、执行 ``usb-power off`` 隔离并写隔离标记；
    2s 默认宽限会被引擎 SIGKILL 打断，故与 MTK 刷机同样给 8s。
    """
    return 8.0 if (script_name or "") in (
        "flash_firmware",
        "flash_firmware_unisoc_bsl_vbus",
    ) else 2.0


def _terminate_process_tree(proc: subprocess.Popen, *, grace_seconds: float = 2.0) -> None:
    """#3: 跨平台 kill 进程树 — POSIX 走 killpg(SIGTERM → 等整组收敛 → SIGKILL),
    Windows 走 taskkill /T /F。

    Why: proc.kill() 只发 SIGKILL 给 pid;若我们靠 _popen_isolation_kwargs 起了
         新进程组,必须用 killpg / taskkill /T 才能扫到组内所有孙进程。
    How to apply: 收敛判据是**进程组级**的（#1003），不是「父进程 wait 成功」——
                 父脚本退出、同组子孙忽略 SIGTERM 时，父的退出清理掉的是它自己，
                 组里仍可能有进程在操作设备；此时必须继续收敛到 SIGKILL。
                 ProcessLookupError 吞掉(race 状态正常);taskkill 失败兜底 proc.kill()。
    """
    if _IS_WINDOWS:
        if proc.poll() is not None:
            return
        try:
            # #3739：Windows 同样拒绝不可信 PID（≤1 / 非真实 int），避免误伤系统进程。
            win_pid = _trusted_posix_id(getattr(proc, "pid", None))
            if win_pid is None:
                logger.warning(
                    "refuse_taskkill_untrusted_pid pid=%r",
                    getattr(proc, "pid", None),
                )
                return
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(win_pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            logger.warning("taskkill_failed pid=%d falling back to proc.kill", proc.pid)
            try:
                proc.kill()
            except Exception:
                # #739 面②：兜底 kill 也失败 ⇒ 进程可能存活（Windows 路径）；
                # 此前静默，后续步骤的异常会指向别处，故补 warning。
                logger.warning("proc_kill_failed pid=%d（进程可能仍存活）", proc.pid)
        return
    pgid = _resolve_pgid(proc)
    # #3739：killpg 前再闸一次（缓存旁路 / 调用方直传都挡）。
    pgid = _trusted_pgid(pgid)
    if pgid is None:
        return
    if not _process_group_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        logger.exception("killpg_sigterm_failed pgid=%d", pgid)
    if _await_tree_exit(proc, pgid, grace_seconds):
        return
    logger.warning(
        "process_group_alive_after_sigterm pgid=%d — 父可能已退出但子孙仍在，升级 SIGKILL",
        pgid,
    )
    try:
        os.killpg(pgid, _SIGKILL)
    except ProcessLookupError:
        return
    except Exception:
        logger.exception("killpg_sigkill_failed pgid=%d", pgid)
        return
    if not _await_tree_exit(proc, pgid, grace_seconds):
        logger.error("process_tree_did_not_exit_after_sigkill pgid=%d", pgid)


def _truncate_step_output(value: str) -> str:
    if len(value) <= _MAX_STEP_OUTPUT_CHARS:
        return value
    return value[:_MAX_STEP_OUTPUT_CHARS] + "\n[truncated]"


@dataclass

class StepContext:
    """Context passed to each action function."""

    adb: Any  # AdbWrapper instance
    serial: str
    params: dict
    run_id: int
    step_id: int
    logger: Any  # StepLogger instance
    # Shared metrics store for cross-step data passing (e.g., PID from start_process)
    shared: dict = field(default_factory=dict)
    # LocalDB instance for cross-run persistent state (e.g., watcher AEE dedup state)
    local_db: Any = None
    log_dir: str = ""
    adb_path: str = ""
    nfs_root: str = ""
    phase: str = ""

    @property
    def job_id(self) -> int:
        """Alias for run_id — new code should use ctx.job_id.



        The underlying field remains run_id for backward compatibility with

        existing lifecycle steps and tests (20+ call sites). A future governance

        PR may rename the field once all consumers migrate.

        """
        return self.run_id


@dataclass

class StepResult:
    """Result returned by each action function."""

    success: bool
    exit_code: int = 0
    error_message: str = ""
    metrics: dict = field(default_factory=dict)
    artifact: Optional[dict] = None
    output: str = ""
    metadata: dict = field(default_factory=dict)
    skipped: bool = False
    skip_reason: str = ""


#: 租约校验的退避预算（#1881）：[1,2,4]≈7s 只挡得住秒级抖动，控制面重启/
#: nginx 502 级别的分钟级中断会与大量长跑 job 的 300s 校验窗口重叠，成批判死
#: （生产实证：24h/45h soak 被 1 分钟中断打穿）。改为覆盖 ~60s 的退避。
_LEASE_VERIFY_RETRY_DELAYS = (1, 2, 4, 8, 15, 30)

#: patrol 期内「控制面不可达」连续 N 次才判死（间隔 300s ⇒ 名义 ≈15 分钟），
#: 与「租约真丢失」（409 device_lease_not_held）的立即终止分级（#1881）。
#: #1923 口径修正：**实际中断容忍上限受租约 TTL 封顶**（后端
#: `_DEFAULT_LEASE_SECONDS=600`）——中断超过 TTL 后第一次 extend-batch 对
#: 过期租约返回 ``lease_missing``（extend 不复活过期租约），renewer 归入
#: 立即终态类杀进程。故有效容忍 ≈ min(streak 窗口, ~10 分钟)；10~15 分钟
#: 的中断死因是 lease_missing 而非本 streak 判死。调大 TTL 或宽限复活需
#: ADR 裁决（见 issue #1923）。
_LEASE_VERIFY_OUTAGE_ABORT_STREAK = 3


def _lease_verify_outage_decision(error_message: str, streak: int) -> tuple[bool, int]:
    """租约校验失败分级（#1881）：返回 (是否判死, 新的连续中断计数)。

    - ``lock_verification_*``（我方不可达 / 5xx）：控制面中断，累计到
      ``_LEASE_VERIFY_OUTAGE_ABORT_STREAK`` 才判死；
    - ``lock_verify_contract_*``（非 409/401 的其它 4xx，#1922）：服务端
      明确拒绝——确定性契约错误，立即终止，不进中断 streak；
    - 其余（``device_lease_not_held`` 409 / ``lock_verify_auth_failed`` 401）：
      服务端明确拒绝——真丢锁/凭据失效，立即终止（非目标：不改该语义）。
    """
    if error_message.startswith("lock_verify_contract_"):
        return True, 0
    if error_message.startswith("lock_verification"):
        streak += 1
        return streak >= _LEASE_VERIFY_OUTAGE_ABORT_STREAK, streak
    return True, 0


class PipelineEngine:
    """Executes a pipeline definition: phase-serial, intra-phase parallel."""

    def __init__(
        self,
        adb,
        serial: str,
        run_id: int,
        log_dir: Optional[str] = None,
        mq_producer=None,
        script_registry=None,
        local_db=None,
        api_url: Optional[str] = None,
        agent_secret: str = "",
        nfs_root: Optional[str] = None,
        is_aborted: Optional[Callable[[], bool]] = None,
        fencing_token: Optional[str] = None,
        patrol_heartbeat_uploader=None,  # ADR-0022
        watcher_capability: Optional[str] = None,
        patrol_cycle_checkpoint_store=None,
        # ADR-0026 Step 5b: per-host scheduler + per-job state reporting
        operation_scheduler: Any = None,
        coordinator: Any = None,
        device_id: Optional[int] = None,
        # ADR-0026 barrier: PlanRunHost id + expected peer count (INIT→PATROL)
        plan_run_host_id: Optional[int] = None,
        barrier_total: Optional[int] = None,
        # #483: step-trace 异步上传器。终态宣告前 drain_sync() 排空，
        # 否则快路径（步骤秒级完成）下 trace 批次晚于 job 终态到达控制面
        # 会被拒绝——.20/.81/.83/.84 实测 flash/oobe trace 截断的根因。
        step_trace_uploader=None,
        # ADR-0065 / B12 U5：activate_permit 需要 host_id（控制面 Query 参数）。
        host_id: Optional[str] = None,
        # ADR-0066 / B13 U4：认领绑定的 device_network_session 与短期 grant。
        network_session: Optional[dict] = None,
        # ADR-0068 / B14 U1：冻结段绑定与恢复水位。
        segment_bindings: Optional[list] = None,
        segment_watermarks: Optional[dict] = None,
        segment_readback_fn: Optional[Callable] = None,
    ):
        self._adb = adb
        self._serial = serial
        self._run_id = run_id
        self._device_id = device_id
        self._host_id = str(host_id or "")
        self._network_session = dict(network_session) if isinstance(network_session, dict) else None
        self._segment_bindings = list(segment_bindings) if isinstance(segment_bindings, list) else None
        self._segment_watermarks = dict(segment_watermarks) if isinstance(segment_watermarks, dict) else None
        self._segment_readback_fn = segment_readback_fn
        self._segment_runtime = None
        self._scheduler = operation_scheduler
        self._coordinator = coordinator
        self._plan_run_host_id = plan_run_host_id
        self._barrier_total = int(barrier_total or 0)
        self._log_dir = log_dir
        self._mq = mq_producer
        self._script_registry = script_registry
        self._local_db = local_db
        self._api_url = api_url
        self._agent_secret = agent_secret
        self._adb_path = getattr(adb, "adb_path", os.getenv("ADB_PATH", "adb"))
        if nfs_root is not None:
            self._nfs_root = nfs_root
        else:
            try:
                from .aee.paths import resolve_control_plane_storage_root
            except ImportError:
                from agent.aee.paths import resolve_control_plane_storage_root
            self._nfs_root = resolve_control_plane_storage_root()
        self._is_aborted = is_aborted
        self._fencing_token = fencing_token or ""  # ADR-0019 Phase 2b
        self._patrol_heartbeat = patrol_heartbeat_uploader  # ADR-0022
        self.patrol_fenced = False
        self._watcher_capability = watcher_capability or None
        self._patrol_cycle_checkpoint_store = patrol_cycle_checkpoint_store
        self._patrol_cycle_checkpoint: Optional[dict] = None
        self._patrol_cycle_resume: bool = False
        self._teardown_resume: Optional[dict] = None
        self._teardown_checkpoint_meta: Optional[tuple[str, str]] = None
        self._shared: dict = {}
        self._canceled = False
        self._control_abort = False
        self._teardown_blocked = False
        self._force_abort = False
        self._process_lock = threading.Lock()
        self._active_process: Optional[subprocess.Popen] = None
        # ADR-0061 / #3723 U1: footprint + disarm tracking
        self._active_phase: Optional[str] = None
        self._footprint_families: set[str] = set()
        self._disarm_results: dict[str, dict] = {}
        self._lease_lost_for_disarm: bool = False
        # #3972: execute_registered() reads this on outcome=None (debt/worker
        # Engine may never enter _execute_step_with_retry). Initialize with the
        # same default the retry loop resets to (line ~1892).
        self._last_step_error: str = ""
        self._patrol_cycle_index = 0
        self._patrol_early_complete: bool = False
        self._patrol_early_fail: Optional[str] = None
        # ADR-0065 / B12 U5：临界区互斥仲裁 + finishing-guard 握手客户端。
        cs_http = None
        if api_url:
            cs_http = FinishingGuardHttpClient(
                api_url=api_url,
                agent_secret=agent_secret or "",
                host_id=self._host_id,
                boot_id=read_boot_id(),
            )
        self._critical_section = CriticalSectionGate(
            job_id=int(run_id),
            http=cs_http,
            fencing_token=self._fencing_token,
        )
        self._atomic_commit_negotiated = ATOMIC_COMMIT in AGENT_CAPABILITIES
        self._step_trace_uploader = step_trace_uploader  # #483
        # ADR-0069 U3（#4276）：刷机核心步到最小后继集连续持同一 OperationScheduler permit。
        self._flash_lane_span: Optional[tuple[int, int]] = None
        self._flash_lane_index_offset: int = 0
        self._flash_lane_hold_active: bool = False
        self._flash_lane_hold_permit: Optional[Any] = None

    def set_patrol_cycle_resume(self, checkpoint: dict) -> None:
        """Restore patrol loop from a persisted checkpoint (agent crash recovery)."""
        self._patrol_cycle_checkpoint = checkpoint
        self._patrol_cycle_resume = True

    def set_teardown_resume(self, checkpoint: dict) -> None:
        """Skip init/patrol and resume directly at Phase 3 teardown (#4222)."""
        self._teardown_resume = dict(checkpoint or {})

    def clear_patrol_cycle_checkpoint(self) -> None:
        self._patrol_cycle_checkpoint = None
        self._patrol_cycle_resume = False
        self._teardown_resume = None
        self._drop_patrol_cycle_checkpoint_row()

    def _save_checkpoint_row(self, payload: dict) -> None:
        store = self._patrol_cycle_checkpoint_store
        if store is None:
            return
        try:
            store.save(str(self._run_id), payload)
        except Exception as exc:
            from .registry.patrol_checkpoint_store import (
                PatrolCycleCheckpointStoreRecoverableError,
            )
            if isinstance(exc, PatrolCycleCheckpointStoreRecoverableError):
                logger.warning(
                    "patrol_checkpoint_save_failed job_id=%s: %s",
                    self._run_id,
                    exc,
                )
            else:
                raise

    def _persist_patrol_cycle_checkpoint(self, payload: dict) -> None:
        self._save_checkpoint_row(payload)

    def _persist_teardown_checkpoint(
        self,
        termination_reason: str,
        lifecycle_error: str,
    ) -> None:
        self._teardown_checkpoint_meta = (termination_reason, lifecycle_error)
        self._save_checkpoint_row(
            {
                "phase": "teardown",
                "termination_reason": termination_reason,
                "lifecycle_error": lifecycle_error,
                "footprint_families": sorted(self._footprint_families),
                "disarm_results": dict(self._disarm_results),
            }
        )

    def _drop_patrol_cycle_checkpoint_row(self) -> None:
        store = self._patrol_cycle_checkpoint_store
        if store is None:
            return
        try:
            store.drop(str(self._run_id))
        except Exception as exc:
            from .registry.patrol_checkpoint_store import (
                PatrolCycleCheckpointStoreRecoverableError,
            )
            if isinstance(exc, PatrolCycleCheckpointStoreRecoverableError):
                logger.warning(
                    "patrol_checkpoint_drop_failed job_id=%s: %s",
                    self._run_id,
                    exc,
                )
            else:
                raise

    def mark_lease_lost_for_disarm(self) -> None:
        """Record confirmed lease loss for this worker (#3723 §3.2.1 R4).

        One-way within the worker: subsequent network success must not clear it.
        Ordinary abort / cancel must not call this — only 409 / LeaseRenewer
        definitive-loss paths via JobRunnerState.notify_lease_lost_for_disarm.
        """
        self._lease_lost_for_disarm = True

    def mark_control_abort(self) -> None:
        self._control_abort = True

    def cancel(self, force: bool = False):
        """Signal cancellation; terminate the running script unless protected.

        ADR-0061 D3 / #3723 §3.2.2 (M2): abort / ABORT_LOCAL / reconnect must not
        kill an in-flight disarm/teardown subprocess — only set the cancel flag.
        Ordinary cancel must not set ``_lease_lost_for_disarm`` (R4).

        ADR-0065 D2.5 / D3.21 / D5.1：普通 abort 在已 ``grant`` 的 atomic_group
        内不得杀进程组；``force=true`` 立即 ``SIGTERM → SIGKILL`` 整组，
        含正在 teardown 的活跃子进程（B6），并阻断后续 teardown 启动。
        """
        self._canceled = True
        if force:
            self._force_abort = True
            # B6: block any further teardown launches after force.
            self._teardown_blocked = True
        gate = getattr(self, "_critical_section", None)
        if gate is not None:
            gate.signal_abort(force=force)
        with self._process_lock:
            proc = self._active_process
            script_path = getattr(self, "_active_script_path", None)
            script_name = getattr(self, "_active_script_name", None)
            phase = getattr(self, "_active_phase", None)
        protect = (
            gate is not None
            and gate.should_protect_from_ordinary_kill()
            and not force
        )
        # Ordinary abort still skips teardown kill (ADR-0061); force kills all.
        if proc is not None and not protect and (force or phase != "teardown"):
            _terminate_process_tree(
                proc, grace_seconds=_script_terminate_grace_seconds(
                    script_name or script_path,
                ),
            )

    def _set_active_process(
        self, proc: subprocess.Popen, *, allow_after_cancel: bool = False,
        script_path: str | None = None,
        script_name: str | None = None,
        phase: str | None = None,
    ) -> None:
        if not hasattr(self, "_process_lock"):
            self._process_lock = threading.Lock()
            self._active_process = None
        gate = getattr(self, "_critical_section", None)
        protect = (
            gate is not None
            and gate.should_protect_from_ordinary_kill()
            and not getattr(self, "_force_abort", False)
        )
        with self._process_lock:
            self._active_process = proc
            self._active_script_path = script_path
            self._active_script_name = script_name
            if phase is not None:
                self._active_phase = phase
            should_terminate = (
                getattr(self, "_canceled", False)
                and not allow_after_cancel
                and not protect
            )
        if should_terminate:
            _terminate_process_tree(
                proc, grace_seconds=_script_terminate_grace_seconds(
                    script_name or script_path,
                ),
            )

    def _clear_active_process(self, proc: subprocess.Popen) -> None:
        if not hasattr(self, "_process_lock"):
            return
        with self._process_lock:
            if self._active_process is proc:
                self._active_process = None
                self._active_script_path = None
                self._active_script_name = None
                # Keep _active_phase until the step wrapper clears it — cancel()
                # races need the phase while the process handle is still set.

    def execute(self, pipeline_def: dict) -> StepResult:
        """Execute the full lifecycle pipeline."""
        # Verify device lock is held before executing
        lock_err = self._verify_device_lease()
        if lock_err:
            return lock_err

        if "stages" in pipeline_def:
            return StepResult(
                success=False,
                exit_code=1,
                error_message="stages format is not supported; use 'lifecycle'",
            )

        if "phases" in pipeline_def:
            return StepResult(
                success=False,
                exit_code=1,
                error_message="legacy phases format is not supported; use 'lifecycle'",
            )

        if "lifecycle" in pipeline_def:
            return self._execute_lifecycle(pipeline_def)

        return StepResult(
            success=False,
            exit_code=1,
            error_message="pipeline_def must contain 'lifecycle'",
        )

    def _verify_device_lease(self) -> Optional[StepResult]:
        """Verify device lease via extend_lock endpoint. Returns StepResult on failure, None on success."""
        if not self._api_url:
            return None  # No API URL configured — skip verification (dev mode)

        import requests

        url = f"{self._api_url}/api/v1/agent/jobs/{self._run_id}/extend_lock"
        headers = {}
        if self._agent_secret:
            headers["X-Agent-Secret"] = self._agent_secret
        # #1881：预算覆盖分钟级控制面中断（见模块常量注释）
        retry_delays = _LEASE_VERIFY_RETRY_DELAYS
        # #2061：退避是「两次尝试之间的间隔」——共 len(delays)+1 次探测，最后一次落在
        # t≈sum(delays)≈60s。原实现把末位 delay 花在最后一次失败**之后**（t≈60 处不再
        # 探测）：30s 之后才结束的控制面中断仍判死，只多了约 30s 的失败延迟。
        total_attempts = len(retry_delays) + 1

        for attempt in range(1, total_attempts + 1):
            if attempt > 1:
                time.sleep(retry_delays[attempt - 2])
            try:
                resp = requests.post(
                    url, json={"fencing_token": self._fencing_token}, headers=headers, timeout=10,
                )
                if resp.status_code == 409:
                    # #3723 §3.2.1 R4 / F1: confirmed engine verify 409 is
                    # unidirectional — remember so later outage/200 probes
                    # cannot reopen disarm.
                    logger.error("device_lease_not_held run=%d — aborting pipeline", self._run_id)
                    self._lease_lost_for_disarm = True
                    return StepResult(
                        success=False,
                        exit_code=1,
                        error_message="device_lease_not_held",
                    )
                if resp.status_code == 401:
                    logger.error("lock_verify_auth_failed run=%d status=401", self._run_id)
                    return StepResult(
                        success=False,
                        exit_code=1,
                        error_message="lock_verify_auth_failed",
                    )
                resp.raise_for_status()
                logger.debug("lock_verified run=%d", self._run_id)
                return None  # Lock verified
            except requests.HTTPError:
                # 审计 #2: 5xx 视为瞬态,进入重试;其它 4xx (非 409/401) 视为契约错误立即 fail。
                # Why: 服务端瞬断会让 long-running patrol 立刻 abort,代价过大。
                # How to apply: 与 _extend_lock 同口径退避;最终耗尽再返回失败。
                status_code = resp.status_code if resp is not None else None
                if status_code is not None and 500 <= status_code < 600:
                    logger.warning(
                        "lock_verify_attempt_%d_failed_5xx run=%d status=%s",
                        attempt, self._run_id, status_code,
                    )
                    # #1921/#2061：退避已在循环头消费，这里只决定「还试不试」。
                    if attempt < total_attempts:
                        continue
                    return StepResult(
                        success=False,
                        exit_code=1,
                        error_message=f"lock_verification_http_{status_code}",
                    )
                logger.error("lock_verification_failed run=%d status=%s", self._run_id, status_code)
                return StepResult(
                    success=False,
                    exit_code=1,
                    # #1922：契约类 4xx 用独立前缀——不进中断 streak，立即终止
                    #（与函数注释「其它 4xx 视为契约错误立即 fail」对齐）。
                    error_message=f"lock_verify_contract_http_{status_code}",
                )
            except requests.RequestException as e:
                logger.warning("lock_verify_attempt_%d_failed run=%d: %s", attempt, self._run_id, e)
                # #2061：退避在循环头消费；末次失败不再多睡一觉（无后续探测）

        logger.error("lock_verification_unreachable run=%d", self._run_id)
        return StepResult(
            success=False,
            exit_code=1,
            error_message="lock_verification_unreachable",
        )

    def _run_with_timeout(
        self, action_fn: Callable, ctx: StepContext, timeout: int
    ) -> StepResult:
        """Run an action that performs its own timeout cleanup.


        """
        del timeout
        result = action_fn(ctx)
        if result is None:
            return StepResult(
                success=False, exit_code=1, error_message="Action returned no result"
            )
        return result

    # ==================================================================
    # Lifecycle step execution
    # ==================================================================

    def _atomic_drain_active(self) -> bool:
        """Ordinary abort after grant: keep running remaining atomic_group members."""
        gate = getattr(self, "_critical_section", None)
        return (
            gate is not None
            and gate.should_protect_from_ordinary_kill()
            and not getattr(self, "_force_abort", False)
        )

    def _is_ordinary_abort_drain_step(
        self,
        phase: str,
        step: dict,
        *,
        include_return_check: bool = False,
    ) -> bool:
        """Return True iff *step* is protected by an active ordinary-abort atomic drain."""
        return (
            phase == "init"
            and not self._is_lock_lost()
            and bool(getattr(self, "_canceled", False))
            and self._atomic_drain_active()
            and (
                bool(step.get("atomic_group"))
                or (include_return_check and bool(step.get("_return_check")))
            )
        )

    @staticmethod
    def _bind_critical_section_step_key(gate: CriticalSectionGate, step_key: str) -> None:
        """Authoritative plan step_key for enter → pre_register (C15.1).

        Scripts may still hardcode family names into the UDS enter frame; the
        engine overrides ``handle_enter`` so control-plane matching uses the
        plan ``step_key``. Also strips ``step_timeout_seconds`` so frozen
        budgets cannot be overridden from the script side.
        """
        key = (step_key or "").strip()
        gate._u10_engine_step_key = key  # noqa: SLF001 — intentional cross-unit bind
        if getattr(gate, "_u10_step_key_bound", False):
            return
        original = gate.handle_enter

        def handle_enter(
            *,
            request_id=None,
            min_critical_section_seconds: int = 0,
            step_key: str = "",
            step_timeout_seconds=None,
            atomic_group_frozen=None,
            attempt=None,
        ):
            authoritative = (getattr(gate, "_u10_engine_step_key", None) or "").strip()
            return original(
                request_id=request_id,
                min_critical_section_seconds=min_critical_section_seconds,
                step_key=authoritative or (step_key or ""),
                # Never forward script-supplied timeouts; frozen snapshot wins.
                step_timeout_seconds=None,
                atomic_group_frozen=atomic_group_frozen,
                attempt=attempt,
            )

        gate.handle_enter = handle_enter  # type: ignore[method-assign]
        gate._u10_step_key_bound = True  # noqa: SLF001

    def _release_flash_lane_hold_permit(self) -> None:
        """释放当前持有的刷机通道连续 OperationScheduler permit（ADR-0069 D3.2）。"""
        self._flash_lane_hold_active = False
        permit = getattr(self, "_flash_lane_hold_permit", None)
        self._flash_lane_hold_permit = None
        if permit is not None:
            try:
                permit.release()
            finally:
                self._update_execution_state(None)

    def _run_lifecycle_steps(self, phase: str, steps: List[dict]) -> StepResult:
        """Execute one lifecycle phase without terminal side effects."""
        flash_span = (
            getattr(self, "_flash_lane_span", None) if phase == "init" else None
        )
        index_offset = (
            int(getattr(self, "_flash_lane_index_offset", 0) or 0)
            if phase == "init"
            else 0
        )
        for local_idx, step in enumerate(steps or []):
            abs_idx = index_offset + local_idx
            in_flash_span = (
                flash_span is not None
                and flash_span[0] <= abs_idx <= flash_span[1]
            )
            if flash_span is not None and abs_idx == flash_span[0]:
                self._flash_lane_hold_active = True

            # Check for lock lost (LeaseRenewer removed us from active set)
            draining = self._atomic_drain_active()
            if self._is_lock_lost() or (self._canceled and not draining):
                if in_flash_span or getattr(self, "_flash_lane_hold_active", False):
                    self._release_flash_lane_hold_permit()
                return StepResult(
                    success=False,
                    exit_code=1,
                    error_message="device_lease_lost" if self._is_lock_lost() else "job_aborted",
                )
            # Drain 中跳过非 atomic_group 成员（不得吞并 init 其余步骤）。
            if draining and phase == "init" and not step.get("atomic_group"):
                if flash_span is not None and abs_idx >= flash_span[1]:
                    self._release_flash_lane_hold_permit()
                continue

            # ADR-0026 Step 5b: gate execution through the per-host
            # OperationScheduler (required in production; tests inject via conftest).
            try:
                success = self._run_step_with_permit(phase, step)
            except BaseException:
                self._release_flash_lane_hold_permit()
                raise
            if not success or (flash_span is not None and abs_idx >= flash_span[1]):
                self._release_flash_lane_hold_permit()
            if not success:
                if getattr(self, "_atomic_delivery_failed", False):
                    return StepResult(
                        success=False,
                        exit_code=1,
                        error_message="atomic_delivery_skipped",
                    )
                if self._is_lock_lost() or (self._canceled and not self._atomic_drain_active()):
                    return StepResult(
                        success=False,
                        exit_code=1,
                        error_message="job_aborted",
                    )
                step_id = step.get("step_id", "unknown")
                detail = (getattr(self, "_last_step_error", "") or "").strip()
                # Prefer a short human-readable snippet from script JSON / stderr.
                if detail.startswith("{") and '"error_message"' in detail:
                    try:
                        parsed = json.loads(detail)
                        if isinstance(parsed, dict) and parsed.get("error_message"):
                            detail = str(parsed["error_message"]).strip()
                    except (json.JSONDecodeError, TypeError):
                        pass
                if len(detail) > 500:
                    detail = detail[:500] + "…"
                error_message = f"step failed in {phase}: {step_id}"
                if detail:
                    error_message = f"{error_message}: {detail}"
                return StepResult(
                    success=False,
                    exit_code=1,
                    error_message=error_message,
                )

        return StepResult(success=True)

    def _is_lock_lost(self) -> bool:
        """Lease/ownership loss or force abort — not ordinary abort_requested.

        The ``is_aborted`` constructor callback is wired to
        ``JobRunnerState.is_lease_lost`` (excludes ordinary abort). Force abort
        is tracked on the engine via ``cancel(force=True)`` → ``_force_abort``.
        """
        if getattr(self, "_force_abort", False):
            return True
        if self._is_aborted is not None:
            return self._is_aborted()
        return False

    def _update_execution_state(self, state: str, progress_ts: Optional[str] = None) -> None:
        """ADR-0026 Step 5b: persist execution_state via coordinator (thread-safe).

        When progress_ts is not provided, significant state transitions
        (EXECUTING_STEP, PATROL_SLEEP) automatically record the current UTC
        time as a business-progress marker (invariant ③, last_progress_at).
        """
        coord = getattr(self, "_coordinator", None)
        if coord is None:
            return
        if progress_ts is None and state in (
            "EXECUTING_STEP",
            "PATROL_SLEEP",
            EXECUTING_DISARM,
        ):
            progress_ts = datetime.now(timezone.utc).isoformat()
        jv = coord.register_job(self._run_id, prh_id=self._plan_run_host_id)
        if jv is not None:
            jv.update(state=state, progress_ts=progress_ts)
    def _barrier_enabled(self) -> bool:
        """INIT→PATROL barrier needs coordinator + PRH + at least 2 peers."""
        if self._coordinator is None or self._plan_run_host_id is None:
            return False
        if self._barrier_total < 2:
            return False
        # Opt-out for emergency rollback; default on.
        return os.getenv("STP_PHASE_BARRIER_ENABLED", "1") not in (
            "0", "false", "False", "no", "NO",
        )
    def _arrive_phase_barrier(self, next_phase: str) -> bool:
        """Count this job toward the phase barrier; advance if last.

        Used by init-failure / abort paths so peers are not stuck waiting
        for a job that will not enter the next phase. Returns True when
        this caller was the last arrival (phase already advanced).
        """
        if not self._barrier_enabled():
            return False
        coord = self._coordinator
        prh_id = self._plan_run_host_id
        assert coord is not None and prh_id is not None
        coord.set_barrier_total(
            prh_id, self._barrier_total, for_phase=next_phase,
        )
        is_last = coord.arrive_at_barrier(prh_id)
        if is_last:
            coord.advance_phase(prh_id, next_phase)
            logger.info(
                "barrier_last_arriver run=%d prh=%s → %s",
                self._run_id, prh_id, next_phase,
            )
        return is_last
    def _resolve_barrier_timeout(self) -> float:
        """INIT→PATROL barrier budget, in seconds.

        Precedence: Plan-level ``lifecycle.barrier_timeout_seconds`` →
        ``STP_BARRIER_TIMEOUT_SECONDS`` → 600.

        This is **not** an independent knob. Only the *earlier* arrivers wait
        (the last one returns immediately), so the budget has to cover the
        init **spread** across the host — and init is serialized by the permit
        cap, giving roughly::

            required ≈ (ceil(N / C) − 1) × T

        with N devices on the host, permit cap C, per-device init time T. At
        N=23 / C=5 that is 4×T, so 600s only covers T ≤ 2.5 min. Anything
        slower (flashing) needs this raised on the Plan.

        #117 replaces the guesswork with a progress-aware barrier: extend
        while any peer of the same PlanRunHost is demonstrably advancing, and
        only time out when they are all stalled.
        """
        configured = getattr(self, "_barrier_timeout_seconds", None)
        if configured is None:
            configured = os.getenv("STP_BARRIER_TIMEOUT_SECONDS", "600")
        try:
            value = float(configured)
        except (TypeError, ValueError):
            logger.warning("invalid_barrier_timeout raw=%r default=600", configured)
            return 600.0
        return value if value > 0 else 600.0

    def _peer_stamp_is_fresh(self, peer) -> bool:
        """last_progress_at 是否新鲜（诊断信号，不再作为唯一活性判据）。"""
        raw = peer.last_progress_at
        if not raw:
            return False
        try:
            ts = datetime.fromisoformat(raw)
        except ValueError:
            return False
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds() < (
            _PEER_PROGRESS_STALE_SECONDS
        )

    def _peers_are_progressing(self, coord) -> bool:
        """同 PRH 是否有 peer 还在推进（#117 progress-aware barrier）。

        判定表（#872 修订）：
          - WAITING_EXECUTION_SLOT → 活：在排队等槽位，是被 cap 限流，不是卡住
          - EXECUTING_STEP → 活：**执行态本身即活性证据**。脚本打戳覆盖率不齐
            （长步骤如装包/刷机未必刷新 last_progress_at），旧的「戳新鲜才
            算活」判据会把合法长步骤当停滞，误杀早完成者（run 338 实证）。
            戳新鲜度降级为诊断信号（超时日志的 peer 快照）——真卡死由
            ``_DEFAULT_BARRIER_MAX_WAIT_SECONDS`` 兜底硬顶终止。
          - WAITING_BARRIER → 不算：它自己也在等，否则互相续期成死锁
          - 其它 / 无状态 → 不算
        """
        try:
            for peer in coord.peers_of(self._run_id):
                state = peer.execution_state
                if state == "WAITING_EXECUTION_SLOT":
                    return True
                if state in ("EXECUTING_STEP", EXECUTING_DISARM):
                    if not self._peer_stamp_is_fresh(peer):
                        logger.debug(
                            "peer_executing_stamp_stale job=%s stamp=%s "
                            "(#872: 执行态仍计入续期)",
                            getattr(peer, "job_id", "?"),
                            getattr(peer, "last_progress_at", None),
                        )
                    return True
        except Exception:
            logger.debug("peers_progress_check_error", exc_info=True)
        return False

    def _await_phase_barrier(self, next_phase: str) -> bool:
        """Block until all PlanRunHost peers reach this phase boundary.

        Sets WAITING_BARRIER while waiting (Coordinator heartbeat clock).
        Returns False on abort / lease-lost / timeout.
        On False, ``self._barrier_failure_reason`` carries the cause
        (``barrier_max_wait`` / ``barrier_timeout`` / ``abort``) so the caller
        can map timeouts to FAILED instead of collapsing everything to ABORTED
        (#174 review).
        """
        self._barrier_failure_reason = None
        if not self._barrier_enabled():
            # A single-device PlanRunHost (or an emergency barrier rollback)
            # has no peers to wait for, but the host-level phase still crossed
            # the INIT -> PATROL boundary and must be reported accordingly.
            if self._coordinator is not None and self._plan_run_host_id is not None:
                self._coordinator.advance_phase(
                    self._plan_run_host_id, next_phase,
                )
            return True
        if self._is_lock_lost() or self._canceled:
            # Count toward barrier so peers are not stuck on an aborted job.
            self._arrive_phase_barrier(next_phase)
            self._barrier_failure_reason = "abort"
            return False
        self._update_execution_state("WAITING_BARRIER")
        is_last = self._arrive_phase_barrier(next_phase)
        if is_last:
            ok = not (self._is_lock_lost() or self._canceled)
            if not ok:
                self._barrier_failure_reason = "abort"
            return ok
        timeout = self._resolve_barrier_timeout()
        deadline = time.monotonic() + timeout
        entered_at = time.monotonic()
        max_wait = self._barrier_max_wait_seconds
        if max_wait is None:
            # #872：信任执行态后，必须有兜底硬顶——否则真卡死的 peer 会被
            # 无限续期。Plan 显式配置或 STP_BARRIER_MAX_WAIT_SECONDS 仍优先，
            # 0/负值显式表示不设上限（保留 #174 调试语义）。
            max_wait = _DEFAULT_BARRIER_MAX_WAIT_SECONDS
        renewal_count = 0
        coord = self._coordinator
        prh_id = self._plan_run_host_id
        assert coord is not None and prh_id is not None
        while True:
            if self._is_lock_lost() or self._canceled:
                self._barrier_failure_reason = "abort"
                return False
            # #117:peer 还在推进就续期——barrier 因为同伴"还在干活"而超时
            # 本身就是误判。只有所有 peer 都停滞才启动现有超时钟。
            if self._peers_are_progressing(coord):
                deadline = time.monotonic() + timeout
                renewal_count += 1
            now = time.monotonic()
            # #174: 绝对硬顶（如配置）与滑动窗取更早者。
            absolute_deadline = (
                entered_at + float(max_wait) if max_wait is not None else None
            )
            if absolute_deadline is not None:
                remaining = min(deadline, absolute_deadline) - now
            else:
                remaining = deadline - now
            if remaining <= 0:
                reason = "barrier_max_wait" if (
                    absolute_deadline is not None and now >= absolute_deadline
                ) else "barrier_timeout"
                logger.error(
                    "barrier_timeout run=%d prh=%s next=%s timeout=%.0fs "
                    "max_wait=%s elapsed=%.1fs renewals=%d reason=%s peers=%s",
                    self._run_id, prh_id, next_phase, timeout,
                    max_wait, now - entered_at, renewal_count, reason,
                    self._peer_state_snapshot(coord),
                )
                self._barrier_failure_reason = reason
                return False
            if coord.wait_barrier(prh_id, timeout=min(5.0, remaining)):
                logger.info(
                    "barrier_released run=%d prh=%s → %s",
                    self._run_id, prh_id, next_phase,
                )
                ok = not (self._is_lock_lost() or self._canceled)
                if not ok:
                    self._barrier_failure_reason = "abort"
                return ok

    def _peer_state_snapshot(self, coord) -> str:
        """#174: 硬顶/超时日志附 peer 状态快照，便于从现象反推等待原因。"""
        try:
            peers = coord.peers_of(self._run_id)
            parts = []
            for p in peers:
                parts.append(
                    f"{getattr(p, 'device_serial', '?')}:"
                    f"{getattr(p, 'execution_state', '?')}"
                )
            return ",".join(parts) or "(none)"
        except Exception:
            return "(snapshot failed)"
    def _maybe_preserve_manual_usbnet(self, phase: str, step: dict) -> bool:
        """Skip setup/teardown of a reused ``source='manual'`` ``usb_net`` session cleanly."""
        script_name = script_name_from_step(step)
        net_sess = getattr(self, "_network_session", None)
        is_manual_usbnet = (
            isinstance(net_sess, dict)
            and net_sess.get("resource_type") == "usb_net"
            and net_sess.get("source") == "manual"
        )
        if not is_manual_usbnet:
            return False
        should_skip = (
            phase == "init" and script_name == "setup_network" and bool(net_sess.get("reused_manual"))
        ) or (phase == "teardown" and script_name == "teardown_network")
        if not should_skip:
            return False
        if getattr(self, "_footprint_families", None) is None:
            self._footprint_families = set()
        if getattr(self, "_disarm_results", None) is None:
            self._disarm_results = {}
        skip_reason = "reused_manual_usb_net" if phase == "init" else "preserve_manual_usb_net"
        step_id = step.get("step_id", "unknown")
        if bool(step.get("trace", True)):
            self._report_step_trace_mq(
                step_id,
                phase,
                "COMPLETED",
                "SKIPPED",
                output=skip_reason,
            )
        return True

    def _run_step_with_permit(
        self,
        phase: str,
        step: dict,
        *,
        suppress_success_trace: bool = False,
    ) -> bool:
        """ADR-0026 Step 5b: wrap step execution with OperationScheduler permit.

        Sets WAITING_EXECUTION_SLOT while waiting for the permit, EXECUTING_STEP
        (or EXECUTING_DISARM for teardown disarm steps) after grant, and releases
        the permit in finally. Step timeout is measured from the moment the
        permit is granted (not from the wait start).

        #3723 §3.2.1: for ``teardown``, do not abandon the wait on ``_canceled``
        or lease-lost; keep waiting up to the step wall clock. ``SchedulerShutdown``
        still returns immediately and records ``incomplete``.
        """
        if self._maybe_preserve_manual_usbnet(phase, step):
            return True
        scheduler = getattr(self, "_scheduler", None)
        if scheduler is None:
            self._last_step_error = "operation_scheduler_required"
            return False
        device_id = self._device_id
        if device_id is None:
            return self._run_step_with_retry(
                phase,
                step,
                suppress_success_trace=suppress_success_trace,
            )
        from .operation_scheduler import (
            PermitCancelled,
            PermitDenied,
            PermitWaitTimeout,
            SchedulerShutdown,
        )

        # Footprint set is prepared here but only noted at STARTED (#3723 §3.2.1 R3).
        footprint = getattr(self, "_footprint_families", None)
        if footprint is None:
            self._footprint_families = set()
            footprint = self._footprint_families
        if not hasattr(self, "_disarm_results") or self._disarm_results is None:
            self._disarm_results = {}

        script_name = script_name_from_step(step)
        step_ver = step_version_of(step)
        disarm_step = (
            phase == "teardown"
            and is_disarm_script(
                script_name,
                footprint_families=footprint,
                version=step_ver,
                onboarded=ONBOARDED,
            )
        )

        # R2: disabled → SKIPPED before permit / lease probe / EXECUTING_DISARM.
        if step.get("enabled") is False:
            skipped = self._execute_step(
                phase,
                step,
                suppress_success_trace=suppress_success_trace,
                disarm_step=disarm_step,
            )
            if disarm_step:
                self._last_step_error = "not_executed:step_disabled"
                self._record_disarm_for_step(
                    step,
                    started=False,
                    skipped=True,
                    error_message=skipped.skip_reason or "step disabled",
                )
            return bool(skipped.success)

        # Teardown permit wait budget = step wall clock (None = unbounded).
        # Deadline is fixed at step entry; repeated cancel must not reset it (R1).
        tail = getattr(self, "_disarm_tail", None) if phase == "teardown" else None
        if tail is not None and disarm_step:
            self._publish_disarm_phase(step, "queue")
        wall = _resolve_step_wall_clock(step) if phase == "teardown" else None
        legacy_wait_deadline = time.monotonic() + wall if wall is not None else None
        wait_deadline = (
            (time.monotonic() + wall) if (phase == "teardown" and wall is not None) else None
        )
        if tail is not None:
            wait_deadline = min(time.monotonic() + tail["queue_remaining"], tail["deadline"])
        queue_started = time.monotonic()
        if tail is not None:
            tail["queue_started_monotonic"] = queue_started

        class _PermitWaitStop(Exception):
            """Internal signal from on_poll to stop waiting without popping before abort."""

        def _poll_wait_guard() -> None:
            nonlocal tail, wait_deadline
            if tail is not None:
                self._refresh_disarm_guard()
                tail = self._disarm_tail
                wait_deadline = (
                    min(wait_deadline, tail["deadline"])
                    if tail is not None
                    else legacy_wait_deadline
                )
                if disarm_step:
                    self._publish_disarm_phase(step, "queue")
            if wait_deadline is not None and (wait_deadline - time.monotonic()) <= 0:
                self._last_step_error = "incomplete:permit_wait_exhausted"
                if disarm_step:
                    self._record_disarm_for_step(
                        step,
                        started=False,
                        incomplete=True,
                    )
                raise _PermitWaitStop()
            if phase == "teardown":
                return
            if self._is_lock_lost() or (
                self._canceled
                and not self._is_ordinary_abort_drain_step(
                    phase, step, include_return_check=True
                )
            ):
                raise _PermitWaitStop()
            if self._is_aborted is not None and self._is_aborted():
                if self._atomic_drain_active():
                    return
                raise _PermitWaitStop()

        held_flash_permit = (
            getattr(self, "_flash_lane_hold_permit", None)
            if (phase == "init" and getattr(self, "_flash_lane_hold_active", False))
            else None
        )
        reused_permit = held_flash_permit is not None
        if not reused_permit:
            self._update_execution_state("WAITING_EXECUTION_SLOT")
        permit = held_flash_permit
        supports_on_poll = getattr(scheduler, "_supports_on_poll", False) is True
        try:
            if reused_permit:
                # 同一刷机临界后继窗口内复用已持 permit：仍须复核租约/中止门控（ADR-0069 D3.2）。
                if (
                    self._is_lock_lost()
                    or (self._canceled and not self._atomic_drain_active())
                    or (
                        self._is_aborted is not None
                        and self._is_aborted()
                        and not self._atomic_drain_active()
                    )
                ):
                    return False
            else:
                while True:
                    try:
                        _poll_wait_guard()
                        if supports_on_poll:
                            wait_timeout = (
                                max(0.05, wait_deadline - time.monotonic())
                                if wait_deadline is not None
                                else None
                            )
                            poll_slice = (
                                min(5.0, wait_timeout)
                                if wait_timeout is not None
                                else 5.0
                            )
                            permit = scheduler.acquire(
                                device_id,
                                timeout=wait_timeout,
                                poll_interval=poll_slice,
                                on_poll=_poll_wait_guard,
                            )
                        else:
                            acquire_timeout = 5.0
                            if wait_deadline is not None:
                                acquire_timeout = min(
                                    5.0, max(0.05, wait_deadline - time.monotonic())
                                )
                            permit = scheduler.acquire(device_id, timeout=acquire_timeout)
                        break
                    except _PermitWaitStop:
                        return False
                    except PermitWaitTimeout:
                        continue
                    except SchedulerShutdown as exc:
                        # R1: SchedulerShutdown alone ends immediately as incomplete.
                        self._canceled = True
                        if phase == "teardown" and disarm_step:
                            self._last_step_error = f"incomplete:{type(exc).__name__}"
                            self._record_disarm_for_step(
                                step,
                                started=False,
                                incomplete=True,
                            )
                        else:
                            logger.info(
                                "[Lifecycle] run=%s — SchedulerShutdown during permit wait, "
                                "stopping worker",
                                getattr(self, "_run_id", None),
                            )
                        return False
                    except PermitCancelled:
                        # R1: ordinary abort cancel → re-acquire under the original deadline.
                        if phase == "teardown" or self._atomic_drain_active():
                            continue
                        self._canceled = True
                        logger.info(
                            "[Lifecycle] run=%s — PermitCancelled during permit wait, "
                            "stopping worker",
                            getattr(self, "_run_id", None),
                        )
                        return False
                    except PermitDenied:
                        return False
                if (
                    phase == "init"
                    and getattr(self, "_flash_lane_hold_active", False)
                    and permit is not None
                ):
                    self._flash_lane_hold_permit = permit

            # §3.2.7 / §3.0.4: lease already lost → do not execute disarm.
            if tail is not None:
                tail["queue_remaining"] = max(0, tail["queue_remaining"] - (time.monotonic() - queue_started))
                tail.pop("queue_started_monotonic", None)
                self._refresh_disarm_guard()
                if time.monotonic() >= min(wait_deadline, tail["deadline"]):
                    self._last_step_error = "incomplete:permit_wait_exhausted"
                    if disarm_step:
                        self._record_disarm_for_step(step, started=False, incomplete=True)
                    return False
            # v1.7.13: the single-shot lease check precedes execute evidence.
            # M2 forbids waiting for phase acknowledgement, not this check.
            if phase == "teardown" and disarm_step and self._teardown_lease_lost():
                self._last_step_error = f"not_executed:{LEASE_LOST_REASON}"
                self._record_disarm_for_step(
                    step,
                    started=False,
                    lease_lost=True,
                )
                return False
            if phase == "init" and step.get("_return_check") and self._teardown_lease_lost():
                self._last_step_error = "not_executed:lease_lost"
                return False
            if tail is not None and disarm_step:
                self._publish_disarm_phase(step, "execute")

            exec_state = EXECUTING_DISARM if disarm_step else "EXECUTING_STEP"
            self._update_execution_state(exec_state)
            self._active_phase = phase
            try:
                ok = self._run_step_with_retry(
                    phase,
                    step,
                    suppress_success_trace=suppress_success_trace,
                    disarm_step=disarm_step,
                )
            finally:
                if getattr(self, "_active_phase", None) == phase:
                    # Only clear when no nested active process still owns it.
                    with self._process_lock:
                        if self._active_process is None:
                            self._active_phase = None
            return ok
        finally:
            keep_held = (
                phase == "init"
                and getattr(self, "_flash_lane_hold_active", False)
                and permit is not None
                and getattr(self, "_flash_lane_hold_permit", None) is permit
            )
            if permit is not None and not keep_held:
                permit.release()
                self._update_execution_state(
                    "PATROL_SLEEP" if phase == "patrol" else None
                )
            if disarm_step:
                # Clear finished disarm step evidence immediately so subsequent
                # non-disarm steps (e.g. powercycle_finish WAITING_EXECUTION_SLOT)
                # are not hijacked on /coordinator-heartbeat (#4222).
                coord = getattr(self, "_coordinator", None)
                if coord is not None:
                    coord.publish_disarm_evidence(self._run_id, None)

    def _run_step_with_retry(
        self,
        phase: str,
        step: dict,
        *,
        suppress_success_trace: bool = False,
        disarm_step: bool = False,
    ) -> bool:
        """Execute a step with retry logic. Returns True on success."""
        max_retry = step.get("retry", 0)
        self._last_step_error = ""
        for attempt in range(max_retry + 1):
            # R4: before each disarm start — attempt 0 honors the one-way flag
            # (post-acquire probe already ran); retries re-probe / honor flag so a
            # 409 discovered mid-attempt cannot start another disarm.
            if disarm_step:
                lease_lost = getattr(self, "_lease_lost_for_disarm", False)
                if not lease_lost and attempt > 0:
                    lease_lost = self._teardown_lease_lost()
                if lease_lost:
                    self._lease_lost_for_disarm = True
                    self._last_step_error = f"not_executed:{LEASE_LOST_REASON}"
                    self._record_disarm_for_step(
                        step,
                        started=False,
                        lease_lost=True,
                        preserve_prior_attempt=True,
                    )
                    return False
            result = self._execute_step(
                phase,
                step,
                retry_attempt=attempt,
                suppress_success_trace=suppress_success_trace,
                disarm_step=disarm_step,
            )
            # R2: SKIPPED is not an executed success — keep not_executed facts.
            if result.skipped:
                self._last_step_error = (
                    f"not_executed:{result.skip_reason or 'skipped'}"
                )
                if disarm_step:
                    self._record_disarm_for_step(
                        step,
                        started=False,
                        skipped=True,
                        error_message=result.skip_reason or "skipped",
                    )
                # ADR-0065 D5.1 / B5：atomic_group 内 skipped 无版本实证一律 FAILED。
                evidence = None
                if isinstance(result.metadata, dict):
                    evidence = result.metadata.get("delivery_evidence") or result.metadata
                if skipped_fails_atomic_delivery(
                    step, skipped=True, version_evidence=evidence,
                ):
                    self._last_step_error = "atomic_delivery_skipped"
                    self._atomic_delivery_failed = True
                    return False
                gate = getattr(self, "_critical_section", None)
                if gate is not None and step.get("atomic_group"):
                    gate.record_member_result(
                        step_key=step_identity(step),
                        success=bool(result.success),
                        script_version=str(step.get("version") or ""),
                        skipped=True,
                        skip_satisfies_delivery=step.get("skip_satisfies_delivery") is True,
                        delivery_evidence=evidence if isinstance(evidence, dict) else {},
                    )
                return bool(result.success)
            if result.success:
                self._last_step_error = ""
                if (
                    phase == "patrol"
                    and isinstance(result.metadata, dict)
                    and result.metadata.get("patrol_complete") is True
                ):
                    self._patrol_early_complete = True
                if disarm_step:
                    self._record_disarm_for_step(
                        step,
                        started=True,
                        success=True,
                        exit_code=result.exit_code,
                        output=result.output,
                    )
                gate = getattr(self, "_critical_section", None)
                if gate is not None and step.get("atomic_group"):
                    gate.record_member_result(
                        step_key=step_identity(step),
                        success=True,
                        script_version=str(step.get("version") or ""),
                        skipped=False,
                        skip_satisfies_delivery=step.get("skip_satisfies_delivery") is True,
                    )
                return True
            self._last_step_error = (
                result.error_message
                or (result.output or "")[:2000]
                or ""
            )
            if (
                phase == "patrol"
                and isinstance(result.metadata, dict)
                and result.metadata.get("patrol_fail") is True
            ):
                self._patrol_early_fail = (
                    self._last_step_error or "patrol step reported terminal failure"
                )
                return False
            if disarm_step:
                self._record_disarm_for_step(
                    step,
                    started=True,
                    success=False,
                    exit_code=result.exit_code,
                    output=result.output,
                    error_message=result.error_message,
                )
            # #3723 §3.2.1/2: teardown must not abandon on ordinary cancel.
            # Confirmed lease loss is checked again at the next attempt boundary.
            if phase != "teardown" and (
                self._is_lock_lost()
                or (
                    self._canceled
                    and not self._is_ordinary_abort_drain_step(
                        phase, step, include_return_check=True
                    )
                )
            ):
                return False
            if attempt < max_retry:
                sleep_remaining = 5.0 * (attempt + 1)
                while sleep_remaining > 0:
                    chunk = min(0.5, sleep_remaining)
                    time.sleep(chunk)
                    sleep_remaining -= chunk
                    if disarm_step and (
                        getattr(self, "_lease_lost_for_disarm", False)
                        or self._teardown_lease_lost()
                    ):
                        self._lease_lost_for_disarm = True
                        self._last_step_error = f"not_executed:{LEASE_LOST_REASON}"
                        self._record_disarm_for_step(
                            step,
                            started=False,
                            lease_lost=True,
                            preserve_prior_attempt=True,
                        )
                        return False
                    if phase != "teardown" and (
                        self._is_lock_lost()
                        or (
                            self._canceled
                            and not self._is_ordinary_abort_drain_step(
                                phase, step, include_return_check=True
                            )
                        )
                    ):
                        return False
        return False

    def _execute_step(
        self,
        phase: str,
        step: dict,
        *,
        suppress_success_trace: bool = False,
        retry_attempt: int = 0,
        disarm_step: bool = False,
    ) -> StepResult:
        """Execute a single lifecycle step. Reports STARTED/COMPLETED/FAILED via MQ.



        ADR-0022: when ``suppress_success_trace=True`` (used for patrol stage

        success-path), the STARTED + COMPLETED traces are skipped to avoid

        per-cycle volume blow-up. Failure / SKIPPED traces are retained for
        ordinary steps; synthetic init checks are aggregated by their caller.

        """
        step_id = step.get("step_id", "unknown")
        # #3723 v1.7.18.7: init checks report one aggregate trace outside
        # their probe/disarm executions. Keep action logging unchanged.
        trace_step = not (phase == "init" and step.get("_return_check"))
        action = step.get("action", "")
        params = step.get("params", {})
        timeout = step.get("timeout_seconds", step.get("timeout", 300))
        if phase == "teardown" and getattr(self, "_disarm_tail", None) is not None:
            tail = self._disarm_tail
            key = str(step.get("step_id") or script_name_from_step(step))
            self._refresh_disarm_guard()
            if self._disarm_tail is None:
                tail = None
        if phase == "teardown" and getattr(self, "_disarm_tail", None) is not None:
            budget, _ = disarm_execution_budget(step)
            deadlines = tail.setdefault("step_deadlines", {})
            deadlines.setdefault(key, min(time.monotonic() + budget, tail["deadline"]))
            remaining = min(deadlines[key], tail["deadline"]) - time.monotonic()
            if remaining <= 0:
                return StepResult(success=False, exit_code=124, error_message="disarm_budget_exhausted")
            step = {**step, "timeout_seconds": remaining}
            timeout = remaining
        self._active_phase = phase

        if step.get("enabled") is False:
            result = StepResult(success=True, skipped=True, skip_reason="step disabled")
            # Ordinary SKIPPED steps remain meaningful even in patrol.
            # R3: disabled never establishes footprint (checked before STARTED).
            if trace_step:
                self._report_step_trace_mq(
                    step_id,
                    phase,
                    "COMPLETED",
                    "SKIPPED",
                    output=result.skip_reason,
                    retry_attempt=retry_attempt,
                )
            return result

        # ADR-0063 D5 第 3 条（复核 #3915 P1）& #4222：紧挨 STARTED 边界判断——许可交接、状态写入之后
        # 已知丢租约或已取消时不得启动推迟残留检查的刷机/预检步骤（不发 STARTED、计数保持 0，本 job 不承担 teardown）。
        # #4206 U10 / C14：ordinary abort 进入 atomic_drain 时，同组剩余成员（含 oobe_skip）
        # 必须豁免——否则误判 not_executed:lease_lost，atomic_group_completed 无法置位。
        if phase == "init" and is_deferred_flash_step(step) and (self._is_lock_lost() or self._canceled):
            if not self._is_ordinary_abort_drain_step(
                phase, step, include_return_check=False
            ):
                self._last_step_error = "not_executed:lease_lost"
                return StepResult(success=False, exit_code=1, error_message="not_executed:lease_lost")

        if trace_step and not suppress_success_trace:
            self._report_step_trace_mq(
                step_id, phase, "STARTED", "RUNNING",
                retry_attempt=retry_attempt,
            )

        # R3: footprint at STARTED boundary after permit + enabled check.
        if phase == "init":
            note_footprint_started(self._footprint_families, step)
            # ADR-0063 D5 第 3 条 & #4222：推迟检查的刷机作业按是否实际启动设备侧步骤决定 teardown 归属；
            # flash_preflight 为纯宿主预检，不触碰设备，不计入设备动作。
            if action != FLASH_PREFLIGHT_ACTION:
                self._init_steps_started = getattr(self, "_init_steps_started", 0) + 1

        log_file = None
        if self._log_dir:
            import re

            safe = re.sub(r"[^\w\-]", "_", step_id)
            log_file = os.path.join(self._log_dir, f"{phase}_{safe}.log")

        ctx = StepContext(
            adb=self._adb,
            serial=self._serial,
            params=params,
            run_id=self._run_id,
            step_id=0,
            logger=self._make_mq_logger(step_id, log_file),
            shared=self._shared,
            local_db=self._local_db,
            log_dir=self._log_dir or "",
            adb_path=self._adb_path or "",
            nfs_root=self._nfs_root or "",
            phase=phase,
        )

        try:
            action_fn = self._resolve_action(action, step)
            seg_rt = getattr(self, "_segment_runtime", None)
            seg_slot = seg_rt.slot_for_step(step) if seg_rt is not None else None
            if action_fn is None:
                result = StepResult(
                    success=False,
                    exit_code=1,
                    error_message=f"Unsupported action: {action}; only script:<name> is supported",
                )
            else:
                if seg_rt is not None and seg_slot is not None and phase == "init":
                    seg_rt.before_device_action(
                        slot_key=seg_slot,
                        step_id=step_id,
                        action_id=f"{phase}:{step_id}",
                        action_payload={"action": action, "params": params},
                    )
                result = self._run_with_timeout(action_fn, ctx, timeout)
                if seg_rt is not None and seg_slot is not None:
                    ev_payload = (
                        result.metadata.get("segment_evidence")
                        if isinstance(result.metadata, dict)
                        else None
                    )
                    if phase == "init":
                        seg_rt.after_device_action(
                            slot_key=seg_slot,
                            step_id=step_id,
                            action_id=f"{phase}:{step_id}",
                            success=result.success,
                            evidence=ev_payload if isinstance(ev_payload, dict) else None,
                            source_ref={
                                "step_id": step_id,
                                "script_version": step.get("version"),
                            },
                        )
                    elif isinstance(ev_payload, dict):
                        seg_rt.emit_observation(
                            slot_key=seg_slot,
                            stage=phase,
                            step_id=step_id,
                            event_type="COMPLETED" if result.success else "FAILED",
                            evidence_kind=str(
                                ev_payload.get("evidence_kind")
                                or (
                                    "specialty_finish"
                                    if phase == "teardown"
                                    else "patrol_observation"
                                )
                            ),
                            source_ref=ev_payload.get("source_ref")
                            or {
                                "step_id": step_id,
                                "script_version": step.get("version"),
                            },
                            evidence=ev_payload.get("evidence") or ev_payload,
                            is_pure_progress=bool(ev_payload.get("is_pure_progress")),
                        )
        except Exception as e:
            result = StepResult(success=False, exit_code=1, error_message=str(e))

        event_type = "COMPLETED" if result.success else "FAILED"
        status = "SKIPPED" if result.success and result.skipped else (
            "COMPLETED" if result.success else "FAILED"
        )

        # ADR-0022 patrol suppression is separate from init-check aggregation.
        skip_completion_trace = (
            suppress_success_trace
            and result.success
            and not result.skipped  # SKIPPED still traces (rare, meaningful)
        )
        if trace_step and not skip_completion_trace:
            self._report_step_trace_mq(
                step_id,
                phase,
                event_type,
                status,
                output=result.skip_reason if result.skipped else (result.output or None),
                error_message=result.error_message if not result.success else None,
                exit_code=result.exit_code,
                metadata=result.metadata or None,
                retry_attempt=retry_attempt,
            )

        # Store metrics in shared context (mirrors legacy _execute_step behavior)
        if result.metrics:
            self._shared[step_id] = result.metrics

        self._last_step_result = result
        return result

    def _resolve_action(self, action: str, step: dict) -> Optional[Callable]:
        """Resolve supported lifecycle actions."""
        if action.startswith("script:"):
            return lambda ctx: self._run_script_action(ctx, step)

        return None

    def _run_script_action(self, ctx: StepContext, step: dict) -> StepResult:
        """Execute a script:<name> action through ScriptRegistry metadata."""
        if self._script_registry is None:
            return StepResult(
                success=False,
                exit_code=1,
                error_message="ScriptRegistry not available — cannot execute script: action",
            )

        action = step.get("action", "")
        name = action.split(":", 1)[1]
        version = step.get("version", "")

        try:
            entry = self._script_registry.resolve(name, version)
        except Exception as exc:
            return StepResult(success=False, exit_code=1, error_message=str(exc))

        # ADR-0051 D4：DB 权威（entry.package_sha256）→ 包身份 → 本机 tools_cache；
        # 开关关 / 无包 sha / 拉取失败 → 回退 nfs_path（strict 模式下失败即步骤失败）。
        try:
            resolved = resolve_script_path(entry)
        except PackageUnavailable as exc:
            return StepResult(success=False, exit_code=2, error_message=f"script package unavailable: {exc}")
        script_path = resolved.path

        runners = {
            "python": [sys.executable, script_path],
            "shell": ["bash", script_path],
        }
        cmd = runners.get(entry.script_type)
        if cmd is None:
            return StepResult(
                success=False,
                exit_code=1,
                error_message=f"Unsupported script_type: {entry.script_type}",
            )

        env = os.environ.copy()
        env.update({
            "STP_DEVICE_SERIAL": ctx.serial,
            "STP_ADB_PATH": ctx.adb_path or self._adb_path or "",
            "STP_LOG_DIR": ctx.log_dir or "",
            "STP_STEP_PARAMS": json.dumps(ctx.params or {}, ensure_ascii=False),
            "STP_NFS_ROOT": ctx.nfs_root or self._nfs_root or "",
            "STP_JOB_ID": str(ctx.job_id),
            "STP_SHARED_METRICS": json.dumps(self._shared, ensure_ascii=False),
        })
        # Published MTBF/Sleep/PowerCycle/GPU scripts use this historical name
        # for distribution/config/results. Only the child sees the control root;
        # Agent upload/spill/scan keep STP_AEE_NFS_ROOT as the log root.
        if (os.getenv("STP_CONTROL_PLANE_STORAGE_ROOT") or "").strip():
            env["STP_AEE_NFS_ROOT"] = os.environ["STP_CONTROL_PLANE_STORAGE_ROOT"].strip()
        device_id = getattr(self, "_device_id", None)
        if device_id is not None:
            env["STP_DEVICE_ID"] = str(device_id)
        host_id = getattr(self, "_host_id", None)
        if host_id:
            env["STP_HOST_ID"] = host_id
        api_url = getattr(self, "_api_url", None)
        if api_url:
            env["STP_API_URL"] = str(api_url)
        network_session = getattr(self, "_network_session", None)
        if (
            network_session is not None
            and not bool(step.get("_return_check"))
            and name in ("setup_network", "teardown_network")
        ):
            env["STP_NETWORK_SESSION"] = json.dumps(network_session, ensure_ascii=False)
        if self._local_db is not None:
            db_path = getattr(self._local_db, "_db_path", None)
            if db_path:
                env["STP_AGENT_STATE_DB"] = str(db_path)
        try:
            from .config import BASE_DIR
            env["STP_AGENT_INSTALL_DIR"] = str(BASE_DIR)
        except Exception:
            pass
        # ADR-0051 D4：agent 目录 = 本模块所在目录（部署态 <install>/agent、开发态
        # backend/agent），不再由 nfs_path 的 parents[3] 推导——包路径深度不同，推导会算错。
        # ADR-0064 D2：双路径 PYTHONPATH——<agent_dir> 保 `from config import …`，
        # 父目录保 `from agent.firmware_cache import …`（部署态 <install>、开发态 backend/）。
        agent_dir = Path(__file__).resolve().parent
        agent_parent = str(agent_dir.parent)
        agent_dir_s = str(agent_dir)
        existing_py_path = env.get("PYTHONPATH", "")
        dual_prefix = f"{agent_dir_s}{os.pathsep}{agent_parent}"
        env["PYTHONPATH"] = (
            dual_prefix
            if not existing_py_path
            else f"{dual_prefix}{os.pathsep}{existing_py_path}"
        )
        env["STP_SCRIPT_SOURCE"] = resolved.source
        # ADR-0051 v1.7 D7：脚本包声明的工具依赖（capabilities.json requires_tools）——核验拉取后
        # 把工具包根注入本步 env；在引擎自有键之后写，且声明侧禁止覆写这些键（tool_requirements）。
        tool_error = inject_required_tools(Path(resolved.cwd), env)
        if tool_error:
            return StepResult(success=False, exit_code=2, error_message=tool_error)

        # ADR-0065 / U5：声明 critical_section_guard 或 atomic_group 步骤经 UDS 等待 grant。
        timeout_seconds = _resolve_step_wall_clock(step)
        if ctx.phase == "teardown" and getattr(self, "_disarm_tail", None) is not None:
            self._refresh_disarm_guard()
            remaining = self._current_disarm_deadline(step) - time.monotonic()
            if remaining <= 0:
                return StepResult(success=False, exit_code=124, error_message="disarm_budget_exhausted")
            if self._disarm_tail is not None:
                timeout_seconds = remaining

        cs_sock: Optional[str] = None
        gate = getattr(self, "_critical_section", None)
        wants_cs = False
        if gate is not None and resolved.cwd:
            try:
                caps_doc = _load_capabilities_doc(Path(resolved.cwd))
            except Exception:
                caps_doc = None
            if isinstance(caps_doc, dict):
                caps_list = caps_doc.get("capabilities")
                wants_cs = (
                    caps_doc.get("critical_section_guard") is True
                    or (
                        isinstance(caps_list, list)
                        and "critical_section_guard" in caps_list
                    )
                )
        step_in_atomic = bool(step.get("atomic_group"))
        negotiated = bool(getattr(self, "_atomic_commit_negotiated", False))
        if (wants_cs or step_in_atomic) and gate is not None and negotiated:
            gate.mark_step_started()
            if not gate.frozen_members():
                frozen = getattr(self, "_atomic_group_frozen", None)
                if frozen:
                    gate.set_frozen_members(list(frozen))
            plan_step_key = step_identity(step)
            # C15.1：把 plan step_key 注入子进程 env，供 enter 帧精确归属冻结成员；
            # 同时把引擎权威 step_key 绑到 gate，避免脚本硬编码族名导致控制面回退索引 0。
            if plan_step_key:
                env[ENV_CRITICAL_SECTION_STEP_KEY] = plan_step_key
                self._bind_critical_section_step_key(gate, plan_step_key)
            try:
                cs_sock = gate.start_ipc_server(
                    sock_dir=ctx.log_dir or None,
                )
                # §8 / B2: SOCK + REQUIRED together when Job negotiated atomic_commit.
                env[ENV_CRITICAL_SECTION_SOCK] = cs_sock
                env[ENV_CRITICAL_SECTION_REQUIRED] = "1"
            except OSError as exc:
                logger.warning(
                    "critical_section_ipc_bind_failed job=%s: %s", self._run_id, exc,
                )
                return StepResult(success=False, exit_code=1, error_message="critical_section_ipc_bind_failed")

        stall_seconds = _resolve_step_stall_seconds(step)
        # 2026-08-31：运行日志唯一副本（SSD logs/runs/{job_id}/）——
        # 脚本 stdout/stderr 全量落盘（含 PROGRESS），与 ctx.log_dir 对齐。
        log_paths = None
        if ctx.log_dir:
            import re as _re

            safe = _re.sub(r"[^\w\-]", "_", str(step.get("step_key") or name))
            out_path = os.path.join(ctx.log_dir, f"{ctx.phase}_{safe}.out.log")
            err_path = os.path.join(ctx.log_dir, f"{ctx.phase}_{safe}.err.log")
            log_paths = (out_path, err_path)
        proc = None
        guards = ExitStack()
        try:
            options = _popen_isolation_kwargs()
            if name == "powercycle_adb_finish" and ctx.phase == "teardown":
                options.update(guards.enter_context(finish_guard(self, ctx, env)))
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=resolved.cwd or None,
                **options,
            )
            # #1003：组身份必须在任何 wait/poll 之前留存 —— 父被回收后
            # os.getpgid 就查不到了，而残留子孙仍要按组收敛。
            _remember_process_group(proc)
            # B6: force=true blocks new teardown launches; ordinary cancel still
            # allows in-flight teardown to register (ADR-0061).
            allow_teardown = (
                ctx.phase == "teardown"
                and not getattr(self, "_force_abort", False)
                and not getattr(self, "_teardown_blocked", False)
            )
            self._set_active_process(
                proc,
                allow_after_cancel=allow_teardown,
                script_path=script_path,
                script_name=name,
                phase=ctx.phase,
            )
            try:
                _progress_state = (
                    EXECUTING_DISARM
                    if (
                        ctx.phase == "teardown"
                        and is_disarm_script(
                            name or "",
                            footprint_families=self._footprint_families,
                            version=version,
                            onboarded=ONBOARDED,
                        )
                    )
                    else "EXECUTING_STEP"
                )

                def _on_progress_seq(seq: Optional[int]) -> None:
                    if _progress_state == EXECUTING_DISARM:
                        self._publish_disarm_phase(step, "execute", progress=True)
                    gate_ref = getattr(self, "_critical_section", None)
                    if gate_ref is not None and gate_ref.granted:
                        gate_ref.note_progress(seq)

                # ADR-0065 D4.22 / B7：已 grant（或泵启动后才 grant）的临界区不得被
                # 步骤墙钟/停滞钟独立误杀；与 D_atomic 协同。stall=0 会立即超时，
                # 保护态必须传 None 关闭停滞钟。
                absolute_deadline = None
                wall_clock = timeout_seconds
                if ctx.phase == "teardown" and getattr(self, "_disarm_tail", None) is not None:
                    absolute_deadline = (lambda: self._current_disarm_deadline(step))
                elif gate is not None and negotiated and (wants_cs or step_in_atomic):
                    step_deadline = (
                        time.monotonic() + timeout_seconds
                        if timeout_seconds is not None else float("inf")
                    )

                    def _atomic_deadline() -> float:
                        deadline = gate.protection_deadline()
                        return deadline if deadline is not None else step_deadline

                    absolute_deadline = _atomic_deadline
                    wall_clock = None
                    stall_seconds = None

                outcome = _pump_process(
                    proc,
                    wall_clock=wall_clock,
                    stall_seconds=stall_seconds,
                    # 每收到一个 PROGRESS 戳就刷 last_progress_at，供 #117 的
                    # progress-aware barrier 判断同 host 的 peer 是否还在推进。
                    # 解除步骤改报 EXECUTING_DISARM（#3723 §3.2.6 / §3.0.5）。
                    on_progress=lambda: self._update_execution_state(_progress_state),
                    on_progress_seq=_on_progress_seq,
                    absolute_deadline=absolute_deadline,
                    log_paths=log_paths,
                    terminate_grace_seconds=_script_terminate_grace_seconds(name),
                )
                if outcome.reason is not None:
                    combined_output = "\n".join(
                        part for part in (outcome.stdout.strip(), outcome.stderr.strip()) if part
                    )
                    if outcome.reason == "stall":
                        stall_label = (
                            f"{stall_seconds:g}" if stall_seconds is not None else "?"
                        )
                        message = (
                            f"script stalled after {stall_label}s of no progress "
                            f"(elapsed {outcome.elapsed:.0f}s; step-level stall_seconds)"
                        )
                    else:
                        wall_label = (
                            "D_atomic" if gate is not None and gate.granted and cs_sock is not None
                            else f"{timeout_seconds:g}" if timeout_seconds is not None
                            else "unknown"
                        )
                        message = f"script timeout after {wall_label}s"
                    return StepResult(
                        success=False,
                        exit_code=(
                            _EXIT_STALL_TIMEOUT
                            if outcome.reason == "stall"
                            else _EXIT_WALL_CLOCK_TIMEOUT
                        ),
                        error_message=message,
                        output=_truncate_step_output(combined_output),
                        metadata={"timeout_kind": outcome.reason},
                    )
                stdout, stderr = outcome.stdout, outcome.stderr
            finally:
                self._clear_active_process(proc)
        except Exception as exc:
            return StepResult(success=False, exit_code=1, error_message=str(exc))
        finally:
            guards.close()
            if gate is not None and cs_sock is not None:
                gate.stop_ipc_server(script_exited=proc is not None and proc.poll() is not None)
        stdout = stdout or ""
        stderr = stderr or ""
        combined_output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)

        payload = {}
        clean_stdout = stdout.strip()
        if clean_stdout:
            try:
                payload = json.loads(clean_stdout)
            except json.JSONDecodeError:
                payload = {}

        if proc.returncode != 0:
            err_msg = (stderr or stdout or "")[:2000]
            meta: dict[str, Any] = {}
            if isinstance(payload, dict):
                if payload.get("error_message") or payload.get("error"):
                    err_msg = str(payload.get("error_message") or payload.get("error"))[:2000]
                if payload.get("patrol_fail") is True:
                    meta["patrol_fail"] = True
            return StepResult(
                success=False,
                exit_code=proc.returncode,
                error_message=err_msg,
                output=_truncate_step_output(combined_output),
                metrics=payload.get("metrics", {}) or {} if isinstance(payload, dict) else {},
                metadata=meta,
            )

        # Scripts that print {"success": false} but forget sys.exit(1) must
        # still fail the step — otherwise init continues past real errors.
        if isinstance(payload, dict) and payload.get("success") is False:
            err = payload.get("error_message") or payload.get("error") or "script reported success=false"
            meta = {"patrol_fail": True} if payload.get("patrol_fail") is True else {}
            return StepResult(
                success=False,
                exit_code=proc.returncode if proc.returncode != 0 else 1,
                error_message=str(err)[:2000],
                output=_truncate_step_output(combined_output),
                metrics=payload.get("metrics", {}) or {},
                metadata=meta,
            )
        meta = (
            {"patrol_complete": True}
            if isinstance(payload, dict) and payload.get("patrol_complete") is True
            else {}
        )
        return StepResult(
            success=True,
            metrics=payload.get("metrics", {}) if isinstance(payload, dict) else {},
            skipped=bool(payload.get("skipped")) if isinstance(payload, dict) else False,
            skip_reason=payload.get("skip_reason", "") if isinstance(payload, dict) else "",
            output=_truncate_step_output(combined_output),
            metadata=meta,
        )

    # ------------------------------------------------------------------
    # MQ reporting helpers
    # ------------------------------------------------------------------

    def _report_step_trace_mq(
        self,
        step_id: str,
        stage: str,
        event_type: str,
        status: str,
        output: Optional[str] = None,
        error_message: Optional[str] = None,
        exit_code: Optional[int] = None,
        metadata: Optional[dict] = None,
        retry_attempt: int = 0,
    ) -> None:
        """Send step_trace via MQ (local_db → StepTraceUploader HTTP batch)."""
        if self._mq and self._mq.connected:
            cycle_index = self._patrol_cycle_index if stage == "patrol" else 0
            trace_key = (
                f"{self._run_id}\0{self._fencing_token}\0{stage}\0{step_id}\0"
                f"{event_type}\0retry={retry_attempt}\0cycle={cycle_index}"
            )
            trace_event_id = hashlib.sha256(
                trace_key.encode("utf-8")
            ).hexdigest()
            self._mq.send_step_trace(
                job_id=self._run_id,
                step_id=step_id,
                stage=stage,
                event_type=event_type,
                status=status,
                output=output,
                error_message=error_message,
                exit_code=exit_code,
                metadata=metadata,
                fencing_token=self._fencing_token,
                trace_event_id=trace_event_id,
            )

    def _report_job_status_mq(self, status: str, reason: str = "") -> None:
        """Send job_status event via MQ."""
        if self._mq and self._mq.connected:
            self._mq.send_job_status(self._run_id, status, reason)

    def _make_mq_logger(self, step_id: str, log_file: Optional[str] = None):
        """Create a logger that writes to MQ and a local file."""
        return _MQStepLogger(
            mq_producer=self._mq,
            run_id=self._run_id,
            step_id_str=step_id,
            log_file=log_file,
        )

    # ==================================================================
    # Lifecycle execution (init → patrol loop → teardown)
    # ==================================================================

    def _execute_lifecycle(self, pipeline_def: dict) -> StepResult:
        """Execute a lifecycle pipeline: init → patrol_loop → teardown (best-effort).



        The lifecycle key contains direct script step lists for init and

        teardown, and an optional patrol object with interval_seconds + steps.

        Patrol runs in a loop until a termination condition is met. Teardown

        always runs via try/finally.



        All exit paths flow through a single post-finally block that handles

        terminal MQ status, log archiving, and final StepResult construction.

        """
        lifecycle = pipeline_def["lifecycle"]
        timeout_seconds = lifecycle.get("timeout_seconds", 0)
        # Plan 级 barrier 超时（#117）。必须在进 init 之前取好：等待方在
        # _await_phase_barrier 里已经拿不到 lifecycle。
        self._barrier_timeout_seconds = lifecycle.get("barrier_timeout_seconds")
        # #174: barrier 绝对硬顶（从首次进入等待起算；None = 不设上限）。
        self._barrier_max_wait_seconds = lifecycle.get("barrier_max_wait_seconds")
        init_def = lifecycle["init"]
        patrol_def = lifecycle.get("patrol")
        teardown_def = lifecycle["teardown"]

        # Replace {log_dir} / {run_id} placeholders in all sub-pipelines
        if self._log_dir:
            raw = json.dumps(lifecycle)
            raw = raw.replace("{log_dir}", self._log_dir.replace("\\", "/"))
            raw = raw.replace("{run_id}", str(self._run_id))
            lifecycle = json.loads(raw)
            init_def = lifecycle["init"]
            patrol_def = lifecycle.get("patrol")
            teardown_def = lifecycle["teardown"]

        termination_reason = "completed"
        lifecycle_error = ""
        teardown_result = None
        self._atomic_delivery_failed = False

        # ADR-0065 D3.11 / B2：直接消费 U4b 派发的 step.atomic_group /
        # skip_satisfies_delivery，并展开真实逐专项 return_check。
        self._atomic_group_frozen = build_atomic_group_frozen(list(init_def or []))
        has_patrol = bool(patrol_def)
        has_static_atomic = any(
            isinstance(s, dict) and s.get("atomic_group")
            for s in (init_def or [])
        )
        # U4b strips atomic_* for non-negotiated Agents; presence ⇒ negotiated.
        self._atomic_commit_negotiated = bool(
            has_static_atomic and ATOMIC_COMMIT in AGENT_CAPABILITIES
        )
        gate = getattr(self, "_critical_section", None)
        if gate is not None and self._atomic_group_frozen:
            gate.set_frozen_members(list(self._atomic_group_frozen))

        teardown_resume = (
            self._teardown_resume
            if isinstance(getattr(self, "_teardown_resume", None), dict)
            else None
        )
        patrol_resume: Optional[dict] = None
        skip_init = teardown_resume is not None
        if not skip_init and self._patrol_cycle_resume and self._patrol_cycle_checkpoint is not None:
            patrol_resume = self._patrol_cycle_checkpoint
            skip_init = True

        # ADR-0068 / B14 U1: initialize segment evidence runtime & check recovery safety.
        if self._local_db is not None:
            self._segment_runtime = SegmentEvidenceRuntime(
                job_id=self._run_id,
                pipeline_def=pipeline_def,
                local_db=self._local_db,
                fencing_token=self._fencing_token,
                mq_producer=self._mq,
                segment_bindings=self._segment_bindings,
                server_watermarks=self._segment_watermarks,
                readback_fn=self._segment_readback_fn,
            )
            if skip_init and teardown_resume is None and self._segment_runtime.has_covered_segments:
                if not self._segment_runtime.can_skip_init():
                    skip_init = False
        else:
            self._segment_runtime = None

        return_checks_passed = skip_init
        if teardown_resume is not None:
            termination_reason = str(teardown_resume.get("termination_reason") or "timeout")
            lifecycle_error = str(teardown_resume.get("lifecycle_error") or "")
            for family in teardown_resume.get("footprint_families") or ():
                if isinstance(family, str) and family:
                    self._footprint_families.add(family)
            restored_disarm = teardown_resume.get("disarm_results")
            if isinstance(restored_disarm, dict):
                for family, entry in restored_disarm.items():
                    if (
                        isinstance(family, str)
                        and isinstance(entry, dict)
                        and family not in self._disarm_results
                    ):
                        self._disarm_results[family] = dict(entry)

        # R07-F08 (#1010): a checkpoint resume must not grant a fresh cruise
        # budget. When the persisted checkpoint carries the cruise time already
        # consumed, anchor the run in the past so the remaining budget after a
        # crash does not exceed what remained at the last successful cycle.
        cruise_elapsed: Optional[float] = None
        if timeout_seconds > 0 and patrol_resume is not None:
            stored_elapsed = patrol_resume.get("cruise_elapsed_seconds")
            if isinstance(stored_elapsed, (int, float)) and stored_elapsed > 0:
                cruise_elapsed = min(float(stored_elapsed), float(timeout_seconds))
        init_completed_at = (
            time.time() - cruise_elapsed
            if cruise_elapsed is not None
            else time.time()
        )

        patrol_steps = (
            patrol_def.get("steps")
            if isinstance(patrol_def, dict)
            else patrol_def
        )
        self._current_lifecycle_steps = [
            step
            for phase_steps in (init_def, patrol_steps, teardown_def)
            if isinstance(phase_steps, list)
            for step in phase_steps
            if isinstance(step, dict)
        ]
        try:
            # ── Phase 1: Init ──
            if teardown_resume is not None:
                logger.info(
                    "[Lifecycle] run=%d — skipping init and patrol (teardown resume reason=%s)",
                    self._run_id, termination_reason,
                )
                if (
                    self._coordinator is not None
                    and self._plan_run_host_id is not None
                ):
                    self._coordinator.advance_phase(
                        self._plan_run_host_id, "TEARDOWN",
                    )
            else:
                if skip_init:
                    logger.info(
                        "[Lifecycle] run=%d — skipping init (patrol checkpoint resume)",
                        self._run_id,
                    )
                    init_result = StepResult(success=True, exit_code=0)
                else:
                    if self._segment_runtime is not None:
                        seg_ok, seg_stop_reason = self._segment_runtime.prepare_before_init()
                        if not seg_ok:
                            init_result = StepResult(
                                success=False,
                                exit_code=1,
                                error_message=seg_stop_reason or "segment_recovery_uncertain",
                            )
                        else:
                            init_result = None
                    else:
                        init_result = None

                    if init_result is None:
                        self._report_job_status_mq("INIT_RUNNING")
                        logger.info("[Lifecycle] run=%d — executing init", self._run_id)

                        flash_hold_span = (
                            flash_lane_permit_hold_span(init_def)
                            if is_flash_lane_init(init_def)
                            else None
                        )
                        self._flash_lane_span = flash_hold_span
                        self._flash_lane_index_offset = 0
                        self._flash_lane_hold_active = False
                        self._flash_lane_hold_permit = None
                        try:
                            defer_prefix = deferred_flash_init_prefix_len(init_def)
                            if defer_prefix > 0:
                                # ADR-0063 D5 第 3 条 & #4222：vbus_cycle（关机无 ADB）与 adb_reboot 整机刷机
                                # （如设备卡死开机动画、sys.boot_completed 未就绪）在刷机前拿不到开机回读。
                                # 残留检查推迟到刷机前缀（[flash_firmware] 或 [flash_preflight, flash_firmware]）
                                # 成功之后、其余 init 步骤之前；刷机不建立任何专项足迹。
                                self._init_steps_started = 0
                                init_result = self._run_lifecycle_steps("init", init_def[:defer_prefix])
                                if init_result.success:
                                    # 检查期间 teardown 门保持关闭：检查返回失败或抛出异常时，
                                    # 由检查自己承担已尝试的解除（与先查后刷的路径一致）。
                                    init_result = self._check_init_returns()
                                    return_checks_passed = init_result.success
                                    if init_result.success:
                                        self._flash_lane_index_offset = defer_prefix
                                        init_result = self._run_lifecycle_steps("init", init_def[defer_prefix:])
                                else:
                                    # 刷机步骤实际启动过才由本 job 承担 teardown；启动前丢租约或仅宿主预检失败时没有本 job 的设备动作。
                                    return_checks_passed = self._init_steps_started > 0
                            else:
                                init_result = self._check_init_returns()
                                return_checks_passed = init_result.success
                                if init_result.success:
                                    init_result = self._run_lifecycle_steps("init", init_def)
                        finally:
                            self._release_flash_lane_hold_permit()
                            self._flash_lane_span = None
                            self._flash_lane_index_offset = 0

                    if init_result.success and self._segment_runtime is not None:
                        for slot_key in list(self._segment_runtime._covered_by_slot):
                            self._segment_runtime.mark_init_completed(slot_key)
                if not init_result.success:
                    # Distinguish lock_lost (abort) from genuine init failure
                    if init_result.error_message in ("device_lease_lost", "job_aborted"):
                        termination_reason = "abort"
                    elif init_result.error_message == "atomic_delivery_skipped":
                        termination_reason = "init_failure"
                    elif getattr(self, "_force_abort", False):
                        termination_reason = "abort"
                    else:
                        termination_reason = "init_failure"
                    lifecycle_error = f"lifecycle init failed: {init_result.error_message}"
                    logger.error("[Lifecycle] run=%d — init failed: %s", self._run_id, init_result.error_message)
                    # Still count toward INIT→PATROL barrier so peers are not
                    # stuck waiting for a job that will skip patrol.
                    self._arrive_phase_barrier("PATROL")
                    # 单设备 host 没有 barrier 同伴（_barrier_enabled() False），
                    # advance 只发生在 _await_phase_barrier——而 init 失败不经过它，
                    # 于是控制面 host 阶段永远停在 INIT（实测 9-6）。失败也要推进。
                    if (
                        self._coordinator is not None
                        and self._plan_run_host_id is not None
                        and not self._barrier_enabled()
                    ):
                        self._coordinator.advance_phase(
                            self._plan_run_host_id, "PATROL",
                        )
                    # Do NOT return here — fall through to finally for teardown,
                    # then to the unified exit block for MQ status + artifact.

                elif (
                    gate is not None
                    and gate.should_skip_patrol_after_atomic()
                    and has_static_atomic
                ):
                    # ADR-0065 D5.1：普通 abort 后 atomic_group 已闭环 → 跳过 patrol，
                    # 推进屏障；有足迹则 finally 切入 teardown_disarm。
                    # 纯原子交付（无 patrol）→ COMPLETED；混合 Plan → ABORTED。
                    gate.mark_atomic_group_completed(during_abort_drain=True)
                    if has_patrol:
                        termination_reason = "abort"
                        lifecycle_error = "atomic_commit_drain_skip_patrol"
                    else:
                        termination_reason = "completed"
                        lifecycle_error = "completed_during_abort_drain"
                    logger.info(
                        "[Lifecycle] run=%d — atomic_commit drain complete "
                        "has_patrol=%s reason=%s",
                        self._run_id, has_patrol, termination_reason,
                    )
                    self._arrive_phase_barrier("PATROL")
                    if (
                        self._coordinator is not None
                        and self._plan_run_host_id is not None
                        and not self._barrier_enabled()
                    ):
                        self._coordinator.advance_phase(
                            self._plan_run_host_id, "PATROL",
                        )

                elif patrol_def:
                    if gate is not None and gate.granted and has_static_atomic:
                        gate.mark_atomic_group_completed(during_abort_drain=False)
                    # ADR-0026: align all PlanRunHost devices before patrol so
                    # long-run waves share a common start (INIT→PATROL barrier).
                    # Patrol-checkpoint resume already passed this boundary — skip.
                    if skip_init:
                        if (
                            self._coordinator is not None
                            and self._plan_run_host_id is not None
                        ):
                            self._coordinator.advance_phase(
                                self._plan_run_host_id, "PATROL",
                            )
                        barrier_ok = True
                    else:
                        barrier_ok = self._await_phase_barrier("PATROL")
                    if not barrier_ok:
                        barrier_reason = getattr(
                            self, "_barrier_failure_reason", "barrier_timeout"
                        )
                        if barrier_reason in ("barrier_max_wait", "barrier_timeout"):
                            # #174 review: 超时是失败不是取消——终态必须 FAILED。
                            termination_reason = "barrier_timeout"
                            lifecycle_error = f"phase barrier failed: {barrier_reason}"
                        else:
                            termination_reason = "abort"
                            lifecycle_error = "phase barrier aborted or lease lost"
                        logger.error(
                            "[Lifecycle] run=%d — INIT→PATROL barrier failed reason=%s",
                            self._run_id, barrier_reason,
                        )
                    else:
                        # ── Phase 2: Patrol loop (only if init succeeded) ──
                        # ADR-0022: per-cycle aggregate via patrol_heartbeat_uploader,
                        # exponential backoff on consecutive failure, manual_action
                        # observation for runtime intervention.
                        termination_reason, lifecycle_error = self._run_patrol_loop(
                            patrol_def, timeout_seconds, init_completed_at=init_completed_at,
                            resume=patrol_resume,
                        )
                else:
                    # init 成功且无 patrol：纯原子/纯 init 自然完成。
                    if gate is not None and gate.granted and has_static_atomic:
                        gate.mark_atomic_group_completed(during_abort_drain=False)

        finally:
            # ── Phase 3: Teardown / disarm (best-effort) ──
            # ADR-0061 D3.4 / #3723 §3.2.3: manual_exit must still run disarm
            # (may skip collection-only steps when the family is ONBOARDED).
            try:
                if not self.patrol_fenced:
                    self._report_job_status_mq(
                        "TEARDOWN_RUNNING",
                        reason=f"termination_reason={termination_reason}",
                    )
                if getattr(self, "_force_abort", False) or getattr(self, "_teardown_blocked", False):
                    # B6: force=true blocks teardown launch after cancel.
                    teardown_result = StepResult(
                        success=True, metadata={"teardown_status": "SKIPPED"},
                    )
                elif not return_checks_passed:
                    # The init return check failed (or, for a vbus flash job, the
                    # deferred check failed after the flash). The precheck owns its
                    # attempted disarm; starting this job's teardown would be a new action.
                    teardown_result = StepResult(success=True, metadata={"teardown_status": "SKIPPED"})
                else:
                    self._persist_teardown_checkpoint(termination_reason, lifecycle_error)
                    if termination_reason == "manual_exit":
                        logger.info(
                            "[Lifecycle] run=%d — manual_exit: executing disarm "
                            "(ADR-0061 D3.4; was ADR-0022 BO4 skip)",
                            self._run_id,
                        )
                        teardown_result = self._execute_teardown_best_effort(
                            teardown_def, disarm_only=True,
                        )
                    else:
                        logger.info(
                            "[Lifecycle] run=%d — executing teardown (reason: %s)",
                            self._run_id, termination_reason,
                        )
                        if termination_reason == "abort":
                            # Lease-auth failure also aborts without setting cancel
                            # flags. Honor the lifecycle outcome for GPU collection;
                            # preserve all other families' existing teardown behavior.
                            teardown_def = [
                                step for step in teardown_def
                                if not self._is_gpu_collection_step(step)
                            ]
                        teardown_result = self._execute_teardown_best_effort(teardown_def)
            finally:
                self._current_lifecycle_steps = None
                if not self.patrol_fenced:
                    self._drop_patrol_cycle_checkpoint_row()

        # ── Unified exit: terminal MQ + artifact + StepResult ──
        # #483: 终态前必须排空 step-trace 上传队列——异步批量上传器可能
        # 落后于 teardown，迟到批次会被控制面以"job 已终态"拒绝（trace
        # 截断、oobe 编排失明）。drain_sync 阻塞直到队列清空或出错。
        if self._step_trace_uploader is not None:
            try:
                flushed = self._step_trace_uploader.drain_sync()
                if flushed:
                    logger.info(
                        "[Lifecycle] run=%d — step_trace_flushed_before_terminal count=%d",
                        self._run_id, flushed,
                    )
            except Exception:
                logger.exception(
                    "step_trace_drain_before_terminal_failed run=%d", self._run_id,
                )

        success = termination_reason in ("completed", "timeout")
        if getattr(self, "_force_abort", False):
            # ADR-0065 D5.1：force 强杀一律 ABORTED。
            success = False
            termination_reason = "abort"
            lifecycle_error = lifecycle_error or "force_abort"

        # Map termination_reason to MQ terminal status
        if success:
            mq_status = "COMPLETED"
        elif termination_reason in ("abort", "manual_exit"):
            mq_status = "ABORTED"
        else:
            mq_status = "FAILED"
        assert mq_status in ("COMPLETED", "FAILED", "ABORTED"), mq_status

        if not self.patrol_fenced:
            self._report_job_status_mq(
                mq_status,
                reason=f"termination_reason={termination_reason}",
            )

        # Merge teardown metadata into final result
        final_metadata = {"termination_reason": termination_reason}
        if teardown_result is None:
            final_metadata["teardown_status"] = "SKIPPED"
        elif isinstance(teardown_result.metadata, dict):
            final_metadata["teardown_status"] = teardown_result.metadata.get(
                "teardown_status", "UNKNOWN"
            )
        # Always attach disarm_results for footprint families (#3723 §3.2.5).
        disarm_results = {family: entry for family, entry in (getattr(self, "_disarm_results", {}) or {}).items()
                          if family in self._footprint_families}
        if not disarm_results and self._footprint_families:
            disarm_results = default_not_executed_for_families(self._footprint_families)
        if disarm_results:
            final_metadata["disarm_results"] = disarm_results

        # ADR-0065 D5.2：atomic_commit 终态字段写入 metadata → complete payload。
        gate = getattr(self, "_critical_section", None)
        if gate is not None:
            final_metadata.update(gate.terminal_fields())
            try:
                gate.close()
            except Exception:
                logger.exception("critical_section_close_failed job=%s", self._run_id)

        return StepResult(
            success=success,
            exit_code=0 if success else 1,
            error_message="" if success else (lifecycle_error or f"lifecycle ended: {termination_reason}"),
            artifact=None,
            metadata=final_metadata,
        )

    # ==================================================================
    # ADR-0022: Patrol loop with heartbeat aggregation + backoff +
    #           manual_action observation
    # ==================================================================

    def _check_init_returns(self) -> StepResult:
        return run_init_checks(self, StepResult)

    def _run_patrol_loop(
        self,
        patrol_def: dict,
        timeout_seconds: int,
        *,
        init_completed_at: float,
        resume: Optional[dict] = None,
    ) -> Tuple[str, str]:
        """Execute the patrol stage with ADR-0022 semantics.



        Returns ``(termination_reason, lifecycle_error)`` in the same format

        the caller expects: termination_reason ∈ {completed, timeout, abort,

        patrol_failure, manual_exit}.



        Per-cycle behavior (vs. legacy "fail-fast on any step"):

          1. Run all patrol steps best-effort (single-step failure no longer

             aborts the cycle).  Failures are still traced; successes are not

             (suppress_success_trace=True).

          2. Aggregate ``success_delta`` / ``failed_delta`` per cycle and POST

             /patrol-heartbeat to the server.  Server returns pending

             ``manual_action`` so we can short-circuit sleep / exit patrol.

          3. If any step failed, increment ``failure_streak`` and compute

             ``backoff_seconds`` via exponential formula (D4).  If

             ``failure_streak == 0`` (cycle clean), reset and use the

             configured ``interval_seconds`` instead.

          4. If ``manual_action == EXIT_REQUESTED`` from any heartbeat,

             return termination_reason='manual_exit' and skip teardown

             (BO4: handled in the caller's finally / unified-exit block by

             treating manual_exit identically to abort).

        """
        from .patrol_heartbeat_uploader import compute_backoff_seconds

        interval = patrol_def.get("interval_seconds", 300)
        backoff_policy = patrol_def.get("backoff_policy") or {}
        backoff_base = float(backoff_policy.get("base_seconds", 60.0))
        backoff_growth = float(backoff_policy.get("growth_factor", 2.0))
        backoff_max = float(backoff_policy.get("max_interval_seconds", 3600.0))

        steps = patrol_def.get("steps", [])
        iteration = 0
        failure_streak = 0
        last_lease_verify = 0.0
        # #1881：连续「控制面不可达」计数（真丢锁 409 不走此计数，立即终止）
        lease_verify_outage_streak = 0
        last_observed_action: Optional[str] = None
        pending_manual_action_ack: Optional[str] = None
        _LEASE_REVERIFY_INTERVAL = 300
        # The INIT→PATROL barrier is behind us. Publish a non-stale patrol
        # state even when the patrol definition has no steps; real operations
        # replace it with WAITING_EXECUTION_SLOT / EXECUTING_STEP while held.
        self._update_execution_state("PATROL_SLEEP")

        if resume:
            iteration = int(resume.get("cycle", 0))
            failure_streak = int(resume.get("failure_streak", 0))
            last_observed_action = resume.get("last_observed_action")
            pending_manual_action_ack = (
                resume.get("pending_manual_action_ack")
                or last_observed_action
            )
            logger.info(
                "[Lifecycle] run=%d — resuming patrol from cycle=%d streak=%d",
                self._run_id,
                iteration,
                failure_streak,
            )

        heartbeat_error = ""

        def _accept_heartbeat_ack(
            ack: Any, observed_sent: Optional[str]
        ) -> bool:
            """Consume control ACKs only while still entitled to run."""
            nonlocal last_observed_action, pending_manual_action_ack, heartbeat_error
            stop = ack.get("_patrol_stop") if isinstance(ack, dict) else None
            if isinstance(ack, dict) and ack.get("_job_not_running") and stop is None:
                stop = PatrolStop.FENCED
            if stop is PatrolStop.FENCED or (self._is_aborted is not None and self._is_aborted()):
                # Never tear down or drop a checkpoint a successor may own.
                self.patrol_fenced = True
                self._teardown_blocked = True
                heartbeat_error = "lease_lost"
                if isinstance(ack, dict) and ack.get("_job_not_running"):
                    heartbeat_error = "job_not_running"
                    logger.warning(
                        "[Lifecycle] run=%d — patrol heartbeat rejected JOB_NOT_RUNNING, stopping patrol",
                        self._run_id,
                    )
            elif stop is PatrolStop.FORCE_ABORT:
                self.cancel(force=True)
            if self.patrol_fenced or stop is PatrolStop.ABORT or self._canceled:
                self._canceled = True
                return True
            if not isinstance(ack, dict):
                return False
            # A structured response proves the observed value reached the
            # server. Until this point it must remain pending across cycles.
            if observed_sent:
                pending_manual_action_ack = None
            action = ack.get("manual_action") or None
            if action:
                last_observed_action = action
                pending_manual_action_ack = action
            return False

        def _poll_patrol_control(
            *, current_step: Optional[str], next_retry_at: Optional[datetime]
        ) -> bool:
            if self._patrol_heartbeat is None:
                return False
            poll = getattr(self._patrol_heartbeat, "poll_control", None)
            if not callable(poll):
                return False
            observed_sent = pending_manual_action_ack
            ack = poll(
                job_id=self._run_id,
                fencing_token=self._fencing_token,
                cycle_index=iteration,
                current_step=current_step,
                current_failure_streak=failure_streak,
                next_retry_at=next_retry_at,
                watcher_capability=self._watcher_capability,
                manual_action_observed=observed_sent,
            )
            return _accept_heartbeat_ack(ack, observed_sent)

        def _end_patrol(reason: str, err: str = "") -> Tuple[str, str]:
            # Keep checkpoint until teardown finishes (or _run_lifecycle cleanup)
            # so a teardown-stage UNKNOWN -> RESUME never restarts at Init (#4222).
            return reason, err

        self._report_job_status_mq("PATROL_RUNNING")

        while True:
            # ── Termination checks before each cycle ──
            if self._is_lock_lost() or self._canceled:
                logger.info("[Lifecycle] run=%d — abort detected, ending patrol loop", self._run_id)
                return _end_patrol("abort", "")

            if timeout_seconds > 0 and (time.time() - init_completed_at) >= timeout_seconds:
                logger.info("[Lifecycle] run=%d — timeout reached (%ds), ending patrol loop", self._run_id, timeout_seconds)
                return _end_patrol("timeout", "")

            if last_observed_action == "EXIT_REQUESTED":
                logger.info("[Lifecycle] run=%d — manual EXIT_REQUESTED observed, ending patrol", self._run_id)
                if _poll_patrol_control(current_step=None, next_retry_at=None):
                    return _end_patrol("abort", heartbeat_error)
                return _end_patrol("manual_exit", "")

            # Periodic lease re-verification: defense-in-depth
            if time.time() - last_lease_verify > _LEASE_REVERIFY_INTERVAL:
                lock_err = self._verify_device_lease()
                if lock_err:
                    # #1881：分级——控制面中断（lock_verification_*）累计到阈值才
                    # 判死；真丢锁（409）/ 鉴权失效（401）仍立即终止。
                    should_abort, lease_verify_outage_streak = _lease_verify_outage_decision(
                        lock_err.error_message, lease_verify_outage_streak,
                    )
                    if should_abort:
                        logger.error(
                            "[Lifecycle] run=%d — lease lost during patrol (streak=%d)",
                            self._run_id, lease_verify_outage_streak,
                        )
                        return _end_patrol(
                            "abort", f"lease re-verification failed: {lock_err.error_message}",
                        )
                    logger.warning(
                        "[Lifecycle] run=%d — lease verify outage %d/%d: %s（继续跑，不失锁）",
                        self._run_id, lease_verify_outage_streak,
                        _LEASE_VERIFY_OUTAGE_ABORT_STREAK, lock_err.error_message,
                    )
                else:
                    lease_verify_outage_streak = 0
                last_lease_verify = time.time()

            iteration += 1
            self._patrol_cycle_index = iteration
            logger.info("[Lifecycle] run=%d — [Patrol #%d] starting (streak=%d)", self._run_id, iteration, failure_streak)

            # ── Run all steps best-effort, collect success/failure aggregate ──
            success_count, failed_count, last_failed_step = self._run_patrol_cycle_steps(steps)

            # If lease was lost mid-cycle, _run_patrol_cycle_steps surfaces it
            # via the canceled flag; check explicitly.
            if self._is_lock_lost() or self._canceled:
                return _end_patrol("abort", "")

            had_failure = failed_count > 0
            if had_failure:
                failure_streak += 1
                next_sleep = compute_backoff_seconds(
                    failure_streak,
                    base_seconds=backoff_base,
                    growth_factor=backoff_growth,
                    max_seconds=backoff_max,
                )
                logger.warning(
                    "[Lifecycle] run=%d — [Patrol #%d] %d/%d steps failed (last=%s), backoff=%.0fs streak=%d",
                    self._run_id, iteration, failed_count, success_count + failed_count,
                    last_failed_step or "?", next_sleep, failure_streak,
                )
            else:
                failure_streak = 0
                next_sleep = float(interval)

            # Compute next_retry_at for server-side display
            next_retry_dt = (
                datetime.now(timezone.utc) + timedelta(seconds=int(next_sleep))
                if next_sleep > 0 else None
            )

            # ── Send heartbeat (best-effort) and observe manual_action ──
            current_step_for_ui = last_failed_step or (steps[-1].get("step_id") if steps else None)
            ack = None
            if self._patrol_heartbeat is not None:
                observed_sent = pending_manual_action_ack
                ack = self._patrol_heartbeat.send(
                    job_id=self._run_id,
                    fencing_token=self._fencing_token,
                    cycle_index=iteration,
                    success_delta=1 if success_count > 0 and not had_failure else 0,
                    failed_delta=1 if had_failure else 0,
                    current_step=current_step_for_ui,
                    current_failure_streak=failure_streak,
                    next_retry_at=next_retry_dt if had_failure else None,
                    watcher_capability=self._watcher_capability,
                    manual_action_observed=observed_sent,
                )
                if _accept_heartbeat_ack(ack, observed_sent):
                    return _end_patrol("abort", heartbeat_error)

            # ── Status MQ update for live UI ──
            time_elapsed = time.time() - init_completed_at
            time_remaining = max(0, timeout_seconds - time_elapsed) if timeout_seconds > 0 else -1
            self._report_job_status_mq(
                "PATROL_RUNNING",
                reason=(
                    f"iteration={iteration} next_in={int(next_sleep)}s "
                    f"remaining={int(time_remaining)}s streak={failure_streak}"
                ),
            )

            # Explicit patrol early termination requested by a patrol step
            # (e.g. Aging DDR check observing DONE_PASS / DONE_FAIL): exit
            # patrol cleanly so lifecycle proceeds to teardown immediately.
            early_fail = getattr(self, "_patrol_early_fail", None)
            if early_fail:
                logger.error(
                    "[Lifecycle] run=%d — [Patrol #%d] step reported terminal patrol_fail: %s",
                    self._run_id, iteration, early_fail,
                )
                return _end_patrol("patrol_failure", str(early_fail))
            if not had_failure and getattr(self, "_patrol_early_complete", False):
                logger.info(
                    "[Lifecycle] run=%d — [Patrol #%d] step reported patrol_complete, ending patrol early",
                    self._run_id, iteration,
                )
                return _end_patrol("completed", "")

            self._persist_patrol_cycle_checkpoint({
                "cycle": iteration,
                "failure_streak": failure_streak,
                "last_failed_step_id": last_failed_step,
                "last_observed_action": last_observed_action,
                "pending_manual_action_ack": pending_manual_action_ack,
                # R07-F08 (#1010): durable cruise-clock anchor so a crash resume
                # does not get a fresh timeout. Compute from the same anchor the
                # MQ status reason used above.
                "cruise_elapsed_seconds": round(time_elapsed, 3),
            })

            # ── Sleep until next cycle, breakable by abort/manual_action ──
            if last_observed_action == "EXIT_REQUESTED":
                logger.info("[Lifecycle] run=%d — manual EXIT_REQUESTED observed post-cycle, ending patrol", self._run_id)
                if _poll_patrol_control(
                    current_step=current_step_for_ui,
                    next_retry_at=next_retry_dt if had_failure else None,
                ):
                    return _end_patrol("abort", heartbeat_error)
                return _end_patrol("manual_exit", "")
            if last_observed_action == "RETRY_NOW":
                # Skip sleep; loop immediately
                logger.info("[Lifecycle] run=%d — manual RETRY_NOW observed, skipping backoff sleep", self._run_id)
                last_observed_action = None
                continue

            sleep_remaining = next_sleep
            retry_requested = False
            while sleep_remaining > 0:
                chunk = min(sleep_remaining, 5.0)
                time.sleep(chunk)
                sleep_remaining -= chunk
                if self._is_lock_lost() or self._canceled:
                    return _end_patrol("abort", "")
                if timeout_seconds > 0 and (time.time() - init_completed_at) >= timeout_seconds:
                    logger.info("[Lifecycle] run=%d — timeout reached during sleep", self._run_id)
                    return _end_patrol("timeout", "")
                if had_failure:
                    if _poll_patrol_control(
                        current_step=current_step_for_ui,
                        next_retry_at=next_retry_dt,
                    ):
                        return _end_patrol("abort", heartbeat_error)
                    if last_observed_action == "EXIT_REQUESTED":
                        if _poll_patrol_control(
                            current_step=current_step_for_ui,
                            next_retry_at=next_retry_dt,
                        ):
                            return _end_patrol("abort", heartbeat_error)
                        return _end_patrol("manual_exit", "")
                    if last_observed_action == "RETRY_NOW":
                        logger.info(
                            "[Lifecycle] run=%d — manual RETRY_NOW observed during backoff",
                            self._run_id,
                        )
                        last_observed_action = None
                        retry_requested = True
                        break
            if retry_requested:
                continue

    def _run_patrol_cycle_steps(self, steps: List[dict]) -> Tuple[int, int, Optional[str]]:
        """ADR-0022: best-effort execution of one patrol cycle.



        Unlike :func:`_run_lifecycle_steps`, a single step failure does NOT

        abort the cycle — we keep running so the cycle's success/failed counts

        are accurate.  Returns ``(success_count, failed_count, last_failed_step_id)``.



        Lease loss is the one exception: it sets ``self._canceled`` so the

        outer loop terminates promptly without finishing the cycle.

        """
        success = 0
        failed = 0
        last_failed: Optional[str] = None
        self._patrol_early_complete = False
        self._patrol_early_fail = None
        for step in steps or []:
            if self._is_lock_lost() or self._canceled:
                self._canceled = True
                return success, failed, last_failed

            step_id = step.get("step_id", "unknown")
            try:
                step_succeeded = self._run_step_with_permit(
                    "patrol",
                    step,
                    suppress_success_trace=True,
                )
            except Exception as exc:
                # Defensive: _execute_step already catches; this is paranoia.
                logger.warning("[Patrol] step %s exception: %s", step_id, exc)
                failed += 1
                last_failed = step_id
                continue

            if step_succeeded:
                success += 1
            else:
                failed += 1
                last_failed = step_id

        return success, failed, last_failed

    def _teardown_lease_lost(self) -> bool:
        """True when this job's device lease is confirmed lost (extend 409).

        #3723 §3.0.4 / §3.2.7: abort alone must not block disarm; only a real
        lease loss (another holder / reconciler) skips execution. Uses a
        single-shot probe (no outage retry budget) so teardown is not delayed.
        """
        if getattr(self, "_lease_lost_for_disarm", False):
            return True
        api_url = getattr(self, "_api_url", None)
        run_id = getattr(self, "_run_id", None)
        if not api_url or not run_id:
            return False
        try:
            url = f"{api_url}/api/v1/agent/jobs/{run_id}/extend_lock"
            headers = {}
            secret = getattr(self, "_agent_secret", None)
            if secret:
                headers["X-Agent-Secret"] = secret
            resp = requests.post(
                url,
                json={"fencing_token": getattr(self, "_fencing_token", "") or ""},
                headers=headers,
                timeout=5,
            )
            if resp.status_code == 409:
                self._lease_lost_for_disarm = True
                return True
        except Exception:
            logger.debug("teardown_lease_probe_failed run=%s", run_id, exc_info=True)
        return False

    def _record_disarm_for_step(
        self,
        step: dict,
        *,
        started: bool,
        success: Optional[bool] = None,
        exit_code: Optional[int] = None,
        output: Optional[str] = None,
        error_message: Optional[str] = None,
        lease_lost: bool = False,
        incomplete: bool = False,
        skipped: bool = False,
        preserve_prior_attempt: bool = False,
    ) -> None:
        """Accumulate one family's disarm_results entry from a step outcome."""
        script = script_name_from_step(step)
        ver = step_version_of(step)
        role = step_teardown_role(script, ver, onboarded=ONBOARDED)
        # 新 finish@1.1.0 只收取：不得覆盖已完成的 disarm（#3723 §3.0.2）。
        if role == STEP_ROLE_COLLECT:
            return
        family = family_for_disarm_script(
            script, version=ver, onboarded=ONBOARDED,
        )
        if family is None:
            return
        prior = None
        if preserve_prior_attempt:
            existing = (self._disarm_results or {}).get(family)
            if isinstance(existing, dict):
                prior = existing
                if exit_code is None:
                    exit_code = existing.get("exit_code")
                if error_message is None and existing.get("readback_summary"):
                    error_message = str(existing.get("readback_summary"))
        # Confirmed lease-lost must not be overwritten by a later unauthorized
        # success; real completion must not be downgraded by a later SKIPPED
        # sibling in the same family (#3723 §3.2.1 R2/R4 / F1/F2).
        existing_final = (self._disarm_results or {}).get(family)
        if isinstance(existing_final, dict):
            existing_result = existing_final.get("result")
            existing_reason = existing_final.get("reason") or ""
            if (
                existing_result == DISARM_RESULT_NOT_EXECUTED
                and existing_reason == LEASE_LOST_REASON
                and not lease_lost
            ):
                return
            if skipped and existing_result in (
                DISARM_RESULT_CONFIRMED,
                DISARM_RESULT_EXECUTED_UNVERIFIED,
                DISARM_RESULT_FAILED,
                DISARM_RESULT_READBACK_FAILED,
            ):
                return
        structured = None
        readback = None
        parsed = {}
        if output:
            raw = (output or "").strip()
            if raw.startswith("{"):
                try:
                    # _execute_step appends stderr (e.g. "PROGRESS: {...}") after stdout JSON;
                    # raw_decode parses the leading JSON object and ignores trailing stderr lines.
                    parsed_obj, _ = json.JSONDecoder().raw_decode(raw)
                    if isinstance(parsed_obj, dict):
                        parsed = parsed_obj
                        structured = parsed.get("disarm_result") or parsed.get("result")
                        readback = parsed.get("readback") or parsed.get("readback_summary")
                except (json.JSONDecodeError, TypeError, ValueError):
                    structured = None
        onboarded_family = family in ONBOARDED
        value = map_step_outcome_to_disarm_result(
            started=started,
            success=success,
            exit_code=exit_code,
            readback=readback if isinstance(readback, str) else None,
            lease_lost=lease_lost,
            incomplete=incomplete,
            skipped=skipped,
            onboarded_family=onboarded_family,
            structured_result=structured if isinstance(structured, str) else None,
        )
        evidence = {}
        if not onboarded_family and value in (DISARM_RESULT_CONFIRMED, DISARM_RESULT_READBACK_FAILED):
            value = DISARM_RESULT_EXECUTED_UNVERIFIED if success is True else DISARM_RESULT_FAILED
        if onboarded_family and started and not skipped and not lease_lost and not incomplete:
            if exit_code not in PLATFORM_INTERRUPTED_EXIT_CODES:
                evidence = dict(parsed.get("evidence") or {})
                package_sha = None
                registry = getattr(self, "_script_registry", None)
                if registry is not None:
                    try:
                        package_sha = registry.resolve(script, ver).package_sha256
                    except Exception:
                        pass
                evidence.update({"readback": parsed.get("readback"), "mode": parsed.get("mode"),
                    "success": parsed.get("success") is True and success is True,
                    "script_name": script, "script_version": ver, "package_sha256": package_sha})
                platform, model = None, None
                if ONBOARDED[family].get("verified_device_classes"):
                    platform, model = self._disarm_device_identity()
                policy = probe_result_policy(family, {"evidence": evidence, "exit_code": exit_code},
                    platform=platform, model=model, script_name=script, script_version=ver,
                    package_sha256=package_sha, token_valid=not self._lease_lost_for_disarm)
                value = policy["result"] if parsed.get("evidence") else (
                    DISARM_RESULT_EXECUTED_UNVERIFIED if success is True else DISARM_RESULT_FAILED)
                if "readback" in parsed and parsed["readback"] not in PROBE_READBACK_VALUES:
                    value = DISARM_RESULT_FAILED
        reason = ""
        if lease_lost:
            reason = LEASE_LOST_REASON
        elif skipped:
            reason = "step_disabled" if (
                error_message and "disabled" in str(error_message)
            ) else "skipped"
        elif role == "unknown_legacy_disarm":
            reason = REASON_UNKNOWN_LEGACY_VERSION
        summary = ""
        if isinstance(readback, str):
            summary = readback
        elif error_message:
            summary = str(error_message)[:500]
        step_id = str(step.get("step_id") or script or "")
        if prior and prior.get("step_id"):
            step_id = str(prior.get("step_id"))
        self._disarm_results[family] = make_disarm_result(
            result=value,
            step_id=step_id,
            exit_code=exit_code,
            readback_summary=summary,
            reason=reason,
        )
        if evidence:
            self._disarm_results[family]["evidence"] = evidence

    def _disarm_device_identity(self) -> tuple[Optional[str], Optional[str]]:

        facts = next((d for d in discover_devices(self._adb_path) if d.get("serial") == self._serial), {})
        return detect_device_platform(self._adb_path, self._serial), facts.get("model")

    def _begin_disarm_tail(self, steps: list[dict], *, disarm_only: bool) -> None:

        coord = getattr(self, "_coordinator", None)
        store = getattr(self, "_local_db", None)
        if coord is not None and getattr(coord, "disarm_protocol", None) == 0:
            self._disarm_tail = None
            logger.warning("disarm_protocol_unavailable: using v1.0 execution behavior")
            return
        saved = store.load_disarm_state(self._run_id) if store is not None else {}
        self._disarm_seq = int(saved.get("seq", 0))
        self._disarm_progress_seq = int(saved.get("progress_seq", 0))
        self._disarm_only = disarm_only
        self._disarm_tail = {
            "deadline": time.monotonic() + min(DISARM_QUEUE_SECONDS + sum(
                disarm_execution_budget(s)[0] for s in steps if s.get("enabled") is not False
            ), DISARM_JOB_MAX_SECONDS),
            "queue_remaining": float(DISARM_QUEUE_SECONDS), "step_deadlines": {},
        }
        if saved:
            if coord is not None and saved.get("evidence"):
                coord.publish_disarm_evidence(self._run_id, {
                    **saved["evidence"], "fencing_token": self._fencing_token,
                })
                coord._tick()
                self._refresh_disarm_guard()
                if self._disarm_tail is None:
                    return
            if coord is None or not coord.guard_for_job(self._run_id):
                self._disarm_tail["deadline"] = time.monotonic()
                return
        self._refresh_disarm_guard()

    def _refresh_disarm_guard(self) -> None:
        coord = getattr(self, "_coordinator", None)
        tail = getattr(self, "_disarm_tail", None)
        if coord is None or tail is None:
            return
        if getattr(coord, "disarm_protocol", None) == 0:
            self._disarm_tail = None
            coord.publish_disarm_evidence(self._run_id, None)
            logger.warning("disarm_protocol_unavailable: using v1.0 execution behavior")
            return
        guard = coord.guard_for_job(self._run_id)
        if not isinstance(guard, dict) or not guard:
            return
        self._disarm_seq = max(self._disarm_seq, guard.get("seq", 0))
        self._disarm_progress_seq = max(self._disarm_progress_seq, guard.get("progress_seq", 0))
        received = guard.pop("local_received_at", time.monotonic())
        elapsed = time.monotonic() - received
        remaining = max(0, guard["job_deadline"] - guard["last_server_at"] - elapsed)
        tail["deadline"] = min(tail["deadline"], time.monotonic() + remaining)
        if "queue_started_monotonic" not in tail:
            tail["queue_remaining"] = min(tail["queue_remaining"], guard["queue_remaining"])
        if guard.get("reason") == "clock_regressed":
            tail["deadline"] = time.monotonic()
        for key, deadline in guard.get("step_deadlines", {}).items():
            converted = time.monotonic() + max(0, deadline - guard["last_server_at"] - elapsed)
            tail["step_deadlines"][key] = min(tail["step_deadlines"].get(key, converted), converted)

    def _publish_disarm_phase(self, step: dict, phase: str, *, progress: bool = False) -> None:
        coord = getattr(self, "_coordinator", None)
        if coord is None or getattr(self, "_disarm_tail", None) is None:
            return
        if progress:
            self._disarm_progress_seq += 1
        self._disarm_seq += 1
        script = script_name_from_step(step)
        version = step_version_of(step)
        sha = None
        registry = getattr(self, "_script_registry", None)
        if registry is not None:
            try:
                sha = registry.resolve(script, version).package_sha256
            except Exception:
                pass
        evidence = {
            "protocol": 1, "phase": phase, "step_id": str(step.get("step_id") or script),
            "seq": self._disarm_seq, "progress_seq": self._disarm_progress_seq,
            "script_name": script, "script_version": version, "package_sha256": sha,
            "fencing_token": getattr(self, "_fencing_token", ""),
            "disarm_only": getattr(self, "_disarm_only", False),
        }
        store = getattr(self, "_local_db", None)
        if store is not None:
            store.save_disarm_state(self._run_id, {"seq": self._disarm_seq,
                "progress_seq": self._disarm_progress_seq, "evidence": evidence})
        coord.publish_disarm_evidence(self._run_id, evidence)

    def _current_disarm_deadline(self, step: dict) -> float:
        self._refresh_disarm_guard()
        key = str(step.get("step_id") or script_name_from_step(step))
        tail = self._disarm_tail
        if tail is None:  # old controller discovered during the running step
            return float("inf")
        return min(tail["deadline"], tail["step_deadlines"].get(key, tail["deadline"]))

    @staticmethod
    def _is_gpu_collection_step(step: dict) -> bool:
        name = script_name_from_step(step)
        return (
            name == ONBOARDED.get("gpu", {}).get("finish_script")
            and step_teardown_role(name, step_version_of(step), onboarded=ONBOARDED) == STEP_ROLE_COLLECT
        )

    def _execute_teardown_best_effort(
        self,
        teardown_def: List[dict],
        *,
        disarm_only: bool = False,
    ) -> StepResult:
        """Execute teardown with best-effort semantics: each step runs independently.

        Returns a StepResult with metadata["teardown_status"]:
        - "SUCCESS" — all steps passed
        - "DEGRADED" — some steps failed but at least one succeeded
        - "FAILED" — all steps failed

        ``disarm_only=True`` (manual_exit): run only FAMILY_STEPS disarm steps
        for families that established a footprint (#3723 §3.2.3).
        """
        self._active_phase = "teardown"
        steps: List[dict]
        if disarm_only:
            steps = select_disarm_steps(
                teardown_def or [],
                self._footprint_families,
                onboarded=ONBOARDED,
            )
        else:
            steps = list(teardown_def or [])
        self._begin_disarm_tail(steps, disarm_only=disarm_only)

        # Seed not_executed for every footprint family; successful/failed steps
        # overwrite. Lease-lost short-circuit marks all as not_executed.
        if self._footprint_families and not self._disarm_results:
            self._disarm_results = default_not_executed_for_families(
                self._footprint_families,
            )

        # In bounded tails each step probes once after acquiring its permit.
        # Do not add another timeout before the first step (v1.7.13).
        if self._footprint_families and (
            getattr(self, "_lease_lost_for_disarm", False)
            if getattr(self, "_disarm_tail", None) is not None else self._teardown_lease_lost()
        ):
            self._disarm_results = default_not_executed_for_families(
                self._footprint_families,
                reason=LEASE_LOST_REASON,
            )
            self._active_phase = None
            return StepResult(
                success=False,
                exit_code=1,
                error_message=f"teardown: not_executed:{LEASE_LOST_REASON}",
                metadata={
                    "teardown_status": "FAILED",
                    "disarm_results": dict(self._disarm_results),
                },
            )

        total_steps = 0
        failed_steps = 0
        errors = []

        try:
            for step in steps:
                # B7 U2 (#3809 §4.3): interruption keeps GPU disarm, skips its
                # registered collect-only finish. Recheck after each disarm so
                # an abort arriving during disarm cannot start collection.
                # Other families retain their existing B6 behavior.
                if (
                    self._is_gpu_collection_step(step)
                    and (self._canceled or (self._is_aborted is not None and self._is_aborted()))
                ):
                    continue
                if getattr(self, "_teardown_resume", None) is not None:
                    script = script_name_from_step(step)
                    ver = step_version_of(step)
                    if step_teardown_role(script, ver, onboarded=ONBOARDED) != STEP_ROLE_COLLECT:
                        family = family_for_disarm_script(script, version=ver, onboarded=ONBOARDED)
                        existing_entry = (self._disarm_results or {}).get(family or "")
                        if (
                            isinstance(existing_entry, dict)
                            and existing_entry.get("result") in (
                                DISARM_RESULT_CONFIRMED,
                                DISARM_RESULT_EXECUTED_UNVERIFIED,
                            )
                        ):
                            logger.info(
                                "[Teardown] skipping already-disarmed step '%s' (family=%s result=%s)",
                                step.get("step_id", "unknown"),
                                family,
                                existing_entry.get("result"),
                            )
                            continue
                total_steps += 1
                step_id = step.get("step_id", "unknown")
                try:
                    ok = self._run_step_with_permit(
                        "teardown", step, suppress_success_trace=False,
                    )
                    if getattr(self, "_teardown_checkpoint_meta", None) is not None:
                        self._persist_teardown_checkpoint(*self._teardown_checkpoint_meta)
                    if not ok:
                        failed_steps += 1
                        error_detail = getattr(self, "_last_step_error", "") or "failed"
                        errors.append(f"{step_id}: {error_detail}")
                        logger.warning(
                            "[Teardown] step '%s' failed: %s", step_id, error_detail,
                        )
                except Exception as e:
                    failed_steps += 1
                    errors.append(f"{step_id}: {e}")
                    logger.warning("[Teardown] step '%s' exception: %s", step_id, e)
                    script = script_name_from_step(step)
                    if is_disarm_script(
                        script,
                        footprint_families=self._footprint_families,
                        version=step_version_of(step),
                        onboarded=ONBOARDED,
                    ):
                        self._record_disarm_for_step(
                            step,
                            started=True,
                            success=False,
                            error_message=str(e),
                        )
        finally:
            self._active_phase = None
            coord = getattr(self, "_coordinator", None)
            if coord is not None:
                coord.publish_disarm_evidence(self._run_id, None)

        if failed_steps > 0:
            logger.warning(
                "[Teardown] %d/%d steps failed: %s",
                failed_steps, total_steps, "; ".join(errors),
            )

        if failed_steps == 0:
            teardown_status = "SUCCESS"
        elif failed_steps < total_steps:
            teardown_status = "DEGRADED"
        else:
            teardown_status = "FAILED"

        return StepResult(
            success=(total_steps == 0 or failed_steps < total_steps),
            exit_code=0 if failed_steps == 0 else 1,
            error_message=(
                f"teardown: {failed_steps}/{total_steps} steps failed"
                if failed_steps > 0
                else ""
            ),
            metadata={
                "teardown_status": teardown_status,
                "disarm_results": dict(self._disarm_results),
            },
        )


    def drain_workers(self, grace_seconds: int = 5) -> None:
        """Compatibility no-op: step timeouts now kill the child process inline."""
        del grace_seconds


class _MQStepLogger:
    """Lightweight logger that sends lines via MQ and writes to local file."""

    def __init__(
        self,
        mq_producer,
        run_id: int,
        step_id_str: str,
        log_file: Optional[str] = None,
    ):
        self._mq = mq_producer
        self._run_id = run_id
        self._step_id = step_id_str
        self._log_file = log_file
        #: #739b：本地落盘是否已判定不可用。**一次判定、此后不再重试**——失败原因是
        #: 持久性的（坏盘 / 权限 / 路径被占），逐行重试既刷不出日志、又按行放大 syscall。
        self._file_failed = False
        if log_file:
            try:
                os.makedirs(os.path.dirname(log_file), exist_ok=True)
            except OSError as exc:
                self._file_failed = True
                logger.warning(
                    "step_log_file_unavailable path=%s err=%s（本步日志只走 MQ，本地无副本）",
                    log_file, exc,
                )

    def _write(self, message: str, level: str) -> None:
        if self._mq and self._mq.connected:
            self._mq.send_log(
                job_id=self._run_id,
                device_id=0,
                level=level,
                tag=self._step_id,
                message=message,
            )

        if self._log_file and not self._file_failed:
            try:
                ts = datetime.now(timezone.utc).isoformat() + "Z"
                with open(self._log_file, "a", encoding="utf-8") as f:
                    f.write(f"{ts} [{level}] {message}\n")
            except OSError as exc:
                # #739b：写失败**报一次**再 latch。此前是 `except Exception: pass`——
                # 事故时（日志最要紧的时候）本地副本静默消失，且与「这一步本来没输出」
                # 不可区分；逐行 warning 又会刷屏，故只报首次。
                self._file_failed = True
                logger.warning(
                    "step_log_file_write_failed path=%s err=%s（此后本步不再尝试本地落盘）",
                    self._log_file, exc,
                )

    def info(self, message: str) -> None:
        self._write(message, "INFO")

    def warn(self, message: str) -> None:
        self._write(message, "WARN")

    def error(self, message: str) -> None:
        self._write(message, "ERROR")

    def debug(self, message: str) -> None:
        self._write(message, "DEBUG")

    def log(self, message: str, level: str = "INFO") -> None:
        self._write(message, level)
