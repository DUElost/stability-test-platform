// Package engine implements the V2 Native Six-Stage Execution Engine for
// stp-agent (ADR-0073, ADR-0061, ADR-0069, ADR-0048, 07-execution-protocol).
package engine

import (
	"context"
	"errors"
	"strings"

	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

// Authoritative V2 obligation families (ADR-0073 D5.1 + backend/agent/contracts/device_return.py).
const (
	FamilyMTBF           = "mtbf"
	FamilyPowerCycle     = "power-cycle"
	FamilyGPU            = "gpu"
	FamilyMonkey         = "monkey"
	FamilySleep          = "sleep"
	FamilyAgingDDR       = "aging-ddr"
	FamilyUSBNet         = "usb_net"
	FamilyFlashIntegrity = "flash_integrity"
)

// AllObligationFamilies enumerates all 8 V2 obligation families in deterministic order.
var AllObligationFamilies = []string{
	FamilyAgingDDR,
	FamilyFlashIntegrity,
	FamilyGPU,
	FamilyMonkey,
	FamilyMTBF,
	FamilyPowerCycle,
	FamilySleep,
	FamilyUSBNet,
}

var validObligationFamilies = map[string]struct{}{
	FamilyMTBF:           {},
	FamilyPowerCycle:     {},
	FamilyGPU:            {},
	FamilyMonkey:         {},
	FamilySleep:          {},
	FamilyAgingDDR:       {},
	FamilyUSBNet:         {},
	FamilyFlashIntegrity: {},
}

// platformInterruptedExitCodes mirrors backend/agent/contracts/device_return.py::PLATFORM_INTERRUPTED_EXIT_CODES.
var platformInterruptedExitCodes = map[int]struct{}{
	124: {},
	125: {},
	143: {},
	-15: {},
	137: {},
	-9:  {},
}

// IsValidObligationFamily reports whether family is one of the 8 canonical ADR-0073 D5 families.
func IsValidObligationFamily(family string) bool {
	_, ok := validObligationFamilies[strings.TrimSpace(family)]
	return ok
}

// NormalizeActionName strips an optional "builtin:" or "script:" prefix and whitespace.
func NormalizeActionName(raw string) string {
	s := strings.TrimSpace(raw)
	if strings.HasPrefix(s, "builtin:") {
		return strings.TrimSpace(strings.TrimPrefix(s, "builtin:"))
	}
	if strings.HasPrefix(s, "script:") {
		return strings.TrimSpace(strings.TrimPrefix(s, "script:"))
	}
	return s
}

// SpecialtyObligationFamily maps a Plan/Dispatch specialty_key to its canonical
// obligation family, returning "" if the specialty does not map to a registered family.
func SpecialtyObligationFamily(specialtyKey string) string {
	switch strings.ToLower(strings.TrimSpace(specialtyKey)) {
	case "mtbf":
		return FamilyMTBF
	case "power-cycle", "powercycle", "power_cycle":
		return FamilyPowerCycle
	case "gpu":
		return FamilyGPU
	case "monkey":
		return FamilyMonkey
	case "sleep":
		return FamilySleep
	case "aging-ddr", "aging_ddr", "ddr":
		return FamilyAgingDDR
	case "usb_net", "usb-net", "usbnet":
		return FamilyUSBNet
	case "flash", "flash_integrity", "flash-integrity":
		return FamilyFlashIntegrity
	default:
		return ""
	}
}

func isAlwaysOnlineSpecialty(spec string) bool {
	switch spec {
	case "monkey", "mtbf", "sleep", "gpu", "standby":
		return true
	default:
		return false
	}
}

// IsOfflineExpected mirrors backend/services/plan_run_offline_policy.py (ADR-0072 D2.1)
// with V2 stage scoping (ADR-0073 D2.1 & D4.1): returns true when device ADB
// offline/reboot is expected DURING Stage 4A monitoring (power-cycle, aging-ddr,
// or pure flash runs). Stage 1 WORKFLOW_STAGE_FLASH steps inside a combined Plan
// (e.g. 1.FLASH -> 3.TEST_LAUNCH(monkey) -> 4A) have already completed and booted
// before Stage 4A starts, so they MUST NOT disable Stage 4A sys.boot_completed=1.
func IsOfflineExpected(specialtyKey string, steps []*agentv2.StageStepSpec) bool {
	spec := strings.ToLower(strings.TrimSpace(specialtyKey))
	switch spec {
	case "power-cycle", "powercycle", "power_cycle",
		"aging-ddr", "aging_ddr", "ddr",
		"flash", "vbus-flash", "vbus_flash":
		return true
	}

	alwaysOnline := isAlwaysOnlineSpecialty(spec)
	hasFlashStageStep := false
	hasPostFlashStageStep := false

	for _, st := range steps {
		if st == nil {
			continue
		}
		stage := st.GetStage()
		if stage == agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH {
			hasFlashStageStep = true
			continue
		}
		if stage == agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM ||
			stage == agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT {
			continue
		}
		if stage == agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH ||
			stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR ||
			stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL ||
			stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
			hasPostFlashStageStep = true
		}

		name := strings.ToLower(NormalizeActionName(st.GetActionName()))
		switch name {
		case "powercycle_setup", "powercycle_check", "powercycle_adb_patrol",
			"aging_ddr_setup", "aging_ddr_check":
			return true
		}
		if !alwaysOnline && (strings.HasPrefix(name, "flash_") || strings.HasPrefix(name, "vbus_flash")) {
			return true
		}
	}
	return hasFlashStageStep && !hasPostFlashStageStep && !alwaysOnline
}

// FootprintFamilyForStep returns the obligation family conservatively established
// when step begins execution (ADR-0061 / device_return.py::FAMILY_STEPS + ADR-0073 D5.1).
func FootprintFamilyForStep(stage agentv2.WorkflowStage, actionName string, params map[string]any) string {
	if stage == agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH {
		return FamilyFlashIntegrity
	}
	if explicit := extractExplicitFamily(params); explicit != "" {
		return explicit
	}
	name := strings.ToLower(NormalizeActionName(actionName))
	switch name {
	case "powercycle_setup", "powercycle_launch":
		return FamilyPowerCycle
	case "sleep_setup", "sleep_launch":
		return FamilySleep
	case "mtbf_setup", "mtbf_launch":
		return FamilyMTBF
	case "gpu_setup", "gpu_launch":
		return FamilyGPU
	case "monkey_setup", "monkey_launch", "monkey_test":
		return FamilyMonkey
	case "aging_ddr_setup", "aging_ddr_launch", "aging_ddr_test", "ddr_setup", "ddr_launch":
		return FamilyAgingDDR
	case "setup_network", "usb_net_setup":
		return FamilyUSBNet
	}
	if strings.HasPrefix(name, "flash_") {
		return FamilyFlashIntegrity
	}
	return ""
}

// DisarmFamilyForStep resolves which obligation family a Stage 5A disarm step clears.
func DisarmFamilyForStep(actionName string, params map[string]any, specialtyKey string) string {
	if explicit := extractExplicitFamily(params); explicit != "" {
		return explicit
	}
	name := strings.ToLower(NormalizeActionName(actionName))
	switch name {
	case "powercycle_disarm", "powercycle_finish":
		return FamilyPowerCycle
	case "sleep_disarm", "sleep_finish":
		return FamilySleep
	case "mtbf_disarm", "mtbf_finish":
		return FamilyMTBF
	case "gpu_disarm", "gpu_finish":
		return FamilyGPU
	case "monkey_disarm", "monkey_teardown", "monkey_finish":
		return FamilyMonkey
	case "aging_ddr_disarm", "aging_ddr_finish", "aging_ddr_teardown", "ddr_disarm", "ddr_finish":
		return FamilyAgingDDR
	case "teardown_network", "usb_net_disarm":
		return FamilyUSBNet
	case "stop_process":
		return SpecialtyObligationFamily(specialtyKey)
	default:
		return ""
	}
}

func extractExplicitFamily(params map[string]any) string {
	if params == nil {
		return ""
	}
	raw, ok := params["obligation_family"]
	if !ok {
		return ""
	}
	s, ok := raw.(string)
	if !ok {
		return ""
	}
	s = strings.TrimSpace(s)
	if IsValidObligationFamily(s) {
		return s
	}
	return ""
}

// ParseDisarmResultStatus converts a machine-stable lowercase/uppercase status token
// (matching backend/agent/contracts/device_return.py) into DisarmResultStatus.
func ParseDisarmResultStatus(raw string) agentv2.DisarmResultStatus {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "confirmed", "disarm_result_confirmed":
		return agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED
	case "executed_unverified", "disarm_result_executed_unverified":
		return agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED
	case "failed", "disarm_result_failed":
		return agentv2.DisarmResultStatus_DISARM_RESULT_FAILED
	case "readback_failed", "disarm_result_readback_failed":
		return agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED
	case "not_executed", "disarm_result_not_executed":
		return agentv2.DisarmResultStatus_DISARM_RESULT_NOT_EXECUTED
	case "incomplete", "disarm_result_incomplete":
		return agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE
	default:
		return agentv2.DisarmResultStatus_DISARM_RESULT_UNSPECIFIED
	}
}

// ClassifyDisarmOutcome enforces ADR-0061 / ADR-0073 D5.1 6-value disarm semantics:
//
//   - Context timeout/cancel or platform-interrupted exit codes -> INCOMPLETE
//   - Explicit readback failure -> READBACK_FAILED
//   - Non-zero exit code -> FAILED (never CONFIRMED)
//   - ExitCode == 0 WITH verified device-side readback -> CONFIRMED
//   - ExitCode == 0 WITHOUT verified device-side readback -> EXECUTED_UNVERIFIED
//
// Step execution success (ExitCode == 0) NEVER implies DISARM_RESULT_CONFIRMED
// on its own.
func ClassifyDisarmOutcome(res StepResult, err error) (agentv2.DisarmResultStatus, string) {
	evidence := strings.TrimSpace(res.ProbeEvidence)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) || res.TimedOut || res.KilledByCancel {
			if evidence == "" {
				evidence = "interrupted:" + err.Error()
			}
			return agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE, evidence
		}
		if res.ReadbackFailed {
			if evidence == "" {
				evidence = "readback_error:" + err.Error()
			}
			return agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED, evidence
		}
		if evidence == "" {
			evidence = "exec_error:" + err.Error()
		}
		return agentv2.DisarmResultStatus_DISARM_RESULT_FAILED, evidence
	}

	if res.TimedOut || res.KilledByCancel {
		if evidence == "" {
			evidence = "interrupted_timeout_or_cancel"
		}
		return agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE, evidence
	}

	if res.ReadbackFailed {
		if evidence == "" {
			evidence = "readback_failed"
		}
		return agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED, evidence
	}

	if res.ExitCode != 0 {
		if _, interrupted := platformInterruptedExitCodes[res.ExitCode]; interrupted {
			if evidence == "" {
				evidence = "platform_interrupted_exit_code"
			}
			return agentv2.DisarmResultStatus_DISARM_RESULT_INCOMPLETE, evidence
		}
		if res.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
			if evidence == "" {
				evidence = "readback_failed"
			}
			return agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED, evidence
		}
		if evidence == "" {
			evidence = "nonzero_exit_code"
		}
		return agentv2.DisarmResultStatus_DISARM_RESULT_FAILED, evidence
	}

	// ExitCode == 0: check explicit structured status first, then ReadbackConfirmed.
	if res.DisarmStatus != agentv2.DisarmResultStatus_DISARM_RESULT_UNSPECIFIED {
		if res.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED && !res.ReadbackConfirmed && evidence == "" {
			evidence = "explicit_confirmed"
		}
		if evidence == "" {
			evidence = strings.ToLower(res.DisarmStatus.String())
		}
		return res.DisarmStatus, evidence
	}

	if res.ReadbackConfirmed {
		if evidence == "" {
			evidence = "readback_confirmed"
		}
		return agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED, evidence
	}

	if evidence == "" {
		evidence = "exit_zero_without_readback"
	}
	return agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED, evidence
}
