"""Lightweight ADB & progress helpers for teardown_network@1.0.0."""

from __future__ import annotations

import json
import os
import subprocess
import sys


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def adb_path() -> str:
    return env("STP_ADB_PATH", "adb")


def device_serial() -> str:
    serial = env("STP_DEVICE_SERIAL", "")
    if not serial:
        raise RuntimeError("STP_DEVICE_SERIAL is not set")
    return serial


def adb_shell_quiet(command: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [adb_path(), "-s", device_serial(), "shell", command],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def params() -> dict:
    raw = env("STP_STEP_PARAMS", "{}")
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def session_env() -> dict:
    raw = env("STP_NETWORK_SESSION", "")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def progress_stamp(payload: dict) -> None:
    print("PROGRESS: " + json.dumps(payload, ensure_ascii=False), file=sys.stderr, flush=True)


def output_result(success: bool, **kwargs) -> None:
    payload = {"success": bool(success), **kwargs}
    print(json.dumps(payload, ensure_ascii=False), flush=True)
