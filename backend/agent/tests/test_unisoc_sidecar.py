"""展锐无 tar.gz 节流 JE/ANR 侧车采集（dropbox_detail.txt / crash_logcat.txt）单元测试。"""

from __future__ import annotations

import gzip
import io
import json
import shutil
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.aee.scan_scope import build_unisoc_scoped_scan_root
from backend.agent.aee.unisoc_reconciler import UnisocUniviewReconciler
from backend.agent.aee.unisoc_sidecar import (
    CRASH_LOGCAT_FILENAME,
    DROPBOX_DETAIL_FILENAME,
    _classify_throttled_kind,
    _filter_crash_logcat_lines,
    _parse_occurrence_epoch,
    _parse_occurrence_local_dt,
    _rank_matching_dropbox_entries,
    _select_matching_dropbox_entry,
    capture_throttled_sidecars,
)
from backend.agent.contracts.evidence import UNISOC_EVENT_META_FILENAME

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _tar_gz_bytes(files: Dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue())


def test_classify_throttled_kind_limits_to_je_and_anr():
    assert _classify_throttled_kind("JE.103000004", {}) == "je"
    assert _classify_throttled_kind("JE", {}) == "je"
    assert _classify_throttled_kind("unknown", {"tag": "data_app_crash"}) == "je"
    assert _classify_throttled_kind("unknown", {"tag": "system_server_crash"}) == "je"
    assert _classify_throttled_kind("unknown", {"event_name": "Java Crash"}) == "je"

    assert _classify_throttled_kind("ANR.103000005", {}) == "anr"
    assert _classify_throttled_kind("ANR_WS.103000006", {}) == "anr"
    assert _classify_throttled_kind("unknown", {"tag": "system_app_anr"}) == "anr"

    # 严重死机/重启/卡顿/底层异常严格隔离，绝不走轻量侧车
    for orig_dir, folded in [
        ("Reboot.101000001", {"reboot_reason": "ap_watchdog"}),
        ("Assert.102000002", {"event_name": "Modem Assert"}),
        ("SWT.104000001", {"tag": "system_server_watchdog"}),
        ("Jank.105000001", {"event_name": "focus timeout"}),
        ("NE.106000001", {"tag": "data_app_native_crash"}),
        ("KE.107000001", {}),
        ("WCN.108000001", {}),
    ]:
        assert _classify_throttled_kind(orig_dir, folded) is None


def test_parse_occurrence_time_prefers_utc_event_time_and_local_kick():
    # 设备位于非东八区（如 UTC+2）时，event_time 为真实 UTC ms，kick_datetime 为设备本地墙钟
    folded = {
        "kick_datetime": "2026-08-11_19:50:25.382",
        "event_time": 1786470625382,
    }
    assert _parse_occurrence_epoch(folded) == 1786470625.382
    assert _parse_occurrence_local_dt(folded) == datetime(2026, 8, 11, 19, 50, 25)

    # 无 event_time 时按上海时区解析 kick_datetime
    kick_only = {"kick_datetime": "2026-12-19_10:05:00.123"}
    expected_epoch = datetime(2026, 12, 19, 10, 5, 0, tzinfo=_SHANGHAI).timestamp()
    assert _parse_occurrence_epoch(kick_only) == expected_epoch
    assert _parse_occurrence_local_dt(kick_only) == datetime(2026, 12, 19, 10, 5, 0)

    # 无任何时间字段返回 None
    assert _parse_occurrence_epoch({}) is None
    assert _parse_occurrence_local_dt({}) is None


def test_select_matching_dropbox_entry_window_tag_and_fail_closed():
    anchor = 1797645900.0
    listing = "\n".join([
        f"system_app_anr@{int((anchor + 1) * 1000)}.txt",
        f"system_app_crash@{int((anchor + 2) * 1000)}.txt",
        f"data_app_crash@{int((anchor + 5) * 1000)}.txt.gz",
        f"data_app_crash@{int((anchor - 45) * 1000)}.txt",
    ])
    # 无 expected_tag 时按时间差最近命中
    assert _select_matching_dropbox_entry(listing, kind="je", anchor_epoch=anchor) == (
        f"system_app_crash@{int((anchor + 2) * 1000)}.txt",
        False,
    )
    # 带 expected_tag 时优先精确匹配 tag
    assert _select_matching_dropbox_entry(
        listing, kind="je", anchor_epoch=anchor, expected_tag="data_app_crash",
    ) == (f"data_app_crash@{int((anchor + 5) * 1000)}.txt.gz", True)

    # ANR 仅匹配 *anr*
    assert _select_matching_dropbox_entry(listing, kind="anr", anchor_epoch=anchor) == (
        f"system_app_anr@{int((anchor + 1) * 1000)}.txt",
        False,
    )

    # 超出时间窗不匹配
    far_listing = f"data_app_crash@{int((anchor + 60) * 1000)}.txt\n"
    assert _select_matching_dropbox_entry(far_listing, kind="je", anchor_epoch=anchor) is None

    # 无锚点 fail-closed 返回空，绝不乱抓历史文件
    assert _rank_matching_dropbox_entries(listing, kind="je", anchor_epoch=None) == []


def test_filter_crash_logcat_lines_isolates_time_pid_and_proc():
    crash_logcat = "\n".join([
        "--------- beginning of crash",
        "12-19 10:00:00.100  1111  1111 E AndroidRuntime: FATAL EXCEPTION: main",
        "12-19 10:00:00.100  1111  1111 E AndroidRuntime: Process: com.android.launcher3, PID: 1111",
        "12-19 10:00:00.100  1111  1111 E AndroidRuntime: java.lang.NullPointerException: stale",
        "12-19 10:05:01.200  2222  2222 E AndroidRuntime: FATAL EXCEPTION: main",
        "12-19 10:05:01.200  2222  2222 E AndroidRuntime: Process: com.android.launcher3, PID: 2222",
        "12-19 10:05:01.200  2222  2222 E AndroidRuntime: java.lang.IllegalStateException: concurrent",
        "12-19 10:05:02.300  3333  3333 E AndroidRuntime: FATAL EXCEPTION: main",
        "12-19 10:05:02.300  3333  3333 E AndroidRuntime: Process: com.android.music, PID: 3333",
        "12-19 10:05:02.300  3333  3333 E AndroidRuntime: android.app.ForegroundServiceStartNotAllowedException: music",
    ])

    # 1) 精确按时间窗 + pid 切片
    by_pid = _filter_crash_logcat_lines(
        crash_logcat,
        folded={"kick_datetime": "2026-12-19_10:05:00.000", "pid": "3333", "proc": "com.android.music"},
    )
    assert "ForegroundServiceStartNotAllowedException" in by_pid
    assert "NullPointerException" not in by_pid
    assert "IllegalStateException" not in by_pid

    # 2) 无 pid 时按 proc 块精确过滤，不串染同窗其他应用
    by_proc = _filter_crash_logcat_lines(
        crash_logcat,
        folded={"kick_datetime": "2026-12-19_10:05:00.000", "proc": "com.android.music"},
    )
    assert "ForegroundServiceStartNotAllowedException" in by_proc
    assert "IllegalStateException" not in by_proc

    # 3) 时间窗内仅有其他应用崩溃时 fail-closed 返回空
    other_only = _filter_crash_logcat_lines(
        crash_logcat,
        folded={"kick_datetime": "2026-12-19_10:05:00.000", "proc": "com.example.missing"},
    )
    assert other_only == ""

    # 4) 跨年 12-31 23:59:55 -> 01-01 00:00:03 正常命中
    rollover_logcat = (
        "01-01 00:00:03.100  4444  4444 E AndroidRuntime: Process: com.android.music, PID: 4444\n"
        "01-01 00:00:03.100  4444  4444 E AndroidRuntime: java.lang.RuntimeException: new year\n"
    )
    rollover = _filter_crash_logcat_lines(
        rollover_logcat,
        folded={"kick_datetime": "2026-12-31_23:59:55.000", "pid": "4444", "proc": "com.android.music"},
    )
    assert "RuntimeException: new year" in rollover


def test_capture_throttled_sidecars_skips_mismatched_proc_and_gunzips(tmp_path: Path):
    occ_dir = tmp_path / "JE.103000004_20261219_100500"
    occ_dir.mkdir()

    anchor = datetime(2026, 12, 19, 10, 5, 0, tzinfo=_SHANGHAI).timestamp()
    wrong_name = f"data_app_crash@{int((anchor + 1) * 1000)}.txt"
    right_name = f"data_app_crash@{int((anchor + 3) * 1000)}.txt.gz"

    dropbox_dir = tmp_path / "device_dropbox"
    dropbox_dir.mkdir()
    (dropbox_dir / wrong_name).write_text(
        "Process: com.android.launcher3\njava.lang.NullPointerException: wrong app\n",
        encoding="utf-8",
    )
    with gzip.open(dropbox_dir / right_name, "wb") as gz:
        gz.write(
            b"Process: com.android.music\n"
            b"android.app.ForegroundServiceStartNotAllowedException: right app\n"
        )

    calls: List[str] = []

    def shell_fn(cmd: str, _timeout: int) -> Optional[str]:
        calls.append(cmd)
        if "/data/system/dropbox/" in cmd:
            return f"{wrong_name}\n{right_name}\n"
        if "logcat -b crash" in cmd:
            return (
                "12-19 10:05:01.000  9001  9001 E AndroidRuntime: Process: com.android.music, PID: 9001\n"
                "12-19 10:05:01.000  9001  9001 E AndroidRuntime: "
                "android.app.ForegroundServiceStartNotAllowedException: logcat stack\n"
            )
        return None

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        src = dropbox_dir / Path(remote).name
        if not src.is_file():
            return False
        shutil.copy2(src, Path(local) / src.name)
        return True

    outcome = capture_throttled_sidecars(
        occ_dir=occ_dir,
        orig_dir="JE.103000004",
        folded={
            "kick_datetime": "2026-12-19_10:05:00.000",
            "event_time": int(anchor * 1000),
            "pid": "9001",
            "proc": "com.android.music",
            "tag": "data_app_crash",
        },
        shell_fn=shell_fn,
        pull_fn=pull_fn,
    )
    assert outcome == {"dropbox": True, "crash_logcat": True}
    assert "right app" in (occ_dir / DROPBOX_DETAIL_FILENAME).read_text(encoding="utf-8")
    assert "wrong app" not in (occ_dir / DROPBOX_DETAIL_FILENAME).read_text(encoding="utf-8")
    logcat_text = (occ_dir / CRASH_LOGCAT_FILENAME).read_text(encoding="utf-8")
    assert logcat_text.splitlines()[0] == "Process: com.android.music"
    assert "logcat stack" in logcat_text


def test_capture_throttled_sidecars_anr_skips_crash_logcat_and_swallows_errors(tmp_path: Path):
    occ_dir = tmp_path / "ANR.103000005_20261219_100500"
    occ_dir.mkdir()
    anchor = datetime(2026, 12, 19, 10, 5, 0, tzinfo=_SHANGHAI).timestamp()
    anr_name = f"system_app_anr@{int((anchor + 2) * 1000)}.txt"
    dropbox_dir = tmp_path / "dbx"
    dropbox_dir.mkdir()
    (dropbox_dir / anr_name).write_text(
        'Process: com.android.launcher3\n"main" prio=5 tid=1\n  at android.os.MessageQueue.nativePollOnce(Native method)\n',
        encoding="utf-8",
    )
    cmds: List[str] = []

    def shell_fn(cmd: str, _timeout: int) -> Optional[str]:
        cmds.append(cmd)
        if "/data/system/dropbox/" in cmd:
            return f"{anr_name}\n"
        return None

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        shutil.copy2(dropbox_dir / Path(remote).name, Path(local) / Path(remote).name)
        return True

    outcome = capture_throttled_sidecars(
        occ_dir=occ_dir,
        orig_dir="ANR.103000005",
        folded={"kick_datetime": "2026-12-19_10:05:00.000", "proc": "com.android.launcher3"},
        shell_fn=shell_fn,
        pull_fn=pull_fn,
    )
    assert outcome == {"dropbox": True, "crash_logcat": False}
    assert not any("logcat -b crash" in c for c in cmds)
    assert (occ_dir / DROPBOX_DETAIL_FILENAME).is_file()
    assert not (occ_dir / CRASH_LOGCAT_FILENAME).exists()

    # 严重类型不发任何 ADB 命令
    severe_cmds: List[str] = []
    severe_out = capture_throttled_sidecars(
        occ_dir=occ_dir,
        orig_dir="Reboot.101000001",
        folded={"kick_datetime": "2026-12-19_10:05:00.000"},
        shell_fn=lambda c, _t: severe_cmds.append(c) or "",
        pull_fn=lambda *_a: False,
    )
    assert severe_out == {"dropbox": False, "crash_logcat": False}
    assert severe_cmds == []

    # 损坏 gz 与 ADB 失败均安全吞错
    bad_dir = tmp_path / "bad_occ"
    bad_dir.mkdir()
    bad_gz = f"data_app_crash@{int((anchor + 1) * 1000)}.txt.gz"
    (dropbox_dir / bad_gz).write_bytes(b"not-a-valid-gzip")
    err_out = capture_throttled_sidecars(
        occ_dir=bad_dir,
        orig_dir="JE.103000004",
        folded={"kick_datetime": "2026-12-19_10:05:00.000"},
        shell_fn=lambda c, _t: f"{bad_gz}\n" if "dropbox" in c else None,
        pull_fn=pull_fn,
    )
    assert err_out == {"dropbox": False, "crash_logcat": False}


class _RecordingEmitter:
    def __init__(self) -> None:
        self.enqueued: List[Dict[str, Any]] = []
        self._seq = 0

    def prepare(self, *, category, source, path_on_device, detected_at=None, artifact_uri=None, extra=None, **_kw):
        self._seq += 1
        return self._seq, {
            "seq_no": self._seq,
            "category": category,
            "source": source,
            "path_on_device": path_on_device,
            "artifact_uri": artifact_uri,
            "extra": dict(extra or {}),
        }

    def enqueue(self, seq_no: int, envelope: Dict[str, Any]) -> int:
        self.enqueued.append(dict(envelope))
        return int(seq_no)


class _MemStore:
    def __init__(self) -> None:
        self._data: Dict[str, str] = {}

    def get_state(self, key: str, default: str = "") -> str:
        return self._data.get(key, default)

    def set_state(self, key: str, value: str) -> None:
        self._data[key] = value


class _RecordingDleClient:
    def __init__(self) -> None:
        self.created: List[Dict[str, Any]] = []

    def create_local_event(self, **kwargs: Any) -> str:
        self.created.append(dict(kwargs))
        return str(kwargs.get("event_id") or "ev")

    @staticmethod
    def dir_size_bytes(path: Path) -> int:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def test_reconciler_captures_sidecars_only_for_tarless_je_and_s4_hardlinks_them(tmp_path: Path):
    """端到端：无 tar.gz 节流 JE 落盘侧车并经 S4 硬链，有主 tar.gz 的 JE 跳过侧车零额外开销。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dropbox_dir = tmp_path / "dev_dropbox"
    dropbox_dir.mkdir()

    t1 = datetime(2026, 12, 19, 10, 5, 0, tzinfo=_SHANGHAI).timestamp()
    t2 = datetime(2026, 12, 19, 10, 6, 0, tzinfo=_SHANGHAI).timestamp()
    dbx_file = f"data_app_crash@{int((t1 + 1) * 1000)}.txt"
    (dropbox_dir / dbx_file).write_text(
        "Process: com.android.music\n"
        "android.app.ForegroundServiceStartNotAllowedException: Service.startForeground() not allowed\n",
        encoding="utf-8",
    )

    # 目录 1：无主 tar.gz 的节流 JE
    je_throttled = device_uv / "JE.103000004"
    je_throttled.mkdir()
    (je_throttled / "unievent_info").write_text(
        '{"event_id":"103000004","event_name":"Java Crash","event_type":"JE"}\n'
        + json.dumps({
            "kick_datetime": "2026-12-19_10:05:00.100",
            "event_time": int(t1 * 1000),
            "pid": "5555",
            "proc": "com.android.music",
            "tag": "data_app_crash",
        })
        + "\n",
        encoding="utf-8",
    )

    # 目录 2：带主 tar.gz 的正常 JE
    je_with_tar = device_uv / "JE.103000099"
    je_with_tar.mkdir()
    (je_with_tar / "unievent_info").write_text(
        '{"event_id":"103000099","event_name":"Java Crash","event_type":"JE"}\n'
        + json.dumps({
            "kick_datetime": "2026-12-19_10:06:00.100",
            "event_time": int(t2 * 1000),
            "pid": "6666",
            "proc": "com.android.music",
            "tag": "data_app_crash",
        })
        + "\n",
        encoding="utf-8",
    )
    (je_with_tar / "001-2026-12-19_10-06-00.tar.gz").write_bytes(
        _tar_gz_bytes({"DUMPSYS_ACTIVITY": b"tar-payload-bytes"}),
    )

    sidecar_cmds: List[str] = []

    def shell_fn(cmd: str, _timeout: int) -> Optional[str]:
        if "getprop ro.product.name" in cmd:
            return (
                "ro.product.name=P532AA\n"
                "ro.build.display.id=P532a-16-261215V217\n"
                "ro.build.version.incremental=P532a-16-261215V217\n"
                "ro.build.version.release=16\n"
                "ro.internal.build.version=P532a-16-261215V217\n"
                "ro.boot.ddrsize=8192M\n"
                "__STP_DF__\n"
                "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                "/dev/block/dm-51 109659136 7097828 102430236 7% /data/user/0\n"
            )
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            lines = [
                f"drwxrwxrwx 2 root root 3452 2026-12-19 10:06 {d.name}"
                for d in sorted(device_uv.iterdir())
                if d.is_dir()
            ]
            return "\n".join(lines) + "\n__STP_RC__:0\n"
        if cmd.startswith("ls -1 /data/ylog/uniview_exception/"):
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uv / rel
            if not target.is_dir():
                return "__STP_RC__:2\n"
            return "\n".join(sorted(p.name for p in target.iterdir())) + "\n__STP_RC__:0\n"
        if cmd.startswith("cat /data/ylog/uniview_exception/"):
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uv / rel
            return target.read_text(encoding="utf-8") if target.is_file() else ""
        if cmd.startswith("ls /data/ylog/uniview_exception/") and "unievent_info" in cmd:
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uv / rel
            return f"/data/ylog/uniview_exception/{rel}\n" if target.is_file() else ""
        if cmd.startswith("du -sk /data/ylog/uniview_exception/"):
            return "12\t/data/ylog/uniview_exception/x\n"
        if "/data/system/dropbox/" in cmd:
            sidecar_cmds.append(cmd)
            return f"{dbx_file}\n"
        if "logcat -b crash" in cmd:
            sidecar_cmds.append(cmd)
            return (
                "12-19 10:05:00.200  5555  5555 E AndroidRuntime: Process: com.android.music, PID: 5555\n"
                "12-19 10:05:00.200  5555  5555 E AndroidRuntime: "
                "android.app.ForegroundServiceStartNotAllowedException: from logcat\n"
            )
        return ""

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        if remote.startswith("/data/ylog/uniview_exception/"):
            src = device_uv / remote.split("/data/ylog/uniview_exception/", 1)[1]
        elif remote.startswith("/data/system/dropbox/"):
            src = dropbox_dir / Path(remote).name
        else:
            return False
        if not src.exists():
            return False
        dst = Path(local)
        if src.is_dir():
            shutil.copytree(src, dst / src.name, dirs_exist_ok=True)
        else:
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst / src.name)
        return True

    hdd = tmp_path / "hdd"
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_SIDECAR",
        job_id=9101,
        host_id="host-test",
        local_root=hdd,
        run_date_stamp="1219",
        plan_run_id=601,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
    )
    assert rec.tick_once() == 2
    assert len(dle.created) == 2

    by_orig = {}
    for item in dle.created:
        occ = Path(item["local_path"])
        meta = json.loads((occ / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
        by_orig[meta["orig_dir"]] = (occ, meta)

    # 节流 JE：采集了 dropbox_detail.txt + crash_logcat.txt
    throttled_occ, throttled_meta = by_orig["JE.103000004"]
    assert throttled_meta["has_primary_tar"] is False
    assert throttled_meta["dropbox_sidecar_captured"] is True
    assert throttled_meta["crash_logcat_captured"] is True
    assert (throttled_occ / DROPBOX_DETAIL_FILENAME).is_file()
    assert (throttled_occ / CRASH_LOGCAT_FILENAME).is_file()

    # 有主 tar.gz 的 JE：完全跳过侧车采集
    tar_occ, tar_meta = by_orig["JE.103000099"]
    assert tar_meta["has_primary_tar"] is True
    assert tar_meta["dropbox_sidecar_captured"] is False
    assert tar_meta["crash_logcat_captured"] is False
    assert not (tar_occ / DROPBOX_DETAIL_FILENAME).exists()
    assert not (tar_occ / CRASH_LOGCAT_FILENAME).exists()
    # 仅 JE.103000004 触发了一次 dropbox 列举 + 一次 crash logcat 抓取
    assert len(sidecar_cmds) == 2

    # S4 离线扫描树硬链必须保留侧车文件
    scoped = build_unisoc_scoped_scan_root(hdd, tmp_path / "scan_root", 601, ["SN_SIDECAR"])
    staged_dropbox = list(scoped.rglob(DROPBOX_DETAIL_FILENAME))
    staged_logcat = list(scoped.rglob(CRASH_LOGCAT_FILENAME))
    assert len(staged_dropbox) == 1
    assert len(staged_logcat) == 1
