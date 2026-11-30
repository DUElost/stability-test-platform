"""Monkey check v2.0.5 — 存活快照 + blacklist 自愈 + 长时间死进程/离线判死。

crash 检测已由 watcher (inotifyd) 实时覆盖。本脚本在 patrol 周期内校验：
- monkey 进程是否存在
- MonkeyTest.sh 看门狗是否存在

若看门狗在但 monkey 持续消失（如 `/sdcard/blacklist.txt` 被系统文件清理误删导致
`aim` `ENOENT` 秒退）：
1. 自动检查并从 `/data/local/tmp/blacklist.txt` 或宿主机资源包恢复黑名单，将
   `/data/local/tmp/MonkeyTest.sh` 切换指向受保护的 `/data/local/tmp/blacklist.txt`
   并立即重拉看门狗；
2. 若恢复后连续 ``max_monkey_dead_seconds``（默认 1800s）仍无 monkey 存活，输出
   ``patrol_fail=true`` 终止 Job，消除此前「看门狗空转但平台长绿」假象。

环境变量:
    STP_DEVICE_SERIAL      (required)
    STP_STEP_PARAMS        (optional JSON)

STP_STEP_PARAMS:
{
    "process_names": ["com.android.commands.monkey"],
    "watchdog_script": "MonkeyTest.sh",
    "max_offline_seconds": 1800,
    "max_monkey_dead_seconds": 1800
}
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from _adb import adb_path, device_serial, output_result, params

_DEFAULT_MAX_OFFLINE_SECONDS = 1800  # 30 分钟：Monkey 非预期长时间 ADB 离线发 patrol_fail（0=关闭）
_DEFAULT_MAX_MONKEY_DEAD_SECONDS = 1800  # 30 分钟：看门狗存活但 monkey 持续死退发 patrol_fail（0=关闭）
_PROTECTED_BLACKLIST = "/data/local/tmp/blacklist.txt"
_SDCARD_BLACKLIST = "/sdcard/blacklist.txt"


def _state_file(serial: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
    return Path(tempfile.gettempdir()) / f"monkey_check_{safe}.json"


def _load_state(serial: str, job_id: str) -> dict:
    try:
        data = json.loads(_state_file(serial).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("job_id") == job_id:
            data.setdefault("offline_since", None)
            data.setdefault("monkey_dead_since", None)
            return data
    except (OSError, ValueError):
        pass
    return {"job_id": job_id, "offline_since": None, "monkey_dead_since": None}


def _save_state(serial: str, state: dict) -> None:
    try:
        _state_file(serial).write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def _resolve_max_seconds(args: dict, param_key: str, env_key: str, default: int) -> int:
    raw = args.get(param_key)
    if raw is None or str(raw).strip() == "":
        raw = os.environ.get(env_key, "")
    if raw is None or str(raw).strip() == "":
        return default
    return max(0, int(str(raw).strip()))


def _resolve_max_offline_seconds(args: dict) -> int:
    return _resolve_max_seconds(
        args, "max_offline_seconds", "STP_MONKEY_MAX_OFFLINE_SECONDS", _DEFAULT_MAX_OFFLINE_SECONDS
    )


def _resolve_max_dead_seconds(args: dict) -> int:
    return _resolve_max_seconds(
        args, "max_monkey_dead_seconds", "STP_MONKEY_MAX_DEAD_SECONDS", _DEFAULT_MAX_MONKEY_DEAD_SECONDS
    )


def _shell(serial: str, cmd: str, timeout: int = 30) -> tuple[int, str]:
    result = subprocess.run(
        [adb_path(), "-s", serial, "shell", cmd],
        capture_output=True, text=True, timeout=timeout,
    )
    return result.returncode, (result.stdout or "").strip()


def _push(serial: str, local: str, remote: str, timeout: int = 30) -> bool:
    result = subprocess.run(
        [adb_path(), "-s", serial, "push", local, remote],
        capture_output=True, text=True, timeout=timeout,
    )
    return result.returncode == 0


def _host_blacklist_file(args: dict) -> Path | None:
    try:
        from aimonkey_paths import resolve_aimonkey_bundle_dir

        bundle_dir = resolve_aimonkey_bundle_dir(args)
    except Exception:
        return None
    candidate = bundle_dir / "blacklist.txt"
    return candidate if candidate.is_file() else None


def _heal_blacklist(serial: str, args: dict) -> bool:
    """Check blacklist files on device and restore if explicitly reported missing."""
    _, probe = _shell(
        serial,
        f"test -s {_PROTECTED_BLACKLIST} && echo PROT_OK || echo PROT_MISSING; "
        f"test -s {_SDCARD_BLACKLIST} && echo SD_OK || echo SD_MISSING",
        timeout=10,
    )
    prot_missing = "PROT_MISSING" in probe
    sd_missing = "SD_MISSING" in probe
    if not prot_missing and not sd_missing:
        return False

    restored = False
    if not prot_missing and sd_missing:
        rc, _ = _shell(serial, f"cp {_PROTECTED_BLACKLIST} {_SDCARD_BLACKLIST}", timeout=10)
        restored = rc == 0
    elif prot_missing and not sd_missing:
        rc, _ = _shell(
            serial,
            f"cp {_SDCARD_BLACKLIST} {_PROTECTED_BLACKLIST} && chmod 644 {_PROTECTED_BLACKLIST}",
            timeout=10,
        )
        restored = rc == 0
    else:
        local_bl = _host_blacklist_file(args)
        if local_bl is not None:
            prot_ok = _push(serial, str(local_bl), _PROTECTED_BLACKLIST)
            sd_ok = _push(serial, str(local_bl), _SDCARD_BLACKLIST)
            if prot_ok:
                _shell(serial, f"chmod 644 {_PROTECTED_BLACKLIST}", timeout=10)
            restored = prot_ok or sd_ok

    if restored:
        _shell(
            serial,
            f"sed -i 's|{_SDCARD_BLACKLIST}|{_PROTECTED_BLACKLIST}|g' /data/local/tmp/MonkeyTest.sh",
            timeout=10,
        )
    return restored


def _kick_watchdog(serial: str, watchdog_matches: list[dict]) -> bool:
    pids = " ".join(m["pid"] for m in watchdog_matches if m.get("pid"))
    if pids:
        _shell(serial, f"kill -9 {pids} 2>/dev/null || true", timeout=10)
    return _restart_watchdog(serial)


def _ps_grep(
    serial: str, pattern: str, timeout: int = 10, exclude: str = ""
) -> list[dict]:
    cmd = f"ps -ef | grep '{pattern}' | grep -v grep"
    if exclude:
        cmd += f" | grep -v '{exclude}'"
    rc, out = _shell(serial, cmd, timeout=timeout)
    matches = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            matches.append({"pid": parts[1], "line": line.strip()})
    return matches


def _wait_for_ps(serial: str, pattern: str, deadline: float, interval_s: float) -> bool:
    """在 deadline 前轮询 ps，见到 pattern 即 True（多个 pattern 可共享窗口）。"""
    while True:
        if _ps_grep(serial, pattern):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


def _restart_watchdog(serial: str, timeout_s: float = 60.0, interval_s: float = 2.0) -> bool:
    """重启 MonkeyTest.sh + aimwd，并在窗口内轮询 ps 验证两个进程确实在跑。

    #809：nohup 异步启动的 shell rc 恒 0（只证明 adb 通——脚本缺失/FBE 未
    解锁/fork 失败都照样 0）——必须在超时窗口内轮询 ps 见到 MonkeyTest.sh
    与 MonkeyWatchdog 才算重启成功，避免"重启假成功"（双亡时每个 patrol
    周期都报绿，数小时无 monkey 被记 healthy）。
    """
    cmd = (
        "cd /data/local/tmp; "
        "nohup sh /data/local/tmp/MonkeyTest.sh >/dev/null 2>&1 &"
    )
    rc, _ = _shell(serial, cmd, timeout=30)
    if rc != 0:
        return False
    # Also restart aimwd
    _shell(serial, "nohup /data/local/tmp/aimwd >/dev/null 2>&1 &", timeout=15)
    deadline = time.monotonic() + timeout_s
    sh_ok = _wait_for_ps(serial, "MonkeyTest.sh", deadline, interval_s)
    aimwd_ok = _wait_for_ps(serial, "MonkeyWatchdog", deadline, interval_s)
    return sh_ok and aimwd_ok


def main():
    serial = device_serial()
    args = params()

    process_names = args.get("process_names", ["com.android.commands.monkey"])
    watchdog_pattern = args.get("watchdog_script", "MonkeyTest.sh")
    max_offline = _resolve_max_offline_seconds(args)
    max_dead = _resolve_max_dead_seconds(args)
    job_id = os.environ.get("STP_JOB_ID", "").strip()
    state = _load_state(serial, job_id) if job_id else {"job_id": "", "offline_since": None, "monkey_dead_since": None}

    # ── 预检 ──
    try:
        rc, _ = _shell(serial, "echo ready", timeout=10)
    except subprocess.TimeoutExpired:
        rc = -1
    if rc != 0:
        now = time.time()
        offline_since = state.get("offline_since")
        if not isinstance(offline_since, (int, float)) or offline_since <= 0:
            offline_since = now
            state["offline_since"] = offline_since
        _save_state(serial, state)
        offline_elapsed = int(max(0.0, now - float(offline_since)))
        metrics = {
            "online": False,
            "offline_elapsed_seconds": offline_elapsed,
            "max_offline_seconds": max_offline,
        }
        if max_offline > 0 and offline_elapsed >= max_offline:
            output_result(
                False,
                patrol_fail=True,
                error_message=(
                    f"Device {serial} not reachable for {offline_elapsed}s "
                    f"(exceeded {max_offline}s)"
                ),
                metrics=metrics,
            )
            sys.exit(1)
        output_result(
            False,
            error_message=f"Device {serial} not reachable",
            metrics=metrics,
        )
        sys.exit(1)

    if state.get("offline_since") is not None:
        state["offline_since"] = None
        _save_state(serial, state)

    # ── 检查 monkey 进程 ──
    # #809：排除 MonkeyWatchdog——aimwd 的 cmdline 也含
    # com.android.commands.monkey，不排除则它会被当成 monkey 存活证据，
    # 双亡场景永远进不了重启分支
    monkey_matches = []
    for name in process_names:
        monkey_matches.extend(_ps_grep(serial, name, exclude="MonkeyWatchdog"))
    monkey_alive = len(monkey_matches) > 0

    # ── 检查 watchdog ──
    watchdog_matches = _ps_grep(serial, watchdog_pattern)
    watchdog_alive = len(watchdog_matches) > 0

    # ── 自动恢复 ──
    restarted = False
    blacklist_restored = False
    if not monkey_alive and not watchdog_alive:
        blacklist_restored = _heal_blacklist(serial, args)
        # Watchdog 也不在 → 尝试重启
        ok = _restart_watchdog(serial)
        restarted = ok
        if not ok:
            output_result(
                False,
                error_message="Failed to restart MonkeyTest.sh",
                metrics={
                    "monkey_alive": False,
                    "watchdog_alive": False,
                    "restarted": False,
                    "blacklist_restored": blacklist_restored,
                },
            )
            sys.exit(1)
        # 重启成功 = 两个看门狗进程已在 ps 中出现（_restart_watchdog 内轮询
        # 验证）；monkey 进程本身还可能要等看门狗拉起 → 仍报成功
        monkey_alive = False  # 刚重启，还没出 monkey 进程

    elif not monkey_alive and watchdog_alive:
        # Watchdog 活着但 monkey 不在 → 检查 blacklist 是否被清理误删；若补回则立即踢活看门狗
        blacklist_restored = _heal_blacklist(serial, args)
        if blacklist_restored:
            restarted = _kick_watchdog(serial, watchdog_matches)

    # ── 连续无 monkey 进程超时判死（消除看门狗空转但平台长绿假象）──
    dead_elapsed = 0
    if monkey_alive:
        if state.get("monkey_dead_since") is not None:
            state["monkey_dead_since"] = None
            if job_id:
                _save_state(serial, state)
    else:
        now = time.time()
        dead_since = state.get("monkey_dead_since")
        if not isinstance(dead_since, (int, float)) or dead_since <= 0:
            dead_since = now
            state["monkey_dead_since"] = dead_since
        if job_id:
            _save_state(serial, state)
        dead_elapsed = int(max(0.0, now - float(dead_since)))

    metrics = {
        "monkey_alive": monkey_alive,
        "watchdog_alive": watchdog_alive or restarted,
        "monkey_count": len(monkey_matches),
        "monkey_pid": monkey_matches[0]["pid"] if monkey_matches else "",
        "restarted": restarted,
        "blacklist_restored": blacklist_restored,
        "monkey_dead_elapsed_seconds": dead_elapsed,
        "max_monkey_dead_seconds": max_dead,
    }

    if not monkey_alive and max_dead > 0 and dead_elapsed >= max_dead:
        output_result(
            False,
            patrol_fail=True,
            error_message=(
                f"Monkey process dead for {dead_elapsed}s "
                f"(exceeded {max_dead}s) while watchdog running"
            ),
            metrics=metrics,
        )
        sys.exit(1)

    output_result(True, metrics=metrics)


if __name__ == "__main__":
    main()
