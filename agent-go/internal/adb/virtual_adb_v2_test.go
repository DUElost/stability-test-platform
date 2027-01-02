package adb_test

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	"github.com/DUElost/stability-test-platform/agent-go/internal/logfunnel"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
	"github.com/DUElost/stability-test-platform/agent-go/internal/telemetry"
)

type virtualADBHandle struct {
	addr        string
	instance    string
	controlSock string
	cmd         *exec.Cmd
}

type virtualADBStatus struct {
	Host     string `json:"host"`
	Instance string `json:"instance"`
	Gaps     int    `json:"gaps"`
	Error    string `json:"error"`
}

func locateRepoRootAndPython(t *testing.T) (string, string) {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	dir := wd
	var repoRoot string
	for i := 0; i < 6; i++ {
		if _, statErr := os.Stat(filepath.Join(dir, "tools", "stp_selftest", "__main__.py")); statErr == nil {
			repoRoot = dir
			break
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			break
		}
		dir = parent
	}
	if repoRoot == "" {
		t.Fatalf("cannot locate repo root containing tools/stp_selftest from %s", wd)
	}

	candidates := []string{filepath.Join(repoRoot, ".venv", "bin", "python")}
	if py3, lookErr := exec.LookPath("python3"); lookErr == nil {
		candidates = append(candidates, py3)
	}
	for _, cand := range candidates {
		fi, statErr := os.Stat(cand)
		if statErr != nil || fi.IsDir() || fi.Mode()&0o111 == 0 {
			continue
		}
		check := exec.Command(cand, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)")
		if check.Run() == nil {
			return repoRoot, cand
		}
	}
	t.Fatalf("python >= 3.11 interpreter not found (checked .venv/bin/python and python3)")
	return "", ""
}

func startVirtualADBForV2Test(t *testing.T) *virtualADBHandle {
	t.Helper()
	repoRoot, pyBin := locateRepoRootAndPython(t)

	tmpDir := t.TempDir()
	profilePath := filepath.Join(tmpDir, "profile.json")
	runDir := filepath.Join(tmpDir, "run")

	profile := map[string]any{
		"host":       "V2H01",
		"offline_ms": 25,
		"boot_ms":    50,
		"devices": []map[string]string{
			{"serial": "V2-MTK-01", "platform": "MTK"},
			{"serial": "V2-MTK-02", "platform": "MTK"},
			{"serial": "V2-UNI-01", "platform": "UNISOC"},
			{"serial": "V2-UNI-02", "platform": "UNISOC"},
		},
	}
	rawProfile, err := json.Marshal(profile)
	if err != nil {
		t.Fatalf("marshal profile: %v", err)
	}
	if err := os.WriteFile(profilePath, rawProfile, 0o600); err != nil {
		t.Fatalf("write profile: %v", err)
	}

	cmd := exec.Command(
		pyBin, "-m", "tools.stp_selftest", "serve",
		"--profile", profilePath,
		"--port", "0",
		"--run-dir", runDir,
	)
	cmd.Dir = repoRoot
	pathEnv := os.Getenv("PATH")
	if pathEnv == "" {
		pathEnv = "/usr/local/bin:/usr/bin:/bin"
	}
	cmd.Env = []string{
		"PATH=" + pathEnv,
		"PYTHONPATH=" + repoRoot,
		"PYTHONDONTWRITEBYTECODE=1",
		"PYTHONUNBUFFERED=1",
	}

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}
	var stderrBuf strings.Builder
	cmd.Stderr = &stderrBuf

	if err := cmd.Start(); err != nil {
		t.Fatalf("start virtual-adb: %v", err)
	}

	t.Cleanup(func() {
		if cmd.Process != nil {
			_ = cmd.Process.Signal(syscall.SIGTERM)
			done := make(chan error, 1)
			go func() { done <- cmd.Wait() }()
			select {
			case <-done:
			case <-time.After(3 * time.Second):
				_ = cmd.Process.Kill()
				<-done
			}
		}
	})

	lineCh := make(chan string, 1)
	errCh := make(chan error, 1)
	go func() {
		reader := bufio.NewReader(stdoutPipe)
		line, readErr := reader.ReadString('\n')
		if readErr != nil {
			errCh <- readErr
			return
		}
		lineCh <- line
	}()

	var helloLine string
	select {
	case helloLine = <-lineCh:
	case readErr := <-errCh:
		t.Fatalf("virtual-adb startup read failed: %v (stderr=%s)", readErr, stderrBuf.String())
	case <-time.After(8 * time.Second):
		t.Fatalf("virtual-adb startup timed out (stderr=%s)", stderrBuf.String())
	}

	var started struct {
		Event    string `json:"event"`
		Instance string `json:"instance"`
		Port     int    `json:"port"`
	}
	if err := json.Unmarshal([]byte(helloLine), &started); err != nil {
		t.Fatalf("decode startup json %q: %v", helloLine, err)
	}
	if started.Event != "started" || started.Port <= 0 || started.Instance == "" {
		t.Fatalf("unexpected virtual-adb startup payload: %s", helloLine)
	}

	return &virtualADBHandle{
		addr:        fmt.Sprintf("127.0.0.1:%d", started.Port),
		instance:    started.Instance,
		controlSock: filepath.Join(runDir, "control.sock"),
		cmd:         cmd,
	}
}

func (h *virtualADBHandle) control(t *testing.T, action, serial string, params map[string]any) virtualADBStatus {
	t.Helper()
	conn, err := net.DialTimeout("unix", h.controlSock, 3*time.Second)
	if err != nil {
		t.Fatalf("dial control.sock (%s): %v", action, err)
	}
	defer conn.Close()
	if err := conn.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatalf("set control deadline: %v", err)
	}
	req := map[string]any{
		"instance": h.instance,
		"action":   action,
		"serial":   serial,
	}
	if params != nil {
		req["params"] = params
	}
	if err := json.NewEncoder(conn).Encode(req); err != nil {
		t.Fatalf("encode control %s: %v", action, err)
	}
	var reply virtualADBStatus
	if err := json.NewDecoder(conn).Decode(&reply); err != nil {
		t.Fatalf("decode control %s: %v", action, err)
	}
	if reply.Error != "" || reply.Instance != h.instance {
		t.Fatalf("control %s failed: %+v", action, reply)
	}
	return reply
}

func runCollectorCrashFlow(
	t *testing.T,
	ctx context.Context,
	client *adb.Client,
	vadb *virtualADBHandle,
	serial string,
	jobID int64,
	eventType string,
	pkg string,
) *agentv2.LogOccurrenceSummary {
	t.Helper()
	spool, err := logfunnel.OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatalf("open spool: %v", err)
	}

	factory := logfunnel.NewPlatformCollectorFactory(logfunnel.RouterConfig{
		Device: client,
		Spool:  spool,
		Collector: logfunnel.CollectorConfig{
			PollInterval:   30 * time.Millisecond,
			HealthInterval: 500 * time.Millisecond,
			// Leave ArchiveSettleWindow=0 (production 20s default) so UNISOC instant
			// settle proves the virtual tar.gz archive passes ValidateUniviewArchive.
		},
	})
	info := engine.JobInfo{
		PlanRunID:         700,
		RootPlanRunID:     700,
		JobID:             jobID,
		HostID:            "V2H01",
		DeviceSerial:      serial,
		ExecutionEpoch:    1,
		LeaseFencingToken: 77,
	}
	col := factory(info)

	var (
		mu   sync.Mutex
		occs []*agentv2.LogOccurrenceSummary
	)
	emitOcc := func(o *agentv2.LogOccurrenceSummary) {
		if _, err := spool.Lookup(o.GetOccurrenceKey()); err != nil {
			t.Errorf("%s: spooled original missing for %s: %v", serial, o.GetOccurrenceKey(), err)
		}
		mu.Lock()
		occs = append(occs, o)
		mu.Unlock()
	}
	if aware, ok := col.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(nil, emitOcc)
	}

	if _, err := col.FreezeBaseline(ctx, info); err != nil {
		t.Fatalf("%s FreezeBaseline: %v", serial, err)
	}

	vadb.control(t, "inject-crash", serial, map[string]any{
		"event_type":      eventType,
		"package":         pkg,
		"count":           1,
		"burst_dir_files": 2,
		"payload_bytes":   256,
	})

	runCtx, cancelRun := context.WithCancel(ctx)
	runDone := make(chan error, 1)
	go func() {
		runDone <- col.Run(runCtx, info, nil, emitOcc)
	}()

	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		mu.Lock()
		n := len(occs)
		mu.Unlock()
		if n >= 1 {
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	cancelRun()
	if err := <-runDone; err != nil {
		t.Fatalf("%s collector Run: %v", serial, err)
	}

	wm, err := col.FlushFinal(ctx, info)
	if err != nil {
		t.Fatalf("%s FlushFinal: %v", serial, err)
	}
	if !wm.Complete || wm.OccurrenceCount != 1 {
		t.Fatalf("%s unexpected watermark: %+v", serial, wm)
	}
	if spool.Len() != 1 {
		t.Fatalf("%s expected 1 spooled occurrence, got %d", serial, spool.Len())
	}

	mu.Lock()
	defer mu.Unlock()
	if len(occs) != 1 {
		t.Fatalf("%s expected 1 emitted occurrence, got %d", serial, len(occs))
	}
	return occs[0]
}

func TestVirtualADBV2Interop(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	vadb := startVirtualADBForV2Test(t)
	client, err := adb.NewClient(vadb.addr)
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}

	ver, err := client.HostVersion(ctx)
	if err != nil || ver != 41 {
		t.Fatalf("HostVersion = (%d, %v), want (41, nil)", ver, err)
	}
	devs, err := client.ListDevices(ctx)
	if err != nil || len(devs) != 4 {
		t.Fatalf("ListDevices = (%d, %v), want 4 devices", len(devs), err)
	}

	// 1. Native telemetry.ADBProber batched shell,v2 probe on both MTK & UNISOC.
	prober := &telemetry.ADBProber{Shell: client, Timeout: 3 * time.Second}
	mtkProbe, err := prober.Probe(ctx, adb.DeviceInfo{Serial: "V2-MTK-01"})
	if err != nil {
		t.Fatalf("ADBProber MTK: %v", err)
	}
	if !mtkProbe.BootCompleted || mtkProbe.Platform != agentv2.DevicePlatform_DEVICE_PLATFORM_MTK ||
		mtkProbe.Model != "STP_MTK" || mtkProbe.BuildVersion != "STP_mt6789_test" ||
		mtkProbe.BatteryLevel != 87 || mtkProbe.TemperatureC != 31.5 || mtkProbe.DataFreeMB != 65536 {
		t.Fatalf("unexpected MTK probe result: %+v", mtkProbe)
	}
	uniProbe, err := prober.Probe(ctx, adb.DeviceInfo{Serial: "V2-UNI-01"})
	if err != nil {
		t.Fatalf("ADBProber UNISOC: %v", err)
	}
	if !uniProbe.BootCompleted || uniProbe.Platform != agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC ||
		uniProbe.Model != "STP_UNISOC" || uniProbe.BuildVersion != "STP_ums9230_test" ||
		uniProbe.DataFreeMB != 65536 {
		t.Fatalf("unexpected UNISOC probe result: %+v", uniProbe)
	}

	// 2. All 6 engine builtin:* drivers via DefaultStepExecutor.
	exec := engine.NewDefaultStepExecutor(client, nil, "")
	runBuiltin := func(serial, action string, params map[string]any) engine.StepResult {
		t.Helper()
		res, execErr := exec.Execute(ctx, engine.StepContext{
			JobInfo: engine.JobInfo{JobID: 9001, PlanRunID: 900, HostID: "V2H01", DeviceSerial: serial},
			Stage:   agentv2.WorkflowStage_WORKFLOW_STAGE_PRE_TEST,
			Step: &agentv2.StageStepSpec{
				StepId:         action,
				ActionKind:     agentv2.ActionKind_ACTION_KIND_BUILTIN,
				ActionName:     "builtin:" + action,
				TimeoutSeconds: 10,
			},
			Params: params,
		})
		if execErr != nil {
			t.Fatalf("builtin:%s returned error: %v", action, execErr)
		}
		return res
	}

	if r := runBuiltin("V2-MTK-01", "noop", nil); r.ExitCode != 0 {
		t.Fatalf("builtin:noop failed: %+v", r)
	}
	if r := runBuiltin("V2-MTK-01", "sync_device_time", map[string]any{"max_drift_seconds": 10}); r.ExitCode != 0 {
		t.Fatalf("builtin:sync_device_time failed: %+v", r)
	}
	if r := runBuiltin("V2-MTK-01", "check_data_free", map[string]any{"min_free_mb": 1024}); r.ExitCode != 0 {
		t.Fatalf("builtin:check_data_free failed: %+v", r)
	}
	if r := runBuiltin("V2-MTK-01", "check_data_free", map[string]any{"min_free_mb": 99999999}); r.ExitCode == 0 {
		t.Fatalf("builtin:check_data_free should fail when min_free_mb exceeds 64 GiB: %+v", r)
	}
	if r := runBuiltin("V2-MTK-01", "check_boot_completed", nil); r.ExitCode != 0 {
		t.Fatalf("builtin:check_boot_completed failed: %+v", r)
	}

	// probe_process + stop_process (normal + sticky readback failure + recovery).
	if r := runBuiltin("V2-MTK-01", "probe_process", map[string]any{"process_name": "MonkeyTest.sh"}); r.ExitCode == 0 || r.LaunchVerified {
		t.Fatalf("expected absent process before spawn: %+v", r)
	}
	vadb.control(t, "spawn-process", "V2-MTK-01", map[string]any{
		"name": "MonkeyTest.sh",
		"args": "/bin/sh /sdcard/MonkeyTest.sh --throttle 300",
	})
	if r := runBuiltin("V2-MTK-01", "probe_process", map[string]any{"process_name": "MonkeyTest.sh"}); r.ExitCode != 0 || !r.LaunchVerified || r.ActivePID < 1000 {
		t.Fatalf("expected active spawned process: %+v", r)
	}
	if r := runBuiltin("V2-MTK-01", "stop_process", map[string]any{"process_name": "MonkeyTest.sh"}); r.ExitCode != 0 || !r.ReadbackConfirmed || r.ReadbackFailed {
		t.Fatalf("expected clean stop_process readback confirmation: %+v", r)
	}

	vadb.control(t, "spawn-process", "V2-MTK-01", map[string]any{"name": "com.stp.sticky"})
	vadb.control(t, "set-sticky-process", "V2-MTK-01", map[string]any{"name": "com.stp.sticky"})
	if r := runBuiltin("V2-MTK-01", "stop_process", map[string]any{
		"process_name": "com.stp.sticky",
		"package":      "com.stp.sticky",
	}); r.ExitCode == 0 || !r.ReadbackFailed || r.ReadbackConfirmed {
		t.Fatalf("expected sticky process to trigger ReadbackFailed: %+v", r)
	}
	vadb.control(t, "clear-sticky-process", "V2-MTK-01", map[string]any{"name": "com.stp.sticky"})
	if r := runBuiltin("V2-MTK-01", "stop_process", map[string]any{
		"process_name": "com.stp.sticky",
		"package":      "com.stp.sticky",
	}); r.ExitCode != 0 || !r.ReadbackConfirmed || r.ReadbackFailed {
		t.Fatalf("expected cleared sticky process to stop cleanly: %+v", r)
	}

	// 3. Real logfunnel MTK & UNISOC 4B collectors: FreezeBaseline -> inject-crash -> Poll -> sync pull -> identical IssueSignature across devices.
	const sharedPkg = "com.stp.race.bucket"
	mtk1 := runCollectorCrashFlow(t, ctx, client, vadb, "V2-MTK-01", 1001, "NE", sharedPkg)
	mtk2 := runCollectorCrashFlow(t, ctx, client, vadb, "V2-MTK-02", 1002, "NE", sharedPkg)
	if mtk1.GetIssueSignature() != "mtk|NE|"+sharedPkg || mtk1.GetIssueSignature() != mtk2.GetIssueSignature() {
		t.Fatalf("MTK cross-device IssueSignature mismatch: %q vs %q", mtk1.GetIssueSignature(), mtk2.GetIssueSignature())
	}
	if mtk1.GetOccurrenceKey() == "" || mtk1.GetOccurrenceKey() == mtk2.GetOccurrenceKey() {
		t.Fatalf("MTK occurrence keys must be non-empty and unique per device: %q vs %q", mtk1.GetOccurrenceKey(), mtk2.GetOccurrenceKey())
	}

	uni1 := runCollectorCrashFlow(t, ctx, client, vadb, "V2-UNI-01", 2001, "NE", sharedPkg)
	uni2 := runCollectorCrashFlow(t, ctx, client, vadb, "V2-UNI-02", 2002, "NE", sharedPkg)
	if uni1.GetIssueSignature() != "unisoc|NE|"+sharedPkg || uni1.GetIssueSignature() != uni2.GetIssueSignature() {
		t.Fatalf("UNISOC cross-device IssueSignature mismatch: %q vs %q", uni1.GetIssueSignature(), uni2.GetIssueSignature())
	}
	if uni1.GetOccurrenceKey() == "" || uni1.GetOccurrenceKey() == uni2.GetOccurrenceKey() {
		t.Fatalf("UNISOC occurrence keys must be non-empty and unique per device: %q vs %q", uni1.GetOccurrenceKey(), uni2.GetOccurrenceKey())
	}

	// Verify S-level KE classification on both platforms and ls -1p shell fallback output.
	mtkKE := runCollectorCrashFlow(t, ctx, client, vadb, "V2-MTK-01", 1003, "KE", "kernel")
	if mtkKE.GetIssueSignature() != "mtk|KE|kernel" || mtkKE.GetRiskLevel() != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("unexpected MTK KE occurrence: sig=%q risk=%v", mtkKE.GetIssueSignature(), mtkKE.GetRiskLevel())
	}
	uniKE := runCollectorCrashFlow(t, ctx, client, vadb, "V2-UNI-01", 2003, "KE", "kernel")
	if uniKE.GetIssueSignature() != "unisoc|KE|kernel" || uniKE.GetRiskLevel() != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("unexpected UNISOC KE occurrence: sig=%q risk=%v", uniKE.GetIssueSignature(), uniKE.GetRiskLevel())
	}

	lsRes, err := client.ShellV2(ctx, "V2-UNI-01", "ls -1p /data/ylog/uniview_exception", adb.ShellOptions{})
	if err != nil || lsRes.ExitCode != 0 || !strings.Contains(string(lsRes.Stdout), "NE.evt_001/") || !strings.Contains(string(lsRes.Stdout), "KE.evt_002/") {
		t.Fatalf("unexpected ls -1p output: exit=%d err=%v stdout=%q stderr=%q", lsRes.ExitCode, err, lsRes.Stdout, lsRes.Stderr)
	}

	// 4. Hard invariant: zero coverage_gaps recorded across the entire V2 Go interop flow!
	finalStatus := vadb.control(t, "status", "", nil)
	if finalStatus.Gaps != 0 {
		t.Fatalf("expected virtual-adb status.gaps == 0, got %d", finalStatus.Gaps)
	}
}
