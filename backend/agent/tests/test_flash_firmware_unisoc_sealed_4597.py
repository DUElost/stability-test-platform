"""#4597 回归：flash_firmware_unisoc@1.0.10 封包固件 deltanv 回退与刷前镜像预检。

本文件**不挂** ``identity_ensure_firmware`` autouse mock（该 mock 令 local_dir ==
source_dir，会把「已封包 fastboot profile 缺 deltanv.bin」整类缺陷遮蔽成静绿）：
每个用例都显式构造可区分的本地缓存目录与源固件目录，并真实驱动 ``run()``。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from backend.agent.firmware_cache import FirmwareCacheError

_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts" / "flash_firmware_unisoc" / "flash_firmware_unisoc.py"
)


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("flash_firmware_unisoc_sealed_4597", _SCRIPT)
    assert spec and spec.loader, f"cannot locate {_SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeDev:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, argv, timeout=60, check=False):
        self.calls.append(list(argv))
        out = "device\n" if argv[:1] == ["get-state"] else "1\n"
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=out, stderr="")


class _StampProgress:
    def __init__(self) -> None:
        self.stamps: list[dict[str, Any]] = []

    def stamp(self, **fields) -> None:
        self.stamps.append(fields)


def _write(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _make_dirs(tmp_path: Path, *, source_images: tuple[str, ...], local_images: tuple[str, ...]):
    """构造可区分的源固件目录（NFS）与本地缓存目录（sealed fastboot profile 子集）。"""
    src = tmp_path / "nfs_fw"
    local = tmp_path / "cache_local"
    manifest = {
        "version": "v2",
        "family": "A57",
        "version_prop": "ro.build.sw_internal_version",
    }
    entries = [
        {"id": "BOOT", "file": "boot.img", "partitions": ["boot_a"]},
        {
            "id": "Modem_LTE_DELTANV",
            "file": "deltanv.bin",
            "partitions": ["l_deltanv_a"],
            "preserve": True,
        },
    ]
    for root in (src, local):
        (root / "images").mkdir(parents=True, exist_ok=True)
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (src / "images" / "plan.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")
    for name in source_images:
        _write(src / "images" / name)
    for name in local_images:
        _write(local / "images" / name)
    assert src.resolve() != local.resolve()
    return src, local, manifest, entries


def _load_cache_api_into(local: Path):
    @contextmanager
    def ensure(source_dir, profile, **kwargs) -> Iterator[SimpleNamespace]:
        assert profile == "unisoc_fastboot"
        assert Path(source_dir).resolve() != local.resolve(), (
            "sealed cache local_dir must be distinct from the source firmware dir"
        )
        yield SimpleNamespace(
            local_dir=local,
            cache_key="sealed_4597",
            sealed=True,
            profile=profile,
            tier="primary",
            hit=False,
            total_bytes=0,
            fallback_reason=None,
            permit_degraded=False,
        )

    def _load():
        return ensure, FirmwareCacheError, 1, None

    return _load


def _drive(mod, monkeypatch, tmp_path: Path, src: Path, local: Path, manifest: dict,
           entries: list, *, args_extra: dict | None = None):
    dev = _FakeDev()
    fb = SimpleNamespace()
    progress = _StampProgress()
    flashed: list[tuple[str, str]] = []
    lock_calls: list[str] = []

    monkeypatch.delenv("STP_CRITICAL_SECTION_REQUIRED", raising=False)
    monkeypatch.setattr(mod, "_load_firmware_cache_api", _load_cache_api_into(local))
    monkeypatch.setattr(mod, "resolve_fastboot", lambda: "/bin/fastboot")
    monkeypatch.setattr(mod, "probe_device", lambda serial, args, p, log: ("adb", dev, None))
    monkeypatch.setattr(
        mod, "resolve_firmware", lambda args, serial, p, log: (str(src), manifest)
    )
    monkeypatch.setattr(mod, "load_plan", lambda fw, m: entries)
    monkeypatch.setattr(
        mod,
        "getprop",
        lambda cmd, name: "v1" if name == "ro.build.sw_internal_version" else "",
    )
    monkeypatch.setattr(mod, "acquire_host_lock", lambda p: lock_calls.append("lock") or 3)
    monkeypatch.setattr(mod, "ensure_root", lambda d, p, log: "0")
    monkeypatch.setattr(mod, "wait_fastboot", lambda serial, p, log, timeout: fb)
    monkeypatch.setattr(mod, "boot_slot", lambda serial, p, log: "a")
    monkeypatch.setattr(mod, "reboot_out_of_fastboot", lambda f, p, log: None)
    monkeypatch.setattr(
        mod, "wait_boot", lambda serial, p, log, timeout: {"boot_completed": True}
    )
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=mod.time.time, sleep=lambda s: None))
    monkeypatch.setattr(
        mod,
        "_flash_stream",
        lambda part, path, serial, timeout, p, idx, total, log: flashed.append((part, path)),
    )

    args = {
        "firmware_dir": str(src),
        "force": True,
        "wipe": False,
        "verify_version": False,
        "flash_spl": "never",
    }
    if args_extra:
        args.update(args_extra)
    return mod, args, dev, progress, flashed, lock_calls


def test_old_sealed_profile_falls_back_to_source_for_deltanv(
    mod, monkeypatch, tmp_path
):
    """存量已封包 fastboot profile 缺 deltanv.bin：回退源固件目录取镜像并完成刷写。"""
    src, local, manifest, entries = _make_dirs(
        tmp_path,
        source_images=("boot.img", "deltanv.bin"),
        local_images=("boot.img",),
    )
    mod, args, dev, progress, flashed, lock_calls = _drive(
        mod, monkeypatch, tmp_path, src, local, manifest, entries
    )
    result = mod.run(args, "SERIAL", progress, [])

    assert lock_calls == ["lock"]
    assert result["metrics"]["firmware_dir"] == str(local)
    assert result["metrics"]["source_firmware_dir"] == str(src)
    assert result["metrics"]["image_preflight"] == {"partitions": 2, "missing": 0}
    assert flashed == [
        ("boot_a", str(local / "images" / "boot.img")),
        ("l_deltanv_a", str(src / "images" / "deltanv.bin")),
    ]
    assert "image-preflight" in [s.get("stage") for s in progress.stamps]
    # 进 fastboot 之前已完成预检：reboot bootloader 发生在镜像解析之后
    assert ["reboot", "bootloader"] in dev.calls


def test_missing_image_fails_preflight_before_fastboot(mod, monkeypatch, tmp_path):
    """缺镜像时在取锁/reboot bootloader 之前 fail-fast，绝不把设备留在 fastboot。"""
    src, local, manifest, entries = _make_dirs(
        tmp_path,
        source_images=("deltanv.bin",),   # 缺 boot.img
        local_images=("deltanv.bin",),    # 本地缓存同样缺 boot.img
    )
    mod, args, dev, progress, flashed, lock_calls = _drive(
        mod, monkeypatch, tmp_path, src, local, manifest, entries
    )
    with pytest.raises(RuntimeError, match="required firmware images missing before flash"):
        mod.run(args, "SERIAL", progress, [])

    assert lock_calls == []
    assert flashed == []
    assert not any(c[:1] == ["reboot"] for c in dev.calls)
    stages = [s.get("stage") for s in progress.stamps]
    assert "image-preflight" in stages
    assert "reboot-bootloader" not in stages


def test_flash_deltanv_false_allows_missing_deltanv(mod, monkeypatch, tmp_path):
    """flash_deltanv=false：deltanv 被跳过，缺 deltanv.bin 不拦预检也不触发刷写。"""
    src, local, manifest, entries = _make_dirs(
        tmp_path,
        source_images=("boot.img",),
        local_images=("boot.img",),
    )
    # 默认（flash_deltanv=true）必须因缺 deltanv.bin 拒绝
    with pytest.raises(RuntimeError, match="deltanv"):
        mod.preflight_required_images(str(local), entries, {}, _StampProgress(), [])

    mod, args, dev, progress, flashed, lock_calls = _drive(
        mod,
        monkeypatch,
        tmp_path,
        src,
        local,
        manifest,
        entries,
        args_extra={"flash_deltanv": False},
    )
    result = mod.run(args, "SERIAL", progress, [])
    assert lock_calls == ["lock"]
    assert result["metrics"]["image_preflight"] == {"partitions": 1, "missing": 0}
    assert flashed == [("boot_a", str(local / "images" / "boot.img"))]
