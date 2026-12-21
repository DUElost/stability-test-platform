package logfunnel

import (
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestSpoolLocalOriginalProtectionAndCrashReload(t *testing.T) {
	root := filepath.Join(t.TempDir(), "spool")
	now := time.Date(2026, 12, 17, 12, 0, 0, 0, time.UTC)

	mgr, err := OpenSpool(root, 24*time.Hour)
	if err != nil {
		t.Fatalf("OpenSpool: %v", err)
	}
	mgr.clock = func() time.Time { return now }

	// Reject path traversal occurrence_key.
	if _, err := mgr.OccurrenceDir(100, "../escape"); !errors.Is(err, ErrUnsafeSpoolPath) {
		t.Fatalf("expected ErrUnsafeSpoolPath for traversal key, got %v", err)
	}

	dir1, err := mgr.OccurrenceDir(100, "occ-unverified")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dir1, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir1, "ZZ_INTERNAL"), []byte("Java (JE)"), 0o600); err != nil {
		t.Fatal(err)
	}

	dir2, err := mgr.OccurrenceDir(100, "occ-verified")
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(dir2, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir2, "ZZ_INTERNAL"), []byte("Kernel (KE)"), 0o600); err != nil {
		t.Fatal(err)
	}

	for _, e := range []SpoolEntry{
		{OccurrenceKey: "occ-unverified", JobID: 100, EventDirName: "db.01.JE", LocalDir: dir1},
		{OccurrenceKey: "occ-verified", JobID: 100, EventDirName: "db.02.KE", LocalDir: dir2},
	} {
		if err := mgr.Register(e); err != nil {
			t.Fatalf("Register(%s): %v", e.OccurrenceKey, err)
		}
	}

	// Mark ONLY occ-verified as remotely verified.
	if err := mgr.MarkVerifiedRemote("occ-verified", "runs/1/mtk/db.02.KE.tar.zst", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"); err != nil {
		t.Fatalf("MarkVerifiedRemote: %v", err)
	}

	// Simulate restart: reopen spool from disk index.
	reloaded, err := OpenSpool(root, 24*time.Hour)
	if err != nil {
		t.Fatalf("reopen OpenSpool: %v", err)
	}
	if reloaded.Len() != 2 {
		t.Fatalf("expected 2 persisted entries after reload, got %d", reloaded.Len())
	}

	// Before retention expires: BOTH entries must remain protected.
	pruned, skipped, err := reloaded.PruneExpired(now.Add(12 * time.Hour))
	if err != nil || pruned != 0 || skipped != 2 {
		t.Fatalf("before retention: pruned=%d skipped=%d err=%v (want 0, 2, nil)", pruned, skipped, err)
	}

	// After retention expires (48h later):
	//   - occ-verified MUST be pruned (both VerifiedRemote=true AND past retention)
	//   - occ-unverified MUST STILL BE PROTECTED (ADR-0076 D2.4: never delete unverified original!)
	pruned, skipped, err = reloaded.PruneExpired(now.Add(48 * time.Hour))
	if err != nil || pruned != 1 || skipped != 1 {
		t.Fatalf("after retention: pruned=%d skipped=%d err=%v (want 1, 1, nil)", pruned, skipped, err)
	}
	if _, err := os.Stat(dir1); err != nil {
		t.Fatalf("ADR-0076 D2.4 violation: unverified original %s was deleted: %v", dir1, err)
	}
	if _, err := os.Stat(dir2); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected expired verified dir %s to be deleted, stat err=%v", dir2, err)
	}
	if reloaded.Len() != 1 {
		t.Fatalf("expected 1 remaining protected entry, got %d", reloaded.Len())
	}
}
