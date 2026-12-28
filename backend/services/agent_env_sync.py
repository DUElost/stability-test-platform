"""Allowlisted .env key sync for agent hot-update.

Hot-update rsyncs agent code; ``$INSTALL_DIR/.env`` is merged line-by-line for
**fleet-wide** keys only.  Per-host identity, connectivity, and machine-local
paths are never overwritten.

Control plane operators set fleet defaults once (backend ``.env``); each
``POST .../hot-update`` propagates those values plus install-dir-derived paths.

Keys the control plane also consumes itself must not be synced verbatim when
the two roles need different values — those go through ``STP_AGENT_``-prefixed
source names instead (see ``_AGENT_SCOPED_ENV_KEYS``).

Retired keys (``RETIRED_ENV_KEYS``) are deleted from the host ``.env`` during
every sync (#3356): removing a key from the render face used to leave the old
line on hosts forever.  The production write path is the privilege wrapper
(``stp_agent_priv.py::_sync_env`` via ``host_updater``), which receives the
retire set per invocation; ``merge_env_overrides`` below is the same-semantics
mirror kept for tests — do not mistake it for the production path.
"""

from __future__ import annotations

import os

REMOTE_INSTALL_DIR_DEFAULT = "/opt/stability-test-agent"

# Per-host / machine-local — never touched by hot-update env merge.
# AGENT_SECRET is updated only when sync_agent_secret=true (separate path).
PROTECTED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "HOST_ID",
        "API_URL",
        "WS_URL",
        "AUTO_REGISTER_HOST",
        "AUTO_REGISTER_MAX_RETRIES",
        "AUTO_REGISTER_RETRY_DELAY",
        "ANDROID_ADB_SERVER_PORT",
        "ADB_PATH",
        "MOUNT_POINTS",
        "AGENT_SECRET",
        "STP_STATIC_DEVICE_SERIALS",
        # Machine-local L1 path (NVMe+HDD hosts → /mnt/hdd/aee_events;
        # SSD-only / single-disk hosts differ). Never fleet-overwrite.
        "STP_AEE_LOCAL_ROOT",
        # Per-host capability toggle (ADR-0071 §2.8): written only per host policy.
        "STP_USB_NET_ENABLED",
    }
)

# Fleet-wide keys: synced when the control plane has a non-empty value.
# Only keys whose correct value is identical on the control plane and on every
# agent belong here.
_FLEET_ENV_KEYS: tuple[str, ...] = (
    "STP_AEE_NFS_ROOT",
    "STP_CONTROL_PLANE_STORAGE_ROOT",
    "STP_DEDUP_SCAN_TAG",
    "STP_DEDUP_AUTO_SCAN",
    "LOG_LEVEL",
    "STP_WATCHER_ENABLED",
    # ADR-0028: same value on control plane and every agent (#218).
    # Unset on the control plane → not pushed (agents keep local value).
    # #287：单一开关，代码默认开；UPLOADER/CONTINUOUS 双键已删除。
    "STP_DEVICE_LOG_EVENT_ENABLED",
    # ADR-0030 P1b（#404 PR-D）：``STP_MTBF_EXPECTED_TESTPOINT_COUNT`` 已退役
    # 摘除——fleet 单值旋钮在第二套套件上线当天即系统性出错。托管绑定改由
    # dispatcher 按 plan.suite_id 自动注入 expected/project（STP_STEP_PARAMS
    # 通道，P1 设计 §3.4）；mtbf_check v1.3.0+ 只读注入不再回落本键。
    # STP_MTBF_TASK_TIMES / STP_MTBF_PROJECT 等 host 级手工键见 mtbf-api.md §1.5。
    # Honor 刷机自动化（flash_firmware，方向 A）：版本 pin 与开关，
    # 全 fleet 同值。缺省版本由各机型族的 NFS latest.json 指针决定，
    # 这些键都是空值不推、显式设置才下发的逃生阀。
    "STP_FLASH_FIRMWARE_VERSION",
    "STP_FLASH_FIRMWARE_ROOT",
    "STP_FLASH_SKIP_IF_CURRENT",
    "STP_FLASH_VERIFY_VERSION",
    # v1.3.0（多设备门控 / 重试 / 预检）：同规则，空值不推。
    "STP_FLASH_GATE_OTHER_MTK",
    "STP_FLASH_MAX_ATTEMPTS",
    "STP_FLASH_RETRY_BACKOFF",
    "STP_FLASH_STRICT_ENV_CHECK",
)

# Agent-scoped keys: the control plane holds the *agent-side* value under a
# ``STP_AGENT_``-prefixed name, which hot-update writes to the unprefixed key.
# Required wherever both roles read the same key name but need different values
# — the scan tool lives at a different path on the control plane than on the
# agents, so syncing the control plane's own value breaks every agent.
_AGENT_SCOPED_ENV_KEYS: dict[str, str] = {
    "STP_AGENT_PIP_INDEX_URL": "PIP_INDEX_URL",
    # ADR-0033 Phase B（#3075 收口）：包引用（"Name/version"）是 Start-Log-Scan
    # 的唯一配置通道，非路径——不进 AGENT_PATH_ENV_KEYS；空值不推（未配置时
    # ScanRunner 保持未配置，已撤 STP_DEDUP_SCAN_{PYTHON,SCRIPT} env 回退）。
    "STP_AGENT_DEDUP_SCAN_PACKAGE_REF": "STP_DEDUP_SCAN_PACKAGE_REF",
    # ADR-0051 Phase 2b：脚本包执行开关 off|on|strict（非路径）；空值不推＝逃生阀默认关。
    "STP_AGENT_SCRIPT_PACKAGES": "STP_SCRIPT_PACKAGES",
    # ADR-0051 Phase 4a/4b：展锐两族的包引用（"Name/version"，非路径）——唯一配置通道，键为空 = 该槽不启用。
    "STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF": "STP_UNISOC_LOG_SCAN_PACKAGE_REF",
    "STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF": "STP_UNISOC_SCAN_RESULT_PACKAGE_REF",
}

# Synced keys whose value must be an existing path on the agent. Verified
# after the .env merge so a misconfigured fleet default surfaces at push time
# instead of as a silently empty archive several runs later.
AGENT_PATH_ENV_KEYS: frozenset[str] = frozenset(
    {
        "STP_AEE_LOCAL_ROOT",
        "STP_AEE_NFS_ROOT",
        "STP_CONTROL_PLANE_STORAGE_ROOT",
        "STP_NFS_ROOT",
        "STP_FLASH_FIRMWARE_ROOT",
    }
)

# Retired keys: deleted from the host .env on every sync (#3356 候选 2).
# 删渲染面键后，旧行曾永远留在主机上（merge 只覆盖/追加）。本表与
# `docs/development/environment-variables.md` §6「已移除的键」**逐键相等**
# （tests/test_removed_env_keys.py 双向钉死：§6 加行须同步加这里，删行同理）——
# §6 是唯一登记面，本表只是它的主机侧执行面，不另立第二份清单。
# 退役一个渲染键的顺序：先从渲染面移除（_install_dir_env_overrides / 上述各表），
# 再在 §6 加行并同步本表——两步颠倒会被 render-face 不相交判据拦下。
# 约束（测试钉死）：与本文件一切在渲染面上的键及 PROTECTED_ENV_KEYS 不相交。
RETIRED_ENV_KEYS: frozenset[str] = frozenset(
    {
        "USE_SESSION_WATCHDOG",  # 已移除（§6）：本行是删键通道引用，非读取点
        "BACKPRESSURE_LAG_THRESHOLD",  # 已移除（§6）
        "BACKPRESSURE_RELEASE_THRESHOLD",  # 已移除（§6）
        "BACKPRESSURE_LOG_RATE_LIMIT",  # 已移除（§6）
        "ENABLE_CRON_SCHEDULER",  # 已移除（§6）
        "STP_DEDUP_SCAN_PYTHON",  # 已移除（§6，#3075 收口）
        "STP_DEDUP_SCAN_SCRIPT",  # 已移除（§6，#3075 收口）
        "STP_AGENT_DEDUP_SCAN_PYTHON",  # 已移除（§6，#3075 收口）
        "STP_AGENT_DEDUP_SCAN_SCRIPT",  # 已移除（§6，#3075 收口）
        "STP_UNISOC_LOG_SCAN_PYTHON",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_UNISOC_LOG_SCAN_SCRIPT",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_UNISOC_SCAN_RESULT_PYTHON",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_UNISOC_SCAN_RESULT_SCRIPT",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_AGENT_UNISOC_LOG_SCAN_PYTHON",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_AGENT_UNISOC_LOG_SCAN_SCRIPT",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_AGENT_UNISOC_SCAN_RESULT_PYTHON",  # 已移除（§6，ADR-0051 Phase 4b）
        "STP_AGENT_UNISOC_SCAN_RESULT_SCRIPT",  # 已移除（§6，ADR-0051 Phase 4b）
    }
)


def _install_dir_env_overrides(install_dir: str) -> dict[str, str]:
    """Paths derived from the standard agent install layout."""
    root = install_dir.rstrip("/")
    return {
        "AGENT_INSTALL_DIR": root,
        "AIMONKEY_RESOURCE_DIR": f"{root}/agent/resources/aimonkey",
        # STP_FLASH_TOOL_DIR 的 hot-update 渲染已撤（ADR-0051 v1.7 D7 第 4 片，台账
        # flash-tool-dir-env-injection 结项）：flash 族在用版本在包内声明 requires_tools，由引擎
        # 按步把 tools_cache/flashtool/<ver> 注入本步 env（fail-closed，不读主机值）。存量主机 .env
        # 旧行惰性——被步骤注入覆盖，读主机值的旧版本已 retired；它仍是步骤级注入键，
        # 不属 §6「已移除（无读取点）」语义，故不进 RETIRED_ENV_KEYS。
        "LOG_DIR": f"{root}/logs",
        "PYTHONPATH": root,
    }


def _fleet_env_overrides_from_control_plane() -> dict[str, str]:
    """Read fleet defaults from the control-plane process environment."""
    overrides: dict[str, str] = {}
    for key in _FLEET_ENV_KEYS:
        val = os.getenv(key, "").strip()
        if val:
            overrides[key] = val

    for source_key, agent_key in _AGENT_SCOPED_ENV_KEYS.items():
        val = os.getenv(source_key, "").strip()
        if val:
            overrides[agent_key] = val

    # ``STP_NFS_ROOT`` is a *script-only* alias (#289 decision B): the pinned
    # scripts under backend/agent/scripts/ read that name, so hot-update mirrors
    # the 控制面根 into it — never the control plane's own STP_NFS_ROOT.
    control_root = (os.getenv("STP_CONTROL_PLANE_STORAGE_ROOT") or "").strip() or (
        os.getenv("STP_AEE_NFS_ROOT") or ""
    ).strip()
    if control_root:
        overrides.setdefault("STP_NFS_ROOT", control_root)

    return overrides


def hot_update_env_overrides(
    install_dir: str = REMOTE_INSTALL_DIR_DEFAULT,
) -> dict[str, str]:
    """Return allowlisted .env keys and canonical values for hot-update."""
    overrides: dict[str, str] = {}
    overrides.update(_install_dir_env_overrides(install_dir))
    overrides.update(_fleet_env_overrides_from_control_plane())

    for key in PROTECTED_ENV_KEYS:
        overrides.pop(key, None)

    return overrides


def agent_path_keys_to_verify(overrides: dict[str, str]) -> list[str]:
    """Keys in ``overrides`` whose values must exist on the agent filesystem."""
    return sorted(
        key for key, val in overrides.items() if key in AGENT_PATH_ENV_KEYS and val
    )


def merge_env_overrides(
    lines: list[str],
    overrides: dict[str, str],
    retired_keys: frozenset[str] = RETIRED_ENV_KEYS,
) -> tuple[list[str], list[str], list[str]]:
    """Merge allowlisted overrides into .env lines.

    Preserves comments, blank lines, and keys outside the allowlist.  Lines
    whose key is in ``retired_keys`` are dropped entirely (#3356) — retired
    keys must never also appear in ``overrides`` (ValueError, mirroring the
    wrapper's fail-closed rejection).  Returns ``(new_lines, updated_keys,
    removed_keys)``; ``removed_keys`` lists keys whose lines were actually
    deleted (absent keys are not reported).

    本函数是 wrapper ``stp_agent_priv.py::_sync_env`` 的同语义镜像（测试用），
    不是生产路径——生产删键经 ``host_updater`` 以 ``--retired-keys-b64`` 下发。
    """
    if not overrides and not retired_keys:
        return list(lines), [], []

    retired = set(retired_keys)
    conflict = sorted(retired & set(overrides))
    if conflict:
        raise ValueError(
            "retired keys also present in overrides (render/retire tables "
            "conflict): " + ",".join(conflict)
        )

    seen: set[str] = set()
    removed: set[str] = set()
    updated_keys: list[str] = []
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if (
            not stripped
            or stripped.startswith("#")
            or "=" not in line
        ):
            new_lines.append(line)
            continue
        key, _, _ = line.partition("=")
        key = key.strip()
        if key in retired:
            removed.add(key)
            continue
        if key in PROTECTED_ENV_KEYS:
            new_lines.append(line)
            continue
        if key in overrides:
            new_lines.append(f"{key}={overrides[key]}")
            seen.add(key)
            updated_keys.append(key)
        else:
            new_lines.append(line)

    for key, val in overrides.items():
        if key in PROTECTED_ENV_KEYS or key in seen:
            continue
        new_lines.append(f"{key}={val}")
        updated_keys.append(key)

    return new_lines, updated_keys, sorted(removed)
