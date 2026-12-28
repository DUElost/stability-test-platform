"""Device-return contract shared by Agent and control plane (ADR-0061 / #3723).

Machine values, family registrations, version roles and probe policy live here.
Power-cycle follows #3723; GPU onboarding follows #3809 §3.1 (B7 U1).
"""

from __future__ import annotations

from copy import deepcopy

from typing import Any, Iterable, Mapping, MutableMapping, Optional

# ── §3.0 第 1 条：机器值 ─────────────────────────────────────────────────────

DISARM_RESULT_CONFIRMED = "confirmed"
DISARM_RESULT_EXECUTED_UNVERIFIED = "executed_unverified"
DISARM_RESULT_FAILED = "failed"
DISARM_RESULT_READBACK_FAILED = "readback_failed"
DISARM_RESULT_NOT_EXECUTED = "not_executed"
DISARM_RESULT_INCOMPLETE = "incomplete"

DISARM_RESULTS: tuple[str, ...] = (
    DISARM_RESULT_CONFIRMED,
    DISARM_RESULT_EXECUTED_UNVERIFIED,
    DISARM_RESULT_FAILED,
    DISARM_RESULT_READBACK_FAILED,
    DISARM_RESULT_NOT_EXECUTED,
    DISARM_RESULT_INCOMPLETE,
)

FAMILY_RETURN_RETURNED = "returned"
FAMILY_RETURN_DEBT = "debt"
FAMILY_RETURN_UNVERIFIED = "unverified"

FAMILY_RETURN_STATES: tuple[str, ...] = (
    FAMILY_RETURN_RETURNED,
    FAMILY_RETURN_DEBT,
    FAMILY_RETURN_UNVERIFIED,
)

RETURN_SOURCE_JOB = "job"
RETURN_SOURCE_INIT_CHECK = "init_check"
RETURN_SOURCE_DISCHARGE = "discharge"
RETURN_SOURCE_OVERRIDE = "override"
RETURN_SOURCE_STOCK = "stock"

RETURN_SOURCES: tuple[str, ...] = (
    RETURN_SOURCE_JOB,
    RETURN_SOURCE_INIT_CHECK,
    RETURN_SOURCE_DISCHARGE,
    RETURN_SOURCE_OVERRIDE,
    RETURN_SOURCE_STOCK,
)

DEBT_STATE_OPEN = "open"
DEBT_STATE_CLOSED = "closed"

DEBT_STATES: tuple[str, ...] = (DEBT_STATE_OPEN, DEBT_STATE_CLOSED)

DEBT_CLOSE_DISCHARGED = "discharged"
DEBT_CLOSE_OVERRIDDEN = "overridden"

DEBT_CLOSE_REASONS: tuple[str, ...] = (
    DEBT_CLOSE_DISCHARGED,
    DEBT_CLOSE_OVERRIDDEN,
)

# ── §3.0 第 5 条：解除期间执行状态 ───────────────────────────────────────────

EXECUTING_DISARM = "EXECUTING_DISARM"

DISARM_GUARD_PROTOCOL = 1
DISARM_QUEUE_SECONDS = 7200
DISARM_JOB_MAX_SECONDS = 86400
DISARM_EVIDENCE_FRESH_SECONDS = 60
DISARM_COORDINATOR_MAX_SECONDS = 30
DISARM_LOCAL_EVIDENCE_SECONDS = 15
PLATFORM_INTERRUPTED_EXIT_CODES = frozenset((124, 125, 143, -15, 137, -9))

# Conflict reason when lease is already gone (§3.0 第 4 条 / D3 第 7 条)
LEASE_LOST_REASON = "lease_lost"

# ── §3.0 第 2 条：FAMILY_STEPS ───────────────────────────────────────────────
# disarm: steps used when the family is NOT in ONBOARDED (full family teardown).
# disarm_onboarded: steps used when the family IS in ONBOARDED (disarm only).

FAMILY_STEPS: dict[str, dict[str, tuple[str, ...]]] = {
    "power-cycle": {
        "footprint": ("powercycle_setup",),
        "disarm": ("powercycle_finish",),
        "disarm_onboarded": ("powercycle_disarm",),
    },
    "sleep": {
        "footprint": ("sleep_setup",),
        "disarm": ("sleep_finish",),
        "disarm_onboarded": ("sleep_finish",),
    },
    "mtbf": {
        "footprint": ("mtbf_setup",),
        "disarm": ("mtbf_finish",),
        "disarm_onboarded": ("mtbf_finish",),
    },
    "gpu": {
        "footprint": ("gpu_setup",),
        "disarm": ("gpu_finish",),
        "disarm_onboarded": ("gpu_disarm",),
    },
    "monkey": {
        "footprint": ("monkey_setup", "monkey_launch", "monkey_test"),
        "disarm": ("monkey_teardown",),
        "disarm_onboarded": ("monkey_teardown",),
    },
    "usb_net": {
        "footprint": ("setup_network",),
        "disarm": ("teardown_network",),
        "disarm_onboarded": ("teardown_network",),
    },
    "aging-ddr": {
        "footprint": ("aging_ddr_setup",),
        "disarm": ("aging_ddr_finish",),
        "disarm_onboarded": ("aging_ddr_disarm",),
    },
}

# ── B18 U1：共享义务族注册表与清偿能力分类契约（#4406 / #4408） ────────────────

FLASH_INTEGRITY_FAMILY = "flash_integrity"

OBLIGATION_KIND_FOOTPRINT_DISARM = "footprint_disarm"
OBLIGATION_KIND_HARDWARE_INTEGRITY = "hardware_integrity"
OBLIGATION_KINDS: tuple[str, ...] = (
    OBLIGATION_KIND_FOOTPRINT_DISARM,
    OBLIGATION_KIND_HARDWARE_INTEGRITY,
)

AUTO_DISCHARGE_AGENT_DISARM_SCRIPT = "agent_disarm_script"
AUTO_DISCHARGE_NONE = "none"
AUTO_DISCHARGE_MODES: tuple[str, ...] = (
    AUTO_DISCHARGE_AGENT_DISARM_SCRIPT,
    AUTO_DISCHARGE_NONE,
)

REMEDIATION_NONE = "none"
REMEDIATION_ATOMIC_REFLASH = "atomic_reflash"
REMEDIATION_MODES: tuple[str, ...] = (
    REMEDIATION_NONE,
    REMEDIATION_ATOMIC_REFLASH,
)

OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS = (
    "confirm_no_residual_flash_process"
)
OVERRIDE_PRECHECKS: tuple[str | None, ...] = (
    None,
    OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS,
)

AGGREGATE_MODE_STANDING = "standing"
AGGREGATE_MODE_EVENT_SCOPED = "event_scoped"
AGGREGATE_MODES: tuple[str, ...] = (
    AGGREGATE_MODE_STANDING,
    AGGREGATE_MODE_EVENT_SCOPED,
)

DISCHARGE_CAPABILITY_AUTO_DISCHARGE = "auto_discharge"
DISCHARGE_CAPABILITY_DISARM_ONLY_UNVERIFIED = "disarm_only_unverified"
DISCHARGE_CAPABILITY_REMEDIATION_FLASH = "remediation_flash"
DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY = "manual_override_only"
DISCHARGE_CAPABILITIES: tuple[str, ...] = (
    DISCHARGE_CAPABILITY_AUTO_DISCHARGE,
    DISCHARGE_CAPABILITY_DISARM_ONLY_UNVERIFIED,
    DISCHARGE_CAPABILITY_REMEDIATION_FLASH,
    DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY,
)

OBLIGATION_FAMILIES: dict[str, dict[str, Any]] = {
    "power-cycle": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_AGENT_DISARM_SCRIPT,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    "sleep": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_NONE,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    "mtbf": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_NONE,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    "gpu": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_AGENT_DISARM_SCRIPT,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    "monkey": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_NONE,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    "usb_net": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_AGENT_DISARM_SCRIPT,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_STANDING,
    },
    FLASH_INTEGRITY_FAMILY: {
        "kind": OBLIGATION_KIND_HARDWARE_INTEGRITY,
        "auto_discharge_mode": AUTO_DISCHARGE_NONE,
        "remediation_mode": REMEDIATION_ATOMIC_REFLASH,
        "override_allowed": True,
        "override_precheck": OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS,
        "aggregate_mode": AGGREGATE_MODE_EVENT_SCOPED,
    },
    "aging-ddr": {
        "kind": OBLIGATION_KIND_FOOTPRINT_DISARM,
        "auto_discharge_mode": AUTO_DISCHARGE_NONE,
        "remediation_mode": REMEDIATION_NONE,
        "override_allowed": True,
        "override_precheck": None,
        "aggregate_mode": AGGREGATE_MODE_EVENT_SCOPED,
    },
}

# 已接入专项契约（#3723 / #3809 §3.1）。
# verified_device_classes 仅在本共享契约登记（U8 可信组合政策）；探针包不得内置副本
# （#3723 v1.7.1 §3.6.1.7）。真机未验证前保持空。


def _pc_disarm_min_wall(params: Mapping[str, Any] | None) -> int:
    """disarm：wait_device_online_seconds + 60（#3723 §3.6 第 3 条）。"""
    p = params or {}
    wait = int(p.get("wait_device_online_seconds", 600) or 600)
    return wait + 60


def _pc_finish_min_wall(params: Mapping[str, Any] | None) -> int:
    """finish：collect_attempts × collect_retry_wait_seconds + 60（#3723 §3.6 第 3 条）。"""
    p = params or {}
    attempts = max(1, int(p.get("collect_attempts", 3) or 3))
    retry_wait = int(p.get("collect_retry_wait_seconds", 120) or 120)
    return attempts * retry_wait + 60


def _gpu_disarm_min_wall(params: Mapping[str, Any] | None) -> int:
    """Offline wait plus 600s for bounded identity/stop/restore/readback I/O.

    The execution allowance covers twenty 30s calls; U2 must fit its final
    script's worst-case work within this registered wall clock (#3809 §3.2.5).
    """
    p = params or {}
    wait = max(0, int(p.get("wait_device_online_seconds", 600) or 600))
    return wait + 600


def _usbnet_disarm_min_wall(params: Mapping[str, Any] | None) -> int:
    """usb_net teardown_network wall-clock floor (ADR-0066 D4.4 / B13 U2)."""
    p = params or {}
    wait = max(0, int(p.get("wait_device_online_seconds", 60) or 60))
    return wait + 60


# Tool identity is family-specific; combination values remain evidence-owned.
# GPU uses the host test APK identity already reported by gpu_setup.
PROBE_TOOL_IDENTITY_FIELDS: dict[str, tuple[str, ...]] = {
    "power-cycle": ("autotesttool_apk_sha256",),
    "gpu": ("apk_sha256",),
}
PROBE_READBACK_VALUES = ("clear", "footprint", "absent", "not_installed", "readback_failed")


ONBOARDED: dict[str, Any] = {
    "power-cycle": {
        # 足迹清单（D2 第 1 条）
        "footprints": (
            "prefs:/data/data/com.tinno.autotesttool/shared_prefs/powercycle_runner.xml"
            " (running, auto_resume)",
            "service:com.tinno.autotesttool/"
            "com.mediatek.schpwronoff.powercycle.PowerCycleService",
        ),
        # 解除脚本与最低版本
        "disarm_script": "powercycle_disarm",
        "disarm_min_version": "1.0.12",
        "finish_script": "powercycle_finish",
        "finish_min_version": "1.1.0",
        # 探针模式（脚本参数 mode）
        "probe_modes": ("probe", "disarm"),
        # #3723 v1.7.12 / #3730 6331107188 + #4254: exact verified combinations.
        "verified_device_classes": [
            *[
                {
                    "platform": "MTK", "model": model, "permission_model": permission,
                    "autotesttool_apk_sha256": apk,
                    "script_name": "powercycle_disarm", "script_version": "1.0.8",
                    "package_sha256": "98cc16f82fa6c56fe24f37151958f4ad3efd2f5983b1bba36f9340d95cd4a557",
                    "report_ref": [
                        "https://github.com/DUElost/stability-test-platform/pull/3747#issuecomment-6312583571",
                        "docs/notes/feature/2026-10-21-b6-u5-realdevice-108.md",
                        "https://github.com/DUElost/stability-test-platform/issues/3730#issuecomment-6320738260",
                    ],
                }
                for model, apk in (
                    ("MLD_LX2", "f275e1f233e3ac7485469406b3e35a2cf58be0fec0d7e9d60184f180db8a2929"),
                    ("MLD_LX3", "582964aff036cb8785248cd3a149cbf73f13f88bddc51a80c8605b458399e977"),
                )
                for permission in ("root", "non-root")
            ],
            {
                "platform": "MTK", "model": "MLD_LX3", "permission_model": "root",
                "autotesttool_apk_sha256": "582964aff036cb8785248cd3a149cbf73f13f88bddc51a80c8605b458399e977",
                "script_name": "powercycle_disarm", "script_version": "1.0.12",
                "package_sha256": "038c47371010b945d0e4aa0e1849c1fa868086e66a858caf05e66d4456d05100",
                "report_ref": [
                    "https://github.com/DUElost/stability-test-platform/pull/4290",
                    "docs/notes/bug-fix/2026-12-01-powercycle-disarm-1012-p532aa-4254.md",
                ],
            },
            {
                "platform": "UNISOC", "model": "P532AA", "permission_model": "root",
                "autotesttool_apk_sha256": "e88d013db3276b11ffff58fb64ac20f7592ec283a610bc329215fa7f45c9e7ef",
                "script_name": "powercycle_disarm", "script_version": "1.0.12",
                "package_sha256": "038c47371010b945d0e4aa0e1849c1fa868086e66a858caf05e66d4456d05100",
                "report_ref": [
                    "https://github.com/DUElost/stability-test-platform/issues/4254#issuecomment-7303094421",
                ],
            },
        ],
        # 解除预算秒数（默认参数下的墙钟下限，便于运维阅读）
        "disarm_budget_seconds": 660,
        "finish_budget_seconds": 420,
        # 墙钟下限（Plan API / Agent 消费；callable 吃有效参数）
        "min_wall_clock_seconds": {
            "powercycle_disarm": _pc_disarm_min_wall,
            "powercycle_finish": _pc_finish_min_wall,
        },
    },
    "gpu": {
        "footprints": (
            "process:gpu_stress_loop.sh, TestStressGpu / AndroidJUnitRunner",
            "file:/sdcard/Auto/gpu_stress_loop.sh",
            "setting:global airplane_mode_on=0",
            "setting:wifi enabled",
        ),
        "disarm_script": "gpu_disarm",
        "disarm_min_version": "1.0.0",
        "finish_script": "gpu_finish",
        "finish_min_version": "1.1.0",
        "probe_modes": ("probe", "disarm"),
        # #3809 v1.5 §3.3: Planner accepted U2's final-package evidence.
        "verified_device_classes": [
            {
                "platform": "MTK", "model": model, "permission_model": permission,
                "apk_sha256": "47a059398943e8dc0943269c99a30264f70c7175ae943a69c48ec733ea84e8c5",
                "script_name": "gpu_disarm", "script_version": "1.0.0",
                "package_sha256": "c464779d695402473bf5afb173bc743d68eac307a680c46bfec2ebbf4299ead7",
                "report_ref": [
                    "https://github.com/DUElost/stability-test-platform/issues/3811#issuecomment-6441554440",
                    "docs/notes/bug-fix/2026-10-27-b7-u2-gpu-disarm-3811-evidence.json",
                    "docs/notes/bug-fix/2026-10-27-b7-u2-gpu-disarm-3811.md",
                    "https://github.com/DUElost/stability-test-platform/issues/3809",
                ],
            }
            for model in ("MLD_LX2", "MLD_LX3", "MOD_LX3")
            for permission in ("root", "non-root")
        ],
        "disarm_budget_seconds": _gpu_disarm_min_wall(None),
        "min_wall_clock_seconds": {"gpu_disarm": _gpu_disarm_min_wall},
    },
    "usb_net": {
        "footprints": (
            "usb:sys.usb.state == adb (no rndis/ncm composite gadget)",
            "host_bridge:no active stp-agent-priv usbnet binding for device/session",
        ),
        "disarm_script": "teardown_network",
        "disarm_min_version": "1.0.0",
        "probe_modes": ("probe", "disarm"),
        "verified_device_classes": [],
        # ADR-0066 D4.4 / B13 U4：teardown_network@1.0.0 随本单元落地后开启 init_check。
        "init_check_enabled": True,
        "disarm_budget_seconds": _usbnet_disarm_min_wall(None),
        "min_wall_clock_seconds": {"teardown_network": _usbnet_disarm_min_wall},
    },
}


def script_name_from_step(step: Mapping[str, Any]) -> str:
    """Extract ``script:<name>`` leaf name from a PlanStep-like mapping."""
    action = step.get("action") or ""
    if not isinstance(action, str) or not action.startswith("script:"):
        return ""
    return action.split(":", 1)[1].strip()


def family_for_footprint_script(script_name: str) -> Optional[str]:
    """Return the family whose footprint list contains ``script_name``, if any."""
    if not script_name:
        return None
    for family, spec in FAMILY_STEPS.items():
        if script_name in spec["footprint"]:
            return family
    return None


def note_footprint_started(
    footprint_families: MutableMapping[str, bool] | set[str],
    step: Mapping[str, Any],
) -> Optional[str]:
    """Record a footprint when an init step matching FAMILY_STEPS starts.

    Conservative: footprint is established at *start* of execution, not completion
    (#3723 §3.0 第 3 条). Returns the family name when newly recorded, else None.
    """
    family = family_for_footprint_script(script_name_from_step(step))
    if family is None:
        return None
    if isinstance(footprint_families, set):
        if family in footprint_families:
            return None
        footprint_families.add(family)
        return family
    if footprint_families.get(family):
        return None
    footprint_families[family] = True
    return family


def disarm_script_names_for_family(
    family: str,
    *,
    onboarded: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Disarm script names for ``family`` given current ONBOARDED registration."""
    spec = FAMILY_STEPS.get(family)
    if spec is None:
        return ()
    registry = ONBOARDED if onboarded is None else onboarded
    if family in registry:
        return spec["disarm_onboarded"]
    return spec["disarm"]



# ── §3.0.2 / §3.6.2：job 级步骤角色（按实际 version / 冻结包 SHA）────────────

STEP_ROLE_DISARM = "disarm"
STEP_ROLE_COLLECT = "collect"
STEP_ROLE_UNKNOWN_LEGACY_DISARM = "unknown_legacy_disarm"

REASON_UNKNOWN_LEGACY_VERSION = "unknown_legacy_version"

# Plan 保存入口 §3.6.5 reasons
TEARDOWN_REASON_DISARM_MISSING = "disarm_missing"
TEARDOWN_REASON_DISARM_DISABLED = "disarm_disabled"
TEARDOWN_REASON_DISARM_BELOW_MIN = "disarm_below_min_version"
TEARDOWN_REASON_FINISH_BELOW_MIN = "finish_below_min_version"

ONBOARDED_TEARDOWN_INVALID = "ONBOARDED_TEARDOWN_INVALID"


def version_key(version: str | None) -> tuple[int, ...]:
    """Numeric-segment version key (``1.0.10`` > ``1.0.3``); empty → ()."""
    if not version or not isinstance(version, str):
        return ()
    parts: list[int] = []
    for seg in version.strip().split("."):
        if not seg:
            return ()
        if not seg.isdigit():
            # non-numeric → unparsable
            return ()
        parts.append(int(seg))
    return tuple(parts)


def version_at_least(version: str | None, minimum: str) -> bool:
    """True when ``version`` parses and is >= ``minimum`` by numeric segments."""
    vk = version_key(version)
    mk = version_key(minimum)
    if not vk or not mk:
        return False
    # pad shorter
    n = max(len(vk), len(mk))
    vk = vk + (0,) * (n - len(vk))
    mk = mk + (0,) * (n - len(mk))
    return vk >= mk


def step_version_of(step: Mapping[str, Any]) -> str:
    """PlanStep uses ``script_version``; pipeline steps use ``version``."""
    for key in ("script_version", "version"):
        raw = step.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


#: finish 版本中已登记为「只收取」的集合（#3723 §3.0.2 v1.7.8）。
#: 数字上「大于等于 1.1」不等于 manifest 已知——未登记的数字版本一律按
#: 承担解除处理并记 unknown_legacy_version。新增只收取版本时在此登记。
FINISH_COLLECT_ONLY_VERSIONS: dict[str, frozenset[str]] = {
    "powercycle_finish": frozenset({"1.1.0"}),
    "gpu_finish": frozenset({"1.1.0"}),
}


def _finish_major_minor(version: str) -> tuple[int, int] | None:
    vk = version_key(version)
    if len(vk) < 2:
        return None
    return int(vk[0]), int(vk[1])


def step_teardown_role(
    script_name: str,
    version: str | None = None,
    *,
    package_sha: str | None = None,
    onboarded: Mapping[str, Any] | None = None,
) -> Optional[str]:
    """Classify a teardown script by actual job version (#3723 §3.0.2).

    Returns one of:
    - ``disarm``: known disarm obligation (disarm any ver; finish@1.0.x)
    - ``collect``: registered collect-only finish version (currently 1.1.0)
    - ``unknown_legacy_disarm``: missing/unparsable/unregistered numeric finish
      version — conservative disarm
    - ``None``: not a registered family teardown script

    ``package_sha`` is accepted for shared-call signature parity (U8 freezes it);
    role does not currently branch on SHA — identity is (name, version) in manifest.
    """
    del package_sha  # reserved for callers that pass frozen SHA
    if not script_name:
        return None
    _ = onboarded  # API parity with shared callers; role table is version-driven
    ver = (version or "").strip()

    if script_name in FINISH_COLLECT_ONLY_VERSIONS:
        if not ver or not version_key(ver):
            return STEP_ROLE_UNKNOWN_LEGACY_DISARM
        # v1.7.8（复核第 1 轮 F2）：只有显式登记为只收取的版本才判 collect；
        # 能解析成数字不等于 manifest 已知（1.1.1、2.0.0 从未登记）。
        if ver in FINISH_COLLECT_ONLY_VERSIONS[script_name]:
            return STEP_ROLE_COLLECT
        if _finish_major_minor(ver) == (1, 0):
            return STEP_ROLE_DISARM
        return STEP_ROLE_UNKNOWN_LEGACY_DISARM

    # Dedicated disarm scripts need a parseable version; historical combined
    # teardown scripts for families not yet onboarded keep their old role.
    for _family, spec in FAMILY_STEPS.items():
        if script_name in spec["disarm_onboarded"] and script_name not in spec["disarm"]:
            return STEP_ROLE_DISARM if version_key(ver) else STEP_ROLE_UNKNOWN_LEGACY_DISARM
        if script_name in spec["disarm"] or script_name in spec["disarm_onboarded"]:
            return STEP_ROLE_DISARM
    return None


def is_disarm_role(role: str | None) -> bool:
    return role in (STEP_ROLE_DISARM, STEP_ROLE_UNKNOWN_LEGACY_DISARM)


def is_disarm_script(
    script_name: str,
    *,
    footprint_families: Iterable[str],
    version: str | None = None,
    package_sha: str | None = None,
    onboarded: Mapping[str, Any] | None = None,
) -> bool:
    """True when the script is a disarm obligation for a footprint family.

    Version-aware for onboarded families: finish@1.1.0 is collect-only
    and must not count as disarm; finish@1.0.x and unknown still do.
    """
    if not script_name:
        return False
    role = step_teardown_role(
        script_name, version, package_sha=package_sha, onboarded=onboarded,
    )
    if not is_disarm_role(role):
        return False
    family = family_for_teardown_script(script_name, onboarded=onboarded)
    if family is None:
        return False
    return family in set(footprint_families)


def select_disarm_steps(
    teardown_def: Iterable[Mapping[str, Any]],
    footprint_families: Iterable[str],
    *,
    onboarded: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Filter teardown to actual disarm-role steps for footprint families.

    manual_exit / abort must run *all* actual disarm steps in pipeline order
    (#3723 §3.0.2): legacy finish@1.0.x and powercycle_disarm both qualify;
    finish@1.1.0 collect-only does not.
    """
    families = set(footprint_families)
    if not families:
        return []
    selected: list[dict[str, Any]] = []
    for step in teardown_def or []:
        if not isinstance(step, Mapping):
            continue
        name = script_name_from_step(step)
        ver = step_version_of(step)
        role = step_teardown_role(name, ver, onboarded=onboarded)
        if not is_disarm_role(role):
            continue
        family = family_for_teardown_script(name, onboarded=onboarded)
        if family is None or family not in families:
            continue
        selected.append(dict(step))
    return selected


def family_for_teardown_script(
    script_name: str,
    *,
    onboarded: Mapping[str, Any] | None = None,
) -> Optional[str]:
    """Map a teardown script name to its family (ignores ONBOARDED split).

    finish and disarm both map to power-cycle so legacy finish@1.0.x can still
    attribute disarm_results after ONBOARDED registration.
    """
    del onboarded
    if not script_name:
        return None
    for family, spec in FAMILY_STEPS.items():
        if script_name in spec["disarm"] or script_name in spec["disarm_onboarded"]:
            return family
        if script_name in spec.get("footprint", ()):
            continue
    return None


def family_for_disarm_script(
    script_name: str,
    *,
    version: str | None = None,
    package_sha: str | None = None,
    onboarded: Mapping[str, Any] | None = None,
) -> Optional[str]:
    """Family for a step that carries a disarm obligation at this version."""
    role = step_teardown_role(
        script_name, version, package_sha=package_sha, onboarded=onboarded,
    )
    if not is_disarm_role(role):
        return None
    return family_for_teardown_script(script_name, onboarded=onboarded)


def _step_enabled(step: Mapping[str, Any]) -> bool:
    enabled = step.get("enabled")
    if enabled is False:
        return False
    return True


def _step_stage(step: Mapping[str, Any]) -> str:
    stage = step.get("stage") or step.get("phase") or ""
    return str(stage).strip().lower()


def validate_onboarded_teardown_shape(
    steps: Iterable[Mapping[str, Any]],
    onboarded: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return §3.6.5 violation dicts for Plan save (empty = ok).

    Pure function: PlanStep-like mappings + ONBOARDED → gap list. Reuses
    ``step_teardown_role`` / version helpers; does not invent name/version rules.
    """
    registry = ONBOARDED if onboarded is None else onboarded
    step_list = [s for s in steps if isinstance(s, Mapping)]
    violations: list[dict[str, Any]] = []

    for family, spec in registry.items():
        if not isinstance(spec, dict):
            continue
        fam_steps = FAMILY_STEPS.get(family)
        if not fam_steps:
            continue
        footprint_names = set(fam_steps["footprint"])
        disarm_script = str(spec.get("disarm_script") or "")
        disarm_min = str(spec.get("disarm_min_version") or "")
        finish_script = str(spec.get("finish_script") or "")
        finish_min = str(spec.get("finish_min_version") or "")
        if not disarm_script or not disarm_min:
            continue

        footprint_keys: list[str] = []
        for s in step_list:
            name = s.get("script_name") or script_name_from_step(s)
            if name not in footprint_names:
                continue
            if not _step_enabled(s):
                continue
            stage = _step_stage(s)
            # footprint steps live in init; accept missing stage for engine-shaped
            if stage and stage not in ("init",):
                continue
            footprint_keys.append(str(s.get("step_key") or s.get("step_id") or name))
        if not footprint_keys:
            # no enabled footprint → only-collect plans unconstrained
            continue

        related: list[dict[str, Any]] = []
        disarm_steps: list[Mapping[str, Any]] = []
        finish_steps: list[Mapping[str, Any]] = []
        for s in step_list:
            name = str(s.get("script_name") or script_name_from_step(s) or "")
            if not name or name not in (disarm_script, finish_script):
                continue
            stage = _step_stage(s)
            if stage and stage not in ("teardown",):
                continue
            ver = step_version_of(s)
            role = step_teardown_role(name, ver, onboarded=registry)
            entry = {
                "step_key": str(s.get("step_key") or s.get("step_id") or ""),
                "script_name": name,
                "script_version": ver,
                "enabled": _step_enabled(s),
                "role": role or "",
            }
            related.append(entry)
            if name == disarm_script:
                disarm_steps.append(s)
            if finish_script and name == finish_script:
                finish_steps.append(s)

        enabled_disarm = [s for s in disarm_steps if _step_enabled(s)]
        common = {
            "family": family,
            "footprint_step_keys": list(footprint_keys),
            "required_disarm_script": disarm_script,
            "disarm_min_version": disarm_min,
            "finish_min_version": finish_min,
            "teardown_steps": list(related),
        }
        if not disarm_steps:
            violations.append({**common, "reason": TEARDOWN_REASON_DISARM_MISSING})
        elif not enabled_disarm:
            violations.append({**common, "reason": TEARDOWN_REASON_DISARM_DISABLED})
        else:
            if not any(
                version_at_least(step_version_of(s), disarm_min) for s in enabled_disarm
            ):
                violations.append({**common, "reason": TEARDOWN_REASON_DISARM_BELOW_MIN})

        enabled_finish = [s for s in finish_steps if _step_enabled(s)]
        for s in enabled_finish:
            ver = step_version_of(s)
            if not version_at_least(ver, finish_min):
                violations.append({**common, "reason": TEARDOWN_REASON_FINISH_BELOW_MIN})
                break

    return violations



def make_disarm_result(
    *,
    result: str,
    step_id: str = "",
    exit_code: Optional[int] = None,
    readback_summary: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Build one family disarm_results entry (evidence + machine value)."""
    if result not in DISARM_RESULTS:
        raise ValueError(f"unknown disarm result: {result!r}")
    entry: dict[str, Any] = {
        "result": result,
        "step_id": step_id,
        "exit_code": exit_code,
        "readback_summary": readback_summary or "",
    }
    if reason:
        entry["reason"] = reason
    return entry


def map_step_outcome_to_disarm_result(
    *,
    started: bool,
    success: Optional[bool] = None,
    exit_code: Optional[int] = None,
    readback: Optional[str] = None,
    lease_lost: bool = False,
    incomplete: bool = False,
    skipped: bool = False,
    onboarded_family: bool = False,
    structured_result: Optional[str] = None,
    category_verified: Optional[bool] = None,
) -> str:
    """Map a teardown step outcome to one of the six D1.2 machine values.

    Priority: lease_lost → not_executed; incomplete → incomplete (even when
    the step has not started — SchedulerShutdown / permit-wait cut-off);
    skipped / not started → not_executed; structured_result (from onboarded
    script JSON) when valid; else success path is confirmed only for
    onboarded+readback ok, otherwise executed_unverified; failure → failed;
    readback_failed when marked.

    ``category_verified``（v1.6 §3.6.1 最小适配）：仅当显式 ``False`` 时，
    禁止把原始 readback_failed 提升为正式 readback_failed（成功路径 →
    executed_unverified；失败路径 → failed）。``None``/``True`` 保持原 U1 语义。
    """
    if started and exit_code in PLATFORM_INTERRUPTED_EXIT_CODES:
        return DISARM_RESULT_INCOMPLETE
    if lease_lost:
        return DISARM_RESULT_NOT_EXECUTED
    if incomplete:
        return DISARM_RESULT_INCOMPLETE
    if skipped or not started:
        return DISARM_RESULT_NOT_EXECUTED
    if success is False and structured_result in (DISARM_RESULT_CONFIRMED, DISARM_RESULT_EXECUTED_UNVERIFIED):
        return DISARM_RESULT_FAILED
    if structured_result in DISARM_RESULTS:
        return structured_result
    if readback == "readback_failed":
        if category_verified is False:
            if success is True:
                return DISARM_RESULT_EXECUTED_UNVERIFIED
            return DISARM_RESULT_FAILED
        return DISARM_RESULT_READBACK_FAILED
    if success is True:
        if onboarded_family and readback == "clear":
            return DISARM_RESULT_CONFIRMED
        return DISARM_RESULT_EXECUTED_UNVERIFIED
    if success is False:
        # SIGTERM/SIGKILL family often means platform interrupted the disarm.
        if exit_code in (143, -15, 137, -9):
            return DISARM_RESULT_INCOMPLETE
        return DISARM_RESULT_FAILED
    return DISARM_RESULT_NOT_EXECUTED


def default_not_executed_for_families(
    footprint_families: Iterable[str],
    *,
    reason: str = "",
) -> dict[str, dict[str, Any]]:
    """Seed disarm_results for every footprint family as not_executed."""
    out: dict[str, dict[str, Any]] = {}
    for family in footprint_families:
        out[family] = make_disarm_result(
            result=DISARM_RESULT_NOT_EXECUTED,
            reason=reason,
        )
    return out


def probe_result_policy(
    family: str,
    entry: Mapping[str, Any],
    *,
    platform: str | None,
    model: str | None,
    script_name: str,
    script_version: str,
    package_sha256: str | None,
    token_valid: bool,
    onboarded: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """D2.5 pure policy; identities come from callers' authoritative facts.

    The script's formal value/verified flag never authorizes an upgrade. U4
    uses this same policy for init and discharge. No real combinations may be
    registered before the Planner confirms #3723 §3.6.8.
    """
    registry = ONBOARDED if onboarded is None else onboarded
    evidence = entry.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    if family == "usb_net":
        # ADR-0066 D4.4 / B13 U2: usb_net has no device test APK; trust requires
        # dual-side readback confirming device sys.usb.state == "adb" AND host
        # bridge detachment via stp-agent-priv usbnet-detach.
        raw = evidence.get("readback")
        mode = evidence.get("mode")
        successful = evidence.get("success") is True
        kind = evidence.get("kind")
        device_usb_state = str(evidence.get("device_usb_state") or "").strip().lower()
        host_bridge_detached = evidence.get("host_bridge_detached") is True
        observed_usbnet = {
            "device_usb_state": device_usb_state or None,
            "host_bridge_detached": evidence.get("host_bridge_detached"),
            "readback": raw,
            "kind": kind,
            "mode": mode,
            "script_name": script_name or evidence.get("script_name"),
            "script_version": script_version or evidence.get("script_version"),
        }
        reason = ""
        if not token_valid:
            reason = "token_invalid"
        elif mode not in ("probe", "disarm"):
            reason = "mode_missing"
        elif device_usb_state != "adb" or not host_bridge_detached:
            reason = "usbnet_dual_readback_incomplete"
        elif raw not in PROBE_READBACK_VALUES:
            reason = "readback_invalid"
        elif raw != "clear" or kind != "ok":
            reason = "readback_not_clear"
        elif mode == "disarm" and not successful:
            reason = "disarm_not_successful"
        verified = not reason
        result = DISARM_RESULT_CONFIRMED if verified else DISARM_RESULT_FAILED
        code = entry.get("exit_code")
        if code in PLATFORM_INTERRUPTED_EXIT_CODES:
            result = DISARM_RESULT_INCOMPLETE
            verified = False
            reason = reason or "platform_interrupted"
        return {
            "result": result,
            "trusted": verified,
            "reason": reason,
            "expected": [{"device_usb_state": "adb", "host_bridge_detached": True, "readback": "clear", "kind": "ok"}],
            "observed": observed_usbnet,
            "report_ref": None,
        }
    observed = {
        "platform": platform,
        "model": model,
        "permission_model": evidence.get("permission_model"),
        "script_name": script_name,
        "script_version": script_version,
        "package_sha256": package_sha256,
    }
    identity_fields = PROBE_TOOL_IDENTITY_FIELDS.get(family, ())
    observed.update({key: evidence.get(key) for key in identity_fields})
    combinations = (registry.get(family) or {}).get("verified_device_classes") or []
    expected = [dict(c) for c in combinations if isinstance(c, Mapping)]
    match = next((c for c in expected if c.get("report_ref")
                  and all(observed[k] and observed[k] == c.get(k) for k in observed)), None)
    reason = ""
    if not token_valid:
        reason = "token_invalid"
    elif observed["permission_model"] not in ("root", "non-root"):
        reason = "permission_unknown"
    elif not identity_fields or not all(observed.values()):
        reason = "identity_missing"
    elif evidence.get("package_sha256") != package_sha256:
        reason = "package_mismatch"
    elif evidence.get("script_name") != script_name or evidence.get("script_version") != script_version:
        reason = "script_mismatch"
    elif match is None:
        reason = "combination_unverified"
    elif str(evidence.get("boot_completed")) != "1":
        reason = "boot_incomplete"
    raw = evidence.get("readback")
    mode = evidence.get("mode")
    successful = evidence.get("success") is True
    kind = evidence.get("kind")
    verified = not reason
    if raw not in PROBE_READBACK_VALUES:
        result = DISARM_RESULT_FAILED
    elif mode == "probe":
        result = (DISARM_RESULT_CONFIRMED if verified and raw == "clear" and kind == "ok"
                  else DISARM_RESULT_FAILED)
    elif mode == "disarm":
        if verified and successful and raw == "clear" and kind == "ok":
            result = DISARM_RESULT_CONFIRMED
        elif successful and raw in ("clear", "absent", "not_installed"):
            result = DISARM_RESULT_EXECUTED_UNVERIFIED
        else:
            # 1.0.8 readback failure does not prove completed disarm (§3.8.3).
            result = DISARM_RESULT_FAILED
    else:
        result = DISARM_RESULT_EXECUTED_UNVERIFIED if successful else DISARM_RESULT_FAILED
        reason = reason or "mode_missing"
        verified = False
    code = entry.get("exit_code")
    if code in PLATFORM_INTERRUPTED_EXIT_CODES:
        result = DISARM_RESULT_INCOMPLETE
    return {
        "result": result,
        "trusted": verified,
        "reason": reason,
        "expected": expected,
        "observed": observed,
        "report_ref": match.get("report_ref") if match else None,
    }


def disarm_execution_budget(step: Mapping[str, Any]) -> tuple[int, str | None]:
    raw = step.get("timeout_seconds")
    if type(raw) is int and raw > 0:
        return raw, None
    return 300, "legacy_missing_wall_clock"


def freeze_disarm_guard(
    steps: list[Mapping[str, Any]], *, now: float, abort_at: float | None,
    fencing_token: str, agent_instance_id: str,
) -> dict[str, Any]:
    """Freeze Q/E/job ceilings once; caller supplies selected enabled teardown."""
    budgets = {}
    for step in steps:
        if step.get("enabled") is False:
            continue
        key = str(step.get("step_id") or script_name_from_step(step))
        budget, reason = disarm_execution_budget(step)
        budgets[key] = {
            "seconds": budget, "reason": reason,
            "script_name": script_name_from_step(step),
            "script_version": step_version_of(step),
            "package_sha256": step.get("package_sha256"),
        }
    t0 = min(now, abort_at) if abort_at is not None else now
    return {
        "protocol": DISARM_GUARD_PROTOCOL,
        "t0": t0,
        "job_deadline": t0 + min(DISARM_QUEUE_SECONDS + sum(s["seconds"] for s in budgets.values()), DISARM_JOB_MAX_SECONDS),
        "queue_remaining": float(DISARM_QUEUE_SECONDS),
        "step_budgets": budgets, "step_deadlines": {},
        "step_started_at": {}, "first_server_at": now,
        "seq": -1, "progress_seq": -1,
        "fencing_token": fencing_token, "agent_instance_id": agent_instance_id,
        "last_server_at": now,
    }


def receive_disarm_evidence(
    guard: Mapping[str, Any], evidence: Mapping[str, Any], *, now: float,
    via_coordinator: bool,
) -> dict[str, Any]:
    """Advance only strictly increasing sequences at server receipt time."""

    out = deepcopy(dict(guard))
    if now < out["last_server_at"]:
        out["reason"] = "clock_regressed"
        return out
    out["last_server_at"] = now
    if out.get("reason") == "clock_regressed":
        return out
    seq = evidence.get("seq")
    if type(seq) is not int or seq <= out["seq"]:
        # A sequence first seen via extend-batch may subsequently arrive on
        # the mandatory coordinator channel. Replays on either channel do
        # not refresh any previously accepted evidence.
        if via_coordinator and seq == out["seq"] and seq > out.get("coordinator_seq", -1):
            out.update(coordinator_seen_at=now, coordinator_seq=seq)
        return out
    phase = evidence.get("phase")
    key = evidence.get("step_id")
    step = out["step_budgets"].get(key)
    if phase not in ("queue", "execute") or step is None:
        return out
    if any(evidence.get(k) != step.get(k) for k in ("script_name", "script_version", "package_sha256")):
        return out
    # Consumed queue time is charged on *every* transition, including retries.
    if out.get("phase") == "queue":
        elapsed = max(0, now - out["queue_accounted_at"])
        out["queue_remaining"] = max(0, out["queue_remaining"] - elapsed)
    if key != out.get("step_id"):
        out.pop("progress_seen_at", None)
    out.update(seq=seq, phase=phase, step_id=key)
    if via_coordinator:
        out["coordinator_seen_at"] = now
        out["coordinator_seq"] = seq
    if phase == "queue":
        out["queue_accounted_at"] = now
        out["queue_deadline"] = min(now + out["queue_remaining"], out["job_deadline"])
        out["queue_seen_at"] = now
    else:
        deadlines = out["step_deadlines"]
        deadlines.setdefault(key, min(now + step["seconds"], out["job_deadline"]))
        out.setdefault("step_started_at", {}).setdefault(key, now)
        progress = evidence.get("progress_seq")
        if type(progress) is int and progress > 0 and progress > out["progress_seq"]:
            out["progress_seq"] = progress
            out["progress_seen_at"] = now
    return out


def disarm_guard_deadline(
    guard: Mapping[str, Any] | None, *, now: float, owner_valid: bool,
    execution_heartbeat_at: float | None,
    execution_heartbeat_timeout_seconds: int = 60,
) -> float | None:
    """One protection rule for reaper/recycler/projection; no DB or clocks."""
    if not guard or not owner_valid or guard.get("reason") == "clock_regressed":
        return None
    if now < guard.get("last_server_at", now):
        return None
    coord = guard.get("coordinator_seen_at")
    if coord is None or not 0 <= now - coord < DISARM_EVIDENCE_FRESH_SECONDS:
        return None
    deadline = guard["job_deadline"]
    key = guard.get("step_id")
    # A retry of an executed step can never reset or evade its frozen E.
    step_deadline = guard.get("step_deadlines", {}).get(key)
    if step_deadline is not None:
        deadline = min(deadline, step_deadline)
    if guard.get("phase") == "queue":
        seen = guard.get("queue_seen_at")
        deadline = min(deadline, guard.get("queue_deadline", deadline))
    elif guard.get("phase") == "execute":
        seen = guard.get("progress_seen_at")
        if execution_heartbeat_at is None:
            return None
        deadline = min(deadline, execution_heartbeat_at + execution_heartbeat_timeout_seconds)
    else:
        return None
    if seen is None:
        return None
    deadline = min(deadline, seen + DISARM_EVIDENCE_FRESH_SECONDS,
                   coord + DISARM_EVIDENCE_FRESH_SECONDS)
    return deadline if now < deadline else None


def probe_entry_response(family: str, entry: Mapping[str, Any], policy: Mapping[str, Any], *, entry_point: str) -> dict[str, Any]:
    """Shared four-entry refusal contract, including U4's future init wiring."""
    privileged = entry.get("result") in (DISARM_RESULT_CONFIRMED, DISARM_RESULT_READBACK_FAILED)
    if (policy.get("trusted") and (not privileged or policy.get("result") == entry.get("result"))) or not privileged:
        return {"status_code": 200, "use_trace": False, "ignore": False}
    diagnostic = {"code": "UNVERIFIED_PROBE_RESULT", "family": family,
                  "reason": policy.get("reason") or "raw_result_mismatch", "expected": policy.get("expected"),
                  "observed": policy.get("observed"), "report_ref": policy.get("report_ref")}
    return {**diagnostic, "status_code": 422 if entry_point in ("discharge", "init_check") else 200,
            "use_trace": entry_point == "complete", "ignore": entry_point == "late"}


def disarm_guard_expiry(guard: Mapping[str, Any], *, execution_heartbeat_deadline: float | None = None) -> float:
    """Absolute next applicable phase limit, also used by candidate selection."""
    deadline = guard["job_deadline"]
    key = guard.get("step_id")
    deadline = min(deadline, guard.get("step_deadlines", {}).get(key, deadline))
    phase = guard.get("phase")
    if phase == "queue":
        deadline = min(deadline, guard.get("queue_deadline", deadline),
                       guard.get("queue_seen_at", guard["last_server_at"]) + DISARM_EVIDENCE_FRESH_SECONDS)
    elif phase == "execute":
        started = guard.get("step_started_at", {}).get(key, guard["t0"])
        deadline = min(deadline, guard.get("progress_seen_at", started) + DISARM_EVIDENCE_FRESH_SECONDS)
        if execution_heartbeat_deadline is not None:
            deadline = min(deadline, execution_heartbeat_deadline)
    deadline = min(deadline, guard.get("coordinator_seen_at", guard.get("first_server_at", guard["t0"])) + DISARM_EVIDENCE_FRESH_SECONDS)
    if guard.get("reason") == "clock_regressed":
        return guard["t0"]
    return deadline


def _flash_remediation_blocker(
    *,
    cause: str | None,
    source_job_terminal_info: Mapping[str, Any] | None,
) -> str | None:
    """Return non-clean failure blocker reason for ``flash_integrity`` remediation."""
    cause_lower = str(cause or "").strip().lower()
    info = source_job_terminal_info if isinstance(source_job_terminal_info, Mapping) else None
    reason_lower = str((info or {}).get("reason") or "").strip().lower()
    err_lower = str((info or {}).get("error_message") or "").strip().lower()
    status_upper = str((info or {}).get("status") or "").strip().upper()
    prev_upper = str((info or {}).get("previous_status") or "").strip().upper()
    abort_intensity = str((info or {}).get("abort_intensity") or "").strip().lower()

    if (
        (info is not None and info.get("force_abort") is True)
        or abort_intensity == "force"
        or "force_abort" in cause_lower
        or "force_abort" in reason_lower
        or "force_abort" in err_lower
    ):
        return "force_abort"
    if (
        (info is not None and (info.get("unknown_recovered") is True or info.get("from_unknown") is True))
        or status_upper == "UNKNOWN"
        or prev_upper == "UNKNOWN"
        or "unknown" in cause_lower
        or "unknown" in reason_lower
    ):
        return "unknown_recovery"
    if (
        (info is not None and info.get("lease_lost") is True)
        or err_lower == "device_lease_not_held"
        or "lease_lost" in cause_lower
        or "lease_lost" in reason_lower
    ):
        return "lease_lost"
    if (
        (
            info is not None
            and (
                info.get("graceful_shutdown") is True
                or info.get("unverified_shutdown") is True
                or info.get("shutdown_interrupted") is True
            )
        )
        or "graceful_shutdown" in cause_lower
        or "graceful_shutdown" in reason_lower
        or "graceful_shutdown" in err_lower
    ):
        return "graceful_shutdown_unverified"
    if info is None:
        return "source_job_terminal_info_missing"
    if status_upper and status_upper != "FAILED":
        return "source_job_not_clean_failed"
    if not status_upper and info.get("clean_failure") is not True:
        return "source_job_not_clean_failed"
    return None


def classify_debt_discharge_capability(
    family: str,
    *,
    platform: str | None,
    model: str | None,
    cause: str | None,
    source_job_terminal_info: Mapping[str, Any] | None = None,
    remediation_enabled: bool = False,
) -> tuple[str, str | None]:
    """Classify how an open debt of ``family`` can be discharged (#4406 U1).

    Returns ``(capability, blocker_reason)`` where ``capability`` is one of:
    ``auto_discharge`` | ``disarm_only_unverified`` | ``remediation_flash`` |
    ``manual_override_only``.
    """
    spec = OBLIGATION_FAMILIES.get(family)
    if spec is None:
        return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, "unregistered_family"

    if spec["auto_discharge_mode"] == AUTO_DISCHARGE_AGENT_DISARM_SCRIPT:
        onboard_spec = ONBOARDED.get(family)
        if not isinstance(onboard_spec, Mapping):
            return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, "not_onboarded"
        classes = onboard_spec.get("verified_device_classes") or []
        if family in PROBE_TOOL_IDENTITY_FIELDS or classes:
            plat = (platform or "").strip()
            mdl = (model or "").strip()
            matched = any(
                isinstance(c, Mapping)
                and bool(c.get("report_ref"))
                and plat
                and mdl
                and str(c.get("platform") or "").strip() == plat
                and str(c.get("model") or "").strip() == mdl
                for c in classes
            )
            if not matched:
                return DISCHARGE_CAPABILITY_DISARM_ONLY_UNVERIFIED, "combination_unverified"
        return DISCHARGE_CAPABILITY_AUTO_DISCHARGE, None

    if spec["remediation_mode"] == REMEDIATION_ATOMIC_REFLASH:
        blocker = _flash_remediation_blocker(
            cause=cause,
            source_job_terminal_info=source_job_terminal_info,
        )
        if blocker is not None:
            if blocker == "source_job_terminal_info_missing" and not remediation_enabled:
                return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, "remediation_disabled"
            return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, blocker
        if not remediation_enabled:
            return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, "remediation_disabled"
        return DISCHARGE_CAPABILITY_REMEDIATION_FLASH, None

    return DISCHARGE_CAPABILITY_MANUAL_OVERRIDE_ONLY, "no_auto_discharge_script"


def is_split_disarm_step_for_family(
    family: str,
    step_script_name: str | None,
    step_version: str | None,
    *,
    onboarded: Mapping[str, Any] | None = None,
) -> bool:
    """True iff ``(step_script_name, step_version)`` is the split ``disarm_onboarded`` step.

    Used by control-plane entry paths (#3837) so legacy unsplit ``*_finish@1.0.x``
    failures fall back to ``unverified`` (ADR-0061 D8.4) rather than ``DEBT``.
    """
    registry = ONBOARDED if onboarded is None else onboarded
    if not family or family not in registry:
        return False
    spec = FAMILY_STEPS.get(family)
    if not spec or not step_script_name:
        return False
    script = str(step_script_name).strip()
    if script not in spec.get("disarm_onboarded", ()):
        return False
    ver = (step_version or "").strip() if isinstance(step_version, str) else ""
    if step_teardown_role(script, ver, onboarded=registry) != STEP_ROLE_DISARM:
        return False
    if script in spec.get("disarm", ()):
        min_ver = str((registry.get(family) or {}).get("disarm_min_version") or "")
        return bool(min_ver and version_at_least(ver, min_ver))
    return True
