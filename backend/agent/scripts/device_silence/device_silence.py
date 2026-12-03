"""Mute / unmute ONE Android device via ADB (recipe from silence_android.yml).

v1.0.0：对齐 ``/data/apk-repo/incoming/silence_android.yml``——四路
``cmd media_session volume``（NOTIFICATION/ALARM/MUSIC/RING）核验、静音时发
``KEYCODE_VOLUME_MUTE``、``cmd notification set_dnd none``，并对已安装的
DeskClock 包把 ``timer_ringtone`` 置空（取消静音时删掉该键，回退默认铃声）。
BUSY / Monkey 设备亦可调用（设备页批量入口不因 BUSY 跳过）。

Environment:
    STP_DEVICE_SERIAL     (required)
    STP_ADB_PATH          (default adb)

STP_STEP_PARAMS schema:
    enabled : bool  (required) true=静音，false=取消静音并恢复中档音量
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

_PROGRESS_PREFIX = "PROGRESS "

_STREAM_RING = 2
_STREAM_MUSIC = 3
_STREAM_ALARM = 4
_STREAM_NOTIFICATION = 5

_MUTE_TARGETS: Tuple[Tuple[int, int, str], ...] = (
    (_STREAM_NOTIFICATION, 0, "STREAM_NOTIFICATION"),
    (_STREAM_ALARM, 1, "STREAM_ALARM"),
    (_STREAM_MUSIC, 0, "STREAM_MUSIC"),
    (_STREAM_RING, 0, "STREAM_RING"),
)

_UNMUTE_TARGETS: Tuple[Tuple[int, int, str], ...] = (
    (_STREAM_NOTIFICATION, 8, "STREAM_NOTIFICATION"),
    (_STREAM_ALARM, 7, "STREAM_ALARM"),
    (_STREAM_MUSIC, 8, "STREAM_MUSIC"),
    (_STREAM_RING, 8, "STREAM_RING"),
)

_CLOCK_PACKAGES = (
    "com.google.android.deskclock",
    "com.android.deskclock",
    "com.transsion.deskclock",
)

_VOLUME_RE = re.compile(r"volume is (\d+)")
_ADB_TIMEOUT_S = 15


def _progress_stamp(seq: int, **fields) -> str:
    payload = {"seq": seq, "step": "device_silence", **fields}
    return _PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False)


def _emit_progress(seq: List[int], **fields) -> None:
    seq[0] += 1
    sys.stderr.write(_progress_stamp(seq[0], **fields) + "\n")
    sys.stderr.flush()


def _step_params() -> dict:
    raw = os.environ.get("STP_STEP_PARAMS", "{}")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _output(success: bool, **kwargs) -> None:
    payload = {"success": success, "skipped": False, **kwargs}
    print(json.dumps(payload, ensure_ascii=False))


def _as_bool(value, default: Optional[bool] = None) -> Optional[bool]:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\r", " ")).strip()


def _adb(
    adb_path: str,
    serial: str,
    args: Sequence[str],
    *,
    timeout: float = _ADB_TIMEOUT_S,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [adb_path, "-s", serial, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def _adb_shell(
    adb_path: str,
    serial: str,
    shell_cmd: str,
    *,
    timeout: float = _ADB_TIMEOUT_S,
) -> subprocess.CompletedProcess:
    return _adb(adb_path, serial, ["shell", shell_cmd], timeout=timeout)


def _parse_volume(get_output: str) -> Optional[int]:
    match = _VOLUME_RE.search(_one_line(get_output))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _set_stream_volume(
    adb_path: str,
    serial: str,
    stream: int,
    target: int,
    stream_name: str,
    *,
    mute: bool,
) -> Optional[str]:
    set_out = _adb_shell(
        adb_path,
        serial,
        f"cmd media_session volume --stream {stream} --set {target}",
    )
    current: Optional[int] = None
    get_line = ""
    for _ in range(3):
        get_out = _adb_shell(
            adb_path,
            serial,
            f"cmd media_session volume --stream {stream} --get",
        )
        get_line = _one_line((get_out.stdout or "") + " " + (get_out.stderr or ""))
        current = _parse_volume(get_line)
        if current is None:
            time.sleep(1)
            continue
        if mute and current <= target:
            return None
        if (not mute) and current >= target:
            return None
        time.sleep(1)

    set_line = _one_line((set_out.stdout or "") + " " + (set_out.stderr or ""))
    return (
        f"volume_verify_fail stream={stream_name}({stream}) "
        f"target={target} current={current if current is not None else 'unknown'} "
        f"set={set_line[:80]} get={get_line[:80]}"
    )


def _package_installed(adb_path: str, serial: str, pkg: str) -> bool:
    out = _adb_shell(adb_path, serial, f"pm path {pkg}")
    text = (out.stdout or "").replace("\r", "")
    return any(line.startswith("package:") for line in text.splitlines())


def _pref_candidates(pkg: str) -> Tuple[str, ...]:
    return (
        f"/data/user_de/0/{pkg}/shared_prefs/{pkg}_preferences.xml",
        f"/data/data/{pkg}/shared_prefs/{pkg}_preferences.xml",
    )


def _remote_file_exists(adb_path: str, serial: str, path: str) -> bool:
    out = _adb_shell(adb_path, serial, f"test -f '{path}' && echo EXISTS")
    return "EXISTS" in (out.stdout or "")


def _package_uid(adb_path: str, serial: str, pkg: str) -> Optional[str]:
    out = _adb_shell(adb_path, serial, f"cmd package list packages -U {pkg}")
    match = re.search(r"uid:(\d+)", (out.stdout or "").replace("\r", ""))
    return match.group(1) if match else None


def _push_text(adb_path: str, serial: str, remote: str, content: str) -> bool:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tmp:
        tmp.write(content)
        local = tmp.name
    try:
        completed = _adb(adb_path, serial, ["push", local, remote], timeout=30)
        return completed.returncode == 0
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def _pull_text(adb_path: str, serial: str, remote: str) -> Optional[str]:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tmp:
        local = tmp.name
    try:
        completed = _adb(adb_path, serial, ["pull", remote, local], timeout=30)
        if completed.returncode != 0:
            return None
        return Path(local).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def _force_stop(adb_path: str, serial: str, pkg: str) -> None:
    _adb_shell(adb_path, serial, f"am force-stop {pkg}")


def _set_clock_timer_silent(adb_path: str, serial: str, pkg: str) -> Optional[str]:
    pref: Optional[str] = None
    for candidate in _pref_candidates(pkg):
        if _remote_file_exists(adb_path, serial, candidate):
            pref = candidate
            break

    if pref is None:
        pref = _pref_candidates(pkg)[0]
        _adb_shell(
            adb_path,
            serial,
            f"mkdir -p '/data/user_de/0/{pkg}/shared_prefs'",
        )
        content = (
            "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n"
            "<map>\n"
            '    <string name="timer_ringtone"></string>\n'
            '    <boolean name="timer_vibrate" value="false" />\n'
            "</map>\n"
        )
        if not _push_text(adb_path, serial, pref, content):
            return f"timer_silent_fail pkg={pkg} reason=create_push_failed"
    else:
        _force_stop(adb_path, serial, pkg)
        existing = _pull_text(adb_path, serial, pref)
        if existing is None:
            return f"timer_silent_fail pkg={pkg} reason=pull_failed"
        lines = [
            line
            for line in existing.splitlines()
            if 'name="timer_ringtone"' not in line and 'name="timer_vibrate"' not in line
        ]
        rewritten: List[str] = []
        inserted = False
        for line in lines:
            if (not inserted) and "</map>" in line:
                rewritten.append('    <string name="timer_ringtone"></string>')
                rewritten.append('    <boolean name="timer_vibrate" value="false" />')
                inserted = True
            rewritten.append(line)
        if not inserted:
            rewritten.append('    <string name="timer_ringtone"></string>')
            rewritten.append('    <boolean name="timer_vibrate" value="false" />')
            rewritten.append("</map>")
        if not _push_text(adb_path, serial, pref, "\n".join(rewritten) + "\n"):
            return f"timer_silent_fail pkg={pkg} reason=push_failed"

    uid = _package_uid(adb_path, serial, pkg)
    if uid:
        _adb_shell(adb_path, serial, f"chown '{uid}:{uid}' '{pref}'; chmod 660 '{pref}'")
    _force_stop(adb_path, serial, pkg)

    ringtone = _one_line(
        (_adb_shell(adb_path, serial, f"grep -F 'name=\"timer_ringtone\"' '{pref}'").stdout or "")
    )
    vibrate = _one_line(
        (_adb_shell(adb_path, serial, f"grep -F 'name=\"timer_vibrate\"' '{pref}'").stdout or "")
    )
    if '<string name="timer_ringtone"></string>' in ringtone and 'timer_vibrate" value="false"' in vibrate:
        return None
    return (
        f"timer_silent_fail pkg={pkg} ringtone={ringtone[:60] or 'missing'} "
        f"vibrate={vibrate[:60] or 'missing'}"
    )


def _clear_clock_timer_silent(adb_path: str, serial: str, pkg: str) -> Optional[str]:
    pref: Optional[str] = None
    for candidate in _pref_candidates(pkg):
        if _remote_file_exists(adb_path, serial, candidate):
            pref = candidate
            break
    if pref is None:
        return None

    _force_stop(adb_path, serial, pkg)
    existing = _pull_text(adb_path, serial, pref)
    if existing is None:
        return f"timer_restore_fail pkg={pkg} reason=pull_failed"

    lines = [
        line
        for line in existing.splitlines()
        if 'name="timer_ringtone"' not in line and 'name="timer_vibrate"' not in line
    ]
    if not _push_text(adb_path, serial, pref, "\n".join(lines) + ("\n" if lines else "")):
        return f"timer_restore_fail pkg={pkg} reason=push_failed"

    uid = _package_uid(adb_path, serial, pkg)
    if uid:
        _adb_shell(adb_path, serial, f"chown '{uid}:{uid}' '{pref}'; chmod 660 '{pref}'")
    _force_stop(adb_path, serial, pkg)
    return None


def main() -> int:
    serial = (os.environ.get("STP_DEVICE_SERIAL") or "").strip()
    if not serial:
        _output(False, error_message="STP_DEVICE_SERIAL is required")
        return 1

    adb_path = (os.environ.get("STP_ADB_PATH") or "adb").strip() or "adb"
    params = _step_params()
    enabled = _as_bool(params.get("enabled"), None)
    if enabled is None:
        _output(False, error_message="STP_STEP_PARAMS.enabled must be a bool")
        return 1

    seq = [0]
    _emit_progress(seq, stage="start", enabled=enabled, serial=serial)

    errors: List[str] = []
    targets = _MUTE_TARGETS if enabled else _UNMUTE_TARGETS
    for stream, target, name in targets:
        err = _set_stream_volume(
            adb_path, serial, stream, target, name, mute=enabled
        )
        if err:
            errors.append(err)
        else:
            _emit_progress(
                seq, stage="volume_ok", stream=name, target=target, mute=enabled
            )

    if enabled:
        mute_out = _adb_shell(adb_path, serial, "input keyevent KEYCODE_VOLUME_MUTE")
        mute_line = _one_line((mute_out.stdout or "") + " " + (mute_out.stderr or ""))
        _emit_progress(
            seq,
            stage="mute_keyevent",
            ok=not mute_line,
            detail=mute_line[:120] or None,
        )

    dnd_set = _adb_shell(adb_path, serial, "cmd notification set_dnd none")
    zen = _one_line(
        (_adb_shell(adb_path, serial, "settings get global zen_mode").stdout or "")
    )
    _emit_progress(
        seq,
        stage="dnd",
        zen_mode=zen or "unknown",
        set_output=_one_line((dnd_set.stdout or "") + " " + (dnd_set.stderr or ""))[:80]
        or None,
    )

    for pkg in _CLOCK_PACKAGES:
        if not _package_installed(adb_path, serial, pkg):
            continue
        if enabled:
            err = _set_clock_timer_silent(adb_path, serial, pkg)
        else:
            err = _clear_clock_timer_silent(adb_path, serial, pkg)
        if err:
            errors.append(err)
        else:
            _emit_progress(seq, stage="clock_pref", pkg=pkg, muted=enabled)

    if errors:
        _output(
            False,
            error_message="; ".join(errors)[:500],
            enabled=enabled,
            metrics={"error_count": len(errors)},
        )
        return 1

    _emit_progress(seq, stage="done", enabled=enabled)
    _output(True, enabled=enabled, metrics={"streams": len(targets)})
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.TimeoutExpired:
        _output(False, error_message="adb timeout")
        raise SystemExit(1)
    except Exception as exc:  # noqa: BLE001 — script boundary
        _output(False, error_message=str(exc)[:500])
        raise SystemExit(1)
