# -*- coding: utf-8 -*-
"""宿主侧 ADB 驱动开关机专项——收尾与结果落盘（teardown 阶段）。

特点：
1. 设备端无自启服务与 prefs 足迹，无需 disarm；
2. 普通中止仅在 Agent 持续授权时只读核实最后一个在途启动，保持 INCOMPLETE。
   Plan 超时等常规收尾可选等待设备回到
   ``boot_completed == 1`` 并解锁回桌面（``wait_device_online_seconds``），确保
   设备以健康在线态归还给后续任务；即使等待超时也照常落盘宿主侧结果；
3. 将汇总 metrics 与逐轮明细写入
   ``{STP_AEE_NFS_ROOT}/power-cycle/{project}/results/{run_id}.json``，
   与现有 ``powercycle_finish`` 的结果文件结构保持兼容。

STP_STEP_PARAMS:
{
    "project": "legacy",
    "wait_device_online_seconds": 180
}
"""

from __future__ import annotations

import json
import math
import os
import socket
import sys
import time
from typing import Any, Callable

from _lib import (
    _DEFAULT_FINISH_WAIT_ONLINE_SECONDS,
    boot_completed,
    device_online,
    device_serial,
    format_ts,
    job_id,
    load_state,
    output_result,
    param_or_env,
    params,
    parse_int,
    progress_stamp,
    project_name,
    read_boot_id,
    results_dir,
    save_state,
    unlock_to_home,
    wait_system_ready,
)


def _compute_boot_stats(entries: list[dict[str, Any]]) -> tuple[float, float]:
    durations = [
        float(item["boot_duration_s"])
        for item in entries
        if item.get("status") == "PASS" and item.get("boot_duration_s") is not None
    ]
    if not durations:
        return 0.0, 0.0
    return round(sum(durations) / len(durations), 2), round(max(durations), 2)


def _resolve_final_status(state: dict[str, Any]) -> str:
    recorded = str(state.get("final_status") or "").strip().upper()
    if recorded in ("PASS", "FAIL"):
        return recorded
    reboot_failures = int(state.get("reboot_failures", 0))
    cycles_done = int(state.get("cycles_done", 0))
    expected_cycles = int(state.get("test_times", 0))
    if reboot_failures > 0:
        return "FAIL"
    if expected_cycles > 0 and cycles_done >= expected_cycles:
        return "PASS"
    if expected_cycles == 0 and cycles_done > 0:
        return "PASS"
    return "INCOMPLETE"


def _authorized(fd: str, *, renew: bool = False) -> bool:
    """Only the live parent knows the worker and fencing tokens."""
    if not fd.isdecimal():
        return False
    try:
        with socket.socket(fileno=os.dup(int(fd))) as channel:
            channel.settimeout(7)
            channel.sendall(b"R" if renew else b"L")
            return channel.recv(1) == b"1"
    except (OSError, ValueError, OverflowError):
        return False


def _pending_reason(state: dict[str, Any]) -> str:
    """An empty reason means exactly one attributable unconfirmed dispatch."""
    dispatch = state.get("dispatch")
    if not dispatch and state.get("phase") == "WAIT_INTERVAL":
        return "already_confirmed"
    if not isinstance(dispatch, dict) or dispatch.get("status") != "sent":
        return "unverified_dispatch"
    done = state.get("cycles_done")
    sent = state.get("reboot_sent_at")
    entries = state.get("entries")
    if (
        type(done) is not int
        or done < 0
        or state.get("phase") != "WAIT_REBOOT"
        or state.get("final_status")
        or state.get("reboot_failures") != 0
        or state.get("last_reboot_rc") != 0
        or not isinstance(sent, (int, float))
        or not math.isfinite(sent)
        or sent <= 0
        or dispatch.get("sent_at") != sent
        or dispatch.get("job_id") != state["job_id"]
        or dispatch.get("serial") != state["serial"]
        or dispatch.get("cycle") != done + 1
        or state.get("current_cycle") != done + 1
        or dispatch.get("retry") != state.get("reboot_retries_used")
        or not isinstance(dispatch.get("retry"), int)
        or dispatch["retry"] < 0
        or not isinstance(entries, list)
        or len(entries) != done
        or (state.get("test_times") and done >= state["test_times"])
    ):
        return "unverified_cycle"
    previous = state.get("initial_boot_id")
    seen = {previous}
    for number, entry in enumerate(entries, 1):
        boot = entry.get("boot_id")
        if (
            entry.get("cycle") != number
            or entry.get("status") != "PASS"
            or not boot
            or boot in seen
        ):
            return "unverified_history"
        seen.add(boot)
        previous = boot
    if (
        not state.get("initial_boot_id")
        or not previous
        or previous != state.get("last_boot_id")
        or previous != dispatch.get("old_boot_id")
    ):
        return "unverified_origin"
    return ""


def _read_ready_boot(fd):
    """The same kernel must be observed on both sides of sys.boot_completed."""

    def read(command):
        if not _authorized(fd):
            raise PermissionError
        return command(timeout=5)

    if not read(device_online):
        return False, ""
    first = read(read_boot_id)
    if not read(boot_completed):
        return False, ""
    return True, first if first and first == read(read_boot_id) else ""


def _abort_readback(state, fd, budget, now_fn, sleep_fn):
    """Recheck ownership throughout the bounded read-only window, including commit."""
    if not fd.isdecimal():
        return False, "unverified_authority"
    reason = _pending_reason(state)
    if reason and reason != "already_confirmed":
        return False, reason
    deadline = time.monotonic() + budget
    online = False
    observed = "not_ready"
    for seq in range(1, 401):
        if time.monotonic() >= deadline:
            break
        if not _authorized(fd, renew=True):
            return False, "unverified_authority"
        try:
            online, boot = _read_ready_boot(fd)
        except PermissionError:
            return False, "unverified_authority"
        if online:
            if reason:
                return True, reason
            if boot and boot != state["last_boot_id"]:
                if boot == state["initial_boot_id"] or any(
                    e["boot_id"] == boot for e in state["entries"]
                ):
                    return True, "reused_boot_id"
                if not _authorized(fd, renew=True):
                    return False, "unverified_authority"
                now = now_fn()
                sent = state["reboot_sent_at"]
                if now < sent or time.monotonic() > deadline:
                    return True, "unverified_time"
                serial = state["serial"]
                if load_state(expected_job_id=state["job_id"], serial=serial) != state:
                    raise RuntimeError("powercycle state changed during abort readback")
                entry = {
                    "cycle": state["current_cycle"],
                    "status": "PASS",
                    "reboot_sent_at": format_ts(sent),
                    "boot_completed_at": format_ts(now),
                    "boot_duration_s": round(now - sent, 2),
                    "boot_id": boot,
                    "unlock_applied": False,
                    "confirmed_by": "abort_readback",
                }
                state["entries"].append(entry)
                state.update(
                    cycles_done=entry["cycle"],
                    last_boot_id=boot,
                    ready_at=now,
                    phase="ABORTED",
                    final_status="INCOMPLETE",
                    finished_at=now,
                    abort_readback="confirmed",
                )
                save_state(state, serial=serial)
                return True, "confirmed"
            observed = "same_boot_id" if boot else "unreadable_boot_id"
        else:
            observed = "not_ready"
        progress_stamp(
            {
                "step": "powercycle_adb_finish",
                "seq": seq,
                "phase": "abort_readback",
                "observed": observed,
            }
        )
        sleep_fn(min(3, max(0, deadline - time.monotonic())))
    return online, observed


def _write_detail(path, data):
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _run(
    cfg: dict[str, Any],
    *,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    serial = device_serial()
    cur_job_id = job_id()
    state = load_state(expected_job_id=cur_job_id, serial=serial)
    if (
        not cur_job_id
        or state is None
        or state.get("serial") != serial
        or state.get("driver") != "host_adb"
    ):
        raise RuntimeError(
            f"未找到本任务（job_id={cur_job_id or '<empty>'}）的宿主侧开关机状态文件，"
            f"任务可能未经过 powercycle_adb_setup 初始化"
        )

    wait_online_s = parse_int(
        param_or_env(
            cfg,
            "wait_device_online_seconds",
            "STP_POWER_CYCLE_FINISH_WAIT_ONLINE_SECONDS",
            _DEFAULT_FINISH_WAIT_ONLINE_SECONDS,
        ),
        name="wait_device_online_seconds",
        minimum=0,
    )

    fd = os.environ.get("STP_POWER_CYCLE_ABORT_FD", "")
    readback = None
    device_online_on_finish = True
    if state.get("abort_readback") == "confirmed":
        readback = "confirmed"
    elif fd not in ("normal", "") or (
        not fd and state.get("phase") in ("WAIT_REBOOT", "WAIT_INTERVAL")
    ):
        device_online_on_finish, readback = _abort_readback(
            state, fd, wait_online_s, now_fn, sleep_fn
        )
    elif wait_online_s > 0:
        progress_stamp(
            {
                "seq": 1,
                "step": "powercycle_adb_finish",
                "phase": "wait_online",
                "budget_s": wait_online_s,
            }
        )
        ready, _ = wait_system_ready(
            wait_online_s,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
            on_poll=lambda seq, obs: progress_stamp(
                {
                    "seq": seq + 1,
                    "step": "powercycle_adb_finish",
                    "phase": "wait_online",
                    "observed": obs,
                }
            ),
        )
        device_online_on_finish = ready
        if ready and bool(state.get("unlock_to_home", True)):
            unlock_to_home()

    project = project_name(cfg, state)
    entries = list(state.get("entries") or [])
    cycles_done = int(state.get("cycles_done", 0))
    expected_cycles = int(state.get("test_times", 0))
    reboot_failures = int(state.get("reboot_failures", 0))
    final_status = _resolve_final_status(state)
    avg_boot_s, max_boot_s = _compute_boot_stats(entries)

    timestamp = now_fn()
    if readback:
        if final_status != "FAIL":
            final_status = "INCOMPLETE"
        # Keep the existing filename contract and use one key across finish retries.
        timestamp = state["started_at"]
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(timestamp))
    run_id = f"powercycle_adb_{ts}_{serial}"

    metrics: dict[str, Any] = {
        "run_id": run_id,
        "driver": "host_adb",
        "cycles_done": cycles_done,
        "expected_cycles": expected_cycles,
        "reboot_failures": reboot_failures,
        "final_status": final_status,
        "avg_boot_duration_s": avg_boot_s,
        "max_boot_duration_s": max_boot_s,
        "device_online_on_finish": device_online_on_finish,
    }
    if readback:
        metrics["abort_readback"] = readback
    if state.get("failure_reason"):
        metrics["failure_reason"] = str(state["failure_reason"])

    detail_dir = results_dir(project)
    detail_dir.mkdir(parents=True, exist_ok=True)
    detail_file = detail_dir / f"{run_id}.json"
    detail_payload = {
        "run_id": run_id,
        "driver": "host_adb",
        "metrics": metrics,
        "entries": entries,
    }
    detail_bytes = json.dumps(detail_payload, ensure_ascii=False).encode("utf-8")
    _write_detail(detail_file, detail_bytes)
    metrics["result_bytes"] = len(detail_bytes)

    return {"metrics": metrics, "detail_uri": str(detail_file)}


def main() -> None:
    cfg = params()
    try:
        result = _run(cfg)
    except Exception as exc:  # noqa: BLE001
        output_result(False, error_message=str(exc))
        sys.exit(1)
    output_result(True, **result)


if __name__ == "__main__":
    main()
