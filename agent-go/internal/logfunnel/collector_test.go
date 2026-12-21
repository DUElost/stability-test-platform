package logfunnel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strconv"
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
		return nil, &adb.ProtocolError{Service: "sync:LIST", Message: "does not exist", Cause: os.ErrNotExist}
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
		return adb.PullResult{}, &adb.ProtocolError{Service: "sync:RECV", Message: "does not exist", Cause: os.ErrNotExist}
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
	// Align with production adb.Client.Stat64 (sync.go:168,216,248) which returns os.ErrNotExist.
	return adb.FileStat{}, os.ErrNotExist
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

func TestErrorClassificationMatchesRealADBSentinelAndErrno(t *testing.T) {
	notFoundCases := []error{
		os.ErrNotExist,
		fmt.Errorf("wrapped: %w", os.ErrNotExist),
		&adb.ProtocolError{Service: "sync:LIST", Message: "does not exist", Cause: os.ErrNotExist},
		errors.New("file does not exist"),
		errors.New("adb protocol error (sync:STA2): remote stat errno=2"),
	}
	for _, err := range notFoundCases {
		if !isNotFoundError(err) {
			t.Fatalf("expected isNotFoundError(%v) == true", err)
		}
	}
	if isNotFoundError(errors.New("remote stat errno=20")) {
		t.Fatalf("errno=20 (ENOTDIR) must not false-match ENOENT")
	}

	permCases := []error{
		os.ErrPermission,
		fmt.Errorf("wrapped: %w", os.ErrPermission),
		&adb.ProtocolError{Service: "sync:STA2", Message: "remote stat errno=13"},
		&adb.ProtocolError{Service: "sync:STA2", Message: "remote stat errno=1"},
		errors.New("Permission denied"),
	}
	for _, err := range permCases {
		if !isPermissionDeniedError(err) {
			t.Fatalf("expected isPermissionDeniedError(%v) == true", err)
		}
		he := ClassifyIOError(err, "test_perm")
		if he.Status != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
			t.Fatalf("ClassifyIOError(%v) status=%v, want PERMISSION_DENIED", err, he.Status)
		}
	}
	for _, nonPerm := range []error{
		errors.New("remote stat errno=12"),
		errors.New("remote stat errno=130"),
		errors.New("remote stat errno=17"),
	} {
		if isPermissionDeniedError(nonPerm) {
			t.Fatalf("expected isPermissionDeniedError(%v) == false", nonPerm)
		}
	}
}

// loopbackADBServer implements a minimal real ADB 5037 smart-socket + sync wire server
// so production adb.Client error semantics (os.ErrNotExist, STA2 errno=2/13, LIST/RECV FAIL)
// are exercised end-to-end against UNISOCCollector without mock drift (R2-1).
type loopbackADBServer struct {
	ln           net.Listener
	mu           sync.Mutex
	dirs         map[string][]adb.DirEntry
	files        map[string][]byte
	fileModTime  map[string]time.Time
	statErrnos   map[string]uint32
	shellCalls   int
	closed       bool
	activeConns  map[net.Conn]struct{}
}

func startLoopbackADBServer(t *testing.T) *loopbackADBServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen loopback adb: %v", err)
	}
	s := &loopbackADBServer{
		ln:          ln,
		dirs:        map[string][]adb.DirEntry{},
		files:       map[string][]byte{},
		fileModTime: map[string]time.Time{},
		statErrnos:  map[string]uint32{},
		activeConns: map[net.Conn]struct{}{},
	}
	go s.acceptLoop()
	t.Cleanup(s.Close)
	return s
}

func (s *loopbackADBServer) Close() {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return
	}
	s.closed = true
	conns := make([]net.Conn, 0, len(s.activeConns))
	for c := range s.activeConns {
		conns = append(conns, c)
	}
	s.mu.Unlock()
	_ = s.ln.Close()
	for _, c := range conns {
		_ = c.Close()
	}
}

func (s *loopbackADBServer) acceptLoop() {
	for {
		conn, err := s.ln.Accept()
		if err != nil {
			return
		}
		s.mu.Lock()
		if s.closed {
			s.mu.Unlock()
			_ = conn.Close()
			return
		}
		s.activeConns[conn] = struct{}{}
		s.mu.Unlock()
		go func() {
			defer func() {
				s.mu.Lock()
				delete(s.activeConns, conn)
				s.mu.Unlock()
				_ = conn.Close()
			}()
			s.handleConn(conn)
		}()
	}
}

func readADBLenPrefixed(r io.Reader) (string, error) {
	var hexLen [4]byte
	if _, err := io.ReadFull(r, hexLen[:]); err != nil {
		return "", err
	}
	n, err := strconv.ParseInt(string(hexLen[:]), 16, 32)
	if err != nil || n < 0 {
		return "", fmt.Errorf("bad hex len %q", string(hexLen[:]))
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return "", err
	}
	return string(buf), nil
}

func writeADBSyncFail(w io.Writer, msg string) {
	var hdr [8]byte
	copy(hdr[:4], "FAIL")
	binary.LittleEndian.PutUint32(hdr[4:8], uint32(len(msg)))
	_, _ = w.Write(hdr[:])
	_, _ = w.Write([]byte(msg))
}

func (s *loopbackADBServer) handleConn(conn net.Conn) {
	req, err := readADBLenPrefixed(conn)
	if err != nil {
		return
	}
	if strings.HasPrefix(req, "host:transport:") {
		_, _ = conn.Write([]byte("OKAY"))
		req, err = readADBLenPrefixed(conn)
		if err != nil {
			return
		}
	}
	switch {
	case req == "sync:":
		_, _ = conn.Write([]byte("OKAY"))
		s.handleSync(conn)
	case strings.HasPrefix(req, "shell,v2:"):
		s.mu.Lock()
		s.shellCalls++
		s.mu.Unlock()
		_, _ = conn.Write([]byte("OKAY"))
		// Return empty stdout with exit=0.
		var frame [6]byte
		frame[0] = 3 // exit
		binary.LittleEndian.PutUint32(frame[1:5], 1)
		frame[5] = 0
		_, _ = conn.Write(frame[:])
	default:
		msg := "unsupported:" + req
		_, _ = fmt.Fprintf(conn, "FAIL%04x%s", len(msg), msg)
	}
}

func (s *loopbackADBServer) handleSync(conn net.Conn) {
	var hdr [8]byte
	for {
		if _, err := io.ReadFull(conn, hdr[:]); err != nil {
			return
		}
		id := string(hdr[:4])
		argLen := binary.LittleEndian.Uint32(hdr[4:8])
		if id == "QUIT" {
			return
		}
		arg := make([]byte, argLen)
		if argLen > 0 {
			if _, err := io.ReadFull(conn, arg); err != nil {
				return
			}
		}
		p := string(arg)
		switch id {
		case "STA2":
			s.mu.Lock()
			forcedErrno, hasForced := s.statErrnos[p]
			data, ok := s.files[p]
			mt := s.fileModTime[p]
			s.mu.Unlock()
			var resp [72]byte
			copy(resp[:4], "STA2")
			if hasForced {
				binary.LittleEndian.PutUint32(resp[4:8], forcedErrno)
			} else if !ok {
				binary.LittleEndian.PutUint32(resp[4:8], 2) // POSIX ENOENT -> os.ErrNotExist
			} else {
				if mt.IsZero() {
					mt = time.Unix(1797473000, 0)
				}
				binary.LittleEndian.PutUint32(resp[24:28], posixTypeReg|0o644)
				binary.LittleEndian.PutUint64(resp[40:48], uint64(len(data)))
				binary.LittleEndian.PutUint64(resp[56:64], uint64(mt.Unix()))
			}
			_, _ = conn.Write(resp[:])
		case "LIST":
			s.mu.Lock()
			entries, ok := s.dirs[p]
			s.mu.Unlock()
			if !ok {
				writeADBSyncFail(conn, "does not exist")
				return
			}
			for _, e := range entries {
				var dent [20]byte
				copy(dent[:4], "DENT")
				binary.LittleEndian.PutUint32(dent[4:8], e.Mode)
				binary.LittleEndian.PutUint32(dent[8:12], e.Size)
				binary.LittleEndian.PutUint32(dent[12:16], uint32(e.ModTime.Unix()))
				binary.LittleEndian.PutUint32(dent[16:20], uint32(len(e.Name)))
				_, _ = conn.Write(dent[:])
				_, _ = conn.Write([]byte(e.Name))
			}
			var done [20]byte
			copy(done[:4], "DONE")
			_, _ = conn.Write(done[:])
		case "RECV":
			s.mu.Lock()
			data, ok := s.files[p]
			s.mu.Unlock()
			if !ok {
				writeADBSyncFail(conn, "does not exist")
				return
			}
			if len(data) > 0 {
				var dh [8]byte
				copy(dh[:4], "DATA")
				binary.LittleEndian.PutUint32(dh[4:8], uint32(len(data)))
				_, _ = conn.Write(dh[:])
				_, _ = conn.Write(data)
			}
			var done [8]byte
			copy(done[:4], "DONE")
			_, _ = conn.Write(done[:])
		}
	}
}

func TestUNISOCCollectorRealADBClientTCP5037SyncInterop(t *testing.T) {
	srv := startLoopbackADBServer(t)
	realClient, err := adb.NewClient(srv.ln.Addr().String())
	if err != nil {
		t.Fatalf("adb.NewClient: %v", err)
	}
	realClient.DialTimeout = 2 * time.Second
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}

	col := NewUNISOCCollector(realClient, spool, CollectorConfig{PollInterval: 20 * time.Millisecond})
	col.SetBuildVersion("P532AA-16-V170")
	info := engine.JobInfo{
		PlanRunID: 901, RootPlanRunID: 901, JobID: 9011,
		HostID: "h-uni-adb", DeviceSerial: "UNI-REAL-ADB", ExecutionEpoch: 1, LeaseFencingToken: 41,
	}

	var mu sync.Mutex
	var occs []*agentv2.LogOccurrenceSummary
	var healths []*agentv2.CollectorHealthReport
	col.SetEmitters(
		func(h *agentv2.CollectorHealthReport) {
			mu.Lock()
			healths = append(healths, h)
			mu.Unlock()
		},
		func(o *agentv2.LogOccurrenceSummary) {
			mu.Lock()
			occs = append(occs, o)
			mu.Unlock()
		},
	)

	// 1. Missing root on FreezeBaseline: LIST returns FAIL("does not exist") -> os.ErrNotExist.
	//    Must return cleanly WITHOUT triggering unnecessary shell fallback!
	if _, err := col.FreezeBaseline(context.Background(), info); err != nil {
		t.Fatalf("FreezeBaseline on missing root via real adb.Client: %v", err)
	}
	srv.mu.Lock()
	shellsAfterMissingRoot := srv.shellCalls
	srv.mu.Unlock()
	if shellsAfterMissingRoot != 0 {
		t.Fatalf("R2-1 regression: listUniviewDirs fell back to shell (%d calls) instead of honoring os.ErrNotExist", shellsAfterMissingRoot)
	}

	// 2. R2-1a: Write-in-progress dir JE.103000002 (no unievent_info -> STA2 errno=2 -> os.ErrNotExist).
	//    Must NOT report COLLECTOR_HEALTH_ERROR and must stay retryable!
	srv.mu.Lock()
	srv.dirs[UnisocUniviewRoot] = []adb.DirEntry{
		{Name: "JE.103000002", Mode: posixTypeDir | 0o755},
	}
	srv.dirs[path.Join(UnisocUniviewRoot, "JE.103000002")] = []adb.DirEntry{}
	srv.mu.Unlock()

	if err := col.pollOnce(context.Background(), info); err != nil {
		t.Fatalf("R2-1a regression: write-in-progress dir with real os.ErrNotExist failed pollOnce: %v", err)
	}

	// 3. R2-1b + N8: Now flush JE.103000002/unievent_info (with DUPLICATE identical crash lines for N8)
	//    AND add legacy JE.103000008 using ONLY unievent_info.json (primary unievent_info returns os.ErrNotExist)!
	dupInfo := `{"event_id":"103000002","event_name":"Java Crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_15:00:00","proc":"com.dup.app","tag":"system_app_crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_15:00:00","proc":"com.dup.app","tag":"system_app_crash"}` + "\n"
	legacyJSON := `{"event_id":"103000008","event_name":"Native Crash"}` + "\n" +
		`{"kick_datetime":"2026-12-17_15:01:00","proc":"com.legacy.json","tag":"system_app_native_crash"}` + "\n"

	srv.mu.Lock()
	srv.dirs[UnisocUniviewRoot] = []adb.DirEntry{
		{Name: "JE.103000002", Mode: posixTypeDir | 0o755},
		{Name: "JE.103000008", Mode: posixTypeDir | 0o755},
	}
	srv.dirs[path.Join(UnisocUniviewRoot, "JE.103000002")] = []adb.DirEntry{
		{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: uint32(len(dupInfo))},
	}
	srv.files[path.Join(UnisocUniviewRoot, "JE.103000002/unievent_info")] = []byte(dupInfo)
	srv.dirs[path.Join(UnisocUniviewRoot, "JE.103000008")] = []adb.DirEntry{
		{Name: "unievent_info.json", Mode: posixTypeReg | 0o644, Size: uint32(len(legacyJSON))},
	}
	srv.files[path.Join(UnisocUniviewRoot, "JE.103000008/unievent_info.json")] = []byte(legacyJSON)
	srv.mu.Unlock()

	wm, err := col.FlushFinal(context.Background(), info)
	if err != nil {
		t.Fatalf("R2-1b regression: FlushFinal failed with real adb.Client: %v", err)
	}
	if !wm.Complete || wm.OccurrenceCount != 2 || wm.FinalSeq != 2 {
		t.Fatalf("R2-1b/N8 regression: expected Complete=true & 2 unique occurrences (1 deduped + 1 legacy .json), got %+v", wm)
	}
	mu.Lock()
	gotOccs := append([]*agentv2.LogOccurrenceSummary(nil), occs...)
	mu.Unlock()
	if len(gotOccs) != 2 {
		t.Fatalf("expected 2 emitted occurrences, got %d", len(gotOccs))
	}
	if !strings.Contains(gotOccs[0].GetIssueSignature(), "com.dup.app") ||
		!strings.Contains(gotOccs[1].GetIssueSignature(), "com.legacy.json") {
		t.Fatalf("unexpected signatures: %q | %q", gotOccs[0].GetIssueSignature(), gotOccs[1].GetIssueSignature())
	}

	// 4. R2-1c: STA2 returning POSIX errno=13 ("remote stat errno=13") MUST classify as PERMISSION_DENIED!
	srv.mu.Lock()
	srv.dirs[UnisocUniviewRoot] = append(srv.dirs[UnisocUniviewRoot], adb.DirEntry{Name: "JE.103000013", Mode: posixTypeDir | 0o755})
	srv.statErrnos[path.Join(UnisocUniviewRoot, "JE.103000013/unievent_info")] = 13 // EACCES
	srv.mu.Unlock()

	err = col.pollOnce(context.Background(), info)
	if err == nil {
		t.Fatalf("expected permission error on STA2 errno=13")
	}
	if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
		t.Fatalf("R2-1c regression: STA2 errno=13 status=%v, want COLLECTOR_HEALTH_PERMISSION_DENIED (err=%v)", got, err)
	}
	mu.Lock()
	lastH := healths[len(healths)-1].GetStatus()
	mu.Unlock()
	if lastH != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
		t.Fatalf("expected emitted health COLLECTOR_HEALTH_PERMISSION_DENIED, got %v", lastH)
	}
}
