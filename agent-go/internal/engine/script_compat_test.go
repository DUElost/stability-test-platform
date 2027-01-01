package engine

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/execrunner"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

func writeCompatScript(t *testing.T, scriptsRoot, name, version, body string) string {
	t.Helper()
	dir := filepath.Join(scriptsRoot, name)
	if version != "" {
		dir = filepath.Join(dir, version)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir script dir: %v", err)
	}
	scriptPath := filepath.Join(dir, "run.sh")
	if err := os.WriteFile(scriptPath, []byte("#!/bin/sh\n"+body), 0o755); err != nil {
		t.Fatalf("write script: %v", err)
	}
	return dir
}

func runCompatScript(
	t *testing.T,
	exec *DefaultStepExecutor,
	jobID int64,
	epoch uint64,
	stage agentv2.WorkflowStage,
	name, version string,
	params map[string]any,
) (StepResult, error) {
	t.Helper()
	return exec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{
			JobID:             jobID,
			PlanRunID:         1,
			RootPlanRunID:     1,
			HostID:            "h-compat",
			DeviceSerial:      "S-COMPAT",
			ExecutionEpoch:    epoch,
			LeaseFencingToken: 7,
			SpecialtyKey:      "monkey",
		},
		Stage: stage,
		Step: &agentv2.StageStepSpec{
			StepId:        name,
			ActionKind:    agentv2.ActionKind_ACTION_KIND_SCRIPT,
			ActionName:    name,
			ActionVersion: version,
		},
		Params: params,
	})
}

func envLine(stdout, key string) (string, bool) {
	prefix := key + "="
	for _, line := range strings.Split(stdout, "\n") {
		if strings.HasPrefix(line, prefix) {
			return strings.TrimPrefix(line, prefix), true
		}
	}
	return "", false
}

func TestScriptCompatSharedJobLogDirAcrossSetupAndTeardownNetwork(t *testing.T) {
	root := t.TempDir()
	agentDir := filepath.Join(root, "agent")
	scriptsRoot := filepath.Join(agentDir, "scripts")
	if err := os.MkdirAll(agentDir, 0o755); err != nil {
		t.Fatalf("mkdir agent dir: %v", err)
	}
	if err := os.WriteFile(filepath.Join(agentDir, "usb_net_manager.py"), []byte("# stub\n"), 0o644); err != nil {
		t.Fatalf("write usb_net_manager.py: %v", err)
	}
	writeCompatScript(t, scriptsRoot, "setup_network", "", `printf '{"resource_type":"wifi","applied_ssid":"test-ssid"}\n' > "$STP_LOG_DIR/network_snapshot.json"
printf '{"success":true,"skipped":false}\n'
`)
	writeCompatScript(t, scriptsRoot, "teardown_network", "", `if [ -f "$STP_LOG_DIR/network_snapshot.json" ]; then
  printf '{"success":true,"disarm_result":"confirmed","readback":"clear","readback_summary":"restored from snapshot"}\n'
else
  printf '{"success":false,"error_message":"missing_network_snapshot"}\n'
fi
`)

	jobLogsRoot := filepath.Join(root, "job_logs")
	if err := os.MkdirAll(jobLogsRoot, 0o755); err != nil {
		t.Fatalf("mkdir job_logs: %v", err)
	}
	// A stale (>24h) historical dir must be pruned; a fresh one must survive.
	staleDir := filepath.Join(jobLogsRoot, "job-90-epoch-1")
	freshDir := filepath.Join(jobLogsRoot, "job-91-epoch-1")
	for _, d := range []string{staleDir, freshDir} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			t.Fatalf("mkdir %s: %v", d, err)
		}
	}
	old := time.Now().Add(-25 * time.Hour)
	if err := os.Chtimes(staleDir, old, old); err != nil {
		t.Fatalf("chtimes stale: %v", err)
	}

	runner := &execrunner.Runner{BaseEnv: []string{
		"PATH=/usr/bin:/bin",
		"PYTHONPATH=/base/pythonpath",
		"STP_NATS_URL=nats://secret",
		"STP_NATS_PASSWORD=secret-password",
		"STP_AGENT_SECRET=agent-secret",
	}}
	exec := NewDefaultStepExecutor(nil, runner, scriptsRoot)
	exec.JobLogsRoot = jobLogsRoot
	exec.ADBBin = "/usr/local/bin/adb-custom"

	const jobID int64 = 7
	const epoch uint64 = 2
	setupRes, err := runCompatScript(t, exec, jobID, epoch, agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, "setup_network", "", map[string]any{
		"ssid":     "test-ssid",
		"password": "wifi-secret",
	})
	if err != nil || setupRes.ExitCode != 0 {
		t.Fatalf("setup_network failed: res=%+v err=%v", setupRes, err)
	}
	logDir := filepath.Join(jobLogsRoot, "job-7-epoch-2")
	info, statErr := os.Stat(logDir)
	if statErr != nil || !info.IsDir() {
		t.Fatalf("shared job log dir missing: %v", statErr)
	}
	if perm := info.Mode().Perm(); perm != 0o700 {
		t.Fatalf("shared job log dir perm = %o, want 0700", perm)
	}
	snapshotPath := filepath.Join(logDir, "network_snapshot.json")
	snapshot, readErr := os.ReadFile(snapshotPath)
	if readErr != nil || !strings.Contains(string(snapshot), "test-ssid") {
		t.Fatalf("network_snapshot.json missing content: %q err=%v", string(snapshot), readErr)
	}

	teardownRes, err := runCompatScript(t, exec, jobID, epoch, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, "teardown_network", "", nil)
	if err != nil || teardownRes.ExitCode != 0 {
		t.Fatalf("teardown_network failed: res=%+v err=%v", teardownRes, err)
	}
	if !teardownRes.ReadbackConfirmed || teardownRes.DisarmStatus != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		t.Fatalf("teardown_network confirmed readback not parsed: %+v", teardownRes)
	}

	// Different epoch must not share the previous snapshot (and success:false with
	// exit 0 must be surfaced as a non-zero ExitCode).
	otherEpochRes, err := runCompatScript(t, exec, jobID, epoch+1, agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM, "teardown_network", "", nil)
	if err != nil {
		t.Fatalf("teardown_network other epoch err: %v", err)
	}
	if otherEpochRes.ExitCode != 1 {
		t.Fatalf("other epoch teardown ExitCode = %d, want 1 (missing snapshot + success:false)", otherEpochRes.ExitCode)
	}
	otherDir := filepath.Join(jobLogsRoot, "job-7-epoch-3")
	if info, statErr := os.Stat(otherDir); statErr != nil || !info.IsDir() {
		t.Fatalf("other epoch dir missing: %v", statErr)
	}

	if _, statErr := os.Stat(staleDir); !os.IsNotExist(statErr) {
		t.Fatalf("stale job log dir was not pruned (err=%v)", statErr)
	}
	if _, statErr := os.Stat(freshDir); statErr != nil {
		t.Fatalf("fresh job log dir must be retained: %v", statErr)
	}

	// Environment contract for scripts: dual-path PYTHONPATH (workDir + probed
	// agent_dir + agent_dir/..) preserving BaseEnv PYTHONPATH, STP_ADB_PATH,
	// STP_LOG_DIR, STP_STEP_PARAMS, 0600 STP_PARAMS_FILE and credential isolation.
	writeCompatScript(t, scriptsRoot, "env_probe", "", `echo "PYTHONPATH=$PYTHONPATH"
echo "STP_ADB_PATH=$STP_ADB_PATH"
echo "STP_LOG_DIR=$STP_LOG_DIR"
echo "STP_CUSTOM_ARTIFACT_DIR=${STP_CUSTOM_ARTIFACT_DIR-<unset>}"
echo "STP_STEP_PARAMS=$STP_STEP_PARAMS"
echo "STP_NATS_URL=${STP_NATS_URL-<unset>}"
echo "STP_NATS_PASSWORD=${STP_NATS_PASSWORD-<unset>}"
echo "STP_AGENT_SECRET=${STP_AGENT_SECRET-<unset>}"
echo "STP_PARAMS_FILE_MODE=$(stat -c '%a' "$STP_PARAMS_FILE")"
`)
	probeRes, err := runCompatScript(t, exec, jobID, epoch, agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, "env_probe", "", map[string]any{
		"ssid": "test-ssid",
		"port": 42,
	})
	if err != nil || probeRes.ExitCode != 0 {
		t.Fatalf("env_probe failed: res=%+v err=%v", probeRes, err)
	}
	stdout := probeRes.Stdout
	workDir := filepath.Join(scriptsRoot, "env_probe")
	expectedPythonPath := strings.Join([]string{
		workDir,
		agentDir,
		filepath.Dir(agentDir),
		"/base/pythonpath",
	}, string(os.PathListSeparator))
	if got, _ := envLine(stdout, "PYTHONPATH"); got != expectedPythonPath {
		t.Fatalf("PYTHONPATH = %q, want %q", got, expectedPythonPath)
	}
	if got, _ := envLine(stdout, "STP_ADB_PATH"); got != "/usr/local/bin/adb-custom" {
		t.Fatalf("STP_ADB_PATH = %q, want /usr/local/bin/adb-custom", got)
	}
	if got, _ := envLine(stdout, "STP_LOG_DIR"); got != logDir {
		t.Fatalf("STP_LOG_DIR = %q, want %q", got, logDir)
	}
	// Non-4C stages must neither receive STP_CUSTOM_ARTIFACT_DIR nor create custom_artifacts/.
	if got, _ := envLine(stdout, "STP_CUSTOM_ARTIFACT_DIR"); got != "<unset>" {
		t.Fatalf("non-4C PRE_TEST STP_CUSTOM_ARTIFACT_DIR = %q, want <unset>", got)
	}
	if _, statErr := os.Stat(filepath.Join(logDir, "custom_artifacts")); !os.IsNotExist(statErr) {
		t.Fatalf("non-4C PRE_TEST must not create custom_artifacts dir: stat err=%v", statErr)
	}
	// The same script in Stage 4C must receive the 0700 single-source artifact dir.
	art4CRes, err4C := runCompatScript(t, exec, jobID, epoch, agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM, "env_probe", "", nil)
	if err4C != nil || art4CRes.ExitCode != 0 {
		t.Fatalf("4C env_probe failed: res=%+v err=%v", art4CRes, err4C)
	}
	wantArtDir, artErr := ResolveCustom4CDir(jobLogsRoot, jobID, epoch, "env_probe")
	if artErr != nil {
		t.Fatalf("ResolveCustom4CDir: %v", artErr)
	}
	if got, _ := envLine(art4CRes.Stdout, "STP_CUSTOM_ARTIFACT_DIR"); got != wantArtDir {
		t.Fatalf("4C STP_CUSTOM_ARTIFACT_DIR = %q, want %q", got, wantArtDir)
	}
	if artInfo, statErr := os.Stat(wantArtDir); statErr != nil || !artInfo.IsDir() || artInfo.Mode().Perm() != 0o700 {
		t.Fatalf("4C STP_CUSTOM_ARTIFACT_DIR must be 0700 dir: info=%v err=%v", artInfo, statErr)
	}
	stepParamsRaw, _ := envLine(stdout, "STP_STEP_PARAMS")
	var stepParams map[string]any
	if err := json.Unmarshal([]byte(stepParamsRaw), &stepParams); err != nil {
		t.Fatalf("STP_STEP_PARAMS is not valid JSON: %q err=%v", stepParamsRaw, err)
	}
	if stepParams["ssid"] != "test-ssid" || stepParams["port"] != float64(42) {
		t.Fatalf("STP_STEP_PARAMS payload = %v", stepParams)
	}
	for _, key := range []string{"STP_NATS_URL", "STP_NATS_PASSWORD", "STP_AGENT_SECRET"} {
		if got, _ := envLine(stdout, key); got != "<unset>" {
			t.Fatalf("%s leaked to script env: %q", key, got)
		}
	}
	if got, _ := envLine(stdout, "STP_PARAMS_FILE_MODE"); got != "600" {
		t.Fatalf("STP_PARAMS_FILE mode = %q, want 600", got)
	}

	// An explicit STP_ADB_PATH from BaseEnv wins over e.ADBBin.
	runnerWithADBPath := &execrunner.Runner{BaseEnv: []string{
		"PATH=/usr/bin:/bin",
		"STP_ADB_PATH=/existing/adb",
	}}
	execWithADBPath := NewDefaultStepExecutor(nil, runnerWithADBPath, scriptsRoot)
	execWithADBPath.JobLogsRoot = jobLogsRoot
	execWithADBPath.ADBBin = "/usr/local/bin/adb-custom"
	precedenceRes, err := runCompatScript(t, execWithADBPath, jobID, epoch, agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST, "env_probe", "", nil)
	if err != nil || precedenceRes.ExitCode != 0 {
		t.Fatalf("env_probe precedence failed: res=%+v err=%v", precedenceRes, err)
	}
	if got, _ := envLine(precedenceRes.Stdout, "STP_ADB_PATH"); got != "/existing/adb" {
		t.Fatalf("existing STP_ADB_PATH overwritten: %q", got)
	}
}

func TestScriptCompatBareJSONResultsAndADR0061Guards(t *testing.T) {
	scriptsRoot := t.TempDir()
	jobLogsRoot := t.TempDir()
	runner := &execrunner.Runner{BaseEnv: []string{"PATH=/usr/bin:/bin"}}
	exec := NewDefaultStepExecutor(nil, runner, scriptsRoot)
	exec.JobLogsRoot = jobLogsRoot

	cases := []struct {
		name   string
		script string
		stage  agentv2.WorkflowStage
		check  func(t *testing.T, res StepResult, err error)
	}{
		{
			name: "success_false_with_exit_zero_is_boosted_to_exit_one",
			script: `echo '{"success": false, "error_message": "prepare failed"}'
exit 0
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil {
					t.Fatalf("Run err = %v", err)
				}
				if res.ExitCode != 1 {
					t.Fatalf("ExitCode = %d, want 1", res.ExitCode)
				}
				if res.LaunchVerified || res.ReadbackConfirmed {
					t.Fatalf("success=false must clear verification flags: %+v", res)
				}
			},
		},
		{
			name: "contradictory_success_false_confirmed_cannot_forge_confirmed",
			script: `echo '{"success": false, "disarm_result": "confirmed", "readback": "clear"}'
exit 0
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil {
					t.Fatalf("Run err = %v", err)
				}
				if res.ExitCode != 1 {
					t.Fatalf("ExitCode = %d, want 1", res.ExitCode)
				}
				if res.ReadbackConfirmed || res.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("contradictory disarm_result=confirmed forged CONFIRMED: %+v", res)
				}
				if status, _ := ClassifyDisarmOutcome(res, err); status == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("ClassifyDisarmOutcome forged CONFIRMED: %v", status)
				}
			},
		},
		{
			name: "stage3_skipped_true_does_not_set_launch_verified",
			script: `echo '{"success": true, "skipped": true, "active_pid": 4321, "segment_id": "seg-skip"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if res.LaunchVerified {
					t.Fatalf("skipped=true must not set LaunchVerified: %+v", res)
				}
			},
		},
		{
			name: "stage3_success_extracts_active_pid_and_segment_id",
			script: `echo '{"success": true, "active_pid": 4321, "pid": 99, "segment_id": "seg-7"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if !res.LaunchVerified || res.ActivePID != 4321 || res.SegmentID != "seg-7" {
					t.Fatalf("stage3 parse = %+v", res)
				}
			},
		},
		{
			name: "stage3_pid_alias_and_trailing_blank_lines",
			script: `echo '{"success": true, "pid": 987, "segment_id": "seg-pid"}'
echo ""
echo ""
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if !res.LaunchVerified || res.ActivePID != 987 || res.SegmentID != "seg-pid" {
					t.Fatalf("stage3 pid alias parse = %+v", res)
				}
			},
		},
		{
			name: "stage5a_bare_success_true_does_not_forge_confirmed",
			script: `echo '{"success": true}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if res.ReadbackConfirmed || res.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("bare success:true forged CONFIRMED: %+v", res)
				}
				if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED {
					t.Fatalf("ClassifyDisarmOutcome = %v, want EXECUTED_UNVERIFIED", status)
				}
			},
		},
		{
			name: "stage5a_explicit_confirmed_sets_readback_confirmed",
			script: `echo '{"success": true, "disarm_result": "confirmed", "readback": "clear", "readback_summary": "wifi restored and clear"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if !res.ReadbackConfirmed || res.DisarmStatus != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("explicit confirmed not parsed: %+v", res)
				}
				if !strings.Contains(res.ProbeEvidence, "wifi restored and clear") {
					t.Fatalf("readback_summary not captured as evidence: %q", res.ProbeEvidence)
				}
				if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("ClassifyDisarmOutcome = %v, want CONFIRMED", status)
				}
			},
		},
		{
			name: "stage5a_disarm_status_alias_executed_unverified",
			script: `echo '{"success": true, "disarm_status": "executed_unverified", "readback": "clear"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if res.ReadbackConfirmed || res.DisarmStatus != agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED {
					t.Fatalf("disarm_status alias parse = %+v", res)
				}
				if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_EXECUTED_UNVERIFIED {
					t.Fatalf("ClassifyDisarmOutcome = %v, want EXECUTED_UNVERIFIED", status)
				}
			},
		},
		{
			name: "stage5a_readback_failed_sets_readback_failed",
			script: `echo '{"success": true, "disarm_result": "executed_unverified", "readback": "readback_failed", "readback_summary": "readback io error"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if !res.ReadbackFailed || res.ReadbackConfirmed {
					t.Fatalf("readback_failed flag = %+v", res)
				}
				if status, _ := ClassifyDisarmOutcome(res, err); status != agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
					t.Fatalf("ClassifyDisarmOutcome = %v, want READBACK_FAILED", status)
				}
			},
		},
		{
			name: "last_line_non_json_does_not_scan_previous_json_lines",
			script: `echo '{"success": true, "disarm_result": "confirmed", "readback": "clear"}'
echo 'done'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if res.ReadbackConfirmed || res.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					t.Fatalf("earlier JSON line must not be scanned: %+v", res)
				}
			},
		},
		{
			name: "prefixed_structured_result_keeps_priority_over_bare_json",
			script: `echo '__STP_RESULT__:{"verified":true,"active_pid":55,"segment_id":"seg-prefix","readback_confirmed":false}'
echo '{"success": true, "active_pid": 999, "disarm_result": "confirmed"}'
`,
			stage: agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
			check: func(t *testing.T, res StepResult, err error) {
				if err != nil || res.ExitCode != 0 {
					t.Fatalf("Run = (%+v, %v)", res, err)
				}
				if !res.LaunchVerified || res.ActivePID != 55 || res.SegmentID != "seg-prefix" || res.ReadbackConfirmed {
					t.Fatalf("prefixed footer priority broken: %+v", res)
				}
			},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			writeCompatScript(t, scriptsRoot, tc.name, "", tc.script)
			res, err := runCompatScript(t, exec, 1, 1, tc.stage, tc.name, "", nil)
			tc.check(t, res, err)
		})
	}
}

func TestScriptCompatCustomArtifactDirFallbackAndSingleSource(t *testing.T) {
	scriptsRoot := t.TempDir()
	writeCompatScript(t, scriptsRoot, "art_probe", "", "printf '%s\n' \"$STP_CUSTOM_ARTIFACT_DIR\"")
	stepID := "4C/Step v1"
	runArtProbeWith := func(ex *DefaultStepExecutor, jobID int64, epoch uint64) (StepResult, error) {
		return ex.Execute(context.Background(), StepContext{
			JobInfo: JobInfo{JobID: jobID, PlanRunID: 1, RootPlanRunID: 1, HostID: "h-compat", DeviceSerial: "S-COMPAT", ExecutionEpoch: epoch, LeaseFencingToken: 7},
			Stage:   agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
			Step:    &agentv2.StageStepSpec{StepId: stepID, ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "art_probe"},
		})
	}

	// 1. Explicit JobLogsRoot: executor and Manager helper resolve identically.
	jobLogsRoot := filepath.Join(t.TempDir(), "job_logs")
	runner := &execrunner.Runner{BaseEnv: []string{"PATH=/usr/bin:/bin", "STP_CUSTOM_ARTIFACT_DIR=/stale/ambient"}}
	exec := NewDefaultStepExecutor(nil, runner, scriptsRoot)
	exec.JobLogsRoot = jobLogsRoot
	res, err := runArtProbeWith(exec, 42, 7)
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("art_probe failed: res=%+v err=%v", res, err)
	}
	got := strings.TrimSpace(res.Stdout)
	want, err := ResolveCustom4CDir(jobLogsRoot, 42, 7, stepID)
	if err != nil {
		t.Fatal(err)
	}
	if got != want {
		t.Fatalf("executor STP_CUSTOM_ARTIFACT_DIR = %q, want %q", got, want)
	}
	wantSuffix := filepath.Join("job_logs", "job-42-epoch-7", "custom_artifacts", SafeCustom4CStepKey(stepID))
	if !strings.HasSuffix(want, wantSuffix) {
		t.Fatalf("custom dir %q does not end with %q", want, wantSuffix)
	}
	if st, err := os.Stat(want); err != nil || st.Mode().Perm() != 0o700 {
		t.Fatalf("custom dir mode = %v err=%v, want 0700", st, err)
	}

	// 2. Empty JobLogsRoot and uncreatable JobLogsRoot both fall back to TempDir/stp-agent-job-logs.
	for _, rootOverride := range []string{"", filepath.Join(t.TempDir(), "regular_file")} {
		if rootOverride != "" {
			if err := os.WriteFile(rootOverride, []byte("not a dir"), 0o600); err != nil {
				t.Fatal(err)
			}
			rootOverride = filepath.Join(rootOverride, "child") // ENOTDIR on MkdirAll
		}
		fakeTmp := t.TempDir()
		t.Setenv("TMPDIR", fakeTmp)

		execFallback := NewDefaultStepExecutor(nil, &execrunner.Runner{BaseEnv: []string{"PATH=/usr/bin:/bin"}}, scriptsRoot)
		execFallback.JobLogsRoot = rootOverride
		resF, errF := runArtProbeWith(execFallback, 99, 3)
		if errF != nil || resF.ExitCode != 0 {
			t.Fatalf("fallback art_probe failed: %+v err=%v", resF, errF)
		}
		wantFallback, dirErr := ResolveCustom4CDir(rootOverride, 99, 3, stepID)
		if dirErr != nil {
			t.Fatalf("ResolveCustom4CDir fallback: %v", dirErr)
		}
		expectedPrefix := filepath.Join(fakeTmp, "stp-agent-job-logs") + string(filepath.Separator)
		if !strings.HasPrefix(wantFallback, expectedPrefix) {
			t.Fatalf("fallback dir %q must live under %q", wantFallback, expectedPrefix)
		}
		if strings.TrimSpace(resF.Stdout) != wantFallback {
			t.Fatalf("executor fallback dir = %q, Manager helper = %q (must be identical)", strings.TrimSpace(resF.Stdout), wantFallback)
		}
	}
}

func TestScriptCompatCustomArtifactDir4COnlyAcrossStages(t *testing.T) {
	scriptsRoot := t.TempDir()
	writeCompatScript(t, scriptsRoot, "art_stage_probe", "", "printf \"%s\\n\" \"${STP_CUSTOM_ARTIFACT_DIR-<unset>}\"")
	jobLogsRoot := t.TempDir()
	runner := &execrunner.Runner{BaseEnv: []string{"PATH=/usr/bin:/bin", "STP_CUSTOM_ARTIFACT_DIR=/stale/ambient"}}
	exec := NewDefaultStepExecutor(nil, runner, scriptsRoot)
	exec.JobLogsRoot = jobLogsRoot

	const jobID int64 = 321
	const epoch uint64 = 5
	non4CStages := []agentv2.WorkflowStage{
		agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST,
		agentv2.WorkflowStage_WORKFLOW_STAGE_FLASH,
		agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH,
		agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4A_MONITOR,
		agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4B_LOG_FUNNEL,
		agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM,
		agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5B_COLLECT,
		agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5C_CLEANUP,
	}
	jobLogDir := filepath.Join(jobLogsRoot, "job-321-epoch-5")
	for _, stg := range non4CStages {
		res, err := exec.Execute(context.Background(), StepContext{
			JobInfo: JobInfo{JobID: jobID, PlanRunID: 1, RootPlanRunID: 1, HostID: "h-compat", DeviceSerial: "S-4CONLY", ExecutionEpoch: epoch, LeaseFencingToken: 7},
			Stage:   stg,
			Step: &agentv2.StageStepSpec{
				StepId:     "non4c-" + stg.String(),
				ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT,
				ActionName: "art_stage_probe",
			},
		})
		if err != nil || res.ExitCode != 0 {
			t.Fatalf("stage %v script failed: %+v err=%v", stg, res, err)
		}
		if got := strings.TrimSpace(res.Stdout); got != "<unset>" {
			t.Fatalf("stage %v STP_CUSTOM_ARTIFACT_DIR = %q, want <unset> (even ambient BaseEnv value must not leak)", stg, got)
		}
		if _, statErr := os.Stat(filepath.Join(jobLogDir, "custom_artifacts")); !os.IsNotExist(statErr) {
			t.Fatalf("stage %v created custom_artifacts directory: err=%v", stg, statErr)
		}
	}

	res4C, err4C := exec.Execute(context.Background(), StepContext{
		JobInfo: JobInfo{JobID: jobID, PlanRunID: 1, RootPlanRunID: 1, HostID: "h-compat", DeviceSerial: "S-4CONLY", ExecutionEpoch: epoch, LeaseFencingToken: 7},
		Stage:   agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM,
		Step:    &agentv2.StageStepSpec{StepId: "only-4c-step", ActionKind: agentv2.ActionKind_ACTION_KIND_SCRIPT, ActionName: "art_stage_probe"},
	})
	if err4C != nil || res4C.ExitCode != 0 {
		t.Fatalf("4C probe failed: %+v err=%v", res4C, err4C)
	}
	wantDir, dirErr := ResolveCustom4CDir(jobLogsRoot, jobID, epoch, "only-4c-step")
	if dirErr != nil {
		t.Fatal(dirErr)
	}
	if got := strings.TrimSpace(res4C.Stdout); got != wantDir {
		t.Fatalf("4C stdout dir = %q, want %q", got, wantDir)
	}
	subDirs, err := os.ReadDir(filepath.Join(jobLogDir, "custom_artifacts"))
	if err != nil {
		t.Fatal(err)
	}
	if len(subDirs) != 1 || subDirs[0].Name() != SafeCustom4CStepKey("only-4c-step") {
		t.Fatalf("only the single 4C step dir may exist, got %v", subDirs)
	}
	if info, err := os.Stat(wantDir); err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("4C dir mode want 0700: info=%v err=%v", info, err)
	}
}
