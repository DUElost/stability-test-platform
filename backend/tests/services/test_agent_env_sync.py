import pytest

from backend.services.agent_env_sync import (
    AGENT_PATH_ENV_KEYS,
    PROTECTED_ENV_KEYS,
    RETIRED_ENV_KEYS,
    _AGENT_SCOPED_ENV_KEYS,
    _FLEET_ENV_KEYS,
    _install_dir_env_overrides,
    agent_path_keys_to_verify,
    hot_update_env_overrides,
    merge_env_overrides,
)


@pytest.mark.parametrize("control_value", [None, "", "  "])
def test_g0a_unset_control_root_preserves_every_derived_env_key(monkeypatch, control_value):
    for key in (*_FLEET_ENV_KEYS, *_AGENT_SCOPED_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    if control_value is not None:
        monkeypatch.setenv("STP_CONTROL_PLANE_STORAGE_ROOT", control_value)
    monkeypatch.setenv("STP_LEGACY_LOG_STORAGE_ROOT", "/read-only-old")
    monkeypatch.setenv("STP_AEE_NFS_ROOT", " /mnt/shared ")
    monkeypatch.setenv("LOG_LEVEL", " DEBUG ")
    monkeypatch.setenv("STP_AGENT_SCRIPT_PACKAGES", " strict ")
    monkeypatch.setenv("STP_NFS_ROOT", "/ignored-control-plane-local-value")
    assert hot_update_env_overrides("/opt/agent") == {
        **_install_dir_env_overrides("/opt/agent"),
        "STP_AEE_NFS_ROOT": "/mnt/shared",
        "STP_NFS_ROOT": "/mnt/shared",
        "LOG_LEVEL": "DEBUG",
        "STP_SCRIPT_PACKAGES": "strict",
    }


def test_g0a_split_roots_sync_script_alias_and_verify_new_paths(monkeypatch):
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/log")
    monkeypatch.setenv("STP_CONTROL_PLANE_STORAGE_ROOT", " /control ")
    monkeypatch.setenv("STP_LEGACY_LOG_STORAGE_ROOT", "/old")
    env = hot_update_env_overrides()
    assert {key: env[key] for key in (
        "STP_AEE_NFS_ROOT", "STP_NFS_ROOT", "STP_CONTROL_PLANE_STORAGE_ROOT",
    )} == {
        "STP_AEE_NFS_ROOT": "/log", "STP_NFS_ROOT": "/control",
        "STP_CONTROL_PLANE_STORAGE_ROOT": "/control",
    }
    assert "STP_CONTROL_PLANE_STORAGE_ROOT" in agent_path_keys_to_verify(env)
    assert "STP_LEGACY_LOG_STORAGE_ROOT" not in env


def test_hot_update_env_overrides_uses_install_layout_paths():
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert overrides["AGENT_INSTALL_DIR"] == "/opt/stability-test-agent"
    assert overrides["AIMONKEY_RESOURCE_DIR"] == (
        "/opt/stability-test-agent/agent/resources/aimonkey"
    )
    assert overrides["LOG_DIR"] == "/opt/stability-test-agent/logs"
    assert overrides["PYTHONPATH"] == "/opt/stability-test-agent"
    # ADR-0051 D7 第 4 片：flash 工具目录改由引擎按脚本包 requires_tools 逐步注入，
    # hot-update 渲染已撤（台账 flash-tool-dir-env-injection 结项）——加回即红。
    assert "STP_FLASH_TOOL_DIR" not in overrides


def test_hot_update_env_overrides_includes_fleet_keys_from_control_plane(monkeypatch):
    # Prefer an explicit AEE root when STP_NFS_ROOT is unset; clear ambient
    # production-machine values so this suite stays hermetic.
    monkeypatch.delenv("STP_NFS_ROOT", raising=False)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/mnt/nfs/aee_events")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("STP_DEVICE_LOG_EVENT_ENABLED", "1")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_AEE_NFS_ROOT"] == "/mnt/nfs/aee_events"
    assert overrides["STP_NFS_ROOT"] == "/mnt/nfs/aee_events"
    assert overrides["LOG_LEVEL"] == "DEBUG"
    # #287：单一开关；UPLOADER/CONTINUOUS 双键已从 fleet 表移除。
    assert overrides["STP_DEVICE_LOG_EVENT_ENABLED"] == "1"
    assert "STP_EVENT_UPLOADER_ENABLED" not in overrides
    assert "STP_EVENT_UPLOADER_CONTINUOUS" not in overrides


def test_dle_uploader_flags_omitted_when_unset_on_control_plane(monkeypatch):
    """Empty control-plane values must not clobber per-host gray flags (#218)."""
    monkeypatch.delenv("STP_DEVICE_LOG_EVENT_ENABLED", raising=False)

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert "STP_DEVICE_LOG_EVENT_ENABLED" not in overrides


def test_dle_uploader_flags_propagate_explicit_zero(monkeypatch):
    """Explicit \"0\" is a real fleet value — must disable agents, not be skipped."""
    monkeypatch.setenv("STP_DEVICE_LOG_EVENT_ENABLED", "0")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_DEVICE_LOG_EVENT_ENABLED"] == "0"


def test_mtbf_expected_testpoint_count_retired_from_fleet_sync(monkeypatch):
    """ADR-0030 P1b（#404 PR-D）：fleet 单值 expected 旋钮退役——即使控制面
    仍残留设置也不得下发。托管绑定由 dispatcher 按 suite 注入（STP_STEP_PARAMS
    通道），mtbf_check v1.3.0+ 只读注入；旧版脚本回落默认 0（安全降级）。"""
    monkeypatch.setenv("STP_MTBF_EXPECTED_TESTPOINT_COUNT", "130")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert "STP_MTBF_EXPECTED_TESTPOINT_COUNT" not in overrides


def test_mtbf_task_times_never_synced(monkeypatch):
    """STP_MTBF_TASK_TIMES 是 host 级手工键（冒烟=1/生产=100），
    不得进入 fleet 同步白名单，控制面即使设置也不下发。"""
    monkeypatch.setenv("STP_MTBF_TASK_TIMES", "1")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert "STP_MTBF_TASK_TIMES" not in overrides


def test_control_plane_scan_tool_paths_are_not_synced_to_agents(monkeypatch):
    """The scan tool sits elsewhere on the agents; syncing the control plane's
    own path made every agent scan fail instantly (runs 124-129)."""
    monkeypatch.setenv("STP_DEDUP_SCAN_PYTHON", "/home/debian13/Start-Log-Scan/venv/bin/python")  # 已移除
    monkeypatch.setenv("STP_DEDUP_SCAN_SCRIPT", "/home/debian13/Start-Log-Scan/start_log_scan.py")  # 已移除
    monkeypatch.setenv("STP_AGENT_DEDUP_SCAN_PYTHON", "/mnt/old/python")  # 已移除
    monkeypatch.setenv("STP_AGENT_DEDUP_SCAN_SCRIPT", "/mnt/old/start_log_scan.py")  # 已移除

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert "STP_DEDUP_SCAN_PYTHON" not in overrides  # 已移除
    assert "STP_DEDUP_SCAN_SCRIPT" not in overrides  # 已移除


def test_retired_dedup_scan_path_keys_are_neither_synced_nor_retained(monkeypatch):
    """#3075 收口：旧 MTK scan 路径源键/代理键已移除，不再渲染下发且从主机 .env 清除。"""
    monkeypatch.setenv("STP_DEDUP_SCAN_PYTHON", "/home/debian13/Start-Log-Scan/venv/bin/python")  # 已移除
    monkeypatch.setenv("STP_DEDUP_SCAN_SCRIPT", "/home/debian13/Start-Log-Scan/start_log_scan.py")  # 已移除
    monkeypatch.setenv("STP_AGENT_DEDUP_SCAN_PYTHON", "/mnt/stp-aee/tools/Start-Log-Scan/venv/bin/python")  # 已移除
    monkeypatch.setenv("STP_AGENT_DEDUP_SCAN_SCRIPT", "/mnt/stp-aee/tools/Start-Log-Scan/start_log_scan.py")  # 已移除
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    for retired in (
        "STP_DEDUP_SCAN_PYTHON",  # 已移除
        "STP_DEDUP_SCAN_SCRIPT",  # 已移除
        "STP_AGENT_DEDUP_SCAN_PYTHON",  # 已移除
        "STP_AGENT_DEDUP_SCAN_SCRIPT",  # 已移除
    ):
        assert retired not in overrides
        assert retired in RETIRED_ENV_KEYS

    new_lines, _updated, removed = merge_env_overrides(
        [
            "HOST_ID=1",
            "STP_DEDUP_SCAN_PYTHON=/usr/bin/python3",  # 已移除
            "STP_DEDUP_SCAN_SCRIPT=/old/start_log_scan.py",  # 已移除
        ],
        overrides,
    )
    assert removed == [
        "STP_DEDUP_SCAN_PYTHON",  # 已移除
        "STP_DEDUP_SCAN_SCRIPT",  # 已移除
    ]
    assert not any(
        ln.startswith(("STP_DEDUP_SCAN_PYTHON=", "STP_DEDUP_SCAN_SCRIPT="))  # 已移除
        for ln in new_lines
    )


def test_dedup_scan_package_ref_is_agent_scoped(monkeypatch):
    """#3075 收口：包引用是 Start-Log-Scan 唯一配置通道，仍经源键映射下发。"""
    monkeypatch.delenv("STP_DEDUP_SCAN_PACKAGE_REF", raising=False)
    monkeypatch.setenv(
        "STP_AGENT_DEDUP_SCAN_PACKAGE_REF", "Start-Log-Scan/2.1.2-runtime-20261224"
    )
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert overrides["STP_DEDUP_SCAN_PACKAGE_REF"] == "Start-Log-Scan/2.1.2-runtime-20261224"
    assert "STP_AGENT_DEDUP_SCAN_PACKAGE_REF" not in overrides


def test_control_plane_nfs_root_never_leaks_to_agents(monkeypatch):
    monkeypatch.setenv("STP_NFS_ROOT", "/home/debian13/stability-test-platform/storage/nfs")
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/mnt/stp-aee")
    monkeypatch.delenv("STP_AGENT_NFS_ROOT", raising=False)

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_NFS_ROOT"] == "/mnt/stp-aee"


def test_agent_nfs_root_source_key_is_ignored(monkeypatch):
    """STP_AGENT_NFS_ROOT 不再是独立中心存储坐标；脚本 env 只镜像 STP_AEE_NFS_ROOT。"""
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/mnt/stp-aee")
    monkeypatch.setenv("STP_AGENT_NFS_ROOT", "/somewhere/else")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_NFS_ROOT"] == "/mnt/stp-aee"
    assert "STP_AGENT_NFS_ROOT" not in overrides


def test_agent_path_keys_to_verify_covers_synced_paths(monkeypatch):
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/mnt/stp-aee")
    monkeypatch.delenv("STP_DEDUP_SCAN_SCRIPT", raising=False)  # 已移除

    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    keys = agent_path_keys_to_verify(overrides)

    assert "STP_DEDUP_SCAN_SCRIPT" not in keys  # 已移除
    assert "STP_FLASH_TOOL_DIR" not in keys  # D7 第 4 片：工具目录由步骤级注入（fail-closed）承担，不再做推送时路径核验
    assert "STP_AEE_NFS_ROOT" in keys
    assert "LOG_DIR" not in keys


def test_hot_update_env_overrides_never_includes_protected_keys(monkeypatch):
    monkeypatch.setenv("HOST_ID", "must-not-sync")
    monkeypatch.setenv("API_URL", "http://evil.example")
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", "/mnt/hdd/aee_events")
    # Even if set on the control plane, PRUNE_LOCAL must never enter fleet payload (#217).
    monkeypatch.setenv("STP_EVENT_UPLOADER_PRUNE_LOCAL", "1")

    overrides = hot_update_env_overrides()

    assert "HOST_ID" not in overrides
    assert "API_URL" not in overrides
    # Per-host L1 path — dual-disk vs SSD-only fleets must not share one value.
    assert "STP_AEE_LOCAL_ROOT" not in overrides
    assert "STP_EVENT_UPLOADER_PRUNE_LOCAL" not in overrides


def test_merge_env_overrides_replaces_existing_key():
    lines = [
        "# monkey",
        "AIMONKEY_RESOURCE_DIR=/opt/stability-test-agent/resources/aimonkey",
        "HOST_ID=abc",
    ]
    overrides = hot_update_env_overrides()

    new_lines, updated, _removed = merge_env_overrides(lines, overrides)

    assert "AIMONKEY_RESOURCE_DIR" in updated
    assert "HOST_ID=abc" in new_lines
    assert all(key not in updated for key in PROTECTED_ENV_KEYS)


def test_merge_env_overrides_skips_protected_keys_even_if_in_overrides():
    lines = ["HOST_ID=keep-me", "API_URL=http://node.local:8000"]
    overrides = {"HOST_ID": "overwrite", "LOG_DIR": "/opt/stability-test-agent/logs"}

    new_lines, updated, _removed = merge_env_overrides(lines, overrides)

    assert "HOST_ID=keep-me" in new_lines
    assert "API_URL=http://node.local:8000" in new_lines
    assert updated == ["LOG_DIR"]


def test_merge_env_overrides_appends_missing_key():
    lines = ["HOST_ID=abc"]
    overrides = hot_update_env_overrides()

    new_lines, updated, _removed = merge_env_overrides(lines, overrides)

    assert "AIMONKEY_RESOURCE_DIR" in updated
    assert any(line.startswith("AIMONKEY_RESOURCE_DIR=") for line in new_lines)


def test_merge_env_overrides_preserves_comments_and_blank_lines():
    lines = ["", "# keep", "HOST_ID=abc", ""]
    overrides = hot_update_env_overrides()

    new_lines, _updated, _removed = merge_env_overrides(lines, overrides)

    assert new_lines[0] == ""
    assert new_lines[1] == "# keep"


def test_flash_firmware_keys_propagate_when_set(monkeypatch):
    """Honor 刷机自动化（flash_firmware）：版本 pin 与开关全 fleet
    同值，控制面设置一次、hot-update 下发。"""
    monkeypatch.setenv("STP_FLASH_FIRMWARE_VERSION", "8.0.1.100")
    monkeypatch.setenv("STP_FLASH_FIRMWARE_ROOT", "/mnt/stp-aee/firmware")
    monkeypatch.setenv("STP_FLASH_SKIP_IF_CURRENT", "false")
    monkeypatch.setenv("STP_FLASH_GATE_OTHER_MTK", "true")

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_FLASH_FIRMWARE_VERSION"] == "8.0.1.100"
    assert overrides["STP_FLASH_FIRMWARE_ROOT"] == "/mnt/stp-aee/firmware"
    assert overrides["STP_FLASH_SKIP_IF_CURRENT"] == "false"
    assert overrides["STP_FLASH_GATE_OTHER_MTK"] == "true"


def test_flash_firmware_v130_retry_keys_propagate_when_set(monkeypatch):
    """v1.3.0 门控/重试/预检键同样空值不推、显式设置才下发。"""
    for key, val in (("STP_FLASH_MAX_ATTEMPTS", "3"),
                     ("STP_FLASH_RETRY_BACKOFF", "15"),
                     ("STP_FLASH_STRICT_ENV_CHECK", "1")):
        monkeypatch.setenv(key, val)

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    assert overrides["STP_FLASH_MAX_ATTEMPTS"] == "3"
    assert overrides["STP_FLASH_RETRY_BACKOFF"] == "15"
    assert overrides["STP_FLASH_STRICT_ENV_CHECK"] == "1"


def test_flash_firmware_keys_omitted_when_unset(monkeypatch):
    """空值不推：缺省版本走各族 NFS latest.json 指针，Agent 本地值保留。"""
    for key in ("STP_FLASH_FIRMWARE_VERSION", "STP_FLASH_FIRMWARE_ROOT",
                "STP_FLASH_SKIP_IF_CURRENT", "STP_FLASH_VERIFY_VERSION",
                "STP_FLASH_GATE_OTHER_MTK", "STP_FLASH_MAX_ATTEMPTS",
                "STP_FLASH_RETRY_BACKOFF", "STP_FLASH_STRICT_ENV_CHECK"):
        monkeypatch.delenv(key, raising=False)

    overrides = hot_update_env_overrides("/opt/stability-test-agent")

    for key in ("STP_FLASH_FIRMWARE_VERSION", "STP_FLASH_FIRMWARE_ROOT",
                "STP_FLASH_SKIP_IF_CURRENT", "STP_FLASH_VERIFY_VERSION",
                "STP_FLASH_GATE_OTHER_MTK", "STP_FLASH_MAX_ATTEMPTS",
                "STP_FLASH_RETRY_BACKOFF", "STP_FLASH_STRICT_ENV_CHECK"):
        assert key not in overrides


def test_flash_firmware_root_is_path_verified(monkeypatch):
    monkeypatch.setenv("STP_FLASH_FIRMWARE_ROOT", "/mnt/stp-aee/firmware")
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    keys = agent_path_keys_to_verify(overrides)
    assert "STP_FLASH_FIRMWARE_ROOT" in keys


def test_retired_unisoc_path_keys_are_neither_synced_nor_retained(monkeypatch):
    """ADR-0051 Phase 4b：原展锐四路径源键/代理键已移除，不再渲染下发且从主机 .env 清除。"""
    monkeypatch.setenv("STP_AGENT_UNISOC_LOG_SCAN_PYTHON", "/mnt/automation-toolkit/venv/bin/python")  # 已移除
    monkeypatch.setenv("STP_AGENT_UNISOC_LOG_SCAN_SCRIPT", "/mnt/automation-toolkit/scan_log_gt.py")  # 已移除
    monkeypatch.setenv("STP_AGENT_UNISOC_SCAN_RESULT_PYTHON", "/mnt/automation-toolkit/venv/bin/python")  # 已移除
    monkeypatch.setenv("STP_AGENT_UNISOC_SCAN_RESULT_SCRIPT", "/mnt/automation-toolkit/scan_result.py")  # 已移除
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    for retired in (
        "STP_UNISOC_LOG_SCAN_PYTHON",  # 已移除
        "STP_UNISOC_LOG_SCAN_SCRIPT",  # 已移除
        "STP_UNISOC_SCAN_RESULT_PYTHON",  # 已移除
        "STP_UNISOC_SCAN_RESULT_SCRIPT",  # 已移除
        "STP_AGENT_UNISOC_LOG_SCAN_PYTHON",  # 已移除
        "STP_AGENT_UNISOC_LOG_SCAN_SCRIPT",  # 已移除
        "STP_AGENT_UNISOC_SCAN_RESULT_PYTHON",  # 已移除
        "STP_AGENT_UNISOC_SCAN_RESULT_SCRIPT",  # 已移除
    ):
        assert retired not in overrides
        assert retired in RETIRED_ENV_KEYS

    new_lines, _updated, removed = merge_env_overrides(
        [
            "HOST_ID=1",
            "STP_UNISOC_LOG_SCAN_PYTHON=/usr/bin/python3",  # 已移除
            "STP_UNISOC_LOG_SCAN_SCRIPT=/old/scan_log_gt.py",  # 已移除
            "STP_UNISOC_SCAN_RESULT_PYTHON=/usr/bin/python3",  # 已移除
            "STP_UNISOC_SCAN_RESULT_SCRIPT=/old/scan_result.py",  # 已移除
        ],
        overrides,
    )
    assert removed == [
        "STP_UNISOC_LOG_SCAN_PYTHON",  # 已移除
        "STP_UNISOC_LOG_SCAN_SCRIPT",  # 已移除
        "STP_UNISOC_SCAN_RESULT_PYTHON",  # 已移除
        "STP_UNISOC_SCAN_RESULT_SCRIPT",  # 已移除
    ]
    assert all(not ln.startswith("STP_UNISOC_") for ln in new_lines)


def test_script_packages_switch_is_agent_scoped_and_off_by_default(monkeypatch):
    """ADR-0051 Phase 2b：STP_AGENT_SCRIPT_PACKAGES → STP_SCRIPT_PACKAGES；未设即不推（逃生阀默认关）。"""
    monkeypatch.delenv("STP_AGENT_SCRIPT_PACKAGES", raising=False)
    monkeypatch.setenv("STP_SCRIPT_PACKAGES", "strict")  # 控制面自身的同名键绝不能漏到 Agent
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert "STP_SCRIPT_PACKAGES" not in overrides

    monkeypatch.setenv("STP_AGENT_SCRIPT_PACKAGES", "on")
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert overrides["STP_SCRIPT_PACKAGES"] == "on"
    assert "STP_AGENT_SCRIPT_PACKAGES" not in overrides


def test_unisoc_package_refs_are_agent_scoped(monkeypatch):
    """ADR-0051 Phase 4a：两族包引用键走既有推送链；未设不推（逃生阀默认关）。"""
    for k in ("STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF", "STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("STP_UNISOC_LOG_SCAN_PACKAGE_REF", "leaked-value")
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert "STP_UNISOC_LOG_SCAN_PACKAGE_REF" not in overrides

    monkeypatch.setenv("STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF", "Monkey-Log-Scan-GT-SPRD/2026.09.23")
    monkeypatch.setenv("STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF", "Scan-Result-GT/2026.09.23")
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert overrides["STP_UNISOC_LOG_SCAN_PACKAGE_REF"] == "Monkey-Log-Scan-GT-SPRD/2026.09.23"
    assert overrides["STP_UNISOC_SCAN_RESULT_PACKAGE_REF"] == "Scan-Result-GT/2026.09.23"
    assert "STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF" not in overrides


# ── #3356：退役键删键通道 ────────────────────────────────────────────────


def test_retired_keys_are_disjoint_from_all_render_faces():
    """退役键与一切渲染面（含 PROTECTED）不相交——相顶 = 同步每轮先写后删，
    渲染面被静默删空（wrapper 收到相交集载荷即 fail-closed，判据提前到测试面）。"""
    render_faces = (
        set(_install_dir_env_overrides("/opt/stability-test-agent"))
        | set(_FLEET_ENV_KEYS)
        | set(_AGENT_SCOPED_ENV_KEYS.values())
        | {"STP_NFS_ROOT"}  # STP_AEE_NFS_ROOT 的脚本侧别名
        | set(PROTECTED_ENV_KEYS)
        | set(AGENT_PATH_ENV_KEYS)
    )
    overlap = sorted(RETIRED_ENV_KEYS & render_faces)
    assert not overlap, (
        f"退役键仍在渲染面上（先移渲染面，再进 §6/RETIRED_ENV_KEYS）：{overlap}"
    )


def test_merge_env_overrides_deletes_retired_key_lines():
    lines = [
        "# comment kept",
        "USE_SESSION_WATCHDOG=1",  # 已移除键：删键用例
        "LOG_DIR=/opt/logs",
        "ENABLE_CRON_SCHEDULER=0",  # 已移除键：删键用例
        "",
    ]
    new_lines, updated, removed = merge_env_overrides(lines, {"LOG_DIR": "/new/logs"})

    assert "USE_SESSION_WATCHDOG=1" not in new_lines  # 已移除
    assert "ENABLE_CRON_SCHEDULER=0" not in new_lines  # 已移除
    assert "# comment kept" in new_lines and "" in new_lines  # 注释/空行不动
    assert "LOG_DIR=/new/logs" in new_lines
    assert "LOG_DIR" in updated
    assert removed == ["ENABLE_CRON_SCHEDULER", "USE_SESSION_WATCHDOG"]  # 已移除键排序回报


def test_merge_env_overrides_retire_absent_key_is_idempotent_noop():
    """不存在的退役键不回报、不追加空行——第二次同步起 removed 恒空（幂等）。"""
    lines = ["LOG_DIR=/opt/logs"]

    new_lines, _updated, removed = merge_env_overrides(
        lines, {}, retired_keys=frozenset({"USE_SESSION_WATCHDOG"})  # 已移除
    )

    assert removed == []
    assert new_lines == lines


def test_merge_env_overrides_rejects_retired_key_in_overrides():
    """渲染面与退役表相顶 → 镜像与 wrapper 同语义 fail-closed。"""
    with pytest.raises(ValueError, match="USE_SESSION_WATCHDOG"):  # 已移除键相顶
        merge_env_overrides(
            ["USE_SESSION_WATCHDOG=1"], {"USE_SESSION_WATCHDOG": "1"},  # 已移除键相顶用例
            retired_keys=frozenset({"USE_SESSION_WATCHDOG"}),  # 已移除
        )


def test_merge_env_overrides_empty_payload_keeps_lines_verbatim():
    lines = ["HOST_ID=abc", "# keep"]

    new_lines, updated, removed = merge_env_overrides(
        lines, {}, retired_keys=frozenset()
    )

    assert new_lines == lines and updated == [] and removed == []
