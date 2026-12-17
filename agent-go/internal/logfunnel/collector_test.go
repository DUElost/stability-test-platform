package logfunnel

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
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
	shellHook   func(cmd string) (adb.ShellResult, error)
	dirs        map[string][]adb.DirEntry
	listErr     map[string]error
	files       map[string][]byte
	pullErr     map[string]error
	pulledPaths []string
}

func (f *fakeDeviceClient) ShellV2(_ context.Context, _, command string, _ adb.ShellOptions) (adb.ShellResult, error) {
	f.mu.Lock()
	hook := f.shellHook
	props := make(map[string]string, len(f.props))
	for k, v := range f.props {
		props[k] = v
	}
	f.mu.Unlock()

	if strings.Contains(command, "getprop ro.soc.manufacturer") {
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
		return adb.FileStat{Mode: posixTypeReg | 0o644, Size: uint64(len(data))}, nil
	}
	if _, ok := f.dirs[strings.TrimRight(remotePath, "/")]; ok {
		return adb.FileStat{Mode: posixTypeDir | 0o755}, nil
	}
	return adb.FileStat{}, errors.New("no such file or directory")
}

func TestMTKCollectorBaselineFreezePullParseAndFlushFinal(t *testing.T) {
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}

	preLine := "/data/aee_exp/db.00.OLD_JE,Java (JE),0,0,0,0,0,0,com.old.app,2026-12-16 09:00:00"
	postLine1 := "/data/aee_exp/db.01.NEW_JE,Java (JE),0,0,0,0,0,0,com.demo.camera,2026-12-17 12:00:01"
	postLine2 := "/data/vendor/aee_exp/db.02.KE,Kernel (KE),0,0,0,0,0,0,kernel,2026-12-17 12:00:05"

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
			"/data/aee_exp/db.01.NEW_JE": {
				{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: 64},
				{Name: "evil_link", Mode: posixTypeLink | 0o777, Size: 10}, // MUST be skipped!
			},
			"/data/vendor/aee_exp/db.02.KE": {
				{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: 64},
			},
		},
		files: map[string][]byte{
			"/data/aee_exp/db.01.NEW_JE/ZZ_INTERNAL":   []byte("Java (JE),0,0,0,0,0,0,com.demo.camera:bg"),
			"/data/vendor/aee_exp/db.02.KE/ZZ_INTERNAL": []byte("Kernel (KE),0,0,0,0,0,0,KE at 0xffffff"),
		},
	}

	factory := NewPlatformCollectorFactory(RouterConfig{
		Device: dev,
		Spool:  spool,
		Collector: CollectorConfig{
			PollInterval:   25 * time.Millisecond,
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
	var healths []*agentv2.CollectorHealthReport
	emitHealth := func(r *agentv2.CollectorHealthReport) {
		evMu.Lock()
		healths = append(healths, r)
		evMu.Unlock()
	}
	emitOcc := func(o *agentv2.LogOccurrenceSummary) {
		// Verify spool entry ALREADY exists BEFORE occurrence is emitted!
		if _, err := spool.Lookup(o.GetOccurrenceKey()); err != nil {
			t.Errorf("spool entry missing when LogOccurrenceSummary emitted: %v", err)
		}
		evMu.Lock()
		occs = append(occs, o)
		evMu.Unlock()
	}
	if aware, ok := col.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(emitHealth, emitOcc)
	}

	// 1. Freeze baseline with preLine already present.
	frozenAt, err := col.FreezeBaseline(context.Background(), info)
	if err != nil || frozenAt <= 0 {
		t.Fatalf("FreezeBaseline failed: frozenAt=%d err=%v", frozenAt, err)
	}

	// 2. Append postLine1 during Stage 4B Run.
	histMu.Lock()
	sysHistory += postLine1 + "\n"
	histMu.Unlock()

	runCtx, cancelRun := context.WithCancel(context.Background())
	runDone := make(chan error, 1)
	go func() {
		runDone <- col.Run(runCtx, info, emitHealth, emitOcc)
	}()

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

	// 3. Append trailing vendor KE crash AFTER Run stopped -> MUST be drained by Stage 5B FlushFinal!
	histMu.Lock()
	venHistory += postLine2 + "\n"
	histMu.Unlock()

	wm, err := col.FlushFinal(context.Background(), info)
	if err != nil {
		t.Fatalf("FlushFinal error: %v", err)
	}
	if !wm.Complete || wm.FinalSeq != 2 || wm.OccurrenceCount != 2 {
		t.Fatalf("unexpected watermark: %+v", wm)
	}

	evMu.Lock()
	defer evMu.Unlock()
	if len(occs) != 2 {
		t.Fatalf("expected exactly 2 post-baseline occurrences (pre-baseline excluded), got %d", len(occs))
	}
	if occs[0].GetEventDirName() != "db.01.NEW_JE" || occs[0].GetStreamSeq() != 1 || occs[0].GetBuildVersion() != "MLD-NX2-16-261208V150" || occs[0].GetRiskLevel() != agentv2.RiskLevel_RISK_LEVEL_B {
		t.Fatalf("unexpected occ[0]: %+v", occs[0])
	}
	if occs[1].GetEventDirName() != "db.02.KE" || occs[1].GetStreamSeq() != 2 || occs[1].GetRiskLevel() != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("unexpected occ[1]: %+v", occs[1])
	}
	// Verify pre-baseline dir was NEVER pulled, and symlink evil_link was NEVER pulled!
	dev.mu.Lock()
	for _, p := range dev.pulledPaths {
		if strings.Contains(p, "db.00.OLD_JE") {
			t.Fatalf("pre-baseline dump %s was pulled (#3936 violation)", p)
		}
		if strings.Contains(p, "evil_link") {
			t.Fatalf("symlink %s was pulled!", p)
		}
	}
	dev.mu.Unlock()
	if len(healths) == 0 {
		t.Fatalf("expected CollectorHealthReport events")
	}
}

func TestMTKCollectorPermissionDeniedExplicitHealthError(t *testing.T) {
	dev := &fakeDeviceClient{
		props: map[string]string{"ro.soc.manufacturer": "MediaTek"},
		shellHook: func(_ string) (adb.ShellResult, error) {
			return adb.ShellResult{ExitCode: 1, Stderr: []byte("cat: /data/aee_exp/db_history: Permission denied")}, nil
		},
	}
	mc := NewMTKCollector(dev, nil, CollectorConfig{})
	info := engine.JobInfo{JobID: 5002, DeviceSerial: "MTK-PERM"}
	_, err := mc.FreezeBaseline(context.Background(), info)
	if err == nil {
		t.Fatalf("expected permission denied error from FreezeBaseline")
	}
	if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_PERMISSION_DENIED {
		t.Fatalf("#3786 regression: HealthStatusFromError=%v, want COLLECTOR_HEALTH_PERMISSION_DENIED", got)
	}
}

func TestUNISOCCollectorBaselineFreezeDropsNormalbootAndEmitsAnomalies(t *testing.T) {
	spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}

	dev := &fakeDeviceClient{
		props: map[string]string{
			"ro.soc.manufacturer": "UNISOC",
			"ro.board.platform":   "ums9632",
			"ro.build.display.id": "P532AA-16-V160",
		},
		dirs: map[string][]adb.DirEntry{
			UnisocUniviewRoot: {
				{Name: "JE.100000001", Mode: posixTypeDir | 0o755}, // pre-baseline -> MUST ignore
			},
			path.Join(UnisocUniviewRoot, "Reboot.103000002"): {
				{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: 120},
			},
			path.Join(UnisocUniviewRoot, "JE.103000004"): {
				{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: 200},
			},
			path.Join(UnisocUniviewRoot, "Reboot.103000009"): {
				{Name: "unievent_info", Mode: posixTypeReg | 0o644, Size: 200},
			},
		},
		files: map[string][]byte{
			path.Join(UnisocUniviewRoot, "Reboot.103000002/unievent_info"): []byte(
				`{"event_id":"103000002","event_name":"Boot Category"}` + "\n" +
					`{"kick_datetime":"2026-12-17_12:00:00","reboot_reason":"normalboot"}` + "\n",
			),
			path.Join(UnisocUniviewRoot, "JE.103000004/unievent_info"): []byte(
				`{"sn":"UNI-01","software_version":"P532AA-16-V160"}` + "\n" +
					`{"event_id":"103000004","event_name":"Java Crash"}` + "\n" +
					`{"kick_datetime":"2026-12-17_12:01:00","proc":"com.unisoc.demo","tag":"system_app_crash"}` + "\n",
			),
			path.Join(UnisocUniviewRoot, "Reboot.103000009/unievent_info"): []byte(
				`{"event_id":"103000009","event_name":"Boot Category"}` + "\n" +
					`{"kick_datetime":"2026-12-17_12:02:00","reboot_reason":"ap_watchdog","reboot_reason":"reboot due to sysdump finish"}` + "\n",
			),
		},
	}

	factory := NewPlatformCollectorFactory(RouterConfig{
		Device:    dev,
		Spool:     spool,
		Collector: CollectorConfig{PollInterval: 20 * time.Millisecond},
	})
	info := engine.JobInfo{PlanRunID: 600, RootPlanRunID: 600, JobID: 6001, HostID: "h-uni", DeviceSerial: "UNI-01", ExecutionEpoch: 1, LeaseFencingToken: 22}
	col := factory(info)

	var mu sync.Mutex
	var occs []*agentv2.LogOccurrenceSummary
	if aware, ok := col.(engine.CollectorEmitterAware); ok {
		aware.SetEmitters(nil, func(o *agentv2.LogOccurrenceSummary) {
			mu.Lock()
			occs = append(occs, o)
			mu.Unlock()
		})
	}

	if _, err := col.FreezeBaseline(context.Background(), info); err != nil {
		t.Fatalf("FreezeBaseline: %v", err)
	}

	// Add 1 normalboot dir + 2 real anomaly dirs post-baseline.
	dev.mu.Lock()
	dev.dirs[UnisocUniviewRoot] = append(dev.dirs[UnisocUniviewRoot],
		adb.DirEntry{Name: "Reboot.103000002", Mode: posixTypeDir | 0o755},
		adb.DirEntry{Name: "JE.103000004", Mode: posixTypeDir | 0o755},
		adb.DirEntry{Name: "Reboot.103000009", Mode: posixTypeDir | 0o755},
	)
	dev.mu.Unlock()

	wm, err := col.FlushFinal(context.Background(), info)
	if err != nil {
		t.Fatalf("FlushFinal: %v", err)
	}
	if !wm.Complete || wm.FinalSeq != 2 || wm.OccurrenceCount != 2 {
		t.Fatalf("unexpected UNISOC watermark: %+v", wm)
	}
	if spool.Len() != 2 {
		t.Fatalf("expected 2 spooled entries (normalboot discarded), got %d", spool.Len())
	}
	// Verify normalboot local dir was cleaned up on disk.
	normKey := ComputeOccurrenceKey(agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC, "UNI-01", "Reboot.103000002")
	normDir, _ := spool.OccurrenceDir(6001, normKey)
	if _, err := os.Stat(normDir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected dropped normalboot dir %s to be removed, stat err=%v", normDir, err)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(occs) != 2 {
		t.Fatalf("expected 2 emitted UNISOC anomalies, got %d", len(occs))
	}
	if occs[0].GetPlatform() != agentv2.DevicePlatform_DEVICE_PLATFORM_UNISOC || occs[1].GetRiskLevel() != agentv2.RiskLevel_RISK_LEVEL_S {
		t.Fatalf("unexpected UNISOC occurrences: %+v | %+v", occs[0], occs[1])
	}
}
