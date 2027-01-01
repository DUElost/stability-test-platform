package engine

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/execrunner"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

const (
	// StructuredResultPrefix marks an optional final JSON metadata line emitted by
	// external scripts on stdout to report LaunchReceipt / Disarm readback evidence.
	StructuredResultPrefix = "__STP_RESULT__:"
)

var (
	safeActionNameRe  = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
	safePackageNameRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
	safeProcessNameRe = regexp.MustCompile(`^[A-Za-z0-9._:@/+ -]{1,128}$`)
)

// ADBShellClient is the narrow native ADB TCP 5037 subset required by builtin
// drivers (satisfied by *adb.Client).
type ADBShellClient interface {
	ShellV2(ctx context.Context, serial, command string, opts adb.ShellOptions) (adb.ShellResult, error)
}

// StepContext carries full execution context for one StageStepSpec invocation.
type StepContext struct {
	JobInfo
	Stage  agentv2.WorkflowStage
	Step   *agentv2.StageStepSpec
	Params map[string]any
}

// StepResult captures structured execution, LaunchReceipt, and Disarm readback outcomes.
type StepResult struct {
	ExitCode       int
	Stdout         string
	Stderr         string
	TimedOut       bool
	KilledByCancel bool
	Message        string
	MetricsJSON    string

	// Stage 3 TEST_LAUNCH fields
	ActivePID            int32
	ProcessProbeEvidence string
	SegmentID            string
	LaunchVerified       bool

	// Stage 5A DISARM readback fields
	ReadbackConfirmed bool
	ReadbackFailed    bool
	DisarmStatus      agentv2.DisarmResultStatus
	ProbeEvidence     string
}

// StepExecutor runs a single builtin:* or script:* step.
type StepExecutor interface {
	Execute(ctx context.Context, sctx StepContext) (StepResult, error)
}

// BuiltinHandler implements one native Go builtin:* driver.
type BuiltinHandler func(ctx context.Context, sctx StepContext) (StepResult, error)

// DefaultStepExecutor dispatches ACTION_KIND_BUILTIN to native Go ADB drivers
// (zero subprocess fork) and ACTION_KIND_SCRIPT to execrunner.Runner.
type DefaultStepExecutor struct {
	ADB            ADBShellClient
	ADBAddr        string
	ADBBin         string
	JobLogsRoot    string
	Runner         *execrunner.Runner
	ScriptsRoot    string
	PythonBin      string
	CustomBuiltins map[string]BuiltinHandler
}

// NewDefaultStepExecutor constructs a DefaultStepExecutor with sane defaults
// and a credential-sanitized subprocess environment.
func NewDefaultStepExecutor(adbClient ADBShellClient, runner *execrunner.Runner, scriptsRoot string) *DefaultStepExecutor {
	if runner == nil {
		runner = &execrunner.Runner{
			BaseEnv: SanitizedSubprocessEnv(os.Environ()),
		}
	}
	return &DefaultStepExecutor{
		ADB:            adbClient,
		Runner:         runner,
		ScriptsRoot:    strings.TrimSpace(scriptsRoot),
		PythonBin:      "python3",
		CustomBuiltins: make(map[string]BuiltinHandler),
	}
}

// IsSensitiveEnvKey reports whether an environment variable name holds daemon
// authentication credentials or secret material that must never be exposed to
// external script:* or Stage 4C custom script subprocesses (ADR-0075 D2/D5).
func IsSensitiveEnvKey(key string) bool {
	upper := strings.ToUpper(strings.TrimSpace(key))
	if upper == "" {
		return false
	}
	if strings.HasPrefix(upper, "STP_NATS_") || strings.HasPrefix(upper, "NATS_") {
		return true
	}
	switch upper {
	case "STP_AGENT_SECRET",
		"AGENT_SECRET",
		"DATABASE_URL",
		"MINIO_ACCESS_KEY",
		"MINIO_SECRET_KEY",
		"AWS_ACCESS_KEY_ID",
		"AWS_SECRET_ACCESS_KEY",
		"AWS_SESSION_TOKEN",
		"STP_OBJECT_STORE_ACCESS_KEY",
		"STP_OBJECT_STORE_SECRET_KEY",
		"STP_S3_ACCESS_KEY",
		"STP_S3_SECRET_KEY":
		return true
	}
	if strings.HasPrefix(upper, "STP_") {
		for _, tok := range []string{"_SECRET", "_PASSWORD", "_TOKEN", "_CREDS", "_PRIVATE_KEY", "_NKEY_SEED", "_TLS_KEY"} {
			if strings.Contains(upper, tok) {
				return true
			}
		}
	}
	return false
}

// SanitizedSubprocessEnv returns a copy of baseEnv with all daemon NATS and
// secret credential variables stripped.
func SanitizedSubprocessEnv(baseEnv []string) []string {
	out := make([]string, 0, len(baseEnv))
	for _, entry := range baseEnv {
		k, _, ok := strings.Cut(entry, "=")
		if !ok || IsSensitiveEnvKey(k) {
			continue
		}
		out = append(out, entry)
	}
	return out
}

func buildSanitizedChildEnvMap(baseEnv []string, overrides map[string]string) map[string]string {
	sanitized := SanitizedSubprocessEnv(baseEnv)
	merged := make(map[string]string, len(sanitized)+len(overrides))
	for _, entry := range sanitized {
		if k, v, ok := strings.Cut(entry, "="); ok {
			merged[k] = v
		}
	}
	for k, v := range overrides {
		merged[k] = v
	}
	return merged
}

// RegisterBuiltin registers or overrides a native builtin:<name> handler.
func (e *DefaultStepExecutor) RegisterBuiltin(name string, h BuiltinHandler) {
	if e.CustomBuiltins == nil {
		e.CustomBuiltins = make(map[string]BuiltinHandler)
	}
	e.CustomBuiltins[strings.ToLower(NormalizeActionName(name))] = h
}

// Execute runs either a native Go builtin driver or an external managed script.
func (e *DefaultStepExecutor) Execute(ctx context.Context, sctx StepContext) (StepResult, error) {
	if sctx.Step == nil {
		return StepResult{ExitCode: -1}, errors.New("engine: nil StageStepSpec")
	}
	runCtx := ctx
	var cancel context.CancelFunc
	if sctx.Step.GetTimeoutSeconds() > 0 {
		runCtx, cancel = context.WithTimeout(ctx, time.Duration(sctx.Step.GetTimeoutSeconds())*time.Second)
		defer cancel()
	}

	switch sctx.Step.GetActionKind() {
	case agentv2.ActionKind_ACTION_KIND_BUILTIN:
		return e.executeBuiltin(runCtx, sctx)
	case agentv2.ActionKind_ACTION_KIND_SCRIPT, agentv2.ActionKind_ACTION_KIND_UNSPECIFIED:
		return e.executeScript(runCtx, sctx)
	default:
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: unsupported action_kind %v", sctx.Step.GetActionKind())
	}
}

func (e *DefaultStepExecutor) executeBuiltin(ctx context.Context, sctx StepContext) (StepResult, error) {
	name := strings.ToLower(NormalizeActionName(sctx.Step.GetActionName()))
	if e.CustomBuiltins != nil {
		if h, ok := e.CustomBuiltins[name]; ok {
			return h(ctx, sctx)
		}
	}

	switch name {
	case "sync_device_time":
		return e.builtinSyncDeviceTime(ctx, sctx)
	case "check_data_free":
		return e.builtinCheckDataFree(ctx, sctx)
	case "check_boot_completed":
		return e.builtinCheckBootCompleted(ctx, sctx)
	case "probe_process":
		return e.builtinProbeProcess(ctx, sctx)
	case "stop_process":
		return e.builtinStopProcess(ctx, sctx)
	case "noop":
		return StepResult{ExitCode: 0, Message: "noop"}, nil
	default:
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: unknown builtin driver %q", name)
	}
}

func (e *DefaultStepExecutor) requireADB() (ADBShellClient, error) {
	if e.ADB == nil {
		return nil, errors.New("engine: ADB client is not configured for builtin driver")
	}
	return e.ADB, nil
}

// builtinSyncDeviceTime synchronizes device UTC epoch via ADB shell,v2 (zero fork).
func (e *DefaultStepExecutor) builtinSyncDeviceTime(ctx context.Context, sctx StepContext) (StepResult, error) {
	adbClient, err := e.requireADB()
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}
	now := time.Now().UTC()
	// Android toybox `date -u MMDDhhmmYYYY.ss` works across Android 10-16 when privileged;
	// fall back cleanly to `date -u +%s` readback check if non-root.
	dateArg := now.Format("010215042006.05")
	cmd := fmt.Sprintf("date -u %s >/dev/null 2>&1 || date -u -s '@%d' >/dev/null 2>&1; date -u +%%s", dateArg, now.Unix())
	sh, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, cmd, adb.ShellOptions{})
	if err != nil {
		return StepResult{
			ExitCode:       -1,
			TimedOut:       errors.Is(err, context.DeadlineExceeded),
			KilledByCancel: errors.Is(err, context.Canceled),
		}, err
	}
	out := strings.TrimSpace(string(sh.Stdout))
	devEpoch, parseErr := strconv.ParseInt(out, 10, 64)
	if parseErr != nil {
		return StepResult{
			ExitCode: 1,
			Stdout:   out,
			Stderr:   strings.TrimSpace(string(sh.Stderr)),
			Message:  fmt.Sprintf("unable to parse device UTC epoch %q", out),
		}, nil
	}
	drift := devEpoch - now.Unix()
	absDrift := drift
	if absDrift < 0 {
		absDrift = -absDrift
	}
	maxDrift := int64(intParam(sctx.Params, "max_drift_seconds", 300))
	metrics, _ := json.Marshal(map[string]any{
		"host_epoch":        now.Unix(),
		"device_epoch":      devEpoch,
		"drift_sec":         drift,
		"max_drift_seconds": maxDrift,
	})
	if sh.ExitCode == 0 && maxDrift > 0 && absDrift > maxDrift {
		return StepResult{
			ExitCode:    1,
			Stdout:      out,
			Stderr:      strings.TrimSpace(string(sh.Stderr)),
			Message:     fmt.Sprintf("device clock drift %ds exceeds max_drift_seconds=%d", drift, maxDrift),
			MetricsJSON: string(metrics),
		}, nil
	}
	return StepResult{
		ExitCode:    sh.ExitCode,
		Stdout:      out,
		Stderr:      strings.TrimSpace(string(sh.Stderr)),
		Message:     fmt.Sprintf("time_synced drift=%ds", drift),
		MetricsJSON: string(metrics),
	}, nil
}

// builtinCheckDataFree parses `df -k /data` in pure Go (zero device-side awk)
// and enforces an optional params["min_free_mb"] threshold.
func (e *DefaultStepExecutor) builtinCheckDataFree(ctx context.Context, sctx StepContext) (StepResult, error) {
	adbClient, err := e.requireADB()
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}
	sh, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, "df -k /data", adb.ShellOptions{})
	if err != nil {
		return StepResult{
			ExitCode:       -1,
			TimedOut:       errors.Is(err, context.DeadlineExceeded),
			KilledByCancel: errors.Is(err, context.Canceled),
		}, err
	}
	out := string(sh.Stdout)
	freeMB, ok := parseDFDataFreeMB(out)
	if !ok {
		return StepResult{
			ExitCode: 1,
			Stdout:   strings.TrimSpace(out),
			Stderr:   strings.TrimSpace(string(sh.Stderr)),
			Message:  "unable to parse df -k /data output",
		}, nil
	}
	minRaw := intParam(sctx.Params, "min_free_mb", 0)
	var minMB uint64
	if minRaw > 0 {
		minMB = uint64(minRaw)
	}
	metrics, _ := json.Marshal(map[string]any{
		"data_free_mb": freeMB,
		"min_free_mb":  minMB,
	})
	if minMB > 0 && freeMB < minMB {
		return StepResult{
			ExitCode:    1,
			Stdout:      strings.TrimSpace(out),
			Message:     fmt.Sprintf("/data free %d MiB < required %d MiB", freeMB, minMB),
			MetricsJSON: string(metrics),
		}, nil
	}
	return StepResult{
		ExitCode:    0,
		Stdout:      strings.TrimSpace(out),
		Message:     fmt.Sprintf("/data free %d MiB", freeMB),
		MetricsJSON: string(metrics),
	}, nil
}

// builtinCheckBootCompleted verifies `sys.boot_completed=1` (ADR-0073 D4.1 / #4222).
func (e *DefaultStepExecutor) builtinCheckBootCompleted(ctx context.Context, sctx StepContext) (StepResult, error) {
	adbClient, err := e.requireADB()
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}
	sh, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, "getprop sys.boot_completed", adb.ShellOptions{})
	if err != nil {
		return StepResult{
			ExitCode:       -1,
			TimedOut:       errors.Is(err, context.DeadlineExceeded),
			KilledByCancel: errors.Is(err, context.Canceled),
		}, err
	}
	val := strings.TrimSpace(string(sh.Stdout))
	if sh.ExitCode != 0 || val != "1" {
		return StepResult{
			ExitCode: 1,
			Stdout:   val,
			Stderr:   strings.TrimSpace(string(sh.Stderr)),
			Message:  fmt.Sprintf("device not boot_completed (value=%q)", val),
		}, nil
	}
	return StepResult{
		ExitCode: 0,
		Stdout:   val,
		Message:  "boot_completed=1",
	}, nil
}

// builtinProbeProcess inspects running device processes in Go without shell
// interpolation of untrusted patterns.
func (e *DefaultStepExecutor) builtinProbeProcess(ctx context.Context, sctx StepContext) (StepResult, error) {
	adbClient, err := e.requireADB()
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}
	pattern := strings.TrimSpace(stringParam(sctx.Params, "process_name", stringParam(sctx.Params, "pattern", "")))
	if pattern == "" {
		return StepResult{ExitCode: -1}, errors.New("engine: probe_process requires process_name or pattern param")
	}
	if !safeProcessNameRe.MatchString(pattern) {
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: invalid probe_process pattern %q", pattern)
	}

	pids, lines, err := findDeviceProcesses(ctx, adbClient, sctx.DeviceSerial, pattern)
	if err != nil {
		return StepResult{
			ExitCode:       -1,
			TimedOut:       errors.Is(err, context.DeadlineExceeded),
			KilledByCancel: errors.Is(err, context.Canceled),
		}, err
	}
	if len(pids) == 0 {
		return StepResult{
			ExitCode:             1,
			Message:              fmt.Sprintf("process %q not running", pattern),
			ProcessProbeEvidence: "not_found:" + pattern,
			LaunchVerified:       false,
		}, nil
	}
	return StepResult{
		ExitCode:             0,
		ActivePID:            pids[0],
		ProcessProbeEvidence: fmt.Sprintf("matched_pids=%v line=%s", pids, truncateText(lines[0], 160)),
		LaunchVerified:       true,
		Message:              fmt.Sprintf("process %q active (pid=%d)", pattern, pids[0]),
	}, nil
}

// builtinStopProcess terminates matching device processes (and optional Android
// package via `am force-stop`) and performs mandatory device-side readback
// verification before returning ReadbackConfirmed=true.
func (e *DefaultStepExecutor) builtinStopProcess(ctx context.Context, sctx StepContext) (StepResult, error) {
	adbClient, err := e.requireADB()
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}
	pattern := strings.TrimSpace(stringParam(sctx.Params, "process_name", stringParam(sctx.Params, "pattern", "")))
	pkg := strings.TrimSpace(stringParam(sctx.Params, "package", ""))
	if pattern == "" && pkg == "" {
		return StepResult{ExitCode: -1}, errors.New("engine: stop_process requires process_name, pattern, or package param")
	}
	if pattern != "" && !safeProcessNameRe.MatchString(pattern) {
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: invalid stop_process pattern %q", pattern)
	}
	if pkg != "" && !safePackageNameRe.MatchString(pkg) {
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: invalid stop_process package %q", pkg)
	}

	if pkg != "" {
		if _, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, "am force-stop "+pkg, adb.ShellOptions{}); err != nil {
			return StepResult{
				ExitCode:       -1,
				TimedOut:       errors.Is(err, context.DeadlineExceeded),
				KilledByCancel: errors.Is(err, context.Canceled),
				ProbeEvidence:  "am_force_stop_error:" + err.Error(),
			}, err
		}
	}

	target := pattern
	if target == "" {
		target = pkg
	}
	pids, _, err := findDeviceProcesses(ctx, adbClient, sctx.DeviceSerial, target)
	if err != nil {
		return StepResult{
			ExitCode:       -1,
			TimedOut:       errors.Is(err, context.DeadlineExceeded),
			KilledByCancel: errors.Is(err, context.Canceled),
			ProbeEvidence:  "ps_error:" + err.Error(),
		}, err
	}
	if len(pids) > 0 {
		pidArgs := make([]string, len(pids))
		for i, pid := range pids {
			pidArgs[i] = strconv.FormatInt(int64(pid), 10)
		}
		termCmd := "kill -TERM " + strings.Join(pidArgs, " ") + " 2>/dev/null; true"
		if _, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, termCmd, adb.ShellOptions{}); err != nil {
			return StepResult{
				ExitCode:       -1,
				TimedOut:       errors.Is(err, context.DeadlineExceeded),
				KilledByCancel: errors.Is(err, context.Canceled),
				ProbeEvidence:  "kill_term_error:" + err.Error(),
			}, err
		}
		// Bounded ctx-aware grace wait before escalating to SIGKILL.
		graceTimer := time.NewTimer(250 * time.Millisecond)
		select {
		case <-ctx.Done():
			graceTimer.Stop()
			return StepResult{
				ExitCode:       -1,
				TimedOut:       errors.Is(ctx.Err(), context.DeadlineExceeded),
				KilledByCancel: errors.Is(ctx.Err(), context.Canceled),
				ProbeEvidence:  "kill_grace_cancelled:" + ctx.Err().Error(),
			}, ctx.Err()
		case <-graceTimer.C:
		}
		stillAlive, _, checkErr := findDeviceProcesses(ctx, adbClient, sctx.DeviceSerial, target)
		if checkErr == nil && len(stillAlive) > 0 {
			killArgs := make([]string, len(stillAlive))
			for i, pid := range stillAlive {
				killArgs[i] = strconv.FormatInt(int64(pid), 10)
			}
			killCmd := "kill -KILL " + strings.Join(killArgs, " ") + " 2>/dev/null; true"
			if _, err := adbClient.ShellV2(ctx, sctx.DeviceSerial, killCmd, adb.ShellOptions{}); err != nil {
				return StepResult{
					ExitCode:       -1,
					TimedOut:       errors.Is(err, context.DeadlineExceeded),
					KilledByCancel: errors.Is(err, context.Canceled),
					ProbeEvidence:  "kill_sigkill_error:" + err.Error(),
				}, err
			}
		}
	}

	// Mandatory device-side readback verification (ADR-0061 / ADR-0073 D5.1).
	residual, _, rbErr := findDeviceProcesses(ctx, adbClient, sctx.DeviceSerial, target)
	if rbErr != nil {
		return StepResult{
			ExitCode:       1,
			TimedOut:       errors.Is(rbErr, context.DeadlineExceeded),
			KilledByCancel: errors.Is(rbErr, context.Canceled),
			ReadbackFailed: true,
			ProbeEvidence:  "readback_error:" + rbErr.Error(),
		}, rbErr
	}
	if len(residual) > 0 {
		return StepResult{
			ExitCode:       1,
			ReadbackFailed: true,
			ProbeEvidence:  fmt.Sprintf("readback_residual_pids=%v", residual),
			Message:        fmt.Sprintf("process %q still alive after kill: %v", target, residual),
		}, nil
	}
	return StepResult{
		ExitCode:          0,
		ReadbackConfirmed: true,
		ProbeEvidence:     fmt.Sprintf("readback_clear:%s", target),
		Message:           fmt.Sprintf("stopped and verified %q clear", target),
	}, nil
}

func (e *DefaultStepExecutor) executeScript(ctx context.Context, sctx StepContext) (StepResult, error) {
	if e.Runner == nil {
		return StepResult{ExitCode: -1}, errors.New("engine: execrunner is not configured")
	}
	name := NormalizeActionName(sctx.Step.GetActionName())
	if !safeActionNameRe.MatchString(name) || name == "." || name == ".." {
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: invalid script action_name %q", name)
	}
	version := strings.TrimSpace(sctx.Step.GetActionVersion())
	if version != "" && (!safeActionNameRe.MatchString(version) || version == "." || version == "..") {
		return StepResult{ExitCode: -1}, fmt.Errorf("engine: invalid script action_version %q", version)
	}

	cmdPath, args, workDir, err := e.resolveScriptInvocation(name, version)
	if err != nil {
		return StepResult{ExitCode: -1}, err
	}

	env := map[string]string{
		"STP_JOB_ID":              strconv.FormatInt(sctx.JobID, 10),
		"STP_PLAN_RUN_ID":         strconv.FormatInt(sctx.PlanRunID, 10),
		"STP_ROOT_PLAN_RUN_ID":    strconv.FormatInt(sctx.RootPlanRunID, 10),
		"STP_HOST_ID":             sctx.HostID,
		"STP_DEVICE_SERIAL":       sctx.DeviceSerial,
		"STP_EXECUTION_EPOCH":     strconv.FormatUint(sctx.ExecutionEpoch, 10),
		"STP_LEASE_FENCING_TOKEN": strconv.FormatUint(sctx.LeaseFencingToken, 10),
		"STP_STAGE":               sctx.Stage.String(),
		"STP_STEP_ID":             sctx.Step.GetStepId(),
		"STP_ACTION_NAME":         name,
		"STP_ACTION_VERSION":      version,
		"STP_SPECIALTY_KEY":       sctx.SpecialtyKey,
	}
	if e.ADBAddr != "" {
		env["STP_ADB_ADDR"] = e.ADBAddr
	}
	if logDir := e.ensureJobLogDir(sctx.JobID, sctx.ExecutionEpoch); logDir != "" {
		env["STP_LOG_DIR"] = logDir
	}
	// Only Stage 4C custom scripts receive STP_CUSTOM_ARTIFACT_DIR (other stages
	// neither get the env nor create an empty custom_artifacts directory).
	if sctx.Stage == agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
		if artDir, artErr := ResolveCustom4CDir(e.JobLogsRoot, sctx.JobID, sctx.ExecutionEpoch, sctx.Step.GetStepId()); artErr == nil && artDir != "" {
			env["STP_CUSTOM_ARTIFACT_DIR"] = artDir
		}
	}

	// Enforce credential isolation: strip daemon NATS/control-plane/object-store
	// secrets from BaseEnv so external script:* and 4C custom scripts cannot read them.
	childEnv := buildSanitizedChildEnvMap(e.Runner.BaseEnv, env)
	if sctx.Stage != agentv2.WorkflowStage_WORKFLOW_STAGE_LOOP_4C_CUSTOM {
		delete(childEnv, "STP_CUSTOM_ARTIFACT_DIR")
	}
	if pythonPath := e.scriptPythonPath(workDir, childEnv["PYTHONPATH"]); pythonPath != "" {
		childEnv["PYTHONPATH"] = pythonPath
	}
	if e.ADBBin != "" && strings.TrimSpace(childEnv["STP_ADB_PATH"]) == "" {
		childEnv["STP_ADB_PATH"] = e.ADBBin
	}

	params := sctx.Params
	if params == nil {
		params = map[string]any{}
	}

	runRes, runErr := e.Runner.Run(ctx, execrunner.Spec{
		Command:  cmdPath,
		Args:     args,
		WorkDir:  workDir,
		Env:      childEnv,
		Params:   params,
		CleanEnv: true,
	})
	outStr := string(runRes.Stdout)
	errStr := string(runRes.Stderr)

	sr := StepResult{
		ExitCode:       runRes.ExitCode,
		Stdout:         outStr,
		Stderr:         errStr,
		TimedOut:       runRes.TimedOut,
		KilledByCancel: runRes.KilledByCancel,
	}
	applyStructuredResultFooter(&sr, outStr, sctx.Stage)
	return sr, runErr
}

func (e *DefaultStepExecutor) resolveScriptInvocation(name, version string) (string, []string, string, error) {
	if e.ScriptsRoot == "" {
		return "", nil, "", fmt.Errorf("engine: ScriptsRoot not configured for script %q", name)
	}
	rootAbs, err := filepath.Abs(e.ScriptsRoot)
	if err != nil {
		return "", nil, "", fmt.Errorf("engine: resolve ScriptsRoot: %w", err)
	}
	rootReal := rootAbs
	if resolved, evalErr := filepath.EvalSymlinks(rootAbs); evalErr == nil {
		rootReal = resolved
	}

	candidates := make([]string, 0, 8)
	if version != "" {
		// Fail-closed version pinning (ADR-0051 / ADR-0061): when action_version is
		// explicitly specified, NEVER silently fall back to unversioned directories.
		vDir := filepath.Join(rootAbs, name, version)
		candidates = append(candidates,
			filepath.Join(vDir, name+".py"),
			filepath.Join(vDir, "run.py"),
			filepath.Join(vDir, "main.py"),
			filepath.Join(vDir, "run.sh"),
			filepath.Join(vDir, name),
		)
	} else {
		baseDir := filepath.Join(rootAbs, name)
		candidates = append(candidates,
			filepath.Join(baseDir, name+".py"),
			filepath.Join(baseDir, "run.py"),
			filepath.Join(baseDir, "main.py"),
			filepath.Join(baseDir, "run.sh"),
			filepath.Join(baseDir, name),
			filepath.Join(rootAbs, name+".py"),
			filepath.Join(rootAbs, name+".sh"),
		)
	}

	pythonBin := strings.TrimSpace(e.PythonBin)
	if pythonBin == "" {
		pythonBin = "python3"
	}

	for _, cand := range candidates {
		cleanCand := filepath.Clean(cand)
		if !strings.HasPrefix(cleanCand, rootAbs+string(filepath.Separator)) {
			continue
		}
		info, statErr := os.Stat(cleanCand)
		if statErr != nil || info.IsDir() {
			continue
		}
		realCand, evalErr := filepath.EvalSymlinks(cleanCand)
		if evalErr != nil {
			continue
		}
		if realCand != rootReal && !strings.HasPrefix(realCand, rootReal+string(filepath.Separator)) {
			continue
		}
		dir := filepath.Dir(realCand)
		switch strings.ToLower(filepath.Ext(realCand)) {
		case ".py":
			return pythonBin, []string{realCand}, dir, nil
		case ".sh":
			return "sh", []string{realCand}, dir, nil
		default:
			if info.Mode()&0o111 != 0 {
				return realCand, nil, dir, nil
			}
		}
	}
	return "", nil, "", fmt.Errorf("engine: script %q (version=%q) not found under %q", name, version, rootAbs)
}

const (
	jobLogDirRetention          = 24 * time.Hour
	jobLogDirCleanupScanLimit   = 128
	jobLogDirCleanupRemoveLimit = 8
	fallbackJobLogsRootName     = "stp-agent-job-logs"
)

// ensureJobLogDir returns the per-(job, epoch) shared STP_LOG_DIR. The same
// directory is reused across steps so Stage 2 setup_network and Stage 5A
// teardown_network share network_snapshot.json; stale (>24h) historical job
// directories are pruned with a bounded scan/removal budget.
func (e *DefaultStepExecutor) ensureJobLogDir(jobID int64, epoch uint64) string {
	root := strings.TrimSpace(e.JobLogsRoot)
	if root == "" {
		root = filepath.Join(os.TempDir(), fallbackJobLogsRootName)
	}
	if err := os.MkdirAll(root, 0o700); err != nil {
		fallback := filepath.Join(os.TempDir(), fallbackJobLogsRootName)
		if fallback == root {
			return ""
		}
		root = fallback
		if err := os.MkdirAll(root, 0o700); err != nil {
			return ""
		}
	}
	dirName := fmt.Sprintf("job-%d-epoch-%d", jobID, epoch)
	dir := filepath.Join(root, dirName)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return ""
	}
	_ = os.Chmod(dir, 0o700)
	now := time.Now()
	// Refresh directory mtime on reuse so an active multi-day job directory is
	// never mistaken for a stale (>24h) historical directory.
	_ = os.Chtimes(dir, now, now)
	e.pruneStaleJobLogDirs(root, dirName, now)
	return dir
}

func (e *DefaultStepExecutor) pruneStaleJobLogDirs(root, currentName string, now time.Time) {
	entries, err := os.ReadDir(root)
	if err != nil {
		return
	}
	scanned := 0
	removed := 0
	for _, entry := range entries {
		if scanned >= jobLogDirCleanupScanLimit || removed >= jobLogDirCleanupRemoveLimit {
			break
		}
		scanned++
		name := entry.Name()
		if name == currentName || !strings.HasPrefix(name, "job-") || !entry.IsDir() {
			continue
		}
		info, infoErr := entry.Info()
		if infoErr != nil || now.Sub(info.ModTime()) <= jobLogDirRetention {
			continue
		}
		if os.RemoveAll(filepath.Join(root, name)) == nil {
			removed++
		}
	}
}

// scriptPythonPath builds the subprocess PYTHONPATH: always prepend the script
// workDir, then a probed agent directory (containing usb_net_manager.py) and
// its parent (mirroring pipeline_engine.py dual-path PYTHONPATH), preserving
// any BaseEnv PYTHONPATH suffix.
func (e *DefaultStepExecutor) scriptPythonPath(workDir, existing string) string {
	entries := make([]string, 0, 4)
	seen := make(map[string]bool, 4)
	add := func(p string) {
		p = strings.TrimSpace(p)
		if p == "" {
			return
		}
		if abs, err := filepath.Abs(p); err == nil {
			p = abs
		}
		p = filepath.Clean(p)
		if p == "." || p == string(filepath.Separator) || seen[p] {
			return
		}
		seen[p] = true
		entries = append(entries, p)
	}
	add(workDir)
	if agentDir := e.probeAgentDir(workDir); agentDir != "" {
		add(agentDir)
		add(filepath.Dir(agentDir))
	}
	joined := strings.Join(entries, string(os.PathListSeparator))
	if strings.TrimSpace(existing) == "" {
		return joined
	}
	if joined == "" {
		return existing
	}
	return joined + string(os.PathListSeparator) + existing
}

func (e *DefaultStepExecutor) probeAgentDir(workDir string) string {
	candidates := make([]string, 0, 8)
	addCandidate := func(dir string) {
		dir = strings.TrimSpace(dir)
		if dir == "" {
			return
		}
		if abs, err := filepath.Abs(dir); err == nil {
			dir = abs
		}
		dir = filepath.Clean(dir)
		if dir == "." || dir == string(filepath.Separator) {
			return
		}
		candidates = append(candidates, dir)
	}
	if root := strings.TrimSpace(e.ScriptsRoot); root != "" {
		if abs, err := filepath.Abs(root); err == nil {
			addCandidate(filepath.Dir(abs))
		}
	}
	if strings.TrimSpace(workDir) != "" {
		dir := workDir
		if abs, err := filepath.Abs(dir); err == nil {
			dir = abs
		}
		addCandidate(dir)
		for i := 0; i < 4; i++ {
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			addCandidate(parent)
			dir = parent
		}
	}
	seen := make(map[string]bool, len(candidates))
	for _, cand := range candidates {
		if seen[cand] {
			continue
		}
		seen[cand] = true
		info, err := os.Stat(filepath.Join(cand, "usb_net_manager.py"))
		if err == nil && !info.IsDir() {
			return cand
		}
	}
	return ""
}

type structuredFooterPayload struct {
	ActivePID            int32           `json:"active_pid"`
	Verified             bool            `json:"verified"`
	ProcessProbeEvidence string          `json:"process_probe_evidence"`
	SegmentID            string          `json:"segment_id"`
	ReadbackConfirmed    bool            `json:"readback_confirmed"`
	ReadbackFailed       bool            `json:"readback_failed"`
	DisarmStatus         string          `json:"disarm_status"`
	ProbeEvidence        string          `json:"probe_evidence"`
	Message              string          `json:"message"`
	Metrics              json.RawMessage `json:"metrics"`
	Success              *bool           `json:"success"`
}

func applyStructuredResultFooter(sr *StepResult, stdout string, stage agentv2.WorkflowStage) {
	lines := strings.Split(strings.ReplaceAll(stdout, "\r\n", "\n"), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		line := strings.TrimSpace(lines[i])
		if !strings.HasPrefix(line, StructuredResultPrefix) {
			continue
		}
		rawJSON := strings.TrimSpace(strings.TrimPrefix(line, StructuredResultPrefix))
		var payload structuredFooterPayload
		if err := json.Unmarshal([]byte(rawJSON), &payload); err != nil {
			return
		}
		sr.ActivePID = payload.ActivePID
		sr.LaunchVerified = payload.Verified
		sr.ProcessProbeEvidence = payload.ProcessProbeEvidence
		sr.SegmentID = payload.SegmentID
		sr.ReadbackConfirmed = payload.ReadbackConfirmed
		sr.ReadbackFailed = payload.ReadbackFailed
		if payload.DisarmStatus != "" {
			sr.DisarmStatus = ParseDisarmResultStatus(payload.DisarmStatus)
		}
		sr.ProbeEvidence = payload.ProbeEvidence
		if payload.Message != "" {
			sr.Message = payload.Message
		}
		if len(payload.Metrics) > 0 && string(payload.Metrics) != "null" {
			sr.MetricsJSON = string(payload.Metrics)
		}
		enforceStructuredFailure(sr, payload.Success)
		return
	}
	// Legacy / V1-compatible scripts emit a bare single-line JSON object on the
	// LAST non-empty stdout line (e.g. {"success": true/false, ...}). Only that
	// line is inspected: earlier progress/JSON lines are never scanned.
	lastLine := lastNonEmptyLine(stdout)
	if lastLine == "" || !strings.HasPrefix(lastLine, "{") || !strings.HasSuffix(lastLine, "}") {
		return
	}
	dec := json.NewDecoder(strings.NewReader(lastLine))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil || obj == nil {
		return
	}
	applyBareJSONResult(sr, obj, stage)
}

func lastNonEmptyLine(s string) string {
	lines := strings.Split(strings.ReplaceAll(s, "\r\n", "\n"), "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		if trimmed := strings.TrimSpace(lines[i]); trimmed != "" {
			return trimmed
		}
	}
	return ""
}

func enforceStructuredFailure(sr *StepResult, success *bool) {
	if success == nil || *success {
		return
	}
	if sr.ExitCode == 0 {
		sr.ExitCode = 1
	}
	sr.LaunchVerified = false
	sr.ReadbackConfirmed = false
	if sr.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
		sr.DisarmStatus = agentv2.DisarmResultStatus_DISARM_RESULT_FAILED
	}
}

func applyBareJSONResult(sr *StepResult, obj map[string]any, stage agentv2.WorkflowStage) {
	success, successPresent := jsonBoolValue(obj, "success")
	skipped, skippedPresent := jsonBoolValue(obj, "skipped")
	if successPresent && !success {
		if sr.ExitCode == 0 {
			sr.ExitCode = 1
		}
		sr.LaunchVerified = false
		sr.ReadbackConfirmed = false
		if sr.DisarmStatus == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
			sr.DisarmStatus = agentv2.DisarmResultStatus_DISARM_RESULT_FAILED
		}
	}
	if value, ok := jsonStringValue(obj, "probe_evidence"); ok && strings.TrimSpace(value) != "" {
		sr.ProbeEvidence = strings.TrimSpace(value)
	}
	if value, ok := jsonStringValue(obj, "message"); ok && strings.TrimSpace(value) != "" {
		sr.Message = strings.TrimSpace(value)
	}
	if raw, ok := obj["metrics"]; ok && raw != nil {
		if encoded, err := json.Marshal(raw); err == nil && len(encoded) > 0 && string(encoded) != "null" {
			sr.MetricsJSON = string(encoded)
		}
	}

	switch stage {
	case agentv2.WorkflowStage_WORKFLOW_STAGE_TEST_LAUNCH:
		skippedTrue := skippedPresent && skipped
		if successPresent && success && !skippedTrue {
			sr.LaunchVerified = true
			if pid, ok := firstPositiveInt32(obj, "active_pid", "pid"); ok {
				sr.ActivePID = pid
			}
			if segment, ok := jsonStringValue(obj, "segment_id"); ok && strings.TrimSpace(segment) != "" {
				sr.SegmentID = strings.TrimSpace(segment)
			}
		}
	case agentv2.WorkflowStage_WORKFLOW_STAGE_POST_5A_DISARM:
		readback, _ := jsonStringValue(obj, "readback")
		readbackNorm := strings.ToLower(strings.TrimSpace(readback))
		disarmRaw := ""
		if value, ok := jsonStringValue(obj, "disarm_result"); ok && strings.TrimSpace(value) != "" {
			disarmRaw = strings.TrimSpace(value)
		} else if value, ok := jsonStringValue(obj, "disarm_status"); ok && strings.TrimSpace(value) != "" {
			disarmRaw = strings.TrimSpace(value)
		}
		if readbackNorm == "readback_failed" {
			sr.ReadbackFailed = true
		}
		if summary, ok := jsonStringValue(obj, "readback_summary"); ok && strings.TrimSpace(summary) != "" {
			if strings.TrimSpace(sr.ProbeEvidence) == "" {
				sr.ProbeEvidence = strings.TrimSpace(summary)
			}
		}
		successFalse := successPresent && !success
		if disarmRaw != "" {
			status := ParseDisarmResultStatus(disarmRaw)
			if status != agentv2.DisarmResultStatus_DISARM_RESULT_UNSPECIFIED {
				if successFalse && status == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED {
					status = agentv2.DisarmResultStatus_DISARM_RESULT_FAILED
				}
				if status == agentv2.DisarmResultStatus_DISARM_RESULT_READBACK_FAILED {
					sr.ReadbackFailed = true
				}
				sr.DisarmStatus = status
				if status == agentv2.DisarmResultStatus_DISARM_RESULT_CONFIRMED && !successFalse && !sr.ReadbackFailed {
					sr.ReadbackConfirmed = true
				}
			}
		}
	}
}

func jsonBoolValue(obj map[string]any, key string) (bool, bool) {
	raw, ok := obj[key]
	if !ok {
		return false, false
	}
	value, ok := raw.(bool)
	return value, ok
}

func jsonStringValue(obj map[string]any, key string) (string, bool) {
	raw, ok := obj[key]
	if !ok {
		return "", false
	}
	value, ok := raw.(string)
	return value, ok
}

func firstPositiveInt32(obj map[string]any, keys ...string) (int32, bool) {
	for _, key := range keys {
		raw, ok := obj[key]
		if !ok || raw == nil {
			continue
		}
		if pid, ok := positiveInt32FromJSON(raw); ok {
			return pid, true
		}
	}
	return 0, false
}

func positiveInt32FromJSON(raw any) (int32, bool) {
	const maxPositiveInt32 = int64(1<<31 - 1)
	var value int64
	switch v := raw.(type) {
	case json.Number:
		parsed, err := v.Int64()
		if err != nil {
			return 0, false
		}
		value = parsed
	case float64:
		if math.Trunc(v) != v || v < 0 || v > float64(maxPositiveInt32) {
			return 0, false
		}
		value = int64(v)
	case int:
		value = int64(v)
	case int64:
		value = v
	case string:
		parsed, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64)
		if err != nil {
			return 0, false
		}
		value = parsed
	default:
		return 0, false
	}
	if value <= 0 || value > maxPositiveInt32 {
		return 0, false
	}
	return int32(value), true
}

func parsePSHeaderPIDIndex(fields []string) (int, bool) {
	if len(fields) == 0 {
		return -1, false
	}
	switch fields[0] {
	case "PID", "USER", "UID":
	default:
		return -1, false
	}
	for i, field := range fields {
		if field == "PID" {
			return i, true
		}
	}
	// Known ps header token without a PID column: still a header row to skip.
	return -1, true
}

func parsePSPID(token string) (int32, bool) {
	pid, err := strconv.ParseInt(token, 10, 32)
	if err != nil || pid <= 0 {
		return 0, false
	}
	return int32(pid), true
}

func looksLikeIntegerColumn(token string) bool {
	if token == "" {
		return false
	}
	_, err := strconv.ParseInt(token, 10, 64)
	return err == nil
}

func findDeviceProcesses(ctx context.Context, adbClient ADBShellClient, serial, pattern string) ([]int32, []string, error) {
	sh, err := adbClient.ShellV2(ctx, serial, "ps -A -o PID,ARGS 2>/dev/null || ps -A 2>/dev/null || ps", adb.ShellOptions{})
	if err != nil {
		return nil, nil, err
	}
	if sh.ExitCode != 0 && len(sh.Stdout) == 0 {
		return nil, nil, fmt.Errorf("engine: ps exited with %d: %s", sh.ExitCode, strings.TrimSpace(string(sh.Stderr)))
	}
	var pids []int32
	var matchedLines []string
	headerPIDIndex := -1
	haveHeaderPIDIndex := false
	for _, rawLine := range strings.Split(strings.ReplaceAll(string(sh.Stdout), "\r\n", "\n"), "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		// Skip and learn ps header layout (e.g. `PID ARGS` or `USER PID ...`)
		// before matching so a header can never be reported as a process.
		if idx, isHeader := parsePSHeaderPIDIndex(fields); isHeader {
			if idx >= 0 {
				headerPIDIndex = idx
				haveHeaderPIDIndex = true
			}
			continue
		}
		// Skip our own ps shell invocation if present.
		if strings.Contains(line, "ps -A -o PID,ARGS") {
			continue
		}
		if !strings.Contains(line, pattern) {
			continue
		}
		var (
			pid int32
			ok  bool
		)
		switch {
		case haveHeaderPIDIndex:
			if headerPIDIndex >= len(fields) {
				continue
			}
			pid, ok = parsePSPID(fields[headerPIDIndex])
		case !looksLikeIntegerColumn(fields[0]) && len(fields) > 1:
			// Non-numeric USER/UID in column 0, PID in column 1.
			pid, ok = parsePSPID(fields[1])
		case len(fields) > 1 && looksLikeIntegerColumn(fields[1]):
			// Both columns numeric: column 0 is a numeric UID (`ps -A`
			// fallback) and must never be killed as a PID; column 1 is the PID.
			pid, ok = parsePSPID(fields[1])
		default:
			// Explicit two-column `PID ARGS...` output.
			pid, ok = parsePSPID(fields[0])
		}
		if !ok {
			continue
		}
		pids = append(pids, pid)
		matchedLines = append(matchedLines, line)
	}
	return pids, matchedLines, nil
}

func parseDFDataFreeMB(raw string) (uint64, bool) {
	lines := strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n")
	var tokens []string
	for _, line := range lines {
		t := strings.TrimSpace(line)
		if t == "" || strings.HasPrefix(strings.ToLower(t), "filesystem") {
			continue
		}
		tokens = append(tokens, strings.Fields(t)...)
	}
	if len(tokens) < 4 {
		return 0, false
	}
	// Columns: Filesystem 1K-blocks Used Available Use% Mounted-on -> Available is index 3.
	for i := 0; i+3 < len(tokens); i++ {
		if _, err1 := strconv.ParseUint(tokens[i+1], 10, 64); err1 == nil {
			if _, err2 := strconv.ParseUint(tokens[i+2], 10, 64); err2 == nil {
				if availKB, err3 := strconv.ParseUint(tokens[i+3], 10, 64); err3 == nil {
					return availKB / 1024, true
				}
			}
		}
	}
	return 0, false
}

func parseStepParams(raw string) map[string]any {
	s := strings.TrimSpace(raw)
	if s == "" {
		return map[string]any{}
	}
	var m map[string]any
	if err := json.Unmarshal([]byte(s), &m); err != nil || m == nil {
		return map[string]any{}
	}
	return m
}

func stringParam(params map[string]any, key, fallback string) string {
	if params == nil {
		return fallback
	}
	v, ok := params[key]
	if !ok || v == nil {
		return fallback
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fallback
}

func intParam(params map[string]any, key string, fallback int) int {
	if params == nil {
		return fallback
	}
	v, ok := params[key]
	if !ok || v == nil {
		return fallback
	}
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case int64:
		return int(n)
	case string:
		if parsed, err := strconv.ParseInt(strings.TrimSpace(n), 10, 32); err == nil {
			return int(parsed)
		}
	}
	return fallback
}

func truncateText(s string, maxLen int) string {
	if maxLen <= 0 {
		return ""
	}
	if len(s) <= maxLen {
		return s
	}
	if maxLen <= 3 {
		return truncateUTF8Prefix(s, maxLen)
	}
	return truncateUTF8Prefix(s, maxLen-3) + "..."
}

// truncateUTF8Prefix returns the longest prefix of s no longer than maxBytes
// that ends on a UTF-8 rune boundary, guaranteeing utf8.ValidString(result)
// (mirrors exporter truncateUTF8Runes rune-boundary semantics).
func truncateUTF8Prefix(s string, maxBytes int) string {
	if maxBytes <= 0 {
		return ""
	}
	if len(s) <= maxBytes {
		return s
	}
	cut := 0
	for i := range s {
		if i > maxBytes {
			break
		}
		cut = i
	}
	return s[:cut]
}
