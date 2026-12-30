# -*- coding: utf-8 -*-
"""aimonkey 统一变体包（#4736）：按设备 Android SDK 选择 APK 变体。

- 两族脚本树内的 ``_aimonkey_variant.py`` 必须逐字节一致（共享契约的拷贝）；
- ``variants.json`` 按 ``ro.build.version.sdk`` exact-match 选择 APK；
- 缺 SDK / 无匹配 / 多匹配 / 坏 manifest / 路径越界均 fail-closed；
- 无 ``variants.json`` 的旧布局兼容根 ``aimonkey.apk``；
- ``monkey_resource_push`` 与 ``monkey_test`` 推送选中变体到
  ``/data/local/tmp/monkey.apk`` 并在 metrics 留痕。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_AGENT_DIR = Path(__file__).resolve().parents[1]
_SCRIPTS = _AGENT_DIR / "scripts"
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))


def _load(name: str, path: Path):
    sys.path.insert(0, str(path.parent))
    try:
        for mod_name in ("_adb", "_aimonkey_variant"):
            sys.modules.pop(mod_name, None)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for mod_name in ("_adb", "_aimonkey_variant"):
            sys.modules.pop(mod_name, None)
        sys.path.remove(str(path.parent))


def _load_variant_helper():
    return _load(
        "aimonkey_variant_helper",
        _SCRIPTS / "monkey_resource_push" / "_aimonkey_variant.py",
    )


def _variants_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "AIMonkeyTest_20261230"
    bundle.mkdir()
    for name in ("aim", "aim.jar", "MonkeyTestAi.sh", "blacklist.txt"):
        (bundle / name).write_text("x", encoding="utf-8")
    (bundle / "aimwd").write_text("#!/bin/sh\n", encoding="utf-8")
    (bundle / "MonkeyTest.py").write_text("# entry\n", encoding="utf-8")
    for variant, content in (("android-16", "OLD-APK"), ("android-17", "NEW-APK")):
        d = bundle / "variants" / variant
        d.mkdir(parents=True)
        (d / "aimonkey.apk").write_bytes(content.encode())
    (bundle / "variants.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "variants": [
                    {
                        "id": "android-16",
                        "match": {"android_sdk": {"max": 36}},
                        "apk": "variants/android-16/aimonkey.apk",
                    },
                    {
                        "id": "android-17",
                        "match": {"android_sdk": {"min": 37, "max": 37}},
                        "apk": "variants/android-17/aimonkey.apk",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return bundle


def test_variant_helper_identical_across_script_trees():
    a = _SCRIPTS / "monkey_resource_push" / "_aimonkey_variant.py"
    b = _SCRIPTS / "monkey_test" / "_aimonkey_variant.py"
    assert a.read_bytes() == b.read_bytes(), (
        "monkey_resource_push 与 monkey_test 的 _aimonkey_variant.py 发生漂移；两族共用同一份契约"
    )


def test_select_apk_by_android_sdk(tmp_path):
    helper = _load_variant_helper()
    bundle = _variants_bundle(tmp_path)

    vid, apk = helper.select_apk(bundle, 36)
    assert vid == "android-16"
    assert apk.read_bytes() == b"OLD-APK"

    vid, apk = helper.select_apk(bundle, 37)
    assert vid == "android-17"
    assert apk.read_bytes() == b"NEW-APK"

    # SDK 边界：未来未知 SDK 必须 fail-closed 而不是猜一个变体
    for bad_sdk in (None, 38, 0):
        with pytest.raises(helper.AimonkeyVariantError):
            helper.select_apk(bundle, bad_sdk)


def test_select_apk_fail_closed_on_bad_manifest(tmp_path):
    helper = _load_variant_helper()
    bundle = _variants_bundle(tmp_path)

    (bundle / "variants.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(helper.AimonkeyVariantError):
        helper.select_apk(bundle, 36)

    (bundle / "variants.json").write_text(json.dumps({"variants": []}), encoding="utf-8")
    with pytest.raises(helper.AimonkeyVariantError):
        helper.select_apk(bundle, 36)

    # 声明指向不存在的 APK 必须拒绝
    (bundle / "variants.json").write_text(
        json.dumps(
            {
                "variants": [
                    {
                        "id": "android-16",
                        "match": {"android_sdk": {"max": 36}},
                        "apk": "variants/android-16/missing.apk",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(helper.AimonkeyVariantError):
        helper.select_apk(bundle, 36)

    # 越界路径必须拒绝
    (bundle / "variants.json").write_text(
        json.dumps(
            {
                "variants": [
                    {
                        "id": "android-16",
                        "match": {"android_sdk": {"max": 36}},
                        "apk": "../../etc/passwd",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(helper.AimonkeyVariantError):
        helper.select_apk(bundle, 36)


def test_select_apk_overlapping_match_is_rejected(tmp_path):
    helper = _load_variant_helper()
    bundle = _variants_bundle(tmp_path)
    (bundle / "variants.json").write_text(
        json.dumps(
            {
                "variants": [
                    {
                        "id": "a",
                        "match": {"android_sdk": {"max": 36}},
                        "apk": "variants/android-16/aimonkey.apk",
                    },
                    {
                        "id": "b",
                        "match": {"android_sdk": {"min": 36}},
                        "apk": "variants/android-17/aimonkey.apk",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(helper.AimonkeyVariantError):
        helper.select_apk(bundle, 36)


def test_select_apk_legacy_root_layout_still_supported(tmp_path):
    helper = _load_variant_helper()
    bundle = tmp_path / "legacy"
    bundle.mkdir()
    (bundle / "aimonkey.apk").write_bytes(b"LEGACY")
    vid, apk = helper.select_apk(bundle, None)
    assert vid == "legacy-root"
    assert apk == bundle / "aimonkey.apk"


def test_parse_android_sdk():
    helper = _load_variant_helper()
    assert helper.parse_android_sdk("36") == 36
    assert helper.parse_android_sdk(" 37\r\n") == 37
    assert helper.parse_android_sdk("") is None
    assert helper.parse_android_sdk("abc") is None
    assert helper.parse_android_sdk(None) is None


def _run_resource_push(monkeypatch, tmp_path, sdk_raw: str):
    mod = _load(
        "monkey_resource_push_variant",
        _SCRIPTS / "monkey_resource_push" / "monkey_resource_push.py",
    )
    bundle = _variants_bundle(tmp_path)
    pushes: list[tuple[str, str]] = []
    shells: list[str] = []
    captured: dict = {}

    monkeypatch.setattr(mod, "device_serial", lambda: "SER-V")
    monkeypatch.setattr(mod, "params", lambda: {"aimonkey_dir": str(bundle), "push_resources": False})
    monkeypatch.setattr(mod, "_resolve_aimonkey_dir", lambda cfg: Path(cfg["aimonkey_dir"]))

    def fake_shell(_serial, cmd, timeout=30):
        shells.append(cmd)
        if "getprop ro.build.version.sdk" in cmd:
            return (0, sdk_raw)
        return (0, "")

    monkeypatch.setattr(mod, "_shell", fake_shell)
    monkeypatch.setattr(
        mod,
        "_push",
        lambda _s, local, remote, timeout=60: pushes.append((local, remote)) or True,
    )
    monkeypatch.setattr(mod, "_file_exists", lambda _s, _p: True)
    monkeypatch.setattr(mod, "_file_size", lambda _s, _p: 100)
    monkeypatch.setattr(
        mod,
        "output_result",
        lambda ok, error_message=None, metrics=None: captured.update(
            {"success": ok, "error_message": error_message, "metrics": metrics or {}}
        ),
    )

    exited = False
    try:
        mod.main()
    except SystemExit:
        exited = True
    return captured, exited, pushes, bundle


@pytest.mark.parametrize(
    "sdk_raw,variant,apk_rel",
    [
        ("36\n", "android-16", "variants/android-16/aimonkey.apk"),
        ("37\n", "android-17", "variants/android-17/aimonkey.apk"),
    ],
)
def test_resource_push_selects_apk_variant_by_sdk(monkeypatch, tmp_path, sdk_raw, variant, apk_rel):
    out, exited, pushes, bundle = _run_resource_push(monkeypatch, tmp_path, sdk_raw)
    assert exited is False
    assert out["success"] is True
    apk_push = [(l, r) for l, r in pushes if r == "/data/local/tmp/monkey.apk"]
    assert len(apk_push) == 1
    assert apk_push[0][0] == str(bundle / apk_rel)
    assert out["metrics"]["aimonkey_variant"] == variant
    assert out["metrics"]["device_android_sdk"] == int(sdk_raw.strip())
    assert out["metrics"]["aimonkey_apk_sha256"] == _load_variant_helper().sha256_file(bundle / apk_rel)


def test_resource_push_unknown_sdk_fails_closed_before_push(monkeypatch, tmp_path):
    out, exited, pushes, _bundle = _run_resource_push(monkeypatch, tmp_path, "38")
    assert exited is True
    assert out["success"] is False
    assert "variant selection failed" in out["error_message"]
    assert not any(r == "/data/local/tmp/monkey.apk" for _l, r in pushes)


def test_resource_push_missing_sdk_fails_closed(monkeypatch, tmp_path):
    out, exited, pushes, _bundle = _run_resource_push(monkeypatch, tmp_path, "")
    assert exited is True
    assert out["success"] is False
    assert "SDK" in out["error_message"]
    assert not any(r == "/data/local/tmp/monkey.apk" for _l, r in pushes)


@pytest.mark.parametrize(
    "sdk_raw,variant,apk_rel",
    [
        ("36\n", "android-16", "variants/android-16/aimonkey.apk"),
        ("37\n", "android-17", "variants/android-17/aimonkey.apk"),
    ],
)
def test_monkey_test_selects_apk_variant_by_sdk(monkeypatch, tmp_path, sdk_raw, variant, apk_rel):
    mod = _load(
        "monkey_test_variant",
        _SCRIPTS / "monkey_test" / "monkey_test.py",
    )
    bundle = _variants_bundle(tmp_path)
    pushes: list[tuple[str, str]] = []
    captured: dict = {}

    monkeypatch.setattr(mod, "device_serial", lambda: "SER-MT")
    monkeypatch.setattr(mod, "params", lambda: {"aimonkey_dir": str(bundle), "push_resources": False})
    monkeypatch.setattr(mod, "_resolve_aimonkey_dir", lambda cfg: Path(cfg["aimonkey_dir"]))

    def fake_shell(_serial, cmd, timeout=30):
        if "ro.product.model" in cmd:
            return (0, "P532AA")
        if "ro.build.version.sdk" in cmd:
            return (0, sdk_raw)
        if "test -s /data/local/tmp/aimwd" in cmd:
            return (0, "OK")
        return (0, "")

    monkeypatch.setattr(mod, "_shell", fake_shell)
    monkeypatch.setattr(
        mod,
        "_push_file",
        lambda _s, local, remote, timeout=60: pushes.append((local, remote)) or True,
    )
    monkeypatch.setattr(mod, "_wait_ps_process", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        mod,
        "output_result",
        lambda ok, error_message=None, metrics=None: captured.update(
            {"success": ok, "error_message": error_message, "metrics": metrics or {}}
        ),
    )

    mod.main()

    assert captured["success"] is True
    apk_push = [(l, r) for l, r in pushes if r == "/data/local/tmp/monkey.apk"]
    assert len(apk_push) == 1
    assert apk_push[0][0] == str(bundle / apk_rel)
    assert captured["metrics"]["aimonkey_variant"] == variant
    assert captured["metrics"]["device_android_sdk"] == int(sdk_raw.strip())
    assert captured["metrics"]["aimonkey_apk_sha256"] == _load_variant_helper().sha256_file(bundle / apk_rel)


def test_monkey_test_missing_sdk_fails_closed(monkeypatch, tmp_path):
    mod = _load("monkey_test_variant_missing", _SCRIPTS / "monkey_test" / "monkey_test.py")
    bundle = _variants_bundle(tmp_path)
    pushes: list[tuple[str, str]] = []
    captured: dict = {}

    monkeypatch.setattr(mod, "device_serial", lambda: "SER-MT")
    monkeypatch.setattr(mod, "params", lambda: {"aimonkey_dir": str(bundle), "push_resources": False})
    monkeypatch.setattr(mod, "_resolve_aimonkey_dir", lambda cfg: Path(cfg["aimonkey_dir"]))
    monkeypatch.setattr(
        mod,
        "_shell",
        lambda _s, cmd, timeout=30: (0, "P532AA") if "ro.product.model" in cmd else (0, ""),
    )
    monkeypatch.setattr(
        mod,
        "_push_file",
        lambda _s, local, remote, timeout=60: pushes.append((local, remote)) or True,
    )
    monkeypatch.setattr(
        mod,
        "output_result",
        lambda ok, error_message=None, metrics=None: captured.update(
            {"success": ok, "error_message": error_message, "metrics": metrics or {}}
        ),
    )

    mod.main()

    assert captured["success"] is False
    assert "SDK" in captured["error_message"]
    assert not pushes
