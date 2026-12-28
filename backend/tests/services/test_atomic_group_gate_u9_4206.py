"""B12-U9 / #4206 C13 — atomic_group 派发硬闸与保存往返守卫。

覆盖（与 U4b 端到端承载、C13 三条验收一一对应）：
1. 保存往返：PlanStepIn 不得静默吞 ``atomic_group`` /
   ``skip_satisfies_delivery``，经 lifecycle 装配后原样保留；
2. 派发硬闸 fail-closed：目标主机已上报原子保护能力（``atomic_commit``
   或字面 ``critical_section_guard``）且刷机步骤缺 ``atomic_group`` 时，
   以机读原因码 ``atomic_protection_lost`` 拒绝；MTK ``flash_firmware``
   无内置模板同样命中；
3. 滚动降级（C13.3）：无能力主机上的无组刷机 Plan 必须放行，不得误拒。
"""
from __future__ import annotations

import pytest

from backend.agent.contracts.capabilities import ATOMIC_COMMIT
from backend.api.routes.plans import PlanStepIn, _assemble_lifecycle_for_validation
from backend.models.plan import PlanStep
from backend.services.plan_dispatcher_core import (
    ATOMIC_PROTECTION_LOST,
    PlanDispatchError,
    check_atomic_protection_gate,
    find_atomic_protection_violations,
    host_supports_atomic_protection,
)

CAPABLE = [ATOMIC_COMMIT]
CAPABLE_LITERAL = ["critical_section_guard"]
OLD_HOST: list[str] = []


def _step(**kw) -> PlanStep:
    defaults = dict(
        plan_id=1,
        step_key="flash",
        script_name="flash_firmware",
        script_version="1.4.4",
        stage="init",
        sort_order=0,
        timeout_seconds=1800,
        retry=0,
        enabled=True,
        atomic_group=None,
        skip_satisfies_delivery=False,
    )
    defaults.update(kw)
    return PlanStep(**defaults)


def _gate(steps, *, caps_by_host, device_host=None):
    if device_host is None:
        device_host = {11: "host-a", 12: "host-b"}
    return find_atomic_protection_violations(
        steps,
        device_host_map=device_host,
        host_capabilities_by_host=caps_by_host,
    )


# ── 保存往返：后端不得静默吞键 ──────────────────────────────────────────────


def test_plan_step_in_roundtrip_preserves_atomic_fields():
    step = PlanStepIn(
        step_key="flash",
        script_name="flash_firmware_unisoc",
        script_version="1.0.8",
        stage="init",
        sort_order=0,
        atomic_group="flash_delivery",
        skip_satisfies_delivery=True,
    )
    assert step.atomic_group == "flash_delivery"
    assert step.skip_satisfies_delivery is True

    lifecycle = _assemble_lifecycle_for_validation([step], None, None)
    init = lifecycle["init"]
    assert init[0]["atomic_group"] == "flash_delivery"
    assert init[0]["skip_satisfies_delivery"] is True


def test_plan_step_in_unconfigured_writes_no_atomic_keys():
    step = PlanStepIn(
        step_key="flash",
        script_name="flash_firmware",
        script_version="1.4.4",
        stage="init",
        sort_order=0,
    )
    lifecycle = _assemble_lifecycle_for_validation([step], None, None)
    init = lifecycle["init"]
    assert "atomic_group" not in init[0]
    assert "skip_satisfies_delivery" not in init[0]


# ── 能力判定 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("caps", [CAPABLE, CAPABLE_LITERAL, ["scan_round_v1", ATOMIC_COMMIT]])
def test_host_supports_atomic_protection(caps):
    assert host_supports_atomic_protection(caps) is True


@pytest.mark.parametrize("caps", [OLD_HOST, None, ["scan_round_v1"], "not-a-list"])
def test_host_without_capability_is_rolling_degradation(caps):
    assert host_supports_atomic_protection(caps) is False


# ── C13.2：能力主机 + 无组刷机 → fail-closed ───────────────────────────────


@pytest.mark.parametrize(
    "script_name",
    ["flash_firmware", "flash_firmware_unisoc", "flash_firmware_unisoc_bsl",
     "flash_firmware_unisoc_bsl_vbus"],
)
@pytest.mark.parametrize("caps", [CAPABLE, CAPABLE_LITERAL])
def test_groupless_flash_rejected_on_capable_host(script_name, caps):
    violations = _gate(
        [_step(script_name=script_name)],
        caps_by_host={"host-a": caps, "host-b": OLD_HOST},
    )
    assert len(violations) == 1
    v = violations[0]
    assert v["code"] == ATOMIC_PROTECTION_LOST == "atomic_protection_lost"
    assert v["script_name"] == script_name
    assert v["host_id"] == "host-a"
    assert v["device_ids"] == [11]


def test_gate_error_detail_is_machine_readable():
    with pytest.raises(PlanDispatchError) as excinfo:
        check_atomic_protection_gate(
            [_step()],
            device_host_map={11: "host-a"},
            host_capabilities_by_host={"host-a": CAPABLE},
        )
    detail = excinfo.value.detail()
    assert isinstance(detail, dict)
    assert detail["code"] == "atomic_protection_lost"
    assert detail["violations"][0]["step_key"] == "flash"
    assert "atomic_protection_lost" in detail["message"]


def test_guard_capable_script_declaration_also_gated():
    """非已知族但脚本版本声明 critical_section_guard 的步骤同样受闸。"""
    violations = find_atomic_protection_violations(
        [_step(script_name="vendor_flash_x", script_version="2.0.0")],
        device_host_map={11: "host-a"},
        host_capabilities_by_host={"host-a": CAPABLE},
        guard_capable_script_keys={("vendor_flash_x", "2.0.0")},
    )
    assert len(violations) == 1


# ── 放行路径：有组 / 非刷机 / 禁用 / C13.3 无能力主机 ──────────────────────


def test_grouped_flash_passes_on_capable_host():
    assert _gate(
        [_step(atomic_group="flash_delivery")],
        caps_by_host={"host-a": CAPABLE, "host-b": CAPABLE},
    ) == []


def test_groupless_flash_passes_on_old_hosts_c13_3():
    """C13.3：无能力主机滚动降级放行，不得误拒。"""
    assert _gate(
        [_step()],
        caps_by_host={"host-a": OLD_HOST, "host-b": None},
    ) == []
    # 混合舰队：只有无能力主机承载本次设备时同样放行。
    assert _gate(
        [_step()],
        caps_by_host={"host-a": CAPABLE, "host-b": OLD_HOST},
        device_host={12: "host-b"},
    ) == []


def test_non_flash_and_disabled_steps_never_gated():
    steps = [
        _step(step_key="prep", script_name="prepare_device"),
        _step(step_key="flash_off", enabled=False),
    ]
    assert _gate(steps, caps_by_host={"host-a": CAPABLE, "host-b": CAPABLE}) == []


def test_capable_host_without_devices_not_gated():
    assert _gate(
        [_step()],
        caps_by_host={"host-a": CAPABLE},
        device_host={},
    ) == []
