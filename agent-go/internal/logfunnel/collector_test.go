package logfunnel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

type fakeDeviceClient struct {
	mu          sync.Mutex
	props       map[string]string
	propsErr    error
	shellHook   func(cmd string) (adb.ShellResult, error)
	dirs        map[string][]adb.DirEntry
	listErr     map[string]error
	files       map[string][]byte
	fileModTime map[string]time.Time
	pullErr     map[string]error
	pulledPaths []string
}

func (f *fakeDeviceClient) ShellV2(_ context.Context, _, command string, _ adb.ShellOptions) (adb.ShellResult, error) {
	f.mu.Lock()
	hook := f.shellHook
	propsErr := f.propsErr
	props := make(map[string]string, len(f.props))
	for k, v := range f.props {
		props[k] = v
	}
	f.mu.Unlock()

	if strings.Contains(command, "getprop ro.soc.manufacturer") {
		if propsErr != nil {
			return adb.ShellResult{}, propsErr
		}
		out := "SOC=" + props["ro.soc.manufacturer"] + "\n" +
			"PLAT=" + props["ro.board.platform"] + "\n" +
			"HW=" + props["ro.hardware"] + "\n" +
			"DISP=" + props["ro.build.display.id"] + "\n" +
			"FP=" + props["ro.build.fingerprint"] + "\n"
		return adb.ShellResult{ExitCode: 0, Stdout: []byte(out)}, nil
	}
	if hook != nil {
		return hook(command)
	}
	return adb.ShellResult{ExitCode: 0}, nil
}

func (f *fakeDeviceClient) List(_ context.Context, _, remoteDir string) ([]adb.DirEntry, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	clean := strings.TrimRight(remoteDir, "/")
	if err := f.listErr[clean]; err != nil {
		return nil, err
	}
	entries, ok := f.dirs[clean]
	if !ok {
		return nil, errors.New("no such file or directory")
	}
	cp := append([]adb.DirEntry(nil), entries...)
	return cp, nil
}

func (f *fakeDeviceClient) Pull(_ context.Context, _, remotePath string, dst io.Writer) (adb.PullResult, error) {
	f.mu.Lock()
	f.pulledPaths = append(f.pulledPaths, remotePath)
	if err := f.pullErr[remotePath]; err != nil {
		f.mu.Unlock()
		return adb.PullResult{}, err
	}
	data, ok := f.files[remotePath]
	f.mu.Unlock()
	if !ok {
		return adb.PullResult{}, errors.New("no such file or directory")
	}
	n, err := dst.Write(data)
	if err != nil {
		return adb.PullResult{}, err
	}
	sum := sha256.Sum256(data)
	return adb.PullResult{Bytes: int64(n), SHA256Hex: hex.EncodeToString(sum[:])}, nil
}

func (f *fakeDeviceClient) Stat64(_ context.Context, _, remotePath string) (adb.FileStat, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if data, ok := f.files[remotePath]; ok {
		mt := f.fileModTime[remotePath]
		if mt.IsZero() {
			mt = time.Unix(1797473000, 0)
		}
		return adb.FileStat{Mode: posixTypeReg | 0o644, Size: uint64(len(data)), ModTime: mt}, nil
	}
	if _, ok := f.dirs[strings.TrimRight(remotePath, "/")]; ok {
		return adb.FileStat{Mode: posixTypeDir | 0o755}, nil
	}
	return adb.FileStat{}, errors.New("no such file or directory")
}

// realShellDeviceClient executes commands on real local /bin/sh to verify POSIX
// shell EACCES behavior without mocks masking [ -e ] / [ -d ] traps (R3).
type realShellDeviceClient struct{}

func (realShellDeviceClient) ShellV2(ctx context.Context, _, command string, _ adb.ShellOptions) (adb.ShellResult, error) {
	cmd := exec.CommandContext(ctx, "/bin/sh", "-c", command)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	exitCode := 0
	if err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			exitCode = ee.ExitCode()
		} else {
			return adb.ShellResult{ExitCode: -1}, err
		}
	}
	return adb.ShellResult{ExitCode: exitCode, Stdout: stdout.Bytes(), Stderr: stderr.Bytes()}, nil
}
func (realShellDeviceClient) List(context.Context, string, string) ([]adb.DirEntry, error) {
	return nil, errors.New("not implemented")
}
func (realShellDeviceClient) Pull(context.Context, string, string, io.Writer) (adb.PullResult, error) {
	return adb.PullResult{}, errors.New("not implemented")
}
func (realShellDeviceClient) Stat64(context.Context, string, string) (adb.FileStat, error) {
	return adb.FileStat{}, errors.New("not implemented")
}

func TestMTKCollectorBaselineFreezeSlotWrapVendorSplitAndFlushFinal(t *testing.T) {
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}

	preLine := "/data/aee_exp/db.00.OLD_JE,Java (JE),0,0,0,0,0,0,com.old.app,2026-12-16 09:00:00"
	// R2: same slot db.01.JE wrapped with a later timestamp + same basename under vendor root!
	postLine1 := "/data/aee_exp/db.01.JE,Java (JE),0,0,0,0,0,0,com.demo.one,2026-12-17 10:00:01"
	postLine1Wrapped := "/data/aee_exp/db.01.JE,Java (JE),0,0,0,0,0,0,com.demo.two,2026-12-17 14:00:01"
	postLineVendorSameSlot := "/data/vendor/aee_exp/db.01.JE,Kernel (KE),0,0,0,0,0,0,kernel,2026-12-17 10:00:01"

	var histMu sync.Mutex
	sysHistory := preLine + "\n"
	venHistory := "androidboot.bootreason=reboot,normal\n"

	dev := &fakeDeviceClient{
		props: map[string]string{
			"ro.soc.manufacturer": "MediaTek",
			"ro.board.platform":   "mt6835",
			"ro.build.display.id": "MLD-NX2-16-261208V150",
		},
		shellHook: func(cmd string) (adb.ShellResult, error) {
			histMu.Lock()
			defer histMu.Unlock()
			if strings.Contains(cmd, MTKSystemAEERoot+"/db_history") {
				return adb.ShellResult{ExitCode: 0, Stdout: []byte(sysHistory)}, nil
			}
			if strings.Contains(cmd, MTKVendorAEERoot+"/db_history") {
				return adb.ShellResult{ExitCode: 0, Stdout: []byte(venHistory)}, nil
			}
			return adb.ShellResult{ExitCode: 0}, nil
		},
		dirs: map[string][]adb.DirEntry{
			"/data/aee_exp/db.01.JE": {
				{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: 64},
				{Name: "evil_link", Mode: posixTypeLink | 0o777, Size: 10},
			},
			"/data/vendor/aee_exp/db.01.JE": {
				{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: 64},
			},
		},
		files: map[string][]byte{
			"/data/aee_exp/db.01.JE/ZZ_INTERNAL":        []byte("Java (JE),0,0,0,0,0,0,com.demo.one:bg"),
			"/data/vendor/aee_exp/db.01.JE/ZZ_INTERNAL": []byte("Kernel (KE),0,0,0,0,0,0,KE at 0xffffff"),
		},
	}

	factory := NewPlatformCollectorFactory(RouterConfig{
		Device: dev,
		Spool:  spool,
		Collector: CollectorConfig{
			PollInterval:   20 * time.Millisecond,
			HealthInterval: 500 * time.Millisecond,
		},
	})
	info := engine.JobInfo{
		PlanRunID: 500, RootPlanRunID: 500, JobID: 5001,
		HostID: "h-mtk", DeviceSerial: "MTK-SER-01", ExecutionEpoch: 1, LeaseFencingToken: 11,
	}
	col := factory(info)

	var evMu sync.Mutex
	var occs []*agentv2.LogOccurrenceSummary
	emitOcc := func(o *agentv2.LogOccurrenceSummary) {
		if _, err := spool.Lookup(o.GetOccurrenceKey()); err != nil {
			t.Errorf("spool entry missing when LogOccurrenceSummary emitted: %v", err)
		}
		evMu.Lock()
		occs = append(occs, o)
		evMu.Unlock()
	}
	if aware, ok := col.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(nil, emitOcc)
	}

	if _, err := col.FreezeBaseline(context.Background(), info); err != nil {
		t.Fatalf("FreezeBaseline: %v", err)
	}

	// Emit first db.01.JE during Run.
	histMu.Lock()
	sysHistory += postLine1 + "\n"
	histMu.Unlock()

	runCtx, cancelRun := context.WithCancel(context.Background())
	runDone := make(chan error, 1)
	go func() { runDone <- col.Run(runCtx, info, nil, emitOcc) }()

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		evMu.Lock()
		n := len(occs)
		evMu.Unlock()
		if n >= 1 {
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	cancelRun()
	if err := <-runDone; err != nil {
		t.Fatalf("Run error: %v", err)
	}

	// R2: simulate db.01.JE slot wrap-around (new timestamp) + vendor/db.01.JE collision!
	dev.mu.Lock()
	dev.files["/data/aee_exp/db.01.JE/ZZ_INTERNAL"] = []byte("Java (JE),0,0,0,0,0,0,com.demo.two")
	dev.mu.Unlock()
	histMu.Lock()
	sysHistory += postLine1Wrapped + "\n"
	venHistory += postLineVendorSameSlot + "\n"
	histMu.Unlock()

	wm, err := col.FlushFinal(context.Background(), info)
	if err != nil {
		t.Fatalf("FlushFinal error: %v", err)
	}
	if !wm.Complete || wm.FinalSeq != 3 || wm.OccurrenceCount != 3 {
		t.Fatalf("R2 regression: expected 3 distinct occurrences across wrap+vendor, got watermark=%+v", wm)
	}
	if spool.Len() != 3 {
		t.Fatalf("R2 regression: expected 3 distinct spooled originals without clobbering, got %d", spool.Len())
	}

	evMu.Lock()
	defer evMu.Unlock()
	if len(occs) != 3 {
		t.Fatalf("expected 3 occurrences, got %d", len(occs))
	}
	seenKeys := map[string]bool{}
	for _, o := range occs {
		if seenKeys[o.GetOccurrenceKey()] {
			t.Fatalf("duplicate occurrence_key emitted: %s", o.GetOccurrenceKey())
		}
		seenKeys[o.GetOccurrenceKey()] = true
		if o.GetEventId() != "" {
			t.Fatalf("N6: expected collector to leave EventId unset for engine epoch stamping, got %q", o.GetEventId())
		}
	}
	dev.mu.Lock()
	for _, p := range dev.pulledPaths {
		if strings.Contains(p, "db.00.OLD_JE") || strings.Contains(p, "evil_link") {
			t.Fatalf("unexpected pull of pre-baseline or symlink: %s", p)
		}
	}
	dev.mu.Unlock()
}

func TestRealShellParentDirEACCESReportsPermissionDenied(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("running as root bypasses chmod 000 EACCES")
	}
	parent := filepath.Join(t.TempDir(), "locked_parent")
	if err := os.MkdirAll(parent, 0o700); err != nil {
		t.Fatal(err)
	}
	histFile := filepath.Join(parent, "db_history")
	if err := os.WriteFile(histFile, []byte("test"), 0o600); err != nil {
		t.Fatal(err)
	}
	subDir := filepath.Join(parent, "uniview_exception")
	if err := os.MkdirAll(filepath.Join(subDir, "JE.103000004"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(subDir, "uniview.lock"), []byte("lock"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Verify N4 first while readable: ls -1p returns ONLY directory JE.103000004, NOT file uniview.lock!
	dirs, err := listUniviewDirsViaShell(context.Background(), realShellDeviceClient{}, "SER", subDir)
	if err != nil {
		t.Fatalf("listUniviewDirsViaShell readable: %v", err)
	}
	if len(dirs) != 1 || dirs[0] != "JE.103000004" {
		t.Fatalf("N4 regression: expected only dir [JE.103000004] (excluding uniview.lock), got %v", dirs)
	}

	// R3: chmod 000 parent directory and verify BOTH MTK cat and UNISOC ls -1p expose
	// COLLECTOR_HEALTH_PERMISSION_DENIED on real OS /bin/sh instead of masking as missing!
	if err := os.Chmod(parent, 0o000); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(parent, 0o700) })

	if _, err := readDBHistoryViaShell(context.Background(), realShellDeviceClient{}, "SER", histFile, AEETypeSystem); err == nil {
		t.Fatalf("R3 regression: MTK readDBHistoryViaShell returned nil error on chmod 000 parent!")
	} else if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
		t.Fatalf("R3 regression: MTK HealthStatus=%v, want COLLECTOR_HEALTH_PERMISSION_DENIED (err=%v)", got, err)
	}

	if _, err := listUniviewDirsViaShell(context.Background(), realShellDeviceClient{}, "SER", subDir); err == nil {
		t.Fatalf("R3 regression: UNISOC listUniviewDirsViaShell returned nil error on chmod 000 parent!")
	} else if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
		t.Fatalf("R3 regression: UNISOC HealthStatus=%v, want COLLECTOR_HEALTH_PERMISSION_DENIED (err=%v)", got, err)
	}
}

func TestUNISOCCollectorReusedBaselineDirAndWriteInProgressRace(t *testing.T) {
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}

	t0 := time.Unix(1797473000, 0)
	t1 := t0.Add(60 * time.Second)
	baselineInfo := `{"sn":"UNI-01","software_version":"P532AA-16-V160"}` + "\n" +
		`{"event_id":"103000004","event_name":"Java Crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_09:00:00","proc":"com.old.pre","tag":"system_app_crash"}` + "\n"

	dev := &fakeDeviceClient{
		props: map[string]string{
			"ro.soc.manufacturer": "UNISOC",
			"ro.board.platform":   "ums9632",
			"ro.build.display.id": "P532AA-16-V160",
		},
		dirs: map[string][]adb.DirEntry{
			UnisocUniviewRoot: {
				{Name: "JE.103000004", Mode: posixTypeDir | 0o755},
			},
			path.Join(UnisocUniviewRoot, "JE.103000004"): {
				{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: uint32(len(baselineInfo))},
			},
		},
		files: map[string][]byte{
			path.Join(UnisocUniviewRoot, "JE.103000004/unievent_info"): []byte(baselineInfo),
		},
		fileModTime: map[string]time.Time{
			path.Join(UnisocUniviewRoot, "JE.103000004/unievent_info"): t0,
		},
	}

	col := NewUNISOCCollector(dev, spool, CollectorConfig{PollInterval: 20 * time.Millisecond})
	col.SetBuildVersion("P532AA-16-V160")
	info := engine.JobInfo{PlanRunID: 601, RootPlanRunID: 601, JobID: 6011, HostID: "h-uni", DeviceSerial: "UNI-01", ExecutionEpoch: 1, LeaseFencingToken: 31}

	var mu sync.Mutex
	var occs []*agentv2.LogOccurrenceSummary
	col.SetEmitters(nil, func(o *agentv2.LogOccurrenceSummary) {
		mu.Lock()
		occs = append(occs, o)
		mu.Unlock()
	})

	// 1. Freeze baseline: JE.103000004 has 1 pre-existing crash.
	if _, err := col.FreezeBaseline(context.Background(), info); err != nil {
		t.Fatalf("FreezeBaseline: %v", err)
	}

	// 2. R1b write-in-progress race: create JE.103000099 WITHOUT unievent_info yet, and poll!
	dev.mu.Lock()
	dev.dirs[UnisocUniviewRoot] = append(dev.dirs[UnisocUniviewRoot], adb.DirEntry{Name: "JE.103000099", Mode: posixTypeDir | 0o755})
	dev.dirs[path.Join(UnisocUniviewRoot, "JE.103000099")] = []adb.DirEntry{}
	dev.mu.Unlock()
	if err := col.pollOnce(context.Background(), info); err != nil {
		t.Fatalf("pollOnce during write-in-progress: %v", err)
	}
	if len(occs) != 0 {
		t.Fatalf("expected 0 occurrences while unievent_info not yet flushed, got %d", len(occs))
	}

	// 3. Now BOTH:
	//    (a) R1a: append a NEW crash to baseline reused dir JE.103000004 (#2010), AND
	//    (b) R1b: finish writing JE.103000099/unievent_info, AND
	//    (c) #2083: add normalboot-only Reboot.103000002 (must be dropped).
	appendedInfo := baselineInfo + `{"kick_datetime":"2026-12-17_12:05:00","proc":"com.new.reused","tag":"system_app_crash"}` + "\n"
	lateFlushedInfo := `{"event_id":"103000099","event_name":"Java Crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_12:06:00","proc":"com.late.flushed","tag":"system_app_crash"}` + "\n"
	normalInfo := `{"event_id":"103000002","event_name":"Boot Category"}` + "\n" +
		`{"kick_datetime":"2026-12-17_12:07:00","reboot_reason":"normalboot"}` + "\n"

	dev.mu.Lock()
	dev.files[path.Join(UnisocUniviewRoot, "JE.103000004/unievent_info")] = []byte(appendedInfo)
	dev.fileModTime[path.Join(UnisocUniviewRoot, "JE.103000004/unievent_info")] = t1
	dev.dirs[path.Join(UnisocUniviewRoot, "JE.103000099")] = []adb.DirEntry{
		{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: uint32(len(lateFlushedInfo))},
	}
	dev.files[path.Join(UnisocUniviewRoot, "JE.103000099/unievent_info")] = []byte(lateFlushedInfo)
	dev.fileModTime[path.Join(UnisocUniviewRoot, "JE.103000099/unievent_info")] = t1

	dev.dirs[UnisocUniviewRoot] = append(dev.dirs[UnisocUniviewRoot], adb.DirEntry{Name: "Reboot.103000002", Mode: posixTypeDir | 0o755})
	dev.dirs[path.Join(UnisocUniviewRoot, "Reboot.103000002")] = []adb.DirEntry{
		{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: uint32(len(normalInfo))},
	}
	dev.files[path.Join(UnisocUniviewRoot, "Reboot.103000002/unievent_info")] = []byte(normalInfo)
	dev.fileModTime[path.Join(UnisocUniviewRoot, "Reboot.103000002/unievent_info")] = t1
	dev.mu.Unlock()

	wm, err := col.FlushFinal(context.Background(), info)
	if err != nil {
		t.Fatalf("FlushFinal: %v", err)
	}
	if !wm.Complete || wm.FinalSeq != 2 || wm.OccurrenceCount != 2 {
		t.Fatalf("R1 regression: expected Complete=true & 2 occurrences (reused + late-flushed, excluding baseline & normalboot), got %+v", wm)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(occs) != 2 {
		t.Fatalf("expected 2 emitted UNISOC occurrences, got %d", len(occs))
	}
	if !strings.Contains(occs[0].GetIssueSignature(), "com.new.reused") || !strings.Contains(occs[1].GetIssueSignature(), "com.late.flushed") {
		t.Fatalf("unexpected signatures: %q | %q", occs[0].GetIssueSignature(), occs[1].GetIssueSignature())
	}
}

func TestTransientOfflineRecoveryVsPermanentLossMTKAndUNISOC(t *testing.T) {
	// 1. MTK transient offline during reboot recovers cleanly on next poll + FlushFinal (R4).
	offline := true
	devMTK := &fakeDeviceClient{
		props: map[string]string{"ro.soc.manufacturer": "MediaTek", "ro.build.display.id": "MTK-V1"},
		shellHook: func(cmd string) (adb.ShellResult, error) {
			if offline {
				return adb.ShellResult{}, errors.New("adb: device offline")
			}
			return adb.ShellResult{ExitCode: 1, Stderr: []byte("cat: No such file or directory")}, nil
		},
	}
	mc := NewMTKCollector(devMTK, nil, CollectorConfig{})
	infoMTK := engine.JobInfo{JobID: 7001, DeviceSerial: "MTK-R4"}
	var healths []agentv2.CollectorHealthStatus
	mc.SetEmitters(func(h *agentv2.CollectorHealthReport) {
		healths = append(healths, h.GetStatus())
	}, nil)

	// Start online for FreezeBaseline.
	offline = false
	if _, err := mc.FreezeBaseline(context.Background(), infoMTK); err != nil {
		t.Fatalf("FreezeBaseline: %v", err)
	}
	// Simulate reboot/offline during 4B pollOnce.
	offline = true
	if err := mc.pollOnce(context.Background(), infoMTK); err == nil {
		t.Fatalf("expected transient offline error during pollOnce")
	}
	// Device comes back online before FlushFinal -> MUST recover Complete=true, LastHealth=OK!
	offline = false
	wm, err := mc.FlushFinal(context.Background(), infoMTK)
	if err != nil {
		t.Fatalf("FlushFinal after recovery: %v", err)
	}
	if !wm.Complete || wm.LastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK {
		t.Fatalf("R4 regression (MTK): transient offline permanently poisoned watermark: %+v", wm)
	}

	// 2. UNISOC transient offline recovers cleanly on next poll + FlushFinal (R4).
	devUni := &fakeDeviceClient{
		props:   map[string]string{"ro.soc.manufacturer": "UNISOC"},
		dirs:    map[string][]adb.DirEntry{UnisocUniviewRoot: {}},
		listErr: map[string]error{},
	}
	uc := NewUNISOCCollector(devUni, nil, CollectorConfig{})
	infoUni := engine.JobInfo{JobID: 7002, DeviceSerial: "UNI-R4"}
	if _, err := uc.FreezeBaseline(context.Background(), infoUni); err != nil {
		t.Fatalf("UNISOC FreezeBaseline: %v", err)
	}
	devUni.mu.Lock()
	devUni.listErr[UnisocUniviewRoot] = errors.New("adb: device offline")
	devUni.shellHook = func(_ string) (adb.ShellResult, error) { return adb.ShellResult{}, errors.New("adb: device offline") }
	devUni.mu.Unlock()
	if err := uc.pollOnce(context.Background(), infoUni); err == nil {
		t.Fatalf("expected UNISOC transient offline error")
	}
	devUni.mu.Lock()
	delete(devUni.listErr, UnisocUniviewRoot)
	devUni.shellHook = nil
	devUni.mu.Unlock()
	wmUni, err := uc.FlushFinal(context.Background(), infoUni)
	if err != nil || !wmUni.Complete || wmUni.LastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_OK {
		t.Fatalf("R4 regression (UNISOC): transient offline permanently poisoned watermark: %+v (err=%v)", wmUni, err)
	}

	// 3. Contrast: permanent loss (exhausting maxPullAttemptsPerEntry=3) MUST stay Complete=false!
	devPermLoss := &fakeDeviceClient{
		props: map[string]string{"ro.soc.manufacturer": "MediaTek"},
		shellHook: func(cmd string) (adb.ShellResult, error) {
			if strings.Contains(cmd, MTKSystemAEERoot) {
				return adb.ShellResult{ExitCode: 0, Stdout: []byte("/data/aee_exp/db.99.KE,Kernel (KE),0,0,0,0,0,0,kernel,2026-12-17 12:00:00\n")}, nil
			}
			return adb.ShellResult{ExitCode: 1, Stderr: []byte("No such file or directory")}, nil
		},
		listErr: map[string]error{"/data/aee_exp/db.99.KE": errors.New("corrupt inode i/o error")},
	}
	mcLoss := NewMTKCollector(devPermLoss, nil, CollectorConfig{})
	// Freeze with empty history first (before db.99.KE arrives).
	mcLoss.seenLines = map[string]struct{}{}
	for i := 0; i < maxPullAttemptsPerEntry; i++ {
		_ = mcLoss.pollOnce(context.Background(), engine.JobInfo{JobID: 7003, DeviceSerial: "MTK-LOSS"})
	}
	// Even if a subsequent poll returns empty error (since db.99.KE hit max attempts), watermark MUST stay Complete=false!
	wmLoss, _ := mcLoss.FlushFinal(context.Background(), engine.JobInfo{JobID: 7003, DeviceSerial: "MTK-LOSS"})
	if wmLoss.Complete {
		t.Fatalf("permanentLoss violation: Complete=true after entry exhausted pull retries: %+v", wmLoss)
	}
}

func TestPlatformRoutingCollectorSurfacesProbeErrors(t *testing.T) {
	// N1: ProbeDeviceMetadata transport/permission error MUST NOT silently fall back to MTKCollector.
	dev := &fakeDeviceClient{
		propsErr: errors.New("adb: device offline"),
	}
	factory := NewPlatformCollectorFactory(RouterConfig{Device: dev})
	col := factory(engine.JobInfo{JobID: 8001, DeviceSerial: "UNI-OFFLINE"})
	if _, err := col.FreezeBaseline(context.Background(), engine.JobInfo{JobID: 8001, DeviceSerial: "UNI-OFFLINE"}); err == nil {
		t.Fatalf("N1 regression: FreezeBaseline swallowed ProbeDeviceMetadata error and misrouted device")
	}
}
