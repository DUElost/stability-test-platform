package logfunnel

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/DUElost/stability-test-platform/agent-go/internal/adb"
	"github.com/DUElost/stability-test-platform/agent-go/internal/engine"
	agentv2 "github.com/DUElost/stability-test-platform/agent-go/internal/proto/v2"
)

func listRelativeEntries(t *testing.T, root string) []string {
	t.Helper()
	var out []string
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, wErr error) error {
		if wErr != nil {
			return wErr
		}
		if p == root {
			return nil
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return err
		}
		if rel == spoolIndexFilename {
			return nil
		}
		out = append(out, filepath.ToSlash(rel))
		return nil
	})
	if err != nil {
		t.Fatalf("WalkDir(%s): %v", root, err)
	}
	return out
}

func makeMultiOccurrenceUniviewInfo(count int) string {
	var b strings.Builder
	b.WriteString(`{"sn":"UNI-U3","software_version":"P532AA-V190"}` + "\n")
	b.WriteString(`{"event_id":"103000004","event_name":"Java Crash"}` + "\n")
	for i := 1; i <= count; i++ {
		fmt.Fprintf(
			&b,
			`{"kick_datetime":"2026-12-28_10:00:0%d","proc":"com.demo.app%d","tag":"system_app_crash"}`+"\n",
			i, i,
		)
	}
	return b.String()
}

func TestBoundedReadsPreventOOM(t *testing.T) {
	t.Run("readFileBounded rejects oversized real stream", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), "stream.txt")
		if err := os.WriteFile(p, bytes.Repeat([]byte("a"), 128), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := readFileBounded(p, 64); !errors.Is(err, ErrFileTooLarge) {
			t.Fatalf("expected ErrFileTooLarge, got %v", err)
		}
		data, err := readFileBounded(p, 128)
		if err != nil || len(data) != 128 {
			t.Fatalf("expected exact-limit read to succeed, len=%d err=%v", len(data), err)
		}
	})

	t.Run("MTK ZZ_INTERNAL oversized skips to __exp_main.txt fallback", func(t *testing.T) {
		dir := t.TempDir()
		zz := append([]byte("Java (JE),1,2,3,4,5,6,com.oversized.zz,"), bytes.Repeat([]byte("x"), int(maxMTKZZInternalBytes))...)
		if err := os.WriteFile(filepath.Join(dir, "ZZ_INTERNAL"), zz, 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "__exp_main.txt"), []byte("Defect Class: ANR\nProcess: com.safe.fallback\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		meta := ParseMTKEventDir(dir)
		if meta.PackageName != "com.safe.fallback" || meta.EventSubtype != "ANR" {
			t.Fatalf("expected oversized ZZ_INTERNAL to be skipped safely and fall back to __exp_main.txt, got %+v", meta)
		}
	})

	t.Run("MTK __exp_main.txt oversized ignored safely", func(t *testing.T) {
		dir := t.TempDir()
		exp := append([]byte("Defect Class: ANR\nProcess: com.oversized.exp\n"), bytes.Repeat([]byte("y"), int(maxMTKExpMainBytes))...)
		if err := os.WriteFile(filepath.Join(dir, "__exp_main.txt"), exp, 0o600); err != nil {
			t.Fatal(err)
		}
		meta := ParseMTKEventDir(dir)
		if meta.PackageName != "" || meta.EventSubtype != "" {
			t.Fatalf("expected oversized __exp_main.txt to be rejected safely, got %+v", meta)
		}
	})

	t.Run("UNISOC unievent_info oversized rejected in both readLocalUniviewInfo and parser", func(t *testing.T) {
		dir := t.TempDir()
		big := append(
			[]byte(`{"event_id":"103000004","event_name":"Java Crash"}`+"\n"+`{"kick_datetime":"2026-12-28_10:00:01","proc":"com.big.uni"}`+"\n"),
			bytes.Repeat([]byte(" "), int(maxBaselineInfoBytes))...,
		)
		if err := os.WriteFile(filepath.Join(dir, UniviewInfoFilename), big, 0o600); err != nil {
			t.Fatal(err)
		}
		// Place a valid legacy file alongside to prove oversized primary does NOT silently fall back.
		legacy := `{"event_id":"103000004","event_name":"Java Crash"}` + "\n" +
			`{"kick_datetime":"2026-12-28_09:00:01","proc":"com.stale.legacy"}` + "\n"
		if err := os.WriteFile(filepath.Join(dir, UniviewInfoLegacyFilename), []byte(legacy), 0o600); err != nil {
			t.Fatal(err)
		}

		if _, err := readLocalUniviewInfo(dir); !errors.Is(err, ErrFileTooLarge) {
			t.Fatalf("readLocalUniviewInfo: expected ErrFileTooLarge, got %v", err)
		}
		res := ParseUnisocEventDirOccurrences(dir, "JE.103000004")
		if res.State != UnisocParseIncomplete || len(res.Occurrences) != 0 {
			t.Fatalf("ParseUnisocEventDirOccurrences: expected Incomplete on oversized primary, got %+v", res)
		}
	})

	t.Run("UNISOC legacy unievent_info.json oversized rejected", func(t *testing.T) {
		dir := t.TempDir()
		big := append(
			[]byte(`{"event_id":"103000004","event_name":"Java Crash"}`+"\n"+`{"kick_datetime":"2026-12-28_10:00:01","proc":"com.big.legacy"}`+"\n"),
			bytes.Repeat([]byte(" "), int(maxBaselineInfoBytes))...,
		)
		if err := os.WriteFile(filepath.Join(dir, UniviewInfoLegacyFilename), big, 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := readLocalUniviewInfo(dir); !errors.Is(err, ErrFileTooLarge) {
			t.Fatalf("readLocalUniviewInfo(legacy): expected ErrFileTooLarge, got %v", err)
		}
		res := ParseUnisocEventDirOccurrences(dir, "JE.103000004")
		if res.State != UnisocParseIncomplete {
			t.Fatalf("ParseUnisocEventDirOccurrences(legacy): expected Incomplete, got %+v", res)
		}
	})

	t.Run("SpoolManager rejects oversized spool_index.json", func(t *testing.T) {
		root := filepath.Join(t.TempDir(), "spool")
		if err := os.MkdirAll(root, 0o700); err != nil {
			t.Fatal(err)
		}
		idxPath := filepath.Join(root, spoolIndexFilename)
		f, err := os.Create(idxPath)
		if err != nil {
			t.Fatal(err)
		}
		if err := f.Truncate(maxSpoolIndexBytes + 1); err != nil {
			_ = f.Close()
			t.Fatal(err)
		}
		if err := f.Close(); err != nil {
			t.Fatal(err)
		}
		if _, err := OpenSpool(root, time.Hour); !errors.Is(err, ErrFileTooLarge) {
			t.Fatalf("OpenSpool: expected ErrFileTooLarge on oversized spool_index.json, got %v", err)
		}
	})
}

func TestUNISOCMultiOccurrenceHardlinkSharingAndInodeDedup(t *testing.T) {
	now := time.Date(2026, 12, 28, 10, 0, 0, 0, time.UTC)
	spoolRoot := filepath.Join(t.TempDir(), "spool")
	spool, err := OpenSpool(spoolRoot, 24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	spool.clock = func() time.Time { return now }

	infoText := makeMultiOccurrenceUniviewInfo(5)
	payload := bytes.Repeat([]byte("D"), 1024)
	singleDirBytes := int64(len(infoText) + len(payload))
	// Strictly smaller than 2x singleDirBytes so copying or non-dedup accounting triggers storage_full.
	spool.SetMaxBytes(singleDirBytes + 128)

	dirName := "JE.103000004"
	remoteDir := path.Join(UnisocUniviewRoot, dirName)
	dev := &fakeDeviceClient{
		props: map[string]string{"ro.soc.manufacturer": "UNISOC"},
		dirs: map[string][]adb.DirEntry{
			UnisocUniviewRoot: {{Name: dirName, Mode: posixTypeDir | 0o755}},
			remoteDir: {
				{Name: UniviewInfoFilename, Mode: posixTypeReg | 0o644, Size: uint32(len(infoText))},
				{Name: "dump.bin", Mode: posixTypeReg | 0o644, Size: uint32(len(payload))},
			},
		},
		files: map[string][]byte{
			path.Join(remoteDir, UniviewInfoFilename): []byte(infoText),
			path.Join(remoteDir, "dump.bin"):          payload,
		},
		fileModTime: map[string]time.Time{
			path.Join(remoteDir, UniviewInfoFilename): now,
		},
	}

	// Settle is disabled (-1) here to keep this single-tick hardlink/inode-dedup quota test orthogonal (#4707 v1.2 §5).
	col := NewUNISOCCollector(dev, spool, CollectorConfig{ArchiveSettleWindow: -1, Clock: func() time.Time { return now }})
	job := engine.JobInfo{JobID: 46971, PlanRunID: 1, RootPlanRunID: 1, HostID: "h-u3", DeviceSerial: "UNI-HL-01", ExecutionEpoch: 1, LeaseFencingToken: 1}
	var occKeys []string
	col.SetEmitters(nil, func(o *agentv2.LogOccurrenceSummary) {
		occKeys = append(occKeys, o.GetOccurrenceKey())
	})

	if err := col.pollOnce(context.Background(), job); err != nil {
		t.Fatalf("pollOnce with 5 hardlinked occurrences failed: %v", err)
	}
	if len(occKeys) != 5 || spool.Len() != 5 {
		t.Fatalf("expected 5 emitted & spooled occurrences, got emitted=%d spool=%d", len(occKeys), spool.Len())
	}
	if got := spool.UsedBytes(); got != singleDirBytes {
		t.Fatalf("expected (dev, ino) deduped UsedBytes=%d (1x), got %d", singleDirBytes, got)
	}

	// Verify all 5 occurrences share the exact same underlying inode for dump.bin.
	var refInode fileInodeKey
	var dirs []string
	for i, key := range occKeys {
		ent, err := spool.Lookup(key)
		if err != nil {
			t.Fatalf("Lookup(%d): %v", i, err)
		}
		dirs = append(dirs, ent.LocalDir)
		fi, err := os.Stat(filepath.Join(ent.LocalDir, "dump.bin"))
		if err != nil {
			t.Fatalf("Stat dump.bin %d: %v", i, err)
		}
		ik, ok := regularFileInodeKey(fi)
		if !ok {
			t.Fatalf("expected unix inode key for regular file")
		}
		if i == 0 {
			refInode = ik
		} else if ik != refInode {
			t.Fatalf("occurrence %d dump.bin inode %+v != %+v (expected hardlink sharing)", i, ik, refInode)
		}
	}

	// Prune only occurrence 0 after verification + expiry: physical bytes MUST NOT drop yet!
	if err := spool.MarkVerifiedRemote(occKeys[0], "runs/1/occ0.tar.zst", strings.Repeat("a", 64)); err != nil {
		t.Fatal(err)
	}
	pruned, skipped, err := spool.PruneExpired(now.Add(48 * time.Hour))
	if err != nil || pruned != 1 || skipped != 4 {
		t.Fatalf("first prune: pruned=%d skipped=%d err=%v (want 1, 4, nil)", pruned, skipped, err)
	}
	if got := spool.UsedBytes(); got != singleDirBytes {
		t.Fatalf("UsedBytes dropped prematurely while 4 hardlinks still remain: got %d, want %d", got, singleDirBytes)
	}
	for i := 1; i < len(dirs); i++ {
		b, err := os.ReadFile(filepath.Join(dirs[i], "dump.bin"))
		if err != nil || !bytes.Equal(b, payload) {
			t.Fatalf("remaining occurrence %d corrupted after pruning occurrence 0: len=%d err=%v", i, len(b), err)
		}
	}

	// Reopen from disk to prove rebuilt accounting also deduplicates by (dev, ino).
	reloaded, err := OpenSpool(spoolRoot, 24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if got := reloaded.UsedBytes(); got != singleDirBytes {
		t.Fatalf("reopened SpoolManager UsedBytes=%d, want %d (deduped 1x)", got, singleDirBytes)
	}

	// Prune remaining 4 verified occurrences: bytes MUST now release to 0.
	for _, key := range occKeys[1:] {
		if err := reloaded.MarkVerifiedRemote(key, "runs/1/"+key+".tar.zst", strings.Repeat("b", 64)); err != nil {
			t.Fatal(err)
		}
	}
	pruned, skipped, err = reloaded.PruneExpired(now.Add(48 * time.Hour))
	if err != nil || pruned != 4 || skipped != 0 {
		t.Fatalf("final prune: pruned=%d skipped=%d err=%v (want 4, 0, nil)", pruned, skipped, err)
	}
	if got := reloaded.UsedBytes(); got != 0 || reloaded.Len() != 0 {
		t.Fatalf("expected UsedBytes=0 Len=0 after all refs pruned, got used=%d len=%d", got, reloaded.Len())
	}
}

func TestUNISOCMultiOccurrenceCopyFallbackPartialQuotaRejection(t *testing.T) {
	origLink := hardlinkFile
	hardlinkFile = func(_, _ string) error { return syscall.EXDEV }
	t.Cleanup(func() { hardlinkFile = origLink })

	now := time.Date(2026, 12, 28, 11, 0, 0, 0, time.UTC)
	spoolRoot := filepath.Join(t.TempDir(), "spool")
	spool, err := OpenSpool(spoolRoot, 24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	spool.clock = func() time.Time { return now }

	infoText := makeMultiOccurrenceUniviewInfo(5)
	payload := bytes.Repeat([]byte("C"), 1024)
	singleDirBytes := int64(len(infoText) + len(payload))
	// Fits exactly 2 copied occurrences; 3rd copy MUST hit storage_full and roll back ONLY #3.
	spool.SetMaxBytes(2*singleDirBytes + singleDirSizeHalf(singleDirBytes))

	dirName := "JE.103000005"
	remoteDir := path.Join(UnisocUniviewRoot, dirName)
	dev := &fakeDeviceClient{
		props: map[string]string{"ro.soc.manufacturer": "UNISOC"},
		dirs: map[string][]adb.DirEntry{
			UnisocUniviewRoot: {{Name: dirName, Mode: posixTypeDir | 0o755}},
			remoteDir: {
				{Name: UniviewInfoFilename, Mode: posixTypeReg | 0o644, Size: uint32(len(infoText))},
				{Name: "dump.bin", Mode: posixTypeReg | 0o644, Size: uint32(len(payload))},
			},
		},
		files: map[string][]byte{
			path.Join(remoteDir, UniviewInfoFilename): []byte(infoText),
			path.Join(remoteDir, "dump.bin"):          payload,
		},
		fileModTime: map[string]time.Time{
			path.Join(remoteDir, UniviewInfoFilename): now,
		},
	}

	// Settle is disabled (-1) here to keep this single-tick copy-fallback quota rejection test orthogonal (#4707 v1.2 §5).
	col := NewUNISOCCollector(dev, spool, CollectorConfig{ArchiveSettleWindow: -1, Clock: func() time.Time { return now }})
	job := engine.JobInfo{JobID: 46972, PlanRunID: 2, RootPlanRunID: 2, HostID: "h-u3", DeviceSerial: "UNI-FB-01", ExecutionEpoch: 1, LeaseFencingToken: 1}
	var mu sync.Mutex
	var occKeys []string
	var healthStatuses []agentv2.CollectorHealthStatus
	col.SetEmitters(
		func(h *agentv2.CollectorHealthReport) {
			mu.Lock()
			healthStatuses = append(healthStatuses, h.GetStatus())
			mu.Unlock()
		},
		func(o *agentv2.LogOccurrenceSummary) {
			mu.Lock()
			occKeys = append(occKeys, o.GetOccurrenceKey())
			mu.Unlock()
		},
	)

	err = col.pollOnce(context.Background(), job)
	if err == nil {
		t.Fatalf("expected storage_full error on 3rd copied occurrence")
	}
	if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
		t.Fatalf("expected COLLECTOR_HEALTH_STORAGE_FULL, got %v (err=%v)", got, err)
	}
	if len(occKeys) != 2 || spool.Len() != 2 {
		t.Fatalf("expected 2 registered occurrences kept intact, got emitted=%d spool=%d", len(occKeys), spool.Len())
	}
	if got := spool.UsedBytes(); got != 2*singleDirBytes {
		t.Fatalf("expected UsedBytes=%d (2 copies), got %d", 2*singleDirBytes, got)
	}

	// Ensure occurrences 1..2 remain intact on disk.
	for i, key := range occKeys {
		ent, err := spool.Lookup(key)
		if err != nil {
			t.Fatalf("registered occurrence %d missing: %v", i, err)
		}
		if b, err := os.ReadFile(filepath.Join(ent.LocalDir, "dump.bin")); err != nil || !bytes.Equal(b, payload) {
			t.Fatalf("registered occurrence %d dump.bin corrupted: len=%d err=%v", i, len(b), err)
		}
	}

	// Ensure ONLY the 2 registered occurrence dirs exist under spoolRoot (no 3rd dir, no temp dirs).
	jobDir := filepath.Join(spoolRoot, fmt.Sprintf("job_%d", job.JobID))
	entries, err := os.ReadDir(jobDir)
	if err != nil {
		t.Fatalf("ReadDir(%s): %v", jobDir, err)
	}
	if len(entries) != 2 {
		var names []string
		for _, e := range entries {
			names = append(names, e.Name())
		}
		t.Fatalf("orphan directory leaked under %s: got %v (want exactly 2 registered dirs)", jobDir, names)
	}
	rootEntries, err := os.ReadDir(spoolRoot)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range rootEntries {
		if strings.HasPrefix(e.Name(), ".unisoc-pull-") {
			t.Fatalf("temporary pull dir leaked in spool root: %s", e.Name())
		}
	}
	if len(healthStatuses) == 0 || healthStatuses[len(healthStatuses)-1] != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
		t.Fatalf("expected COLLECTOR_HEALTH_STORAGE_FULL health report, got %v", healthStatuses)
	}
}

func singleDirSizeHalf(n int64) int64 {
	return n / 2
}

func TestSpoolDefaultQuotaAutoPruneAndADR0076D24BothCollectors(t *testing.T) {
	t.Run("OpenSpool enforces finite default 20 GiB quota without SetMaxBytes", func(t *testing.T) {
		mgr, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), 24*time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		if mgr.MaxBytes() != DefaultSpoolMaxBytes || mgr.MaxBytes() != 20*1024*1024*1024 {
			t.Fatalf("expected default quota 20 GiB (%d), got %d", int64(20*1024*1024*1024), mgr.MaxBytes())
		}
	})

	t.Run("Auto-prune frees verified expired entry before quota rejection", func(t *testing.T) {
		now := time.Date(2026, 12, 28, 12, 0, 0, 0, time.UTC)
		spool, err := OpenSpool(filepath.Join(t.TempDir(), "spool"), 24*time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		spool.clock = func() time.Time { return now }
		spool.SetMaxBytes(1200)

		dirOld, err := spool.OccurrenceDir(1, "occ-old-verified")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(dirOld, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dirOld, "ZZ_INTERNAL"), bytes.Repeat([]byte("A"), 1000), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := spool.Register(SpoolEntry{OccurrenceKey: "occ-old-verified", JobID: 1, LocalDir: dirOld}); err != nil {
			t.Fatal(err)
		}
		if err := spool.MarkVerifiedRemote("occ-old-verified", "runs/1/old.tar.zst", strings.Repeat("c", 64)); err != nil {
			t.Fatal(err)
		}

		// Advance clock past retention: preflight CheckQuota + Register MUST auto-prune occ-old-verified.
		now = now.Add(48 * time.Hour)
		if err := spool.CheckQuota(500); err != nil {
			t.Fatalf("expected CheckQuota to auto-prune expired verified entry, got %v", err)
		}
		if _, err := os.Stat(dirOld); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("expected expired verified dir to be pruned, stat err=%v", err)
		}

		dirNew, err := spool.OccurrenceDir(1, "occ-new")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(dirNew, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dirNew, "ZZ_INTERNAL"), bytes.Repeat([]byte("B"), 1000), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := spool.Register(SpoolEntry{OccurrenceKey: "occ-new", JobID: 1, LocalDir: dirNew}); err != nil {
			t.Fatalf("expected Register(occ-new) to succeed after auto-prune, got %v", err)
		}
	})

	t.Run("MTKCollector preflight blocks pull, Register cleans orphan, preserves unverified", func(t *testing.T) {
		now := time.Date(2026, 12, 28, 13, 0, 0, 0, time.UTC)
		spoolRoot := filepath.Join(t.TempDir(), "spool")
		spool, err := OpenSpool(spoolRoot, 24*time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		spool.clock = func() time.Time { return now }

		zz1 := []byte("Java (JE),0,0,0,0,0,0,com.first.app," + strings.Repeat("1", 560))
		zz2 := []byte("Java (JE),0,0,0,0,0,0,com.second.app," + strings.Repeat("2", 560))
		zz3 := []byte("Java (JE),0,0,0,0,0,0,com.third.app," + strings.Repeat("3", 100))
		spool.SetMaxBytes(int64(len(zz1)) + 400) // fits zz1, fails Register on zz2 (600+600>1000)

		hist := "/data/aee_exp/db.01.JE,Java (JE),0,0,0,0,0,0,com.first.app,2026-12-28 10:00:01\n" +
			"/data/aee_exp/db.02.JE,Java (JE),0,0,0,0,0,0,com.second.app,2026-12-28 10:01:01\n"
		var mu sync.Mutex
		dev := &fakeDeviceClient{
			props: map[string]string{"ro.soc.manufacturer": "MediaTek"},
			shellHook: func(cmd string) (adb.ShellResult, error) {
				if strings.Contains(cmd, MTKSystemAEERoot+"/db_history") {
					mu.Lock()
					h := hist
					mu.Unlock()
					return adb.ShellResult{ExitCode: 0, Stdout: []byte(h)}, nil
				}
				return adb.ShellResult{ExitCode: 1, Stderr: []byte("No such file or directory")}, nil
			},
			dirs: map[string][]adb.DirEntry{
				"/data/aee_exp/db.01.JE": {{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: uint32(len(zz1))}},
				"/data/aee_exp/db.02.JE": {{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: uint32(len(zz2))}},
				"/data/aee_exp/db.03.JE": {{Name: "ZZ_INTERNAL", Mode: posixTypeReg | 0o644, Size: uint32(len(zz3))}},
			},
			files: map[string][]byte{
				"/data/aee_exp/db.01.JE/ZZ_INTERNAL": zz1,
				"/data/aee_exp/db.02.JE/ZZ_INTERNAL": zz2,
				"/data/aee_exp/db.03.JE/ZZ_INTERNAL": zz3,
			},
		}

		col := NewMTKCollector(dev, spool, CollectorConfig{Clock: func() time.Time { return now }})
		job := engine.JobInfo{JobID: 46973, PlanRunID: 3, RootPlanRunID: 3, HostID: "h-mtk", DeviceSerial: "MTK-Q-01", ExecutionEpoch: 1, LeaseFencingToken: 1}
		var occKeys []string
		var healths []agentv2.CollectorHealthStatus
		col.SetEmitters(
			func(h *agentv2.CollectorHealthReport) { healths = append(healths, h.GetStatus()) },
			func(o *agentv2.LogOccurrenceSummary) { occKeys = append(occKeys, o.GetOccurrenceKey()) },
		)

		// Advance clock past retention to confirm unverified entry is NEVER deleted (ADR-0076 D2.4).
		now = now.Add(48 * time.Hour)
		err = col.pollOnce(context.Background(), job)
		if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			t.Fatalf("MTK pollOnce: expected STORAGE_FULL, got %v (err=%v)", got, err)
		}
		if len(occKeys) != 1 || spool.Len() != 1 {
			t.Fatalf("expected 1 preserved unverified MTK entry, got emitted=%d spool=%d", len(occKeys), spool.Len())
		}
		ent1, err := spool.Lookup(occKeys[0])
		if err != nil {
			t.Fatalf("ADR-0076 D2.4 violation: unverified MTK entry missing: %v", err)
		}
		if _, err := os.Stat(ent1.LocalDir); err != nil {
			t.Fatalf("ADR-0076 D2.4 violation: unverified MTK dir deleted: %v", err)
		}
		if rels := listRelativeEntries(t, spoolRoot); len(rels) != 3 {
			// job_46973, job_46973/<occ1>, job_46973/<occ1>/ZZ_INTERNAL
			t.Fatalf("orphan files/dirs found after MTK Register rejection: %v", rels)
		}

		// Now fill quota to exact capacity so preflight MUST block db.03.JE before calling dev.Pull.
		spool.SetMaxBytes(spool.UsedBytes())
		dev.mu.Lock()
		pullsBefore := len(dev.pulledPaths)
		dev.mu.Unlock()
		mu.Lock()
		hist += "/data/aee_exp/db.03.JE,Java (JE),0,0,0,0,0,0,com.third.app,2026-12-28 10:02:01\n"
		mu.Unlock()

		err = col.pollOnce(context.Background(), job)
		if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			t.Fatalf("MTK preflight pollOnce: expected STORAGE_FULL, got %v (err=%v)", got, err)
		}
		dev.mu.Lock()
		pulledAfter := append([]string(nil), dev.pulledPaths...)
		dev.mu.Unlock()
		if len(pulledAfter) != pullsBefore {
			t.Fatalf("MTK preflight failed to block PullRemoteDir on full spool: before=%d after=%v", pullsBefore, pulledAfter)
		}
		wm, _ := col.FlushFinal(context.Background(), job)
		if wm.Complete || wm.LastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			t.Fatalf("expected permanentLoss STORAGE_FULL watermark, got %+v", wm)
		}
	})

	t.Run("UNISOCCollector preflight blocks pull on full spool and preserves unverified", func(t *testing.T) {
		now := time.Date(2026, 12, 28, 14, 0, 0, 0, time.UTC)
		spoolRoot := filepath.Join(t.TempDir(), "spool")
		spool, err := OpenSpool(spoolRoot, 24*time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		spool.clock = func() time.Time { return now }

		// Pre-populate spool with 1 unverified entry at exact maxBytes.
		dirExisting, err := spool.OccurrenceDir(46974, "occ-uni-unverified")
		if err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(dirExisting, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dirExisting, "unievent_info"), bytes.Repeat([]byte("U"), 500), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := spool.Register(SpoolEntry{OccurrenceKey: "occ-uni-unverified", JobID: 46974, LocalDir: dirExisting}); err != nil {
			t.Fatal(err)
		}
		spool.SetMaxBytes(500)

		infoText := makeMultiOccurrenceUniviewInfo(1)
		dirName := "JE.103000099"
		remoteDir := path.Join(UnisocUniviewRoot, dirName)
		dev := &fakeDeviceClient{
			props: map[string]string{"ro.soc.manufacturer": "UNISOC"},
			dirs: map[string][]adb.DirEntry{
				UnisocUniviewRoot: {{Name: dirName, Mode: posixTypeDir | 0o755}},
				remoteDir:         {{Name: UniviewInfoFilename, Mode: posixTypeReg | 0o644, Size: uint32(len(infoText))}},
			},
			files: map[string][]byte{
				path.Join(remoteDir, UniviewInfoFilename): []byte(infoText),
			},
			fileModTime: map[string]time.Time{
				path.Join(remoteDir, UniviewInfoFilename): now,
			},
		}

		// Advance clock past retention: unverified entry MUST remain protected!
		now = now.Add(48 * time.Hour)
		col := NewUNISOCCollector(dev, spool, CollectorConfig{Clock: func() time.Time { return now }})
		job := engine.JobInfo{JobID: 46974, PlanRunID: 4, RootPlanRunID: 4, HostID: "h-uni", DeviceSerial: "UNI-Q-01", ExecutionEpoch: 1, LeaseFencingToken: 1}
		err = col.pollOnce(context.Background(), job)
		if got := engine.HealthStatusFromError(err); got != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			t.Fatalf("UNISOC preflight: expected STORAGE_FULL, got %v (err=%v)", got, err)
		}
		dev.mu.Lock()
		pulled := append([]string(nil), dev.pulledPaths...)
		dev.mu.Unlock()
		if len(pulled) != 0 {
			t.Fatalf("UNISOC preflight failed to block PullRemoteDir on full spool: pulled=%v", pulled)
		}
		if _, err := os.Stat(dirExisting); err != nil {
			t.Fatalf("ADR-0076 D2.4 violation: unverified UNISOC dir deleted: %v", err)
		}
		if rels := listRelativeEntries(t, spoolRoot); len(rels) != 3 {
			t.Fatalf("orphan files/dirs created in spoolRoot on preflight rejection: %v", rels)
		}
		wm, _ := col.FlushFinal(context.Background(), job)
		if wm.Complete || wm.LastHealth != agentv2.CollectorHealthStatus_COLLECTOR_HEALTH_STORAGE_FULL {
			t.Fatalf("expected permanentLoss STORAGE_FULL watermark, got %+v", wm)
		}
	})
}
